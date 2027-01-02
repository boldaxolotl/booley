"""Async Job submission, polling, cancellation, and handoff formatting."""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager, nullcontext
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from mcp.types import CallToolResult, TextContent

from booley.core.boundary import BoundaryError, as_dict, require_finite_number
from booley.core.timefmt import rfc3339_from_datetime
from booley.mcp import (
    _subprocess_runner,
    call_context,
    catalog,
    endpoint_process,
    flow_result_text,
    job_ownership,
    job_results,
    measure_tool,
    schema_extractor,
)
from booley.mcp.call_context import CallContext
from booley.mcp.job_lifecycle import JobActivity, JobLifecycle, JobPoll, JobResult, OwnedPoll
from booley.mcp.job_notice import requested_targets
from booley.mcp.job_ownership import Caller
from booley.mcp.wait_chain import WaitChains
from booley.measurement import mcp_job
from booley.runtime import job_records as jobrec
from booley.runtime import pid

is_pid_alive = pid.is_pid_alive

# ADR 0087: a Job that memory admission admits can wait in the queue
# for as long as other Jobs hold the memory, so its MCP call runs as a detached
# background Job (submit -> poll) and hands back a run_id once the inline wait
# ends. The catalog derives each definition's ``memory_admitted`` from the
# endpoint class; every other endpoint runs inline.

# How long a submit (and each poll) blocks inline before handing back a run_id.
# Must sit safely under the generic MCP client's ~60-90s call cap so the caller
# never times out mid-wait. Short runs finish inside this window and return
# their full result inline — indistinguishable from the old synchronous path.
# The historical 50s ceiling came from the clients' default MCP-tool-call caps
# (Claude Code kills at 60s out of the box — measured on 2.1.205
# on 2026-07-09). Both sandbox clients now get a 2h cap from the same
# image this server ships in (Dockerfile ENV MCP_TOOL_TIMEOUT + the
# registrar's per-server timeout / tool_timeout_sec), so the waits are sized
# for token economics instead: 240s keeps the polling agent inside the
# Anthropic prompt-cache TTL (~5 min), so every RUNNING round-trip is a cheap
# cache read. Do not raise past ~270s: besides the per-poll cache miss, the
# client's HTTP layer kills a header-less (json_response=True) request at
# ~300s no matter what the MCP-tool timeout is set to — see
# POLL_WAIT_SECONDS_MAX. Interactive Claude Code also moves an MCP call to the
# background after 120s by default; the image ENV
# CLAUDE_CODE_MCP_AUTO_BACKGROUND_MS lifts that past this wait (issue #2627).
DEFAULT_JOB_INLINE_WAIT_SECONDS = schema_extractor.DEFAULT_JOB_INLINE_WAIT_SECONDS

# Ceiling for the caller-supplied booley_poll 'wait_seconds'. The binding
# limit is NOT the configured 2h client cap but the HTTP layer beneath it:
# With json_response=True the response carries no headers until the MCP tool
# returns, and Node's undici kills a header-less request at ~300s (measured
# 295s on 2026-07-09) regardless of MCP_TOOL_TIMEOUT. 270s
# stays under that with margin — and also inside the Anthropic prompt-cache
# TTL, so even a max-length poll costs the caller only a cheap cache read.
# Claude Code's 120s default auto-background limit would cut a poll short too;
# the image ENV CLAUDE_CODE_MCP_AUTO_BACKGROUND_MS must stay above this ceiling.
POLL_WAIT_SECONDS_MAX = schema_extractor.WAIT_SECONDS_MAX

# Closes every reply that leaves a Job running (#8579).
_WAIT_RULE = (
    f"Make one '{catalog.POLL_MCP_TOOL_NAME}' call per message: parallel calls do not wait "
    "longer. Never wait with 'sleep': it delays seeing finished Jobs."
)


