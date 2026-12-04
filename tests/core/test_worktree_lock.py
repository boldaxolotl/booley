"""Per-Project worktree mutation lock outside Git."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from booley.core.booley_layout import layout_metadata
from booley.core.worktree_lock import worktree_mutation_lock


def test_lock_outside_git_keeps_host_config_private(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / "config"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config))
    # boundary: user_paths.config_dir reads the host's XDG/AppData location.
    monkeypatch.setattr("booley.core.booley_layout.config_dir", lambda: config / "booley")
    root = tmp_path / "project"
    (root / ".booley").mkdir(parents=True)
    with worktree_mutation_lock(root):
        assert layout_metadata(root).is_dir()
    if os.name != "nt":
        assert stat.S_IMODE((config / "booley").stat().st_mode) == 0o700
