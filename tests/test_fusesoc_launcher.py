"""FuseSoC's launcher applies one run's option patch (ADR 0099)."""

from __future__ import annotations

import json
import subprocess
import sys
from importlib import import_module
from importlib.metadata import version
from pathlib import Path
from types import SimpleNamespace
from typing import NamedTuple

import pytest
import yaml
from fusesoc import coremanager

from tests.subprocess_budget import run_bounded_child

_CORE = """\
CAPI=2:
name: ::toy:0
filesets:
  rtl:
    files:
      - rtl/top.v: {file_type: verilogSource}
      - inc/defs.vh: {file_type: verilogSource, is_include_file: true, include_path: inc}
      - rtl/data.hex: {file_type: user, copyto: data.hex}
targets:
  tool_verilator: {default_tool: verilator, filesets: [rtl], toplevel: top, tools: {verilator: {verilator_options: [--coverage, -Wall]}}}
  flow_verilator: {flow: sim, filesets: [rtl], toplevel: top, flow_options: {tool: verilator, verilator_options: [--coverage, -Wall]}}
  tool_icarus: {default_tool: icarus, filesets: [rtl], toplevel: top, tools: {icarus: {iverilog_options: [-g2012]}}}
  flow_icarus: {flow: sim, filesets: [rtl], toplevel: top, flow_options: {tool: icarus, iverilog_options: [-g2012]}}
"""
_FILES = {"rtl/top.v": "module top;\n", "inc/defs.vh": "`define W 8\n", "rtl/data.hex": "ab\n"}


class Project(NamedTuple):
    tmp: Path
    root: Path

    def fusesoc(self, *args: str, option_patch: object) -> subprocess.CompletedProcess[str]:
        launcher = import_module("booley.fusesoc.launcher")
        config = ["--config", str(self.tmp / "fusesoc.conf"), "--cores-root", str(self.root)]
        command = [
            *launcher.launcher_command(option_patch=option_patch),
            *config,
            "run",
            "--build-root",
            "build",
            *args,
            "::toy:0",
        ]
        return run_bounded_child(command, cwd=self.tmp)


@pytest.fixture
def project(tmp_path: Path) -> Project:
    root = tmp_path / "proj"
    for name, text in {**_FILES, "toy.core": _CORE}.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_bytes(text.encode())
    (tmp_path / "fusesoc.conf").write_bytes(f"[main]\ncache_root = {tmp_path / 'c'}\n".encode())
    return Project(tmp_path, root)


def test_fusesoc_is_the_pinned_version() -> None:
    launcher, v = import_module("booley.fusesoc.launcher"), version("fusesoc")
    assert v == "2.4.7", f"FuseSoC {v}: re-check {launcher.LAUNCHER.name} (ADR 0099)"


def test_main_leaves_retired_root_options_to_fusesoc(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = coremanager.CoreDB
    monkeypatch.setitem(sys.modules, "fusesoc.main", SimpleNamespace(main=lambda: None))
    monkeypatch.setattr(coremanager, "CoreDB", coremanager.CoreDB)
    monkeypatch.setattr(sys, "argv", sys.argv)
    launcher = import_module("booley.fusesoc.launcher")
    argv = ["--stealth-core-root=.", f"--project-root={tmp_path}", "run"]
    launcher.main(argv)
    assert sys.argv == ["fusesoc", *argv]  # FuseSoC's own parser rejects them
    assert coremanager.CoreDB is database


def _snapshot(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}


@pytest.mark.parametrize("api", ["tool", "flow"])
@pytest.mark.parametrize("simulator", ["verilator", "icarus"])
def test_launcher_applies_an_option_patch(project: Project, api: str, simulator: str) -> None:
    launcher = import_module("booley.fusesoc.launcher")
    spaced = project.tmp / "booley refs"  # a space in the path must survive into the EDAM
    if simulator == "verilator":
        files = (
            launcher.PatchFile(str(spaced / "bridge.cpp"), "cppSource"),
            launcher.PatchFile(str(spaced / "bridge.h"), "cppSource", str(spaced)),
        )
        patch = launcher.OptionPatch(
            add_options={"verilator_options": ("--trace",)},
            remove_options={"verilator_options": ("--coverage",)},
            files=files,
        )
        key, expected = "verilator_options", ["-Wall", "--trace"]
    else:
        files = (launcher.PatchFile(str(spaced / "dump.sv"), "systemVerilogSource"),)
        patch = launcher.OptionPatch(
            add_options={"iverilog_options": ("-sbooley_vcd_dump",)},
            remove_options={},
            files=files,
        )
        key, expected = "iverilog_options", ["-g2012", "-sbooley_vcd_dump"]
    before = _snapshot(project.root)
    result = project.fusesoc("--setup", "--target", f"{api}_{simulator}", option_patch=patch)
    assert result.returncode == 0, result.stderr
    edam = yaml.safe_load(next(project.tmp.glob("build/**/*.eda.yml")).read_bytes())
    options = edam["flow_options"] if api == "flow" else edam["tool_options"][simulator]
    assert options[key] == expected
    for patched in files:
        assert any(patched.entry().items() <= f.items() for f in edam["files"])
    assert patch.unconfirmed(edam) == []
    assert _snapshot(project.root) == before  # the Project tree stays unchanged


@pytest.mark.parametrize("argument", ['--option-patch={"add_options":{}}'], ids=["bad"])
def test_main_rejects_malformed_leading_options(argument: str) -> None:
    with pytest.raises(SystemExit):
        import_module("booley.fusesoc.launcher").main([argument, "run"])


def test_option_patch_boundary_and_confirmation() -> None:
    launcher = import_module("booley.fusesoc.launcher")
    root = Path(sys.executable).anchor
    patch = launcher.OptionPatch({"o": ("-a",)}, {"o": ("-b",)}, (launcher.PatchFile(root, "x"),))
    assert launcher.OptionPatch.from_json(patch.to_json()) == patch
    for text in ("[]", '{"add_options":{"o":"-a"},"remove_options":{},"files":[]}'):
        with pytest.raises(ValueError, match="malformed option patch"):
            launcher.OptionPatch.from_json(text)
    relative = patch.to_json().replace(json.dumps(root)[1:-1], "rel")
    with pytest.raises(ValueError, match="not absolute"):
        launcher.OptionPatch.from_json(relative)
    edam = {"tool_options": {"t": {"o": ["-b"]}}}
    assert len(patch.unconfirmed(edam)) == 3  # no -a, still -b, no file
    assert patch.unconfirmed({}) == ["the build description has no single tool to patch"]
    with pytest.raises(RuntimeError, match="no single tool"):
        patch.apply({})
