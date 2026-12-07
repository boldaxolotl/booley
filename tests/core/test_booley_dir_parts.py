"""Booley Directory path classification: Common vs Checkout Booley State (ADR 0082)."""

from __future__ import annotations

import os
import shutil
import stat
from pathlib import Path, PurePath, PureWindowsPath

import pytest


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("booley.toml", "versioned"),
        ("cores/ip/deep/x.core", "versioned"),
        ("flow-reports/sim/1/report.json", "source-tied"),
        ("worktrees/s1/file", "common"),
        # T3 Code worktrees live in Common state (#4564).
        ("t3-worktrees/work/t3-1a2b3c4d-0123456789abcdef/rtl/top.sv", "common"),
        (".directory-relocation.json", "common"),  # a dotted name, not a temporary
        (".baseline-wt-1-ab/x", "common"),  # a wildcard pattern
        # The deepest matching pattern wins.
        ("goals/G1/record.json", "common"),
        ("goals/history/G1.md", "versioned"),
        ("runtime/doctor/x", "common"),
        ("runtime/doctor/core-resolve/x", "source-tied"),
        # A Windows spelling classifies like POSIX.
        (PureWindowsPath("goals", "history", "x"), "versioned"),
        (PureWindowsPath("goals", "G1", "x"), "common"),
        # An atomic-write temporary takes the class of the file it replaces.
        ("runtime/.doctor_stamp.json.1234.tmp", "common"),
        (".booley.toml.ab12cd.tmp", "versioned"),
        (".gitignore.ab12cd.tmp", "versioned"),
        # Paths Booley writes in normal use (#5625).
        (".runtime/dashboard.log", "source-tied"),
        (".runtime/t3-serve.log", "source-tied"),
        (".runtime/sim-runs/r1/t1/1/attempt.json", "source-tied"),
        (".runtime/pre-sim/fw-cache/fw.hex", "source-tied"),
        (".runtime/commit-export", "source-tied"),
        ("reviews/0123abc/run-1.json", "common"),
        ("reviews.toml", "versioned"),
        # Retired leftovers keep the class an earlier version gave them.
        ("criteria.toml", "versioned"),
        ("tickets/board/t.md", "common"),
        ("tickets/history/t.md", "versioned"),
        ("goalsets/g.md", "common"),
        (".runtime/mutation_tester/x", "source-tied"),
        (".runtime/staged-runtime-inputs/0a1b.json", "source-tied"),
    ],
)
def test_paths_are_classified(path: str | PurePath, expected: str) -> None:
    """Snapshots copy only Versioned paths and Common state stays in main (ADR 0082, #2849)."""
    from booley.core.booley_dir_parts import (
        BooleyDirClass,
        BooleyDirPart,
        booley_dir_class,
        booley_dir_part,
    )

    assert booley_dir_class(path) is BooleyDirClass(expected)
    part = BooleyDirPart.COMMON if expected == "common" else BooleyDirPart.CHECKOUT
    assert booley_dir_part(path) is part


def test_retired_paths_are_leftovers_outside_the_live_table():
    from booley.core import booley_dir_parts
    from booley.core.booley_dir_parts import (
        LINKED_WORKTREE_DIRECTORIES,
        LIVE_BOOLEY_DIR_PATHS,
        RETIRED_GOALS_DIR,
        RETIRED_GOALSETS_DIR,
        RETIRED_LEFTOVER_PATHS,
        RETIRED_MUTATION_SCRATCH_DIR,
        RETIRED_TICKET_HISTORY_DIR,
        RETIRED_TICKETS_DIR,
        in_linked_worktree,
    )

    retired = {
        ".baseline-wt-*/",
        "goals/",
        "goals/history/",
        "goalsets/",
        "criteria.toml",
        "tickets/",
        "tickets/history/",
        ".runtime/mutation_tester/",
        ".runtime/staged-runtime-inputs/",
        "tmp/fusesoc-isolated-cores/",
        "tmp/core-projection-publication/",
        "findings.jsonl",
        "findings.jsonl.tmp",
        ".runtime/findings.lock",
        "BOOLEY-FEEDBACK.md",
        "FEEDBACK-REPORT.md",
    }
    assert retired.isdisjoint(LIVE_BOOLEY_DIR_PATHS)
    assert ".baseline-wt-*/" not in LINKED_WORKTREE_DIRECTORIES
    assert in_linked_worktree(".baseline-wt-1-ab/x")
    # The names the remaining readers use are on the leftover list.
    for directory in (
        booley_dir_parts.RETIRED_BASELINE_WORKTREE_DIR,
        RETIRED_GOALS_DIR,
        RETIRED_GOALSETS_DIR,
        RETIRED_TICKETS_DIR,
        RETIRED_TICKET_HISTORY_DIR,
        f".runtime/{RETIRED_MUTATION_SCRATCH_DIR}",
    ):
        assert f"{directory}/" in RETIRED_LEFTOVER_PATHS


