"""`booley dashboard`: human-readable HTML Job report page (GET /report/job)."""

from __future__ import annotations

import builtins
import gc
import html
import json
import os
import shutil
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest

from booley.runtime import job_records
from tests.flows.implementation_blocks_support import implementation_report, target_run
from tests.harness import test_dashboard_web as web_tests
from tests.harness.test_dashboard_web import STARTED, _client, _job, _snapshot
from tests.subprocess_budget import run_bounded_child

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")

world = web_tests.world


class _HtmlAudit(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.links: list[tuple[str, str]] = []
        self.scripts: list[dict[str, str | None]] = []
        self.styles = 0
        self.unsafe_attrs: list[tuple[str, str]] = []
        self.raw_details_open: bool | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = dict(attrs)
        for name, value in attrs:
            if name in {"href", "src"} and value:
                self.links.append((tag, value))
            if name == "style" or name.lower().startswith("on"):
                self.unsafe_attrs.append((tag, name))
        if tag == "script":
            self.scripts.append(attr_map)
        elif tag == "style":
            self.styles += 1
        elif tag == "details" and attr_map.get("id") == "raw-json-section":
            self.raw_details_open = "open" in attr_map


def _write_raw_job(
    world_obj: Any,
    run_id: str,
    payload: bytes,
    *,
    endpoint: str = "sim",
    exit_code: int = 0,
    argv: list[str] | None = None,
    ended: str | None = "2026-10-08T10:00:15Z",
    location: str = "flow-reports",
) -> Path:
    root = world_obj.booley / "common" / "job_logs" / "sess1" / ".runtime" / "jobs"
    job_records.write_record(
        job_records.JobRecord(
            run_id,
            endpoint,
            STARTED,
            60,
            argv=["--target", "uart"] if argv is None else argv,
            status="done",
            exit_code=exit_code,
            work_dir=str(world_obj.wt),
            ended_at=ended,
        ),
        root,
    )
    if location == "jobs":
        path = root / run_id / "report.json"
    else:
        path = root.parent / "flow-reports" / endpoint / run_id / "report.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)
    return path


def test_report_page_navigation_topbar_and_assets(world, monkeypatch):
    monkeypatch.setenv("BOOLEY_LOCAL_TIMEZONE", "+02:00")
    _job(
        world,
        "run-nav",
        world.wt,
        target="uart",
        ended="2026-10-08T10:00:15Z",
        report={"passed": True, "elapsed_s": 15.0, "timestamp": "2026-10-08T10:00:15Z"},
    )

    with _client(world, monkeypatch) as client:
        row = _snapshot(client, world.wt)["results"]["jobs"][0]
        assert row["report_url"].startswith("/report/job?")
        assert row["raw_report_url"].startswith("/api/report?")
        page = client.get(row["report_url"])
        audit = _HtmlAudit()
        audit.feed(page.text)
        asset_urls = [u for _, u in audit.links if u.startswith("/assets/")]
        assets = {u: client.get(u) for u in asset_urls}
        back_href = next(u for tag, u in audit.links if tag == "a" and u.startswith("/?"))
        back = client.get(back_href)

    assert page.status_code == 200
    assert page.headers["content-type"].startswith("text/html")
    assert page.headers["content-security-policy"] == "default-src 'self'"
    assert set(asset_urls) == {
        "/assets/dashboard.css",
        "/assets/report.css",
        "/assets/theme.js",
        "/assets/report.js",
    }
    for url, resp in assets.items():
        assert resp.status_code == 200, url
        assert "http://" not in resp.text and "https://" not in resp.text
    assert "url(" not in assets["/assets/report.css"].text
    assert "@import" not in assets["/assets/report.css"].text
    assert parse_qs(urlparse(back_href).query) == {"worktree": [str(world.wt.resolve())]}
    assert back.status_code == 200 and back.headers["content-type"].startswith("text/html")
    for expected in (
        "Back to Dashboard",
        "J-SIM?",
        "sim",
        "PASSED",
        "12:00 · 08 OCT 2026",
        "15s",
        html.escape(row["raw_report_url"]),
    ):
        assert expected in page.text, expected


def test_report_page_renders_overview_verdict_resources_and_usage(world, monkeypatch):
    _write_raw_job(
        world,
        "run-full",
        json.dumps(
            {
                "run_id": "run-full",
                "flow": "sim",
                "eda_tools": {"uart_tb": "verilator", "spi_tb": "verilator"},
                "mode": "elab-only",
                "passed": True,
                "elapsed_s": 12.5,
                "resources": {"cpu_user_s": 4.2, "cpu_sys_s": 0.8, "peak_rss_mb": 256.5},
                "usage": {
                    "input_tokens": 1200,
                    "output_tokens": 340,
                    "cached_tokens": 500,
                    "cost_usd": 0.0425,
                },
                "detail": {
                    "mode": "elab-only",
                    "targets": [
                        {"target": "uart_tb", "passed": True},
                        {"target": "spi_tb", "passed": True},
                    ],
                },
                "report_blocks": {
                    "headline": "2/2 Targets elaborated",
                    "highlights": [{"label": "Elaborated", "value": "2/2 Targets", "tone": "met"}],
                    "sections": [
                        {
                            "title": "Elaboration Check",
                            "blocks": [
                                {
                                    "headers": ["Target", "EDA tool", "Status"],
                                    "rows": [
                                        ["uart_tb", "verilator", "pass"],
                                        ["spi_tb", "verilator", "pass"],
                                    ],
                                    "tones": ["met", "met"],
                                }
                            ],
                        }
                    ],
                },
            }
        ).encode(),
        argv=[],
    )
    huge_int = 10**400
    _write_raw_job(
        world,
        "run-partial",
        (
            '{"run_id":"run-partial","flow":"sim","exit_code":1,'
            f'"elapsed_s":{huge_int},'
            f'"resources":{{"cpu_user_s":{huge_int},"peak_rss_mb":512.0}},'
            f'"usage":{{"input_tokens":10,"cost_usd":{huge_int}}},'
            f'"detail":{{"error":"assertion failed at cycle 42","min_detected":{huge_int}}}}}'
        ).encode(),
        exit_code=1,
        ended=None,
    )
    _write_raw_job(
        world,
        "run-scope",
        json.dumps(
            {
                "run_id": "run-scope",
                "flow": "lint",
                "exit_code": 2,
                "detail": {"scope": "changed"},
                "report_text": "No files matched --scope changed",
            }
        ).encode(),
        endpoint="lint",
        exit_code=2,
    )

    with _client(world, monkeypatch) as client:
        rows = {
            Path(parse_qs(urlparse(r["report_url"]).query)["report"][0]).parent.name: r
            for r in _snapshot(client, world.wt)["results"]["jobs"]
        }
        full_html = client.get(rows["run-full"]["report_url"]).text
        partial_resp = client.get(rows["run-partial"]["report_url"])
        scope_resp = client.get(rows["run-scope"]["report_url"])

    for token in (
        "uart_tb, spi_tb",
        "verilator",
        "elab-only",
        "4.2s user",
        "0.8s sys",
        "256.5 MiB",
        "1,200",
        "$0.0425",
        "<strong>2/2 Targets elaborated</strong>",
    ):
        assert token in full_html, token
    assert "<strong>PASSED" not in full_html
    assert partial_resp.status_code == 200
    assert "assertion failed at cycle 42" in partial_resp.text
    assert "512.0 MiB" in partial_resp.text
    assert "0.0s user" not in partial_resp.text
    assert scope_resp.status_code == 200
    assert "No files matched --scope changed" in scope_resp.text


def test_report_page_renders_custom_flow_body_and_report_text_fallback(world, monkeypatch):
    nested: Any = "leaf"
    for level in range(6):
        nested = {f"lvl_{level}": nested}
    _write_raw_job(
        world,
        "run-custom",
        json.dumps(
            {
                "run_id": "run-custom",
                "flow": "custom_flow",
                "passed": True,
                "detail": {
                    "summary": "custom ok",
                    "rows": [{"name": "a", "cycles": 10}, {"name": "b", "cycles": 20}],
                    "many": list(range(105)),
                    "deep": nested,
                },
                "extra_note": "top-level extra",
            }
        ).encode(),
        endpoint="custom_flow",
    )
    _write_raw_job(
        world,
        "run-text",
        json.dumps(
            {"run_id": "run-text", "flow": "custom_flow", "report_text": "Plain text summary"}
        ).encode(),
        endpoint="custom_flow",
    )

    with _client(world, monkeypatch) as client:
        rows = {
            Path(parse_qs(urlparse(r["report_url"]).query)["report"][0]).parent.name: r
            for r in _snapshot(client, world.wt)["results"]["jobs"]
        }
        custom_html = client.get(rows["run-custom"]["report_url"]).text
        text_html = client.get(rows["run-text"]["report_url"]).text

    for token in ("custom ok", "<table", "<th", "cycles", "top-level extra", "and 5 more"):
        assert token in custom_html, token
    assert "Plain text summary" in text_html
    assert "<pre" in text_html


@pytest.mark.parametrize(
    ("run_id", "payload", "location"),
    [
        ("bad-json", b"{not valid json", "flow-reports"),
        ("bad-utf8", b"\xff\xfe\x80not-utf8", "flow-reports"),
        ("utf16", json.dumps({"run_id": "utf16", "passed": True}).encode("utf-16"), "jobs"),
        ("non-obj", b"[1, 2, 3]", "jobs"),
        ("deep", b"[" * 2000 + b"]" * 2000, "flow-reports"),
    ],
    ids=["bad-json", "bad-utf8", "utf16", "non-obj", "deep"],
)
def test_malformed_reports_stay_linked_and_render_fallback_html(
    world, monkeypatch, run_id, payload, location
):
    _write_raw_job(world, run_id, payload, location=location)

    with _client(world, monkeypatch) as client:
        row = _snapshot(client, world.wt)["results"]["jobs"][0]
        assert row["result"] == "PASSED"
        assert isinstance(row["report_url"], str) and row["report_url"].startswith("/report/job?")
        assert isinstance(row.get("raw_report_url"), str) and row["raw_report_url"].startswith(
            "/api/report?"
        )
        page = client.get(row["report_url"])

    assert page.status_code == 200
    assert page.headers["content-type"].startswith("text/html")
    assert 'role="alert"' in page.text
    assert "Back to Dashboard" in page.text
    assert html.escape(row["raw_report_url"]) in page.text
    assert 'id="raw-json-text"' in page.text


def _lint_blocks(
    targets: list[tuple[list[str], str | None]],
    findings: list[tuple[list[str], str | None]] | None = None,
    *,
    notes: tuple[str, ...] = (),
) -> dict[str, Any]:
    """The ``report_blocks`` a lint run stores: tables of (row, tone) and optional note lines."""
    sections: list[dict[str, Any]] = [
        {
            "title": "Lint Targets",
            "blocks": [
                {
                    "headers": ["Target", "Linter", "Warnings", "Errors", "Status"],
                    "rows": [row for row, _ in targets],
                    "tones": [tone for _, tone in targets],
                }
            ],
        }
    ]
    if findings is not None:
        sections.append(
            {
                "title": "Lint Findings",
                "blocks": [
                    {
                        "headers": ["Target", "Rule", "Location", "Message", "Severity"],
                        "rows": [row for row, _ in findings],
                        "tones": [tone for _, tone in findings],
                    },
                    *({"text": note, "tone": None} for note in notes),
                ],
            }
        )
    return {
        "headline": "Lint: 1 warnings · verilator",
        "highlights": [{"label": "Warnings", "value": "1", "tone": "warn"}],
        "sections": sections,
    }


def _write_flow(
    world_obj: Any,
    run_id: str,
    endpoint: str,
    detail: dict[str, Any],
    *,
    exit_code: int = 0,
    blocks: dict[str, Any] | None = None,
) -> None:
    payload: dict[str, Any] = {
        "run_id": run_id,
        "flow": endpoint,
        "passed": exit_code == 0,
        "detail": detail,
    }
    if blocks is not None:
        payload["report_blocks"] = blocks
    _write_raw_job(
        world_obj, run_id, json.dumps(payload).encode(), endpoint=endpoint, exit_code=exit_code
    )


def _write_specialist(
    world_obj: Any,
    run_id: str,
    endpoint: str,
    detail: dict[str, Any],
    *,
    exit_code: int = 0,
    argv: list[str] | None = None,
) -> None:
    payload: dict[str, Any] = {
        "run_id": run_id,
        "mcp_tool": endpoint,
        "passed": exit_code == 0,
        "detail": detail,
    }
    if argv is not None:
        payload["argv"] = argv
    _write_raw_job(
        world_obj,
        run_id,
        json.dumps(payload).encode(),
        endpoint=endpoint,
        exit_code=exit_code,
        argv=[] if argv is None else argv,
        location="jobs",
    )


def _write_implementation(
    world_obj: Any, run_id: str, flow: str, runs: dict[str, Any], *, exit_code: int = 0, **kwargs
) -> None:
    """A synth or fpga Job whose report holds what the Flow stores for these Target runs."""
    report = implementation_report(flow, runs, **kwargs)
    _write_flow(
        world_obj,
        run_id,
        flow,
        report["detail"],
        exit_code=exit_code,
        blocks=report["report_blocks"],
    )


def _fetch_reports(world_obj: Any, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    with _client(world_obj, monkeypatch) as client:
        rows = {
            Path(parse_qs(urlparse(r["report_url"]).query)["report"][0]).parent.name: r
            for r in _snapshot(client, world_obj.wt)["results"]["jobs"]
        }
        return {name: client.get(row["report_url"]) for name, row in rows.items()}


def _assert_report_shell_autoescapes(world_obj: Any) -> None:
    from booley.harness.dashboard import web_job_report
    from booley.harness.dashboard.jobs import JobView

    quote_job = JobView(
        root=world_obj.booley / "jobs",
        record=job_records.JobRecord(
            "run-quote-xss",
            "custom'flow",
            STARTED,
            60,
            argv=[],
            status="done",
            exit_code=0,
            work_dir=str(world_obj.wt),
            ended_at="2026-10-08T10:00:15Z",
        ),
        state="done",
        handle="s'1",
        checkout=str(world_obj.wt),
    )
    quote_page = web_job_report.render_report_page(
        quote_job,
        b'{"flow":"sim","exit_code":0}',
        dashboard_url="/?worktree=/wt's",
        raw_report_url="/api/report?id=1",
    ).decode("utf-8")
    assert "<title>custom&#39;flow" in quote_page
    assert '<span class="flow-name">custom&#39;flow</span>' in quote_page


def test_report_page_escapes_html_and_enforces_strict_csp(world, monkeypatch):
    xss = '<script>alert(1)</script><img src=x onerror=alert(1)></pre>"'
    _write_raw_job(
        world,
        "run-xss",
        json.dumps(
            {
                "run_id": "run-xss",
                "flow": "sim",
                "exit_code": 1,
                "detail": {"error": xss, f"key-{xss}": xss, "items": [{f"col-{xss}": xss}]},
                "report_text": xss,
            }
        ).encode(),
        exit_code=1,
    )
    _write_raw_job(world, "run-bad-xss", f"not json {xss}".encode(), location="jobs")
    cov_t = {
        "simulation": "pass",
        "collection": "ok",
        "evaluation": "fail",
        "error": xss,
        "coverage_metrics": {f"m-{xss}": {"percent": 40.0, "threshold": 80.0, "met": False}},
    }
    obs = {
        "test": f"test-{xss}",
        "functional": "fail",
        "assertions": "fail",
        "failure_class": xss,
        "cycle_count": 7,
        "detail": xss,
    }
    _write_flow(
        world,
        "run-sim-xss",
        "sim",
        {
            "coverage": True,
            "targets": {f"t-{xss}": cov_t},
            "records": {f"t-{xss}": {"grade": "fail", "warnings": [xss], "observations": [obs]}},
        },
        exit_code=1,
    )
    finding = {
        "severity": "error",
        "rule": f"R-{xss}",
        "file": f"rtl/{xss}.sv",
        "line": 9,
        "target": f"lt-{xss}",
        "message": xss,
    }
    _write_flow(
        world,
        "run-lint-xss",
        "lint",
        {"targets": [f"lt-{xss}"]},
        exit_code=1,
        blocks=_lint_blocks(
            [([f"lt-{xss}", f"t-{xss}", "0", "1", "errors"], "fail")],
            [
                (
                    [
                        f"lt-{xss}",
                        finding["rule"],
                        f"{finding['file']}:9",
                        finding["message"],
                        "error",
                    ],
                    "fail",
                )
            ],
        ),
    )
    clock = {"period_ns": None, "wns_ns": -0.5, "whs_ns": None}
    _write_implementation(
        world,
        "run-synth-xss",
        "synth",
        {
            f"s-{xss}": target_run(
                {"area_kge": 1.2, "per_clock": {f"clk-{xss}": {**clock, "fmax_mhz": None}}},
                passed=False,
                infra_error=xss,
                failure_reasons=(xss,),
            )
        },
        exit_code=1,
        baselines={f"s-{xss}": target_run(passed=False, infra_error=f"basis-{xss}")},
    )
    _write_implementation(
        world,
        "run-fpga-xss",
        "fpga",
        {f"f-{xss}": target_run({"lut_count": 10}, passed=False, failure_reasons=(xss,))},
        exit_code=1,
    )
    mut = {
        "id": f"M-{xss}",
        "category": xss,
        "file": f"rtl/{xss}.sv",
        "line": 4,
        "status": "not_detected",
        "first_killing_test": xss,
        "sim_output_snippet": xss,
    }
    _write_flow(
        world,
        "run-mut-xss",
        "mutation",
        {
            "detected": 0,
            "total_valid": 1,
            "failed": True,
            "phase": xss,
            "reason": xss,
            "classified": [mut],
        },
        exit_code=1,
    )
    _write_flow(
        world,
        "run-mut-surv-xss",
        "mutation",
        {"detected": 0, "total_valid": 1, "survivors": [xss]},
        exit_code=1,
    )
    rev_issue = {
        "finding_id": f"F-{xss}",
        "severity": f"sev-{xss}",
        "status": f"st-{xss}",
        "category": xss,
        "file": f"rtl/{xss}.sv",
        "line": 7,
        "summary": xss,
        "fix_suggestion": xss,
        "regrade": {
            "original_severity": f"orig-{xss}",
            "severity": f"sev-{xss}",
            "reason": xss,
            "actor": "reviewer",
        },
    }
    rev_contract = {
        "category": xss,
        "focus": xss,
        "mode": xss,
        "scope": [f"rtl/{xss}.sv"],
        "spec_source": f"specs/{xss}.md",
        "declared_guides": [f"guide-{xss}"],
    }
    _write_specialist(
        world,
        "run-rev-xss",
        "reviewer",
        {
            "review_outcome": xss,
            "gate_passed": False,
            "recheck_of": f"ref-{xss}",
            "CRITICAL": 1,
            "contract": rev_contract,
            "issue_list": [rev_issue],
            "refused_waivers": [{"finding_id": f"F-{xss}", "ruling": xss}],
        },
        exit_code=1,
    )
    waiver = {
        "point_id": f"W-{xss}",
        "reason": xss,
        "evidence": xss,
        "source_lines_sha256": f"sha256:{xss}",
        "screening": xss,
        "screening_reason": xss,
    }
    _write_specialist(
        world,
        "run-cov-xss",
        "coverage_analyst",
        {
            "closure_recommendation": xss,
            "eligibility": xss,
            "source_access": xss,
            "target": {"selector": f"sel-{xss}", "identity": f"id-{xss}"},
            "coverage_record_id": f"rec-{xss}",
            "limitations": [xss],
            "recommendations": [{"action": xss, "point_ids": [f"P-{xss}"]}],
            "hypotheses": [{"explanation": xss, "point_ids": [f"H-{xss}"]}],
            "waiver_candidates": [waiver],
        },
        exit_code=1,
    )
    _write_root_job(world, "run-measure-xss", "measure", _measure_doc(xss=xss), exit_code=1)
    _write_root_job(
        world, "run-review-disc-xss", "review", _review_discovery_doc(xss=xss), exit_code=2
    )
    _write_root_job(
        world, "run-review-ver-xss", "review", _review_verify_doc(xss=xss), exit_code=2
    )

    pages = _fetch_reports(world, monkeypatch)
    headings = {
        "run-sim-xss": ("<h2>Coverage</h2>", "<h2>Simulation Targets</h2>"),
        "run-lint-xss": ("<h2>Lint Targets</h2>", "<h2>Lint Findings</h2>"),
        "run-synth-xss": ("<h2>ASIC Synthesis Targets</h2>", "<h2>Per-Clock Timing</h2>"),
        "run-fpga-xss": ("<h2>FPGA Targets</h2>",),
        "run-mut-xss": ("<h2>Mutation Summary</h2>", "<h2>Mutants</h2>"),
        "run-mut-surv-xss": ("<h2>Mutation Summary</h2>", "<h2>Surviving Mutants</h2>"),
        "run-rev-xss": (
            "<h2>Review Summary</h2>",
            "<h2>Findings</h2>",
            "<h2>Refused Waivers</h2>",
        ),
        "run-cov-xss": (
            "<h2>Coverage Analysis</h2>",
            "<h2>Limitations</h2>",
            "<h2>Recommendations</h2>",
            "<h2>Hypotheses</h2>",
            "<h2>Waiver Candidates</h2>",
        ),
        "run-measure-xss": ("<h2>Run</h2>", "<h2>Failing</h2>", "<h2>Metrics</h2>"),
        "run-review-disc-xss": ("<h2>Run</h2>", "<h2>Errored reviews</h2>", "<h2>Needs you</h2>"),
        "run-review-ver-xss": ("<h2>Run</h2>", "<h2>Waivers</h2>", "<h2>Needs you</h2>"),
    }
    for name, page in pages.items():
        assert page.status_code == 200, name
        assert page.headers["content-security-policy"] == "default-src 'self'"
        audit = _HtmlAudit()
        audit.feed(page.text)
        assert audit.styles == 0 and audit.unsafe_attrs == []
        assert all(
            s.get("src") in {"/assets/theme.js", "/assets/report.js"} for s in audit.scripts
        )
        assert "<script>alert(1)</script>" not in page.text
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page.text
        if name in headings:
            assert "<h2>Details</h2>" not in page.text, name
            assert "<h2>Additional fields</h2>" not in page.text, name
            for heading in headings[name]:
                assert heading in page.text, (name, heading)
    _assert_report_shell_autoescapes(world)


def test_report_page_renders_sim_and_coverage_flows(world, monkeypatch):
    run_headers = ["Test", "Failure", "Assertions", "Cycles", "Detail", "Functional"]
    rec_blocks = {
        "headline": "≤1/5 tests passed · grade fail",
        "highlights": [{"label": "Tests", "value": "≤1/5 passed", "tone": "fail"}],
        "sections": [
            {
                "title": "Simulation Targets",
                "blocks": [
                    {
                        "headers": ["Target", "Passed", "Failed", "Total", "Warnings", "Grade"],
                        "rows": [["uart_tb", "≤1", "≥4", "5", "1", "fail (incomplete)"]],
                        "tones": ["fail"],
                    },
                    {"text": "uart_tb: clock skew warning", "tone": "warn"},
                ],
            },
            {
                "title": "Test Runs",
                "blocks": [
                    {
                        "headers": run_headers,
                        "rows": [
                            [
                                "test_fail_second",
                                "protocol",
                                "fail",
                                "4096",
                                '{"addr": "0x10"}',
                                "fail · timeout",
                            ],
                            ["test_pass_first", "—", "clean", "120", "—", "pass"],
                        ],
                        "tones": ["fail", "met"],
                    },
                    {
                        "text": "Showing 2 of 5 Test Runs; at least 3 of the 3 others failed.",
                        "tone": "fail",
                    },
                ],
            },
        ],
    }
    _write_flow(world, "sim-rec", "sim", {}, exit_code=1, blocks=rec_blocks)
    cov_metrics = {
        "line": {"percent": 92.5, "threshold": 80.0, "met": True},
        "branch": {"percent": 60.0, "threshold": 75.0, "met": False},
    }
    cov_t = {
        "simulation": "pass",
        "collection": "ok",
        "evaluation": "fail",
        "coverage_metrics": cov_metrics,
    }
    cov_rec = {
        "grade": "pass",
        "observations": [{"test": "cov_smoke", "functional": "pass", "cycle_count": 50}],
    }
    _write_flow(
        world,
        "sim-cov",
        "sim",
        {"coverage": True, "targets": {"uart_tb": cov_t}, "records": {"uart_tb": cov_rec}},
        exit_code=1,
    )
    elab_blocks = {
        "headline": "1/2 Targets elaborated",
        "highlights": [{"label": "Elaborated", "value": "1/2 Targets", "tone": "fail"}],
        "sections": [
            {
                "title": "Elaboration Check",
                "blocks": [
                    {
                        "headers": ["Target", "EDA tool", "Failure class", "Reason", "Status"],
                        "rows": [
                            ["bad_tb", "verilator", "compile", "syntax error", "fail"],
                            ["ok_tb", "verilator", "—", "—", "pass"],
                        ],
                        "tones": ["fail", "met"],
                    }
                ],
            }
        ],
    }
    _write_flow(world, "sim-elab", "sim", {}, exit_code=1, blocks=elab_blocks)
    cyc = [
        {"target": "uart", "test": "t_ok", "verdict": "PASS", "cycles": 10},
        {"target": "spi", "test": "t_bad", "verdict": "FAIL", "cycles": 99},
    ]
    _write_flow(
        world,
        "sim-legacy",
        "sim",
        {"targets": 2, "targets_passed": 1, "elab_failed": 1, "cycle_counts": cyc},
        exit_code=1,
    )
    _write_flow(world, "sim-old", "sim", {"campaigns": {"uart": {}}})
    _write_flow(world, "sim-bare", "sim", {"records": {"uart": {"grade": "pass"}}})

    pages = _fetch_reports(world, monkeypatch)
    rec = pages["sim-rec"].text
    for tok in (
        "<h2>Simulation Targets</h2>",
        "<h2>Test Runs</h2>",
        "clock skew warning",
        "incomplete",
        "row-fail",
        "4096",
        "120",
        "protocol",
        "Showing 2 of 5",
        "≥4",
    ):
        assert tok in rec, tok
    assert "<h2>Details</h2>" not in rec and rec.index("test_fail_second") < rec.index(
        "test_pass_first"
    )

    cov = pages["sim-cov"].text
    for tok in (
        "<h2>Coverage</h2>",
        "<h2>Simulation Targets</h2>",
        "line: 92.5%",
        "vs 80%",
        "met",
        "branch: 60%",
        "vs 75%",
        "unmet",
    ):
        assert tok in cov, tok
    assert "<h2>Details</h2>" not in cov

    elab = pages["sim-elab"].text
    assert "<h2>Elaboration Check</h2>" in elab and "<h2>Details</h2>" not in elab
    elab_body = elab[elab.index("<h2>Elaboration Check</h2>") :]
    assert elab_body.index("bad_tb") < elab_body.index("ok_tb") and "syntax error" in elab

    for name in ("sim-legacy", "sim-old", "sim-bare"):
        older = pages[name].text
        assert "<h2>Details</h2>" in older, name
        assert "Simulation (Legacy)" not in older and "Older simulation report" not in older


def _coverage_of(records: dict[str, Any]) -> dict[str, Any]:
    """A coverage run's detail: the report whose page still reads Simulation Records."""
    targets = {name: {"simulation": "pass", "evaluation": "pass"} for name in records}
    return {"coverage": True, "targets": targets, "records": records}


def test_report_page_sim_edge_counts_blocked_coverage_and_many_targets(world, monkeypatch):
    _write_flow(
        world,
        "sim-asrt",
        "sim",
        _coverage_of(
            {
                "uart": {
                    "grade": "fail",
                    "observation_counts": {
                        "functional": {"pass": 1, "fail": 1},
                        "assertions": {"dirty": 1, "clean": 1},
                    },
                    "observations": [
                        {"test": "t_dirty", "functional": "pass", "assertions": "dirty"},
                        {"test": "t_fn_fail", "functional": "fail", "assertions": "clean"},
                    ],
                }
            }
        ),
        exit_code=1,
    )
    _write_flow(
        world,
        "sim-trunc-axes",
        "sim",
        _coverage_of(
            {
                "uart": {
                    "grade": "fail",
                    "observation_counts": {
                        "functional": {"pass": 4, "fail": 1},
                        "assertions": {"dirty": 1},
                    },
                    "observation_total": 5,
                    "observations_truncated": True,
                    "observations": [{"test": "t_fn", "functional": "fail"}],
                }
            }
        ),
        exit_code=1,
    )
    _write_flow(
        world,
        "sim-cov-blocked",
        "sim",
        {
            "coverage": True,
            "targets": {
                "uart": {
                    "simulation": "pass",
                    "collection": "collector_error",
                    "evaluation": "blocked",
                    "coverage_metrics": {},
                }
            },
            "records": {},
        },
        exit_code=2,
    )
    many_recs = {f"t{i:03d}": {"grade": "pass"} for i in range(100)}
    many_recs["t_fail_last"] = {
        "grade": "fail",
        "observations": [{"test": "t_late", "functional": "fail"}],
    }
    _write_flow(world, "sim-many", "sim", _coverage_of(many_recs), exit_code=1)

    pages = _fetch_reports(world, monkeypatch)
    asrt = pages["sim-asrt"].text
    assert (
        '<td><span class="mono">0</span></td><td><span class="mono">2</span></td><td><span class="mono">2</span></td>'
        in asrt
    )
    trunc_axes = pages["sim-trunc-axes"].text
    assert "≤4" in trunc_axes and "≥1" in trunc_axes

    blocked = pages["sim-cov-blocked"].text
    assert (
        'class="row-fail"' in blocked
        and '<span class="pill pill-destructive">collector_error</span>' in blocked
        and '<span class="pill pill-destructive">blocked</span>' in blocked
    )

    many = pages["sim-many"].text
    assert "t_fail_last" in many and "Test Runs · t_fail_last" in many
    assert "Showing 100 of 101 targets." in many


def test_report_page_renders_lint_flow(world, monkeypatch):
    targets = [
        (["spi", "verible", "1", "1", "errors"], "fail"),
        (["uart", "verilator", "2", "0", "warnings"], "warn"),
        (["gpio", "verilator", "0", "0", "clean"], "met"),
    ]
    findings = [
        (["spi", "—", "—", "undriven net", "error"], "fail"),
        (["uart", "WIDTH", "rtl/uart.sv:12", "width mismatch", "warning"], "warn"),
        (["uart", "MACRO", "rtl/uart.sv:20", "`A differs from `B", "warning"], "warn"),
    ]
    _write_flow(
        world,
        "lint-multi",
        "lint",
        {"targets": ["spi", "uart", "gpio"], "total_warnings": 3},
        exit_code=1,
        blocks=_lint_blocks(targets, findings, notes=["Showing 2 of 25 findings."]),
    )
    _write_flow(
        world,
        "lint-clean",
        "lint",
        {"targets": ["gpio"], "total_warnings": 0},
        blocks=_lint_blocks([(["gpio", "verilator", "0", "0", "clean"], "met")]),
    )

    pages = _fetch_reports(world, monkeypatch)

    multi = pages["lint-multi"].text
    for tok in (
        "<h2>Lint Targets</h2>",
        "<h2>Lint Findings</h2>",
        "Back to Dashboard",
        '<tr class="row-fail"><td>spi</td>',
        '<tr class="row-warn"><td>uart</td>',
        '<span class="pill pill-destructive">errors</span>',
        '<span class="pill pill-warning">warnings</span>',
        '<span class="pill pill-success">clean</span>',
        "rtl/uart.sv:12",
        "Showing 2 of 25 findings.",
        # A diagnostic cell is literal text: paired backticks are not a code span.
        "<td>`A differs from `B</td>",
    ):
        assert tok in multi, tok
    assert multi.index("<h2>Lint Targets</h2>") < multi.index("<h2>Lint Findings</h2>")
    assert multi.index("undriven net") < multi.index("width mismatch")
    # The blocks are the page body: no generic details, and "Additional fields" is not
    # repeated; Raw JSON still holds them.
    assert "<h2>Details</h2>" not in multi and "<h2>Additional fields</h2>" not in multi
    assert multi.index("Lint: 1 warnings") < multi.index("<h2>Lint Targets</h2>")
    assert "report_blocks" in multi.partition('<details id="raw-json-section"')[2]

    clean = pages["lint-clean"].text
    assert "<h2>Lint Targets</h2>" in clean and "<h2>Lint Findings</h2>" not in clean
    assert "<h2>Details</h2>" not in clean


def test_report_page_renders_synth_and_fpga_flows(world, monkeypatch):
    s_clk = {
        "period_ns": 4.0,
        "wns_ns": -0.35,
        "whs_ns": 0.1,
        "fmax_mhz": 229.8,
        "critical_path_ps": 4350,
    }
    _write_implementation(
        world,
        "synth-full",
        "synth",
        {
            "core_ok": target_run(
                {"area_kge": 14.5, "cell_count": 3200, "wns_ns": 0.4, "reg2reg_fmax_mhz": 250.0}
            ),
            "core_fail": target_run(
                {
                    "area_kge": 22.0,
                    "wns_ns": -0.35,
                    "whs_ns": 0.1,
                    "per_clock": {"sys_clk": s_clk},
                },
                {
                    "latches": 2,
                    "unexpected_latches": 2,
                    "comb_loops": 1,
                    "unexpected_comb_loops": 0,
                },
                passed=False,
                infra_error="license expired",
                failure_reasons=("timing failed",),
            ),
            "core_basis": target_run({"area_kge": 15.0}),
        },
        exit_code=1,
        baselines={"core_basis": target_run(passed=False, infra_error="PDK mismatch vs baseline")},
    )
    f_clk = {
        "period_ns": 10.0,
        "wns_ns": 0.25,
        "whs_ns": None,
        "fmax_mhz": 102.5,
        "critical_path_ps": None,
    }
    _write_implementation(
        world,
        "fpga-full",
        "fpga",
        {
            "arty": target_run(
                {
                    "lut_count": 1200,
                    "ff_count": 800,
                    "bram_count": 4,
                    "dsp_count": 2,
                    "wns_ns": 0.25,
                    "per_clock": {"clk_100": f_clk},
                },
                warning_reasons=("high BRAM",),
            ),
            "bare": target_run({"lut_count": 3, "ff_count": 4}),
        },
    )

    pages = _fetch_reports(world, monkeypatch)
    synth = pages["synth-full"].text
    for tok in (
        "<h2>ASIC Synthesis Targets</h2>",
        "<h2>Failure and Warning Reasons</h2>",
        "<h2>Timing</h2>",
        "<h2>Per-Clock Timing</h2>",
        "<td>14.5 kGE · 3200 cells</td>",
        "2 latches (2 unwaived) · 1 combinational loops (0 unwaived)",
        "license expired",
        "timing failed",
        "baseline infrastructure error: PDK mismatch vs baseline",
        "<td>sys_clk</td>",
        "<td>-0.35 ns</td>",
        "<td>4350 ps</td>",
        '<span class="pill pill-destructive">violated</span>',
    ):
        assert tok in synth, tok
    assert "<h2>Details</h2>" not in synth
    # The gravest rows come first: a failing Target is listed before a passing one.
    assert synth.index('<tr class="row-fail"><td>core_fail</td>') < synth.index(
        "<tr><td>core_ok</td>"
    )

    fpga = pages["fpga-full"].text
    for tok in (
        "<h2>FPGA Targets</h2>",
        "<h2>Per-Clock Timing</h2>",
        "<td>1200 LUTs · 800 FFs · 4 BRAMs · 2 DSPs</td>",
        "high BRAM",
        "<td>clk_100</td>",
        "<td>102.5 MHz</td>",
        "<td>10.0 ns</td>",
        '<span class="pill pill-success">met</span>',
        '<tr class="row-warn"><td>arty</td>',
    ):
        assert tok in fpga, tok
    assert "<h2>Details</h2>" not in fpga


def test_report_page_renders_mutation_flow(world, monkeypatch):
    m1 = {
        "index": 1,
        "id": "M001",
        "category": "arith",
        "file": "rtl/alu.sv",
        "line": 10,
        "status": "detected",
        "timed_out": True,
        "first_killing_test": "test_add",
    }
    m2 = {
        "index": 2,
        "id": "M002",
        "category": "branch",
        "file": "rtl/alu.sv",
        "line": 22,
        "status": "not_detected",
        "sim_output_snippet": "all checks passed",
    }
    _write_flow(
        world,
        "mut-cls",
        "mutation",
        {
            "detected": 1,
            "not_detected": 1,
            "min_detected": 2,
            "total_valid": 2,
            "total_scored": 2,
            "total_requested": 3,
            "failed": True,
            "phase": "score",
            "reason": "below minimum",
            "classified": [m1, m2],
        },
        exit_code=1,
    )
    _write_flow(
        world,
        "mut-surv",
        "mutation",
        {"detected": 3, "total_valid": 4, "survivors": ["branch · rtl/ctrl.sv:18"]},
        exit_code=1,
    )

    pages = _fetch_reports(world, monkeypatch)
    cls_html = pages["mut-cls"].text
    for tok in (
        "<h2>Mutation Summary</h2>",
        "<h2>Mutants</h2>",
        "1 / 2",
        "below minimum",
        "M002",
        "rtl/alu.sv:22",
        "all checks passed",
        "Killed by test_add",
        "timed out",
        "row-fail",
    ):
        assert tok in cls_html, tok
    assert "<h2>Details</h2>" not in cls_html and cls_html.index("M002") < cls_html.index("M001")

    surv_html = pages["mut-surv"].text
    assert "<h2>Mutation Summary</h2>" in surv_html and "<h2>Surviving Mutants</h2>" in surv_html
    assert '<li class="row-fail">branch · rtl/ctrl.sv:18</li>' in surv_html


def _rev_issue(
    sev: str, st: str, path: str, ln: int, msg: str, *, cat: str = "", fix: str = ""
) -> dict[str, Any]:
    return {
        "severity": sev,
        "status": st,
        "category": cat,
        "file": path,
        "line": ln,
        "summary": msg,
        "fix_suggestion": fix,
    }


def test_report_page_renders_reviewer_specialist(world, monkeypatch):
    done_detail = {
        "review_outcome": "corrective",
        "gate_passed": False,
        "CRITICAL": 1,
        "MAJOR": 1,
        "MINOR": 1,
        "NIT": 2,
        "issues": 5,
        "observation_count": 12,
        "contract": {
            "category": "rtl",
            "focus": "clocking",
            "mode": "done",
            "scope": ["rtl/a.sv", "rtl/b.sv"],
            "spec_source": "specs/uart.md",
            "declared_guides": ["cdc-guide"],
        },
        "issue_list": [
            _rev_issue("MINOR", "open", "rtl/b.sv", 10, "minor-item", cat="style"),
            _rev_issue("NIT", "open", "rtl/b.sv", 2, "nit-item", cat="naming"),
            _rev_issue("CRITICAL", "current", "rtl/top.sv", 42, "crit-item", cat="cdc", fix="2FF"),
            _rev_issue(
                "MAJOR", "open", "rtl/a.sv", 18, "major-item", cat="reset", fix="Reset reg"
            ),
        ],
    }
    recheck_detail = {
        "review_outcome": "corrective",
        "gate_passed": False,
        "recheck_of": "rev-done",
        "CRITICAL": 1,
        "issues": 1,
        "contract": {"guides": [{"name": "style-guide"}]},
        "issue_list": [
            _rev_issue("CRITICAL", "fixed", "rtl/top.sv", 42, "fixed-crit"),
            _rev_issue("CRITICAL", "still_open", "rtl/top.sv", 99, "open-crit"),
        ],
        "refused_waivers": [{"finding_id": "F-01", "ruling": "insufficient justification"}],
    }
    clean_detail = {
        "review_outcome": "no_findings",
        "gate_passed": True,
        "CRITICAL": 0,
        "MAJOR": 0,
        "MINOR": 0,
        "issues": 0,
        "contract": {"spec_text": "inline spec requirement"},
        "issue_list": [],
    }
    _write_specialist(world, "rev-done", "reviewer", done_detail, exit_code=1)
    _write_specialist(
        world, "rev-recheck", "reviewer", recheck_detail, exit_code=1, argv=["--mode", "recheck"]
    )
    _write_specialist(world, "rev-clean", "reviewer", clean_detail)

    pages = _fetch_reports(world, monkeypatch)
    done_html = pages["rev-done"].text
    done_toks = (
        "<h2>Review Summary</h2>",
        "<h2>Findings</h2>",
        "corrective",
        "failed",
        "<dt>Mode</dt><dd>done</dd>",
        "rtl",
        "clocking",
        "rtl/a.sv, rtl/b.sv",
        "specs/uart.md",
        "cdc-guide",
        "NIT",
        "Pending issues",
        "Observations",
        "rtl/top.sv:42",
        "2FF",
        "Reset reg",
        "row-fail",
        "row-warn",
    )
    assert all(t in done_html for t in done_toks) and "<h2>Details</h2>" not in done_html
    order = [done_html.index(k) for k in ("crit-item", "major-item", "minor-item", "nit-item")]
    assert order == sorted(order)

    recheck_html = pages["rev-recheck"].text
    recheck_toks = (
        "<h2>Review Summary</h2>",
        "<h2>Refused Waivers</h2>",
        "rev-done",
        "recheck",
        "style-guide",
        "F-01",
        "insufficient justification",
        "fixed",
        "still_open",
    )
    assert all(t in recheck_html for t in recheck_toks)
    fixed_row = '<tr class="row-fail"><td><span class="pill pill-destructive">CRITICAL</span></td><td><span class="pill pill-success">fixed</span></td>'
    assert fixed_row not in recheck_html

    clean_html = pages["rev-clean"].text
    clean_toks = (
        "<h2>Review Summary</h2>",
        "<h2>Findings</h2>",
        "No findings.",
        "no_findings",
        "passed",
        "inline spec requirement",
    )
    assert all(t in clean_html for t in clean_toks) and "<h2>Details</h2>" not in clean_html


def test_report_page_renders_coverage_analyst_specialist(world, monkeypatch):
    full_detail = {
        "coverage_record_id": "cov-rec-001",
        "target": {"selector": "uart_tb", "identity": "sim:uart_tb:verilator"},
        "eligibility": "eligible_with_limits",
        "source_access": "verified",
        "closure_recommendation": "coverage_not_ready",
        "limitations": ["toggle coverage disabled"],
        "observed_evidence": {"huge_sentinel": "OBSERVED_EVIDENCE_RAW_ONLY"},
        "recommendations": [{"action": "Add burst reset test", "point_ids": ["P-01", "P-02"]}],
        "hypotheses": [{"explanation": "FIFO full branch unreachable", "point_ids": ["P-03"]}],
        "waiver_candidates": [
            {
                "point_id": "P-04",
                "reason": "dead debug mux",
                "evidence": "const tied low",
                "source_lines_sha256": "sha256:abcdef0123456789",
                "screening": "ready_for_human_review",
                "screening_reason": "static proof verified",
            },
            {
                "point_id": "P-05",
                "reason": "untested reset",
                "evidence": "manual inspect",
                "screening": "forbidden",
                "screening_reason": "safety-critical",
            },
        ],
    }
    empty_detail = {
        "closure_recommendation": "coverage_ready",
        "eligibility": "eligible",
        "source_access": "report_only",
        "target": "spi_tb",
        "limitations": [],
        "recommendations": [],
        "hypotheses": [],
        "waiver_candidates": [],
    }
    _write_specialist(world, "cov-full", "coverage_analyst", full_detail)
    _write_specialist(world, "cov-empty", "coverage_analyst", empty_detail)

    pages = _fetch_reports(world, monkeypatch)
    full_html = pages["cov-full"].text
    full_toks = (
        "<h2>Coverage Analysis</h2>",
        "<h2>Limitations</h2>",
        "<h2>Recommendations</h2>",
        "<h2>Hypotheses</h2>",
        "<h2>Waiver Candidates</h2>",
        "coverage_not_ready",
        "eligible_with_limits",
        "verified",
        "uart_tb",
        "sim:uart_tb:verilator",
        "cov-rec-001",
        "toggle coverage disabled",
        "Add burst reset test",
        "P-01",
        "P-02",
        "FIFO full branch unreachable",
        "P-03",
        "P-04",
        "dead debug mux",
        "const tied low",
        "sha256:abcdef0123456789",
        "ready_for_human_review",
        "static proof verified",
        "P-05",
        "forbidden",
        "safety-critical",
        "row-fail",
    )
    assert all(t in full_html for t in full_toks) and "<h2>Details</h2>" not in full_html
    before_raw, _, after_raw = full_html.partition('<details id="raw-json-section"')
    assert (
        "OBSERVED_EVIDENCE_RAW_ONLY" not in before_raw
        and "OBSERVED_EVIDENCE_RAW_ONLY" in after_raw
    )

    empty_html = pages["cov-empty"].text
    empty_toks = (
        "<h2>Coverage Analysis</h2>",
        "coverage_ready",
        "spi_tb",
        "No recommendations.",
        "No hypotheses.",
        "No Waiver Candidates.",
    )
    assert all(t in empty_html for t in empty_toks)
    assert "<h2>Limitations</h2>" not in empty_html and "<h2>Details</h2>" not in empty_html


def test_report_page_degrades_partial_and_unrecognized_flow_detail(world, monkeypatch):
    part_sim = {
        "records": {
            "t": {
                "grade": "pass",
                "observation_counts": "bad",
                "observations": ["x", {"test": "t1", "functional": "pass", "cycle_count": True}],
            }
        }
    }
    part_lint = {
        "targets": ["u"],
        "findings": [
            "bad",
            {"severity": "warning", "file": "a.sv", "line": "bad", "message": "m"},
        ],
    }
    malformed_blocks = {"headline": "Lint: 1 warnings", "highlights": [], "sections": [{}]}
    part_synth = {
        "implementation": {
            "results": {"t": {"status": "bad", "metrics": {"per_clock": {"c": "bad"}}}}
        }
    }
    part_mut = {"detected": True, "total_valid": 2, "classified": ["bad", {"id": "M1"}]}
    cases = [
        ("part-sim", "sim", part_sim, "<h2>Details</h2>", False),
        ("part-lint", "lint", part_lint, "<h2>Details</h2>", False),
        ("part-synth", "synth", part_synth, "<h2>Details</h2>", False),
        ("part-mut", "mutation", part_mut, "<h2>Mutants</h2>", True),
        ("unrec-sim", "sim", {"error": "prep failed"}, "<h2>Details</h2>", False),
        (
            "unrec-lint",
            "lint",
            {"plan": {"ok": False}, "total_warnings": 0},
            "<h2>Details</h2>",
            False,
        ),
        (
            "unrec-synth-miss",
            "synth",
            {"plan": {}, "t": {"infra_error": "boom"}},
            "<h2>Details</h2>",
            False,
        ),
        ("unrec-synth-null", "synth", {"implementation": None}, "<h2>Details</h2>", False),
        ("unrec-synth-bad", "synth", {"implementation": "bad"}, "<h2>Details</h2>", False),
        ("unrec-mut", "mutation", {"note": "skipped"}, "<h2>Details</h2>", False),
        (
            "unrec-mut-dry",
            "mutation",
            {"mode": "dry_run", "target": "alu", "min_detected": 8, "count": 10, "seed": 42},
            "<h2>Details</h2>",
            False,
        ),
        (
            "unrec-mut-nonfail",
            "mutation",
            {"failed": False, "phase": "plan", "reason": "ok"},
            "<h2>Details</h2>",
            False,
        ),
    ]
    for run_id, endpoint, detail, _, _ in cases:
        _write_flow(world, run_id, endpoint, detail)
    _write_flow(world, "bad-blocks-lint", "lint", part_lint, blocks=malformed_blocks)

    part_rev = {
        "review_outcome": "corrective",
        "contract": "bad",
        "CRITICAL": True,
        "issues": True,
        "issue_list": [None, {"severity": "major", "file": "a.sv", "line": True, "summary": "ok"}],
        "refused_waivers": [None, {"finding_id": "F-1", "ruling": "denied"}],
    }
    part_cov = {
        "closure_recommendation": "coverage_not_ready",
        "target": True,
        "limitations": [123],
        "recommendations": ["bad"],
        "hypotheses": [123],
        "waiver_candidates": [None],
    }
    spec_cases: list[tuple[str, str, dict[str, Any], str, bool, list[str] | None]] = [
        ("part-rev", "reviewer", part_rev, "<h2>Review Summary</h2>", True, None),
        (
            "part-rev-mal",
            "reviewer",
            {
                "review_outcome": "corrective",
                "issues": 1,
                "issue_list": [None],
                "refused_waivers": [None],
            },
            "<h2>Review Summary</h2>",
            True,
            None,
        ),
        (
            "unrec-rev-dry",
            "reviewer",
            {"mode": "dry_run", "review_outcome": "advisory"},
            "<h2>Details</h2>",
            False,
            None,
        ),
        (
            "unrec-rev-guides",
            "reviewer",
            {"guide_calls": [{"name": "g"}]},
            "<h2>Details</h2>",
            False,
            ["--mode", "done"],
        ),
        ("unrec-rev-badlist", "reviewer", {"issue_list": [None]}, "<h2>Details</h2>", False, None),
        ("part-cov-mal", "coverage_analyst", part_cov, "<h2>Coverage Analysis</h2>", True, None),
        (
            "unrec-cov-badlist",
            "coverage_analyst",
            {"limitations": [], "recommendations": ["bad"]},
            "<h2>Details</h2>",
            False,
            None,
        ),
        (
            "unrec-cov-empty",
            "coverage_analyst",
            {"note": "skipped"},
            "<h2>Details</h2>",
            False,
            None,
        ),
    ]
    for run_id, endpoint, detail, _, _, argv in spec_cases:
        _write_specialist(world, run_id, endpoint, detail, argv=argv)

    root_cases = _root_degrade_cases()
    for run_id, endpoint, doc, _, _ in root_cases:
        _write_root_job(world, run_id, endpoint, doc)

    pages = _fetch_reports(world, monkeypatch)
    for run_id, _, _, expected, is_structured in [
        *cases,
        *((r, e, d, x, s) for r, e, d, x, s, _ in spec_cases),
    ]:
        resp = pages[run_id]
        assert resp.status_code == 200, run_id
        assert expected in resp.text, (run_id, expected)
        if is_structured:
            assert "<h2>Details</h2>" not in resp.text, run_id
    _assert_root_degrade(pages, root_cases)
    # Malformed blocks are ignored: the page opens with the generic details section.
    bad_blocks = pages["bad-blocks-lint"].text
    assert "<h2>Details</h2>" in bad_blocks and "<h2>Lint Targets</h2>" not in bad_blocks
    assert "<td>true</td>" not in pages["part-sim"].text.lower()
    assert "<dd>true</dd>" not in pages["part-mut"].text.lower()
    assert (
        "a.sv:1" not in pages["part-rev"].text
        and "<dd>true</dd>" not in pages["part-rev"].text.lower()
    )
    assert "Omitted 1 malformed findings" in pages["part-rev"].text
    assert "Omitted 1 malformed refused waivers" in pages["part-rev"].text
    assert "Malformed findings entries omitted; inspect Raw JSON." in pages["part-rev-mal"].text
    assert (
        "Malformed refused waivers entries omitted; inspect Raw JSON."
        in pages["part-rev-mal"].text
    )
    assert "No findings." not in pages["part-rev-mal"].text
    cov_mal = pages["part-cov-mal"].text
    assert "<dt>Target</dt>" not in cov_mal
    for noun in ("limitations", "recommendations", "hypotheses", "Waiver Candidates"):
        assert f"Malformed {noun} entries omitted; inspect Raw JSON." in cov_mal, noun
    for false_empty in ("No recommendations.", "No hypotheses.", "No Waiver Candidates."):
        assert false_empty not in cov_mal, false_empty


def test_raw_json_disclosure_truncation_copy_js_and_api_report(world, monkeypatch, tmp_path):
    big_text = "x" * 70_000
    nested_blob: Any = [0] * 50_000
    for _ in range(150):
        nested_blob = {"n": nested_blob}
    _write_raw_job(
        world,
        "run-raw",
        json.dumps({"run_id": "run-raw", "passed": True, "detail": {"blob": big_text}}).encode(),
    )
    _write_raw_job(
        world,
        "run-nested",
        json.dumps({"run_id": "run-nested", "passed": True, "detail": nested_blob}).encode(),
    )

    with _client(world, monkeypatch) as client:
        rows = {
            Path(parse_qs(urlparse(r["report_url"]).query)["report"][0]).parent.name: r
            for r in _snapshot(client, world.wt)["results"]["jobs"]
        }
        row = rows["run-raw"]
        assert isinstance(row.get("raw_report_url"), str)
        page = client.get(row["report_url"])
        nested_page = client.get(rows["run-nested"]["report_url"])
        raw = client.get(row["raw_report_url"])
        report_js = client.get("/assets/report.js")

    audit = _HtmlAudit()
    audit.feed(page.text)
    assert audit.raw_details_open is False
    assert 'id="copy-json-btn"' in page.text
    assert 'id="copy-status"' in page.text
    assert "truncated" in page.text.lower()
    assert nested_page.status_code == 200 and "truncated" in nested_page.text.lower()
    assert raw.status_code == 200
    assert raw.headers["content-type"].startswith("application/json")
    assert raw.json()["detail"]["blob"] == big_text

    node = shutil.which("node")
    if node is None:
        if os.environ.get("CI"):
            pytest.fail("CI must run the report.js copy check: install Node.js")
        pytest.skip("Node.js is required for report.js copy check")
    script = tmp_path / "check_copy.cjs"
    script.write_bytes(
        (
            "const vm = require('vm');\n"
            f"const code = {json.dumps(report_js.text)};\n"
            "async function run(shouldFail) {\n"
            "  let handler = null, copied = null;\n"
            "  const status = { textContent: '' };\n"
            "  const ctx = {\n"
            "    Promise,\n"
            "    document: { getElementById: (id) => id === 'copy-json-btn'\n"
            "      ? { addEventListener: (_, fn) => { handler = fn; } }\n"
            "      : id === 'raw-json-text' ? { textContent: '{\"ok\":true}' }\n"
            "      : id === 'copy-status' ? status : null },\n"
            "    navigator: { clipboard: { writeText: (t) => {\n"
            "      if (shouldFail) return Promise.reject(new Error('denied'));\n"
            "      copied = t; return Promise.resolve();\n"
            "    } } },\n"
            "  };\n"
            "  vm.runInNewContext(code, ctx);\n"
            "  handler();\n"
            "  await new Promise((r) => setTimeout(r, 0));\n"
            "  return { copied, status: status.textContent };\n"
            "}\n"
            "Promise.all([run(false), run(true)]).then((r) => console.log(JSON.stringify(r)));\n"
        ).encode()
    )
    done = run_bounded_child([node, str(script)])
    assert done.returncode == 0, done.stdout + done.stderr
    ok_res, err_res = json.loads(done.stdout)
    assert ok_res == {"copied": '{"ok":true}', "status": "Copied"}
    assert err_res["status"] == "Copy failed: select the text below"


def _write_root_job(
    world_obj: Any,
    run_id: str,
    endpoint: str,
    doc: dict[str, Any],
    *,
    exit_code: int = 0,
    argv: list[str] | None = None,
) -> Path:
    return _write_raw_job(
        world_obj,
        run_id,
        json.dumps(doc).encode(),
        endpoint=endpoint,
        exit_code=exit_code,
        argv=[] if argv is None else argv,
        location="jobs",
    )


def _rrow(fid: str, sev: Any, status: str, summary: str, line: int = 5) -> dict[str, Any]:
    return {
        "finding_id": fid,
        "severity": sev,
        "status": status,
        "file": "rtl/a.sv",
        "line": line,
        "summary": summary,
    }


def _rev_entry(
    role: str,
    focus: str,
    outcome: str,
    intro: list[Any] | None = None,
    *,
    resolve: Any = "major",
    pre: list[Any] | None = None,
    waivers: list[Any] | None = None,
    error: str | None = None,
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "role": role,
        "focus": focus,
        "spec": None,
        "resolve": resolve,
        "outcome": outcome,
        "introduced": intro or [],
        "error": error,
        "targets": [],
    }
    if pre is not None:
        entry["pre_existing"] = pre
    if waivers is not None:
        entry["waivers"] = waivers
    return entry


def _assert_root_degrade(
    pages: dict[str, Any], root_cases: list[tuple[str, str, dict[str, Any], str, bool]]
) -> None:
    for run_id, _, _, expected, is_structured in root_cases:
        resp = pages[run_id]
        assert resp.status_code == 200 and expected in resp.text, (run_id, expected)
        if is_structured:
            assert "<h2>Additional fields</h2>" not in resp.text, run_id
    for rid in ("disc-err-pass", "ver-bad-res", "ver-bad-err", "ver-incomp-open"):
        assert "NOT REVIEWED" in pages[rid].text and ">REVIEWED<" not in pages[rid].text, rid
    for rid in ("ver-mal-waiver", "ver-no-outcome"):
        assert "NEEDS REVIEW" in pages[rid].text and ">REVIEWED<" not in pages[rid].text, rid
    assert ">REVIEWED<" not in pages["bad-disc-status"].text
    assert "<h2>Run</h2>" in pages["ver-partial"].text
    mal = pages["ver-mal-pass"].text
    assert (
        "unknown status" in mal
        and "<h2>Waivers</h2>" in mal
        and "Omitted 1 malformed" in mal
        and ">REVIEWED<" not in mal
    )


def _extra_root_degrade_cases() -> list[tuple[str, str, dict[str, Any], str, bool]]:
    bad_body = _measure_doc()
    bad_body["view"]["commit"]["body"] = 123
    bad_metric = _measure_doc()
    bad_metric["rules"][0]["bounds"][0]["metric"] = 42
    disc_status = _review_discovery_doc(clean=True)
    disc_status["outcome"] = "open"
    disc_status["reviews"][0]["outcome"] = "open"
    disc_status["reviews"][0]["introduced"] = [_rrow("F-BAD", "CRITICAL", "bogus", "weird")]
    ver_bad_err = _review_verify_doc(clean=True)
    ver_bad_err["reviews"][0]["error"] = {"msg": "boom"}
    ver_mal_waiver = _review_verify_doc(clean=True)
    ver_mal_waiver["reviews"][0]["waivers"] = [
        {"finding_id": "F-1", "accepted": 1, "justification": "j"}
    ]
    add = "<h2>Additional fields</h2>"
    return [
        ("bad-meas-body", "measure", bad_body, add, False),
        ("bad-meas-metric", "measure", bad_metric, add, False),
        ("bad-disc-status", "review", disc_status, add, False),
        ("ver-bad-err", "review", ver_bad_err, "<h2>Errored verifications</h2>", True),
        ("ver-mal-waiver", "review", ver_mal_waiver, "report-banner-warn", True),
        (
            "ver-incomp-open",
            "review",
            {"kind": "verify", "run_id": "v", "reviews": [{"outcome": "open"}]},
            "<h2>Run</h2>",
            True,
        ),
        (
            "ver-no-outcome",
            "review",
            {"kind": "verify", "run_id": "v", "reviews": [{"outcome": "pass", "introduced": []}]},
            "missing overall outcome",
            True,
        ),
    ]


def _root_degrade_cases() -> list[tuple[str, str, dict[str, Any], str, bool]]:
    bad_amber = _measure_doc()
    bad_amber["view"]["amber"] = "rules loosened"
    disc_fixed = _review_discovery_doc()
    disc_fixed["reviews"][0]["introduced"][0]["status"] = "fixed"
    disc_bad_res = _review_discovery_doc()
    disc_bad_res["reviews"][0]["resolve"] = "bogus"
    disc_err_pass = _review_discovery_doc(clean=True)
    disc_err_pass["reviews"][0]["error"] = "runner error"
    ver_partial = {
        "kind": "verify",
        "run_id": "ver-part",
        "outcome": "open",
        "reviews": [_rev_entry("rtl", "bugs", "open", [_rrow("F-P", "MAJOR", "still_open", "s")])],
    }
    ver_bad_res = {
        "kind": "verify",
        "run_id": "ver-res",
        "outcome": "pass",
        "reviews": [
            _rev_entry(
                "rtl",
                "bugs",
                "pass",
                [_rrow(f"F-{i}", sev, "still_open", "x")],
                resolve=bad_res,
                waivers=[],
            )
            for i, (bad_res, sev) in enumerate(
                [(None, "MAJOR"), (123, "MAJOR"), ([], "MAJOR"), ("bogus", "MAJOR"), ("major", 99)]
            )
        ],
    }
    ver_mal_pass = {
        "kind": "verify",
        "run_id": "ver-mal-pass",
        "outcome": "pass",
        "reviews": [
            _rev_entry(
                "rtl",
                "bugs",
                "pass",
                ["bad", _rrow("F-U", "CRITICAL", "bogus", "weird")],
                waivers=["bad", {"finding_id": "F-U", "accepted": 1, "justification": "j"}],
            )
        ],
    }
    add = "<h2>Additional fields</h2>"
    return [
        ("bad-meas-refused", "measure", {"error": "refused", "extra": 1}, add, False),
        (
            "bad-meas-view",
            "measure",
            {"run_id": "m", "status": "completed", "view": "bad", "rules": [], "tables": []},
            add,
            False,
        ),
        ("bad-meas-amber", "measure", bad_amber, add, False),
        ("bad-disc-fixed", "review", disc_fixed, add, False),
        ("bad-disc-res", "review", disc_bad_res, add, False),
        ("bad-rev-kind", "review", {"kind": "weird", "run_id": "r", "reviews": []}, add, False),
        ("disc-err-pass", "review", disc_err_pass, "<h2>Errored reviews</h2>", True),
        ("ver-partial", "review", ver_partial, "<h2>Needs you</h2>", True),
        ("ver-bad-res", "review", ver_bad_res, "<h2>Needs you</h2>", True),
        ("ver-mal-pass", "review", ver_mal_pass, "<h2>Needs you</h2>", True),
        (
            "bad-ver-revs",
            "review",
            {"kind": "verify", "run_id": "v", "reviews": "bad"},
            add,
            False,
        ),
        *_extra_root_degrade_cases(),
    ]


def _measure_doc(
    *,
    failing: bool = True,
    amber: list[str] | None = None,
    target: str | None = None,
    xss: str = "",
) -> dict[str, Any]:
    s = f"-{xss}" if xss else ""
    results = [
        {
            "key": "area_um2_max",
            "value": 9 if failing else 4,
            "bound": {"limit": "max", "value": 5},
            "verdict": "unmet" if failing else "met",
        },
        {
            "key": "area_kge_max",
            "value": None if failing else 1.2,
            "bound": {"limit": "max", "value": 2},
            "verdict": "error" if failing else "met",
        },
    ]
    counts = dict.fromkeys(
        (
            "met",
            "unmet",
            "error",
            "tracked",
            "not_evaluated",
            "enforced",
            "enforced_error",
            "tracked_error",
            "enforced_not_evaluated",
            "tracked_not_evaluated",
        ),
        0,
    )
    counts.update(
        {
            "enforced": 2,
            "met": 0 if failing else 2,
            "unmet": int(failing),
            "error": int(failing),
            "enforced_error": int(failing),
        }
    )
    changes = (
        [
            {
                "target": "core",
                "flow": "synth",
                "key": "area_um2_max",
                "kind": "bound",
                "direction": "loosened",
                "old": 4,
                "new": 5,
                "note": "",
            }
        ]
        if (failing or amber)
        else []
    )
    bounds = [
        {"key": k, "metric": m, "limit": "max", "value": v, "test_run": None, "prefix": None}
        for k, m, v in (("area_um2_max", "area_um2", 5), ("area_kge_max", "area_kge", 2))
    ]
    deltas = [
        {"identity": "core#synth", "flow": "synth", "key": k, "delta": d, "missing": ms}
        for k, d, ms in (
            ("area_um2_max", 4 if failing else -1, None),
            ("area_kge_max", None, "error" if failing else None),
        )
    ]
    return {
        "run_id": f"m-r1{s}",
        "status": "completed",
        "wall_time_s": 12.5,
        "toolchain": {
            "image": "booley:1",
            "booley": "0.1",
            "booley_kind": "dev",
            "booley_note": None,
            "tools": {"yosys": "0.4"},
        },
        "rules": [
            {
                "identity": "core#synth",
                "flow": "synth",
                "target": f"core{s}",
                "bounds": bounds,
                "tracked": [],
            }
        ],
        "tables": [
            {
                "identity": "core#synth",
                "flow": "synth",
                "wall_time_s": 10.0,
                "values": {"plain": {}, "counted_items": {}},
                "results": results,
            }
        ],
        "view": {
            "counts": counts,
            "amber": list(amber or []),
            "target": target,
            "commit": {
                "sha": "a" * 40,
                "tree": "b" * 40,
                "measured_as": None,
                "booley_tree": None,
                "booley_commit": None,
                "subject": f"Add ALU{s}",
                "body": "",
            },
            "base": {
                "commit": "c" * 40,
                "choice": "merge-base",
                "requested": None,
                "no_base": None,
            },
            "rules_base": None,
            "base_run": {
                "problem": None,
                "base_run_id": "base-r0",
                "rules_differ": False,
                "command": None,
                "deltas": deltas,
                "tests_dropped": [],
                "toolchain_changes": ["yosys"] if failing else [],
                "worsened": [],
            },
            "history": None
            if target
            else {"position": 1, "total": 1, "earlier": [], "problems": []},
            "excerpts": [
                {
                    "identity": "core#synth",
                    "flow": "synth",
                    "key": "area_um2_max",
                    "verdict": "unmet",
                    "excerpt": f"too big{s}",
                }
            ]
            if failing
            else [],
            "rules_diff": {
                "changes": changes,
                "not_compared": None,
                "unreadable": None,
                "tests_diff": "",
            },
            "targets_without_table": [],
            "changed": {
                "file_count": 1,
                "submodule_count": 0,
                "files": [
                    {
                        "status": "M",
                        "path": f"rtl/alu{s}.sv",
                        "protected": False,
                        "constraint": False,
                    }
                ],
                "submodules": [],
            },
            "protected_edits": {"repository": [], "booley_directory": []},
            "evidence": [
                {
                    "identity": "core#synth",
                    "flow": "synth",
                    "reports": [".booley/r1/report.json"],
                    "dropped": [],
                }
            ],
            "paths": {"markdown": ".booley/r1/report.md", "json": ".booley/r1/report.json"},
        },
    }


def _review_discovery_doc(
    *, clean: bool = False, xss: str = "", requested: str | None = None
) -> dict[str, Any]:
    s = f"-{xss}" if xss else ""
    reviews = (
        [_rev_entry("rtl", "bugs", "pass", pre=[])]
        if clean
        else [
            _rev_entry(
                "rtl",
                "bugs",
                "open",
                [
                    _rrow(f"F-BLK{s}", "MAJOR", "current", f"latch{s}", 10),
                    _rrow("F-MIN", "MINOR", "current", "style", 12),
                ],
                pre=[_rrow("F-OLD", "MINOR", "current", "old", 3)],
            ),
            _rev_entry("rtl", "security", "error", pre=[], error=f"timeout{s}"),
            _rev_entry("tb", "quality", "not-needed", pre=[]),
        ]
    )
    return {
        "schema_version": 1,
        "kind": "discovery",
        "run_id": f"disc-1{s}",
        "commit": "a" * 40,
        "base": {"commit": "b" * 40, "choice": "merge-base", "requested": requested},
        "message": f"Edit alu{s}\n\nBody detail{s}.",
        "rules_changed": [],
        "changed_files": [],
        "reviews": reviews,
        "outcome": "pass" if clean else "error",
    }


def _review_verify_doc(
    *, clean: bool = False, xss: str = "", requested: str | None = None
) -> dict[str, Any]:
    s = f"-{xss}" if xss else ""
    waivers = [
        {"finding_id": "F-WOK", "accepted": True, "justification": f"safe{s}", "ruling": "ok"},
        {"finding_id": "F-WNO", "accepted": False, "justification": "nope", "ruling": "denied"},
        {"finding_id": "F-WNJ", "accepted": None, "justification": "pending", "ruling": None},
    ]
    reviews = (
        [_rev_entry("rtl", "bugs", "pass", [_rrow("F-1", "MAJOR", "fixed", "ok", 1)], waivers=[])]
        if clean
        else [
            _rev_entry(
                "rtl",
                "bugs",
                "open",
                [
                    _rrow(f"F-OPEN{s}", "MAJOR", "still_open", f"still open{s}", 5),
                    _rrow("F-FIX", "CRITICAL", "fixed", "fixed ok", 6),
                    _rrow("F-WOK", "MAJOR", "waived", "waived ok", 7),
                    {
                        **_rrow("F-REG", "MINOR", "still_open", f"regraded{s}", 9),
                        "regrade": {
                            "original_severity": "MAJOR",
                            "severity": "MINOR",
                            "reason": f"bounded{s}",
                            "actor": "reviewer",
                        },
                    },
                ],
                waivers=waivers,
            ),
            _rev_entry(
                "rtl",
                "spec",
                "error",
                [
                    {
                        **_rrow("F-ERRFIX", "CRITICAL", "fixed", "must not be fixed", 8),
                        "regrade": {
                            "original_severity": "MAJOR",
                            "severity": "CRITICAL",
                            "reason": "must not appear in re-grades",
                            "actor": "reviewer",
                        },
                    }
                ],
                waivers=[],
                error=f"crash{s}",
            ),
            _rev_entry("tb", "quality", "not-needed", waivers=[]),
        ]
    )
    return {
        "schema_version": 1,
        "kind": "verify",
        "run_id": f"ver-1{s}",
        "commit": "c" * 40,
        "base": {"commit": "b" * 40, "choice": "merge-base", "requested": requested},
        "discovery": {"commit": "a" * 40, "run_id": "20261008T100000-rev1"},
        "commits": ["d" * 40, "c" * 40],
        "since_discovery": [{"path": "rtl/alu.sv", "read": "re-checked"}],
        "message": f"Fix findings{s}\n\nVerify body{s}.",
        "rules_changed": [],
        "reviews": reviews,
        "outcome": "pass" if clean else "error",
    }


def test_report_page_renders_measurement_reports(world, monkeypatch):
    _write_root_job(world, "meas-red", "measure", _measure_doc(failing=True), exit_code=1)
    _write_root_job(
        world, "meas-amber", "measure", _measure_doc(failing=False, amber=["metrics.toml changed"])
    )
    _write_root_job(
        world,
        "meas-target",
        "measure",
        _measure_doc(failing=False, target="core"),
        argv=["--target", "core"],
    )
    _write_root_job(world, "meas-green", "measure", _measure_doc(failing=False))
    _write_root_job(world, "meas-green-nz", "measure", _measure_doc(failing=False), exit_code=1)
    older = _measure_doc(failing=False)  # stored by a release that read a separate .booley/
    older["view"]["commit"].update(booley_tree="d" * 40, booley_commit="e" * 40)
    older["view"]["rules_base"] = {"commit": "f" * 40, "choice": "merge-base", "no_base": None}
    older["view"]["protected_edits"]["booley_directory"] = ["metrics.toml"]
    _write_root_job(world, "meas-older", "measure", older)

    pages = _fetch_reports(world, monkeypatch)
    red_html = pages["meas-red"].text
    for tok in (
        "report-banner-fail",
        "NOT ACCEPTED",
        "Red: not accepted",
        "1 unmet, 1 error of 2 enforced",
        "<h2>Run</h2>",
        "<h2>Failing</h2>",
        "too big",
        "booley measure --target core",
        "<h2>Metrics</h2>",
        "row-fail",
        "pill-destructive",
        "<h2>Wall time</h2>",
        "<h2>Warnings</h2>",
        "<h2>Changed files</h2>",
        "<h2>Files</h2>",
    ):
        assert tok in red_html, tok
    assert "<h2>Additional fields</h2>" not in red_html
    assert (
        "report-banner-warn" in pages["meas-amber"].text
        and "Amber: needs review (metrics.toml changed)" in pages["meas-amber"].text
        and ">PASSED<" not in pages["meas-amber"].text
    )
    assert (
        "report-banner-warn" in pages["meas-target"].text
        and "Amber: needs review (not stored)" in pages["meas-target"].text
        and ">PASSED<" not in pages["meas-target"].text
    )
    assert (
        "report-banner-pass" in pages["meas-green"].text
        and "ACCEPTED" in pages["meas-green"].text
        and "Green: accepted" in pages["meas-green"].text
        and "pill-success" in pages["meas-green"].text
    )
    assert (
        "report-banner-pass" in pages["meas-green-nz"].text
        and "Job exited with code 1" in pages["meas-green-nz"].text
    )
    older_html = pages["meas-older"].text
    assert "rules Base" in older_html and "protected edits in the Booley Directory" in older_html


def test_report_page_never_marks_an_unreviewed_run_reviewed(world, monkeypatch):
    """#7925, #7927, #7935: unread changes, a requested Base or no review never show Reviewed."""
    asked = "b" * 40
    _write_root_job(
        world, "rev-disc-req", "review", _review_discovery_doc(clean=True, requested=asked)
    )
    _write_root_job(
        world, "rev-ver-req", "review", _review_verify_doc(clean=True, requested=asked)
    )
    empty = _review_discovery_doc(clean=True)
    empty.update(reviews=[], outcome="nothing-to-review", changed_files=["rtl/alu.sv"])
    _write_root_job(world, "rev-disc-none", "review", empty)
    unread = _review_verify_doc(clean=True)
    unread.update(
        outcome="unreviewed-changes", since_discovery=[{"path": "rtl/b.sv", "read": "unreviewed"}]
    )
    _write_root_job(world, "rev-ver-unread", "review", unread)
    older = _review_verify_doc(clean=True)
    older.pop("since_discovery", None)  # published by an earlier release
    _write_root_job(world, "rev-ver-older", "review", older)

    lost = [
        {
            "path": "rtl/b.sv",
            "role": "rtl",
            "focus": "bugs",
            "spec": None,
            "resolve": "major",
            "now": None,
        }
    ]
    for name, doc in (
        ("rev-disc-lost", _review_discovery_doc(clean=True)),
        ("rev-ver-lost", _review_verify_doc(clean=True)),
    ):
        _write_root_job(world, name, "review", {**doc, "lost_coverage": lost})

    pages = _fetch_reports(world, monkeypatch)
    for name in ("rev-disc-lost", "rev-ver-lost"):
        page = pages.pop(name).text
        assert "report-banner-fail" in page and ">REVIEWED<" not in page, name
        assert "Not Reviewed: review coverage reduced" in page, name
        assert "rtl/b.sv lost rtl bugs, resolve major" in page, name
    page = pages.pop("rev-ver-unread").text
    assert "report-banner-fail" in page and ">REVIEWED<" not in page
    assert "Not Reviewed: fix commits changed files no review read: rtl/b.sv" in page
    assert "changed since discovery, unreviewed: rtl/b.sv" in page
    page = pages.pop("rev-ver-older").text
    assert "report-banner-warn" in page and ">REVIEWED<" not in page
    assert "does not record what its fix commits changed" in page
    for name, page in pages.items():
        assert "report-banner-warn" in page.text and ">REVIEWED<" not in page.text, name
        if name != "rev-disc-none":
            assert f"Not Reviewed: requested Base {asked[:12]}" in page.text, name
    page = pages["rev-disc-none"].text
    assert "Not Reviewed: nothing to review: no Declared Review" in page
    assert "rtl/alu.sv" in page.split("Changed files no Declared Review covers", 1)[1]


def _render_root_report_without_fs(monkeypatch: pytest.MonkeyPatch, doc: Any) -> Any:
    from booley.harness.dashboard.web_job_report_runs import render_root_report

    def _forbid(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("render_root_report must not probe or read the filesystem")

    # Drain finalizers first: an unraisable-hook traceback under live guards crashes CI.
    gc.collect()
    with monkeypatch.context() as guard:
        for obj, attr in (
            (Path, "stat"),
            (Path, "exists"),
            (Path, "open"),
            (Path, "read_bytes"),
            (Path, "read_text"),
            (os, "stat"),
            (builtins, "open"),
        ):
            guard.setattr(obj, attr, _forbid)
        return render_root_report("review", doc)


def test_report_page_renders_review_reports(world, monkeypatch):
    sentinel = world.booley / "common" / "reviews" / ("a" * 40) / "20261008T100000-rev1.json"
    sentinel.parent.mkdir(parents=True, exist_ok=True)
    sentinel.write_text('{"sentinel": "DISCOVERY-SENTINEL-DO-NOT-READ"}', encoding="utf-8")

    verify_doc = _review_verify_doc(clean=False)
    _write_root_job(world, "rev-disc", "review", _review_discovery_doc(clean=False), exit_code=2)
    _write_root_job(
        world,
        "rev-disc-tgt",
        "review",
        _review_discovery_doc(clean=True),
        argv=["--target", "core"],
    )
    _write_root_job(
        world,
        "rev-disc-tgteq",
        "review",
        _review_discovery_doc(clean=True),
        argv=["--target=core"],
    )
    _write_root_job(
        world,
        "rev-disc-waive",
        "review",
        _review_discovery_doc(clean=True),
        argv=["--waive", "F-1", "--target=core"],
    )
    _write_root_job(
        world,
        "rev-disc-dd",
        "review",
        _review_discovery_doc(clean=True),
        argv=["--", "--target=core"],
    )
    _write_root_job(world, "rev-disc-ok", "review", _review_discovery_doc(clean=True))
    _write_root_job(world, "rev-ver", "review", verify_doc, exit_code=2)
    _write_root_job(world, "rev-ver-ok", "review", _review_verify_doc(clean=True))

    pages = _fetch_reports(world, monkeypatch)
    disc_html = pages["rev-disc"].text
    for tok in (
        "report-banner-fail",
        "NOT REVIEWED",
        "<h2>Run</h2>",
        "<h2>Errored reviews</h2>",
        "<h2>Needs you</h2>",
        "<h2>Non-blocking: introduced</h2>",
        "<h2>Non-blocking: pre-existing</h2>",
        "<h2>Reviews not needed</h2>",
        '<pre class="report-pre mono">Body detail.</pre>',
    ):
        assert tok in disc_html, tok
    assert "<h2>Additional fields</h2>" not in disc_html
    for rid in ("rev-disc-tgt", "rev-disc-tgteq"):
        assert (
            "report-banner-warn" in pages[rid].text
            and "Not Reviewed: not stored (--target)" in pages[rid].text
            and ">PASSED<" not in pages[rid].text
        ), rid
    for rid in ("rev-disc-ok", "rev-disc-waive", "rev-disc-dd"):
        assert "report-banner-pass" in pages[rid].text and ">REVIEWED<" in pages[rid].text, rid

    ver_html = pages["rev-ver"].text
    for tok in (
        "report-banner-fail",
        "NOT REVIEWED",
        "<h2>Run</h2>",
        "20261008T100000-rev1",
        "<h2>Errored verifications</h2>",
        "<h2>Waivers</h2>",
        "accepted",
        "refused",
        "not judged",
        "<h2>Re-grades</h2>",
        "F-REG",
        "MAJOR → MINOR",
        "bounded",
        "<h2>Needs you</h2>",
        "unverified (review errored)",
        "<h2>Fixed</h2>",
        "F-FIX",
        "<h2>Reviews not needed</h2>",
    ):
        assert tok in ver_html, tok
    assert (
        "<h2>Additional fields</h2>" not in ver_html
        and "DISCOVERY-SENTINEL-DO-NOT-READ" not in ver_html
    )
    fixed_sec = ver_html.split("<h2>Fixed</h2>", 1)[1].split("</section>", 1)[0]
    assert "F-FIX" in fixed_sec and "F-ERRFIX" not in fixed_sec
    regrades_sec = ver_html.split("<h2>Re-grades</h2>", 1)[1].split("</section>", 1)[0]
    assert "F-REG" in regrades_sec and "F-ERRFIX" not in regrades_sec
    assert (
        "report-banner-pass" in pages["rev-ver-ok"].text
        and ">REVIEWED<" in pages["rev-ver-ok"].text
    )

    view = _render_root_report_without_fs(monkeypatch, verify_doc)
    assert view is not None and "F-FIX" in view.body_html
    assert view.body_html.index("<h2>Waivers</h2>") < view.body_html.index("<h2>Re-grades</h2>")

    from booley.harness.dashboard.web_job_report_specialists import render_specialist_sections

    spec_html = render_specialist_sections(
        "reviewer",
        {
            "issue_list": [
                {
                    **_rrow("F-R1", "MINOR", "still_open", "downgraded", 3),
                    "regrade": {
                        "original_severity": "MAJOR",
                        "severity": "MINOR",
                        "reason": "bounded <ok>",
                        "actor": "reviewer",
                    },
                },
                {
                    **_rrow("F-R2", "MAJOR", "still_open", "restored", 4),
                    "regrade": {
                        "original_severity": "MAJOR",
                        "severity": "MAJOR",
                        "reason": "back to major",
                        "actor": "reviewer",
                    },
                },
            ]
        },
    )
    assert spec_html is not None
    assert "<h2>Re-grades</h2>" in spec_html
    assert "MAJOR → MINOR" in spec_html and "bounded &lt;ok&gt;" in spec_html
    assert "MAJOR → MAJOR (restored)" in spec_html


def test_verify_report_malformed_regrade_needs_review() -> None:
    """Malformed re-grade fields on a pass verify report downgrade the banner to Needs Review."""
    from booley.harness.dashboard.web_job_report_runs import render_root_report

    for bad_regrade in ("not-a-mapping", {"original_severity": "MAJOR", "severity": "MINOR"}):
        bad_doc = _review_verify_doc(clean=True)
        bad_doc["reviews"][0]["introduced"][0]["regrade"] = bad_regrade
        bad_view = render_root_report("review", bad_doc)
        assert bad_view is not None
        assert bad_view.pill_label == "NEEDS REVIEW" and "Needs Review" in bad_view.state_text
        assert "<h2>Re-grades</h2>" not in bad_view.body_html
