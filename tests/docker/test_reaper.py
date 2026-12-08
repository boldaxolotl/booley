"""Tests for the Sandbox idle reaper (ADR 0018 WS2).

The Docker CLI is the shared fake on ``PATH``, so the reaper's own runner and its
``--host`` pin run for real. The Engine API is stood in for with ``exec_inspector``.
"""

from __future__ import annotations

import functools
import http.client
import json
import subprocess

import pytest
from tests.fake_docker_executable import install_fake_docker

from booley.docker import reaper
from booley.docker.reaper import SessionContainer, parse_docker_time, select_reap

_SOCKET_ARGS = ["--host", "unix:///var/run/docker.sock"]
_STARTED = "{{.State.StartedAt}}"
_EXEC_IDS = "{{json .ExecIDs}}"
_LABELS = "{{json .Config.Labels}}"
_NAMES = "ps {{.Names}}"
# What the reaper's heartbeat read script prints when the Sandbox has no heartbeat file.
_NO_HEARTBEAT = "__BOOLEY_HEARTBEAT_MISSING__"


@pytest.fixture
def docker(tmp_path, monkeypatch):
    """One idle, unlicensed Sandbox ``abc``: started and last active at epoch 10, no execs."""
    return install_fake_docker(
        tmp_path / "docker-bin",
        monkeypatch,
        {
            _NAMES: (0, "abc\tname"),
            _STARTED: (0, "1970-01-01T00:00:10Z"),
            "exec": (0, "10.0"),
            _EXEC_IDS: (0, "[]"),
            _LABELS: (0, "{}"),
        },
    )


def _calls(docker):
    """The Docker commands run, without the socket pin."""
    return [call[2:] for call in docker.calls]


def _lifecycle(docker):
    return [call for call in _calls(docker) if call[0] in {"stop", "rm", "network"}]


def _in_turn(docker, words, *answers):
    docker.answer_in_turn(words, answers=[(code, text, "") for code, text in answers])


def _reap(now=1000, idle_timeout=100, inspector=lambda eid: {"Running": False}, **options):
    return reaper.reap_once(
        now=now, idle_timeout=idle_timeout, exec_inspector=inspector, **options
    )


def _licensed(docker):
    labels = {reaper.LICENSE_LABEL: "site-a", reaper.PROJECT_LABEL: "b" * 64}
    docker.answer(_LABELS, stdout=json.dumps(labels))


def _sc(cid, started, last=None, attachments=0):
    return SessionContainer(
        id=cid,
        name=cid,
        started_at=started,
        last_activity=started if last is None else last,
        attachments=attachments,
    )


@pytest.mark.parametrize(
    "containers,expected",
    [
        pytest.param([_sc("a", 960), _sc("b", 970), _sc("c", 980)], [], id="all-fresh-over-cap"),
        pytest.param([_sc("stale", 0), _sc("a", 10, 990)], ["stale"], id="stale-among-fresh"),
        pytest.param([_sc("b", 20), _sc("c", 30, 990), _sc("a", 10)], ["a", "b"], id="order"),
        pytest.param([_sc("a", 0, attachments=1)], [], id="attached"),
    ],
)
def test_select_reap_stops_only_idle_sandboxes_in_start_order(containers, expected):
    assert select_reap(containers, now=1000, idle_timeout=100) == expected


@pytest.mark.parametrize(
    "value,expected",
    [
        ("1970-01-01T00:00:10.123456789Z", 10.123456),
        ("1970-01-01T00:00:05Z", 5.0),
        ("0001-01-01T00:00:00Z", None),
        ("", None),
        ("   ", None),
        ("not-a-time", None),
    ],
)
def test_parse_docker_time(value, expected):
    assert parse_docker_time(value) == expected


