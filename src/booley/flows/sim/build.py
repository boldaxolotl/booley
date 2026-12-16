"""Preparation and classification for the Simulation build stage.

This module is the single authority for the untraced simulator image shared by
ordinary simulation and ``sim --mode elab-only``. Process execution remains owned
by :class:`booley.flows.base.BooleyFlow`; the helpers here only prepare the
command and turn one completed process into typed build evidence.
"""

from __future__ import annotations

import errno
import os
import re
import shlex
import shutil
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal

from fusesoc.vlnv import Vlnv

from booley.core.booley_dir import BooleyPaths
from booley.core.build_paths import work_root_for
from booley.core.doctor_selftest import bad_selftest_requested
from booley.flows import job_resources
from booley.flows.eda_failures import classify_eda_failure
from booley.flows.sim import selftest_overlay
from booley.flows.source_paths import ProjectSourcePaths, core_files_roots
from booley.fusesoc import target_setup
from booley.fusesoc.launcher import OptionPatch
from booley.targets.catalog import TargetCatalog
from booley.targets.domain import FuseSocError, TargetHandle, TargetInspection
from booley.targets.parameter_integrity import (
    ParameterIntegrityError,
    validate_top_parameter_intent,
)

from .. import edam as edam_layer
from ..base import SubprocessResult
from ..simulator_family import matching_eda_tool
from .build_parallelism import LaneKind, authored_make_tokens, verilator_backend_arguments
from .build_reuse import capture_core_closure
from .compiler_cache import (
    CompilerCacheConfigurationError,
    CompilerCachePolicy,
    compose_environment,
    execution_environment,
    resolve_policy,
    warn_make_option_overrides,
)
from .config import DEFAULT_SIM_BUILD_TIMEOUT_MS

# Runs one command for ``target_setup``: ``(cmd, *, cwd, env, capture_output, text)``.
SetupRunner = Callable[..., subprocess.CompletedProcess[str]]
# What the Flow's process transport accepts: ``(command, *, timeout, cwd)``.
SetupInvoker = Callable[..., SubprocessResult]

BuildVerdict = Literal["pass", "fail"] | None
BuildFailureKind = Literal["design", "infrastructure"] | None


class SimulationBuildPreparationError(RuntimeError):
    """An expected Target/configuration failure before the build can run."""


def _validated_simulator(handle: TargetHandle, resolved: target_setup.ResolvedTarget) -> str:
    """Return the configured simulator after authenticating it against the Target."""
    declaration_help = (
        "declare either `flow: sim` with `flow_options.tool`, or legacy `default_tool`"
    )
    try:
        eda_tool = matching_eda_tool(
            handle.eda_tool, resolved.configured_eda_tool, target=handle.selector
        )
    except ValueError as exc:
        raise SimulationBuildPreparationError(
            f"Simulation Target {handle.selector!r}: {exc}; {declaration_help}"
        ) from exc
    if eda_tool not in {"icarus", "verilator"}:
        raise SimulationBuildPreparationError(
            f"simulator {eda_tool!r} is not supported by the public sim Flow; "
            "select a Verilator or Icarus Target"
        )
    return eda_tool


_TERMINAL_RECORD_RE = re.compile(
    r"^BOOLEY_BUILD_STAGE token=(?P<token>[0-9a-f]+) rc=(?P<rc>-?\d+)"
    r"(?: duration_ms=(?P<duration_ms>\d+))?$",
    re.MULTILINE,
)
_VERILATOR_DESIGN_ERROR_RE = re.compile(r"^%Error(?:-[A-Z0-9_]+)?:", re.MULTILINE)
_IVERILOG_DESIGN_ERROR_RE = re.compile(
    r"^(?:[^\n:]+:)?\d+(?::\d+)?:\s*(?:syntax\s+)?error\b"
    r"|^error:\s*(?:unable to bind|unable to elaborate|unknown module type|"
    r"invalid module item|syntax error)",
    re.IGNORECASE | re.MULTILINE,
)


