"""Select the release version and decide, from a recorded evidence record, whether to release it.

The record is a JSON object with exactly these keys: ``version_at_base``,
``selected_version``, ``release_base``, ``release_blockers``,
``release_pull_requests``, ``fragments``, ``scheduled_tests``, ``push_tests``,
``confidential_content`` and ``collisions``. A run is null when there is none, else
an object with ``conclusion`` (null while unfinished), ``started_at`` (an ISO 8601
time with an offset, such as RFC 3339) and ``commit``; the scheduled run also has
``contained_in_base``. ``collisions`` holds one boolean per surface. Nothing here
reads a file, the clock or the network.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from typing import Any, NamedTuple

from booley.core.boundary import (
    BoundaryError,
    require_bool_value,
    require_dict,
    require_list,
    require_positive_int,
    require_str_value,
)
from booley.core.timefmt import rfc3339_from_datetime
from booley.runtime.changelog import StableVersion, parse_stable_version

_MAX_SCHEDULED_AGE = timedelta(hours=26)
REPOSITORY = "boldaxolotl/booley"
COMMIT = re.compile(r"[0-9a-f]{40}")
CONCLUSION = re.compile(r"[a-z_]+")
PREFIX = "evidence record: "
_RECORD_KEYS = (
    "version_at_base",
    "selected_version",
    "release_base",
    "release_blockers",
    "release_pull_requests",
    "fragments",
    "scheduled_tests",
    "push_tests",
    "confidential_content",
    "collisions",
)
_RUN_KEYS = ("conclusion", "started_at", "commit")
# Surface key to the name a collision reason gives it, in reporting order.
SURFACES = {
    "tag": "tag v{}",
    "github_release": "GitHub Release v{}",
    "pypi_release": "PyPI release booley-rtl {}",
    "sandbox_image": "Sandbox Image ghcr.io/boldaxolotl/booley-sandbox:{}",
    "sandbox_riscv_image": "Sandbox Image ghcr.io/boldaxolotl/booley-sandbox-riscv:{}",
}


class ReadinessError(ValueError):
    """The trigger or the evidence record cannot be decided on."""


class Decision(NamedTuple):
    """One outcome for one version at one release base."""

    outcome: str
    version: StableVersion
    release_base: str
    reason: str

    def lines(self) -> list[str]:
        """Return the ``key=value`` lines a workflow step reads."""
        return [
            f"outcome={self.outcome}",
            f"version={self.version}",
            f"release_base={self.release_base}",
            f"reason={self.reason}",
        ]


class _Run(NamedTuple):
    conclusion: str | None
    started_at: datetime
    commit: str
    contained_in_base: bool


class _Record(NamedTuple):
    version_at_base: StableVersion
    selected_version: StableVersion
    release_base: str
    release_blockers: list[int]
    release_pull_requests: list[int]
    fragments: list[str]
    scheduled_tests: _Run | None
    push_tests: _Run | None
    confidential_content: _Run | None
    collisions: list[str]


def select_version(event: str, requested: str, current: StableVersion) -> StableVersion:
    """Return the version the trigger releases after *current*."""
    next_patch = StableVersion(current.major, current.minor, current.patch + 1)
    if event == "schedule":
        if requested:
            raise ReadinessError(f"a scheduled run takes no version, got {requested!r}")
        return next_patch
    if event != "workflow_dispatch":
        raise ReadinessError(f"unsupported event {event!r}")
    if not requested:
        return next_patch
    try:
        version = parse_stable_version(requested)
    except ValueError as exc:
        raise ReadinessError(str(exc)) from exc
    if version <= current:
        raise ReadinessError(f"version {version} is not greater than VERSION {current}")
    return version


def decide(record: object, event: str, requested: str, now: datetime) -> Decision:
    """Validate *record* whole, then return the first outcome that applies."""
    try:
        evidence = _read_record(record)
    except BoundaryError as exc:
        raise ReadinessError(str(exc)) from exc
    version = select_version(event, requested, evidence.version_at_base)
    if evidence.selected_version != version:
        raise ReadinessError(
            f"evidence record was gathered for {evidence.selected_version}, "
            f"but the trigger selects {version}"
        )
    outcome, reason = _first_outcome(evidence, version, now)
    return Decision(outcome, version, evidence.release_base, reason)


def record_fields(value: object, name: str, keys: tuple[str, ...]) -> dict[str, Any]:
    """Return the object *value* when it has exactly *keys*."""
    fields = require_dict(value, field=PREFIX + (name or "the record"))
    path = f"{name}." if name else ""
    for key in keys:
        if key not in fields:
            raise ReadinessError(f"{PREFIX}missing field {path + key!r}")
    for key in fields:
        if key not in keys:
            raise ReadinessError(f"{PREFIX}unknown field {path + str(key)!r}")
    return fields


def matching(value: object, name: str, pattern: re.Pattern[str]) -> str:
    text = require_str_value(value, field=PREFIX + name)
    if pattern.fullmatch(text) is None:
        raise ReadinessError(f"{PREFIX}{name} must match {pattern.pattern}, got {text!r}")
    return text


def version_field(value: object, name: str) -> StableVersion:
    text = require_str_value(value, field=PREFIX + name)
    try:
        return parse_stable_version(text)
    except ValueError as exc:
        raise ReadinessError(f"{PREFIX}{name}: {exc}") from exc


def parse_time(text: str) -> datetime:
    """Return the UTC time of an ISO 8601 *text* with an offset, or raise ``ValueError``."""
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if parsed.tzinfo is not None:
            return parsed.astimezone(UTC)
    except (ValueError, OverflowError):
        pass  # Refused below, like a time without an offset.
    raise ValueError(f"not an ISO 8601 time with an offset: {text!r}")


def _time(value: object, name: str) -> datetime:
    text = require_str_value(value, field=PREFIX + name)
    try:
        return parse_time(text)
    except ValueError as exc:
        raise ReadinessError(
            f"{PREFIX}{name} must be an ISO 8601 time with an offset, got {text!r}"
        ) from exc


def _numbers(value: object, name: str) -> list[int]:
    items = require_list(value, field=PREFIX + name)
    return [require_positive_int(item, field=PREFIX + name) for item in items]


def read_run(value: object, name: str, extra: tuple[str, ...] = ()) -> _Run | None:
    if value is None:
        return None
    fields = record_fields(value, name, _RUN_KEYS + extra)
    conclusion = fields["conclusion"]
    if conclusion is not None:
        conclusion = matching(conclusion, f"{name}.conclusion", CONCLUSION)
    contained = "contained_in_base" in extra and require_bool_value(
        fields["contained_in_base"], field=f"{PREFIX}{name}.contained_in_base"
    )
    return _Run(
        conclusion,
        _time(fields["started_at"], f"{name}.started_at"),
        matching(fields["commit"], f"{name}.commit", COMMIT),
        contained,
    )


def read_collisions(value: object) -> list[str]:
    """Return the surfaces on which the version already exists."""
    fields = record_fields(value, "collisions", tuple(SURFACES))
    return [
        key
        for key in SURFACES
        if require_bool_value(fields[key], field=f"{PREFIX}collisions.{key}")
    ]


def _read_record(record: object) -> _Record:
    fields = record_fields(record, "", _RECORD_KEYS)
    fragments = require_list(fields["fragments"], field=f"{PREFIX}fragments")
    return _Record(
        version_field(fields["version_at_base"], "version_at_base"),
        version_field(fields["selected_version"], "selected_version"),
        matching(fields["release_base"], "release_base", COMMIT),
        _numbers(fields["release_blockers"], "release_blockers"),
        _numbers(fields["release_pull_requests"], "release_pull_requests"),
        [require_str_value(item, field=f"{PREFIX}fragments") for item in fragments],
        read_run(fields["scheduled_tests"], "scheduled_tests", ("contained_in_base",)),
        read_run(fields["push_tests"], "push_tests"),
        read_run(fields["confidential_content"], "confidential_content"),
        read_collisions(fields["collisions"]),
    )


def _holds(record: _Record) -> list[str]:
    reasons: list[str] = []
    for label, numbers in (
        ("open release-blocker issue", record.release_blockers),
        ("open release pull request", record.release_pull_requests),
    ):
        if numbers:
            reasons.append(f"{label} {', '.join(f'#{number}' for number in numbers)}")
    return reasons


def unsuccessful(label: str, conclusion: str | None) -> list[str]:
    """Why *label* is not a success: no *conclusion* yet, or one other than ``success``."""
    if conclusion is None:
        return [f"{label} has not finished"]
    if conclusion != "success":
        return [f"{label} concluded {conclusion}"]
    return []


def _unproven_scheduled(run: _Run | None, base: str, now: datetime) -> list[str]:
    label = "scheduled Tests run"
    if run is None:
        return [f"no {label} on main"]
    reasons = unsuccessful(label, run.conclusion)
    if now - run.started_at > _MAX_SCHEDULED_AGE:
        started = rfc3339_from_datetime(run.started_at)
        reasons.append(f"{label} started {started}, more than 26 hours ago")
    if not run.contained_in_base:
        reasons.append(
            f"{label} commit {run.commit[:12]} is not contained in release base {base[:12]}"
        )
    return reasons


def _unproven_on_base(label: str, run: _Run | None, base: str) -> list[str]:
    if run is None:
        return [f"no {label} on main"]
    reasons = unsuccessful(label, run.conclusion)
    if run.commit != base:
        reasons.append(f"{label} ran on {run.commit[:12]}, not release base {base[:12]}")
    return reasons


def existing(version: StableVersion, surfaces: list[str]) -> str:
    """Say on which *surfaces* the version already exists."""
    taken = ", ".join(SURFACES[key].format(version) for key in surfaces)
    return f"{version} already exists as {taken}"


def _first_outcome(record: _Record, version: StableVersion, now: datetime) -> tuple[str, str]:
    holds = _holds(record)
    if holds:
        return "hold", "; ".join(holds)
    if not record.fragments:
        return "quiet-skip", f"no changelog fragment is selected for {version}"
    base = record.release_base
    unproven = [
        *_unproven_scheduled(record.scheduled_tests, base, now),
        *_unproven_on_base("Tests push run", record.push_tests, base),
        *_unproven_on_base("Confidential content run", record.confidential_content, base),
    ]
    if unproven:
        return "skip-for-cause", f"main is not proven green: {'; '.join(unproven)}"
    if record.collisions:
        return "fail", existing(version, record.collisions)
    return "proceed", f"main is proven green and {version} collides with nothing"
