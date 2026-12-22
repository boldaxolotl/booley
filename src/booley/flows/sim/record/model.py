"""Immutable in-memory values for a Simulation Record.

The model has no filesystem, process, CLI, or persistence imports; a manifest
decodes its own typed members on first read.
Untrusted JSON becomes one of these values only through :mod:`.codec`.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from functools import cached_property
from types import MappingProxyType
from typing import cast

from booley.flows.job_estimates import sim_resource_flags
from booley.flows.sim.coverage_json import FrozenJson
from booley.flows.test_runs import TestRun, test_run_from_document

# Keep "coverage_aggregate" so pre-cutover single-work-item records are recognized and refused on --resume-from.
_COVERAGE_KINDS = frozenset({"coverage_aggregate", "coverage_test_run"})


class SimulationRecordIntegrityError(ValueError):
    """An authoritative record value violates its exact contract."""


def simulation_status_from_observations(observations: tuple[Mapping[str, object], ...]) -> str:
    """Reduce Simulation Record observations to the endpoint simulation vocabulary."""
    executions = {item["execution"] for item in observations}
    functional = {item["functional"] for item in observations}
    for status in ("aborted", "crash", "timeout"):
        if status in executions:
            return status
    for status in ("fail", "inconclusive", "pass"):
        if status in functional:
            return status
    return "not_run"


def freeze_json(value: object) -> FrozenJson:
    """Copy JSON-shaped input into recursively immutable storage."""
    if isinstance(value, Mapping):
        if any(not isinstance(key, str) for key in value):
            raise TypeError("document object keys must be strings")
        return MappingProxyType({key: freeze_json(item) for key, item in value.items()})
    if isinstance(value, list | tuple):
        return tuple(freeze_json(item) for item in value)
    if value is None or isinstance(value, str | int | float | bool):
        return value
    raise TypeError(f"document contains non-JSON value {type(value).__name__}")


class ExecutionObservation(StrEnum):
    COMPLETED = "completed"
    TIMEOUT = "timeout"
    CRASH = "crash"
    ABORTED = "aborted"
    SETUP_ERROR = "setup_error"
    BLOCKED_BY_BUILD = "blocked_by_build"
    NOT_RUN = "not_run"


class FailureClass(StrEnum):
    DESIGN = "design"
    INFRASTRUCTURE = "infrastructure"


class FunctionalObservation(StrEnum):
    PASS = "pass"
    FAIL = "fail"
    INCONCLUSIVE = "inconclusive"
    NOT_OBSERVED = "not_observed"


class AssertionObservation(StrEnum):
    CLEAN = "clean"
    DIRTY = "dirty"
    NOT_OBSERVED = "not_observed"


class StrictGrade(StrEnum):
    PASS = "pass"
    FAIL = "fail"
    INCONCLUSIVE = "inconclusive"
    ERROR = "error"


def aggregate_grade(grades: Sequence[str], *, complete: bool) -> str:
    """Aggregate strict work-item grades: error > fail > incomplete/inconclusive > pass."""
    if "error" in grades:
        return "error"
    if "fail" in grades:
        return "fail"
    if not complete or "inconclusive" in grades:
        return "inconclusive"
    return "pass"


def grade_observations(
    execution: ExecutionObservation,
    failure_class: FailureClass | None,
    functional: FunctionalObservation,
    assertions: AssertionObservation,
) -> StrictGrade:
    """Apply the exhaustive Simulation Record grade table."""
    grade = StrictGrade.INCONCLUSIVE
    if failure_class is FailureClass.INFRASTRUCTURE:
        grade = StrictGrade.ERROR
    elif execution in {
        ExecutionObservation.TIMEOUT,
        ExecutionObservation.CRASH,
        ExecutionObservation.ABORTED,
        ExecutionObservation.SETUP_ERROR,
        ExecutionObservation.BLOCKED_BY_BUILD,
    }:
        grade = StrictGrade.FAIL
    elif execution is ExecutionObservation.COMPLETED:
        if functional is FunctionalObservation.FAIL or assertions is AssertionObservation.DIRTY:
            grade = StrictGrade.FAIL
        elif functional is FunctionalObservation.PASS:
            grade = StrictGrade.PASS
    return grade


@dataclass(frozen=True)
class SimulationRecordDocument:
    document: Mapping[str, FrozenJson]

    def __post_init__(self) -> None:
        frozen = freeze_json(self.document)
        if not isinstance(frozen, Mapping):
            raise TypeError("record document must be an object")
        object.__setattr__(self, "document", frozen)


@dataclass(frozen=True, slots=True)
class SimulationRecordTarget:
    """The Target a Simulation Record froze."""

    selector: str
    vlnv: str
    name: str
    role: str
    revision: str

    @property
    def identity(self) -> str:
        """The ``vlnv#name`` form of the Target's identity."""
        return f"{self.vlnv}#{self.name}"

    @classmethod
    def from_document(cls, document: Mapping[str, object]) -> SimulationRecordTarget:
        """The typed form of a decoded ``target`` document; extra members are ignored."""
        target = cast(Mapping[str, str], document)
        return cls(
            selector=target["selector"],
            vlnv=target["vlnv"],
            name=target["name"],
            role=target["role"],
            revision=target["revision"],
        )


def _mapping(value: object) -> Mapping[str, object]:
    return cast(Mapping[str, object], value)


