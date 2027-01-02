"""Read what a Yosys and nextpnr run left behind: metrics and failure ownership."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Container, Iterable, Iterator, Mapping
from dataclasses import replace
from fractions import Fraction
from itertools import product
from pathlib import Path
from typing import Any

from booley.core.boundary import as_dict
from booley.evidence.timing import ClockTiming
from booley.flows import artifacts, synth_waivers
from booley.flows.base import SubprocessResult
from booley.flows.eda_failures import (
    classify_eda_failure,
    find_missing_executable,
    first_tool_diagnostic,
)
from booley.flows.source_paths import ProjectSourcePaths

from ... import build_cache
from ...metrics import FpgaMetrics
from ...tool_set import FpgaBuild
from . import loops, structural

NETLIST = "netlist.json"
REPORT = "report.json"
VERSIONS = "versions.txt"
YOSYS_LOG = "yosys.log"
NEXTPNR_LOG = "nextpnr.log"
OUTPUTS = (NETLIST, REPORT, VERSIONS, YOSYS_LOG, NEXTPNR_LOG)

# nextpnr's target for a clock without a constraint. A clock constrained to 12 MHz
# reads 12.000048: nextpnr stores its period in whole picoseconds.
_UNCONSTRAINED_MHZ = 12.0
_DROPPED_RE = re.compile(
    r"^Warning: net '(.+)' does not exist in design, ignoring clock constraint$", re.MULTILINE
)
# The only record of the target of a clock that has no path between its own registers,
# with the most its rounding hides.
_TARGET_RES = {
    re.compile(r"constraining clock net '(?P<net>.+)' to (?P<mhz>[\d.]+) MHz"): 0.005,
    re.compile(r"Derived frequency constraint of (?P<mhz>[\d.]+) MHz for net (?P<net>\S+)"): 0.05,
}
# The cells a clock passes through, with the inputs it can come from.
_CLOCK_PATH = {"LUT4": "A B C D", "DCCA": "CLKI", "CLKDIVF": "CLKI", "EHXPLLL": "CLKI"}
_CLOCK_PATH |= {"DCSC": "CLK0 CLK1", "ECLKSYNCB": "ECLKI", "ECLKBRIDGECS": "CLK0 CLK1"}
_CLOCK_PATH |= {"PFUMX": "BLUT ALUT C0", "L6MUX21": "D0 D1 SD", "DELAYG": "A", "DELAYF": "A"}
_CLOCK_PATH |= {"CCU2C": "A0 B0 C0 D0 A1 B1 C1 D1 CIN"}
_CLOCK_PATH |= {"SB_LUT4": "I0 I1 I2 I3", "SB_CARRY": "I0 I1 CI"}
# The LUTs, with the parameter that holds the table, and the muxes that join them into a wider
# one. _CLOCK_PATH lists a LUT's lowest input first, and a mux's select after the LUTs it picks
# when low and high.
_LUTS = {"LUT4": "INIT", "SB_LUT4": "LUT_INIT"}
_LUT_MUXES = ("PFUMX", "L6MUX21")
# The clock inputs of the cells that hold registers, as type and pin. A PLL's SCLK only shifts
# in its delay setting, and the clock muxes DCSC and ECLKBRIDGECS pass a clock on.
_CLOCK_PIN_RE = re.compile(
    r"SB_DFF\w*\.C|(?!SB_PLL40|DCSC|ECLKBRIDGECS)\w+\.(?:WCK|CLOCK|SBCLKI|LEDDCLK|"
    r"(?:[RWSE]|(?:IN|OUT)PUT_?|CH[01]_FF_[RT]XI_)?CLK[NABRW0-3]?)"
)
# nextpnr-ice40 copies a constraint from the input of these to their outputs without a word.
_ICE40_BUFFERS = {"SB_GB": "USER_SIGNAL_TO_GLOBAL_BUFFER"}
_ICE40_BUFFERS |= {"SB_IO": "PACKAGE_PIN", "SB_GB_IO": "PACKAGE_PIN"}
_CLOCK_PATH |= _ICE40_BUFFERS
_CLOCK_PATH |= dict.fromkeys(("SB_PLL40_CORE", "SB_PLL40_2F_CORE"), "REFERENCECLK")
_CLOCK_PATH |= dict.fromkeys(("SB_PLL40_PAD", "SB_PLL40_2_PAD", "SB_PLL40_2F_PAD"), "PACKAGEPIN")
# The divider mux of each PLL output, which may pass the input clock instead.
_PLL_MUXES = {"CLKOP": "A", "CLKOS": "B", "CLKOS2": "C", "CLKOS3": "D"}
# What nextpnr-ice40 appends to a net it moves to a global buffer, and to an input pad's net.
_GLOBAL_SUFFIX_RE = re.compile(r"_\$glb_(?:clk|ce|sr)$")
_PAD_SUFFIX_RE = re.compile(r"\$SB_IO_IN$")
# A source net of a clock, the clock's rate against it, and its delay in turns of the clock.
_Source = tuple[object, Fraction, Fraction]
# RTL that sv2v, Yosys or nextpnr rejects. A named file that cannot be opened is not RTL.
_REJECTED_RE = re.compile(
    r"^(?:\S+:\d+(?::\d+)?: (?:ERROR|Parse error|Lexical error): ?(?!.*(?:open|No such|not find) file)"
    r"|ERROR: (?:Module .* referenced in module |Combinational cycle through "
    r"|FF .* cannot be legalized: initialized D latches |Found \d+ problems in 'check -assert'"
    r"|Timing analysis failed due to combinational loops|Net '.*' is multiply driven )"
    r"|Warning: Cell \S+ is a latch of type ).*$",
    re.MULTILINE,
)
# Out of context, nextpnr-ecp5 0.11.1 routes the net of such a buffer as a global one, and then
# its router stops on that route. The edge clock buffers (ECLKSYNCB, ECLKBRIDGECS) do build.
_WHOLE_CHIP_BUFFERS = ("DCCA", "DCSC")
_ROUTER_ASSERT_RE = re.compile(r"\bAssert(?:ion failure:| `).*\brouter1\.cc:\d+")


def _metrics_of(build: FpgaBuild) -> FpgaMetrics:
    """What fresh and stored builds have in common, before any figure is read."""
    dirs = artifacts.artifacts_block(build.work_dir, dirs={"build": build.work_root}).get("dirs")
    versions = build.work_root / VERSIONS
    lines = versions.read_text(encoding="utf-8").splitlines() if versions.is_file() else []
    return FpgaMetrics(
        hold_slack="not reported",
        cache_fingerprint=build.fingerprint,
        dirs=as_dict(dirs) or {},
        run_evidence={"tool_versions": dict(zip(("yosys", "nextpnr"), lines, strict=False))},
    )


def load_stored(build: FpgaBuild) -> FpgaMetrics | None:
    """Read a verified stored build again, so the current verdict logic applies."""
    producer = build_cache.load(build.work_root, build.fingerprint, artifact_paths(build))
    if producer is None:
        return None
    metrics = _metrics_of(build)
    _read_reports(metrics, build)
    metrics.structural_findings = structural.read_findings(build.work_root, build.rtl_frontend)
    _count_findings(metrics, metrics.structural_findings)
    metrics.cached = True
    metrics.run_evidence |= producer
    return metrics


def artifact_paths(build: FpgaBuild) -> list[Path]:
    """The files a stored build is read from, the structure check's among them."""
    return [build.work_root / name for name in (*OUTPUTS, *structural.READ_OUTPUTS)]