@pytest.mark.parametrize(
    "started,heartbeat,expected",
    [
        pytest.param("00:00:10", (0, "999.0"), (10.0, 999.0), id="heartbeat-wins"),
        # A restarted container keeps the previous session's heartbeat file.
        pytest.param("23:59:00", (0, "10.0"), (86340.0, 86340.0), id="restart-clamp"),
        pytest.param("00:00:42", (1, ""), (42.0, 42.0), id="no-heartbeat"),
    ],
)
def test_collect_takes_activity_from_heartbeat_clamped_to_start(
    docker, started, heartbeat, expected
):
    docker.answer(_STARTED, stdout=f"1970-01-01T{started}Z")
    _in_turn(docker, "exec", heartbeat)

    assert [(c.started_at, c.last_activity) for c in reaper.collect()] == [expected]


_MISSING = {"exec": [(0, _NO_HEARTBEAT)]}


@pytest.mark.parametrize(
    "replies,expected",
    [
        pytest.param({}, ["abc"], id="stale"),
        pytest.param({"exec": [(0, "10.0"), (0, "999.0")]}, [], id="fresh-at-revalidation"),
        pytest.param({"exec": [(0, "10.0"), (1, "")]}, [], id="read-fails-at-revalidation"),
        # Over the host's session cap, yet all active: the reaper owns idle policy only.
        pytest.param(
            {_NAMES: [(0, "old\told\nnew\tnew")], "exec": [(0, "999.0")]}, [], id="fresh-over-cap"
        ),
        pytest.param({_LABELS: [(1, "")]}, [], id="license-ownership-unknown"),
        pytest.param({_EXEC_IDS: [(0, "null")], **_MISSING}, ["abc"], id="null-ids-no-heartbeat"),
        pytest.param({_EXEC_IDS: [(0, "[]")], **_MISSING}, ["abc"], id="no-ids-no-heartbeat"),
        pytest.param({_EXEC_IDS: [(0, "{}")]}, [], id="ids-object"),
        pytest.param({_EXEC_IDS: [(0, '"abc"')]}, [], id="ids-string"),
        pytest.param({_EXEC_IDS: [(0, "[1]")]}, [], id="ids-number"),
        pytest.param({_EXEC_IDS: [(0, '["../../x"]')]}, [], id="ids-path"),
        pytest.param({_EXEC_IDS: [(0, "invalid")]}, [], id="ids-not-json"),
        pytest.param({_EXEC_IDS: [(1, "[]")]}, [], id="ids-fail-at-collection"),
        pytest.param({_EXEC_IDS: [(0, "[]"), (1, "[]")]}, [], id="ids-fail-at-revalidation"),
    ],
)
def test_reap_once_revalidates_before_stopping(docker, replies, expected):
    for words, answers in replies.items():
        _in_turn(docker, words, *answers)

    assert _reap() == expected
    assert _lifecycle(docker) == [["stop", cid] for cid in expected]


def test_exec_id_inspection_timeout_keeps_sandbox(docker):
    docker.raise_on(_EXEC_IDS, error=subprocess.TimeoutExpired("docker", 30))

    assert _reap(run=functools.partial(docker.runner, timeout=30)) == []
    assert _lifecycle(docker) == []


def test_licensed_session_is_removed_with_its_topology(docker):
    _licensed(docker)

    assert _reap() == ["abc"]
    session = "b" * 16
    assert _lifecycle(docker) == [
        ["stop", "abc"],
        ["rm", "-f", "abc"],
        ["rm", "-f", f"booley-license-relay-{session}"],
        ["network", "rm", f"booley-license-outbound-{session}"],
        ["network", "rm", f"booley-license-private-{session}"],
    ]


def test_licensed_cleanup_reports_every_residual(docker):
    docker.answer("rm", code=1, stderr="cannot remove")

    assert reaper.cleanup_licensed_session("abc", "c" * 64) == (
        "container:abc",
        "container:booley-license-relay-cccccccccccccccc",
        "network:booley-license-outbound-cccccccccccccccc",
        "network:booley-license-private-cccccccccccccccc",
    )


