"""OpenROAD timing constraints, commands, and report interpretation."""

from __future__ import annotations

import contextlib
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, NamedTuple

from booley.core.boundary import as_float
from booley.evidence.timing import derive_critical_path_and_fmax
from booley.flows.synth.timing import (
    DEFAULT_TIMING_REPORT_PATHS,
    PerClockRow,
    TimingPath,
    UnconstrainedTiming,
    parse_perclock,
    parse_unconstrained_timing,
)

_STA_SLACK_RE = re.compile(r"STA_WORST_SLACK_NS:\s*([-+]?\d+(?:\.\d+)?)")
_REG2REG_SLACK_RE = re.compile(r"STA_REG2REG_SLACK_NS:\s*([-+]?\d+(?:\.\d+)?)")
_INSTANCE_COUNT_RE = re.compile(r"OPENROAD_INSTANCE_COUNT:\s*(\d+)")
_AREA_RE = re.compile(
    r"Design\s+area\s+([\d.]+)\s*um?\^2\s+[\d.]+\s*%\s*utilization", re.IGNORECASE
)


def slack_cap_tcl(slacks_var: str) -> str:
    """Tcl option capping ``report_checks`` at the slack of the last kept path.

    ``get_property slack`` returns the slack rounded to six decimals, while
    ``-slack_max`` compares against the unrounded value. When the rounding goes
    down, the cap would drop the last kept path (and with one path, every
    path). One printed unit (1e-6 ns) of margin keeps it; a path that near-ties
    with the last kept one may then also be listed.
    """
    return f"-slack_max [expr {{[lindex ${slacks_var} end] + 1e-6}}]"


def top_paths_report_tcl(
    slacks_var: str, count: int, report_path: str, *, path_delay: Literal["max", "min"] = "max"
) -> str:
    """Tcl writing a text ``report_checks`` that holds the global worst *count* paths.

    ``report_checks -group_path_count N`` applies N per path group (each clock,
    SDC ``group_path``, async and gating group), so on its own it can list
    N x G paths. Capping it with ``-slack_max`` at the slack of the last kept
    path makes the text report hold the global worst *count* setup (``max``) or
    hold (``min``) paths (plus near ties). With no paths the report runs
    uncapped and says "No paths".

    ``$slacks_var`` must hold the kept paths' slacks as plain numbers, worst
    first: ``report_checks`` frees the path objects ``find_timing_paths``
    returned, so touching them afterwards crashes OpenROAD.
    """
    base = f"report_checks -path_delay {path_delay} -sort_by_slack -group_path_count {count}"
    return (
        f"if {{[llength ${slacks_var}] > 0}} {{\n"
        f"  {base} {slack_cap_tcl(slacks_var)} > {{{report_path}}}\n"
        "} else {\n"
        f"  {base} > {{{report_path}}}\n"
        "}\n"
    )


def hold_timing_tcl(report_path: str, *, report_paths: int = DEFAULT_TIMING_REPORT_PATHS) -> str:
    """Tcl writing the worst *report_paths* min-delay (hold) paths to *report_path*."""
    return (
        "set _hold_paths [find_timing_paths -path_delay min -sort_by_slack "
        f"-group_path_count {report_paths}]\n"
        "set _hold_slacks {}\n"
        f"foreach _hold_p [lrange $_hold_paths 0 {report_paths - 1}] "
        "{ lappend _hold_slacks [get_property $_hold_p slack] }\n"
        + top_paths_report_tcl("_hold_slacks", report_paths, report_path, path_delay="min")
    )


def _clock_probe_tcl(path_expr: str, same_var: str, period_var: str) -> str:
    """Tcl statements classifying one path end by its launch and capture clocks.

    Sets ``$same_var`` to 1 when the path's ``startpoint_clock`` and
    ``endpoint_clock`` are the same clock and to 0 otherwise (a different
    clock, or an unclocked end, which STA reports as the string ``NULL``), and
    ``$period_var`` to the capture clock's period in ns (``NA`` when the end is
    unclocked). Clocks are compared by object handle, never by name. Must run
    inside ``catch``.
    """
    return (
        f"set {same_var} 0\n"
        f'set {period_var} "NA"\n'
        f"set _pc {path_expr}\n"
        "set _sc [get_property $_pc startpoint_clock]\n"
        "set _ec [get_property $_pc endpoint_clock]\n"
        'if {$_ec ne "NULL"} {\n'
        f'  set {period_var} [format "%.6f" [get_property $_ec period]]\n'
        f'  if {{$_sc ne "NULL" && $_sc eq $_ec}} {{ set {same_var} 1 }}\n'
        "}\n"
    )


