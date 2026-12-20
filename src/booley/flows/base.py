"""BooleyFlow — deterministic end-to-end orchestration without an LLM.

Wraps subprocess execution with timeout, output capture, and sentinel-based
pass/fail detection. Used for lint, simulate, synthesize.

Commands run as local subprocesses inside the Sandbox. There is no
per-Flow execution-location selection or host command boundary.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import IO, TYPE_CHECKING, Any, ClassVar, Generic, TypeVar, cast
from urllib.parse import urlsplit

from booley.config.flow_enablement import FlowConfigError, flow_enabled
from booley.core import booley_dir_parts
from booley.core.booley_dir import BooleyPaths
from booley.core.boundary import BoundaryError
from booley.core.directories import make_directories
from booley.core.sharing_retry import replace_file
from booley.flows import builtin_cli, endpoint_cli, endpoint_reporting, job_resources
from booley.flows.cli_arguments import BuiltinArguments
from booley.flows.cli_help import SurfaceHelp
from booley.flows.cli_selection import CliInvocation
from booley.flows.endpoint_context import EndpointContext
from booley.flows.endpoint_state import EndpointState
from booley.flows.invocation import requested_timeout_ms, resolve_timeout_ms
from booley.flows.job_estimates import JobRequest
from booley.flows.job_resources import JobResourceMonitor
from booley.flows.prepared_invocation import OrdinaryRunInvocation, PreparedInvocation
from booley.flows.request import FlowRequest
from booley.fusesoc.projected_core_cleanup import sweep_leftovers
from booley.runtime import runtime_context
from booley.runtime.endpoint_execution import (
    EXIT_ERROR,
    EndpointOutcome,
    ExecutionResult,
    LimitOomContext,
    note_job_oom_kill,
)
from booley.runtime.process_group import own_process_group, release_process_group
from booley.runtime.python_artifacts import relocate_python_artifacts
from booley.targets.catalog import PreparedTargetSelection
from booley.targets.domain import TARGET_AWARE_FLOWS, FuseSocError, TargetHandle

logger = logging.getLogger(__name__)

# Default timeout for subprocess commands (10 minutes)
DEFAULT_TIMEOUT_S = 600


@dataclass(frozen=True)
class ResultCardLink:
    """One extra link or note a built-in Flow declares for a finished Job's result card."""

    label: str
    url: str | None = None
    note: str | None = None

    def __post_init__(self) -> None:
        if not self.label:
            raise ValueError("ResultCardLink label must not be empty")
        if (self.url is None) == (self.note is None):
            raise ValueError("ResultCardLink requires exactly one of url or note")
        if self.url is not None and not _is_safe_card_url(self.url):
            raise ValueError(f"ResultCardLink url must be a safe root-relative path: {self.url!r}")
        if self.note is not None and not self.note:
            raise ValueError("ResultCardLink note must not be empty")


def _is_safe_card_url(url: str) -> bool:
    bad = (
        not url.startswith("/")
        or url.startswith(("//", "/\\"))
        or "\\" in url
        or any(ord(c) < 0x20 or ord(c) == 0x7F for c in url)
    )
    return not bad and not urlsplit(url).scheme and not urlsplit(url).netloc


@dataclass
class SubprocessResult:
    """Captured output from a subprocess run."""

    returncode: int = -1
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False
    duration_s: float = 0.0
    # Wall-clock (unix) time the command was dispatched. File-based results are
    # age-gated against this so a leftover artifact from an earlier run is never
    # parsed as a fresh result.
    dispatched_unix: float = 0.0
    # Peak resident memory of the locally-executed process tree.  ``None``
    # means the platform could not measure it (not zero usage).
    peak_rss_mb: float | None = None
    # cgroup v2 OOM-kill counter delta observed across this command.  It is
    # container-wide evidence: another Job's kill moves it too.
    oom_kill_delta: int = 0
    # A process of this command's own tree was killed by
    # the OOM killer (``job_resources.own_oom_kill``). Set by ``_execute_local``.
    oom_killed: bool = False
    # The own kill was the host's: the Sandbox stayed below its own memory limit.
    host_oom_kill: bool = False
    # Sandbox limit and next-run reservation facts captured for a Sandbox-limit OOM kill.
    oom_context: LimitOomContext | None = None

    @property
    def oom_blamed(self) -> bool:
        """Whether to classify this command's failure as an OOM kill.

        Only the command's own kill counts, not another Job's in the same
        container (ADR 0087).
        """
        return self.oom_killed


@dataclass(frozen=True)
class ChildIo:
    """Where one command runs and writes, when not in its checkout with captured pipes.

    The environment is still derived from the checkout root; *env* is applied
    last, over the resource monitor's temporary directory.
    """

    directory: Path
    #: Combined stdout and stderr, truncated when the command starts.
    log: Path
    env: Mapping[str, str] = field(default_factory=dict[str, str])


