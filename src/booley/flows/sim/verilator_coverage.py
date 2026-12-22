"""Verilator-native coverage collection behind one deep collector interface."""

from __future__ import annotations

import json
import posixpath
import re
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import MappingProxyType
from typing import Literal, Protocol

from booley.core.boundary import as_positive_int
from booley.flows.job_resources import judged_commands_failing_on_error
from booley.flows.test_runs import TestRun
from booley.runtime.endpoint_execution import LimitOomContext, oom_kill_reason

from .backends.shared import RunTerminationKind, SimulationFailureKind
from .coverage_json import FrozenJson, content_digest, freeze_coverage_mapping
from .coverage_record import (
    NO_DECLARED_INPUTS_FINGERPRINT,
    CoverageArtifact,
    CoverageCapability,
    CoverageFinding,
    CoveragePoint,
    CoveragePointIdentity,
    CoverageRun,
    CoverageRunCollectionState,
    SimulationVerdict,
    encode_coverage_point_id,
)
from .custom_metrics import CustomMetricObservation, serialize_custom_metrics
from .execution.artifacts import artifact_path_component
from .execution.contract import PreSimEvidence, pre_sim_failure_message
from .execution.freshness import (
    ArtifactFailure,
    ArtifactFreshnessError,
    ArtifactStamp,
    ArtifactValidationError,
    snapshot_artifact,
    validate_fresh_artifact,
)
from .verilator_identity import PINNED_VERILATOR, VerilatorCollectorIdentity

CoverageHarness = Literal["generated_main", "custom_main", "cocotb", "hdl_testbench"]
CoverageSourceKind = Literal["rtl", "testbench", "generated", "foreign"]
CoverageCollectionStatus = Literal["complete", "collector_error"]

#: Explicit switches rather than ``--coverage``, which would also enable FSM
#: coverage. Since Verilator 5.054 ``--coverage-line`` no longer emits
#: ``branch`` points: ``if``/``else`` and ``?:`` need ``--coverage-branch``.
VERILATOR_COVERAGE_INSTRUMENTATION = (
    "--coverage-line",
    "--coverage-branch",
    "--coverage-toggle",
    "--coverage-expr",
    "--coverage-user",
    "--coverage-per-instance",
)


_NATIVE_HEADER = "# SystemC::Coverage-3"
_NATIVE_ENTRY_RE = re.compile(r"^C '(?P<identity>.*)' (?P<hits>[0-9]+)$")
_RECORD_METRICS = {
    "line": "line",
    "branch": "branch",
    "expr": "expression",
    "toggle": "toggle",
    "user": "cover_property",
    "fsm": "fsm",
    "covergroup": "covergroup",
}
_SCORED_METRICS = frozenset({"line", "branch", "expression", "toggle", "cover_property"})


class _NativeEntryError(ValueError):
    """A compatible native file contains an unqueryable record."""


class _NativeFormatError(ValueError):
    """A native file uses a header outside the pinned compatibility contract."""


class _HookEvidenceError(ValueError):
    """A Coverage Window hook contract failed for one simulator process."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


class _MergeError(RuntimeError):
    """The native merge could not establish equivalent complete evidence."""

    def __init__(
        self, code: str, message: str, *, artifact: CoverageArtifact | None = None
    ) -> None:
        self.code = code
        self.artifact = artifact
        super().__init__(message)


@dataclass(frozen=True)
class CoverageSource:
    """One explicit native-to-Coverage Record source mapping from the resolved Target."""

    native_path: str
    path: str
    kind: CoverageSourceKind
    export_qualified: bool = False


@dataclass(frozen=True)
class CoverageTarget:
    """Resolved Target facts required by native collection."""

    identity: str
    selector: str
    toplevel: str
    harness: CoverageHarness
    sources: tuple[CoverageSource, ...]
    custom_main_hooks: tuple[str, ...] = ()


@dataclass(frozen=True)
class SelectedCoverageRun:
    """One Test Run selected for an independent simulator process.

    ``name`` is the bare Test. ``run`` is the concrete Test Run (ADR 0072):
    its Test Variant's arguments and environment and its seed. Without one
    the process runs the bare Test with no declared inputs.
    """

    name: str
    run: TestRun | None = None

    def __post_init__(self) -> None:
        if self.run is not None and self.run.test != self.name:
            raise ValueError(
                f"Test Run {self.run.name!r} is not a run of selected Test {self.name!r}"
            )

    @property
    def run_name(self) -> str:
        """The resolved Test Run name; the bare Test without a Test Run."""
        return self.name if self.run is None else self.run.name

    @property
    def fingerprint(self) -> str:
        """The fingerprint of the Test Run's declared arguments and environment."""
        return NO_DECLARED_INPUTS_FINGERPRINT if self.run is None else self.run.fingerprint


@dataclass(frozen=True)
class CoverageCollectionRequest:
    """All resolved, policy-free input for one Target collection."""

    target: CoverageTarget
    selected_tests: tuple[SelectedCoverageRun, ...]
    artifact_root: Path
    trace: bool = False
    reset_included: bool = True


@dataclass(frozen=True)
class SimulationBuildVariant:
    """Typed simulator build identity across trace and coverage dimensions."""

    trace: bool
    coverage: bool

    @property
    def name(self) -> str:
        """Return the stable directory suffix for this build variant."""
        if self.trace and self.coverage:
            return "trace-coverage"
        if self.trace:
            return "trace"
        if self.coverage:
            return "coverage"
        return ""


@dataclass(frozen=True)
class SimulationBuildRequest:
    """Collector-selected build envelope supplied to Simulation execution."""

    target: CoverageTarget
    variant: SimulationBuildVariant
    instrumentation: tuple[str, ...]


@dataclass(frozen=True)
class SimulationBuildResult:
    """Mechanical build outcome returned by the execution port."""

    success: bool
    output: str = ""
    collector: VerilatorCollectorIdentity | None = None
    infrastructure_error: bool = False
    reason: str = ""
    output_is_tail: bool = False
    warning_hint: str | None = None


@dataclass(frozen=True)
class SimulationRunRequest:
    """One collector-owned process envelope and unique native destination."""

    target: CoverageTarget
    test: SelectedCoverageRun
    run_id: str
    raw_path: Path
    hook_evidence_path: Path | None
    trace: bool
    argv_suffix: tuple[str, ...]
    environment: Mapping[str, str]


@dataclass(frozen=True)
class SimulationRunResult:
    """Independent Simulation truth returned by the execution port."""

    verdict: SimulationVerdict
    output: str = ""
    pre_sim: PreSimEvidence | None = None
    infrastructure_error: bool = False
    termination: RunTerminationKind = "completed"
    failure_kind: SimulationFailureKind = ""
    simulator_returncode: int | None = None
    diagnostics: tuple[CoverageFinding, ...] = ()
    cycles: int | None = None
    custom_metrics: Mapping[str, CustomMetricObservation] = field(default_factory=dict)
    raw_failure: ArtifactFailure | None = None


@dataclass(frozen=True)
class SimulationCommandRequest:
    """One collector-selected native utility command."""

    argv: tuple[str, ...]
    cwd: Path
    output_path: Path


@dataclass(frozen=True)
class SimulationCommandResult:
    """Captured result of one native utility command."""

    returncode: int
    stdout: str = ""
    stderr: str = ""
    oom_killed: bool = False
    host_oom_kill: bool = False
    oom_context: LimitOomContext | None = None


class SimulationExecutionPort(Protocol):
    """Substitutable Simulation build/run/command execution seam."""

    def build(self, request: SimulationBuildRequest) -> SimulationBuildResult: ...

    def run(self, request: SimulationRunRequest) -> SimulationRunResult: ...

    def command(self, request: SimulationCommandRequest) -> SimulationCommandResult: ...


