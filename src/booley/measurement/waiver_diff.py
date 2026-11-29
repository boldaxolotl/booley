"""Coverage waiver entries added and removed between the Base and the measured commit (ADR 0097).

Contract for the caller (:func:`booley.measurement.run_view.run_view`, only while
``coverage-waivers-v2`` is on): pass the rules diff of the same commits to
:func:`waiver_diff`, and read the amber reason with :func:`waiver_amber`.

Everything reads Git objects, never a working tree, and only reports. Each side reads
``[coverage.waivers]`` from its own commit. An entry is identified by waiver file
(relative to the waiver directory), point id and Target scope. A configuration,
directory or changed file that cannot be read is reported as unreadable, because a
loosening cannot be ruled out.
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from booley.config.coverage_waiver_inputs import (
    CoverageWaiverConfig,
    approval_record_has_required_strings,
    parse_coverage_waiver_config,
)
from booley.core.boundary import as_str, require_dict, require_list
from booley.flows.sim.coverage_waiver_entries import UNCONVERTED_CODE, parse_waiver_entries
from booley.measurement.rules_diff import AmberReason, RulesDiff, commit_file
from booley.measurement.run_key import KeyedCommit, booley_dir_at
from booley.runtime.commit_export import has_commit, versioned_booley_dir
from booley.runtime.pinned_history import FileCommitError, raw_git, tree_rows

_BASE = "base commit"
_MEASURED = "measured commit"
_INCOMPLETE = "approval records are incomplete"
_FILE_MODES = (b"100644", b"100755")
_GITLINK_MODE = b"160000"


@dataclass(frozen=True)
class WaiverChange:
    """One waiver entry added or removed since the Base."""

    waiver_file: str  # relative to the waiver directory
    point_id: str
    target: str | None  # None: all Targets
    reason: str
    justification: str


@dataclass(frozen=True)
class WaiverDiff:
    """What changed in the coverage waivers between the Base and the measured commit."""

    added: tuple[WaiverChange, ...]
    removed: tuple[WaiverChange, ...]
    unreadable: tuple[tuple[str, str], ...]  # (file, why): an added waiver of unknown content


@dataclass(frozen=True)
class _Side:
    """Where one side keeps its configuration."""

    label: str
    rtl_commit: str | None
    repository: Path  # the repository holding the configuration
    commit: str
    versioned: bool  # the Booley Directory is the repository root


@dataclass(frozen=True)
class _Location:
    """A directory of one commit, after following the submodules on its path."""

    repository: Path
    commit: str
    path: str  # "" is the commit's root tree
    objects: bool = True  # False: the submodule's objects are missing


class _UnreadableError(Exception):
    """A configuration or directory (``name``) that cannot be read."""

    def __init__(self, name: str, why: str) -> None:
        super().__init__(why)
        self.name = name


class _NotComparedError(Exception):
    """A side needs a Base commit and there is none."""


# --- finding each side's waiver directory -------------------------------------------------


def _sides(
    repository: Path, keyed: KeyedCommit, base: str | None, rules: RulesDiff
) -> tuple[_Side, _Side] | None:
    """The Base and measured sides, or None when there is no Base to read."""
    if keyed.booley_commit is None:
        if base is None:
            return None
        return (
            _Side(_BASE, base, repository, base, False),
            _Side(_MEASURED, keyed.commit, repository, keyed.commit, False),
        )
    paired = versioned_booley_dir(repository)
    assert paired is not None  # rules_diff required it
    # A paired commit without its own Base is its own Base: the same configuration twice.
    paired_base = None if rules.paired_base is None else rules.paired_base.commit
    return (
        _Side(_BASE, base, paired, paired_base or keyed.booley_commit, True),
        _Side(_MEASURED, keyed.commit, paired, keyed.booley_commit, True),
    )


def _configuration(side: _Side) -> tuple[CoverageWaiverConfig | None, PurePosixPath]:
    """The side's ``[coverage.waivers]`` and its Booley Directory place."""
    name = "booley.toml"
    try:
        place = PurePosixPath() if side.versioned else booley_dir_at(side.repository, side.commit)
        for name in ((place / "booley.toml").as_posix(), (place / "pipeline.toml").as_posix()):
            raw = commit_file(side.repository, side.commit, name)
            if raw is not None:
                config = tomllib.loads(raw.decode("utf-8"))
                return parse_coverage_waiver_config(config), place
    except (ValueError, FileCommitError) as exc:
        raise _UnreadableError(name, str(exc)) from exc
    return None, place


