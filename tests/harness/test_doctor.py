"""Tests for booley doctor setup audit."""

from __future__ import annotations

import argparse
import ast
import asyncio
import contextlib
import importlib
import importlib.util
import json
import logging
import os
import re
import shlex
import shutil
import subprocess
import sys
import tomllib
import uuid
from collections import Counter
from collections.abc import Iterator
from pathlib import Path, PureWindowsPath
from types import SimpleNamespace
from typing import cast

import pytest

from booley.audit import design_size, eda_environment, project_schema
from booley.audit.diagnostic_results import DiagnosticFinding, DiagnosticReport, Findings, Severity
from booley.config.agent import AgentSettings
from booley.config.sandbox import project_image_name
from booley.core import doctor_selftest
from booley.core.booley_dir import BooleyPaths
from booley.core.host_shell import quote_arg
from booley.core.models import AgentCallParams, AgentResult
from booley.evidence.measurement_runs import resolve_measurement_key
from booley.flows.cli_selection import INVOCATION_ORIGIN_ENV
from booley.flows.sim.execution import stale_outputs
from booley.flows.synth.flow import AsicSynthesizeFlow
from booley.fusesoc import target_inspection
from booley.harness import (
    developer_probe,
    doctor,
    doctor_agent_credentials,
    doctor_deep,
    doctor_shared,
    host_doctor,
    host_doctor_cmd,
    web_isolation,
    worktree_cmd,
)
from booley.harness.setup import readiness
from booley.harness.setup.guidance_links import ensure_guidance_links
from booley.measurement.run_key import MeasurementKey
from booley.measurement.run_store import MeasurementStore
from booley.presentation import colors
from booley.runtime import agents as runtime_agents
from booley.runtime import auth_token, doctor_stamp, sandbox_apply, sandbox_spec
from booley.runtime.commit_export import configured_submodule_paths
from booley.runtime.images import image_lifecycle as lifecycle
from booley.runtime.job_slots import JobLabel
from booley.runtime.pid import capture_process_identity
from booley.runtime.runtime_context import RuntimeLocation
from booley.runtime.sandbox_apply import UNKNOWN_SANDBOX_STEPS
from booley.runtime.sandbox_spec import SandboxSpec
from booley.runtime.session import incontainer_setup, session_issuance
from booley.targets.catalog import TargetCatalog
from booley.targets.domain import FuseSocError
from tests.adapter_call_support import adapter_call
from tests.agent_call_fake import install_agent
from tests.booley_checkouts_support import commit_all, init_repo, isolate_git, linked_worktree
from tests.conftest import symlink_or_skip
from tests.diagnostic_helpers import _Rec
from tests.docker_cli_guard import (
    docker_cli_absent,
    docker_cli_answers,
    route_docker_helper_through_subprocess_run,
)
from tests.docker_host_support import fake_sandbox_meminfo
from tests.fake_docker_executable import install_fake_docker
from tests.harness import test_session_runtime as resolution_fixtures
from tests.harness.agent_auth_support import pin_issued
from tests.harness.doctor_environment_support import (
    BROWSER_RECORDS,
    answer_developer_probes,
    answer_image_check,
    answer_mcp_server_check,
    patch_doctor_environment,
    t3_pin,
    use_real_developer_probes,
    use_real_mcp_server_check,
)
from tests.harness.doctor_host_support import answer_doctor_commands
from tests.harness.doctor_run_support import (
    doctor_report_dir,
    finding_messages,
    forward_to_git,
    git_init,
    hide_booley_dir,
    run_doctor,
    runtime_setup,
    script_flow,
    set_venue,
    write_bad_overlay,
    write_project,
)
from tests.harness.setup.hook_shim_support import install_old_hooks, write_hook
from tests.host_platform_fake import use_python_311_windows_paths
from tests.mcp_server_launch_fake import McpServerLaunchFake
from tests.sandbox_venue_fake import mount_booley_dir, place
from tests.session_issuance_support import store_issued_spec
from tests.subprocess_budget import run_bounded_child
from tests.time_budget import hang_guard_s


@pytest.fixture(autouse=True)
def _docker_helper_uses_subprocess_run(monkeypatch):
    """This module fakes the Docker CLI through ``subprocess.run``."""
    route_docker_helper_through_subprocess_run(monkeypatch)


pytestmark = pytest.mark.usefixtures("isolated_git_attributes")


project_sandbox_resolution = resolution_fixtures.project_sandbox_resolution
workspace = resolution_fixtures.workspace


def _answer_command(
    monkeypatch: pytest.MonkeyPatch,
    matches,
    *,
    returncode: int = 0,
    stdout: str = "",
    stderr: str = "",
) -> None:
    """Answer the commands *matches* selects; pass every other one to the current fake."""
    other_commands = doctor.subprocess.run

    def run(cmd, **kwargs):
        if matches([str(part) for part in cmd]):
            return subprocess.CompletedProcess(cmd, returncode, stdout=stdout, stderr=stderr)
        return other_commands(cmd, **kwargs)

    monkeypatch.setattr(doctor.subprocess, "run", run)


def _fixes(result: doctor.DoctorRunResult, text: str) -> list[str]:
    """Fix texts of the findings whose message contains *text*."""
    return [f.fix for f in result.findings if text in f.message]


def test_doctor_default_runs_tool_dry_runs_and_notes_missing_guidance(
    tmp_path, monkeypatch, capsys
):
    booley_dir = write_project(tmp_path)
    calls = patch_doctor_environment(monkeypatch, tmp_path, booley_dir)

    rc = doctor.run_doctor(argparse.Namespace(verbose=False, deep=False), tmp_path)

    output = colors.strip_ansi(capsys.readouterr().out)
    assert rc == 0
    assert "  ·  project guidance file missing" in output
    tool_calls = [call for call in calls if "booley.flows.sim" in call]
    assert tool_calls
    assert tool_calls[0][:3] == [sys.executable, "-m", "booley.flows.sim"]
    assert "--dry-run" in tool_calls[0]
    assert "--target" in tool_calls[0]
    assert tool_calls[0][tool_calls[0].index("--target") + 1] == "sim_fast"


@pytest.mark.parametrize(
    ("toplevel", "row"),
    [
        pytest.param("dut", "lint dry-run [lint_fast] passed", id="dut"),
        pytest.param(
            "no_such_top", "lint dry-run [lint_fast] failed with exit 2", id="no_such_top"
        ),
    ],
)
def test_plain_doctor_lint_dry_run_judges_the_toplevel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, toplevel: str, row: str
) -> None:
    """Plain Doctor's lint dry-run runs the real Lint Flow, so an undeclared toplevel fails it."""
    from booley.flows.lint.flow import LintFlow

    booley_dir = write_project(tmp_path)
    core = tmp_path / "unit.core"
    original = core.read_bytes().replace(b"\r\n", b"\n")
    edited = original.replace(
        b"    filesets: [rtl]\n    toplevel: dut\n  synth_fast",
        f"    filesets: [rtl]\n    toplevel: {toplevel}\n  synth_fast".encode(),
    )
    assert (edited != original) == (toplevel != "dut")
    core.write_bytes(edited)
    patch_doctor_environment(monkeypatch, tmp_path, booley_dir)
    other_commands = doctor.subprocess.run

    def run(cmd, **kwargs):
        argv = [str(part) for part in cmd]
        if "booley.flows.lint" not in argv:
            return other_commands(cmd, **kwargs)
        values = argv[argv.index("booley.flows.lint") + 1 :]
        values[values.index("--work-dir") + 1] = str(tmp_path)
        values[values.index("--report-dir") + 1] = str(tmp_path / "flow-reports")
        with monkeypatch.context() as scoped:
            scoped.setenv("BOOLEY_CONTAINER", "1")
            scoped.setenv("BOOLEY_LOGS_DIR", str(tmp_path / "logs"))
            place(scoped, RuntimeLocation.ISSUED_SANDBOX)
            outcome = adapter_call(LintFlow()).execute_cli(values).outcome
        return subprocess.CompletedProcess(cmd, outcome.exit_code, outcome.report_text, "")

    monkeypatch.setattr(doctor.subprocess, "run", run)

    messages = finding_messages(run_doctor(tmp_path))

    assert row in messages


@pytest.mark.parametrize("concise", [False, True])
def test_doctor_clean_run_records_freshness_stamp(tmp_path, monkeypatch, capsys, concise):
    booley_dir = write_project(tmp_path)
    (tmp_path / ".git").mkdir(exist_ok=True)
    calls = patch_doctor_environment(monkeypatch, tmp_path, booley_dir)
    # This broad integration fixture intentionally leaves several environmental
    # warnings active.  Exercise the real waiver path so the clean-run contract
    # remains zero *unwaived* warnings.
    (booley_dir / "config" / "doctor-waivers.toml").write_text(
        """\
version = 1

[[waiver]]
check = "fusesoc.worktree-core-shadow"
reason = "The fixture does not model FUSESOC_IGNORE."
permanent = true

[[waiver]]
check = "agent.backend-health"
reason = "The fixture uses a synthetic backend probe."
permanent = true

[[waiver]]
check = "project.core-file-untracked"
reason = "The fixture is not a committed RTL repository."
permanent = true
""",
        encoding="utf-8",
    )

    rc = doctor.run_doctor(
        argparse.Namespace(verbose=False, deep=False, concise=concise), tmp_path
    )

    assert rc == 0
    output = capsys.readouterr().out
    # A pass row is "  ✓  <message>"; the counts table's "✓ passed" row always prints.
    pass_row = "  ✓  Sandbox host-authority isolation verified"
    assert (pass_row not in colors.strip_ansi(output)) is concise
    # A whole run in the Sandbox starts no container of its own.
    assert not [call for call in calls if call[:1] == [_CONTAINER_CLI]]
    stamp = doctor_stamp.load_stamp(booley_dir)
    assert stamp is not None, output
    assert stamp["fingerprint"] == doctor_stamp.compute_fingerprint(booley_dir, tmp_path)
    # The stamp it just wrote must satisfy its own freshness check.
    assert doctor_stamp.check_stamp(booley_dir, tmp_path) is None


def test_doctor_warning_run_does_not_record_freshness_stamp(tmp_path, monkeypatch):
    booley_dir = write_project(tmp_path)
    patch_doctor_environment(monkeypatch, tmp_path, booley_dir)

    rc = doctor.run_doctor(argparse.Namespace(verbose=False, deep=False), tmp_path)

    assert rc == 0  # WARN remains advisory to CLI callers.
    assert doctor_stamp.load_stamp(booley_dir) is None


def test_doctor_failing_run_does_not_record_stamp(tmp_path, monkeypatch):
    booley_dir = write_project(tmp_path)
    patch_doctor_environment(monkeypatch, tmp_path, booley_dir)
    monkeypatch.setenv("BOOLEY_EGRESS", "bogus")  # an invalid egress mode is a hard FAIL (rc 1)

    rc = doctor.run_doctor(argparse.Namespace(verbose=False, deep=False), tmp_path)

    assert rc == 1
    assert doctor_stamp.load_stamp(booley_dir) is None


@pytest.mark.parametrize(
    ("auth_toml", "rows"),
    [
        (
            'auth = "auto"\n',
            [
                (
                    "claude: booley.toml [agent] auth 'auto' is retired; detected: subscription",
                    'replace auth = "auto" under [agent] with an [agent.auth] table that sets '
                    'claude = "subscription" in booley.toml, or re-run booley init',
                ),
                (
                    "codex: booley.toml [agent] auth 'auto' is retired; detected: api_key",
                    'replace auth = "auto" under [agent] with an [agent.auth] table that sets '
                    'codex = "api_key" in booley.toml, or re-run booley init',
                ),
            ],
        ),
        (
            '\n[agent.auth]\nclaude = "subscription"\ncodex = "auto"\n',
            [
                (
                    "codex: booley.toml [agent] auth 'auto' is retired; detected: api_key",
                    'set codex = "api_key" under [agent.auth] in booley.toml, '
                    "or re-run booley init",
                )
            ],
        ),
    ],
    ids=["string", "table"],
)
def test_doctor_names_the_value_for_a_retired_auto_auth(tmp_path, monkeypatch, auth_toml, rows):
    booley_dir = write_project(tmp_path)
    toml_path = booley_dir / "config" / "booley.toml"
    toml_path.write_text(
        toml_path.read_text(encoding="utf-8").replace(
            '[agent]\nauth = "subscription"\n', "[agent]\n" + auth_toml
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("OPENAI_API_KEY", "sk-fixture")
    patch_doctor_environment(monkeypatch, tmp_path, booley_dir)
    # Codex has only the exported key, so init would record api_key for it.
    (Path.home() / ".codex" / "auth.json").unlink()

    result = run_doctor(tmp_path)

    policy = [
        (f.message, f.fix)
        for f in result.findings
        if f.check_id == "agent.credential-policy" and f.severity is Severity.FAIL
    ]
    assert policy == rows
    messages = finding_messages(result)
    assert "project setup audit skipped - no valid project config" not in messages
    assert "worker backend health check skipped - set [agent] auth first" in messages
    assert not [m for m in messages if "skipped - project config invalid" in m]
    text = "\n".join(f"{f.message}\n{f.fix}" for f in result.findings)
    for absent in ("clis/default", "gateway", "booley doctor names"):
        assert absent not in text


def issue_claude_spec(root: Path, clis: tuple[str, ...] = ("claude", "codex")) -> None:
    """Replace the seeded issued record with one for the Claude CLI recording *clis*."""
    spec = SandboxSpec(
        image=project_image_name(root),
        agent_app="claude",
        cli_policies=dict.fromkeys(clis, "subscription"),
    )
    store_issued_spec(root, spec)


def doctor_project(root: Path) -> Path:
    """Commit a Project with an issued Claude spec and guidance; return its booley.toml."""
    init_repo(root)
    booley_dir = write_project(root)
    hide_booley_dir(root)
    toml = booley_dir / "config" / "booley.toml"
    toml.write_text(toml.read_text(encoding="utf-8") + 'default = "claude"\n', encoding="utf-8")
    issue_claude_spec(root)
    (booley_dir / "config" / "AGENTS.md").write_text("# Guidance\n", encoding="utf-8")
    ensure_guidance_links(root, booley_dir)
    commit_all(root)
    return toml


def prepared_worktree(main: Path, root: Path) -> Path:
    add = ["git", "worktree", "add", "-q", "-b", "t3", str(root)]
    run_bounded_child(add, cwd=main, check=True)
    prepare = argparse.Namespace(worktree_command="prepare", path=root)
    assert worktree_cmd.run(prepare, root) == 0
    return root


_MCP_SERVER_TOOLS = ["bwave", "lint", "sim", "synth", "reviewer"]


@contextlib.contextmanager
def _serving_mcp(
    monkeypatch, booley_dir: Path, tools: list[str] | None
) -> Iterator[McpServerLaunchFake]:
    """A Sandbox whose start hook serves MCP with *tools*, or serves nothing for None."""
    use_real_mcp_server_check(monkeypatch)
    monkeypatch.delenv("BOOLEY_AGENT_CLIS", raising=False)
    monkeypatch.setenv("BOOLEY_AGENT_APP", "claude")
    with McpServerLaunchFake.installed(monkeypatch) as server:
        if tools is not None:
            logs = str(booley_dir / "common" / "job_logs" / "session")
            catalog = {"tools": tools, "errors": [], "logs_dir": logs, "logs_dir_writable": True}
            server.serve(catalog=catalog)
        yield server


def _mcp_server_rows(
    root: Path, monkeypatch, capsys, *, verbose: bool, serving: bool, oom_kills: int = 0
) -> tuple[int, list[str]]:
    """Run full Doctor in a fresh Sandbox whose start hook served MCP, or failed to.

    Returns the exit code and the Sandbox MCP server rows up to the spec drift note.
    """
    root.mkdir()
    booley_dir = write_project(root)
    patch_doctor_environment(monkeypatch, root, booley_dir)
    if oom_kills:
        (root.parent / f"{root.name}-cgroup" / "memory.events").write_bytes(
            f"oom {oom_kills}\noom_kill {oom_kills}\n".encode()
        )
    with _serving_mcp(monkeypatch, booley_dir, _MCP_SERVER_TOOLS if serving else None) as server:
        port = server.port.getsockname()[1]
        rc = doctor.run_doctor(argparse.Namespace(verbose=verbose, deep=False), root)
    lines = colors.strip_ansi(capsys.readouterr().out).splitlines()
    first = next(i for i, line in enumerate(lines) if "Sandbox MCP server" in line)
    last = lines.index("  ·  Sandbox spec drift is checked by `booley host doctor`")
    return rc, [row.replace(str(port), "<port>") for row in lines[first:last]]


_MCP_SERVING_ROW = (
    "  ✓  Sandbox MCP server answers on 127.0.0.1:<port>; if your Agent CLI does not list "
    "`booley`, exit the CLI and start it again so it rereads its MCP configuration"
)
_MCP_ADVISORY_ROW = (
    "  !  MCP missing documented interactive endpoint(s): mutation"
    "  interactive.mcp-tool-advisory-missing"
)


def test_doctor_mcp_server_rows_and_exit_are_pinned(tmp_path, monkeypatch, capsys):
    """Rows and exit code of the running Sandbox MCP server check."""
    # Verbose: the serving PASS, the graded catalog with its advisory WARN, then the tool list.
    exposes = "  ✓  MCP server exposes 5 MCP tool(s)"
    assert _mcp_server_rows(tmp_path / "v", monkeypatch, capsys, verbose=True, serving=True) == (
        0,
        [_MCP_SERVING_ROW, exposes, _MCP_ADVISORY_ROW, "      bwave, lint, sim, synth, reviewer"],
    )
    # Not verbose: the tool list is hidden.
    assert _mcp_server_rows(tmp_path / "q", monkeypatch, capsys, verbose=False, serving=True) == (
        0,
        [_MCP_SERVING_ROW, exposes, _MCP_ADVISORY_ROW],
    )
    # Nothing serving: a FAIL row with its fix, then the server log line, and exit 1.
    rc, rows = _mcp_server_rows(tmp_path / "f", monkeypatch, capsys, verbose=False, serving=False)
    assert (rc, rows[:2]) == (
        1,
        [
            "  ✗  Sandbox MCP server not serving on 127.0.0.1:<port>",
            "     → run `booley init --seed` on the host, then rebuild or reopen the Sandbox",
        ],
    )
    assert rows[2].startswith("  server log ")
    # Not serving after cgroup OOM kills: remedy names the OOM kills and [sandbox].memory.
    rc, rows = _mcp_server_rows(
        tmp_path / "oom", monkeypatch, capsys, verbose=False, serving=False, oom_kills=2
    )
    assert rc == 1
    assert "2 OOM kills" in rows[1]
    assert "[sandbox].memory" in rows[1]


def _history_git(repo: Path, *args: str) -> None:
    run_bounded_child(["git", *args], cwd=repo, check=True)


_COMPLETE_LOGICAL_SYNTH_REPORT = {
    "synth_mode": "logical",
    "termination": "completed",
    "ppa_complete": True,
    "area_source": "yosys_mapped",
    "timing_complete": False,
    "per_clock": [],
}
_CONTAINER_CLI = "doc" + "ker"


def _write_synth_report(report_dir: Path, report: dict, target: str = "fast") -> None:
    """Write *report* where Doctor reads a Target's deep synthesis report."""
    from booley.flows.implementation_publication import target_report_path

    path = target_report_path("synth", target, report_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report), encoding="utf-8")


def _write_complete_synth_report(report_dir: Path, target: str = "synth_fast") -> None:
    """Write the terminal logical-synthesis report a real deep synth run leaves.

    It carries no ``peak_rss_mb``, so Doctor's memory calibration reports the
    measurement as unavailable instead of depending on host memory.
    """
    _write_synth_report(report_dir, _COMPLETE_LOGICAL_SYNTH_REPORT, target)


def _deep_synth_writes_complete_report(monkeypatch, booley_dir: Path) -> None:
    """Make the faked Sandbox leave a complete report after each deep synth command."""
    base_run = doctor.subprocess.run

    def run(cmd, **kwargs):
        result = base_run(cmd, **kwargs)
        if "booley.flows.synth" in cmd and "--dry-run" not in cmd:
            _write_complete_synth_report(doctor_report_dir(booley_dir, [str(c) for c in cmd]))
        return result

    monkeypatch.setattr(doctor.subprocess, "run", run)


def test_doctor_deep_runs_first_config_without_dry_run(tmp_path, monkeypatch):
    # A leftover configs.toml is ignored: it pins no `--test` for the deep smoke.
    booley_dir = write_project(tmp_path)
    (booley_dir / "config" / "configs.toml").write_text(
        '[lint_fast]\ndefines = []\ntop_module = "dut"\ntests = ["smoke", "full"]\n',
        encoding="utf-8",
    )
    calls = patch_doctor_environment(monkeypatch, tmp_path, booley_dir)
    _deep_synth_writes_complete_report(monkeypatch, booley_dir)
    launches = script_flow(monkeypatch, "sim", lambda _argv, _env: None)

    result = run_doctor(tmp_path, deep=True)

    assert result.exit_code == 0
    assert len([c for c in calls if any(p.startswith("booley.flows.") for p in c)]) == 6
    dry, deep = [call for call in calls if "booley.flows.sim" in call]
    for argv in (dry, deep):
        assert argv[:3] == [sys.executable, "-m", "booley.flows.sim"]
    assert "--dry-run" in dry
    assert "--dry-run" not in deep
    assert deep[deep.index("--target") + 1] == "sim_fast"
    assert "--test" not in deep
    assert "--tb-top" not in deep
    assert "--memory" not in deep
    # Doctor's Flow runs write no Resource History records (#3235).
    [(_argv, env)] = launches
    assert env[INVOCATION_ORIGIN_ENV] == "transport"
    assert env["BOOLEY_INTERNAL_DOCTOR_RUN"] == "1"
    [synth_deep] = [
        call for call in calls if "booley.flows.synth" in call and "--dry-run" not in call
    ]
    assert synth_deep[:3] == [sys.executable, "-m", "booley.flows.synth"]
    assert "--memory" not in synth_deep


@pytest.mark.parametrize("waived", [False, True])
def test_doctor_deep_surfaces_synthesis_warning_verdict(tmp_path, monkeypatch, capsys, waived):
    booley_dir = write_project(tmp_path)
    patch_doctor_environment(monkeypatch, tmp_path, booley_dir)
    if waived:
        (booley_dir / "config" / "doctor-waivers.toml").write_text(
            'version = 1\n\n[[waiver]]\ncheck = "flow.synth-deep-warning"\n'
            'subject = "synth_fast"\nreason = "Hold slack is reviewed."\npermanent = true\n',
            encoding="utf-8",
        )

    def warn_verdict(argv, _env):
        _write_complete_synth_report(doctor_report_dir(booley_dir, argv))
        return subprocess.CompletedProcess(
            argv, 0, stdout="RESULT: WARN -- timing VIOLATED (hold slack -0.182 ns)\n", stderr=""
        )

    script_flow(monkeypatch, "synth", warn_verdict)

    result = run_doctor(tmp_path, deep=True, verbose=waived, record_clean=True)

    output = colors.strip_ansi(capsys.readouterr().out)
    warn_message = "synth deep check [synth_fast] returned a WARN verdict"
    [finding] = [f for f in result.findings if f.check_id == "flow.synth-deep-warning"]
    assert finding.message == warn_message
    assert finding.subject == "synth_fast"
    assert result.exit_code == 0
    if waived:
        assert finding.severity is Severity.WAIVED
        assert finding.fix == "Hold slack is reviewed."
        assert output.index(f"  ~  {warn_message}") < output.index(
            "RESULT: WARN -- timing VIOLATED"
        )
        return
    assert finding.severity is Severity.WARN
    warn_row = f"  !  {warn_message}"
    lines = output.splitlines()
    [warn_index] = [i for i, line in enumerate(lines) if line.startswith(warn_row)]
    assert lines[warn_index + 1].startswith(
        "     → run `booley flow synth --target synth_fast` and resolve"
    )
    # Issue #885: a flushed running-step line precedes the long check, and the
    # summary states the spend of the fixture's two provider probe calls.
    run_line = "  ▸  synth deep check [synth_fast] (real EDA run; timeout"
    assert output.index(run_line) < output.index(warn_row)
    assert (
        "Agent-backed checks: 2 agent calls, 101 input tokens (0 cached), 6 output tokens, "
        "cost $0.0010." in output
    )
    assert doctor_stamp.load_stamp(booley_dir) is None


def _healthy_doctor_backend(monkeypatch):
    from booley.runtime import agents as agents_mod

    monkeypatch.setattr(agents_mod, "load_backend_config", lambda _root: None)
    monkeypatch.setattr(
        agents_mod,
        "get_backend_config",
        lambda: SimpleNamespace(
            active_backend=SimpleNamespace(name="Codex", health_check=lambda: "")
        ),
    )


@pytest.mark.parametrize("deep", [False, True])
def test_doctor_backend_hint_matches_mode(tmp_path, monkeypatch, capsys, deep):
    from booley.harness import developer_probe

    booley_dir = write_project(tmp_path)
    patch_doctor_environment(monkeypatch, tmp_path, booley_dir)
    _healthy_doctor_backend(monkeypatch)
    set_venue(monkeypatch)
    monkeypatch.setenv("BOOLEY_EGRESS", "unproxied")
    rss_calls, model_calls = [], []

    def measure(root):
        rss_calls.append(root)
        return developer_probe.ProbeMeasurement(
            _GIB, True, developer_probe.ProbeUsage(1, 0, 1, 0.0)
        )

    def probe(_root, model, **_kw):
        model_calls.append(model)
        return developer_probe.ProbeUsage(1, 0, 1, 0.0)

    monkeypatch.setattr(developer_probe, "measure_developer_rss", measure)
    monkeypatch.setattr(developer_probe, "probe_model_access", probe, raising=False)
    run_doctor(tmp_path, deep=deep)
    output = capsys.readouterr().out
    assert ("run `booley doctor --deep`" in output) is not deep
    assert ("worker backend configured locally: Codex" in output) is not deep
    assert ("Deep checks" in output) is deep
    assert (
        "Specialist provider live authorization check completed successfully" in output
    ) is deep
    # Plain Doctor never calls a model; deep Doctor probes each distinct Specialist model.
    assert rss_calls == ([tmp_path] if deep else [])
    assert bool(model_calls) is deep


@pytest.mark.parametrize("row", ["inside", "invalid-config", "unresolved"])
def test_sandbox_mcp_server_check_runs_only_inside_sandbox(row, tmp_path, monkeypatch, capsys):
    runtime_setup(tmp_path, monkeypatch, valid=row != "invalid-config")
    monkeypatch.delenv("BOOLEY_AGENT_CLIS", raising=False)
    # `auto` with no published record is the unresolved choice.
    monkeypatch.setenv("BOOLEY_AGENT_APP", "auto" if row == "unresolved" else "codex")
    requests: list[incontainer_setup.HttpServerInspectionRequest] = []

    def inspect(request: incontainer_setup.HttpServerInspectionRequest) -> DiagnosticReport:
        assert row != "unresolved", "owner must not run"
        requests.append(request)
        findings = Findings()
        findings.fail("Sandbox MCP server not serving on 127.0.0.1:1", "rebuild the Sandbox")
        findings.detail("    log tail line", verbose_only=False)
        return findings.report()

    answer_mcp_server_check(monkeypatch, inspect)

    result = run_doctor(tmp_path)

    served = [f for f in result.findings if "Sandbox MCP server not serving" in f.message]
    if row == "inside":
        assert "log tail line" in capsys.readouterr().out
        assert [request.agent_clis for request in requests] == [("codex",)]
        assert [(f.severity, f.fix) for f in served] == [(Severity.FAIL, "rebuild the Sandbox")]
        assert result.exit_code == 1
        (request,) = requests
        assert request.grade_catalog is not None
        tools = ["bwave", "fpga", "lint", "mutation", "reviewer", "sim", "synth"]
        catalog = {"tools": tools, "errors": [], "logs_dir_writable": True}
        inside_main = {
            **catalog,
            "logs_dir": str(tmp_path / ".booley" / "common" / "job_logs" / "x"),
        }
        elsewhere = {**catalog, "logs_dir": str(tmp_path / "elsewhere" / "job_logs" / "x")}
        assert [f.severity for f in request.grade_catalog(inside_main).findings] == [Severity.PASS]
        assert [(f.severity, f.message) for f in request.grade_catalog(elsewhere).findings] == [
            (Severity.FAIL, "MCP interactive log setup failed")
        ]
        # Doctor starts no fresh container to probe the MCP server.
        assert not any(m.startswith("MCP server probe") for m in finding_messages(result))
    elif row == "invalid-config":
        # The running server is checked without a configuration to grade its catalog by.
        assert [(request.agent_clis, request.grade_catalog) for request in requests] == [
            (("codex",), None)
        ]
        assert [f.severity for f in served] == [Severity.FAIL]
        assert "Sandbox setup checks skipped - project config invalid" in finding_messages(result)
    else:
        assert requests == [] and served == []
        assert not any(
            "Sandbox MCP server" in m for m in finding_messages(result) if "skipped" not in m
        )
    assert any("Sandbox MCP server check skipped" in m for m in finding_messages(result)) is (
        row == "unresolved"
    )


def test_doctor_skip_agent_checks_omits_credentials_and_live_probe(tmp_path, monkeypatch, capsys):
    from booley.runtime import agents as agents_mod

    booley_dir = write_project(tmp_path)
    patch_doctor_environment(monkeypatch, tmp_path, booley_dir)
    _deep_synth_writes_complete_report(monkeypatch, booley_dir)

    def unexpected_agent_check(*_args, **_kwargs):
        raise AssertionError("agent check should have been skipped")

    # The public owners the skipped checks would call: any call here means a check ran.
    monkeypatch.setattr(developer_probe, "measure_developer_rss", unexpected_agent_check)
    monkeypatch.setattr(
        developer_probe, "probe_model_access", unexpected_agent_check, raising=False
    )
    monkeypatch.setattr(auth_token, "credential_plan", unexpected_agent_check)
    monkeypatch.setattr(agents_mod, "get_backend_config", unexpected_agent_check)

    rc = doctor.run_doctor(
        argparse.Namespace(verbose=False, deep=True, skip_agent_checks=True), tmp_path
    )

    output = capsys.readouterr().out
    assert rc == 0
    assert "agent credential checks skipped by --skip-agent-checks" in output
    assert "worker backend health check skipped by --skip-agent-checks" in output
    assert (
        "Specialist provider authorization and memory probe skipped by --skip-agent-checks"
        in output
    )
    assert "no agent call ran" in output
    assert "run `booley doctor --deep`" not in output
    assert doctor_stamp.load_stamp(booley_dir) is None


# ---------------------------------------------------------------------------
# Sandbox routing for Doctor Flow checks.
# ---------------------------------------------------------------------------


def _vlnv_core(name: str, targets: str) -> str:
    """CAPI2 text for core ``acme:ip:<name>`` with the given Target blocks."""
    return f"CAPI=2:\nname: acme:ip:{name}:0\nfilesets:\n{_RTL_TB}targets:\n{targets}"


def _fpga_core(*names: str, marked: bool = True) -> str:
    """A core whose generic Targets *names* are FPGA Doctor Targets when *marked*."""
    marker = ", booley: {doctor: [fpga]}" if marked else ""
    options = f"tool: verilator, part: xc7a35tcsg324-1{marker}"
    return _core("design", "".join(_target(n, "generic", options, "rtl", "dut") for n in names))


def _flow_argv_target(argv: list[str]) -> str:
    return argv[argv.index("--target") + 1]


@pytest.mark.parametrize("mounted", [False, True])
def test_deep_check_outcomes_are_graded_per_target(tmp_path, monkeypatch, capsys, mounted):
    targets = "".join(
        _target(name, doctor=True) for name in ("sim_exit", "sim_hang", "sim_noexec")
    )
    booley_dir = _core_project(
        tmp_path, monkeypatch, {"outcomes.core": _core("outcomes", targets)}
    )
    _deep_synth_writes_complete_report(monkeypatch, booley_dir)
    if mounted:
        # No test runs inside a Sandbox's /work/.booley mount: give the in-Sandbox spelling tmp_path.
        monkeypatch.setattr(doctor, "PROJECT_DATA_MOUNT_PATH", booley_dir.as_posix())

    def answer(argv, _env):
        target = _flow_argv_target(argv)
        if target == "sim_hang":
            raise subprocess.TimeoutExpired(argv, 1)
        if target == "sim_noexec":
            raise OSError("no exec")
        if target == "sim_exit":
            stderr = "\n".join(f"line {index}" for index in range(12))
            return subprocess.CompletedProcess(argv, 3, stdout="", stderr=stderr)
        return None

    launches = script_flow(monkeypatch, "sim", answer)

    result = run_doctor(tmp_path, deep=True, record_clean=True)

    output = colors.strip_ansi(capsys.readouterr().out)
    folders = {
        _flow_argv_target(argv): doctor_report_dir(booley_dir, argv) for argv, _ in launches
    }

    def report_dir(target: str) -> str:
        folder = folders[target]
        assert folder.parent.parent.name == f"sim.{target}"
        rel = folder.relative_to(booley_dir).as_posix()
        return f".booley/{rel} (under the Project Root)" if mounted else str(folder)

    deep_findings = [f for f in result.findings if "sim deep check" in f.message]
    deep_rows = [(f.severity, f.message, f.fix) for f in deep_findings]
    assert deep_rows == [
        (
            Severity.FAIL,
            "sim deep check [sim_exit] failed with exit 3",
            f"see {report_dir('sim_exit')}",
        ),
        (
            Severity.FAIL,
            "sim deep check [sim_hang] timed out after 4830s",
            f"see {report_dir('sim_hang')}",
        ),
        (
            Severity.FAIL,
            "sim deep check [sim_noexec] failed to start: no exec",
            f"see {report_dir('sim_noexec')}",
        ),
        (Severity.PASS, "sim deep check [sim_fast] passed", ""),
    ]
    assert [(f.check_id, f.subject) for f in deep_findings if f.severity is Severity.FAIL] == [
        ("flow.deep-check", "sim:sim_exit"),
        ("flow.deep-check", "sim:sim_hang"),
        ("flow.deep-check", "sim:sim_noexec"),
    ]
    # A failing run's excerpt always shows, right after its fix line.
    assert f"     → see {report_dir('sim_exit')}\n      line 0\n      line 1\n" in output
    # A timeout and a launch failure leave their checks due; a graded exit does not.
    record = doctor_deep.load_deep_record(booley_dir)
    assert record is not None
    assert len([reason for reason in record.reasons if reason.startswith("sim.smoke.")]) == 2
    assert "flow.deep-check" in record.reasons
    assert "unidentified-failure" not in record.reasons


# Doctor's per-check report folders in the Booley Directory.
_CHECKS_DIR = Path("build", "doctor", "checks")


def _run_folders(booley_dir: Path, key: str) -> dict[str, list[str]]:
    """Each Doctor run folder under check *key*, with its Simulation invocation folders."""
    key_dir = booley_dir / _CHECKS_DIR / key
    if not key_dir.exists():
        return {}
    return {
        run.name: sorted(path.name for path in (run / "flow-reports" / "sim").iterdir())
        for run in key_dir.iterdir()
        if run.is_dir()
    }


@pytest.mark.parametrize("undeletable", [False, True], ids=["deletable", "undeletable"])
def test_deep_checks_keep_only_the_latest_failed_report_folder(tmp_path, monkeypatch, undeletable):
    targets = "".join(_target(name, doctor=True) for name in ("sim_bad", "sim_good"))
    booley_dir = _core_project(tmp_path, monkeypatch, {"two.core": _core("two", targets)})
    _deep_synth_writes_complete_report(monkeypatch, booley_dir)
    # Folders this run must not touch.
    other = booley_dir / _CHECKS_DIR / "lint.other" / "0123456789ab" / "flow-reports"
    (other / "lint" / "1").mkdir(parents=True)

    def answer(argv, _env):
        target = _flow_argv_target(argv)
        if target not in ("sim_bad", "sim_good"):
            return None
        endpoint = doctor_report_dir(booley_dir, argv) / "sim"
        endpoint.mkdir(parents=True, exist_ok=True)
        (endpoint / str(len(list(endpoint.iterdir())) + 1)).mkdir()
        return subprocess.CompletedProcess(argv, 3 if target == "sim_bad" else 0, "", "")

    launches = script_flow(monkeypatch, "sim", answer)
    if undeletable:

        def refuse(path, *_args, **_kwargs):
            raise PermissionError(f"cannot delete {path}")

        monkeypatch.setattr(shutil, "rmtree", refuse)  # boundary: the filesystem refuses

    for run in (1, 2):
        started = len(launches)
        result = run_doctor(tmp_path, deep=True)

        [bad_argv] = [argv for argv, _env in launches[started:] if "sim_bad" in argv]
        bad_folder = doctor_report_dir(booley_dir, bad_argv)
        assert bad_folder.parent.parent == booley_dir / _CHECKS_DIR / "sim.sim_bad"
        rows = [
            (f.severity, f.message, f.fix)
            for f in result.findings
            if "sim deep check" in f.message
        ]
        assert rows == [
            (Severity.FAIL, "sim deep check [sim_bad] failed with exit 3", f"see {bad_folder}"),
            (Severity.PASS, "sim deep check [sim_good] passed", ""),
            (Severity.PASS, "sim deep check [sim_fast] passed", ""),
        ]
        bad_runs = _run_folders(booley_dir, "sim.sim_bad")
        good_runs = _run_folders(booley_dir, "sim.sim_good")
        assert bad_runs[bad_folder.parent.name] == ["1"]
        assert len(bad_runs) == (run if undeletable else 1)
        assert len(good_runs) == (run if undeletable else 0)
    assert (other / "lint" / "1").is_dir()


def test_deep_sim_smoke_pins_one_runnable_tests_toml_test(tmp_path, monkeypatch):
    """The deep smoke runs one runnable test: not the whole list, not a skipped test."""
    pinned = "".join(
        _target(n, doctor=True) for n in ("sim_core", "sim_pin", "sim_skip", "sim_allskip")
    )
    booley_dir = _core_project(
        tmp_path,
        monkeypatch,
        {
            "c910.core": _vlnv_core("c910", pinned),
            "other.core": _vlnv_core("other", _target("sim_core", doctor=True)),
            ".booley/config/tests.toml": (
                '[sim_core]\ntests = ["shared"]\n'
                '[sim_pin]\ntests = ["first", "second"]\n'
                '[sim_skip]\ntests = ["hang", "runnable"]\nskip = ["hang"]\n'
                '[sim_allskip]\ntests = ["only"]\nskip = ["only"]\n'
            ),
        },
    )
    _deep_synth_writes_complete_report(monkeypatch, booley_dir)
    launches = script_flow(monkeypatch, "sim", lambda _argv, _env: None)

    run_doctor(tmp_path, deep=True)

    smoke_tests = {
        _flow_argv_target(argv): argv[argv.index("--test") + 1] if "--test" in argv else None
        for argv, _env in launches
    }
    # Two cores share `sim_core`, so their selectors are VLNV-qualified (ADR 0030) while
    # tests.toml keys stay bare; an all-skip list still smokes its declared head.
    assert smoke_tests == {
        "c910#sim_core": "shared",
        "other#sim_core": "shared",
        "sim_pin": "first",
        "sim_skip": "runnable",
        "sim_allskip": "only",
        "sim_fast": None,
    }


_BARE_TIMEOUTS = ("1h 20m", "5m 00s", "33m 00s", "2h 03m")


@pytest.mark.parametrize(
    ("sim", "lint_ms", "synth_ms", "fpga_ms", "expected"),
    [
        ("", None, None, None, _BARE_TIMEOUTS),
        # A raised Flow timeout is honored (plus finalization headroom); a lower sim one shortens
        # the budget but never below the floor.
        (
            "timeout_ms = 60000\n",
            3_600_000,
            5_400_000,
            10_800_000,
            ("1h 11m", "1h 00m", "1h 33m", "3h 03m"),
        ),
        # Below the floors the floor wins; sim honors timeout_ms plus build_timeout_ms.
        (
            "timeout_ms = 5000\nbuild_timeout_ms = 7000\n",
            1000,
            None,
            60_000,
            ("15m 00s", "5m 00s", "33m 00s", "2h 03m"),
        ),
    ],
    ids=["bare", "raised", "floor"],
)
def test_deep_timeout_honors_configured_timeout_ms(
    tmp_path, monkeypatch, capsys, sim, lint_ms, synth_ms, fpga_ms, expected
):
    """--deep honors the Flow timeout and leaves synth finalization headroom (F5)."""
    fpga = "\n[flows.fpga]\n" + (f"timeout_ms = {fpga_ms}\n" if fpga_ms else "")
    booley_dir = _core_project(
        tmp_path, monkeypatch, {"design.core": _fpga_core("fpga_board")}, sim=sim, toml=fpga
    )
    for flow, timeout_ms in (("lint", lint_ms), ("synth", synth_ms)):
        if timeout_ms:
            _edit_booley_toml(
                booley_dir, f"[flows.{flow}]\n", f"[flows.{flow}]\ntimeout_ms = {timeout_ms}\n"
            )
    _deep_synth_writes_complete_report(monkeypatch, booley_dir)

    run_doctor(tmp_path, deep=True)

    output = colors.strip_ansi(capsys.readouterr().out)
    announced = [
        f"  ▸  {flow} deep check [{target}] (real EDA run; timeout {timeout})"
        for flow, target, timeout in zip(
            ("sim", "lint", "synth", "fpga"),
            ("sim_fast", "lint_fast", "synth_fast", "fpga_board"),
            expected,
            strict=True,
        )
    ]
    for row in announced:
        assert row in output


# Functions that return the WHOLE parsed booley.toml (not one section), so a
# `.get("x")` chained straight onto a call to one of them names a top-level
# table. Only two exist; a third would have to be added here, but the
# "no call sites found" guard below catches a wholesale rename. These names are read from
# production source on purpose (the repository-text scan of #4359), not called.
_ROOT_TOML_LOADERS = frozenset({"_load_booley_toml", "load_rtl_config"})


def _tables_read_by_production_code() -> dict[str, str]:
    """Top-level booley.toml tables that live code reads, found by scanning
    ``src/booley`` for ``<root-loader>(...).get("<table>", ...)`` chains.

    Deliberately a lower bound: consumers that stash the dict in a local first
    are missed. Every hit, though, is a genuinely live table — enough to prove
    doctor's allowlist is not lying about one.
    """
    import booley

    found: dict[str, str] = {}
    for path in sorted(Path(booley.__file__).parent.rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                continue
            inner = node.func.value
            if node.func.attr != "get" or not node.args or not isinstance(inner, ast.Call):
                continue
            if not isinstance(inner.func, ast.Name) or inner.func.id not in _ROOT_TOML_LOADERS:
                continue
            key = node.args[0]
            if isinstance(key, ast.Constant) and isinstance(key.value, str):
                found.setdefault(key.value, f"{path.name}:{node.lineno}")
    return found


# A quoted shell heredoc (``<<'TAG' ... TAG``). Booley's shell scripts parse
# booley.toml by piping one of these into python3, so the Python scanner above —
# which only reads *.py — cannot see the tables they read.
# ``[^\n]*`` after the tag: the redirection can carry trailing words
# (``<<'PYEOF' 2>/dev/null``), which an anchored ``\n`` would miss entirely.
_SH_PY_HEREDOC_RE = re.compile(
    r"<<\s*'(?P<tag>\w+)'[^\n]*\n(?P<body>.*?)\n(?P=tag)$", re.DOTALL | re.MULTILINE
)


def _is_tomllib_load(node: ast.AST) -> bool:
    """``tomllib.load(...)`` / ``tomllib.loads(...)`` — i.e. a whole parsed config."""
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in ("load", "loads")
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "tomllib"
    )


def _root_config_gets(tree: ast.AST):
    """Yield ``(table, lineno)`` for ``<var>.get("<table>")`` where *var* holds a
    whole parsed TOML document."""
    roots = {
        target.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Assign)
        for target in node.targets
        if isinstance(target, ast.Name) and _is_tomllib_load(node.value)
    }
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "get"
            and node.args
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id in roots
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
        ):
            yield node.args[0].value, node.lineno


