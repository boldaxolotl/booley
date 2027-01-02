"""The Yosys and nextpnr implementation of :class:`~booley.flows.fpga.tool_set.FpgaToolSet`."""

from __future__ import annotations

import logging
import re
import shlex
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any

from booley.core.boundary import BoundaryError
from booley.core.directories import make_directories
from booley.evidence.measurement_runs import UNKNOWN_VERSION, probe_tool_version
from booley.flows import synth_waivers, yosys_frontend
from booley.flows.base import SubprocessResult
from booley.flows.implementation_profiles import DEFAULT_PPA_PROFILE
from booley.flows.source_paths import ProjectSourcePaths
from booley.fusesoc import core_discovery, target_setup
from booley.targets.domain import TargetHandle

from ... import build_cache
from ...metrics import FpgaMetrics
from ...recipe import ResolvedFpgaRecipe, requested_ppa_profile, require_part
from ...tool_set import FpgaBuild
from . import outcome, structural

logger = logging.getLogger(__name__)

# LFE5UM-45F-7BG381C: device, speed grade, package, temperature grade.
_PART_RE = re.compile(
    r"LFE5(?P<device>U-12|UM?-(?:25|45|85)|UM5G-(?:25|45|85)(?=F-8))F-(?P<speed>[678])"
    r"(?P<package>[A-Z]{2}\d{3})[CI]"
)
# The packages nextpnr-ecp5 0.11.1 accepts per device size, as the part number spells them.
_PACKAGES = {
    "12": ("BG256", "BG381", "MG285", "TG144"),
    "25": ("BG256", "BG381", "MG285", "TG144"),
    "45": ("BG256", "BG381", "BG554", "MG285", "TG144"),
    "85": ("BG381", "BG554", "BG756", "MG285"),
}
_FAMILY_OPTIONS = {"U": "--", "UM": "--um-", "UM5G": "--um5g-"}
_PACKAGE_OPTIONS = {"BG": "CABGA", "MG": "CSFBGA", "TG": "TQFP"}
# iCE40UP5K-SG48ITR: device, package, temperature grade, reel. An iCE40 Ultra is an iCE5LP4K.
_ICE40_PART_RE = re.compile(
    r"ICE40(?P<device>[A-Z]+\d+K?)-(?P<package>[A-Z]+\d+)I?(?:TR\w*)?", re.ASCII
)
_1K = "CB81 CB121 CB132 CM36 CM49 CM81 CM121 QN84 SWG16 TQ144 VQ100"
_4K = "BG121 CB132 CM81 CM121 CM225 TQ144"
_8K = "BG121 CB132 CM81 CM121 CM225 CT256"
# The packages nextpnr-ice40 0.11.1 accepts per device.
_ICE40_PACKAGES = {"LP384": "CM36 CM49 QN32", "UP3K": "SG48 UWG30", "UP5K": "SG48 UWG30"}
_ICE40_PACKAGES |= {"LP1K": _1K, "HX1K": _1K, "LP4K": _4K, "HX4K": _4K, "LP8K": _8K, "HX8K": _8K}
_ICE40_PACKAGES |= dict.fromkeys(("U1K", "U2K", "U4K"), "SG48")
_SCRIPT = "build.sh"
# The ``read_slang`` options known to name no file or folder the key would miss.
_KEYED_SLANG_OPTIONS = frozenset({"--single-unit"})
# A clock constraint nextpnr applies: ASCII spaces only, and nothing after the unit.
_FREQUENCY_RE = re.compile(
    r'\s*FREQUENCY\s+(?:PORT|NET)\s+(?:"[^"\s]+"|[^"\s]+)\s+[0-9.]+\s+(?i:[KM]?HZ)\s*', re.ASCII
)
# A command that asks for a clock, also one glued to a command without a semicolon.
_CLOCK_COMMAND_RE = re.compile(
    r"^\W*(?:FREQUENCY|PERIOD)|(?:FREQUENCY|PERIOD)\s+(?:PORT|NET)\b", re.IGNORECASE
)
# The one number nextpnr reads as it is written.
_MHZ_RE = re.compile(rb"\d+\.?\d*|\.\d+")
_TRAILING_CLOCK_RE = re.compile(rb"\bset_frequency\b", re.IGNORECASE)


