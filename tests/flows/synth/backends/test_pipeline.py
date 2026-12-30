"""Tests for the configure, stage-command and interpret halves of synthesis.

Covers the two in-sandbox halves in :mod:`booley.flows.synth.backends.pipeline`:

* configure — script rendering (relative script-internal paths, physical
  timing stage, the read-time clock probe SDC);
* stages — the tool commands, and the checks around them run by the Flow over
  shell fakes of the tools;
* interpret — freshness-gated stage result parsing and run log, the
  physical STA results, the false-pass log scan, and the SETUP-26
  provenance hint.
"""

from __future__ import annotations

import dataclasses
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from booley.core.boundary import BoundaryError
from booley.flows import yosys_frontend
from booley.flows.source_paths import ProjectSourcePaths
from booley.flows.synth.backends import pipeline as syn_make
from booley.flows.synth.backends.yosys import core as syn_core
from booley.flows.synth.timing import StaTimingConfig
from booley.flows.target_parameters import ParameterValue
from tests.adapter_call_support import adapter_call
from tests.conftest import symlink_or_skip


def _spec(
    tmp_path: Path,
    *,
    mode: str = "physical",
    frontend: str = "sv2v",
    sdc: tuple[Path, ...] = (),
    repair_timing: bool = True,
    slang_options: tuple[str, ...] = (),
) -> syn_make.SynthSpec:
    """A minimal SynthSpec over one real source file under *tmp_path*."""
    src = tmp_path / "rtl" / "dut.sv"
    src.parent.mkdir(parents=True, exist_ok=True)
    src.write_text("module dut(input clk); endmodule\n", encoding="utf-8")
    inc = tmp_path / "rtl" / "include"
    inc.mkdir(exist_ok=True)
    if mode == "physical" and not sdc:
        authored_sdc = tmp_path / "constraints" / "dut.sdc"
        authored_sdc.parent.mkdir(exist_ok=True)
        authored_sdc.write_text(
            "create_clock -name clk -period 4.0 [get_ports clk]\n", encoding="utf-8"
        )
        sdc = (authored_sdc,)
    return syn_make.SynthSpec(
        design_name="dut",
        sources=(src,),
        inc_dirs=(inc,),
        defines=("SYNTHESIS",),
        params={"WIDTH": "8"},
        liberty=Path("/opt/pdk/cell/lib/NangateOpenCellLibrary_typical_ccs.lib"),
        liberty_found=True,
        flatten=True,
        abc_recipe="balanced",
        frontend=frontend,
        slang_options=slang_options,
        timing=StaTimingConfig(mode=mode, sdc=sdc, repair_timing=repair_timing),
    )


def _build_dir(tmp_path: Path) -> Path:
    return tmp_path / ".booley" / "build" / "edalize" / "synth" / "s" / "synth"


def _stage_argv(plan: syn_make.SynthPlan) -> dict[str, tuple[str, ...]]:
    """Each stage's command, by tool, in run order."""
    spec = plan.spec
    sv2v = syn_make.Sv2vInputs(spec.sources, spec.inc_dirs, spec.defines)
    commands = syn_make.stage_commands(spec.frontend, spec.timing.mode, sv2v, plan.build_dir)
    return {command.tool: command.argv for command in commands}


_SLANG_OPTIONS = ("--single-unit", "--allow-use-before-declare")


def _synth_ys(plan: syn_make.SynthPlan) -> str:
    return (plan.build_dir / "synth.ys").read_text(encoding="utf-8")


# ===========================================================================
# Configure half — rendering
# ===========================================================================


