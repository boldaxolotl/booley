"""`booley dashboard`: the trace-info and window routes, behind the `waveform-view` flag."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from booley.bwave import sessions
from booley.config.feature_flags import enabled_features
from tests.bwave.native_binary import fake_native_binary
from tests.bwave.session_store_support import isolate_temporary_store
from tests.conftest import MINIMAL_FST_BYTES, symlink_or_skip
from tests.harness import test_dashboard_web as web_tests
from tests.harness.test_dashboard_web import _web

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")

world = web_tests.world

FLAG = "waveform-view"
WINDOW = {"start": 10, "end": 20, "columns": 3, "rows": []}
LISTING = {
    "data": {
        "scope_prefix": "tb",
        "root_scopes": ["tb"],
        "signal_count": 3,
        "total_ticks": 200,
        "time_unit": "10ps",
        "signals": [
            {"name": "clk", "width": 1, "var_type": "wire"},
            {"name": "dut.data[7:0]", "width": 8, "var_type": "wire"},
            {"name": "gen[0].x", "width": 4, "var_type": "wire"},
        ],
    }
}


def _client(world, feature_flags, *, on=True) -> TestClient:
    if on:
        feature_flags.enable(world.booley, FLAG)
    app = _web().create_app(
        world.main,
        world.booley,
        proc_root=world.proc,
        cgroup=world.cgroup,
        features=enabled_features(world.main),
    )
    return TestClient(app, base_url="http://127.0.0.1:8090")


def _engine(tmp_path, monkeypatch):
    fake = fake_native_binary(tmp_path / "engine", monkeypatch)
    fake.answer("list", stdout=json.dumps(LISTING))
    fake.answer("window", stdout=json.dumps(WINDOW))
    return fake


def _named(checkout: Path, name: str = "sim/trace.fst", *, write: bool = True) -> Path:
    """A trace the checkout's own sessions name."""
    trace = checkout / name
    trace.parent.mkdir(parents=True, exist_ok=True)
    if write:
        trace.write_bytes(MINIMAL_FST_BYTES)
    sessions.register_trace(trace, "a", store=sessions.session_store(checkout))
    return trace


def _target_directory(world, name: str = "uart") -> Path:
    """The directory of one Target in the invocation of ``_recorded``'s Job."""
    reports = world.booley / "job_logs" / "sess1" / ".runtime" / "flow-reports"
    return reports / "sim" / "run-1" / "targets" / name


def _projection(target: Path, *traces: str | None) -> None:
    """Publish a Target's ``simulation.json`` with one ``tests`` row per trace."""
    rows = [{"name": f"t{index}", "trace": trace} for index, trace in enumerate(traces)]
    target.mkdir(parents=True, exist_ok=True)
    (target / "simulation.json").write_bytes(json.dumps({"tests": rows}).encode())


def _recorded(world, checkout: Path) -> Path:
    """A trace a Test Run of one of the checkout's finished Simulation Jobs recorded."""
    web_tests._job(world, "run-1", checkout, report={})
    target = _target_directory(world)
    trace = target / "trace.fst"
    _projection(target, None, trace.name)
    trace.write_bytes(MINIMAL_FST_BYTES)
    (target.parent / "unfinished").mkdir()  # a Target with no simulation.json yet names nothing
    return trace


def _session(world, checkout: Path) -> Path:
    return _named(checkout)


_NAMERS = pytest.mark.parametrize("name", [_session, _recorded], ids=["session", "job"])


def _info(client, worktree, trace, rows=("tb.clk",), **headers):
    params = {"worktree": str(worktree), "row": list(rows)}
    if trace is not None:
        params["trace"] = str(trace)
    return client.get("/api/waveform/info", params=params, headers=headers)


def _window(
    client, worktree, trace, *, view="v", rows=("tb.clk%h",), ticks="10:20", columns=3, **headers
):
    params = {"worktree": str(worktree), "trace": str(trace), "view": view, "row": list(rows)}
    params |= {"ticks": ticks, "columns": str(columns)}
    return client.get("/api/waveform/window", params=params, headers=headers)


