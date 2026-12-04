"""Stealth core root helper and leftover sweep tests."""

from __future__ import annotations

import json
from importlib import import_module
from pathlib import Path

import pytest

from booley.fusesoc import stealth_cores
from booley.fusesoc.stealth_cores import (
    leftover_paths,
    native_cores_ignored,
    stealth_cores_enabled,
    sweep_leftovers,
)
from tests.conftest import symlink_or_skip

_CORE = "CAPI=2:\nname: booley::demo:0\nfilesets: {}\ntargets: {}\n"
_ISOLATED = "[stealth]\nenabled = true\nignore_native_cores = true\n"


_OWNED = (
    b"CAPI=2:\n# Booley stealth core projection: .booley/cores/demo.core\nname: booley::demo:0\n"
)


def _project(
    tmp_path: Path, *, stealth: str = "true", toml: str | None = None, core: str = _CORE
) -> tuple[Path, Path]:
    root = tmp_path / "repo"
    cores = root / ".booley" / "cores"
    cores.mkdir(parents=True)
    (root / ".booley" / "booley.toml").write_text(
        f"[stealth]\nenabled = {stealth}\n" if toml is None else toml, encoding="utf-8"
    )
    core_path = cores / "demo.core"
    core_path.write_text(core, encoding="utf-8")
    return root, core_path


@pytest.mark.parametrize(
    ("toml", "projection", "native_ignored"),
    [
        ("[stealth]\nenabled = false\n", False, False),
        ("[stealth]\n", False, False),
        ("[stealth]\nenabled = true\n", True, False),
        (_ISOLATED, True, True),
        ("[stealth]\nenabled = false\nignore_native_cores = true\n", False, False),
    ],
    ids=["disabled", "no-enabled", "enabled", "enabled-with-ignore", "disabled-with-ignore"],
)
def test_stealth_toggles_require_explicit_true(
    tmp_path: Path, toml: str, projection: bool, native_ignored: bool
) -> None:
    root, _core = _project(tmp_path, toml=toml)

    assert stealth_cores_enabled(root) is projection
    assert native_cores_ignored(root) is native_ignored


@pytest.mark.parametrize("stealth", ["true", "false"], ids=["enabled", "disabled"])
def test_sweep_deletes_only_what_older_versions_left(tmp_path: Path, stealth: str) -> None:
    root, _core_file = _project(tmp_path, stealth=stealth)
    bd = root / ".booley"
    owned = root / ".booley-projected-demo.core"
    owned.write_bytes(_OWNED)
    foreign = root / ".booley-projected-foreign.core"
    foreign.write_bytes(b"user data\n")
    gone = [
        bd / "tmp" / "fusesoc-isolated-cores",
        bd / "tmp" / "core-projection-publication",
        bd / ".runtime/edalize/lint/demo/core-mirror",
        bd / ".runtime/edalize/sim/demo/g/0a/core-mirror",
        bd / ".runtime/edalize/lint/.plan-1/demo/core-mirror",
        bd / ".runtime/mutation/campaign/builds/baseline/core-mirror",
        bd / "job_logs/s1/.runtime/mutation/campaign/builds/baseline/core-mirror",
    ]
    deeper = bd / ".runtime/edalize/lint/demo/src/x/core-mirror"
    outside = tmp_path / "outside"
    linked = bd / ".runtime/edalize/synth/linked"
    for directory in (*gone, deeper, outside / "core-mirror"):
        directory.mkdir(parents=True)
        (directory / "keep.sv").write_bytes(b"x\n")
    (gone[2] / "pending.json").write_bytes(
        b"x\n"
    )  # a mirrored user file, not a publication record
    linked.parent.mkdir(parents=True)
    symlink_or_skip(linked, outside, target_is_directory=True)

    assert set(leftover_paths(root)) == {owned, *gone}
    assert set(sweep_leftovers(root)) == {owned, *gone}

    assert sorted(path.name for path in root.iterdir()) == [".booley", foreign.name]
    assert foreign.read_bytes() == b"user data\n"
    assert deeper.is_dir()
    assert (outside / "core-mirror" / "keep.sv").is_file()
    assert leftover_paths(root) == ()


def test_launcher_names_match_the_sweep() -> None:
    launcher = import_module("booley.fusesoc.launcher")
    assert launcher._PROJECTED_CORE_PREFIX == stealth_cores.PROJECTED_CORE_PREFIX
    assert stealth_cores._MARKER_PREFIX.encode() == launcher._PROJECTION_MARKER


def test_unreadable_candidate_is_not_an_owned_copy(tmp_path: Path) -> None:
    launcher = import_module("booley.fusesoc.launcher")
    assert not launcher._is_owned_projection(tmp_path / ".booley-projected-gone.core")


_TEMPORARY = ".booley-projected-demo.core.0123456789abcdef"


def test_unrecorded_file_named_like_a_temporary_is_kept(tmp_path: Path) -> None:
    root, _core_file = _project(tmp_path)
    user = root / f".{_TEMPORARY}"
    user.write_bytes(_OWNED)

    sweep_leftovers(root)

    assert user.read_bytes() == _OWNED


def test_sweep_removes_the_temporary_of_a_killed_older_publication(tmp_path: Path) -> None:
    root, _core_file = _project(tmp_path)
    leftover = root / f".{_TEMPORARY}"
    _record_publication(root, leftover)

    sweep_leftovers(root)

    assert not leftover.exists()


def _record_publication(root: Path, leftover: Path) -> Path:
    """Leave what an older publication killed mid-write left; return its state directory."""
    leftover.write_bytes(b"partial")
    state = root / ".booley" / "tmp" / "core-projection-publication"
    state.mkdir(parents=True)
    record = {"temporary": str(leftover), "content": "partial content", "created": None}
    (state / "pending.json").write_bytes(json.dumps(record).encode())
    return state


def test_unremovable_temporary_keeps_its_claim_until_it_can_be_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, _core_file = _project(tmp_path)
    leftover = root / f".{_TEMPORARY}"
    state = _record_publication(root, leftover)
    real_unlink = Path.unlink

    def busy(self: Path, missing_ok: bool = False) -> None:
        if self == leftover:
            raise PermissionError("sharing violation")
        real_unlink(self, missing_ok=missing_ok)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", busy)
        sweep_leftovers(root)
        assert leftover.exists()
        assert (state / "pending.json").exists()

    sweep_leftovers(root)

    assert not leftover.exists()
    assert not state.exists()


def test_unreadable_record_is_dropped_without_deleting_anything(tmp_path: Path) -> None:
    root, _core_file = _project(tmp_path)
    state = root / ".booley" / "tmp" / "core-projection-publication"
    state.mkdir(parents=True)
    (state / "pending.json").write_bytes(b"not json")

    sweep_leftovers(root)

    assert not state.exists()
