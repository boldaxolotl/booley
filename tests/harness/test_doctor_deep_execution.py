"""Applicable execution is required even when health warnings are waived."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import tempfile
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import booley
from booley.audit.diagnostic_results import DiagnosticReport, Severity
from booley.config import agent as agent_config
from booley.core import booley_dir_parts, doctor_selftest
from booley.core.models import AgentResult
from booley.harness import doctor, doctor_shared
from booley.harness import doctor_deep as deep
from booley.harness.doctor_check_reports import DoctorReportFolders
from booley.runtime import auth_token, health, sandbox_resources
from booley.runtime.agents import UsageLimitError
from booley.runtime.agents._policy import model_unavailable_error
from booley.runtime.runtime_context import RuntimeLocation
from booley.runtime.session import SANDBOX_IMAGE_ID_ENV, session_runtime
from tests.agent_call_fake import install_agent
from tests.booley_checkouts_support import LAYOUTS, linked_worktree
from tests.docker_cli_guard import route_bounded_capture_through_subprocess_run
from tests.flows.sim.test_verilator_build_reuse_record import flow_project
from tests.harness.doctor_environment_support import use_real_developer_probes
from tests.harness.doctor_host_support import answer_doctor_commands, serve_healthy_doctor_host
from tests.harness.doctor_run_support import (
    git_init,
    run_doctor,
    runtime_setup,
    script_flow,
    seed_sandbox_files,
    write_project,
)
from tests.harness.git_support import git_stdout
from tests.harness.test_doctor_selftest_builtin import _write_sim_bad_report
from tests.sandbox_venue_fake import place
from tests.signin_text import SIGN_IN


@pytest.fixture(autouse=True)
def _doctor_probes_use_subprocess_run(monkeypatch: pytest.MonkeyPatch) -> None:
    """This module fakes the doctor probes through ``subprocess.run``."""
    route_bounded_capture_through_subprocess_run(monkeypatch, doctor)


__all__ = ["flow_project"]

IMAGE = "sha256:" + "a" * 64
_RELATIVE_WORKTREES = "worktree.useRelativePaths"


# The test below runs a real Simulation Flow in-process for each Doctor Flow command, at
# the `_run_flow_audit` seam: a whole Doctor run would also launch lint, synth, core
# resolution and the agent probes, which have no in-process stand-in.
def _doctor_sim_project(flow_project, sim=""):
    import tomllib

    from booley.harness.setup.readiness import ProjectAudit

    data = flow_project / ".booley"
    config = data / "config" / "booley.toml"
    config.write_text(
        f"[flows.sim]\nenabled=true\n{sim}[flows.lint]\nenabled=false\n"
        "[flows.synth]\nenabled=false\n[flows.fpga]\nenabled=false\n"
    )
    core = flow_project / "demo.core"
    core.write_text(
        core.read_text().replace(
            "      tool: verilator", "      tool: verilator\n      booley: {doctor: [sim]}"
        )
    )
    git_init(flow_project)
    git_init(data)
    return ProjectAudit(flow_project, data, tomllib.loads(config.read_text()), "sim")


def _real_simulation_transport(monkeypatch, flow_project, data):
    from pathlib import Path

    from booley.flows.sim.flow import SimulateFlow

    real_run = subprocess.run
    executions = []

    def run(argv, **kwargs):
        if "booley.flows.sim" not in argv:
            return real_run(argv, **kwargs)
        values = list(argv[argv.index("booley.flows.sim") + 1 :])
        emitted = Path(values[values.index("--report-dir") + 1])
        assert emitted.is_relative_to(data)
        assert values[values.index("--work-dir") + 1] == str(flow_project)
        with monkeypatch.context() as scoped:
            for name, value in dict(kwargs.get("env", {})).items():
                scoped.setenv(name, value)
            outcome = SimulateFlow().execute_cli(values).outcome
        executions.append(outcome)
        return subprocess.CompletedProcess(argv, outcome.exit_code, outcome.report_text, "")

    monkeypatch.setattr(doctor.subprocess, "run", run)
    return executions


@pytest.mark.parametrize("run_cwd", ["missing", "existing-literal", "templated"])
def test_plain_doctor_sim_dry_run_checks_literal_run_cwd(
    flow_project, tmp_path, monkeypatch, run_cwd, capsys
):
    from booley.presentation import colors

    configured = "runs/{attempt}" if run_cwd == "templated" else "run"
    audit = _doctor_sim_project(flow_project, sim=f'run_cwd = "{configured}"\n')
    if run_cwd == "existing-literal":
        (flow_project / "run").mkdir()
    _real_simulation_transport(monkeypatch, flow_project, flow_project / ".booley")
    reporter = doctor_shared.Reporter.create()
    folders = DoctorReportFolders(flow_project / ".booley", flow_project)
    doctor._run_flow_audit(
        audit,
        folders,
        reporter.pass_,
        reporter.note_,
        reporter.warn_,
        reporter.skip_,
        reporter.fail_,
        _diagnostics=reporter.diagnostics,
    )
    folders.close()
    output = colors.strip_ansi(capsys.readouterr().out)
    if run_cwd == "missing":
        assert "✗  sim dry-run [sim] failed with exit 2" in output
        assert "literal run directory must already exist" in output
        assert "sim.run-cwd-missing" in {item.check_id for item in reporter.findings}
    else:
        assert "✓  sim dry-run [sim] passed" in output
        assert "sim dry-run [sim] failed" not in output


def _project(root):
    directory = write_project(root, seed_interactive=False)
    return SimpleNamespace(
        project_root=root,
        booley_dir=directory,
        common_booley_dir=directory,
        booley_toml={"flows": {}},
    )


def _sandbox_project(root, monkeypatch, build=None):
    """A Project (from *build*) in a real Git repository, in a Sandbox that answers as healthy."""
    git_init(root)
    project = (build or _project)(root)
    seed_sandbox_files(root)
    serve_healthy_doctor_host(monkeypatch, root)
    return project


def _deep_run(project, *, skip_agents=False):
    """A whole deep Doctor run that records its attempt; return the result and the record."""
    result = run_doctor(
        project.project_root, deep=True, skip_agent_checks=skip_agents, record_clean=True
    )
    return result, deep.load_deep_record(project.booley_dir)


def test_missing_targets_are_incomplete_even_without_health_warning(tmp_path, monkeypatch):
    project = _sandbox_project(tmp_path, monkeypatch)
    # No Target carries a `doctor:` marker, and the optional FPGA Flow is configured.
    core = tmp_path / "unit.core"
    core.write_bytes(re.sub(rb", booley: \{[^}]*\}", b"", core.read_bytes()))
    config = project.booley_dir / "config" / "booley.toml"
    config.write_text(config.read_text(encoding="utf-8") + "\n[flows.fpga]\n", encoding="utf-8")

    result, record = _deep_run(project)

    assert {
        "sim.doctor-targets",
        "lint.doctor-targets",
        "synth.doctor-targets",
        "fpga.doctor-targets",
        "sim.selftest.good",
        "lint.selftest.bad",
    } <= set(record.reasons)
    skipped = [f.message for f in result.findings if "no Doctor Target selected" in f.message]
    assert skipped == [
        f"{flow} deep check skipped - no Doctor Target selected"
        for flow in ("sim", "lint", "synth", "fpga")
    ]


@pytest.mark.parametrize(
    ("image", "skip_agents", "reasons"),
    [
        ("", False, {"image-identity-unavailable"}),
        ("not-an-image-id", False, {"image-identity-unavailable"}),
        (IMAGE, False, set()),
        (IMAGE, True, {"agent-checks"}),
    ],
    ids=["no-image", "bad-image", "clean", "agents-skipped"],
)
def test_deep_attempt_names_what_it_could_not_qualify(
    tmp_path, monkeypatch, image, skip_agents, reasons
):
    """The Sandbox's own image identity and the omitted agent checks decide what a run qualifies.

    Inside the Sandbox the image ID comes from its environment and the Booley version is
    this interpreter's, so a version mismatch cannot arise.
    """
    project = _sandbox_project(tmp_path, monkeypatch)
    monkeypatch.setenv(SANDBOX_IMAGE_ID_ENV, image)

    _result, record = _deep_run(project, skip_agents=skip_agents)

    named = {
        "booley-version-mismatch",
        "image-identity-unavailable",
        "sandbox-version-unavailable",
        "agent-checks",
    }
    assert named & set(record.reasons) == reasons
    assert ("developer-probe" in record.reasons) is skip_agents
    assert record.image_id == (IMAGE if image == IMAGE else None)
    assert record.booley_version == booley.__version__


def test_agent_checks_run_only_the_agent_calls_over_the_same_config(tmp_path, monkeypatch, capsys):
    """``--agent-checks`` runs no Flow and accepts the digest the skipping run recorded."""
    project = _sandbox_project(tmp_path, monkeypatch)
    monkeypatch.setenv(SANDBOX_IMAGE_ID_ENV, IMAGE)
    _result, skipped = _deep_run(project, skip_agents=True)
    assert skipped.config_digest
    # A test host lacks the EDA tools, so the skipping run is staged as otherwise clean.
    reasons = ("agent-checks", "developer-probe", "model-access")
    earlier = replace(skipped, outcome=deep.DeepOutcome.INCOMPLETE, reasons=reasons)
    assert deep.record_deep_attempt(project.booley_dir, earlier)
    launches = script_flow(monkeypatch, "sim", lambda *_args: None)
    review = booley_dir_parts.UPGRADE_REVIEW.under(project.booley_dir)
    review.write_bytes(review.read_bytes() + b"\n")  # as acknowledging it would
    capsys.readouterr()

    run_doctor(tmp_path, agent_checks=True, record_clean=True)

    output = capsys.readouterr().out
    assert launches == []
    assert "Specialist provider live authorization check completed successfully" in output
    assert "agent checks alone cannot complete" not in output
    config = project.booley_dir / "config" / "booley.toml"
    config.write_text(config.read_text(encoding="utf-8") + "\n# edited\n", encoding="utf-8")
    assert deep.record_deep_attempt(project.booley_dir, earlier)
    run_doctor(tmp_path, agent_checks=True, record_clean=True)
    assert "configuration changed since the last deep run" in capsys.readouterr().out


# sha256(selector)[:16], the stable completeness identifier Doctor requires per Target.
_SIM_OK_ID = "core.resolve.1527659c7ec1081d"
_SIM_BAD_ID = "core.resolve.6febf8d38b2fe65d"


def _core_resolution_project(root):
    """A Project whose Doctor selects ``sim_ok`` and ``sim_bad`` but not ``sim_vendor``."""
    project = _project(root)
    selected = "flow: sim\n    flow_options: {tool: verilator, booley: {doctor: [sim]}}\n"
    unselected = "flow: sim\n    flow_options: {tool: verilator}\n"
    shape = "    filesets: [rtl, tb]\n    toplevel: tb\n"
    (root / "unit.core").write_bytes(
        (
            "CAPI=2:\nname: ::unit:0\nfilesets:\n"
            "  rtl:\n    files:\n      - rtl/dut.sv: {file_type: systemVerilogSource}\n"
            "  tb:\n    files:\n      - tb/tb.sv: {file_type: systemVerilogSource}\n"
            "    tags: [tb]\ntargets:\n"
            f"  sim_ok:\n    {selected}{shape}"
            f"  sim_bad:\n    {selected}{shape}"
            f"  sim_vendor:\n    {unselected}{shape}"
        ).encode()
    )
    return project


def test_core_resolution_requires_and_completes_one_identifier_per_selected_target(
    tmp_path, monkeypatch
):
    """Deep completeness names exactly the selected Targets and completes each verdict."""
    project = _sandbox_project(tmp_path, monkeypatch, _core_resolution_project)
    payloads = []

    def answer(argv, _env):
        if "[[CORE_RESOLVE_JSON]]" not in argv[-2]:
            return None
        payload = json.loads(argv[-1])
        payloads.append([item["selector"] for item in payload])
        verdicts = [
            {"selector": item["selector"], "ok": item["selector"] == "sim_ok", "err": "no"}
            for item in payload
        ]
        out = "[[CORE_RESOLVE_JSON]]" + json.dumps(verdicts)
        return subprocess.CompletedProcess(argv, 0, out, "")

    answer_doctor_commands(monkeypatch, answer)
    result, record = _deep_run(project)

    rows = {(f.severity.value, f.message) for f in result.findings if ".core" in f.message}
    assert payloads == [["sim_bad", "sim_ok"]], "the unselected Target is never resolved"
    assert {
        ("pass", ".core Target 'sim_ok' resolves"),
        ("fail", ".core Target 'sim_bad' fails to resolve"),
    } <= rows
    assert {_SIM_OK_ID, _SIM_BAD_ID}.isdisjoint(record.reasons)
    (sim_bad,) = [
        f for f in result.findings if f.message == ".core Target 'sim_bad' fails to resolve"
    ]
    assert (sim_bad.check_id, sim_bad.subject) == ("core.resolve", "sim_bad")
    assert "core.resolve" in record.reasons


_MODEL_CONFIG = """
[agent]
auth = "subscription"

