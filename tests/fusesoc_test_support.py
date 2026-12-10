"""Shared FuseSoC core fixtures for adapter and Simulation tests.

``fusesoc_setup_runner`` fakes the ``fusesoc run --setup`` command.
"""

from __future__ import annotations

import itertools
import subprocess
import textwrap
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import pytest

from booley.fusesoc import core_discovery
from booley.fusesoc.core_discovery import read_core
from booley.targets.domain import FuseSocError
from tests.conftest import symlink_or_skip

CORE_TEXT = textwrap.dedent(
    """\
    CAPI=2:
    name: ::demo_core:0
    description: spike core

    filesets:
      rtl:
        files:
          - rtl/counter_pkg.sv: {file_type: systemVerilogSource}
          - rtl/counter.sv: {file_type: systemVerilogSource}
      tb:
        files:
          - tb/tb_counter.sv: {file_type: systemVerilogSource}
        tags: [tb]

    targets:
      default:
        filesets: [rtl]
      sim:
        default_tool: verilator
        flow: sim
        flow_options:
          tool: verilator
        filesets: [rtl, tb]
        toplevel: tb_counter
    """
)

# #5077: children merge a base with ``<<:`` and add their own ``flow_options`` keys.
INHERITED_CORE_TEXT = textwrap.dedent(
    """\
    CAPI=2:
    name: booley::inherit:0
    filesets:
      rtl:
        files: [rtl/top.sv]
    targets:
      synth_base: &synth_base
        flow: generic
        filesets: [rtl]
        flow_options:
          synth_mode: logical
          frontend: slang
          booley: {doctor: [synth]}
      synth_child:
        <<: *synth_base
        flow_options: {tool: yosys, arch: xilinx}
      sim_base: &sim_base
        flow: sim
        filesets: [rtl]
        flow_options: {cocotb_module: test_top, verilator_options: [--timing]}
      sim_child:
        <<: *sim_base
        flow_options: {tool: verilator}
    """
)


def touch_declared_sources(core: Path) -> None:
    """Create empty files for every literal fileset path *core* declares."""
    try:
        doc = read_core(core)
    except FuseSocError:
        return
    filesets = doc.get("filesets")
    if not isinstance(filesets, dict):
        return
    for fileset in filesets.values():
        files = fileset.get("files") if isinstance(fileset, dict) else None
        if not isinstance(files, list):
            continue
        for entry in files:
            if isinstance(entry, str):
                name = entry
            elif isinstance(entry, dict) and len(entry) == 1:
                name = str(next(iter(entry)))
            else:
                continue
            if name.endswith("booley_vcd_dump.sv"):
                continue
            path = core.parent / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()


def write_core(directory: Path, text: str = CORE_TEXT, *, create_sources: bool = True) -> Path:
    """Write a core fixture and create its declared source files by default."""
    directory.mkdir(parents=True, exist_ok=True)
    core = directory / "design.core"
    core.write_text(text, encoding="utf-8")
    if create_sources:
        touch_declared_sources(core)
    return core


def symlinked_booley_dir(project: Path, external: Path) -> Path:
    """Make ``<project>/.booley`` a directory symlink to *external* (#2157).

    Creates *external* and its ``cores/`` directory; skips the test on hosts
    that cannot create symlinks. Returns *external*.
    """
    (external / "cores").mkdir(parents=True)
    symlink_or_skip(project / ".booley", external, target_is_directory=True)
    return external


def fusesoc_setup_runner(
    *,
    edam: tuple[Path, str] | None = None,
    edams: Mapping[str, tuple[str, str]] | None = None,
    returncode: int = 0,
    stderr: str = "",
    error: OSError | None = None,
    calls: list[dict[str, object]] | None = None,
) -> Callable[..., subprocess.CompletedProcess[str]]:
    """Stand-in for the ``fusesoc run --setup`` subprocess.

    Records each call (``cmd`` plus keywords) in *calls*, raises *error* when
    given, else writes ``edam`` (path, text) as FuseSoC would and returns
    *returncode* with *stderr*. *edams* maps each core VLNV (the positional
    argument) to an EDAM (path relative to the command's ``--build-root``,
    text), written only for the core being set up.
    """

    def run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if calls is not None:
            calls.append({"cmd": cmd, **kwargs})
        if error is not None:
            raise error
        if edam is not None:
            path, text = edam
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        if edams is not None and cmd[-1] in edams:
            relative, text = edams[cmd[-1]]
            path = Path(cmd[cmd.index("--build-root") + 1]) / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        return subprocess.CompletedProcess(cmd, returncode, stdout="", stderr=stderr)

    return run


