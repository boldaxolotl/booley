import json
import os
import tempfile
from contextlib import contextmanager
from dataclasses import replace
from fractions import Fraction
from pathlib import Path

import pytest

from booley.flows.base import SubprocessResult
from booley.flows.sim import coverage_source_gaps as gaps
from booley.flows.sim.build_session import SimulationBuildSlotError
from booley.flows.sim.coverage_evidence import CoverageEvidenceSession
from booley.flows.sim.coverage_invocation import (
    CoverageInvocationRequest,
    prepare_coverage_invocation,
)
from booley.flows.sim.coverage_json import coverage_mapping_document, freeze_coverage_mapping
from booley.flows.sim.coverage_policy import CoverageCriterion, CoverageThreshold, coverage_metrics
from booley.flows.sim.coverage_record import NO_DECLARED_INPUTS_FINGERPRINT, DurableTargetIdentity
from booley.flows.sim.coverage_source_gaps import GAP_CODE
from booley.flows.sim.coverage_sqlite import open_coverage_sqlite_query
from booley.flows.sim.coverage_transaction import CoverageTargetOutcome, run_coverage_target
from booley.flows.sim.coverage_waivers import CoverageWaiverConfig, load_approved_waiver_set
from booley.flows.sim.execution.contract import PreSimEvidence, SimulationOptions
from booley.flows.sim.verilator_coverage import (
    PINNED_VERILATOR,
    SimulationBuildResult,
    SimulationCommandResult,
    SimulationRunResult,
)
from booley.flows.sim.verilator_coverage_execution import VerilatorCoverageExecution
from tests.flows.sim.fault_point_support import inject_faults
from tests.flows.sim.leased_session import FAKE_GENERATION
from tests.flows.sim.test_coverage_invocation import project


class NativeExecution:
    """Only the external simulator/native-merge port is substituted."""

    def __init__(self, *, verdict="pass", hits=2, missing=False, cycles=None):
        self.verdict, self.hits, self.missing = verdict, hits, missing
        self.cycles = cycles
        self.builds = 0
        self.runs = []
        self.commands: list = []
        self.build_root = Path(tempfile.mkdtemp(prefix="booley-coverage-test-"))
        self.executable = self.build_root / "simv"
        self.executable.write_bytes(b"authenticated simulator image")
        self.before_launch = None
        self.evidence_root = None
        self.lease_open = False
        self.generation = dict(FAKE_GENERATION)
        self.bound_generations: list = []

    @contextmanager
    def retaining_build_lease(self):
        """Mirror the real execution's port method: the lease spans ``build``."""
        self.lease_open = True
        try:
            yield
        finally:
            self.lease_open = False

    def set_pre_sim_evidence_sink(self, sink):
        self.pre_sim_sink = sink

    def build(self, request):
        self.builds += 1
        return SimulationBuildResult(True, collector=PINNED_VERILATOR)

    def pin_generation(self, holder):
        return dict(self.generation)

    def build_recovery_document(self):
        return {
            "$schema": "booley.simulation-build-execution/v1",
            "process": {
                "returncode": 0,
                "stdout": "",
                "stderr": "",
                "timed_out": False,
                "duration_s": 0.0,
                "dispatched_unix": 0.0,
                "peak_rss_mb": None,
                "oom_kill_delta": 0,
            },
            "build": {
                "ran": True,
                "verdict": "pass",
                "failure_kind": "",
                "elapsed_s": 0.0,
                "output": "",
                "returncode": 0,
                "timed_out": False,
                "peak_rss_mb": None,
                "oom_kill_delta": 0,
                "terminal_record": True,
                "reason": "",
                "cache_decision": "miss",
            },
        }

    def check_collector_identity(self):
        return SimulationBuildResult(True, collector=PINNED_VERILATOR)

    def pinned_build_root(self, generation, *, trace):
        """Mirror the real execution: a missing or rekeyed generation is refused."""
        del trace
        if not self.build_root.exists():
            raise SimulationBuildSlotError(
                f"recorded Simulation generation is missing: {generation}"
            )
        if dict(generation) != self.generation:
            raise SimulationBuildSlotError(
                "recorded generation has a different build identity key"
            )
        return self.build_root

    def bind_pinned_generation(self, generation, launch_paths, build_execution, *, trace):
        root = self.pinned_build_root(generation, trace=trace)
        if build_execution.get("$schema") != "booley.simulation-build-execution/v1":
            raise ValueError("build execution evidence schema disagrees")
        if not launch_paths:
            raise ValueError("recovered coverage build has no simulator executable")
        self.bound_generations.append(dict(generation))
        self.executable = root / launch_paths[0]
        return SimulationBuildResult(True, collector=PINNED_VERILATOR)

    def payload(self, hits):
        return (
            "# SystemC::Coverage-3\n"
            "C '\x01f\x02rtl/counter.sv\x01l\x021\x01n\x021\x01h\x02TOP.counter"
            f"\x01t\x02line\x01o\x02block' {hits}\n"
        )

    def run(self, request):
        if self.before_launch is not None:
            # The real execution calls this after Pre-Sim, before its launch.
            self.before_launch()
        self.runs.append(request)
        if not self.missing:
            request.raw_path.parent.mkdir(parents=True, exist_ok=True)
            request.raw_path.write_text(self.payload(self.hits))
        return SimulationRunResult(self.verdict, cycles=self.cycles)

    def command(self, request):
        self.commands.append(request)
        request.output_path.parent.mkdir(parents=True, exist_ok=True)
        inputs = [
            arg
            for arg in request.argv[1:]
            if arg.endswith(".dat") and Path(arg) != request.output_path
        ]
        count = len(inputs) if inputs else len(self.runs)
        request.output_path.write_text(self.payload(self.hits * count))
        return SimulationCommandResult(0)

    def authenticated_image(self):
        return self.build_root, (self.executable,)

    def bind_attempt(self, evidence_root, run_cwd, before_launch):
        self.evidence_root = evidence_root
        self.before_launch = before_launch
        self.run_cwd = run_cwd


