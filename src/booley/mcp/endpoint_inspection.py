"""Diagnostic owner for the Project's MCP endpoint configuration.

Takes a typed request and returns a :class:`DiagnosticReport`; the caller (Doctor)
only renders it. It decides whether the custom endpoints and their configuration are
valid, and names the Specialists and custom Flows that ``booley.toml`` turns off.
It reads files, never imports a custom endpoint and never repairs a finding.
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path

from booley.audit.diagnostic_results import DiagnosticReport, Findings
from booley.core import booley_dir_parts
from booley.core.checkout_role import SourceCheckoutProjectError
from booley.mcp.endpoint_config import parse_endpoint_config
from booley.mcp.endpoint_validation import validate_custom_endpoints
from booley.mcp.registry import BUILTIN_ENDPOINTS, discover_mcp_inventory, filter_mcp_tools

__all__ = ["EndpointInspectionRequest", "inspect_endpoints"]


@dataclass(frozen=True, slots=True)
class EndpointInspectionRequest:
    """Inputs of the custom and disabled endpoint checks of one Doctor run."""

    project_root: Path
    # As ``BooleyPaths.for_checkout`` resolves it from ``project_root``.
    booley_dir: Path
    booley_toml: Path


def inspect_endpoints(request: EndpointInspectionRequest) -> DiagnosticReport:
    """Validate the custom endpoints, then name the disabled ones."""
    findings = Findings()
    _check_custom_endpoints(request.project_root, findings)
    _note_disabled_endpoints(request, findings)
    return findings.report()


def _check_custom_endpoints(project_root: Path, findings: Findings) -> None:
    try:
        skipped = validate_custom_endpoints(project_root)
    except SourceCheckoutProjectError as exc:
        findings.fail(
            f"custom endpoint validation failed: {exc}",
            "run Doctor from the Project's workspace, not a Booley source checkout",
        )
        return
    except (OSError, ValueError) as exc:
        findings.fail(
            f"custom endpoint validation failed: {exc}",
            "fix .booley/config/mcp_tools and the [flows]/[specialists] tables in booley.toml",
        )
        return
    for item in skipped:
        findings.warn(
            f"custom endpoint {item.file} skipped: {item.reason}",
            item.fix,
            check_id="project.custom-endpoint-skipped",
            subject=item.file,
        )
    if not skipped:
        findings.pass_("custom endpoints validated")


def _note_disabled_endpoints(request: EndpointInspectionRequest, findings: Findings) -> None:
    """NOTE the Specialists and custom Flows that ``booley.toml`` turns off.

    Built-in Flows are left out: the Flow audit already prints a line for each.
    Invalid endpoint configuration is reported by the custom-endpoint check instead.
    """
    try:
        with request.booley_toml.open("rb") as handle:
            specialists, flows = parse_endpoint_config(tomllib.load(handle))
        inventory = discover_mcp_inventory(
            project_mcp_tools_dir=booley_dir_parts.MCP_TOOLS.under(request.booley_dir)
        )
        enabled = filter_mcp_tools(inventory, specialist_config=specialists, flow_config=flows)
    except (OSError, ValueError):
        return
    enabled_names = {info.name for info in enabled}
    builtin_flows = {entry.name for entry in BUILTIN_ENDPOINTS if entry.kind == "flow"}
    disabled = sorted(
        {
            info.name
            for info in inventory
            if info.name not in enabled_names
            and not (info.kind == "flow" and info.name in builtin_flows)
        }
    )
    if disabled:
        findings.note(f"MCP endpoints disabled in booley.toml: {', '.join(disabled)}")
