"""The headline and result word the web Dashboard and the Job notice read from a report."""

from __future__ import annotations

import pytest

from booley.presentation.report_results import (
    ResultLine,
    literal,
    present_job_report,
    present_report,
)


def simulation_record(passed=2, failed=0):
    return {
        "grade": "fail" if failed else "pass",
        "observation_counts": {
            "execution": {"completed": passed + failed},
            "functional": {"pass": passed, "fail": failed},
            "assertions": {"pass": passed + failed},
        },
        "observations": [
            {
                "test": "test_bad",
                "functional": "fail",
                "failure_kind": "assertion",
                "cycle_count": 23,
            }
        ]
        if failed
        else [{"test": "test_ok", "functional": "pass"}],
    }


def implementation(grade="pass"):
    return {
        "grade": grade,
        "results": {
            "top": {
                "status": {
                    "grade": grade,
                    "failure_reasons": ["timing missed"] if grade == "fail" else [],
                },
                "metrics": {
                    "area_kge": 12,
                    "latches": 1,
                    "wns_ns": -0.2,
                    "per_clock": {"clk": {"wns_ns": -0.2, "fmax_mhz": 190}},
                },
                "conditions": {"has_critical": True},
            }
        },
    }


def report_of(endpoint, detail, exit_code=0):
    key = "flow" if endpoint in {"sim", "lint", "synth", "fpga", "mutation"} else "mcp_tool"
    return {key: endpoint, "exit_code": exit_code, "detail": detail}


HEADLINES = [
    (
        "sim",
        {"records": {"top": {**simulation_record(), "grade": "inconclusive"}}},
        "grade inconclusive",
    ),
    ("sim", {"coverage": True, "targets": ["alpha", "beta"]}, "Coverage: evaluation unavailable"),
    *[
        (
            "reviewer",
            {"contract": {"mode": "done"}, "review_outcome": outcome, "issues": 0},
            f"Review: {outcome}",
        )
        for outcome in ("advisory", "corrective", "no_findings")
    ],
    ("sim", {"records": {"top": simulation_record()}}, "2/2 tests passed"),
    (
        "sim",
        {"mode": "elab-only", "targets": [{"target": "top", "passed": True}]},
        "1/1 Targets elaborated",
    ),
    (
        "sim",
        {
            "targets": 2,
            "targets_passed": 1,
            "elab_failed": True,
            "cycle_counts": [
                {"target": "top", "test": "legacy_bad", "verdict": "FAIL", "cycles": None}
            ],
        },
        "1/2 Targets passed",
    ),
    (
        "sim",
        {
            "coverage": True,
            "targets": {
                "top": {"simulation": "pass", "collection": "complete", "evaluation": "fail"}
            },
            "records": {"top": simulation_record(1, 1)},
        },
        "Coverage: 0/1 Targets met",
    ),
    (
        "lint",
        {"targets": ["top"], "total_warnings": 3, "eda_tools": {"top": "verilator"}},
        "Lint: 3 warnings",
    ),
    ("synth", {"implementation": implementation()}, "Synthesis: 1 Target"),
    (
        "fpga",
        {
            "implementation": {
                "grade": "fail",
                "results": {
                    "top": {
                        "status": {"grade": "fail", "failure_reasons": ["timing missed"]},
                        "metrics": {
                            "lut_count": 10,
                            "ff_count": 20,
                            "bram_count": 2,
                            "dsp_count": 3,
                            "per_clock": {"clk": {"wns_ns": -1, "fmax_mhz": 100}},
                        },
                    }
                },
            }
        },
        "FPGA: 1 Target",
    ),
    (
        "reviewer",
        {"mode": "clean", "gate_passed": True, "issues": 0, "CRITICAL": 0},
        "Review: 0 pending",
    ),
    (
        "reviewer",
        {
            "mode": "done",
            "review_outcome": "advisory",
            "issues": 2,
            "MAJOR": 1,
            "gate_passed": True,
        },
        "Review: advisory",
    ),
    (
        "mutation",
        {
            "detected": 3,
            "not_detected": 1,
            "total_valid": 4,
            "min_detected": 3,
            "classified": [
                {"status": "not_detected", "category": "logic", "file": "unit.sv", "line": 12}
            ],
        },
        "Mutation: 3/4 detected",
    ),
    (
        "coverage_analyst",
        {
            "closure_recommendation": "coverage_not_ready",
            "eligibility": "eligible",
            "recommendations": ["change workload"],
            "waiver_candidates": ["w"],
            "hypotheses": ["h1", "h2"],
        },
        "Coverage analysis: coverage_not_ready",
    ),
]


