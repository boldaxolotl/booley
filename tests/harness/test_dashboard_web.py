"""`booley dashboard`: the per-worktree Jobs snapshot as JSON, over real Job records."""

from __future__ import annotations

import html
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import urllib.parse
import urllib.request
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urlparse

import pytest
from starlette.testclient import TestClient

from booley.harness import booley as tlr
from booley.runtime import job_records, job_slots
from booley.runtime.pid import ProcessIdentity
from tests.conftest import symlink_or_skip
from tests.flows.implementation_blocks_support import implementation_report, target_run
from tests.git_support import git
from tests.memory_budget_support import DASHBOARD, fail_budget, pin_budget
from tests.subprocess_budget import run_bounded_child
from tests.t3_cli_fake import write_t3_cli
from tests.time_budget import hang_guard_s, scaled
from tests.uvicorn_support import capture_serving

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")

MIB = 2**20
SCOPE = "pid:[4026531836]"
# 2026-10-08T10:00:20Z
NOW = 1791453620.0
# 8 GiB less a quarter, the no-swap headroom.
BUDGET_BYTES = 6442450944
STARTED = "2026-10-08T10:00:00Z"


@dataclass(frozen=True)
class World:
    main: Path
    other: Path
    wt: Path
    booley: Path
    proc: Path
    cgroup: Path


def _lint_blocks(target: str) -> dict[str, Any]:
    """The ``report_blocks`` of a lint run with three warnings."""
    return {
        "headline": "Lint: 3 warnings · verilator",
        "highlights": [{"label": "Warnings", "value": "3", "tone": "warn"}],
        "sections": [
            {
                "title": "Lint Targets",
                "blocks": [
                    {
                        "headers": ["Target", "Linter", "Warnings", "Errors", "Status"],
                        "rows": [[target, "verilator", "3", "0", "warnings"]],
                        "tones": ["warn"],
                    }
                ],
            }
        ],
    }


def _sim_blocks(target: str) -> dict[str, Any]:
    """The ``report_blocks`` of a passing Simulation run with two Test Runs."""
    return {
        "headline": "2/2 tests passed · grade pass",
        "highlights": [{"label": "Tests", "value": "2/2 passed", "tone": "met"}],
        "sections": [
            {
                "title": "Simulation Targets",
                "blocks": [
                    {
                        "headers": ["Target", "Passed", "Failed", "Total", "Warnings", "Grade"],
                        "rows": [[target, "2", "0", "2", "0", "pass"]],
                        "tones": ["met"],
                    }
                ],
            }
        ],
    }


def _web():
    """Import lazily so a missing module fails inside the test, not at collection."""
    from booley.harness.dashboard import web

    return web


def _registered(world: World) -> set[Path]:
    """The checkouts Git registers for the Project, read as the Dashboard reads them."""
    from booley.harness.dashboard.git_worktrees import worktree_registrations

    return {entry.path.resolve() for entry in worktree_registrations(world.main)}


def _snapshot_module():
    from booley.harness.dashboard import web_snapshot

    return web_snapshot


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> World:
    """A Project with a linked worktree under `.booley/` and one outside the main checkout."""
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    monkeypatch.delenv("BOOLEY_SLOTS_DIR", raising=False)
    main = tmp_path / "repo"
    main.mkdir()
    git(main, "init", "-q", "-b", "main")
    no_excludes = tmp_path / "no-excludes"
    no_excludes.write_bytes(b"")
    git(main, "config", "core.excludesFile", str(no_excludes))
    (main / "base.txt").write_bytes(b"base\n")
    git(main, "add", "base.txt")
    git(main, "commit", "-qm", "base")
    (main / ".booley" / "config").mkdir(parents=True)
    other = main / ".booley" / "common" / "worktrees" / "other"
    git(main, "worktree", "add", "-q", "-b", "booley/other", str(other), "HEAD")
    wt = tmp_path / "wt"
    git(main, "worktree", "add", "-q", "-b", "booley/wt", str(wt), "HEAD")
    (wt / ".booley" / "config").mkdir(parents=True)
    cgroup = tmp_path / "cgroup"
    cgroup.mkdir()
    for name, text in (
        ("memory.current", "1048576\n"),
        ("memory.max", "2097152\n"),
        ("cpu.max", "200000 100000\n"),
        ("cpu.stat", "usage_usec 1000000\n"),
    ):
        (cgroup / name).write_bytes(text.encode())
    return World(main, other, wt, main / ".booley", tmp_path / "proc", cgroup)


