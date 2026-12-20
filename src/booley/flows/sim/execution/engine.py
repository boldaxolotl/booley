"""Deep execution boundary for one selected Simulation Target.

It also parses the simulation wrapper's telemetry lines.
"""

from __future__ import annotations

import importlib.metadata
import logging
import os
import re
import shlex
import sys
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath
from typing import Any, TypeGuard

from fusesoc.vlnv import Vlnv

from booley.config.project_config import load_test_configuration_field, lookup_target_section
from booley.config.tests_toml_rules import (
    RESERVED_VARIANT_OPTIONS,
    TestVariantError,
    adapter_argument,
    option_key,
    validate_env_table,
)
from booley.core.booley_dir import BooleyPaths
from booley.core.booley_dir_parts import BUILD
from booley.core.build_paths import prepare_work_roots
from booley.core.doctor_selftest import bad_selftest_requested
from booley.flows import edam as edam_layer
from booley.flows import source_paths
from booley.flows.base import SubprocessResult
from booley.flows.eda_failures import find_missing_executable, new_attempt_token
from booley.flows.job_resources import (
    judged_commands_failing_on_error,
    repeated_commands,
    resolved_source_bytes,
)
from booley.flows.run_log import RunLogIdentity, write_run_log
from booley.flows.sim import selftest_overlay, trace_patch
from booley.flows.sim.adapter_contract import PreparedSimulationWork
from booley.flows.sim.adapter_transport import (
    AdapterResult,
    AdapterTransportIdentity,
    partial_result_identity,
)
from booley.flows.sim.build import (
    BuildOutcome,
    PreparedSimulationBuild,
    SimulationBuildPreparationError,
    build_failure_report,
    classify_build_outcome,
    measured_setup_runner,
    prepare_simulation_build,
    setup_timeout_s,
    simulation_build_script,
    simulation_setup_command,
)
from booley.flows.sim.build_parallelism import LaneKind
from booley.flows.sim.build_session import (
    SimulationBuildSession,
    SimulationBuildSlotError,
    TargetBuildLease,
    TargetCompileSurface,
    preview_generation_root,
    project_compile_surface,
    resolve_target_compile_surface,
    simulation_build_slot,
    snapshot_build_inputs,
    verify_existing_build_inputs,
)
from booley.flows.sim.config import (
    DEFAULT_SIM_BUILD_TIMEOUT_MS,
    configured_run_cwd,
    own_run_cwd,
    parse_run_cwd_template,
    resolve_cycle_sentinels,
    resolve_max_rundir_bytes,
    resolve_pre_sim_commands,
    resolve_run_cwd,
    resolve_sim_sentinels,
    resolve_sim_time_grace_s,
    resolve_sim_timeout_ms,
    resolve_sim_trace_convert_timeout_ms,
    resolve_trace_args,
    resolve_trace_files,
    run_view_cwd,
    unfilled_run_cwd,
)
from booley.flows.sim.coverage_json import content_digest
from booley.flows.sim.custom_metrics import (
    CustomSimMetric,
    extract_custom_metrics,
    load_custom_sim_metrics,
)
from booley.flows.sim.live_progress import (
    attempt_scope,
    end_phase,
    observe_stage,
    prepare_attempt_log,
)
from booley.flows.sim.runtime_inputs import (
    RuntimeInputError,
    declared_runtime_inputs,
    materialize_runtime_inputs,
    preview_runtime_inputs,
)
from booley.flows.sim.trace_recipe import TraceMode
from booley.flows.target_test_plan import TargetTestPlan, TestRunLaunch, batch_test_runs
from booley.flows.target_test_plan_loading import load_target_test_plan, plusarg_parameter_names
from booley.flows.terminal_progress import announce_unit, observe_source_names
from booley.flows.test_runs import TestRun
from booley.fusesoc import target_setup
from booley.fusesoc.launcher import OptionPatch
from booley.targets.catalog import TargetCatalog
from booley.targets.domain import FuseSocError, TargetHandle

from .artifacts import CompatibilityArtifactPolicy, TraceArtifactPolicy
from .attempt import (
    AdapterAttemptOutcome,
    AdapterAttemptRequest,
    ProcessInvoker,
    execute_adapter_attempt,
)
from .composition import (
    SimulationAdapter,
    UnsupportedSimulationAdapterError,
    prepare_adapter_invocation,
    select_adapter_for_build,
    select_adapter_for_inspection,
)
from .contract import (
    CoverageBuildVariant,
    CoverageRunStep,
    DefaultSelection,
    NamedTests,
    SelectedTestRuns,
    SimulationArtifactEvidence,
    SimulationInfrastructureFailure,
    SimulationOptions,
    SimulationPreview,
    SimulationSelection,
    SimulationTargetOutcome,
    SimulationTestOutcome,
    SimulationVerdict,
)
from .freshness import ArtifactValidationError, validate_fresh_artifact
from .pre_sim import test_run_environment

_DEFAULT_CYCLE_SENTINEL = "[SIM_CYCLES]"
logger = logging.getLogger(__name__)
_CYCLE_COUNT_RE = re.compile(r"[0-9]+")
_BUILD_MILLISECONDS_RE = re.compile(r"^BOOLEY_BUILD_MILLISECONDS: (\d+)$", re.MULTILINE)
_RUN_STAGE_RE = re.compile(
    r"^BOOLEY_RUN_STAGE token=[0-9a-f]+ rc=-?\d+ duration_ms=(\d+)$", re.MULTILINE
)
_SIM_CPU_RE = re.compile(
    r"^BOOLEY_SIM_CPU_SECONDS: user=(\d+(?:\.\d+)?) system=(\d+(?:\.\d+)?)$", re.MULTILINE
)
# Fixed seconds added under --trace after the simulation timeout and the
# conversion budget: FIFO closure, publishing the converted store, and reports.
TRACE_CLEANUP_MARGIN_S = 90
BUILD_LEASE_ENDED = "ordinary Simulation build lease has ended"
_NO_SENTINEL = "no pass/fail sentinel detected, simulation exited cleanly"
_NO_WAVEFORM = "the simulation passed, but --trace produced no queryable waveform"
_NO_WAVEFORM_REMEDY = (
    "; if the testbench's own main writes a dump, declare it in [flows.sim].trace_files"
)
# Cap on listed candidate dump files: the reason lands on one RESULT line.
_MAX_TRACE_CANDIDATES = 5


def _prepared_source_identity(
    name: str, source: Path, project_root: Path, *, build_root: Path, work_root: Path
) -> Path:
    """Name one prepared source deterministically within its containment boundary."""
    if Path(name).is_absolute():
        return source.relative_to(project_root)
    if not source.is_relative_to(work_root):
        raise SimulationBuildSlotError(
            f"prepared Simulation source escapes generation build root: {name}"
        )
    if source.is_relative_to(build_root):
        return source.relative_to(build_root)
    return Path("<generation>") / source.relative_to(work_root)


@dataclass(frozen=True)
class _SourceDeclaration:
    source_path: str
    core: str
    file_type: str
    names: tuple[str, ...]


def _safe_declared_path(root: Path, path: str) -> str:
    # Lexical normalization retains symlink evidence for Finish's own boundary.
    absolute = Path(os.path.normpath(root / path))
    if not absolute.is_relative_to(root):
        raise SimulationBuildSlotError(f"declared Simulation source escapes Project: {path}")
    return absolute.relative_to(root).as_posix()


def _source_declarations(handle: TargetHandle) -> tuple[_SourceDeclaration, ...]:
    catalog = TargetCatalog.build(handle.project_root)
    inspection = catalog.inspect(handle)
    root = handle.project_root.resolve()
    core_roots = source_paths.core_files_roots(catalog, handle)
    setup_inputs = inspection.setup_inputs if hasattr(inspection, "setup_inputs") else None
    selected = setup_inputs if setup_inputs is not None else inspection.inputs
    result = []
    for item in selected:
        source = _safe_declared_path(root, item.path)
        if not (root / item.path).resolve().is_relative_to(root):
            raise SimulationBuildSlotError(
                f"declared Simulation source escapes Project: {item.path}"
            )
        core = str(Vlnv(item.core))
        names = [source, str(root / source)]
        copyto = item.attributes.get("copyto")
        if isinstance(copyto, str):
            destination = _safe_declared_path(root, copyto)
            names = [destination, str(root / destination)]
        elif core in core_roots:
            relative = Path(os.path.relpath(root / source, core_roots[core]))
            exported = os.path.normpath(
                (Path("src") / Vlnv(core).sanitized_name / relative).as_posix()
            )
            names.append(exported)
        result.append(
            _SourceDeclaration(
                source, core, item.file_type, tuple(name.replace("\\", "/") for name in names)
            )
        )
    return tuple(result)


def _declared_source_path(
    item: target_setup.ResolvedFile, declarations: tuple[_SourceDeclaration, ...]
) -> str | None:
    name = os.path.normpath(item.name).replace("\\", "/")
    matches = [
        declaration
        for declaration in declarations
        if name in declaration.names
        and item.file_type == declaration.file_type
        and (item.core is None or str(Vlnv(item.core)) == declaration.core)
    ]
    return matches[0].source_path if len(matches) == 1 else None


@dataclass(frozen=True)
class _Attempt:
    prepared: PreparedSimulationBuild
    identity: AdapterTransportIdentity
    test_names: tuple[str, ...]
    adapter: SimulationAdapter
    trace_requested: bool
    work: PreparedSimulationWork
    wrapper_timeout_s: int
    pre_sim_commands: tuple[str, ...]
    simulator_environment: tuple[tuple[str, str], ...]
    cycle_sentinels: tuple[str, ...]
    setup_s: float
    custom_metrics: tuple[CustomSimMetric, ...] = ()
    log: RunLogIdentity | None = None
    build_inputs: Mapping[str, str] = field(default_factory=dict)
    cache_key: str | None = None
    reused: bool = False
    cache_decision: str = ""
    #: Concrete Test Runs the caller resolved; ``None`` means the defaults.
    test_runs: tuple[TestRun, ...] | None = None
    #: Resource History Test names: Test Variants, never seeds (``test_names`` stay bare).
    history_tests: tuple[str, ...] = ()
    #: Size of the Target's resolved source files; ``None`` when unknown.
    source_bytes: int | None = None
    #: Project path of each build-tree source name the Target's tools print.
    project_paths: source_paths.ProjectSourcePaths = field(
        default_factory=source_paths.ProjectSourcePaths
    )
    #: Set only for one coverage Test Run's launch.
    coverage: CoverageRunStep | None = None


def _wrapper_timeout_s(
    work: PreparedSimulationWork, trace: bool, coverage: CoverageRunStep | None
) -> int:
    """The launch wrapper's deadline: the simulation, any trace conversion, and the margin.

    A coverage launch keeps the margin without a trace, because its simulator
    writes the raw coverage file as it exits.
    """
    conversion = work.trace_convert_timeout_s if trace else 0
    margin = TRACE_CLEANUP_MARGIN_S if trace or coverage is not None else 0
    return work.timeout_s + conversion + margin


def _open_preparation_log(
    handle: TargetHandle,
    prepared: PreparedSimulationBuild,
    identity: AdapterTransportIdentity,
    test_names: tuple[str, ...],
) -> RunLogIdentity | None:
    """Open the generation's preparation log and report that the attempt is preparing."""
    log = prepare_attempt_log(
        prepared.build_root, handle.selector, identity.attempt_token, handle.project_root
    )
    observe_stage(
        handle.selector,
        "preparing",
        evidence_root=prepared.build_root,
        attempt_token=identity.attempt_token,
        log=log,
        tests=test_names,
    )
    return log


def _require_attempt_log(handle: TargetHandle, attempt: _Attempt) -> None:
    if attempt.log is None:
        log = prepare_attempt_log(
            attempt.prepared.build_root,
            handle.selector,
            attempt.identity.attempt_token,
            handle.project_root,
            required=True,
        )
        observe_stage(
            handle.selector,
            "preparing",
            evidence_root=attempt.prepared.build_root,
            attempt_token=attempt.identity.attempt_token,
            log=log,
        )


