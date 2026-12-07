"""Tests for booley_dir: 3-step Booley Directory discovery."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

from booley.commit_policy.policy import checkout_booley_dir
from booley.core.booley_dir import (
    booley_dir_for_init,
    checkout_booley_dir_relative_to,
    checkout_runtime_dir,
    contains,
    init_booley_dir_scope,
    is_main_checkout,
    main_booley_dir_of,
    reset_cache,
    resolve_authoritative_booley_dir,
    resolve_booley_dir,
    resolve_checkout_booley_dir,
    resolve_common_booley_dir,
)
from booley.core.booley_layout import BooleyLayoutError, layout_metadata
from booley.core.checkout_role import SourceCheckoutProjectError
from booley.runtime.runtime_context import RuntimeLocation
from tests.booley_checkouts_support import (
    commit_all,
    init_repo,
    isolate_git,
    main_project,
    paired_checkout,
    snapshot,
)
from tests.conftest import symlink_or_skip
from tests.project_runtime_git_support import git
from tests.sandbox_venue_fake import place


@pytest.fixture(autouse=True)
def _clear_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Reset the module-level cache before and after each test."""
    reset_cache()
    monkeypatch.chdir(tmp_path)
    yield
    reset_cache()


def write_config(root: Path, text: str) -> None:
    """Write ``root/booley.toml``, creating *root*."""
    root.mkdir(parents=True, exist_ok=True)
    (root / "booley.toml").write_bytes(text.encode("utf-8"))


@pytest.fixture
def source_checkout(tmp_path: Path) -> Path:
    """A Booley source checkout, which can never be a Project."""
    root = tmp_path / "booley-source"
    root.mkdir()
    (root / "pyproject.toml").write_text("[tool.booley]\nsource_checkout = true\n")
    return root


class TestProjectDirForInit:
    def test_uses_selected_checkout_despite_ancestor_env_and_cache(self, tmp_path, monkeypatch):
        ancestor = tmp_path / ".booley"
        ancestor.mkdir()
        child = tmp_path / "child"
        child.mkdir()
        monkeypatch.setenv("BOOLEY_DIR", str(ancestor))
        assert resolve_booley_dir() == ancestor.resolve()

        assert booley_dir_for_init(child) == child.resolve() / ".booley"

    def test_rejects_booley_source_checkout(self, source_checkout):
        with pytest.raises(SourceCheckoutProjectError, match="cannot be initialized"):
            booley_dir_for_init(source_checkout)


