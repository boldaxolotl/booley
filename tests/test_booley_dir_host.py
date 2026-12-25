"""Cases from ``test_booley_dir.py`` that exercise real OS behavior on a Windows host."""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path

import pytest

from booley.core.booley_dir import BooleyPaths, contains
from booley.core.booley_layout import BooleyLayoutError
from tests.booley_checkouts_support import init_repo, isolate_git
from tests.conftest import symlink_or_skip
from tests.test_booley_dir import (
    _isolated_cwd,  # noqa: F401  autouse fixture
    alias_roots,
    write_config,
)


def _assert_symlink_refusal(message: str, entry: Path, target: Path) -> None:
    for expected in (
        str(entry),
        str(target.resolve()),
        "booley init",
        "Project repository",
        "recreate",
    ):
        assert expected in message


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

    for in_sandbox in (False, True):
        if in_sandbox:
            monkeypatch.setenv("BOOLEY_CONTAINER", "1")
        else:
            monkeypatch.delenv("BOOLEY_CONTAINER", raising=False)
        for resolver in (
            BooleyPaths.from_ambient,
            BooleyPaths.for_checkout,
            BooleyPaths.for_authoritative_root,
        ):
            with pytest.raises(BooleyLayoutError) as raised:
                resolver(project)
            _assert_symlink_refusal(str(raised.value), entry, external)
        assert BooleyPaths.for_init(project) == BooleyPaths(
            project.resolve(), project.resolve() / ".booley", project.resolve() / ".booley"
        )

    # Explicit host BOOLEY_DIR to a real directory still works, including inside a Git repo
    # with a symlinked .booley, and non-Project ~/.booley is ignored.
    monkeypatch.setenv("BOOLEY_DIR", str(external))
    assert BooleyPaths.from_ambient(project).checkout_dir == external.resolve()
    repo = tmp_path / "symlink-repo"
    init_repo(repo)
    symlink_or_skip(repo / ".booley", external, target_is_directory=True)
    (repo_state := repo / "state").mkdir()
    monkeypatch.setenv("BOOLEY_DIR", str(repo_state))
    assert BooleyPaths.from_ambient(repo) == BooleyPaths(
        repo.resolve(), repo_state.resolve(), repo_state.resolve()
    )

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
        BooleyPaths.from_ambient(empty)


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
        BooleyPaths.from_ambient(project)
    assert "unreadable" not in str(raised.value)
    _assert_symlink_refusal(str(raised.value), entry, external)


class TestContainment:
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
        assert contains(inside, booley_dir=tmp_path / "absent") is None

    def test_errors(self, tmp_path, monkeypatch):
        root = tmp_path / "root"
        root.mkdir()
        with pytest.raises(ValueError):
            contains("bad\0path", booley_dir=root)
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


class TestCheckoutOwnBooleyDir:
    """Checkout-local Booley Directory helpers are removed; only the hook helper remains."""

    def test_resolve_booley_toml_normalizes_relative_and_parent_segments(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from booley.core.config_paths import resolve_booley_toml

        project_a = tmp_path / "a"
        target_b = tmp_path / "b" / "child"
        write_config(project_a / ".booley", "")
        target_b.mkdir(parents=True)
        monkeypatch.chdir(project_a)
        assert resolve_booley_toml(Path()) == project_a / ".booley" / "config" / "booley.toml"

        link = project_a / "link"
        symlink_or_skip(link, target_b, target_is_directory=True)
        assert resolve_booley_toml(link / "..") == project_a / ".booley" / "config" / "booley.toml"


def test_waiver_cache_recovers_from_unreadable_toml_and_unlistable_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Transient read errors are never cached and an unlistable dir still detects old paths."""
    if os.name != "posix" or os.geteuid() == 0:
        pytest.skip("POSIX non-root permissions required")

    from booley.core import booley_layout

    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    booley = tmp_path / "project" / ".booley"
    (booley / "mywaivers").mkdir(parents=True)
    toml_path = booley / "booley.toml"
    toml_path.write_text(
        '[coverage.waivers]\nanchor = "project_data_repository"\ndirectory = "mywaivers"\n',
        encoding="utf-8",
    )

    toml_path.chmod(0o000)
    try:
        assert booley_layout.configured_project_data_waiver_dirs(booley) == ()
        # booley.toml itself is still an old layout marker, while the unreadable
        # waiver dir is not yet known until permissions are restored.
        before = booley_layout.old_layout_error(booley)
        assert before is not None and "mywaivers/" not in before.remaining
    finally:
        toml_path.chmod(0o644)

    assert booley_layout.configured_project_data_waiver_dirs(booley) == ("mywaivers",)
    after = booley_layout.old_layout_error(booley)
    assert after is not None and "mywaivers/" in after.remaining

    # Execute-only directory: os.scandir fails with PermissionError, so
    # old_layout_error falls back to direct path probes and still refuses.
    booley.chmod(0o111)
    try:
        unlisted = booley_layout.old_layout_error(booley)
        assert unlisted is not None and "mywaivers/" in unlisted.remaining
    finally:
        booley.chmod(0o755)
