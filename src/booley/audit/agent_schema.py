"""Typed audits for agent selection and model configuration."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from booley.audit.diagnostic_results import DiagnosticReport, Findings
from booley.config.agent import (
    BackendConfigError,
    DeclaredAgent,
    parse_agent_section,
    retired_cli_keys,
    settings_from_data,
)
from booley.config.gateway import GatewayConfigError
from booley.core.boundary import as_dict


def audit_agent_table(data: Mapping[str, Any], *, init: str = "booley init") -> DiagnosticReport:
    """Audit ``[agent]``: the authentication selection and the retired CLI keys.

    *init* is the init command the caller's checkout needs.
    """
    raw_agent = data.get("agent")
    if raw_agent is None:
        return DiagnosticReport()
    agent = as_dict(raw_agent)
    if agent is None:
        return DiagnosticReport.failure(
            "booley.toml [agent] must be a table", "rewrite [agent] as a TOML table"
        )
    retired = sorted(set(agent) & {"primary", "primary_auth", "secondary", "secondary_auth"})
    if retired:
        return DiagnosticReport.failure(
            f"booley.toml [agent] uses retired key(s): {', '.join(retired)}",
            "use only [agent] auth",
        )
    parsed = _parsed_agent(agent, data, init)
    if isinstance(parsed, DiagnosticReport):
        return parsed
    declared, ignored = parsed
    findings = Findings()
    if ignored:
        keys = ", ".join(ignored)
        findings.warn(
            f"booley.toml uses retired [agent] {keys}, which Booley ignores: every "
            "Sandbox offers both Agent CLIs",
            f"delete [agent] {keys}",
            check_id="config.ignored-key",
            subject="agent",
        )
    if declared.auth is not None:
        findings.pass_(f"booley.toml [agent] auth: {declared.auth}")
    return findings.report()


def _parsed_agent(
    agent: dict[str, Any], data: Mapping[str, Any], init: str
) -> tuple[DeclaredAgent, tuple[str, ...]] | DiagnosticReport:
    """``[agent]`` and its ignored retired CLI keys, or the failed audit that refuses it."""
    fix = (
        'set [agent] auth to "subscription" or "api_key", alone or per CLI in '
        f"[agent.auth], or re-run {init}"
    )
    try:
        declared = parse_agent_section(agent, keep_retired_auth=True)
    except BackendConfigError as exc:
        return DiagnosticReport.failure(str(exc), fix)
    try:
        ignored = retired_cli_keys(data)
    except BackendConfigError as exc:
        return DiagnosticReport.failure(
            str(exc), "add the [models] lines above and delete the keys"
        )
    try:
        settings_from_data(
            {k: v for k, v in data.items() if k != "models"}, lazy=False, keep_retired_auth=True
        )
    except GatewayConfigError:
        pass  # the credential-policy check reports the bad gateway variable
    except BackendConfigError as exc:
        return DiagnosticReport.failure(str(exc), fix)
    return declared, ignored


def audit_models_table(data: Mapping[str, Any]) -> DiagnosticReport:
    """Audit the per-Specialist model pins and Codex reasoning effort."""
    raw_models = data.get("models")
    if raw_models is None:
        return DiagnosticReport()
    if as_dict(raw_models) is None:
        return DiagnosticReport.failure(
            "booley.toml [models] must be a table", "rewrite [models] as a TOML table"
        )
    try:
        settings = settings_from_data(data, lazy=False, keep_retired_auth=True)
    except GatewayConfigError:
        return DiagnosticReport()  # the credential-policy check reports the bad gateway variable
    except BackendConfigError as exc:
        if "agent" in data and _agent_section_fails(data):
            return DiagnosticReport()  # the [agent] audit reports it
        fix = exc.fix or "pin each Specialist with a claude-* or gpt-* model ID"
        return DiagnosticReport.failure(str(exc), fix)
    findings = Findings()
    if settings.specialist_models:
        pins = ", ".join(
            f"{name}={model if isinstance(model, str) else '[' + ', '.join(model) + ']'}"
            for name, model in sorted(settings.specialist_models.items())
        )
        findings.pass_(f"booley.toml [models] pins: {pins}")
    if settings.codex_effort is not None:
        findings.pass_(f"booley.toml [models] codex_effort: {settings.codex_effort}")
    return findings.report()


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
