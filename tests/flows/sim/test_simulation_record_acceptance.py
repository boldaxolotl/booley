"""Criteria publication after Simulation Record terminal results."""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import replace
from pathlib import Path

import pytest

from booley.flows.sim.acceptance import publish_simulation_record_projections
from booley.flows.sim.record.codec import SimulationRecordIntegrityError
from booley.flows.sim.record.coordinator import (
    NewSimulationRecordRunRequest,
    SimulationRecord,
    SimulationRecordPolicy,
)
from booley.flows.sim.record.model import create_simulation_record_plan
from tests.flows.sim.simulation_record_test_support import (
    _admission,
    _manifest_for,
    _NoEdaExecutor,
)


def _one_item_outcome(tmp_path: Path):
    project = tmp_path / "project"
    project.mkdir()
    (project / ".booley").mkdir()
    invocation = tmp_path / "reports" / "sim" / "1"
    request = NewSimulationRecordRunRequest(
        plan=create_simulation_record_plan(_manifest_for(("smoke",))),
        project_root=project,
        report_root=None,
        policy=SimulationRecordPolicy(),
        invocation_directory=invocation,
        admission=_admission(),
    )
    return SimulationRecord(_NoEdaExecutor()).run(request), invocation


def test_acceptance_result_reference_hashes_exact_stored_bytes(tmp_path: Path) -> None:
    from booley.flows.sim.record.checkpoint import recover_simulation_checkpoint
    from booley.flows.sim.record.codec import canonical_json_bytes

    outcome, invocation = _one_item_outcome(tmp_path)
    entry = outcome.consumed_results[0]
    reference = entry["result"]  # type: ignore[index]
    assert reference["path"] == "targets/sim/simulation.json"  # type: ignore[index]
    checkpoint = recover_simulation_checkpoint(invocation / "targets/sim/simulation.json")
    checkpoint_result = checkpoint.items[0].result
    assert checkpoint_result is not None
    raw = canonical_json_bytes(checkpoint_result)
    assert raw.endswith(b"\n")
    assert reference["bytes"] == len(raw)  # type: ignore[index]
    assert reference["sha256"] == "sha256:" + hashlib.sha256(raw).hexdigest()  # type: ignore[index]
    assert entry["attempt_ordinal"] == checkpoint_result["attempt_ordinal"]  # type: ignore[index]
    assert json.loads(canonical_json_bytes(entry["evidence"])) == checkpoint_result["evidence"]  # type: ignore[index]
    assert (
        json.loads(canonical_json_bytes(entry["diagnostics"])) == checkpoint_result["diagnostics"]
    )  # type: ignore[index]


def test_public_simulation_record_outcome_replays_exact_projection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(os, "fsync", lambda _descriptor: None)
    outcome, _invocation = _one_item_outcome(tmp_path)

    publish_simulation_record_projections((outcome,))
    projection = outcome.target_root / "simulation.json"
    projection_document = json.loads(projection.read_bytes())
    assert projection_document["tests"][0]["error_tail"] == "synthetic no-EDA build failure"
    first_projection = projection.read_bytes()

    publish_simulation_record_projections((outcome,))
    assert projection.read_bytes() == first_projection
    # Publishing a projection records no state and no acceptance ledger.
    assert not (tmp_path / "state.json").exists()
    assert not (tmp_path / "logs").exists()


@pytest.mark.parametrize(
    ("change", "message"),
    [
        pytest.param({"detail": []}, "detail", id="detail"),
        pytest.param({"assertion_count": True}, "assertion_count", id="assertion_count"),
    ],
)
def test_simulation_record_projection_rejects_a_malformed_observation(
    tmp_path: Path, change: dict[str, object], message: str
) -> None:
    from booley.flows.sim.record.observation import SimulationRecordObservation

    outcome, _invocation = _one_item_outcome(tmp_path)
    malformed_observation = SimulationRecordObservation.from_fact(
        dict(outcome.observations[0].document, **change)
    )
    malformed = replace(outcome, observations=(malformed_observation,))

    with pytest.raises(SimulationRecordIntegrityError, match=message):
        publish_simulation_record_projections((malformed,))
