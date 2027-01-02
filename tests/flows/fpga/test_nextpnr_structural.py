"""Reading what a nextpnr build's structure check wrote."""

import json
import shlex
import subprocess
from pathlib import Path

import pytest

from booley.flows.fpga.backends.nextpnr import structural as nextpnr_structural
from tests.time_budget import hang_guard_s

_RECORDED = Path(__file__).resolve().parents[2] / "fixtures/nextpnr_structural/recorded.json"
_NEXTPNR_STRUCTURES = json.loads(_RECORDED.read_text(encoding="utf-8"))


@pytest.mark.parametrize("design", [None, *_NEXTPNR_STRUCTURES])
def test_nextpnr_ignores_loops_only_for_a_traced_latch_or_loop(
    tmp_path: Path, design: str | None
) -> None:
    """Every build runs this command, so it must not load Booley's Flows and FuseSoC."""
    recorded = _NEXTPNR_STRUCTURES[design] if design else {"files": {}, "findings": []}
    for name, content in recorded["files"].items():
        text = content if isinstance(content, str) else json.dumps(content)
        (tmp_path / name).write_bytes(text.encode())
    python, *arguments = shlex.split(nextpnr_structural.ignore_loops()[len("$(") : -len(")")])

    answer = subprocess.run(
        [python, "-X", "importtime", *arguments],  # lists each import on stderr
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
        timeout=hang_guard_s(),
    )

    looped = any(finding["kind"] != "multi_driven" for finding in recorded["findings"])
    assert answer.stdout == ("--ignore-loops --detailed-timing-report\n" if looped else "")
    imported = {
        line.rpartition("|")[2].split(".")[0].strip() for line in answer.stderr.splitlines()
    }
    assert "json" in imported
    assert imported.isdisjoint({"booley", "fusesoc"})


def test_nextpnr_loop_with_no_single_owner_takes_no_waiver(tmp_path: Path) -> None:
    def top(cells: dict, nets: dict) -> bytes:
        netnames = {name: {"bits": [bit]} for name, bit in nets.items()}
        return json.dumps({"modules": {"top": {"cells": cells, "netnames": netnames}}}).encode()

    def gate(source: int, sink: int, **attributes: str) -> dict:
        ports = {"A": "input", "Y": "output"}
        connections = {"A": [source], "Y": [sink]}
        cell = {"type": "$_NOT_", "attributes": attributes}
        return cell | {"port_directions": ports, "connections": connections}

    elaborated = {
        "u": {"type": "$scopeinfo", "attributes": {"module": "m"}} | {"port_directions": {}},
        "v": {"type": "$scopeinfo", "attributes": {"module": "m"}} | {"port_directions": {}},
        "g": gate(9, 2, scopename="u", src="p"),
        "h": gate(9, 3, scopename="v", src="q"),
    }
    # The mapped ring carries both nets, and its gate matches the source of neither driver.
    (tmp_path / "structure.json").write_bytes(top({"r": gate(5, 5, src="z")}, {"a": 5, "b": 5}))
    (tmp_path / "elaborated.json").write_bytes(top(elaborated, {"a": 2, "b": 3}))
    (tmp_path / "drivers.txt").write_bytes(b"")

    (finding,) = nextpnr_structural.read_findings(tmp_path, "verilog") or ()

    assert (finding.module, finding.instance) == (None, None)


@pytest.mark.parametrize(
    ("parameters", "loops"),
    [
        ({}, 1),
        ({"A_REG": "1"}, 0),
        ({"PIPELINE_16x16_MULT_REG2": "1"}, 0),
        ({"BOTOUTPUT_SELECT": "01"}, 0),
        ({"TOPOUTPUT_SELECT": "01"}, 1),
    ],
    ids=["no-register", "input", "pipeline", "this-output", "other-output"],
)
def test_ice40_loop_through_a_multiplier_ends_at_a_register(
    tmp_path: Path, parameters: dict, loops: int
) -> None:
    """nextpnr takes each multiplier for a register, so only Booley sees the loop."""
    multiplier = {
        "type": "SB_MAC16",
        "attributes": {},
        "parameters": parameters,
        "port_directions": {"CLK": "input", "A": "input", "O": "output"},
        "connections": {"CLK": [2], "A": [2, *["0"] * 15], "O": list(range(2, 34))},
    }
    netnames = {"o": {"bits": list(range(2, 34))}}
    mapped = {"modules": {"top": {"cells": {"mac": multiplier}, "netnames": netnames}}}
    elaborated = {"modules": {"top": {"cells": {}, "netnames": {}}}}
    (tmp_path / "structure.json").write_bytes(json.dumps(mapped).encode())
    (tmp_path / "elaborated.json").write_bytes(json.dumps(elaborated).encode())
    (tmp_path / "drivers.txt").write_bytes(b"")

    findings = nextpnr_structural.read_findings(tmp_path, None) or ()

    assert [(f.kind, f.module) for f in findings] == [("comb_loop", None)] * loops


@pytest.mark.parametrize(
    ("kind", "pins", "registers", "cut"),
    [
        ("LUT4", ("A", "Z"), (), False),
        ("CCU2C", ("A0", "S0"), (), True),
        ("MULT18X18D", ("A0", "P0"), (), True),
        ("MULT18X18D", ("A0", "P0"), ("INPUTA",), True),
        ("MULT18X18D", ("A0", "P0"), ("INPUTA", "INPUTB"), False),
        ("MULT18X18D", ("A0", "P0"), ("OUTPUT",), False),
    ],
    ids=["latch", "carry", "multiplier", "one-input", "both-inputs", "output"],
)
def test_nextpnr_cuts_a_cell_that_feeds_itself(
    kind: str, pins: tuple[str, str], registers: tuple[str, ...], cut: bool
) -> None:
    """One pin of a carry cell or multiplier leads to outputs that the loop does not pass."""
    cell = {
        "type": kind,
        "port_directions": dict(zip(pins, ("input", "output"), strict=True)),
        "connections": {pin: [2] for pin in pins},
        "parameters": {f"REG_{name}_CLK": "CLK0" for name in registers},
    }

    assert nextpnr_structural.nextpnr_cuts_a_loop([cell]) is cut
