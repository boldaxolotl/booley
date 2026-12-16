"""A mutation campaign's builds and simulations hold Memory Reservations (#4115).

The campaign is one memory-admitted Job; each variant build and each simulation of the
Target's tests claims memory of its own from the Simulation Target's Resource
History, runs alone when it cannot be sized, waits in queue order, and is
withdrawn when the campaign is cancelled.
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from booley.core.timefmt import utc_now_rfc3339
from booley.flows import memory_admission
from booley.flows.endpoint_admission import AdmissionContext
from booley.flows.endpoint_reporting import release_report_run
from booley.flows.job_estimates import JobRequest
from booley.flows.memory_admission import MemorySizing
from booley.flows.mutation.memory_claims import CampaignClaims
from booley.flows.prepared_invocation import PreparedExecution
from booley.flows.tool_runs import OomKill, ToolRun
from booley.runtime import job_slots, resource_history
from booley.runtime.endpoint_execution import EXIT_ERROR, EndpointOutcome
from booley.runtime.job_records import proc_cmdline
from tests.flows.mutation.test_flow import (
    _SCOPE,
    _fake_proc,
    _is_build_script,
    _make_endpoint,
    _patch_fake_simulation,
    _patch_resolve_target,
    _prepare_scope_files,
    answer_build,
)
from tests.memory_budget_support import pin_budget

pytestmark = pytest.mark.skipif(
    os.name == "nt", reason="slot entries are matched to the live process's POSIX argv"
)

_TARGET = "default"


def _record(phase: str, peak_mib: float, test_run: str = "") -> dict[str, Any]:
    """A history record with only the fields the estimator reads."""
    return {
        "key": {"target": _TARGET, "phase": phase, "flags": [], "test_run": test_run},
        "peak_memory_mb": peak_mib,
        "wall_s": 1.0,
        "finished_at": utc_now_rfc3339(),
    }


@dataclass
class _Managed:
    """A managed admission over a real slot store with a 1,000 MiB Memory Budget."""

    store: job_slots.SlotStore
    booley_dir: Path
    cancellation: Callable[[], bool]
    held: list[job_slots.SlotToken] = field(default_factory=list[job_slots.SlotToken])

    def _cancelled(self) -> bool:
        return self.cancellation()  # read late, so a test can set it after the context exists

    def record_history(self) -> None:
        # Estimates are the peak plus a quarter: 100 -> 125, 400 -> 500, 200 -> 250.
        resource_history.append_records(
            self.booley_dir,
            [_record("sim_prepare", 100), _record("sim_build", 400), _record("sim_run", 200)],
        )

    def context(self, job: job_slots.JobLabel | None = None) -> AdmissionContext:
        pid = os.getpid()
        # The coordinating Job: a memory-class 0 MiB ordinary claim.
        coordinator = self.store.acquire(
            job_slots.CLASS_MEMORY,
            pid=pid,
            argv=proc_cmdline(pid) or [],
            memory=job_slots.MemoryClaim(budget_mb=1000.0, reservation_mb=0.0),
            job=job,
        )
        self.held.append(coordinator)
        return AdmissionContext(
            mode="managed",
            slot_store=self.store,
            outer_token=coordinator,
            role=job_slots.ROLE_INTERACTIVE,
            execution_id=None,
            timeout_seconds=None,
            cancellation=self._cancelled,
            memory_sizing=MemorySizing(self.booley_dir),
        )

    def hold_budget(self) -> job_slots.SlotToken:
        """Fill the budget, so the next claim queues."""
        claim = job_slots.MemoryClaim(budget_mb=1000.0, run_alone=True)
        token = self.store.submit(job_slots.CLASS_MEMORY, pid=os.getpid(), memory=claim)
        assert self.store.refresh(token).state == job_slots.HOLDING
        self.held.append(token)
        return token


@pytest.fixture
def managed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[_Managed]:
    booley_dir = tmp_path / "admission"
    booley_dir.mkdir()
    pin_budget(monkeypatch, 1000)
    store = job_slots.SlotStore(tmp_path / "slots")
    admission = _Managed(store, booley_dir, lambda: False)
    yield admission
    for token in admission.held:
        store.release(token)  # stops each lease's renewal thread


@dataclass
class _Observed:
    """What the memory class held while one fake tool process ran."""

    holders: list[tuple[int, job_slots.MemoryClaim | None]]
    waiters: int
    # The Memory Reservation the tool's own commands saw held (``None``: none, or alone).
    held_mb: float | None = None


def _answered(cmd: list[str], proc: Any) -> Any:
    """*proc*, with the build record when *cmd* is a build."""
    return answer_build(cmd, proc) if _is_build_script(cmd) else proc


def _watch(monkeypatch: pytest.MonkeyPatch, managed: _Managed) -> list[_Observed]:
    """Replace the tools' ``subprocess.run`` with one that records the memory class."""
    seen: list[_Observed] = []

    def run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        holders, waiters = managed.store.snapshot(job_slots.CLASS_MEMORY)
        seen.append(
            _Observed(
                [(holder.pid, holder.memory) for holder in holders],
                len(waiters),
                memory_admission.held_reservation_mb(),
            )
        )
        return _answered(cmd, _fake_proc(rc=0, stdout="ok"))

    monkeypatch.setattr("booley.flows.mutation.flow.run_tool", run)
    return seen


