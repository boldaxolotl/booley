"""Tests for `booley init` git-side steps: worktree policies, line endings, and guidance links."""

from __future__ import annotations

import os
import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from booley.core.booley_dir import BooleyPaths, init_booley_dir_scope
from booley.harness import init_cmd
from booley.harness.setup import git_repo_policy, line_endings
from booley.harness.setup.common import InitContext, StepResult
from booley.harness.setup.git_repo_policy import (
    WORKTREE_PRUNE_KEY,
    WORKTREE_PRUNE_VALUE,
    WORKTREE_RELATIVE_KEY,
    read_worktree_prune_expire,
)
from booley.harness.setup.guidance_links import plan_guidance_links
from booley.harness.setup.line_endings import (
    AutocrlfSetting,
    LineEndingMode,
    LineEndingRefusalReason,
    LineEndingReport,
    LineEndingRepository,
    LineEndingStatus,
    RepositoryLineEndingReport,
    discover_line_ending_repositories,
    read_autocrlf_setting,
    reconcile_project_line_endings,
    sample_worktree_cleanliness,
)
from booley.harness.setup.line_endings import LineEndingActionKind as ActionKind
from booley.harness.setup.line_endings import LineEndingActionResult as ActionResult
from booley.harness.setup.line_endings import LineEndingActionState as ActionState
from booley.harness.setup.line_endings import LineEndingObservation as Observation
from booley.harness.setup.line_endings import LineEndingObservationCode as ObservationCode
from booley.runtime.init_plan import InitPlan
from tests.conftest import symlink_or_skip
from tests.subprocess_budget import run_bounded_child

pytestmark = pytest.mark.usefixtures("isolated_git_attributes")


def _git_init(root: Path) -> None:
    run_bounded_child(["git", "init", "-q", str(root)], check=True)


def _ctx(root: Path, *, check_only: bool = False, fix_line_endings: bool = False) -> InitContext:
    return InitContext(
        project_root=root,
        check_only=check_only,
        fix_line_endings=fix_line_endings,
        interactive=False,
    )


