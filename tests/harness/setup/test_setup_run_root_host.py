"""Cases from ``test_setup_run_root.py`` that exercise real OS behavior on a Windows host."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.conftest import symlink_or_skip
from tests.harness.setup.test_setup_run_root import MARKER, _cli, _prepared


def test_apply_removes_only_the_run_root(tmp_path, capsys):
    booley_dir, run_root = _prepared(tmp_path, capsys)
    _, sibling = _prepared(tmp_path, capsys, "r2")
    outside = tmp_path / "outside.txt"
    other = booley_dir / "build" / "other" / "x.log"
    other.parent.mkdir()
    for path in (outside, other, sibling / "keep.log", tmp_path / "booley.toml"):
        path.write_text("keep", encoding="utf-8")
    (run_root / "sub").mkdir()
    (run_root / "sub" / "doctor.log").write_text("transient", encoding="utf-8")
    symlink_or_skip(run_root / "link", outside)

    code, out = _cli(tmp_path, capsys, "apply", "--run-id", "r1")

    assert (code, out["status"], out["kept"]) == (0, "removed", [])
    assert out["bytes"] >= len("transient")
    assert not run_root.exists()
    assert all(
        p.exists() for p in (outside, other, sibling / "keep.log", tmp_path / "booley.toml")
    )


@pytest.mark.parametrize("link", ["build", "build/setup", "build/setup/r"])
def test_apply_refuses_symlinked_boundaries(tmp_path, capsys, link):
    """A link at ``build``, ``build/setup`` or the run root is refused and named."""
    real = tmp_path / "real"
    (real / "build" / "setup" / "r").mkdir(parents=True)
    (real / "build" / "setup" / "r" / MARKER).write_text("x", encoding="utf-8")
    (real / "build" / "setup" / "r" / "keep.txt").write_text("keep", encoding="utf-8")
    project = tmp_path / "project"
    project.mkdir()
    booley_dir = project / ".booley"
    booley_dir.mkdir()
    # Real directories down to the parent, then one symlink to the real tree.
    parts = Path(link).parts
    holder = booley_dir
    for part in parts[:-1]:
        (holder / part).mkdir()
        holder /= part
    symlink_or_skip(holder / parts[-1], real.joinpath(*parts), target_is_directory=True)

    code, out = _cli(project, capsys, "apply", "--run-id", "r")

    assert code == 2 and f"refusing symlinked path: {booley_dir / link}" in out["error"]
    assert (real / "build" / "setup" / "r" / "keep.txt").exists()
    assert (real / "build" / "setup" / "r" / MARKER).exists()


@pytest.mark.parametrize("operation", ["prepare", "preview", "apply"])
def test_symlinked_booley_directory_is_refused(tmp_path, capsys, monkeypatch, operation):
    """A symlinked ``.booley`` is refused before acting, naming the link and conversion steps."""
    project = tmp_path / "project"
    project.mkdir()
    store = tmp_path / "store"
    store.mkdir()
    booley_dir = project / ".booley"
    symlink_or_skip(booley_dir, store, target_is_directory=True)
    monkeypatch.delenv("BOOLEY_DIR", raising=False)

    code, out = _cli(project, capsys, operation, "--run-id", "r1")

    assert code == 2
    assert str(booley_dir) in out["error"]
    assert str(store.resolve()) in out["error"]
    assert "booley init" in out["error"]
    assert booley_dir.is_symlink()
    assert not (store / "tmp").exists()
