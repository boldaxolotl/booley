"""Result parsing for the Yosys synthesis flow.

Pure text/number extraction: chip area from Yosys
``stat`` output, and area-to-gate-equivalent conversion.  No subprocess, file
or external-EDA-tool side effects.  A leaf module — it does not import from
``syn_core``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from booley.core.boundary import as_float

# Nangate 45nm NAND2_X1 area in µm² — used as 1 gate equivalent (GE)
NAND2_AREA_UM2 = 0.798


# Numeric tokens are complete fields: malformed prefixes and nonfinite values
# cannot become usable area evidence.
_NUMBER = r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?"
_AREA_COLUMN = rf"(?:-|{_NUMBER})"
_STAT_BOUNDARY_RE = re.compile(
    r"^(?:(?P<stat>(?:\d+(?:\.\d+)*\.\s+)?Printing statistics\.)|"
    r"(?P<end>(?:\d+(?:\.\d+)*\.\s+Executing\b|Warnings:|End of script\.|ERROR:)[^\n]*))[^\n]*$",
    re.MULTILINE | re.IGNORECASE,
)
_MODULE_RE = re.compile(r"^\s*=== (?P<name>.+?) ===\s*$", re.MULTILINE)
_SUMMARY_RE = re.compile(
    rf"^\s*(?:(?P<old>Number of (?:cells|wires|processes)):\s*(?P<old_count>\d+)|"
    rf"(?P<count>\d+|-)(?:\s+(?P<area>{_AREA_COLUMN}))?\s+(?P<kind>cells|wires|processes))\s*$",
    re.MULTILINE | re.IGNORECASE,
)
_CELL_RE = re.compile(
    rf"^\s+(?:(?P<cell_first>\S+)\s+(?P<old_count>\d+)(?:\s+(?P<old_area>{_AREA_COLUMN}))?|"
    rf"(?P<count>\d+)(?:\s+(?P<area>{_AREA_COLUMN}))?\s+(?P<cell>\S+))\s*$",
    re.MULTILINE,
)
_LATCH_RE = re.compile(
    r"\$(?:a?dlatch|dlatchsr|_DLATCH_[NP]+[01]?_|_DLATCHSR_[NP]{3}_)", re.IGNORECASE
)
_LATCH_MAPPING_RE = re.compile(
    r"^\s+\\(?P<cell>\S+)\s+(?P<internal>_DLATCH(?:SR)?_[NP]+[01]?_)\s+\(", re.MULTILINE
)
_CHIP_AREA_RE = re.compile(r"Chip area for (?P<module>[^\n:]+):\s*(?P<value>\S+)")
_SUBMODULES_RE = re.compile(rf"^\s*\d+\s+{_AREA_COLUMN}\s+submodules\s*$", re.MULTILINE)
_SUBMODULE_RE = re.compile(rf"^\s*(?P<count>\d+)\s+{_AREA_COLUMN}\s+(?P<name>\S+)\s*$")


@dataclass(frozen=True)
class StatSummary:
    """Authoritative final Yosys inventory, with absent area kept unknown."""

    section: str | None = None
    area_um2: float | None = None
    cells: int | None = None
    wires: int = 0
    processes: int = 0
    latch_types: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class ModuleArea:
    """A module's (or folded definition's) own mapped area over all its instances."""

    name: str
    area_um2: float
    instances: int


def _finite_number(token: str) -> float | None:
    if re.fullmatch(_NUMBER, token) is None:
        return None
    return as_float(token)


def _valid_column(token: str | None) -> bool:
    return token is None or token == "-" or _finite_number(token) is not None


def _summary_counts(section: str) -> dict[str, int]:
    counts = {}
    for match in _SUMMARY_RE.finditer(section):
        if not _valid_column(match["area"]):
            continue
        kind = match["kind"] or match["old"].split()[-1]
        token = match["count"] or match["old_count"]
        counts[kind.lower()] = 0 if token == "-" else int(token)
    return counts


def _cell_inventory(section: str, mapped_latches: frozenset[str] = frozenset()) -> dict[str, int]:
    inventory = {}
    for match in _CELL_RE.finditer(section):
        if not _valid_column(match["area"] or match["old_area"]):
            continue
        cell = (match["cell"] or match["cell_first"]).removeprefix("\\")
        if not cell.startswith("$") and cell not in mapped_latches:
            continue
        inventory[cell] = int(match["count"] or match["old_count"])
    return inventory


def _selected_module(section: str) -> str | None:
    """Use hierarchy aggregates once; otherwise the last usable module."""
    modules = list(_MODULE_RE.finditer(section))
    if not modules:
        return section if "cells" in _summary_counts(section) or _cell_inventory(section) else None
    candidates = []
    for index, match in enumerate(modules):
        end = modules[index + 1].start() if index + 1 < len(modules) else len(section)
        module = section[match.end() : end]
        if "cells" in _summary_counts(module) or _cell_inventory(module):
            if match["name"].lower() == "design hierarchy":
                return module
            candidates.append(module)
    return candidates[-1] if candidates else None


def authoritative_stat_section(output: str) -> str | None:
    """Select final usable stat; terminated diagnostic tails are not inventories."""
    candidates = []
    boundaries = list(_STAT_BOUNDARY_RE.finditer(output))
    has_stat_header = any(boundary["stat"] for boundary in boundaries)
    start, active = 0, not has_stat_header
    for boundary in boundaries:
        if active:
            candidates.append(output[start : boundary.start()])
        active = bool(boundary["stat"])
        start = boundary.end()
    if active:
        candidates.append(output[start:])
    for section in reversed(candidates):
        selected = _selected_module(section)
        if selected is not None:
            return section
    return None


def _chip_area(section: str) -> float | None:
    matches = list(_CHIP_AREA_RE.finditer(section))
    top = [match for match in matches if match["module"].startswith("top module")]
    preferred = top or matches
    if not preferred:
        return None
    # The final requested area remains unknown if its token is malformed.
    return _finite_number(preferred[-1]["value"])


def parse_stage_stat(stat: str | None, log: str | None) -> StatSummary:
    """Parse the ``stat`` file, falling back to the Yosys log's last inventory.

    Old, logical and Liberty stat grammars share one selection policy. Without a
    usable inventory only the chip area is known.
    """
    evidence = "\n".join(text for text in (log, stat) if text)
    section = next(
        (
            selected
            for text in (stat, log)
            if text and (selected := authoritative_stat_section(text)) is not None
        ),
        None,
    )
    if section is None:
        return StatSummary(area_um2=_chip_area(evidence))
    module = _selected_module(section)
    assert module is not None
    counts = _summary_counts(module)
    # dfflibmap's final mapping table identifies Liberty latch cells without
    # relying on PDK-specific names. Count only their final instances, never
    # mapping messages or pre-mapping inventories repeated in yosys.log.
    mapped_latches = frozenset(
        match["cell"]
        for match in _LATCH_MAPPING_RE.finditer(evidence)
        if _LATCH_RE.fullmatch("$" + match["internal"])
    )
    inventory = _cell_inventory(module, mapped_latches)
    latches = {
        cell: count
        for cell, count in inventory.items()
        if _LATCH_RE.fullmatch(cell) or cell in mapped_latches
    }
    return StatSummary(
        section=section,
        area_um2=_chip_area(section),
        cells=counts.get("cells"),
        wires=counts.get("wires", 0),
        processes=counts.get("processes", 0),
        latch_types=latches,
    )


def _submodule_counts(body: str) -> dict[str, int]:
    """The child instance counts listed after a module's ``submodules`` row."""
    summary = _SUBMODULES_RE.search(body)
    children: dict[str, int] = {}
    if summary is None:
        return children
    for line in body[summary.end() :].splitlines()[1:]:
        child = _SUBMODULE_RE.match(line)
        if child is None:
            break
        children[child["name"]] = children.get(child["name"], 0) + int(child["count"])
    return children


