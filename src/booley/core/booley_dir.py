"""Booley Directory selection.

:class:`BooleyPaths` resolves the Booley Directory for one explicit authority
boundary without reading or mutating process-global state:
  - :meth:`BooleyPaths.from_ambient`: ``$BOOLEY_DIR`` or ancestor walk-up
  - :meth:`BooleyPaths.for_checkout`: prefer ``<root>/.booley``, else ambient
  - :meth:`BooleyPaths.for_authoritative_root`: bind ``<root>/.booley`` even when absent
  - :meth:`BooleyPaths.for_init`: bind the prospective directory for full initialization

Each instance separates Checkout Booley State (``checkout_dir``) from Common
Booley State (``common_dir``, the Main Booley Directory shared by every
checkout of the Project per ADR 0082) and exposes pure ``.runtime`` paths.

The six module-level resolver functions (:func:`resolve_booley_dir`,
:func:`resolve_checkout_booley_dir`, :func:`resolve_authoritative_booley_dir`,
:func:`resolve_common_booley_dir`, :func:`main_booley_dir_of`, and
:func:`booley_dir_for_init`) remain thin compatibility adapters over
:class:`BooleyPaths` preserving the module-level ``_cache`` and
:func:`reset_cache` until retired.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from stat import S_ISDIR

from booley.core.booley_layout import (
    BOOLEY_DIR_NAME,
    SymlinkedBooleyDirError,
    git_common_directory,
    reject_project_dir_config,
    require_current_layout,
    validate_selection,
)
from booley.core.checkout_role import require_project_checkout
from booley.core.directories import make_directories

logger = logging.getLogger(__name__)

_cache: Path | None = None


def booley_dir_for_init(project_root: Path) -> Path:
    """Return the checkout-local Booley Directory owned by full initialization.

    Unlike runtime and seed resolution, full initialization must not inherit an
    ancestor Project, an environment override, or a cached result. The directory
    may not exist yet; this is the path initialization will create.
    """
    return BooleyPaths.for_init(project_root).checkout_dir


@contextmanager
def init_booley_dir_scope(project_root: Path) -> Generator[Path]:
    """Keep every full-init lookup bound to the selected checkout.

    Init calls helpers that use the normal runtime resolver. Temporarily publish
    its checkout-local directory through that resolver's trusted environment
    boundary, then restore the caller's selection and invalidate both cached
    views. ``booley init --seed`` deliberately does not use this scope.
    """
    target = booley_dir_for_init(project_root)
    env_name = "BOOLEY_DIR"
    had_original = env_name in os.environ
    original = os.environ.get(env_name, "")
    os.environ[env_name] = str(target)
    reset_cache()
    try:
        yield target
    finally:
        if had_original:
            os.environ[env_name] = original
        else:
            os.environ.pop(env_name, None)
        reset_cache()


def _is_non_project_home_entry(candidate: Path) -> bool:
    """Whether *candidate* is a user-home ``~/.booley`` state directory without Project config."""
    return candidate == Path.home() / BOOLEY_DIR_NAME and not any(
        (candidate / name).is_file() for name in ("booley.toml", "pipeline.toml")
    )


def _validate_walkup_layout(current: Path, *, allow_symlink: bool = False) -> None:
    """Local unsupported layouts outrank ancestor selections, including warmed caches."""
    for parent in (current, *current.parents):
        candidate = parent / BOOLEY_DIR_NAME
        if not (candidate.is_symlink() and _is_non_project_home_entry(candidate)):
            try:
                require_current_layout(parent)
            except SymlinkedBooleyDirError:
                if not allow_symlink:
                    raise
        if candidate.is_dir():
            break


def _environment_selection() -> Path | None:
    """Resolve the trusted CI/Docker selection, keeping the existing missing-path warning."""
    env = os.environ.get("BOOLEY_DIR")
    if env:
        validate_selection(Path(env))
        p = require_project_checkout(Path(env))
        if (owner := owning_checkout(p)) is not None:
            reject_project_dir_config(owner)
        if not p.is_dir():
            import warnings

            warnings.warn(f"BOOLEY_DIR={env!r} does not exist; using anyway", stacklevel=2)
        return p

    return None


def require_supported_layout(checkout_root: Path) -> None:
    """Refuse an unsupported layout at the root or in a selection."""
    # Checked here because a root with its own `.booley/` never resolves BOOLEY_DIR.
    if selection := os.environ.get("BOOLEY_DIR"):
        validate_selection(Path(selection))
    _validate_walkup_layout(checkout_root.resolve())


def _authoritative_checkout_dir(project_root: Path) -> tuple[Path, Path]:
    root = require_project_checkout(project_root)
    require_current_layout(root)
    return root, root / BOOLEY_DIR_NAME


def _paths_from_selected(
    selected: Path, *, project_root: Path | None, validate_checkout: bool = True
) -> BooleyPaths:
    return BooleyPaths(
        project_root=project_root,
        checkout_dir=selected,
        common_dir=_main_booley_dir(selected, validate_checkout=validate_checkout) or selected,
    )


def _prepare_ambient_start(start: Path | None) -> Path:
    # An explicit start selects a checkout and must never reinterpret Booley's
    # own source as a Project. With the implicit cwd, however, an explicit
    # environment override may select a separate Project (CI, Docker, tests,
    # and source-checkout development all rely on that supported boundary).
    current = (Path.cwd() if start is None else Path(start)).resolve()
    if start is not None:
        current = require_project_checkout(current)
    if os.environ.get("BOOLEY_DIR"):
        if start is not None:
            _validate_walkup_layout(current, allow_symlink=True)
    else:
        current = require_project_checkout(current)
        _validate_walkup_layout(current)
    return current


@dataclass(frozen=True, slots=True)
class BooleyPaths:
    """Resolved Booley Directory paths for one explicit authority boundary.

    ``project_root`` is ``None`` only when ambient resolution selected an
    external ``$BOOLEY_DIR`` with no :func:`owning_checkout`.
    """

    project_root: Path | None
    checkout_dir: Path
    common_dir: Path

    @classmethod
    def from_ambient(cls, start: Path | None = None) -> BooleyPaths:
        """Resolve the active Project via ``$BOOLEY_DIR`` or ancestor walk-up."""
        current = _prepare_ambient_start(start)
        explicit = _environment_selection()
        if explicit is not None:
            return _paths_from_selected(explicit, project_root=owning_checkout(explicit))
        for parent in (current, *current.parents):
            candidate = parent / BOOLEY_DIR_NAME
            if candidate.is_symlink() and not _is_non_project_home_entry(candidate):
                raise SymlinkedBooleyDirError(candidate)
            if candidate.is_dir() and not _is_non_project_home_entry(candidate):
                return _paths_from_selected(candidate, project_root=parent)
        raise FileNotFoundError("No .booley/ found. Run 'booley init' to set up the project.")

    @classmethod
    def for_checkout(cls, project_root: Path) -> BooleyPaths:
        """Prefer a checkout's own ``.booley`` directory, else fall back to ambient lookup."""
        root = require_project_checkout(project_root)
        explicit = _resolve_explicit_booley_dir(root)
        if explicit is not None:
            return _paths_from_selected(explicit, project_root=root)
        return cls.from_ambient(root)

    @classmethod
    def for_authoritative_root(cls, project_root: Path) -> BooleyPaths:
        """Bind the Booley Directory owned by an authority-bearing checkout root."""
        root, checkout_dir = _authoritative_checkout_dir(project_root)
        return _paths_from_selected(checkout_dir, project_root=root)

    @classmethod
    def for_init(cls, project_root: Path) -> BooleyPaths:
        """Bind the prospective checkout-local Booley Directory for full initialization."""
        root = require_project_checkout(project_root)
        reject_project_dir_config(root)
        checkout_dir = root / BOOLEY_DIR_NAME
        return _paths_from_selected(checkout_dir, project_root=root, validate_checkout=False)

    @property
    def checkout_runtime_dir(self) -> Path:
        """Return the checkout-local ``.runtime`` path without creating directories."""
        return self.checkout_dir / ".runtime"

    @property
    def common_runtime_dir(self) -> Path:
        """Return the common ``.runtime`` path without creating directories."""
        return self.common_dir / ".runtime"

    def contains(self, path: str | Path) -> Path | None:
        """Return a checkout-root Booley Directory path, or None if membership is unproven."""
        return contains(path, booley_dir=self.checkout_dir)


