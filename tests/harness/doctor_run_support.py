"""Whole-run helpers for the Doctor tests: a fixture Project, the run, and its findings.

``set_venue`` and ``runtime_setup`` place the run in the Sandbox, ``place_on_host`` places
`booley host doctor` on the host; ``script_flow`` answers a Flow's commands.
"""

from __future__ import annotations

import argparse
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest

from booley.audit.diagnostic_results import DiagnosticFinding, DiagnosticReport, Severity
from booley.config.sandbox import project_image_name
from booley.core.booley_layout import DOCTOR_TMP_DIR
from booley.harness import doctor, host_diagnostics
from booley.runtime import project_gitignore, runtime_context
from booley.runtime.runtime_context import RuntimeLocation
from booley.runtime.sandbox_spec import SandboxSpec
from tests.git_command_fake import REAL_RUN
from tests.harness.doctor_environment_support import (
    patch_doctor_environment,
    place_in_hand_written_sandbox,
)
from tests.sandbox_spec_support import write_hand_written_devcontainer
from tests.sandbox_venue_fake import place
from tests.session_issuance_support import store_issued_spec
from tests.subprocess_budget import run_bounded_child


def patch_host_doctor_environment(
    monkeypatch: pytest.MonkeyPatch, root: Path, booley_dir: Path, **kwargs
) -> list[list[str]]:
    """The healthy whole-run fixture on the host, where `booley host doctor` runs."""
    commands = patch_doctor_environment(monkeypatch, root, booley_dir, in_sandbox=False, **kwargs)
    place_on_host(monkeypatch)
    return commands


def place_on_host(monkeypatch: pytest.MonkeyPatch) -> None:
    """Move a whole-run fixture to the host, where `booley host doctor` runs, with Docker
    installed."""
    place(monkeypatch, RuntimeLocation.HOST)
    runtime = "doc" + "ker"
    monkeypatch.setattr(shutil, "which", lambda name: runtime if name == runtime else None)
    report = DiagnosticReport((DiagnosticFinding(Severity.PASS, "Host Bootstrap docker: ok"),))
    monkeypatch.setattr(
        host_diagnostics,
        "inspect_host",
        lambda _root, *, sandbox_root=None: host_diagnostics.HostDiagnosticResult(report, runtime),
    )


def run_doctor(
    root: Path,
    *,
    deep: bool = False,
    verbose: bool = False,
    concise: bool = False,
    skip_agent_checks: bool = False,
    record_clean: bool = False,
) -> doctor.DoctorRunResult:
    """Run the whole Doctor on a Project the host fixtures or `write_project` set up."""
    args = argparse.Namespace(
        verbose=verbose, deep=deep, concise=concise, skip_agent_checks=skip_agent_checks
    )
    return doctor.run_doctor_result(args, root, record_clean=record_clean)


def run_host_doctor(monkeypatch: pytest.MonkeyPatch, root: Path) -> SimpleNamespace:
    """Run `booley host doctor` on *root*; return its ``findings`` and ``exit_code``."""
    from booley.harness import doctor_shared, host_doctor_cmd

    reporters: list[doctor_shared.Reporter] = []
    create = doctor_shared.create_reporter

    def created(*args, **kwargs) -> doctor_shared.Reporter:
        reporters.append(create(*args, **kwargs))
        return reporters[-1]

    # The command returns only its exit code; its reporter holds the findings.
    monkeypatch.setattr(doctor_shared, "create_reporter", created)
    code = host_doctor_cmd.run_host_doctor(argparse.Namespace(), root)
    [reporter] = reporters
    return SimpleNamespace(findings=tuple(reporter.findings or ()), exit_code=code)


def findings(result: doctor.DoctorRunResult, check_id: str) -> list[DiagnosticFinding]:
    """The result's findings with *check_id*."""
    return [finding for finding in result.findings if finding.check_id == check_id]


