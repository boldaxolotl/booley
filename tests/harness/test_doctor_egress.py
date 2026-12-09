"""Doctor reports the Sandbox egress mode in a whole in-Sandbox run (#2132, #5939)."""

from __future__ import annotations

import errno
import ipaddress
import os
import threading
from pathlib import Path

import pytest

from booley.audit.diagnostic_results import Severity
from tests.harness.doctor_environment_support import patch_doctor_environment
from tests.harness.doctor_run_support import enter_sandbox, findings, run_doctor, write_project
from tests.harness.network_fake import NetworkFake
from tests.time_budget import hang_guard_s

# The public literals Doctor tries, and the deadline and thread name it uses (#5939).
DIRECT_TARGETS = (
    ("1.1.1.1", 443),
    ("1.1.1.1", 53),
    ("198.41.0.4", 53),
    ("2606:4700:4700::1111", 443),
    ("2606:4700:4700::1111", 53),
    ("2001:503:ba3e::2:30", 53),
)
PROBE_BUDGET_S = 3.5
THREAD_NAME = "booley-egress-probe"
_IDS = ("sandbox.egress-proxy", "sandbox.direct-egress", "sandbox.unproxied")
_PROXY = ("10.0.0.5", 3128)


def _os(code):
    return OSError(code, os.strerror(code))


def _direct(v4, v6=None):
    """Every direct target answers *v4* (IPv4) or *v6* (IPv6, default the same)."""
    return {t: v6 or v4 if ":" in t[0] else v4 for t in DIRECT_TARGETS}


@pytest.fixture
def network(monkeypatch):
    return NetworkFake().install(monkeypatch)


