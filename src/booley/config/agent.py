"""Validate agent, model, sandbox, and concurrency settings."""

from __future__ import annotations

import logging
import os
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from booley.config.gateway import (
    CODEX_EFFORT_LEVELS,
    GATEWAY_AUTH,
    GATEWAY_MODEL_ENV,
    VISITOR_AUTH,
    GatewayModelPin,
    gateway_model_pin_from_env,
)
from booley.config.sandbox import SANDBOX_IMAGE, project_sandbox_image
from booley.core import booley_dir_parts
from booley.core.booley_dir import BOOLEY_DIR_NAME, BooleyPaths
from booley.core.boundary import as_dict
from booley.core.config_paths import BooleyTomlError, read_booley_toml, resolve_toml
from booley.core.sandbox_detection import inside_session_runtime
from booley.targets.flow_names import RETIRED_SPECIALIST_TO_FLOW

if TYPE_CHECKING:
    pass

logger = logging.getLogger(__name__)

# The Agent CLIs Booley can run: Claude Code and Codex. A model ID implies its CLI by prefix.
AGENT_CLIS = ("claude", "codex")
_MODEL_PREFIX_CLI = (("claude-", "claude"), ("gpt-", "codex"))

# The placeholder default CLI when nothing names one and the Sandbox offers none; the
# launch replaces a placeholder with the first usable offered CLI (Runtime).
_DEFAULT_PROVIDER = "claude"

# [agent] auth: which credential each Agent CLI must bill. A missing ``auth`` is
# ``subscription``.
#   subscription — bill the subscription: Booley scrubs the API-key env vars
#                  (ANTHROPIC_API_KEY / OPENAI_API_KEY) from every agent
#                  environment it controls, which is exactly the remedy the
#                  Claude CLI itself prescribes ("Unset ANTHROPIC_API_KEY to
#                  use your claude.ai account instead").
#   api_key      — bill the API key. The key already outranks every other
#                  credential, so nothing is scrubbed; the backend health
#                  check fails loud when the key is absent instead of letting
#                  agents silently fall back to (and bill) the subscription.
#
# ``auto`` is retired: ``booley.toml`` rejects it. ``visitor`` (the visitor's own
# credential, else the sponsored gateway) may be recorded; it runs only in a hand-written
# Sandbox (:func:`visitor_mode_honoured`) and reads as ``subscription`` elsewhere. It is
# also the Sandbox's reading of ``BOOLEY_PRIMARY_AUTH=auto`` and of an issued ``cli=auto``
# record (``RETIRED_AUTH`` is that wire spelling).
#
# ``gateway`` routes Codex only. It is honored inside a Sandbox: set by the
# ``BOOLEY_PRIMARY_AUTH=gateway`` hand-off of a hand-written spec (plus BOOLEY_GATEWAY_URL /
# BOOLEY_GATEWAY_TOKEN) or, for Codex, in ``[agent.auth]`` (a Booley-issued Sandbox
# forwards the gateway settings and records the policy in ``BOOLEY_AGENT_CLIS``).
RETIRED_AUTH = "auto"
VALID_AUTH_MODES = ("subscription", "api_key")
_ENV_AUTH_MODES = (*VALID_AUTH_MODES, GATEWAY_AUTH, VISITOR_AUTH)
DEFAULT_AUTH = "subscription"

# remoteEnv key of a Booley-issued Sandbox spec recording its Agent CLIs and each CLI's
# policy, as ``claude=subscription,codex=api_key``, Claude first.
AGENT_CLIS_ENV = "BOOLEY_AGENT_CLIS"


def wire_auth(policy: str) -> str:
    """*policy* as a spec spells it: ``visitor`` is written ``auto``, the rest unchanged."""
    return RETIRED_AUTH if policy == VISITOR_AUTH else policy


def encode_cli_policies(policies: Mapping[str, str]) -> str:
    """The ``BOOLEY_AGENT_CLIS`` value for ``{cli: policy}`` in iteration order."""
    return ",".join(f"{cli}={wire_auth(policy)}" for cli, policy in policies.items())


def decode_cli_policies(raw: str, *, legacy_auto: bool = False) -> dict[str, str]:
    """Parse a ``BOOLEY_AGENT_CLIS`` value strictly; empty text is the empty record.

    Raises ``ValueError`` for an unknown CLI, a duplicate, a malformed pair or a policy
    other than ``subscription|api_key``; ``gateway`` is accepted for ``codex`` only
    (the gateway routes Codex, never Claude). A recorded ``auto`` is the retired policy
    and raises too, unless *legacy_auto* (the Sandbox's own reader) keeps it.
    """
    policies: dict[str, str] = {}
    for pair in filter(None, (part.strip() for part in raw.split(","))):
        cli, sep, policy = pair.partition("=")
        gateway_codex = cli == "codex" and policy == GATEWAY_AUTH
        if cli in AGENT_CLIS and policy == RETIRED_AUTH and not legacy_auto:
            raise ValueError(f"{cli}={policy} records the retired auth {RETIRED_AUTH!r}")
        if (
            not sep
            or cli not in AGENT_CLIS
            or not (policy in (*VALID_AUTH_MODES, RETIRED_AUTH) or gateway_codex)
        ):
            raise ValueError(f"malformed Agent CLI record entry {pair!r}")
        if cli in policies:
            raise ValueError(f"duplicate Agent CLI {cli!r} in the record")
        policies[cli] = policy
    return policies


# The agents whose model may be pinned in ``[models]``: each is a Specialist that runs
# as its own `booley specialist <name>` subprocess and re-reads booley.toml,
# so the key must equal ``Specialist.name``. Explicit rather than derived from the MCP
# registry (importing it would drag the endpoint packages into the config layer); a
# cross-check test fails if a new Specialist is added without extending this set.
SPECIALISTS = frozenset({"reviewer", "coverage_analyst"})
CODEX_EFFORT_KEY = "codex_effort"
MODEL_KEYS = SPECIALISTS | frozenset({CODEX_EFFORT_KEY})
# ``[models]`` keys of the retired tier scheme; they get their own migration error.
RETIRED_MODEL_KEYS = frozenset({"heavy", "standard", "light", "roles"})


