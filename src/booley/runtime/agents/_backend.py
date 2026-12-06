"""Agent backend protocol implemented by Developer Agent runtime backends."""

from __future__ import annotations

from typing import Any, Protocol, runtime_checkable

from booley.core.models import AgentCallParams, AgentResult

# --- Protocol (the interface) ---


@runtime_checkable
class AgentBackend(Protocol):
    """Minimal interface every agent backend must satisfy."""

    @property
    def name(self) -> str:
        """Short human-readable label (used in logs)."""
        ...

    async def call(self, params: AgentCallParams, **kwargs: Any) -> AgentResult:
        """Run an agent with the given params and return the result.

        Optional keyword ``on_start``: a callable the backend invokes once it
        confirms the agent started (the child spawned, or the first message
        arrived). It may be invoked more than once (per attempt or message), so
        callers pass an idempotent callable, and it must not raise: a raise
        would abort a call that is already running.
        """
        ...

    def health_check(self) -> str | None:
        """Quick local configuration probe.

        Returns None if healthy, or a human-readable warning string.
        Must be fast: no CLI launch or network calls.
        """
        ...