def _export_line(name: str, value: str) -> str:
    """One shell ``export`` of an environment variable, safe to join into a script.

    The value is quoted. The name cannot be quoted, so it must be a plain
    shell identifier: every source validates its names, and this refuses
    anything else again where the text becomes shell. Raises ``ValueError``.
    """
    validate_env_table({name: value}, where="simulator environment")
    return f"export {name}={shlex.quote(value)}"


def _adapter_shell_command(attempt: _Attempt, *, in_place: bool = False) -> tuple[str, str, str]:
    """Preserve the Target environment when build and run use separate processes.

    *in_place* runs the adapter in this interpreter and in the shell's own
    process, so a signal that kills it reaches the invoker as that signal and
    not as the shell's ``128 + n`` exit status.
    """
    pairs = _launch_environment(attempt.simulator_environment, attempt.work)
    if attempt.coverage is not None:
        pairs = (*pairs, *attempt.coverage.environment.items())  # last, so coverage wins
    exports = "".join(f"{_export_line(name, value)}\n" for name, value in pairs)
    command = prepare_adapter_invocation(attempt.work)
    if in_place:
        command = ["exec", sys.executable, *command[1:]]
    return "sh", "-c", exports + shlex.join(command)


class SimulationArtifactPersistenceError(RuntimeError):
    """A completed attempt could not preserve its required run evidence."""


@dataclass(frozen=True)
class SimulationBuildHandle:
    """A compiled image under a caller-owned build root; opaque to callers.

    Launches only read it, so one handle may be launched any number of times,
    one launch at a time: launches share its runtime-input overlay and the
    Project's run directory.
    """

    _target: TargetHandle
    _prepared: PreparedSimulationBuild
    _trace_mode: TraceMode
    _build: BuildOutcome
    _adapter: SimulationAdapter


@dataclass(frozen=True)
class SimulationBuildResult:
    """A private build's outcome, with its handle only when it passed."""

    build: BuildOutcome
    handle: SimulationBuildHandle | None = None


@dataclass(frozen=True)
class SimulationLaunch:
    """One launch's Test Run verdicts and the raw evidence behind them."""

    outcome: SimulationTargetOutcome
    #: The launch process; ``None`` only when staging the runtime inputs failed,
    #: so nothing was launched.
    process: SubprocessResult | None = None
    #: The authenticated adapter result, kept when evidence processing fails.
    adapter: AdapterResult | None = None


class PreparedOrdinaryGroup:
    """One ordinary-HDL build split from its later attempt-local launch.

    Instances are yielded by :meth:`SimulationExecution.ordinary_group`.
    Compilation must happen while the context is active so the Target build
    lease protects preparation and authentication. :meth:`launch_bundle`
    happens after leaving the context; the simulator therefore never needs
    the broad Target lease.
    """

    def __init__(
        self,
        execution: SimulationExecution,
        handle: TargetHandle,
        attempt: _Attempt,
        session: SimulationBuildSession,
        started: float,
        compile_surface: TargetCompileSurface,
        sources_before: Mapping[str, str],
        prepared_inputs: Mapping[str, str],
        source_declarations: tuple[_SourceDeclaration, ...],
        *,
        lease_active: bool = True,
    ) -> None:
        self._execution = execution
        self._handle = handle
        self._attempt = attempt
        self._session = session
        self._started = started
        self._compile_surface = compile_surface
        self._sources_before = sources_before
        self._prepared_inputs = prepared_inputs
        self._source_declarations = source_declarations
        self._lease_active = lease_active
        self._build_process: SubprocessResult | None = None
        self._build: BuildOutcome | None = None
        self._artifact_paths: tuple[Path, ...] = ()
        self._disclosure: dict[str, object] | None = None

    @property
    def prepared(self) -> PreparedSimulationBuild:
        """The prepared build; after a reuse hit, the retained generation."""
        return self._attempt.prepared

    @property
    def build_root(self) -> Path:
        """Generated build root of this prepared group."""
        return self._attempt.prepared.build_root

    @property
    def compile_surface(self) -> TargetCompileSurface:
        """Return the surface resolved during the group's original preparation."""
        return self._compile_surface

    @property
    def work(self) -> PreparedSimulationWork:
        """Resolved adapter facts, including declared runtime inputs."""
        return self._attempt.work

    @property
    def artifact_paths(self) -> tuple[Path, ...]:
        """Authenticated simulator artifacts after a successful compile."""
        return self._artifact_paths

    @property
    def build(self) -> BuildOutcome | None:
        """Normalized build outcome after :meth:`compile`."""
        return self._build

    @contextmanager
    def runtime_view(self, run_cwd: Path, attempt_token: str) -> Iterator[Path]:
        """Expose the attempt-scoped Doctor view when fail-path testing is active."""
        if not bad_selftest_requested(os.environ):
            yield run_cwd
            return
        booley_dir = BooleyPaths.for_checkout(self._handle.project_root).checkout_dir
        with selftest_overlay.managed_runtime_view(
            self._handle.project_root,
            booley_dir,
            "sim",
            run_cwd,
            self._attempt.prepared.work_root.parent,
            attempt_token,
        ) as view:
            yield view

    def prepared_source_entries(self) -> tuple[dict[str, object], ...]:
        """Return the canonical staged source closure produced by setup."""
        if project_compile_surface(self._compile_surface) != self._sources_before:
            raise SimulationBuildSlotError(
                "compile inputs changed during setup or Pre-Sim Commands"
            )
        entries: list[dict[str, object]] = []
        identities: set[Path] = set()
        root = self._attempt.prepared.build_root.resolve()
        work_root = self._attempt.prepared.work_root.resolve()
        project_root = self._handle.project_root.resolve()
        for item in self._attempt.prepared.resolved.files:
            source = item.absolute(root)
            try:
                if not source.is_file() or not source.is_relative_to(project_root):
                    raise SimulationBuildSlotError(
                        f"unsafe prepared Simulation source: {item.name}"
                    )
                raw = source.read_bytes()
            except OSError as exc:
                raise SimulationBuildSlotError(
                    f"cannot authenticate prepared Simulation source: {item.name}: {exc}"
                ) from exc
            relative = _prepared_source_identity(
                item.name, source, project_root, build_root=root, work_root=work_root
            )
            if relative in identities:
                raise SimulationBuildSlotError(
                    f"duplicate prepared Simulation source identity: {relative.as_posix()}"
                )
            identities.add(relative)
            source_path = _declared_source_path(item, self._source_declarations)
            entries.append(
                {
                    **({"source_path": source_path} if source_path is not None else {}),
                    "path": relative.as_posix(),
                    "bytes": len(raw),
                    "sha256": content_digest(raw),
                    "kind": "generated_input",
                }
            )
        return tuple(sorted(entries, key=lambda entry: str(entry["path"])))

    def discard_prepared_generation(self) -> None:
        """Delete a preparation-only generation while its lease is held."""
        if self._build is not None:
            raise SimulationBuildSlotError("compiled generation cannot be planning scratch")
        self._session.discard_candidate(self._attempt.prepared.work_root)

    def planning_disclosure(self) -> dict[str, object]:
        """Describe this preparation using the record planning contract.

        The first call, made under the lease, is kept: a group made by
        :meth:`for_work_item` reports its parent's disclosure when the parent computed one.
        """
        if self._disclosure is None:
            self._disclosure = _planning_disclosure(self.prepared_source_entries())
        return self._disclosure

    def for_work_item(
        self,
        test_names: tuple[str, ...],
        test_runs: tuple[TestRun, ...] | None,
        *,
        coverage: CoverageRunStep | None = None,
    ) -> PreparedOrdinaryGroup:
        """Prepare another work item's launch from this retained preparation, without the lease.

        Only the test-specific launch preparation is redone; the build and its
        FuseSoC setup are this group's own. The result reads this group's
        immutable state, so concurrent lanes may each derive from one group.
        """
        build_process, build = self._compiled()
        handle = self._handle
        with attempt_scope(handle.selector, identity=handle.identity, tests=test_names):
            attempt = self._execution._prepare_attempt(
                handle,
                test_names,
                prepared_override=(
                    self._attempt.prepared,
                    TraceMode(self._attempt.work.trace_mode),
                ),
                adapter_override=self._attempt.adapter,
                test_runs=test_runs,
                open_log=False,
                coverage=coverage,
                custom_metrics=self._attempt.custom_metrics,
            )
        # Measured while the generation existed; stat-ing it now would find it pruned.
        attempt = replace(attempt, source_bytes=self._attempt.source_bytes)
        derived = PreparedOrdinaryGroup(
            self._execution,
            handle,
            attempt,
            self._session,
            time.monotonic(),
            self._compile_surface,
            self._sources_before,
            self._prepared_inputs,
            self._source_declarations,
            lease_active=False,
        )
        derived._build_process = build_process
        derived._build = build
        derived._artifact_paths = self._artifact_paths
        derived._disclosure = self._disclosure
        return derived

    def compile(self) -> BuildOutcome:
        """Compile and authenticate this group while its build lease is held."""
        if not self._lease_active:
            raise SimulationBuildSlotError(BUILD_LEASE_ENDED)
        if self._build is not None:
            raise SimulationBuildSlotError("ordinary Simulation group was already compiled")
        attempt = self._attempt
        verify_existing_build_inputs(attempt.prepared, self._prepared_inputs)
        if project_compile_surface(self._compile_surface) != self._sources_before:
            raise SimulationBuildSlotError(
                "Project compile inputs changed during setup or Pre-Sim Commands; rerun the attempt"
            )
        attempt = self._execution._select_generation_for_group(self._handle, attempt)
        self._attempt = attempt
        if attempt.reused:
            return self._adopt_retained_image(attempt)
        return self._build_fresh_image(attempt)

    def _adopt_retained_image(self, attempt: _Attempt) -> BuildOutcome:
        """Serve this group from the verified retained image without building."""
        announce_unit("verified build reuse", target=self._handle.selector)
        self._build_process = SubprocessResult(returncode=0, stdout=_REUSE_PROCESS_NOTE)
        self._build = _reused_build_outcome(attempt)
        self._artifact_paths = self._session.retained_artifacts(attempt.prepared)
        return self._build

    def _build_fresh_image(self, attempt: _Attempt) -> BuildOutcome:
        """Compile the candidate generation and retain it when its key is proven."""
        inputs = attempt.build_inputs or self._session.capture_inputs(attempt.prepared)

        def _record_compiled(process: SubprocessResult, build: BuildOutcome) -> None:
            self._build_process = process
            self._build = build
            if build.passed and process.returncode == 0 and not process.timed_out:
                self._artifact_paths = self._session.authorize_fresh_image(
                    attempt.prepared, inputs, attempt.cache_key
                )

        _, build = self._execution._compile_prepared(
            self._handle,
            attempt.prepared,
            attempt.identity.attempt_token,
            source_bytes=attempt.source_bytes,
            cache_decision=attempt.cache_decision,
            on_compiled=_record_compiled,
        )
        return build

    def finish_build_failure(self) -> SimulationTargetOutcome:
        """Normalize a failed build without launching a simulator."""
        process, build = self._compiled()
        if build.passed:
            raise SimulationBuildSlotError("successful build requires a bundle launch")
        executed = AdapterAttemptOutcome(process, None, None)
        early = _adapter_failure_outcome(
            self._handle, self._attempt, executed, build, self._started
        )
        if early is not None:
            return early
        trace_policy, compatibility_policy = _artifact_policies(self._handle, self._attempt)
        return self._execution._completed_group(
            self._handle,
            self._attempt,
            process,
            build,
            None,
            trace_policy,
            compatibility_policy,
            self._started,
        )

    def pin_generation(self, holder: Path) -> dict[str, str]:
        """Pin this group's generation to *holder* while the build lease is held."""
        if not self._lease_active:
            raise SimulationBuildSlotError(BUILD_LEASE_ENDED)
        return self._session.pin_generation(self._attempt.prepared, holder)

    def bind_pinned_generation(self, recorded: Mapping[str, str]) -> None:
        """Point this group at the generation a record pinned, while the build lease is held.

        Raises ``SimulationBuildSlotError`` when that generation is gone or is a different build.
        """
        if not self._lease_active:
            raise SimulationBuildSlotError(BUILD_LEASE_ENDED)
        prepared = self._session.restore_pinned(self._attempt.prepared, recorded)
        self._attempt = replace(self._attempt, prepared=prepared)

    def build_recovery_document(self) -> dict[str, object]:
        """Return the exact compiler process and normalized build for durability."""
        process, build = self._compiled()
        return {
            "$schema": "booley.simulation-build-execution/v1",
            "process": {
                "returncode": process.returncode,
                "stdout": process.stdout,
                "stderr": process.stderr,
                "timed_out": process.timed_out,
                "duration_s": process.duration_s,
                "dispatched_unix": process.dispatched_unix,
                "peak_rss_mb": process.peak_rss_mb,
                "oom_kill_delta": process.oom_kill_delta,
            },
            "build": {
                "ran": build.ran,
                "verdict": build.verdict,
                "failure_kind": build.failure_kind,
                "elapsed_s": build.elapsed_s,
                "output": build.output,
                "returncode": build.returncode,
                "timed_out": build.timed_out,
                "peak_rss_mb": build.peak_rss_mb,
                "oom_kill_delta": build.oom_kill_delta,
                "terminal_record": build.terminal_record,
                "reason": build.reason,
                "cache_decision": build.cache_decision,
            },
        }

    def bind_authenticated_bundle(self, evidence: Mapping[str, object]) -> None:
        """Mark preparation ready to launch a record-authenticated bundle.

        The durable Build Result has already authenticated the compiler outcome,
        so only the test-specific adapter preparation is reconstructed.
        """
        if not self._lease_active:
            raise SimulationBuildSlotError(BUILD_LEASE_ENDED)
        if self._build is not None:
            raise SimulationBuildSlotError("ordinary Simulation group already has a build")
        process = evidence["process"]
        build = evidence["build"]
        assert isinstance(process, Mapping) and isinstance(build, Mapping)
        recovered_process = SubprocessResult(**process)  # type: ignore[arg-type]
        recovered_build = BuildOutcome(**build)  # type: ignore[arg-type]
        if (
            not recovered_build.passed
            or recovered_process.returncode != 0
            or recovered_process.timed_out
        ):
            raise SimulationBuildSlotError("recovered bundle evidence is not successful")
        self._build_process = recovered_process
        self._build = recovered_build

    def launch_bundle(
        self, bundle_root: Path, evidence_root: Path, run_cwd: Path
    ) -> SimulationTargetOutcome:
        """Observe one launch from *bundle_root* until all evidence processing returns.

        Every file the attempt writes goes under *evidence_root*, never into the bundle.
        """
        with (
            attempt_scope(
                self._handle.selector,
                identity=self._handle.identity,
                tests=self._attempt.test_names,
            ),
            judged_commands_failing_on_error() as commands,
        ):
            outcome = self._launch_bundle(bundle_root, evidence_root, run_cwd)
            commands.judge(_published_pass(outcome))
            return outcome

    def _launch_bundle(
        self, bundle_root: Path, evidence_root: Path, run_cwd: Path
    ) -> SimulationTargetOutcome:
        """Launch only the supplied bundle and normalize the resulting evidence."""
        if self._lease_active:
            raise SimulationBuildSlotError(
                "leave ordinary_group before launching its simulator bundle"
            )
        build_process, build = self._compiled()
        if not build.passed:
            raise SimulationBuildSlotError("cannot launch a failed Simulation build")
        attempt = _relocated_attempt(
            self._handle, self._attempt, bundle_root, evidence_root, run_cwd
        )
        policies = _artifact_policies(self._handle, attempt)
        executed = self._execution._launch_attempt(self._handle, attempt, in_place=False)
        process = replace(
            executed.process,
            stdout=build_process.stdout + "\n" + executed.process.stdout,
            stderr=build_process.stderr + "\n" + executed.process.stderr,
            duration_s=build_process.duration_s + executed.process.duration_s,
        )
        executed = replace(executed, process=process)
        return self._execution._executed_outcome(
            self._handle, attempt, executed, build, policies, self._started
        )

    def _compiled(self) -> tuple[SubprocessResult, BuildOutcome]:
        if self._build_process is None or self._build is None:
            raise SimulationBuildSlotError("ordinary Simulation group is not compiled")
        return self._build_process, self._build

    def _release_lease(self) -> None:
        self._lease_active = False


