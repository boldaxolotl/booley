"""Focused contracts for Simulation's elaboration-only mode."""

from __future__ import annotations

import json
import os
import re
import time
from collections.abc import Callable
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

import booley.flows.sim.build as build_module
from booley.core import build_paths as bp
from booley.core.file_lock import LockContentionError, acquire_file_lock, release_file_lock
from booley.core.timefmt import parse_timestamp, rfc3339_from_epoch
from booley.flows import job_resources
from booley.flows.base import SubprocessResult
from booley.flows.progress_lifecycle import abort_open_progress
from booley.flows.sim.build import (
    PreparedSimulationBuild,
    SimulationBuildPreparationError,
    build_stage_script,
    classify_build_outcome,
)
from booley.flows.sim.build_session import simulation_build_slot
from booley.flows.sim.flow import SimulateFlow
from booley.flows.sim.mode import SimulationMode
from booley.flows.sim.request import SimRequest
from booley.flows.source_paths import ProjectSourcePaths
from booley.flows.terminal_progress import current_progress
from booley.fusesoc.target_setup import ResolvedFile
from booley.harness.dashboard.web_report_blocks import render_sections
from booley.mcp.base import EXIT_ERROR, EXIT_FAILURE, EXIT_SUCCESS
from booley.mcp.flow_adapter import flow_schema
from booley.presentation.report_blocks import Rows, parse_report_blocks
from booley.presentation.report_results import ResultLine, present_report
from booley.targets.catalog import TargetCatalog
from tests.adapter_call_support import adapter_call
from tests.conftest import VERDICTS, attach_color_terminal
from tests.memory_budget_support import fail_budget
from tests.subprocess_budget import run_bounded_child

_SOURCES = {"dut.sv": b"module dut; endmodule\n", "tb.sv": b"module tb; endmodule\n"}
_BUILD_TOKEN = re.compile(r"token=([0-9a-f]+)")
BuildLog = list[tuple[list[str], float, "job_resources.ResourceLabel | None"]]


def _result(output: str, *, rc: int = 0, **kwargs: object) -> SubprocessResult:
    return SubprocessResult(returncode=rc, stdout=output, **kwargs)


def _write_core(tmp_path: Path, targets: list[str]) -> None:
    entries = "".join(
        f"  {target}:\n    flow: sim\n    flow_options: {{tool: verilator}}\n"
        "    toplevel: tb_demo\n"
        for target in targets
    )
    body = "CAPI=2:\nname: ::sim:0\ntargets:\n" + entries
    (tmp_path / "sim.core").write_text(body, encoding="utf-8")


def _write_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, targets: list[str], files: dict[str, str]
) -> None:
    monkeypatch.setenv("BOOLEY_CONTAINER", "1")
    _write_core(tmp_path, targets)
    for name, data in _SOURCES.items():
        (tmp_path / name).write_bytes(data)
    for relative, text in files.items():
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")
    if (tmp_path / ".booley").is_dir():
        monkeypatch.setenv("BOOLEY_DIR", str(tmp_path / ".booley"))


def elab_cli(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    builds: dict[str, SubprocessResult | Exception],
    *argv: str,
    files: dict[str, str] | None = None,
    mode: str | None = "elab-only",
    on_build: Callable[[list[str]], None] | None = None,
    human: bool = False,
) -> tuple[Any, BuildLog]:
    """Run ``SimulateFlow.execute_cli`` over one Target per key of *builds*.

    An exception value makes that Target's build preparation raise it; a
    ``SubprocessResult`` is what the build process answers, with its authenticated
    ``BOOLEY_BUILD_STAGE`` record. Returns the result and every build command seen as
    ``(command, timeout, resource label)``.
    """
    _write_project(tmp_path, monkeypatch, list(builds), files or {})
    seen: BuildLog = []
    current: list[str] = []

    def prepare(handle: Any, *, build_root: Path, **_kwargs: Any) -> PreparedSimulationBuild:
        build = builds[handle.selector]
        if isinstance(build, Exception):
            raise build
        current[:] = [handle.selector]
        inner = build_root / "inner"
        inner.mkdir(parents=True)
        image = inner / "Vtb_demo"
        image.write_bytes(b"image")
        image.chmod(0o755)
        (tmp_path / "src/sim_0").mkdir(parents=True, exist_ok=True)
        for name, data in _SOURCES.items():  # the export FuseSoC stages beside the Project
            (tmp_path / "src/sim_0" / name).write_bytes(data)
        resolved = SimpleNamespace(
            vlnv=handle.vlnv,
            build_root=tmp_path,
            cocotb_module="",
            files=tuple(
                ResolvedFile(f"src/sim_0/{name}", "systemVerilogSource", core=handle.vlnv)
                for name in _SOURCES
            ),
        )
        return PreparedSimulationBuild(
            handle.selector,
            handle.identity,
            resolved,  # pyright: ignore[reportArgumentType]
            build_root,
            inner,
            "verilator",
            "tb_demo",
            ("make", "-C", "cache"),
            {"SIM_MODE": "build"},
            {},
        )

    def boundary(self: SimulateFlow, command: list[str], *, timeout: float, **_kwargs: Any) -> Any:
        del self
        seen.append((command, timeout, job_resources.current_label()))
        if on_build is not None:
            on_build(command)
        build = builds[current[0]]
        assert isinstance(build, SubprocessResult)
        token = _BUILD_TOKEN.search(command[2])
        assert token is not None
        record = f"BOOLEY_BUILD_STAGE token={token.group(1)} rc={build.returncode}\n"
        if sink := current_progress():
            sink.begin_command()
            sink.observe("stdout", build.stdout.encode())
            sink.end_command()
        return SubprocessResult(
            returncode=build.returncode, stdout=build.stdout + record, stderr=build.stderr
        )

    # Private seam: the build process boundary has no public injection point.
    monkeypatch.setattr(SimulateFlow, "_execute_boundary", boundary)
    monkeypatch.setattr("booley.flows.sim.elab_only.prepare_simulation_build", prepare)
    job_resources.clear_label()
    monkeypatch.chdir(tmp_path)
    argv_all = [
        *([] if human else ["--work-dir", str(tmp_path)]),
        "--report-dir",
        str(tmp_path / "reports"),
        "--target",
        ",".join(builds),
        *(["--mode", mode] if mode else []),
        *argv,
    ]
    try:
        return (SimulateFlow() if human else adapter_call(SimulateFlow())).execute_cli(
            argv_all
        ), seen
    finally:
        job_resources.clear_label()


