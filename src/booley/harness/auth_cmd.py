"""``booley auth`` — store the agent's rotation-free credential.

Wraps the dance (mint the credential → export it → re-seed the devcontainer
spec) into one command, and fixes the part of that dance that was quietly broken:
exporting a value in a shell does NOT make it visible to VS Code's "Reopen in
Container", because the Dev Containers CLI resolves ``${localEnv:...}`` against
VS Code's own process environment, not your terminal's. Storing the credential
where Booley can find it (see :mod:`auth_token`) makes every path work with no
export at all: Booley-driven runs inject it themselves, and the re-seeded spec
mounts it read-only for ``incontainer_register`` to apply on every container
start — which is how it reaches VS Code sessions too.

Why it matters: the credential both apps ship with by default REFRESHES, and
refreshing rotates it — so a long headless run can be killed stone dead by an
unrelated agent session on the host revoking the container's copy. The
rotation-free alternative differs per app:

* **Claude** — ``claude setup-token`` mints a one-year token. Booley runs it.
* **Codex** — there is no ``setup-token`` equivalent; ``codex login`` writes the
  *refreshing* credential we are trying not to depend on. Codex's only
  rotation-free credential is an API key, which must be pasted in — and which
  bills per token instead of against a subscription. That is a real trade-off, so
  the command states it rather than quietly swapping your billing.
"""

from __future__ import annotations

import argparse
import contextlib
import getpass
import os
import shutil
import subprocess
import sys
from pathlib import Path

from booley.config.feature_flags import SANDBOX_LOGIN_FLAG, directory_features, feature_enabled
from booley.config.gateway import GATEWAY_AUTH, HIDDEN_GATEWAY_ENV, gateway_settings_from_env
from booley.harness.setup.common import banner, err, hint, info, note, ok, warn
from booley.runtime import auth_token
from booley.runtime.auth_token import APP_CLAUDE, APP_CODEX, AppCredential
from booley.runtime.sandbox_apply import UNKNOWN_SANDBOX_STEPS

# Where each app's rotation-free credential comes from, in words.
_ACQUIRE_HINT = {
    APP_CLAUDE: "Booley will run `claude setup-token` and store the one-year token.",
    APP_CODEX: (
        "Codex has no `setup-token`: paste an OpenAI API key "
        "(platform.openai.com/api-keys). Note it bills per token, not to a subscription."
    ),
}


