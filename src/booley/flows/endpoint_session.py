"""Preparation and invocation stages for the shared coordinator."""

from __future__ import annotations

import logging
import sys
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar, Protocol

from booley.core import booley_dir_parts
from booley.core.booley_dir import BooleyPaths, create_build_folder
from booley.core.directories import run_roots
from booley.flows import state_retention
from booley.flows.endpoint_admission import AdmissionContext
from booley.flows.endpoint_reporting import (
    ElapsedClockEndpoint,
    ReportRootEndpoint,
    ReportRunEndpoint,
    StdoutWitness,
    release_report_run,
    removed_root,
    report_root_removed,
    runtime_report_root,
    start_elapsed_clock,
)
from booley.flows.prepared_invocation import PreparedExecution
from booley.flows.run_root_watchdog import RunRootWatchdog
from booley.runtime.endpoint_execution import (
    EXIT_ERROR,
    EndpointOutcome,
    ExecutionResult,
    normalize_completion_error,
)
from booley.runtime.exception_diagnostics import (
    exception_report_text,
    print_exception_diagnostic,
    write_exception_diagnostic,
)

if TYPE_CHECKING:
    from booley.flows.prepared_invocation import PreparedInvocation


logger = logging.getLogger(__name__)


class SessionEndpoint(ReportRootEndpoint, ElapsedClockEndpoint, ReportRunEndpoint, Protocol):
    """Endpoint state and hooks consumed by preparation and invocation stages."""

    endpoint_kind: ClassVar[str]
    name: str
    _invocation_id: str
    _requeue_cleanup_errors: list[Exception]
    _stdout_witness: StdoutWitness | None

    def reset_report_metadata(self) -> None: ...
    def report_run_kept(self, run: state_retention.HeldRun) -> bool: ...
    def own_build_trees(self) -> frozenset[Path] | None: ...
    def _flow_enabled(self) -> bool: ...
    def _pre_state_gate(self) -> EndpointOutcome | None: ...
    def _apply_pre_state_gate(self) -> EndpointOutcome | None: ...
    def _default_target_args(self) -> None: ...
    def prepare_target_endpoint(self) -> EndpointOutcome | None: ...
    def prepare_endpoint_invocation(self) -> PreparedInvocation | EndpointOutcome: ...
    def write_report(self, result: EndpointOutcome) -> Path | None: ...
    def _publish_console_report(self, result: EndpointOutcome) -> None: ...
    def _is_non_persisting_dry_run(self) -> bool: ...
    def transcript_path(self) -> Path | None: ...
    def _finalize_result(self, result: EndpointOutcome) -> None: ...
    def _finish_main(self, result: EndpointOutcome, *, persist_report: bool) -> int: ...


def apply_pre_state_gate(endpoint: SessionEndpoint) -> EndpointOutcome | None:
    """Render an early gate rejection without reading or writing ticket state."""
    result = endpoint._pre_state_gate()
    if result is None:
        return None
    endpoint._publish_console_report(result)
    return result


def _booley_dir_report_root(endpoint_kind: str, work_dir: Path) -> tuple[Path, Path]:
    """Return the checkout's report root and the Booley Directory whose ``build/`` holds it."""
    entry = (
        booley_dir_parts.FLOW_REPORTS
        if endpoint_kind == "flow"
        else booley_dir_parts.MCP_TOOL_REPORTS
    )
    paths = BooleyPaths.for_checkout(work_dir)
    return paths.path(entry), paths.checkout_dir


def default_report_root(endpoint_kind: str, work_dir: Path) -> Path:
    """Report root a run without ``--report-dir`` writes to from this environment."""
    return (
        runtime_report_root(endpoint_kind) or _booley_dir_report_root(endpoint_kind, work_dir)[0]
    )


def _apply_default_endpoint_report_root(endpoint: SessionEndpoint) -> EndpointOutcome | None:
    """Select durable Booley Directory after adapters can supply a runtime root."""
    if (
        endpoint.endpoint_kind not in {"flow", "specialist"}
        or endpoint.args.report_dir is not None
    ):
        return None
    try:
        root, booley_dir = _booley_dir_report_root(
            endpoint.endpoint_kind, Path(endpoint.args.work_dir)
        )
    except (OSError, RuntimeError, ValueError) as exc:
        result = EndpointOutcome(
            exit_code=EXIT_ERROR,
            report_text=f"Endpoint report directory could not be resolved: {exc}",
        )
        endpoint._publish_console_report(result)
        return result
    endpoint.args.report_dir = root
    # The report writers create build/ with its .gitignore (``make_report_dir``).
    endpoint._report_build_booley_dir = booley_dir
    return None


