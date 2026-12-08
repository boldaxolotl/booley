"""The Simulation Record's typed read-only view of an outcome."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

import booley.flows.sim as sim_package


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

    publish_simulation_record_projections((outcome,))
    projection = (target_root / "simulation.json").read_text(encoding="utf-8")
    assert '"booley.simulation-projection/v5"' in projection and '"complete":true' in projection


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
