"""The worktree owner returns complete reports; its rules need no Doctor.

Common Booley State in worktrees is covered in
``tests/harness/test_doctor_project_data_branch*.py``, whose fixtures it needs.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from tests.booley_checkouts_support import init_repo, isolate_git
from tests.docker_cli_guard import route_bounded_captures_through_subprocess_run
from tests.git_command_fake import GitCommandFake
from tests.harness.git_support import git_stdout
from tests.sandbox_venue_fake import place
from tests.worktree_inspection_support import inspect_worktrees

from booley.audit.diagnostic_results import Severity
from booley.core.host_shell import quote_arg
from booley.runtime.runtime_context import RuntimeLocation

_KEY = "gc.worktreePruneExpire"


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A Project whose path the host shell must quote; not yet a Git repository."""
    isolate_git(tmp_path, monkeypatch)
    project = tmp_path / "it's a project"
    (project / ".booley").mkdir(parents=True)
    return project


def _prune_rows(root: Path, booley_dir: Path | None = None) -> list[tuple[Severity, str, str]]:
    return [
        (f.severity, f.message, f.fix)
        for f in inspect_worktrees(root, booley_dir).findings
        if _KEY in f.message or "prune guard" in f.message
    ]


@pytest.mark.parametrize(
    ("value", "detail"),
    [("never", None), (None, "unset"), ("3.months.ago", "set to '3.months.ago'")],
    ids=["never", "unset", "wrong-value"],
)
@pytest.mark.parametrize("external", [False, True], ids=["project", "external-booley-dir"])
def test_prune_guard_grades_every_worktree_repository(root, tmp_path, value, detail, external):
    """Worktrees hold container paths; a host `git gc` prunes them unless the guard is `never`."""
    init_repo(root)
    graded, booley_dir = root, None
    if external:
        git_stdout(root, "config", _KEY, "never")
        graded = booley_dir = tmp_path / "state dir"
        init_repo(graded)
    if value is not None:
        git_stdout(graded, "config", _KEY, value)

    [(severity, message, fix)] = _prune_rows(root, booley_dir)

    if detail is None:
        count = 2 if external else 1
        assert (severity, fix) == (Severity.PASS, "")
        assert message == f"{_KEY}=never in {count} worktree repository/repositories"
    else:
        assert severity is Severity.FAIL
        assert message.startswith(f"{_KEY} is {detail} ") and message.endswith(f" in {graded}")
        assert fix == f"git -C {quote_arg(str(graded))} config {_KEY} never"


@pytest.mark.parametrize(
    ("missing", "reason"),
    [
        (None, "Project Root is not a git repo"),
        ("--git-dir", "git unavailable"),
        (_KEY, "git unavailable"),
    ],
    ids=["outside-git", "no-git", "no-git-config"],
)
def test_prune_guard_is_skipped_without_a_usable_repository(root, monkeypatch, missing, reason):
    if missing is not None:
        init_repo(root)
        route_bounded_captures_through_subprocess_run(monkeypatch)
        fake = GitCommandFake.install(monkeypatch)
        fake.crash("-C", missing, error=FileNotFoundError("no git"))

    assert _prune_rows(root) == [(Severity.SKIP, f"worktree prune guard: {reason}", "")]


@pytest.mark.parametrize(
    ("core", "expected"),
    [
        (None, "missing; a future worktree's .core could shadow"),
        # A core below `common/worktrees` is found by both scans.
        ("common/worktrees/w1", "missing and 2 .core file(s) under .booley/ can shadow"),
        ("config/cores", "missing and 1 .core file(s) under .booley/ can shadow"),
    ],
    ids=["no-worktree", "stale-core", "left-in-cores"],
)
def test_core_shadow_warns_until_the_marker_exists(root, monkeypatch, core, expected):
    """A .core under .booley/ can shadow the root source unless FUSESOC_IGNORE is set."""
    from booley.runtime import worktree_inspection as owner

    place(monkeypatch, RuntimeLocation.ISSUED_SANDBOX)
    booley_dir = root / ".booley"
    if core is not None:
        (booley_dir / core).mkdir(parents=True)
        (booley_dir / core / "design.core").write_bytes(b"CAPI=2:\nname: ::demo:0\n")
    request = owner.CoreShadowRequest(root, booley_dir)

    [warning] = owner.inspect_core_shadow(request).findings
    (booley_dir / "FUSESOC_IGNORE").touch()
    [passed] = owner.inspect_core_shadow(request).findings

    assert (warning.severity, warning.check_id) == (Severity.WARN, "fusesoc.worktree-core-shadow")
    assert expected in warning.message
    assert "FuseSoC runs started by hand" in warning.message
    assert "run `booley init` on the host" in warning.message
    assert passed.severity is Severity.PASS
    assert passed.message.startswith("FUSESOC_IGNORE present")


def test_doctor_defines_no_worktree_rule():
    """Doctor renders the owner's reports; none of the moved rules is left in it."""
    from booley.harness import doctor

    moved = (
        "_COMMON_STATE_CHECK_ID",
        "_COMMON_STATE_PATHS_SHOWN",
        "_check_common_state_in_worktrees",
        "_warn_common_state_in_worktree",
        "_check_worktree_prune_guard",
        "_check_worktree_core_shadow_guard",
    )
    assert [name for name in moved if hasattr(doctor, name)] == []
