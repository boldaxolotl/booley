"""Deep Doctor evidence: one record, replaced by each completed deep attempt.

Currency is a pure function of that record, the executing Booley version, and the
active immutable Sandbox Image. Config fingerprints and age belong to plain Doctor; the
record's own config digest only decides whether ``--agent-checks`` may complete it.
This module also owns the bounded in-Sandbox identity probe and read-only status
observation so host callers do not depend on dual-venue Doctor probing.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import subprocess
from dataclasses import asdict, dataclass
from enum import StrEnum
from pathlib import Path

import booley
from booley.core import booley_dir_parts
from booley.core.atomic_files import atomic_replace_bytes
from booley.core.booley_dir import BooleyPaths, common_path
from booley.core.boundary import require_dict, require_list
from booley.core.timefmt import format_human_date, parse_timestamp, utc_now_rfc3339
from booley.runtime import runtime_context, session
from booley.runtime.images import is_local_image_id
from booley.runtime.platform_paths import run_captured_bounded
from booley.runtime.session import SANDBOX_IMAGE_ID_ENV, exec_argv

_SCHEMA_VERSION = 2
_SHOWN_CHECKS = 8
#: Everything ``--deep --skip-agent-checks`` leaves for a later ``--agent-checks`` run.
_AGENT_CHECKS = frozenset({"agent-checks", "developer-probe", "model-access"})
# Prints the issued image variable and the package version from inside a Sandbox.
_IDENTITY_PROBE = (
    f"import os, booley; print(os.environ.get({SANDBOX_IMAGE_ID_ENV!r}, '')); "
    "print(booley.__version__)"
)
_VERSION_PATTERN = re.compile(r"[A-Za-z0-9_.+-]{1,128}")


class DeepOutcome(StrEnum):
    """Qualification of a completed deep attempt using existing health verdicts."""

    SUCCESS = "success"
    FAILED = "failed"
    INCOMPLETE = "incomplete"


@dataclass(frozen=True)
class DeepRecord:
    """The latest completed deep attempt; blocking or missing check IDs as reasons."""

    completed_at: str
    booley_version: str
    image_id: str | None
    outcome: DeepOutcome
    reasons: tuple[str, ...] = ()
    config_digest: str | None = None


@dataclass(frozen=True)
class DeepReason:
    """Stable machine code and human explanation."""

    code: str
    message: str


@dataclass(frozen=True)
class DeepStatus:
    """Advisory deep currency; it never changes health verdicts or command gates."""

    current: bool
    record: DeepRecord | None
    reasons: tuple[DeepReason, ...]

    def to_document(self) -> dict:
        """Additive structured output shared by manual and automatic reports."""
        return {
            "status": "current" if self.current else "due",
            "reasons": [asdict(reason) for reason in self.reasons],
        }

    def render(self) -> str:
        """Render one informational line using the standard human date helper."""
        if not self.current:
            return "deep Doctor due: " + "; ".join(reason.message for reason in self.reasons)
        assert self.record is not None
        try:
            date = format_human_date(parse_timestamp(self.record.completed_at))
        except (TypeError, ValueError):
            date = "unknown"
        return f"deep Doctor current (Booley {self.record.booley_version}, {date})"


@dataclass(frozen=True)
class DeepAttemptSummary:
    """Explicit execution completeness, separate from warning waiver processing."""

    missing_checks: tuple[str, ...] = ()
    identity_reasons: tuple[str, ...] = ()
    image_id: str | None = None
    config_digest: str | None = None
    agent_checks_only: bool = False

    @property
    def complete(self) -> bool:
        return not self.missing_checks and not self.identity_reasons and self.image_id is not None

    def attempt(
        self, *, version: str, clean: bool, blocking_checks: tuple[str, ...] = ()
    ) -> DeepRecord:
        """Freeze one completed attempt after all orchestration returned normally."""
        missing = self.missing_checks + self.identity_reasons
        if not clean:
            outcome, reasons = DeepOutcome.FAILED, blocking_checks + missing
        elif self.complete:
            outcome, reasons = DeepOutcome.SUCCESS, ()
        else:
            outcome, reasons = DeepOutcome.INCOMPLETE, missing
        return DeepRecord(
            utc_now_rfc3339(),
            version,
            self.image_id,
            outcome,
            tuple(sorted(set(reasons))),
            self.config_digest,
        )

    def completion_gap(self, earlier: DeepRecord | None, *, version: str) -> str | None:
        """Say why agent checks alone cannot complete *earlier*; ``None`` when they can."""
        if (
            earlier is None
            or earlier.outcome != DeepOutcome.INCOMPLETE
            or not _AGENT_CHECKS.issuperset(earlier.reasons)
        ):
            return "the last deep run did not pass everything except the agent checks"
        if None in (self.image_id, self.config_digest) or (
            earlier.booley_version,
            earlier.image_id,
            earlier.config_digest,
        ) != (version, self.image_id, self.config_digest):
            return "Booley, the Sandbox Image or the configuration changed since the last deep run"
        return None


class DeepCheckTracker:
    """Track applicability and completion with stable IDs, never console text."""

    def __init__(self) -> None:
        self._checks: dict[str, bool] = {}

    def require(self, identifier: str) -> None:
        """Declare an applicable check before attempting it."""
        self._checks.setdefault(identifier, False)

    def completed(self, identifier: str, completed: bool) -> None:
        """Record execution evidence independently of PASS/WARN/FAIL grading."""
        self.require(identifier)
        self._checks[identifier] = completed

    @property
    def missing(self) -> tuple[str, ...]:
        """Return every applicable check for which execution evidence is missing."""
        return tuple(sorted(key for key, value in self._checks.items() if not value))


def deep_stamp_path(booley_dir: Path) -> Path:
    """Deep evidence lives in the shared Project runtime, separate from plain stamps."""
    return booley_dir_parts.DOCTOR_DEEP_STAMP.under(booley_dir)


def load_deep_record(booley_dir: Path) -> DeepRecord | None:
    """Anything but a readable schema-2 record means no qualifying run is recorded."""
    try:
        values = require_dict(json.loads(deep_stamp_path(booley_dir).read_text("utf-8")))
        if values.get("schema_version") != _SCHEMA_VERSION:
            return None
        return DeepRecord(
            values["completed_at"],
            values["booley_version"],
            values["image_id"],
            DeepOutcome(values["outcome"]),
            tuple(str(item) for item in require_list(values["reasons"])),
            values.get("config_digest"),  # absent before ``--agent-checks`` existed
        )
    except (OSError, ValueError, UnicodeError, KeyError, TypeError):
        return None


def record_deep_attempt(booley_dir: Path, record: DeepRecord) -> bool:
    """Atomically replace the record; ``False`` when it could not be saved."""
    document = {"schema_version": _SCHEMA_VERSION, **asdict(record)}
    try:
        path = common_path(booley_dir, booley_dir_parts.DOCTOR_DEEP_STAMP)
        atomic_replace_bytes(path, (json.dumps(document) + "\n").encode())
    except OSError:
        return False
    return True


def evaluate_deep_status(
    record: DeepRecord | None, *, version: str | None, image_id: str | None
) -> DeepStatus:
    """Pure policy over the latest completed attempt, version, and active image."""
    reasons: list[DeepReason] = []
    if record is None:
        reasons.append(DeepReason("no-qualifying-run", "no qualifying deep run recorded"))
    if version is None:
        reasons.append(DeepReason("version-unavailable", "cannot verify executing Booley version"))
    elif record is not None and record.booley_version != version:
        reasons.append(
            DeepReason("version-changed", f"Booley {record.booley_version} → {version}")
        )
    if image_id is None:
        reasons.append(
            DeepReason("image-identity-unavailable", "cannot verify Sandbox Image identity")
        )
    # Only failed or incomplete attempts can lack an image ID; they are due anyway.
    elif record is not None and record.image_id not in (None, image_id):
        reasons.append(DeepReason("image-changed", "Sandbox Image changed"))
    if record is not None and record.outcome != DeepOutcome.SUCCESS:
        shown = ", ".join(record.reasons[:_SHOWN_CHECKS])
        hidden = len(record.reasons) - _SHOWN_CHECKS
        detail = f" ({shown}{f'; +{hidden} more' if hidden > 0 else ''})" if shown else ""
        if record.outcome == DeepOutcome.FAILED:
            reasons.append(
                DeepReason("latest-attempt-failed", f"latest deep attempt failed{detail}")
            )
        else:
            reasons.append(
                DeepReason(
                    "latest-attempt-incomplete", f"applicable deep checks incomplete{detail}"
                )
            )
    return DeepStatus(not reasons, record, tuple(reasons))


def observe_sandbox_identity(
    project_root: Path, container: str | None = None
) -> tuple[str | None, str | None]:
    """Return the active Sandbox Image ID and Booley version; ``None`` when unknown."""
    if runtime_context.inside_session_runtime():
        image_id = os.environ.get(SANDBOX_IMAGE_ID_ENV, "")
        return (image_id if is_local_image_id(image_id) else None), booley.__version__
    if container is None:
        try:
            selected = session.resolve_running_sandbox(project_root)
        except session.SessionError:
            return None, None
        if selected is None:
            return None, None
        container = selected.container_id
    argv = exec_argv(container, ["python3", "-I", "-c", _IDENTITY_PROBE], tty=False)
    try:
        # exec_argv keeps stdin open (-i); never forward the caller's stdin into the probe.
        result = run_captured_bounded(argv, timeout=15, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return None, None
    lines = result.stdout.splitlines() if result.returncode == 0 else []
    if len(lines) != 2:
        return None, None
    image_id, version = lines
    return (
        image_id if is_local_image_id(image_id) else None,
        version if _VERSION_PATTERN.fullmatch(version) else None,
    )


def observe_deep_status(project_root: Path, *, container: str | None = None) -> DeepStatus:
    """Read and report currency without starting checks or modifying evidence."""
    record = None
    with contextlib.suppress(FileNotFoundError, OSError):
        record = load_deep_record(BooleyPaths.from_ambient(project_root).common_dir)
    image_id, version = observe_sandbox_identity(project_root, container)
    return evaluate_deep_status(record, version=version, image_id=image_id)
