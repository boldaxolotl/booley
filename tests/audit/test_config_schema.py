"""Focused regression tests for project configuration schema audits."""

import ast
from pathlib import Path

import pytest

from booley.audit import agent_schema, config_common, flow_schema, project_schema
from booley.config.host_config import host_config_path

_ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        pytest.param(
            {"fusesoc": {}, "toolz": {}},
            [
                ("fusesoc", "Target scoping now lives in .core files"),
                ("toolz", "settings are ignored"),
            ],
            id="fusesoc-toolz",
        ),
        pytest.param(
            {"sources": {"testbench": {"source_dirs": ["tb"]}}},
            [("sources", "[sources] is no longer used")],
            id="sources",
        ),
        pytest.param(
            {"notifications": {"ntfy_topic": "probe"}},
            [("notifications", "delete this table")],
            id="notifications",
        ),
    ],
)
def test_unknown_or_retired_tables_warn_with_their_hints(
    data: dict[str, object], expected: list[tuple[str, str]]
) -> None:
    audit = project_schema.audit_known_tables(data)

    assert audit.is_valid
    assert all(
        finding.severity is config_common.ConfigFindingSeverity.WARN
        and finding.check_id == "config.unknown-table"
        for finding in audit.findings
    )
    assert [finding.subject for finding in audit.findings] == [subject for subject, _ in expected]
    for finding, (_, hint) in zip(audit.findings, expected, strict=True):
        assert hint in finding.message


def test_project_preflight_checks_warns_as_unused() -> None:
    """`[project].preflight_checks` has no reader; warn on it, and only on it."""
    audit = project_schema.audit_project_table(
        {"project": {"name": "demo", "preflight_checks": ["lint"]}}
    )

    assert audit.is_valid
    warnings = [
        finding
        for finding in audit.findings
        if finding.severity is config_common.ConfigFindingSeverity.WARN
    ]
    assert len(warnings) == 1
    assert warnings[0].check_id == "config.project-metadata"
    assert warnings[0].subject == "project.preflight_checks"
    assert "[project].preflight_checks is unused" in warnings[0].message

    clean = project_schema.audit_project_table({"project": {"name": "demo"}})
    assert not [
        finding
        for finding in clean.findings
        if finding.severity is config_common.ConfigFindingSeverity.WARN
    ]


def test_project_metadata_is_advisory_and_preserves_warning_identity() -> None:
    audit = project_schema.audit_project_table(
        {"project": {"name": "  ", "description": "duplicate"}}
    )

    assert audit.is_valid
    assert [finding.severity for finding in audit.findings] == [
        config_common.ConfigFindingSeverity.WARN,
        config_common.ConfigFindingSeverity.WARN,
    ]
    assert {finding.check_id for finding in audit.findings} == {"config.project-metadata"}


def test_valid_project_name_produces_pass_finding() -> None:
    project = project_schema.audit_project_table({"project": {"name": "demo"}})

    assert project.findings == (
        config_common.ConfigFinding(
            config_common.ConfigFindingSeverity.PASS, "booley.toml [project].name set"
        ),
    )


@pytest.mark.parametrize(
    "value", [[], ["Makefile"], "bad"], ids=["empty-list", "non-empty-list", "scalar"]
)
def test_project_protected_inputs_fails_as_retired(value: object) -> None:
    audit = project_schema.audit_project_table(
        {"project": {"name": "demo", "protected_inputs": value}}
    )

    assert not audit.is_valid
    fails = [
        finding
        for finding in audit.findings
        if finding.severity is config_common.ConfigFindingSeverity.FAIL
    ]
    assert len(fails) == 1
    assert "[project].protected_inputs" in fails[0].message
    assert "retired" in fails[0].message
    assert fails[0].fix is not None
    assert "delete" in fails[0].fix


def test_non_table_project_fails_while_omitted_project_warns() -> None:
    omitted = project_schema.audit_project_table({})
    assert omitted.is_valid
    assert [finding.severity for finding in omitted.findings] == [
        config_common.ConfigFindingSeverity.WARN
    ]
    assert "missing [project] table" in omitted.findings[0].message

    non_table = project_schema.audit_project_table({"project": "oops"})
    assert not non_table.is_valid
    assert [finding.severity for finding in non_table.findings] == [
        config_common.ConfigFindingSeverity.FAIL
    ]
    assert "[project] must be a table" in non_table.findings[0].message


