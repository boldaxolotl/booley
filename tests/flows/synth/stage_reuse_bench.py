"""A scratch Project and a fake stage boundary for the reuse tests of synth stages.

The boundary emulates the ``sv2v``, ``yosys`` and ``openroad`` stage commands and
counts their calls, so no tool runs. Everything else (Target resolution layout,
configure, key, slot, interpretation, reporting) is the production code.
"""

from __future__ import annotations

import json
import shutil
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest

from booley.core.build_paths import work_root_for
from booley.flows.base import SubprocessResult
from booley.flows.synth import openroad_reuse
from booley.flows.synth.backends.pipeline import YOSYS_ARGV
from booley.flows.synth.backends.yosys.structure import STRUCTURE_ARGV
from booley.flows.synth.flow import AsicSynthesizeFlow
from booley.fusesoc import target_setup
from booley.targets.catalog import TargetCatalog
from booley.targets.domain import TargetHandle
from tests.adapter_call_support import adapter_call
from tests.canned_process_support import canned_command
from tests.target_test_support import install_lenient_target_catalog, make_target_handle

if TYPE_CHECKING:
    from booley.flows.base import ChildIo
    from tests.conftest import FeatureFlagHelper


TARGET = "core"
LOGICAL_TARGET = "core_logical"
SDC = (
    "# constraints for dut\n"
    "create_clock -name clk -period 4.0 [get_ports clk]\n"
    "set_input_delay 0.5 -clock clk [get_ports {d[*]}]\n"
    "set_max_fanout 50 [current_design]\n"
    "set_false_path -from [get_ports a] -to [get_ports b]\n"
    "set_load 0.1 {a b}\n"
)
LATCH_STRUCTURE = (
    "BOOLEY_LATCH_CELLS\ndut/$auto$proc_dlatch.cc:649:proc_dlatch$1\n"
    "BOOLEY_LATCH_SIGNALS\ndut/q\n"
    "Checking module dut...\nFound and reported 0 problems.\n"
    "BOOLEY_LOOPS\nFound and reported 0 problems.\n"
)
#: What ``-abc`` leaves for a logical run's Fmax: a mapped delay line.
ABC_LOG = "ABC: netlist : i/o = 2/2  and = 4  delay = 250.00 ps  lev = 3\n"
SV2V = "module dut(input clk); endmodule\n"
NETLIST = "// netlist v0\nmodule dut(input clk); wire n1; endmodule\n"
#: A structure check whose two ``check`` runs completed and found nothing.
CLEAN_STRUCTURE = (
    "BOOLEY_LATCH_CELLS\nChecking module dut...\nFound and reported 0 problems.\n"
    "BOOLEY_LOOPS\nFound and reported 0 problems.\n"
)
_REAL_CATALOG_BUILD = TargetCatalog.build
# Per-run fields: when, how long, this run's id and numbered artifact paths.
_VOLATILE_REPORT_KEYS = {
    "timestamp",
    "elapsed_s",
    "peak_rss_mb",
    "invocation_run_id",
    "cache",
    "artifacts",
    "provenance",
}


