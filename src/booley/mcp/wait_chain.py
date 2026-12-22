"""One inline-wait budget for the calls one caller makes back to back (#7701).

A client may start several tool calls in one turn. Each would wait its full inline
wait, so the turn would last several waits and could outlast the client's own
limit. Calls of one owner that overlap, or start within ``CHAIN_GAP_SECONDS`` of the
previous call's return, form a chain that shares one deadline.
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass

# Clients start queued tool calls within milliseconds; a model needs several
# seconds to begin a new turn.
CHAIN_GAP_SECONDS = 1.0


@dataclass
class _Chain:
    deadline: float
    in_flight: int = 0
    returned_at: float = 0.0


class WaitChains:
    """The live chain of every owner; used from one asyncio loop, so it needs no lock."""

    def __init__(self) -> None:
        self._chains: dict[str, _Chain] = {}

    @contextmanager
    def bounded(self, owner: str, requested: float, budget: float) -> Iterator[float]:
        """Yield how long this call may wait: *requested*, cut to what its chain has left."""
        now = time.monotonic()
        chain = self._chains.get(owner)
        if chain is None or (chain.in_flight == 0 and now - chain.returned_at > CHAIN_GAP_SECONDS):
            self._chains = {
                key: other
                for key, other in self._chains.items()
                if other.in_flight or now - other.returned_at <= CHAIN_GAP_SECONDS
            }
            chain = self._chains[owner] = _Chain(deadline=now + budget)
        chain.in_flight += 1
        try:
            yield min(requested, max(0.0, chain.deadline - now))
        finally:
            chain.in_flight -= 1
            chain.returned_at = time.monotonic()
