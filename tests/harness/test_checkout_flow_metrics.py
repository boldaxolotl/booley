"""A clean-checkout Flow run returns its typed values or why it has none (issue #3950).

Each test runs the real ``sim`` or ``lint`` Flow in-process with only the process edge faked,
so it writes the ``report.json`` the checkout runner reads. It then settles a finished
child on that report directory, as the runner does after its child exits. The
child-process half is covered with a stub Flow in ``test_checkout_flow.py``. The runner
modules are imported inside the test bodies so a missing one fails the test, not collection.
"""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from booley.flows.base import SubprocessResult
from booley.flows.sim.backends.cocotb_results import find_import_failure
from booley.flows.sim.flow import SimulateFlow
from booley.flows.sim.request import SimRequest
from booley.runtime import job_records
from tests.flows.conftest import _set_flow_project_root
from tests.flows.lint import linter_run_fake
from tests.flows.lint.linter_run_fake import stub_resolved
from tests.flows.lint.test_flow import _REAL_CATALOG_BUILD, _target_handle
from tests.flows.sim.conftest import (
    bare_identity_for_targets_without_a_core,
    declared_trace_files_convert_after_the_run,
    explicit_surface_for_lightweight_target_handles,
)
from tests.flows.sim.simulation_record_boundary import (
    FAIL_PROCESS,
    PASS_PROCESS,
    run_simulation_record_sim,
)
from tests.flows.sim.simulation_record_test_support import _observation, _simulation_outcome
from tests.flows.sim.test_cocotb import _cocotb_output, _run_cocotb
from tests.flows.sim.test_coverage_invocation import project
from tests.flows.sim.test_sim_flow_metrics import (
    _MixedCoverageExecution,
    _TimedOutCoverageExecution,
)
from tests.harness.process_fake import FakeProcess
from tests.target_test_support import install_lenient_target_catalog

if TYPE_CHECKING:
    from booley.harness.checkout_flow import CheckoutFlowResult

# The conftest fixtures the Flow tests rely on are imported so they apply here too.
__all__ = [
    "_set_flow_project_root",
    "bare_identity_for_targets_without_a_core",
    "declared_trace_files_convert_after_the_run",
    "explicit_surface_for_lightweight_target_handles",
]

RUN_ID = "run-metrics-1"
LINT_WARNINGS = (
    "%Warning-UNUSEDSIGNAL: rtl/mod_a.sv:42:5: Signal is not used: 'foo'\n"
    "%Warning-UNDRIVEN: rtl/mod_a.sv:100:3: Signal is not driven: 'bar'\n"
)
LINT_ERROR = "%Error: rtl/mod_a.sv:3:1: syntax error\n"


def checkout_result(outer: Path, flow: str, exit_code: int) -> CheckoutFlowResult:
    """The runner's view of a *flow* run whose reports are under ``outer/flow-reports``."""
    from booley.harness.checkout_flow import CheckoutFlowChild, CheckoutFlowRequest

    final = job_records.JobRecord(RUN_ID, flow, "2026-11-13T00:00:00Z", 60)
    final.status = "done" if exit_code == 0 else "failed"
    final.exit_code = exit_code
    outer.mkdir(parents=True, exist_ok=True)
    log = outer / "job.log"
    log.write_bytes(b"")
    request = CheckoutFlowRequest(outer, outer, outer, flow, "t")
    process: Any = FakeProcess(exit_code)
    return CheckoutFlowChild(
        process, request, RUN_ID, final, outer, log, outer, outer / "gone"
    ).settle()


def sim_result(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process: SubprocessResult,
    *,
    tests: list[str] | None = None,
    build: SubprocessResult | None = None,
) -> CheckoutFlowResult:
    """Run the ``sim`` Flow for Target ``lite`` and return what the runner would."""
    monkeypatch.setenv("BOOLEY_RUN_ID", RUN_ID)
    outer = tmp_path / "out"
    work = tmp_path / "work"
    work.mkdir(parents=True)
    run = run_simulation_record_sim(
        work,
        monkeypatch,
        {"lite": tests or ["t1"]},
        process,
        build=build,
        report_dir=outer / "flow-reports",
        target="lite",
    )
    return checkout_result(outer, "sim", run.result.exit_code)