class TestConfigureSynthesis:
    def test_declared_string_receiver_and_numeric_arguments_stay_distinct(self, tmp_path: Path):
        """Declared strings travel escaped; numeric values stay plain; slang options pass through.

        Regression (ravenoc halt #2b tail): the slang_options knob was dropped
        on the configure path, so the rendered script lacked --single-unit.
        """
        params = {"NAME": ParameterValue("str", 'a" b\\c; d'), "N": "12", "B": "1", "R": "1.25"}
        slang = dataclasses.replace(
            _spec(tmp_path, frontend="slang", slang_options=_SLANG_OPTIONS), params=params
        )
        slang_ys = _synth_ys(syn_make.configure_synthesis(slang, _build_dir(tmp_path)))
        read_line = next(l for l in slang_ys.splitlines() if l.startswith("read_slang"))
        # Pin the escaped form: a readable literal would let "; " split the script.
        assert read_line == (
            "read_slang --top dut -I ../../../../../../rtl/include -D SYNTHESIS"
            ' -G NAME="\\141\\042\\040\\142\\134\\143\\073\\040\\144"'
            " -G N=12 -G B=1 -G R=1.25 --single-unit --allow-use-before-declare"
            " ../../../../../../rtl/dut.sv"
        )
        sv2v = dataclasses.replace(_spec(tmp_path), params=params)
        sv2v_ys = _synth_ys(syn_make.configure_synthesis(sv2v, _build_dir(tmp_path)))
        assert "-set N 12 -set B 1 -set R 1.25" in sv2v_ys
        # The string travels as its UTF-8 bytes in one sized hex literal.
        assert "-set NAME 72'h612220625c633b2064" in sv2v_ys

    def test_renders_scripts_without_makefile(self, tmp_path: Path):
        plan = syn_make.configure_synthesis(_spec(tmp_path), _build_dir(tmp_path))
        bd = plan.build_dir
        assert not (bd / "Makefile").exists()
        assert (bd / "synth.ys").is_file()
        assert not (bd / "sta_constraints.sdc").exists()
        assert (bd / "run_openroad.tcl").is_file()
        assert (bd / "reports" / "timing").is_dir()
        assert not (bd / "run_opensta.tcl").exists()
        recipe = json.loads((bd / "synthesis_recipe.json").read_text(encoding="utf-8"))
        assert recipe["ppa_profile"] == "balanced"
        assert recipe["flatten"] is True
        assert recipe["yosys"]["abc_recipe"] == "balanced"
        assert recipe["openroad"]["placement_density"] == 0.65

    def test_default_mapping_is_one_liberty_aware_abc_pass(self, tmp_path: Path):
        plan = syn_make.configure_synthesis(_spec(tmp_path), _build_dir(tmp_path))
        script = (plan.build_dir / "synth.ys").read_text(encoding="utf-8")
        assert "synth -top dut -noabc -flatten" in script
        assert script.count("abc -liberty") == 1

    def test_premap_check_follows_synth_and_precedes_mapping(self, tmp_path: Path):
        plan = syn_make.configure_synthesis(_spec(tmp_path), _build_dir(tmp_path))
        lines = (plan.build_dir / "synth.ys").read_text(encoding="utf-8").splitlines()

        # The check sees the generic netlist: after ``synth`` and the tristate
        # lowering that follows it, before any liberty mapping.
        resolve_index = lines.index("tribuf -logic")
        assert (
            next(i for i, line in enumerate(lines) if line.startswith("synth -top"))
            < resolve_index
        )
        premap_index = lines.index("tee -q -o ./premap_check_dut.txt check")
        assert premap_index == resolve_index + 2
        assert lines[premap_index + 1].startswith("dfflibmap -liberty")

    def test_final_mapped_netlist_gets_a_dedicated_structural_check(self, tmp_path: Path):
        plan = syn_make.configure_synthesis(_spec(tmp_path), _build_dir(tmp_path))
        script = (plan.build_dir / "synth.ys").read_text(encoding="utf-8")

        lines = script.splitlines()
        abc_index = next(i for i, line in enumerate(lines) if "abc -liberty" in line)
        assert lines[abc_index + 1 : abc_index + 7] == [
            "opt",
            "select -assert-none =A:booley_check_library=1",
            "read_liberty -lib -nooverwrite -setattr booley_check_library "
            "/opt/pdk/cell/lib/NangateOpenCellLibrary_typical_ccs.lib",
            "tee -q -o ./check_dut.txt check",
            "delete =A:booley_check_library=1",
            "write_verilog ./synth_dut.v",
        ]
        assert not any(
            token in script
            for token in (
                "design -save",
                "design -load",
                "design -delete",
                "design -push",
                "design -pop",
            )
        )

    def test_enabled_define_guard_precedes_mapping(self, tmp_path: Path):
        spec = dataclasses.replace(_spec(tmp_path), defines=("ENABLE_ZBB=1", "TRACE=0"))
        plan = syn_make.configure_synthesis(spec, _build_dir(tmp_path))
        script = (plan.build_dir / "synth.ys").read_text(encoding="utf-8")
        assert "effective_params_dut.il" in script
        assert 'logger -warn "parameter ' in script
        assert "ENABLE_ZBB" in script
        assert "0+)[[:space:]]*$" in script
        assert "TRACE" not in script
        assert script.index("dump -n dut") < script.index("synth -top dut")

    def test_generic_abc_compatibility_override(self, tmp_path: Path):
        spec = dataclasses.replace(_spec(tmp_path), generic_abc_before_mapping=True)
        plan = syn_make.configure_synthesis(spec, _build_dir(tmp_path))
        script = (plan.build_dir / "synth.ys").read_text(encoding="utf-8")
        assert "synth -top dut -flatten\n" in script
        assert "synth -top dut -noabc -flatten" not in script

    def test_script_paths_are_build_dir_relative(self, tmp_path: Path):
        """Script-internal paths must be relative to the boundary build dir."""
        plan = syn_make.configure_synthesis(_spec(tmp_path), _build_dir(tmp_path))
        sv2v = " ".join(_stage_argv(plan)["sv2v"])
        sta_tcl = (plan.build_dir / "run_openroad.tcl").read_text(encoding="utf-8")
        assert str(tmp_path) not in sv2v  # sources referenced relatively
        assert "../" in sv2v  # ... via an upward relative path
        assert str(tmp_path) not in sta_tcl
        assert "read_verilog {sta_dut.v}" in sta_tcl
        # OpenROAD reads Booley's private SDC copy, staged in the build dir.
        assert "read_sdc {sdc/0_dut.sdc}" in sta_tcl
        assert plan.spec.timing.sdc == (plan.build_dir / "sdc" / "0_dut.sdc",)

    def test_sdc_outside_the_reuse_grammar_is_read_in_place(self, tmp_path: Path):
        """An SDC that may locate files beside itself is not copied."""
        spec = _spec(tmp_path)
        sdc = spec.timing.sdc[0]
        sdc.write_text("source [file dirname [info script]]/clocks.tcl\n", encoding="utf-8")
        plan = syn_make.configure_synthesis(spec, _build_dir(tmp_path))
        assert plan.spec.timing.sdc == (sdc,)
        assert not (plan.build_dir / "sdc").exists()

    @pytest.mark.skipif(
        sys.platform == "win32",
        reason="Win32 folds '..' lexically before following links; recipes run in the Linux Sandbox",
    )
    def test_paths_reach_sources_from_a_build_dir_behind_a_linked_entry(self, tmp_path: Path):
        """A Codespace links ``/work/.booley``; ``..`` from the build dir is walked physically."""
        work = tmp_path / "work"
        data = tmp_path / "workspaces" / "repo"
        work.mkdir()
        data.mkdir(parents=True)
        symlink_or_skip(work / ".booley", data)
        source = work / "rtl" / "dut.v"
        source.parent.mkdir()
        source.write_text("module dut; endmodule\n", encoding="utf-8")
        build_dir = work / ".booley" / "build" / "edalize" / "synth" / "t" / "synth"
        build_dir.mkdir(parents=True)

        spec = dataclasses.replace(_spec(tmp_path, mode="logical"), sources=(source,))
        plan = syn_make.configure_synthesis(spec, build_dir)
        tokens = _stage_argv(plan)["sv2v"]
        rel = tokens[tokens.index("-w") - 1]
        # The kernel resolves the result from the physical build dir, the stages' cwd.
        assert (build_dir.resolve() / rel).resolve() == source.resolve()

    def test_sv2v_recipe_carries_includes_defines_sources_and_output(self, tmp_path: Path):
        plan = syn_make.configure_synthesis(_spec(tmp_path), _build_dir(tmp_path))
        assert " ".join(_stage_argv(plan)["sv2v"]) == (
            "sv2v -I../../../../../../rtl/include -DSYNTHESIS"
            " ../../../../../../rtl/dut.sv -w sv2v_converted.v"
        )

    def test_logical_mode_skips_physical_timing_stage(self, tmp_path: Path):
        plan = syn_make.configure_synthesis(_spec(tmp_path, mode="logical"), _build_dir(tmp_path))
        assert list(_stage_argv(plan)) == ["sv2v", "yosys"]
        assert not (plan.build_dir / "run_opensta.tcl").exists()
        assert not (plan.build_dir / "run_openroad.tcl").exists()

    def test_physical_mode_requires_openroad_without_fallback(self, tmp_path: Path):
        plan = syn_make.configure_synthesis(_spec(tmp_path), _build_dir(tmp_path))
        assert (plan.build_dir / "run_openroad.tcl").is_file()
        assert _stage_argv(plan)["openroad"] == (
            "openroad",
            "-no_init",
            "-exit",
            "run_openroad.tcl",
        )

    def test_slang_frontend_skips_sv2v_stage(self, tmp_path: Path):
        plan = syn_make.configure_synthesis(
            _spec(tmp_path, frontend="slang"), _build_dir(tmp_path)
        )
        script = (plan.build_dir / "synth.ys").read_text(encoding="utf-8")
        assert list(_stage_argv(plan)) == ["yosys", "openroad"]
        assert (
            "read_slang --top dut -I ../../../../../../rtl/include -D SYNTHESIS -G WIDTH=8"
            " ../../../../../../rtl/dut.sv"
        ) in script.splitlines()
        assert "sv2v_converted" not in script

    def test_sv2v_frontend_reads_converted_file(self, tmp_path: Path):
        plan = syn_make.configure_synthesis(_spec(tmp_path), _build_dir(tmp_path))
        script = (plan.build_dir / "synth.ys").read_text(encoding="utf-8")
        assert "read_verilog sv2v_converted.v" in script
        # ABC recipe token survives the one-command-per-line split intact.
        assert "+strash;ifraig" in script

    def test_missing_liberty_is_a_warning_not_an_error(self, tmp_path: Path):
        import dataclasses

        spec = dataclasses.replace(_spec(tmp_path), liberty_found=False)
        plan = syn_make.configure_synthesis(spec, _build_dir(tmp_path))
        assert any("liberty" in w for w in plan.warnings)