def test_unclassified_path_is_rejected():
    from booley.core.booley_dir_parts import UnclassifiedBooleyPathError, booley_dir_part

    for path in (
        "not-booley/x",
        "runtime",
        ".runtime",
        "tmp",
        "../booley.toml",
        "/booley.toml",
        ".unknown.1234.tmp",
    ):
        with pytest.raises(UnclassifiedBooleyPathError):
            booley_dir_part(path)


def test_walk_yields_topmost_uniform_entries(tmp_path):
    from booley.core.booley_dir_parts import BooleyDirClass, iter_booley_dir

    def touch(relative: str) -> None:
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x\n", encoding="utf-8")

    for relative in (
        "cores/ip/deep/file.core",  # One entry: the whole subtree is versioned.
        "goals/G1/record.json",  # goals/ is Common but goals/history/ is not.
        "goals/history/H1.md",
        "runtime/jobs/j1/state.json",  # runtime/ is a container.
        "runtime/unknown.json",
        "runtime/doctor/core-resolve/x",
        "runtime/doctor/stale.lock",
        "eval_tmp/x",  # Unclassified, no rows below: one entry, not walked.
    ):
        touch(relative)
    (tmp_path / "linked").symlink_to(tmp_path / "cores", target_is_directory=True)
    (tmp_path / "tickets").mkdir()
    (tmp_path / "tickets" / "history").mkdir()

    walked = dict(iter_booley_dir(tmp_path))

    assert walked == {
        "cores": BooleyDirClass.VERSIONED,
        "eval_tmp": None,
        "goals/G1": BooleyDirClass.COMMON,
        "goals/history": BooleyDirClass.VERSIONED,
        "linked": None,  # A symlink is a leaf, never followed.
        "runtime/doctor/core-resolve": BooleyDirClass.SOURCE_TIED,
        "runtime/doctor/stale.lock": BooleyDirClass.COMMON,
        "runtime/jobs": BooleyDirClass.COMMON,
        "runtime/unknown.json": None,
        "tickets/history": BooleyDirClass.VERSIONED,
    }
    assert list(walked) == sorted(walked)


def test_copy_snapshot_reports_an_unreadable_source(tmp_path: Path) -> None:
    from booley.runtime.worktrees import SnapshotError, copy_snapshot

    with pytest.raises(SnapshotError, match="cannot list the Booley Directory for the Snapshot"):
        copy_snapshot(tmp_path / "missing", tmp_path / "copy")


def test_copy_snapshot_names_every_unclassified_path_without_git(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from booley.runtime.worktrees import copy_snapshot

    source = tmp_path / "data"
    (source / "eval_tmp").mkdir(parents=True)
    (source / "eval_tmp" / "x").write_text("x\n", encoding="utf-8")
    copied_leftovers = {"goals/history/H1.md", "tickets/history/t.md", "criteria.toml"}
    leftovers = copied_leftovers | {
        ".baseline-wt-1-ab/x",
        "goals/G1/record.json",
        "tickets/board/t.md",
        "goalsets/g.md",
        ".runtime/mutation_tester/x",
    }
    for relative in leftovers:
        (source / relative).parent.mkdir(parents=True, exist_ok=True)
        (source / relative).write_text("x\n", encoding="utf-8")
    no_tools = tmp_path / "no-tools"
    no_tools.mkdir()
    monkeypatch.setenv("PATH", str(no_tools))

    # No Snapshot line for a leftover.
    assert copy_snapshot(source, tmp_path / "copy") == ["eval_tmp"]
    assert {name for name in leftovers if (tmp_path / "copy" / name).is_file()} == copied_leftovers
    assert all((source / name).is_file() for name in leftovers)


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
@pytest.mark.parametrize("git", ["missing", "failing"])
def test_unclassified_paths_names_every_path_when_git_cannot_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git: str
) -> None:
    from booley.runtime.worktrees import unclassified_paths

    for relative in ("README.md", "sim/main.cc", "cores/ip.core"):
        (tmp_path / relative).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / relative).write_text("x\n", encoding="utf-8")
    if git == "missing":
        no_tools = tmp_path.parent / f"{tmp_path.name}-no-tools"
        no_tools.mkdir()
        monkeypatch.setenv("PATH", str(no_tools))
    else:
        # A Paired Checkout whose main repository is out of reach: Git exits 128.
        (tmp_path / ".git").write_text(f"gitdir: {tmp_path / 'gone'}\n", encoding="utf-8")

    # Untracked as far as Doctor can tell, so each one still warns.
    assert unclassified_paths(tmp_path) == ["README.md", "sim"]


