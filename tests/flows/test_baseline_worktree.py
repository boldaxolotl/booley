"""Tests for the ephemeral baseline commit export helper (:mod:`booley.flows.baseline_worktree`).

These exercise the real commit export mechanism against a throwaway repo — no
mocking — since the whole point of the helper is that it exports the baseline
commit without disturbing the caller's working tree.
"""

from __future__ import annotations

import subprocess
import tempfile
import tomllib
from pathlib import Path

import pytest

from booley.flows.baseline_worktree import BaselineWorktreeError, baseline_worktree, git_short_sha
from booley.flows.run_evidence import git_full_sha
from tests.conftest import symlink_or_skip
from tests.git_support import repository
from tests.subprocess_budget import run_bounded_child


@pytest.fixture(autouse=True)
def _select_worktree_state(tmp_path: Path, monkeypatch):

    state = tmp_path / ".booley"
    state.mkdir(exist_ok=True)
    monkeypatch.setenv("BOOLEY_DIR", str(state))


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
    (booley_dir / "config").mkdir(parents=True, exist_ok=True)
    (booley_dir / "config" / "booley.toml").write_bytes(
        b"[flows.synth]\nenabled = true\n[flows.fpga]\nenabled = true\n[jobs.seats]\nvivado = 1\n"
    )
    if topology == "plain":
        return project, revision, Path("rtl/top.v")
    (booley_dir / "config" / "cores/ip").mkdir(parents=True)
    (booley_dir / "config" / "cores/ip/top.core").write_bytes(
        b"CAPI=2:\nname: acme:lib:top:1\nfilesets:\n  rtl:\n    files: [rtl/top.v]\n"
        b"    file_type: verilogSource\n"
    )
    symlink_or_skip(
        booley_dir / "config" / "cores/ip/rtl", Path("../../../../rtl"), target_is_directory=True
    )
    return project, revision, Path(".booley/config/cores/ip/rtl/top.v")


@pytest.mark.parametrize("git_hook", [False, True], ids=["shell", "git-hook"])
def test_yields_baseline_content_and_leaves_tree_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git_hook: bool
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_repo(repo)
    temp_root = _isolate_tmpdir(tmp_path, monkeypatch)
    # A dirty working-tree edit that an in-place checkout would clobber.
    (repo / "f.txt").write_text("dirty\n", encoding="utf-8")

    if git_hook:  # Git runs a hook with its own repository selected
        monkeypatch.setenv("GIT_DIR", str(repository(tmp_path / "foreign") / ".git"))
    with baseline_worktree(repo, "HEAD~1") as wt:
        assert (wt / "f.txt").read_text(encoding="utf-8") == "v1\n"
        assert wt.resolve().is_relative_to(temp_root.resolve())
        assert not (wt / ".git").exists()
        assert (repo / "f.txt").read_text(encoding="utf-8") == "dirty\n"

    monkeypatch.delenv("GIT_DIR", raising=False)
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
    """Stealth cores live in the git-excluded ``.booley/``,
    so a bare checkout has none — the helper must mirror them in, or a
    stealth-only project's baseline run would scan zero cores."""
    _init_repo(tmp_path)
    stealth = tmp_path / ".booley" / "config" / "cores" / "ip"
    (stealth / "config").mkdir(parents=True, exist_ok=True)
    (stealth / "top.core").write_text("CAPI=2:\nname: x:ip:top:1.0\n", encoding="utf-8")

    with baseline_worktree(tmp_path, "HEAD~1") as wt:
        copied = wt / ".booley" / "config" / "cores" / "ip" / "top.core"
        assert copied.read_text(encoding="utf-8").startswith("CAPI=2:")

    # The copied (untracked) files must not break force-removal on exit.
    assert not wt.exists()
    # ...and the real stealth cores are untouched.
    assert (stealth / "top.core").is_file()