def unknown_models_key_message(name: str) -> str:
    """The loader's and Doctor's text for a ``[models]`` key that is not recognized."""
    if flow := RETIRED_SPECIALIST_TO_FLOW.get(name):
        return (
            f"booley.toml [models] {name} is retired: the {name} Specialist is now the "
            f"{flow} Flow and uses no model; delete the key."
        )
    return (
        f"booley.toml [models] has an unknown key {name!r}; "
        f"valid keys are {', '.join(sorted(MODEL_KEYS))}; delete [models] {name}."
    )


# Built-in models. Every Specialist takes the same default per Agent CLI; the internal
# model serves Booley's own calls (Doctor provider probe), never a Specialist.
_DEFAULT_SPECIALIST_MODEL = {"claude": "claude-opus-5-5", "codex": "gpt-6.1-sol"}
_INTERNAL_MODEL = {"claude": "claude-sonnet-5-5", "codex": "gpt-6-luna"}
# Default Codex Specialist reasoning effort when [models] codex_effort is unset.
_CODEX_EFFORT = "high"

# The retired tier table, kept only to show what a retired tier key used to resolve to.
_RETIRED_TIER_MODELS: dict[str, dict[str, str]] = {
    "claude": {
        "heavy": "claude-fable-5-1",
        "standard": "claude-opus-5-5",
        "light": "claude-sonnet-5-5",
    },
    "codex": {"heavy": "gpt-6-astra", "standard": "gpt-6.1-sol", "light": "gpt-6-luna"},
}


class BackendConfigError(RuntimeError):
    """Agent provider could not be resolved and must not be guessed.

    Raised instead of silently falling back to a backend the run never asked
    for (the old codex default surfaced as a mystery 401 from an
    unauthenticated Codex call).
    """

    #: ``[models]`` is invalid, as opposed to ``[agent]`` or the environment.
    in_models: bool = False

    def __init__(self, message: str, *, fix: str = "") -> None:
        super().__init__(message)
        self.fix = fix


def cli_for_model(model: str) -> str | None:
    """The Agent CLI a model ID implies (``claude-*`` or ``gpt-*``), else ``None``."""
    return next((cli for prefix, cli in _MODEL_PREFIX_CLI if model.startswith(prefix)), None)


def required_agent_clis(models: object) -> frozenset[str]:
    """The Agent CLIs a Project cannot run without: each one a ``[models]`` pin runs on.

    *models* is the raw ``[models]`` value, read fail-soft: a non-table, a non-string pin,
    or an unknown model prefix adds nothing (``agent.backend-health`` reports an invalid
    one).
    """
    raw_models = as_dict(models) or {}
    pins = (pin for key, pin in raw_models.items() if key in SPECIALISTS)
    pinned = (cli_for_model(pin.strip()) for pin in pins if isinstance(pin, str))
    return frozenset(cli for cli in pinned if cli)


@dataclass(frozen=True, slots=True)
class SandboxConfig:
    """Sandbox configuration parsed from booley.toml [sandbox].

    Booley is container-only — everything runs inside the one Sandbox
    (devcontainer), so there are no per-Flow containers to size or route.
    ``memory`` is the single container memory limit fed into the generated
    devcontainer; the empty default means "no explicit limit"
    until a project opts in via ``[sandbox] memory = "8g"`` (ADR 0087).
    """

    image: str = SANDBOX_IMAGE
    memory: str = ""
    # Swap beyond ``memory`` (ADR 0087); empty = a quarter of ``memory``, capped
    # at the Docker host's swap. Ignored without ``memory``.
    swap: str = ""
    # Opt-in: bind the user's HOST agent skills (``~/.claude/skills`` +
    # ``~/.agents/skills``) into the sandbox read-only, so global personal
    # skills are usable inside the container alongside Booley's built-ins.
    # Off by default — enabling it exposes host skill content to the agent.
    mount_host_skills: bool = False


@dataclass(frozen=True, slots=True)
class AgentSettings:
    """Validated agent, model, sandbox, and job settings consumed by Runtime."""

    default_cli: str = _DEFAULT_PROVIDER
    # True when ``default_cli`` is a placeholder (the first offered CLI, else Claude) that
    # the launch replaces with the first usable offered CLI (``booley.runtime.agents``).
    # Every config load sets it; a caller building settings by hand may name the CLI.
    default_picked_at_launch: bool = False
    # One auth policy per Agent CLI (an issued Sandbox offers both).
    auth: Mapping[str, str] = field(default_factory=dict)
    # [models]: Specialist name -> pinned model ID. Absent = the default CLI's built-in model.
    # A ``tuple`` value is the hidden fallback list (ADR 0084 amendment, #2836): models tried
    # in order at each launch. It is deliberately undocumented for users; a ``str`` is the
    # strict single pin and never falls back.
    specialist_models: Mapping[str, str | tuple[str, ...]] = field(default_factory=dict)
    sandbox: SandboxConfig = field(default_factory=SandboxConfig)
    # Optional [models] codex_effort for Codex Specialists; None falls back to _CODEX_EFFORT.
    codex_effort: str | None = None
    # Gateway-only pins (BOOLEY_GATEWAY_MODEL / _EFFORT) for gateway-routed Codex.
    model_pin: str | None = None
    effort_pin: str | None = None

    def __post_init__(self) -> None:
        """Freeze caller-owned mappings."""
        object.__setattr__(self, "auth", MappingProxyType(dict(self.auth)))
        object.__setattr__(
            self, "specialist_models", MappingProxyType(dict(self.specialist_models))
        )

    def auth_for(self, cli: str) -> str:
        """The auth policy for *cli*."""
        return self.auth.get(cli, DEFAULT_AUTH)

    def cli_for_specialist(self, name: str) -> str:
        """The Agent CLI *name* runs on: its pinned model's CLI, else the default CLI."""
        pinned = self._first_pin(name)
        return (pinned and cli_for_model(pinned)) or self.default_cli

    def _first_pin(self, name: str) -> str | None:
        """The pinned model of *name*; for a fallback list, its first (preferred) entry."""
        pinned = self.specialist_models.get(name)
        return pinned[0] if isinstance(pinned, tuple) else pinned

    def model_for_specialist(self, name: str) -> str:
        """The model *name* runs on; a gateway pin replaces it for gateway-routed Codex.

        For a fallback list this is the first entry: the configured first choice, used
        for logging and the initial call parameters. The launch picks the entry that
        really runs (``booley.runtime.agents``).
        """
        if self.model_pin and self.cli_for_specialist(name) == "codex":
            return self.model_pin
        return self._first_pin(name) or _DEFAULT_SPECIALIST_MODEL[self.default_cli]

    def model_candidates(self, name: str) -> tuple[str, ...] | None:
        """The ordered fallback list of *name*, or ``None`` for a string pin or no pin.

        A gateway pin replaces every Codex entry (the gateway fixes the model
        server-side); the consecutive duplicates that creates collapse to one.
        """
        pinned = self.specialist_models.get(name)
        if not isinstance(pinned, tuple):
            return None
        entries: list[str] = []
        for pin in pinned:
            entry = self.model_pin if self.model_pin and cli_for_model(pin) == "codex" else pin
            if not entries or entries[-1] != entry:
                entries.append(entry)
        return tuple(entries)

    def cli_for_model_id(self, model: str) -> str:
        """The Agent CLI that serves *model*: the gateway pin runs on Codex, whatever its name."""
        if self.model_pin and model == self.model_pin:
            return "codex"
        return cli_for_model(model) or self.default_cli

    def internal_model(self) -> str:
        """The model for Booley's own calls on the default CLI (never a Specialist's)."""
        if self.model_pin and self.default_cli == "codex":
            return self.model_pin
        return _INTERNAL_MODEL[self.default_cli]

    def model_settings(self, *, include_lists: bool = True) -> dict[str, tuple[str, ...]]:
        """Every distinct Specialist model mapped to the config keys that select it.

        A fallback list adds each of its entries under its ``[models] <name>`` key, so a
        refusal of one entry still names the key to fix; Doctor passes
        ``include_lists=False`` to walk those lists separately.
        """
        keys: dict[str, list[str]] = {}
        for name in sorted(SPECIALISTS):
            candidates = self.model_candidates(name)
            if candidates is not None and not include_lists:
                continue
            for model in candidates or (self.model_for_specialist(name),):
                gateway = bool(self.model_pin) and model == self.model_pin
                key = GATEWAY_MODEL_ENV if gateway else f"[models] {name}"
                if key not in keys.setdefault(model, []):
                    keys[model].append(key)
        return {model: tuple(names) for model, names in keys.items()}

    def effort_for(self, cli: str) -> str | None:
        """Reasoning effort for a Specialist call on *cli*; ``None`` = the CLI's default."""
        if cli != "codex":
            return None
        return self.effort_pin or self.codex_effort or _CODEX_EFFORT