def test_each_flow_report_headline():
    for endpoint, detail, headline in HEADLINES:
        result = present_report(report_of(endpoint, detail))
        assert headline in result.flow_result.value, "each Flow needs its own compact headline"
        assert headline in result.headline, "each Flow needs its own compact headline"
        assert "{'" not in result.flow_result.value and '{"' not in result.flow_result.value
        assert "{'" not in result.headline and '{"' not in result.headline
        if endpoint == "coverage_analyst" or (
            endpoint == "reviewer" and detail.get("mode") == "done"
        ):
            assert not result.flow_result.value.startswith("PASSED")


def test_exit_taxonomy_and_soft_warnings():
    for code, endpoint, detail, word, semantic in [
        (2, "sim", {}, "ERROR", "attention"),
        (130, "sim", {}, "CANCELLED", "unknown"),
        (1, "sim", {}, "FAILED", "fail"),
        (0, "sim", {}, "PASSED", "pass"),
        (0, "synth", {"implementation": implementation("warn")}, "PASSED with warnings", "warn"),
        (0, "fpga", {"implementation": implementation("warn")}, "PASSED with warnings", "warn"),
        (0, "lint", {"total_warnings": 2}, "PASSED with warnings", "warn"),
        (None, "sim", {}, "unavailable", "unknown"),
        (17, "sim", {}, "unavailable", "unknown"),
        (
            0,
            "coverage_analyst",
            {"closure_recommendation": "coverage_not_ready"},
            "coverage_not_ready",
            "unknown",
        ),
        (0, "reviewer", {"mode": "done", "review_outcome": "advisory"}, "advisory", "unknown"),
        (
            2,
            "coverage_analyst",
            {"closure_recommendation": "coverage_ready"},
            "ERROR",
            "attention",
        ),
        (
            130,
            "reviewer",
            {"mode": "done", "review_outcome": "no_findings"},
            "CANCELLED",
            "unknown",
        ),
    ]:
        result = present_report(report_of(endpoint, detail, code))
        assert result.flow_word.value == word, "the exit code owns the result taxonomy"
        assert result.flow_result.semantic == semantic


def test_headlines_aggregate_over_every_target():
    records = {f"t{i}": simulation_record(2, 1 if i < 5 else 0) for i in range(8)}
    result = present_report(report_of("sim", {"records": records}))
    assert "16/21 tests passed" in result.flow_result.value

    result = present_report(report_of("sim", {"records": {"top": {}}}))
    assert "unavailable" in result.flow_result.value
    targets = {
        "one": {"status": {"grade": "pass"}},
        "two": {"status": {"grade": "warn"}},
        "three": {"status": {"grade": "fail"}},
    }
    result = present_report(report_of("synth", {"implementation": {"results": targets}}))
    assert "2/3 Targets passed" in result.flow_result.value


@pytest.mark.parametrize(
    "endpoint", ["sim", "synth", "lint", "reviewer", "mutation", "coverage_analyst"]
)
@pytest.mark.parametrize(
    "detail",
    [{"eda_tool_error": "launch failed"}, {"total_warnings": {"bad": 1}}, {"issues": None}],
)
def test_unrecognized_detail_adds_no_headline(endpoint, detail):
    result = present_report(report_of(endpoint, detail, 2))
    assert result.flow_result.value == "ERROR"
    assert result.headline == ""


