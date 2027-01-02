"""SimulateFlow Cocotb Target tests.

Host-runnable: the Cocotb Target is simulated through the real record path
(``SimulateFlow.execute``) with only the process edge faked
(``simulation_record_boundary``). The fake process prints canned run-half output
([COCOTB_RESULTS] + [SIM_SUMMARY] lines built with the real formatters) and the
production Cocotb adapter's verdict logic turns it into the adapter result. The
real icarus/verilator cocotb runs are the Sandbox e2e's job.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from booley.flows.base import SubprocessResult
from booley.flows.sim.adapter_transport import (
    AdapterResult,
    AdapterTestResult,
    partial_result_identity,
    work_transport_identity,
    write_adapter_result,
)
from booley.flows.sim.backends import cocotb_results as cr
from booley.flows.sim.result import format_summary
from booley.mcp.base import EXIT_ERROR, EXIT_FAILURE, EXIT_SUCCESS
from tests.booley_checkouts_support import commit_all, init_repo, isolate_git
from tests.flows.sim.simulation_record_boundary import (
    SimulationRecordSimRun,
    run_simulation_record_sim,
)
from tests.flows.sim.test_flow import SimulateFlow
from tests.time_budget import hang_guard_s

# A .core declaring a Cocotb Target (flow_options.cocotb_module).
_COCOTB_CORE_TEXT = """\
CAPI=2:
name: ::ccfg:0
description: cocotb sim fixture
filesets:
  rtl:
    files:
      - rtl/counter.sv: {file_type: systemVerilogSource}
  tb:
    files:
      - tb/test_counter.py: {file_type: user}
    tags: [tb]
targets:
  ccfg:
    filesets: [rtl, tb]
    toplevel: counter
    flow: sim
    flow_options:
      tool: icarus
      cocotb_module: test_counter
      iverilog_options: [-g2012]
"""

_TESTS = {"ccfg": ["test_reset", "test_count", "test_fail_assert"]}

_PASSING = [
    ("test_reset", "pass", ""),
    ("test_count", "pass", ""),
    ("test_fail_assert", "pass", ""),
]
# The sources the Cocotb core names; the faked build never reads them.
_CORE_FILES = {
    "ccfg.core": _COCOTB_CORE_TEXT,
    "rtl/counter.sv": "module counter; endmodule\n",
    "tb/test_counter.py": "",
}


def _cocotb_output(
    entries: list[tuple[str, str, str]],
    *,
    state: str = cr.STATE_OK,
    detail: str = "",
    sva_lines: str = "",
    sva_errors: int = 0,
    passed: bool | None = None,
) -> str:
    """Canned run-half stdout: sim noise + [COCOTB_RESULTS] + [SIM_SUMMARY].

    *sva_errors* rides the [SIM_SUMMARY] line; the record adapter ignores it
    and recounts SVA error lines over the run output itself.
    """
    results = cr.CocotbResults(
        state=state,
        detail=detail,
        tests=tuple(
            cr.CocotbTest(name=n, module="test_counter", status=s, failure_text=f)
            for n, s, f in entries
        ),
    )
    if passed is None:
        passed = bool(entries) and all(s == "pass" for _, s, _ in entries)
    return (
        f"sim noise\n{sva_lines}"
        f"{cr.format_results_line(cr.results_payload(results))}\n"
        f"{format_summary(passed, sva_errors)}\n"
    )


def _run_cocotb(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stdout: str = "",
    *,
    returncode: int = 0,
    files: dict[str, str] | None = None,
    build: SubprocessResult | None = None,
    skip: dict[str, list[str]] | None = None,
    **request: Any,
) -> SimulationRecordSimRun:
    """Run the Cocotb Target ``ccfg`` through the record with *stdout* as the run-half output."""
    process = SubprocessResult(returncode=returncode, stdout=stdout, duration_s=2.0)
    return run_simulation_record_sim(
        tmp_path,
        monkeypatch,
        _TESTS,
        process,
        files={**_CORE_FILES, **(files or {})},
        build=build,
        skip=skip,
        target="ccfg",
        **request,
    )


def _projection(tmp_path: Path) -> dict[str, Any]:
    path = tmp_path / "reports/sim/1/targets/ccfg/simulation.json"
    return json.loads(path.read_text(encoding="utf-8"))


def _grades(tmp_path: Path) -> dict[str, str]:
    """Each Test's Test Run grade in the projection."""
    return {row["test"]: row["grade"] for row in _projection(tmp_path)["test_runs"]}