def _prepare_endpoint_report_root(endpoint: SessionEndpoint) -> EndpointOutcome | None:
    """Select the default root, then anchor a Flow's report directory at the current directory.

    Simulation Record storage is absolute, so a relative report directory would no longer
    contain the run's own Record.
    """
    result = _apply_default_endpoint_report_root(endpoint)
    if result is None and endpoint.endpoint_kind == "flow":
        endpoint.args.report_dir = Path(endpoint.args.report_dir).absolute()
    return result


def _record_run_roots(endpoint: SessionEndpoint) -> None:
    """Remember the checkout and its existing Booley Directory, which the run must not recreate."""
    checkout = Path(endpoint.args.work_dir).absolute()
    booley_dir: Path | None
    try:
        booley_dir = BooleyPaths.for_checkout(checkout).checkout_dir
    except (OSError, RuntimeError, ValueError):
        booley_dir = None
    if booley_dir is not None and not booley_dir.is_dir():
        booley_dir = None
    endpoint._run_roots = (checkout, booley_dir)
    endpoint._removed_run_root = None


def _live_roots(endpoint: SessionEndpoint) -> list[Path]:
    """The recorded checkout and Booley Directory, which the run must not recreate."""
    return [root for root in endpoint._run_roots or () if root is not None]


def prepare_execution(endpoint: SessionEndpoint) -> PreparedExecution | EndpointOutcome:
    """Adapt CLI arguments into one prepared execution request."""
    start_elapsed_clock(endpoint)
    # An interrupted earlier run on this endpoint skipped finish.
    release_report_run(endpoint, invocation_ended=True)
    endpoint.reset_report_metadata()
    endpoint._requeue_cleanup_errors.clear()
    endpoint._stdout_witness = None
    if (early_outcome := endpoint._apply_pre_state_gate()) is not None:
        return early_outcome
    if (early_outcome := _prepare_endpoint_report_root(endpoint)) is not None:
        return early_outcome
    _record_run_roots(endpoint)
    endpoint._default_target_args()
    if (selection_error := _prepare_target(endpoint)) is not None:
        return selection_error
    invocation = endpoint.prepare_endpoint_invocation()
    if isinstance(invocation, EndpointOutcome):
        endpoint._publish_console_report(invocation)
        return invocation
    return _prepared_execution(endpoint, invocation)


def _prepare_target(endpoint: SessionEndpoint) -> EndpointOutcome | None:
    """Resolve the Target selection, publishing a refusal."""
    target_error = endpoint.prepare_target_endpoint()
    if target_error is not None:
        endpoint.write_report(target_error)
        endpoint._publish_console_report(target_error)
    return target_error


def _prepared_execution(
    endpoint: SessionEndpoint, invocation: PreparedInvocation
) -> PreparedExecution:
    """Carry the prepared invocation once all preparation gates have succeeded."""
    return PreparedExecution(
        non_persisting_dry_run=endpoint._is_non_persisting_dry_run(), invocation=invocation
    )


def _transcript_diagnostic_path(endpoint: SessionEndpoint) -> Path | None:
    if getattr(endpoint.args, "transcript_dir", None) is None:
        return None
    try:
        return endpoint.transcript_path()
    except Exception:
        logger.debug("Could not resolve endpoint transcript diagnostic path", exc_info=True)
        return None


def _exception_outcome(
    endpoint: SessionEndpoint, prepared: PreparedExecution, exc: Exception
) -> EndpointOutcome:
    logger.debug("Endpoint %s failed with exception", endpoint.name, exc_info=True)
    persist = not prepared.non_persisting_dry_run
    transcript_path = _transcript_diagnostic_path(endpoint) if persist else None
    diagnostic_path = write_exception_diagnostic(
        exc,
        endpoint_name=endpoint.name,
        invocation_id=endpoint._invocation_id,
        report_dir=endpoint.args.report_dir,
        transcript_path=transcript_path,
        persist=persist,
    )
    if removed_root(endpoint) is not None and (diagnostic_path is not None or not persist):
        # The final text names the removed root, so the traceback goes to the terminal.
        print_exception_diagnostic(exc)
    return EndpointOutcome(
        exit_code=EXIT_ERROR,
        report_text=exception_report_text(endpoint.name, exc, diagnostic_path),
    )