def _locate(repository: Path, commit: str, path: PurePosixPath) -> _Location:
    """*path* of *commit*, inside the initialized submodule checkouts on the way."""
    parts = path.parts
    inner = 0  # the first part inside the current repository
    for end in range(1, len(parts) + 1):
        prefix = "/".join(parts[inner:end])
        fields = raw_git(repository, "ls-tree", "-z", commit, "--", prefix).split(maxsplit=3)
        if fields[:1] != [_GITLINK_MODE]:
            continue
        repository, commit, inner = repository / prefix, fields[2].decode("ascii"), end
        if not (repository / ".git").exists() or not has_commit(repository, commit):
            return _Location(repository, commit, "/".join(parts[end:]), objects=False)
    return _Location(repository, commit, "/".join(parts[inner:]))


def _directory(repository: Path, side: _Side) -> tuple[_Location, str] | None:
    """The side's waiver directory and its configured name; None when it has no waivers."""
    config, place = _configuration(side)
    if config is None:
        return None
    path = PurePosixPath(config.directory)
    if config.anchor == "rtl_repository":
        if side.rtl_commit is None:
            raise _NotComparedError
        holder, commit = repository, side.rtl_commit
    else:
        holder, commit, path = side.repository, side.commit, place / path
    try:
        return _locate(holder, commit, path), path.as_posix()
    except FileCommitError as exc:
        raise _UnreadableError(path.as_posix(), str(exc)) from exc


def _rows(directory: tuple[_Location, str] | None) -> dict[bytes, bytes]:
    """The ``.toml`` tree rows below the directory, and any submodule hiding inside it."""
    if directory is None:
        return {}
    location, name = directory
    if not location.objects:
        raise _UnreadableError(
            name, "submodule objects missing; run git submodule update --init and measure again"
        )
    spec = f"{location.commit}:{location.path}"
    try:
        kind = raw_git(location.repository, "cat-file", "-t", spec).strip()
    except FileCommitError:
        return {}  # the commit has no such directory
    if kind != b"tree":
        raise _UnreadableError(name, "not a directory")
    try:
        rows = tree_rows(location.repository, spec)
    except FileCommitError as exc:
        raise _UnreadableError(name, str(exc)) from exc
    return {
        file: row
        for file, row in rows.items()
        if file.endswith(b".toml") or row.startswith(_GITLINK_MODE)
    }


# --- reading the entries of one file ------------------------------------------------------

# An entry with its source-line digest; an approval record (v1) has none.
_Entry = tuple[WaiverChange, str | None]


def _approval_entries(raw: bytes, name: str) -> list[_Entry]:
    """The entries of an approval-record file; one incomplete record spoils the file."""
    document = tomllib.loads(raw.decode("utf-8"))  # the entry reader already parsed it
    entries: list[_Entry] = []
    for item in require_list(document.get("approval", []), field="approval"):
        record = require_dict(item, field="approval")
        if not approval_record_has_required_strings(record):
            raise ValueError(_INCOMPLETE)
        change = WaiverChange(
            name,
            str(record["point_id"]),
            as_str(record["target"]),
            str(record["reason"]),
            str(record["justification"]),
        )
        entries.append((change, None))
    if not entries:
        raise ValueError(_INCOMPLETE)
    return entries


