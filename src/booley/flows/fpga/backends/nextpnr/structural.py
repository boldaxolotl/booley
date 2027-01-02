"""Trace latches, combinational loops and multi-driven nets of a nextpnr build to modules (ADR 0109).

``structure.ys`` runs in a Yosys process of its own, so it cannot change the build. It reads
two designs ``synth.ys`` saved: the elaborated one, where each cell still names its
instance, and the mapped one, just before Yosys turns latches into LUT loops. A latch or loop
counts when the mapped design has it, a multi-driven net when the elaborated one does; the
driver in the elaborated design names the owner.
"""

from __future__ import annotations

import json
import re
import shlex
import sys
from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

import booley
from booley.flows import synth_waivers, yosys_frontend

_Kind = synth_waivers.StructuralFindingKind
_Finding = synth_waivers.StructuralFinding
_Scope = tuple[str, ...]  # instance names from the top module down; a name may hold dots

SCRIPT = "structure.ys"
LOOP_CELLS = "loop_cells.v"
STRUCTURE = "structure.json"
_ELABORATED_IL, _MAPPED_IL = "elaborated.il", "mapped.il"
_ELABORATED, _DRIVERS = "elaborated.json", "drivers.txt"
OUTPUTS = (STRUCTURE, _ELABORATED_IL, _MAPPED_IL, _ELABORATED, _DRIVERS)
READ_OUTPUTS = (STRUCTURE, _ELABORATED, _DRIVERS)  # what read_findings reads

_MODULE_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_$]*")
_FLATTEN = "setattr -mod -unset keep_hierarchy; flatten -scopename"
_GATES = "t:$_*_ t:$_DLATCH* %d t:$_TBUF_ %d"
# Every cell with a path from an input to an output. Yosys leaves a multiplier's registers out.
_COMBINATIONAL = (
    f"{_GATES} t:MULT18X18D r:REG_*=CLK* %d "
    "t:LUT4 t:PFUMX t:L6MUX21 t:CCU2C t:TRELLIS_DPR16X4 t:DCCA t:DCSC %u %u %u %u %u %u %u"
)
_ICE40_COMBINATIONAL = f"{_GATES} t:SB_LUT4 t:SB_CARRY t:SB_GB t:SB_MAC16 %u %u %u %u"
# Yosys keeps each iCE40 carry and the LUT beside it in one cell until after abc9.
_ICE40_CARRY = "t:$__ICE40_CARRY_WRAPPER"
# The only inputs of these cells with a path to an output: a memory write waits for the clock.
_ARC_INPUTS = {"TRELLIS_DPR16X4": ("RAD",), "DCCA": ("CLKI",), "DCSC": ("CLK0", "CLK1")}
_ARC_INPUTS["SB_MAC16"] = ("A", "B", "C", "D", "CI", "ACCUMCI", "SIGNEXTIN")
_ARC_INPUTS["SB_MAC16"] += ("ADDSUBTOP", "ADDSUBBOT", "OLOADTOP", "OLOADBOT")
# The cells nextpnr times a path through, and those where one pin leads to several outputs.
_ONE_OUTPUT = ("SB_LUT4", "SB_CARRY", "SB_GB", "LUT4", "PFUMX", "L6MUX21", "DCCA", "DCSC")
_MORE_OUTPUTS = ("CCU2C", "TRELLIS_DPR16X4", "MULT18X18D")
# The LUT of each latch and gate: its init value, then what its first three inputs are.
_LOOP_LUTS = {"DLATCH_N": "E2E2 D E Q", "DLATCH_P": "E2E2 Q E D", "MUX": "E2E2 A S B"}
_LOOP_LUTS |= {"NOT": "5555 A A A", "AND": "8888 A B B", "NAND": "7777 A B B", "OR": "EEEE A B B"}
_LOOP_LUTS |= {"NOR": "1111 A B B", "XOR": "6666 A B B", "XNOR": "9999 A B B"}
_LOOP_LUTS |= {"ANDNOT": "2222 A B B", "ORNOT": "BBBB A B B"}
_ICE40_CARRY_MAP = """\
module \\$__ICE40_CARRY_WRAPPER (input A, B, CI, I0, I3, output CO, O);
  parameter LUT = 0;
  parameter I3_IS_CI = 0;
  SB_CARRY carry (.I0(A), .I1(B), .CI(CI), .CO(CO));
  SB_LUT4 #(.LUT_INIT(LUT)) lut (.I0(I0), .I1(A), .I2(B), .I3(I3_IS_CI ? CI : I3), .O(O));
endmodule
"""
# ``scc`` works on whole cells, so it only narrows the design down for read_findings.
_STRUCTURE_YS = f"""\
read_rtlil {_ELABORATED_IL}
{_FLATTEN}
simplemap t:$buf
select A:top
write_json -selected {_ELABORATED}
select -clear
tribuf -logic
deminout
tee -q -o {_DRIVERS} check
design -reset
read_rtlil {_MAPPED_IL}
{_FLATTEN}
select -set combinational {_COMBINATIONAL}
scc -all_cell_types -set_attr booley_loop 1 @combinational w:* %u
select -set found a:booley_loop t:$_DLATCH* %u
delete c:* @found %d
select A:top
write_json -selected {STRUCTURE}
"""
_CONFLICT_RE = re.compile(
    r"^Warning: (?:multiple conflicting drivers for (.+?)(?: \[\d+\])?|"
    r"Drivers conflicting with a constant.*):\n((?:    .*\n)+)",
    re.MULTILINE,
)
_DRIVER_RE = re.compile(r"port \S+ of cell (\S+) ")
# Cells that only pass a value on: slang builds an incomplete ``always_comb`` as a loop of them.
_HOLD_CELLS = frozenset({"$mux", "$pmux", "$bwmux", "$pos"})


