"""Tests for provider-independent read-only Specialist workspaces."""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
import tempfile
from contextlib import nullcontext
from pathlib import Path
from typing import Any

import pytest

from booley.core.models import AgentCallParams, AgentResult
from booley.specialists.reviewer import ReviewerSpecialist
from booley.specialists.specialist_workspace import isolated_agent_workspace, restore_result_paths
from tests.mcp_tools.reviewer_support import (
    ScriptedAgent,
    guide_of,
    install_agent,
    issue,
    run_review,
)
from tests.subprocess_budget import SUBPROCESS_TIMEOUT_S, run_bounded_child


def _git(args: list[str], cwd: Path) -> None:
    subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
        timeout=SUBPROCESS_TIMEOUT_S,
    )


def _rtl_tb_project(repo: Path) -> None:
    """Commit ``rtl/dut.sv`` and ``tb/tb.sv`` with the ``.core`` that classifies them."""
    from tests.agent_workspace.test_isolation import _write_core

    for name in ("rtl/dut.sv", "tb/tb.sv"):
        (repo / name).parent.mkdir(exist_ok=True)
        (repo / name).write_text(f"// {name}\n", encoding="utf-8")
    _write_core(repo)
    _git(["add", "design.core", "rtl/dut.sv", "tb/tb.sv"], repo)


def _review_argv(repo: Path, category: str, focus: str, scope: str, *extra: str) -> list[str]:
    """Arguments of a Reviewer run over *repo*."""
    return [
        "--work-dir", str(repo), "--category", category, "--focus", focus, "--scope", scope, *extra
    ]  # fmt: skip


@pytest.fixture
def agent(monkeypatch: pytest.MonkeyPatch) -> ScriptedAgent:
    """The shared scripted agent behind a real read-only snapshot (no workspace patch)."""
    # The watchdog starts a polling thread whenever the parent PID is above 1.
    monkeypatch.setattr(
        "booley.specialists.specialist.parent_death_watchdog", lambda _name: nullcontext()
    )
    return install_agent(monkeypatch, snapshot=True)


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(["init", "--quiet"], repo)
    (repo / "tracked.sv").write_text("old\n", encoding="utf-8")
    (repo / ".gitignore").write_text("ignored.log\n", encoding="utf-8")
    _git(["add", "tracked.sv", ".gitignore"], repo)
    _git(
        [
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "--quiet",
            "-m",
            "initial",
        ],
        repo,
    )
    return repo


