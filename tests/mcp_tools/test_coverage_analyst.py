"""Exact-path Coverage Analyst wrapper with real Coverage Record/source files."""

import copy
import json
from pathlib import Path

import pytest
from claude_agent_sdk import ClaudeSDKError

try:
    from claude_agent_sdk._errors import ResultError
except ModuleNotFoundError:
    # The harness tests install a minimal SDK stub during combined collection.
    from claude_agent_sdk import ResultError


from booley.core.models import AgentResult
from booley.flows.cli_selection import CliInvocation
from booley.flows.sim.coverage_record import DurableTargetIdentity, encode_coverage_point_id
from booley.flows.sim.coverage_sqlite import publish_coverage_record
from booley.runtime.agents import (
    AgentProviderError,
    AgentTimeoutError,
    ModelUnavailableError,
    TransientAPIError,
    UsageLimitError,
)
from booley.specialists.coverage_analysis import CoverageAnalysisError
from booley.specialists.coverage_analyst import CoverageAnalystSpecialist
from tests.flows.sim.coverage_record_test_support import (
    corrupt_coverage_record_with_invalid_thresholds,
    decode_document,
)
from tests.flows.sim.test_coverage_record import _valid_document


@pytest.fixture(autouse=True)
def sandbox_execution(monkeypatch):
    monkeypatch.setattr(
        "booley.runtime.runtime_context.container_only_error", lambda _command: None
    )


class AdapterAnalyst(CoverageAnalystSpecialist):
    """The analyst as Booley's adapter drives it, where --work-dir applies."""

    _cli_invocation = CliInvocation(transport=True)


def persist_coverage_record(root: Path, document: dict | None = None):
    document = _valid_document() if document is None else document
    coverage_record = decode_document(
        document, DurableTargetIdentity(document["target"]["identity"])
    )
    target_dir = root / "reports/sim/12/targets/sim_counter"
    path = publish_coverage_record(target_dir, coverage_record).coverage_record
    (target_dir / "simulation.json").write_text(
        json.dumps(
            {
                "$schema": "booley.simulation-projection/v5",
                "flow": "sim",
                "mode": "simulate",
                "complete": True,
                "passed": True,
                "inconclusive": False,
                "tests": [],
                "test_runs": [],
                "simulation_record_id": "12345678-1234-4234-9234-123456789abc",
                "target": "sim_counter",
                "target_identity": document["target"]["identity"],
                "collection": "complete",
                "evaluation": "not_requested",
                "coverage_record": "coverage.json",
            }
        )
    )
    return path


class Model:
    def __init__(self):
        self.calls = []

    def __call__(self, params):
        self.calls.append(params)
        return AgentResult(
            structured={"hypotheses": [], "recommendations": [], "waiver_candidates": []}
        )


def test_cli_reports_invalid_findings_before_calling_model(tmp_path: Path) -> None:
    path = persist_coverage_record(tmp_path)
    corrupt_coverage_record_with_invalid_thresholds(path)
    model = Model()

    outcome = AdapterAnalyst(model=model).execute_cli(
        ["--work-dir", str(tmp_path), "--record", str(path)]
    )

    assert outcome.exit_code == 2
    assert model.calls == []
    assert "COV_FIELD_TYPE at /evaluation/thresholds/run:reset" in outcome.outcome.report_text
    assert (
        "COV_FIELD_TYPE at /evaluation/thresholds/extra_bad_metric" in outcome.outcome.report_text
    )
    assert outcome.outcome.detail == {}


def test_cli_invalid_report_is_bounded_and_control_safe(tmp_path: Path) -> None:
    path = persist_coverage_record(tmp_path)
    threshold_key = "run:bad\n\t\x1b[31m" + "x" * 2_000
    corrupt_coverage_record_with_invalid_thresholds(path, threshold_key=threshold_key)
    model = Model()

    outcome = AdapterAnalyst(model=model).execute_cli(
        ["--work-dir", str(tmp_path), "--record", str(path)]
    )

    assert outcome.exit_code == 2
    assert model.calls == []
    report_text = outcome.outcome.report_text
    assert len(report_text) <= 1_100
    assert "\\n" in report_text
    assert "\\t" in report_text
    assert "\\u001b" in report_text
    assert "..." in report_text
    assert "\n" not in report_text
    assert "\r" not in report_text
    assert "\t" not in report_text
    assert "\x1b" not in report_text


def _successful_claude_query(options_seen):
    from claude_agent_sdk import ResultMessage

    async def query(*, prompt, options):
        options_seen.append(options)
        yield ResultMessage(
            subtype="success",
            duration_ms=1,
            duration_api_ms=1,
            is_error=False,
            num_turns=1,
            session_id="test-coverage",
            result="",
            total_cost_usd=0.01,
            usage={"input_tokens": 20, "output_tokens": 5},
            structured_output={"hypotheses": [], "recommendations": [], "waiver_candidates": []},
        )

    return query


