"""Doctor's Sandbox-side check of the HTTP MCP server (issue #4227)."""

from __future__ import annotations

import socket
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
from tests.mcp_server_launch_fake import McpServerLaunchFake
from tests.sandbox_venue_fake import place
from tests.time_budget import scaled

from booley.audit.diagnostic_results import DiagnosticReport, Findings, Severity
from booley.runtime.runtime_context import RuntimeLocation
from booley.runtime.session import incontainer_setup as reg


def _must_not_grade(catalog: object) -> DiagnosticReport:
    raise AssertionError(f"a server that is not serving must not be graded: {catalog!r}")


@pytest.fixture
def closed_port(monkeypatch: pytest.MonkeyPatch) -> Iterator[int]:
    """A loopback port that is bound, so nobody else takes it, but never listened on."""
    with McpServerLaunchFake.installed(monkeypatch) as server:
        yield server.port.getsockname()[1]


def test_serving_port_passes_with_restart_hint(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:1")
    monkeypatch.setenv("NO_PROXY", "")
    monkeypatch.setenv("no_proxy", "")
    with McpServerLaunchFake.installed(monkeypatch) as server:
        server.serve()
        port = server.port.getsockname()[1]
        report = reg.inspect_http_server(
            reg.HttpServerInspectionRequest(("claude",), tmp_path / "absent.log")
        )

    assert [finding.severity for finding in report.findings] == [Severity.PASS]
    message = report.findings[0].message
    assert f"127.0.0.1:{port}" in message
    assert "answers" in message
    assert "booley" in message
    assert "start it again" in message
    assert report.details == ()


@pytest.mark.parametrize("served", [{"tools": ["bwave"], "errors": []}, None])
def test_serving_server_appends_its_graded_catalog(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, served: dict[str, object] | None
) -> None:
    graded: list[object] = []

    def grade(catalog: object) -> DiagnosticReport:
        graded.append(catalog)
        findings = Findings()
        findings.warn("graded catalog", check_id="interactive.mcp-tool-advisory-missing")
        findings.detail("    graded detail")
        return findings.report()

    with McpServerLaunchFake.installed(monkeypatch) as server:
        server.serve(catalog=served)
        report = reg.inspect_http_server(
            reg.HttpServerInspectionRequest(("claude",), tmp_path / "absent.log", grade)
        )

    assert graded == [served]
    assert [f.severity for f in report.findings] == [Severity.PASS, Severity.WARN]
    assert report.findings[1].message == "graded catalog"
    assert [(d.after_finding, d.message) for d in report.details] == [(2, "    graded detail")]


@pytest.mark.parametrize("kind", ["http", "silent"])
def test_a_foreign_listener_fails_as_held_by_another_process(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, kind: str
) -> None:
    with McpServerLaunchFake.installed(monkeypatch) as server:
        server.occupy(kind)
        port = server.port.getsockname()[1]
        start = time.monotonic()
        report = reg.inspect_http_server(
            reg.HttpServerInspectionRequest(
                ("claude",), tmp_path / "absent.log", grade_catalog=_must_not_grade
            )
        )

    assert time.monotonic() - start < scaled(5)
    assert [finding.severity for finding in report.findings] == [Severity.FAIL]
    finding = report.findings[0]
    assert f"127.0.0.1:{port} is held by another process" in finding.message
    assert "BOOLEY_MCP_HTTP_PORT" in finding.fix
    assert "incontainer_register" in finding.fix
    assert report.details == ()


def test_a_negative_chunk_length_is_not_an_identity_answer() -> None:
    reply = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n-10000000000000000\r\n"
    reader, writer = socket.socketpair()
    with reader, writer:
        writer.sendall(reply)
        writer.shutdown(socket.SHUT_WR)
        assert reg._loopback_json(reader, 1, "/") is None  # pyright: ignore[reportPrivateUsage]


@pytest.mark.parametrize("hand_written", [False, True])
def test_not_serving_fails_with_log_tail_and_remedy(
    closed_port: int, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, hand_written: bool
) -> None:
    if hand_written:
        place(monkeypatch, RuntimeLocation.HAND_WRITTEN_SANDBOX)
    log = tmp_path / "server.log"
    lines = [f"line {number}" for number in range(1, 13)]
    log.write_text("\n\n".join(lines) + "\n\n", encoding="utf-8", newline="\n")

    report = reg.inspect_http_server(
        reg.HttpServerInspectionRequest(
            ("claude",),
            log,
            grade_catalog=_must_not_grade,
            memory_events_path=tmp_path / "absent.events",
        )
    )

    assert [finding.severity for finding in report.findings] == [Severity.FAIL]
    finding = report.findings[0]
    assert f"127.0.0.1:{closed_port}" in finding.message
    assert ("incontainer_register" in finding.fix) is hand_written
    assert ("postStartCommand" in finding.fix) is hand_written
    assert ("booley init --seed" in finding.fix) is not hand_written
    assert "rebuild or reopen" in finding.fix
    assert [detail.message for detail in report.details] == [
        f"last 8 line(s) of {log}:",
        *(f"    line {number}" for number in range(5, 13)),
    ]
    assert all(detail.verbose_only is False for detail in report.details)


@pytest.mark.parametrize("kind", ["absent", "unreadable", "empty"])
def test_not_serving_reports_unusable_log(closed_port: int, tmp_path: Path, kind: str) -> None:
    log = tmp_path / "server.log"
    if kind == "unreadable":
        log.mkdir()
    elif kind == "empty":
        log.write_bytes(b"\n  \n")

    report = reg.inspect_http_server(
        reg.HttpServerInspectionRequest(
            ("codex",), log, memory_events_path=tmp_path / "absent.events"
        )
    )

    assert [finding.severity for finding in report.findings] == [Severity.FAIL]
    assert "booley init --seed" in report.findings[0].fix
    assert f"127.0.0.1:{closed_port}" in report.findings[0].message
    (detail,) = report.details
    assert f"server log {log} is {kind}" in detail.message
    assert detail.verbose_only is False


def test_not_serving_with_cgroup_oom_kills_mentions_oom_and_memory(
    closed_port: int, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    log = tmp_path / "server.log"
    events = tmp_path / "memory.events"

    events.write_bytes(b"oom 1\noom_kill 1\n")
    report = reg.inspect_http_server(
        reg.HttpServerInspectionRequest(
            ("claude",), log, grade_catalog=_must_not_grade, memory_events_path=events
        )
    )
    assert [f.severity for f in report.findings] == [Severity.FAIL]
    assert f"127.0.0.1:{closed_port}" in report.findings[0].message
    assert "1 OOM kill" in report.findings[0].fix
    assert "1 OOM kills" not in report.findings[0].fix
    assert "raise [sandbox].memory" in report.findings[0].fix
    assert "recreate the Sandbox" in report.findings[0].fix

    events.write_bytes(b"oom 2\noom_kill 3\n")
    report = reg.inspect_http_server(
        reg.HttpServerInspectionRequest(("claude",), log, memory_events_path=events)
    )
    assert "3 OOM kills" in report.findings[0].fix
    assert "raise [sandbox].memory" in report.findings[0].fix

    events.write_bytes(b"oom 1\noom_kill 0\n")
    report = reg.inspect_http_server(
        reg.HttpServerInspectionRequest(("claude",), log, memory_events_path=events)
    )
    assert report.findings[0].fix == (
        "run `booley init --seed` on the host, then rebuild or reopen the Sandbox"
    )

    place(monkeypatch, RuntimeLocation.HAND_WRITTEN_SANDBOX)
    events.write_bytes(b"oom 2\noom_kill 2\n")
    report = reg.inspect_http_server(
        reg.HttpServerInspectionRequest(("claude",), log, memory_events_path=events)
    )
    fix = report.findings[0].fix
    assert "2 OOM kills" in fix
    assert "devcontainer spec" in fix
    assert "[sandbox].memory is not applied" in fix
    assert "raise [sandbox].memory" not in fix
    assert "on the host" not in fix
    assert "session refresh" not in fix


def test_no_agent_cli_skips(tmp_path: Path) -> None:
    report = reg.inspect_http_server(
        reg.HttpServerInspectionRequest((), tmp_path / "x.log", grade_catalog=_must_not_grade)
    )

    assert [finding.severity for finding in report.findings] == [Severity.SKIP]
    assert "allows no Agent CLI" in report.findings[0].message
