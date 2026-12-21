"""`booley dashboard`: Measurement and Reviewed Commit status and Markdown report viewer."""

from __future__ import annotations

import html
import json
import re
import shutil
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

from booley.harness.dashboard.jobs import JobReader
from booley.harness.dashboard.measurement import read_measurement_status, stored_measurement_status
from booley.harness.dashboard.reviewed_commit import read_review_status
from booley.harness.dashboard.web_snapshot import worktree_jobs
from booley.harness.standalone_job import standalone_jobs_dir
from booley.measurement.run_document import SCHEMA
from booley.review.review_run import (
    DISCOVERY_KIND,
    ERROR,
    NOTHING_TO_REVIEW,
    OPEN,
    PASS,
    SCHEMA_VERSION,
    store_review_run,
)
from booley.runtime import job_records
from tests.git_support import git
from tests.harness import test_dashboard_web as web_tests
from tests.harness.test_dashboard_web import (
    STARTED,
    World,
    _client,
    _job,
    _live_process,
    _page_js,
    _reply,
    _run_page,
    _search,
    _snapshot,
)

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")

world = web_tests.world

METRICS_TOML = b"[uart.sim]\ntests_failed_max = 0\n"
REVIEW_FLAG_TOML = b'[features]\nenable = ["reviewed-commits"]\n'


def _commit(repo: Path, rel: str, data: bytes, msg: str) -> str:
    target = repo / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    git(repo, "add", rel)
    git(repo, "commit", "-qm", msg)
    return git(repo, "rev-parse", "HEAD")


def _commit_metrics(repo: Path, booley_toml: bytes = b"") -> str:
    (repo / ".booley" / "config").mkdir(parents=True, exist_ok=True)
    (repo / ".booley" / "config" / "booley.toml").write_bytes(booley_toml)
    (repo / ".booley" / "config" / "metrics.toml").write_bytes(METRICS_TOML)
    git(repo, "add", ".booley/config/booley.toml", ".booley/config/metrics.toml")
    git(repo, "commit", "-qm", "add metrics")
    return git(repo, "rev-parse", "HEAD")


def _write_measurement(
    booley_dir: Path,
    checkout: Path,
    commit: str,
    run_id: str,
    verdicts: list[tuple[str, int | None]],
    *,
    markdown: str | None = None,
    status: str = "completed",
    finished_at: str = "2026-10-08T10:00:05.000000Z",
    booley_tree: str | None = None,
) -> Path:
    tree = git(checkout, "rev-parse", f"{commit}^{{tree}}")
    doc = {
        "schema": SCHEMA,
        "run_id": run_id,
        "key": {"project_tree": tree, "booley_tree": booley_tree},
        "status": status,
        "started_at": "2026-10-08T10:00:00.000000Z",
        "finished_at": finished_at,
        "tables": [
            {
                "identity": "test:uart:1.0#uart",
                "flow": "sim",
                "results": [
                    {
                        "key": f"m{i}",
                        "bound": bound,
                        "value": 1,
                        "verdict": verdict,
                        "detail": None,
                    }
                    for i, (verdict, bound) in enumerate(verdicts)
                ],
            }
        ],
    }
    path = booley_dir / "common" / "measurements" / tree / f"{run_id}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(json.dumps(doc).encode())
    md = path.with_suffix(".md")
    if markdown is not None:
        md.write_bytes(markdown.encode())
    return md


def _write_review(
    booley_dir: Path,
    commit: str,
    run_id: str,
    outcome: str,
    *,
    markdown: str | None = "# Review\n",
    older: bool = False,
    requested: str | None = None,
) -> Path:
    doc = {
        "schema_version": SCHEMA_VERSION,
        "kind": DISCOVERY_KIND,
        "run_id": run_id,
        "finished_at": "2026-12-19T00:00:00Z",
        "commit": commit,
        "outcome": outcome,
        "lost_coverage": [],
        "base": {"commit": "b" * 40, "requested": requested},
        "reviews": [],
    }
    if older:  # an earlier record's separate Booley Directory commit
        doc["booley_commit"] = "c" * 40
    json_path = store_review_run(booley_dir, doc, markdown or "")
    md_path = json_path.with_suffix(".md")
    if markdown is None:
        md_path.unlink()
    return md_path


