"""``booley init --scaffold <name>`` — a runnable starter IP for a fresh repo.

Everything else in init assumes an *existing* RTL project being ported to
Booley; this step covers the opposite case, designing an IP from scratch. It
asks nothing: the design choices (simulator, testbench style, lint Targets,
ASIC/FPGA flows) arrive as flags — ``/booley-setup new`` asks the user
and passes the answers — and a missing flag takes the default init reports. It
emits a minimal but *working* project — parameterized counter RTL, a
self-checking testbench, a `.core` with one Target per enabled flow, and
populated ``booley.toml``/``tests.toml`` — so ``booley doctor`` and the
sim/lint/synth flows are green before the user writes a single line.

Placeholder-shaped but real on purpose: empty stubs cannot pass doctor's core
audit or the sim-verdict check, so a from-scratch user's first contact with
Booley would be a wall of red. A tiny green design they mutate is the better
starting point.

The scaffold refuses to run when the repo already contains design files
(``.core``/RTL) or a populated config — scaffolding into a live project is a
porting job, and ``docs/user/SETUP.md`` owns that path. What a completed plain
``booley init`` wrote (the ``[agent]`` table) does not count: the scaffold keeps
``[agent]`` and, for an open scaffold without ``.booley/.git``, removes a stray
``/.booley`` git exclusion so ``.booley/`` can be committed normally. If
``.booley/.git`` exists (even without commits), an open scaffold stops without
changing anything.
"""

from __future__ import annotations

import hashlib
import os
import re
import tomllib
from dataclasses import dataclass
from functools import cache
from pathlib import Path

import tomlkit
from jinja2 import Environment, FileSystemLoader, StrictUndefined

from booley.core import booley_dir_parts
from booley.core.booley_dir import BOOLEY_DIR_NAME
from booley.core.booley_dir_parts import in_linked_worktree
from booley.core.resources import package_data_dir
from booley.harness.setup.common import InitContext, err, info, ok, warn
from booley.harness.setup.project_origin import record_scaffold_origin
from booley.runtime.docs_links import docs_url, sandbox_doc_path
from booley.runtime.git import git_exclude_entries, remove_git_excludes
from booley.runtime.init_plan import (
    FilesystemMutation,
    InitFilesystemRequest,
    InitPlan,
    InitPlanBlockedError,
    InitPreconditionError,
    InitTarget,
    apply_init_plan,
    plan_init_filesystem,
)

# Choice vocabulary. `sv` = a plain self-checking SystemVerilog TB scored by
# stdout sentinels; `cocotb` = a Python TB (verdict from
# results.xml).
SIM_EDA_TOOLS = ("verilator", "icarus")
TB_STYLES = ("sv", "cocotb")
LINT_EDA_TOOLS = ("verilator", "verible")

_NAME_RE = re.compile(r"[a-z][a-z0-9_]*\Z")

# Named so the installed-artifact validator can require each template in the wheel.
SCAFFOLD_TEMPLATE_DIR = "scaffold"
SCAFFOLD_TEMPLATES = (
    "counter.sv.j2",
    "tb.sv.j2",
    "test_cocotb.py.j2",
    "sim_main.cpp.j2",
    "design.core.j2",
    "booley.toml.j2",
    "tests.toml.j2",
    "constraints.sdc.j2",
    "constraints.xdc.j2",
)


@dataclass(frozen=True)
class ScaffoldChoices:
    """Resolved scaffold answers — the full input of :func:`scaffold_files`."""

    name: str
    sim_eda_tool: str  # one of SIM_EDA_TOOLS
    tb_style: str  # one of TB_STYLES
    lint_eda_tool: str  # one of LINT_EDA_TOOLS
    asic: bool  # emit synth Target
    fpga_part: str | None  # Vivado part → emit fpga Target + XDC; None = skip
    synth_mode: str = "physical"
    # Emit the Verible lint_<name>_style Target; the CLI defaults it on.
    style_lint: bool = False


class _ScaffoldHostProbe:
    def is_tracked(self, root: Path, path: Path) -> bool:  # noqa: ARG002 — implements the init plan's host probe protocol
        return False


def _plan_scaffold_files(ctx: InitContext, files: dict[str, str]) -> InitPlan:
    targets: list[InitTarget] = []
    config_paths = frozenset(
        {
            f"{BOOLEY_DIR_NAME}/{booley_dir_parts.BOOLEY_TOML.pattern}",
            f"{BOOLEY_DIR_NAME}/{booley_dir_parts.TESTS_TOML.pattern}",
        }
    )
    for rel, content in sorted(files.items()):
        target = ctx.project_root / rel
        recognized: tuple[str, ...] = ()
        if rel in config_paths and target.is_file():
            recognized = (hashlib.sha256(target.read_bytes()).hexdigest(),)
        targets.append(
            InitTarget.write_file(
                target,
                content.encode(),
                owner_marker=None,
                reason="write the selected starter project",
                recognized_legacy_digests=recognized,
            )
        )
    return plan_init_filesystem(
        InitFilesystemRequest(root=ctx.project_root, targets=tuple(targets)), _ScaffoldHostProbe()
    )