def test_read_only_snapshot_reflects_live_tree_and_discards_writes(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    (repo / "tracked.sv").write_text("current\n", encoding="utf-8")
    (repo / "new.sv").write_text("new\n", encoding="utf-8")
    (repo / "ignored.log").write_text("large output\n", encoding="utf-8")
    params = AgentCallParams(prompt=f"Review {repo / 'tracked.sv'}", model="test", cwd=repo)

    with isolated_agent_workspace(params, "read_only") as (isolated, snapshot):
        assert snapshot is not None
        isolated_root = Path(isolated.cwd)
        assert isolated_root != repo
        assert (isolated_root / "tracked.sv").read_text(encoding="utf-8") == "current\n"
        assert (isolated_root / "new.sv").read_text(encoding="utf-8") == "new\n"
        assert not (isolated_root / "ignored.log").exists()
        assert str(isolated_root) in isolated.prompt
        (isolated_root / "tracked.sv").write_text("agent edit\n", encoding="utf-8")

    assert (repo / "tracked.sv").read_text(encoding="utf-8") == "current\n"


def test_read_write_uses_original_workspace(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    params = AgentCallParams(prompt="work", model="test", cwd=repo)

    with isolated_agent_workspace(params, "read_write") as (actual, snapshot):
        assert actual is params
        assert snapshot is None


@pytest.mark.parametrize(
    ("category", "hidden_dir", "visible_dir"), [("rtl", "tb", "rtl"), ("tb", "rtl", "tb")]
)
def test_category_isolation_only_hides_snapshot_sources(
    tmp_path: Path, category: str, hidden_dir: str, visible_dir: str
) -> None:
    """A concurrent tool always retains every source tree in the live worktree."""
    repo = _repo(tmp_path)
    for directory in ("rtl", "tb"):
        source = repo / directory / "source.sv"
        source.parent.mkdir()
        source.write_text(f"// {directory}\n", encoding="utf-8")
    (repo / "design.core").write_text(
        "CAPI=2:\nname: ::snapshot:0\nfilesets:\n  rtl: {files: [rtl/source.sv]}\n  tb: {files: [tb/source.sv], tags: [tb]}\n"
    )
    _git(["add", "rtl/source.sv", "tb/source.sv"], repo)
    params = AgentCallParams(prompt="review", model="test", cwd=repo)

    with isolated_agent_workspace(params, "read_only", category) as (isolated, _snapshot):
        isolated_root = Path(isolated.cwd)
        assert not (isolated_root / hidden_dir / "source.sv").exists()
        assert (isolated_root / visible_dir / "source.sv").is_file()
        assert (repo / "rtl" / "source.sv").is_file()
        assert (repo / "tb" / "source.sv").is_file()
        history = subprocess.run(
            ["git", "show", f"HEAD:{hidden_dir}/source.sv"],
            cwd=isolated_root,
            capture_output=True,
            text=True,
            check=False,
        )
        assert history.returncode != 0
        assert f"// {hidden_dir}" not in history.stdout
        _git(["show", f"HEAD:{visible_dir}/source.sv"], isolated_root)

    assert (repo / "rtl" / "source.sv").is_file()
    assert (repo / "tb" / "source.sv").is_file()


def test_snapshot_does_not_expose_external_symlink_target(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    external = tmp_path / "external.txt"
    external.write_text("host data\n", encoding="utf-8")
    (repo / "external-link").symlink_to(external)
    _git(["add", "external-link"], repo)
    params = AgentCallParams(prompt="review", model="test", cwd=repo)

    with isolated_agent_workspace(params, "read_only") as (isolated, _snapshot):
        assert not (Path(isolated.cwd) / "external-link").exists()

    assert external.read_text(encoding="utf-8") == "host data\n"


def test_unknown_access_fails_loud(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    params = AgentCallParams(prompt="work", model="test", cwd=repo)

    with (
        pytest.raises(ValueError, match="workspace_access"),
        isolated_agent_workspace(params, "typo"),  # type: ignore[arg-type]
    ):
        pass


def test_result_paths_are_restored(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    params = AgentCallParams(prompt="work", model="test", cwd=repo)

    with isolated_agent_workspace(params, "read_only") as (_, snapshot):
        assert snapshot is not None
        temporary = str(snapshot.snapshot_root / "tracked.sv")
        result = AgentResult(
            output=f"issue in {temporary}",
            structured={"path": temporary},
            captured_agent_capability_calls={"ReportFindings": [{"path": temporary}]},
        )
        restored = restore_result_paths(result, snapshot)

    expected = str(repo / "tracked.sv")
    assert expected in restored.output
    assert restored.structured == {"path": expected}
    assert restored.captured_agent_capability_calls["ReportFindings"] == [{"path": expected}]


def test_reviewer_invokes_agent_in_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, agent: ScriptedAgent
) -> None:
    repo = _repo(tmp_path)
    _rtl_tb_project(repo)
    caller = repo / "caller"
    (caller / "out").mkdir(parents=True)
    (caller / "out/report.md").write_text("embedded opposite source\n", encoding="utf-8")
    (repo / "out").mkdir()
    (repo / "out/keep.md").write_text("authored support\n", encoding="utf-8")
    monkeypatch.chdir(caller)

    scripts: dict[str, Any] = {}  # per guide, so concurrent calls never share a snapshot path
    seen: list[dict[str, bool]] = []

    def inside_the_call(params: AgentCallParams) -> None:
        root = Path(params.cwd)
        seen.append(
            {
                "isolated": root != repo,
                "report_dir_hidden": not (root / "caller/out").exists(),
                "authored_support_kept": (root / "out/keep.md").is_file(),
                "own_category_kept": (root / "rtl/dut.sv").is_file(),
                "opposite_hidden": not (root / "tb/tb.sv").exists(),
            }
        )
        (root / "tracked.sv").write_text("agent edit\n", encoding="utf-8")
        scripts[guide_of(params)] = {"issues": [issue(file=str(root / "rtl/dut.sv"))]}

    agent.on_call = inside_the_call
    agent.answer(scripts)
    result, _ = run_review(_review_argv(repo, "rtl", "bugs", "rtl/dut.sv", "--report-dir", "out"))

    assert result.exit_code == 0, result.report_text
    assert seen
    assert all(all(view.values()) for view in seen), seen
    assert (repo / "tracked.sv").read_text(encoding="utf-8") == "old\n"
    assert (repo / "rtl" / "dut.sv").is_file()
    assert (repo / "tb" / "tb.sv").is_file()
    # The snapshot path in the agent's answer is restored to the live one: in scope, not filtered.
    assert [Path(row["file"]).name for row in result.detail["issue_list"]] == ["dut.sv"]
    assert result.detail["filtered"] == []


def test_snapshot_omits_ignored_managed_bundle_and_retains_authored_inputs(tmp_path):
    from booley.harness.setup.project_git_hook_bundle import build_project_git_hook_bundle
    from booley.runtime.project_gitignore import PROJECT_GITIGNORE

    repo = _repo(tmp_path)
    data = repo / ".booley"
    (data / "hooks").mkdir(parents=True)
    (data / ".gitignore").write_text(PROJECT_GITIGNORE)
    (data / "booley.toml").write_text("[project]\nname='fixture'\n")
    (data / "hooks/check.py").write_text("# authored lifecycle hook\n")
    bundle = data / ".managed/project-git-hooks.pyz"
    bundle.parent.mkdir()
    bundle.write_bytes(build_project_git_hook_bundle().content)
    run_bounded_child(
        [
            "git",
            "-C",
            str(repo),
            "add",
            "-f",
            ".booley/.gitignore",
            ".booley/booley.toml",
            ".booley/hooks/check.py",
        ],
        check=True,
    )
    params = AgentCallParams(prompt="review", model="test", cwd=repo)
    with isolated_agent_workspace(params, "read_only") as (isolated, _snapshot):
        copied = Path(isolated.cwd) / ".booley"
        assert not (copied / ".managed/project-git-hooks.pyz").exists()
        assert (copied / "booley.toml").read_bytes() == (data / "booley.toml").read_bytes()
        assert (copied / "hooks/check.py").read_bytes() == (data / "hooks/check.py").read_bytes()
    assert bundle.is_file()


def test_snapshot_commit_disables_git_auto_maintenance(tmp_path, monkeypatch):
    """A detached auto-maintenance would race the snapshot's removal and leave it behind."""
    # Private seam: the ``-c gc.auto=0`` flags live only on the snapshot commit command line
    # and leave no trace a public call can read.
    from booley.specialists import specialist_workspace

    calls: list[list[str]] = []
    monkeypatch.setattr(specialist_workspace, "_run_git", lambda args, cwd: calls.append(args))
    specialist_workspace.initialize_snapshot_git(tmp_path)
    commit = next(args for args in calls if "commit" in args)
    assert "gc.auto=0" in commit and "maintenance.auto=false" in commit


def test_result_json_windows_snapshot_paths_are_restored():
    import json

    from booley.specialists.specialist_workspace import WorkspaceSnapshot

    snapshot = WorkspaceSnapshot(
        real_root=Path(r"C:\live"), snapshot_root=Path(r"D:\temp\snapshot")
    )
    result = AgentResult(output=json.dumps({"file": str(snapshot.snapshot_root) + r"\rtl\dut.sv"}))
    restored = restore_result_paths(result, snapshot)
    assert json.loads(restored.output)["file"] == str(snapshot.real_root) + r"\rtl\dut.sv"


@pytest.mark.parametrize("category", ["rtl", "tb"])
def test_shared_directory_snapshot_removes_exact_opposite_sources(tmp_path, category):
    repo = _repo(tmp_path)
    (repo / "shared").mkdir()
    for name in ("dut.sv", "tb.sv", "sim_main.cpp"):
        (repo / "shared" / name).write_text("// source\n")
    (repo / "design.core").write_text("""CAPI=2:
name: ::isolation:0
filesets:
  rtl:
    files: [shared/dut.sv]
    file_type: systemVerilogSource
  tb:
    files: [shared/tb.sv]
    tags: [tb]
    file_type: systemVerilogSource
  harness:
    files: [shared/sim_main.cpp]
    file_type: cppSource
targets:
  sim:
    default_tool: verilator
    filesets: [rtl, tb, harness]
    toplevel: tb
""")
    params = AgentCallParams(prompt="review", model="test", cwd=repo)
    with isolated_agent_workspace(params, "read_only", category) as (isolated, _):
        root = Path(isolated.cwd)
        assert (root / "shared/dut.sv").exists() == (category == "rtl")
        assert (root / "shared/tb.sv").exists() == (category == "tb")
        assert (root / "shared/sim_main.cpp").exists() == (category == "tb")


def test_category_refuses_no_core_but_diagnostic_snapshot_remains_usable(tmp_path):
    from booley.fusesoc.fusesoc_registry import FuseSocError

    repo = _repo(tmp_path)
    params = AgentCallParams(prompt="review", model="test", cwd=repo)
    with (
        pytest.raises(FuseSocError, match=r"usable .core"),
        isolated_agent_workspace(params, "read_only", "rtl"),
    ):
        pytest.fail("launched without classification")
    with isolated_agent_workspace(params, "read_only") as (isolated, _):
        assert (Path(isolated.cwd) / "tracked.sv").is_file()


@pytest.mark.parametrize("category", ["rtl", "tb"])
@pytest.mark.parametrize("external", [False, True])
@pytest.mark.parametrize("config_name", ["booley.toml", "pipeline.toml"])
def test_snapshot_sanitizes_resolved_copy_roots_and_unregistered_scope(
    tmp_path, monkeypatch, category, external, caplog, config_name
):
    from booley.core.booley_dir import reset_cache
    from tests.test_target_catalog import _category_sim_core

    repo = _repo(tmp_path)
    _category_sim_core(repo)
    data = tmp_path / "external-state" if external else repo / "project-state"
    data.mkdir()
    monkeypatch.setenv("BOOLEY_DIR", str(data))
    monkeypatch.setenv("BOOLEY_LOGS_DIR", str(repo / "custom-logs"))
    monkeypatch.setenv("BOOLEY_RUNTIME_DIR", str(repo / "custom-runtime"))
    reset_cache()
    (data / config_name).write_text(
        '[project]\nname="fixture"\n[flows.synth]\noutput_dir="custom-output"\n[flows.sim]\noutput_dir="retired-sim-output"\n'
    )
    roots = [
        data / "selftest/sim/bad-overlay",
        data / "worktrees/case",
        data / ".runtime/mutation/campaign/variants",
        repo / "custom-logs/reverted",
        repo / "custom-runtime",
        repo / "custom-output",
        repo / "current-report",
    ]
    retired_sim_output = repo / "retired-sim-output"  # [flows.sim].output_dir: not hidden
    for root in (*roots, retired_sim_output):
        root.mkdir(parents=True)
        (root / "copied.sv").write_text("module private_copy; endmodule\n")
        (root / "result.md").write_text("embedded private source\n")
    (repo / "shared/new.sv").write_text("module new; endmodule\n")
    scope = ("shared/new.sv",)
    params = AgentCallParams(prompt="review", model="test", cwd=repo)
    caplog.set_level("INFO")
    with isolated_agent_workspace(
        params, "read_only", category, scope=scope, excluded_roots=(Path("current-report"),)
    ) as (isolated, _):
        root = Path(isolated.cwd)
        assert (root / "shared/new.sv").is_file()
        assert (root / "shared/dut.sv").exists() == (category == "rtl")
        assert (root / "shared/main.cpp").exists() == (category == "tb")
        for source in roots:
            if source.is_relative_to(repo):
                relative = source.relative_to(repo)
                assert not (root / relative).exists()
                assert (relative / "result.md").as_posix() in caplog.text
        # A retired key hides nothing; its directory is still source-sanitized like any tree.
        assert not (root / "retired-sim-output/copied.sv").exists()
        assert (root / "retired-sim-output/result.md").is_file()
    for source in roots:
        assert (source / "copied.sv").is_file()
    reset_cache()


def test_snapshot_refuses_tracked_file_beneath_external_symlink_parent(tmp_path):
    from tests.conftest import symlink_or_skip
    from tests.test_target_catalog import _category_sim_core

    repo = _repo(tmp_path)
    _category_sim_core(repo)
    external = tmp_path / "external"
    external.mkdir()
    (external / "evidence.md").write_text("external private source copy\n")
    parent = repo / "replaced"
    parent.mkdir()
    (parent / "evidence.md").write_text("original\n")
    _git(["add", "replaced/evidence.md"], repo)
    (parent / "evidence.md").unlink()
    parent.rmdir()
    symlink_or_skip(parent, external, target_is_directory=True)
    params = AgentCallParams(prompt="review", model="test", cwd=repo)
    with (
        pytest.raises(ValueError, match=r"source parent escapes.*replaced[\\/]evidence\.md"),
        isolated_agent_workspace(params, "read_only", "rtl"),
    ):
        pytest.fail("provider must not receive an externally populated snapshot")
    assert (external / "evidence.md").read_text() == "external private source copy\n"


def test_snapshot_rebases_relative_reentry_symlink_without_writing_live_files(
    tmp_path, monkeypatch
):
    from contextlib import contextmanager

    from tests.conftest import symlink_or_skip
    from tests.test_target_catalog import _category_sim_core

    live = tmp_path / "live"
    live.mkdir()
    repo = _repo(live)
    _category_sim_core(repo)
    parent = repo / "alias"
    parent.mkdir()
    (parent / "dut.sv").write_text("original\n")
    _git(["add", "alias/dut.sv"], repo)
    (parent / "dut.sv").unlink()
    parent.rmdir()
    symlink_or_skip(parent, "../repo/shared", target_is_directory=True)
    # The snapshot root is <owned>/workspace, so "../repo/shared" escapes to
    # <owned>/repo/shared: plant the outsider exactly there.
    owned = tmp_path / "owned"
    outsider = owned / "repo/shared"
    outsider.mkdir(parents=True)
    (outsider / "dut.sv").write_text("must remain unchanged\n")

    @contextmanager
    def fixed_owned_dir(_prefix):
        yield owned

    monkeypatch.setattr("booley.specialists.specialist_workspace.owned_tempdir", fixed_owned_dir)
    params = AgentCallParams(prompt="review", model="test", cwd=repo)
    with isolated_agent_workspace(params, "read_only", "rtl"):
        assert (outsider / "dut.sv").read_text() == "must remain unchanged\n"
    assert (outsider / "dut.sv").read_text() == "must remain unchanged\n"


def test_snapshot_sanitizes_retired_leftover_dirs_without_hiding_as_owned_copy(
    tmp_path, monkeypatch
):
    from booley.core.booley_dir import reset_cache
    from tests.test_target_catalog import _category_sim_core

    repo = _repo(tmp_path)
    _category_sim_core(repo)
    external = tmp_path / "external-state"
    external.mkdir()
    (external / "booley.toml").write_text('[project]\nname="external"\n')
    monkeypatch.setenv("BOOLEY_DIR", str(external))
    reset_cache()
    local = repo / ".booley"
    local.mkdir()
    (local / "booley.toml").write_text('[project]\nname="checkout"\n')
    owned_root = local / "selftest"
    goal = local / "goals/case-20261015T000000Z"
    retired_roots = [local / ".baseline-wt-stale", goal / "logs", goal / ".runtime/flow-reports"]
    for root in (owned_root, *retired_roots):
        root.mkdir(parents=True)
        (root / "source-copy.md").write_text("embedded note\n")
        (root / "copied.sv").write_text("module private_copy; endmodule\n")
    _git(["add", "--force", ".booley"], repo)
    params = AgentCallParams(prompt="review", model="test", cwd=repo)
    with isolated_agent_workspace(params, "read_only", "tb") as (isolated, _):
        assert not (Path(isolated.cwd) / owned_root.relative_to(repo)).exists()
        for root in retired_roots:
            snap_dir = Path(isolated.cwd) / root.relative_to(repo)
            assert (snap_dir / "source-copy.md").is_file()
            assert not (snap_dir / "copied.sv").exists()
    assert all((root / "source-copy.md").is_file() for root in (owned_root, *retired_roots))
    reset_cache()


def test_snapshot_hides_non_hdl_opposite_sources_in_nested_git_checkout_under_booley(
    tmp_path, monkeypatch
):
    from booley.core.booley_dir import reset_cache
    from tests.test_target_catalog import _category_sim_core

    repo = _repo(tmp_path)
    _category_sim_core(repo)
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    reset_cache()
    nested = repo / ".booley" / ".baseline-wt-old"
    (nested / "tb").mkdir(parents=True)
    (nested / ".git").write_text("gitdir: ../../.git/worktrees/old\n")
    (nested / "tb" / "test_dut.py").write_text("def test_secret(): pass\n")
    _git(["add", "--force", ".booley/.baseline-wt-old/tb/test_dut.py"], repo)

    params = AgentCallParams(prompt="review", model="test", cwd=repo)
    with isolated_agent_workspace(params, "read_only", "rtl") as (isolated, _):
        assert not (Path(isolated.cwd) / ".booley" / ".baseline-wt-old").exists()
    assert (nested / "tb" / "test_dut.py").is_file()
    reset_cache()


_CPP_REVIEW_CORE = """CAPI=2:
name: ::snapshot:0
filesets:
  rtl:
    files: [shared/dut.sv, {shared/rtl.c: {file_type: cSource}}]
    tags: [rtl]
  cpp:
    file_type: cppSource
    files:
      - shared/main.cpp
      - shared/api.h: {is_include_file: true}
      - shared/api.hpp: {is_include_file: true}
      - shared/override.hh: {file_type: cSource, is_include_file: true}
  c:
    file_type: cSource
    files: [shared/support.c]
  tagged:
    tags: [tb]
    files: [shared/tagged.hxx]
targets:
  sim:
    default_tool: verilator
    filesets: [rtl, cpp, c, tagged]
"""


def _cpp_source_status(repo):
    return subprocess.check_output(
        ["git", "status", "--porcelain", "--", "shared", "tracked.sv"],
        cwd=repo,
        timeout=SUBPROCESS_TIMEOUT_S,
    )


# Undeclared non-HDL files: readable context for both Reviewers, never reviewed (#4052).
_UNSCOPED_CPP = ["shared/unknown.C", "shared/unknown.HXX", "shared/backup.HPP.bak"]


def _cpp_review_project(tmp_path, monkeypatch, layout="flat"):
    from booley.core.booley_dir import reset_cache

    repo = _repo(tmp_path)
    if layout != "flat":
        repo = repo / "hw"
        repo.mkdir()
    data = repo / ".booley"
    data.mkdir()
    config = '[project]\nname="snapshot"\n'
    if layout == "nested-stealth":
        config += "[stealth]\nenabled=true\n"
    (data / "booley.toml").write_text(config)
    monkeypatch.setenv("BOOLEY_DIR", str(data))
    monkeypatch.delenv("BOOLEY_LOGS_DIR", raising=False)
    monkeypatch.chdir(repo)
    reset_cache()
    visible = [
        "shared/main.cpp",
        "shared/support.c",
        "shared/api.h",
        "shared/api.hpp",
        "shared/override.hh",
        "shared/tagged.hxx",
        "shared/helper.CPP",
    ]
    hidden = ["shared/dut.sv", "shared/rtl.c", "tracked.sv"]
    for name in visible + hidden + _UNSCOPED_CPP:
        path = repo / name
        path.parent.mkdir(exist_ok=True)
        path.write_text("// authored source\n")
    core_base = data / "cores" if layout == "nested-stealth" else repo
    core_base.mkdir(exist_ok=True)
    core_path = core_base / "design.core"
    core_path.write_text(_CPP_REVIEW_CORE)
    _git(["add", "--force", str(core_path.relative_to(repo))], repo)
    _git(["add", "shared/main.cpp", "shared/dut.sv", "shared/rtl.c"], repo)
    before = {name: (repo / name).read_bytes() for name in visible + hidden + _UNSCOPED_CPP}
    status = _cpp_source_status(repo)
    return repo, visible, hidden, before, status


def _assert_cpp_review_snapshot(params, repo, visible, hidden, category):
    root = Path(params.cwd)
    assert root != repo
    for name in visible:
        assert (root / name).is_file(), name
        _git(["show", f"HEAD:./{name}"], root)
    for name in _UNSCOPED_CPP:
        assert (root / name).is_file(), name
    for name in hidden:
        assert not (root / name).exists(), name
        assert (
            subprocess.run(
                ["git", "cat-file", "-e", f"HEAD:./{name}"],
                cwd=root,
                capture_output=True,
                check=False,
                timeout=SUBPROCESS_TIMEOUT_S,
            ).returncode
            != 0
        )
    if category == "tb":
        if "(tb-hunt)" not in params.system_prompt:  # the checklist call; the hunt call has none
            assert "C/C++ testbench" in params.system_prompt
        assert "Canonical style guide for SystemVerilog" not in params.system_prompt
        assert "Cocotb" not in params.system_prompt
        assert "shared/helper.CPP" in params.prompt


def _cpp_review_result(root: Path, category: str, finding_path: str) -> dict[str, Any]:
    """The agent's answer: one finding in *finding_path*, one in an undeclared C++ file."""
    return {
        "issues": [
            issue(
                severity="MINOR",
                category="quality" if category == "tb" else "bugs",
                file=str(root / path),
                line=1,
                summary=summary,
                ticket_clause="testbench quality",
            )
            for path, summary in [
                (finding_path, "header finding"),
                ("shared/unknown.C", "outside finding"),
            ]
        ]
    }


@pytest.mark.parametrize("category", ["tb", "rtl"])
@pytest.mark.parametrize("layout", ["flat", "nested", "nested-stealth"])
def test_interactive_cpp_review_uses_real_snapshot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    agent: ScriptedAgent,
    category: str,
    layout: str,
) -> None:
    """Admission, prompt, isolation and finding filtering use the same exact scope."""
    repo, visible, hidden, before, status = _cpp_review_project(tmp_path, monkeypatch, layout)
    if category == "rtl":
        # helper.CPP is declared nowhere: readable context for the RTL Reviewer too.
        hidden = [name for name in visible if name != "shared/helper.CPP"] + ["tracked.sv"]
        visible = ["shared/dut.sv", "shared/rtl.c", "shared/helper.CPP"]
    scope = visible if category == "tb" else ["shared/dut.sv"]
    finding_path = "shared/api.hpp" if category == "tb" else "shared/dut.sv"
    scripts: dict[str, Any] = {}  # per guide, so concurrent calls never share a snapshot path
    problems: list[AssertionError] = []

    def inside_the_call(params: AgentCallParams) -> None:
        try:  # an assertion raised here would read as a provider failure, so collect it
            _assert_cpp_review_snapshot(params, repo, visible, hidden, category)
        except AssertionError as problem:
            problems.append(problem)
        scripts[guide_of(params)] = _cpp_review_result(Path(params.cwd), category, finding_path)

    agent.on_call = inside_the_call
    agent.answer(scripts)
    focus = "quality" if category == "tb" else "bugs"
    result, _ = run_review(_review_argv(repo, category, focus, ",".join(scope)))
    assert agent.calls, result.report_text
    assert not problems, problems[0]
    assert result.exit_code != 2, result.report_text
    assert "header finding" in result.report_text
    assert "outside finding" not in result.report_text
    assert str(repo / finding_path) in result.report_text
    assert before == {name: (repo / name).read_bytes() for name in before}
    assert status == _cpp_source_status(repo)


@pytest.mark.parametrize("category", ["rtl", "tb"])
@pytest.mark.parametrize("suffix", ["sv", "cpp"])
@pytest.mark.parametrize("conditional", [False, True])
def test_spaced_source_cannot_gain_opposite_scope(tmp_path, category, suffix, conditional):
    from booley.specialists.reviewer import validate_scope_category
    from booley.targets.catalog import TargetCatalog

    repo = _repo(tmp_path)
    name = f"shared/source with space.{suffix}"
    source = repo / name
    source.parent.mkdir()
    source.write_text("authored source\n")
    opposite = "tb" if category == "rtl" else "rtl"
    expression = f"tool_verilator ? ({name})" if conditional else name
    kind = "cppSource" if suffix == "cpp" else "systemVerilogSource"
    (repo / "design.core").write_text(
        f'CAPI=2:\nname: ::spaced:0\nfilesets:\n  scoped:\n    files: ["{expression}"]\n'
        f"    tags: [{opposite}]\n    file_type: {kind}\n"
        "targets:\n  sim: {default_tool: verilator, filesets: [scoped], toplevel: dut}\n"
    )
    params = AgentCallParams(prompt="review", model="test", cwd=repo)
    with (
        pytest.raises(ValueError, match="opposite-category"),
        isolated_agent_workspace(params, "read_only", category, scope=(name,)),
    ):
        pytest.fail("declared opposite source reached provider snapshot")
    catalog = TargetCatalog.build(repo)
    inspection = catalog.inspect(catalog.select("sim"))
    partition = inspection.tb_files if opposite == "tb" else inspection.rtl_files
    assert name in partition
    assert validate_scope_category([name], category, repo)
    assert source.read_text() == "authored source\n"


@pytest.mark.skipif(sys.platform == "win32", reason="needs SIGKILL and the Linux Sandbox")
def test_specialist_launch_reclaims_killed_run_scratch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, agent: ScriptedAgent
) -> None:
    """AC4/AC5: a launch removes the scratch of a SIGKILL-ed run and nothing else."""
    from tests.owned_scratch_support import (
        exited_process_payload,
        kill_child_with_scratch,
        write_marker,
    )

    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    repo = _repo(tmp_path)
    killed = kill_child_with_scratch(repo, scratch, tmp_path / "home")
    live = scratch / "booley-specialist-ro-live"
    dead = scratch / "booley-specialist-ro-dead"
    unmarked = scratch / "booley-specialist-ro-unmarked"
    for directory in (live, dead, unmarked):
        directory.mkdir()
    from booley.runtime.pid import capture_process_identity

    own_identity = capture_process_identity(os.getpid())
    assert own_identity is not None
    write_marker(live, own_identity.to_payload())
    write_marker(dead, exited_process_payload())
    # The sweep runs in every agent call, and the run classifies the rtl source it reviews.
    _rtl_tb_project(repo)
    try:
        result, _ = run_review(_review_argv(repo, "rtl", "bugs", "rtl/dut.sv"))
        assert result.exit_code == 0, result.report_text
        assert agent.calls
        assert [path for path in (*killed, dead) if path.exists()] == []
        assert live.is_dir()
        assert unmarked.is_dir()
    finally:
        for path in killed:  # unfixed code leaves the nested home in the real /tmp
            shutil.rmtree(path, ignore_errors=True)


def _write_fw_core(repo: Path, rtl_files: str) -> None:
    """A ``.core`` whose rtl fileset lists *rtl_files* and whose tb fileset is ``tb/tb.sv``."""
    (repo / "design.core").write_text(
        "CAPI=2:\nname: ::fw:0\nfilesets:\n"
        f"  rtl:\n    files: [{rtl_files}]\n"
        "  tb:\n    tags: [tb]\n    files: [tb/tb.sv]\n"
        "targets:\n  sim:\n    default_tool: verilator\n    filesets: [rtl, tb]\n",
        encoding="utf-8",
        newline="\n",
    )


def _snapshot_view(
    repo: Path, agent: ScriptedAgent, category: str, names: tuple[str, ...]
) -> dict[str, bool]:
    """Run a Reviewer and report which of *names* the snapshot of its agent call holds."""
    scope, focus = ("rtl/dut.sv", "bugs") if category == "rtl" else ("tb/tb.sv", "quality")
    seen: dict[str, bool] = {}

    def inside_the_call(params: AgentCallParams) -> None:
        root = Path(params.cwd)
        seen.update({name: (root / name).is_file() for name in names})

    agent.on_call = inside_the_call
    result, _ = run_review(_review_argv(repo, category, focus, scope))
    assert agent.calls, result.report_text
    return seen


@pytest.mark.parametrize("category", ["rtl", "tb"])
def test_reviewers_read_unclassified_files_in_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, agent: ScriptedAgent, category: str
) -> None:
    """Files in no RTL or TB fileset are readable by both Reviewers (#4052).

    Undeclared HDL-named files stay hidden; the opposite category stays hidden.
    """
    repo = _repo(tmp_path)
    monkeypatch.chdir(repo)
    visible = (
        "fw/start.c",
        "fw/boot.hex",
        "firmware/boot.S",
        "sw/main.c",
        "sw/regs.h",
        "sw/gen.py",
    )
    hidden = ("fw/rom.sv~", "sw/stub.SV", "tb/tb.sv" if category == "rtl" else "rtl/dut.sv")
    for name in ("rtl/dut.sv", "tb/tb.sv", *visible, *hidden):
        (repo / name).parent.mkdir(exist_ok=True)
        (repo / name).write_text(f"// {name}\n", encoding="utf-8")
    _write_fw_core(repo, "rtl/dut.sv")
    _git(["add", "design.core", "rtl/dut.sv", "tb/tb.sv", *visible], repo)

    seen = _snapshot_view(repo, agent, category, (*visible, *hidden))

    assert {name: seen[name] for name in visible} == dict.fromkeys(visible, True)
    assert {name: seen[name] for name in hidden} == dict.fromkeys(hidden, False)


@pytest.mark.parametrize("category", ["rtl", "tb"])
@pytest.mark.parametrize(
    ("rtl_files", "names", "visible_to"),
    [
        pytest.param(  # a source the RTL fileset lists under fw/ is hidden from the TB Reviewer
            "rtl/dut.sv, fw/rom.sv, {fw/rom.vhd: {file_type: vhdlSource}}",
            ("fw/rom.sv", "fw/rom.vhd"),
            "rtl",
            id="rtl-fileset-files-under-fw",
        ),
        pytest.param(  # a C source in the RTL fileset is a sim harness input: TB-side, as documented
            "rtl/dut.sv, {fw/boot.c: {file_type: cSource}}",
            ("fw/boot.c",),
            "tb",
            id="c-source-in-rtl-fileset",
        ),
    ],
)
def test_fileset_sources_under_fw_follow_their_category(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    agent: ScriptedAgent,
    category: str,
    rtl_files: str,
    names: tuple[str, ...],
    visible_to: str,
) -> None:
    """A fileset-listed source under ``fw/`` follows its category, not the directory name (#4052)."""
    repo = _repo(tmp_path)
    monkeypatch.chdir(repo)
    for name in ("rtl/dut.sv", "tb/tb.sv", *names):
        (repo / name).parent.mkdir(exist_ok=True)
        (repo / name).write_text(f"// {name}\n", encoding="utf-8")
    _write_fw_core(repo, rtl_files)
    _git(["add", "design.core", "rtl/dut.sv", "tb/tb.sv", *names], repo)

    seen = _snapshot_view(repo, agent, category, names)

    assert seen == dict.fromkeys(names, category == visible_to)


@pytest.mark.parametrize(
    "on_event",
    [
        pytest.param(lambda _event: None, id="caller-callback"),
        pytest.param(None, id="no-callback"),
    ],
)
def test_the_callers_event_callback_reaches_the_agent_call_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, on_event
) -> None:
    """A caller's callback, or none, reaches the agent call as given."""
    agent = install_agent(monkeypatch)
    endpoint = ReviewerSpecialist()
    endpoint.parse_args(_review_argv(tmp_path, "rtl", "bugs", "rtl/dut.sv"))
    params = endpoint._single_review_params("bugs", None)

    # Private seam: no Booley Specialist passes its own callback, so only a direct call
    # shows that a caller's callback, or none, reaches the agent unchanged.
    endpoint._invoke_agent(params, on_event=on_event)

    assert agent.on_events == [on_event]


