"""Report budgeting at its SDK-independent interface."""

from __future__ import annotations

import copy
import json

import pytest

from booley.mcp.report_encoding import ReportEncoder
from booley.runtime.endpoint_execution import OOM_KILL_NOTE

STRUCTURED_LIMIT = 64 * 1024


@pytest.mark.parametrize("offset", [-1, 0, 1])
def test_structured_budget_boundary(offset):
    encoder = ReportEncoder()
    report = {"flow": "lint", "passed": False, "report_text": ""}
    overhead = len(json.dumps({"reports": [report], "passed": False}).encode())
    report["report_text"] = "x" * (STRUCTURED_LIMIT - overhead + offset)

    payload = encoder.structured_report(report)

    assert len(json.dumps(payload).encode()) <= STRUCTURED_LIMIT
    assert payload["passed"] is False
    if offset <= 0:
        assert payload["reports"] == [report]
        assert "truncated" not in payload
    else:
        assert payload["reports"] == []
        assert payload["truncated"] is True
        assert payload["flow"] == "lint"


@pytest.mark.parametrize("offset", [-1, 0, 1])
def test_unicode_budget_counts_serialized_json_bytes(offset):
    report = {"report_text": "λ" * 100}
    encoder = ReportEncoder()
    overhead = len(json.dumps({"reports": [report]}).encode())
    report["padding"] = "x" * (STRUCTURED_LIMIT - overhead - len(', "padding": ""') + offset)
    payload = encoder.structured_report(report)
    assert len(json.dumps(payload).encode()) <= STRUCTURED_LIMIT
    assert bool(payload.get("truncated")) == (offset > 0)


def test_text_tails_and_whole_line_deduplication(monkeypatch):
    monkeypatch.setenv("BOOLEY_MCP_MAX_STDOUT_BYTES", "13")
    monkeypatch.setenv("BOOLEY_MCP_MAX_STDERR_BYTES", "12")
    report = {"report_text": "RESULT: FAIL", "detail": {"reason": "invalid design"}}

    text = ReportEncoder().text_result(1, "noise\nRESULT: FAIL", "warning", report)

    assert text.startswith("EXIT_CODE: 1")
    assert (
        "... (truncated: at least 5 earlier bytes dropped, showing last 13 bytes; "
        "the cap is fixed \u2014 narrow the request rather than rerun it)\n"
    ) in text
    assert text.count("RESULT: FAIL") == 1
    assert "detail.reason: invalid design" in text


def test_report_starting_with_an_indented_table_header_is_deduplicated():
    table = "  Target   Area\n  top      1.0 kGE\n\nRESULT: PASS"

    shown = ReportEncoder().text_result(0, f"noise\n{table}\n", "", {"report_text": table})
    echoed = ReportEncoder().text_result(
        1, "subprocess output:\n    RESULT: FAIL\n", "", {"report_text": "RESULT: FAIL"}
    )

    assert shown.count("RESULT: PASS") == 1
    assert echoed.count("RESULT: FAIL") == 2, "an indented echo is not the verdict"


def test_unicode_text_retains_historical_character_tail(monkeypatch):
    monkeypatch.setenv("BOOLEY_MCP_MAX_STDOUT_BYTES", "3")
    text = ReportEncoder().text_result(0, "αβγδ", "")
    assert text.endswith("βγδ")
    assert "showing last 3 bytes" in text


@pytest.mark.parametrize("value", ["", "bad", "0", "-1"])
def test_invalid_stream_limits_use_existing_defaults(monkeypatch, value):
    monkeypatch.setenv("BOOLEY_MCP_MAX_STDOUT_BYTES", value)
    text = ReportEncoder().text_result(0, "x" * 12001, "")
    assert "showing last 12000 bytes" in text