def test_lint_preparation_failure_adds_no_headline():
    detail = {"plan": {}, "metrics": {"t0": {"unavailable": "lint setup failed: boom"}}}
    result = present_report(report_of("lint", detail, 2))
    assert result.flow_result.value == "ERROR"
    assert result.headline == ""


@pytest.mark.parametrize(
    "endpoint,detail,headline",
    [
        ("lint", {"eda_tools": {"t": "verible"}}, "Lint: warning count unavailable · verible"),
        ("lint", {"eda_tools": {"t": "v\nb\tc"}}, "Lint: warning count unavailable · v b c"),
        ("lint", {"eda_tools": {"t": "\x1b[31mv"}}, "Lint: warning count unavailable"),
        ("lint", {"total_warnings": "many"}, "Lint: warning count unavailable"),
        ("lint", {"targets": ["t"]}, "Lint: warning count unavailable"),
        ("reviewer", {"MAJOR": 1}, "Review: unavailable pending"),
        ("reviewer", {"gate_passed": False}, "Review: unavailable pending"),
        ("mutation", {"total_valid": 4}, "Mutation: unavailable/4 detected"),
        ("mutation", {"not_detected": 1}, "Mutation: unavailable/unavailable detected"),
        ("mutation", {"min_detected": 3}, "Mutation: unavailable/unavailable detected (min 3)"),
        ("mutation", {"survivors": ["m1"]}, "Mutation: unavailable/unavailable detected"),
        (
            "mutation",
            {"classified": [{"status": "not_detected"}]},
            "Mutation: unavailable/unavailable detected",
        ),
        ("coverage_analyst", {"eligibility": "eligible"}, "Coverage analysis: unavailable"),
        ("coverage_analyst", {"hypotheses": []}, "Coverage analysis: unavailable"),
    ],
)
def test_partial_report_keeps_a_headline(endpoint, detail, headline):
    result = present_report(report_of(endpoint, detail, 2))
    assert result.flow_result.value == f"ERROR · {headline}"


