"""Project fixture ignore policies reconcile through `booley init`."""

from __future__ import annotations

import pytest
from tests.sandbox_venue_fake import place
from tests.subprocess_budget import run_bounded_child

from booley.runtime.project_gitignore import (
    PROJECT_GITIGNORE,
    PROJECT_GITIGNORE_PATTERNS,
    missing_gitignore_patterns,
)
from booley.runtime.runtime_context import RuntimeLocation


def test_the_policy_reports_nothing_missing_from_itself() -> None:
    assert missing_gitignore_patterns(PROJECT_GITIGNORE) == []


def test_nested_gitignore_patterns_treat_leading_slash_as_equivalent() -> None:
    from booley.runtime.project_gitignore import _gitignore_line_key

    assert _gitignore_line_key("/sub/dir/") == _gitignore_line_key("sub/dir/")
    assert _gitignore_line_key("!/sub/dir/") == _gitignore_line_key("!sub/dir/")
    assert _gitignore_line_key("/worktrees/") != _gitignore_line_key("worktrees/")


def test_managed_patterns_classify_through_the_booley_directory_table() -> None:
    from booley.core.booley_dir_parts import BOOLEY_DIR_PATHS, BooleyDirClass
    from booley.runtime.project_gitignore import is_common_state_pattern, is_project_transient_path

    # Raises, so fails, for an anchored managed pattern the table does not classify.
    common = {p for p in PROJECT_GITIGNORE_PATTERNS if is_common_state_pattern(p)}

    assert {"/t3-worktrees/", "/measurements/"} <= common
    assert common.isdisjoint({"flow-reports/", "job_logs/", "__pycache__/"})
    for name in ("board", "state", "waiver-candidates", "logs", "locks"):
        assert not is_project_transient_path(f"tickets/{name}/entry")
    assert "tickets/" not in PROJECT_GITIGNORE
    # Every Common row is ignored, so Git never tracks Common Booley State: ``common/`` holds
    # its own ``.gitignore`` of ``*``, and only the rows outside it need a managed pattern.
    uncovered = [
        row
        for row, owner in BOOLEY_DIR_PATHS.items()
        if owner is BooleyDirClass.COMMON
        and not row.startswith("common/")
        and not is_project_transient_path(row + "probe" if row.endswith("/") else row)
    ]
    assert uncovered == []


@pytest.fixture
def verbose_ignore(tmp_path, isolated_git_attributes):
    import shutil

    if shutil.which("git") is None:
        pytest.skip("needs git for the canonical ignore oracle")

    empty = tmp_path / "empty-excludes"
    empty.write_text("", encoding="utf-8")

    def git(*args):
        return run_bounded_child(["git", "-c", f"core.excludesFile={empty}", *args], cwd=tmp_path)

    assert git("init", "-q").returncode == 0

    def observe(patterns, path):
        (tmp_path / ".gitignore").write_text("".join(f"{p}\n" for p in patterns), encoding="utf-8")
        file = tmp_path / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text("state\n", encoding="utf-8")
        result = git("check-ignore", "--no-index", "-v", path)
        assert result.returncode in {0, 1}
        if not result.stdout:
            return None
        metadata, observed = result.stdout.rstrip("\n").split("\t")
        assert observed == path
        return metadata.split(":", 2)[2]

    return observe


@pytest.mark.parametrize(
    ("patterns", "path", "responsible", "git_pattern"),
    [
        *(
            (PROJECT_GITIGNORE_PATTERNS, path, pattern, pattern)
            for path, pattern in (
                ("logs/authored.txt", "/logs/"),
                ("cores/logs/authored.txt", None),
                ("foo/__pycache__/a.pyc", "__pycache__/"),
                ("foo/a.pyc", "*.pyc"),
                ("cores/runtime/state.json", "runtime/"),
                ("cores/.managed/bundle.zip", ".managed/"),
            )
        ),
        (("tmp/", "/tmp/"), "tmp/state.json", "/tmp/", "/tmp/"),
        (("/tmp/", "tmp/"), "tmp/state.json", "tmp/", "tmp/"),
        (("tmp/", "!tmp/"), "tmp/state.json", None, None),
        (("!tmp/", "tmp/"), "tmp/state.json", "tmp/", "tmp/"),
        (("tmp/", "!tmp/keep.json"), "tmp/keep.json", "tmp/", "tmp/"),
        (("tmp/", "!tmp/", "*.json"), "tmp/state.json", "*.json", "*.json"),
        (("*.json", "!*.json"), "state.json", None, "!*.json"),
    ],
)
def test_responsible_order_matches_verbose_git(
    patterns, path, responsible, git_pattern, monkeypatch, verbose_ignore
):
    from booley.runtime import project_gitignore as policy

    monkeypatch.setattr(policy, "PROJECT_GITIGNORE_PATTERNS", patterns)
    assert verbose_ignore(patterns, path) == git_pattern
    assert policy.project_transient_pattern(path) == responsible
    assert policy.is_project_transient_path(path) == (responsible is not None)


