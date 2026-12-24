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
]


def test_each_flow_report_headline():
    for endpoint, detail, headline in HEADLINES:
        result = present_report(report_of(endpoint, detail))
        assert headline in result.flow_result.value, "each Flow needs its own compact headline"
        assert headline in result.headline, "each Flow needs its own compact headline"
        assert "{'" not in result.flow_result.value and '{"' not in result.flow_result.value
        assert "{'" not in result.headline and '{"' not in result.headline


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


@pytest.mark.parametrize("endpoint", ["sim", "synth", "mutation"])
@pytest.mark.parametrize(
    "detail",
    [{"eda_tool_error": "launch failed"}, {"total_warnings": {"bad": 1}}, {"issues": None}],
)
def test_unrecognized_detail_adds_no_headline(endpoint, detail):
    result = present_report(report_of(endpoint, detail, 2))
    assert result.flow_result.value == "ERROR"
    assert result.headline == ""


def test_lint_preparation_failure_adds_no_headline():
    long_reason = "lint setup failed: " + "x" * 150
    detail = {
        "plan": {},
        "metrics": {"t0": {"unavailable": long_reason}, "t1": {"unavailable": "second boom"}},
    }
    result = present_report(report_of("lint", detail, 2))
    assert result.flow_result.value == "ERROR"
    assert result.headline == ""
    assert result.result_rows == (
        ResultLine("t0", "unavailable", "fail"),
        ResultLine("t1", "unavailable", "fail"),
        ResultLine("  t0 · Error", long_reason, "fail"),
        ResultLine("  t1 · Error", "second boom", "fail"),
    )
    assert result.metrics == (
        ResultLine("t0 · Error", long_reason, "fail"),
        ResultLine("t1 · Error", "second boom", "fail"),
    )


def lint_blocks(**overrides):
    """The ``report_blocks`` a lint run stores: one failing and one clean Target."""
    table = {
        "headers": ["Target", "Linter", "Warnings", "Errors", "Status"],
        "rows": [
            ["bad", "verilator", "0", "1", "errors"],
            *[[f"t{i}", "verilator", "0", "0", "clean"] for i in range(6)],
            ["worse", "—", "0", "1", "errors"],
        ],
        "tones": ["fail", *["met"] * 6, "fail"],
    }
    blocks = {
        "headline": "Lint: 0 warnings · verilator",
        "highlights": [
            {"label": "Warnings", "value": "0", "tone": None},
            {"label": "bad · Error", "value": "undriven net", "tone": "fail"},
            {"label": "Clean", "value": "6", "tone": "met"},
        ],
        "sections": [
            {"title": "Lint Targets", "blocks": [table]},
            {"title": "Notes", "blocks": [{"text": "see the log", "tone": "warn"}, {"code": "x"}]},
        ],
    }
    return {**blocks, **overrides}


def test_report_blocks_supply_headline_facts_and_highlights():
    report = report_of("lint", {"total_warnings": 0}, 1)
    result = present_report({**report, "report_blocks": lint_blocks()})

    assert result.headline == "Lint: 0 warnings · verilator"
    assert result.flow_result.value == "FAILED · Lint: 0 warnings · verilator"
    # Five rows, failing ones first; a "—" cell is left out; a code block is page-only.
    assert result.result_rows == (
        ResultLine("bad", "Linter: verilator · Warnings: 0 · Errors: 1 · Status: errors", "fail"),
        *[
            ResultLine(
                f"t{i}", "Linter: verilator · Warnings: 0 · Errors: 0 · Status: clean", "pass"
            )
            for i in range(3)
        ],
        ResultLine("worse", "Warnings: 0 · Errors: 1 · Status: errors", "fail"),
        ResultLine("Lint Targets", "3 more rows in report", ""),
        ResultLine("Notes", "see the log", "warn"),
    )
    # A met highlight is muted on a failed run.
    assert result.metrics == (
        ResultLine("Warnings", "0", ""),
        ResultLine("bad · Error", "undriven net", "fail"),
        ResultLine("Clean", "6", ""),
    )
    assert [title for title, _ in result.sections] == ["Lint Targets", "Notes"]

    passed = present_report(
        {**report_of("lint", {"total_warnings": 0}, 0), "report_blocks": lint_blocks()}
    )
    assert passed.metrics[-1] == ResultLine("Clean", "6", "pass")
    assert passed.flow_word.value == "PASSED"