def _resolve_ambient_cached(start: Path | None, *, cache_result: bool) -> BooleyPaths:
    global _cache
    if _cache is not None:
        _prepare_ambient_start(start)
        validate_selection(_cache)
        owner = owning_checkout(_cache)
        if owner is not None:
            reject_project_dir_config(owner)
        return _paths_from_selected(_cache, project_root=owner)
    paths = BooleyPaths.from_ambient(start)
    if cache_result:
        _cache = paths.checkout_dir
    return paths


def _resolve_checkout_cached(project_root: Path) -> BooleyPaths:
    root = require_project_checkout(project_root)
    captured = (_input_projects.get() or {}).get(root.resolve())
    if captured is not None:
        return _paths_from_selected(captured, project_root=root)
    explicit = _resolve_explicit_booley_dir(root)
    if explicit is not None:
        return _paths_from_selected(explicit, project_root=root)
    return _resolve_ambient_cached(root, cache_result=True)


def resolve_booley_dir(start: Path | None = None, *, cache_result: bool = True) -> Path:
    """Resolve the Booley Directory via 3-step discovery.

    Args:
        start: Directory to start walking up from. Defaults to cwd.
        cache_result: Cache a newly discovered selection; existing cache reads remain valid.
    """
    return _resolve_ambient_cached(start, cache_result=cache_result).checkout_dir