_agent_settings: AgentSettings | None = None


def _gateway_pin(offered: tuple[str, ...], auth: Mapping[str, str]) -> GatewayModelPin:
    """The env model/effort pin; empty unless Specialists may run Codex on the gateway."""
    if "codex" in offered and auth.get("codex") == GATEWAY_AUTH:
        return gateway_model_pin_from_env()
    return GatewayModelPin()


@dataclass(frozen=True)
class DeclaredAgent:
    """What ``[agent]`` declares before the environment or ``[models]`` is consulted.

    ``clis`` and ``default`` are the retired keys (``default`` is ``default``, else its
    ``provider`` alias, else the first of ``clis``): only :func:`retired_cli_keys` reads them. ``auth`` is one policy for every Agent CLI,
    or a ``{cli: policy}`` table.
    """

    clis: tuple[str, ...] | None = None
    default: str | None = None
    auth: str | Mapping[str, str] | None = None

    def issued_policy_drifts(
        self, *, clis: Iterable[str] = AGENT_CLIS
    ) -> tuple[AuthPolicyDrift, ...]:
        """Return drift records where this declaration differs from the issued Sandbox record."""
        if not inside_session_runtime():
            return ()
        recorded = _recorded_cli_policies()
        if not recorded:
            return ()
        declared_map = _declared_policies(self)
        raw_auth = self.auth
        drifts: list[AuthPolicyDrift] = []
        for cli in clis:
            issued = recorded.get(cli)
            if issued is None:
                continue
            raw = raw_auth if isinstance(raw_auth, str) else (raw_auth or {}).get(cli)
            if raw in (RETIRED_AUTH, VISITOR_AUTH):
                continue
            if declared_map[cli] != issued:
                drifts.append(AuthPolicyDrift(cli=cli, issued=issued, declared=declared_map[cli]))
        return tuple(drifts)

    @staticmethod
    def merge_linked_worktree_drifts(
        main_drifts: Iterable[AuthPolicyDrift],
        worktree_drifts: Iterable[AuthPolicyDrift],
        *,
        main_checkout: Path,
    ) -> tuple[tuple[AuthPolicyDrift, Path | None], ...]:
        """Return main-checkout drifts first, then distinct linked-worktree drifts."""
        main_list = tuple(main_drifts)
        main_declared = {drift.cli: drift.declared for drift in main_list}
        merged: list[tuple[AuthPolicyDrift, Path | None]] = [(drift, None) for drift in main_list]
        for drift in worktree_drifts:
            if main_declared.get(drift.cli) != drift.declared:
                merged.append((drift, main_checkout))
        return tuple(merged)


def _checked(
    value: object, key: str, allowed: tuple[str, ...], offered: tuple[str, ...] | None = None
) -> str:
    """Return *value* when it is in *allowed*; the error lists *offered* (default *allowed*)."""
    if value not in allowed:
        raise BackendConfigError(
            f"booley.toml [agent] {key}={value!r} is invalid; "
            f"use one of {', '.join(repr(a) for a in offered or allowed)}."
        )
    return str(value)


AGENT_KEYS = frozenset({"auth", "git", "clis", "default", "provider"})
_RETIRED_AGENT_ALIASES = frozenset({"primary", "primary_auth", "secondary", "secondary_auth"})
AGENT_GIT_KEYS = frozenset({"name", "email"})


def validate_agent_git_section(agent: Mapping[str, Any]) -> None:
    """Validate optional ``[agent.git]`` is a table with only ``name`` and ``email``."""
    raw_git = agent.get("git")
    if raw_git is None:
        return
    if not isinstance(raw_git, Mapping):
        raise BackendConfigError("booley.toml [agent.git] must be a table")
    unknown = sorted(str(key) for key in raw_git if key not in AGENT_GIT_KEYS)
    if unknown:
        raise BackendConfigError(
            f"booley.toml [agent.git] has unknown key(s): {', '.join(unknown)}"
        )