def specialist_finding(index, severity, status="current", **extra):
    return {
        "finding_id": f"F-{index}",
        "severity": severity,
        "status": status,
        "file": f"unit{index}.sv",
        "line": index,
        "summary": f"finding {index}",
        **extra,
    }


def review_detail(findings, *, gate_passed=True):
    counts = dict.fromkeys(("CRITICAL", "MAJOR", "MINOR"), 0)
    for finding in findings:
        counts[finding["severity"]] += 1
    return {
        "review_outcome": "corrective",
        "gate_passed": gate_passed,
        "issues": len(findings),
        "observation_count": len(findings),
        "issue_list": findings,
        "contract": {"mode": "done", "category": "rtl", "focus": "", "scope": ["a.sv"]},
        **counts,
    }


def analysis_detail():
    return {
        "closure_recommendation": "coverage_not_ready",
        "eligibility": "eligible",
        "source_access": "verified",
        "target": {"selector": "top", "identity": "abc"},
        "coverage_record_id": "cov-1",
        "limitations": [],
        "recommendations": [{"action": "add a test", "point_ids": ["p1"]}],
        "hypotheses": [],
        "waiver_candidates": [],
    }


def test_specialist_blocks_supply_card_headline_facts_and_highlights():
    from booley.specialists.report_blocks import (
        coverage_analyst_report_blocks,
        reviewer_report_blocks,
    )

    findings = [
        *[specialist_finding(i, "MINOR", "fixed") for i in range(5)],
        *[specialist_finding(5 + i, "CRITICAL") for i in range(7)],
    ]
    detail = review_detail(findings)
    stored = reviewer_report_blocks(detail).as_json()
    report = {"mcp_tool": "reviewer", "detail": detail, "report_blocks": stored}

    passed = present_report({**report, "exit_code": 0})
    assert passed.headline == "Review: corrective"
    assert passed.flow_word.value == "corrective"
    assert passed.metrics == (
        ResultLine("Verdict", "corrective", "pass"),
        ResultLine("Gate", "passed", "pass"),
        ResultLine("Critical", "7", "fail"),
        ResultLine("Minor", "5", ""),
    )
    # Every failing CRITICAL row stays past the fifth row; the fixed MINOR ones are counted.
    labels = [(row.label, row.semantic) for row in passed.result_rows if row.label == "CRITICAL"]
    assert labels == [("CRITICAL", "fail")] * 7
    assert ResultLine("Findings", "5 more rows in report", "") in passed.result_rows

    failed = present_report({**report, "exit_code": 1})
    assert failed.metrics == (
        ResultLine("Verdict", "corrective", ""),
        ResultLine("Gate", "passed", ""),
        ResultLine("Critical", "7", "fail"),
        ResultLine("Minor", "5", ""),
    )

    analysis = analysis_detail()
    card = present_report(
        {
            "mcp_tool": "coverage_analyst",
            "exit_code": 0,
            "detail": analysis,
            "report_blocks": coverage_analyst_report_blocks(analysis).as_json(),
        }
    )
    assert card.headline == "Coverage analysis: coverage_not_ready"
    assert card.flow_word.value == "coverage_not_ready"
    assert card.metrics == (
        ResultLine("Verdict", "coverage_not_ready", ""),
        ResultLine("Eligibility", "eligible", ""),
        ResultLine("Recommendations", "1", ""),
    )


def test_card_shows_the_open_finding_before_fixed_ones_past_the_row_limit():
    from booley.specialists.report_blocks import reviewer_report_blocks

    findings = [
        *[specialist_finding(i, "CRITICAL", "fixed") for i in range(5)],
        specialist_finding(5, "MAJOR"),
    ]
    detail = review_detail(findings)
    card = present_report(
        {
            "mcp_tool": "reviewer",
            "exit_code": 1,
            "detail": detail,
            "report_blocks": reviewer_report_blocks(detail).as_json(),
        }
    )

    shown = [
        (row.label, row.semantic) for row in card.result_rows if row.label in {"CRITICAL", "MAJOR"}
    ]
    assert ("MAJOR", "warn") in shown
    assert shown.count(("CRITICAL", "pass")) == 4
    assert ResultLine("Findings", "1 more rows in report", "") in card.result_rows