class TestBoundarySdc:
    def test_physical_requires_target_owned_sdc(self, tmp_path: Path):
        spec = _spec(tmp_path, mode="logical")
        spec = dataclasses.replace(spec, timing=StaTimingConfig(mode="physical", sdc=()))
        with pytest.raises(BoundaryError, match="Target-owned SDC"):
            syn_make.configure_synthesis(spec, _build_dir(tmp_path))

    def test_static_when_authored_sdc_names_its_clock(self, tmp_path: Path):
        authored = tmp_path / "dut.sdc"
        authored.write_text(
            "create_clock -name sys_clk -period 2.0 [get_ports clk]\n", encoding="utf-8"
        )
        plan = syn_make.configure_synthesis(_spec(tmp_path, sdc=(authored,)), _build_dir(tmp_path))
        script = (plan.build_dir / "run_openroad.tcl").read_text(encoding="utf-8")
        assert authored.read_text(encoding="utf-8") == (
            "create_clock -name sys_clk -period 2.0 [get_ports clk]\n"
        )
        assert "read_sdc {" in script
        assert "dut.sdc}" in script
        assert "\ncreate_clock" not in script
        assert "set_input_delay" not in script
        assert "set_output_delay" not in script
        assert "[llength [all_clocks]] == 0" in script

    def test_multiple_sdc_files_are_loaded_in_target_order(self, tmp_path: Path):
        first = tmp_path / "first.sdc"
        second = tmp_path / "second.sdc"
        first.write_bytes(b"set_false_path -from [get_ports rst_n]\n")
        second.write_bytes(b"create_clock -period 4 [get_ports clk]\n")

        plan = syn_make.configure_synthesis(
            _spec(tmp_path, sdc=(first, second)), _build_dir(tmp_path)
        )
        script = (plan.build_dir / "run_openroad.tcl").read_text(encoding="utf-8")

        assert script.index("first.sdc}") < script.index("second.sdc}")
        assert first.read_bytes() == b"set_false_path -from [get_ports rst_n]\n"
        assert second.read_bytes() == b"create_clock -period 4 [get_ports clk]\n"


# ===========================================================================
# Interpret half — stage result files
# ===========================================================================


def _fresh(_path: Path) -> bool:
    return False