def synth_commands(
    top: str,
    *,
    ice40: bool,
    modules: Sequence[str],
    frontend: str,
    netlist: str,
    options: Sequence[str],
) -> list[str]:
    """Synthesis after the RTL is read: save both designs, and keep *modules* as blocks."""
    if invalid := [module for module in modules if not _MODULE_NAME.fullmatch(module)]:
        raise ValueError(
            "fpga: Yosys cannot keep the hierarchy of Synth Waiver module(s) that are "
            f"not plain identifiers: {', '.join(map(repr, invalid))}"
        )
    kept = [
        pattern
        for module in sorted(set(modules))
        for pattern in yosys_frontend.module_patterns(module, frontend=frontend, top=top)
    ]
    tool = "synth_ice40" if ice40 else "synth_ecp5"
    synth = " ".join([tool, "-top", top, "-latches info", *options, "-run"])
    # The model tells Yosys the ports and paths of the carry cell.
    model = "read_verilog -D ICE40_HX -icells -lib -specify +/ice40/abc9_model.v"
    loops = f"-set_attr booley_loop 1 {_GATES}"
    if ice40:
        loops = f"-specify {loops} {_ICE40_CARRY} %u"
    return [
        # synth_ice40 elaborates deferred RTL itself: doing that first would change nextpnr's results.
        *([f"{synth} begin:flatten"] if ice40 else []),
        f"write_rtlil {_ELABORATED_IL}",
        *([f"setattr -mod -set keep_hierarchy 1 {' '.join(kept)}"] if kept else []),
        f"{synth} {'flatten' if ice40 else 'begin'}:map_luts",
        f"write_rtlil {_MAPPED_IL}",
        # abc9 breaks each loop once, so it fails on a latch fed by itself and on crossing loops.
        # A LUT of its own is no loop to it. Without a latch or loop this maps nothing.
        *([model] if ice40 else []),
        f"scc {loops} w:* %u",
        f"techmap -map {LOOP_CELLS} t:$_DLATCH* a:booley_loop %u",
        f"{synth} map_luts:json",
        # Outside the kept blocks again, nextpnr and Booley see each clock's whole path.
        "setattr -mod -unset keep_hierarchy; setattr -unset keep_hierarchy; flatten",
        # The open input of a kept block must not pass for a driven net.
        *(["setundef -undriven -undef A:top"] if ice40 else []),
        f"write_json {netlist}",
    ]


def write_scripts(work_root: Path, *, ice40: bool) -> dict[str, str]:
    """Write the check and the map that gives each latch and loop gate its own LUT.

    Return their texts by name.
    """
    lut, init_name, pins = (
        ("SB_LUT4", "LUT_INIT", "I0 I1 I2 I3 O") if ice40 else ("LUT4", "INIT", "A B C D Z")
    )
    in0, in1, in2, in3, out = pins.split()
    cells = []
    for gate, row in _LOOP_LUTS.items():
        init, a, b, c = row.split()
        output = "Q" if gate.startswith("DLATCH") else "Y"
        inputs = ", ".join(sorted({a, b, c} - {output}))
        cells.append(
            f"module \\$_{gate}_ (input {inputs}, output {output});\n"
            f"  {lut} #(.{init_name}(16'h{init})) _TECHMAP_REPLACE_ "
            f"(.{in0}({a}), .{in1}({b}), .{in2}({c}), .{in3}(1'b0), .{out}({output}));\nendmodule\n"
        )
    structure = _STRUCTURE_YS
    if ice40:
        cells.append(_ICE40_CARRY_MAP)
        structure = structure.replace(_COMBINATIONAL, _ICE40_COMBINATIONAL).replace(
            f"read_rtlil {_MAPPED_IL}\n",
            f"read_rtlil {_MAPPED_IL}\ntechmap -map {LOOP_CELLS} {_ICE40_CARRY}\n",
        )
    scripts = {SCRIPT: structure, LOOP_CELLS: "".join(cells)}
    for name, text in scripts.items():
        (work_root / name).write_text(text, encoding="utf-8", newline="\n")
    return scripts