[models]
reviewer = "gpt-6-astra"
coverage_analyst = "claude-opus-5-5"
"""
_MODEL_LIST_CONFIG = _MODEL_CONFIG.replace(
    '"gpt-6-astra"', '["claude-opus-5-5", "gpt-6-luna"]'
).replace(
    'coverage_analyst = "claude-opus-5-5"', 'coverage_analyst = ["claude-opus-5-5", "gpt-6-luna"]'
)
_INTERNAL = "claude-sonnet-5-5"
_ACCEPTED = AgentResult(input_tokens=5, output_tokens=1, cost_usd=0.001)


def _model_probe_run(
    tmp_path,
    monkeypatch,
    request,
    *,
    config=_MODEL_CONFIG,
    refused=(),
    failing=(),
    gateway=False,
    scratch_gone=False,
    logged_in=("claude", "codex"),
):
    """A whole deep Doctor run in the Sandbox whose Specialists run on the models in *config*.

    reviewer on Codex (gpt-6-astra) and coverage_analyst on Claude (claude-opus-5-5); the
    internal model (claude-sonnet-5-5) runs the provider probe first. The provider *refuses* the
    models in *refused* as the backends do and fails the calls on those in *failing*. With
    *scratch_gone* the temp directory vanishes after the provider probe, before any other probe.
    Returns the result, the model probes' models, every agent call and the deep record.
    """
    git_init(tmp_path)
    runtime_setup(tmp_path, monkeypatch)
    booley_dir = tmp_path / ".booley"
    toml = booley_dir / "config" / "booley.toml"
    # The fixture's own `[agent]` table would duplicate the one in *config*.
    base = toml.read_text(encoding="utf-8").replace('[agent]\nauth = "subscription"\n', "")
    toml.write_text(base + config, encoding="utf-8")
    for name in (
        "BOOLEY_PRIMARY_AUTH",
        "BOOLEY_PRIMARY_PROVIDER",
        "BOOLEY_GATEWAY_MODEL",
        "BOOLEY_GATEWAY_EFFORT",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(  # boundary: host login credential files
        auth_token, "cli_logged_in", lambda cli, *_a, **_kw: cli in logged_in
    )
    # An issued Sandbox: it offers both Agent CLIs, Claude first.
    monkeypatch.setenv("BOOLEY_AGENT_APP", "claude")
    codex_policy = "gateway" if gateway else "subscription"
    monkeypatch.setenv("BOOLEY_AGENT_CLIS", f"claude=subscription,codex={codex_policy}")
    if gateway:
        monkeypatch.setenv("BOOLEY_PRIMARY_AUTH", "gateway")
        monkeypatch.setenv("BOOLEY_GATEWAY_URL", "https://gateway.example/v1")
        monkeypatch.setenv("BOOLEY_GATEWAY_TOKEN", "SYNTHETIC_GATEWAY_TOKEN")
    agent_config.set_agent_settings(None)
    request.addfinalizer(lambda: agent_config.set_agent_settings(None))

    answered: list[str] = []

    def answer(params):
        answered.append(params.model)
        if scratch_gone and len(answered) == 1:
            monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "gone"))
        if params.model in refused:
            raise model_unavailable_error(params.model, params.agent_cli, "raw provider body")
        if params.model in failing:
            raise RuntimeError("boom")
        return _ACCEPTED

    use_real_developer_probes(monkeypatch)
    calls = install_agent(monkeypatch, answer).calls
    result, record = _deep_run(SimpleNamespace(project_root=tmp_path, booley_dir=booley_dir))
    probed = [call.model for call in calls if call.label == "doctor-model-probe"]
    return result, probed, calls, record


def _messages(result, severity, text):
    return [f.message for f in result.findings if f.severity is severity and text in f.message]


@pytest.mark.parametrize(
    ("row", "probed", "failures", "incomplete"),
    [
        ("accepted", ["claude-opus-5-5", "claude-sonnet-5-5", "gpt-6-astra"], [], ()),
        (
            "refused",
            ["claude-opus-5-5", "claude-sonnet-5-5", "gpt-6-astra"],
            [
                (
                    "codex provider refused model 'gpt-6-astra'",
                    "`[models] reviewer`",
                    "Protected Input",
                )
            ],
            (),
        ),
        (
            "internal-refused",
            ["claude-sonnet-5-5", "gpt-6-astra"],
            [(_INTERNAL, "[models] coverage_analyst")],
            ("developer-probe",),
        ),
        ("provider-probe-failed", ["claude-sonnet-5-5"], [], ("developer-probe", "model-access")),
        (
            "model-probe-failed",
            None,
            [("probe could not complete a trivial call: model probe failed: boom",)],
            ("model-access",),
        ),
        ("gateway", ["claude-opus-5-5", "claude-sonnet-5-5"], [], ()),
        ("scratch-unusable", ["claude-sonnet-5-5"], [], ("model-access",)),
        ("codex-only", ["gpt-6-luna", "gpt-6.1-sol"], [], ()),
    ],
    ids=[
        "accepted",
        "refused",
        "internal-refused",
        "provider-probe-failed",
        "model-probe-failed",
        "gateway",
        "scratch-unusable",
        "codex-only",
    ],
)
def test_deep_probes_each_specialist_model(
    tmp_path, monkeypatch, request, row, probed, failures, incomplete
):
    config = '[agent]\nauth = "subscription"\n' if row == "codex-only" else _MODEL_CONFIG
    logged_in = ("codex",) if row == "codex-only" else ("claude", "codex")
    refused, failing = (), ()
    if row == "refused":
        refused = ("gpt-6-astra",)
    elif row == "internal-refused":
        # coverage_analyst runs on the internal model, so its key is the one a refusal names.
        config, refused = (
            _MODEL_CONFIG.replace('"claude-opus-5-5"', f'"{_INTERNAL}"'),
            (_INTERNAL,),
        )
    elif row == "provider-probe-failed":
        failing = (_INTERNAL,)
    elif row == "model-probe-failed":
        failing = ("claude-opus-5-5", "gpt-6-astra")
    result, seen, calls, record = _model_probe_run(
        tmp_path,
        monkeypatch,
        request,
        config=config,
        refused=refused,
        failing=failing,
        gateway=row == "gateway",
        scratch_gone=row == "scratch-unusable",
        logged_in=logged_in,
    )

    # The provider probe runs the internal model; every other model gets one call.
    if probed is None:
        assert len(seen) == 2, "a failed model probe spends nothing more"
    else:
        assert sorted(seen) == probed
    assert len(calls) == len(seen)
    assert not [f for f in result.findings if "peak RSS" in f.message]
    assert {"developer-probe", "model-access"} & set(record.reasons) == set(incomplete)
    found = [f for f in result.findings if f.severity is Severity.FAIL and "model" in f.message]
    assert len(found) == len(failures)
    for finding, texts in zip(found, failures, strict=True):
        assert all(text in finding.message for text in texts)
    if row == "internal-refused":
        assert "check agent auth" not in found[0].fix
    if row in {"provider-probe-failed", "internal-refused"}:
        probe_fails = [
            f
            for f in result.findings
            if f.severity is Severity.FAIL
            and ("Specialist provider probe" in f.message or _INTERNAL in f.message)
        ]
        assert [(f.check_id, f.subject) for f in probe_fails] == [("agent.developer-probe", None)]
        assert "agent.developer-probe" in record.reasons
        assert "unidentified-failure" not in record.reasons
    if row in {"refused", "model-probe-failed"}:
        expected_subject = "gpt-6-astra" if row == "refused" else seen[1]
        assert [(f.check_id, f.subject) for f in found] == [
            ("agent.model-access", expected_subject)
        ]
        assert "agent.model-access" in record.reasons
        assert "unidentified-failure" not in record.reasons
    if row == "scratch-unusable":
        # No model call was made, so the probe skips and stops instead of failing.
        assert len(_messages(result, Severity.SKIP, "probe skipped - model probe failed")) == 1
    if row == "accepted":
        passed = " ".join(_messages(result, Severity.PASS, "accepted by the provider"))
        assert "gpt-6-astra accepted by the provider ([models] reviewer)" in passed
        assert "claude-opus-5-5 accepted by the provider ([models] coverage_analyst)" in passed


@pytest.mark.parametrize(
    ("row", "logged_in", "refused", "probed"),
    [
        ("first-accepted", ("claude", "codex"), (), ["claude-opus-5-5"]),
        (
            "refused-falls-back",
            ("claude", "codex"),
            ("claude-opus-5-5",),
            ["claude-opus-5-5", "gpt-6-luna"],
        ),
        # The provider probe already called gpt-6-luna, the launch CLI's internal model.
        ("no-login-falls-back", ("codex",), (), []),
        (
            "none-works",
            ("claude", "codex"),
            ("claude-opus-5-5", "gpt-6-luna"),
            ["claude-opus-5-5", "gpt-6-luna"],
        ),
        ("probe-failed", ("claude", "codex"), (), ["claude-opus-5-5"]),
    ],
    ids=[
        "first-accepted",
        "refused-falls-back",
        "no-login-falls-back",
        "none-works",
        "probe-failed",
    ],
)
def test_deep_probes_each_model_list_entry(
    tmp_path, monkeypatch, request, row, logged_in, refused, probed
):
    """A Specialist's model list passes on its first entry, warns on a fallback, fails with none."""
    result, seen, _calls, record = _model_probe_run(
        tmp_path,
        monkeypatch,
        request,
        config=_MODEL_LIST_CONFIG,
        refused=refused,
        failing=("claude-opus-5-5",) if row == "probe-failed" else (),
        logged_in=logged_in,
    )

    # The provider probe's internal model, then one probe per entry serving both lists.
    internal = "gpt-6-luna" if logged_in == ("codex",) else _INTERNAL
    assert seen == [internal, *probed]
    assert ("model-access" in record.reasons) is (row == "probe-failed")
    names = ("reviewer", "coverage_analyst")
    warnings = _messages(result, Severity.WARN, "Specialist model list for")
    failures = _messages(result, Severity.FAIL, "No model in")
    passes = " ".join(_messages(result, Severity.PASS, "Specialist model list for"))
    if row == "first-accepted":
        assert not warnings + failures
        for name in names:
            assert f"Specialist model list for [models] {name}: claude-opus-5-5 accepted" in passes
    elif row == "none-works":
        assert not warnings
        (reviewer,) = [f for f in failures if "`[models] reviewer`" in f]
        assert "No model in `[models] reviewer` could run" in reviewer
        assert "'claude-opus-5-5' (refused by the provider)" in reviewer
        assert "'gpt-6-luna' (refused by the provider)" in reviewer
        assert len(failures) == 2
        assert "agent.model-fallback" in record.reasons
        assert "unidentified-failure" not in record.reasons
    elif row == "probe-failed":
        assert not warnings
        assert not failures
        probe_fails = [
            f
            for f in result.findings
            if f.severity is Severity.FAIL and "could not complete a trivial call" in f.message
        ]
        assert [(f.check_id, f.subject) for f in probe_fails] == [
            ("agent.model-access", "claude-opus-5-5")
        ]
        assert "agent.model-access" in record.reasons
        assert "unidentified-failure" not in record.reasons
    else:
        why = (
            "refused by the provider"
            if row == "refused-falls-back"
            else "Agent CLI claude is not logged in"
        )
        assert len(warnings) == 2
        assert not failures
        fixes = [f.fix for f in result.findings if f.check_id == "agent.model-fallback"]
        assert (
            fixes
            == [
                f"sign in to the Agent CLI of the first entry ({SIGN_IN['claude']})"
                " or choose a model the account can use"
            ]
            * 2
        )
        for warning in warnings:
            assert "falls back to gpt-6-luna" in warning
            assert f"claude-opus-5-5 ({why})" in warning


