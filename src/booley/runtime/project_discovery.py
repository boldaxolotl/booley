"""Infer a checkout without mistaking its Booley Directory for design sources."""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import dataclass
from functools import cache
from itertools import chain
from pathlib import Path, PurePosixPath
from typing import Literal, overload

from booley.core.booley_dir import (
    BOOLEY_DIR_NAME,
    own_booley_dir,
    resolve_authoritative_booley_dir,
)
from booley.core.booley_dir_pin import BooleyDirPinError
from booley.core.booley_layout import BooleyLayoutError
from booley.core.checkout_role import SourceCheckoutProjectError, require_project_checkout
from booley.core.sandbox_layout import BOOLEY_DIR_TARGET, WORK_DIR
from booley.runtime.booley_dir import contains


class ProjectRootDiscoveryError(RuntimeError):
    """A Booley Directory cannot prove its owning checkout."""


def has_git_worktree_marker(path: Path) -> bool:
    """Recognize a checkout, excluding empty mounted Git sentinels."""
    marker = path / ".git"
    try:
        return (
            (marker / "HEAD").is_file()
            if marker.is_dir()
            else marker.is_file()
            and marker.read_text(encoding="utf-8", errors="replace").startswith("gitdir:")
        )
    except OSError:
        return False


def _is_configured_booley_dir(path: Path) -> bool:
    """Whether *path* is the Booley Directory its nearest strict Git ancestor configures.

    The ``.booley`` name rule cannot recognize a directory that ``[project].dir``
    relocated (or the Paired Checkout inside it). Only the nearest checkout
    ancestor is consulted, and read errors mean "not one".
    """
    location = path.absolute()
    for ancestor in location.parents:
        if has_git_worktree_marker(ancestor):
            try:
                return own_booley_dir(ancestor) == location
            except (BooleyLayoutError, OSError):
                return False
    return False


def _data_root(
    start: Path, checkouts: list[Path], checkout_data: Callable[[Path], Path | None]
) -> Path | None:
    for parent in (start, *start.parents):
        if (
            parent.name == BOOLEY_DIR_NAME
            and (parent != Path.home() / BOOLEY_DIR_NAME or has_git_worktree_marker(parent.parent))
        ) or _is_configured_booley_dir(parent):
            return parent
        if parent in checkouts:
            break
    configured = [os.environ.get("BOOLEY_DIR")]
    if os.environ.get("BOOLEY_CONTAINER") == "1":
        configured.append(BOOLEY_DIR_TARGET)
    directories = chain(
        (Path(value).resolve() for value in configured if value),
        (
            data.resolve()
            for checkout in checkouts
            if (data := checkout_data(checkout)) is not None
        ),
    )
    for data in directories:
        if contains(start, booley_dir=data) is not None:
            if any(
                (canonical := contains(p, booley_dir=data)) is not None
                and canonical != data.resolve()
                for p in checkouts
            ):
                continue
            return data
    return None


def _checkout_candidates(start: Path | None) -> tuple[Path, list[Path]]:
    logical = Path(start or Path.cwd()).absolute()
    current = logical.resolve()
    if start is None and os.environ.get("PWD"):
        candidate = Path(os.environ["PWD"])
        try:
            if candidate.samefile(current):
                logical = candidate.absolute()
        except OSError:
            pass
    paths = (current, *current.parents, logical, *logical.parents)
    checkouts = list(
        dict.fromkeys(
            p.resolve()
            for p in paths
            if has_git_worktree_marker(p)
            and not (p.name == BOOLEY_DIR_NAME and has_git_worktree_marker(p.parent))
            and not _is_configured_booley_dir(p)
        )
    )
    return current, checkouts


def _owning_checkouts(
    candidates: list[Path], data: Path, checkout_data: Callable[[Path], Path | None]
) -> set[Path]:
    owners = set()
    for candidate in candidates:
        if contains(candidate, booley_dir=data) is None and has_git_worktree_marker(candidate):
            try:
                root = candidate.resolve()
                selected = checkout_data(root)
                if selected is not None and selected.samefile(data):
                    owners.add(root)
            except OSError:
                pass
    return owners