def _error_tails(tmp_path: Path) -> dict[str, str]:
    return {test["name"]: test["error_tail"] for test in _projection(tmp_path)["tests"]}


# ---------------------------------------------------------------------------
# Verdict matrix (the two cocotb traps front and center)
# ---------------------------------------------------------------------------

_ALL_PASS = {name: "pass" for name, _status, _text in _PASSING}
_ALL_FAIL = dict.fromkeys(_ALL_PASS, "fail")
_ALL_INCONCLUSIVE = dict.fromkeys(_ALL_PASS, "inconclusive")
_SVA_LINE = "ERROR: rtl/counter.sv:18: counter reached error trap\n"
_NO_MATCH_XML = Path(__file__).parents[2] / "fixtures/cocotb_results/2.1.0/results-no-match.xml"
_ZERO_MATCH_IDS = ["test_reset/ifg=12", "test_reset/ifg=0"]
# The cocotb 2.0.1 shape: tests the filter excluded are listed as skipped.
_ZERO_MATCH_RESULTS = cr.CocotbResults(
    state=cr.STATE_OK,
    tests=tuple(cr.CocotbTest(name, "test_counter", "skipped") for name in _ZERO_MATCH_IDS),
)


@pytest.mark.parametrize(
    ("stdout", "returncode", "request_args", "exit_code", "grades", "fragments"),
    [
        pytest.param(_cocotb_output(_PASSING), 0, {}, EXIT_SUCCESS, _ALL_PASS, (), id="pass"),
        pytest.param(
            # Regression: exit code 0 with a failing test in the XML is FAIL;
            # the siblings stay pass (G9 shape) and the cocotb failure text is surfaced.
            _cocotb_output(
                [
                    *_PASSING[:2],
                    (
                        "test_fail_assert",
                        "fail",
                        "AssertionError: deliberate failure: count should be 0",
                    ),
                ],
                passed=False,
            ),
            0,
            {},
            EXIT_FAILURE,
            {**_ALL_PASS, "test_fail_assert": "fail"},
            ("deliberate failure",),
            id="fail",
        ),
        pytest.param(
            # Regression: exit code 0 with no results.xml is INCONCLUSIVE.
            _cocotb_output(
                [],
                state=cr.STATE_MISSING,
                detail="results.xml not found at /b/results.xml",
                passed=False,
            ),
            0,
            {},
            EXIT_FAILURE,
            _ALL_INCONCLUSIVE,
            ("INCONCLUSIVE", "results.xml not found"),
            id="missing",
        ),
        pytest.param(
            # test_fail_assert is absent from the XML.
            _cocotb_output(_PASSING[:2], passed=False),
            0,
            {},
            EXIT_FAILURE,
            {**_ALL_PASS, "test_fail_assert": "inconclusive"},
            ("no matching test ID", '"test_reset", "test_count"'),
            id="absent",
        ),
        pytest.param(
            _cocotb_output(
                [],
                state=cr.STATE_UNPARSEABLE,
                detail="results.xml is truncated or malformed: no element found",
                passed=False,
            ),
            0,
            {},
            EXIT_FAILURE,
            _ALL_INCONCLUSIVE,
            ("INCONCLUSIVE", "truncated or malformed"),
            id="truncated",
        ),
        pytest.param(
            cr.format_results_line(
                cr.results_payload(cr.compact_results(_ZERO_MATCH_RESULTS, ["test_reset"]))
            )
            + "\n"
            + format_summary(False, 0, inconclusive=True)
            + "\n",
            1,
            {"test": ("test_reset",)},
            EXIT_FAILURE,
            {"test_reset": "inconclusive"},
            ("INCONCLUSIVE", *_ZERO_MATCH_IDS),
            id="zero-match-cocotb-2.0.1",
        ),
        pytest.param(
            # The cocotb 2.1 shape: a filter matching nothing writes no testcase.
            cr.format_results_line(
                cr.results_payload(
                    cr.compact_results(cr.parse_results_xml(_NO_MATCH_XML), ["test_reset"])
                )
            )
            + "\n"
            + format_summary(False, 0, inconclusive=True)
            + "\n",
            1,
            {"test": ("test_reset",)},
            EXIT_FAILURE,
            {"test_reset": "inconclusive"},
            ("INCONCLUSIVE", 'no matching test ID "test_reset"', "rendered ID"),
            id="zero-match-cocotb-2.1",
        ),
        pytest.param(
            # An extra XML test is logged, never verdict-bearing: selected set only.
            _cocotb_output([*_PASSING, ("test_surprise", "pass", "")]),
            0,
            {},
            EXIT_SUCCESS,
            _ALL_PASS,
            (),
            id="extra",
        ),
        pytest.param(
            # Output scanning retained: RTL $fatal under a green XML fails the batch.
            _cocotb_output(_PASSING, sva_lines=_SVA_LINE, sva_errors=1, passed=False),
            0,
            {},
            EXIT_FAILURE,
            _ALL_FAIL,
            ("1 assertion/fatal error message",),
            id="sva",
        ),
        pytest.param(
            # Verdict matrix: an all-pass XML after a failed-verdict run stays FAIL; the
            # production adapter turns every passing test into a failure.
            _cocotb_output(_PASSING, passed=False),
            1,
            {},
            EXIT_FAILURE,
            _ALL_FAIL,
            ("simulator process failed outside Cocotb results",),
            id="nonzero-rc",
        ),
        pytest.param(
            "sim noise\nERROR: cocotb simulation timed out (5s)\n"
            + _cocotb_output(
                [
                    ("test_reset", "pass", ""),
                    ("test_count", "fail", "SimFailure: Simulator shut down prematurely"),
                ],
                passed=False,
            ),
            1,
            {},
            EXIT_FAILURE,
            {**_ALL_PASS, "test_count": "fail", "test_fail_assert": "fail"},
            ("cocotb simulation timed out",),
            id="timeout",
        ),
        pytest.param(
            # The run died before the run-half's post-processing (e.g. an outer
            # kill): no [COCOTB_RESULTS], no [SIM_SUMMARY].
            "bare sim noise, rc 0\n",
            0,
            {},
            EXIT_FAILURE,
            _ALL_INCONCLUSIVE,
            ("INCONCLUSIVE",),
            id="no-results",
        ),
    ],
)
def test_cocotb_simulation_record_verdicts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stdout: str,
    returncode: int,
    request_args: dict[str, Any],
    exit_code: int,
    grades: dict[str, str],
    fragments: tuple[str, ...],
) -> None:
    run = _run_cocotb(tmp_path, monkeypatch, stdout, returncode=returncode, **request_args)

    text = run.result.outcome.report_text
    assert run.result.exit_code == exit_code, text
    assert _grades(tmp_path) == grades
    for fragment in fragments:
        assert fragment in text, fragment
    assert "sva_errors=" not in text  # the raw summary key never leaks into the report
    assert [test["name"] for test in _projection(tmp_path)["tests"]] == list(grades)


