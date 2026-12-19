"""Memory Reservations for a mutation campaign's builds and simulations.

The campaign is one memory-class Job with a zero-MiB ordinary claim, and each
variant build and each simulation of the Target's tests holds a Memory
Reservation of its own while it runs, sized from the Simulation Target's
Resource History. One that cannot be sized runs alone,
as an unsized Simulation Record work item does. A run the OOM killer took is not
run again: its Mutant is inconclusive and names the kill (ADR 0087).
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, ClassVar, TypeVar

from booley.flows.endpoint_admission import AdmissionContext
from booley.flows.prepared_invocation import PreparedInvocation
from booley.flows.tool_runs import oom_context_of, oom_kill_of
from booley.runtime import job_slots
from booley.runtime.endpoint_execution import oom_kill_reason
from booley.runtime.job_records import proc_cmdline

if TYPE_CHECKING:
    from booley.flows.base import SubprocessResult
    from booley.flows.job_estimates import JobRequest
    from booley.flows.mutation.flow import MutationFlow
    from booley.runtime.endpoint_execution import EndpointOutcome

_Run = TypeVar("_Run")


class CampaignClaims:
    """What a campaign's tool runs hold: a claim each under managed admission, else nothing."""

    def __init__(self, admission: AdmissionContext | None = None) -> None:
        self._admission = admission

    @contextmanager
    def hold(
        self,
        request: Callable[[], JobRequest | None],
        *,
        build: bool,
        target: str,
        tests: Sequence[str] = (),
    ) -> Iterator[None]:
        """Hold one Memory Reservation for the block, waiting in queue order for it.

        *request* names what the block runs (``None``: unknown, so it runs
        alone); it is not called without managed admission. *target* and *tests*
        name the block in queue reports (a build has no tests).
        Raises ``ClaimAbortedError`` when the Job is cancelled while waiting and
        ``ClaimLostError`` when the waiting entry is withdrawn.
        """
        admission = self._admission
        if admission is None or admission.slot_store is None or admission.memory_sizing is None:
            yield
            return
        store = admission.slot_store
        planned = admission.memory_sizing.plan_work_item(request(), build=build)
        pid = os.getpid()
        token = store.acquire(
            job_slots.CLASS_MEMORY,
            pid=pid,
            argv=proc_cmdline(pid) or [],
            role=admission.role,
            timeout_s=admission.timeout_seconds,
            should_abort=admission.cancellation,
            memory=planned.claim,
            replan=planned.replan,
            job=admission.work_item_label(target, tests),
        )
        try:
            with admission.holding(token, keys=planned.keys):
                yield
        finally:
            store.release(token)

    @staticmethod
    def run_once(
        run: Callable[[], _Run],
        process: Callable[[_Run], subprocess.CompletedProcess[str] | SubprocessResult | None],
    ) -> tuple[_Run, str]:
        """Run *run* once; the run and its kill.

        The kill is why the run says nothing about the Mutant (``""``: it was not
        OOM-killed). *run* holds its own claim.
        """
        result = run()
        return result, _oom_kill_reason(process(result))


def _oom_kill_reason(process: subprocess.CompletedProcess[str] | SubprocessResult | None) -> str:
    """Why a run the OOM killer took says nothing about the Mutant; ``""`` when it was not taken."""
    killed = oom_kill_of(process)
    if killed is None:
        return ""
    return oom_kill_reason(host=killed == "host", context=oom_context_of(process))


@dataclass(frozen=True)
class MutationInvocation(PreparedInvocation):
    """The campaign run, which borrows its admission to claim memory for each tool run."""

    borrows_admission: ClassVar[bool] = True

    flow: MutationFlow

    def run(self, admission: object | None) -> EndpointOutcome:
        claims = CampaignClaims(admission if isinstance(admission, AdmissionContext) else None)
        return self.flow.run_with_claims(claims)
