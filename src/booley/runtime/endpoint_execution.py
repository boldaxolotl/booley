"""Transport-independent sequencing for one Flow, Specialist, or MCP endpoint.

The coordinator deliberately knows nothing about argparse, MCP schemas, wire
payloads, or concrete Flow/Specialist implementations.  An adapter supplies the
small lifecycle interface below; this module owns the ordering shared by CLI
and MCP-triggered processes.
"""

from __future__ import annotations

import logging
import os
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import AbstractContextManager, ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Protocol, TypeVar

# Re-exported: callers import the verdict codes from here.
from booley.core.exit_codes import EXIT_CANCELLED, EXIT_ERROR, EXIT_FAILURE, EXIT_SUCCESS
from booley.runtime.resource_history import is_doctor_run

logger = logging.getLogger(__name__)
_MAX_COMPLETION_MESSAGE_CHARS = 500

#: Opens each line a Job's final result adds for an OOM kill at the Sandbox's limit.
OOM_KILL_NOTE = "Killed for out-of-memory"
#: Opens the line a Job's final result leads with when the host, not the Sandbox's limit, killed it.
HOST_OOM_KILL_NOTE = "Killed for host out-of-memory"


@dataclass(frozen=True, slots=True)
class LimitOomContext:
    """Numeric limit and next-run reservation facts for a Sandbox-limit OOM kill."""

    limit_bytes: int | None = None
    swap_bytes: int = 0
    next_reservation_mb: float | None = None
    record_history: bool = True