def _apply_scaffold_files(ctx: InitContext, plan: InitPlan) -> bool:
    try:
        apply_init_plan(plan)
    except (InitPlanBlockedError, InitPreconditionError) as exc:
        err(f"scaffold filesystem changed before apply: {exc}")
        ctx.record("scaffold", "err", "filesystem precondition changed")
        return False
    for action in plan.actions:
        if action.mutation is not FilesystemMutation.NONE:
            ok(f"wrote {action.path.relative_to(ctx.project_root).as_posix()}")
    return True


def _scaffold_inputs_available(ctx: InitContext) -> bool:
    design_files = existing_design_files(ctx.project_root)
    if design_files:
        listing = ", ".join(str(path) for path in design_files)
        err(
            f"repo already contains design files ({listing}) — scaffold only runs in "
            "a fresh repo. To onboard an existing project, run plain `booley init` "
            f"and follow {docs_url('SETUP.md')}"
        )
        ctx.record("scaffold", "err", "existing design files")
        return False
    for entry in (booley_dir_parts.BOOLEY_TOML, booley_dir_parts.TESTS_TOML):
        cfg = entry.under(ctx.project_root / BOOLEY_DIR_NAME)
        # A completed plain `booley init` wrote `[agent]` into booley.toml.
        if _config_is_populated(
            cfg, ignored_tables=("agent",) if entry is booley_dir_parts.BOOLEY_TOML else ()
        ):
            err(
                f"{cfg} is already populated — scaffold would overwrite deliberate "
                "config. Remove it first if you really want a fresh start."
            )
            ctx.record("scaffold", "err", f"{entry.pattern} already populated")
            return False
    return True


# ---------------------------------------------------------------------------
# Choices — flags win; a missing flag takes the default init reports
# ---------------------------------------------------------------------------


def _ask_yes_no(question: str, default: bool) -> bool:
    hint = "Y/n" if default else "y/N"
    while True:
        try:
            raw = input(f"  {question} [{hint}]: ").strip().lower()
        except EOFError:
            return default
        if not raw:
            return default
        if raw in ("y", "yes"):
            return True
        if raw in ("n", "no"):
            return False
        print("    answer y or n")


def _resolve_synth_mode(args, asic: bool) -> str | None:
    explicit = getattr(args, "synth_mode", None)
    if explicit is not None and not asic:
        err("--synth-mode conflicts with --no-asic; enable ASIC synthesis or omit --synth-mode")
        return None
    if asic and explicit is None:
        info("Synthesis mode: physical (default; set --synth-mode)")
    return "physical" if explicit is None else explicit


def _resolve_lint(args, name: str) -> tuple[str, bool] | None:
    """The lint EDA tool and whether the Verible style Target is written."""
    lint_eda_tool = _flag_or_default(args, "lint_eda_tool", "verilator", "Lint EDA tool")
    if lint_eda_tool not in LINT_EDA_TOOLS:
        err(
            f"lint EDA tool {lint_eda_tool!r} is not supported; "
            f"choose one of: {', '.join(LINT_EDA_TOOLS)}"
        )
        return None
    style_lint = _resolve_style_lint(args, lint_eda_tool, name)
    return None if style_lint is None else (lint_eda_tool, style_lint)


def _resolve_style_lint(args, lint_eda_tool: str, name: str) -> bool | None:
    explicit = getattr(args, "style_lint", None)
    if lint_eda_tool == "verible":
        if explicit is not None:
            err(
                "--style-lint/--no-style-lint applies only with the Verilator lint Target; "
                f"--lint-eda-tool verible already makes lint_{name} the Verible style lint Target"
            )
            return None
        return False
    if explicit is not None:
        return bool(explicit)
    info(f"Style lint: Verible Target lint_{name}_style (default; set --no-style-lint to skip)")
    return True


def _flag_or_default(args, flag: str, default: str, label: str) -> str:
    """The value of ``--<flag>``, or *default* with a line saying so."""
    flagged = getattr(args, flag, None)
    if flagged:
        return str(flagged)
    info(f"{label}: {default} (default; set --{flag.replace('_', '-')})")
    return default


