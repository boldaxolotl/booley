"""``booley auth`` — store a Codex API key or inspect Agent CLI auth status.

Under ``subscription``, each Agent CLI signs in inside the Sandbox (ADR 0100);
``booley auth --status`` reports in-Sandbox sign-in state when run inside the
Sandbox and defers to the Sandbox when run on the host.

Under ``api_key``, Codex can use an OpenAI API key stored outside every repo
(``~/.config/booley/openai-api-key``, mode 0600) via ``booley auth --cli codex``.
Storing a Claude ``setup-token`` is removed; sign in to Claude inside the
Sandbox instead.
"""

from __future__ import annotations

import argparse
import contextlib
import getpass
import os
import sys
from pathlib import Path

from booley.config.gateway import GATEWAY_AUTH, HIDDEN_GATEWAY_ENV, gateway_settings_from_env
from booley.harness.setup.common import banner, err, hint, info, note, ok, warn
from booley.runtime import auth_token
from booley.runtime.auth_token import APP_CLAUDE, APP_CODEX, AppCredential
from booley.runtime.sandbox_apply import UNKNOWN_SANDBOX_STEPS

# Where Codex's stored API key comes from, in words.
_ACQUIRE_HINT = {
    APP_CODEX: (
        "Paste an OpenAI API key (platform.openai.com/api-keys). "
        "Note it bills per token, not to a subscription."
    )
}


# What each effective-credential mode means for billing, in words.
_MODE_DESC = {
    auth_token.MODE_API_KEY: "API key — bills per token",
    auth_token.MODE_OAUTH_TOKEN: "OAuth token — bills against the subscription",
    auth_token.MODE_SUBSCRIPTION: "subscription login",
}


def _policy_note(policy: str, cli: str | None = None) -> None:
    """State the auth policy and where its credentials come from, in words.

    A Project report names the CLI each policy belongs to.
    """
    prefix = f"{cli}: " if cli else ""
    note(
        f"{prefix}auth policy '{policy}'; "
        "credentials come from the environment this command inherited"
    )


def _report_gateway_status(app: str | None, label: str | None = None) -> int:
    """Report the env-selected gateway policy: Codex only, URL + token required."""
    app = app or APP_CODEX
    _policy_note(GATEWAY_AUTH, label)
    if app != APP_CODEX:
        err(f"{app}: auth '{GATEWAY_AUTH}' routes Codex only")
        return 1
    if os.environ.get(HIDDEN_GATEWAY_ENV) == "1":
        # A Claude session was deliberately kept from the gateway values: nothing to grade.
        note(
            "Codex gateway settings are hidden from Claude sessions; "
            "run `booley auth --status` in a T3 Code thread's terminal to check them "
            "(from a host shell: `booley session enter -- booley auth --status`)"
        )
        return 0
    settings = gateway_settings_from_env()  # GatewayConfigError names the variable
    ok(
        f"{app}: agents run on the gateway at {settings.url} "
        f"({settings.token_source}; billed by the gateway operator)"
    )
    return 0


def _gateway_covers(app: str | None) -> bool:
    """Whether the gateway hand-off in force is the status to report for *app*.

    The gateway routes Codex only: a Claude status reports Claude's credential under
    its own policy, whichever CLI the launch picks (ADR 0110).
    """
    return app in (None, APP_CODEX)


def _host_policy(policy: str, *, handoff: bool) -> str:
    """The policy to report when no gateway hand-off applies, with a note per mapping.

    ``gateway`` has no credential of its own (``_MODE_DESC`` has no entry for it), so a
    declared one reads as ``subscription``, as Doctor does outside a Sandbox.
    """
    from booley.config.agent import DEFAULT_AUTH, env_auth_handoff

    if env_auth_handoff() == GATEWAY_AUTH and not handoff:
        note(
            "BOOLEY_PRIMARY_AUTH=gateway is ignored outside a Sandbox that sets it; "
            "showing the booley.toml policy"
        )
    if policy == GATEWAY_AUTH:
        note("auth policy 'gateway' applies inside a Sandbox only; showing 'subscription'")
        return DEFAULT_AUTH
    return policy


