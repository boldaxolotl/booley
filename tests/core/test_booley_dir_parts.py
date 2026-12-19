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
        # The deepest matching pattern wins.
        ("runtime/doctor/x", "common"),
        ("runtime/doctor/core-resolve/x", "source-tied"),
        # A Windows spelling classifies like POSIX.
        (PureWindowsPath("runtime", "doctor", "core-resolve", "x"), "source-tied"),
        (PureWindowsPath("runtime", "doctor", "x"), "common"),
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
        # Build Booley State lives below build/, which ignores itself (ADR 0111).
        ("build/edalize/sim/x", "source-tied"),
        ("build/flow-reports/sim/1/report.json", "source-tied"),
        ("build/.gitignore", "source-tied"),
        (".build.ab12.tmp", "source-tied"),  # create_build_folder's staging folder
        # Common Booley State lives below common/, which ignores itself (ADR 0111).
        ("common/runtime/jobs/x", "common"),
        ("common/.gitignore", "common"),
        (".common.ab12.tmp", "common"),  # create_common_folder's staging folder
        # Old Common paths an earlier layout left stay classified through the map.
        ("measurements/x", "common"),
        # Old Build paths an earlier layout left stay classified through the map.
        ("tmp/doctor/x", "source-tied"),
        ("tmp/setup/r/notes.md", "source-tied"),
        (".runtime/flow-reports/x", "source-tied"),
        # Legacy Session Job roots that session_paths.project_job_roots still reads.
        pytest.param(
            "runtime/sessions/s1/.runtime/jobs/j.json",
            "common",
            id="runtime/sessions/s1/.runtime/jobs/j.json",
        ),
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


def test_every_row_has_one_named_helper() -> None:
    """Folder classification agrees with every named/moved row; old tables are gone (ADR 0111)."""
    from booley.core import booley_dir_parts as parts
    from booley.core.booley_dir import BooleyPaths

    assert not hasattr(parts, "BOOLEY_DIR_PATHS")
    assert not hasattr(parts, "LIVE_BOOLEY_DIR_PATHS")
    checkout, common = Path("checkout"), Path("common")
    paths = BooleyPaths(project_root=None, checkout_dir=checkout, common_dir=common)
    for entry in parts.NAMED_BOOLEY_DIR_PATHS:
        sample = entry.pattern.rstrip("/")
        assert parts.booley_dir_class(sample) is entry.booley_class, entry.pattern
        if entry.pattern.endswith("/"):
            assert parts.booley_dir_class(f"{sample}/nested/leaf") is entry.booley_class
        elif "/" not in sample:
            with pytest.raises(parts.UnclassifiedBooleyPathError):
                parts.booley_dir_class(f"{sample}/child")
        base = common if entry.part is parts.BooleyDirPart.COMMON else checkout
        assert paths.path(entry).is_relative_to(base)
    prefixes = (parts.BUILD.pattern, parts.COMMON_FOLDER.pattern, parts.CONFIG_FOLDER.pattern)
    for old, entry in parts.MOVED_BOOLEY_DIR_PATHS.items():
        assert entry in parts.NAMED_BOOLEY_DIR_PATHS and entry.pattern.startswith(prefixes), old
        sample = old.rstrip("/")
        assert parts.booley_dir_class(sample) is entry.booley_class, old
        if old.endswith("/"):
            assert parts.booley_dir_class(f"{sample}/nested/leaf") is entry.booley_class, old
    for rel, expected in (
        ("config/new-file.toml", parts.BooleyDirClass.VERSIONED),
        ("common/new-dir/state.json", parts.BooleyDirClass.COMMON),
        ("t3-worktrees/w1/a", parts.BooleyDirClass.COMMON),
        ("build/new-tool/out.bin", parts.BooleyDirClass.SOURCE_TIED),
        (".managed/bundle/x", parts.BooleyDirClass.VERSIONED),
        (".git/HEAD", parts.BooleyDirClass.SOURCE_TIED),
    ):
        assert parts.booley_dir_class(rel) is expected, rel
    stamp = Path("common", "runtime", "doctor_stamp.json")
    assert parts.DOCTOR_STAMP.under(checkout) == checkout / stamp
    assert paths.path(parts.DOCTOR_STAMP) == common / stamp
    assert paths.path(parts.SETUP_TMP) == checkout / "build" / "setup"


