"""Configure and interpret halves of the Yosys synthesis flow.

* **configure** (:func:`configure_synthesis`) — renders the Yosys script
  (frontend read, ABC recipe, netlist + ``stat`` emission) and, in physical
  mode, the OpenROAD Tcl that loads the Target-owned SDC files directly.
  :func:`stage_commands` names the tool commands (sv2v → Yosys → OpenROAD),
  and the ``missing_stage_*`` checks classify what a stage lacks or left out.
* **interpret** (:func:`boundary_output`) — parses the ``stat`` file, ABC log,
  stage logs and timing reports into :class:`StageResults` and assembles the
  human-readable run log. Every artifact is freshness-gated by the caller
  (``SubprocessResult.dispatched_unix``) so a leftover file from an earlier run
  is never parsed as a fresh result.

Script-internal and command paths are rendered relative to the build directory,
where each stage runs. Liberty/PDK data live at the Sandbox's issued paths
(``/opt/pdk`` / ``$PRJ_LIB_DIR``).

This module never spawns a process itself; the Flow runs the stages.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import NamedTuple

from booley.core.boundary import BoundaryError
from booley.core.directories import make_directories
from booley.flows.eda_failures import EdaFailure, infrastructure_failure
from booley.flows.source_paths import ProjectSourcePaths
from booley.flows.synth.backends.openroad import reporting as openroad_reporting
from booley.flows.synth.backends.openroad import sdc_grammar
from booley.flows.synth.backends.openroad import timing as openroad_timing
from booley.flows.synth.backends.yosys import core as syn_core
from booley.flows.synth.backends.yosys import parsing as yosys_parsing
from booley.flows.synth.backends.yosys import structure, tristate
from booley.flows.synth.mode import SynthMode, runs_openroad
from booley.flows.synth.timing import StaTimingConfig
from booley.flows.synth.warnings import SynthDiagnostics, parse_synth_diagnostics
from booley.flows.target_parameters import ParameterValue
from booley.runtime.platform_paths import posix_relpath

# ---------------------------------------------------------------------------
# Spec / plan / outcome types
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SynthSpec:
    """Fully-resolved inputs of one synthesis run (the configure half's input).

    Everything here is resolved *before* any EDA tool runs: absolute source /
    include / SDC paths (they exist in the shared workspace), the recipe knobs,
    and the resolved :class:`StaTimingConfig`.
    """

    design_name: str
    sources: tuple[Path, ...]
    inc_dirs: tuple[Path, ...]
    defines: tuple[str, ...]
    params: dict[str, str | ParameterValue]
    liberty: Path
    liberty_found: bool
    flatten: bool
    abc_recipe: str | None
    frontend: str
    timing: StaTimingConfig
    # Extra raw read_slang tokens (slang frontend only); default keeps every
    # existing constructor call and golden snapshot unchanged.
    slang_options: tuple[str, ...] = ()
    ppa_profile: str = "balanced"
    generic_abc_before_mapping: bool = False
    abc_script: str | None = None
    abc_delay_ps: int | None = None
    target: str | None = None


@dataclass(frozen=True)
class SynthPlan:
    """A configured build dir, ready for its stage commands."""

    build_dir: Path
    spec: SynthSpec
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class StageResults:
    """What the fresh stage result files of one run measured."""

    stat: yosys_parsing.StatSummary
    #: ``$dlatch`` mentions in the Yosys files, the latch count without an inventory.
    latch_mentions: int
    #: Slowest liberty-mapped ABC netlist delay.
    abc_delay_ps: float | None
    #: None in a mode without OpenROAD, or without a fresh ``openroad.log``.
    openroad: openroad_reporting.OpenRoadResults | None
    #: Pre-placement mapped area per RTL definition, largest first; None for a
    #: flattened run or without usable per-module stat data.
    area_by_module: tuple[yosys_parsing.ModuleArea, ...] | None


@dataclass(frozen=True)
class BoundaryOutcome:
    """Interpretation of a finished boundary run's file artifacts.

    ``forced_failure`` carries the first error line found by the
    false-pass log scan (yosys/ABC can emit ``ERROR:`` yet exit 0) when the
    stages themselves exited 0 — the caller downgrades the run to a failure.
    """

    #: Human-readable run log; metrics come from ``results``.
    run_log: str
    results: StageResults
    diagnostics: SynthDiagnostics
    forced_failure: str | None = None
    # A fresh final ``stat_<design>.txt`` is the durable proof that the Yosys
    # stage reached its contractual statistics/check boundary.
    yosys_complete: bool = False
    stage: str | None = None
    openroad_diagnostic: str | None = None
    stage_log: str = ""
    stage_marker: str | None = None
    design_diagnostic: str | None = None
    #: A required output an exit-0 run lacks, or what the Flow's stage checks found.
    stage_failure: EdaFailure | None = None


# ---------------------------------------------------------------------------
# Configure half — render the scripts into the build dir
# ---------------------------------------------------------------------------


def configure_synthesis(spec: SynthSpec, build_dir: Path) -> SynthPlan:
    """Render the synthesis scripts for *spec* into *build_dir*.

    Writes ``synth.ys``, ``structure.ys`` and, in physical mode,
    ``run_openroad.tcl``. Previous
    stage artifacts are cleared so the interpret half never reads a leftover
    (freshness-gating remains the second line of defense).
    """
    if runs_openroad(spec.timing.mode) and not spec.timing.sdc:
        raise BoundaryError(
            f"synth: physical Target {(spec.target or spec.design_name)!r} has no "
            "Target-owned SDC files"
        )
    make_directories(build_dir)
    _clear_stage_artifacts(build_dir, spec.design_name)

    warnings: list[str] = []
    if not spec.liberty_found:
        warnings.append(
            f"liberty file not found at configure time: {spec.liberty} — the "
            "yosys stage will fail unless the Sandbox provides it "
            "(set PRJ_LIB_DIR or --liberty; see booley doctor)."
        )

    _write_yosys_script(spec, build_dir)
    _write_structure_script(spec, build_dir)
    _write_recipe_artifact(spec, build_dir)

    if runs_openroad(spec.timing.mode):
        spec = _configure_openroad(spec, build_dir)

    return SynthPlan(build_dir=build_dir, spec=spec, warnings=tuple(warnings))


def _configure_openroad(spec: SynthSpec, build_dir: Path) -> SynthSpec:
    """Stage the SDC files, write the OpenROAD script, and return the staged spec.

    The OpenROAD script, the interpret half and the reuse key all read the
    returned spec's SDC paths.
    """
    make_directories(build_dir / "reports" / "timing")
    staged = tuple(_stage_sdc(i, path, build_dir) for i, path in enumerate(spec.timing.sdc))
    # Relative script-internal paths: the stages run with cwd=build_dir.
    openroad_timing.write_openroad_script(
        spec.design_name,
        spec.liberty,
        Path(f"sta_{spec.design_name}.v"),
        tuple(Path(_rel(path, build_dir)) for path in staged),
        openroad_timing.openroad_pdk_paths(),
        Path("reports/timing"),
        build_dir,
        spec.timing,
        target=spec.target or spec.design_name,
        source_sdc_paths=tuple(Path(_rel(path, build_dir)) for path in spec.timing.sdc),
    )
    return replace(spec, timing=spec.timing._replace(sdc=staged))


def _stage_sdc(index: int, path: Path, build_dir: Path) -> Path:
    """The SDC file OpenROAD reads: a private copy when it could ever be reused.

    FuseSoC may export the SDC or read it in place in the Project. A copy
    keeps a Project edit made during the run away from OpenROAD and the reuse
    key. An SDC outside the reuse grammar stays in place: it may locate files
    beside itself (``[info script]``) and never reuses anyway.
    """
    try:
        text = path.read_bytes()
    except OSError:
        return path  # OpenROAD reports the unreadable file
    if sdc_grammar.tcl_decline_reason(text) is not None:
        return path
    copy = build_dir / "sdc" / f"{index}_{path.name}"
    copy.parent.mkdir(exist_ok=True)
    copy.write_bytes(text)
    return copy


def _clear_stage_artifacts(build_dir: Path, design: str) -> None:
    """Remove the artifacts a previous run may have left in *build_dir*.

    Cleanup is mandatory: a surviving artifact could satisfy a stage's
    output check. Interpretation still applies a freshness gate
    for clock skew and externally recreated files.
    """
    stale = [
        "sv2v.log",
        "yosys.log",
        "sta.log",
        "openroad.log",
        READ_SLANG_LOG,
        syn_core.SV2V_OUTPUT_NAME,
        syn_core.effective_params_filename(design),
        f"stat_{design}.txt",
        f"premap_check_{design}.txt",
        f"check_{design}.txt",
        f"log_abc_{design}.txt",
        tristate.TRISTATE_MAP_NAME,
        tristate.tristate_ports_filename(design),
        structure.STRUCTURE_SCRIPT,
        structure.STRUCTURE_LOG,
        structure.structure_report_name(design),
        # No longer emitted (the pre-mapping write_verilog is gone), but still
        # swept so a leftover from an older build dir can't be mistaken for
        # this run's output.
        f"asic_synth_{design}.v",
        f"synth_{design}.v",
        f"sta_{design}.v",
        f"openroad_{design}.v",
    ]
    for name in stale:
        (build_dir / name).unlink(missing_ok=True)
    for directory in (build_dir / "reports", build_dir / "sdc"):
        if directory.exists():
            shutil.rmtree(directory)


def _rel(path: Path, build_dir: Path) -> str:
    """POSIX path of *path* relative to the build dir (the stages' cwd).

    The tools walk each ``..`` physically from their cwd. Under a symlinked
    Booley Directory entry (a Codespace's ``/work/.booley``) the lexical
    ``..`` climbs out of the link target instead of back to ``/work``, so when
    the lexical path does not reach *path*, recompute it from the build dir's
    physical location. *path* keeps its own spelling either way.
    """
    lexical = posix_relpath(path, build_dir)
    if (build_dir / lexical).resolve() == Path(path).resolve():
        return lexical
    return posix_relpath(Path(path).absolute(), build_dir.resolve())


def tool_source_names(source: Path, build_dir: Path) -> tuple[str, str]:
    """The two names synthesis output gives the staged *source*.

    sv2v and the other frontends print the build-dir-relative path their command
    hands them; the source-provenance text prints the absolute path.
    """
    return _rel(source, build_dir), str(source)


def _write_yosys_script(spec: SynthSpec, build_dir: Path) -> None:
    """Render ``synth.ys`` with build-dir-relative inputs (:func:`_yosys_inputs`).

    The script builder's ``work_dir`` is ``.`` so every emitted netlist/stat
    path is build-dir-relative too.
    """
    yosys_sources, inc_dirs = _yosys_inputs(spec, build_dir)
    # The builder reads ``spec.defines`` for every frontend. sv2v has already
    # consumed them and ``verilog`` reads them from a header, so read_verilog
    # takes no ``-D``; the post-frontend parameter
    # guard still needs the original list to detect an enabled macro that left
    # a same-named top parameter at zero.
    script = syn_core.build_yosys_script(
        spec,
        sources=yosys_sources,
        inc_dirs=inc_dirs,
        work_dir=Path(),  # "." — netlist/stat paths come out build-dir-relative
        tristate_buffer=tristate.write_tristate_map(spec.liberty, build_dir),
    )
    # One command per line: the "; " separators join top-level commands only
    # (ABC's "+strash;balance;..." recipe token has no space after ';', and
    # declared string parameters are byte-escaped, so both survive the split;
    # untyped values and source paths containing "; " are not protected).
    _write_script(build_dir / "synth.ys", script)


def _write_structure_script(spec: SynthSpec, build_dir: Path) -> None:
    """Render ``structure.ys`` with the inputs ``synth.ys`` reads."""
    sources, inc_dirs = _yosys_inputs(spec, build_dir)
    script = syn_core.build_structure_script(spec, sources=sources, inc_dirs=inc_dirs)
    _write_script(build_dir / structure.STRUCTURE_SCRIPT, script)


def _yosys_inputs(spec: SynthSpec, build_dir: Path) -> tuple[list[Path], list[Path]]:
    """Build-dir-relative Yosys inputs: sv2v's output, or the raw sources.

    For ``verilog`` this also writes the defines header the sources are read after.
    """
    if spec.frontend == "sv2v":
        return [Path(syn_core.SV2V_OUTPUT_NAME)], []
    sources = [Path(_rel(f, build_dir)) for f in spec.sources]
    if spec.frontend == "verilog" and spec.defines:
        header = "".join(f"`define {d.replace('=', ' ', 1)}\n" for d in spec.defines)
        (build_dir / "booley_defines.vh").write_text(header, encoding="utf-8", newline="\n")
        sources.insert(0, Path("booley_defines.vh"))
    return sources, [Path(_rel(d, build_dir)) for d in spec.inc_dirs]


def _write_script(path: Path, script: str) -> None:
    """Write a "; "-joined Yosys *script* to *path*, one command per line."""
    lines = ["# Generated by Booley synth -- do not edit."]
    lines.extend(script.split("; "))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _write_recipe_artifact(spec: SynthSpec, build_dir: Path) -> None:
    """Persist the fully resolved generic, Yosys, and OpenROAD controls."""
    timing = spec.timing
    density = timing.placement_density
    if density is None:
        density = min(0.80, timing.utilization_pct / 100.0 + 0.25)
    payload = {
        "ppa_profile": spec.ppa_profile,
        "flatten": spec.flatten,
        "yosys": {
            "abc_recipe": spec.abc_recipe or "default",
            "abc_script": spec.abc_script,
            "generic_abc_before_mapping": spec.generic_abc_before_mapping,
            "abc_delay_ps": spec.abc_delay_ps,
        },
        "openroad": {
            "utilization_pct": timing.utilization_pct,
            "placement_density": density,
            "repair_setup": timing.repair_timing,
            "repair_hold": timing.repair_hold,
            "gate_cloning": timing.gate_cloning,
            "setup_margin_ns": timing.setup_margin_ns,
            "repair_tns_percent": timing.repair_tns_percent,
        },
    }
    text = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    (build_dir / "synthesis_recipe.json").write_text(text, encoding="utf-8")


@contextmanager
def yosys_tmpdir() -> Iterator[Path]:
    """A fresh short temporary directory for one run's Yosys, removed on exit.

    The pinned Yosys's ABC hangs once TMPDIR is longer than 35 characters
    (#4730), and a measurement checkout makes the Job's TMPDIR about 75. The
    directory sits directly under ``/tmp``, Yosys's own fallback, never under
    ``TMPDIR``. Synthesis runs only in the Linux Sandbox; the other branch lets
    the Flow's tests run on a Windows test host.
    """
    root = Path("/tmp") if os.name == "posix" else Path(tempfile.gettempdir())
    directory = Path(tempfile.mkdtemp(prefix="booley-yosys-", dir=root))
    try:
        yield directory
    finally:
        shutil.rmtree(directory, ignore_errors=True)


def tool_phases(mode: SynthMode | str, frontend: str) -> tuple[str, ...]:
    """The tool phases one synthesis run goes through, in run order.

    ``sv2v`` for the sv2v frontend, ``yosys``, and ``openroad`` when the mode
    runs it. :func:`stage_commands` runs one command per phase.
    """
    return (
        *(("sv2v",) if frontend == "sv2v" else ()),
        "yosys",
        *(("openroad",) if runs_openroad(mode) else ()),
    )


# ---------------------------------------------------------------------------
# Stage commands and the checks around them
# ---------------------------------------------------------------------------

#: OpenROAD's command; the Flow adds the Job's thread count, which the reuse key omits.
OPENROAD_ARGV: tuple[str, ...] = ("openroad", "-no_init", "-exit", "run_openroad.tcl")
YOSYS_ARGV: tuple[str, ...] = ("yosys", "-s", "synth.ys")
#: Preflight of the slang frontend; its output goes to :data:`READ_SLANG_LOG`.
READ_SLANG_PROBE: tuple[str, ...] = ("yosys", "-Q", "-p", "help read_slang")
READ_SLANG_LOG = ".booley_read_slang.log"


class Sv2vInputs(NamedTuple):
    """What the sv2v command reads."""

    sources: tuple[Path, ...]
    inc_dirs: tuple[Path, ...]
    defines: tuple[str, ...]


@dataclass(frozen=True)
class StageCommand:
    """One tool command of a run, with paths relative to the build directory."""

    #: The tool phase, which also names the stage's log (``<tool>.log``).
    tool: str
    argv: tuple[str, ...]


def stage_commands(
    frontend: str, mode: SynthMode | str, sv2v: Sv2vInputs, build_dir: Path
) -> tuple[StageCommand, ...]:
    """The commands of one run, in run order."""
    commands: list[StageCommand] = []
    for tool in tool_phases(mode, frontend):
        if tool == "sv2v":
            argv = tuple(
                syn_core.sv2v_argv(
                    [Path(_rel(f, build_dir)) for f in sv2v.sources],
                    [Path(_rel(d, build_dir)) for d in sv2v.inc_dirs],
                    list(sv2v.defines),
                    syn_core.SV2V_OUTPUT_NAME,
                )
            )
        else:
            argv = YOSYS_ARGV if tool == "yosys" else OPENROAD_ARGV
        commands.append(StageCommand(tool, argv))
    return tuple(commands)


def missing_stage_input(spec: SynthSpec, command: StageCommand) -> EdaFailure | None:
    """The executable or technology file *command* needs and cannot read, if any."""
    stage = command.tool
    if shutil.which(command.argv[0]) is None:
        return infrastructure_failure("missing_eda_tool", stage, command.argv[0])
    required: tuple[Path, ...] = ()
    if stage == "yosys":
        required = (spec.liberty,)
    elif stage == "openroad":
        required = tuple(openroad_timing.openroad_pdk_paths())
    for path in required:
        if not (path.is_file() and os.access(path, os.R_OK)):
            return infrastructure_failure("missing_required_file", stage, path.name)
    return None


def required_outputs(design_name: str, tool: str) -> tuple[tuple[str, bool], ...]:
    """``(name, must be non-empty)`` for each file *tool* leaves in the build dir."""
    if tool == "sv2v":
        return ((syn_core.SV2V_OUTPUT_NAME, True),)
    if tool == "yosys":
        return (
            ("yosys.log", True),
            (f"stat_{design_name}.txt", True),
            (f"premap_check_{design_name}.txt", True),
            (f"check_{design_name}.txt", True),
            (f"synth_{design_name}.v", True),
        )
    return (
        ("reports/timing/overall.rpt", True),
        ("reports/timing/overall.csv.rpt", False),
        ("reports/timing/hold.rpt", True),
        (f"openroad_{design_name}.v", True),
    )


def missing_stage_output(spec: SynthSpec, build_dir: Path, tool: str) -> EdaFailure | None:
    """The first required output *tool* did not produce, if any."""
    for name, nonempty in required_outputs(spec.design_name, tool):
        path = build_dir / name
        if not path.is_file() or (nonempty and path.stat().st_size == 0):
            return infrastructure_failure("missing_output", tool, name)
    return None


def read_slang_failure(build_dir: Path) -> EdaFailure | None:
    """The probe's verdict: a Yosys without ``read_slang`` says it has no such command."""
    log = build_dir / READ_SLANG_LOG
    if log.is_file() and "No such command" in log.read_text(encoding="utf-8", errors="replace"):
        return infrastructure_failure("missing_required_file", "yosys", "read_slang")
    return None


# ---------------------------------------------------------------------------
# Interpret half — read the stage result files
# ---------------------------------------------------------------------------


def _fresh_text_reader(
    build_dir: Path, is_stale: Callable[[Path], bool]
) -> Callable[[str], str | None]:
    """Return a reader that rejects missing, stale, and unreadable artifacts."""

    def fresh_text(name: str) -> str | None:
        path = build_dir / name
        if not path.is_file() or is_stale(path):
            return None
        try:
            return path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None

    return fresh_text


def _collect_yosys_sections(
    plan: SynthPlan, fresh_text: Callable[[str], str | None]
) -> tuple[list[str], str | None]:
    """Collect fresh frontend/Yosys/stat/ABC evidence for one run."""
    spec = plan.spec
    parts = [f"WARNING: {warning}" for warning in plan.warnings]
    parts.append(_recipe_summary(spec))
    log_names = ["sv2v.log", "yosys.log"] if spec.frontend == "sv2v" else ["yosys.log"]
    for name in log_names:
        text = fresh_text(name)
        if text is not None:
            parts.append(f"--- {name} ---\n{text}")
    parameter_parts, design_failure = _effective_parameter_sections(spec, fresh_text)
    parts.extend(parameter_parts)
    tristate_failure = tristate.unmapped_tristate_failure(
        fresh_text(tristate.tristate_ports_filename(spec.design_name)),
        fresh_text("yosys.log"),
        spec.liberty,
    )
    if tristate_failure is not None:
        parts.append(tristate_failure)
        design_failure = design_failure or tristate_failure
    stat_name = f"stat_{spec.design_name}.txt"
    stat_text = fresh_text(stat_name)
    if stat_text is not None:
        parts.append(f"--- {stat_name} ---\n{stat_text}")
    return parts, design_failure


def _false_pass_failure(
    plan: SynthPlan,
    fresh_text: Callable[[str], str | None],
    returncode: int,
    design_failure: str | None,
) -> tuple[str | None, str | None]:
    """Select failure and owner together from fresh configured frontend logs."""
    if design_failure:
        return design_failure, "yosys"
    if returncode != 0:
        return None, None
    names = ("sv2v.log", "yosys.log") if plan.spec.frontend == "sv2v" else ("yosys.log",)
    for name in names:
        failure = syn_core.scan_synth_text(fresh_text(name) or "")
        if failure:
            return failure, name.removesuffix(".log")
    return None, None


# Parser spelling: zachjs/sv2v src/Language/SystemVerilog/Parser/Parse.y;
# Yosys hierarchy spelling: YosysHQ/yosys passes/hierarchy/hierarchy.cc.
_SOURCE_LOCATION = r"[^\s:]+\.(?:sv|v|vh|svh):[0-9]+(?::[0-9]+)?"
_DESIGN_PATTERNS = {
    "sv2v": (
        rf"(?i)(?:parse|syntax) error[^\n]*{_SOURCE_LOCATION}",
        rf"(?i){_SOURCE_LOCATION}[^\n]*(?:parse|syntax) error",
        rf"(?i)unsupported (?:RTL construct|SystemVerilog feature)[^\n]*{_SOURCE_LOCATION}",
    ),
    "yosys": (
        rf"(?i){_SOURCE_LOCATION}:?\s*(?:ERROR|error):\s*(?:syntax error\b|parse error\b|expected (?:expression|identifier|statement|declaration|type|token)\b|expected ['\"`]|unexpected token\b|use of undeclared identifier\b)[^\n]*",
        rf"(?i)ERROR: syntax error at {_SOURCE_LOCATION}",
        r"ERROR: Module [^\n]+ referenced in module [^\n]+ in cell [^\n]+ is not part of the design\.",
        rf"(?i)unsupported (?:RTL construct|SystemVerilog feature)[^\n]*{_SOURCE_LOCATION}",
        r"Area for cell type (?!\$scopeinfo\b)\S+ is unknown!",
    ),
}


def _design_diagnostic(stage: str | None, text: str) -> str | None:
    """Recognize audited frontend diagnostics with positive RTL evidence."""
    patterns = _DESIGN_PATTERNS.get(stage, ()) if stage is not None else ()
    for line in text.splitlines():
        if any(re.search(pattern, line) for pattern in patterns):
            return line.strip()[:500]
    return None


def _stage_evidence(
    plan: SynthPlan, fresh_text: Callable[[str], str | None], stage: str | None
) -> tuple[str | None, str, str | None]:
    """The tool *stage* (else the last one with a fresh log), its log and substage."""
    if stage is None:
        stage = next(
            (
                tool
                for tool in reversed(tool_phases(plan.spec.timing.mode, plan.spec.frontend))
                if fresh_text(f"{tool}.log") is not None
            ),
            None,
        )
    text = fresh_text(f"{stage}.log") or "" if stage else ""
    internal = re.findall(r"^BOOLEY_STAGE:\s*(\S+)", text, re.MULTILINE)
    return stage, text, internal[-1] if stage == "openroad" and internal else stage


def _stale_output_failure(
    plan: SynthPlan, fresh_text: Callable[[str], str | None]
) -> EdaFailure | None:
    """The first required output with no fresh contents: configure's cleanup missed it."""
    for tool in tool_phases(plan.spec.timing.mode, plan.spec.frontend):
        for name, nonempty in required_outputs(plan.spec.design_name, tool):
            contents = fresh_text(name)
            if contents is None or (nonempty and not contents):
                return infrastructure_failure("missing_output", tool, name)
    return None


def _area_by_definition(
    spec: SynthSpec, stat: yosys_parsing.StatSummary
) -> tuple[yosys_parsing.ModuleArea, ...] | None:
    """Fold a kept-hierarchy run's per-module areas into RTL definitions, largest first."""
    if spec.flatten or stat.section is None:
        return None
    modules = yosys_parsing.module_areas(stat.section, spec.design_name)
    if modules is None:
        return None
    area: dict[str, float] = {}
    instances: dict[str, int] = {}
    for module in modules:
        # The top keeps its own name: a hex-looking suffix on it is not sv2v's.
        name = (
            module.name
            if module.name == spec.design_name
            else structure.definition_name(
                module.name, frontend=spec.frontend, top=spec.design_name
            )
            or module.name
        )
        area[name] = area.get(name, 0.0) + module.area_um2
        instances[name] = instances.get(name, 0) + module.instances
    rows = [
        yosys_parsing.ModuleArea(name, total, instances[name])
        for name, total in area.items()
        if total > 0
    ]
    return tuple(sorted(rows, key=lambda row: (-row.area_um2, row.name)))


def _stage_results(plan: SynthPlan, fresh_text: Callable[[str], str | None]) -> StageResults:
    """Parse the fresh stage result files."""
    design = plan.spec.design_name
    stat_text = fresh_text(f"stat_{design}.txt")
    yosys_log = fresh_text("yosys.log")
    checks = (fresh_text(f"premap_check_{design}.txt"), fresh_text(f"check_{design}.txt"))
    delay_ps = syn_core.parse_abc_mapped_delay_ps(fresh_text(f"log_abc_{design}.txt") or "")
    openroad = None
    openroad_log = fresh_text("openroad.log") if runs_openroad(plan.spec.timing.mode) else None
    if openroad_log is not None:
        openroad = openroad_reporting.parse_openroad_results(
            openroad_log, fresh_text("reports/timing/overall.csv.rpt")
        )
    stat = yosys_parsing.parse_stage_stat(stat_text, yosys_log)
    return StageResults(
        stat=stat,
        latch_mentions=sum(
            len(re.findall(r"\$dlatch", text or "")) for text in (yosys_log, stat_text, *checks)
        ),
        abc_delay_ps=None if delay_ps is None else round(delay_ps, 3),
        openroad=openroad,
        area_by_module=_area_by_definition(plan.spec, stat),
    )


def _boundary_sections(
    plan: SynthPlan,
    fresh_text: Callable[[str], str | None],
    openroad: openroad_reporting.OpenRoadResults | None,
) -> tuple[list[str], str | None, dict[str, str]]:
    """Collect the run log sections and the diagnostic sources."""
    spec = plan.spec
    parts, design_failure = _collect_yosys_sections(plan, fresh_text)
    if openroad is not None:
        parts.append(f"--- openroad.log ---\n{fresh_text('openroad.log')}")
        if not openroad.timing_reported:
            parts.append("WARNING: STA completed but no timing path slack was reported")
    diagnostic_sources = _diagnostic_sources(plan, fresh_text)
    premap_check = diagnostic_sources.get("premap_check")
    if premap_check is not None:
        parts.append(f"--- premap_check_{spec.design_name}.txt ---\n{premap_check}")
    final_check = diagnostic_sources.get("final_check")
    if final_check is not None:
        parts.append(f"--- check_{spec.design_name}.txt ---\n{final_check}")
    return parts, design_failure, diagnostic_sources


def _yosys_complete(plan: SynthPlan, fresh_text: Callable[[str], str | None]) -> bool:
    """Require mapping evidence, final stat, both checks, and mapped netlist together."""
    return all(
        bool(fresh_text(name))
        for name in (
            "yosys.log",
            f"stat_{plan.spec.design_name}.txt",
            f"premap_check_{plan.spec.design_name}.txt",
            f"check_{plan.spec.design_name}.txt",
            f"synth_{plan.spec.design_name}.v",
        )
    )


def boundary_output(
    plan: SynthPlan,
    returncode: int,
    *,
    is_stale: Callable[[Path], bool],
    stage: str | None = None,
    project_paths: ProjectSourcePaths | None = None,
) -> BoundaryOutcome:
    """Interpret the freshness-gated stage artifacts of one run.

    *stage* is the tool the run last ran or restored. Warning messages and the source-provenance text name each source
    *project_paths* maps by its Project path; the log sections stay as printed.
    """
    spec = plan.spec
    paths = project_paths or ProjectSourcePaths()
    fresh_text = _fresh_text_reader(plan.build_dir, is_stale)
    results = _stage_results(plan, fresh_text)
    parts, design_failure, diagnostic_sources = _boundary_sections(
        plan, fresh_text, results.openroad
    )
    forced_failure, failure_stage = _false_pass_failure(
        plan, fresh_text, returncode, design_failure
    )
    if forced_failure and forced_failure != design_failure:
        parts.append("ERROR: synthesis log reports an error despite exit 0:\n  " + forced_failure)
    if returncode != 0 or forced_failure:
        parts.append(_source_provenance_text(plan.build_dir, list(spec.sources), paths))

    stage, stage_log, stage_marker = _stage_evidence(plan, fresh_text, stage)
    if returncode == 0 and forced_failure:
        stage = failure_stage
        stage_log = fresh_text(f"{stage}.log") or ""
        stage_marker = stage

    return BoundaryOutcome(
        run_log="\n".join(p for p in parts if p),
        results=results,
        diagnostics=parse_synth_diagnostics(diagnostic_sources, paths.project_text),
        forced_failure=forced_failure,
        yosys_complete=_yosys_complete(plan, fresh_text),
        stage=stage,
        stage_log=stage_log,
        stage_marker=stage_marker,
        stage_failure=_stale_output_failure(plan, fresh_text) if returncode == 0 else None,
        design_diagnostic=(design_failure if stage == "yosys" else None)
        or _design_diagnostic(stage, stage_log),
        openroad_diagnostic=(
            _generic_master_diagnostic(diagnostic_sources.get("openroad", ""))
            if runs_openroad(spec.timing.mode) and stage == "openroad"
            else None
        ),
    )


def _generic_master_diagnostic(text: str) -> str | None:
    """Recognize only fresh OpenROAD generic-master mapping rejection."""
    match = re.search(
        r"^\[ERROR ORD-2013\] instance [^\r\n]+ LEF master (\$_[A-Za-z0-9_]+) not found\.\s*$",
        text,
        re.MULTILINE,
    )
    if match is None:
        return None
    return match.group(0).strip()[:500]


def _diagnostic_sources(
    plan: SynthPlan, fresh_text: Callable[[str], str | None]
) -> dict[str, str]:
    """Return fresh, stage-labelled EDA text for warning interpretation."""
    names = {
        "sv2v": "sv2v.log",
        "yosys": "yosys.log",
        "openroad": "openroad.log",
        "premap_check": f"premap_check_{plan.spec.design_name}.txt",
        "final_check": f"check_{plan.spec.design_name}.txt",
    }
    sources: dict[str, str] = {}
    for source, name in names.items():
        text = fresh_text(name)
        if text is not None:
            sources[source] = text
    return sources


_RTLIL_ZERO_RE = re.compile(r"(?:0|[0-9]+'s?0+)")


def _effective_parameter_sections(
    spec: SynthSpec, fresh_text: Callable[[str], str | None]
) -> tuple[list[str], str | None]:
    """Effective-parameter evidence plus any enabled-but-zero diagnostic."""
    name = syn_core.effective_params_filename(spec.design_name)
    text = fresh_text(name)
    failure = _effective_parameter_failure(spec, text)
    parts = [f"--- {name} ---\n{text}"] if text is not None else []
    if failure is not None:
        parts.append(failure)
    return parts, failure


def _effective_parameter_failure(spec: SynthSpec, text: str | None) -> str | None:
    """Explain an enabled define that left its same-named top parameter off."""
    if text is None:
        return None
    values = syn_core.parse_effective_parameters(text)
    mismatches = [
        name
        for name in syn_core.enabled_define_names(spec.defines)
        if name in values and _RTLIL_ZERO_RE.fullmatch(values[name])
    ]
    if not mismatches:
        return None
    rendered = ", ".join(f"{name}=0" for name in mismatches)
    return (
        "ERROR: effective top-level parameter mismatch: synthesis requested "
        f"{', '.join(mismatches)} enabled as a preprocessor define, but the RTL "
        f"frontend retained {rendered} on top {spec.design_name!r}. Declare the setting as "
        "`paramtype: vlogparam` so Booley applies a top-level parameter override, "
        "or change the RTL so the macro drives the parameter default."
    )


def _recipe_summary(spec: SynthSpec) -> str:
    """Human-readable resolved-recipe block for reports and run logs."""
    timing = spec.timing
    density = timing.placement_density
    if density is None:
        density = min(0.80, timing.utilization_pct / 100.0 + 0.25)
    return "\n".join(
        [
            "--- synthesis recipe ---",
            f"PPA_PROFILE: {spec.ppa_profile}",
            f"FLATTEN: {str(spec.flatten).lower()}",
            f"YOSYS_ABC_RECIPE: {spec.abc_recipe or 'default'}",
            f"YOSYS_ABC_SCRIPT: {spec.abc_script or 'none'}",
            f"YOSYS_ABC_DELAY_PS: {spec.abc_delay_ps if spec.abc_delay_ps is not None else 'none'}",
            f"YOSYS_GENERIC_ABC_BEFORE_MAPPING: {str(spec.generic_abc_before_mapping).lower()}",
            f"OPENROAD_UTILIZATION_PCT: {timing.utilization_pct:g}",
            f"OPENROAD_PLACEMENT_DENSITY: {density:g}",
            f"OPENROAD_REPAIR_SETUP: {str(timing.repair_timing).lower()}",
            f"OPENROAD_REPAIR_HOLD: {str(timing.repair_hold).lower()}",
            f"OPENROAD_GATE_CLONING: {str(timing.gate_cloning).lower()}",
            f"OPENROAD_SETUP_MARGIN_NS: {timing.setup_margin_ns:g}",
            "OPENROAD_REPAIR_TNS_PERCENT: "
            f"{timing.repair_tns_percent if timing.repair_tns_percent is not None else 'none'}",
        ]
    )


# ---------------------------------------------------------------------------
# SETUP-26 source provenance
# ---------------------------------------------------------------------------

# A yosys frontend diagnostic on the sv2v output points at
# ``sv2v_converted.v:<line>`` — a line number in the *concatenated* file, which
# has lost all per-source provenance (sv2v emits no `line directives). Match the
# reference so we can map it back to a real source core/file. (SETUP-26)
_CONVERTED_LINEREF_RE = re.compile(r"sv2v_converted\.v[:\s]+(?:line\s+)?(\d+)")
_MODULE_DECL_RE = re.compile(r"^\s*(?:\(\*.*\*\)\s*)?module\s+\\?(\w+)")


def _converted_lineref(work_dir: Path) -> int | None:
    """First ``sv2v_converted.v:<line>`` reference in the sv2v/yosys logs, or None."""
    for log_name in ("yosys.log", "sv2v.log"):
        log_path = work_dir / log_name
        if not log_path.exists():
            continue
        try:
            text = log_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        match = _CONVERTED_LINEREF_RE.search(text)
        if match:
            return int(match.group(1))
    return None


def _enclosing_module(converted: Path, line_no: int) -> str | None:
    """Name of the module enclosing *line_no* in the concatenated Verilog, or None.

    Scans upward from the offending line for the nearest ``module <name>``
    declaration — sv2v preserves module names, so this attributes a flat-file
    line back to a design unit even though the line number itself is meaningless
    to the author.
    """
    try:
        lines = converted.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    start = min(line_no, len(lines)) - 1
    for i in range(start, -1, -1):
        match = _MODULE_DECL_RE.match(lines[i])
        if match:
            return match.group(1)
    return None


def _source_file_for_module(name: str, files: list[Path]) -> Path | None:
    """The input source file that declares module *name*, or None if not found."""
    decl = re.compile(r"\bmodule\s+\\?" + re.escape(name) + r"\b")
    for f in files:
        try:
            text = f.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if decl.search(text):
            return f
    return None


def _source_provenance_text(work_dir: Path, files: list[Path], paths: ProjectSourcePaths) -> str:
    """Provenance hint when a yosys error references the sv2v output, or ``""``.

    The concatenated ``sv2v_converted.v:<line>`` reference is useless to an
    author (the flat file has no per-core provenance). Map it back to the
    enclosing module and the source file that declares it; failing that, at
    least name the candidate source cores fed to sv2v. Empty when the failure
    isn't about the converted file (e.g. a missing liberty). (SETUP-26)
    """
    line_no = _converted_lineref(work_dir)
    if line_no is None:
        return ""  # failure is unrelated to the concatenated frontend input

    lines = [
        "\n--- Source provenance (SETUP-26) ---",
        "The failing line is in the concatenated sv2v_converted.v, which loses "
        "per-source provenance (sv2v emits no `line directives).",
    ]
    module = _enclosing_module(work_dir / syn_core.SV2V_OUTPUT_NAME, line_no)
    source = _source_file_for_module(module, files) if module else None
    if module and source:
        declared_in = paths.project_path(str(source))
        lines.append(f"Offending module '{module}' is declared in: {declared_in}")
        return "\n".join(lines)
    if module:
        lines.append(f"Offending module '{module}' (source file not resolved).")
    lines.append("Source files fed to sv2v (candidate cores):")
    lines.extend(f"  - {paths.project_path(str(f))}" for f in files)
    return "\n".join(lines)