def module_areas(section: str, top: str) -> tuple[ModuleArea, ...] | None:
    """Each module's own mapped area times its total instance count; None unless complete.

    Complete means: a section for *top* exists, every section reports a finite
    ``Chip area for module``, and the modules reachable from *top* through the
    ``submodules`` lists are exactly the sections present. A stat without
    ``-liberty``, a cut-short report or a grammar without those lists is
    therefore never read as a partial breakdown.
    """
    own: dict[str, float] = {}
    children: dict[str, dict[str, int]] = {}
    bodies = list(_MODULE_RE.finditer(section))
    for index, match in enumerate(bodies):
        end = bodies[index + 1].start() if index + 1 < len(bodies) else len(section)
        body = section[match.end() : end]
        name = match["name"]
        if name.lower() == "design hierarchy":
            continue
        chip = _CHIP_AREA_RE.search(body)
        area = None if chip is None else _finite_number(chip["value"])
        if area is None or name in own:
            return None
        own[name] = area
        children[name] = _submodule_counts(body)
    if top not in own or any(child not in own for kids in children.values() for child in kids):
        return None
    pending = {name: sum(name in kids for kids in children.values()) for name in own}
    if pending[top]:
        return None
    instances = dict.fromkeys(own, 0)
    instances[top] = 1
    ready, ordered = [top], 0
    while ready:
        parent = ready.pop()
        ordered += 1
        for child, count in children[parent].items():
            instances[child] += instances[parent] * count
            pending[child] -= 1
            if pending[child] == 0:
                ready.append(child)
    if ordered != len(own):
        return None
    return tuple(ModuleArea(name, own[name] * instances[name], instances[name]) for name in own)


def area_to_kge(area_um2: float | None) -> float | None:
    """Convert area in µm² to kilogate equivalents (kGE), using NAND2_X1 as 1 GE."""
    if area_um2 is None:
        return None
    return area_um2 / (NAND2_AREA_UM2 * 1000)