def ignore_loops() -> str:
    """Shell text for nextpnr's loop options, when Booley's own trace has a loop."""
    program = (
        "import sys; sys.path.insert(0, sys.argv[1]); "
        f"from {__package__} import structural; structural.print_ignore_loops()"
    )
    source = Path(booley.__file__).parents[1].as_posix()
    return f"$({shlex.join([Path(sys.executable).as_posix(), '-c', program, source])})"


def print_ignore_loops() -> None:
    """In the build directory: nextpnr refuses every loop, and each latch is one by then.

    The path it then lists as the worst may go round a loop instead of back to the register,
    so Booley also asks for the timing of each endpoint.
    """
    findings = read_findings(Path(), None) or ()
    if any(finding.kind in (_Kind.LATCH, _Kind.COMB_LOOP) for finding in findings):
        print("--ignore-loops --detailed-timing-report")


def read_findings(work_root: Path, frontend: str | None) -> tuple[_Finding, ...] | None:
    """One finding per latch bit, loop and multi-driven net; None when the check did not finish."""
    try:  # structure.ys writes this file last, so the other two are complete
        _, mapped = _read_top(work_root / STRUCTURE)
    except (OSError, ValueError):
        return None
    conflicts = _CONFLICT_RE.findall((work_root / _DRIVERS).read_text(encoding="utf-8"))
    if not conflicts and not mapped["cells"]:
        return ()
    rtl = _Rtl(work_root / _ELABORATED, frontend)
    nets = {net or drivers: _DRIVER_RE.findall(drivers) for net, drivers in conflicts}
    findings = [
        rtl.finding(
            _Kind.MULTI_DRIVEN, {_scope(rtl.cells[cell]) for cell in cells if cell in rtl.cells}
        )
        for cells in nets.values()
    ]
    findings += _mapped_findings(mapped, rtl)
    return tuple(sorted(findings, key=lambda f: (f.kind, f.instance or "", f.instances)))


def _read_top(path: Path) -> tuple[str, dict[str, Any]]:
    ((name, module),) = json.loads(path.read_text(encoding="utf-8"))["modules"].items()
    return name, module


def _scope(cell: Mapping[str, Any]) -> _Scope:
    """The instance ``flatten`` moved *cell* out of; empty for the top module."""
    attributes = cell["attributes"]
    path = attributes.get("scopename") or attributes.get("hdlname", "").rpartition(" ")[0]
    return tuple(path.split())


def _outputs(cell: Mapping[str, Any]) -> Iterator[tuple[str, list[Any]]]:
    for port, direction in cell["port_directions"].items():
        if direction == "output":
            yield port, cell["connections"][port]


class _Rtl:
    """The elaborated design: the cell that drives each net, and the nets that hold a value."""

    def __init__(self, path: Path, frontend: str | None) -> None:
        top, module = _read_top(path)
        self.cells: dict[str, Any] = module["cells"]
        self._modules: dict[_Scope, str | None] = {(): top if frontend else None} | {
            tuple(cell["attributes"].get("hdlname", name).split()): yosys_frontend.definition_name(
                cell["attributes"]["module"], frontend=frontend, top=top
            )
            if frontend
            else None
            for name, cell in self.cells.items()
            if cell["type"] == "$scopeinfo"
        }
        self.bits = {
            (name, index): bit
            for name, net in module["netnames"].items()
            for index, bit in enumerate(net["bits"])
        }
        self.drivers = _drivers(self.cells.values())
        holds = _loops(arc for cell in self.cells.values() for arc in _hold_arcs(cell))
        scopes = [{_scope(self.drivers[bit]) for bit in loop} for loop in holds]
        # The instance whose latch a net is, by the net; slang only.
        self.held = {
            bit: (min(loop), scope)
            for loop, (scope, *others) in zip(holds, scopes, strict=True)
            if not others
            for bit in loop
        }

    def finding(self, kind: _Kind, owners: Collection[_Scope | None]) -> _Finding:
        """*kind* in the deepest instance that holds all *owners*; None is an unknown one."""
        known = [owner for owner in owners if owner is not None]
        if len(known) < len(owners):
            return _Finding(kind, None, None)
        path = max((p for p in self._modules if all(o[: len(p)] == p for o in known)), key=len)
        module = self._modules[path]
        spans = kind is _Kind.COMB_LOOP and len(known) > 1
        return _Finding(
            kind,
            module,
            None if module is None else ".".join(path),
            instances=tuple((".".join(o), self._modules[o]) for o in sorted(known))
            if spans
            else (),
        )