def _tables_read_by_shell_scripts() -> dict[str, str]:
    """Top-level booley.toml tables read by embedded Python in ``src/booley``
    shell scripts.

    Scoped to scripts that name booley.toml, so a heredoc parsing some other
    TOML can't inject its keys into this list. This complements the Python
    scanner for configuration still consumed by setup shell helpers.
    """
    import booley

    found: dict[str, str] = {}
    for path in sorted(Path(booley.__file__).parent.rglob("*.sh")):
        text = path.read_text(encoding="utf-8")
        if "booley.toml" not in text:
            continue
        for match in _SH_PY_HEREDOC_RE.finditer(text):
            try:
                tree = ast.parse(match.group("body"))
            except SyntaxError:
                continue  # the heredoc isn't Python
            first_line = text[: match.start("body")].count("\n") + 1
            for table, lineno in _root_config_gets(tree):
                found.setdefault(table, f"{path.name}:{first_line + lineno - 1}")
    return found


class TestKnownTablesMatchLiveConfig:
    """F-17: a table was honored by the commit-msg hook, written by
    ``booley init --scaffold``, documented — and still WARNed as "unrecognized
    ... its settings are ignored". These checks derive the table names from the
    live code and from the TOML Booley itself emits; a second hardcoded list
    would just drift the same way.
    """

    def test_every_table_read_by_production_code_is_recognized(self):
        tables = _tables_read_by_production_code()
        assert tables, "no root-loader .get() call sites found - _ROOT_TOML_LOADERS is stale"

        unknown = {
            table: where
            for table, where in tables.items()
            if table
            not in project_schema.KNOWN_BOOLEY_TOML_TABLES
            | project_schema.IGNORED_BOOLEY_TOML_TABLES
        }
        assert unknown == {}, f"live booley.toml tables doctor calls ignored: {unknown}"

    def test_every_table_read_by_a_shell_script_is_recognized(self):
        """Configuration read by setup shell helpers remains recognized."""
        tables = _tables_read_by_shell_scripts()

        unknown = {
            table: where
            for table, where in tables.items()
            if table
            not in project_schema.KNOWN_BOOLEY_TOML_TABLES
            | project_schema.IGNORED_BOOLEY_TOML_TABLES
        }
        assert unknown == {}, f"live booley.toml tables doctor calls ignored: {unknown}"

    def test_submodule_table_read_by_commit_export_is_recognized(self, tmp_path):
        """The commit export reads ``[submodules]`` in a form the scanner above misses."""
        config = tmp_path / "booley.toml"
        config.write_text('[submodules]\npaths = ["vendor/ip"]\n', encoding="utf-8")

        assert configured_submodule_paths(config) == ("vendor/ip",)
        assert "submodules" in project_schema.KNOWN_BOOLEY_TOML_TABLES

    @pytest.mark.parametrize("asic", [True, False])
    @pytest.mark.parametrize("fpga_part", [None, "xc7a35tcpg236-1"])
    def test_scaffolded_booley_toml_is_fully_recognized(self, asic, fpga_part):
        """`booley init --scaffold` must not write a table its own doctor warns about."""
        # Private on purpose: the scaffold's TOML text is also read by name from production
        # source (the repository-text scan of #4359).
        from booley.harness.setup.scaffold import ScaffoldChoices, _booley_toml

        body = _booley_toml(
            ScaffoldChoices(
                name="my_ip",
                sim_eda_tool="verilator",
                tb_style="sv",
                lint_eda_tool="verilator",
                asic=asic,
                fpga_part=fpga_part,
            )
        )

        emitted = set(tomllib.loads(body))
        assert emitted <= project_schema.KNOWN_BOOLEY_TOML_TABLES, (
            f"scaffold emits unrecognized tables: "
            f"{emitted - project_schema.KNOWN_BOOLEY_TOML_TABLES}"
        )

    def test_setup_skill_template_is_fully_recognized(self):
        """Same contract for the booley.toml the setup skill hands to projects."""
        import booley

        template = (
            Path(booley.__file__).parent
            / "data"
            / "skills"
            / "booley-setup"
            / "BOOLEY_TEMPLATE.toml"
        )
        tables = set(tomllib.loads(template.read_text(encoding="utf-8")))

        assert tables <= project_schema.KNOWN_BOOLEY_TOML_TABLES, (
            f"setup template offers unrecognized tables: "
            f"{tables - project_schema.KNOWN_BOOLEY_TOML_TABLES}"
        )

    def test_known_and_retired_tables_do_not_overlap(self):
        """A table cannot be both live and retired — the retired hint would
        never fire, or the known set would silence a real migration."""
        assert not (
            project_schema.KNOWN_BOOLEY_TOML_TABLES
            & set(project_schema.RETIRED_BOOLEY_TOML_TABLES)
        )


def test_riscv_image_with_a_missing_document_fails_with_the_rebuild_fix(tmp_path, monkeypatch):
    """A RISC-V image missing an offline document FAILs; the other probes still pass."""
    booley_dir = write_project(tmp_path)
    patch_doctor_environment(monkeypatch, tmp_path, booley_dir)
    monkeypatch.setenv("BOOLEY_SANDBOX_FLAVOR", "riscv")
    _answer_command(monkeypatch, lambda cmd: "riscv-debug-specification.pdf" in cmd, returncode=1)

    result = run_doctor(tmp_path)

    complete = "RISC-V offline specs complete at $BOOLEY_RISCV_DOCS"
    assert [(f.severity, f.fix) for f in result.findings if f.message == complete] == [
        (Severity.FAIL, eda_environment.RISCV_IMAGE_FIX)
    ]
    # Every-document and per-document coverage: tests/audit/test_eda_environment.py.
    assert "riscv32-unknown-elf-gcc" in finding_messages(result, Severity.PASS)


def test_doctor_fails_when_job_logs_tracked(tmp_path, monkeypatch, capsys):
    booley_dir = write_project(tmp_path)
    patch_doctor_environment(monkeypatch, tmp_path, booley_dir)
    base_run = doctor.subprocess.run

    def run_with_tracked_logs(cmd, **kwargs):
        if cmd[:4] == ["git", "ls-files", "--", "common/job_logs"]:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="common/job_logs/session/a0f4\n", stderr=""
            )
        return base_run(cmd, **kwargs)

    monkeypatch.setattr(doctor.subprocess, "run", run_with_tracked_logs)

    rc = doctor.run_doctor(argparse.Namespace(verbose=False, deep=False), tmp_path)

    output = capsys.readouterr().out
    assert rc == 1
    assert "common/job_logs/ has 1 tracked file(s)" in output
    assert "git rm -r --cached common/job_logs" in output


def test_doctor_sim_dry_run_follows_tb_top_resolution(tmp_path, monkeypatch):
    # No static tb_top source exists: a leftover configs.toml pinning one does not stop the skip.
    booley_dir = write_project(tmp_path)
    (booley_dir / "config" / "configs.toml").write_text(
        '[lint_fast]\ndefines = []\ntop_module = "dut"\ntb_top = "tb"\n', encoding="utf-8"
    )
    patch_doctor_environment(monkeypatch, tmp_path, booley_dir)
    _answer_command(
        monkeypatch,
        lambda argv: "booley.flows.sim" in argv,
        returncode=2,
        stderr="sim: --tb-top is required when running outside a state-backed run",
    )

    result = run_doctor(tmp_path)

    message = "sim dry-run [sim_fast] skipped - tb_top is resolved at runtime"
    assert [f.severity for f in result.findings if f.message.startswith(message)] == [
        Severity.SKIP
    ]
    assert result.exit_code == 0


# ---------------------------------------------------------------------------
# .core audit (ADR 0022 Phases 6-7), driven through a whole Doctor run
# ---------------------------------------------------------------------------


_RTL_TB = "  rtl: {files: [rtl/dut.sv]}\n  tb: {files: [tb/tb.sv], tags: [tb]}\n"


def _core_project(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    files: dict[str, str | None],
    *,
    sim: str = "",
    toml: str = "",
) -> Path:
    """The `write_project` fixture plus *files* (None deletes), patched for a run.

    *sim* is TOML added to the fixture's `[flows.sim]` table; *toml* is appended to `booley.toml`.
    """
    booley_dir = write_project(tmp_path)
    config = booley_dir / "config" / "booley.toml"
    config.write_text(
        config.read_text(encoding="utf-8").replace("[flows.sim]\n", f"[flows.sim]\n{sim}") + toml,
        encoding="utf-8",
    )
    for relative, text in files.items():
        path = tmp_path / relative
        if text is None:
            path.unlink()
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    patch_doctor_environment(monkeypatch, tmp_path, booley_dir)
    return booley_dir


def _core(name: str, targets: str, filesets: str = _RTL_TB) -> str:
    """CAPI2 text for core *name* with the given fileset and Target blocks."""
    return f"CAPI=2:\nname: ::{name}:0\nfilesets:\n{filesets}targets:\n{targets}"


def _target(
    name: str,
    flow: str = "sim",
    options: str = "tool: verilator",
    filesets: str = "rtl, tb",
    top: str = "tb",
    *,
    doctor: bool = False,
) -> str:
    """A Target block; *doctor* marks it as the Doctor Target of its Flow."""
    marker = f", booley: {{doctor: [{flow}]}}" if doctor else ""
    return (
        f"  {name}:\n    flow: {flow}\n    flow_options: {{{options}{marker}}}\n"
        f"    filesets: [{filesets}]\n    toplevel: {top}\n"
    )


def _rows(result: doctor.DoctorRunResult, severity: Severity, text: str) -> list[str]:
    """Messages of *severity* that contain *text* (a Target name in quotes, a phrase)."""
    return [f.message for f in result.findings if f.severity is severity and text in f.message]


def _warnings(result: doctor.DoctorRunResult, check_id: str) -> dict[str, str]:
    """Subject to message of the active WARN rows with *check_id*."""
    return {
        str(f.subject): f.message
        for f in result.findings
        if f.severity is Severity.WARN and f.check_id == check_id
    }


def test_cores_left_in_booley_cores_warn_with_migration_steps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cores an older Stealth setup left in .booley/cores warn once and say how to move them."""
    _core_project(
        tmp_path,
        monkeypatch,
        {
            ".booley/config/cores/legacy.core": "CAPI=2:\nname: ::legacy:0\n",
            ".booley/config/cores/sub/other.core": "CAPI=2:\nname: ::other:0\n",
        },
    )

    result = run_doctor(tmp_path)

    (message,) = _warnings(result, "stealth.booley-dir-cores").values()
    assert "legacy.core" in message and "sub/other.core" in message
    (fix,) = _fixes(result, message)
    assert "booley targets" in fix
    assert not _rows(result, Severity.FAIL, ".booley/config/cores")


class TestCoreAudit:
    def test_project_without_a_core_fails(self, tmp_path, monkeypatch):
        # ADR 0039: a resolvable .core Target is a precondition, so a Project
        # without one is a setup failure, not a skip.
        _core_project(tmp_path, monkeypatch, {"unit.core": None})

        assert _rows(run_doctor(tmp_path), Severity.FAIL, "project has no .core")

    def test_each_unusable_target_fails(self, tmp_path, monkeypatch):
        all_fs = _RTL_TB + "  all: {files: [rtl/dut.sv, tb/tb.sv]}\n"
        design = _core(
            "design",
            _target("sim_untagged", filesets="all") + _target("sim_empty", filesets=""),
            all_fs,
        )

        def defines(label, shapes):
            return _core(
                f"defines_{label}",
                "".join(
                    _target(
                        f"sim_{name}", options=f"tool: verilator, defines: {shape}", doctor=True
                    )
                    for name, shape in shapes
                ),
            )

        _core_project(
            tmp_path,
            monkeypatch,
            {
                "design.core": design,
                # No Flow applies `flow_options.defines`: the key fails by presence, even
                # when null. A null value also fails CAPI2 validation, which makes FuseSoC
                # ignore its whole core, so it needs a core of its own.
                "defines.core": defines(
                    "values", (("map", "{A: 1}"), ("list", "[A, B=2]"), ("string", "A"))
                ),
                "defines_null.core": defines("null", (("null", ""),)),
                ".booley/config/tests.toml": '[sim_fast]\nselect = "not-a-plusarg with spaces"\n',
            },
        )

        result = run_doctor(tmp_path)

        failures = {f.message: f.fix for f in result.findings if f.severity is Severity.FAIL}
        assert _rows(
            result, Severity.FAIL, "sim Target 'sim_untagged' has files but none tagged tags:[tb]"
        )
        assert _rows(result, Severity.FAIL, "sim Target 'sim_empty' stages zero files")
        for name in ("map", "list", "string", "null"):
            [fix] = [
                fix
                for message, fix in failures.items()
                if f"#sim_{name}'" in message and "flow_options.defines" in message
            ]
            assert "vlogdefine" in fix
        assert _rows(result, Severity.FAIL, "tests.toml invalid")

    @pytest.mark.parametrize("waived", [False, True], ids=["warn", "waived"])
    def test_selected_native_dependency_reaches_the_report(self, tmp_path, monkeypatch, waived):
        fs = _RTL_TB + "  cpp: {files: [tb/harness.cc], file_type: cppSource}\n"
        files = {
            "design.core": _core(
                "design", _target("sim_cpp", filesets="rtl, tb, cpp", doctor=True), fs
            ),
            "tb/harness.cc": "#include <libelf.h>\n",
        }
        if waived:
            files[".booley/config/doctor-waivers.toml"] = (
                "version = 1\n\n[[waiver]]\n"
                'check = "sandbox.native-dependency-missing"\n'
                'subject = "libelf-dev"\n'
                'reason = "image built elsewhere"\n'
                "permanent = true\n"
            )
        _core_project(tmp_path, monkeypatch, files)

        result = run_doctor(tmp_path)

        rows = [f for f in result.findings if f.check_id == "sandbox.native-dependency-missing"]
        assert [(f.severity, f.subject) for f in rows] == [
            (Severity.WAIVED if waived else Severity.WARN, "libelf-dev")
        ]
        assert "tb/harness.cc" in rows[0].message
        assert result.counts["waived"] == int(waived)
        if waived:
            messages = [f.message for f in result.findings]
            assert messages[messages.index(rows[0].message) - 1].startswith("tests.toml not")

    def test_core_security_structural_failures_and_retired_waiver(self, tmp_path, monkeypatch):
        waiver = (
            'version = 1\n\n[[waiver]]\ncheck = "core.security-scope-advisory"\n'
            'subject = "design.core:-"\nreason = "existing project waiver"\npermanent = true\n'
        )
        clean_core = (
            _core("design", _target("sim_gen", filesets="rtl, tb"))
            + "generators:\n  gen:\n    command: rtl/gen.py\n"
        )
        clean_root = tmp_path / "clean"
        clean_root.mkdir()
        files = {
            "design.core": clean_core,
            "rtl/gen.py": "print('generated')\n",
            ".booley/config/doctor-waivers.toml": waiver,
        }
        _core_project(clean_root, monkeypatch, files)
        clean_result = run_doctor(clean_root, verbose=True)
        assert clean_result.exit_code == 0 and clean_result.counts["waived"] == 0
        assert not any(f.check_id == "core.security-scope-advisory" for f in clean_result.findings)
        pass_msg = ".core security validation passed (no fpga hooks / expr-params)"
        assert _rows(clean_result, Severity.PASS, pass_msg)
        note_msg = (
            "Doctor waiver did not match an active warning: "
            "core.security-scope-advisory subject='design.core:-'"
        )
        assert _rows(clean_result, Severity.NOTE, note_msg)

        failing_core = (
            f"CAPI=2:\nname: ::design:0\nfilesets:\n{_RTL_TB}"
            "parameters:\n  width:\n    datatype: expression\n    paramtype: vlogparam\n"
            "targets:\n  fpga_impl:\n    flow: generic\n    flow_options: {tool: vivado}\n"
            "    filesets: [rtl]\n    toplevel: dut\n    hooks:\n      post_build: [run_bitstream]\n"
        )
        failing_root = tmp_path / "failing"
        failing_root.mkdir()
        _core_project(failing_root, monkeypatch, {"design.core": failing_core})
        failing_result = run_doctor(failing_root)
        assert failing_result.exit_code == 1
        assert _rows(failing_result, Severity.FAIL, ".core security [fpga_hook]")
        assert _rows(failing_result, Severity.FAIL, ".core security [expr_param]")

    def test_each_root_target_partition_is_read_once(self, tmp_path, monkeypatch):
        core = _core(
            "design",
            _target("sim", doctor=True) + _target("lint", flow="lint", filesets="rtl", top="dut"),
        )
        (tmp_path / "rtl").mkdir()
        (tmp_path / "tb").mkdir()
        (tmp_path / "rtl" / "dut.sv").write_text("module dut; endmodule\n", encoding="utf-8")
        (tmp_path / "tb" / "tb.sv").write_text(
            '$display("[SIM_RESULT] PASSED");\n', encoding="utf-8"
        )
        (tmp_path / "design.core").write_text(core, encoding="utf-8")
        (tmp_path / ".booley").mkdir()
        project = doctor.ProjectAudit(
            project_root=tmp_path,
            booley_dir=tmp_path / ".booley",
            booley_toml={},
            first_target="x",
        )
        original = doctor.TargetCatalog.inspect
        calls: list[str] = []

        def inspect(self, handle):
            result = original(self, handle)
            calls.append(handle.name)
            return result

        monkeypatch.setattr(doctor.TargetCatalog, "inspect", inspect)
        rec = _Rec()

        # Private: a whole Doctor run's Flow audit, design-size and native-dependency
        # phases inspect the same Targets too, so only a direct core-audit call isolates
        # the one-read-per-partition count.
        doctor._run_core_audit(project, rec.p, rec.w, rec.s, rec.f, _diagnostics=rec.d)

        assert rec.fails() == []
        # The core audit reads no root partition twice; the native-dependency
        # source collection runs last and reads the seed Target (sim) again.
        audit_reads = Counter(calls[:-1])
        assert "sim" in audit_reads
        assert set(audit_reads.values()) == {1}
        assert calls[-1] == "sim"

    def test_missing_fileset_target_fails_plain_doctor_and_is_not_first_target(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        broken = _core(
            "qa_broken",
            _target("sim_qa_broken", filesets="rtl, missing_fileset", top="dut"),
            "  rtl: {files: [rtl/dut.sv]}\n",
        )
        _core_project(tmp_path, monkeypatch, {"qa_broken.core": broken})

        with caplog.at_level(logging.WARNING, logger="fusesoc.coremanager"):
            result = run_doctor(tmp_path)

        assert result.exit_code == 1
        assert result.counts["fail"] >= 1
        assert any(
            f.severity is Severity.FAIL
            and "qa_broken.core" in f.message
            and "sim_qa_broken" in f.message
            and "missing_fileset" in f.message
            for f in result.findings
        )
        assert _rows(result, Severity.PASS, "first deep-check config: lint_fast")
        assert not _rows(result, Severity.PASS, "first deep-check config: sim_qa_broken")
        assert not any("Ignoring ::qa_broken:0" in record.message for record in caplog.records)
        catalog = TargetCatalog.build(tmp_path)
        with pytest.raises(FuseSocError, match="missing_fileset"):
            catalog.inspect(catalog.select("sim_qa_broken"))


# ---------------------------------------------------------------------------
# .core setup-gap checks added for the PICORV32 onboarding pass: cheap-pass
# CAPI2 schema, yosys-arch hint, untracked-file warning, backend-but-no-Target
# near-miss, and the multi-line output excerpt.
# ---------------------------------------------------------------------------


_RETIRED_PRELINT_IDS = {
    "sim.pass-sentinel-missing",
    "sim.trace-unavailable",
    "sim.trace-dump-undeclared",
    "core.icarus-sv-mode-missing",
    "core.interface-toplevel",
}


def test_target_metadata_keeps_yosys_arch_without_source_prelints(tmp_path, monkeypatch):
    fs = _RTL_TB + (
        "  cpp: {files: [sim/main.cpp], file_type: cppSource, tags: [tb]}\n"
        "  iface: {files: [rtl/eth_mac.sv]}\n"
    )
    design = _core(
        "design",
        # Each Target below once tripped a static source pre-lint Doctor no longer runs.
        _target(
            "sim_auto",
            options="tool: verilator, verilator_options: [--main]",
            filesets="rtl",
            top="dut",
        )
        + _target(
            "sim_bin",
            options="tool: verilator, verilator_options: [--binary]",
            filesets="rtl",
            top="dut",
        )
        + _target("sim_exe", filesets="rtl, cpp", top="dut")
        + _target("sim_ic", options="tool: icarus", filesets="rtl, tb")
        + _target("lint_iface", flow="lint", filesets="iface", top="eth_mac")
        + _target(
            "synth_noarch", flow="generic", options="tool: yosys", filesets="rtl", top="dut"
        ),
        fs,
    )
    main = (
        '#include "verilated_vcd_c.h"\n'
        'int main() { VerilatedVcdC* tfp = new VerilatedVcdC; tfp->open("sim.vcd"); }\n'
    )
    iface = "module eth_mac (\n    taxi_axis_if.snk s_axis_tx\n);\nendmodule\n"
    _core_project(
        tmp_path,
        monkeypatch,
        {
            "design.core": design,
            "sim/main.cpp": main,
            "rtl/eth_mac.sv": iface,
            "tb/tb.sv": "module tb; endmodule\n",
        },
    )

    result = run_doctor(tmp_path)

    assert not [f for f in result.findings if f.check_id in _RETIRED_PRELINT_IDS]
    arch = [f for f in result.findings if f.check_id == "core.yosys-arch-missing"]
    assert [f.subject for f in arch] == ["synth_noarch"]
    assert "flow_options.arch" in arch[0].message and "requires" in arch[0].message
    assert _rows(
        result, Severity.PASS, "synth Target 'synth_fast' (yosys) declares flow_options.arch"
    )


_BAD_DEPEND_CORE = """\
CAPI=2:
name: ::demo:0
filesets:
  tb:
    files: [tb/tb.sv: {file_type: systemVerilogSource}]
    depend: not_a_list