_PASS = SubprocessResult(returncode=0, stdout="complete compiler output\n")
_DESIGN_FAIL = SubprocessResult(returncode=1, stdout="%Error: rtl/top.sv:1: syntax error\n")
_SETUP_ERROR = SimulationBuildPreparationError("current setup exploded")
_MISSING_VERILATOR = SubprocessResult(
    returncode=2,
    stdout=(
        "/bin/sh: 1: verilator: not found\n"
        "src/sim_0/dut.sv:1: while elaborating\n"
        "make: *** [Makefile:8: Vtop.mk] Error 127\n"
    ),
)


def _report(tmp_path: Path) -> Path:
    return (tmp_path / "reports/sim/1/report.json").resolve()


def _flow_with_state(tmp_path: Path, targets: list[str]) -> SimulateFlow:
    _write_core(tmp_path, targets)
    flow = adapter_call(SimulateFlow())
    with patch.dict(os.environ, {"BOOLEY_SLUG": "elab-only-test"}):
        flow.parse_args(
            [
                "--work-dir",
                str(tmp_path),
                "--report-dir",
                str(tmp_path / "reports"),
                "--target",
                ",".join(targets),
                "--mode",
                "elab-only",
            ]
        )
    return flow


@pytest.mark.parametrize(
    ("spelling", "expected"),
    [
        ("simulate", SimulationMode.SIMULATE),
        ("elab-only", SimulationMode.ELAB_ONLY),
        ("elab_only_standalone", SimulationMode.ELAB_ONLY_STANDALONE),
        ("invalid", None),
    ],
)
def test_mode_spellings(tmp_path: Path, spelling: str, expected: SimulationMode | None) -> None:
    flow = adapter_call(SimulateFlow())
    argv = ["--work-dir", str(tmp_path), "--target", "sim_dut", "--mode", spelling]

    if expected is None:
        with pytest.raises(SystemExit):
            flow.parse_args(argv)
    else:
        flow.parse_args(argv)
        assert flow.args.mode is expected


@pytest.mark.parametrize("flag", ["--elab-only", "--build-only", "--standalone"])
def test_removed_elaboration_flags_are_usage_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], flag: str
) -> None:
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit) as error:
        SimulateFlow().parse_args(["--target", "sim_dut", flag])

    assert error.value.code == 2
    assert f"unrecognized arguments: {flag}" in capsys.readouterr().err


def test_mcp_schema_exposes_only_canonical_property_and_description() -> None:
    flow = SimulateFlow()
    schema = flow_schema(flow)

    assert schema["properties"]["mode"] == {
        "type": "string",
        "enum": ["simulate", "elab_only", "elab_only_standalone"],
        "description": (
            "Execution mode: run tests, elaborate only, or elaborate then "
            "perform the standalone module sweep"
        ),
    }
    assert "mode=elab_only" in flow.description
    assert "mode=elab_only_standalone" in flow.description
    assert "Do NOT use --trace for ordinary pass/fail checks" in flow.description
    assert "asks to see a waveform, trace the first run" in flow.description


