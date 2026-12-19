"""Migrated config diagnostic contracts exercised through owning interfaces."""

from __future__ import annotations

import tomllib
from pathlib import Path
from typing import Any

import pytest

from booley.audit import agent_schema, flow_schema, project_schema
from booley.audit.config_common import ConfigFindingSeverity, ConfigTableAudit
from booley.audit.diagnostic_results import Severity
from booley.config import (
    agent,
    coverage_waiver_inputs,
    eda,
    feature_flags,
    jobs,
    project_config,
    settings,
)
from booley.config.flow_enablement import FlowConfigError, flow_enabled, flow_enabled_from_config
from booley.core.boundary import BoundaryError
from booley.flows.invocation import resolve_timeout_ms
from booley.flows.sim.config import (
    resolve_pre_sim_commands,
    resolve_sim_build_timeout_ms,
    resolve_sim_trace_convert_timeout_ms,
)
from booley.harness.setup import readiness
from booley.runtime import incontainer_git_identity


def _texts(audit: ConfigTableAudit, severity: ConfigFindingSeverity) -> str:
    """Message and fix of every finding of one severity, one per line."""
    return "\n".join(
        f"{finding.message} {finding.fix}"
        for finding in audit.findings
        if finding.severity is severity
    )


@pytest.mark.parametrize(
    ("data", "flow_names", "expected"),
    [
        pytest.param(
            {"flows": {"sim": {"keep_build_dir": True}}},
            None,
            "unknown key(s)",
            id="sim-keep-build-dir",
        ),
        pytest.param(
            {"flows": {"sim": {"selftest": {"good": "main", "bad": "known_bad"}}}},
            None,
            "unknown key(s)",
            id="sim-selftest",
        ),
        pytest.param(
            {"flows": {"sim": {"sandbox": True}}}, None, "unknown key(s)", id="sim-sandbox"
        ),
        pytest.param(
            {"flows": {"lint": {"target": "ibex_top#lint"}}},
            None,
            "unknown key(s)",
            id="lint-target",
        ),
        pytest.param(
            {"flows": {"lint": {"default_target": "lint_core"}}},
            None,
            "unknown key(s)",
            id="lint-default-target",
        ),
        pytest.param(
            {"flows": {"sim": {"calibration_target": "cal"}}},
            None,
            "unknown key(s)",
            id="sim-calibration-target",
        ),
        pytest.param(
            {"flows": {"sim": {"standalone_frontend": "auto"}}},
            None,
            "unknown key(s)",
            id="sim-standalone-frontend",
        ),
        pytest.param(
            {"flows": {"synth": {"flatten": True}}}, None, "unknown key(s)", id="synth-flatten"
        ),
        pytest.param(
            {"flows": {"fpga": {"part": "xc7a35tcsg324-1"}}},
            None,
            "unknown key(s)",
            id="fpga-part",
        ),
        pytest.param({"flows": {"sim": {"bogus": 1}}}, None, "unknown key(s)", id="sim-bogus"),
        pytest.param(
            {"flows": {"elab": {"x": 1}}},
            ("sim", "lint", "synth"),
            "is not a discovered Flow",
            id="unknown-flow-elab",
        ),
        pytest.param(
            {"flows": {"simulate": {}}},
            ("sim", "lint", "synth"),
            "is not a discovered Flow",
            id="unknown-flow-simulate",
        ),
        pytest.param(
            {"flows": {"bogus": {}}},
            ("sim", "lint", "synth"),
            "is not a discovered Flow",
            id="unknown-flow-bogus",
        ),
    ],
)
def test_unknown_flow_tables_and_keys_fail_validation(
    data: dict[str, Any], flow_names: tuple[str, ...] | None, expected: str
) -> None:
    if flow_names is None:
        audit = flow_schema.audit_flow_tables(data, ())
    else:
        audit = flow_schema.audit_flow_tables(data, (), flow_names=flow_names)

    assert not audit.is_valid
    failures = _texts(audit, ConfigFindingSeverity.FAIL)
    assert expected in failures