def path_clocks_tcl(marker: str, path_expr: str) -> str:
    """Tcl that prints *marker* with the clocks of the timing path *path_expr*.

    The line reads ``<marker>: same_clock=<1|0> capture_period_ns=<ns|NA>``.
    Python derives Fmax from it only for a same-clock path
    (:func:`parse_openroad_results`). Under ``catch``: a failing query yields
    no marker, hence no Fmax, instead of aborting the ``-exit`` run. Like the
    slack queries, it must run before ``report_checks``, which frees the path
    objects.
    """
    probe = _clock_probe_tcl(path_expr, "_same", "_cap")
    puts = f'puts "{marker}: same_clock=$_same capture_period_ns=$_cap"\n'
    return "catch {\n" + probe + puts + "}\n"


# Names both ends of a timing path for timing_path_tcl. A missing net is the string
# ``NULL`` or empty and must not reach get_property: even under ``catch``, STA prints
# an ``[ERROR STA-2201]`` line into the run log. For a port, ``get_cells -of_objects``
# returns a connected cell, hence the ``is_port`` test.
PATH_ENDS_PROC_TCL = r"""
proc booley_path_end {end pin} {
  set is_port [get_property $pin is_port]
  set owner [expr {$is_port ? $pin : [get_cells -of_objects $pin]}]
  set line ""
  foreach out {Q QN} {
    set name ""
    if {!$is_port} {
      catch {
        set net [get_nets -of_objects [get_pins -of_objects $owner -filter "name==$out"]]
        if {$net ni {"" NULL}} { set name [get_property $net full_name] }
      }
    }
    append line " ${end}_$out=$name"
  }
  return "$line ${end}_cell=[get_property $owner full_name]"
}
""".lstrip()


def timing_path_tcl(marker: str, path_expr: str) -> str:
    """Tcl that prints *marker* with the ends and logic levels of the path *path_expr*.

    Each end gives the nets on its register's ``Q`` and ``QN`` pins, empty when
    missing, and its cell or port name; :func:`parse_timing_path` picks the name.
    The path's ``points`` are one pin at each end and two per cell between them.
    Under ``catch`` and before ``report_checks``, like :func:`path_clocks_tcl`.
    Needs :data:`PATH_ENDS_PROC_TCL`.
    """
    return (
        "catch {\n"
        f"set _pp {path_expr}\n"
        "set _levels [expr {([llength [get_property $_pp points]] - 2) / 2}]\n"
        f'puts "{marker}: levels=$_levels'
        "[booley_path_end start [get_property $_pp startpoint]]"
        '[booley_path_end end [get_property $_pp endpoint]]"\n'
        "}\n"
    )