def job_inline_wait_seconds() -> float:
    """Inline wait before a submit hands back a run_id (0 → detach immediately)."""
    val = _subprocess_runner.env_timeout_seconds(
        "BOOLEY_MCP_JOB_INLINE_WAIT_SECONDS", DEFAULT_JOB_INLINE_WAIT_SECONDS
    )
    return val if val is not None else 0.0


def job_poll_wait_seconds() -> float:
    """How long a single poll blocks waiting for the job (0 → return at once)."""
    val = _subprocess_runner.env_timeout_seconds(
        "BOOLEY_MCP_JOB_POLL_WAIT_SECONDS", catalog.DEFAULT_JOB_POLL_WAIT_SECONDS
    )
    return val if val is not None else 0.0


def _requested_wait_seconds(arguments: Mapping[str, Any], default: Callable[[], float]) -> float:
    """Resolve and clamp a caller-supplied ``wait_seconds`` to ``[0, POLL_WAIT_SECONDS_MAX]``."""
    try:
        seconds = require_finite_number(arguments.get("wait_seconds"), field="wait_seconds")
    except BoundaryError:
        return default()
    return float(min(max(seconds, 0), POLL_WAIT_SECONDS_MAX))


def requested_poll_wait_seconds(arguments: Mapping[str, Any]) -> float:
    """Resolve how long this poll call should block waiting for the job."""
    return _requested_wait_seconds(arguments, job_poll_wait_seconds)


def requested_inline_wait_seconds(arguments: Mapping[str, Any]) -> float:
    """Resolve how long a memory-admitted submit should block inline before returning a run_id."""
    return _requested_wait_seconds(arguments, job_inline_wait_seconds)


def _report_dir_arg(argv: Sequence[str]) -> str | None:
    """Return the last non-empty ``--report-dir`` value before ``--``, or ``None``."""
    report_dir: str | None = None
    index = 0
    while index < len(argv):
        arg = argv[index]
        if arg == "--":
            break
        if arg == "--report-dir" and index + 1 < len(argv):
            value = argv[index + 1].strip()
            if value:
                report_dir = value
            index += 2
            continue
        if arg.startswith("--report-dir="):
            value = arg.partition("=")[2].strip()
            if value:
                report_dir = value
        index += 1
    return report_dir


def _is_specialist_record(rec: jobrec.JobRecord) -> bool:
    """True when *rec* represents a Specialist invocation."""
    if rec.endpoint in {"reviewer", "coverage_analyst"}:
        return True
    for index, arg in enumerate(rec.argv):
        if arg == "--":
            break
        if arg == "--transcript-dir" or arg.startswith("--transcript-dir="):
            return True
        if (
            arg == "-m"
            and index + 1 < len(rec.argv)
            and rec.argv[index + 1].startswith("booley.specialists.")
        ):
            return True
    return False


def _effective_report_root(
    rec: jobrec.JobRecord, located: job_results.LocatedJob | None, *, is_flow: bool | None = None
) -> str | None:
    """Derive the Job's effective report root without running Git or guessing subdirs."""
    if explicit := _report_dir_arg(rec.argv):
        return explicit
    if rec.endpoint in mcp_job.COMMAND_ENDPOINTS:
        if rec.report_root:
            return rec.report_root
        if located is not None and located.root is not None:
            return str(located.root / rec.run_id)
        return None
    use_mcp_tool_leaf = (not is_flow) if is_flow is not None else _is_specialist_record(rec)
    leaf = "mcp-tool-reports" if use_mcp_tool_leaf else "flow-reports"
    if rec.report_root:
        parent = Path(rec.report_root)
    elif located is not None and located.root is not None:
        parent = located.root.parent
    else:
        parent = endpoint_process.effective_runtime_root(os.environ)
    return str(parent / leaf)