targets:
  sim:
    flow: sim
    flow_options: {booley: {doctor: [sim]}}
    filesets: [tb]
"""


_MISPLACED_BOOLEY_CORE = """\
CAPI=2:
name: acme:ip:picorv32_impl:0
filesets:
  rtl:
    files: [rtl/top.sv: {file_type: systemVerilogSource}]
targets:
  lint_core:
    flow: lint
    flow_options: {tool: verilator, booley: {doctor: [lint]}}
    filesets: [rtl]
    toplevel: top
  synth_core:
    flow: generic
    flow_options: {tool: yosys, arch: xilinx, booley: {doctor: [synth]}}
    filesets: [rtl]
    toplevel: top
  fpga_core:
    flow: generic
    flow_options: {tool: vivado, part: xc7a35tcsg324-1}
    booley: {doctor: [fpga]}
    filesets: [rtl]
    toplevel: top
"""


# ---------------------------------------------------------------------------
# Custom [sandbox].image freshness vs .booley/common/docker/Dockerfile (item 5)
# ---------------------------------------------------------------------------


def _write_project_dockerfile(proj: Path, mtime: float) -> Path:
    docker_dir = proj / ".booley" / "common" / "docker"
    docker_dir.mkdir(parents=True, exist_ok=True)
    dockerfile = docker_dir / "Dockerfile"
    dockerfile.write_text("FROM booley-sandbox\n", encoding="utf-8")
    os.utime(dockerfile, (mtime, mtime))
    return dockerfile


# ---------------------------------------------------------------------------
# Large-design advisory for --deep budgets (item 3 / F5)
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Worktree prune guard (ADR 0028 Decision 10) — _check_worktree_prune_guard
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("row", ["never", "unset", "wrong-value", "not-a-repo"])
def test_worktree_prune_guard(row, tmp_path, monkeypatch):
    """Worktrees hold container paths; a host `git gc` prunes them unless the guard is `never`."""
    project = tmp_path / "it's a project"
    project.mkdir()
    booley_dir = write_project(project)
    patch_doctor_environment(monkeypatch, project, booley_dir)
    answers = {
        "never": {"stdout": "never\n"},
        "unset": {"returncode": 1},
        "wrong-value": {"stdout": "3.months.ago\n"},
    }
    if row == "not-a-repo":
        _answer_command(
            monkeypatch,
            lambda cmd: (
                cmd[:3] == ["git", "-C", str(project)] and cmd[-2:] == ["rev-parse", "--git-dir"]
            ),
            returncode=128,
        )
    else:
        _answer_command(monkeypatch, lambda cmd: "gc.worktreePruneExpire" in cmd, **answers[row])

    result = run_doctor(project)

    fails = [f for f in result.findings if "gc.worktreePruneExpire" in f.message]
    if row == "never":
        assert [f.severity for f in fails] == [Severity.PASS]
    elif row == "not-a-repo":
        assert fails == []
        assert "worktree prune guard: Project Root is not a git repo" in finding_messages(
            result, Severity.SKIP
        )
    else:
        (fail,) = fails
        assert fail.severity is Severity.FAIL
        assert fail.fix == f"git -C {quote_arg(str(project))} config gc.worktreePruneExpire never"
        assert ("'3.months.ago'" in fail.message) is (row == "wrong-value")


# ---------------------------------------------------------------------------
# ADR 0028 Decision 12 — memory invariant, runtime checks, developer probe
# ---------------------------------------------------------------------------

_GIB = 1024**3


def _adr28_project(tmp_path: Path, *, booley_toml: dict | None = None) -> doctor.ProjectAudit:
    pd = tmp_path / ".booley"
    pd.mkdir(exist_ok=True)
    return doctor.ProjectAudit(
        project_root=tmp_path, booley_dir=pd, booley_toml=booley_toml or {}, first_target="x"
    )


def _edit_booley_toml(booley_dir: Path, old: str, new: str) -> None:
    path = booley_dir / "config" / "booley.toml"
    text = path.read_text(encoding="utf-8")
    assert old in text
    path.write_text(text.replace(old, new), encoding="utf-8")


@pytest.mark.parametrize(
    "row",
    [
        "unset",
        "unparseable",
        "no-project",
        "inside-applied",
        "inside-unaligned",
        "inside-unapplied",
        "inside-unreadable",
        "inside-hand-written-unreadable",
        "inside-hand-written-unapplied",
    ],
)
def test_sandbox_memory(row, tmp_path, monkeypatch):
    """ADR 0087: ``[sandbox].memory`` sizes the Memory Budget; inside the Sandbox, the live limit does."""
    booley_dir = _setup_sandbox_memory_row(row, tmp_path, monkeypatch)
    if row == "unset":
        _edit_booley_toml(booley_dir, 'memory = "16g"\n', "")
    elif row == "unparseable":
        _edit_booley_toml(booley_dir, '"16g"', '"8 gigs"')
    elif row == "no-project":
        (booley_dir / "config" / "booley.toml").write_text("[project\n", encoding="utf-8")
    elif row == "inside-unaligned":
        _edit_booley_toml(booley_dir, '"16g"', '"17179869185"')
    elif row.endswith("unapplied"):
        _edit_booley_toml(booley_dir, '"16g"', '"2290m"')

    result = run_doctor(tmp_path)

    if row.startswith("inside-"):
        _assert_inside_sandbox_memory(row, result)
        return
    warns = finding_messages(result, Severity.WARN, check_id="sandbox.memory-unset")
    drift = finding_messages(result, Severity.WARN, check_id="sandbox.memory-drift")
    assert drift == []
    if row == "no-project":
        assert warns == []
        assert "sandbox memory skipped - no valid project config" in finding_messages(
            result, Severity.SKIP
        )
    elif row == "unparseable":
        assert warns == []
        fails = finding_messages(result, Severity.FAIL)
        assert any("[sandbox].memory" in m and "unparseable" in m for m in fails), fails
        assert not any("falls back to installed memory" in f.message for f in result.findings)
        assert result.exit_code == 1
    else:
        (warning,) = warns
        assert "the Memory Budget falls back to installed memory" in warning
        assert "unparseable" not in warning
        assert "memory_budget" not in warning


def _setup_sandbox_memory_row(row, tmp_path, monkeypatch):
    """Set up a Project and a fake cgroup limit file; return the Booley Directory."""
    if row.startswith("inside-"):
        sandbox = (
            RuntimeLocation.HAND_WRITTEN_SANDBOX
            if "hand-written" in row
            else RuntimeLocation.ISSUED_SANDBOX
        )
        runtime_setup(tmp_path, monkeypatch, sandbox=sandbox)
        booley_dir = tmp_path / ".booley"
    else:
        booley_dir = write_project(tmp_path)
        patch_doctor_environment(monkeypatch, tmp_path, booley_dir)
    cgroup = tmp_path / "memory.max"
    monkeypatch.setattr(doctor.resource_policy, "CGROUP_MEMORY_LIMIT_PATHS", (cgroup,))
    if not row.endswith("unreadable"):
        cgroup.write_text(f"{16 * _GIB}\n", encoding="utf-8")
    return booley_dir


def _assert_inside_sandbox_memory(row, result):
    warns = finding_messages(result, Severity.WARN, check_id="sandbox.memory-unset")
    drift = finding_messages(result, Severity.WARN, check_id="sandbox.memory-drift")
    passes = finding_messages(result, Severity.PASS)
    live_pass = "[sandbox].memory = 16g: the Sandbox's memory limit, which sizes the Memory Budget"
    assert warns == []
    if row in {"inside-applied", "inside-unaligned"}:
        assert drift == []
        assert live_pass in passes
    elif row.startswith("inside-hand-written"):
        assert drift == []
        (note,) = [m for m in finding_messages(result, Severity.NOTE) if "cannot be applied" in m]
        assert "which Booley did not create: the Memory Budget " in note
        assert note.endswith(
            "uses installed memory"
            if row.endswith("unreadable")
            else "uses this Sandbox's own memory limit of 16g, set by its devcontainer spec"
        )
        assert "on the host" not in note + _fixes(result, note)[0]
    elif row == "inside-unapplied":
        (warning,) = drift
        assert "'2290m'" in warning
        assert "still 16g" in warning
        assert "`booley session refresh`" in _fixes(result, warning)[0]
    else:
        (warning,) = drift
        assert "no readable memory limit" in warning
        assert not any(m.startswith("[sandbox].memory") for m in passes)
        assert _fixes(result, warning) == [f"recreate the Sandbox: {UNKNOWN_SANDBOX_STEPS}"]


def test_sandbox_swap(tmp_path, monkeypatch):
    """ADR 0087: Doctor warns on a ``[sandbox].swap`` the Docker host cannot back."""
    for row in (
        "fits",
        "sub-gib",
        "over-host-swap",
        "over-host-total",
        "unparseable",
        "host-unknown",
    ):
        root = tmp_path / row
        root.mkdir()
        _assert_sandbox_swap_row(row, root, monkeypatch)


def _assert_sandbox_swap_row(row, tmp_path, monkeypatch):
    booley_dir = write_project(tmp_path)
    if row == "sub-gib":
        _edit_booley_toml(booley_dir, 'memory = "16g"\n', 'memory = "180m"\n')
    patch_doctor_environment(monkeypatch, tmp_path, booley_dir)
    # memory 16g on a Docker host with 32g of memory and 16g of swap.
    fake_sandbox_meminfo(monkeypatch, tmp_path)
    if row == "over-host-swap":
        _edit_booley_toml(booley_dir, 'memory = "16g"\n', 'memory = "16g"\nswap = "20g"\n')
    elif row == "over-host-total":
        fake_sandbox_meminfo(monkeypatch, tmp_path, memory_gib=8, swap_gib=4)
        _edit_booley_toml(booley_dir, 'memory = "16g"\n', 'memory = "16g"\nswap = "2g"\n')
    elif row == "unparseable":
        _edit_booley_toml(booley_dir, 'memory = "16g"\n', 'memory = "16g"\nswap = "lots"\n')
    elif row == "host-unknown":
        (tmp_path / "meminfo").unlink()

    result = run_doctor(tmp_path)

    warns = finding_messages(result, Severity.WARN, check_id="sandbox.swap-unbacked")
    if row == "fits":
        assert warns == []
        assert (
            "[sandbox].swap: the Sandbox may swap up to 4g beyond its memory"
            in finding_messages(result, Severity.PASS)
        )
    elif row == "sub-gib":
        assert warns == []
        passes = finding_messages(result, Severity.PASS)
        assert (
            "[sandbox].memory = 180m: the Sandbox's memory limit, which sizes the Memory Budget"
            in passes
        )
        assert "[sandbox].swap: the Sandbox may swap up to 45m beyond its memory" in passes
    elif row == "host-unknown":
        assert warns == []
        assert any(
            "the Docker host's swap is unknown: cannot read /proc/meminfo" in m
            for m in finding_messages(result, Severity.SKIP)
        )
    elif row == "unparseable":
        assert warns == []
        fails = finding_messages(result, Severity.FAIL)
        assert any("'lots' is unparseable" in m for m in fails), fails
        assert not any("default swap limit applies" in f.message for f in result.findings)
        assert result.exit_code == 1
    else:
        assert len(warns) == 1
        warning = warns[0]
        expected = {
            "over-host-swap": "20g is more than the 16g of swap the Docker host has",
            "over-host-total": "18g is more than the 12g of memory plus swap",
        }[row]
        assert expected in warning


def test_hand_written_sandbox_doctor_names_no_host_steps(tmp_path, monkeypatch):
    """A Sandbox Booley did not create is rebuilt from its own spec: no finding names a host step."""
    runtime_setup(tmp_path, monkeypatch, sandbox=RuntimeLocation.HAND_WRITTEN_SANDBOX)
    _edit_booley_toml(tmp_path / ".booley", 'memory = "16g"\n', 'memory = "16g"\nswap = "20g"\n')
    meminfo = tmp_path / "meminfo"
    meminfo.write_text("MemTotal: 8388608 kB\nSwapTotal: 0 kB\n", encoding="utf-8")
    monkeypatch.setattr(doctor, "_PROC_MEMINFO", meminfo)

    result = run_doctor(tmp_path)

    assert any(
        "Booley did not create this Sandbox, so [sandbox].swap is not applied here" in m
        for m in finding_messages(result, Severity.SKIP)
    )
    assert finding_messages(result, Severity.WARN, check_id="sandbox.swap-unbacked") == []
    for finding in result.findings:
        if finding.check_id == "sandbox.git-identity-override":
            continue  # names the hand-written path beside the issued one
        text = f"{finding.message}\n{finding.fix}".split("or on the host:")[0]
        for host_step in ("session refresh", "session up", "on the host", "Rebuild Container"):
            assert host_step not in text, finding


def test_sandbox_swap_fails_on_a_non_string_setting(tmp_path, monkeypatch):
    booley_dir = write_project(tmp_path)
    patch_doctor_environment(monkeypatch, tmp_path, booley_dir)
    _edit_booley_toml(booley_dir, 'memory = "16g"\n', 'memory = "16g"\nswap = 0\n')
    result = run_doctor(tmp_path)
    assert finding_messages(result, Severity.WARN, check_id="sandbox.swap-unbacked") == []
    fails = finding_messages(result, Severity.FAIL)
    assert any("swap = 0 is not a string" in m for m in fails), fails
    assert result.exit_code == 1


def test_sandbox_swap_skips_without_memory_or_project(tmp_path, monkeypatch):
    booley_dir = write_project(tmp_path)
    patch_doctor_environment(monkeypatch, tmp_path, booley_dir)
    _edit_booley_toml(booley_dir, 'memory = "16g"\n', "")
    result = run_doctor(tmp_path)
    assert any(
        "no swap limit without a parseable" in m for m in finding_messages(result, Severity.SKIP)
    )

    (booley_dir / "config" / "booley.toml").write_text("[project\n", encoding="utf-8")
    result = run_doctor(tmp_path)
    assert "sandbox swap skipped - no valid project config" in finding_messages(
        result, Severity.SKIP
    )


def test_sandbox_swap_reads_the_host_inside_the_sandbox(tmp_path, monkeypatch):
    meminfo = tmp_path / "meminfo"
    meminfo.write_text("MemTotal: 8388608 kB\nSwapTotal: 0 kB\n", encoding="utf-8")
    monkeypatch.setattr(doctor, "_PROC_MEMINFO", meminfo)
    host, why = doctor._read_host_memory()
    assert why == ""
    assert (host.memory_bytes, host.swap_bytes) == (8 * 1024**3, 0)

    meminfo.write_text("nothing\n", encoding="utf-8")
    host, why = doctor._read_host_memory()
    assert host is None
    assert "cannot read /proc/meminfo" in why


def _prepare_row(monkeypatch, row):
    if row == "inside-marker":
        # The Sandbox owns these probes; answer them healthy.
        monkeypatch.setattr(web_isolation, "policy_error", lambda: None)


def test_runtime_marker_fix_for_a_hand_written_sandbox(tmp_path, monkeypatch):
    runtime_setup(
        tmp_path, monkeypatch, marker=False, sandbox=RuntimeLocation.HAND_WRITTEN_SANDBOX
    )

    (warning,) = finding_messages(
        run_doctor(tmp_path), Severity.WARN, check_id="sandbox.runtime-marker"
    )

    assert warning.endswith(
        "set BOOLEY_CONTAINER=1 in this Sandbox's devcontainer spec (containerEnv), "
        "then rebuild the Sandbox"
    )


@pytest.mark.parametrize(
    "row", ["inside-marker", "inside-fallback", "inside-unwritable", "inside-no-project"]
)
def test_runtime_location(row, tmp_path, monkeypatch):
    """ADR 0028: the BOOLEY_CONTAINER marker and the slot store in the Sandbox."""
    options = {
        "inside-marker": {"app": "claude"},
        "inside-fallback": {"marker": False},
        "inside-no-project": {"valid": False},
        "inside-unwritable": {"slots": "file-not-dir/slots"},
    }.get(row, {})
    if row == "inside-unwritable":
        (tmp_path / "file-not-dir").write_text("", encoding="utf-8")  # mkdir under a file fails
    runtime_setup(tmp_path, monkeypatch, **options)
    _prepare_row(monkeypatch, row)

    result = run_doctor(tmp_path)

    passes = finding_messages(result, Severity.PASS)
    warns = finding_messages(result, Severity.WARN, check_id="sandbox.runtime-marker")
    skips = finding_messages(result, Severity.SKIP)
    if row == "inside-marker":
        assert any("BOOLEY_CONTAINER=1 set" in m for m in passes)
        assert "agent provider-side web access disabled" in passes
        assert any("Memory Reservation store root writable" in m for m in passes)
        assert not any("nested Docker" in m for m in skips)
        assert not any("HOST" in m for m in finding_messages(result))
    elif row == "inside-fallback":
        (warning,) = warns
        assert "/.dockerenv fallback" in warning
        assert f"recreate the Sandbox: {UNKNOWN_SANDBOX_STEPS}" in warning
        assert "VS Code" not in warning
        assert "--force" not in warning
        assert any("Memory Reservation store root writable" in m for m in passes)
    elif row == "inside-unwritable":
        assert any(
            "Memory Reservation store root not writable" in m
            for m in finding_messages(result, Severity.FAIL)
        )
    else:
        assert "Sandbox Git identity checks skipped - project config invalid" in skips


_SANDBOX_PAYLOAD = (
    "verilator",
    "iverilog",
    "sv2v",
    "ripgrep",
    "bwave binary (native)",
    "booley package in container",
    "agent provider-side web access disabled",
)


def _yosys_fails_to_launch(argv: list[str], _env: dict[str, str]) -> None:
    if argv == ["yosys", "-V"]:
        raise PermissionError(13, "x")


@pytest.mark.parametrize(
    "sandbox", [RuntimeLocation.ISSUED_SANDBOX, RuntimeLocation.HAND_WRITTEN_SANDBOX]
)
def test_sandbox_checks_its_own_payload_in_place(sandbox, tmp_path, monkeypatch):
    calls = runtime_setup(tmp_path, monkeypatch, sandbox=sandbox)
    _prepare_row(monkeypatch, "inside-marker")
    monkeypatch.delenv("BOOLEY_SANDBOX_FLAVOR", raising=False)
    _answer_command(monkeypatch, lambda cmd: cmd == ["bwave", "gui", "--help"], returncode=1)
    answer_doctor_commands(monkeypatch, _yosys_fails_to_launch)

    result = run_doctor(tmp_path)

    passes = finding_messages(result, Severity.PASS)
    assert [passes.count(name) for name in _SANDBOX_PAYLOAD] == [1] * len(_SANDBOX_PAYLOAD)
    assert _fixes(result, "bwave CLI on PATH is the wrapper") == [
        "rebuild the sandbox image — its ~/.cargo/bin/bwave shadows the wrapper on PATH"
    ]
    assert _fixes(result, "yosys (timeout/error)") == ["rebuild sandbox image"]
    assert ["verilator", "--version"] in calls
    assert not any("risc" in m.lower() for m in finding_messages(result))
    assert not any("nested Docker" in m for m in finding_messages(result, Severity.SKIP))


@pytest.mark.skipif(not hasattr(os, "getuid"), reason="the uid check is POSIX-only")
@pytest.mark.parametrize(
    ("row", "filesystem"),
    [("match", "ext4"), ("native", "ext4"), ("remapped", "fakeowner"), ("unknown", None)],
)
def test_sandbox_compares_its_uid_with_the_booley_dir_owner(
    row, filesystem, tmp_path, monkeypatch
):
    runtime_setup(tmp_path, monkeypatch)
    _prepare_row(monkeypatch, "inside-marker")
    booley_dir = tmp_path / ".booley"
    mount_booley_dir(monkeypatch, booley_dir, filesystem)
    owner = booley_dir.stat().st_uid
    if row != "match":
        monkeypatch.setattr(doctor.os, "getuid", lambda: owner + 1)  # boundary: Sandbox user uid

    result = run_doctor(tmp_path)

    rows = [
        (f.severity, f.message, f.fix, f.check_id)
        for f in result.findings
        if "agent uid" in f.message or f.check_id == "sandbox.uid-probe"
    ]
    assert (
        rows
        == {
            "match": [
                (Severity.PASS, f"container agent uid {owner} matches .booley owner", "", None)
            ],
            "native": [
                (
                    Severity.FAIL,
                    f"container agent uid {owner + 1} != .booley owner uid {owner}; "
                    "bind-mounted files are unwritable in the sandbox",
                    f"rebuild the sandbox image with the agent user pinned to host uid {owner}",
                    None,
                )
            ],
            "remapped": [],
            "unknown": [
                (
                    Severity.WARN,
                    "could not read this Sandbox's mount table to tell whether the host remaps "
                    "bind-mount ownership",
                    "",
                    "sandbox.uid-probe",
                )
            ],
        }[row]
    )


_CUSTOM_FLOW = (
    "from booley.flows.base import BooleyFlow\n\n\n"
    "class CustomFlow(BooleyFlow):\n"
    '    name = "custom_flow"\n'
    '    description = "A project Flow."\n'
)


@pytest.mark.parametrize("row", ["custom-and-specialist", "none", "builtin-only"])
def test_disabled_endpoints_note(row, tmp_path, monkeypatch):
    """One NOTE names disabled Specialists and custom Flows, never a built-in Flow."""
    booley_dir = write_project(tmp_path)
    patch_doctor_environment(monkeypatch, tmp_path, booley_dir)
    disabled = {
        "custom-and-specialist": ("flows.custom_flow", "flows.lint", "specialists.reviewer"),
        "builtin-only": ("flows.lint",),
    }.get(row, ())
    for name in disabled:
        if name == "flows.lint":  # the fixture Project already declares this table
            _edit_booley_toml(booley_dir, "[flows.lint]\n", "[flows.lint]\nenabled = false\n")
        else:
            toml = booley_dir / "config" / "booley.toml"
            toml.write_bytes(toml.read_bytes() + f"\n[{name}]\nenabled = false\n".encode())
    if row == "custom-and-specialist":
        (booley_dir / "config" / "mcp_tools").mkdir()
        (booley_dir / "config" / "mcp_tools" / "custom_flow.py").write_text(
            _CUSTOM_FLOW, encoding="utf-8"
        )

    result = run_doctor(tmp_path)

    notes = [m for m in finding_messages(result, Severity.NOTE) if "MCP endpoints disabled" in m]
    expected = ["MCP endpoints disabled in booley.toml: custom_flow, reviewer"]
    assert notes == (expected if row == "custom-and-specialist" else [])


def _selftest_run(tmp_path, monkeypatch, capsys, exit_by_kind, *, inside=False, stderr=""):
    """Run a whole deep Doctor with the sim fixture, answering each self-test launch by kind.

    *exit_by_kind* maps ``good`` / ``bad`` to an exit code or ``"timeout"``. Returns the result
    and one ``(argv, env, printed)`` per launch, *printed* being the text shown before it.
    """
    from tests.harness.test_doctor_selftest_builtin import _write_sim_bad_report

    if inside:
        runtime_setup(tmp_path, monkeypatch)
    else:
        patch_doctor_environment(monkeypatch, tmp_path, write_project(tmp_path))
    booley_dir = tmp_path / ".booley"
    write_bad_overlay(booley_dir)
    _deep_synth_writes_complete_report(monkeypatch, booley_dir)
    printed: list[str] = []

    def answer(argv, env):
        kind = env.get(doctor_selftest.INTERNAL_KIND_ENV)
        if kind is None:
            return None
        printed.append(colors.strip_ansi(capsys.readouterr().out))
        if exit_by_kind[kind] == "timeout":
            raise subprocess.TimeoutExpired(argv, 1)
        if kind == "bad" and exit_by_kind[kind] == 1:
            _write_sim_bad_report(argv, project=SimpleNamespace(booley_dir=booley_dir))
        return subprocess.CompletedProcess(
            argv, exit_by_kind[kind], stdout="", stderr=stderr if kind == "bad" else ""
        )

    launches = script_flow(monkeypatch, "sim", answer)
    result = run_doctor(tmp_path, deep=True, record_clean=True)
    selftest = [(argv, env) for argv, env in launches if doctor_selftest.INTERNAL_KIND_ENV in env]
    return result, [(argv, env, text) for (argv, env), text in zip(selftest, printed, strict=True)]


_GOOD_CASE = "sim self-test good case 'sim_fast'"
_BAD_CASE = "sim self-test bad case 'sim_fast + bad overlay'"
_INFRA_STDERR = (
    "Simulation Record execution failed: fusesoc run --setup --target sim_fast "
    "acme:lib:uart:1 failed (exit 1):\n"
    "INFO: Preparing acme:lib:uart:1\n"
    "ERROR: Unknown core 'missing:dep:core:0'\n"
)


@pytest.mark.parametrize(
    ("exit_by_kind", "stderr", "expected", "shown", "bad_fix_includes", "bad_fix_excludes"),
    [
        (
            {"good": 1, "bad": 0},
            "",
            [
                (Severity.FAIL, f"{_GOOD_CASE} did not pass (exit 1)"),
                (Severity.FAIL, f"{_BAD_CASE} FALSE-PASSED (exit 0) on a known-bad design"),
            ],
            (),
            ("{overlay_dir}", "verdict"),
            ("QA-4", "QA-5", "stale artifact"),
        ),
        (
            {"good": 0, "bad": 2},
            _INFRA_STDERR,
            [
                (Severity.PASS, f"{_GOOD_CASE} passes"),
                (
                    Severity.FAIL,
                    f"{_BAD_CASE} returned an infra error (exit 2) instead of a graded failure",
                ),
            ],
            # The tool's own output reaches the user, its reason line after the first included.
            tuple(_INFRA_STDERR.splitlines()),
            (
                "ERROR: Unknown core 'missing:dep:core:0'",
                "Simulation Flow error",
                "not an overlay configuration error",
            ),
            ("QA-4", "QA-5", "lint", "finding", "contract_error"),
        ),
        (
            {"good": 0, "bad": 2},
            "",
            [
                (Severity.PASS, f"{_GOOD_CASE} passes"),
                (
                    Severity.FAIL,
                    f"{_BAD_CASE} returned an infra error (exit 2) instead of a graded failure",
                ),
            ],
            (),
            ("simulation failed before grading", "not an overlay configuration error"),
            ("QA-4", "QA-5", "lint", "finding", "contract_error"),
        ),
        (
            {"good": 0, "bad": 2},
            "overlay staging failed\nfirst detail\n",
            [
                (Severity.PASS, f"{_GOOD_CASE} passes"),
                (
                    Severity.FAIL,
                    f"{_BAD_CASE} returned an infra error (exit 2) instead of a graded failure",
                ),
            ],
            ("overlay staging failed", "first detail"),
            ("overlay staging failed; first detail", "not an overlay configuration error"),
            ("QA-4", "QA-5", "lint", "finding", "contract_error"),
        ),
        (
            {"good": "timeout", "bad": 1},
            "",
            [
                (Severity.FAIL, f"{_GOOD_CASE} timed out after 4830s"),
                (Severity.PASS, f"{_BAD_CASE} correctly graded a failure"),
            ],
            # The remedy names the stage-specific knobs (084f0000b).
            ("[flows.sim].build_timeout_ms", "[flows.sim].timeout_ms"),
            (),
            (),
        ),
        (
            {"good": 0, "bad": 2},
            "Simulation Record execution failed: self-test overlay file matches no staged file in the resolved build tree: top.sv\n",
            [
                (Severity.PASS, f"{_GOOD_CASE} passes"),
                (
                    Severity.FAIL,
                    f"{_BAD_CASE} returned an infra error (exit 2) instead of a graded failure",
                ),
            ],
            ("matches no staged file in the resolved build tree: top.sv",),
            ("{overlay_dir}", "copyto", "src/"),
            ("QA-4", "QA-5", "lint"),
        ),
        (
            {"good": 0, "bad": 2},
            "Simulation Record execution failed: self-test overlay contains a symlink: bad.sv\n",
            [
                (Severity.PASS, f"{_GOOD_CASE} passes"),
                (
                    Severity.FAIL,
                    f"{_BAD_CASE} returned an infra error (exit 2) instead of a graded failure",
                ),
            ],
            ("self-test overlay contains a symlink: bad.sv",),
            ("{overlay_dir}", "non-empty regular files only", "no symlinks"),
            ("copyto", "src/", "QA-4", "QA-5", "lint"),
        ),
        (
            {"good": 0, "bad": 2},
            "Simulation Record execution failed: could not stage Doctor runtime view: Permission denied\n",
            [
                (Severity.PASS, f"{_GOOD_CASE} passes"),
                (
                    Severity.FAIL,
                    f"{_BAD_CASE} returned an infra error (exit 2) instead of a graded failure",
                ),
            ],
            ("could not stage Doctor runtime view: Permission denied",),
            ("Doctor runtime view", "[flows.sim].run_cwd"),
            ("copyto", "src/", "QA-4", "QA-5", "lint"),
        ),
        (
            {"good": 0, "bad": 2},
            "Simulation Record execution failed: could not remove Doctor runtime view /work/view: Permission denied\n",
            [
                (Severity.PASS, f"{_GOOD_CASE} passes"),
                (
                    Severity.FAIL,
                    f"{_BAD_CASE} returned an infra error (exit 2) instead of a graded failure",
                ),
            ],
            ("could not remove Doctor runtime view /work/view: Permission denied",),
            ("Doctor runtime view", "[flows.sim].run_cwd"),
            ("copyto", "src/", "QA-4", "QA-5", "lint"),
        ),
    ],
    ids=[
        "good-fails-bad-false-passes",
        "bad-infra-error",
        "bad-infra-error-empty-output",
        "bad-infra-error-non-colon",
        "good-timeout",
        "bad-overlay-unmatched",
        "bad-overlay-config",
        "bad-overlay-runtime-error",
        "bad-overlay-runtime-cleanup-error",
    ],
)
def test_deep_selftest_grades_each_fail_path(
    tmp_path,
    monkeypatch,
    capsys,
    exit_by_kind,
    stderr,
    expected,
    shown,
    bad_fix_includes,
    bad_fix_excludes,
):
    """--deep proves a verification Flow can DETECT a bad design."""
    result, launches = _selftest_run(tmp_path, monkeypatch, capsys, exit_by_kind, stderr=stderr)

    # Each launch drained the text printed before it.
    output = "".join(text for _argv, _env, text in launches)
    output += colors.strip_ansi(capsys.readouterr().out)
    rows = [(f.severity, f.message) for f in result.findings if "sim self-test" in f.message]
    assert rows == expected
    assert all(text in output for text in shown)
    # Each FAIL names its case's own report folder.
    folders = {
        kind: doctor_report_dir(tmp_path / ".booley", argv)
        for (argv, _env, _text), kind in zip(launches, ("good", "bad"), strict=True)
    }
    overlay_dir = str(tmp_path / ".booley" / "config" / "selftest" / "sim" / "bad-overlay")
    for f in result.findings:
        if "sim self-test" in f.message and f.severity is Severity.FAIL:
            kind = "good" if f.message.startswith(_GOOD_CASE) else "bad"
            assert folders[kind].parent.parent.name == f"sim.sim_fast+selftest-{kind}"
            assert f.fix.endswith(f"; see {folders[kind]}")
            assert (f.check_id, f.subject) == ("flow.selftest", f"sim:{kind}")
            if kind == "bad":
                for text in bad_fix_includes:
                    assert text.format(overlay_dir=overlay_dir) in f.fix, f.fix
                for text in bad_fix_excludes:
                    assert text.lower() not in f.fix.lower(), f.fix
    record = doctor_deep.load_deep_record(tmp_path / ".booley")
    assert record is not None
    assert "flow.selftest" in record.reasons
    assert "unidentified-failure" not in record.reasons
    # The kind reaches the Flow, which runs in this Sandbox's interpreter, in its environment.
    for (argv, env, _text), kind in zip(launches, ("good", "bad"), strict=True):
        assert argv[:3] == [sys.executable, "-m", "booley.flows.sim"]
        assert env[doctor_selftest.INTERNAL_KIND_ENV] == kind


@pytest.mark.parametrize(
    ("flow_name", "stdout", "stderr", "expected_in", "forbidden"),
    [
        ("lint", "", "contract_error", "finding contract", ("qa-5", "simulation")),
        (
            "sim",
            "stdout failure\nextra line\n",
            "",
            "stdout failure; extra line",
            ("lint", "qa-5"),
        ),
        ("sim", "", f"{'w' * 125}:\nERROR: real cause\n", "(ERROR: real cause)", ("w" * 125,)),
        ("sim", "", f"ERROR: {'x' * 260}\n", "...)", ("x" * 260,)),
    ],
    ids=["lint-no-qa5", "sim-stdout-fallback", "sim-long-wrapper", "sim-truncated-cause"],
)
def test_selftest_infra_error_hint_formats_lint_and_sim_causes(
    flow_name, stdout, stderr, expected_in, forbidden
):
    proc = subprocess.CompletedProcess(["booley"], 2, stdout=stdout, stderr=stderr)
    hint = doctor._selftest_infra_error_hint(flow_name, proc)
    assert expected_in in hint
    for text in forbidden:
        assert text not in hint.lower()


def test_deep_selftest_runs_in_place_inside_the_sandbox(tmp_path, monkeypatch, capsys):
    """F-17 / ADR 0028: inside the Sandbox the self-test runs this interpreter, not Docker."""
    ticket_vars = {
        "BOOLEY_SLUG": "active-ticket",
        "BOOLEY_TICKET_FILE": "/ticket.md",
        "BOOLEY_TICKET_SLUG": "active-ticket",
        "BOOLEY_TICKET_TYPE": "bug",
        "BOOLEY_LOGS_DIR": "/ticket-logs",
        "BOOLEY_RUNTIME_DIR": "/ticket-logs/.runtime",
        "BOOLEY_EXECUTION_ID": "resume-generation",
    }
    for key, value in ticket_vars.items():
        monkeypatch.setenv(key, value)

    result, launches = _selftest_run(
        tmp_path, monkeypatch, capsys, {"good": 0, "bad": 1}, inside=True
    )

    rows = [(f.severity, f.message) for f in result.findings if "sim self-test" in f.message]
    assert rows == [
        (Severity.PASS, f"{_GOOD_CASE} passes"),
        (Severity.PASS, f"{_BAD_CASE} correctly graded a failure"),
    ]
    assert [argv[0] for argv, _env, _text in launches] == [sys.executable] * 2
    # A self-test must not inherit the ticket's acceptance context.
    assert all(ticket_vars.keys().isdisjoint(env) for _argv, env, _text in launches)
    # The case is announced, flushed, before its long run starts.
    for (_argv, _env, text), case in zip(launches, (_GOOD_CASE, _BAD_CASE), strict=True):
        assert text.rstrip().splitlines()[-1] == f"  ▸  {case} (real EDA run; timeout 1h 20m)"


def _rusage(*kib: int):
    """A ``getrusage`` stand-in reporting the child peak RSS *kib* readings in turn."""
    readings = iter([SimpleNamespace(ru_maxrss=value) for value in kib])
    return lambda _who: next(readings)


class TestDeveloperProbe:
    """doctor --deep measures the developer memory term (ADR 0028 D12)."""

    @pytest.fixture
    def probe_backend(self, monkeypatch):
        """Patch the backend config the probe reads; return ``install_agent`` for its script."""
        from booley.runtime.agents import _config as config_mod

        class _Cfg:
            def __init__(self):
                self.settings = self
                self.effort_pin = None

            def internal_model(self):
                return "test-model"

            def cli_for_model_id(self, model):
                return None

        monkeypatch.setattr(config_mod, "load_backend_config", lambda root: None)
        monkeypatch.setattr(config_mod, "get_backend_config", _Cfg)
        return lambda script: install_agent(monkeypatch, script)

    def test_agent_call_reaches_the_live_backend_config_after_the_probe_fake_is_undone(
        self, tmp_path, monkeypatch, probe_backend
    ):
        """#5931: a first import of the agent-call module under the fake must not keep it."""
        spec = importlib.util.find_spec("booley.runtime.agents._dispatch")
        first_import = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(first_import)
        monkeypatch.undo()
        calls = []

        class _Recorder:
            async def call(self, params, **_callbacks):
                calls.append(params)
                return AgentResult(output="OK")

        runtime_agents.set_backend_config(
            runtime_agents.BackendConfig(AgentSettings(), _Recorder())
        )
        try:
            params = AgentCallParams(prompt="p", model="m", cwd=str(tmp_path))
            asyncio.run(first_import.call_agent(params))
        finally:
            runtime_agents.set_backend_config(None)
        assert calls == [params]

    @pytest.mark.parametrize(
        ("row", "expected", "summary"),
        [
            (
                "measured",
                [
                    (Severity.PASS, "provider CLI peak RSS measured: 2g"),
                    (
                        Severity.PASS,
                        "Specialist provider live authorization check completed successfully",
                    ),
                ],
                "2 agent calls, 1,334 input tokens (1,000 cached), 61 output tokens, cost $0.0041.",
            ),
            (
                "limitation",
                [
                    (
                        Severity.SKIP,
                        "Specialist provider memory probe skipped - probe agent failed: no auth",
                    )
                ],
                "no agent call ran (0 tokens, $0.00).",
            ),
            (
                "agent-failure",
                [
                    (
                        Severity.FAIL,
                        "Specialist provider probe could not complete a trivial call"
                        " — every Specialist using this provider will fail the same way"
                        " at launch: probe agent failed: OAuth session expired",
                    )
                ],
                # Regression (2026-07-23): the developer agent crashed at launch on expired
                # credentials in every ticket run, but the probe degraded it to a SKIP.
                "no agent call ran (0 tokens, $0.00).",
            ),
            (
                "unknown-usage",
                [
                    (
                        Severity.FAIL,
                        "Specialist provider probe could not complete a trivial call"
                        " — every Specialist using this provider will fail the same way"
                        " at launch: dead",
                    )
                ],
                "1 agent call, 0 input tokens (0 cached), 0 output tokens, cost $0.0000;"
                " usage unknown for 1 failed call.",
            ),
        ],
        ids=["measured", "limitation", "agent-failure", "unknown-usage"],
    )
    def test_deep_probe_outcomes(self, tmp_path, monkeypatch, capsys, row, expected, summary):
        runtime_setup(tmp_path, monkeypatch)
        _deep_synth_writes_complete_report(monkeypatch, tmp_path / ".booley")
        printed_before_call: list[str] = []
        errors = {
            "limitation": developer_probe.ProbeError("probe agent failed: no auth"),
            "agent-failure": developer_probe.ProbeError(
                "probe agent failed: OAuth session expired", agent_failure=True
            ),
            "unknown-usage": developer_probe.ProbeError(
                "dead", agent_failure=True, agent_called=True
            ),
        }

        def measure(_root):
            printed_before_call.append(capsys.readouterr().out)
            if row in errors:
                raise errors[row]
            return developer_probe.ProbeMeasurement(
                2 * _GIB, True, developer_probe.ProbeUsage(1234, 1000, 56, 0.0031)
            )

        monkeypatch.setattr(developer_probe, "measure_developer_rss", measure)

        result = run_doctor(tmp_path, deep=True, record_clean=True)

        output = colors.strip_ansi(capsys.readouterr().out)
        probe_findings = [
            f
            for f in result.findings
            if "provider CLI peak RSS" in f.message or "Specialist provider" in f.message
        ]
        assert [(f.severity, f.message) for f in probe_findings] == expected
        assert f"Agent-backed checks: {summary}" in output
        if row in {"agent-failure", "unknown-usage"}:
            assert [(f.check_id, f.subject) for f in probe_findings] == [
                ("agent.developer-probe", None)
            ]
            assert "agent.developer-probe" in output
            assert "unidentified-failure" not in output
            record = doctor_deep.load_deep_record(tmp_path / ".booley")
            assert record is not None
            assert "agent.developer-probe" in record.reasons
            assert "unidentified-failure" not in record.reasons
        if row == "measured":
            # Issue #885: the running-step line precedes the (slow) provider call.
            announced = colors.strip_ansi(printed_before_call[0]).rstrip().splitlines()[-1]
            assert announced.startswith(
                "  ▸  provider-backed check: Specialist provider memory and authorization probe ("
            )

    def test_usage_limit_row_names_the_limit_and_reset_without_auth_advice(
        self, tmp_path, monkeypatch, probe_backend
    ):
        from booley.runtime.agents import UsageLimitError
        from tests.runtime.test_execution_ports import FAR_RESET_MESSAGE

        probe_backend(UsageLimitError(FAR_RESET_MESSAGE, provider="claude"))
        runtime_setup(tmp_path, monkeypatch)
        _deep_synth_writes_complete_report(monkeypatch, tmp_path / ".booley")

        use_real_developer_probes(monkeypatch)
        measure = developer_probe.measure_developer_rss
        monkeypatch.setattr(
            developer_probe,
            "measure_developer_rss",
            lambda root, **_: measure(root, getrusage=_rusage(0, 0)),
        )

        result = run_doctor(tmp_path, deep=True)

        rows = [f for f in result.findings if "Specialist provider" in f.message]
        assert [(f.severity, f.message) for f in rows] == [
            (
                Severity.SKIP,
                f"Specialist provider memory probe skipped - probe agent failed: {FAR_RESET_MESSAGE}",
            )
        ]
        assert "auth" not in f"{rows[0].message} {rows[0].fix}".lower()

    def test_long_check_announcement_flushes_stdout(self, monkeypatch):
        events: list[str] = []

        class _Writer:
            def write(self, text):
                events.append("write")
                return len(text)

            def flush(self):
                events.append("flush")

        monkeypatch.setattr(sys, "stdout", _Writer())
        # Private seam: the flush is only observable with a writer that records it; a whole
        # run's captured stdout looks the same flushed or not.
        doctor._announce_long_check("x", "y")
        assert "write" in events
        assert events[-1] == "flush"

    def test_developer_probe_reports_without_a_completeness_tracker(self, tmp_path, monkeypatch):
        set_venue(monkeypatch)
        answer_developer_probes(monkeypatch)
        rec = _Rec()
        # Private seam: the only caller always passes a tracker, so no whole run takes the
        # tracker-less return.
        record = doctor._run_developer_probe(_adr28_project(tmp_path), rec.p, rec.s, rec.f)
        assert record is not None
        assert rec.kinds() == {"pass"}

    def test_agent_settings_load_defaults_without_a_booley_toml(self, tmp_path):
        """The probe reads agent settings of a Project that has no config file yet."""
        from booley.config import agent as agent_settings

        agent_settings.set_agent_settings(None)
        try:
            loaded = agent_settings.load_agent_settings(tmp_path, booley_dir=tmp_path / ".booley")
        finally:
            agent_settings.set_agent_settings(None)
        assert loaded.sandbox == agent_settings.SandboxConfig()
        assert dict(loaded.specialist_models) == {}

    @pytest.mark.parametrize("outcome", ["accepted", "refused", "timeout"])
    def test_probe_model_access_grades_the_provider_answer(self, tmp_path, monkeypatch, outcome):
        from booley.config.agent import AgentSettings
        from booley.core.models import AgentResult
        from booley.runtime import agents as config_mod
        from booley.runtime.agents import ModelUnavailableError

        loaded = []
        monkeypatch.setattr(
            config_mod, "load_backend_config", lambda root, **kw: loaded.append(kw)
        )
        monkeypatch.setattr(
            config_mod, "get_backend_config", lambda: SimpleNamespace(settings=AgentSettings())
        )
        agent = install_agent(
            monkeypatch,
            ModelUnavailableError(
                model="some-model", provider="codex", settings=(), detail="model_not_found"
            )
            if outcome == "refused"
            else AgentResult(output="OK", input_tokens=7, timed_out=outcome == "timeout"),
        )

        if outcome == "accepted":
            usage = developer_probe.probe_model_access(
                tmp_path, "some-model", booley_dir=tmp_path / "bd"
            )
            assert ([call.model for call in agent.calls], usage.input_tokens) == (
                ["some-model"],
                7,
            )
            assert loaded == [{"booley_dir": tmp_path / "bd"}]  # same config as the model list
            return
        with pytest.raises(developer_probe.ProbeError) as excinfo:
            developer_probe.probe_model_access(tmp_path, "some-model")
        assert excinfo.value.agent_called is True
        if outcome == "refused":
            assert isinstance(excinfo.value.__cause__, ModelUnavailableError)
        else:
            assert excinfo.value.usage.input_tokens == 7  # a timeout never reads as acceptance

    @pytest.mark.parametrize("site", ["call", "rusage", "timeout", "no_rss"])
    def test_measure_post_call_errors_carry_usage(self, tmp_path, probe_backend, site):
        from booley.core.models import AgentResult

        probe_backend(
            RuntimeError("dead backend")
            if site == "call"
            else AgentResult(output="OK", input_tokens=10, timed_out=site == "timeout")
        )
        calls = {"n": 0}

        def getrusage(_who):
            calls["n"] += 1
            if calls["n"] == 2 and site == "rusage":
                raise OSError("no accounting")
            return SimpleNamespace(ru_maxrss=0 if site == "no_rss" else 100_000)

        with pytest.raises(developer_probe.ProbeError) as excinfo:
            developer_probe.measure_developer_rss(tmp_path, getrusage=getrusage)
        assert excinfo.value.agent_called is True
        if site == "call":
            assert excinfo.value.usage is None
        else:
            assert excinfo.value.usage.input_tokens == 10

    def test_measure_pre_call_error_reports_no_agent_call(self, tmp_path, monkeypatch):
        from booley.runtime import agents as config_mod

        def boom(_root):
            raise RuntimeError("no backend configured")

        monkeypatch.setattr(config_mod, "load_backend_config", boom)
        with pytest.raises(developer_probe.ProbeError, match="no backend") as excinfo:
            developer_probe.measure_developer_rss(tmp_path)
        assert excinfo.value.agent_called is False

    @pytest.mark.parametrize(
        ("readings", "peak_kib", "exact"),
        [((100_000, 300_000), 300_000, True), ((400_000, 400_000), 400_000, False)],
        ids=["delta", "upper-bound"],
    )
    def test_measure_reports_the_child_rss_delta(
        self, tmp_path, probe_backend, readings, peak_kib, exact
    ):
        """Without a delta (an earlier child was bigger) the peak is a safe upper bound."""
        from booley.core.models import AgentResult

        agent = probe_backend(
            AgentResult(
                output="OK", input_tokens=120, cached_tokens=30, output_tokens=7, cost_usd=0.0031
            )
        )
        measurement = developer_probe.measure_developer_rss(tmp_path, getrusage=_rusage(*readings))
        assert measurement.peak_rss_bytes == peak_kib * 1024
        assert measurement.exact is exact
        assert measurement.usage == developer_probe.ProbeUsage(120, 30, 7, 0.0031)
        assert agent.calls[0].max_turns == 1  # a 1-turn trivial probe, no tools
        assert agent.calls[0].allowed_agent_capabilities == []


