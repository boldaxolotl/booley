"""Cases from ``test_auto_doctor.py`` that exercise real OS behavior on a Windows host."""

from __future__ import annotations

from booley.runtime import health
from tests.harness.test_auto_doctor import (
    _isolated_project_resolution,  # noqa: F401  autouse fixture
    _route_bounded_capture_through_subprocess_run,  # noqa: F401  autouse fixture
)


def test_containment_checkout_core_symlink_remains_fingerprinted(tmp_path):
    root = tmp_path / "checkout"
    root.mkdir()
    selected = tmp_path / "selected"
    selected.mkdir()
    core = selected / "generated.core"
    core.write_text("first")
    (root / "duplicate.core").symlink_to(core)
    before = health.compute_fingerprint(selected, root)
    core.write_text("second")
    assert health.compute_fingerprint(selected, root) != before
