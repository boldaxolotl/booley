"""Project discovery distinguishes the checkout from its data repositories."""

import os
from pathlib import Path

import pytest
from tests.conftest import symlink_or_skip
from tests.subprocess_budget import run_bounded_child


def _git(*args: str) -> None:
    """Run ``git`` with *args*, failing the test if it stalls or exits non-zero."""
    run_bounded_child(["git", *args], check=True)


@pytest.fixture(autouse=True)
def _no_ambient_selection(monkeypatch):
    for name in ("RTL_PROJECT_ROOT", "BOOLEY_DIR", "BOOLEY_CONTAINER", "BOOLEY_PROJECT_DIR"):
        monkeypatch.delenv(name, raising=False)


def _sandbox(monkeypatch, work, data):
    """Describe a Sandbox mounting checkout *work* and Project data *data*."""
    from booley.runtime import project_discovery as discovery

    monkeypatch.setattr(discovery, "WORK_DIR", str(work))
    monkeypatch.setattr(discovery, "BOOLEY_DIR_TARGET", str(data))
    monkeypatch.setenv("BOOLEY_CONTAINER", "1")


def test_all_checkout_local_data_selections(tmp_path, monkeypatch):
    from booley.runtime.project_discovery import discover_project_root

    outer = tmp_path / "checkout"
    data = outer / ".booley"
    data.mkdir(parents=True)
    for root in (outer, data):
        _git("init", str(root))
    child = data / "child"
    child.mkdir()
    assert discover_project_root(child) == outer
    monkeypatch.chdir(data)
    assert discover_project_root() == outer


def test_unrelated_nested_checkout_keeps_identity(tmp_path, monkeypatch):
    from booley.runtime.project_discovery import discover_project_root

    nested = tmp_path / "nested"
    nested.mkdir()
    for root in (tmp_path, nested):
        _git("init", str(root))
    assert discover_project_root(nested) == nested


@pytest.mark.parametrize("explicit", [False, True])
def test_ticket_design_worktree_inside_data_keeps_checkout(tmp_path, monkeypatch, explicit):
    from booley.runtime.project_discovery import discover_project_root

    outer = tmp_path / "checkout"
    data = outer / ".booley"
    data.mkdir(parents=True)
    _git("init", str(outer))
    _git(
        "-C",
        str(outer),
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.com",
        "commit",
        "--allow-empty",
        "-m",
        "initial",
    )
    worktree = data / "worktrees/ticket"
    _git("-C", str(outer), "worktree", "add", "--detach", str(worktree))
    snapshot = worktree / ".booley"
    snapshot.mkdir()
    _git("init", str(snapshot))
    monkeypatch.setenv("BOOLEY_DIR", str(data))
    if explicit:
        monkeypatch.setenv("RTL_PROJECT_ROOT", str(worktree))
    assert discover_project_root(worktree) == worktree
    assert discover_project_root(snapshot) == worktree
    if explicit:
        assert discover_project_root(data) == worktree


def test_detached_data_refuses_and_explicit_outer_disambiguates(tmp_path, monkeypatch):
    from booley.runtime.project_discovery import ProjectRootDiscoveryError, discover_project_root

    data = tmp_path / "data"
    outer = tmp_path / "checkout"
    data.mkdir()
    outer.mkdir()
    monkeypatch.setenv("BOOLEY_DIR", str(data))
    with pytest.raises(ProjectRootDiscoveryError, match="run from the Project Root"):
        discover_project_root(data)
    monkeypatch.setenv("RTL_PROJECT_ROOT", str(data))
    with pytest.raises(ProjectRootDiscoveryError):
        discover_project_root(data)
    monkeypatch.setenv("RTL_PROJECT_ROOT", str(outer))
    assert discover_project_root(data) == outer


def test_empty_git_marker_and_fallback_priority(tmp_path, monkeypatch):
    from booley.runtime.shared_infra import resolve_project_root

    (tmp_path / ".git").mkdir()
    monkeypatch.chdir(tmp_path)
    fallback = tmp_path / "fallback"
    assert resolve_project_root(fallback) == fallback
    monkeypatch.setenv("RTL_PROJECT_ROOT", str(tmp_path / "explicit"))
    assert resolve_project_root(fallback) == tmp_path / "explicit"


def test_linked_git_marker_and_symlink_data(tmp_path, monkeypatch):
    from booley.runtime.project_discovery import discover_project_root

    outer = tmp_path / "checkout"
    data = outer / ".booley"
    data.mkdir(parents=True)
    (outer / ".git").write_text("gitdir: /unused/metadata\n")
    alias = tmp_path / "alias"
    alias.symlink_to(data, target_is_directory=True)
    assert discover_project_root(alias) == outer


@pytest.mark.parametrize("retired", [False, True])
@pytest.mark.parametrize("stale_data", [False, True])
def test_source_stale_data_refuses_goal_but_feedback_routes(
    tmp_path, monkeypatch, stale_data, retired
):
    # `booley goal`/`feedback` run their whole command after selecting, so the CLI
    # cannot isolate this selection rule.
    from booley.harness.booley import _command_project_root
    from booley.runtime.project_discovery import ProjectRootDiscoveryError

    data = tmp_path / ".booley"
    data.mkdir()
    (tmp_path / "pyproject.toml").write_text("[tool.booley]\nsource_checkout = true\n")
    _git("init", str(tmp_path))
    monkeypatch.chdir(data if stale_data else tmp_path)
    if retired:
        monkeypatch.setenv("BOOLEY_PROJECT_DIR", "")
    if stale_data:
        with pytest.raises(ProjectRootDiscoveryError):
            _command_project_root("goal")
    else:
        assert _command_project_root("goal") == tmp_path
    assert _command_project_root("feedback") == tmp_path