class TestEnvVarOverride:
    def test_env_var_nonexistent_warns(self, tmp_path: Path, monkeypatch):
        fake = tmp_path / "does_not_exist"
        monkeypatch.setenv("BOOLEY_DIR", str(fake))
        with pytest.warns(UserWarning, match="does not exist"):
            result = resolve_booley_dir()
        assert result == fake.resolve()

    def test_env_var_takes_precedence_over_sibling(self, tmp_path: Path, monkeypatch):
        env_dir = tmp_path / "env_project"
        env_dir.mkdir()
        monkeypatch.setenv("BOOLEY_DIR", str(env_dir))
        write_config(tmp_path / ".booley", "# Project\n")
        assert resolve_booley_dir() == env_dir.resolve()

    def test_checkout_local_selection_overrides_warmed_global_cache(self, tmp_path, monkeypatch):
        session_dir = tmp_path / "session-project"
        session_dir.mkdir()
        checkout = tmp_path / "ticket-checkout"
        local = checkout / ".booley"
        local.mkdir(parents=True)
        monkeypatch.setenv("BOOLEY_DIR", str(session_dir))
        assert resolve_booley_dir() == session_dir.resolve()

        assert resolve_checkout_booley_dir(checkout) == local.resolve()
        assert checkout_booley_dir_relative_to(checkout) == local.relative_to(checkout)

    def test_checkout_runtime_dir_ignores_session_global_dir(self, tmp_path, monkeypatch):
        selected = tmp_path / "selected"
        selected_project = selected / ".booley"
        selected_project.mkdir(parents=True)
        global_project = tmp_path / "global" / ".booley"
        global_project.mkdir(parents=True)
        monkeypatch.setenv("BOOLEY_DIR", str(global_project))

        assert checkout_runtime_dir(selected) == selected_project / ".runtime"

    def test_checkout_relative_booley_dir_rejects_external_path(self, tmp_path, monkeypatch):
        checkout = tmp_path / "ticket-checkout"
        checkout.mkdir()
        external = tmp_path / "external"
        external.mkdir()
        monkeypatch.setenv("BOOLEY_DIR", str(external))

        with pytest.raises(ValueError, match="outside checkout"):
            checkout_booley_dir_relative_to(checkout)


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
        write_config(tmp_path, f'[project]\ndir = "{value}"\n')

        with pytest.raises(BooleyLayoutError) as exc_info:
            resolve_booley_dir(start=start)
        message = str(exc_info.value)
        assert "[project].dir" in message
        assert str(tmp_path / "booley.toml") in message
        assert ".booley" in message
        assert "delete the key" in message

    def test_malformed_toml_falls_through(self, tmp_path: Path, monkeypatch):
        """Broken booley.toml should fall through to step 2."""
        monkeypatch.delenv("BOOLEY_DIR", raising=False)
        write_config(tmp_path, "INVALID{{{")
        sibling = tmp_path / ".booley"
        write_config(sibling, "# Project\n")

        assert resolve_booley_dir(start=tmp_path) == sibling

    def test_booley_dir_env_ignores_unrelated_cwd_project_dir(self, tmp_path: Path, monkeypatch):
        clean_a = tmp_path / "project_a" / ".booley"
        clean_a.mkdir(parents=True)
        bad_b = tmp_path / "project_b"
        write_config(bad_b, '[project]\ndir = "state"\n')
        monkeypatch.chdir(bad_b)
        monkeypatch.setenv("BOOLEY_DIR", str(clean_a))

        assert resolve_booley_dir() == clean_a.resolve()

    def test_cached_host_selection_refuses_project_dir_added_later(
        self, tmp_path: Path, monkeypatch
    ):
        repo = tmp_path / "repo"
        init_repo(repo)
        state = repo / "state"
        state.mkdir()
        clean_cwd = tmp_path / "elsewhere"
        clean_cwd.mkdir()
        monkeypatch.chdir(clean_cwd)
        monkeypatch.setenv("BOOLEY_DIR", str(state))
        assert resolve_booley_dir() == state.resolve()

        write_config(repo, '[project]\ndir = "state"\n')
        with pytest.raises(BooleyLayoutError, match=r"\[project\]\.dir"):
            resolve_booley_dir()

    @pytest.mark.parametrize("location", ["dot-booley", "external-env"])
    def test_refuses_project_dir_in_dot_booley_and_env_booley_dir(
        self, tmp_path: Path, monkeypatch, location
    ):
        if location == "dot-booley":
            monkeypatch.delenv("BOOLEY_DIR", raising=False)
            dot_booley = tmp_path / ".booley"
            write_config(dot_booley, '[project]\ndir = "state"\n')
            toml_path = dot_booley / "booley.toml"
            with pytest.raises(BooleyLayoutError) as exc_info:
                resolve_booley_dir(start=tmp_path)
        else:
            external = tmp_path / "external_state"
            write_config(external, '[project]\ndir = "state"\n')
            toml_path = external / "booley.toml"
            monkeypatch.setenv("BOOLEY_DIR", str(external))
            with pytest.raises(BooleyLayoutError) as exc_info:
                resolve_booley_dir()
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

    assert resolve_booley_dir(start=subdir) == booley_dir