def blame_own_oom_kill(
    measurement: job_resources.JobMeasurement,
    result: SubprocessResult,
    scope: Any,
    command: str,
    *,
    flow: str,
    label: job_resources.ResourceLabel,
    flags: tuple[str, ...] = (),
    since: float = 0.0,
) -> None:
    """Mark a command whose own process the OOM killer took, and which kind it was.

    A kill also counts for the current attempt, the Job's or a Simulation Record
    work item's, which names *command* in the Job's result for a kill at the
    Sandbox's limit (ADR 0087).
    """
    cancelled = scope is not None and scope.cancelled()
    result.oom_killed = job_resources.own_oom_kill(
        measurement, result, cancelled=cancelled, kill_logs=label.kill_logs, since=since
    )
    result.host_oom_kill = result.oom_killed and job_resources.host_oom_kill(measurement)
    if result.oom_killed:
        if not result.host_oom_kill:
            result.oom_context = job_resources.limit_oom_context(
                flow, label, flags, measurement, result
            )
        note_job_oom_kill(command, host=result.host_oom_kill, context=result.oom_context)


def _prepare_supervised_command(cmd: list[str], env: dict[str, str]):
    from booley.runtime.execution_records import RUNTIME_EXECUTION_ENV
    from booley.runtime.supervised_execution import current_supervised_execution

    scope = current_supervised_execution()
    if scope is not None and scope.execution_id is not None:
        env[RUNTIME_EXECUTION_ENV] = str(scope.execution_id)
    return cmd, scope


def _finish_supervised_process(scope, proc) -> None:
    if scope is not None and proc is not None:
        scope.processes.unregister(proc)


def _popen_kwargs_with_lease() -> dict[str, Any]:
    """Carry the active build lease into a supervised process group on POSIX."""
    from booley.core.file_lock import active_child_lease_fd
    from booley.runtime.platform_paths import popen_new_group_kwargs

    kwargs = popen_new_group_kwargs()
    lease_fd = active_child_lease_fd()
    if os.name != "nt" and lease_fd is not None:
        kwargs["pass_fds"] = (lease_fd,)
    return kwargs


def _start_local_process(cmd, cwd, env, scope, output: IO[bytes] | None = None):
    if scope is not None and scope.cancelled():
        return None
    try:
        proc = job_resources.MeasuredPopen(
            cmd,
            cwd=cwd,
            stdout=subprocess.PIPE if output is None else output,
            stderr=subprocess.PIPE if output is None else subprocess.STDOUT,
            text=True,
            env=env,
            **_popen_kwargs_with_lease(),
        )
        own_process_group(proc)
        if scope is not None:
            scope.processes.register(proc)
        return proc
    except FileNotFoundError:
        logger.error("Command not found: %s", cmd[0])
        return None
    except BaseException:
        raise


def _communicate_local_process(
    cmd: list[str], proc: subprocess.Popen, scope: Any, started: float, timeout: int
) -> SubprocessResult:
    from booley.runtime.platform_paths import kill_process_tree

    with proc:
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            elapsed = time.monotonic() - started
            logger.warning("Command timed out after %.1fs: %s", elapsed, " ".join(cmd))
            kill_process_tree(proc)
            stdout, stderr = _drain_after_kill(proc)
            _finish_supervised_process(scope, proc)
            return SubprocessResult(
                returncode=-1, stdout=stdout, stderr=stderr, timed_out=True, duration_s=elapsed
            )
        except BaseException:
            logger.info("Interrupted; killing the process tree of: %s", " ".join(cmd))
            kill_process_tree(proc)
            _finish_supervised_process(scope, proc)
            raise
        elapsed = time.monotonic() - started
        _finish_supervised_process(scope, proc)
        return SubprocessResult(
            returncode=proc.returncode,
            stdout=_decode_output(stdout),
            stderr=_decode_output(stderr),
            duration_s=elapsed,
        )


def _observe_local_process(proc, observer, scope, started, timeout):
    from booley.flows.observed_process import communicate_observed

    result = SubprocessResult()

    def capture_finished() -> None:
        result.duration_s = time.monotonic() - started

    try:
        with proc:
            stdout, stderr, timed_out = communicate_observed(
                proc, observer, timeout=timeout, on_capture_complete=capture_finished
            )
        result.returncode = -1 if timed_out else proc.returncode
        result.stdout = stdout
        result.stderr = stderr
        result.timed_out = timed_out
    finally:
        _finish_supervised_process(scope, proc)
    return result


def _progress_observer(cmd: list[str], env: dict[str, str]):
    """The terminal observer, with a simulation module's output left unbuffered for it."""
    from booley.flows.terminal_progress import current_progress

    observer = current_progress()
    is_sim_module = cmd[:3] == ["python3", "-m", "booley.flows.sim"] or (
        len(cmd) > 2 and cmd[1] == "-m" and cmd[2].startswith("booley.flows.sim.")
    )
    if observer is not None and is_sim_module:
        env["PYTHONUNBUFFERED"] = "1"
    return observer