def write_project(
    root: Path, *, sandbox_image: str | None = None, seed_interactive: bool = True
) -> Path:
    (root / "rtl").mkdir()
    (root / "tb").mkdir()
    booley_dir = root / ".booley"
    booley_dir.mkdir()
    # A set memory limit keeps the clean fixture free of the unset-memory WARN.
    sandbox_section = '[sandbox]\nmemory = "16g"\n'
    if sandbox_image:
        sandbox_section += f'image = "{sandbox_image}"\n'
    booley_toml = """
[project]
name = "unit"

[flows.sim]

[flows.lint]

[flows.synth]

{sandbox_section}
[agent]
auth = "subscription"
""".lstrip().replace("{sandbox_section}", sandbox_section)
    (booley_dir / "config").mkdir(parents=True, exist_ok=True)
    (booley_dir / "config" / "booley.toml").write_text(booley_toml, encoding="utf-8")
    (booley_dir / ".gitignore").write_text(project_gitignore.PROJECT_GITIGNORE, encoding="utf-8")
    # ADR 0039: a resolvable .core Target is mandatory — without one the core
    # audit hard-FAILs and every doctor E2E fixture here would go red.
    (root / "unit.core").write_text(
        "CAPI=2:\n"
        "name: ::unit:0\n"
        "filesets:\n"
        "  rtl:\n"
        "    files:\n"
        "      - rtl/dut.sv: {file_type: systemVerilogSource}\n"
        "  tb:\n"
        "    files:\n"
        "      - tb/tb.sv: {file_type: systemVerilogSource}\n"
        "    tags: [tb]\n"
        "targets:\n"
        "  sim_fast:\n"
        "    flow: sim\n"
        "    flow_options: {tool: verilator, booley: {doctor: [sim]}}\n"
        "    filesets: [rtl, tb]\n"
        "    toplevel: tb\n"
        "  lint_fast:\n"
        "    flow: lint\n"
        "    flow_options: {tool: verilator, booley: {doctor: [lint]}}\n"
        "    filesets: [rtl]\n"
        "    toplevel: dut\n"
        "  synth_fast:\n"
        "    flow: generic\n"
        "    flow_options: {tool: yosys, arch: xilinx, booley: {doctor: [synth]}}\n"
        "    filesets: [rtl]\n"
        "    toplevel: dut\n",
        encoding="utf-8",
    )
    (root / "rtl" / "dut.sv").write_text("module dut; endmodule\n", encoding="utf-8")
    (root / "tb" / "tb.sv").write_text(
        'module tb; initial $display("[SIM_RESULT] PASSED"); endmodule\n', encoding="utf-8"
    )
    if seed_interactive:
        seed_sandbox_files(root)
    return booley_dir


def seed_sandbox_files(root: Path) -> None:
    """Seed what a healthy interactive setup has: an issued Sandbox spec, the
    ``devcontainer.json`` a hand-written Sandbox ships, and the git info/exclude entries."""
    write_hand_written_devcontainer(
        root, {"image": project_image_name(root), "remoteEnv": {"BOOLEY_AGENT_APP": "none"}}
    )
    store_issued_spec(root, SandboxSpec(image=project_image_name(root)))
    info_dir = root / ".git" / "info"
    info_dir.mkdir(parents=True, exist_ok=True)
    (info_dir / "exclude").write_text("/.devcontainer\n", encoding="utf-8")


def hide_booley_dir(root: Path) -> None:
    """Keep ``.booley/`` out of the fixture repository for a test that commits everything."""
    with (root / ".git" / "info" / "exclude").open("a", encoding="utf-8") as stream:
        stream.write("/.booley\n")


def finding_messages(
    result: doctor.DoctorRunResult,
    severity: Severity | None = None,
    *,
    check_id: str | None = None,
) -> list[str]:
    """Messages of *result*'s findings, filtered by severity and check ID."""
    return [
        finding.message
        for finding in result.findings
        if (severity is None or finding.severity is severity)
        and (check_id is None or finding.check_id == check_id)
    ]


def script_flow(monkeypatch, flow, answer):
    """Answer each non-dry-run ``booley.flows.<flow>`` command with ``answer(argv, env)``.

    *answer* returns a ``CompletedProcess``, raises, or returns None to use the current fake.
    Returns the list of ``(argv, env)`` launches.
    """
    other_commands = doctor.subprocess.run
    launches: list[tuple[list[str], dict[str, str]]] = []

    def run(cmd, **kwargs):
        argv = [str(part) for part in cmd]
        if f"booley.flows.{flow}" in argv and "--dry-run" not in argv:
            env = dict(kwargs.get("env") or {})
            launches.append((argv, env))
            answered = answer(argv, env)
            if answered is not None:
                return answered
        return other_commands(cmd, **kwargs)

    monkeypatch.setattr(doctor.subprocess, "run", run)
    return launches


