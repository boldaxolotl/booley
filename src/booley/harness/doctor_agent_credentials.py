"""Agent CLI credential checks shared by ``booley doctor`` and ``booley host doctor``.

Grades each Agent CLI a Project allows: the recorded ``[agent] auth``, the
gateway model and effort pin variables and the credential the policy needs.
``booley host doctor`` also checks the host's gateway hand-off and the stored
credential's permissions, and defers a subscription sign-in to the Sandbox.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from booley.audit import host_environment
from booley.audit.doctor_waivers import warning
from booley.config.gateway import (
    GATEWAY_AUTH,
    GATEWAY_EFFORT_ENV,
    GATEWAY_MODEL_ENV,
    HIDDEN_GATEWAY_ENV,
    GatewayConfigError,
    gateway_model_pin_from_env,
    gateway_settings_from_env,
)
from booley.core.boundary import as_dict
from booley.core.host_shell import quote_arg
from booley.harness import doctor_shared, host_doctor
from booley.harness.doctor_shared import Check, Fail, Reporter, Warn, warning_sink
from booley.harness.setup.readiness import ProjectAudit
from booley.runtime import auth_token, runtime_context
from booley.runtime.gateway_token import GatewayTokenCommandError, run_token_command

if TYPE_CHECKING:
    from booley.config.agent import DeclaredAgent
    from booley.config.agent_app import AgentAppChoice


# Shown wherever a Claude session cannot grade the gateway it was deliberately kept from.
HIDDEN_GATEWAY_NOTE = (
    "Codex gateway settings are hidden from Claude sessions; "
    "run `booley doctor` in a T3 Code thread's terminal to check them "
    "(from a host shell: `booley session enter -- booley doctor`)"
)


def gateway_hidden_here() -> bool:
    """Whether this process is a Claude session with the gateway settings scrubbed."""
    return os.environ.get(HIDDEN_GATEWAY_ENV) == "1"


def is_sandbox_subscription(project: ProjectAudit | None, cli: str, auth_policy: str) -> bool:
    """Whether *cli* runs under ``subscription`` rather than host/gateway."""
    return (
        auth_policy == "subscription"
        and _recorded_auth(doctor_shared.declared_agent(project), cli) != GATEWAY_AUTH
    )


def run_agent_credential_checks(
    project: ProjectAudit, reporter: Reporter, *, checkout: Path | None = None, host: bool = False
) -> None:
    """Run credential checks when the invocation profile includes agents.

    *host* is ``booley host doctor``'s run, which adds the host-only checks.
    """
    if not reporter.agent_check_enabled("agent credential checks"):
        return
    reported, auto_choice = _report_agent_app_choice(reporter)
    if not reported:
        return
    audit = _agent_audit(project, auto_choice)
    default_cli, allowed = audit.default_cli, audit.allowed
    _check_auth_recorded(project, audit.listed, reporter, checkout=checkout)
    if host:
        reporter.diagnostics(host_doctor.inspect_host_gateway_handoff())
    # Pins apply to gateway-routed Codex only, so judge them under Codex's policy when it is listed.
    pin_cli = auth_token.APP_CODEX if auth_token.APP_CODEX in allowed else default_cli
    _check_gateway_model_pin(audit.policy(pin_cli), pin_cli, reporter)
    from booley.config.agent import required_agent_clis

    required = required_agent_clis(default_cli, project.booley_toml.get("models"))
    for cli in allowed:
        _check_cli_credentials(
            project,
            cli,
            reporter,
            is_default=cli == default_cli,
            required=cli in required,
            auto_choice=auto_choice,
            auth_policy=audit.policy(cli),
            host=host,
        )


def _recorded_auth_fix(
    declared: DeclaredAgent | None, clis: tuple[str, ...], cli: str, value: str, init: str
) -> str:
    """How to record *value* for *cli*, in the form ``[agent] auth`` already has."""
    auth = declared.auth if declared else None
    if isinstance(auth, dict):
        where = f'set {cli} = "{value}" under [agent.auth]'
    elif len(clis) == 1:
        where = f'set auth = "{value}" under [agent]'
    elif auth is None:
        where = f'set {cli} = "{value}" under [agent.auth]'
    else:
        where = (
            f'replace auth = "{auth}" under [agent] with an [agent.auth] table that sets '
            f'{cli} = "{value}"'
        )
    return f"{where} in booley.toml, or re-run {init}"


def _check_auth_recorded(
    project: ProjectAudit,
    clis: tuple[str, ...],
    reporter: Reporter,
    *,
    checkout: Path | None = None,
) -> None:
    """FAIL each Project CLI whose ``[agent] auth`` is missing, ``auto``, or a stray ``visitor``.

    ``visitor`` is stray outside a Sandbox set up by hand.

    A Project records its billing choice. The finding names the value ``booley init``
    would record. ``visitor`` runs only where ``visitor_mode_honoured`` holds.
    """
    from booley.config.agent import RETIRED_AUTH, visitor_mode_honoured
    from booley.harness import init_cmd

    declared = doctor_shared.declared_agent(project)
    for cli in clis:
        recorded = _recorded_auth(declared, cli)
        if recorded not in (None, RETIRED_AUTH, auth_token.VISITOR_AUTH):
            continue
        if recorded == auth_token.VISITOR_AUTH and visitor_mode_honoured():
            continue
        value = init_cmd.detected_auth_policy(cli)
        state = {None: "is not set", RETIRED_AUTH: f"{RETIRED_AUTH!r} is retired"}.get(
            recorded, f"{recorded!r} applies only in a Sandbox set up by hand"
        )
        reporter.fail_(
            f"{cli}: booley.toml [agent] auth {state}; detected: {value}",
            _recorded_auth_fix(
                declared, clis, cli, value, runtime_context.booley_init_command(checkout)
            ),
            check_id="agent.credential-policy",
            subject=cli,
        )


def _check_gateway_cli(
    cli: str, reporter: Reporter, *, auto_choice: AgentAppChoice | None, required: bool
) -> None:
    if gateway_hidden_here():
        reporter.note_(HIDDEN_GATEWAY_NOTE)
        return
    _check_gateway_auth(cli, reporter, chosen_by_auto=auto_choice is not None or not required)


def _check_cli_credentials(
    project: ProjectAudit | None,
    cli: str,
    reporter: Reporter,
    *,
    is_default: bool,
    required: bool,
    auto_choice: AgentAppChoice | None,
    auth_policy: str,
    host: bool,
) -> None:
    """Audit one allowed Agent CLI's credential and policy."""
    if auth_policy == GATEWAY_AUTH:
        _check_gateway_cli(cli, reporter, auto_choice=auto_choice, required=required)
        return
    sandbox_sub = is_sandbox_subscription(project, cli, auth_policy)
    if sandbox_sub and host:
        reporter.diagnostics(host_doctor.inspect_host_subscription_note(cli))
        return
    try:
        plan = auth_token.credential_plan(cli, auth_policy)
    except ValueError as exc:
        reporter.fail_(str(exc), check_id="agent.credential-policy", subject=cli)
        return
    _check_agent_auth_token(
        cli,
        reporter.pass_,
        reporter.warn_,
        reporter.skip_,
        policy=auth_policy,
        plan=plan,
        _fail=(
            (
                lambda message, fix="": reporter.fail_(
                    message, fix, check_id="agent.credential-missing", subject=cli
                )
            )
            if (required or sandbox_sub)
            else None
        ),
        missing_fix=auth_token.missing_credential_fix(cli, auth_policy),
        is_default=is_default,
        missing_fails=required and not is_default,
    )
    if host:
        _check_stored_credential_permissions(cli, auth_policy, reporter)


