"""Ownership-aware reconciliation of agent skill links.

The public interface hides source discovery, precedence, ownership metadata,
POSIX symlinks, and Windows junctions. Host setup and Sandbox startup
only choose roots and render the returned report.
"""

from __future__ import annotations

import errno
import json
import os
import stat
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from uuid import uuid4

from booley.config.feature_flags import feature_enabled
from booley.core.boundary import BoundaryError, require_dict, require_int, require_str
from booley.core.path_links import is_link_or_junction
from booley.runtime.platform_paths import IS_WINDOWS

MANIFEST_FILENAME = ".booley-skill-links.json"
QA_MANIFEST_FILENAME = ".booley-qa-skill-links.json"
_MANIFEST_VERSION = 1

SourceKind = Literal["packaged"]
Outcome = Literal["created", "adopted", "retargeted", "removed", "unchanged", "conflict", "error"]


@dataclass(frozen=True)
class SkillLinkEvent:
    """One per-name reconciliation outcome."""

    name: str
    outcome: Outcome
    source_kind: SourceKind | None
    entry_path: Path
    previous_target: str | None = None
    desired_target: str | None = None
    detail: str = ""

    @property
    def failed(self) -> bool:
        """Whether this event needs user attention."""
        return self.outcome in {"conflict", "error"}

    @property
    def changed(self) -> bool:
        """Whether this event changed a link or its ownership record."""
        return self.outcome in {"created", "adopted", "retargeted", "removed"}


@dataclass(frozen=True)
class SkillLinkReport:
    """Complete reconciliation result; a fatal report made no changes."""

    events: tuple[SkillLinkEvent, ...] = ()
    diagnostics: tuple[str, ...] = ()
    fatal: str | None = None

    def count(self, outcome: Outcome) -> int:
        """Return the number of events with *outcome*."""
        return sum(event.outcome == outcome for event in self.events)

    @property
    def failed(self) -> bool:
        """Whether reconciliation needs user or operator attention."""
        return bool(self.fatal or self.diagnostics or any(event.failed for event in self.events))


@dataclass(frozen=True)
class _Desired:
    name: str
    source_kind: SourceKind
    path: Path
    target: str


@dataclass(frozen=True)
class _Record:
    name: str
    source_kind: SourceKind
    target: str


@dataclass(frozen=True)
class _Entry:
    kind: Literal["missing", "link", "foreign"]
    target: str | None = None


@dataclass(frozen=True)
class _Action:
    event: SkillLinkEvent
    operation: Literal["none", "create", "replace", "remove"]
    expected: _Entry
    record_after: _Record | None
    record_on_failure: _Record | None


#: Packaged skill name -> the Feature Flag that withholds it (ADR 0095).
GATED_SKILLS: dict[str, str] = {"booley-reviewed-commit": "reviewed-commits"}


def withheld_skills(features: frozenset[str]) -> frozenset[str]:
    """The gated packaged skills whose Feature Flag *features* leaves off."""
    return frozenset(
        name for name, flag in GATED_SKILLS.items() if not feature_enabled(flag, features)
    )


def _name_key(name: str) -> str:
    return os.path.normcase(name)


def _strip_windows_namespace(value: str) -> str:
    if value.startswith("\\\\?\\") or value.startswith("\\??\\"):
        return value[4:]
    return value


def _normalize_target(value: str | Path, *, parent: Path | None = None) -> str:
    raw = _strip_windows_namespace(os.fspath(value))
    if parent is not None and not Path(raw).is_absolute():
        raw = os.path.join(str(parent), raw)  # noqa: PTH118 - lexical path handling
    return os.path.normcase(os.path.abspath(os.path.normpath(raw)))  # noqa: PTH100


def _occupied(path: Path) -> bool:
    try:
        path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return False
    return True


