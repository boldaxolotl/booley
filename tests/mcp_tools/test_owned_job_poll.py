"""Argument-free ``booley_poll`` waits on the Jobs the calling agent started (#2538)."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import socket
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

try:
    from mcp.server import Server
except ImportError:
    pytest.skip("mcp package not installed", allow_module_level=True)

from mcp.types import CallToolResult
from starlette.testclient import TestClient

from booley.core.timefmt import rfc3339_from_datetime, utc_now_rfc3339
from booley.flows import progress_lifecycle
from booley.flows.sim import live_progress
from booley.mcp import _bootstrap, job_lifecycle, job_ownership
from booley.mcp import server as mcp_server
from booley.mcp.agent_thread import AgentThread
from booley.mcp.job_lifecycle import JobLifecycle
from booley.runtime import job_records as jobrec
from booley.runtime.session_paths import session_jobs_dir
from tests import mcp_runner_fake
from tests.flows.test_progress_lifecycle import _write_progress
from tests.mcp_tools.test_mcp_dispatch import _run_id_from
from tests.sharing_error_support import no_retry_delay, sharing_error
from tests.time_budget import hang_guard_s
from tests.uvicorn_support import capture_serving

SERVER = "mcp-stdio:developer:pid:test:1:1"

# PID the fake Job child reports. One above Linux PID_MAX_LIMIT (2**22), so no
# live process owns it: the argv-identity check in ``jobrec.derive_status`` reads
# the real /proc/<pid>/cmdline and finds nothing, instead of judging the fake
# child "recycled" because an unrelated host process holds the PID (#3295).
_FAKE_CHILD_PID = 4_194_305

# Poll window for tests that only need the poll to return once a gate opens.
_POLL_WAIT_S = hang_guard_s()


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("BOOLEY_LOGS_DIR", str(tmp_path / "logs"))
    monkeypatch.setenv("BOOLEY_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setenv("BOOLEY_SLOTS_DIR", str(tmp_path / "jobs" / "slots"))
    monkeypatch.setenv("BOOLEY_MCP_JOB_INLINE_WAIT_SECONDS", "0")  # detach at once
    # No environment knob, and an adopted-Job poll would wait 5 s per tick.
    monkeypatch.setattr(job_lifecycle, "DISK_POLL_TICK_SECONDS", 0.05)


def _caller(thread: str = "t1"):
    """The caller of one agent tab: server identity plus its thread key."""
    return job_ownership.Caller(f"{SERVER}|codex:{thread}")


def _all_text(result: CallToolResult) -> str:
    return "\n".join(block.text for block in result.content)


def _write(run_id: str, *, owner: str | None, status: str = jobrec.STATUS_DONE, **fields) -> str:
    """Persist one Job record in the container jobs root."""
    defaults = {
        "endpoint": "sim",
        "started_at": utc_now_rfc3339(),
        "timeout_s": 60,
        "pid": _FAKE_CHILD_PID,
        "exit_code": 0,
    }
    jobrec.write_record(
        jobrec.JobRecord(run_id=run_id, owner=owner, status=status, **{**defaults, **fields}),
        root=session_jobs_dir(),
    )
    return run_id


def _read(run_id: str) -> jobrec.JobRecord:
    rec = jobrec.read_record(run_id, session_jobs_dir())
    assert rec is not None
    return rec


def _app(monkeypatch, tmp_path) -> _bootstrap.ToolInvoker:
    """The real dispatcher; Job records land in its ``session_jobs_dir()``."""
    from booley.mcp import _job_dispatch

    monkeypatch.setattr(_job_dispatch, "is_pid_alive", lambda _pid: True)  # the fake PID
    return mcp_runner_fake.dispatcher(monkeypatch, tmp_path)


def _context(thread: str | None = "t1", client: str = "codex") -> AgentThread:
    return AgentThread(client, thread)


def _owner(agent: AgentThread) -> str:
    """The owner the dispatcher stamps for *agent* (it derives the same identity)."""
    return job_ownership.caller_for(job_ownership.server_identity(), agent).owner


def _text(payload: CallToolResult) -> str:
    return "\n".join(block.text for block in payload.content)


def _gated(
    monkeypatch, gates: dict[str, asyncio.Event], spawned: asyncio.Event | None = None
) -> None:
    """Fake Job child: finishes once the gate named by its Target is set.

    ``spawned``, when given, is set right after the child reports its PID, so a
    test can wait for the PID to be persisted instead of relying on loop order.
    """

    async def run(cmd, *, on_spawn, **_kwargs):
        on_spawn(_FAKE_CHILD_PID)
        if spawned is not None:
            spawned.set()
        target = jobrec.target_arg(cmd)
        await gates[target].wait()
        return (0, f"OUT-{target}", "", False)

    mcp_runner_fake.install(monkeypatch, run)


async def _submit(app: _bootstrap.ToolInvoker, tag: str, agent: AgentThread) -> str:
    out = await app("sim", {"target": tag}, None, agent)
    return _run_id_from(_text(out))


async def _booley_poll(
    app: _bootstrap.ToolInvoker, agent: AgentThread, wait: float = _POLL_WAIT_S, **arguments
) -> CallToolResult:
    return await asyncio.wait_for(
        app("booley_poll", {"wait_seconds": wait, **arguments}, None, agent),
        timeout=2 * hang_guard_s(),
    )


async def _poll(jobs, caller, wait: float = _POLL_WAIT_S, **arguments):
    """Poll *jobs*, an importer's own ``JobManager``: no public call renders that."""
    from booley.mcp import _job_dispatch

    return await asyncio.wait_for(
        _job_dispatch.dispatch_poll({"wait_seconds": wait, **arguments}, jobs, caller),
        timeout=2 * hang_guard_s(),
    )


