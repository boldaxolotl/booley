from __future__ import annotations

import json
import shutil
import subprocess
import textwrap
from collections.abc import Callable, Mapping
from functools import partial
from pathlib import Path
from typing import Any

import pytest
from tests.subprocess_budget import run_bounded_child
from tests.time_budget import hang_guard_s

from booley.core import booley_dir_parts
from booley.core.booley_dir import BooleyPaths
from booley.flows.base import SubprocessResult
from booley.flows.sim.execution.contract import SimulationOptions
from booley.flows.sim.verilator_coverage_execution import collect_target_coverage
from booley.targets.catalog import TargetCatalog

pytestmark = pytest.mark.skipif(
    shutil.which("verilator") is None or shutil.which("verilator_coverage") is None,
    reason="real smoke runs inside the pinned Booley Sandbox Image",
)


def _invoke(command: list[str], *, timeout: int, cwd: Path | None = None) -> SubprocessResult:
    try:
        # Unbounded child: the test handles the timeout itself and falls back to a timed_out result
        completed = subprocess.run(
            command, cwd=cwd, timeout=timeout, capture_output=True, text=True, check=False
        )
    except subprocess.TimeoutExpired as exc:
        return SubprocessResult(
            returncode=-1, stdout=exc.stdout or "", stderr=exc.stderr or "", timed_out=True
        )
    return SubprocessResult(
        returncode=completed.returncode, stdout=completed.stdout, stderr=completed.stderr
    )


def _write_generated_target(root: Path, *, post_reset: bool = False) -> None:
    (root / "rtl").mkdir()
    (root / "tb").mkdir()
    (root / "rtl" / "counter.sv").write_text(
        "module counter(input logic clk, output logic [1:0] value);\n"
        "  always_ff @(posedge clk) value <= value + 1'b1;\nendmodule\n",
        encoding="utf-8",
    )
    declaration = '  import "DPI-C" function void booley_coverage_start();\n' if post_reset else ""
    start = "repeat (2) @(posedge clk); booley_coverage_start(); " if post_reset else ""
    (root / "tb" / "counter_tb.sv").write_text(
        "module counter_tb;\n  logic clk = 0; logic [1:0] value;\n"
        "  counter dut(.clk(clk), .value(value));\n  always #1 clk = ~clk;\n"
        f"{declaration}  initial begin {start}repeat (4) @(posedge clk);\n"
        '    $display("[SIM_RESULT] PASSED"); $finish; end\nendmodule\n',
        encoding="utf-8",
    )
    coverage = "      booley: {coverage: {reset_included: false}}\n" if post_reset else ""
    _write_core(root, "tb/counter_tb.sv", "counter_tb", "[--timing, --main, --exe]", coverage)


def _write_custom_target(root: Path) -> None:
    (root / "rtl").mkdir()
    (root / "tb").mkdir()
    (root / "rtl" / "counter.sv").write_text(
        "module counter(input logic clk, output logic [1:0] value = 0);\n"
        "  always_ff @(posedge clk) value <= value + 1'b1;\nendmodule\n",
        encoding="utf-8",
    )
    _write_custom_main(root / "tb" / "main.cpp")
    coverage = (
        "      booley:\n        coverage:\n          reset_included: false\n"
        "          custom_main_hooks: [start_hook, write_hook]\n"
    )
    _write_core(root, "tb/main.cpp", "counter", "[--timing]", coverage)


def _write_custom_main(path: Path) -> None:
    path.write_text(
        textwrap.dedent(
            """\
            #include "Vcounter.h"
            #include "booley_coverage.h"
            #include "verilated.h"
            #include <iostream>
            int main(int argc, char** argv) {
                VerilatedContext context; context.commandArgs(argc, argv);
                Vcounter dut{&context}; booley_coverage_start();
                for (int cycle = 0; cycle < 8; ++cycle) {
                    dut.clk = 0; dut.eval(); dut.clk = 1; dut.eval();
                }
                dut.final(); booley_coverage_write();
                std::cout << "[SIM_RESULT] PASSED\\n"; return 0;
            }
            """
        ),
        encoding="utf-8",
    )


