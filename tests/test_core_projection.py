"""Stealth core projection lifecycle tests."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from booley.fusesoc import core_projection
from booley.fusesoc.core_projection import (
    native_cores_ignored,
    projected_core_path,
    projection_enabled,
    projection_issues,
    reconcile_projected_cores,
)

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

    assert projection_enabled(root) is projection
    assert native_cores_ignored(root) is native_ignored


@pytest.mark.parametrize("stealth", ["true", "false"], ids=["enabled", "disabled"])
def test_reconcile_removes_only_owned_root_copies(tmp_path: Path, stealth: str) -> None:
    root, core = _project(tmp_path, stealth=stealth)
    owned = projected_core_path(root, core)
    owned.write_bytes(_OWNED)
    foreign = root / ".booley-projected-foreign.core"
    foreign.write_bytes(b"user data\n")
    assert [str(issue) for issue in projection_issues(root)] == [f"orphaned {owned.name}"]

    result = reconcile_projected_cores(root)

    assert (result.written, result.removed) == ((), (owned,))
    assert sorted(path.name for path in root.iterdir()) == [".booley", foreign.name]
    assert projection_issues(root) == ()


def test_unrecorded_file_named_like_a_temporary_is_kept(tmp_path: Path) -> None:
    root, core = _project(tmp_path)
    destination = projected_core_path(root, core)
    user = root / f".{destination.name}.0123456789abcdef"
    user.write_bytes(_OWNED)

    core_projection.sweep_cancelled_publication(root / ".booley")

    assert user.read_bytes() == _OWNED


def test_unremovable_temporary_keeps_its_claim_until_it_can_be_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, _core = _project(tmp_path)
    leftover = root / f".{projected_core_path(root, _core).name}.0123456789abcdef"
    leftover.write_text("partial", encoding="utf-8")
    state = root / ".booley" / "tmp" / "core-projection-publication"
    state.mkdir(parents=True)
    (state / "pending.json").write_text(
        json.dumps({"temporary": str(leftover), "content": "partial content", "created": None}),
        encoding="utf-8",
    )
    real_unlink = Path.unlink

    def busy(self: Path, missing_ok: bool = False) -> None:
        if self == leftover:
            raise PermissionError("sharing violation")
        real_unlink(self, missing_ok=missing_ok)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", busy)
        core_projection.sweep_cancelled_publication(root / ".booley")
        assert leftover.exists()
        assert (state / "pending.json").exists()

    core_projection.sweep_cancelled_publication(root / ".booley")

    assert not leftover.exists()
    assert not (state / "pending.json").exists()


def test_unreadable_record_is_dropped_without_deleting_anything(tmp_path: Path) -> None:
    root, _core = _project(tmp_path)
    state = root / ".booley" / "tmp" / "core-projection-publication"
    state.mkdir(parents=True)
    (state / "pending.json").write_text("not json", encoding="utf-8")

    core_projection.sweep_cancelled_publication(root / ".booley")

    assert not (state / "pending.json").exists()
