"""Network probes of a ``proxy`` Sandbox's egress, and their grading (#5939).

The proxy must accept a connection, and direct connects to public addresses
must not get through. Every probe runs in its own daemon thread against one
deadline, so Doctor waits at most ``PROBE_BUDGET_S`` however the network or the
resolver behaves. A lookup the resolver never ends cannot be cancelled, so a
thread still running at the deadline is abandoned (it never delays exit, and
the proxy thread makes no connect after the deadline).

:func:`inspect_sandbox_egress` returns a :class:`DiagnosticReport` that grades the
declared egress mode and, for a ``proxy`` Sandbox, these probes; Doctor renders it.
Permitted effects: reads the process environment and the Sandbox's egress mode,
and opens the probe connections. It never changes a setting.
"""

from __future__ import annotations

import errno
import os
import socket
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import SplitResult, urlsplit

from booley.audit.diagnostic_results import DiagnosticReport, Findings
from booley.runtime import host_docker, runtime_context

__all__ = ["inspect_sandbox_egress"]

PROBE_BUDGET_S = 3.5
# Linux resends the first SYN after 1 s, so one lost SYN still connects.
DIRECT_TIMEOUT_S = 2.5
THREAD_NAME = "booley-egress-probe"
# Cloudflare on 443 and 53, root server A (Verisign, TCP DNS per RFC 7766) on 53.
DIRECT_TARGETS: tuple[tuple[str, int], ...] = (
    ("1.1.1.1", 443),
    ("1.1.1.1", 53),
    ("198.41.0.4", 53),
    ("2606:4700:4700::1111", 443),
    ("2606:4700:4700::1111", 53),
    ("2001:503:ba3e::2:30", 53),
)
_BLOCKED = {
    errno.ENETUNREACH: "network unreachable",
    errno.EHOSTUNREACH: "host unreachable",
    errno.EACCES: "denied locally",
    errno.EPERM: "denied locally",
}
_TIMED_OUT = "did not answer in time"


@dataclass(frozen=True)
class Probe:
    """One direct connect: its address and port, whether it got out, and what was seen."""

    label: str
    open: bool
    observed: str


@dataclass(frozen=True)
class EgressProbes:
    """The proxy's failure (None when it accepted a connection) and every direct probe."""

    proxy_error: str | None
    direct: tuple[Probe, ...]


def label(address: str, port: int) -> str:
    """``address:port``, with an IPv6 address in brackets."""
    return f"[{address}]:{port}" if ":" in address else f"{address}:{port}"


def _classify(exc: OSError, address: str) -> tuple[bool, str]:
    """(open, observed) for a failed connect; only a known block reads as blocked."""
    if isinstance(exc, TimeoutError):
        return False, "timed out"
    if exc.errno in _BLOCKED:
        return False, _BLOCKED[exc.errno]
    if exc.errno == errno.EAFNOSUPPORT:
        return False, f"no IPv{6 if ':' in address else 4} support"
    if isinstance(exc, ConnectionRefusedError):
        return True, "refused"
    return True, exc.strerror or str(exc)


def _direct(address: str, port: int) -> Probe:
    """Connect to a literal address; anything but a known block reads as open."""
    try:
        with socket.create_connection((address, port), timeout=DIRECT_TIMEOUT_S):
            return Probe(label(address, port), True, "connected")
    except OSError as exc:
        is_open, observed = _classify(exc, address)
    except Exception as exc:  # noqa: BLE001 - an unexpected error must read as open, never blocked
        is_open, observed = True, type(exc).__name__
    return Probe(label(address, port), is_open, observed)


def _proxy(host: str, port: int, deadline: float) -> str | None:
    """None when the proxy accepts a connection, else why it does not."""
    try:
        infos = socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)
    except Exception:  # noqa: BLE001 - any lookup error (e.g. an IDNA UnicodeError) is a failed lookup
        return "does not resolve"
    addresses = [str(info[4][0]) for info in infos]
    seen = "is not reachable"
    for index, address in enumerate(addresses):
        left = deadline - time.monotonic()
        if left <= 0:
            return _TIMED_OUT
        try:
            with socket.create_connection(
                (address, port), timeout=left / (len(addresses) - index)
            ):
                return None
        except OSError as exc:
            seen = f"is not reachable ({_classify(exc, address)[1]})"
    return seen


def _start(done: dict[str, object], key: str, work: Callable[[], object]) -> threading.Thread:
    """Run *work* in a daemon thread that stores its result under *key* when it finishes."""
    thread = threading.Thread(
        target=lambda: done.__setitem__(key, work()), name=THREAD_NAME, daemon=True
    )
    thread.start()
    return thread


