"""Trace latch cells and loop alerts in Vivado's synthesized netlist to modules (ADR 0109).

:func:`enable_structural_trace` patches the generated project Tcl: a
synthesis-only XDC keeps the hierarchy of every instance of each waived module,
and a ``synth_design`` post hook queries the netlist. The hook writes
:data:`FINDINGS_FILE` into the synthesis run folder, one tab-separated line per
latch cell and per cell of each combinational-loop or multiple-driver DRC
violation, plus the parent and module of each hierarchical cell.
:func:`parse_structural_findings` turns that text
into :class:`~booley.flows.synth_waivers.StructuralFinding` values.

The file names no DRC check and no utilization row, so the report parser's
latch, loop and multi-driven counts read the same text as without the trace.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from pathlib import Path

from booley.flows import synth_waivers

TRACE_HOOK = "booley_structural_trace.tcl"
WAIVER_XDC = "booley_synth_waivers.xdc"
FINDINGS_FILE = "booley_structural_findings.txt"

TOP_COMB_LOOP_NOTE = (
    "Vivado may have flattened an unwaived leaf module into the top module.\n"
    "Put an intentional loop in a dedicated leaf wrapper module and name it in "
    "[[synth_waivers]] (or check booley flow synth for unflattened attribution)."
)

_MARKER = "# Booley: Synth Waiver structural trace."
_LINE_TAG = "BOOLEY_STRUCTURAL"
_MODULE_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_$]*")

# Runs in the synthesis run folder after synth_design. Hierarchical cells are
# looked up by exact name from one table, so a bracketed generate-block name is
# never read as a get_cells pattern.
_HOOK_TCL = """\
# Booley: Synth Waiver structural trace, run after synth_design (ADR 0109).
set booley_top [get_property TOP [current_design]]
array set booley_module {}
array set booley_parent {}
foreach booley_cell [get_cells -quiet -hierarchical -filter {IS_PRIMITIVE == 0}] {
    set booley_name [get_property ORIG_REF_NAME $booley_cell]
    if {$booley_name eq ""} {
        set booley_name [get_property REF_NAME $booley_cell]
    }
    set booley_module([get_property NAME $booley_cell]) $booley_name
    set booley_parent([get_property NAME $booley_cell]) [get_property PARENT $booley_cell]
}
proc booley_owner {cell} {
    global booley_top booley_module
    set parent [get_property PARENT $cell]
    if {$parent eq ""} {
        return [list "" $booley_top]
    }
    if {[info exists booley_module($parent)]} {
        return [list $parent $booley_module($parent)]
    }
    return [list $parent ""]
}
set booley_out [open booley_structural_findings.txt w]
puts $booley_out [join [list BOOLEY_STRUCTURAL scope "" "" $booley_top] "\\t"]
foreach booley_name [lsort [array names booley_module]] {
    set booley_row [list BOOLEY_STRUCTURAL scope $booley_name $booley_parent($booley_name)]
    puts $booley_out [join [concat $booley_row [list $booley_module($booley_name)]] "\\t"]
}
foreach booley_cell [get_cells -quiet -hierarchical -filter {PRIMITIVE_SUBGROUP == LATCH}] {
    set booley_row [list BOOLEY_STRUCTURAL latch [get_property NAME $booley_cell]]
    puts $booley_out [join [concat $booley_row [booley_owner $booley_cell]] "\\t"]
}
# A check a user constraint disabled still runs here, then is disabled again.
set booley_disabled {}
foreach booley_check [get_drc_checks {LUTLP-1 LUTLP-2 MDRV-1}] {
    if {![get_property IS_ENABLED $booley_check]} {
        lappend booley_disabled $booley_check
        set_property IS_ENABLED true $booley_check
    }
}
report_drc -quiet -checks {LUTLP-1 LUTLP-2 MDRV-1} -name booley_structural
foreach booley_check $booley_disabled {
    set_property IS_ENABLED false $booley_check
}
set booley_number 0
foreach booley_violation [get_drc_violations -quiet -name booley_structural] {
    incr booley_number
    set booley_kind loop
    if {[get_property CHECK $booley_violation] eq "MDRV-1"} {
        set booley_kind multi_driven
    }
    set booley_cells [get_cells -quiet -of_objects $booley_violation]
    if {[llength $booley_cells] == 0} {
        puts $booley_out [join [list BOOLEY_STRUCTURAL $booley_kind $booley_number "" "" ""] "\\t"]
    }
    foreach booley_cell $booley_cells {
        set booley_row [list BOOLEY_STRUCTURAL $booley_kind $booley_number]
        lappend booley_row [get_property NAME $booley_cell]
        puts $booley_out [join [concat $booley_row [booley_owner $booley_cell]] "\\t"]
    }
}
close $booley_out
"""


def _beside_script(file_name: str) -> str:
    """A Tcl expression for *file_name* next to the project Tcl, resolved when Vivado runs."""
    return f"[file normalize [file join [file dirname [info script]] {file_name}]]"


def _keep_hierarchy_xdc(modules: Sequence[str]) -> str:
    """One ``KEEP_HIERARCHY`` line per module, matching every instance of its definition.

    ``-quiet`` keeps a waiver whose module this Target lacks from raising a
    critical warning: such a waiver is unused, not wrong (ADR 0109).
    """
    lines = [
        "# Booley: keep the hierarchy of each module named in [[synth_waivers]].",
        *(
            "set_property -quiet KEEP_HIERARCHY TRUE [get_cells -hierarchical -quiet -filter "
            f"{{ORIG_REF_NAME == {module} || REF_NAME == {module}}}]"
            for module in modules
        ),
    ]
    return "\n".join(lines) + "\n"


def enable_structural_trace(work_root: Path, name: str, modules: Sequence[str]) -> None:
    """Keep *modules*' hierarchy in synthesis and query the netlist after it.

    Writes the hook and, when *modules* is not empty, the synthesis-only XDC
    beside ``<name>.tcl``, then appends their project lines to that Tcl, which
    Edalize regenerates on every configure. A strategy assignment resets step
    properties, so callers apply the profile first.
    """
    unique = sorted(set(modules))
    invalid = [module for module in unique if not _MODULE_NAME.fullmatch(module)]
    if invalid:
        raise ValueError(
            "fpga: Vivado cannot keep the hierarchy of Synth Waiver module(s) that are "
            f"not plain identifiers: {', '.join(repr(module) for module in invalid)}"
        )
    project_tcl = work_root / f"{name}.tcl"
    if not project_tcl.is_file():
        raise FileNotFoundError(
            "fpga: cannot add the Synth Waiver netlist query — "
            f"generated project tcl not found: {project_tcl}"
        )
    content = project_tcl.read_text(encoding="utf-8")
    (work_root / TRACE_HOOK).write_bytes(_HOOK_TCL.encode())
    lines = ["", _MARKER]
    xdc = work_root / WAIVER_XDC
    if unique:
        xdc.write_bytes(_keep_hierarchy_xdc(unique).encode())
        lines += [
            f"set booley_waiver_xdc {_beside_script(WAIVER_XDC)}",
            "add_files -fileset constrs_1 -norecurse $booley_waiver_xdc",
            "set_property USED_IN_IMPLEMENTATION false [get_files $booley_waiver_xdc]",
        ]
    else:
        xdc.unlink(missing_ok=True)
    lines.append(
        f"set_property STEPS.SYNTH_DESIGN.TCL.POST {_beside_script(TRACE_HOOK)} [get_runs synth_1]"
    )
    project_tcl.write_text(content + "\n".join(lines) + "\n", encoding="utf-8")


def _owner(cells: Sequence[tuple[str, str]]) -> tuple[str | None, str | None]:
    """The ``(module, instance)`` all *cells* share, or ``(None, None)`` when they differ."""
    owners = set(cells)
    if len(owners) != 1:
        return None, None
    ((instance, module),) = owners
    return module or None, instance


def _common_owner(
    owners: Sequence[tuple[str, str]], scopes: dict[str, tuple[str, str]]
) -> tuple[str | None, str | None]:
    """The ``(module, instance)`` of the deepest instance holding every cell of *owners*.

    ``(None, None)`` when an owner has no module or no chain of parents up to the top.
    """
    chains: list[list[str]] = []
    for instance, module in owners:
        chain = [instance]
        for _ in range(len(scopes)):
            if chain[-1] == "" or chain[-1] not in scopes:
                break
            chain.append(scopes[chain[-1]][0])
        if not module or chain[-1] != "" or "" not in scopes:
            return None, None
        chains.append(chain)
    common = next(name for name in chains[0] if all(name in chain for chain in chains))
    module = scopes[common][1]
    return module or None, common if module else None


def parse_structural_findings(text: str) -> tuple[synth_waivers.StructuralFinding, ...]:
    """Read the hook's lines: one finding per latch cell and per DRC violation.

    A violation whose cells sit in several instances carries the deepest instance
    holding them all and its module, and lists its owners in ``instances``. One
    whose cells sit in none the hook could name, or in an owner without a module
    or parent chain, carries no module and no instance. Lines without the tag
    are ignored.
    """
    scopes: dict[str, tuple[str, str]] = {}
    latches: list[synth_waivers.StructuralFinding] = []
    violations: dict[tuple[str, str], list[tuple[str, str]]] = {}
    for line in text.splitlines():
        fields = line.split("\t")
        if fields[0] != _LINE_TAG:
            continue
        if fields[1:2] == ["latch"] and len(fields) == 5:
            _, _, _cell, instance, module = fields
            latches.append(
                synth_waivers.StructuralFinding(
                    synth_waivers.StructuralFindingKind.LATCH, module or None, instance
                )
            )
        elif fields[1:2] == ["scope"] and len(fields) == 5:
            _, _, instance, parent, module = fields
            scopes[instance] = (parent, module)
        elif fields[1:2] in (["loop"], ["multi_driven"]) and len(fields) == 6:
            _, kind, number, cell, instance, module = fields
            owners = violations.setdefault((kind, number), [])
            if cell:
                owners.append((instance, module))
        else:
            raise ValueError(f"fpga: unreadable Synth Waiver netlist query line: {line!r}")
    findings = list(latches)
    for (kind, _number), cells in violations.items():
        owners = sorted(set(cells))
        spans = kind == "loop" and len(owners) > 1
        module, instance = _common_owner(owners, scopes) if spans else _owner(cells)
        instances = tuple((name, owner or None) for name, owner in owners) if spans else ()
        finding_kind = (
            synth_waivers.StructuralFindingKind.COMB_LOOP
            if kind == "loop"
            else synth_waivers.StructuralFindingKind.MULTI_DRIVEN
        )
        findings.append(
            synth_waivers.StructuralFinding(finding_kind, module, instance, instances=instances)
        )
    return tuple(findings)