# What each effective-credential mode means for billing and rotation, in words.
_MODE_DESC = {
    auth_token.MODE_API_KEY: "API key — rotation-free, bills per token",
    auth_token.MODE_OAUTH_TOKEN: "rotation-free, bills against the subscription",
    auth_token.MODE_SUBSCRIPTION: "refreshing subscription login",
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

    Codex's gateway is its own policy: a Claude status in a per-CLI Sandbox reports
    Claude's credential. A hand-written spec's Sandbox-wide hand-off covers every CLI,
    so a Claude status there keeps the "routes Codex only" refusal.
    """
    from booley.config.agent import sandbox_cli_policy

    return app in (None, APP_CODEX) or (bool(app) and sandbox_cli_policy(app) == GATEWAY_AUTH)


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
    from booley.core.booley_dir import resolve_authoritative_booley_dir
    from booley.runtime import runtime_context

    env = os.environ.get("BOOLEY_DIR")
    if env:
        if runtime_context.inside_session_runtime():
            candidate = Path(env)
            if candidate.is_dir():
                return candidate
        else:
            from booley.runtime import session_issuance

            try:
                return session_issuance.authorized_project_data_source(project_root)
            except (OSError, session_issuance.RuntimeSpecError):
                pass
    return resolve_authoritative_booley_dir(project_root)


def _report_status(app: str | None = None, project_root: Path | None = None) -> int:
    """Report the launching process's credentials under the Project's policies.

    In a Project every allowed Agent CLI is reported under its own policy, the default
    first; *app* narrows the report to that CLI. The exit code is nonzero only when no
    reported CLI has a usable credential.
    """
    from booley.config import agent_app
    from booley.config.agent import (
        DEFAULT_AUTH,
        VALID_AUTH_MODES,
        BackendConfigError,
        env_auth_handoff,
        project_cli_policies,
    )

    banner("Agent auth status")
    # Under BOOLEY_AGENT_APP=auto the registrar's choice names the app; it also
    # refuses (AgentAppError) outside a Sandbox.
    chosen = app or agent_app.resolved_app(None)
    booley_dir = _status_booley_dir(project_root) if project_root is not None else None
    if project_root is None or booley_dir is None or not booley_dir.is_dir():
        apps = (chosen,) if chosen else tuple(auth_token.CREDENTIALS)
        handoff = env_auth_handoff()
        fallback = (
            handoff if handoff in (*VALID_AUTH_MODES, auth_token.VISITOR_AUTH) else DEFAULT_AUTH
        )
        return 0 if _report_policy(apps, fallback, label=None) else 1
    try:
        sandbox_login = feature_enabled(SANDBOX_LOGIN_FLAG, directory_features(booley_dir))
    except OSError as exc:
        raise BackendConfigError("cannot read Project feature flags; repair booley.toml") from exc
    usable = 0
    # Only --cli filters; the auto choice only names an undeclared set.
    for cli, policy in project_cli_policies(
        project_root, booley_dir=booley_dir, cli=app, selected=chosen
    ):
        try:
            usable += _report_policy((cli,), policy, label=cli, sandbox_login=sandbox_login)
        except ValueError as exc:  # one CLI's unplannable credential must not hide the others
            err(f"{cli}: {exc}")
    return 0 if usable else 1


def _report_policy(
    apps: tuple[str, ...], policy: str, *, label: str | None, sandbox_login: bool = False
) -> int:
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
    if sandbox_login and declared_policy == "subscription":
        return _report_sandbox_login_status(apps, label=label, inside=inside)
    _policy_note(policy, label)
    return sum(_report_cli(selected, policy) for selected in apps)


def _report_sandbox_login_status(apps: tuple[str, ...], *, label: str | None, inside: bool) -> int:
    """Report ``subscription`` CLIs when the ``sandbox-login`` Feature Flag is enabled."""
    if not inside:
        prefix = f"{label}: " if label else ""
        note(
            f"{prefix}auth policy 'subscription'; sign-in is checked inside the Sandbox — "
            "run `booley auth --status` in a T3 Code thread's terminal to check it "
            "(from a host shell: `booley session enter -- booley auth --status`)"
        )
        return len(apps)
    _policy_note("subscription", label)
    return sum(_report_sandbox_login_cli(selected) for selected in apps)


def _report_sandbox_login_cli(selected: str) -> int:
    """Report one CLI's in-Sandbox subscription state; 1 when signed in."""
    plan = auth_token.credential_plan(selected, "subscription", sandbox_login=True)
    effective = plan.selected
    if effective is None:
        fix = auth_token.missing_credential_fix(selected, "subscription", sandbox_login=True)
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
    for message in auth_token.credential_warnings(plan):
        warn(message)
    effective = plan.selected
    if effective is None:
        warn(
            f"{selected}: no credential found under auth = '{policy}' — agents cannot authenticate"
        )
        if auth_token.defers_to_cli(policy):
            hint(f"run the app's login, export an API key, or booley auth --cli {selected}")
        return 0
    line = f"{selected}: agents run on {effective.source} ({_MODE_DESC[effective.mode]})"
    if effective.rotation_free:
        ok(line)
    else:
        warn(line)
        hint("a host-side login can revoke a running container's copy mid-run")
        if auth_token.defers_to_cli(policy):
            hint(f"booley auth --cli {selected}")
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


def _mint_claude_token(credential: AppCredential, project_root: Path | None) -> str | None:
    """Run ``claude setup-token`` and collect the token it prints."""
    assert credential.mint_cmd is not None
    command = list(credential.mint_cmd)
    in_project = project_root is not None
    if not in_project and shutil.which(command[0]) is None:
        err(
            f"{command[0]} CLI not found on PATH — run this from an initialized Booley "
            "Project to use its Sandbox, or install the CLI on the host"
        )
        return None

    location = " in the Project's Sandbox" if in_project else ""
    info(f"Running `{' '.join(command)}`{location} — authorize in the browser when prompted.")
    print()
    # stdio is inherited on purpose: the flow prints a URL, waits, then prints the
    # token. Capturing stdout would hide the URL and leave the user staring at a
    # frozen terminal.
    if in_project:
        from booley.runtime import session_runtime

        returncode = session_runtime.run_project_command(
            project_root, command, tty=sys.stdin.isatty() and sys.stdout.isatty()
        )
    else:
        returncode = subprocess.run(credential.mint_cmd, check=False).returncode
    print()
    if returncode != 0:
        err(f"`{' '.join(command)}` failed (exit {returncode})")
        return None
    info("Paste the token printed above (input is hidden):")
    return _prompt_secret()


def _prompt_secret() -> str | None:
    try:
        value = getpass.getpass("  credential: ").strip()
    except (EOFError, KeyboardInterrupt):
        print()
        err("aborted — nothing stored")
        return None
    return value or None


def _read_token_from_stdin(credential: AppCredential) -> str | None:
    """Read a credential piped in, e.g. ``claude setup-token | booley auth --token-stdin``."""
    data = sys.stdin.read()
    # A piped mint command prints chatter around the value; take the shaped line.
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
    """Drop *app*'s stored credential, falling back to the refreshing one."""
    banner("Agent auth")
    if auth_token.clear_stored_token(app):
        ok(f"removed {auth_token.token_path(app)}")
        info(f"{app} falls back to its refreshing subscription credential")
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


def _acquire(credential: AppCredential, from_stdin: bool, project_root: Path | None) -> str | None:
    """Get the credential: piped in, minted, or pasted."""
    if from_stdin:
        token = _read_token_from_stdin(credential)
        if token is None:
            err("could not find a credential on stdin")
        return token
    if credential.mint_cmd is not None:
        return _mint_claude_token(credential, project_root)
    # No mint command (Codex): the user supplies the key.
    info(_ACQUIRE_HINT[credential.app])
    return _prompt_secret()


def _resolve_app(args: argparse.Namespace) -> str | None:
    """The app to act on; ``--cli`` (alias ``--app``) or the default."""
    app = getattr(args, "app", None) or APP_CLAUDE
    if app not in auth_token.CREDENTIALS:
        err(f"unknown app '{app}' — expected one of: {', '.join(auth_token.CREDENTIALS)}")
        return None
    return app


_STORED_CREDENTIAL_POLICY = {APP_CLAUDE: "subscription", APP_CODEX: "api_key"}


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
    from booley.runtime import issuance_invalidation, session_issuance, session_runtime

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
        issuance_invalidation.InvalidationError,
        session_issuance.RuntimeSpecError,
        session_runtime.SessionError,
    ) as exc:
        err(str(exc))
        return False


