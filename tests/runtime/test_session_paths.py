"""Session runtime layout shared by every execution mode."""

from __future__ import annotations

from pathlib import Path

import pytest

from booley.runtime import session_paths


def test_explicit_root_names_its_jobs_directory_without_reading_the_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BOOLEY_LOGS_DIR", str(tmp_path / "session-logs"))
    monkeypatch.setenv("BOOLEY_RUNTIME_DIR", str(tmp_path / "session-runtime"))

    assert session_paths.session_jobs_dir(tmp_path / "goal" / ".runtime") == (
        tmp_path / "goal" / ".runtime" / "jobs"
    )