def _relocated_attempt(
    handle: TargetHandle, attempt: _Attempt, bundle_root: Path, evidence_root: Path, run_cwd: Path
) -> _Attempt:
    """*attempt* launching from *bundle_root*, with every file it writes under *evidence_root*."""
    if not (bundle_root.is_absolute() and evidence_root.is_absolute() and run_cwd.is_absolute()):
        raise SimulationBuildSlotError("bundle, evidence and run cwd must be absolute paths")
    evidence_root.mkdir(mode=0o700, exist_ok=True)
    identity = replace(
        attempt.identity,
        result_path=evidence_root / f"adapter-{attempt.identity.attempt_token}.json",
    )
    from booley.flows.sim.record.run_directory import is_owned_run_directory

    work = replace(
        attempt.work,
        build_dir=str(bundle_root),
        run_cwd=str(run_cwd),
        work_dir=str(evidence_root),
        adapter_result_path=str(identity.result_path),
        stream_declared_traces=is_owned_run_directory(run_cwd),
    )
    log = prepare_attempt_log(
        evidence_root, handle.selector, identity.attempt_token, handle.project_root
    )
    observe_stage(
        handle.selector,
        "preparing",
        evidence_root=evidence_root,
        attempt_token=identity.attempt_token,
        log=log,
    )
    prepared = replace(attempt.prepared, build_root=evidence_root)
    return replace(attempt, prepared=prepared, identity=identity, work=work, log=log)


_REUSE_REASON = "verified Simulation build reuse"
# Stands in for the build process a reuse hit never ran, so evidence readers
# can tell the recorded process apart from a real (silent) compiler run.
_REUSE_PROCESS_NOTE = "no build process ran: verified Simulation build reuse\n"


def _reused_build_outcome(attempt: _Attempt) -> BuildOutcome:
    """Normalize a verified reuse hit: nothing ran, and the cached image passed."""
    return BuildOutcome(
        ran=False,
        verdict="pass",
        failure_kind=None,
        returncode=0,
        reason=_REUSE_REASON,
        cache_decision=attempt.cache_decision,
    )


def _planning_disclosure(entries: tuple[dict[str, object], ...]) -> dict[str, object]:
    try:
        version = importlib.metadata.version("fusesoc")
    except importlib.metadata.PackageNotFoundError:
        version = "unavailable"
    return {
        "planner": "fusesoc_setup",
        "scratch_inputs": [],
        "generated_files": list(entries),
        "tool_provenance": {"kind": "fusesoc", "version": version, "contract_version": "2"},
        "cleanup": {"removed": True},
    }


