"""Typed audits for agent selection and model configuration."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from booley.audit.config_common import (
    ConfigFinding,
    ConfigTableAudit,
    fail_finding,
    failure,
    pass_finding,
    warn_finding,
)
from booley.config.agent import (
    RETIRED_MODEL_KEYS,
    SPECIALISTS,
    BackendConfigError,
    DeclaredAgent,
    parse_agent_section,
    retired_cli_keys,
    settings_from_data,
    unknown_models_key_message,
)
from booley.config.gateway import GatewayConfigError
from booley.core.boundary import as_dict


def audit_agent_table(data: Mapping[str, Any], *, init: str = "booley init") -> ConfigTableAudit:
    """Audit ``[agent]``: the authentication selection and the retired CLI keys.

    *init* is the init command the caller's checkout needs.
    """
    raw_agent = data.get("agent")
    if raw_agent is None:
        return ConfigTableAudit()
    agent = as_dict(raw_agent)
    if agent is None:
        return failure("booley.toml [agent] must be a table", "rewrite [agent] as a TOML table")
    retired = sorted(set(agent) & {"primary", "primary_auth", "secondary", "secondary_auth"})
    if retired:
        return failure(
            f"booley.toml [agent] uses retired key(s): {', '.join(retired)}",
            "use only [agent] auth",
        )
    parsed = _parsed_agent(agent, data, init)
    if isinstance(parsed, ConfigTableAudit):
        return parsed
    declared, ignored = parsed
    findings: list[ConfigFinding] = []
    if ignored:
        keys = ", ".join(ignored)
        findings.append(
            warn_finding(
                f"booley.toml uses retired [agent] {keys}, which Booley ignores: every "
                "Sandbox offers both Agent CLIs",
                "config.ignored-key",
                subject="agent",
                fix=f"delete [agent] {keys}",
            )
        )
    if declared.auth is not None:
        findings.append(pass_finding(f"booley.toml [agent] auth: {declared.auth}"))
    return ConfigTableAudit(tuple(findings))


def _parsed_agent(
    agent: dict[str, Any], data: Mapping[str, Any], init: str
) -> tuple[DeclaredAgent, tuple[str, ...]] | ConfigTableAudit:
    """``[agent]`` and its ignored retired CLI keys, or the failed audit that refuses it."""
    fix = (
        'set [agent] auth to "subscription" or "api_key", alone or per CLI in '
        f"[agent.auth], or re-run {init}"
    )
    try:
        declared = parse_agent_section(agent, keep_retired_auth=True)
    except BackendConfigError as exc:
        return failure(str(exc), fix)
    try:
        ignored = retired_cli_keys(data)
    except BackendConfigError as exc:
        return failure(str(exc), "add the [models] lines above and delete the keys")
    try:
        settings_from_data(
            {k: v for k, v in data.items() if k != "models"}, lazy=False, keep_retired_auth=True
        )
    except GatewayConfigError:
        pass  # the credential-policy check reports the bad gateway variable
    except BackendConfigError as exc:
        return failure(str(exc), fix)
    return declared, ignored


def _models_table_problem(models: dict[str, Any] | None) -> ConfigTableAudit | None:
    """Fail a ``[models]`` that is not a table or names a key that is not a Specialist."""
    if models is None:
        return failure("booley.toml [models] must be a table", "rewrite [models] as a TOML table")
    if unknown := sorted(set(models) - SPECIALISTS - RETIRED_MODEL_KEYS):
        valid = ", ".join(sorted(SPECIALISTS))
        keys = ", ".join(f"[models] {key}" for key in unknown)
        return failure(
            unknown_models_key_message(unknown[0]), f"delete {keys}; valid keys are {valid}"
        )
    return None


def audit_models_table(data: Mapping[str, Any]) -> ConfigTableAudit:
    """Audit the per-Specialist model pins."""
    raw_models = data.get("models")
    if raw_models is None:
        return ConfigTableAudit()
    models = as_dict(raw_models)
    if (problem := _models_table_problem(models)) is not None:
        return problem
    try:
        settings = settings_from_data(data, lazy=False, keep_retired_auth=True)
    except GatewayConfigError:
        return ConfigTableAudit()  # the credential-policy check reports the bad gateway variable
    except BackendConfigError as exc:
        if "agent" in data and _agent_section_fails(data):
            return ConfigTableAudit()  # the [agent] audit reports it
        return ConfigTableAudit(
            (fail_finding(str(exc), "pin each Specialist with a claude-* or gpt-* model ID"),)
        )
    findings: list[ConfigFinding] = []
    if settings.specialist_models:
        pins = ", ".join(
            f"{name}={model if isinstance(model, str) else '[' + ', '.join(model) + ']'}"
            for name, model in sorted(settings.specialist_models.items())
        )
        findings.append(pass_finding(f"booley.toml [models] pins: {pins}"))
    return ConfigTableAudit(tuple(findings))


def _agent_section_fails(data: Mapping[str, Any]) -> bool:
    """Whether ``[agent]`` is invalid even without ``[models]``."""
    try:
        settings_from_data(
            {k: v for k, v in data.items() if k != "models"}, lazy=False, keep_retired_auth=True
        )
    except BackendConfigError:
        return True
    except GatewayConfigError:
        return False
    return False
