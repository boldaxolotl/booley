"""Booley Directory selection.

:class:`BooleyPaths` resolves the Booley Directory for one explicit authority
boundary, resolving afresh on every call:
  - :meth:`BooleyPaths.from_ambient`: ``$BOOLEY_DIR`` or ancestor walk-up
  - :meth:`BooleyPaths.for_checkout`: prefer ``<root>/.booley``, else ambient
  - :meth:`BooleyPaths.for_authoritative_root`: bind ``<root>/.booley`` even when absent
  - :meth:`BooleyPaths.for_init`: bind the prospective directory for full initialization

Each instance separates Checkout Booley State (``checkout_dir``) from Common
Booley State (``common_dir``, the Main Booley Directory shared by every
checkout of the Project per ADR 0082). :meth:`BooleyPaths.path` resolves one
named Booley Directory path from the part that owns it, without creating
anything; :meth:`BooleyPaths.build_path` also prepares ``build/`` for a writer of
Build Booley State (:func:`create_build_folder`), and :meth:`BooleyPaths.common_path`
prepares ``common/`` for a writer of Common Booley State (:func:`create_common_folder`).

:func:`init_booley_dir_scope` pins ``$BOOLEY_DIR`` for the duration of full
initialization.
"""

from __future__ import annotations

import os
import tempfile
from collections.abc import Generator
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from stat import S_ISDIR, S_ISREG

from booley.core.atomic_files import Durability, atomic_replace_bytes
from booley.core.booley_dir_parts import (
    BUILD,
    COMMON_FOLDER,
    LEFTOVER_GIT,
    T3_WORKTREES,
    BooleyDirPart,
    BooleyDirPath,
)
from booley.core.booley_layout import (
    BOOLEY_DIR_NAME,
    BooleyLayoutError,
    OldBooleyLayoutError,
    SymlinkedBooleyDirError,
    is_non_project_home_entry,
    main_checkout_root,
    old_layout_error,
    reject_project_dir_config,
    require_current_layout,
    validate_selection,
)
from booley.core.checkout_role import require_project_checkout
from booley.core.directories import missing_directories, safe_rmtree

_SCOPED_INIT_BOOLEY_DIR: ContextVar[Path | None] = ContextVar(
    "_SCOPED_INIT_BOOLEY_DIR", default=None
)


@contextmanager
def init_booley_dir_scope(project_root: Path) -> Generator[Path]:
    """Keep every full-init lookup bound to the selected checkout.

    Init still reaches :meth:`BooleyPaths.from_ambient` lookups, which rank
    ``$BOOLEY_DIR`` above the starting directory. Publish the checkout-local
    directory there so an inherited value or the working directory cannot select
    another Project, and suppress the ambient missing-directory ``UserWarning``
    for that prospective path, then restore the caller's value.
    ``booley init --seed`` deliberately does not use this scope.
    """
    target = BooleyPaths.for_init(project_root).checkout_dir
    env_name = "BOOLEY_DIR"
    had_original = env_name in os.environ
    original = os.environ.get(env_name, "")
    os.environ[env_name] = str(target)
    token = _SCOPED_INIT_BOOLEY_DIR.set(target)
    try:
        yield target
    finally:
        _SCOPED_INIT_BOOLEY_DIR.reset(token)
        if had_original:
            os.environ[env_name] = original
        else:
            os.environ.pop(env_name, None)


def _validate_walkup_layout(current: Path, *, allow_symlink: bool = False) -> None:
    """Local unsupported layouts outrank ancestor selections."""
    for parent in (current, *current.parents):
        candidate = parent / BOOLEY_DIR_NAME
        if not (candidate.is_symlink() and is_non_project_home_entry(candidate)):
            try:
                require_current_layout(parent)
            except SymlinkedBooleyDirError:
                if not allow_symlink:
                    raise
        if candidate.is_dir() and not is_non_project_home_entry(candidate):
            break