class SimulationExecution:
    """Preview, plan and prepare ordinary Simulation groups of one Target.

    A caller that keeps no Simulation Record uses :meth:`build` and :meth:`launch`.
    """

    def __init__(self, *, invoke: ProcessInvoker, options: SimulationOptions) -> None:
        self._invoke = invoke
        self._options = options
        self._build_session: SimulationBuildSession | None = None
        self._coverage: CoverageBuildVariant | None = None

    @contextmanager
    def ordinary_group(
        self,
        handle: TargetHandle,
        test_names: tuple[str, ...],
        test_runs: tuple[TestRun, ...] | None = None,
        *,
        planning: bool = False,
        coverage: CoverageBuildVariant | None = None,
    ) -> Iterator[PreparedOrdinaryGroup]:
        """Observe preparation and compilation within one owned group.

        *test_runs* are the concrete Test Runs the group launches; without
        them each Test runs its default Variant at the Default Seed.
        Unless *planning*, the group repeats the preparation this Job's
        planning already recorded: only a failed repeat is recorded again.
        With *coverage* the group builds that instrumented variant in its own
        slot, and its setup is recorded like a first preparation, since
        coverage planning runs none.
        """
        with (
            attempt_scope(handle.selector, identity=handle.identity, tests=test_names),
            self._ordinary_group(
                handle, test_names, test_runs, planning=planning, coverage=coverage
            ) as group,
        ):
            yield group

    @contextmanager
    def _ordinary_group(
        self,
        handle: TargetHandle,
        test_names: tuple[str, ...],
        test_runs: tuple[TestRun, ...] | None = None,
        *,
        planning: bool = False,
        coverage: CoverageBuildVariant | None = None,
    ) -> Iterator[PreparedOrdinaryGroup]:
        """Prepare one ordinary-HDL group for separately controlled build and launch.

        The yielded group owns a freshly allocated private generation.  Its
        ``compile()`` method must be called before this context exits.  Exiting
        releases the Target build lease; only then may ``launch_bundle()``
        run the caller-supplied authenticated bundle in place.
        Project Pre-Sim policy intentionally remains with the caller.
        """
        if self._build_session is not None:
            raise SimulationBuildSlotError("Simulation execution already owns a build lease")
        started = time.monotonic()
        compile_surface = resolve_target_compile_surface(handle)
        sources_before = project_compile_surface(compile_surface)
        source_declarations = _source_declarations(handle)
        announce_unit("configure", target=handle.selector)
        slot = coverage.slot if coverage is not None else _build_variant(self._options.trace)
        with SimulationBuildSession(handle, slot, wait_s=self._build_timeout_s()) as session:
            self._build_session = session
            self._coverage = coverage
            group: PreparedOrdinaryGroup | None = None
            try:
                repeats_planning = not planning and coverage is None
                with repeated_commands() if repeats_planning else nullcontext():
                    attempt = self._prepare_attempt(handle, test_names, test_runs=test_runs)
                _require_attempt_log(handle, attempt)
                group = PreparedOrdinaryGroup(
                    self,
                    handle,
                    attempt,
                    session,
                    started,
                    compile_surface,
                    sources_before,
                    snapshot_build_inputs(attempt.prepared),
                    source_declarations,
                )
                yield group
            finally:
                if group is not None:
                    group._release_lease()
                self._build_session = None
                self._coverage = None

    def build(
        self,
        handle: TargetHandle,
        *,
        build_root: Path,
        prepare_sources: Callable[[PreparedSimulationBuild], None] | None = None,
    ) -> SimulationBuildResult:
        """Build one Target under the caller's private *build_root*, for callers with no Record.

        *prepare_sources* edits the prepared sources before the compile. The
        Target build lease covers preparation and compile only and is released
        before this returns. No shared build slot is taken and nothing is
        reused. A failed preparation or compile is returned, not raised.

        The build has no admitted core share, so it prepares on the unreserved lane.
        """
        slot = simulation_build_slot(handle, _build_variant(self._options.trace))
        prepare_work_roots(handle.project_root)
        with (
            attempt_scope(handle.selector, identity=handle.identity),
            TargetBuildLease(slot, wait_s=self._build_timeout_s()),
        ):
            try:
                prepared, trace_mode = self._prepare_build(
                    handle, build_root=build_root, lane_kind="unreserved"
                )
                adapter = _select_adapter(prepared)
            except (SimulationBuildPreparationError, FuseSocError) as exc:
                failed = BuildOutcome(
                    ran=False, verdict=None, failure_kind="infrastructure", reason=str(exc)
                )
                return SimulationBuildResult(failed)
            if prepare_sources is not None:
                prepare_sources(prepared)
            build = self._compile_private(handle, prepared)
        if not build.passed:
            return SimulationBuildResult(build)
        return SimulationBuildResult(
            build, SimulationBuildHandle(handle, prepared, trace_mode, build, adapter)
        )

    def launch(
        self, build: SimulationBuildHandle, test_runs: tuple[TestRun, ...]
    ) -> SimulationLaunch:
        """Launch one simulator process of *test_runs* on a built image, without a lease.

        Each launch keeps its adapter result and run log in its own folder
        under the build's root. An HDL process runs one Test Run: raises
        :class:`ValueError` for more, which would drop each one's arguments.
        """
        if len(test_runs) > 1 and not build._adapter.batches_test_runs:
            raise ValueError("one HDL launch runs one Test Run; launch each separately")
        handle = build._target
        names = _group_names(test_runs)
        with attempt_scope(handle.selector, identity=handle.identity, tests=names):
            started = time.monotonic()
            attempt = self._private_attempt(build, names, test_runs)
            return self._launch_private(build, attempt, started)

    def _compile_prepared(
        self,
        handle: TargetHandle,
        prepared: PreparedSimulationBuild,
        token: str,
        *,
        source_bytes: int | None = None,
        cache_decision: str = "",
        on_compiled: Callable[[SubprocessResult, BuildOutcome], None] | None = None,
    ) -> tuple[SubprocessResult, BuildOutcome]:
        script = simulation_build_script(prepared, token)
        timeout_s = self._build_timeout_s()
        announce_unit("build/elaboration", target=handle.selector)
        observe_stage(
            handle.selector,
            "building",
            evidence_root=prepared.build_root,
            attempt_token=token,
            source_bytes=source_bytes,
        )
        with judged_commands_failing_on_error() as commands:
            process = self._invoke(["sh", "-c", script], timeout=timeout_s)
            build = classify_build_outcome(process, token, timeout_s=timeout_s)
            if cache_decision:
                build = replace(build, cache_decision=cache_decision)
            if on_compiled is not None:
                on_compiled(process, build)
            commands.judge(build.passed)
        return process, build

    def _compile_private(
        self, handle: TargetHandle, prepared: PreparedSimulationBuild
    ) -> BuildOutcome:
        _, build = self._compile_prepared(
            handle,
            prepared,
            new_attempt_token(),
            source_bytes=resolved_source_bytes(prepared.resolved),
        )
        return build

    def _private_attempt(
        self, build: SimulationBuildHandle, names: tuple[str, ...], test_runs: tuple[TestRun, ...]
    ) -> _Attempt:
        handle, prepared = build._target, build._prepared
        attempt = self._prepare_attempt(
            handle,
            names,
            prepared_override=(prepared, build._trace_mode),
            adapter_override=build._adapter,
            test_runs=test_runs,
            open_log=False,
            custom_metrics=(),
        )
        launches = prepared.work_root / "launches"
        launches.mkdir(mode=0o700, exist_ok=True)
        return _relocated_attempt(
            handle,
            attempt,
            prepared.build_root,
            launches / attempt.identity.attempt_token,
            handle.project_root / attempt.work.run_cwd,
        )

    def _launch_private(
        self, build: SimulationBuildHandle, attempt: _Attempt, started: float
    ) -> SimulationLaunch:
        """Launch in the attempt's run directory, claimed (and removed after) when templated."""
        handle = build._target
        stack = ExitStack()
        try:
            run_cwd = stack.enter_context(
                private_run_directory(handle, attempt.work, attempt.identity.attempt_token)
            )
        except (ValueError, OSError) as exc:  # an unusable run directory, not a Target defect
            return SimulationLaunch(
                _infrastructure_outcome(
                    handle, attempt, build._build, "run_directory", str(exc), started
                )
            )
        from booley.flows.sim.record.run_directory import is_owned_run_directory

        work = replace(
            attempt.work,
            run_cwd=str(run_cwd),
            stream_declared_traces=is_owned_run_directory(run_cwd),
        )
        launch: SimulationLaunch | None = None
        try:
            with stack:
                launch = self._launch_in_run_directory(build, replace(attempt, work=work), started)
        except (ValueError, OSError) as exc:
            if launch is None:
                raise
            # Removing the owned directory failed after the launch finished; do not lose it.
            return SimulationLaunch(
                _infrastructure_outcome(
                    handle, attempt, build._build, "run_directory", str(exc), started
                )
            )
        return launch

    def _launch_in_run_directory(
        self, build: SimulationBuildHandle, attempt: _Attempt, started: float
    ) -> SimulationLaunch:
        handle = build._target
        policies = _artifact_policies(handle, attempt)
        try:
            with materialize_runtime_inputs(
                build._prepared.build_root, Path(attempt.work.run_cwd), attempt.work.runtime_inputs
            ):
                executed = self._launch_attempt(handle, attempt, in_place=True)
        except RuntimeInputError as exc:
            return SimulationLaunch(
                _infrastructure_outcome(
                    handle, attempt, build._build, "runtime_inputs", str(exc), started
                )
            )
        try:
            outcome = self._executed_outcome(
                handle, attempt, executed, build._build, policies, started
            )
        except ArtifactValidationError as exc:
            outcome = _infrastructure_outcome(
                handle, attempt, build._build, "adapter_protocol", str(exc), started
            )
        return SimulationLaunch(outcome, executed.process, executed.result)

    def _launch_attempt(
        self, handle: TargetHandle, attempt: _Attempt, *, in_place: bool = False
    ) -> AdapterAttemptOutcome:
        request = AdapterAttemptRequest(
            _adapter_shell_command(attempt, in_place=in_place),
            attempt.wrapper_timeout_s,
            attempt.identity,
            attempt.identity.result_path.parent,
        )
        return self._observed_adapter(handle, attempt, request)

    def _executed_outcome(
        self,
        handle: TargetHandle,
        attempt: _Attempt,
        executed: AdapterAttemptOutcome,
        build: BuildOutcome,
        policies: tuple[TraceArtifactPolicy | None, CompatibilityArtifactPolicy],
        started: float,
    ) -> SimulationTargetOutcome:
        """Normalize one finished launch process into Test Run verdicts."""
        early = _adapter_failure_outcome(handle, attempt, executed, build, started)
        if early is not None:
            return early
        adapter = None if build.design_failed else executed.result
        try:
            outcome = self._completed_group(
                handle, attempt, executed.process, build, adapter, *policies, started
            )
        except SimulationArtifactPersistenceError as exc:
            return _infrastructure_outcome(
                handle, attempt, build, "artifact_persistence", str(exc), started
            )
        return _with_cleanup_diagnostic(outcome, executed)

    def preview(self, handle: TargetHandle, selection: SimulationSelection) -> SimulationPreview:
        """Describe the same work grouping and adapter rendering without side effects."""
        inspection = TargetCatalog.build(handle.project_root).inspect(handle)
        adapter, eda_tool = select_adapter_for_inspection(
            inspection.eda_tool, inspection.flow_options, target=handle.selector
        )
        run_groups = _selection_run_groups(handle, inspection, selection, adapter)
        groups = tuple(_group_names(group) for group in run_groups)
        commands = tuple(
            self._preview_group(handle, inspection, _group_names(runs), adapter, eda_tool, runs)
            for runs in run_groups
        )
        inputs = getattr(inspection, "inputs", ())
        constraints = tuple(item.path for item in inputs if item.file_type.lower() == "sdc")
        sources = tuple(item.path for item in inputs if item.file_type.lower() != "sdc")
        return SimulationPreview(
            commands=commands,
            groups=groups,
            target_identity=handle.identity,
            toplevel=inspection.toplevel,
            eda_tool=inspection.eda_tool,
            sources=sources,
            constraints=constraints,
            parameters=getattr(inspection, "parameters", {}),
            flow_options=inspection.flow_options,
            run_groups=run_groups,
        )

    def plan_ordinary_group(
        self,
        handle: TargetHandle,
        test_names: tuple[str, ...],
        test_runs: tuple[TestRun, ...] | None = None,
    ) -> dict[str, object]:
        """Prepare disposable scratch and disclose its exact staged source closure.

        *test_runs* are the concrete Test Runs the group launches; without
        them each Test is prepared as its default Variant at the Default Seed.
        """
        with self.ordinary_group(handle, test_names, test_runs, planning=True) as group:
            disclosure = group.planning_disclosure()
            group.discard_prepared_generation()
        return disclosure

    def _select_generation_for_group(self, handle: TargetHandle, attempt: _Attempt) -> _Attempt:
        """Resolve the build cache decision without leaking candidate paths."""
        if attempt.reused:
            return attempt
        session = self._leased_session()
        inputs = session.capture_inputs(attempt.prepared)
        key = session.reusable_key(attempt.prepared, inputs)
        selected = session.try_reuse(attempt.prepared, key)
        generation = (
            selected.work_root.name if selected is not None else attempt.prepared.work_root.name
        )
        decision = (
            f"{session.cache_decision}; Target={handle.identity}; "
            f"digest={key or 'unavailable'}; generation={generation}"
        )
        if selected is None:
            return replace(attempt, build_inputs=inputs, cache_key=key, cache_decision=decision)
        reused = self._prepare_attempt(
            handle,
            attempt.test_names,
            prepared_override=(selected, TraceMode(attempt.work.trace_mode)),
            adapter_override=attempt.adapter,
            test_runs=attempt.test_runs,
            open_log=False,
        )
        # The candidate keeps its preparation log: nothing is written into the retained
        # generation, which a record pins read-only. The lease's prune removes the candidate.
        return replace(
            reused, log=attempt.log, cache_key=key, reused=True, cache_decision=decision
        )

    def _observed_adapter(
        self, handle: TargetHandle, attempt: _Attempt, request: AdapterAttemptRequest
    ) -> AdapterAttemptOutcome:
        observe_stage(
            handle.selector,
            "executing",
            evidence_root=attempt.prepared.build_root,
            attempt_token=attempt.identity.attempt_token,
            tests=attempt.test_names,
            history_tests=attempt.history_tests,
            source_bytes=attempt.source_bytes,
        )
        try:
            return execute_adapter_attempt(self._invoke, request)
        finally:
            end_phase(handle.selector, "sim_run", tests=attempt.history_tests)
            observe_stage(
                handle.selector,
                "postprocessing",
                evidence_root=attempt.prepared.build_root,
                attempt_token=attempt.identity.attempt_token,
                tests=attempt.test_names,
                history_tests=attempt.history_tests,
                source_bytes=attempt.source_bytes,
            )

    def _resolve_custom_metrics(
        self, handle: TargetHandle, override: tuple[CustomSimMetric, ...] | None
    ) -> tuple[CustomSimMetric, ...]:
        if override is not None:
            return override
        if self._options.custom_metrics is not None:
            return self._options.custom_metrics
        return load_custom_sim_metrics(handle.project_root)

    def _attempt_work(
        self,
        handle: TargetHandle,
        prepared: PreparedSimulationBuild,
        identity: AdapterTransportIdentity,
        trace_mode: TraceMode,
        coverage: CoverageRunStep | None,
        test_runs: tuple[TestRun, ...] | None,
        adapter: SimulationAdapter,
    ) -> PreparedSimulationWork:
        work = prepare_simulation_work(
            handle,
            prepared,
            identity,
            self._options,
            trace=self._options.trace,
            trace_mode=trace_mode.value,
            configured_run_cwd=_configured_run_cwd(handle.project_root),
            plusargs_suffix=() if coverage is None else coverage.plusargs,
            test_runs=test_runs,
            adapter=adapter,
        )
        _adapter_invocation(work)  # fail unsupported adapters before any build starts
        return work

    def _prepare_attempt(
        self,
        handle: TargetHandle,
        test_names: tuple[str, ...],
        *,
        prepared_override: tuple[PreparedSimulationBuild, TraceMode] | None = None,
        adapter_override: SimulationAdapter | None = None,
        test_runs: tuple[TestRun, ...] | None = None,
        open_log: bool = True,
        coverage: CoverageRunStep | None = None,
        custom_metrics: tuple[CustomSimMetric, ...] | None = None,
    ) -> _Attempt:
        """Prepare a fresh candidate, or rebind *prepared_override*'s retained image.

        The override carries the candidate's resolved trace mode: a retained
        image was built from the same trace recipe, so it must launch with it.
        Without *open_log* the generation's preparation log is left alone: the
        launch opens its own under the item's evidence.
        """
        started = time.monotonic()
        observe_stage(handle.selector, "preparing", tests=test_names)
        prepared, trace_mode = prepared_override or self._prepare_build(handle)
        adapter = adapter_override or _select_adapter(prepared)
        identity = _adapter_identity(handle, prepared, test_names, adapter.kind)
        work = self._attempt_work(
            handle, prepared, identity, trace_mode, coverage, test_runs, adapter
        )
        log = _open_preparation_log(handle, prepared, identity, test_names) if open_log else None
        return _Attempt(
            log=log,
            prepared=prepared,
            identity=identity,
            test_names=test_names,
            adapter=adapter,
            trace_requested=self._options.trace,
            work=work,
            wrapper_timeout_s=_wrapper_timeout_s(work, self._options.trace, coverage),
            pre_sim_commands=tuple(resolve_pre_sim_commands(handle.project_root)),
            simulator_environment=tuple(simulation_target_environment(handle).items()),
            cycle_sentinels=tuple(resolve_cycle_sentinels(handle.project_root)),
            setup_s=time.monotonic() - started,
            custom_metrics=self._resolve_custom_metrics(handle, custom_metrics),
            test_runs=test_runs,
            history_tests=history_test_names(handle, prepared, work.test_runs, adapter),
            source_bytes=resolved_source_bytes(prepared.resolved),
            project_paths=_observe_attempt_paths(handle, prepared),
            coverage=coverage,
        )

    def _prepare_build(
        self,
        handle: TargetHandle,
        *,
        build_root: Path | None = None,
        lane_kind: LaneKind = "admitted",
    ) -> tuple[PreparedSimulationBuild, TraceMode]:
        """Prepare into *build_root*, else into a new generation of the leased slot."""
        announce_unit("configure", target=handle.selector)
        coverage = self._coverage
        variant = coverage.slot if coverage is not None else _build_variant(self._options.trace)
        build_root = build_root or self._leased_session().new_generation()
        option_patch, mode = _build_patch(handle, coverage, trace=self._options.trace)
        prepared = prepare_simulation_build(
            handle,
            variant=variant,
            build_root=build_root,
            option_patch=option_patch,
            environment=simulation_target_environment(handle),
            lane_kind=lane_kind,
            setup_runner=measured_setup_runner(
                self._invoke,
                target=handle.selector,
                timeout_s=setup_timeout_s(self._build_timeout_s()),
            ),
        )
        if self._options.trace:
            _select_adapter(prepared).validate_trace_mode(handle.selector, mode)
        return prepared, mode

    def _completed_group(
        self,
        handle: TargetHandle,
        attempt: _Attempt,
        process: SubprocessResult,
        build: BuildOutcome,
        adapter: AdapterResult | None,
        trace_policy: TraceArtifactPolicy | None,
        compatibility_policy: CompatibilityArtifactPolicy,
        started: float,
    ) -> SimulationTargetOutcome:
        processing_started = time.monotonic()
        output = process.stdout + ("\n" + process.stderr if process.stderr else "")
        logs = _persist_run_logs(attempt, output)
        trace, adapter = _reconcile_trace(handle, attempt, adapter, trace_policy)
        compatibility = _compatibility_artifacts(attempt, compatibility_policy)
        if adapter is not None:
            terminal = attempt.identity.result_path
            if not terminal.exists():
                terminal = partial_result_identity(attempt.identity).result_path
            compatibility = (
                *compatibility,
                SimulationArtifactEvidence(
                    "simulation_adapter_result",
                    str(terminal),
                    terminal.stat().st_size,
                    attempt.test_names,
                ),
            )
        tests = _test_outcomes(handle, attempt, process, build, adapter, output, logs, trace)
        tests = _attach_group_telemetry(
            tests, attempt, process, build, output, time.monotonic() - processing_started
        )
        artifacts = (*logs, *compatibility, *((trace,) if trace is not None else ()))
        return _group_outcome(
            handle,
            attempt,
            tests,
            build,
            artifacts,
            started,
            adapter.diagnostics if adapter is not None else (),
            adapter.passed if adapter is not None else None,
        )

    def _preview_group(
        self,
        handle: TargetHandle,
        inspection: Any,
        test_names: tuple[str, ...],
        adapter: SimulationAdapter,
        eda_tool: str,
        test_runs: tuple[TestRun, ...] | None = None,
    ) -> tuple[str, ...]:
        root = handle.project_root
        announce_unit("configure", target=handle.selector)
        build_root = preview_generation_root(handle, _build_variant(self._options.trace))
        setup = simulation_setup_command(handle, build_root=build_root, inspection=inspection)
        rel = edam_layer.relpath_for_make(build_root, root)
        work = _preview_work(
            self, handle, inspection, test_names, adapter, eda_tool, rel, test_runs
        )
        steps = [
            *_preview_exports(handle, test_names, build_root, work.test_runs),
            shlex.join(setup),
            *resolve_pre_sim_commands(root),
            shlex.join(edam_layer.make_command(rel)),
            # The Test Variant's environment reaches the simulator launch only,
            # exactly as the run applies it: never setup, Pre-Sim or the build.
            *(_export_line(name, value) for name, value in work.environment),
            shlex.join(prepare_adapter_invocation(work)),
        ]
        return ("sh", "-c", " && ".join(steps))

    def _effective_timeout_ms(self, handle: TargetHandle) -> int:
        return self._options.timeout_ms or resolve_sim_timeout_ms(handle.project_root)

    def _build_timeout_s(self) -> int:
        timeout_ms = self._options.build_timeout_ms or DEFAULT_SIM_BUILD_TIMEOUT_MS
        return max(1, timeout_ms // 1000)

    def _leased_session(self) -> SimulationBuildSession:
        assert self._build_session is not None, "Simulation execution needs a leased build session"
        return self._build_session


def _adapter_attempt_error(attempt: AdapterAttemptOutcome, build: BuildOutcome) -> str | None:
    if attempt.error_kind == "authentication":
        raise ArtifactValidationError(attempt.error or "adapter authentication failed")
    if build.design_failed:
        return None
    if attempt.error is not None and not (
        attempt.error_kind == "cleanup" and attempt.result is not None
    ):
        return attempt.error
    result = attempt.result
    if result is None:
        return (
            None
            if attempt.process.timed_out or attempt.process.returncode < 0
            else "adapter completed without authenticated terminal result"
        )
    if result.passed and (attempt.process.returncode != 0 or not build.passed):
        raise ArtifactValidationError("adapter pass contradicts process or build evidence")
    if result.failure_kind == "infrastructure" and result.termination == "completed":
        return result.detail or "adapter infrastructure failure"
    return None


def _build_variant(trace: bool) -> str:
    variants = ["trace"] if trace else []
    if bad_selftest_requested(os.environ):
        variants.append("doctor-selftest-bad")
    return "-".join(variants)


def simulation_target_slots(handle: TargetHandle) -> frozenset[Path]:
    """Every build slot a Simulation run of *handle* can lease, whichever options it takes."""
    from booley.flows.sim.verilator_coverage import SimulationBuildVariant  # imports this package

    names = {
        SimulationBuildVariant(trace=trace, coverage=coverage).name
        for trace in (False, True)
        for coverage in (False, True)
    } | {_build_variant(trace) for trace in (False, True)}
    return frozenset(simulation_build_slot(handle, name) for name in names)


def _build_patch(
    handle: TargetHandle, coverage: CoverageBuildVariant | None, *, trace: bool
) -> tuple[OptionPatch | None, TraceMode]:
    """The launcher patch the build applies to the authored Target, and the trace mode."""
    if coverage is not None:
        patch = trace_patch.coverage_option_patch(
            handle, instrumentation=coverage.instrumentation, trace=trace
        )
    elif trace:
        patch = trace_patch.trace_option_patch(handle)
    else:
        return None, TraceMode.VCD_FIFO
    return patch.option_patch, patch.mode


def _select_adapter(prepared: PreparedSimulationBuild) -> SimulationAdapter:
    """Resolve the adapter for *prepared*, mapping unsupported kinds to preparation errors."""
    try:
        return select_adapter_for_build(prepared)
    except UnsupportedSimulationAdapterError as exc:
        raise SimulationBuildPreparationError(str(exc)) from exc


def _observe_attempt_paths(
    handle: TargetHandle, prepared: PreparedSimulationBuild
) -> source_paths.ProjectSourcePaths:
    paths = source_paths.ProjectSourcePaths.for_target(handle, prepared.resolved)
    observe_source_names(paths)
    return paths


def history_test_names(
    handle: TargetHandle,
    prepared: PreparedSimulationBuild,
    runs: tuple[TestRun, ...],
    adapter: SimulationAdapter,
) -> tuple[str, ...]:
    """Resource History Test names of *runs*: ``test`` or ``test+variant``, no seed.

    A default Variant (or a Test without Variants) keeps the bare Test name, so
    keys written before Variants were told apart still match.
    """
    plan = target_test_plan(
        handle, adapter.kind, prepared.resolved.parameters, eda_tool=prepared.eda_tool
    )
    return tuple(plan.history_test_name(run) for run in runs if run.test is not None)


def _group_names(runs: tuple[TestRun, ...]) -> tuple[str, ...]:
    """Bare Test names of one simulator process; empty for the unnamed invocation."""
    return tuple(run.test for run in runs if run.test is not None)


def _selection_run_groups(
    handle: TargetHandle,
    inspection: Any,
    selection: SimulationSelection,
    adapter: SimulationAdapter,
) -> tuple[tuple[TestRun, ...], ...]:
    """Resolve *selection* to concrete Test Runs, grouped by simulator process."""
    plan = target_test_plan(
        handle, adapter.kind, getattr(inspection, "parameters", {}), eda_tool=inspection.eda_tool
    )
    if isinstance(selection, DefaultSelection):
        runs = plan.default_runs() or group_test_runs(plan, (), None)
        return batch_test_runs(runs, one_process_per_run=not adapter.batches_test_runs)
    if isinstance(selection, SelectedTestRuns):
        return batch_test_runs(selection.runs, one_process_per_run=not adapter.batches_test_runs)
    if not isinstance(selection, NamedTests):
        raise TypeError(f"unsupported Simulation selection: {type(selection).__name__}")
    runs = group_test_runs(plan, selection.names, None)
    return batch_test_runs(runs, one_process_per_run=not adapter.batches_test_runs)


def simulation_target_environment(handle: TargetHandle) -> dict[str, str]:
    """Return the resolved project environment for one Simulation Target."""
    sections = load_test_configuration_field(handle.project_root, "env")
    environment = dict(lookup_target_section(sections, handle.identity) or {})
    return {str(name): str(value) for name, value in environment.items()}


def launch_environment(
    target_environment: Mapping[str, str], variant_environment: Iterable[tuple[str, str]]
) -> dict[str, str]:
    """The simulator process environment: the Target's, then the Test Variant's.

    *variant_environment* is the launch's ``(name, value)`` pairs, applied at
    launch only. The ``tests.toml`` loader refuses a Variant variable the
    Target's ``env`` table also sets, so the two never overlap.
    """
    return {**target_environment, **dict(variant_environment)}


def _launch_environment(
    target_environment: tuple[tuple[str, str], ...], work: PreparedSimulationWork
) -> tuple[tuple[str, str], ...]:
    return tuple(launch_environment(dict(target_environment), work.environment).items())


def target_test_plan(
    handle: TargetHandle,
    adapter: str,
    parameters: Mapping[str, Any],
    *,
    eda_tool: str | None = None,
) -> TargetTestPlan:
    """Build the Test Run plan of one resolved Target from its checkout."""
    return load_target_test_plan(
        handle.project_root,
        handle.selector,
        identity=handle.identity,
        adapter=adapter,
        target_plusargs=plusarg_parameter_names(parameters),
        eda_tool=eda_tool,
    )


def group_test_runs(
    plan: TargetTestPlan, test_names: tuple[str, ...], test_runs: tuple[TestRun, ...] | None
) -> tuple[TestRun, ...]:
    """The Test Runs of one simulator process.

    A caller that resolved concrete Test Runs passes them. Otherwise every
    named Test runs its default Variant at the Default Seed, and an empty
    group is the Target's unnamed invocation.
    """
    if test_runs is None:
        return plan.default_runs_for(test_names)
    if _group_names(test_runs) != test_names:
        raise ValueError("Simulation Test Runs disagree with the group's Test names")
    for run in test_runs:
        plan.require_applicable(run)
    return test_runs


def simulation_plusargs(launch: TestRunLaunch, parameters: Mapping[str, Any]) -> list[str]:
    """Target plusargs, then the process's own arguments (ADR 0072 order).

    A Target plusarg that ``select`` or the ``seed`` template also sets is
    dropped: the rendered argument is the one value the testbench must see.
    Nothing else replaces a Target plusarg. Raises :class:`TestVariantError`
    when a Test Variant argument sets an option that the Target, ``select``,
    the seed, or Booley owns: such a run would launch other inputs than it
    records.
    """
    rendered = _parameter_plusargs(parameters)
    booley_keys = {option_key(argument) for argument in launch.booley_arguments}
    owned = (
        booley_keys
        | RESERVED_VARIANT_OPTIONS.keys()
        | {option_key(f"+{name}") for name in plusarg_parameter_names(parameters)}
    )
    for argument in launch.variant_arguments:
        if option_key(argument) in owned:
            raise TestVariantError(
                f"Test Variant argument {argument!r} sets an option that the Target, "
                "the select template, the seed, or Booley already sets; the launch is refused"
            )
    kept = [value for value in rendered if option_key(value) not in booley_keys]
    return kept + [adapter_argument(argument) for argument in launch.arguments]


def _parameter_plusargs(parameters: Mapping[str, Any]) -> list[str]:
    result: list[str] = []
    for raw_name, raw_spec in parameters.items():
        if not isinstance(raw_spec, Mapping) or raw_spec.get("paramtype") != "plusarg":
            continue
        if "default" not in raw_spec:
            continue
        name = str(raw_name)
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_$]*", name):
            raise ValueError(f"invalid resolved plusarg parameter name: {name!r}")
        value = raw_spec["default"]
        text = "1" if value is True else "0" if value is False else str(value)
        if "\x00" in text:
            raise ValueError(f"resolved plusarg parameter {name!r} contains a NUL byte")
        result.append(f"{name}={text}")
    return result


