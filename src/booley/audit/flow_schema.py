"""Typed audits for Booley Flow configuration tables."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from typing import Any

from booley.audit.diagnostic_results import DiagnosticFinding, DiagnosticReport, Severity
from booley.config import flow_knobs, synth_waivers
from booley.config.flow_knobs import SELECTIVE_FLOW_KNOBS
from booley.core.boundary import BoundaryError, as_dict
from booley.targets.flow_names import config_section


def audit_flow_tables(
    data: Mapping[str, Any],
    required_flows: Sequence[str],
    flow_names: Collection[str] | None = None,
) -> DiagnosticReport:
    """Audit all configured Flow tables."""
    flows = as_dict(data.get("flows", {}))
    if flows is None:
        return DiagnosticReport.failure(
            "booley.toml [flows] must be a table", "rewrite [flows] as a TOML table"
        )
    findings: list[DiagnosticFinding] = []
    unknown_flows: set[str] = set()
    if flow_names is not None:
        for name in flows:
            if name not in flow_names:
                unknown_flows.add(name)
                findings.append(
                    DiagnosticFinding(
                        Severity.FAIL,
                        f"booley.toml [flows.{name}]: {name!r} is not a discovered Flow",
                        f"delete [flows.{name}] or check the Flow name",
                    )
                )
    findings.extend(_required_flow_findings(flows, required_flows))
    findings.extend(_additional_flow_findings(flows, required_flows, unknown_flows))
    return DiagnosticReport(tuple(findings))


def _required_flow_findings(
    flows: Mapping[str, Any], required_flows: Sequence[str]
) -> list[DiagnosticFinding]:
    findings: list[DiagnosticFinding] = []
    for flow_name in required_flows:
        section = config_section(flows, flow_name)
        if flow_name not in flows:
            findings.append(
                DiagnosticFinding(
                    Severity.WARN,
                    f"booley.toml [flows.{flow_name}] missing; using built-in defaults",
                    check_id="config.flow-section-missing",
                    subject=flow_name,
                )
            )
        else:
            findings.extend(audit_flow_table(flow_name, section).findings)
    return findings


def _additional_flow_findings(
    flows: Mapping[str, Any], required_flows: Sequence[str], unknown_flows: Collection[str]
) -> list[DiagnosticFinding]:
    findings: list[DiagnosticFinding] = []
    validated = set(required_flows) | set(unknown_flows)
    for raw_name, section in flows.items():
        if raw_name in validated:
            continue
        findings.extend(audit_flow_table(raw_name, section).findings)
        validated.add(raw_name)
    return findings


def audit_flow_table(flow_name: str, section: Any) -> DiagnosticReport:
    """Audit one canonical Flow table without rendering its findings."""
    section_table = as_dict(section)
    if section_table is None:
        return DiagnosticReport.failure(
            f"booley.toml [flows.{flow_name}] must be a table", f"fix [flows.{flow_name}]"
        )
    findings = _unknown_flow_key_findings(flow_name, section_table)
    findings.extend(_shared_knob_findings(flow_name, section_table))
    findings.extend(_ignored_flow_knob_findings(flow_name, section_table))
    findings.extend(_pre_sim_mode_findings(flow_name, section_table))
    return DiagnosticReport(tuple(findings))


def _unknown_flow_key_findings(
    flow_name: str, section: Mapping[str, Any]
) -> list[DiagnosticFinding]:
    ignored = synth_waivers.RETIRED_COUNT_KEYS if flow_name in {"synth", "fpga"} else ()
    try:
        flow_knobs.validate_flow_keys(flow_name, section, ignore=ignored)
    except BoundaryError as exc:
        return [
            DiagnosticFinding(
                Severity.FAIL, str(exc), f"delete the unknown key(s) from [flows.{flow_name}]"
            )
        ]
    return []


def _shared_knob_findings(flow_name: str, section: Mapping[str, Any]) -> list[DiagnosticFinding]:
    findings: list[DiagnosticFinding] = []
    for knob, reader in flow_knobs.SHARED_KNOBS.items():
        try:
            reader(flow_name, section)
        except BoundaryError as exc:
            findings.append(
                DiagnosticFinding(Severity.FAIL, str(exc), f"fix [flows.{flow_name}].{knob}")
            )
    return findings


def _pre_sim_mode_findings(flow_name: str, section: Mapping[str, Any]) -> list[DiagnosticFinding]:
    """Validate ``[flows.sim].pre_sim_concurrency`` and ``pre_sim_build_access``."""
    if flow_name != "sim":
        return []
    findings: list[DiagnosticFinding] = []
    for knob, reader in (
        ("pre_sim_concurrency", flow_knobs.pre_sim_concurrency),
        ("pre_sim_build_access", flow_knobs.pre_sim_build_access),
    ):
        try:
            reader(flow_name, section)
        except BoundaryError as exc:
            findings.append(DiagnosticFinding(Severity.FAIL, str(exc), f"fix [flows.sim].{knob}"))
    return findings


def _ignored_flow_knob_findings(
    flow_name: str, section: Mapping[str, Any]
) -> list[DiagnosticFinding]:
    findings: list[DiagnosticFinding] = []
    for knob, readers in SELECTIVE_FLOW_KNOBS.items():
        if knob not in section or flow_name in readers:
            continue
        findings.append(
            DiagnosticFinding(
                Severity.WARN,
                f"booley.toml [flows.{flow_name}].{knob} is set but {flow_name} "
                f"ignores it (only {', '.join(sorted(readers))} read {knob}); it has no effect",
                check_id="config.flow-knob-ignored",
                subject=f"{flow_name}.{knob}",
            )
        )
    return findings