def _run_git(root: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    """Run one bounded Git command for integration tests."""
    return run_bounded_child(["git", "-C", str(root), *args], check=check)


def _policy_project(root: Path, *, data_repository: bool = True) -> Path:
    """Initialize *root* as a Git repository with a `.booley` directory; return that directory."""
    _git_init(root)
    data = root / ".booley"
    data.mkdir()
    if data_repository:
        _git_init(data)
    return data


def _initialize(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    check_only: bool = False,
    host: tuple[int, int, int] | None = (2, 53, 0),
    sandbox: tuple[int, int, int] | None = (2, 53, 0),
    guidance_plan: InitPlan | None = None,
    line_ending_baseline: Mapping[Path, bool | None] | None = None,
) -> dict[str, StepResult]:
    """Run one Project Initialization and return its step results by name."""
    # Private seam: the host Git version is the real `git --version`; no Project
    # Initialization input sets it.
    monkeypatch.setattr(git_repo_policy, "_host_git_version", lambda: host)
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    ctx = InitContext(
        project_root=root, check_only=check_only, interactive=False, show_step_banners=False
    )
    request = init_cmd.ProjectInitialization(
        init_cmd.AgentSelection({"claude": "subscription", "codex": "subscription"}),
        root / ".booley" / "config" / "booley.toml",
        lambda: init_cmd.ProjectFacts(sandbox),
        reconcile_interactive_files=False,
        guidance_plan=guidance_plan,
        line_ending_baseline=line_ending_baseline,
    )
    with init_booley_dir_scope(root):
        init_cmd.initialize_project(ctx, request)
    return {result.name: result for result in ctx.results}


@pytest.mark.parametrize(
    ("before", "status"), [(None, "ok"), ("3.months.ago", "ok"), (WORKTREE_PRUNE_VALUE, "current")]
)
def test_prune_guard_disables_pruning_only_in_the_project_repository(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, before: str | None, status: str
):
    data = _policy_project(tmp_path)
    if before is not None:
        _run_git(tmp_path, "config", WORKTREE_PRUNE_KEY, before)

    results = _initialize(tmp_path, monkeypatch)

    assert results["worktree_prune_guard"].status == status
    assert read_worktree_prune_expire(tmp_path) == WORKTREE_PRUNE_VALUE
    assert read_worktree_prune_expire(data) is None


def test_check_only_reports_worktree_policies_without_writing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    data = _policy_project(tmp_path)

    results = _initialize(tmp_path, monkeypatch, check_only=True)

    assert results["worktree_prune_guard"].detail == "would set"
    assert results["worktree_link_policy"].detail == "would set true"
    for repository in (tmp_path, data):
        assert read_worktree_prune_expire(repository) is None
        assert git_repo_policy.read_local_config(repository, WORKTREE_RELATIVE_KEY) is None


def test_prune_guard_skips_a_project_root_outside_git(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    (tmp_path / ".booley").mkdir()

    results = _initialize(tmp_path, monkeypatch)

    prune = results["worktree_prune_guard"]
    assert (prune.status, prune.detail) == ("skip", "not a git repo")


@pytest.mark.parametrize(
    ("host", "sandbox", "relative", "status", "detail"),
    [
        ((2, 48, 0), (2, 53, 0), "true", "ok", "relative links enabled"),
        ((2, 53, 0), (2, 47, 9), "false", "warn", "absolute-link fallback"),
        ((2, 53, 0), None, "false", "warn", "absolute-link fallback"),
    ],
)
def test_link_policy_follows_the_older_git(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    host: tuple[int, int, int],
    sandbox: tuple[int, int, int] | None,
    relative: str,
    status: str,
    detail: str,
):
    data = _policy_project(tmp_path)

    results = _initialize(tmp_path, monkeypatch, host=host, sandbox=sandbox)

    link = results["worktree_link_policy"]
    assert (link.status, link.detail) == (status, detail)
    assert git_repo_policy.read_local_config(tmp_path, WORKTREE_RELATIVE_KEY) == relative
    assert git_repo_policy.read_local_config(data, WORKTREE_RELATIVE_KEY) is None


def test_link_policy_keeps_relative_worktrees_after_a_git_downgrade(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _policy_project(tmp_path, data_repository=False)
    _run_git(tmp_path, "config", "core.repositoryFormatVersion", "1")
    _run_git(tmp_path, "config", "extensions.relativeWorktrees", "true")
    _run_git(tmp_path, "config", WORKTREE_RELATIVE_KEY, "true")

    results = _initialize(tmp_path, monkeypatch, host=(2, 47, 9))

    link = results["worktree_link_policy"]
    assert (link.status, link.detail) == ("warn", "incompatible Git downgrade")
    assert git_repo_policy.read_local_config(tmp_path, WORKTREE_RELATIVE_KEY) == "true"


def test_config_write_failure_is_reported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _policy_project(tmp_path, data_repository=False)
    # Git refuses to write a locked config.
    (tmp_path / ".git" / "config.lock").write_bytes(b"")

    results = _initialize(tmp_path, monkeypatch)

    assert results["worktree_prune_guard"].detail == "git config failed"
    assert results["worktree_link_policy"].detail == "git config failed"
    assert git_repo_policy.read_local_config(tmp_path, WORKTREE_RELATIVE_KEY) is None


@pytest.mark.parametrize("project_data", ["custom", "missing", "leftover"])
def test_policy_repositories_follow_the_resolved_booley_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, project_data: str
):
    _git_init(tmp_path)
    custom = tmp_path / "state"
    custom.mkdir()
    _git_init(custom)
    if project_data == "leftover":
        _git_init(tmp_path / ".booley")

    if project_data == "custom":
        monkeypatch.setenv("BOOLEY_DIR", str(custom))
    else:
        monkeypatch.delenv("BOOLEY_DIR", raising=False)
        monkeypatch.chdir(tmp_path)

    repositories = git_repo_policy.worktree_policy_repositories(tmp_path)

    assert repositories == ((tmp_path, custom) if project_data == "custom" else (tmp_path,))


# Private seam: Git failing to start (OSError) cannot be staged per call; a Project
# Initialization runs Git in every step.
def test_git_probe_errors_are_bounded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(
        git_repo_policy.subprocess,
        "run",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("unavailable")),
    )

    assert git_repo_policy.read_local_config(tmp_path, WORKTREE_RELATIVE_KEY) is None
    assert git_repo_policy._host_git_version() is None
    assert git_repo_policy._set_local_config(tmp_path, "true") == "unavailable"


# Private seam: a rollback write failing after its forward write succeeded needs a
# per-call failure; real Git takes the same config lock for both.
def test_rollback_failure_is_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    root, data = tmp_path / "root", tmp_path / "data"
    _policy_project(root, data_repository=False)
    _git_init(data)
    original = git_repo_policy._set_local_config
    calls: list[tuple[Path, str | None]] = []

    def fail_second_and_rollback(repository: Path, value: str | None) -> str | None:
        calls.append((repository.resolve(), value))
        if repository.resolve() == data.resolve():
            return "write failed"
        if repository.resolve() == root.resolve() and value is None:
            return "rollback failed"
        return original(repository, value)

    monkeypatch.setattr(git_repo_policy, "_set_local_config", fail_second_and_rollback)
    ctx = _ctx(root)

    git_repo_policy._step_worktree_link_policy(
        ctx, host_git_version=(2, 53, 0), sandbox_git_version=(2, 53, 0), booley_dir=data
    )

    assert ctx.results[-1].detail == "git config failed"
    assert calls == [(root.resolve(), "true"), (data.resolve(), "true"), (root.resolve(), None)]
    assert f"rollback {root}: rollback failed" in capsys.readouterr().out


LF = b"module a;\nendmodule\n"
CRLF = b"module a;\r\nendmodule\r\n"
GUIDANCE = b"guidance\n"
_NEEDS_HARDLINKS = pytest.mark.skipif(not hasattr(os, "link"), reason="hard links unavailable")


def _repo(
    root: Path,
    autocrlf: str | None = "true",
    files: dict[str, bytes] | None = None,
    *,
    crlf: tuple[str, ...] = (),
) -> Path:
    """Create a repository with *files* committed; Git itself checks the *crlf* names out.

    A hand-written CRLF file leaves a stale stat cache, so `git status` would report it
    modified, which a real CRLF checkout does not; delete and `checkout --` instead.
    """
    root.mkdir(parents=True, exist_ok=True)
    _git_init(root)
    if autocrlf is not None:
        _run_git(root, "config", "core.autocrlf", autocrlf)
    for name, data in (files or {}).items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_bytes(data)
        _run_git(root, "add", "-f", name)
    if files:
        _run_git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "seed")
    for name in crlf:
        (root / name).unlink()
        _run_git(root, "checkout", "--", name)
    return root


def _tracked_clean(root: Path) -> bool:
    status = _run_git(root, "status", "--porcelain", "--untracked-files=no").stdout
    return (
        status == "" and _run_git(root, "diff", "--cached", "--quiet", check=False).returncode == 0
    )


def _init(root: Path, monkeypatch: pytest.MonkeyPatch, **kwargs: Any) -> dict[str, StepResult]:
    """Run Project Initialization with a Booley Directory present."""
    (root / ".booley" / "config").mkdir(parents=True, exist_ok=True)
    return _initialize(root, monkeypatch, **kwargs)


def _guidance_project(root: Path) -> Path:
    """Project whose CRLF canonical guidance carries Booley's root hardlinks."""
    _repo(root, "true", {".booley/config/AGENTS.md": GUIDANCE}, crlf=(".booley/config/AGENTS.md",))
    data = root / ".booley"
    for name in ("AGENTS.md", "CLAUDE.md"):
        os.link(data / "config" / "AGENTS.md", root / name)
    return data