def _configured_run_cwd(root: Path) -> Path:
    """Freeze the configured source runtime directory for one attempt.

    A templated value keeps its placeholders as ``<name>``: the attempt that
    launches claims the filled directory. A relative literal value is placed inside
    each attempt's Run View.
    """
    return (root / _unfilled_view_run_cwd(root)).resolve()


def _unfilled_view_run_cwd(root: Path) -> str:
    """The configured run directory with each placeholder shown as ``<name>``."""
    shown = unfilled_run_cwd(own_run_cwd(root) or resolve_run_cwd(root))
    view = run_view_cwd(root)
    return f"{shown}/{view}" if view else shown


def _private_run_view_fallback(root: Path) -> Path | None:
    """Return the shared run directory when Run View symlinks fail; ``None`` otherwise."""
    from booley.flows.sim.record.own_run_directory import (
        probe_run_view_symlinks,
        run_view_fallback_warning,
    )

    reason = probe_run_view_symlinks(root)
    if reason is None:
        return None
    shared = configured_run_cwd(root) or "."
    logger.warning("%s", run_view_fallback_warning(shared, reason))
    return root / shared


@contextmanager
def private_run_directory(
    handle: TargetHandle, work: PreparedSimulationWork, attempt_token: str
) -> Iterator[Path]:
    """Yield the directory a private launch runs in; claim and later remove a templated one.

    ``{target}`` is filled as for a Simulation Record; ``{record}``, ``{test}`` and
    ``{attempt}`` take *attempt_token*, which keeps each launch's directory its own.
    """
    root = handle.project_root
    if bad_selftest_requested(os.environ):
        yield root / work.run_cwd
        return
    own = own_run_cwd(root)
    if own is not None:
        fallback = _private_run_view_fallback(root)
        if fallback is not None:
            yield fallback
            return
    configured = own or resolve_run_cwd(root)
    if not parse_run_cwd_template(configured):
        yield root / work.run_cwd
        return
    # Imported here: ``booley.flows.sim.record`` imports this module.
    from booley.flows.sim.record.run_directory import (
        claimed_run_directory,
        expand_run_directory,
        target_run_key,
    )

    run = expand_run_directory(
        configured,
        project_root=root,
        simulation_record_id=attempt_token,
        target_key=target_run_key(handle.selector),
        work_item_key=attempt_token,
        attempt_key=attempt_token,
    )
    identity = {
        "simulation_record_id": attempt_token,
        "work_item_id": attempt_token,
        "attempt_id": attempt_token,
    }
    with claimed_run_directory(run, identity=identity) as path:
        if own is not None:
            cwd = PurePosixPath(run_view_cwd(root) or ".")
            _build_own_run_directory(handle, work, path, cwd)
            yield path / cwd
        else:
            yield path


