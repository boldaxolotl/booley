"""Typed audits for project-owned ``booley.toml`` tables."""

from __future__ import annotations

from collections.abc import Collection, Mapping
from pathlib import Path
from typing import Any

from booley.audit import resource_policy
from booley.audit.diagnostic_results import DiagnosticFinding, DiagnosticReport, Findings, Severity
from booley.config import synth_waivers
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
        "interactive",
        "feedback",
        "eda",
        "submodules",
        "worktree",
        "retention",
    }
)

IGNORED_BOOLEY_TOML_TABLES = frozenset({"developer"})

RETIRED_BOOLEY_TOML_TABLES = {
    "mcp_tools": (
        "retired — move Specialist settings to [specialists.*] and remove protocol "
        "utility settings (utilities have no project enable switch); prefix a custom "
        "direct endpoint's filename with '_' to disable its discovery"
    ),
    "notifications": "push delivery was removed; settings are ignored — delete this table",
    "tools": (
        "retired — move deterministic settings to [flows.*] and Specialist "
        "settings to [specialists.*]"
    ),
    "fusesoc": "Target scoping now lives in .core files; delete this table",
    "sources": (
        "file sources come from the .core description (testbench filesets carry "
        "tags: [tb]); delete this table"
    ),
}


def audit_known_tables(data: Mapping[str, Any]) -> DiagnosticReport:
    """Audit recognized tables, rejecting retired MCP visibility configuration."""
    findings = Findings()
    for key in data:
        if key in KNOWN_BOOLEY_TOML_TABLES or key in IGNORED_BOOLEY_TOML_TABLES:
            continue
        if key == FEATURES_TABLE:  # maintainer-only; audit_features_table reports it
            continue
        if key == synth_waivers.SYNTH_WAIVERS_KEY:  # audit_synth_waivers_table reports it
            continue
        if key == "stealth":  # audit_retired_stealth_table reports it
            continue
        if key == "mcp_tools":
            findings.fail("booley.toml [mcp_tools] is retired", RETIRED_BOOLEY_TOML_TABLES[key])
            continue
        hint = RETIRED_BOOLEY_TOML_TABLES.get(key)
        if hint:
            message = f"booley.toml [{key}] is no longer used — {hint}"
        else:
            message = (
                f"booley.toml has an unrecognized top-level table/key [{key}] — "
                "likely a typo or stale config; its settings are ignored"
            )
        findings.warn(message, check_id="config.unknown-table", subject=key)
    return findings.report()


def audit_features_table(data: Mapping[str, Any]) -> DiagnosticReport:
    """Validate ``[features]`` and name the Feature Flags it enables."""
    try:
        enabled = parse_enabled_features(data)
    except FeatureConfigError as exc:
        return DiagnosticReport.failure(str(exc), "correct [features].enable in booley.toml")
    if not enabled:
        return DiagnosticReport()
    return DiagnosticReport(
        (DiagnosticFinding(Severity.PASS, f"Feature Flags enabled: {', '.join(sorted(enabled))}"),)
    )


def audit_synth_waivers_table(data: Mapping[str, Any]) -> DiagnosticReport:
    """Validate ``[[synth_waivers]]`` and refuse the retired synth and FPGA counts."""
    findings = Findings()
    try:
        synth_waivers.parse_synth_waivers(data)
    except synth_waivers.SynthWaiverConfigError as exc:
        findings.fail(
            f"booley.toml {exc}",
            "fix the named [[synth_waivers]] entry: exactly module, kind (latch or "
            "comb_loop) and a non-empty reason, one entry per module and kind",
        )
    flows = as_dict(data.get("flows")) or {}
    for flow in ("synth", "fpga"):
        for key in synth_waivers.refused_count_keys(config_section(flows, flow)):
            findings.fail(
                synth_waivers.refused_count_key_message(flow, key),
                f"delete [flows.{flow}].{key} and add [[synth_waivers]] entries",
            )
    return findings.report()


def audit_specialist_table(
    data: Mapping[str, Any], specialist_names: Collection[str] | None = None
) -> DiagnosticReport:
    """Validate Specialist visibility settings before discovery can use them."""
    specialists = as_dict(data.get("specialists", {}))
    if specialists is None:
        return DiagnosticReport.failure(
            "booley.toml [specialists] must be a table", "use [specialists.<name>]"
        )
    findings = Findings()
    for name, raw_entry in specialists.items():
        field = f"booley.toml [specialists.{name}]"
        entry = as_dict(raw_entry)
        if entry is None:
            findings.fail(f"{field} must be a table", "use enabled = true or false")
            continue
        if specialist_names is not None and name in RETIRED_SPECIALIST_TO_FLOW:
            flow = RETIRED_SPECIALIST_TO_FLOW[name]
            findings.fail(
                f"{field}: {name!r} is no longer a Specialist",
                f"replace [specialists.{name}] with [flows.{flow}]",
            )
        elif specialist_names is not None and name not in specialist_names:
            findings.fail(
                f"{field}: {name!r} is not a discovered Specialist",
                "check the Specialist name; Flows use [flows.<name>]; "
                "direct MCP endpoints have no Project enable switch",
            )
        try:
            require_bool(entry, "enabled", default=True, field=f"{field}.enabled")
        except BoundaryError as exc:
            findings.fail(str(exc), "use the TOML boolean true or false")
    return findings.report()