def parse_agent_section(
    agent: Mapping[str, Any], *, keep_retired_auth: bool = False
) -> DeclaredAgent:
    """Check the shape of ``[agent]``: ``clis``, ``default``/``provider``, ``auth``.

    ``auth = "auto"`` (string or table entry) is retired and raises, unless
    *keep_retired_auth*: the two readers that repair or report it (``booley init`` and
    Doctor) keep it so they can name the replacement.

    Environment-free, so every reader agrees on it. ``clis`` and ``default`` are retired:
    :func:`retired_cli_keys` decides whether a load refuses or ignores them.
    """
    unknown = sorted(
        str(key) for key in agent if key not in AGENT_KEYS and key not in _RETIRED_AGENT_ALIASES
    )
    if unknown:
        raise BackendConfigError(f"booley.toml [agent] has unknown key(s): {', '.join(unknown)}")
    validate_agent_git_section(agent)
    raw_clis, clis = agent.get("clis"), None
    if raw_clis is not None:
        if not isinstance(raw_clis, list) or not raw_clis:
            raise BackendConfigError(
                "booley.toml [agent] clis must be a non-empty list of distinct Agent CLIs"
            )
        # Check each entry before comparing them: a nested list or table is unhashable.
        clis = tuple(_checked(cli, "clis", AGENT_CLIS) for cli in raw_clis)
        if len(set(clis)) != len(clis):
            raise BackendConfigError(
                "booley.toml [agent] clis must be a non-empty list of distinct Agent CLIs"
            )
    default, provider = agent.get("default"), agent.get("provider")
    if None not in (default, provider) and default != provider:
        raise BackendConfigError(
            f"booley.toml [agent] default={default!r} conflicts with provider={provider!r}; "
            "provider is the old spelling of default."
        )
    chosen = default if default is not None else provider
    chosen = None if chosen is None else _checked(chosen, "default", AGENT_CLIS)
    return DeclaredAgent(
        clis,
        chosen or (clis[0] if clis else None),
        _parse_auth(agent, keep_retired_auth=keep_retired_auth),
    )


class RetiredAuthError(BackendConfigError):
    """``auth = "auto"`` was read by a loader that does not repair it."""


def _retired_auth_error(where: str) -> BackendConfigError:
    """The load error for ``auth = "auto"``; *where* names the string or table entry."""
    return RetiredAuthError(
        f'booley.toml {where} = {RETIRED_AUTH!r} is retired; set "subscription" or '
        '"api_key", or re-run booley init'
    )


def _parse_auth(
    agent: Mapping[str, Any], *, keep_retired_auth: bool = False
) -> str | Mapping[str, str] | None:
    raw = agent.get("auth")
    if raw == RETIRED_AUTH:
        if not keep_retired_auth:
            raise _retired_auth_error("[agent] auth")
        return RETIRED_AUTH
    if raw is None or isinstance(raw, str):
        return None if raw is None else _checked(raw, "auth", _ENV_AUTH_MODES, VALID_AUTH_MODES)
    if not isinstance(raw, dict):
        raise BackendConfigError(
            "booley.toml [agent] auth must be a policy or an [agent.auth] table"
        )
    table = {}
    for cli, policy in raw.items():
        if policy == RETIRED_AUTH:
            if not keep_retired_auth:
                raise _retired_auth_error(f"[agent.auth] {cli}")
            table[_checked(cli, "auth key", AGENT_CLIS)] = RETIRED_AUTH
            continue
        table[_checked(cli, "auth key", AGENT_CLIS)] = _checked(
            policy, f"auth.{cli}", _ENV_AUTH_MODES, VALID_AUTH_MODES
        )
        if cli == "claude" and policy == GATEWAY_AUTH:
            raise BackendConfigError(
                "booley.toml [agent.auth] claude='gateway' is invalid: the gateway routes Codex only"
            )
    return table


_RETIRED_CLI_KEYS = ("clis", "default", "provider")


def retired_cli_keys(data: Mapping[str, Any]) -> tuple[str, ...]:
    """The retired ``[agent]`` CLI keys present in *data*, which every load then ignores.

    Raises ``BackendConfigError`` when honoring them would move Specialists off Claude
    (a declared default other than Claude, or a ``clis`` set without Claude): the text
    gives the ``[models]`` lines that keep each unpinned Specialist on that CLI. A
    malformed value keeps :func:`parse_agent_section`'s shape error.
    """
    agent = data.get("agent", {})
    section = agent if isinstance(agent, dict) else {}
    declared = parse_agent_section(section, keep_retired_auth=True)
    present = tuple(key for key in _RETIRED_CLI_KEYS if key in section)
    if declared.default not in (None, "claude"):
        cli = declared.default
    elif declared.clis and "claude" not in declared.clis:
        cli = declared.clis[0]
    else:
        return present
    keys = ", ".join(present)
    models = data.get("models")
    pinned = set(models) if isinstance(models, dict) else set()
    lines = "".join(
        f'\n{name} = "{_DEFAULT_SPECIALIST_MODEL[cli]}"' for name in sorted(SPECIALISTS - pinned)
    )
    keep = f"To keep them on {cli}, add:\n[models]{lines}\nthen delete" if lines else "Delete"
    raise BackendConfigError(
        f"booley.toml uses retired [agent] {keys}: Specialists now run on the first usable "
        f"Agent CLI, Claude Code first. {keep} [agent] {keys}."
    )


NO_AGENT_CLI_OFFERED = "this Sandbox offers no Agent CLI"


def offered_agent_clis() -> tuple[str, ...]:
    """The Agent CLIs a launch may pick its default from, Claude before Codex.

    Inside a Sandbox, those :func:`sandbox_agent_clis` allows (empty when it allows
    none); on the host, every Agent CLI. Reads the environment only, no credential.
    """
    if not inside_session_runtime():
        return AGENT_CLIS
    allowed = sandbox_agent_clis()
    return tuple(cli for cli in AGENT_CLIS if cli in allowed)


def visitor_mode_honoured() -> bool:
    """Whether a recorded ``visitor`` runs the visitor mode here.

    True in a hand-written Sandbox: a Sandbox with no decodable ``BOOLEY_AGENT_CLIS``
    record whose spec sets ``BOOLEY_AGENT_APP`` or ``BOOLEY_PRIMARY_AUTH``. Elsewhere (the
    host, an issued Sandbox, a CI runner) ``visitor`` reads as ``subscription``.
    """
    handoff = os.environ.get("BOOLEY_AGENT_APP") or os.environ.get("BOOLEY_PRIMARY_AUTH")
    return (
        inside_session_runtime() and not _recorded_cli_policies() and bool((handoff or "").strip())
    )


