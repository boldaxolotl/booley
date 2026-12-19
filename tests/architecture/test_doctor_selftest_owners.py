"""Pin the owners of the Doctor fail-path self-test code (issue 6980)."""

from __future__ import annotations

import importlib.util
from pathlib import Path

from tests.architecture.import_graph import analyze_imports

_SOURCE_ROOT = Path(__file__).resolve().parents[2] / "src" / "booley"
_REQUEST_READERS = {
    "booley.targets.catalog",
    "booley.harness.doctor",
    "booley.flows.sim.build",
    "booley.flows.sim.build_session",
    "booley.flows.sim.execution.engine",
}


def test_selftest_overlay_moved_from_fusesoc_into_simulation() -> None:
    assert importlib.util.find_spec("booley.fusesoc.selftest_overlay") is None
    assert importlib.util.find_spec("booley.flows.sim.selftest_overlay") is not None


def test_catalog_doctor_and_simulation_read_the_request_from_core() -> None:
    readers = {
        dependency.source
        for dependency in analyze_imports(_SOURCE_ROOT)
        if dependency.target == "booley.core.doctor_selftest"
    }

    assert readers >= _REQUEST_READERS