_LINE_100 = CoverageCriterion(
    DurableTargetIdentity("acme:demo:counter:1#sim_0"),
    (CoverageThreshold("line", Fraction(100)),),
    None,
)


def _gated(context, criterion=_LINE_100):
    return replace(context, criteria={"coverage_sim_0": criterion})


def target_plan(context, root, *, tests=None, no_waivers=False, invocation="1"):
    """Prepare ``sim_0`` and place its Target plan under ``root / reports/sim / invocation``."""
    request = CoverageInvocationRequest(("sim_0",), tests, no_waivers=no_waivers)
    prepared = prepare_coverage_invocation(request, context)
    return replace(prepared.plan.targets[0], invocation_dir=root / "reports/sim" / invocation)


def run_target(plan, execution, **options):
    """Run one Target transaction under the attempt-owned root the Simulation Record executor uses."""
    return run_coverage_target(
        plan,
        execution,
        embedded_root=plan.invocation_dir / "attempt" / "coverage-record",
        **options,
    )


def test_ungated_target_persists_valid_coverage_record_and_independent_simulation(tmp_path: Path):
    plan = target_plan(project(tmp_path), tmp_path)
    execution = NativeExecution(cycles=42)
    outcome = run_target(plan, execution)
    assert outcome.exit_code == 0
    assert len(execution.runs) == 2
    document = json.loads(outcome.coverage_record_path.read_text())
    assert document["$schema"] == "booley.coverage-record/v1"
    assert document["scoring"] == {"status": "valid", "reason": None}
    assert document["source_rollups"]
    assert "points" not in document
    with open_coverage_sqlite_query(
        outcome.coverage_record_path, DurableTargetIdentity(plan.handle.identity)
    ) as query:
        meta = query.metadata
        first_point = query.points(limit=1).items[0].point
    assert meta.evaluation["status"] == "not_requested"
    assert meta.rollups[0].eligible_points == 1
    assert first_point.hits_by_run == {"run:001:reset@1": 2, "run:002:wrap@1": 2}
    simulation = coverage_mapping_document(outcome.detail)
    assert simulation["passed"] is True
    assert [run.attributes["cycle_count"] for run in meta.runs] == [42, 42]
    assert [row["cycle_count"] for row in simulation["tests"]] == [42, 42]
    assert simulation["coverage_record"] == "coverage.json"
    assert "coverage_campaign" not in simulation
    assert "source_rollups" not in simulation
    assert "source_rollups" not in outcome.detail
    assert not (outcome.coverage_record_path.parent / "simulation.json").exists()