def _communicate_logged_process(cmd, proc, observer, scope, started, timeout):
    """Wait for a command that writes its own log; there are no pipes to observe."""
    status = "stopped"  # an exception left before the process outcome was known
    try:
        result = _communicate_local_process(cmd, proc, scope, started, timeout)
        if result.timed_out:
            status = "timed out"
        else:
            status = "done" if result.returncode == 0 else f"exit {result.returncode}"
        return result
    finally:
        if observer is not None:
            observer.end_command(status)


class FlowMechanics:
    """Base for deterministic Booley Flows that run subprocesses.

    Supplies subprocess execution, timeout, and output capture.

    Every Flow maps its grades onto one exit convention
    (``booley.core.exit_codes``): 0 clean pass, 1 findings or a design failure,
    2 the Flow could not reach a verdict (infrastructure, configuration, or
    publication failure), 130 cancelled. Callers branch on 1 versus 2, so never
    report an infrastructure problem as a design failure or the reverse.

    Edalize emits the EDA command; Booley never delegates interpretation. A
    verdict read from a file the run writes must come from this run (see
    ``_is_stale_artifact``), and the exit code outranks the file: a nonzero exit
    with no fresh evidence is never a pass.
    """

    endpoint_kind = "flow"
    report_schema = "booley.flow-report/v1"
    target_required = True
    # Built-in Flows select Targets before refusing a disabled Flow; Custom Flows refuse here.
    _refuse_disabled_in_pre_state_gate: ClassVar[bool] = True

    if TYPE_CHECKING:
        # The EndpointState every concrete Flow also inherits defines these; they are
        # declared for the checker only, so they cannot shadow the real ones at runtime.
        name: str

        @property
        def args(self) -> Any: ...  # Any: mirrors EndpointState.args, whose type varies

    def _disabled_outcome(self) -> EndpointOutcome:
        """Refusal for a Flow turned off with ``[flows.<name>].enabled = false``."""
        return EndpointOutcome(
            exit_code=EXIT_ERROR,
            report_text=f"{self.name} is disabled ([flows.{self.name}].enabled = false).",
            refused=True,
        )

    def _pre_state_gate(self) -> EndpointOutcome | None:
        """Reject a changed Target/control-plane surface before any Flow runs."""
        location_error = runtime_context.container_only_error(f"booley flow {self.name}")
        if location_error is not None:
            return EndpointOutcome(exit_code=EXIT_ERROR, report_text=location_error)
        from booley.core.booley_layout import BooleyLayoutError

        try:
            enabled = flow_enabled(self.name, Path(self.args.work_dir))
        except (FlowConfigError, BooleyLayoutError) as exc:
            return EndpointOutcome(exit_code=EXIT_ERROR, report_text=str(exc))
        if not enabled and self._refuse_disabled_in_pre_state_gate:
            return self._disabled_outcome()
        return None

    def _get_timeout(self) -> int:
        """Return timeout in seconds. Override for Flow-specific timeouts."""
        return DEFAULT_TIMEOUT_S

    def _get_cwd(self) -> Path:
        """Return working directory for subprocess."""
        return self.args.work_dir

    def _tool_environment(self, cwd: Path) -> tuple[dict[str, str], Path]:
        """Return the child environment and Python artifact cache root for a tool in *cwd*.

        *cwd* must be a checkout root (every caller passes ``work_dir`` or another
        checkout's root): from a subdirectory the lookup would fall through to the
        ambient ``BOOLEY_DIR``. ``BOOLEY_DIR`` names that checkout's own Booley
        Directory: tools read this checkout's inputs, never another checkout's
        (ADR 0082).
        """
        env = {**os.environ, **self._extra_subprocess_env()}
        try:
            paths = BooleyPaths.for_checkout(cwd)
            cache_root = paths.build_path(booley_dir_parts.PYTHON_ARTIFACTS)
        except (OSError, RuntimeError, ValueError):
            return env, Path(tempfile.gettempdir()) / "booley-python-artifacts"
        env["BOOLEY_DIR"] = str(paths.checkout_dir)
        return env, cache_root

    def _execute_local(
        self,
        cmd: list[str],
        *,
        timeout: int | None = None,
        cwd: Path | None = None,
        child: ChildIo | None = None,
    ) -> SubprocessResult:
        """Run locally and reap the whole process tree on timeout or interruption.

        *cwd* defaults to :meth:`_get_cwd`; a caller running another checkout
        names that checkout.
        """
        import sys as _sys

        # python3 is not on PATH on Windows; use the running interpreter.
        if cmd and cmd[0] == "python3" and _sys.platform == "win32":
            cmd = [_sys.executable, *cmd[1:]]

        timeout = self._get_timeout() if timeout is None else timeout
        cwd = self._get_cwd() if cwd is None else cwd
        env, cache_root = self._tool_environment(cwd)
        env = relocate_python_artifacts(
            env,
            cache_root,
            pytest_scope=f"flow:{getattr(self, 'name', type(self).__name__)}:{cwd.resolve()}",
        )
        cmd, scope = _prepare_supervised_command(cmd, env)
        observer = _progress_observer(cmd, env)
        flow = getattr(self, "name", type(self).__name__)
        label = job_resources.current_label() or job_resources.ResourceLabel(
            getattr(self, "_selected_target", None) or "", flow
        )
        monitor = JobResourceMonitor(label.split)
        env.update(monitor.temp_env())
        since = time.time()
        try:
            result = self._run_measured(cmd, cwd, env, scope, observer, monitor, timeout, child)
        finally:
            measurement = monitor.finish()  # also when interrupted, so its thread stops
            if monitor.tmp_dir is not None:
                shutil.rmtree(monitor.tmp_dir, ignore_errors=True)
        if result is None:
            return SubprocessResult(returncode=-1)
        result.peak_rss_mb = measurement.peak_rss_mb
        result.oom_kill_delta = measurement.oom_kill_delta or 0
        killed = label.name_command(Path(cmd[0]).name if cmd else "command")
        flags = self._resource_flags()
        blame_own_oom_kill(
            measurement, result, scope, killed, flow=flow, label=label, flags=flags, since=since
        )
        job_resources.record_command(flow, label, flags, measurement, result)
        return result

    def _run_measured(self, cmd, cwd, env, scope, observer, monitor, timeout, child=None):
        """Run one command under *monitor*; ``None`` when it could not start."""
        start = time.monotonic()
        if child is None:
            proc = _start_local_process(cmd, cwd, env, scope)
        else:
            env.update(child.env)
            # The child holds its own handle once spawned, so ours closes at once.
            with child.log.open("wb") as log:
                proc = _start_local_process(cmd, child.directory, env, scope, log)
        if proc is None:
            return None
        try:
            if observer is not None:
                # Only a spawned tool counts as started in the progress record.
                observer.begin_command()
            monitor.start(proc.pid)
            try:
                if child is not None:
                    return _communicate_logged_process(cmd, proc, observer, scope, start, timeout)
                if observer is not None:
                    return _observe_local_process(proc, observer, scope, start, timeout)
                return _communicate_local_process(cmd, proc, scope, start, timeout)
            finally:
                monitor.finish(proc.reaped_peak_bytes)
        finally:
            release_process_group(proc)

    def _resource_flags(self) -> tuple[str, ...]:
        """Instrumentation flags that key this Flow's resource history."""
        return ()

    def _execute(
        self,
        cmd: list[str],
        *,
        timeout: int | None = None,
        cwd: Path | None = None,
        child: ChildIo | None = None,
    ) -> SubprocessResult:
        """Run a subprocess locally inside the Sandbox."""
        directory = child.directory if child is not None else cwd
        logger.info(
            "Running: %s (timeout=%ds, cwd=%s)",
            " ".join(cmd),
            self._get_timeout() if timeout is None else timeout,
            self._get_cwd() if directory is None else directory,
        )
        if child is None:
            return self._execute_local(cmd, timeout=timeout, cwd=cwd)
        return self._execute_local(cmd, timeout=timeout, cwd=cwd, child=child)

    def _extra_subprocess_env(self) -> dict[str, str]:
        """Return environment overrides for subprocess-backed EDA tools."""
        return {}

    def _open_run_log(self, target: str, log_dir: Path, *, temporary: bool = False) -> None:
        """Open *target*'s ``run.log`` fresh, for a run about to start (F-26).

        Every mechanical Flow persists its full raw output as ``run.log`` at
        the END of a run, so for the whole duration of one the file still
        holds the PREVIOUS run's bytes — anyone tailing it while waiting on an
        async job reads that old verdict as live progress. Truncating it here,
        to a header naming this run, makes that impossible.

        Best-effort: a work dir we cannot write is the run's own problem to
        report, never a reason to fail the prepare half. *temporary* marks a log
        in a directory the run deletes before it ends (a pruned build generation).
        """
        from booley.flows.run_log import begin_run_log

        try:
            make_directories(log_dir)
            begin_run_log(log_dir, flow=self.name, target=target)
            from booley.flows.terminal_progress import current_progress

            observer = current_progress()
            if observer is not None:
                observer.log_path_known(
                    log_dir / "run.log",
                    target=target,
                    temporary=temporary
                    or getattr(self, "_execution_role", "candidate") == "baseline",
                )
        except OSError:
            logger.debug("could not open a fresh run.log in %s", log_dir, exc_info=True)

    # ------------------------------------------------------------------
    # Sandbox boundary executor
    # ------------------------------------------------------------------

    def _execute_boundary(
        self,
        cmd: list[str],
        *,
        timeout: int | None = None,
        cwd: Path | None = None,
        child: ChildIo | None = None,
    ) -> SubprocessResult:
        """Run a boundary command locally inside the Sandbox, in *cwd* when given."""
        dispatched = time.time()
        # Pass only what was given: test doubles of _execute take just the command.
        options: dict[str, Any] = {}
        if timeout is not None:
            options["timeout"] = timeout
        if cwd is not None:
            options["cwd"] = cwd
        if child is not None:
            options["child"] = child
        result = self._execute(cmd, **options)
        result.dispatched_unix = dispatched
        return result

    @staticmethod
    def _is_stale_artifact(path: Path, min_mtime: float | None) -> bool:
        """True if *path* predates the dispatched command and must be skipped.

        File-based boundary results are age-gated
        against ``SubprocessResult.dispatched_unix`` so a leftover artifact
        from an earlier run is never parsed as fresh (a build that fails to
        compile would otherwise leave the previous run's report to read as a pass). A file whose mtime cannot
        be read is treated as stale rather than risk a wrong parse.
        """
        if min_mtime is None:
            return False
        try:
            fresh = path.stat().st_mtime >= min_mtime
        except OSError:
            logger.debug("boundary: could not stat %s", path, exc_info=True)
            return True
        if not fresh:
            logger.debug("boundary: skipping stale artifact %s (predates dispatch)", path)
        return not fresh


