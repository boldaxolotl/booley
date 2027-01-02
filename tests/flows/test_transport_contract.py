"""Compatibility evidence captured before separating Flow and MCP ownership."""

import argparse
import json
import logging
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from booley.flows.fpga.flow import FpgaImplFlow
from booley.flows.lint.flow import LintFlow
from booley.flows.sim.flow import SimulateFlow
from booley.flows.sim.verilator_identity import PINNED_VERILATOR
from booley.flows.synth.flow import AsicSynthesizeFlow
from booley.mcp.flow_adapter import flow_negative_flags, flow_schema
from booley.mcp.registry import BUILTIN_ENDPOINTS
from booley.runtime.runtime_context import RuntimeLocation
from tests.adapter_call_support import adapter_call
from tests.flows.invocation_doubles import replace_run
from tests.flows.report_headline import assert_paired_headline
from tests.flows.run_root_removal_support import (
    NEEDS_PROC,
    RemovalRun,
    in_process_child,
    watchdog_alive,
)
from tests.harness.booley_cli_support import endpoint_class
from tests.sandbox_venue_fake import place
from tests.time_budget import hang_guard_s

FLOWS = (LintFlow, SimulateFlow, AsicSynthesizeFlow, FpgaImplFlow)


def test_standalone_cli_wires_utc_formatter(monkeypatch):
    from booley.flows import endpoint_cli
    from booley.flows.base import BooleyFlow

    configured = {}
    endpoint = MagicMock()
    endpoint.main.return_value = 0
    monkeypatch.setattr(
        endpoint_cli.logging, "basicConfig", lambda **kwargs: configured.update(kwargs)
    )

    with pytest.raises(SystemExit) as exc:
        endpoint_cli.cli(endpoint)

    assert exc.value.code == 0
    handler = configured["handlers"][0]
    record = logging.LogRecord("booley.flow", logging.INFO, "", 0, "event", (), None)
    record.created = 1_790_341_637.0
    assert handler.format(record) == "2026-09-25T13:07:17Z [booley.flow] INFO: event"

    configured.clear()

    class _ProbeFlow(BooleyFlow):
        name = "probe"

        def _add_args(self, parser):
            pass

        def main(self, argv=None):
            return 0

    with pytest.raises(SystemExit) as flow_exc:
        _ProbeFlow().cli()

    assert flow_exc.value.code == 0
    assert configured["handlers"][0].format(record) == (
        "2026-09-25T13:07:17Z [booley.flow] INFO: event"
    )

    configured.clear()

    class _ProbeBuiltin(LintFlow):
        def main(self, argv=None):
            return 0

    with pytest.raises(SystemExit) as builtin_exc:
        _ProbeBuiltin().cli()

    assert builtin_exc.value.code == 0
    assert configured == {}


def test_complete_builtin_schema_is_compatible(monkeypatch):
    expected = json.loads((Path(__file__).parent / "fixtures/builtin_schemas.json").read_text())
    flows = [endpoint_class(info)() for info in BUILTIN_ENDPOINTS if info.kind == "flow"]
    # No built-in schema or negative flag is read back from a parser.
    monkeypatch.setattr(
        argparse, "ArgumentParser", lambda **kwargs: pytest.fail("parser constructed")
    )
    # MCP sends ``false`` for these as the negative flag.
    pairs = {
        "synth": {
            "flatten": "--no-flatten",
            "generic_abc_before_mapping": "--no-generic-abc-before-mapping",
            "repair_setup": "--no-repair-setup",
            "repair_hold": "--no-repair-hold",
            "gate_cloning": "--no-gate-cloning",
        }
    }

    assert {flow.name for flow in flows} == {"sim", "lint", "synth", "fpga", "mutation"}
    for flow in flows:
        assert flow_schema(flow) == expected[flow.name], flow.name
        assert flow_negative_flags(flow) == pairs.get(flow.name, {}), flow.name


@pytest.fixture
def runtime(monkeypatch, tmp_path):
    from booley.flows import endpoint_admission

    place(monkeypatch, RuntimeLocation.ISSUED_SANDBOX)
    # Seat Caps are covered by the admission tests; these tests are about transport.
    monkeypatch.setattr(endpoint_admission, "required_seats", lambda _tools, _config: ())
    for name in ("BOOLEY_TICKET_FILE", "BOOLEY_LOGS_DIR", "BOOLEY_RUNTIME_DIR"):
        monkeypatch.delenv(name, raising=False)
    return tmp_path


