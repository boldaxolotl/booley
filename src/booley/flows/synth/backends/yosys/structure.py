"""Latches, multi-driven nets and combinational loops of the elaborated design.

``structure.ys`` (:func:`~booley.flows.synth.backends.yosys.core.build_structure_script`)
runs in its own Yosys process after the main stage, before ``synth`` optimizes
anything. :func:`parse_structure_report` attributes each latch and multi-driven
net of the per-module ``check`` to its definition, and each loop of the
flattened copy's ``check`` to the deepest instance holding all its cells.
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from collections.abc import Iterator, Mapping, Sequence

from booley.flows import synth_waivers

_Finding = synth_waivers.StructuralFinding
_Kind = synth_waivers.StructuralFindingKind

STRUCTURE_SCRIPT = "structure.ys"
STRUCTURE_ARGV = ("yosys", "-s", STRUCTURE_SCRIPT)
STRUCTURE_LOG = "structure.log"
LATCH_CELLS_SECTION = "BOOLEY_LATCH_CELLS"
LATCH_SIGNALS_SECTION = "BOOLEY_LATCH_SIGNALS"
TRISTATE_PORTS_SECTION = "BOOLEY_TRISTATE_PORTS"
SCOPES_SECTION = "BOOLEY_SCOPES"
LOOPS_SECTION = "BOOLEY_LOOPS"
_LISTINGS = (LATCH_CELLS_SECTION, LATCH_SIGNALS_SECTION, TRISTATE_PORTS_SECTION)
_MODULE_CHECK = "check"
_HEADERS = frozenset((*_LISTINGS, SCOPES_SECTION, LOOPS_SECTION))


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
_SCOPE_MODULE_RE = re.compile(r'^\s+\(\* module="(?P<module>.+)" \*\)$')
_FLATTENED = "$flatten\\"

_Copy = Counter[tuple[_Kind, str | None]]
# (instance path, module definition); None where Booley could not trace it.
_Origin = tuple[str | None, str | None]
_UNTRACED: frozenset[_Origin] = frozenset({(None, None)})
# (module, kind, what Yosys identifies it by, signal): one finding per identity.
_Found = tuple[str | None, _Kind, str, str | None]


def definition_name(module: str, *, frontend: str, top: str) -> str | None:
    """The definition Yosys module *module* elaborates; None if unknown.

    read_verilog: ``$paramod\\<def>\\...``; sv2v's type specialization (stripped
    only for ``sv2v``): ``<def>_<5 hex digits>``; slang:
    ``<def>$<top>.<instance path>``.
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
    specialization = _SV2V_SPECIALIZATION_RE.fullmatch(module) if frontend == "sv2v" else None
    return specialization.group("name") if specialization else module


def parse_structure_report(
    text: str, *, frontend: str, top: str, flatten: bool, traced: bool = True
) -> tuple[_Finding, ...] | None:
    """The findings of one structure report; None unless both its ``check`` runs completed.

    Per kind and signal, a definition records the largest count of any one Yosys
    module elaborating it, so instances never multiply a finding. With *flatten*,
    a conflict driven only by tristate instance ports is a bus. Each loop of the
    flattened copy follows, traced to the instances of its cells; with *traced*
    False it names no instance or module.
    """
    sections = _split_report(text.splitlines())
    if not all(
        any(_COMPLETE_RE.fullmatch(line) for line in sections[name])
        for name in (_MODULE_CHECK, LOOPS_SECTION)
    ):
        return None
    check = sections[_MODULE_CHECK]
    modules = [
        line[len(_CHECKING) :].removesuffix("...") for line in check if line.startswith(_CHECKING)
    ]
    tristate_ports = {_split_object(line, modules) for line in sections[TRISTATE_PORTS_SECTION]}
    found = set(_listed_latches(sections, modules))
    found.update(_check_findings(check, tristate_ports if flatten else None))
    copies: defaultdict[str | None, _Copy] = defaultdict(Counter)
    for module, kind, _identity, signal in found:
        copies[module][(kind, signal)] += 1
    scopes = _scopes(sections[SCOPES_SECTION], frontend=frontend, top=top)
    loops = _loop_findings(sections[LOOPS_SECTION], scopes, traced=traced)
    return _definition_findings(copies, frontend=frontend, top=top) + loops