@pytest.mark.parametrize(
    "raw",
    [
        {"feedback": {}},
        {"feedback": {"mode": "off", "redact_extra": "codename", "redact_identifiers": "false"}},
        {"feedback": "off"},
    ],
    ids=["empty-table", "table-with-old-fields", "scalar"],
)
def test_feedback_audit_warns_softly_for_table_and_scalar(raw: dict[str, object]) -> None:
    assert project_schema.audit_feedback_table({}) == config_common.ConfigTableAudit()
    audit = project_schema.audit_feedback_table(raw)

    assert audit.is_valid
    assert audit.findings == (
        config_common.ConfigFinding(
            config_common.ConfigFindingSeverity.WARN,
            "booley.toml [feedback] was removed and is ignored",
            "delete [feedback] from booley.toml",
            check_id="config.ignored-table",
            subject="feedback",
        ),
    )


def test_retired_structural_controls_have_actionable_failures() -> None:
    audits = (
        project_schema.audit_sandbox_table({"sandbox": {"mode": "docker"}}),
        project_schema.audit_interactive_table({"interactive": {"app": "claude"}}),
    )

    assert all(not audit.is_valid for audit in audits)
    assert [audit.findings[0].fix for audit in audits] == [
        "delete [sandbox].mode",
        "delete it; every Sandbox offers both Agent CLIs",
    ]


def test_retired_project_interactive_policy_names_host_replacement() -> None:
    audit = project_schema.audit_interactive_table(
        {"interactive": {"idle_timeout_seconds": 600, "max_sessions": 2}}
    )
    assert not audit.is_valid
    finding = audit.findings[0]
    assert "~/.config" not in finding.message  # the diagnostic uses the actionable absolute path
    assert str(host_config_path()) in finding.message
    assert "[sandbox]\nidle_timeout_seconds = 600\nmax_sessions = 2" in finding.message


def test_agent_audit_uses_authoritative_agent_parser() -> None:
    valid = agent_schema.audit_agent_table({"agent": {"auth": {"codex": "subscription"}}})
    retired = agent_schema.audit_agent_table({"agent": {"primary": "claude"}})

    assert valid.is_valid
    assert valid.findings[0].message == "booley.toml [agent] auth: {'codex': 'subscription'}"
    assert not retired.is_valid
    assert "retired key(s): primary" in retired.findings[0].message


_RETIRED_AUTO_AGENTS = [{"auth": "auto"}, {"auth": {"claude": "auto"}}]


@pytest.mark.parametrize("agent", _RETIRED_AUTO_AGENTS, ids=["string", "table"])
def test_doctor_config_audits_read_retired_auto_auth(agent: dict[str, object]) -> None:
    data = {"agent": agent, "models": {"reviewer": "gpt-6-luna"}}

    agent_audit = agent_schema.audit_agent_table(data)
    models_audit = agent_schema.audit_models_table(data)

    assert agent_audit.is_valid
    assert models_audit.is_valid
    assert "reviewer=gpt-6-luna" in models_audit.findings[0].message


@pytest.mark.parametrize(
    "agent", [{"auth": "bogus"}, {"auth": {"codex": "bogus"}}], ids=["string", "table"]
)
def test_invalid_agent_auth_offers_only_documented_policies(agent: dict[str, object]) -> None:
    audit = agent_schema.audit_agent_table({"agent": agent})

    assert not audit.is_valid
    finding = audit.findings[0]
    assert finding.message.endswith("is invalid; use one of 'subscription', 'api_key'.")
    assert "gateway" not in finding.message
    assert "gateway" not in finding.fix


def test_models_audit_reports_pins() -> None:
    audit = agent_schema.audit_models_table({"models": {"reviewer": "gpt-6-luna"}})

    assert audit.is_valid
    assert [item.message for item in audit.findings] == [
        "booley.toml [models] pins: reviewer=gpt-6-luna"
    ]


def test_models_audit_fails_a_models_value_that_is_not_a_table() -> None:
    audit = agent_schema.audit_models_table({"models": "reviewer"})

    assert not audit.is_valid
    assert audit.findings[0].message == "booley.toml [models] must be a table"


def test_flow_audit_collects_shape_failures_and_ignored_knob_warning() -> None:
    audit = flow_schema.audit_flow_table(
        "lint",
        {
            "enabled": "yes",
            "default_target": ["lint_fast"],
            "pre_run_commands": ["make", 4],
            "timeout_ms": 20,
        },
    )

    assert not audit.is_valid
    assert (
        sum(item.severity is config_common.ConfigFindingSeverity.FAIL for item in audit.findings)
        == 3
    )
    warnings = [item for item in audit.findings if item.check_id == "config.flow-knob-ignored"]
    assert {item.subject for item in warnings} == {"lint.pre_run_commands"}