def test_simulation_record_result_rows_and_failure_axes():
    passing = simulation_record(2, 0)
    passing["observations"] = [
        {"test": "t1", "functional": "pass", "cycle_count": 10},
        {"test": "t2", "functional": "pass", "cycle_count": 20},
    ]
    ok = present_report(report_of("sim", {"records": {"top": passing}}))
    assert ok.result_rows == (
        ResultLine("top", "2/2 tests passed · grade pass", ""),
        ResultLine("  Cycles", "10, 20", ""),
    )

    axes_record = {
        "grade": "inconclusive",
        "observation_counts": {
            "functional": {"pass": 1, "fail": 5, "inconclusive": 1, "not_observed": 1},
            "execution": {"completed": 4, "crash": 1, "timeout": 1},
            "assertions": {"pass": 3, "dirty": 1},
        },
        "observations": [
            {
                "test": "t_fn",
                "functional": "fail",
                "failure_kind": "mismatch",
                "failure_class": "rtl",
                "cycle_count": 10,
            },
            {
                "test": "t_inc",
                "functional": "inconclusive",
                "failure_kind": "\x1b[31mbad",
                "failure_class": "tb_err",
                "cycle_count": 20,
            },
            {"test": "t_no", "functional": "not_observed", "cycle_count": True},
            {"test": "t_ex", "execution": "crash", "failure_class": "segfault", "cycle_count": -5},
            {"test": "t_as", "assertions": "dirty", "cycle_count": "\x0b99"},
            {"test": "t_to", "execution": "timeout", "cycle_count": 30},
            {"test": "t_c4", "functional": "pass", "cycle_count": 40},
            {"test": "t_c5", "functional": "pass", "cycle_count": 50},
            {"test": "t_c6", "functional": "pass", "cycle_count": 60},
            {"test": "t_c7", "functional": "pass", "cycle_count": 70},
        ],
        "observations_truncated": True,
    }
    res = present_report(report_of("sim", {"records": {"top": axes_record}}, 1))
    assert res.result_rows == (
        ResultLine("top", "1/8 tests passed · grade inconclusive", "fail"),
        ResultLine("  Failed", "t_fn · mismatch", "fail"),
        ResultLine("  Failed", "t_inc · tb_err", "fail"),
        ResultLine("  Failed", "t_no", "fail"),
        ResultLine("  Failed", "t_ex · segfault", "fail"),
        ResultLine("  Failed", "t_as", "fail"),
        ResultLine("  Failures", "at least 2 more failures in report", ""),
        ResultLine(
            "  Observations", "truncated preview; full report has remaining observations", ""
        ),
        ResultLine("  Cycles", "10, 20, 30, 40, 50 (+2 more)", ""),
    )

    exact5 = {
        "grade": "fail",
        "observation_counts": {"functional": {"pass": 0, "fail": 5}},
        "observations": [{"test": f"f{i}", "functional": "fail"} for i in range(5)],
        "observations_truncated": False,
    }
    res5 = present_report(report_of("sim", {"records": {"top": exact5}}, 1))
    assert all(row.label not in {"  Failures", "  Observations"} for row in res5.result_rows)

    exec_dom = {
        "grade": "error",
        "observation_counts": {"execution": {"timeout": 3, "crash": 2}},
        "observations": [{"test": "t0", "execution": "timeout"}],
        "observations_truncated": False,
    }
    exec_rows = present_report(report_of("sim", {"records": {"top": exec_dom}}, 1)).result_rows
    assert ResultLine("  Failures", "at least 4 more failures in report", "") in exec_rows
    assert (
        ResultLine(
            "  Observations", "truncated preview; full report has remaining observations", ""
        )
        in exec_rows
    )
    assert_dom = {
        "grade": "fail",
        "observation_counts": {"assertions": {"fail": 2, "dirty": 2}},
        "observations": [{"test": "t0", "assertions": "dirty"}],
    }
    assert_rows = present_report(report_of("sim", {"records": {"top": assert_dom}}, 1)).result_rows
    assert ResultLine("  Failures", "at least 3 more failures in report", "") in assert_rows
    trunc_only = {
        "grade": "fail",
        "observation_counts": {"functional": {"pass": 1, "fail": 1}},
        "observations": [{"test": "t0", "functional": "fail"}],
        "observations_truncated": True,
    }
    trunc_rows = present_report(report_of("sim", {"records": {"top": trunc_only}}, 1)).result_rows
    assert all(r.label != "  Failures" for r in trunc_rows)
    assert (
        ResultLine(
            "  Observations", "truncated preview; full report has remaining observations", ""
        )
        in trunc_rows
    )

    multi = present_report(
        report_of(
            "sim", {"records": {"a": simulation_record(1, 1), "b": simulation_record(2, 0)}}, 1
        )
    )
    assert ResultLine("  a · Failed", "test_bad · assertion", "fail") in multi.result_rows
    assert ResultLine("  a · Cycles", "23", "") in multi.result_rows

    old = present_report(report_of("sim", {"campaigns": {"top": {}}}, 2))
    assert old.result_rows == (
        ResultLine(
            "Result",
            "delete its Simulation invocation directory and start a fresh run",
            "attention",
        ),
    )

    malformed = {
        "grade": "error",
        "observations": [
            {"test": "bad", "functional": [], "execution": {"x": 1}, "assertions": {}}
        ],
    }
    for pres in (
        present_report(report_of("sim", {"records": {"top": malformed}}, 2)),
        present_job_report(
            {"detail": {"records": {"top": malformed}}},
            endpoint="sim",
            exit_code=2,
            argv=["--target", "top"],
        ),
    ):
        assert pres.result_rows == (
            ResultLine("top", "test counts unavailable · grade error", "fail"),
        )
    job = present_job_report(
        {"detail": {"records": {"top": passing}}},
        endpoint="sim",
        exit_code=0,
        argv=["--target", "top"],
    )
    assert job.result_rows == ok.result_rows
    assert job.args == (ResultLine("Target", "top"),)