def lint_result(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    execution: SubprocessResult | None = None,
    *,
    prepare_error: Exception | None = None,
) -> CheckoutFlowResult:
    """Run the ``lint`` Flow for Target ``lite`` with a faked linter and return the runner's view."""
    monkeypatch.setenv("BOOLEY_RUN_ID", RUN_ID)
    outer = tmp_path / "out"
    work = tmp_path / "work"
    work.mkdir(parents=True)

    def resolved(handle: Any, build_root: Path) -> object:
        if prepare_error is not None:
            raise prepare_error
        return stub_resolved(build_root=build_root)

    with monkeypatch.context() as scoped:
        install_lenient_target_catalog(
            scoped,
            real_catalog_build=_REAL_CATALOG_BUILD,
            fallback_handle=lambda root, token: _target_handle(token, project_root=root),
        )
        run = linter_run_fake.install(tmp_path, scoped)
        result, _commands = run(
            *([execution] if execution is not None else []),
            args=("--report-dir", str(outer / "flow-reports")),
            work_dir=work,
            resolved=resolved,
        )
    return checkout_result(outer, "lint", result.exit_code)


def linter_output(
    stdout: str, *, returncode: int = 0, timed_out: bool = False, oom_killed: bool = False
) -> SubprocessResult:
    """What the faked linter process returned."""
    return SubprocessResult(
        returncode=returncode,
        stdout=stdout,
        stderr="",
        timed_out=timed_out,
        oom_killed=oom_killed,
        duration_s=0.5,
    )


def coverage_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, execution: Any, *, booley_toml: str = ""
) -> CheckoutFlowResult:
    """Run ``sim --coverage`` on a two-test Target and return the runner's view."""
    monkeypatch.setenv("BOOLEY_CONTAINER", "1")
    monkeypatch.setenv("BOOLEY_RUN_ID", RUN_ID)
    work = tmp_path / "work"
    work.mkdir(parents=True)
    project(work)
    data = work / ".booley"
    (data / "config").mkdir(parents=True, exist_ok=True)
    (data / "config" / "tests.toml").write_text('[sim_0]\ntests = ["reset", "wrap"]\n')
    if booley_toml:
        (data / "config" / "booley.toml").write_text(booley_toml, encoding="utf-8", newline="\n")
    outer = tmp_path / "out"
    flow = SimulateFlow(coverage_execution=lambda *_args: execution)
    result = flow.execute(
        SimRequest(target="sim_0", work_dir=work, coverage=True, report_dir=outer / "flow-reports")
    )
    return checkout_result(outer, "sim", result.exit_code)


def judged(result: CheckoutFlowResult, rules_flow: str, key: str, metric: str) -> tuple[Any, int]:
    """Judge ``<metric>_max = 0`` against a Target's returned values (or its excerpt)."""
    from booley.measurement.metrics_file import Bound, TableRules
    from booley.measurement.verdicts import (
        FlowFailed,
        FlowValues,
        evaluate_table,
        measure_exit_code,
    )

    rules = TableRules(
        "t", "vlnv:x#t", rules_flow, (Bound(key, metric, "max", 0, None, None, None),), ()
    )
    if result.metrics:
        (values,) = result.metrics.values()
        outcome: Any = FlowValues(values, values.clocks)
    else:
        assert result.excerpt is not None
        outcome = FlowFailed(result.excerpt)
    verdicts = evaluate_table(rules, outcome)
    return verdicts, measure_exit_code(v.verdict for v in verdicts)


def test_sim_and_lint_runs_return_their_typed_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sim = sim_result(tmp_path / "sim", monkeypatch, PASS_PROCESS)
    lint = lint_result(tmp_path / "lint", monkeypatch, linter_output(LINT_WARNINGS))

    (sim_values,) = sim.metrics.values()
    assert sim_values.plain == {"tests_failed": 0, "tests_total": 1}
    assert sim_values.per_test == {"cycle_count": {"t1@1": 2561}}
    (lint_values,) = lint.metrics.values()
    assert lint_values.plain == {"warnings": 2, "errors": 0}
    assert (sim.unavailable, lint.unavailable) == ({}, {})
    assert (sim.implementation_baselines, lint.implementation_baselines) == ({}, {})


_WAIVERS = '[coverage.waivers]\nanchor = "project_data_repository"\ndirectory = "{}"\n'
_ABSENT_WAIVERS = _WAIVERS.format("missing-waivers")
_BLOCKED_WAIVERS = _WAIVERS.format("booley.toml")


@pytest.mark.parametrize(
    "booley_toml",
    [
        pytest.param("", id="no-waivers-configured"),
        pytest.param(_ABSENT_WAIVERS, id="absent-waiver-directory"),
    ],
)
def test_coverage_run_returns_coverage_percents_with_test_counts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, booley_toml: str
) -> None:
    result = coverage_result(
        tmp_path, monkeypatch, _MixedCoverageExecution(), booley_toml=booley_toml
    )

    (values,) = result.metrics.values()
    assert values.plain == {
        "tests_failed": 0,
        "tests_total": 2,
        "line_coverage": 50.0,
        "branch_coverage": 75.0,
        "expression_coverage": 100.0,
        "toggle_coverage": 200 / 3,
        "cover_property_coverage": 20.0,
    }
    assert result.unavailable == {}
    assert judged(result, "coverage", "line_coverage_max", "line_coverage")[1] == 1