def _status_booley_dir(project_root: Path) -> Path:
    """The Booley Directory ``booley auth --status`` reads for *project_root*."""
    from booley.core.booley_dir import BooleyPaths
    from booley.core.booley_layout import BOOLEY_DIR_NAME, validate_selection
    from booley.core.checkout_role import require_project_checkout
    from booley.runtime import runtime_context

    env = os.environ.get("BOOLEY_DIR")
    if env:
        if runtime_context.inside_session_runtime():
            candidate = Path(env)
            if candidate.is_dir():
                return candidate
        else:
            candidate = Path(env).expanduser()
            validate_selection(candidate)
            require_project_checkout(
                candidate.parent if candidate.name == BOOLEY_DIR_NAME else candidate
            )
            if candidate.is_dir():
                return candidate
    return BooleyPaths.for_authoritative_root(project_root).checkout_dir


def _status_policies_and_drifts(
    project_root: Path, booley_dir: Path, clis: tuple[str, ...]
) -> tuple[tuple[tuple[str, str], ...], dict[str, tuple[tuple[str, str], ...]]]:
    """Resolve effective per-CLI policies and ``(warning, fix)`` drift notices."""
    from booley.config.agent import BackendConfigError, effective_project_cli_policies
    from booley.core.booley_dir import BooleyPaths
    from booley.core.sandbox_detection import inside_session_runtime
    from booley.runtime import runtime_context

    resolved = effective_project_cli_policies(project_root, booley_dir=booley_dir, clis=clis)
    if not inside_session_runtime():
        return resolved.policies, {}
    main = runtime_context.linked_worktree_owner(project_root)
    if main is None:
        return resolved.policies, {d.cli: ((d.message(), d.fix_for()),) for d in resolved.drifts}
    main_booley_dir = BooleyPaths.for_authoritative_root(main).checkout_dir
    if booley_dir.resolve() != main_booley_dir.resolve():
        main_drifts = {}
        if main_booley_dir.is_dir():
            with contextlib.suppress(BackendConfigError):
                main_drifts = {
                    d.cli: d
                    for d in effective_project_cli_policies(
                        main, booley_dir=main_booley_dir, clis=clis
                    ).drifts
                }
        return resolved.policies, {
            d.cli: (
                (
                    d.message(linked_worktree=main_drifts.get(d.cli) != d),
                    d.fix_for(main_checkout=None if main_drifts.get(d.cli) == d else main),
                ),
            )
            for d in resolved.drifts
        }
    by_cli: dict[str, list[tuple[str, str]]] = {
        d.cli: [(d.message(), d.fix_for())] for d in resolved.drifts
    }
    main_declared = {d.cli: d.declared for d in resolved.drifts}
    checkout_dir = BooleyPaths.for_authoritative_root(project_root).checkout_dir
    if checkout_dir.is_dir() and checkout_dir.resolve() != booley_dir.resolve():
        with contextlib.suppress(BackendConfigError):
            wt_drifts = effective_project_cli_policies(
                project_root, booley_dir=checkout_dir, clis=clis
            ).drifts
            for drift in wt_drifts:
                if main_declared.get(drift.cli) != drift.declared:
                    by_cli.setdefault(drift.cli, []).append(
                        (drift.message(linked_worktree=True), drift.fix_for(main_checkout=main))
                    )
    return resolved.policies, {cli: tuple(items) for cli, items in by_cli.items()}


def _report_status(app: str | None = None, project_root: Path | None = None) -> int:
    """Report the launching process's credential for each Agent CLI the Sandbox offers.

    Each CLI is reported under its own policy, Claude first; on the host every Agent
    CLI is. *app* narrows the report to that CLI. The exit code is nonzero when *app*
    is not offered, or no reported CLI has a usable credential.
    """
    from booley.config import agent_app
    from booley.config.agent import NO_AGENT_CLI_OFFERED, offered_agent_clis

    banner("Agent auth status")
    # Under BOOLEY_AGENT_APP=auto the start's choice is the offered set; it refuses
    # (AgentAppError) outside a Sandbox and when the registrar recorded none.
    agent_app.auto_choice()
    clis = tuple(cli for cli in offered_agent_clis() if app in (None, cli))
    if not clis:
        label = auth_token.AGENT_CLI_LABELS.get(app or "")
        err(f"{app}: this Sandbox does not offer {label}" if label else NO_AGENT_CLI_OFFERED)
        return 1
    booley_dir = _status_booley_dir(project_root) if project_root is not None else None
    if project_root is None or booley_dir is None or not booley_dir.is_dir():
        policies = tuple((cli, _ambient_policy(cli)) for cli in clis)
        drifts: dict[str, tuple[tuple[str, str], ...]] = {}
    else:
        policies, drifts = _status_policies_and_drifts(project_root, booley_dir, clis)
    usable = 0
    for cli, policy in policies:
        try:
            usable += _report_policy((cli,), policy, label=cli)
        except ValueError as exc:  # one CLI's unplannable credential must not hide the others
            err(f"{cli}: {exc}")
        for message, fix in drifts.get(cli, ()):
            warn(message)
            hint(fix)
    return 0 if usable else 1


