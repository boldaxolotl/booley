"""Directory migration moves only worktrees whose submodules can move with them."""

import argparse
import os
from pathlib import Path

import pytest

from booley.harness.init_cmd import run_init
from booley.runtime.platform_paths import run_captured_bounded
from booley.runtime.worktree_relocation import WorktreeRelocationError, submodule_paths
from tests.fake_docker_executable import install_fake_docker
from tests.git_support import git
from tests.subprocess_budget import SUBPROCESS_TIMEOUT_S

_WINDOWS_DOCKER = pytest.mark.skipif(
    os.name == "nt",
    reason="the fake docker is docker.cmd, which a bare `docker` spawn cannot find on Windows: "
    "the runner's own docker.exe, with no daemon, answers the Sandbox inventory instead",
)


@pytest.mark.parametrize(
    "layout", ["native", pytest.param("standalone", marks=_WINDOWS_DOCKER), "broken", "unsafe"]
)
def test_init_check_moves_only_worktrees_with_standalone_submodules(
    tmp_path, monkeypatch, capsys, layout
):
    install_fake_docker(
        tmp_path / "bin", monkeypatch, {}
    )  # no live Sandboxes, whatever the host runs
    dependency, root = tmp_path / "dependency", tmp_path / "root"
    for repository in (dependency, root):
        repository.mkdir()
        git(repository, "init", "-q", "-b", "main")
        git(repository, "commit", "-q", "--allow-empty", "-m", "base")
    git(root, "-c", "protocol.file.allow=always", "submodule", "add", str(dependency), "ip")
    git(root, "commit", "-qm", "submodule")
    worktree = root / ".booley_project" / "worktrees" / "one"
    git(root, "worktree", "add", "--detach", str(worktree))
    if layout == "native":
        git(worktree, "-c", "protocol.file.allow=always", "submodule", "update", "--init")
    else:  # a standalone repository
        git(worktree / "ip", "clone", "-q", str(dependency), ".")
    if layout == "broken":
        with (worktree / "ip/.git/config").open("a", encoding="utf-8") as config:
            config.write("[broken\n")
    elif layout == "unsafe":
        dep_sha = git(dependency, "rev-parse", "HEAD")
        git(worktree, "update-index", "--add", "--cacheinfo", f"160000,{dep_sha},-dash")

    assert run_init(argparse.Namespace(check_only=True), root) == 2

    out = capsys.readouterr().out
    if layout == "native":
        assert "worktree contains native Git submodule 'ip'" in out
        assert "`git submodule deinit --all`" in out
        assert "deinit -f" not in out
    elif layout == "broken":
        assert "git rev-parse --show-toplevel failed" in out
    elif layout == "unsafe":
        assert "unsafe submodule path '-dash'" in out
    else:
        assert "Would rename the Booley Directory and repair linked worktrees" in out


@pytest.mark.parametrize(
    ("case", "entry_path", "expected_match"),
    [
        pytest.param("cacheinfo", "-dash", "unsafe submodule path", id="leading-dash"),
        pytest.param("cacheinfo", "trail ", "unsafe submodule path", id="trailing-space"),
        pytest.param(
            "cacheinfo",
            "C:drive",
            "unsafe submodule path",
            marks=pytest.mark.skipif(
                os.name == "nt",
                reason="Git for Windows rejects drive-prefixed paths in update-index --cacheinfo",
            ),
            id="windows-drive",
        ),
        pytest.param(
            "cacheinfo",
            r"back\slash",
            "unsafe submodule path",
            marks=pytest.mark.skipif(
                os.name == "nt",
                reason="Git for Windows normalizes backslashes in update-index --cacheinfo",
            ),
            id="backslash",
        ),
        pytest.param("conflicted", "conflict/sub", "conflicted gitlink", id="conflicted"),
        pytest.param("not-a-repo", None, "running local Git command failed", id="not-a-repo"),
    ],
)
def test_submodule_paths_rejects_unsafe_and_conflicted_gitlinks(
    tmp_path: Path, case: str, entry_path: str | None, expected_match: str
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    if case != "not-a-repo":
        git(repo, "init", "-q", "-b", "main")
        git(repo, "commit", "-q", "--allow-empty", "-m", "base")
        sha = git(repo, "rev-parse", "HEAD")
        assert entry_path is not None
        if case == "cacheinfo":
            git(repo, "update-index", "--add", "--cacheinfo", f"160000,{sha},{entry_path}")
        else:
            updated = run_captured_bounded(
                ["git", "update-index", "--index-info"],
                cwd=repo,
                input=f"160000 {sha} 2\t{entry_path}\n".encode(),
                timeout=SUBPROCESS_TIMEOUT_S,
            )
            assert updated.returncode == 0

    with pytest.raises(WorktreeRelocationError, match=expected_match):
        submodule_paths(repo)


def test_submodule_paths_reads_index_not_gitmodules(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    install_fake_docker(tmp_path / "bin", monkeypatch, {})
    dependency, root = tmp_path / "dependency", tmp_path / "root"
    for repository in (dependency, root):
        repository.mkdir()
        git(repository, "init", "-q", "-b", "main")
        git(repository, "commit", "-q", "--allow-empty", "-m", "base")
    dep_sha = git(dependency, "rev-parse", "HEAD")
    (root / ".gitmodules").write_bytes(
        b'[submodule "stale"]\n\tpath = vendor/stale\n\turl = https://example.invalid/stale.git\n'
    )
    git(root, "add", ".gitmodules")
    git(root, "update-index", "--add", "--cacheinfo", f"160000,{dep_sha},vendor/indexed")
    git(root, "commit", "-qm", "index gitlink without gitmodules entry")

    assert submodule_paths(root) == [Path("vendor/indexed")]

    worktree = root / ".booley_project" / "worktrees" / "one"
    git(root, "worktree", "add", "--detach", str(worktree))
    indexed = worktree / "vendor" / "indexed"
    indexed.mkdir(parents=True, exist_ok=True)
    (indexed / ".git").write_bytes(b"gitdir: ../../../.git/modules/vendor/indexed\n")

    assert run_init(argparse.Namespace(check_only=True), root) == 2
    out = capsys.readouterr().out
    assert "worktree contains native Git submodule 'vendor/indexed'" in out