def test_first_finished_owned_job_returned_with_other_listed(monkeypatch, tmp_path):
    gates = {"a": asyncio.Event(), "b": asyncio.Event()}
    _gated(monkeypatch, gates)
    app, me = _app(monkeypatch, tmp_path), _context()

    async def scenario():
        run_a, run_b = await _submit(app, "a", me), await _submit(app, "b", me)
        waiting = asyncio.create_task(_booley_poll(app, me))
        await asyncio.sleep(0.1)
        gates["b"].set()
        first = _text(await waiting)
        gates["a"].set()
        second = _text(await _booley_poll(app, me))
        return run_a, run_b, first, second

    run_a, run_b, first, second = asyncio.run(scenario())
    assert f"Result of job {run_b}" in first
    assert "EXIT_CODE: 0" in first
    assert "OUT-b" in first
    assert "Still running" in first
    assert run_a in first
    assert "OUT-a" not in first
    assert "OUT-a" in second
    assert "Never wait with 'sleep'" in first and "Never wait with 'sleep'" not in second


@pytest.mark.parametrize("coverage", [False, True], ids=["plain", "coverage"])
def test_owned_poll_times_out_with_running_list(monkeypatch, tmp_path, coverage):
    gates = {"a": asyncio.Event()}
    _gated(monkeypatch, gates)
    app, me = _app(monkeypatch, tmp_path), _context()

    async def scenario():
        extra = {"coverage": True} if coverage else {}
        run_a = _run_id_from(_text(await app("sim", {"target": "a", **extra}, None, me)))
        payload = await _booley_poll(app, me, wait=1)  # the schema takes whole seconds
        gates["a"].set()
        return run_a, payload

    run_a, payload = asyncio.run(scenario())
    text = mcp_runner_fake.model_view(payload)
    assert payload.structured_content is None
    assert "RUNNING" in text
    assert run_a in text
    assert "no run_id" in text
    assert re.search(r"^Polled at \S+Z\.$", text, re.MULTILINE)
    assert "Never wait with 'sleep'" in text
    assert f"work_dir={Path.cwd()}" in text
    assert "Target a" in text
    assert f"report_root={tmp_path / 'runtime' / 'flow-reports'}" in text
    assert ("before its coverage build has compiled" in text) is coverage