_COVERAGE_EDIT_WARNING = (
    "Editing this Target's `.core`, RTL or testbench sources before its coverage build "
    "has compiled invalidates the run; to be safe, wait until the simulation is running, "
    "or, if you cannot tell, until the Job finishes."
)
_RESUME_PROBE_MAX_BYTES = 1024 * 1024
# Whether each resumed Job's checkpoint is a coverage one, by run_id.
_resumed_coverage: dict[str, bool] = {}


def _resume_from_arg(argv: Sequence[str]) -> str | None:
    """Return the last ``--resume-from`` value on *argv*, or ``None``."""
    checkpoint: str | None = None
    for index, arg in enumerate(argv):
        if arg == "--resume-from" and index + 1 < len(argv):
            checkpoint = argv[index + 1]
        elif arg.startswith("--resume-from="):
            checkpoint = arg.partition("=")[2]
    return checkpoint


def _checkpoint_is_coverage(path: Path) -> bool:
    """Read a checkpoint for presentation only; an unreadable or oversized one is not coverage."""
    try:
        # A FIFO or device would block the render.
        if not path.is_file() or path.stat().st_size > _RESUME_PROBE_MAX_BYTES:
            return False
        document: Any = json.loads(path.read_bytes())
        return document["checkpoint"]["workload"]["coverage"] is True
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        return False


def _coverage_edit_warning(rec: jobrec.JobRecord) -> str | None:
    """The source-edit warning for a coverage Job; ``None`` for any other Job."""
    if rec.endpoint != "sim":
        return None
    argv = rec.argv[: rec.argv.index("--")] if "--" in rec.argv else rec.argv
    if "--coverage" in argv or "--cov" in argv:
        return _COVERAGE_EDIT_WARNING
    call = jobrec.call_input(rec.argv)
    if call.get("coverage") is True:
        return _COVERAGE_EDIT_WARNING
    # A resume takes its coverage policy from the record, not from a flag.
    checkpoint = _resume_from_arg(argv)
    if checkpoint is None and isinstance(call.get("resume_from"), str):
        checkpoint = call["resume_from"]
    if checkpoint is None:
        return None
    if rec.run_id not in _resumed_coverage:
        _resumed_coverage[rec.run_id] = _checkpoint_is_coverage(Path(checkpoint))
    return _COVERAGE_EDIT_WARNING if _resumed_coverage[rec.run_id] else None


def _execution_context_lines(
    run_id: str, record: jobrec.JobRecord | None = None, *, is_flow: bool | None = None
) -> tuple[str, ...]:
    """Execution-context lines appended to handoff and running poll responses."""
    located = MCP_JOB_REPOSITORY.locate(run_id)
    rec = located.record if located is not None else record
    if rec is None:
        return ()
    lines: list[str] = []
    if rec.work_dir:
        lines.append(f"work_dir: {rec.work_dir}")
    if targets := requested_targets(rec.argv):
        lines.append(f"Target: {targets}")
    if report_root := _effective_report_root(rec, located, is_flow=is_flow):
        lines.append(f"report_root: {report_root}")
    if warning := _coverage_edit_warning(rec):
        lines.append(warning)
    return tuple(lines)


def _with_execution_context(
    message: str,
    run_id: str,
    record: jobrec.JobRecord | None = None,
    *,
    is_flow: bool | None = None,
) -> str:
    """Append execution context lines when a Job record is available."""
    lines = _execution_context_lines(run_id, record, is_flow=is_flow)
    return message if not lines else f"{message}\n" + "\n".join(lines)


def job_roots() -> tuple[Path, ...]:
    """Retained roots resolved by the durable Job owner."""
    return job_results.job_roots(container_root=call_context.container_jobs_root)


class McpJobRepository(job_results.JobRepository):
    """Wire the adapter's ``job_roots`` substitution point to shared lookup."""

    def roots(self) -> tuple[Path, ...]:
        return job_roots()


MCP_JOB_REPOSITORY = McpJobRepository()


