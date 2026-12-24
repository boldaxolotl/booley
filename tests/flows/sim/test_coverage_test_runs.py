"""A Coverage Record collects several Test Runs of one Test (ADR 0072).

Two Test Variants of one Test, a pinned seed and ``test@xN`` are each one
simulator process in the one ``coverage_aggregate`` work item; the merged
coverage is the union over all of them.
"""

from __future__ import annotations

import hashlib
import json
import re
import shlex
from dataclasses import replace
from pathlib import Path

import pytest

from booley.flows.sim.coverage_invocation import (
    CoverageInvocationRequest,
    prepare_coverage_invocation,
)
from booley.flows.sim.coverage_json import coverage_mapping_document
from booley.flows.sim.coverage_point_query_contract import CoverageRecordMetadata
from booley.flows.sim.coverage_record import CoveragePoint
from booley.flows.sim.coverage_sqlite import open_coverage_sqlite_query
from booley.flows.sim.execution.contract import PreSimEvidence
from booley.flows.sim.flow import SimulateFlow
from booley.flows.sim.verilator_coverage import (
    SelectedCoverageRun,
    SimulationBuildResult,
    SimulationRunResult,
)
from booley.flows.target_test_plan import MAX_TEST_RUNS_PER_REQUEST
from booley.flows.target_test_plan_loading import load_target_test_plan
from booley.flows.test_runs import TestRun, build_test_run, test_run_document
from tests.conftest import running_as_root, symlink_or_skip
from tests.flows.sim.leased_session import FAKE_GENERATION
from tests.flows.sim.test_coverage_flow import (
    _configure_custom_main_coverage,
    _coverage,
    _pin_revision,
    _prepare_sim_custom_project,
    _SplitMetricsExecution,
)
from tests.flows.sim.test_coverage_invocation import project
from tests.flows.sim.test_coverage_transaction import NativeExecution, run_target

_TESTS_TOML = """\
[sim_0]
tests = ["reset", "wrap"]

[sim_0.variants.reset]
default = "short"
short = []
soak = { args = ["+iters=9"], env = { SOAK = "1" } }
"""
_NATIVE_HEADER = "# SystemC::Coverage-3\n"
# Characters a file name may hold on Windows as well as POSIX.
_WINDOWS_SAFE_NAME = re.compile(r"[A-Za-z0-9_.+@-]+\Z")


def _fixed_draw(count: int, *, exclude=()) -> tuple[int, ...]:
    """Deterministic stand-in for the random seed draw."""
    return tuple(seed for seed in (11, 22, 33, 44) if seed not in exclude)[:count]


def _project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("BOOLEY_CONTAINER", "1")
    context = project(tmp_path)
    data = tmp_path / ".booley"
    (data / "config").mkdir(parents=True, exist_ok=True)
    (data / "config" / "tests.toml").write_text(_TESTS_TOML)
    return context


def _runs(tmp_path: Path, *selectors: str) -> tuple[TestRun, ...]:
    plan = load_target_test_plan(tmp_path, "sim_0", identity="sim_0", adapter="verilator")
    return plan.resolve(selectors, draw=_fixed_draw)


def _target_plan(tmp_path: Path, context, runs: tuple[TestRun, ...]):
    prepared = prepare_coverage_invocation(
        CoverageInvocationRequest(("sim_0",), test_runs={"sim_0": runs}), context
    )
    assert prepared.plan is not None, prepared.findings
    return replace(prepared.plan.targets[0], invocation_dir=tmp_path / "reports/sim/1")


class _FailingRun(NativeExecution):
    """Every run passes except the one named *failing*."""

    def __init__(self, failing: str) -> None:
        super().__init__()
        self._failing = failing

    def run(self, request):
        result = super().run(request)
        if request.test.run_name == self._failing:
            return SimulationRunResult("fail", "scoreboard mismatch")
        return result


def test_two_variants_and_a_seed_count_are_one_process_each(tmp_path, monkeypatch):
    context = _project(tmp_path, monkeypatch)
    runs = _runs(tmp_path, "wrap@x3", "reset+soak", "reset")
    plan = _target_plan(tmp_path, context, runs)
    execution = NativeExecution()

    outcome = run_target(plan, execution)

    assert outcome.exit_code == 0
    names = ["reset+soak@1", "reset+short@1", "wrap@11", "wrap@22", "wrap@33"]
    # Grouped by Test; the runs of one Test keep the order of the request.
    assert [request.test.run_name for request in execution.runs] == names
    assert plan.selected_tests == ("reset", "wrap")
    assert [run.name for run in plan.test_runs] == names
    soak = execution.runs[0].test.run
    assert (soak.args, dict(soak.env), soak.seed) == (("+iters=9",), {"SOAK": "1"}, 1)
    assert [request.run_id for request in execution.runs] == [
        f"run:{index:03d}:{name}" for index, name in enumerate(names, start=1)
    ]
    assert [request.raw_path.name for request in execution.runs] == [
        f"{index:03d}-{name}.dat" for index, name in enumerate(names, start=1)
    ]
    assert all(_WINDOWS_SAFE_NAME.match(request.raw_path.name) for request in execution.runs)

    document = json.loads(outcome.coverage_record_path.read_text())
    assert document["$schema"] == "booley.coverage-record/v1"
    assert document["tests"]["selected"] == ["reset", "wrap"]
    assert [(run["test"], run["test_run"]) for run in document["tests"]["runs"]] == [
        ("reset", "reset+soak@1"),
        ("reset", "reset+short@1"),
        ("wrap", "wrap@11"),
        ("wrap", "wrap@22"),
        ("wrap", "wrap@33"),
    ]
    assert [run["fingerprint"] for run in document["tests"]["runs"]] == [
        run.fingerprint for run in plan.test_runs
    ]
    # The merged result is the union: every run contributes its own hits.
    with open_coverage_sqlite_query(outcome.coverage_record_path) as query:
        first_point = query.points(limit=1).items[0].point
    assert dict(first_point.hits_by_run) == {
        f"run:{index:03d}:{name}": 2 for index, name in enumerate(names, start=1)
    }
    rows = coverage_mapping_document(outcome.detail)["tests"]
    assert [(row["name"], row["test_run"], row["variant"], row["seed"]) for row in rows] == [
        ("reset", "reset+soak@1", "soak", 1),
        ("reset", "reset+short@1", "short", 1),
        ("wrap", "wrap@11", None, 11),
        ("wrap", "wrap@22", None, 22),
        ("wrap", "wrap@33", None, 33),
    ]


def test_one_failing_run_fails_the_coverage_simulation_record(tmp_path, monkeypatch):
    context = _project(tmp_path, monkeypatch)
    plan = _target_plan(tmp_path, context, _runs(tmp_path, "reset", "reset+soak", "wrap"))

    outcome = run_target(plan, _FailingRun("reset+soak@1"))

    assert outcome.exit_code == 1
    simulation = coverage_mapping_document(outcome.detail)
    assert simulation["passed"] is False
    assert simulation["simulation"] == "fail"
    assert [(row["test_run"], row["passed"]) for row in simulation["tests"]] == [
        ("reset+short@1", True),
        ("reset+soak@1", False),
        ("wrap@1", True),
    ]


def test_a_selected_run_must_be_a_run_of_its_test():
    with pytest.raises(ValueError, match="not a run of selected Test"):
        SelectedCoverageRun("reset", build_test_run("wrap", seed=1))


def test_preflight_refuses_runs_of_an_unregistered_test(tmp_path, monkeypatch):
    context = _project(tmp_path, monkeypatch)
    runs = (build_test_run("ghost", seed=1),)

    prepared = prepare_coverage_invocation(
        CoverageInvocationRequest(("sim_0",), test_runs={"sim_0": runs}), context
    )

    assert prepared.plan is None
    assert [finding.code for finding in prepared.findings] == ["COV_SUITE_INVALID"]
    assert prepared.findings[0].message.endswith("does not register for the Target: ghost")


def test_preflight_names_the_tests_when_the_registry_is_emptied(tmp_path, monkeypatch):
    context = replace(_project(tmp_path, monkeypatch), test_names={})
    runs = _runs(tmp_path, "reset")

    prepared = prepare_coverage_invocation(
        CoverageInvocationRequest(("sim_0",), test_runs={"sim_0": runs}), context
    )

    assert prepared.plan is None
    assert prepared.findings[0].message.endswith("does not register for the Target: reset")


def test_flow_records_every_test_run_in_one_coverage_aggregate(tmp_path, monkeypatch):
    _project(tmp_path, monkeypatch)
    execution = NativeExecution()

    result = _coverage(tmp_path, execution, test=("reset+short", "reset+soak", "wrap@x3"))

    assert result.exit_code == 0, result.outcome
    sim_json = next((tmp_path / "reports").rglob("sim_0/simulation.json"))
    checkpoint = json.loads(sim_json.read_text())["checkpoint"]
    work_items = checkpoint["work_items"]
    states = checkpoint["work_item_states"]
    assert [w["kind"] for w in work_items] == ["coverage_test_run"] * 5 + ["coverage_merge"]
    assert [w["selection"]["names"] for w in work_items[:-1]] == [
        ["reset"],
        ["reset"],
        ["wrap"],
        ["wrap"],
        ["wrap"],
    ]
    assert work_items[-1]["selection"]["names"] == []
    recorded = [run["name"] for w in work_items[:-1] for run in w["test_runs"]]
    assert recorded[:2] == ["reset+short@1", "reset+soak@1"]
    assert len(recorded) == len(set(recorded)) == 5
    assert all(name.startswith("wrap@") for name in recorded[2:])
    # Each simulator process is one recorded Test Run, in the recorded order.
    assert [request.test.run_name for request in execution.runs] == recorded
    simulation_record = result.outcome.detail["records"]["sim_0"]
    assert [s["result"]["observations"][0]["test_run"] for s in states[:-1]] == recorded
    assert [row["name"] for row in simulation_record["test_runs"]] == recorded
    assert [(row["variant"], row["grade"]) for row in simulation_record["test_runs"][:2]] == [
        ("short", "pass"),
        ("soak", "pass"),
    ]
    for name in recorded:
        assert name in result.outcome.report_text
    nested = json.loads(
        next((tmp_path / "reports").rglob("coverage-record/coverage.json")).read_text()
    )
    assert [run["test_run"] for run in nested["tests"]["runs"]] == recorded


