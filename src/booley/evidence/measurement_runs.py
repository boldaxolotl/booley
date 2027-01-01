"""Shared read-only Measurement Run identity, toolchain, and store primitives (ADR 0092).

Lives in ``booley.evidence`` so both ``booley.flows`` (for ``--baseline`` reuse)
and ``booley.measurement`` (for ``booley measure``) can share the same key,
toolchain fingerprint, and fail-closed stored-run reader without a package cycle.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from booley.core import booley_dir_parts
from booley.core.booley_dir import BOOLEY_DIR_NAME
from booley.core.boundary import require_dict
from booley.core.timefmt import parse_timestamp
from booley.runtime.commit_export import refuse_booley_dir_repository
from booley.runtime.execution_identity import (
    IdentityError,
    booley_build_identity,
    booley_source_identity,
)
from booley.runtime.pinned_history import commit_config_dir, raw_git, validate_pin

SANDBOX_IMAGE_ID_ENV = "BOOLEY_SANDBOX_IMAGE_ID"
MEASUREMENT_RUN_SCHEMA = 1
UNKNOWN_VERSION = "unknown"

# (executable, version arguments, timeout in seconds). Vivado's launcher is slow.
_TOOL_PROBES: tuple[tuple[str, tuple[str, ...], int], ...] = (
    ("verilator", ("--version",), 10),
    ("yosys", ("-V",), 10),
    ("nextpnr-ecp5", ("--version",), 10),
    ("nextpnr-ice40", ("--version",), 10),
    ("iverilog", ("-V",), 10),
    ("sv2v", ("--version",), 10),
    ("verible-verilog-lint", ("--version",), 10),
    ("openroad", ("-version",), 10),
    ("vivado", ("-version",), 60),
)


class RulesNotVersionedError(ValueError):
    """The rules are not under version control; the message starts ``rules must be versioned``."""


class MeasurementStoreError(RuntimeError):
    """A stored document cannot be read or has an unknown schema."""


@dataclass(frozen=True)
class MeasurementKey:
    project_tree: str  # ``<commit>^{tree}`` of the RTL repository
    booley_tree: str | None  # set only by older releases: a separate rules tree


@dataclass(frozen=True)
class KeyedCommit:
    key: MeasurementKey
    commit: str  # the full sha that was measured
    message: str
    parents: tuple[str, ...]


@dataclass(frozen=True)
class ToolchainFingerprint:
    image: str | None  # the Sandbox image ID; None outside the Sandbox
    booley: str  # ``sha256:...``
    booley_kind: Literal["build", "source"]  # "source" = development install fallback
    booley_note: str | None  # why the build identity was unavailable
    tools: dict[str, str]  # tool -> first line of its version output


@dataclass(frozen=True)
class StoredMeasurementRun:
    """Validated header and raw document of one stored Measurement Run."""

    run_id: str
    path: Path
    key: MeasurementKey
    status: str
    started_at: datetime
    finished_at: datetime
    document: dict[str, Any]


def _text(repository: Path, *args: str) -> str:
    return raw_git(repository, *args).decode("utf-8", "replace").strip()


def _require_rules_in_commit(repository: Path, commit: str) -> None:
    """Fail unless the commit's own tree holds the Project's Booley Config, in either layout."""
    if commit_config_dir(repository, commit) is None:
        raise RulesNotVersionedError(
            f"rules must be versioned: {BOOLEY_DIR_NAME}/{booley_dir_parts.BOOLEY_TOML.pattern} "
            f"is not in commit {commit[:12]}"
        )


def resolve_measurement_key(repository: Path, commit: str) -> KeyedCommit:
    """Return the key and recorded identity of *commit* (a full commit id) in *repository*.

    Raises:
        CommitExportError: the checkout's ``.booley`` has its own ``.git``.
        RulesNotVersionedError: the commit's tree holds no Project config.
    """
    validate_pin(repository, commit)
    refuse_booley_dir_repository(repository)
    _require_rules_in_commit(repository, commit)
    project_tree = _text(repository, "rev-parse", "--verify", f"{commit}^{{tree}}")
    message = raw_git(repository, "log", "-1", "--format=%B", commit).decode("utf-8", "replace")
    parents = tuple(_text(repository, "rev-parse", f"{commit}^@").split())
    return KeyedCommit(MeasurementKey(project_tree, None), commit, message, parents)


def _probe(executable: str, arguments: tuple[str, ...], timeout_s: int) -> str:
    try:
        result = subprocess.run(
            [executable, *arguments],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout_s,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return UNKNOWN_VERSION
    text = result.stdout.strip() or result.stderr  # nextpnr prints its version to stderr
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return lines[0] if result.returncode == 0 and lines else UNKNOWN_VERSION


def probe_tool_version(name: str) -> str:
    """The version line of one probed tool, or :data:`UNKNOWN_VERSION`."""
    path = shutil.which(name)
    arguments, timeout_s = next(probe[1:] for probe in _TOOL_PROBES if probe[0] == name)
    return UNKNOWN_VERSION if path is None else _probe(path, arguments, timeout_s)


def collect_toolchain_fingerprint(environ: Mapping[str, str] = os.environ) -> ToolchainFingerprint:
    """Collect the fingerprint of the calling environment; ``IdentityError`` if unhashable."""
    kind: Literal["build", "source"] = "build"
    note: str | None = None
    try:
        booley = booley_build_identity()
    except IdentityError as error:
        booley, kind, note = booley_source_identity(), "source", str(error)
    tools = {
        name: _probe(path, arguments, timeout_s)
        for name, arguments, timeout_s in _TOOL_PROBES
        if (path := shutil.which(name)) is not None
    }
    return ToolchainFingerprint(
        environ.get(SANDBOX_IMAGE_ID_ENV) or None, booley, kind, note, tools
    )


def load_measurement_run(path: Path) -> StoredMeasurementRun:
    try:
        document = require_dict(json.loads(path.read_text(encoding="utf-8")))
        if document["schema"] != MEASUREMENT_RUN_SCHEMA:
            raise ValueError(f"unknown schema {document['schema']!r}")
        key = require_dict(document["key"])
        booley_tree = key["booley_tree"]
        if booley_tree is not None and not isinstance(booley_tree, str):
            raise ValueError("booley_tree must be a string or null")
        return StoredMeasurementRun(
            run_id=str(document["run_id"]),
            path=path,
            key=MeasurementKey(str(key["project_tree"]), booley_tree),
            status=str(document["status"]),
            started_at=parse_timestamp(document["started_at"]),
            finished_at=parse_timestamp(document["finished_at"]),
            document=document,
        )
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        raise MeasurementStoreError(f"unreadable Measurement Run {path}: {error}") from error


def latest_completed_measurement_run(
    main_booley_dir: Path, key: MeasurementKey
) -> StoredMeasurementRun | None:
    """Return the latest ``completed`` full Measurement Run for *key*, failing closed on errors."""
    directory = booley_dir_parts.MEASUREMENTS.under(main_booley_dir) / key.project_tree
    if not directory.is_dir():
        return None
    runs = sorted(
        (load_measurement_run(path) for path in directory.glob("*.json")),
        key=lambda run: (run.finished_at, run.started_at, run.run_id),
    )
    completed = [run for run in runs if run.key == key and run.status == "completed"]
    return completed[-1] if completed else None


def toolchain_matches(
    document: Mapping[str, Any], current: ToolchainFingerprint, *, required_tools: Collection[str]
) -> bool:
    """Return True iff *document*'s recorded toolchain matches *current* and required tools."""
    tc = document.get("toolchain")
    if not isinstance(tc, Mapping):
        return False
    if (
        tc.get("image") != current.image
        or tc.get("booley") != current.booley
        or tc.get("booley_kind") != current.booley_kind
    ):
        return False
    stored_tools = tc.get("tools")
    if not isinstance(stored_tools, Mapping) or dict(stored_tools) != current.tools:
        return False
    return all(
        isinstance(current.tools.get(tool), str)
        and bool(current.tools.get(tool))
        and current.tools.get(tool) != UNKNOWN_VERSION
        for tool in required_tools
    )
