"""The Simulation Record outcome: typed members decoded once."""

from __future__ import annotations

from pathlib import Path

import pytest

from booley.flows.sim.record import model as record_model
from tests.flows.sim.test_sim_flow_metrics import _coverage_outcome, _MixedCoverageExecution


def test_outcome_types_a_coverage_record_and_leaves_its_documents_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from booley.flows.sim.acceptance import publish_simulation_record_projections
    from booley.flows.sim.metrics import simulation_flow_metrics
    from booley.flows.sim.record.test_run_report import observation_grade

    outcome, _ = _coverage_outcome(tmp_path, monkeypatch, _MixedCoverageExecution(cycles=40))
    target_root = tmp_path / "reports" / "sim" / "1" / "targets" / "sim_0"
    stored = {path: path.read_bytes() for path in target_root.rglob("*.json")}

    assert outcome.target == record_model.SimulationRecordTarget(
        "sim_0", "acme:demo:counter:1", "sim_0", "candidate", "unversioned"
    )
    assert [
        (o.test_run, o.test, o.execution.value, observation_grade(o), o.cycle_count)
        for o in outcome.observations
    ] == [
        ("reset@1", "reset", "completed", "pass", 40),
        ("wrap@1", "wrap", "completed", "pass", 40),
    ]
    assert outcome.origin_invocation_id == 1
    assert outcome.simulation_status == "pass"
    assert outcome.coverage_reference is not None
    assert (
        outcome.coverage_reference.document["simulation_record_id"] == outcome.simulation_record_id
    )
    assert outcome.manifest_sha256 == outcome.recovery.manifest_sha256
    assert outcome.target_root.resolve() == target_root.resolve()
    assert outcome.simulation_report_path == outcome.target_root / "simulation.json"
    assert outcome.coverage_report_path == outcome.target_root / "coverage.json"

    publish_simulation_record_projections((outcome,))
    simulation_flow_metrics(outcome)

    assert {path: path.read_bytes() for path in target_root.rglob("*.json")} == stored
    projection = (target_root / "simulation.json").read_text(encoding="utf-8")
    assert '"booley.simulation-projection/v5"' in projection and '"complete":true' in projection
