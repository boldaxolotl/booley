"""Find the latches and combinational loops in the netlist ``structure.ys`` wrote.

``build.sh`` runs this file by its path, just before nextpnr. Import only the standard library
here, so that no build loads Booley's Flows and FuseSoC to answer one question.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Iterable, Iterator, Mapping
from pathlib import Path
from typing import Any

# The only inputs of these cells with a path to an output: a memory write waits for the clock.
_ARC_INPUTS = {"TRELLIS_DPR16X4": ("RAD",), "DCCA": ("CLKI",), "DCSC": ("CLK0", "CLK1")}
_ARC_INPUTS["SB_MAC16"] = ("A", "B", "C", "D", "CI", "ACCUMCI", "SIGNEXTIN")
_ARC_INPUTS["SB_MAC16"] += ("ADDSUBTOP", "ADDSUBBOT", "OLOADTOP", "OLOADBOT")


def read_top(path: Path) -> tuple[str, dict[str, Any]]:
    ((name, module),) = json.loads(path.read_text(encoding="utf-8"))["modules"].items()
    return name, module


def cell_outputs(cell: Mapping[str, Any]) -> Iterator[tuple[str, list[Any]]]:
    for port, direction in cell["port_directions"].items():
        if direction == "output":
            yield port, cell["connections"][port]


def latches_and_arcs(
    cells: Iterable[Mapping[str, Any]],
) -> tuple[list[Mapping[str, Any]], list[tuple[Any, Any]]]:
    """The latches among the mapped *cells*, and the arcs of all the others."""
    latches: list[Mapping[str, Any]] = []
    arcs: list[tuple[Any, Any]] = []
    for cell in cells:
        if cell["type"].startswith("$_DLATCH"):
            latches.append(cell)
        else:
            arcs += cell_arcs(cell)
    return latches, arcs


def cell_arcs(cell: Mapping[str, Any]) -> Iterator[tuple[Any, Any]]:
    """Each input bit of a combinational *cell* with each output bit it reaches."""
    kind, directions = cell["type"], cell["port_directions"]
    for sink, sinks in cell_outputs(cell):
        for source, sources in cell["connections"].items():
            if directions[source] != "input":
                continue
            if kind == "CCU2C" and sink == "S0" and source.endswith("1"):
                continue  # the first sum bit comes before the second lane
            if kind in _ARC_INPUTS and source not in _ARC_INPUTS[kind]:
                continue
            if kind == "MULT18X18D" and source[0] not in "AB":
                continue
            reached = sinks
            if kind == "SB_MAC16":
                reached = _unregistered(cell["parameters"], source, sink, sinks)
            yield from ((s, t) for s in sources for t in reached)


def _unregistered(
    parameters: Mapping[str, str], source: str, sink: str, sinks: list[Any]
) -> list[Any]:
    """The bits of output *sink* of an ``SB_MAC16`` that *source* reaches without a register."""
    value = {name: int(bits, 2) for name, bits in parameters.items()}
    pipelined = source in "AB" and any(on for name, on in value.items() if "MULT_REG" in name)
    if pipelined or value.get(f"{source}_REG"):
        return []
    if sink != "O":
        return sinks
    halves = (("BOTOUTPUT_SELECT", sinks[:16]), ("TOPOUTPUT_SELECT", sinks[16:]))
    return [bit for name, half in halves if value.get(name) != 1 for bit in half]


def find_loops(arcs: Iterable[tuple[Any, Any]]) -> list[list[int]]:
    """The groups of net bits that reach one another through *arcs*."""
    after: dict[int, set[int]] = {}
    before: dict[int, set[int]] = {}
    for source, sink in arcs:
        if isinstance(source, int) and isinstance(sink, int):  # not a constant
            after.setdefault(source, set()).add(sink)
            before.setdefault(sink, set()).add(source)
    unseen = set(after)
    order = [bit for root in after for bit in _walk(root, after, unseen)]
    unseen = set(order)
    groups = [_walk(root, before, unseen) for root in reversed(order)]
    return [group for group in groups if len(group) > 1 or (group and group[0] in after[group[0]])]


def _walk(root: int, arcs: Mapping[int, set[int]], unseen: set[int]) -> list[int]:
    """The *unseen* bits *root* reaches, each after those it reaches; they are seen then."""
    order: list[int] = []
    todo = [(root, False)]
    while todo:
        bit, done = todo.pop()
        if done:
            order.append(bit)
        elif bit in unseen:
            unseen.remove(bit)
            todo += [(bit, True), *((other, False) for other in arcs.get(bit, ()))]
    return order


def print_ignore_loops(structure: Path) -> None:
    """Print nextpnr's loop options: it refuses every loop, and each latch is one by then.

    The path it then lists as the worst may go round a loop instead of back to the register,
    so Booley also asks for the timing of each endpoint.
    """
    try:
        _, mapped = read_top(structure)
    except (OSError, ValueError):  # the check did not finish
        return
    latches, arcs = latches_and_arcs(mapped["cells"].values())
    if latches or find_loops(arcs):
        print("--ignore-loops --detailed-timing-report")


if __name__ == "__main__":
    print_ignore_loops(Path(sys.argv[1]))