def _count_findings(
    metrics: FpgaMetrics, findings: tuple[synth_waivers.StructuralFinding, ...] | None
) -> None:
    kind = synth_waivers.StructuralFindingKind
    kinds = [f.kind for f in findings or ()]
    metrics.latches = kinds.count(kind.LATCH)
    metrics.comb_loops = kinds.count(kind.COMB_LOOP)
    metrics.multi_driven = kinds.count(kind.MULTI_DRIVEN)


def read_run(
    build: FpgaBuild, result: SubprocessResult, project_paths: ProjectSourcePaths
) -> tuple[FpgaMetrics, str]:
    """Interpret one run; also return the log text to persist."""
    metrics = _metrics_of(build)
    metrics.elapsed_s, metrics.timed_out = result.duration_s, result.timed_out
    metrics.returncode = result.returncode
    _count_findings(metrics, structural.read_findings(build.work_root, build.rtl_frontend))
    if result.returncode == 0 and not result.timed_out:
        try:
            _read_reports(metrics, build)
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            metrics.returncode = 2
            metrics.infra_error = f"nextpnr {REPORT} is missing or unreadable: {exc!r}"
    else:
        _apply_failure(metrics, build, result, project_paths)
    return metrics, f"{result.stdout}\n{result.stderr}"


def _read_reports(metrics: FpgaMetrics, build: FpgaBuild) -> None:
    """Fill *metrics* from the report nextpnr writes once routing is complete."""
    work_root = build.work_root
    report = _read_report(work_root / REPORT)
    log = (work_root / NEXTPNR_LOG).read_text(encoding="utf-8", errors="replace")
    used = {bel: int(row["used"]) for bel, row in report["utilization"].items()}
    ends = (f"{path['from']} {path['to']}".split() for path in report["critical_paths"])
    # From one edge of a clock to the other, nextpnr's Fmax counts the path twice.
    halved = {e[1] for e in ends if len(e) == 4 and e[1] == e[3] and e[0] != e[2]}
    top = _read_top(work_root / NETLIST)
    bits, drivers, pads = _read_netlist(top)
    for net, row in report["fmax"].items():
        name, edges = _rtl_name(net, bits), 2 if net in halved else 1
        metrics.per_clock[name] = _clock_timing(name, row["achieved"], row["constraint"], edges)
    slacks = [row.wns_ns for row in metrics.per_clock.values() if row.wns_ns is not None]
    targets = _clock_targets(report, log, bits, drivers)
    for crossing, slack in _crossing_slacks(report, targets, bits, drivers):
        slacks.append(slack)
        if slack < 0:
            metrics.failure_output += f"{crossing}: setup slack {slack:.3f} ns\n"
    metrics.wns_ns = min(slacks, default=None)
    if "ICESTORM_LC" in used:
        _count_ice40_cells(metrics, used, top["cells"])
        if untimed := list(_untimed_multipliers(top["cells"], drivers)):
            metrics.returncode, metrics.infra_error = 2, "; ".join(untimed)
    else:
        metrics.lut_count, metrics.ff_count = used["TRELLIS_COMB"], used["TRELLIS_FF"]
        metrics.bram_count, metrics.dsp_count = used["DP16KD"], used["MULT18X18D"]
    metrics.timing_notes += [
        *_unconstrained_clocks(top, bits, targets),
        *_untimed_loops(top["cells"], drivers),
    ]
    metrics.route_completed = True
    if dropped := _DROPPED_RE.findall(log):
        metrics.returncode = 2
        nets = ", ".join(map(repr, dropped))
        metrics.infra_error = f"nextpnr ignored the constraint on {nets}: no such port or net"
    # nextpnr keeps the last constraint of a net, under any of its names, without a word.
    asked: dict[object, dict[str, str]] = {}
    for match in next(iter(_TARGET_RES)).finditer(log):
        net = _rtl_name(match["net"], bits)
        asked.setdefault(bits.get(net, net), {})[match["mhz"]] = net
    for found in asked.values():
        if len(found) > 1:
            metrics.returncode = 2
            metrics.infra_error = "nextpnr ignored a constraint: " + " and ".join(
                f"{mhz} MHz on {net!r}" for mhz, net in found.items()
            )
    # Out of context, nextpnr does not carry a constraint through the design's own input buffer.
    if build.out_of_context and (lost := [asked[bit] for bit in asked.keys() & pads]):
        metrics.returncode = 2
        nets = ", ".join(repr(net) for found in lost for net in found.values())
        metrics.infra_error = (
            f"nextpnr ignored the constraint on {nets}: out of context it does not pass the "
            "design's own I/O buffer; use FREQUENCY NET on the buffer's output"
        )