def test_an_entry_resolves_under_any_booley_directory() -> None:
    """`under` places a row below the given directory and keeps its path type."""
    from pathlib import PurePosixPath

    from booley.core import booley_dir_parts as parts

    main = Path("main")
    assert parts.JOB_SLOTS.under(main) == main / "common" / "runtime" / "jobs"
    assert parts.BOOLEY_TOML.under(main) == main / "config" / "booley.toml"
    # A pure path keeps its flavor, so a container mount path stays POSIX.
    mount = PurePosixPath("/work/.booley")
    resolved = parts.COMPILER_CACHE.under(mount)
    assert type(resolved) is PurePosixPath
    assert resolved == mount / "common" / ".runtime" / "compiler-cache"


def test_retired_leftovers_are_removed_from_booley_dir_parts() -> None:
    from booley.core import booley_dir_parts
    from booley.core.booley_dir_parts import (
        LINKED_WORKTREE_DIRECTORIES,
        UnclassifiedBooleyPathError,
        booley_dir_class,
        in_linked_worktree,
    )

    for name in (
        "BOOLEY_DIR_PATHS",
        "LIVE_BOOLEY_DIR_PATHS",
        "RETIRED_LEFTOVER_PATHS",
        "RETIRED_BASELINE_WORKTREE_DIR",
        "RETIRED_GOALS_DIR",
        "RETIRED_GOALSETS_DIR",
        "RETIRED_TICKETS_DIR",
        "RETIRED_TICKET_HISTORY_DIR",
        "RETIRED_MUTATION_SCRATCH_DIR",
    ):
        assert not hasattr(booley_dir_parts, name), f"{name} still exists"

    assert ".baseline-wt-*/" not in LINKED_WORKTREE_DIRECTORIES
    assert not in_linked_worktree(".baseline-wt-1-ab/x")
    assert in_linked_worktree("common/worktrees/s1/x")
    assert in_linked_worktree("t3-worktrees/s1/x")

    for path in (
        ".baseline-wt-1-ab/x",
        "goals/G1/record.json",
        "goals/history/G1.md",
        "goalsets/g.md",
        "criteria.toml",
        "tickets/board/t.md",
        "tickets/history/t.md",
        ".runtime/mutation_tester/x",
        ".runtime/staged-runtime-inputs/0a1b.json",
        "tmp/fusesoc-isolated-cores/a",
        "tmp/core-projection-publication/a",
        "findings.jsonl",
        "findings.jsonl.tmp",
        ".runtime/findings.lock",
        "BOOLEY-FEEDBACK.md",
        "FEEDBACK-REPORT.md",
    ):
        with pytest.raises(UnclassifiedBooleyPathError):
            booley_dir_class(path)


