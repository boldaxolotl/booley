"""Prove the complete input closure of a reusable Verilator Simulation build.

A retained Verilator image may replace a fresh build only when everything that
shaped it is known and unchanged. The proof has two halves:

* **Before the build** (phase-stable, part of the reuse key): every FuseSoC core
  (:func:`capture_core_closure`), the stock Edalize recipe and its include
  search directories (:func:`stock_verilator_recipe`), the pinned Sandbox Image
  plus resolved Verilator and C++ driver (``CXX``/``LINK``) paths and versions
  (:func:`verilator_identity`), and the build-relevant environment
  (:func:`build_environment_digest`).
* **After the build** (the read closure): every file Verilator and the C++
  compiler report having read, from ``<prefix>__ver.d`` and one ``-MMD``
  dependency file per object (:func:`collect_read_closure`). The closure is
  re-hashed before each reuse (:func:`verify_read_closure`). Generated
  makefiles must not read environment the key did not hash
  (:func:`unkeyed_build_environment`).

Every function here declines (returns ``None`` or raises
:class:`ReadClosureError`) rather than guessing: the cost of a false decline is
one rebuild, the cost of a false accept is a stale simulation.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

import yaml

from booley.core.boundary import as_dict, as_str
from booley.core.file_hash import file_sha256
from booley.fusesoc import fusesoc_registry

from .compiler_cache import RESERVED as COMPILER_CACHE_MANAGED

# Upper bound on files a read closure may name; a larger closure is not reused.
MAX_CLOSURE_FILES = 100_000
# A file outside the generation whose inode changed within this window before
# input capture (or later) may have changed while the compiler read it. The
# window absorbs coarse filesystem timestamps and network-filesystem clock
# skew. Such a build is only downgraded: a previously retained image stays
# selectable, and the next build, outside the window, is reusable again.
RACE_MARGIN_NS = 2_000_000_000
_SUBPROCESS_TIMEOUT_S = 10
SANDBOX_IMAGE_ID_ENV = "BOOLEY_SANDBOX_IMAGE_ID"

# Compiler drivers ``verilated.mk`` must assign.
_REQUIRED_TOOLS = ("CXX", "LINK")
_SUPPORTED_MAKE_OPERATORS = frozenset({"=", ":=", "?="})
# Search-path variables that can inject mutable headers, libraries, or compiler
# sub-programs invisible to depfiles and driver version strings.
_IDENTITY_DECLINING_ENVIRONMENT = frozenset(
    {
        "CPATH",
        "C_INCLUDE_PATH",
        "CPLUS_INCLUDE_PATH",
        "LIBRARY_PATH",
        "LD_LIBRARY_PATH",
        "COMPILER_PATH",
        "GCC_EXEC_PREFIX",
    }
)
# Environment names read by compilers, linkers, or the Verilator wrapper even
# when no Makefile references them.
_TOOLCHAIN_ENVIRONMENT = frozenset(
    {
        "PATH",
        "CC",
        "CXX",
        "LINK",
        "AR",
        "CFLAGS",
        "CXXFLAGS",
        "CPPFLAGS",
        "LDFLAGS",
        "LDLIBS",
        "LIBS",
        "LOADLIBES",
        "VPATH",
        "MAKEFILES",
        "GNUMAKEFLAGS",
        "CPATH",
        "C_INCLUDE_PATH",
        "CPLUS_INCLUDE_PATH",
        "LIBRARY_PATH",
        "LD_LIBRARY_PATH",
        "COMPILER_PATH",
        "GCC_EXEC_PREFIX",
        "SOURCE_DATE_EPOCH",
    }
)
# ``VK_``/``VM_`` and ``SC_`` are read by the makefiles Verilator generates.
_ENVIRONMENT_PREFIXES = ("VERILATOR", "SYSTEMC", "SC_", "VM_", "VK_", "USER_", "OPT")
_MAKE_REFERENCE = re.compile(r"\$[({]([A-Za-z_][A-Za-z0-9_]*)")
_MAKE_ASSIGNMENT = re.compile(
    r"^[ \t]*(?:(?:override|export|private)\s+)*([A-Za-z_][A-Za-z0-9_]*)\s*(?::{1,3}|[?+!])?=",
    re.MULTILINE,
)
_TOOL_ASSIGNMENT = re.compile(
    r"^[ \t]*((?:(?:override|export|private)\s+)*)([A-Z0-9_]+)[ \t]*((?::{1,3}|[?+!])?=)[ \t]*(.*?)[ \t]*$",
    re.MULTILINE,
)
# The two recipes the Edalize flow API writes for Verilator, and its stage rules.
_VERILATE_RECIPE = re.compile(r"\$\(EDALIZE_LAUNCHER\) verilator -f (\S+)")
_COMPILE_RECIPE = re.compile(r"\$\(EDALIZE_LAUNCHER\) make -f (\S+\.mk)((?: \S+)*)")
_STAGE_TARGETS = frozenset({"all", "pre_build", "post_build", "pre_run", "run", "post_run"})
_RULE = re.compile(r"([A-Za-z0-9_.+-]+):(?!=)")
_MAKE_OPTION = re.compile(r"-j[0-9]*|[A-Za-z_][A-Za-z0-9_]*=\S*")
# Make-option assignments that would swap a toolchain program unseen.
_TOOLCHAIN_OVERRIDE = re.compile(
    r"(?:^|\s)(?:CC|CXX|LINK|AR|RANLIB|PERL|PYTHON3|OBJCACHE|VERILATOR\w*)\s*[:?+]?="
)


class ReadClosureError(RuntimeError):
    """A build's read closure cannot be proven complete and safe."""


