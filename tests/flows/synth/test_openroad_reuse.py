"""OpenROAD reuse in physical synth (#2473), driven through the real configure half.

The boundary is faked: it emulates the ``sv2v``, ``yosys`` and ``openroad``
stage commands and counts OpenROAD invocations, so OpenROAD never runs. Everything
else (Target resolution layout, configure, key, slot, interpretation,
reporting) is the production code.
"""

from __future__ import annotations

import gzip
import json
import os
import shutil
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import pytest

import booley
from booley.core.build_paths import work_root_for
from booley.flows.base import SubprocessResult
from booley.flows.builtin_cli import parse_request
from booley.flows.reservation_phases import ReservationShrinker
from booley.flows.synth import openroad_reuse
from booley.flows.synth.backends import pipeline
from booley.flows.synth.backends.yosys.structure import STRUCTURE_ARGV
from booley.flows.synth.flow import AsicSynthesizeFlow
from booley.fusesoc import target_setup
from booley.mcp.base import EXIT_SUCCESS
from booley.mcp.flow_adapter import flow_schema
from booley.targets.catalog import TargetCatalog
from booley.targets.domain import TargetHandle
from tests.adapter_call_support import adapter_call
from tests.canned_process_support import canned_command
from tests.target_test_support import install_lenient_target_catalog, make_target_handle

if TYPE_CHECKING:
    from booley.flows.base import ChildIo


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
    "openroad_reuse",
    "run_evidence",
    "artifacts",
    "provenance",
}


