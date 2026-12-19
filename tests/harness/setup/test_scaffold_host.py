"""Cases from ``test_scaffold.py`` that exercise real OS behavior on a Windows host."""

from __future__ import annotations

from pathlib import Path

import pytest

from booley.harness.setup.scaffold import scaffold_files, step_scaffold
from tests.conftest import symlink_or_skip
from tests.harness.setup.test_scaffold import (
    _args,
    _choices,
    _ctx,
    _docker_helper_uses_subprocess_run,  # noqa: F401  autouse fixture
)


def test_step_writes_everything_in_fresh_repo(tmp_path: Path, monkeypatch, capsys) -> None:
    ctx = _ctx(tmp_path, monkeypatch)
    assert step_scaffold(ctx, _args()) is True
    assert ctx.results[-1].status == "ok"
    written = {p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*") if p.is_file()}
    assert written == set(scaffold_files(_choices()))
    # The closing hint names the real Target, not a bare axis.
    assert "target 'sim_my_ip'" in capsys.readouterr().out


def test_step_refuses_symlinked_booley_directory(tmp_path: Path, monkeypatch, capsys) -> None:
    project = tmp_path / "project"
    project.mkdir()
    store = tmp_path / "store"
    store.mkdir()
    symlink_or_skip(project / ".booley", store, target_is_directory=True)
    ctx = _ctx(project, monkeypatch)

    with pytest.raises(ValueError, match="outside Project Root"):
        step_scaffold(ctx, _args())

    assert not (store / "booley.toml").exists()
    capsys.readouterr()


def test_step_check_only_writes_nothing(tmp_path: Path, monkeypatch, capsys) -> None:
    ctx = _ctx(tmp_path, monkeypatch, check_only=True)
    assert step_scaffold(ctx, _args()) is True
    assert ctx.results[-1].status == "warn"
    assert list(tmp_path.iterdir()) == []
    capsys.readouterr()