@dataclass(frozen=True)
class VerilatorIdentity:
    """Pre-build identity of the Sandbox Image, Verilator, and C++ drivers."""

    digest: str
    verilator_root: Path
    # Resolved ``verilator*`` binaries beside the wrapper or under ``root/bin``
    # so split installs satisfy depfile read-closure checks.
    tool_files: frozenset[Path] = frozenset()

    def allowed_roots(self, project_root: Path) -> tuple[Path, ...]:
        """Directories whose files a read closure may name by absolute path."""
        return (project_root.resolve(), self.verilator_root)

    def allows(self, path: Path, project_root: Path) -> bool:
        """Report whether a resolved absolute closure path is within policy."""
        return path in self.tool_files or any(
            path.is_relative_to(root) for root in self.allowed_roots(project_root)
        )

    def makefiles(self) -> tuple[Path, ...]:
        """The installation's makefiles (``verilated.mk`` and what it includes)."""
        return tuple(sorted((self.verilator_root / "include").glob("*.mk")))


def has_generated_core_behavior(core_data: object) -> bool:
    """Report core metadata that can produce inputs outside the staged closure."""
    if not isinstance(core_data, dict):
        return True
    if any(
        core_data.get(name) for name in ("generators", "generate", "scripts", "provider", "hooks")
    ):
        return True
    targets = core_data.get("targets", {})
    if not isinstance(targets, dict):
        return True
    return any(
        not isinstance(target, dict) or target.get("generate") or target.get("hooks")
        for target in targets.values()
    )


# --------------------------------------------------------------------------
# Pre-build identity
# --------------------------------------------------------------------------


def generation_neutral_core_path(core_file: Path, generation: Path) -> str | None:
    """Name a core of the build's generation without the generation id.

    A core written into the build's own generation lies inside *generation* and
    changes path with every build, so a reuse key names it
    ``<generation>/<path below it>``. Returns ``None`` for any other core, which
    keeps its own spelling. *core_file* is spelled as :func:`capture_core_closure`
    spells it.
    """
    resolved = generation.resolve()
    if not core_file.is_relative_to(resolved):
        return None
    return f"<generation>/{core_file.relative_to(resolved).as_posix()}"