def audit_project_table(data: Mapping[str, Any]) -> DiagnosticReport:
    """Audit Project metadata and refuse retired ``[project]`` keys."""
    if "project" not in data:
        return DiagnosticReport((_project_warning("booley.toml missing [project] table"),))
    project = as_dict(data["project"])
    if project is None:
        return DiagnosticReport.failure(
            "booley.toml [project] must be a table", "rewrite [project] as a TOML table"
        )
    findings = Findings()
    name = as_str(project.get("name"))
    if name is not None and name.strip():
        findings.pass_("booley.toml [project].name set")
    else:
        findings.add(_project_warning("booley.toml [project].name missing or empty"))
    if "dir" in project:
        findings.fail(
            "booley.toml [project].dir is removed",
            "move the Booley Directory to .booley at the Project Root and delete the key",
        )
    from booley.config.flow_enablement import retired_protected_inputs_message

    protected_refusal = retired_protected_inputs_message(data)
    if protected_refusal is not None:
        findings.fail(*protected_refusal)
    if "description" in project:
        findings.add(
            _project_warning(
                "booley.toml [project].description is unused; keep the description "
                "in the .core and delete this duplicate"
            )
        )
    if "preflight_checks" in project:
        # The subject lets a waiver target this WARN alone; a waiver without a
        # subject still matches every project-metadata WARN.
        findings.add(
            _project_warning(
                "booley.toml [project].preflight_checks is unused; nothing runs "
                "these checks — delete this key",
                subject="project.preflight_checks",
            )
        )
    return findings.report()


def _project_warning(message: str, *, subject: str | None = None) -> DiagnosticFinding:
    return DiagnosticFinding(
        Severity.WARN, message, check_id="config.project-metadata", subject=subject
    )


def audit_feedback_table(data: Mapping[str, Any]) -> DiagnosticReport:
    """Warn softly when a removed ``[feedback]`` entry remains in ``booley.toml``."""
    if "feedback" not in data:
        return DiagnosticReport()
    return DiagnosticReport(
        (
            DiagnosticFinding(
                Severity.WARN,
                "booley.toml [feedback] was removed and is ignored",
                "delete [feedback] from booley.toml",
                check_id="config.ignored-table",
                subject="feedback",
            ),
        )
    )


def audit_sandbox_table(data: Mapping[str, Any]) -> DiagnosticReport:
    """Audit the surviving Sandbox sandbox table."""
    raw_sandbox = data.get("sandbox")
    if raw_sandbox is None:
        return DiagnosticReport()
    sandbox = as_dict(raw_sandbox)
    if sandbox is None:
        return DiagnosticReport.failure(
            "booley.toml [sandbox] must be a table", "rewrite [sandbox] as a TOML table"
        )
    if "mode" in sandbox:
        return DiagnosticReport.failure(
            "booley.toml [sandbox].mode is retired; the Sandbox is always Docker",
            "delete [sandbox].mode",
        )
    from booley.config.host_config import retired_project_policy_message

    migration = retired_project_policy_message({"sandbox": sandbox})
    if migration:
        return DiagnosticReport.failure(migration, migration)
    findings = Findings()
    for message, fix in resource_policy.sandbox_limit_problems({"sandbox": sandbox}):
        findings.fail(message, fix)
    mask_error = sandbox_layout.mask_paths_error(sandbox.get("mask_paths"))
    if mask_error is not None:
        findings.fail(
            f"{mask_error} — no paths will be masked from the container",
            "fix or remove [sandbox].mask_paths in booley.toml",
        )
    return findings.report()


def audit_interactive_table(data: Mapping[str, Any]) -> DiagnosticReport:
    """Reject policy that moved from Project config to host config."""
    raw = data.get("interactive")
    if raw is None:
        return DiagnosticReport()
    interactive = as_dict(raw)
    if interactive is None:
        return DiagnosticReport.failure(
            "booley.toml [interactive] must be a table",
            "delete it or move host policy to ~/.config/booley/config.toml",
        )
    from booley.config.host_config import retired_project_policy_message

    migration = retired_project_policy_message({"interactive": interactive})
    if migration:
        return DiagnosticReport.failure(migration, migration)
    if "app" not in interactive:
        return DiagnosticReport()
    return DiagnosticReport.failure(
        "booley.toml [interactive].app is retired",
        "delete it; every Sandbox offers both Agent CLIs",
    )