def _point(client, worktree, trace, *, view="v", rows=("tb.clk%h",), tick="10", **headers):
    params = {"worktree": str(worktree), "trace": str(trace), "view": view, "row": list(rows)}
    if tick is not None:
        params["tick"] = str(tick)
    return client.get("/api/waveform/point", params=params, headers=headers)


_ALL_ROUTES = pytest.mark.parametrize(
    "send", [_info, _window, _point], ids=["info", "window", "point"]
)


@pytest.mark.parametrize("which", ["main", "linked"])
@_NAMERS
def test_point_returns_exact_value_at_tick_for_a_session_or_job_trace(
    world, feature_flags, tmp_path, monkeypatch, which, name
):
    fake = fake_native_binary(tmp_path / "engine", monkeypatch)

    def _row(
        name: str, width: int, bits: str | None, value: str, changes: list[dict[str, object]]
    ) -> dict[str, object]:
        return {
            "name": name,
            "width": width,
            "initial": {"bits": bits, "value": value},
            "changes": changes,
        }

    u64_max = (1 << 64) - 1
    fake.answer(
        "window",
        "--time=12t:13t",
        stdout=json.dumps(
            {
                "start": 12,
                "end": 13,
                "columns": 1,
                "rows": [
                    _row(
                        "tb.clk",
                        1,
                        "1",
                        "1",
                        [{"tick": 13, "count": 1, "bits": "0", "value": "0"}],
                    ),
                    _row("tb.temp", 0, None, "1.5", []),
                ],
            }
        ),
    )
    fake.answer(
        "window",
        f"--time={u64_max - 1}t:{u64_max}t",
        stdout=json.dumps(
            {
                "start": u64_max - 1,
                "end": u64_max,
                "columns": 1,
                "rows": [
                    _row(
                        "tb.clk",
                        1,
                        "0",
                        "0",
                        [{"tick": u64_max, "count": 1, "bits": "1", "value": "1"}],
                    ),
                    _row("tb.temp", 0, None, "2.5", []),
                ],
            }
        ),
    )
    checkout = world.main if which == "main" else world.wt
    trace = name(world, checkout)

    with _client(world, feature_flags) as client:
        response = _point(client, checkout, trace, rows=["tb.clk%b", "tb.temp%h"], tick=12)
        at_end = _point(client, checkout, trace, rows=["tb.clk%b", "tb.temp%h"], tick=u64_max)

    assert response.status_code == 200, response.text
    assert response.json() == {
        "tick": 12,
        "rows": [
            {"name": "tb.clk", "width": 1, "bits": "1", "value": "1"},
            {"name": "tb.temp", "width": 0, "bits": None, "value": "1.5"},
        ],
    }
    assert at_end.status_code == 200, at_end.text
    assert at_end.json() == {
        "tick": u64_max,
        "rows": [
            {"name": "tb.clk", "width": 1, "bits": "1", "value": "1"},
            {"name": "tb.temp", "width": 0, "bits": None, "value": "2.5"},
        ],
    }
    first, second = fake.calls()
    assert first.args == [
        "window",
        "--signals=tb.clk%b",
        "--signals=tb.temp%h",
        "--time=12t:13t",
        "--columns=1",
        "--",
        str(trace.resolve()),
    ]
    assert second.args[-4:] == [
        f"--time={u64_max - 1}t:{u64_max}t",
        "--columns=1",
        "--",
        str(trace.resolve()),
    ]


@pytest.mark.parametrize("which", ["main", "linked"])
@_NAMERS
def test_window_answers_for_a_trace_a_session_or_job_names(
    world, feature_flags, tmp_path, monkeypatch, which, name
):
    fake = _engine(tmp_path, monkeypatch)
    checkout = world.main if which == "main" else world.wt
    trace = name(world, checkout)

    with _client(world, feature_flags) as client:
        response = _window(client, checkout, trace, rows=["tb.clk%h", "tb.dut.data[7:0]%b"])

    assert response.status_code == 200, response.text
    assert response.json() == WINDOW
    (call,) = fake.calls()
    assert call.args == [
        "window",
        "--signals=tb.clk%h",
        "--signals=tb.dut.data[7:0]%b",
        "--time=10t:20t",
        "--columns=3",
        "--",
        str(trace.resolve()),
    ]