@pytest.mark.parametrize(
    ("noise", "fragments"),
    [
        pytest.param(
            "Failed to import module tb_top: ModuleNotFoundError: No module named 'pyuvm'\n",
            ("tb_top", "pyuvm"),
            id="cocotb-1x",
        ),
        pytest.param(
            (
                Path(__file__).parents[1] / "fixtures/cocotb_results/2.1.0/import-missing.log"
            ).read_text(encoding="utf-8"),
            ("import_missing_cases", "qa_no_such_module_xyz"),
            id="cocotb-2x",
        ),
    ],
)
def test_missing_tool_and_cocotb_import_failure_return_no_values_and_an_excerpt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, noise: str, fragments: tuple[str, str]
) -> None:
    from booley.measurement.metrics_file import Bound, TableRules
    from booley.measurement.verdicts import FlowFailed, evaluate_table, measure_exit_code

    # What the sandbox prints with verilator off PATH, in a record of 12 Test Runs.
    build = SubprocessResult(
        returncode=127,
        stdout=(
            "/bin/sh: 1: verilator: not found\n"
            "make: *** [Makefile:9: Vtop] Error 127\n"
            "ERROR: Verilator elaboration failed (rc=127)\n"
        ),
    )
    missing = sim_result(
        tmp_path / "missing",
        monkeypatch,
        PASS_PROCESS,
        tests=[f"t{index}" for index in range(12)],
        build=build,
    )
    import_failure = tmp_path / "cocotb"
    import_failure.mkdir()
    monkeypatch.setenv("BOOLEY_RUN_ID", RUN_ID)
    # The run half swaps "results.xml not found" for the import failure it finds in the output.
    detail = find_import_failure(noise)
    stdout = noise + _cocotb_output([], state="missing", detail=detail, passed=False)
    _run_cocotb(
        import_failure, monkeypatch, stdout, report_dir=import_failure / "out" / "flow-reports"
    )
    cocotb = checkout_result(import_failure / "out", "sim", 1)

    rules = TableRules(
        "t",
        "vlnv:x#t",
        "sim",
        (Bound("tests_total_min", "tests_total", "min", 1, None, None, None),),
        (),
    )
    for result, expected in ((missing, ("missing tool: verilator",)), (cocotb, fragments)):
        assert result.metrics == {}
        assert result.excerpt is not None
        assert all(fragment in result.excerpt for fragment in expected), result.excerpt
        verdicts = evaluate_table(rules, FlowFailed(result.excerpt))
        assert [v.detail for v in verdicts] == [result.excerpt]
        assert measure_exit_code(v.verdict for v in verdicts) == 2
    (reason,) = cocotb.unavailable.values()
    assert all(fragment in reason for fragment in fragments)


def unfinished_simulation_record_result(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    observations: list[dict[str, Any]],
    *,
    complete: bool,
) -> CheckoutFlowResult:
    """The runner's view of a ``sim`` run that stopped, reported by the production failure path."""
    monkeypatch.setenv("BOOLEY_RUN_ID", RUN_ID)
    outcome = _simulation_outcome(tmp_path, observations, complete=complete)
    # private: no public input makes the engine raise after observing some tests.
    reported = SimulateFlow()._ordinary_simulation_record_failure(
        RuntimeError("stopped"), [outcome]
    )
    report = tmp_path / "out" / "flow-reports" / "sim" / "1" / "report.json"
    report.parent.mkdir(parents=True)
    document = {"run_id": RUN_ID, "detail": reported.detail, "report_text": reported.report_text}
    report.write_text(json.dumps(document), encoding="utf-8")
    return checkout_result(tmp_path / "out", "sim", reported.exit_code)


class _MergeFailsExecution(_MixedCoverageExecution):
    def command(self, *args: Any, **kwargs: Any) -> Any:
        from booley.flows.sim.verilator_coverage import SimulationCommandResult

        return SimulationCommandResult(1)