@pytest.mark.parametrize("mode", ["elab-only", "elab-only-standalone"])
@pytest.mark.parametrize(
    ("extra", "argument"),
    [(["--test", "smoke"], "--test"), (["--trace"], "--trace"), (["--no-kill"], "--no-kill")],
)
def test_elab_only_rejects_run_stage_arguments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, extra: list[str], argument: str
) -> None:
    fail_budget(monkeypatch)
    result, _seen = elab_cli(tmp_path, monkeypatch, {"sim_dut": _PASS}, *extra, mode=mode)

    assert result.exit_code == EXIT_ERROR
    assert result.outcome.detail["mode"] == mode.replace("-", "_")
    assert argument in result.outcome.report_text
    assert "use --mode simulate" in result.outcome.report_text
    assert "memory_admission_warning" not in result.outcome.detail


def test_coverage_requires_simulation_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fail_budget(monkeypatch)
    result, _seen = elab_cli(tmp_path, monkeypatch, {"sim_dut": _PASS}, "--coverage")

    assert result.exit_code == EXIT_ERROR
    assert result.outcome.report_text.splitlines()[0] == "Coverage requires simulation mode"
    assert result.outcome.detail["mode"] == "elab_only"
    assert "memory_admission_warning" not in result.outcome.detail


@pytest.mark.parametrize("dry_run", [False, True])
def test_early_elab_error_names_available_report_destination(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dry_run: bool
) -> None:
    result, seen = elab_cli(
        tmp_path,
        monkeypatch,
        {"sim_dut": _PASS},
        *(["--dry-run"] if dry_run else []),
        files={".booley/config/booley.toml": "[flows.sim]\nenabled = false\n"},
    )

    expected = "sim is disabled ([flows.sim].enabled = false)."
    if not dry_run:
        expected += f"\n  report: {_report(tmp_path)}"
    assert result.exit_code == EXIT_ERROR
    assert result.outcome.detail["mode"] == "elab_only"
    assert result.outcome.report_text == expected
    assert "manifest:" not in result.outcome.report_text
    assert seen == []


