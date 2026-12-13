"""Behavior of the marker-guarded Setup run-root cleanup, driven through the CLI."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import pytest

from booley.harness.setup import cleanup_cli
from tests.booley_checkouts_support import LAYOUTS, RUNTIMES, linked_worktree
from tests.conftest import running_as_root

MARKER = ".booley-setup-run"


def _cli(root: Path, capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, dict]:
    """Run ``booley cleanup <argv> --json``; a refusal returns ``{"error": stderr}``."""
    code, out, err = _run(root, capsys, *argv, "--json")
    return code, json.loads(out) if out.strip() else {"error": err}


def _run(root: Path, capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    parser = argparse.ArgumentParser()
    cleanup_cli.add_subparser(parser.add_subparsers(dest="command", required=True))
    args = parser.parse_args(["cleanup", *argv])
    args.project_root = ""  # the root command normalizes an absent root alias to empty
    code = cleanup_cli.run(args, root)
    out, err = capsys.readouterr()
    return code, out, err


def _prepared(tmp_path: Path, capsys, run_id: str = "r1") -> tuple[Path, Path]:
    """A project with one prepared run root; returns ``(booley_dir, run_root)``."""
    booley_dir = tmp_path / ".booley"
    booley_dir.mkdir(exist_ok=True)
    assert _cli(tmp_path, capsys, "prepare", "--run-id", run_id)[1].get("status") == "prepared"
    return booley_dir, booley_dir / "build" / "setup" / run_id


def test_prepare_creates_marked_run_root(tmp_path, capsys):
    (tmp_path / ".booley").mkdir()
    code, out = _cli(tmp_path, capsys, "prepare", "--run-id", "r1")
    run_root = tmp_path / ".booley" / "build" / "setup" / "r1"
    assert (code, out["status"], out["run_root"]) == (0, "prepared", str(run_root))
    assert (run_root / MARKER).is_file()
    code, generated = _cli(tmp_path, capsys, "prepare")
    assert code == 0 and generated["run_id"] and Path(generated["run_root"]).is_dir()


def test_prepare_rejects_unsafe_and_duplicate_run_ids(tmp_path, capsys):
    (tmp_path / ".booley").mkdir()
    for run_id in (".", "..", "a/b", "é"):
        assert _cli(tmp_path, capsys, "prepare", "--run-id", run_id)[0] == 2
    assert not (tmp_path / ".booley" / "build").exists()
    assert _cli(tmp_path, capsys, "prepare", "--run-id", "dup")[1].get("status") == "prepared"
    assert _cli(tmp_path, capsys, "prepare", "--run-id", "dup")[0] == 2
    for operation in ("preview", "apply"):
        with pytest.raises(SystemExit) as refused:
            _cli(tmp_path, capsys, operation)  # only prepare may pick its own run id
        assert refused.value.code == 2


def test_apply_refuses_unowned_run_root(tmp_path, capsys):
    _, run_root = _prepared(tmp_path, capsys)
    (run_root / MARKER).unlink()
    (run_root / "manifest.json").write_text("{}", encoding="utf-8")
    code, out = _cli(tmp_path, capsys, "apply", "--run-id", "r1")
    assert code == 2 and MARKER in out["error"]
    assert (run_root / "manifest.json").exists()


def test_apply_failure_keeps_marker_for_retry(tmp_path, capsys):
    if running_as_root():
        pytest.skip("directory permissions are not enforced here")
    _, run_root = _prepared(tmp_path, capsys)
    locked = run_root / "locked"
    locked.mkdir()
    (locked / "f.log").write_text("x", encoding="utf-8")
    locked.chmod(0o500)
    try:
        code, out = _cli(tmp_path, capsys, "apply", "--run-id", "r1")
        assert code == 1 and out["kept"][0]["reason"]
        assert (run_root / MARKER).is_file()
    finally:
        locked.chmod(0o700)
    assert _cli(tmp_path, capsys, "apply", "--run-id", "r1")[1]["status"] == "removed"


def test_repeated_apply_reports_root_already_gone(tmp_path, capsys):
    _prepared(tmp_path, capsys)
    assert _cli(tmp_path, capsys, "apply", "--run-id", "r1")[1]["status"] == "removed"
    code, out = _cli(tmp_path, capsys, "apply", "--run-id", "r1")
    assert (code, out["status"], out["kept"]) == (0, "gone", [])


def test_preview_lists_files_and_mutates_nothing(tmp_path, capsys):
    _, run_root = _prepared(tmp_path, capsys)
    (run_root / "a.log").write_text("abc", encoding="utf-8")
    (run_root / "b.log").write_text("de", encoding="utf-8")
    tree = sorted(p.relative_to(tmp_path) for p in tmp_path.rglob("*"))

    code, out = _cli(tmp_path, capsys, "preview", "--run-id", "r1")

    assert (code, out["status"]) == (0, "preview")
    assert all(set(row) == {"path", "bytes"} for row in out["files"])
    assert {row["path"]: row["bytes"] for row in out["files"]} == {
        MARKER: (run_root / MARKER).stat().st_size,
        "a.log": 3,
        "b.log": 2,
    }
    assert out["bytes"] == sum(row["bytes"] for row in out["files"])
    assert sorted(p.relative_to(tmp_path) for p in tmp_path.rglob("*")) == tree
    assert _cli(tmp_path, capsys, "preview", "--run-id", "absent")[1]["status"] == "gone"
    code, text, _ = _run(tmp_path, capsys, "preview", "--run-id", "r1")
    assert code == 0 and text.startswith(f"preview: {run_root} (")
    assert {"  a.log (3 bytes)", "  b.log (2 bytes)"} <= set(text.splitlines())
    assert "[attached]" not in text


def test_apply_restores_marker_when_final_rmdir_fails(tmp_path, capsys, monkeypatch):
    """A file appearing at the last moment must leave the root retryable, not unowned."""
    _, run_root = _prepared(tmp_path, capsys)
    real_rmdir = Path.rmdir
    real_touch = Path.touch

    def failing_rmdir(path: Path) -> None:
        if path == run_root:
            raise OSError("directory not empty")
        real_rmdir(path)

    def failing_touch(path: Path, mode: int = 0o666, exist_ok: bool = True) -> None:
        if path == run_root / MARKER:
            raise OSError("read-only file system")
        real_touch(path, mode=mode, exist_ok=exist_ok)

    monkeypatch.setattr(Path, "rmdir", failing_rmdir)
    code, out = _cli(tmp_path, capsys, "apply", "--run-id", "r1")
    assert (code, out["status"]) == (1, "kept") and (run_root / MARKER).is_file()
    assert all(set(row) == {"path", "bytes"} for row in out["files"])
    code, text, _ = _run(tmp_path, capsys, "apply", "--run-id", "r1")
    assert code == 1 and text.startswith(f"kept: {run_root} (") and (run_root / MARKER).is_file()
    assert f"kept: directory not empty: {run_root}" in text.splitlines()

    monkeypatch.setattr(Path, "touch", failing_touch)
    code, out = _cli(tmp_path, capsys, "apply", "--run-id", "r1")
    assert (code, out["status"]) == (1, "kept") and len(out["kept"]) == 2
    assert out["kept"][0] == {"reason": "directory not empty", "path": str(run_root)}
    assert out["kept"][1]["path"] == str(run_root / MARKER)
    assert "read-only file system" in out["kept"][1]["reason"]
    assert f"remove {run_root} by hand" in out["kept"][1]["reason"]
    (run_root / MARKER).write_text("x", encoding="utf-8")
    code, text, _ = _run(tmp_path, capsys, "apply", "--run-id", "r1")
    lines = text.splitlines()
    assert code == 1 and text.startswith(f"kept: {run_root} (")
    assert f"kept: directory not empty: {run_root}" in lines
    assert any(
        line.startswith("kept: could not restore .booley-setup-run (read-only file system)")
        and line.endswith(f": {run_root / MARKER}")
        for line in lines
    )

    monkeypatch.undo()
    (run_root / MARKER).write_text("x", encoding="utf-8")
    code, text, _ = _run(tmp_path, capsys, "apply", "--run-id", "r1")
    assert code == 0 and text.startswith(f"removed: {run_root} (")
    assert not run_root.exists()


def test_apply_refuses_when_booley_directory_cannot_be_resolved(tmp_path, capsys):
    booley_dir, run_root = _prepared(tmp_path, capsys)
    (booley_dir / "config").mkdir(parents=True, exist_ok=True)
    (booley_dir / "config" / "booley.toml").write_bytes(b'[project]\ndir = "state"\n')
    code, out = _cli(tmp_path, capsys, "apply", "--run-id", "r1")
    assert code == 2 and "cannot resolve" in out["error"] and (run_root / MARKER).exists()


def test_prepare_refuses_when_build_is_a_file(tmp_path, capsys):
    booley_dir = tmp_path / ".booley"
    booley_dir.mkdir()
    (booley_dir / "build").write_text("not a directory", encoding="utf-8")
    code, out = _cli(tmp_path, capsys, "prepare", "--run-id", "r1")
    assert code == 2 and "error" in out


@pytest.mark.parametrize("runtime", RUNTIMES)
@pytest.mark.parametrize("layout", LAYOUTS)
def test_apply_from_worktree_removes_checkout_run_root_without_touching_main(
    tmp_path, capsys, monkeypatch, layout, runtime
):
    """Cleanup removes the checkout run root directly without touching main's Booley Directory."""
    main, worktree = linked_worktree(tmp_path, monkeypatch, layout=layout, runtime=runtime)
    common = main / ".booley"
    leftover_log = common / "findings.jsonl"
    leftover_log.write_bytes(b"corrupt pre-upgrade findings line\n")
    run_root = worktree / ".booley" / "build" / "setup" / "r1"
    assert _cli(worktree, capsys, "prepare", "--run-id", "r1")[1]["status"] == "prepared"
    (run_root / "doctor.log").write_bytes(b"evidence\n")

    code, out = _cli(worktree, capsys, "preview", "--run-id", "r1")
    assert (code, out["status"]) == (0, "preview")
    assert all(set(row) == {"path", "bytes"} for row in out["files"])
    code, text, _ = _run(worktree, capsys, "preview", "--run-id", "r1")
    assert code == 0 and "  doctor.log (9 bytes)" in text.splitlines()
    assert "[attached]" not in text

    code, out = _cli(worktree, capsys, "apply", "--run-id", "r1")
    assert (code, out["status"], out["kept"]) == (0, "removed", [])
    assert not run_root.exists()
    assert leftover_log.read_bytes() == b"corrupt pre-upgrade findings line\n"
    assert not (common / "setup-evidence").exists()
    assert not (worktree / ".booley" / "common" / "setup-evidence").exists()