def gather_scaffold_choices(args) -> ScaffoldChoices | None:
    """Resolve the scaffold answers from CLI flags and the documented defaults.

    Init asks no design questions (``/booley-setup new`` does, and passes every
    answer as a flag). A flag always wins; each missing one takes its default
    and init prints which default it used, so a bare ``--scaffold`` run is
    never a silent guess.

    Returns ``None`` (after printing the error) on an invalid name or a
    flag-forced combination the runtime rejects.
    """
    name = str(getattr(args, "scaffold", "") or "")
    if not _NAME_RE.fullmatch(name):
        err(
            f"scaffold name {name!r} is not a valid module name — "
            "use lowercase [a-z][a-z0-9_]* (it becomes the RTL module, VLNV, and file names)"
        )
        return None

    sim_eda_tool = _flag_or_default(args, "sim_eda_tool", "verilator", "Simulator")
    if sim_eda_tool not in SIM_EDA_TOOLS:
        err(
            f"simulator {sim_eda_tool!r} is not supported by the Sandbox; "
            "choose verilator or icarus (Xcelium/VCS are future roadmap work)"
        )
        return None

    tb_style = _flag_or_default(args, "tb_style", "sv", "Testbench style")

    lint = _resolve_lint(args, name)
    if lint is None:
        return None
    lint_eda_tool, style_lint = lint

    asic_flag = getattr(args, "asic", None)
    if asic_flag is not None:
        asic = bool(asic_flag)
    else:
        info("ASIC synthesis: enabled (default; set --no-asic to skip)")
        asic = True

    synth_mode = _resolve_synth_mode(args, asic)
    if synth_mode is None:
        return None

    fpga_part = getattr(args, "fpga_part", None)
    if fpga_part is None:
        info("FPGA implementation: skipped (default; set --fpga-part to enable)")

    return ScaffoldChoices(
        name=name,
        sim_eda_tool=sim_eda_tool,
        tb_style=tb_style,
        lint_eda_tool=lint_eda_tool,
        asic=asic,
        fpga_part=fpga_part or None,
        synth_mode=synth_mode,
        style_lint=style_lint,
    )


# ---------------------------------------------------------------------------
# Refusal gate — scaffold only ever runs in a design-free repo
# ---------------------------------------------------------------------------

_RTL_SUFFIXES = frozenset({".sv", ".svh", ".v", ".vh", ".vhd", ".vhdl"})


def existing_design_files(root: Path, limit: int = 5) -> list[Path]:
    """Design files that make the repo a *porting* job, not a scaffold target.

    Hidden trees (``.git/``, ``.booley/``, editor state) are skipped. Linked
    worktrees under the Booley Directory are skipped even when that directory
    is not hidden.
    """
    found: list[Path] = []
    base = Path(os.path.normpath(root.absolute()))
    booley_dir = base / BOOLEY_DIR_NAME
    for path in sorted(base.rglob("*")):
        rel = path.relative_to(base)
        if path.is_relative_to(booley_dir) and in_linked_worktree(path.relative_to(booley_dir)):
            continue
        if any(part.startswith(".") for part in rel.parts[:-1]):
            continue
        if not path.is_file() or rel.name.startswith("."):
            continue
        if path.suffix == ".core" or path.suffix.lower() in _RTL_SUFFIXES:
            found.append(rel)
            if len(found) >= limit:
                break
    return found


def _config_is_populated(path: Path, ignored_tables: tuple[str, ...] = ()) -> bool:
    """True when a config file holds real (or unparseable) content.

    ``booley init`` scaffolds comment-only skeletons for ``booley.toml`` /
    ``tests.toml``; those parse to an empty document and are fair game to
    replace. Anything that parses non-empty was authored on purpose — except
    the *ignored_tables* plain init itself writes (``[agent]``).
    """
    if not path.is_file():
        return False
    try:
        content = path.read_text(encoding="utf-8")
        # Recognize the init-created comment-only skeleton directly. This is
        # independent of newline convention and avoids treating a CRLF copy as
        # authored configuration on Windows.
        if not any(
            line.strip() and not line.lstrip().startswith("#") for line in content.splitlines()
        ):
            return False
        document = tomllib.loads(content)
        return any(key not in ignored_tables for key in document)
    except (tomllib.TOMLDecodeError, OSError, UnicodeDecodeError):
        return True  # unreadable/broken — treat as user content, refuse


# ---------------------------------------------------------------------------
# File generators (pure: choices in, {relative path: content} out). The text of
# each starter file is a packaged template under ``data/scaffold/``.
# ---------------------------------------------------------------------------


