"""The Base of a measured commit: how it is chosen, what changed since, and config edits.

Contract for the caller (``booley measure``, #3507; rendering is #3505): resolve the
Base with :func:`resolve_base` (a Versioned Booley Directory's rules Base:
:func:`resolve_rules_base`), list what the commit changed since it with
:func:`changed_files`, then report which of those changes touch Booley configuration or
waiver files (:func:`config_edits`). Everything reads Git objects of the live RTL
repository, never its working tree, and only reports: nothing here blocks a measurement.
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from booley.config.coverage_waiver_inputs import parse_coverage_waiver_config
from booley.core.booley_dir import BOOLEY_DIR_NAME
from booley.runtime.commit_export import has_commit, versioned_booley_dir
from booley.runtime.pinned_history import FileCommitError, commit_file, raw_git

_GITLINK_MODE = "160000"
_CONSTRAINT_SUFFIXES = (".sdc", ".xdc")
_CONFIG_FILES = frozenset(
    ("booley.toml", "pipeline.toml", "tests.toml", "metrics.toml", "reviews.toml")
)
_WAIVER_DIR = "waivers/"


def is_constraint(path: str) -> bool:
    """Whether *path* is a timing constraint file (.sdc or .xdc, any case)."""
    return path.lower().endswith(_CONSTRAINT_SUFFIXES)


class BaseError(ValueError):
    """A ``--base`` that is not a commit or shares no history with the measured commit."""


class BaseChoice(StrEnum):
    """How the Base was chosen; the value is the human wording."""

    REMOTE_DEFAULT = "merge-base with origin/HEAD"
    LOCAL_MAIN = "merge-base with local main"
    REQUESTED = "--base, used as given"
    NORMALIZED = "--base, replaced by its merge-base with the measured commit"


# Tried in order; the first that resolves is the reference the default Base is cut from.
_DEFAULT_REFERENCES = (
    ("refs/remotes/origin/HEAD", "origin/HEAD", BaseChoice.REMOTE_DEFAULT),
    ("refs/heads/main", "local main", BaseChoice.LOCAL_MAIN),
)


@dataclass(frozen=True)
class Base:
    """The commit a measured commit is compared with, or why there is none."""

    commit: str | None  # full sha; None means "no base"
    choice: BaseChoice | None  # None only when no default reference exists
    requested: str | None  # the full sha ``--base`` named, when given
    no_base: str | None  # why there is no base; None when ``commit`` is set


def _rev(repository: Path, spec: str) -> str | None:
    """The commit *spec* names, or None when it does not resolve to one."""
    try:
        out = raw_git(
            repository,
            "rev-parse",
            "--verify",
            "--quiet",
            "--end-of-options",
            f"{spec}^{{commit}}",
        )
    except FileCommitError:
        return None
    return out.decode("ascii").strip()


def _merge_base(repository: Path, first: str, second: str) -> str | None:
    """The merge-base of two commits, or None when they share no history."""
    try:
        return raw_git(repository, "merge-base", first, second).decode("ascii").strip()
    except FileCommitError:
        return None


def _requested_base(repository: Path, commit: str, requested: str) -> Base:
    """Normalize a user-given ``--base`` to its merge-base with *commit*."""
    named = _rev(repository, requested)
    if named is None:
        raise BaseError(f"--base {requested}: not a commit in this repository")
    base = _merge_base(repository, named, commit)
    if base is None:
        raise BaseError(f"--base {requested}: shares no history with {commit[:12]}")
    choice = BaseChoice.REQUESTED if base == named else BaseChoice.NORMALIZED
    return _with_own_base_check(base, commit, choice, named)


def _with_own_base_check(
    base: str, commit: str, choice: BaseChoice | None, requested: str | None
) -> Base:
    """A commit that is its own base has no base."""
    if base == commit:
        return Base(
            None,
            choice,
            requested,
            f"the measured commit {commit[:12]} is its own base (it is on the base's history)",
        )
    return Base(base, choice, requested, None)


def resolve_base(repository: Path, commit: str, requested: str | None = None) -> Base:
    """Choose the Base of *commit* (a full commit id) in *repository*.

    Without *requested* the Base is the merge-base with ``origin/HEAD``, else with
    local ``main``; a commit on that branch itself has no Base, and so does a
    repository with neither reference. A *requested* revision is normalized to its
    merge-base with *commit*, and ``requested`` on the result names the revision.

    Raises:
        BaseError: *requested* is not a commit, or shares no history with *commit*.
    """
    if requested is not None:
        return _requested_base(repository, commit, requested)
    return _default_base(repository, commit, _DEFAULT_REFERENCES)


def resolve_rules_base(repository: Path, commit: str) -> Base:
    """Choose the rules Base of *commit* in a Versioned Booley Directory *repository*.

    As the default Base of :func:`resolve_base`, except that local ``main`` comes first
    when it holds commits ``origin/HEAD`` lacks: unpushed rules are still the rules the
    measured commit is compared with. ``--base`` never moves it.
    """
    local, remote = (
        _rev(repository, "refs/heads/main"),
        _rev(repository, "refs/remotes/origin/HEAD"),
    )
    if (
        local is not None
        and remote is not None
        and _merge_base(repository, local, remote) != local
    ):
        return _default_base(repository, commit, _DEFAULT_REFERENCES[::-1])
    return _default_base(repository, commit, _DEFAULT_REFERENCES)


def _default_base(
    repository: Path, commit: str, references: tuple[tuple[str, str, BaseChoice], ...]
) -> Base:
    """The merge-base of *commit* with the first of *references* that resolves."""
    for ref, label, choice in references:
        reference = _rev(repository, ref)
        if reference is None:
            continue
        base = _merge_base(repository, reference, commit)
        if base is None:
            return Base(None, choice, None, f"{label} shares no history with {commit[:12]}")
        return _with_own_base_check(base, commit, choice, None)
    return Base(None, None, None, "neither origin/HEAD nor local main exists")


@dataclass(frozen=True)
class ChangedFile:
    """One non-submodule path the commit changed since the Base."""

    path: str  # "/"-separated, relative to the checkout root
    status: str  # A, M, D or T (the ``git diff`` letter; renames are not detected)
    constraint: bool  # an .sdc or .xdc file: it constrains timing, so an edit matters


@dataclass(frozen=True)
class SubmoduleChange:
    """One submodule whose pinned commit moved: a single entry, never its files."""

    path: str
    old: str | None  # gitlink at the Base; None when added
    new: str | None  # gitlink at the measured commit; None when removed
    files: tuple[str, ...] | None  # changed paths inside, prefixed with ``path``; None = unknown


@dataclass(frozen=True)
class ChangedFiles:
    """What the measured commit changed since the Base, in Git's path order."""

    files: tuple[ChangedFile, ...]
    submodules: tuple[SubmoduleChange, ...]


