"""Doctor freshness stamp -- "when did doctor last bless this environment?"

``booley doctor`` is the diagnosis command, but nothing prompted a re-run
between diagnoses: an environment could drift for weeks (stale sandbox wheel,
reissued Sandbox spec, edited ``booley.toml``) and burn a multi-hour ticket
sweep before anyone thought to re-run doctor. The stamp closes that gap cheaply.

On every doctor run in the main checkout that ends with **zero FAILs and zero active WARNs**, doctor
records a timestamp plus an environment fingerprint into the Main Booley Directory
at ``<booley_dir>/runtime/doctor_stamp.json`` (beside the developer probe and
the slot store -- the same bookkeeping home as Job admission,
bind-mounted into the Sandbox, so a host-written stamp is readable in-container
and vice versa). The init advisory and the health record then check the stamp in
microseconds -- no docker round-trips -- and emit a prominent advisory when
doctor's blessing has gone stale or the fingerprint no longer matches the
config on disk.

The fingerprint deliberately contains only values both launch contexts compute alike:
the ``booley.toml`` and ``doctor-waivers.toml`` hashes (they ride the bind mounts) and
the issued Sandbox spec digest (the host's issued record, an issued Sandbox's
``BOOLEY_SPEC_DIGEST``). A hand-written Sandbox has none. The package version is recorded
separately and must match across contexts. Immutable image identity and deep
completeness belong to the independent evidence policy in ``doctor_deep``; plain
stamp writes never replace that record.

Everything here is advisory and fail-soft by contract: a missing, corrupt, or
unwritable stamp must never block doctor, a session, or a ticket run.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from booley.audit.health import HEALTHY_MAX_AGE_DAYS
from booley.core import booley_dir_parts
from booley.core.booley_dir import create_common_folder, resolve_main_checkout_root
from booley.core.boundary import as_str
from booley.core.differences import format_differences
from booley.core.file_hash import file_sha256_or_none
from booley.core.sandbox_detection import sandbox_doctor
from booley.core.sharing_retry import is_transient_read_error, read_file_bytes, replace_file
from booley.core.timefmt import format_age, format_human_date, parse_timestamp, utc_now_rfc3339
from booley.runtime import runtime_context, sandbox_spec

# A clean doctor run older than this is considered stale. One week matches
# the cadence at which sandbox images and agent CLIs realistically drift.
MAX_AGE_DAYS = HEALTHY_MAX_AGE_DAYS
_VERSION_WARNING_SEPARATOR = "=" * 72


@dataclass(frozen=True)
class StampAdvisory:
    """Plain stamp guidance plus its user-action semantics."""

    message: str
    requires_action: bool = False


def stamp_path(booley_dir: Path) -> Path:
    """Location of the stamp inside project runtime state.

    Lives beside the developer probe and the slot store
    (``common/runtime/jobs/slots``) -- container-lifetime bookkeeping that both
    contexts reach through the Booley Directory bind mount.
    """
    return booley_dir_parts.DOCTOR_STAMP.under(booley_dir)


def compute_fingerprint(booley_dir: Path, project_root: Path) -> dict[str, str | None]:
    """Hash the config inputs whose drift should invalidate the stamp.

    The stamp describes the Sandbox and installed package, not one checkout's
    code (ADR 0082), so *booley_dir* is the Main Booley Directory and the issued
    spec is the main checkout's, never a linked worktree's.
    """
    return {
        "booley_toml_sha256": file_sha256_or_none(booley_dir_parts.BOOLEY_TOML.under(booley_dir)),
        "doctor_waivers_sha256": file_sha256_or_none(
            booley_dir_parts.DOCTOR_WAIVERS_TOML.under(booley_dir)
        ),
        "sandbox_spec_sha256": _sandbox_spec_sha256(project_root),
    }


def _sandbox_spec_sha256(project_root: Path) -> str | None:
    """Digest of the issued Sandbox spec as this venue sees it, or ``None``."""
    location = runtime_context.runtime_location()
    if location is runtime_context.RuntimeLocation.ISSUED_SANDBOX:
        return os.environ.get(sandbox_spec.SPEC_DIGEST_ENV)
    if location is runtime_context.RuntimeLocation.HAND_WRITTEN_SANDBOX:
        return None  # Booley issued no spec for it.
    # The Session package depends on this one, so read the record's digest from its store.
    store = sandbox_spec.issued_spec_store(
        RuntimeError, lambda _path, _root: "reissue the Sandbox spec with `booley init`"
    )
    try:
        document = store.read(str(resolve_main_checkout_root(project_root).resolve(strict=True)))
    except (OSError, RuntimeError):
        return None
    return as_str((document or {}).get("spec_sha256"))


def record_clean_run(booley_dir: Path, project_root: Path, *, deep: bool) -> Path | None:
    """Atomically record a fully clean Doctor run; returns the file written.

    Fail-soft: a read-only or missing Booley Directory returns None rather than
    turning a green doctor run red.
    """
    import booley

    path = stamp_path(booley_dir)
    payload = {
        "passed_at": utc_now_rfc3339(),
        "deep": bool(deep),
        "runtime": "session-runtime" if runtime_context.inside_session_runtime() else "host",
        "booley_version": booley.__version__,
        "fingerprint": compute_fingerprint(booley_dir, project_root),
    }
    try:
        create_common_folder(booley_dir)
        path.parent.mkdir(parents=True, exist_ok=True)
        # tmp + rename so a concurrent reader never sees a partial file.
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(payload) + "\n", encoding="utf-8")
        replace_file(tmp, path)
    except OSError:
        return None
    return path


def load_stamp(booley_dir: Path) -> dict | None:
    """The recorded stamp dict, or None when absent/corrupt.

    A Windows sharing error that outlasts the read retry budget raises: a stamp
    held by a concurrent writer is unreadable, not absent.
    """
    try:
        raw = read_file_bytes(stamp_path(booley_dir))
    except OSError as exc:
        if is_transient_read_error(exc):
            raise
        return None
    try:
        data = json.loads(raw.decode("utf-8"))
    except (json.JSONDecodeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _version_drift_message(stamp: dict) -> str | None:
    """Describe package drift since the stamped Doctor run, if any."""
    import booley

    stamped_version = stamp.get("booley_version")
    if stamped_version == booley.__version__:
        return None
    previous = str(stamped_version) if stamped_version else "unknown"
    return "\n".join(
        (
            _VERSION_WARNING_SEPARATOR,
            f"WARNING: Booley version changed from {previous} to {booley.__version__}.",
            "ACTION REQUIRED: Invoke /booley-heal",
            _VERSION_WARNING_SEPARATOR,
        )
    )


def _fingerprint_differences(recorded: object, current: dict[str, str | None]) -> str:
    """Render trusted fingerprint fields or one bounded malformed-record marker."""
    if (
        not isinstance(recorded, dict)
        or set(recorded) != set(current)
        or any(value is not None and not isinstance(value, str) for value in recorded.values())
    ):
        return format_differences(
            {"recorded_fingerprint": "<malformed>"}, {"recorded_fingerprint": current}
        )
    return format_differences(recorded, current)


def check_stamp_advisory(
    booley_dir: Path,
    project_root: Path,
    *,
    max_age_days: int = MAX_AGE_DAYS,
    now: datetime | None = None,
) -> StampAdvisory | None:
    """Plain advisory metadata, or None when doctor's blessing is current.

    Conditions are evaluated strongest first: a missing/corrupt stamp, an
    unreadable timestamp, package-version drift, config drift, then age beyond
    *max_age_days*.
    """
    unreadable: str | None = None
    try:
        stamp = load_stamp(booley_dir)
    except OSError as exc:
        stamp = None
        unreadable = f"the recorded `booley doctor` stamp could not be read ({exc})"
    if stamp is None:
        return StampAdvisory(
            unreadable
            or "no warning-free `booley doctor` run is stamped -- Doctor records "
            "freshness only after zero FAILs and zero active WARNs; resolve or "
            f"waive the warnings, then re-run {sandbox_doctor()}"
        )

    try:
        passed_at = parse_timestamp(str(stamp.get("passed_at")))
    except ValueError:
        # An unparsable timestamp is as good as no stamp.
        return StampAdvisory(
            f"the recorded `booley doctor` stamp is unreadable -- re-run {sandbox_doctor()}"
        )
    passed_on = format_human_date(passed_at)

    if version_message := _version_drift_message(stamp):
        return StampAdvisory(version_message, requires_action=True)

    recorded_fingerprint = stamp.get("fingerprint")
    current_fingerprint = compute_fingerprint(booley_dir, project_root)
    if recorded_fingerprint != current_fingerprint:
        differences = _fingerprint_differences(recorded_fingerprint, current_fingerprint)
        return StampAdvisory(
            f"Doctor config or the issued Sandbox spec changed since the last clean "
            f"`booley doctor` run ({passed_on}; {differences}) -- re-run {sandbox_doctor()}"
        )

    age_days = ((now or datetime.now(tz=UTC)) - passed_at).days
    if age_days > max_age_days:
        return StampAdvisory(
            f"last clean `booley doctor` run was {format_age(passed_at, now=now)} "
            f"({passed_on}) -- re-run {sandbox_doctor()}"
        )
    return None


def check_stamp(
    booley_dir: Path,
    project_root: Path,
    *,
    max_age_days: int = MAX_AGE_DAYS,
    now: datetime | None = None,
) -> str | None:
    """Plain advisory message, or None when doctor's blessing is current."""
    advisory = check_stamp_advisory(booley_dir, project_root, max_age_days=max_age_days, now=now)
    return advisory.message if advisory else None