def _commit_snapshot_repo(repo: Path, message: str) -> str:
    _git(["add", "--all"], repo)
    _git(
        [
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "--quiet",
            "-m",
            message,
        ],
        repo,
    )
    return subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=repo, text=True, timeout=SUBPROCESS_TIMEOUT_S
    ).strip()


def _write_merge_base_core(project: Path, rtl_files: list[str], tb_files: list[str]) -> None:
    rtl_list = ", ".join(rtl_files)
    tb_list = ", ".join(tb_files)
    (project / "design.core").write_text(
        f"CAPI=2:\nname: ::mb:0\nfilesets:\n"
        f"  rtl:\n    files: [{rtl_list}]\n"
        f"  tb:\n    tags: [tb]\n    files: [{tb_list}]\n"
        "targets:\n  sim:\n    default_tool: verilator\n    filesets: [rtl, tb]\n",
        encoding="utf-8",
        newline="\n",
    )


def _merge_base_fixture(tmp_path: Path, layout: str) -> tuple[Path, Path, str]:
    repo = _repo(tmp_path)
    project = repo / "hw" if layout == "nested" else repo
    project.mkdir(exist_ok=True)
    for rel, text in (
        ("rtl/dut.sv", "// rtl v1\n"),
        ("rtl/deleted.sv", "// rtl deleted v1\n"),
        ("tb/tb.sv", "// tb v1\n"),
        ("tb/deleted.sv", "// tb deleted v1\n"),
    ):
        target = project / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8", newline="\n")
    _write_merge_base_core(
        project, ["rtl/dut.sv", "rtl/deleted.sv"], ["tb/tb.sv", "tb/deleted.sv"]
    )
    base_sha = _commit_snapshot_repo(repo, "base")
    (project / "rtl/dut.sv").write_text("// rtl v2\n", encoding="utf-8", newline="\n")
    (project / "tb/tb.sv").write_text("// tb v2\n", encoding="utf-8", newline="\n")
    (project / "rtl/added.sv").write_text("// rtl added\n", encoding="utf-8", newline="\n")
    (project / "tb/added.sv").write_text("// tb added\n", encoding="utf-8", newline="\n")
    (project / "rtl/deleted.sv").unlink()
    (project / "tb/deleted.sv").unlink()
    _write_merge_base_core(
        project,
        ["rtl/dut.sv", "rtl/added.sv", "rtl/deleted.sv"],
        ["tb/tb.sv", "tb/added.sv", "tb/deleted.sv"],
    )
    _commit_snapshot_repo(repo, "feature")
    return repo, project, base_sha


