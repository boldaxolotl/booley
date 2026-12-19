"""Select one physical Booley Directory namespace for linked worktrees."""

from __future__ import annotations

import os
from pathlib import Path, PurePosixPath

from booley.core.booley_dir import BOOLEY_DIR_NAME, BooleyPaths
from booley.runtime.worktrees._errors import WorktreeError


class BooleyDirMismatchError(WorktreeError, ValueError):
    """The ambient or configured Booley Directory is not the checkout's own, usable one."""


def worktree_state_dir(project_root: Path, *, booley_dir: Path | None = None) -> Path:
    """Return the Booley Directory for linked worktrees: *booley_dir*, else the Main one.

    A checkout-local spelling is used only when it names that same directory.
    """
    root = project_root.resolve()
    selected = (
        booley_dir.resolve()
        if booley_dir is not None
        else BooleyPaths.from_ambient(root).common_dir
    )
    local = BooleyPaths.for_checkout(root).checkout_dir
    try:
        local.relative_to(root)
        if local.samefile(selected):
            return local
    except (OSError, ValueError):
        pass
    return selected


def _is_same_directory(first: Path, second: Path) -> bool:
    try:
        return first.samefile(second)
    except OSError:
        return False


def _require_ambient_booley_dir(own: Path, ambient: str) -> None:
    """Refuse a ``BOOLEY_DIR`` that does not name *own*, the checkout's Booley Directory."""
    selected = Path(ambient)
    # An absent default ``.booley`` can only match by spelling.
    if Path(os.path.normpath(selected.absolute())) == own or _is_same_directory(selected, own):
        return
    raise BooleyDirMismatchError(
        f"BOOLEY_DIR={ambient} is not this checkout's Booley Directory {own}; "
        "unset BOOLEY_DIR or point it at that directory"
    )


def worktree_booley_dir(project_root: Path) -> PurePosixPath:
    """Return the checkout's Booley Directory relative to its root, or refuse worktree creation.

    Raises:
        BooleyDirMismatchError: ``BOOLEY_DIR`` names any other directory.
    """
    root = Path(os.path.normpath(project_root.absolute()))
    relative = PurePosixPath(BOOLEY_DIR_NAME)
    own = root / relative
    ambient = os.environ.get("BOOLEY_DIR")
    if ambient:
        _require_ambient_booley_dir(own, ambient)
    return relative
