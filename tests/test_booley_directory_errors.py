"""Directory authority refusals retain accurate ownership and recovery diagnostics."""

from __future__ import annotations

import os
import subprocess
import sys

import pytest

from booley.audit.diagnostic_results import Findings
from booley.core.booley_layout import BooleyLayoutError
from booley.core.host_shell import quote_arg
from booley.eda.provisioning.authority import AuthorityError, grant_project_identity
from booley.harness import init_cmd
from booley.harness.setup import guidance_links, readiness
from booley.harness.setup.common import InitContext
from booley.projects import inventory
from booley.runtime.worktrees import prepare_worktree
from tests.booley_checkouts_support import commit_all, init_repo, isolate_git
from tests.harness.doctor_environment_support import patch_doctor_environment
from tests.harness.doctor_host_support import answer_doctor_commands
from tests.harness.doctor_run_support import run_doctor, write_project
from tests.harness.init_agent_support import empty_host, seed_init, stub_host_images
from tests.project_runtime_git_support import git
from tests.test_guidance_links import _make_project


def test_authority_refuses_unavailable_project_root(tmp_path):
    missing = tmp_path / "missing"
    with pytest.raises(AuthorityError, match="Project Root is unavailable") as failure:
        grant_project_identity(missing)
    assert str(missing) in str(failure.value)
    assert not missing.exists()


def test_doctor_outside_git_names_the_rtl_repository(tmp_path, monkeypatch):
    patch_doctor_environment(monkeypatch, tmp_path, write_project(tmp_path))
    outside_git = subprocess.CompletedProcess([], 128, "", "fatal: not a git repository")
    answer_doctor_commands(
        monkeypatch,
        lambda argv, _env: (
            outside_git if argv[1:3] == ["rev-parse", "--is-inside-work-tree"] else None
        ),
    )

    findings = run_doctor(tmp_path).findings

    git_rows = [(f.severity.value, f.message, f.fix) for f in findings if "git" in f.message]
    assert ("fail", "not inside a git work tree", "run doctor from the RTL repository") in git_rows
    assert "git repository detected" not in [message for _s, message, _f in git_rows]


def test_missing_booley_directory_prevents_agent_selection_write(tmp_path, monkeypatch, capsys):
    root = tmp_path / "project"
    root.mkdir()
    empty_host(tmp_path, monkeypatch)
    stub_host_images(monkeypatch)

    assert seed_init(root, auth="api_key") == 2

    out = capsys.readouterr().out
    assert "cannot persist agent selection: Booley Directory is missing" in out
    assert "agent_config — Booley Directory missing" in out
    assert not (root / ".booley").exists()


def test_inventory_failure_retains_actionable_retry(tmp_path, capsys):
    root = tmp_path / "it's a root"  # not initialized, so the inventory refuses it
    root.mkdir()
    ctx = InitContext(project_root=root)
    # private: `booley init` runs this step only after every earlier step succeeded,
    # including Sandbox Issuance, which a test host passes only by patching that step.
    init_cmd._step_project_inventory(ctx)
    assert ctx.results[-1].status == "err"
    assert f"booley projects discover {quote_arg(str(root))}" in ctx.results[-1].detail
    assert "could not remember Project Root" in capsys.readouterr().out


def test_interactive_init_banner_names_selected_project_root(tmp_path, monkeypatch, capsys):
    root = tmp_path / "project"
    root.mkdir()
    empty_host(tmp_path, monkeypatch)
    stub_host_images(monkeypatch)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)

    seed_init(root)

    assert f"Project Root  : {root}" in capsys.readouterr().out


def test_guidance_rejects_another_project_roots_plan_before_writing(tmp_path):
    first, directory, _canon = _make_project(tmp_path / "first")
    second, second_directory, second_canon = _make_project(tmp_path / "second")
    plan = guidance_links.plan_guidance_links(first, directory)
    original = second_canon.read_bytes()
    with pytest.raises(ValueError, match="different Project Root"):
        guidance_links.ensure_guidance_links(second, second_directory, plan=plan)
    assert second_canon.read_bytes() == original
    assert not (second / "AGENTS.md").exists()


def test_configuration_validation_reports_disappeared_directory(tmp_path):
    missing = tmp_path / ".booley"
    findings = Findings()
    # private: Doctor reads booley.toml from this directory first, so only a directory
    # removed mid-run reaches this refusal.
    assert not readiness._validate_booley_toml({}, missing, findings)
    failures = findings.report().findings
    assert any(
        "Booley Directory missing" in finding.message and finding.fix == "booley init"
        for finding in failures
    )


def test_forget_unremembered_project_preserves_inventory(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    project = tmp_path / "project"
    project.mkdir()
    before = inventory.project_inventory()
    with pytest.raises(inventory.ProjectInventoryError, match="Project Root is not remembered"):
        inventory.forget_project(project)
    assert inventory.project_inventory() == before


@pytest.fixture
def linked_versioned_worktree(tmp_path, monkeypatch):
    """A linked worktree of a Project whose Booley Directory is its own repository."""
    isolate_git(tmp_path, monkeypatch)
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    root = tmp_path / "project"
    init_repo(root)
    (root / "rtl.v").write_bytes(b"module m; endmodule\n")
    commit_all(root)
    source = root / ".booley"
    init_repo(source)
    (source / "config").mkdir(parents=True, exist_ok=True)
    (source / "config" / "booley.toml").write_bytes(b"")
    commit_all(source)
    linked = tmp_path / "p1"
    git(root, "worktree", "add", "-q", "-b", "p1", str(linked), "HEAD")
    return linked, source


@pytest.mark.parametrize("metadata", ["git-dir", "git-file"])
def test_prepare_worktree_keeps_an_existing_booley_directory_with_its_own_git(
    linked_versioned_worktree, metadata
):
    linked, source = linked_versioned_worktree
    nested = linked / ".booley"
    marker = nested / ".git" / "keep" if metadata == "git-dir" else nested / ".git"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_bytes(b"gitdir: keep\n")
    refs = git(source, "for-each-ref")

    prepared = prepare_worktree(linked)

    assert prepared is not None and not prepared.booley_dir.created
    assert marker.read_bytes() == b"gitdir: keep\n"
    assert git(source, "for-each-ref") == refs


@pytest.mark.skipif(os.name == "nt", reason="directory symlink requires host privilege")
def test_prepare_worktree_refuses_an_escaping_directory_symlink(
    tmp_path, linked_versioned_worktree
):
    linked, _source = linked_versioned_worktree
    outside = tmp_path / "outside"
    outside.mkdir()
    (linked / ".booley").symlink_to(outside, target_is_directory=True)
    with pytest.raises(BooleyLayoutError, match="is a symlink"):
        prepare_worktree(linked)
    assert outside.is_dir()