@dataclass
class EndpointOutcome:
    """Verdict and evidence returned by an endpoint implementation.

    Project extensions know it as ``McpToolResult``. ``exit_code`` is 0 when the
    criterion is met, 1 (``EXIT_FAILURE``) when the check ran and is unmet, and
    2 (``EXIT_ERROR``) when it could not reach a verdict; only 1 counts against
    the design. ``detail`` is structured evidence written into ``report.json``,
    and ``report_text`` is the human-readable output, usually a log tail. The
    ``Specialist`` base fills the token and cost fields. ``report_blocks`` is the JSON
    form of the headline, highlights and sections that the report page, result card and
    Job notice show; when set, ``report.json`` stores it under ``report_blocks``.
    """

    exit_code: int = EXIT_SUCCESS
    detail: dict[str, Any] = field(default_factory=dict)
    report_text: str = ""
    console_report_text: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    cached_tokens: int = 0
    cache_create_tokens: int = 0
    cost_usd: float = 0.0
    display_lines: list[str] = field(default_factory=list)
    display_label: str | None = None
    summary: str = ""
    cycle_report_json: str = "{}"
    # Whether the OOM killer took a process of one of this Job's own commands.
    # Set by ``execute_endpoint``; an endpoint never sets it itself.
    oom_killed: bool = False
    # The endpoint refused the Job before any of its work: a
    # memory-admission warning says the Job ran, so a refused Job carries none.
    refused: bool = False
    report_blocks: dict[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class ExecutionResult:
    """Final coordinator result shared by transport adapters."""

    exit_code: int
    outcome: EndpointOutcome


class EndpointRejectedError(RuntimeError):
    """Expected pre-invocation rejection carrying its structured outcome."""

    def __init__(self, outcome: EndpointOutcome) -> None:
        super().__init__(outcome.report_text)
        self.outcome = outcome


def normalize_completion_error(
    outcome: EndpointOutcome,
    exc: Exception,
    operation: str,
    *,
    path: str | os.PathLike[str] | None = None,
) -> EndpointOutcome:
    """Add one endpoint-completion failure without discarding known evidence."""
    error_path = path
    if error_path is None and isinstance(exc, OSError):
        filename = exc.filename
        if isinstance(filename, (str, os.PathLike)):
            error_path = filename
    message = str(exc)
    if len(message) > _MAX_COMPLETION_MESSAGE_CHARS:
        message = f"{message[: _MAX_COMPLETION_MESSAGE_CHARS - 1]}…"
    completion_error: dict[str, str] = {
        "operation": operation,
        "type": type(exc).__name__,
        "message": message,
    }
    if error_path is not None:
        completion_error["path"] = os.fspath(error_path)
    outcome.exit_code = EXIT_ERROR
    outcome.detail = dict(outcome.detail)
    primary = outcome.detail.get("completion_error")
    known = [primary, *outcome.detail.get("completion_errors", [])]
    if completion_error in known:
        return outcome
    if isinstance(primary, dict):
        secondary = list(outcome.detail.get("completion_errors", []))
        secondary.append(completion_error)
        outcome.detail["completion_errors"] = secondary
    else:
        outcome.detail["completion_error"] = completion_error
    diagnosis = f"Completion failure ({operation}): {type(exc).__name__}: {message}"
    outcome.report_text = "\n".join(filter(None, (outcome.report_text, diagnosis)))
    return outcome


Prepared_contra = TypeVar("Prepared_contra", contravariant=True)


class ExecutableEndpoint(Protocol[Prepared_contra]):
    """Internal adapter interface consumed by :func:`execute_endpoint`.

    The interface describes lifecycle stages, not the implementation helpers
    historically inherited by endpoint classes.  Transport adapters may parse
    different request representations while sharing the same execution order.
    """

    def admission(self, prepared: Prepared_contra) -> AbstractContextManager[object | None]:
        """Validate and yield the admission value held through finish."""
        ...

    def invoke_endpoint(
        self, prepared: Prepared_contra, *, admission: object | None
    ) -> EndpointOutcome:
        """Run the endpoint implementation and finalize its raw outcome."""
        ...

    def finish_execution(
        self, prepared: Prepared_contra, outcome: EndpointOutcome
    ) -> ExecutionResult:
        """Publish completion: refresh the report, then the console report."""
        ...


@dataclass(eq=False)
class _JobAttempt:
    """One attempt of a Job, or of a Simulation Record work item inside the Job's: its OOM kills.

    *parent* is the attempt it runs inside (a work item's attempt inside its
    Flow's), so a kill marks only the innermost attempt.
    """

    parent: _JobAttempt | None = None
    work_item: bool = False
    oom_killed: threading.Event = field(default_factory=threading.Event)
    # A command was killed while the Sandbox stayed below its own limit: more memory would not help.
    host_oom_killed: threading.Event = field(default_factory=threading.Event)
    # The commands the OOM killer took at the Sandbox's limit, in kill order.
    killed_commands: list[str] = field(default_factory=list[str])
    # Work items whose last attempt inside this one died of its own OOM kill (lanes append).
    final_item_kills: list[str] = field(default_factory=list[str])
    final_item_host_kills: list[str] = field(default_factory=list[str])
    limit_oom_context: LimitOomContext | None = None
    _kills_lock: threading.Lock = field(default_factory=threading.Lock)


# The current attempt; shared by the Job's threads (Simulation Record lanes copy the context).
_JOB_ATTEMPT: ContextVar[_JobAttempt | None] = ContextVar("booley_job_attempt", default=None)


# The running Job's opaque id; ``None`` outside ``execute_endpoint``.
_JOB_ID: ContextVar[str | None] = ContextVar("booley_job_id", default=None)


def current_job() -> str | None:
    """The id of the Job this code runs in, shared by its attempts and threads; it sorts by start."""
    return _JOB_ID.get()


@contextmanager
def job_attempt(*, work_item: bool = False) -> Iterator[_JobAttempt]:
    """Run the Job's attempt, or with *work_item* one Simulation Record work item's, run inside the Flow's."""
    attempt = _JobAttempt(parent=_JOB_ATTEMPT.get(), work_item=work_item)
    token = _JOB_ATTEMPT.set(attempt)
    try:
        yield attempt
    finally:
        _JOB_ATTEMPT.reset(token)


def _format_mib(mib: float) -> str:
    """Format a MiB value using IEC binary units (MiB below 1024, GiB at or above 1024)."""
    rounded_mib = round(mib)
    if rounded_mib < 1024:
        return f"{max(1, rounded_mib)} MiB"
    gib = round(mib / 1024, 1)
    return f"{int(gib)} GiB" if gib.is_integer() else f"{gib:.1f} GiB"


def _format_bytes(byte_count: int) -> str:
    return _format_mib(byte_count / (1024 * 1024))


def _limit_phrase(context: LimitOomContext | None) -> str:
    if context is None or context.limit_bytes is None or context.limit_bytes <= 0:
        return "[sandbox].memory limit"
    memory = _format_bytes(context.limit_bytes)
    if context.swap_bytes > 0:
        return f"{memory} + {_format_bytes(context.swap_bytes)} swap limit ([sandbox].memory)"
    return f"{memory} limit ([sandbox].memory)"


def _merge_limit_oom_context(
    current: LimitOomContext | None, incoming: LimitOomContext | None
) -> LimitOomContext | None:
    if incoming is None:
        return current
    if current is None:
        return incoming
    limit_bytes, swap_bytes = (
        (current.limit_bytes, current.swap_bytes)
        if current.limit_bytes is not None and current.limit_bytes > 0
        else (incoming.limit_bytes, incoming.swap_bytes)
    )
    record_history = current.record_history and incoming.record_history
    next_reservation_mb: float | None = None
    if record_history:
        candidates = [
            value
            for value in (current.next_reservation_mb, incoming.next_reservation_mb)
            if value is not None and value > 0
        ]
        next_reservation_mb = max(candidates) if candidates else None
    return LimitOomContext(
        limit_bytes=limit_bytes,
        swap_bytes=swap_bytes,
        next_reservation_mb=next_reservation_mb,
        record_history=record_history,
    )


def note_job_oom_kill(
    command: str, *, host: bool = False, context: LimitOomContext | None = None
) -> None:
    """Record that *command* of the current attempt was OOM-killed; nothing outside a Job.

    A *host* kill (the Sandbox stayed below its limit) is recorded apart:
    running with more memory would not help.
    """
    attempt = _JOB_ATTEMPT.get()
    if attempt is None:
        return
    if host:
        attempt.host_oom_killed.set()
        return
    with attempt._kills_lock:
        attempt.killed_commands.append(command)
        attempt.limit_oom_context = _merge_limit_oom_context(attempt.limit_oom_context, context)
    attempt.oom_killed.set()


def note_final_work_item_oom_kill(name: str, *, passed: bool) -> None:
    """Record that work item *name*'s attempt died of its own OOM kill, on its Job's attempt.

    Only a failed work item attempt that was killed counts: a passed one keeps
    its result. Nothing outside a work item attempt.
    """
    attempt = _JOB_ATTEMPT.get()
    if attempt is None or not attempt.work_item or passed or attempt.parent is None:
        return
    # A host kill vetoes: the item's limit kills say nothing more.
    if attempt.host_oom_killed.is_set():
        kills = attempt.parent.final_item_host_kills
        limit_context: LimitOomContext | None = None
    elif attempt.oom_killed.is_set():
        kills = attempt.parent.final_item_kills
        limit_context = attempt.limit_oom_context
    else:
        return
    with attempt.parent._kills_lock:
        kills.append(name)
        if limit_context is not None:
            attempt.parent.limit_oom_context = _merge_limit_oom_context(
                attempt.parent.limit_oom_context, limit_context
            )


def _limit_killed(attempt: _JobAttempt) -> bool:
    """Whether *attempt* has a Sandbox-limit kill and no host kill, whose pressure stays whatever else hit the limit."""
    return attempt.oom_killed.is_set() and not attempt.host_oom_killed.is_set()


def limit_oom_kill_explanation(context: LimitOomContext | None = None) -> str:
    """What follows a kill at the Sandbox's limit: raised estimate (if recorded) and remedy."""
    if (context is not None and not context.record_history) or is_doctor_run():
        return "raise [sandbox].memory, or run with less in parallel."
    reservation = (
        _format_mib(context.next_reservation_mb)
        if context is not None
        and context.next_reservation_mb is not None
        and context.next_reservation_mb > 0
        else "the raised memory estimate"
    )
    return (
        f"the next run reserves {reservation}. "
        "Raise [sandbox].memory, or run with less in parallel."
    )


def host_oom_kill_explanation(subjects: str, verb: str = "is") -> str:
    """Why *subjects*, killed by the host's OOM killer, are not retried, and the remedy."""
    return (
        "the host ran out of memory while the Sandbox stayed within its [sandbox].memory "
        f"limit, so {subjects} {verb} not retried. Free memory on the host, or lower "
        "[sandbox].memory and recreate the Sandbox, then run it again."
    )


def oom_kill_reason(*, host: bool, context: LimitOomContext | None = None) -> str:
    """Why one run the OOM killer took is inconclusive, and the remedy."""
    if host:
        return f"OOM-killed: {host_oom_kill_explanation('it')}"
    return (
        f"OOM-killed at the Sandbox's {_limit_phrase(context)}; "
        f"{limit_oom_kill_explanation(context)}"
    )


def work_item_oom_kill_reason() -> str:
    """Why the current Simulation Record work item attempt's result names a kill; ``""`` without one."""
    attempt = _JOB_ATTEMPT.get()
    if attempt is None or not attempt.work_item:
        return ""
    if attempt.host_oom_killed.is_set():
        return oom_kill_reason(host=True)
    if not attempt.oom_killed.is_set():
        return ""
    return oom_kill_reason(host=False, context=attempt.limit_oom_context)


def work_item_limit_oom_killed() -> bool:
    """Whether the current Simulation Record work item attempt hit the Sandbox's memory limit."""
    attempt = _JOB_ATTEMPT.get()
    return attempt is not None and attempt.work_item and _limit_killed(attempt)


def _name_oom_kills(outcome: EndpointOutcome, attempt: _JobAttempt) -> None:
    """Lead the Job's result with the OOM kills it suffered, the host's first; a limit kill fails it."""
    if outcome.exit_code == EXIT_CANCELLED:
        return
    lines: list[str] = []
    host = _host_killed(outcome, attempt)
    if host:
        lines.append(_host_oom_line(host))
    subjects = _limit_killed_subjects(attempt)
    if subjects:
        lines.append(_limit_oom_line(subjects, attempt.limit_oom_context))
    if _limit_killed(attempt) and outcome.exit_code == EXIT_SUCCESS:
        outcome.exit_code = EXIT_FAILURE
    outcome.report_text = "\n".join(filter(None, (*lines, outcome.report_text)))


def _limit_killed_subjects(attempt: _JobAttempt) -> list[str]:
    """What the Sandbox's limit killed: the Job's commands, then its work items by name."""
    commands = list(dict.fromkeys(attempt.killed_commands)) if _limit_killed(attempt) else []
    return [*commands, *(f"work item {name}" for name in attempt.final_item_kills)]


def _limit_oom_line(subjects: list[str], context: LimitOomContext | None = None) -> str:
    return (
        f"{OOM_KILL_NOTE}: the Sandbox reached its {_limit_phrase(context)} and the OOM killer "
        f"took {', '.join(subjects)}; {limit_oom_kill_explanation(context)}"
    )


def _host_killed(outcome: EndpointOutcome, attempt: _JobAttempt) -> list[str]:
    """What the host's OOM killer took from this Job: the Job, work items by name."""
    names = list(attempt.final_item_host_kills)
    if attempt.host_oom_killed.is_set() and outcome.exit_code != EXIT_SUCCESS:
        names.insert(0, "the Job")
    return names


def _host_oom_line(names: list[str]) -> str:
    subjects = ", ".join(name if name == "the Job" else f"work item {name}" for name in names)
    verb = "is" if len(names) == 1 else "are"
    return f"{HOST_OOM_KILL_NOTE}: {host_oom_kill_explanation(subjects, verb)}"


def execute_endpoint(
    endpoint: ExecutableEndpoint[Prepared_contra], request: Prepared_contra
) -> ExecutionResult:
    """Execute one endpoint, once, with invariant lifecycle ordering.

    The transport adapter prepares *request* before calling this interface.
    Admission includes pre-execution validation, and the claim it holds stays
    held through reporting. A Job the OOM killer took runs no more: its result
    leads with what was killed (ADR 0087).
    """
    # A fresh id, not BOOLEY_RUN_ID: an inherited one could merge separate invocations.
    # It starts with the time, so ids sort by Job start.
    token = _JOB_ID.set(f"{time.time_ns():020d}-{uuid.uuid4().hex[:8]}")
    try:
        admission = ExitStack()
        try:
            borrowed = admission.enter_context(endpoint.admission(request))
        except EndpointRejectedError as exc:
            return endpoint.finish_execution(request, exc.outcome)
        with admission:
            with job_attempt() as attempt:
                outcome = endpoint.invoke_endpoint(request, admission=borrowed)
            outcome.oom_killed = attempt.oom_killed.is_set() or attempt.host_oom_killed.is_set()
            _name_oom_kills(outcome, attempt)
            return endpoint.finish_execution(request, outcome)
    finally:
        _JOB_ID.reset(token)