@pytest.mark.parametrize("flow_type", FLOWS)
def test_typed_request_executes_without_constructing_a_parser(flow_type, runtime, monkeypatch):
    import argparse

    from booley.runtime.endpoint_execution import EndpointOutcome

    flow = flow_type()
    request = flow.request_type(target="demo", work_dir=runtime)
    monkeypatch.setattr(
        argparse, "ArgumentParser", lambda **kwargs: pytest.fail("parser constructed")
    )
    watched: list[bool] = []

    def run() -> EndpointOutcome:
        watched.append(watchdog_alive())
        return EndpointOutcome(detail={"evidence": "same"})

    replace_run(monkeypatch, flow, run)
    result = flow.execute(request)
    assert watched == [True], "no watchdog thread during the run"
    assert not watchdog_alive()
    assert result.exit_code == 0
    assert result.outcome.detail["evidence"] == "same"
    assert request.report_dir is None
    report_root = runtime / "build/flow-reports"
    assert flow.args.report_dir == report_root
    assert (runtime / "build/.gitignore").read_bytes() == b"*\n"
    assert (report_root / f"{flow.name}.json").is_file()
    assert (report_root / flow.name / "1/report.json").is_file()


@pytest.mark.parametrize(
    ("case", "publishes", "dry_run"),
    [
        ("checkout-publishes", True, False),
        ("checkout-returns", False, False),
        ("checkout-dry-run", False, True),
        ("booley-dir-publishes", True, False),
    ],
)
def test_flow_fails_naming_its_removed_root(
    case, publishes, dry_run, runtime, monkeypatch, capsys
):
    from booley.core.directories import safe_rmtree
    from booley.runtime.endpoint_execution import EndpointOutcome
    from booley.targets.selection import UnknownTargetError

    if case == "booley-dir-publishes":
        removed = runtime / "bd"
        removed.mkdir()
        monkeypatch.setenv("BOOLEY_DIR", str(removed))
        work_dir, report_dir = runtime, None
        expected = f"lint failed: Booley Directory {removed} was removed during the run"
    else:
        removed = work_dir = runtime / "checkout"
        (work_dir / ".booley").mkdir(parents=True)
        report_dir = work_dir / ".booley" / "flow-reports"
        expected = f"lint failed: checkout {removed} was removed during the run"
    flow = LintFlow()

    def run():
        safe_rmtree(removed)
        if publishes:
            flow.reserve_invocation_dir()
            raise UnknownTargetError("Unknown target 'demo'; selectable Targets: (none authored)")
        return EndpointOutcome()

    replace_run(monkeypatch, flow, run)
    request = flow.request_type(
        target="demo", work_dir=work_dir, report_dir=report_dir, dry_run=dry_run
    )
    result = flow.execute(request)

    assert result.outcome.report_text == expected
    assert result.exit_code == 2
    assert not removed.exists()
    if publishes:
        err = capsys.readouterr().err
        assert "Traceback" in err
        assert "RemovedDirectoryError" in err


def _flow_removing(monkeypatch, removed, *, raises):
    """A lint Flow whose run deletes *removed* and then raises or returns."""
    from booley.core.directories import safe_rmtree
    from booley.runtime.endpoint_execution import EndpointOutcome
    from booley.targets.selection import UnknownTargetError

    flow = LintFlow()

    def run():
        safe_rmtree(removed)
        if raises:
            raise UnknownTargetError("Unknown target 'demo'")
        return EndpointOutcome()

    replace_run(monkeypatch, flow, run)
    return flow


def test_booley_directory_removed_during_the_run_stays_removed(runtime, monkeypatch):
    checkout = runtime / "checkout"
    booley_dir = checkout / ".booley"
    booley_dir.mkdir(parents=True)
    monkeypatch.setenv("BOOLEY_RUNTIME_DIR", str(booley_dir / ".runtime"))
    flow = _flow_removing(monkeypatch, booley_dir, raises=False)

    result = flow.execute(
        flow.request_type(target="demo", work_dir=checkout, report_dir=booley_dir / "flow-reports")
    )

    assert result.outcome.report_text == (
        f"lint failed: Booley Directory {booley_dir} was removed during the run"
    )
    assert checkout.is_dir()
    assert not booley_dir.exists()