def test_unreadable_sim_progress_does_not_hide_a_finished_result(monkeypatch, tmp_path):
    gates = {"a": asyncio.Event()}
    _gated(monkeypatch, gates)
    app, me = _app(monkeypatch, tmp_path), _context()

    async def scenario():
        run_a = await _submit(app, "a", me)
        reports = tmp_path / "runtime/flow-reports/sim"
        _write_progress(reports / "1/progress.json", run_id=run_a)
        _write_progress(reports / "2/progress.json", run_id="done-1")
        _write("done-1", owner=_owner(me), ended_at="2026-01-01T00:01:00Z")
        no_retry_delay(monkeypatch)
        # No hold on a path reaches the POSIX no-follow open, which takes a bare name.
        real_open = progress_lifecycle.open_regular_nofollow

        def open_unless_held(path):
            if path == reports / "1/progress.json":
                raise sharing_error()
            return real_open(path)

        monkeypatch.setattr(  # boundary: the OS refusing to open one checkpoint
            progress_lifecycle, "open_regular_nofollow", open_unless_held
        )
        text = _text(await _booley_poll(app, me))
        alone = await _booley_poll(app, me, 0, run_id=run_a)
        gates["a"].set()
        return text, alone

    text, alone = asyncio.run(scenario())
    assert "Result of job done-1" in text and "Progress unavailable:" in text
    assert not alone.is_error
    assert "is still in progress" in _text(alone) and "Progress unavailable:" in _text(alone)


def _publish_lanes(path, failed: int, minutes: list[int], stages: str, monkeypatch) -> None:
    """Checkpoint *failed* failures, and one lane since each of *minutes* ago.

    *stages* names the lanes' stages in turn, repeating for the remaining lanes.
    """
    ago = [0]
    monkeypatch.setattr(  # boundary: the clock that stamps when a Test Run started
        live_progress,
        "utc_now_rfc3339",
        lambda: rfc3339_from_datetime(datetime.now(UTC) - timedelta(minutes=ago[0], seconds=5)),
    )
    sink = live_progress.LiveProgressSink(path, path.parent, "sim-live")
    sink.checkpoint(
        progress_lifecycle.progress_document(
            flow="sim",
            run_id="sim-live",
            phase="running",
            targets=["top"],
            completed_targets=[],
            detail={},
        )
    )
    count = live_progress.WorkItemProgress
    lanes = {f"r{age}": count("top", 1) for age in minutes}
    sink.count_test_runs(lanes)
    if failed:
        # The batch, planned after "last", fails first and passes one more Test Run at the end.
        early = tuple(f"f{i}@1" for i in range(failed - 1))
        sink.count_test_runs({"last": count("top", 1), "batch": count("top", failed)})
        sink.count_test_runs({"batch": count("top", failed, failed - 1, early)})
        sink.count_test_runs({"last": count("top", 1, 1, (f"f{failed - 1}@1",))})
        sink.count_test_runs({"batch": count("top", failed, failed, early)})
    names = stages.split()
    for index, (key, age) in enumerate(zip(lanes, minutes, strict=True)):
        ago[0], stage = age, names[index % len(names)]
        sink.observe(live_progress.AttemptScope("top", key), stage, None, "", None)
        if stage == "executing":
            sink.run_test(key, "top", f"{key}@1")


