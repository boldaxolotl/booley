"""Startup-only MCP catalog discovery, schema-worker isolation, and boundary validation."""

from __future__ import annotations

import asyncio
import os
import re
import time
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from mcp import Client, MCPError

from booley.core.booley_dir import reset_cache
from booley.mcp import _bootstrap, _job_dispatch, server
from tests import mcp_runner_fake
from tests.time_budget import hang_guard_s, scaled


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    directory = tmp_path / ".booley"
    directory.mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("BOOLEY_DIR", str(directory))
    monkeypatch.setenv("BOOLEY_LOGS_DIR", str(tmp_path / "logs"))
    monkeypatch.setenv("BOOLEY_RUNTIME_DIR", str(tmp_path / "runtime"))
    for name in ("BOOLEY_NESTED_AGENT", "BOOLEY_MCP_TOOLS", "BOOLEY_COVERAGE_RECORD"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("BOOLEY_MCP_DEVELOPER_AGENT", "1")
    # Startup reconciles orphaned jobs of the real Project; these tests have none.
    monkeypatch.setattr(_job_dispatch, "reconcile_orphaned_jobs", lambda: None)
    reset_cache()
    yield directory
    reset_cache()


def write_endpoint(
    directory: Path,
    name: str = "local_check",
    *,
    family: str = "McpTool",
    option: str = "first",
    required: bool = False,
) -> Path:
    custom = directory / "mcp_tools"
    custom.mkdir(exist_ok=True)
    imports = {
        "McpTool": "booley.mcp.base",
        "BooleyFlow": "booley.flows.base",
        "Specialist": "booley.specialists.specialist",
    }
    path = custom / f"{name}.py"
    req = ", required=True" if required else ""
    path.write_text(
        f"from {imports[family]} import {family}\n"
        f"class Local({family}):\n"
        f"    name = {name!r}\n"
        "    description = 'Local capability'\n"
        "    def _add_args(self, parser):\n"
        f"        parser.add_argument('--{option}'{req}, help='Current option')\n"
        "    def _run(self, args): pass\n"
        "    def _build_prompt(self, args): return ''\n"
        "    def _interpret_output(self, output, args): pass\n",
        encoding="utf-8",
        newline="\n",
    )
    return path


def build_server():
    # server.py exposes no public builder; main() only runs the stdio transport.
    return server._build_server()


def build_catalog():
    # No public builder either: the startup application is assembled here.
    return _bootstrap.build_mcp_catalog(server._McpLifetime(None, None))


@asynccontextmanager
async def live_client(sdk):
    """Expose assertion failures after the SDK's task-group teardown completes."""
    failure = None
    try:
        async with Client(sdk, mode="2026-07-28") as client:
            yield client
    except* AssertionError as group:
        failure = group
    if failure is not None:
        while isinstance(failure, BaseExceptionGroup):
            assert len(failure.exceptions) == 1
            failure = failure.exceptions[0]
        raise failure from None


async def tools(client):
    return {item.name: item for item in (await client.list_tools()).tools}


def _extract_run_id(result) -> str | None:
    structured = getattr(result, "structured_content", None)
    if isinstance(structured, dict) and isinstance(structured.get("run_id"), str):
        return structured["run_id"]
    text = "\n".join(getattr(block, "text", "") for block in result.content)
    match = re.search(r"run_id=([A-Za-z0-9_-]+)", text)
    return match.group(1) if match else None


async def _settle_background_job(client, result) -> None:
    run_id = _extract_run_id(result)
    assert run_id is not None, f"expected background job run_id in {result.content!r}"
    polled = await client.call_tool(
        "booley_poll", {"run_id": run_id, "wait_seconds": min(hang_guard_s(), 270)}
    )
    assert polled.content


def test_worker_timeout_reaps_importer_and_descendants(project: Path, monkeypatch) -> None:
    from types import SimpleNamespace

    from booley.mcp import catalog_worker

    path = write_endpoint(project)
    pid_file = project / "worker-pids"
    path.write_text(
        "import os, subprocess, sys, time\nfrom pathlib import Path\n"
        "print('importer timeout diagnostic', flush=True)\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\n"
        f"Path({str(pid_file)!r}).write_text(str(os.getpid()) + ' ' + str(child.pid))\n"
        "time.sleep(120)\n" + path.read_text(encoding="utf-8"),
        encoding="utf-8",
        newline="\n",
    )
    ready_at = None

    def discovery_time():
        nonlocal ready_at
        now = time.monotonic()
        if pid_file.exists():
            ready_at = ready_at or now
            return now + catalog_worker.DISCOVERY_TIMEOUT_SECONDS
        return now

    # Expire discovery only after the real importer has spawned its child.
    # The production deadline still independently bounds importer startup.
    monkeypatch.setattr(catalog_worker, "time", SimpleNamespace(monotonic=discovery_time))
    started = time.monotonic()
    with pytest.raises(RuntimeError, match="timed out") as failure:
        catalog_worker.run_schema_worker({"local_check": path})
    assert "importer timeout diagnostic" in str(failure.value)
    assert pid_file.exists()
    assert ready_at is not None
    assert ready_at - started < catalog_worker.DISCOVERY_TIMEOUT_SECONDS
    # Two taskkill calls (10s each), 0.2s grace, and a 5s reap are bounded.
    assert time.monotonic() - ready_at < scaled(26)
    for pid in pid_file.read_text(encoding="utf-8").split():
        assert_worker_pid_stopped(pid)


# Upper bound for a queued SIGKILL to take effect on a loaded host; it scales
# with the load factor and is only spent when the process lingers.
_KILL_LANDS_SECONDS = scaled(5)


def assert_worker_pid_stopped(pid: str) -> None:
    import csv

    from tests.subprocess_budget import run_bounded_child

    if os.name == "nt":
        result = run_bounded_child(
            ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"], check=True
        )
        assert all(len(row) < 2 or row[1] != pid for row in csv.reader(result.stdout.splitlines()))
    else:
        # killpg() returns once SIGKILL is queued, not once the target has
        # exited: under CPU load a killed grandchild can still be runnable
        # ("R") for a moment before it becomes a zombie or vanishes. The worker
        # cannot reap it (it is not the worker's child), so wait for the kill to
        # land. A process that never stops still fails after the deadline.
        deadline = time.monotonic() + _KILL_LANDS_SECONDS
        while (state := _proc_state(pid)) not in (None, "Z"):
            assert time.monotonic() < deadline, f"pid {pid} still in state {state!r}"
            time.sleep(0.01)


def _proc_state(pid: str) -> str | None:
    """Return the /proc state letter of *pid*, or None once it has vanished."""
    # A stopped process may vanish while we look at it: before open() gives
    # FileNotFoundError, between open() and read() gives ProcessLookupError.
    try:
        stat_text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except (FileNotFoundError, ProcessLookupError):
        return None
    # The state field follows the (possibly paren-laden) comm; "Z" is a zombie.
    return stat_text.rsplit(")", 1)[1].split()[0]


def test_duplicate_custom_names_reject_startup(project: Path) -> None:
    first = write_endpoint(project, "first")
    second = write_endpoint(project, "second")
    second.write_text(
        second.read_text(encoding="utf-8").replace("name = 'second'", "name = 'first'"),
        encoding="utf-8",
        newline="\n",
    )
    with pytest.raises(ValueError, match="Duplicate"):
        build_catalog()

    first.unlink()
    second.unlink()
    write_endpoint(project, "sim")
    with pytest.raises(ValueError, match="Duplicate"):
        build_catalog()


def test_disabled_duplicate_custom_flows_do_not_reject_startup(project: Path) -> None:
    for name in ("one", "two"):
        path = write_endpoint(project, name, family="BooleyFlow")
        path.write_text(
            path.read_text(encoding="utf-8").replace(f"name = {name!r}", "name = 'local'"),
            encoding="utf-8",
            newline="\n",
        )
    config = project / "booley.toml"
    config.write_bytes(b"[flows.local]\nenabled = false\n")
    application, _, _ = build_catalog()
    names = {item.name for item in application.list_tools()}
    assert "sim" in names
    assert "local" not in names

    config.write_bytes(b"[flows.local]\nenabled = true\n")
    with pytest.raises(ValueError, match="Duplicate"):
        build_catalog()


def test_server_start_refuses_an_invalid_features_table(project: Path, feature_flags) -> None:
    from booley.config.feature_flags import FeatureConfigError

    feature_flags.register("test-flag")
    (project / "booley.toml").write_bytes(b'[features]\nenable = ["ghost"]\n')

    with pytest.raises(FeatureConfigError, match="ghost"):
        _bootstrap.validate_features()
    assert _bootstrap.exposure().features == frozenset()


def test_startup_refuses_retired_custom_directory(project: Path) -> None:
    (project / "tools").mkdir()
    with pytest.raises(RuntimeError, match="retired"):
        build_catalog()


def test_request_time_project_boundary_validation_without_catalog_refresh(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mcp_runner_fake.install(monkeypatch)
    sdk, _ = build_server()

    async def exercise() -> None:
        async with live_client(sdk) as client:
            assert "sim" in await tools(client)
            retired = project / "tools"
            retired.mkdir()
            with pytest.raises(MCPError):
                await client.list_tools()
            with pytest.raises(MCPError):
                await client.call_tool("sim", {"target": "smoke"})
            assert (await client.call_tool("booley_poll", {"run_id": "absent"})).content
            assert (await client.call_tool("booley_cancel", {"run_id": "absent"})).content
            retired.rmdir()
            assert "sim" in await tools(client)

            marker = project.parent / ".booley_project"
            marker.mkdir()
            with pytest.raises(MCPError):
                await client.list_tools()
            with pytest.raises(MCPError):
                await client.call_tool("sim", {"target": "smoke"})
            marker.rmdir()
            assert "sim" in await tools(client)

            monkeypatch.setenv("BOOLEY_PROJECT_DIR", str(project))
            with pytest.raises(MCPError):
                await client.list_tools()
            with pytest.raises(MCPError):
                await client.call_tool("sim", {"target": "smoke"})
            monkeypatch.delenv("BOOLEY_PROJECT_DIR")
            assert "sim" in await tools(client)

            write_endpoint(project, "later_flow")
            (project / "booley.toml").write_bytes(b"[flows.sim]\nenabled = false\n")
            listed = await tools(client)
            assert "later_flow" not in listed, (
                "request-time boundary validation must not refresh the catalog"
            )
            assert "sim" in listed

    asyncio.run(exercise())


async def _assert_server_one(client, calls: list[mcp_runner_fake.RunnerCall]) -> None:
    listed = await tools(client)
    assert "initial_flow" in listed, "running server must keep startup custom flow"
    assert "first" in listed["initial_flow"].input_schema["properties"], (
        "running server must keep startup custom flow schema"
    )
    assert "second" not in listed["initial_flow"].input_schema["properties"]
    assert "removed_flow" in listed
    assert "added_flow" not in listed, "running server must not pick up new custom flows"
    assert "sim" in listed and "verbose" in listed["sim"].input_schema["properties"]
    assert "reviewer" in listed
    assert "booley_review" not in listed

    with pytest.raises(MCPError, match="Unknown MCP tool"):
        await client.call_tool("added_flow", {})
    with pytest.raises(MCPError, match="Unknown MCP tool"):
        await client.call_tool("booley_review", {})

    ok_initial = await client.call_tool("initial_flow", {"target": "smoke", "first": "ok"})
    assert not ok_initial.is_error
    assert "--first" in calls[-1].cmd and "ok" in calls[-1].cmd
    bad_initial = await client.call_tool("initial_flow", {"target": "smoke", "second": "ok"})
    assert bad_initial.is_error

    ok_removed = await client.call_tool("removed_flow", {"target": "smoke"})
    assert not ok_removed.is_error
    ok_sim = await client.call_tool("sim", {"target": "smoke", "verbose": True})
    assert not ok_sim.is_error
    ok_reviewer = await client.call_tool("reviewer", {})
    assert not ok_reviewer.is_error


async def _assert_server_two(
    client, config: Path, calls: list[mcp_runner_fake.RunnerCall]
) -> None:
    listed = await tools(client)
    assert "added_flow" in listed
    assert "second" in listed["initial_flow"].input_schema["properties"]
    assert "first" not in listed["initial_flow"].input_schema["properties"]
    assert "removed_flow" not in listed
    assert "sim" not in listed
    assert "reviewer" not in listed
    assert "booley_review" in listed

    assert not (await client.call_tool("added_flow", {"target": "smoke"})).is_error
    assert not (
        await client.call_tool("initial_flow", {"target": "smoke", "second": "ok"})
    ).is_error
    assert (await client.call_tool("initial_flow", {"target": "smoke", "first": "ok"})).is_error
    for missing in ("removed_flow", "sim", "reviewer"):
        with pytest.raises(MCPError, match="Unknown MCP tool"):
            await client.call_tool(missing, {})

    before = len(calls)
    review_result = await client.call_tool("booley_review", {})
    assert not review_result.is_error
    await _settle_background_job(client, review_result)
    assert len(calls) > before and "review" in calls[-1].cmd

    # Turning reviewed-commits off while running must not hide or break booley_review until restart.
    config.write_bytes(
        b"[flows.sim]\nenabled = false\n[specialists.reviewer]\nenabled = false\n"
        b'[features]\nenable = ["sim-verbose-removal"]\n'
    )
    assert "booley_review" in await tools(client)
    before = len(calls)
    still_review = await client.call_tool("booley_review", {})
    assert not still_review.is_error
    await _settle_background_job(client, still_review)
    assert len(calls) > before and "review" in calls[-1].cmd


async def _assert_server_three(client, config: Path) -> None:
    listed = await tools(client)
    assert "booley_review" not in listed
    with pytest.raises(MCPError, match="Unknown MCP tool"):
        await client.call_tool("booley_review", {})
    assert "sim" in listed and "verbose" not in listed["sim"].input_schema["properties"]
    refused = await client.call_tool("sim", {"target": "smoke", "verbose": True})
    assert refused.is_error and "'verbose' was unexpected" in refused.content[0].text

    # Turning sim-verbose-removal off while running must keep the startup schema until restart.
    config.write_bytes(b"[flows.sim]\nenabled = true\n")
    assert "verbose" not in (await tools(client))["sim"].input_schema["properties"]
    still_refused = await client.call_tool("sim", {"target": "smoke", "verbose": True})
    assert still_refused.is_error and "'verbose' was unexpected" in still_refused.content[0].text


def test_running_server_keeps_startup_catalog_until_restart(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = mcp_runner_fake.install(monkeypatch)
    config = project / "booley.toml"
    config.write_bytes(b"[flows.sim]\nenabled = true\n[specialists.reviewer]\nenabled = true\n")
    write_endpoint(project, "initial_flow", family="BooleyFlow", option="first", required=True)
    removed_path = write_endpoint(project, "removed_flow", family="BooleyFlow", option="first")

    sdk1, _ = build_server()

    async def exercise() -> None:
        async with live_client(sdk1) as client1:
            write_endpoint(project, "added_flow", family="BooleyFlow", option="first")
            write_endpoint(
                project, "initial_flow", family="BooleyFlow", option="second", required=True
            )
            removed_path.unlink()
            config.write_bytes(
                b"[flows.sim]\nenabled = false\n"
                b"[specialists.reviewer]\nenabled = false\n"
                b'[features]\nenable = ["reviewed-commits", "sim-verbose-removal"]\n'
            )
            await _assert_server_one(client1, calls)

        sdk2, _ = build_server()
        async with live_client(sdk2) as client2:
            await _assert_server_two(client2, config, calls)

        config.write_bytes(
            b'[flows.sim]\nenabled = true\n[features]\nenable = ["sim-verbose-removal"]\n'
        )
        sdk3, _ = build_server()
        async with live_client(sdk3) as client3:
            await _assert_server_three(client3, config)

    asyncio.run(exercise())