def _write_core(root: Path, testbench: str, top: str, options: str, coverage: str) -> None:
    file_type = "cppSource" if testbench.endswith(".cpp") else "systemVerilogSource"
    content = f"""\
CAPI=2:
name: booley:smoke:coverage:1
filesets:
  rtl:
    files:
      - rtl/counter.sv: {{file_type: systemVerilogSource}}
  tb:
    files:
      - {testbench}: {{file_type: {file_type}}}
    tags: [tb]
targets:
  sim:
    flow: sim
    default_tool: verilator
    flow_options:
      tool: verilator
      verilator_options: {options}
{coverage}    filesets: [rtl, tb]
    toplevel: {top}
"""
    (root / "counter.core").write_text(content, encoding="utf-8")
    if not (root / ".git").exists():
        run_bounded_child(["git", "-C", str(root), "init", "-q"], check=True)


def _collect_target(root: Path, test: str):
    handle = TargetCatalog.build(root).select("sim", for_flow="sim")
    return collect_target_coverage(
        handle,
        selected_tests=(test,),
        artifact_root=root / "record",
        invoke=_invoke,
        options=SimulationOptions(timeout_ms=hang_guard_s() * 1000),
    )


@pytest.mark.parametrize(
    ("write_target", "test", "window", "hooks"),
    [
        (_write_generated_target, "smoke", "whole_run", ()),
        (
            partial(_write_generated_target, post_reset=True),
            "hdl_post_reset",
            "post_reset",
            ("artifact:hook:001",),
        ),
        (_write_custom_target, "custom", "post_reset", ("artifact:hook:001",)),
    ],
    ids=["generated", "hdl-post-reset", "custom-main"],
)
def test_real_target_collects_through_simulation_execution_path(
    tmp_path: Path,
    write_target: Callable[[Path], None],
    test: str,
    window: str,
    hooks: tuple[str, ...],
) -> None:
    """A real native database per harness, merged and windowed through the packaged hooks."""
    write_target(tmp_path)
    result = _collect_target(tmp_path, test)
    assert result.status == "complete", [
        (finding.code, finding.message) for finding in result.findings
    ]
    assert result.runs[0].simulation_verdict == "pass"
    assert result.merge.status == "equivalent"
    assert any(point.identity.metric == "line" for point in result.points)
    assert {"raw_native", "merged_native"} <= {artifact.kind for artifact in result.artifacts}
    assert result.coverage_window.mode == window
    assert result.coverage_window.hook_artifacts == hooks


def test_real_custom_main_retains_failed_write_hook_evidence(tmp_path: Path) -> None:
    _write_custom_target(tmp_path)
    raw_destination = tmp_path / "record/native/raw/001-custom@1.dat"
    raw_destination.mkdir(parents=True)

    result = _collect_target(tmp_path, "custom")

    assert result.status == "collector_error"
    assert result.runs[0].simulation_verdict == "fail"
    assert result.infrastructure_error is False
    assert [finding.code for finding in result.findings] == ["COV_WRITE_HOOK_FAILED"]
    assert result.coverage_window.hook_artifacts == ("artifact:hook:001",)
    hook = next(
        artifact for artifact in result.artifacts if artifact.kind == "coverage_hook_evidence"
    )
    document = json.loads((tmp_path / "record" / hook.path).read_text(encoding="utf-8"))
    assert document["events"] == [
        {"hook": "start", "sequence": 1, "success": True},
        {"hook": "write", "sequence": 2, "success": False},
    ]


def _coverage_record_path(reports: Path, detail: Mapping[str, Any]) -> Path:
    """Locate the public Coverage reference from its typed, invocation-relative artifact."""
    reference = detail["targets"]["sim"]["coverage_record"]
    assert reference["path_base"] == "report_invocation"
    return reports / "sim" / "1" / reference["path"]


@pytest.mark.parametrize(
    "harness,trace",
    [("generated", False), ("generated", True), ("post_reset", False), ("custom", False)],
)
def test_real_coverage_flow_publishes_canonical_simulation_record(
    tmp_path: Path, harness: str, trace: bool
) -> None:
    from booley.flows.sim.coverage_reference import resolve_coverage_record_reference
    from booley.flows.sim.flow import SimulateFlow
    from booley.flows.sim.request import SimRequest

    if harness == "custom":
        _write_custom_target(tmp_path)
    else:
        _write_generated_target(tmp_path, post_reset=harness == "post_reset")
    data = tmp_path / ".booley"
    (data / "config").mkdir(parents=True, exist_ok=True)
    (data / "config" / "tests.toml").write_text('[sim]\ntests = ["smoke"]\n')
    result = SimulateFlow().execute(
        SimRequest(
            target="sim",
            work_dir=tmp_path,
            coverage=True,
            trace=trace,
            report_dir=tmp_path / "reports",
        )
    )
    if trace and harness == "generated":
        # The auto-main fixture builds no waveform writer, so the requested
        # trace is honestly inconclusive (#884); the Coverage Record still
        # publishes complete evidence below.
        assert result.exit_code == 1, result.outcome
        assert result.outcome.detail["targets"]["sim"]["simulation"] == "inconclusive"
    else:
        assert result.exit_code == 0, result.outcome
    path = _coverage_record_path(tmp_path / "reports", result.outcome.detail)
    resolved = resolve_coverage_record_reference(path)
    coverage_record = resolved.loaded.coverage_record
    assert coverage_record.target.identity == "booley:smoke:coverage:1#sim"
    assert coverage_record.collection["status"] == "complete"
    assert coverage_record.evaluation["status"] == "not_requested"
    assert coverage_record.build["trace"] is trace
    assert coverage_record.points