def test_dry_run_failure_in_a_removed_checkout_prints_its_traceback(runtime, monkeypatch, capsys):
    checkout = runtime / "checkout"
    checkout.mkdir()
    flow = _flow_removing(monkeypatch, checkout, raises=True)

    result = flow.execute(flow.request_type(target="demo", work_dir=checkout, dry_run=True))

    assert result.exit_code == 2
    assert "UnknownTargetError" in capsys.readouterr().err
    assert not checkout.exists()


def test_report_outside_a_removed_checkout_is_still_written(runtime, monkeypatch, capsys):
    checkout = runtime / "checkout"
    checkout.mkdir()
    outside = runtime / "outside"
    flow = _flow_removing(monkeypatch, checkout, raises=True)

    result = flow.execute(flow.request_type(target="demo", work_dir=checkout, report_dir=outside))

    expected = f"lint failed: checkout {checkout} was removed during the run"
    assert result.outcome.report_text == expected
    assert json.loads((outside / "lint.json").read_text())["report_text"] == expected
    assert "UnknownTargetError" in capsys.readouterr().err
    assert not checkout.exists()


@NEEDS_PROC
def test_removed_checkout_fails_a_standalone_job(runtime, monkeypatch, capsys):
    from booley.flows.cli_selection import INVOCATION_ORIGIN_ENV
    from booley.harness.standalone_job import StandaloneJob, standalone_jobs_dir
    from booley.runtime import job_records

    checkout, common = runtime / "checkout", runtime / "main" / ".booley"
    checkout.mkdir()
    common.mkdir(parents=True)
    monkeypatch.setenv("BOOLEY_DIR", str(common))
    for name in ("BOOLEY_RUN_ID", INVOCATION_ORIGIN_ENV):
        monkeypatch.delenv(name, raising=False)
    flow, removal = LintFlow(), RemovalRun(checkout, runtime, recreate=True)
    replace_run(monkeypatch, flow, removal)
    argv = ["--target", "demo", "--work-dir", str(checkout)]
    job = StandaloneJob.prepare(checkout, "lint", argv, report_root=None)
    assert job is not None
    try:
        code = job.run(lambda: adapter_call(flow).main(argv))
        removal.assert_stopped()
    finally:
        job.discard()
        removal.close()

    expected = f"lint failed: checkout {checkout} was removed during the run"
    record = job_records.read_record(job.run_id, standalone_jobs_dir(common))
    assert code == 2
    assert record is not None
    assert (record.status, record.exit_code) == ("failed", 2)
    assert expected in capsys.readouterr().err
    (log,) = common.rglob("job.log")
    assert expected in log.read_text(encoding="utf-8")
    assert list(checkout.iterdir()) == []
    assert not watchdog_alive()


@NEEDS_PROC
def test_removed_checkout_fails_an_mcp_job_and_booley_poll_names_it(runtime, monkeypatch):
    import asyncio

    from booley.mcp import _job_dispatch
    from booley.mcp.call_context import resolve_call_context
    from booley.runtime import job_records
    from tests import mcp_runner_fake

    checkout = runtime / "checkout"
    checkout.mkdir()
    server_runtime = runtime / "common" / ".runtime"
    monkeypatch.setenv("BOOLEY_LOGS_DIR", str(server_runtime.parent))
    monkeypatch.setenv("BOOLEY_RUNTIME_DIR", str(server_runtime))
    flow, removal = LintFlow(), RemovalRun(checkout, runtime)
    replace_run(monkeypatch, flow, removal)
    argv = ["--target", "demo", "--work-dir", str(checkout)]

    mcp_runner_fake.install(monkeypatch, in_process_child(monkeypatch, adapter_call(flow), argv))

    async def scenario():
        jobs = _job_dispatch.JobManager()
        context = resolve_call_context({"work_dir": str(checkout)})
        run_id = jobs.submit("lint", ["lint", *argv], hang_guard_s(), context=context)
        await jobs.poll(run_id, hang_guard_s())
        content = await _job_dispatch.dispatch_poll({"run_id": run_id}, jobs)
        return run_id, str(content)

    try:
        run_id, text = asyncio.run(scenario())
        removal.assert_stopped()
    finally:
        removal.close()

    record = job_records.read_record(run_id, server_runtime / "jobs")
    assert record is not None
    assert (record.status, record.exit_code) == ("failed", 2)
    assert "EXIT_CODE: 2" in text
    assert f"checkout {checkout} was removed during the run" in text
    assert not checkout.exists()
    (report,) = server_runtime.glob("flow-reports/lint.json")
    assert "was removed during the run" in json.loads(report.read_text())["report_text"]


