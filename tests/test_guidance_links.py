"""Root AGENTS.md/CLAUDE.md links to the canonical guidance file.

The Booley Directory is bind-mounted at ``/work/.booley`` inside the Session
Runtime, so a link must name the repo-local path to read on the host too (F-13). Tests not marked POSIX-only run on Windows, where the links
fall back to copies.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from booley.harness.setup import guidance_links
from booley.harness.setup.guidance_links import CANON_NAME, LINK_NAMES, ensure_guidance_links
from tests.conftest import symlink_or_skip


def _make_project(tmp_path: Path) -> tuple[Path, Path, Path]:
    """Return (project_root, booley_dir, canon) with a git repo and canon file."""
    project_root = tmp_path / "repo"
    booley_dir = project_root / ".booley"
    (booley_dir / "config").mkdir(parents=True)
    (project_root / ".git" / "info").mkdir(parents=True)
    canon = booley_dir / "config" / CANON_NAME
    canon.write_text("# AGENTS\n", encoding="utf-8", newline="\n")
    return project_root, booley_dir, canon


def _git(project_root: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=project_root, check=True)


def _states(entries) -> dict[str, str]:
    return {entry.path.name: entry.state for entry in entries}


def test_creates_both_links_readable_from_the_host_and_reruns_as_current(tmp_path: Path):
    project_root, booley_dir, _canon = _make_project(tmp_path)

    entries = ensure_guidance_links(project_root, booley_dir)

    assert _states(entries) == dict.fromkeys(LINK_NAMES, "current")
    for name in LINK_NAMES:
        link = project_root / name
        assert link.read_text(encoding="utf-8") == "# AGENTS\n"
        if sys.platform != "win32":
            # Relative to the repo-local canon, so it survives a relocated checkout.
            assert link.readlink() == Path(".booley") / "config" / CANON_NAME
    rerun = guidance_links.inspect_guidance_links(project_root, booley_dir)
    assert _states(rerun) == dict.fromkeys(LINK_NAMES, "current")
    if sys.platform != "win32":
        # A stale root symlink pointing to the pre-move `.booley/AGENTS.md` is repaired.
        for name in LINK_NAMES:
            link = project_root / name
            link.unlink()
            link.symlink_to(Path(".booley") / CANON_NAME)
        ensure_guidance_links(project_root, booley_dir)
        for name in LINK_NAMES:
            assert (project_root / name).readlink() == Path(".booley") / "config" / CANON_NAME


@pytest.mark.parametrize("layout", ["repo-local", "sandbox-mount"])
def test_links_name_the_checkouts_own_booley_directory(tmp_path: Path, layout: str):
    """Name ``<own Booley Directory>/AGENTS.md``, never ``../booley/AGENTS.md`` (F-13)."""
    project_root, own, _canon = _make_project(tmp_path)
    selected = own
    if layout == "sandbox-mount":
        selected = tmp_path / "booley"  # the directory as the Sandbox mounts it
        (selected / "config").mkdir(parents=True)
        (selected / "config" / CANON_NAME).write_text("# AGENTS\n", encoding="utf-8")
    symlink_or_skip(tmp_path / "probe", Path("repo"))

    ensure_guidance_links(project_root, selected)

    for name in LINK_NAMES:
        assert (project_root / name).readlink() == Path(".booley") / "config" / CANON_NAME


@pytest.mark.parametrize("entry", ["link", "copy", "stale-copy", "absent", "no-canon"])
def test_doctor_treats_links_and_copies_of_the_canon_as_current(tmp_path: Path, entry: str):
    project_root, booley_dir, canon = _make_project(tmp_path)
    for name in LINK_NAMES:
        link = project_root / name
        if entry in ("link", "no-canon"):
            symlink_or_skip(link, Path(".booley") / "config" / CANON_NAME)
        elif entry == "copy":
            link.write_bytes(canon.read_bytes())
        elif entry == "stale-copy":
            link.write_bytes(b"# STALE\n")
    if entry == "no-canon":
        canon.unlink()

    current = guidance_links.guidance_links_current(project_root, booley_dir)

    assert current is (entry in ("link", "copy")), f"{entry} reported {current}"


@pytest.mark.parametrize("entry", ["file", "dangling-link", "file-outside-git", "directory"])
def test_untracked_root_entries(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entry: str):
    """Git says an untracked entry is Booley's to replace; without Git a file is kept."""
    project_root, booley_dir, _canon = _make_project(tmp_path)
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    if entry != "file-outside-git":
        _git(project_root, "init", "-q")
    agents = project_root / "AGENTS.md"
    if entry == "dangling-link":
        symlink_or_skip(agents, Path("..") / "gone" / CANON_NAME)
    elif entry == "directory":
        agents.mkdir()
    else:
        agents.write_bytes(b"# MINE\n")

    entries = ensure_guidance_links(project_root, booley_dir)

    kept = entry in ("file-outside-git", "directory")
    assert _states(entries) == {
        "AGENTS.md": "conflict" if kept else "current",
        "CLAUDE.md": "current",
    }
    assert (project_root / "CLAUDE.md").read_bytes() == b"# AGENTS\n"
    if entry == "directory":
        assert agents.is_dir()
    else:
        assert agents.read_bytes() == (b"# MINE\n" if kept else b"# AGENTS\n")


