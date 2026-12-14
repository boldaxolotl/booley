"""Migrated config diagnostic contracts exercised through owning interfaces."""

from __future__ import annotations

import tomllib
from pathlib import Path
from typing import Any

import pytest

from booley.audit import agent_schema, flow_schema, project_schema
from booley.audit.config_common import ConfigFindingSeverity, ConfigTableAudit
from booley.audit.diagnostic_results import Severity
from booley.config.flow_enablement import FlowConfigError, flow_enabled
from booley.flows.invocation import resolve_timeout_ms
from booley.flows.sim.config import (
    resolve_pre_sim_commands,
    resolve_sim_build_timeout_ms,
    resolve_sim_trace_convert_timeout_ms,
)
from booley.harness.setup import readiness


def _texts(audit: ConfigTableAudit, severity: ConfigFindingSeverity) -> str:
    """Message and fix of every finding of one severity, one per line."""
    return "\n".join(
        f"{finding.message} {finding.fix}"
        for finding in audit.findings
        if finding.severity is severity
    )


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        pytest.param(
            {"flows": {"lint": {"default_target": "lint_core"}}},
            ["[flows.lint].default_target is retired"],
            id="default-target",
        ),
        pytest.param(
            {"flows": {"lint": {"target": "ibex_top#lint"}}},
            ["[flows.lint].target is retired", "Flow calls require an explicit target"],
            id="target",
        ),
        pytest.param(
            {"flows": {"sim": {"selftest": {"good": "main", "bad": "known_bad"}}}},
            ["[flows.sim.selftest] is retired", "bad-overlay"],
            id="selftest",
        ),
        pytest.param({"tools": {"builtin": ["sim"]}}, ["[tools] is retired"], id="tools"),
        pytest.param(
            {"flows": {"custom": ["sim"]}},
            ["[flows].custom is retired", "enabled = false"],
            id="custom",
        ),
        pytest.param(
            {"flows": {"synth": {"flatten": True}}},
            ["Target build input(s): flatten", ".core Target"],
            id="synth-flatten",
        ),
        pytest.param(
            {"flows": {"fpga": {"part": "xc7a35tcsg324-1"}}},
            ["Target build input(s): part", ".core Target"],
            id="fpga-part",
        ),
    ],
)
def test_retired_and_target_owned_flow_settings_fail_with_their_migration(
    data: dict[str, Any], expected: list[str]
) -> None:
    audit = flow_schema.audit_flow_tables(data, ())

    assert not audit.is_valid
    failures = _texts(audit, ConfigFindingSeverity.FAIL)
    for text in expected:
        assert text in failures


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


def test_sim_output_dir_is_retired_without_failing_doctor() -> None:
    """``[flows.sim].output_dir`` never changed a run: Doctor warns once, never fails."""
    audit = flow_schema.audit_flow_tables(
        {"flows": {"sim": {"output_dir": "util/sim"}, "lint": {}, "synth": {}}},
        ("sim", "lint", "synth"),
    )

    assert audit.is_valid
    (finding,) = [f for f in audit.findings if f.severity is ConfigFindingSeverity.WARN]
    assert "[flows.sim].output_dir is retired" in finding.message
    assert finding.check_id == "config.flow-key-retired"
    assert finding.subject == "sim.output_dir"
    assert "delete [flows.sim].output_dir" in finding.fix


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


def test_doctor_reports_every_retired_flow_key_and_a_command_refuses_with_the_first(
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
    assert len(fails) == 2
    assert fails[0].startswith("booley.toml [flows.elab] is retired")
    assert fails[1].startswith("booley.toml [flows.sim].standalone_frontend is retired")
    assert result.project is None
    with pytest.raises(FlowConfigError) as refusal:
        flow_enabled("sim", tmp_path)
    assert str(refusal.value).startswith(fails[0])
    assert "standalone_frontend is retired" not in str(refusal.value)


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