def _seed_legacy_project(root: Path) -> Path:
    from tests.booley_checkouts_support import commit_all, init_repo

    init_repo(root)
    (root / "live.core").write_bytes(b"CAPI=2:\nname: ::live:0\n")
    booley_dir = root / ".booley"
    tracked = {
        "config/booley.toml": b'[project]\nname = "legacy"\n',
        "config/cores/retired.core": b"CAPI=2:\nname: ::retired:0\n",
        "goals/history/G1.md": b"# old goal\n",
        "tickets/history/T1.md": b"# old ticket\n",
        "project/legacy.txt": b"old\n",
    }
    untracked = {
        "common/runtime/jobs/j1/state.json": b"{}\n",
        ".baseline-wt-old/.git": b"gitdir: ../../.git/worktrees/old\n",
        ".baseline-wt-old/rtl.core": b"CAPI=2:\nname: ::old:0\n",
    }
    for batch, do_commit in ((tracked, True), (untracked, False)):
        for relative, content in batch.items():
            target = booley_dir / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
        if do_commit:
            commit_all(root)
    return booley_dir


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
def test_project_with_tracked_retired_histories_and_old_nested_checkout_stays_clean(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Tracked retired histories and an old nested checkout do not crash or misclassify live state."""
    from tests.booley_checkouts_support import isolate_git

    from booley.core.booley_dir import BooleyPaths
    from booley.core.booley_dir_parts import BooleyDirClass, iter_booley_dir
    from booley.fusesoc.core_discovery import discover_cores
    from booley.runtime.worktrees import copy_snapshot, unclassified_paths, untracked_common_paths

    isolate_git(tmp_path, monkeypatch)
    root = tmp_path / "project"
    booley_dir = _seed_legacy_project(root)

    assert BooleyPaths.from_ambient(root).checkout_dir == booley_dir.resolve()
    walked = dict(iter_booley_dir(booley_dir))
    assert walked["config"] is BooleyDirClass.VERSIONED
    assert walked["common"] is BooleyDirClass.COMMON
    assert all(
        walked[name] is None for name in ("goals", "tickets", "project", ".baseline-wt-old")
    )

    unclassified = set(unclassified_paths(booley_dir))
    assert unclassified.isdisjoint({"goals", "tickets", "project"})

    dest = tmp_path / "snapshot"
    skipped = set(copy_snapshot(booley_dir, dest))
    assert (dest / "config" / "booley.toml").is_file() and (
        dest / "config" / "cores" / "retired.core"
    ).is_file()
    assert not (dest / "goals").exists() and not (dest / "tickets").exists()
    assert not (dest / ".baseline-wt-old").exists()
    assert skipped.isdisjoint({"goals", "tickets", "project"})

    assert untracked_common_paths(root, booley_dir) == ["common"]
    assert discover_cores(root) == [(root / "live.core").resolve()]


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
    (source / "cores").mkdir(parents=True)
    (source / "cores" / "a.core").write_text("x\n", encoding="utf-8")
    no_tools = tmp_path / "no-tools"
    no_tools.mkdir()
    monkeypatch.setenv("PATH", str(no_tools))

    assert copy_snapshot(source, tmp_path / "copy") == ["eval_tmp"]
    assert (tmp_path / "copy" / "cores" / "a.core").is_file()
    assert not (tmp_path / "copy" / "eval_tmp").exists()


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


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
def test_copy_snapshot_names_unclassified_paths_and_skips_tool_state(tmp_path: Path) -> None:
    from booley.runtime.worktrees import copy_snapshot

    source = tmp_path / "data"
    for relative in (
        "eval_tmp/x",
        # Old Build leftovers (ADR 0111) and the new build/ are never copied nor reported.
        "flow-reports/sim/1/report.json",
        ".runtime/edalize/x",
        "tmp/doctor/x",
        "runtime/doctor/core-resolve/x",
        "build/flow-reports/x",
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
    assert not [path for path in copied if not path.startswith("cores")]
    assert [path for path in copied if path.startswith("cores/ip/")] == [
        "cores/ip/rtl.v",
        "cores/ip/x.core",
    ]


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


@pytest.mark.parametrize(
    ("old", "current"),
    [
        ("measurements/tree/r1.json", "common/measurements/tree/r1.json"),
        ("runtime/jobs/slots/admission.db", "common/runtime/jobs/slots/admission.db"),
        (".runtime/transcripts/sim/3", "common/.runtime/transcripts/sim/3"),
        ("worktrees", "common/worktrees"),
        ("flow-reports/sim/1", "build/flow-reports/sim/1"),
        ("booley.toml", "config/booley.toml"),
        ("hooks/post-setup.sh", "config/hooks/post-setup.sh"),
        ("cores/ip.core", "config/cores/ip.core"),
        ("config/booley.toml", "config/booley.toml"),
        ("common/measurements/r.json", "common/measurements/r.json"),
        ("", ""),
    ],
)
def test_current_relative_path_names_where_the_current_layout_keeps_a_path(old, current):
    from pathlib import PurePosixPath

    from booley.core.booley_dir_parts import current_relative_path

    assert current_relative_path(PurePosixPath(old)) == PurePosixPath(current)


def test_walk_treats_simulated_windows_junction_as_leaf(tmp_path, monkeypatch) -> None:
    from tests.reparse_point_support import mark_reparse_points

    from booley.core.booley_dir_parts import iter_booley_dir

    nested = tmp_path / "runtime" / "doctor" / "core-resolve" / "x"
    nested.parent.mkdir(parents=True)
    nested.write_text("x\n", encoding="utf-8")
    mark_reparse_points(monkeypatch, [tmp_path / "runtime"])

    assert dict(iter_booley_dir(tmp_path)) == {"runtime": None}