class TestBoundaryOutput:
    def test_collects_warning_summary_and_preserves_early_loop_evidence(self, tmp_path: Path):
        plan = syn_make.configure_synthesis(_spec(tmp_path), _build_dir(tmp_path))
        (plan.build_dir / "yosys.log").write_text(
            "Warning: found logic loop in module dut:\n    wire \\feedback\n", encoding="utf-8"
        )
        (plan.build_dir / "premap_check_dut.txt").write_text(
            "Found and reported 0 problems.\n", encoding="utf-8"
        )
        (plan.build_dir / "check_dut.txt").write_text(
            "Warning: multiple conflicting drivers for dut.sig:\n"
            "    port Q[0] of cell $procdff$1 ($dff)\n"
            "Found and reported 1 problem.\n",
            encoding="utf-8",
        )
        (plan.build_dir / "openroad.log").write_text(
            "[WARNING STA-0441] set_input_delay relative to a clock defined "
            "on the same port/pin not allowed.\n",
            encoding="utf-8",
        )

        outcome = syn_make.boundary_output(plan, 0, is_stale=_fresh)

        assert outcome.diagnostics.warnings.total_warnings == 3
        assert outcome.diagnostics.structural.complete is True
        assert outcome.diagnostics.structural.comb_loops == 0
        assert outcome.diagnostics.structural.multi_driven == 1
        # Synth Waivers judge the loop and the net: only OpenROAD's warning is advisory.
        assert outcome.diagnostics.warnings.advisory_warnings == 1
        loop = next(
            group
            for group in outcome.diagnostics.warnings.representatives
            if group.category == "combinational_loop"
        )
        assert "\\feedback" in loop.message
        assert "completed structural checks find no combinational loops" in loop.rationale
        # Both checks reach run.log, the pre-mapping one first.
        assert outcome.run_log.index("--- premap_check_dut.txt ---") < outcome.run_log.index(
            "--- check_dut.txt ---"
        )

    @pytest.mark.parametrize("stale_name", ["premap_check_dut.txt", "check_dut.txt"])
    def test_stale_structural_check_is_not_complete(self, tmp_path: Path, stale_name: str):
        plan = syn_make.configure_synthesis(_spec(tmp_path), _build_dir(tmp_path))
        for name in ("premap_check_dut.txt", "check_dut.txt"):
            (plan.build_dir / name).write_text(
                "Found and reported 0 problems.\n", encoding="utf-8"
            )
        stale = plan.build_dir / stale_name

        outcome = syn_make.boundary_output(plan, 0, is_stale=lambda path: path == stale)

        assert outcome.diagnostics.structural.complete is False

    def test_reads_final_liberty_mapped_abc_delay(self, tmp_path: Path):
        plan = syn_make.configure_synthesis(_spec(tmp_path, mode="logical"), _build_dir(tmp_path))
        (plan.build_dir / "log_abc_dut.txt").write_text(
            "ABC: netlist : i/o = 4/2 area =10.0 delay =83.15 lev = 3\n", encoding="utf-8"
        )

        outcome = syn_make.boundary_output(plan, 0, is_stale=_fresh)

        assert outcome.results.abc_delay_ps == 83.15
        assert outcome.results.openroad is None
        assert "YOSYS_ABC_LOGIC_DELAY_PS" not in outcome.run_log

    def test_collects_fresh_stage_files(self, tmp_path: Path):
        plan = syn_make.configure_synthesis(_spec(tmp_path), _build_dir(tmp_path))
        (plan.build_dir / "yosys.log").write_text(
            "Chip area for top module '\\dut': 6400.0\n", encoding="utf-8"
        )
        (plan.build_dir / "stat_dut.txt").write_text("Number of cells: 100\n", encoding="utf-8")
        outcome = syn_make.boundary_output(plan, 0, is_stale=_fresh)
        assert "Chip area for top module" in outcome.run_log
        assert "Number of cells: 100" in outcome.run_log
        assert outcome.forced_failure is None

    def test_recipe_summary_includes_all_expert_controls(self, tmp_path: Path):
        base = _spec(tmp_path)
        timing = base.timing._replace(setup_margin_ns=0.2, repair_tns_percent=75.0)
        spec = dataclasses.replace(
            base, abc_recipe=None, abc_script="+strash;map", abc_delay_ps=3333, timing=timing
        )
        plan = syn_make.configure_synthesis(spec, _build_dir(tmp_path))
        outcome = syn_make.boundary_output(plan, 0, is_stale=_fresh)
        assert "YOSYS_ABC_RECIPE: default" in outcome.run_log
        assert "YOSYS_ABC_SCRIPT: +strash;map" in outcome.run_log
        assert "YOSYS_ABC_DELAY_PS: 3333" in outcome.run_log
        assert "OPENROAD_SETUP_MARGIN_NS: 0.2" in outcome.run_log
        assert "OPENROAD_REPAIR_TNS_PERCENT: 75.0" in outcome.run_log

    def test_stale_files_are_skipped(self, tmp_path: Path):
        plan = syn_make.configure_synthesis(_spec(tmp_path), _build_dir(tmp_path))
        (plan.build_dir / "yosys.log").write_text(
            "Chip area for top module '\\dut': 6400.0\n", encoding="utf-8"
        )
        outcome = syn_make.boundary_output(plan, 0, is_stale=lambda p: True)
        assert "Chip area" not in outcome.run_log
        assert outcome.results.stat.area_um2 is None
        assert outcome.stage_failure is not None
        assert outcome.stage_failure.reason == (
            "sv2v did not produce required output: sv2v_converted.v"
        )

        # A leftover CSV report is not the slack of a fresh log without one.
        (plan.build_dir / "openroad.log").write_text("no slack marker\n", encoding="utf-8")
        csv = plan.build_dir / "reports" / "timing" / "overall.csv.rpt"
        csv.parent.mkdir(parents=True, exist_ok=True)
        csv.write_text("a,b,-0.250\n", encoding="utf-8")
        outcome = syn_make.boundary_output(plan, 0, is_stale=lambda p: p == csv)
        assert outcome.results.openroad is not None
        assert outcome.results.openroad.worst_slack_ns is None
        assert "no timing path slack was reported" in outcome.run_log

        outcome = syn_make.boundary_output(plan, 0, is_stale=_fresh)
        assert outcome.results.openroad is not None
        assert outcome.results.openroad.worst_slack_ns == -0.25

    @pytest.mark.parametrize(
        ("sdc_text", "overall", "reg2reg", "reg2reg_fmax"),
        [
            pytest.param(
                "create_clock -name clk -period 4.0 [get_ports clk]\n",
                (1, 4.0, 2.0),
                (1, 4.0, 2.0),
                500.0,
                id="single-clock",
            ),
            pytest.param(
                "create_clock -name rx_clk -period 6.4 [get_ports rx_clk]\n"
                "create_clock -name ghost_clk -period 5.0 [get_ports ghost_clk]\n",
                (1, 6.4, 1.429488),
                (1, 6.4, 1.429488),
                201.187,
                id="phantom-clock",
            ),
            pytest.param(
                "create_clock -name rx_clk -period 6.4 [get_ports rx_clk]\n"
                "create_clock -name ptp_sample_clk -period 8.0 [get_ports ptp_sample_clk]\n",
                (1, 6.4, 0.9),
                (0, 8.0, 1.429488),
                None,
                id="cross-clock-reg2reg",
            ),
            pytest.param(
                "create_clock -name rx_clk -period 6.4 [get_ports rx_clk]\n"
                "create_clock -name ptp_sample_clk -period 8.0 [get_ports ptp_sample_clk]\n",
                (0, 8.0, 0.9),
                (1, 6.4, 1.429488),
                201.187,
                id="cross-clock-overall",
            ),
        ],
    )
    def test_reads_sta_results_from_log(
        self,
        tmp_path: Path,
        sdc_text: str,
        overall: tuple[int, float, float],
        reg2reg: tuple[int, float, float],
        reg2reg_fmax: float | None,
    ):
        sdc = tmp_path / "constraints" / "dut.sdc"
        sdc.parent.mkdir(parents=True)
        sdc.write_text(sdc_text, encoding="utf-8")
        plan = syn_make.configure_synthesis(_spec(tmp_path, sdc=(sdc,)), _build_dir(tmp_path))
        o_same, o_period, o_slack = overall
        r_same, r_period, r_slack = reg2reg
        (plan.build_dir / "openroad.log").write_text(
            f"STA_WORST_SLACK_NS: {o_slack:.6f}\n"
            f"STA_WORST_CLOCKS: same_clock={o_same} capture_period_ns={o_period:.6f}\n"
            f"STA_REG2REG_SLACK_NS: {r_slack:.6f}\n"
            f"STA_REG2REG_CLOCKS: same_clock={r_same} capture_period_ns={r_period:.6f}\n"
            "STA_PERCLOCK: name=clk period_ns=4.000000 wns_ns=2.000000 whs_ns=0.1"
            " setup_same_clock=1\n",
            encoding="utf-8",
        )

        outcome = syn_make.boundary_output(plan, 0, is_stale=_fresh)

        timing = outcome.results.openroad
        assert timing is not None
        assert (timing.worst_slack_ns, timing.reg2reg_slack_ns) == (o_slack, r_slack)
        # The path's own capture clock period minus its slack, never an SDC period.
        assert timing.reg2reg_fmax_mhz == reg2reg_fmax
        assert timing.per_clock["clk"].wns_ns == 2.0
        assert "--- openroad.log ---" in outcome.run_log
        for derived in ("STA_REPORT:", "STA_FMAX_MHZ:", "OPENROAD_DESIGN_AREA_UM2:"):
            assert derived not in outcome.run_log

    def test_ignores_stale_standalone_opensta_log(self, tmp_path: Path):
        plan = syn_make.configure_synthesis(_spec(tmp_path), _build_dir(tmp_path))
        (plan.build_dir / "openroad.log").write_text(
            "STA_WORST_SLACK_NS: 1.000000\nDesign area 235 u^2 33% utilization.\n",
            encoding="utf-8",
        )
        (plan.build_dir / "sta.log").write_text("STA_WORST_SLACK_NS: 3.000000\n", encoding="utf-8")
        outcome = syn_make.boundary_output(plan, 0, is_stale=_fresh)
        # The retired standalone OpenSTA path is never consulted.
        assert outcome.results.openroad is not None
        assert outcome.results.openroad.worst_slack_ns == 1.0
        assert outcome.results.openroad.area_um2 == 235.0
        assert "STA_WORST_SLACK_NS: 3.000000" not in outcome.run_log

    def test_scan_forces_failure_on_error_despite_exit_0(self, tmp_path: Path):
        plan = syn_make.configure_synthesis(_spec(tmp_path), _build_dir(tmp_path))
        (plan.build_dir / "yosys.log").write_text("ERROR: ABC gave up\n", encoding="utf-8")
        outcome = syn_make.boundary_output(plan, 0, is_stale=_fresh)
        assert outcome.forced_failure is not None
        assert "despite exit 0" in outcome.run_log

    @pytest.mark.parametrize(
        ("literal", "forced", "fragments"),
        [
            pytest.param(
                "1'0",
                True,
                ("effective top-level parameter mismatch", "paramtype: vlogparam"),
                id="mismatch",
            ),
            pytest.param("1'1", False, ("effective_params_dut.il",), id="macro-driven"),
            pytest.param("32'00000000000000000000000000000001", False, (), id="padded-nonzero"),
        ],
    )
    def test_effective_parameter_artifact(
        self, tmp_path: Path, literal: str, forced: bool, fragments: tuple[str, ...]
    ):
        spec = dataclasses.replace(_spec(tmp_path), defines=("ENABLE_ZBB=1",))
        plan = syn_make.configure_synthesis(spec, _build_dir(tmp_path))
        artifact = plan.build_dir / syn_core.effective_params_filename("dut")
        artifact.write_text(
            f"module \\dut\n  parameter \\ENABLE_ZBB {literal}\nend\n", encoding="utf-8"
        )

        outcome = syn_make.boundary_output(plan, 0, is_stale=_fresh)

        assert (outcome.forced_failure is not None) is forced
        for fragment in fragments:
            assert fragment in outcome.run_log

    def test_provenance_hint_on_failure(self, tmp_path: Path):
        spec = _spec(tmp_path)
        plan = syn_make.configure_synthesis(spec, _build_dir(tmp_path))
        (plan.build_dir / "sv2v_converted.v").write_text(
            "module dut(input clk);\n  wire bad = ;\nendmodule\n", encoding="utf-8"
        )
        (plan.build_dir / "yosys.log").write_text(
            "ERROR: syntax error at sv2v_converted.v:2\n", encoding="utf-8"
        )
        outcome = syn_make.boundary_output(plan, 1, is_stale=_fresh)
        assert "Source provenance" in outcome.run_log
        assert str(spec.sources[0]) in outcome.run_log

    def test_4996_provenance_names_the_project_path_of_the_declaring_file(self, tmp_path: Path):
        spec = _spec(tmp_path)
        plan = syn_make.configure_synthesis(spec, _build_dir(tmp_path))
        (plan.build_dir / "sv2v_converted.v").write_text(
            "module dut(input clk);\n  wire bad = ;\nendmodule\n", encoding="utf-8"
        )
        (plan.build_dir / "yosys.log").write_text(
            "ERROR: syntax error at sv2v_converted.v:2\n", encoding="utf-8"
        )
        paths = ProjectSourcePaths({spec.sources[0].as_posix(): "rtl/dut.sv"})

        outcome = syn_make.boundary_output(plan, 1, is_stale=_fresh, project_paths=paths)

        assert "Offending module 'dut' is declared in: rtl/dut.sv" in outcome.run_log
        assert str(spec.sources[0]) not in outcome.run_log