@dataclass(frozen=True)
class PreparedSimulationBuild:
    """Everything needed to execute and report one simulator build."""

    target: str
    target_identity: str
    resolved: target_setup.ResolvedTarget
    work_root: Path
    build_root: Path
    eda_tool: str
    toplevel: str
    make_argv: tuple[str, ...]
    environment: Mapping[str, str] = field(default_factory=dict)
    fileset: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    compiler_cache: CompilerCachePolicy | None = None
    # Verilator only: every resolved core's path and digest; ``None`` when reuse
    # cannot prove them.
    core_closure: Mapping[str, str] | None = None
    # The make options Booley appended at FuseSoC setup (``-jN VM_PARALLEL_BUILDS=1``);
    # empty when the Target authors a jobs option or the build is not Verilator.
    # The reuse key leaves their jobs count out.
    booley_make_options: tuple[str, ...] = ()
    # The launcher's option patch of this build, part of the Verilator reuse key.
    option_patch: OptionPatch | None = None


@dataclass(frozen=True)
class BuildOutcome:
    """Authenticated terminal state of one attempted Simulation build."""

    ran: bool
    verdict: BuildVerdict
    failure_kind: BuildFailureKind
    elapsed_s: float = 0.0
    output: str = ""
    returncode: int | None = None
    timed_out: bool = False
    peak_rss_mb: float | None = None
    oom_kill_delta: int = 0
    terminal_record: bool = False
    reason: str = ""
    cache_decision: str = ""

    @property
    def passed(self) -> bool:
        """Whether the build established a successful elaboration verdict."""
        return self.verdict == "pass"

    @property
    def design_failed(self) -> bool:
        """Whether a compiler diagnostic established a design rejection."""
        return self.verdict == "fail" and self.failure_kind == "design"


def prepare_simulation_build(
    handle: TargetHandle,
    *,
    variant: str = "",
    build_root: Path | None = None,
    environment: Mapping[str, str] | None = None,
    lane_kind: LaneKind = "admitted",
    setup_runner: SetupRunner | None = None,
    option_patch: OptionPatch | None = None,
) -> PreparedSimulationBuild:
    """Resolve and prepare the simulator image used by normal Simulation.

    *setup_runner* runs the FuseSoC setup command (see
    :func:`measured_setup_runner`); without one the setup runs unmeasured.
    *option_patch* edits the resolved build description (see ``booley.fusesoc.launcher``).
    """
    try:
        return _prepare_simulation_build(
            handle,
            variant=variant,
            build_root=build_root,
            environment=environment,
            lane_kind=lane_kind,
            setup_runner=setup_runner,
            option_patch=option_patch,
        )
    except (
        FuseSocError,
        ParameterIntegrityError,
        selftest_overlay.SelftestOverlayError,
        OSError,
        CompilerCacheConfigurationError,
    ) as exc:
        raise SimulationBuildPreparationError(str(exc)) from exc


def _resolve_judged_setup(
    handle: TargetHandle,
    *,
    work_root: Path,
    backend_arguments: Sequence[str],
    setup_runner: SetupRunner | None,
    option_patch: OptionPatch | None,
) -> target_setup.ResolvedTarget:
    """Resolve the Target; its FuseSoC setup records a failure when the Flow refuses its output."""
    with job_resources.judged_commands_failing_on_error() as setup:
        resolved = target_setup.resolve_target_handle(
            handle,
            build_root=work_root,
            backend_arguments=backend_arguments,
            # Without a measured runner FuseSoC setup runs unmeasured.
            runner=setup_runner or subprocess.run,
            option_patch=option_patch,
        )
        setup.judge(True)
    return resolved


# Directory levels FuseSoC creates between ``--build-root`` and a core's
# export directory: ``<sanitized_vlnv>/<target>/src/<sanitized_vlnv>``.
_FUSESOC_EXPORT_DEPTH = 4


