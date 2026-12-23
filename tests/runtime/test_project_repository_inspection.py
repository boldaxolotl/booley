"""The Project repository owner returns complete reports; its rules need no Doctor.

Unclassified paths are covered in ``tests/harness/test_doctor_project_data_branch*.py`` and
ignored inputs in ``test_project_trackability.py``, whose fixtures they need.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
from tests.booley_checkouts_support import commit_all, init_repo, isolate_git
from tests.docker_cli_guard import route_bounded_captures_through_subprocess_run
from tests.git_command_fake import GitCommandFake
from tests.harness.git_support import git_stdout
from tests.project_repository_support import inspect_repository
from tests.sandbox_venue_fake import place

from booley.audit.diagnostic_results import Severity
from booley.runtime import handles
from booley.runtime.runtime_context import RuntimeLocation


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A committed Project whose Booley Directory is versioned with it."""
    isolate_git(tmp_path, monkeypatch)
    project = tmp_path / "project"
    init_repo(project)
    (project / ".booley" / "config").mkdir(parents=True)
    (project / ".booley" / "config" / "booley.toml").write_bytes(b'[project]\nname = "unit"\n')
    (project / "dut.sv").write_bytes(b"module dut; endmodule\n")
    commit_all(project)
    return project


def _rows(root: Path, *needles: str) -> list[tuple[Severity, str, str]]:
    """The report's rows whose message contains one of *needles*."""
    return [
        (f.severity, f.message, f.fix)
        for f in inspect_repository(root).findings
        if any(needle in f.message for needle in needles)
    ]


_RESTART = "restart the Sandbox so its MCP server prunes expired handles at start: "


@pytest.mark.parametrize(
    ("excess", "location", "restart"),
    [
        (0, "ISSUED_SANDBOX", None),
        (
            1,
            "ISSUED_SANDBOX",
            "stop the Sandbox container with `docker stop`, then run `booley session up` "
            "on the host",
        ),
        (1, "HAND_WRITTEN_SANDBOX", "stop this Sandbox, then start it again"),
    ],
    ids=["at-threshold", "above-issued", "above-hand-written"],
)
def test_handle_map_warns_only_above_three_quarters_of_its_cap(
    root, monkeypatch, excess, location, restart
):
    place(monkeypatch, RuntimeLocation[location])
    path = handles.HandleStore(root / ".booley").path
    path.parent.mkdir(parents=True)
    with path.open("wb") as stream:
        stream.truncate(12 * 2**20 + excess)

    found = [f for f in inspect_repository(root).findings if f.check_id == "handles.map-size"]

    assert [(f.severity, f.subject, f.message, f.fix) for f in found] == (
        []
        if restart is None
        else [
            (
                Severity.WARN,
                "job",
                f"job handle map {path} is 12.0 MiB of its 16 MiB cap",
                _RESTART + restart,
            )
        ]
    )


@pytest.mark.parametrize(
    ("content", "noted"),
    [
        (None, False),
        (b"flow-reports/\n/measurements/\n# custom\nmy_scratch/\n", True),
        (b"tmp/\n", True),
        (b"# project only\nmy_scratch/\nconfig/local.toml\n!flow-reports/\n", False),
    ],
    ids=["absent", "retired", "container", "project-only"],
)
def test_retired_gitignore_lines_are_noted(root, content, noted):
    gitignore = root / ".booley" / ".gitignore"
    if content is not None:
        gitignore.write_bytes(content)

    rows = _rows(root, ".gitignore")

    assert [severity for severity, _message, _fix in rows] == [Severity.NOTE] * noted
    assert all("still lists Booley state patterns" in row[1] for row in rows)
    assert content is None or gitignore.read_bytes() == content
    assert all(f"delete Booley's old pattern list from {gitignore}" in row[2] for row in rows)


def test_git_state_reports_an_unfinished_merge_and_a_dirty_tree(root):
    (root / ".git" / "MERGE_HEAD").write_bytes(b"0" * 40 + b"\n")
    (root / "dut.sv").write_bytes(b"module dut; wire w; endmodule\n")
    (root / "untracked.txt").write_bytes(b"new\n")

    assert _rows(root, "git ") == [
        (Severity.PASS, "git repository detected", ""),
        (Severity.NOTE, "git working tree has 2 modified file(s)", ""),
        (Severity.FAIL, "git operation in progress: merge", "resolve git state"),
    ]


def test_unfinished_merge_is_found_below_a_path_that_is_not_utf8(root):
    # Only a linked worktree's Git directory is printed as an absolute path.
    main = root.with_name(os.fsdecode(b"caf\xe9"))
    root.rename(main)
    git_stdout(main, "worktree", "add", "-q", "--detach", str(root))
    [git_dir] = (main / ".git" / "worktrees").iterdir()
    (git_dir / "MERGE_HEAD").write_bytes(b"0" * 40 + b"\n")

    assert _rows(root, "git operation", "merge/rebase") == [
        (Severity.FAIL, "git operation in progress: merge", "resolve git state")
    ]


@pytest.mark.parametrize(
    ("error", "row"),
    [
        (None, ("not inside a git work tree", "run doctor from the RTL repository")),
        (
            FileNotFoundError("no git"),
            ("git probe failed: no git", "install git and check repository state"),
        ),
        (
            subprocess.TimeoutExpired(["git"], 10),
            (
                "git probe failed: Command '['git']' timed out after 10 seconds",
                "install git and check repository state",
            ),
        ),
    ],
    ids=["outside-git", "git-missing", "git-timeout"],
)
def test_unusable_repository_fails_once(root, monkeypatch, error, row):
    route_bounded_captures_through_subprocess_run(monkeypatch)
    fake = GitCommandFake.install(monkeypatch)
    for word in ("--is-inside-work-tree", "*.booley.md"):
        if error is None:
            fake.answer(word)
        else:
            fake.crash(word, error=error)

    # The first row is the classification PASS; a silent footprint check adds none.
    found = inspect_repository(root).findings[1:]
    assert [(f.severity, f.message, f.fix) for f in found] == [(Severity.FAIL, *row)]


def test_scaffolding_committed_at_depth_warns(root):
    # The pathspec's leading `*` crosses `/`.
    (root / "firmware").mkdir()
    (root / "firmware" / "README.booley.md").write_bytes(b"notes\n")
    commit_all(root)

    [found] = [
        f for f in inspect_repository(root).findings if f.check_id == "project.scaffolding-tracked"
    ]

    assert found.severity is Severity.WARN
    assert "1 Booley scaffolding file(s)" in found.message
    assert "firmware/README.booley.md" in found.message


def test_doctor_defines_no_project_repository_rule():
    """Doctor renders the owner's report; none of the moved rules is left in it."""
    from booley.harness import doctor

    moved = (
        "_printable",
        "_check_unclassified_paths",
        "_handle_map_restart",
        "_check_handle_map_size",
        "_is_retired_booley_gitignore_line",
        "_note_legacy_project_gitignore",
        "_check_project_trackability",
        "_check_git_state",
        "_note_if_dirty",
        "_check_git_conflicts",
        "_BOOLEY_FOOTPRINT_PATHSPECS",
        "_check_repo_footprint",
    )
    assert [name for name in moved if hasattr(doctor, name)] == []