@pytest.mark.parametrize(
    ("toml_bytes", "invoke", "exc_type", "match"),
    [
        pytest.param(
            None,
            lambda _root: flow_enabled_from_config(
                "sim", {"flows": {"sim": {"standalone_frontend": "auto"}}}
            ),
            FlowConfigError,
            r"unknown key\(s\)",
            id="flow-standalone-frontend",
        ),
        pytest.param(
            None,
            lambda _root: flow_enabled_from_config(
                "sim", {"flows": {"sim": {"keep_build_dir": True}}}
            ),
            FlowConfigError,
            r"unknown key\(s\)",
            id="flow-keep-build-dir",
        ),
        pytest.param(
            None,
            lambda _root: flow_enabled_from_config("sim", {"flows": {"sim": {"bogus": 1}}}),
            FlowConfigError,
            r"unknown key\(s\)",
            id="flow-bogus",
        ),
        pytest.param(
            None,
            lambda _root: jobs.parse_seat_caps({"jobs": {"max_heavy": 2}}),
            jobs.SeatCapError,
            r"unknown key\(s\)",
            id="jobs-max-heavy",
        ),
        pytest.param(
            None,
            lambda _root: jobs.parse_seat_caps({"jobs": {"max_tickets": 2}}),
            jobs.SeatCapError,
            r"unknown key\(s\)",
            id="jobs-max-tickets",
        ),
        pytest.param(
            None,
            lambda _root: jobs.parse_seat_caps({"jobs": {"bogus": 1}}),
            jobs.SeatCapError,
            r"unknown key\(s\)",
            id="jobs-bogus",
        ),
        pytest.param(
            None,
            lambda _root: jobs.parse_seat_caps({"jobs": "invalid"}),
            jobs.SeatCapError,
            r"\[jobs\] must be a table",
            id="jobs-non-table",
        ),
        pytest.param(
            b'[project]\nname = "demo"\npreflight_checks = ["lint"]\n',
            eda.load_eda_config,
            eda.EdaConfigError,
            r"unknown key\(s\)",
            id="eda-project-preflight-checks",
        ),
        pytest.param(
            b'[project]\nname = "demo"\nbogus = true\n',
            eda.load_eda_config,
            eda.EdaConfigError,
            r"unknown key\(s\)",
            id="eda-project-bogus",
        ),
        pytest.param(
            b'[project]\nname = "demo"\npreflight_checks = ["lint"]\n',
            project_config.project_name,
            BoundaryError,
            r"unknown key\(s\)",
            id="project-name-preflight-checks",
        ),
        pytest.param(
            b'[project]\nname = "demo"\nbogus = true\n',
            project_config.project_name,
            BoundaryError,
            r"unknown key\(s\)",
            id="project-name-bogus",
        ),
        pytest.param(
            b"[submodules]\nbogus = []\n",
            settings.load_submodule_config,
            settings.SubmoduleConfigError,
            r"unknown key\(s\)",
            id="submodules-bogus",
        ),
        pytest.param(
            None,
            lambda _root: feature_flags.parse_enabled_features({"features": {"bogus": True}}),
            feature_flags.FeatureConfigError,
            r"unknown key\(s\)",
            id="features-bogus",
        ),
        pytest.param(
            None,
            lambda _root: jobs.required_seats((), {"jobs": {"max_heavy": 1}}),
            jobs.SeatCapError,
            r"unknown key\(s\)",
            id="jobs-open-source-flow-max-heavy",
        ),
        pytest.param(
            None,
            lambda _root: coverage_waiver_inputs.parse_coverage_waiver_config(
                {"coverage": {"bogus": 1}}
            ),
            ValueError,
            r"unknown key\(s\)",
            id="coverage-bogus",
        ),
        pytest.param(
            None,
            lambda _root: agent.parse_agent_section({"bogus": True}),
            agent.BackendConfigError,
            r"unknown key\(s\)",
            id="agent-bogus",
        ),
        pytest.param(
            None,
            lambda _root: agent.parse_agent_section({"git": {"emali": "dev@example.com"}}),
            agent.BackendConfigError,
            r"unknown key\(s\)",
            id="agent-git-parse-bogus",
        ),
        pytest.param(
            b'[agent.git]\nemali = "dev@example.com"\n',
            lambda root: incontainer_git_identity.load_git_identity(root / ".booley"),
            incontainer_git_identity.GitIdentityError,
            r"unknown key\(s\)",
            id="agent-git-load-bogus",
        ),
    ],
)
def test_runtime_loaders_reject_unknown_keys(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    toml_bytes: bytes | None,
    invoke: Any,
    exc_type: type[Exception],
    match: str,
) -> None:
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    if toml_bytes is not None:
        config_dir = tmp_path / ".booley" / "config"
        config_dir.mkdir(parents=True, exist_ok=True)
        (config_dir / "booley.toml").write_bytes(toml_bytes)
    with pytest.raises(exc_type, match=match):
        invoke(tmp_path)


