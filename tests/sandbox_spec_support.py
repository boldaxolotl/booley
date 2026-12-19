"""Shared builder for tests that need a typed Sandbox spec without a host credential scan."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from booley.core import sandbox_layout
from booley.runtime import auth_token, sandbox_spec
from booley.runtime.incontainer_git_identity import GitIdentity, git_identity_environment

_DEFAULTS: dict[str, Any] = {
    "image": "img",
    "workspace_source": "/repo",
    "booley_dir_source": "/repo/.booley",
    "project_id": "proj",
    "project_label": "label",
    "fixed_env": git_identity_environment(GitIdentity("Dev", "dev@localhost")),
}


def build_spec(
    app: str = sandbox_spec.APP_CLAUDE,
    *,
    policy: str = "subscription",
    token: str | None = None,
    credentials: Mapping[str, str] | None = None,
    **options: Any,
) -> sandbox_spec.SandboxSpec:
    """Build the typed spec through one host-independent credential plan for *app*.

    The plan is constructed directly: ``auth_token.credential_plan`` reads the host
    environment and credential files, which would add forwarded keys and seed
    mounts a test did not ask for. A *token* source rides in only when given, and
    *credentials* are the plan's forwarded environment values. The spec carries the
    Git identity Sandbox Issuance pins unless *options* give ``fixed_env``.
    """
    plan = auth_token.CredentialPlan(
        app,
        policy,
        None,
        auth_token.allowed_credential_keys(app, policy),
        tuple(sorted((credentials or {}).items())),
        token_seed=Path(token) if token else None,
    )
    return sandbox_spec.build_sandbox_spec(
        app, cli_seeds=[sandbox_spec.CliSeeds(plan, token)], **{**_DEFAULTS, **options}
    )


def write_hand_written_devcontainer(root: Path, spec: Mapping[str, Any]) -> Path:
    """Write *spec* as the ``devcontainer.json`` a Sandbox Booley did not create ships.

    Callers pass only the keys production reads from such a file (``image`` and the
    ``remoteEnv`` records), so the fixture states the external file format itself.
    """
    path = sandbox_layout.devcontainer_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(spec, indent=2) + "\n", encoding="utf-8")
    return path