def _initialize_with_report(
    root: Path, monkeypatch: pytest.MonkeyPatch, report: LineEndingReport
) -> dict[str, StepResult]:
    """Run Project Initialization with the line-ending reconciliation returning *report*."""
    monkeypatch.setattr(
        git_repo_policy, "reconcile_project_line_endings", lambda *_a, **_k: report
    )
    return _init(root, monkeypatch)


@pytest.mark.parametrize(
    ("autocrlf", "files", "crlf"),
    [
        pytest.param("false", {"a.v": LF}, (), id="lf-tree"),
        pytest.param("false", {"a.v": CRLF}, (), id="crlf-in-index"),
        pytest.param(
            "false",
            {".gitattributes": b"* text eol=lf\n*.bat -text\n", "run.bat": b"@echo off\r\n"},
            (),
            id="minus-text",
        ),
        pytest.param(
            "false",
            {".gitattributes": b"*.txt text eol=crlf\n", "a.txt": b"alpha\nbeta\n"},
            ("a.txt",),
            id="eol-crlf-attribute",
        ),
    ],
)
def test_safe_checkouts_pass_untouched(tmp_path, monkeypatch, autocrlf, files, crlf):
    _repo(tmp_path, autocrlf, files, crlf=crlf)
    before = {path: path.read_bytes() for path in tmp_path.iterdir() if path.is_file()}

    results = _init(tmp_path, monkeypatch)

    assert results["line_endings"].status == "ok"
    assert {path: path.read_bytes() for path in before} == before


def test_check_only_names_the_pending_eol_pin(tmp_path, monkeypatch, capsys):
    # A repository an earlier Booley pinned: only core.autocrlf is set locally.
    _repo(tmp_path, "false", {"a.v": LF})

    results = _init(tmp_path, monkeypatch, check_only=True)

    assert (results["line_endings"].status, results["line_endings"].detail) == (
        "ok",
        "core.autocrlf/core.eol pin pending",
    )
    assert "working tree is container-safe" in capsys.readouterr().out


@pytest.mark.parametrize("dirt", ["crlf-edit", "staged-addition"])
def test_dirty_tree_blocks_the_repair(tmp_path, monkeypatch, capsys, dirt):
    # The F-15 shape: core.autocrlf=true stores LF and checks CRLF out, so the container's
    # Git, which converts nothing, would report every such file modified.
    _repo(tmp_path, "true", {"a.v": LF}, crlf=("a.v",) if dirt == "staged-addition" else ())
    if dirt == "crlf-edit":
        (tmp_path / "a.v").write_bytes(CRLF)
    else:
        (tmp_path / "b.v").write_bytes(LF)
        _run_git(tmp_path, "add", "b.v")

    results = _init(tmp_path, monkeypatch)

    assert (results["line_endings"].status, results["line_endings"].detail) == (
        "err",
        "dirty tree",
    )
    out = capsys.readouterr().out
    assert "!  1 tracked file(s) are checked out with CRLF" in out
    # The pin is withheld: flipping autocrlf over a CRLF checkout would create phantom diffs.
    assert "would set core.autocrlf=false and core.eol=lf" in out
    assert (tmp_path / "a.v").read_bytes() == CRLF
    assert git_repo_policy.read_local_config(tmp_path, "core.autocrlf") == "true"


def test_failed_autocrlf_update_blocks_readiness(tmp_path, monkeypatch, capsys):
    _repo(tmp_path, "true")
    (tmp_path / ".git" / "config.lock").write_bytes(b"")

    results = _init(tmp_path, monkeypatch)

    assert (results["line_endings"].status, results["line_endings"].detail) == (
        "err",
        "autocrlf update failed",
    )
    out = capsys.readouterr().out
    assert "!  core.autocrlf=true" in out
    assert "·  detected core.autocrlf=true" not in out


@pytest.mark.parametrize("value", ["true", "yes", "on", "1", None])
def test_repair_pins_autocrlf_false_only_in_the_project_repository(tmp_path, value):
    data = _repo(tmp_path / ".booley", value)
    _repo(tmp_path, value)

    report = reconcile_project_line_endings(tmp_path, data, mode=LineEndingMode.REPAIR)

    assert report.status is LineEndingStatus.SAFE
    assert git_repo_policy.read_local_config(tmp_path, "core.autocrlf") == "false"
    assert git_repo_policy.read_local_config(data, "core.autocrlf") == value


def test_not_a_git_repository_skips_the_step(tmp_path, monkeypatch):
    results = _initialize(tmp_path, monkeypatch)

    assert (results["line_endings"].status, results["line_endings"].detail) == (
        "skip",
        "not a git repo",
    )