def _resolve_explicit_booley_dir(root: Path) -> Path | None:
    """Resolve the co-located Booley Directory for one root."""
    require_current_layout(root)
    local = root / BOOLEY_DIR_NAME
    if not local.is_dir():
        return None
    return local


_input_projects: ContextVar[dict[Path, Path] | None] = ContextVar(
    "booley_input_projects", default=None
)


@contextmanager
def committed_project_scope(root: Path, project: Path) -> Generator[None]:
    """Bind an explicit immutable input view without process-global selection changes.

    The materialization owner proves topology and captures every permitted
    non-versioned input before entering this scope. Only this exact root is
    rebound; other callers retain their ordinary checkout resolution.
    """
    token = _input_projects.set(
        {**(_input_projects.get() or {}), root.resolve(): project.resolve()}
    )
    try:
        yield
    finally:
        _input_projects.reset(token)


def resolve_checkout_booley_dir(project_root: Path) -> Path:
    """Resolve config for one explicitly selected checkout.

    A Booley-created linked worktree carries a local ``.booley``
    snapshot. Prefer that snapshot over the session-global environment and
    cache so config and design sources come from the same checkout. Projects
    without a local snapshot retain the normal resolution chain.
    """
    return _resolve_checkout_cached(project_root).checkout_dir


def resolve_authoritative_booley_dir(project_root: Path) -> Path:
    """Resolve the Booley Directory owned by an authority-bearing root.

    This resolver never consults ambient Project selection or the process cache.
    Use it only when the caller's explicit root is itself the authority boundary.
    """
    return BooleyPaths.for_authoritative_root(project_root).checkout_dir


def owning_checkout(selected: Path) -> Path | None:
    """Return the RTL checkout owning *selected*: its first strict ancestor with ``.git``.

    A Paired Checkout or Versioned Booley Directory has a ``.git`` of its own;
    skipping it reaches the outer RTL checkout.
    """
    for parent in selected.absolute().parents:
        if (parent / ".git").exists():
            return parent
    return None


def _main_checkout_root(checkout: Path) -> Path | None:
    """Return the main checkout of *checkout*'s repository, or ``None`` if unreadable.

    A bare repository, submodule or separate git dir has no ``.git`` directory
    to take the main checkout from. A malformed marker raises ``BooleyLayoutError``.
    """
    try:
        common = git_common_directory(checkout)
    except OSError:
        return None
    if common is not None and not common.is_dir():
        logger.warning("Git pointer %s names a missing repository", checkout / ".git")
        return None
    if common is None or common.name != ".git":
        return None
    return common.parent


def _main_booley_dir(selected: Path, *, validate_checkout: bool = True) -> Path | None:
    """Map a selected Booley Directory to the Main one, or ``None`` to keep it.

    ``None`` means the selection already is main or the Git topology cannot be
    read (outside Git, stale pointer, bare repository or submodule).
    """
    checkout = owning_checkout(selected)
    if checkout is None:
        return None
    resolved_checkout = checkout.resolve()
    directory = selected.resolve()
    # Only the checkout's own Booley Directory is remapped, never a stray BOOLEY_DIR
    # or a nested non-Git Project beneath an enclosing repository.
    if directory != resolved_checkout / BOOLEY_DIR_NAME:
        return None
    main_root = _main_checkout_root(checkout)
    if main_root is None or main_root.resolve() == resolved_checkout:
        return None
    if validate_checkout:
        _authoritative_checkout_dir(checkout)
    try:
        main = _authoritative_checkout_dir(main_root)[1]
        if main.resolve() == directory or not main.is_dir():
            return None
    except OSError:
        return None
    return main


def resolve_common_booley_dir(start: Path | None = None) -> Path:
    """Return the Main Booley Directory (Common Booley State) of the selected Project.

    From the main checkout, a linked worktree (Snapshot), or a Paired Checkout this
    is the main checkout's ``.booley`` directory. Outside Git, or
    when the Git common directory cannot be read, it is the selected directory.
    """
    return _resolve_ambient_cached(start, cache_result=True).common_dir


def main_booley_dir_of(project_root: Path) -> Path:
    """Return the Main Booley Directory of the Project checked out at *project_root*.

    Unlike :func:`resolve_common_booley_dir`, the checkout is explicit: the process
    cache cannot name another Project, and ``BOOLEY_DIR`` is read only when the
    checkout has no Booley Directory of its own.
    """
    return _resolve_checkout_cached(project_root).common_dir