def _path_ns(path: Mapping[str, Any]) -> float:
    return sum(segment["delay"] for segment in path["path"])


def _read_report(file: Path) -> dict[str, Any]:
    """nextpnr's report, with the longer delay where it contradicts itself on a loop.

    The path nextpnr lists may turn round in a loop instead of leading back to a
    register, and its Fmax may leave out a path that it lists. Booley asks for the detailed
    timings of a design with a loop only.
    """
    report = json.loads(file.read_text(encoding="utf-8"))
    if "detailed_net_timings" not in report:
        return report
    arrivals: dict[tuple[str, str], float] = {}  # of any clock: the report does not say which
    for net in report["detailed_net_timings"]:
        for end in net["endpoints"]:
            key = end["cell"], end["port"]
            arrivals[key] = max(arrivals.get(key, 0.0), end["delay"][1])
    for path in report["critical_paths"]:
        ends, segments = f"{path['from']} {path['to']}".split(), path["path"]
        if len(ends) != 4:
            continue
        if ends[1] == ends[3]:
            row, edges = report["fmax"][ends[1]], 1 if ends[0] == ends[2] else 2
            row["achieved"] = min(row["achieved"], 1e3 / (_path_ns(path) * edges))
        elif next(s["type"] for s in segments if s["type"] != "clk-to-clk") == "source":
            end = segments[-1]["to"]
            around = [s for s in segments if s["type"] in ("clk-to-clk", "setup")]
            path["path"] = [*around, {"delay": arrivals[end["cell"], end["port"]]}]
    return report


