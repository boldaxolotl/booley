"""Typed, read-only reads of one Simulation Record outcome.

The view wraps the documents an outcome carries. It does not touch storage,
rebuild or re-serialize a document, so stored files, digests and Acceptance
Facts stay as they are.  A malformed enum, identifier, Test name or assertion
count raises :class:`SimulationRecordIntegrityError`; the cycle count and the
``detail`` members read as ``None`` instead, so older records stay readable.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, TypeVar, cast

from booley.flows.sim.custom_metrics import CustomMetricObservation, deserialize_custom_metrics
from booley.flows.test_runs import TestRun
from booley.targets.domain import immutable_mapping

from .codec import SimulationRecordIntegrityError
from .manifest_view import ManifestTarget
from .model import (
    AssertionObservation,
    ExecutionObservation,
    FailureClass,
    FunctionalObservation,
    simulation_status_from_observations,
)
from .test_run_report import test_run_grade

if TYPE_CHECKING:
    from .coordinator import SimulationRecordOutcome


_EnumT = TypeVar("_EnumT", bound=StrEnum)


def _string(document: Mapping[str, object], member: str) -> str:
    value = document.get(member)
    if not isinstance(value, str):
        raise SimulationRecordIntegrityError(f"{member} must be a string")
    return value


def _enum(document: Mapping[str, object], member: str, enum: type[_EnumT]) -> _EnumT:
    try:
        return enum(_string(document, member))
    except ValueError as exc:
        raise SimulationRecordIntegrityError(str(exc)) from exc


@dataclass(frozen=True, slots=True)
class OutcomeObservation:
    """One observed Test Run, as its Acceptance Facts recorded it."""

    document: Mapping[str, object]

    def __post_init__(self) -> None:
        object.__setattr__(self, "document", immutable_mapping(self.document))

    @property
    def work_item_id(self) -> str:
        return _string(self.document, "work_item_id")

    @property
    def test_run(self) -> str:
        """The bound Test Run's name, ``test[+variant][@seed]``."""
        return _string(self.document, "test_run")

    @property
    def test(self) -> str | None:
        value = self.document.get("test")
        if value is not None and not isinstance(value, str):
            raise SimulationRecordIntegrityError("test must be a string or null")
        return value

    @property
    def seed(self) -> int | None:
        """The Test Run's seed, read from its name; ``None`` when the name has none."""
        try:
            return TestRun.seed_in_name(self.test_run)
        except ValueError as exc:
            raise SimulationRecordIntegrityError(str(exc)) from exc

    @property
    def execution(self) -> ExecutionObservation:
        return _enum(self.document, "execution", ExecutionObservation)

    @property
    def functional(self) -> FunctionalObservation:
        return _enum(self.document, "functional", FunctionalObservation)

    @property
    def assertions(self) -> AssertionObservation:
        return _enum(self.document, "assertions", AssertionObservation)

    @property
    def failure_class(self) -> FailureClass | None:
        if self.document.get("failure_class") is None:
            return None
        return _enum(self.document, "failure_class", FailureClass)

    @property
    def assertion_count(self) -> int:
        value = self.document.get("assertion_count")
        if type(value) is not int:
            raise SimulationRecordIntegrityError("assertion_count must be an integer")
        return value

    @property
    def cycle_count(self) -> int | None:
        value = self.document.get("cycle_count")
        return value if type(value) is int else None

    @property
    def custom_metrics(self) -> Mapping[str, CustomMetricObservation]:
        return deserialize_custom_metrics(self.document.get("custom_metrics"))

    def _detail(self, member: str) -> object:
        detail = self.document.get("detail")
        if not isinstance(detail, Mapping):
            return None
        return cast(Mapping[str, object], detail).get(member)

    @property
    def reason(self) -> str | None:
        value = self._detail("reason")
        return value if isinstance(value, str) else None

    @property
    def termination(self) -> str | None:
        value = self._detail("termination")
        return value if isinstance(value, str) else None

    @property
    def build_stage(self) -> Mapping[str, object] | None:
        value = self._detail("build_stage")
        return cast(Mapping[str, object], value) if isinstance(value, Mapping) else None

    @property
    def build_stage_infrastructure(self) -> bool:
        """Whether the recorded build stage itself failed for infrastructure."""
        stage = self.build_stage
        return stage is not None and stage.get("failure_class") == "infrastructure"

    @property
    def passed(self) -> bool:
        return (
            self.execution is ExecutionObservation.COMPLETED
            and self.functional is FunctionalObservation.PASS
            and self.assertions is not AssertionObservation.DIRTY
        )

    @property
    def grade(self) -> str:
        """The record's grade table applied to this observation."""
        return test_run_grade(
            passed=self.passed,
            infrastructure=self.failure_class is FailureClass.INFRASTRUCTURE,
            inconclusive=self.functional is FunctionalObservation.INCONCLUSIVE,
        )


@dataclass(frozen=True, slots=True)
class OutcomeCoverageReference:
    """The outcome's reference to its public Coverage Record."""

    document: Mapping[str, object]

    def __post_init__(self) -> None:
        object.__setattr__(self, "document", immutable_mapping(self.document))

    @property
    def simulation_record_id(self) -> str:
        return _string(self.document, "simulation_record_id")


@dataclass(frozen=True, slots=True)
class SimulationRecordOutcomeView:
    """Typed reads of one outcome; does not touch storage."""

    outcome: SimulationRecordOutcome

    @property
    def target(self) -> ManifestTarget:
        return ManifestTarget.from_document(self.outcome.target)

    @property
    def observations(self) -> tuple[OutcomeObservation, ...]:
        return tuple(OutcomeObservation(item) for item in self.outcome.observations)

    @property
    def coverage_reference(self) -> OutcomeCoverageReference | None:
        document = self.outcome.coverage_reference
        if document is None:
            return None
        return OutcomeCoverageReference(document)

    @property
    def simulation_record_id(self) -> str:
        """The record's id, which its Acceptance Facts name ``campaign_id``."""
        facts = self.outcome.acceptance_facts.document
        return _string(facts, "campaign_id")

    @property
    def simulation_status(self) -> str:
        """The record's one reduction of the observations to a simulation status."""
        return simulation_status_from_observations(self.outcome.observations)

    @property
    def manifest_sha256(self) -> str:
        return self.outcome.recovery.manifest_sha256

    @property
    def origin_invocation_id(self) -> int:
        origin = cast(Mapping[str, int], self.outcome.acceptance_facts.document["origin"])
        return origin["invocation_id"]

    @property
    def manifest_path(self) -> Path:
        return self.outcome.manifest_path

    @property
    def summary_path(self) -> Path:
        return self.outcome.summary_path

    @property
    def target_root(self) -> Path:
        """The Target's report directory, which holds the record directory."""
        if self.outcome.target_root is None:
            raise SimulationRecordIntegrityError("Simulation Record outcome has no target root")
        return self.outcome.target_root

    @property
    def simulation_report_path(self) -> Path:
        return self.target_root / "simulation.json"

    @property
    def coverage_report_path(self) -> Path:
        return self.target_root / "coverage.json"