def _fusesoc_setup_root(
    work_root: Path, handle: TargetHandle, inspection: TargetInspection
) -> Path:
    """Place FuseSoC's ``--build-root`` deep enough inside *work_root* to contain exports."""
    setup_inputs = inspection.setup_inputs if hasattr(inspection, "setup_inputs") else None
    selected = setup_inputs if setup_inputs is not None else inspection.inputs
    if not selected:
        return work_root
    root = handle.project_root.resolve()
    core_roots = core_files_roots(TargetCatalog.build(root), handle)
    max_up = 0
    for item in selected:
        core_root = core_roots.get(str(Vlnv(item.core)))
        candidate = Path(os.path.normpath(root / item.path))
        if core_root is None or not candidate.is_relative_to(root):
            continue
        rel = Path(os.path.relpath(candidate, core_root.resolve()))
        max_up = max(max_up, sum(1 for part in rel.parts if part == ".."))
    if hasattr(inspection, "setup_inputs") and setup_inputs is None:
        max_up = max(
            max_up,
            *(
                len(core_root.resolve().relative_to(root).parts)
                for core_root in core_roots.values()
                if core_root.resolve().is_relative_to(root)
            ),
        )
    extra = max(0, max_up - _FUSESOC_EXPORT_DEPTH)
    return work_root.joinpath(*(".e",) * extra) if extra else work_root


def _prepare_simulation_build(
    handle: TargetHandle,
    *,
    variant: str,
    build_root: Path | None,
    environment: Mapping[str, str] | None,
    lane_kind: LaneKind,
    setup_runner: SetupRunner | None,
    option_patch: OptionPatch | None,
) -> PreparedSimulationBuild:
    """Prepare one supported simulator Target after boundary normalization."""
    root, inspection, backend_arguments = _simulation_recipe_inputs(handle, lane_kind=lane_kind)
    target = handle.selector
    work_root = build_root or work_root_for(root, "sim", target, variant=variant)
    resolved = _resolve_judged_setup(
        handle,
        work_root=_fusesoc_setup_root(work_root, handle, inspection),
        backend_arguments=backend_arguments,
        setup_runner=setup_runner,
        option_patch=option_patch,
    )
    validate_top_parameter_intent(resolved, flow="sim")
    eda_tool = _validated_simulator(handle, resolved)
    cache_policy, build_environment, core_closure = _verilator_build_inputs(
        eda_tool, root, dict(environment or {}), resolved, inspection, work_root
    )
    _stage_doctor_overlay(root, resolved.build_root)
    rel = edam_layer.relpath_for_make(resolved.build_root, root)
    return PreparedSimulationBuild(
        target=target,
        target_identity=handle.identity,
        resolved=resolved,
        work_root=work_root,
        build_root=Path(resolved.build_root),
        eda_tool=eda_tool,
        toplevel=str(resolved.toplevel),
        make_argv=tuple(edam_layer.make_command(rel)),
        environment=build_environment,
        compiler_cache=cache_policy,
        fileset={"rtl": tuple(inspection.rtl_files), "tb": tuple(inspection.tb_files)},
        core_closure=core_closure,
        booley_make_options=tuple(backend_arguments),
        option_patch=option_patch,
    )


def _verilator_build_inputs(
    eda_tool: str,
    root: Path,
    environment: dict[str, str],
    resolved: target_setup.ResolvedTarget,
    inspection: TargetInspection,
    work_root: Path,
) -> tuple[CompilerCachePolicy | None, dict[str, str], Mapping[str, str] | None]:
    """The compiler-cache policy, build environment, and core closure; Verilator only."""
    if eda_tool != "verilator":
        return None, environment, None
    policy, environment = _verilator_cache_environment(
        root, environment, Path(resolved.build_root), inspection
    )
    return (
        policy,
        environment,
        capture_core_closure(resolved.edam_path, root, generation=work_root),
    )