def policy_in_force(recorded: str | None) -> str:
    """The policy a CLI runs under for its ``booley.toml`` value.

    A missing value is ``subscription``, and so is ``visitor`` where
    :func:`visitor_mode_honoured` is false.
    """
    if recorded is None or (recorded == VISITOR_AUTH and not visitor_mode_honoured()):
        return DEFAULT_AUTH
    return recorded


def unrecorded_cli_policy(cli: str, project_root: Path) -> str:
    """The policy for *cli* when neither the issued record nor a published hand-off names one.

    A hand-written Sandbox reads the Project's recorded ``[agent] auth`` (``booley.toml``
    in ``BOOLEY_DIR``, else the Project Root's own Booley Directory): a missing or
    unreadable value is ``subscription``. A recorded ``gateway`` keeps the visitor
    lookup, and so does a ``BOOLEY_PRIMARY_AUTH=gateway`` hand-off, which the registrar
    does not publish when a personal credential wins. Elsewhere the lookup is the
    visitor mode.
    """
    if not visitor_mode_honoured() or env_auth_mode(os.environ.get("BOOLEY_PRIMARY_AUTH")):
        return VISITOR_AUTH
    env_dir = os.environ.get("BOOLEY_DIR")
    booley_dir = (
        Path(env_dir)
        if env_dir
        else Path(os.path.normpath(project_root.absolute())) / BOOLEY_DIR_NAME
    )
    data = _read_toml(_resolve_booley_toml(booley_dir)) or {}
    section = data.get("agent")
    try:
        auth = parse_agent_section(section if isinstance(section, dict) else {}).auth
    except BackendConfigError:
        return DEFAULT_AUTH
    recorded = auth.get(cli) if isinstance(auth, Mapping) else auth
    policy = policy_in_force(recorded)
    return VISITOR_AUTH if policy == GATEWAY_AUTH else policy


def _declared_policies(declared: DeclaredAgent) -> dict[str, str]:
    """One declared policy per Agent CLI, Claude first.

    The ``[agent.auth]`` entry, else a string ``[agent] auth`` the CLI accepts, else
    ``subscription``. A string ``gateway`` routes Codex only, so Claude then bills its
    subscription.
    """
    auth = declared.auth
    if isinstance(auth, str):
        return {
            cli: policy_in_force(None if auth == GATEWAY_AUTH and cli == "claude" else auth)
            for cli in AGENT_CLIS
        }
    return {cli: policy_in_force((auth or {}).get(cli)) for cli in AGENT_CLIS}


def _auth_policies(declared: DeclaredAgent, *, lazy: bool) -> dict[str, str]:
    """One policy per Agent CLI: the declared one, then the issued record or the hand-off.

    A hand-written spec's hand-off applies to every Agent CLI, so whichever CLI the
    launch picks bills under it. Inside a Sandbox every path reads the environment, so
    Booley's own calls bill as a Specialist launch does; on the host only *lazy* does.
    """
    policies = _declared_policies(declared)
    inside = inside_session_runtime()
    from_env = lazy or inside
    if from_env and (recorded := _recorded_cli_policies()):  # an issued spec: the record rules
        policies.update(recorded)
    elif gateway_handoff_active():
        policies["codex"] = GATEWAY_AUTH
    elif from_env and env_auth_handoff() is not None:
        # A hand-written spec without the CLI record.
        policies.update(dict.fromkeys(AGENT_CLIS, _env_auth()))
    if not inside:  # the gateway is honored in a Sandbox only
        policies = {cli: DEFAULT_AUTH if p == GATEWAY_AUTH else p for cli, p in policies.items()}
    return policies


def _recorded_cli_policies() -> dict[str, str]:
    """The ``BOOLEY_AGENT_CLIS`` record of the issued spec; empty when absent or malformed.

    A recorded ``auto`` reads as ``visitor`` here, in Sandbox readers only; the host
    rejects it as retired through :func:`decode_cli_policies`.
    """
    raw = os.environ.get(AGENT_CLIS_ENV, "")
    try:
        decoded = decode_cli_policies(raw, legacy_auto=True)
    except ValueError as exc:
        logger.warning("Ignoring %s: %s", AGENT_CLIS_ENV, exc)
        return {}
    return {
        cli: VISITOR_AUTH if policy == RETIRED_AUTH else policy for cli, policy in decoded.items()
    }


def _retired_models_error(models: Mapping[str, Any], default_cli: str) -> BackendConfigError:
    """The migration error for tier keys and ``[models.roles]``, showing the new entries."""
    tiers = dict(_RETIRED_TIER_MODELS[default_cli])
    tiers.update({t: models[t].strip() for t in tiers if isinstance(models.get(t), str)})
    raw_roles = models.get("roles")
    roles = raw_roles if isinstance(raw_roles, dict) else {}
    lines, notes = [], []
    for name in sorted(SPECIALISTS):
        pin = roles.get(name)
        model = tiers.get(pin, pin) if isinstance(pin, str) and pin.strip() else tiers["standard"]
        lines.append(f'{name} = "{model}"')
        if cli_for_model(model) is None:
            notes.append(f"replace the {name} model with a claude-* or gpt-* ID")
    if "heavy" in models or "light" in models:
        notes.append("heavy and light have no equivalent; delete them")
    return BackendConfigError(
        "booley.toml [models] tier keys and [models.roles] are retired: each Specialist now "
        "has its own [models] key and its model implies the Agent CLI. Replace them with:\n"
        "[models]\n" + "\n".join(lines) + (f"\n({'; '.join(notes)})" if notes else "")
    )


def _list_entry_model(name: str, value: Any, index: int) -> str:
    """One fallback-list entry of ``[models] <name>``: a non-empty string with a known prefix."""
    entry = value.strip() if isinstance(value, str) else ""
    if not entry:
        raise BackendConfigError(
            f"booley.toml [models] {name} entry {index} must be a model ID string, not {value!r}."
        )
    if cli_for_model(entry) is None:
        raise BackendConfigError(
            f"booley.toml [models] {name} entry {entry!r} names no known Agent CLI: "
            "claude-* models run on Claude Code and gpt-* models on Codex."
        )
    return entry