def test_flow_collection_reports_required_sections_and_retired_tables() -> None:
    audit = flow_schema.audit_flow_tables(
        {"flows": {"simulate": {"default_target": "sim_fast"}}}, ("sim", "lint", "synth")
    )

    assert not audit.is_valid
    assert any("[flows.simulate] is retired" in item.message for item in audit.findings)
    missing = [item for item in audit.findings if item.check_id == "config.flow-section-missing"]
    assert {item.subject for item in missing} == {"sim", "lint", "synth"}


def test_sim_rejects_removed_cache_knob() -> None:
    removed_cache_knob = flow_schema.audit_flow_table("sim", {"keep_build_dir": True})

    assert not removed_cache_knob.is_valid


def test_empty_eda_configuration_is_valid() -> None:
    assert project_schema.audit_eda_config({}).is_valid


def test_doctor_does_not_reimplement_config_schema_mechanisms() -> None:
    doctor_path = _ROOT / "src" / "booley" / "harness" / "doctor.py"
    tree = ast.parse(doctor_path.read_text(encoding="utf-8"))
    function_names = {
        node.name
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }

    extracted = {
        "_parameter_table_error",
        "_parameter_value_error",
        "_validate_parameters_table",
        "_validate_known_tables",
        "_validate_project_table",
        "_validate_feedback_table",
        "_validate_stealth_table",
        "_validate_sandbox_table",
        "_validate_interactive_table",
        "_validate_developer_table",
    }
    assert not function_names & extracted
    source = doctor_path.read_text(encoding="utf-8")
    assert "readiness.load_project" in source
    readiness_source = (_ROOT / "src" / "booley" / "harness" / "setup" / "readiness.py").read_text(
        encoding="utf-8"
    )
    assert "agent_schema.audit_agent_table" in readiness_source
    assert "_parse_role_models" not in source
    assert "_SELECTIVE_FLOW_KNOBS" not in source


def test_config_schema_domains_do_not_depend_on_presentation_layers() -> None:
    forbidden = ("booley.harness", "booley.mcp", "booley.specialists")
    for name in ("agent_schema.py", "config_common.py", "flow_schema.py", "project_schema.py"):
        module_path = _ROOT / "src" / "booley" / "audit" / name
        tree = ast.parse(module_path.read_text(encoding="utf-8"))
        imports = {
            alias.name
            for node in ast.walk(tree)
            if isinstance(node, ast.Import)
            for alias in node.names
        }
        imports.update(
            node.module or ""
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom) and node.level == 0
        )
        assert not {
            module for module in imports if any(module.startswith(prefix) for prefix in forbidden)
        }


@pytest.mark.parametrize("key, value", [("max_sessions", 2), ("egress_allowlist", ["foo.test"])])
def test_project_sandbox_rejects_host_policy_with_migration(key: str, value: object) -> None:
    audit = project_schema.audit_sandbox_table({"sandbox": {"memory": "8g", key: value}})
    assert not audit.is_valid
    message = audit.findings[0].message
    assert str(host_config_path()) in message
    assert "booley.toml [sandbox]" in message
    assert "[sandbox]\n" in message
    assert key in message
    assert "memory" not in message
    assert "preserving all existing settings" in message


def test_project_sandbox_accepts_project_fields() -> None:
    for sandbox in (
        {
            "memory": "8g",
            "swap": "2g",
            "image": "project-image",
            "pip_requirements": ["req.txt"],
            "mask_paths": ["private/notes", ".booley/lanes/b"],
            "dashboard": "invalid",
        },
        {"memory": " 8g ", "swap": "0"},
        {"memory": {"default": "6g"}},
        {},
    ):
        assert project_schema.audit_sandbox_table({"sandbox": sandbox}).is_valid, sandbox


def test_project_sandbox_rejects_unparseable_memory_and_swap() -> None:
    cases = [
        ({"memory": "8 gigs"}, "unparseable"),
        ({"memory": "8 g"}, "unparseable"),
        ({"memory": "0"}, "unparseable"),
        ({"memory": "08g"}, "unparseable"),
        ({"memory": 8}, "is not a string"),
        ({"memory": {"default": "0g"}}, "[sandbox].memory.default"),
        ({"swap": "lots"}, "unparseable"),
        ({"swap": "2 g"}, "unparseable"),
        ({"swap": "00"}, "unparseable"),
        ({"swap": 0}, "is not a string"),
    ]
    for sandbox, needle in cases:
        audit = project_schema.audit_sandbox_table({"sandbox": sandbox})
        assert not audit.is_valid, sandbox
        assert any(needle in f.message for f in audit.findings), (sandbox, audit.findings)

    both = project_schema.audit_sandbox_table({"sandbox": {"memory": "bad", "swap": "worse"}})
    assert not both.is_valid and len(both.findings) == 2