def test_coverage_result_rows_and_metrics():
    detail = {
        "coverage": True,
        "targets": {
            "alpha": {
                "simulation": "pass",
                "collection": "complete",
                "evaluation": "fail",
                "coverage_metrics": {
                    "line": {"percent": 100.0, "threshold": None, "met": None},
                    "expression": {"percent": 100.0, "threshold": 90.0, "met": True},
                    "branch": {"percent": 82.5, "threshold": 85.0, "met": False},
                    "toggle": {"percent": None, "threshold": 50.0, "met": False},
                    "fsm": {"percent": 75.0, "threshold": 70.0, "met": None},
                    "cond": {"percent": 66.67, "threshold": None, "met": True},
                    "cover_property": {"percent": 40.0, "threshold": 80.0, "met": False},
                },
            },
            "beta": {
                "simulation": "pass",
                "collection": "complete",
                "evaluation": "pass",
                "error": "\x1b[31mmerge failed",
            },
            "gamma": {
                "simulation": "pass",
                "collection": "complete",
                "evaluation": "pass",
                "error": False,
            },
            "delta": {"simulation": "pass", "collection": "complete", "evaluation": "blocked"},
        },
        "records": {"alpha": simulation_record(1, 1)},
    }
    res = present_report(report_of("sim", detail, 1))
    assert (
        ResultLine("alpha", "simulation pass · collection complete · evaluation fail", "fail")
        in res.result_rows
    )
    assert (
        ResultLine("beta", "simulation pass · collection complete · evaluation pass", "fail")
        in res.result_rows
    )
    assert (
        ResultLine("gamma", "simulation pass · collection complete · evaluation pass", "pass")
        in res.result_rows
    )
    assert (
        ResultLine(
            "delta", "simulation pass · collection complete · evaluation blocked", "unknown"
        )
        in res.result_rows
    )
    assert ResultLine("  alpha · Coverage line", "100%", "") in res.result_rows
    assert (
        ResultLine("  alpha · Coverage expression", "100% (min 90%, met)", "pass")
        in res.result_rows
    )
    assert (
        ResultLine("  alpha · Coverage branch", "82.5% (min 85%, missed)", "fail")
        in res.result_rows
    )
    assert (
        ResultLine("  alpha · Coverage toggle", "n/a (min 50%, missed)", "fail") in res.result_rows
    )
    assert ResultLine("  alpha · Coverage fsm", "75% (min 70%)", "") in res.result_rows
    assert (
        ResultLine("  alpha · Coverage cover_property", "40% (min 80%, missed)", "fail")
        in res.result_rows
    )
    assert (
        ResultLine("  alpha · Coverage metrics", "1 more metrics in report", "") in res.result_rows
    )
    assert ResultLine("Simulation Record", "1/2 tests passed · grade fail", "") in res.result_rows
    assert ResultLine("  Failed", "test_bad · assertion", "fail") in res.result_rows

    bare = present_report(report_of("sim", {"coverage": True, "targets": ["alpha", "beta"]}))
    assert bare.headline == "Coverage: evaluation unavailable"
    assert bare.result_rows == (
        ResultLine("alpha", "evaluation unavailable", "unknown"),
        ResultLine("beta", "evaluation unavailable", "unknown"),
    )

    partial = present_report(
        report_of(
            "sim",
            {
                "coverage": True,
                "targets": {
                    "top": {
                        "simulation": "fail",
                        "collection": "skipped",
                        "coverage_metrics": {"line": {"percent": 0.0, "met": True}},
                    }
                },
                "records": {"top": simulation_record(0, 1)},
            },
            1,
        )
    )
    assert partial.headline == "Coverage: evaluation unavailable"
    assert (
        ResultLine(
            "top", "simulation fail · collection skipped · evaluation unavailable", "unknown"
        )
        in partial.result_rows
    )
    assert ResultLine("  Coverage line", "0% (met)", "pass") in partial.result_rows
    assert ResultLine("  Failed", "test_bad · assertion", "fail") in partial.result_rows