def capture_core_closure(
    edam_path: Path, project_root: Path, generation: Path
) -> dict[str, str] | None:
    """Hash every resolved FuseSoC core, or decline when one is not provable.

    A core inside *generation* is recorded without
    the generation id, so an unchanged rebuild keeps the same record.

    Every Booley FuseSoC library root (Project, stealth cores) lives under the
    Project Root, so a core outside it declines.
    """
    try:
        edam = yaml.safe_load(edam_path.read_text(encoding="utf-8"))
        cores = edam.get("cores") if isinstance(edam, dict) else None
        if not isinstance(cores, dict) or not cores:
            return None
        root = project_root.resolve()
        closure: dict[str, str] = {}
        for name, core in sorted(cores.items(), key=lambda item: str(item[0])):
            if not isinstance(core, dict) or not isinstance(core.get("core_file"), str):
                return None
            # FuseSoC writes the path lexically: apply ``..`` before resolving links.
            core_file = Path(os.path.normpath(edam_path.parent / core["core_file"])).resolve()
            if not core_file.is_relative_to(root) or not core_file.is_file():
                return None
            if has_generated_core_behavior(fusesoc_registry.read_core(core_file)):
                return None
            relative = (
                generation_neutral_core_path(core_file, generation)
                or core_file.relative_to(root).as_posix()
            )
            closure[str(name)] = f"{relative}:{file_sha256(core_file)}"
        return closure
    except (OSError, UnicodeError, yaml.YAMLError, fusesoc_registry.FuseSocError):
        return None


def stock_verilator_recipe(build_root: Path) -> bool:
    """Accept only the stock Edalize flow recipe with contained search paths.

    Include lookups that *miss* never appear in a dependency file. Requiring
    every Verilog and C++ search directory and every library or object operand
    to live inside the generation keeps those lookups covered by the
    staged-input snapshot: a new file in a search directory is a new staged
    input and changes the key. Returns ``False`` for any other recipe.
    """
    try:
        recipe = _flow_recipe((build_root / "Makefile").read_text(encoding="utf-8"))
        if recipe is None:
            return False
        vc_name, make_options = recipe
        if any(
            _MAKE_OPTION.fullmatch(option) is None or _TOOLCHAIN_OVERRIDE.search(option)
            for option in make_options
        ):
            return False
        vc_path = Path(vc_name)
        if vc_path.is_absolute() or ".." in vc_path.parts:
            return False
        tokens = shlex.split((build_root / vc_path).read_text(encoding="utf-8"), comments=True)
    except (OSError, UnicodeError, ValueError):
        return False
    paths = _scan_vc_tokens(tokens)
    root = build_root.resolve()
    return paths is not None and all(
        (build_root / item).resolve().is_relative_to(root) for item in paths
    )


def _flow_recipe(text: str) -> tuple[str, list[str]] | None:
    """Return the ``.vc`` name and make options of a stock flow-API Makefile.

    The Edalize flow API writes phony stage rules (``pre_build``, ``run``...)
    plus exactly two recipes: Verilate the ``.vc`` into ``V<top>.mk``, then
    compile it. A recipe under a stage rule is a hook; any variable
    assignment, include, or extra recipe is a non-stock recipe.
    """
    vc_name: str | None = None
    make_options: list[str] | None = None
    target: str | None = None
    for line in text.splitlines():
        if line.startswith("\t"):
            command = line[1:].strip()
            verilate = _VERILATE_RECIPE.fullmatch(command)
            compile_ = _COMPILE_RECIPE.fullmatch(command)
            if target is None or target in _STAGE_TARGETS:
                return None
            if verilate and target.endswith(".mk") and vc_name is None:
                vc_name = verilate.group(1)
            elif compile_ and compile_.group(1) == f"{target}.mk" and make_options is None:
                make_options = compile_.group(2).split()
            else:
                return None
        elif line.strip() and not line.startswith("#"):
            rule = _RULE.match(line)
            if rule is None:
                return None
            target = rule.group(1)
    if vc_name is None or make_options is None:
        return None
    return vc_name, make_options


# Linked operands a ``.vc`` file may name directly.
_LINKED_OPERAND = re.compile(r".+\.(?:a|o|so(?:\.[0-9]+)*)")