def _measure_job(
    world: World,
    run_id: str,
    work_dir: Path,
    *,
    pid: int,
    session: str | None,
    progress: dict | None = None,
) -> None:
    root = (
        standalone_jobs_dir(world.booley)
        if session is None
        else world.booley / "common" / "job_logs" / session / ".runtime" / "jobs"
    )
    job_records.write_record(
        job_records.JobRecord(
            run_id,
            "measure",
            STARTED,
            600,
            argv=[],
            pid=pid,
            status="running",
            run_started_at=STARTED,
            work_dir=str(work_dir),
            process_identity=_live_process(world, pid),
            progress=progress if session is None else None,
        ),
        root,
    )
    if session is not None and progress is not None:
        pfile = root / run_id / "progress.json"
        pfile.parent.mkdir(parents=True, exist_ok=True)
        pfile.write_bytes(json.dumps(progress).encode())


def _setup_measurement_case(
    world: World, case: str, anc: str, head: str
) -> tuple[str, str, Path | None]:
    sa, sh = anc[:7], head[:7]
    md: Path | None = None
    if case == "measured_with_report":
        md = _write_measurement(
            world.booley, world.wt, head, "r1", [("met", 100)], markdown="# M\n"
        )
        text, state = f"Measured {sh}", "measured"
    elif case == "measured_without_report":
        _write_measurement(world.booley, world.wt, head, "r1", [("met", 100)], markdown=None)
        text, state = f"Measured {sh}", "measured"
    elif case == "error_with_ancestor":
        _write_measurement(world.booley, world.wt, anc, "r0", [("met", 100)], markdown="# A\n")
        verdicts: list[tuple[str, int | None]] = [
            ("error", 100),
            ("unmet", 100),
            ("unmet", 100),
            ("not_evaluated", 100),
        ]
        md = _write_measurement(world.booley, world.wt, head, "r1", verdicts, markdown="# H\n")
        text, state = (
            f"last Measured {sa} · latest {sh}: 1 error, 2 unmet, 1 not evaluated",
            "error",
        )
    elif case == "unmet_no_ancestor":
        md = _write_measurement(
            world.booley, world.wt, head, "r1", [("unmet", 100)], markdown="# U\n"
        )
        text, state = f"latest {sh}: 1 unmet", "unmet"
    elif case == "unmeasured_with_ancestor":
        md = _write_measurement(
            world.booley, world.wt, anc, "r0", [("met", 100)], markdown="# A\n"
        )
        text, state = f"last Measured {sa} · latest {sh}: not measured", "unmeasured"
    elif case == "booley_directory_repository":
        # What an older release stored where ``.booley`` was also its own repository.
        nested = world.wt / ".booley"
        git(nested, "init", "-q")
        git(nested, "add", "config/booley.toml")
        git(nested, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "r")
        _write_measurement(
            world.booley,
            world.wt,
            head,
            "r1",
            [("met", 100)],
            markdown="# P\n",
            booley_tree=git(nested, "rev-parse", "HEAD^{tree}"),
        )
        text, state = f"latest {sh}: not measured", "unmeasured"
    elif case == "measuring_standalone":
        _measure_job(
            world,
            "m-other",
            world.other,
            pid=7301,
            session=None,
            progress={"finished": 9, "total": 9},
        )
        _measure_job(
            world, "m-wt", world.wt, pid=7302, session=None, progress={"finished": 2, "total": 5}
        )
        text, state = "measuring 2/5 · 20s", "measuring"
    elif case == "measuring_mcp":
        _measure_job(
            world, "m-mcp", world.wt, pid=7303, session="s1", progress={"finished": 1, "total": 3}
        )
        text, state = "measuring 1/3 · 20s", "measuring"
    else:
        _measure_job(world, "m-bare", world.wt, pid=7304, session=None, progress=None)
        text, state = "measuring · 20s", "measuring"
    return text, state, md