def _split_report(lines: Sequence[str]) -> dict[str, list[str]]:
    """The non-empty lines of each section; the per-module ``check`` follows the listings.

    The scopes listing prints instance paths bare, and an instance may be named
    like a header: only the first scopes header and the last loops header count.
    """
    sections: dict[str, list[str]] = {name: [] for name in (*_HEADERS, _MODULE_CHECK)}
    scopes_at = lines.index(SCOPES_SECTION) if SCOPES_SECTION in lines else len(lines)
    loops_at = max((at for at, line in enumerate(lines) if line == LOOPS_SECTION), default=-1)
    current: str | None = None
    for at, line in enumerate(lines):
        if at in (scopes_at, loops_at) or (at < scopes_at and line in _LISTINGS):
            current = line
            continue
        if current in _LISTINGS and (line.startswith(_CHECKING) or _CHECK_PASS in line):
            current = _MODULE_CHECK
        if current is not None and line:
            sections[current].append(line)
    return sections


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

    Other loop warnings belong to the flattened ``check`` (:func:`_loop_findings`).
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


def _scopes(lines: Sequence[str], *, frontend: str, top: str) -> dict[str, str | None]:
    """``{instance path: module definition}`` of the flattened copy's ``$scopeinfo`` cells.

    The top instance is ``""``.
    """
    scopes: dict[str, str | None] = {"": definition_name(top, frontend=frontend, top=top)}
    path: str | None = None
    for line in lines:
        if not line.startswith(" "):
            path = line
            continue
        module = _SCOPE_MODULE_RE.match(line)
        if module is not None and path is not None:
            scopes[path] = definition_name(module.group("module"), frontend=frontend, top=top)
    return scopes


def _loop_findings(
    check: Sequence[str], scopes: Mapping[str, str | None], *, traced: bool
) -> tuple[_Finding, ...]:
    """One ``comb_loop`` per loop of the flattened ``check``, by the instances of its cells.

    Yosys warns once per bit of a vector loop; warnings over the same cells are
    one loop. A hold loop inside one instance is the latch the per-module
    ``check`` found.
    """
    loops: dict[frozenset[str], tuple[frozenset[_Origin], frozenset[str]]] = {}
    for _module, header, body in _warnings(check):
        if not header.startswith(_LOOP):
            continue
        cells = frozenset(match.group("name") for match in map(_CELL_RE.match, body) if match)
        origins = frozenset(_cell_origin(cell, scopes) for cell in cells)
        if _is_hold_loop(body) and len(origins) == 1:
            continue
        if traced and origins:
            loops[cells] = (origins, _common_instances(cells, scopes))
        else:
            loops[cells] = (_UNTRACED, frozenset())
    findings = [_loop_finding(origins, common, scopes) for origins, common in loops.values()]
    return tuple(sorted(findings, key=lambda f: [str(part) for part in f.instances]))


def _cell_origin(cell: str, scopes: Mapping[str, str | None]) -> _Origin:
    """The innermost instance ``flatten`` moved *cell* out of, and its definition.

    ``$flatten\\u_a.\\g[0].u_b.$and$3`` and the named cell (a gate primitive)
    ``u_a.g[0].u_b.g_n`` sit in ``u_a.g[0].u_b``. A cell under no listed instance
    sits in the top instance, unless ``flatten`` named it: that one is untraced.
    """
    name = cell.removeprefix(_FLATTENED).replace(".\\", ".")
    path = max((p for p in scopes if p and name.startswith(f"{p}.")), key=len, default=None)
    if path is not None:
        return path, scopes[path]
    return (None, None) if cell.startswith(_FLATTENED) else ("", scopes[""])


def _common_instances(cells: frozenset[str], scopes: Mapping[str, str | None]) -> frozenset[str]:
    """The instances every cell sits in, itself or an ancestor, by the ``.\\`` nesting marks.

    ``flatten`` joins nested instance names with ``.\\``, so ``u_a.\\u_b`` is
    ``u_b`` inside ``u_a`` while an instance escaped as ``\\u_a.u_b`` is not.
    The top instance (``""``) is in every set.
    """
    common: frozenset[str] | None = None
    for cell in cells:
        raw = cell.removeprefix(_FLATTENED)
        origin, _ = _cell_origin(cell, scopes)
        held = {""}
        if origin:
            held.add(origin)
            held.update(
                scope
                for mark in re.finditer(r"\.\\", raw)
                if (scope := raw[: mark.start()].replace(".\\", ".")) in scopes
            )
        common = frozenset(held) if common is None else common & held
    return common if common is not None else frozenset({""})


def _loop_finding(
    origins: frozenset[_Origin], common: frozenset[str], scopes: Mapping[str, str | None]
) -> _Finding:
    """A loop's finding: the deepest instance holding all its cells, and its module.

    An origin Booley could not trace, or whose definition it could not name,
    leaves the loop unattributed.
    """
    instances = tuple(sorted(origins, key=lambda origin: [str(part) for part in origin]))
    if any(path is None or module is None for path, module in instances):
        return _Finding(_Kind.COMB_LOOP, None, None, instances=instances)
    deepest = max(common, key=len)  # the instances that hold every cell nest: longest is deepest
    module = scopes[deepest]
    return _Finding(
        _Kind.COMB_LOOP, module, None if module is None else deepest, instances=instances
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
