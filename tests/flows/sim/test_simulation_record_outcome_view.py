"""The Simulation Record's typed read-only view of an outcome."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

import booley.flows.sim as sim_package
from booley.flows.sim.record import ManifestTarget
from tests.flows.sim.test_sim_flow_metrics import _coverage_outcome, _MixedCoverageExecution


def _assert_explicit_target_root(outcome: object, target_root: Path) -> None:
    from dataclasses import replace

    from booley.flows.sim.acceptance import publish_simulation_record_projections
    from booley.flows.sim.record import (
        SimulationRecordIntegrityError,
        SimulationRecordOutcome,
        SimulationRecordOutcomeView,
    )

    assert isinstance(outcome, SimulationRecordOutcome)
    assert outcome.manifest is not None
    assert outcome.target_root is not None
    assert outcome.target_root.resolve() == target_root.resolve()
    with pytest.raises(SimulationRecordIntegrityError, match="target root"):
        _ = SimulationRecordOutcomeView(replace(outcome, target_root=None)).target_root

    shallow_manifest = target_root / "manifest.json"
    shallow_manifest.write_bytes(outcome.manifest_path.read_bytes())
    try:
        shallow = replace(outcome, manifest_path=shallow_manifest)
        assert SimulationRecordOutcomeView(shallow).target_root.resolve() == target_root.resolve()
        publish_simulation_record_projections((shallow,))
        projection = (target_root / "simulation.json").read_text(encoding="utf-8")
        assert (
            '"booley.simulation-projection/v4"' in projection and '"complete":true' in projection
        )
    finally:
        shallow_manifest.unlink(missing_ok=True)


def test_view_types_a_coverage_outcome_and_leaves_its_documents_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from booley.flows.sim.acceptance import publish_simulation_record_projections
    from booley.flows.sim.metrics import simulation_flow_metrics
    from booley.flows.sim.record import SimulationRecordOutcomeView

    outcome, _ = _coverage_outcome(tmp_path, monkeypatch, _MixedCoverageExecution(cycles=40))
    target_root = tmp_path / "reports" / "sim" / "1" / "targets" / "sim_0"
    stored = {path: path.read_bytes() for path in target_root.rglob("*.json")}
    facts = outcome.acceptance_facts
    bytes_before, digest_before = facts.canonical_bytes(), facts.sha256

    view = SimulationRecordOutcomeView(outcome)

    assert view.target == ManifestTarget(
        "sim_0", "acme:demo:counter:1", "sim_0", "candidate", "unversioned"
    )
    assert [
        (o.test_run, o.test, o.seed, o.execution.value, o.grade, o.cycle_count)
        for o in view.observations
    ] == [
        ("reset@1", "reset", 1, "completed", "pass", 40),
        ("wrap@1", "wrap", 1, "completed", "pass", 40),
    ]
    assert view.origin_invocation_id == 1
    assert view.simulation_status == "pass"
    assert view.coverage_reference.simulation_record_id == view.simulation_record_id
    assert view.target_root.resolve() == target_root.resolve()
    assert view.coverage_report_path == view.target_root / "coverage.json"
    assert view.coverage_reference.document == outcome.coverage_reference
    assert [o.document for o in view.observations] == list(facts.document["observations"])

    publish_simulation_record_projections((outcome,))
    simulation_flow_metrics(outcome)

    assert {path: path.read_bytes() for path in target_root.rglob("*.json")} == stored
    assert (facts.canonical_bytes(), facts.sha256) == (bytes_before, digest_before)
    _assert_explicit_target_root(outcome, target_root)


@pytest.mark.parametrize(
    ("member", "value"),
    [
        ("work_item_id", None),
        ("test", 1),
        ("test_run", "reset@x"),
        ("execution", "bogus"),
        ("assertion_count", True),
    ],
)
def test_view_rejects_a_malformed_observation_member(member: str, value: object) -> None:
    from booley.flows.sim.record import OutcomeObservation, SimulationRecordIntegrityError

    observation = OutcomeObservation({member: value})
    with pytest.raises(SimulationRecordIntegrityError):
        getattr(observation, "seed" if member == "test_run" else member)


def test_consumers_read_outcome_mappings_only_through_the_view() -> None:
    root = Path(next(iter(sim_package.__path__)))
    found: list[str] = []
    for name in (
        "acceptance.py",
        "metrics.py",
        "bwave_registration.py",
        "flow.py",
        "record_presentation.py",
    ):
        for node in ast.walk(ast.parse((root / name).read_bytes())):
            receiver = getattr(node, "value", None)
            if (
                name == "record_presentation.py"
                and isinstance(node, ast.Attribute)
                and node.attr in {"parent", "parents"}
                and getattr(receiver, "attr", "") == "manifest_path"
            ):
                found.append(f"{name}:{node.lineno}:manifest_path.{node.attr}")
            if isinstance(node, ast.Attribute) and node.attr in {
                "target",
                "observations",
                "coverage_reference",
            }:
                receiver = node.value
                bound = getattr(receiver, "id", getattr(receiver, "attr", ""))
                # A publication failure and a dry-run preview are not outcomes.
                if not bound.endswith("view") and f"{bound}.{node.attr}" not in {
                    "failure.observations",
                    "failure.coverage_reference",
                    "preview.target",
                }:
                    found.append(f"{name}:{node.lineno}:{bound}.{node.attr}")

    assert found == []
