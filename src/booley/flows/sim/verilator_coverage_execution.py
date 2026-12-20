"""Production Simulation execution adapter for Verilator-native coverage."""

from __future__ import annotations

import functools
import hashlib
import os
import posixpath
import re
import shlex
import stat
import uuid
from collections.abc import Callable, Iterator, Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from types import MappingProxyType
from typing import Any, cast

from fusesoc.vlnv import Vlnv

from booley.core.directories import make_directories
from booley.flows import source_paths
from booley.flows.base import DEFAULT_TIMEOUT_S, SubprocessResult
from booley.flows.job_estimates import sim_resource_flags
from booley.flows.job_resources import resolved_source_bytes
from booley.flows.sim.adapter_contract import PreparedSimulationWork
from booley.flows.sim.build import PreparedSimulationBuild, SimulationBuildPreparationError
from booley.flows.sim.build_session import (
    SimulationBuildSlotError,
    project_compile_surface,
    resolve_target_compile_surface,
    snapshot_build_inputs,
    verify_existing_build_inputs,
)
from booley.flows.sim.config import resolve_pre_sim_commands
from booley.flows.sim.coverage_record import CoverageFinding
from booley.flows.sim.custom_metrics import CustomSimMetricsError
from booley.flows.sim.execution.attempt import ProcessInvoker
from booley.flows.sim.execution.contract import (
    CoverageBuildVariant,
    CoverageRunStep,
    PreSimEvidence,
    SimulationOptions,
    SimulationTargetOutcome,
    pre_sim_failure_message,
)
from booley.flows.sim.execution.engine import (
    BUILD_LEASE_ENDED,
    PreparedOrdinaryGroup,
    SimulationExecution,
    private_run_directory,
    simulation_target_environment,
    target_test_plan,
)
from booley.flows.sim.execution.freshness import (
    ArtifactStamp,
    ArtifactValidationError,
    snapshot_artifact,
)
from booley.flows.sim.execution.pre_sim import run_immutable_pre_sim, run_pre_sim_commands
from booley.flows.sim.live_progress import observe_stage
from booley.flows.target_test_plan_loading import simulation_adapter_kind
from booley.flows.terminal_progress import announce_unit
from booley.flows.test_runs import TestRun
from booley.fusesoc.core_schema import core_target_coverage_errors, coverage_target_metadata_errors
from booley.fusesoc.target_sources import canonical_project_path
from booley.runtime.sandbox_apply import UNKNOWN_SANDBOX_STEPS
from booley.targets.catalog import TargetCatalog, TargetCompileSurface
from booley.targets.domain import FuseSocError, TargetHandle, TargetInput, TargetInspection

from .coverage_record import SimulationVerdict
from .verilator_coverage import (
    PINNED_VERILATOR,
    VERILATOR_COVERAGE_INSTRUMENTATION,
    CoverageCollectionRequest,
    CoverageCollectionResult,
    CoverageHarness,
    CoverageSource,
    CoverageTarget,
    SelectedCoverageRun,
    SimulationBuildRequest,
    SimulationBuildResult,
    SimulationBuildVariant,
    SimulationCommandRequest,
    SimulationCommandResult,
    SimulationRunRequest,
    SimulationRunResult,
    VerilatorCollectorIdentity,
    collect,
    coverage_build_warning_hint,
)

_PROVENANCE_PATH = Path("/usr/local/share/verilator/BOOLEY-SOURCE.txt")
_VERSION_RE = re.compile(r"\bVerilator (?P<version>[0-9]+\.[0-9]+)\b")


class _PreSimStateChangedError(SimulationBuildSlotError):
    """A Pre-Sim firing changed protected coverage state."""


@dataclass(frozen=True)
class _PreSimSnapshot:
    """Protected coverage state captured immediately before one Project hook."""

    compile_surface: TargetCompileSurface
    compile_hashes: Mapping[str, str]
    build_inputs: Mapping[str, str]
    image: tuple[tuple[str, int, int, str], ...]
    raw: ArtifactStamp | None
    hook: ArtifactStamp | None