class BooleyFlow(FlowMechanics, EndpointContext):
    """Source-compatible Custom Flow extension with its historical CLI hooks.

    A Custom Flow registers its arguments in ``_add_args`` and implements
    ``_build_command`` and ``_interpret_result``; one that needs more than one
    subprocess overrides ``_run`` instead. An empty command fails with
    ``EXIT_ERROR``, "No command to execute". The base owns the timeout,
    process-tree cleanup, and output capture, and points Python bytecode and
    pytest caches at runtime storage, so a Flow must not depend on cache files
    in the source checkout. ``booley.flows.flow_config.flow_section(name,
    work_dir)`` returns the ``[flows.<name>]`` table.

    Class attributes:

    - ``target_required`` (default ``True``): require ``--target`` on the CLI and
      ``target`` in the MCP schema. Set ``False`` when the Flow runs both with and
      without a Target; ``self.args.target`` is then ``""`` when omitted.
    - ``accepts_target`` (default ``True``): register ``--target``. Set ``False``
      for a Flow that never operates on a Target, so callers cannot pass a stray
      one; ``self.args`` then has no ``target``.
    - ``non_persisting_dry_run`` (default ``False``): when ``True`` and
      ``self.args.dry_run`` is truthy, skip Job admission, ``build/`` creation,
      Flow-start state cleanup, and ``report.json``.

    ``--dry-run`` is not inherited. Register it in ``_add_args`` (it then appears
    over MCP as ``dry_run``) and handle it in ``_build_command`` or ``_run``.
    """

    def _memory_admitted(self) -> bool:
        """A Custom Flow runs commands in the Sandbox, so memory admission covers it (ADR 0087)."""
        return True

    def prepare_endpoint_invocation(self) -> PreparedInvocation | EndpointOutcome:
        """The ordinary run, sized as the Flow's one phase for the Target it was given.

        The phase is keyed by the Flow's name and the ``--target`` value, or the
        empty Target when none was given: the key ``_execute_local`` records.
        """
        return OrdinaryRunInvocation(self._run, (JobRequest(self.name, self._selected_target),))

    def _run(self) -> EndpointOutcome:
        """Execute subprocess and interpret results."""
        cmd = self._build_command()
        if not cmd:
            return EndpointOutcome(
                exit_code=EXIT_ERROR, report_text="No command to execute", refused=True
            )
        proc_result = self._execute(cmd)
        return self._interpret_result(proc_result)

    def _build_command(self) -> list[str]:
        """Build a subprocess command for command-backed Flows.

        A direct Custom Flow may instead override :meth:`_run`.
        """
        raise NotImplementedError

    def _interpret_result(self, result: SubprocessResult) -> EndpointOutcome:
        """Interpret output for command-backed Flows."""
        raise NotImplementedError