@cache
def _environment(template_dir: Path) -> Environment:
    # Starter files are plain text, not HTML, so nothing is autoescaped.
    return Environment(
        loader=FileSystemLoader(str(template_dir)),
        undefined=StrictUndefined,
        keep_trailing_newline=True,
        trim_blocks=True,
        lstrip_blocks=True,
    )


def _owns_sim_main(c: ScaffoldChoices) -> bool:
    return c.sim_eda_tool == "verilator" and c.tb_style == "sv"


def scaffold_files(c: ScaffoldChoices) -> dict[str, str]:
    """All scaffolded files as {repo-relative POSIX path: content}."""
    environment = _environment(package_data_dir() / SCAFFOLD_TEMPLATE_DIR)
    context: dict[str, object] = {
        "c": c,
        "owns_sim_main": _owns_sim_main(c),
        "config_doc_path": sandbox_doc_path("CONFIG.md"),
        "config_doc_url": docs_url("CONFIG.md"),
        "xinit_doc_url": docs_url("FLOW-SIM.md", "reset-and-x-checking"),
    }

    def render(template: str, *, doctor_bad: bool = False) -> str:
        return environment.get_template(template).render(context, doctor_bad=doctor_bad)

    files = {
        f"rtl/{c.name}.sv": render("counter.sv.j2"),
        f"{c.name}.core": render("design.core.j2"),
        f"{BOOLEY_DIR_NAME}/{booley_dir_parts.BOOLEY_TOML.pattern}": render("booley.toml.j2"),
        f"{BOOLEY_DIR_NAME}/{booley_dir_parts.TESTS_TOML.pattern}": render("tests.toml.j2"),
        # A compiling RTL replacement whose reset behavior fails both scaffold tests.
        f"{BOOLEY_DIR_NAME}/{booley_dir_parts.SELFTEST.pattern}sim/bad-overlay/{c.name}.sv": (
            render("counter.sv.j2", doctor_bad=True)
        ),
    }
    if c.tb_style == "cocotb":
        files[f"tb/test_{c.name}.py"] = render("test_cocotb.py.j2")
    else:
        files[f"tb/tb_{c.name}.sv"] = render("tb.sv.j2")
    if _owns_sim_main(c):
        files["tb/sim_main.cpp"] = render("sim_main.cpp.j2")
    if c.asic and c.synth_mode == "physical":
        files[f"constraints/{c.name}.sdc"] = render("constraints.sdc.j2")
    if c.fpga_part:
        files[f"constraints/{c.name}.xdc"] = render("constraints.xdc.j2")
    return files


# ---------------------------------------------------------------------------
# Hidden layout — stray `/.booley` exclusions and non-destructive `.booley/.git` refusal
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _HiddenFootprint:
    """The stray ``/.booley`` git exclusions an open scaffold removes."""

    exclude_entries: tuple[str, ...] = ()  # `/.booley` lines in the honored info/exclude

    @property
    def present(self) -> bool:
        return bool(self.exclude_entries)


def _has_entry(path: Path) -> bool:
    """Whether *path* names any directory entry (file, dir, symlink, or junction)."""
    try:
        path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return True
    return True


def _inspect_hidden_footprint(ctx: InitContext) -> _HiddenFootprint | None:
    """Find stray exclusions to remove, or ``None`` after refusing (nothing changed).

    The scaffold never deletes ``.booley/.git`` (even when empty) and refuses with a
    non-destructive diagnostic whenever it is present.
    """
    booley_dir = ctx.project_root / BOOLEY_DIR_NAME
    exclude_entries = git_exclude_entries(ctx.project_root, (BOOLEY_DIR_NAME,))
    inner_git = booley_dir_parts.LEFTOVER_GIT.under(booley_dir)
    if _has_entry(inner_git):
        err(
            f"{inner_git} is present, and Booley never deletes `.booley/.git` "
            "automatically (even when it has no commits). Inspect it, then "
            f"remove {inner_git} manually and rerun."
        )
        ctx.record("scaffold", "err", "inner git repository present")
        return None
    return _HiddenFootprint(exclude_entries)


def _remove_hidden_footprint(ctx: InitContext, footprint: _HiddenFootprint) -> bool:
    """Remove stray ``/.booley`` exclusions; report the change."""
    try:
        if footprint.exclude_entries:
            remove_git_excludes(ctx.project_root, footprint.exclude_entries)
            ok("removed /.booley from git info/exclude")
    except OSError as exc:
        err(f"could not remove the hidden layout: {exc}; fix it and rerun the scaffold")
        ctx.record("scaffold", "err", "hidden layout removal failed")
        return False
    return True