def _count_ice40_cells(
    metrics: FpgaMetrics, used: Mapping[str, int], cells: Mapping[str, Any]
) -> None:
    """nextpnr reports whole logic cells only, and each may hold a LUT, a flip-flop or both."""
    kinds = [cell["type"] for cell in cells.values()]
    metrics.lut_count = kinds.count("SB_LUT4")
    metrics.ff_count = sum(kind.startswith("SB_DFF") for kind in kinds)
    # A device without multipliers has no row for them.
    metrics.bram_count, metrics.dsp_count = used["ICESTORM_RAM"], used.get("ICESTORM_DSP", 0)
    if metrics.dsp_count:
        metrics.timing_notes.append(
            "nextpnr has no delays for SB_MAC16 and ends every path there, so the slack leaves out "
            "the time in a multiplier and counts a path through one without registers as two paths"
        )


def _untimed_loops(cells: Mapping[str, Any], drivers: Mapping[object, Any]) -> Iterator[str]:
    """What the slack may leave out of a design with a loop or a latch."""
    if structural.nextpnr_cuts_a_loop(cells.values()):
        yield (
            "nextpnr times each loop from one pin only, so the slack may leave out a path "
            "that goes through several cells of a loop"
        )
    if _a_clock_opens_a_latch(cells, drivers):
        yield (
            "nextpnr does not time a path from the clock edge that opens a latch, so the slack "
            "may leave out the time from that edge to the next register"
        )


def _a_clock_opens_a_latch(cells: Mapping[str, Any], drivers: Mapping[object, Any]) -> bool:
    """Whether a latch has an input that comes from a clock.

    A latch is a LUT, or a mux and the LUTs it joins, that feeds itself.
    """

    def sources(net: object) -> Iterable[object]:
        if net not in drivers:
            return ()
        cell = drivers[net][0]
        if cell["type"] not in (*_LUTS, *_LUT_MUXES):
            return _inputs(cell)
        # As :func:`_clock_sources`, which drops a pin that changes nothing.
        return (source for source, shifts in _lut_shifts(net, drivers).items() if shifts)

    def roots(nets: Iterable[object]) -> set[object]:
        seen: set[object] = set()
        todo = [*nets]
        while todo:
            if (net := todo.pop()) not in seen:
                seen.add(net)
                todo += sources(net)
        return {net for net in seen - drivers.keys() if not isinstance(net, str)}

    luts = {
        bit: _lut_nets(bit, drivers)
        for bit, (cell, _) in drivers.items()
        if cell["type"] in (*_LUTS, *_LUT_MUXES)
    }
    latched = (net for bit, nets in luts.items() if bit in nets for net in nets if net != bit)
    return not roots(latched).isdisjoint(roots(_register_clocks(cells)))


def _unconstrained_clocks(
    top: Mapping[str, Any], bits: Mapping[str, object], targets: Mapping[object, float]
) -> Iterator[str]:
    """Each clock of a register that no constraint reaches, by the name nextpnr gives its net."""
    clocks = set(_register_clocks(top["cells"])) - targets.keys()
    # nextpnr-ecp5 moves a constraint from a pad to the output of its buffer without a word.
    for cell in top["cells"].values():
        pins = cell["connections"]
        if cell["type"] == "TRELLIS_IO" and not targets.keys().isdisjoint(pins.get("B", ())):
            clocks.difference_update(pins.get("O", ()))
    nets, ports = top["netnames"], top.get("ports", {})

    def rank(name: str) -> tuple[bool, int, int, str]:
        return name not in ports, name.count("$"), name.count("."), name

    names: dict[object, str] = {}
    for name in sorted(bits, key=rank):
        # nextpnr names a bit without its index only when it is bit 0 of a net of one bit.
        net = nets.get(name, {"bits": "0"})
        if bits[name] in clocks and len(net["bits"]) == 1 and not net.get("offset"):
            names.setdefault(bits[name], name)
    for name in names.values():
        yield f"clock {name} is unconstrained, so it has no setup slack"


def _register_clocks(cells: Mapping[str, Any]) -> Iterator[object]:
    """The net at the clock input of each register, memory and multiplier."""
    for cell in cells.values():
        for pin, nets in cell["connections"].items():
            if _CLOCK_PIN_RE.fullmatch(f"{cell['type']}.{pin}"):
                yield from (net for net in nets if not isinstance(net, str))  # no constant