def _read_entry(path: Path) -> _Entry:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return _Entry("missing")
    if not is_link_or_junction(info):
        return _Entry("foreign")
    try:
        raw = os.readlink(path)  # noqa: PTH115 - target may be dangling
    except OSError as exc:
        if exc.errno == errno.EINVAL or getattr(exc, "winerror", None) in (4390, 4392, 4393, 4394):
            return _Entry("foreign")
        raise
    return _Entry("link", _normalize_target(raw, parent=path.parent))


def _regular_directory(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISDIR(info.st_mode) and not is_link_or_junction(info)


def _regular_file(path: Path) -> bool:
    try:
        return stat.S_ISREG(path.lstat().st_mode)
    except FileNotFoundError:
        return False


def _discover_source(
    root: Path,
    *,
    manifest_name: str,
    desired_names: frozenset[str] | None,
    withheld: frozenset[str],
) -> tuple[dict[str, _Desired], str | None]:
    try:
        metadata = root.lstat()
        if not stat.S_ISDIR(metadata.st_mode):
            return {}, f"packaged skills path is not a directory: {root}"
        children = sorted(root.iterdir(), key=lambda path: _name_key(path.name))
        return _discover_children(
            children, manifest_name=manifest_name, desired_names=desired_names, withheld=withheld
        )
    except FileNotFoundError:
        return {}, f"packaged skills directory is missing: {root}"
    except OSError as exc:
        return {}, f"cannot inspect packaged skills directory {root}: {exc}"


def _discover_children(
    children: list[Path],
    *,
    manifest_name: str,
    desired_names: frozenset[str] | None,
    withheld: frozenset[str],
) -> tuple[dict[str, _Desired], str | None]:
    desired: dict[str, _Desired] = {}
    reserved = _name_key(manifest_name)
    allowed = None if desired_names is None else {_name_key(name) for name in desired_names}
    withheld_keys = {_name_key(name) for name in withheld}
    for child in children:
        if not _regular_directory(child) or not _regular_file(child / "SKILL.md"):
            continue
        if _name_key(child.name) == reserved:
            return {}, f"reserved skill name {child.name!r} in packaged source"
        key = _name_key(child.name)
        if (allowed is not None and key not in allowed) or key in withheld_keys:
            continue
        if key in desired:
            return {}, f"duplicate skill name {child.name!r} in packaged source"
        desired[key] = _Desired(child.name, "packaged", child, _normalize_target(child))
    return desired, None


def _load_manifest(target_dir: Path, manifest_name: str) -> tuple[dict[str, _Record], str | None]:
    manifest = target_dir / manifest_name
    if not _occupied(manifest):
        return {}, None
    if not _regular_file(manifest):
        return {}, f"skill-link manifest is not a regular file: {manifest}"
    try:
        raw = json.loads(manifest.read_text(encoding="utf-8"))
        return _parse_manifest(raw, manifest_name=manifest_name), None
    except (BoundaryError, json.JSONDecodeError, OSError, UnicodeError) as exc:
        return {}, f"cannot read skill-link manifest {manifest}: {exc}"


def _parse_manifest(raw: object, *, manifest_name: str = MANIFEST_FILENAME) -> dict[str, _Record]:
    document = require_dict(raw, field="skill-link manifest")
    version = require_int(document.get("version"), field="skill-link manifest version")
    if version != _MANIFEST_VERSION:
        raise BoundaryError(f"unsupported skill-link manifest version {version}")
    links = require_dict(document.get("links"), field="skill-link manifest links")
    records: dict[str, _Record] = {}
    for name, value in links.items():
        _validate_manifest_name(name, manifest_name=manifest_name)
        record = require_dict(value, field=f"skill-link manifest entry {name!r}")
        source_kind = require_str(record, "source_kind")
        if source_kind != "packaged":
            raise BoundaryError(f"invalid source_kind for skill-link manifest entry {name!r}")
        target = require_str(record, "target")
        _validate_manifest_target(name, target)
        key = _name_key(name)
        if key in records:
            raise BoundaryError(f"duplicate skill-link manifest name {name!r}")
        records[key] = _Record(name, source_kind, _normalize_target(target))
    return records


def _validate_manifest_name(name: object, *, manifest_name: str = MANIFEST_FILENAME) -> None:
    if not isinstance(name, str) or not name:
        raise BoundaryError("skill-link manifest names must be non-empty strings")
    if name in {".", ".."} or "/" in name or "\\" in name:
        raise BoundaryError(f"invalid skill-link manifest name {name!r}")
    if _name_key(name) == _name_key(manifest_name):
        raise BoundaryError(f"reserved skill-link manifest name {name!r}")


def _validate_manifest_target(name: str, target: str) -> None:
    if not target or not Path(target).is_absolute():
        raise BoundaryError(f"target for skill-link manifest entry {name!r} must be absolute")
    if target != _normalize_target(target):
        raise BoundaryError(f"target for skill-link manifest entry {name!r} must be normalized")


def _target_entries(
    target_dir: Path, manifest_name: str
) -> tuple[dict[str, tuple[str, _Entry]], str | None]:
    if not _occupied(target_dir):
        return {}, None
    if not _regular_directory(target_dir):
        return {}, f"skills target is not a directory: {target_dir}"
    try:
        children = list(target_dir.iterdir())
        entries = {
            _name_key(child.name): (child.name, _read_entry(child))
            for child in children
            if child.name != manifest_name
        }
    except OSError as exc:
        return {}, f"cannot inspect skills target {target_dir}: {exc}"
    return entries, None


def _event(
    name: str,
    outcome: Outcome,
    target_dir: Path,
    desired: _Desired | None,
    entry: _Entry,
    detail: str = "",
) -> SkillLinkEvent:
    return SkillLinkEvent(
        name=name,
        outcome=outcome,
        source_kind=None if desired is None else desired.source_kind,
        entry_path=target_dir / name,
        previous_target=entry.target,
        desired_target=None if desired is None else desired.target,
        detail=detail,
    )


def _record_for(desired: _Desired | None) -> _Record | None:
    if desired is None:
        return None
    return _Record(desired.name, desired.source_kind, desired.target)


def _plan_recorded(
    target_dir: Path,
    record: _Record,
    desired: _Desired | None,
    entry: _Entry,
    *,
    allow_retarget: bool,
) -> _Action | None:
    if entry.kind == "missing":
        return _plan_missing_recorded(target_dir, record, desired, entry)
    if entry.kind != "link" or entry.target != record.target:
        event = _event(
            record.name,
            "conflict",
            target_dir,
            desired,
            entry,
            _not_booleys(target_dir / record.name),
        )
        return _Action(event, "none", entry, None, None)
    if desired is None:
        event = _event(record.name, "removed", target_dir, None, entry)
        return _Action(event, "remove", entry, None, record)
    if entry.target == desired.target:
        event = _event(desired.name, "unchanged", target_dir, desired, entry)
        return _Action(event, "none", entry, _record_for(desired), record)
    if not allow_retarget:
        # ``--force`` stays in the hint: harness/setup/skills.py passes
        # ``allow_retarget=ctx.force``, so it is the authority to retarget a
        # managed link. It is not a Sandbox Image rebuild.
        event = _event(
            desired.name,
            "conflict",
            target_dir,
            desired,
            entry,
            f"`{target_dir / desired.name}` is Booley's link to another skill source; "
            "rerun `booley bootstrap --force` to relink it",
        )
        return _Action(event, "none", entry, record, record)
    event = _event(desired.name, "retargeted", target_dir, desired, entry)
    return _Action(event, "replace", entry, _record_for(desired), record)


def _plan_missing_recorded(
    target_dir: Path, record: _Record, desired: _Desired | None, entry: _Entry
) -> _Action:
    if desired is None:
        event = _event(
            record.name, "removed", target_dir, None, entry, "recorded link was already absent"
        )
        return _Action(event, "none", entry, None, None)
    event = _event(desired.name, "created", target_dir, desired, entry)
    return _Action(event, "create", entry, _record_for(desired), None)


def _not_booleys(entry_path: Path) -> str:
    return (
        f"`{entry_path}` is not Booley's: rename it if it is your own skill, "
        "delete it if it is a dangling link, then rerun `booley bootstrap`"
    )


def _plan_unrecorded(
    target_dir: Path,
    desired: _Desired | None,
    entry_name: str,
    entry: _Entry,
    *,
    adopt_unrecorded: bool,
) -> _Action | None:
    if desired is None:
        return None
    if entry.kind == "missing":
        event = _event(desired.name, "created", target_dir, desired, entry)
        return _Action(event, "create", entry, _record_for(desired), None)
    if adopt_unrecorded and entry.kind == "link" and entry.target == desired.target:
        event = _event(desired.name, "adopted", target_dir, desired, entry)
        return _Action(event, "none", entry, _record_for(desired), None)
    event = _event(
        entry_name, "conflict", target_dir, desired, entry, _not_booleys(target_dir / entry_name)
    )
    return _Action(event, "none", entry, None, None)


def _plan_actions(
    target_dir: Path,
    desired: dict[str, _Desired],
    records: dict[str, _Record],
    entries: dict[str, tuple[str, _Entry]],
    *,
    allow_retarget: bool,
    adopt_unrecorded: bool,
) -> list[_Action]:
    actions: list[_Action] = []
    for key in sorted(desired.keys() | records.keys() | entries.keys()):
        wanted = desired.get(key)
        record = records.get(key)
        named = record or wanted
        entry_name, entry = entries.get(key, (named.name if named else key, _Entry("missing")))
        action = (
            _plan_recorded(target_dir, record, wanted, entry, allow_retarget=allow_retarget)
            if record
            else _plan_unrecorded(
                target_dir, wanted, entry_name, entry, adopt_unrecorded=adopt_unrecorded
            )
        )
        if action is not None:
            actions.append(action)
    return actions


def _make_link(link: Path, target: Path) -> None:
    if IS_WINDOWS:
        result = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target.absolute())],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode:
            raise OSError(result.stderr.strip() or result.stdout.strip() or "mklink failed")
        return
    link.symlink_to(os.path.relpath(target, link.parent))