@dataclass
class Bench:
    """A scratch Project with a physical and a logical Target, and a fake boundary."""

    root: Path
    sdc: str = SDC
    netlist: str = NETLIST
    #: What sv2v writes to ``sv2v_converted.v``.
    sv2v: str = SV2V
    argv: list[str] = field(default_factory=list)
    #: Every boundary command, in order, with its timeout and child I/O.
    commands: list[list[str]] = field(default_factory=list)
    timeouts: list[int] = field(default_factory=list)
    children: list[ChildIo] = field(default_factory=list)
    openroad_calls: int = 0
    #: ``synth.ys`` and ``structure.ys`` runs.
    yosys_calls: int = 0
    structure_calls: int = 0
    #: The cell count in Yosys's reports follows ``yosys_calls``, so a reused result
    #: is visibly the producer's.
    vary_yosys: bool = False
    #: The structure report lists one latch: an unwaived design failure.
    latch: bool = False
    #: Also write ``log_abc_dut.txt``, which gives a logical run its estimated Fmax.
    abc_log: bool = False
    #: Runs in place of the structure command's write when set; may return a result.
    on_structure: Callable[[Path], SubprocessResult | None] | None = None
    #: Read the SDC in place in the Project, as an SDC the export leaves in place does.
    sdc_in_place: bool = False
    #: Runs after the sv2v stage's file writes when set.
    on_sv2v: Callable[[], None] | None = None
    #: Extra files (name -> text) the sv2v stage leaves in the build dir.
    build_extras: dict[str, str] = field(default_factory=dict)
    #: Runs after the Yosys stage's file writes when set; may return a result.
    on_yosys: Callable[[], SubprocessResult | None] | None = None
    #: Runs in place of the OpenROAD stage's file writes when set; may return a result.
    on_openroad: Callable[[Path], SubprocessResult | None] | None = None
    #: Send each stage's result through a real child process and the measured run,
    #: which writes the resource history record (the flow under run is in ``flow``).
    measured: bool = False
    flow: AsicSynthesizeFlow | None = None
    #: The frontend the resolved Target runs; the planning catalog does not see it.
    frontend: str = "sv2v"

    @property
    def lib(self) -> Path:
        return self.root / "lib"

    @property
    def slot_root(self) -> Path:
        return work_root_for(self.root, "synth", TARGET, variant="openroad_reuse")

    @property
    def yosys_slot_root(self) -> Path:
        return work_root_for(self.root, "synth", TARGET, variant="yosys_reuse")

    def enable_yosys_reuse(self, feature_flags: FeatureFlagHelper) -> None:
        feature_flags.enable(self.root / ".booley", "synth-yosys-reuse")

    def staged_sdc(self, target: str = TARGET) -> Path:
        return self._build_root(target) / "src" / "dut.sdc"

    def _build_root(self, target: str, root: Path | None = None) -> Path:
        return work_root_for(root or self.root, "synth", target) / "dut_0" / "syn"

    def resolve(self, handle: TargetHandle, **_kwargs) -> target_setup.ResolvedTarget:
        """Stage sources and SDC under the Target work root, as FuseSoC export does."""
        target = handle.selector
        build_root = self._build_root(target, handle.project_root)
        (build_root / "src").mkdir(parents=True, exist_ok=True)
        (build_root / "src" / "dut.sv").write_text("module dut(input clk); endmodule\n")
        (build_root / "src" / "dut.sdc").write_text(self.sdc)
        sdc = "src/dut.sdc"
        if self.sdc_in_place:
            sdc = str(self.root / "constraints" / "dut.sdc")
            Path(sdc).parent.mkdir(exist_ok=True)
            Path(sdc).write_text(self.sdc)
        mode = "logical" if target == LOGICAL_TARGET else "physical"
        language = "verilogSource" if self.frontend == "verilog" else "systemVerilogSource"
        return target_setup.ResolvedTarget(
            name=target,
            vlnv="::dut:0",
            toplevel="dut",
            eda_tool="yosys",
            flow_options={"tool": "yosys", "synth_mode": mode, "frontend": self.frontend},
            files=(
                target_setup.ResolvedFile(name="src/dut.sv", file_type=language),
                target_setup.ResolvedFile(name=sdc, file_type="SDC"),
            ),
            parameters={},
            build_root=build_root,
            edam_path=build_root / "dut_0.eda.yml",
        )

    def boundary(self, cmd: list[str], *, timeout: int, child: ChildIo) -> SubprocessResult:
        """Emulate a stage command, as a real measured process when ``measured``."""
        self.commands.append(cmd)
        self.timeouts.append(timeout)
        self.children.append(child)
        result = self._emulate(cmd, child.directory)
        if not self.measured or self.flow is None or result.returncode == -1:
            return result  # -1: the command never started, as the real run returns it
        real = self.flow._execute(canned_command(result))
        real.dispatched_unix = result.dispatched_unix  # the stale guard sees the bench's files
        return real

    def _emulate(self, cmd: list[str], build: Path) -> SubprocessResult:
        """Write what *cmd* leaves in the build dir."""
        # Stamped before writing: the stale guard stays active while the coarse
        # file clock cannot make this call's own writes look stale.
        dispatched = time.time() - 1
        result = None
        tool = cmd[0]
        if tuple(cmd) == STRUCTURE_ARGV:
            self.structure_calls += 1
            if self.on_structure:
                result = self.on_structure(build)
            else:
                report = LATCH_STRUCTURE if self.latch else CLEAN_STRUCTURE
                (build / "structure_dut.txt").write_text(report, encoding="utf-8")
        elif tool == "sv2v":
            (build / "sv2v.log").write_text("")
            (build / "sv2v_converted.v").write_text(self.sv2v)
            for name, text in self.build_extras.items():
                (build / name).write_text(text)
            if self.on_sv2v:
                self.on_sv2v()
        elif tool == "yosys":
            self.yosys_calls += tuple(cmd) == YOSYS_ARGV  # not the read_slang probe
            cells = 100 + (self.yosys_calls if self.vary_yosys else 0)
            for name, text in {
                "yosys.log": f"Chip area for top module '\\dut': 6400.0\nNumber of cells: {cells}\n",
                "stat_dut.txt": f"Number of cells: {cells}\nChip area for top module dut: 6400.0\n",
                "premap_check_dut.txt": "Found and reported 0 problems.\n",
                "check_dut.txt": "Found and reported 0 problems.\n",
                "synth_dut.v": self.netlist,
                "sta_dut.v": self.netlist,
            }.items():
                (build / name).write_text(text)
            if self.abc_log:
                (build / "log_abc_dut.txt").write_text(ABC_LOG)
            result = self.on_yosys() if self.on_yosys else None
        else:
            self.openroad_calls += 1
            result = self.on_openroad(build) if self.on_openroad else self._openroad(build)
        result = result or SubprocessResult(returncode=0)
        result.dispatched_unix = dispatched
        return result

    def _openroad(self, build: Path) -> SubprocessResult | None:
        timing = build / "reports" / "timing"
        if not timing.is_dir():  # the real script writes into it without creating it
            return SubprocessResult(returncode=1, stdout="no reports/timing\n")
        # Slack differs per invocation, so a reused result is visibly the producer's.
        slack = 2.0 + self.openroad_calls / 1000
        (build / "openroad.log").write_text(
            f"STA_WORST_SLACK_NS: {slack:.6f}\nSTA_REG2REG_SLACK_NS: {slack:.6f}\n"
            "STA_REG2REG_PATH: levels=2 start_Q=a start_QN= start_cell=_1_"
            " end_Q=b end_QN= end_cell=_2_\n"
            f"STA_PERCLOCK: name=clk period_ns=4.000000 wns_ns={slack:.6f} whs_ns=0.1 setup_same_clock=1\n"
            "Design area 7000 u^2 50% utilization.\n"
        )
        (build / "openroad_dut.v").write_text(self.netlist)
        (timing / "overall.rpt").write_text(f"slack {slack}\n")
        (timing / "overall.csv.rpt").write_text(f"a,b,{slack}\n")
        (timing / "hold.rpt").write_text(f"hold slack {slack}\n")
        (timing / "reg2reg.rpt").write_text(f"reg2reg slack {slack}\n")
        return None

    def run(self, *argv: str, target: str = TARGET) -> tuple[object, dict]:
        """One fresh ``booley flow synth`` invocation; returns (outcome, Target report)."""
        flow = self.flow = AsicSynthesizeFlow()
        adapter_call(flow).parse_args(
            [
                "--target",
                target,
                "--work-dir",
                str(self.root),
                "--report-dir",
                str(self.root / "reports"),
                *self.argv,
                *argv,
            ]
        )
        # `_execute_boundary` is the faked Sandbox boundary (no OpenROAD on test
        # hosts). `_run` rather than `execute_cli`: the CLI's Job admission sets the
        # host's thread share, which the thread-share test below must control.
        with patch.object(flow, "_execute_boundary", side_effect=self.boundary):
            outcome = flow._run()
        saved = json.loads((self.root / "reports" / f"synth_{target}.json").read_text())
        return outcome, saved["implementation"]

    @staticmethod
    def cache(report: dict) -> dict:
        """The ``cache`` entries of a run's ``implementation`` object; ``null`` means no reuse."""
        return report["cache"] or {}

    def run_fresh(self, *argv: str) -> tuple[object, dict]:
        """Run and assert OpenROAD ran and nothing was reused."""
        before = self.openroad_calls
        outcome, report = self.run(*argv)
        assert self.openroad_calls == before + 1
        assert "openroad_reuse" not in self.cache(report)
        return outcome, report

    def run_yosys_fresh(self, *argv: str, **kwargs: str) -> tuple[object, dict]:
        """Run and assert Yosys and its structure check ran and nothing was reused."""
        yosys, structure = self.yosys_calls, self.structure_calls
        outcome, report = self.run(*argv, **kwargs)
        assert (self.yosys_calls, self.structure_calls) == (yosys + 1, structure + 1)
        assert "yosys_reuse" not in self.cache(report)
        return outcome, report

    def run_yosys_hit(self, *argv: str, **kwargs: str) -> tuple[object, dict]:
        """Run and assert Yosys and its structure check were reused."""
        yosys, structure = self.yosys_calls, self.structure_calls
        outcome, report = self.run(*argv, **kwargs)
        assert (self.yosys_calls, self.structure_calls) == (yosys, structure)
        assert "yosys_reuse" in self.cache(report)
        return outcome, report

    def run_hit(self) -> tuple[object, dict]:
        """Run and assert OpenROAD was reused."""
        before = self.openroad_calls
        outcome, report = self.run()
        assert self.openroad_calls == before
        assert "openroad_reuse" in self.cache(report)
        return outcome, report