def test_elab_only_refuses_legacy_per_test_build_access(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = '[flows.sim]\npre_sim_build_access = "legacy-per-test"\n'
    result, seen = elab_cli(
        tmp_path, monkeypatch, {"sim_dut": _PASS}, files={".booley/config/booley.toml": config}
    )

    assert result.exit_code == EXIT_ERROR
    assert "[flows.sim].pre_sim_build_access" in result.outcome.report_text
    assert "FuseSoC generators" in result.outcome.report_text
    assert seen == []


def test_elab_only_empty_selection_refusal_keeps_mode(tmp_path: Path) -> None:
    flow = adapter_call(SimulateFlow())
    flow.parse_args(["--work-dir", str(tmp_path), "--target", ",", "--mode", "elab-only"])

    with flow.publication_resources:
        result = flow._run()

    assert result.exit_code == EXIT_ERROR
    assert result.detail["mode"] == "elab_only"


# A Target with one RTL module, so the standalone sweep has something to probe.
_RTL_CORE = (
    "CAPI=2:\nname: ::sim:0\nfilesets:\n  rtl:\n    files: [dut.sv]\n"
    "    file_type: systemVerilogSource\ntargets:\n  sim_dut:\n    flow: sim\n"
    "    flow_options: {tool: verilator}\n    filesets: [rtl]\n    toplevel: tb_demo\n"
)


@pytest.fixture
def probes(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """Every standalone probe command, answered as a clean compile."""
    seen: list[list[str]] = []

    def probe(_self: SimulateFlow, command: list[str], **_kwargs: Any) -> SubprocessResult:
        seen.append(command)
        return SubprocessResult(returncode=0)

    # Private seam: the sweep's probe compile needs a real toolchain; no public input replaces it.
    monkeypatch.setattr(SimulateFlow, "_execute", probe)
    return seen


def test_standalone_mode_runs_target_elaboration_before_sweep(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, probes: list[list[str]]
) -> None:
    probes_before_build: list[int] = []
    result, seen = elab_cli(
        tmp_path,
        monkeypatch,
        {"sim_dut": _PASS},
        files={"sim.core": _RTL_CORE},
        mode="elab-only-standalone",
        on_build=lambda _command: probes_before_build.append(len(probes)),
    )

    assert result.exit_code == EXIT_SUCCESS, result.outcome.report_text
    assert len(seen) == 1
    assert probes_before_build == [0]  # the Target build ran before the sweep's first probe
    assert len(probes) == 1
    assert "dut" in probes[0]
    assert "standalone" in result.outcome.detail


def test_build_stage_script_emits_record_before_run_half() -> None:
    script = build_stage_script(["make", "-C", "build"], "abc123", run_line="run-sim")

    assert script.index("make -C build") < script.index("token=abc123")
    assert script.index("token=abc123") < script.index("run-sim")
    assert "ERROR: Verilator elaboration failed" not in script


def test_build_stage_script_measures_both_halves_and_preserves_run_exit() -> None:
    script = build_stage_script(["true"], "abc123", run_line="sh -c 'exit 7'")

    completed = run_bounded_child(["sh", "-c", script])

    assert completed.returncode == 7
    assert re.search(
        r"^BOOLEY_BUILD_STAGE token=abc123 rc=0 duration_ms=\d+$", completed.stdout, re.MULTILINE
    )
    assert re.search(
        r"^BOOLEY_RUN_STAGE token=abc123 rc=7 duration_ms=\d+$", completed.stdout, re.MULTILINE
    )


_BUILD_RECORD = "BOOLEY_BUILD_STAGE token=abc123"
_DESIGN_ERROR = "%Error: rtl/top.sv:4: syntax error\n"


@pytest.mark.parametrize(
    ("stdout", "rc", "extra", "verdict", "kind"),
    [
        (f"compiler output\n{_BUILD_RECORD} rc=0\nruntime failed", 1, {}, "pass", None),
        ("BOOLEY_BUILD_STAGE token=wrong rc=0\n", 0, {}, None, "infrastructure"),
        (f"{_BUILD_RECORD} rc=0\n{_BUILD_RECORD} rc=0\n", 0, {}, None, "infrastructure"),
        (f"{_DESIGN_ERROR}{_BUILD_RECORD} rc=1", 1, {}, "fail", "design"),
        (f"make stopped\n{_BUILD_RECORD} rc=1", 1, {}, None, "infrastructure"),
        (f"{_BUILD_RECORD} rc=1\n", 1, {"stderr": _DESIGN_ERROR}, "fail", "design"),
        (f"{_DESIGN_ERROR}{_BUILD_RECORD} rc=139", 139, {}, None, "infrastructure"),
        ("still compiling", -1, {"timed_out": True}, None, "infrastructure"),
        (f"{_BUILD_RECORD} rc=0\nruntime still active", -1, {"timed_out": True}, "pass", None),
    ],
    ids=[
        "success",
        "spoofed",
        "duplicate",
        "design",
        "ambiguous",
        "stderr-design",
        "signal-139",
        "timeout",
        "late-timeout",
    ],
)
def test_classifier_grades_the_authenticated_build_record(
    stdout: str, rc: int, extra: dict[str, Any], verdict: str | None, kind: str | None
) -> None:
    outcome = classify_build_outcome(_result(stdout, rc=rc, **extra), "abc123", timeout_s=7)

    assert outcome.passed is (verdict == "pass")
    assert outcome.verdict == verdict
    assert outcome.failure_kind == kind


def test_classifier_uses_authenticated_build_duration() -> None:
    outcome = classify_build_outcome(
        _result(f"output\n{_BUILD_RECORD} rc=0 duration_ms=17\nruntime", duration_s=4.0), "abc123"
    )

    assert outcome.elapsed_s == 0.017


def test_timeout_before_terminal_record_names_the_budget() -> None:
    outcome = classify_build_outcome(
        _result("still compiling", rc=-1, timed_out=True), "abc123", timeout_s=7
    )

    assert outcome.reason == "build timed out after 7 s (raise [flows.sim].build_timeout_ms)"
    assert outcome.output == "still compiling"
    assert (
        build_module.build_failure_report(outcome, ProjectSourcePaths()).splitlines()[0]
        == outcome.reason
    )


def test_simulation_record_runs_every_target_and_reports_the_worst_class(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    builds: dict[str, SubprocessResult | Exception] = {
        "clean": _PASS,
        "broken": _DESIGN_FAIL,
        "infra": _SETUP_ERROR,
    }
    result, seen = elab_cli(tmp_path, monkeypatch, builds)

    outcome = result.outcome
    assert result.exit_code == EXIT_ERROR
    assert f"  report: {_report(tmp_path)}" in outcome.report_text
    assert "manifest:" not in outcome.report_text
    assert len(seen) == 2
    assert outcome.detail["mode"] == "elab_only"
    assert [entry["failure_class"] for entry in outcome.detail["targets"]] == [
        None,
        "design",
        "infrastructure",
    ]
    stored = json.loads(_report(tmp_path).read_text(encoding="utf-8"))
    blocks = parse_report_blocks(stored["report_blocks"])
    assert blocks is not None
    ((title, (table,)),) = blocks.sections
    assert title == "Elaboration Check" and isinstance(table, Rows)
    assert table.tones == ("fail", "fail", "met")
    assert [(row[0], row[2], row[-1]) for row in table.rows] == [
        ("broken", "design", "fail"),
        ("infra", "infrastructure", "fail"),
        ("clean", "—", "pass"),
    ]
    assert "compiler or elaborator rejected the design" in render_sections(blocks.sections)
    card = present_report({**stored, "detail": {}})
    assert card.headline == "1/3 Targets elaborated"
    assert card.metrics[0] == ResultLine("Elaborated", "1/3 Targets", "fail")
    assert card.metrics[1].label == "broken"
    progress = (tmp_path / "reports/sim/1/progress.json").read_text(encoding="utf-8")
    assert '"mode": "elab_only"' in progress
    assert '"complete": true' in progress
    for target in builds:
        report = tmp_path / f"reports/sim/1/targets/{target}/simulation.json"
        assert '"mode": "elab_only"' in report.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("build", "expected", "verdict"),
    [
        (_PASS, EXIT_SUCCESS, "PASS"),
        (_DESIGN_FAIL, EXIT_FAILURE, "FAIL"),
        (_SETUP_ERROR, EXIT_ERROR, "ERROR"),
    ],
    ids=["pass", "design-failure", "setup-error"],
)
def test_simulation_record_exit_precedence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    build: SubprocessResult | Exception,
    expected: int,
    verdict: str,
) -> None:
    terminal = attach_color_terminal(monkeypatch)

    result, _seen = elab_cli(tmp_path, monkeypatch, {"sim_dut": build})

    assert result.exit_code == expected
    assert f"\nRESULT: {VERDICTS[verdict]} (" in terminal.getvalue()
    assert "\x1b" not in _report(tmp_path).read_text(encoding="utf-8")


def test_missing_executable_is_typed_in_elab_only_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    result, _seen = elab_cli(tmp_path, monkeypatch, {"sim_dut": _MISSING_VERILATOR}, human=True)

    outcome = result.outcome
    captured = capsys.readouterr()
    relayed = captured.err
    assert "output: dut.sv:1: while elaborating" in relayed
    assert "src/sim_0/" not in relayed
    assert "src/sim_0/" not in outcome.report_text
    assert "BOOLEY_BUILD_STAGE" not in outcome.report_text
    assert "\ndut.sv:1: while elaborating" in outcome.report_text
    assert result.exit_code == EXIT_ERROR
    assert outcome.detail["mode"] == "elab_only"
    assert outcome.detail["eda_tool_error"] == "missing_executable"
    assert outcome.detail["missing_executable"] == "verilator"
    assert "required executable 'verilator'" in outcome.report_text
    assert captured.out.count("required executable 'verilator'") == 0
    assert relayed.count("required executable 'verilator'") == 1
    assert f"  report: {_report(tmp_path)}" in outcome.report_text
    assert "manifest:" not in outcome.report_text


@pytest.mark.parametrize("signalled", [False, True])
def test_elab_only_terminalizes_after_later_target_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, signalled: bool
) -> None:
    progress_path = tmp_path / "reports/sim/1/progress.json"
    published: list[dict[str, object]] = []

    class Builds(dict[str, Any]):
        def __getitem__(self, selector: str) -> Any:
            if signalled and selector == "sim_b":  # a signal ends the process here
                abort_open_progress()
                published.append(json.loads(progress_path.read_text(encoding="utf-8")))
            return super().__getitem__(selector)

    crash = RuntimeError("simulated elaboration interruption")
    result, _seen = elab_cli(tmp_path, monkeypatch, Builds(sim_a=_PASS, sim_b=crash))

    assert result.exit_code == EXIT_ERROR
    assert "elaboration interruption" in result.outcome.report_text
    progress = json.loads((tmp_path / "reports/sim/1/progress.json").read_text(encoding="utf-8"))
    assert progress["complete"] is True
    assert progress["phase"] == "aborted"
    assert progress["completed_targets"] == ["sim_a"]
    assert progress["pending_targets"] == ["sim_b"]
    if signalled:
        (snapshot,) = published
        assert (snapshot["phase"], snapshot["pending_targets"]) == ("aborted", ["sim_b"])


