"""Compose live Runtime backends from validated Config settings."""

from __future__ import annotations

import os
from dataclasses import dataclass, field, replace
from pathlib import Path

from booley.config.agent import (
    AgentSettings,
    get_agent_settings,
    load_agent_settings,
    offered_agent_clis,
    set_agent_settings,
)
from booley.runtime import auth_token

from ._backend import AgentBackend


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
    """Whether *cli* has a credential under its policy: a sign-in, token, key or gateway.

    ``visitor`` leaves the CLI its own precedence, so an inherited bearer token counts too.
    """
    policy = settings.auth_for(cli)
    bearers = auth_token.SCRUB_ONLY_ENV_KEYS & auth_token.allowed_credential_keys(cli, policy)
    if any((os.environ.get(key) or "").strip() for key in bearers):
        return True
    return auth_token.cli_logged_in(cli, policy)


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