def _scan_vc_tokens(tokens: list[str]) -> list[str] | None:
    """Collect every Verilog/C++ search path and linked operand, or decline."""
    paths: list[str] = []
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token in {"-f", "-F", "-v"}:
            return None  # nested option files and library files escape this scan
        if token.startswith("+incdir+"):
            paths += [item for item in token[len("+incdir+") :].split("+") if item]
        elif token in {"-y", "-I"} and index + 1 < len(tokens):
            index += 1
            paths.append(tokens[index])
        elif token.startswith("-I") and len(token) > 2:
            paths.append(token[2:])
        elif token in {"-CFLAGS", "-LDFLAGS"} and index + 1 < len(tokens):
            index += 1
            nested = _scan_compiler_flags(shlex.split(tokens[index]))
            if nested is None:
                return None
            paths += nested
        elif not token.startswith(("-", "+")) and _LINKED_OPERAND.fullmatch(token):
            paths.append(token)  # a library or object Verilator links
        index += 1
    return paths


def _scan_compiler_flags(flags: list[str]) -> list[str] | None:
    """Collect include/library directories and operands from compiler flags."""
    paths: list[str] = []
    index = 0
    for_next = {"-I", "-isystem", "-iquote", "-idirafter", "-L", "-include", "-l"}
    while index < len(flags):
        flag = flags[index]
        value: str | None = None
        if flag in for_next:
            if index + 1 >= len(flags):
                return None
            index += 1
            value = flags[index]
        elif flag.startswith(("-I", "-L", "-l")) and len(flag) > 2:
            flag, value = flag[:2], flag[2:]
        elif (
            flag.startswith(("-isystem", "-iquote", "-idirafter", "-include", "-Wl,"))
            or flag == "-Xlinker"
        ):
            return None  # glued/linker-passthrough spellings can hide search paths; decline
        elif not flag.startswith("-"):
            paths.append(flag)  # a library or object operand
        if value is not None:
            if flag == "-l":
                target = value[1:] if value.startswith(":") else value
                if "/" in target or "\\" in target or ".." in target:
                    paths.append(target)
            else:
                paths.append(value)
        index += 1
    return paths


def verilator_identity(environment: Mapping[str, str]) -> VerilatorIdentity | None:
    """Key Verilator reuse on the pinned Sandbox Image, Verilator, and C++ drivers."""
    sandbox_image_id = environment.get(SANDBOX_IMAGE_ID_ENV)
    if (
        not sandbox_image_id
        or not sandbox_image_id.strip()
        or any(environment.get(name) for name in _IDENTITY_DECLINING_ENVIRONMENT)
    ):
        return None
    try:
        located = _verilator_root(environment)
        if located is None:
            return None
        root, wrapper_found, wrapper_resolved = located
        verilator_version = _nonempty_version([wrapper_found, "--version"], environment)
        if verilator_version is None:
            return None
        verilated_mk = root / "include" / "verilated.mk"
        drivers_cmd = _verilated_mk_drivers(verilated_mk.read_text(encoding="utf-8"), environment)
        drivers = _probe_drivers(drivers_cmd, environment)
        if drivers is None:
            return None
        payload = {
            "schema": 2,
            "sandbox_image_id": sandbox_image_id,
            "verilator_root": str(root),
            "verilator_invoked": wrapper_found,
            "verilator_path": str(wrapper_resolved),
            "verilator_version": verilator_version,
            "drivers": drivers,
        }
        digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()
        tool_files = _verilator_tool_files(root, wrapper_found, wrapper_resolved)
        return VerilatorIdentity(digest, root, tool_files)
    except (OSError, UnicodeError, ValueError, subprocess.SubprocessError):
        return None


def _which(name: str, environment: Mapping[str, str]) -> tuple[str, Path] | None:
    """Resolve *name* on *environment*'s ``PATH``, declining relative paths."""
    has_sep = os.sep in name or (os.altsep is not None and os.altsep in name)
    candidate = Path(name)
    if (
        not name
        or name in {".", ".."}
        or ((has_sep or bool(candidate.drive)) and not candidate.is_absolute())
    ):
        return None
    if candidate.is_absolute():
        found = shutil.which(name)
        return (found, Path(found).resolve()) if found and Path(found).is_absolute() else None
    raw_path = environment.get("PATH", "")
    if not raw_path:
        return None
    for entry in raw_path.split(os.pathsep):
        if not entry or not Path(entry).is_absolute():
            return None
        found = shutil.which(name, path=entry)
        if found is not None:
            return (found, Path(found).resolve()) if Path(found).is_absolute() else None
    return None