_IMAGE_VALUES = {
    "BOOLEY_PAYLOAD_FINGERPRINT": "payload-1",
    "BOOLEY_VERSION": "1.0.0",
    "BOOLEY_SOURCE_REVISION": "abc123",
    "BOOLEY_SANDBOX_FLAVOR": "full",
}


def make_bench(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Bench:
    """A scratch Project, the fake tools on ``PATH`` and the Sandbox image environment."""
    bench = Bench(root=tmp_path)
    for path, text in {
        "cell/lib/NangateOpenCellLibrary_typical_ccs.lib": "library (nangate) {}\n",
        "nangate45/Nangate45_tech.lef": "VERSION 5.8 ;\n",
        "nangate45/Nangate45_stdcell.lef": "MACRO INV_X1\n",
        "nangate45/Nangate45.rc": "# rc\nset_layer_rc -layer metal1 -resistance 5.432e-03\n",
    }.items():
        (bench.lib / path).parent.mkdir(parents=True, exist_ok=True)
        (bench.lib / path).write_text(text)
    # A real ELF stands in for openroad, so ldd and -version succeed; it never runs a stage.
    (tmp_path / "bin").mkdir()
    shutil.copyfile(
        Path(shutil.which("true") or "/bin/true").resolve(), tmp_path / "bin" / "openroad"
    )
    (tmp_path / "bin" / "openroad").chmod(0o755)
    (tmp_path / "bin" / "sv2v").write_text("#!/bin/sh\n")  # found on PATH, never run
    (tmp_path / "bin" / "sv2v").chmod(0o755)
    for name in ("yosys", "yosys-abc"):  # ELF copies: identity runs them, no stage does
        shutil.copyfile(
            Path(shutil.which("true") or "/bin/true").resolve(), tmp_path / "bin" / name
        )
        (tmp_path / "bin" / name).chmod(0o755)
    (tmp_path / "share" / "yosys").mkdir(parents=True)
    (tmp_path / "share" / "yosys" / "techmap.v").write_text("module _techmap; endmodule\n")
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}:/usr/bin:/bin")
    monkeypatch.setenv("PRJ_LIB_DIR", str(bench.lib))
    monkeypatch.setenv("BOOLEY_CONTAINER", "1")
    monkeypatch.delenv("BOOLEY_IMAGE_BUILT_AT", raising=False)
    for name, value in _IMAGE_VALUES.items():
        monkeypatch.setenv(name, value)
    (tmp_path / "dpkg-status").write_text("Package: base\n")
    monkeypatch.setattr(  # boundary: the Sandbox's package database
        openroad_reuse, "_DPKG_STATUS", tmp_path / "dpkg-status", raising=False
    )
    for name in ("BOOLEY_RUN_ID", "LD_PRELOAD", "LD_AUDIT", "RSZ_MT_SLEW_BIAS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("BOOLEY_STATE_FILE", str(tmp_path / "state.json"))
    install_lenient_target_catalog(
        monkeypatch,
        real_catalog_build=_REAL_CATALOG_BUILD,
        fallback_handle=lambda root, selector: make_target_handle(
            root, selector, flow="generic", eda_tool="yosys", drivable_by=("synth",)
        ),
    )
    # The public handle resolver is the seam where Target resolution is faked.
    monkeypatch.setattr(target_setup, "resolve_target_handle", bench.resolve)
    return bench


def without_volatile(value: object) -> object:
    """*value* with every per-run field removed, at any depth."""
    if not isinstance(value, dict):
        return value
    return {k: without_volatile(v) for k, v in value.items() if k not in _VOLATILE_REPORT_KEYS}
