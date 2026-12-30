"""Synthesis coordinator — sv2v/Yosys script generation and timing config.

This module builds the sv2v + Yosys synthesis scripts and owns the shared
configuration used by the OpenROAD physical path. The remaining concerns were
split into sibling leaf modules:

* :mod:`booley.flows.synth.backends.yosys.paths` — project-context path constants
* :mod:`booley.flows.synth.backends.yosys.discovery`  — EDA tool + liberty discovery
* :mod:`booley.flows.synth.backends.yosys.parsing`      — config-param + area result parsing

Their public names are re-exported below so existing importers of ``syn_core``
keep working unchanged.
"""

from __future__ import annotations

import re
import sys
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from booley.core.boundary import BoundaryError, is_str_list, require_finite_number, require_opt_str
from booley.flows.synth.backends.yosys.discovery import (
    DEFAULT_LIB_DIR,
    DEFAULT_LIBERTY,
    abc_dont_use_cells,
    resolve_liberty,
)
from booley.flows.synth.backends.yosys.parsing import NAND2_AREA_UM2, area_to_kge
from booley.flows.synth.backends.yosys.structure import (
    LATCH_CELLS_SECTION,
    LATCH_SIGNALS_SECTION,
    LOOPS_SECTION,
    SCOPES_SECTION,
    TRISTATE_PORTS_SECTION,
    structure_report_name,
)
from booley.flows.synth.backends.yosys.tristate import (
    TRISTATE_MERGE,
    TRISTATE_RESOLVE,
    TristateBuffer,
    tristate_mapping_commands,
)
from booley.flows.synth.mode import SYNTH_MODE_CHOICES, SynthMode
from booley.flows.synth.timing import (
    DEFAULT_STA_UTILIZATION_PCT,
    DEFAULT_TIMING_REPORT_PATHS,
    OpenRoadPpaSettings,
    StaTimingConfig,
    detect_clock_port,
)
from booley.flows.target_parameters import (
    ParameterValue,
    packed_string_constant,
    sv_byte_string_literal,
)
from booley.runtime import shared_infra
from booley.targets.parameter_integrity import enabled_define_names

if TYPE_CHECKING:
    # Type-only: pipeline imports this module at runtime, so a runtime import
    # here would be circular.
    from booley.flows.synth.backends.pipeline import SynthSpec

# Public surface of this facade (defined here + re-exported above). Listing the
# re-exports keeps them from tripping the unused-import (F401) linter while
# documenting the module's stable API.
__all__ = [
    "CHFORMAL_REMOVE",
    "DEFAULT_FRONTEND",
    "DEFAULT_LIBERTY",
    "DEFAULT_LIB_DIR",
    "DEFAULT_STA_UTILIZATION_PCT",
    "FORMAL_CELL_TYPES",
    "FRONTEND_CHOICES",
    "NAND2_AREA_UM2",
    "SV2V_OUTPUT_NAME",
    "SYNTH_MODE_CHOICES",
    "StaTimingConfig",
    "adds_slang_keep_hierarchy",
    "area_to_kge",
    "build_structure_script",
    "build_yosys_script",
    "detect_clock_port",
    "effective_params_filename",
    "enabled_define_names",
    "parse_abc_mapped_delay_ps",
    "parse_effective_parameters",
    "resolve_frontend",
    "resolve_liberty",
    "resolve_slang_options",
    "scan_synth_logs",
    "sv2v_argv",
    "synth_timing_config",
]


_ABC_MAPPED_DELAY_RE = re.compile(
    r"^ABC:\s+netlist\b.*?\bdelay\s*=\s*([0-9]+(?:\.[0-9]+)?)\b.*?\blev\s*=", re.MULTILINE
)


def parse_abc_mapped_delay_ps(output: str) -> float | None:
    """Return the slowest positive delay from a final liberty-mapped ABC log."""
    delays_ps = [float(value) for value in _ABC_MAPPED_DELAY_RE.findall(output)]
    positive_delays_ps = [delay for delay in delays_ps if delay > 0]
    return max(positive_delays_ps) if positive_delays_ps else None


# ============================================================================
# sv2v / Yosys script generation + execution
# ============================================================================


# The one name every consumer of the transpile agrees on. The sv2v stage
# command writes it, the synth Yosys script reads it, and the provenance
# helper greps Yosys errors for it — a second spelling would silently break the
# last of those.
SV2V_OUTPUT_NAME = "sv2v_converted.v"

# Tiny RTLIL module-header artifact written immediately after RTL frontend
# processing. It records the effective top-level parameter values without
# serializing the (potentially very large) frontend netlist.
EFFECTIVE_PARAMS_PREFIX = "effective_params_"


def effective_params_filename(design_name: str) -> str:
    """Artifact name holding *design_name*'s effective parameter header."""
    return f"{EFFECTIVE_PARAMS_PREFIX}{design_name}.il"


_EFFECTIVE_PARAM_RE = re.compile(r"(?m)^\s*parameter \\([A-Za-z_$][\w$]*)\s*(.*?)\s*$")


def parse_effective_parameters(text: str) -> dict[str, str]:
    """Parse parameter values from a Yosys ``dump -n`` module header."""
    return dict(_EFFECTIVE_PARAM_RE.findall(text))


