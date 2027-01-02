"""``booley targets <name>`` and deep Doctor set up nextpnr Targets that write no ``arch`` (#8556).

Real FuseSoC and Edalize resolve every Target; only the Sandbox around them is a stand-in.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import yaml

from booley.runtime.runtime_context import RuntimeLocation
from tests.harness.doctor_host_support import answer_doctor_commands
from tests.harness.test_doctor_deep_execution import _deep_run, _project, _sandbox_project
from tests.harness.test_targets_cmd import _run
from tests.sandbox_venue_fake import place
from tests.time_budget import hang_guard_s

_REAL_RUN = subprocess.run  # the Doctor host fake answers commands in its place
_ECP5 = "tool: nextpnr, part: LFE5U-25F-6BG381C"
_TARGETS = {  # name: (flow, flow_options)
    "fpga_ecp5": ("generic", _ECP5),
    "fpga_ice40": ("generic", "tool: nextpnr, part: iCE40HX8K-CT256"),
    "fpga_written": ("generic", f"{_ECP5}, arch: ice40"),
    "fpga_trellis": ("trellis", _ECP5),
    "fpga_unreadable": ("generic", _ECP5),
}
_WITHOUT_FLAG = {
    "fpga_ecp5": "failed",
    "fpga_ice40": "failed",
    "fpga_written": "ice40",
    "fpga_trellis": None,  # Edalize refuses the option there, and sets ``ecp5`` itself
    "fpga_unreadable": "failed",
}
_WITH_FLAG = _WITHOUT_FLAG | {"fpga_ecp5": "ecp5", "fpga_ice40": "ice40"}


def _nextpnr_project(root: Path):
    project = _project(root)
    for name, (flow, options) in _TARGETS.items():
        (root / f"{name}.core").write_text(
            f"CAPI=2:\nname: ::{name}:0\nfilesets:\n  rtl:\n    files:\n"
            "      - rtl/dut.sv: {file_type: systemVerilogSource}\ntargets:\n"
            f"  {name}:\n    flow: {flow}\n    filesets: [rtl]\n    toplevel: dut\n"
            f"    flow_options: {{{options}, booley: {{doctor: [fpga]}}}}\n",
            encoding="utf-8",
        )
    return project


def _enable_flag_and_lose_a_core(project, monkeypatch, feature_flags) -> None:
    """Turn the flag on; ``fpga_unreadable`` stays listed, but its core can no longer be read."""
    feature_flags.enable(project.booley_dir, "fpga-nextpnr")
    read_text = Path.read_text

    def read(path, *args, **kwargs):
        if path.name == "fpga_unreadable.core":
            raise OSError("Input/output error")
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read)


def _outcome(error: str | None, build_root: Path) -> str | None:
    """The ``arch`` in the one build description a setup left, or "failed"."""
    if error:
        return "failed"
    (edam,) = build_root.rglob("*.eda.yml")
    with edam.open(encoding="utf-8") as stream:
        return yaml.safe_load(stream)["flow_options"].get("arch")


def test_targets_detail_derives_the_arch_a_nextpnr_target_omits(
    tmp_path, monkeypatch, capsys, feature_flags
):
    project = _nextpnr_project(tmp_path)
    place(monkeypatch, RuntimeLocation.ISSUED_SANDBOX)

    def outcomes():
        found = {}
        for name in _TARGETS:
            assert _run(tmp_path, name, "--json") == 0
            detail = json.loads(capsys.readouterr().out)
            build_root = tmp_path / detail.get("resolved", {}).get("build_root", "")
            found[name] = _outcome(detail.get("resolved_error"), build_root)
        return found

    assert outcomes() == _WITHOUT_FLAG
    _enable_flag_and_lose_a_core(project, monkeypatch, feature_flags)
    assert outcomes() == _WITH_FLAG


def test_deep_doctor_derives_the_arch_a_nextpnr_target_omits(tmp_path, monkeypatch, feature_flags):
    project = _sandbox_project(tmp_path, monkeypatch, _nextpnr_project)
    trees = project.booley_dir / "build" / "core-resolve"
    found = {}

    def answer(argv, _env):
        if "[[CORE_RESOLVE_JSON]]" not in argv[-2]:
            return None
        env = {**os.environ, "PYTHONPATH": str(Path(__file__).parents[2] / "src")}
        command = [sys.executable, *argv[1:]]
        run_args = {"cwd": tmp_path, "env": env, "capture_output": True, "text": True}
        ran = _REAL_RUN(command, timeout=hang_guard_s(), **run_args)
        verdicts = json.loads(ran.stdout.rpartition("[[CORE_RESOLVE_JSON]]")[2])
        errors = {row["selector"]: row.get("err") for row in verdicts}
        keys = {row["selector"]: row["build_key"] for row in json.loads(argv[-1])}
        found.update({name: _outcome(errors[name], trees / keys[name]) for name in _TARGETS})
        return ran

    answer_doctor_commands(monkeypatch, answer)
    _deep_run(project)
    assert found == _WITHOUT_FLAG

    _enable_flag_and_lose_a_core(project, monkeypatch, feature_flags)
    result, _record = _deep_run(project)
    assert found == _WITH_FLAG
    assert [f.subject for f in result.findings if f.check_id == "core.resolve"] == [
        "fpga_unreadable"
    ]