@pytest.mark.parametrize(
    ("knob", "reader", "non_reader", "value"),
    [
        ("sim_time_grace_s", "sim", "lint", 180),
        ("build_timeout_ms", "sim", "lint", 3_600_000),
        ("trace_convert_timeout_ms", "sim", "lint", 1_800_000),
        ("fail_on_timing_violation", "synth", "lint", True),
        ("timing_report_paths", "synth", "lint", 10),
        ("warnings_as_errors", "lint", "sim", False),
        ("trace_files", "sim", "lint", ["fpu.vcd"]),
        ("output_dir", "synth", "lint", "util/synth"),
        ("pre_run_commands", "sim", "lint", ["make prep CASE=$BOOLEY_TEST_NAME"]),
    ],
)
def test_flow_knob_warns_only_under_a_flow_that_ignores_it(
    knob: str, reader: str, non_reader: str, value: object
) -> None:
    """A knob added to a Flow without a registered reader would be accepted under every Flow."""

    def ignored(flow: str) -> tuple[bool, set[str | None]]:
        audit = flow_schema.audit_flow_table(flow, {knob: value})
        return audit.is_valid, {
            f.subject for f in audit.findings if f.check_id == "config.flow-knob-ignored"
        }

    assert ignored(reader) == (True, set())
    assert ignored(non_reader) == (True, {f"{non_reader}.{knob}"})


_SHARED_KNOB_CASES = [
    pytest.param(knob, "1000", True, id=f"{knob}-valid")
    for knob in ("timeout_ms", "build_timeout_ms", "trace_convert_timeout_ms")
] + [
    pytest.param(knob, value, False, id=f"{knob}-{label}")
    for knob in ("timeout_ms", "build_timeout_ms", "trace_convert_timeout_ms")
    for label, value in (("zero", "0"), ("string", '"1000"'))
]
_SHARED_KNOB_CASES += [
    pytest.param("enabled", "false", True, id="enabled-valid"),
    pytest.param("enabled", '"false"', False, id="enabled-string"),
    pytest.param("pre_run_commands", '["make"]', True, id="pre-run-valid"),
    pytest.param("pre_run_commands", '"make"', False, id="pre-run-string"),
    pytest.param("pre_run_commands", '["make", ""]', False, id="pre-run-empty"),
]