def _parameter_guard_commands(design_name: str, work_dir: Path, defines: list[str]) -> str:
    """Emit the effective-param artifact and fail on enabled-but-zero collisions."""
    artifact = _quote_yosys_path(work_dir / effective_params_filename(design_name))
    commands: list[str] = []
    for name in enabled_define_names(defines):
        escaped = re.escape(name)
        # Anchor the complete RTLIL value. Without the line boundary, a
        # non-zero padded vector such as 4'0001 matched the 4'000 prefix.
        pattern = rf"parameter \\{escaped} (0|[0-9]+'s?0+)[[:space:]]*$"
        commands.extend((f'logger -warn "{pattern}"', f'logger -werror "{pattern}"'))
    commands.append(f"tee -o {artifact} dump -n {design_name}")
    return "; ".join(commands)


def sv2v_argv(
    source_files: list[Path],
    inc_dirs: list[Path],
    defines: list[str],
    output: Path | str,
    *,
    sv2v: Path | str = "sv2v",
) -> list[str]:
    """The sv2v transpile command line: SystemVerilog in, one Verilog file out.

    The single source of truth for the transpile invocation, used by the
    sv2v stage command (``syn_make.stage_commands``).

    Parameter overrides are deliberately absent: sv2v preserves parameter
    declarations, and the overrides are applied on the Yosys side
    (``chparam``), so passing them here would double-apply them.
    """

    def boundary_path(value: Path | str) -> str:
        """Render a path for the Linux Sandbox command boundary."""
        return str(value).replace("\\", "/")

    argv = [boundary_path(sv2v)]
    argv += [f"-I{boundary_path(inc)}" for inc in inc_dirs]
    argv += [f"-D{d}" for d in defines]
    argv += [boundary_path(f) for f in source_files]
    argv += ["-w", boundary_path(output)]
    return argv


def _quote_yosys_path(path) -> str:
    """Quote a path for Yosys script (handles spaces in Windows paths)."""
    s = str(path).replace("\\", "/")
    return f'"{s}"' if " " in s else s


FRONTEND_CHOICES = ("sv2v", "slang", "verilog")

_SLANG_KEEP_HIERARCHY = "--keep-hierarchy"
# read_slang accepts a long option with one dash too.
_SLANG_KEEPS_HIERARCHY = frozenset({_SLANG_KEEP_HIERARCHY, "-keep-hierarchy"})
_SLANG_HIERARCHY_OPTIONS = _SLANG_KEEPS_HIERARCHY | {
    "--best-effort-hierarchy",
    "-best-effort-hierarchy",
}
_SLANG_NO_PROC = frozenset({"--no-proc", "-no-proc"})

# What an unset Target ``flow_options.frontend`` resolves to. Named rather
# than repeated as a literal default across the synthesis entry points.
DEFAULT_FRONTEND = "sv2v"

# Yosys formal/verification cell types. These carry no gates and no liberty
# area, so anything downstream of RTL frontend processing chokes on them: ``stat`` prints
# "Area for cell type $check is unknown!" (and scores the design short), ABC has
# nothing to map, and ``write_verilog`` emits a non-structural instance that
# can abort OpenROAD's netlist parse ("syntax error") — leaving a synthesis run that
# exits 0 with silently corrupted area and *no* timing (ravenoc F-30).
FORMAL_CELL_TYPES = frozenset({"$check", "$assert", "$assume", "$cover", "$live", "$fair"})

# The pass that deletes them. slang-only on purpose: sv2v strips SVA during the
# transpile, and plain ``read_verilog`` (no ``-formal``) never creates a formal
# cell, so the sv2v script — and every golden area number taken through it —
# stays byte-identical. yosys-slang instead *lowers* SVA into ``$check`` cells,
# which is right for a formal flow and wrong for gate-level synthesis.
CHFORMAL_REMOVE = "chformal -remove"


def resolve_frontend(
    recipe: dict, *, override: str | None = None, field: str = "Target flow_options.frontend"
) -> str | None:
    """The RTL frontend for the Yosys flows: *override* else the Target recipe.

    *recipe* is the selected Target's ``flow_options`` — user-authored, so a
    wrong value is rejected loudly here rather than failing inside the sandbox.
    ``None`` means "neither source picked one", which callers translate to
    their own default (``sv2v``).
    """
    frontend = override or require_opt_str(recipe, "frontend", field=field)
    if frontend is not None and frontend not in FRONTEND_CHOICES:
        raise BoundaryError(
            f"{field} must be one of {', '.join(FRONTEND_CHOICES)}; got {frontend!r}"
        )
    return frontend


def resolve_slang_options(
    recipe: dict, *, field: str = "Target flow_options.slang_options"
) -> list[str]:
    """Extra raw ``read_slang`` tokens from a Target recipe.

    Empty when the knob is absent. A present-but-wrong value (a bare string, an
    empty list) is a loud config error: silently ignoring it would drop the one
    option — ``--single-unit`` — a repo may be unbuildable without.
    """
    slang_options = recipe.get("slang_options")
    if slang_options is None:
        return []
    if not is_str_list(slang_options) or not slang_options:
        raise BoundaryError(f"{field} must be a non-empty list of strings, got {slang_options!r}")
    return list(slang_options)


def _string_parameter(value: str | ParameterValue, encode: Callable[[str], str]) -> str:
    """Encode a declared string for one receiver; other values pass through unchanged."""
    return (
        encode(value.value)
        if isinstance(value, ParameterValue) and value.is_string
        else str(value)
    )


