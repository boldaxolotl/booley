"""Job processes are ranked for the OOM killer by admission order (#3760, ADR 0087)."""

from __future__ import annotations

import itertools
import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import pytest
from tests.execution_test_support import wait_for
from tests.oom_priority_support import FakeProc, oom_priority
from tests.subprocess_budget import run_bounded_child
from tests.test_job_slots import FakeWorld, make_store
from tests.time_budget import hang_guard_s

import booley
from booley.runtime import job_slots

BUDGET_MB = 10_000.0
CLAIM = job_slots.MemoryClaim(budget_mb=BUDGET_MB, reservation_mb=100.0)


@dataclass
class _Jobs:
    """Memory claims in one slot store, over a fake ``/proc``."""

    store: job_slots.SlotStore
    world: FakeWorld
    proc: FakeProc

    def claim(self, pid: int, **options: object) -> job_slots.SlotToken:
        """A memory claim under *pid*, after everything admitted so far."""
        options.setdefault("memory", CLAIM)
        options.setdefault("role", job_slots.ROLE_BACKGROUND)
        return self.store.acquire(job_slots.CLASS_MEMORY, pid=pid, **options)  # type: ignore[arg-type]

    def admit(
        self, pid: int, *, role: str = job_slots.ROLE_BACKGROUND, add_process: bool = True
    ) -> tuple[job_slots.SlotToken, int]:
        """Admit a memory Job whose coordinator is *pid*; returns its claim and its one tool."""
        self.world.alive[pid] = ["coordinator"]
        token = self.claim(pid, role=role)
        if not add_process:
            return token, -1
        self.proc.add(pid, parent=1, value=0)
        return token, self.proc.add(pid + 1000, parent=pid)

    def ranking(self, token: job_slots.SlotToken) -> oom_priority.JobOomRanking:
        return oom_priority.JobOomRanking(self.store, token, self.proc)  # type: ignore[arg-type]

    def rank(self, token: job_slots.SlotToken) -> None:
        self.ranking(token).apply()


@pytest.fixture
def jobs(tmp_path: Path) -> _Jobs:
    world, proc = FakeWorld(), FakeProc()
    proc.add(1, value=0)  # the Developer Agent, at the container default
    return _Jobs(make_store(tmp_path / "slots", world), world, proc)


def test_later_admitted_job_ranks_above_the_earlier_and_both_above_the_agent(jobs: _Jobs) -> None:
    # A background claim is admitted first, then an interactive one: entry-name
    # order (priority first) disagrees with admission order.
    older, older_tool = jobs.admit(101, role=job_slots.ROLE_BACKGROUND)
    newer, newer_tool = jobs.admit(102, role=job_slots.ROLE_INTERACTIVE)

    jobs.rank(older)
    jobs.rank(newer)

    values = jobs.proc.values
    assert values[newer_tool] == 1000
    assert values[102] == 1000 - oom_priority.COORDINATOR_GAP
    assert values[older_tool] == 500
    assert values[101] == 500 - oom_priority.COORDINATOR_GAP
    assert values[1] == 0
    assert values[newer_tool] > values[102] > values[older_tool] > values[101] > values[1]


def test_ranking_holds_after_many_jobs_start_and_finish(jobs: _Jobs) -> None:
    live: list[tuple[job_slots.SlotToken, int]] = []
    for pid in range(101, 131):
        live.append(jobs.admit(pid))
        if len(live) > 3:  # the oldest finishes while the next two still run
            finished, _tool = live.pop(0)
            jobs.store.release(finished)
        for token, _tool in live:
            jobs.rank(token)
        levels = [jobs.proc.values[tool] for _token, tool in live]  # oldest first
        assert levels[-1] == 1000
        assert levels == sorted(levels)
        assert len(set(levels)) == len(levels)
        assert min(levels) > jobs.proc.values[1] == 0