def _untimed_multipliers(cells: Mapping[str, Any], drivers: Mapping[object, Any]) -> Iterator[str]:
    """What to change on each multiplier whose paths nextpnr skips or gives too much time.

    It takes every port for a register on the rising edge of ``CLK``, whatever the parameters.
    """
    for name, cell in cells.items():
        if cell["type"] != "SB_MAC16":
            continue
        clock = cell["connections"].get("CLK")
        if not clock or not _clock_sources(clock[0], drivers):
            yield (
                f"CLK of SB_MAC16 {name!r} is unconnected or constant, so nextpnr judges no path "
                "into or out of it; connect CLK to a clock, also when the multiplier uses no register"
            )
        # One bit wide, so the last digit counts; a string of digits ends in a space.
        if cell["parameters"].get("NEG_TRIGGER", "0").strip()[-1:] != "0":
            yield (
                f"SB_MAC16 {name!r} has NEG_TRIGGER(1), but nextpnr judges its paths at the rising "
                "edge of CLK; set NEG_TRIGGER(0)"
            )


def _rtl_name(net: str, rtl_nets: Container[str]) -> str:
    """The name of a clock net before nextpnr buffered it."""
    net = net.removeprefix("$glbnet$").removesuffix("$TRELLIS_IO_IN")
    for suffix in (_GLOBAL_SUFFIX_RE, _PAD_SUFFIX_RE):
        if net in rtl_nets:  # an RTL name may end like one of nextpnr-ice40's
            break
        net = suffix.sub("", net)
    return net


def _clock_timing(clock: str, fmax_mhz: float, target_mhz: float, edges: int) -> ClockTiming:
    """One clock's figures; *edges* is 2 when its worst path has only half a period."""
    # nextpnr counts whole picoseconds and reports their inverse.
    path_ns = round(1e3 / fmax_mhz / edges, 3)
    timing = ClockTiming(clock, critical_path_ps=path_ns * 1e3, fmax_mhz=round(fmax_mhz, 3))
    if target_mhz != _UNCONSTRAINED_MHZ:
        timing.period_ns = round(1e3 / target_mhz, 3)
        timing.wns_ns = round(timing.period_ns / edges - path_ns, 3)
    return timing


def _read_top(path: Path) -> dict[str, Any]:
    modules = json.loads(path.read_text(encoding="utf-8"))["modules"].values()
    return next(module for module in modules if "top" in module["attributes"])


def _read_netlist(
    top: Mapping[str, Any],
) -> tuple[dict[str, object], dict[object, Any], set[object]]:
    """The bit of each net name in the *top* module, the clock cell driving each bit,
    and the pad bits of the design's own input buffers."""
    bits: dict[str, object] = {}  # aliases share one
    for name, net in top["netnames"].items():
        order = -1 if net.get("upto") else 1
        for index, bit in enumerate(net["bits"][::order], net.get("offset", 0)):
            bits[name] = bits[f"{name}[{index}]"] = bit
    drivers = {
        cell["connections"][port][0]: (cell, port)
        for cell in top["cells"].values()
        if cell["type"] in _CLOCK_PATH
        for port, direction in cell["port_directions"].items()
        if direction == "output" and cell["connections"][port]
        # The lock and test outputs of an iCE40 PLL are no clocks.
        if not cell["type"].startswith("SB_PLL40") or port.startswith("PLLOUT")
    }
    pads = {
        bit
        for cell in top["cells"].values()
        if cell["type"] == "TRELLIS_IO" and cell["parameters"].get("DIR") != "OUTPUT"
        for bit in cell["connections"].get("B", ())
    }
    return bits, drivers, pads


def _clock_targets(
    report: Mapping[str, Any], log: str, bits: Mapping[str, object], drivers: Mapping[object, Any]
) -> dict[object, float]:
    """The target in MHz of each net with a constraint."""
    targets = {
        bits.get(_rtl_name(match["net"], bits)): float(match["mhz"]) + rounding
        for pattern, rounding in _TARGET_RES.items()
        for match in pattern.finditer(log)
    }
    exact = {
        bits.get(_rtl_name(net, bits)): row["constraint"] for net, row in report["fmax"].items()
    }
    targets |= {bit: mhz for bit, mhz in exact.items() if bit in targets}
    copies = {
        bit: cell["connections"][port][0]
        for bit, (cell, _) in drivers.items()
        if (port := _ICE40_BUFFERS.get(cell["type"])) and cell["connections"].get(port)
    }
    while found := {
        bit: targets[source]
        for bit, source in copies.items()
        if source in targets and bit not in targets
    }:
        targets |= found
    return targets


