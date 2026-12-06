"""Per-Project lock serializing worktree preparation and rollback."""

from __future__ import annotations

import logging
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

from booley.core.booley_layout import BooleyLayoutError, layout_metadata_location
from booley.core.file_lock import release_file_lock, wait_for_file_lock
from booley.core.private_store import PrivateStore

logger = logging.getLogger(__name__)


def _ensure_layout_metadata(root: Path) -> Path:
    """Create coordination storage without weakening host-private config directories."""
    directory, private_anchor = layout_metadata_location(root)
    if private_anchor is not None:
        return PrivateStore(
            directory, private_anchor, "Project coordination", BooleyLayoutError
        ).ensure_directory()
    directory.mkdir(parents=True, exist_ok=True)
    return directory


@contextmanager
def worktree_mutation_lock(root: Path, *, timeout_s: float = 30) -> Generator[None]:
    """Serialize worktree prepare, guidance linking and rollback within one Project."""
    directory = _ensure_layout_metadata(root)
    with (directory / "worktree-mutation.lock").open("a+") as handle:
        wait_for_file_lock(
            handle,
            timeout_s=timeout_s,
            on_wait=lambda: logger.warning(
                "another worktree change of this Project is running; waiting up to %gs", timeout_s
            ),
        )
        try:
            yield
        finally:
            release_file_lock(handle)
