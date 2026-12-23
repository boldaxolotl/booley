"""`booley dashboard`: the trace-info, window, and waveform routes."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from booley.bwave import sessions
from tests.bwave.native_binary import answer_vcd_build, fake_native_binary
from tests.bwave.session_store_support import isolate_temporary_store
from tests.conftest import MINIMAL_FST_BYTES, symlink_or_skip
from tests.git_command_fake import GitCommandFake
from tests.harness import test_dashboard_web as web_tests
from tests.harness.test_dashboard_web import _web
from tests.uvicorn_support import capture_serving
from tests.waveform_url_support import waveform_query

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")

world = web_tests.world


def _record_ref(url: str):
    from booley.bwave import view_url as vu

    params = dict(waveform_query(url))
    assert set(params) == {"worktree", "record"}
    return vu.ViewRecordRef(params["worktree"], params["record"])


WINDOW = {"start": 10, "end": 20, "columns": 3, "rows": []}
SEEK = {
    "name": "tb.clk",
    "width": 1,
    "from": 12,
    "direction": "next",
    "match": "change",
    "change": {"tick": 15, "bits": "0", "value": "0"},
}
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


def _client(world) -> TestClient:
    app = _web().create_app(world.main, world.booley, proc_root=world.proc, cgroup=world.cgroup)
    return TestClient(app, base_url="http://127.0.0.1:8090")


def _engine(tmp_path, monkeypatch):
    fake = fake_native_binary(tmp_path / "engine", monkeypatch)
    fake.answer("list", stdout=json.dumps(LISTING))
    fake.answer("window", stdout=json.dumps(WINDOW))
    fake.answer("seek", stdout=json.dumps(SEEK))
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
    reports = world.booley / "common" / "job_logs" / "sess1" / ".runtime" / "flow-reports"
    return reports / "sim" / "run-1" / "targets" / name


def _projection(target: Path, *traces: str | None) -> None:
    """Publish a Target's ``simulation.json`` with one ``tests`` row per trace."""
    rows = [{"name": f"t{index}", "trace": trace} for index, trace in enumerate(traces)]
    target.mkdir(parents=True, exist_ok=True)
    (target / "simulation.json").write_bytes(json.dumps({"tests": rows}).encode())


def _recorded(world, checkout: Path, relative: str = "trace.fst") -> Path:
    """A trace a Test Run of one of the checkout's finished Simulation Jobs recorded."""
    web_tests._job(world, "run-1", checkout, report={})
    target = _target_directory(world)
    trace = target / relative
    _projection(target, None, relative)
    trace.parent.mkdir(parents=True, exist_ok=True)
    trace.write_bytes(MINIMAL_FST_BYTES)
    (target.parent / "unfinished").mkdir()  # a Target with no simulation.json yet names nothing
    return trace


def _session(world, checkout: Path) -> Path:
    return _named(checkout)


def _view_record(world, checkout: Path) -> Path:
    """A trace named only by a view record of *checkout* (no B-Wave session or Job)."""
    from booley.bwave import view_records, view_url

    trace = checkout / "sim" / "record_only.fst"
    trace.parent.mkdir(parents=True, exist_ok=True)
    trace.write_bytes(MINIMAL_FST_BYTES)
    sel = view_url.ViewSelection(
        str(checkout), str(trace), (view_url.ViewRow("tb.clk", "h"),), 0, 10
    )
    view_records.write_view_record(checkout, sel)
    return trace


_EVIDENCE = "record/work-items/0001-a/attempts/0001-b/execution-evidence/trace.fst"


def _job_evidence(world, checkout: Path) -> Path:
    """A trace in a Target's Job evidence, named by a finished Job."""
    return _recorded(world, checkout, relative=_EVIDENCE)


def _session_evidence(world, checkout: Path) -> Path:
    """A trace in a qualified Target's evidence that only a session names: no Job exists."""
    return _named(checkout, f"flow-reports/sim/2/targets/core%3Auart/{_EVIDENCE}")


_NAMERS = pytest.mark.parametrize(
    "name", [_session, _recorded, _view_record], ids=["session", "job", "view_record"]
)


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


def _jump(
    client,
    worktree,
    trace,
    *,
    view="v",
    rows=("tb.clk%h",),
    tick="10",
    direction="next",
    match=None,
    **headers,
):
    params = {"worktree": str(worktree), "trace": str(trace), "view": view, "row": list(rows)}
    for key, value in {"tick": tick, "direction": direction, "match": match}.items():
        if value is not None:
            params[key] = str(value)
    return client.get("/api/waveform/jump", params=params, headers=headers)


def _open(client, worktree, trace, *, follow_redirects=True, **headers):
    params = {"worktree": str(worktree)}
    if trace is not None:
        params["trace"] = str(trace)
    return client.get(
        "/waveform/open", params=params, headers=headers, follow_redirects=follow_redirects
    )


_ALL_ROUTES = pytest.mark.parametrize(
    "send", [_info, _window, _point, _jump, _open], ids=["info", "window", "point", "jump", "open"]
)