def _is_ice40(part: str) -> bool:
    return part.upper().startswith("ICE")


def _device_options(part: str) -> list[str]:
    """nextpnr's options for *part*; refuse a part number it has no device for."""
    if match := _ICE40_PART_RE.fullmatch(part.upper().replace("ICE5LP", "ICE40U", 1)):
        device, package = match["device"], match["package"]
        if package in _ICE40_PACKAGES.get(device, "").split():
            package = "swg16tr" if package == "SWG16" else package.lower()
            return [f"--{device.lower()}", "--package", package]
    match = _PART_RE.fullmatch(part.upper())
    family, _, size = match["device"].partition("-") if match else ("", "", "")
    if match is None or match["package"] not in _PACKAGES[size]:
        raise ValueError(
            f"fpga: part {part!r} is not a device nextpnr supports; supported families: Lattice "
            "ECP5 (LFE5U, LFE5UM, LFE5UM5G), written in full, such as LFE5U-25F-6BG381C, and "
            "Lattice iCE40 (iCE40LP, iCE40HX, iCE40UP, iCE5LP), such as iCE40HX8K-CT256"
        )
    package = _PACKAGE_OPTIONS[match["package"][:2]] + match["package"][2:]
    return [f"{_FAMILY_OPTIONS[family]}{size}k", "--speed", match["speed"], "--package", package]


def _frontend(resolved: target_setup.ResolvedTarget, *, target: str) -> tuple[str, list[str]]:
    """The Target's RTL frontend and its extra ``read_slang`` options."""
    options, prefix = dict(resolved.flow_options), f"Target {target!r} flow_options"
    frontend = yosys_frontend.resolve_frontend(options, field=f"{prefix}.frontend")
    slang_options = yosys_frontend.resolve_slang_options(options, field=f"{prefix}.slang_options")
    return frontend or yosys_frontend.DEFAULT_FRONTEND, slang_options


def _misread_lpf(data: bytes) -> Iterator[str]:
    """The clock constraints in a form nextpnr skips, for most without a word."""
    # As nextpnr reads the file: it drops comments, then joins the lines.
    text = data.decode("utf-8", errors="replace")
    for command in re.sub(r"(?:#|//).*", "", text).replace("\n", "").split(";"):
        if _CLOCK_COMMAND_RE.search(command) and not _FREQUENCY_RE.fullmatch(command):
            yield command.strip()


def _misread_pcf(data: bytes) -> Iterator[str]:
    """The clock constraints nextpnr reads as another value or skips, for most without a word.

    It reads digits up to the first other character and ignores the words after the number.
    A period it cannot hold, in whole picoseconds and 32 bits, turns negative.
    """
    for line in data.split(b"\n"):
        command, *words = line.partition(b"#")[0].split() or [b""]
        if command != b"set_frequency":  # nextpnr ignores the words after another command
            misread = bool(_TRAILING_CLOCK_RE.search(b" ".join(words)))
        else:
            misread = not (
                len(words) in (2, 3)
                and _MHZ_RE.fullmatch(words[1])
                and 0.0005 <= float(words[1]) <= 1e6
                and b"".join(words[2:]).upper() in (b"", b"MHZ")
            )
        if misread:
            yield line.strip().decode("utf-8", errors="replace")


def _check_clock_constraints(path: Path, *, ice40: bool, target: str) -> None:
    """Refuse a clock constraint that nextpnr would misread or skip."""
    if ice40:
        found, does = _misread_pcf(path.read_bytes()), "misreads"
        advice = "write set_frequency <net> <MHz>, such as set_frequency clk 12.5"
    else:
        found, does = _misread_lpf(path.read_bytes()), "ignores"
        advice = "write FREQUENCY PORT or FREQUENCY NET, in capitals, with a unit and a semicolon"
    for command in found:
        raise ValueError(
            f"fpga: Target {target!r}: nextpnr {does} the clock constraint {command!r}; {advice}"
        )