@pytest.mark.parametrize("category", ["rtl", "tb"])
@pytest.mark.parametrize("layout", ["flat", "nested"])
def test_merge_base_snapshot_materializes_modified_and_deleted_excludes_added_and_preserves_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, category: str, layout: str
) -> None:
    from booley.specialists.specialist_workspace import MERGE_BASE_DIR_NAME, MergeBaseSnapshot

    empty_tpl = tmp_path / "empty-git-template"
    empty_tpl.mkdir()
    monkeypatch.setenv("GIT_TEMPLATE_DIR", str(empty_tpl))
    _repo_root, project, base_sha = _merge_base_fixture(tmp_path, layout)
    own_dir, opp_dir = ("rtl", "tb") if category == "rtl" else ("tb", "rtl")
    own_mod = f"{own_dir}/{'dut' if category == 'rtl' else 'tb'}.sv"
    own_add = f"{own_dir}/added.sv"
    own_del = f"{own_dir}/deleted.sv"
    opp_mod = f"{opp_dir}/{'tb' if category == 'rtl' else 'dut'}.sv"
    params = AgentCallParams(prompt="review", model="test", cwd=project)
    mb = MergeBaseSnapshot(source_root=project, commit=base_sha, paths=(own_mod, own_add, own_del))

    with isolated_agent_workspace(
        params, "read_only", category, scope=(own_mod, own_add), merge_base=mb
    ) as (isolated, snapshot):
        assert snapshot is not None
        cwd = Path(isolated.cwd)
        base_dir = cwd / MERGE_BASE_DIR_NAME
        assert (cwd / own_mod).read_text(encoding="utf-8") == f"// {category} v2\n"
        assert not (cwd / own_del).exists()
        assert not (cwd / opp_mod).exists()
        for rel, expected in (
            (own_mod, f"// {category} v1\n"),
            (own_del, f"// {category} deleted v1\n"),
        ):
            copied = base_dir / rel
            assert copied.read_text(encoding="utf-8") == expected
            assert (stat.S_IMODE(copied.stat().st_mode) & stat.S_IWRITE) == 0
        assert not (base_dir / own_add).exists()
        assert not (base_dir / opp_mod).exists()
        assert (
            subprocess.run(
                ["git", "rev-parse", "--verify", f"{base_sha}^{{commit}}"],
                cwd=cwd,
                capture_output=True,
                check=False,
                timeout=SUBPROCESS_TIMEOUT_S,
            ).returncode
            != 0
        )
        assert (
            subprocess.run(
                ["git", "show", f"{base_sha}:./{own_mod}"],
                cwd=cwd,
                capture_output=True,
                check=False,
                timeout=SUBPROCESS_TIMEOUT_S,
            ).returncode
            != 0
        )
        status = subprocess.check_output(
            ["git", "status", "--porcelain"], cwd=cwd, text=True, timeout=SUBPROCESS_TIMEOUT_S
        )
        assert status == ""
        snapshot_root = snapshot.snapshot_root

    assert not snapshot_root.exists()


