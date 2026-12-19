"""Unknown and retired Simulation/Coverage record schemas fail with unsupported-schema errors.

``tests/flows/fixtures/booley_0_3_0`` holds three invocation directories (``complete``,
``interrupted`` and ``coverage``) that Booley 0.3.0's own ``SimulateFlow`` wrote, with only
the simulator replaced.
"""

from __future__ import annotations

import shutil
from collections.abc import Callable
from pathlib import Path

import pytest

from booley.flows.sim import coverage_sqlite, record_layout
from booley.flows.sim.coverage_reference import (
    CoverageRecordReferenceError,
    decode_coverage_record_reference,
)
from booley.flows.sim.record import codec, projection
from booley.flows.sim.record.checkpoint import decode_simulation_checkpoint
from booley.flows.sim.record.codec import (
    OlderBooleyRecordError,
    SimulationRecordIntegrityError,
    canonical_json_bytes,
    decode_bundle_build_attempt,
    decode_bundle_build_result,
    decode_simulator_bundle,
)
from booley.flows.sim.record.projection import ProjectionTrust, decode_simulation_projection

_FIXTURES = Path(__file__).parents[1] / "fixtures"
_RECORD_ID = "12345678-1234-4234-9234-123456789abc"


@pytest.fixture
def reports(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The report root of a Project whose Booley Directory is empty, inside the Sandbox."""
    monkeypatch.setenv("BOOLEY_CONTAINER", "1")
    root = tmp_path / ".booley" / "build" / "flow-reports"
    root.mkdir(parents=True)
    return root


def copy_older_invocation(version: str, kind: str, reports: Path) -> Path:
    """Put a captured ``complete``, ``interrupted`` or ``coverage`` run of *version* at ``sim/1``."""
    source = _FIXTURES / f"booley_{version.replace('.', '_')}" / kind / "sim" / "1"
    return Path(shutil.copytree(source, reports / "sim" / "1"))


def _projection_payload(schema: str | None) -> dict[str, object]:
    payload: dict[str, object] = {
        "flow": "sim",
        "mode": "simulate",
        "target": "sim",
        "target_identity": "::t:0#sim",
        "passed": True,
        "inconclusive": False,
        "tests": [],
        "simulation_record_id": _RECORD_ID,
        "complete": True,
        "test_runs": [],
    }
    if schema is not None:
        payload["$schema"] = schema
    if schema == "booley.simulation-projection/v4":
        payload["simulation_record_manifest"] = {"kind": "simulation_record_manifest"}
    return payload


@pytest.mark.parametrize("coverage_expected", [False, True])
@pytest.mark.parametrize(
    "schema",
    [
        pytest.param(None, id="schema_less"),
        pytest.param("booley.simulation-projection/v3", id="v3"),
        pytest.param("booley.simulation-projection/v4", id="v4"),
        pytest.param("booley.simulation-projection/v99", id="unknown"),
    ],
)
def test_a_schema_less_projection_cannot_authenticate_a_coverage_record(
    schema: str | None, coverage_expected: bool
) -> None:
    payload = _projection_payload(schema)

    with pytest.raises(ValueError, match=r"unsupported Simulation projection \$schema") as excinfo:
        decode_simulation_projection(payload, coverage_expected=coverage_expected)

    assert not isinstance(excinfo.value, OlderBooleyRecordError)
    for module, name in (
        (codec, "_RETIRED_SCHEMAS"),
        (codec, "UnsupportedSimulationRecordFormatError"),
        (codec, "raise_if_retired"),
        (codec, "raise_if_retired_schema"),
        (codec, "refuse_retired_document"),
        (record_layout, "refuse_older_manifest_path"),
        (record_layout, "refuse_older_target_directory"),
        (record_layout, "refuse_older_nested_path"),
        (record_layout, "_OLDER_RECORD_DIRECTORY"),
        (projection, "_V4_PROJECTION_SCHEMA"),
        (projection, "READABLE_PROJECTION_SCHEMAS"),
        (projection, "_validate_legacy"),
        (coverage_sqlite, "_check_retired_schema"),
        (ProjectionTrust, "TARGET_CONSISTENT_LEGACY"),
    ):
        assert not hasattr(module, name)


@pytest.mark.parametrize(
    ("decode", "expected_type", "pattern"),
    [
        pytest.param(
            lambda: decode_simulator_bundle(
                canonical_json_bytes({"$schema": "booley.simulator-bundle/v2"})
            ),
            SimulationRecordIntegrityError,
            r"unsupported \$schema 'booley\.simulator-bundle/v2'",
            id="bundle-v2",
        ),
        pytest.param(
            lambda: decode_simulator_bundle(
                canonical_json_bytes({"$schema": "booley.simulator-bundle/v99"})
            ),
            SimulationRecordIntegrityError,
            r"unsupported \$schema 'booley\.simulator-bundle/v99'",
            id="bundle-unknown",
        ),
        pytest.param(
            lambda: decode_bundle_build_attempt(
                canonical_json_bytes({"$schema": "booley.bundle-build-attempt/v1"})
            ),
            SimulationRecordIntegrityError,
            r"unsupported \$schema 'booley\.bundle-build-attempt/v1'",
            id="build-attempt-v1",
        ),
        pytest.param(
            lambda: decode_bundle_build_result(
                canonical_json_bytes({"$schema": "booley.bundle-build-result/v1"})
            ),
            SimulationRecordIntegrityError,
            r"unsupported \$schema 'booley\.bundle-build-result/v1'",
            id="build-result-v1",
        ),
        pytest.param(
            lambda: decode_simulation_checkpoint({"$schema": "booley.simulation-projection/v99"}),
            SimulationRecordIntegrityError,
            r"unsupported simulation\.json \$schema 'booley\.simulation-projection/v99'",
            id="checkpoint-unknown",
        ),
        pytest.param(
            lambda: decode_simulation_checkpoint(
                {
                    "$schema": "booley.simulation-projection/v5",
                    "checkpoint": {"$schema": "booley.simulation-checkpoint/v99"},
                }
            ),
            SimulationRecordIntegrityError,
            r"unsupported simulation checkpoint \$schema 'booley\.simulation-checkpoint/v99'",
            id="checkpoint-inner-unknown",
        ),
        pytest.param(
            lambda: decode_simulation_projection(
                {
                    **_projection_payload("booley.simulation-projection/v5"),
                    "checkpoint": {"$schema": "booley.simulation-checkpoint/v99"},
                },
                coverage_expected=False,
            ),
            ValueError,
            r"unsupported Simulation projection checkpoint \$schema "
            r"'booley\.simulation-checkpoint/v99'",
            id="projection-checkpoint-unknown",
        ),
        pytest.param(
            lambda: decode_coverage_record_reference(
                canonical_json_bytes({"$schema": "booley.coverage-record-reference/v99"})
            ),
            CoverageRecordReferenceError,
            r"unsupported Coverage Record reference \$schema "
            r"'booley\.coverage-record-reference/v99'",
            id="coverage-ref-unknown",
        ),
    ],
)
def test_previous_version_documents_are_refused(
    decode: Callable[[], object], expected_type: type[Exception], pattern: str
) -> None:
    with pytest.raises(expected_type, match=pattern) as excinfo:
        decode()

    assert not isinstance(excinfo.value, OlderBooleyRecordError)