@pytest.mark.parametrize("auth", ["api_key", "gateway"])
def test_fallback_advice_names_no_booley_ui_location_off_subscription(auth):
    settings = agent_config.AgentSettings(auth={"claude": auth})

    advice = doctor._first_entry_login_advice(settings, "claude-opus-5-5")

    assert advice == "log in to the Agent CLI of the first entry"


@pytest.mark.parametrize("early", ["scheduled", "changed", "quiet"])
def test_session_up_reports_deep_once_through_all_health_branches(
    tmp_path, monkeypatch, capsys, early
):
    from booley.harness import session_cmd

    # The Sandbox start and the three health reads below are replaced because the session step
    # reaches them only through Docker and the host's health log, which a test cannot provide.
    monkeypatch.setattr(
        session_runtime,
        "ensure",
        lambda *_args, **_kw: session_runtime.EnsureResult("sandbox", True),
    )
    monkeypatch.setattr(
        health, "due_reason", lambda _: "plain expired" if early == "scheduled" else None
    )
    healthy = health.HealthSnapshot(DiagnosticReport(), "clean", tmp_path / "last.log", None)
    monkeypatch.setattr(
        health,
        "consume_changed_snapshot",
        lambda *_args, **_kw: healthy if early == "changed" else None,
    )
    observe = Mock(
        return_value=deep.evaluate_deep_status(None, version=booley.__version__, image_id=IMAGE)
    )
    monkeypatch.setattr(deep, "observe_deep_status", observe)
    # Private: `main()` would resolve the host Session context through Docker first, so the test
    # enters the session step directly, as `tests/harness/test_booley.py` does.
    assert session_cmd._session_up(argparse.Namespace(), tmp_path) == 0
    assert capsys.readouterr().out.count("deep Doctor due:") == 1
    observe.assert_called_once_with(tmp_path, container="sandbox")