def run_auth(args: argparse.Namespace, project_root: Path | None) -> int:
    """Store and wire up an agent's rotation-free credential."""
    with contextlib.suppress(AttributeError, ValueError):
        sys.stdout.reconfigure(line_buffering=True)  # type: ignore[attr-defined]

    if getattr(args, "status", False):
        return _safe_report_status(getattr(args, "app", None), project_root)

    app = _resolve_app(args)
    if app is None:
        return 1
    if getattr(args, "clear", False):
        return _clear(app, project_root)

    return _run_store(args, app, project_root)


def _report_project_use(app: str, project_root: Path) -> bool:
    """Say whether the Project's auth policy uses the stored credential."""
    from booley.config.agent import project_credential_policies
    from booley.runtime.session_issuance import authorized_project_data_source

    # The source issuance reads, so a trusted BOOLEY_DIR is honored as the Sandbox spec is.
    found = project_credential_policies(
        project_root, booley_dir=authorized_project_data_source(project_root), selected=app
    )
    using = _STORED_CREDENTIAL_POLICY[app]
    if app not in found.clis:
        warn(
            f"This Project does not list {app} in [agent] clis, "
            "so its agents will not use the stored credential."
        )
        hint(
            f"to use it here: add {app} to [agent] clis, set [agent.auth] {app} = "
            f'"{using}", then run booley session refresh'
        )
        return False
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
    if project_root is None:
        info(
            "In those Projects it does not refresh, so a host-side login can no longer "
            "revoke a running agent."
        )
    else:
        info("It does not refresh, so a host-side login can no longer revoke a running agent.")
    info("Existing containers: rebuild once to add the mount; after that a restart suffices.")
    info(f"Escape hatch: an exported {credential.env_var} still overrides the stored value.")


def _run_store(args: argparse.Namespace, app: str, project_root: Path | None) -> int:
    """Admit storage, acquire a credential, and propagate its reference."""
    credential = auth_token.CREDENTIALS[app]
    banner(f"Agent auth — {app} ({credential.label})")

    if not _preflight(app, project_root):
        return 2

    from booley.runtime import session_runtime

    session_refused = False
    try:
        token = _acquire(credential, getattr(args, "token_stdin", False), project_root)
    except session_runtime.SessionError as exc:
        assert credential.mint_cmd is not None
        err(f"could not run `{' '.join(credential.mint_cmd)}` in the Sandbox: {exc}")
        token = None
        session_refused = True
    if token is None:
        return 2 if session_refused else 1

    if not token.startswith(credential.prefix):
        # Warn, don't reject: a prefix could change, and locking someone out of
        # their own credential over a cosmetic check is worse than a bad paste.
        warn(f"that does not look like a {credential.label} — storing it anyway")

    if _store_and_reseed(token, credential, project_root) is None:
        return 1

    _report_stored(credential, project_root)
    return 0