def latest_report(
    endpoint: str | None = None,
    *,
    located: job_results.LocatedJob | None = None,
    context: CallContext | None = None,
) -> dict[str, Any] | None:
    return MCP_JOB_REPOSITORY.latest_report(endpoint, located=located, context=context)


def try_read_report() -> dict[str, Any] | None:
    return latest_report()


def job_record(run_id: str) -> jobrec.JobRecord | None:
    return MCP_JOB_REPOSITORY.record(run_id)


def job_phase(run_id: str) -> str:
    return MCP_JOB_REPOSITORY.phase(run_id)


def _phase_for_job(run_id: str, record: jobrec.JobRecord | None = None) -> str:
    """Resolve a live Job's display phase, using *record* when unpersisted."""
    if record is not None and job_record(run_id) is None:
        return MCP_JOB_REPOSITORY.phase_for_record(record)
    return job_phase(run_id)


def format_job_attached(
    name: str, run_id: str, *, record: jobrec.JobRecord | None = None, is_flow: bool | None = None
) -> str:
    """Message for a duplicate submit attached to the identical in-flight run."""
    message = (
        f"{_phase_for_job(run_id, record)}: an identical '{name}' run is already in "
        f"flight — attached to it instead of starting a duplicate "
        f"(run_id={run_id}). This is NOT the result. It belongs to the agent that "
        f"started it, so call the '{catalog.POLL_MCP_TOOL_NAME}' MCP tool with "
        f"run_id={run_id} and keep polling until it returns an EXIT_CODE. {_WAIT_RULE}"
    )
    return _with_execution_context(message, run_id, record, is_flow=is_flow)


def format_job_running(
    name: str, run_id: str, *, record: jobrec.JobRecord | None = None, is_flow: bool | None = None
) -> str:
    """Message returned when a heavy endpoint detaches past the inline wait."""
    phase = _phase_for_job(run_id, record)
    status = (
        f"is queued and has not started yet (run_id={run_id}). This is NOT the result — the run has not started."
        if phase.startswith("QUEUED")
        else f"is taking longer than the inline wait and is now running in the background "
        f"(run_id={run_id}). This is NOT the result — the run has not finished."
    )
    message = (
        f"{phase}: '{name}' {status} With several Jobs running, call "
        f"'{catalog.POLL_MCP_TOOL_NAME}' with no run_id to get whichever of your Jobs "
        f"finishes first; pass run_id={run_id} only to wait for this Job alone. Keep "
        f"polling until you have its EXIT_CODE. Pass/fail criteria are recorded only "
        f"when the run actually completes, so do not conclude the step until then. {_WAIT_RULE}"
    )
    return _with_execution_context(message, run_id, record, is_flow=is_flow)


def _polled_at() -> str:
    """The poll time, which keeps unchanged progress from reading as a stalled Job."""
    return f"Polled at {rfc3339_from_datetime(datetime.now(UTC), microseconds=True)}."


def format_job_running_poll(
    run_id: str,
    owned: bool = True,
    *,
    record: jobrec.JobRecord | None = None,
    is_flow: bool | None = None,
) -> str:
    """Message for a poll whose job is still running (or queued).

    *owned*: the polling agent started the Job, so an argument-free poll covers it.
    """
    advice = (
        f"With several Jobs running, call '{catalog.POLL_MCP_TOOL_NAME}' with no run_id to "
        f"handle whichever finishes first; pass run_id={run_id} again only to keep waiting "
        f"for this one."
        if owned
        else f"Call '{catalog.POLL_MCP_TOOL_NAME}' with run_id={run_id} again to keep waiting; "
        f"a poll with no run_id covers only Jobs you started."
    )
    rec = job_record(run_id) or record
    message = (
        f"{_phase_for_job(run_id, rec)}: job {run_id} is still in progress. "
        f"{_polled_at()} {advice} {_WAIT_RULE}"
    )
    progress = running_progress(run_id)
    if progress is None:
        return _with_execution_context(message, run_id, rec, is_flow=is_flow)
    if rec is not None and rec.endpoint in mcp_job.COMMAND_ENDPOINTS:
        return _with_execution_context(
            f"{message} {mcp_job.running_text(rec.endpoint, progress)}",
            run_id,
            rec,
            is_flow=is_flow,
        )
    completed = progress.get("completed_targets", [])
    pending = progress.get("pending_targets", [])
    phase = progress.get("phase", "running")
    checkpoint = (
        f"{message} Nonterminal checkpoint ({phase}): completed targets "
        f"{completed}; pending targets {pending}. This partial checkpoint is "
        "not a final Flow verdict."
    )
    return _with_execution_context(checkpoint, run_id, rec, is_flow=is_flow)