def _environment_selection() -> Path | None:
    """Resolve the trusted CI/Docker selection, keeping the existing missing-path warning."""
    env = os.environ.get("BOOLEY_DIR")
    if env:
        validate_selection(Path(env))
        p = require_project_checkout(Path(env))
        if (owner := owning_checkout(p)) is not None:
            reject_project_dir_config(owner)
        if not p.is_dir() and p != _SCOPED_INIT_BOOLEY_DIR.get():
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


SELF_IGNORING_GITIGNORE = "*\n"
"""The ``.gitignore`` that makes an unversioned folder ignore itself and everything below it."""

_SELF_IGNORING_CONTENTS = (SELF_IGNORING_GITIGNORE.encode(), b"*")


def create_build_folder(booley_dir: Path) -> Path:
    """Return the ``build/`` folder of *booley_dir*, created holding a ``.gitignore`` of ``*``.

    See :func:`_create_self_ignoring_folder`; a leftover ``.build.*.tmp`` folder is
    classified as Build Booley State.
    """
    return _create_self_ignoring_folder(booley_dir, BUILD)


def create_common_folder(main_booley_dir: Path) -> Path:
    """Return the ``common/`` folder of *main_booley_dir*, created holding a ``.gitignore`` of ``*``.

    See :func:`_create_self_ignoring_folder` for the guarantees and errors.
    """
    return _create_self_ignoring_folder(main_booley_dir, COMMON_FOLDER)


def common_path(main_booley_dir: Path, entry: BooleyDirPath) -> Path:
    """Return *entry* below *main_booley_dir*'s ``common/``, created holding its ``.gitignore``.

    Only ``common/`` itself is created (:func:`create_common_folder`); *entry* and
    its parents are left to the writer.

    Raises:
        ValueError: *entry* is not Common Booley State below ``common/``.
    """
    if not entry.pattern.startswith(COMMON_FOLDER.pattern) or entry is COMMON_FOLDER:
        raise ValueError(f"not Common Booley State below {COMMON_FOLDER.pattern}: {entry.pattern}")
    create_common_folder(main_booley_dir)
    return entry.under(main_booley_dir)


def create_t3_worktrees_folder(booley_dir: Path) -> Path:
    """Return the ``t3-worktrees/`` folder of *booley_dir*, holding a ``.gitignore`` of ``*``.

    T3 Code creates its thread worktrees there; see :func:`_create_self_ignoring_folder`.
    A leftover ``.t3-worktrees.*.tmp`` folder is classified as Common Booley State.
    """
    return _create_self_ignoring_folder(booley_dir, T3_WORKTREES)


def _create_self_ignoring_folder(booley_dir: Path, row: BooleyDirPath) -> Path:
    """Return *row*'s folder under *booley_dir*, holding a ``.gitignore`` of ``*`` (ADR 0111).

    A new folder is assembled under a temporary name and renamed into place, so it
    never exists without its ``.gitignore``. In an existing folder only the
    ``.gitignore`` is written, and only when it is missing, a link, or not ``*``;
    everything else there (such as registered worktrees) is untouched. A link to a
    folder is kept and its target gains the file. *booley_dir* itself is never
    created. A creator killed before the rename leaves a ``.<name>.*.tmp`` folder.

    Raises:
        RemovedDirectoryError: *booley_dir* is a run root someone removed.
        FileNotFoundError: *booley_dir* does not exist.
        OSError: the folder cannot be created, or its name is taken by something
            that is not a directory (a dangling link included), which is left as is.
    """
    folder = row.under(booley_dir)
    if not folder.is_dir():
        missing_directories(booley_dir)  # a removed run root fails as removed
        prefix = f".{folder.name}."
        staging = Path(tempfile.mkdtemp(prefix=prefix, suffix=".tmp", dir=booley_dir))
        try:
            _write_staged_gitignore(staging)
            staging.rename(folder)
        except OSError:
            # Another writer won the rename, or the name is taken by a non-directory.
            if not folder.is_dir():
                raise
        finally:
            safe_rmtree(staging, protect_git_root=False)
    gitignore = folder / ".gitignore"
    if not _is_self_ignoring(gitignore):
        _replace_gitignore(folder)
    return folder