def _ambient_policy(cli: str) -> str:
    """*cli*'s policy outside a Project: the Sandbox's record or hand-off, else the default.

    A gateway record or hand-off reads as the default here; ``_report_policy`` still
    routes Codex through the active gateway hand-off.
    """
    from booley.config.agent import DEFAULT_AUTH, VALID_AUTH_MODES, sandbox_cli_policy

    policy = sandbox_cli_policy(cli)
    return policy if policy in (*VALID_AUTH_MODES, auth_token.VISITOR_AUTH) else DEFAULT_AUTH


def _report_policy(apps: tuple[str, ...], policy: str, *, label: str | None) -> int:
    """Report *apps* under *policy*; the number of them with a usable credential."""
    from booley.config.agent import gateway_handoff_active
    from booley.core.sandbox_detection import inside_session_runtime

    inside = inside_session_runtime()
    # A declared gateway policy is honored inside any Sandbox (hand-written specs
    # included), as the runtime and Doctor do; only outside one does it read as `subscription`.
    handoff = gateway_handoff_active() or (policy == GATEWAY_AUTH and inside)
    covered = apps[0] if len(apps) == 1 else None
    if handoff and _gateway_covers(covered):
        return int(_report_gateway_status(covered, label) == 0)
    declared_policy = policy
    policy = _host_policy(policy, handoff=handoff)
    if declared_policy == "subscription":
        return _report_subscription_status(apps, label=label, inside=inside)
    _policy_note(policy, label)
    return sum(_report_cli(selected, policy) for selected in apps)


def _report_subscription_status(apps: tuple[str, ...], *, label: str | None, inside: bool) -> int:
    """Report ``subscription`` CLIs: in-Sandbox state inside the Sandbox, deferred on the host."""
    if not inside:
        prefix = f"{label}: " if label else ""
        note(
            f"{prefix}auth policy 'subscription'; sign-in is checked inside the Sandbox — "
            "run `booley auth --status` in a T3 Code thread's terminal to check it "
            "(from a host shell: `booley session enter -- booley auth --status`)"
        )
        return len(apps)
    _policy_note("subscription", label)
    return sum(_report_subscription_cli(selected) for selected in apps)


def _report_subscription_cli(selected: str) -> int:
    """Report one CLI's in-Sandbox subscription state; 1 when signed in."""
    plan = auth_token.credential_plan(selected, "subscription")
    effective = plan.selected
    if effective is None:
        fix = auth_token.missing_credential_fix(selected, "subscription")
        err(f"{selected}: not signed in inside the Sandbox — {fix}")
        return 0
    if effective.mode == auth_token.MODE_SUBSCRIPTION:
        ok(f"{selected}: signed in inside the Sandbox ({effective.source})")
        return 1
    ok(f"{selected}: agents run on {effective.source} ({_MODE_DESC[effective.mode]})")
    for loser in effective.overridden:
        hint(f"{loser} is present but not used; the line above wins")
    return 1


def _report_cli(selected: str, policy: str) -> int:
    """Report one CLI's credential under *policy*; 1 when it has a usable one."""
    plan = auth_token.credential_plan(selected, policy)
    effective = plan.selected
    if effective is None:
        warn(
            f"{selected}: no credential found under auth = '{policy}' — agents cannot authenticate"
        )
        if auth_token.defers_to_cli(policy):
            hint(
                f"sign in inside the Sandbox, export an API key, or {auth_token.missing_credential_fix(selected, policy)}"
            )
        return 0
    ok(f"{selected}: agents run on {effective.source} ({_MODE_DESC[effective.mode]})")
    for loser in effective.overridden:
        hint(f"{loser} is present but not used; the line above wins")
    if auth_token.read_stored_token(selected) and not auth_token.stored_token_is_private(selected):
        warn(f"{selected}: stored credential is readable by others — chmod 600 it")
    _report_token_storage(plan)
    return 1


