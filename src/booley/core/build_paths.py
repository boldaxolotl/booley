"""Checkout-local build-directory identity shared by Target inspection and Flows."""

from __future__ import annotations

import logging
import re
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path

from booley.core import file_lock
from booley.core.atomic_files import Durability, atomic_write_text
from booley.core.booley_dir import BOOLEY_DIR_NAME, create_build_folder
from booley.core.booley_dir_parts import EDALIZE_BUILDS
from booley.core.checkout_role import require_project_checkout
from booley.core.directories import make_directories
from booley.core.timefmt import utc_now_rfc3339

logger = logging.getLogger(__name__)

_NAME_SANITIZE_RE = re.compile(r"[^A-Za-z0-9_]+")
WORK_ROOT_STAMP_SUFFIX = ".last-used"


def work_root_for(work_dir: Path | str, flow: str, config: str, *, variant: str = "") -> Path:
    """Return the canonical per-(Flow, config[, variant]) build directory.

    Live under the checkout's own Booley Directory (``.booley``), independently
    of ambient Booley Directory overrides, so different worktrees cannot share mutable build caches. This only
    calculates a path; callers own directory creation, leasing and execution.
    """
    root = require_project_checkout(Path(work_dir))
    safe = _NAME_SANITIZE_RE.sub("_", config).strip("_") or "config"
    leaf = f"{safe}-{variant}" if variant else safe
    return EDALIZE_BUILDS.under(root / BOOLEY_DIR_NAME) / flow / leaf


def prepare_work_roots(work_dir: Path | str) -> None:
    """Create ``build/`` in the checkout's own Booley Directory before a build tree is written.

    ``build/`` holds its ``.gitignore`` of ``*`` (ADR 0111). A checkout without its
    own Booley Directory, or one removed meanwhile, is left to the writer's own
    ``make_directories`` refusal.
    """
    booley_dir = require_project_checkout(Path(work_dir)) / BOOLEY_DIR_NAME
    if booley_dir.is_dir():
        with suppress(FileNotFoundError):
            create_build_folder(booley_dir)


def write_build_tree_stamp(path: Path) -> None:
    """Record now as the last use of the build tree whose stamp is *path*.

    A failure is logged and swallowed: a missed stamp can cost a rebuild, never a run.
    """
    try:
        atomic_write_text(path, f"{utc_now_rfc3339()}\n", durability=Durability.NONE)
    except OSError as exc:
        logger.warning("cannot record the last use of build tree %s: %s", path, exc)


def work_root_lock_path(work_root: Path) -> Path:
    """The lock file of *work_root*: ``<flow>/.locks/<leaf>.lock``."""
    root = work_root.resolve()
    return root.parent / ".locks" / f"{root.name}.lock"


class BuildTreeLeaseError(OSError):
    """A shared lease on a build tree could not be taken."""


@contextmanager
def shared_work_root_lease(work_root: Path | str, *, timeout_s: float) -> Iterator[Path]:
    """Hold a shared lease on *work_root* and stamp it as used.

    Any number of holders coexist; the Flow-start cleanup, which retires an aged idle
    tree only under the exclusive lock, keeps the tree meanwhile. Where
    :func:`file_lock.shared_locks_supported` is false no lock file is made, so the cleanup
    keeps the tree. Waits up to *timeout_s* while a cleanup holds the lock; any I/O
    failure or the timeout raises :class:`BuildTreeLeaseError`.
    """
    root = Path(work_root).resolve()
    if not file_lock.shared_locks_supported():
        yield root
        return
    lock_path = work_root_lock_path(root)
    try:
        make_directories(lock_path.parent)
        handle = lock_path.open("a+b")
    except OSError as exc:
        raise BuildTreeLeaseError(f"cannot lease {root} via {lock_path}: {exc}") from exc
    with handle:
        try:
            file_lock.wait_for_file_lock(
                handle, timeout_s=timeout_s, preserve_contents=True, shared=True
            )
        except OSError as exc:
            raise BuildTreeLeaseError(f"cannot lease {root} via {lock_path}: {exc}") from exc
        try:
            write_build_tree_stamp(lock_path.with_name(f"{root.name}{WORK_ROOT_STAMP_SUFFIX}"))
            yield root
        finally:
            file_lock.release_file_lock(handle)