def _entries(location: _Location, name: str, row: bytes | None, *, is_base: bool) -> list[_Entry]:
    """The entries of the file behind *row*; none when the side has no such file.

    Raises:
        ValueError: the file is not a readable waiver file.
        FileCommitError: Git cannot read it.
    """
    if row is None:
        return []
    mode, _kind, oid = row.split()
    if mode not in _FILE_MODES:
        raise ValueError("not a regular file")
    raw = raw_git(location.repository, "cat-file", "blob", oid.decode("ascii"))
    parsed, findings = parse_waiver_entries(raw, name)
    if is_base and [finding.code for finding in findings] == [UNCONVERTED_CODE]:
        return _approval_entries(raw, name)
    if findings:
        raise ValueError("; ".join(finding.message for finding in findings))
    return [
        (
            WaiverChange(name, entry.point_id, entry.target, entry.reason, entry.justification),
            entry.source_lines_sha256,
        )
        for entry in parsed
    ]


# --- comparing ----------------------------------------------------------------------------


def _missing_from(entries: list[_Entry], others: list[_Entry]) -> list[WaiverChange]:
    """The *entries* that no entry of *others* equals; an absent digest equals any."""
    return [
        change
        for change, digest in entries
        if not any(
            change == other and (digest is None or other_digest in (None, digest))
            for other, other_digest in others
        )
    ]


def _order(change: WaiverChange) -> tuple[str, str, str]:
    return change.waiver_file, change.point_id, change.target or ""


def _compare_files(
    directories: tuple[tuple[_Location, str] | None, ...], problems: dict[str, list[str]]
) -> tuple[list[WaiverChange], list[WaiverChange]]:
    """Added and removed entries of the files whose row differs between the two sides."""
    sides: list[dict[bytes, bytes]] = []
    for label, directory in zip((_BASE, _MEASURED), directories, strict=True):
        try:
            sides.append(_rows(directory))
        except _UnreadableError as exc:
            problems.setdefault(exc.name, []).append(f"{label}: {exc}")
    if len(sides) != len(directories):
        return [], []
    added: list[WaiverChange] = []
    removed: list[WaiverChange] = []
    for file in sorted(set(sides[0]) | set(sides[1])):
        if sides[0].get(file) == sides[1].get(file):
            continue  # identical bytes cannot loosen anything
        name = file.decode("utf-8", "replace")
        read: list[list[_Entry]] = []
        for label, directory, rows in zip((_BASE, _MEASURED), directories, sides, strict=True):
            row = rows.get(file)
            if directory is None:
                read.append([])
                continue
            try:
                read.append(_entries(directory[0], name, row, is_base=label == _BASE))
            except (ValueError, FileCommitError) as exc:
                problems.setdefault(name, []).append(f"{label}: {exc}")
        if len(read) == len(sides):
            added.extend(_missing_from(read[1], read[0]))
            removed.extend(_missing_from(read[0], read[1]))
    return added, removed


def waiver_diff(
    repository: Path, keyed: KeyedCommit, base: str | None, rules: RulesDiff
) -> WaiverDiff | None:
    """Compare the waiver entries of the measured commit with those of its Base.

    *base* is the RTL Base commit and *rules* the result of ``rules_diff`` for *keyed*,
    which carries the paired Base. None means no section: no needed Base, no waiver
    directory configured, or no change.
    """
    sides = _sides(repository, keyed, base, rules)
    if sides is None:
        return None
    directories: list[tuple[_Location, str] | None] = []
    problems: dict[str, list[str]] = {}
    for side in sides:
        try:
            directories.append(_directory(repository, side))
        except _NotComparedError:
            return None
        except _UnreadableError as exc:
            problems.setdefault(exc.name, []).append(f"{side.label}: {exc}")
    added: list[WaiverChange] = []
    removed: list[WaiverChange] = []
    if not problems:
        before, after = (None if found is None else found[0] for found in directories)
        if before == after:
            return None  # an unmoved pin or paired commit: nothing to read
        added, removed = _compare_files(tuple(directories), problems)
    if not (added or removed or problems):
        return None
    return WaiverDiff(
        tuple(sorted(added, key=_order)),
        tuple(sorted(removed, key=_order)),
        tuple((name, "; ".join(why)) for name, why in sorted(problems.items())),
    )


def waiver_amber(diff: WaiverDiff | None) -> tuple[AmberReason, ...]:
    """The amber reason of an added or unreadable waiver; removals add none."""
    if diff is None or not (diff.added or diff.unreadable):
        return ()
    return (AmberReason.WAIVERS_ADDED,)
