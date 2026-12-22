"""Calls one caller makes back to back share one inline wait (#7701)."""

from __future__ import annotations

import asyncio
import math
import time

import pytest

try:
    import mcp  # noqa: F401
except ImportError:
    pytest.skip("mcp package not installed", allow_module_level=True)

from tests.mcp_tools.test_owned_job_poll import (
    _app,
    _booley_poll,
    _context,
    _gated,
    _run_id_from,
    _text,
)
from tests.time_budget import scaled

B = scaled(1.0)  # the chain budget: the configured inline wait
_LONG_S = math.ceil(scaled(3.0))  # an explicit wait well above the budget
_PAUSE_S = 1.0 + scaled(1.0)  # longer than the 1 s gap between calls of one chain


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("BOOLEY_LOGS_DIR", str(tmp_path / "logs"))
    monkeypatch.setenv("BOOLEY_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setenv("BOOLEY_SLOTS_DIR", str(tmp_path / "jobs" / "slots"))
    monkeypatch.setenv("BOOLEY_MCP_JOB_INLINE_WAIT_SECONDS", str(B))


async def _timed(call):
    start = time.monotonic()
    result = await call
    return _text(result), time.monotonic() - start


def test_back_to_back_calls_share_one_wait(monkeypatch, tmp_path):
    gates = {name: asyncio.Event() for name in "abc"}
    _gated(monkeypatch, gates)
    app, me, them = _app(monkeypatch, tmp_path), _context("t1"), _context("t2")

    async def sim(tag, agent, **extra):
        return await app("sim", {"target": tag, **extra}, None, agent)

    async def scenario():
        first, first_s = await _timed(sim("a", me))
        second, second_s = await _timed(sim("b", me, wait_seconds=_LONG_S))
        free, free_s = await _timed(_booley_poll(app, me, wait=_LONG_S))
        by_id, by_id_s = await _timed(
            _booley_poll(app, me, wait=_LONG_S, run_id=_run_id_from(first))
        )
        other = asyncio.create_task(_timed(sim("c", them)))
        _, spent_s = await _timed(_booley_poll(app, me, wait=_LONG_S))
        _, other_s = await other
        await asyncio.sleep(_PAUSE_S)
        later, later_s = await _timed(
            _booley_poll(app, me, wait=_LONG_S, run_id=_run_id_from(first))
        )
        for gate in gates.values():
            gate.set()
        return (
            first_s,
            second_s,
            free_s,
            by_id_s,
            spent_s,
            other_s,
            later_s,
            (second, free, by_id, later),
        )

    first_s, second_s, free_s, by_id_s, spent_s, other_s, later_s, texts = asyncio.run(scenario())
    assert first_s >= 0.8 * B
    assert second_s < 0.5 * B
    assert first_s + second_s < 1.5 * B
    assert free_s < 0.5 * B and by_id_s < 0.5 * B
    assert spent_s < 0.5 * B
    assert other_s >= 0.8 * B
    assert 0.8 * B <= later_s < 1.5 * B
    assert all("RUNNING" in text for text in texts)


def test_overlapping_calls_share_one_wait(monkeypatch, tmp_path):
    gates = {name: asyncio.Event() for name in "acd"}
    _gated(monkeypatch, gates)
    app, me = _app(monkeypatch, tmp_path), _context()

    async def sim(tag):
        return await _timed(app("sim", {"target": tag}, None, me))

    async def scenario():
        loop = asyncio.get_running_loop()
        start = time.monotonic()
        first = asyncio.create_task(sim("a"))
        await asyncio.sleep(0.5 * B)
        loop.call_later(0.2 * B, gates["d"].set)
        both = asyncio.gather(sim("c"), sim("d"))
        (c_text, _), (d_text, _) = await both
        c_end = time.monotonic() - start
        a_text, a_s = await first
        for gate in gates.values():
            gate.set()
        return a_text, a_s, c_text, c_end, d_text

    a_text, a_s, c_text, c_end, d_text = asyncio.run(scenario())
    assert "RUNNING" in a_text and a_s >= 0.8 * B
    assert "RUNNING" in c_text and c_end <= 1.3 * B
    assert "EXIT_CODE: 0" in d_text and "OUT-d" in d_text