def _report_hidden_footprint(footprint: _HiddenFootprint) -> None:
    if footprint.exclude_entries:
        warn("would remove /.booley from git info/exclude")


def _keep_agent_table(files: dict[str, str], existing_config: Path) -> None:
    """Append the plain-init ``[agent]`` table verbatim to the rendered booley.toml."""
    try:
        agent = tomlkit.parse(existing_config.read_text(encoding="utf-8")).get("agent")
    except (OSError, ValueError):
        return  # unreadable config was already refused by the input gate
    if agent is None:
        return
    # Re-emit as a real `[agent]` table: an inline `agent = {...}` or dotted
    # key appended after `[flows.fpga]` would land inside that table instead.
    agent_table = tomlkit.table()
    agent_table.update(agent)
    kept = tomlkit.document()
    kept["agent"] = agent_table
    files[f"{BOOLEY_DIR_NAME}/{booley_dir_parts.BOOLEY_TOML.pattern}"] += "\n" + kept.as_string()


# ---------------------------------------------------------------------------
# The init step
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _PreparedScaffold:
    """Everything the scaffold decided before touching the disk."""

    choices: ScaffoldChoices
    footprint: _HiddenFootprint
    plan: InitPlan


def _prepare_scaffold(ctx: InitContext, args) -> _PreparedScaffold | None:
    """Run every refusal in order; ``None`` means refused with nothing changed."""
    choices = gather_scaffold_choices(args)
    if choices is None:
        ctx.record("scaffold", "err", "invalid scaffold options")
        return None

    # Refusal gate: an existing design means this is a *porting* job.
    if not _scaffold_inputs_available(ctx):
        return None

    footprint = _inspect_hidden_footprint(ctx)
    if footprint is None:
        return None

    files = scaffold_files(choices)
    _keep_agent_table(
        files, booley_dir_parts.BOOLEY_TOML.under(ctx.project_root / BOOLEY_DIR_NAME)
    )

    plan = _plan_scaffold_files(ctx, files)
    if plan.blockers:
        for action in plan.blockers:
            err(f"scaffold would replace user-owned path {action.path}")
        ctx.record("scaffold", "err", "filesystem ownership conflict")
        return None
    return _PreparedScaffold(choices, footprint, plan)


def step_scaffold(ctx: InitContext, args) -> bool:
    """Write the starter project from the resolved choices.

    Returns True when init should proceed to the regular steps; False aborts
    the run (refusal or invalid answers) after recording an err result.
    Refusals all precede the first destructive step, so a refused run changes
    nothing.
    """

    ctx.step_banner("scaffold a new IP from scratch")

    prepared = _prepare_scaffold(ctx, args)
    if prepared is None:
        return False
    choices, footprint, plan = prepared.choices, prepared.footprint, prepared.plan

    if ctx.check_only:
        pending = [
            action for action in plan.actions if action.mutation is not FilesystemMutation.NONE
        ]
        for action in pending:
            warn(f"would write {action.path.relative_to(ctx.project_root).as_posix()}")
        _report_hidden_footprint(footprint)
        ctx.record("scaffold", "warn", f"would write {len(pending)} file(s)")
        return True

    if footprint.present and not _remove_hidden_footprint(ctx, footprint):
        return False
    if not _apply_scaffold_files(ctx, plan) or not _publish_scaffold_origin(ctx):
        return False

    lint_summary = "verilator+verible" if choices.style_lint else choices.lint_eda_tool
    summary = (
        f"sim={choices.sim_eda_tool}/{choices.tb_style} lint={lint_summary} "
        f"asic={'on' if choices.asic else 'off'} "
        f"synth_mode={choices.synth_mode if choices.asic else 'disabled'} "
        f"fpga={choices.fpga_part or 'off'}"
    )
    info(f"scaffolded '{choices.name}' ({summary})")
    if choices.fpga_part:
        warn(
            "fpga needs a registered and granted Vivado installation; "
            "the scaffolded XDC has no board pins"
        )
    info("commit the scaffolded files — doctor flags .core-referenced files a clone would lack")
    info("`/booley-setup new` runs the Doctor gate in the container; then replace")
    info(f"  {choices.name} (try a sim run of test 'reset' on target 'sim_{choices.name}' first).")
    ctx.record("scaffold", "ok", summary)
    return True


def _publish_scaffold_origin(ctx: InitContext) -> bool:
    try:
        record_scaffold_origin(
            booley_dir_parts.BOOLEY_TOML.under(ctx.project_root / BOOLEY_DIR_NAME)
        )
    except OSError as exc:
        err(f"could not record successful scaffold origin: {exc}")
        ctx.record("scaffold", "err", str(exc))
        return False
    return True
