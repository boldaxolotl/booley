"""Tests for the ephemeral baseline worktree helper (:mod:`._baseline_worktree`).

These exercise the real ``git worktree`` mechanism against a throwaway repo — no
mocking — since the whole point of the helper is that it interacts correctly with
git without disturbing the caller's working tree.
"""

from __future__ import annotations

import io
import logging
import subprocess
import tempfile
import tomllib
from pathlib import Path

import pytest

from booley.flows.baseline_worktree import BaselineWorktreeError, baseline_worktree, git_short_sha
from booley.runtime.submodule_materialization import materialize_submodules
from tests.conftest import symlink_or_skip
from tests.subprocess_budget import run_bounded_child


@pytest.fixture(autouse=True)
def _select_worktree_state(tmp_path: Path, monkeypatch):
    from booley.core.booley_dir import reset_cache

    state = tmp_path / ".booley"
    state.mkdir(exist_ok=True)
    monkeypatch.setenv("BOOLEY_DIR", str(state))
    reset_cache()
    try:
        yield
    finally:
        reset_cache()


def _git(repo: Path, *a: str) -> str:
    result = run_bounded_child(["git", *a], cwd=repo, check=True)
    return result.stdout.strip()


def _commit_all(repo: Path, message: str) -> None:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", message)


def _init_repo(repo: Path) -> None:
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "Test")
    (repo / "f.txt").write_text("v1\n", encoding="utf-8")
    _commit_all(repo, "one")
    (repo / "f.txt").write_text("v2\n", encoding="utf-8")
    _commit_all(repo, "two")


def _add_private_project_submodule(project: Path, dependency: Path) -> None:
    dependency.mkdir()
    _init_repo(dependency)
    _git(
        project,
        "-c",
        "protocol.file.allow=always",
        "submodule",
        "add",
        str(dependency),
        "vendor/dependency",
    )
    _git(
        project,
        "config",
        "--file",
        ".gitmodules",
        "submodule.vendor/dependency.url",
        "git@example.invalid:private/dependency.git",
    )


def _isolate_tmpdir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    temp_root = tmp_path / "sys-tmp"
    temp_root.mkdir(parents=True, exist_ok=True)
    for var in ("TMPDIR", "TEMP", "TMP"):
        monkeypatch.setenv(var, str(temp_root))
    monkeypatch.setattr(tempfile, "tempdir", None)
    return temp_root


def _worktree_count(repo: Path) -> int:
    return _git(repo, "worktree", "list", "--porcelain").count("worktree ")


def _commit_index_entry(repo: Path, path: str, content: bytes) -> None:
    tmp_blob = repo.parent / ".hash-blob"
    tmp_blob.write_bytes(content)
    try:
        blob = _git(repo, "hash-object", "-w", str(tmp_blob))
    finally:
        tmp_blob.unlink(missing_ok=True)
    _git(repo, "update-index", "--add", "--cacheinfo", f"100644,{blob},{path}")


def _commit_attribute_repo(repo: Path, attr_line: str, filename: str = "top.v") -> str:
    _init_repo(repo)
    _commit_index_entry(repo, ".gitattributes", attr_line.encode("utf-8"))
    _commit_index_entry(repo, filename, b"module top; endmodule\n")
    _git(repo, "commit", "-qm", "add attributed file")
    return _git(repo, "rev-parse", "HEAD")


def _make_baseline_topology_project(tmp_path: Path, topology: str) -> tuple[Path, str, Path]:
    project = tmp_path / "project"
    project.mkdir()
    _init_repo(project)
    (project / ".git/info/exclude").write_bytes(b"/.booley\n")
    (project / "rtl").mkdir()
    (project / "constraints").mkdir()
    (project / "constraints/timing.xdc").write_bytes(b"create_clock\n")
    (project / "rtl/top.v").write_bytes(b"module top; // historical\nendmodule\n")
    _commit_all(project, "historical RTL")
    revision = _git(project, "rev-parse", "HEAD")
    (project / "rtl/top.v").write_bytes(b"module top; // current\nendmodule\n")
    _commit_all(project, "current RTL")
    booley_dir = project / ".booley"
    booley_dir.mkdir(exist_ok=True)
    (booley_dir / "booley.toml").write_bytes(
        b"[flows.synth]\nenabled = true\n[flows.fpga]\nenabled = true\n[jobs.seats]\nvivado = 1\n"
    )
    if topology == "plain":
        return project, revision, Path("rtl/top.v")
    (booley_dir / "cores/ip").mkdir(parents=True)
    (booley_dir / "cores/ip/top.core").write_bytes(
        b"CAPI=2:\nname: acme:lib:top:1\nfilesets:\n  rtl:\n    files: [rtl/top.v]\n"
        b"    file_type: verilogSource\n"
    )
    symlink_or_skip(booley_dir / "cores/ip/rtl", Path("../../../rtl"), target_is_directory=True)
    if topology == "stealth-versioned":
        _git(booley_dir, "init", "-q", "-b", "main")
        _git(booley_dir, "config", "user.email", "t@example.com")
        _git(booley_dir, "config", "user.name", "Test")
        _commit_all(booley_dir, "stealth cores")
    return project, revision, Path(".booley/cores/ip/rtl/top.v")


def test_yields_baseline_content_and_leaves_tree_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_repo(repo)
    temp_root = _isolate_tmpdir(tmp_path, monkeypatch)
    # A dirty working-tree edit that an in-place checkout would clobber.
    (repo / "f.txt").write_text("dirty\n", encoding="utf-8")

    with baseline_worktree(repo, "HEAD~1") as wt:
        assert (wt / "f.txt").read_text(encoding="utf-8") == "v1\n"
        assert wt.resolve().is_relative_to(temp_root.resolve())
        assert not (wt / ".git").exists()
        assert _worktree_count(repo) == 1
        assert (repo / "f.txt").read_text(encoding="utf-8") == "dirty\n"

    assert not wt.exists()
    assert list(temp_root.iterdir()) == []
    assert not list((repo / ".booley").glob(".baseline-wt-*"))
    assert _worktree_count(repo) == 1
    assert (repo / "f.txt").read_text(encoding="utf-8") == "dirty\n"


@pytest.mark.parametrize(
    "exc_type", [RuntimeError, KeyboardInterrupt], ids=["failure", "cancellation"]
)
def test_worktree_removed_even_when_body_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exc_type: type[BaseException]
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_repo(repo)
    temp_root = _isolate_tmpdir(tmp_path, monkeypatch)
    captured: list[Path] = []

    with pytest.raises(exc_type), baseline_worktree(repo, "HEAD~1") as wt:
        captured.append(wt)
        assert wt.resolve().is_relative_to(temp_root.resolve())
        assert _worktree_count(repo) == 1
        raise exc_type("boom")

    assert captured and not captured[0].exists()
    assert list(temp_root.iterdir()) == []
    assert not list((repo / ".booley").glob(".baseline-wt-*"))
    assert _worktree_count(repo) == 1


def test_untracked_root_quarantine_marker_is_copied(tmp_path: Path) -> None:
    _init_repo(tmp_path)
    (tmp_path / "FUSESOC_IGNORE").write_text("quarantine\n", encoding="utf-8")

    with baseline_worktree(tmp_path, "HEAD~1") as wt:
        assert (wt / "FUSESOC_IGNORE").read_text(encoding="utf-8") == "quarantine\n"


def test_bad_ref_raises_baseline_worktree_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_repo(repo)
    temp_root = _isolate_tmpdir(tmp_path, monkeypatch)
    with (
        pytest.raises(BaselineWorktreeError, match="no-such-ref"),
        baseline_worktree(repo, "no-such-ref"),
    ):
        pass
    assert list(temp_root.iterdir()) == []
    assert not list((repo / ".booley").glob(".baseline-wt-*"))