def _admitted_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, context: AdmissionContext | None
) -> EndpointOutcome:
    """Run a whole one-Mutant campaign through the invocation the endpoint prepared and admitted.

    Only the tools' ``subprocess.run`` is replaced (by ``_watch`` beforehand): the baseline
    and the Mutant each build and simulate, so four tools claim memory.
    """
    _prepare_scope_files(tmp_path, [_SCOPE])
    _patch_resolve_target(monkeypatch)
    endpoint = _make_endpoint(
        tmp_path, monkeypatch, target=_TARGET, scope=_SCOPE, count=1, min_detected=0
    )
    return endpoint.prepare_endpoint_invocation().run(context)


def _items(seen: _Observed) -> list[tuple[int, job_slots.MemoryClaim | None]]:
    """The holders but the coordinator's own 0 MiB ordinary claim: the build or simulation."""
    return [(pid, claim) for pid, claim in seen.holders if claim is None or claim.reserves]


def _only_the_coordinator_holds(managed: _Managed) -> bool:
    """No build or simulation claim is left: the coordinator's own claim is the one holder."""
    holders, waiters = managed.store.snapshot(job_slots.CLASS_MEMORY)
    return [token.memory for token in holders] == [managed.held[0].memory] and waiters == []


def _reserved(seen: _Observed) -> list[float | None]:
    return [claim.reservation_mb for _pid, claim in _items(seen) if claim is not None]


def test_builds_and_simulations_hold_a_reservation_sized_from_the_target_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, managed: _Managed
) -> None:
    managed.record_history()
    seen = _watch(monkeypatch, managed)

    _admitted_run(tmp_path, monkeypatch, managed.context())

    assert len(seen) == 4
    for observed in seen:
        assert [pid for pid, _claim in _items(observed)] == [os.getpid()]
    # A build reserves its phases' largest estimate; a simulation not the shared build's.
    assert [_reserved(observed) for observed in seen] == [[500.0], [250.0], [500.0], [250.0]]
    # Each tool sees its own claim, not the coordinator's 0 MiB one.
    assert [observed.held_mb for observed in seen] == [500.0, 250.0, 500.0, 250.0]
    # Each claim is released when its tool ends.
    assert _only_the_coordinator_holds(managed)


def test_unsized_build_and_simulation_run_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, managed: _Managed
) -> None:
    seen = _watch(monkeypatch, managed)  # no Resource History

    _admitted_run(tmp_path, monkeypatch, managed.context())

    assert len(seen) == 4
    for observed in seen:
        assert [pid for pid, _claim in _items(observed)] == [os.getpid()]
        claim = _items(observed)[0][1]
        assert claim is not None and claim.run_alone and claim.reservation_mb is None
    # Run alone: an OOM lower bound would come from the observed peak alone.
    assert [observed.held_mb for observed in seen] == [None] * 4
    assert _only_the_coordinator_holds(managed)