def test_raises_when_nothing_found(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    with pytest.raises(FileNotFoundError, match="booley init"):
        resolve_booley_dir(start=tmp_path)


class TestSourceCheckoutRefusal:
    def test_stale_state_does_not_turn_source_into_project(
        self, tmp_path, monkeypatch, source_checkout
    ):
        (source_checkout / ".booley").mkdir()
        external = tmp_path / "external-state"
        external.mkdir()
        monkeypatch.setenv("BOOLEY_DIR", str(external))

        with pytest.raises(SourceCheckoutProjectError, match="cannot be initialized"):
            resolve_booley_dir(start=source_checkout)
        with pytest.raises(SourceCheckoutProjectError, match="cannot be initialized"):
            resolve_checkout_booley_dir(source_checkout)

    def test_implicit_cwd_can_select_an_external_project(
        self, tmp_path, monkeypatch, source_checkout
    ):
        external = tmp_path / "external-state"
        external.mkdir()
        monkeypatch.chdir(source_checkout)
        monkeypatch.setenv("BOOLEY_DIR", str(external))

        assert resolve_booley_dir() == external.resolve()

    def test_env_cannot_select_state_inside_source(self, monkeypatch, source_checkout):
        stale = source_checkout / ".booley"
        stale.mkdir()
        monkeypatch.chdir(source_checkout)
        monkeypatch.setenv("BOOLEY_DIR", str(stale))

        with pytest.raises(SourceCheckoutProjectError, match="cannot be initialized"):
            resolve_booley_dir()

    def test_source_checkout_guard_precedes_unrelated_ancestor_layout(self, tmp_path):
        write_config(tmp_path, '[project]\ndir = "state"\n')
        source = tmp_path / "framework"
        init_repo(source)
        (source / "pyproject.toml").write_bytes(b"[tool.booley]\nsource_checkout = true\n")
        with pytest.raises(SourceCheckoutProjectError):
            resolve_booley_dir(source)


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

    def test_rebased_escape_is_denied(self, tmp_path, monkeypatch):
        root, alias, outside = (tmp_path / name for name in ("root", "alias", "outside"))
        for directory in (root, alias, outside):
            directory.mkdir()
        symlink_or_skip(root / "escape", outside, target_is_directory=True)
        (alias / "escape").mkdir()
        alias_roots(monkeypatch, root, alias)
        assert contains(alias / "escape" / "new", booley_dir=root) is None

    @pytest.mark.parametrize("target", ["directory", "escape", "internal"])
    def test_rebased_alias_child_symlink_takes_the_root_target(
        self, tmp_path, monkeypatch, target
    ):
        """``root/input`` links into the alias; the root's own ``target`` has the final say."""
        root, alias, outside = (tmp_path / name for name in ("root", "alias", "outside"))
        for directory in (root, alias / "input", alias / "target", outside, root / "real"):
            directory.mkdir(parents=True)
        symlink_or_skip(root / "input", alias / "target", target_is_directory=True)
        expected = {"directory": root / "target", "escape": None, "internal": root / "real"}
        if target == "directory":
            (root / "target").mkdir()
        else:
            link = outside if target == "escape" else root / "real"
            symlink_or_skip(root / "target", link, target_is_directory=True)
        alias_roots(monkeypatch, root, alias)

        assert contains(alias / "input", booley_dir=root) == expected[target]

    def test_contract_matrix(self, tmp_path, monkeypatch):
        root = tmp_path / "root"
        root.mkdir()
        inside = root / "directory" / "file"
        inside.parent.mkdir()
        inside.write_text("data")
        outside = tmp_path / "outside"
        outside.mkdir()
        alias = tmp_path / "alias"
        symlink_or_skip(alias, root, target_is_directory=True)
        symlink_or_skip(root / "escape", outside, target_is_directory=True)
        symlink_or_skip(root / "internal", inside.parent, target_is_directory=True)
        hardlink = outside / "hardlink"
        hardlink.hardlink_to(inside)
        for candidate, expected in (
            (root, root),
            (inside.parent, inside.parent),
            (inside, inside),
            (alias / "directory" / "file", inside),
            (root / "internal" / "file", inside),
            (root / "missing" / "child", root / "missing" / "child"),
            (outside, None),
            (hardlink, None),
            (root / "escape" / "new", None),
            (alias / "escape" / "new", None),
            (root / ".." / "outside", None),
            (tmp_path / "root-extra" / "file", None),
        ):
            assert contains(candidate, booley_dir=root) == expected
        assert contains(alias / "directory" / "file", booley_dir=alias).samefile(inside)
        monkeypatch.chdir(root)
        assert contains("directory/file", booley_dir=root) == inside
        monkeypatch.setenv("BOOLEY_DIR", str(root))
        assert contains(inside) == inside
        assert contains(inside, booley_dir=tmp_path / "absent") is None

    def test_errors(self, tmp_path, monkeypatch):
        root = tmp_path / "root"
        root.mkdir()
        with pytest.raises(ValueError):
            contains("bad\0path", booley_dir=root)
        monkeypatch.delenv("BOOLEY_DIR", raising=False)
        with pytest.raises(FileNotFoundError, match="booley init"):
            contains(root)  # a failed selection propagates
        original = Path.resolve

        def resolve(path, *args, **kwargs):
            if path == root / "denied":
                raise PermissionError("denied")
            return original(path, *args, **kwargs)

        monkeypatch.setattr(Path, "resolve", resolve)
        assert contains(root / "denied", booley_dir=root) is None
        symlink_or_skip(root / "loop", root / "loop")
        assert contains(root / "loop", booley_dir=root) is None
        monkeypatch.setattr(
            Path, "samefile", lambda *args: (_ for _ in ()).throw(PermissionError("denied"))
        )
        assert contains(root, booley_dir=root) is None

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


@pytest.mark.parametrize("selection", ["environment", "directory"])
def test_observational_resolution_does_not_warm_cache(tmp_path, monkeypatch, selection):
    """A lookup with ``cache_result=False`` leaves the next selection free (#1549)."""
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    selected = tmp_path / "selected"
    directory = selected / ".booley"
    directory.mkdir(parents=True)
    other = tmp_path / "other"
    (other / ".booley").mkdir(parents=True)
    if selection == "environment":
        monkeypatch.setenv("BOOLEY_DIR", str(directory))
    assert resolve_booley_dir(selected, cache_result=False) == directory
    monkeypatch.delenv("BOOLEY_DIR", raising=False)

    assert resolve_booley_dir(other) == other / ".booley"
    assert resolve_booley_dir(selected) == other / ".booley"  # the caching lookup warmed it
    reset_cache()
    assert resolve_booley_dir(selected) == directory


def test_observational_resolution_preserves_existing_selection(tmp_path, monkeypatch):
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    first = tmp_path / "first"
    second = tmp_path / "second"
    for root in (first, second):
        (root / ".booley").mkdir(parents=True)
    expected = resolve_booley_dir(first)
    assert resolve_booley_dir(second, cache_result=False) == expected
    assert resolve_booley_dir(second) == expected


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

    assert resolve_booley_dir(start) == own
    reset_cache()
    assert resolve_common_booley_dir(start) == common
    assert is_main_checkout(start) is (layout == "main")
    for selected in (own, common):
        reset_cache()
        monkeypatch.setenv("BOOLEY_DIR", str(selected))
        assert resolve_common_booley_dir() == common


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

    assert resolve_common_booley_dir(start) == selection
    reset_cache()
    assert is_main_checkout(start) is (layout == "outside-git")
    if layout == "outside-git":
        reset_cache()
        monkeypatch.setenv("BOOLEY_DIR", str(selection))
        assert resolve_common_booley_dir() == selection
        other = tmp_path / "other"
        other.mkdir()
        assert not is_main_checkout(other)
        reset_cache()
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
        reset_cache()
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
                ),
            ),
            (run_key, ("booley_dir_at",)),
            (runtime_git, ("stealth_exclude_names",)),
        )
        for module, names in removed:
            for name in names:
                assert not hasattr(module, name), f"{module.__name__}.{name} still exists"

        root = tmp_path / "root"
        assert checkout_booley_dir(root) == root / ".booley"

    def test_resolve_booley_toml_normalizes_relative_and_parent_segments(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from booley.core.config_paths import resolve_booley_toml

        project_a = tmp_path / "a"
        target_b = tmp_path / "b" / "child"
        write_config(project_a / ".booley", "")
        target_b.mkdir(parents=True)
        monkeypatch.chdir(project_a)
        assert resolve_booley_toml(Path()) == project_a / ".booley" / "booley.toml"

        link = project_a / "link"
        symlink_or_skip(link, target_b, target_is_directory=True)
        assert resolve_booley_toml(link / "..") == project_a / ".booley" / "booley.toml"

    @pytest.mark.skipif(
        sys.platform == "win32", reason="Win32 collapses '..' lexically before symlink resolution"
    )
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


def _assert_symlink_refusal(message: str, entry: Path, target: Path) -> None:
    for expected in (
        str(entry),
        str(target.resolve()),
        "booley init",
        "Versioned Booley Directory",
        "recreate",
    ):
        assert expected in message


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

    assert resolve_booley_dir(start=root) == booley_dir.resolve()
    reset_cache()
    assert resolve_checkout_booley_dir(root) == booley_dir.resolve()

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
    ancestor.mkdir()
    (ancestor / "booley.toml").write_bytes(b"# actual Project\n")
    home = tmp_path / "user"
    init_repo(home)
    (home / ".booley").mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    assert resolve_booley_dir(home) == ancestor


def test_resolvers_refuse_symlinked_booley_dir_with_conversion_steps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Host and Sandbox discovery refuse a symlinked ``.booley`` with conversion steps."""
    isolate_git(tmp_path, monkeypatch)
    project = tmp_path / "project"
    project.mkdir()
    external = tmp_path / "external"
    write_config(external, "[project]\n")
    entry = project / ".booley"
    symlink_or_skip(entry, external, target_is_directory=True)

    from booley.core.booley_dir import BooleyPaths

    for in_sandbox in (False, True):
        if in_sandbox:
            monkeypatch.setenv("BOOLEY_CONTAINER", "1")
        else:
            monkeypatch.delenv("BOOLEY_CONTAINER", raising=False)
        for resolver in (
            resolve_booley_dir,
            resolve_checkout_booley_dir,
            resolve_authoritative_booley_dir,
            BooleyPaths.from_ambient,
            BooleyPaths.for_checkout,
            BooleyPaths.for_authoritative_root,
        ):
            reset_cache()
            with pytest.raises(BooleyLayoutError) as raised:
                resolver(project)
            _assert_symlink_refusal(str(raised.value), entry, external)
        assert (booley_dir_for_init(project), BooleyPaths.for_init(project)) == (
            project.resolve() / ".booley",
            BooleyPaths(
                project.resolve(), project.resolve() / ".booley", project.resolve() / ".booley"
            ),
        )

    # Explicit host BOOLEY_DIR to a real directory still works, including inside a Git repo
    # with a symlinked .booley, and non-Project ~/.booley is ignored.
    reset_cache()
    monkeypatch.setenv("BOOLEY_DIR", str(external))
    assert resolve_booley_dir(project) == external.resolve()
    repo = tmp_path / "symlink-repo"
    init_repo(repo)
    symlink_or_skip(repo / ".booley", external, target_is_directory=True)
    (repo_state := repo / "state").mkdir()
    reset_cache()
    monkeypatch.setenv("BOOLEY_DIR", str(repo_state))
    assert (BooleyPaths.from_ambient(repo), resolve_booley_dir(repo)) == (
        BooleyPaths(repo.resolve(), repo_state.resolve(), repo_state.resolve()),
        repo_state.resolve(),
    )

    reset_cache()
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    fake_home = tmp_path / "home"
    home_state = tmp_path / "home-state"
    fake_home.mkdir()
    home_state.mkdir()
    symlink_or_skip(fake_home / ".booley", home_state, target_is_directory=True)
    empty = fake_home / "empty"
    empty.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home.resolve()))
    with pytest.raises(FileNotFoundError, match="booley init"):
        resolve_booley_dir(start=empty)


def test_no_pin_files_read_or_written_for_symlinked_booley_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No production code or test fixture reads or writes Booley Directory pins."""
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    monkeypatch.delenv("BOOLEY_CONTAINER", raising=False)
    xdg = tmp_path / "xdg"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
    project = tmp_path / "project"
    project.mkdir()
    external = tmp_path / "external"
    write_config(external, "[project]\n")
    entry = project / ".booley"
    symlink_or_skip(entry, external, target_is_directory=True)

    assert not (tmp_path / "pin-config" / "booley" / "booley-dir-pins").exists()
    assert not (xdg / "booley" / "booley-dir-pins").exists()
    assert importlib.util.find_spec("booley.core.booley_dir_pin") is None

    # Leftover corrupt pin files are ignored; discovery reports the symlink refusal.
    pins_dir = xdg / "booley" / "booley-dir-pins"
    pins_dir.mkdir(parents=True)
    (pins_dir / "leftover.json").write_bytes(b"{corrupt")
    with pytest.raises(BooleyLayoutError) as raised:
        resolve_booley_dir(project)
    assert "unreadable" not in str(raised.value)
    _assert_symlink_refusal(str(raised.value), entry, external)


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
        resolve_booley_dir(project)


class TestBooleyPaths:
    """Explicit authority constructors, pure properties, and legacy cache adapters."""

    @pytest.fixture(autouse=True)
    def _clear_booley_dir_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("BOOLEY_DIR", raising=False)

    def test_constructors_runtime_properties_and_contains_are_pure(self, tmp_path: Path) -> None:
        from booley.core.booley_dir import BooleyPaths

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
        assert paths.checkout_runtime_dir == booley.resolve() / ".runtime"
        assert paths.common_runtime_dir == booley.resolve() / ".runtime"
        assert not paths.checkout_runtime_dir.exists()
        assert not paths.common_runtime_dir.exists()
        assert paths.contains(booley / "booley.toml") == booley.resolve() / "booley.toml"
        assert paths.contains(tmp_path / "outside") is None

    @pytest.mark.parametrize("layout", ["snapshot", "paired"])
    def test_linked_worktrees_split_checkout_and_common_state(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, layout: str
    ) -> None:
        from booley.core.booley_dir import BooleyPaths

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
        assert expected.checkout_runtime_dir == (wt / ".booley" / ".runtime").resolve()
        assert expected.common_runtime_dir == (main / ".booley" / ".runtime").resolve()
        assert expected.checkout_runtime_dir != expected.common_runtime_dir
        assert not expected.checkout_runtime_dir.exists()
        assert not expected.common_runtime_dir.exists()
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
        from booley.core.booley_dir import BooleyPaths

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
    def test_authoritative_and_init_ignore_env_and_cache_and_map_common_dir(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        source_checkout: Path,
        ctor_name: str,
    ) -> None:
        from booley.core.booley_dir import BooleyPaths

        isolate_git(tmp_path, monkeypatch)
        main = main_project(tmp_path)
        wt = tmp_path / "wt-uninit"
        git(main, "worktree", "add", "-q", "--detach", str(wt))
        other = tmp_path / "other" / ".booley"
        other.mkdir(parents=True)
        monkeypatch.setenv("BOOLEY_DIR", str(other))
        assert resolve_booley_dir() == other.resolve()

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
        write_config(bad, '[project]\ndir = "state"\n')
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
            assert booley_dir_for_init(wt) == file_entry.resolve()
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
        assert resolve_authoritative_booley_dir(wt) == (wt / ".booley").resolve()

    def test_legacy_resolvers_match_booley_paths_and_preserve_cache_semantics(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from booley.core.booley_dir import BooleyPaths

        isolate_git(tmp_path, monkeypatch)
        main = main_project(tmp_path)
        wt = snapshot(main)
        other = tmp_path / "other"
        (other / ".booley").mkdir(parents=True)
        uninit = tmp_path / "uninit"
        uninit.mkdir()

        assert (
            resolve_booley_dir(wt, cache_result=False) == BooleyPaths.from_ambient(wt).checkout_dir
        )
        assert resolve_booley_dir(other) == BooleyPaths.from_ambient(other).checkout_dir
        assert resolve_booley_dir(wt) == (other / ".booley").resolve()
        assert resolve_common_booley_dir(wt) == (other / ".booley").resolve()
        assert resolve_checkout_booley_dir(uninit) == (other / ".booley").resolve()
        assert main_booley_dir_of(uninit) == (other / ".booley").resolve()

        reset_cache()
        assert resolve_booley_dir(wt) == BooleyPaths.from_ambient(wt).checkout_dir
        reset_cache()
        assert resolve_common_booley_dir(wt) == BooleyPaths.from_ambient(wt).common_dir
        assert resolve_checkout_booley_dir(wt) == BooleyPaths.for_checkout(wt).checkout_dir
        assert main_booley_dir_of(wt) == BooleyPaths.for_checkout(wt).common_dir
        assert (
            resolve_authoritative_booley_dir(uninit)
            == BooleyPaths.for_authoritative_root(uninit).checkout_dir
        )
        assert booley_dir_for_init(uninit) == BooleyPaths.for_init(uninit).checkout_dir

    def test_two_project_isolation_and_conflicting_env(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from booley.core.booley_dir import BooleyPaths

        proj_a, proj_b = tmp_path / "proj_a", tmp_path / "proj_b"
        for root in (proj_a, proj_b):
            (root / ".booley").mkdir(parents=True)
        assert resolve_booley_dir(proj_a) == (proj_a / ".booley").resolve()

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
        write_config(enclosing, '[project]\ndir = "state"\n')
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
        reset_cache()
        assert BooleyPaths.from_ambient() == BooleyPaths(
            project_root=regfile_repo.resolve(),
            checkout_dir=state.resolve(),
            common_dir=state.resolve(),
        )
        assert resolve_booley_dir() == state.resolve()

    def test_hand_written_sandbox_and_init_vs_seed_authority(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from booley.core.booley_dir import BooleyPaths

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
            with pytest.warns(UserWarning, match="does not exist"):
                assert BooleyPaths.from_ambient().checkout_dir == (seed_proj / ".booley").resolve()