def test_skips_a_differing_tracked_root_file(tmp_path: Path):
    project_root, booley_dir, _canon = _make_project(tmp_path)
    _git(project_root, "init", "-q")
    root_agents = project_root / "AGENTS.md"
    root_agents.write_bytes(b"# TRACKED PROJECT GUIDANCE\n")
    _git(project_root, "add", "AGENTS.md")

    entries = ensure_guidance_links(project_root, booley_dir)

    assert _states(entries) == {"AGENTS.md": "conflict", "CLAUDE.md": "current"}
    assert root_agents.read_bytes() == b"# TRACKED PROJECT GUIDANCE\n"
    assert not root_agents.is_symlink()
    exclude = (project_root / ".git" / "info" / "exclude").read_text(encoding="utf-8")
    assert "/CLAUDE.md" in exclude.splitlines()
    assert "/AGENTS.md" not in exclude.splitlines()


@pytest.mark.parametrize("failure", ["symlink-refused", "cross-drive"])
def test_falls_back_to_a_copy_when_a_link_cannot_be_made(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
):
    project_root, booley_dir, _canon = _make_project(tmp_path)
    if failure == "symlink-refused":

        def refuse(*_args: object, **_kwargs: object) -> None:
            raise OSError(1314, "A required privilege is not held by the client")

        # boundary: host symlink privilege
        monkeypatch.setattr(Path, "symlink_to", refuse)
    else:
        booley_dir = tmp_path / "external_state"
        (booley_dir / "config").mkdir(parents=True)
        (booley_dir / "config" / CANON_NAME).write_bytes(b"# AGENTS\n")
        (project_root / ".booley" / "config" / CANON_NAME).unlink()
        real_relpath = os.path.relpath

        def other_drive(
            path: os.PathLike[str] | str, start: os.PathLike[str] | str = os.curdir
        ) -> str:
            if Path(path).is_relative_to(booley_dir.resolve()):
                raise ValueError("path is on mount 'D:', start on mount 'C:'")
            return real_relpath(path, start)

        monkeypatch.setattr(os.path, "relpath", other_drive)

    ensure_guidance_links(project_root, booley_dir)

    for name in LINK_NAMES:
        assert (project_root / name).read_bytes() == b"# AGENTS\n"
        assert not (project_root / name).is_symlink()
    states = _states(guidance_links.inspect_guidance_links(project_root, booley_dir))
    assert states == dict.fromkeys(LINK_NAMES, "current")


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


def test_git_info_exclude_gains_each_link_once(tmp_path: Path):
    project_root, booley_dir, _ = _make_project(tmp_path)
    exclude_path = project_root / ".git" / "info" / "exclude"
    exclude_path.write_text("# pre-existing\n/build\n", encoding="utf-8")

    ensure_guidance_links(project_root, booley_dir)
    ensure_guidance_links(project_root, booley_dir)

    lines = exclude_path.read_text(encoding="utf-8").splitlines()
    assert "/build" in lines
    assert lines.count("/AGENTS.md") == lines.count("/CLAUDE.md") == 1


def test_missing_canon_raises(tmp_path: Path):
    project_root = tmp_path / "repo"
    booley_dir = project_root / ".booley"
    booley_dir.mkdir(parents=True)
    with pytest.raises(FileNotFoundError):
        ensure_guidance_links(project_root, booley_dir)


def test_an_inherited_git_index_cannot_hide_a_tracked_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    project_root, booley_dir, _canon = _make_project(tmp_path)
    _git(project_root, "init", "-q")
    root_agents = project_root / "AGENTS.md"
    root_agents.write_bytes(b"# TRACKED PROJECT GUIDANCE\n")
    _git(project_root, "add", "AGENTS.md")
    monkeypatch.setenv("GIT_INDEX_FILE", str(tmp_path / "other-index"))

    entries = ensure_guidance_links(project_root, booley_dir)

    assert _states(entries)["AGENTS.md"] == "conflict"
    assert root_agents.read_bytes() == b"# TRACKED PROJECT GUIDANCE\n"


def test_keeps_a_file_tracked_under_another_spelling(tmp_path: Path):
    project_root, booley_dir, _canon = _make_project(tmp_path)
    _git(project_root, "init", "-q")
    tracked = project_root / "Agents.md"
    tracked.write_bytes(b"# TRACKED PROJECT GUIDANCE\n")
    _git(project_root, "add", "Agents.md")
    root_agents = project_root / "AGENTS.md"
    if not root_agents.exists():  # case-sensitive host: one file under both names
        os.link(tracked, root_agents)

    entries = ensure_guidance_links(project_root, booley_dir)

    assert _states(entries)["AGENTS.md"] == "conflict"
    assert root_agents.read_bytes() == b"# TRACKED PROJECT GUIDANCE\n"