def persist_large_current_coverage_record(root: Path, point_count: int = 2_000) -> Path:
    from booley.flows.sim.coverage_record import DurableTargetIdentity, encode_coverage_point_id
    from booley.flows.sim.coverage_sqlite import publish_coverage_record

    document = _valid_document()
    template = document["points"][0]
    points = []
    for index in range(point_count):
        point = copy.deepcopy(template)
        line = index + 1
        point["identity"]["location"]["start"]["line"] = line
        point["identity"]["location"]["end"]["line"] = line
        point["identity"]["subject"]["basic_block"] = index
        point["identity"]["collector"]["native_key"] = f"{line}:basic-block-{index}"
        point["id"] = encode_coverage_point_id(point["identity"])
        points.append(point)
    document["points"] = points
    document["rollups"][0].update(
        total_points=point_count, eligible_points=point_count, covered_points=point_count
    )
    coverage_record = decode_document(
        document, DurableTargetIdentity(document["target"]["identity"])
    )
    target_dir = root / "reports/sim/12/targets/sim_counter"
    paths = publish_coverage_record(target_dir, coverage_record)
    (target_dir / "simulation.json").write_text(
        json.dumps(
            {
                "$schema": "booley.simulation-projection/v5",
                "flow": "sim",
                "mode": "simulate",
                "complete": True,
                "passed": True,
                "inconclusive": False,
                "tests": [],
                "test_runs": [],
                "simulation_record_id": "12345678-1234-4234-9234-123456789abc",
                "target": "sim_counter",
                "target_identity": document["target"]["identity"],
                "collection": "complete",
                "evaluation": "not_requested",
                "coverage_record": "coverage.json",
            }
        )
    )
    return paths.coverage_record


def test_large_current_coverage_record_uses_scoped_evidence_tool_without_oversized_prompt(
    tmp_path,
):
    path = persist_large_current_coverage_record(tmp_path)
    calls = []

    def bounded_model(params):
        calls.append(params)
        if len(params.prompt) > 1_048_576:
            raise RuntimeError(
                "Codex exit code 1: turn/start input_too_large: "
                f"max_chars=1048576, actual_chars={len(params.prompt)}"
            )
        return AgentResult(
            structured={"hypotheses": [], "recommendations": [], "waiver_candidates": []}
        )

    result = AdapterAnalyst(model=bounded_model).execute_cli(
        ["--work-dir", str(tmp_path), "--record", str(path)]
    )

    assert result.exit_code == 0
    assert len(calls[0].prompt) < 16_384
    assert calls[0].nested_mcp_tools == ["coverage_evidence"]
    assert calls[0].nested_mcp_env["BOOLEY_COVERAGE_RECORD"] == str(path)
    assert "coverage.sqlite" in calls[0].prompt
    assert "coverage-points.jsonl.gz" not in calls[0].prompt
    assert "points" not in result.outcome.detail["observed_evidence"]
    assert result.outcome.detail["observed_evidence"]["point_store_sha256"].startswith("sha256:")


def test_persisted_current_analysis_does_not_encode_the_complete_coverage_record(
    tmp_path, monkeypatch
):
    from booley.flows.sim.coverage_sqlite import load_coverage_record
    from booley.specialists import coverage_analysis
    from booley.specialists.coverage_analysis import CoverageAnalyzer

    path = persist_coverage_record(tmp_path)

    def reject_full_encode(coverage_record):
        raise AssertionError("persisted analysis must reuse validated summary evidence")

    monkeypatch.setattr(coverage_analysis, "encode_coverage_record", reject_full_encode)

    result = AdapterAnalyst(model=Model()).execute_cli(
        ["--work-dir", str(tmp_path), "--record", str(path)]
    )

    assert result.exit_code == 0
    loaded = load_coverage_record(path)
    report = CoverageAnalyzer(
        lambda _prompt: {"hypotheses": [], "recommendations": [], "waiver_candidates": []}
    ).analyze_coverage_record(loaded.coverage_record, None, "", summary=loaded.summary)
    assert report.to_dict()["$schema"] == "booley.coverage-analysis/v4"


def test_persisted_collector_error_rejects_before_provider_and_evidence_session(
    tmp_path: Path,
) -> None:
    document = _valid_document()
    document["collection"]["status"] = "collector_error"
    document["normalization"]["status"] = "partial"
    document["rollups"] = []
    coverage_record = decode_document(
        document, DurableTargetIdentity(document["target"]["identity"])
    )
    target_dir = tmp_path / "reports/sim/12/targets/sim_counter"
    path = publish_coverage_record(target_dir, coverage_record).coverage_record
    model = Model()

    result = AdapterAnalyst(model=model).execute_cli(
        ["--work-dir", str(tmp_path), "--record", str(path)]
    )

    assert result.exit_code == 2
    assert model.calls == []
    assert "collector_error" in result.outcome.report_text


def test_report_records_exact_evidence_scope(tmp_path, monkeypatch, fresh_evidence_session):
    from booley.mcp import coverage_evidence

    path = persist_coverage_record(tmp_path)

    def querying_model(params):
        for key, value in params.nested_mcp_env.items():
            monkeypatch.setenv(key, value)
        coverage_evidence.query_active_coverage_evidence(
            {"view": "points", "disposition": "eligible", "limit": 1}
        )
        return AgentResult(
            structured={"hypotheses": [], "recommendations": [], "waiver_candidates": []}
        )

    analyst = AdapterAnalyst(model=querying_model)
    analyst.parse_args(["--work-dir", str(tmp_path), "--record", str(path)])
    report = analyst.coverage_analyst(path).to_dict()

    assert report["analysis_scope"]["points_retrieved"] == 1
    assert report["analysis_scope"]["point_ids"] == [_valid_document()["points"][0]["id"]]
    assert "point_references" not in report["analysis_scope"]