@pytest.mark.parametrize(
    ("failed", "minutes", "stages", "line"),
    [
        (
            7,
            [3, 50, 1, 12, 4],
            "executing",
            "8 of 13 Test Runs finished, 7 failed (f2@1, f3@1, f4@1, f5@1, f6@1 and 2 more); "
            "running: r50@1 (50 min), r12@1 (12 min), r4@1 (4 min) and 2 more.",
        ),
        (0, [0], "building", "0 of 1 Test Runs finished, 0 failed; building top."),
        (0, [0], "preparing", "0 of 1 Test Runs finished, 0 failed; preparing top."),
        (0, [1, 0], "preparing building", "0 of 2 Test Runs finished, 0 failed; building top."),
    ],
    ids=["limits", "building", "preparing", "build-first"],
)
def test_poll_names_failed_and_running_test_runs(
    monkeypatch, tmp_path, failed, minutes, stages, line
):
    app, me = _app(monkeypatch, tmp_path), _context()
    _write("sim-live", owner=_owner(me), status="running", exit_code=None)
    path = tmp_path / "runtime/flow-reports/sim/1/progress.json"
    _publish_lanes(path, failed, minutes, stages, monkeypatch)

    for poll in ({}, {"run_id": "sim-live"}):
        assert f"Progress: {line}" in _text(asyncio.run(_booley_poll(app, me, 0, **poll)))


@pytest.mark.parametrize("runs", [[], {"total": 1}], ids=["not-an-object", "missing-counts"])
def test_malformed_test_run_counts_do_not_fail_the_poll(monkeypatch, tmp_path, runs):
    app, me = _app(monkeypatch, tmp_path), _context()
    _write("sim-live", owner=_owner(me), status="running", exit_code=None)
    path = tmp_path / "runtime/flow-reports/sim/1/progress.json"
    _publish_lanes(path, 0, [0], "building", monkeypatch)
    document = json.loads(path.read_text(encoding="utf-8")) | {"test_runs": runs}
    path.write_text(json.dumps(document), encoding="utf-8")

    for poll in ({}, {"run_id": "sim-live"}):
        result = asyncio.run(_booley_poll(app, me, 0, **poll))
        assert not result.is_error
        assert "Progress unavailable: malformed Test Run counts." in _text(result)


def test_unread_finished_job_returns_immediately(monkeypatch, tmp_path):
    app, me = _app(monkeypatch, tmp_path), _context()
    _write("done-1", owner=_owner(me), ended_at="2026-01-01T00:01:00Z")

    first = _text(asyncio.run(_booley_poll(app, me, wait=270)))
    stamped = _read("done-1").read_at
    again = asyncio.run(_booley_poll(app, me, wait=270))

    assert "Result of job done-1" in first
    assert stamped is not None
    assert "NOTHING TO WAIT FOR" in _text(again)
    assert not again.is_error
    assert _read("done-1").read_at == stamped


def test_inline_completion_counts_as_read(monkeypatch, tmp_path):
    async def run(cmd, *, on_spawn, **_kwargs):
        on_spawn(_FAKE_CHILD_PID)
        return (0, "FAST", "", False)

    mcp_runner_fake.install(monkeypatch, run)
    monkeypatch.setenv("BOOLEY_MCP_JOB_INLINE_WAIT_SECONDS", str(hang_guard_s()))
    app, me = _app(monkeypatch, tmp_path), _context()

    async def scenario():
        inline = _text(await app("sim", {"target": "x"}, None, me))
        return inline, _text(await _booley_poll(app, me, wait=0))

    inline, text = asyncio.run(scenario())
    assert "FAST" in inline
    assert "NOTHING TO WAIT FOR" in text
    (rec,) = jobrec.list_records(session_jobs_dir())
    assert rec.read_at is not None


def test_job_owner_separates_tabs_and_scopes(monkeypatch):
    tab_1 = job_ownership.job_owner(SERVER, AgentThread("codex", "t1"))
    tab_2 = job_ownership.job_owner(SERVER, AgentThread("codex", "t2"))
    claude = job_ownership.job_owner(SERVER, AgentThread("claude", "t1"))
    assert len({tab_1, tab_2, claude, SERVER}) == 4
    assert job_ownership.job_owner(SERVER, AgentThread("claude", None)) == SERVER
    assert job_ownership.job_owner(SERVER, None) == SERVER

    developer = job_ownership.server_identity()
    monkeypatch.setenv("BOOLEY_NESTED_AGENT", "1")
    assert job_ownership.server_identity() != developer
    monkeypatch.setattr(job_ownership.os, "getppid", lambda: 0)
    assert ":self:" in job_ownership.server_identity()


