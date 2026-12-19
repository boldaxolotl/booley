"""Shared symlink refusal for advisory runtime storage."""

from __future__ import annotations

from pathlib import Path

import pytest
from tests.conftest import symlink_or_skip

from booley.runtime.safe_storage import refuse_symlinks


def _linked_project(tmp_path: Path) -> tuple[Path, Path]:
    """Return ``(project/.booley, file)`` where the entry links to ``store``."""
    project = tmp_path / "proj"
    project.mkdir()
    store = tmp_path / "store"
    (store / "runtime").mkdir(parents=True)
    (store / "runtime" / "x.json").write_text("{}")
    symlink_or_skip(project / ".booley", store, target_is_directory=True)
    return project / ".booley", project / ".booley" / "common" / "runtime" / "x.json"


def test_refuse_symlinks_rejects_booley_directory_entry(tmp_path: Path) -> None:
    entry, record = _linked_project(tmp_path)

    with pytest.raises(OSError, match="symlink storage is unavailable"):
        refuse_symlinks(record)
    with pytest.raises(TypeError):
        refuse_symlinks(record, booley_dir=entry)  # type: ignore[call-arg]