def adds_slang_keep_hierarchy(spec: SynthSpec) -> bool:
    """Whether Booley adds ``--keep-hierarchy`` to *spec*'s ``read_slang``.

    yosys-slang flattens while it reads, so ``synth`` without ``-flatten``
    alone keeps no hierarchy. A hierarchy option already in the Target's
    ``slang_options`` wins: read_slang rejects a repeated option.
    """
    return not spec.flatten and _slang_hierarchy_unset(spec)


def _slang_hierarchy_unset(spec: SynthSpec) -> bool:
    """Whether *spec* reads with slang and its Target sets no hierarchy option."""
    return spec.frontend == "slang" and not _slang_hierarchy_options(spec)


def _slang_hierarchy_options(spec: SynthSpec) -> list[str]:
    """The hierarchy options among the Target's ``slang_options``, values included."""
    return [o for o in spec.slang_options if o.split("=", 1)[0] in _SLANG_HIERARCHY_OPTIONS]


def structure_traces_instances(spec: SynthSpec) -> bool:
    """Whether ``structure.ys``'s flattened copy names each cell's instance.

    slang keeps instances only under a bare ``--keep-hierarchy``, Booley's or the
    Target's; any other hierarchy option lets it flatten cells without a prefix.
    """
    return spec.frontend != "slang" or all(
        option in _SLANG_KEEPS_HIERARCHY for option in _slang_hierarchy_options(spec)
    )


def _slang_read_command(
    source_files: list[Path],
    design_name: str,
    inc_dirs: list[Path],
    defines: list[str],
    params: dict[str, str | ParameterValue] | None,
    slang_options: list[str] | None = None,
    *,
    keep_hierarchy: bool = False,
    keep_dead_logic: bool = False,
) -> str:
    """Build the ``read_slang`` command that reads and lowers SystemVerilog.

    Yosys 0.67's native slang frontend (povik/sv-elab + MikePopoloski/slang)
    reads SystemVerilog directly, so the sv2v transpile step is skipped: the
    raw source files are handed to ``read_slang`` along with the include search
    paths (``-I``), preprocessor defines (``-D``), and — replacing the Yosys
    ``chparam`` pass the sv2v path uses — top-level parameter overrides applied
    at read time (``-G NAME=VALUE``). ``--top`` names the synthesis top.

    *slang_options* are extra raw ``read_slang`` tokens appended verbatim after
    the generated options (Target ``flow_options.slang_options``). The
    motivating case is ``--single-unit``: slang compiles each file as its own
    compilation unit by default, which breaks the common "defines header
    included once, macros leak across the filelist" convention that sv2v,
    Verilator, and event-driven simulators all honor.

    *keep_hierarchy* adds ``--keep-hierarchy``; see
    :func:`adds_slang_keep_hierarchy`. *keep_dead_logic* adds ``--no-proc``
    unless the Target passes it, so ``proc -noopt`` lowers the processes.
    """
    q = _quote_yosys_path
    opts = [f"--top {design_name}"]
    opts += [f"-I {q(d)}" for d in inc_dirs]
    opts += [f"-D {d}" for d in defines]
    if params:
        opts += [
            f"-G {name}={_string_parameter(value, sv_byte_string_literal)}"
            for name, value in params.items()
        ]
    if keep_hierarchy:
        opts.append(_SLANG_KEEP_HIERARCHY)
    if keep_dead_logic and not _SLANG_NO_PROC.intersection(slang_options or []):
        opts.append("--no-proc")
    opts += slang_options or []
    files_str = " ".join(q(f) for f in source_files)
    return f"read_slang {' '.join(opts)} {files_str}"


def _rtl_frontend_commands(
    source_files: list[Path],
    design_name: str,
    *,
    frontend: str,
    inc_dirs: list[Path],
    defines: list[str],
    params: dict[str, str | ParameterValue] | None,
    slang_options: list[str] | None,
    keep_hierarchy: bool,
    keep_dead_logic: bool = False,
) -> str:
    """Read RTL and prepare the selected top for synthesis tech-mapping.

    This is the synthesis RTL frontend: source ingestion, hierarchy selection,
    process lowering, and formal-cell cleanup. Keeping it as one helper makes
    every frontend's path converge before the technology-mapping stages.

    ``sv2v`` reads the single transpiled Verilog file with ``read_verilog`` +
    ``chparam``; ``verilog`` reads the raw Verilog sources the same way, with
    ``inc_dirs`` (its defines arrive as a header among *source_files*, since a
    script splits a ``-D`` value at spaces); ``slang`` hands the raw SystemVerilog (plus
    ``inc_dirs`` / ``defines`` / ``slang_options``) to ``read_slang``.
    *keep_dead_logic* lowers processes without optimizing, so a loop gated by a
    constant stays.
    """
    q = _quote_yosys_path
    proc = "proc -noopt" if keep_dead_logic else "proc"
    if frontend == "slang":
        read_src = _slang_read_command(
            source_files,
            design_name,
            inc_dirs,
            defines,
            params,
            slang_options,
            keep_hierarchy=keep_hierarchy,
            keep_dead_logic=keep_dead_logic,
        )
        # read_slang already applied the parameter overrides; hierarchy
        # just re-roots/-checks the design and proc lowers any remaining always
        # blocks. These are near no-ops on slang's word-level netlist but stay
        # harmless. ``chformal -remove`` runs right after ``proc`` (which lowers
        # the last procedural assertions into cells) and before ``opt``/
        # ``techmap`` — see FORMAL_CELL_TYPES for why it is slang-only.
        hls = f"hierarchy -check -top {design_name}; {proc}; {CHFORMAL_REMOVE}"
    else:
        # sv2v already expanded the includes; neither path takes ``-D`` (see above).
        options = [f"-I {q(d)}" for d in inc_dirs] if frontend == "verilog" else []
        read_src = " ".join(["read_verilog", *options, *(q(f) for f in source_files)])
        chparam_cmd = ""
        if params:
            set_args = " ".join(
                f"-set {name} {_string_parameter(value, packed_string_constant)}"
                for name, value in params.items()
            )
            chparam_cmd = f"chparam {set_args} {design_name}; "
        hls = f"{chparam_cmd}hierarchy -libdir ./ -check -top {design_name}; {proc}"
    return f"{read_src}; {hls}"


