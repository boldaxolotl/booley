"""One authenticated adapter process attempt shared by Simulation consumers."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal

from booley.core.sharing_retry import replace_file
from booley.flows.base import SubprocessResult
from booley.flows.sim.adapter_transport import (
    AdapterResult,
    AdapterTestResult,
    AdapterTransportError,
    AdapterTransportIdentity,
    partial_result_identity,
    read_adapter_result,
)
from booley.flows.sim.backends.cocotb_results import TIMEOUT_ACTIVE_DETAIL
from booley.flows.sim.live_progress import BatchStates, watch_test_runs

from .freshness import (
    ArtifactStamp,
    ArtifactValidationError,
    snapshot_artifact,
    validate_fresh_artifact,
)

ProcessInvoker = Callable[..., SubprocessResult]


@dataclass(frozen=True)
class AdapterAttemptRequest:
    """Fully rendered process and authenticated result contract for one attempt."""

    command: tuple[str, ...]
    timeout_s: int
    identity: AdapterTransportIdentity
    result_root: Path


@dataclass(frozen=True)
class AdapterAttemptOutcome:
    """Process truth plus an authenticated adapter result or validation error."""

    process: SubprocessResult
    result: AdapterResult | None
    error: str | None
    error_kind: Literal["authentication", "runtime", "cleanup"] | None = None
    cleanup_error: str | None = None


def execute_adapter_attempt(
    invoke: ProcessInvoker, request: AdapterAttemptRequest
) -> AdapterAttemptOutcome:
    """Run and authenticate exactly one adapter process attempt."""
    from booley.flows.terminal_progress import announce_unit

    identity = request.identity
    announce_unit(
        f"simulation: {','.join(identity.selected_tests)} attempt={identity.attempt_token}",
        target=identity.target_identity,
    )
    terminal_before = snapshot_artifact(request.identity.result_path)
    partial = partial_result_identity(request.identity)
    partial_before = snapshot_artifact(partial.result_path)
    is_batch = identity.adapter == "cocotb" and len(identity.selected_tests) != 1
    with watch_test_runs((lambda: read_batch_progress(partial)) if is_batch else None):
        process = invoke(list(request.command), timeout=request.timeout_s)
    # Invokers return only after their owned child has been stopped and reaped.
    outcome = _authenticate_attempt(request, process, terminal_before, partial_before)
    if outcome.result is not None and not request.identity.result_path.exists():
        return outcome
    try:
        partial.result_path.unlink(missing_ok=True)
    except OSError as exc:
        diagnostic = f"could not remove adapter partial evidence: {exc}"
        outcome = replace(
            outcome,
            error=outcome.error or diagnostic,
            error_kind=outcome.error_kind or "cleanup",
            cleanup_error=diagnostic,
        )
    return outcome


def read_batch_progress(identity: AdapterTransportIdentity) -> BatchStates | None:
    """The state of each Test of a running Cocotb batch, from its partial result.

    ``None`` when the partial has no state to offer: it is not written yet or names no
    Test yet.
    """
    # Opening a FIFO would block the watcher, and the attempt that joins it.
    if not identity.result_path.is_file():
        return None
    try:
        result = read_adapter_result(identity)
    except AdapterTransportError:
        return None
    if not result.test_results:
        return None
    over = _published_after_simulation(result)
    return [(test.name, _batch_state(test, over)) for test in result.test_results]


def _batch_state(
    test: AdapterTestResult, over: bool
) -> Literal["ended", "failed", "running", "waiting"]:
    """A Test the running batch has not finished reads "timeout" in a partial result.

    Once the simulation is *over* every Test has ended. A pending trace hides which ones
    passed, but keeps the failures.
    """
    if test.verdict == "fail" or (over and test.verdict == "timeout"):
        return "failed"
    if over or test.verdict == "pass":
        return "ended"
    return "running" if test.detail == TIMEOUT_ACTIVE_DETAIL else "waiting"


def _authenticate_attempt(
    request: AdapterAttemptRequest,
    process: SubprocessResult,
    terminal_before: ArtifactStamp | None,
    partial_before: ArtifactStamp | None,
) -> AdapterAttemptOutcome:
    identity = request.identity
    before = terminal_before
    partial = partial_result_identity(identity)
    # A missing terminal result falls back to the partial: always after a wrapper
    # timeout, and after any exit when the partial is a post-simulation one.
    fallback = not identity.result_path.exists()
    if fallback:
        identity = partial
        before = partial_before
    if not identity.result_path.exists():
        return AdapterAttemptOutcome(process, None, None, "runtime")
    try:
        validate_fresh_artifact(identity.result_path, roots=(request.result_root,), before=before)
        result = read_adapter_result(identity)
    except (AdapterTransportError, ArtifactValidationError) as exc:
        # An unreadable partial after a plain exit is just "no terminal result".
        quiet = fallback and not process.timed_out
        return AdapterAttemptOutcome(
            process, None, None if quiet else str(exc), "runtime" if quiet else "authentication"
        )
    except OSError as exc:
        return AdapterAttemptOutcome(process, None, str(exc), "runtime")
    if fallback and not (process.timed_out or _published_after_simulation(result)):
        return AdapterAttemptOutcome(process, None, None, "runtime")
    if fallback:
        try:
            replace_file(partial.result_path, request.identity.result_path)
        except OSError as exc:
            return AdapterAttemptOutcome(
                process, result, f"could not promote adapter partial evidence: {exc}", "cleanup"
            )
    return AdapterAttemptOutcome(process, result, None)


def _published_after_simulation(partial: AdapterResult) -> bool:
    """Whether a partial was published after the Simulation ended.

    Every pending trace partial carries trace evidence, and the mid-run progress
    partial never does, so the partial's termination stands after a plain exit.
    """
    return partial.trace is not None


__all__ = [
    "AdapterAttemptOutcome",
    "AdapterAttemptRequest",
    "ProcessInvoker",
    "execute_adapter_attempt",
]