def _build_own_run_directory(
    handle: TargetHandle, work: PreparedSimulationWork, path: Path, cwd: PurePosixPath
) -> None:
    """Fill the claimed Run View of a private launch (#6424, #6413)."""
    from booley.flows.sim.record.own_run_directory import OwnRunDirectoryError, own_run_directory

    view = own_run_directory(path, handle.project_root, work.runtime_inputs, work.trace_files, cwd)
    try:
        view.build()
    except OwnRunDirectoryError as exc:
        raise ValueError(str(exc)) from exc


def _simulation_run_cwd(
    root: Path,
    work_root: Path,
    *,
    attempt_token: str | None = None,
    configured_run_cwd: Path | None = None,
) -> str:
    if bad_selftest_requested(os.environ):
        if attempt_token is None:
            return "<attempt>"
        return (
            selftest_overlay.doctor_runtime_view_path(root, work_root.parent, attempt_token)
            .relative_to(root)
            .as_posix()
        )
    if configured_run_cwd is None:
        return _unfilled_view_run_cwd(root)
    try:
        return configured_run_cwd.relative_to(root).as_posix() or "."
    except ValueError:
        return str(configured_run_cwd)


def _process_launch_fields(
    handle: TargetHandle,
    adapter: SimulationAdapter,
    parameters: Mapping[str, Any],
    test_names: tuple[str, ...],
    test_runs: tuple[TestRun, ...] | None,
    plusargs_suffix: tuple[str, ...] = (),
    *,
    eda_tool: str | None = None,
) -> dict[str, Any]:
    """The fields of one simulator process that its Test Runs decide.

    Run-time inputs only (ADR 0072): the plusargs, the Test Variant's
    environment, the adapter work seed, the Test Runs and their evidence
    directory. Raises ``ValueError`` for a ``tests.toml`` declaration this
    Target cannot apply.
    """
    plan = target_test_plan(handle, adapter.kind, parameters, eda_tool=eda_tool)
    runs = group_test_runs(plan, test_names, test_runs)
    launch = plan.launch(runs)
    return {
        "adapter": adapter.kind,
        "plusargs": (*simulation_plusargs(launch, parameters), *plusargs_suffix),
        "environment": launch.environment,
        "cocotb_seed": adapter.work_seed(launch.seed),
        "test_runs": runs,
        "artifact_group": adapter.artifact_group(plan, runs),
        "tests": test_names,
    }