def _yosys_synth_commands(spec: SynthSpec, out_dir: str) -> tuple[str, str]:
    """Build coarse/fine synthesis and pre-mapping structural check commands.

    ``synth`` runs its own ``opt``/``memory``/``fsm``/``techmap`` internally,
    so nothing is hand-run around it — including the ``opt`` the slang path
    used to need to stop read_slang's async-reset ``$_DFF_*`` primitives
    reaching dfflibmap unmapped (which scored ZERO area, the undercount
    scan_synth_logs hard-fails on).

    No pre-mapping netlist is written here. Yosys's Verilog backend is not
    read-only: an intermediate ``write_verilog`` between techmap and
    dfflibmap perturbed the design enough to add 5.95 kGE, and nothing
    consumed the file it produced.

    The pre-mapping structural check runs on the generic netlist after
    ``synth`` and before mapping. This pass is the main source of the
    combinational-loop count (the larger of it and the final check wins): it
    sees generic cells after ``synth``'s optimization, whereas the final check
    only sees black-box library cells and cannot trace a loop through them.
    ``check`` is read-only, so area and stat are unchanged.
    """
    design_name = spec.design_name
    synth = f"synth -top {design_name}"
    if not spec.generic_abc_before_mapping:
        synth += " -noabc"
    if spec.flatten:
        synth += " -flatten"
    premap_check_out = _quote_yosys_path(out_dir + "/premap_check_" + design_name + ".txt")
    premap_check = f"tee -q -o {premap_check_out} check"
    return synth, premap_check


def _yosys_final_check_commands(lib_path: str, out_dir: str, design_name: str) -> str:
    """Build the post-mapping structural check with tagged library black boxes.

    Mapping consumes liberty data but does not load cell port directions into
    the design, so import tagged library modules around the check. Reject the
    reserved attribute up front and preserve a colliding existing module via
    -nooverwrite; deleting only tagged imports keeps library black boxes out
    of netlists and stats without reloading or perturbing the mapped design.
    ``synth`` runs CHECK internally more than once, so its log can contain
    repeated loop/driver warnings. Keeping this pass quiet and in its own
    artifact gives result interpretation an exact final count without
    duplicating it in yosys.log. The final check supplies multi-driven nets
    and completeness after mapping; loops through mapped black-box cells are
    invisible to it, so the pre-mapping check supplies the loop count. A
    warning only ``synth``'s own checks report stays actionable: removed is
    not reviewed.
    """
    check_out = _quote_yosys_path(out_dir + "/check_" + design_name + ".txt")
    return (
        "select -assert-none =A:booley_check_library=1; "
        "read_liberty -lib -nooverwrite -setattr booley_check_library "
        f"{lib_path}; "
        f"tee -q -o {check_out} check; "
        "delete =A:booley_check_library=1"
    )


def _yosys_output_commands(lib_path: str, out_dir: str, design_name: str) -> str:
    """Build final netlist and statistics commands.

    The sta_* netlist keeps OpenROAD on a plain structural dialect while the
    regular netlist preserves the historical artifact name.
    """
    q = _quote_yosys_path
    synth_out = q(out_dir + "/synth_" + design_name + ".v")
    sta_out = q(out_dir + "/sta_" + design_name + ".v")
    stat_out = q(out_dir + "/stat_" + design_name + ".txt")
    return (
        f"write_verilog {synth_out}; "
        "setundef -zero; splitnets; clean; "
        f"write_verilog -noattr -noexpr -nohex -nodec {sta_out}; "
        f"tee -o {stat_out} stat -liberty {lib_path}"
    )


