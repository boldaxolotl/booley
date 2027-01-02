"""How a Booley Flow reads RTL into Yosys: the ``sv2v``, ``slang`` and ``verilog`` frontends."""

from __future__ import annotations

import os
import re
import shutil
import tempfile
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path

from booley.core.boundary import BoundaryError, is_str_list, require_opt_str
from booley.flows.eda_failures import EdaFailure, infrastructure_failure
from booley.flows.target_parameters import (
    ParameterValue,
    packed_string_constant,
    sv_byte_string_literal,
)
from booley.fusesoc.target_setup import ResolvedTarget
from booley.runtime.platform_paths import posix_relpath

# The one name every consumer of the transpile agrees on. The sv2v stage
# command writes it, the synth Yosys script reads it, and the provenance
# helper greps Yosys errors for it — a second spelling would silently break the
# last of those.
SV2V_OUTPUT_NAME = "sv2v_converted.v"


def sv2v_argv(
    source_files: list[Path],
    inc_dirs: list[Path],
    defines: list[str],
    output: Path | str,
    *,
    sv2v: Path | str = "sv2v",
) -> list[str]:
    """The sv2v transpile command line: SystemVerilog in, one Verilog file out.

    The single source of truth for the transpile invocation.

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


def quote_yosys_path(path: Path | str) -> str:
    """Quote a path for Yosys script (handles spaces in Windows paths)."""
    s = str(path).replace("\\", "/")
    return f'"{s}"' if " " in s else s


FRONTEND_CHOICES = ("sv2v", "slang", "verilog")


SLANG_KEEP_HIERARCHY = "--keep-hierarchy"
# read_slang accepts a long option with one dash too.
_SLANG_KEEPS_HIERARCHY = frozenset({SLANG_KEEP_HIERARCHY, "-keep-hierarchy"})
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


def slang_hierarchy_options(slang_options: Sequence[str]) -> list[str]:
    """The hierarchy options among *slang_options*, values included."""
    return [o for o in slang_options if o.split("=", 1)[0] in _SLANG_HIERARCHY_OPTIONS]


def slang_keeps_instances(slang_options: Sequence[str]) -> bool:
    """Whether every instance is a module of its own, once Booley's ``--keep-hierarchy`` is added.

    Any other hierarchy option lets slang flatten cells without a prefix.
    """
    return _SLANG_KEEPS_HIERARCHY.issuperset(slang_hierarchy_options(slang_options))


_SV2V_SPECIALIZATION_RE = re.compile(r"(?P<name>.+)_[0-9A-F]{5}")
_PARAMOD_RE = re.compile(r"\$paramod(?:\$[0-9a-f]+)?\\(?P<name>[^\\]+)")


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


def module_patterns(module: str, *, frontend: str, top: str) -> tuple[str, ...]:
    """Yosys selections of every module that :func:`definition_name` calls *module*."""
    if frontend == "slang":
        return (f"{module}${top}.*",)
    names = [module]
    if frontend == "sv2v":
        names.append(module + "_" + "[0-9A-F]" * 5)
    # read_verilog keeps the name of a ``$paramod`` copy in its ``hdlname``.
    return tuple(p for name in names for p in (name, f"A:hdlname={name}"))


def _string_parameter(value: str | ParameterValue, encode: Callable[[str], str]) -> str:
    """Encode a declared string for one receiver; other values pass through unchanged."""
    return (
        encode(value.value)
        if isinstance(value, ParameterValue) and value.is_string
        else str(value)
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

    *keep_hierarchy* adds ``--keep-hierarchy``; read_slang rejects a repeated
    option, so *slang_options* must then hold no hierarchy option.
    *keep_dead_logic* adds ``--no-proc`` unless the Target passes it, so
    ``proc -noopt`` lowers the processes.
    """
    q = quote_yosys_path
    opts = [f"--top {design_name}"]
    opts += [f"-I {q(d)}" for d in inc_dirs]
    opts += [f"-D {d}" for d in defines]
    if params:
        opts += [
            f"-G {name}={_string_parameter(value, sv_byte_string_literal)}"
            for name, value in params.items()
        ]
    if keep_hierarchy:
        opts.append(SLANG_KEEP_HIERARCHY)
    if keep_dead_logic and not _SLANG_NO_PROC.intersection(slang_options or []):
        opts.append("--no-proc")
    opts += slang_options or []
    files_str = " ".join(q(f) for f in source_files)
    return f"read_slang {' '.join(opts)} {files_str}"