def _qualification_project(tmp_path, monkeypatch, policy, missing, health_failure, data_policy):
    import tomllib

    from booley.harness.setup import readiness

    git_init(tmp_path)
    directory = write_project(tmp_path, seed_interactive=False)
    # Select exactly one real Simulation Target and exclude unrelated Flow families.
    core = tmp_path / "unit.core"
    core.write_text(core.read_text().split("  lint_fast:")[0])
    config = tomllib.loads((directory / "config" / "booley.toml").read_text())
    config["flows"]["lint"]["enabled"] = False
    config["flows"]["synth"]["enabled"] = False
    config["flows"]["sim"]["enabled"] = True
    audit = readiness.ProjectAudit(tmp_path, directory, config, "sim_fast")
    overlay = directory / "config" / "selftest" / "sim" / "bad-overlay"
    overlay.mkdir(parents=True)
    (overlay / "bad.sv").write_text("invalid fixture for boundary transport\n")
    # A fresh repository leaves the policy unset, which is the `None` row.
    if policy is not None:
        git_stdout(tmp_path, "config", "--local", _RELATIVE_WORKTREES, policy)
    if data_policy is not None:
        git_init(directory)
        git_stdout(directory, "config", "--local", _RELATIVE_WORKTREES, data_policy)
    place(monkeypatch, RuntimeLocation.ISSUED_SANDBOX)
    route_bounded_capture_through_subprocess_run(monkeypatch, readiness)
    # A qualifying (SUCCESS) outcome needs a clean run, and a whole Sandbox run on a test host
    # always reports the Sandbox Image's missing files and EDA tools. So these phases are replaced:
    # the outcome then reflects only the deep checks under test.
    monkeypatch.setattr(doctor, "_run_project_phase", lambda *_args, **_kw: audit)

    def health(_project, _folders, reporter, _progress):
        if health_failure:
            reporter.fail_("unrelated project health failed", "repair project")

    monkeypatch.setattr(doctor, "_run_flow_and_core_phase", health)
    # boundary: the Sandbox resource owner reads the test host's cgroup limit and meminfo.
    monkeypatch.setattr(
        sandbox_resources, "inspect_sandbox_resources", lambda _request: DiagnosticReport(())
    )
    for name in (
        "_run_container_checks",
        "_run_mcp_checks",
        "_run_t3_code_checks",
        "_run_project_checks",
    ):
        monkeypatch.setattr(doctor, name, lambda *_args, **_kw: None)
    monkeypatch.setenv("BOOLEY_SANDBOX_IMAGE_ID", IMAGE)

    def answer_call(_params):
        if missing == "developer":
            # A hit usage cap is the agent error that skips the probe instead of failing Doctor.
            raise UsageLimitError("usage cap reached", "claude")
        return AgentResult(input_tokens=1, output_tokens=1)

    install_agent(monkeypatch, answer_call)
    return audit