def test_simulation_projection_preserves_pre_sim_failure_detail(tmp_path: Path):
    plan = target_plan(project(tmp_path), tmp_path)

    class PreSimFailure(NativeExecution):
        def run(self, request):
            self.runs.append(request)
            evidence = PreSimEvidence(
                ("prepare-vectors",),
                (request.test.name,),
                "failed",
                0.2,
                "vector generator rejected input",
                3,
                "private stdout",
                "private stderr",
            )
            return SimulationRunResult("elab_error", evidence.detail, evidence)

        def command(self, request):
            raise AssertionError("merge must not run after a Pre-Sim failure")

    outcome = run_target(plan, PreSimFailure())

    assert outcome.exit_code == 2
    simulation = coverage_mapping_document(outcome.detail)
    pre_sim = simulation["tests"][0]["pre_sim"]
    assert pre_sim["status"] == "failed"
    assert "stdout_tail" not in pre_sim
    assert "stderr_tail" not in pre_sim
    assert (pre_sim["returncode"], pre_sim["command_count"]) == (3, 1)
    assert simulation["tests"][0]["error_tail"] == (
        "Pre-Sim Commands failed (failed): vector generator rejected input"
    )


def test_missing_input_is_a_design_failure_with_structured_abort_projection(
    tmp_path: Path,
) -> None:
    plan = target_plan(project(tmp_path), tmp_path)

    class MissingInput(NativeExecution):
        def run(self, request):
            self.runs.append(request)
            return SimulationRunResult(
                "fail",
                "$readmemh: Cannot open memory.hex",
                termination="fatal_init",
                failure_kind="missing_input",
                simulator_returncode=3,
            )

        def command(self, request):
            raise AssertionError("merge must not run after a design abort")

    outcome = run_target(plan, MissingInput())

    assert outcome.exit_code == 1
    assert outcome.abort_remaining is False
    simulation = coverage_mapping_document(outcome.detail)
    assert simulation["passed"] is False
    assert simulation["simulation"] == "aborted"
    assert simulation["collection"] == "incomplete"
    assert simulation["tests"][0] == {
        "name": "reset",
        "test_run": "reset@1",
        "variant": None,
        "seed": 1,
        "fingerprint": NO_DECLARED_INPUTS_FINGERPRINT,
        "verdict": "fail",
        "passed": False,
        "collection": "collector_error",
        "termination": "fatal_init",
        "failure_kind": "missing_input",
        "error_tail": "$readmemh: Cannot open memory.hex",
        "simulator_returncode": 3,
    }
    coverage_record = json.loads(outcome.coverage_record_path.read_text())
    assert coverage_record["collection"]["status"] == "incomplete"


@pytest.mark.parametrize(
    ("failure", "events", "expected_finding", "gated"),
    [
        ("missing_start", None, "COV_WINDOW_HOOK_MISSING", False),
        (
            "duplicate_start",
            [
                {"hook": "start", "sequence": 1, "success": True},
                {"hook": "start", "sequence": 2, "success": True},
            ],
            "COV_WINDOW_HOOK_DUPLICATE",
            True,
        ),
        (
            "duplicate_write",
            [
                {"hook": "write", "sequence": 1, "success": True},
                {"hook": "write", "sequence": 2, "success": True},
            ],
            "COV_WRITE_HOOK_DUPLICATE",
            False,
        ),
    ],
)
def test_invalid_hook_evidence_withholds_scores_but_retains_diagnostics(
    tmp_path: Path,
    failure: str,
    events: list[dict[str, object]] | None,
    expected_finding: str,
    gated: bool,
) -> None:
    plan = _invalid_hook_plan(tmp_path, failure, gated)
    outcome = run_target(plan, InvalidHookExecution(events))
    _assert_invalid_hook_coverage_record(outcome, plan, events, expected_finding, gated)
    _assert_invalid_hook_consumers(outcome)


def _invalid_hook_plan(tmp_path: Path, failure: str, gated: bool):
    context = project(tmp_path)
    if gated:
        context = _gated(context, replace(_LINE_100, tests=("reset",)))
    plan = target_plan(context, tmp_path, tests=("reset",))
    request = plan.collection_request
    assert request is not None
    custom_main = failure == "duplicate_write"
    target = replace(
        request.target,
        harness="custom_main" if custom_main else "generated_main",
        custom_main_hooks=("write_hook",) if custom_main else (),
    )
    return replace(
        plan, collection_request=replace(request, target=target, reset_included=custom_main)
    )


