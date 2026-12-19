"""The agent client and thread a call comes from, recorded on each Job it starts."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from starlette.requests import Request

from booley.mcp.caller_checkout import codex_client, declared_header
from booley.runtime.mcp_config import T3_THREAD_HEADER

MAX_THREAD_ID = 1024


def valid_thread_id(value: object) -> bool:
    """Bound client metadata and reject controls or unencodable Unicode."""
    return isinstance(value, str) and 0 < len(value) <= MAX_THREAD_ID and value.isprintable()


@dataclass(frozen=True, slots=True)
class AgentThread:
    """``client`` is ``claude`` or ``codex``; ``thread`` is its thread id, if it has one."""

    client: str
    thread: str | None


def resolve_agent_thread(
    client_name: str, metadata: Mapping[str, Any], request: Request | None
) -> AgentThread | None:
    """The caller's client and thread, or ``None`` for a client that is neither Claude nor Codex.

    Codex names its thread in ``_meta``. A Claude caller's T3 Code thread is in the
    ``X-Booley-T3-Thread`` header its configured entry sends.
    """
    if codex_client(client_name, metadata):
        thread = metadata.get("threadId")
        return AgentThread("codex", str(thread) if valid_thread_id(thread) else None)
    if "claude" not in client_name.lower():
        return None
    thread = declared_header(request, T3_THREAD_HEADER)
    return AgentThread("claude", thread if thread and valid_thread_id(thread) else None)