@pytest.mark.parametrize(("knob", "toml_value", "valid"), _SHARED_KNOB_CASES)
def test_doctor_and_the_flow_agree_on_each_shared_knob(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, knob: str, toml_value: str, valid: bool
) -> None:
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    (tmp_path / ".booley" / "config").mkdir(parents=True, exist_ok=True)
    text = f"[flows.sim]\n{knob} = {toml_value}\n"
    (tmp_path / ".booley" / "config" / "booley.toml").write_bytes(text.encode())
    flow_reader = {
        "timeout_ms": lambda: resolve_timeout_ms("sim", tmp_path, None),
        "build_timeout_ms": lambda: resolve_sim_build_timeout_ms(tmp_path),
        "trace_convert_timeout_ms": lambda: resolve_sim_trace_convert_timeout_ms(tmp_path),
        "enabled": lambda: flow_enabled("sim", tmp_path),
        "pre_run_commands": lambda: resolve_pre_sim_commands(tmp_path),
    }[knob]
    refusal: str | None = None
    try:
        flow_reader()
    except ValueError as exc:
        refusal = str(exc)

    audit = flow_schema.audit_flow_tables(tomllib.loads(text), ())
    failures = [item.message for item in audit.findings if item.severity.name == "FAIL"]

    assert (refusal is None) is valid
    assert failures == ([] if valid else [refusal])
    if refusal is not None:
        assert f"[flows.sim].{knob}" in refusal


@pytest.mark.parametrize(
    ("knob", "value", "valid"),
    [
        ("pre_sim_concurrency", "per-target", True),
        ("pre_sim_concurrency", "per-test", True),
        ("pre_sim_concurrency", "bogus", False),
        ("pre_sim_build_access", "immutable", True),
        ("pre_sim_build_access", "legacy-per-test", False),
        ("pre_sim_build_access", "bogus", False),
    ],
)
def test_doctor_and_the_flow_agree_on_each_pre_sim_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, knob: str, value: str, valid: bool
) -> None:
    from booley.flows.sim import config as sim_config

    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    (tmp_path / ".booley" / "config").mkdir(parents=True, exist_ok=True)
    text = f'[flows.sim]\n{knob} = "{value}"\n'
    (tmp_path / ".booley" / "config" / "booley.toml").write_bytes(text.encode())
    resolve = getattr(sim_config, f"resolve_{knob}")
    refusal: str | None = None
    try:
        resolved = resolve(tmp_path)
    except ValueError as exc:
        resolved, refusal = None, str(exc)

    audit = flow_schema.audit_flow_tables(tomllib.loads(text), ())

    if valid:
        assert audit.findings == () and resolved == value
    else:
        assert [item.message for item in audit.findings] == [refusal]
        assert refusal is not None and f"[flows.sim].{knob}" in refusal
    if value == "legacy-per-test":
        assert refusal is not None
        assert "FuseSoC generators" in refusal and "build/pre-sim" in refusal


def test_sim_output_dir_warns_as_ignored_flow_knob() -> None:
    """``[flows.sim].output_dir`` is a synth-only knob: Doctor warns as ignored, never fails."""
    audit = flow_schema.audit_flow_tables(
        {"flows": {"sim": {"output_dir": "util/sim"}, "lint": {}, "synth": {}}},
        ("sim", "lint", "synth"),
    )

    assert audit.is_valid
    (finding,) = [f for f in audit.findings if f.severity is ConfigFindingSeverity.WARN]
    assert "[flows.sim].output_dir" in finding.message
    assert finding.check_id == "config.flow-knob-ignored"
    assert finding.subject == "sim.output_dir"


def test_windows_rejects_host_provisioning_during_config_audit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from booley.eda.provisioning import configuration as eda_config

    monkeypatch.setattr(eda_config.sys, "platform", "win32")

    audit = project_schema.audit_eda_config({"eda": {"vivado": {"provisioning": "host"}}})

    assert not audit.is_valid
    assert "host provisioning is unsupported on Windows" in _texts(
        audit, ConfigFindingSeverity.FAIL
    )


