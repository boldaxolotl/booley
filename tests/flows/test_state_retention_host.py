"""The cleanup's Windows handles hold directories against swaps (#7254); runs on a Windows host."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from booley.flows.state_retention import _Directory  # pyright: ignore[reportPrivateUsage]

pytestmark = pytest.mark.skipif(
    sys.platform != "win32", reason="a handle pin and junctions are Windows-only"
)


def test_handle_denies_renaming_a_directory_it_holds(tmp_path: Path) -> None:
    held = tmp_path / "held"
    held.mkdir()
    with _Directory.open_root(held), pytest.raises(OSError):
        held.rename(tmp_path / "renamed")
    held.rename(tmp_path / "renamed")


def test_junction_is_not_opened_as_a_directory(tmp_path: Path) -> None:
    import _winapi  # type: ignore[import-not-found]

    target = tmp_path / "target"
    target.mkdir()
    _winapi.CreateJunction(str(target), str(tmp_path / "junction"))  # pyright: ignore[reportAttributeAccessIssue]
    with _Directory.open_root(tmp_path) as root, pytest.raises(NotADirectoryError):
        root.child("junction")