def _client(world: World, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    """The app over the world, with a fixed clock and an 8 GiB container.

    Patch `web_snapshot` further after this call and before the first request.
    """
    snapshot = _snapshot_module()
    monkeypatch.setattr(snapshot, "wall_clock", lambda: NOW)
    pin_budget(monkeypatch, BUDGET_BYTES // MIB, importer=DASHBOARD)
    app = _web().create_app(world.main, world.booley, proc_root=world.proc, cgroup=world.cgroup)
    return TestClient(app)


def _live_process(
    world: World, pid: int, *, utime: int = 0, stime: int = 0, rss_kb: int | None = None
) -> dict:
    """A running process in the fake `/proc`, as the identity a Job record carries."""
    directory = world.proc / str(pid)
    (directory / "ns").mkdir(parents=True, exist_ok=True)
    ns_link = directory / "ns/pid"
    if not ns_link.is_symlink():
        symlink_or_skip(ns_link, Path(SCOPE))
    (directory / "stat").write_bytes(
        f"{pid} (job) S {'0 ' * 10}{utime} {stime} {'0 ' * 6}101 0\n".encode()
    )
    if rss_kb is not None:
        (directory / "status").write_bytes(f"Name:\tjob\nVmRSS:\t{rss_kb} kB\n".encode())
        task_dir = directory / "task" / str(pid)
        task_dir.mkdir(parents=True, exist_ok=True)
        (task_dir / "children").write_bytes(b"")
    return ProcessIdentity(pid, SCOPE, 101).to_payload()


def _identity(pid: int) -> dict:
    return ProcessIdentity(pid, SCOPE, 101).to_payload()


def _job(
    world: World,
    run_id: str,
    work_dir: Path | None,
    *,
    endpoint: str = "sim",
    target: str | None = "uart",
    extra_argv: tuple[str, ...] = (),
    session: str | None = "sess1",
    client: str | None = None,
    thread: str | None = None,
    owner: str | None = None,
    read_at: str | None = None,
    status: str = "done",
    exit_code: int | None = 0,
    started: str = STARTED,
    ended: str | None = STARTED,
    pid: int | None = None,
    rss_kb: int | None = None,
    report: dict | None = None,
    standalone_report_root: Path | None = None,
) -> Path:
    """Write one Job record (and its report); return the records root."""
    if session is None:
        from booley.harness.standalone_job import standalone_jobs_dir

        root = standalone_jobs_dir(world.booley)
    else:
        root = world.booley / "common" / "job_logs" / session / ".runtime" / "jobs"
    identity = None if pid is None else _live_process(world, pid, rss_kb=rss_kb)
    running = status == "running"
    argv = ([] if target is None else ["--target", target]) + list(extra_argv)
    job_records.write_record(
        job_records.JobRecord(
            run_id,
            endpoint,
            started,
            60,
            argv=argv,
            pid=pid,
            status=status,
            exit_code=exit_code,
            run_started_at=started if running and pid else None,
            work_dir=None if work_dir is None else str(work_dir),
            owner=owner,
            read_at=read_at,
            client=client,
            thread=thread,
            process_identity=identity,
            ended_at=None if running else ended,
            report_root=(
                None if standalone_report_root is None else str(standalone_report_root.resolve())
            ),
        ),
        root,
    )
    if report is not None:
        parent = (
            root.parent if standalone_report_root is None else standalone_report_root.resolve()
        )
        folder = (
            "flow-reports"
            if endpoint in {"sim", "lint", "synth", "fpga", "mutation"}
            else "mcp-tool-reports"
        )
        path = parent / folder / endpoint / run_id / "report.json"
        path.parent.mkdir(parents=True)
        path.write_bytes(json.dumps({"run_id": run_id, **report}).encode())
    return root


def _slot(world: World, kind: str, seq: int, pid: int, payload: dict) -> None:
    from booley.runtime import admission_db

    slots_root = job_slots.slots_dir(world.booley)
    assert slots_root is not None
    db_path = admission_db.slots_db_path(slots_root)
    memory = payload.get("memory") or _claim(100.0)
    ident = payload.get("owner_identity") or {}
    state = "holding" if kind == "h" else "waiting"
    with admission_db.open_write(db_path) as conn:
        admission_db.ensure_claims_schema(conn, db_path)
        conn.execute(
            "INSERT INTO claims ("
            "lease_id, job_class, state, priority, seq, pid, entry_n, role, argv_json, "
            "created_at, promoted_at, timeout_s, schema_version, execution_id, owner_kind, "
            "lease_state, lease_generation, owner_pid, owner_identity_kind, "
            "owner_identity_scope, owner_start_token, budget_mb, reservation_mb, run_alone, "
            "seats_json, unmeasured, job_json, admitted"
            ") VALUES ("
            "?, ?, ?, 1, ?, ?, ?, ?, '[]', ?, NULL, NULL, ?, ?, ?, 'active', 0, "
            "?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL"
            ")",
            (
                f"lease-{seq}-{pid}",
                job_slots.CLASS_MEMORY,
                state,
                seq,
                pid,
                seq,
                job_slots.ROLE_INTERACTIVE,
                payload.get("created_at", STARTED),
                job_slots.SLOT_SCHEMA_VERSION,
                payload.get("execution_id"),
                payload.get("owner_kind", "process"),
                ident.get("pid"),
                ident.get("identity_kind"),
                ident.get("identity_scope"),
                str(ident["start_token"]) if ident.get("start_token") is not None else None,
                float(memory["budget_mb"]),
                None if memory.get("run_alone") else float(memory.get("reservation_mb", 0.0)),
                1 if memory.get("run_alone") else 0,
                json.dumps(memory.get("seats", {})),
                memory.get("unmeasured"),
                json.dumps(payload["job"]) if "job" in payload else None,
            ),
        )


def _own(pid: int, run_id: str, **extra) -> dict:
    """What Job admission writes for a Job's own claim: its owner and its run ID label."""
    label = job_slots.JobLabel(run_id, "sim", "").to_payload()
    return {"owner_identity": _identity(pid), "job": label, **extra}


def _claim(mib: float, **kw) -> dict:
    return job_slots.MemoryClaim(6144.0, reservation_mb=mib, **kw).to_payload()


def _snapshot(
    client: TestClient, worktree: Path | str, *, results_limit: int | str | None = None
) -> dict:
    params = {"worktree": str(worktree)}
    if results_limit is not None:
        params["results_limit"] = str(results_limit)
    response = client.get("/api/snapshot", params=params)
    assert response.status_code == 200, response.text
    return response.json()


def _targets(rows: list[dict]) -> list[str]:
    return [row["target"] for row in rows]


def _booley(monkeypatch: pytest.MonkeyPatch, project: Path, *argv: str) -> int:
    """`booley -C <project> <argv>` through the CLI entry point, inside a Sandbox."""
    for name, value in (("BOOLEY_CONTAINER", "1"), ("BOOLEY_EGRESS", "unproxied")):
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("PYTHONUTF8", "1")
    monkeypatch.setattr(sys, "argv", ["booley", "-C", str(project), *argv])
    return tlr.main()


_SERVE_SCRIPT = "import sys; from pathlib import Path; from booley.harness.dashboard import web; raise SystemExit(web.serve(Path(sys.argv[1]), 0))"


@pytest.mark.skipif(sys.platform == "win32", reason="stops the child with SIGINT, a POSIX signal")
def test_serve_binds_loopback_before_its_banner(world):
    proc = subprocess.Popen(
        [sys.executable, "-c", _SERVE_SCRIPT, str(world.main)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    guard = threading.Timer(hang_guard_s(), proc.kill)
    guard.start()
    try:
        assert proc.stdout is not None
        banner = proc.stdout.readline()
        match = re.fullmatch(r"Booley Dashboard \(web\): http://127\.0\.0\.1:(\d+)\n", banner)
        assert match, banner
        port = int(match.group(1))
        base = f"http://127.0.0.1:{port}"
        with urllib.request.urlopen(f"{base}/", timeout=hang_guard_s()) as page:
            assert page.status == 200
            assert "html" in page.headers["Content-Type"]
        query = urllib.parse.urlencode({"worktree": str(world.main)})
        with urllib.request.urlopen(
            f"{base}/api/snapshot?{query}", timeout=hang_guard_s()
        ) as snapshot:
            assert snapshot.status == 200
            assert {"header", "now", "results"} <= set(json.load(snapshot))
        proc.send_signal(signal.SIGINT)
        _out, err = proc.communicate(timeout=hang_guard_s())
        assert proc.returncode == 0
        assert "Traceback" not in err
    finally:
        guard.cancel()
        proc.kill()
        proc.wait()
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                stream.close()


def test_held_port_is_a_booley_error_without_banner(world, monkeypatch, capsys):
    served = capture_serving(monkeypatch)
    with socket.socket() as holder:
        holder.bind(("127.0.0.1", 0))
        holder.listen()
        port = holder.getsockname()[1]

        assert _booley(monkeypatch, world.main, "dashboard", "--port", str(port)) == 2

    captured = capsys.readouterr()
    assert captured.out == ""
    assert f"127.0.0.1:{port}" in captured.err
    assert "--port" in captured.err
    assert len(captured.err.splitlines()) == 1
    for noise in ("Errno", "Traceback", "ERROR:"):
        assert noise not in captured.err
    assert served == []


@pytest.mark.parametrize(
    ("port", "code", "shown"),
    [
        (None, 0, ("127.0.0.1", "--port PORT", "default: 8090")),
        *(
            (port, 2, ("port must be a whole number from 1 to 65535",))
            for port in ("0", "65536", "-1", "http")
        ),
    ],
)
def test_dashboard_help_and_port_range(tmp_path, monkeypatch, capsys, port, code, shown):
    words = ("--help",) if port is None else ("--port", port)
    with pytest.raises(SystemExit) as stop:
        _booley(monkeypatch, tmp_path, "dashboard", *words)

    assert stop.value.code == code
    captured = capsys.readouterr()
    text = " ".join((captured.err if code else captured.out).split())
    for fragment in shown:
        assert fragment in text
    assert "--web" not in text


def test_dashboard_serves_the_web_dashboard(world, monkeypatch, capsys):
    served = capture_serving(monkeypatch)
    # The default port belongs to the host; an ephemeral one keeps parallel workers apart.
    monkeypatch.setattr("booley.core.sandbox_layout.DASHBOARD_PORT", 0)

    assert _booley(monkeypatch, world.main, "dashboard") == 0

    assert [address[0] for _app, address in served] == ["127.0.0.1"]
    assert "Booley Dashboard (web): http://127.0.0.1:" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("name", "targets", "branch"),
    [
        ("wt", ["t_wt"], "booley/wt"),
        ("link", ["t_wt"], "booley/wt"),
        ("main", ["t_main", "t_nowhere"], "main"),
        ("detached", [], None),
    ],
)
def test_snapshot_lists_only_the_named_worktrees_jobs(
    world, tmp_path, monkeypatch, name, targets, branch
):
    for target, work_dir in (("t_wt", world.wt), ("t_other", world.other)):
        _job(world, f"run-{target}", work_dir, target=target)
    thread = "codex-thread-9c0d1e2f"
    _job(world, "run-main", world.main, target="t_main", client="codex", thread=thread)
    # Without `work_dir`: an older MCP record (listed under main) and a measure child's (in none).
    _job(world, "run-nowhere", None, target="t_nowhere", ended="2026-10-08T09:00:00Z")
    _job(world, "run-child", None, target="t_child", session=None)
    monkeypatch.setenv("BOOLEY_LOCAL_TIMEZONE", "+02:00")
    worktree = {"wt": world.wt, "main": world.main}.get(name, tmp_path / name)
    if name == "link":
        symlink_or_skip(worktree, world.wt, target_is_directory=True)
    elif name == "detached":
        git(world.main, "worktree", "add", "-q", "--detach", str(worktree), "HEAD")

    with _client(world, monkeypatch) as client:
        body = _snapshot(client, worktree)

    assert _targets(body["results"]["jobs"]) == targets
    if name == "main":
        owner = body["results"]["jobs"][0]["owner"]
        assert owner == "codex \u00b7 started 12:00 \u00b7 08 OCT 2026"
    assert body["now"] == []
    assert body["header"]["worktree"] == str(worktree.resolve())
    assert body["header"]["branch"] == branch
    if name in {"wt", "main"}:
        assert worktree.resolve() in _registered(world)


@pytest.mark.parametrize(
    ("kind", "status"),
    [
        ("missing", 400),
        ("empty", 400),
        ("relative", 400),
        ("unknown", 404),
        ("deleted", 404),
        ("recreated", 404),
        ("foreign", 404),
        ("outside", 404),
        ("unlistable", 503),
    ],
)
def test_unaccepted_worktree_gets_a_json_error_without_jobs(
    world, tmp_path, kind, status, monkeypatch
):
    deleted = tmp_path / "deleted"
    git(world.main, "worktree", "add", "-q", "-b", "booley/deleted", str(deleted), "HEAD")
    outside = tmp_path / "outside"
    outside.mkdir()
    for path in (deleted, outside, tmp_path / "nowhere", world.wt):
        _job(world, f"run-{path.name}", path, target="leak")
    shutil.rmtree(deleted)
    if kind == "unlistable":
        # Git refuses a repository whose HEAD is unreadable, so it cannot list the worktrees.
        (world.main / ".git" / "HEAD").write_bytes(b"garbage\n")
    if kind in {"recreated", "foreign"}:
        deleted.mkdir()
    if kind == "foreign":
        git(deleted, "init", "-q")
    params = {
        "missing": {},
        "empty": {"worktree": ""},
        "relative": {"worktree": "wt"},
        "unknown": {"worktree": str(tmp_path / "nowhere")},
        "deleted": {"worktree": str(deleted)},
        "recreated": {"worktree": str(deleted)},
        "foreign": {"worktree": str(deleted)},
        "outside": {"worktree": str(outside)},
        "unlistable": {"worktree": str(world.wt)},
    }[kind]

    with _client(world, monkeypatch) as client:
        response = client.get("/api/snapshot", params=params)
        # Without a worktree the page asks which one, so it needs the list too.
        page = client.get("/") if kind == "unlistable" else None

    assert response.status_code == status
    assert response.headers["content-type"].startswith("application/json")
    body = response.json()
    assert list(body) == ["error"]
    assert isinstance(body["error"], str)
    if kind == "unlistable":
        assert body["error"].startswith("Git could not list the worktrees: ")
        assert page is not None
        assert page.status_code == 503
        assert page.json() == body
    assert "leak" not in response.text


@pytest.mark.parametrize(("client", "owner"), [("claude", "claude"), (None, "you")])
def test_a_job_without_a_thread_is_owned_by_its_client_or_you(client, owner):
    from types import SimpleNamespace

    from booley.harness.dashboard.web_snapshot import _owner

    record = SimpleNamespace(client=client, thread=None)

    assert _owner(SimpleNamespace(record=record), {}) == owner


@pytest.mark.parametrize(
    "route", ["/api/report", "/report/job"], ids=["api-report", "html-report"]
)
def test_report_route_serves_only_reports_of_the_named_worktree(world, monkeypatch, route):
    _job(world, "run-wt", world.wt, report={"passed": True})
    _job(world, "run-other", world.other, report={"secret": 1})
    (world.wt / "secret.json").write_bytes(b'{"secret": 2}')
    other_report = world.booley / "job_logs/sess1/.runtime/flow-reports/sim/run-other"

    with _client(world, monkeypatch) as client:
        row = _snapshot(client, world.wt)["results"]["jobs"][0]
        url = row["raw_report_url"] if route == "/api/report" else row["report_url"]
        assert url.startswith(f"{route}?")
        served = client.get(url)
        foreign = client.get(
            route, params={"worktree": str(world.wt), "report": str(other_report / "report.json")}
        )
        stray = client.get(
            route, params={"worktree": str(world.wt), "report": str(world.wt / "secret.json")}
        )
        bare = client.get(route, params={"worktree": str(world.wt)})
        missing_wt = client.get(route, params={"report": "x"})
        relative_wt = client.get(route, params={"worktree": "wt", "report": "x"})
        unknown_wt = client.get(
            route, params={"worktree": str(world.main.parent / "nowhere"), "report": "x"}
        )
        elsewhere = client.get(
            url.replace(quote(str(world.wt), safe=""), quote(str(world.main), safe=""))
        )
        (world.main / ".git" / "HEAD").write_bytes(b"garbage\n")
        unlistable = client.get(url)

    assert served.status_code == 200
    if route == "/api/report":
        assert served.json() == {"run_id": "run-wt", "passed": True}
        assert served.headers["content-type"].startswith("application/json")
    else:
        assert served.headers["content-type"].startswith("text/html")
        assert "Back to Dashboard" in served.text
    assert (foreign.status_code, stray.status_code) == (404, 404)
    assert "secret" not in foreign.text + stray.text
    assert (bare.status_code, missing_wt.status_code, relative_wt.status_code) == (400, 400, 400)
    assert (unknown_wt.status_code, elsewhere.status_code, unlistable.status_code) == (
        404,
        404,
        503,
    )


def test_now_lists_running_and_queued_jobs_with_queue_position(world, monkeypatch):
    monkeypatch.setenv("BOOLEY_LOCAL_TIMEZONE", "+02:00")
    (world.wt / "demo.core").write_bytes(
        b"CAPI=2:\nname: demo:ip:top:1.0\ntargets:\n"
        b"  t_run:\n    flow: sim\n    flow_options:\n      tool: verilator\n    toplevel: top\n"
    )
    _queued_world(world)
    _live_process(world, LIVE_PID, rss_kb=2048)
    _job(
        world,
        "run-r",
        world.wt,
        target="t_run",
        extra_argv=("--test", "smoke", "--mode", "fast"),
        status="running",
        pid=LIVE_PID,
        rss_kb=2048,
    )
    _job(
        world,
        "run-auto",
        world.wt,
        target=None,
        status="running",
        started="2026-10-08T10:00:16Z",
        pid=7004,
    )
    _job(
        world,
        "run-s",
        world.wt,
        target="t_spawn",
        status="running",
        started="2026-10-08T10:00:18Z",
    )
    mcp_input = '{"mode":"elab_only","target":"t_mcp","test":["smoke"]}'
    _job(
        world,
        "run-mcp",
        world.wt,
        target=None,
        extra_argv=("python", "-m", "booley.mcp.builtin_call", "sim", "--mcp-input", mcp_input),
        status="running",
        started="2026-10-08T10:00:17Z",
        pid=7005,
    )
    ticks = iter((100.0, 102.0))
    client = _client(world, monkeypatch)
    monkeypatch.setattr(
        _snapshot_module(), "monotonic", lambda: next(ticks)
    )  # boundary: monotonic clock

    with client:
        first = _snapshot(client, world.wt)
        clk = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100
        _live_process(world, LIVE_PID, utime=clk, rss_kb=2048)
        second = _snapshot(client, world.wt)

    assert [(row["target"], row["state"], row["queue_position"]) for row in first["now"]] == [
        ("t_spawn", "spawning", None),
        ("t_mcp", "running", None),
        (None, "running", None),
        ("t_queued", "queued", 1),
        ("t_run", "running", None),
    ]
    by_id = {row["run_id"]: row for row in first["now"]}
    assert by_id["run-q"] == {
        "card_key": by_id["run-q"]["card_key"],
        "run_id": "run-q",
        "handle": "J-SIM?",
        "flow": "sim",
        "target": "t_queued",
        "owner": "you",
        "state": "queued",
        "stage": "",
        "elapsed_s": 5.0,
        "started_at": "2026-10-08T10:00:15Z",
        "started_text": "12:00 · 08 OCT 2026",
        "queue_position": 1,
        "queue_detail": by_id["run-q"]["queue_detail"],
        "eda_tool": None,
        "args": [{"label": "Target", "value": "t_queued"}],
        "resources": None,
    }
    assert by_id["run-q"]["queue_detail"]
    assert not by_id["run-q"]["queue_detail"].startswith("position 1:")
    assert by_id["run-r"]["eda_tool"] == "verilator"
    assert by_id["run-r"]["args"] == [
        {"label": "Target", "value": "t_run"},
        {"label": "Test", "value": "smoke"},
        {"label": "Mode", "value": "fast"},
    ]
    assert by_id["run-r"]["elapsed_s"] == 20.0
    assert by_id["run-r"]["resources"] == {
        "cpu_percent": None,
        "memory_bytes": 2048 * 1024,
        "peak_memory_bytes": 2048 * 1024,
    }
    assert by_id["run-mcp"]["args"] == [
        {"label": "Target", "value": "t_mcp"},
        {"label": "Test", "value": "smoke"},
        {"label": "Mode", "value": "elab_only"},
    ]
    assert by_id["run-auto"]["eda_tool"] == "verilator"
    assert by_id["run-s"]["resources"] is None
    second_run = next(row for row in second["now"] if row["run_id"] == "run-r")
    if hasattr(os, "sysconf"):
        assert second_run["resources"]["cpu_percent"] == pytest.approx(50.0)
    assert first["results"] == {
        "jobs": [],
        "total": 0,
        "passed": 0,
        "failed": 0,
        "truncated": False,
    }


def test_job_report_shows_the_mode_of_a_built_in_mcp_call(world, monkeypatch):
    mcp_input = '{"mode":"elab_only","target":"t_mcp"}'
    _job(
        world,
        "run-mcp",
        world.wt,
        target=None,
        extra_argv=("python", "-m", "booley.mcp.builtin_call", "sim", "--mcp-input", mcp_input),
        report={"flow": "sim"},
    )

    with _client(world, monkeypatch) as client:
        row = _snapshot(client, world.wt)["results"]["jobs"][0]
        page = client.get(row["report_url"])

    assert "<dt>Mode</dt><dd>elab_only</dd>" in page.text


def test_results_are_newest_first_capped_with_counts_and_report_links(world, monkeypatch):
    monkeypatch.setenv("BOOLEY_LOCAL_TIMEZONE", "+02:00")
    standalone_build = world.wt / ".booley" / "build"
    overrides: dict[int, dict] = {
        12: {
            "report": {
                "detail": {},
                "report_blocks": _sim_blocks("t12"),
                "eda_tool": "verilator",
                "resources": {"cpu_user_s": 1.25, "cpu_sys_s": 0.75, "peak_rss_mb": 64.0},
            },
            "extra_argv": ("--test", "smoke", "--mode", "fast"),
            "owner": "agent-1",
            "read_at": "2026-10-08T10:00:42Z",
        },
        13: {"owner": "agent-1"},
        14: {"report": {"resources": {"cpu_user_s": 0, "cpu_sys_s": 0, "peak_rss_mb": 1e308}}},
        15: {"owner": "agent-1", "read_at": "2026-10-08T10:00:10Z"},
        16: {
            "started": "2026-10-08T10:00:16Z",
            "ended": None,
            "owner": "agent-1",
            "read_at": "2026-10-08T10:00:16Z",
        },
    }
    for i in range(52):
        status, code = ("cancelled", 130) if i == 10 else ("done", i % 3)
        kwargs: dict = {
            "ended": f"2026-10-08T10:00:{i:02d}Z",
            "report": None if i == 20 else {"criterion_key": "k", "criterion_met": i % 2 == 0},
        }
        kwargs.update(overrides.get(i, {}))
        _job(world, f"run-{i}", world.wt, target=f"t{i}", status=status, exit_code=code, **kwargs)
    _job(
        world,
        "run-sa",
        world.wt,
        target="sa",
        session=None,
        ended="2026-10-08T10:01:00Z",
        report={"criterion_key": "k", "criterion_met": True},
        standalone_report_root=standalone_build,
    )

    with _client(world, monkeypatch) as client:
        body = _snapshot(client, world.wt)
        first_job = body["results"]["jobs"][0]
        assert isinstance(first_job.get("raw_report_url"), str)
        linked = client.get(first_job["report_url"])
        raw = client.get(first_job["raw_report_url"])
        limits = {
            k: _snapshot(client, world.wt, results_limit=k)["results"]
            for k in (52, "all", 10, "999999999999999999999999999999")
        }

    res = body["results"]
    jobs = res["jobs"]
    assert len(jobs) == 50
    stamps = [row["ended_at"] or row["started_at"] for row in jobs]
    assert stamps == sorted(stamps, reverse=True)
    assert (jobs[0]["target"], jobs[1]["target"], jobs[-1]["target"], jobs[0]["owner"]) == (
        "sa",
        "t51",
        "t3",
        "you",
    )
    assert (res["passed"], res["failed"], res["total"], res["truncated"]) == (19, 33, 53, True)
    by_target = {row["target"]: row for row in jobs}
    assert (jobs[1]["result"], by_target["t10"]["result"]) == ("PASSED", "CANCELLED")
    assert by_target["t12"] == {
        "card_key": by_target["t12"]["card_key"],
        "run_id": "run-12",
        "handle": "J-SIM?",
        "flow": "sim",
        "target": "t12",
        "owner": "you",
        "owner_key": "you",
        "result": "PASSED",
        "headline": "2/2 tests passed · grade pass",
        "exit_code": 0,
        "started_at": STARTED,
        "started_text": "12:00 · 08 OCT 2026",
        "ended_at": "2026-10-08T10:00:12Z",
        "ended_text": "12:00 · 08 OCT 2026",
        "duration_s": 12.0,
        "read_at": "2026-10-08T10:00:42Z",
        "read_text": "12:00 · 08 OCT 2026 · 30s after end",
        "unread": False,
        "eda_tool": "verilator",
        "args": [
            {"label": "Target", "value": "t12"},
            {"label": "Test", "value": "smoke"},
            {"label": "Mode", "value": "fast"},
        ],
        "resources": {"cpu_s": 2.0, "peak_rss_bytes": 64 * MIB},
        "report_url": by_target["t12"]["report_url"],
        "raw_report_url": by_target["t12"]["raw_report_url"],
        "links": [],
        "facts": [
            {
                "label": "t12",
                "value": "Passed: 2 · Failed: 0 · Total: 2 · Warnings: 0 · Grade: pass",
                "semantic": "pass",
            }
        ],
        "metrics": [{"label": "Tests", "value": "2/2 passed", "semantic": "pass"}],
    }
    assert by_target["t12"]["report_url"].startswith("/report/job?")
    assert by_target["t12"]["raw_report_url"].startswith("/api/report?")
    assert (
        by_target["t13"]["result"],
        by_target["t13"]["read_text"],
        by_target["t13"]["unread"],
        by_target["t13"]["facts"],
        by_target["t13"]["metrics"],
    ) == (
        "FAILED",
        "unread",
        True,
        [{"label": "Result", "value": "Summary unavailable", "semantic": "unknown"}],
        [],
    )
    assert (
        by_target["t14"]["resources"],
        by_target["t15"]["read_text"],
        by_target["t16"]["read_text"],
    ) == (None, "12:00 · 08 OCT 2026 · 0s after end", "12:00 · 08 OCT 2026")
    assert (
        by_target["t20"]["report_url"],
        by_target["t20"]["raw_report_url"],
        by_target["t20"]["headline"],
        by_target["t20"]["eda_tool"],
        by_target["t20"]["resources"],
        by_target["t20"]["read_text"],
        by_target["t20"]["unread"],
        by_target["t20"]["facts"],
        by_target["t20"]["metrics"],
    ) == (None, None, None, None, None, None, False, [], [])
    assert all("criterion" not in row for row in jobs)
    assert linked.status_code == 200 and linked.headers["content-type"].startswith("text/html")
    assert "Back to Dashboard" in linked.text
    assert raw.status_code == 200
    assert raw.json() == {"run_id": "run-sa", "criterion_key": "k", "criterion_met": True}
    lim52, lim_all, lim10, lim_huge = limits.values()
    assert (
        len(lim52["jobs"]),
        lim52["jobs"][-1]["target"],
        lim52["truncated"],
        lim52["total"],
        lim52["passed"],
        lim52["failed"],
    ) == (52, "t1", True, 53, 19, 33)
    assert (
        len(lim_all["jobs"]),
        lim_all["jobs"][-1]["target"],
        lim_all["truncated"],
        lim_all["total"],
        lim_all["passed"],
        lim_all["failed"],
    ) == (53, "t0", False, 53, 19, 33)
    assert (
        len(lim10["jobs"]),
        lim10["total"],
        lim10["truncated"],
        len(lim_huge["jobs"]),
        lim_huge["truncated"],
    ) == (10, 53, True, 53, False)


def test_snapshot_rejects_invalid_results_limit(world, monkeypatch):
    _job(world, "run-leak", world.wt, target="leak")
    bad_values = ("", "0", "-1", "abc", "1.5", "+5", " 5 ", "1_0", "ALL", "9" * 5000)

    with _client(world, monkeypatch) as client:
        for value in bad_values:
            response = client.get(
                "/api/snapshot", params={"worktree": str(world.wt), "results_limit": value}
            )
            assert response.status_code == 400, value
            body = response.json()
            assert list(body) == ["error"], value
            assert "leak" not in response.text, value


def _reviewer_report() -> dict[str, Any]:
    """A failed review with one open MAJOR finding, with the blocks the Reviewer stores."""
    from booley.specialists.report_blocks import reviewer_report_blocks

    detail = {
        "review_outcome": "corrective",
        "gate_passed": False,
        "CRITICAL": 0,
        "MAJOR": 1,
        "MINOR": 0,
        "issues": 1,
        "observation_count": 1,
        "contract": {"category": "rtl", "focus": "", "scope": ["a.sv"], "mode": "done"},
        "issue_list": [
            {
                "severity": "MAJOR",
                "status": "current",
                "file": "a.sv",
                "line": 3,
                "summary": "stale read",
            }
        ],
    }
    return {"detail": detail, "report_blocks": reviewer_report_blocks(detail).as_json()}


def test_snapshot_projects_facts_and_metrics_across_flows(world, monkeypatch):
    cov_t = {
        "simulation": "pass",
        "collection": "complete",
        "evaluation": "pass",
        "coverage_metrics": {"line": {"percent": 94.0, "threshold": 80.0, "met": True}},
    }
    cov_r = {"grade": "pass", "observation_counts": {"functional": {"pass": 4, "fail": 0}}}
    synth_run = target_run(
        {"area_kge": 14.5, "wns_ns": -0.3}, passed=False, infra_error="yosys killed (OOM)"
    )
    cases = [
        (
            "r-cov",
            "sim",
            0,
            {"detail": {"coverage": True, "targets": {"top": cov_t}, "records": {"top": cov_r}}},
        ),
        ("r-synth", "synth", 2, implementation_report("synth", {"top": synth_run})),
        ("r-rev", "reviewer", 1, _reviewer_report()),
        ("r-bare", "sim", 0, None),
    ]
    for idx, (run_id, ep, code, rep) in enumerate(cases):
        _job(
            world,
            run_id,
            world.wt,
            endpoint=ep,
            target="top",
            exit_code=code,
            ended=f"2026-10-08T10:00:{idx:02d}Z",
            report=rep,
        )
    from tests.harness.test_dashboard_web_report import _measure_doc

    meas_root = _job(
        world,
        "r-meas",
        world.wt,
        endpoint="measure",
        target=None,
        exit_code=0,
        ended="2026-10-08T10:00:10Z",
    )
    meas_doc = {**_measure_doc(failing=False), "run_id": "r-meas"}
    (meas_root / "r-meas").mkdir(parents=True, exist_ok=True)
    (meas_root / "r-meas" / "report.json").write_bytes(json.dumps(meas_doc).encode())
    (meas_root / "r-meas" / "result.json").write_bytes(
        json.dumps(
            {
                "run_id": "r-meas",
                "endpoint": "measure",
                "exit_code": 0,
                "summary": "99 of 99 enforced met\nRun r-meas: not stored\nMarkdown: .booley/r.md\nJSON: .booley/r.json",
            }
        ).encode()
    )
    for run_id, status, code, payload, sec in (
        (
            "r-meas-res",
            "failed",
            1,
            {
                "run_id": "r-meas-res",
                "endpoint": "measure",
                "exit_code": 1,
                "summary": (
                    "1 unmet of 2 enforced\nRun r-meas-res: failing\n"
                    "core synth area_um2_max: 9 vs <= 5, unmet\nMarkdown: .booley/r.md\nJSON: .booley/r.json"
                ),
            },
            11,
        ),
        (
            "r-meas-cancel",
            "cancelled",
            130,
            {
                "run_id": "r-meas-cancel",
                "endpoint": "measure",
                "exit_code": 130,
                "summary": "0 of 2 enforced met\nRun r-meas-cancel: cancelled",
            },
            12,
        ),
        (
            "r-meas-mismatch",
            "done",
            0,
            {"run_id": "other-run", "summary": "1 of 1 enforced met"},
            13,
        ),
        ("r-meas-blank", "done", 0, {"run_id": "r-meas-blank", "summary": "   \n"}, 14),
    ):
        _job(
            world,
            run_id,
            world.wt,
            endpoint="measure",
            target=None,
            status=status,
            exit_code=code,
            ended=f"2026-10-08T10:00:{sec:02d}Z",
        )
        (meas_root / run_id).mkdir(parents=True, exist_ok=True)
        (meas_root / run_id / "result.json").write_bytes(json.dumps(payload).encode())
    with _client(world, monkeypatch) as client:
        jobs = {row["run_id"]: row for row in _snapshot(client, world.wt)["results"]["jobs"]}
        meas_page = client.get(jobs["r-meas"]["report_url"])
    assert jobs["r-cov"]["metrics"] == [
        {"label": "Coverage line", "value": "94% (min 80%, met)", "semantic": "pass"},
        {"label": "Tests", "value": "4/4 passed", "semantic": "pass"},
    ]
    assert any(f["label"].strip() == "Coverage line" for f in jobs["r-cov"]["facts"])
    assert jobs["r-synth"]["metrics"] == [
        {"label": "Area", "value": "14.5", "semantic": ""},
        {"label": "WNS", "value": "-0.3", "semantic": ""},
        {"label": "Infra error", "value": "yosys killed (OOM)", "semantic": "fail"},
    ]
    assert {
        "label": "top",
        "value": "Reason: yosys killed (OOM) · Kind: infra error",
        "semantic": "fail",
    } in jobs["r-synth"]["facts"]
    assert jobs["r-rev"]["metrics"] == [
        {"label": "Verdict", "value": "corrective", "semantic": "fail"},
        {"label": "Gate", "value": "failed", "semantic": "fail"},
        {"label": "Major", "value": "1", "semantic": "warn"},
    ]
    assert jobs["r-bare"]["facts"] == [] and jobs["r-bare"]["metrics"] == []
    assert jobs["r-meas"]["result"] == "PASSED"
    assert jobs["r-meas"]["headline"] == "2 of 2 enforced met · measured"
    assert jobs["r-meas"]["facts"] == [
        {"label": "Verdict", "value": "2 of 2 enforced met", "semantic": "pass"},
        {"label": "State", "value": "measured", "semantic": "pass"},
    ]
    assert jobs["r-meas"]["metrics"] == jobs["r-meas"]["facts"]
    assert (
        meas_page.status_code == 200
        and "ACCEPTED" in meas_page.text
        and "<h2>Metrics</h2>" in meas_page.text
    )
    assert jobs["r-meas-res"]["result"] == "FAILED"
    assert jobs["r-meas-res"]["headline"] == "1 unmet of 2 enforced · failing"
    assert jobs["r-meas-res"]["facts"] == [
        {"label": "Verdict", "value": "1 unmet of 2 enforced", "semantic": "fail"},
        {"label": "State", "value": "failing", "semantic": "fail"},
        {
            "label": "  Failed",
            "value": "core synth area_um2_max: 9 vs <= 5, unmet",
            "semantic": "fail",
        },
    ]
    assert jobs["r-meas-res"]["metrics"] == [
        {"label": "Verdict", "value": "1 unmet of 2 enforced", "semantic": "fail"},
        {"label": "State", "value": "failing", "semantic": "fail"},
        {
            "label": "Failed",
            "value": "core synth area_um2_max: 9 vs <= 5, unmet",
            "semantic": "fail",
        },
    ]
    assert (
        jobs["r-meas-res"]["report_url"] is None and jobs["r-meas-res"]["raw_report_url"] is None
    )
    assert jobs["r-meas-cancel"]["result"] == "CANCELLED"
    assert jobs["r-meas-cancel"]["headline"] is None
    assert jobs["r-meas-cancel"]["facts"] == []
    assert jobs["r-meas-cancel"]["report_url"] is None
    for bad_id in ("r-meas-mismatch", "r-meas-blank"):
        assert jobs[bad_id]["headline"] is None
        assert jobs[bad_id]["facts"] == []
        assert jobs[bad_id]["report_url"] is None


@pytest.mark.parametrize("t3", ["available", "stalled", "unavailable"])
def test_job_owner_is_the_thread_title_or_a_fallback(world, monkeypatch, tmp_path, t3):
    monkeypatch.setenv("BOOLEY_LOCAL_TIMEZONE", "+02:00")
    for run_id, client, thread, session in (
        ("claude", "claude", "t3-claude-thread-1a2b3c4d", "sess2"),
        ("gone", "claude", "t3-gone-thread-5e6f7a8b", "sess2"),
        ("codex", "codex", "codex-thread-9c0d1e2f", "sess3"),
        ("old", None, None, "sess1"),
    ):
        _job(world, run_id, world.wt, target=run_id, session=session, client=client, thread=thread)

    from booley.harness.dashboard import thread_titles

    if t3 != "unavailable" and sys.platform == "win32":
        pytest.skip("the t3 fake is a POSIX script")
    cli, log = write_t3_cli(
        tmp_path,
        {"t3-claude-thread-1a2b3c4d": "Fix the UART"},
        delay_s=hang_guard_s() if t3 == "stalled" else 0,
    )
    monkeypatch.setenv(
        "T3CODE_CLI_PATH", str(tmp_path / "missing" if t3 == "unavailable" else cli)
    )
    # A stall must outlast the budget; a working lookup keeps the real one, scaled for slow hosts.
    budget = scaled(0.5 if t3 == "stalled" else thread_titles._LOOKUP_BUDGET_S)
    monkeypatch.setattr(thread_titles, "_LOOKUP_BUDGET_S", budget)

    with _client(world, monkeypatch) as client:
        owners = [
            {row["target"]: row["owner"] for row in _snapshot(client, world.wt)["results"]["jobs"]}
            for _ in range(2)
        ]

    titled = "Fix the UART" if t3 == "available" else "claude · 1a2b3c4d"
    assert owners == 2 * [
        {
            "claude": titled,
            "gone": "claude · 5e6f7a8b",
            "codex": "codex · started 12:00 · 08 OCT 2026",
            "old": "you",
        }
    ]
    # One call per Claude thread over both snapshots (cached; none for Codex), or a single
    # call before T3 Code is given up on.
    calls = len(log.read_text().split()) if log.exists() else 0
    assert calls == {"available": 2, "stalled": 1, "unavailable": 0}[t3]


@pytest.mark.skipif(sys.platform == "win32", reason="the t3 fake is a POSIX script")
def test_threads_a_snapshot_has_no_time_for_are_titled_by_a_later_one(
    world, monkeypatch, tmp_path
):
    from booley.harness.dashboard import thread_titles

    titles = {f"t3-thread-{n}": f"Title {n}" for n in range(3)}
    for n, thread in enumerate(titles):
        _job(world, f"run{n}", world.wt, target=f"run{n}", client="claude", thread=thread)
    cli, log = write_t3_cli(tmp_path, titles)
    monkeypatch.setenv("T3CODE_CLI_PATH", str(cli))
    budget = scaled(1.2)
    monkeypatch.setattr(thread_titles, "_LOOKUP_BUDGET_S", budget)
    # Each lookup costs a third of the budget on a clock the test moves itself, so a slow host
    # cannot change how many threads one snapshot has time for.
    now = [0.0]
    lookup = thread_titles.run_captured_bounded

    def slow_lookup(*args, **kwargs):
        now[0] += budget / 3
        return lookup(*args, **kwargs)

    monkeypatch.setattr(thread_titles, "monotonic", lambda: now[0])
    monkeypatch.setattr(thread_titles, "run_captured_bounded", slow_lookup)

    with _client(world, monkeypatch) as client:
        rounds = [
            {row["target"]: row["owner"] for row in _snapshot(client, world.wt)["results"]["jobs"]}
            for _ in range(3)
        ]

    # The first snapshot runs out of time for the third thread, which a slow T3 Code must not
    # read as a stalled one: the next snapshots title it, each thread looked up once.
    assert rounds[0] != rounds[-1]
    assert rounds[-1] == {f"run{n}": f"Title {n}" for n in range(3)}
    assert len(log.read_text().split()) == 3


def test_unfinished_jobs_of_old_sessions_are_listed_and_counted(world, monkeypatch):
    for index in range(65):
        (world.booley / "common" / "job_logs" / f"new{index}" / ".runtime" / "jobs").mkdir(
            parents=True
        )
    _queued_world(world)
    _job(world, "run-s", world.wt, target="t_spawn", status="running")
    _job(world, "run-sa", world.wt, target="t_sa", session=None, status="running", pid=7003)
    # The roots holding the unfinished Jobs are the oldest of all 66.
    for root in (world.booley / "common" / "job_logs").glob("*/.runtime/jobs"):
        old = root.parent.parent.name in {"sess1", "standalone"}
        stamp = 1_000 if old else 2_000_000_000
        os.utime(root, (stamp, stamp))

    with _client(world, monkeypatch) as client:
        body = _snapshot(client, world.wt)

    assert sorted((row["target"], row["state"]) for row in body["now"]) == [
        ("t_queued", "queued"),
        ("t_run", "running"),
        ("t_sa", "running"),
        ("t_spawn", "spawning"),
    ]
    admission = body["header"]["admission"]
    assert (admission["running_jobs"], admission["queued_jobs"]) == (2, 1)


def test_cli_jobs_waiting_for_memory_are_queued_and_counted(world, monkeypatch):
    # `booley session enter` exports the execution ID, so a CLI Job's own claim is execution-owned.
    execution = {"owner_kind": "execution", "execution_id": "b2" * 16}
    for run_id, pid in (("run-h", 7030), ("run-w1", 7031), ("run-w2", 7032), ("run-rec", 7033)):
        _job(world, run_id, world.wt, target=run_id, session=None, status="running", pid=pid)
    _slot(world, "h", 1, 7030, _own(7030, "run-h", **execution, memory=_claim(200.0)))
    _slot(world, "h", 2, 7033, _own(7033, "run-rec", **execution, memory=_claim(100.0)))
    _slot(world, "w", 3, 7031, _own(7031, "run-w1", **execution, memory=_claim(6000.0)))
    _slot(world, "w", 4, 7032, _own(7032, "run-w2", **execution, memory=_claim(6000.0)))
    # A Simulation Record lane of run-rec: unlabelled, another execution, never the Job's state.
    lane = {"owner_identity": _identity(7033), "owner_kind": "execution"}
    _slot(world, "w", 5, 7033, {**lane, "execution_id": "c3" * 16, "memory": _claim(6000.0)})

    with _client(world, monkeypatch) as client:
        body = _snapshot(client, world.wt)

    states = {row["target"]: (row["state"], row["queue_position"]) for row in body["now"]}
    assert states == {
        "run-h": ("running", None),
        "run-rec": ("running", None),
        "run-w1": ("queued", 1),
        "run-w2": ("queued", 2),
    }
    admission = body["header"]["admission"]
    assert (admission["running_jobs"], admission["queued_jobs"]) == (2, 2)


def test_header_carries_resources_budget_and_jobs_counted_once(world, monkeypatch):
    ticks = iter((100.0, 110.0))
    # One Job holding its own claim and two work-item claims.
    _job(world, "run-a", world.wt, status="running", pid=7010)
    for seq, mib, is_own in ((1, 100.0, True), (2, 200.0, False), (3, 300.0, False)):
        _slot(
            world,
            "h",
            seq,
            7010,
            (
                _own(7010, "run-a", memory=_claim(mib))
                if is_own
                else {"owner_identity": _identity(7010), "memory": _claim(mib)}
            ),
        )
    # A running Job whose child-lane claim waits is still running.
    _job(world, "run-c", world.main, status="running", pid=7011)
    _slot(
        world,
        "w",
        4,
        7011,
        {"owner_identity": _identity(7011), "owner_kind": "execution", "memory": _claim(50.0)},
    )
    # A queued Job counts as queued, not reserved.
    _job(world, "run-b", world.other, status="running", pid=7012)
    _slot(world, "w", 5, 7012, _own(7012, "run-b", memory=_claim(400.0)))
    # A stale holder of a dead owner reserves nothing.
    _slot(world, "h", 6, 7013, {"owner_identity": _identity(7013), "memory": _claim(1000.0)})
    from booley.runtime import admission_db

    db_path = admission_db.admission_db_path(world.booley)
    with admission_db.open_read(db_path) as conn:
        before = conn.execute("SELECT lease_id FROM claims ORDER BY lease_id").fetchall()
    client = _client(world, monkeypatch)
    monkeypatch.setattr(_snapshot_module(), "monotonic", lambda: next(ticks))

    with client:
        first = _snapshot(client, world.wt)["header"]
        # 2 s of CPU in the 10 s between the readings, on 2 CPUs.
        (world.cgroup / "cpu.stat").write_bytes(b"usage_usec 3000000\n")
        second = _snapshot(client, world.wt)["header"]

    assert first["resources"]["cpu_percent"] is None
    assert first["resources"]["memory_bytes"] == 1048576
    assert first["resources"]["memory_limit_bytes"] == 2097152
    assert isinstance(first["resources"]["disk_free_bytes"], int)
    assert first["admission"] == {
        "memory_budget_bytes": BUDGET_BYTES,
        "memory_budget_unavailable": None,
        "reserved_bytes": 600 * MIB,
        "running_alone": False,
        "running_jobs": 2,
        "queued_jobs": 1,
    }
    assert second["resources"]["cpu_percent"] == pytest.approx(10.0)
    with admission_db.open_read(db_path) as conn:
        after = conn.execute("SELECT lease_id FROM claims ORDER BY lease_id").fetchall()
    assert after == before


def test_run_alone_holder_is_reported_not_summed(world, monkeypatch):
    _job(world, "run-a", world.wt, status="running", pid=7020)
    alone = job_slots.MemoryClaim(6144.0, run_alone=True).to_payload()
    _slot(world, "h", 1, 7020, _own(7020, "run-a", memory=alone))

    with _client(world, monkeypatch) as client:
        admission = _snapshot(client, world.wt)["header"]["admission"]

    assert (admission["running_alone"], admission["reserved_bytes"]) == (True, 0)
    assert admission["running_jobs"] == 1


def test_budget_shows_without_jobs_and_unavailable_budget_is_marked(world, monkeypatch):
    with _client(world, monkeypatch) as client:
        empty = _snapshot(client, world.wt)["header"]["admission"]
        fail_budget(monkeypatch, importer=DASHBOARD)
        marked = _snapshot(client, world.wt)["header"]["admission"]

    assert empty == {
        "memory_budget_bytes": BUDGET_BYTES,
        "memory_budget_unavailable": None,
        "reserved_bytes": 0,
        "running_alone": False,
        "running_jobs": 0,
        "queued_jobs": 0,
    }
    assert marked["memory_budget_bytes"] is None
    assert marked["memory_budget_unavailable"] == "MemTotal unreadable"


PROBE = Path(__file__).with_name("dashboard_page_probe.cjs")
LIVE_PID = 7001


class _References(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.urls: list[str] = []
        self.hidden: list[str] = []

    def handle_starttag(self, tag, attrs):
        self.urls.extend(value for name, value in attrs if name in {"src", "href"} and value)
        if ("hidden", None) in attrs:
            self.hidden.extend(value for name, value in attrs if name == "id" and value)


def _page_js(client: TestClient) -> str:
    response = client.get("/assets/dashboard.js")
    assert response.status_code == 200
    return response.text


def _reply(
    client: TestClient, worktree: Path | str, *, results_limit: int | str | None = None
) -> dict:
    """What the page's `fetch` would get: the status and JSON body of one snapshot request."""
    params = {"worktree": str(worktree)}
    if results_limit is not None:
        params["results_limit"] = str(results_limit)
    response = client.get("/api/snapshot", params=params)
    return {"status": response.status_code, "body": response.json()}


def _run_page(js: str, scenario: dict, tmp_path: Path) -> dict:
    """Run the served page script in Node's `vm` against the scripted responses."""
    node = shutil.which("node")
    if node is None:
        if os.environ.get("CI"):
            pytest.fail("CI must run the Dashboard page probe: install Node.js")
        pytest.skip("Node.js is required for the Dashboard page probe")
    tmp_path.mkdir(parents=True, exist_ok=True)
    script = tmp_path / "dashboard.js"
    script.write_bytes(js.encode())
    scenario_file = tmp_path / "scenario.json"
    scenario_file.write_bytes(json.dumps(scenario).encode())
    done = run_bounded_child([node, str(PROBE), str(script), str(scenario_file)])
    assert done.returncode == 0, done.stdout + done.stderr
    return json.loads(done.stdout)


def _search(worktree: Path | str) -> str:
    return "?worktree=" + quote(str(worktree), safe="")


def _queued_world(world: World) -> None:
    """One running and one queued Job of `world.wt`."""
    _job(world, "run-r", world.wt, target="t_run", status="running", pid=LIVE_PID)
    _job(
        world,
        "run-q",
        world.wt,
        target="t_queued",
        status="running",
        started="2026-10-08T10:00:15Z",
        pid=7002,
    )
    for seq, pid, mib in ((1, 7101, 200.0), (2, 7102, 500.0)):
        _slot(world, "h", seq, pid, {"memory": _claim(mib)})
    _slot(world, "w", 3, 7002, _own(7002, "run-q", memory=_claim(400.0)))


def test_page_and_its_assets_are_served_from_this_server(world, monkeypatch):
    with _client(world, monkeypatch) as client:
        page = client.get("/", params={"worktree": str(world.wt)})
        references = _References()
        references.feed(page.text)
        assets = {url: client.get(url) for url in references.urls}
        waveform_css = client.get("/assets/waveform.css")

    assert page.status_code == 200
    assert page.headers["content-type"].startswith("text/html")
    assert page.headers["content-security-policy"] == "default-src 'self'"
    assert references.urls == [
        "/assets/dashboard.css",
        "/assets/theme.js",
        "/assets/dashboard.js",
        "/assets/run.js",
        "/",
    ]
    for url, response in assets.items():
        assert response.status_code == 200, url
        assert "http://" not in response.text
        assert "https://" not in response.text
    assert assets["/assets/dashboard.css"].headers["content-type"].startswith("text/css")
    assert "javascript" in assets["/assets/theme.js"].headers["content-type"]
    assert "javascript" in assets["/assets/dashboard.js"].headers["content-type"]
    assert "javascript" in assets["/assets/run.js"].headers["content-type"]
    css = assets["/assets/dashboard.css"].text
    assert "url(" not in css
    assert "@import" not in css
    # ADR 0093: match T3 Code's default dark and light theme palette, dark by default.
    assert "prefers-color-scheme" not in css
    assert "color-scheme: dark;" in css
    assert ':root[data-theme="light"]' in css
    for color in ("#fcfcfc", "#0a0a0a", "#1b4ed8", "#346bf1"):
        assert color in css, color
    assert "prefers-color-scheme" not in waveform_css.text
    assert ':root[data-theme="light"]' in waveform_css.text
    assert "color: var(--muted);" not in waveform_css.text
    assert "color: var(--muted-foreground)" in waveform_css.text


def test_page_without_a_worktree_offers_the_main_checkout_and_t3_worktrees(
    world, monkeypatch, tmp_path
):
    t3 = world.booley / "t3-worktrees" / "work" / "t3-1a2b3c4d"
    gone = world.booley / "t3-worktrees" / "work" / "gone"

    with _client(world, monkeypatch) as client:
        alone = client.get("/", follow_redirects=False)
        assert alone.status_code == 307
        (target,) = parse_qs(urlparse(alone.headers["location"]).query)["worktree"]
        assert Path(target) == world.main.resolve()
        alone_snap = _reply(client, world.main)
        js = _page_js(client)
        probe_one = _run_page(
            js,
            {
                "search": _search(world.main),
                "hidden": ["worktree-switch", "worktree-stats"],
                "responses": [alone_snap],
                "steps": [],
            },
            tmp_path / "one",
        )
        git(world.main, "worktree", "add", "-q", "-b", "t3code/a&'b", str(t3), "HEAD")
        git(world.main, "worktree", "add", "-q", "--detach", str(gone), "HEAD")
        gone_picker = client.get("/", params={"worktree": ""}).text
        shutil.rmtree(gone)
        picker = client.get("/", follow_redirects=False)
        references = _References()
        references.feed(picker.text)
        links = {
            Path(parse_qs(urlparse(url).query)["worktree"][0]): url
            for url in references.urls
            if url.startswith("/?")
        }
        assert set(links) == {world.main.resolve(), t3.resolve()}
        picked = client.get(links[t3.resolve()])
        snapshot = client.get("/api/snapshot" + links[t3.resolve()].removeprefix("/"))
        probe_two = _run_page(
            js,
            {
                "search": _search(t3.resolve()),
                "hidden": ["worktree-switch", "worktree-stats"],
                "responses": [{"status": 200, "body": snapshot.json()}],
                "steps": [],
            },
            tmp_path / "two",
        )

    assert alone_snap["body"]["header"]["worktree_count"] == 1
    assert probe_one["views"][0]["worktree-switch"]["hidden"] is True
    assert picker.status_code == 200
    assert picker.headers["content-security-policy"] == "default-src 'self'"
    assert "Which worktree?" in picker.text and "t3code/a&amp;&#39;b" in picker.text
    assert "picker-card" in picker.text and "Main checkout" in picker.text
    assert "<ul>" not in picker.text
    assert "detached HEAD" in gone_picker
    assert (picked.status_code, snapshot.status_code) == (200, 200)
    assert 'id="worktree-switch"' in picked.text and 'href="/"' in picked.text
    assert snapshot.json()["header"]["branch"] == "t3code/a&'b"
    assert snapshot.json()["header"]["worktree_count"] == 2
    assert probe_two["views"][0]["worktree-switch"]["hidden"] is False


def test_inaccessible_sibling_worktree_does_not_break_main_snapshot(world, monkeypatch):
    t3 = world.booley / "t3-worktrees" / "work" / "t3-locked"
    git(world.main, "worktree", "add", "-q", "-b", "t3code/locked", str(t3), "HEAD")
    real_is_dir = Path.is_dir

    def guarded_is_dir(self: Path) -> bool:
        if self.name == "t3-locked":
            raise PermissionError(f"cannot stat {self}")
        return real_is_dir(self)

    monkeypatch.setattr(Path, "is_dir", guarded_is_dir)
    with _client(world, monkeypatch) as client:
        response = client.get("/api/snapshot", params={"worktree": str(world.main)})

    assert response.status_code == 200
    assert response.json()["header"]["worktree_count"] == 1


def test_page_renders_the_snapshot_with_results_collapsed_and_polls(world, monkeypatch, tmp_path):
    _queued_world(world)
    _slot(
        world,
        "h",
        4,
        7103,
        {
            "memory": _claim(300.0),
            "job": job_slots.JobLabel("blocker", "sim", "x" * 450).to_payload(),
        },
    )
    _job(
        world,
        "run-p",
        world.wt,
        target="t_pass",
        report={
            "criterion_key": "k",
            "criterion_met": True,
            "detail": {},
            "report_blocks": _sim_blocks("t_pass"),
        },
    )
    _job(world, "run-f", world.wt, target="<b>x</b>", exit_code=1)
    _job(world, "run-e", world.wt, target="t_err", exit_code=2)
    _job(world, "run-bare", world.wt, target=None, ended=None)
    _job(world, "run-leak", world.other, target="leak")

    with _client(world, monkeypatch) as client:
        first = _reply(client, world.wt)
        _job(world, "run-new", world.wt, target="t_new", ended="2026-10-08T10:00:10Z")
        second = _reply(client, world.wt)
        probe = _run_page(
            _page_js(client), {"search": _search(world.wt), "responses": [first, second]}, tmp_path
        )

    assert len(probe["fetches"]) == 2
    for fetch in probe["fetches"]:
        url = urlparse(fetch["url"])
        assert url.path == "/api/snapshot"
        assert parse_qs(url.query) == {"worktree": [str(world.wt)]}
    assert probe["delays"] == [3000, 3000]
    one, two = probe["renders"]
    report_url = next(j for j in first["body"]["results"]["jobs"] if j["report_url"])["report_url"]
    assert report_url.startswith("/report/job?")
    for text in (
        str(world.wt),
        f'title="{html.escape(str(world.wt))}"',
        "wt-path mono",
        "booley/wt",
        "6.0 GiB",
        "position 1",
        "queue-detail",
        "…</span>",
        '<div class="card-headline">2/2 tests passed · grade pass</div>',
        '<div class="card-metrics"><span class="metric-chip sem-pass"><span class="metric-label">Tests</span><span class="metric-value mono">2/2 passed</span></span></div>',
        '<dl class="job-facts-grid">',
        '<details id="results-section">',
        "pill-info",
        "pill-warning",
        "pill-success",
        "pill-destructive",
        "mono handle",
        "mono target",
        "(4)",
        "2 passed",
        "2 failed",
        f'href="{html.escape(report_url)}"',
        "&lt;b&gt;x&lt;/b&gt;",
    ):
        assert text in one, text
    assert "<b>x</b>" not in one
    for bad in ("null", "undefined", "NaN", "1970"):
        assert bad not in one, bad
    bare_key = next(
        j["card_key"] for j in first["body"]["results"]["jobs"] if j["run_id"] == "run-bare"
    )
    bare_card = next(
        card for card in one.split("<article ") if f'data-card-key="{bare_key}"' in card
    )
    for absent in (
        "EDA tool",
        "Read",
        "CPU time",
        "Peak memory",
        "card-metrics",
        "job-facts-grid",
    ):
        assert absent not in bare_card, absent
    assert "leak" not in one
    assert "k · met" not in one
    assert "t_new" not in one
    assert one.count(' failed"') == 2
    assert "t_new" in two


def test_job_card_details_expand_and_survive_polling(world, monkeypatch, tmp_path):
    monkeypatch.setenv("BOOLEY_LOCAL_TIMEZONE", "+00:00")
    _queued_world(world)
    _job(world, "run-r", world.wt, target="t_run", status="running", pid=LIVE_PID, rss_kb=4096)
    _job(
        world,
        "run-r",
        world.wt,
        target="t_run_other",
        session="sess2",
        status="running",
        started="2026-10-08T10:00:05Z",
    )
    cov_d = {
        "coverage": True,
        "targets": {
            "t_pass": {
                "simulation": "pass",
                "collection": "complete",
                "evaluation": "pass",
                "coverage_metrics": {"line": {"percent": 91.5, "threshold": 80.0, "met": True}},
            }
        },
        "records": {},
    }
    _job(
        world,
        "run-p",
        world.wt,
        target="t_pass",
        extra_argv=("--test", "smoke"),
        owner="agent-1",
        read_at="2026-10-08T10:00:30Z",
        ended="2026-10-08T10:00:10Z",
        exit_code=0,
        report={
            "eda_tool": "verilator",
            "resources": {"cpu_user_s": 1.0, "cpu_sys_s": 0.5, "peak_rss_mb": 32.0},
            "detail": cov_d,
        },
    )
    synth_run = target_run({"area_kge": 10.5}, passed=False, infra_error='<script>&"x"')
    _job(
        world,
        "run-synth-fail",
        world.wt,
        endpoint="synth",
        target="t_fail",
        ended="2026-10-08T10:00:12Z",
        exit_code=2,
        report=implementation_report("synth", {"t_fail": synth_run}),
    )
    _job(
        world,
        "run-lint-warn",
        world.wt,
        endpoint="lint",
        target="t_warn",
        ended="2026-10-08T10:00:14Z",
        exit_code=0,
        report={
            "detail": {"total_warnings": 3, "eda_tools": {"t_warn": "verilator"}},
            "report_blocks": _lint_blocks("t_warn"),
        },
    )
    with _client(world, monkeypatch) as client:
        first = _reply(client, world.wt)
        _live_process(world, LIVE_PID, rss_kb=8192)
        _job(world, "run-new", world.wt, target="t_new", ended="2026-10-08T10:00:25Z")
        second = _reply(client, world.wt)
        third = _reply(client, world.wt)
        js = _page_js(client)

    # Inject edge-case malformed metric/fact items on run-new to verify allowlist & escaping.
    for row in second["body"]["results"]["jobs"]:
        if row["run_id"] == "run-new":
            row["metrics"] = [
                {"label": "Bad", "value": None, "semantic": "fail"},
                {"label": "<b>Tag</b>", "value": "1", "semantic": 'evil" onclick="x'},
            ]
            row["facts"] = [{"label": "   ", "value": "x", "semantic": "pass"}]

    live_by_target = {row["target"]: row["card_key"] for row in first["body"]["now"]}
    res_by_target = {row["target"]: row["card_key"] for row in second["body"]["results"]["jobs"]}
    key_r, key_other = live_by_target["t_run"], live_by_target["t_run_other"]
    key_p, key_new = res_by_target["t_pass"], res_by_target["t_new"]
    assert key_r != key_other

    probe = _run_page(
        js,
        {
            "search": _search(world.wt),
            "responses": [first, second, third],
            "steps": [
                {"toggle": "live", "target": {"dataset": {"cardKey": key_r}, "open": True}},
                {
                    "toggle": "results-list",
                    "target": {"dataset": {"cardKey": key_p}, "open": True},
                },
                {"poll": True},
                {"toggle": "live", "target": {"dataset": {"cardKey": key_r}, "open": False}},
                {"poll": True},
            ],
        },
        tmp_path,
    )
    initial_live, initial_res = (
        probe["views"][0]["live"]["html"],
        probe["views"][0]["results"]["html"],
    )
    assert (
        "live-res" in initial_live
        and "4.0 MiB" in initial_live
        and f'<details class="job-details" data-card-key="{key_r}">' in initial_live
        and f'<details class="job-details" data-card-key="{key_other}">' in initial_live
        and f'<details class="job-details" data-card-key="{key_p}">' in initial_res
    )
    for text in (
        "Exit code",
        ">0<",
        "verilator",
        "Test: smoke",
        "20s after end",
        "32.0 MiB",
        "metric-chip sem-pass",
        "metric-chip sem-fail",
        "metric-chip sem-warn",
        "Infra error",
        "&lt;script&gt;&amp;&quot;x&quot;",
        "job-facts-grid",
        "fact-indent sem-pass",
    ):
        assert text in initial_res, text
    before_details = next(
        card
        for card in initial_res.split("<article ")
        if f'data-card-key="{res_by_target["t_fail"]}"' in card
    ).split("<details ")[0]
    assert (
        "<script>" not in initial_res
        and "card-metrics" in before_details
        and "Infra error" in before_details
    )
    p1_live, p1_res = probe["views"][3]["live"]["html"], probe["views"][3]["results"]["html"]
    new_card = next(
        card for card in p1_res.split("<article ") if f'data-card-key="{key_new}"' in card
    )
    assert (
        f'<details class="job-details" data-card-key="{key_r}" open>' in p1_live
        and f'<details class="job-details" data-card-key="{key_other}">' in p1_live
        and f'<details class="job-details" data-card-key="{key_p}" open>' in p1_res
        and f'<details class="job-details" data-card-key="{key_new}">' in p1_res
        and 'onclick="x' not in p1_res
        and "&lt;b&gt;Tag&lt;/b&gt;" in p1_res
        and "Bad" not in new_card
        and "job-facts-grid" not in new_card
        and all(bad not in p1_res for bad in ("null", "undefined", "NaN"))
        and f'<details class="job-details" data-card-key="{key_r}">'
        in probe["views"][5]["live"]["html"]
    )


def test_a_rows_times_are_in_the_users_timezone_whatever_the_browsers(
    world, monkeypatch, tmp_path
):
    monkeypatch.setenv("BOOLEY_LOCAL_TIMEZONE", "+00:00")  # UTC without a zone database
    monkeypatch.setenv("TZ", "America/Los_Angeles")  # the page's browser, as in the Sandbox
    ended = "2026-10-08T10:00:02Z"
    codex = {"client": "codex", "thread": "codex-thread-1"}
    _job(world, "run-c", world.wt, target="t_codex", ended=ended, **codex)
    _job(world, "run-open", world.wt, target="t_open", ended=None)

    with _client(world, monkeypatch) as client:
        reply = _reply(client, world.wt)
        scenario = {"search": _search(world.wt), "responses": [reply]}
        probe = _run_page(_page_js(client), scenario, tmp_path)

    render = probe["renders"][0]
    row = (
        r'result">PASSED</span>.*?<span class="owner">[^<]*started ([^<]+)</span>'
        r'<span class="ended">([^<]+)</span>'
    )
    assert re.findall(row, render, re.S) == [("10:00 · 08 OCT 2026", "10:00 · 08 OCT 2026")]
    assert "null" not in render
    rows = {row["target"]: row for row in reply["body"]["results"]["jobs"]}
    assert (rows["t_codex"]["ended_at"], rows["t_codex"]["ended_text"]) == (
        ended,
        "10:00 · 08 OCT 2026",
    )
    assert (rows["t_open"]["ended_at"], rows["t_open"]["ended_text"]) == (None, None)


def test_results_open_state_is_remembered_in_the_browser(world, monkeypatch, tmp_path):
    _job(world, "run-a", world.wt, target="t_a")

    with _client(world, monkeypatch) as client:
        first = _reply(client, world.wt)
        _job(world, "run-b", world.wt, target="t_b", ended="2026-10-08T10:00:10Z")
        second = _reply(client, world.wt)
        js = _page_js(client)
    probes = {
        storage: _run_page(
            js,
            {
                "search": _search(world.wt),
                "storage": storage,
                "toggle_after": 0,
                "responses": [first, second],
            },
            tmp_path / storage,
        )
        for storage in ("working", "blocked")
    }

    for storage, probe in probes.items():
        one, two = probe["renders"]
        assert '<details id="results-section">' in one, storage
        assert '<details id="results-section" open>' in two, storage
        assert "t_b" in two, storage
    assert probes["working"]["storage"] == {"booley.dashboard.results-open": "true"}
    assert probes["blocked"]["storage"] == {}


def test_unchanged_results_are_not_rewritten(world, monkeypatch, tmp_path):
    _job(world, "run-r", world.wt, target="t_run", status="running", pid=7001)
    _job(world, "run-a", world.wt, target="t_a")

    with _client(world, monkeypatch) as client:
        first = _reply(client, world.wt)
        monkeypatch.setattr(_snapshot_module(), "wall_clock", lambda: NOW + 5)
        second = _reply(client, world.wt)
        probe = _run_page(
            _page_js(client), {"search": _search(world.wt), "responses": [first, second]}, tmp_path
        )

    assert first["body"]["results"] == second["body"]["results"]
    assert first["body"]["now"] != second["body"]["now"]
    assert probe["writes"] == {"live": 2, "results": 1}


def test_empty_worktree_says_no_jobs_have_run(world, monkeypatch, tmp_path):
    _job(world, "run-main", world.main, target="elsewhere")
    (world.cgroup / "memory.max").write_bytes(b"max\n")

    with _client(world, monkeypatch) as client:
        reply = _reply(client, world.wt)
        probe = _run_page(
            _page_js(client), {"search": _search(world.wt), "responses": [reply]}, tmp_path
        )

    assert reply["body"]["header"]["resources"]["memory_limit_bytes"] is None
    (render,) = probe["renders"]
    assert "No Jobs have run in this worktree yet." in render
    assert "(no limit)" in render
    assert "<details" not in render
    for bad in ("NaN", "undefined", "null", "elsewhere"):
        assert bad not in render


def test_page_shows_the_snapshot_error_instead_of_jobs(world, tmp_path, monkeypatch):
    deleted = tmp_path / "deleted"
    git(world.main, "worktree", "add", "-q", "-b", "booley/deleted", str(deleted), "HEAD")
    outside = tmp_path / "outside"
    outside.mkdir()
    nowhere = tmp_path / "nowhere"
    for path in (deleted, outside, nowhere):
        _job(world, f"run-{path.name}", path, target="leak")
    _job(world, "run-earlier", world.wt, target="earlier")

    with _client(world, monkeypatch) as client:
        good_wt = _reply(client, world.wt)
        good_deleted = _reply(client, deleted)
        shutil.rmtree(deleted)
        scenarios = {
            "unknown": (_search(nowhere), [_reply(client, nowhere)]),
            "outside": (_search(outside), [_reply(client, outside)]),
            "deleted": (_search(deleted), [good_deleted, _reply(client, deleted)]),
            "server-gone": (_search(world.wt), [good_wt, {"reject": "connection refused"}]),
            "not-json": (_search(world.wt), [good_wt, {"status": 500, "text": "oops"}]),
        }
        js = _page_js(client)
    assert scenarios["deleted"][1][-1]["status"] == 404

    for kind, (search, responses) in scenarios.items():
        probe = _run_page(js, {"search": search, "responses": responses}, tmp_path / kind)
        last = probe["renders"][-1]
        expected = {"server-gone": "did not answer", "not-json": "HTTP 500"}.get(
            kind
        ) or responses[-1]["body"]["error"]
        assert expected in last, kind
        assert 'class="error"' in last, kind
        for bad in ("leak", "earlier", "<details", "Memory Budget"):
            assert bad not in last, (kind, bad)


def _copy_reply_with_owner(reply: dict, owner_key: str, new_owner: str) -> dict:
    body = json.loads(json.dumps(reply["body"]))
    for row in body["results"]["jobs"]:
        if row.get("owner_key") == owner_key:
            row["owner"] = new_owner
    return {"status": reply["status"], "body": body}


def test_dashboard_js_element_ids_exist_in_index_html(world, monkeypatch):
    with _client(world, monkeypatch) as client:
        html = client.get("/", params={"worktree": str(world.wt)}).text
        js = client.get("/assets/dashboard.js").text
    html_ids = set(re.findall(r'\bid="([^"]+)"', html))
    js_ids = set(re.findall(r"document\.getElementById\(['\"]([^'\"]+)['\"]\)", js))
    assert js_ids <= html_ids


def test_results_filters_search_and_clear(world, monkeypatch, tmp_path):
    sim_report = {"detail": {}, "report_blocks": _sim_blocks("uart")}
    lint_report = {
        "detail": {"total_warnings": 3, "eda_tools": {"lint_rtl": "verilator"}},
        "report_blocks": _lint_blocks("lint_rtl"),
    }
    _job(world, "r-sim", world.wt, endpoint="sim", target="uart_tb", report=sim_report)
    _job(
        world,
        "r-lint",
        world.wt,
        endpoint="lint",
        target="alu_rtl",
        client="claude",
        thread="t3-claude-thread-1a2b3c4d",
        report=lint_report,
    )
    _job(world, "r-fail", world.wt, endpoint="sim", target="fifo_tb", exit_code=1)
    _job(
        world,
        "r-err",
        world.wt,
        endpoint="reviewer",
        target="dma_rtl",
        client="codex",
        thread="codex-thread-9c0d1e2f",
        exit_code=2,
    )
    _job(
        world,
        "r-can",
        world.wt,
        endpoint="sim",
        target="spi_tb",
        status="cancelled",
        exit_code=130,
    )

    with _client(world, monkeypatch) as client:
        snap = _reply(client, world.wt)
        js = _page_js(client)

    by_target = {row["target"]: row for row in snap["body"]["results"]["jobs"]}
    assert by_target["uart_tb"].get("headline") == "2/2 tests passed · grade pass"
    assert by_target["alu_rtl"].get("headline") == "Lint: 3 warnings · verilator"
    assert by_target["alu_rtl"].get("owner_key") == "claude:t3-claude-thread-1a2b3c4d"
    assert by_target["uart_tb"].get("owner_key") == "you"

    steps = [
        {"toggle": "results-section", "open": True},
        {"change": "results-filter-status", "value": "failed"},
        {"change": "results-filter-status", "value": "passed"},
        {"change": "results-filter-flow", "value": "lint"},
        {"click": "results-clear"},
        {"change": "results-filter-owner", "value": "codex:codex-thread-9c0d1e2f"},
        {"click": "results-clear"},
        {"input": "results-search", "value": "VERILATOR"},
        {"input": "results-search", "value": "2/2 TESTS PASSED"},
        {"input": "results-search", "value": "no-such-job"},
        {"click": "results-list", "target": {"dataset": {"action": "clear-filters"}}},
    ]
    probe = _run_page(
        js,
        {
            "search": _search(world.wt),
            "hidden": [
                "results-section",
                "results-clear",
                "results-match-count",
                "results-footer",
            ],
            "responses": [snap],
            "steps": steps,
        },
        tmp_path,
    )
    views = probe["views"]
    assert all(f in views[0]["results-filter-flow"]["html"] for f in ("sim", "lint", "reviewer"))
    assert "claude:t3-claude-thread-1a2b3c4d" in views[0]["results-filter-owner"]["html"]
    # Step 2: status=failed -> fifo_tb and dma_rtl only
    assert (
        "fifo_tb" in views[2]["results-list"]["html"]
        and "dma_rtl" in views[2]["results-list"]["html"]
    )
    assert (
        "uart_tb" not in views[2]["results-list"]["html"]
        and "spi_tb" not in views[2]["results-list"]["html"]
    )
    # Step 3: status=passed -> uart_tb (PASSED) and alu_rtl (PASSED with warnings)
    assert (
        "uart_tb" in views[3]["results-list"]["html"]
        and "alu_rtl" in views[3]["results-list"]["html"]
    )
    assert "fifo_tb" not in views[3]["results-list"]["html"]
    # Step 4: status=passed + flow=lint -> alu_rtl only; match count & clear visible
    assert (
        "alu_rtl" in views[4]["results-list"]["html"]
        and "uart_tb" not in views[4]["results-list"]["html"]
    )
    assert views[4]["results-clear"]["hidden"] is False
    assert views[4]["results-match-count"]["text"] == "1 of 5 shown"
    # Step 5: toolbar clear resets all
    assert views[5]["results-clear"]["hidden"] is True
    assert (
        "fifo_tb" in views[5]["results-list"]["html"]
        and "uart_tb" in views[5]["results-list"]["html"]
    )
    # Step 6: owner=codex thread -> dma_rtl only
    assert (
        "dma_rtl" in views[6]["results-list"]["html"]
        and "alu_rtl" not in views[6]["results-list"]["html"]
    )
    # Step 8 & 9: case-insensitive search matches real snapshot headlines
    assert (
        "alu_rtl" in views[8]["results-list"]["html"]
        and "uart_tb" not in views[8]["results-list"]["html"]
    )
    assert (
        "uart_tb" in views[9]["results-list"]["html"]
        and "alu_rtl" not in views[9]["results-list"]["html"]
    )
    # Step 10: zero-match message + Clear filters button; step 11: empty-state clear restores all
    assert "No Jobs match the current filters." in views[10]["results-list"]["html"]
    assert 'data-action="clear-filters"' in views[10]["results-list"]["html"]
    assert views[11]["results-search"]["value"] == ""
    assert "spi_tb" in views[11]["results-list"]["html"]


def test_results_filters_and_focus_survive_polling(world, monkeypatch, tmp_path):
    thread = "t3-claude-thread-1a2b3c4d"
    owner_key = f"claude:{thread}"
    _job(world, "r-1", world.wt, endpoint="sim", target="uart_a", client="claude", thread=thread)
    _job(world, "r-2", world.wt, endpoint="lint", target="spi_a")

    with _client(world, monkeypatch) as client:
        r1 = _reply(client, world.wt)
        _job(
            world,
            "r-3",
            world.wt,
            endpoint="synth",
            target="uart_b",
            client="claude",
            thread=thread,
            ended="2026-10-08T10:00:10Z",
        )
        _job(world, "r-4", world.wt, endpoint="lint", target="i2c_b", ended="2026-10-08T10:00:11Z")
        r2 = _copy_reply_with_owner(_reply(client, world.wt), owner_key, "Fix the UART")
        r3 = _copy_reply_with_owner(_reply(client, world.wt), owner_key, "UART ready")
        js = _page_js(client)

    steps = [
        {"toggle": "results-section", "open": True},
        {"focus_id": "results-search"},
        {"input": "results-search", "value": "uart"},
        {"focus_id": "results-filter-flow"},
        {"poll": True},
        {"blur": "results-filter-flow"},
        {"click": "results-clear"},
        {"change": "results-filter-owner", "value": owner_key},
        {"poll": True},
    ]
    probe = _run_page(
        js,
        {
            "search": _search(world.wt),
            "hidden": [
                "results-section",
                "results-clear",
                "results-match-count",
                "results-footer",
            ],
            "responses": [r1, r2, r3],
            "steps": steps,
        },
        tmp_path,
    )
    views = probe["views"]
    # While #results-search had "uart" and #results-filter-flow was focused across poll 2:
    assert "uart_b" in views[5].get("results-list", {}).get("html", "")
    assert "i2c_b" not in views[5]["results-list"]["html"]
    assert views[5]["results-section"]["open"] is True
    assert views[5]["results-section"]["writes"] == 0
    assert views[5].get("results-toolbar", {}).get("writes", 0) == 0
    assert views[5]["results-search"]["writes"] == 0
    assert views[5]["results-filter-status"]["writes"] == 0
    assert views[5]["results-search"]["value"] == "uart"
    # Focused flow select deferred adding "synth" until blur
    assert views[5]["results-filter-flow"]["writes"] == views[4]["results-filter-flow"]["writes"]
    assert "synth" not in views[5]["results-filter-flow"]["html"]
    assert "synth" in views[6]["results-filter-flow"]["html"]
    # Owner filter stays matched across title resolution ("Fix the UART" -> "UART ready")
    assert (
        "uart_a" in views[8]["results-list"]["html"]
        and "spi_a" not in views[8]["results-list"]["html"]
    )
    assert "Fix the UART" in views[8]["results-filter-owner"]["html"]
    assert views[9]["results-filter-owner"]["value"] == owner_key
    assert "UART ready" in views[9]["results-filter-owner"]["html"]
    assert (
        "uart_a" in views[9]["results-list"]["html"]
        and "i2c_b" not in views[9]["results-list"]["html"]
    )


def test_results_load_more_and_show_all_update_polling(world, monkeypatch, tmp_path):
    for i in range(110):
        mm, ss = divmod(i, 60)
        _job(
            world, f"run-{i}", world.wt, target=f"t{i}", ended=f"2026-10-08T10:{mm:02d}:{ss:02d}Z"
        )

    with _client(world, monkeypatch) as client:
        r50 = _reply(client, world.wt)
        r100 = _reply(client, world.wt, results_limit=100)
        r_all = _reply(client, world.wt, results_limit="all")
        js = _page_js(client)

    steps = [
        {"toggle": "results-section", "open": True},
        {"click": "results-footer", "target": {"dataset": {"action": "load-more"}}},
        {"poll": True},
        {"poll": True},  # held stale 50-job response
        {"click": "results-footer", "target": {"dataset": {"action": "show-all"}}},
        {"release": "/api/snapshot"},
        {"poll": True},
    ]
    probe = _run_page(
        js,
        {
            "search": _search(world.wt),
            "hidden": [
                "results-section",
                "results-clear",
                "results-match-count",
                "results-footer",
            ],
            "responses": [r50, r100, r100, {**r50, "held": True}, r_all, r_all],
            "steps": steps,
        },
        tmp_path,
    )
    views = probe["views"]
    assert "(110)" in views[0].get("results-summary", {}).get("html", "")
    assert views[0]["results-footer"]["hidden"] is False
    assert "Showing 50 of 110" in views[0]["results-footer"]["html"]
    assert "Load more" in views[0]["results-footer"]["html"]
    assert "Show all" in views[0]["results-footer"]["html"]
    assert "Showing 100 of 110" in views[2]["results-footer"]["html"]
    assert (
        "t10" in views[2]["results-list"]["html"] and "t0" not in views[2]["results-list"]["html"]
    )
    # After Show all and after releasing stale held response: all 110 loaded, footer hidden
    assert views[5]["results-footer"]["hidden"] is True
    assert "t0" in views[5]["results-list"]["html"]
    assert views[6]["results-footer"]["hidden"] is True
    assert "t0" in views[6]["results-list"]["html"]
    queries = [parse_qs(urlparse(f["url"]).query) for f in probe["fetches"]]
    assert [q.get("results_limit") for q in queries] == [
        None,
        ["100"],
        ["100"],
        ["100"],
        ["all"],
        ["all"],
    ]


def test_flow_declared_result_card_links_render_on_the_card(world, tmp_path):
    from booley.flows import base as flow_base

    assert flow_base.BuiltinFlow.result_card_links(world.wt, None, None) == ()
    for bad in (
        {"label": "", "url": "/ok"},
        {"label": "x"},
        {"label": "x", "url": "/ok", "note": "n"},
        {"label": "x", "note": ""},
        {"label": "x", "url": "https://evil.example/a"},
        {"label": "x", "url": "//evil.example/a"},
        {"label": "x", "url": "/\\evil.example/path"},
        {"label": "x", "url": "/ok\\bad"},
        {"label": "x", "url": "/ok\nbad"},
        {"label": "x", "url": "javascript:alert(1)"},
    ):
        with pytest.raises(ValueError):
            flow_base.ResultCardLink(**bad)

    class _CardLinkFlow(flow_base.BuiltinFlow):
        name = "sim"

        @classmethod
        def result_card_links(cls, worktree, report_path, report, *, features=frozenset()):
            assert worktree.resolve() == world.wt.resolve()
            assert report_path is not None and report is not None
            return (
                flow_base.ResultCardLink("Wave & <view>", url="/waveform/open?a=1&b=2"),
                flow_base.ResultCardLink("Second", note="Ask the agent <now>"),
            )

    _job(world, "run-links", world.wt, target="uart", report={"status": "PASS"})
    app = _web().create_app(
        world.main,
        world.booley,
        proc_root=world.proc,
        cgroup=world.cgroup,
        flow_classes={"sim": _CardLinkFlow},
    )
    with TestClient(app) as client:
        reply = _reply(client, world.wt)
        js = _page_js(client)

    (job,) = reply["body"]["results"]["jobs"]
    assert job["links"] == [
        {"label": "Wave & <view>", "url": "/waveform/open?a=1&b=2"},
        {"label": "Second", "note": "Ask the agent <now>"},
    ]
    # Verify dashboard.js escapes HTML and drops unsafe URLs if injected into snapshot JSON.
    tainted = json.loads(json.dumps(reply))
    tainted["body"]["results"]["jobs"][0]["links"].extend(
        [
            {"label": "ProtoRel", "url": "//evil.example/x"},
            {"label": "Backslash", "url": "/\\evil.example/path"},
            {"label": "Slash", "url": "/ok\\bad"},
            {"label": "Ctrl", "url": "/ok\nbad"},
            {"label": "JS", "url": "javascript:alert(1)"},
        ]
    )
    probe = _run_page(js, {"search": _search(world.wt), "responses": [tainted]}, tmp_path)
    (render,) = probe["renders"]
    assert (
        '<a class="card-link" href="/waveform/open?a=1&amp;b=2">Wave &amp; &lt;view&gt;</a>'
        in render
    )
    assert '<span class="card-link-note">Ask the agent &lt;now&gt;</span>' in render
    assert '<a class="card-link report-link"' in render
    for bad in ("ProtoRel", "Backslash", "Slash", "Ctrl", "javascript:", "evil.example"):
        assert bad not in render


def _setup_viewer_files(world: World) -> dict[str, Path]:
    log_dir = world.booley / "common" / "job_logs" / "sess1" / ".runtime" / "jobs" / "run-view"
    log_dir.mkdir(parents=True)
    log_file = log_dir / "job.log"
    log_file.write_bytes(b"line 1 <script>alert(1)</script>\n")
    art_dir = (
        world.booley
        / "common"
        / "job_logs"
        / "sess1"
        / ".runtime"
        / "flow-reports"
        / "sim"
        / "run-view"
    )
    files = {
        "txt": art_dir / "note_&'a.txt",
        "md": art_dir / "summary.md",
        "json": art_dir / "data.json",
        "bad_json": art_dir / "broken.json",
        "deep_json": art_dir / "deep.json",
        "bin": art_dir / "wave.bin",
    }
    _job(world, "run-view", world.main, report={"artifacts": [str(p) for p in files.values()]})
    files["txt"].write_bytes(b"plain <b>text</b>\n")
    files["md"].write_bytes(
        b"| A | B |\n|---|---|\n| 1 | 2 |\n\n<script>x</script>\n"
        b"<img src=x onerror=1>\n![pic](http://evil/x.png)\n[js](javascript:alert(1))\n"
    )
    files["json"].write_bytes(b'{"k":"<tag>"}')
    files["bad_json"].write_bytes(b"{not json <x>")
    files["deep_json"].write_bytes(b"[" * 2000 + b"]" * 2000)
    files["bin"].write_bytes(b"\x00\xff\xfehello")
    nested_art = world.other / "nested.txt"
    nested_art.write_bytes(b"nested ok\n")
    _job(world, "run-other", world.other, report={"artifacts": [str(nested_art)]})
    wt_note = (
        world.booley
        / "common"
        / "job_logs"
        / "sess1"
        / ".runtime"
        / "flow-reports"
        / "sim"
        / "run-wt"
        / "wt.txt"
    )
    _job(world, "run-wt", world.wt, report={"artifacts": [str(wt_note)]})
    wt_note.write_bytes(b"wt ok\n")
    return {"log": log_file, **files, "nested": nested_art, "wt": wt_note}


def test_file_viewer_renders_logs_text_markdown_json_and_binary(world, monkeypatch):
    f = _setup_viewer_files(world)
    with _client(world, monkeypatch) as client:
        r_log = client.get(
            "/view/file", params={"worktree": str(world.main), "path": str(f["log"])}
        )
        assert r_log.status_code == 200
        assert r_log.headers["content-security-policy"] == "default-src 'self'"
        assert r_log.headers["x-content-type-options"] == "nosniff"
        assert 'href="/assets/dashboard.css"' in r_log.text and "Back to Dashboard" in r_log.text
        back_href = html.escape(
            f"/?{urllib.parse.urlencode({'worktree': str(world.main.resolve())})}"
        )
        assert back_href in r_log.text
        assert (
            "&lt;script&gt;alert(1)&lt;/script&gt;" in r_log.text and "<script>" not in r_log.text
        )

        for key, needles in (
            ("txt", ("note_&amp;&#39;a.txt", "&lt;b&gt;text&lt;/b&gt;")),
            (
                "md",
                (
                    '<article class="card markdown-body">',
                    '<div class="table-wrap" tabindex="0"><table>',
                    "</table></div>",
                ),
            ),
            ("json", ("  &#34;k&#34;: &#34;&lt;tag&gt;&#34;",)),
            ("bad_json", ("{not json &lt;x&gt;",)),
            ("deep_json", ("[[[[",)),
            ("bin", ("download=1", "Binary")),
        ):
            r = client.get("/view/file", params={"worktree": str(world.main), "path": str(f[key])})
            assert r.status_code == 200
            for needle in needles:
                assert needle in r.text, (key, needle)
            if key == "md":
                assert "<script>" not in r.text and "<img" not in r.text
                assert 'href="javascript:' not in r.text

        for key, want_body, disp in (
            ("txt", b"plain <b>text</b>\n", "inline;"),
            ("bin", b"\x00\xff\xfehello", "attachment;"),
        ):
            r = client.get(
                "/view/file", params={"worktree": str(world.main), "path": str(f[key]), "raw": "1"}
            )
            assert r.status_code == 200 and r.content == want_body
            assert r.headers["x-content-type-options"] == "nosniff"
            assert r.headers["content-security-policy"] == "default-src 'none'; sandbox"
            assert r.headers["content-disposition"].startswith(disp)
            assert r.headers.get("accept-ranges") == "bytes"
            assert r.headers.get("content-length") == str(len(want_body))

        r_range = client.get(
            "/view/file",
            params={"worktree": str(world.main), "path": str(f["txt"]), "raw": "1"},
            headers={"Range": "bytes=0-4"},
        )
        assert r_range.status_code == 206 and r_range.content == b"plain"

        for wt_path, art_path, snippet in (
            (world.other, f["nested"], "nested ok"),
            (world.wt, f["wt"], "wt ok"),
        ):
            r_wt = client.get(
                "/view/file", params={"worktree": str(wt_path), "path": str(art_path)}
            )
            assert r_wt.status_code == 200 and snippet in r_wt.text


async def _send_file_response_with_h11(response) -> tuple[int, dict[bytes, bytes], bytes]:
    import asyncio

    import h11

    conn = h11.Connection(h11.SERVER)
    conn.receive_data(b"GET /live HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
    assert isinstance(conn.next_event(), h11.Request)
    assert isinstance(conn.next_event(), h11.EndOfMessage)
    status = 0
    headers: dict[bytes, bytes] = {}
    chunks: list[bytes] = []
    done = asyncio.Event()

    async def receive() -> dict[str, object]:
        await done.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict[str, object]) -> None:
        nonlocal status
        if message["type"] == "http.response.start":
            status = int(message["status"])  # type: ignore[arg-type]
            raw_headers = message["headers"]  # type: ignore[assignment]
            headers.update({k.lower(): v for k, v in raw_headers})
            conn.send(h11.Response(status_code=status, headers=raw_headers))
        elif message["type"] == "http.response.body":
            body = bytes(message.get("body", b""))  # type: ignore[arg-type]
            if body:
                chunks.append(body)
                conn.send(h11.Data(data=body))
            if not message.get("more_body", False):
                conn.send(h11.EndOfMessage())

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/live",
        "raw_path": b"/live",
        "query_string": b"",
        "headers": [(b"host", b"127.0.0.1")],
    }
    await response(scope, receive, send)
    return status, headers, b"".join(chunks)


def test_viewer_marks_files_mutable_while_any_job_runs(world):
    from dataclasses import replace

    from booley.harness.dashboard.jobs import JobView
    from booley.harness.dashboard.web_files import (
        resolve_transcript_entry,
        resolve_viewable_file,
        trusted_side_artifacts,
    )
    from booley.runtime import job_records

    jobs_root, tdir = world.booley / "jobs", world.booley / "shared-transcripts"
    tdir.mkdir(parents=True)
    (tdir / "01.md").write_bytes(b"# hi\n")
    done_art, run_art = world.main / "done.txt", world.main / "running.txt"
    done_art.write_bytes(b"done\n")
    run_art.write_bytes(b"run\n")
    done_log, run_log = jobs_root / "run-done" / "job.log", jobs_root / "run-active" / "job.log"
    done_log.parent.mkdir(parents=True)
    run_log.parent.mkdir(parents=True)
    done_log.write_bytes(b"done log\n")
    run_log.write_bytes(b"run log\n")
    done_job = JobView(
        root=jobs_root,
        record=job_records.JobRecord(
            "run-done", "sim", "2026-10-08T10:00:00Z", 60, argv=[], status="done", exit_code=0
        ),
        state="completed",
        log_path=str(done_log),
        transcript_dir=str(tdir),
        artifacts=(str(done_art),),
    )
    active_job = JobView(
        root=jobs_root,
        record=job_records.JobRecord(
            "run-active", "sim", "2026-10-08T09:59:00Z", 60, argv=[], status="running"
        ),
        state="running",
        log_path=str(run_log),
        transcript_dir=str(tdir),
        artifacts=(str(run_art),),
    )
    done_f = resolve_viewable_file([done_job], world.main, (), world.booley, str(done_log))
    active_f = resolve_viewable_file([active_job], world.main, (), world.booley, str(run_log))
    assert done_f is not None and done_f.mutable is False
    assert active_f is not None and active_f.mutable is True
    assert trusted_side_artifacts(done_job, world.main, (), world.booley)[0].mutable is False
    assert trusted_side_artifacts(active_job, world.main, (), world.booley)[0].mutable is True
    tr_done = resolve_transcript_entry([done_job], world.main, world.booley, str(tdir), "01.md")
    tr_shared = resolve_transcript_entry(
        [done_job, active_job], world.main, world.booley, str(tdir), "01.md"
    )
    assert tr_done is not None and tr_done.mutable is False
    assert tr_shared is not None and tr_shared.mutable is True
    # A finished Job listed first must not hide a running writer of the same file.
    for jobs in ([done_job, active_job], [done_job, replace(active_job, artifacts=())]):
        shared = resolve_viewable_file(jobs, world.main, (), world.booley, str(done_art))
        assert shared is not None and shared.mutable is True


def test_raw_file_response_keeps_http_framing_when_the_file_changes(tmp_path, monkeypatch):
    import asyncio
    import tempfile

    from starlette.responses import FileResponse

    from booley.harness.dashboard.web_files import ViewableFile, file_raw_response

    snap_tmp = tmp_path / "snap-tmp"
    snap_tmp.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(snap_tmp))
    for mode in ("append", "truncate"):
        live = tmp_path / f"live-mutable-{mode}.log"
        initial = b"initial-data\n" * 100
        live.write_bytes(initial)
        resp = file_raw_response(
            ViewableFile(live, str(live), "log", mutable=True), download=False
        )
        assert isinstance(resp, FileResponse) and type(resp) is not FileResponse
        assert len(list(snap_tmp.iterdir())) == 1
        if mode == "append":
            with live.open("ab") as fh:
                fh.write(b"appended-tail\n")
        else:
            live.write_bytes(b"short\n")
        status, headers, body = asyncio.run(_send_file_response_with_h11(resp))
        assert status == 200 and headers.get(b"content-length") == str(len(body)).encode()
        assert body == initial and list(snap_tmp.iterdir()) == []

    static = tmp_path / "live-finished.log"
    static.write_bytes(b"initial-data\n")
    resp_static = file_raw_response(
        ViewableFile(static, str(static), "log", mutable=False), download=False
    )
    assert type(resp_static) is FileResponse and list(snap_tmp.iterdir()) == []
    updated = b"initial-data\nupdated-before-send\n"
    static.write_bytes(updated)
    status, headers, body = asyncio.run(_send_file_response_with_h11(resp_static))
    assert status == 200 and headers.get(b"content-length") == str(len(updated)).encode()
    assert body == updated and list(snap_tmp.iterdir()) == []


def test_file_viewer_bounds_large_files_with_utf8_boundary_and_raw_stream(
    world, tmp_path, monkeypatch
):
    art_dir = (
        world.booley
        / "common"
        / "job_logs"
        / "sess1"
        / ".runtime"
        / "flow-reports"
        / "sim"
        / "run-big"
    )
    big = art_dir / "big.log"
    payload = b"a" * (262144 - 2) + "\U0001f680".encode() + b"tail-marker\n"
    _job(world, "run-big", world.main, report={"artifacts": [str(big)]})
    big.write_bytes(payload)

    with _client(world, monkeypatch) as client:
        r_html = client.get("/view/file", params={"worktree": str(world.main), "path": str(big)})
        assert r_html.status_code == 200
        assert "\ufffd" not in r_html.text
        assert "tail-marker" not in r_html.text
        assert "raw=1" in r_html.text and "download=1" in r_html.text
        assert str(len(payload)) in r_html.text or "KiB" in r_html.text

        r_raw = client.get(
            "/view/file", params={"worktree": str(world.main), "path": str(big), "raw": "1"}
        )
        assert r_raw.status_code == 200
        assert r_raw.headers.get("content-length") == str(len(payload))
        assert r_raw.headers.get("accept-ranges") == "bytes"
        assert r_raw.content == payload


@pytest.mark.parametrize("failing", ["create", "write"])
def test_file_viewer_reports_a_failed_snapshot_of_a_running_job_file(
    world, tmp_path, monkeypatch, failing
):
    import tempfile

    root = _job(world, "run-live", world.main, status="running", exit_code=None, pid=4242)
    log = root / "run-live" / "job.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_bytes(b"live\n")
    snap_tmp = tmp_path / "snap-tmp"
    snap_tmp.mkdir()
    real = tempfile.NamedTemporaryFile

    def broken(*args, **kwargs):
        if kwargs.get("prefix") != "booley-raw-":
            return real(*args, **kwargs)
        if failing == "create":
            raise OSError("No space left on device")
        handle = real(*args, **{**kwargs, "dir": snap_tmp})

        def full(_data):
            raise OSError("No space left on device")

        handle.write = full
        return handle

    with _client(world, monkeypatch) as client:
        monkeypatch.setattr(tempfile, "NamedTemporaryFile", broken)
        reply = client.get(
            "/view/file", params={"worktree": str(world.main), "path": str(log), "raw": "1"}
        )
    assert reply.status_code == 500
    assert "No space left on device" in reply.json()["error"]
    assert list(snap_tmp.iterdir()) == []


@pytest.mark.parametrize(
    ("kind", "status"),
    [
        ("missing", 400),
        ("empty", 400),
        ("relative", 400),
        ("unknown", 404),
        ("deleted", 404),
        ("recreated", 404),
        ("foreign", 404),
        ("outside", 404),
        ("unlistable", 503),
        ("no_path", 400),
        ("empty_path", 400),
        ("rel_path", 400),
        ("dotdot_path", 400),
        ("nul_path", 400),
        ("bad_raw", 400),
        ("bad_download", 400),
    ],
)
def test_file_viewer_rejects_unaccepted_worktrees_and_invalid_params(
    world, tmp_path, monkeypatch, kind, status
):
    deleted = tmp_path / "deleted"
    git(world.main, "worktree", "add", "-q", "-b", "booley/deleted", str(deleted), "HEAD")
    outside = tmp_path / "outside"
    outside.mkdir()
    sample = world.main / "base.txt"
    shutil.rmtree(deleted)
    if kind == "unlistable":
        (world.main / ".git" / "HEAD").write_bytes(b"garbage\n")
    if kind in {"recreated", "foreign"}:
        deleted.mkdir()
    if kind == "foreign":
        git(deleted, "init", "-q")

    base_params: dict[str, str] = {
        "missing": {"path": str(sample)},
        "empty": {"worktree": "", "path": str(sample)},
        "relative": {"worktree": "wt", "path": str(sample)},
        "unknown": {"worktree": str(tmp_path / "nowhere"), "path": str(sample)},
        "deleted": {"worktree": str(deleted), "path": str(sample)},
        "recreated": {"worktree": str(deleted), "path": str(sample)},
        "foreign": {"worktree": str(deleted), "path": str(sample)},
        "outside": {"worktree": str(outside), "path": str(sample)},
        "unlistable": {"worktree": str(world.wt), "path": str(sample)},
        "no_path": {"worktree": str(world.main)},
        "empty_path": {"worktree": str(world.main), "path": ""},
        "rel_path": {"worktree": str(world.main), "path": "rel/file.txt"},
        "dotdot_path": {"worktree": str(world.main), "path": str(world.main / ".." / "x")},
        "nul_path": {"worktree": str(world.main), "path": f"{sample}\x00x"},
        "bad_raw": {"worktree": str(world.main), "path": str(sample), "raw": "yes"},
        "bad_download": {"worktree": str(world.main), "path": str(sample), "download": "2"},
    }[kind]

    variants = [base_params] if kind == "bad_raw" else [base_params, {**base_params, "raw": "1"}]
    with _client(world, monkeypatch) as client:
        for params in variants:
            response = client.get("/view/file", params=params)
            assert response.status_code == status
            assert response.headers["content-type"].startswith("application/json")
            body = response.json()
            assert list(body) == ["error"] and isinstance(body["error"], str)


def _setup_ownership_world(
    world: World, tmp_path: Path
) -> tuple[Path, str, tuple[Path, ...], tuple[Path, ...]]:
    outside = tmp_path / "outside_secret.txt"
    outside.write_bytes(b"TOP_SECRET_OUTSIDE\n")
    other_secret = world.other / "secret_other.txt"
    other_secret.write_bytes(b"TOP_SECRET_OTHER_WT\n")
    unlisted = world.main / "unlisted.txt"
    unlisted.write_bytes(b"TOP_SECRET_UNLISTED\n")
    main_cfg = world.booley / "config" / "booley.toml"
    main_cfg.write_bytes(b"TOP_SECRET_CONFIG\n")
    non_sess_other = world.booley / "build" / "flow-reports" / "sim" / "other-run" / "secret.txt"
    non_sess_other.parent.mkdir(parents=True)
    non_sess_other.write_bytes(b"TOP_SECRET_NON_SESS\n")
    sess_reports = (
        world.booley / "common" / "job_logs" / "sess1" / ".runtime" / "flow-reports" / "sim"
    )
    sibling_secret = sess_reports / "run-sibling" / "secret.txt"
    evicted_secret = sess_reports / "old-foreign" / "secret.txt"
    evicted_secret.parent.mkdir(parents=True)
    evicted_secret.write_bytes(b"TOP_SECRET_EVICTED\n")
    own_dir = sess_reports / "run-main"
    own_art = own_dir / "ok.txt"
    own_log = (
        world.booley
        / "common"
        / "job_logs"
        / "sess1"
        / ".runtime"
        / "jobs"
        / "run-main"
        / "job.log"
    )
    own_log.parent.mkdir(parents=True)
    own_log.write_bytes(b"own log\n")
    (world.main / "sub").mkdir()
    traversal = str(world.main / "sub" / ".." / ".." / "outside_secret.txt")
    _job(
        world,
        "run-main",
        world.main,
        report={
            "artifacts": [
                str(own_art),
                str(own_art),
                str(own_dir / "report.json"),
                str(own_log),
                str(outside),
                str(other_secret),
                str(sibling_secret),
                str(evicted_secret),
                str(non_sess_other),
                traversal,
            ]
        },
    )
    own_art.write_bytes(b"ALLOWED_CONTENT\n")
    _job(
        world,
        "run-sibling",
        world.other,
        report={"artifacts": [str(sibling_secret), str(main_cfg), str(non_sess_other)]},
    )
    sibling_secret.write_bytes(b"TOP_SECRET_SIBLING\n")
    main_bad = (outside, other_secret, unlisted, sibling_secret, evicted_secret, non_sess_other)
    other_bad = (main_cfg, non_sess_other)
    return own_art, traversal, main_bad, other_bad


def test_file_viewer_enforces_ownership_trusted_roots_and_symlink_safety(
    world, tmp_path, monkeypatch
):
    own_art, traversal, main_bad, other_bad = _setup_ownership_world(world, tmp_path)
    with _client(world, monkeypatch) as client:
        ok = client.get("/view/file", params={"worktree": str(world.main), "path": str(own_art)})
        assert ok.status_code == 200 and "ALLOWED_CONTENT" in ok.text
        for wt, bad_list in ((world.main, main_bad), (world.other, other_bad)):
            for bad_path in bad_list:
                for extra in ({}, {"raw": "1"}):
                    resp = client.get(
                        "/view/file", params={"worktree": str(wt), "path": str(bad_path), **extra}
                    )
                    assert resp.status_code == 404, (wt, bad_path, extra)
                    assert resp.headers["content-type"].startswith("application/json")
                    assert "TOP_SECRET" not in resp.text

    from booley.harness.dashboard.git_worktrees import worktree_registrations
    from booley.harness.dashboard.jobs import JobReader
    from booley.harness.dashboard.web_files import trusted_side_artifacts

    reader = JobReader(world.booley, main=world.main)
    main_job = next(j for j in reader.read().jobs if j.record.run_id == "run-main")
    assert traversal in main_job.artifacts
    trusted = trusted_side_artifacts(
        main_job, world.main.resolve(), worktree_registrations(world.main), world.booley
    )
    assert [p.display_path for p in trusted] == [str(own_art)]


def test_file_viewer_rejects_symlink_artifacts_and_ancestors(world, tmp_path, monkeypatch):
    outside = tmp_path / "outside_secret.txt"
    outside.write_bytes(b"TOP_SECRET_OUTSIDE\n")
    own_dir = (
        world.booley
        / "common"
        / "job_logs"
        / "sess1"
        / ".runtime"
        / "flow-reports"
        / "sim"
        / "run-sym"
    )
    sym_art, anc_dir = own_dir / "sym.txt", own_dir / "anc"
    in_root_target, in_root_sym = own_dir / "real.txt", own_dir / "in_root_sym.txt"
    _job(
        world,
        "run-sym",
        world.main,
        report={
            "artifacts": [str(sym_art), str(anc_dir / "outside_secret.txt"), str(in_root_sym)]
        },
    )
    in_root_target.write_bytes(b"IN_ROOT_OK\n")
    symlink_or_skip(sym_art, outside)
    symlink_or_skip(anc_dir, tmp_path, target_is_directory=True)
    symlink_or_skip(in_root_sym, in_root_target)
    with _client(world, monkeypatch) as client:
        for bad_path in (sym_art, anc_dir / "outside_secret.txt"):
            for extra in ({}, {"raw": "1"}):
                resp = client.get(
                    "/view/file",
                    params={"worktree": str(world.main), "path": str(bad_path), **extra},
                )
                assert resp.status_code == 404
                assert "TOP_SECRET" not in resp.text
        ok_html = client.get(
            "/view/file", params={"worktree": str(world.main), "path": str(in_root_sym)}
        )
        assert ok_html.status_code == 200 and "IN_ROOT_OK" in ok_html.text
        ok_raw = client.get(
            "/view/file",
            params={"worktree": str(world.main), "path": str(in_root_sym), "raw": "1"},
        )
        assert ok_raw.status_code == 200 and ok_raw.content == b"IN_ROOT_OK\n"

    from booley.harness.dashboard.jobs import JobView
    from booley.harness.dashboard.web_files import resolve_viewable_file, trusted_side_artifacts
    from booley.runtime import job_records

    jobs_root = world.booley / "jobs"
    other_secret = world.booley / "config" / "secret.txt"
    other_secret.parent.mkdir(parents=True, exist_ok=True)
    other_secret.write_bytes(b"OTHER_BOOLEY_SECRET\n")
    log_dir = jobs_root / "run-log-escape"
    log_dir.mkdir(parents=True)
    log_sym = log_dir / "job.log"
    symlink_or_skip(log_sym, other_secret)
    escape_log_job = JobView(
        root=jobs_root,
        record=job_records.JobRecord(
            "run-log-escape",
            "sim",
            "2026-10-08T10:00:00Z",
            60,
            argv=[],
            status="done",
            exit_code=0,
        ),
        state="done",
        log_path=str(log_sym),
    )
    assert (
        resolve_viewable_file([escape_log_job], world.main, (), world.booley, str(log_sym)) is None
    )

    bad_scope = world.booley / "build" / "flow-reports" / "sim" / "run-scope-sym"
    bad_scope.parent.mkdir(parents=True, exist_ok=True)
    symlink_or_skip(bad_scope, other_secret.parent, target_is_directory=True)
    escape_scope_job = JobView(
        root=jobs_root,
        record=job_records.JobRecord(
            "run-scope-sym", "sim", "2026-10-08T10:00:00Z", 60, argv=[], status="done", exit_code=0
        ),
        state="done",
        report_path=bad_scope / "report.json",
        artifacts=(str(bad_scope / "secret.txt"),),
    )
    assert trusted_side_artifacts(escape_scope_job, world.main, (), world.booley) == ()


def test_file_viewer_refuses_files_through_symlinked_booley_dir(tmp_path, monkeypatch):
    main = tmp_path / "repo"
    main.mkdir()
    git(main, "init", "-q")
    git(main, "config", "user.email", "t@example.com")
    git(main, "config", "user.name", "t")
    (main / "a.txt").write_bytes(b"a\n")
    git(main, "add", "a.txt")
    git(main, "commit", "-q", "-m", "init")
    real_booley = tmp_path / "real_booley"
    real_booley.mkdir()
    sym_booley = main / ".booley"
    symlink_or_skip(sym_booley, real_booley, target_is_directory=True)
    log_file = (
        sym_booley / "common" / "job_logs" / "sess1" / ".runtime" / "jobs" / "run-sym" / "job.log"
    )
    log_file.parent.mkdir(parents=True)
    log_file.write_bytes(b"symlink booley log\n")
    rep_dir = (
        sym_booley
        / "common"
        / "job_logs"
        / "sess1"
        / ".runtime"
        / "flow-reports"
        / "sim"
        / "run-sym"
    )
    rep_dir.mkdir(parents=True)
    art = rep_dir / "note.txt"
    art.write_bytes(b"symlink booley art\n")
    (rep_dir / "report.json").write_bytes(
        json.dumps({"run_id": "run-sym", "artifacts": [str(art)]}).encode()
    )
    job_records.write_record(
        job_records.JobRecord(
            "run-sym",
            "sim",
            "2026-10-08T10:00:00Z",
            60,
            status="done",
            exit_code=0,
            work_dir=str(main),
        ),
        sym_booley / "common" / "job_logs" / "sess1" / ".runtime" / "jobs",
    )
    from booley.harness.dashboard import web

    monkeypatch.delenv("BOOLEY_SLOTS_DIR", raising=False)
    app = web.create_app(main, sym_booley, proc_root=tmp_path / "proc", cgroup=tmp_path / "cg")
    with TestClient(app) as client:
        for path in (log_file, art):
            r = client.get("/view/file", params={"worktree": str(main), "path": str(path)})
            assert r.status_code == 404


def test_dashboard_refuses_symlinked_booley_dir_for_transcripts_and_side_artifacts(tmp_path):
    from booley.harness.dashboard import jobs as dash_jobs
    from booley.harness.dashboard.web_files import trusted_side_artifacts

    main = tmp_path / "repo"
    main.mkdir()
    real_booley = tmp_path / "real_booley"
    (real_booley / "transcripts").mkdir(parents=True)
    sym_booley = main / ".booley"
    symlink_or_skip(sym_booley, real_booley, target_is_directory=True)

    # Foreground transcript validation refuses both spelled and resolved paths via symlinked .booley.
    assert dash_jobs._foreground_transcript_dir(str(sym_booley / "transcripts"), str(main)) == ""
    assert dash_jobs._foreground_transcript_dir(str(real_booley / "transcripts"), str(main)) == ""

    # Side-artifact validation refuses both spelled and resolved paths via symlinked .booley.
    side_spelled = sym_booley / "side.txt"
    side_resolved = real_booley / "side.txt"
    side_resolved.write_bytes(b"side\n")
    job_view = dash_jobs.JobView(
        record=job_records.JobRecord("run-sym", "sim", "2026-10-08T10:00:00Z", 60, status="done"),
        root=tmp_path / "other-jobs",
        handle="J-S1",
        state="done",
        artifacts=(str(side_spelled), str(side_resolved)),
    )
    assert trusted_side_artifacts(job_view, main.resolve(), (), tmp_path / "main-booley") == ()

    # A real .booley inside a symlinked workspace is still accepted.
    real_ws = tmp_path / "real_ws"
    (real_ws / ".booley" / "transcripts").mkdir(parents=True)
    sym_ws = tmp_path / "sym_ws"
    symlink_or_skip(sym_ws, real_ws, target_is_directory=True)
    expected_tr = str(real_ws.resolve() / ".booley" / "transcripts")
    assert dash_jobs._foreground_transcript_dir(".booley/transcripts", str(sym_ws)) == expected_tr


def _transcript_dir(world: World, run_id: str, seq: int, wd: Path | None = None) -> Path:
    tdir = (
        world.booley
        / "common"
        / "job_logs"
        / "sess1"
        / ".runtime"
        / "transcripts"
        / "sim"
        / str(seq)
    )
    tdir.mkdir(parents=True, exist_ok=True)
    _job(
        world, run_id, world.main if wd is None else wd, extra_argv=("--transcript-dir", str(tdir))
    )
    return tdir


def _assert_json_err(client: TestClient, route: str, params: dict[str, str], status: int) -> None:
    r = client.get(route, params=params)
    assert r.status_code == status, (route, params, r.status_code)
    assert r.headers["content-type"].startswith("application/json")
    body = r.json()
    assert list(body) == ["error"] and isinstance(body["error"], str)


def test_transcript_directory_and_entry_viewer_render_safely(world, tmp_path, monkeypatch):
    tdir, out = _transcript_dir(world, "run-tr", 1), tmp_path / "out.txt"
    out.write_bytes(b"TOP_SECRET\n")
    (tdir / "01_a&b.jsonl").write_bytes(b'{"msg":"<script>x</script>"}\n')
    (tdir / "02_notes.md").write_bytes(b"| A | B |\n|---|---|\n| 1 | 2 |\n<script>bad</script>\n")
    (tdir / "03_prompt.json").write_bytes(b'{"k":"<v>"}')
    big = b"a" * (262144 - 2) + "\U0001f680".encode() + b"tail-marker\n"
    (tdir / "04_big.jsonl").write_bytes(big)
    (tdir / "subdir").mkdir()
    symlink_or_skip(tdir / "sym.txt", out)
    wt = str(world.main)
    with _client(world, monkeypatch) as c:
        rd = c.get("/view/transcripts", params={"worktree": wt, "dir": str(tdir)})
        assert rd.status_code == 200 and rd.headers["x-content-type-options"] == "nosniff"
        assert rd.headers["content-security-policy"] == "default-src 'self'"
        assert 'href="/assets/dashboard.css"' in rd.text and "Back to Dashboard" in rd.text
        assert "01_a&amp;b.jsonl" in rd.text and "01_a&b.jsonl" not in rd.text
        assert "subdir" not in rd.text and "sym.txt" not in rd.text
        checks = (
            (
                "01_a&b.jsonl",
                ("&lt;script&gt;x&lt;/script&gt;", "Back to Transcripts", "raw=1", "download=1"),
            ),
            (
                "02_notes.md",
                (
                    '<article class="card markdown-body">',
                    '<div class="table-wrap" tabindex="0"><table>',
                    "</table></div>",
                ),
            ),
            ("03_prompt.json", ("  &#34;k&#34;: &#34;&lt;v&gt;&#34;",)),
        )
        for entry, needles in checks:
            r = c.get(
                "/view/transcript", params={"worktree": wt, "dir": str(tdir), "entry": entry}
            )
            assert r.status_code == 200 and "<script>" not in r.text
            for needle in needles:
                assert needle in r.text, (entry, needle)
        rb = c.get(
            "/view/transcript", params={"worktree": wt, "dir": str(tdir), "entry": "04_big.jsonl"}
        )
        assert rb.status_code == 200 and "\ufffd" not in rb.text and "tail-marker" not in rb.text
        rr = c.get(
            "/view/transcript",
            params={"worktree": wt, "dir": str(tdir), "entry": "04_big.jsonl", "raw": "1"},
        )
        assert (
            rr.status_code == 200
            and rr.content == big
            and rr.headers.get("content-length") == str(len(big))
            and rr.headers.get("accept-ranges") == "bytes"
        )
        assert rr.headers["content-security-policy"] == "default-src 'none'; sandbox"
        dl = c.get(
            "/view/transcript",
            params={
                "worktree": wt,
                "dir": str(tdir),
                "entry": "01_a&b.jsonl",
                "raw": "1",
                "download": "1",
            },
        )
        assert dl.status_code == 200 and dl.headers["content-disposition"].startswith(
            "attachment;"
        )


def test_transcript_directory_empty_and_bounded_listing(world, monkeypatch):
    d_empty, d_many, d_noisy = (
        _transcript_dir(world, "run-e", 1),
        _transcript_dir(world, "run-m", 2),
        _transcript_dir(world, "run-n", 3),
    )
    for i in range(205):
        (d_many / f"f{i:03d}.jsonl").write_bytes(b"{}\n")
    for i in range(1005):
        (d_noisy / f"d{i:04d}").mkdir()
    (d_noisy / "z.jsonl").write_bytes(b"{}\n")
    wt = str(world.main)
    with _client(world, monkeypatch) as c:
        r0 = c.get("/view/transcripts", params={"worktree": wt, "dir": str(d_empty)})
        assert r0.status_code == 200 and "Back to Dashboard" in r0.text
        assert "viewer-notice" in r0.text and "viewer-list-row" not in r0.text
        r1 = c.get("/view/transcripts", params={"worktree": wt, "dir": str(d_many)})
        assert r1.status_code == 200 and r1.text.count("viewer-list-row") == 200
        assert "viewer-warn" in r1.text and "200" in r1.text
        r2 = c.get("/view/transcripts", params={"worktree": wt, "dir": str(d_noisy)})
        assert r2.status_code == 200 and "viewer-warn" in r2.text and "1000" in r2.text


def test_transcript_and_artifact_index_reject_invalid_worktrees_and_params(
    world, tmp_path, monkeypatch
):
    deleted = tmp_path / "deleted"
    git(world.main, "worktree", "add", "-q", "-b", "booley/del-tr", str(deleted), "HEAD")
    shutil.rmtree(deleted)
    outside = tmp_path / "outside"
    outside.mkdir()
    tdir, wt, key = _transcript_dir(world, "run-val", 1), str(world.main), "0123456789ab:run-val"
    (tdir / "a.jsonl").write_bytes(b"{}\n")
    wts = [
        ({}, 400),
        ({"worktree": ""}, 400),
        ({"worktree": "rel"}, 400),
        ({"worktree": str(tmp_path / "no")}, 404),
        ({"worktree": str(deleted)}, 404),
        ({"worktree": str(outside)}, 404),
    ]
    with _client(world, monkeypatch) as c:
        for base, st in wts:
            for route, extra in (
                ("/view/transcripts", {"dir": str(tdir)}),
                ("/view/transcript", {"dir": str(tdir), "entry": "a.jsonl"}),
                ("/view/transcript", {"dir": str(tdir), "entry": "a.jsonl", "raw": "1"}),
                ("/view/artifacts", {"job": key}),
            ):
                _assert_json_err(c, route, {**base, **extra}, st)
        for bad_dir in (None, "", "rel", str(tdir / ".." / "x"), f"{tdir}\x00x"):
            p = {"worktree": wt} if bad_dir is None else {"worktree": wt, "dir": bad_dir}
            _assert_json_err(c, "/view/transcripts", p, 400)
            _assert_json_err(c, "/view/transcript", {**p, "entry": "a.jsonl"}, 400)
        for bad_e in (None, "", ".", "..", "a/b", "a\\b", "a\x00b"):
            p = {"worktree": wt, "dir": str(tdir), **({} if bad_e is None else {"entry": bad_e})}
            _assert_json_err(c, "/view/transcript", p, 400)
            _assert_json_err(c, "/view/transcript", {**p, "raw": "1"}, 400)
        for flag in ({"raw": "yes"}, {"download": "2"}):
            _assert_json_err(
                c,
                "/view/transcript",
                {"worktree": wt, "dir": str(tdir), "entry": "a.jsonl", **flag},
                400,
            )
        for bad_j in (
            None,
            "",
            "bad",
            "ZZZZZZZZZZZZ:r",
            "0123456789ab:..",
            "0123456789ab:a/b",
            "0123456789ab:a\x00b",
            "/etc/passwd",
        ):
            _assert_json_err(
                c,
                "/view/artifacts",
                {"worktree": wt, **({} if bad_j is None else {"job": bad_j})},
                400,
            )
        deleted.mkdir()
        _assert_json_err(c, "/view/transcripts", {"worktree": str(deleted), "dir": str(tdir)}, 404)
        git(deleted, "init", "-q")
        _assert_json_err(c, "/view/artifacts", {"worktree": str(deleted), "job": key}, 404)
        (world.main / ".git" / "HEAD").write_bytes(b"garbage\n")
        _assert_json_err(
            c, "/view/transcripts", {"worktree": str(world.wt), "dir": str(tdir)}, 503
        )


def _setup_ownership_dirs(world: World, tmp_path: Path) -> tuple[Path, Path, Path]:
    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    secret = outside_dir / "secret.txt"
    secret.write_bytes(b"TOP_SECRET\n")
    (outside_dir / "a.txt").write_bytes(b"TOP_SECRET\n")
    main_t, other_t = (
        _transcript_dir(world, "run-own-t", 1, world.main),
        _transcript_dir(world, "run-oth-t", 2, world.other),
    )
    (main_t / "ok.jsonl").write_bytes(b"ok\n")
    symlink_or_skip(main_t / "sym.jsonl", secret)
    (other_t / "other.jsonl").write_bytes(b"TOP_SECRET\n")
    base = world.booley / "common" / "job_logs" / "sess1" / ".runtime" / "flow-reports" / "sim"
    a_own, a_oth, a_sym = (
        base / "run-own-a" / "a.txt",
        base / "run-oth-a" / "b.txt",
        base / "run-sym-a" / "s.txt",
    )
    _job(world, "run-own-a", world.main, report={"artifacts": [str(a_own)]})
    _job(world, "run-oth-a", world.other, report={"artifacts": [str(a_oth)]})
    _job(world, "run-sym-a", world.main, report={"artifacts": [str(a_sym)]})
    a_own.write_bytes(b"ok\n")
    a_oth.write_bytes(b"TOP_SECRET\n")
    symlink_or_skip(a_sym, secret)
    return outside_dir, main_t, other_t


def test_transcript_and_artifact_index_enforce_ownership_and_symlink_safety(
    world, tmp_path, monkeypatch
):
    outside_dir, main_t, other_t = _setup_ownership_dirs(world, tmp_path)
    wt = str(world.main)
    with _client(world, monkeypatch) as c:
        sm = c.get("/api/snapshot", params={"worktree": wt}).json()["results"]["jobs"]
        so = c.get("/api/snapshot", params={"worktree": str(world.other)}).json()["results"][
            "jobs"
        ]
        own_k = next(j["card_key"] for j in sm if j["run_id"] == "run-own-a")
        sym_k = next(j["card_key"] for j in sm if j["run_id"] == "run-sym-a")
        oth_k = next(j["card_key"] for j in so if j["run_id"] == "run-oth-a")
        assert (
            c.get("/view/transcripts", params={"worktree": wt, "dir": str(main_t)}).status_code
            == 200
        )
        assert (
            c.get(
                "/view/transcript",
                params={"worktree": wt, "dir": str(main_t), "entry": "ok.jsonl"},
            ).status_code
            == 200
        )
        assert c.get("/view/artifacts", params={"worktree": wt, "job": own_k}).status_code == 200
        bad = (
            ("/view/transcripts", {"worktree": wt, "dir": str(other_t)}),
            ("/view/transcripts", {"worktree": wt, "dir": str(outside_dir)}),
            ("/view/transcript", {"worktree": wt, "dir": str(outside_dir), "entry": "secret.txt"}),
            (
                "/view/transcript",
                {"worktree": wt, "dir": str(outside_dir), "entry": "secret.txt", "raw": "1"},
            ),
            ("/view/transcript", {"worktree": wt, "dir": str(other_t), "entry": "other.jsonl"}),
            (
                "/view/transcript",
                {"worktree": wt, "dir": str(other_t), "entry": "other.jsonl", "raw": "1"},
            ),
            ("/view/transcript", {"worktree": wt, "dir": str(main_t), "entry": "sym.jsonl"}),
            (
                "/view/transcript",
                {"worktree": wt, "dir": str(main_t), "entry": "sym.jsonl", "raw": "1"},
            ),
            ("/view/artifacts", {"worktree": wt, "job": oth_k}),
            ("/view/artifacts", {"worktree": wt, "job": sym_k}),
        )
        for route, params in bad:
            _assert_json_err(c, route, params, 404)
        shutil.rmtree(main_t)
        symlink_or_skip(main_t, outside_dir, target_is_directory=True)
        _assert_json_err(c, "/view/transcripts", {"worktree": wt, "dir": str(main_t)}, 404)
        _assert_json_err(
            c, "/view/transcript", {"worktree": wt, "dir": str(main_t), "entry": "secret.txt"}, 404
        )
        _assert_json_err(
            c,
            "/view/transcript",
            {"worktree": wt, "dir": str(main_t), "entry": "secret.txt", "raw": "1"},
            404,
        )
        own_dir = (
            world.booley
            / "common"
            / "job_logs"
            / "sess1"
            / ".runtime"
            / "flow-reports"
            / "sim"
            / "run-own-a"
        )
        shutil.rmtree(own_dir)
        symlink_or_skip(own_dir, outside_dir, target_is_directory=True)
        _assert_json_err(c, "/view/artifacts", {"worktree": wt, "job": own_k}, 404)


def test_snapshot_results_include_card_links_and_overflow(world, tmp_path, monkeypatch):
    log_f = (
        world.booley
        / "common"
        / "job_logs"
        / "sess1"
        / ".runtime"
        / "jobs"
        / "run-rich"
        / "job.log"
    )
    log_f.parent.mkdir(parents=True)
    log_f.write_bytes(b"log ok\n")
    tdir = (
        world.booley / "common" / "job_logs" / "sess1" / ".runtime" / "transcripts" / "sim" / "9"
    )
    tdir.mkdir(parents=True)
    rep = (
        world.booley
        / "common"
        / "job_logs"
        / "sess1"
        / ".runtime"
        / "flow-reports"
        / "sim"
        / "run-rich"
    )
    p_a = rep / "long_common_prefix_alpha_common_suffix_directory_name" / "out.txt"
    p_b = rep / "long_common_prefix_beta__common_suffix_directory_name" / "out.txt"
    p_c, p_d, p_e, outside = (
        rep / "very_long_artifact_filename_exceeding_forty_characters_summary.md",
        rep / "metrics.json",
        rep / "trace.log",
        tmp_path / "out.txt",
    )
    outside.write_bytes(b"no\n")
    arts = [
        str(p)
        for p in (
            p_a,
            p_a,
            p_b,
            p_c,
            p_d,
            p_e,
            rep / "report.json",
            log_f,
            rep / "missing.txt",
            outside,
        )
    ]
    _job(
        world,
        "run-rich",
        world.main,
        extra_argv=("--transcript-dir", str(tdir)),
        report={"artifacts": arts},
    )
    for p in (p_a, p_b, p_c, p_d, p_e):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"data\n")
    _job(world, "run-bare", world.main)
    wt = str(world.main)
    with _client(world, monkeypatch) as c:
        rows = {
            r["run_id"]: r
            for r in c.get("/api/snapshot", params={"worktree": wt}).json()["results"]["jobs"]
        }
        assert "links" in rows["run-rich"] and rows["run-bare"]["links"] == []
        links = rows["run-rich"]["links"]
        assert [i["kind"] for i in links] == [
            "log",
            "artifact",
            "artifact",
            "artifact",
            "artifacts",
            "transcripts",
        ]
        assert (links[0]["label"], links[4]["label"], links[5]["label"]) == (
            "Log",
            "+2 more",
            "Transcripts",
        )
        labels = [links[1]["label"], links[2]["label"], links[3]["label"]]
        assert len(set(labels)) == 3 and all(len(lbl) <= 40 for lbl in labels)
        r_ov = c.get(links[4]["url"])
        assert r_ov.status_code == 200 and r_ov.text.count("viewer-list-row") == 5

        from booley.harness.dashboard import card_links
        from booley.harness.dashboard.web_files import ViewableFile

        colliding = [
            ViewableFile(Path("/repo/a"), "/repo/a/d1/d2/d3/d4/d5/out.txt", "artifact"),
            ViewableFile(Path("/repo/b"), "/repo/b/d1/d2/d3/d4/d5/out.txt", "artifact"),
            ViewableFile(Path("/repo/c"), "/repo/….txt", "artifact"),
            ViewableFile(Path("/repo/d"), "/repo/d1/d2/d3/d4/d5/out.txt", "artifact"),
        ]
        clbls = card_links.artifact_labels(colliding)
        assert len(set(clbls)) == 4 and all(len(lbl) <= 40 for lbl in clbls)


def _synth_job(key: str, result: str, report_url: str | None, links: list[dict[str, str]]) -> dict:
    return {
        "card_key": key,
        "run_id": key,
        "handle": "J-SIM1",
        "flow": "sim",
        "target": "t1",
        "owner": "you",
        "result": result,
        "headline": "h",
        "exit_code": 0,
        "started_at": STARTED,
        "started_text": None,
        "ended_at": STARTED,
        "ended_text": None,
        "duration_s": 1.0,
        "read_at": None,
        "read_text": None,
        "unread": False,
        "eda_tool": None,
        "args": [],
        "resources": None,
        "report_url": report_url,
        "links": links,
    }


def test_page_renders_result_card_link_bar_with_escaping(world, monkeypatch, tmp_path):
    with _client(world, monkeypatch) as c:
        js = _page_js(c)
        base = _reply(c, world.wt)
    base["body"]["results"] = {
        "passed": 2,
        "failed": 1,
        "jobs": [
            _synth_job(
                "k1",
                "PASSED",
                "/api/report?w=1&r=2",
                [
                    {"label": "Log", "url": "/view/file?w=1&p=2", "kind": "log"},
                    {
                        "label": "<script>a</script>",
                        "url": '/view/file?a=1&b="2"',
                        "kind": 'bad" onclick=x',
                    },
                    {"label": "Evil", "url": "javascript:alert(1)", "kind": "artifact"},
                ],
            ),
            _synth_job(
                "k2", "FAILED", None, [{"label": "Log", "url": "/view/file?p=f", "kind": "log"}]
            ),
            _synth_job("k3", "PASSED", None, []),
        ],
    }
    cards = _run_page(js, {"search": _search(world.wt), "responses": [base]}, tmp_path)["renders"][
        0
    ].split("<article ")[1:]
    assert 'class="card-links"' in cards[0] and 'class="card-link report-link"' in cards[0]
    assert 'class="card-link card-link-log"' in cards[0]
    assert "&lt;script&gt;a&lt;/script&gt;" in cards[0] and "<script>" not in cards[0]
    assert "javascript:" not in cards[0] and "onclick=" not in cards[0]
    assert 'failed"' in cards[1] and 'class="card-links"' in cards[1]
    assert "card-links" not in cards[2]


def test_web_snapshot_memory_claims_degrades_on_corrupt_admission_db(tmp_path: Path) -> None:
    from booley.harness.dashboard import web_snapshot
    from booley.runtime import admission_db

    booley_dir = tmp_path / ".booley"
    booley_dir.mkdir()
    db_path = admission_db.admission_db_path(booley_dir)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    db_path.write_bytes(b"corrupt-admission-db")
    assert web_snapshot._memory_claims(None, tmp_path / "proc") == (0, False)
    assert web_snapshot._memory_claims(db_path.parent, tmp_path / "proc") == (0, False)


_THEME_PROBE_JS = """'use strict';
const fs = require('fs');
const vm = require('vm');
const [scriptPath, initial] = process.argv.slice(2);
const store = new Map();
if (initial !== 'NONE') store.set('booley-dashboard-theme', initial);
const rootAttrs = new Map();
const btnAttrs = new Map();
const btnListeners = {};
const winListeners = {};
const dispatched = [];
const button = {
  textContent: 'Light',
  setAttribute: (k, v) => btnAttrs.set(k, String(v)),
  getAttribute: (k) => btnAttrs.get(k) ?? null,
  addEventListener: (t, fn) => { (btnListeners[t] = btnListeners[t] || []).push(fn); },
};
const context = {
  document: {
    readyState: 'complete',
    documentElement: {
      setAttribute: (k, v) => rootAttrs.set(k, String(v)),
      getAttribute: (k) => rootAttrs.get(k) ?? null,
      removeAttribute: (k) => rootAttrs.delete(k),
    },
    querySelectorAll: (sel) => (sel === '[data-theme-toggle]' ? [button] : []),
    addEventListener: () => {},
  },
  window: {
    localStorage: {
      getItem: (k) => (store.has(k) ? store.get(k) : null),
      setItem: (k, v) => store.set(k, String(v)),
    },
    addEventListener: (t, fn) => { (winListeners[t] = winListeners[t] || []).push(fn); },
    dispatchEvent: (e) => { dispatched.push(e); },
  },
  CustomEvent: function CustomEvent(type, init) { this.type = type; this.detail = init && init.detail; },
};
vm.runInNewContext(fs.readFileSync(scriptPath, 'utf8'), context);
const snap = () => ({
  attr: rootAttrs.get('data-theme') ?? null,
  stored: store.get('booley-dashboard-theme') ?? null,
  label: button.textContent,
  pressed: btnAttrs.get('aria-pressed') ?? null,
});
const before = snap();
for (const fn of btnListeners.click || []) fn();
const afterClick1 = snap();
for (const fn of btnListeners.click || []) fn();
const afterClick2 = snap();
for (const fn of winListeners.storage || []) fn({ key: 'booley-dashboard-theme', newValue: 'light' });
const afterStorage = snap();
process.stdout.write(JSON.stringify({ before, afterClick1, afterClick2, afterStorage, dispatched }));
"""


def _run_theme_probe(theme_js: str, initial_storage: str | None, tmp_path: Path) -> dict:
    node = shutil.which("node")
    if node is None:
        if os.environ.get("CI"):
            pytest.fail("CI must run the Dashboard theme probe: install Node.js")
        pytest.skip("Node.js is required for the Dashboard theme probe")
    tmp_path.mkdir(parents=True, exist_ok=True)
    script = tmp_path / "theme.js"
    script.write_text(theme_js, encoding="utf-8")
    probe = tmp_path / "probe.cjs"
    probe.write_text(_THEME_PROBE_JS, encoding="utf-8")
    done = run_bounded_child(
        [node, str(probe), str(script), "NONE" if initial_storage is None else initial_storage]
    )
    assert done.returncode == 0, done.stdout + done.stderr
    return json.loads(done.stdout)


def test_theme_script_defaults_to_dark_and_toggles_with_persistence(
    world, monkeypatch, tmp_path
) -> None:
    with _client(world, monkeypatch) as client:
        theme_js = client.get("/assets/theme.js").text
        picker = client.get("/", params={"worktree": ""})
        dashboard = client.get("/", params={"worktree": str(world.wt)})
    assert 'src="/assets/theme.js"' in picker.text and "data-theme-toggle" in picker.text
    assert 'src="/assets/theme.js"' in dashboard.text and "data-theme-toggle" in dashboard.text

    fresh = _run_theme_probe(theme_js, None, tmp_path / "fresh")
    assert fresh["before"] == {"attr": None, "stored": None, "label": "Light", "pressed": "false"}
    assert fresh["afterClick1"] == {
        "attr": "light",
        "stored": "light",
        "label": "Dark",
        "pressed": "true",
    }
    assert fresh["afterClick2"] == {
        "attr": None,
        "stored": "dark",
        "label": "Light",
        "pressed": "false",
    }
    assert fresh["afterStorage"]["attr"] == "light" and fresh["afterStorage"]["label"] == "Dark"
    assert [e["detail"]["theme"] for e in fresh["dispatched"]] == ["light", "dark", "light"]

    saved_light = _run_theme_probe(theme_js, "light", tmp_path / "saved-light")
    assert saved_light["before"] == {
        "attr": "light",
        "stored": "light",
        "label": "Dark",
        "pressed": "true",
    }
    assert saved_light["afterClick1"]["attr"] is None
    assert saved_light["afterClick1"]["stored"] == "dark"