#: Preflight of the slang frontend; its output goes to :data:`READ_SLANG_LOG`.
READ_SLANG_PROBE: tuple[str, ...] = ("yosys", "-Q", "-p", "help read_slang")
READ_SLANG_LOG = ".booley_read_slang.log"


def read_slang_failure(build_dir: Path) -> EdaFailure | None:
    """The probe's verdict: a Yosys without ``read_slang`` says it has no such command."""
    log = build_dir / READ_SLANG_LOG
    if log.is_file() and "No such command" in log.read_text(encoding="utf-8", errors="replace"):
        return infrastructure_failure("missing_required_file", "yosys", "read_slang")
    return None


def rtl_frontend_commands(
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
    defer: bool = False,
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
    constant stays. *defer* leaves the elaboration of ``sv2v`` and ``verilog`` RTL to the
    synthesis command, as when Yosys reads the files named on its command line;
    ``slang`` ignores it, and it drops the ``proc`` of *keep_dead_logic*.
    """
    q = quote_yosys_path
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
        options = ["-defer"] if defer else []
        options += [f"-I {q(d)}" for d in inc_dirs] if frontend == "verilog" else []
        read_src = " ".join(["read_verilog", *options, *(q(f) for f in source_files)])
        chparam_cmd = ""
        if params:
            set_args = " ".join(
                f"-set {name} {_string_parameter(value, packed_string_constant)}"
                for name, value in params.items()
            )
            chparam_cmd = f"chparam {set_args} {design_name}; "
        elaborate = "" if defer else f"hierarchy -libdir ./ -check -top {design_name}; {proc}"
        hls = f"{chparam_cmd}{elaborate}"
    return f"{read_src}; {hls}"


def build_relative(path: Path, build_dir: Path) -> str:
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


def yosys_inputs(
    build_dir: Path,
    *,
    frontend: str,
    sources: Sequence[Path],
    inc_dirs: Sequence[Path],
    defines: Sequence[str],
) -> tuple[list[Path], list[Path]]:
    """Build-dir-relative Yosys inputs: sv2v's output, or the raw sources.

    For ``verilog`` this also writes the defines header the sources are read after.
    """
    if frontend == "sv2v":
        return [Path(SV2V_OUTPUT_NAME)], []
    inputs = [Path(build_relative(f, build_dir)) for f in sources]
    if frontend == "verilog" and defines:
        header = "".join(f"`define {d.replace('=', ' ', 1)}\n" for d in defines)
        (build_dir / "booley_defines.vh").write_text(header, encoding="utf-8", newline="\n")
        inputs.insert(0, Path("booley_defines.vh"))
    return inputs, [Path(build_relative(d, build_dir)) for d in inc_dirs]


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


def design_diagnostic(stage: str | None, text: str) -> str | None:
    """Recognize audited frontend diagnostics with positive RTL evidence."""
    patterns = _DESIGN_PATTERNS.get(stage, ()) if stage is not None else ()
    for line in text.splitlines():
        if any(re.search(pattern, line) for pattern in patterns):
            return line.strip()[:500]
    return None


def refuse_systemverilog(resolved: ResolvedTarget, *, target: str) -> None:
    """Raise :class:`BoundaryError` when a source the ``verilog`` frontend reads is SystemVerilog."""
    names = [
        f.name
        for f in resolved.rtl_hdl_source_files
        if f.file_type.startswith("systemVerilogSource")
    ]
    if names:
        raise BoundaryError(
            f"Target {target!r} has SystemVerilog sources ({', '.join(names[:3])}"
            f"{', ...' if len(names) > 3 else ''}), but frontend 'verilog' reads only plain "
            "Verilog: use frontend 'sv2v' or 'slang' for SystemVerilog"
        )
