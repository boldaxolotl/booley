"""Read what a Yosys and nextpnr run left behind: metrics and failure ownership."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator, Mapping
from dataclasses import replace
from fractions import Fraction
from pathlib import Path
from typing import Any

from booley.core.boundary import as_dict
from booley.evidence.timing import ClockTiming, make_clock_timing
from booley.flows import artifacts
from booley.flows.base import SubprocessResult
from booley.flows.eda_failures import (
    classify_eda_failure,
    find_missing_executable,
    first_tool_diagnostic,
)
from booley.flows.source_paths import ProjectSourcePaths

from ...metrics import FpgaMetrics
from ...tool_set import FpgaBuild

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
# RTL that sv2v, Yosys or nextpnr rejects. A named file that cannot be opened is not RTL.
_REJECTED_RE = re.compile(
    r"^(?:\S+:\d+(?::\d+)?: (?:ERROR|Parse error|Lexical error): ?(?!.*(?:open|No such|not find) file)"
    r"|ERROR: (?:Module .* referenced in module |Latch inferred for signal |Found \d+ problems in "
    r"|Timing analysis failed due to combinational loops|Net '.*' is multiply driven )"
    r"|Warning: Cell .* is a latch of type ).*$",
    re.MULTILINE,
)


def read_run(
    build: FpgaBuild, result: SubprocessResult, project_paths: ProjectSourcePaths
) -> tuple[FpgaMetrics, str]:
    """Interpret one run; also return the log text to persist."""
    dirs = artifacts.artifacts_block(build.work_dir, dirs={"build": build.work_root}).get("dirs")
    versions = build.work_root / VERSIONS
    lines = versions.read_text(encoding="utf-8").splitlines() if versions.is_file() else []
    metrics = FpgaMetrics(
        hold_slack="not reported",
        elapsed_s=result.duration_s,
        timed_out=result.timed_out,
        returncode=result.returncode,
        dirs=as_dict(dirs) or {},
        run_evidence={"tool_versions": dict(zip(("yosys", "nextpnr"), lines, strict=False))},
    )
    if result.returncode == 0 and not result.timed_out:
        try:
            _read_reports(metrics, build.work_root)
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            metrics.returncode = 2
            metrics.infra_error = f"nextpnr {REPORT} is missing or unreadable: {exc!r}"
    else:
        _apply_failure(metrics, result, project_paths)
    return metrics, f"{result.stdout}\n{result.stderr}"


def _read_reports(metrics: FpgaMetrics, work_root: Path) -> None:
    """Fill *metrics* from the report nextpnr writes once routing is complete."""
    report = json.loads((work_root / REPORT).read_text(encoding="utf-8"))
    log = (work_root / NEXTPNR_LOG).read_text(encoding="utf-8", errors="replace")
    used = {bel: int(row["used"]) for bel, row in report["utilization"].items()}
    for net, row in report["fmax"].items():
        name = _rtl_name(net)
        metrics.per_clock[name] = _clock_timing(name, row["achieved"], row["constraint"])
    slacks = [row.wns_ns for row in metrics.per_clock.values() if row.wns_ns is not None]
    for crossing, slack in _crossing_slacks(report, log, work_root / NETLIST):
        slacks.append(slack)
        if slack < 0:
            metrics.failure_output += f"{crossing}: setup slack {slack:.3f} ns\n"
    metrics.wns_ns = min(slacks, default=None)
    metrics.lut_count, metrics.ff_count = used["TRELLIS_COMB"], used["TRELLIS_FF"]
    metrics.bram_count, metrics.dsp_count = used["DP16KD"], used["MULT18X18D"]
    metrics.route_completed = True
    if dropped := _DROPPED_RE.findall(log):
        metrics.returncode = 2
        nets = ", ".join(map(repr, dropped))
        metrics.infra_error = f"nextpnr ignored the constraint on {nets}: no such port or net"


def _rtl_name(net: str) -> str:
    """The name of a clock net before nextpnr buffered it."""
    return net.removeprefix("$glbnet$").removesuffix("$TRELLIS_IO_IN")


def _clock_timing(clock: str, fmax_mhz: float, target_mhz: float) -> ClockTiming:
    # nextpnr counts whole picoseconds and reports their inverse.
    path_ns, period_ns = round(1e3 / fmax_mhz, 3), round(1e3 / target_mhz, 3)
    if target_mhz == _UNCONSTRAINED_MHZ:
        return ClockTiming(clock, critical_path_ps=path_ns * 1e3, fmax_mhz=round(fmax_mhz, 3))
    return make_clock_timing(clock, period_ns, round(period_ns - path_ns, 3), None)


def _crossing_slacks(
    report: Mapping[str, Any], log: str, netlist: Path
) -> Iterator[tuple[str, float]]:
    """Setup slack of the worst path between each two constrained clocks of one source.

    nextpnr judges such a path in its log only, and not at all when both clocks have the
    same delay from their source, come from one PLL, or have no path of their own. It also
    allows the path a whole period, whatever the edges, rates and phases of the clocks.
    """
    modules = json.loads(netlist.read_text(encoding="utf-8"))["modules"].values()
    top = next(module for module in modules if "top" in module["attributes"])
    bits: dict[str, object] = {}  # aliases share one
    for name, net in top["netnames"].items():
        order = -1 if net.get("upto") else 1
        for index, bit in enumerate(net["bits"][::order], net.get("offset", 0)):
            bits[name] = bits[f"{name}[{index}]"] = bit
    targets = {
        bits.get(_rtl_name(match["net"])): float(match["mhz"]) + rounding
        for pattern, rounding in _TARGET_RES.items()
        for match in pattern.finditer(log)
    }
    exact = {bits.get(_rtl_name(net)): row["constraint"] for net, row in report["fmax"].items()}
    targets |= {bit: mhz for bit, mhz in exact.items() if bit in targets}
    drivers = {
        cell["connections"][port][0]: (cell, port)
        for cell in top["cells"].values()
        if cell["type"] in _CLOCK_PATH
        for port, direction in cell["port_directions"].items()
        if direction == "output" and cell["connections"][port]
    }
    for path in report["critical_paths"]:
        ends = f"{path['from']} {path['to']}".split()
        # An asynchronous end has no edge. nextpnr judges a clock's own paths itself.
        if len(ends) != 4 or ends[1] == ends[3]:
            continue
        clocks = [bits.get(_rtl_name(net)) for net in (ends[1], ends[3])]
        if not targets.keys() >= set(clocks):
            continue
        sources = [_clock_sources(clock, drivers, set()) for clock in clocks]
        # Two clocks may share an enable; the constrained sources are the clocks among them.
        sources = [
            {s: found[s] for s in found.keys() & targets.keys() or found} for found in sources
        ]
        for source in sources[0].keys() & sources[1].keys():
            ratio = Fraction(targets[clocks[1]] / targets[clocks[0]]).limit_denominator(128)
            # Edges of both clocks lie on a grid of this step, shifted by their phases.
            step_ns = 1e3 / targets[clocks[1]] / ratio.denominator
            turns = [sources[0][source] + Fraction(ends[0] == "negedge", 2)]
            turns += [sources[1][source] + Fraction(ends[2] == "negedge", 2)]
            shift = turns[1] * ratio.denominator - turns[0] * ratio.numerator
            budget_ns = step_ns * float(shift % 1 or 1)
            slack = round(budget_ns - sum(segment["delay"] for segment in path["path"]), 3)
            yield f"{ends[0]} {_rtl_name(ends[1])} -> {ends[2]} {_rtl_name(ends[3])}", slack


def _clock_sources(
    bit: object, drivers: Mapping[object, Any], seen: set[object]
) -> dict[object, Fraction]:
    """The nets clock *bit* comes from, each with the phase a PLL gives it, in turns."""
    if bit in seen or isinstance(bit, str):  # a constant is a string
        return {}
    seen.add(bit)
    if bit not in drivers:
        return {bit: Fraction()}
    cell, output = drivers[bit]
    inputs = [cell["connections"].get(port) for port in _CLOCK_PATH[cell["type"]].split()]
    found: dict[object, Fraction] = {}
    for net in filter(None, inputs):
        found |= _clock_sources(net[0], drivers, seen)
    if cell["type"] == "EHXPLLL":
        return dict.fromkeys(found, _pll_phase(cell["parameters"], output))
    return found


def _pll_phase(parameters: Mapping[str, str], output: str) -> Fraction:
    """The phase of a PLL *output* against the PLL's input, in turns of the output."""
    feedback = f"CLK{parameters.get('FEEDBK_PATH', 'CLKOP')[3:].strip('K_')}"
    vco_turns = [
        int(parameters.get(f"{port}_CPHASE", "0"), 2)
        + Fraction(int(parameters.get(f"{port}_FPHASE", "0"), 2), 8)
        for port in (output, feedback)
    ]
    return (vco_turns[0] - vco_turns[1]) / int(parameters.get(f"{output}_DIV", "1"), 2)


def _apply_failure(
    metrics: FpgaMetrics, result: SubprocessResult, project_paths: ProjectSourcePaths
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
    metrics.infra_error = failure.reason if failure else first_tool_diagnostic(text)