def _check_stored_credential_permissions(cli: str, auth_policy: str, reporter: Reporter) -> None:
    if (
        not auth_token.uses_stored_credential(cli, auth_policy)
        or auth_token.stored_token_mode(cli) is None
        or auth_token.stored_token_is_private(cli)
    ):
        return
    path = auth_token.token_path(cli)
    warn = warning_sink(reporter.warn_, "agent.stored-credential-permissions", subject=cli)
    warn(
        f"{_AGENT_APP_LABELS[cli]}: stored credential is readable by others: {path}",
        f"run `chmod 600 {quote_arg(str(path))}`",
    )


def _report_agent_app_choice(reporter: Reporter) -> tuple[bool, AgentAppChoice | None]:
    """PASS the app ``BOOLEY_AGENT_APP=auto`` chose; FAIL when it cannot be honored.

    Prints nothing for explicit values. Returns whether the remaining agent
    checks should run (``False`` after a FAIL, which they would only repeat)
    and the ``auto`` choice, ``None`` for an explicit app.
    """
    from booley.config import agent_app

    try:
        choice = agent_app.auto_choice()
    except agent_app.AgentAppError as exc:
        reporter.fail_(str(exc), check_id="agent.credential-policy", subject="BOOLEY_AGENT_APP")
        return False, None
    if choice is not None:
        labels = [_AGENT_APP_LABELS[cli] for cli in choice.clis]
        if len(labels) > 1:
            labels[0] += " (default)"
            subject = "Agent CLIs: " + ", ".join(labels)
        else:
            subject = f"Agent app: {labels[0]}"
        reporter.pass_(f"{subject} chosen by BOOLEY_AGENT_APP=auto ({choice.reason})")
    return True, choice