@pytest.mark.parametrize(
    ("report", "expected"),
    [
        pytest.param(
            {
                "flow": "synth",
                "target": "dut",
                "exit_code": 1,
                "passed": False,
                "implementation": {
                    "identity": {"flow": "synth", "target": "dut"},
                    "status": {
                        "grade": "fail",
                        "passed": False,
                        "diagnostic_excerpt": "x" * 70000,
                    },
                    "metrics": {"area_kge": 12.5, "per_clock": {"clk": {"details": "x" * 70000}}},
                    "conditions": {
                        "comb_loops": 2,
                        "warning_summary": {
                            "total_warnings": 1,
                            "representatives": [{"message": "w" * 1000}],
                        },
                    },
                    "recipe": {"snapshot": "x" * 70000},
                    "artifacts": {
                        "report": "reports/synth/1/targets/dut.json",
                        "log": "reports/synth/1/run.log",
                    },
                },
            },
            {
                "reports": [],
                "truncated": True,
                "flow": "synth",
                "target": "dut",
                "exit_code": 1,
                "passed": False,
                "artifacts": {
                    "report": "reports/synth/1/targets/dut.json",
                    "log": "reports/synth/1/run.log",
                },
            },
            id="direct",
        ),
        pytest.param(
            {
                "flow": "synth",
                "target": "dut",
                "exit_code": 1,
                "passed": False,
                "detail": {
                    "implementation": {
                        "status": {"diagnostic_excerpt": "x" * 70000},
                        "artifacts": {
                            "report": "reports/synth/1/targets/dut.json",
                            "log": "reports/synth/1/run.log",
                        },
                    }
                },
            },
            {
                "reports": [],
                "truncated": True,
                "flow": "synth",
                "target": "dut",
                "exit_code": 1,
                "passed": False,
                "artifacts": {
                    "report": "reports/synth/1/targets/dut.json",
                    "log": "reports/synth/1/run.log",
                },
            },
            id="detail-direct",
        ),
        pytest.param(
            {
                "flow": "synth",
                "exit_code": 1,
                "passed": False,
                "detail": {
                    "dut": {
                        "artifacts": {
                            "log": "reports/synth/1/legacy.log",
                            "live_dirs": {"work": "runs/synth/dut"},
                        }
                    },
                    "implementation": {
                        "schema_version": 1,
                        "targets": ["dut"],
                        "results": {
                            "dut": {
                                "status": {
                                    "grade": "fail",
                                    "passed": False,
                                    "diagnostic_excerpt": "x" * 70000,
                                },
                                "metrics": {"area_kge": 12.5},
                                "artifacts": {
                                    "report": "reports/synth/1/targets/dut.json",
                                    "log": "reports/synth/1/targets/dut.log",
                                    "live_dirs": {"work": "runs/synth/dut"},
                                },
                            }
                        },
                    },
                },
            },
            {
                "reports": [],
                "truncated": True,
                "flow": "synth",
                "exit_code": 1,
                "passed": False,
                "artifacts": {
                    "dut": {
                        "report": "reports/synth/1/targets/dut.json",
                        "log": "reports/synth/1/targets/dut.log",
                        "live_dirs": {"work": "runs/synth/dut"},
                    }
                },
            },
            id="synth-aggregate",
        ),
        pytest.param(
            {
                "flow": "fpga",
                "exit_code": 1,
                "passed": False,
                "detail": {
                    "artifacts": {
                        "board": {
                            "log": "reports/fpga/1/targets/board/run.log",
                            "live_dirs": {"work": "runs/fpga/board"},
                        }
                    },
                    "implementation": {
                        "schema_version": 1,
                        "targets": ["board"],
                        "results": {
                            "board": {
                                "status": {
                                    "grade": "fail",
                                    "passed": False,
                                    "diagnostic_excerpt": "x" * 70000,
                                },
                                "metrics": {"lut_count": 123},
                                "artifacts": {
                                    "report": "reports/fpga/1/targets/board.json",
                                    "live_dirs": {"work": "runs/fpga/board"},
                                },
                            }
                        },
                    },
                },
            },
            {
                "reports": [],
                "truncated": True,
                "flow": "fpga",
                "exit_code": 1,
                "passed": False,
                "artifacts": {
                    "board": {
                        "log": "reports/fpga/1/targets/board/run.log",
                        "live_dirs": {"work": "runs/fpga/board"},
                        "report": "reports/fpga/1/targets/board.json",
                    }
                },
            },
            id="fpga-aggregate",
        ),
    ],
)
def test_oversized_implementation_falls_back_to_verdict_and_artifacts(report, expected):
    before = copy.deepcopy(report)

    payload = ReportEncoder().structured_report(report)

    assert payload == expected
    assert report == before


def test_oversized_artifacts_are_bounded_without_mutating_report():
    report = {
        "passed": False,
        "report_text": "x" * 70000,
        "artifacts": {f"log-{index}": "λ" * 4000 for index in range(30)},
    }
    before = copy.deepcopy(report)
    payload = ReportEncoder().structured_report(report)
    assert payload["passed"] is False
    assert payload["omitted_artifact_entries"]["count"] > 0
    assert len(payload["omitted_artifact_entries"]["sample"]) <= 10
    assert len(json.dumps(payload).encode()) <= STRUCTURED_LIMIT
    assert report == before


def test_sim_projection_and_live_oversize_keep_nonterminal_semantics():
    active = {"target": "dut", "stage": "executing", "log": {"path": "run.log", "live": True}}
    report = {
        "flow": "sim",
        "run_id": "live",
        "complete": False,
        "partial": True,
        "phase": "running",
        "active": [active],
        "cycle_counts": {"dut": 123},
        "detail": {"large": "x" * 70000},
    }
    before = copy.deepcopy(report)
    payload = ReportEncoder().structured_report(report)
    assert payload["active"] == [active]
    assert payload["complete"] is False and payload["partial"] is True
    assert "passed" not in payload and "exit_code" not in payload
    assert report == before
    small = ReportEncoder().structured_report({"flow": "sim", "cycle_counts": {"dut": 123}})
    assert small == {"reports": [{"flow": "sim"}]}