def test_cocotb_timeout_marks_unfinished_tests_timed_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stdout = "sim noise\nERROR: cocotb simulation timed out (5s)\n" + _cocotb_output(
        [("test_reset", "pass", "")], passed=False
    )
    _run_cocotb(tmp_path, monkeypatch, stdout, returncode=1)

    # Finished-and-passed stays pass; the active and later selected tests read
    # timeout, and the timeout reason rides their error tail.
    executions = {test["name"]: test["execution"] for test in _projection(tmp_path)["tests"]}
    assert executions == {
        "test_reset": "completed",
        "test_count": "timeout",
        "test_fail_assert": "timeout",
    }
    assert "cocotb simulation timed out" in _error_tails(tmp_path)["test_fail_assert"]


def test_cocotb_named_cycles_within_batch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    stdout = _cocotb_output(_PASSING) + "CYCLES test_count 17\nCYCLES test_reset 3\n"
    run = _run_cocotb(
        tmp_path,
        monkeypatch,
        stdout,
        files={".booley/config/booley.toml": '[flows.sim]\ncycle_sentinels = ["CYCLES"]\n'},
    )

    assert "test_count: cycles=17" in run.result.outcome.report_text
    cycles = {test["name"]: test["cycles"] for test in _projection(tmp_path)["tests"]}
    assert cycles == {"test_reset": 3, "test_count": 17, "test_fail_assert": None}


