"""Latches and multi-driven nets of the elaborated design, per module definition.

``structure.ys`` (:func:`~booley.flows.synth.backends.yosys.core.build_structure_script`)
runs in its own Yosys process after the main stage, before ``synth`` optimizes
anything; :func:`parse_structure_report` attributes each finding to its definition.
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from collections.abc import Iterator, Sequence

from booley.flows import synth_waivers

_Finding = synth_waivers.StructuralFinding
_Kind = synth_waivers.StructuralFindingKind

STRUCTURE_SCRIPT = "structure.ys"
STRUCTURE_ARGV = ("yosys", "-s", STRUCTURE_SCRIPT)
STRUCTURE_LOG = "structure.log"
LATCH_CELLS_SECTION = "BOOLEY_LATCH_CELLS"
LATCH_SIGNALS_SECTION = "BOOLEY_LATCH_SIGNALS"
TRISTATE_PORTS_SECTION = "BOOLEY_TRISTATE_PORTS"


def structure_report_name(design: str) -> str:
    """The report file the structure check writes for top *design*."""
    return f"structure_{design}.txt"


_COMPLETE_RE = re.compile(r"^Found and reported \d+ problems?\.$", re.MULTILINE)
_CHECKING = "Checking module "
_CHECK_PASS = "Executing CHECK pass"
_CONFLICT_RE = re.compile(r"^Warning: multiple conflicting drivers for (?P<net>.+):$")
_CONSTANT_CONFLICT = "Warning: Drivers conflicting with a constant"
_LOOP = "Warning: found logic loop in module "
_PORT_DRIVER_RE = re.compile(r"^\s+port (?P<port>\S+?)\[\d+\] of cell \S+ \((?P<module>.+)\)$")
_CELL_RE = re.compile(r"^\s+cell (?P<name>\S+) \((?P<type>\S+)\)")
_ARC_RE = re.compile(r"^\s+(?P<port>\w+)\[\d+\] -->")
_WIRE_RE = re.compile(r"^\s+wire \\(?P<name>\S+)")
_BIT_RE = re.compile(r" \[\d+\]$")
# A loop made only of these cells, entered through their data ports, holds a
# value: slang builds an incomplete ``always_comb`` this way instead of a latch.
_HOLD_CELLS = frozenset({"$mux", "$pmux", "$bwmux", "$buf", "$pos"})
_HOLD_PORTS = frozenset({"A", "B"})
_PARAMOD_RE = re.compile(r"\$paramod(?:\$[0-9a-f]+)?\\(?P<name>[^\\]+)")
_SV2V_SPECIALIZATION_RE = re.compile(r"(?P<name>.+)_[0-9A-F]{5}")

_Copy = Counter[tuple[_Kind, str | None]]
# (module, kind, what Yosys identifies it by, signal): one finding per identity.
_Found = tuple[str | None, _Kind, str, str | None]


def definition_name(module: str, *, frontend: str, top: str) -> str | None:
    """The definition Yosys module *module* elaborates; None if unknown.

    read_verilog: ``$paramod\\<def>\\...``; sv2v's type specialization:
    ``<def>_<5 hex digits>``; slang: ``<def>$<top>.<instance path>``.
    """
    if frontend == "slang":
        if module == top:
            return module
        definition, marker, _path = module.partition(f"${top}.")
        return definition if marker and definition else None
    paramod = _PARAMOD_RE.match(module)
    if paramod:
        module = paramod.group("name")
    elif module.startswith("$"):
        return None
    specialization = _SV2V_SPECIALIZATION_RE.fullmatch(module)
    return specialization.group("name") if specialization else module


def parse_structure_report(
    text: str, *, frontend: str, top: str, flatten: bool
) -> tuple[_Finding, ...] | None:
    """The findings of one structure report; None unless its ``check`` completed.

    Per kind and signal, a definition records the largest count of any one
    Yosys module elaborating it, so instances never multiply a finding; unnamed
    latches and nets count once each. With *flatten*, a conflict driven only by
    tristate instance ports is a bus.
    """
    if not _COMPLETE_RE.search(text):
        return None
    listings, check = _split_report(text.splitlines())
    modules = [
        line[len(_CHECKING) :].removesuffix("...") for line in check if line.startswith(_CHECKING)
    ]
    tristate_ports = {_split_object(line, modules) for line in listings[TRISTATE_PORTS_SECTION]}
    found = set(_listed_latches(listings, modules))
    found.update(_check_findings(check, tristate_ports if flatten else None))
    copies: defaultdict[str | None, _Copy] = defaultdict(Counter)
    for module, kind, _identity, signal in found:
        copies[module][(kind, signal)] += 1
    return _definition_findings(copies, frontend=frontend, top=top)


def _split_report(lines: Sequence[str]) -> tuple[dict[str, list[str]], list[str]]:
    """The non-empty lines of each listing section, and the ``check`` output."""
    sections = (LATCH_CELLS_SECTION, LATCH_SIGNALS_SECTION, TRISTATE_PORTS_SECTION)
    listings: dict[str, list[str]] = {section: [] for section in sections}
    check: list[str] = []
    current: list[str] | None = None
    for line in lines:
        if line in listings:
            current = listings[line]
        elif current is not None and (line.startswith(_CHECKING) or _CHECK_PASS in line):
            current = check
        if current is not None and line and line not in listings:
            current.append(line)
    return listings, check


def _split_object(line: str, modules: Sequence[str]) -> tuple[str | None, str]:
    """``(module, object)`` of a ``select -list`` line, at the longest module name."""
    owner = max((m for m in modules if line.startswith(f"{m}/")), key=len, default=None)
    return (owner, line[len(owner) + 1 :]) if owner is not None else (None, line)


def _listed_latches(listings: dict[str, list[str]], modules: Sequence[str]) -> Iterator[_Found]:
    """Each latched wire, and each latch cell of a module with cells only."""
    named: set[str | None] = set()
    for line in listings[LATCH_SIGNALS_SECTION]:
        module, wire = _split_object(line, modules)
        named.add(module)
        yield module, _Kind.LATCH, wire, None if wire.startswith("$") else wire
    for line in listings[LATCH_CELLS_SECTION]:
        module, cell = _split_object(line, modules)
        if module not in named:
            yield module, _Kind.LATCH, cell, None


def _check_findings(
    check: Sequence[str], tristate_ports: set[tuple[str | None, str]] | None
) -> Iterator[_Found]:
    """Multi-driven nets (identified whatever bits conflict) and hold loops of ``check``.

    Other loop warnings belong to the loop check.
    """
    for position, (module, header, body) in enumerate(_warnings(check)):
        if header.startswith(_LOOP):
            if _is_hold_loop(body):
                yield _hold_loop(module, body)
            continue
        conflict = _CONFLICT_RE.match(header)
        if conflict is None and not header.startswith(_CONSTANT_CONFLICT):
            continue
        if tristate_ports is not None and _is_tristate_bus(body, tristate_ports):
            continue
        net = _BIT_RE.sub("", conflict.group("net")) if conflict else f"constant {position}"
        # A net Yosys names only by cell, or a constant conflict, has no signal.
        signal = net.removeprefix(f"{module}.\\")
        yield module, _Kind.MULTI_DRIVEN, net, None if signal == net else signal


def _hold_loop(module: str | None, body: Sequence[str]) -> _Found:
    """The latch a hold loop builds: its wire, else its cells (shared by every bit)."""
    wires = [match.group("name") for match in map(_WIRE_RE.match, body) if match]
    if wires:
        return module, _Kind.LATCH, wires[0], wires[0]
    cells = sorted(match.group("name") for match in map(_CELL_RE.match, body) if match)
    return module, _Kind.LATCH, " ".join(cells), None


def _warnings(check: Sequence[str]) -> Iterator[tuple[str | None, str, list[str]]]:
    """``(module checked, warning line, indented detail lines)`` of each warning."""
    module: str | None = None
    index = 0
    while index < len(check):
        line = check[index]
        index += 1
        if line.startswith(_CHECKING):
            module = line[len(_CHECKING) :].removesuffix("...")
        elif line.startswith("Warning: "):
            body: list[str] = []
            while index < len(check) and check[index].startswith("  "):
                body.append(check[index])
                index += 1
            yield module, line, body


def _is_hold_loop(body: Sequence[str]) -> bool:
    """Whether a loop runs only through mux and buffer data ports."""
    cells = [_CELL_RE.match(line) for line in body if line.lstrip().startswith("cell ")]
    arcs = [_ARC_RE.match(line) for line in body if "-->" in line]
    return (
        bool(cells)
        and all(cell is not None and cell.group("type") in _HOLD_CELLS for cell in cells)
        and all(arc is not None and arc.group("port") in _HOLD_PORTS for arc in arcs)
    )


def _is_tristate_bus(body: Sequence[str], tristate_ports: set[tuple[str | None, str]]) -> bool:
    """Whether every driver is an instance port a tristate buffer drives."""
    drivers = [_PORT_DRIVER_RE.match(line) for line in body]
    return bool(drivers) and all(
        driver is not None and (driver.group("module"), driver.group("port")) in tristate_ports
        for driver in drivers
    )


def _definition_findings(
    copies: dict[str | None, _Copy], *, frontend: str, top: str
) -> tuple[_Finding, ...]:
    """One run's findings: the largest count of any copy, per definition."""
    counts: Counter[tuple[_Kind, str | None, str | None]] = Counter()
    for module, found in copies.items():
        definition = (
            None if module is None else definition_name(module, frontend=frontend, top=top)
        )
        for (kind, signal), count in found.items():
            key = (kind, definition, signal)
            counts[key] = max(counts[key], count)
    ordered = sorted(counts.items(), key=lambda item: tuple(str(part) for part in item[0]))
    return tuple(
        _Finding(kind, definition, signal=signal)
        for (kind, definition, signal), count in ordered
        for _ in range(count)
    )