def test_one_target_executes_only_authenticated_make_and_resolves_its_build_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    result, seen = elab_cli(
        tmp_path,
        monkeypatch,
        {"sim_dut": _PASS},
        files={".booley/config/booley.toml": "[flows.sim]\nbuild_timeout_ms = 7000\n"},
    )

    assert result.exit_code == EXIT_SUCCESS
    ((command, timeout, label),) = seen
    assert command[:2] == ["sh", "-c"]
    assert "make -C cache" in command[2]
    assert "SIM_MODE" in command[2]
    assert "cocotb" not in command[2].lower()
    assert "pre_run" not in command[2].lower()
    assert timeout == 7
    assert label == job_resources.ResourceLabel("sim_dut", "sim_build", source_bytes=43)
    log = tmp_path / "reports/sim/1/artifacts/sim_sim_dut/run.log"
    assert log.read_text(encoding="utf-8").startswith("complete compiler output")
    # An elaboration-only build is never promoted, so its generation is pruned.
    slots = list(tmp_path.glob(".booley/build/edalize/sim/*/lease.lock"))
    assert len(slots) == 1
    assert list((slots[0].parent / "g").iterdir()) == []


def test_elab_only_marks_the_pruned_generation_log_temporary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    registered: list[tuple[Path, bool]] = []

    observer = MagicMock()
    observer.log_path_known.side_effect = lambda path, *, target, temporary: registered.append(
        (path, temporary)
    )
    monkeypatch.setattr("booley.flows.terminal_progress.current_progress", lambda: observer)
    result, _seen = elab_cli(tmp_path, monkeypatch, {"sim_dut": _PASS})

    assert result.exit_code == EXIT_SUCCESS
    assert registered
    assert all(temporary and "/g/" in path.as_posix() for path, temporary in registered)