#: Fakes of the tools that leave each stage's required outputs.
_STAGE_FAKES = {
    "sv2v": "echo 'module dut; endmodule' > sv2v_converted.v",
    "yosys": "echo 'Number of cells: 2' > stat_dut.txt\n"
    "echo 'Found and reported 0 problems.' > premap_check_dut.txt\n"
    "echo 'Found and reported 0 problems.' > check_dut.txt\n"
    "echo 'module dut; endmodule' > synth_dut.v\n"
    "echo done",
    "openroad": "echo report > reports/timing/overall.rpt\n"
    ": > reports/timing/overall.csv.rpt\n"
    "echo hold > reports/timing/hold.rpt\n"
    "echo 'module dut; endmodule' > openroad_dut.v",
}
_PDK_FILES = ("Nangate45_tech.lef", "Nangate45_stdcell.lef", "Nangate45.rc")


def _run_fake_tools(tmp_path: Path, monkeypatch, spec, scripts: dict[str, str], *, lacks=""):
    """Run the Flow's stages for *spec* over shell fakes of the tools, then interpret.

    *scripts* maps each installed tool to its body; *lacks* names one technology
    file to leave out. Returns ``(plan, run, metrics, output)``.
    """
    from booley.flows.job_resources import judged_commands
    from booley.flows.synth.flow import AsicSynthesizeFlow

    pdk = tmp_path / "lib" / "nangate45"
    pdk.mkdir(parents=True)
    for name in ("cells.lib", *_PDK_FILES):
        if name != lacks:
            (pdk / name).write_text("library(cells) {}\n", encoding="utf-8")
    monkeypatch.setenv("PRJ_LIB_DIR", str(tmp_path / "lib"))
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    for name, script in scripts.items():
        # A real tool runs long enough that the coarse file clock cannot date its
        # output before its own dispatch; an instant fake must wait to do the same.
        (fake_bin / name).write_text(f"#!/bin/sh\n/bin/sleep 0.05\n{script}\n", encoding="utf-8")
        (fake_bin / name).chmod(0o755)
    # Only the fakes: a tool left out must be missing, whatever the host installs.
    monkeypatch.setenv("PATH", str(fake_bin))
    plan = syn_make.configure_synthesis(
        dataclasses.replace(spec, liberty=pdk / "cells.lib"), _build_dir(tmp_path)
    )
    flow = AsicSynthesizeFlow()
    adapter_call(flow).parse_args(["--target", "dut", "--work-dir", str(tmp_path)])
    flow.begin_invocation()
    # Private seam: the public entry point resolves a FuseSoC Target before it runs
    # the stages; these tests start from a configured plan.
    with judged_commands() as commands:
        run = flow._run_synth_stages("dut", plan, None, commands)
        metrics, output = flow._interpret_boundary_run(
            "dut", plan, run, 0.1, commands=commands, project_paths=ProjectSourcePaths()
        )
    return plan, run, metrics, output