def _run_watched(
    endpoint: SessionEndpoint, prepared: PreparedExecution, admission: object | None
) -> EndpointOutcome:
    """Run the invocation, stopping it when a run root is removed.

    ``finish_execution`` names the removed root, so the stopped run fails; it is
    not cancelled, unlike one the user interrupted.
    """
    watchdog = RunRootWatchdog(lambda: removed_root(endpoint))
    result = EndpointOutcome(exit_code=EXIT_ERROR)
    try:
        with watchdog:
            try:
                invocation = prepared.invocation
                result = invocation.run(admission if invocation.borrows_admission else None)
            except Exception as exc:  # noqa: BLE001 — normalize the endpoint plugin boundary
                result = _exception_outcome(endpoint, prepared, exc)
    except KeyboardInterrupt:
        watchdog.close()  # the interrupt may have cut the exit's join short
        if watchdog.removed is None:
            raise
    return result


def invoke_endpoint(
    endpoint: SessionEndpoint, prepared: PreparedExecution, *, admission: object | None
) -> EndpointOutcome:
    """Run the prepared invocation under the neutral coordinator."""
    witness = StdoutWitness(sys.stdout)
    endpoint._stdout_witness = witness
    endpoint._holds_report_run = True
    sys.stdout = witness  # type: ignore[assignment]
    try:
        with run_roots(*_live_roots(endpoint)):
            _prepare_build_folder(endpoint, prepared)
            _clean_flow_start_state(endpoint, prepared)
            result = _run_watched(endpoint, prepared, admission)
    finally:
        sys.stdout = witness.wrapped
    _attach_memory_warning(result, admission)
    endpoint._finalize_result(result)
    return result


def _prepare_build_folder(endpoint: SessionEndpoint, prepared: PreparedExecution) -> None:
    """Create the checkout's ``build/`` holding its ``.gitignore`` before a Flow runs.

    Every Build Booley State tree a Flow writes (edalize builds, Simulation runs and
    their locks) lies below it (ADR 0111). A refused or non-persisting dry run never
    gets here, so it leaves the Booley Directory as it was. A failure is left to the
    writer that needs the folder.
    """
    booley_dir = (endpoint._run_roots or (None, None))[1]
    if endpoint.endpoint_kind != "flow" or prepared.non_persisting_dry_run or booley_dir is None:
        return
    with suppress(OSError):
        create_build_folder(booley_dir)


def _clean_flow_start_state(endpoint: SessionEndpoint, prepared: PreparedExecution) -> None:
    """Delete the Project's old Flow output as an enabled Flow starts (#7254, #7255, #7248).

    The checkout's report runs and transcripts under the recorded Booley Directory's
    own roots are cleaned, never a custom ``--report-dir``, and so are the Project's
    old ``job_logs`` sessions; a refused, disabled or non-persisting dry run deletes
    nothing.
    The cleanup never raises and never changes the run's outcome.
    """
    checkout, booley_dir = endpoint._run_roots or (None, None)
    if (
        endpoint.endpoint_kind != "flow"
        or prepared.non_persisting_dry_run
        or checkout is None
        or booley_dir is None
        or not endpoint._flow_enabled()
    ):
        return
    report_dir = endpoint.args.report_dir
    state_retention.clean_flow_start_state(
        checkout,
        booley_dir,
        flow=endpoint.name,
        keeps=endpoint.report_run_kept,
        own_build_trees=endpoint.own_build_trees(),
        report_dir=None if report_dir is None else Path(report_dir),
    )


def _attach_memory_warning(result: EndpointOutcome, admission: object | None) -> None:
    """Put the Job's memory warning, then its work items' distinct ones, in the result."""
    if result.refused or not isinstance(admission, AdmissionContext):
        return
    item_warnings = [] if admission.memory_sizing is None else admission.memory_sizing.warnings
    warnings = list(dict.fromkeys(filter(None, (admission.memory_warning, *item_warnings))))
    if not warnings:
        return
    text = "\n".join(warnings)
    result.detail["memory_admission_warning"] = text
    result.report_text = "\n".join(filter(None, (result.report_text, text)))


def finish_execution(
    endpoint: SessionEndpoint, prepared: PreparedExecution, outcome: EndpointOutcome
) -> ExecutionResult:
    """Publish completion: refresh the report, then the console report."""
    for cleanup_error in endpoint._requeue_cleanup_errors:
        normalize_completion_error(outcome, cleanup_error, "retire the killed attempt's progress")
    endpoint._requeue_cleanup_errors.clear()
    removed = removed_root(endpoint)
    if removed is not None:
        outcome.exit_code = EXIT_ERROR
        outcome.report_text = f"{endpoint.name} failed: {removed} was removed during the run"
    persist_report = not prepared.non_persisting_dry_run and not report_root_removed(endpoint)
    try:
        with run_roots(*_live_roots(endpoint)):
            exit_code = endpoint._finish_main(outcome, persist_report=persist_report)
    finally:
        release_report_run(endpoint, invocation_ended=True)  # also when publication failed
    return ExecutionResult(exit_code=exit_code, outcome=outcome)
