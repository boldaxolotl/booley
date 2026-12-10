"""Tests for `booley init` git-side steps: Project Git hooks and worktree policies."""

from __future__ import annotations

import os
import subprocess
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

import pytest

from booley.core.booley_dir import BooleyPaths, init_booley_dir_scope
from booley.harness import init_cmd
from booley.harness.setup import git_repo_policy, line_endings
from booley.harness.setup import project_git_hook_reconcile as reconcile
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
from booley.harness.setup.project_git_hook_reconcile import BUNDLE_NAME, step_project_git_hooks
from booley.runtime.init_plan import InitPlan
from booley.runtime.sandbox_apply import shell_command
from tests.conftest import symlink_or_skip
from tests.harness import test_init_rerun as init_fixtures
from tests.harness.setup.hook_shim_support import install_old_hooks, shim, write_hook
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
        None,
        root / ".booley" / "booley.toml",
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
    project = tmp_path / "root"
    project.mkdir()
    _policy_project(project, data_repository=False)
    external_booley_dir = tmp_path / "external"
    external_booley_dir.mkdir()
    _git_init(external_booley_dir)
    original = git_repo_policy._set_local_config
    calls: list[tuple[Path, str | None]] = []

    def fail_second_and_rollback(repository: Path, value: str | None) -> str | None:
        calls.append((repository.resolve(), value))
        if repository.resolve() == external_booley_dir.resolve():
            return "write failed"
        if repository.resolve() == project.resolve() and value is None:
            return "rollback failed"
        return original(repository, value)

    monkeypatch.setattr(git_repo_policy, "_set_local_config", fail_second_and_rollback)
    ctx = _ctx(project)

    git_repo_policy._step_worktree_link_policy(
        ctx,
        host_git_version=(2, 53, 0),
        sandbox_git_version=(2, 53, 0),
        booley_dir=external_booley_dir,
    )

    results = {result.name: result for result in ctx.results}
    assert results["worktree_link_policy"].detail == "git config failed"
    root, booley_dir = project.resolve(), external_booley_dir.resolve()
    assert calls == [(root, "true"), (booley_dir, "true"), (root, None)]
    assert f"rollback {project}: rollback failed" in capsys.readouterr().out


# The exact checkout_role.py that v0.2.15 copied into the Booley Directory's `hooks/`.
_RELEASED_CHECKOUT_ROLE = (
    (Path(__file__).parent / "data" / "legacy-hooks" / "checkout_role.py.v0.2.15")
    .read_bytes()
    .replace(b"\r\n", b"\n")
)


def _tree_snapshot(root: Path) -> dict[Path, tuple[bytes | None, int]]:
    """Capture bytes and modes of every path below *root* without following links."""
    return {
        path: (path.read_bytes() if path.is_file() else None, path.lstat().st_mode)
        for path in sorted(root.rglob("*"))
    }