def running_progress(run_id: str) -> dict[str, Any] | None:
    return MCP_JOB_REPOSITORY.progress(run_id)


def _running_handoff_content(text: str, run_id: str) -> CallToolResult:
    """Running handoff text only; an unreadable checkpoint is noted, not fatal."""
    try:
        # Read only so that an unreadable checkpoint is reported.
        running_progress(run_id)
    except jobrec.JobRecordError as exc:
        return _subprocess_runner.text_result(f"{text}\nProgress unavailable: {exc}")
    return _subprocess_runner.text_result(text)


def _running_poll_content(
    run_id: str,
    caller: Caller | None = None,
    *,
    record: jobrec.JobRecord | None = None,
    is_flow: bool | None = None,
) -> CallToolResult:
    """Running poll card, text only, summarizing the latest durable checkpoint."""
    rec = job_record(run_id) or record
    owned = caller is None or rec is None or job_ownership.owns(rec, caller)
    # No structuredContent: Claude Code would show only that and hide the next action.
    return _subprocess_runner.text_result(
        format_job_running_poll(run_id, owned, record=rec, is_flow=is_flow)
    )


def chain_budget_seconds() -> float:
    """The wait that calls made back to back share: the inline wait.

    With the inline wait disabled (every submit detaches at once) it is the poll
    wait, so polls keep waiting.
    """
    return job_inline_wait_seconds() or job_poll_wait_seconds()


def _bounded_wait(
    jobs: JobManager, caller: Caller | None, requested: float
) -> AbstractContextManager[float]:
    """Cut *requested* to what the caller's chain has left; an ownerless call keeps it."""
    if caller is None or not caller.owner:
        return nullcontext(requested)
    return jobs.wait_chains.bounded(caller.owner, requested, chain_budget_seconds())