_STAGE_CHECKS = {
    "missing_tool": "missing tool: sv2v. Rebuild",
    "missing_liberty": "yosys required dependency is unavailable: cells.lib",
    "missing_pdk": "openroad required dependency is unavailable: Nangate45.rc",
    "missing_read_slang": "yosys required dependency is unavailable: read_slang",
    "missing_output": "sv2v did not produce required output: sv2v_converted.v",
    "missing_hold_report": "openroad did not produce required output: reports/timing/hold.rpt",
    "abnormal_termination": "EDA execution terminated abnormally",
    "empty_output": "sv2v did not produce required output: sv2v_converted.v",
}


@pytest.mark.skipif(os.name == "nt", reason="the stage fakes are POSIX shell scripts")
@pytest.mark.parametrize("case", sorted(_STAGE_CHECKS))
def test_stage_checks_are_classified_from_python(tmp_path, monkeypatch, case):
    frontend = "slang" if case == "missing_read_slang" else "sv2v"
    ran = tmp_path / "ran"
    scripts = {tool: f"echo {tool} >> '{ran}'\n{body}" for tool, body in _STAGE_FAKES.items()}
    if case == "missing_tool":
        del scripts["sv2v"]
    elif case == "missing_read_slang":
        scripts["yosys"] = f"echo probe >> '{ran}'\necho 'No such command: read_slang'"
    elif case == "missing_output":
        scripts["sv2v"] = f"echo sv2v >> '{ran}'"
    elif case == "missing_hold_report":
        scripts["openroad"] = (
            f"echo openroad >> '{ran}'\n"
            "echo report > reports/timing/overall.rpt\n"
            ": > reports/timing/overall.csv.rpt\n"
            "echo 'module dut; endmodule' > openroad_dut.v"
        )
    elif case == "empty_output":
        scripts["sv2v"] = f"echo sv2v >> '{ran}'\n: > sv2v_converted.v"
    elif case == "abnormal_termination":
        scripts["yosys"] = f"echo yosys >> '{ran}'\nkill -TERM $$"
    lacks = {"missing_liberty": "cells.lib", "missing_pdk": "Nangate45.rc"}.get(case, "")
    spec = dataclasses.replace(_spec(tmp_path, frontend=frontend), params={})

    _, _, metrics, output = _run_fake_tools(tmp_path, monkeypatch, spec, scripts, lacks=lacks)

    assert metrics.returncode == 2
    assert metrics.termination == "infrastructure_error"
    assert _STAGE_CHECKS[case] in metrics.infra_error
    assert "BOOLEY_EDA_FAILURE" not in output
    expected = {
        "missing_tool": [],
        "missing_liberty": ["sv2v"],
        "missing_pdk": ["sv2v", "yosys", "yosys"],  # synthesis, then the structure check
        "missing_read_slang": ["probe"],
        "missing_output": ["sv2v"],
        "missing_hold_report": ["sv2v", "yosys", "yosys", "openroad"],
        "abnormal_termination": ["sv2v", "yosys"],
        "empty_output": ["sv2v"],
    }[case]
    assert (ran.read_text().split() if ran.exists() else []) == expected


@pytest.mark.skipif(os.name == "nt", reason="the stage fakes are POSIX shell scripts")
@pytest.mark.parametrize("flatten", [False, True])
def test_slang_failure_while_keeping_hierarchy_suggests_flatten(tmp_path, monkeypatch, flatten):
    spec = dataclasses.replace(
        _spec(tmp_path, mode="logical", frontend="slang"), flatten=flatten, params={}
    )
    # Yosys 0.70 read_slang --keep-hierarchy on a cross-module reference.
    # The first branch answers the Flow's read_slang probe.
    yosys = (
        'if [ "$1" = -Q ]; then exit 0; fi\n'
        "echo 'h.sv:8: ERROR: hierarchical reference across preserved module boundary'\n"
        "echo 'ERROR: Design elaboration failed; see full log for details'\n"
        "exit 1"
    )
    _, run, metrics, _ = _run_fake_tools(tmp_path, monkeypatch, spec, {"yosys": yosys})
    assert (run.stage, run.result.returncode) == ("yosys", 1)
    assert metrics.termination != "completed"
    assert "preserved module boundary" in metrics.failure_output
    assert ("rerun with --flatten" in metrics.failure_output) is not flatten


@pytest.mark.parametrize(
    ("termination", "stage"), [("completed", "yosys"), ("infrastructure_error", "openroad")]
)
def test_keep_hierarchy_hint_needs_a_failed_yosys_stage(tmp_path, termination, stage):
    from booley.flows.synth.flow import SynthMetrics, _add_keep_hierarchy_hint

    spec = dataclasses.replace(_spec(tmp_path, frontend="slang"), flatten=False)
    metrics = SynthMetrics(termination=termination)
    # Private seam: an OpenROAD-stage or completed run needs a whole fake backend otherwise.
    _add_keep_hierarchy_hint(metrics, SimpleNamespace(stage=stage), spec)
    assert metrics.failure_output == ""