def is_fusesoc_command(command: list[str]) -> bool:
    """Whether *command* is ``fusesoc`` or Booley's launcher (ADR 0099); it must not import FuseSoC."""
    return any(Path(arg).stem in {"fusesoc", "launcher"} for arg in command[:3])


def edit_while_read(monkeypatch: pytest.MonkeyPatch, core: Path) -> None:
    """Change *core* between reads, so no Target catalog can be built from it."""
    read_bytes = Path.read_bytes
    revisions = itertools.count()

    def edited(path: Path) -> bytes:
        if path.name == core.name:
            return read_bytes(path) + f"# revision {next(revisions)}\n".encode()
        return read_bytes(path)

    monkeypatch.setattr(Path, "read_bytes", edited)


_SIM_TARGET = "targets:\n  sim:\n    flow: sim\n    flow_options: {tool: verilator}\n"
_DEP_RTL = (
    "CAPI=2:\nname: acme:ip:dep:1.0\nfilesets:\n"
    "  rtl: {files: [rtl/dep.sv], file_type: systemVerilogSource%s}\n"
    "targets:\n  default: {filesets: [rtl]}\n"
)
_TOP_DEPENDING = (
    "CAPI=2:\nname: acme:ip:top:1.0\nfilesets:\n"
    "  rtl: {files: [rtl/top.sv], file_type: systemVerilogSource, depend: ['%s']}\n"
    + _SIM_TARGET
    + "    filesets: [rtl]\n    toplevel: top\n"
)
# Projects on which conservative static inventory and active Target inspection
# answer differently (#6983).
COMPARISON_PROJECTS: dict[str, dict[str, str]] = {
    "conditional": {
        "rtl/dut.sv": "module dut; endmodule\n",
        "tb/vl.sv": "",
        "tb/ic.sv": "",
        "top.core": "CAPI=2:\nname: acme:ip:top:1.0\nfilesets:\n"
        "  rtl: {files: [rtl/dut.sv], file_type: systemVerilogSource}\n"
        "  vl: {files: [tb/vl.sv], file_type: systemVerilogSource, tags: [tb]}\n"
        "  ic: {files: [tb/ic.sv], file_type: systemVerilogSource, tags: [tb]}\n"
        + _SIM_TARGET
        + "    filesets: [rtl, 'tool_verilator ? (vl)', 'tool_icarus ? (ic)']\n"
        "    toplevel: vl\n",
    },
    "version": {
        "rtl/top.sv": "",
        "dep/rtl/dep.sv": "",
        "top.core": _TOP_DEPENDING % ">=acme:ip:dep:2.0",
        "dep/dep.core": _DEP_RTL % "",
    },
    "rejected": {
        "rtl/top.sv": "",
        "dep/rtl/dep.sv": "",
        "top.core": _TOP_DEPENDING % "acme:ip:dep",
        "dep/dep.core": _DEP_RTL % ", bogus: 1",
    },
    "inherited": {
        "rtl/top.sv": "",
        "dep/tb/harness.cpp": "",
        "top.core": _TOP_DEPENDING % "acme:ip:dep",
        "dep/dep.core": "CAPI=2:\nname: acme:ip:dep:1.0\nfilesets:\n"
        "  harness: {files: [tb/harness.cpp], file_type: cppSource}\n"
        "targets:\n  default: {filesets: [harness]}\n",
    },
}


def write_comparison_project(root: Path, case: str) -> Path:
    """Write one ``COMPARISON_PROJECTS`` case under *root* and return its resolved root."""
    for relative, text in COMPARISON_PROJECTS[case].items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode("utf-8"))
    return root.resolve()


def count_core_reads(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record the file name of every ``.core`` YAML read while *monkeypatch* is active."""
    reads: list[str] = []
    real_read_core = core_discovery.read_core

    def counting_read_core(core_file: Path | str) -> dict[str, Any]:
        reads.append(Path(core_file).name)
        return real_read_core(core_file)

    # A spy, not a stand-in: it delegates to the real read. How often a .core is read
    # is visible through no public entry point.
    monkeypatch.setattr(core_discovery, "read_core", counting_read_core)
    return reads
