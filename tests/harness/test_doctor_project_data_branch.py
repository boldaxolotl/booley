"""Doctor checks of the Booley Directory in a Project and its linked worktrees."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from booley.harness import doctor, doctor_shared
from booley.runtime import worktrees
from tests.harness.doctor_host_support import serve_healthy_doctor_host
from tests.harness.doctor_run_support import findings, hide_booley_dir, run_doctor, write_project
from tests.harness.git_support import git_stdout as _git
from tests.project_repository_support import inspect_repository


def _repositories(
    tmp_path: Path, outer_branch: str, project_branch: str | None = None
) -> tuple[Path, Path]:
    """A Project on *outer_branch* whose Booley Directory is a repository on *project_branch*."""
    root = tmp_path / "project"
    root.mkdir()
    _git(root, "init", "-b", outer_branch)
    booley_dir = write_project(root)
    hide_booley_dir(root)
    if project_branch:
        _git(booley_dir, "init", "-b", project_branch)
    return root, booley_dir


def _identify(repository: Path):
    _git(repository, "config", "user.name", "Test")
    _git(repository, "config", "user.email", "test@example.invalid")


def _commit(repository: Path, name: str):
    _identify(repository)
    (repository / name).write_text(f"{name}\n", encoding="utf-8")
    _git(repository, "add", "-A")
    _git(repository, "commit", "-m", f"add {name}")


def _doctor(monkeypatch, checkout: Path) -> doctor.DoctorRunResult:
    """Run the whole Doctor on *checkout*, with real Git and a healthy host."""
    serve_healthy_doctor_host(monkeypatch, checkout)
    return run_doctor(checkout)


def _messages(result: doctor.DoctorRunResult, severity: str, needle: str = "") -> list[str]:
    return [f.message for f in result.findings if f.severity == severity and needle in f.message]


def _warnings(result: doctor.DoctorRunResult, check_id: str) -> list:
    return [f for f in findings(result, check_id) if f.severity == "warn"]


def test_a_booley_directory_repository_gets_only_the_leftover_warning(tmp_path, monkeypatch):
    """A leftover ``.booley/.git`` emits no stealth or project-data warnings and keeps its refs."""
    root, booley_dir = _repositories(tmp_path, "main", "master")
    _commit(booley_dir, "baseline.txt")
    _git(booley_dir, "branch", "booley-worktree/gone")
    refs = _git(booley_dir, "for-each-ref")
    # The Project repository is current, so a prune guard or link policy finding
    # could only come from the leftover.
    _git(root, "config", "gc.worktreePruneExpire", "never")
    _git(root, "config", "worktree.useRelativePaths", "true")

    result = _doctor(monkeypatch, root)

    assert _warnings(result, "stealth.booley-dir-repository") == []
    assert not [f for f in result.findings if f.check_id and f.check_id.startswith("stealth.")]
    naming_the_leftover = [
        (f.check_id, f.subject, f.message)
        for f in result.findings
        if f.severity != "pass"
        and (str(booley_dir) in f.message or f.subject in {str(booley_dir), "project-data"})
    ]
    assert naming_the_leftover == []
    removed = (
        "destination-branch-missing",
        "destination-branch-unreadable",
        "worktree-unpaired",
        "worktree-branch-kept",
        "worktree-prunable",
    )
    assert not [f for check in removed for f in findings(result, f"project-data.{check}")]
    assert _git(booley_dir, "for-each-ref") == refs


def _linked_worktree(tmp_path: Path, *, versioned: bool, paired: bool) -> Path:
    """A primary checkout with a linked worktree whose ``.booley`` is a copy or a pair."""
    root, booley_dir = _repositories(tmp_path, "main", "main")
    _identify(root)
    _git(root, "commit", "--allow-empty", "-m", "base")
    if versioned:
        _commit(booley_dir, "baseline.txt")
    else:
        shutil.rmtree(booley_dir / ".git")
    worktree = tmp_path / "linked"
    _git(root, "worktree", "add", "--detach", str(worktree), "HEAD")
    if paired:
        _git(booley_dir, "worktree", "add", "--detach", str(worktree / ".booley"), "HEAD")
    else:
        shutil.copytree(
            booley_dir, worktree / ".booley", ignore=shutil.ignore_patterns(".git", "tickets")
        )
    return worktree


def _plant(path: Path, text: str = "planted\n"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


@pytest.mark.parametrize(
    ("name", "subject"), [(b"stray\xff", "stray\\udcff"), (b" ", "' '")], ids=["not-utf8", "blank"]
)
def test_unprintable_unclassified_name_is_escaped(tmp_path, monkeypatch, name, subject):
    root, booley_dir = _repositories(tmp_path, "main")
    _plant(booley_dir / os.fsdecode(name))

    [warning] = _warnings(inspect_repository(root), "project-data.unclassified-path")

    assert warning.subject == subject
    assert subject.strip("'") in warning.message.encode("utf-8").decode("utf-8")


def _git_failure(stderr):
    return subprocess.CalledProcessError(128, ["git"], stderr=stderr)


@pytest.mark.parametrize(
    ("outcome", "skip_text"),
    [
        (_git_failure("fatal: bad index\n"), "bad index"),
        (_git_failure(""), "git exited 128"),
        (OSError("permission denied"), "permission denied"),
        (ValueError("bad utf-8"), "bad utf-8"),
        (FileNotFoundError(), None),  # a linked worktree removed while scanning
        ([f"common{index}" for index in range(7)], None),
    ],
    ids=["git-stderr", "git-exit-code", "os-error", "value-error", "removed", "many-paths"],
)
def test_common_state_scan_outcomes(tmp_path, monkeypatch, outcome, skip_text):
    worktree = _linked_worktree(tmp_path, versioned=False, paired=False)

    def scan(_worktree, _booley_dir):
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    # No real collaborator: Git cannot be made to print non-UTF-8 paths, to fail after listing
    # a worktree, or to drop a worktree while Doctor scans it.
    monkeypatch.setattr(doctor, "untracked_common_paths", scan)

    result = _doctor(monkeypatch, tmp_path / "project")

    skipped = _messages(result, "skip", f"Common Booley State in {worktree / '.booley'}")
    warned = _warnings(result, "project-data.common-state-in-worktree")
    if skip_text:
        assert [skip_text in message for message in skipped] == [True]
    elif isinstance(outcome, list):
        assert "common4, and 2 more" in warned[0].message
        assert "common5" not in warned[0].message
    else:
        assert not skipped
    assert bool(_messages(result, "pass", "Common Booley State")) == (not warned)


def test_common_state_check_skips_when_the_project_is_the_booley_source(tmp_path, monkeypatch):
    (tmp_path / "pyproject.toml").write_text(
        "[tool.booley]\nsource_checkout = true\n", encoding="utf-8"
    )
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    # private: a whole run resolves the main Booley Directory unguarded in
    # `_run_project_phase` before this check, so this fault never reaches it there.
    reporter = doctor_shared.Reporter.create()

    doctor._check_common_state_in_worktrees(tmp_path, reporter)

    [skipped] = reporter.findings or ()
    assert skipped.severity == "skip"
    assert "Booley's own Source Checkout" in skipped.message


@pytest.mark.parametrize(
    ("stderr", "expected"),
    [("fatal: not a git repository\n", "not a git repository"), ("", "git exited 128")],
    ids=["git-stderr", "git-exit-code"],
)
def test_common_state_check_skips_when_listing_worktrees_fails(
    tmp_path, monkeypatch, stderr: str, expected: str
):
    _linked_worktree(tmp_path, versioned=False, paired=False)

    def fail(_root: Path) -> Path:
        raise _git_failure(stderr)

    monkeypatch.setattr(worktrees, "primary_checkout", fail)

    result = _doctor(monkeypatch, tmp_path / "project")

    [skipped] = _messages(result, "skip", "Common Booley State in worktrees")
    assert expected in skipped
    assert _messages(result, "pass", "Common Booley State") == []