def _project_run_fields(root: Path) -> dict[str, Any]:
    """The fields of a simulator process that the Project's configuration decides."""
    passes, fails = resolve_sim_sentinels(root)
    return {
        "max_rundir_bytes": resolve_max_rundir_bytes(root),
        "trace_args": tuple(resolve_trace_args(root)),
        "trace_files": tuple(resolve_trace_files(root)),
        "pass_sentinels": tuple(passes),
        "fail_sentinels": tuple(fails),
        "sim_time_grace_s": resolve_sim_time_grace_s(root),
        "trace_convert_timeout_s": max(1, resolve_sim_trace_convert_timeout_ms(root) // 1000),
    }


def prepare_simulation_work(
    handle: TargetHandle,
    prepared: PreparedSimulationBuild,
    identity: AdapterTransportIdentity,
    options: SimulationOptions,
    *,
    trace: bool,
    trace_mode: str,
    configured_run_cwd: Path | None = None,
    plusargs_suffix: tuple[str, ...] = (),
    test_runs: tuple[TestRun, ...] | None = None,
    adapter: SimulationAdapter | None = None,
) -> PreparedSimulationWork:
    """Shape one prepared build through the shared Simulation adapter contract.

    *test_runs* are this process's concrete Test Runs, aligned with the selected
    Tests; without them each Test runs its default Variant at the Default Seed.
    """
    root = handle.project_root
    resolved_adapter = adapter or _select_adapter(prepared)
    try:
        launch_fields = _process_launch_fields(
            handle,
            resolved_adapter,
            prepared.resolved.parameters,
            identity.selected_tests,
            test_runs,
            plusargs_suffix,
            eda_tool=prepared.eda_tool,
        )
    except ValueError as exc:
        # A tests.toml declaration this Target cannot apply: nothing may launch.
        raise SimulationBuildPreparationError(str(exc)) from exc
    return PreparedSimulationWork(
        build_dir=edam_layer.relpath_for_make(prepared.build_root, root),
        run_cwd=_simulation_run_cwd(
            root,
            prepared.work_root,
            attempt_token=identity.attempt_token,
            configured_run_cwd=configured_run_cwd,
        ),
        timeout_s=max(1, (options.timeout_ms or resolve_sim_timeout_ms(root)) // 1000),
        eda_tool=prepared.eda_tool,
        trace=trace,
        trace_mode=trace_mode,
        trace_scope=prepared.toplevel,
        runtime_inputs=declared_runtime_inputs(prepared.resolved),
        top=prepared.toplevel,
        cocotb_module=prepared.resolved.cocotb_module or "",
        adapter_result_path=str(identity.result_path),
        attempt_token=identity.attempt_token,
        target_identity=identity.target_identity,
        **launch_fields,
        **_project_run_fields(root),
    )


def _preview_work(
    execution: SimulationExecution,
    handle: TargetHandle,
    inspection: Any,
    test_names: tuple[str, ...],
    adapter: SimulationAdapter,
    eda_tool: str,
    rel: str,
    test_runs: tuple[TestRun, ...] | None = None,
) -> PreparedSimulationWork:
    root = handle.project_root
    return PreparedSimulationWork(
        build_dir=rel,
        run_cwd=_simulation_run_cwd(root, root / rel),
        timeout_s=max(1, execution._effective_timeout_ms(handle) // 1000),
        eda_tool=eda_tool,
        trace=execution._options.trace,
        trace_scope=inspection.toplevel,
        runtime_inputs=preview_runtime_inputs(getattr(inspection, "inputs", ())),
        top=inspection.toplevel,
        cocotb_module=str(inspection.flow_options.get("cocotb_module") or ""),
        **_process_launch_fields(
            handle, adapter, inspection.parameters, test_names, test_runs, eda_tool=eda_tool
        ),
        **_project_run_fields(root),
    )


def _preview_exports(
    handle: TargetHandle, names: tuple[str, ...], build_root: Path, test_runs: tuple[TestRun, ...]
) -> list[str]:
    root = handle.project_root
    values = {
        **simulation_target_environment(handle),
        "BOOLEY_TARGET": handle.selector,
        "BOOLEY_TEST_NAMES": " ".join(names),
        "BOOLEY_PROJECT_ROOT": str(root),
        "BOOLEY_RUN_CWD": str(_configured_run_cwd(root)),
        "BOOLEY_BUILD_ROOT": str(build_root),
    }
    if len(names) == 1:
        values["BOOLEY_TEST_NAME"] = names[0]
    values.update(test_run_environment(test_runs))
    return [_export_line(name, value) for name, value in values.items()]


def _artifact_policies(
    handle: TargetHandle, attempt: _Attempt
) -> tuple[TraceArtifactPolicy | None, CompatibilityArtifactPolicy]:
    trace = _trace_artifact_policy(handle, attempt) if attempt.trace_requested else None
    watched = attempt.adapter.compatibility_artifact_root(attempt.work)
    compatibility = CompatibilityArtifactPolicy.capture(watched)
    return trace, compatibility


def _with_cleanup_diagnostic(
    outcome: SimulationTargetOutcome, executed: AdapterAttemptOutcome
) -> SimulationTargetOutcome:
    if executed.error_kind != "cleanup":
        return outcome
    diagnostic = f"artifact_persistence: {executed.error or executed.cleanup_error}"
    return replace(outcome, diagnostics=(*outcome.diagnostics, diagnostic))


def _adapter_failure_outcome(
    handle: TargetHandle,
    attempt: _Attempt,
    executed: AdapterAttemptOutcome,
    build: BuildOutcome,
    started: float,
) -> SimulationTargetOutcome | None:
    adapter_error = _adapter_attempt_error(executed, build)
    if build.failure_kind == "infrastructure":
        return _infrastructure_outcome(handle, attempt, build, "build", "", started)
    if adapter_error is not None:
        return _infrastructure_outcome(
            handle,
            attempt,
            build,
            "artifact_persistence"
            if executed.error_kind == "cleanup" and executed.result is None
            else "adapter_protocol",
            adapter_error,
            started,
        )
    return None


def _infrastructure_outcome(
    handle: TargetHandle,
    attempt: _Attempt,
    build: BuildOutcome,
    kind: str,
    detail: str,
    started: float,
) -> SimulationTargetOutcome:
    """Normalize an infrastructure failure of *kind* that produced no design verdict.

    A ``build`` failure carries its build's reason, report and missing executable;
    any other kind reports *detail*.
    """
    if kind == "build":
        failure = SimulationInfrastructureFailure(
            kind,
            build.reason,
            missing_executable=find_missing_executable(build.output) or "",
            detail=build_failure_report(build, attempt.project_paths),
        )
    else:
        failure = SimulationInfrastructureFailure(kind, detail, detail=detail)
    return SimulationTargetOutcome(
        target=handle.selector,
        target_identity=handle.identity,
        toplevel=attempt.prepared.toplevel,
        eda_tool=attempt.prepared.eda_tool,
        passed=False,
        verdict="error",
        elapsed_s=time.monotonic() - started,
        tests=(),
        builds=(build,),
        infrastructure_failure=failure,
    )


def _adapter_identity(
    handle: TargetHandle,
    prepared: PreparedSimulationBuild,
    test_names: tuple[str, ...],
    adapter: str,
) -> AdapterTransportIdentity:
    token = new_attempt_token()
    result_name = f".a-{token[:24]}.json"
    return AdapterTransportIdentity(
        adapter=adapter,
        attempt_token=token,
        target_identity=handle.identity,
        selected_tests=test_names,
        result_path=prepared.build_root / result_name,
    )


def _adapter_invocation(work: PreparedSimulationWork) -> tuple[str, ...]:
    """Return the adapter's run argv, reporting unsupported adapters as preparation errors."""
    try:
        return tuple(prepare_adapter_invocation(work))
    except UnsupportedSimulationAdapterError as exc:
        raise SimulationBuildPreparationError(str(exc)) from exc


def _published_pass(outcome: SimulationTargetOutcome) -> bool:
    """Whether the Simulation Record publishes every Test Run of *outcome* as passed.

    Not ``outcome.passed``: that also needs the adapter aggregate to pass, which
    a cocotb batch can miss after every test passed (a disk budget tripped at the
    end), while the Test Runs are still published as passed.
    """
    return (
        outcome.infrastructure_failure is None
        and bool(outcome.tests)
        and all(test.passed for test in outcome.tests)
    )


def _group_outcome(
    handle: TargetHandle,
    attempt: _Attempt,
    tests: tuple[SimulationTestOutcome, ...],
    build: BuildOutcome,
    artifacts: tuple[SimulationArtifactEvidence, ...],
    started: float,
    diagnostics: tuple[str, ...] = (),
    adapter_passed: bool | None = None,
) -> SimulationTargetOutcome:
    inconclusive = any(test.inconclusive for test in tests)
    passed = (
        bool(tests)
        and all(test.passed for test in tests)
        and not inconclusive
        and adapter_passed is not False
    )
    elapsed_s = time.monotonic() - started
    failure = _group_infrastructure_failure(tests)
    return SimulationTargetOutcome(
        target=handle.selector,
        target_identity=handle.identity,
        toplevel=attempt.prepared.toplevel,
        eda_tool=attempt.prepared.eda_tool,
        passed=passed,
        verdict=_group_verdict(failure, passed, inconclusive),
        elapsed_s=elapsed_s,
        tests=tests,
        builds=(build,),
        artifacts=artifacts,
        diagnostics=diagnostics,
        infrastructure_failure=failure,
        phase_timings_s=_target_phase_timings(tests, elapsed_s),
    )


def _group_infrastructure_failure(
    tests: tuple[SimulationTestOutcome, ...],
) -> SimulationInfrastructureFailure | None:
    aborted = next((test for test in tests if test.failure_kind == "infrastructure"), None)
    if aborted is None:
        return None
    return SimulationInfrastructureFailure(
        aborted.termination, aborted.reason, detail=aborted.reason
    )


def _group_verdict(failure, passed: bool, inconclusive: bool):
    if failure:
        return "error"
    if passed:
        return "pass"
    return "inconclusive" if inconclusive else "fail"


def _target_phase_timings(
    tests: tuple[SimulationTestOutcome, ...], elapsed_s: float
) -> dict[str, float]:
    phases: dict[str, float] = {}
    for test in tests:
        for name, duration in test.phase_timings_s.items():
            phases[name] = phases.get(name, 0.0) + duration
    phases["unattributed"] = max(0.0, elapsed_s - sum(phases.values()))
    phases["execution_total"] = elapsed_s
    return {name: round(duration, 3) for name, duration in phases.items()}


def _resolve_test_verdict(
    item: Any, adapter: AdapterResult | None, process: SubprocessResult
) -> SimulationVerdict:
    if item:
        return item.verdict
    # A completed result with a trace incident and no per-test row is the
    # pending partial of an unnamed invocation killed mid-conversion: keep
    # the simulation verdict, never timeout or crash.
    sim_finished = (
        adapter is not None
        and adapter.termination == "completed"
        and adapter.trace is not None
        and adapter.trace.status == "incident"
    )
    if sim_finished:
        return _adapter_verdict(adapter)
    # A native adapter that times out writes no per-test entry; its termination
    # (not the wrapper exit status) decides the timeout verdict then.
    if process.timed_out or (adapter is not None and adapter.termination == "timeout"):
        return "timeout"
    if process.returncode < 0:
        return "crash"
    return _adapter_verdict(adapter)


def _test_outcomes(
    handle: TargetHandle,
    attempt: _Attempt,
    process: SubprocessResult,
    build: BuildOutcome,
    adapter: AdapterResult | None,
    output: str,
    logs: tuple[SimulationArtifactEvidence, ...],
    trace: SimulationArtifactEvidence | None,
) -> tuple[SimulationTestOutcome, ...]:
    if build.design_failed:
        name = attempt.test_names[0] if attempt.test_names else handle.selector
        return (_build_failure_test(handle, attempt, process, build, _run_log_for(logs, name)),)
    names = _outcome_names(handle, attempt, adapter)
    by_name = {test.name: test for test in adapter.test_results} if adapter else {}
    custom_sentinels = tuple(
        spec.sentinel for spec in attempt.custom_metrics if spec.sentinel is not None
    )
    results = []
    for index, name in enumerate(names):
        item = by_name.get(name)
        verdict = _resolve_test_verdict(item, adapter, process)
        cycle = cycle_observation(
            output, name, attempt.cycle_sentinels, ignored_sentinels=custom_sentinels
        )
        custom = extract_custom_metrics(
            output, name, attempt.custom_metrics, cycle_sentinels=attempt.cycle_sentinels
        )
        results.append(
            replace(
                _test_outcome(
                    attempt,
                    process,
                    build,
                    adapter,
                    item,
                    name,
                    verdict,
                    cycle,
                    _run_log_for(logs, name),
                    trace if index == 0 else None,
                    adapter.sva_errors if adapter is not None and index == 0 else 0,
                ),
                custom_metrics=custom,
            )
        )
    return tuple(results)


def _outcome_names(
    handle: TargetHandle, attempt: _Attempt, adapter: AdapterResult | None
) -> tuple[str, ...]:
    if adapter and adapter.test_results:
        return tuple(test.name for test in adapter.test_results)
    return attempt.test_names or (attempt.adapter.fallback_test_name(handle.selector),)


def _adapter_verdict(adapter: AdapterResult | None) -> SimulationVerdict:
    if adapter is None:
        return "fail"
    if adapter.passed:
        return "pass"
    return "inconclusive" if adapter.inconclusive else "fail"


def _test_outcome(
    attempt: _Attempt,
    process: SubprocessResult,
    build: BuildOutcome,
    adapter: AdapterResult | None,
    item: Any,
    name: str,
    verdict: SimulationVerdict,
    cycle: tuple[str, int | None],
    log: SimulationArtifactEvidence | None,
    trace: SimulationArtifactEvidence | None,
    sva_errors: int,
) -> SimulationTestOutcome:
    inconclusive = verdict == "inconclusive"
    passed = verdict == "pass" and adapter is not None and sva_errors == 0
    detail, termination, failure_kind, simulator_returncode = _test_termination_evidence(
        item, adapter
    )
    reason = _test_reason(
        detail,
        termination,
        simulator_returncode,
        verdict,
        process,
        inconclusive,
        attempt,
        trace,
        failure_kind,
    )
    return SimulationTestOutcome(
        name=name,
        verdict=verdict,
        passed=passed,
        elapsed_s=item.elapsed_s if item and item.elapsed_s else process.duration_s,
        cycles=cycle[1],
        cycle_status=cycle[0],
        inconclusive=inconclusive,
        termination=termination,
        failure_kind=failure_kind,
        simulator_returncode=simulator_returncode,
        reason=reason,
        sva_errors=sva_errors,
        error_tail="" if passed else reason or _output_tail(attempt, process, build.design_failed),
        timed_out=verdict == "timeout",
        crashed=verdict == "crash",
        build=build,
        artifacts=tuple(item for item in (log, trace) if item is not None),
        run_log_path=log.path if log is not None else "",
    )


def _test_termination_evidence(item, adapter):
    detail = item.detail if item else adapter.detail if adapter else ""
    termination = item.termination if item else adapter.termination if adapter else "completed"
    failure_kind = (
        item.failure_kind
        if item is not None
        and (
            item.failure_kind
            or item.verdict == "pass"
            or (adapter is not None and adapter.failure_kind == "infrastructure")
        )
        else adapter.failure_kind
        if adapter
        else ""
    )
    simulator_returncode = adapter.simulator_returncode if adapter else None
    return detail, termination, failure_kind, simulator_returncode


def _test_reason(
    detail,
    termination,
    simulator_returncode,
    verdict,
    process,
    inconclusive,
    attempt,
    trace,
    failure_kind=None,
) -> str:
    detail = attempt.project_paths.project_text(detail or "")
    if (
        termination != "completed"
        and detail
        and (failure_kind != "infrastructure" or simulator_returncode not in (None, 0))
    ):
        detail = f"{detail} (rc={simulator_returncode})"
    if verdict == "timeout":
        reason = detail or f"TIMEOUT: simulation exceeded {_timeout_ms(process)} ms"
        return (
            f"{reason} (raise --timeout or [flows.sim].timeout_ms "
            "if the test legitimately needs longer)"
        )
    if termination != "completed" and detail:
        return detail
    if verdict == "crash" and not detail:
        return f"simulator process terminated by signal {-process.returncode}"
    if inconclusive and termination == "completed" and not detail:
        return _NO_WAVEFORM if attempt.trace_requested and trace is None else _NO_SENTINEL
    return detail


def _timeout_ms(process: SubprocessResult) -> int:
    return max(1, round(process.duration_s * 1000))


def _build_failure_test(
    handle: TargetHandle,
    attempt: _Attempt,
    process: SubprocessResult,
    build: BuildOutcome,
    log: SimulationArtifactEvidence | None,
) -> SimulationTestOutcome:
    name = attempt.test_names[0] if len(attempt.test_names) == 1 else handle.selector
    return SimulationTestOutcome(
        name=name,
        verdict="elab_error",
        passed=False,
        elapsed_s=process.duration_s,
        error_tail=_output_tail(attempt, process, True),
        elab_failed=True,
        build=build,
        artifacts=(log,) if log is not None else (),
        run_log_path=log.path if log is not None else "",
    )


def _run_log_for(
    artifacts: tuple[SimulationArtifactEvidence, ...], name: str
) -> SimulationArtifactEvidence | None:
    return next(
        (item for item in artifacts if item.kind == "live_run_log" and name in item.test_names),
        None,
    )


def _persist_run_logs(attempt: _Attempt, output: str) -> tuple[SimulationArtifactEvidence, ...]:
    """Keep the final run log of a plain launch; a coverage Test Run keeps none."""
    if attempt.coverage is not None:
        return ()
    build_root = attempt.prepared.build_root
    try:
        live_path = write_run_log(build_root, output)
        live = validate_fresh_artifact(live_path, roots=(build_root,), before=None)
    except (OSError, ArtifactValidationError) as exc:
        raise SimulationArtifactPersistenceError(f"could not preserve run log: {exc}") from exc
    live_evidence = SimulationArtifactEvidence(
        "live_run_log", str(live.path), live.size, attempt.test_names
    )
    return (live_evidence,)


def _trace_artifact(
    attempt: _Attempt, adapter: AdapterResult | None, trace_policy: TraceArtifactPolicy | None
) -> tuple[SimulationArtifactEvidence | None, str | None]:
    trace = adapter.trace if adapter is not None else None
    if trace_policy is None or trace is None or trace.status != "ok":
        return None, None
    try:
        evidence = trace_policy.validate_reported(trace.path)
    except ArtifactValidationError as exc:
        return None, str(exc)
    return (
        SimulationArtifactEvidence(
            "trace",
            str(evidence.path),
            evidence.size,
            attempt.test_names,
            trace.top_scope,
            trace.signal_count,
            trace.total_ticks,
            trace.warnings,
        ),
        None,
    )


def _reconcile_trace(
    handle: TargetHandle,
    attempt: _Attempt,
    adapter: AdapterResult | None,
    trace_policy: TraceArtifactPolicy | None,
) -> tuple[SimulationArtifactEvidence | None, AdapterResult | None]:
    trace, trace_error = _trace_artifact(attempt, adapter, trace_policy)
    if attempt.trace_requested and trace is None and adapter is not None:
        if adapter.passed:
            adapter = _missing_trace_result(adapter, trace_error=trace_error)
        elif trace_error is not None:
            adapter = _attach_trace_rejection(adapter, trace_error)
    if attempt.trace_requested and trace is None and _is_artifact_failure(adapter):
        assert trace_policy is not None, "a requested trace always has a policy"
        adapter = _with_trace_diagnosis(
            adapter, _trace_candidates_clause(handle, attempt, trace_policy)
        )
    return trace, adapter


def _compatibility_artifacts(
    attempt: _Attempt, policy: CompatibilityArtifactPolicy
) -> tuple[SimulationArtifactEvidence, ...]:
    return tuple(
        SimulationArtifactEvidence(kind, str(item.path), item.size, attempt.test_names)
        for kind, item in policy.current()
    )


def _trace_artifact_policy(handle: TargetHandle, attempt: _Attempt) -> TraceArtifactPolicy:
    run_cwd = Path(attempt.work.run_cwd)
    if not run_cwd.is_absolute():
        run_cwd = handle.project_root / run_cwd
    return TraceArtifactPolicy.capture(
        run_cwd=run_cwd, build_root=attempt.prepared.build_root, patterns=attempt.work.trace_files
    )


def _rejected_trace_detail(trace_error: str) -> str:
    return f"reported trace artifact failed validation: {trace_error}"


def _missing_trace_result(
    adapter: AdapterResult, *, trace_error: str | None = None
) -> AdapterResult:
    detail = (
        f"the simulation passed, but {_rejected_trace_detail(trace_error)}"
        if trace_error is not None
        else _NO_WAVEFORM + _NO_WAVEFORM_REMEDY
    )
    tests = tuple(
        replace(test, verdict="inconclusive", detail=detail) if test.verdict == "pass" else test
        for test in adapter.test_results
    )
    return replace(
        adapter,
        passed=False,
        inconclusive=True,
        failure_kind="artifact",
        detail=detail,
        test_results=tests,
    )


def _attach_trace_rejection(adapter: AdapterResult, trace_error: str) -> AdapterResult:
    diagnostic = _rejected_trace_detail(trace_error)
    fallback = f"{_NO_SENTINEL}; {diagnostic}"
    tests = tuple(
        replace(test, detail=fallback)
        if test.verdict == "inconclusive" and not test.detail
        else test
        for test in adapter.test_results
    )
    detail = fallback if adapter.inconclusive and not adapter.detail else adapter.detail
    return replace(
        adapter, detail=detail, test_results=tests, diagnostics=(*adapter.diagnostics, diagnostic)
    )


def _is_artifact_failure(adapter: AdapterResult | None) -> TypeGuard[AdapterResult]:
    return adapter is not None and adapter.failure_kind == "artifact"


def _trace_candidates_clause(
    handle: TargetHandle, attempt: _Attempt, trace_policy: TraceArtifactPolicy
) -> str:
    """Name waveform files this attempt wrote that no trace setting declared.

    Empty when the run left none behind (no claim is better than a guess).
    """
    root = handle.project_root
    work_dir = Path(attempt.work.work_dir or attempt.work.build_dir)
    work_dir = (work_dir if work_dir.is_absolute() else root / work_dir).resolve()
    owned = attempt.adapter.owned_trace_paths(work_dir, trace_policy.run_cwd)
    ignored = (BooleyPaths.for_checkout(root).path(BUILD).resolve(),)
    listed, omitted = trace_policy.fresh_candidates(
        owned=owned, ignored_dirs=ignored, limit=_MAX_TRACE_CANDIDATES
    )
    if not listed:
        return ""
    names = [_candidate_display(path, trace_policy.run_cwd) for path in listed]
    if omitted:
        names.append(f"+{omitted} more")
    return "; waveform files created or changed by this run (listed, not adopted): " + ", ".join(
        names
    )


def _candidate_display(path: Path, run_cwd: Path) -> str:
    """Render *path* relative to the run cwd when inside it (a ``trace_files`` form)."""
    try:
        return path.relative_to(run_cwd).as_posix()
    except ValueError:
        return path.as_posix()


def _with_trace_diagnosis(adapter: AdapterResult, clause: str) -> AdapterResult:
    """Append *clause* to every inconclusive detail, keeping the backend text first."""
    if not clause:
        return adapter
    tests = tuple(
        replace(test, detail=test.detail + clause) if test.verdict == "inconclusive" else test
        for test in adapter.test_results
    )
    return replace(adapter, detail=adapter.detail + clause, test_results=tests)


def cycle_observation(
    output: str,
    name: str,
    configured_sentinels: tuple[str, ...],
    *,
    ignored_sentinels: Sequence[str] = (),
) -> tuple[str, int | None]:
    """Classify the Cycle Count records of *output* for test *name*.

    Returns ``(status, count)``. Statuses: ``observed`` (one named record),
    ``legacy`` (one unnamed record), ``duplicate``, ``wrong_test`` (records
    name only other tests), ``missing`` and ``malformed`` (a count that is not
    ASCII digits, or an empty record with no valid record of its own). Only
    ``observed`` and ``legacy`` carry a count.
    """
    # A line matches the longest sentinel it contains, so a sentinel that is a
    # prefix of another cannot swallow its longer sibling.
    sentinels = sorted(configured_sentinels or (_DEFAULT_CYCLE_SENTINEL,), key=len, reverse=True)
    records = _cycle_records(output, sentinels, ignored_sentinels)
    named = [parts for parts in records if len(parts) >= 2 and " ".join(parts[:-1]) == name]
    legacy = [parts[0] for parts in records if len(parts) == 1]
    if len(named) == 1:
        return _counted("observed", named[0][-1])
    if len(named) > 1 or len(legacy) > 1:
        return "duplicate", None
    if len(legacy) == 1:
        return _counted("legacy", legacy[0])
    if any(not parts for parts in records):
        return "malformed", None
    return ("wrong_test" if records else "missing"), None


def _counted(status: str, count: str) -> tuple[str, int | None]:
    """Return *status* with the integer *count*, or ``malformed`` unless it is ASCII digits."""
    if _CYCLE_COUNT_RE.fullmatch(count) is None:
        return "malformed", None
    return status, int(count)


def _cycle_records(
    output: str, sentinels: Sequence[str], ignored_sentinels: Sequence[str] = ()
) -> list[list[str]]:
    candidates: list[tuple[str, bool]] = [(value, True) for value in sentinels]
    candidates.extend((value, False) for value in ignored_sentinels if value)
    candidates.sort(key=lambda item: len(item[0]), reverse=True)
    records: list[list[str]] = []
    for line in output.splitlines():
        matched = next(((value, keep) for value, keep in candidates if value in line), None)
        if matched is not None and matched[1]:
            records.append(line.split(matched[0], 1)[1].strip().split())
    return records


def _attach_group_telemetry(
    tests: tuple[SimulationTestOutcome, ...],
    attempt: _Attempt,
    process: SubprocessResult,
    build: BuildOutcome,
    output: str,
    result_processing_s: float,
) -> tuple[SimulationTestOutcome, ...]:
    if not tests:
        return tests
    build_s = parse_build_seconds(output)
    run_s = parse_run_seconds(output)
    if run_s is None:
        run_s = max(0.0, process.duration_s - build_s) if build.passed else 0.0
    phases = {
        "setup": round(attempt.setup_s, 3),
        "pre_sim": 0.0,
        "build": round(build_s, 3),
        "run": round(run_s, 3),
        "result_processing": round(result_processing_s, 3),
    }
    first = replace(
        tests[0],
        build_s=build_s,
        phase_timings_s=phases,
        resources=process_resources(output, process),
    )
    return (first, *tests[1:])


def _output_tail(attempt: _Attempt, process: SubprocessResult, build_failed: bool) -> str:
    combined = process.stdout + ("\n" + process.stderr if process.stderr else "")
    source = combined if build_failed or not process.stdout.strip() else process.stdout
    return attempt.project_paths.project_text("\n".join(source.strip().splitlines()[-50:]))


def parse_build_seconds(output: str) -> float:
    """Extract build wall time from the millisecond marker."""
    milliseconds = _BUILD_MILLISECONDS_RE.search(output)
    return int(milliseconds.group(1)) / 1000 if milliseconds else 0.0


def parse_run_seconds(output: str) -> float | None:
    """Extract the wrapper's high-resolution run-half duration, when present."""
    matches = _RUN_STAGE_RE.findall(output)
    return int(matches[-1]) / 1000 if matches else None


def parse_sim_cpu_seconds(output: str) -> tuple[float, float] | None:
    """Extract simulator-child user and system CPU seconds, when supported."""
    matches = _SIM_CPU_RE.findall(output)
    if not matches:
        return None
    user_s, system_s = matches[-1]
    return float(user_s), float(system_s)


def process_resources(output: str, process: SubprocessResult) -> dict[str, float | int | None]:
    """Normalize process-tree and simulator-child resource observations."""
    resources: dict[str, float | int | None] = {
        "command_peak_rss_mb": process.peak_rss_mb,
        "command_oom_kill_delta": process.oom_kill_delta,
    }
    cpu = parse_sim_cpu_seconds(output)
    if cpu is not None:
        resources["simulation_user_cpu_s"] = round(cpu[0], 6)
        resources["simulation_system_cpu_s"] = round(cpu[1], 6)
    return resources


__all__ = ["PreparedOrdinaryGroup", "SimulationExecution"]
