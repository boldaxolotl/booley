"""`booley dashboard`: human-readable HTML Job report page (GET /report/job)."""

from __future__ import annotations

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
    root = world_obj.booley / "job_logs" / "sess1" / ".runtime" / "jobs"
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
    assert set(asset_urls) == {"/assets/dashboard.css", "/assets/report.css", "/assets/report.js"}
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

    with _client(world, monkeypatch) as client:
        rows = _snapshot(client, world.wt)["results"]["jobs"]
        assert all(isinstance(r["report_url"], str) for r in rows)
        pages = [client.get(r["report_url"]) for r in rows]

    for page in pages:
        assert page.status_code == 200
        assert page.headers["content-security-policy"] == "default-src 'self'"
        audit = _HtmlAudit()
        audit.feed(page.text)
        assert audit.styles == 0
        assert audit.unsafe_attrs == []
        assert all(s.get("src") == "/assets/report.js" for s in audit.scripts)
        assert "<script>alert(1)</script>" not in page.text
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page.text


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