@pytest.mark.parametrize("tests", [(), ("gap",), ("gap@1",)])
def test_default_coverage_runs_keep_recording_evidence(tmp_path, monkeypatch, tests):
    _prepare_sim_custom_project(tmp_path, monkeypatch)
    result = _coverage(tmp_path, _SplitMetricsExecution(), target="sim_custom", test=tests or None)

    assert "diagnostic_test_runs" not in result.outcome.detail
    assert list((tmp_path / "reports").rglob("simulation.json"))


def test_flow_fails_when_one_of_several_runs_of_a_test_fails(tmp_path, monkeypatch):
    _project(tmp_path, monkeypatch)

    result = _coverage(tmp_path, _FailingRun("reset+soak@1"), test=("reset", "reset+soak"))

    assert result.exit_code == 1, result.outcome
    rows = result.outcome.detail["records"]["sim_0"]["test_runs"]
    assert [(row["name"], row["grade"]) for row in rows] == [
        ("reset+short@1", "pass"),
        ("reset+soak@1", "fail"),
    ]
    assert "booley flow sim --target sim_0 --test=reset+soak@1 --coverage" in (
        result.outcome.report_text
    )


def test_coverage_refuses_more_test_runs_than_one_request_allows(tmp_path, monkeypatch):
    _project(tmp_path, monkeypatch)
    execution = NativeExecution()

    result = _coverage(tmp_path, execution, test=("wrap@x1000", "reset"))

    assert result.exit_code != 0
    assert f"more than {MAX_TEST_RUNS_PER_REQUEST} Test Runs" in result.outcome.report_text
    assert execution.runs == []


_MULTI_RUN = ("reset+short", "reset+soak", "wrap@x3")


class _InterruptedAfterFirstRun(NativeExecution):
    """The simulator process dies while the second Test Run is running."""

    def run(self, request):
        if self.runs:
            raise KeyboardInterrupt("simulated process interruption")
        return super().run(request)