def _report_token_storage(plan: auth_token.CredentialPlan) -> None:
    credential = auth_token.credential_for_app(plan.app)
    if credential is None or credential.env_var not in plan.allowed_env:
        return
    exported = (os.environ.get(credential.env_var) or "").strip()
    stored = auth_token.read_stored_token(plan.app)
    if exported and stored and exported != stored:
        warn(f"{plan.app}: the exported value differs from the stored one; the exported one wins")


def _safe_report_status(app: str | None, project_root: Path | None) -> int:
    from booley.config.agent import BackendConfigError

    try:
        return _report_status(app, project_root)
    except (ValueError, BackendConfigError) as exc:
        err(str(exc))
        return 1


def _prompt_secret() -> str | None:
    try:
        value = getpass.getpass("  credential: ").strip()
    except (EOFError, KeyboardInterrupt):
        print()
        err("aborted — nothing stored")
        return None
    return value or None


def _read_token_from_stdin(credential: AppCredential) -> str | None:
    """Read a credential piped in on stdin."""
    data = sys.stdin.read()
    for line in data.splitlines():
        candidate = line.strip()
        if candidate and candidate.startswith(credential.prefix):
            return candidate
    lines = [ln.strip() for ln in data.splitlines() if ln.strip()]
    return lines[0] if len(lines) == 1 else None


def _reseed_spec(project_root: Path | None) -> bool:
    """Refresh only the selected initialized Project's Sandbox specification."""
    from booley.harness.init_cmd import reseed_auth_spec

    if project_root is None:
        info(
            "Projects using this stored credential pick it up once their Sandbox is "
            f"recreated: {UNKNOWN_SANDBOX_STEPS}."
        )
        return True
    return reseed_auth_spec(project_root) == 0


def _clear(app: str, project_root: Path | None) -> int:
    """Drop *app*'s stored credential."""
    banner("Agent auth")
    if auth_token.clear_stored_token(app):
        ok(f"removed {auth_token.token_path(app)}")
        # Drop the token-seed mount from the spec. Deleting the file breaks the
        # bind (docker mounts the inode), so existing containers must rebuild.
        if not _reseed_spec(project_root):
            err(
                "credential was removed, but the Project Sandbox spec could not be "
                "re-seeded; run `booley init --seed` and retry"
            )
            return 1
        info("rebuild any existing container once so it drops the stale credential")
    else:
        info(f"no stored {app} credential to remove")
    return 0


def _acquire(credential: AppCredential, from_stdin: bool) -> str | None:
    """Get the credential: piped in or pasted."""
    if from_stdin:
        token = _read_token_from_stdin(credential)
        if token is None:
            err("could not find a credential on stdin")
        return token
    info(_ACQUIRE_HINT[credential.app])
    return _prompt_secret()


def _resolve_app(args: argparse.Namespace) -> str | None:
    """The app to act on; ``--cli`` (alias ``--app``) or the default."""
    app = getattr(args, "app", None) or APP_CLAUDE
    if app not in auth_token.CREDENTIALS:
        err(f"unknown app '{app}' — expected one of: {', '.join(auth_token.CREDENTIALS)}")
        return None
    return app


def _refuse_claude_setup_token() -> int:
    """Explain that stored Claude setup-tokens were removed and how to sign in instead."""
    err("storing a Claude setup-token with `booley auth` has been removed")
    info("Sign in to Claude inside the Sandbox instead:")
    hint("1. Start the Sandbox with `booley session up` and open Booley UI")
    hint("2. Run 'Sign in to Claude' (or run `claude auth login` in a container terminal)")
    hint(
        "For API-key billing, export `ANTHROPIC_API_KEY`; to store a Codex API key, run `booley auth --cli codex`"
    )
    return 1


_STORED_CREDENTIAL_POLICY = {APP_CODEX: "api_key"}