def _qualification_transport(monkeypatch, missing, project):
    commands = []

    def answer(argv, env):
        if argv[:2] == ["git", "--version"]:
            return subprocess.CompletedProcess(argv, 0, "git version 2.53.0\n", "")
        if argv[0] == "git":
            return None  # the Project lives in a real repository
        if len(argv) > 2 and argv[1] == "-c" and "[[CORE_RESOLVE_JSON]]" in argv[2]:
            commands.append("core")
            if missing == "core":
                return subprocess.CompletedProcess(argv, 0, "malformed core result", "")
            payload = json.loads(argv[-1])
            verdicts = [{"selector": item["selector"], "ok": True} for item in payload]
            return subprocess.CompletedProcess(
                argv, 0, "[[CORE_RESOLVE_JSON]]" + json.dumps(verdicts), ""
            )
        if "booley.flows.sim" in argv:
            kind = env.get(doctor_selftest.INTERNAL_KIND_ENV)
            commands.append(kind or "smoke")
            if kind == "bad":
                _write_sim_bad_report(argv, project=project)
            return subprocess.CompletedProcess(
                argv,
                1 if kind == "bad" else 0,
                "[SIM_RESULT] FAILED" if kind == "bad" else "[SIM_RESULT] PASSED",
                "",
            )
        raise AssertionError(f"unexpected external command: {argv}")

    answer_doctor_commands(monkeypatch, answer)
    return commands