def test_elab_only_and_legacy_simulation_result_rows():
    elab = present_report(
        report_of(
            "sim",
            {
                "mode": "elab-only",
                "targets": [
                    {"target": "ok_t", "passed": True},
                    {
                        "target": "bad_t",
                        "passed": False,
                        "verdict": "fail",
                        "failure_class": "syntax",
                        "reason": "bad port",
                    },
                ],
            },
            1,
        )
    )
    assert elab.result_rows == (
        ResultLine("ok_t", "elaborated", ""),
        ResultLine("bad_t", "fail · Failure class: syntax · Reason: bad port", "fail"),
    )

    legacy = present_report(
        report_of(
            "sim",
            {
                "targets": 2,
                "targets_passed": 1,
                "elab_failed": True,
                "cycle_counts": [
                    {"target": "ok", "test": "t_pass", "verdict": "PASS"},
                    *[{"target": "top", "test": f"t{i}", "verdict": "FAIL"} for i in range(6)],
                ],
            },
            1,
        )
    )
    assert legacy.result_rows == (
        ResultLine("Targets", "1/2 passed", ""),
        ResultLine("Elaboration failed", "yes", ""),
        *[ResultLine("  Failed", f"top · t{i} · FAIL", "fail") for i in range(5)],
        ResultLine("Failures", "1 more in report", ""),
    )
    legacy_counts = present_report(report_of("sim", {"targets": 2, "targets_passed": 1}, 1))
    assert legacy_counts.result_rows == (ResultLine("Targets", "1/2 passed", ""),)


def test_failure_reason_fallback_and_sanitization_rows():
    with_reason = present_report(
        {"flow": "sim", "exit_code": 2, "detail": {}, "failure_reason": "tool\tcrashed\nnow"}
    )
    assert with_reason.result_rows == (ResultLine("Failure reason", "tool crashed now", "fail"),)
    job_reason = present_job_report(
        {"detail": {}, "failure_reason": "bad"}, endpoint="sim", exit_code=2, argv=[]
    )
    assert job_reason.result_rows == (ResultLine("Failure reason", "bad", "fail"),)
    ignored = present_report(
        {"flow": "sim", "exit_code": 2, "detail": {}, "failure_reason": "\x1b[31merr"}
    )
    assert ignored.result_rows == (ResultLine("Result", "Summary unavailable", "unknown"),)

    long_line = "x" * 140
    mixed_text = "\n".join(
        [
            '{"status": "failed"}',
            "{'k': 1}",
            '{ "spaced": true }',
            '{ "msg": "' + "a" * 120 + '" }',
            '["a", "b"]',
            '["' + "a" * 130 + '"]',
            "{",
            '  "field": "value",',
            "}",
            "json.dumps(x)",
            "\x1b[31mred",
            "bad\x0bline",
            "bad\x85line",
            "   ",
            "[drc] 0 violations",
            long_line,
            "line three",
            "line four ignored",
        ]
    )
    custom = present_report(
        {"flow": "drc", "exit_code": 0, "detail": {}, "report_text": mixed_text}
    )
    assert custom.result_rows == (
        ResultLine("Report", "[drc] 0 violations", ""),
        ResultLine("Report", "x" * 120 + "…", ""),
        ResultLine("Report", "line three", ""),
    )

    for raw_json in (
        '{\n  "status": "failed"\n}',
        '{ "status": "failed" }',
        '["a", "b"]',
        "[" * 10000 + "0" + "]" * 10000,
        "",
    ):
        res = present_report(
            {"mcp_tool": "custom_check", "exit_code": 2, "detail": {}, "report_text": raw_json}
        )
        assert res.result_rows == (ResultLine("Result", "Summary unavailable", "unknown"),)

    assert literal("a\r\nb\nc\td") == "a b c d"
    assert literal("a\x1bb") == ""
    assert literal("z" * 200) == "z" * 180 + "…"
    assert literal("z" * 20, limit=10) == "z" * 10 + "…"