class AuthenticatedSimulationExecutionPort(SimulationExecutionPort, Protocol):
    """A Simulation execution seam that also binds one authenticated build image."""

    def retaining_build_lease(self) -> AbstractContextManager[None]:
        """Keep a build's slot lease until the context ends, so its image can be hashed and pinned."""
        ...

    def set_pre_sim_evidence_sink(self, sink: Callable[[PreSimEvidence], None]) -> None:
        """Publish the evidence of every Pre-Sim Commands firing through *sink*."""
        ...

    def authenticated_image(self) -> tuple[Path, tuple[Path, ...]]:
        """Return the exact authorized simulator image used by subsequent runs."""
        ...

    def bind_attempt(
        self, evidence_root: Path, run_cwd: Path, before_launch: Callable[[], None]
    ) -> None:
        """Bind subsequent runs to one record attempt's evidence and run directory.

        Runs launch the built image, write only under *evidence_root*, and call
        *before_launch* before each launch.
        """
        ...

    def pin_generation(self, holder: Path) -> Mapping[str, str]:
        """Pin the built generation to *holder*; return its name and build identity key."""
        ...

    def build_recovery_document(self) -> Mapping[str, object]:
        """Return the ``booley.simulation-build-execution/v1`` evidence of the last build."""
        ...

    def check_collector_identity(self) -> SimulationBuildResult:
        """Verify the pinned Verilator collector without acquiring a build slot."""
        ...

    def pinned_build_root(self, generation: Mapping[str, str], *, trace: bool) -> Path:
        """Return the build root of the pinned *generation*, leasing nothing.

        Raises ``SimulationBuildSlotError`` when it is missing or is a different build.
        """
        ...

    def bind_pinned_generation(
        self,
        generation: Mapping[str, str],
        launch_paths: tuple[str, ...],
        build_execution: Mapping[str, object],
        *,
        trace: bool,
    ) -> SimulationBuildResult:
        """Bind the generation a record pinned, without recompiling.

        *launch_paths* are its launch artifacts, relative to its build root.
        """
        ...


@dataclass(frozen=True)
class CoverageBuildEvidence:
    """Exact collector-selected build dimensions and instrumentation."""

    variant: SimulationBuildVariant
    instrumentation: tuple[str, ...]


@dataclass(frozen=True)
class NativeMergeEvidence:
    """Independent comparison between native merge and per-run normalization."""

    status: Literal["equivalent", "not_run", "failed", "mismatch"]
    artifact: str | None = None


@dataclass(frozen=True)
class NativeFormatEvidence:
    """Observed compatibility with the pinned Verilator native format."""

    name: str
    compatibility: Literal["compatible", "incompatible", "unknown"]


@dataclass(frozen=True)
class CoverageWindowEvidence:
    """Coverage Window mode and verified per-process hook evidence."""

    mode: Literal["whole_run", "post_reset"]
    hook_artifacts: tuple[str, ...]


@dataclass(frozen=True)
class CoverageCollectionResult:
    """Immutable policy-free evidence returned by the native collector."""

    status: CoverageCollectionStatus
    build: CoverageBuildEvidence
    runs: tuple[CoverageRun, ...]
    artifacts: tuple[CoverageArtifact, ...]
    points: tuple[CoveragePoint, ...]
    capabilities: tuple[CoverageCapability, ...]
    findings: tuple[CoverageFinding, ...]
    merge: NativeMergeEvidence
    native_format: NativeFormatEvidence
    coverage_window: CoverageWindowEvidence
    collector: VerilatorCollectorIdentity
    unrecognized_records: tuple[Mapping[str, FrozenJson], ...] = ()
    infrastructure_error: bool = False
    native_sources: tuple[str, ...] = ()


@dataclass(frozen=True)
class _NativeEntry:
    identity: str
    attributes: Mapping[str, str]
    hits: int


@dataclass(frozen=True)
class _CollectedRun:
    run: CoverageRun
    artifact: CoverageArtifact | None
    records: tuple[_NativeEntry, ...]
    findings: tuple[CoverageFinding, ...] = ()
    hook_artifact: CoverageArtifact | None = None
    infrastructure_error: bool = False
    infrastructure_detail: str = ""
    raw_failure: ArtifactFailure | None = None


@dataclass(frozen=True)
class _RunContext:
    run_id: str
    index: int
    test: SelectedCoverageRun
    raw_path: Path
    raw_before: ArtifactStamp | None
    hook_path: Path | None
    hook_before: ArtifactStamp | None


def _run_stem(index: int, selected: SelectedCoverageRun) -> str:
    """The unique file-name stem of one run: its ordinal and Test Run name.

    The name part is one safe path component on POSIX and Windows; a name
    outside the safe set is replaced by its digest, never altered lossily.
    """
    return f"{index:03d}-{artifact_path_component(selected.run_name)}"


def _run_id(index: int, selected: SelectedCoverageRun) -> str:
    """The id of one run, unique within its Coverage Record: its ordinal and Test Run name."""
    return f"run:{index:03d}:{artifact_path_component(selected.run_name)}"


def _coverage_run(
    index: int,
    selected: SelectedCoverageRun,
    verdict: SimulationVerdict,
    collection: CoverageRunCollectionState,
    raw_artifact: str | None,
    attributes: Mapping[str, FrozenJson],
) -> CoverageRun:
    """Build the CoverageRun of the *index*-th run, named by its Test Run."""
    return CoverageRun(
        id=_run_id(index, selected),
        test=selected.name,
        simulation_verdict=verdict,
        collection=collection,
        raw_artifact=raw_artifact,
        attributes=attributes,
        test_run=selected.run_name,
        fingerprint=selected.fingerprint,
        variant=None if selected.run is None else selected.run.variant,
        seed=None if selected.run is None else selected.run.seed,
    )


def _parse_attributes(identity: str) -> Mapping[str, str]:
    attributes: dict[str, str] = {}
    for pair in identity.split("\x01"):
        if not pair:
            continue
        key, separator, value = pair.partition("\x02")
        if not separator or not key or key in attributes:
            raise _NativeEntryError("malformed or duplicate native coverage attribute")
        attributes[key] = value
    return MappingProxyType(dict(sorted(attributes.items())))


def _validate_record_attributes(attributes: Mapping[str, str]) -> None:
    for name in ("l", "n"):
        value = attributes.get(name)
        if value is not None and not value.isdigit():
            raise _NativeEntryError(
                f"native coverage attribute {name!r} must be a nonnegative integer"
            )


def _parse_native(path: Path) -> tuple[_NativeEntry, ...]:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError) as exc:
        raise _NativeEntryError("native coverage database is not readable UTF-8") from exc
    if not lines or lines[0] != _NATIVE_HEADER:
        raise _NativeFormatError("incompatible Verilator native coverage header")
    records: list[_NativeEntry] = []
    for line in lines[1:]:
        if not line:
            continue
        match = _NATIVE_ENTRY_RE.fullmatch(line)
        if match is None:
            raise _NativeEntryError("malformed Verilator native counter entry")
        identity = match["identity"]
        attributes = _parse_attributes(identity)
        _validate_record_attributes(attributes)
        records.append(
            _NativeEntry(identity=identity, attributes=attributes, hits=int(match["hits"]))
        )
    return tuple(records)


def _artifact(
    path: Path,
    root: Path,
    *,
    artifact_id: str,
    kind: str,
    run_id: str | None,
    state: str = "fresh_queryable",
) -> CoverageArtifact:
    content = path.read_bytes()
    return CoverageArtifact(
        id=artifact_id,
        kind=kind,
        path=path.relative_to(root).as_posix(),
        sha256=content_digest(content),
        bytes=len(content),
        state=state,
        owner_run=run_id,
        attributes=MappingProxyType({}),
    )