def test_cli_resolves_short_references_and_prints_the_analysis(
    tmp_path, monkeypatch, fresh_evidence_session, capsys
):
    from booley.mcp import coverage_evidence

    path = persist_coverage_record(tmp_path)
    canonical_id = _valid_document()["points"][0]["id"]

    def referencing_model(params):
        assert (
            "point_refs" in params.output_format["properties"]["hypotheses"]["items"]["properties"]
        )
        for key, value in params.nested_mcp_env.items():
            monkeypatch.setenv(key, value)
        result = coverage_evidence.query_active_coverage_evidence(
            {"view": "points", "disposition": "eligible", "limit": 1}
        )
        point_ref = result["points"][0]["point_ref"]
        return AgentResult(
            structured={
                "hypotheses": [{"point_refs": [point_ref], "explanation": "Observed gap"}],
                "recommendations": [{"point_refs": [point_ref], "action": "Exercise the gap"}],
                "waiver_candidates": [],
            }
        )

    report = (
        AdapterAnalyst(model=referencing_model)
        .execute_cli(
            [
                "--work-dir",
                str(tmp_path),
                "--record",
                str(path),
                "--report-dir",
                str(tmp_path / "analysis-reports"),
            ]
        )
        .outcome.detail
    )

    assert report["hypotheses"][0]["point_ids"] == [canonical_id]
    assert report["recommendations"][0]["point_ids"] == [canonical_id]
    assert "point_references" not in report["analysis_scope"]
    status = "Coverage advisory: ungated_no_recommendation (eligible, report_only)"
    report_path = (
        tmp_path / "analysis-reports" / "coverage_analyst" / "1" / "report.json"
    ).resolve()
    assert capsys.readouterr().out.splitlines() == [
        status,
        "Hypotheses:",
        "  - Observed gap",
        "Recommendations:",
        "  - Exercise the gap",
        "Limitations:",
        "  - Sources unavailable, unsafe, or stale; analysis uses normalized report evidence only.",
        "Waiver candidates: none",
        f"Report: {report_path}",
    ]
    persisted = json.loads(report_path.read_text(encoding="utf-8"))
    assert persisted["report_text"] == status
    assert set(persisted["detail"]) == _REPORT_KEYS
    assert persisted["detail"]["hypotheses"] == report["hypotheses"]


def test_unknown_model_short_references_report_all_json_pointers(tmp_path):
    path = persist_coverage_record(tmp_path)

    def invalid_model(_params):
        return AgentResult(
            structured={
                "hypotheses": [{"point_refs": ["point:404"], "explanation": "Unsupported"}],
                "recommendations": [],
                "waiver_candidates": [
                    {"point_ref": "point:405", "reason": "excluded", "evidence": "Unsupported"}
                ],
            }
        )

    result = AdapterAnalyst(model=invalid_model).execute_cli(
        ["--work-dir", str(tmp_path), "--record", str(path)]
    )

    assert result.exit_code == 2
    assert "/hypotheses/0/point_refs/0: unknown_point_ref" in result.outcome.report_text
    assert "/waiver_candidates/0/point_ref: unknown_point_ref" in result.outcome.report_text


def test_delivered_legacy_exact_model_ids_remain_compatible(
    tmp_path, monkeypatch, fresh_evidence_session
):
    from booley.mcp import coverage_evidence

    path = persist_coverage_record(tmp_path)
    canonical_id = _valid_document()["points"][0]["id"]

    def legacy_model(params):
        for key, value in params.nested_mcp_env.items():
            monkeypatch.setenv(key, value)
        coverage_evidence.query_active_coverage_evidence({"view": "points", "limit": 1})
        return AgentResult(
            structured={
                "hypotheses": [
                    {"point_ids": [canonical_id], "explanation": "Legacy exact reference"}
                ],
                "recommendations": [],
                "waiver_candidates": [],
            }
        )

    result = AdapterAnalyst(model=legacy_model).execute_cli(
        ["--work-dir", str(tmp_path), "--record", str(path)]
    )

    assert result.exit_code == 0
    assert result.outcome.detail["hypotheses"][0]["point_ids"] == [canonical_id]


def test_undelivered_legacy_exact_model_id_is_rejected(tmp_path):
    path = persist_coverage_record(tmp_path)
    canonical_id = _valid_document()["points"][0]["id"]

    def unsupported_legacy_model(_params):
        return AgentResult(
            structured={
                "hypotheses": [{"point_ids": [canonical_id], "explanation": "Not retrieved"}],
                "recommendations": [],
                "waiver_candidates": [],
            }
        )

    result = AdapterAnalyst(model=unsupported_legacy_model).execute_cli(
        ["--work-dir", str(tmp_path), "--record", str(path)]
    )

    assert result.exit_code == 2
    assert "/hypotheses/0/point_ids/0: cp1_not_delivered" in result.outcome.report_text


def test_exact_coverage_record_wrapper_analyzes_without_native_payload_or_project_state(tmp_path):
    path = persist_coverage_record(tmp_path)
    model = Model()
    analyst = AdapterAnalyst(model=model)
    analyst.parse_args(["--work-dir", str(tmp_path), "--record", str(path)])
    before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    report = analyst.coverage_analyst(path, "Explain the gaps").to_dict()
    assert report["$schema"] == "booley.coverage-analysis/v4"
    assert report["source_access"] == "report_only"
    assert len(model.calls) == 1
    assert {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()} == before