def _parse_codex_effort(models: Mapping[str, Any]) -> str | None:
    """Validate optional ``[models] codex_effort`` against ``CODEX_EFFORT_LEVELS``."""
    if CODEX_EFFORT_KEY not in models:
        return None
    raw = models[CODEX_EFFORT_KEY]
    if not isinstance(raw, str) or raw not in CODEX_EFFORT_LEVELS:
        raise BackendConfigError(
            f"booley.toml [models] {CODEX_EFFORT_KEY}={raw!r} is invalid; "
            f"use one of {', '.join(repr(level) for level in CODEX_EFFORT_LEVELS)}.",
            fix=(
                f"set [models] {CODEX_EFFORT_KEY} to one of "
                f"{', '.join(CODEX_EFFORT_LEVELS)}, or delete it to use the default 'high'"
            ),
        )
    return raw


def _parse_models(
    models: Mapping[str, Any], default_cli: str
) -> tuple[dict[str, str | tuple[str, ...]], str | None]:
    """Validate ``[models]``; return ``(specialist_models, codex_effort)``."""
    if RETIRED_MODEL_KEYS & set(models):
        raise _retired_models_error(models, default_cli)
    # Sorted so the loader names the same key Doctor does when several are bad.
    if unknown := sorted(set(models) - MODEL_KEYS):
        valid = ", ".join(sorted(MODEL_KEYS))
        keys = ", ".join(f"[models] {key}" for key in unknown)
        raise BackendConfigError(
            unknown_models_key_message(unknown[0]), fix=f"delete {keys}; valid keys are {valid}"
        )
    codex_effort = _parse_codex_effort(models)
    pins: dict[str, str | tuple[str, ...]] = {}
    for name, value in models.items():
        if name == CODEX_EFFORT_KEY:
            continue
        if isinstance(value, list):
            if not value:
                raise BackendConfigError(
                    f"booley.toml [models] {name} is an empty list; list at least one model ID."
                )
            pins[name] = tuple(_list_entry_model(name, item, i) for i, item in enumerate(value, 1))
            continue
        model = value.strip() if isinstance(value, str) else ""
        cli = cli_for_model(model)
        if cli is None:
            raise BackendConfigError(
                f"booley.toml [models] {name}={value!r} names no known Agent CLI: "
                "claude-* models run on Claude Code and gpt-* models on Codex."
            )
        pins[name] = model
    return pins, codex_effort


def parse_models_section(
    models: Mapping[str, Any], default_cli: str
) -> dict[str, str | tuple[str, ...]]:
    """Check ``[models]``; return the Specialist -> model pins.

    A value is one model ID (strict: it runs on its prefix's Agent CLI, no fallback) or
    the hidden fallback list: a non-empty array of model IDs tried in order at launch
    (ADR 0084 amendment, #2836; deliberately absent from user docs). The launch skips a
    list entry whose Agent CLI the Sandbox does not offer or has no login, which lets
    one list serve visitors logged in to different Agent CLIs. *default_cli* fills the
    retired tier keys' migration text.
    """
    return _parse_models(models, default_cli)[0]


def resolve_cli_policies(
    data: Mapping[str, Any], *, lazy: bool, keep_retired_auth: bool = False
) -> dict[str, str]:
    """Each Agent CLI's auth policy: ``[agent] auth``, then (Sandbox or *lazy*) the environment.

    The ``[agent]`` half of :func:`settings_from_data` (same arguments, same
    ``BackendConfigError`` for a malformed ``[agent]``), without the retired-key check,
    ``[models]`` or the gateway pin, for Doctor's audits.
    """
    agent = data.get("agent", {})
    declared = parse_agent_section(
        agent if isinstance(agent, dict) else {}, keep_retired_auth=keep_retired_auth
    )
    return _auth_policies(declared, lazy=lazy)


def settings_from_data(
    data: Mapping[str, Any], *, lazy: bool, keep_retired_auth: bool = False
) -> AgentSettings:
    """Build and validate settings from a parsed booley.toml, shared by every loader.

    *lazy* is the Specialist-subprocess path. Inside a Sandbox both paths apply the issued
    spec's ``BOOLEY_AGENT_CLIS`` record, else the ``BOOLEY_PRIMARY_AUTH`` hand-off (a
    ``gateway`` hand-off routes Codex only), so Booley's own calls (Doctor, the MCP
    server) bill as a Specialist launch does. On the host only *lazy* reads them; the
    eager path uses ``[agent] auth`` alone.
    *keep_retired_auth* is :func:`parse_agent_section`'s flag, for Doctor's
    audits. No source names the default CLI: the launch picks the first usable offered
    CLI, and a ``[models]`` string of either prefix loads. Retired ``[agent]`` CLI keys
    are ignored or refused (:func:`retired_cli_keys`), as is ``BOOLEY_PRIMARY_PROVIDER``.
    """
    retired_cli_keys(data)
    if (os.environ.get("BOOLEY_PRIMARY_PROVIDER") or "").strip():
        logger.warning(
            "BOOLEY_PRIMARY_PROVIDER is retired and ignored; remove it from the environment"
        )
    policies = resolve_cli_policies(data, lazy=lazy, keep_retired_auth=keep_retired_auth)
    offered = offered_agent_clis()
    default_cli = next(iter(offered), _DEFAULT_PROVIDER)
    models = data.get("models", {})
    if not isinstance(models, dict):
        logger.warning("booley.toml [models] is not a table; ignoring")
        models = {}
    pin = _gateway_pin(offered, policies)
    try:
        specialist_models, codex_effort = _parse_models(models, default_cli)
    except BackendConfigError as exc:
        exc.in_models = True
        raise
    return AgentSettings(
        default_cli=default_cli,
        default_picked_at_launch=True,
        auth=policies,
        specialist_models=specialist_models,
        codex_effort=codex_effort,
        model_pin=pin.model,
        effort_pin=pin.effort,
    )


def get_agent_settings() -> AgentSettings:
    """Return validated settings, resolving environment and Project defaults lazily."""
    global _agent_settings
    if _agent_settings is None:
        _agent_settings = settings_from_data(_project_toml_from_env(), lazy=True)
    return _agent_settings


def worktree_agent_settings(worktree: Path) -> AgentSettings:
    """The settings a Specialist run in *worktree* resolves, without installing them.

    Reads the checkout's own ``booley.toml`` (``[agent]``, ``[models]``) plus the
    Sandbox's recorded per-CLI policies and auth hand-off, like a Specialist
    subprocess. Never touches the cached settings. Validation errors raise
    (``BackendConfigError``, layout ``RuntimeError``, ``FileNotFoundError``); a
    ``booley.toml`` that does not parse is skipped with a warning and gives defaults.

    A checkout without a local Booley Directory falls back to ambient resolution
    via ``BooleyPaths.for_checkout`` without touching process-wide caches.
    """
    return settings_from_data(
        _project_toml_in(BooleyPaths.for_checkout(worktree).checkout_dir), lazy=True
    )


