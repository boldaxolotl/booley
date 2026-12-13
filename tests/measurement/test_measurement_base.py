"""The Base of a measured commit: default, --base normalization, changed files, edits."""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path

import pytest

from booley.measurement.base import (
    BaseChoice,
    BaseError,
    ChangedFile,
    ChangedFiles,
    SubmoduleChange,
    amber_reasons,
    changed_files,
    config_edits,
    is_config_or_waiver,
    resolve_base,
)
from booley.runtime.pinned_history import FileCommitError, commit_file
from tests.runtime.test_commit_export import (
    FAKE_OID,
    add_gitlink,
    commit_all,
    git,
    make_submodule,
    new_repository,
    write,
)


def with_origin(repository: Path) -> None:
    """Push ``main`` to a bare ``origin`` and make it the remote default branch."""
    origin = repository.parent / "origin.git"
    git(repository.parent, "init", "--bare", "-q", str(origin))
    git(repository, "remote", "add", "origin", str(origin))
    git(repository, "push", "-q", "origin", "main")
    git(repository, "remote", "set-head", "origin", "main")


def branch_commit(repository: Path, branch: str, start: str, name: str) -> str:
    """Commit one new file on a new *branch* cut from *start*."""
    git(repository, "checkout", "-q", "-b", branch, start)
    write(repository / name, f"{name}\n")
    return commit_all(repository, name)


def test_default_base_is_the_merge_base_with_the_remote_default_branch(tmp_path: Path) -> None:
    repo = new_repository(tmp_path / "repo")
    write(repo / "rtl.v", "rtl\n")
    pushed = commit_all(repo, "pushed")
    with_origin(repo)
    write(repo / "local_only.v", "x\n")
    commit_all(repo, "local main moves on, unpushed")
    head = branch_commit(repo, "feature", "main", "f.v")

    base = resolve_base(repo, head)

    assert base.commit == pushed  # local main (one commit later) would give a later base
    assert base.choice is BaseChoice.REMOTE_DEFAULT
    assert base.requested is None
    assert base.no_base is None


def test_default_base_falls_back_to_local_main_without_origin_head(tmp_path: Path) -> None:
    repo = new_repository(tmp_path / "repo")
    write(repo / "rtl.v", "rtl\n")
    fork = commit_all(repo)
    head = branch_commit(repo, "feature", "main", "f.v")

    base = resolve_base(repo, head)

    assert (base.commit, base.choice) == (fork, BaseChoice.LOCAL_MAIN)


def _on_the_default_branch(repo: Path) -> str:
    head = commit_all(repo)
    with_origin(repo)
    return head


def _without_a_default_branch(repo: Path) -> str:
    head = commit_all(repo)
    git(repo, "branch", "-m", "trunk")
    return head


def _unrelated_history(repo: Path) -> str:
    commit_all(repo)
    git(repo, "checkout", "-q", "--orphan", "unrelated")
    write(repo / "other.v", "other\n")
    return commit_all(repo, "unrelated root")


@pytest.mark.parametrize(
    ("setup", "choice", "reason"),
    [
        (_on_the_default_branch, BaseChoice.REMOTE_DEFAULT, "is its own base"),
        (_without_a_default_branch, None, "^neither origin/HEAD nor local main exists$"),
        (_unrelated_history, BaseChoice.LOCAL_MAIN, "local main shares no history"),
    ],
)
def test_no_base_says_why(
    tmp_path: Path, setup: Callable[[Path], str], choice: BaseChoice | None, reason: str
) -> None:
    repo = new_repository(tmp_path / "repo")
    write(repo / "rtl.v", "rtl\n")
    head = setup(repo)

    base = resolve_base(repo, head)

    assert (base.commit, base.choice) == (None, choice)
    assert base.no_base is not None and re.search(reason, base.no_base)


def test_base_on_another_branch_is_normalized_to_the_merge_base_naming_both_commits(
    tmp_path: Path,
) -> None:
    repo = new_repository(tmp_path / "repo")
    write(repo / "rtl.v", "rtl\n")
    fork = commit_all(repo)
    other = branch_commit(repo, "other", fork, "o.v")
    head = branch_commit(repo, "feature", fork, "f.v")

    normalized = resolve_base(repo, head, requested=other)
    as_given = resolve_base(repo, head, requested="main")
    own = resolve_base(repo, fork, requested="feature")

    assert (normalized.commit, normalized.requested) == (fork, other)
    assert normalized.choice is BaseChoice.NORMALIZED
    assert (as_given.commit, as_given.requested) == (fork, fork)  # main is the merge-base
    assert as_given.choice is BaseChoice.REQUESTED
    assert own.commit is None  # a descendant --base leaves the commit as its own base