def test_elaboration_plan_discloses_build_budget_as_its_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    elab_cli(
        tmp_path,
        monkeypatch,
        {"sim_dut": _PASS},
        "--dry-run",
        files={".booley/config/booley.toml": "[flows.sim]\nbuild_timeout_ms = 7000\n"},
    )

    plan = json.loads((tmp_path / "reports/sim/flow_plan.json").read_text(encoding="utf-8"))
    (unit,) = plan["work_units"]
    assert unit["timeout_ms"] == 7000
    assert unit["recipe"]["build_timeout_ms"] == 7000


def test_elaboration_plan_names_environment_without_its_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    elab_cli(
        tmp_path,
        monkeypatch,
        {"sim_dut": _PASS},
        "--dry-run",
        files={".booley/config/tests.toml": '[sim_dut]\nenv = { FLAVOR = "s3cret" }\n'},
    )

    plan = (tmp_path / "reports/sim/flow_plan.json").read_text(encoding="utf-8")
    assert "export FLAVOR=<configured>" in plan
    assert "s3cret" not in plan


def test_setup_failure_archives_current_error_without_reusing_old_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    flow = _flow_with_state(tmp_path, ["sim_dut"])
    old = tmp_path / "reports/sim/1/artifacts/sim_sim_dut/run.log"
    old.parent.mkdir(parents=True)
    old.write_text("old passing output", encoding="utf-8")

    def fail_setup(*_args: object, **_kwargs: object) -> PreparedSimulationBuild:
        raise _SETUP_ERROR

    monkeypatch.setattr("booley.flows.sim.elab_only.prepare_simulation_build", fail_setup)

    # Private seam: the stale log sits in the invocation directory only an in-flight attempt reuses; the CLI always reserves a fresh one.
    with flow.publication_resources:
        result = flow._run_one_elab_only("sim_dut")

    assert result.outcome.verdict is None
    assert result.outcome.failure_kind == "infrastructure"
    assert result.log_path
    current = (tmp_path / result.log_path).read_text(encoding="utf-8")
    assert "current setup exploded" in current
    assert "old passing output" not in current


@pytest.mark.parametrize(
    ("build", "expected"), [(_DESIGN_FAIL, EXIT_FAILURE), (_MISSING_VERILATOR, EXIT_ERROR)]
)
def test_a_log_that_cannot_be_archived_leaves_its_pointer_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, build: SubprocessResult, expected: int
) -> None:
    def block_archive(_command: list[str]) -> None:
        (tmp_path / "reports/sim/1/artifacts").write_text("not a directory", encoding="utf-8")

    result, _seen = elab_cli(tmp_path, monkeypatch, {"sim_dut": build}, on_build=block_archive)

    assert result.exit_code == expected
    assert "artifacts" not in result.outcome.detail
    assert "(log:" not in result.outcome.report_text


@pytest.mark.skipif(os.name == "nt", reason="needs a symlinked report root")
def test_early_elab_error_keeps_diagnosis_when_report_root_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "real").mkdir()
    (tmp_path / "linked").symlink_to(tmp_path / "real", target_is_directory=True)
    result, _seen = elab_cli(
        tmp_path,
        monkeypatch,
        {"sim_dut": _PASS},
        "--report-dir",
        str(tmp_path / "linked"),
        files={".booley/config/booley.toml": "[flows.sim]\nenabled = false\n"},
    )

    assert result.exit_code == EXIT_ERROR
    assert result.outcome.report_text.startswith("sim is disabled ([flows.sim].enabled = false).")
    assert "  report:" not in result.outcome.report_text


def test_target_report_write_retries_sharing_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.sharing_error_support import hold_replaces

    path = tmp_path / "reports/sim/1/targets/sim_dut/simulation.json"
    attempts = hold_replaces(monkeypatch, {path: 1})
    result, _seen = elab_cli(tmp_path, monkeypatch, {"sim_dut": _PASS})

    assert result.exit_code == EXIT_SUCCESS
    assert json.loads(path.read_text(encoding="utf-8"))["mode"] == "elab_only"
    assert attempts[path] == 2


def test_target_report_write_fails_after_lasting_sharing_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.sharing_error_support import hold_replaces

    path = tmp_path / "reports/sim/1/targets/sim_dut/simulation.json"
    attempts = hold_replaces(monkeypatch, {path: 100})
    result, _seen = elab_cli(tmp_path, monkeypatch, {"sim_dut": _PASS})

    assert result.exit_code == EXIT_ERROR
    assert attempts[path] > 1


def test_standalone_sweep_log_cannot_collide_with_target_named_standalone(tmp_path: Path) -> None:
    # Private seam: the sweep log is written only by a real probe compile; no public path runs one probe without a toolchain.
    flow = _flow_with_state(tmp_path, ["standalone"])

    with flow.publication_resources:
        target_pointer = flow._persist_elab_only_log("standalone", "target output")
        sweep_pointer = flow._persist_standalone_log("sweep output")

    assert target_pointer != sweep_pointer
    assert (tmp_path / target_pointer).read_text(encoding="utf-8").endswith("target output")
    assert sweep_pointer is not None
    assert (tmp_path / sweep_pointer).read_text(encoding="utf-8").endswith("sweep output")


