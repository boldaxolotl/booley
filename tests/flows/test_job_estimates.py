"""Phase estimates from the Resource History: own, borrowed and unknown (#3237)."""

from __future__ import annotations

import dataclasses
from typing import Any

import pytest

from booley.flows import job_estimates as estimates
from booley.flows import memory_admission as admission
from booley.runtime.resource_history import HistoryKey


def _record(
    target: str,
    phase: str,
    *,
    memory: float | None = None,
    wall: float | None = None,
    test_run: str = "",
    flags: tuple[str, ...] = (),
    outcome: str = "exit_zero",
    lower_bound: float | None = None,
) -> dict[str, Any]:
    """A history record with only the fields the estimator reads."""
    return {
        "key": {"target": target, "phase": phase, "flags": list(flags), "test_run": test_run},
        "peak_memory_mb": memory,
        "wall_s": wall,
        "outcome": outcome,
        "oom_lower_bound_mb": lower_bound,
    }


def _sim(
    target: str, *tests: str, flags: tuple[str, ...] = (), pre_sim_commands: bool = False
) -> Any:
    return estimates.JobRequest(
        "sim", target, test_runs=tests, flags=flags, pre_sim_commands=pre_sim_commands
    )


def _phase(job: Any, phase: str, test_run: str = "") -> Any:
    """The estimate of one phase of *job*."""
    (match,) = [
        item for item in job.phases if (item.key.phase, item.key.test_run) == (phase, test_run)
    ]
    return match


def test_memory_estimate_is_largest_record_times_margin() -> None:
    records = [_record("t", "sim_run", memory=mb, test_run="a") for mb in (2048, 2560, 6656)]

    job = estimates.ResourceEstimator(records).estimate([_sim("t", "a")])

    estimate = _phase(job, "sim_run", "a").memory_mb
    # 6.5 GiB x 1.25 = 8.125 GiB.
    assert estimate.value == 8320.0
    assert estimate.source is estimates.Source.OWN


@pytest.mark.parametrize("outcome", ["oom_kill", "host_oom_kill"])
def test_oom_killed_record_only_raises_the_estimate(outcome: str) -> None:
    for oom_peak, expected in ((8192, 10240.0), (1024, 8320.0)):
        records = [_record("t", "sim_run", memory=mb, test_run="a") for mb in (2048, 2560, 6656)]
        records.append(_record("t", "sim_run", memory=oom_peak, test_run="a", outcome=outcome))

        job = estimates.ResourceEstimator(records).estimate([_sim("t", "a")])

        assert _phase(job, "sim_run", "a").memory_mb.value == expected, oom_peak


@pytest.mark.parametrize(
    "margin", [estimates.ESTIMATE_MARGIN, estimates.SWAP_MEMORY_MARGIN], ids=["no-swap", "swap"]
)
def test_oom_lower_bound_is_reserved_without_a_margin(margin: float) -> None:
    records = [_record("t", "sim_run", memory=mb, test_run="a") for mb in (2048, 6656)]
    records.append(
        _record("t", "sim_run", memory=4000, test_run="a", outcome="oom_kill", lower_bound=12000)
    )

    def memory(test_run: str) -> Any:
        job = estimates.ResourceEstimator(records, memory_margin=margin).estimate(
            [_sim("t", test_run)]
        )
        return _phase(job, "sim_run", test_run).memory_mb

    # The bound already carries its factor: reserved as stored, above 6656 x margin.
    assert memory("a").value == 12000.0 and memory("a").source is estimates.Source.OWN
    # Another Test Run of the Target borrows it like any record value.
    assert memory("b").value == 12000.0 and memory("b").source is estimates.Source.TARGET

    # A measured peak whose margined value is above the bound wins.
    records.append(_record("t", "sim_run", memory=11000, test_run="a"))
    assert memory("a").value == 11000 * margin