def _is_self_ignoring(gitignore: Path) -> bool:
    # Git reads no in-tree .gitignore through a link, and a pipe would block the read,
    # so only a regular file counts.
    try:
        if not S_ISREG(gitignore.lstat().st_mode):
            return False
        return gitignore.read_bytes() in _SELF_IGNORING_CONTENTS
    except OSError:  # missing, or not a readable file
        return False


def _replace_gitignore(folder: Path) -> None:
    # The replace swaps a link itself, never its target; create_parent=False keeps a
    # folder or Booley Directory removed meanwhile removed.
    atomic_replace_bytes(
        folder / ".gitignore",
        SELF_IGNORING_GITIGNORE.encode(),
        durability=Durability.NONE,
        create_parent=False,
    )


def _write_staged_gitignore(staging: Path) -> None:
    # A plain write never creates *staging*'s parents, so a Booley Directory removed
    # after mkdtemp fails here instead of coming back.
    (staging / ".gitignore").write_bytes(SELF_IGNORING_GITIGNORE.encode())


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
            if candidate.is_symlink() and not is_non_project_home_entry(candidate):
                raise SymlinkedBooleyDirError(candidate)
            if candidate.is_dir() and not is_non_project_home_entry(candidate):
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

    def path(self, entry: BooleyDirPath) -> Path:
        """Return *entry* in the part that owns it, without creating directories.

        A Common entry resolves under ``common_dir``, a Checkout entry under
        ``checkout_dir``.
        """
        base = self.common_dir if entry.part is BooleyDirPart.COMMON else self.checkout_dir
        return entry.under(base)

    def build_path(self, entry: BooleyDirPath) -> Path:
        """Return *entry* below the checkout's ``build/``, created holding its ``.gitignore``.

        Only ``build/`` itself is created (:func:`create_build_folder`); *entry*
        and its parents are left to the writer.

        Raises:
            ValueError: *entry* is not Build Booley State below ``build/``.
        """
        if not entry.pattern.startswith(BUILD.pattern) or entry is BUILD:
            raise ValueError(f"not Build Booley State below {BUILD.pattern}: {entry.pattern}")
        create_build_folder(self.checkout_dir)
        return self.path(entry)

    def common_path(self, entry: BooleyDirPath) -> Path:
        """Return *entry* below the Main Booley Directory's ``common/``, created with its
        ``.gitignore`` (:func:`common_path`).

        Raises:
            ValueError: *entry* is not Common Booley State below ``common/``.
        """
        return common_path(self.common_dir, entry)

    def contains(self, path: str | Path) -> Path | None:
        """Return a checkout-root Booley Directory path, or None if membership is unproven."""
        return contains(path, booley_dir=self.checkout_dir)


def _resolve_explicit_booley_dir(root: Path) -> Path | None:
    """Resolve the co-located Booley Directory for one root."""
    require_current_layout(root)
    local = root / BOOLEY_DIR_NAME
    if not local.is_dir():
        return None
    return local


def owning_checkout(selected: Path) -> Path | None:
    """Return the RTL checkout owning *selected*: its first strict ancestor with ``.git``.

    A ``.booley`` left as its own repository has a ``.git``; looking only at
    strict ancestors reaches the outer RTL checkout.
    """
    for parent in selected.absolute().parents:
        if (parent / ".git").exists():
            return parent
    return None