@contextmanager
def _coverage_run_directory(
    handle: TargetHandle, attempt_run_cwd: Path | None, work: PreparedSimulationWork
) -> Iterator[Path]:
    """Yield the directory a coverage attempt runs in, claiming a Run View when direct."""
    if attempt_run_cwd is not None:
        yield attempt_run_cwd
        return
    with private_run_directory(handle, work, uuid.uuid4().hex[:12]) as run_cwd:
        yield run_cwd


class VerilatorCoverageExecution:
    """Bind the collector port to Booley's ordinary build and run adapters."""

    def __init__(
        self,
        handle: TargetHandle,
        *,
        invoke: ProcessInvoker,
        options: SimulationOptions,
        provenance_path: Path | None = None,
        pre_sim_commands: tuple[str, ...] | None = None,
    ) -> None:
        self._handle = handle
        self._invoke = invoke
        self._options = options
        self._provenance_path = provenance_path or _PROVENANCE_PATH
        self._pre_sim_commands = pre_sim_commands
        self._prepared: PreparedSimulationBuild | None = None
        self._group: PreparedOrdinaryGroup | None = None
        self._artifact_paths: tuple[Path, ...] = ()
        self._attempt_run_cwd: Path | None = None
        self._bundle_bound = False
        self._evidence_root: Path | None = None
        self._verify_bundle: Callable[[], None] | None = None
        # Size of the resolved Target's files, labelled on every later command.
        self._source_bytes: int | None = None
        # Set by ``retaining_build_lease``; ``build`` then enters its group here.
        self._retained_lease: ExitStack | None = None
        # Whether the successful build's slot lease is still held for an unbound run.
        self._lease_held = False

    @contextmanager
    def retaining_build_lease(self) -> Iterator[None]:
        """Keep each build's slot lease until the context ends, then prune the slot.

        The caller copies the built image inside the context. A run that is
        not bound to a Simulator Bundle must also happen inside it: without
        it the slot lease ends when ``build`` returns, and ``run`` refuses.
        """
        with ExitStack() as stack:
            self._retained_lease = stack
            try:
                yield
            finally:
                self._retained_lease = None
                self._lease_held = False

    def build(self, request: SimulationBuildRequest) -> SimulationBuildResult:
        """Prepare and compile the collector-selected isolated build variant."""
        observe_stage(self._handle.selector, "preparing")
        self._prepared = None
        self._group = None
        self._artifact_paths = ()
        self._lease_held = False
        self._attempt_run_cwd = None
        self._bundle_bound = False
        self._evidence_root = None
        self._verify_bundle = None
        self._source_bytes = None
        if request.target.identity != self._handle.identity:
            return SimulationBuildResult(False, "coverage Target identity does not match handle")
        identity, version_output = self._collector_identity()
        if identity is None:
            return SimulationBuildResult(False, version_output, infrastructure_error=True)
        try:
            with ExitStack() as local:
                retained = self._retained_lease
                stack = retained if retained is not None else local
                return self._build_group(stack, request, identity)
        except (SimulationBuildPreparationError, FuseSocError) as exc:
            return SimulationBuildResult(False, str(exc))
        except (SimulationBuildSlotError, CustomSimMetricsError) as exc:
            return SimulationBuildResult(False, str(exc), infrastructure_error=True)

    def _build_group(
        self,
        stack: ExitStack,
        request: SimulationBuildRequest,
        collector: VerilatorCollectorIdentity,
    ) -> SimulationBuildResult:
        """Build the coverage variant as an ordinary group held open on *stack*."""
        execution = SimulationExecution(
            invoke=self._launch_invoke, options=replace(self._options, trace=request.variant.trace)
        )
        variant = CoverageBuildVariant(request.variant.name, request.instrumentation)
        group = stack.enter_context(execution.ordinary_group(self._handle, (), coverage=variant))
        build = group.compile()
        if not build.passed:
            return _failed_build_result(group.finish_build_failure(), collector)
        if not group.artifact_paths:
            # A killed or nonzero compiler process authorizes no image: the plain run's refusal.
            return SimulationBuildResult(
                False,
                "successful build has no authenticated image",
                collector,
                infrastructure_error=True,
            )
        prepared = group.prepared
        self._prepared = prepared
        self._artifact_paths = group.artifact_paths
        self._group = group
        self._source_bytes = resolved_source_bytes(prepared.resolved)
        self._lease_held = self._retained_lease is not None
        return SimulationBuildResult(True, build.output or build.reason, collector)

    def run(self, request: SimulationRunRequest) -> SimulationRunResult:
        """Run one selected test in one process through the ordinary launch path."""
        assert self._group is not None, "a coverage run follows a successful build"
        try:
            return self._run_prepared(request, self._group)
        except SimulationBuildSlotError as exc:
            return _launch_failure(exc)

    def set_pre_sim_evidence_sink(self, sink: Callable[[PreSimEvidence], None]) -> None:
        """Install an attempt-owned publisher before any coverage run starts."""
        self._pre_sim_evidence_sink = sink

    def pin_generation(self, holder: Path) -> Mapping[str, str]:
        """Pin the last build's generation to *holder* while its build lease is held."""
        assert self._group is not None, "a built coverage group has a generation"
        return self._group.pin_generation(holder)

    def build_recovery_document(self) -> Mapping[str, object]:
        """Return the ``booley.simulation-build-execution/v1`` evidence of the last build."""
        assert self._group is not None, "a built coverage group has build recovery evidence"
        return self._group.build_recovery_document()

    def check_collector_identity(self) -> SimulationBuildResult:
        """Verify the pinned Verilator collector without acquiring a build slot."""
        identity, version_output = self._collector_identity()
        if identity is None:
            return SimulationBuildResult(False, version_output, infrastructure_error=True)
        return SimulationBuildResult(True, collector=identity)

    def bind_recovered_bundle(
        self,
        bundle_root: Path,
        executable_paths: tuple[Path, ...],
        build_execution: Mapping[str, object],
        *,
        trace: bool,
    ) -> SimulationBuildResult:
        """Bind a verified Simulator Bundle recovered from disk without recompiling."""
        checked = self.check_collector_identity()
        if not checked.success:
            return checked
        if not executable_paths:
            raise SimulationBuildSlotError("recovered coverage build has no simulator executable")
        execution = SimulationExecution(
            invoke=self._launch_invoke, options=replace(self._options, trace=trace)
        )
        variant = CoverageBuildVariant(
            SimulationBuildVariant(trace=trace, coverage=True).name,
            VERILATOR_COVERAGE_INSTRUMENTATION,
        )
        with execution.ordinary_group(self._handle, (), coverage=variant) as group:
            group.bind_authenticated_bundle(build_execution)
        self._group = group
        self._prepared = replace(group.prepared, work_root=bundle_root, build_root=bundle_root)
        self._artifact_paths = executable_paths
        self._source_bytes = resolved_source_bytes(group.prepared.resolved)
        self._lease_held = False
        self._bundle_bound = False
        return checked

    def _run_prepared(
        self, request: SimulationRunRequest, built: PreparedOrdinaryGroup
    ) -> SimulationRunResult:
        if not (self._bundle_bound or self._lease_held):
            raise SimulationBuildSlotError(BUILD_LEASE_ENDED)
        prepared = self._prepared
        assert prepared is not None, "a built group has a prepared image"
        runs = None if request.test.run is None else (request.test.run,)
        group = built.for_work_item(
            (request.test.name,),
            runs,
            coverage=CoverageRunStep(request.argv_suffix, request.environment),
        )
        _prepare_artifact_directories(request)
        evidence_root = self._evidence_root or prepared.build_root
        with _coverage_run_directory(self._handle, self._attempt_run_cwd, group.work) as run_cwd:
            work = replace(group.work, run_cwd=str(run_cwd))
            fired: list[PreSimEvidence] = []
            try:
                pre_sim = self._fire_pre_sim(request, prepared, work, evidence_root, fired)
            except _PreSimStateChangedError as exc:
                return SimulationRunResult(
                    "inconclusive",
                    f"coverage image verification failed: {exc}",
                    fired[0] if fired else None,
                    infrastructure_error=True,
                )
            if pre_sim is not None and pre_sim.status != "passed":
                return SimulationRunResult(
                    "elab_error",
                    pre_sim_failure_message(pre_sim.status, pre_sim.detail),
                    pre_sim,
                    infrastructure_error=pre_sim.status == "spawn_error",
                )
            if self._verify_bundle is not None:
                # Pre-Sim Commands and the run before this one could change the bundle.
                self._verify_bundle()
            result = _launch_run(group, prepared.build_root, evidence_root, run_cwd)
            return replace(result, pre_sim=pre_sim)

    def _fire_pre_sim(
        self,
        request: SimulationRunRequest,
        prepared: PreparedSimulationBuild,
        work: PreparedSimulationWork,
        evidence_root: Path,
        fired: list[PreSimEvidence],
    ) -> PreSimEvidence | None:
        """Fire once for this Test Run under the coverage guard, keeping any evidence."""
        fire = functools.partial(
            run_pre_sim_commands,
            self._handle,
            test_names=(request.test.name,),
            test_runs=work.test_runs,
            build_root=evidence_root,
            eda_tool=prepared.eda_tool,
            timeout_s=DEFAULT_TIMEOUT_S,
            simulator_environment=simulation_target_environment(self._handle),
            commands=self._commands(),
            run_cwd=Path(work.run_cwd),
            working_directory=self._handle.project_root,
            resource_flags=sim_resource_flags(coverage=True, trace=work.trace),
        )
        return run_immutable_pre_sim(
            fire,
            publish=functools.partial(self._publish_pre_sim, fired),
            guard=functools.partial(
                _coverage_pre_sim_guard, self._handle, prepared, request, self._artifact_paths
            ),
        )

    def _publish_pre_sim(self, fired: list[PreSimEvidence], evidence: PreSimEvidence) -> None:
        fired.append(evidence)
        sink = getattr(self, "_pre_sim_evidence_sink", None)
        if sink is not None:
            sink(evidence)

    def _launch_invoke(self, command: list[str], **kwargs: Any) -> SubprocessResult:
        """The current invoker, in the Project root unless the caller names a directory."""
        return self._invoke(command, **{"cwd": self._handle.project_root, **kwargs})

    def _commands(self) -> tuple[str, ...]:
        if self._pre_sim_commands is not None:
            return self._pre_sim_commands
        return tuple(resolve_pre_sim_commands(self._handle.project_root))

    def command(self, request: SimulationCommandRequest) -> SimulationCommandResult:
        """Run one collector utility in its requested artifact directory."""
        observe_stage(self._handle.selector, "postprocessing", source_bytes=self._source_bytes)
        announce_unit(f"coverage: {request.argv[0]}", target=self._handle.selector)
        make_directories(request.output_path.parent)
        script = f"cd {shlex.quote(str(request.cwd))}\nexec {shlex.join(request.argv)}"
        result = self._invoke(["sh", "-c", script], timeout=DEFAULT_TIMEOUT_S)
        return SimulationCommandResult(
            result.returncode,
            result.stdout,
            result.stderr,
            oom_killed=result.oom_killed,
            host_oom_kill=result.host_oom_kill,
            oom_context=result.oom_context,
        )

    def authenticated_image(self) -> tuple[Path, tuple[Path, ...]]:
        """Expose only the exact leased image authorized by the successful build."""
        prepared = self._prepared
        if prepared is None:
            raise SimulationBuildSlotError("coverage simulator image is not authorized")
        if not self._artifact_paths:
            raise SimulationBuildSlotError("coverage simulator image has no artifacts")
        return prepared.build_root, self._artifact_paths

    def bind_authenticated_attempt(
        self,
        bundle_root: Path,
        evidence_root: Path,
        run_cwd: Path,
        verify_bundle: Callable[[], None],
    ) -> None:
        """Execute from the record's bundle, writing only to *evidence_root*.

        *verify_bundle* runs before every launch, after the run's Pre-Sim Commands.
        """
        prepared = self._prepared
        if prepared is None:
            raise SimulationBuildSlotError("coverage simulator image is not authorized")
        try:
            rebound_paths = tuple(
                bundle_root / path.relative_to(prepared.build_root)
                for path in self._artifact_paths
            )
        except ValueError as exc:
            raise SimulationBuildSlotError("coverage image escapes its authorized root") from exc
        self._prepared = replace(prepared, work_root=bundle_root, build_root=bundle_root)
        self._artifact_paths = rebound_paths
        self._attempt_run_cwd = run_cwd
        self._evidence_root = evidence_root
        self._verify_bundle = verify_bundle
        self._bundle_bound = True

    def _collector_identity(self) -> tuple[VerilatorCollectorIdentity | None, str]:
        version = self._invoke(["verilator", "--version"], timeout=30)
        output = version.stdout + ("\n" + version.stderr if version.stderr else "")
        match = _VERSION_RE.search(output)
        expected = f"{PINNED_VERILATOR.tag} @ {PINNED_VERILATOR.commit}"
        guidance = f"recreate the Sandbox on a rebuilt Sandbox Image: {UNKNOWN_SANDBOX_STEPS}"
        if version.returncode != 0 or version.timed_out or match is None:
            message = (
                "Verilator coverage collector version could not be determined "
                f"(expected {expected}); {guidance}"
            )
            return None, f"{message}\n\n{output}".strip()
        expected_version = PINNED_VERILATOR.tag.removeprefix("v")
        if match["version"] != expected_version:
            message = (
                f"Verilator {match['version']} is not the pinned coverage collector "
                f"(expected {expected}); {guidance}"
            )
            return None, f"{message}\n\n{output}".strip()
        try:
            provenance = self._provenance_path.read_text(encoding="utf-8")
        except OSError as exc:
            return None, (
                "Verilator coverage collector provenance is unavailable "
                f"(expected {expected}); {guidance}: {exc}"
            )
        if PINNED_VERILATOR.commit not in provenance:
            message = (
                "Verilator coverage collector provenance does not match the pinned collector "
                f"(expected {expected}); {guidance}"
            )
            return None, f"{message}\n\n{provenance}".strip()
        return PINNED_VERILATOR, output