def _prepare_cocotb_cache_project(root: Path) -> Path:
    from tests.fixtures.verilator_acceptance.flow_fixture import write_project

    write_project(root, "cocotb", "pass")
    helper = root / "project_helper.py"
    helper.write_text("EXPECTED = 42\n", encoding="utf-8")
    path = root / "test_case.py"
    original = path.read_text()
    path.write_text(
        "import json\n"
        "import os\n"
        "from pathlib import Path\n"
        "import pytest\n"
        "pytest.register_assert_rewrite('project_helper')\n"
        "import project_helper\n"
        "assert project_helper.EXPECTED == 42\n"
        "Path(os.environ['COCOTB_RESULTS_FILE']).with_name('python-imports.json').write_text(\n"
        "    json.dumps({'module': __file__, 'helper': project_helper.__file__}),\n"
        "    encoding='utf-8',\n"
        ")\n"
        + original
        + "\n"
        + original[original.index("@cocotb.test()") :].replace(
            "async def check(", "async def another("
        )
    )
    (root / ".booley/config/tests.toml").write_text('[sim]\ntests = ["check", "another"]\n')
    (root / ".gitignore").write_text("reports/\n", encoding="utf-8", newline="\n")
    run_bounded_child(["git", "init", "-q"], cwd=root, check=True)
    run_bounded_child(["git", "add", "."], cwd=root, check=True)
    run_bounded_child(
        [
            "git",
            "-c",
            "user.name=Booley Test",
            "-c",
            "user.email=booley@example.invalid",
            "commit",
            "-qm",
            "baseline",
        ],
        cwd=root,
        check=True,
    )
    return helper


def _git_status(root: Path) -> str:
    return run_bounded_child(
        ["git", "status", "--porcelain=v1", "-uall"], cwd=root, check=True
    ).stdout


def _assert_python_cache_evidence(root: Path, helper: Path) -> None:
    evidence_paths = list((root / "reports").rglob("python-imports.json"))
    assert evidence_paths
    evidence = json.loads(evidence_paths[-1].read_text(encoding="utf-8"))
    # The helper is imported through the attempt's Run View, which is removed afterwards.
    imported = Path(evidence["helper"])
    runs = BooleyPaths.for_checkout(root).path(booley_dir_parts.SIMULATION_RUNS)
    assert imported.name == helper.name
    assert imported.parent.resolve().is_relative_to(runs.resolve())
    assert not imported.parent.exists()
    assert Path(evidence["module"]).name == "test_case.py"


def _assert_two_run_coverage_record(root: Path, detail: Mapping[str, Any]) -> None:
    from booley.flows.sim.coverage_reference import resolve_coverage_record_reference

    resolved = resolve_coverage_record_reference(_coverage_record_path(root / "reports", detail))
    coverage_record = resolved.loaded.coverage_record
    assert len(coverage_record.runs) == 2
    raw = [artifact for artifact in coverage_record.artifacts if artifact.kind == "raw_native"]
    assert len({artifact.path for artifact in raw}) == 2
    assert {run.test for run in coverage_record.runs} == {"another", "check"}


@pytest.mark.parametrize("coverage", [False, True])
def test_real_cocotb_flow_uses_one_process_per_selected_test(
    tmp_path: Path, coverage: bool
) -> None:
    from booley.flows.sim.flow import SimulateFlow
    from booley.flows.sim.request import SimRequest

    root = tmp_path / "project"
    helper = _prepare_cocotb_cache_project(root)
    baseline = _git_status(root)
    result = SimulateFlow().execute(
        SimRequest(target="sim", work_dir=root, coverage=coverage, report_dir=root / "reports")
    )
    assert result.exit_code == 0, result.outcome
    assert _git_status(root) == baseline
    _assert_python_cache_evidence(root, helper)
    if coverage:
        _assert_two_run_coverage_record(root, result.outcome.detail)