def test_a_job_queued_behind_a_build_or_simulation_names_the_mutation_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, managed: _Managed
) -> None:
    managed.record_history()
    said: list[str] = []

    def run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        claim = job_slots.MemoryClaim(budget_mb=1000.0, reservation_mb=900.0)
        waiter = managed.store.submit(job_slots.CLASS_MEMORY, pid=os.getpid(), memory=claim)
        try:
            wait = managed.store.memory_wait(os.getpid())
            assert wait is not None
            said.append(wait.describe())
        finally:
            managed.store.release(waiter)
        return _answered(cmd, _fake_proc(rc=0, stdout="ok"))

    monkeypatch.setattr("booley.flows.mutation.flow.run_tool", run)
    job = job_slots.JobLabel("run-7", "mutation", _TARGET)

    _admitted_run(tmp_path, monkeypatch, managed.context(job))

    build = (
        "needs 900 MiB; 500 MiB free of the 1,000 MiB Memory Budget; "
        "largest holders: run-7 (mutation, default) 500 MiB"
    )
    simulation = (
        "needs 900 MiB; 750 MiB free of the 1,000 MiB Memory Budget; "
        "largest holders: run-7 (mutation, default, <default>) 250 MiB"
    )
    assert said == [build, simulation, build, simulation]


@pytest.mark.parametrize("withdrawn_by", ["cancellation", "booley_cancel"])
def test_queued_claim_is_withdrawn_when_the_run_is_cancelled_or_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, managed: _Managed, withdrawn_by: str
) -> None:
    # The coordinator's claim comes first: a run-alone holder would stop it.
    context = managed.context()
    managed.hold_budget()
    ran = _watch(monkeypatch, managed)

    def cancel() -> bool:
        if not managed.store.snapshot(job_slots.CLASS_MEMORY)[1]:
            return False  # not queued yet
        if withdrawn_by == "cancellation":
            return True
        return not managed.store.cancel_waiter(os.getpid())

    managed.cancellation = cancel

    outcome = _admitted_run(tmp_path, monkeypatch, context)

    assert outcome.exit_code == EXIT_ERROR
    assert "RESULT: ERROR (cancelled: " in outcome.report_text
    assert "waited for memory" in outcome.report_text
    assert ran == []  # the baseline build never started
    holders, waiters = managed.store.snapshot(job_slots.CLASS_MEMORY)
    # Only the budget holder and the coordinator's own claim; the queued entry is gone.
    assert len(holders) == 2 and waiters == []


def test_a_run_outside_admission_claims_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, managed: _Managed
) -> None:
    asked: list[str] = []

    def request() -> JobRequest | None:
        asked.append("asked")
        return None

    unmanaged = AdmissionContext(
        mode="unmanaged",
        slot_store=None,
        outer_token=None,
        role=job_slots.ROLE_INTERACTIVE,
        execution_id=None,
        timeout_seconds=None,
        cancellation=lambda: False,
    )
    # No admission, an unmanaged one, and a managed one that lends no sizing size nothing.
    unsized = replace(managed.context(), memory_sizing=None)
    for claims in (CampaignClaims(), CampaignClaims(unmanaged), CampaignClaims(unsized)):
        with claims.hold(request, build=True, target=_TARGET):
            assert _only_the_coordinator_holds(managed)
    assert asked == []

    # A whole campaign without admission runs and claims nothing.
    fake = _patch_fake_simulation(monkeypatch)
    _prepare_scope_files(tmp_path, [_SCOPE])
    endpoint = _make_endpoint(tmp_path, monkeypatch, scope=_SCOPE, count=1, min_detected=0)
    assert endpoint.prepare_endpoint_invocation().run(None).exit_code == 0
    assert fake.builds == [None, 1]
    assert _only_the_coordinator_holds(managed)