def test_project_sandbox_rejects_invalid_mask_paths() -> None:
    cases = [
        ({"mask_paths": ["/etc"]}, "workspace-relative"),
        ({"mask_paths": ["ok/path", "../outside"]}, "workspace-relative"),
        ({"mask_paths": [".booley"]}, "subtrees"),
        ({"mask_paths": "not-a-list"}, "list of strings"),
    ]
    for sandbox, needle in cases:
        audit = project_schema.audit_sandbox_table({"sandbox": sandbox})
        assert not audit.is_valid, sandbox
        assert any(needle in f.message for f in audit.findings), (sandbox, audit.findings)

    both = project_schema.audit_sandbox_table(
        {"sandbox": {"memory": "bad", "mask_paths": ["/etc"]}}
    )
    assert not both.is_valid and len(both.findings) == 2


@pytest.mark.parametrize(
    ("data", "check_id", "fix"),
    [
        ({"developer": {}}, "config.ignored-table", "delete [developer] from booley.toml"),
        (
            {"jobs": {"max_tickets": 0}},
            "config.ignored-key",
            "delete max_tickets from [jobs] in booley.toml",
        ),
        *(
            (
                {"sandbox": {"dashboard": value}},
                "config.ignored-key",
                "delete dashboard from [sandbox] in booley.toml",
            )
            for value in (False, "invalid")
        ),
    ],
)
def test_ignored_settings_warn_with_a_delete_fix(
    data: dict[str, object], check_id: str, fix: str
) -> None:
    audit = project_schema.audit_ignored_settings(data)

    assert audit.is_valid
    (warning,) = audit.findings
    assert warning.severity is config_common.ConfigFindingSeverity.WARN
    assert warning.check_id == check_id
    assert warning.fix == fix


@pytest.mark.parametrize(
    ("data", "message", "fix"),
    [
        (
            {"worktree": {"chat": "auto"}},
            "booley.toml [worktree].chat was removed and is ignored",
            "delete chat from [worktree] in booley.toml",
        ),
        (
            {"worktree": {"gc_older_than": "7d"}},
            "booley.toml [worktree].gc_older_than was removed and is ignored",
            "delete gc_older_than from [worktree] in booley.toml",
        ),
    ],
)
def test_removed_worktree_keys_warn_with_their_fix(data, message, fix):
    audit = project_schema.audit_ignored_settings(data)
    assert audit.is_valid
    (finding,) = audit.findings
    assert finding.severity is config_common.ConfigFindingSeverity.WARN
    assert (finding.check_id, finding.message, finding.fix) == ("config.ignored-key", message, fix)


def test_jobs_seats_audit_fails_a_malformed_count_naming_the_key() -> None:
    assert project_schema.audit_jobs_table({}).findings == ()
    assert project_schema.audit_jobs_table({"jobs": {"seats": {"vivado": 2}}}).is_valid

    audit = project_schema.audit_jobs_table({"jobs": {"seats": {"vivado": 0}}})

    assert not audit.is_valid
    (finding,) = audit.findings
    assert "[jobs.seats].vivado" in finding.message
    assert "[jobs.seats]" in finding.fix


@pytest.mark.parametrize(
    ("retention", "error"),
    [
        ({"flow_reports_days": 7, "job_logs_days": 14}, None),
        ({"job_logs_days": -1}, "job_logs_days"),
        ({"flow_reports_days": -1}, "flow_reports_days"),
        ({"flow_reports_days": True}, "flow_reports_days"),
        ({"flow_reports_days": "30"}, "flow_reports_days"),
        ({"flow_report_days": 30}, "flow_report_days"),
        ({"build_trees_days": 0}, None),
        ({"build_trees_days": -1}, "build_trees_days must be a whole number"),
    ],
    ids=[
        "valid",
        "job-logs-negative",
        "negative",
        "bool",
        "string",
        "unknown-key",
        "build-trees-zero",
        "build-trees-negative",
    ],
)
def test_retention_table_audit(retention: dict[str, object], error: str | None) -> None:
    data = {"retention": retention}
    assert project_schema.audit_known_tables(data).findings == ()

    audit = project_schema.audit_retention_table(data)

    assert audit.is_valid is (error is None)
    if error is not None:
        (finding,) = audit.findings
        assert finding.severity is config_common.ConfigFindingSeverity.FAIL
        assert error in finding.message
        assert "[retention]" in finding.fix