def _crossing_slacks(
    report: Mapping[str, Any],
    targets: Mapping[object, float],
    bits: Mapping[str, object],
    drivers: Mapping[object, Any],
) -> Iterator[tuple[str, float]]:
    """Setup slack of the worst path between each two constrained clocks of one source.

    nextpnr judges such a path in its log only, and not at all when both clocks have the
    same delay from their source, come from one PLL, or have no path of their own. It also
    allows the path a whole period, whatever the edges, rates and phases of the clocks.
    """
    for path in report["critical_paths"]:
        ends = f"{path['from']} {path['to']}".split()
        # An asynchronous end has no edge. nextpnr judges a clock's own paths itself.
        if len(ends) != 4 or ends[1] == ends[3]:
            continue
        names = [_rtl_name(net, bits) for net in (ends[1], ends[3])]
        clocks = [bits.get(name) for name in names]
        if not targets.keys() >= set(clocks):
            continue
        sources = [_clock_sources(clock, drivers) for clock in clocks]
        roots = [{root for root, _, _ in found} for found in sources]
        common = roots[0] & roots[1]
        # Two clocks may share an enable; the constrained sources are the clocks among them.
        if common & targets.keys():
            common &= targets.keys()
        elif all(found & targets.keys() for found in roots):
            continue
        budgets = [
            _budget_ns(
                [targets[clock] for clock in clocks],
                (launch[1], capture[1]),
                (launch[2] + _edge(ends[0]), capture[2] + _edge(ends[2])),
            )
            for launch, capture in product(*sources)
            if launch[0] == capture[0] and launch[0] in common
        ]
        if budgets:
            slack = round(min(budgets) - _path_ns(path), 3)
            yield f"{ends[0]} {names[0]} -> {ends[2]} {names[1]}", slack


def _edge(edge: str) -> Fraction:
    return Fraction(edge == "negedge", 2)


def _budget_ns(
    mhz: list[float], rates: tuple[Fraction, Fraction], turns: tuple[Fraction, Fraction]
) -> float:
    """The shortest time from a launch edge to the next capture edge.

    Each clock has its target, its rate against the common source, and the turns of
    its own period by which its edge is late.
    """
    # The source period in ns; of two targets that disagree, the faster one holds.
    source_ns = 1e3 / max(target / float(rate) for target, rate in zip(mhz, rates, strict=True))
    launch, capture = 1 / rates[0], 1 / rates[1]  # periods, in source periods
    # Edges of both clocks lie on a grid of this step, shifted by their phases.
    step = Fraction(
        math.gcd(launch.numerator * capture.denominator, capture.numerator * launch.denominator),
        launch.denominator * capture.denominator,
    )
    shift = turns[1] * capture - turns[0] * launch
    return source_ns * float(shift % step or step)


def _clock_sources(bit: object, drivers: Mapping[object, Any]) -> set[_Source]:
    """The nets clock *bit* comes from, each with its rate against that net and its phase.

    Each source goes on from net to net until no net gets a new one, so no order matters. In a
    loop a phase stays within one turn, a source passes a cell that changes the rate at one rate
    only, and a PLL output that shifts the phase once: each pass could give a new rate or phase.
    """
    if isinstance(bit, str):  # a constant
        return set()
    inputs: dict[object, dict[object, set[Fraction]]] = {}
    readers: dict[object, list[object]] = {bit: []}
    behind = [bit]
    while behind:
        if (net := behind.pop()) in drivers and net not in inputs:
            inputs[net] = _clock_inputs(net, drivers)
            behind += inputs[net]
            for source in inputs[net]:
                readers.setdefault(source, []).append(net)
    arcs = ((source, net) for source, nets in readers.items() for net in nets)
    loop_of: dict[object, int] = {
        net: number for number, loop in enumerate(loops.find_loops(arcs)) for net in loop
    }
    found: dict[object, set[tuple[Any, ...]]] = {net: set() for net in readers}
    start = Fraction(1), Fraction(), frozenset()
    todo: list[tuple[object, tuple[Any, ...]]]
    todo = [(net, (net, *start)) for net in readers.keys() - drivers.keys()]
    while todo:
        net, source = todo.pop()
        if source in found[net]:
            continue
        found[net].add(source)
        root, rate, turns, passed = source
        for reader in readers[net]:
            change, delay = _clock_change(*drivers[reader])
            loop = loop_of.get(reader)
            # A walk never returns to a loop it left: forgetting it merges equal sources.
            after = passed if loop == loop_of.get(net) else frozenset()
            if loop is not None and (change != 1 or delay):
                if any(reader == cell and (delay or rate != at) for cell, at in after):
                    continue
                after |= {(reader, rate)}
            for shift in inputs[reader][net]:
                late = turns * change + shift
                late = late if loop is None else late % 1
                todo.append((reader, (root, rate * change, late, after)))
    return {(root, rate, turns) for root, rate, turns, _ in found[bit]}