def _old_policy_checkouts(tmp_path, paired):
    from tests.git_support import git

    root = tmp_path / "rtl"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    excludes = tmp_path / "empty-excludes"
    excludes.write_text("")
    git(root, "config", "core.excludesFile", str(excludes))
    directory = root / ".booley"
    (directory / "config").mkdir(parents=True)
    if paired:
        git(directory, "init", "-q", "-b", "main")
        git(directory, "config", "core.excludesFile", str(excludes))
        (root / ".gitignore").write_text("/.booley/\n")
    (root / "rtl").mkdir()
    (root / "rtl/top.sv").write_text("module top; endmodule\n")
    (root / "design.core").write_text(
        "CAPI=2:\nname: ::ignore_regression:0\nfilesets:\n"
        "  rtl: {files: [rtl/top.sv], file_type: systemVerilogSource}\n"
        "targets:\n  default: {filesets: [rtl], toplevel: top}\n"
    )
    (directory / "config" / "booley.toml").write_text("[project]\nname='test'\n")
    old = PROJECT_GITIGNORE.replace("mcp-tool-reports/\n", "").replace("reviewer-state/\n", "")
    (directory / ".gitignore").write_text(old, encoding="utf-8")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "old ignores")
    owner = directory if paired else root
    if paired:
        git(owner, "add", "-A")
        git(owner, "commit", "-qm", "old ignores")
    # An existing Goal branch retains its tracked old policy after main init.
    worktree = tmp_path / "selected"
    git(root, "worktree", "add", "-qb", "selected", str(worktree))
    selected_dir = worktree / ".booley"
    if paired:
        git(directory, "worktree", "add", "-qb", "selected", str(selected_dir))
    return root, directory, worktree, selected_dir


@pytest.mark.parametrize("paired", [False, True])
def test_reconciled_checkout_stays_clean_after_real_reviewer(tmp_path, monkeypatch, paired):
    from tests.agent_call_fake import install_agent
    from tests.git_support import git

    from booley.harness import init_cmd
    from booley.harness.setup.common import InitContext
    from booley.runtime import auth_token
    from booley.specialists.reviewer import ReviewerSpecialist

    root, directory, worktree, selected_dir = _old_policy_checkouts(tmp_path, paired)
    # `initialize_project` would also dirty both checkouts with hooks, skeletons and
    # Sandbox files, and this test asserts both stay clean after the Reviewer.
    init_cmd._backfill_project_gitignore(directory, InitContext(project_root=root))
    assert "mcp-tool-reports/" not in (selected_dir / ".gitignore").read_text(encoding="utf-8")
    # Backfill alone, for the reason above.
    init_cmd._backfill_project_gitignore(selected_dir, InitContext(project_root=worktree))
    policy_owner = selected_dir if paired else worktree
    git(policy_owner, "add", ".gitignore" if paired else ".booley/.gitignore")
    git(policy_owner, "commit", "--allow-empty", "-qm", "reconcile selected checkout")
    place(monkeypatch, RuntimeLocation.ISSUED_SANDBOX)
    monkeypatch.setenv("BOOLEY_AGENT_APP", "claude")  # the Sandbox spec hand-off
    monkeypatch.setenv("BOOLEY_DIR", str(selected_dir))
    for key in (
        "BOOLEY_STATE_FILE",
        "BOOLEY_RUNTIME_DIR",
        "BOOLEY_LOGS_DIR",
        "BOOLEY_GOAL_RUN_BINDING",
    ):
        monkeypatch.delenv(key, raising=False)
    install_agent(monkeypatch, {"issues": []})  # the otherwise real Reviewer run's agent call
    # The scripted agent stands in for the provider; the launch still checks for a sign-in.
    monkeypatch.setattr(  # boundary: the host's Agent CLI sign-ins
        auth_token, "cli_logged_in", lambda *_a, **_kw: True
    )
    selected_rtl = worktree
    monkeypatch.chdir(worktree)

    result = ReviewerSpecialist().execute_cli(
        ["-C", str(selected_rtl), "--scope", "rtl/top.sv", "--category", "rtl", "--focus", "bugs"]
    )
    assert result.exit_code == 0, result.outcome.report_text
    assert list(selected_dir.glob("build/mcp-tool-reports/**/report.json"))
    assert not (directory / "reviewer-state").exists()
    assert git(worktree, "status", "--porcelain") == ""
    assert git(policy_owner, "status", "--porcelain") == ""