def _verilator_root(environment: Mapping[str, str]) -> tuple[Path, str, Path] | None:
    """Resolve ``verilator`` on ``PATH`` and ask it for its installation root."""
    located = _which("verilator", environment)
    if located is None:
        return None
    wrapper_found, wrapper_resolved = located
    result = _run([wrapper_found, "--getenv", "VERILATOR_ROOT"], environment)
    if result is None:
        return None
    raw_root = result.strip()
    if not raw_root or not Path(raw_root).is_absolute():
        return None
    root = Path(raw_root).resolve()
    if not (root / "include" / "verilated.mk").is_file() or not (root / "bin").is_dir():
        return None
    return root, wrapper_found, wrapper_resolved


def _run(argv: list[str], environment: Mapping[str, str]) -> str | None:
    result = subprocess.run(
        argv,
        capture_output=True,
        text=True,
        timeout=_SUBPROCESS_TIMEOUT_S,
        check=False,
        env=dict(environment),
    )
    if result.returncode != 0:
        return None
    return result.stdout


def _nonempty_version(argv: list[str], environment: Mapping[str, str]) -> str | None:
    output = _run(argv, environment)
    if output is None:
        return None
    stripped = output.strip()
    return stripped or None


def _verilated_mk_drivers(text: str, environment: Mapping[str, str]) -> dict[str, list[str]]:
    """Return the ``CXX`` and ``LINK`` commands ``verilated.mk`` assigns."""
    drivers: dict[str, list[str]] = {}
    for match in _TOOL_ASSIGNMENT.finditer(text):
        qualifier, name, operator, value = match.groups()
        if name not in _REQUIRED_TOOLS:
            continue
        if qualifier or operator not in _SUPPORTED_MAKE_OPERATORS or name in drivers:
            raise ValueError(f"unsupported verilated.mk {name} assignment")
        if operator == "?=" and name == "CXX" and name not in environment:
            raise ValueError("verilated.mk CXX ?= inherits GNU Make's built-in CXX default")
        effective = environment[name] if operator == "?=" and name in environment else value
        command = [word for word in shlex.split(effective) if word != "ccache"]
        if not command or "$" in effective:
            raise ValueError(f"unsupported verilated.mk {name} assignment: {effective!r}")
        drivers[name] = command
    if set(drivers) != set(_REQUIRED_TOOLS):
        raise ValueError("verilated.mk does not name the C++ compiler and linker")
    return drivers


def _probe_drivers(
    drivers_cmd: Mapping[str, list[str]], environment: Mapping[str, str]
) -> dict[str, dict[str, object]] | None:
    """Resolve and probe ``CXX`` and ``LINK``, reusing identical driver commands."""
    probed: dict[str, dict[str, object]] = {}
    cached_cmd: list[str] | None = None
    cached_info: dict[str, object] | None = None
    for name in _REQUIRED_TOOLS:
        command = drivers_cmd[name]
        if cached_cmd == command and cached_info is not None:
            probed[name] = cached_info
            continue
        info = _driver_identity(command, environment)
        if info is None:
            return None
        probed[name] = info
        cached_cmd, cached_info = command, info
    return probed


def _driver_identity(
    command: list[str], environment: Mapping[str, str]
) -> dict[str, object] | None:
    """Resolve one C++ driver and probe its ``--version`` via its invoked path."""
    located = _which(command[0], environment)
    if located is None:
        return None
    found, resolved = located
    version = _nonempty_version([found, *command[1:], "--version"], environment)
    if version is None:
        return None
    return {"command": command, "invoked": found, "path": str(resolved), "version": version}


def _verilator_tool_files(
    root: Path, wrapper_found: str, wrapper_resolved: Path
) -> frozenset[Path]:
    """Collect resolved ``verilator*`` binaries beside the wrapper and in ``root/bin``."""
    directories = {Path(wrapper_found).parent, wrapper_resolved.parent, root / "bin"}
    files: set[Path] = set()
    for directory in directories:
        if directory.is_dir():
            files.update(path.resolve() for path in directory.glob("verilator*") if path.is_file())
    return frozenset(files)