def test_submodule_sources_are_checked_out_at_baseline_revision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    submodule = tmp_path / "submodule"
    submodule.mkdir()
    _init_repo(submodule)
    old_submodule_sha = subprocess.run(
        ["git", "rev-parse", "HEAD~1"], cwd=submodule, check=True, capture_output=True, text=True
    ).stdout.strip()

    repo = tmp_path / "repo"
    repo.mkdir()
    _init_repo(repo)
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    (repo / ".gitmodules").write_text(
        '[submodule "ip"]\n\tpath = vendor/ip\n\turl = git@example.invalid:private/ip.git\n',
        encoding="utf-8",
    )
    (repo / "vendor").mkdir()
    _git(repo / "vendor", "clone", str(submodule), "ip")
    _git(repo / "vendor/ip", "checkout", "-q", old_submodule_sha)
    _commit_all(repo, "add baseline submodule")
    _git(repo / "vendor/ip", "checkout", "-q", "master")
    _commit_all(repo, "update submodule")
    monkeypatch.setenv("GIT_SSH", "/definitely/no/ssh")

    with baseline_worktree(repo, "HEAD~1") as wt:
        source = wt / "vendor" / "ip" / "f.txt"
        assert source.read_text(encoding="utf-8") == "v1\n"


def test_submodule_checkout_failure_is_an_infrastructure_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_repo(repo)
    (repo / ".gitmodules").write_text(
        '[submodule "missing"]\n\tpath = missing\n\turl = /no/such/repository\n', encoding="utf-8"
    )
    sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()
    _git(repo, "add", ".gitmodules")
    _git(repo, "update-index", "--add", "--cacheinfo", f"160000,{sha},missing")
    _git(repo, "commit", "-qm", "add broken submodule")
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")

    temp_root = _isolate_tmpdir(tmp_path, monkeypatch)
    with (
        pytest.raises(BaselineWorktreeError, match="submodule objects missing for missing"),
        baseline_worktree(repo, "HEAD"),
    ):
        pass
    assert list(temp_root.iterdir()) == []
    assert not list((repo / ".booley").glob(".baseline-wt-*"))


def test_stealth_cores_copied_into_worktree(tmp_path: Path) -> None:
    """ADR 0036 stealth cores live in the git-excluded ``.booley/``,
    so a bare checkout has none — the helper must mirror them in, or a
    stealth-only project's baseline run would scan zero cores."""
    _init_repo(tmp_path)
    stealth = tmp_path / ".booley" / "cores" / "ip"
    stealth.mkdir(parents=True)
    (stealth / "top.core").write_text("CAPI=2:\nname: x:ip:top:1.0\n", encoding="utf-8")

    with baseline_worktree(tmp_path, "HEAD~1") as wt:
        copied = wt / ".booley" / "cores" / "ip" / "top.core"
        assert copied.read_text(encoding="utf-8").startswith("CAPI=2:")

    # The copied (untracked) files must not break force-removal on exit.
    assert not wt.exists()
    # ...and the real stealth cores are untouched.
    assert (stealth / "top.core").is_file()


@pytest.mark.parametrize("stealth_cores", [True, False], ids=["stealth-cores", "config-only"])
def test_relocated_booley_directory_is_mirrored_to_its_own_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stealth_cores: bool
) -> None:
    """#2917: a relocated Booley Directory is mirrored to ``<wt>/<dir>``, never ``.booley``."""
    from booley.core.booley_dir import reset_cache

    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    reset_cache()
    (tmp_path / "booley.toml").write_text('[project]\ndir = "state"\n', encoding="utf-8")
    _init_repo(tmp_path)
    (tmp_path / ".git" / "info" / "exclude").write_text("/state\n", encoding="utf-8")
    state = tmp_path / "state"
    state.mkdir()
    (state / "booley.toml").write_text("# state\n", encoding="utf-8")
    if stealth_cores:
        (state / "cores" / "ip").mkdir(parents=True)
        (state / "cores" / "ip" / "top.core").write_text(
            "CAPI=2:\nname: x:ip:top:1.0\n", encoding="utf-8"
        )

    with baseline_worktree(tmp_path, "HEAD~1") as wt:
        assert (wt / "state" / "booley.toml").read_text(encoding="utf-8") == "# state\n"
        assert (wt / "state" / "cores" / "ip" / "top.core").is_file() is stealth_cores
        assert not (wt / ".booley").exists()


def test_relocated_directory_is_mirrored_when_the_baseline_ref_lacks_the_setting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2917: a root ``booley.toml`` the ref does not carry leaves the baseline on ``.booley``.

    Walk-up then finds only ``<wt>/.booley``, so the relocated source is mirrored there
    even without stealth cores instead of leaving the baseline with no Booley Directory.
    """
    from booley.core.booley_dir import reset_cache

    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    reset_cache()
    _init_repo(tmp_path)
    (tmp_path / ".git" / "info" / "exclude").write_text("/state\n/booley.toml\n", encoding="utf-8")
    (tmp_path / "booley.toml").write_text('[project]\ndir = "state"\n', encoding="utf-8")
    state = tmp_path / "state"
    state.mkdir()
    (state / "booley.toml").write_text("# state\n", encoding="utf-8")

    with baseline_worktree(tmp_path, "HEAD~1") as wt:
        assert (wt / ".booley" / "booley.toml").read_text(encoding="utf-8") == "# state\n"


def test_relocated_paired_checkout_baseline_lands_in_its_own_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2917: the Paired Checkout baseline is checked out at the relocated directory."""
    from booley.core.booley_dir import reset_cache

    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    reset_cache()
    outer = tmp_path / "outer"
    outer.mkdir()
    (outer / "booley.toml").write_text('[project]\ndir = "state"\n', encoding="utf-8")
    _init_repo(outer)
    (outer / ".git" / "info" / "exclude").write_text("/state\n", encoding="utf-8")

    project = outer / "state"
    (project / "cores").mkdir(parents=True)
    _git(project, "init", "-q")
    _git(project, "config", "user.email", "t@example.com")
    _git(project, "config", "user.name", "Test")
    (project / ".gitignore").write_text("/worktrees/\n", encoding="utf-8")
    (project / "cores" / "top.core").write_text("recipe: baseline\n", encoding="utf-8")
    _commit_all(project, "project baseline")

    ticket = project / "worktrees" / "ticket"
    _git(outer, "worktree", "add", "-b", "ticket", str(ticket), "HEAD")
    paired = ticket / "state"
    _git(project, "worktree", "add", "-b", "booley-ticket/ticket", str(paired), "master")
    _git(paired, "branch", "--set-upstream-to=master")
    (paired / "cores" / "top.core").write_text("recipe: current\n", encoding="utf-8")
    _commit_all(paired, "change target recipe")

    with baseline_worktree(ticket, "HEAD") as baseline:
        frozen = baseline / "state" / "cores" / "top.core"
        assert frozen.read_text(encoding="utf-8") == "recipe: baseline\n"
        assert not (baseline / ".booley").exists()


def test_paired_project_uses_ticket_fork_recipe(tmp_path: Path) -> None:
    """A ticket's Paired Checkout contributes its old Target definition."""
    outer = tmp_path / "outer"
    outer.mkdir()
    _init_repo(outer)
    (outer / ".git" / "info" / "exclude").write_text("/.booley\n", encoding="utf-8")

    project = outer / ".booley"
    (project / "cores").mkdir(parents=True)
    _git(project, "init", "-q")
    _git(project, "config", "user.email", "t@example.com")
    _git(project, "config", "user.name", "Test")
    (project / ".gitignore").write_text("/worktrees/\n", encoding="utf-8")
    core = project / "cores" / "top.core"
    core.write_text("recipe: baseline\n", encoding="utf-8")
    _add_private_project_submodule(project, tmp_path / "dependency")
    _commit_all(project, "project baseline")

    ticket = project / "worktrees" / "ticket"
    _git(outer, "worktree", "add", "-b", "ticket", str(ticket), "HEAD")
    paired = ticket / ".booley"
    _git(project, "worktree", "add", "-b", "booley-ticket/ticket", str(paired), "master")
    _git(paired, "branch", "--set-upstream-to=master")
    materialize_submodules(project, paired)
    (paired / "cores" / "top.core").write_text("recipe: current\n", encoding="utf-8")
    _commit_all(paired, "change target recipe")

    with baseline_worktree(ticket, "HEAD") as baseline:
        frozen = baseline / ".booley" / "cores" / "top.core"
        assert frozen.read_text(encoding="utf-8") == "recipe: baseline\n"
        assert not (baseline / ".booley" / ".git").exists()
        dependency_file = baseline / ".booley/vendor/dependency/f.txt"
        assert dependency_file.read_text(encoding="utf-8") == "v2\n"

    assert (paired / "cores" / "top.core").read_text(encoding="utf-8") == "recipe: current\n"