def _may_read_a_memory_file(recipe: ResolvedFpgaRecipe) -> bool:
    """Whether a source has a ``$readmem``, or cannot be read to tell."""
    files = build_cache.reachable_files(recipe.resolved, recipe.reachable_dirs)
    try:
        return any(b"$readmem" in path.read_bytes() for path in files)
    except OSError:
        return True


def _reuse_key(
    recipe: ResolvedFpgaRecipe,
    scripts: Mapping[str, str],
    *,
    tools: tuple[str, ...],
    slang_options: list[str],
    synth_waiver_modules: tuple[str, ...],
) -> str:
    """The build-reuse key, or "" when an input of the build cannot be known."""
    versions = {tool: probe_tool_version(tool) for tool in tools}
    if UNKNOWN_VERSION in versions.values():
        reason = f"unknown tool version in {versions}"
    elif not _KEYED_SLANG_OPTIONS.issuperset(slang_options):
        reason = f"slang_options {slang_options} may name inputs outside the hashed folders"
    elif _may_read_a_memory_file(recipe):
        reason = "the design may read a memory file outside the hashed folders"
    else:
        return build_cache.input_fingerprint(
            recipe.resolved,
            scripts,
            tool={"name": "nextpnr", **versions},
            out_of_context=recipe.out_of_context,
            recipe_sha256=recipe.recipe_fingerprint,
            reachable_dirs=recipe.reachable_dirs,
            synth_waiver_modules=synth_waiver_modules,
        )
    logger.info("fpga build reuse declined for %s: %s", recipe.target, reason)
    return ""


@dataclass(frozen=True)
class NextpnrProfile:
    """One portable profile: a fixed placer seed and the options added to the tools' defaults."""

    name: str
    placer_seed: int = 1
    synth_options: tuple[str, ...] = ()  # of ``synth_ecp5``

    def as_dict(self) -> dict[str, Any]:
        mapping = {"placer_seed": self.placer_seed, "synth_options": list(self.synth_options)}
        return {"name": self.name, "adapter": "nextpnr", "mapping": mapping}


_MEASUREMENTS = "https://github.com/boldaxolotl/booley/issues/8306"
# The profiles whose options reached their goal on most designs of the ECP5 parity corpus.
_PROFILES = {
    "compact": NextpnrProfile("compact", synth_options=("-nowidelut",)),
    DEFAULT_PPA_PROFILE: NextpnrProfile(DEFAULT_PPA_PROFILE),
}