def build_environment_digest(
    environment: Mapping[str, str], build_root: Path, identity: VerilatorIdentity
) -> str:
    """Hash only environment entries that can reach the Verilator build.

    Make imports every environment entry as a variable, so the relevant names
    are the ones the pre-build Makefile and the installation's makefiles
    reference or assign, plus toolchain names and Verilator's own prefixes.
    Names Booley's compiler cache manages are excluded: they live in the
    Target build environment, which the key hashes separately.
    """
    names = keyed_environment_names(build_root, identity)
    selected = {
        name: value
        for name, value in environment.items()
        if _is_keyed(name, names) and name not in COMPILER_CACHE_MANAGED
    }
    return hashlib.sha256(json.dumps(sorted(selected.items())).encode("utf-8")).hexdigest()


def keyed_environment_names(build_root: Path, identity: VerilatorIdentity) -> set[str]:
    """Environment names the key hashes, besides the prefixed families."""
    names = set(_TOOLCHAIN_ENVIRONMENT)
    for path in (build_root / "Makefile", *identity.makefiles()):
        names |= _make_variable_names(path.read_text(encoding="utf-8"))
    return names


def unkeyed_build_environment(
    build_root: Path, identity: VerilatorIdentity, environment: Mapping[str, str]
) -> list[str]:
    """Return set environment names generated makefiles read but the key skipped.

    The makefiles Verilator writes (``V<top>.mk`` and friends) do not exist
    when the key is computed. Any variable they reference or assign that is
    set in *environment* yet was not hashed could change the build unseen.
    """
    keyed = keyed_environment_names(build_root, identity)
    generated: set[str] = set()
    for path in sorted(build_root.glob("*.mk")):
        generated |= _make_variable_names(path.read_text(encoding="utf-8"))
    return sorted(
        name
        for name in generated
        if name in environment
        and not _is_keyed(name, keyed)
        and name not in COMPILER_CACHE_MANAGED
    )


def _make_variable_names(text: str) -> set[str]:
    return {*_MAKE_REFERENCE.findall(text), *_MAKE_ASSIGNMENT.findall(text)}


def _is_keyed(name: str, names: set[str]) -> bool:
    return name in names or name.startswith(_ENVIRONMENT_PREFIXES)


# --------------------------------------------------------------------------
# Post-build read closure
# --------------------------------------------------------------------------


def parse_depfile(text: str) -> list[str]:
    """Return the prerequisites of a Make dependency file.

    Handles backslash continuations, ``\\ `` escaped spaces, ``$$`` and the
    ``-MP`` phony header rules (targets without prerequisites). Raises
    :class:`ReadClosureError` for anything that is not a rule.
    """
    joined = re.sub(r"\\\r?\n", " ", text)
    prerequisites: list[str] = []
    for line in joined.splitlines():
        if not line.strip():
            continue
        match = re.search(r"(?<!\\):(?:\s|$)", line)
        if match is None:
            raise ReadClosureError(f"malformed dependency rule: {line[:200]!r}")
        prerequisites += _depfile_words(line[match.end() :])
    return prerequisites


def _depfile_words(text: str) -> list[str]:
    words: list[str] = []
    current: list[str] = []
    index = 0
    while index < len(text):
        char = text[index]
        if char == "\\" and index + 1 < len(text) and text[index + 1] in " #\\":
            current.append(text[index + 1])
            index += 2
            continue
        if char == "$" and text.startswith("$$", index):
            current.append("$")
            index += 2
            continue
        if char.isspace():
            if current:
                words.append("".join(current))
                current = []
        else:
            current.append(char)
        index += 1
    if current:
        words.append("".join(current))
    return words