# =============================================================


# Flow Target configured — cheap pass (F-9)
# =============================================================


# =============================================================
def test_doctor_reports_no_target_style_advisories(tmp_path, monkeypatch):
    """No Flow acts on a tools-section Target, a Target name or an unused `default:`."""
    targets = (
        "  default:\n    filesets: [rtl]\n"
        "  soc_old:\n    filesets: [rtl]\n    flow_options: {booley: {doctor: [sim]}}\n"
        "    default_tool: icarus\n    tools: {icarus: {}}\n"
        + _target("soc_lint", flow="lint", filesets="rtl", top="dut", doctor=True)
    )
    fs = "  rtl: {files: [rtl/dut.sv], file_type: systemVerilogSource}\n"
    _core_project(tmp_path, monkeypatch, {"demo.core": _core("demo", targets, fs)})

    result = run_doctor(tmp_path)

    assert _rows(result, Severity.PASS, "soc_lint, soc_old") != []  # the .core audit ran
    advisories = ("tools-section", "<axis>_<subject>", "no axis prefix", "'default:'")
    assert [f.message for f in result.findings if any(a in f.message for a in advisories)] == []


class TestReporterAcceptsFixHints:
    def test_plain_warning_without_stable_id_is_rejected(self):
        # Private seam: no check passes a plain string, so no whole run reaches this guard.
        reporter = doctor_shared.Reporter.create()
        with pytest.raises(TypeError, match="stable check ID"):
            reporter.warn_("just a warning")


def test_concise_reporter_suppresses_only_pass_rendering(tmp_path, monkeypatch, capsys):
    booley_dir = write_project(tmp_path)
    patch_doctor_environment(monkeypatch, tmp_path, booley_dir)
    _answer_command(
        monkeypatch, lambda argv: "booley.flows.lint" in argv, returncode=3, stderr="boom"
    )

    result = run_doctor(tmp_path, concise=True, skip_agent_checks=True)

    lines = colors.strip_ansi(capsys.readouterr().out).splitlines()
    # The counts table's "✓ passed" row always prints; only the pass message rows are hidden.
    assert not any(line.startswith("  ✓  ") for line in lines)
    assert "  ·  project guidance file missing; run setup guidance when ready" in lines
    assert any(
        line.startswith("  !  ") and "fusesoc.worktree-core-shadow" in line for line in lines
    )
    assert any(
        line.startswith("  ·  ") and line.endswith(" skipped by --skip-agent-checks")
        for line in lines
    )
    assert "  ✗  lint dry-run [lint_fast] failed with exit 3" in lines
    [passed] = [line for line in lines if re.fullmatch(r"  ✓ passed +\d+", line)]
    assert int(passed.split()[-1]) == result.counts["pass"] > 0
    # A WARN without a fix hint prints no empty hint line.
    assert not any(line.strip() == "→" for line in lines)
    assert result.exit_code == 1


def _inspect_line_endings(root: Path, booley_dir: Path | None = None) -> DiagnosticReport:
    """Run the line-ending owner the way Doctor does, returning its report."""
    return readiness.inspect_line_endings(readiness.LineEndingInspectionRequest(root, booley_dir))


def _findings(report: DiagnosticReport, severity: Severity) -> list[DiagnosticFinding]:
    return [finding for finding in report.findings if finding.severity is severity]


@pytest.mark.parametrize("verbose", [False, True])
def test_flow_check_doctor_output_is_stable(tmp_path, monkeypatch, capsys, verbose):
    """Characterization: dry-run rows, hints, and excerpts print as before the report move.

    A failing dry-run always shows its excerpt; a passing one shows a single
    excerpt line only under ``--verbose``.
    """
    booley_dir = write_project(tmp_path)
    patch_doctor_environment(monkeypatch, tmp_path, booley_dir)
    sim_stderr = "\n".join(
        ["sim: starting", "sim: elaborating", "sim: linking"]
        + [f"sim: note {index}" for index in range(4)]
        + ["%Error: undefined signal foo", "sim: reason follows"]
        + [f"sim: trailer {index}" for index in range(4)]
    )
    _answer_command(
        monkeypatch,
        lambda argv: "booley.flows.sim" in argv and "--dry-run" in argv,
        returncode=3,
        stderr=sim_stderr,
    )
    _answer_command(
        monkeypatch,
        lambda argv: "booley.flows.lint" in argv and "--dry-run" in argv,
        stdout="\n".join(["lint: ok line one", "lint: line two", "lint: line three"]),
    )

    result = run_doctor(tmp_path, verbose=verbose)

    text = colors.strip_ansi(capsys.readouterr().out).replace(str(tmp_path), "<root>")
    lines = re.sub(r"[0-9a-f]{12}(?=[\\/]flow-reports)", "<run>", text).splitlines()
    start = lines.index(_FLOW_FAIL_ROWS[0])
    end = lines.index("  ✓  synth executes in the Sandbox")
    assert lines[start:end] == [
        *_FLOW_FAIL_ROWS,
        *_LINT_ROWS,
        *(_LINT_VERBOSE_EXCERPT if verbose else []),
    ]
    assert result.exit_code == 1


_SYNTH_EVIDENCE_REPORTS: dict[str, dict | str | None] = {
    "s_logical": _COMPLETE_LOGICAL_SYNTH_REPORT,
    "s_no_ppa": {**_COMPLETE_LOGICAL_SYNTH_REPORT, "ppa_complete": False},
    "s_unfinished": {**_COMPLETE_LOGICAL_SYNTH_REPORT, "termination": "timeout"},
    "s_unmapped": {**_COMPLETE_LOGICAL_SYNTH_REPORT, "area_source": "other"},
    "s_unknown_mode": {**_COMPLETE_LOGICAL_SYNTH_REPORT, "synth_mode": "unknown"},
    "s_physical_untimed": {**_COMPLETE_LOGICAL_SYNTH_REPORT, "synth_mode": "physical"},
    "s_physical_no_clock": {
        **_COMPLETE_LOGICAL_SYNTH_REPORT,
        "synth_mode": "physical",
        "timing_complete": True,
    },
    "s_physical": {
        **_COMPLETE_LOGICAL_SYNTH_REPORT,
        "synth_mode": "physical",
        "timing_complete": True,
        "per_clock": [{"clock": "clk"}],
    },
    "s_legacy": {"ppa_complete": True, "timing_complete": True, "per_clock": [{"clock": "clk"}]},
    "s_legacy_untimed": {"ppa_complete": True},
    "s_not_object": "[]",
    "s_malformed": "[",
    "s_missing": None,
}


def _incomplete(reason):
    return (Severity.FAIL, f"produced incomplete synthesis evidence: {reason}")


@pytest.mark.parametrize(
    ("utilization", "toml", "message"),
    [
        (150, "", "dry-run [synth_dut] failed with exit 2"),
        (50, '[flows.synth.timing]\nengine = "sta"\n', "build input(s): timing"),
    ],
)
def test_doctor_fails_synth_configure_errors(tmp_path, monkeypatch, utilization, toml, message):
    options = "tool: yosys, arch: xilinx, synth_mode: physical, booley: {doctor: [synth]}, "
    options += f"advanced_settings_openroad: {{utilization_pct: {utilization}}}"
    sets = "  rtl: {files: [rtl/dut.sv]}\n  sdc: {files: [dut.sdc], file_type: SDC}\n"
    core = _core("synth", _target("synth_dut", "generic", options, "rtl, sdc", "dut"), sets)
    _core_project(
        tmp_path, monkeypatch, {"unit.core": None, "synth.core": core, "dut.sdc": ""}, toml=toml
    )
    real_run = doctor.subprocess.run

    def run(cmd, **kwargs):
        if "booley.flows.synth" not in cmd or "--dry-run" not in cmd:
            return real_run(cmd, **kwargs)
        a = [str(tmp_path) if "/" in c else c for c in cmd]
        out = (
            adapter_call(AsicSynthesizeFlow())
            .execute_cli(a[a.index("booley.flows.synth") + 1 :])
            .outcome
        )
        return subprocess.CompletedProcess(cmd, out.exit_code, "", out.report_text)

    monkeypatch.setattr(doctor.subprocess, "run", run)
    assert _rows(run_doctor(tmp_path), Severity.FAIL, message)


def test_deep_synthesis_evidence_is_graded_per_target(tmp_path, monkeypatch, capsys):
    """Deep synth passes only with terminal PPA (and, if physical, timing) evidence."""
    from booley.flows.implementation_publication import target_report_path

    options = "tool: yosys, arch: xilinx, booley: {doctor: [synth]}"
    targets = "".join(
        _target(name, "generic", options, "rtl", "dut") for name in _SYNTH_EVIDENCE_REPORTS
    )
    booley_dir = _core_project(
        tmp_path, monkeypatch, {"evidence.core": _core("evidence", targets)}
    )
    _deep_synth_writes_complete_report(monkeypatch, booley_dir)

    def write_report(argv, _env):
        target = _flow_argv_target(argv)
        report_dir = doctor_report_dir(booley_dir, argv)
        report = _SYNTH_EVIDENCE_REPORTS.get(target)
        if isinstance(report, dict):
            _write_synth_report(report_dir, report, target)
        elif isinstance(report, str):
            path = target_report_path("synth", target, report_dir)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(report, encoding="utf-8")

    script_flow(monkeypatch, "synth", write_report)

    result = run_doctor(tmp_path, deep=True)

    graded = {
        match[1]: (f.severity, match[2].split(" (")[0])
        for f in result.findings
        if (match := re.fullmatch(r"synth deep check \[(s_\w+)\] (.*)", f.message, re.S))
    }
    dry_runs = [f.severity for f in result.findings if "synth dry-run [s_" in f.message]
    assert dry_runs == [Severity.PASS] * len(_SYNTH_EVIDENCE_REPORTS)
    passed = (Severity.PASS, "passed")
    unreadable = _incomplete("report is unreadable")
    no_timing = _incomplete("no completed constrained-clock timing result")
    assert graded == {
        "s_logical": passed,
        "s_no_ppa": _incomplete("ppa_complete is not true"),
        "s_unfinished": _incomplete("logical synthesis did not complete"),
        "s_unmapped": _incomplete("no completed Yosys mapped-area result"),
        "s_unknown_mode": _incomplete("unknown synthesis mode 'unknown'"),
        "s_physical_untimed": no_timing,
        "s_physical_no_clock": no_timing,
        "s_physical": passed,
        "s_legacy": passed,
        "s_legacy_untimed": no_timing,
        "s_not_object": _incomplete("report is not a JSON object"),
        "s_malformed": unreadable,
        "s_missing": unreadable,
    }
    for f in result.findings:
        match = re.fullmatch(r"synth deep check \[(s_\w+)\] (.*)", f.message, re.S)
        if match and f.severity is Severity.FAIL:
            assert (f.check_id, f.subject) == ("flow.deep-check", f"synth:{match[1]}")
    # A Flow that is not synth needs no report: lint's deep check passes without one.
    assert "lint deep check [lint_fast] passed" in finding_messages(result, Severity.PASS)