def test_flow_report_root_precedence(runtime, monkeypatch):
    from booley.runtime.endpoint_execution import EndpointOutcome

    flow = LintFlow()
    replace_run(monkeypatch, flow, EndpointOutcome)
    explicit = runtime / "explicit"
    monkeypatch.setenv("BOOLEY_RUNTIME_DIR", str(runtime / "runtime"))

    flow.execute(flow.request_type(target="demo", work_dir=runtime, report_dir=explicit))
    assert flow.args.report_dir == explicit

    flow.execute(flow.request_type(target="demo", work_dir=runtime))
    assert flow.args.report_dir == runtime / "runtime/flow-reports"

    monkeypatch.delenv("BOOLEY_RUNTIME_DIR")
    flow.execute(flow.request_type(target="demo", work_dir=runtime))
    assert flow.args.report_dir == runtime / "build/flow-reports"


def test_direct_simulation_invocations_share_report_numbering(runtime, monkeypatch):
    from booley.runtime.endpoint_execution import EndpointOutcome

    reserved = []
    for _ in range(3):
        flow = SimulateFlow()

        def run(flow=flow):
            reserved.append(flow.reserve_invocation_dir())
            return EndpointOutcome()

        replace_run(monkeypatch, flow, run)
        result = flow.execute(flow.request_type(target="demo", work_dir=runtime))
        assert result.exit_code == 0

    report_root = runtime / "build/flow-reports/sim"
    assert reserved == [report_root / "1", report_root / "2", report_root / "3"]


def test_uninitialized_flow_fails_before_execution(runtime, monkeypatch):

    uninitialized = runtime / "uninitialized"
    uninitialized.mkdir()
    monkeypatch.chdir(uninitialized)
    monkeypatch.delenv("BOOLEY_DIR")
    flow = LintFlow()
    replace_run(monkeypatch, flow, lambda: pytest.fail("executed uninitialized Flow"))

    result = flow.execute(flow.request_type(target="demo", work_dir=uninitialized))

    assert result.exit_code == 2
    assert "Run 'booley init'" in result.outcome.report_text
    assert not (uninitialized / "build").exists()


def _assert_distinct_artifact_invocations(
    runtime: Path, cli_artifacts: dict[str, str], mcp_artifacts: dict[str, str]
) -> None:
    assert mcp_artifacts.keys() == cli_artifacts.keys()
    for name, cli_path in cli_artifacts.items():
        mcp_path = mcp_artifacts[name]
        assert mcp_path != cli_path
        assert (runtime / cli_path).is_file()
        assert (runtime / mcp_path).is_file()


def _report_the_text_names(text: str) -> dict:
    lines = text.splitlines()
    (named,) = [line.removeprefix("report: ") for line in lines if line.startswith("report: ")]
    report = json.loads(Path(named).read_text(encoding="utf-8"))
    assert f"lite: log: {report['detail']['artifacts']['log_lite']}" in lines
    return report