def test_elab_only_dry_run_renders_setup_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*_args: Any, **_kwargs: Any) -> Any:
        raise SimulationBuildPreparationError("cgroup denied")

    monkeypatch.setattr("booley.flows.sim.elab_only.simulation_setup_command", refuse)
    result, seen = elab_cli(tmp_path, monkeypatch, {"sim_dut": _PASS}, "--dry-run")

    assert result.exit_code == EXIT_ERROR
    assert "sim_dut: ERROR: sim elab-only dry-run: cgroup denied" in result.outcome.report_text
    assert seen == []


def test_elab_only_branch_skips_test_and_cocotb_discovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Private seam: a test that discovery never runs can only fail the run if discovery is replaced.
    for module in ("booley.flows.sim.flow", "booley.flows.sim.test_selection"):
        monkeypatch.setattr(
            f"{module}.get_test_names",
            lambda *_args, **_kwargs: pytest.fail("test discovery ran in elab-only mode"),
        )
    monkeypatch.setattr(
        SimulateFlow,
        "_validate_cocotb_targets",
        lambda *_args: pytest.fail("Cocotb validation ran in elab-only mode"),
    )

    result, _seen = elab_cli(tmp_path, monkeypatch, {"sim_dut": _PASS})

    assert result.exit_code == EXIT_SUCCESS


@pytest.mark.parametrize("mode", ["elab-only", "elab-only-standalone"])
def test_elab_cli_card_has_one_report_pointer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    probes: list[list[str]],
    mode: str,
) -> None:
    result, _seen = elab_cli(
        tmp_path, monkeypatch, {"sim_dut": _PASS}, files={"sim.core": _RTL_CORE}, mode=mode
    )

    output = capsys.readouterr()
    assert result.exit_code == 0
    assert output.out.count(f"  report: {_report(tmp_path)}") == 1
    assert _report(tmp_path).is_file()
    assert output.out.count("RESULT: PASS") == 1
    assert output.err.count("RESULT:") == 0
    assert "manifest:" not in output.out + output.err

    typed_flow = adapter_call(SimulateFlow())
    typed_flow.parse_args(
        [
            "--work-dir",
            str(tmp_path),
            "--report-dir",
            str(tmp_path / "reports"),
            "--target",
            "sim_dut",
            "--mode",
            mode,
        ]
    )
    typed_result = typed_flow.execute_prepared()
    typed_output = capsys.readouterr()
    assert typed_result.exit_code == 0
    assert "RESULT:" not in typed_output.out
    assert "RESULT:" not in typed_output.err


def test_build_only_live_checkpoint_is_building_before_invoker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    observed: list[dict[str, Any]] = []

    def check(_command: list[str]) -> None:
        payload = json.loads((tmp_path / "reports/sim/1/progress.json").read_text())
        observed.append(payload)

    result, _seen = elab_cli(tmp_path, monkeypatch, {"sim_dut": _PASS}, on_build=check)

    assert result.exit_code == EXIT_SUCCESS
    (payload,) = observed
    assert payload["phase"] == "starting"
    assert payload["complete"] is False
    assert {entry["stage"] for entry in payload["active"]} == {"building"}


def test_standalone_live_probe_has_module_and_build_only_stage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from booley.flows.sim.live_progress import LiveProgressSink, install_progress
    from booley.flows.sim.standalone import _StandaloneProbe

    # Private seam: the live probe stage is written only by a real probe compile; no public path runs one probe without a toolchain.
    flow = _flow_with_state(tmp_path, ["sim_dut"])
    invocation = flow.reserve_invocation_dir()
    assert invocation is not None

    def execute(command, *, timeout):
        payload = json.loads((invocation / "progress.json").read_text())
        assert payload["phase"] == "starting"
        assert [
            (entry["target"], entry["stage"], entry["operation"]) for entry in payload["active"]
        ] == [("dut", "building", "standalone")]
        return _result("standalone compiled")

    monkeypatch.setattr(flow, "_execute", execute)
    monkeypatch.setattr(flow, "_standalone_compile_command", lambda *_args: ["compiler"])
    sink = LiveProgressSink(
        invocation / "progress.json", tmp_path, os.environ.get("BOOLEY_RUN_ID", "")
    )
    with flow.publication_resources, install_progress(sink):
        flow._write_elab_only_progress(["sim_dut"], [], phase="starting")
        finding, _log, error = flow._run_standalone_probe(
            _StandaloneProbe("dut", "dut.sv", "verilator", (), ()), timeout_s=5
        )
    assert finding is None
    assert error == ""