def test_a_configured_directory_never_reclassifies_booley_state(tmp_path: Path) -> None:
    from booley.core.booley_dir_parts import (
        BOOLEY_DIR_PATHS,
        BooleyDirClass,
        iter_booley_dir,
        with_versioned_directory,
    )

    for relative in ("waivers/approved/a.toml", "waivers/other/x"):
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x\n", encoding="utf-8")

    rows = with_versioned_directory("waivers/approved")

    assert dict(iter_booley_dir(tmp_path, rows=rows)) == {
        "waivers/approved": BooleyDirClass.VERSIONED,
        "waivers/other": None,
    }
    for name in ("worktrees", "tmp", "cores/waivers"):
        assert with_versioned_directory(name) is BOOLEY_DIR_PATHS


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
def test_copy_snapshot_names_unclassified_paths_and_skips_tool_state(tmp_path: Path) -> None:
    from booley.runtime.worktrees import copy_snapshot

    source = tmp_path / "data"
    for relative in (
        "eval_tmp/x",
        "cores/ip/x.core",
        "cores/ip/.git/HEAD",
        "cores/ip/rtl.v",
        "cores/ip/.venv/bin/python",
        "cores/ip/__pycache__/m.pyc",
    ):
        (source / relative).parent.mkdir(parents=True, exist_ok=True)
        (source / relative).write_text("x\n", encoding="utf-8")
    destination = tmp_path / "copy"

    assert copy_snapshot(source, destination) == ["eval_tmp"]

    copied = sorted(path.relative_to(destination).as_posix() for path in destination.rglob("*"))
    assert [path for path in copied if path.startswith("cores/ip/")] == [
        "cores/ip/rtl.v",
        "cores/ip/x.core",
    ]


@pytest.mark.skipif(os.name == "nt", reason="needs symlinks and FIFOs")
def test_copy_snapshot_replaces_existing_entries_without_following_links(tmp_path: Path) -> None:
    from booley.runtime.worktrees import SnapshotError, copy_snapshot

    source, destination = tmp_path / "data", tmp_path / "copy"
    outside = tmp_path / "outside.txt"
    outside.write_text("keep\n", encoding="utf-8")
    for folder in (source / "cores", source / "tools", destination / "cores"):
        folder.mkdir(parents=True)
    (source / "cores" / "run").write_text("new\n", encoding="utf-8")
    (source / "cores" / "link").symlink_to("../rtl")
    os.mkfifo(source / "tools" / "channel")
    (destination / "cores" / "run").symlink_to(outside)
    (destination / "cores" / "link").symlink_to("elsewhere")

    copy_snapshot(source, destination)

    assert outside.read_text(encoding="utf-8") == "keep\n"
    assert (destination / "cores" / "run").read_text(encoding="utf-8") == "new\n"
    assert not (destination / "cores" / "run").is_symlink()
    assert (destination / "cores" / "link").readlink() == Path("../rtl")
    assert stat.S_ISFIFO((destination / "tools" / "channel").lstat().st_mode)
    (destination / "cores" / "run").unlink()
    (destination / "cores" / "run").mkdir()
    with pytest.raises(SnapshotError, match="copying the Snapshot failed"):
        copy_snapshot(source, destination)