class InvalidHookExecution(NativeExecution):
    def __init__(self, events: list[dict[str, object]] | None) -> None:
        super().__init__()
        self.events = events

    def run(self, request):
        if self.before_launch is not None:
            # The real execution calls this after Pre-Sim, before its launch.
            self.before_launch()
        self.runs.append(request)
        request.raw_path.parent.mkdir(parents=True, exist_ok=True)
        request.raw_path.write_text(self.payload(self.hits), encoding="utf-8")
        if self.events is not None:
            assert request.hook_evidence_path is not None
            request.hook_evidence_path.parent.mkdir(parents=True, exist_ok=True)
            request.hook_evidence_path.write_text(
                json.dumps(
                    {
                        "$schema": "booley.coverage-hook/v1",
                        "run_id": request.run_id,
                        "events": self.events,
                    }
                ),
                encoding="utf-8",
            )
        return SimulationRunResult("pass")


def _assert_invalid_hook_coverage_record(outcome, plan, events, expected_finding, gated) -> None:
    assert outcome.exit_code == 2
    document = json.loads(outcome.coverage_record_path.read_text(encoding="utf-8"))
    assert document["$schema"] == "booley.coverage-record/v1"
    assert document["collection"]["status"] == "collector_error"
    assert document["scoring"] == {"status": "invalid", "reason": "collector_error"}
    assert document["rollups"] == []
    assert document["source_rollups"] == []
    assert document["point_store"]["point_count"] > 0
    assert any(item["kind"] == "raw_native" for item in document["artifacts"])
    if events is not None:
        assert any(item["kind"] == "coverage_hook_evidence" for item in document["artifacts"])
    assert expected_finding in {item["code"] for item in document["findings"]}
    with open_coverage_sqlite_query(
        outcome.coverage_record_path, DurableTargetIdentity(plan.handle.identity)
    ) as query:
        meta = query.metadata
    assert meta.total_points > 0
    assert meta.rollups == ()
    target_dir = outcome.coverage_record_path.parent
    owned = {(target_dir / artifact.path).absolute() for artifact in meta.artifacts}
    assert all(path.absolute() in owned for path in target_dir.glob("hooks/*.json"))
    if gated:
        assert meta.evaluation["status"] == "blocked"
        assert meta.evaluation["metrics"] == ()
        assert all(
            item["code"] != "COV_EVAL_EMPTY_DENOMINATOR" for item in meta.evaluation["diagnostics"]
        )


def _assert_invalid_hook_consumers(outcome: CoverageTargetOutcome) -> None:
    assert outcome.detail["passed"] is True
    assert outcome.detail["collection"] == "collector_error"


@pytest.mark.parametrize(
    "verdict,hits,tests,expected,evaluation",
    [
        ("pass", 2, None, 0, "pass"),
        ("fail", 2, None, 1, "pass"),
        ("pass", 0, None, 0, "fail"),
        ("fail", 0, None, 1, "fail"),
        ("pass", 2, ("reset",), 2, "blocked"),
    ],
)
def test_gated_verdicts_preserve_independent_truth(
    tmp_path, verdict, hits, tests, expected, evaluation
):
    criterion = replace(_LINE_100, tests=("reset", "wrap"))
    plan = target_plan(_gated(project(tmp_path), criterion), tmp_path, tests=tests)
    outcome = run_target(plan, NativeExecution(verdict=verdict, hits=hits))
    assert outcome.exit_code == expected
    document = json.loads(outcome.coverage_record_path.read_text())
    assert document["evaluation"]["status"] == evaluation
    assert {run["simulation_verdict"] for run in document["tests"]["runs"]} == {verdict}


def test_all_tests_criterion_reports_suite_mismatch_after_configured_skip(tmp_path):
    context = replace(_gated(project(tmp_path)), skipped_tests={"sim_0": ("wrap",)})
    plan = target_plan(context, tmp_path)
    assert plan.selected_tests == ("reset",)

    outcome = run_target(plan, NativeExecution())

    assert outcome.exit_code == 2
    evaluation = json.loads(outcome.coverage_record_path.read_text())["evaluation"]
    assert evaluation["status"] == "blocked"
    assert [item["code"] for item in evaluation["diagnostics"]] == ["COV_EVAL_SUITE_MISMATCH"]


@pytest.mark.parametrize(
    "payload,missing",
    [
        (None, True),
        ("# SystemC::Coverage-4\n", False),
        ("# SystemC::Coverage-3\ninvalid\n", False),
    ],
)
def test_collector_errors_are_durable_command_errors_without_changing_simulation(
    tmp_path, payload, missing
):
    plan = target_plan(project(tmp_path), tmp_path)

    class BrokenNative(NativeExecution):
        def payload(self, hits):
            return payload

    outcome = run_target(plan, BrokenNative(missing=missing))
    assert outcome.exit_code == 2
    document = json.loads(outcome.coverage_record_path.read_text())
    with open_coverage_sqlite_query(
        outcome.coverage_record_path, DurableTargetIdentity(plan.handle.identity)
    ):
        pass
    assert document["evaluation"]["status"] == "not_requested"
    assert document["findings"]
    assert coverage_mapping_document(outcome.detail)["passed"] is True


