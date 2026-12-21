"""Agent CLI configuration, dispatch, fallback, and error interfaces."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from booley.core.models import AgentCallParams, AgentResult

from . import _composition
from ._artifacts import configure_agent_call
from ._composition import (
    REASON_REFUSED,
    BackendConfig,
    ModelRun,
    call_with_fallback,
    entry_skip_reason,
    launch_credential_refusal,
    launch_settings,
)
from ._policy import (
    AgentProviderError,
    AgentTimeoutError,
    ContextExhaustedError,
    ModelUnavailableError,
    TransientAPIError,
    UsageLimitError,
)


def load_backend_config(project_root: Path, *, booley_dir: Path | None = None) -> BackendConfig:
    """Load Config settings and atomically replace Runtime backend composition."""
    if booley_dir is None:
        return _composition.load_backend_config(project_root)
    return _composition.load_backend_config(project_root, booley_dir=booley_dir)


def get_backend_config() -> BackendConfig:
    """Return the live Runtime backend, constructing it lazily when necessary."""
    return _composition.get_backend_config()


async def call_agent(params: AgentCallParams, *, on_event: Any = None) -> AgentResult:
    """Call an agent via the configured backend."""
    return await _composition.call_agent(params, on_event=on_event, get_config=get_backend_config)


__all__ = [
    "REASON_REFUSED",
    "AgentProviderError",
    "AgentTimeoutError",
    "ContextExhaustedError",
    "ModelRun",
    "ModelUnavailableError",
    "TransientAPIError",
    "UsageLimitError",
    "call_agent",
    "call_with_fallback",
    "configure_agent_call",
    "entry_skip_reason",
    "get_backend_config",
    "launch_credential_refusal",
    "launch_settings",
    "load_backend_config",
]
