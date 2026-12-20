"""Compose the live agent backends and dispatch calls to them.

Holds the backend protocol, the live composition built from Config settings, the
``[models]`` fallback list, and dispatch with its start notice. The SDK/CLI
interaction lives in _claude_backend.py and _codex_backend.py.

Hidden model fallback list for ``[models]`` Specialist values (#2836, ADR 0084 amendment).

A ``[models]`` value is normally one model ID and never falls back: a provider refusal
of it raises the dedicated ``ModelUnavailableError``. A *list* of model IDs is an opt-in,
deliberately undocumented form (one Project, here the Codespaces demo, must work for
visitors with different logins). At each Specialist launch the list is walked in order:

* An entry whose Agent CLI has no login or is not offered by this Sandbox is skipped
  without a model call.
* The first remaining entry runs. If the provider refuses that model
  (``ModelUnavailableError``) the next entry is tried.
* Auth failures, usage limits, transient errors and timeouts propagate unchanged: the
  list never hides them.
* A refused entry is remembered for the life of this Python process (a Specialist
  launch is its own subprocess, so that covers all of its model calls), so later calls
  skip it without asking the provider again.
* With no usable entry, one ``ModelUnavailableError`` names every entry and its reason.
"""

from __future__ import annotations

import logging
import sys
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Protocol, TypeVar, runtime_checkable

from booley.config.agent import (
    AgentSettings,
    get_agent_settings,
    load_agent_settings,
    offered_agent_clis,
    set_agent_settings,
)
from booley.core.models import AgentCallParams, AgentResult
from booley.runtime import auth_token

from ._policy import AgentAuthError, ModelUnavailableError

logger = logging.getLogger(__name__)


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


@dataclass(frozen=True, slots=True)
class BackendConfig:
    """The live backends for one settings value, one per Agent CLI the Project may run.

    ``active_backend`` serves the default CLI; any other listed CLI's backend is built
    on first use by :meth:`backend_for`.
    """

    settings: AgentSettings
    active_backend: AgentBackend
    _others: dict[str, AgentBackend] = field(default_factory=dict, repr=False)

    def backend_for(self, cli: str) -> AgentBackend:
        """The backend that runs *cli*, built once with that CLI's auth policy."""
        if cli == self.settings.default_cli:
            return self.active_backend
        if cli not in self._others:
            self._others[cli] = _make_backend(cli, self.settings.auth_for(cli))
        return self._others[cli]


_backend_config: BackendConfig | None = None
_backend_injected = False


def _make_backend(cli: str, auth: str) -> AgentBackend:
    if cli == "claude":
        from ._claude_backend import ClaudeSDKBackend

        return ClaudeSDKBackend(auth_mode=auth)
    from ._codex_backend import CodexBackend

    return CodexBackend(auth_mode=auth)


def cli_usable(settings: AgentSettings, cli: str) -> bool:
    """Whether *cli* has a credential under its policy: a sign-in, token, key or gateway."""
    return auth_token.credential_usable(cli, settings.auth_for(cli))


def _with_launch_default(settings: AgentSettings) -> AgentSettings:
    """*settings* with a launch-picked default replaced by the first usable offered CLI.

    Unchanged when no offered CLI is usable: the Specialist launch then fails naming how
    to sign in.
    """
    usable = (cli for cli in offered_agent_clis() if cli_usable(settings, cli))
    return replace(settings, default_cli=next(usable, settings.default_cli))


def launch_settings(settings: AgentSettings) -> AgentSettings:
    """*settings* as a launch runs them: a launch-picked default is the first usable CLI."""
    return _with_launch_default(settings) if settings.default_picked_at_launch else settings


def configure_backend(settings: AgentSettings) -> BackendConfig:
    """Install a freshly constructed backend for validated settings.

    A launch-picked default is chosen here and the chosen settings are installed, so
    every later reader in this process sees the same CLI.
    """
    global _backend_config, _backend_injected
    if settings.default_picked_at_launch:
        settings = launch_settings(settings)
        set_agent_settings(settings)
    _backend_config = BackendConfig(
        settings=settings,
        active_backend=_make_backend(
            settings.default_cli, settings.auth_for(settings.default_cli)
        ),
    )
    _backend_injected = False
    return _backend_config


