"""The Sandbox payload owner returns complete reports; its rules need no Doctor.

Every assertion reads the returned ``DiagnosticReport``. The owner module is
imported by name: the session facade's submodule rule keeps tests off a plain
import. Nothing here patches Doctor: the inputs are the uid,
the mount table, the checkout's ``.core`` files, and the answers of the
commands the owner runs, which one fake answers without starting a tool.
"""

from __future__ import annotations

import importlib
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from tests.docker_cli_guard import route_bounded_capture_through_subprocess_run
from tests.git_command_fake import GitCommandFake
from tests.sandbox_venue_fake import mount_booley_dir
from tests.subprocess_budget import run_bounded_child

from booley.audit.diagnostic_results import DiagnosticDetail, DiagnosticReport, Severity

_ROW = tuple[Severity, str, str, str | None, str | None]
_IMAGE = "booley-sandbox:test"
_VERIBLE_ROW = "verible-verilog-lint (a .core lint Target selects verible)"
_LINT_CORE = (
    "CAPI=2:\nname: acme:ip:lint:1.0\nfilesets:\n  rtl: {files: [rtl/dut.sv]}\ntargets:\n"
    "  lint_style:\n    flow: lint\n    flow_options: {tool: %s}\n"
    "    filesets: [rtl]\n    toplevel: dut\n"
)


def _owner() -> ModuleType:
    return importlib.import_module("booley.runtime.session.sandbox_payload")