@pytest.mark.parametrize(
    "defect", ["filename", "invocation", "target", "nonterminal", "projection", "missing"]
)
def test_wrapper_rejects_noncanonical_or_unfinished_report_before_model(tmp_path, defect):
    path = persist_coverage_record(tmp_path)
    if defect == "filename":
        other = path.with_name("latest.json")
        path.rename(other)
        path = other
    elif defect in {"invocation", "target"}:
        document = json.loads(path.read_text())
        if defect == "invocation":
            document["invocation"]["id"] = 13
        else:
            document["target"]["selector"] = "different"
        path.write_text(json.dumps(document))
    elif defect == "missing":
        path.unlink()
    else:
        projection = path.parent / "simulation.json"
        document = json.loads(projection.read_text())
        document["complete" if defect == "nonterminal" else "target_identity"] = False
        projection.write_text(json.dumps(document))
    model = Model()
    analyst = AdapterAnalyst(model=model)
    analyst.parse_args(["--work-dir", str(tmp_path), "--record", str(path)])
    with pytest.raises(CoverageAnalysisError):
        analyst.coverage_analyst(path)
    assert model.calls == []


def source_project(root, rtl=b"module counter; endmodule\n"):
    from booley.flows.sim.coverage_json import content_digest
    from booley.flows.sim.coverage_provenance import coverage_digest

    path = persist_coverage_record(root)
    (root / "rtl").mkdir()
    (root / "tb").mkdir()
    (root / "rtl/counter.sv").write_bytes(rtl)
    (root / "tb/counter_tb.sv").write_bytes(b"module counter_tb; endmodule\n")
    core = root / "counter.core"
    core.write_text(
        "CAPI=2:\nname: acme:demo:counter:1.0\nfilesets:\n  rtl:\n    files: [rtl/counter.sv]\n    file_type: systemVerilogSource\n  tb:\n    files: [tb/counter_tb.sv]\n    file_type: systemVerilogSource\n    tags: [tb]\ntargets:\n  sim_counter:\n    flow: sim\n    filesets: [rtl, tb]\n    toplevel: counter_tb\n    flow_options:\n      tool: verilator\n"
    )
    document = json.loads(path.read_text())
    for category, fingerprint in (("rtl", "rtl_sources"), ("testbench", "testbench_sources")):
        for item in document["source_closure"][category]:
            item["sha256"] = content_digest((root / item["path"]).read_bytes())
        document["fingerprints"][fingerprint] = coverage_digest(
            document["source_closure"][category]
        )
    document["fingerprints"]["target_definition"] = coverage_digest(
        {"core": core.read_text(), "identity": document["target"]["identity"]}
    )
    path.write_text(json.dumps(document))
    return path


def test_verified_sources_are_available_only_through_scoped_tool(tmp_path):
    path = source_project(tmp_path)
    model = Model()
    analyst = AdapterAnalyst(model=model)
    analyst.parse_args(["--work-dir", str(tmp_path), "--record", str(path)])
    report = analyst.coverage_analyst(path).to_dict()
    assert report["source_access"] == "verified"
    prompt = json.loads(model.calls[0].prompt)
    assert prompt["source_access"] == "verified"
    assert "module counter" not in model.calls[0].prompt
    assert model.calls[0].nested_mcp_tools == ["coverage_evidence"]


# The persisted report format (booley.coverage-analysis/v4) fixes these keys.
_REPORT_KEYS = {
    "$schema",
    "analysis_scope",
    "closure_recommendation",
    "coverage_record_id",
    "eligibility",
    "hypotheses",
    "limitations",
    "observed_evidence",
    "recommendations",
    "source_access",
    "target",
    "waiver_candidates",
}


@pytest.mark.parametrize("defect", ["stale", "missing", "core", "closure", "symlink"])
def test_source_mismatch_degrades_transactionally_to_report_only(tmp_path, defect):
    path = source_project(tmp_path)
    source = tmp_path / "tb/counter_tb.sv"
    if defect == "stale":
        source.write_text("SECRET changed source")
    elif defect == "missing":
        source.unlink()
    elif defect == "core":
        (tmp_path / "counter.core").write_text("invalid target")
    elif defect == "closure":
        document = json.loads(path.read_text())
        document["source_closure"]["testbench"] = []
        path.write_text(json.dumps(document))
    else:
        from tests.conftest import symlink_or_skip

        source.unlink()
        symlink_or_skip(source, tmp_path / "rtl/counter.sv")
    model = Model()
    analyst = AdapterAnalyst(model=model)
    analyst.parse_args(["--work-dir", str(tmp_path), "--record", str(path)])
    report = analyst.coverage_analyst(path).to_dict()
    assert report["source_access"] == "report_only"
    assert json.loads(model.calls[0].prompt)["source_access"] == "report_only"
    assert "SECRET" not in model.calls[0].prompt
    assert report["limitations"] == [
        "Sources unavailable, unsafe, or stale; analysis uses normalized report evidence only."
    ]
    assert set(report) == _REPORT_KEYS
    assert report["eligibility"] == "eligible"


def test_verified_candidate_is_ready_only_for_human_review(
    tmp_path, monkeypatch, fresh_evidence_session
):
    from booley.mcp import coverage_evidence

    path = source_project(tmp_path)
    point = _valid_document()["points"][0]

    def model(params):
        for key, value in params.nested_mcp_env.items():
            monkeypatch.setenv(key, value)
        result = coverage_evidence.query_active_coverage_evidence({"view": "points", "limit": 1})
        return AgentResult(
            structured={
                "hypotheses": [],
                "recommendations": [],
                "waiver_candidates": [
                    {
                        "point_ref": result["points"][0]["point_ref"],
                        "reason": "excluded",
                        "evidence": "Project scope excludes this hardware",
                    }
                ],
            }
        )

    analyst = AdapterAnalyst(model=model)
    analyst.parse_args(["--work-dir", str(tmp_path), "--record", str(path)])
    candidate = analyst.coverage_analyst(path).to_dict()["waiver_candidates"][0]
    assert candidate["screening"] == "ready_for_human_review"
    assert candidate["point_identity"] == point["identity"]
    assert "source_lines_sha256" in candidate
    assert "approval" not in candidate