def set_agent_settings(settings: AgentSettings | None) -> None:
    """Replace or clear cached settings for deterministic tests and composition."""
    global _agent_settings
    _agent_settings = settings


def _project_toml_from_env() -> dict[str, Any]:
    """The Project's booley.toml via ``BOOLEY_DIR`` (what a Specialist subprocess sees).

    Container layout: the toml mounted flat in ``BOOLEY_DIR``; host: ``<repo>/.booley``.
    """
    booley_dir = os.environ.get("BOOLEY_DIR")
    return _project_toml_in(Path(booley_dir)) if booley_dir else {}


def _project_toml_in(base: Path) -> dict[str, Any]:
    """The parsed ``booley.toml`` in Booley Directory *base* (flat or ``.booley``), else ``{}``."""
    candidates = (
        booley_dir_parts.BOOLEY_TOML.under(base),
        booley_dir_parts.BOOLEY_TOML.under(base / BOOLEY_DIR_NAME),
    )
    return next((data for path in candidates if (data := _read_toml(path)) is not None), {})


def _read_toml(path: Path) -> dict[str, Any] | None:
    """The parsed toml at *path*, or ``None`` when it is missing or unreadable."""
    try:
        return read_booley_toml(path)
    except (OSError, BooleyTomlError) as e:
        logger.warning("Failed to read agent config from %s: %s", path, e)
        return None


def parse_sandbox_config(data: dict) -> SandboxConfig:
    """Parse ``[sandbox]`` from ``booley.toml`` (single container memory limit)."""
    section = data.get("sandbox", {})
    image = section.get("image", SANDBOX_IMAGE)
    if not isinstance(image, str) or not image.strip():
        logger.warning("Invalid sandbox image %r; falling back to %r", image, SANDBOX_IMAGE)
        image = SANDBOX_IMAGE

    memory = ""
    mem_val = section.get("memory", "")
    if isinstance(mem_val, str):
        memory = mem_val.strip()
    elif mem_val:
        logger.warning("Invalid [sandbox] memory %r; ignoring", mem_val)

    swap = ""
    swap_val = section.get("swap", "")
    if isinstance(swap_val, str):
        swap = swap_val.strip()
    elif "swap" in section:
        logger.warning("Invalid [sandbox] swap %r; ignoring", swap_val)

    mount_host_skills = bool(section.get("mount_host_skills", False))

    return SandboxConfig(
        image=image, memory=memory, swap=swap, mount_host_skills=mount_host_skills
    )


def _resolve_booley_toml(project_data: Path) -> Path:
    """Resolve booley.toml in *project_data*, warning on legacy pipeline.toml."""
    path = resolve_toml(project_data)
    if path.name == "pipeline.toml" and path.exists():
        logger.warning("Using legacy pipeline.toml — rename to booley.toml")
    return path


def load_agent_settings(project_root: Path, *, booley_dir: Path | None = None) -> AgentSettings:
    """Load and install validated agent, model, sandbox, and job settings.

    The launch picks the default Agent CLI (the first usable offered CLI); ``[models]``
    pins Specialists. ``booley_dir`` lets callers that already
    resolved the canonical Booley Directory avoid repeating path discovery. Invalid
    ``[agent]`` or ``[models]`` content raises ``BackendConfigError`` — we never
    silently run a backend or model the project didn't ask for.
    """
    global _agent_settings
    data = _read_toml(
        _resolve_booley_toml(
            booley_dir or Path(os.path.normpath(project_root.absolute())) / BOOLEY_DIR_NAME
        )
    )
    settings = settings_from_data(data or {}, lazy=False)
    if data is not None:
        try:
            sandbox = replace(
                parse_sandbox_config(data), image=project_sandbox_image(project_root)
            )
            settings = replace(settings, sandbox=sandbox)
        except (OSError, KeyError, TypeError, ValueError) as e:
            logger.warning("Failed to parse booley.toml: %s (using defaults)", e)
    _agent_settings = settings
    return settings


def env_auth_handoff() -> str | None:
    """The normalized ``BOOLEY_PRIMARY_AUTH`` hand-off, or ``None`` when unset/blank.

    The single consumer-side reader of the variable (the registrar's resolver
    alone reads the raw value, once per start, to publish it), so a Specialist subprocess, the MCP
    server, Doctor and ``booley auth --status`` cannot disagree about spellings
    such as ``"gateway "``. Validity is judged by :func:`_env_auth`.

    Under ``BOOLEY_AGENT_APP=auto`` the value is the policy the registrar
    published for this start, and an unresolved or out-of-Sandbox ``auto``
    raises :class:`~booley.config.agent_app.AgentAppError` (a
    ``BackendConfigError``).
    """
    import os

    from booley.config import agent_app

    choice = agent_app.auto_choice()
    raw = choice.policy if choice else os.environ.get("BOOLEY_PRIMARY_AUTH")
    return env_auth_mode(raw)


def env_auth_mode(raw: str | None) -> str | None:
    """*raw* normalized as an environment auth mode: ``auto`` reads as ``visitor``, blank as ``None``."""
    mode = (raw or "").strip().lower() or None
    return VISITOR_AUTH if mode == RETIRED_AUTH else mode


def sandbox_cli_policy(cli: str) -> str | None:
    """The policy in force for *cli* in this Sandbox, ``None`` when it is not listed.

    A Booley-issued spec carries the ``BOOLEY_AGENT_CLIS`` record, which is then
    authoritative per CLI. Without a (decodable) record, a hand-written spec, the
    Sandbox-wide ``BOOLEY_PRIMARY_AUTH`` hand-off applies to every CLI.
    """
    if recorded := _recorded_cli_policies():
        return recorded.get(cli)
    return env_auth_handoff()


def sandbox_agent_clis() -> tuple[str, ...]:
    """The Agent CLIs this Sandbox allows, the default first; empty when none.

    ``BOOLEY_AGENT_APP=auto`` takes the set the registrar published for this
    start (every CLI with a credential). Otherwise a decodable
    ``BOOLEY_AGENT_CLIS`` record lists them, ``BOOLEY_AGENT_APP`` first and the
    rest in record order. A hand-written spec allows only the CLI
    ``BOOLEY_AGENT_APP`` names; ``none``, unset or an unknown value allows none.
    """
    from booley.config import agent_app

    if choice := agent_app.auto_choice():
        return choice.clis
    app = (os.environ.get("BOOLEY_AGENT_APP") or "").strip()
    if app not in AGENT_CLIS:
        return ()
    return (app, *(cli for cli in _recorded_cli_policies() if cli != app))