@pytest.mark.parametrize(
    "case",
    [
        "measured_with_report",
        "measured_without_report",
        "error_with_ancestor",
        "unmet_no_ancestor",
        "unmeasured_with_ancestor",
        "booley_directory_repository",
        "measuring_standalone",
        "measuring_mcp",
        "measuring_no_counts",
    ],
)
def test_snapshot_measurement_status_states(world, monkeypatch, case):
    anc = _commit_metrics(world.wt)
    head = _commit(world.wt, "rtl.sv", b"module a; endmodule\n", "touch rtl")
    expected_text, expected_state, expected_report = _setup_measurement_case(
        world, case, anc, head
    )

    with _client(world, monkeypatch) as client:
        wt_header = _snapshot(client, world.wt)["header"]
        other_header = _snapshot(client, world.other)["header"]

    assert "measurement" not in other_header
    status = wt_header.get("measurement")
    assert status is not None, "measurement status missing from header"
    assert (status["text"], status["state"]) == (expected_text, expected_state)
    if expected_report is None:
        assert status["report_url"] is None
    else:
        parsed = urlparse(status["report_url"])
        assert parsed.path == "/report"
        assert parse_qs(parsed.query) == {
            "worktree": [str(world.wt.resolve())],
            "kind": ["measurement"],
            "report": [str(expected_report.resolve())],
        }


def test_snapshot_reviewed_commit_status_and_feature_flag(world, monkeypatch):
    pre_base = git(world.main, "rev-parse", "HEAD")
    _commit(world.main, "main2.txt", b"m2\n", "advance main")
    git(world.wt, "rebase", "-q", "main")
    anc = _commit(world.wt, "a.sv", b"module a; endmodule\n", "anc")
    head = _commit(world.wt, "b.sv", b"module b; endmodule\n", "head")
    _write_review(world.booley, pre_base, "r0", PASS)
    _write_review(world.booley, head, "r-a-pass", PASS)
    _write_review(world.booley, head, "r-open", OPEN, older=True)
    _write_review(world.booley, head, "r-err", ERROR)

    with _client(world, monkeypatch) as client:
        # Flag off, even with passing review on anc
        anc_md = _write_review(world.booley, anc, "r1", PASS, markdown="# Review 1\n")
        assert "review" not in _snapshot(client, world.wt)["header"]
        # Unparsable booley.toml -> omitted
        (world.wt / ".booley" / "config" / "booley.toml").write_bytes(b"[broken\n")
        assert "review" not in _snapshot(client, world.wt)["header"]
        # Flag on, but HEAD's latest run is open and only pre-base runs are clean
        (world.wt / ".booley" / "config" / "booley.toml").write_bytes(REVIEW_FLAG_TOML)
        anc_md.with_suffix(".json").unlink()
        _write_review(world.booley, anc, "r3-req", PASS, requested="b" * 40)
        _write_review(world.booley, anc, "r1-none", NOTHING_TO_REVIEW)
        assert "review" not in _snapshot(client, world.wt)["header"]
        # Flag on + passing anc + damaged JSON on head (skipped) -> Reviewed <anc>
        anc_md = _write_review(world.booley, anc, "r2", PASS, markdown="# Review 2\n", older=True)
        (world.booley / "common" / "reviews" / head / "r-bad.json").write_bytes(b"{bad json")
        review = _snapshot(client, world.wt)["header"].get("review")
        assert review is not None, "review status missing from header"
        assert (review["text"], review["state"]) == (
            f"Reviewed {anc[:7]} (discovery Review Run r2)",
            "reviewed",
        )
        parsed = urlparse(review["report_url"])
        assert parsed.path == "/report"
        assert parse_qs(parsed.query) == {
            "worktree": [str(world.wt.resolve())],
            "kind": ["review"],
            "report": [str(anc_md.resolve())],
        }
        # Missing .md -> report_url is None
        anc_md.unlink()
        review_no_md = _snapshot(client, world.wt)["header"]["review"]
        assert review_no_md["report_url"] is None


def test_reviewed_commit_links_the_run_that_finished_last(world, monkeypatch):
    """#7928: not the last file decides; a run with an unorderable time is not Reviewed."""
    anc = _commit(world.wt, "a.sv", b"module a; endmodule\n", "anc")
    head = _commit(world.wt, "b.sv", b"module b; endmodule\n", "head")
    slow = _write_review(world.booley, anc, "r-a-slow", PASS)
    quick = _write_review(world.booley, anc, "r-b-quick", OPEN).with_suffix(".json")
    quick.write_bytes(quick.read_bytes().replace(b"2026-12-19", b"2026-12-18"))
    _write_review(world.booley, head, "r-a", PASS)
    bad = _write_review(world.booley, head, "r-b", PASS).with_suffix(".json")
    bad.write_bytes(bad.read_bytes().replace(b'"2026-12-19T00:00:00Z"', b"null"))
    (world.wt / ".booley" / "config" / "booley.toml").write_bytes(REVIEW_FLAG_TOML)

    with _client(world, monkeypatch) as client:
        review = _snapshot(client, world.wt)["header"]["review"]

    assert review["text"] == f"Reviewed {anc[:7]} (discovery Review Run r-a-slow)"
    assert parse_qs(urlparse(review["report_url"]).query)["report"] == [str(slow.resolve())]


