"""Agent CLI credential checks shared by ``booley doctor`` and ``booley host doctor``.

Grades each Agent CLI the Sandbox offers, and each CLI a ``[models]`` string pins:
the recorded ``[agent] auth``, the gateway model and effort pin variables and the
credential the policy needs. Inside the Sandbox an unusable CLI fails when no offered
CLI is usable or a ``[models]`` string runs on it, and is a note otherwise (ADR 0110).
Outside it a subscription sign-in is deferred to the Sandbox; ``booley host doctor``
also checks the host's gateway hand-off and the stored credential's permissions.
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
from booley.core.sandbox_detection import inside_session_runtime
from booley.harness import doctor_shared, host_doctor
from booley.harness.doctor_shared import Check, Reporter, warning_sink
from booley.harness.setup.readiness import ProjectAudit
from booley.runtime import auth_token, runtime_context
from booley.runtime.gateway_token import GatewayTokenCommandError, run_token_command

if TYPE_CHECKING:
    from booley.config.agent import DeclaredAgent
    from booley.config.agent_app import AgentAppChoice


# Shown wherever a Claude session cannot grade the gateway it was deliberately kept from.
HIDDEN_GATEWAY_NOTE = (
    "Codex gateway settings are hidden from Claude sessions; "
    "run `booley doctor` in a Booley UI thread's terminal to check them "
    "(from a host shell: `booley session enter -- booley doctor`)"
)


def gateway_hidden_here() -> bool:
    """Whether this process is a Claude session with the gateway settings scrubbed."""
    return os.environ.get(HIDDEN_GATEWAY_ENV) == "1"


@dataclass(frozen=True)
class _Missing:
    """A CLI without a usable credential; :func:`_report_missing` decides its severity."""

    cli: str
    message: str
    fix: str


@dataclass(frozen=True)
class _Ungraded:
    """A CLI whose credential Doctor cannot judge here, so it does not count as usable."""

    cli: str


_NO_CLI_FIX = (
    "set BOOLEY_AGENT_APP to claude or codex in the Sandbox spec; for a Booley-issued "
    "Sandbox, run `booley session refresh` on the host"
)


def run_agent_credential_checks(
    project: ProjectAudit,
    reporter: Reporter,
    *,
    checkout: Path | None = None,
    checkout_project: ProjectAudit | None = None,
    host: bool = False,
) -> None:
    """Run credential checks when the invocation profile includes agents.

    *host* is ``booley host doctor``'s run, which adds the host-only checks.
    """
    if not reporter.agent_check_enabled("agent credential checks"):
        return
    reported, auto_choice = _report_agent_app_choice(reporter)
    if not reported:
        return
    audit = _agent_audit(project)
    _check_auth_recorded(project, audit.graded, reporter, checkout=checkout)
    _check_issued_policy_drift(project, audit.graded, reporter, checkout_project=checkout_project)
    if host:
        reporter.diagnostics(host_doctor.inspect_host_gateway_handoff())
    # Gateway model pins apply to Codex only where the Sandbox offers it:
    # judge them under Codex's policy then.
    codex = auth_token.APP_CODEX
    pin_cli = codex if codex in audit.offered else auth_token.APP_CLAUDE
    _check_gateway_model_pin(audit.policy(pin_cli), pin_cli, reporter)
    from booley.config.agent import NO_AGENT_CLI_OFFERED

    inside = inside_session_runtime()
    if inside and not audit.offered:
        reporter.fail_(NO_AGENT_CLI_OFFERED, _NO_CLI_FIX, check_id="agent.credential-missing")
    not_usable = [
        found
        for cli in audit.graded
        if (
            found := _check_cli_credentials(
                project,
                cli,
                reporter,
                auto_choice=auto_choice,
                auth_policy=audit.policy(cli),
                host=host,
                inside=inside,
            )
        )
    ]
    _report_missing(audit, not_usable, reporter, inside=inside)


def _report_missing(
    audit: _AgentAudit, not_usable: list[_Missing | _Ungraded], reporter: Reporter, *, inside: bool
) -> None:
    """Report each CLI without a usable credential: a FAIL, a NOTE or a WARN (ADR 0110).

    A FAIL when a ``[models]`` string runs on the CLI (the message names the entries),
    or, inside the Sandbox, when it is offered and no offered CLI is usable: unpinned
    Specialists launch only on an offered CLI. Otherwise a NOTE when another offered CLI
    is usable, and a WARN when Doctor cannot tell.
    """
    missing = [found for found in not_usable if isinstance(found, _Missing)]
    unusable = {found.cli for found in missing}
    none_usable = inside and all(cli in unusable for cli in audit.offered)
    excluded = {found.cli for found in not_usable}
    usable = next((cli for cli in audit.offered if cli not in excluded), None)
    for found in missing:
        keys = audit.pins.get(found.cli, ())
        message = found.message
        if keys:
            message += f"; [models] {', '.join(keys)} runs on it"
        if keys or (none_usable and found.cli in audit.offered):
            reporter.fail_(
                message, found.fix, check_id="agent.credential-missing", subject=found.cli
            )
        elif usable is not None:
            labels = auth_token.AGENT_CLI_LABELS
            reporter.note_(
                f"{labels[found.cli]} is optional while {labels[usable]} is usable: {message}",
                found.fix,
            )
        else:
            reporter.warn_(
                warning("agent.credential-missing", message, subject=found.cli), found.fix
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
    """FAIL each graded CLI whose ``[agent] auth`` is ``auto``, a stray ``visitor``, or
    missing in a Sandbox set up by hand, and each ``[agent.auth]`` entry that is ``auto``
    or a stray ``visitor`` for a CLI Doctor does not grade.

    ``visitor`` runs only where ``visitor_mode_honoured`` holds, and only there does a
    missing ``auth`` differ from ``subscription`` (ADR 0094), so only there must the
    Project record its billing choice. A launch refuses the whole table over one retired
    entry, so an entry for an ungraded CLI is checked too. The finding names the value
    ``booley init`` would record.
    """
    from booley.config.agent import AGENT_CLIS, RETIRED_AUTH, visitor_mode_honoured
    from booley.harness import init_cmd

    declared = doctor_shared.declared_agent(project)
    hand_written = visitor_mode_honoured()
    auth = declared.auth if declared else None
    tabled = () if auth is None or isinstance(auth, str) else tuple(auth)
    for cli in (*clis, *(cli for cli in AGENT_CLIS if cli in tabled and cli not in clis)):
        recorded = _recorded_auth(declared, cli)
        if recorded not in (None, RETIRED_AUTH, auth_token.VISITOR_AUTH):
            continue
        if recorded is None and not hand_written:
            continue
        if recorded == auth_token.VISITOR_AUTH and hand_written:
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


def _declared_agent_for_drift(project: ProjectAudit | None) -> DeclaredAgent | None:
    """The project's ``[agent]`` declaration for drift checks; absent ``[agent]`` is default."""
    from booley.config.agent import DeclaredAgent

    if project is None:
        return None
    if project.booley_toml.get("agent") is None:
        return DeclaredAgent()
    return doctor_shared.declared_agent(project)