@pytest.mark.parametrize(
    ("bad_path", "pattern"),
    [
        ("tb/tb.sv", "opposite-category"),
        ("rtl/undeclared.sv", "not authorized"),
        ("../escape.sv", "escapes Project Root"),
        (".", "escapes Project Root"),
        ("", "escapes Project Root"),
        ("rtl/a\x00.sv", "escapes Project Root"),
        ("/etc/passwd", "escapes Project Root"),
        ("C:rtl/dut.sv", "escapes Project Root"),
        ("excluded/secret.sv", "excluded"),
    ],
)
def test_merge_base_snapshot_rejects_unauthorized_and_escaping_paths(
    tmp_path: Path, bad_path: str, pattern: str
) -> None:
    from booley.specialists.specialist_workspace import MergeBaseSnapshot

    repo = _repo(tmp_path)
    for rel in ("rtl/dut.sv", "rtl/undeclared.sv", "tb/tb.sv", "excluded/secret.sv"):
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(f"// {rel}\n", encoding="utf-8", newline="\n")
    _write_merge_base_core(repo, ["rtl/dut.sv", "excluded/secret.sv"], ["tb/tb.sv"])
    base_sha = _commit_snapshot_repo(repo, "base")
    params = AgentCallParams(prompt="review", model="test", cwd=repo)
    mb = MergeBaseSnapshot(source_root=repo, commit=base_sha, paths=(bad_path,))

    with (
        pytest.raises(ValueError, match=pattern),
        isolated_agent_workspace(
            params,
            "read_only",
            "rtl",
            scope=("rtl/dut.sv",),
            excluded_roots=(repo / "excluded",),
            merge_base=mb,
        ),
    ):
        pytest.fail(f"unauthorized merge-base path {bad_path!r} was not rejected")