def collect_read_closure(
    build_root: Path,
    work_root: Path,
    identity: VerilatorIdentity,
    project_root: Path,
    captured_ns: int,
) -> dict[str, str]:
    """Hash every file the Verilate and C++ steps of a fresh build read.

    Keys are ``work:<path relative to the generation>`` or ``abs:<path>``.
    Raises :class:`ReadClosureError` when the dependency evidence is missing,
    incomplete, or names a file outside the allowed roots, or when a file
    outside the generation changed at or after input capture.
    """
    try:
        depfiles = _expected_depfiles(build_root)
        names: set[Path] = set()
        for depfile in depfiles:
            for word in parse_depfile(depfile.read_text(encoding="utf-8")):
                names.add((build_root / word).resolve())
        if len(names) > MAX_CLOSURE_FILES:
            raise ReadClosureError(f"read closure exceeds {MAX_CLOSURE_FILES} files")
        closure: dict[str, str] = {}
        work = work_root.resolve()
        for path in sorted(names):
            key = _closure_key(path, work, identity, project_root)
            if key.startswith("abs:") and path.stat().st_ctime_ns >= captured_ns - RACE_MARGIN_NS:
                raise ReadClosureError(f"read-closure file changed around the build: {path}")
            closure[key] = file_sha256(path)
        return closure
    except (OSError, UnicodeError) as exc:
        raise ReadClosureError(f"cannot read build dependency evidence: {exc}") from exc


def _expected_depfiles(build_root: Path) -> list[Path]:
    """Return every depfile, requiring one Verilate depfile and one per object.

    Extra depfiles (precompiled-header rules, say) are parsed too: anything a
    build step reported reading belongs to the closure.
    """
    verilate = sorted(build_root.glob("*__ver.d"))
    if len(verilate) != 1:
        raise ReadClosureError(f"expected one Verilator dependency file, found {len(verilate)}")
    objects = sorted(build_root.glob("*.o"))
    if not objects:
        raise ReadClosureError("Verilator build produced no object files")
    depfiles = [path.with_suffix(".d") for path in objects]
    missing = [path.name for path in depfiles if not path.is_file()]
    if missing:
        raise ReadClosureError(f"object files lack dependency records: {missing[:5]}")
    return sorted(build_root.glob("*.d"))


def _closure_key(
    path: Path, work_root: Path, identity: VerilatorIdentity, project_root: Path
) -> str:
    """Classify one resolved closure path, rejecting anything uncontained."""
    if not path.is_file():
        raise ReadClosureError(f"read-closure entry is not a regular file: {path}")
    if path.is_relative_to(work_root):
        return "work:" + path.relative_to(work_root).as_posix()
    if identity.allows(path, project_root):
        return "abs:" + str(path)
    raise ReadClosureError(f"build read a file outside the allowed roots: {path}")


def verify_read_closure(
    raw: object, work_root: Path, identity: VerilatorIdentity, project_root: Path
) -> bool:
    """Re-hash a recorded read closure under the same path policy."""
    closure = as_dict(raw)
    if not closure or len(closure) > MAX_CLOSURE_FILES:
        return False
    work = work_root.resolve()
    try:
        for raw_key, digest in closure.items():
            key = as_str(raw_key)
            if key is None or as_str(digest) is None:
                return False
            path = _closure_path(key, work, identity, project_root)
            if path is None or file_sha256(path) != digest:
                return False
    except OSError:
        return False
    return True


def _closure_path(
    key: str, work_root: Path, identity: VerilatorIdentity, project_root: Path
) -> Path | None:
    kind, _, name = key.partition(":")
    if kind == "work":
        relative = Path(name)
        if not name or relative.is_absolute() or ".." in relative.parts:
            return None
        path = work_root / relative
    elif kind == "abs":
        path = Path(name)
        if not path.is_absolute() or ".." in path.parts:
            return None
    else:
        return None
    resolved = path.resolve()
    contained = resolved.is_relative_to(work_root) or (
        kind == "abs" and identity.allows(resolved, project_root)
    )
    if resolved != path or not contained or not resolved.is_file():
        return None
    return resolved


__all__ = [
    "MAX_CLOSURE_FILES",
    "RACE_MARGIN_NS",
    "SANDBOX_IMAGE_ID_ENV",
    "ReadClosureError",
    "VerilatorIdentity",
    "build_environment_digest",
    "capture_core_closure",
    "collect_read_closure",
    "generation_neutral_core_path",
    "has_generated_core_behavior",
    "keyed_environment_names",
    "parse_depfile",
    "stock_verilator_recipe",
    "unkeyed_build_environment",
    "verify_read_closure",
    "verilator_identity",
]
