"""Stealth core root helper tests."""

from __future__ import annotations

from pathlib import Path

import pytest

from booley.fusesoc.stealth_cores import native_cores_ignored, stealth_cores_enabled

_CORE = "CAPI=2:\nname: booley::demo:0\nfilesets: {}\ntargets: {}\n"
_ISOLATED = "[stealth]\nenabled = true\nignore_native_cores = true\n"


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