def reg2reg_timing_tcl(
    report_path: str | None = None, *, report_paths: int = DEFAULT_TIMING_REPORT_PATHS
) -> str:
    """Tcl that prints the worst register-to-register setup slack.

    Physical mode emits this alongside the overall worst path so the internal
    (reg->reg) critical path is always visible. The overall worst
    path is the single most-negative-slack path in the design; with a non-zero
    ``set_input_delay``/``set_output_delay`` budget an I/O path routinely wins
    it, hiding the true reg->reg Fmax.  Restricting ``find_timing_paths`` to
    ``all_registers`` on both ends reports the internal path directly.

    ``report_path``, when given, also dumps the reg->reg path detail
    (gate-by-gate arrival table) for the worst ``report_paths`` paths there.
    Without it the reg->reg Fmax number was surfaced but the path behind it was
    not: ``overall.rpt`` lists the worst overall paths, which on an I/O-bound
    design are pad-to-pad feed-throughs — useless for deciding what RTL to
    pipeline.  Digging the reg->reg path out then meant re-running timing
    analysis by hand.  ``STA_REG2REG_SLACK_NS`` is always the single worst
    path's slack, whatever ``report_paths`` is. ``STA_REG2REG_CLOCKS`` follows it
    with that path's own clocks (:func:`path_clocks_tcl`), printed before the
    report because ``report_checks`` frees the path objects. So does
    ``STA_REG2REG_PATH`` (:func:`timing_path_tcl`), which needs the caller to have
    emitted :data:`PATH_ENDS_PROC_TCL`.

    Wrapped in ``catch``: a purely combinational design (no registers) or an
    timer without ``all_registers`` degrades to *no* marker rather than
    failing the whole timing run — same warn-and-degrade contract as the rest
    of this module.  The report write sits under its own ``catch`` inside the
    same guard, so an engine that can find the paths but chokes on the report
    still yields the marker.
    """
    report_block = ""
    if report_path is not None:
        # The guard below ensures the slack list is non-empty, so the cap is valid.
        report_block = (
            "  catch {report_checks -path_delay max -sort_by_slack "
            f"-group_path_count {report_paths} -from [all_registers] -to [all_registers] "
            f"-format full {slack_cap_tcl('_r2r_slacks')} > {{{report_path}}}}}\n"
        )
    return (
        "if {![catch {set _r2r [find_timing_paths -path_delay max "
        f"-sort_by_slack -group_path_count {report_paths} -from [all_registers] "
        "-to [all_registers]]}] && [llength $_r2r] > 0} {\n"
        "  set _r2r_slacks {}\n"
        f"  foreach _p [lrange $_r2r 0 {report_paths - 1}] "
        "{ lappend _r2r_slacks [get_property $_p slack] }\n"
        '  puts [format "STA_REG2REG_SLACK_NS: %.6f" [lindex $_r2r_slacks 0]]\n'
        f"{path_clocks_tcl('STA_REG2REG_CLOCKS', '[lindex $_r2r 0]')}"
        f"{timing_path_tcl('STA_REG2REG_PATH', '[lindex $_r2r 0]')}"
        f"{report_block}"
        "}\n"
    )


def constraint_check_tcl(report_dir: Path) -> str:
    """Tcl that lists what the authored SDC leaves untimed, as a prefixed block.

    Runs OpenSTA's ``check_setup`` for input ports without ``set_input_delay``,
    output ports without ``set_output_delay``, and unconstrained endpoints (clock
    ports are not listed). The output is captured and re-printed between
    ``STA_CONSTRAINT_CHECK: begin`` and ``end``, every line prefixed: raw
    ``Warning:`` lines would be counted as an actionable EDA warning and turn a
    PASS into WARN, and the NOTE built from this block must not move the
    verdict. The begin/end pair tells "checked, nothing found" from "not
    checked". The unprefixed text also goes, uncapped, to ``unconstrained.rpt`` in
    ``report_dir`` because ``run.log`` keeps only the tail of a very large run.

    Wrapped in ``catch``: an engine without the command loses only this block,
    the same warn-and-degrade contract as the rest of this module.
    """
    return (
        "if {![catch {with_output_to_variable _cc {check_setup -verbose "
        "-no_input_delay -no_output_delay -unconstrained_endpoints}}]} {\n"
        f"  set _ccf [open {{{(report_dir / 'unconstrained.rpt').as_posix()}}} w]\n"
        "  puts -nonewline $_ccf $_cc\n"
        "  close $_ccf\n"
        '  puts "STA_CONSTRAINT_CHECK: begin"\n'
        '  foreach _l [split $_cc "\\n"] {\n'
        '    if {[string trim $_l] ne ""} { puts "STA_CONSTRAINT_CHECK: $_l" }\n'
        "  }\n"
        '  puts "STA_CONSTRAINT_CHECK: end"\n'
        "}\n"
    )


class PathClocks(NamedTuple):
    """The clocks of one timing path, from a :func:`path_clocks_tcl` marker."""

    same_clock: bool
    capture_period_ns: float | None


def parse_path_clocks(text: str, marker: str) -> PathClocks | None:
    """Parse the ``<marker>:`` clocks line from STA stdout, or None when absent."""
    match = re.search(
        rf"{re.escape(marker)}:\s*same_clock=([01])\s+capture_period_ns=(NA|[-+]?\d+(?:\.\d+)?)",
        text,
    )
    if match is None:
        return None
    period = None if match.group(2) == "NA" else float(match.group(2))
    return PathClocks(match.group(1) == "1", period)