def test_row_cap_and_failed_target_preservation():
    mixed_cov = {
        f"t{i}": {
            "simulation": "pass",
            "collection": "complete",
            "evaluation": "pass",
            "coverage_metrics": {
                "line": {"percent": 100.0, "threshold": 90.0, "met": True},
                "branch": {"percent": 95.0, "threshold": 90.0, "met": True},
                "expression": {"percent": 92.0, "threshold": 90.0, "met": True},
                "toggle": {"percent": 91.0, "threshold": 90.0, "met": True},
                "cover_property": {"percent": 40.0, "threshold": 80.0, "met": False},
            },
        }
        for i in range(5)
    }
    capped = present_report(
        {
            "flow": "sim",
            "exit_code": 1,
            "detail": {"coverage": True, "targets": mixed_cov},
            "failure_reason": "boom",
        }
    )
    assert len(capped.result_rows) == 24
    assert capped.result_rows[-1] == ResultLine("More", "8 facts in report", "")
    fail_rows = [r for r in capped.result_rows if r.semantic == "fail"]
    assert [r.label for r in fail_rows] == [
        *(f"  t{i} · Coverage cover_property" for i in range(5)),
        "Failure reason",
    ]

    all_fail = present_report(
        report_of(
            "sim",
            {
                "mode": "elab-only",
                "targets": [
                    {"target": f"f{i}", "passed": False, "verdict": "fail"} for i in range(26)
                ],
            },
            1,
        )
    )
    assert len(all_fail.result_rows) == 26
    assert all(r.label != "More" for r in all_fail.result_rows)

    over_fail_plus_ok = present_report(
        report_of(
            "sim",
            {
                "mode": "elab-only",
                "targets": [
                    {"target": "ok0", "passed": True},
                    {"target": "ok1", "passed": True},
                    *[{"target": f"f{i}", "passed": False, "verdict": "fail"} for i in range(25)],
                ],
            },
            1,
        )
    )
    assert len(over_fail_plus_ok.result_rows) == 26
    assert over_fail_plus_ok.result_rows[-1] == ResultLine("More", "2 facts in report", "")
    assert sum(r.semantic == "fail" for r in over_fail_plus_ok.result_rows) == 25

    sim_records = {
        f"t{i}": {**simulation_record(1, 0), "grade": "inconclusive"}
        if i == 6
        else simulation_record(1, 0)
        for i in range(7)
    }
    sim_res = present_report(report_of("sim", {"records": sim_records}, 1))
    assert any(r.label == "t6" and r.semantic == "fail" for r in sim_res.result_rows)
    assert all(r.label != "t5" for r in sim_res.result_rows)
    assert ResultLine("Targets", "1 more Targets in report", "") in sim_res.result_rows

    cov_targets = {
        f"t{i}": {
            "simulation": "pass",
            "collection": "complete",
            "evaluation": "fail" if i == 6 else "pass",
            **({"error": "\x1b[31mmerge failed"} if i == 7 else {}),
        }
        for i in range(8)
    }
    cov_res = present_report(report_of("sim", {"coverage": True, "targets": cov_targets}, 1))
    assert any(r.label == "t6" and r.semantic == "fail" for r in cov_res.result_rows)
    assert any(r.label == "t7" and r.semantic == "fail" for r in cov_res.result_rows)
    assert ResultLine("Targets", "1 more Targets in report", "") in cov_res.result_rows

    all_late_fail = present_report(
        report_of(
            "sim",
            {
                "mode": "elab-only",
                "targets": [
                    {"target": f"t{i}", "passed": i < 5, "verdict": "fail"} for i in range(7)
                ],
            },
            1,
        )
    )
    assert len(all_late_fail.result_rows) == 7
    assert all(r.label != "Targets" for r in all_late_fail.result_rows)
