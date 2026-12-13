"""Root AGENTS.md/CLAUDE.md links to the canonical guidance file.

The Booley Directory is bind-mounted at ``/work/.booley`` inside the Session
Runtime, so a link must name the repo-local path to read on the host too (F-13). Tests not marked POSIX-only run on Windows, where the links
fall back to hardlinks or copies.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from booley.core.sandbox_layout import devcontainer_path
from booley.harness import init_cmd
from booley.harness.setup.common import InitContext
from booley.harness.setup.guidance_links import (
    CANON_NAME,
    LINK_NAMES,
    ensure_guidance_links,
    guidance_entry_current,
    plan_guidance_links,
)
from booley.runtime.init_plan import Ownership
from tests.conftest import symlink_or_skip


def _make_project(tmp_path: Path) -> tuple[Path, Path, Path]:
    """Return (project_root, booley_dir, canon) with a git repo and canon file."""
    project_root = tmp_path / "repo"
    booley_dir = project_root / ".booley"
    (booley_dir / "config").mkdir(parents=True)
    (project_root / ".git" / "info").mkdir(parents=True)
    canon = booley_dir / "config" / CANON_NAME
    canon.write_text("# AGENTS\n", encoding="utf-8")
    return project_root, booley_dir, canon


def test_creates_both_links_readable_from_the_host_and_reruns_as_current(tmp_path: Path):
    project_root, booley_dir, _canon = _make_project(tmp_path)

    links = ensure_guidance_links(project_root, booley_dir)

    assert {p.name for p in links} == set(LINK_NAMES)
    for link in links:
        assert link.read_text(encoding="utf-8") == "# AGENTS\n"
        if sys.platform != "win32":
            # Relative to the repo-local canon, so it survives a relocated checkout.
            assert link.readlink() == Path(".booley") / "config" / CANON_NAME
    rerun = plan_guidance_links(project_root, booley_dir)
    # A host with neither symlinks nor hardlinks gets copies, which are stale by design.
    expected = {
        Ownership.MANAGED_CURRENT
        if link.is_symlink() or link.stat().st_nlink > 1
        else Ownership.MANAGED_STALE
        for link in links
    }
    assert {action.ownership for action in rerun.actions} == expected
    if sys.platform != "win32":
        # A stale root symlink pointing to the pre-move `.booley/AGENTS.md` is repaired.
        for name in LINK_NAMES:
            link = project_root / name
            link.unlink()
            link.symlink_to(Path(".booley") / CANON_NAME)
        legacy_plan = plan_guidance_links(project_root, booley_dir)
        assert {a.ownership for a in legacy_plan.actions} == {Ownership.MANAGED_STALE}
        ensure_guidance_links(project_root, booley_dir)
        for name in LINK_NAMES:
            assert (project_root / name).readlink() == Path(".booley") / "config" / CANON_NAME


@pytest.mark.parametrize("layout", ["repo-local", "sandbox-mount"])
def test_links_name_the_checkouts_own_booley_directory(tmp_path: Path, layout: str):
    """Name ``<own Booley Directory>/AGENTS.md``, never ``../booley/AGENTS.md`` (F-13)."""
    project_root = tmp_path / "repo"
    (project_root / ".git" / "info").mkdir(parents=True)
    own = project_root / ".booley"
    (own / "config").mkdir(parents=True)
    (own / "config" / CANON_NAME).write_text("# AGENTS\n", encoding="utf-8")
    selected = own
    if layout == "sandbox-mount":
        selected = tmp_path / "booley"  # the directory as the Sandbox mounts it
        (selected / "config").mkdir(parents=True)
        (selected / "config" / CANON_NAME).write_text("# AGENTS\n", encoding="utf-8")

    plan = plan_guidance_links(project_root, selected)

    assert {target.link_target for target in plan.request.targets} == {own / "config" / CANON_NAME}


def test_plan_guidance_links_skips_cross_drive_legacy_booley_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Cross-drive ``BOOLEY_DIR`` on Windows skips legacy relpath instead of raising ValueError."""
    project_root, _booley_dir, _canon = _make_project(tmp_path)
    external = tmp_path / "external_state"
    (external / "config").mkdir(parents=True)
    (external / "config" / CANON_NAME).write_text("# AGENTS\n", encoding="utf-8")
    real_relpath = os.path.relpath

    def fake_relpath(
        path: os.PathLike[str] | str, start: os.PathLike[str] | str = os.curdir
    ) -> str:
        if Path(path).is_relative_to(external):
            raise ValueError("path is on mount 'D:', start on mount 'C:'")
        return real_relpath(path, start)

    monkeypatch.setattr(os.path, "relpath", fake_relpath)
    plan = plan_guidance_links(project_root, external)

    assert len(plan.request.targets) == len(LINK_NAMES)


@pytest.mark.parametrize("entry", ["hardlink", "copy", "absent"])
def test_only_a_link_to_the_canon_is_current(tmp_path: Path, entry: str):
    """A hardlink resolves to itself, so it is recognized by identity; a copy goes stale."""
    canon = tmp_path / CANON_NAME
    canon.write_text("x\n", encoding="utf-8")
    link = tmp_path / "CLAUDE.md"
    if entry == "hardlink":
        try:
            os.link(canon, link)
        except OSError:
            pytest.skip("hardlinks not supported here")
    elif entry == "copy":
        link.write_text("x\n", encoding="utf-8")

    assert guidance_entry_current(tmp_path, link, canon.resolve()) is (entry == "hardlink")