def test_non_owner_read_keeps_owner_unread(monkeypatch, tmp_path):
    app, me, other = _app(monkeypatch, tmp_path), _context(), _context("t2")
    _write("mine", owner=_owner(me), ended_at="2026-01-01T00:01:00Z")

    seen = _text(asyncio.run(_booley_poll(app, other, run_id="mine")))
    unread = _read("mine").read_at
    owned = _text(asyncio.run(_booley_poll(app, me)))

    assert "EXIT_CODE: 0" in seen
    assert unread is None
    assert "Result of job mine" in owned
    assert _read("mine").read_at is not None


def test_adopted_job_keeps_owner_across_restart(monkeypatch, tmp_path):
    gates = {"a": asyncio.Event()}
    spawned = asyncio.Event()
    _gated(monkeypatch, gates, spawned)
    me = _context()
    first_server = _app(monkeypatch, tmp_path)

    # Orderings this test controls explicitly (no event-loop or timing luck):
    #  1. the first server's child has spawned and its PID is on disk before the
    #     "restart" (Python 3.11 and 3.12+ schedule the job task differently);
    #  2. the fake child is alive for the first poll and dead at reconciliation,
    #     which reads the real process table.
    async def scenario():
        run_id = await _submit(first_server, "a", me)
        await asyncio.wait_for(spawned.wait(), timeout=hang_guard_s())
        before_restart = _read(run_id)
        restarted = _app(monkeypatch, tmp_path)
        listed = _text(await _booley_poll(restarted, me, wait=0))
        unread_before_reconcile = _read(run_id).read_at is None
        JobLifecycle().reconcile_orphaned()
        finished = _text(await _booley_poll(restarted, me, wait=0))
        return run_id, before_restart, listed, unread_before_reconcile, finished, _read(run_id)

    run_id, before_restart, listed, unread_before_reconcile, finished, stored = asyncio.run(
        scenario()
    )
    assert before_restart.pid == _FAKE_CHILD_PID
    assert before_restart.status == jobrec.STATUS_RUNNING
    # Listed as running, not handed back early as a result of a "recycled" PID.
    assert listed.startswith("RUNNING:")
    assert run_id in listed
    assert unread_before_reconcile
    assert f"Result of job {run_id}" in finished
    assert stored.owner == _owner(me)
    assert stored.read_at is not None


@pytest.mark.parametrize("client", ["claude", "codex"])
def test_argument_free_poll_finds_the_threads_jobs(monkeypatch, tmp_path, client):
    gates = {"a": asyncio.Event()}
    gates["a"].set()
    _gated(monkeypatch, gates)
    app = _app(monkeypatch, tmp_path)

    async def scenario():
        run_id = await _submit(app, "a", _context("th-1", client))
        other_thread = _text(await _booley_poll(app, _context("th-2", client)))
        return run_id, other_thread, _text(await _booley_poll(app, _context("th-1", client)))

    run_id, other_thread, same_thread = asyncio.run(scenario())
    assert "NOTHING TO WAIT FOR" in other_thread and run_id not in other_thread
    assert f"Result of job {run_id}" in same_thread
    assert (_read(run_id).client, _read(run_id).thread) == (client, "th-1")