def _stealth_core_linking_to_rtl(repo: Path, link_name: str = "rtl") -> Path:
    """A stealth core dir whose fileset reaches repo-root ``rtl/`` via a
    core-relative resolution link (ADR 0036). Returns the link path."""
    core_dir = repo / ".booley" / "cores" / "ip"
    core_dir.mkdir(parents=True)
    (core_dir / "top.core").write_text("CAPI=2:\nname: x:ip:top:1.0\n", encoding="utf-8")
    link = core_dir / link_name
    # cores/ip -> cores -> .booley -> Project Root
    link.symlink_to(Path("..", "..", "..", "rtl"), target_is_directory=True)
    return link


def test_resolution_symlink_is_preserved_not_dereferenced(tmp_path: Path) -> None:
    """The delta-lying bug: ``copytree`` dereferencing a resolution link copies
    the LIVE working tree's RTL into the baseline worktree, so both sides of a
    ``--baseline`` run synthesize the modified design and report +0.0%."""
    _init_repo(tmp_path)
    rtl = tmp_path / "rtl"
    rtl.mkdir()
    (rtl / "top.v").write_text("baseline\n", encoding="utf-8")
    _commit_all(tmp_path, "add rtl")
    (rtl / "top.v").write_text("modified\n", encoding="utf-8")
    _commit_all(tmp_path, "modify rtl")
    core_dir = _stealth_core_linking_to_rtl(tmp_path).parent
    # The reported shape was a per-file link; a whole-dir link is the other
    # half of the same convention. Both must survive the copy.
    (core_dir / "top.v").symlink_to("../../../rtl/top.v")

    with baseline_worktree(tmp_path, "HEAD~1") as wt:
        copied_file = wt / ".booley" / "cores" / "ip" / "top.v"
        assert copied_file.is_symlink(), "resolution link was dereferenced into a real file"
        assert copied_file.read_text(encoding="utf-8") == "baseline\n"

        copied = wt / ".booley" / "cores" / "ip" / "rtl"
        assert copied.is_symlink(), "resolution link was dereferenced into a real dir"
        # It resolves inside the worktree, onto the *baseline* revision...
        assert (copied / "top.v").read_text(encoding="utf-8") == "baseline\n"
        assert (copied / "top.v").resolve() == (wt / "rtl" / "top.v").resolve()
        # ...while the live tree keeps the modified RTL.
        assert (rtl / "top.v").read_text(encoding="utf-8") == "modified\n"


def test_absolute_in_project_symlink_is_rebased_onto_the_worktree(tmp_path: Path) -> None:
    """An absolute link still names the live tree after a verbatim copy — it
    must be rewritten to the worktree's own copy of the same path."""
    _init_repo(tmp_path)
    rtl = tmp_path / "rtl"
    rtl.mkdir()
    (rtl / "top.v").write_text("baseline\n", encoding="utf-8")
    _commit_all(tmp_path, "add rtl")
    (rtl / "top.v").write_text("modified\n", encoding="utf-8")
    _commit_all(tmp_path, "modify rtl")
    core_dir = tmp_path / ".booley" / "cores" / "ip"
    core_dir.mkdir(parents=True)
    (core_dir / "rtl").symlink_to(rtl)  # absolute target

    with baseline_worktree(tmp_path, "HEAD~1") as wt:
        copied = wt / ".booley" / "cores" / "ip" / "rtl"
        assert copied.is_symlink()
        assert (copied / "top.v").read_text(encoding="utf-8") == "baseline\n"


def test_relative_link_through_symlinked_booley_dir_is_classified_physically(
    tmp_path: Path, monkeypatch
) -> None:
    """The OS resolves a relative link from the entry's physical target, not from ``.booley``."""
    from booley.core.booley_dir import reset_cache

    root = tmp_path / "root"
    data = tmp_path / "data"
    root.mkdir()
    _init_repo(root)
    (root / ".git" / "info" / "exclude").write_text("/.booley\n", encoding="utf-8", newline="\n")
    (root / "rtl").mkdir()
    (root / "rtl" / "top.v").write_text("baseline\n", encoding="utf-8")
    _commit_all(root, "add rtl")
    (data / "cores").mkdir(parents=True)
    symlink_or_skip(root / ".booley", data)
    # Physically ``data/cores/rtl`` -> ``<tmp>/root/rtl``: repository RTL.
    symlink_or_skip(data / "cores" / "rtl", Path("../../root/rtl"))
    monkeypatch.setenv("BOOLEY_DIR", str(root / ".booley"))
    reset_cache()

    with baseline_worktree(root, "HEAD") as wt:
        assert (wt / ".booley" / "cores" / "rtl").resolve() == (wt / "rtl").resolve()