def _collect_one_run(
    request: CoverageCollectionRequest,
    execution: SimulationExecutionPort,
    index: int,
    selected: SelectedCoverageRun,
) -> _CollectedRun:
    context = _prepare_run(request, index, selected)
    result = execution.run(_run_request(request, context))
    try:
        collected = _collect_run_result(request, context, result)
    except OSError as exc:
        collected = _collected_infrastructure_failure(
            request, context, replace(result, output=f"{result.output}\n{exc}".strip())
        )
    collected = replace(collected, findings=(*collected.findings, *result.diagnostics))
    if result.cycles is None and not result.custom_metrics:
        return collected
    extra: dict[str, FrozenJson] = {}
    if result.cycles is not None:
        extra["cycle_count"] = result.cycles
    if result.custom_metrics:
        extra["custom_metrics"] = freeze_coverage_mapping(
            serialize_custom_metrics(result.custom_metrics)
        )
    attributes = MappingProxyType({**collected.run.attributes, **extra})
    return replace(collected, run=replace(collected.run, attributes=attributes))


def _collect_run_result(
    request: CoverageCollectionRequest, context: _RunContext, result: SimulationRunResult
) -> _CollectedRun:
    if result.infrastructure_error and result.verdict != "elab_error":
        return _collected_infrastructure_failure(request, context, result)
    if result.pre_sim is not None and result.pre_sim.status != "passed":
        return _pre_sim_failure(request, context, result)
    if result.infrastructure_error:
        return _collected_infrastructure_failure(request, context, result)
    if result.termination != "completed":
        return _collected_simulation_abort(request, context, result)
    return _collect_run_evidence(request, context, result)


def _collect_run_evidence(
    request: CoverageCollectionRequest, context: _RunContext, result: SimulationRunResult
) -> _CollectedRun:
    hook_artifact, hook_error = _load_hook_evidence(request, context)
    raw_result = _read_raw_artifact(
        request, context, result.verdict, raw_failure=result.raw_failure
    )
    if isinstance(raw_result, _CollectedRun):
        if hook_error is not None and _hook_error_precedes(hook_error, raw_result):
            raw_artifact = raw_result.artifact
            if raw_artifact is not None and raw_artifact.state in {"incompatible", "unqueryable"}:
                raw_artifact = replace(raw_artifact, state="write_failed")
            return _hook_failure_run(
                request,
                context,
                result.verdict,
                raw_artifact,
                raw_result.records,
                hook_artifact,
                hook_error,
                raw_failure=raw_result.raw_failure,
            )
        return replace(raw_result, hook_artifact=hook_artifact)
    raw_artifact, records = raw_result
    if hook_error is not None:
        return _hook_failure_run(
            request, context, result.verdict, raw_artifact, records, hook_artifact, hook_error
        )
    return _finish_run(
        context, result.verdict, raw_artifact, records, hook_artifact, pre_sim=result.pre_sim
    )


def _hook_failure_run(
    request: CoverageCollectionRequest,
    context: _RunContext,
    verdict: SimulationVerdict,
    raw_artifact: CoverageArtifact | None,
    records: tuple[_NativeEntry, ...],
    hook_artifact: CoverageArtifact | None,
    error: _HookEvidenceError,
    *,
    raw_failure: ArtifactFailure | None = None,
) -> _CollectedRun:
    return _run_failure(
        request,
        context,
        verdict,
        code=error.code,
        message=str(error),
        artifact=raw_artifact,
        records=records,
        hook_artifact=hook_artifact,
        pointer="hook_evidence",
        raw_failure=raw_failure,
    )


def _collected_infrastructure_failure(
    request: CoverageCollectionRequest, context: _RunContext, result: SimulationRunResult
) -> _CollectedRun:
    failed = _run_failure(
        request,
        context,
        result.verdict,
        code="COV_INFRASTRUCTURE_ERROR",
        message=result.output or "coverage Simulation infrastructure failed",
        pointer="execution",
        attributes=MappingProxyType(
            {
                **_pre_sim_attributes(result.pre_sim),
                "termination": result.termination,
                "failure_kind": result.failure_kind or "infrastructure",
                "error_tail": result.output,
                **(
                    {"simulator_returncode": result.simulator_returncode}
                    if result.simulator_returncode is not None
                    else {}
                ),
            }
        ),
    )
    return replace(failed, infrastructure_error=True, infrastructure_detail=result.output)


def _collected_simulation_abort(
    request: CoverageCollectionRequest, context: _RunContext, result: SimulationRunResult
) -> _CollectedRun:
    """Retain a design-caused abort without treating it as collector evidence."""
    return _run_failure(
        request,
        context,
        result.verdict,
        code="COV_SIMULATION_ABORTED",
        message=result.output or "coverage Simulation aborted",
        pointer="execution",
        attributes=MappingProxyType(
            {
                **_pre_sim_attributes(result.pre_sim),
                "termination": result.termination,
                "failure_kind": result.failure_kind,
                "error_tail": result.output,
                **(
                    {"simulator_returncode": result.simulator_returncode}
                    if result.simulator_returncode is not None
                    else {}
                ),
            }
        ),
    )


def _pre_sim_attributes(evidence: PreSimEvidence | None) -> Mapping[str, FrozenJson]:
    if evidence is None:
        return MappingProxyType({})
    return MappingProxyType(
        {
            "pre_sim": {
                "commands": evidence.commands,
                "test_names": evidence.test_names,
                "status": evidence.status,
                "elapsed_s": evidence.elapsed_s,
                "detail": evidence.detail,
                "command_count": len(evidence.commands),
                "returncode": evidence.returncode,
                "stdout_tail": evidence.stdout_tail,
                "stderr_tail": evidence.stderr_tail,
            }
        }
    )


def _pre_sim_failure(
    request: CoverageCollectionRequest, context: _RunContext, result: SimulationRunResult
) -> _CollectedRun:
    evidence = result.pre_sim
    assert evidence is not None
    message = pre_sim_failure_message(evidence.status, evidence.detail)
    failed = _run_failure(
        request,
        context,
        "elab_error",
        code="COV_PRE_SIM_FAILED",
        message=message,
        pointer="pre_sim",
        attributes=_pre_sim_attributes(evidence),
    )
    return replace(
        failed, infrastructure_error=result.infrastructure_error, infrastructure_detail=message
    )


def _prepare_run(
    request: CoverageCollectionRequest, index: int, selected: SelectedCoverageRun
) -> _RunContext:
    run_id = _run_id(index, selected)
    stem = _run_stem(index, selected)
    raw_path = request.artifact_root / "native" / "raw" / f"{stem}.dat"
    hook_path = (
        request.artifact_root / "hooks" / f"{stem}.json"
        if not request.reset_included or request.target.harness == "custom_main"
        else None
    )
    return _RunContext(
        run_id,
        index,
        selected,
        raw_path,
        snapshot_artifact(raw_path),
        hook_path,
        snapshot_artifact(hook_path) if hook_path is not None else None,
    )


def _run_request(request: CoverageCollectionRequest, context: _RunContext) -> SimulationRunRequest:
    custom_main = request.target.harness == "custom_main"
    suffix = () if custom_main else (f"+verilator+coverage+file+{context.raw_path}",)
    environment = {"BOOLEY_COVERAGE_FILE": str(context.raw_path)} if custom_main else {}
    environment["BOOLEY_COVERAGE_RUN_ID"] = context.run_id
    if context.hook_path is not None:
        environment["BOOLEY_COVERAGE_HOOK_EVIDENCE"] = str(context.hook_path)
    return SimulationRunRequest(
        request.target,
        context.test,
        context.run_id,
        context.raw_path,
        context.hook_path,
        request.trace,
        suffix,
        MappingProxyType(environment),
    )


