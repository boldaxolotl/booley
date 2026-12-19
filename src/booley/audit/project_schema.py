"""Typed audits for project-owned ``booley.toml`` tables."""

from __future__ import annotations

from collections.abc import Collection, Mapping
from typing import Any

from booley.audit import resource_policy
from booley.audit.config_common import (
    ConfigFinding,
    ConfigFindingSeverity,
    ConfigTableAudit,
    fail_finding,
    failure,
    pass_finding,
)
from booley.config import flow_enablement, synth_waivers
from booley.config.feature_flags import FEATURES_TABLE, FeatureConfigError, parse_enabled_features
from booley.core import sandbox_layout
from booley.core.boundary import BoundaryError, as_dict, as_str, require_bool
from booley.targets.flow_names import RETIRED_SPECIALIST_TO_FLOW, config_section

KNOWN_BOOLEY_TOML_TABLES = frozenset(
    {
        "project",
        "flows",
        "specialists",
        "sandbox",
        "agent",
        "models",
        "jobs",
        "feedback",
        "eda",
        "submodules",
        "worktree",
        "retention",
        "coverage",
    }
)

SANDBOX_KEYS = frozenset(
    {"image", "memory", "swap", "mount_host_skills", "mask_paths", "pip_requirements"}
)
_SPECIALIST_KEYS = frozenset({"enabled"})
_WORKTREE_IGNORED_KEYS = frozenset({"chat", "gc_older_than"})


def audit_known_tables(data: Mapping[str, Any]) -> ConfigTableAudit:
    """Reject unknown top-level tables and keys in ``booley.toml``."""
    findings: list[ConfigFinding] = []
    for key in data:
        if key in KNOWN_BOOLEY_TOML_TABLES:
            continue
        if key == FEATURES_TABLE:  # maintainer-only; audit_features_table reports it
            continue
        if key == synth_waivers.SYNTH_WAIVERS_KEY:  # audit_synth_waivers_table reports it
            continue
        findings.append(
            fail_finding(
                f"booley.toml has unknown top-level table/key [{key}]",
                f"delete [{key}] from booley.toml",
            )
        )
    return ConfigTableAudit(tuple(findings))


def audit_features_table(data: Mapping[str, Any]) -> ConfigTableAudit:
    """Validate ``[features]`` and name the Feature Flags it enables."""
    try:
        enabled = parse_enabled_features(data)
    except FeatureConfigError as exc:
        return failure(str(exc), "correct [features].enable in booley.toml")
    if not enabled:
        return ConfigTableAudit()
    return ConfigTableAudit(
        (pass_finding(f"Feature Flags enabled: {', '.join(sorted(enabled))}"),)
    )


def audit_synth_waivers_table(data: Mapping[str, Any]) -> ConfigTableAudit:
    """Validate ``[[synth_waivers]]`` and refuse the retired synth and FPGA counts."""
    findings: list[ConfigFinding] = []
    try:
        synth_waivers.parse_synth_waivers(data)
    except synth_waivers.SynthWaiverConfigError as exc:
        findings.append(
            fail_finding(
                f"booley.toml {exc}",
                "fix the named [[synth_waivers]] entry: exactly module, kind (latch or "
                "comb_loop) and a non-empty reason, one entry per module and kind",
            )
        )
    flows = as_dict(data.get("flows")) or {}
    findings.extend(
        fail_finding(
            synth_waivers.refused_count_key_message(flow, key),
            f"delete [flows.{flow}].{key} and add [[synth_waivers]] entries",
        )
        for flow in ("synth", "fpga")
        for key in synth_waivers.refused_count_keys(config_section(flows, flow))
    )
    return ConfigTableAudit(tuple(findings))


