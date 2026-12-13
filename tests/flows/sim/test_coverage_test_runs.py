"""A Coverage Record collects several Test Runs of one Test (ADR 0072).

Two Test Variants of one Test, a pinned seed and ``test@xN`` are each one
simulator process in the one ``coverage_aggregate`` work item; the merged
coverage is the union over all of them.
"""

from __future__ import annotations

import json
import re
import shlex
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pytest

from booley.flows.sim.coverage_invocation import (
    CoverageInvocationRequest,
    prepare_coverage_invocation,
)
from booley.flows.sim.coverage_json import coverage_mapping_document
from booley.flows.sim.coverage_sqlite import load_coverage_record
from booley.flows.sim.flow import SimulateFlow
from booley.flows.sim.verilator_coverage import (
    SelectedCoverageRun,
    SimulationBuildResult,
    SimulationCommandResult,
    SimulationRunResult,
)
from booley.flows.target_test_plan import MAX_TEST_RUNS_PER_REQUEST
from booley.flows.target_test_plan_loading import load_target_test_plan
from booley.flows.test_runs import TestRun, build_test_run, test_run_document
from booley.runtime.endpoint_execution import note_job_oom_kill
from booley.runtime.runtime_context import RuntimeLocation
from tests.flows.sim.test_coverage_flow import (
    _coverage,
    _pin_revision,
    _prepare_sim_custom_project,
    _SplitMetricsExecution,
)
from tests.flows.sim.test_coverage_invocation import project
from tests.flows.sim.test_coverage_transaction import NativeExecution, run_target
from tests.sandbox_venue_fake import place

