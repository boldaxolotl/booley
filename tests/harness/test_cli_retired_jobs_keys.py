"""``booley`` refuses a ``booley.toml`` that still sets retired config (ADR 0087, Goal Mode)."""

from __future__ import annotations

from pathlib import Path

import pytest

from booley.runtime import booley_dir
from booley.runtime.runtime_context import RuntimeLocation
from tests.harness.booley_cli_support import record_dispatch, run_booley
from tests.sandbox_venue_fake import place
from tests.subprocess_budget import run_bounded_child

PROJECT = '[project]\nname = "unit"\n'
JOBS = PROJECT + '\n[jobs]\nmax_heavy = 2\nheavy_memory = "8g"\n'
GOALS = PROJECT + "\n[goals]\nquiet_after = 60\n"


def _project(root: Path, toml: str = JOBS) -> Path:
    """A Git Project with one Booley Directory holding *toml*."""
    root.mkdir(parents=True)
    run_bounded_child(["git", "init", "-q", "-b", "main", str(root)], check=True)
    (root / ".booley").mkdir()
    (root / ".booley" / "booley.toml").write_bytes(toml.encode())
    return root


def _run(root: Path, monkeypatch: pytest.MonkeyPatch, *argv: str) -> int | str | None:
    monkeypatch.chdir(root)
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    booley_dir.reset_cache()
    return run_booley(monkeypatch, *argv)


@pytest.mark.parametrize(
    "toml, reasons",
    [
        (
            JOBS,
            [
                "max_heavy (line 5: memory admission replaced it)",
                "heavy_memory (line 6: memory admission replaced it)",
                "delete these lines",
            ],
        ),
        (PROJECT + "\n[jobs]\nqueue_max = 8\n", ["queue_max (line 5: the Job queue has no limit"]),
        (
            PROJECT + "\n[jobs]\nmax_light = 2\n",
            ["max_light (line 5: Specialists and the Mutation Flow are admitted by memory)"],
        ),
        (GOALS, ["[goals] section (line 4)", "delete the [goals] tables (lines 4-5)"]),
    ],
    ids=["heavy-slots", "queue_max", "max_light", "goals"],
)
def test_project_commands_refuse_retired_config(
    toml: str,
    reasons: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = _project(tmp_path / "proj", toml)
    for argv in (("targets",), ("resources",), ("flow", "sim", "--dry-run")):
        assert _run(root, monkeypatch, *argv) == 2, argv
        err = capsys.readouterr().err
        for reason in [*reasons, "type /booley-heal in a Developer Agent chat"]:
            assert reason in err, argv


@pytest.mark.parametrize("toml", [JOBS, GOALS], ids=["jobs", "goals"])
def test_the_heal_route_is_not_refused(
    toml: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _project(tmp_path / "proj", toml)
    place(monkeypatch, RuntimeLocation.HOST)
    calls = record_dispatch(monkeypatch, "doctor", "upgrade", "session")
    for argv in (
        ("doctor",),
        ("upgrade", "status", "--json"),
        ("session", "enter", "--", "true"),
        ("session", "prepare"),
    ):
        assert _run(root, monkeypatch, *argv) == 0, argv
    assert [args.command for args, _ in calls] == ["doctor", "upgrade", "session", "session"]


def test_a_linked_worktree_copy_is_not_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Only the Main Booley Directory's copy counts: an exported checkout stays measurable."""
    main = _project(tmp_path / "main", PROJECT)
    run_bounded_child(
        ["git", "-C", str(main), "-c", "user.name=t", "-c", "user.email=t@t", "commit",
         "-q", "--allow-empty", "-m", "init"],
        check=True,
    )  # fmt: skip
    worktree = tmp_path / "wt"
    run_bounded_child(["git", "-C", str(main), "worktree", "add", "-q", str(worktree)], check=True)
    (worktree / ".booley").mkdir(exist_ok=True)
    (worktree / ".booley" / "booley.toml").write_bytes(JOBS.encode())
    place(monkeypatch, RuntimeLocation.HOST)

    assert _run(worktree, monkeypatch, "resources") == 0
    assert "retired" not in capsys.readouterr().err