@pytest.mark.parametrize(
    "policy,missing,health_failure,data_policy,expected",
    [
        ("true", None, False, None, deep.DeepOutcome.SUCCESS),
        ("true", None, False, "false", deep.DeepOutcome.SUCCESS),
        ("false", None, False, None, deep.DeepOutcome.FAILED),
        (None, None, False, None, deep.DeepOutcome.FAILED),
        ("true", "developer", False, None, deep.DeepOutcome.INCOMPLETE),
        ("true", "core", False, None, deep.DeepOutcome.FAILED),
        ("true", None, True, None, deep.DeepOutcome.FAILED),
    ],
)
def test_runtime_policy_full_doctor_qualification(
    tmp_path, monkeypatch, policy, missing, health_failure, data_policy, expected
):
    """Real orchestration, grading, tracker, persistence and identity qualification."""
    audit = _qualification_project(
        tmp_path, monkeypatch, policy, missing, health_failure, data_policy
    )
    commands = _qualification_transport(monkeypatch, missing, audit)
    result = run_doctor(tmp_path, deep=True, record_clean=True)
    assert result.health_evidence is True
    if policy == "true":
        assert any(
            item.severity == "note" and "host version not rechecked" in item.message
            for item in result.findings
        )
        assert not any(
            item.check_id == "git.worktree-portability" and item.severity == "warn"
            for item in result.findings
        )
    record = deep.load_deep_record(audit.booley_dir)
    assert record.outcome is expected
    blocking = {f.check_id for f in result.diagnostics.active_findings if f.check_id}
    if any(not f.check_id for f in result.diagnostics.active_findings):
        blocking.add("unidentified-failure")
    if expected is deep.DeepOutcome.FAILED:
        extra = {"core.resolve.d97e8ce47f651215"} if missing == "core" else set()
        assert record.reasons == tuple(sorted(blocking | extra))
        assert [r.code for r in result.deep_status.reasons] == ["latest-attempt-failed"]
    elif expected is deep.DeepOutcome.INCOMPLETE:
        assert record.reasons == ("developer-probe", "model-access")
    else:
        assert not record.reasons
    assert result.deep_status.current is (expected is deep.DeepOutcome.SUCCESS)
    assert result.clean is (policy == "true" and missing != "core" and not health_failure)
    assert commands == ["smoke", "good", "bad", "core"]