@dataclass
class Bench:
    """A scratch Project with a physical and a logical Target, and a fake boundary."""

    root: Path
    sdc: str = SDC
    netlist: str = NETLIST
    argv: list[str] = field(default_factory=list)
    #: Every boundary command, in order, with its timeout and child I/O.
    commands: list[list[str]] = field(default_factory=list)
    timeouts: list[int] = field(default_factory=list)
    children: list[ChildIo] = field(default_factory=list)
    openroad_calls: int = 0
    #: Read the SDC in place in the Project, as an SDC the export leaves in place does.
    sdc_in_place: bool = False
    #: Runs after the sv2v stage's file writes when set.
    on_sv2v: Callable[[], None] | None = None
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

    def staged_sdc(self, target: str = TARGET) -> Path:
        return self._build_root(target) / "src" / "dut.sdc"

    def _build_root(self, target: str) -> Path:
        return work_root_for(self.root, "synth", target) / "dut_0" / "syn"

    def resolve(self, handle: TargetHandle, **_kwargs) -> target_setup.ResolvedTarget:
        """Stage sources and SDC under the Target work root, as FuseSoC export does."""
        target = handle.selector
        build_root = self._build_root(target)
        (build_root / "src").mkdir(parents=True, exist_ok=True)
        (build_root / "src" / "dut.sv").write_text("module dut(input clk); endmodule\n")
        self.staged_sdc(target).write_text(self.sdc)
        sdc = "src/dut.sdc"
        if self.sdc_in_place:
            sdc = str(self.root / "constraints" / "dut.sdc")
            Path(sdc).parent.mkdir(exist_ok=True)
            Path(sdc).write_text(self.sdc)
        mode = "logical" if target == LOGICAL_TARGET else "physical"
        return target_setup.ResolvedTarget(
            name=target,
            vlnv="::dut:0",
            toplevel="dut",
            eda_tool="yosys",
            flow_options={"tool": "yosys", "synth_mode": mode, "frontend": self.frontend},
            files=(
                target_setup.ResolvedFile(name="src/dut.sv", file_type="systemVerilogSource"),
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
            (build / "structure_dut.txt").write_text(CLEAN_STRUCTURE, encoding="utf-8")
        elif tool == "sv2v":
            (build / "sv2v.log").write_text("")
            (build / "sv2v_converted.v").write_text("module dut(input clk); endmodule\n")
            if self.on_sv2v:
                self.on_sv2v()
        elif tool == "yosys":
            for name, text in {
                "yosys.log": "Chip area for top module '\\dut': 6400.0\nNumber of cells: 100\n",
                "stat_dut.txt": "Number of cells: 100\nChip area for top module dut: 6400.0\n",
                "premap_check_dut.txt": "Found and reported 0 problems.\n",
                "check_dut.txt": "Found and reported 0 problems.\n",
                "synth_dut.v": self.netlist,
                "sta_dut.v": self.netlist,
            }.items():
                (build / name).write_text(text)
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
            f"STA_WORST_SLACK_NS: {slack:.6f}\n"
            f"STA_PERCLOCK: name=clk period_ns=4.000000 wns_ns={slack:.6f} whs_ns=0.1 setup_same_clock=1\n"
            "Design area 7000 u^2 50% utilization.\n"
        )
        (build / "openroad_dut.v").write_text(self.netlist)
        (timing / "overall.rpt").write_text(f"slack {slack}\n")
        (timing / "overall.csv.rpt").write_text(f"a,b,{slack}\n")
        (timing / "hold.rpt").write_text(f"hold slack {slack}\n")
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
        report = json.loads((self.root / "reports" / f"synth_{target}.json").read_text())
        return outcome, report

    def run_fresh(self, *argv: str) -> tuple[object, dict]:
        """Run and assert OpenROAD ran and nothing was reused."""
        before = self.openroad_calls
        outcome, report = self.run(*argv)
        assert self.openroad_calls == before + 1
        assert "openroad_reuse" not in report
        return outcome, report

    def run_hit(self) -> tuple[object, dict]:
        """Run and assert OpenROAD was reused."""
        before = self.openroad_calls
        outcome, report = self.run()
        assert self.openroad_calls == before
        assert "openroad_reuse" in report
        return outcome, report


@pytest.fixture()
def bench(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Bench:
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
    for name in ("sv2v", "yosys"):  # found on PATH, never run
        (tmp_path / "bin" / name).write_text("#!/bin/sh\n")
        (tmp_path / "bin" / name).chmod(0o755)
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


def _without_volatile(value: object) -> object:
    """*value* with every per-run field removed, at any depth."""
    if not isinstance(value, dict):
        return value
    return {k: _without_volatile(v) for k, v in value.items() if k not in _VOLATILE_REPORT_KEYS}


def test_openroad_gets_the_job_thread_share_without_changing_the_reuse_key(bench: Bench) -> None:
    from booley.flows.memory_admission import fixed_job_threads

    plain = ["openroad", "-no_init", "-exit", "run_openroad.tcl"]
    bench.run_fresh()
    assert [cmd[0] for cmd in bench.commands] == ["sv2v", "yosys", "yosys", "openroad"]
    assert bench.commands[1:] == [["yosys", "-s", "synth.ys"], [*STRUCTURE_ARGV], plain]
    build = work_root_for(bench.root, "synth", TARGET) / "synth"
    assert [(c.directory, c.log) for c in bench.children] == [
        (build, build / f"{log}.log") for log in ("sv2v", "yosys", "structure", "openroad")
    ]
    # Only Yosys runs under its own short TMPDIR.
    assert [sorted(c.env) for c in bench.children] == [[], ["TMPDIR"], ["TMPDIR"], []]
    assert bench.timeouts[0] > max(bench.timeouts[1:])  # the stages share one budget

    bench.commands.clear()
    with fixed_job_threads(2):
        bench.run_fresh("--no-cache")
    assert bench.commands[3] == ["openroad", "-threads", "2", *plain[1:]]

    # The slot stored at 2 threads (and the none before) matches at 8: same key.
    with fixed_job_threads(8):
        bench.run_hit()


def test_unchanged_rerun_reuses_openroad_with_producer_label(bench: Bench) -> None:
    _, first = bench.run_fresh()
    outcome, second = bench.run_hit()

    producer = first["run_evidence"]["run_id"]
    assert _without_volatile(second) == _without_volatile(first)
    assert second["openroad_reuse"]["producer_run_id"] == producer
    assert second["run_evidence"]["run_id"] != producer
    assert outcome.detail[TARGET]["openroad_reuse"]["producer_run_id"] == producer
    assert f"REUSED -- OpenROAD results reused from run {producer}" in outcome.report_text
    run_log = work_root_for(bench.root, "synth", TARGET) / "run.log"
    assert f"BOOLEY_OPENROAD_REUSED: run_id={producer}" in run_log.read_text()
    assert (bench.root / second["artifacts"]["timing"] / "hold.rpt").read_text() == (
        bench.root / first["artifacts"]["timing"] / "hold.rpt"
    ).read_text()


_IMAGE_VALUES = {
    "BOOLEY_PAYLOAD_FINGERPRINT": "payload-1",
    "BOOLEY_VERSION": "1.0.0",
    "BOOLEY_SOURCE_REVISION": "abc123",
    "BOOLEY_SANDBOX_FLAVOR": "full",
}


def _append(path: Path, text: str) -> None:
    path.write_text(path.read_text() + text)


_KEYED_CHANGES: dict[str, Callable[[Bench, pytest.MonkeyPatch], None]] = {
    "netlist": lambda b, _: setattr(b, "netlist", NETLIST.replace("v0", "v1")),
    "script": lambda b, _: b.argv.extend(["--utilization-pct", "33"]),
    "tech_lef": lambda b, _: _append(b.lib / "nangate45/Nangate45_tech.lef", "#"),
    "stdcell_lef": lambda b, _: _append(b.lib / "nangate45/Nangate45_stdcell.lef", "#"),
    "liberty": lambda b, _: _append(
        b.lib / "cell/lib/NangateOpenCellLibrary_typical_ccs.lib", " "
    ),
    "wire_rc": lambda b, _: _append(b.lib / "nangate45/Nangate45.rc", "# changed\n"),
    "sdc_content": lambda b, _: setattr(b, "sdc", SDC.replace("4.0", "5.0")),
    "openroad_binary": lambda b, _: _append_bytes(b.root / "bin" / "openroad", b"\0"),
    "package_inventory": lambda b, _: _append(b.root / "dpkg-status", "Package: extra\n"),
    "payload_fingerprint": lambda _, mp: mp.setenv("BOOLEY_PAYLOAD_FINGERPRINT", "payload-2"),
    "image_version": lambda _, mp: mp.setenv("BOOLEY_VERSION", "1.0.1"),
    "revision": lambda _, mp: mp.setenv("BOOLEY_SOURCE_REVISION", "def456"),
    "flavor": lambda _, mp: mp.setenv("BOOLEY_SANDBOX_FLAVOR", "slim"),
    "booley_version": lambda _, mp: mp.setattr(booley, "__version__", "0.0.0+changed"),
    "environment": lambda _, mp: mp.setenv("RSZ_MT_SLEW_BIAS", "1"),
    "invocation": lambda _, mp: mp.setattr(  # the command is a constant: no input changes it
        pipeline, "OPENROAD_ARGV", (*pipeline.OPENROAD_ARGV, "-no_splash")
    ),
}


def _append_bytes(path: Path, data: bytes) -> None:
    path.write_bytes(path.read_bytes() + data)


@pytest.mark.parametrize("change", sorted(_KEYED_CHANGES))
def test_changing_one_keyed_input_misses(
    bench: Bench, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    bench.run_fresh()
    bench.run_hit()

    _KEYED_CHANGES[change](bench, monkeypatch)

    bench.run_fresh()
    bench.run_hit()


def test_make_environment_is_not_keyed(bench: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    """No make runs between Booley and OpenROAD, so its variables reach no result."""
    bench.run_fresh()
    for name in ("MAKEFLAGS", "MAKEFILES", "GNUMAKEFLAGS", "MFLAGS"):
        monkeypatch.setenv(name, "-j4")
    bench.run_hit()


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("BOOLEY_CONTAINER", None),
        ("BOOLEY_PAYLOAD_FINGERPRINT", ""),
        ("BOOLEY_PAYLOAD_FINGERPRINT", "unknown"),
        ("BOOLEY_VERSION", ""),
        ("BOOLEY_VERSION", "unknown"),
    ],
    ids=[
        "outside_sandbox",
        "payload_empty",
        "payload_unknown",
        "version_empty",
        "version_unknown",
    ],
)
def test_unidentifiable_sandbox_never_reuses(
    bench: Bench, monkeypatch: pytest.MonkeyPatch, name: str, value: str | None
) -> None:
    monkeypatch.setenv("BOOLEY_IMAGE_BUILT_AT", "2026-11-01T00:00:00Z")  # ignored, never trusted
    if value is None:
        monkeypatch.delenv(name)
    else:
        monkeypatch.setenv(name, value)

    bench.run_fresh()
    bench.run_fresh()
    assert not (bench.slot_root / "slot.json").exists()


_UNPROVABLE_SDC_LINES = {
    "source": "[ source other.sdc]",
    "unbraced_expr_x5b": "set_max_delay [expr \\x5bsource f\\x5d] -to a",
    "set_auto_path": "set auto_path [list /tmp]",
    "brace_close_in_comment": "set_load 1 {a}#}",
    "proc": "proc f {} {source other.sdc}",
    "env": "create_clock -period [array get env] clk",
    "rand": "create_clock -period [expr {rand()}] clk",
    "unbraced_expr": "create_clock -period [expr 1+2] clk",
    "semicolon": "create_clock -period 4 clk; source other.sdc",
    "nested_bracket": "set_false_path -from [get_ports [source other.sdc]]",
    "dollar_substitution": "create_clock -period $p clk",
    "non_getter_bracket": "set_load 1 [open other.sdc]",
    "unbraced_bus_index": "set_false_path -from [get_ports d[3]]",
    "backslash_continuation": "set_load 1 \\\n[source other.sdc]",
    "formfeed_comment": "# a\f[source other.sdc]",
    "bare_cr": "# a\r[source other.sdc]",
    "nbsp_comment": "\u00a0# [source other.sdc]",
}


_LIBERTY = "cell/lib/NangateOpenCellLibrary_typical_ccs.lib"
_UNPROVABLE_OTHER: dict[str, Callable[[Bench, pytest.MonkeyPatch], None]] = {
    "liberty_include_file": lambda b, _: _append(b.lib / _LIBERTY, "include_file(x);"),
    "liberty_gzip": lambda b, _: (b.lib / _LIBERTY).write_bytes(gzip.compress(b"library(x){}")),
    "relative_path_entry": lambda b, mp: mp.setenv("PATH", f".:{b.root / 'bin'}:/usr/bin:/bin"),
}


@pytest.mark.parametrize("construct", [*sorted(_UNPROVABLE_SDC_LINES), *sorted(_UNPROVABLE_OTHER)])
def test_unprovable_tcl_never_reuses(
    bench: Bench, monkeypatch: pytest.MonkeyPatch, construct: str
) -> None:
    bench.run_fresh()
    bench.run_hit()  # the control SDC (comment, bus bits, brace-list, two getters) reuses

    if construct in _UNPROVABLE_OTHER:
        _UNPROVABLE_OTHER[construct](bench, monkeypatch)
    else:
        bench.sdc = SDC + _UNPROVABLE_SDC_LINES[construct] + "\n"

    bench.run_fresh()
    bench.run_fresh()
    assert not (bench.slot_root / "slot.json").exists()


def test_sdc_read_in_place_reuses(bench: Bench) -> None:
    bench.sdc_in_place = True
    bench.run_fresh()
    bench.run_hit()

    bench.sdc = SDC.replace("4.0", "5.0")

    bench.run_fresh()


def test_project_sdc_edit_during_openroad_cannot_reach_it(bench: Bench) -> None:
    bench.run_fresh()

    def edit_project_sdc(build: Path) -> None:
        bench.sdc = SDC.replace("4.0", "6.0")
        bench.staged_sdc().write_text(bench.sdc)  # OpenROAD reads its own copy
        bench._openroad(build)

    bench.on_openroad = edit_project_sdc
    bench.run("--no-cache")
    bench.on_openroad = None

    assert (bench.slot_root / "slot.json").exists()  # stored under the bytes OpenROAD read
    bench.run_fresh()  # the edited SDC is a new input
    bench.run_hit()


def test_sdc_left_in_place_never_reuses(bench: Bench) -> None:
    """An SDC outside the grammar at configure stays in place; making it plain later declines."""
    bench.sdc_in_place = True
    bench.sdc = SDC + "create_clock -period $p clk\n"
    in_place = bench.root / "constraints" / "dut.sdc"

    def plain_again() -> None:  # before the key is computed
        in_place.write_text(SDC)

    bench.on_yosys = plain_again

    bench.run_fresh()
    bench.run_fresh()
    assert not (bench.slot_root / "slot.json").exists()


def test_internal_name_only_netlist_change_misses(bench: Bench) -> None:
    bench.run_fresh()
    bench.run_hit()

    bench.netlist = NETLIST.replace("n1", "n9")

    bench.run_fresh()


def _fail(returncode: int = 1, *, timed_out: bool = False) -> Callable[[Path], SubprocessResult]:
    return lambda _build: SubprocessResult(returncode=returncode, timed_out=timed_out)


def _interrupt(_build: Path) -> SubprocessResult:
    raise KeyboardInterrupt


@pytest.mark.parametrize(
    "stage",
    [_fail(), _fail(-1, timed_out=True), _interrupt],
    ids=["failed", "timed_out", "interrupted"],
)
def test_unfinished_openroad_stage_leaves_no_hittable_slot(
    bench: Bench, stage: Callable[[Path], SubprocessResult]
) -> None:
    bench.run_fresh()
    bench.run_hit()

    bench.on_openroad = stage
    if stage is _interrupt:
        with pytest.raises(KeyboardInterrupt):
            bench.run("--no-cache")
    else:
        bench.run("--no-cache")
    bench.on_openroad = None

    bench.run_fresh()
    bench.run_hit()


def _damage_slot(bench: Bench, damage: str) -> None:
    if damage == "missing_slot":
        shutil.rmtree(bench.slot_root)
    elif damage == "corrupt_manifest":
        (bench.slot_root / "slot.json").write_text("{")
    else:
        next(bench.slot_root.glob("gen-*/reports/timing/overall.rpt")).unlink()


@pytest.mark.parametrize("damage", ["missing_slot", "corrupt_manifest", "missing_file"])
def test_unusable_slot_is_a_fresh_run(bench: Bench, damage: str) -> None:
    bench.run_fresh()
    _damage_slot(bench, damage)

    outcome, report = bench.run_fresh()

    assert outcome.exit_code == EXIT_SUCCESS
    assert report["infra_error"] == ""
    bench.run_hit()


def test_input_change_during_openroad_stores_nothing(bench: Bench) -> None:
    bench.run_fresh()
    bench.run_hit()

    def edit_sdc_mid_run(build: Path) -> None:
        # The SDC copy OpenROAD reads (configure stages it in the build dir).
        (build / "sdc" / "0_dut.sdc").write_text(SDC.replace("4.0", "6.0"))
        bench._openroad(build)

    bench.on_openroad = edit_sdc_mid_run
    bench.run("--no-cache")
    bench.on_openroad = None

    assert not (bench.slot_root / "slot.json").exists()
    bench.run_fresh()
    bench.run_hit()


@pytest.mark.parametrize("case", ["fresh_run", "mismatched_slot"])
def test_stale_guard_still_rejects_old_openroad_outputs(bench: Bench, case: str) -> None:
    bench.run_fresh()
    bench.run_hit()
    # Keep the slot's outputs: the slot itself is invalidated before OpenROAD runs.
    old_outputs = bench.root / "old-outputs"
    shutil.copytree(next(bench.slot_root.glob("gen-*")), old_outputs)

    def leave_old_outputs(build: Path) -> SubprocessResult:
        for source in (p for p in old_outputs.rglob("*") if p.is_file()):
            destination = build / source.relative_to(old_outputs)
            shutil.copyfile(source, destination)
            os.utime(destination, (100, 100))  # older than this run's dispatch
        return SubprocessResult(returncode=0)

    bench.on_openroad = leave_old_outputs
    if case == "fresh_run":
        _, report = bench.run("--no-cache")
    else:
        bench.sdc = SDC.replace("4.0", "5.0")
        _, report = bench.run()

    assert "openroad_reuse" not in report
    assert report["timing_complete"] is False
    assert report["ppa_complete"] is False
    assert report["termination"] == "infrastructure_error"
    assert not (bench.slot_root / "slot.json").exists()


@pytest.mark.parametrize("surface", ["cli", "mcp"])
def test_no_cache_runs_and_refreshes_slot(bench: Bench, surface: str) -> None:
    _, first = bench.run_fresh()
    bench.run_hit()
    if surface == "cli":
        argv = ["--target", TARGET, "--no-cache"]
        assert parse_request(AsicSynthesizeFlow(), argv).no_cache is True
    else:
        assert flow_schema(AsicSynthesizeFlow())["properties"]["no_cache"]["type"] == "boolean"
        from booley.mcp._endpoint_dispatch import params_to_argv

        # `params_to_argv` is the MCP server's argv builder; no public entry
        # reaches it below the transport.
        argv = params_to_argv({"target": TARGET, "no_cache": True})
    assert "--no-cache" in argv

    _, refreshed = bench.run_fresh("--no-cache")
    _, reused = bench.run_hit()

    producer = refreshed["run_evidence"]["run_id"]
    assert producer != first["run_evidence"]["run_id"]
    assert reused["openroad_reuse"]["producer_run_id"] == producer


def test_screening_run_stops_after_yosys_and_keeps_the_openroad_slot(bench: Bench) -> None:
    from booley.mcp._endpoint_dispatch import params_to_argv

    _, physical = bench.run_fresh()
    slot = {p: p.read_bytes() for p in sorted(bench.slot_root.rglob("*")) if p.is_file()}
    assert slot

    # The MCP schema offers the mode and its argv reaches the CLI parser.
    properties = flow_schema(AsicSynthesizeFlow())["properties"]
    assert set(properties["synth_mode"]["enum"]) == {"logical", "physical"}
    argv = params_to_argv({"target": TARGET, "synth_mode": "logical"})
    assert argv[argv.index("--synth-mode") + 1] == "logical"
    assert parse_request(AsicSynthesizeFlow(), argv).synth_mode == "logical"

    calls = bench.openroad_calls
    bench.commands.clear()
    outcome, screen = bench.run("--synth-mode", "logical")

    assert bench.openroad_calls == calls
    assert "openroad" not in [cmd[0] for cmd in bench.commands]
    assert screen["synth_mode"] == "logical"
    assert screen["area_source"] == "yosys_mapped"
    override = {"declared": "physical", "effective": "logical"}
    assert screen["synth_mode_override"] == override
    recipe = screen["implementation"]["recipe"]
    assert recipe["snapshot"]["synth_mode_override"] == override
    assert recipe["fingerprint"] != physical["implementation"]["recipe"]["fingerprint"]
    assert screen["run_evidence"]["recipe_sha256"] != physical["run_evidence"]["recipe_sha256"]
    assert "logical estimate" in outcome.report_text
    assert "OVERRIDE" in outcome.report_text
    assert "openroad_reuse" not in screen
    assert slot == {p: p.read_bytes() for p in sorted(bench.slot_root.rglob("*")) if p.is_file()}

    _, hit = bench.run_hit()
    assert hit["openroad_reuse"]["producer_run_id"] == physical["run_evidence"]["run_id"]


def test_logical_mode_creates_no_slot_and_never_reports_reuse(bench: Bench) -> None:
    bench.run_fresh()
    bench.run_hit()

    for _ in range(2):
        outcome, report = bench.run(target=LOGICAL_TARGET)
        assert "openroad_reuse" not in report
        assert "REUSED" not in outcome.report_text
    assert not work_root_for(
        bench.root, "synth", LOGICAL_TARGET, variant="openroad_reuse"
    ).exists()


# History in MiB; with the estimate margin of 1.25 the phases reserve 2500 / 500 / 125.
_PHASE_HISTORY = {
    "core": {"sv2v": 40, "yosys": 800, "openroad": 2000, "synth": 2000},
    "core2": {"sv2v": 40, "yosys": 400, "openroad": 100, "synth": 600},
}


class _RecordingShrinker(ReservationShrinker):
    """Records the held reservation after every reported end, and whether core reused OpenROAD yet."""

    def __init__(self, *args: object, run_log: Path, held: Callable[[], float]) -> None:
        super().__init__(*args)  # type: ignore[arg-type]
        self._run_log = run_log
        self._held = held
        self.ends: list[tuple[str, str, float, bool]] = []

    def phase_ended(self, target: str, phase: str, tests: object = ()) -> None:
        super().phase_ended(target, phase, tests)  # type: ignore[arg-type]
        reused = self._run_log.is_file() and "BOOLEY_OPENROAD_REUSED" in self._run_log.read_text()
        self.ends.append((target, phase, self._held(), reused))


def _phase_history(frontend: str) -> list[dict[str, object]]:
    """``_PHASE_HISTORY`` as records; a slang Target never measured an sv2v phase."""
    return [
        {
            "key": {"target": target, "phase": phase, "flags": [], "test_run": ""},
            "peak_memory_mb": peak,
            "wall_s": 1.0,
        }
        for target, phases in _PHASE_HISTORY.items()
        for phase, peak in phases.items()
        if (frontend, phase) != ("slang", "sv2v")
    ]


# "slang" plans sv2v but runs without it, as a --baseline Job may: until core2's Yosys ends,
# the skipped phase holds the whole command's estimate (750). Its first command of each
# Target is the read_slang check.
@pytest.mark.parametrize(
    ("scenario", "first", "core2_start"),
    [("reuse", "sv2v", 500.0), ("yosys_fails", "sv2v", 500.0), ("slang", "yosys", 750.0)],
    ids=["reuse", "yosys_fails", "slang"],
)
def test_reservation_follows_the_synthesis_phases(
    bench: Bench, scenario: str, first: str, core2_start: float
) -> None:
    """A synthesis Job holds each tool's estimate and drops it as the tool, or its Target, ends."""
    from booley.flows import reservation_phases
    from booley.flows.memory_admission import plan_memory_claim
    from booley.runtime import job_slots
    from tests.test_job_slots import FakeWorld, make_store, spawn

    bench.frontend = "slang" if scenario == "slang" else "sv2v"
    bench.run_fresh()  # core's OpenROAD slot now matches a rerun
    flow = AsicSynthesizeFlow()
    adapter_call(flow).parse_args(
        [
            "--target",
            f"{TARGET},core2",
            "--work-dir",
            str(bench.root),
            "--report-dir",
            str(bench.root / "r"),
        ]
    )
    requests = flow.memory_job_requests(
        tuple(TargetCatalog.build(bench.root).select(t) for t in (TARGET, "core2"))
    )
    plan = plan_memory_claim(requests, _phase_history(bench.frontend), 10_000.0, None)
    assert plan.claim.reservation_mb == 2500.0

    world = FakeWorld()
    store = make_store(bench.root / "slots", world)
    spawn(world, 101)
    token = store.submit(job_slots.CLASS_MEMORY, pid=101, memory=plan.claim)
    assert store.refresh(token).state == job_slots.HOLDING

    def held() -> float:
        (mine,) = (t for t in store.observe(job_slots.CLASS_MEMORY)[0] if t.pid == token.pid)
        assert mine.memory is not None
        assert mine.memory.reservation_mb is not None
        return mine.memory.reservation_mb

    shrinker = _RecordingShrinker(
        reservation_phases.PhasePlan(plan.phases, plan.claim.reservation_mb),
        store,
        token,
        run_log=work_root_for(bench.root, "synth", TARGET) / "run.log",
        held=held,
    )
    #: The reservation and the phases ended as each command starts.
    dispatched: list[tuple[float, list[str]]] = []

    def boundary(cmd: list[str], **kwargs: Any) -> SubprocessResult:
        dispatched.append((held(), [end[1] for end in shrinker.ends]))
        return bench.boundary(cmd, **kwargs)

    yosys_runs: list[None] = []

    def fail_core_yosys() -> SubprocessResult | None:
        yosys_runs.append(None)
        if len(yosys_runs) == 1:  # core runs first
            return SubprocessResult(returncode=1)
        return None

    if scenario == "yosys_fails":
        bench.on_yosys = fail_core_yosys
    with (
        reservation_phases.shrinking(shrinker),
        patch.object(flow, "_execute_boundary", side_effect=boundary),
    ):
        flow._run()

    # core's commands up to its structure check (none after a failed Yosys), then (core's
    # OpenROAD ended at the reuse, or never ran) core2's four.
    core = [first, "yosys", *["yosys"] * (scenario != "yosys_fails")]
    assert [held for held, _ in dispatched] == [2500.0] * len(core) + [core2_start] * 3 + [125.0]
    assert [cmd[0] for cmd in bench.commands[4:]] == [*core, first, "yosys", "yosys", "openroad"]
    # A run sv2v leaves the reservation before Yosys runs.
    assert ("sv2v" in dispatched[1][1]) == (first == "sv2v")
    if scenario == "reuse":
        # The OpenROAD phase ends at the reuse, before the restored results are interpreted.
        reuse_end = next(e for e in shrinker.ends if e[:2] == (TARGET, "openroad"))
        assert reuse_end[2:] == (500.0, False)


def _edit_stage_files(bench: Bench, **files: str | None) -> None:
    """Append each text to a stage file; a ``None`` text removes the file.

    ``sv2v_converted.v`` is edited as sv2v ends, every other file as Yosys ends.
    """

    def write() -> None:
        for name, text in files.items():
            path = bench.children[-1].directory / name
            if text is None:
                path.unlink()
                continue
            with path.open("a", encoding="utf-8") as out:
                out.write(text)

    if "sv2v_converted.v" in files:
        bench.on_sv2v = write
    else:
        bench.on_yosys = write


_NONZERO_THEN_ZERO = ["exit_nonzero", "exit_zero"]
_CONFLICTING_DRIVERS = (
    "Warning: multiple conflicting drivers for dut.sig:\n"
    "    port Q[0] of cell $procdff$1 ($dff)\n"
    "Found and reported 1 problem.\n"
)


@pytest.mark.parametrize(
    ("target", "files", "openroad_exit", "outcomes"),
    # The structure check's record keeps its own exit and is written as it ends: second.
    [
        (LOGICAL_TARGET, {"yosys.log": "ERROR: boom\n"}, 0, ["exit_zero"] * 2 + ["exit_nonzero"]),
        (TARGET, {"yosys.log": "ERROR: boom\n"}, None, ["exit_zero"] * 2 + _NONZERO_THEN_ZERO),
        (
            TARGET,
            {"check_dut.txt": _CONFLICTING_DRIVERS},
            None,
            ["exit_zero"] * 2 + _NONZERO_THEN_ZERO,
        ),
        (TARGET, {"sv2v_converted.v": None}, None, ["exit_nonzero"]),
        (TARGET, {}, -1, ["exit_zero"] * 3),
        (TARGET, {}, 1, ["exit_zero"] * 3 + ["exit_nonzero"]),
    ],
    ids=[
        "logical",
        "physical-yosys-log",
        "physical-structural",
        "physical-sv2v-output-missing",
        "physical-openroad-not-started",
        "physical-openroad-fails",
    ],
)
def test_synth_record_outcome_follows_the_failing_stage(
    bench: Bench,
    tmp_path: Path,
    target: str,
    files: dict[str, str | None],
    openroad_exit: int | None,
    outcomes: list[str],
) -> None:
    from booley.runtime import resource_history

    bench.measured = True
    _edit_stage_files(bench, **files)
    if openroad_exit is not None:  # -1: it never starts
        bench.on_openroad = lambda _build: SubprocessResult(returncode=openroad_exit)

    bench.run(target=target)

    records = resource_history.load_records(tmp_path)
    assert [r["outcome"] for r in records if r["key"]["phase"] == "synth"] == outcomes


def test_slot_and_identity_serve_another_tool(bench: Bench, tmp_path: Path) -> None:
    # echo prints its argument, so the identity shows which version flag was probed.
    # The copy keeps its name: a multicall coreutils binary dispatches on it.
    tool = tmp_path / "tools" / "echo"
    tool.parent.mkdir()
    shutil.copyfile(Path(shutil.which("echo") or "/bin/echo").resolve(), tool)
    tool.chmod(0o755)

    identity = openroad_reuse.sandbox_identity(str(tool), "-V")

    assert identity is not None
    assert [role for role, _ in identity] == [
        "echo_identity",
        "image_identity",
        "booley_version",
        "cpu_identity",
    ]
    assert identity[0][1].startswith(f"{tool.resolve()}\n-V\n")

    build = tmp_path / "other-build"
    for name, text in {
        "yosys.log": "log",
        "synth_dut.v": "netlist",
        "reports/stat.txt": "stat",
        "openroad.log": "not listed",
    }.items():
        (build / name).parent.mkdir(parents=True, exist_ok=True)
        (build / name).write_text(text)
    key = openroad_reuse.openroad_reuse_key(
        openroad_reuse.OpenRoadInputs(files=(), texts=identity)
    )
    assert key is not None
    slot = openroad_reuse.ReuseSlot(tmp_path / "slot")
    producer = openroad_reuse.Producer(run_id="r1", started_at="2026-01-01T00:00:00Z")
    names = ["yosys.log", "synth_dut.v", "reports/stat.txt"]

    slot.store(key, build, names, producer)

    entry = slot.lookup(key)
    assert entry is not None
    restored = tmp_path / "restored"
    assert slot.restore(entry, restored)
    assert {
        p.relative_to(restored).as_posix(): p.read_text()
        for p in restored.rglob("*")
        if p.is_file()
    } == {"yosys.log": "log", "synth_dut.v": "netlist", "reports/stat.txt": "stat"}


@pytest.mark.parametrize(
    ("name", "reason"),
    [
        ("absent", "Reuse declined: absent is not on PATH"),
        ("script", "is not an ELF binary"),
        ("false", "Reuse declined: cannot identify false:"),
    ],
)
def test_identity_declines_a_tool_it_cannot_identify(
    bench: Bench, tmp_path: Path, caplog: pytest.LogCaptureFixture, name: str, reason: str
) -> None:
    # bench supplies the Sandbox image environment, so only the tool can decline.
    (tmp_path / "bin" / "script").write_bytes(b"#!/bin/sh\n")
    (tmp_path / "bin" / "script").chmod(0o755)
    # An ELF whose version probe exits non-zero.
    shutil.copyfile(
        Path(shutil.which("false") or "/bin/false").resolve(), tmp_path / "bin" / "false"
    )
    (tmp_path / "bin" / "false").chmod(0o755)

    with caplog.at_level("INFO", logger=openroad_reuse.logger.name):
        identity = openroad_reuse.sandbox_identity(name, "-V")

    assert identity is None
    assert reason in caplog.text