def _check_gateway_model_pin(auth_policy: str, provider: str, reporter: Reporter) -> None:
    """FAIL an invalid gateway model/effort pin; NOTE pin variables set where they are ignored.

    The pin applies only under the gateway policy with the Codex provider, as in
    ``config.agent._gateway_pin``. A valid pin prints nothing (the gateway check
    stays one PASS). Values are never printed.
    """
    if auth_policy == GATEWAY_AUTH and provider == auth_token.APP_CODEX:
        try:
            gateway_model_pin_from_env()
        except GatewayConfigError as exc:
            reporter.fail_(str(exc), check_id="agent.credential-policy", subject=provider)
        return
    ignored = [
        name
        for name in (GATEWAY_MODEL_ENV, GATEWAY_EFFORT_ENV)
        if (os.environ.get(name) or "").strip()
    ]
    if ignored:
        reporter.note_(
            f"{' and '.join(ignored)} ignored: only BOOLEY_PRIMARY_AUTH=gateway "
            "with the Codex provider inside a Sandbox applies them"
        )


def _check_gateway_auth(provider: str, reporter: Reporter, *, chosen_by_auto: bool) -> None:
    """Grade the env-selected gateway policy: it routes Codex only and needs URL + token.

    *chosen_by_auto* means ``BOOLEY_AGENT_APP=auto`` picked the gateway because it
    found no Claude or Codex login, or because the CLI is not the Project's default
    (it cannot run yet), so a token command that cannot print a token yet is a
    warning. With an explicit default app it stays a FAIL.
    """
    if provider != auth_token.APP_CODEX:
        reporter.fail_(
            f"auth '{GATEWAY_AUTH}' routes Codex only; set [agent] default = 'codex'",
            check_id="agent.credential-missing",
            subject=provider,
        )
        return
    try:
        settings = gateway_settings_from_env()
    except GatewayConfigError as exc:
        reporter.fail_(str(exc), check_id="agent.credential-missing", subject=provider)
        return
    if settings.token_command:
        # A fresh check, not the cache: Doctor reports whether the command works now.
        try:
            run_token_command(settings.token_command)
        except GatewayTokenCommandError as exc:
            if chosen_by_auto:
                # Like a missing login in the visitor mode: the user has not signed in
                # yet, which is a warning, not a broken setup.
                reporter.warn_(
                    warning("agent.credential-missing", str(exc), subject=provider),
                    "get the gateway token its command reads, or sign in to Claude Code or "
                    "Codex and run `python -m booley.harness.incontainer_register`",
                )
            else:
                reporter.fail_(
                    str(exc),
                    "get the gateway token its command reads",
                    check_id="agent.credential-missing",
                    subject=provider,
                )
            return
    reporter.pass_(f"Codex auth: the gateway at {settings.url} ({settings.token_source})")


def _recorded_auth(declared: DeclaredAgent | None, cli: str) -> str | None:
    """The auth policy booley.toml records for *cli*, ``None`` when it records none."""
    auth = declared.auth if declared else None
    return auth if isinstance(auth, str) else (auth or {}).get(cli)


@dataclass(frozen=True)
class _AgentAudit:
    """The Agent CLIs a Project run resolves and the policy each one runs under."""

    default_cli: str
    listed: tuple[str, ...]  # the Project's Agent CLIs, default first
    allowed: tuple[str, ...]  # the CLIs to audit, default first
    policies: dict[str, str]  # CLI -> the resolver's policy
    fallback: str  # the policy of a CLI the resolver gave none

    def policy(self, cli: str) -> str:
        """*cli*'s policy; the hand-off audits a sole listed Claude as gateway (it routes Codex only)."""
        from booley.config.agent import RETIRED_AUTH, gateway_handoff_active

        if gateway_handoff_active() and self.listed == (cli,):
            return GATEWAY_AUTH
        policy = self.policies.get(cli, self.fallback)
        return self.fallback if policy == RETIRED_AUTH else policy


def _resolved_agent(
    project: ProjectAudit | None, clis: tuple[str, ...] = ()
) -> tuple[str, tuple[str, ...], dict[str, str]] | None:
    """What the runtime resolves from the Project's ``[agent]``; ``None`` when it refuses it.

    *clis*, when given, replaces ``[agent] clis``. The config audit FAILs a refused table.
    """
    from booley.config.agent import BackendConfigError, resolve_agent_clis

    if project is None:
        return None
    agent: dict[str, Any] = as_dict(project.booley_toml.get("agent"), default={}) or {}
    if clis:
        agent["clis"] = list(clis)
    try:
        return resolve_agent_clis({"agent": agent}, lazy=False, keep_retired_auth=True)
    except BackendConfigError:
        return None


