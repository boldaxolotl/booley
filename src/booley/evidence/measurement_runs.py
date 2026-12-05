"""Shared read-only Measurement Run primitives (ADR 0092).

Sits in :mod:`booley.evidence` so both :mod:`booley.flows` (baseline reuse) and
:mod:`booley.measurement` (store, views, runner) share one key, toolchain, and
fail-closed document loader without introducing a cross-package cycle.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from datetime import datetime
from enum import StrEnum
from pathlib import Path, PurePosixPath
from typing import Any, Literal

from booley.core.booley_dir import BOOLEY_DIR_NAME
from booley.core.boundary import require_dict, require_str_value
from booley.runtime.commit_export import versioned_booley_dir
from booley.runtime.execution_identity import (
    IdentityError,
    booley_build_identity,
    booley_source_identity,
)
from booley.runtime.pinned_history import FileCommitError, raw_git, validate_pin
from booley.runtime.timefmt import parse_timestamp

SANDBOX_IMAGE_ID_ENV = "BOOLEY_SANDBOX_IMAGE_ID"
MEASUREMENT_SCHEMA = 1
UNKNOWN_VERSION = "unknown"
_MAX_JSON_DEPTH = 32
_GIT_TREE_HEX = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")

# (executable, version arguments, timeout in seconds). Vivado's launcher is slow.
_TOOL_PROBES: tuple[tuple[str, tuple[str, ...], int], ...] = (
    ("verilator", ("--version",), 10),
    ("yosys", ("-V",), 10),
    ("iverilog", ("-V",), 10),
    ("sv2v", ("--version",), 10),
    ("verible-verilog-lint", ("--version",), 10),
    ("openroad", ("-version",), 10),
    ("vivado", ("-version",), 60),
)


class RunStatus(StrEnum):
    COMPLETED = "completed"
    STOPPED = "stopped"
    CANCELLED = "cancelled"


class MeasurementStoreError(RuntimeError):
    """A stored document cannot be read or has an unknown schema."""


class RulesNotVersionedError(ValueError):
    """The rules are not under version control; the message starts ``rules must be versioned``."""


@dataclass(frozen=True)
class MeasurementKey:
    project_tree: str  # ``<commit>^{tree}`` of the RTL repository
    booley_tree: str | None  # tree of the Versioned Booley Directory commit, else None


@dataclass(frozen=True)
class KeyedCommit:
    key: MeasurementKey
    commit: str  # the full sha that was measured
    message: str
    parents: tuple[str, ...]
    booley_commit: str | None  # the Versioned Booley Directory commit the rules come from


@dataclass(frozen=True)
class ToolchainFingerprint:
    image: str | None  # the Sandbox image ID; None outside the Sandbox
    booley: str  # ``sha256:...``
    booley_kind: Literal["build", "source"]  # "source" = development install fallback
    booley_note: str | None  # why the build identity was unavailable
    tools: dict[str, str]  # tool -> first line of its version output


@dataclass(frozen=True)
class StoredMeasurement:
    run_id: str
    path: Path
    key: MeasurementKey
    status: RunStatus
    started_at: datetime
    finished_at: datetime
    document: dict[str, Any]


def _text(repository: Path, *args: str) -> str:
    return raw_git(repository, *args).decode("utf-8", "replace").strip()


def _in_tree(repository: Path, commit: str, path: str) -> bool:
    try:
        raw_git(repository, "cat-file", "-e", f"{commit}:{path}")
    except FileCommitError:
        return False
    return True


def booley_dir_at(repository: Path, commit: str) -> PurePosixPath:  # noqa: ARG001 - signature preserved until #6370
    """Return the in-tree Booley Directory path relative to the checkout root."""
    return PurePosixPath(BOOLEY_DIR_NAME)


def _require_rules_in_commit(repository: Path, commit: str) -> None:
    """Fail unless the commit's own tree holds the Project's ``booley.toml``."""
    place = booley_dir_at(repository, commit)
    names = (f"{place.as_posix()}/booley.toml", f"{place.as_posix()}/pipeline.toml")
    if not any(_in_tree(repository, commit, name) for name in names):
        raise RulesNotVersionedError(
            f"rules must be versioned: {names[0]} is not in commit {commit[:12]}"
        )


def resolve_measurement_key(
    repository: Path, commit: str, *, booley_commit: str | None = None
) -> KeyedCommit:
    """Return the key and recorded identity of *commit* (a full commit id) in *repository*."""
    validate_pin(repository, commit)
    project_tree = _text(repository, "rev-parse", "--verify", f"{commit}^{{tree}}")
    versioned = versioned_booley_dir(repository)
    booley_tree: str | None = None
    if versioned is None:
        if booley_commit is not None:
            raise ValueError("booley_commit needs a Versioned Booley Directory")
        _require_rules_in_commit(repository, commit)
    else:
        if booley_commit is not None:
            validate_pin(versioned, booley_commit)
        else:
            try:
                booley_commit = _text(versioned, "rev-parse", "--verify", "HEAD^{commit}")
            except FileCommitError as exc:
                raise RulesNotVersionedError(
                    f"rules must be versioned: the Versioned Booley Directory has no commit ({exc})"
                ) from exc
        booley_tree = _text(versioned, "rev-parse", "--verify", f"{booley_commit}^{{tree}}")
    message = raw_git(repository, "log", "-1", "--format=%B", commit).decode("utf-8", "replace")
    parents = tuple(_text(repository, "rev-parse", f"{commit}^@").split())
    return KeyedCommit(
        MeasurementKey(project_tree, booley_tree), commit, message, parents, booley_commit
    )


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
    lines = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    return lines[0] if result.returncode == 0 and lines else UNKNOWN_VERSION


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


def toolchain_matches(
    stored: Any, current: ToolchainFingerprint, *, flow_tools: frozenset[str]
) -> bool:
    """Return True iff *stored* matches *current* with no unknown version for *flow_tools*."""
    if not isinstance(stored, Mapping):
        return False
    expected = asdict(current)
    if set(stored.keys()) != set(expected.keys()):
        return False
    stored_tools = stored.get("tools")
    if not isinstance(stored_tools, Mapping) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in stored_tools.items()
    ):
        return False
    for tool in flow_tools:
        if current.tools.get(tool) == UNKNOWN_VERSION or stored_tools.get(tool) == UNKNOWN_VERSION:
            return False
    return dict(stored) == expected


def _enforce_max_json_depth(root: Any, *, max_depth: int = _MAX_JSON_DEPTH) -> None:
    """Reject deeply nested JSON documents iteratively before any recursive traversal."""
    stack: list[tuple[Any, int]] = [(root, 0)]
    while stack:
        node, depth = stack.pop()
        if depth > max_depth:
            raise ValueError(f"document nesting exceeds {max_depth} levels")
        if isinstance(node, dict):
            stack.extend((value, depth + 1) for value in node.values())
        elif isinstance(node, list):
            stack.extend((item, depth + 1) for item in node)


def _validate_stored_key(raw_key: Any, path: Path) -> MeasurementKey:
    key = require_dict(raw_key, field="key")
    if set(key.keys()) != {"project_tree", "booley_tree"}:
        raise ValueError(f"unexpected key fields: {sorted(key.keys())!r}")
    project_tree = require_str_value(key.get("project_tree"), field="key.project_tree")
    if _GIT_TREE_HEX.fullmatch(project_tree) is None:
        raise ValueError(f"invalid project_tree {project_tree!r}")
    if project_tree != path.parent.name:
        raise ValueError(
            f"project_tree {project_tree!r} does not match directory {path.parent.name!r}"
        )
    booley_tree = key.get("booley_tree")
    if booley_tree is not None and (
        not isinstance(booley_tree, str) or _GIT_TREE_HEX.fullmatch(booley_tree) is None
    ):
        raise ValueError(f"invalid booley_tree {booley_tree!r}")
    return MeasurementKey(project_tree, booley_tree)


def load_stored_measurement(path: Path) -> StoredMeasurement:
    """Load and validate one stored Measurement Run JSON document, failing closed."""
    try:
        parsed: Any = json.loads(path.read_text(encoding="utf-8"))
        _enforce_max_json_depth(parsed)
        document = require_dict(parsed, field="document")
        schema = document.get("schema")
        if type(schema) is not int or schema != MEASUREMENT_SCHEMA:
            raise ValueError(f"unknown schema {schema!r}")
        run_id = require_str_value(document.get("run_id"), field="run_id")
        status = RunStatus(require_str_value(document.get("status"), field="status"))
        key = _validate_stored_key(document.get("key"), path)
        started_at = parse_timestamp(
            require_str_value(document.get("started_at"), field="started_at")
        )
        finished_at = parse_timestamp(
            require_str_value(document.get("finished_at"), field="finished_at")
        )
        return StoredMeasurement(
            run_id=run_id,
            path=path,
            key=key,
            status=status,
            started_at=started_at,
            finished_at=finished_at,
            document=document,
        )
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError) as error:
        raise MeasurementStoreError(f"unreadable Measurement Run {path}: {error}") from error


def _order(run: StoredMeasurement) -> tuple[datetime, datetime, str]:
    return run.finished_at, run.started_at, run.run_id


def stored_measurements_for_tree(
    measurements_root: Path, project_tree: str
) -> list[StoredMeasurement]:
    """Return every stored run under *measurements_root*/*project_tree*, oldest first."""
    directory = measurements_root / project_tree
    if not directory.is_dir():
        return []
    return sorted((load_stored_measurement(path) for path in directory.glob("*.json")), key=_order)


def latest_completed_measurement(
    main_booley_dir: Path, key: MeasurementKey
) -> StoredMeasurement | None:
    """Return the latest ``COMPLETED`` stored full run matching *key*, or ``None``."""
    runs = stored_measurements_for_tree(main_booley_dir / "measurements", key.project_tree)
    completed = [run for run in runs if run.key == key and run.status is RunStatus.COMPLETED]
    return completed[-1] if completed else None