def prepare_coverage_collection(
    handle: TargetHandle,
    *,
    selected_tests: tuple[str, ...],
    artifact_root: Path,
    trace: bool = False,
    test_runs: tuple[TestRun, ...] | None = None,
) -> CoverageCollectionRequest:
    """Project one resolved Target into the collector's policy-free request.

    *test_runs* are the concrete Test Runs to collect, one simulator process
    each; several may be runs of one selected Test. Without them every
    selected Test runs its default Test Variant at the Default Seed.

    Raises :class:`ValueError` for a Target coverage cannot collect, and for
    Test Runs that are not exactly runs of *selected_tests*.
    """
    coverage_errors = core_target_coverage_errors(handle.core_file, handle.name)
    if coverage_errors:
        raise ValueError("; ".join(coverage_errors))
    catalog = TargetCatalog.build(handle.project_root)
    inspection = catalog.inspect(handle)
    if inspection.eda_tool != "verilator":
        raise ValueError("Verilator-native coverage requires a Verilator sim Target")
    resolved_errors = _resolved_coverage_errors(inspection, handle.name)
    if resolved_errors:
        raise ValueError("; ".join(resolved_errors))
    metadata = _coverage_metadata(inspection)
    harness = _coverage_harness(inspection)
    hooks = cast(tuple[str, ...], metadata.get("custom_main_hooks", ()))
    reset_included = cast(bool, metadata.get("reset_included", True))
    return CoverageCollectionRequest(
        target=CoverageTarget(
            identity=handle.identity,
            selector=handle.selector,
            toplevel=inspection.toplevel,
            harness=harness,
            sources=_coverage_sources(catalog, handle, inspection),
            custom_main_hooks=hooks,
        ),
        selected_tests=_selected_runs(handle, inspection, selected_tests, test_runs),
        artifact_root=artifact_root,
        trace=trace,
        reset_included=reset_included,
    )