def _check_raw_freshness(
    request: CoverageCollectionRequest, context: _RunContext
) -> ArtifactFailure | None:
    try:
        validate_fresh_artifact(
            context.raw_path, roots=(request.artifact_root,), before=context.raw_before
        )
    except ArtifactFreshnessError as exc:
        return exc.cause
    return None


def _read_raw_artifact(
    request: CoverageCollectionRequest,
    context: _RunContext,
    verdict: SimulationVerdict,
    *,
    raw_failure: ArtifactFailure | None = None,
) -> tuple[CoverageArtifact, tuple[_NativeEntry, ...]] | _CollectedRun:
    failure = _check_raw_freshness(request, context) if raw_failure is None else raw_failure
    if failure is not None:
        code, message, state = _raw_failure(context.test.run_name, failure)
        return _run_failure(
            request, context, verdict, code=code, message=message, state=state, raw_failure=failure
        )
    try:
        records = _parse_native(context.raw_path)
    except _NativeFormatError:
        return _run_failure(
            request,
            context,
            verdict,
            code="COV_NATIVE_FORMAT_INCOMPATIBLE",
            message=f"Test {context.test.run_name!r} produced an incompatible native database.",
            state="incompatible",
        )
    except _NativeEntryError:
        return _run_failure(
            request,
            context,
            verdict,
            code="COV_RAW_NOT_QUERYABLE",
            message=f"Test {context.test.run_name!r} produced an unqueryable native database.",
            state="unqueryable",
        )
    artifact = _artifact(
        context.raw_path,
        request.artifact_root,
        artifact_id=f"artifact:raw:{context.index:03d}",
        kind="raw_native",
        run_id=context.run_id,
    )
    return artifact, records


def _raw_failure(test: str, cause: ArtifactFailure) -> tuple[str, str, str | None]:
    """Map a validator cause to the finding code, message, and retained artifact state."""
    match cause:
        case ArtifactFailure.MISSING:
            return (
                "COV_RAW_FILE_MISSING",
                f"Test {test!r} produced no native coverage database.",
                None,
            )
        case ArtifactFailure.STALE:
            return (
                "COV_RAW_FILE_STALE",
                f"Test {test!r} did not freshly write its native database.",
                "stale",
            )
        case ArtifactFailure.OUTSIDE_ROOTS:
            detail = "escapes the coverage artifact root"
        case ArtifactFailure.NOT_REGULAR_FILE:
            detail = "is not a regular file"
    # Unsafe files are never read or hashed, so no artifact is retained.
    return "COV_RAW_FILE_UNSAFE", f"Test {test!r} native coverage database {detail}.", None


def _finish_run(
    context: _RunContext,
    verdict: SimulationVerdict,
    raw_artifact: CoverageArtifact,
    records: tuple[_NativeEntry, ...],
    hook_artifact: CoverageArtifact | None,
    *,
    pre_sim: PreSimEvidence | None = None,
) -> _CollectedRun:
    return _CollectedRun(
        run=_coverage_run(
            context.index,
            context.test,
            verdict,
            "included",
            raw_artifact.id,
            _pre_sim_attributes(pre_sim),
        ),
        artifact=raw_artifact,
        records=records,
        hook_artifact=hook_artifact,
    )


def _run_failure(
    request: CoverageCollectionRequest,
    context: _RunContext,
    verdict: SimulationVerdict,
    *,
    code: str,
    message: str,
    state: str | None = None,
    artifact: CoverageArtifact | None = None,
    records: tuple[_NativeEntry, ...] = (),
    hook_artifact: CoverageArtifact | None = None,
    pointer: str = "raw_artifact",
    attributes: Mapping[str, FrozenJson] | None = None,
    raw_failure: ArtifactFailure | None = None,
) -> _CollectedRun:
    artifact_id = f"artifact:raw:{context.index:03d}" if state else None
    if state is not None:
        artifact = _artifact(
            context.raw_path,
            request.artifact_root,
            artifact_id=artifact_id or "",
            kind="raw_native",
            run_id=context.run_id,
            state=state,
        )
    run = _coverage_run(
        context.index,
        context.test,
        verdict,
        "collector_error",
        artifact.id if artifact is not None else None,
        attributes or MappingProxyType({}),
    )
    finding = CoverageFinding("error", code, f"/tests/runs/{context.index - 1}/{pointer}", message)
    return _CollectedRun(
        run, artifact, records, (finding,), hook_artifact, raw_failure=raw_failure
    )


def _hook_error_precedes(hook_error: _HookEvidenceError, raw_failure: _CollectedRun) -> bool:
    """Whether the hook error, not the raw-database failure, is the run's diagnostic.

    A missing or stale database is explained by a hook that did not run correctly; an unsafe,
    incompatible, or unreadable one exists and is wrong for a reason no hook call explains.
    """
    if hook_error.code == "COV_WRITE_HOOK_FAILED":
        return True
    return raw_failure.findings[0].code in {"COV_RAW_FILE_MISSING", "COV_RAW_FILE_STALE"}


def _load_hook_evidence(
    request: CoverageCollectionRequest, context: _RunContext
) -> tuple[CoverageArtifact | None, _HookEvidenceError | None]:
    if context.hook_path is None:
        return None, None
    try:
        validate_fresh_artifact(
            context.hook_path, roots=(request.artifact_root,), before=context.hook_before
        )
    except ArtifactValidationError:
        # No hook wrote evidence, so the first required hook is the one that did not run.
        stem = "WRITE" if request.reset_included else "WINDOW"
        hook = "write" if request.reset_included else "start"
        return None, _HookEvidenceError(
            f"COV_{stem}_HOOK_MISSING", f"Coverage {hook} hook produced no fresh evidence."
        )
    artifact = _artifact(
        context.hook_path,
        request.artifact_root,
        artifact_id=f"artifact:hook:{context.index:03d}",
        kind="coverage_hook_evidence",
        run_id=context.run_id,
    )
    try:
        document = _read_hook_document(context.hook_path, context.run_id)
        _validate_hook_events(
            document["events"],
            require_start=not request.reset_included,
            require_write=request.target.harness == "custom_main",
        )
    except _HookEvidenceError as exc:
        return artifact, exc
    return artifact, None


def _read_hook_document(path: Path, run_id: str) -> dict[str, object]:
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError, UnicodeError) as exc:
        raise _HookEvidenceError(
            "COV_WINDOW_HOOK_INVALID", "Coverage hook evidence was not valid JSON."
        ) from exc
    if not isinstance(document, dict) or document.get("$schema") != "booley.coverage-hook/v1":
        raise _HookEvidenceError(
            "COV_WINDOW_HOOK_INVALID", "Coverage hook evidence has an invalid schema."
        )
    events = document.get("events")
    if document.get("run_id") != run_id or not isinstance(events, list):
        raise _HookEvidenceError(
            "COV_WINDOW_HOOK_INVALID", "Coverage hook evidence does not identify its run."
        )
    return document


def _validate_hook_events(events: object, require_start: bool, require_write: bool) -> None:
    assert isinstance(events, list)
    starts = _hook_events(events, "start")
    writes = _hook_events(events, "write")
    if (
        require_start
        and require_write
        and starts
        and writes
        and starts[0].get("success") is True
        and writes[0].get("success") is True
    ):
        _require_hook_order(_valid_hook_sequence(starts[0]), _valid_hook_sequence(writes[0]))
    start_sequence = _require_hook(starts, "WINDOW") if require_start else None
    write_sequence = _require_hook(writes, "WRITE") if require_write else None
    _require_hook_order(start_sequence, write_sequence)


def _require_hook_order(start_sequence: int | None, write_sequence: int | None) -> None:
    if (
        start_sequence is not None
        and write_sequence is not None
        and start_sequence >= write_sequence
    ):
        raise _HookEvidenceError(
            "COV_CUSTOM_MAIN_HOOK_OUT_OF_ORDER",
            "Custom-main start_hook must run before write_hook.",
        )