def _fpga_deep_run(tmp_path, monkeypatch, *, names, toml, marked=True):
    """Whole deep run with FPGA Targets *names*; returns the result, launches and record reasons."""

    def answer(argv, _env):
        target = _flow_argv_target(argv)
        if target.endswith("hang"):
            raise subprocess.TimeoutExpired(argv, 1)
        failed = target.endswith("fail")
        return subprocess.CompletedProcess(
            argv, int(failed), stdout="RESULT: FAIL" if failed else "RESULT: PASS", stderr=""
        )

    booley_dir = _core_project(
        tmp_path, monkeypatch, {"design.core": _fpga_core(*names, marked=marked)}, toml=toml
    )
    _deep_synth_writes_complete_report(monkeypatch, booley_dir)
    launches = script_flow(monkeypatch, "fpga", answer)
    result = run_doctor(tmp_path, deep=True, record_clean=True)
    record = doctor_deep.load_deep_record(booley_dir)
    assert record is not None
    return result, [argv for argv, _env in launches], record.reasons


def test_deep_fpga_check_runs_each_marked_target(tmp_path, monkeypatch, capsys):
    """Deep Doctor runs the FPGA Flow for real on each marked Target and reports it."""
    result, launches, reasons = _fpga_deep_run(
        tmp_path,
        monkeypatch,
        names=("fpga_pass", "fpga_fail", "fpga_hang"),
        toml="\n[flows.fpga]\n",
    )

    output = colors.strip_ansi(capsys.readouterr().out)
    assert [
        (f.severity, f.message) for f in result.findings if f.message.startswith("fpga deep check")
    ] == [
        (Severity.FAIL, "fpga deep check [fpga_fail] failed with exit 1"),
        (Severity.FAIL, "fpga deep check [fpga_hang] timed out after 7380s"),
        (Severity.PASS, "fpga deep check [fpga_pass] passed"),
    ]
    assert all("--no-cache" in argv and "--dry-run" not in argv for argv in launches)
    assert len(launches) == 3
    assert "booley flow fpga --target" not in output
    # A failed run leaves deep checks due either way; a timeout also leaves its check incomplete.
    assert len([reason for reason in reasons if reason.startswith("fpga.smoke.")]) == 1


@pytest.mark.parametrize("case", ["disabled", "not-applicable"])
def test_deep_fpga_check_absent_when_flow_disabled_or_not_applicable(tmp_path, monkeypatch, case):
    """No FPGA deep check, and no FPGA requirement, when the Flow is off or unused."""
    disabled = case == "disabled"
    result, launches, reasons = _fpga_deep_run(
        tmp_path,
        monkeypatch,
        names=("fpga_board",),
        toml="\n[flows.fpga]\nenabled = false\n" if disabled else "",
        marked=disabled,
    )

    rows = [f.message for f in result.findings if f.message.startswith("fpga deep check")]
    assert rows == (["fpga deep check skipped - disabled"] if disabled else [])
    assert launches == []
    assert not any(reason.startswith("fpga.") for reason in reasons)