def _verilator_cache_environment(
    root: Path, environment: Mapping[str, str], build_root: Path, inspection: TargetInspection
) -> tuple[CompilerCachePolicy, dict[str, str]]:
    """Resolve the compiler-cache policy and its managed build environment.

    Also warns about ``make_options`` that override it.
    """
    policy = resolve_policy(root, os.environ)
    warn_make_option_overrides(
        inspection.handle.selector, authored_make_tokens(inspection), cache_active=policy.active
    )
    return policy, compose_environment(
        policy, environment, ambient=os.environ, build_root=build_root
    )


def _simulation_recipe_inputs(
    handle: TargetHandle, *, lane_kind: LaneKind, inspection: TargetInspection | None = None
) -> tuple[Path, TargetInspection, tuple[str, ...]]:
    """Return validated Project, Target facts, and backend setup arguments."""
    root = target_setup.require_current_target_handle(handle)
    selected = inspection or TargetCatalog.build(root).inspect(handle)
    backend_arguments = verilator_backend_arguments(selected, lane_kind=lane_kind)
    return root, selected, backend_arguments


def simulation_setup_command(
    handle: TargetHandle,
    *,
    build_root: Path,
    lane_kind: LaneKind = "admitted",
    inspection: TargetInspection | None = None,
) -> list[str]:
    """Preview the FuseSoC setup command Simulation preparation runs, less the temporary
    ignored-directories file setup adds."""
    try:
        _, selected, backend_arguments = _simulation_recipe_inputs(
            handle, lane_kind=lane_kind, inspection=inspection
        )
        setup_root = _fusesoc_setup_root(build_root, handle, selected)
    except (FuseSocError, OSError) as exc:
        raise SimulationBuildPreparationError(str(exc)) from exc
    kwargs: dict[str, Any] = {"build_root": setup_root}
    if backend_arguments:
        kwargs["backend_arguments"] = backend_arguments
    return target_setup.setup_command_for_handle(handle, **kwargs)


def _stage_doctor_overlay(project_root: Path, build_root: Path) -> None:
    """Apply Doctor's conventional bad fixture to the resolved build root."""
    import os

    if not bad_selftest_requested(os.environ):
        return
    booley_dir = BooleyPaths.for_checkout(project_root).checkout_dir
    copied = selftest_overlay.stage_bad_overlay(booley_dir, "sim", build_root)
    if copied == 0:
        raise selftest_overlay.SelftestOverlayError(
            "Doctor requested a bad simulation fixture, but "
            f"{selftest_overlay.bad_overlay_dir(booley_dir, 'sim')} is empty"
        )


def build_stage_script(
    build_argv: list[str] | tuple[str, ...],
    token: str,
    *,
    run_line: str = "",
    environment: Mapping[str, str] | None = None,
    build_environment: Mapping[str, str] | None = None,
) -> str:
    """Compose build and optional run halves with an authenticated boundary."""
    exports = "".join(
        f"export {name}={shlex.quote(value)}\n" for name, value in (environment or {}).items()
    )
    build_exports = "".join(
        f"export {name}={shlex.quote(value)}\n"
        for name, value in (build_environment or {}).items()
    )
    command = shlex.join(build_argv)
    if build_environment is not None:
        command = f"(\n{build_exports}{command}\n)"
    build = (
        f"{exports}"
        "_booley_build_start_ns=$(date +%s%N)\n"
        f"{command}\n"
        "_booley_build_rc=$?\n"
        "_booley_build_end_ns=$(date +%s%N)\n"
        "_booley_build_ms=$(((_booley_build_end_ns - _booley_build_start_ns) / 1000000))\n"
        f'echo "BOOLEY_BUILD_STAGE token={token} rc=$_booley_build_rc '
        'duration_ms=$_booley_build_ms"\n'
        'echo "BOOLEY_BUILD_MILLISECONDS: $_booley_build_ms"\n'
        'if [ "$_booley_build_rc" -ne 0 ]; then exit "$_booley_build_rc"; fi\n'
    )
    if not run_line:
        return build.rstrip()
    return (
        f"{build}"
        "_booley_run_start_ns=$(date +%s%N)\n"
        f"{run_line}\n"
        "_booley_run_rc=$?\n"
        "_booley_run_end_ns=$(date +%s%N)\n"
        "_booley_run_ms=$(((_booley_run_end_ns - _booley_run_start_ns) / 1000000))\n"
        f'echo "BOOLEY_RUN_STAGE token={token} rc=$_booley_run_rc '
        'duration_ms=$_booley_run_ms"\n'
        'exit "$_booley_run_rc"'
    )