@pytest.mark.parametrize("stage", ["sv2v", "yosys", "openroad"])
def test_startup_stage_requires_fresh_stage_log(tmp_path, stage):
    plan = syn_make.configure_synthesis(_spec(tmp_path), _build_dir(tmp_path))
    for name in ["sv2v.log", "yosys.log", "openroad.log"]:
        (plan.build_dir / name).write_text("diagnostic")
    selected = plan.build_dir / f"{stage}.log"
    outcome = syn_make.boundary_output(plan, 1, is_stale=lambda path: path != selected)
    assert outcome.stage == stage
    outcome = syn_make.boundary_output(plan, 1, is_stale=lambda path: True)
    assert outcome.stage is None
    # The Flow's stage owns the run even when it wrote no log.
    outcome = syn_make.boundary_output(plan, 2, is_stale=lambda path: True, stage=stage)
    assert (outcome.stage, outcome.stage_marker, outcome.stage_log) == (stage, stage, "")
    assert not outcome.design_diagnostic


@pytest.mark.parametrize("stale", [False, True])
@pytest.mark.parametrize("mode", ["logical", "physical"])
def test_openroad_generic_master_diagnostic_is_fresh_stage_owned(tmp_path, stale, mode):
    plan = syn_make.configure_synthesis(_spec(tmp_path, mode=mode), _build_dir(tmp_path))
    text = "[ERROR ORD-2013] instance latch LEF master $_DLATCH_P_ not found.\n"
    (plan.build_dir / "openroad.log").write_text(text)
    (plan.build_dir / "yosys.log").write_text(text)
    outcome = syn_make.boundary_output(
        plan, 2, is_stale=lambda p: stale and p.name == "openroad.log"
    )
    assert outcome.openroad_diagnostic == (None if stale or mode == "logical" else text.rstrip())


@pytest.mark.skipif(os.name == "nt", reason="the stage fakes are POSIX shell scripts")
@pytest.mark.parametrize("frontend", ["sv2v", "slang"])
def test_generated_fake_generic_master_latch_design_failure(tmp_path, monkeypatch, frontend):
    scripts = {
        "sv2v": _STAGE_FAKES["sv2v"],
        "yosys": 'case "$*" in *read_slang*) exit 0 ;; esac\n'
        "printf '%s\\n' '13. Printing statistics.' '=== dut ===' '  16 36.176 cells' "
        "'  8 - $_DLATCH_P_' '  Area for cell type $_DLATCH_P_ is unknown!' > stat_dut.txt\n"
        "while read -r line; do printf '%s\\n' \"$line\"; done < stat_dut.txt\n"
        "echo 'Found and reported 0 problems.' > premap_check_dut.txt\n"
        "echo 'Found and reported 0 problems.' > check_dut.txt\n"
        "echo 'module dut; endmodule' > synth_dut.v",
        "openroad": "echo '[ERROR ORD-2013] instance latch LEF master $_DLATCH_P_ not found.'\n"
        "exit 1",
    }
    spec = dataclasses.replace(_spec(tmp_path, frontend=frontend), params={})
    _, run, metrics, output = _run_fake_tools(tmp_path, monkeypatch, spec, scripts)
    assert (run.stage, run.result.returncode) == ("openroad", 1)
    assert "ORD-2013" in output
    assert metrics.returncode == 1
    assert metrics.termination == "design_failure"
    assert metrics.infra_error == ""
    assert metrics.latches == metrics.unexpected_latches == 8
    assert "$_DLATCH_P_" in metrics.failure_output
    assert "8 latches (types: $_DLATCH_P_=8)" in metrics.failure_output
    assert metrics.yosys_complete is True
    assert metrics.timing_complete is False
    assert metrics.ppa_complete is False


@pytest.mark.parametrize(
    ("tool", "diagnostic", "design"),
    [
        ("sv2v", "dut.sv:2:3: Parse error: unexpected token 'killed'", True),
        ("sv2v", "sv2v: unrecognized option --bogus", False),
        ("yosys", "dut.v:2: ERROR: syntax error, unexpected TOK_END", True),
        ("yosys", "ERROR: syntax error at sv2v_converted.v:2", True),
        ("yosys", "dut.sv:2:3: error: expected expression", True),
        ("yosys", "dut.sv:2:3: error: expected identifier", True),
        ("yosys", "dut.sv:2:3: error: expected ';'", True),
        ("yosys", "dut.sv:2:3: error: unexpected token", True),
        (
            "yosys",
            "ERROR: Module `\\missing' referenced in module `\\dut' in cell `\\u' is not part of the design.",
            True,
        ),
        ("yosys", "ERROR: unknown command read_slang", False),
        ("yosys", "ABC: Error loading recipe", False),
        ("yosys", "Unsupported command abc", False),
        ("yosys", "dut.sv:2:3: error: include file missing.vh not found", False),
        ("yosys", "dut.v:2: ERROR: plugin dependency unavailable", False),
        ("yosys", "Unsupported RTL construct at dut.sv:2", True),
    ],
)
def test_1095_fresh_stage_design_evidence(tmp_path, tool, diagnostic, design):
    plan = syn_make.configure_synthesis(_spec(tmp_path, mode="logical"), _build_dir(tmp_path))
    (plan.build_dir / f"{tool}.log").write_text(diagnostic)
    outcome = syn_make.boundary_output(plan, 2, is_stale=_fresh, stage=tool)
    assert outcome.stage == tool
    assert bool(outcome.design_diagnostic) is design
    assert outcome.stage_log == diagnostic


@pytest.mark.parametrize(
    "marker",
    [
        None,
        "floorplan",
        "global_placement",
        "place_pins",
        "repair_design",
        "detailed_placement",
        "sta_report_pre_repair",
        "repair_timing",
        "sta_report",
    ],
)
def test_1095_openroad_owner_and_internal_marker(tmp_path, marker):
    plan = syn_make.configure_synthesis(_spec(tmp_path), _build_dir(tmp_path))
    log = (
        (f"BOOLEY_STAGE: {marker}\n" if marker else "")
        + "\n".join(f"progress {i}" for i in range(60))
        + "\n[ERROR STA-9999] unknown timing failure\n"
    )
    (plan.build_dir / "yosys.log").write_text("dut.v:2: ERROR: syntax error\n")
    (plan.build_dir / "openroad.log").write_text(log)
    outcome = syn_make.boundary_output(plan, 2, is_stale=_fresh, stage="openroad")
    assert outcome.stage == "openroad"
    assert outcome.stage_marker == (marker or "openroad")
    assert outcome.stage_log == log
    assert not outcome.design_diagnostic