def _split_nul(output: bytes) -> list[str]:
    return [os.fsdecode(part) for part in output.split(b"\0") if part]


def _submodule_files(
    repository: Path, path: str, old: str | None, new: str | None
) -> tuple[str, ...] | None:
    """Changed paths inside a submodule, or None when its objects are not available.

    Objects are looked for only in the initialized checkout at *path*, the same rule
    the commit export uses, so "unknown" means ``measure`` could not export it either.
    """
    inside = repository / path
    present = [oid for oid in (old, new) if oid is not None]
    if not (inside / ".git").exists() or not all(has_commit(inside, oid) for oid in present):
        return None
    if old is not None and new is not None:
        out = raw_git(inside, "diff-tree", "-r", "-z", "--name-only", "--no-renames", old, new)
    else:
        out = raw_git(inside, "ls-tree", "-r", "-z", "--name-only", present[0])
    return tuple(f"{path}/{name}" for name in _split_nul(out))


def changed_files(repository: Path, base: str, commit: str) -> ChangedFiles:
    """List what *commit* changed since *base* (already the merge-base: a three-dot diff).

    Plumbing ``diff-tree`` with renames off, so user diff configuration does not
    change the answer and ``.gitmodules`` ``ignore`` cannot hide a submodule bump.
    """
    out = raw_git(
        repository,
        "diff-tree",
        "-r",
        "-z",
        "--no-renames",
        "--no-abbrev",
        "--ignore-submodules=none",
        base,
        commit,
    )
    fields = _split_nul(out)
    files: list[ChangedFile] = []
    submodules: list[SubmoduleChange] = []
    for meta, path in zip(fields[0::2], fields[1::2], strict=True):
        old_mode, new_mode, old_oid, new_oid, status = meta.removeprefix(":").split()
        if _GITLINK_MODE in (old_mode, new_mode):
            old = old_oid if old_mode == _GITLINK_MODE else None
            new = new_oid if new_mode == _GITLINK_MODE else None
            submodules.append(
                SubmoduleChange(path, old, new, _submodule_files(repository, path, old, new))
            )
        else:
            files.append(ChangedFile(path, status[0], is_constraint(path)))
    return ChangedFiles(tuple(files), tuple(submodules))


