"""Versioned Target-local Simulation Record acceptance projections."""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum

from booley.core.boundary import BoundaryError, as_dict, require_list
from booley.flows.test_runs import test_run_from_document

from .test_run_report import TEST_RUN_GRADES

#: Written today: one ``test_runs`` row per observed Test Run (ADR 0072), naming the
#: Simulation Record (``simulation_record_id``, ``coverage_record``).
SIMULATION_PROJECTION_SCHEMA = "booley.simulation-projection/v5"
SIMULATION_CHECKPOINT_SCHEMA = "booley.simulation-checkpoint/v2"


class ProjectionTrust(StrEnum):
    """Authority available from one decoded projection profile."""

    AUTHENTICATED = "authenticated"


@dataclass(frozen=True, slots=True)
class SimulationProjection:
    """Decoded projection plus its explicit provenance grade."""

    document: Mapping[str, object]
    trust: ProjectionTrust


def decode_simulation_projection(
    value: object, *, coverage_expected: bool
) -> SimulationProjection:
    """Decode one versioned Simulation projection."""
    if not isinstance(value, dict):
        raise ValueError("Simulation projection must be an object")
    schema = value.get("$schema")
    if schema != SIMULATION_PROJECTION_SCHEMA:
        raise ValueError(f"unsupported Simulation projection $schema {schema!r}")
    _validate_common(value)
    fields = {
        "$schema",
        "flow",
        "mode",
        "target",
        "target_identity",
        "passed",
        "inconclusive",
        "tests",
        "simulation_record_id",
        "complete",
        "test_runs",
    }
    if coverage_expected:
        fields.update({"coverage_record", "collection", "evaluation"})
    if (set(value) - {"checkpoint"}) != fields:
        raise ValueError("Simulation projection fields are not exact")
    if "checkpoint" in value:
        checkpoint = as_dict(value["checkpoint"])
        if checkpoint is None:
            raise ValueError("Simulation projection checkpoint must be an object")
        checkpoint_schema = checkpoint.get("$schema")
        if checkpoint_schema != SIMULATION_CHECKPOINT_SCHEMA:
            raise ValueError(
                f"unsupported Simulation projection checkpoint $schema {checkpoint_schema!r}"
            )
    _validate_test_runs(value["test_runs"])
    try:
        record_id = uuid.UUID(str(value["simulation_record_id"]))
    except ValueError as exc:
        raise ValueError("Simulation projection Simulation Record identity is invalid") from exc
    if record_id.version != 4 or str(record_id) != value["simulation_record_id"]:
        raise ValueError("Simulation projection Simulation Record identity is invalid")
    return SimulationProjection(value, ProjectionTrust.AUTHENTICATED)


def _validate_common(value: Mapping[str, object]) -> None:
    if (
        value.get("flow") != "sim"
        or value.get("mode") != "simulate"
        or not isinstance(value.get("target"), str)
        or not isinstance(value.get("target_identity"), str)
        or type(value.get("passed")) is not bool
        or type(value.get("inconclusive")) is not bool
        or not isinstance(value.get("tests"), list)
        or type(value.get("complete")) is not bool
    ):
        raise ValueError("Simulation projection fields are invalid")


def _validate_test_runs(value: object) -> None:
    """Each row is one Test Run record plus how the run ended."""
    try:
        rows = require_list(value, field="Simulation projection test_runs")
    except BoundaryError as exc:
        raise ValueError("Simulation projection test_runs must be a list") from exc
    for row in rows:
        record = as_dict(row)
        if record is None or record.get("grade") not in TEST_RUN_GRADES:
            raise ValueError("Simulation projection Test Run row has no valid grade")
        # Raises ``TestRunNameError`` (a ``ValueError``) for an inexact record.
        test_run_from_document({key: item for key, item in record.items() if key != "grade"})


__all__ = [
    "SIMULATION_CHECKPOINT_SCHEMA",
    "SIMULATION_PROJECTION_SCHEMA",
    "ProjectionTrust",
    "SimulationProjection",
    "decode_simulation_projection",
]
