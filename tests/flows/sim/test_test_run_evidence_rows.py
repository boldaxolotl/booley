"""Per-Test-Run rows in ``simulation.json`` (ADR 0072)."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from booley.flows.sim.acceptance import publish_simulation_record_projections
from booley.flows.sim.record import decode_simulation_projection
from booley.flows.sim.record.codec import SimulationRecordIntegrityError
from booley.flows.sim.record.test_run_report import evidence_test_run_rows
from booley.flows.test_runs import build_test_run, test_run_document
from tests.flows.sim.test_simulation_record_test_runs import (
    _FAULT,
    _SOAK,
    _hdl_plan,
    _run_simulation_record,
)

_RESET = build_test_run("reset", seed=1)


def _outcome(tmp_path: Path, *runs):
    return _run_simulation_record(tmp_path, _hdl_plan(tmp_path, tuple((run,) for run in runs)))


def _evidence_rows(outcome, **changes) -> list[dict]:
    """The evidence rows of *outcome*, with *changes* applied to its fields first."""
    outcome = replace(outcome, **changes)
    return evidence_test_run_rows(
        outcome.manifest, outcome.observations, manifest_sha256=outcome.manifest_sha256
    )


def _rows(*runs, classified=True) -> list[dict]:
    # The executor of these tests runs no simulator: every Test Run fails.
    return [
        {
            **test_run_document(run),
            "grade": "fail",
            **(
                {"functional_failure": False, "failure_execution": "blocked_by_build"}
                if classified
                else {}
            ),
        }
        for run in runs
    ]


def test_evidence_rows_are_the_recorded_test_runs_of_the_simulation_record(tmp_path: Path):
    outcome = _outcome(tmp_path, _RESET, _SOAK, _FAULT)
    assert _evidence_rows(outcome) == _rows(_RESET, _SOAK, _FAULT)


def test_evidence_rows_refuse_a_manifest_the_outcome_does_not_name(tmp_path: Path):
    outcome = _outcome(tmp_path, _RESET)
    (tmp_path / "other").mkdir()
    other = _hdl_plan(tmp_path / "other", ((_SOAK,),))
    assert _evidence_rows(outcome) == _rows(_RESET)
    with pytest.raises(SimulationRecordIntegrityError, match="not the one its outcome names"):
        _evidence_rows(outcome, manifest=other.manifest)


def _v3_document(tmp_path: Path) -> dict:
    """The ``simulation.json`` that publishing the one-Test-Run outcome writes."""
    outcome = _outcome(tmp_path, _RESET)
    publish_simulation_record_projections((outcome,))
    path = outcome.target_root / "simulation.json"
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.mark.parametrize(
    ("alter", "message"),
    [
        (lambda document: document.pop("test_runs"), "fields are not exact"),
        (lambda document: document.update(test_runs={}), "test_runs must be a list"),
        (lambda document: document["test_runs"][0].update(grade="maybe"), "no valid grade"),
        (lambda document: document["test_runs"][0].update(seed=2), "disagrees with its own"),
        (lambda document: document["test_runs"][0].pop("args"), "must hold exactly"),
    ],
)
def test_projection_v3_refuses_an_inexact_test_run_row(tmp_path: Path, alter, message):
    document = _v3_document(tmp_path)
    alter(document)
    with pytest.raises(ValueError, match=message):
        decode_simulation_projection(document, coverage_expected=False)


def test_evidence_rows_refuse_an_observation_whose_fingerprint_is_not_recorded(tmp_path: Path):
    outcome = _outcome(tmp_path, _RESET)
    forged = tuple(
        replace(observation, test_run_fingerprint="sha256:" + "0" * 64)
        for observation in outcome.observations
    )
    with pytest.raises(
        SimulationRecordIntegrityError, match="no recorded Test Run with its fingerprint"
    ):
        _evidence_rows(outcome, observations=forged)