class _Commands:
    """Answers every command the owner runs: exit 0, unless a test names a fault."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._monkeypatch = monkeypatch
        self.faults: dict[tuple[str, ...], int | BaseException] = {}
        self.stdout: dict[tuple[str, ...], str] = {}
        self.fake = GitCommandFake.install(monkeypatch)
        self.fake.others = self._answer

    def owner(self) -> ModuleType:
        """The owner module, with its bounded captures routed to the fake."""
        owner = _owner()
        route_bounded_capture_through_subprocess_run(self._monkeypatch, owner)
        return owner

    def _answer(self, command: Any, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        argv = tuple(str(part) for part in command)
        fault = self.faults.get(argv, 0)
        if isinstance(fault, BaseException):
            raise fault
        return subprocess.CompletedProcess(argv, fault, self.stdout.get(argv, ""), "")


@pytest.fixture
def commands(monkeypatch: pytest.MonkeyPatch) -> _Commands:
    return _Commands(monkeypatch)


def _rows(report: DiagnosticReport) -> list[_ROW]:
    return [(f.severity, f.message, f.fix, f.check_id, f.subject) for f in report.findings]


def _payload(
    commands: _Commands, booley_dir: Path | None = None, checkout: Path | None = None
) -> DiagnosticReport:
    owner = commands.owner()
    return owner.inspect_sandbox_payload(owner.SandboxPayloadRequest(booley_dir, _IMAGE, checkout))


def _booley_dir(root: Path) -> Path:
    path = root / ".booley"
    path.mkdir()
    return path


@pytest.mark.skipif(not hasattr(os, "getuid"), reason="the uid check is POSIX-only")
@pytest.mark.parametrize(
    "row", ["match", "native", "remapped", "unknown", "unstatable", "no-project"]
)
def test_sandbox_uid_rows(row, tmp_path, monkeypatch, commands):
    booley_dir = _booley_dir(tmp_path)
    mount_booley_dir(
        monkeypatch, booley_dir, {"remapped": "fakeowner", "unknown": None}.get(row, "ext4")
    )
    owner = booley_dir.stat().st_uid
    if row in ("native", "remapped", "unknown"):
        monkeypatch.setattr(os, "getuid", lambda: owner + 1)  # boundary: Sandbox user uid
    if row == "unstatable":
        booley_dir.rmdir()

    report = _payload(commands, None if row == "no-project" else booley_dir)

    uid_rows = [
        r for r in _rows(report) if "agent uid" in r[1] or "could not" in r[1] or r[3] is not None
    ]
    stat_failure = uid_rows[0][1] if row == "unstatable" else ""
    if row == "unstatable":
        assert stat_failure.startswith(f"could not stat {booley_dir}: ")
    unwritable = "bind-mounted files are unwritable in the sandbox"
    assert (
        uid_rows
        == {
            "match": [
                (
                    Severity.PASS,
                    f"container agent uid {owner} matches .booley owner",
                    "",
                    None,
                    None,
                )
            ],
            "native": [
                (
                    Severity.FAIL,
                    f"container agent uid {owner + 1} != .booley owner uid {owner}; {unwritable}",
                    f"rebuild the sandbox image with the agent user pinned to host uid {owner}",
                    None,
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
                    _IMAGE,
                )
            ],
            "unstatable": [(Severity.WARN, stat_failure, "", "sandbox.uid-probe", _IMAGE)],
            "no-project": [],
        }[row]
    )


def test_sandbox_payload_rows(commands):
    """Each tool is one command with a 30 s bound; a failure keeps its fix; stdout is verbose-only."""
    commands.faults[("yosys", "-V")] = PermissionError(13, "x")
    commands.faults[("bwave", "gui", "--help")] = 1
    commands.stdout[("verilator", "--version")] = "Verilator 5.0\nsecond line\n"

    report = _payload(commands)

    rebuild = "rebuild sandbox image"
    gui_fix = "rebuild the sandbox image — its bwave on PATH has no `gui` command"
    assert _rows(report) == [
        (Severity.PASS, "verilator", "", None, None),
        (Severity.FAIL, "yosys (timeout/error)", rebuild, None, None),
        (Severity.PASS, "iverilog", "", None, None),
        (Severity.PASS, "sv2v", "", None, None),
        (Severity.PASS, "ripgrep", "", None, None),
        (Severity.PASS, "bwave binary (native)", "", None, None),
        (Severity.FAIL, "`bwave gui` runs from PATH", gui_fix, None, None),
        (Severity.PASS, "booley package in container", "", None, None),
    ]
    assert report.details == (DiagnosticDetail(1, "    Verilator 5.0"),)
    assert [c[0] for c in commands.fake.commands] == [
        "verilator",
        "yosys",
        "iverilog",
        "sv2v",
        "rg",
        "python3",
        "bwave",
        "python3",
    ]
    assert {o["timeout"] for o in commands.fake.options} == {30}


@pytest.mark.parametrize(
    "lint_tool", ["verible", "verilator", None], ids=["verible", "other", "none"]
)
def test_verible_row_follows_the_checkout_lint_targets(tmp_path, commands, lint_tool):
    """A Verible Target adds the row between sv2v and ripgrep; no Target, no row and no command."""
    if lint_tool:
        (tmp_path / "lint.core").write_bytes((_LINT_CORE % lint_tool).encode())

    report = _payload(commands, checkout=tmp_path)

    messages = [f.message for f in report.findings]
    assert (_VERIBLE_ROW in messages) is (lint_tool == "verible")
    if lint_tool == "verible":
        assert messages[3:6] == ["sv2v", _VERIBLE_ROW, "ripgrep"]
    assert (["verible-verilog-lint", "--version"] in commands.fake.commands) is (
        lint_tool == "verible"
    )


def test_verible_row_ignores_an_unreadable_catalog(tmp_path, commands):
    (tmp_path / "broken.core").write_bytes(b"CAPI=2:\nname: [unterminated\n")

    assert _VERIBLE_ROW not in [f.message for f in _payload(commands, checkout=tmp_path).findings]


@pytest.mark.parametrize("cocotb_target", [True, False], ids=["present", "absent"])
def test_cocotb_row_only_for_a_cocotb_target(commands, cocotb_target):
    owner = commands.owner()

    report = owner.inspect_sandbox_cocotb(owner.SandboxCocotbRequest(cocotb_target))

    assert _rows(report) == (
        [(Severity.PASS, "cocotb in container (a Cocotb Target exists)", "", None, None)]
        if cocotb_target
        else []
    )
    assert commands.fake.commands == ([["cocotb-config", "--version"]] if cocotb_target else [])


def test_cocotb_row_fails_with_its_fix(commands):
    commands.faults[("cocotb-config", "--version")] = 127
    owner = commands.owner()

    report = owner.inspect_sandbox_cocotb(owner.SandboxCocotbRequest(True))

    assert _rows(report) == [
        (
            Severity.FAIL,
            "cocotb in container (a Cocotb Target exists)",
            "sandbox image predates cocotb support — rebuild the sandbox image",
            None,
            None,
        )
    ]


def test_doctor_defines_no_moved_container_check():
    """Doctor renders the owners' reports; none of the moved rules is left in it."""
    from booley.harness import doctor, egress_probes, sandbox_git_identity, web_isolation

    moved = (
        "_check_sandbox_uid",
        "_project_declares_verible_lint",
        "_check_current_runtime_web_isolation",
        "_check_current_runtime_git_identity",
        "_effective_proxy_url",
        "_check_current_runtime_egress",
        "_DEFAULT_PROXY_PORTS",
        "_proxy_port",
        "_check_egress_probes",
        "_check_container_runtime_payload",
        "_run_sandbox_payload_checks",
        "_command_check",
        "_run_container_tool_checks",
        "ContainerCheck",
    )
    owners = (
        (_owner(), ("inspect_sandbox_payload", "inspect_sandbox_cocotb")),
        (sandbox_git_identity, ("inspect_sandbox_git_identity",)),
        (egress_probes, ("inspect_sandbox_egress",)),
        (web_isolation, ("inspect_web_isolation",)),
    )

    assert [name for name in moved if hasattr(doctor, name)] == []
    assert [n for module, names in owners for n in names if not hasattr(module, n)] == []


def test_session_package_imports_without_fusesoc_or_yaml() -> None:
    """The bare-host CI runners import the session package without the project's dependencies."""
    script = (
        "import sys\n"
        "sys.modules['yaml'] = None\n"
        "sys.modules['fusesoc'] = None\n"
        "import booley.runtime.session\n"
    )
    run = run_bounded_child([sys.executable, "-c", script])
    assert run.returncode == 0, run.stderr