@pytest.mark.parametrize(
    ("data", "valid", "expected"),
    [
        pytest.param({"agent": {"provider": "cluade"}}, False, ["'cluade'"], id="typo"),
        pytest.param({"agent": "claude"}, False, ["[agent] must be a table"], id="not-a-table"),
        pytest.param(
            {"agent": {"provider": "codex"}, "models": {"coverage_analyst": "gpt-6.1-sol"}},
            False,
            ['reviewer = "gpt-6.1-sol"'],
            id="retired-codex-provider",
        ),
        pytest.param({}, True, [], id="absent"),
        pytest.param({"agent": {}}, True, [], id="empty"),
        pytest.param(
            {"agent": {"auth": "api_key"}}, True, ["booley.toml [agent] auth: api_key"], id="auth"
        ),
        pytest.param(
            {"agent": {"clis": ["codex"], "default": "claude"}},
            False,
            ['coverage_analyst = "gpt-6.1-sol"'],
            id="clis-without-claude",
        ),
        pytest.param(
            {"agent": {"clis": ["claude", "codex"], "default": "claude"}},
            True,
            ["booley.toml uses retired [agent] clis, default, which Booley ignores"],
            id="retired-claude-keys",
        ),
    ],
)
def test_agent_table_fails_only_a_present_and_wrong_value(
    data: dict[str, Any], valid: bool, expected: list[str]
) -> None:
    """Only a present wrong value fails; retired CLI keys that keep Specialists on Claude
    only warn, and the warning names each key to delete."""
    audit = agent_schema.audit_agent_table(data)

    assert audit.is_valid is valid
    messages = [finding.message for finding in audit.findings]
    assert len(messages) == len(expected)
    for text, message in zip(expected, messages, strict=True):
        assert text in message
    for finding in audit.findings:
        if finding.severity is ConfigFindingSeverity.WARN:
            assert (finding.check_id, finding.fix) == (
                "config.ignored-key",
                "delete [agent] clis, default",
            )
        elif finding.severity is ConfigFindingSeverity.FAIL and "retired" in finding.message:
            assert "add the [models] lines above" in finding.fix


def test_doctor_reports_unknown_flow_tables_and_keys_and_runtime_refuses_unknown_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    booley_dir = tmp_path / ".booley"
    (booley_dir / "config").mkdir(parents=True, exist_ok=True)
    (booley_dir / "config" / "booley.toml").write_bytes(
        b'[flows.elab]\nx = 1\n[flows.sim]\nstandalone_frontend = "auto"\n'
    )

    result = readiness.load_project(tmp_path)

    fails = [f.message for f in result.report.findings if f.severity is Severity.FAIL]
    assert any("[flows.elab]: 'elab' is not a discovered Flow" in msg for msg in fails)
    assert any("[flows.sim] has unknown key(s): standalone_frontend" in msg for msg in fails)
    assert result.project is None
    with pytest.raises(
        FlowConfigError, match=r"\[flows\.sim\] has unknown key\(s\): standalone_frontend"
    ):
        flow_enabled("sim", tmp_path)


def test_doctor_fails_on_retired_protected_inputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    booley_dir = tmp_path / ".booley"
    (booley_dir / "config").mkdir(parents=True, exist_ok=True)
    toml_path = booley_dir / "config" / "booley.toml"
    base_toml = '[project]\nname = "demo"\n[flows.sim]\n[flows.lint]\n[flows.synth]\n'
    toml_path.write_bytes(
        b'[project]\nname = "demo"\nprotected_inputs = []\n'
        b"[flows.sim]\n[flows.lint]\n[flows.synth]\n"
    )

    result = readiness.load_project(tmp_path)

    assert result.project is None
    fails = [f for f in result.report.findings if f.severity is Severity.FAIL]
    assert len(fails) == 1
    assert "[project].protected_inputs" in fails[0].message
    assert "retired" in fails[0].message
    assert "delete" in (fails[0].fix or "")

    toml_path.write_bytes(base_toml.encode("utf-8"))
    clean = readiness.load_project(tmp_path)

    assert clean.project is not None
    assert [f for f in clean.report.findings if f.severity is Severity.FAIL] == []