def _selected_runs(
    handle: TargetHandle,
    inspection: TargetInspection,
    selected_tests: tuple[str, ...],
    test_runs: tuple[TestRun, ...] | None,
) -> tuple[SelectedCoverageRun, ...]:
    """One collector process per Test Run, in the order the Coverage Record records them."""
    if test_runs is None and not selected_tests:
        return ()
    if test_runs is None:
        adapter = simulation_adapter_kind(inspection.eda_tool, inspection.flow_options)
        plan = target_test_plan(
            handle, adapter, inspection.parameters, eda_tool=inspection.eda_tool
        )
        test_runs = plan.default_runs_for(selected_tests)
    names = [run.name for run in test_runs]
    tests = tuple(dict.fromkeys(run.test for run in test_runs))
    if len(set(names)) != len(names) or set(tests) != set(selected_tests) or None in tests:
        raise ValueError(
            f"coverage Test Runs of {handle.selector} must be distinct runs of exactly "
            "the selected Tests"
        )
    return tuple(SelectedCoverageRun(str(run.test), run) for run in test_runs)


def collect_target_coverage(
    handle: TargetHandle,
    *,
    selected_tests: tuple[str, ...],
    artifact_root: Path,
    invoke: ProcessInvoker,
    options: SimulationOptions,
    test_runs: tuple[TestRun, ...] | None = None,
) -> CoverageCollectionResult:
    """Collect a Target through the same build and adapter stack as Simulation.

    *test_runs* are the concrete Test Runs to collect; without them every
    selected Test runs its default Test Variant at the Default Seed.
    """
    request = prepare_coverage_collection(
        handle,
        selected_tests=selected_tests,
        artifact_root=artifact_root,
        trace=options.trace,
        test_runs=test_runs,
    )
    execution = VerilatorCoverageExecution(handle, invoke=invoke, options=options)
    with execution.retaining_build_lease():
        return collect(request, execution)


