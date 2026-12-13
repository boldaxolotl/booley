"""Cases from ``test_doctor_project_data_branch.py`` that exercise real OS behavior on a Windows host."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from booley.runtime.project_gitignore import PROJECT_GITIGNORE_PATTERNS
from booley.runtime.worktrees import untracked_common_paths
from tests.conftest import symlink_or_skip
from tests.harness.doctor_run_support import findings
from tests.harness.git_support import git_stdout as _git
from tests.harness.test_doctor_project_data_branch import (
    _commit,
    _doctor,
    _identify,
    _linked_worktree,
    _messages,
    _plant,
    _repositories,
    _warnings,
)


def _linked_project_data_worktree(tmp_path: Path) -> Path:
    root, booley_dir = _repositories(tmp_path, "main", "main")
    _commit(root, "README.md")
    _commit(booley_dir, "baseline.txt")
    ticket_root = tmp_path / "ticket-worktree"
    _git(root, "worktree", "add", "-b", "ticket", str(ticket_root))
    _git(booley_dir, "worktree", "add", "-b", "ticket-project", str(ticket_root / ".booley"))
    return ticket_root


@pytest.mark.parametrize(
    ("dropped", "message"),
    [
        (("/t3-worktrees/", "/measurements/"), None),
        (
            ("/t3-worktrees/", "flow-reports/"),
            ".booley/.gitignore is missing 1 pattern(s): flow-reports/",
        ),
        (None, ".booley/.gitignore missing; transient Booley state may be tracked"),
    ],
    ids=["common-only", "checkout-local", "absent"],
)
def test_linked_worktree_gitignore_skips_common_state_patterns(
    tmp_path, monkeypatch, dropped, message
):
    worktree = _linked_project_data_worktree(tmp_path)
    gitignore = worktree / ".booley" / ".gitignore"
    if dropped is None:
        gitignore.unlink(missing_ok=True)
    else:
        kept = [p for p in PROJECT_GITIGNORE_PATTERNS if p not in dropped]
        gitignore.write_bytes("".join(f"{p}\n" for p in kept).encode())

    warnings = _warnings(_doctor(monkeypatch, worktree), "project.gitignore")

    main_dir = (tmp_path / "project" / ".booley").resolve()
    fix = (
        f"add any missing pattern to .gitignore in {main_dir}, run `git add .gitignore` "
        "and `git commit` there, then merge or rebase this branch"
    )
    assert [(w.message, w.fix) for w in warnings] == ([(message, fix)] if message else [])


@pytest.mark.parametrize("linked", [False, True], ids=["real", "symlinked-worktree-booley"])
def test_common_state_in_worktree_warns_on_planted_path(tmp_path, monkeypatch, linked):
    worktree = _linked_worktree(tmp_path, versioned=False, paired=False)
    root = tmp_path / "project"
    if linked:
        external = tmp_path / "external-wt-booley"
        (worktree / ".booley").rename(external)
        symlink_or_skip(worktree / ".booley", external, target_is_directory=True)
    planted = worktree / ".booley" / "common" / "runtime" / "job-handles" / "a"
    _plant(planted)
    _plant(worktree / ".booley" / "common" / "measurements" / ("a" * 40) / "r.json")
    leftovers = [
        worktree / ".booley" / ".baseline-wt-1-ab" / "rtl.sv",
        worktree / ".booley" / "goals" / "G1" / "record.json",
        worktree / ".booley" / "tickets" / "history" / "t.md",
    ]
    for leftover in leftovers:
        _plant(leftover)
    # A main checkout full of Common state is where that state belongs.
    _plant(root / ".booley" / "common" / "runtime" / "job-handles" / "main")
    _plant(root / ".booley" / "findings.jsonl")

    result = _doctor(monkeypatch, root)

    [warning] = _warnings(result, "project-data.common-state-in-worktree")
    assert warning.subject == str(worktree / ".booley")
    assert "common" in warning.message
    assert "findings.jsonl" not in warning.message
    # Retired pre-0.5 leftovers are no longer classified as Common Booley State.
    assert ".baseline-wt-1-ab" not in warning.message
    assert "goals/G1" not in warning.message
    assert "tickets/history" not in warning.message
    assert "git worktree remove" in warning.fix
    assert "worktrees/ or t3-worktrees/" in warning.fix
    assert ".baseline-wt-*" not in warning.fix
    assert planted.is_file()  # Doctor reports; it never deletes.
    assert all(leftover.is_file() for leftover in leftovers)
    assert _messages(result, "pass", "Common Booley State") == []


@pytest.mark.parametrize("real_directory", [True, False], ids=["clean-snapshot", "no-directory"])
def test_common_state_in_worktree_passes_without_stale_copies(
    tmp_path, monkeypatch, real_directory
):
    worktree = _linked_worktree(tmp_path, versioned=False, paired=False)
    if real_directory:
        _plant(worktree / ".booley" / "config" / "cores" / "ip.core")  # Versioned state is fine.
        _plant(
            worktree / ".booley" / "build" / "flow-reports" / "r.json"
        )  # So is Build Booley State.
    else:
        shutil.rmtree(worktree / ".booley")

    result = _doctor(monkeypatch, tmp_path / "project")

    assert _messages(result, "pass", "Common Booley State") == [
        f"no Common Booley State in {int(real_directory)} worktree Booley Directories"
    ]


def test_common_state_in_worktree_reports_state_only_a_leftover_tracks(tmp_path, monkeypatch):
    worktree = _linked_worktree(tmp_path, versioned=True, paired=True)
    paired = worktree / ".booley"
    # Committed only in the leftover `.booley/.git`; the Project repository does not track them.
    _plant(paired / "plans" / "p.md")
    _plant(paired / "docker" / "Dockerfile")
    _identify(paired)
    _git(paired, "add", "-f", "plans", "docker")
    _git(paired, "commit", "-m", "common files")

    result = _doctor(monkeypatch, tmp_path / "project")

    warnings = _warnings(result, "project-data.common-state-in-worktree")
    assert len(warnings) == 1, _messages(result, "pass", "Common Booley State")
    assert "plans" in warnings[0].message and "docker" in warnings[0].message


def test_common_state_the_project_repository_tracks_is_not_reported(tmp_path, monkeypatch):
    worktree = _linked_worktree(tmp_path, versioned=False, paired=False)
    _plant(worktree / ".booley" / "common" / "plans" / "p.md")
    _git(worktree, "add", "-f", ".booley/common/plans/p.md")
    _git(worktree, "commit", "-m", "tracked plan")
    _git(worktree / ".booley", "init")  # Leftover metadata made after the Project tracked it.

    result = _doctor(monkeypatch, tmp_path / "project")

    assert _warnings(result, "project-data.common-state-in-worktree") == []


@pytest.mark.parametrize(
    "stray",
    ["runtime/stray.json", None, "config/coverage-waivers/w.toml"],
    ids=["unclassified", "classified-only", "waiver-directory"],
)
def test_unclassified_path_in_worktree_booley_directory_warns(tmp_path, monkeypatch, stray):
    worktree = _linked_worktree(tmp_path, versioned=False, paired=False)
    booley_dir = worktree / ".booley"
    _plant(booley_dir / "config" / "cores" / "ip.core")
    with (booley_dir / "config" / "booley.toml").open("a", encoding="utf-8") as config:
        # The Snapshot copies this directory, so it is classified.
        config.write('[coverage.waivers]\nanchor = "project_data_repository"\n')
        config.write('directory = "coverage-waivers"\n')
    # Booley writes these in a checkout's Booley Directory in normal use.
    for written in ("build/dashboard.log", "config/reviews.toml"):
        _plant(booley_dir / written)
    if stray:
        # runtime/ is gitignored: Git's exclusions do not hide a missing row.
        _plant(booley_dir / stray)

    result = _doctor(monkeypatch, worktree)

    warnings = _warnings(result, "project-data.unclassified-path")
    passed = _messages(result, "pass", "has a Booley Directory classification")
    if stray == "runtime/stray.json":
        [warning] = warnings
        assert warning.subject == stray
        assert str(booley_dir / stray) in warning.message
        assert "Snapshot" in warning.message and "Common Booley State" in warning.message
        assert passed == []
    else:
        assert warnings == []
        assert passed == [f"every path in {booley_dir} has a Booley Directory classification"]


@pytest.mark.parametrize("layout", ["versioned", "paired-checkout", "tracked-in-rtl"])
def test_unclassified_path_that_git_tracks_does_not_warn(tmp_path, monkeypatch, layout):
    # Files a Project versions in its Booley Directory, like the picorv32 demo's README.md.
    authored = ("README.md", "LICENSE", "sim/main.cc", ".github/workflows/ci.yml")
    if layout == "paired-checkout":
        checkout = _linked_worktree(tmp_path, versioned=True, paired=True)
        booley_dir, repository = checkout / ".booley", checkout / ".booley"
    else:
        checkout, booley_dir = _repositories(
            tmp_path, "main", "main" if layout == "versioned" else None
        )
        repository = booley_dir if layout == "versioned" else checkout
    if layout == "tracked-in-rtl":
        # The fixture excludes .booley as Stealth does; a tracked one is not excluded.
        (checkout / ".git" / "info" / "exclude").write_text("/.devcontainer\n", encoding="utf-8")
    for name in authored:
        _plant(booley_dir / name)
    _identify(repository)
    _git(repository, "add", "-f", *(str(booley_dir / name) for name in authored))
    _git(repository, "commit", "-m", "authored files")
    clean = _warnings(_doctor(monkeypatch, checkout), "project-data.unclassified-path")
    # An untracked file beside a tracked one, and an ignored-only path, still warn.
    _plant(booley_dir / "sim" / "scratch.cc")
    _plant(booley_dir / "runtime" / "stray.json")

    warnings = _warnings(_doctor(monkeypatch, checkout), "project-data.unclassified-path")

    assert clean == []
    assert sorted(warning.subject for warning in warnings) == ["runtime/stray.json", "sim"]


def test_unlistable_booley_directory_skips_the_classification_check(tmp_path, monkeypatch):
    root, booley_dir = _repositories(tmp_path, "main")
    # runtime/ is an unclassified container, so the walk has to list it.
    (booley_dir / "runtime").mkdir(exist_ok=True)
    scandir = os.scandir

    def denied(path="."):
        # shutil.rmtree lists by file descriptor while Doctor deletes its reports.
        if not isinstance(path, int) and Path(path) == booley_dir / "runtime":
            raise PermissionError("access denied")
        return scandir(path)

    monkeypatch.setattr(os, "scandir", denied)

    result = _doctor(monkeypatch, root)

    [skipped] = _messages(result, "skip", "Booley Directory classification check")
    assert "access denied" in skipped
    assert findings(result, "project-data.unclassified-path") == []


def test_tracked_paths_lookup_raises_with_git_stderr_on_failure(tmp_path: Path):
    (tmp_path / ".booley" / "common" / "runtime" / "jobs").mkdir(parents=True)
    with pytest.raises(subprocess.CalledProcessError) as raised:
        untracked_common_paths(tmp_path, tmp_path / ".booley")

    assert raised.value.stderr