@pytest.mark.parametrize(
    "stored",
    [
        pytest.param(None, id="absent"),
        pytest.param("Lint: 0 warnings", id="wrong-type"),
        pytest.param(
            lint_blocks(
                sections=[
                    {
                        "title": "T",
                        "blocks": [{"headers": ["a", "b"], "rows": [["1"]], "tones": [None]}],
                    }
                ]
            ),
            id="short-row",
        ),
        pytest.param(
            lint_blocks(
                sections=[{"title": "T", "blocks": [{"headers": [], "rows": [], "tones": []}]}]
            ),
            id="zero-columns",
        ),
        pytest.param(
            lint_blocks(highlights=[{"label": "W", "value": "0", "tone": "loud"}]),
            id="unknown-tone",
        ),
        pytest.param(lint_blocks(sections=[]), id="no-sections"),
        pytest.param(lint_blocks(headline=""), id="no-headline"),
    ],
)
@pytest.mark.parametrize(
    "endpoint,detail,word",
    [
        pytest.param("lint", {"total_warnings": 2}, "PASSED with warnings", id="lint"),
        pytest.param(
            "reviewer", {"mode": "done", "review_outcome": "advisory"}, "advisory", id="reviewer"
        ),
        pytest.param(
            "coverage_analyst",
            {"closure_recommendation": "coverage_not_ready"},
            "coverage_not_ready",
            id="analyst",
        ),
    ],
)
def test_report_without_valid_blocks_shows_report_text(stored, endpoint, detail, word):
    report = {**report_of(endpoint, detail, 0), "report_text": "RESULT: FAIL - 2 warnings"}
    if stored is not None:
        report["report_blocks"] = stored

    result = present_report(report)

    assert result.headline == ""
    assert result.sections == ()
    assert result.flow_word.value == word
    assert result.result_rows == (ResultLine("Report", "RESULT: FAIL - 2 warnings", ""),)