def simulation_build_environment(prepared: PreparedSimulationBuild) -> dict[str, str]:
    """Return the build's variables for execution now; may create cache storage."""
    if prepared.compiler_cache is None:
        return dict(prepared.environment)
    return execution_environment(prepared.compiler_cache, prepared.environment, ambient=os.environ)


def simulation_build_script(prepared: PreparedSimulationBuild, token: str) -> str:
    """Render one build to execute now; finalizes compiler-cache availability.

    Only call this when the script will run: it may create cache storage.
    """
    return build_stage_script(
        prepared.make_argv, token, build_environment=simulation_build_environment(prepared)
    )


def classify_build_outcome(
    result: SubprocessResult, token: str, *, timeout_s: int | None = None
) -> BuildOutcome:
    """Classify current-attempt build evidence, failing closed on ambiguity."""
    output = result.stdout + ("\n" + result.stderr if result.stderr else "")
    records = [
        match for match in _TERMINAL_RECORD_RE.finditer(result.stdout) if match["token"] == token
    ]
    if len(records) != 1:
        reason = _abnormal_build_reason(
            result, timeout_s, "missing or duplicate authenticated terminal build record"
        )
        return _infrastructure_outcome(
            result, output, ran=bool(records), reason=reason, terminal_record=False
        )
    record = records[0]
    build_rc = int(record["rc"])
    duration_ms = record["duration_ms"]
    build_result = (
        replace(result, duration_s=int(duration_ms) / 1000) if duration_ms is not None else result
    )
    build_output = result.stdout[: record.start()]
    if result.stderr:
        build_output += "\n" + result.stderr
    if build_rc == 0:
        return _successful_build_outcome(build_result, output, build_rc)
    return _failed_build_outcome(build_result, output, build_output, build_rc, timeout_s=timeout_s)


def setup_timeout_s(build_timeout_s: int) -> int:
    """The bound on FuseSoC setup: the build timeout, never below the default hour.

    Setup had no bound before it was measured; the floor keeps a Project with a
    short ``build_timeout_ms`` from newly failing a slow setup.
    """
    return max(build_timeout_s, DEFAULT_SIM_BUILD_TIMEOUT_MS // 1000)


def _setup_oom_reason(result: SubprocessResult) -> str:
    """Name the OOM evidence of a FuseSoC setup, as :func:`_build_oom_reason` does for a build."""
    peak_rss_mb = result.peak_rss_mb
    peak = "peak RSS unknown" if peak_rss_mb is None else f"peak RSS {peak_rss_mb:.0f} MB"
    if result.host_oom_kill:
        return f"FuseSoC setup failed: the host ran out of memory and killed it ({peak})"
    return (
        f"FuseSoC setup failed while the Sandbox recorded an OOM kill ({peak}; raise "
        "[sandbox].memory and recreate the Sandbox, or run fewer Jobs at once)"
    )


def measured_setup_runner(invoke: SetupInvoker, *, target: str, timeout_s: int) -> SetupRunner:
    """Run FuseSoC setup through the Flow's measured transport as phase ``sim_prepare``.

    *invoke* is the Flow's process runner. The result is a runner for
    ``target_setup.resolve_target_handle``: it records the setup in the
    Resource History under *target* and no Test Run (the key the Job request
    lists), so memory admission can reserve it and see an OOM kill of it.

    The passed environment is ignored: the transport builds the same one
    (``os.environ`` plus the checkout's ``BOOLEY_DIR``). A timeout or an OOM
    blame is appended to stderr, which the registry puts in its error text.
    """

    def run(
        cmd: Sequence[str],
        *,
        cwd: str | os.PathLike[str],
        env: Mapping[str, str] | None = None,
        capture_output: bool = True,
        text: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        del env, capture_output, text
        if shutil.which(cmd[0]) is None:
            # The transport turns a missing program into a bare failure; the
            # registry words this OSError ("could not invoke fusesoc ...").
            raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), cmd[0])
        with job_resources.resource_phase(target, "sim_prepare"):
            result = invoke(list(cmd), timeout=timeout_s, cwd=Path(cwd))
        stderr = result.stderr
        if result.timed_out:
            stderr = f"{stderr}\nFuseSoC setup timed out after {timeout_s} s".lstrip("\n")
        elif result.oom_blamed:
            stderr = f"{stderr}\n{_setup_oom_reason(result)}".lstrip("\n")
        return subprocess.CompletedProcess(list(cmd), result.returncode, result.stdout, stderr)

    return run