def test_refuses_foreign_untracked_root_file(tmp_path: Path):
    project_root, booley_dir, canon = _make_project(tmp_path)
    foreign = project_root / "AGENTS.md"
    foreign.write_text("project-specific instructions\n", encoding="utf-8")

    with pytest.raises(OSError, match="foreign untracked guidance entry"):
        ensure_guidance_links(project_root, booley_dir)

    assert foreign.read_text(encoding="utf-8") == "project-specific instructions\n"
    assert not foreign.is_symlink()
    assert canon.read_text(encoding="utf-8") == "# AGENTS\n"


def test_blocker_prevents_partial_guidance_link_creation(tmp_path: Path):
    project_root, booley_dir, _canon = _make_project(tmp_path)
    claude = project_root / "CLAUDE.md"
    claude.write_text("mine\n", encoding="utf-8")

    plan = plan_guidance_links(project_root, booley_dir)

    assert [action.path.name for action in plan.blockers] == ["CLAUDE.md"]
    with pytest.raises(OSError, match="foreign untracked guidance entry"):
        ensure_guidance_links(project_root, booley_dir, plan=plan)
    assert not (project_root / "AGENTS.md").exists()
    assert claude.read_text(encoding="utf-8") == "mine\n"


def test_init_records_guidance_precondition_change_as_error(tmp_path: Path):
    project_root, booley_dir, _canon = _make_project(tmp_path)
    plan = plan_guidance_links(project_root, booley_dir)
    foreign = project_root / "AGENTS.md"
    foreign.write_text("changed after planning\n", encoding="utf-8")
    ctx = InitContext(project_root=project_root)

    # private: `booley init` plans and applies in one call, so only the step itself
    # can be handed a plan the filesystem changed under.
    init_cmd._step_guidance_links(ctx, plan)

    assert [(result.name, result.status, result.detail) for result in ctx.results] == [
        ("guidance_links", "err", "filesystem precondition changed")
    ]
    assert foreign.read_text(encoding="utf-8") == "changed after planning\n"
    assert not (project_root / "CLAUDE.md").exists()


def test_preserves_matching_tracked_root_file(tmp_path: Path):
    project_root, booley_dir, canon = _make_project(tmp_path)
    subprocess.run(["git", "init", "-q"], cwd=project_root, check=True)
    root_agents = project_root / "AGENTS.md"
    root_agents.write_bytes(canon.read_bytes())
    subprocess.run(["git", "add", "AGENTS.md"], cwd=project_root, check=True)

    ensure_guidance_links(project_root, booley_dir)

    assert root_agents.is_file()
    assert not root_agents.is_symlink()
    assert root_agents.read_bytes() == canon.read_bytes()
    assert (project_root / "CLAUDE.md").read_bytes() == canon.read_bytes()


def test_refuses_to_overwrite_stale_tracked_root_file(tmp_path: Path):
    project_root, booley_dir, _canon = _make_project(tmp_path)
    subprocess.run(["git", "init", "-q"], cwd=project_root, check=True)
    root_agents = project_root / "AGENTS.md"
    root_agents.write_text("# TRACKED PROJECT GUIDANCE\n", encoding="utf-8")
    subprocess.run(["git", "add", "AGENTS.md"], cwd=project_root, check=True)

    with pytest.raises(OSError, match="tracked root guidance file differs"):
        ensure_guidance_links(project_root, booley_dir)

    assert root_agents.read_text(encoding="utf-8") == "# TRACKED PROJECT GUIDANCE\n"
    assert not root_agents.is_symlink()


def test_git_info_exclude_gains_each_link_once(tmp_path: Path):
    project_root, booley_dir, _ = _make_project(tmp_path)
    exclude_path = project_root / ".git" / "info" / "exclude"
    exclude_path.write_text("# pre-existing\n/build\n", encoding="utf-8")

    ensure_guidance_links(project_root, booley_dir)
    ensure_guidance_links(project_root, booley_dir)

    lines = exclude_path.read_text(encoding="utf-8").splitlines()
    assert "/build" in lines
    assert lines.count("/AGENTS.md") == lines.count("/CLAUDE.md") == 1


@pytest.mark.parametrize(
    ("target_name", "write_spec"),
    [
        pytest.param("temporarily-unmounted", False, id="unrelated"),
        pytest.param("former-mount", True, id="previous-spec"),
    ],
)
def test_preserves_an_unrelated_dangling_link(tmp_path: Path, target_name: str, write_spec: bool):
    project_root, booley_dir, _canon = _make_project(tmp_path)
    if write_spec:
        spec = devcontainer_path(project_root)
        spec.parent.mkdir(parents=True)
        spec.write_text(
            json.dumps({"remoteEnv": {"BOOLEY_DIR": f"/{target_name}"}}), encoding="utf-8"
        )
    link = project_root / "AGENTS.md"
    symlink_or_skip(link, Path("..") / target_name / CANON_NAME)
    original = link.readlink()

    with pytest.raises(OSError, match="foreign untracked guidance entry"):
        ensure_guidance_links(project_root, booley_dir)

    assert link.is_symlink()
    assert link.readlink() == original
    assert not (project_root / "CLAUDE.md").exists()


def test_refuses_a_foreign_stale_copy(tmp_path: Path):
    """An untracked regular file is user-owned unless positively recognized."""
    project_root, booley_dir, _canon = _make_project(tmp_path)
    link = project_root / "AGENTS.md"
    link.write_text("# STALE\n", encoding="utf-8")

    with pytest.raises(OSError, match="foreign untracked guidance entry"):
        ensure_guidance_links(project_root, booley_dir)
    assert link.read_text(encoding="utf-8") == "# STALE\n"


def test_missing_canon_raises(tmp_path: Path):
    project_root = tmp_path / "repo"
    booley_dir = project_root / ".booley"
    booley_dir.mkdir(parents=True)
    with pytest.raises(FileNotFoundError):
        ensure_guidance_links(project_root, booley_dir)