@pytest.mark.parametrize("which", ["main", "linked"])
@_NAMERS
def test_point_returns_exact_value_at_tick_for_a_session_or_job_trace(
    world, tmp_path, monkeypatch, which, name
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

    with _client(world) as client:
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


def test_jump_answers_the_engine_seek_of_one_row_for_a_change_or_a_literal(
    world, tmp_path, monkeypatch
):
    fake = _engine(tmp_path, monkeypatch)
    trace = _named(world.wt)

    with _client(world) as client:
        change = _jump(client, world.wt, trace, rows=["tb.clk%b"], tick=12)
        literal = _jump(
            client,
            world.wt,
            trace,
            rows=["tb.clk%b"],
            tick=12,
            direction="previous",
            match="8'hff",
        )

    assert (change.status_code, literal.status_code) == (200, 200), change.text
    assert change.json() == SEEK
    assert change.headers["content-type"] == "application/json"
    store = str(trace.resolve())
    first, second = fake.calls()
    seek = ["seek", "--signal=tb.clk%b", "--from=12t"]
    assert first.args == [*seek, "--direction=next", "--match=change", "--", store]
    assert second.args == [*seek, "--direction=previous", "--match=8'hff", "--", store]


@pytest.mark.parametrize("which", ["main", "linked"])
@_NAMERS
def test_window_answers_for_a_trace_a_session_or_job_names(
    world, tmp_path, monkeypatch, which, name
):
    fake = _engine(tmp_path, monkeypatch)
    checkout = world.main if which == "main" else world.wt
    trace = name(world, checkout)

    with _client(world) as client:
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
@pytest.mark.parametrize(
    ("name", "trace_name"),
    [
        (_session, "trace.fst"),
        (_recorded, "trace.fst"),
        (_view_record, "record_only.fst"),
        (_job_evidence, "uart \u00b7 trace.fst"),
        (_session_evidence, "core:uart \u00b7 trace.fst"),
    ],
    ids=["session", "job", "view_record", "job_evidence", "session_evidence"],
)
def test_trace_info_answers_for_a_trace_a_session_or_job_names(
    world, tmp_path, monkeypatch, which, name, trace_name
):
    fake = _engine(tmp_path, monkeypatch)
    checkout = world.main if which == "main" else world.wt
    trace = name(world, checkout)
    rows = ["tb.gen[0].x", "tb.dut.data[7:0]", "tb.clk", "tb.gone"]

    with _client(world) as client:
        response = _info(client, checkout, trace, rows)

    widths = [4, 8, 1, None]
    assert response.status_code == 200, response.text
    assert response.json() == {
        "time_unit": "10ps",
        "end_tick": 200,
        "trace_name": trace_name,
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
    world, tmp_path, monkeypatch, send, case, status
):
    fake = _engine(tmp_path, monkeypatch)
    isolate_temporary_store(monkeypatch, tmp_path)
    worktree, trace = case(world, tmp_path)

    with _client(world) as client:
        response = send(client, worktree, trace)

    assert (response.status_code, response.headers["content-type"]) == (status, "application/json")
    assert list(response.json()) == ["error"]
    assert ("bwave gui" in response.json()["error"]) == (status == 409)
    assert fake.calls() == []
    if status == 404:
        assert "a B-Wave session, view record, or Job of this worktree" in response.json()["error"]
    if status == 409:
        assert not trace.exists()


def test_unchecked_store_is_refused_with_the_check_failure(
    tmp_path, monkeypatch, real_store_check
):
    from booley.harness.dashboard import web_waveform

    fake = fake_native_binary(tmp_path / "native", monkeypatch)
    fake.answer("inspect", stderr="unrecognized subcommand\n", returncode=2)
    store = tmp_path / "trace.fst"
    store.write_bytes(MINIMAL_FST_BYTES)

    with pytest.raises(web_waveform.WaveformRefusedError) as refused:
        web_waveform._require_usable_store(store)

    assert refused.value.status == 409
    assert "could not be checked" in str(refused.value)
    assert "unrecognized subcommand" in str(refused.value)


def test_trace_info_reads_a_job_that_finished_after_a_refusal(world, tmp_path, monkeypatch):
    _engine(tmp_path, monkeypatch)
    reports = world.booley / "common" / "job_logs" / "sess1" / ".runtime" / "flow-reports"
    trace = reports / "sim" / "run-1" / "targets" / "uart" / "trace.fst"

    with _client(world) as client:
        before = _info(client, world.wt, trace)
        assert _recorded(world, world.wt) == trace
        after = _info(client, world.wt, trace)
        again = _info(client, world.wt, trace)
        (trace.parent / "simulation.json").write_bytes(b'{"tests": []}')
        rewritten = _info(client, world.wt, trace)

    answers = [response.status_code for response in (before, after, again, rewritten)]
    assert answers == [404, 200, 200, 404], before.text


def test_trace_info_follows_a_job_named_symlink_as_it_points_now(world, tmp_path, monkeypatch):
    _engine(tmp_path, monkeypatch)
    target = _recorded(world, world.wt).parent
    first, second, link = (tmp_path / name for name in ("a.fst", "b.fst", "link.fst"))
    first.write_bytes(MINIMAL_FST_BYTES)
    second.write_bytes(MINIMAL_FST_BYTES)
    symlink_or_skip(link, first)
    _projection(target, str(link))

    with _client(world) as client:
        before = [_info(client, world.wt, trace).status_code for trace in (first, second)]
        link.unlink()
        symlink_or_skip(link, second)
        after = [_info(client, world.wt, trace).status_code for trace in (first, second)]

    assert (before, after) == ([200, 404], [404, 200])


def test_unreadable_job_evidence_names_nothing_and_spares_the_rest(world, tmp_path, monkeypatch):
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

    with _client(world) as client:
        named = _info(client, world.wt, trace)
        unnamed = _info(client, world.wt, shaped / "trace.fst")

    assert (named.status_code, unnamed.status_code) == (200, 404), named.text


@pytest.mark.parametrize(("host", "status"), [("evil.example", 403), ("localhost:8090", 200)])
@_ALL_ROUTES
def test_waveform_routes_refuse_a_foreign_host(world, tmp_path, monkeypatch, send, host, status):
    fake = _engine(tmp_path, monkeypatch)
    trace = _named(world.wt)

    with _client(world) as client:
        response = send(client, world.wt, trace, Host=host)

    assert response.status_code == status
    assert len(fake.calls()) == (status == 200)


def _record(client, worktree, trace, **headers):
    from booley.bwave import view_records, view_url

    sel = view_url.ViewSelection(
        str(worktree), str(trace), (view_url.ViewRow("tb.clk", "h"),), 0, 10
    )
    rec = view_records.write_view_record(worktree, sel)
    return client.get(
        "/api/waveform/record",
        params={"worktree": str(worktree), "record": rec.record_id},
        headers=headers,
    )


def _page(client, worktree, trace, **headers):
    return client.get(
        "/waveform", params={"worktree": str(worktree), "trace": str(trace)}, headers=headers
    )


def _assert_waveform_assets(client: TestClient, html_text: str) -> None:
    refs = web_tests._References()
    refs.feed(html_text)
    assert refs.urls == [
        "/assets/dashboard.css",
        "/assets/waveform.css",
        "/assets/theme.js",
        "/assets/waveform.js",
    ]
    for url in refs.urls:
        asset = client.get(url)
        assert asset.status_code == 200, url
        assert "http://" not in asset.text and "https://" not in asset.text
        if url.endswith(".css"):
            assert "url(" not in asset.text and "@import" not in asset.text


@pytest.mark.parametrize(
    "send",
    [_info, _window, _point, _record, _page, _open],
    ids=["info", "window", "point", "record", "page", "open"],
)
def test_waveform_routes_are_served_by_default(world, tmp_path, monkeypatch, send):
    _engine(tmp_path, monkeypatch)
    trace = _named(world.wt)

    with _client(world) as client:
        response = send(client, world.wt, trace)
        assert response.status_code == 200
        if send is _page:
            assert response.headers["content-type"].startswith("text/html")
            assert response.headers["content-security-policy"] == "default-src 'self'"
            _assert_waveform_assets(client, response.text)


def test_waveform_routes_resolve_view_record_and_enforce_limits_and_refusals(
    world, tmp_path, monkeypatch
):
    from booley.bwave import view_records, view_url

    fake = _engine(tmp_path, monkeypatch)
    point_win = {
        "start": 10,
        "end": 11,
        "columns": 1,
        "rows": [
            {"name": "tb.clk", "width": 1, "initial": {"bits": "1", "value": "1"}, "changes": []},
            {
                "name": "tb.dut.data[7:0]",
                "width": 8,
                "initial": {"bits": "00001010", "value": "0A"},
                "changes": [],
            },
        ],
    }
    fake.answer("window", "--time=10t:11t", stdout=json.dumps(point_win))
    trace = world.wt / "sim" / "rec.fst"
    trace.parent.mkdir(parents=True, exist_ok=True)
    trace.write_bytes(MINIMAL_FST_BYTES)
    sel = view_url.ViewSelection(
        str(world.wt),
        str(trace),
        (view_url.ViewRow("tb.clk", "b", "green"),),
        10,
        20,
        groups=(view_url.ViewGroup("Bus", (view_url.ViewRow("tb.dut.data[7:0]", "h"),)),),
    )
    rec = view_records.write_view_record(world.wt, sel)

    with _client(world) as client:
        r_rec = client.get(
            "/api/waveform/record", params={"worktree": str(world.wt), "record": rec.record_id}
        )
        r_info = client.get(
            "/api/waveform/info", params={"worktree": str(world.wt), "record": rec.record_id}
        )
        r_win = client.get(
            "/api/waveform/window",
            params={
                "worktree": str(world.wt),
                "record": rec.record_id,
                "view": "v",
                "ticks": "10:20",
                "columns": "3",
            },
        )
        r_pt = client.get(
            "/api/waveform/point",
            params={"worktree": str(world.wt), "record": rec.record_id, "view": "v", "tick": "10"},
        )
        # Missing, unknown, malformed, duplicate, foreign-host, and mixed record params refused.
        assert (
            client.get("/api/waveform/record", params={"worktree": str(world.wt)}).status_code
            == 400
        )
        assert (
            client.get(
                "/api/waveform/record", params={"worktree": str(world.wt), "record": "0" * 32}
            ).status_code
            == 404
        )
        assert (
            client.get(
                "/api/waveform/record", params={"worktree": str(world.wt), "record": "../bad"}
            ).status_code
            == 404
        )
        assert (
            client.get(
                "/api/waveform/record",
                params={"worktree": str(world.wt), "record": [rec.record_id, rec.record_id]},
            ).status_code
            == 404
        )
        assert (
            client.get(
                "/api/waveform/record",
                params={"worktree": str(world.wt), "record": rec.record_id},
                headers={"Host": "evil.example"},
            ).status_code
            == 403
        )
        assert (
            client.get(
                "/api/waveform/window",
                params={
                    "worktree": str(world.wt),
                    "record": rec.record_id,
                    "trace": str(trace),
                    "view": "v",
                    "ticks": "10:20",
                    "columns": "3",
                },
            ).status_code
            == 400
        )
        # 257-row inline trace_info and tampered 257-row record are refused with 400.
        assert _info(client, world.wt, trace, [f"tb.s{i}" for i in range(257)]).status_code == 400
        rec_file = world.wt / ".booley" / "build" / "bwave" / "views" / f"{rec.record_id}.json"
        tampered = json.loads(rec_file.read_text(encoding="utf-8"))
        tampered["selection"]["rows"] = [
            {"name": f"tb.s{i}", "radix": "h", "color": None} for i in range(257)
        ]
        rec_file.write_bytes(json.dumps(tampered).encode("utf-8"))
        assert (
            client.get(
                "/api/waveform/record", params={"worktree": str(world.wt), "record": rec.record_id}
            ).status_code
            == 400
        )

    assert r_rec.status_code == 200 and r_rec.json()["trace_changed"] is False
    assert r_rec.json()["record"] == rec.record_id
    assert r_info.json()["trace_name"] == "rec.fst"
    assert r_info.status_code == 200 and [r["name"] for r in r_info.json()["rows"]] == [
        "tb.clk",
        "tb.dut.data[7:0]",
    ]
    assert r_win.status_code == 200 and r_win.json() == WINDOW
    assert r_pt.status_code == 200 and r_pt.json()["tick"] == 10
    win_call, pt_call = fake.calls()[1], fake.calls()[2]
    assert (
        "--signals=tb.clk%b" in win_call.args and "--signals=tb.dut.data[7:0]%h" in win_call.args
    )
    assert "--signals=tb.clk%b" in pt_call.args and "--signals=tb.dut.data[7:0]%h" in pt_call.args


def test_view_record_named_trace_is_isolated_to_its_worktree(world, tmp_path, monkeypatch):
    fake = _engine(tmp_path, monkeypatch)
    trace = _view_record(world, world.main)
    main_views = world.main / ".booley" / "build" / "bwave" / "views"
    rec_id = next(main_views.glob("*.json")).stem

    with _client(world) as client:
        # Linked worktree cannot read main's record or inline-access main's record-only trace.
        assert (
            client.get(
                "/api/waveform/record", params={"worktree": str(world.wt), "record": rec_id}
            ).status_code
            == 404
        )
        assert _info(client, world.wt, trace).status_code == 404
        assert _window(client, world.wt, trace).status_code == 404
        assert _point(client, world.wt, trace).status_code == 404
        assert fake.calls() == []
        # Changing the trace flips trace_changed=True; removing it returns 409 unbuilt store.
        trace.write_bytes(MINIMAL_FST_BYTES + b"!")
        changed = client.get(
            "/api/waveform/record", params={"worktree": str(world.main), "record": rec_id}
        )
        assert changed.status_code == 200 and changed.json()["trace_changed"] is True
        trace.unlink()
        assert (
            client.get(
                "/api/waveform/record", params={"worktree": str(world.main), "record": rec_id}
            ).status_code
            == 409
        )


def _gui_ns(target: str | None = None, **kwargs: object) -> argparse.Namespace:
    return argparse.Namespace(
        target=target,
        signals=kwargs.pop("signals", []),
        time=kwargs.pop("time", None),
        cursor=kwargs.pop("cursor", None),
        no_clock=kwargs.pop("no_clock", False),
        groups=kwargs.pop("groups", []),
        max_signals=kwargs.pop("max_signals", None),
    )


def _assert_record_routes(client: TestClient, owner: Path, other: Path, rec_id: str) -> None:
    for path, extra in [
        ("/api/waveform/record", {}),
        ("/api/waveform/info", {}),
        ("/api/waveform/window", {"view": "v", "ticks": "10:20", "columns": "3"}),
        ("/api/waveform/point", {"view": "v", "tick": "10"}),
    ]:
        ok = client.get(path, params={"worktree": str(owner), "record": rec_id, **extra})
        denied = client.get(path, params={"worktree": str(other), "record": rec_id, **extra})
        assert ok.status_code == 200, (path, ok.text)
        assert denied.status_code == 404, (path, denied.text)


def _setup_long_fake(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    long_signals = [
        {"name": f"very_long_hierarchy_signal_name_number_{i:03d}", "width": 8} for i in range(60)
    ]
    long_listing = {
        "data": {
            "scope_prefix": "tb",
            "root_scopes": ["tb"],
            "signal_count": len(long_signals) + 1,
            "total_ticks": 200,
            "time_unit": "10ps",
            "clock": "tb.clk",
            "signals": [{"name": "clk", "width": 1}, *long_signals],
        }
    }
    point_win = {
        "start": 10,
        "end": 11,
        "columns": 1,
        "rows": [
            {"name": "tb.clk", "width": 1, "initial": {"bits": "1", "value": "1"}, "changes": []}
        ],
    }
    short_listing = {
        "data": {
            **long_listing["data"],
            "signal_count": 1,
            "signals": [{"name": "clk", "width": 1}],
        }
    }
    fake = fake_native_binary(tmp_path / "engine", monkeypatch)
    answer_vcd_build(fake)
    fake.rules = [rule for rule in fake.rules if rule["words"] != ["list"]]
    fake.answer("list", "-s", "clk", stdout=json.dumps(short_listing))
    fake.answer("list", stdout=json.dumps(long_listing))
    fake.answer("window", "--time=10t:11t", stdout=json.dumps(point_win))
    fake.answer("window", stdout=json.dumps(WINDOW))


def test_bwave_gui_spillover_and_unregistered_trace_resolve_through_dashboard_routes(
    world, tmp_path, monkeypatch, capsys
):
    from booley.bwave import gui_view
    from booley.bwave import view_url as vu

    monkeypatch.setenv("BOOLEY_CONTAINER", "1")
    _setup_long_fake(tmp_path, monkeypatch)
    monkeypatch.chdir(world.main)

    # 1) Long selection spills over to a worktree-scoped view record.
    _named(world.main)
    gui_view.cmd_gui(_gui_ns("@a", signals=["*"]))
    long_url = capsys.readouterr().out.strip()
    assert len(long_url) <= vu.MAX_INLINE_URL_LENGTH
    long_ref = _record_ref(long_url)

    # 2) Direct unregistered .fst trace yields a worktree-scoped view record, even for a short selection.
    direct_fst = tmp_path / "unregistered.fst"
    direct_fst.write_bytes(MINIMAL_FST_BYTES)
    gui_view.cmd_gui(_gui_ns(str(direct_fst)))
    fst_ref = _record_ref(capsys.readouterr().out.strip())
    gui_view.cmd_gui(_gui_ns(str(direct_fst), signals=["clk"]))
    short_fst_ref = _record_ref(capsys.readouterr().out.strip())
    from booley.bwave import gui_view, view_records

    short_loaded = view_records.load_view_record(world.main, short_fst_ref.record)
    assert len(short_loaded.selection.all_rows) == 1
    assert len(gui_view.dashboard_origin() + vu.view_url(short_loaded.selection)) <= (
        vu.MAX_INLINE_URL_LENGTH
    )

    # 3) Direct unregistered .vcd builds into worktree-owned cache, preserving sibling .fst.
    raw_vcd = tmp_path / "raw.vcd"
    raw_vcd.write_bytes(b"$timescale 1ns $end\n$enddefinitions $end\n#0\n")
    sibling_fst = tmp_path / "raw.fst"
    sibling_fst.write_bytes(b"keep-sibling-bytes")
    gui_view.cmd_gui(_gui_ns(str(raw_vcd)))
    vcd_ref = _record_ref(capsys.readouterr().out.strip())
    assert sibling_fst.read_bytes() == b"keep-sibling-bytes"

    # Failed VCD conversion also leaves sibling .fst untouched.
    bad_vcd = tmp_path / "bad.vcd"
    bad_vcd.write_bytes(b"not a vcd")
    bad_sibling = tmp_path / "bad.fst"
    bad_sibling.write_bytes(b"keep-on-failure")
    with pytest.raises(SystemExit):
        gui_view.cmd_gui(_gui_ns(str(bad_vcd)))
    assert bad_sibling.read_bytes() == b"keep-on-failure"

    with _client(world) as client:
        for ref in (long_ref, fst_ref, short_fst_ref, vcd_ref):
            _assert_record_routes(client, world.main, world.wt, ref.record)


def test_bwave_gui_from_linked_worktree_opens_that_worktrees_page(
    world, tmp_path, monkeypatch, capsys
):
    from booley.bwave import gui_view

    monkeypatch.setenv("BOOLEY_CONTAINER", "1")
    _engine(tmp_path, monkeypatch)
    trace = _named(world.wt)
    monkeypatch.chdir(world.wt)

    gui_view.cmd_gui(_gui_ns("@a"))
    url = capsys.readouterr().out.strip()
    params = dict(waveform_query(url))
    assert "trace" in params and "record" not in params
    assert Path(params["worktree"]).resolve() == world.wt.resolve()

    parts = urlsplit(url)
    with _client(world) as client:
        page = client.get(f"{parts.path}?{parts.query}")
        assert page.status_code == 200
        assert page.headers["content-type"].startswith("text/html")
        assert _info(client, world.wt, trace).status_code == 200
        assert _info(client, world.main, trace).status_code == 404


def test_bwave_gui_directory_vcd_progress_and_failed_conversion(
    world, tmp_path, monkeypatch, capsys
):
    from booley.bwave import gui_view

    monkeypatch.setenv("BOOLEY_CONTAINER", "1")
    _setup_long_fake(tmp_path, monkeypatch)
    monkeypatch.chdir(world.main)

    # Successful directory conversion: progress goes to stderr, stdout is strictly one URL.
    sim_ok = tmp_path / "sim_ok"
    sim_ok.mkdir()
    (sim_ok / "trace.vcd").write_bytes(b"$timescale 1ns $end\n$enddefinitions $end\n#0\n")
    gui_view.cmd_gui(_gui_ns(str(sim_ok)))
    out, err = capsys.readouterr()
    assert "[bwave]" not in out
    assert "[bwave]" in err
    assert _record_ref(out.strip()).record

    # Failed directory conversion: exits cleanly via from_directory guard without retrying.
    sim_bad = tmp_path / "sim_bad"
    sim_bad.mkdir()
    (sim_bad / "trace.vcd").write_bytes(b"not a vcd")
    with pytest.raises(SystemExit) as exc:
        gui_view.cmd_gui(_gui_ns(str(sim_bad)))
    assert "queryable .fst store" in str(exc.value)


def test_bwave_gui_refuses_missing_worktree_booley_dir(world, tmp_path, monkeypatch):
    from booley.bwave import gui_view

    monkeypatch.setenv("BOOLEY_CONTAINER", "1")
    monkeypatch.setenv("BOOLEY_DIR", str(world.booley))
    shutil.rmtree(world.wt / ".booley")
    _setup_long_fake(tmp_path, monkeypatch)
    monkeypatch.chdir(world.wt)

    raw_vcd = tmp_path / "uninit.vcd"
    raw_vcd.write_bytes(b"$timescale 1ns $end\n$enddefinitions $end\n#0\n")
    with pytest.raises(SystemExit) as exc:
        gui_view.cmd_gui(_gui_ns(str(raw_vcd)))
    assert "no Booley Directory" in str(exc.value)
    assert not (world.wt / ".booley").exists()

    direct_fst = tmp_path / "uninit.fst"
    direct_fst.write_bytes(MINIMAL_FST_BYTES)
    with pytest.raises(SystemExit) as exc:
        gui_view.cmd_gui(_gui_ns(str(direct_fst)))
    assert "ERROR:" in str(exc.value)
    assert not (world.wt / ".booley").exists()


def test_bwave_gui_and_dashboard_retry_listing_past_one_million_signals(
    world, tmp_path, monkeypatch, capsys
):
    from booley.bwave import gui_view
    from booley.bwave import view_url as vu

    monkeypatch.setenv("BOOLEY_CONTAINER", "1")
    monkeypatch.chdir(world.main)
    trace = _named(world.main)

    total = 1_000_005
    truncated = {
        "data": {
            "scope_prefix": "tb",
            "root_scopes": ["tb"],
            "signal_count": total,
            "total_ticks": 200,
            "time_unit": "10ps",
            "clock": "tb.clk",
            "signals": [{"name": "clk", "width": 1}],
        }
    }
    complete = {
        "data": {
            "scope_prefix": "tb",
            "root_scopes": ["tb"],
            "signal_count": 2,
            "total_ticks": 200,
            "time_unit": "10ps",
            "clock": "tb.clk",
            "signals": [{"name": "clk", "width": 1}, {"name": "a", "width": 4}],
        }
    }
    fake = fake_native_binary(tmp_path / "engine_big", monkeypatch)
    fake.rules = [rule for rule in fake.rules if rule["words"] != ["list"]]
    fake.answer("list", "--limit", str(total), stdout=json.dumps(complete))
    fake.answer("list", "--limit", "1000000", stdout=json.dumps(truncated))

    gui_view.cmd_gui(_gui_ns("@a"))
    pairs = waveform_query(capsys.readouterr().out.strip())
    assert [vu.parse_row(v).name for k, v in pairs if k == "row"] == ["tb.clk", "tb.a"]

    with _client(world) as client:
        resp = _info(client, world.main, trace)
        assert resp.status_code == 200, resp.text
        assert resp.json()["rows"] == [{"name": "tb.clk", "width": 1}]


def _snapshot_by_run(client: TestClient, worktree: Path) -> dict[str, dict]:
    resp = client.get("/api/snapshot", params={"worktree": str(worktree)})
    assert resp.status_code == 200, resp.text
    return {row["run_id"]: row for row in resp.json()["results"]["jobs"]}


def _write_sim_projection(
    target: Path, rows: list[dict[str, object]], *, target_name: str | None = None
) -> None:
    target.mkdir(parents=True, exist_ok=True)
    doc: dict[str, object] = {"tests": rows}
    if target_name is not None:
        doc["target"] = target_name
    (target / "simulation.json").write_bytes(json.dumps(doc).encode())


def _seed_sim_trace(
    world,
    run_id: str,
    checkout: Path,
    target: str,
    rows: list[dict[str, object]],
    files: dict[str, bytes] | None = None,
    *,
    target_name: str | None = None,
) -> Path:
    reports = world.booley / "common" / "job_logs" / "sess1" / ".runtime" / "flow-reports" / "sim"
    web_tests._job(world, run_id, checkout, report={})
    tdir = reports / run_id / "targets" / target
    _write_sim_projection(tdir, rows, target_name=target_name)
    for rel, payload in (files or {}).items():
        dest = tdir / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(payload)
    return tdir


def _seed_sim_card_jobs(world, tmp_path: Path) -> tuple[Path, Path, Path, Path]:
    reports = world.booley / "common" / "job_logs" / "sess1" / ".runtime" / "flow-reports" / "sim"
    single_dir = _seed_sim_trace(
        world,
        "run-single",
        world.wt,
        "uart",
        [{"name": "t0", "trace": None}, {"name": "t1", "trace": "trace.fst"}],
        {"trace.fst": MINIMAL_FST_BYTES},
    )
    single_trace = single_dir / "trace.fst"
    extra = tmp_path / "extra.fst"
    extra.write_bytes(MINIMAL_FST_BYTES)
    symlink_or_skip(single_dir / "unrecorded.fst", extra)
    bad_dir = reports / "run-single" / "targets" / "broken"
    bad_dir.mkdir(parents=True)
    (bad_dir / "simulation.json").write_bytes(b"{not-json")
    if hasattr(os, "mkfifo"):
        fifo_dir = reports / "run-single" / "targets" / "fifo"
        fifo_dir.mkdir(parents=True)
        os.mkfifo(fifo_dir / "simulation.json")

    _seed_sim_trace(
        world,
        "run-dedup",
        world.wt,
        "uart",
        [{"name": "a", "trace": "batch.fst"}, {"name": "b", "trace": "batch.fst"}],
        {"batch.fst": MINIMAL_FST_BYTES},
    )
    _seed_sim_trace(
        world,
        "run-multi-test",
        world.wt,
        "uart",
        [{"name": "tx", "trace": "tx.fst"}, {"name": "rx", "trace": "rx.fst"}],
        {"tx.fst": MINIMAL_FST_BYTES, "rx.fst": MINIMAL_FST_BYTES},
        target_name="uart",
    )
    web_tests._job(world, "run-multi-target", world.wt, report={})
    for tgt in ("spi", "uart"):
        tdir = reports / "run-multi-target" / "targets" / tgt
        _write_sim_projection(tdir, [{"name": "smoke", "trace": "w.fst"}], target_name=tgt)
        (tdir / "w.fst").write_bytes(MINIMAL_FST_BYTES)
    _seed_sim_trace(
        world,
        "run-multi-seed",
        world.wt,
        "uart",
        [
            {"name": "smoke", "test_run": "smoke[seed=1]", "trace": "s1/w.fst"},
            {"name": "smoke", "test_run": "smoke[seed=2]", "trace": "s2/w.fst"},
        ],
        {"s1/w.fst": MINIMAL_FST_BYTES, "s2/w.fst": MINIMAL_FST_BYTES},
        target_name="uart",
    )
    _seed_sim_trace(world, "run-none", world.wt, "uart", [{"name": "t0", "trace": None}])

    build = world.wt / ".booley" / "build"
    web_tests._job(
        world, "run-standalone", world.wt, session=None, report={}, standalone_report_root=build
    )
    st_dir = build / "flow-reports" / "sim" / "run-standalone" / "targets" / "uart"
    st_first, st_second = tmp_path / "st1.fst", tmp_path / "st2.fst"
    st_first.write_bytes(MINIMAL_FST_BYTES)
    st_second.write_bytes(MINIMAL_FST_BYTES)
    st_dir.mkdir(parents=True)
    st_link = st_dir / "link.fst"
    symlink_or_skip(st_link, st_first)
    _write_sim_projection(st_dir, [{"name": "st", "trace": "link.fst"}])
    return single_trace, st_first, st_second, st_link


def test_sim_job_result_card_maps_recorded_traces_and_omits_missing_or_deleted(
    world, tmp_path, monkeypatch
):
    _engine(tmp_path, monkeypatch)
    single_trace, st_first, st_second, st_link = _seed_sim_card_jobs(world, tmp_path)

    with _client(world) as client:
        rows = _snapshot_by_run(client, world.wt)
        assert [item["label"] for item in rows["run-single"]["links"]] == ["Waveform"]
        assert [item["label"] for item in rows["run-dedup"]["links"]] == ["Waveform"]
        assert [item["label"] for item in rows["run-multi-test"]["links"]] == [
            "Waveform (tx)",
            "Waveform (rx)",
        ]
        assert [item["label"] for item in rows["run-multi-target"]["links"]] == [
            "Waveform (spi)",
            "Waveform (uart)",
        ]
        assert [item["label"] for item in rows["run-multi-seed"]["links"]] == [
            "Waveform (smoke[seed=1])",
            "Waveform (smoke[seed=2])",
        ]
        assert rows["run-none"]["links"] == []
        st_url = rows["run-standalone"]["links"][0]["url"]
        assert parse_qs(urlsplit(st_url).query)["trace"] == [str(st_first.resolve())]

        # Delete trace -> omitted on re-poll; retarget symlink -> old URL refused with 404
        single_trace.unlink()
        st_link.unlink()
        symlink_or_skip(st_link, st_second)
        rows_after = _snapshot_by_run(client, world.wt)
        assert rows_after["run-single"]["links"] == []
        assert client.get(st_url, follow_redirects=False).status_code == 404


@pytest.mark.parametrize("which", ["main", "linked"])
def test_sim_card_waveform_link_opens_default_view_and_unbuilt_store_shows_note(
    world, tmp_path, monkeypatch, which
):

    checkout = world.main if which == "main" else world.wt
    fake = _engine(tmp_path, monkeypatch)
    built_trace = (
        _seed_sim_trace(
            world,
            "run-built",
            checkout,
            "uart",
            [{"name": "t0", "trace": "trace.fst"}],
            {"trace.fst": MINIMAL_FST_BYTES},
        )
        / "trace.fst"
    )
    vcd_trace = (
        _seed_sim_trace(
            world,
            "run-vcd",
            checkout,
            "uart",
            [{"name": "t0", "trace": "raw.vcd"}],
            {"raw.vcd": b"$timescale 1ns $end\n$enddefinitions $end\n"},
        )
        / "raw.vcd"
    )

    with _client(world) as client:
        rows = _snapshot_by_run(client, checkout)
        assert fake.calls() == []  # snapshot never invokes bwave or builds stores
        assert rows["run-vcd"]["links"] == [
            {"label": "Waveform", "note": "Ask the Developer Agent to open the waveform"}
        ]
        assert not vcd_trace.with_suffix(".fst").exists()

        # Once bwave gui builds the VCD's converted store, re-polling gains a clickable link.
        digest = hashlib.sha256(str(vcd_trace.resolve()).encode("utf-8")).hexdigest()[:12]
        converted = checkout / ".booley" / "build" / "bwave" / "stores" / f"raw-{digest}.fst"
        converted.parent.mkdir(parents=True, exist_ok=True)
        converted.write_bytes(MINIMAL_FST_BYTES)
        rows_after_build = _snapshot_by_run(client, checkout)
        (vcd_link,) = rows_after_build["run-vcd"]["links"]
        assert vcd_link["label"] == "Waveform"
        assert parse_qs(urlsplit(vcd_link["url"]).query)["trace"] == [str(converted.resolve())]
        assert client.get(vcd_link["url"], follow_redirects=False).status_code == 307

        (built_link,) = rows["run-built"]["links"]
        assert built_link["label"] == "Waveform"
        redir = client.get(built_link["url"], follow_redirects=False)
        assert redir.status_code == 307
        loc = urlsplit(redir.headers["location"])
        assert loc.path == "/waveform"
        assert parse_qs(loc.query) == {
            "worktree": [str(checkout.resolve())],
            "trace": [str(built_trace.resolve())],
            "row": ["tb.clk%h"],
            "ticks": ["0:200"],
        }
        page = client.get(redir.headers["location"])
        assert page.status_code == 200 and "waveform.js" in page.text
        assert _info(client, checkout, built_trace, rows=("tb.clk",)).status_code == 200
        assert _window(client, checkout, built_trace, rows=("tb.clk%h",)).status_code == 200

        # Long default selection spills over to a worktree-scoped view record.
        long_sigs = [
            {"name": f"very_long_signal_name_{i:02d}_{'x' * 50}", "width": 8} for i in range(45)
        ]
        long_listing = {
            "data": {**LISTING["data"], "signal_count": len(long_sigs), "signals": long_sigs}
        }
        fake.rules = [rule for rule in fake.rules if rule["words"] != ["list"]]
        fake.answer("list", stdout=json.dumps(long_listing))
        spill = client.get(built_link["url"], follow_redirects=False)
        assert spill.status_code == 307
        parsed = _record_ref(spill.headers["location"])
        rec = client.get(
            "/api/waveform/record", params={"worktree": str(checkout), "record": parsed.record}
        )
        assert rec.status_code == 200 and rec.json()["record"] == parsed.record


def test_sim_result_cards_render_waveform_link_and_unbuilt_note_by_default(
    world, tmp_path, monkeypatch
):
    _engine(tmp_path, monkeypatch)
    reports = world.booley / "common" / "job_logs" / "sess1" / ".runtime" / "flow-reports" / "sim"
    for run_id, fname, payload in (
        ("run-built", "trace.fst", MINIMAL_FST_BYTES),
        ("run-vcd", "raw.vcd", b"$timescale 1ns $end\n"),
    ):
        web_tests._job(world, run_id, world.wt, report={})
        tdir = reports / run_id / "targets" / "uart"
        _write_sim_projection(tdir, [{"name": "t0", "trace": fname}])
        (tdir / fname).write_bytes(payload)

    with _client(world) as client:
        reply = web_tests._reply(client, world.wt)
        js = web_tests._page_js(client)
    jobs = {row["run_id"]: row for row in reply["body"]["results"]["jobs"]}
    assert [item["label"] for item in jobs["run-built"]["links"]] == ["Waveform"]
    assert "note" in jobs["run-vcd"]["links"][0]
    probe = web_tests._run_page(
        js, {"search": web_tests._search(world.wt), "responses": [reply]}, tmp_path / "default"
    )
    assert 'class="card-link report-link"' in probe["renders"][0]
    assert 'class="card-link"' in probe["renders"][0]
    assert 'class="card-link-note"' in probe["renders"][0]


def test_waveform_open_returns_json_errors_on_bad_listing_empty_trace_and_write_failure(
    world, tmp_path, monkeypatch
):
    fake = _engine(tmp_path, monkeypatch)
    reports = world.booley / "common" / "job_logs" / "sess1" / ".runtime" / "flow-reports" / "sim"
    web_tests._job(world, "run-err", world.wt, report={})
    tdir = reports / "run-err" / "targets" / "uart"
    trace = tdir / "trace.fst"
    _write_sim_projection(tdir, [{"name": "t0", "trace": "trace.fst"}])
    trace.write_bytes(MINIMAL_FST_BYTES)

    def _set_list(payload: str) -> None:
        fake.rules = [rule for rule in fake.rules if rule["words"] != ["list"]]
        fake.answer("list", stdout=payload)

    with _client(world) as client:
        _set_list("{not-json")
        bad = _open(client, world.wt, trace, follow_redirects=False)
        assert bad.status_code == 500 and "error" in bad.json()

        _set_list(json.dumps({"data": {**LISTING["data"], "signal_count": 0, "signals": []}}))
        empty = _open(client, world.wt, trace, follow_redirects=False)
        assert empty.status_code == 409 and "error" in empty.json()

        long_sigs = [
            {"name": f"very_long_signal_name_{i:02d}_{'x' * 50}", "width": 8} for i in range(45)
        ]
        _set_list(
            json.dumps(
                {"data": {**LISTING["data"], "signal_count": len(long_sigs), "signals": long_sigs}}
            )
        )
        blocker = world.wt / ".booley" / "build" / "bwave" / "views"
        blocker.parent.mkdir(parents=True, exist_ok=True)
        blocker.write_bytes(b"not-a-directory")
        write_err = _open(client, world.wt, trace, follow_redirects=False)
        assert write_err.status_code == 500 and "error" in write_err.json()


SCOPE_TOP = {
    "scope": None,
    "scopes": [{"name": "tb", "path": "tb", "has_children": True}],
    "signals": [],
}
SCOPE_CHILD = {
    "scope": "tb.dut",
    "scopes": [{"name": "alu", "path": "tb.dut.alu", "has_children": False}],
    "signals": [{"name": "data[7:0]", "width": 8}],
}
_ORIGIN = "http://127.0.0.1:8090"


def _scope(client, wt, trace, *, scope=None, **headers):
    params = {
        k: v
        for k, v in [
            ("worktree", wt and str(wt)),
            ("trace", trace and str(trace)),
            ("scope", scope),
        ]
        if v is not None
    }
    return client.get("/api/waveform/scope", params=params, headers=headers)


def _link(client, wt, body, *, origin=_ORIGIN, **headers):
    hdrs = {"origin": origin, **headers} if origin is not None else headers
    return client.post("/api/waveform/link", params={"worktree": str(wt)}, json=body, headers=hdrs)


def _sel_body(wt: Path, trace: Path, **kw: object) -> dict[str, object]:
    return {
        "worktree": str(wt),
        "trace": str(trace),
        "rows": [{"name": "tb.clk", "radix": "h", "color": None}],
        "groups": [],
        "start": "0",
        "end": "100",
        "markers": [],
        "bracket": None,
        "cursor": None,
        **kw,
    }


@pytest.mark.parametrize("which", ["main", "linked"])
@_NAMERS
def test_scope_route_lists_top_level_and_nested_children_for_named_traces(
    world, tmp_path, monkeypatch, which, name
):
    fake = fake_native_binary(tmp_path / "engine", monkeypatch)
    fake.answer("list", "--children", "--scope=tb.dut", stdout=json.dumps(SCOPE_CHILD))
    fake.answer("list", "--children", "--scope=-weird", stdout=json.dumps(SCOPE_CHILD))
    fake.answer("list", "--children", stdout=json.dumps(SCOPE_TOP))
    wt = world.main if which == "main" else world.wt
    trace = name(world, wt)
    with _client(world) as c:
        top = _scope(c, wt, trace)
        nested = _scope(c, wt, trace, scope="tb.dut")
        dash = _scope(c, wt, trace, scope="-weird")
    assert top.status_code == 200 and top.json() == SCOPE_TOP
    assert nested.status_code == 200 and nested.json() == SCOPE_CHILD
    assert dash.status_code == 200 and dash.json() == SCOPE_CHILD
    r = str(trace.resolve())
    assert [call.args for call in fake.calls()] == [
        ["list", "--children", "--", r],
        ["list", "--children", "--scope=tb.dut", "--", r],
        ["list", "--children", "--scope=-weird", "--", r],
    ]


def test_scope_route_refuses_unnamed_traces_foreign_host_unbuilt_store_and_bad_input(
    world, tmp_path, monkeypatch
):
    from booley.bwave import waveform_store

    fake = fake_native_binary(tmp_path / "engine", monkeypatch)
    fake.answer(
        "list", "--children", "--scope=tb.missing", returncode=2, stderr="ERROR: unknown scope\n"
    )
    fake.answer(
        "list", "--children", "--scope=tb.crash", returncode=1, stderr="ERROR: reader crash\n"
    )
    fake.answer("list", "--children", stdout=json.dumps(SCOPE_TOP))
    trace, unnamed = _named(world.wt), tmp_path / "unnamed.fst"
    unnamed.write_bytes(MINIMAL_FST_BYTES)
    unbuilt = world.wt / "sim" / "unbuilt.fst"
    unbuilt.write_bytes(b"not-an-fst")
    sessions.register_trace(unbuilt, "b", store=sessions.session_store(world.wt))
    with _client(world) as c:
        assert _scope(c, world.wt, trace, host="evil.example:8090").status_code == 403
        assert _scope(c, world.wt, trace, host="localhost:8090").status_code == 200
        before = len(fake.calls())
        for wt, tr, sc, code in [
            (world.wt, unnamed, None, 404),
            (world.wt, unbuilt, None, 409),
            (None, trace, None, 400),
            ("rel/wt", trace, None, 400),
            (world.wt, None, None, 400),
            (world.wt, "rel.fst", None, 400),
            (world.wt, trace, "", 400),
            (world.wt, trace, ["a", "b"], 400),
            (world.wt, trace, "tb\0x", 400),
        ]:
            assert _scope(c, wt, tr, scope=sc).status_code == code
        assert len(fake.calls()) == before
        assert _scope(c, world.wt, trace, scope="tb.missing").status_code == 400
        assert _scope(c, world.wt, trace, scope="tb.crash").status_code == 500
        monkeypatch.setattr(  # boundary: native B-Wave executable discovery on the host
            waveform_store, "native_bwave_binary", lambda: None
        )
        assert _scope(c, world.wt, trace).status_code == 503


@_NAMERS
def test_link_route_builds_inline_and_spillover_links_without_altering_existing_records(
    world, tmp_path, name
):
    from booley.bwave import view_records, view_url

    trace = name(world, world.wt)
    views = world.wt / ".booley" / "build" / "bwave" / "views"
    with _client(world) as c:
        short = _link(
            c,
            world.wt,
            _sel_body(world.wt, trace, end=str((1 << 64) - 1)),
            host="localhost:8090",
            origin="http://localhost:8090",
        )
        assert short.status_code == 200 and short.json()["record"] is None
        short_params = dict(waveform_query(short.json()["url"]))
        assert "trace" in short_params and "record" not in short_params
        sel0 = view_url.ViewSelection(
            str(world.wt), str(trace), (view_url.ViewRow("tb.clk", "h"),), 0, 5
        )
        existing = view_records.write_view_record(world.wt, sel0)
        existing_path = views / f"{existing.record_id}.json"
        existing_bytes = existing_path.read_bytes()
        alias = tmp_path / f"alias-{name.__name__}.fst"
        symlink_or_skip(alias, trace)
        long_rows = [
            {"name": f"tb.sig_{i:03d}_{'x' * 50}", "radix": "h", "color": None} for i in range(40)
        ]
        spilled = _link(c, world.wt, _sel_body(world.wt, alias, rows=long_rows))
        assert spilled.status_code == 200, spilled.text
        rec_id = spilled.json()["record"]
        assert isinstance(rec_id, str) and rec_id != existing.record_id
        assert _record_ref(spilled.json()["url"]) == view_url.ViewRecordRef(str(world.wt), rec_id)
        loaded = c.get(
            "/api/waveform/record", params={"worktree": str(world.wt), "record": rec_id}
        )
        assert loaded.status_code == 200 and loaded.json()["selection"]["trace"] == str(
            trace.resolve()
        )
        assert existing_path.read_bytes() == existing_bytes


def test_link_route_refuses_unnamed_traces_unbuilt_stores_and_invalid_selections(world, tmp_path):
    trace, unnamed = _named(world.wt), tmp_path / "unnamed.fst"
    unnamed.write_bytes(MINIMAL_FST_BYTES)
    unbuilt = world.wt / "sim" / "unbuilt.fst"
    unbuilt.write_bytes(b"not-an-fst")
    sessions.register_trace(unbuilt, "b", store=sessions.session_store(world.wt))
    views = world.wt / ".booley" / "build" / "bwave" / "views"
    bad: list[dict[str, object]] = [
        {"worktree": str(world.main)},
        {"worktree": "rel/wt"},
        {"rows": []},
        {"rows": [{"name": f"tb.s{i}", "radix": "h", "color": None} for i in range(257)]},
        {"rows": [{"name": "tb.clk", "radix": "x", "color": None}]},
        {"rows": [{"name": "tb.clk", "radix": "h", "color": "pink"}]},
        {"rows": [{"name": "tb.clk", "radix": "h", "color": ""}]},
        {"start": "20", "end": "10"},
        {"start": "0", "end": str(1 << 64)},
        {"start": "-1", "end": "10"},
        {"start": 0, "end": 10},
        {"groups": [{"name": "G", "rows": []}]},
        {"markers": [{"name": "", "tick": "5"}]},
        {"bracket": {"start": "50", "end": "50"}},
        {"cursor": "-5"},
        {"rows": [{"name": "tb.a\0b", "radix": "h", "color": None}]},
    ]
    with _client(world) as c:
        assert _link(c, world.wt, _sel_body(world.wt, unnamed)).status_code == 404
        assert _link(c, world.wt, _sel_body(world.wt, unbuilt)).status_code == 409
        for kw in bad:
            assert _link(c, world.wt, _sel_body(world.wt, trace, **kw)).status_code == 400, kw
        raw = json.dumps(_sel_body(world.wt, trace)).replace("tb.clk", "tb.\\ud800").encode()
        hdrs = {"origin": _ORIGIN, "content-type": "application/json"}
        res = c.post(
            "/api/waveform/link", params={"worktree": str(world.wt)}, content=raw, headers=hdrs
        )
        assert res.status_code == 400
    assert not views.exists() or list(views.glob("*.json")) == []


@pytest.mark.parametrize(
    ("headers", "content", "status", "fragment"),
    [
        ({"origin": "http://evil.example:8090"}, b"{}", 403, "own page"),
        ({}, b"{}", 403, "own page"),
        (
            {"host": "evil.example:8090", "origin": "http://evil.example:8090"},
            b"{}",
            403,
            "own page",
        ),
        ({"host": "localhost:8090", "origin": _ORIGIN}, b"{}", 403, "own page"),
        ({"host": "127.0.0.1:8090", "origin": "http://localhost:8090"}, b"{}", 403, "own page"),
        ({"origin": "https://127.0.0.1:8090"}, b"{}", 403, "own page"),
        (
            {"origin": _ORIGIN, "content-type": "application/x-www-form-urlencoded"},
            b"a=1",
            415,
            "JSON body",
        ),
        ({"origin": _ORIGIN}, b"{bad", 400, "not JSON"),
        ({"origin": _ORIGIN}, b"[]", 400, "JSON object"),
    ],
    ids=[
        "foreign-origin",
        "missing-origin",
        "rebound-host",
        "host-localhost-origin-ip",
        "host-ip-origin-localhost",
        "https-origin",
        "form-encoded",
        "bad-json",
        "json-list",
    ],
)
def test_link_route_enforces_post_guard_before_git_or_disk_reads(
    world, monkeypatch, headers, content, status, fragment
):
    git_fake = GitCommandFake.install(monkeypatch)
    git_fake.answer("worktree", returncode=128)
    views = world.wt / ".booley" / "build" / "bwave" / "views"
    hdrs = {"content-type": "application/json", **headers}
    with _client(world) as c:
        resp = c.post(
            "/api/waveform/link", params={"worktree": str(world.wt)}, content=content, headers=hdrs
        )
    assert resp.status_code == status and fragment in resp.json()["error"]
    assert git_fake.commands == [] and (not views.exists() or list(views.glob("*.json")) == [])


def test_hierarchy_picker_routes_serve_without_a_features_entry(world, tmp_path, monkeypatch):
    fake = fake_native_binary(tmp_path / "engine", monkeypatch)
    fake.answer("list", "--children", stdout=json.dumps(SCOPE_TOP))
    trace = _named(world.wt)
    body = _sel_body(world.wt, trace)
    served = capture_serving(monkeypatch)
    for toml_bytes in (
        b'[project]\nname = "demo"\n',
        b'[project]\nname = "demo"\n\n[features]\nenable = ["waveform-hierarchy-picker"]\n',
    ):
        (world.booley / "config" / "booley.toml").write_bytes(toml_bytes)
        assert _web().serve(world.main, 0) == 0
        app = served[-1][0]
        assert isinstance(app, Starlette)
        with TestClient(app, base_url=_ORIGIN) as c:
            page = c.get("/waveform")
            assert page.status_code == 200
            assert page.headers["content-security-policy"] == "default-src 'self'"
            _assert_waveform_assets(c, page.text)
            assert _scope(c, world.wt, trace).status_code == 200
            assert _link(c, world.wt, body).status_code == 200