def _check_issued_policy_drift(
    project: ProjectAudit | None,
    clis: tuple[str, ...],
    reporter: Reporter,
    *,
    checkout_project: ProjectAudit | None = None,
) -> None:
    """WARN when ``booley.toml`` ``[agent.auth]`` differs from the issued Sandbox record."""
    from booley.config.agent import DeclaredAgent

    main_declared_agent = _declared_agent_for_drift(project)
    main_drifts = (
        main_declared_agent.issued_policy_drifts(clis=clis) if main_declared_agent else ()
    )
    wt_declared_agent = (
        _declared_agent_for_drift(checkout_project)
        if checkout_project is not None and project is not None
        else None
    )
    wt_drifts = wt_declared_agent.issued_policy_drifts(clis=clis) if wt_declared_agent else ()
    entries = (
        DeclaredAgent.merge_linked_worktree_drifts(
            main_drifts, wt_drifts, main_checkout=project.project_root
        )
        if checkout_project is not None and project is not None
        else tuple((drift, None) for drift in main_drifts)
    )
    for drift, main_checkout in entries:
        reporter.warn_(
            warning(
                "agent.credential-policy",
                drift.message(linked_worktree=main_checkout is not None),
                subject=drift.cli,
            ),
            drift.fix_for(main_checkout=main_checkout),
        )