def load_backend_config(project_root: Path, *, booley_dir: Path | None = None) -> BackendConfig:
    """Load Config settings and atomically replace Runtime backend composition."""
    return configure_backend(load_agent_settings(project_root, booley_dir=booley_dir))


def get_backend_config() -> BackendConfig:
    """Return the live Runtime backend, constructing it lazily when necessary."""
    global _backend_config
    settings = get_agent_settings()
    if _backend_config is None or (
        not _backend_injected and _backend_config.settings is not settings
    ):
        _backend_config = configure_backend(settings)
    return _backend_config


def set_backend_config(config: BackendConfig | None) -> None:
    """Replace or clear live Runtime composition for deterministic tests."""
    global _backend_config, _backend_injected
    _backend_config = config
    _backend_injected = config is not None
    set_agent_settings(None if config is None else config.settings)


T = TypeVar("T")

REASON_NOT_LOGGED_IN = "Agent CLI {cli} is not logged in"
REASON_NOT_OFFERED = "this Sandbox does not offer Agent CLI {cli}"
REASON_REMEMBERED = "refused by the provider earlier in this process"
REASON_REFUSED = "refused by the provider"

# (cli, model) -> why it was refused. Module state on purpose: the memory is the life of
# the process. Tests clear it directly; there is no test-only reset function.
_REFUSED: dict[tuple[str, str], str] = {}


@dataclass(frozen=True, slots=True)
class ModelRun:
    """The model a Specialist call ran on and the list entries passed over to reach it."""

    model: str
    cli: str
    first_choice: str
    skipped: tuple[tuple[str, str], ...] = ()

    @property
    def fell_back(self) -> bool:
        """Whether the model that ran is not the list's first entry."""
        return self.model != self.first_choice

    def note(self) -> dict[str, Any]:
        """The record stored in the Specialist result and the Review Package evidence."""
        note: dict[str, Any] = {"model": self.model, "agent_cli": self.cli}
        if self.fell_back:
            note["fallback"] = {
                "first_choice": self.first_choice,
                "skipped": [{"model": m, "reason": reason} for m, reason in self.skipped],
            }
        return note

    def summary(self) -> str:
        """One human line for a fallback: what ran and why each earlier entry did not."""
        why = "; ".join(f"{model}: {reason}" for model, reason in self.skipped)
        return f"Ran on {self.model} instead of {self.first_choice} ({why})."


def entry_skip_reason(
    settings: AgentSettings, model: str, *, remembered: bool = True
) -> str | None:
    """Why list entry *model* cannot run at launch, or ``None`` when it may be tried.

    Makes no model call. Checked in the order a visitor reads it: a missing login first,
    then the CLIs this Sandbox offers, then (when *remembered*) an earlier refusal in this
    process.
    """
    cli = settings.cli_for_model_id(model)
    if not auth_token.cli_logged_in(cli, settings.auth_for(cli)):
        return REASON_NOT_LOGGED_IN.format(cli=cli)
    if cli not in offered_agent_clis():
        return REASON_NOT_OFFERED.format(cli=cli)
    if remembered and (cli, model) in _REFUSED:
        return REASON_REMEMBERED
    return None


def _check_usable(settings: AgentSettings, name: str, model: str, cli: str) -> None:
    """Raise ``AgentAuthError`` when the string pin or launch-picked CLI of *name* cannot run."""
    if name in settings.specialist_models:
        if not cli_usable(settings, cli):
            fix = auth_token.missing_credential_fix(cli, settings.auth_for(cli))
            raise AgentAuthError(
                f"`[models] {name}` = {model!r} needs the {cli} Agent CLI, which has no usable "
                f"credential: {fix}.",
                cli,
            )
        return
    if not settings.default_picked_at_launch:
        return
    offered = offered_agent_clis()
    if cli in offered and cli_usable(settings, cli):
        return
    if not offered:
        raise AgentAuthError(
            f"No Agent CLI can run {name}: this Sandbox offers no Agent CLI.", cli
        )
    fixes = _sign_in_fixes(settings, offered)
    raise AgentAuthError(f"No Agent CLI is signed in to run {name}: {fixes}.", cli)