def _borrow_records() -> list[dict[str, Any]]:
    return [
        # Another Test Run and other flags of the same Target and phase.
        _record("t1", "sim_run", memory=4000, test_run="old", flags=("trace",)),
        _record("t1", "sim_run", memory=1000, test_run="small"),
        # Another Target: the Project's largest, never the Target's.
        _record("t2", "sim_run", memory=9000, test_run="x"),
        # Another phase of the same Target: never borrowed for sim_run.
        _record("t1", "sim_build", memory=20000),
        # FuseSoC setup is a measured phase of every sim request (#3787).
        _record("t1", "sim_prepare", memory=500),
        # Size-dependent phases borrow within a Target only (#4536); lint borrows anywhere.
        _record("t1", "synth", memory=3000, flags=("trace",)),
        _record("t2", "synth", memory=8000),
        _record("t2", "fpga_impl", memory=8000),
        _record("t2", "lint", memory=600),
        # Split synthesis phases: a tool's own record, never another Target's tool record.
        _record("t1", "yosys", memory=2000),
        _record("t2", "openroad", memory=9000),
        # Pre-Sim Commands are measured per Target (#4534).
        _record("t2", "sim_pre_run", memory=3000),
    ]


def test_missing_key_borrows_from_target_then_project() -> None:
    estimator = estimates.ResourceEstimator(_borrow_records())

    known_target = estimator.estimate([_sim("t1", "new", "small")])
    borrowed = _phase(known_target, "sim_run", "new").memory_mb
    assert (borrowed.value, borrowed.source) == (5000.0, estimates.Source.TARGET)
    own = _phase(known_target, "sim_run", "small").memory_mb
    assert (own.value, own.source) == (1250.0, estimates.Source.OWN), "own beats the Target"
    assert _phase(known_target, "sim_build").memory_mb.source is estimates.Source.OWN

    new_target = estimator.estimate([_sim("t3", "new")])
    run = _phase(new_target, "sim_run", "new").memory_mb
    assert (run.value, run.source) == (11250.0, estimates.Source.PROJECT)
    build = _phase(new_target, "sim_build").memory_mb
    assert (build.value, build.source) == (25000.0, estimates.Source.PROJECT)

    # Pre-Sim Commands: the Target's own measurement, else the Target's build, never
    # another Target's measurement.
    measured = estimator.estimate([_sim("t2", "x", pre_sim_commands=True)])
    pre_sim = _phase(measured, "sim_pre_run").memory_mb
    assert (pre_sim.value, pre_sim.source) == (3750.0, estimates.Source.OWN)
    unmeasured = estimator.estimate([_sim("t1", "x", pre_sim_commands=True)])
    fallback = _phase(unmeasured, "sim_pre_run")
    assert (fallback.memory_mb.value, fallback.memory_mb.source) == (25000.0, estimates.Source.OWN)
    assert fallback.key.phase == "sim_pre_run"
    # A Custom Flow named like the coverage merge is no merge: it takes no stand-in.
    custom = estimator.estimate([estimates.JobRequest("sim_postprocess", "t1")])
    assert _phase(custom, "sim_postprocess").memory_mb.source is estimates.Source.UNKNOWN

    lint = estimator.estimate([estimates.JobRequest("lint", "t1")])
    lint_memory = _phase(lint, "lint").memory_mb
    assert (lint_memory.value, lint_memory.source) == (750.0, estimates.Source.PROJECT)

    synth = estimator.estimate([estimates.JobRequest("synth", "t1")])
    same_target = _phase(synth, "synth").memory_mb
    assert (same_target.value, same_target.source) == (3750.0, estimates.Source.TARGET)
    # A split phase with no record takes the Target's whole-command estimate (#4535).
    split = estimates.JobRequest("synth", "t1", split_phases=("sv2v", "yosys", "openroad"))
    phases = {p.key.phase: p.memory_mb for p in estimator.estimate([split]).phases}
    assert (phases["yosys"].value, phases["yosys"].source) == (2500.0, estimates.Source.OWN)
    for fallback in ("sv2v", "openroad"):
        assert (phases[fallback].value, phases[fallback].source) == (
            3750.0,
            estimates.Source.TARGET,
        )
    fresh = estimator.estimate(
        [estimates.JobRequest("synth", "t3", split_phases=split.split_phases)]
    )
    assert {p.memory_mb.source for p in fresh.phases} == {estimates.Source.UNKNOWN}
    assert fresh.unmeasured == (HistoryKey("t3", "synth", (), ""),)

    for flow, phase in (("synth", "synth"), ("fpga", "fpga_impl")):
        other = estimator.estimate([estimates.JobRequest(flow, "t3")])
        size_dependent = _phase(other, phase).memory_mb
        assert (size_dependent.value, size_dependent.source) == (None, estimates.Source.UNKNOWN)