def test_merge_base_snapshot_skips_git_symlink_and_rejects_existing_base_dir(
    tmp_path: Path,
) -> None:
    from booley.specialists.specialist_workspace import MERGE_BASE_DIR_NAME, MergeBaseSnapshot

    repo = _repo(tmp_path)
    (repo / "rtl").mkdir()
    (repo / "rtl/dut.sv").write_text("// dut v1\n", encoding="utf-8", newline="\n")
    _write_merge_base_core(repo, ["rtl/dut.sv", "rtl/link.sv"], [])
    _git(["add", "--all"], repo)
    link_blob = (
        subprocess.check_output(
            ["git", "hash-object", "-w", "--stdin"],
            cwd=repo,
            input=b"dut.sv",
            timeout=SUBPROCESS_TIMEOUT_S,
        )
        .decode("ascii")
        .strip()
    )
    _git(["update-index", "--add", "--cacheinfo", f"120000,{link_blob},rtl/link.sv"], repo)
    base_sha = _commit_snapshot_repo(repo, "base-with-symlink")
    (repo / "rtl/dut.sv").write_text("// dut v2\n", encoding="utf-8", newline="\n")
    (repo / "rtl/link.sv").write_text("// regular v2\n", encoding="utf-8", newline="\n")
    _commit_snapshot_repo(repo, "feature")

    params = AgentCallParams(prompt="review", model="test", cwd=repo)
    mb = MergeBaseSnapshot(source_root=repo, commit=base_sha, paths=("rtl/dut.sv", "rtl/link.sv"))
    with isolated_agent_workspace(
        params, "read_only", "rtl", scope=("rtl/dut.sv", "rtl/link.sv"), merge_base=mb
    ) as (isolated, _snapshot):
        base_dir = Path(isolated.cwd) / MERGE_BASE_DIR_NAME
        assert (base_dir / "rtl/dut.sv").read_text(encoding="utf-8") == "// dut v1\n"
        assert not (base_dir / "rtl/link.sv").exists()

    (repo / MERGE_BASE_DIR_NAME).write_text("occupied\n", encoding="utf-8", newline="\n")
    with (
        pytest.raises(ValueError, match="already exists"),
        isolated_agent_workspace(params, "read_only", "rtl", scope=("rtl/dut.sv",), merge_base=mb),
    ):
        pytest.fail("pre-existing .booley-merge-base entry was not rejected")