def _valid_hook_sequence(event: Mapping[str, object]) -> int | None:
    return as_positive_int(event.get("sequence"), 0) or None


def _hook_events(events: list[object], name: str) -> list[dict[str, object]]:
    return [event for event in events if isinstance(event, dict) and event.get("hook") == name]


def _require_hook(events: list[dict[str, object]], code_stem: str) -> int:
    if len(events) > 1:
        raise _HookEvidenceError(
            f"COV_{code_stem}_HOOK_DUPLICATE",
            f"Coverage {code_stem.lower()} hook ran more than once.",
        )
    if not events:
        raise _HookEvidenceError(
            f"COV_{code_stem}_HOOK_MISSING", f"Coverage {code_stem.lower()} hook did not run."
        )
    if events[0].get("success") is not True:
        raise _HookEvidenceError(
            f"COV_{code_stem}_HOOK_FAILED",
            f"Coverage {code_stem.lower()} hook did not complete successfully.",
        )
    sequence = as_positive_int(events[0].get("sequence"), 0)
    if not sequence:
        raise _HookEvidenceError(
            "COV_WINDOW_HOOK_INVALID", "Coverage hook evidence has an invalid event sequence."
        )
    return sequence


def _subject(metric: str, attributes: Mapping[str, str]) -> Mapping[str, str]:
    labels = {
        "line": "basic_block",
        "branch": "outcome",
        "expression": "outcome",
        "toggle": "signal_bit_direction",
        "cover_property": "cover_property",
        "fsm": "native_fsm",
        "covergroup": "native_covergroup",
    }
    return MappingProxyType({labels[metric]: attributes.get("o", "")})


def _point_for_record(
    record: _NativeEntry,
    source: CoverageSource,
    hits_by_run: Mapping[str, int],
    *,
    native_key: str,
) -> CoveragePoint:
    record_type = record.attributes.get("t", "")
    metric = _RECORD_METRICS[record_type]
    line = int(record.attributes.get("l", "0"))
    column = int(record.attributes.get("n", "0"))
    location: dict[str, FrozenJson] = {
        "source": source.path,
        "start": {"line": line, "column": column},
        "end": {"line": line, "column": column},
    }
    subject = dict(_subject(metric, record.attributes))
    collector = {"record_type": record_type, "native_key": native_key}
    identity_document: dict[str, object] = {
        "metric": metric,
        "location": location,
        "hierarchy": record.attributes.get("h", ""),
        "subject": subject,
        "collector": collector,
    }
    return CoveragePoint(
        id=encode_coverage_point_id(identity_document),
        identity=CoveragePointIdentity(
            metric=metric,
            location=MappingProxyType(location),
            hierarchy=str(identity_document["hierarchy"]),
            subject=MappingProxyType(subject),
            collector=MappingProxyType(collector),
        ),
        hits_by_run=MappingProxyType(dict(sorted(hits_by_run.items()))),
        disposition=MappingProxyType(
            {
                "kind": (
                    "eligible"
                    if source.kind == "rtl" and metric in _SCORED_METRICS
                    else "unscored"
                )
            }
        ),
    )


def _canonical_native_key(identity: str, source: CoverageSource) -> str:
    """Replace the file attribute with the Project path for export-qualified headers."""
    if not source.export_qualified:
        return identity
    return "\x01".join(
        f"f\x02{source.path}" if part.startswith("f\x02") else part
        for part in identity.split("\x01")
    )


def _normalize_points(
    request: CoverageCollectionRequest, collected: tuple[_CollectedRun, ...]
) -> tuple[CoveragePoint, ...]:
    matcher = _SourceMatcher(request.target.sources)
    incidence: dict[str, dict[str, int]] = {}
    entries: dict[str, tuple[_NativeEntry, CoverageSource]] = {}
    for item in collected:
        for record in item.records:
            if record.attributes.get("t") not in _RECORD_METRICS:
                continue
            source = matcher.match(record.attributes.get("f", ""))
            key = _canonical_native_key(record.identity, source)
            entries[key] = (record, source)
            if record.hits > 0:
                run_hits = incidence.setdefault(key, {})
                run_hits[item.run.id] = run_hits.get(item.run.id, 0) + record.hits
    points = [
        _point_for_record(record, source, incidence.get(key, {}), native_key=key)
        for key, (record, source) in entries.items()
    ]
    return tuple(sorted(points, key=lambda point: (point.identity.metric, point.id)))


def _normalize_native_path(path: str) -> str:
    """Normalize a Verilator or declared source path to a comparable POSIX spelling."""
    return posixpath.normpath(path.replace("\\", "/")) if path else ""


def _unique_source(candidates: list[CoverageSource]) -> CoverageSource | None:
    keys = {(s.path, s.kind, s.export_qualified) for s in candidates}
    return candidates[0] if len(keys) == 1 else None


def _resolve_tier(
    normalized: str,
    exact: Mapping[str, list[CoverageSource]],
    suffixes: tuple[tuple[str, CoverageSource], ...],
) -> tuple[bool, CoverageSource | None]:
    if normalized in exact:
        return True, _unique_source(exact[normalized])
    matches = [source for suffix, source in suffixes if normalized.endswith(suffix)]
    if not matches:
        return False, None
    return True, _unique_source(matches)


def _index_sources(
    sources: tuple[CoverageSource, ...], *, export_qualified: bool
) -> tuple[dict[str, list[CoverageSource]], tuple[tuple[str, CoverageSource], ...]]:
    exact: dict[str, list[CoverageSource]] = {}
    suffixes: list[tuple[str, CoverageSource]] = []
    for source in sources:
        if source.export_qualified is not export_qualified:
            continue
        normalized = _normalize_native_path(source.native_path)
        if not normalized:
            continue
        exact.setdefault(normalized, []).append(source)
        suffixes.append((f"/{normalized.lstrip('/')}", source))
    return exact, tuple(suffixes)


class _SourceMatcher:
    """Two-tier, ambiguity-safe matcher from Verilator filenames to resolved Target inputs."""

    def __init__(self, sources: tuple[CoverageSource, ...]) -> None:
        self._export_exact, self._export_suffixes = _index_sources(sources, export_qualified=True)
        self._bare_exact, self._bare_suffixes = _index_sources(sources, export_qualified=False)
        self._cache: dict[str, CoverageSource] = {}

    def match(self, native_path: str) -> CoverageSource:
        cached = self._cache.get(native_path)
        if cached is not None:
            return cached
        normalized = _normalize_native_path(native_path)
        matched: CoverageSource | None = None
        if normalized:
            handled, matched = _resolve_tier(normalized, self._export_exact, self._export_suffixes)
            if not handled:
                _, matched = _resolve_tier(normalized, self._bare_exact, self._bare_suffixes)
        result = (
            matched
            if matched is not None
            else CoverageSource(native_path=native_path, path=native_path, kind="foreign")
        )
        self._cache[native_path] = result
        return result


def _capabilities_and_findings(
    collected: tuple[_CollectedRun, ...],
) -> tuple[tuple[CoverageCapability, ...], tuple[CoverageFinding, ...]]:
    record_types = {
        record.attributes.get("t", "") for item in collected for record in item.records
    }
    capabilities: list[CoverageCapability] = []
    findings: list[CoverageFinding] = []
    for record_type in sorted(set(_RECORD_METRICS) | record_types):
        record_class = _RECORD_METRICS.get(record_type, f"native:{record_type}")
        capabilities.append(
            CoverageCapability(
                record_class=record_class,
                status="reported" if record_type in record_types else "absent",
                attributes=MappingProxyType(
                    {
                        "native_record_type": record_type,
                        "collection": "supported"
                        if record_type in _RECORD_METRICS
                        else "unsupported",
                        "scoring": "scored_v1" if record_class in _SCORED_METRICS else "unscored",
                    }
                ),
            )
        )
    return tuple(capabilities), tuple(findings)


