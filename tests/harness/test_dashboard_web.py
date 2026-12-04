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
from urllib.parse import parse_qs, quote, urlparse

import pytest
from starlette.testclient import TestClient

from booley.harness import booley as tlr
from booley.runtime import job_records, job_slots
from booley.runtime.pid import ProcessIdentity
from tests.conftest import symlink_or_skip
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
    (main / ".booley").mkdir()
    other = main / ".booley" / "worktrees" / "other"
    git(main, "worktree", "add", "-q", "-b", "booley/other", str(other), "HEAD")
    wt = tmp_path / "wt"
    git(main, "worktree", "add", "-q", "-b", "booley/wt", str(wt), "HEAD")
    (wt / ".booley").mkdir()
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


def _live_process(world: World, pid: int) -> dict:
    """A running process in the fake `/proc`, as the identity a Job record carries."""
    directory = world.proc / str(pid)
    (directory / "ns").mkdir(parents=True, exist_ok=True)
    symlink_or_skip(directory / "ns/pid", Path(SCOPE))
    (directory / "stat").write_bytes(f"{pid} (job) S {'0 ' * 18}101 0\n".encode())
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
    session: str | None = "sess1",
    client: str | None = None,
    thread: str | None = None,
    status: str = "done",
    exit_code: int | None = 0,
    started: str = STARTED,
    ended: str | None = STARTED,
    pid: int | None = None,
    report: dict | None = None,
    standalone_report_root: Path | None = None,
) -> Path:
    """Write one Job record (and its report); return the records root."""
    if session is None:
        from booley.harness.standalone_job import standalone_jobs_dir

        root = standalone_jobs_dir(world.booley)
    else:
        root = world.booley / "job_logs" / session / ".runtime" / "jobs"
    identity = None if pid is None else _live_process(world, pid)
    running = status == "running"
    job_records.write_record(
        job_records.JobRecord(
            run_id,
            endpoint,
            started,
            60,
            argv=[] if target is None else ["--target", target],
            pid=pid,
            status=status,
            exit_code=exit_code,
            run_started_at=started if running and pid else None,
            work_dir=None if work_dir is None else str(work_dir),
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
        path = parent / "flow-reports" / endpoint / run_id / "report.json"
        path.parent.mkdir(parents=True)
        path.write_bytes(json.dumps({"run_id": run_id, **report}).encode())
    return root


def _slot(world: World, kind: str, seq: int, pid: int, payload: dict) -> None:
    directory = job_slots.slots_dir(world.booley) / "memory"
    directory.mkdir(parents=True, exist_ok=True)
    # SlotStore writes only the calling process's own entry; a claim of another (fake)
    # process needs the store's on-disk entry name.
    name = job_slots._entry_name(kind, 1, seq, pid, 0)
    (directory / name).write_bytes(json.dumps({"created_at": STARTED, **payload}).encode())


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


def test_report_route_serves_only_reports_of_the_named_worktree(world, monkeypatch):
    _job(world, "run-wt", world.wt, report={"passed": True})
    _job(world, "run-other", world.other, report={"secret": 1})
    (world.wt / "secret.json").write_bytes(b'{"secret": 2}')
    other_report = world.booley / "job_logs/sess1/.runtime/flow-reports/sim/run-other"

    with _client(world, monkeypatch) as client:
        url = _snapshot(client, world.wt)["results"]["jobs"][0]["report_url"]
        served = client.get(url)
        foreign = client.get(
            "/api/report",
            params={"worktree": str(world.wt), "report": str(other_report / "report.json")},
        )
        stray = client.get(
            "/api/report",
            params={"worktree": str(world.wt), "report": str(world.wt / "secret.json")},
        )
        bare = client.get("/api/report", params={"worktree": str(world.wt)})
        elsewhere = client.get(
            url.replace(quote(str(world.wt), safe=""), quote(str(world.main), safe=""))
        )

    assert served.status_code == 200
    assert served.json() == {"run_id": "run-wt", "passed": True}
    assert served.headers["content-type"].startswith("application/json")
    assert (foreign.status_code, stray.status_code) == (404, 404)
    assert "secret" not in foreign.text + stray.text
    assert bare.status_code == 400
    assert elsewhere.status_code == 404


def test_now_lists_running_and_queued_jobs_with_queue_position(world, monkeypatch):
    _queued_world(world)
    _job(
        world,
        "run-s",
        world.wt,
        target="t_spawn",
        status="running",
        started="2026-10-08T10:00:18Z",
    )

    with _client(world, monkeypatch) as client:
        body = _snapshot(client, world.wt)

    queued_row = {
        "handle": "J-SIM?",
        "flow": "sim",
        "target": "t_queued",
        "owner": "you",
        "state": "queued",
        "stage": "",
        "elapsed_s": 5.0,
        "queue_position": 1,
    }
    assert [(row["target"], row["state"], row["queue_position"]) for row in body["now"]] == [
        ("t_spawn", "spawning", None),
        ("t_queued", "queued", 1),
        ("t_run", "running", None),
    ]
    assert body["now"][1] == queued_row
    assert body["now"][2]["elapsed_s"] == 20.0
    assert body["results"] == {
        "jobs": [],
        "total": 0,
        "passed": 0,
        "failed": 0,
        "truncated": False,
    }


def test_results_are_newest_first_capped_with_counts_and_report_links(world, monkeypatch):
    monkeypatch.setenv("BOOLEY_LOCAL_TIMEZONE", "+02:00")
    standalone_booley = world.wt / ".booley"
    for i in range(52):
        ended = f"2026-10-08T10:00:{i:02d}Z"
        status, code = ("cancelled", 130) if i == 10 else ("done", i % 3)
        report = None if i == 20 else {"criterion_key": "k", "criterion_met": i % 2 == 0}
        _job(
            world,
            f"run-{i}",
            world.wt,
            target=f"t{i}",
            status=status,
            exit_code=code,
            ended=ended,
            report=report,
        )
    _job(
        world,
        "run-sa",
        world.wt,
        target="sa",
        session=None,
        ended="2026-10-08T10:01:00Z",
        report={"criterion_key": "k", "criterion_met": True},
        standalone_report_root=standalone_booley,
    )

    with _client(world, monkeypatch) as client:
        body = _snapshot(client, world.wt)
        linked = client.get(body["results"]["jobs"][0]["report_url"])
        lim52 = _snapshot(client, world.wt, results_limit=52)["results"]
        lim_all = _snapshot(client, world.wt, results_limit="all")["results"]
        lim10 = _snapshot(client, world.wt, results_limit=10)["results"]
        lim_huge = _snapshot(client, world.wt, results_limit="999999999999999999999999999999")[
            "results"
        ]

    res = body["results"]
    jobs = res["jobs"]
    ended = [row["ended_at"] for row in jobs]
    assert len(jobs) == 50
    assert ended == sorted(ended, reverse=True)
    assert (jobs[0]["target"], jobs[1]["target"], jobs[-1]["target"]) == ("sa", "t51", "t3")
    assert jobs[0]["owner"] == "you"
    assert (res["passed"], res["failed"]) == (19, 33)
    assert (res["total"], res["truncated"]) == (53, True)
    assert jobs[1]["result"] == "PASSED"
    by_target = {row["target"]: row for row in jobs}
    assert by_target["t10"]["result"] == "CANCELLED"
    assert by_target["t12"] == {
        "handle": "J-SIM?",
        "flow": "sim",
        "target": "t12",
        "owner": "you",
        "owner_key": "you",
        "result": "PASSED",
        "headline": None,
        "ended_at": "2026-10-08T10:00:12Z",
        "ended_text": "12:00 · 08 OCT 2026",
        "duration_s": 12.0,
        "report_url": by_target["t12"]["report_url"],
    }
    assert by_target["t13"]["result"] == "FAILED"
    assert all("criterion" not in row for row in jobs)
    assert by_target["t20"]["report_url"] is None
    assert linked.status_code == 200
    assert linked.json() == {"run_id": "run-sa", "criterion_key": "k", "criterion_met": True}
    assert (len(lim52["jobs"]), lim52["jobs"][-1]["target"], lim52["truncated"]) == (
        52,
        "t1",
        True,
    )
    assert (lim52["total"], lim52["passed"], lim52["failed"]) == (53, 19, 33)
    assert (len(lim_all["jobs"]), lim_all["jobs"][-1]["target"], lim_all["truncated"]) == (
        53,
        "t0",
        False,
    )
    assert (lim_all["total"], lim_all["passed"], lim_all["failed"]) == (53, 19, 33)
    assert (len(lim10["jobs"]), lim10["total"], lim10["truncated"]) == (10, 53, True)
    assert (len(lim_huge["jobs"]), lim_huge["truncated"]) == (53, False)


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
        (world.booley / "job_logs" / f"new{index}" / ".runtime" / "jobs").mkdir(parents=True)
    _queued_world(world)
    _job(world, "run-s", world.wt, target="t_spawn", status="running")
    _job(world, "run-sa", world.wt, target="t_sa", session=None, status="running", pid=7003)
    # The roots holding the unfinished Jobs are the oldest of all 66.
    for root in (world.booley / "job_logs").glob("*/.runtime/jobs"):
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
    # One Job holding a companion claim and two work-item claims.
    _job(world, "run-a", world.wt, status="running", pid=7010)
    for seq, mib, extra in ((1, 100.0, {"companion": True}), (2, 200.0, {}), (3, 300.0, {})):
        _slot(
            world,
            "h",
            seq,
            7010,
            (
                _own(7010, "run-a", memory=_claim(mib, **extra))
                if extra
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
    before = sorted(path.name for path in (world.booley / "runtime/jobs/slots/memory").iterdir())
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
    after = sorted(path.name for path in (world.booley / "runtime/jobs/slots/memory").iterdir())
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
        "/assets/dashboard.js",
        "/assets/run.js",
        "/",
    ]
    for url, response in assets.items():
        assert response.status_code == 200, url
        assert "http://" not in response.text
        assert "https://" not in response.text
    assert assets["/assets/dashboard.css"].headers["content-type"].startswith("text/css")
    assert "javascript" in assets["/assets/dashboard.js"].headers["content-type"]
    assert "javascript" in assets["/assets/run.js"].headers["content-type"]
    css = assets["/assets/dashboard.css"].text
    assert "url(" not in css
    assert "@import" not in css
    # ADR 0093: match T3 Code's default light and dark theme palette.
    assert "prefers-color-scheme: dark" in css
    for color in ("#fcfcfc", "#0a0a0a", "#1b4ed8", "#346bf1"):
        assert color in css, color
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
        git(world.main, "worktree", "add", "-q", "-b", "t3code/a&b", str(t3), "HEAD")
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
    assert "Which worktree?" in picker.text and "t3code/a&amp;b" in picker.text
    assert "picker-card" in picker.text and "Main checkout" in picker.text
    assert "<ul>" not in picker.text
    assert "detached HEAD" in gone_picker
    assert (picked.status_code, snapshot.status_code) == (200, 200)
    assert 'id="worktree-switch"' in picked.text and 'href="/"' in picked.text
    assert snapshot.json()["header"]["branch"] == "t3code/a&b"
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
    _job(
        world,
        "run-p",
        world.wt,
        target="t_pass",
        report={"criterion_key": "k", "criterion_met": True},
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
    for text in (
        str(world.wt),
        f'title="{html.escape(str(world.wt))}"',
        "wt-path mono",
        "booley/wt",
        "6.0 GiB",
        "position 1",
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
    assert "leak" not in one
    assert "k · met" not in one
    assert "t_new" not in one
    assert one.count(' failed"') == 2
    assert "t_new" in two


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


def test_results_filters_search_and_clear(world, monkeypatch, tmp_path):
    sim_report = {
        "detail": {
            "records": {
                "uart": {"observation_counts": {"functional": {"pass": 2}}, "grade": "pass"}
            }
        }
    }
    lint_report = {"detail": {"total_warnings": 3, "eda_tools": {"lint_rtl": "verilator"}}}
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

    # Also verify search focus itself stays intact across a poll
    focus_probe = _run_page(
        js,
        {
            "search": _search(world.wt),
            "hidden": [
                "results-section",
                "results-clear",
                "results-match-count",
                "results-footer",
            ],
            "responses": [r1, r2],
            "steps": [
                {"toggle": "results-section", "open": True},
                {"focus_id": "results-search"},
                {"input": "results-search", "value": "uart"},
                {"poll": True},
            ],
        },
        tmp_path / "focus",
    )
    assert focus_probe["activeElements"][-1] == "results-search"
    assert focus_probe["views"][-1]["results-search"]["value"] == "uart"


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