def _clock_inputs(bit: object, drivers: Mapping[object, Any]) -> dict[object, set[Fraction]]:
    """The nets a clock can reach *bit* from through one cell, and the turns each way delays it."""
    cell, output = drivers[bit]
    if cell["type"] in (*_LUTS, *_LUT_MUXES):
        # An input that changes nothing is no way for a clock, and closes no loop.
        return {net: shifts for net, shifts in _lut_shifts(bit, drivers).items() if shifts}
    # A sum bit of a carry cell may rise or fall with each input.
    either = {Fraction(), Fraction(1, 2)}
    shifts = either if cell["type"] == "CCU2C" else {_clock_change(cell, output)[1]}
    return {net: shifts for net in _inputs(cell) if not isinstance(net, str)}


def _inputs(cell: Mapping[str, Any]) -> list[object]:
    """The net at each of the cell's inputs in :data:`_CLOCK_PATH`; an open one is constant."""
    pins = _CLOCK_PATH[cell["type"]].split()
    if cell["type"] == "DCSC" and cell["connections"].get("MODESEL") == ["0"]:
        # A mode such as CLK0_LOW never passes CLK1.
        mode = cell["parameters"].get("DCSMODE", "POS")
        pins = [pin for pin in pins if mode.startswith(pin)] or pins
    return [(cell["connections"].get(pin) or ["0"])[0] for pin in pins]


def _lut_nets(bit: object, drivers: Mapping[object, Any]) -> dict[object, None]:
    """The nets that decide *bit* through the LUT, or the mux and the LUTs it joins, behind it."""
    cell = drivers[bit][0] if bit in drivers else {"type": ""}
    if cell["type"] in _LUTS:
        return dict.fromkeys(_inputs(cell))
    if cell["type"] in _LUT_MUXES:
        *joined, select = _inputs(cell)
        nets = [net for source in joined for net in _lut_nets(source, drivers)]
        return dict.fromkeys([*nets, select])
    return {bit: None}


def _lut_value(bit: object, drivers: Mapping[object, Any], values: Mapping[object, int]) -> int:
    """The value of *bit* for the *values* of its :func:`_lut_nets`."""
    cell = drivers[bit][0]

    def value(net: object) -> int:
        if isinstance(net, str):
            return int(net == "1")
        return values[net] if net in values else _lut_value(net, drivers, values)

    nets = _inputs(cell)
    if cell["type"] in _LUT_MUXES:
        return value(nets[value(nets[2])])
    row = sum(value(net) << index for index, net in enumerate(nets))
    return int(cell["parameters"].get(_LUTS[cell["type"]], "0"), 2) >> row & 1


def _lut_shifts(bit: object, drivers: Mapping[object, Any]) -> dict[object, set[Fraction]]:
    """For each net of :func:`_lut_nets`, the turns by which an edge of *bit* is late.

    Half a turn when *bit* falls as the net rises, none when it rises too. A latch feeds
    itself: only the inputs for which it does not hold its value give its output
    an edge. Empty for an input of any other LUT that changes nothing. Yosys gives a LUT and
    its muxes seven inputs at most; either edge counts for one that RTL builds with too many
    to try.
    """
    nets = _lut_nets(bit, drivers)
    inputs = [net for net in nets if net != bit and not isinstance(net, str)]

    if len(inputs) > 12:
        return {net: {Fraction(), Fraction(1, 2)} for net in inputs}

    def value(row: int) -> int | None:  # None where the latch holds
        values = {net: row >> index & 1 for index, net in enumerate(inputs)}
        low, high = (_lut_value(bit, drivers, {**values, bit: held}) for held in (0, 1))
        return low if low == high else None

    table = [value(row) for row in range(1 << len(inputs))]
    shifts = {}
    for index, net in enumerate(inputs):
        pairs = [(low, table[row | 1 << index]) for row, low in enumerate(table)]
        edges = {
            Fraction(low, 2) for low, high in pairs if low is not None and high not in (None, low)
        }
        # The enable of a latch is no edge of its output.
        shifts[net] = edges or ({Fraction()} if bit in nets else set())
    return shifts


