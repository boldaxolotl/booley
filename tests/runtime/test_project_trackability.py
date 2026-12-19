"""Real Git evidence for owner-aware, source-preserving input diagnostics."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
from tests.conftest import reset_git_command_config
from tests.git_support import git
from tests.sandbox_venue_fake import place

from booley.core.host_shell import quote_arg
from booley.runtime import project_trackability as pt
from booley.runtime.runtime_context import RuntimeLocation


@pytest.fixture
def project(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / "xdg"))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(home / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    reset_git_command_config(monkeypatch)
    root = tmp_path / "rtl"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    selected = root / ".booley"
    (selected / "config").mkdir(parents=True, exist_ok=True)
    (selected / "config" / "booley.toml").write_text("[project]\nname = 'demo'\n")
    yield root, selected


@pytest.mark.parametrize("source_kind", ["root", "nested", "info", "explicit", "xdg", "home"])
def test_effective_exclusion_sources(project, source_kind, monkeypatch):
    root, selected = project
    sources = {
        "root": root / ".gitignore",
        "nested": selected / ".gitignore",
        "info": root / ".git/info/exclude",
        "explicit": root.parent / ("global : ignores" if os.name == "posix" else "global ignores"),
        "xdg": Path(os.environ["XDG_CONFIG_HOME"]) / "git/ignore",
        "home": Path(os.environ["HOME"]) / ".config/git/ignore",
    }
    source = sources[source_kind]
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text("# rule\nbooley.toml\n")
    if source_kind == "explicit":
        git(root, "config", "core.excludesFile", str(source))
    if source_kind == "home":
        monkeypatch.delenv("XDG_CONFIG_HOME")
    result = pt.inspect_project_trackability(root, selected)
    assert not result.errors
    assert len(result.ignored) == 1
    group = result.ignored[0]
    assert (group.line, group.pattern, group.paths) == (
        2,
        "booley.toml",
        (".booley/config/booley.toml",),
    )
    assert Path(group.source) == (
        source
        if source.is_relative_to(root.parent / "home") or source_kind == "explicit"
        else source.relative_to(root)
    )
    assert f"{group.source}:2:booley.toml" in group.message


def test_negations_and_tracked_inputs(project):
    root, selected = project
    git(root, "add", ".booley/config/booley.toml")
    (root / ".gitignore").write_text("booley.toml\n!booley.toml\n")
    assert not pt.inspect_project_trackability(root, selected).ignored
    (root / ".gitignore").write_text("booley.toml\n")
    result = pt.inspect_project_trackability(root, selected)
    assert result.ignored[0].paths == (".booley/config/booley.toml",)
    assert "new/untracked" in result.ignored[0].message


def test_ignored_configs_toml_is_not_an_audited_input(project):
    root, selected = project
    (selected / "config" / "configs.toml").write_text("ignored by Booley")
    (root / ".gitignore").write_text("configs.toml\n")
    assert not pt.inspect_project_trackability(root, selected).ignored


def test_ignored_ancestor_grouping_and_bounded_preview(project):
    root, selected = project
    inputs = selected / "config" / "cores"
    inputs.mkdir()
    separator = ":" if os.name == "posix" else "-"
    for number in range(10):
        (inputs / f"input {number}{separator}name.core").write_text("input")
    (root / ".gitignore").write_text(".booley/\n")
    result = pt.inspect_project_trackability(root, selected)
    group = result.ignored[0]
    assert len(group.paths) == 13
    assert f".booley/config/cores/input 0{separator}name.core" in group.paths
    assert "+8 more" in group.message


def test_audited_inputs_and_transient_pruning(project, monkeypatch):
    root, selected = project
    for name in (
        "plans/note.md",
        "handoffs/note.md",
        "output/report.txt",
        "cores/worktrees/huge/a",
        "config/cores/__pycache__/cache.pyc",
        "config/cores/compiled.pyc",
        "cores/tmp/scratch",
        ".git/objects/a",
        # Common Booley State: ignored, never a durable input.
        "docker/requirements.txt",
        "SETUP-PLAN.md",
    ):
        path = selected / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("local")
    for name in (
        "config/cores/a.core",
        "config/hooks/check.py",
        "config/generators/gen.py",
        "config/mcp_tools/check.py",
        "config/selftest/check.py",
        "config/pipeline.toml",
        "criteria.toml",
        "config/doctor-waivers.toml",
        "config/AGENTS.md",
        "tickets/history/t.md",
    ):
        path = selected / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("durable")
    original = pt.os.scandir

    def guarded(path):
        assert Path(path).name not in {"worktrees", "__pycache__", "tmp", ".git"}
        return original(path)

    monkeypatch.setattr(pt.os, "scandir", guarded)
    (root / ".gitignore").write_text(".booley/\n")
    result = pt.inspect_project_trackability(root, selected)
    paths = [p for g in result.ignored for p in g.paths]
    assert not result.errors
    assert ".booley/config/cores/a.core" in paths
    assert ".booley/config/cores/compiled.pyc" not in paths
    assert ".booley/common/docker/requirements.txt" not in paths
    assert ".booley/common/SETUP-PLAN.md" not in paths
    assert ".booley/tickets/history/t.md" not in paths
    assert not any(
        part in p for p in paths for part in ("plans/", "handoffs/", "output/", "huge/")
    )


@pytest.mark.parametrize("linked", [False, True])
def test_a_booley_directory_with_its_own_git_is_inspected_in_the_rtl_repository(project, linked):
    root, selected = project
    selected.rename(root.parent / "seed")
    owner = root.parent / "data" if linked else selected
    owner.mkdir()
    git(owner, "init", "-q", "-b", "main")
    (owner / "booley.toml").write_text("[project]\nname = 'demo'\n")
    git(owner, "add", "booley.toml")
    git(owner, "commit", "-qm", "seed")
    if linked:
        git(owner, "worktree", "add", "-q", "--detach", str(selected))
    (root / ".gitignore").write_text(".booley/\n")
    (selected / "config" / "cores").mkdir(parents=True)
    (selected / "config" / "cores/a.core").write_text("input")

    result = pt.inspect_project_trackability(root, selected)

    assert not result.errors
    assert all(g.owner == root.resolve() for g in result.ignored)
    found = {p for g in result.ignored for p in g.paths}
    assert {".booley/config/booley.toml", ".booley/config/cores/a.core"} <= found
    assert pt.fix(root).startswith("once .booley/ is no longer its own repository, edit ")


def test_custom_booley_dir_selection(project, monkeypatch):
    root, selected = project
    custom = root / "control"
    selected.rename(custom)
    monkeypatch.setenv("BOOLEY_DIR", str(custom))
    (root / ".gitignore").write_text("control/config/booley.toml\n")
    assert pt.inspect_project_trackability(root).ignored[0].paths == (
        "control/config/booley.toml",
    )


def test_symlink_leaves_are_not_followed(project):
    root, selected = project
    tree = selected / "config" / "cores"
    tree.mkdir()
    outside = root.parent / "outside"
    outside.mkdir()
    (outside / "secret.core").write_text("private")
    (tree / "alias").symlink_to(outside, target_is_directory=True)
    (tree / "leaf").symlink_to(outside / "secret.core")
    (root / ".gitignore").write_text(".booley/config/cores/*\n")
    result = pt.inspect_project_trackability(root, selected)
    assert {p for g in result.ignored for p in g.paths} == {
        ".booley/config/cores/alias",
        ".booley/config/cores/leaf",
    }


def test_simulated_windows_junction_is_not_followed(project, monkeypatch) -> None:
    from tests.reparse_point_support import mark_reparse_points

    root, selected = project
    junction_dir = selected / "config" / "cores" / "junction_dir"
    junction_dir.mkdir(parents=True)
    (junction_dir / "nested.core").write_text("private", encoding="utf-8")
    mark_reparse_points(monkeypatch, [junction_dir])
    (root / ".gitignore").write_text(".booley/config/cores/*\n", encoding="utf-8")

    result = pt.inspect_project_trackability(root, selected)

    assert not result.errors
    assert {p for g in result.ignored for p in g.paths} == {".booley/config/cores/junction_dir"}


def test_inspection_failures_are_location_specific(project, monkeypatch):
    root, selected = project
    (selected / "config" / "cores").mkdir()
    original = pt.os.scandir

    def unreadable(path):
        if Path(path).name == "cores":
            raise PermissionError("unreadable tree")
        return original(path)

    monkeypatch.setattr(pt.os, "scandir", unreadable)
    result = pt.inspect_project_trackability(root, selected)
    assert any(
        str(selected / "config" / "cores") in e and "unreadable" in e for e in result.errors
    )
    (root / ".git" / "index").write_bytes(b"corrupt")
    assert any("index file" in e for e in pt.inspect_project_trackability(root, selected).errors)


def test_denied_entry_stat_after_scandir_is_reported_as_incomplete_inspection(
    project, monkeypatch
) -> None:
    root, selected = project
    cores = selected / "config" / "cores"
    cores.mkdir()
    (cores / "a.core").write_text("input", encoding="utf-8")
    real_scandir = os.scandir

    class _DeniedEntry:
        def __init__(self, entry: os.DirEntry[str]) -> None:
            self.name = entry.name
            self.path = entry.path

        def stat(self, *, follow_symlinks: bool = True) -> os.stat_result:
            raise PermissionError("stat denied")

    class _DeniedScan:
        def __init__(self, scan) -> None:
            self._scan = scan

        def __enter__(self):
            self._scan.__enter__()
            return self

        def __exit__(self, *args):
            return self._scan.__exit__(*args)

        def __iter__(self):
            for entry in self._scan:
                yield _DeniedEntry(entry)

    def wrapped_scandir(path):
        scan = real_scandir(path)
        return _DeniedScan(scan) if Path(path) == cores else scan

    monkeypatch.setattr(os, "scandir", wrapped_scandir)
    result = pt.inspect_project_trackability(root, selected)
    assert any(str(cores) in e and "stat denied" in e for e in result.errors)


@pytest.mark.parametrize("failure", ["malformed", "returncode", "timeout", "exception"])
def test_git_failures_are_inspection_warnings(project, monkeypatch, failure):
    root, selected = project
    original = pt.platform_paths.run_captured_bounded

    def broken(args, **kwargs):
        if "check-ignore" not in args:
            return original(args, **kwargs)
        if failure == "timeout":
            raise subprocess.TimeoutExpired(args, 30)
        if failure == "exception":
            raise OSError("unavailable")
        return subprocess.CompletedProcess(
            args, 128 if failure == "returncode" else 0, b"bad", b"bad Git"
        )

    monkeypatch.setattr(pt.platform_paths, "run_captured_bounded", broken)
    assert pt.inspect_project_trackability(root, selected).errors


def test_rule_subject_survives_home_relocation_and_line_insertion(project):
    root, selected = project
    groups = []
    for name, prefix in (("old-home", "# comment\n"), ("new-home", "# shifted\n" * 8)):
        source = root.parent / name / "ignore"
        source.parent.mkdir()
        source.write_text(prefix + "*.toml\n")
        git(root, "config", "core.excludesFile", str(source))
        groups.append(pt.inspect_project_trackability(root, selected).ignored[0])
    first, second = groups
    assert first.subject == second.subject == "RTL repository:global-excludes:*.toml"
    assert first.message != second.message


def test_registered_submodule_is_inspected_in_its_own_repository(project):
    root, selected = project
    source = root.parent / "core-source"
    source.mkdir()
    git(source, "init", "-q")
    (source / "a.core").write_text("input")
    git(source, "add", "a.core")
    git(source, "commit", "-qm", "seed")
    git(
        root,
        "-c",
        "protocol.file.allow=always",
        "submodule",
        "add",
        "-q",
        str(source),
        ".booley/config/cores/ip",
    )
    nested = selected / "config" / "cores/ip"
    (nested / ".gitignore").write_text("a.core\n")
    (root / ".gitignore").write_text("booley.toml\n")
    result = pt.inspect_project_trackability(root, selected)
    assert not result.errors
    assert {(g.owner, p) for g in result.ignored for p in g.paths} == {
        (root, ".booley/config/booley.toml"),
        (nested, "a.core"),
    }


def test_root_attributes_are_not_input_candidates(project):
    root, selected = project
    (root / ".gitattributes").write_bytes(b"* text=auto eol=lf\n")
    (root / ".gitignore").write_text(".gitattributes\n")
    assert pt.inspect_project_trackability(root, selected) == pt.TrackabilityInspection((), ())


def test_unavailable_indexed_input_owner_does_not_hide_other_inputs(project):
    root, selected = project
    git(root, "commit", "--allow-empty", "-qm", "seed")
    commit = git(root, "rev-parse", "HEAD")
    git(root, "update-index", "--add", "--cacheinfo", f"160000,{commit},.booley/config/cores/ip")
    unavailable = selected / "config" / "cores/ip"
    unavailable.mkdir(parents=True)
    (root / ".gitignore").write_text("booley.toml\n")
    result = pt.inspect_project_trackability(root, selected)
    assert any(str(unavailable) in error for error in result.errors)
    assert result.ignored[0].paths == (".booley/config/booley.toml",)


def _doctor_findings(root, selected):
    """Run only Doctor's trackability check.

    A full Doctor run also needs Docker, the Sandbox and agent backends, and this
    check's mapping of inspection results to check ids is not reachable alone.
    """
    from booley.harness import doctor, doctor_shared

    reporter = doctor_shared.Reporter.create()
    doctor._check_project_trackability(root, selected, reporter.warn_)
    return reporter.findings or []


def test_doctor_trackability_fixes_name_the_main_checkout_from_a_linked_worktree(
    project, monkeypatch
):
    main, _selected = project
    place(monkeypatch, RuntimeLocation.HOST)
    git(main, "commit", "--allow-empty", "-qm", "seed")
    worktree = main.parent / "thread"
    git(main, "worktree", "add", "-q", "--detach", str(worktree))
    selected = worktree / ".booley"
    (selected / "config").mkdir(parents=True, exist_ok=True)
    (selected / "config" / "booley.toml").write_text("# init skeleton\n", encoding="utf-8")
    exclude = main / ".git/info/exclude"
    exclude.write_text("/.booley\nbooley.toml\n", encoding="utf-8")

    fixes = {f.check_id: f.fix for f in _doctor_findings(worktree, selected)}

    init = f"booley init --project {quote_arg(str(main.resolve()))}"
    assert fixes["project.inputs-ignored"].endswith(f"then rerun {init}")


@pytest.mark.parametrize("layout", ["embedded", "separate", "unversioned"])
def test_doctor_inspects_symlinked_booley_dir_in_target_owner(project, tmp_path, layout):
    """Doctor follows the linked entry and reports against the checkout owning its target."""
    root, selected = project
    if layout == "embedded":
        target = root / "control"
        (root / ".gitignore").write_text("control/config/cores/\n")
    else:
        target = tmp_path / "booley-repo"
    selected.rename(target)
    selected.symlink_to(target, target_is_directory=True)
    if layout == "separate":
        git(target, "init", "-q", "-b", "main")
        (target / ".gitignore").write_text("config/cores/\n")
    (target / "config" / "cores").mkdir(parents=True)
    (target / "config" / "cores/old.core").write_text("input")

    findings = _doctor_findings(root, selected)
    ids = [finding.check_id for finding in findings]

    if layout == "embedded":
        assert ids == ["project.inputs-ignored"]
        assert "control/config/cores/old.core" in findings[0].message
    elif layout == "separate":
        assert ids == ["project.inputs-ignored"]
        assert "Booley repository" in findings[0].message
    else:
        assert ids == ["project.trackability-inspection"]
        assert "no owning Git checkout" in findings[0].message


@pytest.mark.parametrize(
    ("broken_dir", "healthy", "pattern"),
    [
        ("config/cores/a-broken", "config/cores/z-good.core", "*.core"),
        ("config/cores", "config/hooks/check.py", "*.py"),
    ],
    ids=["nested", "input-tree"],
)
def test_broken_owner_does_not_hide_other_inputs(project, broken_dir, healthy, pattern):
    root, selected = project
    broken = selected / broken_dir
    broken.mkdir(parents=True)
    (broken / ".git").write_text("gitdir: missing-administration\n")
    (selected / healthy).parent.mkdir(parents=True, exist_ok=True)
    (selected / healthy).write_text("input")
    (root / ".gitignore").write_text(f"booley.toml\n{pattern}\n")
    result = pt.inspect_project_trackability(root, selected)
    assert any(str(broken) in error for error in result.errors)
    assert {path for group in result.ignored for path in group.paths} == {
        ".booley/config/booley.toml",
        f".booley/{healthy}",
    }


@pytest.mark.parametrize("name", ["tmp", "runtime", "worktrees"])
def test_files_named_like_transient_directories_are_inputs(project, name):
    root, selected = project
    (selected / "config" / "hooks").mkdir()
    (selected / "config" / "hooks" / name).write_text("authored input")
    (root / ".gitignore").write_text(f".booley/config/hooks/{name}\n")
    result = pt.inspect_project_trackability(root, selected)
    assert any(group.paths == (f".booley/config/hooks/{name}",) for group in result.ignored)


def test_linked_worktree_info_exclude_has_distinct_source_identity(project):
    root, _selected = project
    git(root, "add", ".booley/config/booley.toml")
    git(root, "commit", "-qm", "seed")
    checkout = root.parent / "linked"
    git(root, "worktree", "add", "-q", "--detach", str(checkout))
    (root / ".git/info/exclude").write_text("booley.toml\n")
    group = pt.inspect_project_trackability(checkout, checkout / ".booley").ignored[0]
    assert group.subject == "RTL repository:.git/info/exclude:booley.toml"


@pytest.mark.parametrize(
    ("location", "rerun"),
    [
        ("HOST", "then rerun booley init"),
        ("HAND_WRITTEN_SANDBOX", "then rerun booley doctor"),
        ("ISSUED_SANDBOX", "then rerun booley init on the host or booley doctor"),
    ],
)
def test_fix_names_where_to_rerun(
    monkeypatch: pytest.MonkeyPatch, location: str, rerun: str
) -> None:
    """Sandbox `booley init` skips this check, so only Doctor is offered there."""
    place(monkeypatch, RuntimeLocation[location])

    assert pt.fix().endswith(rerun)