def _run_with_waivers(
    tmp_path: Path,
    waiver_config,
    *,
    invocation: str,
    gated: bool = False,
    no_waivers: bool = False,
    prepare=None,
):
    """Run ``sim_0`` once under ``reports/sim/<invocation>``; return (plan, outcome)."""
    context = prepare() if prepare is not None else project(tmp_path)
    context = replace(_gated(context) if gated else context, waiver_config=waiver_config)
    plan = target_plan(context, tmp_path, no_waivers=no_waivers, invocation=invocation)
    return plan, run_target(plan, NativeExecution())


def test_ungated_run_applies_approved_waivers_and_no_waivers_reports_raw(tmp_path):

    from booley.flows.sim.coverage_waiver_entries import point_id_lines, source_lines_sha256

    context = project(tmp_path)
    _plan, first = _run_with_waivers(tmp_path, None, invocation="1", prepare=lambda: context)
    assert first.exit_code == 0
    with open_coverage_sqlite_query(first.coverage_record_path) as query:
        point_id = query.points(limit=1).items[0].point.id
    lines = point_id_lines(point_id)
    assert lines is not None
    digest = source_lines_sha256((tmp_path / "rtl/counter.sv").read_bytes(), lines[1], lines[2])
    assert digest is not None
    waiver_file = tmp_path / "project-data/coverage-waivers/rtl/counter.sv.toml"
    waiver_file.parent.mkdir(parents=True)
    waiver_file.write_text(
        f'''schema = "booley.coverage-waivers/v2"

[[waiver]]
target = "acme:demo:counter:1#sim_0"
point_id = "{point_id}"
reason = "excluded"
justification = "Reserved behavior is intentionally excluded."
source_lines_sha256 = "{digest}"
''',
        encoding="utf-8",
    )
    config = CoverageWaiverConfig("project_data_repository", "coverage-waivers")

    _plan, second = _run_with_waivers(tmp_path, config, invocation="2", prepare=lambda: context)
    assert second.exit_code == 0
    with open_coverage_sqlite_query(second.coverage_record_path) as query:
        second_meta = query.metadata
        second_first_point = query.points(limit=1).items[0].point
        session = CoverageEvidenceSession(query, None)
        matched = session.query({"view": "points", "disposition": "waived"})["matched_points"]
    assert second_meta.evaluation["status"] == "not_requested"
    assert second_first_point.disposition["kind"] == "waived"
    rollup = second_meta.rollups[0]
    assert (rollup.eligible_points, rollup.waived_points, rollup.percent) == (0, 1, None)
    assert matched == 1

    _plan, third = _run_with_waivers(
        tmp_path, config, invocation="3", no_waivers=True, prepare=lambda: context
    )
    assert third.exit_code == 0
    with open_coverage_sqlite_query(third.coverage_record_path) as query:
        raw_meta = query.metadata
        raw_first_point = query.points(limit=1).items[0].point
    assert raw_meta.evaluation["status"] == "not_requested"
    assert raw_first_point.disposition["kind"] == "eligible"
    assert (raw_meta.rollups[0].eligible_points, raw_meta.rollups[0].waived_points) == (1, 0)


@pytest.mark.parametrize("invalid", ["unsafe_directory", "malformed_file"])
def test_invalid_waivers_block_every_coverage_run(tmp_path, invalid):

    results = {}
    for gated in (False, True):
        root = tmp_path / f"gated-{gated}"
        root.mkdir()
        context = project(root)
        if invalid == "unsafe_directory":
            config = CoverageWaiverConfig("rtl_repository", "../unsafe")
        else:
            bad = root / "project-data/coverage-waivers/rtl/counter.sv.toml"
            bad.parent.mkdir(parents=True)
            bad.write_text("this is = not [valid toml\n", encoding="utf-8")
            config = CoverageWaiverConfig("project_data_repository", "coverage-waivers")
        _plan, outcome = _run_with_waivers(
            root, config, invocation="1", gated=gated, prepare=lambda context=context: context
        )
        assert outcome.exit_code == 2
        document = json.loads(outcome.coverage_record_path.read_text())
        assert document["evaluation"]["status"] == "blocked"
        assert document["collection"]["status"] == "complete"
        results[gated] = [
            (item["code"], item["pointer"], item["message"])
            for item in document["evaluation"]["diagnostics"]
        ]
    assert results[False] and results[False] == results[True]
    if invalid == "unsafe_directory":
        assert results[False][0][0] == "COV_WAIVER_DIRECTORY_UNSAFE"