def _css_block(css: str, selector: str) -> str:
    match = re.search(rf"(?m)^\s*{re.escape(selector)}\s*\{{([^}}]*)\}}", css)
    assert match is not None, f"missing CSS block for {selector}"
    return match.group(1)


def _assert_markdown_report_css(css: str) -> None:
    assert ".report-page .markdown-body {" not in css
    assert ".viewer-md {" not in css
    top_css, narrow_css = css.split("@media (max-width: 560px) {", 1)
    mb_rule = _css_block(top_css, ".markdown-body")
    assert "overflow-wrap: anywhere" in mb_rule and "min-width: 0" in mb_rule
    assert "overflow-x: auto" not in mb_rule
    assert "overflow-wrap: anywhere" not in _css_block(top_css, ".markdown-body code")
    pre_rule = _css_block(top_css, ".markdown-body pre")
    assert "overflow-x: auto" in pre_rule and "overflow-wrap: normal" in pre_rule
    tw_rule = _css_block(top_css, ".table-wrap")
    assert "overflow-x: auto" in tw_rule
    assert "background-attachment: local, local, scroll, scroll" in tw_rule
    assert ".table-wrap::-webkit-scrollbar" in top_css
    assert "@supports not selector(::-webkit-scrollbar)" in top_css
    table_rule = _css_block(top_css, ".markdown-body table")
    assert "overflow-wrap: normal" in table_rule and "display: block" not in table_rule
    assert "white-space: nowrap" in _css_block(top_css, ".markdown-body th")
    assert "padding:" in _css_block(narrow_css, ".viewer-pre, .markdown-body")
    assert "font-size:" in _css_block(narrow_css, ".markdown-body table")
    assert "padding:" in _css_block(narrow_css, ".markdown-body th, .markdown-body td")