# ---------------------------------------------------------------------------
# Batching: one prepared command, --test set filtering
# ---------------------------------------------------------------------------


def test_cocotb_batch_launch_document(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """One launch for the whole set, its document naming the adapter, module and grace."""
    # F-25: the frozen-clock watchdog knob crosses into the sandbox.
    with patch("booley.flows.sim.execution.engine.resolve_sim_time_grace_s", return_value=42.0):
        run = _run_cocotb(tmp_path, monkeypatch, _cocotb_output(_PASSING))

    assert run.result.exit_code == EXIT_SUCCESS, run.result.outcome.report_text
    (launch,) = run.launches  # one build + one sim process for 3 tests
    work = launch.work
    assert work.adapter == "cocotb"
    assert work.tests == tuple(_TESTS["ccfg"])
    assert work.cocotb_module == "test_counter"
    assert work.adapter_result_path
    assert work.sim_time_grace_s == 42.0


def test_cocotb_resume_runs_the_interrupted_batch_on_its_pinned_build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The interrupted batch launches on the build the first run pinned; nothing rebuilds."""
    isolate_git(tmp_path, monkeypatch)
    init_repo(tmp_path)
    (tmp_path / "tracked.txt").write_bytes(b"x\n")
    commit_all(tmp_path)
    passing = SubprocessResult(returncode=0, stdout=_cocotb_output(_PASSING), duration_s=2.0)

    def interrupt(_launch: Any) -> SubprocessResult:
        raise KeyboardInterrupt("stop at the batch launch")

    flow = SimulateFlow()
    with pytest.raises(KeyboardInterrupt):
        run_simulation_record_sim(
            tmp_path, monkeypatch, _TESTS, interrupt, files=_CORE_FILES, flow=flow, target="ccfg"
        )
    (sim_json,) = (tmp_path / "reports").rglob("simulation.json")
    record = sim_json.parent / "record"
    (build_result,) = record.glob("build-variants/*/attempts/*/build-result.json")
    pinned = json.loads(build_result.read_text(encoding="utf-8"))["build_generation"]

    run = run_simulation_record_sim(
        tmp_path, monkeypatch, _TESTS, passing, files=_CORE_FILES, flow=flow, resume_from=sim_json
    )

    assert run.result.exit_code == EXIT_SUCCESS, run.result.outcome.report_text
    assert run.launched == [("ccfg", tuple(_TESTS["ccfg"]))]
    # One build in the record, and the resumed launch's result ran on its generation.
    assert len(list(record.glob("build-variants/*/attempts/*/build-result.json"))) == 1
    states = json.loads(sim_json.read_text(encoding="utf-8"))["checkpoint"]["work_item_states"]
    assert [state["result"]["build_generation"] for state in states] == [pinned]


def test_cocotb_trace_scope_reaches_the_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = _run_cocotb(tmp_path, monkeypatch, _cocotb_output(_PASSING), trace=True)

    # The fake process writes no waveform, so the grade is not asserted.
    (launch,) = run.launches
    assert (launch.work.trace, launch.work.trace_scope) == (True, "counter")


@pytest.mark.parametrize(
    ("request_args", "skip", "expected"),
    [
        ({"test": ("test_count",)}, None, ("test_count",)),
        # A configured skip prunes the set (it never empties it).
        ({}, {"ccfg": ["test_fail_assert"]}, ("test_reset", "test_count")),
    ],
    ids=["filter", "skip"],
)
def test_cocotb_selection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request_args: dict[str, Any],
    skip: dict[str, list[str]] | None,
    expected: tuple[str, ...],
) -> None:
    stdout = _cocotb_output([(name, "pass", "") for name in expected])
    run = _run_cocotb(tmp_path, monkeypatch, stdout, skip=skip, **request_args)

    assert run.result.exit_code == EXIT_SUCCESS, run.result.outcome.report_text
    assert run.launched == [("ccfg", expected)]


# ---------------------------------------------------------------------------
# tests.toml validation: `select` is a setup-time error on cocotb
# ---------------------------------------------------------------------------


def test_select_template_rejected_only_on_cocotb(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    selecting = '[{target}]\ntests = ["{test}"]\nselect = "+test_id={{index}}"\n'
    (tmp_path / "cocotb").mkdir()
    (tmp_path / "native").mkdir()
    cocotb = _run_cocotb(
        tmp_path / "cocotb",
        monkeypatch,
        files={".booley/config/tests.toml": selecting.format(target="ccfg", test="test_reset")},
    )

    assert cocotb.result.exit_code == EXIT_ERROR
    assert "COCOTB_TEST_FILTER" in cocotb.result.outcome.report_text
    assert "remove the `select` key" in cocotb.result.outcome.report_text
    assert cocotb.launched == []

    # The rejection keys off cocotb-ness, not the mere presence of select.
    native = run_simulation_record_sim(
        tmp_path / "native",
        monkeypatch,
        {"lite": ["t0"]},
        SubprocessResult(returncode=0, stdout="[SIM_RESULT] PASSED\n", duration_s=0.1),
        files={".booley/config/tests.toml": selecting.format(target="lite", test="t0")},
        target="lite",
    )
    assert native.result.exit_code == EXIT_SUCCESS, native.result.outcome.report_text


# ---------------------------------------------------------------------------
# Build failure: no simulator ever starts
# ---------------------------------------------------------------------------


def test_cocotb_build_failure_blocks_every_test(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When the BUILD half breaks, not one selected test runs.

    The record records every selected test as blocked by the build and rides
    the compile error on each (taxi: an icarus Target whose SV interface ports
    don't parse in iverilog gave 14 phantom FAILs). Nothing is launched, so the
    build failure can never read as a pass.
    """
    build_output = (
        "[cocotb simulation: test_counter on icarus]\n"
        "rtl/counter.sv:12: syntax error\n"
        "rtl/counter.sv:12: error: Invalid module instantiation\n"
        "ERROR: iverilog compilation failed\n"
    )
    run = _run_cocotb(
        tmp_path, monkeypatch, build=SubprocessResult(returncode=1, stdout=build_output)
    )

    assert run.result.exit_code == EXIT_FAILURE
    assert run.launched == []
    tests = _projection(tmp_path)["tests"]
    assert [test["name"] for test in tests] == _TESTS["ccfg"]
    assert {test["execution"] for test in tests} == {"blocked_by_build"}
    assert all(not test["passed"] for test in tests)
    for tail in _error_tails(tmp_path).values():
        assert "iverilog compilation failed" in tail
        assert "syntax error" in tail


# ---------------------------------------------------------------------------
# Dry-run parity
# ---------------------------------------------------------------------------


class TestCocotbDryRun:
    def test_dry_run_batches_the_selected_cocotb_tests_into_one_work_item(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from booley.flows.sim.request import SimRequest

        monkeypatch.setenv("BOOLEY_CONTAINER", "1")
        (tmp_path / "ccfg.core").write_text(_COCOTB_CORE_TEXT, encoding="utf-8")
        (tmp_path / "rtl").mkdir()
        (tmp_path / "rtl/counter.sv").write_text("module counter; endmodule\n", encoding="utf-8")
        (tmp_path / "tb").mkdir()
        (tmp_path / "tb/test_counter.py").write_text("", encoding="utf-8")
        (tmp_path / ".booley" / "config").mkdir(parents=True, exist_ok=True)
        (tmp_path / ".booley/config/tests.toml").write_text(
            f"[ccfg]\ntests = {json.dumps(_TESTS['ccfg'])}\n", encoding="utf-8"
        )
        monkeypatch.setenv("BOOLEY_DIR", str(tmp_path / ".booley"))

        result = SimulateFlow().execute(
            SimRequest(
                target="ccfg",
                test=("test_reset", "test_count"),
                dry_run=True,
                work_dir=tmp_path,
                report_dir=tmp_path / "reports",
            )
        )

        assert result.exit_code == EXIT_SUCCESS, result.outcome.report_text
        (preview,) = result.outcome.detail["record_preview"]
        # Naming tests needs the registry, so success shows it was read; two tests, one batch.
        assert preview["work_items"] == 1


def _live_test_runs(tmp_path: Path) -> tuple[int, int, list[str], list[str]]:
    """The live total and finished counts, and the failed and the running Test Runs named."""
    path = tmp_path / "reports/sim/1/progress.json"
    runs = json.loads(path.read_text(encoding="utf-8"))["test_runs"]
    failed, running = (
        [run["name"] for run in runs[key]] for key in ("failed_named", "running_named")
    )
    return runs["total"], runs["finished"], failed, running


def _run_batch_and_wait(launch, tmp_path: Path, verdicts: dict[str, str], expected) -> None:
    """Publish the adapter's mid-run partial and wait for the live state to reach *expected*."""
    results = tuple(
        AdapterTestResult(
            name,
            verdict,
            0.0,
            cr.TIMEOUT_ACTIVE_DETAIL,
            termination="timeout",
            failure_kind="timeout",
        )
        if verdict == "timeout"
        else AdapterTestResult(name, verdict, 0.0, "d", failure_kind="design")
        if verdict == "fail"
        else AdapterTestResult(name, verdict)
        for name, verdict in verdicts.items()
    )
    partial = AdapterResult(
        passed=False,
        inconclusive=False,
        sva_errors=0,
        tests=tuple(verdicts),
        termination="timeout",
        failure_kind="timeout",
        detail="running",
        test_results=results,
    )
    write_adapter_result(partial_result_identity(work_transport_identity(launch.work)), partial)
    deadline = time.monotonic() + hang_guard_s()
    while _live_test_runs(tmp_path) != expected:
        assert time.monotonic() < deadline, _live_test_runs(tmp_path)
        time.sleep(0.02)


def test_cocotb_batch_counts_its_finished_tests_while_it_runs(tmp_path, monkeypatch) -> None:
    def launch(launched):
        verdicts = {"test_reset": "pass", "test_count": "fail", "test_fail_assert": "timeout"}
        _run_batch_and_wait(
            launched, tmp_path, verdicts, (3, 2, ["test_count@1"], ["test_fail_assert@1"])
        )
        return SubprocessResult(returncode=0, stdout=_cocotb_output(_PASSING), duration_s=1.0)

    run = run_simulation_record_sim(
        tmp_path, monkeypatch, _TESTS, launch, files=_CORE_FILES, target="ccfg"
    )

    assert run.result.exit_code == EXIT_SUCCESS
    assert _live_test_runs(tmp_path) == (3, 3, [], [])


def test_unfiltered_cocotb_batch_counts_the_tests_it_discovers(tmp_path, monkeypatch) -> None:
    def launch(launched):
        _run_batch_and_wait(launched, tmp_path, {"x": "pass", "y": "timeout"}, (2, 1, [], ["y@1"]))
        stdout = _cocotb_output([("x", "pass", ""), ("y", "fail", "b"), ("z", "fail", "b")])
        return SubprocessResult(returncode=0, stdout=stdout, duration_s=1.0)

    run_simulation_record_sim(
        tmp_path,
        monkeypatch,
        {"ccfg": []},
        launch,
        files={**_CORE_FILES, ".booley/config/tests.toml": ""},
        target="ccfg",
    )

    assert _live_test_runs(tmp_path) == (3, 3, ["y@1", "z@1"], [])
