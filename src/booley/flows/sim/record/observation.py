"""One observed Test Run of a Simulation Record, decoded once from its fact.

The outcome builds these from facts whose enums, Test name and cycle count
``coordinator.result_observations`` already checked, so decoding raises on a
malformed enum. The cycle count, assertion count and ``detail`` members read as
``None`` instead when they are not what a run writes, so older records stay
readable; the one reader that needs an assertion count refuses ``None``.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import cast

from booley.flows.sim.custom_metrics import CustomMetricObservation, deserialize_custom_metrics
from booley.targets.domain import immutable_mapping

from .model import AssertionObservation, ExecutionObservation, FailureClass, FunctionalObservation

__all__ = ["SimulationRecordObservation"]


@dataclass(frozen=True, slots=True)
class SimulationRecordObservation:
    """One observed Test Run, with the frozen fact it was decoded from."""

    # Report rows copy members of the fact verbatim, so it stays beside the typed members.
    document: Mapping[str, object]
    work_item_id: str
    test_run: str
    test_run_fingerprint: str
    test: str | None
    execution: ExecutionObservation
    functional: FunctionalObservation
    assertions: AssertionObservation
    failure_class: FailureClass | None
    assertion_count: int | None
    cycle_count: int | None
    custom_metrics: Mapping[str, CustomMetricObservation]
    reason: str | None
    termination: str | None
    build_stage: Mapping[str, object] | None

    @classmethod
    def from_fact(cls, fact: Mapping[str, object]) -> SimulationRecordObservation:
        document = immutable_mapping(fact)
        detail = document.get("detail")
        detail_members = cast(Mapping[str, object], detail) if isinstance(detail, Mapping) else {}
        reason = detail_members.get("reason")
        termination = detail_members.get("termination")
        build_stage = detail_members.get("build_stage")
        failure_class = document.get("failure_class")
        assertion_count = document.get("assertion_count")
        cycle_count = document.get("cycle_count")
        return cls(
            document=document,
            work_item_id=cast(str, document["work_item_id"]),
            test_run=cast(str, document["test_run"]),
            test_run_fingerprint=cast(str, document["test_run_fingerprint"]),
            test=cast("str | None", document.get("test")),
            execution=ExecutionObservation(cast(str, document["execution"])),
            functional=FunctionalObservation(cast(str, document["functional"])),
            assertions=AssertionObservation(cast(str, document["assertions"])),
            failure_class=None
            if failure_class is None
            else FailureClass(cast(str, failure_class)),
            assertion_count=assertion_count if type(assertion_count) is int else None,
            cycle_count=cycle_count if type(cycle_count) is int else None,
            custom_metrics=deserialize_custom_metrics(document.get("custom_metrics")),
            reason=reason if isinstance(reason, str) else None,
            termination=termination if isinstance(termination, str) else None,
            build_stage=(
                cast(Mapping[str, object], build_stage)
                if isinstance(build_stage, Mapping)
                else None
            ),
        )

    @property
    def passed(self) -> bool:
        return (
            self.execution is ExecutionObservation.COMPLETED
            and self.functional is FunctionalObservation.PASS
            and self.assertions is not AssertionObservation.DIRTY
        )

    @property
    def build_stage_infrastructure(self) -> bool:
        """Whether the recorded build stage itself failed for infrastructure."""
        stage = self.build_stage
        return stage is not None and stage.get("failure_class") == "infrastructure"