def _stealth_core_linking_to_rtl(repo: Path, link_name: str = "rtl") -> Path:
    """A stealth core dir whose fileset reaches repo-root ``rtl/`` via a
    core-relative resolution link. Returns the link path."""
    core_dir = repo / ".booley" / "config" / "cores" / "ip"
    core_dir.mkdir(parents=True)
    (core_dir / "top.core").write_text("CAPI=2:\nname: x:ip:top:1.0\n", encoding="utf-8")
    link = core_dir / link_name
    # config/cores/ip -> cores -> config -> .booley -> Project Root
    link.symlink_to(Path("..", "..", "..", "..", "rtl"), target_is_directory=True)
    return link


def test_resolution_symlink_is_preserved_not_dereferenced(tmp_path: Path) -> None:
    """The delta-lying bug: ``copytree`` dereferencing a resolution link copies
    the LIVE working tree's RTL into the baseline export, so both sides of a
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
    (core_dir / "top.v").symlink_to("../../../../rtl/top.v")

    with baseline_worktree(tmp_path, "HEAD~1") as wt:
        copied_file = wt / ".booley" / "config" / "cores" / "ip" / "top.v"
        assert copied_file.is_symlink(), "resolution link was dereferenced into a real file"
        assert copied_file.read_text(encoding="utf-8") == "baseline\n"

        copied = wt / ".booley" / "config" / "cores" / "ip" / "rtl"
        assert copied.is_symlink(), "resolution link was dereferenced into a real dir"
        # It resolves inside the export, onto the *baseline* revision...
        assert (copied / "top.v").read_text(encoding="utf-8") == "baseline\n"
        assert (copied / "top.v").resolve() == (wt / "rtl" / "top.v").resolve()
        # ...while the live tree keeps the modified RTL.
        assert (rtl / "top.v").read_text(encoding="utf-8") == "modified\n"


def test_absolute_in_project_symlink_is_rebased_onto_the_worktree(tmp_path: Path) -> None:
    """An absolute link still names the live tree after a verbatim copy — it
    must be rewritten to the export's own copy of the same path."""
    _init_repo(tmp_path)
    rtl = tmp_path / "rtl"
    rtl.mkdir()
    (rtl / "top.v").write_text("baseline\n", encoding="utf-8")
    _commit_all(tmp_path, "add rtl")
    (rtl / "top.v").write_text("modified\n", encoding="utf-8")
    _commit_all(tmp_path, "modify rtl")
    core_dir = tmp_path / ".booley" / "config" / "cores" / "ip"
    core_dir.mkdir(parents=True, exist_ok=True)
    (core_dir / "rtl").symlink_to(rtl)  # absolute target

    with baseline_worktree(tmp_path, "HEAD~1") as wt:
        copied = wt / ".booley" / "config" / "cores" / "ip" / "rtl"
        assert copied.is_symlink()
        assert (copied / "top.v").read_text(encoding="utf-8") == "baseline\n"


