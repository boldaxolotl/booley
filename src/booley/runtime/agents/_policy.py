"""Shared agent-runtime policy used by every backend.

Retry constants and transient-error detection, error types and limit
classification, JSON extraction from agent prose, and usage-log formatting.
"""

from __future__ import annotations

import json
import logging
import random
import re
from typing import Any

from booley.config.gateway import GATEWAY_MODEL_ENV

logger = logging.getLogger(__name__)


# --- API resilience constants (owned here, re-exported by config.py) ---
# Exponential backoff with jitter: base 30s → 60s → 120s → 240s → 300s,
# each randomized by ±JITTER_FRACTION to avoid lockstep retries.
MAX_API_RETRIES = 5
API_RETRY_INITIAL_BACKOFF_S = 30
API_RETRY_MAX_BACKOFF_S = 300
API_RETRY_BACKOFF_MULTIPLIER = 2.0
API_RETRY_JITTER_FRACTION = 0.25
RATE_LIMIT_SLEEP_BUFFER_S = 60
RATE_LIMIT_FALLBACK_BACKOFF_S = 300

# Provider HTTP statuses count only as whole tokens, so "1500 bytes",
# "max_tokens 2500", "500.5" and a request ID like "req_015003" do not match.
_TRANSIENT_STATUS_RE = re.compile(r"(?<![\w-])(?<!\d\.)(?:500|502|503|529)(?![\w-])(?!\.\d)")
_TRANSIENT_PHRASES = (
    "internal server error",
    "bad gateway",
    "service unavailable",
    "overloaded",
    "econnreset",
    "etimedout",
    # Codex mid-stream drop after its own reconnect ladder is exhausted —
    # transient once the proxy env is in place (mcp_config forwards it).
    "stream disconnected",
)
# A failed connection, not any text that mentions one ("Invalid connection string").
# A failure word within a few words of "connection", in either order, covers the
# reset/refused/closed/lost/timed-out wordings of Python, httpx, urllib3 and Windows.
_CONNECTION_FAILURE_WORD = (
    r"(?:reset|refus|clos|abort|time(?:d ?| )?out|error|lost|terminat|fail|broken|disconnect)"
)
_CONNECTION_FAILURE_RE = re.compile(
    rf"\bconnect(?:ion)?\b(?! string).{{0,60}}?\b{_CONNECTION_FAILURE_WORD}"
    rf"|\b{_CONNECTION_FAILURE_WORD}.{{0,40}}?\bconnection\b(?! string)"
    r"|\bconnection(?:reset|refused|aborted|error)"
)
# The Claude SDK's ProcessError text when the CLI exits nonzero and reports no
# provider message: the cause is unknown, so it gets the transient retry budget.
_BARE_CLI_EXIT_PREFIX = "command failed with exit code"


def _is_bare_cli_exit(text: str) -> bool:
    """Return whether lowercased *text* is a nonzero CLI exit with no provider message."""
    return text.startswith(_BARE_CLI_EXIT_PREFIX)


def is_transient_error(exc: Exception) -> bool:
    """Check if an exception represents a transient API/network error."""
    text = str(exc).lower()
    return (
        _TRANSIENT_STATUS_RE.search(text) is not None
        or any(phrase in text for phrase in _TRANSIENT_PHRASES)
        or _CONNECTION_FAILURE_RE.search(text) is not None
        or _is_bare_cli_exit(text)
    )


def compute_backoff(attempt: int, retry_after: float | None = None) -> float:
    """Calculate backoff duration for a retry attempt.

    If retry_after is provided and > 0, uses it directly.
    If retry_after is None, computes exponential backoff with jitter.
    If retry_after is 0, returns 0.
    """
    if retry_after is not None and retry_after > 0:
        return retry_after
    if retry_after is not None:
        return 0.0
    base = min(
        API_RETRY_INITIAL_BACKOFF_S * (API_RETRY_BACKOFF_MULTIPLIER ** (attempt - 1)),
        API_RETRY_MAX_BACKOFF_S,
    )
    jitter_span = base * API_RETRY_JITTER_FRACTION
    return base + random.uniform(-jitter_span, jitter_span)