def _merge(
    request: CoverageCollectionRequest,
    execution: SimulationExecutionPort,
    collected: tuple[_CollectedRun, ...],
) -> tuple[CoverageArtifact, tuple[_NativeEntry, ...]]:
    merged_path = request.artifact_root / "native" / "merged" / "coverage.dat"
    before = snapshot_artifact(merged_path)
    raw_paths = tuple(
        request.artifact_root / item.artifact.path
        for item in collected
        if item.artifact is not None
    )
    command = SimulationCommandRequest(
        argv=(
            "verilator_coverage",
            "--write",
            str(merged_path),
            *(str(path) for path in raw_paths),
        ),
        cwd=request.artifact_root,
        output_path=merged_path,
    )
    result = execution.command(command)
    if result.returncode != 0:
        kill = (
            oom_kill_reason(host=result.host_oom_kill, context=result.oom_context)
            if result.oom_killed
            else ""
        )
        message = (
            f"{kill}\nVerilator native merge failed." if kill else "Verilator native merge failed."
        )
        raise _MergeError("COV_NATIVE_MERGE_FAILED", message)
    _validate_merged_freshness(request, merged_path, before)
    try:
        records = _parse_native(merged_path)
    except (_NativeFormatError, _NativeEntryError):
        raise _MergeError(
            "COV_NATIVE_MERGE_NOT_QUERYABLE",
            "Verilator native merge output was not queryable.",
            artifact=_merged_artifact(request, merged_path, state="unqueryable"),
        ) from None
    return _merged_artifact(request, merged_path), records


def _validate_merged_freshness(
    request: CoverageCollectionRequest, path: Path, before: ArtifactStamp | None
) -> None:
    try:
        validate_fresh_artifact(path, roots=(request.artifact_root,), before=before)
    except ArtifactFreshnessError as exc:
        match exc.cause:
            case ArtifactFailure.MISSING:
                raise _MergeError(
                    "COV_NATIVE_MERGE_MISSING",
                    "Verilator native merge produced no output database.",
                ) from None
            case ArtifactFailure.STALE:
                raise _MergeError(
                    "COV_NATIVE_MERGE_STALE",
                    "Verilator native merge output was not freshly written.",
                    artifact=_merged_artifact(request, path, state="stale"),
                ) from None
            case ArtifactFailure.OUTSIDE_ROOTS:
                detail = "escapes the coverage artifact root"
            case ArtifactFailure.NOT_REGULAR_FILE:
                detail = "is not a regular file"
        # Unsafe output is never read or hashed, so no merged artifact is retained.
        raise _MergeError(
            "COV_NATIVE_MERGE_UNSAFE", f"Verilator native merge output {detail}."
        ) from None


def _merged_artifact(
    request: CoverageCollectionRequest, path: Path, *, state: str = "fresh_queryable"
) -> CoverageArtifact:
    return _artifact(
        path,
        request.artifact_root,
        artifact_id="artifact:merged",
        kind="merged_native",
        run_id=None,
        state=state,
    )


def _record_totals(records: tuple[_NativeEntry, ...]) -> dict[str, int]:
    totals: dict[str, int] = {}
    for record in records:
        totals[record.identity] = totals.get(record.identity, 0) + record.hits
    return totals


def _result_artifacts(collected: tuple[_CollectedRun, ...]) -> tuple[CoverageArtifact, ...]:
    artifacts: list[CoverageArtifact] = []
    for item in collected:
        if item.artifact is not None:
            artifacts.append(item.artifact)
        if item.hook_artifact is not None:
            artifacts.append(item.hook_artifact)
    return tuple(artifacts)


def _window_evidence(
    request: CoverageCollectionRequest, collected: tuple[_CollectedRun, ...]
) -> CoverageWindowEvidence:
    return CoverageWindowEvidence(
        mode="whole_run" if request.reset_included else "post_reset",
        hook_artifacts=tuple(
            item.hook_artifact.id for item in collected if item.hook_artifact is not None
        ),
    )


_HOOKS_IN_CORE = "flow_options.booley.coverage.custom_main_hooks in the Target's .core"


def coverage_request_finding(request: CoverageCollectionRequest) -> CoverageFinding | None:
    """Validate Target-owned hook declarations without executing or allocating paths."""
    target = request.target
    hooks = target.custom_main_hooks
    unknown = sorted(set(hooks) - {"start_hook", "write_hook"})
    if target.harness != "custom_main":
        if not hooks:
            return None
        code = "COV_CUSTOM_MAIN_HOOK_FORBIDDEN"
        message = (
            f"{_HOOKS_IN_CORE} is allowed only for a custom-main Target "
            "(one with its own C or C++ main); remove it."
        )
    elif len(set(hooks)) != len(hooks):
        code = "COV_CUSTOM_MAIN_HOOK_DUPLICATE"
        message = (
            f"{_HOOKS_IN_CORE} lists a hook more than once; "
            "list start_hook and write_hook at most once each."
        )
    elif unknown:
        code = "COV_CUSTOM_MAIN_HOOK_UNKNOWN"
        message = (
            f"{_HOOKS_IN_CORE} lists unknown hook(s) {unknown!r}; "
            "the hooks are start_hook and write_hook."
        )
    elif "write_hook" not in hooks:
        code = "COV_CUSTOM_MAIN_WRITE_HOOK_REQUIRED"
        message = (
            f"a custom main must declare write_hook in {_HOOKS_IN_CORE} "
            "and call booley_coverage_write() once on every normal exit path."
        )
    elif not request.reset_included and "start_hook" not in hooks:
        code = "COV_CUSTOM_MAIN_START_HOOK_REQUIRED"
        message = (
            "with reset_included: false, a custom main must also declare start_hook in "
            f"{_HOOKS_IN_CORE} and call booley_coverage_start() once after reset, "
            "before booley_coverage_write()."
        )
    elif request.reset_included and "start_hook" in hooks:
        code = "COV_CUSTOM_MAIN_START_HOOK_UNNECESSARY"
        message = (
            f"start_hook in {_HOOKS_IN_CORE} is invalid while "
            "reset activity is included (reset_included is true or unset); remove start_hook, "
            "or set reset_included: false and call booley_coverage_start() after reset."
        )
    else:
        return None
    return CoverageFinding(
        "error", code, "/target/custom_main_hooks", f"{target.selector}: {message}"
    )


def _preflight_error_result(
    request: CoverageCollectionRequest, build: CoverageBuildEvidence, finding: CoverageFinding
) -> CoverageCollectionResult:
    return CoverageCollectionResult(
        status="collector_error",
        build=build,
        runs=(),
        artifacts=(),
        points=(),
        capabilities=(),
        findings=(finding,),
        merge=NativeMergeEvidence("not_run"),
        native_format=NativeFormatEvidence("verilator-coverage", "unknown"),
        coverage_window=_window_evidence(request, ()),
        collector=PINNED_VERILATOR,
    )


_WARNING_EXIT_RE = re.compile(r"^%Error:\s*Exiting due to \d+ warning\(s\)(?=\s|$)", re.MULTILINE)
_ERROR_EXIT_RE = re.compile(
    r"^%Error:\s*Exiting due to \d+ error\(s\)(?:,\s*\d+ warning\(s\))?(?=\s|$)"
)
_WARNING_RULE_RE = re.compile(r"^%Warning-(?P<rule>[A-Z0-9_]+):", re.MULTILINE)
_WARNING_URL_RULE_RE = re.compile(r"verilator\.org/warn/(?P<rule>[A-Z0-9_]+)\b")
_WARNING_PRAGMA_RULE_RE = re.compile(r"verilator lint_off (?P<rule>[A-Z0-9_]+)\b")
_WERROR_UNOPTFLAT_RE = re.compile(r"^%Error-UNOPTFLAT:", re.MULTILINE)