class TestProjectGitHookMigration:
    @pytest.fixture(autouse=True)
    def booley_directory(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("BOOLEY_DIR", raising=False)
        (tmp_path / ".booley").mkdir()

    @staticmethod
    def _seed(root: Path, files: dict[str, bytes]) -> Path:
        """Write *files* into the Booley Directory's hooks/ of a fresh repository."""
        _git_init(root)
        hooks = root / ".booley" / "hooks"
        hooks.mkdir(exist_ok=True)
        for name, data in files.items():
            (hooks / name).write_bytes(data)
        return hooks

    def test_check_only_reports_current_installation_without_mutation(self, tmp_path: Path):
        self._seed(tmp_path, {})
        before = _tree_snapshot(tmp_path)

        ctx = _ctx(tmp_path, check_only=True)
        step_project_git_hooks(ctx)

        assert (ctx.results[-1].status, ctx.results[-1].detail) == ("current", "current")
        assert _tree_snapshot(tmp_path) == before

    def test_non_git_project_skips_project_hook_reconciliation(self, tmp_path: Path) -> None:
        ctx = _ctx(tmp_path)
        step_project_git_hooks(ctx)

        assert ctx.results[-1].status == "skip"
        assert ctx.results[-1].detail == "not a git repo"

    def test_git_hook_path_timeout_skips_reconciliation(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def timeout(*args, **kwargs):
            raise subprocess.TimeoutExpired(kwargs.get("args", args[0]), 10)

        monkeypatch.setattr(reconcile.subprocess, "run", timeout)
        ctx = _ctx(tmp_path)
        step_project_git_hooks(ctx)

        assert ctx.results[-1].status == "skip"
        assert "timed out" in ctx.results[-1].detail

    def test_check_only_lists_every_pending_action_without_writing(self, tmp_path: Path) -> None:
        hooks = self._seed(
            tmp_path, {"checkout_role.py": _RELEASED_CHECKOUT_ROLE, "run_command.py": b"edit\n"}
        )
        (hooks / "__pycache__").mkdir()
        (hooks / "__pycache__" / "checkout_role.cpython-314.pyc").write_bytes(b"managed")
        git_hooks = install_old_hooks(tmp_path)
        write_hook(git_hooks / "commit-msg.pre-booley", b"#!/bin/sh\nexit 0\n")
        before = _tree_snapshot(tmp_path)

        ctx = _ctx(tmp_path, check_only=True)
        step_project_git_hooks(ctx)

        assert ctx.results[-1].status == "warn"
        assert ctx.results[-1].detail.split("; ") == [
            "replace Booley's commit-msg shim with your commit-msg.pre-booley",
            "remove Booley's pre-push shim",
            "remove project-git-hooks.pyz",
            "remove legacy checkout_role.py",
            "rename divergent run_command.py to run_command.py.pre-booley",
            "remove managed bytecode checkout_role.cpython-314.pyc",
            "remove empty hooks/__pycache__",
        ]
        assert _tree_snapshot(tmp_path) == before

    def test_crlf_only_legacy_sources_are_not_backed_up(self, tmp_path: Path) -> None:
        crlf = _RELEASED_CHECKOUT_ROLE.replace(b"\n", b"\r\n")
        hooks = self._seed(tmp_path, {"checkout_role.py": crlf})
        (hooks / "__pycache__").mkdir()
        (hooks / "__pycache__" / "checkout_role.cpython-314.pyc").write_bytes(b"managed")

        step_project_git_hooks(_ctx(tmp_path))

        assert not list(hooks.glob("*.pre-booley*"))
        assert not (hooks / "checkout_role.py").exists()
        assert not (hooks / "__pycache__").exists()

    def test_legacy_sources_and_managed_bytecode_are_removed(self, tmp_path: Path) -> None:
        files = {"checkout_role.py": _RELEASED_CHECKOUT_ROLE, "post-setup.sh": b"#!/bin/sh\n"}
        hooks = self._seed(tmp_path, files)
        cache = hooks / "__pycache__"
        cache.mkdir()
        (cache / "checkout_role.cpython-314.pyc").write_bytes(b"managed")
        (cache / "booley_commit_policy.cpython-314.pyc").write_bytes(b"foreign")

        step_project_git_hooks(_ctx(tmp_path))

        assert not (hooks / "checkout_role.py").exists()
        assert not (hooks / "checkout_role.py.pre-booley").exists()
        assert (hooks / "post-setup.sh").is_file()
        assert not (cache / "checkout_role.cpython-314.pyc").exists()
        assert (cache / "booley_commit_policy.cpython-314.pyc").is_file()

    def test_divergent_legacy_source_is_renamed_to_pre_booley(
        self, tmp_path: Path, capsys
    ) -> None:
        hooks = self._seed(tmp_path, {"boundary.py": b"locally modified\n"})

        step_project_git_hooks(_ctx(tmp_path))

        assert not (hooks / "boundary.py").exists()
        assert (hooks / "boundary.py.pre-booley").read_bytes() == b"locally modified\n"
        assert "boundary.py to boundary.py.pre-booley" in capsys.readouterr().out

    def test_divergent_legacy_source_is_kept_when_backup_name_is_taken(
        self, tmp_path: Path, capsys
    ) -> None:
        files = {"boundary.py": b"locally modified\n", "boundary.py.pre-booley": b"older\n"}
        hooks = self._seed(tmp_path, files)

        step_project_git_hooks(_ctx(tmp_path))

        assert {name: (hooks / name).read_bytes() for name in files} == files
        assert "keep divergent boundary.py" in capsys.readouterr().out

    @pytest.mark.skipif(os.name == "nt", reason="symlink privileges are unavailable on CI")
    def test_non_regular_legacy_paths_are_preserved(self, tmp_path: Path, capsys) -> None:
        hooks = self._seed(tmp_path, {})
        (tmp_path / "role-copy.py").write_bytes(_RELEASED_CHECKOUT_ROLE)
        (hooks / "checkout_role.py").symlink_to(tmp_path / "role-copy.py")
        (hooks / "boundary.py").mkdir()
        (hooks / "run_command.py").symlink_to(tmp_path / "missing.py")

        step_project_git_hooks(_ctx(tmp_path))

        assert (hooks / "checkout_role.py").is_symlink()
        assert (hooks / "boundary.py").is_dir()
        assert (hooks / "run_command.py").is_symlink()
        out = capsys.readouterr().out
        for name in ("boundary.py", "checkout_role.py", "run_command.py"):
            assert f"unrecognized legacy path {name}" in out


repo = init_fixtures.repo
_USER_HOOK = b"#!/bin/sh\nexit 0\n"


def _push(root: Path) -> subprocess.CompletedProcess[str]:
    return _run_git(root, "push", "origin", "HEAD:main", check=False)


class TestProjectGitHookRetirement:
    """Init removes only the hooks Booley wrote and never leaves one without its bundle."""

    @pytest.fixture
    def project(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
        """A Project with a bare origin, one commit, and the old hooks installed."""
        root = tmp_path / "main"
        _run_git(tmp_path, "init", "-q", "-b", "main", str(root))
        _run_git(tmp_path, "init", "-q", "--bare", str(tmp_path / "origin"))
        _run_git(root, "remote", "add", "origin", str(tmp_path / "origin"))
        for key, value in (("user.email", "t@example.com"), ("user.name", "T")):
            _run_git(root, "config", key, value)
        (root / ".gitignore").write_bytes(b".booley/\n")
        _run_git(root, "add", ".gitignore")
        _run_git(root, "commit", "-qm", "init")
        (root / ".booley").mkdir()
        monkeypatch.delenv("BOOLEY_DIR", raising=False)
        install_old_hooks(root)
        yield root

    @staticmethod
    def _retire(root: Path) -> StepResult:
        ctx = _ctx(root)
        step_project_git_hooks(ctx)
        return ctx.results[-1]

    def test_exact_shims_retire_and_backup_returns(self, project: Path):
        hooks = project / ".git" / "hooks"
        write_hook(hooks / "commit-msg.pre-booley", _USER_HOOK)

        assert self._retire(project).status == "ok"

        assert (hooks / "commit-msg").read_bytes() == _USER_HOOK
        assert not (hooks / "commit-msg.pre-booley").exists()
        assert not (hooks / "pre-push").exists()
        assert not (project / ".booley" / ".managed").exists()
        pushed = _push(project)
        assert pushed.returncode == 0, pushed.stderr
        assert self._retire(project).status == "current"

    @pytest.mark.skipif(os.name == "nt", reason="creating a symlink needs privileges")
    def test_tracked_bundle_symlink_is_kept(self, project: Path):
        for name in ("commit-msg", "pre-push"):
            (project / ".git" / "hooks" / name).unlink()
        bundle = project / ".booley" / ".managed" / BUNDLE_NAME
        bundle.rename(bundle.with_name("real.pyz"))
        bundle.symlink_to("real.pyz")
        _run_git(project, "add", "-f", f".booley/.managed/{BUNDLE_NAME}")

        result = self._retire(project)

        assert "tracked by Git" in result.detail
        assert bundle.is_symlink()

    def test_backup_without_a_shim_is_left_for_the_user(self, project: Path):
        hooks = project / ".git" / "hooks"
        (hooks / "commit-msg").unlink()
        write_hook(hooks / "commit-msg.pre-booley", _USER_HOOK)

        result = self._retire(project)

        assert result.status == "warn"
        assert "commit-msg.pre-booley" in result.detail
        assert not (hooks / "commit-msg").exists()
        assert (hooks / "commit-msg.pre-booley").read_bytes() == _USER_HOOK

    @pytest.mark.parametrize("backups", ["two", "runs-bundle"])
    def test_ambiguous_backups_are_reported(self, project: Path, backups: str):
        hooks = project / ".git" / "hooks"
        names = ["commit-msg.pre-booley"]
        content = shim("commit-msg") + b"# edited\n"
        if backups == "two":
            names.append("commit-msg.pre-booley.1")
            content = _USER_HOOK
        for name in names:
            write_hook(hooks / name, content)

        result = self._retire(project)

        assert result.status == "warn"
        assert all(name in result.detail for name in names)
        assert not (hooks / "commit-msg").exists()
        assert [(hooks / name).read_bytes() for name in names] == [content] * len(names)

    @pytest.mark.parametrize("case", ["edited-shim", "shared-hooks-path", "symlinked-shim"])
    def test_unowned_hooks_keep_the_bundle(self, tmp_path: Path, project: Path, case: str):
        hooks = project / ".git" / "hooks"
        if case == "edited-shim":
            write_hook(hooks / "pre-push", shim("pre-push") + b"# mine\n")
            kept = [hooks / "pre-push"]
        elif case == "shared-hooks-path":
            hooks = install_old_hooks(project, hooks_dir=tmp_path / "shared-hooks")
            write_hook(hooks / "commit-msg.pre-booley", _USER_HOOK)
            _run_git(project, "config", "core.hooksPath", str(hooks))
            kept = sorted(hooks.iterdir())
        else:
            write_hook(tmp_path / "linked-shim", shim("commit-msg"))
            (hooks / "commit-msg").unlink()
            symlink_or_skip(hooks / "commit-msg", tmp_path / "linked-shim")
            kept = [hooks / "commit-msg"]
        bundle = project / ".booley" / ".managed" / BUNDLE_NAME
        before = {path: path.read_bytes() for path in [*kept, bundle]}

        result = self._retire(project)

        assert result.status == "warn"
        assert all(path.name in result.detail for path in [*kept, bundle])
        assert {path: path.read_bytes() for path in [*kept, bundle]} == before
        assert (hooks / "commit-msg").is_symlink() == (case == "symlinked-shim")
        pushed = _push(project)
        assert pushed.returncode == 0, pushed.stderr

    @pytest.mark.skipif(
        os.name == "nt" or os.geteuid() == 0, reason="needs a directory the user cannot write"
    )
    def test_failed_shim_removal_keeps_the_bundle(self, project: Path):
        hooks = project / ".git" / "hooks"
        bundle = project / ".booley" / ".managed" / BUNDLE_NAME
        hooks.chmod(0o500)
        try:
            failed = self._retire(project)
        finally:
            hooks.chmod(0o755)

        assert failed.status == "err"
        assert (hooks / "commit-msg").is_file() and (hooks / "pre-push").is_file()
        assert bundle.is_file()
        pushed = _push(project)
        assert pushed.returncode == 0, pushed.stderr
        assert self._retire(project).status == "ok"
        assert not (hooks / "pre-push").exists() and not bundle.exists()

    def test_declared_stealth_keeps_the_hooks(self, repo: Path):
        booley_dir = repo / ".booley"
        booley_dir.mkdir()
        (booley_dir / "booley.toml").write_bytes(b"[stealth]\nenabled = true\n")
        hooks = install_old_hooks(repo)
        before = _tree_snapshot(hooks)

        results = init_cmd.reinitialize_project(repo, init_cmd.ProjectFacts(None))

        result = next(item for item in results if item.name == "project_git_hooks")
        assert result.status == "warn"
        assert "[stealth]" in result.detail
        assert _tree_snapshot(hooks) == before
        assert (booley_dir / ".managed" / BUNDLE_NAME).is_file()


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
    (root / ".booley").mkdir(exist_ok=True)
    return _initialize(root, monkeypatch, **kwargs)


def _guidance_project(root: Path) -> Path:
    """Project whose CRLF canonical guidance carries Booley's root hardlinks."""
    _repo(root, "true", {".booley/AGENTS.md": GUIDANCE}, crlf=(".booley/AGENTS.md",))
    data = root / ".booley"
    for name in ("AGENTS.md", "CLAUDE.md"):
        os.link(data / "AGENTS.md", root / name)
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
        {"hooks/post-setup.sh": b"#!/bin/sh\nset -u\n"},
        crlf=("hooks/post-setup.sh",),
    )
    hook = data / "hooks" / "post-setup.sh"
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
    leftover = {"notes.md": b"notes\n", "hooks/post-setup.sh": b"#!/bin/sh\n"}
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
    main = _repo(tmp_path / "main", None)
    _run_git(
        main,
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@t",
        "commit",
        "-q",
        "--allow-empty",
        "-m",
        "seed",
    )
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
    canonical = data / "AGENTS.md"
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
    canonical = data / "AGENTS.md"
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
    data = _repo(tmp_path / ".booley", None, {"AGENTS.md": GUIDANCE})
    os.link(data / "AGENTS.md", tmp_path / "AGENTS.md")

    _init(tmp_path, monkeypatch)

    assert "released guidance hardlink" not in capsys.readouterr().out
    assert (tmp_path / "AGENTS.md").samefile(data / "AGENTS.md")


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
        booley_dir.mkdir()
        canonical = booley_dir / "AGENTS.md"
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
    root, foreign = tmp_path / "root", tmp_path / "foreign"
    _policy_project(root, data_repository=False)
    external_booley_dir = tmp_path / "data"
    _git_init(external_booley_dir)
    _git_init(foreign)
    _run_git(root, "config", WORKTREE_RELATIVE_KEY, "false")
    _run_git(foreign, "config", WORKTREE_RELATIVE_KEY, "true")
    if locked:
        (external_booley_dir / ".git" / "config.lock").write_bytes(b"")
    foreign_before = (foreign / ".git" / "config").read_bytes()
    ctx = _ctx(root)

    with monkeypatch.context() as ambient:
        ambient.setenv("GIT_DIR", str(foreign / ".git"))
        ambient.setenv("GIT_COMMON_DIR", str(foreign / ".git"))
        ambient.setenv("GIT_WORK_TREE", str(foreign))
        git_repo_policy._step_worktree_link_policy(
            ctx,
            host_git_version=(2, 53, 0),
            sandbox_git_version=(2, 53, 0),
            booley_dir=external_booley_dir,
        )

    assert ctx.results[-1].status == ("warn" if locked else "ok")
    assert git_repo_policy.read_local_config(root, WORKTREE_RELATIVE_KEY) == (
        "false" if locked else "true"
    )
    assert git_repo_policy.read_local_config(external_booley_dir, WORKTREE_RELATIVE_KEY) == (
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
    external_booley_dir = tmp_path / "data"
    _git_init(root)
    _git_init(external_booley_dir)
    if failure == "empty":
        monkeypatch.chdir(external_booley_dir)
        monkeypatch.setattr(
            git_repo_policy.subprocess,
            "run",
            lambda *_args, **_kwargs: subprocess.CompletedProcess([], 0, "", ""),
        )
    else:
        real_resolve = Path.resolve

        def resolve(path, *args, **kwargs):
            if path == external_booley_dir:
                raise OSError("repository identity unreadable")
            return real_resolve(path, *args, **kwargs)

        monkeypatch.setattr(Path, "resolve", resolve)
    assert git_repo_policy.worktree_policy_repositories(root, booley_dir=external_booley_dir) == (
        root,
    )


@pytest.mark.parametrize("stealth", [False, True])
def test_init_writes_no_attributes_file(tmp_path, monkeypatch, capsys, stealth):
    _repo(tmp_path, "true")
    data = tmp_path / ".booley"
    data.mkdir()
    (data / "booley.toml").write_text(f"[stealth]\nenabled = {str(stealth).lower()}\n")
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


def _tracking_git(root: Path, *args: str) -> str:
    return run_bounded_child(["git", "-C", str(root), *args], check=True).stdout


def _tracked_bundle_fixture(tmp_path, monkeypatch, topology, staged):
    from booley.runtime.project_gitignore import PROJECT_GITIGNORE

    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    root = tmp_path / "root with spaces"
    root.mkdir()
    _git_init(root)
    data = root / ".booley"
    data.mkdir(mode=0o700)
    owner = data if topology == "standalone" else root
    if topology == "standalone":
        _git_init(owner)
    for repo in {root, owner}:
        _tracking_git(repo, "config", "user.name", "Fixture")
        _tracking_git(repo, "config", "user.email", "fixture@example.invalid")
    (data / ".gitignore").write_text(PROJECT_GITIGNORE)
    install_old_hooks(root)
    bundle = data / ".managed/project-git-hooks.pyz"
    _tracking_git(owner, "add", "-f", str(bundle))
    if not staged:
        _tracking_git(owner, "commit", "-qm", "legacy tracked bundle")
    return root, owner, bundle


@pytest.mark.parametrize("topology", ["standalone", "nested"])
@pytest.mark.parametrize("staged", [False, True])
@pytest.mark.parametrize("check_only", [False, True])
def test_tracked_bundle_reports_untrack_command(
    tmp_path, monkeypatch, capsys, topology, staged, check_only
):
    root, owner, bundle = _tracked_bundle_fixture(tmp_path, monkeypatch, topology, staged)
    index = _tracking_git(owner, "ls-files", "--stage", "-z")
    diff = _tracking_git(owner, "diff", "--cached", "--binary")
    before = bundle.read_bytes()
    capsys.readouterr()
    ctx = InitContext(project_root=root, check_only=check_only)
    step_project_git_hooks(ctx)
    relative = bundle.relative_to(owner).as_posix()
    command = shell_command(["git", "-C", str(owner.resolve()), "rm", "--cached", "--", relative])
    assert command in capsys.readouterr().out
    assert [(r.name, r.status) for r in ctx.results] == [("project_git_hooks", "warn")]
    detail = ctx.results[0].detail
    assert command in detail
    assert "commit its removal" in detail
    assert _tracking_git(owner, "ls-files", "--stage", "-z") == index
    assert _tracking_git(owner, "diff", "--cached", "--binary") == diff
    assert bundle.read_bytes() == before
    assert (root / ".git" / "hooks" / "pre-push").exists() == check_only


@pytest.mark.parametrize("location", ["fresh", "external", "untracked"])
def test_tracked_bundle_advisory_absent_without_index_entry(
    tmp_path, monkeypatch, capsys, location
):
    root = tmp_path / "root"
    root.mkdir()
    _git_init(root)
    data = tmp_path / "external" if location == "external" else root / ".booley"
    if location != "fresh":
        (data / ".managed").mkdir(parents=True)
        (data / ".managed" / BUNDLE_NAME).write_bytes(b"bundle")
    monkeypatch.setenv("BOOLEY_DIR", str(data))
    ctx = InitContext(project_root=root, check_only=True)
    reconcile.step_project_git_hooks(ctx)
    output = capsys.readouterr().out
    assert "rm --cached" not in output
    assert "tracked by Git" not in output
    assert ctx.results[-1].status == ("current" if location == "fresh" else "warn")
    assert (data / ".managed").exists() == (location != "fresh")


@pytest.mark.parametrize("failure", ["timeout", "empty-owner", "index-error", "owner-error"])
def test_tracked_bundle_unexpected_probe_diagnostic_keeps_the_bundle(
    tmp_path, monkeypatch, capsys, failure
):
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    root = tmp_path / "root"
    root.mkdir()
    _git_init(root)
    (root / ".booley").mkdir()
    install_old_hooks(root)
    original = reconcile.subprocess.run

    def fail_probe(args, **kwargs):
        if "--show-toplevel" in args and failure == "timeout":
            raise subprocess.TimeoutExpired(args, 10)
        if "--show-toplevel" in args and failure == "empty-owner":
            return subprocess.CompletedProcess(args, 0, "", "")
        if "--show-toplevel" in args and failure == "owner-error":
            return subprocess.CompletedProcess(args, 128, "", "fatal: detected dubious ownership")
        if "ls-files" in args and failure == "index-error":
            return subprocess.CompletedProcess(args, 128, "", "fatal: corrupt index")
        return original(args, **kwargs)

    monkeypatch.setattr(reconcile.subprocess, "run", fail_probe)
    ctx = InitContext(project_root=root)
    reconcile.step_project_git_hooks(ctx)
    output = capsys.readouterr().out
    assert "Could not inspect" in output
    assert ("dubious ownership" in output) == (failure == "owner-error")
    assert ctx.results[-1].status == "warn"
    assert (root / ".booley/.managed/project-git-hooks.pyz").is_file()
    assert not (root / ".git" / "hooks" / "pre-push").exists()


@pytest.mark.parametrize("selectors", ["ceiling", "all"])
def test_tracked_bundle_advisory_ignores_ambient_git_selectors(
    tmp_path, monkeypatch, capsys, selectors
):
    root, owner, bundle = _tracked_bundle_fixture(tmp_path, monkeypatch, "nested", False)
    foreign = tmp_path / "foreign"
    foreign.mkdir()
    _git_init(foreign)
    install_old_hooks(foreign)
    overrides = {"GIT_CEILING_DIRECTORIES": str(owner)}
    if selectors == "all":
        overrides.update(
            GIT_DIR=str(foreign / ".git"),
            GIT_COMMON_DIR=str(foreign / ".git"),
            GIT_WORK_TREE=str(foreign),
            GIT_INDEX_FILE=str(foreign / ".git/index"),
            GIT_OBJECT_DIRECTORY=str(foreign / ".git/objects"),
            GIT_ALTERNATE_OBJECT_DIRECTORIES=str(foreign / ".git/objects"),
            GIT_PREFIX="foreign/",
            GIT_DISCOVERY_ACROSS_FILESYSTEM="0",
            GIT_ATTR_SOURCE="HEAD",
        )
    capsys.readouterr()
    ctx = InitContext(project_root=root)
    with monkeypatch.context() as ambient:
        for name, value in overrides.items():
            ambient.setenv(name, value)
        step_project_git_hooks(ctx)
    output = capsys.readouterr().out
    relative = bundle.relative_to(owner).as_posix()
    command = shell_command(["git", "-C", str(owner), "rm", "--cached", "--", relative])
    assert command in output
    assert "Could not inspect" not in output
    assert [(r.name, r.status) for r in ctx.results] == [("project_git_hooks", "warn")]
    assert not (root / ".git" / "hooks" / "commit-msg").exists()
    assert (foreign / ".git" / "hooks" / "commit-msg").is_file()
    assert (foreign / ".git" / "hooks" / "pre-push").is_file()
    assert _tracking_git(owner, "ls-files", "--error-unmatch", str(bundle))


def test_tracked_bundle_broken_gitfile_reports_diagnostic(tmp_path, monkeypatch, capsys):
    root, owner, bundle = _tracked_bundle_fixture(tmp_path, monkeypatch, "nested", False)
    (bundle.parent.parent / ".git").write_text(f"gitdir: {tmp_path / 'missing-git-dir'}\n")
    index = _tracking_git(owner, "ls-files", "--stage", "-z")
    capsys.readouterr()
    ctx = InitContext(project_root=root, check_only=True)
    step_project_git_hooks(ctx)
    assert "Could not inspect Git tracking" in capsys.readouterr().out
    assert [r.status for r in ctx.results] == ["warn"]
    assert _tracking_git(owner, "ls-files", "--stage", "-z") == index
    assert bundle.is_file()