LIMIT_PATTERNS = [
    re.compile(r"you.?ve hit your limit", re.IGNORECASE),
    re.compile(r"usage limit", re.IGNORECASE),
    re.compile(r"subscription limit", re.IGNORECASE),
    re.compile(r"SubscriptionLimitError", re.IGNORECASE),
    re.compile(r"you.?ve reached your .* limit", re.IGNORECASE),
    re.compile(r"quota exceeded", re.IGNORECASE),
    re.compile(r"you hit your spend cap", re.IGNORECASE),
    re.compile(r"your workspace is out of credits", re.IGNORECASE),
]

CONTEXT_EXHAUSTION_PATTERNS = [
    re.compile(r"context.?length.?exceed", re.IGNORECASE),
    re.compile(r"maximum.?context.?length", re.IGNORECASE),
    re.compile(r"token.?limit.?exceed", re.IGNORECASE),
    re.compile(r"too many tokens", re.IGNORECASE),
    re.compile(r"prompt is too long", re.IGNORECASE),
    re.compile(r"max_tokens.*exceeded", re.IGNORECASE),
    re.compile(r"input.*too.*long", re.IGNORECASE),
    re.compile(r"input[_ -]?too[_ -]?large", re.IGNORECASE),
    re.compile(r"exceeds.*context.*window", re.IGNORECASE),
]

# The gateway (or provider) rejected the credential: Codex reports
# "unexpected status 401 Unauthorized". 403 is a policy decision, not expiry.
AUTH_FAILURE_PATTERNS = [re.compile(r"\b401\b"), re.compile(r"unauthori[sz]ed", re.IGNORECASE)]

# The provider refused the requested model: it does not exist or the account
# cannot use it. Each phrase is what one backend/CLI is observed to print.
MODEL_REFUSAL_PATTERNS = [
    re.compile(r"model_not_found"),
    re.compile(r"model is not supported", re.IGNORECASE),  # Codex with a ChatGPT login
    re.compile(r"issue with the selected model", re.IGNORECASE),  # Claude Code
    re.compile(r"does not exist or you do not have access", re.IGNORECASE),  # OpenAI API key
    re.compile(r"not_found_error[^\n]*model", re.IGNORECASE),  # raw Anthropic 404 body
]

# Anthropic's 400 for an API key that needs the anthropic-workspace-id header.
WORKSPACE_ID_PATTERN = re.compile(r"not scoped to a workspace", re.IGNORECASE)


def is_usage_limit(text: str) -> bool:
    """Return whether *text* matches a usage or subscription limit."""
    return any(pattern.search(text) for pattern in LIMIT_PATTERNS)


def is_context_exhausted(text: str) -> bool:
    """Return whether *text* indicates context-window exhaustion."""
    return any(pattern.search(text) for pattern in CONTEXT_EXHAUSTION_PATTERNS)


def is_model_refusal(text: str) -> bool:
    """Return whether *text* reports that the provider refused the requested model."""
    return any(pattern.search(text) for pattern in MODEL_REFUSAL_PATTERNS)


def is_workspace_id_required(text: str) -> bool:
    """Return whether *text* reports an API key that needs a workspace id."""
    return WORKSPACE_ID_PATTERN.search(text) is not None


def is_auth_failure(text: str) -> bool:
    """Return whether *text* reports a rejected credential (HTTP 401)."""
    return any(pattern.search(text) for pattern in AUTH_FAILURE_PATTERNS)


class TransientAPIError(Exception):
    """Transient API/network error that is safe to retry with backoff."""

    def __init__(self, message: str, retry_after: float | None = None) -> None:
        self.retry_after = retry_after
        super().__init__(message)


class AgentTimeoutError(Exception):
    """Local agent runtime deadline reached; not retryable."""


class AgentProviderError(RuntimeError):
    """Terminal provider-process failure not covered by a narrower error type."""

    def __init__(self, message: str, provider: str) -> None:
        self.provider = provider
        super().__init__(message)


class AgentAuthError(AgentProviderError):
    """The provider rejected the credential (HTTP 401), or the Agent CLI has no usable
    credential; a fresh token or a sign-in may fix it."""


