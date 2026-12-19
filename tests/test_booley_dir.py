"""Tests for booley_dir: 3-step Booley Directory discovery."""

from __future__ import annotations

import os
import shutil
import warnings
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from booley.core import booley_dir as booley_dir_module
from booley.core import booley_dir_parts
from booley.core.booley_dir import BooleyPaths, contains, init_booley_dir_scope, is_main_checkout
from booley.core.booley_dir_parts import FLOW_REPORTS, JOB_LOGS
from booley.core.booley_layout import BooleyLayoutError, OldBooleyLayoutError, layout_metadata
from booley.core.checkout_role import SourceCheckoutProjectError
from booley.runtime.project_discovery import discover_project_root
from booley.runtime.runtime_context import RuntimeLocation
from tests.booley_checkouts_support import (
    commit_all,
    committed_linked_worktree,
    init_repo,
    isolate_git,
    main_project,
    paired_checkout,
    snapshot,
)
from tests.conftest import symlink_or_skip
from tests.project_runtime_git_support import git
from tests.sandbox_venue_fake import place
from tests.sharing_error_support import no_retry_delay, sharing_error


@pytest.fixture(autouse=True)
def _isolated_cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Run each test from its own directory."""
    monkeypatch.chdir(tmp_path)


def write_config(root: Path, text: str) -> None:
    """Write ``root/config/booley.toml``, creating its parent directory."""
    config = root / "config"
    config.mkdir(parents=True, exist_ok=True)
    (config / "booley.toml").write_bytes(text.encode("utf-8"))


@pytest.fixture
def source_checkout(tmp_path: Path) -> Path:
    """A Booley source checkout, which can never be a Project."""
    root = tmp_path / "booley-source"
    root.mkdir()
    (root / "pyproject.toml").write_text("[tool.booley]\nsource_checkout = true\n")
    return root


class TestProjectDirForInit:
    def test_uses_selected_checkout_despite_ancestor_env(self, tmp_path, monkeypatch):
        ancestor = tmp_path / ".booley"
        ancestor.mkdir()
        child = tmp_path / "child"
        child.mkdir()
        monkeypatch.setenv("BOOLEY_DIR", str(ancestor))
        assert BooleyPaths.from_ambient().checkout_dir == ancestor.resolve()

        assert BooleyPaths.for_init(child).checkout_dir == child.resolve() / ".booley"

    def test_rejects_booley_source_checkout(self, source_checkout):
        with pytest.raises(SourceCheckoutProjectError, match="cannot be initialized"):
            BooleyPaths.for_init(source_checkout)


class TestEnvVarOverride:
    def test_env_var_nonexistent_warns(self, tmp_path: Path, monkeypatch):
        fake = tmp_path / "does_not_exist"
        monkeypatch.setenv("BOOLEY_DIR", str(fake))
        with pytest.warns(UserWarning, match="does not exist"):
            result = BooleyPaths.from_ambient().checkout_dir
        assert result == fake.resolve()

    def test_env_var_takes_precedence_over_sibling(self, tmp_path: Path, monkeypatch):
        env_dir = tmp_path / "env_project"
        env_dir.mkdir()
        monkeypatch.setenv("BOOLEY_DIR", str(env_dir))
        write_config(tmp_path / ".booley", "# Project\n")
        assert BooleyPaths.from_ambient().checkout_dir == env_dir.resolve()


class TestBooleyToml:
    @pytest.mark.parametrize("spelling", ["relative", "absolute", "booley-dir-env"])
    def test_dir_in_walked_up_toml(self, tmp_path: Path, monkeypatch, spelling):
        project_d = tmp_path / "custom_project"
        project_d.mkdir()
        start = tmp_path / "sub"
        start.mkdir()
        if spelling == "booley-dir-env":
            monkeypatch.setenv("BOOLEY_DIR", str(project_d))
            value = "custom_project"
        else:
            monkeypatch.delenv("BOOLEY_DIR", raising=False)
            value = project_d.as_posix() if spelling == "absolute" else "custom_project"
        (tmp_path / "booley.toml").write_bytes(f'[project]\ndir = "{value}"\n'.encode())

        with pytest.raises(BooleyLayoutError) as exc_info:
            BooleyPaths.from_ambient(start)
        message = str(exc_info.value)
        assert "[project].dir" in message
        assert str(tmp_path / "booley.toml") in message
        assert ".booley" in message
        assert "delete the key" in message

    def test_malformed_toml_falls_through(self, tmp_path: Path, monkeypatch):
        """Broken booley.toml should fall through to step 2."""
        monkeypatch.delenv("BOOLEY_DIR", raising=False)
        (tmp_path / "booley.toml").write_bytes(b"INVALID{{{")
        sibling = tmp_path / ".booley"
        write_config(sibling, "# Project\n")

        assert BooleyPaths.from_ambient(tmp_path).checkout_dir == sibling

    def test_booley_dir_env_ignores_unrelated_cwd_project_dir(self, tmp_path: Path, monkeypatch):
        clean_a = tmp_path / "project_a" / ".booley"
        clean_a.mkdir(parents=True)
        bad_b = tmp_path / "project_b"
        bad_b.mkdir()
        (bad_b / "booley.toml").write_bytes(b'[project]\ndir = "state"\n')
        monkeypatch.chdir(bad_b)
        monkeypatch.setenv("BOOLEY_DIR", str(clean_a))

        assert BooleyPaths.from_ambient().checkout_dir == clean_a.resolve()

    def test_host_selection_refuses_project_dir_added_later(self, tmp_path: Path, monkeypatch):
        repo = tmp_path / "repo"
        init_repo(repo)
        state = repo / "state"
        state.mkdir()
        clean_cwd = tmp_path / "elsewhere"
        clean_cwd.mkdir()
        monkeypatch.chdir(clean_cwd)
        monkeypatch.setenv("BOOLEY_DIR", str(state))
        assert BooleyPaths.from_ambient().checkout_dir == state.resolve()

        (repo / "booley.toml").write_bytes(b'[project]\ndir = "state"\n')
        with pytest.raises(BooleyLayoutError, match=r"\[project\]\.dir"):
            BooleyPaths.from_ambient()

    @pytest.mark.parametrize("location", ["dot-booley", "external-env"])
    def test_refuses_project_dir_in_dot_booley_and_env_booley_dir(
        self, tmp_path: Path, monkeypatch, location
    ):
        if location == "dot-booley":
            monkeypatch.delenv("BOOLEY_DIR", raising=False)
            dot_booley = tmp_path / ".booley"
            write_config(dot_booley, '[project]\ndir = "state"\n')
            toml_path = dot_booley / "config" / "booley.toml"
            with pytest.raises(BooleyLayoutError) as exc_info:
                BooleyPaths.from_ambient(tmp_path)
        else:
            external = tmp_path / "external_state"
            write_config(external, '[project]\ndir = "state"\n')
            toml_path = external / "config" / "booley.toml"
            monkeypatch.setenv("BOOLEY_DIR", str(external))
            with pytest.raises(BooleyLayoutError) as exc_info:
                BooleyPaths.from_ambient()
        message = str(exc_info.value)
        assert "[project].dir" in message
        assert str(toml_path) in message
        assert "delete the key" in message


def test_walk_up_finds_booley_directory(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    booley_dir = tmp_path / ".booley"
    write_config(booley_dir, "# Project\n")
    subdir = tmp_path / "sub" / "deep"
    subdir.mkdir(parents=True)

    assert BooleyPaths.from_ambient(subdir).checkout_dir == booley_dir


def test_raises_when_nothing_found(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    with pytest.raises(FileNotFoundError, match="booley init"):
        BooleyPaths.from_ambient(tmp_path)


class TestSourceCheckoutRefusal:
    def test_stale_state_does_not_turn_source_into_project(
        self, tmp_path, monkeypatch, source_checkout
    ):
        (source_checkout / ".booley").mkdir()
        external = tmp_path / "external-state"
        external.mkdir()
        monkeypatch.setenv("BOOLEY_DIR", str(external))

        with pytest.raises(SourceCheckoutProjectError, match="cannot be initialized"):
            BooleyPaths.from_ambient(source_checkout)
        with pytest.raises(SourceCheckoutProjectError, match="cannot be initialized"):
            BooleyPaths.for_checkout(source_checkout)

    def test_implicit_cwd_can_select_an_external_project(
        self, tmp_path, monkeypatch, source_checkout
    ):
        external = tmp_path / "external-state"
        external.mkdir()
        monkeypatch.chdir(source_checkout)
        monkeypatch.setenv("BOOLEY_DIR", str(external))

        assert BooleyPaths.from_ambient().checkout_dir == external.resolve()

    def test_env_cannot_select_state_inside_source(self, monkeypatch, source_checkout):
        stale = source_checkout / ".booley"
        stale.mkdir()
        monkeypatch.chdir(source_checkout)
        monkeypatch.setenv("BOOLEY_DIR", str(stale))

        with pytest.raises(SourceCheckoutProjectError, match="cannot be initialized"):
            BooleyPaths.from_ambient()

    def test_source_checkout_guard_precedes_unrelated_ancestor_layout(self, tmp_path):
        (tmp_path / "booley.toml").write_bytes(b'[project]\ndir = "state"\n')
        source = tmp_path / "framework"
        init_repo(source)
        (source / "pyproject.toml").write_bytes(b"[tool.booley]\nsource_checkout = true\n")
        with pytest.raises(SourceCheckoutProjectError):
            BooleyPaths.from_ambient(source)


def alias_roots(monkeypatch: pytest.MonkeyPatch, root: Path, alias: Path) -> None:
    """Make *root* and *alias* one directory under two spellings, like two mounts of it."""
    original = Path.samefile
    monkeypatch.setattr(
        Path, "samefile", lambda p, q: {p, Path(q)} == {root, alias} or original(p, q)
    )


class TestContainment:
    def test_nonlexical_directory_identity(self, tmp_path, monkeypatch):
        root, alias = tmp_path / "selected", tmp_path / "alias"
        for directory in (root, alias):
            (directory / "inputs").mkdir(parents=True)
            (directory / "inputs" / "file").write_text("data")
        alias_roots(monkeypatch, root, alias)
        candidate = alias / "inputs" / "file"
        assert not candidate.resolve().is_relative_to(root.resolve())
        assert contains(candidate, booley_dir=root) == root / "inputs" / "file"
        assert contains(root / "inputs" / "file", booley_dir=alias) == alias / "inputs" / "file"

    def test_inaccessible_candidate_stat(self, tmp_path, monkeypatch):
        root = tmp_path / "root"
        root.mkdir()
        candidate = root / "denied"
        original = Path.stat

        def stat(path, *args, **kwargs):
            if path == candidate:
                raise PermissionError("denied")
            return original(path, *args, **kwargs)

        monkeypatch.setattr(Path, "stat", stat)
        assert contains(candidate, booley_dir=root) is None


def _mapped_checkout(tmp_path: Path, layout: str) -> tuple[Path, Path, Path]:
    """Return (start, the checkout's own Booley Directory, the Main Booley Directory)."""
    main = main_project(tmp_path)
    if layout == "snapshot":
        checkout = snapshot(main)
        (checkout / "sub").mkdir()
        return checkout / "sub", checkout / ".booley", main / ".booley"
    checkout = paired_checkout(main) if layout == "paired" else main
    return checkout, checkout / ".booley", main / ".booley"


@pytest.mark.parametrize("layout", ["main", "snapshot", "paired"])
def test_common_booley_dir_maps_every_checkout_to_main(tmp_path, monkeypatch, layout):
    """The Common resolver reaches the Main Booley Directory from any checkout (#2600)."""
    isolate_git(tmp_path, monkeypatch)
    start, own, common = _mapped_checkout(tmp_path, layout)

    assert BooleyPaths.from_ambient(start).checkout_dir == own
    assert BooleyPaths.from_ambient(start).common_dir == common
    assert is_main_checkout(start) is (layout == "main")
    # A command started inside `.booley/` (for `paired`, one with leftover metadata).
    monkeypatch.delenv("RTL_PROJECT_ROOT", raising=False)
    assert BooleyPaths.from_ambient(own).common_dir == common
    assert discover_project_root(own) == own.parent
    for selected in (own, common):
        monkeypatch.setenv("BOOLEY_DIR", str(selected))
        assert BooleyPaths.from_ambient().common_dir == common


def _unmapped_selection(tmp_path: Path, layout: str) -> tuple[Path, Path]:
    """Return (start, selection) for a layout with no Main Booley Directory to map to."""
    if layout == "stray":
        worktree = snapshot(main_project(tmp_path))
        stray = worktree / "elsewhere"
        write_config(stray, "")
        return worktree, stray
    if layout == "outside-git":
        start = tmp_path / "plain"
    elif layout == "unreadable-git":
        start = tmp_path / "stale"
        start.mkdir()
        (start / ".git").write_text(f"gitdir: {tmp_path / 'gone' / 'worktrees' / 'x'}\n")
    elif layout == "main-without-booley-dir":
        main = tmp_path / "main"
        init_repo(main)
        (main / "README.md").write_text("fixture\n", encoding="utf-8")
        commit_all(main)
        start = tmp_path / "linked"
        git(main, "worktree", "add", "-q", "--detach", str(start))
    else:
        bare = tmp_path / "bare.git"
        git(tmp_path, "clone", "-q", "--bare", str(main_project(tmp_path)), str(bare))
        start = tmp_path / "bare-wt"
        git(bare, "worktree", "add", "-q", "--detach", str(start))
    write_config(start / ".booley", "")
    return start, start / ".booley"


@pytest.mark.parametrize(
    "layout",
    ["outside-git", "unreadable-git", "stray", "main-without-booley-dir", "bare-repository"],
)
def test_common_booley_dir_keeps_a_selection_it_cannot_map(tmp_path, monkeypatch, layout):
    isolate_git(tmp_path, monkeypatch)
    start, selection = _unmapped_selection(tmp_path, layout)
    if layout == "stray":
        monkeypatch.setenv("BOOLEY_DIR", str(selection))

    assert BooleyPaths.from_ambient(start).common_dir == selection
    assert is_main_checkout(start) is (layout == "outside-git")
    if layout == "outside-git":
        monkeypatch.setenv("BOOLEY_DIR", str(selection))
        assert BooleyPaths.from_ambient().common_dir == selection
        other = tmp_path / "other"
        other.mkdir()
        assert not is_main_checkout(other)
        monkeypatch.delenv("BOOLEY_DIR")
        assert not is_main_checkout(other)  # no Project at all


def test_only_the_selected_projects_checkout_is_its_main_checkout(tmp_path, monkeypatch):
    """A clone nested in the Project must not record over the selected Project (#5959)."""
    isolate_git(tmp_path, monkeypatch)
    main = main_project(tmp_path)
    nested = main / "deps" / "ip"
    nested.mkdir(parents=True)
    init_repo(nested)
    external = tmp_path / "state"
    write_config(external, "")

    for selection, project, other in ((main / ".booley", main, nested), (external, main, None)):
        monkeypatch.setenv("BOOLEY_DIR", str(selection))
        assert is_main_checkout(project)
        if other is not None:
            assert not is_main_checkout(other)


class TestCheckoutOwnBooleyDir:
    """Checkout-local Booley Directory helpers are removed; only the hook helper remains."""

    def test_checkout_local_helpers_and_outside_error_are_removed(self, tmp_path: Path) -> None:
        from booley.core import booley_dir as core_booley_dir
        from booley.measurement import run_key
        from booley.runtime import git as runtime_git

        removed = (
            (
                core_booley_dir,
                (
                    "BooleyDirOutsideCheckoutError",
                    "own_booley_dir",
                    "own_booley_dir_relative",
                    "booley_dir_relative",
                    "own_booley_dir_repo_path",
                    "in_checkout_booley_dir",
                    "sandbox_booley_dir",
                    "_cache",
                    "reset_cache",
                    "resolve_booley_dir",
                    "resolve_checkout_booley_dir",
                    "resolve_authoritative_booley_dir",
                    "resolve_common_booley_dir",
                    "main_booley_dir_of",
                    "booley_dir_for_init",
                    "runtime_dir",
                    "checkout_runtime_dir",
                    "committed_project_scope",
                    "_input_projects",
                    "checkout_booley_dir_relative_to",
                    "_resolve_ambient_cached",
                    "_resolve_checkout_cached",
                ),
            ),
            (run_key, ("booley_dir_at",)),
            (runtime_git, ("stealth_exclude_names",)),
        )
        for module, names in removed:
            for name in names:
                assert not hasattr(module, name), f"{module.__name__}.{name} still exists"

    def test_is_main_checkout_preserves_symlink_parent_traversal(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        isolate_git(tmp_path, monkeypatch)
        main = main_project(tmp_path)
        worktree = snapshot(main)
        sub = worktree / "sub"
        sub.mkdir()
        link = main / "link"
        symlink_or_skip(link, sub, target_is_directory=True)

        assert not is_main_checkout(link / "..")


def test_pre_0_5_layout_artifacts_do_not_block_current_resolution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pre-0.5 layout leftovers do not block resolving a current ``.booley`` directory."""
    from booley.core.booley_layout import git_common_directory

    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    monkeypatch.setenv("BOOLEY_PROJECT_DIR", str(tmp_path / ".booley_project"))
    root = tmp_path / "project"
    booley_dir = root / ".booley"
    write_config(booley_dir, "# current\n")
    (root / ".booley_project").mkdir()
    (booley_dir / "project").mkdir()
    journal = layout_metadata(root) / "directory-migration.json"
    journal.parent.mkdir(parents=True, exist_ok=True)
    journal.write_bytes(b"{}\n")

    assert BooleyPaths.from_ambient(root).checkout_dir == booley_dir.resolve()
    assert BooleyPaths.for_checkout(root).checkout_dir == booley_dir.resolve()

    broken_wt = tmp_path / "broken-wt"
    broken_wt.mkdir()
    missing_admin = (tmp_path / ".booley_project" / "worktrees" / "old").as_posix()
    (broken_wt / ".git").write_bytes(f"gitdir: {missing_admin}\n".encode())
    assert git_common_directory(broken_wt) == Path(missing_admin).resolve()


def test_home_watcher_state_is_not_adopted_even_with_dotfiles_repository(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    ancestor = tmp_path / ".booley"
    write_config(ancestor, "# actual Project\n")
    home = tmp_path / "user"
    init_repo(home)
    (home / ".booley").mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    assert BooleyPaths.from_ambient(home).checkout_dir == ancestor

    # An old-layout ancestor above a non-project ~/.booley is still validated and refused.
    (ancestor / "booley.toml").write_bytes(b"# old layout\n")
    with pytest.raises(OldBooleyLayoutError):
        BooleyPaths.from_ambient(home)


def _separate_git_dir_project(tmp_path: Path) -> Path:
    """A Project whose full repository lives outside it, so Common state stays in it."""
    project = tmp_path / "project"
    storage = tmp_path / "storage" / "worktrees" / "project.git"
    storage.parent.mkdir(parents=True)
    git(tmp_path, "init", "-q", f"--separate-git-dir={storage}", str(project))
    write_config(project / ".booley", "")
    return project


def _old_layout_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> tuple[Callable[[], BooleyPaths], Path, list[str]]:
    """Return (resolve, the old Booley Directory, its old paths) for one selection *case*."""
    isolate_git(tmp_path, monkeypatch)
    old = [".runtime/sim-runs/", "measurements/", "metrics.toml"]
    if case == "linked-worktree-main":
        main = main_project(tmp_path)
        worktree = snapshot(main)
        booley = main / ".booley"
        (booley / ".runtime" / "sim-runs").mkdir(parents=True)
        (booley / "measurements").mkdir()
        (booley / "metrics.toml").write_bytes(b"")
        # The worktree's Common state routes to main, so its own old names are not read.
        (worktree / ".booley" / "measurements").mkdir()
        return (lambda: BooleyPaths.for_checkout(worktree)), booley, old
    if case == "home-project":
        home = tmp_path / "user"
        booley = home / ".booley"
        write_config(booley, "")
        (home / "src").mkdir()
        monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
        (booley / "flow-reports").mkdir()
        old.append("flow-reports/")
        start = home / "src"
    elif case in ("booley-dir-selection", "booley-dir-link"):
        booley = tmp_path / "state"
        write_config(booley, "")
        selection = booley
        if case == "booley-dir-link":
            selection = tmp_path / "state-link"
            symlink_or_skip(selection, booley, target_is_directory=True)
        monkeypatch.setenv("BOOLEY_DIR", str(selection))
        start = None
    elif case == "separate-git-dir":
        start = _separate_git_dir_project(tmp_path)
        booley = start / ".booley"
    else:
        project = tmp_path / "project"
        booley = project / ".booley"
        write_config(booley, "[project]\ndir = 'elsewhere'\n" if case == "project-dir-key" else "")
        start = project
    (booley / ".runtime" / "sim-runs").mkdir(parents=True)
    (booley / "measurements").mkdir()
    (booley / "metrics.toml").write_bytes(b"")
    return (lambda: BooleyPaths.from_ambient(start)), booley, old


@pytest.mark.parametrize(
    "case",
    [
        "checkout",
        "home-project",
        "booley-dir-selection",
        "booley-dir-link",
        "linked-worktree-main",
        "project-dir-key",
        "separate-git-dir",
    ],
)
def test_old_build_paths_refuse_every_selection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """Old Build and Common paths refuse before any config is read, whatever selected them."""
    resolve, booley, old = _old_layout_start(tmp_path, monkeypatch, case)

    with pytest.raises(OldBooleyLayoutError) as raised:
        resolve()

    assert raised.value.booley_dir.resolve() == booley.resolve()
    message = str(raised.value)
    assert "booley doctor" in message and "Booley Directory layout" in message
    assert any(str(path) in message for path in (booley, booley.resolve()))
    assert all(path in message for path in old)
    assert "[project].dir" not in message


def test_layout_classification_ignores_home_state_and_fresh_checkouts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Home state however spelled, fresh layouts, Common paths and linked folders never refuse."""
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    home = tmp_path / "user"
    (home / ".booley" / ".runtime" / "sim-runs").mkdir(parents=True)
    (home / ".booley" / "common").mkdir(parents=True)
    (home / ".booley" / "build").mkdir(parents=True)
    (home / "src").mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    with pytest.raises(FileNotFoundError):
        BooleyPaths.from_ambient(home / "src")
    monkeypatch.chdir(home / "src")
    monkeypatch.setenv("BOOLEY_DIR", "../.booley")  # the same home state, spelled relative
    booley_dir_module.require_supported_layout(home / "src")
    monkeypatch.delenv("BOOLEY_DIR")

    # An old-layout Project at ~/.booley is refused like any other old-layout Project.
    (home / ".booley" / "booley.toml").write_bytes(b"")
    with pytest.raises(OldBooleyLayoutError) as home_old:
        BooleyPaths.from_ambient(home / "src")
    assert "booley.toml" in home_old.value.remaining
    (home / ".booley" / "booley.toml").unlink()
    shutil.rmtree(home / ".booley" / ".runtime")
    # A current-layout Project at ~/.booley/config/booley.toml is accepted.
    write_config(home / ".booley", "")
    assert BooleyPaths.from_ambient(home / "src").checkout_dir == (home / ".booley").resolve()

    project = tmp_path / "project"
    booley = project / ".booley"
    write_config(booley, "")
    booley_dir_module.create_build_folder(booley)
    (booley / "common" / ".runtime" / "compiler-cache").mkdir(parents=True)
    assert BooleyPaths.from_ambient(project).checkout_dir == booley.resolve()
    # A folder linked elsewhere is not the Booley Directory's: its old-named
    # content is never reported, so no step can delete through the link.
    outside = tmp_path / "outside"
    (outside / "setup").mkdir(parents=True)
    symlink_or_skip(booley / "tmp", outside, target_is_directory=True)
    assert BooleyPaths.from_ambient(project).checkout_dir == booley.resolve()


def test_half_moved_layout_names_the_paths_left(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Booley Directory holding ``build/`` beside old paths is half-moved and names them."""
    from booley.core import booley_layout

    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    project = tmp_path / "project"
    booley = project / ".booley"
    write_config(booley, "")
    booley_dir_module.create_build_folder(booley)
    (booley / "tmp" / "doctor").mkdir(parents=True)
    (booley / ".runtime").mkdir()
    (booley / ".runtime" / "t3-serve.log").write_bytes(b"log\n")

    with pytest.raises(BooleyLayoutError) as raised:
        BooleyPaths.from_ambient(project)

    message = str(raised.value)
    assert "half-moved" in message and "booley doctor" in message
    assert "tmp/doctor/" in message and ".runtime/t3-serve.log" in message
    shutil.rmtree(booley / "build")
    error = booley_layout.old_layout_error(booley)
    assert error is not None and "half-moved" not in str(error)

    # build/ beside only old Common paths is not half-moved; common/ beside them is.
    shutil.rmtree(booley / "tmp")
    shutil.rmtree(booley / ".runtime")
    (booley / "reviews").mkdir()
    booley_dir_module.create_build_folder(booley)
    error = booley_layout.old_layout_error(booley)
    assert error is not None and error.remaining == ("reviews/",) and error.moved == ()
    (booley / "common").mkdir()
    error = booley_layout.old_layout_error(booley)
    assert error is not None and error.moved == ("common",)
    assert "half-moved" in str(error) and "reviews/" in str(error)


def test_linked_worktree_pre_move_branch_refuses_with_rebase_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A linked worktree on a pre-move branch refuses with rebase advice; post-move keeps steps."""
    isolate_git(tmp_path, monkeypatch)
    main = main_project(tmp_path)
    worktree = snapshot(main)
    wt_booley = worktree / ".booley"

    # Pre-move branch: old .booley/booley.toml, no config/booley.toml.
    shutil.rmtree(wt_booley / "config")
    (wt_booley / "booley.toml").write_bytes(b"")
    with pytest.raises(OldBooleyLayoutError) as pre_move:
        BooleyPaths.for_checkout(worktree)
    assert pre_move.value.linked_worktree_rebase is True
    assert "rebase" in str(pre_move.value).lower()
    assert "booley.toml" in pre_move.value.remaining

    # Post-move branch with only old Build state: normal refusal, no rebase message.
    (wt_booley / "booley.toml").unlink()
    write_config(wt_booley, "")
    (wt_booley / "flow-reports").mkdir()
    with pytest.raises(OldBooleyLayoutError) as build_only:
        BooleyPaths.for_checkout(worktree)
    assert build_only.value.linked_worktree_rebase is False
    assert "rebase" not in str(build_only.value).lower()
    assert "flow-reports/" in build_only.value.remaining

    # Migrated branch with current config plus an untracked old config file: actionable, not rebase.
    shutil.rmtree(wt_booley / "flow-reports")
    (wt_booley / "metrics.toml").write_bytes(b"")
    with pytest.raises(OldBooleyLayoutError) as migrated_leftover:
        BooleyPaths.for_checkout(worktree)
    assert migrated_leftover.value.linked_worktree_rebase is False
    assert "rebase" not in str(migrated_leftover.value).lower()
    assert "metrics.toml" in migrated_leftover.value.remaining


def _waiver_cfg(anchor: str, directory: str) -> str:
    return f'[coverage.waivers]\nanchor = "{anchor}"\ndirectory = "{directory}"\n'


def test_old_layout_detects_configured_project_data_waiver_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Old, half-moved, and collision project_data_repository waiver dirs are detected."""
    from booley.core import booley_layout

    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    booley = tmp_path / "old" / ".booley"
    (booley / "coverage-waivers").mkdir(parents=True)
    (booley / "booley.toml").write_bytes(
        _waiver_cfg("project_data_repository", "coverage-waivers").encode()
    )
    err = booley_layout.old_layout_error(booley)
    assert err is not None and "coverage-waivers/" in err.remaining and err.moved == ()
    assert err.destination("coverage-waivers/").pattern == "config/coverage-waivers/"

    write_config(booley, _waiver_cfg("project_data_repository", "coverage-waivers"))
    (booley / "booley.toml").unlink()
    err = booley_layout.old_layout_error(booley)
    assert err is not None and err.remaining == ("coverage-waivers/",) and err.moved == ("config",)
    (booley / "config" / "coverage-waivers").mkdir()
    err = booley_layout.old_layout_error(booley)
    assert err is not None and err.collisions == ("coverage-waivers/",)


def test_old_layout_collapses_overlapping_and_flags_ambiguous_waiver_dirs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Overlapping old/new waiver configs collapse; config-prefixed and symlink leaves are safe."""
    from booley.core import booley_layout

    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    overlap = tmp_path / "overlap" / ".booley"
    (overlap / "coverage" / "waivers").mkdir(parents=True)
    write_config(overlap, _waiver_cfg("project_data_repository", "coverage"))
    (overlap / "booley.toml").write_bytes(
        _waiver_cfg("project_data_repository", "coverage/waivers").encode()
    )
    err = booley_layout.old_layout_error(overlap)
    assert (
        err is not None
        and "coverage/" in err.remaining
        and "coverage/waivers/" not in err.remaining
    )

    amb = tmp_path / "ambiguous" / ".booley"
    write_config(amb, _waiver_cfg("project_data_repository", "config/waivers"))
    (amb / "config" / "waivers").mkdir(parents=True)
    err = booley_layout.old_layout_error(amb)
    assert err is not None and err.ambiguous_waiver_dirs == ("config/waivers",)
    with pytest.raises(OldBooleyLayoutError):
        BooleyPaths.from_ambient(amb.parent)


def test_old_layout_ignores_non_refused_and_symlink_leaf_waiver_dirs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Non-refused waiver paths and symlinked leaf directories are classified safely."""
    from booley.core import booley_layout

    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    for name, anchor, directory, setup in (
        ("rtl", "rtl_repository", "coverage-waivers", "dir"),
        ("reserved-common", "project_data_repository", "common/waivers", "dir"),
        ("reserved-runtime", "project_data_repository", "runtime", "dir"),
        ("regular-file", "project_data_repository", "coverage-waivers", "file"),
        ("migrated", "project_data_repository", "coverage-waivers", "config-dir"),
    ):
        case_booley = tmp_path / name / ".booley"
        write_config(case_booley, _waiver_cfg(anchor, directory))
        target = case_booley / ("config" if setup == "config-dir" else "") / directory
        if setup == "file":
            target.write_bytes(b"not a dir\n")
        else:
            target.mkdir(parents=True, exist_ok=True)
        assert booley_layout.old_layout_error(case_booley) is None, name

    outside = tmp_path / "outside"
    outside.mkdir()
    linked = tmp_path / "linked-leaf" / ".booley"
    write_config(linked, _waiver_cfg("project_data_repository", "waivers"))
    symlink_or_skip(linked / "waivers", outside, target_is_directory=True)
    assert booley_layout.old_layout_error(linked) is None

    amb_link = tmp_path / "ambiguous-link" / ".booley"
    write_config(amb_link, _waiver_cfg("project_data_repository", "config/waivers"))
    (amb_link / "config" / "waivers").mkdir(parents=True)
    (amb_link / "config" / "config").mkdir()
    symlink_or_skip(
        amb_link / "config" / "config" / "waivers",
        amb_link / "config" / "waivers",
        target_is_directory=True,
    )
    err = booley_layout.old_layout_error(amb_link)
    assert err is not None and err.ambiguous_waiver_dirs == ("config/waivers",)


def test_embedded_booley_source_checkout_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Booley source checkout embedded at ``.booley/`` is still refused."""
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    project = tmp_path / "project"
    embedded = project / ".booley"
    embedded.mkdir(parents=True)
    (embedded / "pyproject.toml").write_text("[tool.booley]\nsource_checkout = true\n")

    with pytest.raises(BooleyLayoutError, match="unsupported Booley source checkout"):
        BooleyPaths.from_ambient(project)


class TestBooleyPaths:
    """Explicit authority constructors and pure properties."""

    @pytest.fixture(autouse=True)
    def _clear_booley_dir_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("BOOLEY_DIR", raising=False)

    def test_constructors_runtime_properties_and_contains_are_pure(self, tmp_path: Path) -> None:
        project = tmp_path / "project"
        booley = project / ".booley"
        booley.mkdir(parents=True)
        expected = BooleyPaths(
            project_root=project.resolve(),
            checkout_dir=booley.resolve(),
            common_dir=booley.resolve(),
        )
        resolved = (
            BooleyPaths.from_ambient(project),
            BooleyPaths.for_checkout(project),
            BooleyPaths.for_authoritative_root(project),
            BooleyPaths.for_init(project),
        )
        assert set(resolved) == {expected}
        paths = resolved[0]
        assert paths.path(booley_dir_parts.BUILD) == booley.resolve() / "build"
        assert not paths.path(booley_dir_parts.BUILD).exists()
        assert paths.contains(booley / "booley.toml") == booley.resolve() / "booley.toml"
        assert paths.contains(tmp_path / "outside") is None

    @pytest.mark.parametrize("layout", ["snapshot", "paired"])
    def test_linked_worktrees_split_checkout_and_common_state(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, layout: str
    ) -> None:
        isolate_git(tmp_path, monkeypatch)
        main = main_project(tmp_path)
        wt = snapshot(main) if layout == "snapshot" else paired_checkout(main)
        start = wt / "sub" if layout == "snapshot" else wt
        start.mkdir(exist_ok=True)
        expected = BooleyPaths(
            project_root=wt.resolve(),
            checkout_dir=(wt / ".booley").resolve(),
            common_dir=(main / ".booley").resolve(),
        )
        assert BooleyPaths.from_ambient(start) == expected
        assert BooleyPaths.for_checkout(wt) == expected
        assert BooleyPaths.for_authoritative_root(wt) == expected
        assert BooleyPaths.for_init(wt) == expected
        assert expected.path(booley_dir_parts.BUILD) == (wt / ".booley" / "build").resolve()
        assert not expected.path(booley_dir_parts.BUILD).exists()
        assert expected.contains(wt / ".booley" / "local.toml") == (
            (wt / ".booley" / "local.toml").resolve()
        )
        assert expected.contains(main / ".booley" / "shared.toml") is None
        assert contains(main / ".booley" / "shared.toml", booley_dir=expected.common_dir) == (
            (main / ".booley" / "shared.toml").resolve()
        )

    def test_external_env_booley_dir_sets_project_root_none(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        external = tmp_path / "external_state"
        external.mkdir()
        checkout = tmp_path / "checkout"
        checkout.mkdir()
        monkeypatch.setenv("BOOLEY_DIR", str(external))

        ambient = BooleyPaths.from_ambient(checkout)
        assert ambient == BooleyPaths(
            project_root=None, checkout_dir=external.resolve(), common_dir=external.resolve()
        )
        assert BooleyPaths.for_checkout(checkout) == ambient

        monkeypatch.delenv("BOOLEY_DIR", raising=False)
        with pytest.raises(FileNotFoundError, match="booley init"):
            BooleyPaths.for_checkout(checkout)

        (checkout / ".booley").mkdir()
        assert BooleyPaths.from_ambient(checkout).project_root == checkout.resolve()

    @pytest.mark.parametrize("ctor_name", ["for_authoritative_root", "for_init"])
    def test_authoritative_and_init_ignore_env_and_map_common_dir(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        source_checkout: Path,
        ctor_name: str,
    ) -> None:
        isolate_git(tmp_path, monkeypatch)
        main = main_project(tmp_path)
        wt = tmp_path / "wt-uninit"
        git(main, "worktree", "add", "-q", "--detach", str(wt))
        other = tmp_path / "other" / ".booley"
        other.mkdir(parents=True)
        monkeypatch.setenv("BOOLEY_DIR", str(other))
        assert BooleyPaths.from_ambient().checkout_dir == other.resolve()

        ctor = getattr(BooleyPaths, ctor_name)
        assert ctor(wt) == BooleyPaths(
            project_root=wt.resolve(),
            checkout_dir=(wt / ".booley").resolve(),
            common_dir=(main / ".booley").resolve(),
        )
        assert not (wt / ".booley").exists()

        plain = tmp_path / "plain"
        plain.mkdir()
        assert ctor(plain) == BooleyPaths(
            project_root=plain.resolve(),
            checkout_dir=(plain / ".booley").resolve(),
            common_dir=(plain / ".booley").resolve(),
        )
        with pytest.raises(SourceCheckoutProjectError):
            ctor(source_checkout)
        bad = tmp_path / "bad"
        bad.mkdir()
        (bad / "booley.toml").write_bytes(b'[project]\ndir = "state"\n')
        with pytest.raises(BooleyLayoutError, match=r"\[project\]\.dir"):
            ctor(bad)

        # Regular-file .booley is refused by authoritative resolution, while init keeps
        # returning the prospective path for init's own layout check.
        file_entry = wt / ".booley"
        file_entry.write_bytes(b"not a dir\n")
        if ctor_name == "for_authoritative_root":
            with pytest.raises(BooleyLayoutError, match="unsafe Booley Directory"):
                ctor(wt)
        else:
            assert ctor(wt) == BooleyPaths(
                project_root=wt.resolve(),
                checkout_dir=file_entry.resolve(),
                common_dir=(main / ".booley").resolve(),
            )
        file_entry.unlink()

        # Unreadable main/.booley falls back to checkout_dir instead of leaking PermissionError.
        real_exists = Path.exists
        marker = (main / ".booley").resolve()

        def deny_main(path: Path) -> bool:
            if path == marker:
                raise PermissionError(13, "Permission denied", str(path))
            return real_exists(path)

        monkeypatch.setattr(Path, "exists", deny_main)
        assert ctor(wt) == BooleyPaths(
            project_root=wt.resolve(),
            checkout_dir=(wt / ".booley").resolve(),
            common_dir=(wt / ".booley").resolve(),
        )

    def test_two_project_isolation_and_conflicting_env(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        proj_a, proj_b = tmp_path / "proj_a", tmp_path / "proj_b"
        for root in (proj_a, proj_b):
            (root / ".booley").mkdir(parents=True)
        assert BooleyPaths.from_ambient(proj_b).checkout_dir == (proj_b / ".booley").resolve()
        assert BooleyPaths.from_ambient(proj_a).checkout_dir == (proj_a / ".booley").resolve()
        assert BooleyPaths.for_checkout(proj_b).checkout_dir == (proj_b / ".booley").resolve()

        monkeypatch.setenv("BOOLEY_DIR", str(proj_a / ".booley"))
        assert BooleyPaths.from_ambient(proj_b).checkout_dir == (proj_a / ".booley").resolve()
        assert BooleyPaths.for_checkout(proj_b).checkout_dir == (proj_b / ".booley").resolve()
        assert (
            BooleyPaths.for_authoritative_root(proj_b).checkout_dir
            == (proj_b / ".booley").resolve()
        )
        assert BooleyPaths.for_init(proj_b).checkout_dir == (proj_b / ".booley").resolve()

        # Nested non-Git Project under a Git repo with [project].dir does not inspect enclosing repo.
        isolate_git(tmp_path, monkeypatch)
        enclosing = tmp_path / "enclosing"
        init_repo(enclosing)
        (enclosing / "booley.toml").write_bytes(b'[project]\ndir = "state"\n')
        nested = enclosing / "sub"
        (nested / ".booley").mkdir(parents=True)
        assert BooleyPaths.for_checkout(nested).common_dir == (nested / ".booley").resolve()

        # Explicit BOOLEY_DIR inside a Git repo with a regular-file .booley works from start=None.
        regfile_repo = tmp_path / "regfile_repo"
        init_repo(regfile_repo)
        (regfile_repo / ".booley").write_bytes(b"not a dir\n")
        state = regfile_repo / "state"
        state.mkdir()
        monkeypatch.setenv("BOOLEY_DIR", str(state))
        assert BooleyPaths.from_ambient() == BooleyPaths(
            project_root=regfile_repo.resolve(),
            checkout_dir=state.resolve(),
            common_dir=state.resolve(),
        )

    def test_hand_written_sandbox_and_init_vs_seed_authority(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        place(monkeypatch, RuntimeLocation.HAND_WRITTEN_SANDBOX)
        ancestor = tmp_path / "ancestor"
        (ancestor / ".booley").mkdir(parents=True)
        local_proj = tmp_path / "local_proj"
        (local_proj / ".booley").mkdir(parents=True)
        seed_proj = ancestor / "child"
        seed_proj.mkdir()
        external = tmp_path / "external"
        external.mkdir()

        monkeypatch.setenv("BOOLEY_DIR", str(external))
        assert BooleyPaths.from_ambient(local_proj) == BooleyPaths(
            project_root=None, checkout_dir=external.resolve(), common_dir=external.resolve()
        )
        assert BooleyPaths.for_checkout(local_proj).checkout_dir == (
            (local_proj / ".booley").resolve()
        )
        assert BooleyPaths.for_checkout(seed_proj).checkout_dir == external.resolve()
        assert BooleyPaths.for_init(seed_proj).checkout_dir == (seed_proj / ".booley").resolve()
        assert (
            BooleyPaths.for_authoritative_root(seed_proj).checkout_dir
            == (seed_proj / ".booley").resolve()
        )

        monkeypatch.delenv("BOOLEY_DIR", raising=False)
        assert BooleyPaths.for_checkout(seed_proj).checkout_dir == (ancestor / ".booley").resolve()
        assert BooleyPaths.for_init(seed_proj).checkout_dir == (seed_proj / ".booley").resolve()
        with init_booley_dir_scope(seed_proj) as scoped:
            assert scoped == (seed_proj / ".booley").resolve()
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                assert BooleyPaths.from_ambient().checkout_dir == (seed_proj / ".booley").resolve()
            assert [str(w.message) for w in caught] == []
            with monkeypatch.context() as mp, pytest.warns(UserWarning, match="does not exist"):
                mp.setenv("BOOLEY_DIR", str(tmp_path / "other_missing"))
                BooleyPaths.from_ambient()
        monkeypatch.setenv("BOOLEY_DIR", str(scoped))
        with pytest.warns(UserWarning, match="does not exist"):
            BooleyPaths.from_ambient()
        with pytest.raises(RuntimeError), init_booley_dir_scope(seed_proj):
            raise RuntimeError("boom")
        with pytest.warns(UserWarning, match="does not exist"):
            BooleyPaths.from_ambient()


@pytest.mark.parametrize("folder", ["build", "common"])
@pytest.mark.parametrize("state", ["absent", "without-gitignore", "removed-booley-dir"])
def test_build_folder_is_created_holding_its_gitignore(
    tmp_path: Path, state: str, folder: str
) -> None:
    """``build/`` and ``common/`` never exist without their ``.gitignore`` of ``*`` (ADR 0111).

    A gone Booley Directory stays gone.
    """
    project = tmp_path / "project"
    booley = project / ".booley"
    booley.mkdir(parents=True)
    paths = BooleyPaths(project_root=project, checkout_dir=booley, common_dir=booley)
    if folder == "build":
        entry, other, own = FLOW_REPORTS, JOB_LOGS, booley_dir_parts.BUILD
        prepare, create = paths.build_path, booley_dir_module.create_build_folder
        refusal = "not Build Booley State"
    else:
        entry, other = booley_dir_parts.MEASUREMENTS, FLOW_REPORTS
        own = booley_dir_parts.COMMON_FOLDER
        prepare, create = paths.common_path, booley_dir_module.create_common_folder
        refusal = "not Common Booley State"
    created = booley / folder
    if state == "without-gitignore":
        created.mkdir()
        (created / "kept.txt").write_bytes(b"kept\n")
    if state == "removed-booley-dir":
        booley.rmdir()
        with pytest.raises(FileNotFoundError):
            prepare(entry)
        assert not booley.exists()
        return

    prepared = prepare(entry)

    assert prepared == entry.under(booley) and prepared.parent == created
    assert not prepared.exists()  # only the folder itself is created
    assert (created / ".gitignore").read_bytes() == b"*\n"
    assert create(booley) == created  # idempotent
    assert sorted(child.name for child in booley.iterdir()) == [folder]  # no staging left
    if state == "without-gitignore":
        assert (created / "kept.txt").read_bytes() == b"kept\n"
    with pytest.raises(ValueError, match=refusal):
        prepare(other)
    with pytest.raises(ValueError, match=refusal):
        prepare(own)


def test_build_folder_loses_a_race_to_another_creator_and_refuses_a_non_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A concurrent creator's ``build/`` is kept; a file or dangling link named ``build`` refuses."""
    booley = tmp_path / ".booley"
    booley.mkdir()
    build = booley / "build"
    real_rename = Path.rename

    def other_creator_wins(self: Path, target: Path) -> Path:
        build.mkdir()
        (build / "theirs").write_bytes(b"x")
        return real_rename(self, target)

    monkeypatch.setattr(Path, "rename", other_creator_wins)
    assert booley_dir_module.create_build_folder(booley) == build
    monkeypatch.undo()
    assert sorted(entry.name for entry in build.iterdir()) == [".gitignore", "theirs"]
    assert sorted(entry.name for entry in booley.iterdir()) == ["build"]

    other = tmp_path / "other"
    other.mkdir()
    (other / "build").write_bytes(b"not a folder")
    with pytest.raises(OSError):
        booley_dir_module.create_build_folder(other)
    assert (other / "build").read_bytes() == b"not a folder"
    assert sorted(entry.name for entry in other.iterdir()) == ["build"]


# Looked up by name when called, so a missing creator fails the test, not its collection.
_SELF_IGNORING_FOLDERS = pytest.mark.parametrize(
    ("creator", "name"),
    [("create_build_folder", "build"), ("create_t3_worktrees_folder", "t3-worktrees")],
    ids=["build", "t3-worktrees"],
)


@_SELF_IGNORING_FOLDERS
@pytest.mark.parametrize("existing", [False, True], ids=["new", "without-gitignore"])
def test_build_folder_never_recreates_a_booley_directory_removed_while_staging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, creator: str, name: str, existing: bool
) -> None:
    """A Booley Directory removed after the staging file or folder appears stays removed."""
    create: Callable[[Path], Path] = getattr(booley_dir_module, creator)
    booley = tmp_path / ".booley"
    booley.mkdir()
    if existing:
        (booley / name).mkdir()
        real_open = os.open
        removed: list[Path] = []

        def removed_before_staging(path: str | Path, *args: Any, **kwargs: Any) -> int:
            if not removed and Path(path).name.startswith("..gitignore."):
                removed.append(Path(path))
                shutil.rmtree(booley)
            return real_open(path, *args, **kwargs)

        monkeypatch.setattr(os, "open", removed_before_staging)
    else:
        real_mkdtemp = booley_dir_module.tempfile.mkdtemp

        def removed_after_staging(**kwargs: str) -> str:
            staging = real_mkdtemp(**kwargs)
            shutil.rmtree(booley)
            return staging

        monkeypatch.setattr(booley_dir_module.tempfile, "mkdtemp", removed_after_staging)
    with pytest.raises(FileNotFoundError):
        create(booley)
    assert not booley.exists()


@_SELF_IGNORING_FOLDERS
def test_build_folder_refuses_a_dangling_link_and_keeps_a_linked_folder(
    tmp_path: Path, creator: str, name: str
) -> None:
    """A dangling link is never replaced; a link to a folder gains the ``.gitignore``."""
    create: Callable[[Path], Path] = getattr(booley_dir_module, creator)
    booley = tmp_path / ".booley"
    booley.mkdir()
    symlink_or_skip(booley / name, tmp_path / "missing", target_is_directory=True)
    with pytest.raises(OSError):
        create(booley)
    assert (booley / name).is_symlink()
    assert not (tmp_path / "missing").exists()
    assert sorted(entry.name for entry in booley.iterdir()) == [name]

    target = tmp_path / "elsewhere"
    target.mkdir()
    (booley / name).unlink()
    symlink_or_skip(booley / name, target, target_is_directory=True)
    assert create(booley) == booley / name
    assert (target / ".gitignore").read_bytes() == b"*\n"

    missing = tmp_path / "absent" / ".booley"
    with pytest.raises(FileNotFoundError):
        create(missing)
    assert not missing.parent.exists()


@pytest.mark.parametrize(
    "gitignore", [None, b"!t1/\n", b"*\n", "link"], ids=["absent", "wrong", "right", "link"]
)
def test_t3_worktrees_folder_gets_its_gitignore_and_keeps_registered_worktrees(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, gitignore: bytes | str | None
) -> None:
    """``t3-worktrees/`` ignores itself; its registered worktrees stay intact (ADR 0111)."""
    isolate_git(tmp_path, monkeypatch)
    root = tmp_path / "project"
    folder = root / ".booley" / "t3-worktrees"
    worktree = committed_linked_worktree(root, folder / "t1", monkeypatch, os.environ["PATH"])
    outside = tmp_path / "outside-gitignore"
    outside.write_bytes(b"*")
    if gitignore == "link":
        symlink_or_skip(folder / ".gitignore", outside)
    elif isinstance(gitignore, bytes):
        (folder / ".gitignore").write_bytes(gitignore)

    assert booley_dir_module.create_t3_worktrees_folder(root / ".booley") == folder

    assert not (folder / ".gitignore").is_symlink()
    assert (folder / ".gitignore").read_bytes() == b"*\n"
    assert outside.read_bytes() == b"*"
    assert git(root, "status", "--porcelain") == ""
    listed = git(root, "worktree", "list", "--porcelain").splitlines()
    registered = [
        Path(line.removeprefix("worktree ")).resolve()
        for line in listed
        if line.startswith("worktree ")
    ]
    assert worktree.resolve() in registered
    assert (worktree / "fixture.txt").read_bytes() == b"fixture\n"
    assert git(worktree, "status", "--porcelain") == ""
    assert sorted(entry.name for entry in folder.iterdir()) == [".gitignore", "t1"]
    assert sorted(entry.name for entry in (root / ".booley").iterdir()) == ["t3-worktrees"]


@_SELF_IGNORING_FOLDERS
def test_self_ignoring_folder_keeps_a_gitignore_without_a_newline_and_replaces_a_pipe(
    tmp_path: Path, creator: str, name: str
) -> None:
    """A regular ``*`` file is already right; a pipe is replaced and never read."""
    create: Callable[[Path], Path] = getattr(booley_dir_module, creator)
    booley = tmp_path / ".booley"
    gitignore = booley / name / ".gitignore"
    gitignore.parent.mkdir(parents=True)
    gitignore.write_bytes(b"*")
    create(booley)
    assert gitignore.read_bytes() == b"*"

    if not hasattr(os, "mkfifo"):
        pytest.skip("needs a FIFO")
    gitignore.unlink()
    os.mkfifo(gitignore)
    create(booley)
    assert gitignore.read_bytes() == b"*\n"


@_SELF_IGNORING_FOLDERS
def test_self_ignoring_folder_repairs_a_gitignore_a_reader_holds_open_on_windows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, creator: str, name: str
) -> None:
    """A transient Windows sharing violation while replacing ``.gitignore`` is retried."""
    create: Callable[[Path], Path] = getattr(booley_dir_module, creator)
    booley = tmp_path / ".booley"
    gitignore = booley / name / ".gitignore"
    gitignore.parent.mkdir(parents=True)
    gitignore.write_bytes(b"!wrong\n")
    no_retry_delay(monkeypatch)
    real_replace = Path.replace
    refused: list[Path] = []

    def held_once(self: Path, target: Path) -> Path:
        if not refused:
            refused.append(self)
            raise sharing_error()
        return real_replace(self, target)

    monkeypatch.setattr(Path, "replace", held_once)
    create(booley)
    assert len(refused) == 1
    assert gitignore.read_bytes() == b"*\n"
    assert sorted(entry.name for entry in gitignore.parent.iterdir()) == [".gitignore"]