def test_target_whose_values_cannot_be_produced_returns_the_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from booley.measurement.run_document import Verdict

    errored = _observation("t1") | {
        "execution": "setup_error",
        "failure_class": "infrastructure",
        "functional": "not_observed",
        "detail": {"reason": "simulator build crashed"},
    }
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    cases = {
        "did not finish": unfinished_simulation_record_result(
            tmp_path / "a", monkeypatch, [_observation("t1")], complete=False
        ),
        "infrastructure error": unfinished_simulation_record_result(
            tmp_path / "b", monkeypatch, [errored], complete=True
        ),
        "Timed out": lint_result(
            tmp_path / "c", monkeypatch, linter_output("", returncode=-9, timed_out=True)
        ),
        "lint setup failed": lint_result(
            tmp_path / "d", monkeypatch, prepare_error=RuntimeError("broken setup")
        ),
        "running out of memory": lint_result(
            tmp_path / "e", monkeypatch, linter_output(LINT_ERROR, returncode=2, oom_killed=True)
        ),
        "native merge failed": coverage_result(
            tmp_path / "f", monkeypatch, _MergeFailsExecution()
        ),
        "COV_WAIVER_DIRECTORY_INVALID": coverage_result(
            tmp_path / "g", monkeypatch, _MixedCoverageExecution(), booley_toml=_BLOCKED_WAIVERS
        ),
        # A blocked evaluation still errors when the design also aborted the collection.
        "the coverage evaluation was blocked: COV_WAIVER_DIRECTORY_INVALID": coverage_result(
            tmp_path / "h", monkeypatch, _TimedOutCoverageExecution(), booley_toml=_BLOCKED_WAIVERS
        ),
    }

    for fragment, result in cases.items():
        assert result.unavailable, (fragment, result)
        (target,) = result.unavailable
        assert fragment in result.unavailable[target], fragment
        assert target not in result.metrics, fragment
        assert result.excerpt is not None and fragment in result.excerpt, fragment
    (reason,) = cases["infrastructure error"].unavailable.values()
    assert "simulator build crashed" in reason
    verdicts, code = judged(
        cases["COV_WAIVER_DIRECTORY_INVALID"], "coverage", "line_coverage_max", "line_coverage"
    )
    assert [v.verdict for v in verdicts] == [Verdict.ERROR]
    assert "COV_WAIVER_DIRECTORY_INVALID" in verdicts[0].detail
    assert code == 2