def test_elab_only_dry_run_writes_flow_plan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The Elaboration Check keeps printing its elaboration FlowPlan (ordinary runs have none)."""
    from tests.flows.sim.test_endpoint_record_lifecycle import _ordinary_public_hook_fixture

    project, flow = _ordinary_public_hook_fixture(tmp_path, monkeypatch)

    result = flow.execute(
        SimRequest(
            target="sim_a",
            mode="elab_only",
            dry_run=True,
            work_dir=project,
            report_dir=tmp_path / "reports",
        )
    )

    assert result.exit_code == EXIT_SUCCESS, result.outcome.report_text
    plan = json.loads((tmp_path / "reports/sim/flow_plan.json").read_text(encoding="utf-8"))
    assert plan["mode"] == "elab_only"
    assert [unit["selector"] for unit in plan["work_units"]] == ["sim_a"]


def test_elab_only_lease_wait_is_bounded_by_the_build_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A busy slot ends the elaboration after the build timeout, not 60 s (#4843)."""
    files = {".booley/config/booley.toml": "[flows.sim]\nbuild_timeout_ms = 1000\n"}
    _write_project(tmp_path, monkeypatch, ["sim_dut"], files)
    handle = TargetCatalog.build(tmp_path).select("sim_dut", for_flow="sim")
    slot = simulation_build_slot(handle)
    slot.mkdir(parents=True)

    with (slot / "lease.lock").open("a+", encoding="utf-8") as holder:
        acquire_file_lock(holder)
        started = time.monotonic()
        result, seen = elab_cli(tmp_path, monkeypatch, {"sim_dut": _PASS}, files=files)
        waited = time.monotonic() - started

    assert result.exit_code == EXIT_ERROR
    assert "Simulation build slot failed" in result.outcome.report_text
    assert "busy for 1s" in result.outcome.report_text
    assert seen == []
    # A loose upper bound on a real 1 s wait; the old fixed wait was 60 s.
    assert waited < 30


def _watch_fallback_writes(
    monkeypatch: pytest.MonkeyPatch, tree: Path, check: Callable[[str], None]
) -> None:
    orig_mkdir, orig_replace = Path.mkdir, os.replace

    def _mkdir(self: Path, *args: Any, **kwargs: Any) -> None:
        if self.name.startswith("elab-only-") and self.parent.resolve() == tree.resolve():
            check("m")
        orig_mkdir(self, *args, **kwargs)

    def _replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        if Path(dst).name == "run.log" and Path(dst).resolve().is_relative_to(tree.resolve()):
            check("r")
        orig_replace(src, dst)

    monkeypatch.setattr(Path, "mkdir", _mkdir)
    monkeypatch.setattr(os, "replace", _replace)


def test_elab_only_fallback_leases_and_stamps_its_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / ".booley").mkdir()
    flow = _flow_with_state(tmp_path, ["sim_dut"])
    flow.args.report_dir, flow.args.timeout_ms = None, 100
    tree = bp.work_root_for(tmp_path, "sim", "sim_dut", variant="elab-only")
    lock = bp.work_root_lock_path(tree)
    stamp = lock.with_name(f"{tree.name}.last-used")
    now, observed, stack = time.time(), [], ExitStack()
    stack.enter_context(bp.shared_work_root_lease(tree, timeout_s=5.0))
    stamp.write_bytes(f"{rfc3339_from_epoch(now - 20 * 86_400)}\n".encode("ascii"))

    def check(kind: str) -> None:
        stack.close()
        assert abs(parse_timestamp(stamp.read_text("ascii").strip()).timestamp() - now) < 60
        with lock.open("a+b") as h, pytest.raises(LockContentionError):
            acquire_file_lock(h, preserve_contents=True)
        observed.append(kind)

    _watch_fallback_writes(monkeypatch, tree, check)
    with stack:
        elab_ptr = flow._persist_elab_only_log("sim_dut", "fallback output")
        sweep_ptr = flow._persist_standalone_log("sweep fallback")
    assert observed == ["m", "r"]
    assert elab_ptr.startswith(".booley/build/edalize/sim/sim_dut-elab-only/elab-only-")
    assert sweep_ptr.startswith(".booley/build/edalize/sim/standalone_sweep-elab-only/")
    s_tree = bp.work_root_for(tmp_path, "sim", "standalone-sweep", variant="elab-only")
    s_stamp = bp.work_root_lock_path(s_tree).with_name(f"{s_tree.name}.last-used")
    assert abs(parse_timestamp(s_stamp.read_text("ascii").strip()).timestamp() - now) < 60
    with lock.open("a+b") as h:
        acquire_file_lock(h, preserve_contents=True)
        try:
            assert flow._persist_elab_only_log("sim_dut", "blocked") == ""
        finally:
            release_file_lock(h)
    assert len(list(tree.glob("elab-only-*"))) == 1


def test_elab_only_fallback_handles_obstructed_build_dir(tmp_path: Path) -> None:
    (tmp_path / ".booley").mkdir()
    (tmp_path / ".booley" / "build").write_bytes(b"file\n")
    flow = _flow_with_state(tmp_path, ["sim_dut"])
    flow.args.report_dir = None
    assert flow._persist_elab_only_log("sim_dut", "blocked") == ""