def test_doctor_reuses_one_target_source_inspector(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target_names = [f"lint_{index}" for index in range(100)]
    targets = "".join(
        f"  {name}:\n"
        "    flow: lint\n"
        "    flow_options: {tool: verilator}\n"
        "    filesets: [rtl]\n"
        "    toplevel: dut\n"
        for name in target_names
    )
    (tmp_path / "design.core").write_text(
        "CAPI=2:\n"
        "name: acme:ip:design:1.0\n"
        "filesets:\n"
        "  rtl:\n"
        "    files: [rtl/dut.sv]\n"
        "targets:\n"
        f"{targets}",
        encoding="utf-8",
    )
    catalog = TargetCatalog.build(tmp_path)
    refs = {handle.name: handle for handle in catalog.list()}
    managers: list[object] = []
    resolutions = 0
    real_manager = target_inspection.CoreManager
    real_get_depends = real_manager.get_depends

    def counting_manager(*args, **kwargs):
        manager = real_manager(*args, **kwargs)
        managers.append(manager)
        return manager

    def counting_get_depends(self, *args, **kwargs):
        nonlocal resolutions
        resolutions += 1
        return real_get_depends(self, *args, **kwargs)

    monkeypatch.setattr(target_inspection, "CoreManager", counting_manager)  # boundary: FuseSoC
    monkeypatch.setattr(real_manager, "get_depends", counting_get_depends)

    # Private: it counts CoreManager instances and dependency resolutions per
    # `_CoreAuditInputs`; a whole run also builds the Flow audit's and the native
    # dependency owner's catalogs and inspectors, so the count is not observable there.
    inputs = doctor._CoreAuditInputs(catalog, refs)
    for name in target_names:
        assert inputs.inspection_for(name).sources.rtl_source_files == ("rtl/dut.sv",)

    assert len(managers) == 1
    assert resolutions == 1


# ---------------------------------------------------------------------------
# sim run_cwd probe (issue #881)
# ---------------------------------------------------------------------------


def _git_commit_all(root: Path, message: str = "add") -> None:
    """Commit everything staged under ``root`` with a throwaway identity."""
    run_bounded_child(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", message],
        cwd=root,
        check=True,
    )


def _committed_repo(root: Path) -> None:
    """A git repo with one unrelated committed file, so HEAD exists."""
    git_init(root)
    (root / "README").write_text("x\n", encoding="utf-8")
    run_bounded_child(["git", "add", "README"], cwd=root, check=True)
    _git_commit_all(root)


def _probed_binaries(monkeypatch, project_root, target, flow_name) -> list[str]:
    """Return the binaries the Flow runtime owner probes for *target*.

    It drops the Doctor run's fakes, whose ``shutil.which`` finds every name, and
    looks on an empty ``PATH``, so each probed binary is one FAIL that names it.
    """
    monkeypatch.undo()
    empty = project_root / "empty-path"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    owner = importlib.import_module("booley.flows.runtime_reality")
    request = owner.FlowRuntimeInspectionRequest(
        flow_name=flow_name, targets=(target,), project_root=project_root
    )
    report = owner.inspect_flow_runtime_reality(request)
    assert {f.severity for f in report.findings} <= {Severity.FAIL}
    return [f.message.split("'")[1] for f in report.findings]


@pytest.mark.parametrize(
    ("config", "item", "fix", "severity"),
    [
        ("[notifications]\nenabled = true\n", "[notifications]", "delete this table", "WARN"),
        ("[mcp_tools.reviewer]\nenabled = false\n", "[mcp_tools]", "[specialists.*]", "FAIL"),
        (
            "[mcp_tools.submit_run_report]\nenabled = false\n",
            "[mcp_tools]",
            "remove protocol utility settings",
            "FAIL",
        ),
        (
            "[mcp_tools.project_check]\nenabled = false\n",
            "[mcp_tools]",
            "filename with '_'",
            "FAIL",
        ),
        ('[tools]\nbuiltin = ["sim"]\n', "[tools]", "[flows.*]", "FAIL"),
        ('[tools]\ncustom = ["reviewer"]\n', "[tools]", "[specialists.*]", "FAIL"),
        ('[flows.sim]\ntarget = "sim_core"\n', ".target", "explicit target", "FAIL"),
        (
            '[flows.sim]\ndefault_target = "sim_core"\n',
            ".default_target",
            "explicit target",
            "FAIL",
        ),
        (
            '[flows.sim]\ncalibration_target = "sim_core"\n',
            ".calibration_target",
            "doctor",
            "FAIL",
        ),
        (
            '[flows.sim.selftest]\ngood = "sim_core"\n',
            "[flows.sim.selftest]",
            "delete the table",
            "FAIL",
        ),
        ('[feedback]\nmode = "off"\n', "[feedback]", "delete [feedback] from booley.toml", "WARN"),
        (
            '[interactive]\napp = "codex"\n',
            "[interactive].app",
            "every Sandbox offers both Agent CLIs",
            "FAIL",
        ),
    ],
)
def test_doctor_renders_removed_documentation_item_with_fix(
    tmp_path, monkeypatch, capsys, config, item, fix, severity
):
    booley_dir = write_project(tmp_path)
    patch_doctor_environment(monkeypatch, tmp_path, booley_dir)
    (booley_dir / "config" / "booley.toml").write_text(
        '[project]\nname = "unit"\n[agent]\nauth = "subscription"\n' + config
    )

    result = doctor.run_doctor(argparse.Namespace(verbose=False, deep=False), tmp_path)

    output = colors.strip_ansi(capsys.readouterr().out)
    assert result == (0 if severity == "WARN" else 1)
    glyph = {"WARN": "!", "FAIL": "✗"}[severity]
    assert any(line.startswith(f"  {glyph}  ") and item in line for line in output.splitlines())
    assert fix in output


def test_doctor_warns_on_unused_sources_and_preflight_checks(tmp_path, monkeypatch, capsys):
    """Doctor renders WARNs for the retired `[sources]` table and `preflight_checks`."""
    booley_dir = write_project(tmp_path)
    patch_doctor_environment(monkeypatch, tmp_path, booley_dir)
    toml_path = booley_dir / "config" / "booley.toml"
    text = toml_path.read_text(encoding="utf-8")
    assert 'name = "unit"\n' in text
    text = text.replace('name = "unit"\n', 'name = "unit"\npreflight_checks = ["lint"]\n', 1)
    toml_path.write_text(text + '\n[sources.testbench]\nsource_dirs = ["tb"]\n', encoding="utf-8")

    result = doctor.run_doctor(argparse.Namespace(verbose=False, deep=False), tmp_path)

    output = colors.strip_ansi(capsys.readouterr().out)
    warn_lines = [line for line in output.splitlines() if line.startswith("  !  ")]
    assert result == 0
    assert any("[sources]" in line and ".core" in line for line in warn_lines)
    assert any("[project].preflight_checks" in line for line in warn_lines)


@pytest.mark.parametrize(
    "toml_text",
    [
        '[project]\nname = "unit"\n[agent]\nauth = "subscription"\n[feedback]\nmode = "off"\n',
        'feedback = "off"\n[project]\nname = "unit"\n[agent]\nauth = "subscription"\n',
    ],
    ids=["table", "scalar"],
)
def test_doctor_warns_once_on_feedback_table_or_scalar(tmp_path, monkeypatch, capsys, toml_text):
    booley_dir = write_project(tmp_path)
    patch_doctor_environment(monkeypatch, tmp_path, booley_dir)
    (booley_dir / "config" / "booley.toml").write_text(toml_text, encoding="utf-8")

    result = doctor.run_doctor(argparse.Namespace(verbose=False, deep=False), tmp_path)

    output = colors.strip_ansi(capsys.readouterr().out)
    feedback_warns = [
        line
        for line in output.splitlines()
        if line.startswith("  !  ") and "feedback" in line.lower()
    ]
    assert result == 0
    assert len(feedback_warns) == 1
    assert "[feedback]" in feedback_warns[0]
    assert "config.ignored-table:feedback" in feedback_warns[0]
    assert "delete [feedback] from booley.toml" in output


@pytest.mark.parametrize("key", ["idle_timeout_seconds", "max_sessions", "egress_allowlist"])
@pytest.mark.parametrize("table", ["interactive", "sandbox"])
def test_doctor_renders_each_project_policy_migration(tmp_path, monkeypatch, capsys, key, table):
    booley_dir = write_project(tmp_path)
    patch_doctor_environment(monkeypatch, tmp_path, booley_dir)
    value = '["example.com"]' if key == "egress_allowlist" else "600"
    (booley_dir / "config" / "booley.toml").write_text(f"[{table}]\n{key} = {value}\n")

    assert doctor.run_doctor(argparse.Namespace(verbose=False, deep=False), tmp_path) == 1

    output = capsys.readouterr().out
    assert f"[{table}]" in output
    assert key in output
    assert "[sandbox]" in output
    assert "config.toml" in output


@pytest.mark.parametrize(
    ("key", "value", "replacement"),
    [
        ("timing_engine", "openroad", "synth_mode = physical or logical"),
        ("yosys", {}, "advanced_settings_yosys"),
        ("openroad", {}, "advanced_settings_openroad"),
    ],
)
@pytest.mark.parametrize("marked", [True, False])
def test_doctor_renders_synthesis_target_migration(
    tmp_path, monkeypatch, capsys, key, value, replacement, marked
):
    import yaml

    booley_dir = write_project(tmp_path)
    patch_doctor_environment(monkeypatch, tmp_path, booley_dir)
    core = tmp_path / "unit.core"
    document = yaml.safe_load(core.read_text().removeprefix("CAPI=2:\n"))
    document["targets"]["synth_fast"]["flow_options"][key] = value
    if not marked:
        document["targets"]["synth_fast"]["flow_options"].pop("booley")
    core.write_text("CAPI=2:\n" + yaml.safe_dump(document))

    doctor.run_doctor(argparse.Namespace(verbose=False, deep=False), tmp_path)

    output = capsys.readouterr().out
    assert f"flow_options.{key} is retired" in output
    assert replacement in output


def test_project_checks_run_custom_endpoint_checks_and_no_criteria_check(tmp_path, monkeypatch):
    from tests.booley_checkouts_support import commit_all, init_repo, isolate_git

    isolate_git(tmp_path, monkeypatch)
    init_repo(tmp_path)
    project = tmp_path / ".booley"
    (project / "config" / "mcp_tools").mkdir(parents=True)
    (project / "config" / "booley.toml").write_bytes(b"[stealth]\nenabled = false\n")
    (project / "criteria.toml").write_bytes(b'[lint_clean]\ndescription = "x"\n')
    commit_all(tmp_path)
    (project / "config" / "mcp_tools" / "lint.py").write_bytes(
        b"class Lint(McpTool):\n    name = 'lint'\n    description = 'x'\n"
    )
    for name in (
        "_check_handle_map_size",
        "_check_project_trackability",
        "_check_git_state",
        "_check_repo_footprint",
        "_check_disabled_endpoints",
        "_check_agent_backend_health",
    ):
        monkeypatch.setattr(doctor, name, lambda *args, **kwargs: None)
    reporter = doctor_shared.Reporter.create()
    doctor._run_project_checks(doctor.ProjectAudit(tmp_path, project, {}, None), reporter)
    findings = reporter.findings or []
    assert [f for f in findings if f.severity == "fail"] == []
    skipped = [f for f in findings if f.severity == "warn"]
    assert [(f.check_id, f.subject) for f in skipped] == [
        ("project.custom-endpoint-skipped", "lint.py")
    ]
    assert not any(re.search(r"(?i)criteri", f"{f.message} {f.fix}") for f in findings)


def test_missing_pinned_credential_fails_even_without_cli(tmp_path, monkeypatch):
    from booley.runtime import auth_token

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    # Private: a host with no Agent CLI installed is host state the whole-run fixture does not set (not yet moved onto the public run).
    monkeypatch.setattr(doctor_agent_credentials, "_agent_app_installed", lambda _: False)
    for key in auth_token.CREDENTIAL_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    # In an issued Sandbox where neither Agent CLI is usable.
    pin_issued(monkeypatch)
    audit = doctor.ProjectAudit(
        project_root=tmp_path,
        booley_dir=tmp_path,
        booley_toml={"agent": {"provider": "claude", "auth": "api_key"}},
        first_target="",
    )
    reporter = doctor_shared.Reporter.create()
    doctor_agent_credentials.run_agent_credential_checks(audit, reporter)
    assert any(
        f.severity.value == "fail" and f.check_id == "agent.credential-missing"
        for f in reporter.findings
    )


def test_seed_mount_policy_uses_same_project_policy_as_credential_report(tmp_path, monkeypatch):
    monkeypatch.setenv("BOOLEY_PRIMARY_AUTH", "subscription")
    audit = doctor.ProjectAudit(
        project_root=tmp_path,
        booley_dir=tmp_path / ".booley",
        booley_toml={"agent": {"provider": "claude", "auth": "api_key"}},
        first_target="",
    )
    # Private: pins the audited policy name the credential report renders; not yet moved onto the public run.
    assert doctor_agent_credentials._agent_audit(audit).policy("claude") == "api_key"


def _seed_mount_policy_project(tmp_path, monkeypatch, app, policy):
    from booley.runtime import auth_token

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    for key in auth_token.CREDENTIAL_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    data = tmp_path / "project" / ".booley"
    (data / "config").mkdir(parents=True)
    (data / "config" / "booley.toml").write_text(f'[agent]\nprovider="{app}"\nauth="{policy}"\n')
    if app == "codex":
        auth_token.store_token("SYNTHETIC", app)
    return data


def test_seed_mount_policy_unavailable_fails_without_comparing(tmp_path, monkeypatch):
    for damage in ("invalid-policy", "directory-conflict"):
        (tmp_path / damage).mkdir()
        _assert_unavailable_policy_fails_without_comparing(tmp_path / damage, monkeypatch, damage)


def _assert_unavailable_policy_fails_without_comparing(tmp_path, monkeypatch, damage):
    from booley.runtime.session import inspection

    data = _seed_mount_policy_project(tmp_path, monkeypatch, "claude", "subscription")
    if damage == "non-default-ambiguous-seed":
        (data / "config" / "booley.toml").write_text(
            '[agent]\nclis = ["claude", "codex"]\ndefault = "codex"\nauth = "subscription"\n'
        )
    app = "codex" if damage == "non-default-ambiguous-seed" else "claude"
    spec = SandboxSpec(image="test-image", agent_app=app, cli_policies={app: "subscription"})
    store_issued_spec(data.parent, spec)
    if damage == "invalid-policy":
        (data / "config" / "booley.toml").write_text('[agent]\nauth="invalid"\n')
    elif damage in ("ambiguous-seed", "non-default-ambiguous-seed"):
        (Path.home() / ".claude.json").write_text('{"primaryApiKey":"SYNTHETIC_SECRET"}')
    else:
        data.rename(data.with_name("moved"))
        data.write_text("directory conflict")
    built = []
    request = inspection.RuntimeInspectionRequest(
        data.parent, "test-image", None, expected_spec=lambda image: built.append(image) or spec
    )
    report = Findings()
    # Private: the issuance half of `inspect_runtime` needs a Docker host and a sound layout.
    inspection._check_sandbox_spec(request, report)
    findings = report.report().findings
    assert any(
        f.severity.value == "fail" and "expectation is unavailable" in f.message for f in findings
    )
    assert built == []
    assert not any(f.severity.value == "pass" for f in findings)
    assert "SYNTHETIC_SECRET" not in str(findings)


def test_seed_mount_policy_no_app_does_not_inspect_invalid_policy(tmp_path, monkeypatch):
    from booley.runtime.session import inspection

    data = _seed_mount_policy_project(tmp_path, monkeypatch, "claude", "invalid")
    store_issued_spec(data.parent, SandboxSpec(image="test-image"))
    request = inspection.RuntimeInspectionRequest(
        data.parent,
        "test-image",
        None,
        expected_spec=lambda _image: sandbox_spec.comparable(
            session_issuance.load_issued_record(data.parent).spec
        ),
    )
    report = Findings()
    # Private: the issuance half of `inspect_runtime` needs a Docker host.
    inspection._check_sandbox_spec(request, report)
    assert {f.severity.value for f in report.report().findings} == {"pass"}


@pytest.mark.parametrize("policy", ["subscription", "api_key"])
def test_seed_mount_policy_state_partitions_belong_to_same_project(tmp_path, monkeypatch, policy):
    from booley.runtime.session import inspection

    own = sandbox_spec.state_volume_name(
        "claude", sandbox_spec.canonical_project_id(tmp_path), policy
    )
    foreign = "booley-claude-state-foreign-project"
    monkeypatch.setattr(inspection.idk, "state_volumes", lambda: [own, foreign])
    report = inspection.inspect_retained_resources(tmp_path, "docker")
    assert any(f.severity.value == "pass" and own in f.message for f in report.findings)
    assert any(
        "1 interactive state volume(s) from other projects" in f.message for f in report.findings
    )
    assert all(own not in detail.message for detail in report.details)


@pytest.mark.parametrize("tagged", [False, True])
@pytest.mark.parametrize("legacy", [False, True])
def test_inferred_cpp_harness_does_not_mask_explicit_tb_tag_audit(
    tmp_path, monkeypatch, tagged, legacy
):
    from tests.test_target_catalog import _category_sim_core

    _core_project(tmp_path, monkeypatch, {})
    _category_sim_core(tmp_path)
    core = tmp_path / "design.core"
    text = core.read_text().replace(
        "  broken_synth:\n    default_tool: yosys\n    filesets: [undefined]\n", ""
    )
    if legacy:
        text = text.replace(
            "    flow: sim\n    flow_options: {tool: verilator}", "    default_tool: verilator"
        )
    if not tagged:
        text = text.replace(", tags: [tb]", "")
    core.write_text(text)

    result = run_doctor(tmp_path)

    harness = _warnings(result, "sim.harness-untagged")
    assert any(
        "shared/main.cpp" in message and "tags:[tb]" in message for message in harness.values()
    )
    assert bool(_rows(result, Severity.FAIL, "none tagged tags:[tb]")) == (
        not tagged and not legacy
    )


def test_conditional_dependency_tb_tags_do_not_report_untagged_harness(tmp_path, monkeypatch):
    _core_project(
        tmp_path,
        monkeypatch,
        {
            "dut.sv": "module dut; endmodule\n",
            "tb.sv": 'module tb; initial $display("PASS"); endmodule\n',
            "design.core": "CAPI=2:\nname: ::conditional_top:0\nfilesets:\n"
            '  rtl: {files: [dut.sv], file_type: systemVerilogSource, depend: ["::conditional_tb:0"]}\n'
            "targets:\n  sim:\n    flow: sim\n    flow_options: {tool: verilator}\n"
            "    filesets: [rtl]\n    toplevel: tb\n",
            "dependency.core": "CAPI=2:\nname: ::conditional_tb:0\nfilesets:\n"
            "  tb: {files: [tb.sv], file_type: systemVerilogSource, tags: [tb]}\n"
            'targets:\n  default: {filesets: ["tool_verilator ? (tb)"]}\n',
        },
    )

    result = run_doctor(tmp_path)

    assert not _rows(result, Severity.FAIL, "none tagged tags:[tb]")
    assert not _warnings(result, "sim.harness-untagged")


def test_untagged_cpp_warning_does_not_mislabel_hdl_from_another_target(tmp_path, monkeypatch):
    from tests.test_target_catalog import _category_sim_core

    _core_project(tmp_path, monkeypatch, {})
    _category_sim_core(tmp_path)
    core = tmp_path / "design.core"
    text = (
        core.read_text()
        .replace("  broken_synth:\n    default_tool: yosys\n    filesets: [undefined]\n", "")
        .replace("files: [shared/dut.sv]", "files: [shared/dut.sv, shared/tb.sv]")
    )
    text += (
        "  sim_other:\n    flow: sim\n    flow_options: {tool: verilator}\n"
        "    filesets: [rtl, harness]\n    toplevel: tb\n"
    )
    core.write_text(text)

    harness = _warnings(run_doctor(tmp_path), "sim.harness-untagged").values()

    assert any("shared/main.cpp" in message for message in harness)
    assert all("shared/tb.sv" not in message for message in harness)


def test_explicitly_tagged_cpp_harness_is_not_reported_untagged(tmp_path, monkeypatch):
    from tests.test_target_catalog import _category_sim_core

    _core_project(tmp_path, monkeypatch, {})
    _category_sim_core(tmp_path)
    (tmp_path / "shared" / "tagged.cpp").write_text("// source\n")
    core = tmp_path / "design.core"
    core.write_text(
        core.read_text()
        .replace(
            "  harness:\n",
            "  tagged: {files: [shared/tagged.cpp], file_type: cppSource, tags: [tb]}\n  harness:\n",
        )
        .replace("filesets: [rtl, tb, harness]", "filesets: [rtl, tb, harness, tagged]")
    )

    harness = _warnings(run_doctor(tmp_path), "sim.harness-untagged").values()

    assert any("shared/main.cpp" in message for message in harness)
    assert all("shared/tagged.cpp" not in message for message in harness)


def _copyto_project(tmp_path, monkeypatch, inputs, *, run_cwd):
    """`ip/input.core` copying each of *inputs* (destination -> source bytes) to its
    `copyto` destination, and a Verilator sim and lint Target that depend on it."""
    files = {}
    entries = ""
    for index, (destination, content) in enumerate(inputs.items()):
        files[f"ip/payload{index}.mem"] = content
        entries += f"      - payload{index}.mem: {{copyto: {destination}}}\n"
    files["ip/input.core"] = (
        "CAPI=2:\nname: acme:ip:input:1.0\nfilesets:\n"
        f"  data:\n    file_type: user\n    files:\n{entries}"
        "targets:\n  default:\n    filesets: [data]\n"
    )
    files["design.core"] = (
        "CAPI=2:\nname: acme:ip:design:1.0\nfilesets:\n  data:\n    depend: [acme:ip:input:1.0]\n"
        "targets:\n"
        + _target("sim_copy", filesets="data", top="dut")
        + _target("lint_copy", flow="lint", filesets="data", top="dut")
    )
    sim = "" if run_cwd is None else f"run_cwd = {json.dumps(run_cwd)}\n"
    return _core_project(tmp_path, monkeypatch, files, sim=sim)


def test_sim_copyto_collision_check_is_absent(tmp_path, monkeypatch):
    _copyto_project(tmp_path, monkeypatch, {"collide.mem": "source"}, run_cwd=str(tmp_path))
    (tmp_path / "collide.mem").write_text("other", encoding="utf-8", newline="\n")

    result = run_doctor(tmp_path)

    assert [
        f.check_id for f in result.findings if f.check_id == "sim.runtime-input-collision"
    ] == []


def _stale_output_project(tmp_path, monkeypatch, *, tracked=(), git=True):
    """A Project with simulation outputs and other files at its top level.

    The sim Target names `boot.hex` and `lut[1].hex` (`copyto`) and `wave.ghw` (`trace_files`).
    Runs still use `live.vcd` (absolute `trace_files`), `sandbox.vcd` (its Sandbox path), and
    three untracked inputs: `stim.vcd` (a sim Target input), `alias.vcd` (reached through the
    declared symlink `sim/ref.vcd`) and `ref.hex` (a sim `copyto` destination that a lint
    Target declares as its own input). `results.xml` is ignored; *tracked* names are committed.
    """
    from tests.conftest import require_symlinks

    require_symlinks(tmp_path)
    if git:
        _committed_repo(tmp_path)
    live = (tmp_path / "live.vcd").as_posix()
    fs = _RTL_TB + (
        "  data: {file_type: user, files: [{sim/boot.bin: {copyto: boot.hex}},"
        " {sim/lut.bin: {copyto: 'lut[1].hex'}}, {sim/log.bin: {copyto: sub/console.log}},"
        " {sim/note.bin: {copyto: sub/../notes.txt}}, {sim/ref.bin: {copyto: ref.hex}},"
        " stim.vcd, sim/ref.vcd]}\n"
        "  lint_data: {file_type: user, files: [ref.hex]}\n"
    )
    targets = _target("sim_main", filesets="rtl, data", top="dut") + _target(
        "lint_data", flow="lint", filesets="rtl, lint_data", top="dut"
    )
    outputs = "dump.vcd results.xml notes.txt console.log boot.hex wave.ghw lut[1].hex"
    outputs += " lut1.hex live.vcd sandbox.vcd stim.vcd alias.vcd ref.hex"
    sources = ["sim/boot.bin", "sim/lut.bin", "sim/log.bin", "sim/note.bin", "sim/ref.bin"]
    files = dict.fromkeys([*outputs.split(), *sources], "x\n")
    files |= {"design.core": _core("design", targets, fs)}
    files[".gitignore"] = "results.xml\n"
    booley_dir = _core_project(
        tmp_path,
        monkeypatch,
        files,
        sim=f'trace_files = ["wave.ghw", "{live}", "/work/sandbox.vcd"]\n',
    )
    (tmp_path / "sim" / "ref.vcd").symlink_to(Path("..") / "alias.vcd")
    for name in tracked:
        run_bounded_child(["git", "add", "-f", name], cwd=tmp_path, check=True)
        _git_commit_all(tmp_path)
    forward_to_git(monkeypatch, "ls-files")
    return booley_dir


def _stale_findings(result: doctor.DoctorRunResult) -> list:
    return [f for f in result.findings if f.check_id == "sim.stale-output"]


def test_stale_sim_output_check_skips_when_git_cannot_list_files(tmp_path, monkeypatch):
    _stale_output_project(tmp_path, monkeypatch, git=False)

    result = run_doctor(tmp_path)

    assert _rows(result, Severity.SKIP, "stale simulation output check skipped")
    assert not _stale_findings(result)


def test_stale_sim_output_name_that_is_not_utf8_is_printed_escaped(tmp_path, monkeypatch):
    _stale_output_project(tmp_path, monkeypatch)
    (tmp_path / os.fsdecode(b"z\xe9.vcd")).write_bytes(b"x\n")

    [finding] = _stale_findings(run_doctor(tmp_path))

    assert finding.message.endswith(", wave.ghw, z\\xe9.vcd")


def test_fixed_location_glob_keeps_a_drive_absolute_path_whole_under_python_311_joins(monkeypatch):
    # run_doctor cannot reach this join with a Windows Path on a POSIX host, so the test calls the
    # helper that does it; the Windows host tests run the same case through run_doctor.
    use_python_311_windows_paths(monkeypatch, stale_outputs)

    glob_pattern = stale_outputs._fixed_location_glob(
        cast("Path", PureWindowsPath("C:/checkout")), "C:/checkout/top.vcd"
    )

    assert glob_pattern == "C:/checkout/top.vcd"


class TestDoctorCommonStateFromWorktree:
    """Doctor's Common Booley State (probes, Dockerfile, handle maps) lives in main."""

    @pytest.fixture
    def worktree_project(self, tmp_path, monkeypatch):
        main, worktree = linked_worktree(tmp_path, monkeypatch, layout="snapshot", runtime="host")
        project = readiness.ProjectAudit(
            project_root=worktree,
            booley_dir=BooleyPaths.for_checkout(worktree).checkout_dir,
            booley_toml={"sandbox": {"memory": "100g"}},
            first_target="",
        )
        return main / ".booley", project

    def test_project_dockerfile_is_read_from_main(self, worktree_project, monkeypatch):
        common, project = worktree_project
        _write_project_dockerfile(common.parent, mtime=2000.0)
        docker_cli_answers(monkeypatch, '"1970-01-01T00:16:40Z"\n')
        answer_image_check(
            monkeypatch, lifecycle.Status.CURRENT, selected_id="1970-01-01T00:16:40Z"
        )

        result = host_doctor.inspect_sandbox_image_freshness(
            project, "docker", "custom", checkout=None
        )
        warns = [f.message for f in result.report.findings if f.severity is Severity.WARN]

        assert warns and "predates" in warns[0]

    def test_handle_maps_are_read_from_main(self, worktree_project, monkeypatch):
        common, project = worktree_project
        stores: list[Path] = []
        real_store = doctor.handle_maps.HandleStore
        monkeypatch.setattr(
            doctor.handle_maps,
            "HandleStore",
            lambda directory, **kwargs: (
                stores.append(directory) or real_store(directory, **kwargs)
            ),
        )
        for name in (
            # Private: a linked-worktree Project needs the four Project checks below stubbed out; the whole run does not model that layout (not yet moved onto the public run).
            "_check_project_trackability",
            "_check_git_state",
            "_check_repo_footprint",
            "_check_custom_endpoints",
        ):
            monkeypatch.setattr(doctor, name, lambda *_args, **_kwargs: None)
        reporter = doctor_shared.Reporter.create()
        reporter.agent_check_enabled = lambda _name: False  # type: ignore[method-assign]

        doctor._run_project_checks(project, reporter)

        assert stores and set(stores) == {common}


@pytest.mark.parametrize("spelling", ["relative", "absolute"])
def test_doctor_refuses_project_dir_key(tmp_path: Path, capsys, spelling: str) -> None:
    root = tmp_path / "rtl"
    (root / ".booley").mkdir(parents=True)
    value = "tools/booley" if spelling == "relative" else (tmp_path / "ext").as_posix()
    toml_path = root / "booley.toml"
    toml_path.write_bytes(f'[project]\ndir = "{value}"\n'.encode())

    rc = doctor.run_doctor(argparse.Namespace(verbose=False, deep=False), root)
    output = capsys.readouterr().out
    assert rc == 2
    assert "[project].dir" in output
    assert str(toml_path) in output
    assert ".booley" in output
    assert "delete the key" in output


# ---------------------------------------------------------------------------
# Doctor Flow check reports.
# ---------------------------------------------------------------------------


_FLOW_FAIL_ROWS = [
    "  ✗  sim dry-run [sim_fast] failed with exit 3",
    f"     → see {Path('<root>', '.booley', _CHECKS_DIR, 'sim.sim_fast', '<run>', 'flow-reports')}",
    "      %Error: undefined signal foo",
    "      sim: reason follows",
    "      … (11 more line(s); see the report dir)",
]
_LINT_ROWS = [
    "  ✓  lint executes in the Sandbox",
    "  ✓  lint: 'verilator' on the Sandbox PATH",
    "  ✓  lint dry-run [lint_fast] passed",
]
_LINT_VERBOSE_EXCERPT = ["      lint: ok line one", "      … (2 more line(s); see the report dir)"]


def test_invalid_endpoint_config_is_left_to_the_endpoint_check(tmp_path):
    """A disabled name no endpoint carries makes the registry raise: stay silent, never crash."""
    # An invalid Project never reaches this check in a run, so the guard needs a direct call.
    notes: list[str] = []
    audit = doctor.ProjectAudit(
        project_root=tmp_path,
        booley_dir=tmp_path / ".booley",
        booley_toml={"specialists": {"typo": {"enabled": False}}},
        first_target="",
    )

    doctor._check_disabled_endpoints(audit, notes.append)

    assert notes == []


@pytest.mark.parametrize(
    ("location", "where"),
    [
        ("HAND_WRITTEN_SANDBOX", "run `booley init` in this Sandbox"),
        ("ISSUED_SANDBOX", "run `booley init` on the host"),
    ],
    ids=["hand-written", "issued"],
)
def test_init_fix_hints_name_where_to_run_init(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, location: str, where: str
) -> None:
    """Plain `booley init` fix hints follow the runtime location, in Doctor and readiness."""
    _core_project(
        tmp_path,
        monkeypatch,
        {".booley/config/cores/hidden.core": "CAPI=2:\nname: ::hidden:0\n"},
        toml="\n[stealth]\nenabled = true\n",
    )
    place(monkeypatch, RuntimeLocation[location])
    monkeypatch.setenv("BOOLEY_EGRESS", "unproxied")

    result = run_doctor(tmp_path)

    (missing,) = _warnings(result, "fusesoc.worktree-core-shadow").values()
    assert where in missing


@pytest.mark.parametrize("case", ["leftovers", "foreign", "non-utf8"])
def test_doctor_ignores_files_older_versions_left(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """Leftover copies and their state change no Doctor row; an unreadable core is still named."""
    cores = {f".booley/config/cores/{n}.core": f"CAPI=2:\nname: ::{n}:0\n" for n in ("a", "b")}
    booley_dir = _core_project(tmp_path, monkeypatch, cores, toml="\n[stealth]\nenabled = true\n")
    owned = b"CAPI=2:\n# Booley stealth core projection: .booley/config/cores/c.core\n"
    leftover = tmp_path / ".booley-projected-c.core"
    if case != "foreign":
        leftover.write_bytes(owned)
        (booley_dir / "tmp" / "fusesoc-isolated-cores").mkdir(parents=True)
        (booley_dir / "build" / "edalize" / "lint" / "x" / "core-mirror").mkdir(parents=True)
    if case == "foreign":
        leftover = tmp_path / ".booley-projected-b.core"
        leftover.write_bytes(b"CAPI=2:\nname: ::b:0\n")
    if case == "non-utf8":
        (tmp_path / "a.core").write_bytes(b"CAPI=2:\nname: ::a:\xff\n")
    before = leftover.read_bytes()

    result = run_doctor(tmp_path)

    messages = finding_messages(result)
    assert not [m for m in messages if "projection" in m.lower() or ".booley-projected-" in m]
    assert not [
        m for m in messages if m.startswith(("Flow dry-runs skipped", ".core audit skipped"))
    ]
    assert "lint dry-run [lint_fast] passed" in messages
    assert leftover.read_bytes() == before
    unreadable = [m for m in messages if ".core schema a.core: could not read .core" in m]
    assert len(unreadable) == (case == "non-utf8")


def test_doctor_notes_retired_gitignore_patterns_without_project_gitignore_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Doctor drops `project.gitignore` and notes only when `.booley/.gitignore` has old rules."""
    absent = tmp_path / "absent"
    absent.mkdir()
    absent_booley = _core_project(absent, monkeypatch, {})
    (absent_booley / ".gitignore").unlink(missing_ok=True)
    absent_result = run_doctor(absent)
    assert _warnings(absent_result, "project.gitignore") == {}
    assert not [m for m in finding_messages(absent_result, Severity.NOTE) if ".gitignore" in m]

    legacy = tmp_path / "legacy"
    legacy.mkdir()
    legacy_content = "flow-reports/\n/measurements/\n# custom\nmy_scratch/\n"
    legacy_booley = _core_project(legacy, monkeypatch, {".booley/.gitignore": legacy_content})
    legacy_result = run_doctor(legacy)
    assert legacy_result.exit_code == 0
    assert _warnings(legacy_result, "project.gitignore") == {}
    notes = [
        m for m in finding_messages(legacy_result, Severity.NOTE) if "still lists Booley" in m
    ]
    assert len(notes) == 1
    assert any(
        "__pycache__" in fix and "delete" in fix and ".gitignore" in fix
        for fix in _fixes(legacy_result, notes[0])
    )
    assert (legacy_booley / ".gitignore").read_text(encoding="utf-8") == legacy_content

    container = tmp_path / "container"
    container.mkdir()
    _core_project(container, monkeypatch, {".booley/.gitignore": "tmp/\n"})
    container_result = run_doctor(container)
    assert container_result.exit_code == 0
    assert _warnings(container_result, "project.gitignore") == {}
    assert [
        m for m in finding_messages(container_result, Severity.NOTE) if "still lists Booley" in m
    ]

    custom = tmp_path / "custom"
    custom.mkdir()
    _core_project(
        custom,
        monkeypatch,
        {".booley/.gitignore": "# project only\nmy_scratch/\nconfig/local.toml\n!flow-reports/\n"},
    )
    custom_result = run_doctor(custom)
    assert custom_result.exit_code == 0
    assert _warnings(custom_result, "project.gitignore") == {}
    assert not [m for m in finding_messages(custom_result, Severity.NOTE) if ".gitignore" in m]


_VERIBLE_CONTAINER_ROW = "verible-verilog-lint (a .core lint Target selects verible)"


@pytest.mark.parametrize(
    "configs",
    ['[fast]\ndefines = []\ntb_top = "tb"\ntests = ["smoke"]\n', "[broken"],
    ids=["valid", "malformed"],
)
def test_doctor_warns_once_that_configs_toml_is_ignored(tmp_path, monkeypatch, configs):
    booley_dir = write_project(tmp_path)
    patch_doctor_environment(monkeypatch, tmp_path, booley_dir)
    before = run_doctor(tmp_path)
    (booley_dir / "config" / "configs.toml").write_text(configs, encoding="utf-8")

    after = run_doctor(tmp_path)

    def other_rows(result):
        return [
            (f.severity, f.message) for f in result.findings if "configs.toml" not in f.message
        ]

    assert [f for f in before.findings if "configs.toml" in f.message] == []
    mentions = [f for f in after.findings if "configs.toml" in f.message]
    assert [(f.severity, f.check_id) for f in mentions] == [
        (Severity.WARN, "config.configs-toml-ignored")
    ]
    assert other_rows(after) == other_rows(before)


def test_doctor_targets_come_from_core_metadata_and_keep_all(tmp_path, monkeypatch):
    """Doctor runs every Target that opts into a Flow; it never picks a first one."""
    core = tmp_path / "unit.core"
    design = _core(
        "design",
        _target("sim_full", options="tool: icarus, iverilog_options: [-g2012]", doctor=True),
    )
    _core_project(tmp_path, monkeypatch, {"design.core": design, "demo.core": _BAD_DEPEND_CORE})
    # `lint_fast` loses its marker: no Doctor Target is left for the lint Flow.
    unmarked = core.read_text(encoding="utf-8").replace(
        "{tool: verilator, booley: {doctor: [lint]}}", "{tool: verilator}"
    )
    core.write_text(unmarked, encoding="utf-8")

    result = run_doctor(tmp_path)

    messages = finding_messages(result)
    assert "sim dry-run [sim_fast] passed" in messages
    assert "sim dry-run [sim_full] passed" in messages
    # No fallback to a first Target.
    assert not [m for m in messages if m.startswith("lint dry-run")]
    (missing,) = _rows(result, Severity.FAIL, "lint has no Doctor Target")
    assert missing.startswith("lint has no Doctor Target; available Targets: ")
    assert "lint_fast" in missing
    (fix,) = _fixes(result, missing)
    assert "flow_options.booley.doctor" in fix
    # FuseSoC rejects demo.core, but an unrelated rejected core must not turn the FAIL into a SKIP.
    assert _rows(result, Severity.FAIL, ".core schema demo.core")
    assert _rows(result, Severity.SKIP, "lint has no Doctor Target") == []


def test_every_known_booley_toml_table_is_silent():
    """A live table missing from the known set would warn (F-17).

    The set is derived: a second literal list here would drift exactly like the one that lost
    `[stealth]`.
    """
    audit = project_schema.audit_known_tables(
        {table: {} for table in project_schema.KNOWN_BOOLEY_TOML_TABLES}
    )

    assert audit.findings == ()


def test_misplaced_booley_key_yields_one_fail_and_skips_sibling_dry_runs(tmp_path, monkeypatch):
    """A `booley:` mapping beside `flow_options` makes FuseSoC ignore the whole core.

    The run reports that once, names core/Target/key and the fix, and does not dry-run (and
    FAIL) every sibling Target of the ignored core.
    """
    _core_project(
        tmp_path,
        monkeypatch,
        {
            "unit.core": None,
            "rtl/top.sv": "module top; endmodule\n",
            "picorv32_impl.core": _MISPLACED_BOOLEY_CORE,
        },
        sim="enabled = false\n",
        toml="\n[flows.fpga]\n",
    )

    result = run_doctor(tmp_path)

    fails = [f for f in result.findings if f.severity is Severity.FAIL]
    (rejection,) = [f for f in fails if "picorv32_impl.core" in f.message]
    assert "fpga_core" in rejection.message
    assert "booley" in rejection.message
    assert "targets.fpga_core.flow_options" in rejection.fix
    # A dry-run through the fake would report `passed` rows for these Targets.
    skipped = "skipped - FuseSoC rejects picorv32_impl.core; see the .core schema FAIL"
    assert [m for m in finding_messages(result) if "dry-run [" in m] == [
        f"lint dry-run [lint_core] {skipped} under FuseSoC .core checks",
        f"synth dry-run [synth_core] {skipped} under FuseSoC .core checks",
    ]
    assert _rows(
        result, Severity.SKIP, "fpga has no Doctor Target - FuseSoC rejects picorv32_impl.core"
    )


def test_repo_footprint_scaffolding_warns(tmp_path, monkeypatch):
    # A Booley-branded note committed at depth must be caught: the glob crosses `/`.
    _history_git(tmp_path, "init", "-q")
    (tmp_path / "firmware").mkdir()
    (tmp_path / "firmware" / "README.booley.md").write_text("notes\n", encoding="utf-8")
    _history_git(tmp_path, "add", "firmware")
    _core_project(tmp_path, monkeypatch, {})
    forward_to_git(monkeypatch, "*.booley.md")

    result = run_doctor(tmp_path)

    (message,) = _warnings(result, "project.scaffolding-tracked").values()
    assert "firmware/README.booley.md" in message


_FPGA_CORE_TEXT = (
    "  {name}:\n    flow: generic\n"
    "    flow_options: {{tool: verilator, part: xc7a35tcsg324-1{marker}}}\n"
    "    filesets: [rtl]\n    toplevel: dut\n"
)
_FPGA_NOT_APPLICABLE = "fpga not applicable - no [flows.fpga] table or marked Doctor Target"
_NO_FPGA_ENDPOINT = "MCP missing required endpoint(s): fpga"


@pytest.mark.parametrize(
    ("target", "toml", "severity", "row", "mcp_fail", "execution"),
    [
        pytest.param(
            "marked",
            "",
            Severity.FAIL,
            "fpga: Vivado batch startup",
            True,
            ["fpga dry-run [fpga_board] passed", "fpga: Vivado batch startup"],
            id="marked-no-table",
        ),
        pytest.param(
            "unmarked",
            "\n[flows.fpga]\n",
            Severity.FAIL,
            "fpga has no Doctor Target; available Targets: fpga_board",
            True,
            [],
            id="unmarked-table",
        ),
        pytest.param(
            "marked",
            "\n[flows.fpga]\nenabled = false\n",
            Severity.SKIP,
            "fpga disabled in booley.toml",
            False,
            [],
            id="marked-disabled",
        ),
        pytest.param(
            "unmarked", "", Severity.SKIP, _FPGA_NOT_APPLICABLE, False, [], id="unmarked-no-table"
        ),
        pytest.param(
            "synth_board",
            "",
            Severity.FAIL,
            "Target 'synth_board' selects incompatible Doctor Flow 'fpga' "
            "(CAPI2 flow=generic, EDA tool=verilator)",
            True,
            [],
            id="incompatible-axis",
        ),
    ],
)
def test_fpga_flow_audit_follows_table_and_marker(
    tmp_path, monkeypatch, target, toml, severity, row, mcp_fail, execution
):
    name = "synth_board" if target == "synth_board" else "fpga_board"
    marker = "" if target == "unmarked" else ", booley: {doctor: [fpga]}"
    core = _core(
        "design",
        _FPGA_CORE_TEXT.format(name=name, marker=marker),
        "  rtl: {files: [rtl/dut.sv]}\n",
    )
    booley_dir = _core_project(tmp_path, monkeypatch, {"design.core": core}, toml=toml)

    with _serving_mcp(monkeypatch, booley_dir, [*_MCP_SERVER_TOOLS, "mutation"]):
        result = run_doctor(tmp_path)

    assert _rows(result, severity, row)
    # The running server's catalog lacks the `fpga` endpoint.
    assert bool(_rows(result, Severity.FAIL, _NO_FPGA_ENDPOINT)) is mcp_fail
    # A disabled, not applicable or Target-less FPGA axis runs nothing; the Vivado startup owner
    # (never the per-binary probe) answers for a marked one.
    executed = sorted(
        m for m in finding_messages(result) if m.startswith(("fpga dry-run", "fpga: "))
    )
    assert len(executed) == len(execution)
    assert all(m.startswith(prefix) for m, prefix in zip(executed, sorted(execution), strict=True))


@pytest.mark.parametrize(
    ("tree", "row"),
    [
        pytest.param(
            "large", "large design (Doctor Target filesets: ~2 HDL files", id="large-target"
        ),
        pytest.param(
            "unrelated",
            "design size (Doctor Target filesets: ~2 HDL files / ~2 LOC) within --deep smoke budgets",
            id="unrelated-tree",
        ),
    ],
)
def test_design_size_counts_only_doctor_target_filesets(tmp_path, monkeypatch, tree, row):
    """A large Doctor Target is a NOTE, never a WARN; a large unrelated tree is not counted."""
    files: dict[str, str | None]
    if tree == "large":
        files = {
            "rtl/dut.sv": "module dut; endmodule\n" + "wire w;\n" * design_size.LARGE_DESIGN_LOC
        }
    else:
        files = {
            f"unrelated/large_{i}.sv": "module large; endmodule\n"
            for i in range(design_size.LARGE_DESIGN_FILES + 5)
        }
    _core_project(tmp_path, monkeypatch, files)

    result = run_doctor(tmp_path)

    (size_row,) = [
        m for m in finding_messages(result) if "design size" in m or "large design" in m
    ]
    assert size_row.startswith(row)
    assert (tree == "large") is bool(_rows(result, Severity.NOTE, "large design"))
    assert not _rows(result, Severity.WARN, "large design")


@pytest.mark.parametrize(
    ("snippet", "present", "absent"),
    [
        pytest.param(
            b'\n[jobs]\nmax_heavy = 2\nheavy_memory = "8g"\n',
            (
                "booley.toml sets retired [jobs] key max_heavy (line 17)",
                "delete [jobs].max_heavy (line 17); memory admission replaced it",
                "retired [jobs] key heavy_memory (line 18)",
                # Doctor did not stop at the config: later checks still ran.
                "project guidance file missing",
            ),
            (),
            id="max-heavy",
        ),
        pytest.param(
            b"\n[jobs]\nqueue_max = 8\n",
            (
                "booley.toml sets retired [jobs] key queue_max (line 17)",
                "delete [jobs].queue_max (line 17); the Job queue has no limit:"
                " a Job waits until it runs or is cancelled",
            ),
            ("memory admission replaced it",),
            id="queue-max",
        ),
        pytest.param(
            b"\n[jobs]\nmax_light = 2\n",
            (
                "booley.toml sets retired [jobs] key max_light (line 17)",
                "delete [jobs].max_light (line 17);"
                " Specialists and the Mutation Flow are admitted by memory",
            ),
            ("memory admission replaced it",),
            id="max-light",
        ),
        pytest.param(
            b'\n[jobs]\nmemory_budget = "24g"\n',
            (
                "booley.toml sets retired [jobs] key memory_budget (line 17)",
                "delete [jobs].memory_budget (line 17);",
                "set [sandbox].memory instead",
            ),
            ("memory admission replaced it",),
            id="memory-budget",
        ),
    ],
)
def test_retired_jobs_key_fails_with_its_own_fix(
    tmp_path, monkeypatch, capsys, snippet, present, absent
):
    """ADR 0087: Doctor reports a retired ``[jobs]`` key as a FAIL and keeps checking."""
    booley_dir = write_project(tmp_path)
    patch_doctor_environment(monkeypatch, tmp_path, booley_dir)
    toml = booley_dir / "config" / "booley.toml"
    toml.write_bytes(toml.read_bytes() + snippet)

    rc = doctor.run_doctor(argparse.Namespace(verbose=False, deep=False), tmp_path)

    output = colors.strip_ansi(capsys.readouterr().out)
    assert rc != 0
    assert all(text in output for text in present)
    assert not any(text in output for text in absent)


_LINT_WARN = "RESULT: WARN (58 warnings)\n"
_PARSE_ERROR = (
    "INFO: setting up\n"
    "WARNING: Parse error. Ignoring file /work/picorv32.core:\n"
    "data.filesets.tb.depend must be array\n"
)


@pytest.mark.parametrize(
    ("flow", "returncode", "stdout", "stderr", "severity", "row"),
    [
        pytest.param(
            "lint",
            1,
            _LINT_WARN,
            "",
            Severity.PASS,
            "lint deep check [lint_fast] ran end-to-end; the design has lint findings "
            "(exit 1 = WARN), which belong to `booley lint`",
            id="lint-findings",
        ),
        pytest.param(
            "lint",
            1,
            "RESULT: FAIL — lint_eth: %Error: undefined variable\n",
            "",
            Severity.FAIL,
            "lint deep check [lint_fast] failed with exit 1",
            id="lint-fatal-report",
        ),
        pytest.param(
            "lint",
            1,
            "",
            "%Error: failed to elaborate\n",
            Severity.FAIL,
            "lint deep check [lint_fast] failed with exit 1",
            id="lint-no-verdict",
        ),
        pytest.param(
            "lint",
            2,
            _LINT_WARN,
            _PARSE_ERROR,
            Severity.FAIL,
            "lint deep check [lint_fast] failed with exit 2",
            id="lint-exit-2",
        ),
        pytest.param(
            "sim",
            1,
            _LINT_WARN,
            "",
            Severity.FAIL,
            "sim deep check [sim_fast] failed with exit 1",
            id="sim-exit-1",
        ),
    ],
)
def test_deep_lint_findings_are_not_tool_failure(
    tmp_path, monkeypatch, capsys, flow, returncode, stdout, stderr, severity, row
):
    """B3 (Taxi F-31): lint exits 1 on a WARN verdict, which --deep must not read as breakage.

    Only lint's exit 1 with a WARN verdict is a findings run: a fatal report, a missing verdict,
    exit 2 and every other Flow's exit 1 still FAIL, and the FAIL prints the last line of the
    tool's output (a first-line-only excerpt dropped the reason after `Ignoring file X:`).
    """
    _core_project(tmp_path, monkeypatch, {})
    _answer_command(
        monkeypatch,
        lambda cmd: f"booley.flows.{flow}" in cmd and "--dry-run" not in cmd,
        returncode=returncode,
        stdout=stdout,
        stderr=stderr,
    )

    result = run_doctor(tmp_path, deep=True)

    assert row in _rows(result, severity, row)
    if severity is Severity.FAIL:
        assert (stderr or stdout).splitlines()[-1] in capsys.readouterr().out


_LINT_DECLARATIONS = {
    "lint": "flow: lint\n    flow_options: {{tool: {tool}, {marker}}}",
    "sim": "flow: sim\n    flow_options: {{tool: {tool}, {marker}}}",
    "default_tool": "default_tool: {tool}\n    flow_options: {{{marker}}}",
    "mixed": "flow: lint\n    default_tool: {tool}\n    flow_options: {{{marker}}}",
}


def _lint_style_project(tmp_path, monkeypatch, eda_tool, declaration, marker):
    """A Project whose `lint.core` holds the lint Target `lint_style`; *marker* may be empty."""
    text = _LINT_DECLARATIONS[declaration].format(tool=eda_tool, marker=marker)
    core = (
        "CAPI=2:\nname: acme:ip:lint:1.0\nfilesets:\n  rtl: {files: [rtl/dut.sv]}\ntargets:\n"
        f"  lint_style:\n    {text}\n    filesets: [rtl]\n    toplevel: dut\n"
    )
    _core_project(tmp_path, monkeypatch, {"lint.core": core})


_LINT_POLICY_ROWS = [
    ("verible", "lint", True, "verible-verilog-lint", True),
    ("veriblelint", "lint", True, "verible-verilog-lint", True),
    ("verilator", "lint", True, "verilator", False),
    ("not-verible", "lint", False, None, False),
    ("slang", "lint", False, None, False),
    ("veriblelint", "default_tool", False, None, False),
    ("verible", "default_tool", True, "verible-verilog-lint", True),
    ("veriblelint", "sim", False, None, False),
    ("verilator", "mixed", False, "verilator", False),
    ("verible", "mixed", False, "verible-verilog-lint", False),
    ("veriblelint", "mixed", False, "verible-verilog-lint", False),
]


@pytest.mark.parametrize(
    ("eda_tool", "declaration", "compatible", "binary", "verible"),
    _LINT_POLICY_ROWS,
    ids=[f"{row[0]}-{row[1]}" for row in _LINT_POLICY_ROWS],
)
def test_authored_lint_doctor_eda_tool_policy(
    tmp_path, monkeypatch, eda_tool, declaration, compatible, binary, verible
):
    """A marked lint Target selects Verible only through its Flow's EDA tool (f27325c2a)."""
    _lint_style_project(tmp_path, monkeypatch, eda_tool, declaration, "booley: {doctor: [lint]}")

    result = run_doctor(tmp_path)

    incompatible = "Target 'lint_style' selects incompatible Doctor Flow 'lint'"
    assert (not _rows(result, Severity.FAIL, incompatible)) is compatible
    assert bool(_rows(result, Severity.PASS, _VERIBLE_CONTAINER_ROW)) is verible
    if binary is not None:
        assert _probed_binaries(monkeypatch, tmp_path, "lint_style", "lint") == [binary]


def test_unmarked_verible_lint_target_still_gets_the_container_row(tmp_path, monkeypatch):
    """The Verible gate reads every lint Target, not only the ones marked for Doctor."""
    _lint_style_project(tmp_path, monkeypatch, "verible", "lint", "")

    assert _rows(run_doctor(tmp_path), Severity.PASS, _VERIBLE_CONTAINER_ROW)


def _line_endings_repo(
    root: Path, autocrlf: str, files: tuple[tuple[str, bytes], ...] = ()
) -> None:
    """A Git repository at *root* with `core.autocrlf` set and *files* committed."""
    run_bounded_child(["git", "init", "-q", str(root)], check=True)
    run_bounded_child(["git", "-C", str(root), "config", "core.autocrlf", autocrlf], check=True)
    for name, data in files:
        (root / name).write_bytes(data)
        run_bounded_child(["git", "-C", str(root), "add", "-f", name], check=True)
    if files:
        identity = ["-c", "user.name=t", "-c", "user.email=t@t"]
        run_bounded_child(["git", "-C", str(root), *identity, "commit", "-qm", "c"], check=True)


def _recheckout(root: Path, name: str) -> None:
    """Delete *name* and check it out again under the repository's current line-ending rules."""
    (root / name).unlink()
    run_bounded_child(["git", "-C", str(root), "checkout", "--", name], check=True)


_LF_FILE = (("a.v", b"module a;\nendmodule\n"),)


@pytest.mark.parametrize(
    ("files", "recheckout"),
    [
        pytest.param(_LF_FILE, None, id="lf-tree"),
        pytest.param(
            ((".gitattributes", b"*.txt text eol=crlf\n"), ("intentional.txt", b"alpha\nbeta\n")),
            "intentional.txt",
            id="explicit-crlf-policy",
        ),
        # A `*.bat -text` payload is stored and checked out CRLF on purpose: byte-identical to
        # the index, so clean in the container too (the false positive that hit taxi).
        pytest.param(
            ((".gitattributes", b"* text eol=lf\n*.bat -text\n"), ("run.bat", b"@echo off\r\n")),
            None,
            id="minus-text-payload",
        ),
    ],
)
def test_container_safe_checkout_passes(tmp_path: Path, files, recheckout):
    _line_endings_repo(tmp_path, "false", files)
    if recheckout:
        _recheckout(tmp_path, recheckout)

    report = _inspect_line_endings(tmp_path)

    assert _findings(report, Severity.PASS)
    assert not _findings(report, Severity.WARN)
    assert not _findings(report, Severity.FAIL)


@pytest.mark.parametrize("stale_index_stat", [True, False], ids=["stale-index-stat", "crlf-tree"])
def test_crlf_checkout_fails_with_the_init_fix(tmp_path: Path, stale_index_stat: bool):
    """Ticket Mode is broken right now: the container reads every one of these as modified."""
    _line_endings_repo(tmp_path, "true", _LF_FILE)
    _recheckout(tmp_path, "a.v")
    if stale_index_stat:
        run_bounded_child(
            ["git", "-C", str(tmp_path), "config", "core.autocrlf", "false"], check=True
        )
        (tmp_path / "a.v").write_bytes(b"module a;\nendmodule\n")
        # Git still lists the file as modified although `git diff` sees no change.
        status = ["git", "-C", str(tmp_path), "status", "--porcelain", "--untracked-files=no"]
        assert run_bounded_child(status, check=True).stdout == " M a.v\n"
        assert run_bounded_child(["git", "-C", str(tmp_path), "diff", "--quiet"]).returncode == 0

    (failed,) = _findings(_inspect_line_endings(tmp_path), Severity.FAIL)

    assert ("stale" in failed.message) is stale_index_stat
    assert "booley init" in failed.fix
    assert "--fix-line-endings" not in failed.fix


@pytest.mark.parametrize(
    ("actionable", "expected"),
    [
        pytest.param("CRLF_MISMATCH", [(Severity.FAIL, None)], id="crlf-mismatch"),
        pytest.param(
            "AUTOCRLF_EFFECTIVE_TRUE", [(Severity.WARN, "git.autocrlf-risk")], id="autocrlf-true"
        ),
    ],
)
def test_actionable_line_ending_finding_precedes_unreadable_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, actionable: str, expected
):
    from booley.harness.setup.line_endings import (
        LineEndingObservation,
        LineEndingObservationCode,
        LineEndingReport,
        LineEndingRepository,
        LineEndingStatus,
        RepositoryLineEndingReport,
    )

    observations = (
        LineEndingObservation(LineEndingObservationCode[actionable]),
        LineEndingObservation(
            LineEndingObservationCode.STATUS_UNREADABLE, detail="git diff timed out"
        ),
    )
    repository = LineEndingRepository("project-checkout", tmp_path)
    report = LineEndingReport(
        LineEndingStatus.UNSAFE,
        (RepositoryLineEndingReport(repository, LineEndingStatus.UNSAFE, observations, ()),),
        (),
    )
    monkeypatch.setattr(readiness, "reconcile_project_line_endings", lambda *_a, **_kw: report)

    findings = _inspect_line_endings(tmp_path).findings

    assert [(finding.severity, finding.check_id) for finding in findings] == expected


@pytest.mark.parametrize(
    ("stealth", "location", "worktree_gone"),
    [
        pytest.param(True, ".gitattributes", False, id="stealth-gitattributes"),
        pytest.param(True, ".git/info/attributes", False, id="stealth-info-attributes"),
        pytest.param(False, ".gitattributes", False, id="plain-gitattributes"),
        pytest.param(False, ".git/info/attributes", False, id="plain-info-attributes"),
        pytest.param(True, None, True, id="stealth-worktree-gone"),
    ],
)
def test_line_endings_leave_retired_attributes_state_unreported(
    tmp_path: Path, stealth: bool, location: str | None, worktree_gone: bool
):
    """Doctor neither rewrites Booley-written attribute rules nor reports them (8cf8b14c0)."""
    from booley.harness.setup.line_endings import LineEndingMode, reconcile_project_line_endings

    root = tmp_path / "repo"
    root.mkdir()
    _line_endings_repo(root, "false", ((".gitignore", b".booley/\n"),))
    run_bounded_child(["git", "-C", str(root), "config", "core.eol", "lf"], check=True)
    data = root / ".booley"
    (data / "config").mkdir(parents=True)
    (data / "config" / "booley.toml").write_text(f"[stealth]\nenabled = {str(stealth).lower()}\n")
    rule = b"* text=auto eol=lf\n"
    if location is not None:
        written = root / location
        written.parent.mkdir(exist_ok=True)
        written.write_bytes(rule)
        reconcile_project_line_endings(root, data, mode=LineEndingMode.REPAIR)
    if worktree_gone:
        # A registered worktree whose directory is gone used to leave its attributes unknown.
        sibling = tmp_path / "sibling"
        run_bounded_child(
            ["git", "-C", str(root), "worktree", "add", "-q", str(sibling), "-b", "side"],
            check=True,
        )
        shutil.rmtree(sibling)

    report = _inspect_line_endings(root, data)

    if location is not None:
        assert written.read_bytes() == rule
    assert len(_findings(report, Severity.PASS)) == 1
    assert not _findings(report, Severity.WARN) and not _findings(report, Severity.FAIL)


def _run_cwd_layout(root: Path, *steps: str) -> None:
    """Build `run` under *root*: a `file`, or a `dir` with a placeholder, `add`ed, `commit`ted."""
    for step in steps:
        if step == "file":
            (root / "run").write_text("file\n", encoding="utf-8")
        elif step == "dir":
            (root / "run").mkdir()
            (root / "run" / ".gitkeep").write_text("", encoding="utf-8")
        elif step == "add":
            run_bounded_child(["git", "add", "-f", "run/.gitkeep"], cwd=root, check=True)
        else:
            _git_commit_all(root, "placeholder")


def _run_cwd_rows(result: doctor.DoctorRunResult) -> list[DiagnosticFinding]:
    return [
        f
        for f in result.findings
        if (f.check_id or "").startswith("sim.run-cwd") or f.message.startswith("sim run_cwd")
    ]


@pytest.mark.parametrize(
    ("steps", "sim", "expected"),
    [
        pytest.param(
            (), 'run_cwd = "run"\n', ("warn", "sim.run-cwd-missing", "run"), id="missing"
        ),
        pytest.param(
            ("file",),
            'run_cwd = "run"\n',
            ("warn", "sim.run-cwd-missing", "not a directory"),
            id="regular-file",
        ),
        pytest.param(
            ("dir",), 'run_cwd = "run"\n', ("warn", "sim.run-cwd-untracked", ""), id="untracked"
        ),
        # Only the committed tree counts: a placeholder staged in the index is not enough.
        pytest.param(
            ("dir", "add"), 'run_cwd = "run"\n', ("warn", "sim.run-cwd-untracked", ""), id="staged"
        ),
        pytest.param(
            ("dir", "add", "commit"),
            'run_cwd = "run"\n',
            ("pass", "", "sim run_cwd run is committed"),
            id="committed",
        ),
        pytest.param((), 'run_cwd = "run"\nenabled = false\n', None, id="disabled"),
        pytest.param((), 'run_cwd = "."\n', None, id="current-directory"),
        pytest.param((), 'run_cwd = "runs/{attempt}"\n', None, id="templated"),
        pytest.param((), 'run_cwd = "runs/{bogus}"\n', None, id="unknown-template"),
    ],
)
def test_sim_run_cwd_preflight(tmp_path, monkeypatch, steps, sim, expected):
    _committed_repo(tmp_path)
    _run_cwd_layout(tmp_path, *steps)
    _core_project(tmp_path, monkeypatch, {}, sim=sim)
    # The check asks Git for the committed tree; a staged placeholder must not satisfy it.
    forward_to_git(monkeypatch, "ls-tree", "ls-files")

    rows = _run_cwd_rows(run_doctor(tmp_path))

    if expected is None:
        assert rows == []
        return
    (row,) = rows
    severity, check_id, text = expected
    assert (str(row.severity), row.check_id or "") == (severity, check_id)
    assert text in row.message
    if check_id == "sim.run-cwd-missing":
        assert str(tmp_path / "run") in row.message and row.subject == "run"


def test_sim_run_cwd_inside_nested_project_repo_uses_the_innermost_repository(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The host repo ignores ``.booley/``; its own repo owns the placeholder."""
    _committed_repo(tmp_path)
    booley_dir = _core_project(tmp_path, monkeypatch, {}, sim='run_cwd = ".booley/runs/sim"\n')
    _committed_repo(booley_dir)
    (booley_dir / "runs" / "sim").mkdir(parents=True)
    (booley_dir / "runs" / "sim" / ".gitkeep").write_text("", encoding="utf-8")
    run_bounded_child(["git", "add", "-f", "runs/sim/.gitkeep"], cwd=booley_dir, check=True)
    _git_commit_all(booley_dir, "placeholder")
    forward_to_git(monkeypatch, "ls-tree", "ls-files")

    (row,) = _run_cwd_rows(run_doctor(tmp_path))

    assert (str(row.severity), row.message) == (
        "pass",
        "sim run_cwd .booley/runs/sim is committed",
    )


_NO_SEAT_CAP = "vivado has no Seat Cap: every licensed EDA tool the Project uses needs one"


@pytest.mark.parametrize(
    ("toml", "rows"),
    [
        pytest.param("\n[flows.fpga]\n", [(Severity.FAIL, _NO_SEAT_CAP)], id="fpga-flow"),
        # `provisioning = "image"`: host provisioning is a schema error on Windows and hides the check.
        pytest.param(
            '\n[eda.vivado]\nprovisioning = "image"\n',
            [(Severity.FAIL, _NO_SEAT_CAP)],
            id="vivado-declared",
        ),
        pytest.param(
            "\n[flows.fpga]\n[jobs.seats]\nvivado = 2\n",
            [(Severity.PASS, "Seat Cap: vivado = 2")],
            id="capped",
        ),
        # Vivado is declared but the FPGA Flow is off: Booley provisions none, no seat is owed.
        pytest.param(
            '\n[flows.fpga]\nenabled = false\n[eda.vivado]\nprovisioning = "image"\n',
            [],
            id="vivado-fpga-disabled",
        ),
        pytest.param("", [], id="nothing-licensed"),
    ],
)
def test_seat_cap_check(tmp_path, monkeypatch, toml, rows):
    """ADR 0087: every licensed EDA tool in use needs a Seat Cap."""
    _core_project(tmp_path, monkeypatch, {}, toml=toml)

    result = run_doctor(tmp_path)

    assert [(f.severity, f.message) for f in result.findings if "Seat Cap" in f.message] == rows
    if rows and rows[0][0] is Severity.FAIL:
        (fix,) = _fixes(result, "Seat Cap")
        assert "[jobs.seats] vivado = <seats you own>" in fix


def test_seat_cap_check_leaves_malformed_seats_to_the_schema_audit(tmp_path):
    # Private: no run reaches this guard. The schema audit rejects a malformed [jobs.seats] first,
    # and Doctor then runs with no Project.
    rec = _Rec()
    malformed = {"flows": {"fpga": {"enabled": True}}, "jobs": {"seats": {"vivado": 0}}}

    doctor._check_seat_caps(_adr28_project(tmp_path, booley_toml=malformed), rec.p, rec.f)

    assert rec.events == []


def test_nonstealth_doctor_reports_selectively_ignored_config(tmp_path, monkeypatch):
    _history_git(tmp_path, "init", "-q")
    excludes = tmp_path / "global ignores"
    excludes.write_bytes(b"# local policy\n.booley/config/booley.toml\n")
    _history_git(tmp_path, "config", "core.excludesFile", str(excludes))
    # The fixture's `/.booley` exclude would hide every input and mask the selective rule.
    _core_project(
        tmp_path,
        monkeypatch,
        {".git/info/exclude": "/.devcontainer\n"},
        toml="\n[stealth]\nenabled = false\n",
    )
    forward_to_git(monkeypatch, "check-ignore")

    result = run_doctor(tmp_path)

    warned = _warnings(result, "project.inputs-ignored")
    (message,) = warned.values()
    assert ".booley/config/booley.toml (1 path(s))" in message
    assert f"{excludes}:2:" in message
    (fix,) = _fixes(result, ".booley/config/booley.toml (1 path(s))")
    assert "edit the reported" in fix
    assert excludes.read_text() == "# local policy\n.booley/config/booley.toml\n"


@pytest.mark.parametrize(
    ("records", "message"),
    [
        ((0, "1.2.3.4\n1.2.3.4\n"), "browser is the Sandbox Image's headless Chrome 1.2.3.4"),
        ((0, "9.9.9.9\n1.2.3.4\n"), "Chrome 9.9.9.9, the Sandbox Image ships 1.2.3.4"),
        ((1, "1.2.3.4\n"), "browser check failed: exited 1: cat: no such file"),
        ((0, "1.2.3.4\n"), "browser check failed: printed 1 lines, not two versions"),
    ],
    ids=["match", "mismatch", "unrecorded", "short"],
)
def test_doctor_checks_the_preview_browser_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, records: tuple[int, str], message: str
) -> None:
    runtime_setup(tmp_path, monkeypatch)
    asked: list[list[str]] = []

    def cat_records(cmd: list[str]) -> bool:
        if cmd[-3:] != BROWSER_RECORDS:
            return False
        asked.append(cmd)
        return True

    _answer_command(
        monkeypatch,
        cat_records,
        returncode=records[0],
        stdout=records[1],
        stderr="cat: no such file\n",
    )

    result = run_doctor(tmp_path)

    (finding,) = [f for f in result.findings if f.message.startswith("T3 Code's preview")]
    assert message in finding.message
    passed = message.startswith("browser is")
    assert str(finding.severity) == ("pass" if passed else "fail")
    assert passed or finding.fix.startswith("recreate the Sandbox: ")
    assert asked == [BROWSER_RECORDS]


_HOST_RERUN = (
    "rerun `booley doctor` in a T3 Code thread's terminal "
    "(from a host shell: `booley session enter -- booley doctor`)"
)


@pytest.mark.parametrize(
    ("reply", "returncode"),
    [
        pytest.param("t3 v{pin}\n", 0, id="pinned"),
        pytest.param("t3 v0.0.1\n", 0, id="other"),
        pytest.param("", 127, id="missing"),
    ],
)
def test_doctor_checks_the_pinned_t3_code_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reply: str, returncode: int
) -> None:
    runtime_setup(tmp_path, monkeypatch)
    # The probe of the Sandbox's own T3 Code port.
    monkeypatch.setattr(incontainer_setup, "t3_state", lambda: "running")
    pin = t3_pin()
    asked: list[list[str]] = []

    def version_command(cmd: list[str]) -> bool:
        if cmd[-2:] != ["t3", "--version"]:
            return False
        asked.append(cmd)
        return True

    _answer_command(
        monkeypatch,
        version_command,
        returncode=returncode,
        stdout=reply.format(pin=pin),
        stderr="pulled\nt3: not found\n",
    )

    result = run_doctor(tmp_path)

    ((severity, message, fix),) = [
        (str(f.severity), f.message, f.fix)
        for f in result.findings
        if f.message.startswith("T3 Code") and "installed" in f.message
    ]
    assert asked == [["t3", "--version"]]
    assert "T3 Code answers on 127.0.0.1:3773 in the Sandbox" in finding_messages(result)
    assert "T3 Code relay check skipped - it runs from the host" in finding_messages(result)
    steps = sandbox_apply.in_sandbox_steps()
    if returncode:
        assert (severity, message) == (
            "fail",
            f"T3 Code {pin} installed check failed: t3 --version exited 127: t3: not found",
        )
        assert fix == f"rerun `booley doctor`; if it fails again, recreate the Sandbox: {steps}"
        assert result.exit_code == 1
    elif "v0.0.1" in reply:
        assert (severity, message) == (
            "fail",
            f"T3 Code {pin} is not installed: t3 --version reported t3 v0.0.1",
        )
        assert fix == f"recreate the Sandbox: {steps}"
    else:
        assert (severity, message) == (
            "pass",
            f"T3 Code {pin} installed (the version the manifest pins)",
        )


def test_a_missing_t3_binary_fails_the_install_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from booley.runtime.session import t3_inspection

    place(monkeypatch, RuntimeLocation.HOST)

    command = [str(tmp_path / "t3"), "--version"]
    (finding,) = t3_inspection.inspect_install(command, lambda: "steps").findings

    assert "installed check failed: t3 --version could not run: " in finding.message
    assert finding.fix == f"{_HOST_RERUN}; if it fails again, recreate the Sandbox: steps"


def test_doctor_names_a_prepared_worktrees_own_booley_directory(tmp_path, monkeypatch):
    isolate_git(tmp_path, monkeypatch)
    main = tmp_path / "main"
    doctor_project(main)
    root = prepared_worktree(main, main / ".booley" / "t3-worktrees" / "t1")
    booley_dir = root / ".booley"
    (booley_dir / ".gitignore").unlink(missing_ok=True)
    (booley_dir / "FUSESOC_IGNORE").unlink(missing_ok=True)
    patch_doctor_environment(monkeypatch, root, booley_dir)
    forward_to_git(monkeypatch, "--show-toplevel")

    result = run_doctor(root)

    [marker] = [f for f in result.findings if "FUSESOC_IGNORE missing" in f.message]
    assert "run `booley init` on the host" in marker.message


def test_slot_store_probe_verifies_sqlite_wal_writability(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC5: Doctor's slot store probe verifies SQLite WAL writability and fails on corrupt DB."""
    from booley.runtime import admission_db

    slots_root = tmp_path / "slots"
    monkeypatch.setenv("BOOLEY_SLOTS_DIR", str(slots_root))
    passes: list[object] = []
    fails: list[tuple[object, object]] = []

    doctor._check_slot_store_writable(passes.append, lambda msg, fix: fails.append((msg, fix)))

    db_path = slots_root / admission_db.DB_FILENAME
    assert len(passes) == 1 and fails == []
    assert db_path.is_file()
    with admission_db.open_read(db_path) as conn:
        mode = conn.execute("PRAGMA journal_mode").fetchone()
        assert mode is not None and str(mode[0]).lower() == "wal"
        meta = admission_db.read_store_meta(conn, db_path)
        assert meta is not None and "doctor_probe" not in meta

    # Corrupt admission.db must fail the Doctor probe with database-invalid guidance.
    db_path.write_bytes(b"not-a-sqlite-database")
    doctor._check_slot_store_writable(passes.append, lambda msg, fix: fails.append((msg, fix)))
    assert len(passes) == 1 and len(fails) == 1
    assert "database invalid" in str(fails[0][0])
    assert "corrupt admission database" in str(fails[0][1])


@pytest.mark.parametrize("inner", ["git-dir", "git-file"])
def test_doctor_reports_stealth_leftovers_in_one_run(tmp_path, monkeypatch, inner):
    booley_dir = write_project(tmp_path)
    git_init(tmp_path)
    with (booley_dir / "config" / "booley.toml").open(
        "a", encoding="utf-8", newline="\n"
    ) as stream:
        stream.write("\n[stealth]\nenabled = false\n")
    if inner == "git-dir":
        (booley_dir / ".git").mkdir()
        (booley_dir / ".git" / "HEAD").write_bytes(b"ref: refs/heads/main\n")
    else:
        (booley_dir / ".git").write_bytes(b"gitdir: ../elsewhere\n")
    exclude = tmp_path / ".git" / "info" / "exclude"
    exclude.write_bytes(b"/.devcontainer\n# mine\n/.booley\n")
    hooks = install_old_hooks(tmp_path)
    write_hook(hooks / "commit-msg.pre-booley", b"#!/bin/sh\nexit 0\n")
    watched = [exclude, *hooks.iterdir(), booley_dir / ".managed" / "project-git-hooks.pyz"]
    watched += [booley_dir / ".git" / "HEAD" if inner == "git-dir" else booley_dir / ".git"]
    before = {path: path.read_bytes() for path in watched}
    patch_doctor_environment(monkeypatch, tmp_path, booley_dir)
    forward_to_git(monkeypatch, "--git-path")

    result = run_doctor(tmp_path)

    assert any("[stealth]" in text for text in finding_messages(result, Severity.FAIL))
    found = {
        (finding.check_id, finding.subject)
        for finding in result.findings
        if (finding.check_id or "").startswith("stealth.")
    }
    assert found == {
        ("stealth.booley-dir-repository", ".booley/.git"),
        ("stealth.booley-dir-excluded", ".booley"),
        ("stealth.project-git-hooks", "commit-msg"),
        ("stealth.project-git-hooks", "pre-push"),
        ("stealth.project-git-hooks", "project-git-hooks.pyz"),
    }
    assert {path: path.read_bytes() for path in watched} == before


def _assert_symlink_refusal_text(text: str, entry: Path, target: Path) -> None:
    for expected in (
        str(entry),
        str(target.resolve()),
        "booley init",
        "Project repository",
        "recreate",
    ):
        assert expected in text


def _assert_symlink_doctor_finding(result: doctor.DoctorRunResult, entry: Path, ext: Path) -> None:
    assert result.exit_code == 1 and len(result.findings) == 1
    finding = result.findings[0]
    assert finding.severity is Severity.FAIL and finding.check_id == "project.booley-dir-link"
    assert str(entry) in finding.message and str(ext.resolve()) in finding.message
    assert all(s in finding.fix for s in ("booley init", "Project repository", "recreate"))
    assert finding.fix not in finding.message


def _assert_symlink_cli_and_flow_refusals(
    project: Path, entry: Path, ext: Path, tmp_path: Path, monkeypatch, capsys
) -> None:
    from booley.flows.lint.flow import LintFlow
    from booley.harness import booley as cli
    from booley.harness import init_cmd

    def run_cli(*argv: str, cwd: Path) -> tuple[int, str, str]:
        monkeypatch.chdir(cwd)
        monkeypatch.setattr(sys, "argv", ["booley", *argv])
        capsys.readouterr()
        code = cli.main()
        captured = capsys.readouterr()
        return code, captured.out, captured.err

    place(monkeypatch, RuntimeLocation.ISSUED_SANDBOX)
    code, stdout, stderr = run_cli("doctor", cwd=project)
    assert code == 1 and "project.booley-dir-pin" not in (stdout + stderr)
    assert str(entry) in stdout and str(ext.resolve()) in stdout
    place(monkeypatch, RuntimeLocation.HOST)

    for check_only in (True, False):
        capsys.readouterr()
        assert init_cmd.run_init(argparse.Namespace(check_only=check_only), project) == 2
        captured = capsys.readouterr()
        _assert_symlink_refusal_text(captured.out + captured.err, entry, ext)

    code, _out, err = run_cli("flow", "lint", cwd=project)
    assert code == 2
    _assert_symlink_refusal_text(err, entry, ext)

    monkeypatch.setenv("BOOLEY_CONTAINER", "1")
    result = LintFlow().execute(
        LintFlow.request_type(target="lint_dut", work_dir=project, report_dir=tmp_path / "reports")
    )
    assert result.exit_code != 0
    _assert_symlink_refusal_text(result.outcome.report_text, entry, ext)

    monkeypatch.delenv("BOOLEY_CONTAINER", raising=False)
    inner = project / "inner"
    inner.mkdir()
    run_bounded_child(["git", "init", str(inner)], check=True)
    place(monkeypatch, RuntimeLocation.ISSUED_SANDBOX)
    assert run_cli("doctor", cwd=inner)[0] == 2


def test_doctor_fails_on_symlinked_booley_dir(tmp_path, monkeypatch, capsys):
    """Symlinked ``.booley`` fails Doctor (project.booley-dir-link), init, and Flows."""
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    monkeypatch.delenv("BOOLEY_CONTAINER", raising=False)
    project, ext = tmp_path / "project", tmp_path / "ext"
    project.mkdir()
    (ext / "config").mkdir(parents=True)
    (ext / "config" / "booley.toml").write_bytes(b"[project]\n")
    entry = project / ".booley"
    entry.symlink_to(ext, target_is_directory=True)
    args = argparse.Namespace(verbose=False, deep=False)

    monkeypatch.setenv("BOOLEY_CONTAINER", "1")
    _assert_symlink_doctor_finding(doctor.run_doctor_result(args, project), entry, ext)

    _assert_symlink_cli_and_flow_refusals(project, entry, ext, tmp_path, monkeypatch, capsys)

    real = tmp_path / "real"
    real.mkdir()
    write_project(real)
    patch_doctor_environment(monkeypatch, real, real / ".booley")
    ids = {f.check_id for f in run_doctor(real).findings}
    assert "project.booley-dir-pin" not in ids and "project.booley-dir-link" not in ids


_LAYOUT_STEP = re.compile(r"^\d+\. Delete `([^`]+)`", re.MULTILINE)
_MOVE_STEP = re.compile(r"^\d+\. Move `([^`]+)` to `([^`]+)`", re.MULTILINE)
_CREATE_STEP = re.compile(r"^\d+\. Create `([^`]+)` holding a file `\.gitignore`", re.MULTILINE)
_CREATE_CONFIG_STEP = re.compile(r"^\d+\. Create `([^`]+)`\.", re.MULTILINE)
_GIT_MV_STEP = re.compile(r"^\d+\. Run `(git -C [^`]+ mv [^`]+)`", re.MULTILINE)
_MERGE_STEP = re.compile(r"^\d+\. Both `([^`]+)` and `([^`]+)` hold Common", re.MULTILINE)
_CONFIG_MERGE_STEP = re.compile(
    r"^\d+\. Both `([^`]+)` and `([^`]+)` hold Booley Config", re.MULTILINE
)


def _booley_dir_files(booley_dir: Path) -> list[str]:
    return sorted(path.relative_to(booley_dir).as_posix() for path in booley_dir.rglob("*"))


def _only_layout_failure(result: doctor.DoctorRunResult) -> DiagnosticFinding:
    """The run's one finding: the ``project.layout`` FAIL Doctor stopped on."""
    assert [f.check_id for f in result.findings] == ["project.layout"]
    [finding] = result.findings
    assert finding.severity is Severity.FAIL and result.exit_code == 1
    return finding


def _assert_layout_steps(
    fix: str,
    booley_dir: Path,
    old: dict[str, str],
    moved: dict[str, str] | None = None,
    *,
    found: bool = False,
) -> None:
    """Steps: the Job and Git worktree steps (``found``, else none), one Delete per old
    Build path naming its build/ row, the ``common/`` steps before one Move per old
    Common path, rerun last.
    """
    lines = fix.splitlines()
    assert found == ("docker stop" in fix)
    assert found == ("git worktree" in fix)
    if found:
        assert "Job" in lines[0] and "git worktree" in lines[1]
    assert lines[-1].endswith("Rerun Doctor.")
    deleted = _LAYOUT_STEP.findall(fix)
    assert [Path(path) for path in deleted] == [booley_dir.resolve() / path for path in old]
    for path, destination in old.items():
        assert any(path.rstrip("/") in line and destination in line for line in lines)
    moves = sorted((Path(source), Path(target)) for source, target in _MOVE_STEP.findall(fix))
    resolved = booley_dir.resolve()
    expected = sorted((resolved / path, resolved / new) for path, new in (moved or {}).items())
    assert moves == expected
    if moved:
        first_move = next(n for n, line in enumerate(lines) if _MOVE_STEP.match(line))
        assert not found or first_move > 1
        assert [Path(path) for path in _CREATE_STEP.findall(fix)] == [resolved / "common"]


def test_doctor_reports_old_layout_steps_and_stops(tmp_path, monkeypatch, capsys):
    """An old layout: Doctor reports one project.layout FAIL with steps; every other entry refuses."""
    from booley.flows.lint.flow import LintFlow
    from booley.harness import booley as cli
    from booley.harness import init_cmd

    root = tmp_path / "project"
    root.mkdir()
    booley_dir = write_project(root)
    patch_doctor_environment(monkeypatch, root, booley_dir)
    (booley_dir / ".runtime" / "sim-runs").mkdir(parents=True)
    (booley_dir / ".runtime" / "sim-runs" / "x").write_bytes(b"run\n")
    (booley_dir / "flow-reports").mkdir()
    (booley_dir / "runtime" / "doctor" / "core-resolve").mkdir(parents=True)
    for folder in ("measurements/m", "worktrees"):
        (booley_dir / folder).mkdir(parents=True)
    old = {
        "runtime/doctor/core-resolve/": "build/core-resolve/",
        "flow-reports/": "build/flow-reports/",
        ".runtime/sim-runs/": "build/sim-runs/",
    }
    moved = {
        "measurements/": "common/measurements/",
        "worktrees/": "common/worktrees/",
        "runtime/doctor/": "common/runtime/doctor/",
    }
    before = _booley_dir_files(booley_dir)

    finding = _only_layout_failure(run_doctor(root))
    assert str(booley_dir.resolve()) in finding.message and "old" in finding.message
    _assert_layout_steps(finding.fix, booley_dir, old, moved)
    assert _booley_dir_files(booley_dir) == before and not (booley_dir / "build").exists()
    assert not (booley_dir / "common").exists()

    def run_cli(*argv: str) -> tuple[int, str, str]:
        monkeypatch.chdir(root)
        monkeypatch.setattr(sys, "argv", ["booley", *argv])
        capsys.readouterr()
        code = cli.main()
        captured = capsys.readouterr()
        return code, captured.out, captured.err

    code, out, err = run_cli("doctor")
    assert code == 1 and "project.layout" in out and "ERROR:" not in out + err

    place(monkeypatch, RuntimeLocation.HOST)
    capsys.readouterr()
    assert host_doctor_cmd.run_host_doctor(argparse.Namespace(), root) == 1
    assert "project.layout" in capsys.readouterr().out
    code, _out, err = run_cli("flow", "lint")
    assert code == 2 and "booley doctor" in err and ".runtime/sim-runs/" in err
    assert init_cmd.run_init(argparse.Namespace(check_only=True), root) == 2
    monkeypatch.setenv("BOOLEY_CONTAINER", "1")
    result = LintFlow().execute(
        LintFlow.request_type(target="lint_dut", work_dir=root, report_dir=tmp_path / "reports")
    )
    assert result.exit_code != 0 and "booley doctor" in result.outcome.report_text
    assert _booley_dir_files(booley_dir) == before


def _follow_layout_steps(fix: str, root: Path) -> None:
    """Do what each claim, Git, Delete, Create, Move and merge step says."""
    for claim in re.findall(r"Then delete ((?:`[^`]+`(?:, )?)+),", fix):
        for path in re.findall(r"`([^`]+)`", claim):
            Path(path).unlink()
    for command in re.findall(r"`git (worktree (?:unlock|remove|repair) [^`]+)`", fix):
        run_bounded_child(["git", *shlex.split(command)], cwd=root, check=True)
    for path in _LAYOUT_STEP.findall(fix):
        shutil.rmtree(path)
    for folder in _CREATE_STEP.findall(fix):
        Path(folder).mkdir(exist_ok=True)
        (Path(folder) / ".gitignore").write_bytes(b"*\n")
    for folder in _CREATE_CONFIG_STEP.findall(fix):
        Path(folder).mkdir(parents=True, exist_ok=True)
    for command in _GIT_MV_STEP.findall(fix):
        run_bounded_child(shlex.split(command), cwd=root.parent, check=True)
    for source, target in _MOVE_STEP.findall(fix):
        Path(target).parent.mkdir(parents=True, exist_ok=True)
        Path(source).rename(target)
    for source, target in _MERGE_STEP.findall(fix):
        shutil.copytree(source, target, dirs_exist_ok=True)
        shutil.rmtree(source)
    for source, target in _CONFIG_MERGE_STEP.findall(fix):
        src_path, dst_path = Path(source), Path(target)
        if src_path.is_dir():
            shutil.copytree(src_path, dst_path, dirs_exist_ok=True)
            shutil.rmtree(src_path)
        else:
            src_path.unlink()


@pytest.fixture
def owners():
    """Start Job owner processes on demand; every one is killed when the test ends."""
    started: list[subprocess.Popen[bytes]] = []

    def start() -> subprocess.Popen[bytes]:
        code = f"import time; time.sleep({hang_guard_s()})"
        started.append(subprocess.Popen([sys.executable, "-c", code]))
        return started[-1]

    yield start
    _kill(*started)


def _write_claim(
    slots: Path, owner: subprocess.Popen[bytes], run_id: str = "", *, state: str = "h", scope=None
) -> None:
    """Write a Job admission claim as Booley 0.5.1 named and filled it, owned by *owner*."""
    identity = capture_process_identity(owner.pid)
    assert identity is not None
    job = JobLabel(run_id, "sim", "top", work_item=state == "w").to_payload() if run_id else None
    payload = {
        "owner_identity": identity.to_payload()
        | {"identity_scope": scope or identity.identity_scope},
        "job": job,
    }
    slots.mkdir(parents=True, exist_ok=True)
    name = (
        f"{state}-p0-s{len(list(slots.iterdir())):010d}-{owner.pid:010d}-{uuid.uuid4().int}.json"
    )
    (slots / name).write_bytes(json.dumps(payload).encode())


def _layout_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *worktrees: str, folder: str = "project"
) -> Path:
    """A committed Git Project with a worktree registered at each of ``.booley/<worktrees>``."""
    isolate_git(tmp_path, monkeypatch)
    root = tmp_path / folder
    init_repo(root)
    write_project(root)
    commit_all(root)
    for name in worktrees:
        path = root / ".booley" / name
        argv = ["git", "worktree", "add", "-q", "--detach", "--lock", str(path)]
        run_bounded_child(argv, cwd=root, check=True)
    return root


def _kill(*owners: subprocess.Popen[bytes]) -> None:
    for owner in owners:
        owner.kill()
        owner.wait()


def _seed_old_state(tmp_path: Path, root: Path, layout: str) -> tuple[MeasurementKey, Path]:
    """Write Measurement Runs and a Review Run at the old paths; return the key and Review Run."""
    from booley.review.review_run import SCHEMA_VERSION
    from tests.measurement.test_run_store import make_run
    from tests.project_runtime_git_support import git

    booley_dir = root / ".booley"
    keyed = resolve_measurement_key(root, git(root, "rev-parse", "HEAD").strip())
    (tmp_path / "seed").mkdir()
    seed = MeasurementStore(tmp_path / "seed")
    for number, run_id in enumerate(("r1", "r2")):
        seed.write(make_run(keyed, run_id, minute=number), [])
    stored = tmp_path / "seed" / "common" / "measurements" / keyed.key.project_tree
    # Half-moved: r2 sits in common/ beside the old folder's r1, so Doctor asks for a merge.
    for run_id, folder in (("r1", "measurements"), ("r2", "common/measurements")):
        if run_id == "r1" or layout == "half-moved":
            (booley_dir / folder / stored.name).mkdir(parents=True)
            shutil.copy(stored / f"{run_id}.json", booley_dir / folder / stored.name)
    review = Path("reviews", "abc", "run-1.json")
    (booley_dir / review).parent.mkdir(parents=True)
    (booley_dir / review).write_bytes(json.dumps({"schema_version": SCHEMA_VERSION}).encode())
    return keyed.key, review


def _seed_old_config_state(root: Path, booley_dir: Path, layout: str) -> None:
    """Seed tracked and untracked old-layout Booley Config paths for *layout*."""
    if layout == "old":
        run_bounded_child(
            ["git", "mv", ".booley/config/booley.toml", ".booley/booley.toml"],
            cwd=root,
            check=True,
        )
        (booley_dir / "config").rmdir()
        (booley_dir / "hooks").mkdir()
        (booley_dir / "hooks" / "post-setup.sh").write_bytes(b"#!/bin/sh\n")
        commit_all(root)
    else:
        (booley_dir / "tests.toml").write_bytes(b"# tracked old config\n")
        commit_all(root)
        (booley_dir / "booley.toml").write_bytes(b"# colliding old config\n")
    (booley_dir / "metrics.toml").write_bytes(b"# untracked old config\n")


def _assert_config_migration_steps(fix: str, booley_dir: Path, layout: str) -> None:
    """Assert Doctor's Booley Config move, merge, and advisory steps."""
    git_mvs = _GIT_MV_STEP.findall(fix)
    resolved = booley_dir.resolve()
    if layout == "old":
        assert _CREATE_CONFIG_STEP.findall(fix) == [str(resolved / "config")]
        assert len(git_mvs) == 2
        assert any("booley.toml" in cmd for cmd in git_mvs)
        assert any("hooks" in cmd for cmd in git_mvs)
        assert _CONFIG_MERGE_STEP.findall(fix) == []
    else:
        assert len(git_mvs) == 1 and "tests.toml" in git_mvs[0]
        assert _CONFIG_MERGE_STEP.findall(fix) == [
            (str(resolved / "booley.toml"), str(resolved / "config/booley.toml"))
        ]
    assert "BOOLEY_PROJECT_ROOT" in fix and ".core" in fix


@pytest.mark.parametrize("layout", ["old", "half-moved"])
def test_following_layout_steps_makes_doctor_pass(tmp_path, monkeypatch, owners, layout):
    """An old or half-moved layout names its Job and worktree; following the steps passes Doctor.

    Common Booley State is moved or merged, never lost: its Measurement and Review Runs still load.
    """
    from booley.core.booley_dir import create_build_folder
    from booley.review.review_run import load_review_runs

    root = _layout_project(tmp_path, monkeypatch, "worktrees/w1")
    booley_dir = root / ".booley"
    _seed_old_config_state(root, booley_dir, layout)
    key, review = _seed_old_state(tmp_path, root, layout)  # before Git is faked
    patch_doctor_environment(monkeypatch, root, booley_dir, real_worktrees=True)
    (booley_dir / ".runtime" / "flow-reports").mkdir(parents=True)
    (booley_dir / "tmp" / "setup").mkdir(parents=True)
    old = {".runtime/flow-reports/": "build/flow-reports/", "tmp/setup/": "build/setup/"}
    moved = {
        "reviews/": "common/reviews/",
        "worktrees/": "common/worktrees/",
        "metrics.toml": "config/metrics.toml",
    }
    live, dead = owners(), owners()
    slots = Path("runtime", "jobs", "slots", "memory")
    if layout == "old":
        _write_claim(booley_dir / slots, live, "sim-1")
        moved |= {"measurements/": "common/measurements/", "runtime/jobs/": "common/runtime/jobs/"}
    else:
        create_build_folder(booley_dir)
        _write_claim(booley_dir / slots, dead, "sim-2")
        _write_claim(booley_dir / "common" / slots, live, "sim-1")
    _kill(dead)

    finding = _only_layout_failure(run_doctor(root))
    assert ("half-moved" in finding.message) == (layout == "half-moved")
    _assert_layout_steps(finding.fix, booley_dir, old, moved, found=True)
    _assert_config_migration_steps(finding.fix, booley_dir, layout)
    merged = sorted(
        Path(source).relative_to(booley_dir.resolve())
        for source, _new in _MERGE_STEP.findall(finding.fix)
    )
    assert merged == (
        [Path("measurements"), Path("runtime/jobs")] if layout == "half-moved" else []
    )
    assert "sim-1 (sim, top)" in finding.fix and "sim-2" not in finding.fix

    _kill(live)
    _follow_layout_steps(finding.fix, root)
    _assert_staged_config_renames(root, layout)
    result = run_doctor(root)
    assert (
        result.exit_code == 0 and [f for f in result.findings if f.severity is Severity.FAIL] == []
    )
    common = booley_dir / "common"
    assert (common / ".gitignore").read_bytes() == b"*\n" and (
        booley_dir / "config" / "metrics.toml"
    ).is_file()
    runs = MeasurementStore(booley_dir).history(key)
    assert [run.run_id for run in runs] == (["r1", "r2"] if layout == "half-moved" else ["r1"])
    [(stored, _document)] = load_review_runs(booley_dir, "abc")
    assert stored == common / review


def _assert_staged_config_renames(root: Path, layout: str) -> None:
    """Assert `git mv` left Booley Config renames staged without committing."""
    porcelain = run_bounded_child(["git", "status", "--porcelain"], cwd=root, check=True).stdout
    expected_renames = (
        [
            "R  .booley/booley.toml -> .booley/config/booley.toml",
            "R  .booley/hooks/post-setup.sh -> .booley/config/hooks/post-setup.sh",
        ]
        if layout == "old"
        else ["R  .booley/tests.toml -> .booley/config/tests.toml"]
    )
    assert all(rename in porcelain for rename in expected_renames)


@pytest.mark.parametrize("taken", ["populated", "empty", "link"])
def test_layout_steps_never_move_common_state_over_state_already_there(
    tmp_path, monkeypatch, taken
):
    """An old Common path whose place in common/ is taken gets one merge step, never a move."""
    booley_dir = write_project(tmp_path)
    patch_doctor_environment(monkeypatch, tmp_path, booley_dir)
    (booley_dir / "measurements" / "a").mkdir(parents=True)
    new = booley_dir / "common" / "measurements"
    if taken == "link":
        new.parent.mkdir()
        symlink_or_skip(new, tmp_path / "elsewhere", target_is_directory=True)
    else:
        new.mkdir(parents=True)
        if taken == "populated":
            (new / "b").mkdir()
    (booley_dir / "reviews").mkdir()
    # Half-moved Booley Config collision: old metrics.toml beside config/metrics.toml.
    (booley_dir / "metrics.toml").write_bytes(b"# old\n")
    (booley_dir / "config" / "metrics.toml").write_bytes(b"# new\n")
    before = _booley_dir_files(booley_dir)

    finding = _only_layout_failure(run_doctor(tmp_path))

    resolved = booley_dir.resolve()
    assert [(Path(old), Path(new)) for old, new in _MERGE_STEP.findall(finding.fix)] == [
        (resolved / "measurements", resolved / "common" / "measurements")
    ]
    assert [(Path(old), Path(new)) for old, new in _CONFIG_MERGE_STEP.findall(finding.fix)] == [
        (resolved / "metrics.toml", resolved / "config" / "metrics.toml")
    ]
    moves = [Path(source) for source, _target in _MOVE_STEP.findall(finding.fix)]
    assert moves == [resolved / "reviews"]
    assert "git mv" not in finding.fix
    assert "git worktree" not in finding.fix
    assert _booley_dir_files(booley_dir) == before


@pytest.mark.parametrize("kind", ["common", "config"])
def test_layout_steps_never_delete_state_reached_through_a_link(tmp_path, monkeypatch, kind):
    """A new path linking back to the old one is the same state: no step deletes it."""
    booley_dir = write_project(tmp_path)
    patch_doctor_environment(monkeypatch, tmp_path, booley_dir)
    if kind == "common":
        (booley_dir / "measurements" / "a").mkdir(parents=True)
        symlink_or_skip(booley_dir / "common", booley_dir, target_is_directory=True)
    else:
        shutil.rmtree(booley_dir / "config")
        (booley_dir / "metrics.toml").write_bytes(b"# keep\n")
        symlink_or_skip(booley_dir / "config", booley_dir, target_is_directory=True)

    finding = _only_layout_failure(run_doctor(tmp_path))

    assert not _MERGE_STEP.findall(finding.fix)
    assert not _CONFIG_MERGE_STEP.findall(finding.fix)
    assert "delete nothing" in finding.fix
    assert "deleting" in finding.fix
    if kind == "common":
        assert (booley_dir / "measurements" / "a").is_dir()
    else:
        assert (booley_dir / "metrics.toml").is_file()


def _layout_finding(root: Path) -> DiagnosticFinding | None:
    result = doctor_shared.old_layout_failure(
        root, doctor_shared.DoctorProfile(), verbose=False, concise=False
    )
    return None if result is None else _only_layout_failure(result)


def test_doctor_linked_worktree_pre_move_branch_advises_rebase(tmp_path, monkeypatch):
    """Doctor advises rebase (no git mv) on a pre-move linked worktree, and normal steps otherwise."""
    from tests.booley_checkouts_support import main_project, snapshot

    isolate_git(tmp_path, monkeypatch)
    main = main_project(tmp_path)
    worktree = snapshot(main)
    wt_booley = worktree / ".booley"

    # Pre-move linked worktree: old .booley/booley.toml, no config/booley.toml.
    shutil.rmtree(wt_booley / "config")
    (wt_booley / "booley.toml").write_bytes(b"")
    finding = _layout_finding(worktree)
    assert finding is not None
    assert "rebase" in finding.fix.lower()
    assert "git mv" not in finding.fix

    # Post-move linked worktree with old Build state: Build-deletion step, no rebase.
    (wt_booley / "booley.toml").unlink()
    (wt_booley / "config").mkdir()
    (wt_booley / "config" / "booley.toml").write_bytes(b"")
    (wt_booley / "flow-reports").mkdir()
    build_finding = _layout_finding(worktree)
    assert build_finding is not None
    assert "rebase" not in build_finding.fix.lower()
    assert [Path(p) for p in _LAYOUT_STEP.findall(build_finding.fix)] == [
        wt_booley.resolve() / "flow-reports"
    ]

    # Migrated linked worktree with current config plus an untracked old config file: move step.
    shutil.rmtree(wt_booley / "flow-reports")
    (wt_booley / "metrics.toml").write_bytes(b"# leftover\n")
    leftover_finding = _layout_finding(worktree)
    assert leftover_finding is not None
    assert "rebase" not in leftover_finding.fix.lower()
    assert [(Path(s), Path(d)) for s, d in _MOVE_STEP.findall(leftover_finding.fix)] == [
        (wt_booley.resolve() / "metrics.toml", wt_booley.resolve() / "config" / "metrics.toml")
    ]


def _place_on_host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Run Doctor on the host with a fake Docker and the real Git; return the fake Docker."""
    place(monkeypatch, RuntimeLocation.HOST)
    git_folder = str(Path(cast("str", shutil.which("git"))).parent)
    docker = install_fake_docker(tmp_path / "docker", monkeypatch, {}, images={})
    monkeypatch.setenv("PATH", os.pathsep.join([os.environ["PATH"], git_folder]))
    return docker


@pytest.mark.parametrize("where", ["sandbox", "host-running", "host-stopped"])
def test_layout_failure_names_each_running_job_and_moving_worktree(
    tmp_path, monkeypatch, capsys, owners, where
):
    """The steps name each Job that may run and each registered worktree under a moving path."""
    root = _layout_project(tmp_path, monkeypatch, "worktrees/kept", "worktrees/gone")
    booley_dir = root / ".booley"
    outside = ["git", "worktree", "add", "-q", "--detach", str(tmp_path / "outside")]
    run_bounded_child(outside, cwd=root, check=True)
    shutil.rmtree(booley_dir / "worktrees" / "gone")
    slots = booley_dir / "runtime" / "jobs" / "slots" / "memory"
    live, bare, earlier = owners(), owners(), owners()
    _write_claim(slots, live, "sim-1")
    _write_claim(slots, live, "sim-1", state="w")
    _write_claim(slots, bare)
    _write_claim(slots, earlier, "sim-9", scope="pid:[1]")
    (slots / f".h-p0-s0000000009-{live.pid:010d}-1.json.2.tmp").write_bytes(b"{}")
    name = ""
    if where == "sandbox":
        place(monkeypatch, RuntimeLocation.ISSUED_SANDBOX)
        fix = _layout_finding(root).fix
    else:
        docker = _place_on_host(tmp_path, monkeypatch)
        if where == "host-running":
            name = docker.add_headless_session(root)
        capsys.readouterr()
        assert host_doctor_cmd.run_host_doctor(argparse.Namespace(), root) == 1
        fix = capsys.readouterr().out
    for folder in ("kept", "gone"):
        path = booley_dir.resolve() / "worktrees" / folder
        assert f"`git worktree unlock {path}`" in fix and f"`git worktree remove {path}`" in fix
    assert "outside" not in fix and "git worktree prune" not in fix
    named = where != "host-stopped"
    assert fix.count("sim-1 (sim, top)") == named
    assert (f"pid {bare.pid}" in fix, f"pid {earlier.pid}" in fix) == (named, False)
    assert ("sim-9" in fix) == (where == "host-running")
    assert ("docker stop" in fix) == named
    assert not name or f"`docker stop {name}`" in fix


def test_host_doctor_after_the_move_has_leftover_claims_deleted_while_a_sandbox_runs(
    tmp_path, monkeypatch, owners
):
    """A stopped Sandbox leaves its claims; the host cannot tell, so the steps delete them."""
    root = _layout_project(tmp_path, monkeypatch)
    common = root / ".booley" / "common"
    slots = common / "runtime" / "jobs" / "slots" / "memory"
    common.mkdir()
    (common / ".gitignore").write_bytes(b"*\n")
    gone = owners()
    _write_claim(slots, gone, "sim-1")
    _kill(gone)
    _place_on_host(tmp_path, monkeypatch).add_headless_session(root)

    finding = _layout_finding(root)

    assert finding is not None and "Then delete `" in finding.fix
    _follow_layout_steps(finding.fix, root)
    assert not list(slots.glob("*.json")) and _layout_finding(root) is None


def test_layout_steps_say_why_docker_or_git_could_not_be_asked(tmp_path, monkeypatch, owners):
    """With Docker or Git unusable the claims count and the steps still name the commands."""
    root = _layout_project(tmp_path, monkeypatch)
    booley_dir = root / ".booley"
    (booley_dir / "measurements").mkdir()
    (booley_dir / "metrics.toml").write_bytes(b"# old\n")
    holder = owners()
    _write_claim(booley_dir / "runtime" / "jobs" / "slots" / "memory", holder, "sim-1")
    place(monkeypatch, RuntimeLocation.HOST)
    docker_cli_absent(monkeypatch)
    monkeypatch.setenv("PATH", "")

    fix = _layout_finding(root).fix

    assert (
        "could not ask Docker which Sandbox runs them" in fix
        and "`docker stop <container>`" in fix
    )
    assert "sim-1 (sim, top)" in fix
    assert "could not list the Git worktrees" in fix and "`git worktree remove <path>`" in fix
    assert "if tracked, or move it without overwriting existing files if untracked" in fix


def test_config_layout_steps_handle_monorepo_and_relative_symlinks(tmp_path, monkeypatch):
    """Tracked config in a Git subdirectory gets `git -C ... mv`; relative symlinks get retarget advice."""
    isolate_git(tmp_path, monkeypatch)
    repo = tmp_path / "monorepo"
    init_repo(repo)
    sub = repo / "designs" / "ip"
    booley_dir = sub / ".booley"
    booley_dir.mkdir(parents=True)
    (booley_dir / "booley.toml").write_bytes(b"[project]\n")
    (sub / "policy").mkdir()
    (sub / "policy" / "reviews.toml").write_bytes(b"# shared\n")
    symlink_or_skip(booley_dir / "reviews.toml", Path("../policy/reviews.toml"))
    commit_all(repo)

    finding = _layout_finding(sub)

    assert finding is not None
    assert len(_GIT_MV_STEP.findall(finding.fix)) == 2
    assert "Retarget relative symlink(s)" in finding.fix
    assert str(booley_dir.resolve() / "reviews.toml") in finding.fix


def test_a_worktree_folder_reached_through_a_link_is_not_moved_with_the_link(
    tmp_path, monkeypatch
):
    """A registration at the link's real path stays valid when the link moves: none is named."""
    root = _layout_project(tmp_path, monkeypatch)
    outside = tmp_path / "elsewhere"
    run_bounded_child(
        ["git", "worktree", "add", "-q", "--detach", str(outside / "linked-wt")],
        cwd=root,
        check=True,
    )
    symlink_or_skip(root / ".booley" / "worktrees", outside, target_is_directory=True)

    fix = _layout_finding(root).fix

    assert "linked-wt" not in fix and "elsewhere" not in fix and "git worktree" not in fix


def test_worktree_commands_quote_a_path_with_a_space(tmp_path, monkeypatch):
    """The printed Git commands work for a Project in a folder whose name holds a space."""
    root = _layout_project(tmp_path, monkeypatch, "worktrees/w1", folder="my project")

    fix = _layout_finding(root).fix

    assert "git worktree unlock '" in fix and "my project" in fix
    _follow_layout_steps(fix, root)
    assert _layout_finding(root) is None


@pytest.mark.parametrize("case", ["moved-worktree", "deleted-worktree", "moved-job"])
def test_doctor_fails_after_the_move_while_a_job_or_old_worktree_remains(
    tmp_path, monkeypatch, owners, case
):
    """A current layout still fails, as one project.layout FAIL, until each is dealt with."""
    root = _layout_project(
        tmp_path, monkeypatch, *(["worktrees/w1"] if "worktree" in case else [])
    )
    booley_dir, common, job = root / ".booley", root / ".booley" / "common", owners()
    place(monkeypatch, RuntimeLocation.ISSUED_SANDBOX)
    common.mkdir()
    (common / ".gitignore").write_bytes(b"*\n")
    old, new = (folder.resolve() / "worktrees" / "w1" for folder in (booley_dir, common))
    if case == "moved-worktree":
        new.parent.mkdir()
        old.rename(new)
    if case == "deleted-worktree":
        shutil.rmtree(old)
    if "worktree" in case:
        old.parent.rmdir()
    else:
        _write_claim(common / "runtime" / "jobs" / "slots" / "memory", job, "sim-1")

    finding = _layout_finding(root)

    assert finding is not None
    expected = {
        "moved-worktree": f"`git worktree repair {new}`",
        "deleted-worktree": f"`git worktree unlock {old}`, then `git worktree remove {old}`",
        "moved-job": "sim-1 (sim, top)",
    }
    assert expected[case] in finding.fix
    _follow_layout_steps(finding.fix, root)
    _kill(job)
    assert _layout_finding(root) is None


@pytest.mark.parametrize("case", ["home-from-subdir", "worktree-and-main", "selected-worktree"])
def test_doctor_reports_every_old_directory_the_refusal_reaches(tmp_path, monkeypatch, case):
    """Doctor finds every old directory the refusal reaches and reports them in one FAIL."""
    selection = None
    if case == "home-from-subdir":
        home = tmp_path / "user"
        home.mkdir()
        booley_dir = write_project(home)
        (home / "src").mkdir()
        monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
        patch_doctor_environment(monkeypatch, home, booley_dir)
        start, olds = home / "src", {booley_dir: [".runtime/sim-runs/"]}
    else:
        isolate_git(tmp_path, monkeypatch)
        main = tmp_path / "main"
        init_repo(main)
        main_dir = write_project(main)
        (main / ".gitignore").write_bytes(b".booley/\n")
        commit_all(main)
        start = tmp_path / "wt"
        run_bounded_child(
            ["git", "-C", str(main), "worktree", "add", "-q", "--detach", str(start)], check=True
        )
        shutil.copytree(main_dir, start / ".booley")
        patch_doctor_environment(monkeypatch, start, start / ".booley")
        olds = {start / ".booley": ["flow-reports/"], main_dir: [".runtime/sim-runs/"]}
        if case == "selected-worktree":
            # Doctor runs outside the Project with the worktree selected; only main is old.
            selection, olds = start / ".booley", {main_dir: [".runtime/sim-runs/"]}
            start = tmp_path / "elsewhere"
            start.mkdir()
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    if selection is not None:
        monkeypatch.setenv("BOOLEY_DIR", str(selection))
    for directory, paths in olds.items():
        for path in paths:
            (directory / path).mkdir(parents=True)

    finding = _only_layout_failure(run_doctor(start))

    deleted = [Path(path) for path in _LAYOUT_STEP.findall(finding.fix)]
    for directory, paths in olds.items():
        assert str(directory.resolve()) in finding.message
        assert all(directory.resolve() / path in deleted for path in paths)
    assert len(deleted) == sum(len(paths) for paths in olds.values())


def _seed_waiver_migration_case(tmp_path: Path, root: Path, case: str) -> str:
    """Seed a project for *case* and return its configured waiver directory."""
    from tests.flows.sim.test_coverage_record import _POINT_ID

    booley_dir = root / ".booley"
    dirs = {
        "config-prefixed": "config/waivers",
        "config-bare": "config",
        "reserved-subdir": "logs/waivers",
    }
    directory = dirs.get(case, "coverage/waivers")
    waiver_cfg = (
        f'[coverage.waivers]\nanchor = "project_data_repository"\ndirectory = "{directory}"\n'
    ).encode()
    waiver_body = (
        'schema = "booley.coverage-waivers/v2"\n\n[[waiver]]\n'
        f'point_id = "{_POINT_ID}"\nreason = "excluded"\n'
        f'justification = "Reviewed."\nsource_lines_sha256 = "sha256:{"0" * 64}"\n'
    ).encode()
    if case in ("old", "reserved-subdir"):
        run_bounded_child(
            ["git", "mv", ".booley/config/booley.toml", ".booley/booley.toml"],
            cwd=root,
            check=True,
        )
        (booley_dir / "config").rmdir()
        (booley_dir / "booley.toml").write_bytes(waiver_cfg)
    else:
        (booley_dir / "config" / "booley.toml").write_bytes(waiver_cfg)
    waiver_dir = booley_dir / directory
    if case != "reserved-subdir":
        waiver_dir.mkdir(parents=True, exist_ok=True)
        (waiver_dir / "rtl.sv.toml").write_bytes(waiver_body)
    commit_all(root)
    if case == "reserved-subdir":
        waiver_dir.mkdir(parents=True, exist_ok=True)
        (waiver_dir / "rtl.sv.toml").write_bytes(waiver_body)
        (booley_dir / "logs" / "run.log").write_bytes(b"log\n")
    if case == "collision":
        (booley_dir / "config" / directory).mkdir(parents=True)
        (booley_dir / "config" / directory / "other.sv.toml").write_bytes(waiver_body)
    elif case == "symlink-ancestor":
        outside = tmp_path / "outside"
        outside.mkdir()
        symlink_or_skip(booley_dir / "config" / "coverage", outside, target_is_directory=True)
    elif case == "file-ancestor":
        (booley_dir / "config" / "coverage").write_bytes(b"not a dir\n")
    return directory


@pytest.mark.parametrize(
    "case",
    [
        "old",
        "half-moved",
        "collision",
        "symlink-ancestor",
        "file-ancestor",
        "config-prefixed",
        "config-bare",
        "reserved-subdir",
    ],
)
def test_doctor_config_migration_relocates_configured_waiver_directory(
    tmp_path, monkeypatch, case
):
    """Doctor relocates or flags configured project_data_repository waiver directories."""
    from booley.flows.sim.coverage_flow_context import coverage_project_context
    from booley.flows.sim.coverage_waivers import CoverageRepositoryRoots, load_approved_waiver_set

    root = _layout_project(tmp_path, monkeypatch)
    booley_dir = root / ".booley"
    directory = _seed_waiver_migration_case(tmp_path, root, case)
    patch_doctor_environment(monkeypatch, root, booley_dir, real_worktrees=True)

    finding = _only_layout_failure(run_doctor(root))
    if case in ("symlink-ancestor", "file-ancestor"):
        expected = "symlink" if case == "symlink-ancestor" else "is not a directory"
        assert expected in finding.fix.lower()
        assert not _GIT_MV_STEP.findall(finding.fix) and not _MOVE_STEP.findall(finding.fix)
        return
    if case in ("config-prefixed", "config-bare"):
        assert (
            "do not move `config/` wholesale" in finding.fix
            if case == "config-bare"
            else ("config/waivers" in finding.fix and "waivers" in finding.fix)
        )
        assert not _GIT_MV_STEP.findall(finding.fix) and not _MOVE_STEP.findall(finding.fix)
        if case == "config-bare":
            return
        (booley_dir / "config" / "booley.toml").write_bytes(
            b'[coverage.waivers]\nanchor = "project_data_repository"\ndirectory = "waivers"\n'
        )
    else:
        if case in ("old", "half-moved"):
            assert any("coverage" in cmd for cmd in _GIT_MV_STEP.findall(finding.fix))
        elif case == "reserved-subdir":
            assert any("logs/waivers" in src for src, _dst in _MOVE_STEP.findall(finding.fix))
        else:
            assert any("coverage" in src for src, _dst in _CONFIG_MERGE_STEP.findall(finding.fix))
        _follow_layout_steps(finding.fix, root)
        assert (booley_dir / "config" / directory / "rtl.sv.toml").is_file()
        if case == "reserved-subdir":
            assert (booley_dir / "common" / "logs" / "run.log").is_file()

    assert run_doctor(root).exit_code == 0
    ctx = coverage_project_context(root)
    waivers = load_approved_waiver_set(
        ctx.waiver_config, CoverageRepositoryRoots(root, ctx.project_data_repository), ()
    )
    assert waivers.advisories == () and len(waivers.entries) >= 1


@pytest.mark.parametrize("layout", ["old", "half-moved", "collision"])
def test_doctor_config_migration_names_escaping_core_files(tmp_path, monkeypatch, layout):
    """Doctor names every .core file with a relative fileset path escaping config/cores/."""
    root = _layout_project(tmp_path, monkeypatch)
    booley_dir = root / ".booley"
    escaping_str = (
        b"CAPI=2:\nname: acme:demo:esc_str:1\nfilesets:\n  rtl:\n    files: ['../rtl/top.sv']\n"
    )
    escaping_map = (
        b"CAPI=2:\nname: acme:demo:esc_map:1\nfilesets:\n  rtl:\n    files_append:\n"
        b"      - 'tool_verilator ? (../../rtl/pkg.sv)': {file_type: systemVerilogSource}\n"
    )
    escaping_inc = (
        b"CAPI=2:\nname: acme:demo:esc_inc:1\nfilesets:\n  rtl:\n    files:\n"
        b"      - local.svh: {is_include_file: true, include_path: '../../rtl/include'}\n"
    )
    safe_core = (
        b"CAPI=2:\nname: acme:demo:safe:1\nfilesets:\n  rtl:\n    files:\n"
        b"      - local.sv\n      - '../shared/pkg.sv'\n"
        b"      - /abs/file.sv\n      - https://example.com/a.sv\n"
    )
    malformed = b"CAPI=2:\nfilesets: [not, a, mapping]\n"
    bad_expr = (
        b"CAPI=2:\nname: acme:demo:bad_expr:1\nfilesets:\n  rtl:\n"
        b"    files: ['flag ? (../rtl/top.sv']\n"
    )
    unreadable = b"CAPI=2:\nfilesets: [unterminated\n"

    roots_to_seed: list[Path] = []
    if layout == "old":
        run_bounded_child(
            ["git", "mv", ".booley/config/booley.toml", ".booley/booley.toml"],
            cwd=root,
            check=True,
        )
        (booley_dir / "config").rmdir()
        roots_to_seed.append(booley_dir / "cores")
    elif layout == "half-moved":
        (booley_dir / "metrics.toml").write_bytes(b"# old config\n")
        roots_to_seed.append(booley_dir / "config" / "cores")
    else:
        roots_to_seed.extend([booley_dir / "cores", booley_dir / "config" / "cores"])

    seeded: dict[Path, bytes] = {}
    for cores_dir in roots_to_seed:
        for rel, body in (
            ("esc_str.core", escaping_str),
            ("sub/esc_map.core", escaping_map),
            ("esc_inc.core", escaping_inc),
            ("sub/safe.core", safe_core),
            ("bad.core", malformed),
            ("bad_expr.core", bad_expr),
            ("unreadable.core", unreadable),
        ):
            path = cores_dir / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(body)
            seeded[path] = body
    commit_all(root)
    patch_doctor_environment(monkeypatch, root, booley_dir, real_worktrees=True)

    finding = _only_layout_failure(run_doctor(root))
    for cores_dir in roots_to_seed:
        resolved = cores_dir.resolve()
        for name in (
            "esc_str.core",
            "sub/esc_map.core",
            "esc_inc.core",
            "bad.core",
            "bad_expr.core",
            "unreadable.core",
        ):
            assert str(resolved / name) in finding.fix
        assert str(resolved / "sub" / "safe.core") not in finding.fix
    for path, body in seeded.items():
        assert path.read_bytes() == body