_RUN = [_record("t1", "sim_prepare", memory=40), _record("t1", "sim_run", memory=80)]
_BUILD = _record("t1", "sim_build", memory=400)


@pytest.mark.parametrize(
    ("history", "expected"),
    [
        # No coverage merge measured in the Project: the Target's build stands in (#8020).
        ([_BUILD], (500.0, "target")),
        # A merge record for the key, the Target, or the Project wins over the stand-in.
        (
            [_BUILD, _record("t1", "sim_postprocess", memory=160, flags=("coverage",))],
            (200.0, "own"),
        ),
        ([_BUILD, _record("t1", "sim_postprocess", memory=160)], (200.0, "target")),
        ([_BUILD, _record("t2", "sim_postprocess", memory=160)], (200.0, "project")),
        # With no build estimate the merge stays unknown, and the Job runs alone.
        ([], (None, "unknown")),
    ],
)
def test_coverage_merge_takes_the_build_as_stand_in_last(history, expected) -> None:
    records, request = [*_RUN, *history], _sim("t1", "a", flags=("coverage",))

    merge = _phase(estimates.ResourceEstimator(records).estimate([request]), "sim_postprocess")
    job = admission.plan_memory_claim([request], records, 1000.0, None).claim
    item = admission.plan_work_item_claim(
        request, build=False, records=records, budget_mb=1000.0, budget_error=None
    ).claim

    assert (merge.memory_mb.value, merge.memory_mb.source) == expected
    assert job.run_alone is item.run_alone is (expected[0] is None)


def test_estimate_carries_memory_but_no_wall_clock() -> None:
    records = [_record("t1", "sim_run", memory=7000, wall=12.0, test_run="a")]

    job = estimates.ResourceEstimator(records).estimate([_sim("t1", "a")])

    run = _phase(job, "sim_run", "a")
    assert (run.memory_mb.value, run.memory_mb.source) == (8750.0, estimates.Source.OWN)
    assert [f.name for f in dataclasses.fields(run)] == ["key", "memory_mb", "stand_in"]
    assert not hasattr(job, "own_wall_s")


def test_every_sim_request_starts_with_sim_prepare() -> None:
    """FuseSoC setup is a measured phase of every Simulation Job, not only coverage (#3787)."""
    ordinary = _sim("t", "a", "b")
    elab_only = _sim("t")
    coverage = _sim("t", "a", flags=("coverage",))

    for request in (ordinary, elab_only, coverage):
        keys = estimates.phase_keys(request)
        assert keys[0] == estimates.HistoryKey(
            "t", "sim_prepare", tuple(sorted(request.flags)), ""
        ), request
    assert [key.phase for key in estimates.phase_keys(ordinary)] == [
        "sim_prepare",
        "sim_build",
        "sim_run",
        "sim_run",
    ]
    assert [key.phase for key in estimates.phase_keys(elab_only)] == ["sim_prepare", "sim_build"]
    # Only coverage post-processes.
    assert [key.phase for key in estimates.phase_keys(coverage)][-1] == "sim_postprocess"
    # Pre-Sim Commands are a phase of a Job that runs Tests (#4534).
    hooked = _sim("t", "a", "b", pre_sim_commands=True)
    assert [key.phase for key in estimates.phase_keys(hooked)] == [
        "sim_prepare",
        "sim_build",
        "sim_pre_run",
        "sim_run",
        "sim_run",
    ]
    assert "sim_pre_run" not in {
        key.phase for key in estimates.phase_keys(_sim("t", pre_sim_commands=True))
    }
    assert "sim_postprocess" not in {key.phase for key in estimates.phase_keys(ordinary)}


@pytest.mark.parametrize(
    ("coverage", "trace", "flags"),
    [
        (False, False, ()),
        (True, False, ("coverage",)),
        (False, True, ("trace",)),
        (True, True, ("coverage", "trace")),
    ],
)
def test_sim_resource_flags_name_the_enabled_instrumentation(
    coverage: bool, trace: bool, flags: tuple[str, ...]
) -> None:
    assert estimates.sim_resource_flags(coverage=coverage, trace=trace) == flags