def test_markdown_report_viewer_renders_safely_and_enforces_scope(world, monkeypatch):
    git(world.wt, "checkout", "-q", "-b", "booley/wt's")
    wt_head = _commit_metrics(world.wt, REVIEW_FLAG_TOML)
    other_head = _commit_metrics(world.other)
    digest = "a" * 64
    md_body = (
        "# Heading One\n\n## Subheading\n\n"
        "| Target | Flow | Clock/Test | Metric | Value | Bound | Δ | Verdict |\n"
        "|---|---|---|---|---|---|---|---|\n"
        "| core | sim | smoke | cycles | 42 | <= 50 | -8 | PASS |\n\n"
        f"- **Toolchain:** `ghcr.io/example/toolchain@sha256:{digest}`\n"
        "- item `inline_code`\n\n"
        "Report path: `/workspace/very/long/nested/measurement/report/summary.md`\n\n"
        "```verilog\nmodule m; // <table>\nendmodule\n```\n\n"
        "<script>alert(1)</script>\n<img src=x onerror=alert(1)>\n"
        "[bad](javascript:alert(1))\n"
    )
    wt_md = _write_measurement(
        world.booley, world.wt, wt_head, "m1", [("met", 100)], markdown=md_body
    )
    other_md = _write_measurement(
        world.booley, world.other, other_head, "m2", [("met", 100)], markdown="# OTHER SECRET\n"
    )
    rev_md = _write_review(
        world.booley,
        wt_head,
        "rv1",
        PASS,
        markdown="# Review OK\n\n| Check | Status |\n|---|---|\n| lint | pass |\n",
    )
    secret = world.wt / "secret.md"
    secret.write_bytes(b"# TOP SECRET\n")

    with _client(world, monkeypatch) as client:
        snap = _snapshot(client, world.wt)["header"]
        assert "measurement" in snap, "measurement status missing"
        resp = client.get(snap["measurement"]["report_url"])
        assert resp.status_code == 200, resp.text
        assert resp.headers["content-security-policy"] == "default-src 'self'"
        body = resp.text
        for fragment in (
            "/assets/dashboard.css",
            "Back to Dashboard",
            "booley/wt&#39;s",
            '<article class="card markdown-body">',
            "<h1>Heading One</h1>",
            "<h2>Subheading</h2>",
            '<div class="table-wrap" tabindex="0"><table>',
            "</table></div>",
            "<thead>",
            "<th>Metric</th>",
            "<th>Verdict</th>",
            "<td>42</td>",
            "<ul>",
            f"<code>ghcr.io/example/toolchain@sha256:{digest}</code>",
            "<li>item <code>inline_code</code></li>",
            "<code>/workspace/very/long/nested/measurement/report/summary.md</code>",
            '<pre><code class="language-verilog">',
            "&lt;table&gt;",
            "&lt;script&gt;alert(1)&lt;/script&gt;",
            "&lt;img src=x onerror=alert(1)&gt;",
        ):
            assert fragment in body, fragment
        assert body.count('<div class="table-wrap" tabindex="0"><table>') == 1
        assert "<script>" not in body
        assert 'href="javascript:' not in body
        _assert_markdown_report_css(client.get("/assets/dashboard.css").text)
        # Review report viewer works with flag on, 404 with flag off
        rev_url = snap["review"]["report_url"]
        rev_resp = client.get(rev_url)
        assert rev_resp.status_code == 200
        assert '<article class="card markdown-body">' in rev_resp.text
        assert '<div class="table-wrap" tabindex="0"><table>' in rev_resp.text
        (world.wt / ".booley" / "config" / "booley.toml").unlink()
        assert client.get(rev_url).status_code == 404
        # 400 validation
        for params in (
            {"kind": "measurement", "report": str(wt_md)},
            {"worktree": "relative/path", "kind": "measurement", "report": str(wt_md)},
            {"worktree": str(world.wt), "report": str(wt_md)},
            {"worktree": str(world.wt), "kind": "bogus", "report": str(wt_md)},
            {"worktree": str(world.wt), "kind": "measurement"},
        ):
            bad = client.get("/report", params=params)
            assert bad.status_code == 400 and "error" in bad.json(), params
            if params.get("kind") in (None, "bogus"):
                assert "review" not in bad.json()["error"]
        # 404 scope enforcement without leaking content
        for params in (
            {
                "worktree": str(world.wt.parent / "unknown"),
                "kind": "measurement",
                "report": str(wt_md),
            },
            {"worktree": str(world.wt), "kind": "measurement", "report": str(secret)},
            {"worktree": str(world.wt), "kind": "measurement", "report": "/etc/passwd"},
            {"worktree": str(world.wt), "kind": "measurement", "report": str(other_md)},
            {"worktree": str(world.wt), "kind": "measurement", "report": str(rev_md)},
        ):
            denied = client.get("/report", params=params)
            assert denied.status_code == 404 and "error" in denied.json(), params
            assert "SECRET" not in denied.text


def test_page_renders_header_status_strip_and_hides_when_absent(world, monkeypatch, tmp_path):
    with _client(world, monkeypatch) as client:
        empty_reply = _reply(client, world.other)
        head = _commit_metrics(world.wt, REVIEW_FLAG_TOML)
        _write_measurement(world.booley, world.wt, head, "m1", [("error", 100)], markdown="# M\n")
        _write_review(world.booley, head, "r1", PASS, markdown="# R\n")
        err_reply = _reply(client, world.wt)
        _measure_job(
            world, "m-run", world.wt, pid=7310, session=None, progress={"finished": 1, "total": 2}
        )
        measuring_reply = _reply(client, world.wt)
        js = _page_js(client)

    probe = _run_page(
        js,
        {
            "search": _search(world.wt),
            "hidden": ["worktree-switch", "worktree-stats", "worktree-status"],
            "responses": [
                empty_reply,
                err_reply,
                measuring_reply,
                {"status": 404, "body": {"error": "gone"}},
            ],
            "steps": [{"poll": True}, {"poll": True}, {"poll": True}],
        },
        tmp_path,
    )
    v_empty, v_err, v_meas, v_gone = (view["worktree-status"] for view in probe["views"])
    assert v_empty["hidden"] is True and v_empty["html"] == ""
    assert v_err["hidden"] is False
    assert "pill-destructive" in v_err["html"] and "pill-success" in v_err["html"]
    assert f"latest {head[:7]}: 1 error" in v_err["html"]
    assert f"Reviewed {head[:7]}" in v_err["html"]
    assert html.escape(err_reply["body"]["header"]["measurement"]["report_url"]) in v_err["html"]
    assert v_meas["hidden"] is False and "pill-info" in v_meas["html"]
    assert "measuring 1/2 · 20s" in v_meas["html"]
    assert v_gone["hidden"] is True and v_gone["html"] == ""
    for view in (v_empty, v_err, v_meas, v_gone):
        assert "null" not in view["html"] and "undefined" not in view["html"]


