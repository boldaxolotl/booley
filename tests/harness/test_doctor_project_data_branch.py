"""Doctor checks of the Booley Directory in a Project and its linked worktrees."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from booley.harness import doctor, doctor_shared
from booley.runtime import worktrees
from booley.runtime.project_gitignore import PROJECT_GITIGNORE_PATTERNS
from booley.runtime.worktrees import untracked_common_paths
from tests.conftest import symlink_or_skip
from tests.harness.doctor_host_support import serve_healthy_doctor_host
from tests.harness.doctor_run_support import findings, hide_booley_dir, run_doctor, write_project
from tests.harness.git_support import git_stdout as _git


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
    root, booley_dir = _repositories(tmp_path, "main", "master")
    _commit(booley_dir, "baseline.txt")
    _git(booley_dir, "branch", "booley-worktree/gone")
    refs = _git(booley_dir, "for-each-ref")

    result = _doctor(monkeypatch, root)

    [warning] = _warnings(result, "stealth.booley-dir-repository")
    assert warning.subject == ".booley/.git"
    removed = (
        "destination-branch-missing",
        "destination-branch-unreadable",
        "worktree-unpaired",
        "worktree-branch-kept",
        "worktree-prunable",
    )
    assert not [f for check in removed for f in findings(result, f"project-data.{check}")]
    assert _git(booley_dir, "for-each-ref") == refs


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


@pytest.mark.parametrize("linked", [False, True], ids=["real", "symlinked-worktree-booley"])
def test_common_state_in_worktree_warns_on_planted_path(tmp_path, monkeypatch, linked):
    worktree = _linked_worktree(tmp_path, versioned=False, paired=False)
    root = tmp_path / "project"
    if linked:
        external = tmp_path / "external-wt-booley"
        (worktree / ".booley").rename(external)
        symlink_or_skip(worktree / ".booley", external, target_is_directory=True)
    planted = worktree / ".booley" / "runtime" / "job-handles" / "a"
    _plant(planted)
    _plant(worktree / ".booley" / "measurements" / ("a" * 40) / "r.json")
    leftovers = [
        worktree / ".booley" / ".baseline-wt-1-ab" / "rtl.sv",
        worktree / ".booley" / "goals" / "G1" / "record.json",
        worktree / ".booley" / "tickets" / "history" / "t.md",
    ]
    for leftover in leftovers:
        _plant(leftover)
    # A main checkout full of Common state is where that state belongs.
    _plant(root / ".booley" / "runtime" / "job-handles" / "main")
    _plant(root / ".booley" / "findings.jsonl")

    result = _doctor(monkeypatch, root)

    [warning] = _warnings(result, "project-data.common-state-in-worktree")
    assert warning.subject == str(worktree / ".booley")
    assert "runtime/job-handles" in warning.message
    assert "measurements" in warning.message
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
        _plant(worktree / ".booley" / "cores" / "ip.core")  # Versioned state is fine.
        _plant(worktree / ".booley" / "flow-reports" / "r.json")  # So is source-tied state.
    else:
        shutil.rmtree(worktree / ".booley")

    result = _doctor(monkeypatch, tmp_path / "project")

    assert _messages(result, "pass", "Common Booley State") == [
        f"no Common Booley State in {int(real_directory)} worktree Booley Directories"
    ]


def test_common_state_in_worktree_ignores_tracked_paths_in_paired_checkout(tmp_path, monkeypatch):
    worktree = _linked_worktree(tmp_path, versioned=True, paired=True)
    paired = worktree / ".booley"
    # Committed in the Versioned Booley Directory, so present in every Paired Checkout.
    _plant(paired / "plans" / "p.md")
    _plant(paired / "docker" / "Dockerfile")
    _identify(paired)
    _git(paired, "add", "-f", "plans", "docker")
    _git(paired, "commit", "-m", "common files")

    clean = _doctor(monkeypatch, tmp_path / "project")
    assert _messages(clean, "pass", "Common Booley State")
    assert _warnings(clean, "project-data.common-state-in-worktree") == []

    _plant(paired / "runtime" / "job-handles" / "a")
    [warning] = _warnings(
        _doctor(monkeypatch, tmp_path / "project"), "project-data.common-state-in-worktree"
    )
    assert "job-handles" in warning.message
    assert "plans" not in warning.message and "docker" not in warning.message


@pytest.mark.parametrize(
    "stray",
    ["runtime/stray.json", None, "coverage-waivers/w.toml"],
    ids=["unclassified", "classified-only", "waiver-directory"],
)
def test_unclassified_path_in_worktree_booley_directory_warns(tmp_path, monkeypatch, stray):
    worktree = _linked_worktree(tmp_path, versioned=False, paired=False)
    booley_dir = worktree / ".booley"
    _plant(booley_dir / "cores" / "ip.core")
    with (booley_dir / "booley.toml").open("a", encoding="utf-8") as config:
        # The Snapshot copies this directory, so it is classified.
        config.write('[coverage.waivers]\nanchor = "project_data_repository"\n')
        config.write('directory = "coverage-waivers"\n')
    # Booley writes these in a checkout's Booley Directory in normal use.
    for written in (".runtime/dashboard.log", "reviews.toml"):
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


@pytest.mark.skipif(sys.platform != "linux", reason="needs file names only Linux takes")
@pytest.mark.parametrize(
    ("name", "subject"), [(b"stray\xff", "stray\\udcff"), (b" ", "' '")], ids=["not-utf8", "blank"]
)
def test_unprintable_unclassified_name_is_escaped(tmp_path, monkeypatch, name, subject):
    root, booley_dir = _repositories(tmp_path, "main")
    _plant(booley_dir / os.fsdecode(name))

    [warning] = _warnings(_doctor(monkeypatch, root), "project-data.unclassified-path")

    assert warning.subject == subject
    assert subject.strip("'") in warning.message.encode("utf-8").decode("utf-8")


def test_unlistable_booley_directory_skips_the_classification_check(tmp_path, monkeypatch):
    root, booley_dir = _repositories(tmp_path, "main")
    # runtime/ is an unclassified container, so the walk has to list it.
    (booley_dir / "runtime").mkdir(exist_ok=True)
    scandir = os.scandir

    def denied(path="."):
        if Path(path) == booley_dir / "runtime":
            raise PermissionError("access denied")
        return scandir(path)

    monkeypatch.setattr(os, "scandir", denied)

    result = _doctor(monkeypatch, root)

    [skipped] = _messages(result, "skip", "Booley Directory classification check")
    assert "access denied" in skipped
    assert findings(result, "project-data.unclassified-path") == []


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


def test_tracked_paths_lookup_raises_with_git_stderr_on_failure(tmp_path: Path):
    (tmp_path / ".booley" / "runtime" / "jobs").mkdir(parents=True)
    with pytest.raises(subprocess.CalledProcessError) as raised:
        untracked_common_paths(tmp_path, tmp_path / ".booley")

    assert raised.value.stderr