def is_leftover_booley_dir_repository(project_root: Path, booley_dir: Path) -> bool:
    """Whether *booley_dir* is this Project's Booley Directory and still holds its own ``.git``.

    The Project's Booley Directory is the one at *project_root* or at its main
    checkout, matched by file identity so that two spellings of one directory match.
    """
    if not os.path.lexists(LEFTOVER_GIT.under(booley_dir)):
        return False
    roots = [project_root]
    with suppress(BooleyLayoutError):
        roots.append(resolve_main_checkout_root(project_root))
    for root in roots:
        try:
            if (root / BOOLEY_DIR_NAME).samefile(booley_dir):
                return True
        except OSError:
            continue
    return False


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
    main_root = main_checkout_root(checkout)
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


def resolve_main_checkout_root(project_root: Path) -> Path:
    """Return the main checkout of *project_root*'s repository.

    Falls back to *project_root* outside Git or when the Git topology cannot be read.
    A malformed ``.git`` pointer raises ``BooleyLayoutError``.
    """
    return main_checkout_root(project_root) or project_root


def old_layout_errors(project_root: Path) -> list[OldBooleyLayoutError]:
    """The old-layout refusal of each Booley Directory a command at *project_root* reads.

    Those are the ``BOOLEY_DIR`` selection, the nearest Project ``.booley`` at or
    above *project_root*, and the Main Booley Directory of the repository of each
    checkout they belong to, each inspected once, resolved.
    """
    root = project_root.resolve()
    candidates: list[Path] = []
    checkouts: list[Path] = []
    if selection := os.environ.get("BOOLEY_DIR"):
        selected = Path(selection).resolve()
        candidates.append(selected)
        owner = owning_checkout(selected)
        # Only a checkout's own Booley Directory reaches its Main one, as in resolution.
        if owner is not None and selected == owner.resolve() / BOOLEY_DIR_NAME:
            checkouts.append(owner)
    checkout = root
    for parent in (root, *root.parents):
        entry = parent / BOOLEY_DIR_NAME
        if entry.is_dir() and not is_non_project_home_entry(entry):
            candidates.append(entry)
            checkout = parent
            break
    for each in (*checkouts, checkout):
        with suppress(BooleyLayoutError):
            # A malformed .git marker is the rest of Doctor's to report.
            candidates.append(resolve_main_checkout_root(each) / BOOLEY_DIR_NAME)
    resolved = dict.fromkeys(candidate.resolve() for candidate in candidates)
    errors = (old_layout_error(directory) for directory in resolved)
    return [error for error in errors if error is not None]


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
    a Project Root reached through two spellings matches itself.
    """
    root = project_root.absolute()
    checkout = root if (root / ".git").exists() else owning_checkout(root)
    try:
        if checkout is None:
            return (Path(os.path.normpath(root)) / BOOLEY_DIR_NAME).samefile(
                BooleyPaths.from_ambient(root).common_dir
            )
        main = main_checkout_root(checkout)
        if main is None or main.resolve() != checkout.resolve():
            return False
        selected = BooleyPaths.from_ambient(checkout).common_dir
        own = Path(os.path.normpath(checkout)) / BOOLEY_DIR_NAME
        if own.exists() and own.samefile(selected):
            return True
        # A selection outside every checkout is the host's own choice for this one.
        return owning_checkout(selected.resolve()) is None
    except (OSError, RuntimeError, ValueError):
        # Unclassifiable: no Project, an unsupported layout or an unreadable marker.
        return False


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


def contains(path: str | Path, *, booley_dir: Path) -> Path | None:
    """Return a selected-root Booley Directory path, or None if membership is unproven.

    Directory identity admits independent mount spellings, including missing
    descendants of an existing root. File hardlinks do not establish membership.
    Resolve internal symlinks while retaining the selected root spelling for aliases.
    Rebasing selects root authority; asymmetric mounts need not preserve leaf identity.
    Filesystem errors fail closed; malformed paths propagate.
    This predicate does not authorize mutation or provide a race-free file open.
    """
    candidate = Path(path)
    try:
        root = booley_dir.resolve()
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