def _coverage_metadata(inspection: TargetInspection) -> Mapping[str, object]:
    booley = inspection.flow_options.get("booley")
    if not isinstance(booley, Mapping):
        return MappingProxyType({})
    coverage = booley.get("coverage")
    return coverage if isinstance(coverage, Mapping) else MappingProxyType({})


def _resolved_coverage_errors(inspection: TargetInspection, target_name: str) -> list[str]:
    """Validate FuseSoC's effective recipe after inheritance and flag resolution."""
    booley = inspection.flow_options.get("booley")
    if not isinstance(booley, Mapping) or "coverage" not in booley:
        return []
    coverage = booley["coverage"]
    if isinstance(coverage, Mapping):
        coverage = dict(coverage)
        hooks = coverage.get("custom_main_hooks")
        if isinstance(hooks, tuple):
            coverage["custom_main_hooks"] = list(hooks)
    return coverage_target_metadata_errors(coverage, f"targets.{target_name}.flow_options.booley")


def _coverage_harness(inspection: TargetInspection) -> CoverageHarness:
    if inspection.flow_options.get("cocotb_module"):
        return "cocotb"
    if any(item.file_type in {"cppSource", "cSource"} for item in inspection.inputs):
        return "custom_main"
    if any("tb" in item.tags and _is_hdl(item) for item in inspection.inputs):
        return "hdl_testbench"
    return "generated_main"