def _resumable_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The multi-Variant Project at one fixed revision, as resume requires."""
    _pin_revision(monkeypatch, "c" * 40)
    _project(tmp_path, monkeypatch)


def _recorded_runs(sim_json: Path) -> list[dict]:
    items = json.loads(sim_json.read_bytes())["checkpoint"]["work_items"]
    return [run for item in items for run in item["test_runs"]]


def _forbid_resolution(monkeypatch: pytest.MonkeyPatch) -> None:
    """A resumed record must never resolve or draw Test Runs again."""

    def refuse(*_args, **_kwargs):
        raise AssertionError("a resumed record resolved its Test Runs again")

    # A deterministic re-resolution gives the same Test Runs; only this patch shows resume never resolves again.
    monkeypatch.setattr(SimulateFlow, "_resolve_test_runs", refuse)
    monkeypatch.setattr("booley.flows.test_runs.secrets.SystemRandom", refuse)


@pytest.mark.parametrize(
    "interruption",
    [
        pytest.param("collection", id="aggregate-collection"),
        pytest.param("publication", id="aggregate-publication"),
    ],
)
def test_interrupted_multi_run_coverage_names_its_frozen_test_runs_for_the_new_run(
    tmp_path, monkeypatch, interruption
):
    """A pre-cutover coverage_aggregate record is refused without losing its frozen seeds.

    The refusal's command names the frozen Test Runs, so the new run repeats
    the drawn seeds instead of drawing three others.
    """
    from tests.flows.sim.simulation_record_test_support import (
        rewrite_as_pre_cutover_coverage_aggregate,
    )

    _resumable_project(tmp_path, monkeypatch)
    reports = tmp_path / "reports"

    def crash(boundary):
        if boundary == "before:coverage_reference":
            raise OSError("injected crash before:coverage_reference")

    if interruption == "collection":
        execution = _InterruptedAfterFirstRun()
        with pytest.raises(KeyboardInterrupt):
            _coverage(tmp_path, execution, test=_MULTI_RUN)
        assert len(execution.runs) == 1
    else:
        execution = NativeExecution()
        crashed = _coverage(tmp_path, execution, checkpoint=crash, test=_MULTI_RUN)
        assert crashed.exit_code == 2 and len(execution.runs) == 5
    sim_json = reports / "sim/1/targets/sim_0/simulation.json"
    rewrite_as_pre_cutover_coverage_aggregate(
        sim_json,
        checkout_root=tmp_path,
        state="interrupted" if interruption == "collection" else "completed",
    )
    frozen = sim_json.read_bytes()
    names = [run["name"] for run in _recorded_runs(sim_json)]
    kinds = {item["kind"] for item in json.loads(frozen)["checkpoint"]["work_items"]}
    assert kinds == {"coverage_aggregate"}
    assert names[:2] == ["reset+short@1", "reset+soak@1"] and len(set(names)) == 5
    _forbid_resolution(monkeypatch)

    refused = _coverage(tmp_path, resume_from=sim_json)

    assert refused.exit_code == 2, refused.outcome.report_text
    assert sim_json.read_bytes() == frozen
    command = next(
        line.strip()
        for line in refused.outcome.report_text.splitlines()
        if line.strip().startswith("booley flow sim")
    )
    assert command == (
        "booley flow sim --target sim_0 "
        + " ".join(f"--test={name}" for name in names)
        + f" --coverage --report-dir {shlex.quote(str(reports))}"
    )
    # The named command resolves to exactly the frozen Test Runs: nothing is drawn.
    replayed = load_target_test_plan(
        tmp_path, "sim_0", identity="sim_0", adapter="verilator"
    ).resolve(names, draw=lambda *_args, **_kwargs: pytest.fail("a seed was drawn again"))
    assert json.dumps([test_run_document(run) for run in replayed], sort_keys=True) == (
        json.dumps(_recorded_runs(sim_json), sort_keys=True)
    )


_LONG_BUILD_OUTPUT = "x" * 700 + "   \n" + "y" * 996


class _SecondRunCase(NativeExecution):
    """The build, or the second Test Run, behaves as *case* says; everything else passes."""

    def __init__(self, case: str) -> None:
        super().__init__(missing=case == "missing-native", cycles=7)
        self.case = case

    def build(self, request):
        if self.case == "build-failure":
            return SimulationBuildResult(False, "rtl/counter.sv:1: syntax error")
        if self.case == "build-failure-long":
            return SimulationBuildResult(False, _LONG_BUILD_OUTPUT)
        if self.case == "build-failure-empty":
            return SimulationBuildResult(False, "")
        return super().build(request)

    def run(self, request):
        result = super().run(request)
        if len(self.runs) != 2:
            return result
        if self.case == "failing-run":
            return SimulationRunResult("fail", "scoreboard mismatch", cycles=3)
        if self.case == "missing-input":
            return SimulationRunResult(
                "fail",
                "Cannot open memory.hex",
                termination="fatal_init",
                failure_kind="missing_input",
            )
        if self.case == "infrastructure-abort":
            return SimulationRunResult("inconclusive", "simulator lost", infrastructure_error=True)
        if self.case == "launch-oserror":
            raise OSError("simulator could not be launched")
        return result


def _strip_run_provenance(runs):
    return tuple(
        replace(
            run,
            attributes={
                k: v
                for k, v in run.attributes.items()
                if k not in {"producer_invocation_id", "attempt_id"}
            },
        )
        for run in runs
    )


def _published(
    root: Path, result, execution: NativeExecution, *, expect_record: bool = True
) -> dict[str, object]:
    """What a coverage run publishes, without its record and attempt identities."""
    if expect_record:
        nested = next((root / "reports").rglob("coverage-record/coverage.json"))
        with open_coverage_sqlite_query(nested):
            pass
    return {
        "exit_code": result.exit_code,
        "processes": [request.test.run_name for request in execution.runs],
    }


@pytest.mark.parametrize(
    "case",
    [
        "pass",
        "failing-run",
        "missing-input",
        "infrastructure-abort",
        "launch-oserror",
        "build-failure",
        "build-failure-long",
        "build-failure-empty",
        "missing-native",
    ],
)
def test_flagged_coverage_publishes_what_the_aggregate_publishes(tmp_path, monkeypatch, case):
    root = tmp_path / "coverage"
    root.mkdir()
    _project(root, monkeypatch)
    execution = _SecondRunCase(case)
    result = _coverage(root, execution, test=("reset+short", "reset+soak", "wrap@5"))
    aborts = case in {"infrastructure-abort", "launch-oserror"}
    expect_record = not aborts
    published = _published(root, result, execution, expect_record=expect_record)
    checkpoint = json.loads(next((root / "reports").rglob("simulation.json")).read_text())[
        "checkpoint"
    ]
    assert [item["kind"] for item in checkpoint["work_items"]] == [
        "coverage_test_run",
        "coverage_test_run",
        "coverage_test_run",
        "coverage_merge",
    ]
    if aborts:
        assert list((root / "reports").rglob("coverage-record/coverage.json")) == []
        if case == "launch-oserror":
            assert "simulator could not be launched" in result.outcome.report_text
        assert _checkpoint_states(next((root / "reports").rglob("simulation.json"))) == [
            "complete",
            "interrupted",
            "pending",
            "pending",
        ]
        assert published["exit_code"] == 2
        assert published["processes"] == ["reset+short@1", "reset+soak@1"]
    elif case == "pass":
        assert published["exit_code"] == 0
        assert published["processes"] == ["reset+short@1", "reset+soak@1", "wrap@5"]
    elif case == "failing-run":
        assert published["exit_code"] == 1
        assert published["processes"] == ["reset+short@1", "reset+soak@1", "wrap@5"]
    elif case.startswith("build-failure"):
        assert published["exit_code"] == 2
        assert published["processes"] == []
    else:
        assert published["exit_code"] == 2
        assert published["processes"] == ["reset+short@1", "reset+soak@1", "wrap@5"]


class _StopAfterRuns(NativeExecution):
    """Stop with KeyboardInterrupt after *limit* completed runs (or before build when limit < 0)."""

    def __init__(self, limit: int, *, missing: bool = False) -> None:
        super().__init__(missing=missing, cycles=7)
        self._limit = limit

    def build(self, request):
        if self._limit < 0:
            raise KeyboardInterrupt("interrupted before build")
        return super().build(request)

    def run(self, request):
        if len(self.runs) >= self._limit:
            raise KeyboardInterrupt("interrupted before next Test Run")
        return super().run(request)


def _checkpoint_states(sim_json: Path) -> list[str]:
    from booley.flows.sim.record import recover_simulation_checkpoint

    return [item.state for item in recover_simulation_checkpoint(sim_json).items]


def _sim_json(root: Path, inv: int = 1) -> Path:
    return root / f"reports/sim/{inv}/targets/sim_0/simulation.json"


def _setup_flagged_project(root: Path, monkeypatch) -> None:
    root.mkdir(parents=True, exist_ok=True)
    _resumable_project(root, monkeypatch)


def _assert_single_coverage_record(
    sim_json: Path,
) -> tuple[CoverageRecordMetadata, tuple[CoveragePoint, ...]]:
    from booley.flows.sim.coverage_reference import open_coverage_record_reference_query
    from booley.flows.sim.coverage_reference_owner import authenticate_coverage_record_owner

    ref_path = sim_json.parent / "coverage.json"
    with open_coverage_record_reference_query(ref_path) as resolved:
        authenticate_coverage_record_owner(resolved)
        points = tuple(item.point for item in resolved.query.points(limit=100).items)
        return resolved.query.metadata, points


def _assert_zero_committed_and_merge_only_resumes(tmp_path, monkeypatch) -> None:
    # (a) Interrupt before any Test Run or ready build committed -> builds in inv 2, reused in inv 3.
    zero_root = tmp_path / "zero-committed"
    _setup_flagged_project(zero_root, monkeypatch)
    with pytest.raises(KeyboardInterrupt):
        _coverage(zero_root, _StopAfterRuns(-1), test=("reset", "wrap"))
    zero_json = _sim_json(zero_root)
    inv2_exec = _StopAfterRuns(1)
    with pytest.raises(KeyboardInterrupt):
        _coverage(zero_root, inv2_exec, resume_from=zero_json)
    assert inv2_exec.builds == 1 and len(inv2_exec.runs) == 1
    inv3_exec = NativeExecution(cycles=7)
    inv3 = _coverage(zero_root, inv3_exec, resume_from=zero_json)
    assert inv3.exit_code == 0 and inv3_exec.builds == 0 and len(inv3_exec.runs) == 1

    # (b) Merge-only resume when all Test Runs finished before coverage_merge started.
    merge_root = tmp_path / "merge-only"
    _setup_flagged_project(merge_root, monkeypatch)

    def stop_before_merge(boundary):
        if boundary == "before:simulation_attempt" and _checkpoint_states(
            _sim_json(merge_root)
        ) == ["complete", "complete", "pending"]:
            raise KeyboardInterrupt("stop before merge")

    with pytest.raises(KeyboardInterrupt):
        _coverage(
            merge_root,
            NativeExecution(cycles=7),
            checkpoint=stop_before_merge,
            test=("reset", "wrap"),
        )
    merge_exec = NativeExecution(cycles=7)
    merged = _coverage(merge_root, merge_exec, resume_from=_sim_json(merge_root))
    assert merged.exit_code == 0 and merge_exec.builds == 0 and merge_exec.runs == []


def _assert_design_failure_merge_only_resume(tmp_path, monkeypatch) -> None:
    for label, output in (("long", _LONG_BUILD_OUTPUT), ("empty", "")):
        df_root = tmp_path / f"df-{label}"
        _setup_flagged_project(df_root, monkeypatch)

        class _DesignFail(NativeExecution):
            def build(self, _req, _out=output):
                self.builds += 1
                return SimulationBuildResult(False, _out)

        def stop_df_merge(boundary, _root=df_root):
            if boundary == "before:simulation_attempt" and _checkpoint_states(
                _sim_json(_root)
            ) == ["complete", "complete", "pending"]:
                raise KeyboardInterrupt("stop before design-failure merge")

        with pytest.raises(KeyboardInterrupt):
            _coverage(df_root, _DesignFail(), checkpoint=stop_df_merge, test=("reset", "wrap"))
        df_resume_exec = NativeExecution()
        df_resumed = _coverage(df_root, df_resume_exec, resume_from=_sim_json(df_root))
        assert df_resumed.exit_code == 2 and df_resume_exec.builds == 0
        with open_coverage_sqlite_query(
            next((df_root / "reports").rglob("coverage-record/coverage.json"))
        ) as query:
            df_meta = query.metadata
        assert df_meta.findings[0].code == "COV_COVERAGE_BUILD_FAILED"
        assert df_meta.findings[0].message == (
            "Verilator rejected or could not build the coverage-instrumented model. "
            + output.strip()[-1000:]
        )


def _assert_artifacts_are_linked(root: Path, meta: CoverageRecordMetadata) -> None:
    """Each published artifact exists, matches its digest, and shares its Test Run file."""
    record_root = next((root / "reports").rglob("coverage-record/coverage.json")).parent
    assert meta.artifacts
    for artifact in meta.artifacts:
        published = record_root / artifact.path
        assert "sha256:" + hashlib.sha256(published.read_bytes()).hexdigest() == artifact.sha256
        assert published.stat().st_nlink >= 2


def test_flagged_coverage_resume_runs_missing_test_runs_and_matches_uninterrupted(
    tmp_path, monkeypatch
):
    from booley.flows.sim.coverage_policy import coverage_metrics

    resumed_root = tmp_path / "resumed"
    _setup_flagged_project(resumed_root, monkeypatch)
    first_exec = _StopAfterRuns(2)
    with pytest.raises(KeyboardInterrupt):
        _coverage(resumed_root, first_exec, test=_MULTI_RUN)
    sim_json = _sim_json(resumed_root)
    names = [run["name"] for run in _recorded_runs(sim_json)]
    assert len(names) == 5 and len(first_exec.runs) == 2 and first_exec.builds == 1

    frozen = sim_json.read_bytes()
    dry_exec = NativeExecution(cycles=7)
    dry = _coverage(resumed_root, dry_exec, resume_from=sim_json, dry_run=True)
    assert dry.exit_code == 0, dry.outcome.report_text
    assert dry_exec.builds == 0 and dry_exec.runs == [] and sim_json.read_bytes() == frozen
    assert all(name in dry.outcome.report_text for name in names[2:])

    _forbid_resolution(monkeypatch)
    resume_exec = NativeExecution(cycles=7)
    resumed = _coverage(resumed_root, resume_exec, resume_from=sim_json)
    assert resumed.exit_code == 0, resumed.outcome.report_text
    assert resume_exec.builds == 0 and [r.test.run_name for r in resume_exec.runs] == names[2:]
    assert resume_exec.bound_generations == [FAKE_GENERATION]

    monkeypatch.undo()
    plain_root = tmp_path / "uninterrupted"
    _setup_flagged_project(plain_root, monkeypatch)
    plain = _coverage(plain_root, NativeExecution(cycles=7), test=tuple(names))
    assert plain.exit_code == 0, plain.outcome.report_text

    resumed_meta, resumed_points = _assert_single_coverage_record(sim_json)
    _assert_artifacts_are_linked(resumed_root, resumed_meta)
    plain_record = next((plain_root / "reports").rglob("coverage-record/coverage.json"))
    with open_coverage_sqlite_query(plain_record) as query:
        plain_meta = query.metadata
        plain_points = tuple(item.point for item in query.points(limit=100).items)
    _assert_artifacts_are_linked(plain_root, plain_meta)
    assert (
        _strip_run_provenance(resumed_meta.runs),
        resumed_points,
        resumed_meta.rollups,
        coverage_metrics(resumed_meta),
        resumed_meta.collection,
        resumed_meta.evaluation,
    ) == (
        _strip_run_provenance(plain_meta.runs),
        plain_points,
        plain_meta.rollups,
        coverage_metrics(plain_meta),
        plain_meta.collection,
        plain_meta.evaluation,
    )

    cp = json.loads(sim_json.read_text(encoding="utf-8"))["checkpoint"]
    expected_prov = [
        (s["result"]["producer_invocation_id"], s["result"]["attempt_id"])
        for item, s in zip(cp["work_items"], cp["work_item_states"], strict=True)
        if item["kind"] == "coverage_test_run"
    ]
    actual_prov = [
        (run.attributes["producer_invocation_id"], run.attributes["attempt_id"])
        for run in resumed_meta.runs
    ]
    assert actual_prov == expected_prov and [p[0] for p in actual_prov] == [1, 1, 2, 2, 2]

    _assert_zero_committed_and_merge_only_resumes(tmp_path, monkeypatch)
    _assert_design_failure_merge_only_resume(tmp_path, monkeypatch)


def _mutate_resumed_build_for_scenario(
    sim_json: Path, scenario: str, resumed: NativeExecution
) -> None:
    import uuid

    from booley.core.directories import safe_rmtree

    record_root = sim_json.parent / "record"
    build_dir = next((record_root / "build-variants").rglob("build-result.json")).parent
    if scenario in {"tampered-generation", "dry-run-tampered-generation"}:
        resumed.executable.write_bytes(b"tampered simulator")
    elif scenario in {"missing-generation", "dry-run-missing-generation"}:
        safe_rmtree(resumed.build_root)
    elif scenario == "rekeyed-generation":
        resumed.generation["build_identity_key"] = "cd" * 32
    elif scenario in {"no-generation-ready", "dry-run-no-generation"}:
        br_path = build_dir / "build-result.json"
        br_doc = json.loads(br_path.read_text(encoding="utf-8"))
        del br_doc["build_generation"]
        br_path.chmod(0o600)
        br_path.write_text(json.dumps(br_doc), encoding="utf-8")
    elif scenario == "no-generation-kept":
        cp_doc = json.loads(sim_json.read_text(encoding="utf-8"))
        for state in cp_doc["checkpoint"]["work_item_states"]:
            if state["state"] == "complete":
                del state["result"]["build_generation"]
        sim_json.write_text(json.dumps(cp_doc), encoding="utf-8")
    elif scenario in {"missing-bundle-ready", "missing-bundle-blocked"}:
        safe_rmtree(build_dir)
    elif scenario == "bundle-id-mismatch":
        cp_doc = json.loads(sim_json.read_text(encoding="utf-8"))
        cp_doc["checkpoint"]["work_item_states"][0]["result"]["bundle_id"] = str(uuid.uuid4())
        sim_json.write_text(json.dumps(cp_doc), encoding="utf-8")
    elif scenario == "edited-bundle-manifest":
        manifest = build_dir / "evidence" / "bundle.json"
        manifest.chmod(0o600)
        manifest.write_bytes(manifest.read_bytes() + b" ")
    elif scenario == "missing-build-execution":
        br_path = build_dir / "build-result.json"
        br_doc = json.loads(br_path.read_text(encoding="utf-8"))
        br_doc["evidence"] = []
        br_path.chmod(0o600)
        br_path.write_text(json.dumps(br_doc), encoding="utf-8")


@pytest.mark.parametrize("edited", ["rtl/counter.sv", "counter.core"], ids=["rtl", "core"])
def test_flagged_coverage_resume_refuses_sources_changed_since_its_build(
    tmp_path, monkeypatch, edited
):
    _setup_flagged_project(tmp_path, monkeypatch)
    with pytest.raises(KeyboardInterrupt):
        _coverage(tmp_path, _StopAfterRuns(1), test=("reset", "wrap"))
    sim_json = _sim_json(tmp_path)
    mark = b"# edited\n" if edited.endswith(".core") else b"// edited\n"
    (tmp_path / edited).write_bytes((tmp_path / edited).read_bytes() + mark)
    frozen = sim_json.read_bytes()

    execution = NativeExecution()
    resumed = _coverage(tmp_path, execution, resume_from=sim_json)

    assert resumed.exit_code == 2, resumed.outcome.report_text
    assert "Target recipe" in resumed.outcome.report_text
    assert "booley flow sim --target sim_0" in resumed.outcome.report_text
    assert execution.builds == 0 and execution.runs == []
    assert sim_json.read_bytes() == frozen
    assert not list((tmp_path / "reports").rglob("coverage-record/coverage.json"))


@pytest.mark.parametrize(
    ("scenario", "expected_error"),
    [
        ("tampered-generation", "pinned build artifact changed"),
        ("missing-generation", "is missing"),
        ("rekeyed-generation", "has a different build identity key"),
        ("no-generation-ready", "records no build generation"),
        ("no-generation-kept", "Test Run results record no build generation"),
        ("edited-bundle-manifest", "bundle manifest changed"),
        ("missing-bundle-ready", "original instrumented Simulator Bundle is missing"),
        ("missing-bundle-blocked", "original instrumented Simulator Bundle is missing"),
        ("bundle-id-mismatch", "disagrees with kept Test Run results"),
        ("missing-build-execution", "simulation_build_execution evidence"),
        ("dry-run-tampered-generation", "pinned build artifact changed"),
        ("dry-run-missing-generation", "is missing"),
        ("dry-run-no-generation", "records no build generation"),
    ],
    ids=[
        "tampered-generation",
        "missing-generation",
        "rekeyed-generation",
        "no-generation-ready",
        "no-generation-kept",
        "edited-bundle-manifest",
        "missing-bundle-ready",
        "missing-bundle-blocked",
        "bundle-id-mismatch",
        "missing-build-execution",
        "dry-run-tampered-generation",
        "dry-run-missing-generation",
        "dry-run-no-generation",
    ],
)
def test_flagged_coverage_resume_refuses_unverified_or_missing_original_build(
    tmp_path, monkeypatch, scenario, expected_error
):
    _setup_flagged_project(tmp_path, monkeypatch)
    if scenario == "missing-bundle-blocked":

        class _FailBuild(NativeExecution):
            def build(self, _req):
                self.builds += 1
                return SimulationBuildResult(False, "rtl/counter.sv:1: syntax error")

        def stop_after_first(boundary):
            if boundary == "before:simulation_attempt" and _checkpoint_states(
                _sim_json(tmp_path)
            ) == ["complete", "pending", "pending"]:
                raise KeyboardInterrupt("stop after first blocked item")

        with pytest.raises(KeyboardInterrupt):
            _coverage(
                tmp_path, _FailBuild(), checkpoint=stop_after_first, test=("reset+short", "wrap@5")
            )
    else:
        with pytest.raises(KeyboardInterrupt):
            _coverage(tmp_path, _StopAfterRuns(1), test=("reset+short", "wrap@5"))

    sim_json = _sim_json(tmp_path)
    exec_obj = NativeExecution()
    _mutate_resumed_build_for_scenario(sim_json, scenario, exec_obj)
    record_root = sim_json.parent / "record"
    frozen = sim_json.read_bytes()
    attempts_before = sorted((record_root / "work-items").rglob("attempts/*"))
    resumed = _coverage(
        tmp_path, exec_obj, resume_from=sim_json, dry_run=scenario.startswith("dry-run")
    )
    assert resumed.exit_code == 2 and expected_error in resumed.outcome.report_text
    assert "booley flow sim --target sim_0" in resumed.outcome.report_text
    assert "--test=reset+short@" in resumed.outcome.report_text
    assert "--test=wrap@5" in resumed.outcome.report_text
    assert "--coverage" in resumed.outcome.report_text
    assert exec_obj.builds == 0 and exec_obj.runs == [] and sim_json.read_bytes() == frozen
    assert sorted((record_root / "work-items").rglob("attempts/*")) == attempts_before

    if scenario == "missing-build-execution":
        dry = _coverage(tmp_path, exec_obj, resume_from=sim_json, dry_run=True)
        assert dry.exit_code == 2 and expected_error in dry.outcome.report_text
        assert "booley flow sim --target sim_0" in dry.outcome.report_text
        assert "--test=reset+short@" in dry.outcome.report_text
        assert "--test=wrap@5" in dry.outcome.report_text


@pytest.mark.parametrize(
    ("case", "expected_exit"), [("fail", 1), ("missing-input", 2), ("missing-native", 2)]
)
def test_flagged_coverage_resume_keeps_committed_failed_test_run(
    tmp_path, monkeypatch, case, expected_exit
):
    _setup_flagged_project(tmp_path, monkeypatch)

    class _FailSecondThenInterrupt(NativeExecution):
        def __init__(self) -> None:
            super().__init__(missing=case == "missing-native", cycles=7)

        def run(self, request):
            if len(self.runs) == 2:
                raise KeyboardInterrupt("stop after second Test Run committed")
            result = super().run(request)
            if len(self.runs) == 2:
                if case == "fail":
                    return SimulationRunResult("fail", "scoreboard mismatch", cycles=3)
                if case == "missing-input":
                    return SimulationRunResult(
                        "fail",
                        "Cannot open memory.hex",
                        termination="fatal_init",
                        failure_kind="missing_input",
                    )
            return result

    first = _FailSecondThenInterrupt()
    with pytest.raises(KeyboardInterrupt):
        _coverage(tmp_path, first, test=("reset+short", "reset+soak", "wrap@5"))
    assert len(first.runs) == 2

    resume_exec = NativeExecution(missing=case == "missing-native", cycles=7)
    resumed = _coverage(tmp_path, resume_exec, resume_from=_sim_json(tmp_path))
    assert resumed.exit_code == expected_exit, resumed.outcome.report_text
    assert resume_exec.builds == 0
    assert [r.test.run_name for r in resume_exec.runs] == ["wrap@5"]


def test_flagged_coverage_resume_after_infrastructure_abort_runs_missing_test_runs(
    tmp_path, monkeypatch
):
    from booley.flows.sim.verilator_coverage import VerilatorCollectorIdentity

    # (1) Test Run 2 infrastructure abort -> inv 1 reports full projection, leaves 2+3 unfinished.
    run_root = tmp_path / "run-abort"
    _setup_flagged_project(run_root, monkeypatch)
    first = _SecondRunCase("infrastructure-abort")
    inv1 = _coverage(run_root, first, test=("reset+short", "reset+soak", "wrap@5"))
    assert inv1.exit_code == 2
    target = inv1.outcome.detail["targets"]["sim_0"]
    assert target["collection"] == "infrastructure_error"
    assert target["simulation"] == "inconclusive"
    assert len(target["test_runs"]) == 3
    assert list((run_root / "reports").rglob("coverage-record/coverage.json")) == []
    assert _checkpoint_states(_sim_json(run_root)) == [
        "complete",
        "interrupted",
        "pending",
        "pending",
    ]
    resumed_exec = NativeExecution(cycles=7)
    resumed = _coverage(run_root, resumed_exec, resume_from=_sim_json(run_root))
    assert resumed.exit_code == 0, resumed.outcome.report_text
    assert resumed_exec.builds == 0
    assert [r.test.run_name for r in resumed_exec.runs] == ["reset+soak@1", "wrap@5"]

    # (2) Build infrastructure_error -> zero committed results and zero settled builds; resume builds once.
    build_root = tmp_path / "build-abort"
    _setup_flagged_project(build_root, monkeypatch)

    class _BuildInfra(NativeExecution):
        def build(self, _req):
            self.builds += 1
            return SimulationBuildResult(
                False, "verilator transport lost", infrastructure_error=True
            )

    inv_b = _coverage(build_root, _BuildInfra(), test=("reset+short", "reset+soak", "wrap@5"))
    assert inv_b.exit_code == 2
    tb = inv_b.outcome.detail["targets"]["sim_0"]
    assert tb["collection"] == "infrastructure_error" and tb["evaluation"] == "not_requested"
    assert len(tb["test_runs"]) == 3
    assert _checkpoint_states(_sim_json(build_root)) == [
        "interrupted",
        "pending",
        "pending",
        "pending",
    ]
    b_res_exec = NativeExecution(cycles=7)
    b_res = _coverage(build_root, b_res_exec, resume_from=_sim_json(build_root))
    assert b_res.exit_code == 0 and b_res_exec.builds == 1 and len(b_res_exec.runs) == 3

    # (3) Unpinned Verilator -> zero ready bundles published; resume with pinned Verilator builds once.
    unpinned_root = tmp_path / "unpinned"
    _setup_flagged_project(unpinned_root, monkeypatch)

    class _Unpinned(NativeExecution):
        def build(self, _req):
            self.builds += 1
            return SimulationBuildResult(
                True, collector=VerilatorCollectorIdentity("v5.000", "0" * 40)
            )

    inv_u = _coverage(unpinned_root, _Unpinned(), test=("reset+short", "reset+soak", "wrap@5"))
    assert inv_u.exit_code == 2
    tu = inv_u.outcome.detail["targets"]["sim_0"]
    assert tu["collection"] == "infrastructure_error" and len(tu["test_runs"]) == 3
    assert list((unpinned_root / "reports").rglob("evidence/bundle.json")) == []
    u_res_exec = NativeExecution(cycles=7)
    u_res = _coverage(unpinned_root, u_res_exec, resume_from=_sim_json(unpinned_root))
    assert u_res.exit_code == 0 and u_res_exec.builds == 1 and len(u_res_exec.runs) == 3


def test_coverage_resume_flag_and_record_kind_gate(tmp_path, monkeypatch):
    from tests.flows.sim.simulation_record_test_support import (
        rewrite_as_pre_cutover_coverage_aggregate,
    )

    # (1) Pre-cutover single-work-item (coverage_aggregate) record is refused.
    agg_root = tmp_path / "agg"
    agg_root.mkdir()
    _resumable_project(agg_root, monkeypatch)
    with pytest.raises(KeyboardInterrupt):
        _coverage(agg_root, _StopAfterRuns(1), test=("reset", "wrap"))
    agg_json = _sim_json(agg_root)
    rewrite_as_pre_cutover_coverage_aggregate(
        agg_json, checkout_root=agg_root, state="interrupted"
    )
    refused = _coverage(agg_root, resume_from=agg_json)
    assert refused.exit_code == 2
    assert "one whole-Target coverage work item" in refused.outcome.report_text
    assert "start a new run" in refused.outcome.report_text

    # (2) Per-Test-Run record with interrupted coverage_merge resumes with no flag.
    merge_int_root = tmp_path / "merge-interrupted"
    _setup_flagged_project(merge_int_root, monkeypatch)

    def crash_merge(boundary):
        if boundary == "before:coverage_record":
            raise KeyboardInterrupt("interrupted during merge")

    with pytest.raises(KeyboardInterrupt):
        _coverage(
            merge_int_root, NativeExecution(), checkpoint=crash_merge, test=("reset", "wrap")
        )
    merge_int_json = _sim_json(merge_int_root)
    merge_res_exec = NativeExecution()
    resumed_merge = _coverage(merge_int_root, merge_res_exec, resume_from=merge_int_json)
    assert resumed_merge.exit_code == 0, resumed_merge.outcome.report_text
    assert merge_res_exec.builds == 0 and merge_res_exec.runs == []

    # (3) Per-Test-Run record with pending coverage_merge resumes with no flag.
    pending_root = tmp_path / "merge-pending"
    _setup_flagged_project(pending_root, monkeypatch)
    with pytest.raises(KeyboardInterrupt):
        _coverage(pending_root, _StopAfterRuns(1), test=("reset", "wrap"))
    resumed = _coverage(pending_root, NativeExecution(), resume_from=_sim_json(pending_root))
    assert resumed.exit_code == 0, resumed.outcome.report_text


def test_flagged_coverage_resume_collector_unavailable_preserves_pending_merge(
    tmp_path, monkeypatch
):
    from booley.flows.sim.verilator_coverage import VerilatorCollectorIdentity

    _setup_flagged_project(tmp_path, monkeypatch)

    def stop_before_merge(boundary):
        if boundary == "before:simulation_attempt" and _checkpoint_states(_sim_json(tmp_path)) == [
            "complete",
            "complete",
            "pending",
        ]:
            raise KeyboardInterrupt("stop before merge")

    with pytest.raises(KeyboardInterrupt):
        _coverage(
            tmp_path,
            NativeExecution(cycles=7),
            checkpoint=stop_before_merge,
            test=("reset", "wrap"),
        )
    sim_json = _sim_json(tmp_path)
    attempts_before = sorted((sim_json.parent / "record" / "work-items").rglob("attempts/*"))

    class _UnpinnedResume(NativeExecution):
        def check_collector_identity(self):
            return SimulationBuildResult(
                True, collector=VerilatorCollectorIdentity("v5.000", "0" * 40)
            )

    dry = _coverage(tmp_path, _UnpinnedResume(), resume_from=sim_json, dry_run=True)
    assert dry.exit_code == 2
    assert "Fix the Verilator environment and resume again" in dry.outcome.report_text
    assert "Start a new run instead" not in dry.outcome.report_text

    failed = _coverage(tmp_path, _UnpinnedResume(), resume_from=sim_json)
    assert failed.exit_code == 2
    assert "Fix the Verilator environment and resume again" in failed.outcome.report_text
    assert "Start a new run instead" not in failed.outcome.report_text
    assert _checkpoint_states(sim_json) == ["complete", "complete", "pending"]
    assert (
        sorted((sim_json.parent / "record" / "work-items").rglob("attempts/*")) == attempts_before
    )

    recovered_exec = NativeExecution(cycles=7)
    resumed = _coverage(tmp_path, recovered_exec, resume_from=sim_json)
    assert resumed.exit_code == 0, resumed.outcome.report_text
    assert recovered_exec.builds == 0 and recovered_exec.runs == []


def test_flagged_coverage_resume_bind_collector_race_preserves_kept_runs(tmp_path, monkeypatch):
    from booley.flows.sim.verilator_coverage import VerilatorCollectorIdentity

    _setup_flagged_project(tmp_path, monkeypatch)
    with pytest.raises(KeyboardInterrupt):
        _coverage(tmp_path, _StopAfterRuns(1), test=("reset", "wrap"))

    class _CollectorChangesAtBind(NativeExecution):
        def bind_pinned_generation(self, generation, launch_paths, build_execution, *, trace):
            super().bind_pinned_generation(generation, launch_paths, build_execution, trace=trace)
            return SimulationBuildResult(
                True, collector=VerilatorCollectorIdentity("v5.000", "0" * 40)
            )

    raced = _coverage(tmp_path, _CollectorChangesAtBind(), resume_from=_sim_json(tmp_path))
    assert raced.exit_code == 2
    target = raced.outcome.detail["targets"]["sim_0"]
    assert target["collection"] == "infrastructure_error"
    assert target["tests"][0]["verdict"] == "pass"
    assert target["tests"][1]["execution"] == "not_run"


def test_coverage_record_validates_run_provenance_boundary_types(tmp_path, monkeypatch):
    from booley.flows.sim.coverage_record import (
        CoverageRecordValidationError,
        DurableTargetIdentity,
        decode_manifest,
    )

    _setup_flagged_project(tmp_path, monkeypatch)
    result = _coverage(tmp_path, NativeExecution(cycles=7), test=("reset",))
    assert result.exit_code == 0
    record_path = next((tmp_path / "reports").rglob("coverage-record/coverage.json"))
    doc = json.loads(record_path.read_text(encoding="utf-8"))
    target_id = DurableTargetIdentity(doc["target"]["identity"])
    for bad_inv in (True, 0, -1, "1"):
        bad = json.loads(json.dumps(doc))
        bad["tests"]["runs"][0]["producer_invocation_id"] = bad_inv
        with pytest.raises(CoverageRecordValidationError) as exc_info:
            decode_manifest(bad, target_id)
        assert any(
            f.code == "COV_FIELD_TYPE" and f.pointer.endswith("/producer_invocation_id")
            for f in exc_info.value.findings
        ), f"expected COV_FIELD_TYPE for producer_invocation_id={bad_inv!r}"
    for bad_aid in ("", 123, None):
        bad = json.loads(json.dumps(doc))
        bad["tests"]["runs"][0]["attempt_id"] = bad_aid
        with pytest.raises(CoverageRecordValidationError) as exc_info:
            decode_manifest(bad, target_id)
        assert any(
            f.code == "COV_FIELD_TYPE" and f.pointer.endswith("/attempt_id")
            for f in exc_info.value.findings
        ), f"expected COV_FIELD_TYPE for attempt_id={bad_aid!r}"


def _coverage_record_comparable(record: tuple[CoverageRecordMetadata, tuple[CoveragePoint, ...]]):
    from booley.flows.sim.coverage_policy import coverage_metrics

    meta, points = record
    return (
        _strip_run_provenance(meta.runs),
        points,
        meta.rollups,
        coverage_metrics(meta),
        meta.collection,
        meta.evaluation,
        meta.findings,
        meta.normalization,
        meta.fingerprints,
    )


def _assert_partial_publication_rejected(sim_json: Path, point: str) -> Path:
    from booley.flows.sim.coverage_analysis_input import (
        CoverageAnalysisError,
        open_coverage_point_query,
    )
    from booley.flows.sim.coverage_reference import (
        CoverageRecordReferenceError,
        open_coverage_record_reference_query,
    )
    from booley.flows.sim.coverage_reference_owner import authenticate_coverage_record_owner

    public_cov = sim_json.parent / "coverage.json"
    assert json.loads(sim_json.read_text(encoding="utf-8"))["complete"] is False
    with pytest.raises(CoverageAnalysisError):
        open_coverage_point_query(public_cov)
    if point == "before:compatibility_projection":
        assert public_cov.is_file()
        with (
            pytest.raises(CoverageRecordReferenceError),
            open_coverage_record_reference_query(public_cov) as resolved,
        ):
            authenticate_coverage_record_owner(resolved)
    else:
        assert not public_cov.exists()
    return public_cov


def _interrupt_coverage_publication(
    resumed_root: Path, tests: tuple[str, ...], point: str
) -> None:
    from booley.flows.sim.coverage_sqlite import CoverageRecordStoreError

    orphan: dict[str, object] = {}
    hook = "after:coverage_sqlite" if point == "after:coverage_sqlite_orphan" else point

    def interrupt(boundary):
        if boundary != hook:
            return
        if point in {"after:coverage_sqlite", "after:coverage_sqlite_orphan"}:
            sq = next((resumed_root / "reports").rglob("coverage-record/coverage.sqlite"))
            with pytest.raises(CoverageRecordStoreError):
                open_coverage_sqlite_query(sq.parent / "coverage.json")
            if point == "after:coverage_sqlite_orphan":
                orphan["path"], orphan["bytes"] = sq, sq.read_bytes()
        raise KeyboardInterrupt(f"interrupted at {point}")

    interrupted = False
    try:
        _coverage(resumed_root, NativeExecution(cycles=7), checkpoint=interrupt, test=tests)
    except KeyboardInterrupt:
        interrupted = True
    assert interrupted, f"expected interruption at {point}"
    if point == "after:coverage_sqlite_orphan":
        orphan_path, orphan_bytes = orphan["path"], orphan["bytes"]
        assert isinstance(orphan_path, Path) and isinstance(orphan_bytes, bytes)
        orphan_path.write_bytes(orphan_bytes)
        with pytest.raises(CoverageRecordStoreError):
            open_coverage_sqlite_query(orphan_path.parent / "coverage.json")


@pytest.mark.parametrize(
    "point",
    [
        "before:coverage_record",
        "after:coverage_sqlite_staged",
        "after:coverage_sqlite",
        "after:coverage_sqlite_orphan",
        "after:coverage_record",
        "before:coverage_reference",
        "before:compatibility_projection",
    ],
)
def test_flagged_coverage_merge_resume_recovers_every_publication_point(
    tmp_path, monkeypatch, point
):
    from booley.flows.sim.coverage_analysis_input import open_coverage_point_query

    resumed_root, tests = tmp_path / "resumed", ("reset+short", "reset+soak", "wrap@5")
    _setup_flagged_project(resumed_root, monkeypatch)
    _interrupt_coverage_publication(resumed_root, tests, point)

    sim_json = _sim_json(resumed_root)
    public_cov = _assert_partial_publication_rejected(sim_json, point)

    _forbid_resolution(monkeypatch)
    resume_exec = NativeExecution(cycles=7)
    resumed = _coverage(resumed_root, resume_exec, resume_from=sim_json)
    assert resumed.exit_code == 0, resumed.outcome.report_text
    assert resume_exec.builds == 0 and resume_exec.runs == []
    assert len(list((sim_json.parent / "record" / "work-items").rglob("coverage-record"))) == 1
    with open_coverage_point_query(public_cov) as query:
        assert query.metadata.coverage_record_id
    resumed_record = _assert_single_coverage_record(sim_json)

    monkeypatch.undo()
    plain_root = tmp_path / "uninterrupted"
    _setup_flagged_project(plain_root, monkeypatch)
    plain = _coverage(plain_root, NativeExecution(cycles=7), test=tests)
    assert plain.exit_code == 0, plain.outcome.report_text
    plain_record = _assert_single_coverage_record(_sim_json(plain_root))
    assert _coverage_record_comparable(resumed_record) == _coverage_record_comparable(plain_record)


def test_flagged_coverage_merge_resume_accepts_valid_publication_and_guards_inputs(
    tmp_path, monkeypatch
):
    """AC3: complete valid publication accepts on resume without merging or probing collector."""
    from booley.flows.sim.verilator_coverage import VerilatorCollectorIdentity

    class _UnpinnedCollector(NativeExecution):
        def check_collector_identity(self):
            return SimulationBuildResult(
                True, collector=VerilatorCollectorIdentity("v5.000", "0" * 40)
            )

    done_root, tests = tmp_path / "complete", ("reset+short", "reset+soak", "wrap@5")
    _setup_flagged_project(done_root, monkeypatch)
    assert _coverage(done_root, NativeExecution(cycles=7), test=tests).exit_code == 0
    done_sim = _sim_json(done_root)
    done_pub = done_sim.parent / "coverage.json"
    done_nested = next(
        (done_sim.parent / "record" / "work-items").rglob("coverage-record/coverage.json")
    )

    def snap():
        return (
            done_sim.read_bytes(),
            done_pub.read_bytes(),
            done_nested.read_bytes(),
            sorted((done_sim.parent / "record" / "work-items").rglob("attempts/*")),
        )

    before = snap()
    _assert_single_coverage_record(done_sim)
    _forbid_resolution(monkeypatch)
    for dry_run in (True, False):
        exec_ = _UnpinnedCollector(cycles=7)
        res = _coverage(done_root, exec_, resume_from=done_sim, dry_run=dry_run)
        assert res.exit_code == 0, res.outcome.report_text
        assert exec_.builds == 0 and exec_.runs == [] and snap() == before

    # Completed record with a failed Test Run skips execution/merge and preserves exit code 1.
    monkeypatch.undo()
    fail_root = tmp_path / "complete-fail"
    _setup_flagged_project(fail_root, monkeypatch)
    assert _coverage(fail_root, _FailingRun("reset+soak@1"), test=tests).exit_code == 1
    fail_sim = _sim_json(fail_root)
    fail_before = fail_sim.read_bytes()
    dry_exec = _UnpinnedCollector(cycles=7)
    dry_res = _coverage(fail_root, dry_exec, resume_from=fail_sim, dry_run=True)
    assert dry_res.exit_code == 0 and "interrupted: 0" in dry_res.outcome.report_text
    assert "pending: 0" in dry_res.outcome.report_text
    assert dry_exec.builds == 0 and dry_exec.runs == []
    res_exec = _UnpinnedCollector(cycles=7)
    fail_res = _coverage(fail_root, res_exec, resume_from=fail_sim)
    assert fail_res.exit_code == 1
    assert res_exec.builds == 0 and res_exec.runs == []
    assert fail_sim.read_bytes() == fail_before


def test_flagged_coverage_merge_resume_rejects_tampered_or_mismatched_nested_record(
    tmp_path, monkeypatch
):
    """Committed nested record must match checkpoint evidence and Simulation Record identity."""
    from booley.flows.sim.coverage_reference import (
        CoverageRecordReferenceError,
        build_coverage_record_reference,
    )
    from booley.flows.sim.execution.contract import SimulationPreview
    from booley.flows.sim.record.codec import SimulationRecordIntegrityError
    from booley.flows.sim.record.flow_planning import plan_coarse_simulation_record
    from booley.targets.catalog import TargetCatalog

    tamp_root, tests = tmp_path / "tampered", ("reset+short", "reset+soak", "wrap@5")
    _setup_flagged_project(tamp_root, monkeypatch)
    with pytest.raises(KeyboardInterrupt):
        _coverage(
            tamp_root,
            NativeExecution(cycles=7),
            checkpoint=lambda b: (
                (_ for _ in ()).throw(KeyboardInterrupt())
                if b == "before:coverage_reference"
                else None
            ),
            test=tests,
        )
    tamp_sim = _sim_json(tamp_root)
    tamp_nested = next(
        (tamp_sim.parent / "record" / "work-items").rglob("coverage-record/coverage.json")
    )
    with pytest.raises(CoverageRecordReferenceError, match="identity disagrees"):
        build_coverage_record_reference(
            simulation_record_id="sim-1",
            simulation_manifest_sha256="sha256:" + "0" * 64,
            origin_invocation_id=999,
            producer_invocation_id=1,
            simulation_work_item_id="wi-1",
            simulation_attempt_id="a-1",
            target_identity="acme:demo:counter:1#sim_0",
            target_selector="sim_0",
            origin_target_directory=tamp_sim.parent,
            coverage_record_path=tamp_nested,
        )
    tamp_nested.chmod(0o600)
    tamp_nested.write_bytes(tamp_nested.read_bytes() + b" ")
    tamp_res = _coverage(tamp_root, NativeExecution(cycles=7), resume_from=tamp_sim)
    assert tamp_res.exit_code == 2 and not (tamp_sim.parent / "coverage.json").exists()
    assert "disagrees with checkpoint evidence" in tamp_res.outcome.report_text

    catalog = TargetCatalog.build(tamp_root)
    handle = catalog.select("sim_0", for_flow="sim")
    with pytest.raises(SimulationRecordIntegrityError, match="evaluation_sha256"):
        plan_coarse_simulation_record(
            handle=handle,
            inspection=catalog.inspect(handle),
            preview=SimulationPreview((), (), handle.identity, "top", "verilator", (), (), {}, {}),
            selected_tests=(),
            required_suite=(),
            revision="unversioned",
            invocation_id=1,
            execution_id="exec-1",
            trace=False,
            kind="cocotb_batch",
            evaluation_sha256="sha256:0",
        )


def test_flagged_coverage_merge_resume_freezes_waiver_set_and_in_flight_edits(
    tmp_path, monkeypatch
):
    """Waiver Set drift refuses resume; in-flight edits during merge use the frozen snapshot."""
    from booley.flows.sim.coverage_waiver_entries import point_id_lines, source_lines_sha256

    waiver_root = tmp_path / "waivers"
    _setup_flagged_project(waiver_root, monkeypatch)
    assert _coverage(waiver_root, NativeExecution(cycles=7), test=("reset", "wrap")).exit_code == 0
    _, waived_base_points = _assert_single_coverage_record(_sim_json(waiver_root))
    point_id = waived_base_points[0].id
    # Literals from before the record path changed: the ID and counts a raw file yields.
    assert point_id == (
        "cp1:eyJjb2xsZWN0b3IiOnsibmF0aXZlX2tleSI6Ilx1MDAwMWZcdTAwMDJydGwvY291bnRlci5zdlx1MDAwMWxc"
        "dTAwMDIxXHUwMDAxblx1MDAwMjFcdTAwMDFoXHUwMDAyVE9QLmNvdW50ZXJcdTAwMDF0XHUwMDAybGluZVx1MDAw"
        "MW9cdTAwMDJibG9jayIsInJlY29yZF90eXBlIjoibGluZSJ9LCJoaWVyYXJjaHkiOiJUT1AuY291bnRlciIsImxv"
        "Y2F0aW9uIjp7ImVuZCI6eyJjb2x1bW4iOjEsImxpbmUiOjF9LCJzb3VyY2UiOiJydGwvY291bnRlci5zdiIsInN0"
        "YXJ0Ijp7ImNvbHVtbiI6MSwibGluZSI6MX19LCJtZXRyaWMiOiJsaW5lIiwic3ViamVjdCI6eyJiYXNpY19ibG9j"
        "ayI6ImJsb2NrIn19"
    )
    assert dict(waived_base_points[0].hits_by_run) == {
        "run:001:reset+short@1": 2,
        "run:002:wrap@1": 2,
    }
    booley_toml = waiver_root / ".booley/config/booley.toml"
    booley_toml.write_bytes(
        (booley_toml.read_bytes() if booley_toml.exists() else b"")
        + b'\n[coverage.waivers]\nanchor = "project_data_repository"\ndirectory = "coverage-waivers"\n'
    )
    lines = point_id_lines(point_id)
    assert lines is not None
    digest = source_lines_sha256((waiver_root / "rtl/counter.sv").read_bytes(), lines[1], lines[2])
    waiver_file = waiver_root / ".booley/config/coverage-waivers/rtl/counter.sv.toml"
    waiver_file.parent.mkdir(parents=True, exist_ok=True)
    waiver_bytes = (
        'schema = "booley.coverage-waivers/v2"\n\n[[waiver]]\n'
        f'target = "acme:demo:counter:1#sim_0"\npoint_id = "{point_id}"\n'
        f'reason = "excluded"\njustification = "Excluded in test."\nsource_lines_sha256 = "{digest}"\n'
    ).encode()
    waiver_file.write_bytes(waiver_bytes)
    with pytest.raises(KeyboardInterrupt):
        _coverage(
            waiver_root,
            NativeExecution(cycles=7),
            checkpoint=lambda b: (
                (_ for _ in ()).throw(KeyboardInterrupt())
                if b == "before:coverage_record"
                else None
            ),
            test=("reset", "wrap"),
        )
    waiver_sim = max(
        (waiver_root / "reports").rglob("simulation.json"), key=lambda p: p.stat().st_mtime
    )
    waiver_file.unlink()
    drifted = _coverage(waiver_root, NativeExecution(cycles=7), resume_from=waiver_sim)
    assert drifted.exit_code == 2 and "workload mismatch" in drifted.outcome.report_text.lower()
    waiver_file.write_bytes(b'schema = "booley.coverage-waivers/v9"\n')
    assert _coverage(waiver_root, NativeExecution(cycles=7), resume_from=waiver_sim).exit_code == 2
    waiver_file.write_bytes(waiver_bytes)
    ok_exec = NativeExecution(cycles=7)
    restored = _coverage(
        waiver_root,
        ok_exec,
        checkpoint=lambda b: waiver_file.unlink() if b == "before:coverage_record" else None,
        resume_from=waiver_sim,
    )
    assert restored.exit_code == 0 and ok_exec.builds == 0 and ok_exec.runs == []
    waived_meta, waived_points = _assert_single_coverage_record(waiver_sim)
    assert waived_points[0].disposition["kind"] == "waived"
    assert waived_meta.rollups[0].waived_points == 1


def test_flagged_coverage_merge_resume_freezes_waiver_advisories_and_criterion(
    tmp_path, monkeypatch
):
    """Waiver directory advisories and Coverage Criterion inputs are frozen in evaluation digest."""
    from booley.flows.sim.coverage_invocation import CoverageTargetPlan
    from booley.flows.sim.coverage_policy import CoverageCriterion, coverage_threshold
    from booley.flows.sim.coverage_record import DurableTargetIdentity
    from booley.flows.sim.coverage_transaction import coverage_evaluation_digest
    from booley.flows.sim.coverage_waivers import CoverageRepositoryRoots
    from booley.targets.catalog import TargetCatalog

    adv_root = tmp_path / "advisories"
    _setup_flagged_project(adv_root, monkeypatch)
    booley_toml = adv_root / ".booley/config/booley.toml"
    booley_toml.write_bytes(
        (booley_toml.read_bytes() if booley_toml.exists() else b"")
        + b'\n[coverage.waivers]\nanchor = "project_data_repository"\ndirectory = "coverage-waivers"\n'
    )
    with pytest.raises(KeyboardInterrupt):
        _coverage(
            adv_root,
            NativeExecution(cycles=7),
            checkpoint=lambda b: (
                (_ for _ in ()).throw(KeyboardInterrupt())
                if b == "before:coverage_record"
                else None
            ),
            test=("reset", "wrap"),
        )
    absent_sim = _sim_json(adv_root)
    waiver_dir = adv_root / ".booley/config/coverage-waivers"
    waiver_dir.mkdir(parents=True, exist_ok=True)
    empty_res = _coverage(adv_root, NativeExecution(cycles=7), resume_from=absent_sim)
    assert (
        empty_res.exit_code == 2 and "workload mismatch" in empty_res.outcome.report_text.lower()
    )
    waiver_dir.rmdir()
    assert _coverage(adv_root, NativeExecution(cycles=7), resume_from=absent_sim).exit_code == 0

    handle = TargetCatalog.build(adv_root).select("sim_0", for_flow="sim")
    roots = CoverageRepositoryRoots(adv_root, adv_root / ".booley/config")
    tid = DurableTargetIdentity(handle.identity)
    base_plan = CoverageTargetPlan(
        handle, ("reset", "wrap"), ("reset", "wrap"), False, roots=roots
    )
    c1 = CoverageCriterion(
        tid, (coverage_threshold("line", 50), coverage_threshold("toggle", 25)), ("wrap", "reset")
    )
    c2 = CoverageCriterion(
        tid, (coverage_threshold("toggle", 25), coverage_threshold("line", 50)), ("reset", "wrap")
    )
    c3 = CoverageCriterion(
        tid, (coverage_threshold("line", 60), coverage_threshold("toggle", 25)), ("reset", "wrap")
    )
    assert coverage_evaluation_digest(
        replace(base_plan, criterion=c1)
    ) == coverage_evaluation_digest(replace(base_plan, criterion=c2))
    assert coverage_evaluation_digest(
        replace(base_plan, criterion=c1)
    ) != coverage_evaluation_digest(replace(base_plan, criterion=c3))


class _RawFailureExecution(NativeExecution):
    """Leave a crafted raw or hook artifact path on each Test Run."""

    def __init__(self, mode: str, outside_file: Path | None = None) -> None:
        super().__init__(missing=True)
        self._mode, self._outside = mode, outside_file

    def run(self, request):
        result = super().run(request)
        request.raw_path.parent.mkdir(parents=True, exist_ok=True)
        raw_bytes = self.payload(self.hits).encode("utf-8")
        if self._mode == "directory":
            request.raw_path.mkdir()
        elif self._mode == "outside-symlink":
            assert self._outside is not None
            self._outside.parent.mkdir(parents=True, exist_ok=True)
            self._outside.write_bytes(raw_bytes)
            symlink_or_skip(request.raw_path, self._outside)
        elif self._mode == "unreadable":
            request.raw_path.write_bytes(raw_bytes)
            request.raw_path.chmod(0o000)
        elif self._mode in {"malformed", "incompatible"}:
            header = "# SystemC::Coverage-4\n" if self._mode == "incompatible" else _NATIVE_HEADER
            request.raw_path.write_text(header + "not a native counter entry\n", encoding="utf-8")
            passed = PreSimEvidence(("prepare",), (request.test.name,), "passed", 0.25, "")
            return replace(result, pre_sim=passed)
        elif self._mode == "outside-hook-symlink":
            assert self._outside is not None and request.hook_evidence_path is not None
            request.raw_path.write_bytes(raw_bytes)
            request.hook_evidence_path.parent.mkdir(parents=True, exist_ok=True)
            self._outside.parent.mkdir(parents=True, exist_ok=True)
            events = [
                {"hook": "start", "sequence": 1, "success": True},
                {"hook": "write", "sequence": 2, "success": True},
            ]
            hook = {
                "$schema": "booley.coverage-hook/v1",
                "run_id": request.run_id,
                "events": events,
            }
            self._outside.write_bytes(json.dumps(hook).encode("utf-8"))
            symlink_or_skip(request.hook_evidence_path, self._outside)
        return result


@pytest.mark.parametrize(
    ("mode", "code", "fragment"),
    [
        pytest.param("directory", "COV_RAW_FILE_UNSAFE", "is not a regular file", id="directory"),
        pytest.param(
            "outside-symlink",
            "COV_RAW_FILE_UNSAFE",
            "escapes the coverage artifact root",
            id="outside-symlink",
        ),
        pytest.param(
            "missing", "COV_RAW_FILE_MISSING", "produced no native coverage database", id="missing"
        ),
    ],
)
def test_coverage_merge_preserves_raw_file_failure_classification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, code: str, fragment: str
) -> None:
    root = tmp_path / "project"
    root.mkdir()
    _project(root, monkeypatch)
    result = _coverage(
        root, _RawFailureExecution(mode, tmp_path / "outside/raw.dat"), test=("reset",)
    )

    assert result.exit_code == 2 and code in result.outcome.report_text
    assert fragment in result.outcome.report_text
    sim_json = next((root / "reports").rglob("sim_0/simulation.json"))
    test_state, merge_state = json.loads(sim_json.read_text("utf-8"))["checkpoint"][
        "work_item_states"
    ]
    merge_diags = merge_state["result"]["diagnostics"]
    assert any(d["code"] == code and fragment in d["message"] for d in merge_diags)
    cov_json = next((root / "reports").rglob("coverage-record/coverage.json"))
    with open_coverage_sqlite_query(cov_json) as query:
        meta = query.metadata
    assert meta.total_points == 0 and meta.artifacts == ()
    assert any(f.code == code and fragment in f.message for f in meta.findings)
    if code != "COV_RAW_FILE_MISSING":
        assert "COV_RAW_FILE_MISSING" not in result.outcome.report_text
        assert all(d["code"] != "COV_RAW_FILE_MISSING" for d in merge_diags)
        assert all(f.code != "COV_RAW_FILE_MISSING" for f in meta.findings)
    kept_ref = next(
        e for e in test_state["result"]["evidence"] if e["kind"] == "coverage_test_run"
    )
    assert kept_ref["artifacts"] == []
    assert kept_ref["findings"][0]["code"] == code
    assert list((root / "reports").rglob("kept-run.json")) == []
    if mode == "outside-symlink":
        assert list((cov_json.parent / "native/raw").glob("*")) == []


@pytest.mark.parametrize(
    ("mode", "code", "state"),
    [
        pytest.param("malformed", "COV_RAW_NOT_QUERYABLE", "unqueryable", id="malformed"),
        pytest.param(
            "incompatible", "COV_NATIVE_FORMAT_INCOMPATIBLE", "incompatible", id="incompatible"
        ),
    ],
)
def test_coverage_merge_reports_a_raw_database_it_cannot_parse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, code: str, state: str
) -> None:
    root = tmp_path / "project"
    root.mkdir()
    _project(root, monkeypatch)

    result = _coverage(root, _RawFailureExecution(mode), test=("reset",))

    assert result.exit_code == 2 and code in result.outcome.report_text
    sim_json = next((root / "reports").rglob("sim_0/simulation.json"))
    test_state = json.loads(sim_json.read_text("utf-8"))["checkpoint"]["work_item_states"][0]
    (row,) = [e for e in test_state["result"]["evidence"] if e["kind"] == "coverage_test_run"]
    # The Test Run could not tell: it hashed the file and the merge parsed it.
    assert [a["state"] for a in row["artifacts"]] == ["fresh_queryable"]
    assert row["run"]["collection"] == "included"
    cov_json = next((root / "reports").rglob("coverage-record/coverage.json"))
    document = json.loads(cov_json.read_text("utf-8"))
    (run,) = document["tests"]["runs"]
    assert run["collection"] == "collector_error"
    assert run["pre_sim"]["status"] == "passed"
    assert [a["state"] for a in document["artifacts"]] == [state]
    assert [f["code"] for f in document["findings"]] == [code]


def test_coverage_abort_preserves_unreadable_raw(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if running_as_root():
        pytest.skip("chmod 0o000 does not prevent root from reading the raw coverage file")
    root = tmp_path / "unreadable"
    root.mkdir()
    _project(root, monkeypatch)
    execution = _RawFailureExecution("unreadable")
    try:
        result = _coverage(root, execution, test=("reset",))
    finally:
        if execution.runs and execution.runs[0].raw_path.exists():
            execution.runs[0].raw_path.chmod(0o600)
    target = result.outcome.detail["targets"]["sim_0"]
    assert result.exit_code == 2 and target["collection"] == "infrastructure_error"
    assert "Permission denied" in target["error"] and "COV_RAW_FILE_MISSING" not in target["error"]


def test_coverage_abort_rejects_outside_hook_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "hook"
    root.mkdir()
    _project(root, monkeypatch)
    _configure_custom_main_coverage(root)
    result = _coverage(
        root,
        _RawFailureExecution("outside-hook-symlink", tmp_path / "outside/hook.json"),
        test=("reset",),
    )
    assert result.exit_code == 2 and "COV_WINDOW_HOOK_MISSING" in result.outcome.report_text
    sim_json = next((root / "reports").rglob("sim_0/simulation.json"))
    merge_diags = json.loads(sim_json.read_text("utf-8"))["checkpoint"]["work_item_states"][-1][
        "result"
    ]["diagnostics"]
    assert any(d["code"] == "COV_WINDOW_HOOK_MISSING" for d in merge_diags)
    cov_json = next((root / "reports").rglob("coverage-record/coverage.json"))
    with open_coverage_sqlite_query(cov_json) as query:
        assert any(f.code == "COV_WINDOW_HOOK_MISSING" for f in query.metadata.findings)
    test_state = json.loads(sim_json.read_text("utf-8"))["checkpoint"]["work_item_states"][0]
    (row,) = [e for e in test_state["result"]["evidence"] if e["kind"] == "coverage_test_run"]
    assert all(a["kind"] != "coverage_hook_evidence" for a in row["artifacts"])


def _tamper_with_kept_test_run(tamper: str, sim_json: Path, kept_raw: Path) -> None:
    """Damage a committed Test Run's raw file or its row in ``simulation.json``."""
    if tamper == "bytes":
        kept_raw.write_bytes(kept_raw.read_bytes() + b"\n")
    elif tamper == "missing":
        kept_raw.unlink()
    elif tamper == "unreadable":
        kept_raw.chmod(0o000)
    else:
        document = json.loads(sim_json.read_bytes())
        state = document["checkpoint"]["work_item_states"][0]
        (row,) = [e for e in state["result"]["evidence"] if e["kind"] == "coverage_test_run"]
        if tamper == "run-id":
            row["run"]["id"] = "run:009:other"
        elif tamper == "row":
            del row["run"]
        else:
            row["artifacts"][0]["path"] = "../escape.dat"
        sim_json.write_text(json.dumps(document), encoding="utf-8")


