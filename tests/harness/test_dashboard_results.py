"""The headline and result word the web Dashboard and the Job notice read from a report."""

from __future__ import annotations

import pytest

from booley.presentation.report_results import (
    ResultLine,
    literal,
    present_job_report,
    present_report,
)
from tests.flows.implementation_blocks_support import implementation_report, target_run
from tests.flows.sim.report_blocks_support import (
    coverage_report,
    coverage_target,
    simulation_record,
)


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
    )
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
            "sim",
            {"coverage": True, "targets": {"top": {"evaluation": "pass"}}, "records": {}},
            "PASSED",
            id="coverage-run",
        ),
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


def test_synth_report_without_blocks_shows_report_text():
    # An envelope written before the Flow stored blocks.
    report = {
        **report_of("synth", {"implementation": implementation("warn")}, 0),
        "report_text": "RESULT: FAIL - 2 warnings",
    }

    result = present_report(report)

    assert result.headline == ""
    assert result.sections == ()
    assert result.flow_word.value == "PASSED with warnings"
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


def test_every_failing_row_shows_past_the_row_limit():
    """Twelve failing Targets: every failing row shows and each table counts its own cut rows."""
    clock = {"period_ns": 10.0, "wns_ns": -0.5, "whs_ns": 0.1}
    runs = {
        f"f{i}": target_run(
            {
                "lut_count": i,
                "ff_count": 2,
                "wns_ns": -0.5,
                "whs_ns": 0.1,
                "per_clock": {"c": clock},
            },
            passed=False,
            failure_reasons=("timing constraints are not met",),
        )
        for i in range(12)
    }
    capped = present_report(
        {"flow": "fpga", "exit_code": 1, **implementation_report("fpga", runs)}
    )

    assert [row.semantic for row in capped.result_rows].count("fail") == 36
    assert [row for row in capped.result_rows if row.semantic != "fail"] == [
        ResultLine("Timing", "12 more rows in report", "")
    ]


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


def _blocks_card(flow, runs, exit_code):
    return present_report(
        {"flow": flow, "exit_code": exit_code, **implementation_report(flow, runs)}
    )


def test_report_presentation_metrics_highlights():
    coverage = coverage_report(
        {"top": coverage_target("fail", {"line": (82.5, 90.0), "toggle": (95.0, 80.0)})},
        {"top": simulation_record()},
    )
    assert present_report({"flow": "sim", "exit_code": 0, **coverage}).metrics == (
        ResultLine("Coverage toggle", "95% (min 80%, met)", "pass"),
        ResultLine("Tests", "1/1 passed", "pass"),
        ResultLine("Coverage line", "82.5% (min 90%, missed)", "fail"),
    )
    synth_run = target_run(
        {"area_kge": 12, "wns_ns": -0.2, "estimated_fmax_mhz": 190, "cell_count": 400},
        passed=False,
        infra_error="yosys OOM",
    )
    assert _blocks_card("synth", {"top": synth_run}, 2).metrics == (
        ResultLine("Area", "12", ""),
        ResultLine("WNS", "-0.2", ""),
        ResultLine("Estimated Fmax", "190", ""),
        ResultLine("Infra error", "yosys OOM", "fail"),
    )
    fpga_run = target_run(
        {
            "lut_count": 100,
            "ff_count": 200,
            "per_clock": {
                "clk": {
                    "period_ns": None,
                    "wns_ns": -1.0,
                    "whs_ns": None,
                    "critical_path_ps": None,
                    "fmax_mhz": 90.0,
                }
            },
        },
        passed=False,
        failure_reasons=("timing missed",),
    )
    assert _blocks_card("fpga", {"top": fpga_run}, 1).metrics == (
        ResultLine("LUTs", "100", ""),
        ResultLine("FFs", "200", ""),
        ResultLine("Clock clk", "WNS: -1.0 ns · Fmax: 90.0 MHz", ""),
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
    assert present_report(report_of("sim", {"campaigns": {"c": {}}}, 2)).metrics == ()
    assert present_report(report_of("sim", {"targets": 2, "targets_passed": 1}, 1)).metrics == ()
    warned = target_run({"area_kge": 3}, warning_reasons=tuple(f"warn_{i}" for i in range(6)))
    assert _blocks_card("synth", {"top": warned}, 0).metrics == (
        ResultLine("Area", "3", ""),
        ResultLine("Warning", "warn_0", "warn"),
    )
    mixed = {
        "a": target_run(passed=False, failure_reasons=("timing missed", "drc err")),
        "b": target_run(passed=False, infra_error="yosys crash", failure_reasons=("late fail",)),
    }
    assert _blocks_card("synth", mixed, 2).metrics == (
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