def _drivers(cells: Iterable[Mapping[str, Any]]) -> dict[Any, Mapping[str, Any]]:
    return {bit: cell for cell in cells for _, bits in _outputs(cell) for bit in bits}


def _sources(cell: Mapping[str, Any]) -> set[str]:
    """The RTL locations *cell* comes from; synthesis hands them on."""
    return set(cell["attributes"].get("src", "").split("|"))


def _hold_arcs(cell: Mapping[str, Any]) -> Iterator[tuple[Any, Any]]:
    """The data inputs a cell passes on: slang builds an incomplete ``always_comb`` as a loop of them."""
    if cell["type"] in _HOLD_CELLS:
        data, sinks = cell["connections"], cell["connections"]["Y"]
        for index, sink in enumerate(sinks):
            for source in data["A"][index : index + 1] + data.get("B", [])[index :: len(sinks)]:
                yield source, sink


def _mapped_findings(mapped: Mapping[str, Any], rtl: _Rtl) -> Iterator[_Finding]:
    """The latches and loops of the *mapped* design."""
    names: dict[int, set[Any]] = {}  # the elaborated nets each net was
    for name, net in mapped["netnames"].items():
        for index, bit in enumerate(net["bits"]):
            names.setdefault(bit, set()).add(rtl.bits.get((name, index)))
    drivers = _drivers(mapped["cells"].values())

    def owners(bits: Collection[int]) -> set[_Scope | None]:
        """The instances that drive *bits*; a net without an RTL driver counts as its kept block's."""
        found: dict[_Scope, tuple[set[_Scope], set[_Scope]]] = {}
        for bit in bits:
            matched, named = found.setdefault(_scope(drivers[bit]), (set(), set()))
            for net in names[bit] & rtl.drivers.keys():
                named.add(_scope(rtl.drivers[net]))
                # A net may also carry the name of one it feeds unchanged.
                if _sources(rtl.drivers[net]) & _sources(drivers[bit]):
                    matched.add(_scope(rtl.drivers[net]))
        # Optimization may remove the driver a net had. Then its one instance owns it,
        # and with more than one no waiver may.
        return {
            owner
            for block, (matched, named) in found.items()
            for owner in matched or (named if len(named) < 2 else {None}) or {block}
        }

    arcs: list[tuple[Any, Any]] = []
    for cell in mapped["cells"].values():
        if cell["type"].startswith("$_DLATCH"):
            yield rtl.finding(_Kind.LATCH, owners(cell["connections"]["Q"]))
        else:
            arcs += _arcs(cell)
    held = {bit: rtl.held[net] for bit in drivers for net in names[bit] & rtl.held.keys()}
    for _, owner in {held[bit] for loop in _loops(arcs) for bit in loop if bit in held}:
        yield rtl.finding(_Kind.LATCH, {owner})
    for loop in _loops(arc for arc in arcs if held.keys().isdisjoint(arc)):
        yield rtl.finding(_Kind.COMB_LOOP, owners(loop))


def _arcs(cell: Mapping[str, Any]) -> Iterator[tuple[Any, Any]]:
    """Each input bit of a combinational *cell* with each output bit it reaches."""
    kind, directions = cell["type"], cell["port_directions"]
    for sink, sinks in _outputs(cell):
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


def nextpnr_cuts_a_loop(cells: Iterable[Mapping[str, Any]]) -> bool:
    """Whether a loop leads through more than one pin of the placed *cells*.

    nextpnr walks each loop once from a pin it picks, and leaves out a path across that pin.
    A LUT that feeds itself alone, which is how a latch is built, loses no path.
    """
    cells = [cell for cell in cells if _nextpnr_times_through(cell)]
    # nextpnr-ice40 places a carry cell and a LUT behind the same pins.
    carries = [cell["connections"].values() for cell in cells if cell["type"] == "SB_CARRY"]
    branching = {bit for ports in carries for bits in ports for bit in bits}
    branching |= _drivers(cell for cell in cells if cell["type"] in _MORE_OUTPUTS).keys()
    loops = _loops(arc for cell in cells for arc in _arcs(cell))
    return any(len(loop) > 1 or loop[0] in branching for loop in loops)


def _nextpnr_times_through(cell: Mapping[str, Any]) -> bool:
    """Whether nextpnr follows a path from an input of *cell* to an output."""
    if cell["type"] == "MULT18X18D":
        clocks = {name for name, clock in cell["parameters"].items() if clock != "NONE"}
        # It takes a multiplier with one registered input for one without registers.
        inputs = {"REG_INPUTA_CLK", "REG_INPUTB_CLK"}
        return "REG_OUTPUT_CLK" not in clocks and not inputs <= clocks
    return cell["type"] in (*_ONE_OUTPUT, *_MORE_OUTPUTS)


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


def _loops(arcs: Iterable[tuple[Any, Any]]) -> list[list[int]]:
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
