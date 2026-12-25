"""Report budgeting at its SDK-independent interface."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from booley.mcp.report_encoding import ReportEncoder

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


def _mirror_report(**fields):
    return {"flow": "lint", "run_id": "run-1", "passed": False, **fields}


def _size(payload):
    return len(json.dumps(payload).encode())


@pytest.mark.parametrize(
    ("text_bytes", "report_extra"),
    [
        pytest.param(1_024, {}, id="fits-alone"),
        pytest.param(70 * 1_024, {}, id="text-over-cap"),
        pytest.param(
            8 * 1_024,
            {"artifacts": {f"artifact-{i:04d}-{'x' * 100}": "run.log" for i in range(2_000)}},
            id="already-trimmed",
        ),
    ],
)
def test_mirrored_text_trims_the_report_first(text_bytes, report_extra):
    encoder = ReportEncoder()
    report = _mirror_report(**{"artifacts": {"log": "run.log"}, "report_text": "", **report_extra})
    overhead = _size({"reports": [report], "passed": False})
    # Sized to fit alone, unless the artifact map already forces the first trim.
    report["report_text"] = "y" * max(STRUCTURED_LIMIT - overhead, 0)
    texts = ["t" * text_bytes]
    payload = encoder.structured_report(report)
    assert payload is not None
    before = copy.deepcopy(payload)

    mirrored = encoder.mirror_text(texts, payload)

    assert payload == before
    assert next(iter(mirrored)) == "text"
    assert mirrored["text"] == texts
    assert mirrored["run_id"] == "run-1"
    assert mirrored["truncated"] is True
    assert mirrored["reports"] == []
    assert _size(mirrored) <= max(STRUCTURED_LIMIT, _size({"text": texts}) + 4 * 1_024)
    if not report_extra:
        assert mirrored["artifacts"] == {"log": "run.log"}
    else:
        trimmed = mirrored["omitted_artifact_entries"]["count"]
        assert trimmed > before["omitted_artifact_entries"]["count"]


def test_mirrored_text_shrinks_the_checkpoint_before_the_artifacts():
    encoder = ReportEncoder()
    active = [
        {"target": f"t{i}", "stage": "run", "log": f"logs/{i}-{'x' * 80}.log"} for i in range(400)
    ]
    report = {
        "flow": "sim",
        "run_id": "run-1",
        "complete": False,
        "passed": False,
        "artifacts": {"log": "run.log"},
        "active": active,
        "report_text": "y" * STRUCTURED_LIMIT,
    }
    payload = encoder.structured_report(report)
    assert payload is not None
    assert payload["active"]

    mirrored = encoder.mirror_text(["t" * 40_000], payload)

    assert mirrored["run_id"] == "run-1"
    assert mirrored["artifacts"] == {"log": "run.log"}
    assert mirrored["active"]
    assert mirrored["omitted_active_entries"] > payload.get("omitted_active_entries", 0)


def test_mirrored_text_keeps_a_report_that_fits():
    encoder = ReportEncoder()
    report = _mirror_report(report_blocks={"headline": "Lint: 0 warnings", "sections": []})
    payload = encoder.structured_report(report)
    assert payload is not None

    mirrored = encoder.mirror_text(["card"], payload)

    assert mirrored == {"text": ["card"], **payload}
    # The structured result leaves out the blocks, which only the Dashboard and notice read.
    assert payload["reports"] == [_mirror_report()]
    assert "report_blocks" in report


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


def test_truncated_mid_line_match_does_not_deduplicate_report_text(monkeypatch):
    monkeypatch.setenv("BOOLEY_MCP_MAX_STDOUT_BYTES", "8")
    text = ReportEncoder().text_result(1, "prefixBLOCKED\n", "", {"report_text": "BLOCKED"})
    assert "report_text: BLOCKED" in text
    assert text.count("BLOCKED") == 2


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


def test_sim_projection_trims_the_preview_and_passing_records():
    metrics = {"per_test": {"cycle_count": {"t": 1}}}
    artifacts = {"simulation": {"path": "targets/dut/simulation.json"}}
    stub = {
        "grade": "pass",
        "complete": True,
        "simulation_record_id": "record-1",
        "observation_counts": {"functional": {"pass": 1}},
        "artifacts": artifacts,
        "warnings": ["slow"],
    }
    verbose = {
        "manifest_sha256": "sha256:0",
        "origin_invocation_id": "1",
        "dependency": None,
        "dependency_available": True,
        "observations": [{"test": "t"}],
        "observation_total": 1,
        "observations_truncated": False,
        "termination_counts": {},
        "build_stage": [],
        "test_runs": [{"test": "t"}],
        "test_run_total": 1,
        "test_runs_truncated": False,
        "resolved_artifacts": {"simulation": "/abs/simulation.json"},
    }
    full = {**stub, **verbose}
    measured = {"metrics": metrics, "sim_metrics": metrics}
    pre_sim = {
        "pre_sim_total": 2,
        "pre_sim_current": 1,
        "pre_sim_historical": 1,
        "pre_sim_preview_truncated": False,
        "pre_sim_roles": ["build"],
    }
    report = {
        "flow": "sim",
        "passed": False,
        "report_text": "RESULT: FAIL",
        "artifacts": {"report": "report.json"},
        "cycle_counts": {"t": 1},
        "detail": {
            **pre_sim,
            "pre_sim_lines": ["line"],
            "pre_sim_runs": [{"output": "x"}],
            "records": {
                "passing": {**full, **measured},
                "failing": {**full, "grade": "fail", **measured},
                "errored": {**full, "grade": "error", **measured},
                "ungraded": {"test_runs": [], **measured},
                "malformed": ["pass"],
            },
        },
    }
    before = copy.deepcopy(report)

    payload = ReportEncoder().structured_report(report)

    sent = {
        "flow": "sim",
        "passed": False,
        "report_text": "RESULT: FAIL",
        "artifacts": {"report": "report.json"},
        "detail": {
            **pre_sim,
            "records": {
                "passing": stub,
                "failing": {**full, "grade": "fail"},
                "errored": {**full, "grade": "error"},
                "ungraded": {"test_runs": []},
                "malformed": ["pass"],
            },
        },
    }
    assert payload == {"reports": [sent], "passed": False}
    assert report == before  # the stored report keeps everything
    other = {**report, "flow": "synth"}
    assert ReportEncoder().structured_report(other) == {"reports": [other], "passed": False}


def test_sim_projection_halves_a_passing_multi_target_report():
    captured = Path(__file__).resolve().parents[1] / (
        "qa/fixtures/taxi_simulation_record/mcp/mcp-sim-response.json"
    )
    response = json.loads(captured.read_text(encoding="utf-8"))
    report = response["result"]["structuredContent"]["reports"][0]
    # The capture already lacks cycle_counts and metrics: its size was the payload before.
    (record,) = report["detail"]["records"].values()
    report["detail"]["records"] = {f"sim_{index}": record for index in range(3)}

    payload = ReportEncoder().structured_report(report)

    stub_keys = {"grade", "complete", "simulation_record_id", "observation_counts", "artifacts"}
    sent = payload["reports"][0]["detail"]["records"].values()
    assert [set(item) for item in sent] == [stub_keys] * 3
    before = json.dumps({"reports": [report], "passed": report["passed"]})
    assert len(json.dumps(payload)) * 2 <= len(before)


@pytest.mark.parametrize(
    ("padding", "listed", "truncated"),
    [(63_500, [1, 0], False), (64_800, [0, 0], False), (70_000, None, True)],
    ids=["last-target-dropped", "all-dropped", "report-dropped"],
)
def test_run_logs_leave_before_the_verdict_and_artifacts(padding, listed, truncated):
    artifacts = {"simulation": {"path": "targets/dut/simulation.json"}}
    record = {
        "grade": "pass",
        "artifacts": artifacts,
        "run_logs": {"listed": [{"test_run": "t", "log": "/work/" + "x" * 1_000}], "omitted": 2},
    }
    report = {
        "flow": "sim",
        "passed": True,
        "report_text": "x" * padding,
        "artifacts": {"report": "report.json"},
        "detail": {"records": {"a": record, "b": copy.deepcopy(record)}},
    }
    before = copy.deepcopy(report)

    payload = ReportEncoder.structured_report(report)

    assert report == before
    assert payload["passed"] is True
    assert len(json.dumps(payload).encode()) <= STRUCTURED_LIMIT
    if truncated:
        assert payload["omitted_run_logs"] == 6
        assert payload["artifacts"] == {"report": "report.json"}
        return
    records = payload["reports"][0]["detail"]["records"].values()
    assert [len(item["run_logs"]["listed"]) for item in records] == listed
    assert [item["run_logs"]["omitted"] for item in records] == [3 - count for count in listed]
    assert all(item["artifacts"] == artifacts for item in records)


@pytest.mark.parametrize("report", [None, {}, {"flow": object()}])
def test_absent_or_unserializable_report_falls_back_to_text(report):
    encoder = ReportEncoder()
    assert encoder.structured_report(report) is None
    assert encoder.text_result(2, "", "launch failed").endswith("launch failed")