def _extract_warning_rules(output: str) -> tuple[str, ...]:
    for pattern in (_WARNING_RULE_RE, _WARNING_URL_RULE_RE, _WARNING_PRAGMA_RULE_RE):
        rules = list(dict.fromkeys(match.group("rule") for match in pattern.finditer(output)))
        if rules:
            return tuple(rules[:3])
    return ()


def _is_werror_unoptflat_only(output: str) -> bool:
    if not _WERROR_UNOPTFLAT_RE.search(output):
        return False
    return all(
        line.startswith(("%Error-UNOPTFLAT:", "%Error: Command Failed"))
        or _WARNING_EXIT_RE.match(line) is not None
        or _ERROR_EXIT_RE.match(line) is not None
        for raw in output.splitlines()
        if (line := raw.lstrip()).startswith("%Error")
    )


def coverage_build_warning_hint(output: str) -> str | None:
    """Return an actionable hint when Verilator failed due to instrumentation warnings."""
    if not output:
        return None
    warning_exit = bool(_WARNING_EXIT_RE.search(output))
    werror_unoptflat = not warning_exit and _is_werror_unoptflat_only(output)
    if not warning_exit and not werror_unoptflat:
        return None
    if werror_unoptflat:
        rules = tuple(dict.fromkeys(("UNOPTFLAT", *_extract_warning_rules(output))))[:3]
    else:
        rules = _extract_warning_rules(output)
    if rules:
        names = ", ".join(rules)
        flags = " ".join(f"-Wno-{rule}" for rule in rules)
        return (
            f"Hint: coverage instrumentation can trigger Verilator warnings ({names}) "
            "that do not appear in uninstrumented builds, and Verilator treats warnings "
            f"as errors by default. Add {flags} (or -Wno-fatal) to "
            "flow_options.verilator_options in the Target's .core file, or resolve the "
            "warning in RTL."
        )
    return (
        "Hint: coverage instrumentation can trigger Verilator warnings that do not appear "
        "in uninstrumented builds, and Verilator treats warnings as errors by default. "
        "Inspect the warning rule and add -Wno-<RULE> (or -Wno-fatal) to "
        "flow_options.verilator_options in the Target's .core file, or resolve the "
        "warning in RTL."
    )


def _build_error_result(
    request: CoverageCollectionRequest,
    build: CoverageBuildEvidence,
    output: str,
    *,
    output_is_tail: bool = False,
    warning_hint: str | None = None,
) -> CoverageCollectionResult:
    runs = tuple(
        _coverage_run(
            index,
            selected,
            "elab_error",
            "collector_error",
            None,
            MappingProxyType({"execution": "blocked_by_build"}),
        )
        for index, selected in enumerate(request.selected_tests, start=1)
    )
    hint = warning_hint or coverage_build_warning_hint(output)
    tail = output if output_is_tail else output.strip()[-1000:]
    prefix = "Verilator rejected or could not build the coverage-instrumented model."
    if hint is None:
        message = f"{prefix} {tail}"
    else:
        message = f"{prefix}\n{hint}\n{tail}" if tail else f"{prefix}\n{hint}"
    finding = CoverageFinding("error", "COV_COVERAGE_BUILD_FAILED", "/build", message)
    return CoverageCollectionResult(
        status="collector_error",
        build=build,
        runs=runs,
        artifacts=(),
        points=(),
        capabilities=(),
        findings=(finding,),
        merge=NativeMergeEvidence("not_run"),
        native_format=NativeFormatEvidence("verilator-coverage", "unknown"),
        coverage_window=_window_evidence(request, ()),
        collector=PINNED_VERILATOR,
    )


def _unknown_records(collected: tuple[_CollectedRun, ...]) -> tuple[Mapping[str, FrozenJson], ...]:
    return tuple(
        MappingProxyType(
            {
                "raw_artifact": item.run.raw_artifact,
                "record_ordinal": ordinal,
                "native_type": record.attributes.get("t", ""),
                "state": "unknown_retained",
                "native_key": record.identity,
                "hits": record.hits,
            }
        )
        for item in collected
        for ordinal, record in enumerate(item.records, start=1)
        if record.attributes.get("t", "") not in _RECORD_METRICS
    )


def _unknown_findings(collected: tuple[_CollectedRun, ...]) -> tuple[CoverageFinding, ...]:
    return tuple(
        CoverageFinding(
            "warning",
            "COV_NATIVE_RECORD_UNKNOWN",
            f"/normalization/unrecognized_records/{index}",
            "Unknown native counter entry retained losslessly without V1 scoring.",
        )
        for index, _record in enumerate(_unknown_records(collected))
    )


def _native_source_presence(
    request: CoverageCollectionRequest, collected: tuple[_CollectedRun, ...]
) -> tuple[str, ...]:
    """Source paths named by any native record, before metric filtering."""
    matcher = _SourceMatcher(request.target.sources)
    return tuple(
        sorted(
            {
                matcher.match(record.attributes.get("f", "")).path
                for item in collected
                for record in item.records
            }
        )
    )


def _result(
    request: CoverageCollectionRequest,
    build: CoverageBuildEvidence,
    collected: tuple[_CollectedRun, ...],
    *,
    status: CoverageCollectionStatus,
    capabilities: tuple[CoverageCapability, ...] = (),
    findings: tuple[CoverageFinding, ...] = (),
    merge: NativeMergeEvidence,
    compatibility: Literal["compatible", "incompatible", "unknown"],
    extra_artifacts: tuple[CoverageArtifact, ...] = (),
) -> CoverageCollectionResult:
    return CoverageCollectionResult(
        native_sources=_native_source_presence(request, collected),
        status=status,
        build=build,
        runs=tuple(item.run for item in collected),
        artifacts=(*_result_artifacts(collected), *extra_artifacts),
        points=() if compatibility == "incompatible" else _normalize_points(request, collected),
        capabilities=capabilities,
        findings=(*findings, *_unknown_findings(collected)),
        merge=merge,
        native_format=NativeFormatEvidence("verilator-coverage", compatibility),
        coverage_window=_window_evidence(request, collected),
        collector=PINNED_VERILATOR,
        unrecognized_records=_unknown_records(collected),
    )


def build_collection(
    request: CoverageCollectionRequest, execution: SimulationExecutionPort
) -> tuple[CoverageBuildEvidence, CoverageCollectionResult | None]:
    """Build the instrumented simulator; the failed collection when no run may start."""
    variant = SimulationBuildVariant(trace=request.trace, coverage=True)
    build = CoverageBuildEvidence(variant, VERILATOR_COVERAGE_INSTRUMENTATION)
    request_finding = coverage_request_finding(request)
    if request_finding is not None:
        return build, _preflight_error_result(request, build, request_finding)
    try:
        build_result = execution.build(
            SimulationBuildRequest(request.target, variant, VERILATOR_COVERAGE_INSTRUMENTATION)
        )
    except OSError as exc:
        return build, _infrastructure_failure(request, build, (), str(exc))
    if build_result.infrastructure_error:
        return build, _infrastructure_failure(request, build, (), build_result.output)
    if not build_result.success:
        return build, _build_error_result(
            request,
            build,
            build_result.output,
            output_is_tail=build_result.output_is_tail,
            warning_hint=build_result.warning_hint,
        )
    if build_result.collector != PINNED_VERILATOR:
        finding = CoverageFinding(
            "error",
            "COV_VERILATOR_IDENTITY_MISMATCH",
            "/collector/version",
            "Coverage collection requires the exact pinned stable Verilator identity.",
        )
        return build, _infrastructure_failure(
            request, build, (), finding.message, code=finding.code
        )
    return build, None