def test_a_mutation_tool_ranks_at_its_own_claims_level_under_a_coordinator(
    jobs: _Jobs, monkeypatch: pytest.MonkeyPatch
) -> None:
    proc = jobs.proc
    monkeypatch.setattr("booley.runtime.oom_priority.PROC", proc)
    # The coordinator's zero companion claim is admitted first, then another Flow.
    jobs.world.alive[101] = ["coordinator"]
    coordinator = jobs.claim(
        101, memory=job_slots.MemoryClaim(budget_mb=BUDGET_MB, reservation_mb=0.0, companion=True)
    )
    proc.add(101, parent=1, value=0)
    jobs.admit(102)

    with oom_priority.job_oom_priority(jobs.store, coordinator):
        assert proc.writes == []  # the coordinator's own tree is not ranked at its level
        # A mutation build claim in the coordinator's PID, newer than both.
        build = jobs.claim(101)
        tool = proc.add(2001, parent=101)
        with oom_priority.job_oom_priority(jobs.store, build):
            assert proc.values[tool] == 1000
            assert proc.values[101] == 1000 - oom_priority.COORDINATOR_GAP


def _registered(root: int) -> SimpleNamespace:
    """The registered command PIDs of one running work item."""
    return SimpleNamespace(pids=lambda: (root,))


def test_work_items_rank_by_their_own_admission_order(jobs: _Jobs) -> None:
    proc = jobs.proc
    flow, flow_tool = jobs.admit(101)
    # A Simulation Record work item's claim is under the Flow's PID.
    older_item, newer_item = jobs.claim(101), jobs.claim(101)
    # Each item's adapter process has a simulator child; the Flow has a tool of its own.
    older_root = proc.add(201, parent=101)
    older_sim = proc.add(202, parent=older_root)
    newer_root = proc.add(301, parent=101)
    newer_sim = proc.add(302, parent=newer_root)

    with (
        oom_priority.work_item_processes(older_item.lease_id, _registered(older_root)),
        oom_priority.work_item_processes(newer_item.lease_id, _registered(newer_root)),
    ):
        jobs.rank(flow)

    assert (proc.values[newer_root], proc.values[newer_sim]) == (1000, 1000)
    assert (proc.values[older_root], proc.values[older_sim]) == (500, 500)
    assert proc.values[flow_tool] == 450  # both items are newer than the Flow
    assert proc.values[101] == 450 - oom_priority.COORDINATOR_GAP
    assert proc.values[1] == 0


def test_other_jobs_count_each_simulation_record_item_as_newer(jobs: _Jobs) -> None:
    flow, flow_tool = jobs.admit(101)
    other, other_tool = jobs.admit(102)
    jobs.claim(101)
    jobs.claim(101)

    jobs.rank(flow)
    jobs.rank(other)

    assert jobs.proc.values[other_tool] == 450  # two items were admitted after it
    assert jobs.proc.values[flow_tool] == 400  # the other Job and both items are newer


def test_an_unregistered_item_leaves_its_processes_at_the_flow_level(jobs: _Jobs) -> None:
    values = jobs.proc.values
    flow, flow_tool = jobs.admit(101)
    item = jobs.claim(101)
    root = jobs.proc.add(201, parent=101)

    jobs.rank(flow)  # the item never registered its commands
    assert values[root] == values[flow_tool] == 500

    with oom_priority.work_item_processes(item.lease_id, _registered(root)):
        jobs.rank(flow)
        assert values[root] == 1000
    # Once it ends the registry forgets it: its processes fall back to the Flow's level.
    values[root] = 0
    jobs.rank(flow)
    assert values[root] == 500


def test_a_nested_job_ranks_its_own_tree_and_restores_what_it_inherited(jobs: _Jobs) -> None:
    proc = jobs.proc
    outer, outer_tool = jobs.admit(101)
    inner, _unused = jobs.admit(102, add_process=False)
    jobs.rank(outer)
    # A Custom Flow command ran a ``booley`` endpoint: its coordinator forked from
    # the outer Job's tool and inherited that Job's level.
    proc.add(102, parent=outer_tool)
    nested_tool = proc.add(103, parent=102)
    assert proc.values[102] == proc.values[outer_tool] == 500

    with jobs.ranking(inner):
        assert proc.values[nested_tool] == 1000
        assert proc.values[102] == 1000 - oom_priority.COORDINATOR_GAP
        jobs.rank(outer)  # the outer Job leaves the nested subtree alone
        assert proc.values[outer_tool] == 500
        assert proc.values[nested_tool] == 1000

    assert proc.values[102] == 500  # back to what it inherited