@pytest.mark.parametrize(
    "licensed,survivor,removed",
    [
        pytest.param(True, "", True, id="orphaned"),
        pytest.param(True, "def", False, id="session-survives"),
        pytest.param(False, "", False, id="relay-names-no-project"),
    ],
)
def test_license_relay_topology_is_removed_only_without_a_project_session(
    docker, licensed, survivor, removed
):
    if licensed:
        _licensed(docker)
    docker.answer(_NAMES, stdout="")
    docker.answer("ps", "-aq", "label=booley.role=license-relay", stdout="relay")
    docker.answer("ps", "-aq", f"label={reaper.PROJECT_LABEL}={'b' * 64}", stdout=survivor)

    assert _reap() == []
    session = "b" * 16
    topology = [
        ["rm", "-f", f"booley-license-relay-{session}"],
        ["network", "rm", f"booley-license-outbound-{session}"],
        ["network", "rm", f"booley-license-private-{session}"],
    ]
    assert _lifecycle(docker) == (topology if removed else [])


def _running(entrypoint, *arguments):
    return {
        "Running": True,
        "ProcessConfig": {"entrypoint": entrypoint, "arguments": list(arguments)},
    }


def _reader_exec(docker):
    """The Engine's view of the heartbeat read the reaper has just run."""
    read = next(call for call in _calls(docker) if call[0] == "exec")
    return _running(read[2], *read[3:])


_LIVE = "live client attachments"
_UNKNOWN = "unknown client exec inspection"


@pytest.mark.parametrize(
    "observe,reaped,logged",
    [
        pytest.param(lambda d: _running("code", "sentinel-secret"), [], _LIVE, id="live-client"),
        pytest.param(lambda d: _running("sh", "sentinel-secret"), [], _LIVE, id="live-shell"),
        pytest.param(lambda d: {"Running": False}, ["abc"], "no " + _LIVE, id="exited"),
        pytest.param(_reader_exec, ["abc"], "no " + _LIVE, id="own-heartbeat-reader"),
        pytest.param(lambda d: {}, [], _UNKNOWN, id="empty"),
        pytest.param(lambda d: {"Running": 1}, [], _UNKNOWN, id="running-number"),
        pytest.param(lambda d: {"Running": "true"}, [], _UNKNOWN, id="running-string"),
        pytest.param(lambda d: {"Running": True}, [], _UNKNOWN, id="no-process"),
        pytest.param(
            lambda d: {"Running": True, "ProcessConfig": {"entrypoint": "sh", "arguments": None}},
            [],
            _UNKNOWN,
            id="no-arguments",
        ),
    ],
)
def test_client_exec_classification_decides_reaping(docker, caplog, observe, reaped, logged):
    docker.answer(_EXEC_IDS, stdout='["abc123"]')

    with caplog.at_level("INFO"):
        assert _reap(inspector=lambda eid: observe(docker)) == reaped

    assert logged in caplog.text
    assert "sentinel-secret" not in caplog.text
    assert _lifecycle(docker) == [["stop", cid] for cid in reaped]


@pytest.mark.parametrize("final", [False, True], ids=["collection", "revalidation"])
@pytest.mark.parametrize(
    "error", [OSError(), ValueError(), http.client.BadStatusLine("broken")], ids=repr
)
def test_inspector_failure_in_either_phase_preserves_sandbox(docker, error, final):
    docker.answer(_EXEC_IDS, stdout='["abc123"]')
    observations = iter([False, True] if final else [True])

    def inspect(eid):
        if next(observations):
            raise error
        return {"Running": False}

    assert _reap(inspector=inspect) == []
    assert _lifecycle(docker) == []


@pytest.mark.parametrize("states", [[True], [False, True]], ids=["collection", "revalidation"])
def test_licensed_attachment_preserves_topology(docker, states):
    _licensed(docker)
    docker.answer(_EXEC_IDS, stdout='["abc123"]')
    observations = iter(states)

    assert _reap(inspector=lambda eid: {**_running("sh"), "Running": next(observations)}) == []
    assert _lifecycle(docker) == []