def gateway_handoff_active() -> bool:
    """Whether Codex is routed through the gateway in this Sandbox.

    Honored only inside a Sandbox: an export on the host must not silently change
    what a host-side run bills. A hand-written spec turns it on with the Sandbox-wide
    ``BOOLEY_PRIMARY_AUTH=gateway``; a Booley-issued spec only when its per-CLI record
    puts ``codex`` on the gateway, whichever CLI is the default.
    """
    return sandbox_cli_policy("codex") == GATEWAY_AUTH and inside_session_runtime()


def issued_codex_gateway() -> bool:
    """Whether this is a Booley-issued Sandbox whose record puts Codex on the gateway.

    The condition under which every Claude process Booley starts or configures has the
    gateway settings scrubbed; a hand-written spec (no record) keeps its environment.
    """
    return inside_session_runtime() and _recorded_cli_policies().get("codex") == GATEWAY_AUTH


def _env_auth() -> str:
    """The auth mode from ``BOOLEY_PRIMARY_AUTH``, warning-and-defaulting on junk.

    The env var is a harness hand-off, not user config, so an unknown value is
    degraded to the default with a warning rather than raised.
    ``gateway`` on a host (outside a Sandbox) is treated as unknown.
    """
    raw = env_auth_handoff() or VISITOR_AUTH
    if raw not in _ENV_AUTH_MODES or (raw == GATEWAY_AUTH and not inside_session_runtime()):
        logger.warning("Ignoring BOOLEY_PRIMARY_AUTH %r; using %s", raw, VISITOR_AUTH)
        return VISITOR_AUTH
    return raw


@dataclass(frozen=True, slots=True)
class AuthPolicyDrift:
    """A mismatch between declared ``booley.toml`` ``[agent.auth]`` and the issued Sandbox."""

    cli: str
    issued: str
    declared: str

    def message(self, *, linked_worktree: bool = False) -> str:
        """Human-readable drift summary for *cli*."""
        source = "this linked worktree's booley.toml" if linked_worktree else "booley.toml"
        return (
            f"{self.cli}: {source} declares [agent.auth] '{self.declared}', "
            f"but this Sandbox was issued with '{self.issued}'"
        )

    def fix_for(self, *, main_checkout: Path | None = None) -> str:
        """Actionable remedy naming ``booley session refresh`` (and the main checkout when linked)."""
        if main_checkout is not None:
            return (
                f"update [agent.auth] in the main checkout's booley.toml ({main_checkout}), "
                "then run `booley session refresh` on the host"
            )
        return "run `booley session refresh` on the host to apply the [agent.auth] change"


@dataclass(frozen=True, slots=True)
class ResolvedProjectCliPolicies:
    """Effective per-CLI auth policies and any issued-Sandbox drift for a Project."""

    policies: tuple[tuple[str, str], ...]
    drifts: tuple[AuthPolicyDrift, ...] = ()


@dataclass(frozen=True, slots=True)
class ProjectCredentialPolicies:
    """Every Agent CLI's declared policy, Claude first."""

    policies: Mapping[str, str]

    def issued_clis(self, app: str) -> tuple[str, ...]:
        """The CLIs an issued Sandbox running *app* plans: every Agent CLI, or ``none`` alone."""
        return tuple(self.policies) if app in AGENT_CLIS else (app,)


def _project_declared_agent(
    project_root: Path, *, booley_dir: Path | None = None, keep_retired_auth: bool = False
) -> DeclaredAgent:
    """Read and validate the ``[agent]`` section of a Project's ``booley.toml``."""
    if booley_dir is None:
        booley_dir = BooleyPaths.for_authoritative_root(project_root).checkout_dir
    path = _resolve_booley_toml(booley_dir)
    try:
        data = read_booley_toml(path) or {}
    except (OSError, BooleyTomlError) as exc:
        raise BackendConfigError(
            "cannot read Project credential policy; repair booley.toml"
        ) from exc
    agent = data.get("agent", {})
    if not isinstance(agent, dict):
        raise BackendConfigError("booley.toml [agent] must be a table")
    return parse_agent_section(agent, keep_retired_auth=keep_retired_auth)


def project_credential_policies(
    project_root: Path, *, booley_dir: Path | None = None
) -> ProjectCredentialPolicies:
    """Every Agent CLI's declared policy at an already-selected root.

    Reads booley.toml, and the environment only to tell where ``visitor`` runs
    (:func:`policy_in_force`), and fails closed on invalid input.
    """
    return ProjectCredentialPolicies(
        _declared_policies(_project_declared_agent(project_root, booley_dir=booley_dir))
    )


def project_cli_policies(
    project_root: Path, *, booley_dir: Path | None = None
) -> tuple[tuple[str, str], ...]:
    """Each Agent CLI with its declared auth policy, Claude first."""
    found = project_credential_policies(project_root, booley_dir=booley_dir)
    return tuple((name, found.policies.get(name, DEFAULT_AUTH)) for name in AGENT_CLIS)


def effective_project_cli_policies(
    project_root: Path,
    *,
    booley_dir: Path | None = None,
    clis: Iterable[str] = AGENT_CLIS,
    keep_retired_auth: bool = False,
) -> ResolvedProjectCliPolicies:
    """Each selected Agent CLI's effective auth policy and any issued-Sandbox drift.

    Outside a Sandbox, returns declared ``booley.toml`` policies (keeping ``gateway``
    unmapped for host-side reporting) with no drift. Inside a Sandbox, applies the
    issued ``BOOLEY_AGENT_CLIS`` record or hand-off via :func:`_auth_policies` and
    surfaces any mismatch against ``booley.toml``.
    """
    declared = _project_declared_agent(
        project_root, booley_dir=booley_dir, keep_retired_auth=keep_retired_auth
    )
    selected = tuple(clis)
    if inside_session_runtime():
        policies = _auth_policies(declared, lazy=False)
        drifts = declared.issued_policy_drifts(clis=selected)
    else:
        policies = _declared_policies(declared)
        drifts = ()
    return ResolvedProjectCliPolicies(tuple((cli, policies[cli]) for cli in selected), drifts)