class JobManager(JobLifecycle):
    """MCP composition adapter; all lifecycle decisions belong to JobLifecycle."""

    _repository = MCP_JOB_REPOSITORY

    def __init__(self, lifetime: JobActivity | None = None) -> None:
        super().__init__(lifetime)
        self._endpoint_is_flow: dict[str, bool] = {}
        self.wait_chains = WaitChains()

    def seed_endpoint_kinds(self, mcp_tool_index: Mapping[str, Mapping[str, Any]]) -> None:
        for name, defn in mcp_tool_index.items():
            if "is_flow" in defn:
                self._endpoint_is_flow[name] = bool(defn["is_flow"])

    def remember_endpoint_kind(self, endpoint: str, is_flow: bool) -> None:
        self._endpoint_is_flow[endpoint] = is_flow

    def is_flow_endpoint(self, endpoint: str) -> bool | None:
        return self._endpoint_is_flow.get(endpoint)

    @staticmethod
    def _is_alive(process_id: int) -> bool:
        return is_pid_alive(process_id)

    @staticmethod
    async def _run_process(cmd: list[str], **kwargs: Any) -> tuple[int, str, str, bool]:
        return await _subprocess_runner.run_subprocess(cmd, **kwargs)

    def _record_for(self, run_id: str) -> jobrec.JobRecord | None:
        return self._submitted.get(run_id) or self._read_run(run_id)

    def result_text(self, run_id: str) -> str:
        """Render a finished job's result exactly like the synchronous path."""
        result = self.terminal_result(run_id)
        return self._result_card(result, record=self._record_for(run_id))

    def _is_flow_result(
        self, record: jobrec.JobRecord | None, report: dict[str, Any] | None
    ) -> bool:
        """Whether the Job ran as a Flow: its own report says, else the catalog.

        A Job kept across a restart may name an endpoint since removed or reused.
        """
        if report is not None and ("flow" in report or "mcp_tool" in report):
            return "flow" in report
        return record is not None and bool(self.is_flow_endpoint(record.endpoint))

    def _result_card(self, result: JobResult, *, record: jobrec.JobRecord | None = None) -> str:
        """The result text: a ``measure`` Job's own summary layout, else the generic card.

        A Flow's card shows the last queue line and ends by naming the run's files.
        """
        report = result.report if result.report_fresh else None
        is_measure = (
            report is not None and report.get("endpoint") == measure_tool.MEASURE_ENDPOINT
        ) or (record is not None and record.endpoint == measure_tool.MEASURE_ENDPOINT)
        if is_measure:
            return measure_tool.result_text(
                result.exit_code,
                result.stdout,
                result.stderr,
                report,
                run_id=None if record is None else record.run_id,
                work_dir=None if record is None else record.work_dir,
            )
        is_flow = self._is_flow_result(record, report)
        stderr = flow_result_text.keep_last_queue_line(result.stderr) if is_flow else result.stderr
        card = _subprocess_runner.format_mcp_tool_result(
            result.exit_code, result.stdout, stderr, result.report
        )
        if is_flow:
            card = flow_result_text.restore_queue_line(card, stderr)
        if not is_flow or report is None:
            return card
        run_file = (
            None if record is None else self._repository.run_file(record.endpoint, record.run_id)
        )
        return flow_result_text.name_files(card, report, run_file)

    def result_content(self, run_id: str, *, result: JobResult | None = None) -> CallToolResult:
        """``result_text`` as MCP content, with structuredContent attached unless a Flow ran.

        Only a *fresh* report (one that provably belongs to this run, see
        ``JobRepository.report``) is attached — the structured verdict must vouch for
        the run's outcome, unlike the text card, which may show a non-fresh
        report with its caveats spelled out. A Flow result is text only.
        """
        result = result or self.terminal_result(run_id)
        exit_code, report, report_fresh = result.exit_code, result.report, result.report_fresh
        record = self._record_for(run_id)
        content = [TextContent(type="text", text=self._result_card(result, record=record))]
        attached = report if report_fresh else None
        if self._is_flow_result(record, attached):
            attached = None
        return _subprocess_runner.with_structured_report(
            content, attached, is_error=exit_code != 0
        )


def reconcile_orphaned_jobs() -> None:
    """Delegate startup reconciliation to the Job lifecycle owner."""
    JobManager().reconcile_orphaned()


def _render_job_poll(
    state: JobPoll, jobs: JobManager, caller: Caller | None = None
) -> CallToolResult:
    if state.status == "unknown":
        return _subprocess_runner.error_result(
            f"Unknown run_id {state.run_id!r}. It may belong to a different project "
            f"run, or the job record has been cleaned up."
        )
    if state.status == "finished":
        content = jobs.result_content(state.run_id, result=state.result)
        if caller is not None:
            jobs.mark_read(state.run_id, caller)
        return content
    rec = state.record or job_record(state.run_id)
    is_flow = None if rec is None else jobs.is_flow_endpoint(rec.endpoint)
    return _running_poll_content(state.run_id, caller, record=state.record, is_flow=is_flow)