def perclock_timing_tcl() -> str:
    """Tcl that prints one ``STA_PERCLOCK`` marker per clock in the design.

    Fmax and critical-path delay are inherently per-clock, so physical mode
    iterates ``[all_clocks]`` and, for each, reports its own worst setup
    (``-path_delay max``) and hold (``-path_delay min``) slack against paths
    *ending* in that clock domain (``-to $clk``). The marker carries the clock's
    name, its constrained period (ns), both slacks (ns), and ``setup_same_clock``:
    1 when the worst setup path is launched by that same clock, else 0 (another
    clock, an unclocked start, or no setup path). Python derives the per-clock
    critical path/Fmax from period and setup slack
    (:func:`booley.evidence.timing.derive_critical_path_and_fmax`) only for a
    same-clock path, exactly as the overall path does. A clock with no
    setup/hold path emits ``NA`` for that slack.

    Every step is wrapped in ``catch``: a build lacking ``all_clocks`` /
    ``-to <clock>`` support degrades to *no* per-clock markers (the aggregate
    worst-slack and reg->reg markers still stand) rather than failing the run —
    the same warn-and-degrade contract as the rest of this module.

    Portability: the OpenSTA Tcl embedded by this pinned OpenROAD build returns
    plain Tcl lists but does not define ``foreach_in_collection``. Install a
    small ``foreach`` shim when the command is absent so per-clock reporting
    cannot abort an otherwise-complete physical run.
    """
    return (
        "if {[llength [info commands foreach_in_collection]] == 0} {\n"
        "  proc foreach_in_collection {_var _coll _body} {\n"
        "    upvar 1 $_var _v\n"
        "    foreach _v $_coll { uplevel 1 $_body }\n"
        "  }\n"
        "}\n"
        "if {![catch {set _clks [all_clocks]}]} {\n"
        "  foreach_in_collection _clk $_clks {\n"
        "    set _cn [get_property $_clk name]\n"
        "    set _per [get_property $_clk period]\n"
        '    set _wns "NA"\n'
        "    set _ssc 0\n"
        "    if {![catch {set _sp [find_timing_paths -path_delay max "
        "-sort_by_slack -group_path_count 1 -to $_clk]}] && [llength $_sp] > 0} {\n"
        '      set _wns [format "%.6f" [get_property [lindex $_sp 0] slack]]\n'
        "      catch {\n"
        f"{_clock_probe_tcl('[lindex $_sp 0]', '_same', '_cap')}"
        "        set _ssc $_same\n"
        "      }\n"
        "    }\n"
        '    set _whs "NA"\n'
        "    if {![catch {set _hp [find_timing_paths -path_delay min "
        "-sort_by_slack -group_path_count 1 -to $_clk]}] && [llength $_hp] > 0} {\n"
        '      set _whs [format "%.6f" [get_property [lindex $_hp 0] slack]]\n'
        "    }\n"
        '    puts [format "STA_PERCLOCK: name=%s period_ns=%.6f wns_ns=%s '
        'whs_ns=%s setup_same_clock=%s" $_cn $_per $_wns $_whs $_ssc]\n'
        "  }\n"
        "}\n"
    )


def parse_timing_path(
    text: str, marker: str, kind: str, slack_ns: float | None
) -> TimingPath | None:
    """The path a :func:`timing_path_tcl` line names, or None when absent or cut short."""
    match = re.search(
        rf"^{marker}: levels=(\d+) start_Q=(\S*) start_QN=(\S*) start_cell=(\S+)"
        r" end_Q=(\S*) end_QN=(\S*) end_cell=(\S+)\n",
        text,
        re.MULTILINE,
    )
    if match is None or slack_ns is None:
        return None
    levels, start_q, start_qn, start_cell, end_q, end_qn, end_cell = match.groups()
    return TimingPath(
        kind, start_q or start_qn or start_cell, end_q or end_qn or end_cell, slack_ns, int(levels)
    )


def parse_overall_csv_worst_slack(text: str) -> float | None:
    """Return the minimum slack in Booley's own ``overall.csv.rpt``, if any.

    The file is written by Booley's STA Tcl as ``startpoint,endpoint,slack``
    rows, so the third field of every row with at least three fields is a
    slack. An empty file (STA found no paths) yields ``None``.
    """
    values: list[float] = []
    for line in text.splitlines():
        parts = [part.strip() for part in line.split(",")]
        if len(parts) >= 3:
            with contextlib.suppress(ValueError):
                values.append(float(parts[2]))
    return min(values) if values else None


