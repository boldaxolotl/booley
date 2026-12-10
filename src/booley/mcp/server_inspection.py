"""Sandbox MCP server inspection: the one owner of its rules (ADR 0018).

``grade_running_mcp_server`` grades the catalog payload a running server reported
on its catalog route: payload validation, interactive log setup judged against the
Main Booley Directory, required endpoints (B-Wave, enabled Simulation/Lint/Synthesis
Flows, FPGA when the caller covers it), advisory endpoints with their explicit
opt-outs, and the verbose-only tool list.

It only resolves paths, prints nothing and never raises on a bad payload; the
caller renders the report and decides what the optional FPGA axis covers.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from booley.audit.diagnostic_results import DiagnosticReport, Findings
from booley.config.flow_enablement import flow_enabled_from_config
from booley.core.booley_layout import JOB_LOGS_DIR_NAME
from booley.core.boundary import as_dict, as_str, is_str_list
from booley.targets.flow_names import config_section

__all__ = ["RunningMcpServerGradingRequest", "grade_running_mcp_server"]

_ADVISORY_CHECK_ID = "interactive.mcp-tool-advisory-missing"
_REBUILD_FIX = "rebuild sandbox image"
_NO_CATALOG = "Sandbox MCP server did not report its MCP tool list"
_NO_CATALOG_FIX = "reopen the Sandbox so its MCP server restarts on this Booley version"
# B-Wave is unconditionally required; enabled deterministic Flows are added below.
_BASE_REQUIRED_MCP_TOOLS = frozenset({"bwave"})
# Deterministic Flows whose endpoint is required while the Flow is enabled. Doctor
# and readiness keep their own tuples: they encode different policies.
_REQUIRED_FLOW_ENDPOINTS = ("sim", "lint", "synth")
# MCP tools worth a heads-up when expected-but-absent from the MCP surface. An explicit
# ``[specialists.<name>].enabled = false`` (or ``[flows.<name>].enabled = false``) opts out.
_ADVISORY_SPECIALIST_TOOLS = frozenset({"reviewer"})
_ADVISORY_FLOW_TOOLS = frozenset({"mutation"})


@dataclass(frozen=True, slots=True)
class RunningMcpServerGradingRequest:
    """What grading a running server's catalog needs: the configuration and the log root."""

    booley_toml: Mapping[str, Any]  # parsed Project configuration
    fpga_covered: bool  # whether the caller covers the optional FPGA axis
    main_booley_dir: Path  # the Main Booley Directory, shared by linked worktrees


def grade_running_mcp_server(
    request: RunningMcpServerGradingRequest, catalog: object
) -> DiagnosticReport:
    """Grade the payload a running server reported on its catalog route, or its absence.

    The server's own log-location flag is replaced by Doctor's rule: the reported
    directory must lie under ``<Main Booley Directory>/job_logs``. The log directory
    passes only when the server reported it writable.
    """
    findings = Findings()
    payload = as_dict(catalog)
    if payload is None:
        findings.fail(_NO_CATALOG, _NO_CATALOG_FIX)
        return findings.report()
    log_checks = {
        "logs_dir_ok": _under_job_logs(payload.get("logs_dir"), request.main_booley_dir),
        "logs_dir_writable": payload.get("logs_dir_writable") is True,
    }
    _grade_payload(request.booley_toml, request.fpga_covered, payload | log_checks, findings)
    return findings.report()


def _under_job_logs(logs_dir: object, main_booley_dir: Path) -> bool:
    """Whether *logs_dir* resolves strictly under the Main Booley Directory's ``job_logs``.

    Only the Main Booley Directory is resolved before ``job_logs`` is joined, so a
    ``job_logs`` link that leads elsewhere fails.
    """
    path = as_str(logs_dir)
    if not path:
        return False
    root = main_booley_dir.resolve() / JOB_LOGS_DIR_NAME
    try:
        resolved = Path(path).resolve()
    except ValueError:  # an embedded NUL in a malformed reply
        return False
    return resolved != root and resolved.is_relative_to(root)


def _grade_payload(
    booley_toml: Mapping[str, Any], fpga_covered: bool, payload: dict[str, Any], findings: Findings
) -> None:
    raw_tools = payload.get("tools")
    raw_errors = payload.get("errors", [])
    if not is_str_list(raw_tools) or not is_str_list(raw_errors):
        findings.fail("MCP server probe returned malformed payload", _REBUILD_FIX)
        return
    # ``is_str_list`` validated both; it is a plain predicate, so state the type here.
    mcp_tools = cast("list[str]", raw_tools)
    errors = cast("list[str]", raw_errors)
    if errors:
        findings.fail(f"MCP tool discovery reported {len(errors)} error(s)", errors[0])
        return
    # Only an explicit false fails: an older image's probe made the directory, so
    # its payload (without this field) already proves it was writable.
    if payload.get("logs_dir_ok") is not True or payload.get("logs_dir_writable") is False:
        findings.fail("MCP interactive log setup failed", "check .booley mount and permissions")
        return
    missing = _required_tools(booley_toml, fpga_covered) - set(mcp_tools)
    if missing:
        findings.fail(
            f"MCP missing required endpoint(s): {', '.join(sorted(missing))}",
            "fix [flows.<name>].enabled or reinstall Booley",
        )
        return
    findings.pass_(f"MCP server exposes {len(mcp_tools)} MCP tool(s)")
    advisory_missing = _advisory_tools(booley_toml) - set(mcp_tools)
    if advisory_missing:
        findings.warn(
            "MCP missing documented interactive endpoint(s): "
            f"{', '.join(sorted(advisory_missing))}",
            check_id=_ADVISORY_CHECK_ID,
        )
    findings.detail(f"    {', '.join(mcp_tools)}")


def _required_tools(booley_toml: Mapping[str, Any], fpga_covered: bool) -> set[str]:
    required = set(_BASE_REQUIRED_MCP_TOOLS)
    for flow_name in _REQUIRED_FLOW_ENDPOINTS:
        if flow_enabled_from_config(flow_name, booley_toml):
            required.add(flow_name)
    if fpga_covered and flow_enabled_from_config("fpga", booley_toml):
        required.add("fpga")
    return required


def _advisory_tools(booley_toml: Mapping[str, Any]) -> set[str]:
    """Advisory interactive MCP tools that have not been explicitly disabled."""
    specialists_cfg = booley_toml.get("specialists", {})
    if not isinstance(specialists_cfg, dict):
        specialists_cfg = {}
    tools = {
        name
        for name in _ADVISORY_SPECIALIST_TOOLS
        if config_section(specialists_cfg, name).get("enabled") is not False
    }
    tools.update(
        name for name in _ADVISORY_FLOW_TOOLS if flow_enabled_from_config(name, booley_toml)
    )
    return tools