def test_failing_test_and_lint_errors_return_values_judged_unmet(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from booley.harness.checkout_flow import CheckoutFlowStatus
    from booley.measurement.run_document import Verdict

    cases: list[tuple[CheckoutFlowResult, str, str, str, int]] = [
        (
            sim_result(tmp_path / "sim", monkeypatch, FAIL_PROCESS),
            "sim",
            "tests_failed_max",
            "tests_failed",
            1,
        ),
        (
            lint_result(tmp_path / "lint", monkeypatch, linter_output(LINT_ERROR, returncode=1)),
            "lint",
            "errors_max",
            "errors",
            1,
        ),
    ]
    for result, flow, key, metric, count in cases:
        assert result.status is CheckoutFlowStatus.FAILED
        (values,) = result.metrics.values()
        assert values.plain[metric] == count
        verdicts, exit_code = judged(result, flow, key, metric)
        assert [v.verdict for v in verdicts] == [Verdict.UNMET]
        assert exit_code == 1


def _write_synth_checkout_reports(outer: Path, metrics: Any, *, exit_code: int = 0) -> None:
    from booley.flows.implementation_publication import ImplementationPublisher
    from booley.flows.implementation_report import (
        ImplementationContext,
        build_implementation_aggregate,
    )
    from booley.flows.synth.implementation_report import build_synth_implementation_report

    report_dir = outer / "flow-reports"
    invocation = report_dir / "synth" / "1"
    invocation.mkdir(parents=True, exist_ok=True)
    ctx = ImplementationContext(
        flow="synth", target="asic", eda_tool="yosys", invocation_run_id=RUN_ID
    )
    report = build_synth_implementation_report(ctx, metrics, None, fatal_timing=False)
    ImplementationPublisher(outer, report_dir, invocation).publish_report(
        report, {"passed": report.passed}
    )
    agg = build_implementation_aggregate({"asic": report})
    detail = {**agg.detail, "asic": {**metrics.qor_detail(), **metrics.status_detail()}}
    document = {"run_id": RUN_ID, "exit_code": exit_code, "detail": detail, "report_text": ""}
    (invocation / "report.json").write_bytes(json.dumps(document).encode())


def test_synth_and_fpga_checkout_runs_capture_implementation_baseline_payload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from booley.flows.fpga import implementation_report as fpga_impl_report
    from booley.flows.fpga.flow import FpgaImplFlow
    from booley.flows.synth import implementation_report as synth_impl_report
    from booley.flows.synth.mode import SynthMode
    from tests.flows.fpga.vivado_fake import FakeVivado, write_fpga_project
    from tests.flows.test_implementation_report import _UNWAIVED, _sample_synth_metrics

    monkeypatch.setenv("BOOLEY_RUN_ID", RUN_ID)
    fpga_proj = write_fpga_project(tmp_path / "fpga_proj")
    fake = FakeVivado.install(monkeypatch, fpga_proj, tmp_path / "vivado")
    fake.answer(
        metrics={
            "lut_count": 120,
            "ff_count": 210,
            "bram_count": 1.0,
            "dsp_count": 2,
            "wns_ns": 0.35,
            "whs_ns": 0.12,
            "per_clock": {"clk": {"period_ns": 10.0, "wns_ns": 0.35, "whs_ns": 0.12}},
        }
    )
    fpga_outer = tmp_path / "fpga_out"
    flow = FpgaImplFlow()
    flow.parse_args(
        [
            "--target",
            "fpga",
            "--project",
            str(fpga_proj),
            "--report-dir",
            str(fpga_outer / "flow-reports"),
        ]
    )
    fpga_outcome = flow.execute_prepared().outcome
    fpga_res = checkout_result(fpga_outer, "fpga", fpga_outcome.exit_code)
    assert set(fpga_res.implementation_baselines) == {"fpga"}
    restored_fpga = fpga_impl_report.fpga_metrics_from_baseline_payload(
        fpga_res.implementation_baselines["fpga"]
    )
    assert (restored_fpga.lut_count, restored_fpga.ff_count, restored_fpga.wns_ns) == (
        120,
        210,
        0.35,
    )
    assert restored_fpga.per_clock["clk"].period_ns == 10.0
    assert restored_fpga.recipe_fingerprint and restored_fpga.recipe_snapshot

    synth_outer = tmp_path / "synth_out"
    synth_metrics = _sample_synth_metrics(SynthMode.PHYSICAL)
    _write_synth_checkout_reports(synth_outer, synth_metrics)
    synth_res = checkout_result(synth_outer, "synth", 0)
    assert set(synth_res.implementation_baselines) == {"asic"}
    restored_synth = synth_impl_report.synth_metrics_from_baseline_payload(
        synth_res.implementation_baselines["asic"]
    )
    assert restored_synth.qor_detail() == synth_metrics.qor_detail()
    assert restored_synth.recipe_fingerprint == synth_metrics.recipe_fingerprint
    assert restored_synth.recipe_snapshot == synth_metrics.recipe_snapshot

    unwaived_outer = tmp_path / "unwaived_out"
    unwaived = replace(synth_metrics, **_UNWAIVED)
    _write_synth_checkout_reports(unwaived_outer, unwaived, exit_code=1)
    stored = checkout_result(unwaived_outer, "synth", 1).implementation_baselines["asic"]
    restored = synth_impl_report.synth_metrics_from_baseline_payload(stored)
    assert restored.synth_waiver_match == unwaived.synth_waiver_match


def test_errored_and_incomplete_implementation_checkout_runs_omit_baseline_payload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from booley.flows.fpga.flow import FpgaImplFlow
    from booley.flows.synth.mode import SynthMode
    from tests.flows.fpga.vivado_fake import FakeVivado, write_fpga_project
    from tests.flows.test_implementation_report import _sample_synth_metrics

    monkeypatch.setenv("BOOLEY_RUN_ID", RUN_ID)
    fpga_proj = write_fpga_project(tmp_path / "fpga_fail")
    fake = FakeVivado.install(monkeypatch, fpga_proj, tmp_path / "vivado_fail")
    fake.answer(returncode=1, route=False)
    fpga_outer = tmp_path / "fpga_fail_out"
    flow = FpgaImplFlow()
    flow.parse_args(
        [
            "--target",
            "fpga",
            "--project",
            str(fpga_proj),
            "--report-dir",
            str(fpga_outer / "flow-reports"),
        ]
    )
    fpga_outcome = flow.execute_prepared().outcome
    assert (
        checkout_result(fpga_outer, "fpga", fpga_outcome.exit_code).implementation_baselines == {}
    )

    synth_outer = tmp_path / "synth_fail_out"
    broken = _sample_synth_metrics(SynthMode.PHYSICAL)
    broken.ppa_complete = False
    broken.returncode = 1
    broken.termination = "design_failure"
    _write_synth_checkout_reports(synth_outer, broken, exit_code=1)
    assert checkout_result(synth_outer, "synth", 1).implementation_baselines == {}
