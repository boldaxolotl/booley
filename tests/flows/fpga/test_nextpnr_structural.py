"""Reading what a nextpnr build's structure check wrote."""

import json
from pathlib import Path

import pytest

from booley.flows.fpga.backends.nextpnr import structural as nextpnr_structural

_RECORDED = Path(__file__).resolve().parents[2] / "fixtures/nextpnr_structural/recorded.json"
_NEXTPNR_STRUCTURES = json.loads(_RECORDED.read_text(encoding="utf-8"))


def test_nextpnr_ignores_loops_only_for_a_traced_latch_or_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    nextpnr_structural.print_ignore_loops()  # no trace
    for design, option in [("carry-chain", ""), ("ring", "--ignore-loops\n")]:
        for name, content in _NEXTPNR_STRUCTURES[design]["files"].items():
            text = content if isinstance(content, str) else json.dumps(content)
            (tmp_path / name).write_bytes(text.encode())
        nextpnr_structural.print_ignore_loops()
        assert capsys.readouterr().out == option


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