@pytest.mark.parametrize(
    "endpoint,detail,headline",
    [
        ("mutation", {"total_valid": 4}, "Mutation: unavailable/4 detected"),
        ("mutation", {"not_detected": 1}, "Mutation: unavailable/unavailable detected"),
        ("mutation", {"min_detected": 3}, "Mutation: unavailable/unavailable detected (min 3)"),
        ("mutation", {"survivors": ["m1"]}, "Mutation: unavailable/unavailable detected"),
        (
            "mutation",
            {"classified": [{"status": "not_detected"}]},
            "Mutation: unavailable/unavailable detected",
        ),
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


def test_only_the_mcp_input_value_is_read_as_call_input():
    spec_text = ["--spec-text", '{"target":"x","mode":"elab_only"}']
    presented = present_job_report(
        report_of("sim", {}), endpoint="sim", exit_code=0, argv=spec_text
    )
    assert presented.args == ()
    presented = present_job_report(
        report_of("sim", {}), endpoint="sim", exit_code=0, argv=["--mcp-input", "[1]"]
    )
    assert presented.args == ()
    presented = present_job_report(
        report_of("sim", {}), endpoint="sim", exit_code=0, argv=["--mcp-input", "{"]
    )
    assert presented.args == ()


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

    _assert_flow_row_caps()


def _assert_flow_row_caps():
    synth_t = {
        f"t{i}": {
            "status": {
                "grade": "fail" if i == 6 else "pass",
                "failure_reasons": ["timing"] if i == 6 else [],
            },
            "metrics": {"area_kge": i, "cell_count": 1, "wire_count": 2, "wns_ns": 0, "whs_ns": 0},
        }
        for i in range(7)
    }
    synth_cap = present_report(
        {
            "flow": "synth",
            "exit_code": 1,
            "detail": {"implementation": {"results": synth_t}},
            "failure_reason": "synth failed",
        }
    )
    assert len(synth_cap.result_rows) == 24 and synth_cap.result_rows[-1].label == "More"
    assert [r.label for r in synth_cap.result_rows if r.semantic == "fail"] == [
        "t6",
        "  t6 · Failure reason",
        "Failure reason",
    ]
    assert ResultLine("Targets", "1 more Targets in report", "") in synth_cap.result_rows

    fpga_t = {
        f"f{i}": {
            "status": {
                "grade": "error" if i == 0 else "fail" if i == 1 else "pass",
                "infra_error": "vivado crashed" if i == 0 else "",
                "failure_reasons": [f"r{k}" for k in range(6)] if i == 1 else [],
            },
            "metrics": {
                "lut_count": i,
                "ff_count": 2,
                "bram_count": 1,
                "dsp_count": 2,
                "wns_ns": 0,
            },
        }
        for i in range(5)
    }
    fpga_cap = present_report(
        {
            "flow": "fpga",
            "exit_code": 2,
            "detail": {"implementation": {"results": fpga_t}},
            "failure_reason": "fpga failed",
        }
    )
    assert len(fpga_cap.result_rows) == 24 and fpga_cap.result_rows[-1].label == "More"
    assert [r.label for r in fpga_cap.result_rows if r.semantic == "fail"] == [
        "f0",
        "f1",
        "  f0 · Infra error",
        *(["  f1 · Failure reason"] * 5),
        "  f1 · Failure reasons",
        "Failure reason",
    ]


def test_implementation_result_rows_and_overflow():
    metrics = {
        "area_kge": 12.5,
        "area_um2": 1000,
        "cell_count": 50,
        "cells": 49,  # not an envelope field, so not shown
        "wire_count": 60,
        "lut_count": 10,
        "ff_count": 20,
        "bram_count": 2,
        "dsp_count": 3,
        "wns_ns": -0.2,
        "whs_ns": 0.1,
        "reg2reg_slack_ns": 0.3,
        "reg2reg_fmax_mhz": 250,
        "estimated_fmax_mhz": 240,
        "fmax_mhz": 200,
        "critical_path_ps": 4000,
        "per_clock": {"clk": {"period_ns": 5, "wns_ns": -0.2}},
    }
    synth_rep = {
        "flow": "synth",
        "exit_code": 2,
        "warnings": 4,
        "detail": {
            "implementation": {
                "grade": "error",
                "results": {
                    "top": {
                        "status": {"grade": "error", "infra_error": "license timeout"},
                        "metrics": metrics,
                    }
                },
            }
        },
    }
    synth = present_report(synth_rep)
    assert len(synth.result_rows) == 19
    for expected in (
        ResultLine("top", "error", "fail"),
        ResultLine("Area", "12.5", ""),
        ResultLine("Area µm²", "1000", ""),
        ResultLine("Cells", "50", ""),
        ResultLine("  Clock clk", "WNS: -0.2 · Period: 5", ""),
        ResultLine("  Infra error", "license timeout", "fail"),
        ResultLine("Warnings", "4", ""),
    ):
        assert expected in synth.result_rows
    assert (
        present_job_report(synth_rep, endpoint="synth", exit_code=2, argv=[]).result_rows
        == synth.result_rows
    )

    ov_detail = {
        "implementation": {
            "grade": "fail",
            "results": {
                "top": {
                    "status": {
                        "grade": "fail",
                        "infra_error": "\x1b[31minfra",
                        "failure_reasons": [f"f{i}" for i in range(6)],
                        "warning_reasons": [f"w{i}" for i in range(6)],
                    },
                    "metrics": {
                        "per_clock": {
                            "empty": {},
                            **{f"c{i}": {"period_ns": 10 + i} for i in range(6)},
                        }
                    },
                }
            },
        }
    }
    ov = present_report(report_of("fpga", ov_detail, 1))
    assert len(ov.result_rows) < 24
    for expected in (
        ResultLine("  Clock c0", "Period: 10", ""),
        ResultLine("  Clocks", "1 more clocks in report", ""),
        ResultLine("  Infra error", "unavailable", "fail"),
        ResultLine("  Failure reasons", "1 more failure reasons in report", "fail"),
        ResultLine("  Warnings", "1 more warnings in report", ""),
    ):
        assert expected in ov.result_rows

    multi_detail = {
        "implementation": {
            "grade": "fail",
            "results": {
                "a": {
                    "status": {
                        "grade": "fail",
                        "infra_error": "place failed",
                        "failure_reasons": ["timing"],
                        "warning_reasons": ["high fanout"],
                    },
                    "metrics": {"lut_count": 100, "per_clock": {"clk": {"fmax_mhz": 150}}},
                    "conditions": {
                        "latches": 1,
                        "unexpected_latches": 0,
                        "comb_loops": 0,
                        "unexpected_comb_loops": 0,
                        "multi_driven": 0,
                        "has_critical": True,
                    },
                },
                "b": {"status": {"grade": "pass"}, "metrics": {"dsp_count": 4}},
            },
        }
    }
    multi = present_report(report_of("fpga", multi_detail, 1))
    for expected in (
        ResultLine("a", "fail", "fail"),
        ResultLine("b", "pass", ""),
        ResultLine("  a · LUTs", "100", ""),
        ResultLine("  a · Critical", "yes", ""),
        ResultLine("  a · Clock clk", "Fmax: 150", ""),
        ResultLine("  a · Infra error", "place failed", "fail"),
        ResultLine("  a · Failure reason", "timing", "fail"),
        ResultLine("  a · Warning", "high fanout", ""),
        ResultLine("  b · DSPs", "4", ""),
    ):
        assert expected in multi.result_rows

    custom = present_report(
        {"mcp_tool": "custom", "exit_code": 0, "detail": {}, "warnings": 2, "report_text": "ok"}
    )
    assert custom.result_rows == (ResultLine("Report", "ok", ""),)


def test_mutation_result_rows():
    mc = present_report(
        report_of(
            "mutation",
            {
                "detected": 3,
                "not_detected": 6,
                "total_valid": 9,
                "min_detected": 5,
                "invalid": 2,
                "classified": [
                    {"status": "detected", "category": "arith", "file": "a.sv", "line": 1},
                    *[
                        {"status": "not_detected", "category": "logic", "file": "u.sv", "line": i}
                        for i in range(6)
                    ],
                ],
            },
            1,
        )
    )
    assert mc.headline == "Mutation: 3/9 detected (min 5)"
    assert all("invalid" not in r.label.lower() for r in mc.result_rows)
    assert mc.result_rows == (
        ResultLine("Not detected", "6", ""),
        ResultLine("Minimum detected", "5", ""),
        *[ResultLine("Survivor", f"logic · u.sv:{i}", "") for i in range(5)],
        ResultLine("Survivors", "1 more in report", ""),
    )

    ms = present_report(
        report_of(
            "mutation",
            {"detected": 1, "total_valid": 7, "survivors": [f"m{i}" for i in range(6)]},
            1,
        )
    )
    assert ms.result_rows == (
        *[ResultLine("Survivor", f"m{i}", "") for i in range(5)],
        ResultLine("Survivors", "1 more in report", ""),
    )

    mb_detail = {
        "classified": [
            {"status": "not_detected", "category": "c", "file": "f.sv", "line": i}
            for i in range(3)
        ],
        "survivors": [f"s{i}" for i in range(4)],
    }
    assert present_report(report_of("mutation", mb_detail, 1)).result_rows[-1] == ResultLine(
        "Survivors", "2 more in report", ""
    )


def test_report_presentation_metrics_highlights():
    assert present_report(
        report_of("sim", {"records": {"top": simulation_record(2, 0)}}, 0)
    ).metrics == (ResultLine("Tests", "2/2 passed", "pass"),)
    assert present_report(
        report_of("sim", {"records": {"top": simulation_record(1, 1)}}, 1)
    ).metrics == (
        ResultLine("Tests", "1/2 passed", "fail"),
        ResultLine("Cycles", "23", ""),
        ResultLine("Failed", "test_bad · assertion", "fail"),
    )
    exec_only = {
        "grade": "fail",
        "observation_counts": {"execution": {"timeout": 1}},
        "observations": [{"test": "t0", "execution": "timeout", "failure_kind": "timeout"}],
    }
    assert present_report(report_of("sim", {"records": {"top": exec_only}}, 1)).metrics == (
        ResultLine("Failed", "t0 · timeout", "fail"),
    )
    cov_detail = {
        "coverage": True,
        "targets": {
            "top": {
                "simulation": "pass",
                "collection": "complete",
                "evaluation": "fail",
                "coverage_metrics": {
                    "line": {"percent": 82.5, "threshold": 90.0, "met": False},
                    "toggle": {"percent": 95.0, "threshold": 80.0, "met": True},
                },
            }
        },
        "records": {"top": simulation_record(3, 0)},
    }
    assert present_report(report_of("sim", cov_detail, 1)).metrics == (
        ResultLine("Coverage toggle", "95% (min 80%, met)", "pass"),
        ResultLine("Tests", "3/3 passed", "pass"),
        ResultLine("Coverage line", "82.5% (min 90%, missed)", "fail"),
    )
    assert present_report(
        report_of("sim", {"mode": "elab-only", "targets": [{"target": "top", "passed": True}]}, 0)
    ).metrics == (ResultLine("Elaborated", "1/1 Targets", "pass"),)
    synth_detail = {
        "implementation": {
            "grade": "error",
            "results": {
                "top": {
                    "status": {
                        "grade": "error",
                        "infra_error": "yosys OOM",
                        "failure_reasons": [],
                    },
                    "metrics": {
                        "area_kge": 12,
                        "wns_ns": -0.2,
                        "fmax_mhz": 190,
                        "cell_count": 400,
                        "cells": 400,
                    },
                }
            },
        }
    }
    synth = present_report(report_of("synth", synth_detail, 2))
    assert len(synth.metrics) == 4 and synth.metrics[-1] == ResultLine(
        "Infra error", "yosys OOM", "fail"
    )
    assert [m.label for m in synth.metrics[:3]] == ["Area", "WNS", "Fmax"]
    fpga_detail = {
        "implementation": {
            "grade": "fail",
            "results": {
                "top": {
                    "status": {"grade": "fail", "failure_reasons": ["timing missed"]},
                    "metrics": {
                        "lut_count": 100,
                        "ff_count": 200,
                        "per_clock": {"clk": {"wns_ns": -1.0, "fmax_mhz": 90}},
                    },
                }
            },
        }
    }
    assert present_report(report_of("fpga", fpga_detail, 1)).metrics == (
        ResultLine("LUTs", "100", ""),
        ResultLine("FFs", "200", ""),
        ResultLine("Clock clk", "WNS: -1.0 · Fmax: 90", ""),
        ResultLine("Failure reason", "timing missed", "fail"),
    )
    assert present_report(
        report_of(
            "mutation", {"detected": 3, "not_detected": 1, "total_valid": 4, "min_detected": 3}, 0
        )
    ).metrics == (
        ResultLine("Detected", "3/4 (min 3)", "pass"),
        ResultLine("Not detected", "1", "warn"),
    )
    assert present_report(
        {"flow": "sim", "exit_code": 2, "failure_reason": "docker lost"}
    ).metrics == (ResultLine("Failure reason", "docker lost", "fail"),)
    assert present_report({"flow": "sim", "exit_code": 0}).metrics == ()
    assert present_report(report_of("sim", {"campaigns": {"c": {}}}, 2)).metrics == (
        ResultLine(
            "Result",
            "delete its Simulation invocation directory and start a fresh run",
            "attention",
        ),
    )
    assert present_report(report_of("sim", {"targets": 2, "targets_passed": 1}, 1)).metrics == (
        ResultLine("Targets", "1/2 passed", "fail"),
    )
    assert present_report(
        report_of("sim", {"coverage": True, "targets": {"top": {"evaluation": "fail"}}}, 1)
    ).metrics == (
        ResultLine("Coverage", "0/1 Targets met", "fail"),
        ResultLine(
            "top", "simulation unavailable · collection unavailable · evaluation fail", "fail"
        ),
    )
    synth_warn = {
        "implementation": {
            "grade": "warn",
            "results": {
                "top": {
                    "status": {"grade": "warn", "warning_reasons": [f"warn_{i}" for i in range(6)]}
                }
            },
        }
    }
    assert present_report(report_of("synth", synth_warn, 0)).metrics == (
        ResultLine("Warning", "warn_0", "warn"),
    )
    synth_warn_count = {
        "implementation": {
            "grade": "warn",
            "results": {
                "top": {
                    "status": {"grade": "warn", "warning_reasons": ["high fanout"]},
                    "metrics": {"warnings": 4},
                }
            },
        }
    }
    assert present_report(report_of("synth", synth_warn_count, 0)).metrics == (
        ResultLine("Warnings", "4", "warn"),
    )
    mixed_fail = {
        "implementation": {
            "grade": "error",
            "results": {
                "a": {
                    "status": {"grade": "fail", "failure_reasons": ["timing missed", "drc err"]}
                },
                "b": {
                    "status": {
                        "grade": "error",
                        "infra_error": "yosys crash",
                        "failure_reasons": ["late fail"],
                    }
                },
            },
        }
    }
    assert present_report(report_of("synth", mixed_fail, 2)).metrics == (
        ResultLine("b · Infra error", "yosys crash", "fail"),
        ResultLine("a · Failure reason", "timing missed", "fail"),
    )


def test_measure_report_and_result_summary_presentation():
    def _counts(**overrides: object) -> dict[str, object]:
        keys = (
            "enforced",
            "unmet",
            "error",
            "enforced_error",
            "enforced_not_evaluated",
            "tracked_error",
            "tracked_not_evaluated",
        )
        return {**dict.fromkeys(keys, 0), "enforced": 5, **overrides}

    green_view = {
        "run_id": "m-green",
        "status": "completed",
        "rules": [{"identity": "core#synth", "flow": "synth", "target": "core"}],
        "tables": [
            {
                "identity": "core#synth",
                "flow": "synth",
                "results": [{"key": "area_um2_max", "bound": {"limit": "max"}, "verdict": "met"}],
            }
        ],
        "view": {"counts": _counts(), "amber": [], "target": None, "excerpts": []},
    }
    green = present_job_report(green_view, endpoint="measure", exit_code=0, argv=[])
    assert green.flow_word == ResultLine("Flow result", "PASSED", "pass")
    assert green.headline == "5 of 5 enforced met · measured"
    assert green.result_rows == (
        ResultLine("Verdict", "5 of 5 enforced met", "pass"),
        ResultLine("State", "measured", "pass"),
    )
    assert green.metrics == green.result_rows

    amber = present_job_report(
        {
            **green_view,
            "view": {
                "counts": _counts(enforced=2),
                "amber": ["metrics.toml changed"],
                "target": "core",
                "excerpts": [],
            },
        },
        endpoint="measure",
        exit_code=0,
        argv=["--target", "core"],
    )
    assert amber.headline == "2 of 2 enforced met · metrics.toml changed"
    assert amber.result_rows == (
        ResultLine("Verdict", "2 of 2 enforced met", "warn"),
        ResultLine("State", "metrics.toml changed", "warn"),
    )
    target_only = present_job_report(
        {
            **green_view,
            "view": {"counts": _counts(enforced=2), "amber": [], "target": "core", "excerpts": []},
        },
        endpoint="measure",
        exit_code=0,
        argv=["--target", "core"],
    )
    assert target_only.headline == "2 of 2 enforced met · not stored"
    assert target_only.result_rows[1] == ResultLine("State", "not stored", "warn")

    fail_view = {
        **green_view,
        "view": {
            "counts": _counts(
                enforced=2,
                unmet=1,
                error=1,
                enforced_error=1,
                tracked_error=1,
                tracked_not_evaluated=1,
            ),
            "amber": [],
            "target": None,
            "excerpts": [
                {"identity": "core#synth", "flow": "synth", "key": f"m{i}", "verdict": "unmet"}
                for i in range(6)
            ],
        },
    }
    failed = present_job_report(fail_view, endpoint="measure", exit_code=1, argv=[])
    expected_verdict = "1 unmet, 1 error of 2 enforced; 1 tracked error; 1 tracked not evaluated"
    assert failed.flow_word == ResultLine("Flow result", "FAILED", "fail")
    assert failed.headline == f"{expected_verdict} · failing"
    assert failed.result_rows[2:] == (
        *(ResultLine("  Failed", f"core synth m{i} · unmet", "fail") for i in range(5)),
        ResultLine("  Failures", "1 more failing metrics in report", ""),
    )
    assert failed.metrics == (
        ResultLine("Verdict", expected_verdict, "fail"),
        ResultLine("State", "failing", "fail"),
        ResultLine("Failed", "core synth m0 · unmet", "fail"),
        ResultLine("Failed", "core synth m1 · unmet", "fail"),
    )
    assert present_job_report(
        {**green_view, "view": {"counts": _counts(unmet=True), "amber": [], "target": None}},
        endpoint="measure",
        exit_code=0,
        argv=[],
    ).result_rows == (ResultLine("Result", "Summary unavailable", "unknown"),)
    stopped = present_job_report(
        {
            **green_view,
            "status": "stopped",
            "view": {
                "counts": _counts(enforced=2, enforced_not_evaluated=1),
                "amber": [],
                "target": None,
                "excerpts": [],
            },
        },
        endpoint="measure",
        exit_code=0,
        argv=[],
    )
    assert stopped.headline == "1 not evaluated of 2 enforced · stopped"
    assert stopped.result_rows == (
        ResultLine("Verdict", "1 not evaluated of 2 enforced", "warn"),
        ResultLine("State", "stopped", "warn"),
    )
    unmeasured = present_job_report(
        {
            **green_view,
            "tables": [],
            "view": {"counts": _counts(enforced=2), "amber": [], "target": None, "excerpts": []},
        },
        endpoint="measure",
        exit_code=0,
        argv=[],
    )
    assert unmeasured.headline == "2 of 2 enforced met · not measured"
    assert unmeasured.result_rows == (
        ResultLine("Verdict", "2 of 2 enforced met", "warn"),
        ResultLine("State", "not measured", "warn"),
    )

    result_doc = {
        "run_id": "m-1",
        "endpoint": "measure",
        "exit_code": 0,
        "summary": "5 of 5 enforced met\nRun m-1: measured\nMarkdown: .booley/r.md\nJSON: .booley/r.json",
    }
    for res in (
        present_job_report(result_doc, endpoint="measure", exit_code=0, argv=[]),
        present_report(result_doc),
    ):
        assert res.headline == "5 of 5 enforced met · measured"
        assert res.result_rows == green.result_rows and res.metrics == green.metrics

    assert present_report(
        {
            "endpoint": "measure",
            "exit_code": 0,
            "summary": "2 of 2 enforced met\nRun m-2: not stored",
        }
    ).result_rows == (
        ResultLine("Verdict", "2 of 2 enforced met", "warn"),
        ResultLine("State", "not stored", "warn"),
    )
    fail_res = present_report(
        {
            "endpoint": "measure",
            "exit_code": 1,
            "summary": "\n".join(
                [
                    "6 unmet of 6 enforced",
                    "Run m-3: failing",
                    *(f"core synth m{i}: 9 vs <= 5, unmet" for i in range(6)),
                    "... and 2 more failing rows in the Markdown report",
                    "Markdown: .booley/r.md",
                    "JSON: .booley/r.json",
                ]
            ),
        }
    )
    assert fail_res.headline == "6 unmet of 6 enforced · failing"
    assert fail_res.result_rows[2:] == (
        *(ResultLine("  Failed", f"core synth m{i}: 9 vs <= 5, unmet", "fail") for i in range(5)),
        ResultLine("  Failures", "3 more failing metrics in report", ""),
    )
    freeform = present_report(
        {
            "endpoint": "measure",
            "exit_code": 0,
            "summary": "\n".join(["5 of 5 enforced met", *(f"note {i}" for i in range(6))]),
        }
    )
    assert freeform.headline == "5 of 5 enforced met"
    assert freeform.result_rows == (
        ResultLine("Verdict", "5 of 5 enforced met", "pass"),
        *(ResultLine("Summary", f"note {i}", "") for i in range(5)),
        ResultLine("Summary", "1 more lines in report", ""),
    )
    for bad_summary in ("", '{"a": 1}', "\x1b[31mred\x1b[0m"):
        bad = present_job_report(
            {"endpoint": "measure", "summary": bad_summary},
            endpoint="measure",
            exit_code=0,
            argv=[],
        )
        assert bad.headline == "" and bad.result_rows == (
            ResultLine("Result", "Summary unavailable", "unknown"),
        )