@pytest.mark.parametrize("other", ["unknown", "own-heartbeat-reader"])
def test_definite_attachment_wins_over_other_exec(docker, other):
    docker.answer(_EXEC_IDS, stdout='["abc123", "def456"]')

    def inspect(eid):
        if eid == "def456":
            return _running("cat")
        if other == "unknown":
            raise ValueError("disappeared")
        return _reader_exec(docker)

    containers = reaper.collect(exec_inspector=inspect)

    assert containers[0].attachments == 1
    assert select_reap(containers, now=10000, idle_timeout=1) == []


def test_docker_cli_is_pinned_to_the_mounted_socket(docker, monkeypatch, tmp_path):
    monkeypatch.setenv("DOCKER_HOST", "tcp://elsewhere")
    monkeypatch.setenv("DOCKER_CONTEXT", "other")
    monkeypatch.setenv("DOCKER_CONFIG", str(tmp_path))

    assert reaper.list_session_containers() == [("abc", "name")]
    assert docker.calls[0][:2] == _SOCKET_ARGS
    assert not {"DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG"} & set(
        docker.docker_environments[0]
    )


def test_engine_socket_is_fixed_bounded_and_closed(monkeypatch):
    calls = []

    class Socket:
        def settimeout(self, timeout):
            assert 0 < timeout <= 5
            calls.append("bounded")

        def connect(self, path):
            calls.append(path)
            raise ConnectionRefusedError

        def close(self):
            calls.append("closed")

    # The production image is Linux; exercise its adapter with a complete fake on Windows.
    monkeypatch.setattr(reaper.socket, "AF_UNIX", 1, raising=False)
    monkeypatch.setattr(reaper.socket, "socket", lambda *args: Socket())

    with pytest.raises(ConnectionRefusedError):
        reaper.inspect_exec("abc123")

    assert calls == ["bounded", "/var/run/docker.sock", "closed"]


# Larger than the response limit, and still valid JSON once truncated.
_OVERSIZED = b'{"Running": false}' + b" " * (4 * 2**20)


@pytest.mark.parametrize(
    "body,status,failure,error",
    [
        pytest.param(b'{"Running": false}', 200, None, None, id="valid"),
        pytest.param(b"{}", 404, None, ValueError, id="http-error"),
        pytest.param(b"[]", 200, None, ValueError, id="non-object"),
        pytest.param(b"broken", 200, None, ValueError, id="invalid-json"),
        pytest.param(b"\xff", 200, None, ValueError, id="invalid-utf8"),
        pytest.param(_OVERSIZED, 200, None, ValueError, id="oversized"),
        pytest.param(
            b"",
            200,
            http.client.BadStatusLine("broken"),
            http.client.HTTPException,
            id="bad-status",
        ),
        pytest.param(
            b"", 200, http.client.IncompleteRead(b""), http.client.HTTPException, id="incomplete"
        ),
    ],
)
def test_engine_response_is_validated_and_connection_closed(
    monkeypatch, body, status, failure, error
):
    calls = []

    class Response:
        def read(self, amount):
            # An unbounded read would buffer the whole body before rejecting it.
            assert isinstance(amount, int) and 0 < amount < len(_OVERSIZED)
            return body[:amount]

    response = Response()
    response.status = status

    class Connection:
        def request(self, method, path):
            calls.append((method, path))
            if failure:
                raise failure

        def getresponse(self):
            return response

        def close(self):
            calls.append("closed")

    # inspect_exec opens the fixed /var/run/docker.sock, which a test cannot serve.
    monkeypatch.setattr(  # boundary: the HTTP connection to the Engine socket
        reaper, "_EngineConnection", Connection
    )

    if error:
        with pytest.raises(error):
            reaper.inspect_exec("abc123")
    else:
        assert reaper.inspect_exec("abc123") == {"Running": False}
    assert calls == [("GET", "/exec/abc123/json"), "closed"]