def test_a_target_that_cannot_be_sized_runs_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Private seam: campaign resolution refuses a Target the catalog cannot read before any
    # build, so only a direct call reaches the request builders' `None`.
    flow = _make_endpoint(tmp_path, monkeypatch)

    def refuse(*_args: object, **_kwargs: object) -> object:
        raise OSError("no catalog")

    monkeypatch.setattr("booley.flows.mutation.flow.TargetCatalog.build", refuse)
    unit = SimpleNamespace(test_name=None, selected_tests=())

    assert flow._build_job_request("anything", tmp_path) is None
    assert flow._unit_job_request("anything", tmp_path, tmp_path, unit, True) is None  # type: ignore[arg-type]


def test_an_item_that_ran_alone_over_budget_warns_in_the_campaign_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, managed: _Managed
) -> None:
    resource_history.append_records(
        managed.booley_dir,
        [_record("sim_prepare", 100), _record("sim_build", 4000), _record("sim_run", 200)],
    )
    _watch(monkeypatch, managed)
    context = managed.context()
    _prepare_scope_files(tmp_path, [_SCOPE])
    _patch_resolve_target(monkeypatch)
    endpoint = _make_endpoint(
        tmp_path, monkeypatch, target=_TARGET, scope=_SCOPE, count=1, min_detected=0
    )
    invocation = endpoint.prepare_endpoint_invocation()

    try:
        outcome = endpoint.invoke_endpoint(PreparedExecution(False, invocation), admission=context)
    finally:
        # Nothing here publishes the report, so the run lock the invocation took stays held.
        release_report_run(endpoint, invocation_ended=True)

    assert "exceeds the Memory Budget of 1000 MiB; this Job ran alone." in outcome.report_text
    assert "memory_admission_warning" in outcome.detail


def _kill_runs(
    monkeypatch: pytest.MonkeyPatch, managed: _Managed, first_killed: int, kills: list[OomKill]
) -> list[_Observed]:
    """Replace the tools: from run *first_killed* on, each takes the next of *kills*."""
    seen: list[_Observed] = []
    pending = list(kills)  # a copy: the parametrized list is shared by repeated runs

    def run(cmd: list[str], **_kwargs: object) -> ToolRun:
        from booley.runtime.endpoint_execution import LimitOomContext

        holders, waiters = managed.store.snapshot(job_slots.CLASS_MEMORY)
        seen.append(_Observed([(h.pid, h.memory) for h in holders], len(waiters)))
        kill = pending.pop(0) if len(seen) >= first_killed and pending else None
        context = (
            LimitOomContext(
                limit_bytes=8 * 1024**3, swap_bytes=2 * 1024**3, next_reservation_mb=750.0
            )
            if kill == "sandbox_limit"
            else None
        )
        return _answered(cmd, ToolRun([], -9 if kill else 0, "ok", "", kill, context))

    monkeypatch.setattr("booley.flows.mutation.flow.run_tool", run)
    return seen


@pytest.mark.parametrize(
    ("first_killed", "kill", "runs", "says"),
    [
        # Runs: baseline build, baseline simulation, Mutant build, Mutant simulation.
        pytest.param(
            4,
            "sandbox_limit",
            4,
            "OOM-killed at the Sandbox's 8 GiB + 2 GiB swap limit ([sandbox].memory); "
            "the next run reserves 750 MiB.",
            id="limit",
        ),
        pytest.param(
            3,
            "sandbox_limit",
            3,
            "build: OOM-killed at the Sandbox's 8 GiB + 2 GiB swap limit ([sandbox].memory); "
            "the next run reserves 750 MiB.",
            id="build",
        ),
        pytest.param(4, "host", 4, "the host ran out of memory", id="host"),
    ],
)
def test_a_run_killed_at_the_sandbox_limit_is_not_rerun(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    managed: _Managed,
    first_killed: int,
    kill: OomKill,
    runs: int,
    says: str,
) -> None:
    """A killed build or simulation is final: the Mutant is inconclusive and names the kill."""
    managed.record_history()
    seen = _kill_runs(monkeypatch, managed, first_killed, [kill])

    outcome = _admitted_run(tmp_path, monkeypatch, managed.context())

    assert len(seen) == runs
    [row] = outcome.detail["classified"]
    assert row["status"] == "inconclusive"
    assert says in row["sim_output_snippet"]
    assert _only_the_coordinator_holds(managed)