def build_yosys_script(
    spec: SynthSpec,
    *,
    sources: list[Path],
    inc_dirs: list[Path],
    work_dir: Path,
    tristate_buffer: TristateBuffer | None,
) -> str:
    """Build the Yosys synthesis command script string for *spec*.

    The caller supplies only what it computes: *sources* and *inc_dirs* as the
    script should name them (build-dir-relative, or the sv2v output) and
    *work_dir*, the directory netlist and stat paths are rooted in. Every recipe
    knob comes from *spec*.

    ``spec.frontend`` selects how the RTL enters Yosys — see
    :func:`_rtl_frontend_commands`, which builds the shared read-design prefix.
    The tech-mapping tail (dfflibmap → tristate map → ABC → stat) added here is
    identical for every frontend. *tristate_buffer* is the liberty's tristate
    buffer (:func:`~booley.flows.synth.backends.yosys.tristate.write_tristate_map`);
    with ``None``, a tristate that still drives a port stops the run.

    The middle is Yosys's own ``synth`` pass. It used to be a hand-rolled
    ``opt; check -noinit; memory; fsm; techmap``, which skipped the
    optimisations ``synth`` curates (``wreduce``/``peepopt``/``alumacc``/
    ``share``/``opt -full``/``memory_map``) and cost ~14.5 % area — 273.0 kGE
    against 239.9 kGE on this project's 67k-cell top, measured both ways with
    the same frontend and liberty. ``synth`` also prunes unused and constant
    registers (9500 → 9021 flops on that design): ordinary dead-register
    removal, but not formally proven equivalent. By default it runs with
    ``-noabc`` so there is exactly one, explicitly controlled ABC technology
    mapping pass below. ``generic_abc_before_mapping`` is an expert escape
    hatch that restores the generic pre-mapping ABC pass.
    """
    design_name = spec.design_name
    liberty = spec.liberty
    defines = list(spec.defines)
    lib_path = _quote_yosys_path(liberty)
    out_dir = str(work_dir).replace("\\", "/")

    hls = _rtl_frontend_commands(
        sources,
        design_name,
        frontend=spec.frontend,
        inc_dirs=inc_dirs,
        defines=defines,
        params=spec.params,
        slang_options=list(spec.slang_options),
        keep_hierarchy=adds_slang_keep_hierarchy(spec),
    )
    parameter_guard = _parameter_guard_commands(design_name, work_dir, defines)
    synth, premap_check = _yosys_synth_commands(spec, out_dir)
    # Tristates are merged before ``synth`` (after an explicit flatten, so
    # drivers in different instances share a net) and resolved after it.
    merge = "; ".join((["flatten"] if spec.flatten else []) + list(TRISTATE_MERGE))
    resolve = "; ".join(TRISTATE_RESOLVE)
    tristate_map = tristate_mapping_commands(
        tristate_buffer, design_name, work_dir, _quote_yosys_path
    )
    dfflibmap = f"dfflibmap -liberty {lib_path}"
    abc = _build_abc_command(
        lib_path,
        out_dir,
        design_name,
        spec.abc_recipe,
        dont_use=abc_dont_use_cells(liberty),
        abc_script=spec.abc_script,
        abc_delay_ps=spec.abc_delay_ps,
    )
    final_check = _yosys_final_check_commands(lib_path, out_dir, design_name)
    wout = _yosys_output_commands(lib_path, out_dir, design_name)

    return (
        f"{hls}; {parameter_guard}; {merge}; {synth}; {resolve}; {premap_check}; "
        f"{dfflibmap}; {tristate_map}; {abc}; {final_check}; {wout}"
    )


# Every latch cell Yosys can hold before and after ``proc``.
_LATCH_CELLS = "t:$dlatch t:$adlatch %u t:$dlatchsr %u t:$_DLATCH_* %u t:$_DLATCHSR_* %u"


def build_structure_script(spec: SynthSpec, *, sources: list[Path], inc_dirs: list[Path]) -> str:
    """Build the Yosys script that lists latches and runs ``check`` per module and flattened.

    It reads the RTL as :func:`build_yosys_script` does, but lowers processes
    without optimizing, and stops before ``synth`` optimizes anything away.
    Tristates merge per module, so it lists the tristate-driven ports a
    flattened run merges into a bus. The per-module ``check`` finds latches and
    multi-driven nets; a flattened copy, whatever ``spec.flatten`` says, lists
    each instance's module and finds combinational loops through any instance.
    """
    hls = _rtl_frontend_commands(
        sources,
        spec.design_name,
        frontend=spec.frontend,
        inc_dirs=inc_dirs,
        defines=list(spec.defines),
        params=spec.params,
        slang_options=list(spec.slang_options),
        keep_hierarchy=_slang_hierarchy_unset(spec),
        keep_dead_logic=True,
    )
    report = _quote_yosys_path(structure_report_name(spec.design_name))
    listings = (
        f"tee -q -o {report} log {LATCH_CELLS_SECTION}",
        f"tee -q -a {report} select -list {_LATCH_CELLS}",
        f"tee -q -a {report} log {LATCH_SIGNALS_SECTION}",
        f"tee -q -a {report} select -list {_LATCH_CELLS} %co {_LATCH_CELLS} %d",
        f"tee -q -a {report} log {TRISTATE_PORTS_SECTION}",
        f"tee -q -a {report} select -list t:$tribuf %co o:* %i",
        f"tee -q -a {report} check",
    )
    flattened = (
        "setattr -mod -unset keep_hierarchy",
        "setattr -unset keep_hierarchy",
        "flatten",
        f"tee -q -a {report} log {SCOPES_SECTION}",
        f"tee -q -a {report} printattrs t:$scopeinfo",
        f"tee -q -a {report} log {LOOPS_SECTION}",
        f"tee -q -a {report} check",
    )
    return "; ".join((hls, *TRISTATE_MERGE, *listings, *flattened))