def test_pending_review_qualifies_once_and_ack_preserves_deep(tmp_path, monkeypatch):
    from booley.harness import upgrade_review
    from tests.harness.test_upgrade_review import _changelog

    monkeypatch.setattr(booley, "__version__", "2.0.0")
    audit = _qualification_project(tmp_path, monkeypatch, "true", None, False, None)
    upgrade_review.observe(audit.booley_dir, current_version="1.0.0")

    # Private: this phase is replaced as in `_qualification_project`, keeping only the upgrade
    # review the test is about.
    def project_phase(_root, reporter, **_kwargs):
        doctor._check_upgrade_review(audit.booley_dir, reporter)
        return audit

    monkeypatch.setattr(doctor, "_run_project_phase", project_phase)
    commands = _qualification_transport(monkeypatch, None, audit)
    plain = run_doctor(tmp_path, record_clean=True)
    assert [f.check_id for f in plain.diagnostics.active_findings] == ["upgrade.review-pending"]
    assert not plain.clean and plain.exit_code == 0
    result = run_doctor(tmp_path, deep=True, record_clean=True)
    assert not result.clean and result.exit_code == 0
    assert result.deep_status.current
    assert deep.load_deep_record(audit.booley_dir).outcome is deep.DeepOutcome.SUCCESS
    before = deep.deep_stamp_path(audit.booley_dir).read_bytes()
    upgrade_review.acknowledge(audit.booley_dir, "2.0.0", packaged_changelog=_changelog(tmp_path))
    final = run_doctor(tmp_path, record_clean=True)
    assert final.clean and final.deep_status.current
    assert deep.deep_stamp_path(audit.booley_dir).read_bytes() == before
    assert commands == ["smoke", "good", "bad", "core"]