def _agent_audit(project: ProjectAudit | None, auto_choice: AgentAppChoice | None) -> _AgentAudit:
    """The default CLI, allowed CLIs and policies Doctor audits, from the runtime resolver.

    A table the resolver refuses audits the default CLI alone. Without a Project the
    ambient ``BOOLEY_PRIMARY_AUTH`` hand-off is the policy.
    """
    from booley.config.agent import (
        _DEFAULT_PROVIDER,
        DEFAULT_AUTH,
        VALID_AUTH_MODES,
        env_auth_handoff,
        resolve_default_cli,
    )

    resolved = _resolved_agent(project)
    if resolved is None:
        found = resolve_default_cli(doctor_shared.declared_agent(project))
        default_cli, others, policies = (found[0] if found else _DEFAULT_PROVIDER), (), {}
    else:
        default_cli, clis, policies = resolved
        others = tuple(cli for cli in clis if cli != default_cli)
    listed = (default_cli, *others)
    allowed = listed
    if auto_choice is not None:  # the auto set can name a CLI that [agent] clis does not list
        allowed = (default_cli, *(cli for cli in auto_choice.clis if cli != default_cli))
        widened = _resolved_agent(project, allowed) if resolved else None
        policies = widened[2] if widened else policies
    fallback = DEFAULT_AUTH
    if project is None:
        env_auth = env_auth_handoff() or ""
        if env_auth in (*VALID_AUTH_MODES, auth_token.VISITOR_AUTH):
            fallback = env_auth
    return _AgentAudit(default_cli, listed, allowed, policies, fallback)


_AGENT_APP_LABELS = {auth_token.APP_CLAUDE: "Claude Code", auth_token.APP_CODEX: "Codex"}


def _agent_app_installed(provider: str) -> bool:
    """Whether *provider*'s CLI is on this host (indirection keeps both
    detectors monkeypatchable as module globals)."""
    if provider == auth_token.APP_CLAUDE:
        return host_environment.inspect_agent_installation("claude").installed
    return host_environment.inspect_agent_installation("codex").installed


def _provider_not_installed_reason(provider: str, *, is_default: bool = True) -> str:
    """Explain an unchecked auth audit: the selected provider is absent here."""
    if is_default:
        return f"the configured [agent] default ({provider}) is not installed on this host"
    return f"the allowed Agent CLI ({provider}) is not installed on this host"


def _missing_pinned_credential_message(provider: str, policy: str, missing_fix: str) -> str:
    if policy == "subscription":
        return f"{provider}: not signed in inside the Sandbox; {missing_fix}"
    return (
        f"{provider}: no usable credential under auth = '{policy}'; provide the pinned credential"
    )


def _missing_cli_credential_message(provider: str, label: str, policy: str) -> str:
    hint = (
        f"[agent] auth = '{policy}' pins the billing mode — provide that credential "
        "or change the knob"
        if not auth_token.defers_to_cli(policy)
        else "run its login or export an API key"
    )
    return (
        f"{label} detected but no usable credential under auth = '{policy}' "
        f"(login file: {auth_token.subscription_creds_path(provider)}) — {hint}"
    )


def _check_agent_auth_token(
    provider: str,
    _pass: Check,
    _warn: Warn,
    _skip: Check,
    policy: str = "subscription",
    *,
    _fail: Fail | None = None,
    plan: auth_token.CredentialPlan | None = None,
    missing_fix: str = "",
    is_default: bool = True,
    missing_fails: bool = False,
) -> None:
    """ADR 0018: verify the agent's credential where it actually lives (not assumed)."""
    _warn = warning_sink(_warn, "agent.credential-missing", subject=provider)
    plan = plan or auth_token.credential_plan(provider, policy)
    if not auth_token.defers_to_cli(policy) and plan.selected is None:
        message = _missing_pinned_credential_message(provider, policy, missing_fix)
        if _fail:
            _fail(message, missing_fix)
        else:
            _warn(message, missing_fix)
        return
    if not _agent_app_installed(provider):
        reason = _provider_not_installed_reason(provider, is_default=is_default)
        _skip(f"agent auth token check skipped - {reason}")
        return
    label = _AGENT_APP_LABELS[provider]
    effective = plan.selected
    if effective is None:
        message = _missing_cli_credential_message(provider, label, policy)
        if missing_fails and _fail:
            _fail(message, missing_fix)
        else:
            _warn(message, missing_fix)
        return
    line = f"{label} auth: {effective.source}"
    if effective.overridden:
        line += " — outranks " + ", ".join(effective.overridden)
    _pass(line)
