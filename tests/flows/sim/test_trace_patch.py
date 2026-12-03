"""The trace patch a traced Simulation build asks the FuseSoC launcher for."""

from __future__ import annotations

import textwrap
from pathlib import Path

import pytest
import yaml

from booley.flows.sim.trace_recipe import TraceMode
from booley.fusesoc.fusesoc_registry import FuseSocError, resolve_target_handle
from booley.targets.catalog import TargetCatalog
from tests.flows.test_isolated_build_headers import real_fusesoc  # noqa: F401  (fixture)
from tests.fusesoc_test_support import CORE_TEXT
from tests.fusesoc_test_support import write_core as _write_core

_ICARUS_CORE = textwrap.dedent(
    """\
    CAPI=2:
    name: ::icarus_demo:0
    filesets:
      rtl:
        files:
          - rtl/dut.sv: {file_type: systemVerilogSource}
      tb:
        files:
          - tb/tb_dut.sv: {file_type: systemVerilogSource}
        tags: [tb]
      dump:
        files:
          - dv/booley_vcd_dump.sv: {file_type: systemVerilogSource}
    targets:
      sim:
        default_tool: icarus
        flow: sim
        flow_options:
          tool: icarus
          iverilog_options: [-g2012, -sbooley_vcd_dump]
        filesets: [rtl, tb]
        toplevel: tb_dut
    """
)
_CARRIED = {
    "absent": ("", ""),
    "fileset": ("filesets: [rtl, tb]", "filesets: [rtl, tb, dump]"),
    "filesets_append": ("filesets: [rtl, tb]", "filesets: [rtl, tb]\n    filesets_append: [dump]"),
}


def _resolved_edam(tmp_path: Path, core: str):
    """Resolve the ``sim`` Target of *core* with its trace patch; return the patch and the EDAM."""
    from booley.flows.sim.trace_patch import trace_option_patch

    _write_core(tmp_path / "ip", core)
    (tmp_path / "ip" / "dv").mkdir()
    (tmp_path / "ip" / "dv" / "booley_vcd_dump.sv").write_bytes(b"module authored;\nendmodule\n")
    handle = TargetCatalog.build(tmp_path).select("sim")
    patch = trace_option_patch(handle)
    resolved = resolve_target_handle(
        handle, build_root=tmp_path / "build", option_patch=patch.option_patch
    )
    (edam,) = resolved.build_root.rglob("*.eda.yml")
    return patch, yaml.safe_load(edam.read_bytes())


@pytest.mark.usefixtures("real_fusesoc")
@pytest.mark.parametrize("carried", list(_CARRIED))
@pytest.mark.parametrize("authored_root", [False, True], ids=["unrooted", "rooted"])
def test_icarus_dump_module_is_added_only_when_the_target_lacks_it(
    tmp_path: Path, carried: str, authored_root: bool
) -> None:
    from booley.flows.sim.trace_patch import packaged_vcd_dump_source

    old, new = _CARRIED[carried]
    core = _ICARUS_CORE.replace(old, new) if old else _ICARUS_CORE
    if not authored_root:
        core = core.replace(", -sbooley_vcd_dump]", "]")
    patch, edam = _resolved_edam(tmp_path, core)

    dumps = [f["name"] for f in edam["files"] if Path(f["name"]).name == "booley_vcd_dump.sv"]
    packaged = str(packaged_vcd_dump_source())
    assert len(dumps) == 1
    assert (dumps[0] == packaged) is (carried == "absent")
    assert edam["flow_options"]["iverilog_options"].count("-sbooley_vcd_dump") == 1
    assert "-g2012" in edam["flow_options"]["iverilog_options"]
    assert patch.mode is TraceMode.VCD_FIFO


@pytest.mark.usefixtures("real_fusesoc")
def test_legacy_target_without_a_flow_is_traced(tmp_path: Path) -> None:
    """A ``default_tool`` Target that declares no ``flow`` traces like a ``flow: sim`` one."""
    patch, edam = _resolved_edam(tmp_path, _ICARUS_CORE.replace("        flow: sim\n", ""))

    assert patch.mode is TraceMode.VCD_FIFO
    assert "-sbooley_vcd_dump" in edam["flow_options"]["iverilog_options"]


_VERILATOR_FST = ["--trace-fst", "-CFLAGS", "-DVM_TRACE_FMT_FST"]


@pytest.mark.usefixtures("real_fusesoc")
@pytest.mark.parametrize(
    ("declaration", "mode", "added"),
    [
        ("flow_options: {tool: verilator}", TraceMode.VCD_FIFO, True),
        (
            f"flow_options: {{tool: verilator, verilator_options: {_VERILATOR_FST}}}",
            TraceMode.NATIVE_FST,
            False,
        ),
        (
            f"tools: {{verilator: {{verilator_options: {_VERILATOR_FST}}}}}",
            TraceMode.NATIVE_FST,
            False,
        ),
    ],
    ids=["no-format", "flow-api-fst", "tool-api-fst"],
)
def test_verilator_patch_keeps_an_authored_recipe_or_adds_vcd(
    tmp_path: Path, declaration: str, mode: TraceMode, added: bool
) -> None:
    from booley.flows.sim.trace_patch import trace_option_patch

    core = CORE_TEXT.replace("    flow_options:\n      tool: verilator\n", f"    {declaration}\n")
    _write_core(tmp_path / "ip", core)
    patch = trace_option_patch(TargetCatalog.build(tmp_path).select("sim"))
    assert patch.mode is mode
    assert (patch.option_patch is not None) is added
    if added:
        assert patch.option_patch.add_options == {
            "verilator_options": ("--trace", "--trace-depth", "99")
        }


def test_trace_patch_rejects_unsupported_targets_and_recipes(tmp_path: Path) -> None:
    from booley.flows.sim.trace_patch import trace_option_patch

    lint = CORE_TEXT.replace("    flow: sim\n", "    flow: lint\n")
    _write_core(tmp_path / "lint", lint)
    with pytest.raises(FuseSocError, match="trace unsupported"):
        trace_option_patch(TargetCatalog.build(tmp_path / "lint").select("sim"))
    saif = CORE_TEXT.replace(
        "      tool: verilator\n",
        "      tool: verilator\n      verilator_options: [--trace-saif]\n",
    )
    _write_core(tmp_path / "saif", saif)
    with pytest.raises(FuseSocError, match="SAIF tracing is not supported"):
        trace_option_patch(TargetCatalog.build(tmp_path / "saif").select("sim"))


@pytest.mark.parametrize("kind", ["missing", "directory"])
def test_packaged_dump_source_must_resolve_to_regular_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    from booley.flows.sim.trace_patch import packaged_vcd_dump_source

    refs = tmp_path / "refs"
    refs.mkdir()
    if kind == "directory":
        (refs / "booley_vcd_dump.sv").mkdir()
    monkeypatch.setattr("booley.runtime.paths.refs_dir", lambda: refs)

    with pytest.raises(FuseSocError, match="packaged trace dump module is not a regular file"):
        packaged_vcd_dump_source()