@pytest.mark.parametrize("selection", ["cwd", "start", "explicit"])
def test_checkout_owned_external_symlink_data_resolves_logical_parent(
    tmp_path, monkeypatch, selection
):
    from booley.runtime.project_discovery import ProjectRootDiscoveryError, discover_project_root

    outer = tmp_path / "checkout"
    data = tmp_path / "external-data"
    outer.mkdir()
    data.mkdir()
    alias = outer / ".booley"
    symlink_or_skip(alias, data, target_is_directory=True)
    for root in (outer, data):
        _git("init", str(root))
    if selection == "explicit":
        monkeypatch.setenv("RTL_PROJECT_ROOT", str(alias))
        with pytest.raises(ProjectRootDiscoveryError, match="run from the Project Root"):
            discover_project_root(outer)
        return
    monkeypatch.chdir(data)
    monkeypatch.setenv("PWD", str(alias))
    assert discover_project_root(alias if selection == "start" else None) == outer


def test_malformed_project_selection_does_not_crash_discovery(tmp_path, monkeypatch):
    from booley.runtime.project_discovery import discover_project_root

    _git("init", str(tmp_path))
    (tmp_path / "booley.toml").write_text('project = "invalid"')
    assert discover_project_root(tmp_path) == tmp_path


@pytest.mark.parametrize("owned", [True, False])
def test_sandbox_requires_checkout_local_ownership(tmp_path, monkeypatch, owned):
    from booley.runtime import project_discovery as discovery

    outer = tmp_path / "checkout"
    data = outer / ".booley" if owned else tmp_path / "data"
    outer.mkdir()
    data.mkdir()
    _git("init", str(outer))
    _sandbox(monkeypatch, outer, data)
    monkeypatch.setenv("BOOLEY_DIR", str(data))
    if owned:
        assert discovery.discover_project_root(data) == outer
    else:
        with pytest.raises(discovery.ProjectRootDiscoveryError):
            discovery.discover_project_root(data)


def test_session_owner_keeps_source_checkout_rejection(tmp_path, monkeypatch):
    from tests.harness.test_session_runtime import _linked_project

    from booley.core.checkout_role import SourceCheckoutProjectError
    from booley.runtime.project_discovery import discover_session_context

    root, linked = _linked_project(tmp_path, monkeypatch)
    (root / "pyproject.toml").write_text("[tool.booley]\nsource_checkout = true\n")
    with pytest.raises(SourceCheckoutProjectError):
        discover_session_context(linked)


@pytest.mark.parametrize("admin", ["separate", "relative"])
def test_session_owner_git_administration(tmp_path, monkeypatch, admin):
    from tests.harness.test_session_runtime import _linked_project, _replace_file

    from booley.runtime.project_discovery import (
        ProjectRootDiscoveryError,
        discover_session_context,
    )

    root, linked = _linked_project(tmp_path, monkeypatch, external=True)
    if admin == "separate":
        # A separate Git directory has no owning checkout to adopt.
        _git("init", "--separate-git-dir", str(tmp_path / "administration"), str(root))
        _git("-C", str(root), "worktree", "repair", str(linked))
        with pytest.raises(ProjectRootDiscoveryError, match="run from the Project Root"):
            discover_session_context(linked)
        return
    pointer = Path((linked / ".git").read_text().removeprefix("gitdir:").strip())
    (pointer / "commondir").write_text("../..\n")
    _replace_file(linked / ".git", "gitdir: " + os.path.relpath(pointer, linked) + "\n")
    context = discover_session_context(linked)
    assert context.project_root == root
    assert context.cwd is None


@pytest.mark.skipif(os.name == "nt", reason="directory symlink requires privilege")
def test_unpinned_linked_ancestor_does_not_block_nested_discovery(tmp_path, monkeypatch):
    from booley.runtime.project_discovery import discover_project_root

    outer = tmp_path / "outer"
    inner = outer / "inner"
    inner.mkdir(parents=True)
    external = tmp_path / "external"
    external.mkdir()
    (external / "booley.toml").write_text("[project]\n", encoding="utf-8")
    (outer / ".booley").symlink_to(external, target_is_directory=True)
    (inner / ".booley").mkdir()
    for root in (outer, inner):
        _git("init", str(root))

    assert discover_project_root(inner) == inner


def test_retired_project_dir_ancestor_does_not_block_nested_discovery(tmp_path):
    from booley.runtime.project_discovery import discover_project_root

    outer = tmp_path / "outer"
    inner = outer / "inner"
    (inner / ".booley").mkdir(parents=True)
    (outer / "booley.toml").write_bytes(b'[project]\ndir = "state"\n')
    for root in (outer, inner):
        _git("init", str(root))

    assert discover_project_root(inner) == inner


def test_discover_project_root_inside_booley_dir_propagates_project_dir_refusal(tmp_path):
    from booley.core.booley_layout import BooleyLayoutError
    from booley.runtime.project_discovery import discover_project_root

    outer = tmp_path / "outer"
    (outer / ".booley").mkdir(parents=True)
    toml_path = outer / "booley.toml"
    toml_path.write_bytes(b'[project]\ndir = "state"\n')
    _git("init", str(outer))

    with pytest.raises(BooleyLayoutError) as exc_info:
        discover_project_root(outer / ".booley")
    message = str(exc_info.value)
    assert "[project].dir" in message
    assert str(toml_path.resolve()) in message
    assert ".booley" in message
    assert "delete the key" in message
