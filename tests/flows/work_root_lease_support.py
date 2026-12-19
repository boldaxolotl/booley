"""Test probe for whether an Edalize work-root lock is currently held."""

from __future__ import annotations

from pathlib import Path

from booley.core.build_paths import work_root_lock_path
from booley.core.file_lock import try_file_lock


def is_work_root_leased(work_root: Path) -> bool:
    """Return whether *work_root*'s exclusive lock file is currently held."""
    lock_path = work_root_lock_path(work_root)
    if not lock_path.exists():
        return False
    with lock_path.open("a+", encoding="utf-8") as handle, try_file_lock(handle) as acquired:
        return not acquired
