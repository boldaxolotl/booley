"""The cleanup's Windows handles hold directories against swaps (#7254); runs on a Windows host."""

from __future__ import annotations

import errno
import os
import sys
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from booley.core import booley_dir_parts
from booley.flows.state_retention import (
    HeldRun,
    _Directory,  # pyright: ignore[reportPrivateUsage]
    clean_flow_start_state,
)
from booley.runtime.regular_file import pin_directory_windows

pytestmark = pytest.mark.skipif(
    sys.platform != "win32", reason="a handle pin and junctions are Windows-only"
)

_DAY = 86_400.0


def _junction(link: Path, target: Path) -> None:
    import _winapi  # type: ignore[import-not-found]

    _winapi.CreateJunction(str(target), str(link))  # pyright: ignore[reportAttributeAccessIssue]


def _project(root: Path) -> Path:
    root.mkdir()
    (root / ".booley" / "config").mkdir(parents=True, exist_ok=True)
    (root / ".booley" / "config" / "booley.toml").write_bytes(b"")
    return root


def _data(base: Path, now: float) -> Path:
    """A Booley Directory below *base* with an old run 1 and a new run 2 of ``lint``."""
    lint = booley_dir_parts.FLOW_REPORTS.under(base / "data") / "lint"
    for number, days in ((1, 400), (2, 0)):
        run = lint / str(number)
        run.mkdir(parents=True)
        (run / "report.json").write_bytes(b"{}\n")
        when = now - days * _DAY
        for entry in (run / "report.json", run):
            os.utime(entry, (when, when))
    return lint


def _clean(
    project: Path, booley_dir: Path, now: float, hook: Callable[[], None] = lambda: None
) -> None:
    def keeps(_run: HeldRun) -> bool:
        hook()
        return False

    clean_flow_start_state(project, booley_dir, flow="lint", keeps=keeps, now=now)


def test_handle_denies_renaming_a_directory_it_holds(tmp_path: Path) -> None:
    held = tmp_path / "held"
    held.mkdir()
    with _Directory.open_root(held), pytest.raises(OSError):
        held.rename(tmp_path / "renamed")
    held.rename(tmp_path / "renamed")


def test_handle_denies_renaming_an_ancestor_of_a_directory_it_holds(tmp_path: Path) -> None:
    (tmp_path / "above" / "held").mkdir(parents=True)
    with _Directory.open_root(tmp_path / "above" / "held"), pytest.raises(OSError):
        (tmp_path / "above").rename(tmp_path / "renamed")


def test_junction_is_not_opened_as_a_directory(tmp_path: Path) -> None:
    target = tmp_path / "target"
    target.mkdir()
    _junction(tmp_path / "junction", target)
    with _Directory.open_root(tmp_path) as root, pytest.raises(NotADirectoryError):
        root.child("junction")


def test_handle_is_closed_when_it_cannot_become_a_descriptor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import msvcrt

    held = tmp_path / "held"
    held.mkdir()

    def refuse(*_args: object) -> int:
        raise OSError(errno.EMFILE, "too many open files")

    monkeypatch.setattr(msvcrt, "open_osfhandle", refuse)
    with pytest.raises(OSError, match="too many"):
        pin_directory_windows(held, follow=False)
    monkeypatch.undo()

    held.rename(tmp_path / "renamed")


def test_cleanup_deletes_an_old_run_on_a_real_checkout(tmp_path: Path) -> None:
    now = time.time()
    project = _project(tmp_path / "project")
    lint = _data(tmp_path / "base", now)

    _clean(project, tmp_path / "base" / "data", now)

    assert not (lint / "1").exists()
    assert (lint / "2" / "report.json").is_file()


@pytest.mark.parametrize("linked", ["root", "upper"])
def test_cleanup_stays_on_the_directory_it_pinned_when_a_junction_above_it_moves(
    tmp_path: Path, linked: str
) -> None:
    now = time.time()
    project = _project(tmp_path / "project")
    lints = [_data(tmp_path / name, now) for name in ("first", "second")]
    link = tmp_path / "link"

    def point_at(name: str) -> None:
        _junction(link, tmp_path / name / "data" if linked == "root" else tmp_path / name)

    def move_the_junction() -> None:  # the run is claimed; the junction above it moves now
        link.rmdir()
        point_at("second")

    point_at("first")
    _clean(project, link if linked == "root" else link / "data", now, move_the_junction)

    assert not (lints[0] / "1").exists()
    assert (lints[1] / "1" / "report.json").is_file()


def test_cleanup_does_not_enter_a_directory_swapped_for_a_junction_during_removal(
    tmp_path: Path,
) -> None:
    now = time.time()
    project = _project(tmp_path / "project")
    lint = _data(tmp_path / "base", now)
    sub = lint / "1" / "sub"
    sub.mkdir()
    (sub / "a.log").write_bytes(b"a\n")
    for entry in (sub, lint / "1"):
        os.utime(entry, (now - 400 * _DAY, now - 400 * _DAY))
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_bytes(b"keep\n")

    def swap() -> None:  # the run is claimed; its "sub" becomes a junction now
        (sub / "a.log").unlink()
        sub.rmdir()
        _junction(sub, outside)

    _clean(project, tmp_path / "base" / "data", now, swap)

    assert (outside / "keep.txt").read_bytes() == b"keep\n"
    assert not (lint / "1").exists()