def test_real_lint_child_through_mcp_matches_cli(runtime, monkeypatch):
    import asyncio
    import os
    import shutil
    from unittest.mock import Mock

    from booley.mcp import _endpoint_dispatch, _job_dispatch, catalog
    from tests.flows.lint.test_flow import _LINT_CORE_TEXT
    from tests.python_command_support import python_path_entry

    if os.name != "posix" or shutil.which("make") is None:
        pytest.skip("fake Verilator executable requires POSIX and make")
    (runtime / "demo.core").write_text(_LINT_CORE_TEXT)
    (runtime / "rtl").mkdir()
    (runtime / "rtl/top.sv").write_text("module top; endmodule\n")
    binaries = runtime / "bin"
    binaries.mkdir()
    verilator = binaries / "verilator"
    pinned_number = PINNED_VERILATOR.tag.removeprefix("v")
    verilator.write_text(
        f'#!/bin/sh\nif [ "$1" = "--version" ]; then echo "Verilator {pinned_number}"; fi\nexit 0\n'
    )
    verilator.chmod(0o755)
    monkeypatch.setenv(
        "PATH",
        os.pathsep.join(
            (str(binaries), python_path_entry(runtime / "python-shim"), os.environ["PATH"])
        ),
    )
    monkeypatch.setenv("PYTHONPATH", str(Path(__file__).parents[2] / "src"))
    monkeypatch.setenv("BOOLEY_CONTAINER", "1")
    monkeypatch.setenv("BOOLEY_RUNTIME_DIR", str(runtime / "runtime"))
    monkeypatch.setenv("BOOLEY_LOGS_DIR", str(runtime / "logs"))
    monkeypatch.setenv("BOOLEY_MCP_JOB_INLINE_WAIT_SECONDS", str(hang_guard_s()))
    cli = LintFlow().execute_cli(["--target", "lite"])
    assert cli.exit_code == 0
    cli_report = json.loads((runtime / "runtime/flow-reports/lint.json").read_text())
    assert "criterion_key" not in cli_report and "criterion_met" not in cli_report

    # Private seam: the server dispatches a tool only from inside a live MCP session.
    async def dispatch():
        jobs = _job_dispatch.JobManager(Mock())
        definition = catalog.mcp_tool_def_from_endpoint(
            LintFlow(), flow_schema(LintFlow()), "lint", module_path="booley.flows.lint"
        )
        result = await _endpoint_dispatch.dispatch_booley_mcp_tool(
            "lint", {"target": "lite"}, definition, {}, jobs
        )
        assert result.structured_content is None, result
        return result.content[0].text

    # The inline wait above is the only budget: a hang guard on the scaled policy,
    # since the child is a real Python process whose CPU-bound start-up slows on a
    # loaded host. A hang is also bounded by the job supervisor's own timeout.
    report = _report_the_text_names(asyncio.run(dispatch()))
    assert report["exit_code"] == 0
    assert "criterion_key" not in report and "criterion_met" not in report
    for key in ("flow", "target", "passed", "eda_tool"):
        assert report[key] == cli_report[key]
    _assert_distinct_artifact_invocations(
        runtime, cli_report["detail"]["artifacts"], report["detail"]["artifacts"]
    )


@pytest.mark.parametrize("base", ("BooleyFlow", "McpTool"))
def test_project_endpoint_constructor_schema_loader_and_execution(base, runtime):
    import sys

    # Loads a Project endpoint file the way `booley flow` dispatch does.
    from booley.harness.endpoint_cmd import load_mcp_tool_class
    from booley.mcp.catalog import find_mcp_tool_class_in_module
    from booley.mcp.registry import extract_mcp_tool_info

    extension = runtime / "project_endpoint.py"
    source = """from booley.flows.base import BooleyFlow
from booley.mcp.base import McpTool
from booley.runtime.endpoint_execution import EndpointOutcome
from booley.mcp.schema_extractor import extract_schema

class ProjectEndpoint(BASE):
    name = "project_probe"
    description = "Project-local extension"

    def __init__(self):
        super().__init__()
        assert self.configured == "initialized by the argument hook"

    def _add_args(self, parser):
        self.configured = "initialized by the argument hook"
        parser.add_argument("--timeout", choices=("short", "long"))

    def mcp_schema(self):
        schema = extract_schema(self._parser)
        schema["x-project-schema"] = True
        return schema

    def _run(self):
        return EndpointOutcome(detail={"configured": self.configured, "timeout": self.args.timeout, "report_dir": str(self.args.report_dir) if self.args.report_dir else None})
""".replace("BASE", base)
    extension.write_text(source)
    metadata = extract_mcp_tool_info(extension)
    assert metadata is not None
    cls = load_mcp_tool_class(metadata)
    assert cls is not None
    loaded = find_mcp_tool_class_in_module(sys.modules[cls.__module__], str(extension))
    assert loaded is not None
    _, endpoint, schema = loaded
    assert schema["x-project-schema"] is True
    assert "timeout_ms" not in schema["properties"]
    result = endpoint.execute_cli(["--target", "demo", "--timeout", "long"])
    assert result.exit_code == 0
    expected = {"configured": "initialized by the argument hook", "timeout": "long"}
    if base == "BooleyFlow":
        expected["report_dir"] = str(runtime / "build/flow-reports")
    else:
        expected["report_dir"] = None
    assert result.outcome.detail == expected