def test_base_that_is_not_a_commit_or_shares_no_history_is_an_error_naming_it(
    tmp_path: Path,
) -> None:
    repo = new_repository(tmp_path / "repo")
    write(repo / "rtl.v", "rtl\n")
    head = commit_all(repo)
    git(repo, "checkout", "-q", "--orphan", "unrelated")
    write(repo / "other.v", "other\n")
    commit_all(repo, "unrelated root")

    for requested, message in (
        ("no-such-revision", "not a commit"),
        ("unrelated", "shares no history"),
    ):
        with pytest.raises(BaseError, match=rf"--base {requested}: {message}"):
            resolve_base(repo, head, requested=requested)


def test_file_changed_only_on_the_default_branch_after_the_fork_is_not_listed(
    tmp_path: Path,
) -> None:
    repo = new_repository(tmp_path / "repo")
    write(repo / "a.v", "a\n")
    write(repo / "b.v", "b\n")
    fork = commit_all(repo)
    git(repo, "checkout", "-q", "-b", "feature")
    write(repo / "a.v", "a changed on the branch\n")
    head = commit_all(repo, "branch edit")
    git(repo, "checkout", "-q", "main")
    write(repo / "b.v", "b changed on main\n")
    commit_all(repo, "main moves on")

    base = resolve_base(repo, head)
    changed = changed_files(repo, base.commit or "", head)

    assert base.commit == fork
    assert [file.path for file in changed.files] == ["a.v"]


def test_constraint_edit_is_marked(tmp_path: Path) -> None:
    repo = new_repository(tmp_path / "repo")
    write(repo / "rtl.v", "rtl\n")
    write(repo / "clk.SDC", "create_clock 10\n")
    write(repo / "gone.xdc", "set_property\n")
    fork = commit_all(repo)
    git(repo, "checkout", "-q", "-b", "feature")
    write(repo / "rtl.v", "rtl2\n")
    write(repo / "clk.SDC", "create_clock 5\n")
    write(repo / "new.xdc", "set_property 2\n")
    (repo / "gone.xdc").unlink()
    head = commit_all(repo)

    changed = changed_files(repo, fork, head)

    assert changed.files == (
        ChangedFile("clk.SDC", "M", constraint=True),
        ChangedFile("gone.xdc", "D", constraint=True),
        ChangedFile("new.xdc", "A", constraint=True),
        ChangedFile("rtl.v", "M", constraint=False),
    )
    assert changed.submodules == ()


def test_submodule_bump_is_one_entry_naming_both_commits_and_its_file_count(
    tmp_path: Path,
) -> None:
    parent, _, sub_pin, _ = make_submodule(tmp_path)
    fork = commit_all(parent)
    sub = parent / "sub"
    write(sub / "lib.v", "lib v2\n")
    write(sub / "extra.v", "extra\n")
    sub_head = commit_all(sub, "move sub")
    head = commit_all(parent, "bump sub")

    changed = changed_files(parent, fork, head)

    assert changed.files == ()
    assert changed.submodules == (
        SubmoduleChange("sub", sub_pin, sub_head, ("sub/extra.v", "sub/lib.v")),
    )


def test_added_and_removed_submodule_list_the_files_of_the_side_that_exists(
    tmp_path: Path,
) -> None:
    parent, _, sub_pin, _ = make_submodule(tmp_path)
    with_sub = commit_all(parent)
    git(parent, "rm", "-q", "-f", "--cached", "sub")
    without_sub = commit_all(parent, "drop sub", staged_only=True)
    names = ("sub/.gitmodules", "sub/inner", "sub/lib.v")  # a nested gitlink is one path

    added = changed_files(parent, without_sub, with_sub)
    removed = changed_files(parent, with_sub, without_sub)

    assert added.submodules == (SubmoduleChange("sub", None, sub_pin, names),)
    assert removed.submodules == (SubmoduleChange("sub", sub_pin, None, names),)


def test_submodule_without_objects_has_an_unknown_count(tmp_path: Path) -> None:
    repo = new_repository(tmp_path / "repo")
    write(repo / "top.v", "top\n")
    git(repo, "add", "top.v")
    add_gitlink(repo, "libs/core")
    fork = commit_all(repo, staged_only=True)
    add_gitlink(repo, "libs/core", "b" * 40)
    head = commit_all(repo, staged_only=True)

    changed = changed_files(repo, fork, head)

    assert changed.submodules == (SubmoduleChange("libs/core", FAKE_OID, "b" * 40, None),)


