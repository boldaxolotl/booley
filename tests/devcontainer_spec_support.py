"""Shared builder for tests that need a devcontainer spec without a host credential scan."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from booley.runtime import auth_token
from booley.runtime.session import devcontainer as dc


def build_spec(
    app: str = dc.APP_NONE,
    *,
    token_source: str | None = None,
    credentials: Mapping[str, str] | None = None,
    policy: str = "subscription",
    **options: Any,
) -> dict[str, Any]:
    """Build a spec through one host-independent credential plan (``subscription`` unless *policy* says otherwise) for *app*.

    The plan is constructed directly: ``auth_token.credential_plan`` reads the host
    environment and credential files, which would add ``${localEnv:}`` keys and seed
    mounts a test did not ask for. A token source rides in only when given,
    and *credentials* are the plan's forwarded environment values.
    """
    plan = auth_token.CredentialPlan(
        app,
        policy,
        None,
        auth_token.allowed_credential_keys(app, policy),
        tuple(sorted((credentials or {}).items())),
        token_seed=Path(token_source) if token_source else None,
    )
    seeds = dc.CliSeeds(plan, token_source)
    return dc.build_devcontainer_spec(app, cli_seeds=[seeds], **options)
