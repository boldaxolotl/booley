"""Booley Directory selection.

Runtime lookups route through :func:`resolve_booley_dir` with 4-step discovery:
  1. $BOOLEY_DIR env var (CI, Docker, tests)
  2. Walk up from start dir to find booley.toml [project] dir override
  3. Walk up from start dir looking for .booley/
  4. Raise with actionable error

Three resolvers name the parts of Booley state (ADR 0082):
:func:`resolve_booley_dir` selects the active Booley Directory,
:func:`resolve_checkout_booley_dir` returns one checkout's own directory (Checkout
Booley State), and :func:`resolve_common_booley_dir` returns the Main Booley
Directory shared by every checkout of the Project (Common Booley State).

Full initialization instead uses :func:`booley_dir_for_init` because it owns
the prospective directory in the explicitly selected checkout.

Stdlib-only (tomllib). Module-level cache with reset_cache() for tests.
"""

from __future__ import annotations

import logging
import os
import posixpath
import tomllib
from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path, PurePosixPath, PureWindowsPath

from booley.core.booley_dir_links import lexical_booley_path
from booley.core.booley_dir_pin import require_pinned_entry
from booley.core.booley_layout import (
    BOOLEY_DIR_NAME,
    BooleyLayoutError,
    git_common_directory,
    require_current_layout,
    validate_environment,
    validate_selection,
)
from booley.core.boundary import as_dict, as_str
from booley.core.checkout_role import require_project_checkout

logger = logging.getLogger(__name__)

_cache: Path | None = None


def booley_dir_for_init(project_root: Path) -> Path:
    """Return the checkout-local Booley Directory owned by full initialization.

    Unlike runtime and seed resolution, full initialization must not inherit an
    ancestor Project, an environment override, or a cached result. The directory
    may not exist yet; this is the path initialization will create.
    """
    validate_environment()
    return require_project_checkout(project_root) / BOOLEY_DIR_NAME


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


def _resolve_from_toml(current: Path) -> Path | None:
    """Walk up from *current* looking for booley.toml [project].dir override."""
    for parent in [current, *current.parents]:
        toml_path = parent / "booley.toml"
        if toml_path.is_file():
            dir_val = _configured_dir(toml_path)
            if dir_val:
                p = Path(dir_val)
                if not p.is_absolute():
                    p = (parent / p).resolve()
                validate_selection(p)
                if p.is_dir():
                    return p
            # booley.toml found but no override — fall through
            break
    return None


def _validate_walkup_layout(current: Path) -> None:
    """Local retired layouts outrank ancestor selections, including warmed caches."""
    for parent in (current, *current.parents):
        require_current_layout(parent)
        if (parent / BOOLEY_DIR_NAME).is_dir() or (parent / "booley.toml").is_file():
            break


def _environment_selection() -> Path | None:
    """Resolve the trusted CI/Docker selection, keeping the existing missing-path warning."""
    env = os.environ.get("BOOLEY_DIR")
    if env:
        validate_selection(Path(env))
        p = require_project_checkout(Path(env))
        if not p.is_dir():
            import warnings

            warnings.warn(f"BOOLEY_DIR={env!r} does not exist; using anyway", stacklevel=2)
        return p

    return None


def resolve_booley_dir(start: Path | None = None, *, cache_result: bool = True) -> Path:
    """Resolve the Booley Directory via 4-step discovery.

    Args:
        start: Directory to start walking up from. Defaults to cwd.
        cache_result: Cache a newly discovered selection; existing cache reads remain valid.
    """
    global _cache
    validate_environment()
    # An explicit start selects a checkout and must never reinterpret Booley's
    # own source as a Project.  With the implicit cwd, however, an explicit
    # environment override may select a separate Project (CI, Docker, tests,
    # and source-checkout development all rely on that supported boundary).
    current = Path(start or Path.cwd()).resolve()
    if start is not None:
        current = require_project_checkout(current)
    if not os.environ.get("BOOLEY_DIR"):
        current = require_project_checkout(current)
        _validate_walkup_layout(current)
    if _cache is not None:
        validate_selection(_cache)
        return _cache

    explicit = _environment_selection()
    if explicit is not None:
        if cache_result:
            _cache = explicit
        return explicit

    current = require_project_checkout(current)

    # 2. Walk up to find booley.toml [project] dir override
    toml_result = _resolve_from_toml(current)
    if toml_result is not None:
        if cache_result:
            _cache = toml_result
        return toml_result

    # 3. Walk up from start looking for .booley/
    for parent in [current, *current.parents]:
        candidate = parent / ".booley"
        if candidate.is_dir() and (
            candidate != Path.home() / BOOLEY_DIR_NAME
            or any((candidate / name).is_file() for name in ("booley.toml", "pipeline.toml"))
        ):
            require_pinned_entry(parent)
            if cache_result:
                _cache = candidate
            return candidate

    raise FileNotFoundError("No .booley/ found. Run 'booley init' to set up the project.")