def _is_hdl(item: TargetInput) -> bool:
    return (
        item.file_type in {"verilogSource", "systemVerilogSource", "vhdlSource", "vhdlSource-2008"}
        and not item.is_include
    )


def _coverage_source(item: TargetInput) -> CoverageSource:
    return CoverageSource(
        native_path=item.path, path=item.path, kind="testbench" if "tb" in item.tags else "rtl"
    )


def _coverage_sources(
    catalog: TargetCatalog, handle: TargetHandle, inspection: TargetInspection
) -> tuple[CoverageSource, ...]:
    sources = [_coverage_source(item) for item in inspection.inputs if _is_hdl(item)]
    compiled_paths = {posixpath.normpath(source.path.replace("\\", "/")) for source in sources}
    seen_headers: set[tuple[str, str]] = set()
    root = handle.project_root.resolve()
    core_roots = source_paths.core_files_roots(catalog, handle, include_providers=False)
    for item in inspection.inputs:
        if not item.is_include or item.file_type in {"cSource", "cppSource"}:
            continue
        for header in _exported_header_sources(item, root, core_roots, compiled_paths):
            key = (header.native_path, header.path)
            if key not in seen_headers:
                seen_headers.add(key)
                sources.append(header)
    return tuple(sources)


def _header_copyto_path(item: TargetInput, project_path: str) -> str | None:
    copyto = item.attributes.get("copyto")
    if not isinstance(copyto, str) or not copyto:
        return None
    raw = copyto.replace("\\", "/")
    if raw.endswith("/"):
        raw = f"{raw}{PurePosixPath(project_path).name}"
    if (
        PurePosixPath(raw).is_absolute()
        or Path(raw).is_absolute()
        or ".." in PurePosixPath(raw).parts
    ):
        return None
    normalized = posixpath.normpath(raw)
    return None if normalized == "." else normalized