def audit_ignored_settings(data: Mapping[str, Any]) -> DiagnosticReport:
    """Warn about ignored execution settings without validating their contents."""
    findings = Findings()
    for table in sorted(IGNORED_BOOLEY_TOML_TABLES & data.keys()):
        findings.warn(
            f"booley.toml [{table}] is ignored",
            f"delete [{table}] from booley.toml",
            check_id="config.ignored-table",
            subject=table,
        )
    jobs = as_dict(data.get("jobs"))
    if jobs is not None and "max_tickets" in jobs:
        findings.warn(
            "booley.toml [jobs].max_tickets is ignored",
            "delete max_tickets from [jobs] in booley.toml",
            check_id="config.ignored-key",
            subject="jobs.max_tickets",
        )
    worktree = as_dict(data.get("worktree")) or {}
    for key in ("chat", "gc_older_than"):
        if key in worktree:
            findings.warn(
                f"booley.toml [worktree].{key} was removed and is ignored",
                f"delete {key} from [worktree] in booley.toml",
                check_id="config.ignored-key",
                subject=f"worktree.{key}",
            )
    if "dashboard" in (as_dict(data.get("sandbox")) or {}):
        findings.warn(
            "booley.toml [sandbox].dashboard was removed and is ignored",
            "delete dashboard from [sandbox] in booley.toml",
            check_id="config.ignored-key",
            subject="sandbox.dashboard",
        )
    return findings.report()


def audit_eda_config(data: Mapping[str, Any]) -> DiagnosticReport:
    """Audit project EDA configuration using the authoritative parser."""
    from booley.config.eda import EdaConfigError, parse_eda_config
    from booley.config.flow_enablement import retired_config_errors
    from booley.eda.provisioning.configuration import validate_host_provisioning_platform

    migrations = retired_config_errors(data)
    if migrations:
        # Invariant: each migration text is already a complete finding ("booley.toml
        # ..." plus the fix), so it is reported as-is, never re-wrapped.
        return DiagnosticReport(
            tuple(
                DiagnosticFinding(
                    Severity.FAIL, migration, "delete the retired key or table the message names"
                )
                for migration in migrations
            )
        )
    try:
        eda_configs = parse_eda_config(data.get("eda"))
        validate_host_provisioning_platform(eda_configs)
    except EdaConfigError as exc:
        return DiagnosticReport.failure(
            f"booley.toml {exc}", "fix [eda] provisioning configuration"
        )
    return DiagnosticReport()


def audit_jobs_table(data: Mapping[str, Any]) -> DiagnosticReport:
    """Validate ``[jobs.seats]``."""
    from booley.config.jobs import SeatCapError, parse_seat_caps

    try:
        parse_seat_caps(data)
    except SeatCapError as exc:
        return DiagnosticReport.failure(
            f"booley.toml {exc}",
            "set [jobs.seats] <tool> = <seats you own> (a positive whole number), "
            "or delete the entry",
        )
    return DiagnosticReport()


def audit_retention_table(data: Mapping[str, Any]) -> DiagnosticReport:
    """Validate ``[retention]``; an invalid value turns the Flow-start cleanup off."""
    from booley.config.settings import RetentionConfig

    try:
        RetentionConfig.parse(data)
    except ValueError as exc:  # RetentionConfigError
        return DiagnosticReport.failure(
            f"booley.toml {exc}; old Flow output and job_logs sessions are not deleted",
            "correct [retention] in booley.toml: flow_reports_days = <days>, "
            "build_trees_days = <days>, job_logs_days = <days>; 0 keeps everything",
        )
    return DiagnosticReport()


def audit_retired_jobs_keys(path: Path) -> DiagnosticReport:
    """One FAIL per retired ``[jobs]`` key the ``booley.toml`` at *path* still sets."""
    from booley.config.jobs import retired_jobs_keys, retired_jobs_keys_fix

    return DiagnosticReport(
        tuple(
            DiagnosticFinding(
                Severity.FAIL,
                f"booley.toml sets retired [jobs] key {found.key} (line {found.line})",
                f"{retired_jobs_keys_fix(found)} (in {path})",
            )
            for found in retired_jobs_keys(path)
        )
    )


def audit_retired_stealth_table(path: Path) -> DiagnosticReport:
    """One FAIL while the ``booley.toml`` at *path* still declares ``[stealth]``."""
    from booley.config.retired import retired_stealth_message

    refusal = retired_stealth_message(path)
    return DiagnosticReport() if refusal is None else DiagnosticReport.failure(*refusal)