def test_no_waivers_criterion_skips_invalid_waivers(tmp_path):
    _plan, outcome = _run_with_waivers(
        tmp_path,
        CoverageWaiverConfig("rtl_repository", "../unsafe"),
        invocation="1",
        gated=True,
        no_waivers=True,
    )
    evaluation = json.loads(outcome.coverage_record_path.read_text())["evaluation"]
    assert evaluation["status"] != "blocked"
    assert evaluation["approved_waiver_set_digest"] == (
        load_approved_waiver_set(None, tmp_path, ()).digest
    )


def test_unknown_native_records_remain_in_canonical_coverage_record(tmp_path):
    plan = target_plan(project(tmp_path), tmp_path)

    class FutureNative(NativeExecution):
        def payload(self, hits):
            known = super().payload(hits)
            return known + known.splitlines(keepends=True)[1].replace("\x02line", "\x02future")

    outcome = run_target(plan, FutureNative())
    assert outcome.exit_code == 0
    document = json.loads(outcome.coverage_record_path.read_text())
    assert document["normalization"]["status"] == "complete_with_unknown_records"
    records = document["normalization"]["unrecognized_records"]
    assert len(records) == 2
    assert records[0]["native_type"] == "future"
    assert records[0]["hits"] == 2
    assert "native_key" in records[0]


@pytest.mark.parametrize("failure_at", ["merge", "second_run"])
def test_infrastructure_failure_preserves_completed_simulation_truth(tmp_path, failure_at):
    plan = target_plan(project(tmp_path), tmp_path)

    class Interrupted(NativeExecution):
        def run(self, request):
            if failure_at == "second_run" and self.runs:
                raise FileNotFoundError("runner unavailable")
            return super().run(request)

        def command(self, request):
            raise FileNotFoundError("merge executable unavailable")

    outcome = run_target(plan, Interrupted())
    assert outcome.exit_code == 2
    assert outcome.abort_remaining is True
    with open_coverage_sqlite_query(
        outcome.coverage_record_path, DurableTargetIdentity(plan.handle.identity)
    ) as query:
        meta = query.metadata
    expected = ["pass", "pass"] if failure_at == "merge" else ["pass", "inconclusive"]
    assert [run.simulation_verdict for run in meta.runs] == expected
    assert meta.collection["status"] == "collector_error"
    assert meta.evaluation["status"] == "not_requested"
    simulation = coverage_mapping_document(outcome.detail)
    assert [run["verdict"] for run in simulation["tests"]] == expected
    assert simulation["passed"] is (failure_at == "merge")
    assert simulation["simulation"] == ("pass" if failure_at == "merge" else "inconclusive")


def test_merge_failure_keeps_simulation_truth_when_later_publication_fails(tmp_path):
    plan = target_plan(project(tmp_path), tmp_path)

    class MergeUnavailable(NativeExecution):
        def command(self, request):
            return SimulationCommandResult(1, stderr="merge executable unavailable")

    def checkpoint(boundary):
        if boundary == "after:coverage_record":
            raise OSError("injected post-merge publication failure")

    with inject_faults(checkpoint):
        outcome = run_target(plan, MergeUnavailable())

    assert outcome.exit_code == 2
    assert outcome.detail["passed"] is True
    assert outcome.detail["simulation"] == "pass"
    assert outcome.detail["collection"] == "infrastructure_error"
    assert outcome.detail["evaluation"] == "not_requested"
    assert outcome.detail["error"] == "injected post-merge publication failure"


def test_build_infrastructure_failure_does_not_invent_a_simulation_verdict(tmp_path):
    plan = target_plan(project(tmp_path), tmp_path)

    class Unavailable(NativeExecution):
        def build(self, request):
            return SimulationBuildResult(False, "builder unavailable", infrastructure_error=True)

    outcome = run_target(plan, Unavailable())

    assert outcome.exit_code == 2
    assert outcome.detail["passed"] is None
    assert outcome.detail["simulation"] == "not_run"
    assert outcome.detail["collection"] == "infrastructure_error"