def _exported_header_sources(
    item: TargetInput, root: Path, core_roots: Mapping[str, Path], compiled_paths: set[str]
) -> tuple[CoverageSource, ...]:
    raw_path = item.path.replace("\\", "/")
    if (
        not raw_path
        or PurePosixPath(raw_path).is_absolute()
        or Path(raw_path).is_absolute()
        or ".." in PurePosixPath(raw_path).parts
    ):
        return ()
    project_path = posixpath.normpath(raw_path)
    if project_path == "." or project_path in compiled_paths:
        return ()
    candidate = root / project_path
    if not candidate.is_file() or Path(canonical_project_path(root, candidate)).is_absolute():
        return ()
    core_vlnv = Vlnv(item.core)
    files_root = core_roots.get(str(core_vlnv))
    if files_root is None:
        return ()
    try:
        rel_to_core = os.path.relpath(candidate, files_root.resolve()).replace("\\", "/")
    except ValueError:
        return ()
    export_path = posixpath.normpath(f"src/{core_vlnv.sanitized_name}/{rel_to_core}")
    mappings: list[CoverageSource] = []
    if not export_path.startswith("..") and export_path != ".":
        mappings.append(
            CoverageSource(
                native_path=export_path, path=project_path, kind="foreign", export_qualified=True
            )
        )
    copyto_path = _header_copyto_path(item, project_path)
    if copyto_path is not None:
        mappings.append(
            CoverageSource(
                native_path=copyto_path, path=project_path, kind="foreign", export_qualified=True
            )
        )
    return tuple(mappings)


def _failed_build_result(
    outcome: SimulationTargetOutcome, collector: VerilatorCollectorIdentity
) -> SimulationBuildResult:
    """A failed build's result, with the ordinary wording and classification."""
    failure = outcome.infrastructure_failure
    if failure is None:
        test = outcome.tests[0]
        full_output = test.build.output if test.build is not None else test.error_tail
        return SimulationBuildResult(
            False,
            test.error_tail,
            collector,
            warning_hint=coverage_build_warning_hint(full_output),
        )
    return SimulationBuildResult(
        False, failure.detail, collector, infrastructure_error=True, reason=failure.message
    )


def _prepare_artifact_directories(request: SimulationRunRequest) -> None:
    make_directories(request.raw_path.parent)
    if request.hook_evidence_path is not None:
        make_directories(request.hook_evidence_path.parent)


def _coverage_pre_sim_guard(
    handle: TargetHandle,
    prepared: PreparedSimulationBuild,
    request: SimulationRunRequest,
    artifact_paths: tuple[Path, ...],
) -> Callable[[], None]:
    """Snapshot the protected coverage state and return the check after the firing."""
    before = _snapshot_pre_sim_state(handle, prepared, request, artifact_paths)

    def check() -> None:
        try:
            _verify_pre_sim_state(prepared, request, artifact_paths, before)
        except SimulationBuildSlotError as exc:
            raise _PreSimStateChangedError(str(exc)) from exc

    return check


def _snapshot_pre_sim_state(
    handle: TargetHandle,
    prepared: PreparedSimulationBuild,
    request: SimulationRunRequest,
    artifact_paths: tuple[Path, ...],
) -> _PreSimSnapshot:
    surface = resolve_target_compile_surface(handle)
    return _PreSimSnapshot(
        compile_surface=surface,
        compile_hashes=project_compile_surface(surface),
        build_inputs=snapshot_build_inputs(prepared),
        image=_image_identity(prepared.build_root, artifact_paths),
        raw=snapshot_artifact(request.raw_path),
        hook=(
            snapshot_artifact(request.hook_evidence_path)
            if request.hook_evidence_path is not None
            else None
        ),
    )


