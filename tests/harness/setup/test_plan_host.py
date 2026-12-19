"""Cases from ``test_plan.py`` that exercise real OS behavior on a Windows host."""

from __future__ import annotations

from pathlib import Path

import pytest

from booley.runtime.init_plan import InitFilesystemRequest, plan_init_filesystem
from tests.harness.setup.test_plan import _Probe, _write_target


def test_target_cannot_escape_through_symlinked_parent(tmp_path: Path) -> None:
    outside = tmp_path.parent / f"{tmp_path.name}-outside"
    outside.mkdir()
    linked_parent = tmp_path / "managed"
    try:
        linked_parent.symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("symlink creation not permitted on this host")

    with pytest.raises(ValueError, match="outside Project Root"):
        plan_init_filesystem(
            InitFilesystemRequest(
                root=tmp_path, targets=(_write_target(linked_parent / "config.txt"),)
            ),
            _Probe(),
        )

    assert list(outside.iterdir()) == []