def _resolve_explicit_booley_dir(root: Path) -> Path | None:
    """Resolve a configured or co-located Booley Directory for one root."""
    require_current_layout(root)
    toml_result = _resolve_from_toml(root)
    if toml_result is not None:
        return toml_result
    local = root / BOOLEY_DIR_NAME
    if not local.is_dir():
        return None
    require_pinned_entry(root)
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
    validate_environment()
    root = require_project_checkout(project_root)
    captured = (_input_projects.get() or {}).get(root.resolve())
    if captured is not None:
        return captured
    explicit = _resolve_explicit_booley_dir(root)
    if explicit is not None:
        return explicit
    return resolve_booley_dir(root)


def resolve_authoritative_booley_dir(project_root: Path) -> Path:
    """Resolve the Booley Directory owned by an authority-bearing root.

    This resolver never consults ambient Project selection or the process cache.
    Use it only when the caller's explicit root is itself the authority boundary.
    """
    validate_environment()
    root = require_project_checkout(project_root)
    explicit = _resolve_explicit_booley_dir(root)
    if explicit is not None:
        return explicit
    return root / BOOLEY_DIR_NAME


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
    to take the main checkout from. A malformed marker or retired migration
    pointer raises ``BooleyLayoutError``.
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


def _main_booley_dir(selected: Path) -> Path | None:
    """Map a selected Booley Directory to the Main one, or ``None`` to keep it.

    ``None`` means the selection already is main or the Git topology cannot be
    read (outside Git, stale pointer, bare repository or submodule).
    """
    checkout = owning_checkout(selected)
    main_root = None if checkout is None else _main_checkout_root(checkout)
    if checkout is None or main_root is None:
        return None
    # Only the checkout's own Booley Directory is remapped, never a stray BOOLEY_DIR.
    directory = selected.resolve()
    if resolve_authoritative_booley_dir(checkout).resolve() != directory:
        return None
    main = resolve_authoritative_booley_dir(main_root)
    if main.resolve() == directory or not main.is_dir():
        return None
    return main


def resolve_common_booley_dir(start: Path | None = None) -> Path:
    """Return the Main Booley Directory (Common Booley State) of the selected Project.

    From the main checkout, a linked worktree (Snapshot), or a Paired Checkout this
    is the main checkout's directory, honoring its ``[project].dir``. Outside Git, or
    when the Git common directory cannot be read, it is the selected directory.
    """
    selected = resolve_booley_dir(start)
    main = _main_booley_dir(selected)
    return selected if main is None else main


def main_booley_dir_of(project_root: Path) -> Path:
    """Return the Main Booley Directory of the Project checked out at *project_root*.

    Unlike :func:`resolve_common_booley_dir`, the checkout is explicit: the process
    cache cannot name another Project, and ``BOOLEY_DIR`` is read only when the
    checkout has no Booley Directory of its own.
    """
    selected = resolve_checkout_booley_dir(project_root)
    return _main_booley_dir(selected) or selected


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


def linked_worktree_owner(checkout: Path) -> Path | None:
    """Return the main checkout that owns the linked worktree *checkout*, or ``None``.

    A Sandbox-created worktree, T3 Code's included, may record container paths in its
    Git pointers; only its location then attributes it to its owner.
    """
    main = linked_worktree_main(checkout)
    if main is not None or not (checkout / ".git").is_file():
        return main
    return located_worktree_owner(checkout.resolve(), ("worktrees", "t3-worktrees"))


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
            return own_booley_dir(root).samefile(resolve_common_booley_dir(root))
        main = _main_checkout_root(checkout)
        if main is None or main.resolve() != checkout.resolve():
            return False
        selected = resolve_common_booley_dir(checkout)
        own = own_booley_dir(checkout)
        if own.exists() and own.samefile(selected):
            return True
        # A selection outside every checkout is the host's own choice for this one.
        return owning_checkout(selected.resolve()) is None
    except (OSError, RuntimeError, ValueError):
        # Unclassifiable: no Project, a retired layout or an unreadable marker.
        return False


def checkout_booley_dir_relative_to(project_root: Path) -> Path:
    """Return the selected checkout's Booley Directory as a safe relative path."""
    root = project_root.resolve()
    # A symlinked ``.booley`` entry is reported by its lexical name, not its target.
    booley_dir = lexical_booley_path(
        root / BOOLEY_DIR_NAME, resolve_checkout_booley_dir(root).resolve()
    )
    try:
        relative = booley_dir.relative_to(root)
    except ValueError as exc:
        raise ValueError(f"Booley Directory {booley_dir} is outside checkout {root}") from exc
    if relative == Path():
        raise ValueError("Booley Directory cannot be the checkout root")
    return relative