def _assert_reviewer_base_snapshot(params: AgentCallParams, base_sha: str) -> None:
    cwd = Path(params.cwd)
    base_dut = cwd / ".booley-merge-base" / "rtl" / "dut.sv"
    assert base_dut.is_file()
    assert (stat.S_IMODE(base_dut.stat().st_mode) & stat.S_IWRITE) == 0
    assert "// v1" in base_dut.read_text(encoding="utf-8")
    assert "// v2" in (cwd / "rtl" / "dut.sv").read_text(encoding="utf-8")
    for absent in (
        ".booley-merge-base/rtl/added.sv",
        "rtl/deleted.sv",
        ".booley-merge-base/rtl/deleted.sv",
        "tb/tb.sv",
        ".booley-merge-base/tb/tb.sv",
    ):
        assert not (cwd / absent).exists(), absent
    assert (
        subprocess.run(
            ["git", "rev-parse", "--verify", f"{base_sha}^{{commit}}"],
            cwd=cwd,
            capture_output=True,
            check=False,
            timeout=SUBPROCESS_TIMEOUT_S,
        ).returncode
        != 0
    )
    assert "single-commit synthetic snapshot without Git history" in params.prompt
    assert "git diff" in params.prompt and "git show" in params.prompt
    assert ".booley-merge-base/<path>" in params.prompt