def test_apply_without_the_claim_writes_nothing(jobs: _Jobs) -> None:
    token, _tool = jobs.admit(101)
    jobs.store.release(token)

    jobs.rank(token)

    assert jobs.proc.writes == []


class TestJobOomRankingLifecycle:
    def test_ranks_while_held_and_restores_the_coordinator_after(
        self, jobs: _Jobs, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("booley.runtime.oom_priority.RANK_INTERVAL_SECONDS", 0.01)
        values = jobs.proc.values
        token, tool = jobs.admit(101)

        with jobs.ranking(token):
            assert values[101] == 1000 - oom_priority.COORDINATOR_GAP
            late_tool = jobs.proc.add(5000, parent=tool, value=3)
            wait_for(lambda: values[late_tool] == 1000, failure="a late tool was not ranked")

        assert values[101] == 0

    def test_a_failed_pass_is_retried(self, jobs: _Jobs, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("booley.runtime.oom_priority.RANK_INTERVAL_SECONDS", 0.01)
        token, tool = jobs.admit(101)
        real_observe = jobs.store.observe
        failures = [OSError("unreadable slots directory")]

        def flaky(job_class: str):
            if failures:
                raise failures.pop()
            return real_observe(job_class)

        with jobs.ranking(token):
            monkeypatch.setattr(jobs.store, "observe", flaky)  # fails one pass after admission
            wait_for(lambda: not failures, failure="no pass hit the failure")
            jobs.proc.values[tool] = 0
            wait_for(lambda: jobs.proc.values[tool] == 1000, failure="the pass was not retried")

    @pytest.mark.parametrize("obstacle", ["unreadable-slots", "no-proc-entry", "lowest-level"])
    def test_a_job_that_cannot_be_ranked_is_left_alone(
        self, jobs: _Jobs, monkeypatch: pytest.MonkeyPatch, obstacle: str
    ) -> None:
        token, tool = jobs.admit(101, add_process=obstacle != "no-proc-entry")

        def unreadable(job_class: str):
            raise OSError("unreadable slots directory")

        if obstacle == "unreadable-slots":
            monkeypatch.setattr(jobs.store, "observe", unreadable)  # only after admission
        elif obstacle == "lowest-level":
            jobs.proc.values[101] = oom_priority.LOWEST_COORDINATOR_ADJ
        with jobs.ranking(token):
            pass

        assert jobs.proc.writes == []
        assert jobs.proc.values.get(tool, 0) == 0

    def test_no_thread_to_be_had_restores_the_coordinator(
        self, jobs: _Jobs, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        token, _tool = jobs.admit(101)

        def refuse(*_args: object, **_kwargs: object) -> None:
            raise RuntimeError("can't start new thread")

        monkeypatch.setattr("threading.Thread.start", refuse)
        with jobs.ranking(token):
            assert jobs.proc.values[101] == 0

    def test_a_pass_after_the_exit_writes_nothing(self, jobs: _Jobs) -> None:
        token, tool = jobs.admit(101)
        ranking = jobs.ranking(token)
        with ranking:
            pass
        jobs.proc.values[tool] = 0
        jobs.proc.writes.clear()

        ranking.apply()

        assert jobs.proc.writes == []

    def test_a_missing_store_or_token_is_not_ranked(self, jobs: _Jobs) -> None:
        holder, _tool = jobs.admit(101)
        ranked = oom_priority.JobOomRanking
        assert not isinstance(oom_priority.job_oom_priority(jobs.store, None), ranked)
        assert not isinstance(oom_priority.job_oom_priority(None, holder), ranked)


class TestProcOom:
    @pytest.mark.skipif(sys.platform != "linux", reason="needs the Linux /proc tree")
    def test_a_process_is_nested_in_its_own_ancestors_only(self) -> None:
        accessor = oom_priority.ProcOom()
        assert accessor.nested_in(os.getpid(), {os.getppid()})
        assert not accessor.nested_in(os.getpid(), {os.getpid()})
        assert not accessor.nested_in(os.getpid(), {2**31 - 2})

    def test_an_absent_process_reads_none_and_refuses_writes(self) -> None:
        absent = 2**31 - 2
        assert oom_priority.ProcOom().read(absent) is None
        assert oom_priority.ProcOom().write(absent, 100) is False

    @pytest.mark.skipif(sys.platform != "linux", reason="oom_score_adj is a Linux /proc file")
    def test_reads_and_rewrites_its_own_value(self) -> None:
        accessor = oom_priority.ProcOom()
        value = accessor.read(os.getpid())
        assert value is not None
        assert accessor.write(os.getpid(), value)  # writing the current value always works


def test_values_hold_newest_first_and_never_the_agent_at_adr_reference_sizes() -> None:
    """The kernel kills the highest ``1000 x share + oom_score_adj``.

    The shares are the reference sizes listed in ADR 0087 (Out-of-memory
    guard): change one here and in the ADR together. Shares are fractions of
    the Sandbox's OOM limit (a 32 GiB limit: 0.001 is about 33 MiB).
    """

    def score(share: float, adj: int) -> float:
        return 1000 * share + adj

    levels = oom_priority.TOOL_ADJ
    assert len(set(levels)) == len(levels)
    assert [oom_priority.tool_adj(newer) for newer in range(len(levels) + 4)] == [
        *levels,
        *[levels[-1]] * 4,
    ]
    # Newest Job against the next older: 0.1 % against 45 %.
    assert score(0.001, levels[0]) > score(0.45, levels[1])
    # Newer against older among the older Jobs: 0.1 % against 4.5 %.
    for newer_level, older_level in itertools.pairwise(levels):
        assert score(0.001, newer_level) > score(0.045, older_level)
    # Never the agent: a 12 % agent against a coordinator at 0 % on the lowest level.
    lowest_coordinator = oom_priority.LOWEST_COORDINATOR_ADJ
    assert score(0.0, levels[-1]) > score(0.12, 0)
    assert score(0.0, lowest_coordinator) > score(0.12, 0)
    # A coordinator 2 % above its tool still ranks below it, at every level.
    for level in levels:
        assert score(0.02, level - oom_priority.COORDINATOR_GAP) < score(0.0, level)
    # Every process of a later Job outranks every process of an earlier one at equal sizes.
    for newer_level, older_level in itertools.pairwise(levels):
        assert newer_level - oom_priority.COORDINATOR_GAP > older_level


@pytest.mark.skipif(sys.platform != "linux", reason="oom_score_adj is a Linux /proc file")
def test_coordinator_ranks_below_the_tool_it_starts_on_linux(tmp_path: Path) -> None:
    """A real process takes a real memory claim and starts ``sleep``: no privilege needed."""
    script = """
import json, os, subprocess, sys, time
from pathlib import Path
from booley.runtime import job_slots, oom_priority

def adj(pid):
    return int(Path(f"/proc/{pid}/oom_score_adj").read_text())

# A sandboxed runner may start above the ranked values, where the ranking stays
# inert by design; lift that guard so the real kernel interplay is still checked.
oom_priority.LOWEST_COORDINATOR_ADJ = 1001
store = job_slots.SlotStore(Path(sys.argv[1]))
token = store.acquire(
    job_slots.CLASS_MEMORY,
    pid=os.getpid(),
    memory=job_slots.MemoryClaim(budget_mb=1000.0, reservation_mb=100.0),
)
start = adj(os.getpid())
with oom_priority.job_oom_priority(store, token):
    tool = subprocess.Popen(["sleep", "60"])
    deadline = time.monotonic() + float(sys.argv[2])
    while adj(tool.pid) <= adj(os.getpid()) and time.monotonic() < deadline:
        time.sleep(0.05)
    seen = {"coordinator": adj(os.getpid()), "tool": adj(tool.pid)}
    tool.kill()
    tool.wait()
store.release(token)
print(json.dumps({"start": start, "end": adj(os.getpid()), **seen}))
"""
    source_root = str(Path(booley.__file__).resolve().parents[1])
    environment = os.environ | {"PYTHONPATH": source_root}
    completed = run_bounded_child(
        [sys.executable, "-c", script, str(tmp_path / "slots"), str(hang_guard_s())],
        env=environment,
    )
    assert completed.returncode == 0, completed.stderr
    seen = json.loads(completed.stdout.strip().splitlines()[-1])
    if seen["start"] > 1000 - oom_priority.COORDINATOR_GAP:
        pytest.skip("the runner starts processes above the coordinator level")
    assert seen["tool"] > seen["coordinator"] >= seen["start"]
    assert seen["end"] == seen["start"]