def _store_and_reseed(
    token: str, credential: AppCredential, project_root: Path | None
) -> Path | None:
    """Store one credential and refresh the Project's Sandbox specification."""
    try:
        path = auth_token.store_token(token, credential.app)
    except (ValueError, OSError, auth_token.CredentialStoreError) as exc:
        err(str(exc))
        return None

    ok(f"stored {credential.label} at {path} (mode 0600)")
    info("kept outside every repo; Sandboxes receive it only through a read-only mount")
    if project_root is None:
        policy = _STORED_CREDENTIAL_POLICY[credential.app]
        info(f"{credential.app} Projects with auth={policy} use this stored credential.")
    if _reseed_spec(project_root):
        return path
    err(
        "credential was stored, but the Project Sandbox spec could not be re-seeded; "
        "resolve the condition reported above before retrying"
    )
    return None


def _preflight(app: str, project_root: Path | None) -> bool:
    from booley.core.booley_layout import BooleyLayoutError
    from booley.harness.init_cmd import preflight_auth_reseed
    from booley.runtime import session

    try:
        auth_token.preflight_store_token(app)
        if project_root is not None:
            preflight_auth_reseed(project_root)
        return True
    except (
        OSError,
        ValueError,
        auth_token.CredentialStoreError,
        BooleyLayoutError,
        session.InvalidationError,
        session.RuntimeSpecError,
        session.SessionError,
    ) as exc:
        err(str(exc))
        return False


def run_auth(args: argparse.Namespace, project_root: Path | None) -> int:
    """Store a Codex API key or report Agent CLI auth status."""
    with contextlib.suppress(AttributeError, ValueError):
        sys.stdout.reconfigure(line_buffering=True)  # type: ignore[attr-defined]

    if getattr(args, "status", False):
        return _safe_report_status(getattr(args, "app", None), project_root)

    app = _resolve_app(args)
    if app is None:
        return 1
    if app == APP_CLAUDE:
        return _refuse_claude_setup_token()
    if getattr(args, "clear", False):
        return _clear(app, project_root)

    return _run_store(args, app, project_root)


def _report_project_use(app: str, project_root: Path) -> bool:
    """Say whether the Project's auth policy uses the stored credential."""
    from booley.config.agent import project_credential_policies
    from booley.runtime.session import authorized_project_data_source

    # The source issuance reads, so a trusted BOOLEY_DIR is honored as the Sandbox spec is.
    found = project_credential_policies(
        project_root, booley_dir=authorized_project_data_source(project_root)
    )
    using = _STORED_CREDENTIAL_POLICY[app]
    # Every issued Sandbox offers both Agent CLIs, so only the CLI's policy decides.
    policy = found.policies[app]
    if auth_token.uses_stored_credential(app, policy):
        info(f"This Project's {app} auth policy '{policy}' uses the stored credential.")
        return True
    warn(
        f"This Project's {app} auth policy '{policy}' does not use the stored credential, "
        "so its agents will not use it."
    )
    hint(
        f'to use it here: set [agent.auth] {app} = "{using}" in booley.toml, '
        "then run booley session refresh"
    )
    return False


def _report_stored(credential: AppCredential, project_root: Path | None) -> None:
    """Tell what the stored credential now does, for this Project or any Project."""
    app = credential.app
    print()
    if project_root is not None and not _report_project_use(app, project_root):
        return
    ok(
        f"Done. {app} Projects using the stored credential pick this up automatically, "
        "no export needed:"
    )
    info(
        "start the Sandbox with `booley session up`, open the pairing link it prints "
        "and work in a T3 Code thread."
    )
    info("Existing containers: rebuild once to add the mount; after that a restart suffices.")
    info(f"Escape hatch: an exported {credential.env_var} still overrides the stored value.")


def _run_store(args: argparse.Namespace, app: str, project_root: Path | None) -> int:
    """Admit storage, acquire a credential, and propagate its reference."""
    credential = auth_token.CREDENTIALS[app]
    banner(f"Agent auth — {app} ({credential.label})")

    if not _preflight(app, project_root):
        return 2

    token = _acquire(credential, getattr(args, "token_stdin", False))
    if token is None:
        return 1

    if not token.startswith(credential.prefix):
        # Warn, don't reject: a prefix could change, and locking someone out of
        # their own credential over a cosmetic check is worse than a bad paste.
        warn(f"that does not look like a {credential.label} — storing it anyway")

    if _store_and_reseed(token, credential, project_root) is None:
        return 1

    _report_stored(credential, project_root)
    return 0