def audit_specialist_table(
    data: Mapping[str, Any], specialist_names: Collection[str] | None = None
) -> ConfigTableAudit:
    """Validate Specialist visibility settings before discovery can use them."""
    specialists = as_dict(data.get("specialists", {}))
    if specialists is None:
        return failure("booley.toml [specialists] must be a table", "use [specialists.<name>]")
    findings: list[ConfigFinding] = []
    for name, raw_entry in specialists.items():
        field = f"booley.toml [specialists.{name}]"
        entry = as_dict(raw_entry)
        if entry is None:
            findings.append(
                fail_finding(f"{field} must be a table", "use enabled = true or false")
            )
            continue
        if specialist_names is not None and name in RETIRED_SPECIALIST_TO_FLOW:
            flow = RETIRED_SPECIALIST_TO_FLOW[name]
            findings.append(
                fail_finding(
                    f"{field}: {name!r} is no longer a Specialist",
                    f"replace [specialists.{name}] with [flows.{flow}]",
                )
            )
        elif specialist_names is not None and name not in specialist_names:
            findings.append(
                fail_finding(
                    f"{field}: {name!r} is not a discovered Specialist",
                    "check the Specialist name; Flows use [flows.<name>]; "
                    "direct MCP endpoints have no Project enable switch",
                )
            )
        try:
            require_bool(entry, "enabled", default=True, field=f"{field}.enabled")
        except BoundaryError as exc:
            findings.append(fail_finding(str(exc), "use the TOML boolean true or false"))
        unknown = sorted(str(key) for key in entry if key not in _SPECIALIST_KEYS)
        if unknown:
            findings.append(
                fail_finding(
                    f"{field} has unknown key(s): {', '.join(unknown)}",
                    f"delete the unknown key(s) from [specialists.{name}]; supported keys: enabled",
                )
            )
    return ConfigTableAudit(tuple(findings))


def audit_project_table(data: Mapping[str, Any]) -> ConfigTableAudit:
    """Audit Project metadata and reject retired or unknown ``[project]`` keys."""
    if "project" not in data:
        return ConfigTableAudit((_project_warning("booley.toml missing [project] table"),))
    project = as_dict(data["project"])
    if project is None:
        return failure(
            "booley.toml [project] must be a table", "rewrite [project] as a TOML table"
        )
    findings: list[ConfigFinding] = []
    name = as_str(project.get("name"))
    if name is not None and name.strip():
        findings.append(
            ConfigFinding(ConfigFindingSeverity.PASS, "booley.toml [project].name set")
        )
    else:
        findings.append(_project_warning("booley.toml [project].name missing or empty"))
    if "dir" in project:
        findings.append(
            fail_finding(
                "booley.toml [project].dir is removed",
                "move the Booley Directory to .booley at the Project Root and delete the key",
            )
        )
    protected_refusal = flow_enablement.retired_protected_inputs_message(data)
    if protected_refusal is not None:
        findings.append(fail_finding(*protected_refusal))
    unknown = sorted(
        str(key)
        for key in project
        if key not in flow_enablement.PROJECT_KEYS | {"dir", "protected_inputs"}
    )
    if unknown:
        findings.append(
            fail_finding(
                f"booley.toml [project] has unknown key(s): {', '.join(unknown)}",
                "delete the unknown key(s) from [project]; supported keys: name",
            )
        )
    return ConfigTableAudit(tuple(findings))


def _project_warning(message: str, *, subject: str | None = None) -> ConfigFinding:
    return ConfigFinding(
        ConfigFindingSeverity.WARN, message, check_id="config.project-metadata", subject=subject
    )


def audit_feedback_table(data: Mapping[str, Any]) -> ConfigTableAudit:
    """Warn softly when a removed ``[feedback]`` entry remains in ``booley.toml``."""
    if "feedback" not in data:
        return ConfigTableAudit()
    return ConfigTableAudit(
        (
            ConfigFinding(
                ConfigFindingSeverity.WARN,
                "booley.toml [feedback] was removed and is ignored",
                "delete [feedback] from booley.toml",
                check_id="config.ignored-table",
                subject="feedback",
            ),
        )
    )


def audit_sandbox_table(data: Mapping[str, Any]) -> ConfigTableAudit:
    """Audit the surviving Sandbox sandbox table."""
    raw_sandbox = data.get("sandbox")
    if raw_sandbox is None:
        return ConfigTableAudit()
    sandbox = as_dict(raw_sandbox)
    if sandbox is None:
        return failure(
            "booley.toml [sandbox] must be a table", "rewrite [sandbox] as a TOML table"
        )
    from booley.config.host_config import retired_project_policy_message

    migration = retired_project_policy_message({"sandbox": sandbox})
    if migration:
        return failure(migration, migration)
    findings = [
        fail_finding(message, fix)
        for message, fix in resource_policy.sandbox_limit_problems({"sandbox": sandbox})
    ]
    mask_error = sandbox_layout.mask_paths_error(sandbox.get("mask_paths"))
    if mask_error is not None:
        findings.append(
            fail_finding(
                f"{mask_error} — no paths will be masked from the container",
                "fix or remove [sandbox].mask_paths in booley.toml",
            )
        )
    unknown = sorted(str(key) for key in sandbox if key not in SANDBOX_KEYS | {"dashboard"})
    if unknown:
        findings.append(
            fail_finding(
                f"booley.toml [sandbox] has unknown key(s): {', '.join(unknown)}",
                "delete the unknown key(s) from [sandbox] in booley.toml",
            )
        )
    return ConfigTableAudit(tuple(findings))


