"""Targets and Doctor supply nextpnr ``arch`` when the fpga-nextpnr flag is on."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from booley.flows.synth.recipe import synth_target_tools
from booley.fusesoc import target_setup
from booley.runtime.core_resolution import _CORE_RESOLVE_SNIPPET, inspection_setup_options
from booley.targets.catalog import TargetCatalog
from booley.targets.target_surface import detail_payload

_CORE = """\
CAPI=2:
name: ::demo:0
filesets:
  rtl:
    files:
      - rtl/top.sv: {{file_type: systemVerilogSource}}
      - timing.lpf: {{file_type: LPF}}
targets:
  fpga:
    flow: {flow}
    flow_options: {{tool: nextpnr, part: LFE5U-25F-6BG381C{arch}}}
    filesets: [rtl]
    toplevel: top
"""


def _project(root: Path, *, flow: str = "generic", arch: str = "", flag: bool = True) -> Path:
    (root / "rtl").mkdir(parents=True)
    (root / "rtl" / "top.sv").write_text("module top; endmodule\n", encoding="utf-8")
    (root / "timing.lpf").write_text('FREQUENCY PORT "clk" 25.0 MHz;\n', encoding="utf-8")
    arch_opt = f", arch: {arch}" if arch else ""
    (root / "demo.core").write_text(_CORE.format(flow=flow, arch=arch_opt), encoding="utf-8")
    toml = root / ".booley" / "config" / "booley.toml"
    toml.parent.mkdir(parents=True)
    text = "[flows.fpga]\n"
    if flag:
        text += '\n[features]\nenable = ["fpga-nextpnr"]\n'
    toml.write_text(text, encoding="utf-8")
    return root


def _doctor(root: Path) -> dict[str, object]:
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            _CORE_RESOLVE_SNIPPET,
            json.dumps([{"selector": "fpga", "build_key": "k"}]),
        ],
        cwd=root,
        text=True,
        capture_output=True,
        env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")},
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    line = next(
        item for item in proc.stdout.splitlines() if item.startswith("[[CORE_RESOLVE_JSON]]")
    )
    (row,) = json.loads(line.removeprefix("[[CORE_RESOLVE_JSON]]"))
    return row


def test_targets_and_doctor_resolve_ecp5_without_arch(tmp_path: Path) -> None:
    root = _project(tmp_path / "project")
    payload = detail_payload(
        root,
        "fpga",
        synth_tools=synth_target_tools,
        setup_options=inspection_setup_options(root, "fpga"),
    )
    assert "resolved_error" not in payload, payload.get("resolved_error")
    row = _doctor(root)
    assert row["ok"] is True, row
    handle = TargetCatalog.build(root).select("fpga")
    resolved = target_setup.resolve_target_handle(
        handle,
        build_root=root / "out-check",
        setup_options=target_setup.generic_nextpnr_setup_options(
            handle, TargetCatalog.build(root).declared_flow_options(handle)
        ),
    )
    assert resolved.flow_options["arch"] == "ecp5"


def test_written_arch_is_kept(tmp_path: Path) -> None:
    root = _project(tmp_path / "project", arch="ice40")
    payload = detail_payload(
        root,
        "fpga",
        synth_tools=synth_target_tools,
        setup_options=inspection_setup_options(root, "fpga"),
    )
    assert "resolved_error" not in payload, payload.get("resolved_error")
    catalog = TargetCatalog.build(root)
    handle = catalog.select("fpga")
    options = target_setup.generic_nextpnr_setup_options(
        handle, catalog.declared_flow_options(handle)
    )
    assert options == {}
    resolved = target_setup.resolve_target_handle(
        handle, build_root=root / "out-check", setup_options=options
    )
    assert resolved.flow_options["arch"] == "ice40"


def test_trellis_is_set_up_without_arch(tmp_path: Path) -> None:
    root = _project(tmp_path / "project", flow="trellis")
    payload = detail_payload(
        root,
        "fpga",
        synth_tools=synth_target_tools,
        setup_options=inspection_setup_options(root, "fpga"),
    )
    assert "resolved_error" not in payload, payload.get("resolved_error")
    row = _doctor(root)
    assert row["ok"] is True, row


def test_flag_off_still_requires_written_arch(tmp_path: Path) -> None:
    root = _project(tmp_path / "project", flag=False)
    payload = detail_payload(
        root,
        "fpga",
        synth_tools=synth_target_tools,
        setup_options=inspection_setup_options(root, "fpga"),
    )
    assert payload.get("resolved_error")
