"""Agent CLI configuration, dispatch, fallback, error, and text-only interfaces."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from booley.core.models import AgentCallParams, AgentResult

from . import _config, _dispatch
from ._backend import AgentBackend
from ._config import BackendConfig, launch_settings, set_backend_config
from ._errors import (
    AgentAuthError,
    AgentProviderError,
    AgentTimeoutError,
    ContextExhaustedError,
    ModelUnavailableError,
    TransientAPIError,
    UsageLimitError,
    is_context_exhausted,
    is_model_refusal,
    is_usage_limit,
    model_unavailable_error,
)
from ._execution import configure_agent_call, resolve_agent_artifacts
from ._fallback import REASON_REFUSED, ModelRun, call_with_fallback, entry_skip_reason
from ._text_only import prepare_codex_text_only


def load_backend_config(project_root: Path, *, booley_dir: Path | None = None) -> BackendConfig:
    """Load Config settings and atomically replace Runtime backend composition."""
    if booley_dir is None:
        return _config.load_backend_config(project_root)
    return _config.load_backend_config(project_root, booley_dir=booley_dir)


def get_backend_config() -> BackendConfig:
    """Return the live Runtime backend, constructing it lazily when necessary."""
    return _config.get_backend_config()


async def call_agent(params: AgentCallParams, *, on_event: Any = None) -> AgentResult:
    """Call an agent via the configured backend."""
    return await _dispatch.call_agent(params, on_event=on_event, get_config=get_backend_config)


__all__ = [
    "REASON_REFUSED",
    "AgentAuthError",
    "AgentBackend",
    "AgentProviderError",
    "AgentTimeoutError",
    "BackendConfig",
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
    "is_context_exhausted",
    "is_model_refusal",
    "is_usage_limit",
    "launch_settings",
    "load_backend_config",
    "model_unavailable_error",
    "prepare_codex_text_only",
    "resolve_agent_artifacts",
    "set_backend_config",
]