@pytest.mark.parametrize("stale", [True, False])
def test_1095_unconfigured_sv2v_cannot_force_slang_failure(tmp_path, stale):
    plan = syn_make.configure_synthesis(
        _spec(tmp_path, mode="logical", frontend="slang"), _build_dir(tmp_path)
    )
    old = plan.build_dir / "sv2v.log"
    old.write_text("ERROR: syntax error\n")
    (plan.build_dir / "yosys.log").write_text("clean frontend\n")
    outcome = syn_make.boundary_output(plan, 0, is_stale=lambda path: stale and path == old)
    assert outcome.forced_failure is None


@pytest.mark.skipif(os.name == "nt", reason="the stage fakes are POSIX shell scripts")
@pytest.mark.parametrize("tool", ["sv2v", "yosys", "openroad"])
def test_1095_stage_usage_failure(tmp_path, monkeypatch, tool):
    mode = "physical" if tool == "openroad" else "logical"
    scripts = dict(_STAGE_FAKES)
    scripts[tool] = f"echo '{tool}: unrecognized option --bogus' >&2\nexit 1"
    plan, run, metrics, _ = _run_fake_tools(
        tmp_path, monkeypatch, _spec(tmp_path, mode=mode), scripts
    )
    assert (run.stage, run.result.returncode) == (tool, 1)
    outcome = syn_make.boundary_output(plan, 1, is_stale=_fresh, stage=run.stage)
    assert outcome.stage == tool
    assert f"{tool}: unrecognized option --bogus" in outcome.stage_log
    assert not outcome.design_diagnostic
    assert metrics.infra_error == f"{tool}: unrecognized option --bogus"


@pytest.mark.parametrize("mode", ["logical", "physical"])
def test_1095_false_pass_uses_offending_frontend_log(tmp_path, mode):
    plan = syn_make.configure_synthesis(_spec(tmp_path, mode=mode), _build_dir(tmp_path))
    for name in (
        "stat_dut.txt",
        "premap_check_dut.txt",
        "check_dut.txt",
        "synth_dut.v",
        yosys_frontend.SV2V_OUTPUT_NAME,
        "reports/timing/overall.rpt",
        "reports/timing/overall.csv.rpt",
        "reports/timing/hold.rpt",
        "openroad_dut.v",
    ):
        path = plan.build_dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("fresh output\n")
    diagnostic = "dut.sv:2:3: Parse error: unexpected token"
    (plan.build_dir / "yosys.log").write_text("clean yosys\n")
    (plan.build_dir / "sv2v.log").write_text("ERROR: " + diagnostic)
    outcome = syn_make.boundary_output(plan, 0, is_stale=_fresh, stage="yosys")
    assert outcome.stage == "sv2v"
    assert outcome.design_diagnostic == "ERROR: " + diagnostic
    assert "clean yosys" not in outcome.stage_log


@pytest.mark.parametrize("mode", ["logical", "physical"])
def test_structural_script_keeps_complete_frontend_assignment_commands(tmp_path, mode):
    spec = dataclasses.replace(
        _spec(tmp_path, mode=mode), params={"NAME": ParameterValue("str", "a; b"), "WIDTH": "8"}
    )
    build = _build_dir(tmp_path)
    syn_make.configure_synthesis(spec, build)
    script = (build / "synth.ys").read_text()
    # The declared string travels byte-escaped, so the "; " split keeps the command whole.
    assert "-set NAME 32'h613b2062 -set WIDTH 8" in script


# Real Yosys 0.70+ (28ba3cb92) ``yosys.log`` text from the bundled Sandbox
# Image, captured through Booley's own generated script. In 0.70 the slang
# frontend's diagnostics are Yosys log lines (``file:line: ERROR: ...``) and the
# column is gone.
_FIXTURES = Path(__file__).parents[1] / "fixtures"


def _reorder_generic_banner_first(log: str) -> str:
    """Move the generic elaboration banner above the located error line."""
    lines = log.splitlines()
    banner = next(line for line in lines if line.startswith("ERROR: Design elaboration failed"))
    located = next(line for line in lines if line.startswith("bad.sv:2: ERROR:"))
    lines.remove(banner)
    lines.insert(lines.index(located), banner)
    return "\n".join(lines) + "\n"


def _yosys_failure(
    tmp_path: Path, frontend: str, log: str, converted: str | None = None
) -> syn_make.BoundaryOutcome:
    """The boundary outcome of a failed Yosys stage whose fresh log is *log*."""
    plan = syn_make.configure_synthesis(
        _spec(tmp_path, mode="logical", frontend=frontend), _build_dir(tmp_path)
    )
    (plan.build_dir / "yosys.log").write_text(log)
    if converted is not None:
        (plan.build_dir / "sv2v_converted.v").write_text(converted)
    return syn_make.boundary_output(plan, 2, is_stale=_fresh, stage="yosys")


@pytest.mark.parametrize("banner_first", [False, True])
def test_yosys_0_70_slang_error_is_a_design_diagnostic(tmp_path: Path, banner_first: bool) -> None:
    from booley.flows.eda_failures import first_tool_diagnostic

    log = (_FIXTURES / "slang_error_yosys_0_70.txt").read_text()
    if banner_first:
        # A ``2>&1`` file does not fix stdout/stderr order.
        log = _reorder_generic_banner_first(log)

    outcome = _yosys_failure(tmp_path, "slang", log)

    # The design-failure path scans every line, so order cannot hide the located one.
    assert outcome.design_diagnostic == "bad.sv:2: ERROR: expected ';'"
    if not banner_first:
        # The generic fallback reports the first error line: the located one in
        # the real capture's order.
        assert first_tool_diagnostic(log) == "bad.sv:2: ERROR: expected ';'"


def test_yosys_0_70_verilog_error_is_a_design_diagnostic(tmp_path: Path) -> None:
    log = (_FIXTURES / "verilog_error_yosys_0_70.txt").read_text()
    converted = "// converted\nwire x;\nmodule dut(input clk);\n  wire bad = ;\nendmodule\n"

    outcome = _yosys_failure(tmp_path, "sv2v", log, converted)

    assert outcome.design_diagnostic is not None
    assert outcome.design_diagnostic.endswith(
        "sv2v_converted.v:3: ERROR: syntax error, unexpected TOK_ASSIGN"
    )
    assert "Offending module 'dut' is declared in:" in outcome.run_log