@overload
def discover_project_root(
    start: Path | None = None,
    *,
    required: Literal[False] = False,
    explicit_selection: bool = False,
) -> Path: ...


@overload
def discover_project_root(
    start: Path | None = None, *, required: bool, explicit_selection: bool = False
) -> Path | None: ...


def discover_project_root(
    start: Path | None = None, *, required: bool = False, explicit_selection: bool = False
) -> Path | None:
    """Resolve explicit selection or an independently proven owning checkout."""

    @cache
    def checkout_data(root):
        try:
            return resolve_authoritative_booley_dir(require_project_checkout(root))
        except (SourceCheckoutProjectError, BooleyDirPinError):
            # An unpinned or retargeted linked entry is no match here; commands
            # run inside that Project are refused by the dispatch guard.
            return None

    current, checkouts = _checkout_candidates(start)
    data = _data_root(current, checkouts, checkout_data)
    env = None if explicit_selection else os.environ.get("RTL_PROJECT_ROOT")
    explicit = None
    if env:
        explicit, explicit_checkouts = _checkout_candidates(Path(env))
        explicit_data = _data_root(explicit, explicit_checkouts, checkout_data)
        if explicit_data is None:
            return explicit
        data = data or explicit_data
    if data is not None:
        candidates = checkouts[:]
        if os.environ.get("BOOLEY_CONTAINER") == "1":
            candidates.append(Path(WORK_DIR))
        owners = _owning_checkouts(candidates, data, checkout_data)
        if not owners and start is not None:
            # A data-path lookup can originate in its owning checkout.
            try:
                _current, cwd_checkouts = _checkout_candidates(None)
            except OSError:
                cwd_checkouts = []
            owners = _owning_checkouts(cwd_checkouts, data, checkout_data)
        if len(owners) == 1 and explicit is None:
            return owners.pop()
        raise ProjectRootDiscoveryError(
            "Cannot determine Project Root from Booley Directory; "
            "run from the Project Root or set RTL_PROJECT_ROOT to it."
        )
    if checkouts:
        return checkouts[0]
    return None if required else current


@dataclass(frozen=True)
class SessionContext:
    """Owner authority, selected design checkout, and optional existing-mount cwd."""

    project_root: Path
    checkout: Path
    booley_dir: Path
    cwd: str | None


def _session_error() -> ProjectRootDiscoveryError:
    return ProjectRootDiscoveryError("Cannot determine owning Project; run from the Project Root.")


def located_worktree_owner(checkout: Path, directories: tuple[str, ...]) -> Path | None:
    """Return the Project whose Booley Directory holds *checkout* in one of *directories*.

    Location alone proves it, so unreadable ``/work/...`` Git pointers do not matter.
    """
    for candidate in checkout.parents:
        # Worktrees made before ``[project].dir`` was honored live under ``.booley``.
        try:
            configured = own_booley_dir(candidate)
        except BooleyLayoutError:
            configured = candidate / BOOLEY_DIR_NAME  # Unusable configuration: legacy name only.
        data_dirs = (configured, candidate / BOOLEY_DIR_NAME)
        if (
            any(checkout.parent == (d / name).resolve() for d in data_dirs for name in directories)
            and resolve_authoritative_booley_dir(candidate).is_dir()
        ):
            return candidate
    return None


def _session_owner(checkout: Path) -> Path:
    """Return the Project that owns a linked worktree, or refuse.

    A Booley-created worktree proves its owner by location alone, because a
    Sandbox writes ``/work/...`` Git pointers that host Git cannot read. Any
    other linked worktree is owned by the checkout whose ``.git`` directory
    holds its shared Git administration.
    """
    from booley.runtime.project_repositories import GitDirectoryInspectionError, git_directories

    owner = located_worktree_owner(checkout, ("worktrees",))
    if owner is not None:
        return owner
    try:
        common = git_directories(checkout).common_dir
    except GitDirectoryInspectionError:
        raise _session_error() from None
    # Separate Git directories and bare repositories have no owning checkout.
    if common.name != ".git":
        raise _session_error()
    return common.parent


