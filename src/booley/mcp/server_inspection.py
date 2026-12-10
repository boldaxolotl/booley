"""Sandbox MCP server inspection: the one owner of its rules (ADR 0018).

Two entry points share one rule set for the catalog payload (payload validation,
interactive log setup, required endpoints: B-Wave, enabled Simulation/Lint/Synthesis
Flows, FPGA when the caller covers it; advisory endpoints with their explicit
opt-outs; the verbose-only tool list):

- ``inspect_mcp_server`` runs ``python -m booley.mcp.probe`` once in the Sandbox
  image and returns the complete observations as a :class:`DiagnosticReport`: the
  probe command and its environment, the 60-second bound, start-failure, exit and
  JSON grading with the always-shown output excerpt, then the payload rules.
- ``grade_running_mcp_server`` grades the payload a running server reported on its
  catalog route, judging its log directory against the Main Booley Directory.

Permitted effects: ``inspect_mcp_server`` runs one ``docker run --init --rm`` of
the probe with the Project Root mounted at ``/work`` (60-second timeout);
``grade_running_mcp_server`` only resolves paths. The probe creates nothing: it
resolves its interactive log directory and checks that it could be written. The
owner prints nothing and never raises on a failed probe; the caller renders the
report.

The caller decides whether the probe is worth running (container runtime and
image present) and what the optional FPGA axis covers; this module holds the
rest of the policy.
"""

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from booley.audit.diagnostic_results import DiagnosticReport, Findings
from booley.audit.output_excerpt import output_excerpt_lines
from booley.config.flow_enablement import flow_enabled_from_config
from booley.core.booley_layout import JOB_LOGS_DIR_NAME
from booley.core.boundary import as_dict, as_str, is_str_list
from booley.core.sandbox_layout import PROJECT_DATA_MOUNT_PATH
from booley.runtime.mcp_config import DEVELOPER_AGENT_ENV
from booley.runtime.platform_paths import docker_mount_path, run_captured_bounded
from booley.targets.flow_names import config_section

__all__ = [
    "McpServerInspectionRequest",
    "RunningMcpServerGradingRequest",
    "grade_running_mcp_server",
    "inspect_mcp_server",
]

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
_MCP_PROBE_TIMEOUT_S = 60
_EXCERPT_LINES = 8


@dataclass(frozen=True, slots=True)
class McpServerInspectionRequest:
    """What the probe needs to run and be graded against the Project's configuration."""

    project_root: Path  # Project Root, mounted at /work
    booley_dir: Path  # host Booley Directory (probe env BOOLEY_DIR)
    docker_exe: str  # container CLI
    image: str  # Sandbox image to run the probe in
    booley_toml: Mapping[str, Any]  # parsed Project configuration
    fpga_covered: bool  # whether the caller covers the optional FPGA axis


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


def inspect_mcp_server(request: McpServerInspectionRequest) -> DiagnosticReport:
    """Run the in-Sandbox MCP probe and grade its payload."""
    findings = Findings()
    env = os.environ.copy()
    env["BOOLEY_DIR"] = str(request.booley_dir)
    env[DEVELOPER_AGENT_ENV] = "1"
    try:
        result = run_captured_bounded(
            _probe_command(request),
            timeout=_MCP_PROBE_TIMEOUT_S,
            cwd=request.project_root,
            env=env,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        findings.fail(f"MCP server probe failed to start: {exc}", _REBUILD_FIX)
        return findings.report()
    _grade_probe_result(request, result, findings)
    return findings.report()


def _probe_command(request: McpServerInspectionRequest) -> list[str]:
    return [
        request.docker_exe,
        "run",
        "--init",
        "--rm",
        "-v",
        f"{docker_mount_path(request.project_root)}:/work",
        "-w",
        "/work",
        "-e",
        f"BOOLEY_DIR={PROJECT_DATA_MOUNT_PATH}",
        "-e",
        f"{DEVELOPER_AGENT_ENV}=1",
        request.image,
        "python",
        "-m",
        "booley.mcp.probe",
    ]


def _grade_probe_result(
    request: McpServerInspectionRequest,
    result: subprocess.CompletedProcess[str],
    findings: Findings,
) -> None:
    if result.returncode != 0:
        findings.fail(f"MCP server probe failed with exit {result.returncode}", _REBUILD_FIX)
        _add_output_excerpt(findings, result)
        return
    payload = _parse_probe_stdout(result.stdout)
    if payload is None:
        findings.fail("MCP server probe did not return valid JSON", _REBUILD_FIX)
        _add_output_excerpt(findings, result)
        return
    _grade_payload(request.booley_toml, request.fpga_covered, payload, findings)


def _add_output_excerpt(findings: Findings, result: subprocess.CompletedProcess[str]) -> None:
    """Attach the informative output lines to the failure, shown whatever the verbosity."""
    for line in output_excerpt_lines(result.stderr or result.stdout or "", _EXCERPT_LINES):
        findings.detail(line, verbose_only=False)


def _parse_probe_stdout(stdout: str) -> dict[str, Any] | None:
    """Return the JSON object on the last non-blank line, or None."""
    lines = [line.strip() for line in stdout.splitlines() if line.strip()]
    if not lines:
        return None
    try:
        payload = json.loads(lines[-1])
    except json.JSONDecodeError:
        return None
    return payload if isinstance(payload, dict) else None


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