class NextpnrToolSet:
    """Yosys synthesis, then nextpnr place and route, for Lattice ECP5 and iCE40."""

    name = "nextpnr"
    display_name = "Yosys and nextpnr"
    licensed_tools: tuple[str, ...] = ()
    # A build without a known version of its nextpnr has no reuse key, which also declines it.
    reuse_tools: frozenset[str] = frozenset({"yosys"})
    top_comb_loop_note = ""
    unreported_metrics: Mapping[str, str] = MappingProxyType(
        {"whs_ns": "nextpnr reports no hold slack"}
    )

    def setup_options(self, handle: TargetHandle) -> Mapping[str, str]:
        """The ``arch`` Edalize's ``generic`` flow requires, from the part the Target writes."""
        if handle.flow != "generic":  # ``trellis`` fixes ``arch`` and refuses it as an argument
            return {}
        core = core_discovery.read_core(handle.core_file)
        part = core_discovery.core_target_flow_option(core, handle.name, "part")
        return {"arch": "ice40" if _is_ice40(str(part)) else "ecp5"}

    def device_inputs(
        self, resolved: target_setup.ResolvedTarget, *, target: str
    ) -> tuple[str, tuple[target_setup.ResolvedFile, ...]]:
        """Check the build mode, the part, the RTL frontend, then the mandatory constraints."""
        part = require_part(resolved.flow_options)
        ecp5 = part.upper().startswith("LFE5")
        if resolved.flow_options.get("out_of_context") is True and not ecp5:
            raise ValueError(
                f"fpga: Target {target!r}: the family of part {part!r} has no out-of-context mode "
                "in nextpnr; only Lattice ECP5 (LFE5U, LFE5UM, LFE5UM5G) has one"
            )
        _device_options(part)
        if _frontend(resolved, target=target)[0] == "verilog":
            yosys_frontend.refuse_systemverilog(resolved, target=target)
        ice40 = _is_ice40(part)
        file_type = "PCF" if ice40 else "LPF"
        if files := tuple(f for f in resolved.rtl_files if f.file_type.upper() == file_type):
            for file in files:
                path = file.absolute(resolved.build_root)
                _check_clock_constraints(path, ice40=ice40, target=target)
            return part, files
        holds = "set_frequency / set_io" if ice40 else "FREQUENCY / LOCATE COMP / IOBUF"
        raise ValueError(
            f"fpga: Target {target!r} has no FPGA constraints. Add a `file_type: {file_type}` "
            f"fileset ({holds}) to the Target."
        )

    def resolve_profile(
        self, flow_options: Mapping[str, Any], *, override: Any, target: str
    ) -> NextpnrProfile:
        name = requested_ppa_profile(flow_options, override=override, target=target)
        if name != DEFAULT_PPA_PROFILE and _is_ice40(require_part(flow_options)):
            raise BoundaryError(
                f"fpga: Target {target!r}: ppa_profile {name!r} is not measured for iCE40; use "
                f"{DEFAULT_PPA_PROFILE!r}"
            )
        if name not in _PROFILES:
            raise BoundaryError(
                f"fpga: Target {target!r}: ppa_profile {name!r} is not available for nextpnr: no "
                f"measured setting reached its goal on most designs ({_MEASUREMENTS}); use "
                f"{' or '.join(map(repr, _PROFILES))}"
            )
        return _PROFILES[name]

    def planned_command(self, work_root: str) -> tuple[str, ...]:
        return ("sh", f"{work_root}/{_SCRIPT}")

    def prepare(
        self,
        recipe: ResolvedFpgaRecipe,
        *,
        work_dir: Path,
        work_root: Path,
        synth_waiver_modules: tuple[str, ...],
    ) -> FpgaBuild:
        make_directories(work_root)
        frontend, slang_options = _frontend(recipe.resolved, target=recipe.target)
        sources = [source.path for source in recipe.sources]
        inputs, inc_dirs = yosys_frontend.yosys_inputs(
            work_root,
            frontend=frontend,
            sources=sources,
            inc_dirs=recipe.include_dirs,
            defines=recipe.defines,
        )
        ice40 = _is_ice40(recipe.part)
        defer = ice40 and frontend != "slang"
        read_rtl = yosys_frontend.rtl_frontend_commands(
            inputs,
            recipe.top,
            frontend=frontend,
            inc_dirs=inc_dirs,
            defines=list(recipe.defines),
            params=recipe.vlogparams,
            slang_options=slang_options,
            keep_hierarchy=frontend == "slang"
            and not yosys_frontend.slang_hierarchy_options(slang_options),
            defer=defer,
        )
        mapping = recipe.ppa_profile.as_dict()["mapping"]
        synth = structural.synth_commands(
            recipe.top,
            ice40=ice40,
            modules=synth_waiver_modules,
            frontend=frontend,
            netlist=outcome.NETLIST,
            options=mapping["synth_options"],
        )
        # So a source may instantiate a primitive of the family, such as a PLL. Deferred RTL
        # meets the cells that synth_ice40 reads.
        cells = "+/ice40/cells_sim.v" if ice40 else "+/ecp5/cells_sim.v +/ecp5/cells_bb.v"
        read_cells = f"read_verilog -lib -specify {cells}"
        yosys_script = "\n".join([*([] if defer else [read_cells]), read_rtl, *synth, ""])
        (work_root / "synth.ys").write_text(yosys_script, encoding="utf-8", newline="\n")
        check_scripts = structural.write_scripts(work_root, ice40=ice40)
        run_script = ("-s", "synth.ys") if ice40 else ("-p", "script synth.ys")
        nextpnr, constraints = ("nextpnr-ice40", "pcf") if ice40 else ("nextpnr-ecp5", "lpf")
        commands = [
            # Between commands Yosys collects unused names, but not inside `script`, and nextpnr's
            # results depend on that. Each family runs in the way that equals its native builds.
            ["yosys", "-l", outcome.YOSYS_LOG, *run_script],
            ["yosys", "-q", "-s", structural.SCRIPT],
            [
                nextpnr,
                *_device_options(recipe.part),
                *("--json", outcome.NETLIST, "--report", outcome.REPORT),
                *("--log", outcome.NEXTPNR_LOG, "--seed", str(mapping["placer_seed"])),
                *(
                    arg
                    for path in recipe.constraint_files
                    for arg in (f"--{constraints}", str(path))
                ),
                f"--{constraints}-allow-unconstrained",
                "--timing-allow-fail",  # Booley judges the reported timing
                *(["--out-of-context"] if recipe.out_of_context else []),
            ],
        ]
        if frontend == "sv2v":
            transpile = yosys_frontend.sv2v_argv(
                sources,
                list(recipe.include_dirs),
                list(recipe.defines),
                yosys_frontend.SV2V_OUTPUT_NAME,
            )
            commands.insert(0, transpile)
        # A missing tool fails its own step below.
        probes = [
            ("yosys", f"yosys -V > {outcome.VERSIONS} 2>&1 || true"),
            (nextpnr, f"{nextpnr} --version >> {outcome.VERSIONS} 2>&1 || true"),
        ]
        steps = [*probes, *((command[0], shlex.join(command)) for command in commands)]
        steps[-1] = (steps[-1][0], f"{steps[-1][1]} {structural.ignore_loops()}")
        lines = [
            'set -e\ncd "$(dirname "$0")"',
            # The last marker names the step a failed run stopped in.
            *(f"echo 'BOOLEY_STAGE: {name}'\n{line}" for name, line in steps),
        ]
        build_script = "\n".join(lines) + "\n"
        (work_root / _SCRIPT).write_text(build_script, encoding="utf-8", newline="\n")
        command = self.planned_command(str(work_root))
        logs = (work_root / outcome.YOSYS_LOG, work_root / outcome.NEXTPNR_LOG)
        return FpgaBuild(
            work_dir=work_dir,
            work_root=work_root,
            command=command,
            fingerprint=_reuse_key(
                recipe,
                {"synth.ys": yosys_script, _SCRIPT: build_script, **check_scripts},
                synth_waiver_modules=synth_waiver_modules,
                tools=("yosys", nextpnr, *(("sv2v",) if frontend == "sv2v" else ())),
                slang_options=slang_options if frontend == "slang" else [],
            ),
            out_of_context=recipe.out_of_context,
            console_logs=logs,
            rtl_frontend=(
                frontend
                if frontend != "slang" or yosys_frontend.slang_keeps_instances(slang_options)
                else None
            ),
        )

    def run(
        self, build: FpgaBuild, execute: Callable[[list[str]], SubprocessResult]
    ) -> SubprocessResult:
        # What the run leaves is then its own, and a reused build keeps the last one's.
        for name in (*outcome.OUTPUTS, *structural.OUTPUTS):
            (build.work_root / name).unlink(missing_ok=True)
        with yosys_frontend.yosys_tmpdir() as directory:
            return execute(["env", f"TMPDIR={directory}", *build.command])

    def read_run(
        self, build: FpgaBuild, result: SubprocessResult, project_paths: ProjectSourcePaths
    ) -> tuple[FpgaMetrics, str]:
        return outcome.read_run(build, result, project_paths)

    def read_findings(
        self,
        build: FpgaBuild,
        *,
        min_mtime: float | None,  # noqa: ARG002 -- FpgaToolSet parameter
    ) -> tuple[synth_waivers.StructuralFinding, ...] | None:
        return structural.read_findings(build.work_root, build.rtl_frontend)

    def load_stored(self, build: FpgaBuild) -> FpgaMetrics | None:
        return outcome.load_stored(build)

    def store(
        self,
        build: FpgaBuild,
        *,
        min_mtime: float | None,  # noqa: ARG002 -- run() deletes every older output
        producer_evidence: dict[str, Any],
    ) -> None:
        build_cache.store(
            build.work_root,
            build.fingerprint,
            outcome.artifact_paths(build),
            producer_evidence=producer_evidence,
        )


NEXTPNR = NextpnrToolSet()