def test_config_edits_match_booley_config_and_waiver_files() -> None:
    from booley.measurement.base import ProtectedPaths

    changed = ChangedFiles(
        tuple(
            ChangedFile(name, "M", constraint=False)
            for name in (
                "booley.toml",
                ".booley/metrics.toml",
                ".booley/config/metrics.toml",
                ".booley/config/waivers/sim.toml",
                "coverage-waivers/top.toml",
                "rtl.v",
            )
        ),
        (),
    )
    protected = ProtectedPaths(("coverage-waivers/",), (".booley", ".booley/config"))

    old_layout = ProtectedPaths()
    assert is_config_or_waiver("booley.toml", old_layout)
    assert is_config_or_waiver(".booley/metrics.toml", old_layout)
    assert is_config_or_waiver(".booley/waivers/sim.toml", old_layout)
    assert not is_config_or_waiver(".booley/config/metrics.toml", old_layout)
    assert not is_config_or_waiver("metrics.toml", old_layout)
    edits = config_edits(changed, protected)
    assert edits == (
        "booley.toml",
        ".booley/metrics.toml",
        ".booley/config/metrics.toml",
        ".booley/config/waivers/sim.toml",
        "coverage-waivers/top.toml",
    )
    assert amber_reasons(edits, protected) == ["metrics.toml changed", "coverage waivers changed"]


@pytest.mark.parametrize(
    ("config_dir", "anchor", "expected_prefix"),
    [
        (".booley", "rtl_repository", "coverage-waivers/"),
        (".booley", "project_data_repository", ".booley/coverage-waivers/"),
        (".booley/config", "rtl_repository", "coverage-waivers/"),
        (".booley/config", "project_data_repository", ".booley/config/coverage-waivers/"),
    ],
    ids=[
        ".booley-rtl_repository",
        ".booley-project_data_repository",
        ".booley/config-rtl_repository",
        ".booley/config-project_data_repository",
    ],
)
def test_protected_paths_read_the_waiver_directory_of_either_layout(
    tmp_path: Path, config_dir: str, anchor: str, expected_prefix: str
) -> None:
    from booley.measurement.base import ProtectedPaths, protected_paths

    repo = new_repository(tmp_path / "repo")
    write(
        repo / config_dir / "booley.toml",
        f'[project]\n[coverage.waivers]\nanchor = "{anchor}"\ndirectory = "coverage-waivers"\n',
    )
    write(repo / expected_prefix / "top.toml", "# waiver\n")
    head = commit_all(repo, "custom waivers")

    got = protected_paths(repo, head, None)
    assert got == ProtectedPaths((expected_prefix,), (config_dir,))
    assert is_config_or_waiver(f"{expected_prefix}top.toml", got)
    assert amber_reasons((f"{expected_prefix}top.toml",), got) == ["coverage waivers changed"]
    with pytest.raises(FileCommitError, match="not a file"):
        commit_file(repo, head, expected_prefix.rstrip("/"))


@pytest.mark.parametrize(
    ("base_dir", "commit_dir", "expected", "expected_prefixes"),
    [
        (None, ".booley", (".booley",), (".booley/waivers-new/",)),
        (None, ".booley/config", (".booley", ".booley/config"), (".booley/config/waivers-new/",)),
        (
            ".booley/config",
            ".booley",
            (".booley", ".booley/config"),
            (".booley/config/waivers-old/", ".booley/waivers-new/"),
        ),
    ],
    ids=["pre-booley-base", "pre-booley-base-moved", "moved-back"],
)
def test_protected_paths_hold_the_config_folder_of_both_sides(
    tmp_path: Path,
    base_dir: str | None,
    commit_dir: str,
    expected: tuple[str, ...],
    expected_prefixes: tuple[str, ...],
) -> None:
    from booley.measurement.base import protected_paths

    repo = new_repository(tmp_path / "repo")
    write(repo / "top.v", "top\n")
    if base_dir is not None:
        write(
            repo / base_dir / "booley.toml",
            '[project]\n[coverage.waivers]\nanchor = "project_data_repository"\n'
            'directory = "waivers-old"\n',
        )
    base = commit_all(repo, "base")
    git(repo, "rm", "-rq", "--ignore-unmatch", ".booley")
    write(
        repo / commit_dir / "booley.toml",
        '[project]\n[coverage.waivers]\nanchor = "project_data_repository"\n'
        'directory = "waivers-new"\n',
    )
    head = commit_all(repo, "head")

    got = protected_paths(repo, head, base)
    assert got.config_dirs == expected
    assert got.waiver_prefixes == expected_prefixes
    for prefix in expected_prefixes:
        assert is_config_or_waiver(f"{prefix}x.toml", got)
        assert amber_reasons((f"{prefix}x.toml",), got) == ["coverage waivers changed"]