class BooleyDirOutsideCheckoutError(ValueError):
    """A checkout's Booley Directory is not strictly inside the checkout."""

    def __init__(self, directory: Path | str, root: Path | str) -> None:
        super().__init__(
            f"Booley Directory {directory} is outside the checkout {root}; "
            "worktrees need it inside the checkout: "
            "set a relative [project].dir in booley.toml"
        )


def _configured_dir(toml_path: Path) -> str:
    """Return ``[project].dir`` from one ``booley.toml``, or ``""`` when absent or unreadable."""
    if not toml_path.is_file():
        return ""
    try:
        with toml_path.open("rb") as f:
            cfg = tomllib.load(f)
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as e:
        logger.warning("Failed to read %s: %s", toml_path, e)
        return ""
    value = as_str((as_dict(cfg.get("project")) or {}).get("dir")) or ""
    return "" if "\x00" in value else value


def _own_booley_dir_and_kind(checkout_root: Path) -> tuple[Path, Path, bool]:
    """Return ``(lexical root, Booley Directory, configured value is absolute)``."""
    root = Path(os.path.normpath(checkout_root.absolute()))
    configured = _configured_dir(root / "booley.toml")
    if not configured:
        return root, root / BOOLEY_DIR_NAME, False
    value = Path(configured)
    directory = Path(os.path.normpath(root / value))
    validate_selection(directory)
    return root, directory, value.is_absolute()


def own_booley_dir(checkout_root: Path) -> Path:
    """Return one checkout's own Booley Directory, spelled lexically under its root.

    Only ``<root>/booley.toml`` ``[project].dir`` selects it (no walk-up past the
    root), else ``<root>/.booley``. Unlike :func:`resolve_checkout_booley_dir` this
    never reads ``BOOLEY_DIR`` or the process cache, resolves no symlink, and
    does not require the directory to exist, so a Sandbox mount spelling such as
    ``/booley`` can never leak into a path built from it.
    """
    return _own_booley_dir_and_kind(checkout_root)[1]


def own_booley_dir_relative(checkout_root: Path) -> PurePosixPath:
    """Return :func:`own_booley_dir` relative to the root, for a directory inside it.

    Unlike :func:`checkout_booley_dir_relative_to` (ambient and symlink-resolving),
    this reads only the checkout itself.

    Raises:
        BooleyDirOutsideCheckoutError: ``[project].dir`` is absolute, or the
            result is the root itself or not below it.
    """
    root, directory, absolute = _own_booley_dir_and_kind(checkout_root)
    if absolute or directory == root or not directory.is_relative_to(root):
        raise BooleyDirOutsideCheckoutError(directory, root)
    return PurePosixPath(*directory.relative_to(root).parts)


def booley_dir_relative(configured: str) -> PurePosixPath:
    """Return the in-checkout place a ``[project].dir`` value selects, as a relative path.

    Pure (no filesystem): the same placement rule as :func:`own_booley_dir_relative`,
    for callers that read ``booley.toml`` from a Git commit instead of a checkout.
    An empty value selects the default ``.booley``.

    Raises:
        BooleyDirOutsideCheckoutError: the value is absolute, names the root, or escapes it.
    """
    value = configured or BOOLEY_DIR_NAME
    normal = PurePosixPath(posixpath.normpath(value.replace("\\", "/")))
    if (
        PureWindowsPath(value).anchor
        or normal.is_absolute()
        or normal.parts in ((), (".",))
        or normal.parts[0] == ".."
    ):
        raise BooleyDirOutsideCheckoutError(value, "root")
    return normal


def own_booley_dir_repo_path(checkout_root: Path) -> PurePosixPath:
    """Return the checkout's own Booley Directory as a repository-relative path.

    :func:`own_booley_dir_relative`, except a directory outside the checkout
    (unsupported for repository paths) keeps the default ``.booley`` spelling,
    so those layouts behave as before.
    """
    try:
        return own_booley_dir_relative(checkout_root)
    except BooleyDirOutsideCheckoutError:
        return PurePosixPath(BOOLEY_DIR_NAME)


def in_checkout_booley_dir(checkout_root: Path) -> Path:
    """Return the checkout's own Booley Directory when it lies inside the checkout.

    ``<root>/<[project].dir>`` for a relative ``[project].dir``, else ``<root>/.booley``,
    keeping the caller's spelling of *checkout_root*. A directory outside the checkout
    (absolute ``[project].dir``) also yields ``<root>/.booley``: build trees and checkout
    core roots stay per checkout. Never reads ``BOOLEY_DIR`` or the process cache.
    """
    try:
        return checkout_root / own_booley_dir_relative(checkout_root)
    except BooleyDirOutsideCheckoutError:
        return checkout_root / BOOLEY_DIR_NAME


def reset_cache() -> None:
    """Clear cached result — for tests only."""
    global _cache
    _cache = None