def _listed_progress(rec: jobrec.JobRecord) -> str | None:
    """What a running Job's entry says about its progress: units finished of the total."""
    if rec.endpoint in mcp_job.COMMAND_ENDPOINTS:
        progress = running_progress(rec.run_id)
        return None if progress is None else mcp_job.running_text(rec.endpoint, progress)
    if rec.endpoint != "sim":
        return None
    try:
        counts = as_dict((running_progress(rec.run_id) or {}).get("test_runs"))
    except jobrec.JobRecordError as exc:
        return f"Progress unavailable: {exc}"
    if counts is None:
        return None
    return (
        f"Progress: {counts.get('finished', 0)} of {counts.get('total', 0)} Test Runs finished, "
        f"{counts.get('failed', 0)} failed."
    )


def _job_listing(outcome: OwnedPoll, jobs: JobManager | None = None) -> str:
    """Trailing block naming the caller's other Jobs; empty when there are none."""

    def line(rec: jobrec.JobRecord, state: str) -> str:
        parts = [rec.endpoint]
        if targets := requested_targets(rec.argv):
            parts.append(f"Target {targets}")
        parts.append(state)
        if rec.work_dir:
            parts.append(f"work_dir={rec.work_dir}")
        is_flow = None if jobs is None else jobs.is_flow_endpoint(rec.endpoint)
        if report_root := _effective_report_root(
            rec, MCP_JOB_REPOSITORY.locate(rec.run_id), is_flow=is_flow
        ):
            parts.append(f"report_root={report_root}")
        text = f"- {rec.run_id}: {', '.join(parts)}"
        if progress := _listed_progress(rec):
            text = f"{text}. {progress}"
        warning = _coverage_edit_warning(rec)
        return text if warning is None else f"{text}. {warning}"

    sections: list[str] = []
    if outcome.running:
        lines = [line(rec, MCP_JOB_REPOSITORY.phase_for_record(rec)) for rec in outcome.running]
        sections.append("Still running:\n" + "\n".join(lines))
        sections.append(
            f"Call '{catalog.POLL_MCP_TOOL_NAME}' with no run_id again to keep waiting. {_WAIT_RULE}"
        )
    return "\n\n".join(sections)


def _render_owned_poll(outcome: OwnedPoll, jobs: JobManager, caller: Caller) -> CallToolResult:
    """Render an argument-free poll: first finished result, nothing to wait for, or timeout."""
    listing = _job_listing(outcome, jobs)
    if outcome.finished is not None:
        head = f"Result of job {outcome.finished.run_id}:"
        return _subprocess_runner.frame_content(
            _render_job_poll(outcome.finished, jobs, caller), head, listing
        )
    if not outcome.running:
        text = (
            "NOTHING TO WAIT FOR: no Job started by this agent is running, "
            "and none has a result you have not read."
        )
    else:
        text = f"RUNNING: none of your Jobs finished within the wait.\n{_polled_at()}\n\n{listing}"
    return _subprocess_runner.text_result(text)


async def _dispatch_poll_impl(
    arguments: dict[str, Any], jobs: JobManager, caller: Caller | None = None
) -> CallToolResult:
    """Validate wire inputs and compose the lifecycle's bounded poll outcome."""
    raw = arguments.get("run_id")
    run_id = raw.strip() if isinstance(raw, str) else ""
    requested = requested_poll_wait_seconds(arguments)
    if not run_id:
        caller = caller or Caller("", None)
        with _bounded_wait(jobs, caller, requested) as wait_seconds:
            outcome = await jobs.poll_owned(wait_seconds, caller)
        return _render_owned_poll(outcome, jobs, caller)
    with _bounded_wait(jobs, caller, requested) as wait_seconds:
        state = await jobs.poll_status(run_id, wait_seconds)
    return _render_job_poll(state, jobs, caller)