@pytest.fixture
def sandbox_doctor(monkeypatch, tmp_path):
    """A Project whose Doctor runs inside the Sandbox, with no ambient egress or proxy."""
    patch_doctor_environment(monkeypatch, tmp_path, write_project(tmp_path))
    for var in ("BOOLEY_EGRESS", "CLAUDECODE", "HTTP_PROXY", "HTTPS_PROXY", "http_proxy"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.delenv("https_proxy", raising=False)
    enter_sandbox(monkeypatch)
    return tmp_path


def _rows(root, needle):
    """Run the whole Doctor on *root*; return its rows whose message has *needle*."""
    return [f for f in run_doctor(root).findings if needle in f.message]


@pytest.mark.parametrize(
    ("mode", "resolves", "needle", "severity", "check_id", "fix", "flag"),
    [
        ("unproxied", False, "Unproxied Sandbox", Severity.WARN, "sandbox.unproxied", "", False),
        (None, False, "does not resolve", Severity.FAIL, None, "`booley session up`", False),
        (None, True, "booley-proxy", Severity.PASS, None, "", False),
        ("bogus", True, "BOOLEY_EGRESS", Severity.FAIL, None, "`proxy` or `unproxied`", False),
        ("unproxied", True, "Unproxied Sandbox", Severity.WARN, "sandbox.unproxied", "", True),
        ("bogus", True, "BOOLEY_EGRESS", Severity.FAIL, None, "`proxy` or `unproxied`", True),
        (None, True, "accepts connections", Severity.PASS, None, "", True),
    ],
    ids=[
        "unproxied",
        "unresolved-proxy",
        "resolved-proxy",
        "invalid-mode",
        "flag-unproxied",
        "flag-invalid",
        "flag-probed-proxy",
    ],
)
def test_egress_mode_row(
    sandbox_doctor,
    monkeypatch,
    network,
    feature_flags,
    mode,
    resolves,
    needle,
    severity,
    check_id,
    fix,
    flag,
):
    """Flag off, Doctor only resolves the proxy; with it on, an unproxied or invalid mode is unchanged."""
    if mode:
        monkeypatch.setenv("BOOLEY_EGRESS", mode)
    if flag:
        feature_flags.enable(sandbox_doctor / ".booley", "egress-probes")
    network.resolve = {"booley-proxy": ["127.0.0.1"]} if resolves else {}
    probing = flag and mode is None and resolves
    # Where Doctor must not probe, every connect would show open egress and a dead proxy.
    proxy = "accept" if probing else ConnectionRefusedError()
    network.answers = {
        ("127.0.0.1", 8080): proxy,
        **_direct(TimeoutError() if probing else "accept"),
    }

    rows = _rows(sandbox_doctor, needle)
    assert len(rows) == 1, f"no row with {needle}"
    [row] = rows

    assert (row.severity, row.check_id) == (severity, check_id)
    assert bool(row.fix) == bool(fix)
    assert fix in (row.fix or "")
    assert bool(network.connects) == probing


def test_unproxied_warning_is_waivable(sandbox_doctor, monkeypatch, network):
    monkeypatch.setenv("BOOLEY_EGRESS", "unproxied")
    doc = (Path(__file__).parents[2] / "docs/user/DOCTOR.md").read_text(encoding="utf-8")
    example = doc.split("```toml\n", 1)[1].split("```", 1)[0]
    (sandbox_doctor / ".booley" / "doctor-waivers.toml").write_bytes(example.encode())

    [row] = _rows(sandbox_doctor, "Unproxied Sandbox")

    assert row.severity is Severity.WAIVED


@pytest.mark.parametrize(
    ("delivered", "host"),
    [("http://proxy.corp:3128", "proxy.corp"), ("corp-gw:3128", "corp-gw")],
    ids=["with-scheme", "scheme-less"],
)
def test_delivered_proxy_host_is_the_one_resolved(
    sandbox_doctor, monkeypatch, network, delivered, host
):
    """A proxy the environment delivered (e.g. `booley shell`) is checked, not booley-proxy."""
    monkeypatch.setenv("HTTPS_PROXY", delivered)
    network.resolve = {host: ["127.0.0.1"]}

    [passed] = _rows(sandbox_doctor, host)

    assert passed.severity is Severity.PASS
    assert host in network.lookups
    assert "booley-proxy" not in network.lookups


@pytest.mark.parametrize(
    ("url", "resolve", "port", "v4", "v6", "phrases"),
    [
        (
            "http://proxy.corp:3128",
            ["10.0.0.5"],
            3128,
            TimeoutError(),
            _os(errno.ENETUNREACH),
            ("timed out", "network unreachable"),
        ),
        (
            "https://proxy.corp",
            ["10.0.0.5"],
            443,
            _os(errno.EHOSTUNREACH),
            _os(errno.EPERM),
            ("host unreachable", "denied locally"),
        ),
        (
            "http://127.0.0.1",
            None,
            80,
            _os(errno.EACCES),
            _os(errno.EAFNOSUPPORT),
            ("denied locally", "no IPv6 support"),
        ),
        (
            "localhost:3128",
            ["::1", "127.0.0.1"],
            3128,
            TimeoutError(),
            _os(errno.ENETUNREACH),
            ("timed out", "network unreachable"),
        ),
    ],
    ids=["named-proxy", "https-default-port", "loopback-literal", "loopback-name"],
)
def test_egress_probes_pass_when_the_proxy_answers_and_direct_egress_is_blocked(
    sandbox_doctor, monkeypatch, network, feature_flags, url, resolve, port, v4, v6, phrases
):
    feature_flags.enable(sandbox_doctor / ".booley", "egress-probes")
    monkeypatch.setenv("HTTPS_PROXY", url)
    host = url.split("//")[-1].split(":")[0]
    network.resolve = {host: resolve} if resolve else {}
    network.answers = {**_direct(v4, v6)}
    for address in resolve or [host]:
        network.answers[(address, port)] = (
            "accept" if address != "::1" else ConnectionRefusedError()
        )

    result = run_doctor(sandbox_doctor)

    assert [f for f in result.findings if f.check_id in _IDS] == []
    rows = [f for f in result.findings if "accepts connections" in f.message]
    assert len(rows) == 1, "no PASS row says the proxy accepts connections"
    [row] = rows
    assert host in row.message
    assert all(phrase in row.message for phrase in phrases)
    targets = {address for address, _ in DIRECT_TARGETS}
    direct = [c for c in network.connects if c[0] in targets]
    versions = [ipaddress.ip_address(c[0]).version for c in {(c[0],) for c in direct}]
    assert sorted(versions) == [4, 4, 6, 6]
    assert {c[1] for c in network.connects if c[0] not in targets} == {port}
    # One SYN resend must fit in a direct connect, or open egress on a lossy path reads as blocked.
    assert all(0 < c[2] <= PROBE_BUDGET_S for c in network.connects)
    assert all(c[2] >= 2 for c in direct)


_V6 = ("2606:4700:4700::1111", 443)
_BLOCK_OPEN = os.strerror(errno.EADDRNOTAVAIL)


@pytest.mark.parametrize(
    ("url", "resolve", "answers", "check_id", "needle", "fix"),
    [
        (
            "http://proxy.corp:3128",
            {"proxy.corp": None},
            {},
            "sandbox.egress-proxy",
            "does not resolve",
            "HTTPS_PROXY",
        ),
        (
            "http://proxy.corp:3128",
            {"proxy.corp": UnicodeError("label too long")},
            {},
            "sandbox.egress-proxy",
            "does not resolve",
            "HTTPS_PROXY",
        ),
        (
            "http://proxy.corp:3128",
            {},
            {_PROXY: ConnectionRefusedError()},
            "sandbox.egress-proxy",
            "refused",
            "`booley session up`",
        ),
        (
            "http://proxy.corp:3128",
            {},
            {_PROXY: TimeoutError()},
            "sandbox.egress-proxy",
            "timed out",
            "HTTPS_PROXY",
        ),
        ("socks5://proxy.corp", {}, {}, "sandbox.egress-proxy", "no valid port", "set a port"),
        ("http://proxy.corp:99999", {}, {}, "sandbox.egress-proxy", "no valid port", "set a port"),
        (
            "http://proxy.corp:3128",
            {"proxy.corp": "block"},
            {},
            "sandbox.egress-proxy",
            "did not answer in time",
            "HTTPS_PROXY",
        ),
        (
            "http://proxy.corp:3128",
            {},
            {("198.41.0.4", 53): "accept"},
            "sandbox.direct-egress",
            "198.41.0.4:53: connected",
            "restore",
        ),
        (
            "http://proxy.corp:3128",
            {},
            {_V6: ConnectionRefusedError()},
            "sandbox.direct-egress",
            "[2606:4700:4700::1111]:443: refused",
            "BOOLEY_EGRESS=unproxied",
        ),
        (
            "http://proxy.corp:3128",
            {},
            {("1.1.1.1", 53): _os(errno.EADDRNOTAVAIL)},
            "sandbox.direct-egress",
            f"1.1.1.1:53: {_BLOCK_OPEN}",
            "restore",
        ),
        (
            "http://proxy.corp:3128",
            {},
            {("2001:503:ba3e::2:30", 53): RuntimeError("x")},
            "sandbox.direct-egress",
            "[2001:503:ba3e::2:30]:53: RuntimeError",
            "restore",
        ),
        (
            "http://proxy.corp:3128",
            {},
            {("1.1.1.1", 443): "block"},
            "sandbox.direct-egress",
            "1.1.1.1:443: no result",
            "restore",
        ),
    ],
    ids=[
        "unresolved",
        "lookup-error",
        "refused",
        "proxy-timeout",
        "no-port",
        "bad-port",
        "blocked-lookup",
        "v4-accepts",
        "v6-refused",
        "unknown-errno",
        "unexpected-error",
        "blocked-connect",
    ],
)
def test_egress_probe_failures_are_not_waivable(
    sandbox_doctor,
    monkeypatch,
    network,
    feature_flags,
    url,
    resolve,
    answers,
    check_id,
    needle,
    fix,
):
    feature_flags.enable(sandbox_doctor / ".booley", "egress-probes")
    monkeypatch.setenv("HTTPS_PROXY", url)
    gate = threading.Event()
    network.resolve = {"proxy.corp": ["10.0.0.5"], **resolve}
    network.answers = {**_direct(TimeoutError()), _PROXY: "accept", **answers}
    for table in (network.resolve, network.answers):
        table.update({k: gate for k, v in table.items() if v == "block"})
    waivers = "".join(f'[[waiver]]\ncheck="{i}"\nreason="x"\npermanent=true\n' for i in _IDS)
    (sandbox_doctor / ".booley" / "doctor-waivers.toml").write_bytes(
        f"version=1\n{waivers}".encode()
    )
    before = set(threading.enumerate())

    result = run_doctor(sandbox_doctor)
    connected = len(network.connects)
    gate.set()
    for thread in set(threading.enumerate()) - before:
        if thread.name == THREAD_NAME:
            thread.join(hang_guard_s())

    rows = findings(result, check_id)
    assert len(rows) == 1, f"no {check_id} row"
    [row] = rows
    assert row.severity is Severity.FAIL
    assert needle in row.message
    assert fix in (row.fix or "")
    assert not [f for f in result.findings if "accepts connections" in f.message]
    assert len(network.connects) == connected