def _check_gateway_cli(
    cli: str, reporter: Reporter, *, auto_choice: AgentAppChoice | None
) -> _Missing | None:
    """Grade Codex on the gateway; a Claude session that hides it trusts the record.

    Only an issued record putting Codex on the gateway hides the settings, so the
    record vouches that Codex is usable there (ADR 0110).
    """
    if gateway_hidden_here():
        reporter.note_(HIDDEN_GATEWAY_NOTE)
        return None
    return _check_gateway_auth(cli, reporter, chosen_by_auto=auto_choice is not None)


def _check_cli_credentials(
    project: ProjectAudit | None,
    cli: str,
    reporter: Reporter,
    *,
    auto_choice: AgentAppChoice | None,
    auth_policy: str,
    host: bool,
    inside: bool,
) -> _Missing | _Ungraded | None:
    """Audit one graded Agent CLI's credential and policy; ``None`` when it is usable.

    Outside the Sandbox a ``subscription`` sign-in is left to the Sandbox's Doctor, and a
    host login does not show that a CLI recorded on the gateway works in the Sandbox.
    """
    if auth_policy == GATEWAY_AUTH:
        return _check_gateway_cli(cli, reporter, auto_choice=auto_choice)
    recorded = _recorded_auth(doctor_shared.declared_agent(project), cli)
    if auth_policy == "subscription" and recorded != GATEWAY_AUTH and not inside:
        reporter.diagnostics(host_doctor.inspect_host_subscription_note(cli))
        return _Ungraded(cli)
    try:
        plan = auth_token.credential_plan(cli, auth_policy)
    except ValueError as exc:
        reporter.fail_(str(exc), check_id="agent.credential-policy", subject=cli)
        return _Ungraded(cli)
    missing = _check_agent_auth_token(
        cli,
        reporter.pass_,
        reporter.skip_,
        policy=auth_policy,
        plan=plan,
        missing_fix=auth_token.missing_credential_fix(cli, auth_policy),
    )
    if host:
        _check_stored_credential_permissions(cli, auth_policy, reporter)
    if missing is None and recorded == GATEWAY_AUTH and not inside:
        return _Ungraded(cli)
    return missing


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
        f"{auth_token.AGENT_CLI_LABELS[cli]}: stored credential is readable by others: {path}",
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
        labels = [auth_token.AGENT_CLI_LABELS[cli] for cli in choice.clis]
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


def _check_gateway_auth(
    provider: str, reporter: Reporter, *, chosen_by_auto: bool
) -> _Missing | None:
    """Grade Codex's gateway policy: it needs the gateway URL and a working token.

    Only Codex reaches it: no resolved policy puts Claude on the gateway. *chosen_by_auto*
    means ``BOOLEY_AGENT_APP=auto`` picked the gateway because it found no Claude or
    Codex login, so the fix also offers signing in instead.
    """
    try:
        settings = gateway_settings_from_env()
    except GatewayConfigError as exc:
        return _Missing(provider, str(exc), "")
    if settings.token_command:
        # A fresh check, not the cache: Doctor reports whether the command works now.
        try:
            run_token_command(settings.token_command)
        except GatewayTokenCommandError as exc:
            fix = "get the gateway token its command reads"
            if chosen_by_auto:
                fix += (
                    ", or sign in to Claude Code or Codex and run "
                    "`python -m booley.harness.incontainer_register`"
                )
            return _Missing(provider, str(exc), fix)
    reporter.pass_(f"Codex auth: the gateway at {settings.url} ({settings.token_source})")
    return None


def _recorded_auth(declared: DeclaredAgent | None, cli: str) -> str | None:
    """The auth policy booley.toml records for *cli*, ``None`` when it records none."""
    auth = declared.auth if declared else None
    return auth if isinstance(auth, str) else (auth or {}).get(cli)


@dataclass(frozen=True)
class _AgentAudit:
    """The Agent CLIs Doctor grades and the policy each one runs under."""

    offered: tuple[str, ...]  # the CLIs the Sandbox offers (every CLI on the host)
    pins: dict[str, tuple[str, ...]]  # CLI -> the [models] keys whose string runs on it
    policies: dict[str, str]  # CLI -> the resolver's policy
    fallback: str  # the policy of a CLI the resolver gave none

    @property
    def graded(self) -> tuple[str, ...]:
        """The offered CLIs, then each pinned CLI the Sandbox does not offer."""
        return (*self.offered, *(cli for cli in self.pins if cli not in self.offered))

    def policy(self, cli: str) -> str:
        """*cli*'s policy; a retired ``auto`` audits as the fallback."""
        from booley.config.agent import RETIRED_AUTH

        policy = self.policies.get(cli, self.fallback)
        return self.fallback if policy == RETIRED_AUTH else policy