@pytest.mark.parametrize(
    ("tamper", "fragment"),
    [
        pytest.param("bytes", "kept coverage data changed", id="changed-bytes"),
        pytest.param("missing", "kept coverage data changed", id="missing-file"),
        pytest.param("unreadable", "cannot read kept coverage data", id="unreadable-file"),
        pytest.param("run-id", "is another run's row", id="row-of-another-run"),
        pytest.param("row", "does not decode", id="row-without-its-run"),
        pytest.param("path", "does not decode", id="row-with-escaping-path"),
    ],
)
def test_coverage_merge_resume_refuses_a_kept_row_or_file_that_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tamper: str, fragment: str
) -> None:
    if tamper == "unreadable" and running_as_root():
        pytest.skip("chmod 0o000 does not prevent root from reading the raw coverage file")
    root = tmp_path / "resume-tamper"
    _setup_flagged_project(root, monkeypatch)

    def stop_before_merge(boundary: str) -> None:
        if boundary == "before:simulation_attempt" and _checkpoint_states(_sim_json(root)) == [
            "complete",
            "pending",
        ]:
            raise KeyboardInterrupt("stop before merge")

    with pytest.raises(KeyboardInterrupt):
        _coverage(root, NativeExecution(cycles=7), checkpoint=stop_before_merge, test=("reset",))
    sim_json = _sim_json(root)
    original_sim = sim_json.read_bytes()
    kept_raw = next((root / "reports").rglob("coverage-test-run/native/raw/*.dat"))
    original_raw = kept_raw.read_bytes()
    _tamper_with_kept_test_run(tamper, sim_json, kept_raw)

    try:
        refused = _coverage(root, NativeExecution(cycles=7), resume_from=sim_json)
    finally:
        kept_raw.parent.mkdir(parents=True, exist_ok=True)
        if tamper == "unreadable":
            kept_raw.chmod(0o600)
        kept_raw.write_bytes(original_raw)
        sim_json.write_bytes(original_sim)

    assert refused.exit_code == 2 and fragment in refused.outcome.report_text
    assert list((root / "reports").rglob("coverage-record/coverage.json")) == []
    # Nothing was published, so the merge resumes once the kept data is whole again.
    assert _coverage(root, NativeExecution(cycles=7), resume_from=sim_json).exit_code == 0


def test_coverage_merge_resume_rejects_kept_file_replaced_with_outside_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "resume-tamper"
    _setup_flagged_project(root, monkeypatch)

    def stop_before_merge(boundary: str) -> None:
        if boundary == "before:simulation_attempt" and _checkpoint_states(_sim_json(root)) == [
            "complete",
            "pending",
        ]:
            raise KeyboardInterrupt("stop before merge")

    with pytest.raises(KeyboardInterrupt):
        _coverage(root, NativeExecution(cycles=7), checkpoint=stop_before_merge, test=("reset",))
    kept_raw = next((root / "reports").rglob("coverage-test-run/native/raw/*.dat"))
    outside = tmp_path / "outside/identical.dat"
    outside.parent.mkdir(parents=True, exist_ok=True)
    outside.write_bytes(kept_raw.read_bytes())
    kept_raw.unlink()
    symlink_or_skip(kept_raw, outside)

    resumed = _coverage(root, NativeExecution(cycles=7), resume_from=_sim_json(root))
    assert resumed.exit_code == 2 and "kept coverage data changed" in resumed.outcome.report_text
    assert list((root / "reports").rglob("coverage-record/coverage.json")) == []
    assert list((root / "reports").rglob("coverage-record/native/raw/*")) == []