@dataclass(frozen=True)
class SimulationRecordManifest(SimulationRecordDocument):
    """A frozen manifest document with typed members decoded on first read."""

    @cached_property
    def _workload(self) -> Mapping[str, object]:
        return _mapping(self.document["workload"])

    @cached_property
    def _items(self) -> tuple[Mapping[str, object], ...]:
        return cast(tuple[Mapping[str, object], ...], self.document["work_items"])

    @cached_property
    def simulation_record_id(self) -> str:
        value = self.document["simulation_record_id"]
        if not isinstance(value, str):
            raise SimulationRecordIntegrityError("simulation_record_id must be a UUID")
        return value

    @cached_property
    def origin_invocation_id(self) -> int:
        return cast(int, _mapping(self.document["origin"])["invocation_id"])

    @cached_property
    def target(self) -> SimulationRecordTarget:
        return SimulationRecordTarget.from_document(_mapping(self.document["target"]))

    @cached_property
    def work_item_ids(self) -> tuple[str, ...]:
        """The work-item ids in manifest order."""
        return tuple(cast(str, item["work_item_id"]) for item in self._items)

    @cached_property
    def build_variant_ids(self) -> Mapping[str, str]:
        """Each work item's build variant id, by work-item id, in manifest order."""
        return MappingProxyType(
            {
                cast(str, item["work_item_id"]): cast(str, item["build_variant_id"])
                for item in self._items
            }
        )

    @cached_property
    def coverage_merge_work_item_ids(self) -> tuple[str, ...]:
        """The ``coverage_merge`` work-item ids in manifest order."""
        return tuple(
            cast(str, item["work_item_id"])
            for item in self._items
            if item["kind"] == "coverage_merge"
        )

    @cached_property
    def work_item_kind(self) -> str | None:
        """The first work item's kind; ``None`` when the manifest has no work items."""
        items = self._items
        return cast(str, items[0]["kind"]) if items else None

    @cached_property
    def is_coverage(self) -> bool:
        """The one coverage rule: the first work item collects coverage."""
        return self.work_item_kind in _COVERAGE_KINDS

    @cached_property
    def test_run_groups(self) -> tuple[tuple[TestRun, ...], ...]:
        """Each work item's Test Runs exactly as the manifest froze them."""
        try:
            return tuple(
                tuple(
                    test_run_from_document(entry)
                    for entry in cast(tuple[object, ...], item["test_runs"])
                )
                for item in self._items
            )
        except ValueError as exc:
            raise SimulationRecordIntegrityError(str(exc)) from exc

    @cached_property
    def trace(self) -> bool:
        return cast(bool, self._workload["trace"])

    @cached_property
    def run_cwd(self) -> Mapping[str, object]:
        """The workload's frozen ``run_cwd`` setting: ``configured`` and its ``kind``."""
        return _mapping(self._workload["run_cwd"])

    @cached_property
    def no_waivers(self) -> bool:
        """Whether the workload asked for raw coverage; absent means waivers apply."""
        value = self._workload.get("no_waivers", False)
        if not isinstance(value, bool):
            raise SimulationRecordIntegrityError("workload.no_waivers must be a boolean")
        return value

    @cached_property
    def eda_tool_kind(self) -> str:
        return cast(str, _mapping(self._workload["eda"])["kind"])


def frozen_pre_sim_commands(manifest: SimulationRecordManifest) -> tuple[str, ...]:
    """The Pre-Sim Commands the manifest froze, in execution order."""
    workload = cast(Mapping[str, object], manifest.document["workload"])
    recipe = cast(Mapping[str, object], workload["source_recipe"])
    # Planning writes pre_sim_commands as a list of strings; freeze_json makes it a tuple.
    return tuple(cast(tuple[str, ...], recipe["pre_sim_commands"]))


def frozen_resource_flags(manifest: SimulationRecordManifest) -> tuple[str, ...]:
    """The instrumentation flags the manifest froze, as the Resource History keys them."""
    workload = cast(Mapping[str, object], manifest.document["workload"])
    return sim_resource_flags(
        coverage=workload["coverage"] is True, trace=workload["trace"] is True
    )


@dataclass(frozen=True)
class SimulationAttempt(SimulationRecordDocument):
    pass


@dataclass(frozen=True)
class BundleBuildAttempt(SimulationRecordDocument):
    pass


@dataclass(frozen=True)
class BundleBuildResult(SimulationRecordDocument):
    pass


@dataclass(frozen=True)
class SimulationResult(SimulationRecordDocument):
    pass


@dataclass(frozen=True)
class SimulatorBundle(SimulationRecordDocument):
    pass


@dataclass(frozen=True, init=False)
class SimulationRecordPlan:
    """A validated manifest paired with its immutable scheduled work-item order."""

    manifest: SimulationRecordManifest
    work_item_ids: tuple[str, ...]
    diagnostics: tuple[str, ...]

    def __new__(cls) -> SimulationRecordPlan:
        raise TypeError("use create_simulation_record_plan()")

    @classmethod
    def _from_validated_manifest(
        cls, manifest: SimulationRecordManifest, diagnostics: tuple[str, ...] = ()
    ) -> SimulationRecordPlan:
        instance = object.__new__(cls)
        object.__setattr__(instance, "manifest", manifest)
        object.__setattr__(instance, "work_item_ids", manifest.work_item_ids)
        object.__setattr__(instance, "diagnostics", tuple(diagnostics))
        return instance


def create_simulation_record_plan(
    manifest: SimulationRecordManifest, *, diagnostics: tuple[str, ...] = ()
) -> SimulationRecordPlan:
    """Derive the immutable scheduled work-item order of a decoded manifest."""
    return SimulationRecordPlan._from_validated_manifest(manifest, diagnostics)