def test_reviewer_base_materializes_read_only_merge_base_copies_in_snapshot(
    tmp_path: Path, agent: ScriptedAgent
) -> None:
    repo = _repo(tmp_path)
    for rel, text in (
        ("rtl/dut.sv", "module dut;\n  // v1\nendmodule\n"),
        ("rtl/deleted.sv", "module deleted;\nendmodule\n"),
        ("tb/tb.sv", "module tb;\n  // tb v1\nendmodule\n"),
    ):
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text, encoding="utf-8", newline="\n")
    _write_merge_base_core(repo, ["rtl/dut.sv", "rtl/deleted.sv"], ["tb/tb.sv"])
    base_sha = _commit_snapshot_repo(repo, "base")
    _git(["branch", "-M", "main"], repo)
    _git(["checkout", "-q", "-b", "feature"], repo)
    (repo / "rtl/dut.sv").write_text(
        "module dut;\n  // v2\nendmodule\n", encoding="utf-8", newline="\n"
    )
    (repo / "rtl/added.sv").write_text(
        "module added;\nendmodule\n", encoding="utf-8", newline="\n"
    )
    (repo / "rtl/deleted.sv").unlink()
    (repo / "tb/tb.sv").write_text(
        "module tb;\n  // tb v2\nendmodule\n", encoding="utf-8", newline="\n"
    )
    _write_merge_base_core(repo, ["rtl/dut.sv", "rtl/added.sv"], ["tb/tb.sv"])
    _commit_snapshot_repo(repo, "feature")

    scripts: dict[str, Any] = {}
    problems: list[AssertionError] = []

    def inside_the_call(params: AgentCallParams) -> None:
        try:
            _assert_reviewer_base_snapshot(params, base_sha)
        except AssertionError as exc:
            problems.append(exc)
        scripts[guide_of(params)] = {
            "issues": [
                {
                    **issue(file="rtl/dut.sv", line=2, summary="live finding"),
                    "origin": "introduced",
                },
                {
                    **issue(
                        file=".booley-merge-base/rtl/dut.sv", line=2, summary="base copy finding"
                    ),
                    "origin": "introduced",
                },
            ]
        }

    agent.on_call = inside_the_call
    agent.answer(scripts)
    result, _ = run_review(
        _review_argv(repo, "rtl", "bugs", "rtl/dut.sv,rtl/added.sv", "--base", "main")
    )

    assert agent.calls, result.report_text
    assert not problems, problems[0]
    assert result.exit_code == 0, result.report_text
    assert [row["summary"] for row in result.detail["issue_list"]] == ["live finding"]
    assert result.detail["filtered"]
    assert all(row["reason"] == "source_scope" for row in result.detail["filtered"])