# The fixture point sits on line 10, "  // line 10".
TEN_LINE_RTL = b"".join(b"  // line %d\n" % number for number in range(1, 13))
LINE_10_SHA256 = "sha256:1839c8e0c78b4cb262b995d9076d6086f63510ab1bdf5a887af9a15814c67315"


def test_candidate_is_advice_with_its_source_line_digest(
    tmp_path, monkeypatch, fresh_evidence_session, capsys
):
    from booley.mcp import coverage_evidence

    path = source_project(tmp_path, TEN_LINE_RTL)
    (tmp_path / ".booley" / "config").mkdir(parents=True, exist_ok=True)
    (tmp_path / ".booley/config/booley.toml").write_bytes(b"")
    seen = []

    def model(params):
        for key, value in params.nested_mcp_env.items():
            monkeypatch.setenv(key, value)
        point = coverage_evidence.query_active_coverage_evidence({"view": "points"})["points"][0]
        seen.append((params, point))
        candidate = {
            "point_ref": point["point_ref"],
            "reason": "excluded",
            "evidence": "Project scope excludes this hardware",
        }
        return AgentResult(
            structured={"hypotheses": [], "recommendations": [], "waiver_candidates": [candidate]}
        )

    result = AdapterAnalyst(model=model).execute_cli(
        [
            "--work-dir",
            str(tmp_path),
            "--record",
            str(path),
            "--report-dir",
            str(tmp_path / "analysis-reports"),
        ]
    )

    assert result.exit_code == 0, result.outcome.report_text
    params, delivered = seen[0]
    assert delivered["source_lines_sha256"] == LINE_10_SHA256
    candidates = params.output_format["properties"]["waiver_candidates"]["items"]
    assert candidates["required"] == ["point_ref", "reason", "evidence"]
    assert "proof_reference" not in params.system_prompt
    report = tmp_path / "analysis-reports/coverage_analyst/1/report.json"
    persisted = json.loads(report.read_text(encoding="utf-8"))["detail"]
    for document in (result.outcome.detail, persisted):
        candidate = document["waiver_candidates"][0]
        assert candidate["point_id"] == _valid_document()["points"][0]["id"]
        assert candidate["source_lines_sha256"] == LINE_10_SHA256
        assert candidate["screening"] == "ready_for_human_review"
        assert candidate["screening_reason"] == (
            "A person or the Developer Agent may write this waiver entry"
        )
        assert "approval" not in candidate and "proof_reference" not in candidate
    stdout_lines = capsys.readouterr().out.splitlines()
    assert "Waiver candidates:" in stdout_lines
    assert stdout_lines[stdout_lines.index("Waiver candidates:") + 1] == (
        f"  - point_id={_valid_document()['points'][0]['id']} "
        f"· source_lines_sha256={LINE_10_SHA256} "
        "· screening=ready_for_human_review · reason=excluded"
    )


def test_cli_sanitizes_waiver_candidate_output_and_handles_unavailable_digest(
    tmp_path, monkeypatch, fresh_evidence_session, capsys
):
    from booley.mcp import coverage_evidence

    document = _valid_document()
    point = document["points"][0]
    point["identity"]["hierarchy"] = "TOP." + "u" * 2000
    canonical_id = encode_coverage_point_id(point["identity"])
    point["id"] = canonical_id
    assert len(canonical_id) > 2048
    path = persist_coverage_record(tmp_path, document)

    def model(params):
        for key, value in params.nested_mcp_env.items():
            monkeypatch.setenv(key, value)
        point_ref = coverage_evidence.query_active_coverage_evidence({"view": "points"})["points"][
            0
        ]["point_ref"]
        hypothesis = {"point_refs": [point_ref], "explanation": "\x1b[31mgap\n\tdetail\x1b[0m"}
        candidate = {
            "point_ref": point_ref,
            "reason": "\x1b[31mcustom\n\treason\x1b[0m",
            "evidence": "Model-proposed custom reason",
        }
        return AgentResult(
            structured={
                "hypotheses": [hypothesis],
                "recommendations": [],
                "waiver_candidates": [candidate],
            }
        )

    args = ["--work-dir", str(tmp_path), "--record", str(path)]
    result = AdapterAnalyst(model=model).execute_cli(
        [*args, "--report-dir", str(tmp_path / "analysis-reports")]
    )
    assert result.exit_code == 0, result.outcome.report_text
    stdout = capsys.readouterr().out
    assert "\x1b" not in stdout and "\t" not in stdout
    stdout_lines = stdout.splitlines()
    assert stdout_lines[stdout_lines.index("Hypotheses:") + 1] == "  - gap detail"
    assert "Waiver candidates:" in stdout_lines
    assert stdout_lines[stdout_lines.index("Waiver candidates:") + 1] == (
        f"  - point_id={canonical_id} "
        "· source_lines_sha256=unavailable · screening=forbidden · reason=custom reason"
    )