def _cancel_ack_text(run_id: str, phase: str, grace_endpoint: str, jobs: JobManager) -> str:
    if phase == "queued":
        return f"CANCELLED: {phase} job {run_id} was withdrawn before it started."
    grace = endpoint_process.cancel_grace_seconds(grace_endpoint)
    text = (
        f"CANCELLED: running job {run_id} received SIGTERM "
        f"(up to {grace:.0f}s grace before force-kill)."
    )
    if grace_endpoint == measure_tool.MEASURE_ENDPOINT:
        final = jobs._record_for(run_id)
        report, fresh = jobs._report(final)
        summary = measure_tool.cancelled_summary(
            report if fresh else None,
            run_id=run_id,
            work_dir=None if final is None else final.work_dir,
        )
        if summary is not None:
            text = f"{text}\n{summary}"
    return text


async def _dispatch_cancel_impl(arguments: dict[str, Any], jobs: JobManager) -> CallToolResult:
    """Handle the synthetic cancel MCP tool for queued and running jobs."""
    raw = arguments.get("run_id")
    run_id = raw.strip() if isinstance(raw, str) else ""
    if not run_id:
        return _subprocess_runner.text_result("Provide the 'run_id' of a queued job.")
    record = jobs._read_run(run_id)
    phase = await jobs.cancel(run_id)
    if phase is None:
        return _subprocess_runner.text_result(f"Unknown run_id {run_id!r}.")
    if phase == "already_finished":
        return _subprocess_runner.text_result(
            f"Job {run_id} already finished — nothing to cancel. "
            f"Fetch its result with '{catalog.POLL_MCP_TOOL_NAME}'."
        )
    if phase == "finished":
        return _subprocess_runner.text_result(
            f"Job {run_id} finished before cancellation took effect. "
            f"Fetch its result with '{catalog.POLL_MCP_TOOL_NAME}'."
        )
    grace_endpoint = "" if record is None else record.endpoint
    return _subprocess_runner.text_result(_cancel_ack_text(run_id, phase, grace_endpoint, jobs))


async def dispatch_poll(
    arguments: dict[str, Any], jobs: JobManager, caller: Caller | None = None
) -> CallToolResult:
    try:
        return await _dispatch_poll_impl(arguments, jobs, caller)
    except jobrec.JobRecordError as exc:
        return _subprocess_runner.error_result(str(exc))


async def dispatch_cancel(arguments: dict[str, Any], jobs: JobManager) -> CallToolResult:
    try:
        return await _dispatch_cancel_impl(arguments, jobs)
    except jobrec.JobRecordError as exc:
        return _subprocess_runner.error_result(str(exc))


async def dispatch_async_job(
    name: str,
    cmd: list[str],
    mcp_tool_timeout: int,
    jobs: JobManager,
    *,
    context: CallContext,
    caller: Caller | None = None,
    inline_wait: float | None = None,
    attach: bool = True,
    legacy_cmd: list[str] | None = None,
) -> CallToolResult:
    """Compose inline completion or a background handoff from the lifecycle.

    *inline_wait* replaces the configured inline wait; 0 hands the ``run_id`` back at once.
    *attach* False never joins identical live work. *legacy_cmd* is a second
    command form that counts as identical; it is never run.
    """
    requested = job_inline_wait_seconds() if inline_wait is None else inline_wait
    try:
        with _bounded_wait(jobs, caller, requested) as wait_seconds:
            submission = await jobs.submit_and_wait(
                name,
                cmd,
                mcp_tool_timeout,
                context=context,
                wait_seconds=wait_seconds,
                caller=caller,
                attach=attach,
                legacy_cmd=legacy_cmd,
            )
        state = submission.poll
        if state.status != "running" or (submission.attached and not state.tracked):
            return _render_job_poll(state, jobs, caller)
    except jobrec.JobRecordError as exc:
        return _subprocess_runner.error_result(str(exc))
    is_flow = jobs.is_flow_endpoint(name)
    text = (
        format_job_attached(name, state.run_id, record=state.record, is_flow=is_flow)
        if submission.attached
        else format_job_running(name, state.run_id, record=state.record, is_flow=is_flow)
    )
    return _running_handoff_content(text, state.run_id)