def _build_abc_command(
    lib_path: str,
    out_dir: str,
    design_name: str,
    abc_recipe: str | None,
    *,
    dont_use: tuple[str, ...] = (),
    abc_script: str | None = None,
    abc_delay_ps: int | None = None,
) -> str:
    """Build the ABC technology mapping command string.

    A delay target reaches the mapping step of every built-in recipe. A custom
    ``abc_script`` stays verbatim and uses the target only where it contains ``{D}``.
    """
    q = _quote_yosys_path
    abc_log = q(out_dir + "/log_abc_" + design_name + ".txt")
    abc_base = f"tee -o {abc_log} abc -liberty {lib_path}"
    for cell in dont_use:
        abc_base += f" -dont_use {cell}"
    if abc_delay_ps is not None:
        abc_base += f" -D {abc_delay_ps}"
    pstats = ";print_stats"
    # Yosys does not inject -D into a user ``-script``; it only substitutes the
    # literal ``{D}`` placeholder with ``-D <ps>``. The comma is ABC's argument
    # separator inside a ``+`` script. Without a target the bare ``map`` is kept
    # so the generated command stays unchanged.
    map_step = "map,{D}" if abc_delay_ps is not None else "map"
    if abc_script is not None:
        abc = f"{abc_base} -script {abc_script}"
    elif abc_recipe == "fast":
        abc = f"{abc_base} -script +strash;balance;rewrite;rewrite,-z;refactor;{map_step}{pstats}"
    elif abc_recipe == "balanced":
        abc = f"{abc_base} -script +strash;ifraig;balance;rewrite;rewrite,-z;balance;refactor;balance;rewrite;{map_step}{pstats}"
    else:
        abc = abc_base
    return abc + "; opt"


# Yosys/ABC/sv2v error markers that can appear in a log even when the EDA tool
# exits 0 (e.g. ABC fallback recipes that silently partial-fail). Keep this list
# conservative -- a false positive fails otherwise-valid synthesis. The marker
# must be the diagnostic's own prefix: at column 0, or right after a
# ``file:line[:col]:`` location (the path may contain spaces). A bare substring
# test also hit warnings that merely mention "Unsupported" and source text that
# a frontend echoes into the log.
_SYNTH_ERROR_RE = re.compile(
    r"(?:[^:\n]+?:\d+(?::\d+)?:[ \t]*)?"
    r"(?:ERROR:|ABC: Error|Error: ABC|Unsupported|Syntax error)"
)

# slang's caret / range-underline line under an echoed source line.
_CARET_LINE_RE = re.compile(r"[ \t~^]*\^[ \t~^]*")

# Yosys `stat` emits "   Area for cell type <type> is unknown!" (a plain log(),
# so it reaches yosys.log via the `tee -o`) for any cell with no liberty area.
# For an unmapped LOGIC primitive (e.g. an async-reset $_DFF_PN0_ the dfflibmap
# couldn't place) or a liberty gap this is a real corruption: `stat` scores the
# cell as ZERO area and still exits 0, so the flow would report a PASS with a
# silently-undercounted (often ~2x too small) area. Treat it as a hard failure.
_UNKNOWN_AREA_RE = re.compile(r"Area for cell type (\S+) is unknown!")

# ...EXCEPT for Yosys-internal metadata cells that carry no gates by design and
# legitimately have no area — a stat "unknown area" for these is noise, not a
# corrupted total. ``$scopeinfo`` (source-scope annotation kept for formal/debug,
# present since ~Yosys 0.40) survives a ``flatten`` that doesn't ``opt_clean
# -purge``, so failing on it would wrongly reject valid flatten runs.
_BENIGN_UNKNOWN_AREA_CELLS = frozenset({"$scopeinfo"})


def _unknown_area_hint(cell_type: str) -> str:
    """Name the likely cause behind a ``stat`` "unknown area" for *cell_type*.

    The bare Yosys line names the symptom only, and the two recurring causes
    have opposite fixes (ravenoc F-30): a surviving *formal* cell means SVA
    reached the gate-level flow, while any other unknown cell means a mapping
    or liberty gap. Returns "" when nothing specific can be said.
    """
    if cell_type in FORMAL_CELL_TYPES:
        return (
            f"\n  cause: {cell_type} is an assertion/formal cell, not logic — SVA reached "
            "tech-mapping. sv2v strips assertions but the slang frontend lowers them, so "
            f"Booley's slang script runs `{CHFORMAL_REMOVE}`; seeing this means the cells "
            "survived it (custom yosys template, or a Yosys build whose chformal predates "
            "$check). Guard the assertions out of the synthesis view (e.g. an "
            "`ifndef SYNTHESIS` / a NO_ASSERTIONS vlogdefine on the synth Target) and "
            "re-run. Left in place they can also abort OpenROAD's netlist parse, so timing "
            "comes back empty."
        )
    return (
        f"\n  cause: {cell_type} reached `stat` unmapped, so it was scored as ZERO area "
        "and the reported total is an undercount. Usually a cell the liberty has no entry "
        "for, or a primitive dfflibmap/ABC could not map (e.g. an async-reset flop with no "
        "matching library cell)."
    )


def scan_synth_logs(work_dir: Path) -> str | None:
    """Scan sv2v/yosys logs for error markers that appear despite a 0 exit code.

    Yosys (and ABC) sometimes emit ``ERROR:`` lines yet exit 0, which would
    otherwise masquerade as a PASS. Also fails on a ``stat`` "Area for cell type
    ... is unknown!" for a real (non-metadata) cell — an unmapped primitive whose
    zero area silently undercounts the design. Returns the first offending log
    line (stripped, truncated), or None if the logs are clean/absent. An
    unknown-area line is returned with a ``cause:`` hint appended
    (:func:`_unknown_area_hint`) so the report names the diagnosis, not just the
    Yosys symptom. The OpenROAD log is intentionally excluded — timing
    violations and RSZ buffering warnings are warnings, not failures.
    """
    for log_name in ("sv2v.log", "yosys.log"):
        log_path = work_dir / log_name
        if not log_path.exists():
            continue
        try:
            text = log_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        failure = scan_synth_text(text)
        if failure is not None:
            return failure
    return None