def test_cli_analysis_never_loads_or_saves_harness_criteria(tmp_path, monkeypatch):
    monkeypatch.setenv("BOOLEY_CONTAINER", "1")
    monkeypatch.setenv("BOOLEY_AGENT_APP", "claude")  # the Sandbox spec hand-off
    path = persist_coverage_record(tmp_path)
    state = tmp_path / "state.json"
    state.write_text("intentionally not a Harness state")
    monkeypatch.setenv("BOOLEY_STATE_FILE", str(state))
    result = AdapterAnalyst(model=Model()).execute_cli(
        [
            "--work-dir",
            str(tmp_path),
            "--record",
            str(path),
            "--report-dir",
            str(tmp_path / "analysis-reports"),
        ]
    )
    assert result.exit_code == 0
    assert state.read_text() == "intentionally not a Harness state"


def test_cli_analysis_writes_no_development_state(tmp_path, monkeypatch):
    monkeypatch.setenv("BOOLEY_CONTAINER", "1")
    monkeypatch.setenv("BOOLEY_AGENT_APP", "claude")  # the Sandbox spec hand-off
    monkeypatch.delenv("BOOLEY_STATE_FILE", raising=False)
    path = persist_coverage_record(tmp_path)
    result = AdapterAnalyst(model=Model()).execute_cli(
        [
            "--work-dir",
            str(tmp_path),
            "--record",
            str(path),
            "--report-dir",
            str(tmp_path / "analysis-reports"),
        ]
    )
    assert result.exit_code == 0
    assert list(tmp_path.rglob("state.json")) == []
    assert not (tmp_path / "reviewer-state").exists()
    assert not (tmp_path / "job_logs").exists()


@pytest.mark.parametrize("failure", ["timed_out", "max_turns_exhausted"])
def test_cli_reports_unfinished_model_as_analysis_error(tmp_path, failure):
    path = persist_coverage_record(tmp_path)
    analyst = AdapterAnalyst(model=lambda params: AgentResult(**{failure: True}))
    result = analyst.execute_cli(["--work-dir", str(tmp_path), "--record", str(path)])
    assert result.exit_code == 2
    assert "model did not finish" in result.outcome.report_text


@pytest.mark.parametrize(
    ("output", "expected", "unexpected"),
    [
        ("", "provider ended without a final result", "model output is not valid JSON"),
        ("not json", "model output is not valid JSON", "provider ended without a final result"),
    ],
)
def test_cli_distinguishes_empty_and_malformed_model_output(
    tmp_path, output, expected, unexpected
):
    path = persist_coverage_record(tmp_path)
    analyst = AdapterAnalyst(model=lambda _params: AgentResult(output=output, structured=None))

    result = analyst.execute_cli(["--work-dir", str(tmp_path), "--record", str(path)])

    assert result.exit_code == 2
    assert expected in result.outcome.report_text
    assert unexpected not in result.outcome.report_text


@pytest.mark.parametrize(
    "provider_error",
    [
        ResultError("terminal result failed"),
        ClaudeSDKError("SDK failed"),
        AgentTimeoutError("provider timed out"),
        UsageLimitError("usage exhausted", provider="codex"),
        TransientAPIError("provider unavailable"),
        AgentProviderError("Codex exited unsuccessfully", provider="codex"),
        ModelUnavailableError(
            model="gpt-6-luna",
            provider="codex",
            settings=("[models] coverage_analyst",),
            detail="model_not_found",
        ),
    ],
    ids=["result", "claude-sdk", "timeout", "usage", "transient", "codex", "refused"],
)
def test_cli_reports_terminal_provider_failures_without_mutating_state(
    tmp_path, monkeypatch, capsys, provider_error
):
    path = persist_coverage_record(tmp_path)
    report_dir = tmp_path / "analysis-reports"
    state = tmp_path / "state.json"
    state.write_bytes(b"seeded state must remain byte-for-byte unchanged")
    monkeypatch.setenv("BOOLEY_STATE_FILE", str(state))

    def fail(_params):
        raise provider_error

    result = AdapterAnalyst(model=fail).execute_cli(
        ["--work-dir", str(tmp_path), "--record", str(path), "--report-dir", str(report_dir)]
    )

    assert result.exit_code == 2
    assert "Coverage analysis failed: model provider returned an error:" in (
        result.outcome.report_text
    )
    assert str(provider_error) in result.outcome.report_text
    assert ".. Diagnostic:" not in result.outcome.report_text
    persisted = json.loads((report_dir / "coverage_analyst.json").read_text())
    assert persisted["report_text"] == result.outcome.report_text
    diagnostic = Path(result.outcome.report_text.rsplit(". Diagnostic: ", 1)[1])
    assert "Traceback" in diagnostic.read_text(encoding="utf-8")
    assert "Traceback" not in capsys.readouterr().err
    assert state.read_bytes() == b"seeded state must remain byte-for-byte unchanged"


def test_cli_reports_result_error_terminal_text(tmp_path):
    path = persist_coverage_record(tmp_path)
    provider_error = ResultError("Command failed with exit code 1")
    provider_error.result = "API Error: overloaded"
    provider_error.errors = []

    def fail(_params):
        raise provider_error

    result = AdapterAnalyst(model=fail).execute_cli(
        ["--work-dir", str(tmp_path), "--record", str(path)]
    )

    assert result.exit_code == 2
    assert "model provider returned an error: API Error: overloaded" in (
        result.outcome.report_text
    )