def _remove_link(link: Path) -> None:
    if IS_WINDOWS and not link.is_symlink() and is_link_or_junction(link, fail_closed=False):
        link.rmdir()
    else:
        link.unlink()


def _unique_path(parent: Path, prefix: str) -> Path:
    for _ in range(16):
        candidate = parent / f"{prefix}{uuid4().hex}"
        if not _occupied(candidate):
            return candidate
    raise OSError(f"could not allocate temporary skill-link path under {parent}")


def _apply_action(action: _Action) -> tuple[SkillLinkEvent, _Record | None]:
    if action.operation == "none":
        return action.event, action.record_after
    try:
        current = _read_entry(action.event.entry_path)
    except OSError as exc:
        return _error_event(action, f"cannot recheck entry: {exc}"), action.record_on_failure
    if current != action.expected:
        detail = (
            f"`{action.event.entry_path}` changed while Booley was linking it; "
            "rerun `booley bootstrap`"
        )
        event = _event(
            action.event.name, "conflict", action.event.entry_path.parent, None, current, detail
        )
        return event, None
    try:
        _perform_action(action)
    except OSError as exc:
        return _error_event(action, str(exc)), action.record_on_failure
    return action.event, action.record_after


def _perform_action(action: _Action) -> None:
    link = action.event.entry_path
    desired = action.event.desired_target
    if action.operation == "create":
        assert desired is not None
        _make_link(link, Path(desired))
    elif action.operation == "replace":
        assert desired is not None
        _remove_link(link)
        _make_link(link, Path(desired))
    else:
        _remove_link(link)