def test_real_adapter_reports_missing_verilator_provenance_as_shared_failure(tmp_path):
    plan = target_plan(project(tmp_path), tmp_path)
    execution = VerilatorCoverageExecution(
        plan.handle,
        invoke=lambda command, timeout: SubprocessResult(
            0, f"Verilator {PINNED_VERILATOR.tag.removeprefix('v')}", ""
        ),
        options=SimulationOptions(),
        provenance_path=tmp_path / "missing-provenance",
    )
    outcome = run_target(plan, execution)
    assert outcome.exit_code == 2
    assert outcome.abort_remaining is True
    assert outcome.detail["simulation"] == "not_run"
    assert outcome.detail["passed"] is None
    assert outcome.coverage_record_path.is_file()


def test_target_transaction_never_resumes_existing_native_state(tmp_path):
    plan = target_plan(project(tmp_path), tmp_path)
    original = run_target(plan, NativeExecution())
    before = original.coverage_record_path.read_bytes()
    second = NativeExecution(verdict="fail")
    outcome = run_target(plan, second)
    assert outcome.exit_code == 2
    assert second.runs == []
    assert original.coverage_record_path.read_bytes() == before


def persistence_fault(boundary):
    original_replace, original_link = Path.replace, os.link
    filenames = {"point_store": "coverage.sqlite", "coverage_record": "coverage.json"}

    def replace_file(source, destination):
        if Path(destination).name == filenames.get(boundary):
            raise OSError(f"injected {boundary} failure")
        return original_replace(source, destination)

    def link_file(source, destination, **kwargs):
        # The point store and manifest are published by linking them into place.
        if Path(destination).name == filenames.get(boundary):
            raise OSError(f"injected {boundary} failure")
        return original_link(source, destination, **kwargs)

    return replace_file, link_file


def gated_plan(tmp_path):
    """A coverage-gated Target plan whose Simulation Record publishes under ``reports/sim/1``."""
    return target_plan(_gated(project(tmp_path)), tmp_path)


def gap_project(tmp_path, sources=None, *, includes=(), testbench=None):
    """A one-Target project whose rtl fileset adds ``sources`` (path to text) to counter.sv.

    ``includes`` names rtl paths flagged ``is_include_file``; ``testbench`` maps paths into a
    ``tb``-tagged fileset.
    """
    sources = {"rtl/unused.sv": "module unused; endmodule\n"} if sources is None else sources
    testbench = testbench or {}
    tmp_path.mkdir(exist_ok=True)
    context = project(tmp_path)
    (tmp_path / "tb").mkdir()
    for path, text in {**sources, **testbench}.items():
        (tmp_path / path).write_text(text)

    def entries(paths, flag=""):
        return "".join(
            f"      - {p}: {{file_type: systemVerilogSource{flag if p in includes else ''}}}\n"
            for p in paths
        )

    tb_fileset = f"  tb:\n    files:\n{entries(testbench)}    tags: [tb]\n" if testbench else ""
    (tmp_path / "counter.core").write_text(
        "CAPI=2:\nname: acme:demo:counter:1\nfilesets:\n  rtl:\n    files:\n"
        f"{entries(['rtl/counter.sv', *sources], ', is_include_file: true')}"
        f"{tb_fileset}targets:\n  sim_0:\n    flow: sim\n    default_tool: verilator\n"
        "    flow_options: {tool: verilator}\n"
        f"    filesets: [rtl{', tb' if testbench else ''}]\n    toplevel: counter\n"
    )
    return context


def gap_plan(tmp_path, sources=None, *, includes=(), testbench=None, criterion=False):
    """A ``gap_project`` Target plan; ``criterion`` binds a 100% line Criterion to the Target."""
    context = gap_project(tmp_path, sources, includes=includes, testbench=testbench)
    return target_plan(_gated(context) if criterion else context, tmp_path)