def test_cli_does_not_misclassify_internal_runtime_error_as_provider_failure(tmp_path):
    path = persist_coverage_record(tmp_path)

    def fail(_params):
        raise RuntimeError("internal bug")

    result = AdapterAnalyst(model=fail).execute_cli(
        ["--work-dir", str(tmp_path), "--record", str(path)]
    )

    assert result.exit_code == 2
    assert result.outcome.report_text.startswith(
        "coverage_analyst failed: RuntimeError: internal bug"
    )
    assert "model provider returned an error" not in result.outcome.report_text


def test_cli_reports_backend_input_limit_as_actionable_error(tmp_path):
    from booley.runtime.agents import ContextExhaustedError

    path = persist_coverage_record(tmp_path)

    def oversized(_params):
        raise ContextExhaustedError(
            "turn/start input_too_large: max_chars=1048576, actual_chars=57231875",
            provider="codex",
        )

    result = AdapterAnalyst(model=oversized).execute_cli(
        ["--work-dir", str(tmp_path), "--record", str(path)]
    )

    assert result.exit_code == 2
    assert "model input capacity" in result.outcome.report_text
    assert "Narrow the analysis instruction" in result.outcome.report_text


def test_cli_rejects_partial_report_after_evidence_budget_exhaustion(tmp_path):
    path = persist_coverage_record(tmp_path)

    def exhausted_model(params):
        Path(params.nested_mcp_env["BOOLEY_COVERAGE_AUDIT"]).write_text(
            json.dumps({"budget_exhausted": True}), encoding="utf-8"
        )
        return AgentResult(
            structured={"hypotheses": [], "recommendations": [], "waiver_candidates": []}
        )

    result = AdapterAnalyst(model=exhausted_model).execute_cli(
        ["--work-dir", str(tmp_path), "--record", str(path)]
    )

    assert result.exit_code == 2
    assert "evidence budget exhausted" in result.outcome.report_text
    assert "narrow the analysis instruction" in result.outcome.report_text


def test_cli_rejects_partial_report_after_terminal_evidence_error(tmp_path):
    path = persist_coverage_record(tmp_path)

    def failed_evidence_model(params):
        Path(params.nested_mcp_env["BOOLEY_COVERAGE_AUDIT"]).write_text(
            json.dumps({"terminal_error": "One Coverage Point exceeds the response limit"}),
            encoding="utf-8",
        )
        return AgentResult(
            structured={"hypotheses": [], "recommendations": [], "waiver_candidates": []}
        )

    result = AdapterAnalyst(model=failed_evidence_model).execute_cli(
        ["--work-dir", str(tmp_path), "--record", str(path)]
    )

    assert result.exit_code == 2
    assert "One Coverage Point exceeds the response limit" in result.outcome.report_text
    assert "Narrow the analysis instruction" in result.outcome.report_text


def test_cli_rejects_malformed_persisted_evidence_audit(
    tmp_path, monkeypatch, fresh_evidence_session
):
    from booley.mcp import coverage_evidence

    path = persist_coverage_record(tmp_path)

    def corrupting_model(params):
        for key, value in params.nested_mcp_env.items():
            monkeypatch.setenv(key, value)
        coverage_evidence.query_active_coverage_evidence({"view": "points", "limit": 1})
        audit_path = Path(params.nested_mcp_env["BOOLEY_COVERAGE_AUDIT"])
        audit = json.loads(audit_path.read_text(encoding="utf-8"))
        audit["point_ids"] = [7]
        audit_path.write_text(json.dumps(audit), encoding="utf-8")
        return AgentResult(
            structured={"hypotheses": [], "recommendations": [], "waiver_candidates": []}
        )

    result = AdapterAnalyst(model=corrupting_model).execute_cli(
        ["--work-dir", str(tmp_path), "--record", str(path)]
    )

    assert result.exit_code == 2
    assert "point_ids must contain canonical Coverage Point IDs" in result.outcome.report_text


def test_relative_coverage_record_resolves_against_selected_work_dir(tmp_path):
    path = persist_coverage_record(tmp_path)
    analyst = AdapterAnalyst(model=Model())
    result = analyst.execute_cli(
        ["--work-dir", str(tmp_path), "--record", str(path.relative_to(tmp_path))]
    )
    assert result.exit_code == 0


def test_default_wrapper_keeps_role_usage_and_exposes_only_evidence_tool(tmp_path, monkeypatch):
    from booley.config.agent import AgentSettings
    from booley.runtime.agents import BackendConfig, _claude_backend, set_backend_config
    from booley.runtime.agents._claude_backend import ClaudeSDKBackend

    path = persist_coverage_record(tmp_path)
    options_seen = []

    monkeypatch.setattr(_claude_backend, "query", _successful_claude_query(options_seen))
    set_backend_config(
        BackendConfig(
            settings=AgentSettings(
                default_cli="claude", specialist_models={"coverage_analyst": "claude-chosen-model"}
            ),
            active_backend=ClaudeSDKBackend(auth_mode="visitor"),
        )
    )
    try:
        result = AdapterAnalyst().execute_cli(
            [
                "--work-dir",
                str(tmp_path),
                "--record",
                str(path),
                "--transcript-dir",
                str(tmp_path / "transcripts"),
            ]
        )
    finally:
        set_backend_config(None)
    assert result.exit_code == 0
    assert result.outcome.input_tokens == 20
    assert result.outcome.output_tokens == 5
    assert options_seen[0].model == "claude-chosen-model"
    assert options_seen[0].tools == []
    assert set(options_seen[0].mcp_servers) == {"booley"}
    server_env = options_seen[0].mcp_servers["booley"]["env"]
    assert server_env["BOOLEY_NESTED_MCP_TOOLS"] == "coverage_evidence"
    assert server_env["BOOLEY_COVERAGE_RECORD"] == str(path)
    assert not Path(options_seen[0].cwd).exists()
    assert list((tmp_path / "transcripts").rglob("*.jsonl"))