_TESTS_TOML = """\
[sim_0]
tests = ["reset", "wrap"]

[sim_0.variants.reset]
default = "short"
short = []
soak = { args = ["+iters=9"], env = { SOAK = "1" } }
"""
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
    coverage_record = load_coverage_record(outcome.coverage_record_path).coverage_record
    assert dict(coverage_record.points[0].hits_by_run) == {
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
    item = checkpoint["work_items"][0] | checkpoint["work_item_states"][0]
    assert item["kind"] == "coverage_aggregate"
    assert item["selection"]["names"] == ["reset", "wrap"]
    recorded = [run["name"] for run in item["test_runs"]]
    assert recorded[:2] == ["reset+short@1", "reset+soak@1"]
    assert len(recorded) == len(set(recorded)) == 5
    assert all(name.startswith("wrap@") for name in recorded[2:])
    # Each simulator process is one recorded Test Run, in the recorded order.
    assert [request.test.run_name for request in execution.runs] == recorded
    simulation_record = result.outcome.detail["records"]["sim_0"]
    stored = item["result"]
    assert [row["test_run"] for row in stored["observations"]] == recorded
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
    assert "booley flow sim --target sim_0 --test=reset+soak@1" in result.outcome.report_text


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


@pytest.mark.parametrize("flagged", [False, True], ids=["aggregate", "per-test-run"])
@pytest.mark.parametrize("interruption", ["collection", "publication"])
def test_interrupted_multi_run_coverage_names_its_frozen_test_runs_for_the_new_run(
    tmp_path, monkeypatch, feature_flags, interruption, flagged
):
    """An interrupted coverage run is not resumed; its seeds are not lost.

    The refusal's command names the frozen Test Runs, so the new run repeats
    the drawn seeds instead of drawing three others.
    """
    _resumable_project(tmp_path, monkeypatch)
    if flagged:
        feature_flags.enable(tmp_path / ".booley", "coverage-resume")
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
    frozen = sim_json.read_bytes()
    names = [run["name"] for run in _recorded_runs(sim_json)]
    kinds = {item["kind"] for item in json.loads(frozen)["checkpoint"]["work_items"]}
    assert kinds == (
        {"coverage_test_run", "coverage_merge"} if flagged else {"coverage_aggregate"}
    )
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


class _SecondRunCase(NativeExecution):
    """The build, or the second Test Run, behaves as *case* says; everything else passes."""

    def __init__(self, case: str) -> None:
        super().__init__(missing=case == "missing-native", cycles=7)
        self.case = case

    def build(self, request):
        if self.case == "build-failure":
            return SimulationBuildResult(False, "rtl/counter.sv:1: syntax error")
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
        return result


def _published(root: Path, result, execution: NativeExecution) -> dict[str, object]:
    """What a coverage run publishes, without its record and attempt identities."""
    nested = next((root / "reports").rglob("coverage-record/coverage.json"))
    record = load_coverage_record(nested).coverage_record
    target = result.outcome.detail["targets"]["sim_0"]
    facts = ("passed", "simulation", "collection", "evaluation", "coverage_metrics", "tests")
    return {
        "exit_code": result.exit_code,
        "processes": [request.test.run_name for request in execution.runs],
        "runs": record.runs,
        "points": record.points,
        "collection": record.collection,
        "evaluation": record.evaluation,
        "target": {key: target.get(key) for key in facts},
        # A failed Target's rows are in its error detail, a recorded one's in its record.
        "rows": [
            (row["name"], row["grade"])
            for row in result.outcome.detail["records"].get("sim_0", target)["test_runs"]
        ],
    }


@pytest.mark.parametrize(
    "case",
    [
        "pass",
        "failing-run",
        "missing-input",
        "infrastructure-abort",
        "build-failure",
        "missing-native",
    ],
)
def test_flagged_coverage_publishes_what_the_aggregate_publishes(
    tmp_path, monkeypatch, feature_flags, case
):
    published = {}
    for flagged in (False, True):
        root = tmp_path / ("flagged" if flagged else "aggregate")
        root.mkdir()
        _project(root, monkeypatch)
        if flagged:
            feature_flags.enable(root / ".booley", "coverage-resume")
        execution = _SecondRunCase(case)
        result = _coverage(root, execution, test=("reset+short", "reset+soak", "wrap@5"))
        published[flagged] = _published(root, result, execution)
        checkpoint = json.loads(next((root / "reports").rglob("simulation.json")).read_text())
        kinds = [item["kind"] for item in checkpoint["checkpoint"]["work_items"]]
    assert kinds == ["coverage_test_run"] * 3 + ["coverage_merge"]
    assert published[True] == published[False]


class _OomMergeExecution(NativeExecution):
    """Test Runs pass; the native merge is OOM-killed unless *kill* is ``"none"``."""

    def __init__(self, kill: str) -> None:
        super().__init__()
        self._kill = kill

    def command(self, request):
        if self._kill == "none":
            return super().command(request)
        host = self._kill == "host"
        note_job_oom_kill("verilator_coverage", host=host)
        return SimulationCommandResult(returncode=-9, oom_killed=True, host_oom_kill=host)


@pytest.mark.parametrize(
    ("flagged", "kill"),
    [
        pytest.param(True, "sandbox_limit", id="coverage_merge-sandbox_limit"),
        pytest.param(True, "host", id="coverage_merge-host"),
        pytest.param(True, "none", id="coverage_merge-none"),
        pytest.param(False, "sandbox_limit", id="coverage_aggregate-sandbox_limit"),
        pytest.param(False, "host", id="coverage_aggregate-host"),
        pytest.param(False, "none", id="coverage_aggregate-none"),
    ],
)
def test_oom_killed_coverage_merge_names_kill_on_job_and_item_result(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    feature_flags,
    pin_memory_budget: Callable[[int], None],
    flagged: bool,
    kill: str,
) -> None:
    _project(tmp_path, monkeypatch)
    place(monkeypatch, RuntimeLocation.ISSUED_SANDBOX)
    pin_memory_budget(1000)
    monkeypatch.setenv("BOOLEY_DIR", str(tmp_path / ".booley"))
    monkeypatch.delenv("BOOLEY_SLOTS_DIR", raising=False)
    if flagged:
        feature_flags.enable(tmp_path / ".booley", "coverage-resume")

    result = _coverage(tmp_path, _OomMergeExecution(kill), test=("reset", "wrap"))

    sim_json = next((tmp_path / "reports").rglob("sim_0/simulation.json"))
    checkpoint = json.loads(sim_json.read_text(encoding="utf-8"))["checkpoint"]
    target_kind = "coverage_merge" if flagged else "coverage_aggregate"
    (item,) = [
        plan | state
        for plan, state in zip(
            checkpoint["work_items"], checkpoint["work_item_states"], strict=True
        )
        if plan["kind"] == target_kind
    ]
    cov_doc = json.loads(
        next((tmp_path / "reports").rglob("coverage-record/coverage.json")).read_text(
            encoding="utf-8"
        )
    )
    if kill == "none":
        assert result.exit_code == 0, result.outcome.report_text
        assert "Killed for " not in result.outcome.report_text
        assert "OOM-killed" not in result.outcome.report_text
        assert item["result"]["diagnostics"] == []
        assert cov_doc["collection"]["status"] == "complete"
        return

    assert result.exit_code == 2, result.outcome.report_text
    item_name = "coverage merge" if flagged else "reset,wrap"
    if kill == "sandbox_limit":
        expected_lead = (
            "Killed for out-of-memory: the Sandbox reached its [sandbox].memory limit "
            f"and the OOM killer took work item {item_name}; "
        )
        expected_diag = "OOM-killed at the Sandbox's [sandbox].memory limit; "
    else:
        expected_lead = (
            "Killed for host out-of-memory: the host ran out of memory while the Sandbox "
            f"stayed within its [sandbox].memory limit, so work item {item_name} is not retried."
        )
        expected_diag = "OOM-killed: the host ran out of memory"
    assert result.outcome.report_text.startswith(expected_lead)
    assert expected_diag in result.outcome.report_text
    err_diags = [d for d in item["result"]["diagnostics"] if d["severity"] == "error"]
    assert len(err_diags) == 1 and err_diags[0]["code"] == "COV_NATIVE_MERGE_FAILED"
    assert err_diags[0]["message"].startswith(expected_diag)
    assert cov_doc["collection"]["status"] == "collector_error"
    (cov_diag,) = cov_doc["collection"]["diagnostics"]
    assert cov_diag["code"] == "COV_NATIVE_MERGE_FAILED"
    assert cov_diag["message"].startswith(expected_diag)
    if not flagged:
        for obs in item["result"]["observations"]:
            assert obs["functional"] == "pass"
            assert obs["detail"]["reason"] == ""