def audit_ignored_settings(data: Mapping[str, Any]) -> ConfigTableAudit:
    """Warn about v0.6.0 ignored settings and reject unknown ``[worktree]`` keys."""
    findings: list[ConfigFinding] = []
    if "worktree" in data:
        worktree = as_dict(data.get("worktree"))
        if worktree is None:
            findings.append(
                fail_finding(
                    "booley.toml [worktree] must be a table", "delete [worktree] from booley.toml"
                )
            )
        else:
            for key in ("chat", "gc_older_than"):
                if key in worktree:
                    findings.append(
                        ConfigFinding(
                            ConfigFindingSeverity.WARN,
                            f"booley.toml [worktree].{key} was removed and is ignored",
                            f"delete {key} from [worktree] in booley.toml",
                            check_id="config.ignored-key",
                            subject=f"worktree.{key}",
                        )
                    )
            unknown = sorted(str(key) for key in worktree if key not in _WORKTREE_IGNORED_KEYS)
            if unknown:
                findings.append(
                    fail_finding(
                        f"booley.toml [worktree] has unknown key(s): {', '.join(unknown)}",
                        "delete the unknown key(s) from [worktree] in booley.toml",
                    )
                )
    if "dashboard" in (as_dict(data.get("sandbox")) or {}):
        findings.append(
            ConfigFinding(
                ConfigFindingSeverity.WARN,
                "booley.toml [sandbox].dashboard was removed and is ignored",
                "delete dashboard from [sandbox] in booley.toml",
                check_id="config.ignored-key",
                subject="sandbox.dashboard",
            )
        )
    return ConfigTableAudit(tuple(findings))


def audit_eda_config(data: Mapping[str, Any]) -> ConfigTableAudit:
    """Audit project EDA configuration using the authoritative parser."""
    from booley.config.eda import EdaConfigError, parse_eda_config
    from booley.eda.provisioning.configuration import validate_host_provisioning_platform

    try:
        eda_configs = parse_eda_config(data.get("eda"))
        validate_host_provisioning_platform(eda_configs)
    except EdaConfigError as exc:
        return failure(f"booley.toml {exc}", "fix [eda] provisioning configuration")
    return ConfigTableAudit()


def audit_jobs_table(data: Mapping[str, Any]) -> ConfigTableAudit:
    """Validate ``[jobs]`` and ``[jobs.seats]``."""
    from booley.config.jobs import SeatCapError, parse_seat_caps

    try:
        parse_seat_caps(data)
    except SeatCapError as exc:
        return failure(
            f"booley.toml {exc}",
            "use only [jobs.seats] <tool> = <seats you own> (a positive whole number), "
            "or delete the unknown entry",
        )
    return ConfigTableAudit()


def audit_submodules_table(data: Mapping[str, Any]) -> ConfigTableAudit:
    """Validate ``[submodules]``."""
    from booley.config.settings import SubmoduleConfigError, parse_submodule_config

    try:
        parse_submodule_config(data)
    except SubmoduleConfigError as exc:
        return failure(
            f"booley.toml {exc}", "fix [submodules] in booley.toml; supported keys: paths"
        )
    return ConfigTableAudit()


def audit_coverage_table(data: Mapping[str, Any]) -> ConfigTableAudit:
    """Validate ``[coverage]`` and ``[coverage.waivers]``."""
    if "coverage" not in data:
        return ConfigTableAudit()
    from booley.config.coverage_waiver_inputs import parse_coverage_waiver_config

    try:
        parse_coverage_waiver_config(data)
    except ValueError as exc:
        return failure(
            f"booley.toml {exc}",
            "fix [coverage] in booley.toml; supported keys: waivers (anchor, directory)",
        )
    return ConfigTableAudit()


def audit_retention_table(data: Mapping[str, Any]) -> ConfigTableAudit:
    """Validate ``[retention]``; an invalid value turns the Flow-start cleanup off."""
    from booley.config.settings import RetentionConfig

    try:
        RetentionConfig.parse(data)
    except ValueError as exc:  # RetentionConfigError
        return failure(
            f"booley.toml {exc}; old Flow output and job_logs sessions are not deleted",
            "correct [retention] in booley.toml: flow_reports_days = <days>, "
            "build_trees_days = <days>, job_logs_days = <days>; 0 keeps everything",
        )
    return ConfigTableAudit()