def _stub_http_server(monkeypatch, build=None, *, real_app=False):
    """Stub everything but the bind and announcement of ``_run_http``; return the served list.

    ``real_app`` keeps the app the listener really serves instead of a placeholder.
    """
    from booley.mcp import _protocol_handlers

    # Private seams: ``_run_http`` is the HTTP entry ``main()`` calls only after the
    # container, proxy and scratch guards, so no public call reaches it alone.
    monkeypatch.setattr(_protocol_handlers, "interactive_session_id", lambda: "box")
    monkeypatch.setattr(mcp_server, "_maybe_configure_job_logs_dir", lambda: None)
    monkeypatch.setattr(mcp_server, "_load_agent_settings_from_toml", lambda: None)
    monkeypatch.setattr(mcp_server, "_build_server", build or (lambda *_a, **_k: (object(), [])))
    monkeypatch.setattr(mcp_server.handle_pruning, "prune_at_start", lambda: None)
    if not real_app:
        monkeypatch.setattr(mcp_server, "_streamable_http_app", lambda _server, _catalog: object())
    return capture_serving(monkeypatch)


def test_http_server_passes_stable_owner(monkeypatch, caplog):
    assert job_ownership.http_server_identity("box", 8765) == job_ownership.http_server_identity(
        "box", 8765
    )
    assert job_ownership.http_server_identity("box", 8765) != job_ownership.http_server_identity(
        "box", 8766
    )

    seen: dict[str, object] = {}

    def build(lifetime, *, server_identity=None):
        seen["identity"] = server_identity
        return Server("owner-test"), []

    served = _stub_http_server(monkeypatch, build, real_app=True)

    with caplog.at_level(logging.INFO, logger="booley.mcp.server"):
        mcp_server._run_http(0)  # private: see _stub_http_server

    assert seen["identity"] == job_ownership.http_server_identity("box", 0)
    ((app, (host, port)),) = served
    assert host == "127.0.0.1"
    assert port != 0
    # The one loopback listener also answers Booley's identity route.
    identity = TestClient(app, base_url=f"http://127.0.0.1:{port}").get("/.well-known/booley/mcp")
    assert identity.json()["server"] == "booley-mcp"
    assert f"Interactive MCP server (HTTP) on 127.0.0.1:{port}" in caplog.messages


def test_http_server_on_a_held_port_exits_2_without_announcing(monkeypatch, caplog, capsys):
    served = _stub_http_server(monkeypatch)
    with socket.socket() as holder:
        holder.bind(("127.0.0.1", 0))
        holder.listen()
        port = holder.getsockname()[1]

        with (
            caplog.at_level(logging.INFO, logger="booley.mcp.server"),
            pytest.raises(SystemExit) as stop,
        ):
            mcp_server._run_http(port)  # private: see _stub_http_server

    assert stop.value.code == 2
    err = capsys.readouterr().err
    assert f"127.0.0.1:{port}" in err
    assert "--port" in err
    assert "Interactive MCP server" not in caplog.text
    assert served == []


def _write_pre_owner(**fields) -> None:
    """A record as written before owners existed, still carrying the retired caller key."""
    _write("old-job", owner=None, **fields)
    path = session_jobs_dir() / "old-job.json"
    record = json.loads(path.read_bytes())
    path.write_bytes(json.dumps({**record, "session_key": "worktree:k"}).encode())


def test_record_without_owner_is_reached_only_by_run_id(monkeypatch, tmp_path):
    app, me = _app(monkeypatch, tmp_path), _context(None)
    _write_pre_owner(status=jobrec.STATUS_RUNNING)

    running = _text(asyncio.run(_booley_poll(app, me, wait=0)))
    by_id = _text(asyncio.run(_booley_poll(app, me, run_id="old-job", wait=0)))
    _write_pre_owner(ended_at=utc_now_rfc3339())
    done = _text(asyncio.run(_booley_poll(app, me, wait=0)))
    done_by_id = _text(asyncio.run(_booley_poll(app, me, run_id="old-job", wait=0)))

    assert "NOTHING TO WAIT FOR" in running
    assert "old-job" in by_id
    assert "NOTHING TO WAIT FOR" in done
    assert "EXIT_CODE: 0" in done_by_id