def _verify_pre_sim_state(
    prepared: PreparedSimulationBuild,
    request: SimulationRunRequest,
    artifact_paths: tuple[Path, ...],
    before: _PreSimSnapshot,
) -> None:
    verify_existing_build_inputs(prepared, before.build_inputs)
    if project_compile_surface(before.compile_surface) != before.compile_hashes:
        raise SimulationBuildSlotError("Project compile inputs changed during Pre-Sim Commands")
    if _image_identity(prepared.build_root, artifact_paths) != before.image:
        raise SimulationBuildSlotError("coverage image changed during Pre-Sim Commands")
    if snapshot_artifact(request.raw_path) != before.raw:
        raise SimulationBuildSlotError("native coverage database changed during Pre-Sim Commands")
    if request.hook_evidence_path is not None and (
        snapshot_artifact(request.hook_evidence_path) != before.hook
    ):
        raise SimulationBuildSlotError("Coverage Window evidence changed during Pre-Sim Commands")


def _image_identity(root: Path, paths: tuple[Path, ...]) -> tuple[tuple[str, int, int, str], ...]:
    try:
        resolved_root = root.resolve(strict=True)
        if root.is_symlink() or not resolved_root.is_dir():
            raise SimulationBuildSlotError("coverage image root is not a regular directory")
        identities = []
        for path in paths:
            info = path.lstat()
            resolved = path.resolve(strict=True)
            if not stat.S_ISREG(info.st_mode) or not resolved.is_relative_to(resolved_root):
                raise SimulationBuildSlotError(f"unsafe coverage image: {path}")
            mode = stat.S_IMODE(info.st_mode)
            if os.name != "nt" and not mode & (stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH):
                raise SimulationBuildSlotError(f"coverage image is not executable: {path}")
            content = path.read_bytes()
            relative = path.relative_to(root).as_posix()
            identities.append((relative, mode, len(content), hashlib.sha256(content).hexdigest()))
        return tuple(identities)
    except OSError as exc:
        raise SimulationBuildSlotError(f"cannot verify coverage image: {exc}") from exc


def _launch_run(
    group: PreparedOrdinaryGroup, bundle_root: Path, evidence_root: Path, run_cwd: Path
) -> SimulationRunResult:
    """Launch through the ordinary path; a launch it refuses is an infrastructure error."""
    try:
        return _run_result(group.launch_bundle(bundle_root, evidence_root, run_cwd))
    except (SimulationBuildSlotError, ArtifactValidationError) as exc:
        return _launch_failure(exc)


def _launch_failure(exc: Exception) -> SimulationRunResult:
    return SimulationRunResult("inconclusive", str(exc), infrastructure_error=True)


def _run_result(outcome: SimulationTargetOutcome) -> SimulationRunResult:
    """Project the ordinary launch outcome of one Test Run onto the collector's port."""
    failure = outcome.infrastructure_failure
    if not outcome.tests:
        assert failure is not None, "an outcome without tests records why"
        return SimulationRunResult(
            "inconclusive", failure.detail or failure.message, infrastructure_error=True
        )
    (test,) = outcome.tests
    # A Coverage Record has no "crash" verdict; the process kill is recorded as inconclusive.
    verdict = "inconclusive" if test.verdict == "crash" else test.verdict
    prefix = "artifact_persistence: "
    return SimulationRunResult(
        cast(SimulationVerdict, verdict),
        test.error_tail,
        infrastructure_error=test.failure_kind == "infrastructure",
        termination=test.termination,
        failure_kind=test.failure_kind,
        simulator_returncode=test.simulator_returncode,
        cycles=test.cycles,
        custom_metrics=test.custom_metrics,
        diagnostics=tuple(
            CoverageFinding(
                "warning",
                "COV_ARTIFACT_PERSISTENCE_CLEANUP_FAILED",
                "/tests/runs",
                item.removeprefix(prefix),
            )
            for item in outcome.diagnostics
            if item.startswith(prefix)
        ),
    )


__all__ = ["VerilatorCoverageExecution", "collect_target_coverage", "prepare_coverage_collection"]