def test_symlink_outside_the_project_is_left_verbatim(tmp_path: Path, monkeypatch) -> None:
    """A link to a shared tree outside the project names the same thing from
    either tree; rebasing it would invent a path that does not exist."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_repo(repo)
    shared = tmp_path / "shared"
    shared.mkdir()
    (shared / "lib.v").write_text("vendor\n", encoding="utf-8")
    core_dir = repo / ".booley" / "config" / "cores" / "ip"
    core_dir.mkdir(parents=True, exist_ok=True)
    (core_dir / "vendor").symlink_to(shared)

    monkeypatch.setenv("BOOLEY_DIR", str(repo / ".booley"))

    with baseline_worktree(repo, "HEAD") as wt:
        copied = wt / ".booley" / "config" / "cores" / "ip" / "vendor"
        assert copied.is_symlink()
        assert (copied / "lib.v").read_text(encoding="utf-8") == "vendor\n"


def test_link_into_the_state_dir_follows_the_live_tree(tmp_path: Path) -> None:
    """``cores/worktrees -> ../worktrees`` (a core pinning a frozen checkout)
    lives in the git-excluded ``.booley/``, so no checkout has one — the link
    must keep naming the LIVE Booley Directory instead of dangling."""
    _init_repo(tmp_path)
    frozen = tmp_path / ".booley" / "common" / "worktrees" / "pinned"
    frozen.mkdir(parents=True, exist_ok=True)
    (frozen / "top.v").write_text("frozen\n", encoding="utf-8")
    core_dir = tmp_path / ".booley" / "config" / "cores" / "ip"
    core_dir.mkdir(parents=True, exist_ok=True)
    (core_dir / "worktrees").symlink_to("../../../common/worktrees")

    with baseline_worktree(tmp_path, "HEAD") as wt:
        copied = wt / ".booley" / "config" / "cores" / "ip" / "worktrees"
        assert (copied / "pinned" / "top.v").read_text(encoding="utf-8") == "frozen\n"


def test_stealth_core_inputs_elsewhere_in_booley_directory_are_mirrored(tmp_path: Path) -> None:
    """A stealth core names other Booley Directory files (an SDC, a wrapper);
    the baseline needs them too, or Target resolution fails on missing files."""
    _init_repo(tmp_path)
    project = tmp_path / ".booley"
    (project / "config" / "cores").mkdir(parents=True)
    (project / "config" / "cores" / "top.core").write_text("CAPI=2:\n", encoding="utf-8")
    (project / "config" / "tools").mkdir()
    (project / "config" / "tools" / "top.sdc").write_text("create_clock\n", encoding="utf-8")
    (project / "config" / "cores" / "tools").symlink_to("../tools")
    (project / "common" / "worktrees" / "other").mkdir(parents=True)
    (project / "common" / "worktrees" / "other" / "big.v").write_text("x\n", encoding="utf-8")
    (project / "common" / "runtime").mkdir(parents=True)
    (project / "common" / "runtime" / "state.json").write_text("{}\n", encoding="utf-8")

    with baseline_worktree(tmp_path, "HEAD") as wt:
        mirrored = wt / ".booley"
        assert (mirrored / "config" / "tools" / "top.sdc").read_text(
            encoding="utf-8"
        ) == "create_clock\n"
        # A link to a mirrored directory names the copy, not the live tree.
        assert (mirrored / "config" / "cores" / "tools").readlink() == Path("../tools")
        assert not (mirrored / "common").exists()
        assert not (mirrored / "common").exists()
        assert not list(mirrored.glob(".baseline-wt-*"))


@pytest.mark.parametrize("repository", [False, True], ids=["plain", "repository"])
def test_baseline_snapshot_and_booley_directory_repository_refusal(
    tmp_path: Path, repository: bool
) -> None:
    """A Snapshot skips transient/unclassified paths; a nested repository refuses the baseline."""
    _init_repo(tmp_path)
    (tmp_path / ".git/info/exclude").write_text("/.booley\n", encoding="utf-8")
    project = tmp_path / ".booley"
    (project / "config" / "cores").mkdir(parents=True)
    (project / "config" / "cores" / "top.core").write_text("CAPI=2:\n", encoding="utf-8")
    if repository:
        _git(project, "init", "-q")
        _git(project, "config", "user.name", "Test")
        _git(project, "config", "user.email", "t@example.invalid")
        _commit_all(project, "config")
    (project / "unclassified").mkdir()
    (project / "unclassified" / "note.txt").write_text("skip\n", encoding="utf-8")
    (project / "common" / "runtime").mkdir(parents=True)
    (project / "common" / "runtime" / "state.json").write_text("{}\n", encoding="utf-8")

    if repository:
        refs, index = _git(project, "for-each-ref"), (project / ".git/index").read_bytes()
        with (
            pytest.raises(BaselineWorktreeError, match=r"its own Git repository.*booley doctor"),
            baseline_worktree(tmp_path, "HEAD"),
        ):
            pytest.fail("a nested Booley Directory repository must refuse before yielding")
        assert (_git(project, "for-each-ref"), (project / ".git/index").read_bytes()) == (
            refs,
            index,
        )
        return
    with baseline_worktree(tmp_path, "HEAD") as wt:
        mirrored = wt / ".booley"
        assert (mirrored / "config" / "cores" / "top.core").is_file()
        assert not (mirrored / "unclassified").exists()
        assert not (mirrored / "common").exists()
        assert not (mirrored / ".git").exists()


def test_link_within_the_cores_tree_stays_verbatim(tmp_path: Path) -> None:
    """A link between two mirrored cores resolves inside the copy already."""
    _init_repo(tmp_path)
    cores = tmp_path / ".booley" / "config" / "cores"
    (cores / "common").mkdir(parents=True)
    (cores / "common" / "util.v").write_text("util\n", encoding="utf-8")
    (cores / "ip").mkdir()
    (cores / "ip" / "shared").symlink_to("../common")

    with baseline_worktree(tmp_path, "HEAD") as wt:
        copied = wt / ".booley" / "config" / "cores" / "ip" / "shared"
        assert copied.readlink() == Path("../common")
        assert (copied / "util.v").read_text(encoding="utf-8") == "util\n"


def test_link_target_missing_from_the_ref_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The target exists in the working tree but not in the checkout (untracked
    or added after the ref) — the baseline cannot be built from that ref, and
    saying so beats a dangling path the Flows resolve however they like."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_repo(repo)
    (repo / "rtl").mkdir()
    (repo / "rtl" / "top.v").write_text("generated\n", encoding="utf-8")  # never committed
    _stealth_core_linking_to_rtl(repo)

    temp_root = _isolate_tmpdir(tmp_path, monkeypatch)
    with (
        pytest.raises(BaselineWorktreeError, match="no source for Booley Directory link"),
        baseline_worktree(repo, "HEAD"),
    ):
        pass
    # The failed setup still cleaned its export up.
    assert list(temp_root.iterdir()) == []


def _write_hook(project: Path, script: str) -> None:
    hook = project / ".booley" / "config" / "hooks" / "post-setup.sh"
    hook.parent.mkdir(parents=True, exist_ok=True)
    hook.write_bytes(f"{script}\n".encode())


def test_a_hook_built_link_target_lifts_the_refusal(tmp_path: Path) -> None:
    _init_repo(tmp_path)
    (tmp_path / "rtl").mkdir()
    (tmp_path / "rtl" / "top.v").write_text("generated\n", encoding="utf-8")  # never committed
    _stealth_core_linking_to_rtl(tmp_path)
    _write_hook(tmp_path, "mkdir -p rtl && echo built > rtl/top.v")

    with baseline_worktree(tmp_path, "HEAD") as baseline:
        assert (baseline / ".booley/config/cores/ip/rtl/top.v").read_text() == "built\n"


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


@pytest.mark.parametrize("runtime", ["host", "sandbox"])
@pytest.mark.parametrize("with_cores", [True, False], ids=["stealth-cores", "config-only"])
def test_linked_worktree_baseline_mirrors_its_own_booley_directory(
    tmp_path: Path, monkeypatch, with_cores: bool, runtime: str
) -> None:
    """A linked worktree's baseline reads that worktree's cores and configuration.

    In the Sandbox ``BOOLEY_DIR`` selects the Main Booley Directory, but the
    baseline of a worktree must still be built from the worktree's own files.
    """
    from booley.core.booley_dir import BooleyPaths
    from booley.runtime.worktrees import untracked_common_paths
    from tests.booley_checkouts_support import linked_worktree

    main, worktree = linked_worktree(tmp_path, monkeypatch, layout="snapshot", runtime=runtime)
    own = worktree / ".booley"
    (main / ".booley" / "config" / "booley.toml").write_text("# main\n", encoding="utf-8")
    (own / "config" / "booley.toml").write_text("# worktree\n", encoding="utf-8")
    for directory, label in ((main / ".booley", "main"), (own, "worktree")):
        if with_cores:
            core = directory / "config" / "cores" / "ip"
            core.mkdir(parents=True)
            (core / "top.core").write_text(
                f"CAPI=2:\nname: {label}:ip:top:1.0\n", encoding="utf-8"
            )

    temp_root = _isolate_tmpdir(tmp_path, monkeypatch)
    with baseline_worktree(worktree, "HEAD") as baseline:
        assert baseline.resolve().is_relative_to(temp_root.resolve())
        assert not (baseline / ".git").exists()
        assert untracked_common_paths(worktree, own) == []
        copied = BooleyPaths.for_checkout(baseline).checkout_dir
        assert copied == baseline / ".booley"
        assert (copied / "config" / "booley.toml").read_text(encoding="utf-8") == "# worktree\n"
        if with_cores:
            top = copied / "config" / "cores" / "ip" / "top.core"
            assert "worktree:ip:top" in top.read_text(encoding="utf-8")


def test_nonstealth_ignored_project_baseline_keeps_live_tests_resolution(tmp_path: Path) -> None:
    from booley.core.booley_dir import BooleyPaths

    _init_repo(tmp_path)
    (tmp_path / ".git/info/exclude").write_text("/.booley\n", encoding="utf-8")
    project = tmp_path / ".booley"
    (project / "config").mkdir(parents=True, exist_ok=True)
    (project / "config" / "booley.toml").write_text("[stealth]\nenabled=false\n", encoding="utf-8")
    tests = project / "config" / "tests.toml"
    tests.write_text('[top]\ntests=["smoke"]\n', encoding="utf-8")
    with baseline_worktree(tmp_path, "HEAD") as worktree:
        assert BooleyPaths.for_checkout(worktree).checkout_dir == worktree / ".booley"
        assert (
            BooleyPaths.for_checkout(worktree).checkout_dir / "config" / "tests.toml"
        ).read_bytes() == tests.read_bytes()


def test_git_shas_come_from_the_given_checkout(tmp_path: Path, monkeypatch) -> None:
    _init_repo(tmp_path)
    head = _git(tmp_path, "rev-parse", "HEAD")
    monkeypatch.setenv("GIT_DIR", str(repository(tmp_path / "foreign") / ".git"))
    assert git_full_sha("HEAD", tmp_path) == head
    short = git_short_sha("HEAD", tmp_path)
    assert head.startswith(short)
    assert len(short) >= 7
    # An unresolvable ref degrades instead of raising.
    assert git_full_sha("no-such-ref", tmp_path) is None
    assert git_short_sha("no-such-ref", tmp_path) == "no-such-"


def test_standalone_project_baseline_copies_stealth_cores(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:

    monkeypatch.delenv("BOOLEY_DIR", raising=False)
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

    with baseline_worktree(root, "HEAD~1") as baseline:
        copied = baseline / ".booley/config/cores/ip"
        assert (copied / "top.core").is_file()
        assert (copied / "rtl/top.v").read_text(encoding="utf-8") == "old\n"
        assert not (baseline / ".booley/.git").exists()
        assert (baseline / "vendor/dependency/f.txt").read_text(encoding="utf-8") == "v1\n"
        assert (dependency / "f.txt").read_text(encoding="utf-8") == "v2\n"
        assert (link / "top.v").read_text(encoding="utf-8") == "current\n"
    assert not baseline.exists()


def _project_topology_checkout(tmp_path: Path, monkeypatch) -> tuple[Path, str]:
    """Real historical RTL and authored Targets shared by baseline caller regressions."""

    outer = tmp_path / "topology-source"
    outer.mkdir()
    _init_repo(outer)
    (outer / ".git/info/exclude").write_text("/.booley\n", encoding="utf-8")
    (outer / "rtl").mkdir()
    (outer / "rtl/top.v").write_text("module top; // historical\nendmodule\n", encoding="utf-8")
    (outer / "top.core").write_text(
        "CAPI=2:\nname: acme:lib:top:1\nfilesets:\n"
        "  rtl:\n    files: [rtl/top.v]\n    file_type: verilogSource\n"
        "targets:\n"
        "  sim_core:\n    default_tool: icarus\n    filesets: [rtl]\n    toplevel: top\n"
        "  synth_core:\n    default_tool: yosys\n    filesets: [rtl]\n    toplevel: top\n"
        "  fpga_core:\n    default_tool: vivado\n    filesets: [rtl]\n    toplevel: top\n",
        encoding="utf-8",
    )
    _commit_all(outer, "historical RTL")
    revision = run_bounded_child(
        ["git", "rev-parse", "HEAD"], cwd=outer, check=True
    ).stdout.strip()
    (outer / "rtl/top.v").write_text("module top; // current\nendmodule\n", encoding="utf-8")
    _commit_all(outer, "current RTL")
    project = outer / ".booley"
    (project / "config").mkdir(parents=True, exist_ok=True)
    (project / "config" / "booley.toml").write_text(
        "[flows.sim]\nrun_cwd = '.'\n[flows.synth]\nenabled = true\n"
        "[flows.fpga]\nenabled = true\n[jobs.seats]\nvivado = 1\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("BOOLEY_DIR", str(project))
    return outer, revision


def _assert_topology_baseline(root: Path, candidate: Path, selector: str) -> None:
    from booley.targets.catalog import TargetCatalog

    assert root != candidate
    assert "historical" in (root / "rtl/top.v").read_text(encoding="utf-8")
    assert "current" in (candidate / "rtl/top.v").read_text(encoding="utf-8")
    config = tomllib.loads(
        (root / ".booley" / "config" / "booley.toml").read_text(encoding="utf-8")
    )
    assert config["flows"]["sim"]["run_cwd"] == "."
    assert TargetCatalog.build(root).select(selector).identity == f"acme:lib:top:1#{selector}"


@pytest.mark.parametrize("failure", ["body", "planning"])
def test_standalone_project_baseline_failure_cleans_worktree(tmp_path, monkeypatch, failure):
    root, revision = _project_topology_checkout(tmp_path, monkeypatch)
    if failure == "planning":
        (root / "missing.v").write_text("generated\n", encoding="utf-8")
        (root / ".booley/config/cores/ip").mkdir(parents=True)
        (root / ".booley/config/cores/ip/missing").symlink_to("../../../../missing.v")
        with (
            pytest.raises(BaselineWorktreeError, match="no source for Booley Directory link"),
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

    root = tmp_path / "outer"
    root.mkdir()
    _init_repo(root)
    project = tmp_path / "external"
    (project / "config").mkdir(parents=True, exist_ok=True)
    _init_repo(project)
    (project / "config" / "cores").mkdir()
    (project / "config" / "cores/top.core").write_text(
        "CAPI=2:\nname: acme:lib:top:1\n", encoding="utf-8"
    )
    _commit_all(project, "add top core")
    monkeypatch.setenv("BOOLEY_DIR", str(project))
    with baseline_worktree(root, "HEAD~1") as baseline:
        assert (baseline / "f.txt").read_text(encoding="utf-8") == "v1\n"
        assert (baseline / ".booley/config/cores/top.core").read_bytes() == (
            project / "config" / "cores/top.core"
        ).read_bytes()
        assert not (baseline / ".booley/.git").exists()
        assert (project / ".git").is_dir()
    assert not baseline.exists()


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
    (repo / ".booley" / "config").mkdir(parents=True, exist_ok=True)
    (repo / ".booley/config/booley.toml").write_text("# v1\n", encoding="utf-8")
    (repo / ".booley/config/cores/ip").mkdir(parents=True)
    (repo / ".booley/config/cores/ip/committed.core").write_text("v1-core\n", encoding="utf-8")
    _commit_all(repo, "commit v1 booley.toml")
    (repo / ".booley/config/booley.toml").write_text("# v2\n", encoding="utf-8")
    (repo / ".booley/config/cores/ip/committed.core").write_text("v2-core\n", encoding="utf-8")
    _commit_all(repo, "commit v2 booley.toml")
    (repo / ".booley/config/cores/ip/top.core").write_text(
        "CAPI=2:\nname: x:ip:top:1\n", encoding="utf-8"
    )

    with baseline_worktree(repo, "HEAD~1") as wt:
        assert (wt / ".booley/config/booley.toml").read_text(encoding="utf-8") == "# v1\n"
        assert (wt / ".booley/config/cores/ip/committed.core").read_text(
            encoding="utf-8"
        ) == "v1-core\n"
        assert (
            (wt / ".booley/config/cores/ip/top.core")
            .read_text(encoding="utf-8")
            .startswith("CAPI=2:")
        )


@pytest.mark.parametrize(
    "target_rel",
    ["common/result-cache/entry", "tmp/generated-rtl"],
    ids=["classified-common", "legacy-container"],
)
def test_transient_booley_target_uses_booley_dir_class(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target_rel: str
) -> None:
    outer = tmp_path / "outer"
    project = outer / ".booley"
    (project / "config").mkdir(parents=True, exist_ok=True)
    _init_repo(outer)
    (outer / ".git/info/exclude").write_text("/.booley\n", encoding="utf-8")
    (project / "config" / "cores/ip").mkdir(parents=True)
    symlink_or_skip(
        project / "config" / "cores/ip/cache",
        Path("..", "..", "..", *Path(target_rel).parts),
        target_is_directory=True,
    )
    (project / target_rel).mkdir(parents=True)
    (project / target_rel / "data.txt").write_text("live-cache\n", encoding="utf-8")
    _isolate_tmpdir(tmp_path, monkeypatch)

    with baseline_worktree(outer, "HEAD") as wt:
        assert (wt / ".booley/config/cores/ip/cache/data.txt").read_text(
            encoding="utf-8"
        ) == "live-cache\n"


def test_main_booley_dir_ignores_other_project_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from booley.core.booley_dir import BooleyPaths
    from booley.flows.baseline_worktree import main_booley_dir

    project_a = tmp_path / "project_a"
    project_b = tmp_path / "project_b"
    (project_a / ".booley").mkdir(parents=True)
    (project_b / ".booley").mkdir(parents=True)
    monkeypatch.setenv("BOOLEY_DIR", str(project_a / ".booley"))
    assert BooleyPaths.from_ambient().checkout_dir == (project_a / ".booley").resolve()
    assert main_booley_dir(project_b) == (project_b / ".booley").resolve()


def _write_old_layout_case(booley: Path, case: str) -> None:
    booley.mkdir()
    if case == "pipeline.toml":
        (booley / "pipeline.toml").write_bytes(b'[project]\nname = "old-pipe"\n')
    elif case == "waiver-dir":
        (booley / "booley.toml").write_bytes(
            b'[coverage.waivers]\nanchor = "project_data_repository"\ndirectory = "waivers"\n'
        )
        (booley / "waivers").mkdir()
        (booley / "waivers/a.toml").write_bytes(b"# old\n")
    else:
        (booley / "booley.toml").write_bytes(b'[project]\nname = "old"\n')
    if case == "post-setup-hook":
        (booley / "hooks").mkdir()
        (booley / "hooks/post-setup.py").write_bytes(
            b"import os, pathlib\n"
            b"pathlib.Path('.hook-ran.txt').write_text("
            b"f\"{os.getcwd()}\\n{os.environ['BOOLEY_PROJECT_ROOT']}\\n\", encoding='utf-8')\n"
        )
    elif case == "generators-dir":
        (booley / "generators").mkdir()
        (booley / "generators/old.py").write_bytes(b"# old\n")


@pytest.mark.parametrize(
    "case", ["booley.toml", "pipeline.toml", "post-setup-hook", "waiver-dir", "generators-dir"]
)
def test_old_layout_baseline_uses_commit_config_over_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_repo(repo)
    _isolate_tmpdir(tmp_path, monkeypatch)
    booley = repo / ".booley"
    _write_old_layout_case(booley, case)
    _commit_all(repo, "old layout")
    old_commit = _git(repo, "rev-parse", "HEAD")

    _git(repo, "rm", "-q", "-rf", ".booley")
    for rel, body in (
        ("config/booley.toml", b'[project]\nname = "today"\n'),
        ("config/tests.toml", b"# live-tests\n"),
        ("config/hooks/post-setup.sh", b"#!/bin/sh\necho live > .live-hook\n"),
        ("config/waivers/a.toml", b"# live-a\n"),
        ("config/waivers/b.toml", b"# live-b\n"),
        ("config/generators/old.py", b"# live-old\n"),
        ("config/generators/new.py", b"# live-new\n"),
    ):
        target = booley / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(body)
    _commit_all(repo, "migrated")

    with baseline_worktree(repo, old_commit) as wt:
        assert (wt / ".booley/config/tests.toml").read_text(encoding="utf-8") == "# live-tests\n"
        if case == "booley.toml":
            cfg = tomllib.loads((wt / ".booley/config/booley.toml").read_text(encoding="utf-8"))
            assert cfg["project"]["name"] == "old"
        elif case == "pipeline.toml":
            assert not (wt / ".booley/config/booley.toml").exists()
            cfg = tomllib.loads((wt / ".booley/config/pipeline.toml").read_text(encoding="utf-8"))
            assert cfg["project"]["name"] == "old-pipe"
        elif case == "post-setup-hook":
            assert not (wt / ".booley/config/hooks/post-setup.sh").exists()
            lines = (wt / ".hook-ran.txt").read_text(encoding="utf-8").splitlines()
            assert [Path(line).resolve() for line in lines] == [wt.resolve(), wt.resolve()]
        elif case == "waiver-dir":
            assert [p.name for p in (wt / ".booley/config/waivers").iterdir()] == ["a.toml"]
        else:
            assert [p.name for p in (wt / ".booley/config/generators").iterdir()] == ["old.py"]


def test_baseline_worktree_refuses_old_commit_with_cores(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_repo(repo)
    temp_root = _isolate_tmpdir(tmp_path, monkeypatch)
    (repo / ".booley/cores").mkdir(parents=True)
    (repo / ".booley/booley.toml").write_bytes(b"[project]\n")
    (repo / ".booley/cores/top.core").write_bytes(b"CAPI=2:\nname: x:ip:top:1\n")
    _commit_all(repo, "old with cores")
    old_commit = _git(repo, "rev-parse", "HEAD")
    _git(repo, "rm", "-q", "-rf", ".booley")
    (repo / ".booley/config").mkdir(parents=True)
    (repo / ".booley/config/booley.toml").write_bytes(b"[project]\n")
    _commit_all(repo, "migrated")

    with (
        pytest.raises(BaselineWorktreeError, match=rf"{old_commit[:12]}.*after the move"),
        baseline_worktree(repo, old_commit),
    ):
        pass
    assert list(temp_root.iterdir()) == []


def test_new_layout_hooks_and_partial_waivers_atomicity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_repo(repo)
    _isolate_tmpdir(tmp_path, monkeypatch)
    (repo / ".booley/config/hooks").mkdir(parents=True)
    (repo / ".booley/config/hooks/post-setup.py").write_bytes(b"pass\n")
    (repo / ".booley/config/waivers").mkdir(parents=True)
    (repo / ".booley/config/waivers/a.toml").write_bytes(b"# committed\n")
    _commit_all(repo, "partial new layout")
    base_commit = _git(repo, "rev-parse", "HEAD")

    (repo / ".booley/config/booley.toml").write_bytes(
        b'[coverage.waivers]\nanchor = "project_data_repository"\ndirectory = "waivers"\n'
    )
    (repo / ".booley/config/hooks/post-setup.sh").write_bytes(b"#!/bin/sh\nexit 1\n")
    (repo / ".booley/config/waivers/b.toml").write_bytes(b"# today\n")
    _commit_all(repo, "today")

    with baseline_worktree(repo, base_commit) as wt:
        assert [p.name for p in (wt / ".booley/config/hooks").iterdir()] == ["post-setup.py"]
        assert [p.name for p in (wt / ".booley/config/waivers").iterdir()] == ["a.toml"]