def _clock_change(cell: Mapping[str, Any], output: str) -> tuple[Fraction, Fraction]:
    """How *cell* changes the rate of a clock at *output*, and the turns it delays it."""
    parameters = cell.get("parameters", {})
    if cell["type"] == "CLKDIVF":
        return 1 / Fraction(parameters.get("DIV", "2.0")), Fraction()
    if cell["type"].startswith("SB_PLL40"):
        return _ice40_pll(cell["type"], parameters, output)
    if cell["type"] != "EHXPLLL":
        return Fraction(1), Fraction()
    if parameters.get(f"OUTDIVIDER_MUX{_PLL_MUXES.get(output)}") == "REFCLK":
        return Fraction(1), Fraction()

    def number(name: str, default: str) -> int:
        return int(parameters.get(name, default), 2)

    feedback = f"CLK{parameters.get('FEEDBK_PATH', 'CLKOP')[3:].strip('K_')}"
    divider = number(f"{output}_DIV", "1")
    rate = Fraction(
        number("CLKFB_DIV", "1") * number(f"{feedback}_DIV", "1"),
        number("CLKI_DIV", "1") * divider,
    )
    vco_turns = [
        number(f"{port}_CPHASE", "0") + Fraction(number(f"{port}_FPHASE", "0"), 8)
        for port in (output, feedback)
    ]
    return rate, (vco_turns[0] - vco_turns[1]) / divider


def _ice40_pll(kind: str, parameters: Mapping[str, str], output: str) -> tuple[Fraction, Fraction]:
    """:func:`_clock_change` of an iCE40 PLL, whose edges are taken to follow its input's."""
    side = output[-1] if output[-1] in "AB" else ""
    if kind == "SB_PLL40_2_PAD" and side == "A":  # the input clock
        return Fraction(1), Fraction()
    select = parameters.get(f"PLLOUT_SELECT{side and f'_PORT{side}'}", "GENCLK")
    path = parameters.get("FEEDBACK_PATH", "SIMPLE")
    # nextpnr also takes the number of a path; Yosys writes it in binary.
    if re.fullmatch("[01]+", path):
        path = {0: "DELAY", 1: "SIMPLE", 2: "PHASE_AND_DELAY"}.get(int(path, 2), "EXTERNAL")

    def number(name: str) -> int:
        return int(parameters.get(name, "0"), 2)

    register = {1: 7, 3: 5}.get(number("SHIFTREG_DIV_MODE"), 4)
    rate = Fraction(number("DIVF") + 1, number("DIVR") + 1)
    if path == "SIMPLE":  # the feedback comes before the output divider
        rate /= 2 ** number("DIVQ")
    elif path == "PHASE_AND_DELAY":  # the feedback comes after the shift register
        rate *= register
    if select == "GENCLK_HALF":
        rate /= 2
    elif select.startswith("SHIFTREG"):
        rate /= register
    return rate, Fraction(select == "SHIFTREG_90deg", 4)


def _whole_chip_buffers_error(build: FpgaBuild, text: str) -> str:
    """Name the clock buffers that stopped the router of an out-of-context build, if any did."""
    if not (build.out_of_context and _ROUTER_ASSERT_RE.search(text)):
        return ""
    buffers = ", ".join(
        f"{cell['type']} {name!r}"
        for name, cell in _read_top(build.work_root / NETLIST)["cells"].items()
        if cell["type"] in _WHOLE_CHIP_BUFFERS
    )
    return buffers and (
        f"nextpnr cannot build {buffers} with out_of_context: true; build the whole chip "
        "(out_of_context: false) or leave the clock buffer out of the out-of-context Target"
    )


def _apply_failure(
    metrics: FpgaMetrics,
    build: FpgaBuild,
    result: SubprocessResult,
    project_paths: ProjectSourcePaths,
) -> None:
    """Apply design-vs-infrastructure ownership to a run that did not finish."""
    text = project_paths.project_text(f"{result.stdout}\n{result.stderr}")
    failure = classify_eda_failure(
        replace(result, stdout=text, stderr=""),
        expected_stage="nextpnr",
        expected_executable=find_missing_executable(text),
        design_diagnostic="\n".join(match[0] for match in _REJECTED_RE.finditer(text)),
    )
    if failure is not None and failure.kind == "design":
        metrics.returncode, metrics.failure_output = 1, failure.diagnostic
        return
    metrics.returncode = 2
    metrics.failure_output = "\n".join(text.strip().splitlines()[-40:])
    metrics.infra_error = _whole_chip_buffers_error(build, text) or (
        failure.reason if failure else first_tool_diagnostic(text)
    )
