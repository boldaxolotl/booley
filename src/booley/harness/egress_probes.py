"""Doctor's network probes of a ``proxy`` Sandbox's egress (#5939).

The proxy must accept a connection, and direct connects to public addresses
must not get through. Every probe runs in its own daemon thread against one
deadline, so Doctor waits at most ``PROBE_BUDGET_S`` however the network or the
resolver behaves. A lookup the resolver never ends cannot be cancelled, so a
thread still running at the deadline is abandoned (it never delays exit, and
the proxy thread makes no connect after the deadline).
"""

from __future__ import annotations

import errno
import socket
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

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