def waiver_prefix_for(repository: Path, commit: str, *, versioned_booley: bool) -> str | None:
    """Configured waiver directory prefix for *commit*, or None if unset or unreadable."""
    candidates = (
        ("booley.toml",) if versioned_booley else (f"{BOOLEY_DIR_NAME}/booley.toml", "booley.toml")
    )
    raw: bytes | None = None
    for name in candidates:
        try:
            raw = commit_file(repository, commit, name)
        except FileCommitError:
            return None
        if raw is not None:
            break
    if raw is None:
        return None
    try:
        config = parse_coverage_waiver_config(tomllib.loads(raw.decode("utf-8")))
    except (UnicodeDecodeError, ValueError):
        return None
    if config is None:
        return None
    expected_anchor = "project_data_repository" if versioned_booley else "rtl_repository"
    if config.anchor != expected_anchor:
        return None
    return f"{config.directory.rstrip('/')}/"


def _is_waiver_path(
    path: str, *, versioned_booley: bool, waiver_prefix: str | None = None
) -> bool:
    if waiver_prefix is not None and path.startswith(waiver_prefix):
        return True
    if path.startswith(_WAIVER_DIR):
        return True
    return not versioned_booley and path.startswith(f"{BOOLEY_DIR_NAME}/{_WAIVER_DIR}")


def is_config_or_waiver(
    path: str, *, versioned_booley: bool = False, waiver_prefix: str | None = None
) -> bool:
    """Whether *path* is a Booley config file or coverage waiver path."""
    if _is_waiver_path(path, versioned_booley=versioned_booley, waiver_prefix=waiver_prefix):
        return True
    if not versioned_booley and path == "booley.toml":
        return True
    relative = path
    if not versioned_booley:
        prefix = f"{BOOLEY_DIR_NAME}/"
        if not path.startswith(prefix):
            return False
        relative = path.removeprefix(prefix)
    return relative in _CONFIG_FILES


def config_edits(
    changed: ChangedFiles, *, versioned_booley: bool = False, waiver_prefix: str | None = None
) -> tuple[str, ...]:
    """Changed Booley config or waiver paths, in diff order."""
    return tuple(
        file.path
        for file in changed.files
        if is_config_or_waiver(
            file.path, versioned_booley=versioned_booley, waiver_prefix=waiver_prefix
        )
    )


def amber_reasons(
    repo_edits: tuple[str, ...],
    booley_edits: tuple[str, ...],
    *,
    repo_waiver_prefix: str | None = None,
    booley_waiver_prefix: str | None = None,
) -> list[str]:
    """Concise amber reasons when rules, tests, or waivers changed since Base."""
    touched = (*repo_edits, *booley_edits)
    reasons: list[str] = []
    if any(path == "metrics.toml" or path.endswith("/metrics.toml") for path in touched):
        reasons.append("metrics.toml changed")
    if any(path == "tests.toml" or path.endswith("/tests.toml") for path in touched):
        reasons.append("tests.toml changed")
    waiver_changed = any(
        _is_waiver_path(path, versioned_booley=False, waiver_prefix=repo_waiver_prefix)
        for path in repo_edits
    ) or any(
        _is_waiver_path(path, versioned_booley=True, waiver_prefix=booley_waiver_prefix)
        for path in booley_edits
    )
    if waiver_changed:
        reasons.append("coverage waivers changed")
    return reasons


def rules_base_tree(
    repository: Path, booley_commit: str | None, booley_tree: str | None, rules_base: Base | None
) -> str | None:
    """The tree of the paired rules Base, or None when rules live in the RTL repository."""
    if booley_commit is None:
        return None
    if rules_base is None or rules_base.commit is None:
        return booley_tree
    paired = versioned_booley_dir(repository)
    if paired is None:
        return booley_tree
    return (
        raw_git(paired, "rev-parse", "--verify", f"{rules_base.commit}^{{tree}}")
        .decode("ascii")
        .strip()
    )
