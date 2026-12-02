"""The own run directory links the Project's entries and keeps written paths private (#6423)."""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

import pytest

from booley.flows.sim.record.run_directory import claimed_run_directory, expand_run_directory
from tests.booley_checkouts_support import commit_all, init_repo, isolate_git
from tests.conftest import require_symlinks
from tests.project_runtime_git_support import git

if TYPE_CHECKING:
    from booley.flows.sim.record.own_run_directory import OwnRunDirectory

IDENTITY = {"simulation_record_id": "r1", "work_item_id": "t1", "attempt_id": "a1"}


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    require_symlinks(tmp_path)
    isolate_git(tmp_path, monkeypatch)
    root = tmp_path / "proj"
    init_repo(root)
    (root / ".booley").mkdir()
    files = {
        ".booley/booley.toml": b'[project]\nname = "unit"\n',
        ".gitignore": b"*.vcd\nbuild/\n",
        "top.sv": b"top\n",
        "boot.hex": b"boot\n",
        "data/fw.hex": b"fw\n",
        "data/keep.txt": b"keep\n",
        "data/sub/deep.txt": b"deep\n",
    }
    for name, content in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_bytes(content)
    (root / "loop").symlink_to("loop")
    commit_all(root)
    for name in ("notes.log", "dump.vcd", "scratch/s.txt", "build/b.txt"):
        (root / name).parent.mkdir(exist_ok=True)
        (root / name).write_bytes(b"x\n")
    return root


@pytest.fixture
def attempt(project: Path) -> Iterator[Path]:
    run = expand_run_directory(
        ".booley/runs/{attempt}",
        project_root=project,
        simulation_record_id="r1",
        target_key="sim",
        work_item_key="t1",
        attempt_key="a1",
    )
    with claimed_run_directory(run, identity=IDENTITY) as path:
        yield path


def _view(project: Path, attempt: Path, *written: str) -> OwnRunDirectory:
    from booley.flows.sim.record.own_run_directory import OwnRunDirectory

    return OwnRunDirectory(
        attempt, project, project / ".booley", frozenset(PurePosixPath(w) for w in written)
    )


def _target(link: Path) -> str:
    """The link's target without the Windows extended-length prefix."""
    return os.path.normcase(str(link.readlink()).removeprefix("\\\\?\\"))


def _links(directory: Path) -> set[str]:
    return {e.name for e in directory.iterdir() if e.is_symlink()}


def _snapshot(root: Path) -> dict[str, bytes | None]:
    return {
        str(p.relative_to(root)): None if p.is_dir() else p.read_bytes()
        for p in sorted(root.rglob("*"))
        if not p.is_symlink() and not {".git", ".booley"} & set(p.parts)
    }


def test_build_links_each_top_level_entry_git_tracks_or_that_is_a_directory(
    project: Path, attempt: Path
) -> None:
    _view(project, attempt).build()

    expected = {".git", ".gitignore", "boot.hex", "build", "data", "loop", "scratch", "top.sv"}
    assert _links(attempt) == expected
    assert all(_target(attempt / name) == os.path.normcase(project / name) for name in expected)


def test_link_new_entries_adds_late_entries_through_the_same_filter(
    project: Path, attempt: Path
) -> None:
    view = _view(project, attempt, "boot.hex")
    view.build()
    (project / "late.sv").write_bytes(b"late\n")
    (project / "late.log").write_bytes(b"x\n")
    git(project, "add", "late.sv")
    (project / "late").mkdir()

    view.link_new_entries()

    assert {"late.sv", "late"} <= _links(attempt)
    assert not (attempt / "late.log").is_symlink()
    assert not os.path.lexists(attempt / "late.log")
    assert not os.path.lexists(attempt / "boot.hex")


def test_written_paths_are_private_beside_links_to_their_siblings(
    project: Path, attempt: Path
) -> None:
    _view(project, attempt, "data/fw.hex", "boot.hex").build()

    assert (attempt / "data").is_dir() and not (attempt / "data").is_symlink()
    assert _links(attempt / "data") == {"keep.txt", "sub"}
    assert not os.path.lexists(attempt / "data" / "fw.hex")
    assert not os.path.lexists(attempt / "boot.hex")

    (attempt / "data" / "fw.hex").write_bytes(b"new\n")
    (attempt / "boot.hex").write_bytes(b"new\n")
    assert (project / "data" / "fw.hex").read_bytes() == b"fw\n"
    assert (project / "boot.hex").read_bytes() == b"boot\n"


def test_cleanup_removes_the_built_directory_without_following_links(project: Path) -> None:
    before = _snapshot(project)
    run = expand_run_directory(
        ".booley/runs/{attempt}",
        project_root=project,
        simulation_record_id="r1",
        target_key="sim",
        work_item_key="t1",
        attempt_key="a1",
    )
    with claimed_run_directory(run, identity=IDENTITY) as path:
        _view(project, path, "data/fw.hex").build()
        (path / "data" / "fw.hex").write_bytes(b"private\n")
        built = path
    assert not built.exists()
    assert _snapshot(project) == before


def test_build_fails_when_git_cannot_list_untracked_files(project: Path, attempt: Path) -> None:
    (project / ".git" / "index").write_bytes(b"garbage")

    from booley.flows.sim.record.own_run_directory import OwnRunDirectoryError

    with pytest.raises(OwnRunDirectoryError, match="proj"):
        _view(project, attempt).build()


def test_build_refuses_a_written_path_through_a_link(project: Path, attempt: Path) -> None:
    # On a case-insensitive filesystem a written ``DATA/new/fw.hex`` meets the linked ``data``.
    (attempt / "data").symlink_to(project / "data", target_is_directory=True)
    entries = sorted(p.name for p in (project / "data").iterdir())

    from booley.flows.sim.record.own_run_directory import OwnRunDirectoryError

    with pytest.raises(OwnRunDirectoryError, match="link"):
        _view(project, attempt, "data/new/fw.hex").build()

    assert sorted(p.name for p in (project / "data").iterdir()) == entries


def test_written_path_must_stay_inside_the_project(project: Path, attempt: Path) -> None:
    for bad in ("../x", "/abs", ".", "..\\escape/fw.hex", "C:/x"):
        with pytest.raises(ValueError, match="inside the Project Root"):
            _view(project, attempt, bad)


def test_written_path_hides_its_project_entry_whatever_the_case(
    project: Path, attempt: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("os.path.normcase", str.lower)  # a case-insensitive filesystem
    _view(project, attempt, "BOOT.hex").build()
    assert "boot.hex" not in _links(attempt)