def test_real_flow_preserves_all_four_build_variants(tmp_path: Path) -> None:
    import hashlib

    from tests.fixtures.verilator_acceptance.flow_fixture import write_project

    from booley.flows.sim.flow import SimulateFlow
    from booley.flows.sim.request import SimRequest

    root = tmp_path / "project"
    write_project(root, "generated", "pass")
    top = root / "top.sv"
    top.write_text(
        top.read_text().replace(
            "module top;",
            "module top; string tracefile; initial begin "
            'if ($value$plusargs("tracefile=%s", tracefile)) begin '
            "$dumpfile(tracefile); $dumpvars(0, top); end end",
        )
    )
    (root / ".booley" / "config" / "tests.toml").write_text('[sim]\ntests = ["smoke"]\n')
    previous: set[str] = set()
    for coverage, trace in [(False, False), (False, True), (True, False), (True, True)]:
        result = SimulateFlow().execute(
            SimRequest(
                target="sim",
                work_dir=root,
                coverage=coverage,
                trace=trace,
                report_dir=root / "reports",
            )
        )
        assert result.exit_code == 0, result.outcome
        binaries = {
            hashlib.sha256(path.read_bytes()).hexdigest()
            for path in root.rglob("Vtop")
            if path.is_file()
        }
        assert len(binaries) == len(previous) + 1
        assert previous.issubset(binaries)
        previous = binaries


def _add_module_sources(root: Path) -> None:
    files = {
        "unused.sv": "module unused; logic x; assign x = 1'b0; endmodule\nmodule sibling; endmodule\n",
        "parameters.sv": "parameter int VALUE = 1;\n",
        "pkg.sv": 'package decoys; string s = "module fake;"; endpackage // module comment;\n',
        "iface.sv": "interface bus_if; logic value; endinterface\n",
        "header.svh": "module included_module; endmodule\n",
        "conditional.sv": '`include "header.svh"\n`define DECL \\\nmodule macro_module; endmodule\n`DECL\n`ifdef VERILATOR\nmodule active; endmodule\n`else\nmodule inactive; endmodule\n`endif\n',
    }
    for name, text in files.items():
        (root / "rtl" / name).write_text(text)
    core = root / "counter.core"
    entries = "".join(
        f"      - rtl/{name}: {{file_type: systemVerilogSource{', is_include_file: true' if name.endswith('svh') else ''}}}\n"
        for name in files
    )
    core.write_text(core.read_text().replace("  tb:\n", entries + "  tb:\n"))


def test_real_lexical_scan_reports_unused_module_sources(tmp_path):
    from booley.flows.sim.coverage_evidence import CoverageEvidenceSession
    from booley.flows.sim.coverage_reference import (
        open_coverage_record_reference_query,
        resolve_coverage_record_reference,
    )
    from booley.flows.sim.coverage_source_gaps import source_gap_paths
    from booley.flows.sim.flow import SimulateFlow
    from booley.flows.sim.request import SimRequest

    _write_generated_target(tmp_path)
    _add_module_sources(tmp_path)
    data = tmp_path / ".booley"
    (data / "config").mkdir(parents=True, exist_ok=True)
    (data / "config" / "tests.toml").write_text('[sim]\ntests = ["smoke"]\n')
    result = SimulateFlow().execute(
        SimRequest(target="sim", work_dir=tmp_path, coverage=True, report_dir=tmp_path / "reports")
    )
    assert result.exit_code == 0, result.outcome.detail
    path = _coverage_record_path(tmp_path / "reports", result.outcome.detail)
    coverage_record = resolve_coverage_record_reference(path).loaded.coverage_record
    paths = source_gap_paths(coverage_record)
    assert paths == ("rtl/conditional.sv", "rtl/unused.sv")
    assert "RTL sources without coverage points: 2" in result.outcome.report_text
    assert "rtl/unused.sv" in result.outcome.report_text
    with open_coverage_record_reference_query(path) as resolved:
        assert CoverageEvidenceSession(resolved.query, None).query({"view": "zero_point_sources"})[
            "paths"
        ] == list(paths)