def doctor_report_dir(booley_dir: Path, argv: list[str]) -> Path:
    """Host folder of a launched Flow command's ``--report-dir`` (host or Sandbox spelling)."""
    value = argv[argv.index("--report-dir") + 1].replace("\\", "/")
    _head, marker, rel = value.partition(f"{DOCTOR_TMP_DIR.as_posix()}/")
    assert marker, value
    return booley_dir / DOCTOR_TMP_DIR / rel


def write_bad_overlay(booley_dir: Path) -> None:
    """Add the sim known-bad fixture that arms Doctor's sim self-tests."""
    overlay = booley_dir / "config" / "selftest" / "sim" / "bad-overlay" / "firmware.hex"
    overlay.parent.mkdir(parents=True)
    overlay.write_text("broken\n", encoding="utf-8")


def git_init(root: Path) -> None:
    run_bounded_child(["git", "init", "-q", str(root)], check=True)


def set_venue(monkeypatch: pytest.MonkeyPatch, sandbox=RuntimeLocation.ISSUED_SANDBOX) -> None:
    """Place the run in *sandbox*, as a plain terminal there."""
    if sandbox is RuntimeLocation.HAND_WRITTEN_SANDBOX:
        place_in_hand_written_sandbox(monkeypatch)
    else:
        place(monkeypatch, sandbox)
    # The suite inherits the shell it runs in, and an agent CLI exports the
    # markers _check_host_agent_session keys off — a run started from Claude
    # Code would otherwise record different events than one from a plain
    # terminal. Pin them off; the agent case is set explicitly where wanted.
    _set_agent_session(monkeypatch, None)


_REAL_AGENT_SESSION_APP = runtime_context.agent_session_app


_AGENT_SESSION_ENV = {"claude": "CLAUDECODE", "codex": "CODEX_SANDBOX"}


def _set_agent_session(monkeypatch, app: str | None) -> None:
    """Simulate being spawned from *app*'s shell (None = a plain terminal)."""
    # Full-run fixtures stub the lookup; detection reads the real environment here.
    monkeypatch.setattr(runtime_context, "agent_session_app", _REAL_AGENT_SESSION_APP)
    for marker in ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CODEX_SANDBOX", "CODEX_HOME"):
        monkeypatch.delenv(marker, raising=False)
    if app is not None:
        monkeypatch.setenv(_AGENT_SESSION_ENV[app], "1")


def runtime_setup(
    tmp_path,
    monkeypatch,
    *,
    marker=True,
    app=None,
    slots="slots",
    valid=True,
    sandbox=RuntimeLocation.ISSUED_SANDBOX,
):
    """Set up a Project for a Doctor run in the Sandbox; return its recorded commands."""
    booley_dir = write_project(tmp_path)
    calls = patch_doctor_environment(monkeypatch, tmp_path, booley_dir)
    if not valid:
        (booley_dir / "config" / "booley.toml").write_text("[project\n", encoding="utf-8")
    set_venue(monkeypatch, sandbox)
    _set_agent_session(monkeypatch, app)
    monkeypatch.setenv("BOOLEY_EGRESS", "unproxied")  # keeps the egress probes off the network
    monkeypatch.setenv("BOOLEY_SLOTS_DIR", str(tmp_path / slots))
    if marker:
        monkeypatch.setenv("BOOLEY_CONTAINER", "1")
    else:
        monkeypatch.delenv("BOOLEY_CONTAINER", raising=False)
    return calls


def forward_to_git(monkeypatch: pytest.MonkeyPatch, *tokens: str) -> None:
    """Run the Git commands naming any of *tokens* for real; every other one uses the current fake."""
    other_commands = doctor.subprocess.run

    def run(cmd, **kwargs):
        argv = [str(part) for part in cmd]
        if argv[:1] == ["git"] and any(token in argv for token in tokens):
            return REAL_RUN(cmd, **kwargs)
        return other_commands(cmd, **kwargs)

    monkeypatch.setattr(doctor.subprocess, "run", run)