class _TrackedPointQuery:
    def __init__(self, inner, index: int, events: list[tuple[str, int]]) -> None:
        self._inner, self._index, self._events, self._closed = inner, index, events, False

    def __getattr__(self, name: str):
        return getattr(self._inner, name)

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self._events.append(("close", self._index))
        self._inner.close()

    def __enter__(self):
        self._inner.__enter__()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        try:
            self._inner.__exit__(exc_type, exc, tb)
        finally:
            if not self._closed:
                self._closed = True
                self._events.append(("close", self._index))


def _track_point_query_lifecycle(monkeypatch) -> list[tuple[str, int]]:
    from booley.specialists import coverage_analyst as coverage_analyst_mod

    events: list[tuple[str, int]] = []
    counter = 0
    real_open = coverage_analyst_mod.open_coverage_point_query

    def tracked_open(path: Path):
        nonlocal counter
        counter += 1
        query = real_open(path)
        events.append(("open", counter))
        return _TrackedPointQuery(query, counter, events)

    monkeypatch.setattr(  # boundary: observe CoveragePointQuery open/close lifecycle at storage seam
        coverage_analyst_mod, "open_coverage_point_query", tracked_open
    )
    return events


def test_in_memory_composition_stages_v2_evidence_for_the_scoped_tool(monkeypatch):
    from booley.flows.sim.coverage_record import DurableTargetIdentity
    from booley.specialists.coverage_analyst import analyze_coverage_record

    coverage_record = decode_document(
        _valid_document(), DurableTargetIdentity("acme:demo:counter:1.0#sim_counter")
    )
    staged_paths = []
    events = _track_point_query_lifecycle(monkeypatch)

    def invoke(_self, params):
        coverage_record_path = Path(params.nested_mcp_env["BOOLEY_COVERAGE_RECORD"])
        staged_paths.append(coverage_record_path)
        assert coverage_record_path.is_file()
        assert coverage_record_path.with_name("coverage.sqlite").is_file()
        return AgentResult(
            structured={"hypotheses": [], "recommendations": [], "waiver_candidates": []}
        )

    # The model call is the seam that shows which evidence files the scoped tool was given.
    monkeypatch.setattr(CoverageAnalystSpecialist, "_invoke_agent", invoke)

    report = analyze_coverage_record(coverage_record, None, "Explain gaps").to_dict()

    assert report["$schema"] == "booley.coverage-analysis/v4"
    assert staged_paths and not staged_paths[0].exists()
    assert events == [("open", 1), ("close", 1)]


def test_specialist_opens_and_closes_bounded_point_query(tmp_path: Path, monkeypatch) -> None:
    import ast

    from booley.specialists import coverage_analyst as coverage_analyst_mod

    tree = ast.parse(Path(coverage_analyst_mod.__file__).read_text(encoding="utf-8"))
    referenced_names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            referenced_names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.Name):
            referenced_names.add(node.id)
        elif isinstance(node, ast.Attribute):
            referenced_names.add(node.attr)
    assert "read_coverage_record" not in referenced_names
    assert "LoadedCoverageRecord" not in referenced_names

    path = persist_coverage_record(tmp_path)
    events = _track_point_query_lifecycle(monkeypatch)

    ok_result = AdapterAnalyst(model=Model()).execute_cli(
        ["--work-dir", str(tmp_path), "--record", str(path)]
    )
    assert ok_result.exit_code == 0
    assert events == [("open", 1), ("close", 1)]

    def failing_model(_params):
        return AgentResult(
            structured={
                "hypotheses": [{"point_ids": ["invented"], "explanation": "bad"}],
                "recommendations": [],
                "waiver_candidates": [],
            }
        )

    fail_result = AdapterAnalyst(model=failing_model).execute_cli(
        ["--work-dir", str(tmp_path), "--record", str(path)]
    )
    assert fail_result.exit_code == 2
    assert events == [("open", 1), ("close", 1), ("open", 2), ("close", 2)]


def test_codex_coverage_analyst_passes_configured_effort(tmp_path: Path, monkeypatch) -> None:
    from booley.config.agent import set_agent_settings
    from booley.runtime.agents import set_backend_config

    path = persist_coverage_record(tmp_path)
    (tmp_path / ".booley" / "config").mkdir(parents=True, exist_ok=True)
    (tmp_path / ".booley" / "config" / "booley.toml").write_bytes(
        b'[models]\ncoverage_analyst = "gpt-6.1-sol"\ncodex_effort = "medium"\n'
    )
    monkeypatch.setenv("BOOLEY_DIR", str(tmp_path / ".booley"))
    monkeypatch.delenv("BOOLEY_GATEWAY_EFFORT", raising=False)
    set_agent_settings(None)
    set_backend_config(None)
    try:
        model = Model()
        result = AdapterAnalyst(model=model).execute_cli(
            ["--work-dir", str(tmp_path), "--record", str(path)]
        )
    finally:
        set_agent_settings(None)
        set_backend_config(None)
    assert result.exit_code == 0, result.outcome.report_text
    assert model.calls[0].reasoning_effort == "medium"