def probe_egress(proxy: tuple[str, int] | None) -> EgressProbes:
    """Probe the direct targets and, when given, the proxy, within ``PROBE_BUDGET_S``."""
    deadline = time.monotonic() + PROBE_BUDGET_S
    done: dict[str, object] = {}
    threads = [
        _start(done, label(address, port), lambda a=address, p=port: _direct(a, p))
        for address, port in DIRECT_TARGETS
    ]
    if proxy is not None:
        threads.append(_start(done, "proxy", lambda: _proxy(proxy[0], proxy[1], deadline)))
    for thread in threads:
        thread.join(max(0.0, deadline - time.monotonic()))
    direct = tuple(
        found
        if isinstance(found := done.get(label(a, p)), Probe)
        else Probe(label(a, p), True, "no result")
        for a, p in DIRECT_TARGETS
    )
    error = done.get("proxy", _TIMED_OUT) if proxy is not None else None
    return EgressProbes(error if isinstance(error, str) else None, direct)


_DEFAULT_PROXY_PORTS = {"": 80, "http": 80, "https": 443}


def inspect_sandbox_egress() -> DiagnosticReport:
    """Report the declared Sandbox egress mode and probe a `proxy` Sandbox's egress.

    Outside a Booley-marked Sandbox Booley forces no egress setting, so the
    report is empty.
    """
    findings = Findings()
    if os.environ.get("BOOLEY_CONTAINER") != "1":
        return findings.report()
    try:
        mode = runtime_context.egress_mode()
    except runtime_context.EgressModeError as exc:
        findings.fail(
            str(exc),
            "set BOOLEY_EGRESS to `proxy` or `unproxied` in the Sandbox spec's containerEnv, then rebuild the Sandbox",
        )
        return findings.report()
    if mode == "unproxied":
        findings.warn(
            "Unproxied Sandbox (BOOLEY_EGRESS=unproxied): Booley does not force its "
            "egress proxy, so egress is not mediated by Booley",
            check_id="sandbox.unproxied",
        )
        return findings.report()
    _grade_probes(_effective_proxy_url(), findings)
    return findings.report()


def _effective_proxy_url() -> str:
    """The first proxy variable set, else Booley's own.

    Doctor runs after the entry point forced the proxy variables, so the first
    one set is Booley's unless one was delivered."""
    proxy_urls = (
        os.environ.get(var) for var in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy")
    )
    return next((url for url in proxy_urls if url), host_docker.PROXY_URL)


def _proxy_port(parts: SplitResult) -> int | None:
    """The port the proxy URL names, else its scheme's default; None when neither is valid."""
    try:
        port = parts.port
    except ValueError:
        return None
    return port if port is not None else _DEFAULT_PROXY_PORTS.get(parts.scheme)


def _grade_probes(proxy_url: str, findings: Findings) -> None:
    """FAIL a `proxy` Sandbox whose proxy does not answer or whose direct egress is open.

    The FAIL rows are not waivable: Doctor's waivers reach only WARN rows."""
    # A scheme-less value such as `corp:3128` parses with no hostname unless
    # given the netloc marker.
    parts = urlsplit(proxy_url if "//" in proxy_url else f"//{proxy_url}")
    host = parts.hostname or host_docker.PROXY_HOST
    port = _proxy_port(parts)
    failed = port is None
    if port is None:
        findings.fail(
            f"proxy URL for host {host} names no valid port; agent and model-service calls cannot leave this Sandbox",
            "set a port in the proxy URL that HTTPS_PROXY or HTTP_PROXY names in the Sandbox spec's containerEnv",
            check_id="sandbox.egress-proxy",
        )
    result = probe_egress(None if port is None else (host, port))
    target = label(host, port or 0)
    if result.proxy_error is not None:
        failed = True
        findings.fail(
            f"egress proxy {target} {result.proxy_error}; agent and model-service calls cannot leave this Sandbox",
            "start the proxy that HTTPS_PROXY or HTTP_PROXY names in the Sandbox spec's containerEnv (for a Booley-issued Sandbox, run `booley bootstrap` on the host), or declare an Unproxied Sandbox with BOOLEY_EGRESS=unproxied in a hand-written spec's containerEnv",
            check_id="sandbox.egress-proxy",
        )
    seen = ", ".join(f"{probe.label}: {probe.observed}" for probe in result.direct if probe.open)
    if seen:
        failed = True
        findings.fail(
            f"direct egress is open, bypassing the egress proxy ({seen})",
            "restore the Sandbox's block on direct egress (Booley's internal network, or the spec's own rules), or declare an Unproxied Sandbox with BOOLEY_EGRESS=unproxied, which Doctor reports as the waivable WARN `sandbox.unproxied`",
            check_id="sandbox.direct-egress",
        )
    if not failed:
        tried = ", ".join(f"{probe.label}: {probe.observed}" for probe in result.direct)
        findings.pass_(
            f"egress proxy {target} accepts connections; direct connects blocked ({tried})"
        )