def test_direct_publication_preserves_source_gaps(tmp_path):
    plan = gap_plan(tmp_path / "gap", criterion=True)
    outcome = run_target(plan, NativeExecution())
    with open_coverage_sqlite_query(outcome.coverage_record_path) as query:
        meta = query.metadata
        assert gaps.source_gap_paths(meta) == ("rtl/unused.sv",)
        session = CoverageEvidenceSession(query, None)
        assert session.query({"view": "zero_point_sources"})["paths"] == ["rtl/unused.sv"]
    # The finding is advisory: exit code, Criterion and verdict match a project without the gap.
    clean = gap_plan(tmp_path / "clean", {}, criterion=True)
    baseline = run_target(clean, NativeExecution())
    with open_coverage_sqlite_query(baseline.coverage_record_path) as query:
        other = query.metadata
    assert not gaps.source_gap_paths(other)
    assert (outcome.exit_code, meta.evaluation, meta.rollups) == (
        baseline.exit_code,
        other.evaluation,
        other.rollups,
    )
    assert meta.evaluation["status"] == "pass"
    assert [r.simulation_verdict for r in meta.runs] == [r.simulation_verdict for r in other.runs]


def test_incomplete_collection_never_accuses_module_sources(tmp_path):
    execution = NativeExecution()
    execution.missing = True
    outcome = run_target(gap_plan(tmp_path), execution)
    with open_coverage_sqlite_query(outcome.coverage_record_path) as query:
        meta = query.metadata
    assert outcome.exit_code == 2
    assert not any(f.code == GAP_CODE for f in meta.findings)


@pytest.mark.parametrize("boundary", ["point_store", "coverage_record"])
def test_persistence_boundaries_abort_with_a_truthful_outcome(tmp_path, monkeypatch, boundary):
    plan = gated_plan(tmp_path)
    replace_file, link_file = persistence_fault(boundary)
    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", replace_file)
        patch.setattr(os, "link", link_file)
        outcome = run_target(plan, NativeExecution(verdict="fail", hits=0))
    assert outcome.exit_code == 2
    assert outcome.abort_remaining
    assert not outcome.coverage_record_path.exists()
    assert not (outcome.coverage_record_path.parent / "simulation.json").exists()
    assert outcome.detail["evaluation"] == "blocked"
    assert outcome.detail["simulation"] == "fail"
    assert outcome.detail["passed"] is False
    assert outcome.detail["collection"] == "infrastructure_error"


def test_direct_coverage_outcome_includes_metrics(tmp_path):

    context = project(tmp_path)
    for number, (gated, invalid) in enumerate(((False, False), (True, False), (True, True)), 1):
        plan, outcome = _run_with_waivers(
            tmp_path,
            CoverageWaiverConfig("rtl_repository", "../unsafe") if invalid else None,
            invocation=str(number),
            gated=gated,
            prepare=lambda: context,
        )
        assert "coverage_metrics" in outcome.detail
        floor, met = (100, True) if gated else (None, None)
        expected = {"line": {"percent": 100.0, "threshold": floor, "met": met}}
        assert outcome.detail["coverage_metrics"] == expected
        document = json.loads(outcome.coverage_record_path.read_text())
        assert document["evaluation"]["thresholds"] == ({"line": 100} if gated else {})
        assert outcome.detail["evaluation"] == (
            "blocked" if invalid else "pass" if gated else "not_requested"
        )
        assert outcome.exit_code == (2 if invalid else 0)
        if invalid:
            assert document["evaluation"]["metrics"] == []
        retained_plan = replace(plan, invocation_dir=tmp_path / "reports/sim" / str(number + 3))

        def checkpoint(boundary):
            if boundary == "after:coverage_record":
                raise OSError("publication interrupted")

        with inject_faults(checkpoint):
            retained = run_target(retained_plan, NativeExecution())
        assert retained.exit_code == 2 and retained.detail["coverage_metrics"] == expected

    with open_coverage_sqlite_query(outcome.coverage_record_path) as query:
        meta = query.metadata
    for covered, eligible, percent, met in ((2, 3, 66.67, False), (0, 0, None, False)):
        rollup = replace(
            meta.rollups[0], covered_points=covered, eligible_points=eligible, percent=percent
        )
        edge = replace(
            meta,
            rollups=(rollup,),
            evaluation=freeze_coverage_mapping({"thresholds": {"line": 66.67}}),
        )
        assert coverage_metrics(edge) == {
            "line": {"percent": percent, "threshold": 66.67, "met": met}
        }


def test_direct_coverage_build_failure_reports_not_run(tmp_path):
    class _BuildFailExecution(NativeExecution):
        def build(self, request):
            self.builds += 1
            return SimulationBuildResult(False, "%Error: syntax error")

    plan = target_plan(project(tmp_path), tmp_path, tests=("reset",))
    outcome = run_target(plan, _BuildFailExecution())
    assert outcome.exit_code == 2
    assert outcome.detail["passed"] is None
    assert outcome.detail["simulation"] == "not_run"