def _sign_in_fixes(settings: AgentSettings, clis: tuple[str, ...]) -> str:
    """What each of *clis* needs to sign in, for a missing-credential message."""
    return "; ".join(
        f"{cli}: {auth_token.missing_credential_fix(cli, settings.auth_for(cli))}" for cli in clis
    )


def launch_credential_refusal(settings: AgentSettings, name: str) -> str | None:
    """Why Specialist *name* cannot start for want of an Agent CLI credential, else ``None``.

    Checked before Job setup and admission, so a Specialist that cannot sign in does not
    queue. Makes no model call. ``visitor`` defers auth to the CLI and is not refused.
    """
    candidates = settings.model_candidates(name)
    offered = offered_agent_clis()
    if candidates is not None:
        entries = map(settings.cli_for_model_id, candidates)
        clis = tuple(dict.fromkeys(cli for cli in entries if cli in offered))
    elif name not in settings.specialist_models and settings.default_picked_at_launch:
        clis = offered
    else:
        clis = (settings.cli_for_specialist(name),)
    if not clis or any(
        auth_token.defers_to_cli(settings.auth_for(cli)) or cli_usable(settings, cli)
        for cli in clis
    ):
        return None
    entry = settings.specialist_models.get(name)
    needed_by = "" if entry is None else f", which `[models] {name}` = {entry!r} needs"
    return (
        f"Specialist {name!r} cannot start: no usable credential for the "
        f"{' or '.join(clis)} Agent CLI{needed_by} ({_sign_in_fixes(settings, clis)})."
    )


def call_with_fallback(
    settings: AgentSettings, name: str, call: Callable[[str, str], T]
) -> tuple[T, ModelRun]:
    """Run ``call(model, cli)`` for Specialist *name* on the first usable model.

    A string pin (or none) calls once on the resolved model and lets every error
    propagate: a refusal is the #2753 error and nothing else is tried. Before that call,
    a string pin whose CLI is unusable, or a launch-picked default with no usable offered
    CLI, raises ``AgentAuthError``; a named default is not checked. A list walks its
    entries as the module docstring describes. Bounded by the list length.
    """
    candidates = settings.model_candidates(name)
    if candidates is None:
        model, cli = settings.model_for_specialist(name), settings.cli_for_specialist(name)
        _check_usable(settings, name, model, cli)
        return call(model, cli), ModelRun(model=model, cli=cli, first_choice=model)

    skipped: list[tuple[str, str]] = []
    provider = settings.cli_for_model_id(candidates[0])
    for model in candidates:
        cli = settings.cli_for_model_id(model)
        reason = entry_skip_reason(settings, model)
        if reason is not None:
            skipped.append((model, reason))
            continue
        try:
            result = call(model, cli)
        except ModelUnavailableError as refusal:
            _REFUSED[(cli, model)] = refusal.detail
            provider = refusal.provider
            skipped.append((model, REASON_REFUSED))
            logger.warning("%s: %s refused %s, trying the next [models] entry", name, cli, model)
            continue
        return result, ModelRun(
            model=model, cli=cli, first_choice=candidates[0], skipped=tuple(skipped)
        )
    raise ModelUnavailableError(
        model=candidates[0],
        provider=provider,
        settings=(f"[models] {name}",),
        detail="; ".join(f"{model}: {reason}" for model, reason in skipped),
        attempts=tuple(skipped),
    )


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
    get_config: Callable[[], BackendConfig] | None = None,
) -> AgentResult:
    """Call an agent via the configured backend.

    Routes through BackendConfig: uses the backend of the call's Agent CLI (the
    default CLI unless ``params.agent_cli`` names another) with the caller-provided model.

    The backend runs the agent CLI/SDK as a plain subprocess — Booley is
    container-only, so specialists already execute inside the
    Sandbox and the old per-call DockerSandboxBackend wrap is gone.
    """
    cfg = get_backend_config() if get_config is None else get_config()

    backend = cfg.backend_for(params.agent_cli or cfg.settings.default_cli)
    return await backend.call(params, on_event=on_event, on_start=_once_start_notice(params))