def _merge_collection(
    request: CoverageCollectionRequest,
    execution: SimulationExecutionPort,
    build: CoverageBuildEvidence,
    collected: tuple[_CollectedRun, ...],
) -> CoverageCollectionResult:
    capabilities, normalization_findings = _capabilities_and_findings(collected)
    normalization_findings = (
        *(finding for item in collected for finding in item.findings),
        *normalization_findings,
    )
    try:
        merged_artifact, merged_records = _merge(request, execution, collected)
    except _MergeError as exc:
        finding = CoverageFinding("error", exc.code, "/collection/merge", str(exc))
        extra = (exc.artifact,) if exc.artifact is not None else ()
        return _result(
            request,
            build,
            collected,
            status="collector_error",
            capabilities=capabilities,
            findings=(*normalization_findings, finding),
            merge=NativeMergeEvidence("failed"),
            compatibility="compatible",
            extra_artifacts=extra,
        )
    if not _merge_is_equivalent(collected, merged_records):
        return _merge_mismatch_result(
            request, build, collected, capabilities, normalization_findings, merged_artifact
        )
    return _result(
        request,
        build,
        collected,
        status="complete",
        capabilities=capabilities,
        findings=normalization_findings,
        merge=NativeMergeEvidence("equivalent", merged_artifact.id),
        compatibility="compatible",
        extra_artifacts=(merged_artifact,),
    )


def _merge_is_equivalent(
    collected: tuple[_CollectedRun, ...], merged: tuple[_NativeEntry, ...]
) -> bool:
    raw = tuple(record for item in collected for record in item.records)
    return _record_totals(raw) == _record_totals(merged)


def _merge_mismatch_result(
    request: CoverageCollectionRequest,
    build: CoverageBuildEvidence,
    collected: tuple[_CollectedRun, ...],
    capabilities: tuple[CoverageCapability, ...],
    findings: tuple[CoverageFinding, ...],
    artifact: CoverageArtifact,
) -> CoverageCollectionResult:
    mismatch = CoverageFinding(
        "error",
        "COV_NATIVE_MERGE_MISMATCH",
        "/collection/merge",
        "Native merge disagrees with independently normalized per-run counts.",
    )
    return _result(
        request,
        build,
        collected,
        status="collector_error",
        capabilities=capabilities,
        findings=(*findings, mismatch),
        merge=NativeMergeEvidence("mismatch", artifact.id),
        compatibility="compatible",
        extra_artifacts=(artifact,),
    )


def collect(
    request: CoverageCollectionRequest, execution: SimulationExecutionPort
) -> CoverageCollectionResult:
    """Collect and normalize one Verilator-native database per selected test."""
    build, failure = build_collection(request, execution)
    if failure is not None:
        return failure
    completed: list[_CollectedRun] = []
    try:
        for index, selected in enumerate(request.selected_tests, start=1):
            collected = _collect_one_run(request, execution, index, selected)
            completed.append(collected)
            if collected.infrastructure_error:
                return _infrastructure_failure(
                    request,
                    build,
                    tuple(completed),
                    collected.infrastructure_detail,
                    code=collected.findings[0].code,
                )
        return _finish_collection(request, execution, build, tuple(completed))
    except OSError as exc:
        return _infrastructure_failure(request, build, tuple(completed), str(exc))


def _finish_collection(request, execution, build, collected) -> CoverageCollectionResult:
    findings = tuple(finding for item in collected for finding in item.findings)
    if any(finding.severity not in {"warning", "info"} for finding in findings):
        capabilities, capability_findings = _capabilities_and_findings(collected)
        compatibility = (
            "incompatible"
            if any(item.code == "COV_NATIVE_FORMAT_INCOMPATIBLE" for item in findings)
            else "unknown"
        )
        return _result(
            request,
            build,
            collected,
            status="collector_error",
            findings=(*findings, *capability_findings),
            capabilities=capabilities,
            merge=NativeMergeEvidence("not_run"),
            compatibility=compatibility,
        )
    with judged_commands_failing_on_error() as commands:
        result = _merge_collection(request, execution, build, collected)
        commands.judge(result.merge.status == "equivalent")
    return result


@dataclass(frozen=True)
class CollectedTestRun:
    """What one Test Run's process left for its Coverage Record."""

    run: CoverageRun
    artifact: CoverageArtifact | None
    findings: tuple[CoverageFinding, ...]
    infrastructure_error: bool
    hook_artifact: CoverageArtifact | None = None
    raw_failure: ArtifactFailure | None = None


def collect_test_run(
    request: CoverageCollectionRequest, execution: SimulationExecutionPort, index: int
) -> CollectedTestRun:
    """Run the *index*-th selected Test Run (1-based) as :func:`collect` runs it."""
    collected = _collect_one_run(request, execution, index, request.selected_tests[index - 1])
    return CollectedTestRun(
        collected.run,
        collected.artifact,
        collected.findings,
        collected.infrastructure_error,
        collected.hook_artifact,
        collected.raw_failure,
    )


def not_run_test_run(request: CoverageCollectionRequest, index: int) -> CoverageRun:
    """The *index*-th run as an earlier infrastructure abort leaves it: never started."""
    return _coverage_run(
        index,
        request.selected_tests[index - 1],
        "inconclusive",
        "collector_error",
        None,
        MappingProxyType(
            {
                "execution": "not_run",
                "failure_kind": "infrastructure",
                "error_tail": "not run after an earlier infrastructure abort",
            }
        ),
    )


def collect_aborted_snapshot(
    request: CoverageCollectionRequest,
    execution: SimulationExecutionPort,
    *,
    committed_indices: Sequence[int],
    aborted_index: int | None,
    abort_message: str = "infrastructure error",
    abort_code: str = "COV_INFRASTRUCTURE_ERROR",
) -> CoverageCollectionResult:
    """Build an infrastructure-abort collection snapshot in frozen plan order."""
    variant = SimulationBuildVariant(trace=request.trace, coverage=True)
    build = CoverageBuildEvidence(variant, VERILATOR_COVERAGE_INSTRUMENTATION)
    committed = set(committed_indices)
    collected: list[_CollectedRun] = []
    message = abort_message
    code = abort_code
    for index, selected in enumerate(request.selected_tests, start=1):
        if index in committed:
            collected.append(_collect_one_run(request, execution, index, selected))
        elif aborted_index is not None and index == aborted_index:
            try:
                item = _collect_one_run(request, execution, index, selected)
            except OSError as exc:
                collected.append(_CollectedRun(not_run_test_run(request, index), None, ()))
                message = str(exc)
            else:
                collected.append(item)
                message = item.infrastructure_detail or message
                if item.findings:
                    code = item.findings[0].code
        else:
            collected.append(_CollectedRun(not_run_test_run(request, index), None, ()))
    return _infrastructure_failure(request, build, tuple(collected), message, code=code)


def _infrastructure_failure(
    request, build, completed, message, *, code="COV_INFRASTRUCTURE_ERROR"
) -> CoverageCollectionResult:
    collected = list(completed)
    for index in range(len(completed) + 1, len(request.selected_tests) + 1):
        collected.append(_CollectedRun(not_run_test_run(request, index), None, ()))
    observations = tuple(collected)
    capabilities, capability_findings = _capabilities_and_findings(observations)
    findings = tuple(f for item in observations for f in item.findings)
    finding = CoverageFinding("error", code, "/collection", message)
    result = _result(
        request,
        build,
        observations,
        status="collector_error",
        capabilities=capabilities,
        findings=(*findings, *capability_findings, finding),
        merge=NativeMergeEvidence("not_run"),
        compatibility="incompatible"
        if any(f.code == "COV_NATIVE_FORMAT_INCOMPATIBLE" for f in findings)
        else "unknown",
    )
    return replace(result, infrastructure_error=True)