@pytest.mark.parametrize(
    ("killed_run", "kill", "result"),
    [
        pytest.param(
            1,
            "host",
            "RESULT: ERROR (elaboration: pristine source build was OOM-killed: the host",
            id="host-build",
        ),
        pytest.param(
            2,
            "host",
            "RESULT: ERROR (baseline: test '<default>' inconclusive: OOM-killed: the host",
            id="host-simulation",
        ),
        pytest.param(
            1,
            "sandbox_limit",
            "RESULT: ERROR (elaboration: pristine source build was OOM-killed at the Sandbox's "
            "8 GiB + 2 GiB swap limit ([sandbox].memory); the next run reserves 750 MiB.",
            id="limit-build",
        ),
    ],
)
def test_a_killed_baseline_blames_the_kill_not_the_source(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    managed: _Managed,
    killed_run: int,
    kill: OomKill,
    result: str,
) -> None:
    """A kill of the baseline's build or simulation ends the run naming the kill."""
    managed.record_history()
    seen = _kill_runs(monkeypatch, managed, killed_run, [kill])

    outcome = _admitted_run(tmp_path, monkeypatch, managed.context())

    assert len(seen) == killed_run  # a kill is not retried, and nothing runs after it
    assert outcome.exit_code == EXIT_ERROR
    assert result in outcome.report_text


def test_a_queued_run_is_planned_again(tmp_path: Path, managed: _Managed) -> None:
    """A run waiting with no estimate is sized by the history the wait produced."""
    context = managed.context()
    budget_holder = managed.hold_budget()

    def finish_first_run(_seconds: float) -> None:
        managed.record_history()
        managed.store.release(budget_holder)

    store = job_slots.SlotStore(tmp_path / "slots", sleep=finish_first_run)
    claims = CampaignClaims(replace(context, slot_store=store))

    with claims.hold(
        lambda: JobRequest("sim", _TARGET, test_runs=()), build=False, target=_TARGET
    ):
        holders = store.observe(job_slots.CLASS_MEMORY)[0]
        (holder,) = [
            token for token in holders if token.memory is not None and token.memory.reserves
        ]
        assert not holder.memory.run_alone
        assert holder.memory.reservation_mb == 125.0


def test_campaign_claims_hold_exposes_planned_keys_to_next_reservation(managed: _Managed) -> None:
    """CampaignClaims.hold forwards planned work-item keys into held_claim."""
    from booley.flows import memory_admission
    from booley.runtime.resource_history import HistoryKey

    claims = CampaignClaims(managed.context())
    records = [
        {
            "key": {"target": _TARGET, "phase": "sim_build", "flags": [], "test_run": ""},
            "peak_memory_mb": 800.0,
            "wall_s": 1.0,
        },
        {
            "key": {"target": _TARGET, "phase": "sim_run", "flags": [], "test_run": ""},
            "peak_memory_mb": 100.0,
            "wall_s": 1.0,
        },
    ]
    run_key = HistoryKey(_TARGET, "sim_run", (), "")

    def request() -> JobRequest:
        return JobRequest("sim", _TARGET, test_runs=())

    with claims.hold(request, build=True, target=_TARGET):
        assert memory_admission.next_reservation_mb(records, 1.25, (run_key,)) == 1000.0
    with claims.hold(request, build=False, target=_TARGET):
        assert memory_admission.next_reservation_mb(records, 1.25, (run_key,)) == 125.0
