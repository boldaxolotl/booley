"""The T3 Code policy of one Sandbox, narrowed to its Agent CLIs."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any

from booley.core.boundary import as_dict, is_str_list
from booley.core.sandbox_layout import T3_WORKTREES_DIR

# Agent CLI name to T3 Code driver name.
_CLI_DRIVERS = {"claude": "claudeAgent", "codex": "codex"}

_POST_SIGNIN = "python -m booley.harness.incontainer_t3 post-signin"

_SIGNIN_SCRIPTS: dict[str, dict[str, object]] = {
    "claude": {
        "id": "booley-signin-claude",
        "name": "Sign in to Claude",
        # T3 Code's terminals set BROWSER to open pages in its preview browser, which runs in
        # the Sandbox and cannot sign in. With a no-op, Claude prints the link to click.
        "command": f"BROWSER=true claude auth login && {_POST_SIGNIN}",
        "icon": "configure",
        "runOnWorktreeCreate": False,
    },
    "codex": {
        "id": "booley-signin-codex",
        "name": "Sign in to Codex",
        "command": f"codex login --device-auth && {_POST_SIGNIN}",
        "icon": "configure",
        "runOnWorktreeCreate": False,
    },
}


def signin_hint(*clis: str) -> str:
    """How to sign in *clis* in Booley UI: where the actions are, then their names."""
    actions = " or ".join(f"'{_SIGNIN_SCRIPTS[cli]['name']}'" for cli in clis)
    return (
        "in Booley UI, click the thread details icon at the top right, then the "
        f"arrow next to Booley Dashboard, and choose {actions}"
    )


def _lock_codex_instance(providers: dict[str, Any]) -> bool:
    """Ensure ``providers["instances"]["codex"]["locked"]`` is ``True``; return whether it changed."""
    if "instances" in providers:
        instances = as_dict(providers["instances"])
        if instances is None:
            raise ValueError("limits.providers.instances is not a JSON object")
    else:
        instances = {}
    if "codex" in instances:
        codex = as_dict(instances["codex"])
        if codex is None:
            raise ValueError("limits.providers.instances.codex is not a JSON object")
    else:
        codex = {}
    if codex.get("locked") is True:
        return False
    instances["codex"] = codex | {"locked": True}
    providers["instances"] = instances
    return True


def _lock_worktrees_directory(root: dict[str, object]) -> bool:
    """Lock ``settings.worktreesDirectory`` to the Booley Directory; return whether it changed."""
    if "settings" in root:
        settings = as_dict(root["settings"])
        if settings is None:
            raise ValueError("settings is not a JSON object")
    else:
        settings = {}
    locked = {"value": T3_WORKTREES_DIR, "locked": True}
    if settings.get("worktreesDirectory") == locked:
        return False
    root["settings"] = settings | {"worktreesDirectory": locked}
    return True


def _append_signin_scripts(
    root: dict[str, object], cli_policies: Mapping[str, str], kept_drivers: Sequence[str]
) -> bool:
    """Append T3 Code sign-in actions for ``subscription`` CLIs whose driver is allowed."""
    signin = [
        _SIGNIN_SCRIPTS[cli]
        for cli, policy in cli_policies.items()
        if policy == "subscription"
        and cli in _SIGNIN_SCRIPTS
        and _CLI_DRIVERS[cli] in kept_drivers
    ]
    if not signin:
        return False
    settings = as_dict(root.get("settings"))
    entry = as_dict(settings.get("defaultProjectScripts")) if settings is not None else None
    scripts: object = entry.get("value") if entry is not None else None
    if settings is None or entry is None or not isinstance(scripts, list):
        raise ValueError("settings.defaultProjectScripts.value is not a list in a JSON object")
    root["settings"] = settings | {"defaultProjectScripts": entry | {"value": [*scripts, *signin]}}
    return True


def narrowed_policy_with_status(
    base: bytes, cli_policies: Mapping[str, str]
) -> tuple[bytes, bool]:
    """Return ``(policy_bytes, policy_changed)`` for *base* narrowed to *cli_policies*.

    Drivers are only removed, never added. ``limits.providers.instances.codex.locked``
    is set to ``True``, ``settings.worktreesDirectory`` is locked to the Booley
    Directory's ``t3-worktrees/`` whatever *base* names, and sign-in actions are appended
    for allowed ``subscription`` CLIs. When nothing changes, *base* is returned byte for byte. Raises
    ``ValueError`` when *base* lacks the expected JSON structure.
    """
    try:
        policy: object = json.loads(base)
    except ValueError:
        policy = None
    root = as_dict(policy) or {}
    limits = as_dict(root.get("limits")) or {}  # as_dict copies: reassigned below
    providers = as_dict(limits.get("providers")) or {}
    drivers: object = providers.get("allowedDrivers")
    if not is_str_list(drivers):
        raise ValueError(
            "limits.providers.allowedDrivers is not a list of strings in a JSON object"
        )
    allowed = {_CLI_DRIVERS.get(cli) for cli in cli_policies}
    kept = [driver for driver in drivers if driver in allowed]
    drivers_changed = kept != drivers
    if drivers_changed:
        providers["allowedDrivers"] = kept
    codex_locked = _lock_codex_instance(providers)
    if drivers_changed or codex_locked:
        root["limits"] = limits | {"providers": providers}
    worktrees_locked = _lock_worktrees_directory(root)
    scripts_changed = _append_signin_scripts(root, cli_policies, kept)
    policy_changed = codex_locked or worktrees_locked or scripts_changed
    if not drivers_changed and not policy_changed:
        return base, False
    return (json.dumps(root, indent=2) + "\n").encode("utf-8"), policy_changed


def narrowed_policy(base: bytes, cli_policies: Mapping[str, str]) -> bytes:
    """Return *base* narrowed to *cli_policies*, with Codex and the worktrees directory locked.

    Sign-in actions are added for allowed ``subscription`` CLIs.

    Drivers are only removed, never added. When nothing changes, *base* is returned
    byte for byte. Raises ``ValueError`` when *base* lacks the expected JSON structure.
    """
    return narrowed_policy_with_status(base, cli_policies)[0]