def parse_openroad_area(text: str) -> float | None:
    """Parse the placed area in µm² from ``report_design_area`` output.

    Accepts both the legacy ``u^2`` unit and 26Q3's ``um^2`` spelling. Returns
    None when the line is absent or unparseable.
    """
    match = _AREA_RE.search(text)
    return as_float(match.group(1)) if match else None


@dataclass(frozen=True)
class OpenRoadResults:
    """What a fresh OpenROAD log and its overall CSV report measured."""

    area_um2: float | None
    instance_count: int | None
    worst_slack_ns: float | None
    reg2reg_slack_ns: float | None
    reg2reg_fmax_mhz: float | None
    per_clock: dict[str, PerClockRow]
    unconstrained: UnconstrainedTiming | None
    worst_paths: tuple[TimingPath, ...]

    @property
    def timing_reported(self) -> bool:
        """Whether any timing query reported a slack or a clock."""
        return (
            self.worst_slack_ns is not None
            or self.reg2reg_slack_ns is not None
            or bool(self.per_clock)
        )


def _overall_worst_slack(log: str, overall_csv: str | None) -> float | None:
    """The minimum ``STA_WORST_SLACK_NS`` of *log*, else of the CSV report.

    Only the marker counts in the log. OpenROAD's own lines (for example
    GPL-0028's ``Bin count (X, Y): 4 , 4``) can look like numeric CSV rows, so
    scanning the log for them would invent a slack for a design with no paths.
    """
    markers = [float(slack) for slack in _STA_SLACK_RE.findall(log)]
    if markers:
        return min(markers)
    slack = as_float(parse_overall_csv_worst_slack(overall_csv or ""))
    return None if slack is None else round(slack, 6)


def _reg2reg_fmax(log: str, slack_ns: float) -> float | None:
    """Fmax (MHz) of the reg->reg path with *slack_ns*, or None.

    Only a path launched and captured by one clock is timed against that
    clock's period; with another clock, an unclocked end, or no clocks marker
    the path has only its slack.
    """
    clocks = parse_path_clocks(log, "STA_REG2REG_CLOCKS")
    if clocks is None or not clocks.same_clock:
        return None
    _, fmax_mhz = derive_critical_path_and_fmax(clocks.capture_period_ns, slack_ns)
    return None if fmax_mhz is None else round(fmax_mhz, 3)


def _worst_paths(
    log: str, reg2reg_slack_ns: float | None, worst_slack_ns: float | None
) -> tuple[TimingPath, ...]:
    """The worst reg->reg path, then the overall worst path when it is another one."""
    reg2reg = parse_timing_path(log, "STA_REG2REG_PATH", "reg2reg", reg2reg_slack_ns)
    overall = parse_timing_path(log, "STA_WORST_PATH", "overall", worst_slack_ns)
    if reg2reg is not None and overall == reg2reg._replace(kind="overall"):
        overall = None
    return tuple(path for path in (reg2reg, overall) if path is not None)


def parse_openroad_results(log: str, overall_csv: str | None) -> OpenRoadResults:
    """Read area, instance count and timing from an OpenROAD *log*.

    The overall, reg->reg and per-clock queries are independent: an SDC that
    false-paths the overall worst path still leaves the internal Fmax, and the
    reverse. (SETUP-29)
    """
    area_um2 = parse_openroad_area(log)
    instance_counts = _INSTANCE_COUNT_RE.findall(log)
    reg2reg = [float(slack) for slack in _REG2REG_SLACK_RE.findall(log)]
    reg2reg_slack_ns = min(reg2reg) if reg2reg else None
    worst_slack_ns = _overall_worst_slack(log, overall_csv)
    return OpenRoadResults(
        area_um2=None if area_um2 is None else round(area_um2, 3),
        instance_count=int(instance_counts[-1]) if instance_counts else None,
        worst_slack_ns=worst_slack_ns,
        reg2reg_slack_ns=reg2reg_slack_ns,
        # The Fmax is the first (worst) path's, which the clocks marker describes.
        reg2reg_fmax_mhz=_reg2reg_fmax(log, reg2reg[0]) if reg2reg else None,
        per_clock=parse_perclock(log),
        unconstrained=parse_unconstrained_timing(log),
        worst_paths=_worst_paths(log, reg2reg_slack_ns, worst_slack_ns),
    )