def resolve_main_checkout_root(project_root: Path) -> Path:
    """Return the main checkout of *project_root*'s repository.

    Falls back to *project_root* outside Git or when the Git topology cannot be read.
    A malformed ``.git`` pointer raises ``BooleyLayoutError``.
    """
    return _main_checkout_root(project_root) or project_root


def linked_worktree_main(project_root: Path) -> Path | None:
    """Return the main checkout when *project_root* is a linked worktree of it.

    ``None`` for the main checkout and wherever :func:`resolve_main_checkout_root`
    falls back to *project_root*.
    """
    main = resolve_main_checkout_root(project_root)
    return None if main.resolve() == project_root.resolve() else main


def is_main_checkout(project_root: Path) -> bool:
    """Whether *project_root* belongs to its Project's main checkout.

    The checkout is the nearest directory at or above it with a ``.git`` entry. A
    linked worktree is not the main checkout, nor is a checkout whose Git topology
    cannot be read (stale or malformed pointer, bare repository, submodule,
    separate git dir), nor another repository whose selected Booley Directory
    belongs to a different checkout. Outside Git, only the directory owning the
    Main Booley Directory counts. Directories are compared by file identity, so
    the Sandbox's ``/booley`` and ``/work`` mounts of one directory match.
    """
    root = project_root.absolute()
    checkout = root if (root / ".git").exists() else owning_checkout(root)
    try:
        if checkout is None:
            return (Path(os.path.normpath(root)) / BOOLEY_DIR_NAME).samefile(
                resolve_common_booley_dir(root)
            )
        main = _main_checkout_root(checkout)
        if main is None or main.resolve() != checkout.resolve():
            return False
        selected = resolve_common_booley_dir(checkout)
        own = Path(os.path.normpath(checkout)) / BOOLEY_DIR_NAME
        if own.exists() and own.samefile(selected):
            return True
        # A selection outside every checkout is the host's own choice for this one.
        return owning_checkout(selected.resolve()) is None
    except (OSError, RuntimeError, ValueError):
        # Unclassifiable: no Project, an unsupported layout or an unreadable marker.
        return False


def checkout_booley_dir_relative_to(project_root: Path) -> Path:
    """Return the selected checkout's Booley Directory as a safe relative path."""
    root = project_root.resolve()
    booley_dir = resolve_checkout_booley_dir(root).resolve()
    try:
        relative = booley_dir.relative_to(root)
    except ValueError as exc:
        raise ValueError(f"Booley Directory {booley_dir} is outside checkout {root}") from exc
    if relative == Path():
        raise ValueError("Booley Directory cannot be the checkout root")
    return relative


def reset_cache() -> None:
    """Clear cached result — for tests only."""
    global _cache
    _cache = None


def checkout_runtime_dir(project_root: Path) -> Path:
    """Return the runtime tree anchored to one explicitly selected checkout."""
    directory = resolve_checkout_booley_dir(project_root) / ".runtime"
    make_directories(directory)
    return directory


def runtime_dir(start: Path | None = None) -> Path:
    """Return and create the active Project's transient ``.runtime`` tree."""
    directory = resolve_booley_dir(start) / ".runtime"
    make_directories(directory)
    return directory


def _identity_suffix(candidate: Path, root: Path) -> Path | None:
    """Find a directory ancestor physically identical to the selected root."""
    for ancestor in (candidate, *candidate.parents):
        try:
            directory = S_ISDIR(ancestor.stat().st_mode)
        except FileNotFoundError:
            continue
        if directory and ancestor.samefile(root):
            return candidate.relative_to(ancestor)
    return None


def contains(path: str | Path, *, booley_dir: Path | None = None) -> Path | None:
    """Return a selected-root Booley Directory path, or None if membership is unproven.

    Directory identity admits independent mount spellings, including missing
    descendants of an existing root. File hardlinks do not establish membership.
    Explicit ``booley_dir`` supplies authority independently of active selection.
    Resolve internal symlinks while retaining the selected root spelling for aliases.
    Rebasing selects root authority; asymmetric mounts need not preserve leaf identity.
    Filesystem errors fail closed; selection errors and malformed paths propagate.
    This predicate does not authorize mutation or provide a race-free file open.
    """
    selected = resolve_booley_dir() if booley_dir is None else booley_dir
    candidate = Path(path)
    try:
        root = selected.resolve()
        if not root.is_dir():
            return None
        suffix = _identity_suffix(candidate.resolve(), root)
        if suffix is None:
            return None
        canonical = (root / suffix).resolve()
        canonical_suffix = _identity_suffix(canonical, root)
        if canonical_suffix is None:
            return None
        authoritative = root / canonical_suffix
        resolved = authoritative.resolve()
        if _identity_suffix(resolved, root) is None:
            return None
        return resolved if resolved.is_relative_to(root) else authoritative
    except (OSError, RuntimeError):
        return None
