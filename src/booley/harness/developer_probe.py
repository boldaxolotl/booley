"""Doctor's provider probes.

``booley doctor --deep`` spawns the cheapest real agent call (one turn, no Booley
MCP server and no tools) on the internal model and on each Specialist model, and
so proves the provider is reachable, authorized and accepts the model.

The probes are fail-soft by contract: no agent backend, no auth, or a timeout
must degrade doctor to a SKIP, never crash it — every failure mode surfaces as
:class:`ProbeError` for the caller to report.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from booley.runtime.agents import UsageLimitError, configure_agent_call
from booley.runtime.owned_scratch import owned_tempdir

if TYPE_CHECKING:
    from booley.config.agent import AgentSettings
    from booley.core.models import AgentCallParams, AgentResult

# Public: Doctor quotes the budget in its start-of-check announcement.
PROBE_TIMEOUT_S = 300
# The cheapest real agent call: one trivial turn, no Booley MCP server, no tools.
_PROBE_PROMPT = "Health probe: reply with the single word OK and stop."


@dataclass(frozen=True)
class ProbeUsage:
    """Tokens and cost one probe agent call spent."""

    input_tokens: int
    cached_tokens: int
    output_tokens: int
    cost_usd: float

    @classmethod
    def from_result(cls, result: AgentResult) -> ProbeUsage:
        """Copy the spend fields off an agent result."""
        return cls(
            input_tokens=result.input_tokens,
            cached_tokens=result.cached_tokens,
            output_tokens=result.output_tokens,
            cost_usd=result.cost_usd,
        )


class ProbeError(RuntimeError):
    """The probe agent could not run or did not complete.

    ``agent_failure`` distinguishes "the AGENT CALL itself failed" (auth
    failure, dead backend — a real project defect: other agent calls
    would fail for the same reason) from environment limitations of the
    probe (unreadable configuration, unusable temp directory, usage cap,
    timeout). Doctor reports the former loud and degrades the latter to a SKIP.

    ``agent_called`` is True once the agent call was entered (tokens may have
    been spent); ``usage`` is the known spend, or None when it is unknown.
    """

    def __init__(
        self,
        message: str,
        *,
        agent_failure: bool = False,
        agent_called: bool = False,
        usage: ProbeUsage | None = None,
    ) -> None:
        super().__init__(message)
        self.agent_failure = agent_failure
        self.agent_called = agent_called
        self.usage = usage


def _probe_params(
    settings: AgentSettings, model: str, work: Path, timeout_s: int, label: str
) -> AgentCallParams:
    """The cheapest real agent call: one text-only turn, no tools, no Booley MCP server."""
    from booley.core.models import AgentCallParams

    return AgentCallParams(
        prompt=_PROBE_PROMPT,
        model=model,
        agent_cli=settings.cli_for_model_id(model),
        # Only the gateway pin sets an effort; otherwise Codex's own default.
        reasoning_effort=settings.effort_pin,
        cwd=str(work),
        text_only=True,
        allowed_agent_capabilities=[],
        max_turns=1,
        timeout_seconds=timeout_s,
        label=label,
    )


def probe_model_access(
    project_root: Path,
    model: str | None,
    *,
    booley_dir: Path | None = None,
    timeout_s: int = PROBE_TIMEOUT_S,
) -> ProbeUsage:
    """Ask the provider for one trivial turn on *model*; return the spend.

    ``None`` means the internal model the configuration resolves. A refusal
    surfaces as :class:`ProbeError` whose ``__cause__`` is the provider's
    :class:`~booley.runtime.agents.ModelUnavailableError`.
    A timeout is an error too, so it never reads as acceptance.
    """
    try:
        with owned_tempdir("booley-model-probe-") as work:
            return _probe_model_in(project_root, booley_dir, model, work, timeout_s)
    except OSError as exc:  # fail-soft by contract: an unusable temp dir becomes a doctor SKIP
        raise ProbeError(f"{_probe_name(model)} failed: {exc}") from exc


def _probe_name(model: str | None) -> str:
    """What an error calls the probe; the internal model's proves the provider."""
    return "provider probe" if model is None else "model probe"


def _probe_model_in(
    project_root: Path, booley_dir: Path | None, model: str | None, work: Path, timeout_s: int
) -> ProbeUsage:
    """Run the model probe call in *work* (see :func:`probe_model_access`)."""
    import asyncio

    from booley.runtime.agents import call_agent, get_backend_config, load_backend_config

    try:
        load_backend_config(project_root, booley_dir=booley_dir)
        settings = get_backend_config().settings
        params = _probe_params(
            settings,
            model if model is not None else settings.internal_model(),
            work,
            timeout_s,
            "doctor-model-probe",
        )
    except Exception as exc:  # fail-soft by contract: environment issues become a doctor SKIP
        raise ProbeError(f"{_probe_name(model)} failed: {exc}") from exc
    try:
        result = asyncio.run(call_agent(configure_agent_call(params)))
    except Exception as exc:
        # The agent call itself died — auth failure, dead backend. This is not a
        # probe limitation: other agent calls would fail for the same reason
        # (2026-07-23: expired seeded OAuth creds crashed every run while doctor
        # stayed green because this path degraded to SKIP). A hit usage cap is
        # the one agent-side error that is NOT a project defect — it stays a SKIP.
        raise ProbeError(
            f"{_probe_name(model)} failed: {exc}",
            agent_failure=not isinstance(exc, UsageLimitError),
            agent_called=True,
        ) from exc
    usage = ProbeUsage.from_result(result)
    if result.timed_out:
        raise ProbeError(
            f"{_probe_name(model)} timed out after {timeout_s}s", agent_called=True, usage=usage
        )
    return usage