def test_symlink_outside_the_project_is_left_verbatim(tmp_path: Path, monkeypatch) -> None:
    """A link to a shared tree outside the project names the same thing from
    either worktree; rebasing it would invent a path that does not exist."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_repo(repo)
    shared = tmp_path / "shared"
    shared.mkdir()
    (shared / "lib.v").write_text("vendor\n", encoding="utf-8")
    core_dir = repo / ".booley" / "cores" / "ip"
    core_dir.mkdir(parents=True)
    (core_dir / "vendor").symlink_to(shared)
    from booley.core.booley_dir import reset_cache

    monkeypatch.setenv("BOOLEY_DIR", str(repo / ".booley"))
    reset_cache()

    with baseline_worktree(repo, "HEAD") as wt:
        copied = wt / ".booley" / "cores" / "ip" / "vendor"
        assert copied.is_symlink()
        assert (copied / "lib.v").read_text(encoding="utf-8") == "vendor\n"


def test_link_into_the_state_dir_follows_the_live_tree(tmp_path: Path) -> None:
    """ADR 0036 blesses ``cores/worktrees -> ../worktrees`` (a core pinning a
    frozen checkout). ``.booley/`` is git-excluded, so no checkout has
    one — the link must keep naming the LIVE Booley Directory instead of dangling."""
    _init_repo(tmp_path)
    frozen = tmp_path / ".booley" / "worktrees" / "pinned"
    frozen.mkdir(parents=True)
    (frozen / "top.v").write_text("frozen\n", encoding="utf-8")
    core_dir = tmp_path / ".booley" / "cores" / "ip"
    core_dir.mkdir(parents=True)
    (core_dir / "worktrees").symlink_to("../../worktrees")

    with baseline_worktree(tmp_path, "HEAD") as wt:
        copied = wt / ".booley" / "cores" / "ip" / "worktrees"
        assert (copied / "pinned" / "top.v").read_text(encoding="utf-8") == "frozen\n"


def test_stealth_core_inputs_elsewhere_in_booley_directory_are_mirrored(tmp_path: Path) -> None:
    """A stealth core names other Booley Directory files (an SDC, a wrapper);
    the baseline needs them too, or Target resolution fails on missing files."""
    _init_repo(tmp_path)
    project = tmp_path / ".booley"
    (project / "cores").mkdir()
    (project / "cores" / "top.core").write_text("CAPI=2:\n", encoding="utf-8")
    (project / "tools").mkdir()
    (project / "tools" / "top.sdc").write_text("create_clock\n", encoding="utf-8")
    (project / "cores" / "tools").symlink_to("../tools")
    (project / "worktrees" / "other").mkdir(parents=True)
    (project / "worktrees" / "other" / "big.v").write_text("x\n", encoding="utf-8")
    (project / "runtime").mkdir()
    (project / "runtime" / "state.json").write_text("{}\n", encoding="utf-8")

    with baseline_worktree(tmp_path, "HEAD") as wt:
        mirrored = wt / ".booley"
        assert (mirrored / "tools" / "top.sdc").read_text(encoding="utf-8") == "create_clock\n"
        # A link to a mirrored directory names the copy, not the live tree.
        assert (mirrored / "cores" / "tools").readlink() == Path("../tools")
        assert not (mirrored / "worktrees").exists()
        assert not (mirrored / "runtime").exists()
        assert not list(mirrored.glob(".baseline-wt-*"))


@pytest.mark.parametrize("versioned", [True, False], ids=["versioned", "snapshot"])
def test_snapshot_and_versioned_booley_dir_exclusions(tmp_path: Path, versioned: bool) -> None:
    """Versioned Booley Directories export only committed files; Snapshots skip transient/unclassified."""
    _init_repo(tmp_path)
    (tmp_path / ".git/info/exclude").write_text("/.booley\n", encoding="utf-8")
    project = tmp_path / ".booley"
    (project / "cores").mkdir()
    (project / "cores" / "top.core").write_text("CAPI=2:\n", encoding="utf-8")
    if versioned:
        _git(project, "init", "-q")
        _git(project, "config", "user.name", "Test")
        _git(project, "config", "user.email", "t@example.invalid")
        _commit_all(project, "cores")
    (project / "unclassified").mkdir()
    (project / "unclassified" / "note.txt").write_text("skip\n", encoding="utf-8")
    (project / "runtime").mkdir()
    (project / "runtime" / "state.json").write_text("{}\n", encoding="utf-8")

    with baseline_worktree(tmp_path, "HEAD") as wt:
        mirrored = wt / ".booley"
        assert (mirrored / "cores" / "top.core").is_file()
        assert not (mirrored / "unclassified").exists()
        assert not (mirrored / "runtime").exists()
        assert not (mirrored / ".git").exists()


def test_versioned_booley_directory_submodule_is_mirrored(tmp_path: Path) -> None:
    """A submodule inside the Booley Directory is copied as content, not as a file."""
    _init_repo(tmp_path)
    (tmp_path / ".git/info/exclude").write_text("/.booley\n", encoding="utf-8")
    project = tmp_path / ".booley"
    (project / "cores").mkdir()
    (project / "cores" / "top.core").write_text("CAPI=2:\n", encoding="utf-8")
    _git(project, "init", "-q")
    _git(project, "config", "user.name", "Test")
    _git(project, "config", "user.email", "t@example.invalid")
    library = tmp_path.parent / f"{tmp_path.name}-library"
    library.mkdir()
    _init_repo(library)
    _git(
        project, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(library), "lib"
    )
    _commit_all(project, "cores and library")

    with baseline_worktree(tmp_path, "HEAD") as wt:
        mirrored = wt / ".booley" / "lib"
        assert (mirrored / "f.txt").read_text(encoding="utf-8") == "v2\n"
        assert not (mirrored / ".git").exists()


def test_link_within_the_cores_tree_stays_verbatim(tmp_path: Path) -> None:
    """A link between two mirrored cores resolves inside the copy already."""
    _init_repo(tmp_path)
    cores = tmp_path / ".booley" / "cores"
    (cores / "common").mkdir(parents=True)
    (cores / "common" / "util.v").write_text("util\n", encoding="utf-8")
    (cores / "ip").mkdir()
    (cores / "ip" / "shared").symlink_to("../common")

    with baseline_worktree(tmp_path, "HEAD") as wt:
        copied = wt / ".booley" / "cores" / "ip" / "shared"
        assert copied.readlink() == Path("../common")
        assert (copied / "util.v").read_text(encoding="utf-8") == "util\n"


def test_link_target_missing_from_the_ref_is_refused(tmp_path: Path) -> None:
    """The target exists in the working tree but not in the checkout (untracked
    or added after the ref) — the baseline cannot be built from that ref, and
    saying so beats a dangling path the Flows resolve however they like."""
    _init_repo(tmp_path)
    (tmp_path / "rtl").mkdir()
    (tmp_path / "rtl" / "top.v").write_text("generated\n", encoding="utf-8")  # never committed
    _stealth_core_linking_to_rtl(tmp_path)

    with (
        pytest.raises(BaselineWorktreeError, match="no source for stealth-core"),
        baseline_worktree(tmp_path, "HEAD"),
    ):
        pass
    # The failed setup still cleaned its worktree up.
    assert not list((tmp_path / ".booley").glob(".baseline-wt-*"))


def _write_hook(project: Path, script: str) -> None:
    hook = project / ".booley" / "hooks" / "post-setup.sh"
    hook.parent.mkdir(parents=True, exist_ok=True)
    hook.write_bytes(f"{script}\n".encode())


def test_a_hook_built_link_target_lifts_the_refusal(tmp_path: Path) -> None:
    _init_repo(tmp_path)
    (tmp_path / "rtl").mkdir()
    (tmp_path / "rtl" / "top.v").write_text("generated\n", encoding="utf-8")  # never committed
    _stealth_core_linking_to_rtl(tmp_path)
    _write_hook(tmp_path, "mkdir -p rtl && echo built > rtl/top.v")

    with baseline_worktree(tmp_path, "HEAD") as baseline:
        assert (baseline / ".booley/cores/ip/rtl/top.v").read_text() == "built\n"


@pytest.mark.parametrize("fails", [False, True], ids=["builds", "fails"])
def test_post_setup_hook_runs_in_the_baseline_checkout(tmp_path: Path, fails: bool) -> None:
    _init_repo(tmp_path)
    _write_hook(tmp_path, "exit 4" if fails else "echo built > gen.txt")

    if fails:
        with (
            pytest.raises(
                BaselineWorktreeError, match=r"post-setup hook failed \(rc=4\).*post-setup\.sh"
            ),
            baseline_worktree(tmp_path, "HEAD"),
        ):
            pytest.fail("a failing hook must stop the baseline before it is used")
        assert not list((tmp_path / ".booley").glob(".baseline-wt-*"))
    else:
        with baseline_worktree(tmp_path, "HEAD") as baseline:
            assert (baseline / "gen.txt").read_text() == "built\n"


@pytest.mark.parametrize("layout", ["snapshot", "paired"])
@pytest.mark.parametrize("runtime", ["host", "sandbox"])
@pytest.mark.parametrize("with_cores", [True, False], ids=["stealth-cores", "config-only"])
def test_linked_worktree_baseline_mirrors_its_own_booley_directory(
    tmp_path: Path, monkeypatch, with_cores: bool, runtime: str, layout: str
) -> None:
    """A linked worktree's baseline reads that worktree's cores and configuration.

    In the Sandbox ``BOOLEY_DIR`` selects the Main Booley Directory, but the
    baseline of a worktree must still be built from the worktree's own files.
    """
    from booley.evidence.acceptance import PairedProjectBaseline
    from booley.runtime.booley_dir import reset_cache, resolve_checkout_booley_dir
    from booley.runtime.worktree_evidence import untracked_common_paths
    from tests.booley_checkouts_support import linked_worktree

    main, worktree = linked_worktree(tmp_path, monkeypatch, layout=layout, runtime=runtime)
    own = worktree / ".booley"
    (main / ".booley" / "booley.toml").write_text("# main\n", encoding="utf-8")
    (own / "booley.toml").write_text("# worktree\n", encoding="utf-8")
    for directory, label in ((main / ".booley", "main"), (own, "worktree")):
        if with_cores:
            core = directory / "cores" / "ip"
            core.mkdir(parents=True)
            (core / "top.core").write_text(
                f"CAPI=2:\nname: {label}:ip:top:1.0\n", encoding="utf-8"
            )
    reset_cache()
    pair = PairedProjectBaseline.standalone()
    if layout == "paired":  # a Paired Checkout's baseline reads a commit of its own repository
        _commit_all(own, "worktree files")
        pair = PairedProjectBaseline.entry_pinned(_git(own, "rev-parse", "HEAD"))

    temp_root = _isolate_tmpdir(tmp_path, monkeypatch)
    with baseline_worktree(worktree, "HEAD", paired_project=pair) as baseline:
        assert baseline.resolve().is_relative_to(temp_root.resolve())
        assert not (baseline / ".git").exists()
        assert untracked_common_paths(worktree, own) == []
        copied = resolve_checkout_booley_dir(baseline)
        assert copied == baseline / ".booley"
        assert (copied / "booley.toml").read_text(encoding="utf-8") == "# worktree\n"
        if with_cores:
            top = copied / "cores" / "ip" / "top.core"
            assert "worktree:ip:top" in top.read_text(encoding="utf-8")


def test_nonstealth_ignored_project_baseline_keeps_live_tests_resolution(tmp_path: Path) -> None:
    from booley.runtime.booley_dir import resolve_checkout_booley_dir

    _init_repo(tmp_path)
    (tmp_path / ".git/info/exclude").write_text("/.booley\n", encoding="utf-8")
    project = tmp_path / ".booley"
    (project / "booley.toml").write_text("[stealth]\nenabled=false\n", encoding="utf-8")
    tests = project / "tests.toml"
    tests.write_text('[top]\ntests=["smoke"]\n', encoding="utf-8")
    with baseline_worktree(tmp_path, "HEAD") as worktree:
        assert resolve_checkout_booley_dir(worktree) == worktree / ".booley"
        assert (
            resolve_checkout_booley_dir(worktree) / "tests.toml"
        ).read_bytes() == tests.read_bytes()


def test_git_short_sha_falls_back_on_bad_ref(tmp_path: Path) -> None:
    _init_repo(tmp_path)
    # A resolvable ref returns a real short sha (hex, <= 40 chars).
    sha = git_short_sha("HEAD", tmp_path)
    assert sha and all(c in "0123456789abcdef" for c in sha)
    # An unresolvable ref degrades to a truncated echo rather than raising.
    assert git_short_sha("no-such-ref", tmp_path) == "no-such-"


def test_standalone_project_baseline_copies_stealth_cores(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from booley.core.booley_dir import reset_cache

    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    reset_cache()
    root = tmp_path / "outer"
    root.mkdir()
    (root / "booley.toml").write_text("[project]\n", encoding="utf-8")
    _init_repo(root)
    (root / ".git/info/exclude").write_text("/.booley\n", encoding="utf-8")
    _add_private_project_submodule(root, tmp_path / "dependency")
    dependency = root / "vendor/dependency"
    _git(dependency, "checkout", "--detach", "HEAD~1")
    (root / "rtl").mkdir()
    (root / "rtl/top.v").write_text("old\n", encoding="utf-8")
    _commit_all(root, "old RTL")
    (root / "rtl/top.v").write_text("current\n", encoding="utf-8")
    _git(dependency, "checkout", "--detach", "refs/remotes/origin/HEAD")
    _commit_all(root, "current RTL")
    link = _stealth_core_linking_to_rtl(root)
    project = root / ".booley"
    _git(project, "init", "-q")
    _git(project, "config", "user.name", "Test")
    _git(project, "config", "user.email", "test@example.invalid")
    _commit_all(project, "stealth cores")

    with baseline_worktree(root, "HEAD~1") as baseline:
        copied = baseline / ".booley/cores/ip"
        assert (copied / "top.core").is_file()
        assert (copied / "rtl/top.v").read_text(encoding="utf-8") == "old\n"
        assert not (baseline / ".booley/.git").exists()
        assert (baseline / "vendor/dependency/f.txt").read_text(encoding="utf-8") == "v1\n"
        assert (dependency / "f.txt").read_text(encoding="utf-8") == "v2\n"
        assert (link / "top.v").read_text(encoding="utf-8") == "current\n"
    assert not baseline.exists()


def _project_topology_checkout(tmp_path: Path, monkeypatch, topology: str) -> tuple[Path, str]:
    """Real historical RTL and authored Targets shared by baseline caller regressions."""
    from booley.core.booley_dir import reset_cache

    outer = tmp_path / "topology-source"
    outer.mkdir()
    _init_repo(outer)
    (outer / ".git/info/exclude").write_text("/.booley\n", encoding="utf-8")
    (outer / "rtl").mkdir()
    (outer / "rtl/top.v").write_text("module top; // historical\nendmodule\n", encoding="utf-8")
    _commit_all(outer, "historical RTL")
    revision = run_bounded_child(
        ["git", "rev-parse", "HEAD"], cwd=outer, check=True
    ).stdout.strip()
    (outer / "rtl/top.v").write_text("module top; // current\nendmodule\n", encoding="utf-8")
    _commit_all(outer, "current RTL")
    _stealth_core_linking_to_rtl(outer)
    project = outer / ".booley"
    (project / "cores/ip/top.core").write_text(
        "CAPI=2:\nname: acme:lib:top:1\nfilesets:\n"
        "  rtl:\n    files: [rtl/top.v]\n    file_type: verilogSource\n"
        "targets:\n"
        "  sim_core:\n    default_tool: icarus\n    filesets: [rtl]\n    toplevel: top\n"
        "  synth_core:\n    default_tool: yosys\n    filesets: [rtl]\n    toplevel: top\n"
        "  fpga_core:\n    default_tool: vivado\n    filesets: [rtl]\n    toplevel: top\n",
        encoding="utf-8",
    )
    (project / "booley.toml").write_text(
        "[flows.sim]\nrun_cwd = '.'\n[flows.synth]\nenabled = true\n"
        "[flows.fpga]\nenabled = true\n[jobs.seats]\nvivado = 1\n",
        encoding="utf-8",
    )
    _git(project, "init", "-q", "-b", "project-owner")
    _git(project, "config", "user.name", "Test")
    _git(project, "config", "user.email", "test@example.invalid")
    _commit_all(project, "Project Targets")
    if topology == "linked":
        _link_project_checkout(tmp_path, project)
    monkeypatch.setenv("BOOLEY_DIR", str(project))
    reset_cache()
    return outer, revision


def _assert_topology_baseline(root: Path, candidate: Path, selector: str) -> None:
    from booley.core.booley_dir import own_booley_dir
    from booley.targets.catalog import TargetCatalog

    assert root != candidate
    assert "historical" in (root / "rtl/top.v").read_text(encoding="utf-8")
    assert "current" in (candidate / "rtl/top.v").read_text(encoding="utf-8")
    assert (root / ".booley/cores/ip/top.core").is_file()
    assert "historical" in (root / ".booley/cores/ip/rtl/top.v").read_text(encoding="utf-8")
    config = tomllib.loads((own_booley_dir(root) / "booley.toml").read_text(encoding="utf-8"))
    assert config["flows"]["sim"]["run_cwd"] == "."
    assert TargetCatalog.build(root).select(selector).identity == f"acme:lib:top:1#{selector}"


@pytest.mark.parametrize("failure", ["body", "planning"])
def test_standalone_project_baseline_failure_cleans_worktree(tmp_path, monkeypatch, failure):
    root, revision = _project_topology_checkout(tmp_path, monkeypatch, "standalone")
    if failure == "planning":
        (root / "missing.v").write_text("generated\n", encoding="utf-8")
        (root / ".booley/cores/ip/missing").symlink_to("../../../missing.v")
        _commit_all(root / ".booley", "link missing target")
        with (
            pytest.raises(BaselineWorktreeError, match="no source for stealth-core"),
            baseline_worktree(root, revision),
        ):
            pytest.fail("planning must fail before yielding")
    else:
        with (
            pytest.raises(RuntimeError, match="body failed"),
            baseline_worktree(root, revision) as baseline,
        ):
            _assert_topology_baseline(baseline, root, "sim_core")
            raise RuntimeError("body failed")
        assert not baseline.exists()
    assert not list((root / ".booley").glob(".baseline-wt-*"))


def test_baseline_prefers_fixed_pair_over_configured_standalone(tmp_path, monkeypatch):
    root, revision = _project_topology_checkout(tmp_path, monkeypatch, "linked")
    external = tmp_path / "configured-project"
    external.mkdir()
    _init_repo(external)
    (root / "booley.toml").write_text(
        f'[project]\ndir = "{external.as_posix()}"\n', encoding="utf-8"
    )
    with baseline_worktree(root, revision) as baseline:
        _assert_topology_baseline(baseline, root, "sim_core")
        assert not (baseline / ".booley/.git").exists()
    assert not baseline.exists()


def _link_project_checkout(tmp_path: Path, project: Path) -> None:
    from booley.runtime.filesystem_utils import safe_rmtree

    source = tmp_path / "paired-owner"
    _git(project, "clone", "-q", "-c", "core.symlinks=true", str(project), str(source))
    safe_rmtree(project, protect_git_root=False)
    _git(source, "worktree", "add", "-b", "paired", str(project), "HEAD")
    _git(project, "branch", "--set-upstream-to=project-owner")


def _baseline_implementation_unit(target, _recipe, *, role, revision):
    from booley.flows.plan import WorkUnitPlan

    return WorkUnitPlan(
        unit_id="historical-implementation",
        role=role,
        revision=revision,
        selector=target,
        target_identity=f"acme:lib:top:1#{target}",
        test_or_module_scope=("top",),
        eda_tool="vivado" if target.startswith("fpga") else "yosys",
        timeout_ms=1000,
    )


def test_external_standalone_project_baseline_copies_cores(tmp_path, monkeypatch):
    from booley.core.booley_dir import reset_cache

    root = tmp_path / "outer"
    root.mkdir()
    _init_repo(root)
    project = tmp_path / "external"
    project.mkdir()
    _init_repo(project)
    (project / "cores").mkdir()
    (project / "cores/top.core").write_text("CAPI=2:\nname: acme:lib:top:1\n", encoding="utf-8")
    _commit_all(project, "add top core")
    (root / "booley.toml").write_text(
        f'[project]\ndir = "{project.as_posix()}"\n', encoding="utf-8"
    )
    monkeypatch.setenv("BOOLEY_DIR", str(project))
    reset_cache()
    with baseline_worktree(root, "HEAD~1") as baseline:
        assert (baseline / "f.txt").read_text(encoding="utf-8") == "v1\n"
        assert (baseline / ".booley/cores/top.core").read_bytes() == (
            project / "cores/top.core"
        ).read_bytes()
        assert not (baseline / ".booley/.git").exists()
        assert (project / ".git").is_dir()
    assert not baseline.exists()


def _paired_checkout_without_upstream(tmp_path: Path) -> tuple[Path, Path, str]:
    """An outer worktree whose Paired Checkout branch has no upstream (a linked worktree).

    Returns the outer worktree, its Paired Checkout, and the paired
    commit recorded at entry, which a later commit then moves past.
    """
    outer = tmp_path / "outer"
    outer.mkdir()
    _init_repo(outer)
    (outer / ".git" / "info" / "exclude").write_text("/.booley\n", encoding="utf-8")
    project = outer / ".booley"
    (project / "cores").mkdir(parents=True)
    _git(project, "init", "-q", "-b", "project-source")
    _git(project, "config", "user.email", "t@example.com")
    _git(project, "config", "user.name", "Test")
    (project / ".gitignore").write_text("/worktrees/\n", encoding="utf-8")
    (project / "cores" / "top.core").write_text("recipe: entry\n", encoding="utf-8")
    _commit_all(project, "project at entry")
    goal = project / "worktrees" / "goal"
    _git(outer, "worktree", "add", "-b", "goal", str(goal), "HEAD")
    paired = goal / ".booley"
    _git(project, "worktree", "add", "-b", "goal-project", str(paired), "HEAD")
    entry_sha = _git(paired, "rev-parse", "HEAD")
    (paired / "cores" / "top.core").write_text("recipe: later\n", encoding="utf-8")
    _commit_all(paired, "change after entry")
    return goal, paired, entry_sha


def test_entry_pinned_paired_project_needs_no_upstream(tmp_path: Path) -> None:
    """A caller pins the paired revision; no upstream fork point is guessed."""
    from booley.evidence.acceptance import PairedProjectBaseline

    goal, paired, entry_sha = _paired_checkout_without_upstream(tmp_path)

    with baseline_worktree(
        goal, "HEAD", paired_project=PairedProjectBaseline.entry_pinned(entry_sha)
    ) as baseline:
        frozen = baseline / ".booley" / "cores" / "top.core"
        assert frozen.read_text(encoding="utf-8") == "recipe: entry\n"

    assert (paired / "cores" / "top.core").read_text(encoding="utf-8") == "recipe: later\n"


def test_standalone_paired_project_without_upstream_is_refused(tmp_path: Path) -> None:
    """A branch without a recorded base or upstream still refuses."""
    goal, paired, _entry_sha = _paired_checkout_without_upstream(tmp_path)
    _assert_paired_baseline_refuses(goal, paired, "no baseline upstream")


def _assert_paired_baseline_refuses(goal: Path, paired: Path, message: str) -> None:
    registrations = (_git(goal, "worktree", "list"), _git(paired, "worktree", "list"))
    with pytest.raises(BaselineWorktreeError, match=message), baseline_worktree(goal, "HEAD"):
        pytest.fail("invalid baseline must refuse before yielding")
    assert (_git(goal, "worktree", "list"), _git(paired, "worktree", "list")) == registrations


def _assert_paired_baseline(goal: Path, paired: Path, expected: str, rule: str, caplog) -> None:
    registrations = (_git(goal, "worktree", "list"), _git(paired, "worktree", "list"))
    candidate = _git(paired, "rev-parse", "HEAD")
    recipe = (paired / "cores/top.core").read_bytes()
    caplog.set_level(logging.INFO, logger="booley.flows.baseline_worktree")
    with baseline_worktree(goal, "HEAD") as baseline:
        assert not (baseline / ".booley/.git").exists()
        assert (baseline / ".booley/cores/top.core").read_text().strip() == _git(
            paired, "show", f"{expected}:cores/top.core"
        )
    assert f"Paired Checkout baseline: {rule} -> {expected}" in caplog.text
    assert not baseline.exists()
    assert (_git(goal, "worktree", "list"), _git(paired, "worktree", "list")) == registrations
    assert _git(paired, "rev-parse", "HEAD") == candidate
    assert (paired / "cores/top.core").read_bytes() == recipe


def test_standalone_recorded_base_wins_after_push(tmp_path, caplog):
    goal, paired, entry_sha = _paired_checkout_without_upstream(tmp_path)
    _git(paired, "config", "branch.goal-project.booleyBase", entry_sha)
    remote = tmp_path / "remote.git"
    _git(paired, "init", "--bare", str(remote))
    _git(paired, "remote", "add", "origin", str(remote))
    _git(paired, "push", "-u", "origin", "goal-project")
    pushed = _git(paired, "rev-parse", "@{upstream}")
    (paired / "cores/top.core").write_text("recipe: after push\n", encoding="utf-8")
    _commit_all(paired, "after push")
    assert pushed != entry_sha
    assert _git(paired, "rev-parse", "HEAD") != pushed
    _assert_paired_baseline(goal, paired, entry_sha, "recorded base", caplog)


@pytest.mark.parametrize("operation", ["merge", "rebase"])
def test_standalone_recorded_base_survives_new_source_commits(tmp_path, caplog, operation):
    goal, paired, entry_sha = _paired_checkout_without_upstream(tmp_path)
    _git(paired, "config", "branch.goal-project.booleyBase", entry_sha)
    source = goal.parent.parent
    (source / "new-source.txt").write_text("source update\n", encoding="utf-8")
    _commit_all(source, "new source commit")
    _git(paired, operation, "project-source")
    assert (paired / "new-source.txt").is_file()
    _assert_paired_baseline(goal, paired, entry_sha, "recorded base", caplog)
    assert _git(paired, "config", "branch.goal-project.booleyBase") == entry_sha


def test_standalone_without_recorded_base_uses_upstream(tmp_path, caplog):
    goal, paired, entry_sha = _paired_checkout_without_upstream(tmp_path)
    _git(paired, "branch", "--set-upstream-to=project-source")
    _assert_paired_baseline(goal, paired, entry_sha, "upstream", caplog)


def test_standalone_detached_paired_head_uses_checked_out_commit(tmp_path, caplog):
    goal, paired, _entry_sha = _paired_checkout_without_upstream(tmp_path)
    current = _git(paired, "rev-parse", "HEAD")
    _git(paired, "checkout", "--detach", current)
    _assert_paired_baseline(goal, paired, current, "detached HEAD", caplog)


def test_colliding_tag_does_not_hide_recorded_branch_base(tmp_path, caplog):
    goal, paired, entry_sha = _paired_checkout_without_upstream(tmp_path)
    _git(paired, "config", "branch.goal-project.booleyBase", entry_sha)
    _git(paired, "tag", "goal-project")
    _git(paired, "branch", "--set-upstream-to=project-source")
    # Make upstream newer than the recorded base so fallback is observable.
    source = goal.parent.parent
    (source / "source.txt").write_text("new source\n", encoding="utf-8")
    _commit_all(source, "new source")
    _git(paired, "merge", "project-source")
    _assert_paired_baseline(goal, paired, entry_sha, "recorded base", caplog)


@pytest.mark.parametrize("upstream", [False, True])
@pytest.mark.parametrize(
    "recorded",
    ["missing-commit", "f" * 40, "", "HEAD", "project-source", "--help", "blob", "short"],
)
def test_invalid_recorded_pairing_base_is_refused(tmp_path, caplog, recorded, upstream):
    goal, paired, _entry_sha = _paired_checkout_without_upstream(tmp_path)
    if recorded == "blob":
        recorded = _git(paired, "rev-parse", "HEAD:cores/top.core")
    elif recorded == "short":
        recorded = _git(paired, "rev-parse", "--short", "HEAD")
    _git(paired, "config", "branch.goal-project.booleyBase", recorded)
    if upstream:
        _git(paired, "branch", "--set-upstream-to=project-source")
    _assert_paired_baseline_refuses(goal, paired, "invalid recorded pairing base")
    assert "Paired Checkout baseline:" not in caplog.text


@pytest.mark.parametrize("source", ["recorded base", "upstream"])
def test_standalone_unrelated_history_refuses_without_fallback(tmp_path, source):
    goal, paired, entry_sha = _paired_checkout_without_upstream(tmp_path)
    _git(paired, "config", "branch.goal-project.booleyBase", entry_sha)
    _git(paired, "checkout", "--orphan", "unrelated")
    _git(paired, "commit", "-qm", "unrelated root")
    if source == "recorded base":
        _git(paired, "config", "branch.unrelated.booleyBase", entry_sha)
        _git(paired, "branch", "--set-upstream-to=unrelated")
    else:
        _git(paired, "branch", "--set-upstream-to=project-source")
    _assert_paired_baseline_refuses(goal, paired, "fork point")


def test_nonancestor_recorded_base_uses_older_common_ancestor(tmp_path, caplog):
    goal, paired, entry_sha = _paired_checkout_without_upstream(tmp_path)
    recorded = _git(paired, "rev-parse", "HEAD")
    _git(paired, "config", "branch.goal-project.booleyBase", recorded)
    _git(paired, "reset", "--hard", entry_sha)
    (paired / "cores/top.core").write_text("recipe: rewritten\n", encoding="utf-8")
    _commit_all(paired, "rewritten history")
    _assert_paired_baseline(goal, paired, entry_sha, "recorded base", caplog)
    assert _git(paired, "config", "branch.goal-project.booleyBase") == recorded


@pytest.mark.parametrize("detached", [False, True])
def test_explicit_pairing_pin_bypasses_standalone_policy(tmp_path, caplog, detached):
    from booley.evidence.acceptance import PairedProjectBaseline

    goal, paired, entry_sha = _paired_checkout_without_upstream(tmp_path)
    _git(paired, "config", "branch.goal-project.booleyBase", "invalid")
    _git(paired, "branch", "--set-upstream-to=project-source")
    if detached:
        _git(paired, "checkout", "--detach", "HEAD")
    policy = PairedProjectBaseline.entry_pinned(entry_sha)
    with baseline_worktree(goal, "HEAD", paired_project=policy) as baseline:
        assert not (baseline / ".booley/.git").exists()
        assert (baseline / ".booley/cores/top.core").read_text().strip() == _git(
            paired, "show", f"{entry_sha}:cores/top.core"
        )
    assert not baseline.exists()
    assert "Paired Checkout baseline:" not in caplog.text


@pytest.mark.parametrize("probe", ["symbolic-ref", "config"])
@pytest.mark.parametrize("failure", ["timeout", "os", "status"])
def test_pairing_probe_failure_never_selects_another_source(tmp_path, monkeypatch, probe, failure):
    from booley.flows import baseline_worktree as module

    goal, paired, entry_sha = _paired_checkout_without_upstream(tmp_path)
    _git(paired, "config", "branch.goal-project.booleyBase", entry_sha)
    _git(paired, "branch", "--set-upstream-to=project-source")
    # Private seam: only the pairing probes fail here, which no real git
    # repository can be made to do on demand, so the test wraps the helper.
    real_git = module._git

    def failing_git(cwd, *args, timeout):
        if cwd == paired and args[0] == probe:
            if failure == "timeout":
                raise subprocess.TimeoutExpired(["git", *args], timeout)
            if failure == "os":
                raise OSError("cannot launch Git")
            return subprocess.CompletedProcess(["git", *args], 1, "", "probe failed")
        return real_git(cwd, *args, timeout=timeout)

    monkeypatch.setattr(module, "_git", failing_git)
    _assert_paired_baseline_refuses(goal, paired, "Paired Checkout")


def test_symbolic_head_outside_branch_namespace_refuses(tmp_path):
    goal, paired, _entry_sha = _paired_checkout_without_upstream(tmp_path)
    _git(paired, "tag", "elsewhere")
    _git(paired, "symbolic-ref", "HEAD", "refs/tags/elsewhere")
    _assert_paired_baseline_refuses(goal, paired, "Paired Checkout")


@pytest.mark.parametrize("rule", ["recorded base", "upstream", "detached HEAD"])
def test_paired_baseline_selection_reaches_flow_progress_without_info_logging(tmp_path, rule):
    from booley.flows.terminal_progress import TerminalProgress

    goal, paired, entry_sha = _paired_checkout_without_upstream(tmp_path)
    expected = entry_sha
    if rule == "recorded base":
        _git(paired, "config", "branch.goal-project.booleyBase", entry_sha)
    elif rule == "upstream":
        _git(paired, "branch", "--set-upstream-to=project-source")
    else:
        _git(paired, "checkout", "--detach", "HEAD")
        expected = _git(paired, "rev-parse", "HEAD")
    stream = io.StringIO()
    observer = TerminalProgress("synth", "synth_core", goal, stream=stream)
    logger = logging.getLogger("booley.flows.baseline_worktree")
    previous = logger.level
    logger.setLevel(logging.WARNING)
    try:
        with observer.installed(), baseline_worktree(goal, "HEAD"):
            pass
    finally:
        logger.setLevel(previous)
    assert f"baseline: Paired Checkout {rule} -> {expected}" in stream.getvalue()


def test_paired_baseline_without_progress_observer_emits_no_direct_output(tmp_path, capsys):
    goal, paired, entry_sha = _paired_checkout_without_upstream(tmp_path)
    _git(paired, "config", "branch.goal-project.booleyBase", entry_sha)
    with baseline_worktree(goal, "HEAD"):
        pass
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""


@pytest.mark.parametrize("case", ["project-rtl", "booley-authored"])
def test_versioned_booley_dir_missing_link_target_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    temp_root = _isolate_tmpdir(tmp_path, monkeypatch)
    outer = tmp_path / "outer"
    outer.mkdir()
    _init_repo(outer)
    (outer / ".git/info/exclude").write_text("/.booley\n", encoding="utf-8")
    (outer / "rtl").mkdir()
    (outer / "rtl/top.v").write_text("module top; endmodule\n", encoding="utf-8")
    _commit_all(outer, "add rtl")

    project = outer / ".booley"
    (project / "cores/ip").mkdir(parents=True)
    _git(project, "init", "-q")
    _git(project, "config", "user.email", "t@example.com")
    _git(project, "config", "user.name", "Test")
    (project / ".gitignore").write_text("/worktrees/\n", encoding="utf-8")
    (project / "cores/ip/top.core").write_text("CAPI=2:\nname: x:ip:top:1\n", encoding="utf-8")
    if case == "project-rtl":
        symlink_or_skip(project / "cores/ip/rtl", Path("../../../rtl"), target_is_directory=True)
        expected_link = r"\.booley[\\/]cores[\\/]ip[\\/]rtl"
        ref = "HEAD~1"
    else:
        symlink_or_skip(project / "cores/tools", Path("../tools"), target_is_directory=True)
        expected_link = r"\.booley[\\/]cores[\\/]tools"
        ref = "HEAD"
    _commit_all(project, "project baseline")

    ticket = project / "worktrees/ticket"
    _git(outer, "worktree", "add", "-b", "ticket", str(ticket), "HEAD")
    paired = ticket / ".booley"
    _git(project, "worktree", "add", "-b", "booley-ticket/ticket", str(paired), "master")
    _git(paired, "branch", "--set-upstream-to=master")
    if case == "booley-authored":
        (paired / "tools").mkdir()
        (paired / "tools/top.sdc").write_text("create_clock clk\n", encoding="utf-8")
        _commit_all(paired, "add tools on ticket")

    with pytest.raises(BaselineWorktreeError, match=expected_link), baseline_worktree(ticket, ref):
        pass
    assert list(temp_root.iterdir()) == []


@pytest.mark.parametrize(
    ("attr_line", "expected_cause"),
    [
        ("*.v filter=lfs diff=lfs merge=lfs -text\n", "Git LFS"),
        ("*.v filter=custom\n", "filter"),
        ("*.v working-tree-encoding=UTF-16\n", "working-tree-encoding"),
    ],
    ids=["lfs", "filter", "working-tree-encoding"],
)
def test_filter_and_encoding_attributes_are_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, attr_line: str, expected_cause: str
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    temp_root = _isolate_tmpdir(tmp_path, monkeypatch)
    head = _commit_attribute_repo(repo, attr_line)

    with (
        pytest.raises(
            BaselineWorktreeError,
            match=rf"unsupported committed input transformation: top\.v.*{expected_cause}",
        ),
        baseline_worktree(repo, head),
    ):
        pass
    assert _worktree_count(repo) == 1
    assert list(temp_root.iterdir()) == []


def test_committed_booley_dir_symlink_is_refused_without_touching_live_links(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_repo(repo)
    temp_root = _isolate_tmpdir(tmp_path, monkeypatch)
    live_dir = tmp_path / "live-booley"
    (live_dir / "cores").mkdir(parents=True)
    live_link = live_dir / "cores/rtl"
    symlink_or_skip(live_link, Path("../rtl"), target_is_directory=True)
    symlink_or_skip(repo / ".booley", live_dir, target_is_directory=True)
    _commit_all(repo, "commit escaping booley symlink")

    with (
        pytest.raises(BaselineWorktreeError, match=r"committed symlink \.booley"),
        baseline_worktree(repo, "HEAD"),
    ):
        pass
    assert live_link.readlink() == Path("../rtl")
    assert list(temp_root.iterdir()) == []


def test_partially_tracked_booley_dir_preserves_committed_and_adds_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_repo(repo)
    _isolate_tmpdir(tmp_path, monkeypatch)
    (repo / ".booley").mkdir()
    (repo / ".booley/booley.toml").write_text("# v1\n", encoding="utf-8")
    _commit_all(repo, "commit v1 booley.toml")
    (repo / ".booley/booley.toml").write_text("# v2\n", encoding="utf-8")
    _commit_all(repo, "commit v2 booley.toml")
    (repo / ".booley/cores/ip").mkdir(parents=True)
    (repo / ".booley/cores/ip/top.core").write_text(
        "CAPI=2:\nname: x:ip:top:1\n", encoding="utf-8"
    )

    with baseline_worktree(repo, "HEAD~1") as wt:
        assert (wt / ".booley/booley.toml").read_text(encoding="utf-8") == "# v1\n"
        assert (wt / ".booley/cores/ip/top.core").read_text(encoding="utf-8").startswith("CAPI=2:")


def test_transient_booley_target_uses_booley_dir_class(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outer = tmp_path / "outer"
    project = tmp_path / "project"
    outer.mkdir()
    project.mkdir()
    _init_repo(outer)
    _init_repo(project)
    (outer / ".git/info/exclude").write_text("/.booley\n", encoding="utf-8")
    symlink_or_skip(outer / ".booley", project, target_is_directory=True)
    (project / "cores/ip").mkdir(parents=True)
    symlink_or_skip(
        project / "cores/ip/cache", Path("../../result-cache/entry"), target_is_directory=True
    )
    _commit_all(project, "add result-cache link")
    (project / "result-cache/entry").mkdir(parents=True)
    (project / "result-cache/entry/data.txt").write_text("live-cache\n", encoding="utf-8")
    _isolate_tmpdir(tmp_path, monkeypatch)

    with baseline_worktree(outer, "HEAD") as wt:
        assert (wt / ".booley/cores/ip/cache/data.txt").read_text(
            encoding="utf-8"
        ) == "live-cache\n"

    # Missing authored VERSIONED path matching unanchored 'tmp/' must be refused, not read live.
    symlink_or_skip(
        project / "cores/ip/tmp_input", Path("../../tools/tmp/input.v"), target_is_directory=False
    )
    _commit_all(project, "add authored tools/tmp link")
    (project / "tools/tmp").mkdir(parents=True)
    (project / "tools/tmp/input.v").write_text("live-only\n", encoding="utf-8")

    with (
        pytest.raises(BaselineWorktreeError, match=r"\.booley/cores/ip/tmp_input"),
        baseline_worktree(outer, "HEAD"),
    ):
        pass


def test_main_booley_dir_ignores_other_project_env_and_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from booley.core.booley_dir import reset_cache, resolve_booley_dir
    from booley.flows.baseline_worktree import _main_booley_dir

    project_a = tmp_path / "project_a"
    project_b = tmp_path / "project_b"
    (project_a / ".booley").mkdir(parents=True)
    (project_b / ".booley").mkdir(parents=True)
    monkeypatch.setenv("BOOLEY_DIR", str(project_a / ".booley"))
    reset_cache()
    assert resolve_booley_dir() == (project_a / ".booley").resolve()
    assert _main_booley_dir(project_b) == (project_b / ".booley").resolve()