def test_external_booley_dir_repository_is_normalized(tmp_path, monkeypatch):
    global_config = tmp_path / "global.gitconfig"
    global_config.write_bytes(b"[core]\n\tautocrlf = true\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(global_config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    project = _repo(tmp_path / "project", None)
    data = _repo(
        tmp_path / "data",
        None,
        {"config/hooks/post-setup.sh": b"#!/bin/sh\nset -u\n"},
        crlf=("config/hooks/post-setup.sh",),
    )
    hook = data / "config" / "hooks" / "post-setup.sh"
    assert b"\r\n" in hook.read_bytes()

    report = reconcile_project_line_endings(project, data, mode=LineEndingMode.REPAIR)

    assert report.status is LineEndingStatus.SAFE
    assert hook.read_bytes() == b"#!/bin/sh\nset -u\n"
    for repository in (project, data):
        assert git_repo_policy.read_local_config(repository, "core.autocrlf") == "false"
        assert _tracked_clean(repository)


def _repository_snapshot(root: Path) -> dict[str, bytes]:
    """Config, index and every tracked file of the repository at *root*, by name."""
    tracked = _run_git(root, "ls-files", "-z").stdout.split("\0")
    snapshot = {name: (root / name).read_bytes() for name in tracked if name}
    for name in ("config", "index"):
        snapshot[f".git/{name}"] = (root / ".git" / name).read_bytes()
    return snapshot


def test_init_leaves_a_leftover_booley_dir_repository_untouched(tmp_path, monkeypatch):
    _repo(tmp_path, "true", {"a.v": LF}, crlf=("a.v",))
    leftover = {"notes.md": b"notes\n", "config/hooks/post-setup.sh": b"#!/bin/sh\n"}
    data = _repo(tmp_path / ".booley", "true", leftover, crlf=tuple(leftover))
    before = _repository_snapshot(data)

    _initialize(tmp_path, monkeypatch)

    assert _repository_snapshot(data) == before
    assert (tmp_path / "a.v").read_bytes() == LF
    assert read_worktree_prune_expire(tmp_path) == WORKTREE_PRUNE_VALUE


@pytest.mark.parametrize("layout", ["leftover", "tracked"])
def test_inherited_main_booley_dir_with_leftover_metadata_is_not_a_repository(
    tmp_path, monkeypatch, layout
):
    main = _repo(tmp_path / "main", None, {"seed.txt": b"seed\n"})
    (main / ".booley").mkdir()
    if layout == "leftover":
        _git_init(main / ".booley")
    linked = main / ".booley" / "t3-worktrees" / "t1"
    _run_git(main, "worktree", "add", "-q", "--detach", str(linked))
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    monkeypatch.chdir(linked)
    booley_dir = BooleyPaths.for_checkout(linked).checkout_dir
    assert booley_dir.resolve() == (main / ".booley").resolve()

    discovery = discover_line_ending_repositories(linked, booley_dir)

    expected = [("project-checkout", linked.resolve())]
    if layout == "tracked":
        expected.append(("project-data", main.resolve()))
    assert [(repo.role, repo.root) for repo in discovery.repositories] == expected
    assert git_repo_policy.worktree_policy_repositories(linked) == (linked,)


@pytest.mark.parametrize(
    ("effective", "local", "code"),
    [
        (None, None, ObservationCode.AUTOCRLF_UNREADABLE),
        (False, None, ObservationCode.LOCAL_AUTOCRLF_UNREADABLE),
    ],
)
def test_unreadable_autocrlf_policy_fails_safe(tmp_path, monkeypatch, effective, local, code):
    values = {False: effective, True: local}

    def read_setting(_root: Path, *, local: bool = False) -> AutocrlfSetting | None:
        value = values[local]
        return None if value is None else AutocrlfSetting(value, is_set=True)

    _repo(tmp_path, None)
    monkeypatch.setattr(line_endings, "read_autocrlf_setting", read_setting)

    report = reconcile_project_line_endings(tmp_path, None, mode=LineEndingMode.INSPECT)

    assert report.status is LineEndingStatus.UNSAFE
    assert code in {item.code for item in report.repositories[0].observations}


def test_invalid_autocrlf_boolean_is_unreadable(tmp_path, monkeypatch):
    garbage = subprocess.CompletedProcess(
        ["git", "config"], 0, stdout="not-a-boolean\n", stderr=""
    )
    monkeypatch.setattr(subprocess, "run", lambda *_a, **_k: garbage)

    assert read_autocrlf_setting(tmp_path) is None


@pytest.mark.parametrize("layout", ["plain", "leftover", "leftover-alias", "external"])
def test_line_ending_repositories_are_discovered_once(tmp_path, layout):
    _repo(tmp_path, None)
    data = tmp_path / ".booley"
    if layout == "plain":
        data.mkdir()
    elif layout == "external":
        data = _repo(tmp_path / "data", None)
    else:
        _repo(data, None)
    if layout == "leftover-alias":
        # The same Booley Directory reached through a second spelling.
        symlink_or_skip(tmp_path / "alias", data, target_is_directory=True)
        data = tmp_path / "alias"

    discovery = discover_line_ending_repositories(tmp_path, data)

    assert discovery.failures == ()
    expected = [("project-checkout", tmp_path.resolve())]
    if layout == "external":
        expected.append(("project-data", data.resolve()))
    assert [(repo.role, repo.root) for repo in discovery.repositories] == expected


def test_missing_project_data_prevents_aggregate_success(tmp_path, monkeypatch):
    _repo(tmp_path, "false", {"a.v": LF})

    results = _initialize(tmp_path, monkeypatch, check_only=True)

    assert results["line_endings"].status == "warn"
    assert "project-data: directory does not exist" in results["line_endings"].detail


def test_check_only_previews_without_touching_either_repository(tmp_path, monkeypatch, capsys):
    data = _repo(tmp_path / ".booley", "true")
    _repo(tmp_path, "true", {"a.v": LF}, crlf=("a.v",))

    results = _init(tmp_path, monkeypatch, check_only=True)

    assert results["line_endings"].status == "warn"
    out = capsys.readouterr().out
    assert "!  1 tracked file(s) are checked out with CRLF" in out
    assert "!  core.autocrlf=true" in out
    assert "would normalize 1 tracked file(s) to LF" in out
    assert "·  detected" not in out
    assert (tmp_path / "a.v").read_bytes() == CRLF
    for repository in (tmp_path, data):
        assert git_repo_policy.read_local_config(repository, "core.autocrlf") == "true"
        assert _tracked_clean(repository)


def test_clean_crlf_checkout_is_auto_fixed_in_one_run(tmp_path, monkeypatch, capsys):
    _repo(tmp_path, "true", {"a.v": LF}, crlf=("a.v",))

    results = _init(tmp_path, monkeypatch)

    assert results["line_endings"].status == "ok"
    assert git_repo_policy.read_local_config(tmp_path, "core.autocrlf") == "false"
    assert (tmp_path / "a.v").read_bytes() == LF
    assert _tracked_clean(tmp_path)
    out = capsys.readouterr().out
    assert "·  detected 1 tracked file(s) are checked out with CRLF" in out
    assert "·  detected core.autocrlf=true" in out
    assert "!  " not in out
    rerun = _init(tmp_path, monkeypatch)
    assert (rerun["line_endings"].status, rerun["line_endings"].detail) == ("ok", "no CRLF")


def test_rerun_heals_stale_index_from_earlier_normalization(tmp_path, monkeypatch):
    _repo(tmp_path, "true", {"a.v": LF}, crlf=("a.v",))
    _run_git(tmp_path, "config", "core.autocrlf", "false")
    (tmp_path / "a.v").write_bytes(LF)
    assert not _tracked_clean(tmp_path)

    results = _init(tmp_path, monkeypatch)

    assert (results["line_endings"].status, results["line_endings"].detail) == (
        "ok",
        "index refreshed",
    )
    assert _tracked_clean(tmp_path)


def test_partial_normalization_reports_normalized_and_left_files(tmp_path, monkeypatch, capsys):
    _repo(tmp_path, "true", {"a.v": LF, "b.v": LF}, crlf=("a.v", "b.v"))
    baseline = sample_worktree_cleanliness(tmp_path)
    edited = b"module b;\r\n  localparam KEEP = 1;\r\nendmodule\r\n"
    (tmp_path / "b.v").write_bytes(edited)

    results = _init(tmp_path, monkeypatch, line_ending_baseline=baseline)

    assert results["line_endings"].status == "err"
    assert (tmp_path / "a.v").read_bytes() == LF
    assert (tmp_path / "b.v").read_bytes() == edited
    out = capsys.readouterr().out
    assert "normalized 1 file(s) to LF" in out
    assert "'b.v' (changed)" in out
    assert "would leave tracked files untouched" not in out


def test_phantom_status_failure_includes_git_context(tmp_path, monkeypatch):
    _repo(tmp_path, "false")
    real_run = subprocess.run

    def run(args: list[str], *a: Any, **k: Any) -> subprocess.CompletedProcess[Any]:
        if "status" in args and "--porcelain" in args:
            raise OSError("git unavailable")
        return real_run(args, *a, **k)

    monkeypatch.setattr(subprocess, "run", run)

    report = reconcile_project_line_endings(tmp_path, None, mode=LineEndingMode.INSPECT)

    assert report.status is LineEndingStatus.UNSAFE
    (observation,) = [
        item
        for item in report.repositories[0].observations
        if item.code is ObservationCode.STATUS_UNREADABLE
    ]
    assert f"git -C {tmp_path} status --porcelain" in observation.detail
    assert "git unavailable" in observation.detail


def _skip_worktree_edit(root: Path) -> None:
    _run_git(root, "update-index", "--skip-worktree", "local.v")
    (root / "local.v").write_bytes(b"module local;\n  localparam int KEEP = 1;\nendmodule\n")


def _assume_unchanged_edit(root: Path) -> None:
    _run_git(root, "update-index", "--assume-unchanged", "a1.txt")
    (root / "a1.txt").write_bytes(b"LOCAL EDIT THAT MUST SURVIVE\n")


def _untracked_note(root: Path) -> None:
    (root / "notes.txt").write_bytes(b"keep me\n")


def _foreign_hardlink(root: Path) -> None:
    os.link(root / "a.v", root / "untracked-mirror.v")


_PNG = b"\x89PNG\r\n\x1a\n\x00binary\r\npayload\x00"
_BAT = {".gitattributes": b"*.bat -text\n", "run.bat": b"@echo off\r\n"}


@pytest.mark.parametrize(
    ("files", "crlf", "setup", "kept"),
    [
        pytest.param({"image.png": _PNG}, (), None, {"image.png": _PNG}, id="binary"),
        pytest.param(
            {".gitattributes": b"*.bat -text\n"},
            (),
            None,
            {".gitattributes": b"*.bat -text\n"},
            id="tracked-gitattributes",
        ),
        pytest.param(_BAT, (), None, {"run.bat": b"@echo off\r\n"}, id="minus-text"),
        pytest.param({}, (), _untracked_note, {"notes.txt": b"keep me\n"}, id="untracked"),
        pytest.param(
            {"local.v": b"module local;\nendmodule\n"},
            (),
            _skip_worktree_edit,
            {"local.v": b"module local;\n  localparam int KEEP = 1;\nendmodule\n"},
            id="skip-worktree",
        ),
        pytest.param(
            {"a[1].txt": b"candidate\n", "a1.txt": b"neighbor\n"},
            ("a[1].txt", "a1.txt"),
            _assume_unchanged_edit,
            {"a1.txt": b"LOCAL EDIT THAT MUST SURVIVE\n"},
            id="literal-names",
        ),
        pytest.param(
            {"bad-\udcff.txt": b"alpha\nbeta\n"},
            ("bad-\udcff.txt",),
            None,
            {},
            id="non-utf8-name",
            marks=pytest.mark.skipif(os.name == "nt", reason="Windows filenames are Unicode"),
        ),
        pytest.param(
            {},
            (),
            _foreign_hardlink,
            {"untracked-mirror.v": CRLF},
            id="foreign-hardlink",
            marks=_NEEDS_HARDLINKS,
        ),
    ],
)
def test_repair_normalizes_crlf_and_keeps_other_bytes(tmp_path, files, crlf, setup, kept):
    _repo(tmp_path, "true", {"a.v": LF, **files}, crlf=("a.v", *crlf))
    if setup is not None:
        setup(tmp_path)

    report = reconcile_project_line_endings(tmp_path, None, mode=LineEndingMode.REPAIR)

    assert report.status is LineEndingStatus.SAFE
    for name in ("a.v", *crlf):
        assert b"\r" not in (tmp_path / name).read_bytes()
    for name, data in kept.items():
        assert (tmp_path / name).read_bytes() == data
    assert _tracked_clean(tmp_path)


def test_unreadable_eol_scan_never_reports_container_safe(tmp_path, monkeypatch):
    _repo(tmp_path, "false", {"a.v": LF})
    real_run = subprocess.run

    def run(args: list[str], *a: Any, **k: Any) -> subprocess.CompletedProcess[Any]:
        if "--eol" in args:
            return subprocess.CompletedProcess(args, 128, b"", b"index unreadable")
        return real_run(args, *a, **k)

    monkeypatch.setattr(subprocess, "run", run)

    results = _init(tmp_path, monkeypatch)

    assert (results["line_endings"].status, results["line_endings"].detail) == (
        "err",
        "EOL scan unreadable",
    )


# Usually ~3 s on Windows CI, but runner contention has stretched it to 48.6 s;
# the budget keeps the timeout-headroom guard's 3x margin over that peak.
@pytest.mark.timeout(150)
def test_failed_smudge_filter_leaves_original_file_present(tmp_path):
    _repo(tmp_path, "true", {"a.v": LF, ".gitattributes": b"a.v filter=fail\n"}, crlf=("a.v",))
    for key, value in (
        ("clean", "cat"),
        ("smudge", "git booley-filter-must-fail"),
        ("required", "true"),
    ):
        _run_git(tmp_path, "config", f"filter.fail.{key}", value)

    report = reconcile_project_line_endings(tmp_path, None, mode=LineEndingMode.REPAIR)

    assert report.status is LineEndingStatus.UNSAFE
    assert (tmp_path / "a.v").read_bytes() == CRLF


@_NEEDS_HARDLINKS
def test_init_releases_own_guidance_hardlinks_for_normalization(tmp_path, monkeypatch, capsys):
    data = _guidance_project(tmp_path)
    canonical = data / "config" / "AGENTS.md"
    foreign = tmp_path / "notes-mirror.md"
    os.link(canonical, foreign)

    _init(tmp_path, monkeypatch, check_only=True)

    assert canonical.read_bytes() == b"guidance\r\n"
    assert all((tmp_path / name).samefile(canonical) for name in ("AGENTS.md", "CLAUDE.md"))
    capsys.readouterr()
    # The preflight plan saw the links; the repair releases them and must not reuse it.
    plan = plan_guidance_links(tmp_path, data)

    results = _init(tmp_path, monkeypatch, guidance_plan=plan)

    assert [(results[n].status, n) for n in ("line_endings", "guidance_links")] == [
        ("ok", "line_endings"),
        ("ok", "guidance_links"),
    ]
    assert canonical.read_bytes() == GUIDANCE
    assert all((tmp_path / name).samefile(canonical) for name in ("AGENTS.md", "CLAUDE.md"))
    assert foreign.read_bytes() == b"guidance\r\n"
    assert not foreign.samefile(canonical)
    assert "released guidance hardlink CLAUDE.md" in capsys.readouterr().out
    final = _init(tmp_path, monkeypatch, check_only=True)
    assert (final["line_endings"].status, final["guidance_links"].status) == ("ok", "ok")


@_NEEDS_HARDLINKS
def test_partial_release_failure_keeps_the_locked_links_bytes_and_reports_it(
    tmp_path, monkeypatch
):
    data = _guidance_project(tmp_path)
    canonical = data / "config" / "AGENTS.md"
    plan = plan_guidance_links(tmp_path, data)
    original_unlink = Path.unlink

    def locked_claude(path: Path, missing_ok: bool = False) -> None:
        if path == tmp_path / "CLAUDE.md":
            raise PermissionError("guidance is open in another application")
        original_unlink(path, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", locked_claude)

    results = _init(tmp_path, monkeypatch, guidance_plan=plan)

    # A Booley link that could not be released holds the repair back: replacing the
    # canonical file would strand that link on stale bytes and block the next run.
    assert (results["line_endings"].status, results["line_endings"].detail) == (
        "err",
        "guidance hardlink not released",
    )
    assert results["guidance_links"].status == "ok"
    assert canonical.read_bytes() == b"guidance\r\n"
    assert all((tmp_path / name).samefile(canonical) for name in ("AGENTS.md", "CLAUDE.md"))


@_NEEDS_HARDLINKS
def test_release_keeps_links_when_canonical_needs_no_normalization(tmp_path, monkeypatch, capsys):
    _repo(tmp_path, None)
    data = _repo(tmp_path / ".booley", None, {"config/AGENTS.md": GUIDANCE})
    os.link(data / "config" / "AGENTS.md", tmp_path / "AGENTS.md")

    _init(tmp_path, monkeypatch)

    assert "released guidance hardlink" not in capsys.readouterr().out
    assert (tmp_path / "AGENTS.md").samefile(data / "config" / "AGENTS.md")


@_NEEDS_HARDLINKS
def test_release_warns_when_inspection_fails(tmp_path, monkeypatch, capsys):
    _guidance_project(tmp_path)

    def unreadable(*_args: object) -> tuple[Path, ...]:
        raise OSError("index unreadable")

    # Private seam: the guidance release asks this helper for pending paths; the real
    # inspection has no input that makes the index unreadable only for that call.
    monkeypatch.setattr(init_cmd, "pending_normalization_paths", unreadable)

    _init(tmp_path, monkeypatch)

    out = capsys.readouterr().out
    assert "could not release guidance hardlinks" in out
    assert "released guidance hardlink" not in out
    assert (tmp_path / "AGENTS.md").exists()


class TestDetachGuidanceHardlinks:
    """Only Booley's untracked root hardlinks to the canonical file are released."""

    @staticmethod
    def _canonical(tmp_path: Path) -> Path:
        booley_dir = tmp_path / ".booley"
        (booley_dir / "config").mkdir(parents=True, exist_ok=True)
        canonical = booley_dir / "config" / "AGENTS.md"
        canonical.write_bytes(b"guidance\n")
        return canonical

    def test_missing_or_unlinked_canonical_detaches_nothing(self, tmp_path: Path) -> None:
        from booley.harness.setup.guidance_links import detach_guidance_hardlinks

        booley_dir = tmp_path / ".booley"
        assert detach_guidance_hardlinks(tmp_path, booley_dir) == ()
        self._canonical(tmp_path)
        (tmp_path / "AGENTS.md").write_bytes(b"guidance\n")  # a copy, not a link
        assert detach_guidance_hardlinks(tmp_path, booley_dir) == ()
        assert (tmp_path / "AGENTS.md").is_file()

    def test_unstatable_canonical_detaches_nothing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from booley.harness.setup import guidance_links

        canonical = self._canonical(tmp_path)
        original_stat = Path.stat

        def failing_stat(path: Path, *args: object, **kwargs: object) -> os.stat_result:
            if path == canonical:
                raise PermissionError("denied")
            return original_stat(path, *args, **kwargs)

        monkeypatch.setattr(Path, "is_file", lambda _path: True)
        monkeypatch.setattr(Path, "stat", failing_stat)
        assert guidance_links.detach_guidance_hardlinks(tmp_path, canonical.parent) == ()

    @pytest.mark.parametrize("failure", ["exit", "timeout", "os-error"])
    def test_unreadable_tracking_preserves_root_hardlinks(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
    ) -> None:
        from booley.harness.setup import guidance_links

        _git_init(tmp_path)
        canonical = self._canonical(tmp_path)
        for name in ("AGENTS.md", "CLAUDE.md"):
            os.link(canonical, tmp_path / name)
        _run_git(tmp_path, "add", "-f", "AGENTS.md", "CLAUDE.md")
        original_run = subprocess.run

        def unreadable(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            if "ls-files" not in args:
                return original_run(args, **kwargs)
            if failure == "timeout":
                raise subprocess.TimeoutExpired(args, 10)
            if failure == "os-error":
                raise OSError("Git unavailable")
            return subprocess.CompletedProcess(args, 128, "", "index unreadable")

        monkeypatch.setattr(subprocess, "run", unreadable)
        assert guidance_links.detach_guidance_hardlinks(tmp_path, canonical.parent) == ()
        for name in ("AGENTS.md", "CLAUDE.md"):
            assert (tmp_path / name).samefile(canonical)

    @pytest.mark.skipif(not hasattr(os, "link"), reason="hard links unavailable")
    def test_skips_symlinks_tracked_entries_and_unreadable_entries(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from booley.harness.setup import guidance_links

        _git_init(tmp_path)
        canonical = self._canonical(tmp_path)
        os.link(canonical, tmp_path / "AGENTS.md")
        _run_git(tmp_path, "add", "-f", "AGENTS.md")
        try:
            (tmp_path / "CLAUDE.md").symlink_to(canonical)
        except OSError:
            pytest.skip("symlinks unavailable")

        assert guidance_links.detach_guidance_hardlinks(tmp_path, canonical.parent) == ()
        assert (tmp_path / "AGENTS.md").samefile(canonical)
        assert (tmp_path / "CLAUDE.md").is_symlink()

        (tmp_path / "CLAUDE.md").unlink()
        os.link(canonical, tmp_path / "CLAUDE.md")

        def vanished(_path: Path, _other: Path) -> bool:
            raise FileNotFoundError("raced away")

        monkeypatch.setattr(Path, "samefile", vanished)
        assert guidance_links.detach_guidance_hardlinks(tmp_path, canonical.parent) == ()
        assert (tmp_path / "CLAUDE.md").exists()


@pytest.mark.parametrize("locked", [False, True])
def test_link_policy_ignores_ambient_git_repository_selectors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, locked: bool
):
    # Private seam: a whole Project Initialization also runs the prune guard, which
    # follows ambient GIT_DIR, so only the link-policy step shows this isolation.
    root, foreign, data = tmp_path / "root", tmp_path / "foreign", tmp_path / "data"
    _policy_project(root, data_repository=False)
    _git_init(data)
    _git_init(foreign)
    _run_git(root, "config", WORKTREE_RELATIVE_KEY, "false")
    _run_git(foreign, "config", WORKTREE_RELATIVE_KEY, "true")
    if locked:
        (data / ".git" / "config.lock").write_bytes(b"")
    foreign_before = (foreign / ".git" / "config").read_bytes()
    ctx = _ctx(root)

    with monkeypatch.context() as ambient:
        ambient.setenv("GIT_DIR", str(foreign / ".git"))
        ambient.setenv("GIT_COMMON_DIR", str(foreign / ".git"))
        ambient.setenv("GIT_WORK_TREE", str(foreign))
        git_repo_policy._step_worktree_link_policy(
            ctx, host_git_version=(2, 53, 0), sandbox_git_version=(2, 53, 0), booley_dir=data
        )

    assert ctx.results[-1].status == ("warn" if locked else "ok")
    assert git_repo_policy.read_local_config(root, WORKTREE_RELATIVE_KEY) == (
        "false" if locked else "true"
    )
    assert git_repo_policy.read_local_config(data, WORKTREE_RELATIVE_KEY) == (
        None if locked else "true"
    )
    assert (foreign / ".git" / "config").read_bytes() == foreign_before


def test_link_policy_set_by_init_is_read_from_a_linked_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    root, linked = tmp_path / "root", tmp_path / "linked"
    _policy_project(root, data_repository=False)
    commit = ("-c", "user.name=Test", "-c", "user.email=test@example.com")
    _run_git(root, *commit, "commit", "--allow-empty", "-m", "seed")
    _run_git(root, "worktree", "add", "-b", "linked", str(linked))

    _initialize(root, monkeypatch)

    assert git_repo_policy.read_local_config(linked, WORKTREE_RELATIVE_KEY) == "true"


@pytest.mark.parametrize("failure", ["empty", "resolve"])
def test_policy_discovery_rejects_missing_repository_identity(tmp_path, monkeypatch, failure):
    root = tmp_path / "root"
    data = tmp_path / "data"
    _git_init(root)
    _git_init(data)
    if failure == "empty":
        monkeypatch.chdir(data)
        monkeypatch.setattr(
            git_repo_policy.subprocess,
            "run",
            lambda *_args, **_kwargs: subprocess.CompletedProcess([], 0, "", ""),
        )
    else:
        real_resolve = Path.resolve

        def resolve(path, *args, **kwargs):
            if path == data:
                raise OSError("repository identity unreadable")
            return real_resolve(path, *args, **kwargs)

        monkeypatch.setattr(Path, "resolve", resolve)
    assert git_repo_policy.worktree_policy_repositories(root, booley_dir=data) == (root,)


@pytest.mark.parametrize("stealth", [False, True])
def test_init_writes_no_attributes_file(tmp_path, monkeypatch, capsys, stealth):
    _repo(tmp_path, "true")
    data = tmp_path / ".booley"
    (data / "config").mkdir(parents=True)
    (data / "config" / "booley.toml").write_text(f"[stealth]\nenabled = {str(stealth).lower()}\n")
    attribute_files = (tmp_path / ".gitattributes", tmp_path / ".git/info/attributes")

    for check_only, autocrlf in ((True, "true"), (False, "false")):
        results = _initialize(tmp_path, monkeypatch, check_only=check_only)

        assert results["line_endings"].status == ("warn" if check_only else "ok")
        out = capsys.readouterr().out
        assert "text=auto" not in out and "added '" not in out
        assert git_repo_policy.read_local_config(tmp_path, "core.autocrlf") == autocrlf
        assert not any(path.exists() for path in attribute_files)


def test_completed_normalization_of_no_files_renders_nothing(tmp_path, monkeypatch, capsys):
    done = ActionResult(ActionKind.NORMALIZE_FILES, ActionState.COMPLETED, count=0)
    _repo(tmp_path, "false")

    _initialize_with_report(tmp_path, monkeypatch, _report(LineEndingStatus.SAFE, actions=(done,)))

    out = capsys.readouterr().out
    assert "0 tracked file(s)" not in out
    assert "normalized 0" not in out


_PIN_DONE = ActionResult(ActionKind.PIN_AUTOCRLF, ActionState.COMPLETED)
_NORMALIZED = ActionResult(ActionKind.NORMALIZE_FILES, ActionState.COMPLETED)
_UNSAFE_DETAILS = {
    ObservationCode.AUTOCRLF_UNREADABLE: "autocrlf unreadable",
    ObservationCode.LOCAL_AUTOCRLF_UNREADABLE: "local autocrlf unreadable",
    ObservationCode.EOL_SCAN_UNREADABLE: "EOL scan unreadable",
    ObservationCode.STATUS_UNREADABLE: "status comparison unreadable",
    ObservationCode.AUTOCRLF_EFFECTIVE_TRUE: "autocrlf policy unsafe",
    ObservationCode.AUTOCRLF_NOT_PINNED: "autocrlf policy unsafe",
    ObservationCode.CRLF_MISMATCH: "CRLF working tree",
    ObservationCode.STALE_INDEX: "stale index metadata",
}


def _report(
    status: LineEndingStatus,
    observations: tuple[Observation, ...] = (),
    actions: tuple[ActionResult, ...] = (),
) -> LineEndingReport:
    repository = LineEndingRepository("project-checkout", Path("/repo"))
    return LineEndingReport(
        status, (RepositoryLineEndingReport(repository, status, observations, actions),), ()
    )


def _refused(reason: LineEndingRefusalReason, detail: str) -> ActionResult:
    return ActionResult(
        ActionKind.NORMALIZE_FILES, ActionState.REFUSED, count=1, detail=detail, reason=reason
    )


_UNSAFE, _SAFE = LineEndingStatus.UNSAFE, LineEndingStatus.SAFE
_SUMMARY_CASES = [
    # A completed pin must not mask the observation (the precedence #4857a6235 restored);
    # indexing by every code makes a new code without a detail fail collection.
    *(
        pytest.param(
            _UNSAFE,
            (Observation(code, detail="raw detail sentinel"),),
            pin,
            _UNSAFE_DETAILS[code],
            id=f"{code.value}-{name}",
        )
        for code in ObservationCode
        for name, pin in (("no-pin", ()), ("pin-done", (_PIN_DONE,)))
    ),
    pytest.param(
        _UNSAFE,
        (),
        (_refused(LineEndingRefusalReason.DIRTY_TREE, "Das Arbeitsverzeichnis ist geändert"),),
        "dirty tree",
        id="dirty-tree-reason",
    ),
    pytest.param(
        _UNSAFE,
        (),
        (
            _refused(
                LineEndingRefusalReason.NOT_LINE_ENDING_ONLY,
                "working tree has changes of its own kind",
            ),
        ),
        "working tree has changes of its own kind",
        id="own-refusal-detail",
    ),
    pytest.param(
        _UNSAFE,
        (),
        (
            ActionResult(ActionKind.REFRESH_INDEX, ActionState.COMPLETED),
            ActionResult(ActionKind.PIN_AUTOCRLF, ActionState.REFUSED, detail="pin unsafe"),
        ),
        "pin unsafe",
        id="refused-pin",
    ),
    pytest.param(_SAFE, (), (), "no CRLF", id="no-crlf"),
    pytest.param(_SAFE, (), (_NORMALIZED,), "normalized", id="normalized"),
    pytest.param(
        _UNSAFE,
        (Observation(ObservationCode.EOL_SCAN_UNREADABLE),),
        (_NORMALIZED,),
        "EOL verification unreadable",
        id="eol-verification-unreadable",
    ),
    pytest.param(_UNSAFE, (), (), "unsafe line-ending state", id="unsafe-without-observation"),
]


@pytest.mark.parametrize(("status", "observations", "actions", "detail"), _SUMMARY_CASES)
def test_line_ending_summary_detail(tmp_path, monkeypatch, status, observations, actions, detail):
    _repo(tmp_path, "false")

    results = _initialize_with_report(
        tmp_path, monkeypatch, _report(status, observations, actions)
    )

    assert results["line_endings"].detail == detail