class ModelUnavailableError(AgentProviderError):
    """The provider refused the resolved model; retrying cannot help, a config change can.

    ``settings`` names every config key that resolves to ``model``; ``detail`` keeps
    the raw provider text, which stays out of the message shown to people.

    ``attempts`` is set only by a ``[models]`` fallback list that ran out of entries
    (``booley.runtime.agents._composition``): every ``(model, reason)`` it skipped or saw
    refused, in list order. ``model`` is then the list's first entry.
    """

    def __init__(
        self,
        *,
        model: str,
        provider: str,
        settings: tuple[str, ...],
        detail: str,
        attempts: tuple[tuple[str, str], ...] = (),
    ) -> None:
        self.model = model
        self.settings = settings
        self.detail = detail
        self.attempts = attempts
        if attempts:
            key = settings[0] if settings else "[models]"
            tried = ", ".join(f"'{entry}' ({reason})" for entry, reason in attempts)
            message = (
                f"No model in `{key}` could run: {tried}. "
                f"Set `{key}` to a model the account can use."
            )
            message += (
                " booley.toml is a Protected Input, so change it before the next measurement."
            )
            super().__init__(message, provider)
            return
        if settings:
            keys = " and ".join(f"`{key}`" for key in settings)
            fix = f"Set {keys} to a model the account can use."
        else:
            fix = (
                "It is Booley's built-in model for internal calls on that Agent CLI: use an "
                "account that can run it."
            )
        message = (
            f"The {provider} provider refused model '{model}': it does not exist or this "
            f"account cannot use it. {fix}"
        )
        if not settings or any(key != GATEWAY_MODEL_ENV for key in settings):
            message += (
                " booley.toml is a Protected Input, so change it before the next measurement."
            )
        super().__init__(message, provider)


def model_unavailable_error(model: str, provider: str, detail: str) -> ModelUnavailableError:
    """Build the actionable refusal error for *model*, logging the raw provider *detail*."""
    # Function-local: keep lightweight error imports decoupled from booley.config.agent.
    from booley.config.agent import get_agent_settings

    logger.warning("Provider %s refused model %s: %s", provider, model, detail)
    settings = get_agent_settings().model_settings().get(model, ())
    return ModelUnavailableError(model=model, provider=provider, settings=settings, detail=detail)


class UsageLimitError(Exception):
    """Provider usage, spending, or credit cap reached; not retryable."""

    def __init__(self, message: str, provider: str) -> None:
        self.provider = provider
        super().__init__(message)


class ContextExhaustedError(Exception):
    """Context window overflow; retrying would reproduce the failure."""

    def __init__(self, message: str, provider: str) -> None:
        self.provider = provider
        super().__init__(message)


def _extract_fenced_json(text: str) -> dict[str, Any] | None:
    fence_match = re.search(r"```(?:json)?\s*\n([\s\S]*?)\n```", text)
    if not fence_match:
        return None
    fenced = fence_match.group(1).strip()
    if not fenced.startswith("{"):
        return None
    try:
        obj, _ = json.JSONDecoder().raw_decode(fenced)
    except json.JSONDecodeError:
        return None
    return obj if isinstance(obj, dict) else None


def _extract_bare_json(text: str) -> dict[str, Any] | None:
    decoder = json.JSONDecoder()
    search_from = 0
    while search_from < len(text):
        start = text.find("{", search_from)
        if start == -1:
            break
        try:
            obj, _end_idx = decoder.raw_decode(text, start)
        except json.JSONDecodeError:
            pass
        else:
            if isinstance(obj, dict):
                return obj
        search_from = start + 1
    return None


def extract_json(text: str) -> dict[str, Any] | None:
    """Extract first JSON object from agent output text.

    Tries markdown code fences first, then bare JSON objects.
    """
    extracted = _extract_fenced_json(text)
    if extracted is not None:
        return extracted
    extracted = _extract_bare_json(text)
    if extracted is not None:
        return extracted
    logger.warning("Could not extract JSON from agent output")
    return None


def format_usage_log(
    input_tokens: int, cached_tokens: int, output_tokens: int, cost_usd: float
) -> str:
    """Format a compact usage string for log lines."""
    parts = [f"{input_tokens // 1000}k in"]
    if cached_tokens:
        parts.append(f"{cached_tokens // 1000}k cached")
    parts.append(f"{output_tokens // 1000}k out")
    if cost_usd > 0:
        parts.append(f"~${cost_usd:.1f}")
    return ", ".join(parts)