def echoed_source_lines(lines: list[str]) -> set[int]:
    """Return indexes of echoed source snippets: each caret line and the line above it.

    Yosys 0.70+ (``read_slang``) prints a located diagnostic as
    ``file:line: Warning: msg``, then the verbatim source line, then a ``^``
    caret line. The source line may hold anything the RTL author wrote, such as
    a comment or label ``ERROR: ...``, so it is never a diagnostic. Keying on
    the caret line, not on a located header above it, survives stdout/stderr
    interleaving that separates a snippet from its header; the source line and
    its caret line always stay adjacent.
    """
    echoed: set[int] = set()
    for index, line in enumerate(lines):
        if index > 0 and _CARET_LINE_RE.fullmatch(line):
            echoed.update((index - 1, index))
    return echoed


def scan_synth_text(text: str) -> str | None:
    """Scan already authenticated fresh frontend text for false-pass evidence.

    Only lines whose own prefix is an error marker count; echoed source
    snippets (see :func:`echoed_source_lines`) are skipped.
    """
    lines = text.splitlines()
    echoed = echoed_source_lines(lines)
    for index, line in enumerate(lines):
        if index in echoed:
            continue
        if _SYNTH_ERROR_RE.match(line):
            return line.strip()[:500]
        unknown = _UNKNOWN_AREA_RE.search(line)
        if unknown and unknown.group(1) not in _BENIGN_UNKNOWN_AREA_CELLS:
            return line.strip()[:500] + _unknown_area_hint(unknown.group(1))
    return None


def _toml_float(cfg: dict, key: str, default: float) -> float:
    """Coerce a TOML timing value to float, validating at the boundary.

    ``cfg`` comes from user-authored booley.toml — a trust boundary.  An
    absent key yields ``default``; a present-but-non-numeric value is a
    config error and is reported loudly rather than crashing with an opaque
    ValueError/TypeError. ``require_finite_number`` also rejects the bool
    trap (``float(True)`` would otherwise silently become ``1.0``) and
    NaN/inf.
    """
    if key not in cfg:
        return default
    raw = cfg[key]
    try:
        return require_finite_number(raw, field=f"[flows.synth.timing] {key!r}")
    except BoundaryError as exc:
        sys.exit(f"ERROR: {exc}")


def _toml_bool(cfg: dict, key: str, default: bool) -> bool:
    """Coerce a TOML timing value to bool, validating at the boundary.

    Same trust-boundary contract as :func:`_toml_float`: an absent key yields
    ``default``; a present-but-non-bool value is a loud config error rather than
    a silent truthiness surprise (e.g. the string ``"false"`` is truthy).
    """
    if key not in cfg:
        return default
    raw = cfg[key]
    if not isinstance(raw, bool):
        sys.exit(
            f"ERROR: [flows.synth.timing] {key!r} must be a boolean (true/false), got {raw!r}"
        )
    return raw


# Every key ``synth_timing_config`` still consumes from
# ``[flows.synth.timing]``. These are the genuine flow/backend knobs. Anything
# else is a typo or stale knob that would be *silently ignored*, so we warn on
# unknown keys.
TIMING_CONFIG_KEYS = frozenset({"utilization_pct", "repair_timing"})

# Hard cutoff: the portable *design constraints* moved out of ``booley.toml``
# and into a ``file_type: SDC`` fileset on the FuseSoC Target. These keys are
# no longer read; a project that still sets one gets a setup-time error naming
# the migration (no additive fallback — a dual source of truth would resurrect
# design-list drift).
_MIGRATED_CONSTRAINT_KEYS = frozenset(
    {"sdc", "period_ps", "input_delay_pct", "output_delay_pct", "clock"}
)


def load_timing_config(project_root: Path | None = None) -> dict:
    """Load ``[flows.synth.timing]`` from booley.toml and validate its keys.

    Hard cutoff: a migrated design-constraint key still present in booley.toml
    is a setup-time error naming the migration, not a silent second source of
    truth. Unknown keys are left for ``_warn_unknown_timing_keys``.

    *project_root* pins the booley.toml lookup to an explicit worktree (the
    in-process asic_synthesize configure half); ``None`` keeps the default
    project-root resolution path.
    """
    from booley.runtime.shared_infra import load_rtl_config

    cfg = load_rtl_config(project_root) or {}
    from booley.targets.flow_names import config_section

    timing = config_section(cfg.get("flows", {}), "synth").get("timing", {})
    if not isinstance(timing, dict):
        timing = {}

    for key in timing:
        if key == "engine":
            sys.exit(
                "ERROR: [flows.synth.timing] 'engine' is retired. Select "
                "flow_options.synth_mode = physical or logical on the .core Target."
            )
        if key in _MIGRATED_CONSTRAINT_KEYS:
            sys.exit(
                f"ERROR: [flows.synth.timing] {key!r} is no longer "
                "read. ASIC design constraints moved into a "
                "`file_type: SDC` fileset on the FuseSoC Target. Put "
                "create_clock / set_input_delay / set_output_delay / "
                "set_false_path into an SDC file, add it to the Target's "
                f"fileset, and delete the {key!r} line from "
                "[flows.synth.timing] in booley.toml."
            )
    return timing


def _warn_unknown_timing_keys(timing: dict) -> None:
    """Warn about ``[flows.synth.timing]`` keys nothing reads (typo guard)."""
    for key in timing:
        if key not in TIMING_CONFIG_KEYS:
            print(
                f"WARNING: [flows.synth.timing] unknown key {key!r} "
                "ignored; valid keys: " + ", ".join(sorted(TIMING_CONFIG_KEYS))
            )