@pytest.mark.parametrize("which", ["main", "linked"])
@_NAMERS
def test_trace_info_answers_for_a_trace_a_session_or_job_names(
    world, feature_flags, tmp_path, monkeypatch, which, name
):
    fake = _engine(tmp_path, monkeypatch)
    checkout = world.main if which == "main" else world.wt
    trace = name(world, checkout)
    rows = ["tb.gen[0].x", "tb.dut.data[7:0]", "tb.clk", "tb.gone"]

    with _client(world, feature_flags) as client:
        response = _info(client, checkout, trace, rows)

    widths = [4, 8, 1, None]
    assert response.status_code == 200, response.text
    assert response.json() == {
        "time_unit": "10ps",
        "end_tick": 200,
        "rows": [{"name": n, "width": w} for n, w in zip(rows, widths, strict=True)],
    }
    (call,) = fake.calls()
    assert call.args[-2:] == ["--", str(trace.resolve())]


def _other_worktree(world, tmp_path):
    return world.wt, _named(world.main)


def _shared_store(world, tmp_path):
    trace = world.other / "sim" / "trace.fst"
    trace.parent.mkdir(parents=True)
    trace.write_bytes(MINIMAL_FST_BYTES)
    sessions.register_trace(trace, "a", store=sessions.session_store(None))
    return world.other, trace


def _relative(world, tmp_path):
    _named(world.wt)
    return world.wt, Path("sim/trace.fst")


def _symlink_outside(world, tmp_path):
    _named(world.wt)
    outside = tmp_path / "outside.fst"
    outside.write_bytes(MINIMAL_FST_BYTES)
    link = world.wt / "link.fst"
    symlink_or_skip(link, outside)
    return world.wt, link


def _other_worktrees_job(world, tmp_path):
    return world.wt, _recorded(world, world.main)


def _symlink_outside_a_job(world, tmp_path):
    outside = tmp_path / "outside.fst"
    outside.write_bytes(MINIMAL_FST_BYTES)
    link = _recorded(world, world.wt).parent / "link.fst"  # beside the trace the Job names
    symlink_or_skip(link, outside)
    return world.wt, link


def _unbuilt(world, tmp_path):
    return world.wt, _named(world.wt, write=False)


def _nul(world, tmp_path):
    return world.wt, world.wt / "a\0b.fst"


@pytest.mark.parametrize(
    ("case", "status"),
    [
        (_other_worktree, 404),
        (_shared_store, 404),
        (_relative, 400),
        (_symlink_outside, 404),
        (_unbuilt, 409),
        (_nul, 404),
        (_other_worktrees_job, 404),
        (_symlink_outside_a_job, 404),
    ],
    ids=[
        *("other-worktree", "shared-store", "relative", "symlink-outside", "unbuilt", "nul"),
        *("other-worktrees-job", "symlink-outside-a-job"),
    ],
)
@_ALL_ROUTES
def test_waveform_routes_refuse_a_trace_no_session_or_job_of_the_worktree_names(
    world, feature_flags, tmp_path, monkeypatch, send, case, status
):
    fake = _engine(tmp_path, monkeypatch)
    isolate_temporary_store(monkeypatch, tmp_path)
    worktree, trace = case(world, tmp_path)

    with _client(world, feature_flags) as client:
        response = send(client, worktree, trace)

    assert (response.status_code, response.headers["content-type"]) == (status, "application/json")
    assert list(response.json()) == ["error"]
    assert ("bwave gui" in response.json()["error"]) == (status == 409)
    assert fake.calls() == []
    if status == 404:
        assert "a B-Wave session or a Job of this worktree" in response.json()["error"]
    if status == 409:
        assert not trace.exists()


def test_trace_info_reads_a_job_that_finished_after_a_refusal(
    world, feature_flags, tmp_path, monkeypatch
):
    _engine(tmp_path, monkeypatch)
    reports = world.booley / "job_logs" / "sess1" / ".runtime" / "flow-reports"
    trace = reports / "sim" / "run-1" / "targets" / "uart" / "trace.fst"

    with _client(world, feature_flags) as client:
        before = _info(client, world.wt, trace)
        assert _recorded(world, world.wt) == trace
        after = _info(client, world.wt, trace)
        again = _info(client, world.wt, trace)
        (trace.parent / "simulation.json").write_bytes(b'{"tests": []}')
        rewritten = _info(client, world.wt, trace)

    answers = [response.status_code for response in (before, after, again, rewritten)]
    assert answers == [404, 200, 200, 404], before.text


