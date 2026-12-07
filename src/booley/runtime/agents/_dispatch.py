"""Wrapper around Agent CLI backends with start-notice disclosure and dispatch.

Entry points:
  - call_agent()              — dispatch to the configured backend
  - announce_agent_dispatch() — disclose a Booley-owned agent call on stderr

The actual SDK/CLI interaction lives in _claude_backend.py and _codex_backend.py.
"""

from __future__ import annotations

import logging
import sys
from collections.abc import Callable
from typing import Any

from booley.core.models import AgentCallParams, AgentResult

from . import _config

logger = logging.getLogger(__name__)


def announce_agent_dispatch(params: AgentCallParams) -> None:
    """Disclose a Booley-owned agent call once its backend confirmed the start."""
    role = params.label or "specialist"
    purpose = {
        "doctor-developer-probe": (
            "estimate the provider CLI's memory and check Specialist provider authorization for Doctor"
        ),
        "doctor-model-probe": (
            "check that the provider accepts a configured Specialist model for Doctor"
        ),
    }.get(role, "perform the requested Specialist analysis")
    actor = "provider probe" if role.startswith("doctor-") else "Specialist"
    print(f"Booley is starting the {role} {actor} to {purpose}.", file=sys.stderr)


def _once_start_notice(params: AgentCallParams) -> Callable[[], None]:
    """Return a callback that discloses the call at most once, whatever happens to stderr.

    Backends invoke it each time they see a start (every retried attempt, every
    message). A broken stderr must not abort or retry an already-running paid call.
    """
    announced = False

    def notify() -> None:
        nonlocal announced
        if announced:
            return
        announced = True
        try:
            announce_agent_dispatch(params)
        except (OSError, ValueError):
            logger.debug("Agent start notice could not be written", exc_info=True)

    return notify


async def call_agent(
    params: AgentCallParams,
    *,
    on_event: Any = None,
    get_config: Callable[[], _config.BackendConfig] | None = None,
) -> AgentResult:
    """Call an agent via the configured backend.

    Routes through BackendConfig: uses the backend of the call's Agent CLI (the
    default CLI unless ``params.agent_cli`` names another) with the caller-provided model.

    The backend runs the agent CLI/SDK as a plain subprocess — Booley is
    container-only (ADR 0028), so specialists already execute inside the
    Sandbox and the old per-call DockerSandboxBackend wrap is gone.
    """
    cfg = _config.get_backend_config() if get_config is None else get_config()

    backend = cfg.backend_for(params.agent_cli or cfg.settings.default_cli)
    return await backend.call(params, on_event=on_event, on_start=_once_start_notice(params))