def test_sim_projection_drops_the_per_test_run_metrics_of_each_record():
    report = {
        "flow": "sim",
        "detail": {
            "records": {
                "dut": {
                    "grade": "pass",
                    "metrics": {"per_test": {"cycle_count": {"t": 1}}},
                    "sim_metrics": {"per_test": {"cycle_count": {"t": 1}}},
                }
            }
        },
    }
    before = copy.deepcopy(report)
    payload = ReportEncoder().structured_report(report)
    assert payload == {
        "reports": [{"flow": "sim", "detail": {"records": {"dut": {"grade": "pass"}}}}]
    }
    assert report == before  # the stored report keeps them


@pytest.mark.parametrize("report", [None, {}, {"flow": object()}])
def test_absent_or_unserializable_report_falls_back_to_text(report):
    encoder = ReportEncoder()
    assert encoder.structured_report(report) is None
    assert encoder.text_result(2, "", "launch failed").endswith("launch failed")


_FAIL_TABLE = "  Target   Status\n  top      FAIL\n\nRESULT: FAIL"
_MEM_WARN = "Memory warning: running alone"
_COMP_LINE = "Completion failure (publish report.json): OSError: disk full"
_OOM_LINE = f"{OOM_KILL_NOTE}: the Sandbox reached its [sandbox].memory limit."


@pytest.mark.parametrize(
    ("stderr", "report_text", "extra_detail"),
    [
        pytest.param(
            f"{_MEM_WARN}\n", f"{_FAIL_TABLE}\n{_MEM_WARN}", {}, id="failure-with-memory-warning"
        ),
        pytest.param(
            f"{_MEM_WARN}\n{_COMP_LINE}\n",
            f"{_FAIL_TABLE}\n{_MEM_WARN}\n{_COMP_LINE}",
            {
                "completion_error": {
                    "operation": "publish report.json",
                    "type": "OSError",
                    "message": "disk full",
                }
            },
            id="memory-warning-and-completion-failure",
        ),
        pytest.param(
            f"{_OOM_LINE}\n{_MEM_WARN}\n",
            f"{_OOM_LINE}\n{_FAIL_TABLE}\n{_MEM_WARN}",
            {},
            id="oom-kill-and-memory-warning",
        ),
    ],
)
def test_split_stream_report_text_is_deduplicated(
    stderr: str, report_text: str, extra_detail: dict
) -> None:
    """Base verdict on stdout plus post-run notes on stderr is not repeated under report."""
    report = {
        "report_text": report_text,
        "detail": {"memory_admission_warning": _MEM_WARN, **extra_detail},
    }
    text = ReportEncoder().text_result(1, f"{_FAIL_TABLE}\n", stderr, report)
    assert "report_text:" not in text and text.count("RESULT: FAIL") == 1


def test_split_report_keeps_report_text_when_warning_absent_from_stderr() -> None:
    """If stderr omitted the memory warning, report_text stays in the report section."""
    report = {
        "report_text": f"{_FAIL_TABLE}\n{_MEM_WARN}",
        "detail": {"memory_admission_warning": _MEM_WARN},
    }
    text = ReportEncoder().text_result(1, f"{_FAIL_TABLE}\n", "", report)
    assert "report_text:" in text and _MEM_WARN in text


@pytest.mark.parametrize(
    ("stdout", "stderr", "report_text", "detail"),
    [
        pytest.param(
            f"{_FAIL_TABLE}\n",
            f"{_OOM_LINE}\n",
            f"{_OOM_LINE}\n{_FAIL_TABLE}",
            {},
            id="oom-kill-only",
        ),
        pytest.param(
            f"{_FAIL_TABLE}\nintervening line\n{_MEM_WARN}\n",
            "",
            f"{_FAIL_TABLE}\n{_MEM_WARN}",
            {"memory_admission_warning": _MEM_WARN},
            id="noncontiguous-stdout-memory-warning",
        ),
    ],
)
def test_split_stream_oom_only_and_noncontiguous_stdout_are_deduplicated(
    stdout: str, stderr: str, report_text: str, detail: dict[str, str]
) -> None:
    """OOM-only split streams and non-contiguous stdout suffixes avoid repeating report_text."""
    text = ReportEncoder().text_result(
        1, stdout, stderr, {"report_text": report_text, "detail": detail}
    )
    assert "report_text:" not in text and text.count("RESULT: FAIL") == 1