def _resolved_policies(project: ProjectAudit | None) -> dict[str, str]:
    """Each Agent CLI's policy as the runtime resolves it; falls back to issued/default policies when ``[agent]`` is refused.

    The config audit FAILs a refused table.
    """
    from booley.config.agent import BackendConfigError, resolve_cli_policies

    if project is None:
        return {}
    agent: dict[str, Any] = as_dict(project.booley_toml.get("agent"), default={}) or {}
    try:
        return resolve_cli_policies({"agent": agent}, lazy=False, keep_retired_auth=True)
    except BackendConfigError:
        return resolve_cli_policies({}, lazy=False)


def _models_pins(project: ProjectAudit | None) -> dict[str, tuple[str, ...]]:
    """Each Agent CLI a ``[models]`` string runs on, with its keys; read fail-soft.

    A ``[models]`` list pins no CLI: its launch skips an entry it cannot run, and
    ``booley doctor --deep`` grades it (ADR 0084).
    """
    from booley.config.agent import AGENT_CLIS, SPECIALISTS, cli_for_model

    models = as_dict(project.booley_toml.get("models")) if project is not None else None
    keys: dict[str, list[str]] = {}
    for key, value in (models or {}).items():
        if key in SPECIALISTS and isinstance(value, str) and (cli := cli_for_model(value.strip())):
            keys.setdefault(cli, []).append(str(key))
    return {cli: tuple(keys[cli]) for cli in AGENT_CLIS if cli in keys}


def _agent_audit(project: ProjectAudit | None) -> _AgentAudit:
    """The CLIs and policies Doctor grades: those the Sandbox offers (under ``auto``, the
    start's choice), then each CLI a ``[models]`` string pins.

    Without a Project the ambient ``BOOLEY_PRIMARY_AUTH`` hand-off is the policy.
    """
    from booley.config.agent import (
        DEFAULT_AUTH,
        VALID_AUTH_MODES,
        env_auth_handoff,
        offered_agent_clis,
    )

    fallback = DEFAULT_AUTH
    if project is None:
        env_auth = env_auth_handoff() or ""
        if env_auth in (*VALID_AUTH_MODES, auth_token.VISITOR_AUTH):
            fallback = env_auth
    return _AgentAudit(
        offered_agent_clis(), _models_pins(project), _resolved_policies(project), fallback
    )


def _agent_app_installed(provider: str) -> bool:
    """Whether *provider*'s CLI is on this host (indirection keeps both
    detectors monkeypatchable as module globals)."""
    if provider == auth_token.APP_CLAUDE:
        return host_environment.inspect_agent_installation("claude").installed
    return host_environment.inspect_agent_installation("codex").installed


def _provider_not_installed_reason(provider: str) -> str:
    """Explain an unchecked auth audit: the selected provider is absent here."""
    return f"the Agent CLI ({provider}) is not installed here"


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
    _skip: Check,
    policy: str = "subscription",
    *,
    plan: auth_token.CredentialPlan | None = None,
    missing_fix: str = "",
) -> _Missing | None:
    """Verify the agent's credential where it actually lives (not assumed).

    Usable is the launch's rule (``auth_token.credential_usable``); an unusable CLI is
    returned, whether or not it is installed here.
    """
    label = auth_token.AGENT_CLI_LABELS[provider]
    if not auth_token.credential_usable(provider, policy):
        if auth_token.defers_to_cli(policy):
            message = _missing_cli_credential_message(provider, label, policy)
        else:
            message = _missing_pinned_credential_message(provider, policy, missing_fix)
        return _Missing(provider, message, missing_fix)
    if not _agent_app_installed(provider):
        _skip(f"agent auth token check skipped - {_provider_not_installed_reason(provider)}")
        return None
    effective = (plan or auth_token.credential_plan(provider, policy)).selected
    if effective is None:
        _pass(f"{label} auth: {auth_token.usable_bearer(provider, policy)}")
        return None
    line = f"{label} auth: {effective.source}"
    if effective.overridden:
        line += " — outranks " + ", ".join(effective.overridden)
    _pass(line)
    return None