def _build_timeout_reason(timeout_s: int | None) -> str:
    limit = f" after {timeout_s} s" if timeout_s is not None else ""
    return f"build timed out{limit} (raise [flows.sim].build_timeout_ms)"


# Remedy named in an OOM reason. ``-j<N>`` in ``flow_options.make_options``
# disables Booley's automatic Verilator ``-j`` (see ``build_parallelism``);
# ``[sandbox].memory`` only applies to a newly created Sandbox container.
_OOM_REMEDY = (
    "for Verilator, lower build parallelism with -j<N> in the Target's "
    "flow_options.make_options, or raise [sandbox].memory and recreate the Sandbox"
)


def _build_oom_reason(result: SubprocessResult) -> str:
    """Name the OOM evidence without claiming the build process itself was killed.

    The Sandbox OOM counter is cgroup-wide, so a sibling process may have
    raised it; the wording states only what was observed. A host kill names
    no Sandbox remedy: the Job's own line carries it.
    """
    peak_rss_mb = result.peak_rss_mb
    peak = (
        "build peak RSS unknown" if peak_rss_mb is None else f"build peak RSS {peak_rss_mb:.0f} MB"
    )
    if result.host_oom_kill:
        return f"build failed: the host ran out of memory and killed it ({peak})"
    return f"build failed while the Sandbox recorded an OOM kill ({peak}; {_OOM_REMEDY})"


def _abnormal_build_reason(result: SubprocessResult, timeout_s: int | None, generic: str) -> str:
    """Pick the most specific reason: Booley's own timeout kill, then OOM, then *generic*."""
    if result.timed_out:
        return _build_timeout_reason(timeout_s)
    if result.oom_blamed:
        return _build_oom_reason(result)
    return generic


def _successful_build_outcome(
    result: SubprocessResult, output: str, build_rc: int
) -> BuildOutcome:
    """Return authenticated success while retaining later run-stage evidence."""
    return BuildOutcome(
        ran=True,
        verdict="pass",
        failure_kind=None,
        elapsed_s=result.duration_s,
        output=output,
        returncode=build_rc,
        timed_out=result.timed_out,
        peak_rss_mb=result.peak_rss_mb,
        oom_kill_delta=result.oom_kill_delta,
        terminal_record=True,
    )