def _error_event(action: _Action, detail: str) -> SkillLinkEvent:
    event = action.event
    return SkillLinkEvent(
        event.name,
        "error",
        event.source_kind,
        event.entry_path,
        event.previous_target,
        event.desired_target,
        detail,
    )


def _manifest_payload(records: dict[str, _Record]) -> str:
    links = {
        record.name: {"source_kind": record.source_kind, "target": record.target}
        for _, record in sorted(records.items())
    }
    return json.dumps({"version": _MANIFEST_VERSION, "links": links}, indent=2) + "\n"


def _write_manifest(
    target_dir: Path, records: dict[str, _Record], manifest_name: str
) -> tuple[str, ...]:
    manifest = target_dir / manifest_name
    temporary = _unique_path(target_dir, f".{manifest_name}.tmp-")
    diagnostics: list[str] = []
    try:
        temporary.write_text(_manifest_payload(records), encoding="utf-8")
        temporary.replace(manifest)
    except OSError as exc:
        diagnostics.append(f"could not write skill-link manifest {manifest}: {exc}")
    finally:
        if _occupied(temporary):
            try:
                temporary.unlink()
            except OSError as exc:
                diagnostics.append(f"temporary manifest remains at {temporary}: {exc}")
    return tuple(diagnostics)


def _preflight(
    target_dir: Path,
    packaged_dir: Path,
    *,
    manifest_name: str,
    desired_names: frozenset[str] | None,
    withheld: frozenset[str],
) -> tuple[dict[str, _Desired], dict[str, _Record], dict[str, tuple[str, _Entry]], str | None]:
    packaged, error = _discover_source(
        packaged_dir, manifest_name=manifest_name, desired_names=desired_names, withheld=withheld
    )
    if error:
        return {}, {}, {}, error
    records, error = _load_manifest(target_dir, manifest_name)
    if error:
        return {}, {}, {}, error
    entries, error = _target_entries(target_dir, manifest_name)
    return packaged, records, entries, error