def test_snapshot_omits_status_on_missing_invalid_or_corrupt_inputs(world, monkeypatch, tmp_path):
    with _client(world, monkeypatch) as client:
        assert "measurement" not in _snapshot(client, world.wt)["header"]
        (world.wt / ".booley" / "config" / "metrics.toml").write_bytes(b"[defaults]\n")
        assert "measurement" not in _snapshot(client, world.wt)["header"]
        declaration_only = b'[sim_metrics.ipc]\nbetter = "higher"\n'
        (world.wt / ".booley" / "config" / "metrics.toml").write_bytes(declaration_only)
        assert "measurement" not in _snapshot(client, world.wt)["header"]
        (world.wt / ".booley" / "config" / "metrics.toml").write_bytes(b"[broken\n")
        assert "measurement" not in _snapshot(client, world.wt)["header"]
        head = _commit_metrics(world.wt)
        tree = git(world.wt, "rev-parse", f"{head}^{{tree}}")
        corrupt = world.booley / "common" / "measurements" / tree / "bad.json"
        corrupt.parent.mkdir(parents=True, exist_ok=True)
        corrupt.write_bytes(b"{corrupt")
        assert "measurement" not in _snapshot(client, world.wt)["header"]
        # Running measure Job still surfaces live progress when stored HEAD data is corrupt.
        _measure_job(
            world,
            "m-corrupt",
            world.wt,
            pid=7320,
            session=None,
            progress={"finished": 1, "total": 2},
        )
        measuring = _snapshot(client, world.wt)["header"].get("measurement")
        assert measuring is not None
        assert (measuring["text"], measuring["state"]) == ("measuring 1/2 · 20s", "measuring")

    unborn = tmp_path / "unborn"
    unborn.mkdir()
    git(unborn, "init", "-q", "-b", "main")
    (unborn / ".booley" / "config").mkdir(parents=True, exist_ok=True)
    (unborn / ".booley" / "config" / "metrics.toml").write_bytes(METRICS_TOML)
    from booley.harness.dashboard.measurement import read_measurement_status

    assert read_measurement_status(unborn, (), 0.0, main_booley_dir=unborn / ".booley") is None


def test_dashboard_status_and_jobs_in_linked_worktree(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    head = _commit_metrics(world.wt, REVIEW_FLAG_TOML)
    _write_measurement(world.booley, world.wt, head, "m-pass", [("met", 0)])
    _write_review(world.booley, head, "r-pass", PASS)
    short = head[:7]

    def _check_status(wt: Path) -> None:
        statuses = (stored_measurement_status(wt), read_measurement_status(wt, (), 0.0))
        assert [s.text for s in statuses if s] == [f"Measured {short}"] * 2
        assert (
            rev := read_review_status(wt)
        ) is not None and rev.text == f"Reviewed {short} (discovery Review Run r-pass)"

    _check_status(world.wt)
    (world.booley / "config" / "metrics.toml").write_bytes(METRICS_TOML)
    (world.booley / "config" / "booley.toml").write_bytes(REVIEW_FLAG_TOML)
    no_local, ext = tmp_path / "no-local", tmp_path / "ext-booley"
    git(world.main, "worktree", "add", "-q", "-b", "no-local", str(no_local), head)
    shutil.rmtree(no_local / ".booley")
    ext.mkdir()
    _job(
        world,
        "ext-1",
        no_local,
        session=None,
        report={"ok": True},
        standalone_report_root=ext / "build",
    )
    monkeypatch.setenv("BOOLEY_DIR", str(world.booley))
    _check_status(no_local)
    monkeypatch.setenv("BOOLEY_DIR", str(ext))
    (found,) = worktree_jobs(JobReader(world.booley, proc_root=world.proc), no_local.resolve())
    assert found.report_path is not None and found.report_path.is_relative_to(ext.resolve())