def _failed_build_outcome(
    result: SubprocessResult,
    output: str,
    build_output: str,
    build_rc: int,
    *,
    timeout_s: int | None,
) -> BuildOutcome:
    """Classify one authenticated nonzero build result."""
    if result.timed_out or result.oom_blamed or build_rc < 0 or build_rc >= 128:
        reason = _abnormal_build_reason(result, timeout_s, "abnormal build termination")
        return _infrastructure_outcome(
            result, output, ran=True, returncode=build_rc, reason=reason
        )
    failure = classify_eda_failure(
        replace(result, returncode=build_rc, stdout=build_output, stderr=""),
        authenticated_build=True,
    )
    if failure is not None and failure.kind == "infrastructure":
        return _infrastructure_outcome(
            result, output, ran=True, returncode=build_rc, reason=failure.reason
        )
    if _recognized_design_diagnostic(build_output):
        return BuildOutcome(
            ran=True,
            verdict="fail",
            failure_kind="design",
            elapsed_s=result.duration_s,
            output=output,
            returncode=build_rc,
            peak_rss_mb=result.peak_rss_mb,
            terminal_record=True,
            reason="compiler or elaborator rejected the design",
        )
    return _infrastructure_outcome(
        result,
        output,
        ran=True,
        returncode=build_rc,
        reason="nonzero build exit without a recognized design diagnostic",
    )


def setup_failure_outcome(message: str, *, elapsed_s: float = 0.0) -> BuildOutcome:
    """Return a no-verdict outcome for a failure before process execution."""
    return BuildOutcome(
        ran=False,
        verdict=None,
        failure_kind="infrastructure",
        elapsed_s=elapsed_s,
        output=message,
        reason=message,
    )


def _recognized_design_diagnostic(output: str) -> bool:
    """Whether compiler output proves rejection of the HDL design."""
    return bool(
        _VERILATOR_DESIGN_ERROR_RE.search(output) or _IVERILOG_DESIGN_ERROR_RE.search(output)
    )


def _infrastructure_outcome(
    result: SubprocessResult,
    output: str,
    *,
    ran: bool,
    reason: str,
    returncode: int | None = None,
    terminal_record: bool = True,
) -> BuildOutcome:
    return BuildOutcome(
        ran=ran,
        verdict=None,
        failure_kind="infrastructure",
        elapsed_s=result.duration_s,
        output=output,
        returncode=result.returncode if returncode is None else returncode,
        timed_out=result.timed_out,
        peak_rss_mb=result.peak_rss_mb,
        oom_kill_delta=result.oom_kill_delta,
        terminal_record=terminal_record,
        reason=reason,
    )


# Bounds for the agent-visible excerpt of a failed build's output. Sized so the
# canonical JSON of ``{"text": report}`` (worst case: every byte escaped to two
# characters) stays under the record codec's 2 KiB detail ceiling.
BUILD_REPORT_TAIL_LINES = 15
BUILD_REPORT_TAIL_BYTES = 800

_BUILD_MARKER_LINE_RE = re.compile(r"^\s*BOOLEY_(?:BUILD|RUN)_\w+")
_ANSI_CSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


def build_output_tail(output: str) -> str:
    """Return a bounded, marker-free, control-free excerpt of build output."""
    # Sanitize before the marker test so an ANSI-prefixed marker cannot slip by.
    sanitized = (
        _CONTROL_CHARS_RE.sub("", _ANSI_CSI_RE.sub("", line)) for line in output.splitlines()
    )
    lines = [line for line in sanitized if not _BUILD_MARKER_LINE_RE.match(line)]
    tail = "\n".join(lines[-BUILD_REPORT_TAIL_LINES:]).strip()
    encoded = tail.encode("utf-8")
    if len(encoded) <= BUILD_REPORT_TAIL_BYTES:
        return tail
    # Dropping undecodable leading bytes discards a partially cut character.
    cut = encoded[-BUILD_REPORT_TAIL_BYTES:].decode("utf-8", errors="ignore")
    return "..." + cut


def build_failure_report(outcome: BuildOutcome, project_paths: ProjectSourcePaths) -> str:
    """Return the reason first, then a bounded tail of the build output by Project path."""
    tail = build_output_tail(project_paths.project_text(outcome.output))
    if not tail:
        return outcome.reason
    return f"{outcome.reason}\n--- output tail ---\n{tail}"