def reconcile_skill_links(
    target_dir: Path,
    packaged_dir: Path,
    *,
    dry_run: bool = False,
    allow_retarget: bool = False,
    manifest_name: str = MANIFEST_FILENAME,
    desired_names: frozenset[str] | None = None,
    adopt_unrecorded: bool = True,
    withheld: frozenset[str] = frozenset(),
) -> SkillLinkReport:
    """Converge one agent skills directory while preserving foreign entries.

    ``allow_retarget`` is explicit authority to replace a manifest-owned link.
    A *withheld* name is not desired, so a manifest-owned link to it is removed.
    A fatal report guarantees that no filesystem mutation occurred.
    """
    desired, records, entries, fatal = _preflight(
        target_dir,
        packaged_dir,
        manifest_name=manifest_name,
        desired_names=desired_names,
        withheld=withheld,
    )
    if fatal:
        return SkillLinkReport(fatal=fatal)
    actions = _plan_actions(
        target_dir,
        desired,
        records,
        entries,
        allow_retarget=allow_retarget,
        adopt_unrecorded=adopt_unrecorded,
    )
    if dry_run:
        return SkillLinkReport(events=tuple(action.event for action in actions))
    return _apply_actions(target_dir, records, actions, manifest_name=manifest_name)


def _apply_actions(
    target_dir: Path,
    records: dict[str, _Record],
    actions: list[_Action],
    *,
    manifest_name: str = MANIFEST_FILENAME,
) -> SkillLinkReport:
    if not actions:
        return SkillLinkReport()
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return SkillLinkReport(fatal=f"cannot create skills target {target_dir}: {exc}")
    updated = dict(records)
    diagnostics: list[str] = []
    events: list[SkillLinkEvent] = []
    for action in actions:
        event, record_after = _apply_action(action)
        events.append(event)
        key = _name_key(event.name)
        if record_after is None:
            updated.pop(key, None)
        else:
            updated[key] = record_after
    if updated != records:
        diagnostics.extend(_write_manifest(target_dir, updated, manifest_name))
    return SkillLinkReport(tuple(events), tuple(diagnostics))