RequestT = TypeVar("RequestT", bound=FlowRequest)


@dataclass(frozen=True)
class TargetSelectionInvocation(PreparedInvocation):
    """A built-in Flow run over the Target selection resolved during preparation."""

    flow: BuiltinFlow
    selection: PreparedTargetSelection | None
    run_endpoint: Callable[[], EndpointOutcome]

    def run(self, admission: object | None) -> EndpointOutcome:  # noqa: ARG002 — implements PreparedInvocation.run
        return self.run_endpoint()

    def _selected_handles(self) -> tuple[TargetHandle, ...]:
        """The prepared Targets, or none when the invocation no longer matches them."""
        args = self.flow.args
        if self.selection is not None and self.selection.matches(args.work_dir, args.target):
            return self.selection.handles
        return ()

    def job_requests(self) -> tuple[JobRequest, ...] | None:
        handles = self._selected_handles()
        return self.flow.memory_job_requests(handles) if handles else None


class BuiltinFlow(FlowMechanics, EndpointState, Generic[RequestT]):
    """Invocation seam shared only by Booley's five shipped Flows.

    The Flow is the single owner of its per-invocation state; every entry point
    starts an invocation through ``_start_invocation``. Built-ins never inherit
    ``EndpointContext``; only Custom Flows (``BooleyFlow``) do.
    """

    request_type: ClassVar[type[FlowRequest]] = FlowRequest
    argument_adapter: ClassVar[type[BuiltinArguments]] = BuiltinArguments
    owns_cli_logging: ClassVar[bool] = True
    _refuse_disabled_in_pre_state_gate: ClassVar[bool] = False
    # The in-process caller's explicit CLI origin and outer Project; None reads the env marker.
    _cli_invocation: CliInvocation | None = None

    # Families a non-strict Project may judge under conventional names (lint_clean, ...).
    conventional_families: ClassVar[frozenset[str]] = frozenset()

    target_required: bool = False
    target_help: str = SurfaceHelp(
        "FuseSoC .core Target name(s) this run applies to. The CLI flag may be "
        "repeated or its value comma-separated; MCP accepts one comma-separated string. "
        "List available Targets with `booley targets`. When omitted, exactly one "
        "eligible Target is selected and announced; zero or multiple eligible Targets "
        "fail and list the eligible Targets.",
        cli=(
            "FuseSoC .core Target name(s) to run. Repeat the flag or separate names "
            "with commas. List available Targets with `booley targets`."
        ),
    )

    def __init__(self) -> None:
        self._start_invocation()

    def _start_invocation(self, request: FlowRequest | None = None) -> None:
        """Start one invocation: fresh EndpointState fields, request and Flow extras."""
        EndpointState.__init__(self)  # new invocation id, display identity, ...
        self._args = request
        self.publication_resources = contextlib.ExitStack()
        self.reset_report_metadata()
        job_resources.clear_label()  # a stage label must not outlive its invocation

    @property
    def args(self) -> RequestT:
        return cast(RequestT, super().args)

    def reset_report_metadata(self) -> None:
        """Clear invocation-local metadata before admission gates."""
        super().reset_report_metadata()
        self.cycle_report_json: str | None = None
        self._prepared_target_selection = None
        self.begin_invocation()

    def _finalize_result(self, result: EndpointOutcome) -> None:
        result.cycle_report_json = self.cycle_report_json or "{}"
        super()._finalize_result(result)

    def execute_prepared(self) -> ExecutionResult:
        """Keep invocation resources alive through final report publication."""
        with self.publication_resources:
            return super().execute_prepared()

    def prepare_target_endpoint(self) -> EndpointOutcome | None:
        """Resolve the complete Target selection before admission."""
        if not self._selects_targets or self.manifest_names_targets():
            return None
        try:
            selection = PreparedTargetSelection.resolve(
                self.args.work_dir,
                self.args.target,
                for_flow=self._target_flow,
                select_omitted=not self.target_required,
            )
        except (FuseSocError, OSError, ValueError) as exc:
            return EndpointOutcome(
                exit_code=EXIT_ERROR, report_text=f"{self.name} Target selection failed: {exc}"
            )
        self._prepared_target_selection = selection
        self.set_report_targets([handle.selector for handle in selection.handles])
        if selection.automatic:
            self.args.target = selection.target_arg
            self._automatic_target_notice = endpoint_reporting.automatic_target_notice(
                self.name, selection.target_arg
            )
        return None

    # The Flow whose Targets this Flow runs on; None runs on its own.
    target_selection_flow: ClassVar[str | None] = None

    @property
    def _target_flow(self) -> str:
        return self.target_selection_flow or self.name

    @property
    def _selects_targets(self) -> bool:
        """Whether this built-in Flow resolves a Target selection before admission."""
        return self.accepts_target and self._target_flow in TARGET_AWARE_FLOWS

    def prepare_endpoint_invocation(self) -> PreparedInvocation | EndpointOutcome:
        """Carry the resolved Target selection, or just the ordinary run when none is selected."""
        if self._selects_targets:
            return TargetSelectionInvocation(self, self._prepared_target_selection, self._run)
        return OrdinaryRunInvocation(self._run)

    def _selected_build_trees(
        self, trees_of: Callable[[TargetHandle], Iterable[Path]]
    ) -> frozenset[Path] | None:
        """The build trees of every selected Target; ``None`` when no selection was prepared."""
        selection = self._prepared_target_selection
        if selection is None:
            return None
        return frozenset(tree for handle in selection.handles for tree in trees_of(handle))

    def _selected_target_selection(self) -> PreparedTargetSelection:
        """Return the complete selection prepared for this invocation."""
        prepared = getattr(self, "_prepared_target_selection", None)
        if prepared is not None and prepared.matches(self.args.work_dir, self.args.target):
            return prepared
        return PreparedTargetSelection.resolve(
            self.args.work_dir, self.args.target, for_flow=self._target_flow
        )

    def _selected_target_handles(self) -> tuple[TargetHandle, ...]:
        """Return the immutable selection prepared for this invocation."""
        return self._selected_target_selection().handles

    # The fixed order of a run: select Targets, refuse an empty selection, refuse
    # a disabled Flow, validate the request, plan, answer a dry run, refuse
    # planning errors, reserve the invocation directory. A Flow calls these two
    # methods with its planning between them.

    def _refuse_before_planning(self) -> tuple[TargetHandle, ...] | EndpointOutcome:
        """The selected Targets, or the first refusal before planning."""
        handles = self._selected_target_handles()
        if not handles:
            return EndpointOutcome(exit_code=EXIT_ERROR, report_text=self._no_target_text())
        if not self._flow_enabled():
            return self._disabled_outcome()
        return self._refuse_request(handles) or handles

    def _no_target_text(self) -> str:
        """The refusal of an empty Target selection."""
        return (
            f"{self.name}: no Target selected. Pass --target <name> "
            "(bare name if unambiguous, else vlnv#name)."
        )

    def _refuse_request(
        self,
        handles: tuple[TargetHandle, ...],  # noqa: ARG002 — hook; Flows with checks read it
    ) -> EndpointOutcome | None:
        """The Flow's request validation and run-policy refusals for *handles*."""
        return None

    def _finish_planning(
        self, errors: Sequence[str], dry_run: Callable[[], EndpointOutcome], detail: dict[str, Any]
    ) -> EndpointOutcome | None:
        """Answer a dry run or refuse planning errors; else reserve the invocation directory."""
        if self.args.dry_run:
            return dry_run()
        if errors:
            return self._planning_failure(errors, detail)
        self.reserve_invocation_dir()
        return None

    def _planning_failure(self, errors: Sequence[str], detail: dict[str, Any]) -> EndpointOutcome:
        """The one refusal of a run whose planning reported *errors*."""
        return EndpointOutcome(
            exit_code=EXIT_ERROR,
            report_text=f"{self.name} planning failed: " + "; ".join(errors),
            detail=detail,
        )

    def memory_job_requests(
        self, handles: tuple[TargetHandle, ...]
    ) -> tuple[JobRequest, ...] | None:
        """The Resource History requests of a Job over *handles* (``None`` when unknown).

        One request per selected Target. A ``--baseline`` run runs the same
        Target at the baseline revision, so it adds no further request.
        """
        selectors = dict.fromkeys(handle.selector for handle in handles)
        return tuple(JobRequest(self.name, selector) for selector in selectors)

    def parse_args(self, argv: list[str] | None = None) -> RequestT:
        self._start_invocation(builtin_cli.parse_request(self, argv))
        return self.args

    def begin_invocation(self) -> None:
        """Drop whatever this Flow object kept from an earlier invocation.

        Called wherever a new invocation starts: a new Flow, a newly
        parsed request, and the preparation of its execution. A Flow
        that keeps per-invocation state overrides this to start it afresh, so
        one Flow object never answers a request from another request's state.
        """

    def execute(self, request: RequestT) -> ExecutionResult:
        """Execute typed input through a fresh, transport-independent invocation."""
        if not isinstance(request, self.request_type):
            raise TypeError(f"{self.name} requires {self.request_type.__name__}")
        self._start_invocation(replace(request))
        endpoint_cli.apply_environment(self._args, self.endpoint_kind)
        return self.execute_prepared()

    def execute_cli(self, argv: list[str] | None = None) -> ExecutionResult:
        return builtin_cli.execute_cli(self, argv)

    def main(self, argv: list[str] | None = None) -> int:
        return self.execute_cli(argv).exit_code

    def cli(self) -> None:
        endpoint_cli.cli(self)

    default_timeout: ClassVar[int] = 600
    # True when the timeout budget is the whole run's, not each work unit's.
    timeout_covers_whole_run: ClassVar[bool] = False
    non_persisting_dry_run = True

    @classmethod
    def job_time_budget_s(
        cls,
        arguments: Mapping[str, Any],  # noqa: ARG003 — overridden by the shipped Flows
        work_dir: Path | None,  # noqa: ARG003 — overridden by the shipped Flows
    ) -> int:
        """One call's Job time budget in seconds, before the ``default_timeout`` floor.

        The outer watchdog never waits less than ``default_timeout``.

        *arguments* are the call's tool arguments; *work_dir* is its explicit
        ``work_dir`` (``None`` means the current directory). A Flow whose budget
        does not depend on the call needs only its default timeout.
        """
        return cls.default_timeout

    @classmethod
    def result_card_links(
        cls,
        worktree: Path,  # noqa: ARG003
        report_path: Path | None,  # noqa: ARG003
        report: Mapping[str, Any] | None,  # noqa: ARG003
        *,
        features: frozenset[str] = frozenset(),  # noqa: ARG003
    ) -> tuple[ResultCardLink, ...]:
        """Extra result-card links or notes for one finished Job of *worktree*."""
        return ()

    @classmethod
    def _call_timeout_ms(cls, arguments: Mapping[str, Any], work_dir: Path | None) -> int:
        """The call's work-unit budget: ``timeout_ms`` > configured > default."""
        return resolve_timeout_ms(cls.name, work_dir, requested_timeout_ms(arguments))

    @staticmethod
    def _requested_target_count(arguments: Mapping[str, Any]) -> int:
        """Count comma-separated Target selectors without resolving Project state."""
        raw_target = str(arguments.get("target") or "").strip()
        return max(1, len([token for token in raw_target.split(",") if token.strip()]))

    def _dry_run_result(self, plan: object) -> EndpointOutcome:
        """Render and persist one normalized built-in Flow plan."""
        from booley.flows.plan import FlowPlan

        if not isinstance(plan, FlowPlan):
            raise TypeError("built-in dry-run requires a FlowPlan")
        payload = plan.as_dict()
        # Every Flow entry resolves a report directory before it plans.
        report_dir = self.args.report_dir
        assert report_dir is not None, "every Flow entry resolves a report directory"
        report_path = Path(report_dir) / self.name / "flow_plan.json"
        self.make_report_dir(report_path.parent)
        serialized = json.dumps(payload, indent=2) + "\n"
        temporary_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=report_path.parent,
                prefix=f".{report_path.name}.",
                delete=False,
            ) as temporary:
                temporary_path = Path(temporary.name)
                temporary.write(serialized)
            replace_file(temporary_path, report_path)
        finally:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)
        print(json.dumps(payload, indent=2))
        if plan.aggregate_errors:
            summary = "Dry-run planning failed: " + "; ".join(plan.aggregate_errors)
            exit_code = EXIT_ERROR
        else:
            summary = f"Dry run: {len(plan.work_units)} work unit(s)"
            exit_code = 0
        return EndpointOutcome(exit_code=exit_code, report_text=summary, detail=payload)

    def _timeout_ms(self) -> int:
        """Resolve the strict shared timeout precedence for this built-in Flow."""
        return resolve_timeout_ms(self.name, Path(self.args.work_dir), self.args.timeout_ms)

    def _pre_state_gate(self) -> EndpointOutcome | None:
        """Validate the shared invocation contract before dry-run can return."""
        if (rejection := super()._pre_state_gate()) is not None:
            return rejection
        try:
            self._timeout_ms()
        except BoundaryError as exc:
            return EndpointOutcome(exit_code=EXIT_ERROR, report_text=f"ERROR: {exc}")
        if not self.args.dry_run:  # a dry run persists nothing; Doctor's plain checks are dry runs
            self._sweep_leftovers()
        return None

    def _sweep_leftovers(self) -> None:
        """Delete what older Booley versions left in the Project; a failure only warns."""
        try:
            sweep_leftovers(Path(self.args.work_dir))
        except OSError as exc:
            logger.warning("Could not remove files older Booley versions left: %s", exc)

    def _get_timeout(self) -> int:
        """Return the active work-unit budget in whole seconds."""
        return max(1, self._timeout_ms() // 1000)


#: Seconds ``_drain_after_kill`` waits for pipes a surviving descendant still holds.
_FLOW_KILL_DRAIN_TIMEOUT_S = 10


def _drain_after_kill(proc: subprocess.Popen) -> tuple[str, str]:
    """Read whatever the killed tree already wrote, without hanging on it.

    The group has been signalled, so the pipes should close promptly; a short
    second budget guards the pathological case (a descendant that survived
    SIGKILL, e.g. stuck in uninterruptible I/O, still holding the write end).
    Partial output beats no output — the tail is usually where the hang is.
    """
    try:
        stdout, stderr = proc.communicate(timeout=_FLOW_KILL_DRAIN_TIMEOUT_S)
    except subprocess.TimeoutExpired as exc:
        with contextlib.suppress(OSError):
            proc.kill()
        stdout, stderr = exc.stdout, exc.stderr
    except (OSError, ValueError):
        # Pipes already closed/invalidated by the kill — nothing to salvage.
        return "", ""
    return _decode_output(stdout), _decode_output(stderr)


def _decode_output(data: str | bytes | None) -> str:
    """Safely decode subprocess output that may be str, bytes, or None."""
    if data is None:
        return ""
    if isinstance(data, bytes):
        return data.decode("utf-8", errors="replace")
    return data
