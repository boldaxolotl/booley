"""Typed audits for Booley Flow configuration tables."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from booley.audit.config_common import (
    ConfigFinding,
    ConfigTableAudit,
    fail_finding,
    failure,
    warn_finding,
)
from booley.config import flow_knobs
from booley.config.feature_flags import FeatureConfigError, parse_enabled_features
from booley.core.boundary import BoundaryError, as_dict
from booley.targets.flow_names import (
    DEFAULT_TARGET_KEY,
    LEGACY_TO_CANONICAL,
    RETIRED_TARGET_KEY,
    canonical,
    config_section,
)

SELECTIVE_FLOW_KNOBS = {
    "timeout_ms": frozenset({"sim", "lint", "synth", "fpga", "mutation"}),
    "build_timeout_ms": frozenset({"sim"}),
    "trace_convert_timeout_ms": frozenset({"sim"}),
    "pre_run_commands": frozenset({"sim"}),
    "pre_sim_concurrency": frozenset({"sim"}),
    "sim_time_grace_s": frozenset({"sim"}),
    "fail_on_timing_violation": frozenset({"synth"}),
    "warnings_as_errors": frozenset({"lint"}),
    "run_cwd": frozenset({"sim"}),
    "trace_args": frozenset({"sim"}),
    "trace_files": frozenset({"sim"}),
    "output_dir": frozenset({"synth"}),
    "expected_latches": frozenset({"synth", "fpga"}),
    "expected_comb_loops": frozenset({"synth", "fpga"}),
    "timing_report_paths": frozenset({"synth"}),
}

# Retired (Flow, key) pair: it never changed a run, so Doctor warns instead of failing.
_RETIRED_SIM_OUTPUT_DIR = ("sim", "output_dir")

_MOVED_TARGET_RECIPE_KEYS = frozenset(
    {
        "base_defines",
        "advanced_settings_openroad",
        "advanced_settings_yosys",
        "flatten",
        "frontend",
        "openroad",
        "out_of_context",
        "part",
        "ppa_profile",
        "sdc",
        "slang_options",
        "strategy",
        "synth_mode",
        "timing",
        "timing_engine",
        "yosys",
    }
)


def audit_flow_tables(data: Mapping[str, Any], required_flows: Sequence[str]) -> ConfigTableAudit:
    """Audit all configured Flow tables and retired Flow configuration."""
    if data.get("tools") is not None:
        return failure(
            "booley.toml [tools] is retired",
            "move deterministic settings to [flows.*], move Specialist "
            "settings to [specialists.*], and use enabled = false "
            "for opt-outs",
        )
    flows = as_dict(data.get("flows", {}))
    if flows is None:
        return failure("booley.toml [flows] must be a table", "rewrite [flows] as a TOML table")
    try:
        features = parse_enabled_features(data)
    except FeatureConfigError:
        features = frozenset()  # audit_features_table already fails it
    findings = _retired_flow_findings(flows)
    findings.extend(_required_flow_findings(flows, required_flows, features))
    findings.extend(_additional_flow_findings(flows, required_flows, features))
    return ConfigTableAudit(tuple(findings))


def _retired_flow_findings(flows: Mapping[str, Any]) -> list[ConfigFinding]:
    findings: list[ConfigFinding] = []
    for retired in ("builtin", "custom"):
        if retired in flows:
            findings.append(
                fail_finding(
                    f"booley.toml [flows].{retired} is retired",
                    "delete the allowlist and use [flows.<name>].enabled = false for opt-outs",
                )
            )
    for old, new in LEGACY_TO_CANONICAL.items():
        if old in flows:
            findings.append(
                fail_finding(
                    f"booley.toml [flows.{old}] is retired", f"rename it to [flows.{new}]"
                )
            )
    return findings


def _required_flow_findings(
    flows: Mapping[str, Any], required_flows: Sequence[str], features: frozenset[str]
) -> list[ConfigFinding]:
    findings: list[ConfigFinding] = []
    for flow_name in required_flows:
        section = config_section(flows, flow_name)
        section_present = flow_name in flows or any(
            old in flows and new == flow_name for old, new in LEGACY_TO_CANONICAL.items()
        )
        if not section_present:
            findings.append(
                warn_finding(
                    f"booley.toml [flows.{flow_name}] missing; using built-in defaults",
                    "config.flow-section-missing",
                    subject=flow_name,
                )
            )
        else:
            findings.extend(audit_flow_table(flow_name, section, features=features).findings)
    return findings


def _additional_flow_findings(
    flows: Mapping[str, Any], required_flows: Sequence[str], features: frozenset[str]
) -> list[ConfigFinding]:
    findings: list[ConfigFinding] = []
    validated = set(required_flows)
    for raw_name, section in flows.items():
        if raw_name in {"builtin", "custom"} or raw_name in LEGACY_TO_CANONICAL:
            continue
        flow_name = canonical(raw_name)
        if flow_name in validated:
            continue
        findings.extend(audit_flow_table(flow_name, section, features=features).findings)
        validated.add(flow_name)
    return findings


def audit_flow_table(
    flow_name: str, section: Any, *, features: frozenset[str] = frozenset()
) -> ConfigTableAudit:
    """Audit one canonical Flow table without rendering its findings.

    *features* are the Feature Flags ``booley.toml`` enables, for the settings they gate.
    """
    section_table = as_dict(section)
    if section_table is None:
        return failure(
            f"booley.toml [flows.{flow_name}] must be a table", f"fix [flows.{flow_name}]"
        )
    findings = _retired_flow_key_findings(flow_name, section_table)
    findings.extend(_target_recipe_findings(flow_name, section_table))
    findings.extend(_shared_knob_findings(flow_name, section_table))
    findings.extend(_ignored_flow_knob_findings(flow_name, section_table))
    findings.extend(_pre_sim_concurrency_findings(flow_name, section_table, features))
    return ConfigTableAudit(tuple(findings))


def _retired_flow_key_findings(flow_name: str, section: Mapping[str, Any]) -> list[ConfigFinding]:
    findings: list[ConfigFinding] = []
    if "selftest" in section:
        findings.append(
            fail_finding(
                f"booley.toml [flows.{flow_name}.selftest] is retired",
                "delete the table; Doctor now discovers simulation's bad-overlay "
                "and lint's dedicated, doctor_selftest-marked lint_selftest_bad Target "
                "by convention",
            )
        )
    if "sandbox" in section:
        findings.append(
            fail_finding(
                f"booley.toml [flows.{flow_name}].sandbox is retired",
                "delete sandbox; all Flows run in the Sandbox",
            )
        )
    if "keep_build_dir" in section:
        findings.append(
            fail_finding(
                f"booley.toml [flows.{flow_name}].keep_build_dir is retired",
                "delete it; the shared untraced Simulation build cache is always retained",
            )
        )
    retired_flow, retired_key = _RETIRED_SIM_OUTPUT_DIR
    if flow_name == retired_flow and retired_key in section:
        findings.append(
            warn_finding(
                f"booley.toml [flows.{retired_flow}].{retired_key} is retired and has no effect",
                "config.flow-key-retired",
                subject=f"{retired_flow}.{retired_key}",
                fix=f"delete [flows.{retired_flow}].{retired_key}",
            )
        )
    for retired in (RETIRED_TARGET_KEY, DEFAULT_TARGET_KEY, "calibration_target"):
        if retired not in section:
            continue
        findings.append(
            fail_finding(
                f"booley.toml [flows.{flow_name}].{retired} is retired",
                "delete it; Flow calls require an explicit target, and Doctor selection "
                "lives in each .core Target's flow_options.booley.doctor list",
            )
        )
    return findings


def _target_recipe_findings(flow_name: str, section: Mapping[str, Any]) -> list[ConfigFinding]:
    if flow_name not in {"synth", "fpga"}:
        return []
    moved = sorted(set(section) & _MOVED_TARGET_RECIPE_KEYS)
    if not moved:
        return []
    return [
        fail_finding(
            f"booley.toml [flows.{flow_name}] contains Target build input(s): {', '.join(moved)}",
            "move them to the selected .core Target's flow_options "
            "(and express defines as vlogdefine parameters)",
        )
    ]


def _shared_knob_findings(flow_name: str, section: Mapping[str, Any]) -> list[ConfigFinding]:
    findings: list[ConfigFinding] = []
    for knob, reader in flow_knobs.SHARED_KNOBS.items():
        try:
            reader(flow_name, section)
        except BoundaryError as exc:
            findings.append(fail_finding(str(exc), f"fix [flows.{flow_name}].{knob}"))
    return findings


def _pre_sim_concurrency_findings(
    flow_name: str, section: Mapping[str, Any], features: frozenset[str]
) -> list[ConfigFinding]:
    """``sim-run-view`` gates ``pre_sim_concurrency``: ignored without it, checked with it."""
    if flow_name != "sim" or "pre_sim_concurrency" not in section:
        return []
    if "sim-run-view" not in features:
        return [
            warn_finding(
                "booley.toml [flows.sim].pre_sim_concurrency is set but has no effect",
                "config.flow-knob-ignored",
                subject="sim.pre_sim_concurrency",
                fix="delete [flows.sim].pre_sim_concurrency",
            )
        ]
    try:
        flow_knobs.pre_sim_concurrency(flow_name, section)
    except BoundaryError as exc:
        return [fail_finding(str(exc), "fix [flows.sim].pre_sim_concurrency")]
    return []


def _ignored_flow_knob_findings(flow_name: str, section: Mapping[str, Any]) -> list[ConfigFinding]:
    findings: list[ConfigFinding] = []
    for knob, readers in SELECTIVE_FLOW_KNOBS.items():
        if knob not in section or flow_name in readers:
            continue
        if (flow_name, knob) == _RETIRED_SIM_OUTPUT_DIR:
            continue  # already reported as retired
        findings.append(
            warn_finding(
                f"booley.toml [flows.{flow_name}].{knob} is set but {flow_name} "
                f"ignores it (only {', '.join(sorted(readers))} read {knob}); it has no effect",
                "config.flow-knob-ignored",
                subject=f"{flow_name}.{knob}",
            )
        )
    return findings