def test_repeated_typed_calls_get_fresh_invocation_metadata(runtime, monkeypatch):
    from booley.runtime.endpoint_execution import EndpointOutcome

    flow = LintFlow()
    calls = []

    def run():
        calls.append(None)
        if len(calls) == 1:
            flow.record_eda_tool("demo", "verible")
        return EndpointOutcome()

    replace_run(monkeypatch, flow, run)
    monkeypatch.setenv("BOOLEY_RUNTIME_DIR", str(runtime / "runtime"))
    flow.execute_cli(["--target", "demo"])
    request = flow.request_type(target="demo", work_dir=runtime)
    flow.execute(request)

    reports = runtime / "runtime/flow-reports/lint"
    first, second = (
        json.loads((reports / f"{n}/report.json").read_text(encoding="utf-8")) for n in (1, 2)
    )
    assert first["argv"] == ["--target", "demo"]
    assert first["eda_tool"] == "verible"
    assert "argv" not in second
    assert "eda_tool" not in second
    assert request.report_dir is None


def test_flow_exception_produces_actionable_report_without_console_traceback(
    runtime, monkeypatch, capsys
):
    flow = LintFlow()

    def fail():
        raise ValueError("boom")

    replace_run(monkeypatch, flow, fail)
    result = flow.execute(flow.request_type(target="demo", work_dir=runtime))

    assert result.exit_code == 2
    assert "lint failed: ValueError: boom" in result.outcome.report_text
    report_root = runtime / "build/flow-reports"
    report = json.loads((report_root / "lint.json").read_text(encoding="utf-8"))
    assert report["flow"] == "lint"
    assert report["report_text"] == result.outcome.report_text
    diagnostic = Path(report["report_text"].rsplit(". Diagnostic: ", 1)[1])
    assert diagnostic.is_file()
    assert report_root / "lint/1" not in diagnostic.parents
    output = capsys.readouterr()
    assert "Traceback" not in output.out + output.err


def _report_targets(root):
    (root / "design.core").write_text(
        "CAPI=2:\nname: acme:lib:dut:1\ntargets:\n"
        "  first:\n    flow: sim\n    flow_options: {tool: verilator}\n    toplevel: dut\n"
    )


@pytest.mark.parametrize("name", ["mutation", "coverage_analyst"])
def test_mutation_flow_and_specialist_reports_carry_no_criterion(runtime, monkeypatch, name):
    from booley.flows.mutation.flow import MutationFlow
    from booley.mcp.base import McpToolResult
    from booley.specialists.coverage_analyst import CoverageAnalystSpecialist

    _report_targets(runtime)
    classes = {"mutation": MutationFlow, "coverage_analyst": CoverageAnalystSpecialist}
    endpoint_type = classes[name]
    extras = {
        "mutation": ["--target", "first", "--scope", "rtl"],
        "coverage_analyst": ["--record", str(runtime / "coverage.json")],
    }[name]

    def run(self):
        if name == "mutation":
            self.set_criterion("mutation_score_first", False)
        return McpToolResult(exit_code=1)

    # Private seam: CoverageAnalystSpecialist is not a BuiltinFlow, so replace_run cannot double it.
    monkeypatch.setattr(endpoint_type, "_run", run)
    monkeypatch.setenv("BOOLEY_RUNTIME_DIR", str(runtime / "runtime"))
    result = adapter_call(endpoint_type()).execute_cli(
        ["--work-dir", str(runtime), "--report-dir", str(runtime / "reports"), *extras]
    )
    assert not hasattr(result.outcome, "criterion_key")
    assert_paired_headline(runtime / "reports", name)
    assert not list((runtime / "runtime").glob("*.jsonl"))