def _session_checkout(selected: Path | None) -> Path:
    current, checkouts = _checkout_candidates(selected)
    if checkouts:
        return checkouts[0]
    # Initialized non-Git Projects retain ordinary directory discovery.
    for parent in (current, *current.parents):
        if parent != Path.home() and resolve_authoritative_booley_dir(parent).is_dir():
            return parent
    raise _session_error()


def _has_own_booley_dir(root: Path) -> bool:
    """Whether *root* itself (never an ancestor, never ``BOOLEY_DIR``) has a Booley Directory."""
    try:
        return own_booley_dir(root).is_dir()
    except (BooleyLayoutError, OSError):
        return False


def _is_linked_worktree_pointer(checkout: Path) -> bool:
    """Whether *checkout*'s ``.git`` pointer names a linked worktree, not a submodule."""
    try:
        pointer = (checkout / ".git").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False  # A ``.git`` directory is a standalone repository.
    return "/worktrees/" in pointer.replace("\\", "/")


def session_store_checkout(selected: Path) -> Path | None:
    """The Project checkout whose Booley Directory holds the bwave store, or ``None``.

    The nearest enclosing checkout with a Booley Directory of its own. A nested
    Git repository without one (a submodule, vendored IP) is skipped so the
    enclosing Project is found; a linked worktree is never skipped, so one
    without its own Booley Directory never borrows the main checkout's.
    """
    current, checkouts = _checkout_candidates(selected)
    for checkout in checkouts:
        if _has_own_booley_dir(checkout) or _is_linked_worktree_pointer(checkout):
            return checkout
    # Initialized non-Git Projects: the nearest ancestor that owns a Booley Directory.
    for parent in (current, *current.parents):
        if parent != Path.home() and _has_own_booley_dir(parent):
            return parent
    return None


def discover_session_context(
    selected: Path | None, *, invocation_cwd: Path | None = None
) -> SessionContext:
    """Resolve host session ownership without changing general design discovery."""
    checkout = _session_checkout(selected)
    require_project_checkout(checkout)
    owner = _session_owner(checkout) if (checkout / ".git").is_file() else checkout
    require_project_checkout(owner)
    data = resolve_authoritative_booley_dir(owner)
    if not data.is_dir():
        raise _session_error()
    cwd = None
    if owner != checkout:
        location = checkout
        if invocation_cwd is not None and invocation_cwd.resolve().is_relative_to(checkout):
            location = invocation_cwd.resolve()
        cwd = sandbox_mount_path(owner, data, location)
    return SessionContext(owner, checkout, data, cwd)


def sandbox_mount_path(project_root: Path, booley_dir: Path, location: Path) -> str | None:
    """Map resolved host *location* into the Project's Sandbox mounts, or ``None`` outside them."""
    mounts = ((project_root, WORK_DIR), (booley_dir.resolve(), BOOLEY_DIR_TARGET))
    for source, target in mounts:
        if location.is_relative_to(source):
            # Container paths are POSIX even when the host is Windows.
            return PurePosixPath(target, *location.relative_to(source).parts).as_posix()
    return None


def linked_project_owner(selected: Path | None) -> Path | None:
    """Return the Project Root owning a linked worktree, or ``None`` if none is proven."""
    _current, checkouts = _checkout_candidates(selected)
    if not checkouts or not (checkouts[0] / ".git").is_file():
        return None
    try:
        context = discover_session_context(selected)
    except (ProjectRootDiscoveryError, SourceCheckoutProjectError):
        return None
    return context.project_root if context.project_root != context.checkout else None


def linked_auth_error(selected: Path | None) -> str | None:
    """Refuse host credential mutation only for a proven linked Project checkout."""
    if os.environ.get("BOOLEY_CONTAINER") == "1":
        return None
    # Without a proven owner, auth keeps its Project-independent behavior.
    if linked_project_owner(selected) is not None:
        return "Auth mutation from a linked worktree is unsupported; run from the Project Root."
    return None