@pytest.mark.parametrize("waived,missing", [(False, None), (True, None), (True, "developer")])
def test_real_qualification_applies_warning_waiver_without_inventing_execution(
    tmp_path, monkeypatch, waived, missing
):
    audit = _qualification_project(tmp_path, monkeypatch, "false", missing, False, None)
    if waived:
        (audit.booley_dir / "config" / "doctor-waivers.toml").write_text(
            'version=1\n[[waiver]]\ncheck="git.worktree-portability"\n'
            'reason="Reviewed policy exception"\npermanent=true\n'
        )
    commands = _qualification_transport(monkeypatch, missing, audit)
    result = run_doctor(tmp_path, deep=True, record_clean=True)
    record = deep.load_deep_record(audit.booley_dir)
    assert result.deep_status.current is (waived and missing is None)
    assert record.outcome is (
        deep.DeepOutcome.FAILED
        if not waived
        else deep.DeepOutcome.SUCCESS
        if missing is None
        else deep.DeepOutcome.INCOMPLETE
    )
    assert ("git.worktree-portability" in record.reasons) is (not waived)
    assert result.counts["waived"] == (3 if waived else 0)
    assert commands == ["smoke", "good", "bad", "core"]


def _run_core_resolve_snippet(worktree, monkeypatch) -> list:
    from booley.fusesoc import target_setup
    from booley.runtime import core_resolution
    from booley.targets.catalog import TargetCatalog

    build_roots = []
    monkeypatch.chdir(worktree)
    monkeypatch.setattr(
        TargetCatalog, "build", staticmethod(lambda _root: SimpleNamespace(select=lambda s: s))
    )
    monkeypatch.setattr(
        target_setup,
        "resolve_target_handle",
        lambda _handle, *, build_root: build_roots.append(build_root),
    )
    rows = [
        # The fake above is an older Booley's: it refuses this Target's ``setup_options``.
        {"selector": "fpga", "build_key": "other", "setup_options": {"arch": "ecp5"}},
        {"selector": "sim_fast", "build_key": "key", "setup_options": {}},
    ]
    payload = json.dumps(rows)
    monkeypatch.setattr("sys.argv", ["-c", payload])

    # Private: the snippet is source the Sandbox runs; no host entry executes it in-process.
    exec(compile(core_resolution._CORE_RESOLVE_SNIPPET, "<snippet>", "exec"), {})
    return build_roots


@pytest.mark.parametrize("layout", LAYOUTS)
def test_core_resolve_snippet_builds_in_the_checkout_from_a_worktree(
    tmp_path, monkeypatch, layout
):
    """The in-Sandbox snippet keeps per-checkout build roots even when ``BOOLEY_DIR`` names main."""
    _main, worktree = linked_worktree(tmp_path, monkeypatch, layout=layout, runtime="sandbox")
    build_roots = _run_core_resolve_snippet(worktree, monkeypatch)
    assert build_roots == [worktree / ".booley" / "build/core-resolve" / "key"]


def test_core_resolve_snippet_uses_the_env_selected_booley_dir(tmp_path, monkeypatch):
    external, worktree = tmp_path / "external", tmp_path / "worktree"
    (external / ".booley").mkdir(parents=True)
    worktree.mkdir()

    monkeypatch.setenv("BOOLEY_DIR", str(external / ".booley"))

    build_roots = _run_core_resolve_snippet(worktree, monkeypatch)
    assert build_roots == [(external / ".booley").resolve() / "build/core-resolve" / "key"]