def test_trace_info_follows_a_job_named_symlink_as_it_points_now(
    world, feature_flags, tmp_path, monkeypatch
):
    _engine(tmp_path, monkeypatch)
    target = _recorded(world, world.wt).parent
    first, second, link = (tmp_path / name for name in ("a.fst", "b.fst", "link.fst"))
    first.write_bytes(MINIMAL_FST_BYTES)
    second.write_bytes(MINIMAL_FST_BYTES)
    symlink_or_skip(link, first)
    _projection(target, str(link))

    with _client(world, feature_flags) as client:
        before = [_info(client, world.wt, trace).status_code for trace in (first, second)]
        link.unlink()
        symlink_or_skip(link, second)
        after = [_info(client, world.wt, trace).status_code for trace in (first, second)]

    assert (before, after) == ([200, 404], [404, 200])


def test_unreadable_job_evidence_names_nothing_and_spares_the_rest(
    world, feature_flags, tmp_path, monkeypatch
):
    _engine(tmp_path, monkeypatch)
    trace = _recorded(world, world.wt)
    web_tests._job(world, "run-2", world.wt, report={})  # a Job with no targets/ directory
    _projection(trace.parent, "bad\0.fst", trace.name)
    broken = _target_directory(world, "broken")
    broken.mkdir()
    (broken / "simulation.json").write_bytes(b"not json")
    shaped = _target_directory(world, "shaped")
    shaped.mkdir()
    (shaped / "simulation.json").write_bytes(b'{"tests": {}}')
    (shaped / "trace.fst").write_bytes(MINIMAL_FST_BYTES)

    with _client(world, feature_flags) as client:
        named = _info(client, world.wt, trace)
        unnamed = _info(client, world.wt, shaped / "trace.fst")

    assert (named.status_code, unnamed.status_code) == (200, 404), named.text


@pytest.mark.parametrize(("host", "status"), [("evil.example", 403), ("localhost:8090", 200)])
@_ALL_ROUTES
def test_waveform_routes_refuse_a_foreign_host(
    world, feature_flags, tmp_path, monkeypatch, send, host, status
):
    fake = _engine(tmp_path, monkeypatch)
    trace = _named(world.wt)

    with _client(world, feature_flags) as client:
        response = send(client, world.wt, trace, Host=host)

    assert response.status_code == status
    assert len(fake.calls()) == (status == 200)


def _page(client, worktree, trace, **headers):
    return client.get(
        "/waveform", params={"worktree": str(worktree), "trace": str(trace)}, headers=headers
    )


def _assert_waveform_assets(client: TestClient, html_text: str) -> None:
    refs = web_tests._References()
    refs.feed(html_text)
    assert refs.urls == ["/assets/dashboard.css", "/assets/waveform.css", "/assets/waveform.js"]
    for url in refs.urls:
        asset = client.get(url)
        assert asset.status_code == 200, url
        assert "http://" not in asset.text and "https://" not in asset.text
        if url.endswith(".css"):
            assert "url(" not in asset.text and "@import" not in asset.text


@pytest.mark.parametrize(
    "send", [_info, _window, _point, _page], ids=["info", "window", "point", "page"]
)
def test_waveform_routes_are_unknown_while_the_flag_is_off(
    world, feature_flags, tmp_path, monkeypatch, send
):
    _engine(tmp_path, monkeypatch)
    trace = _named(world.wt)

    with _client(world, feature_flags, on=False) as client:
        off = send(client, world.wt, trace)
        unknown = client.get("/api/no-such-route")
    with _client(world, feature_flags) as client:
        on = send(client, world.wt, trace)
        assert (off.status_code, off.content) == (unknown.status_code, unknown.content)
        assert on.status_code == 200
        if send is _page:
            assert on.headers["content-type"].startswith("text/html")
            assert on.headers["content-security-policy"] == "default-src 'self'"
            _assert_waveform_assets(client, on.text)
