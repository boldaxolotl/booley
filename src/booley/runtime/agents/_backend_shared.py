"""Provider-neutral steps every Agent CLI backend runs.

The retry loop, provider-failure classification, the credential health check,
and structured-output recovery. Each backend supplies its provider-specific
steps.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable, Iterable

import anyio

from booley.core.models import AgentResult

from ._policy import (
    MAX_API_RETRIES,
    AgentAuthError,
    ContextExhaustedError,
    TransientAPIError,
    UsageLimitError,
    compute_backoff,
    extract_json,
    is_context_exhausted,
    is_model_refusal,
    is_transient_error,
    is_usage_limit,
    model_unavailable_error,
)

logger = logging.getLogger(__name__)


async def call_with_retries(
    attempt_once: Callable[[int], Awaitable[AgentResult]],
    *,
    provider: str,
    honor_retry_after: bool,
    refresh_credential: Callable[[], Awaitable[None]] | None = None,
) -> AgentResult:
    """Run *attempt_once* until it succeeds or the transient retry budget is spent.

    *attempt_once* receives the launch number, starting at 1. With
    *refresh_credential*, the first ``AgentAuthError`` refreshes the credential
    and relaunches without spending a transient retry. With *honor_retry_after*,
    the delay a transient error carries replaces exponential backoff (zero means
    no wait). Every other error propagates.
    """
    failures = 0
    refresh = refresh_credential
    launch = 0
    # Ends by return or raise: the refresh runs once and failures are bounded.
    while True:
        launch += 1
        try:
            return await attempt_once(launch)
        except AgentAuthError:
            if refresh is None:
                raise
            await refresh()
            refresh = None
        except TransientAPIError as exc:
            failures += 1
            if failures >= MAX_API_RETRIES:
                logger.error("%s: all %d attempts failed: %s", provider, MAX_API_RETRIES, exc)
                raise
            backoff = compute_backoff(failures, exc.retry_after if honor_retry_after else None)
            logger.warning(
                "%s transient error (attempt %d/%d): %s. Retrying in %.0fs",
                provider,
                failures,
                MAX_API_RETRIES,
                exc,
                backoff,
            )
            if backoff > 0:
                await anyio.sleep(backoff)


def classify_provider_failure(
    detail: str,
    *,
    provider: str,
    model: str,
    transient_message: str,
    transient_retry_after: float | None = None,
    provider_check: Callable[[str], Exception | None] | None = None,
) -> Exception | None:
    """Return the error a provider failure *detail* stands for, or ``None`` if unclassified.

    *provider_check* adds a provider's own failures; it is consulted after the
    model refusal and before the transient check.
    """
    if is_usage_limit(detail):
        return UsageLimitError(detail, provider=provider)
    if is_context_exhausted(detail):
        return ContextExhaustedError(detail, provider=provider)
    # Before the transient check: a refusal body can contain digits like "500".
    if is_model_refusal(detail):
        return model_unavailable_error(model, provider, detail)
    if provider_check is not None:
        error = provider_check(detail)
        if error is not None:
            return error
    if is_transient_error(RuntimeError(detail)):
        return TransientAPIError(transient_message, retry_after=transient_retry_after)
    return None


def credential_problem(app: str, auth_mode: str, *, api_key_message: str) -> str | None:
    """Return why *app* has no credential for *auth_mode*, or ``None``."""
    from booley.runtime import auth_token

    plan = auth_token.credential_plan(app, auth_mode)
    if plan.selected is not None:
        return None
    if auth_mode == "api_key":
        return api_key_message
    if auth_mode == "subscription":
        fix = auth_token.missing_credential_fix(app, auth_mode)
        return (
            f"[agent] auth = 'subscription' but {app} is not signed in inside the Sandbox — {fix}"
        )
    return None


def recover_structured_output(
    texts: Iterable[str], *, provider: str, whole_json_first: bool = False
) -> tuple[dict | None, bool]:
    """Recover structured output from agent text, trying *texts* in order.

    With *whole_json_first*, a text that parses as JSON as a whole ends the
    search with that value, ``null`` included. The returned flag (the
    structured-output fallback) is always ``True``.
    """
    structured = _first_json(texts, whole_json_first=whole_json_first)
    if structured is None:
        logger.warning("%s structured output missing and JSON extraction failed", provider)
    else:
        logger.info("%s structured output recovered from agent text", provider)
    return structured, True


def _first_json(texts: Iterable[str], *, whole_json_first: bool) -> dict | None:
    for text in texts:
        if whole_json_first:
            try:
                return json.loads(text)
            except (json.JSONDecodeError, ValueError):
                pass
        extracted = extract_json(text)
        if extracted is not None:
            return extracted
    return None