def _resolve_synth_mode(mode: str | SynthMode | None) -> SynthMode:
    """Resolve and validate physical versus logical synthesis intent."""
    resolved_mode = str(mode or "physical").lower()
    if resolved_mode not in SYNTH_MODE_CHOICES:
        sys.exit("ERROR: synth mode must be one of: " + ", ".join(SYNTH_MODE_CHOICES))
    return SynthMode(resolved_mode)


def _resolve_sta_sdc_paths(sdc: list[str] | None, root: Path | None = None) -> list[Path]:
    """Resolve STA SDC paths against *root* or the active checkout.

    STA constraint SDC files come from the Target's ``file_type: SDC``
    fileset. A relative path resolves against the Project Root (``/work`` in
    the Sandbox), not cwd. There is no TOML fallback:
    ``[flows.synth.timing].sdc`` is a hard-removed key.
    """
    if not sdc:
        return []
    base = root.resolve() if root is not None else shared_infra.resolve_project_root()
    resolved_sdc: list[Path] = []
    for raw in sdc or []:
        sdc_path = Path(raw)
        resolved = sdc_path.resolve() if sdc_path.is_absolute() else (base / sdc_path).resolve()
        try:
            resolved.relative_to(base)
        except ValueError:
            sys.exit(
                f"ERROR: STA SDC constraints file escapes the selected checkout {base}: {resolved}"
            )
        if not resolved.is_file():
            sys.exit(f"ERROR: STA SDC constraints file not found: {resolved}")
        try:
            resolved.read_bytes()
        except OSError as exc:
            sys.exit(f"ERROR: STA SDC constraints file is not readable: {resolved}: {exc}")
        resolved_sdc.append(resolved)
    return resolved_sdc


def _resolve_utilization_and_repair(
    timing: dict, ppa: OpenRoadPpaSettings | None, *, legacy_utilization: bool, legacy_repair: bool
) -> tuple[float, bool]:
    """Pick utilization and setup repair: legacy TOML, else *ppa*, else defaults."""
    if legacy_utilization:
        utilization = _toml_float(timing, "utilization_pct", DEFAULT_STA_UTILIZATION_PCT)
    elif ppa is not None:
        utilization = float(ppa.utilization_pct)
    else:
        utilization = DEFAULT_STA_UTILIZATION_PCT
    if legacy_repair:
        repair = _toml_bool(timing, "repair_timing", True)
    elif ppa is not None:
        repair = ppa.repair_setup
    else:
        repair = True
    return utilization, repair


def synth_timing_config(
    *,
    mode: str | SynthMode | None = None,
    sdc: list[str] | None = None,
    ppa: OpenRoadPpaSettings | None = None,
    report_paths: int = DEFAULT_TIMING_REPORT_PATHS,
    legacy_utilization_fallback: bool | None = None,
    legacy_repair_fallback: bool | None = None,
    project_root: Path | None = None,
) -> StaTimingConfig:
    """Resolve simple-backend timing config from PPA settings and booley.toml.

    Physical mode is the default: Yosys mapping followed by OpenROAD placement,
    repair, parasitic estimation, and STA. Logical mode stops after Yosys and
    reports mapped area without timing.

    Design constraints are **not** read from ``booley.toml``. They arrive only
    as *sdc* files sourced from the Target's ``file_type: SDC`` fileset.
    Physical synthesis requires at least one such file; logical synthesis does
    not.

    *ppa* carries the resolved OpenROAD placement and repair controls
    (``repair_setup`` becomes the config's ``repair_timing``). ``None`` means
    no controls were given: utilization, setup repair and the other knobs take
    their defaults.

    *project_root* pins the booley.toml lookup and relative-SDC resolution to
    an explicit worktree (in-process configure); ``None`` resolves the active
    checkout lazily.

    The two ``legacy_*_fallback`` controls source utilization and setup repair
    from ``[flows.synth.timing]``. ``None`` means: use TOML only when *ppa* is
    absent. The profile-aware Booley Flow passes ``False``.
    """
    timing = load_timing_config(project_root)
    _warn_unknown_timing_keys(timing)
    resolved_mode = _resolve_synth_mode(mode)
    resolved_sdc = _resolve_sta_sdc_paths(sdc, project_root)
    if legacy_utilization_fallback is None:
        legacy_utilization_fallback = ppa is None
    if legacy_repair_fallback is None:
        legacy_repair_fallback = ppa is None
    legacy_utilization = legacy_utilization_fallback and "utilization_pct" in timing
    legacy_repair = legacy_repair_fallback and "repair_timing" in timing
    utilization, repair = _resolve_utilization_and_repair(
        timing, ppa, legacy_utilization=legacy_utilization, legacy_repair=legacy_repair
    )
    return StaTimingConfig(
        mode=resolved_mode,
        sdc=tuple(resolved_sdc),
        utilization_pct=utilization,
        repair_timing=repair,
        placement_density=None if legacy_utilization or ppa is None else ppa.placement_density,
        repair_hold=ppa.repair_hold if ppa is not None else False,
        gate_cloning=ppa.gate_cloning if ppa is not None else False,
        setup_margin_ns=ppa.setup_margin_ns if ppa is not None else 0.0,
        repair_tns_percent=ppa.repair_tns_percent if ppa is not None else None,
        report_paths=report_paths,
    )
