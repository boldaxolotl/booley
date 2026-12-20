"""``booley setup scan``: print Project Setup candidates from a Git repository.

The scan is read-only. It reads the files ``git ls-files`` reports as tracked or
untracked and not ignored, outside any Booley Directory. It reads no symlink and
nothing outside the repository.
It opens only filelists, build and flow scripts, ``.core`` files, Verilog and
SystemVerilog sources, Python requirement files, and the top-level
``.gitmodules``, each at most :data:`MAX_READ_BYTES` long. It reports what the
files say, with no resolution and no confidence verdict.

Output is one JSON object. ``path`` is relative to the repository top with ``/``
separators, ``line`` starts at 1, and lists are sorted by ``(path, line)``
(``targets`` and ``filesets`` by line)::

    {
      "cores": [{"path", "line", "vlnv",
                 "targets": [{"name", "line", "flow", "tool", "toplevel"}],
                 "filesets": [{"name", "line", "files"}]}],
      "unreadable_cores": [{"path", "error"}],
      "filelists": [{"path", "line", "entries"}],
      "include_dirs": [{"dir", "path", "line"}],
      "hdl_sources": {"<suffix>": <count>},
      "eda_tools": [{"tool", "path", "line"}],
      "native_synthesis": [{"tool", "path", "line"}],
      "toplevels": [{"name", "source", "path", "line"}],
      "skipped": [{"path", "bytes"}],
      "testbenches": [{"flavor", "path", "line"}],
      "sentinels": [{"kind", "text", "path", "line"}],
      "python_requirements": [{"path", "line"}],
      "submodules": [{"dir", "path", "line"}],
      "firmware": [{"name", "source", "path", "line"}]
    }

An ``eda_tools`` item's ``tool`` is the word as written: a tool name, or a
synthesis command (``synth_design``, ``synth_ip``, or ``synth*`` in a ``.ys``
file). ``native_synthesis`` repeats the items that name a synthesis tool or
command. ``cores`` are those core discovery finds, so none from build trees or
``FUSESOC_IGNORE`` trees.
``skipped`` lists files that would be opened but are too large or unreadable.
A core's ``line`` is that of its ``name`` key; a key the file does not spell out
(inherited through ``<<:``) takes the line of its parent key, or 1.

``testbenches`` lists each file once per ``flavor``, at its first signal:
``cocotb`` or ``pytest`` for a Python line that imports it, ``hdl`` for a
Verilog or SystemVerilog line with ``$finish`` or ``run_test(`` outside
comments and strings.
``sentinels`` are the string literals outside comments of ``hdl`` testbenches
that name a ``pass``, ``fail``, or ``timeout``, as written; a string naming
several is listed once per kind.
``python_requirements`` are ``*requirements*.txt`` files, at their first
requirement line or line 1, and ``pyproject.toml`` files with a key or table
named ``*dependencies`` or ``dependency-groups``, at the first one or line 1.
``submodules`` are the ``path`` entries of ``.gitmodules``.
``firmware`` lists each ``$readmemh`` or ``$readmemb`` call (``source``) with its
file argument as written (``name``), and each outermost ``firmware``, ``fw``,
``sw``, ``software``, ``rom``, or ``bootrom`` directory holding firmware sources
or memory images (``source`` ``directory``), at line 1 of its first such file.
"""

from __future__ import annotations

import json
import os
import re
import stat
import sys
import tomllib
from collections import Counter
from collections.abc import Callable, Mapping
from functools import partial
from pathlib import Path, PurePosixPath
from typing import Any, cast

import yaml
from fusesoc.utils import YamlLoader

from booley.core.booley_dir import BOOLEY_DIR_NAME
from booley.core.boundary import as_dict
from booley.fusesoc import core_discovery
from booley.harness.setup import scaffold
from booley.runtime.project_repositories import git_ls_files, run_git
from booley.targets.domain import FuseSocError

MAX_READ_BYTES = 1024 * 1024

_FILELIST_SUFFIXES = frozenset({".f", ".vc", ".flist"})
_MAKEFILE_NAMES = frozenset({"Makefile", "makefile", "GNUmakefile"})
_MAKEFILE_SUFFIXES = frozenset({".mk", ".mak"})
_SCRIPT_SUFFIXES = _MAKEFILE_SUFFIXES | {".sh", ".bash", ".tcl", ".do", ".ys", ".py"}

_SYNTHESIS_TOOLS = ("yosys", "openroad", "vivado", "dc_shell", "genus")
_SYNTHESIS_COMMANDS = ("synth_design", "synth_ip")
_SYNTHESIS_PREFIXES = (*_SYNTHESIS_TOOLS, "synth")
_EDA_TOOLS = ("verilator", "iverilog", "vcs", "xrun", "xcelium", "vsim", "vlog", "qrun", "questa")
_EDA_WORD = re.compile(rf"\b({'|'.join(_EDA_TOOLS + _SYNTHESIS_TOOLS + _SYNTHESIS_COMMANDS)})\b")
# A Yosys script's synthesis commands, which need no tool name beside them.
_YOSYS_SYNTH = re.compile(r"(?:^|;)\s*(synth(?:_\w+)?)\b")

# One argument as written: $(VAR) and ${VAR} stay whole; quotes and brackets end it.
_VALUE = r"(?:\$\([^()\s]*\)|\$\{[^{}\s]*\}|[^\s\"';,()\[\]{}\\#])+"
# The value in double quotes, single quotes, or bare (one group each). A quoted
# value starts like a path, so a list such as ["-I", dir] yields nothing.
_ARGUMENT = rf"""(?:"([^"'\s,)\]][^"]*)"|'([^"'\s,)\]][^']*)'|({_VALUE}))"""
_INCDIR = re.compile(rf"\+incdir\+{_ARGUMENT}")
_DASH_I = re.compile(rf"(?<![\w-])-I\s*{_ARGUMENT}")
_TOP_FLAGS = tuple(
    (source, re.compile(rf"(?<![\w-]){source}{separator}(?!-){_ARGUMENT}"))
    for source, separator in (
        ("--top-module", r"(?:\s+|=)"),
        ("--top", r"(?:\s+|=)"),
        ("-top", r"\s+"),
    )
)
_IVERILOG_TOP = re.compile(rf"(?<![\w-])-s\s+(?!-){_ARGUMENT}")
_VERILOG_SUFFIXES = frozenset({".v", ".sv", ".vh", ".svh"})
# A string literal (group 1, so that it is kept) or a comment. The closing quote
# is optional, so an unterminated string is consumed once and never rescanned.
_VERILOG_COMMENT = re.compile(r'("(?:[^"\\\n]|\\.)*"?)|//[^\n]*|/\*.*?(?:\*/|\Z)', re.DOTALL)
# Group 1 is the content, group 2 the closing quote, empty when unterminated.
_STRING = re.compile(r'"((?:[^"\\\n]|\\.)*)("?)', re.DOTALL)
_HDL_TESTBENCH = re.compile(r"\$finish\b|\brun_test\s*\(")
_READMEM = re.compile(r"\$(readmem[hb])\s*\(")
_DELIMITER = re.compile(r"[(){},;]")
# The longest first argument of a memory load that is looked for.
_MAX_ARGUMENT = 1000
_QUOTED = re.compile(r'"([^"]*)"')
_PYTHON_TESTBENCH = re.compile(r"^\s*(?:from\s+(cocotb|pytest)\b|import\s+([^#;]+))")
_TESTBENCH_MODULES = frozenset({"cocotb", "pytest"})
# No letter before the word, so TEST_FAILED counts and bypass does not.
_SENTINEL_KINDS = tuple(
    (kind, re.compile(rf"(?<![a-z])(?:{words})", re.IGNORECASE))
    for kind, words in (
        ("fail", "fail|error|mismatch|fatal"),
        ("pass", "pass(?:ed|es|ing)?(?![a-z])|success"),
        ("timeout", r"time[\s_-]*out|timed[\s_-]+out|watchdog"),
    )
)
# The line declaring dependencies: a key or table header whose last or an
# inner part is *dependencies or dependency-groups.
_DEPENDENCIES_KEY = re.compile(
    r"""^\s*(?:\[{1,2}\s*)?(?:["']?[\w-]+["']?\s*\.\s*)*["']?(?:[\w-]*-)?"""
    r"""(?:dependencies|dependency-groups)["']?\s*[\].=]"""
)
# A Git config value: double-quoted or bare, before an optional # or ; comment.
_SUBMODULE_PATH = re.compile(
    r'^\s*path\s*=\s*(?:"([^"]*)"\s*(?:[#;].*)?$|([^#;]*))', re.IGNORECASE
)
_FIRMWARE_DIRS = frozenset({"firmware", "fw", "sw", "software", "rom", "bootrom"})
_FIRMWARE_SUFFIXES = frozenset(
    {".c", ".s", ".asm", ".ld", ".hex", ".mem", ".bin", ".elf", ".vmem"}
)
_MAKE_TOP = re.compile(
    rf"^\s*(?:(?:export|override)\s+)?(TOPLEVEL|TOP|TOP_MODULE)\s*(?:[:?]?=)\s*{_ARGUMENT}"
)


class SetupScanError(Exception):
    """The directory has no Git repository the scan can read."""


class _Scan:
    """The evidence collected from one repository."""

    def __init__(self, top: Path) -> None:
        self.top = top
        self.cores: list[dict[str, object]] = []
        self.unreadable_cores: list[dict[str, object]] = []
        self.filelists: list[dict[str, object]] = []
        self.include_dirs: set[tuple[str, int, str]] = set()
        self.eda_tools: set[tuple[str, int, str]] = set()
        self.toplevels: set[tuple[str, int, str, str]] = set()
        self.skipped: dict[str, int] = {}
        self.testbenches: set[tuple[str, int, str]] = set()
        self.sentinels: set[tuple[str, int, str, str]] = set()
        self.python_requirements: list[dict[str, object]] = []
        self.submodules: set[tuple[str, int, str]] = set()
        self.memory_loads: set[tuple[str, int, str, str]] = set()
        self.firmware_dirs: dict[str, str] = {}

    def read(self, path: str) -> str | None:
        """The text of *path*, or ``None``: it is gone, or it is listed as skipped."""
        file = self.top / path
        try:
            size = file.lstat().st_size
        except OSError:
            return None
        if size <= MAX_READ_BYTES:
            try:
                with file.open("rb") as handle:
                    # One byte over the cap shows a file that grew since lstat.
                    data = handle.read(MAX_READ_BYTES + 1)
            except FileNotFoundError:
                return None
            except OSError:
                pass
            else:
                if len(data) <= MAX_READ_BYTES:
                    return data.decode("utf-8", errors="replace")
                size = len(data)
        self.skipped[path] = size
        return None

    def filelist(self, path: str, text: str) -> None:
        entries: list[int] = []
        for number, raw in enumerate(text.split("\n"), 1):
            line = raw.strip()
            if not line or line.startswith(("//", "#")):
                continue
            self._include_flags(path, number, line, dash_i=True)
            if not line.startswith(("-", "+")):
                entries.append(number)
        first = entries[0] if entries else 1
        self.filelists.append({"path": path, "line": first, "entries": len(entries)})

    def script(self, path: str, text: str, *, makefile: bool) -> None:
        yosys = path.lower().endswith(".ys")
        for number, line in enumerate(text.split("\n"), 1):
            words = set(_EDA_WORD.findall(line))
            if yosys:
                words.update(_YOSYS_SYNTH.findall(line))
            self.eda_tools.update((path, number, word) for word in words)
            self._include_flags(path, number, line, dash_i=bool(words))
            for source, pattern in _TOP_FLAGS:
                self._tops(path, number, source, _arguments(pattern, line))
            if "iverilog" in words:
                self._tops(path, number, "-s", _arguments(_IVERILOG_TOP, line))
            if makefile and (assigned := _MAKE_TOP.match(line)):
                self._tops(path, number, assigned[1], ["".join(assigned.groups("")[1:])])

    def _include_flags(self, path: str, number: int, line: str, *, dash_i: bool) -> None:
        groups = _arguments(_INCDIR, line)
        found = [part for group in groups for part in group.split("+") if part]
        if dash_i:
            found += _arguments(_DASH_I, line)
        self.include_dirs.update((path, number, directory) for directory in found)

    def _tops(self, path: str, number: int, source: str, names: list[str]) -> None:
        self.toplevels.update((path, number, name, source) for name in names)

    def python(self, path: str, text: str) -> None:
        firsts: dict[str, int] = {}
        for number, line in enumerate(text.removeprefix("\ufeff").split("\n"), 1):
            if found := _PYTHON_TESTBENCH.match(line):
                for module in _imported_modules(found):
                    firsts.setdefault(module, number)
        self.testbenches.update((path, line, flavor) for flavor, line in firsts.items())

    def hdl(self, path: str, text: str) -> None:
        code = _VERILOG_COMMENT.sub(_blank_comment, text)
        # The same text without its strings, offset for offset.
        bare = _STRING.sub(_blank_string, code)
        for match in _READMEM.finditer(bare):
            argument = _first_argument(code, bare, match.end())
            if quoted := _QUOTED.fullmatch(argument):
                argument = quoted[1]
            if argument:
                number = code.count("\n", 0, match.start()) + 1
                self.memory_loads.add((path, number, argument, f"${match[1]}"))
        signals = enumerate(bare.split("\n"), 1)
        first = next((number for number, line in signals if _HDL_TESTBENCH.search(line)), None)
        if first is None:
            return
        self.testbenches.add((path, first, "hdl"))
        for number, line in enumerate(code.split("\n"), 1):
            for string, closed in _STRING.findall(line):
                if not closed:
                    continue
                # An escape such as \n would otherwise run into the next word.
                words = re.sub(r"\\.", " ", string)
                self.sentinels.update(
                    (path, number, kind, string)
                    for kind, pattern in _SENTINEL_KINDS
                    if pattern.search(words)
                )

    def requirements(self, path: str, text: str) -> None:
        lines = enumerate(text.removeprefix("\ufeff").split("\n"), 1)
        stripped = ((number, line.strip()) for number, line in lines)
        first = next(
            (number for number, line in stripped if line and not line.startswith(("#", "-"))), 1
        )
        self.python_requirements.append({"path": path, "line": first})

    def pyproject(self, path: str, text: str) -> None:
        text = text.removeprefix("\ufeff")
        lines = enumerate(text.split("\n"), 1)
        number = next((number for number, line in lines if _DEPENDENCIES_KEY.match(line)), None)
        try:
            declared = _declares_dependencies(tomllib.loads(text))
        except (ValueError, RecursionError):
            # Not TOML that can be read: the line is all the evidence there is.
            declared = number is not None
        if declared:
            self.python_requirements.append({"path": path, "line": number or 1})

    def gitmodules(self, path: str, text: str) -> None:
        for number, line in enumerate(text.split("\n"), 1):
            found = _SUBMODULE_PATH.match(line)
            if found and (directory := "".join(found.groups("")).strip()):
                self.submodules.add((path, number, directory))

    def firmware_file(self, path: str) -> None:
        """Note the firmware or ROM directory holding *path*, by name only."""
        name = PurePosixPath(path)
        if name.suffix.lower() not in _FIRMWARE_SUFFIXES:
            return
        for index, part in enumerate(name.parts[:-1]):
            if part.lower() in _FIRMWARE_DIRS:
                self.firmware_dirs.setdefault("/".join(name.parts[: index + 1]), path)
                return

    def _firmware(self) -> list[dict[str, object]]:
        directories = {
            (first, 1, directory, "directory") for directory, first in self.firmware_dirs.items()
        }
        return [
            {"name": name, "source": source, "path": path, "line": line}
            for path, line, name, source in sorted(self.memory_loads | directories)
        ]

    def core(self, path: str) -> None:
        text = self.read(path)
        if text is None:
            return
        try:
            document = core_discovery.read_core(self.top / path)
        except FuseSocError as exc:
            self.unreadable_cores.append({"path": path, "error": str(exc)})
            return
        # FuseSoC's choice of loader: libyaml accepts tabs the Python parser rejects.
        root = yaml.compose(text, Loader=YamlLoader)
        vlnv = document.get("name")
        self.cores.append(
            {
                "path": path,
                "line": _key_line(root, "name", default=1),
                "vlnv": vlnv if isinstance(vlnv, str) else "",
                "targets": self._targets(path, document, root),
                "filesets": self._filesets(path, document, root),
            }
        )

    def _targets(
        self, path: str, document: dict[str, Any], root: yaml.Node | None
    ) -> list[dict[str, object]]:
        parent = _key_line(root, "targets", default=1)
        node = _child(root, "targets")
        found: list[tuple[int, str, dict[str, object]]] = []
        for key in as_dict(document.get("targets")) or {}:
            name = str(key)
            line = _key_line(node, name, default=parent)
            toplevel = core_discovery.core_target_toplevel(document, key)
            if toplevel:
                self.toplevels.add((path, line, toplevel, "core"))
            target: dict[str, object] = {
                "name": name,
                "line": line,
                "flow": core_discovery.core_target_flow(document, key),
                "tool": core_discovery.core_target_eda_tool(document, key),
                "toplevel": toplevel,
            }
            found.append((line, name, target))
        return [target for _, _, target in sorted(found, key=lambda item: item[:2])]

    def _filesets(
        self, path: str, document: dict[str, Any], root: yaml.Node | None
    ) -> list[dict[str, object]]:
        parent = _key_line(root, "filesets", default=1)
        node = _child(root, "filesets")
        found: list[tuple[int, str, int]] = []
        for key, fileset in (as_dict(document.get("filesets")) or {}).items():
            name = str(key)
            line = _key_line(node, name, default=parent)
            listed = (as_dict(fileset) or {}).get("files")
            files = cast("list[object]", listed) if isinstance(listed, list) else []
            found.append((line, name, len(files)))
            for entry in files:
                for attributes in (as_dict(entry) or {}).values():
                    directory = (as_dict(attributes) or {}).get("include_path")
                    if isinstance(directory, str):
                        self.include_dirs.add((path, line, directory))
        return [
            {"name": name, "line": line, "files": count} for line, name, count in sorted(found)
        ]

    def document(self, hdl_sources: Mapping[str, int]) -> dict[str, object]:
        tools = [
            {"tool": tool, "path": path, "line": line}
            for path, line, tool in sorted(self.eda_tools)
        ]
        return {
            "cores": sorted(self.cores, key=lambda core: str(core["path"])),
            "unreadable_cores": sorted(self.unreadable_cores, key=lambda core: str(core["path"])),
            "filelists": self.filelists,
            "include_dirs": [
                {"dir": directory, "path": path, "line": line}
                for path, line, directory in sorted(self.include_dirs)
            ],
            "hdl_sources": dict(sorted(hdl_sources.items())),
            "eda_tools": tools,
            "native_synthesis": [
                item for item in tools if str(item["tool"]).startswith(_SYNTHESIS_PREFIXES)
            ],
            "toplevels": [
                {"name": name, "source": source, "path": path, "line": line}
                for path, line, name, source in sorted(self.toplevels)
            ],
            "skipped": [
                {"path": path, "bytes": size} for path, size in sorted(self.skipped.items())
            ],
            "testbenches": [
                {"flavor": flavor, "path": path, "line": line}
                for path, line, flavor in sorted(self.testbenches)
            ],
            "sentinels": [
                {"kind": kind, "text": text, "path": path, "line": line}
                for path, line, kind, text in sorted(self.sentinels)
            ],
            "python_requirements": self.python_requirements,
            "submodules": [
                {"dir": directory, "path": path, "line": line}
                for path, line, directory in sorted(self.submodules)
            ],
            "firmware": self._firmware(),
        }


def _arguments(pattern: re.Pattern[str], line: str) -> list[str]:
    """Each match's value, whichever of the quoted or bare groups holds it."""
    return ["".join(match.groups("")) for match in pattern.finditer(line)]


def _blank_comment(match: re.Match[str]) -> str:
    """A string literal as it is; a comment as its line breaks."""
    return match[1] or " " + "\n" * match[0].count("\n")


def _blank_string(match: re.Match[str]) -> str:
    """A string literal as spaces of its length, keeping its line breaks."""
    return "\n".join(" " * len(part) for part in match[0].split("\n"))


def _first_argument(code: str, bare: str, start: int) -> str:
    """The first argument of a call whose ``(`` ends at *start*, or ``""``.

    *bare* is *code* with its strings blanked, so no delimiter is read from one.
    """
    depth = 0
    for found in _DELIMITER.finditer(bare, start, start + _MAX_ARGUMENT):
        delimiter = found[0]
        if delimiter == "," and depth == 0:
            return code[start : found.start()].strip()
        if delimiter in "({":
            depth += 1
        elif delimiter in ")}":
            depth -= 1
        if depth < 0 or delimiter == ";":
            break
    return ""


def _imported_modules(found: re.Match[str]) -> list[str]:
    """The testbench packages a ``_PYTHON_TESTBENCH`` line imports."""
    if found[1]:
        return [found[1]]
    names = (part.split()[0].split(".")[0] for part in found[2].split(",") if part.split())
    return [name for name in names if name in _TESTBENCH_MODULES]


def _declares_dependencies(table: Mapping[str, object]) -> bool:
    """Whether a TOML table holds a dependency key or table at any depth."""
    return any(
        key == "dependency-groups"
        or key.endswith("dependencies")
        or (isinstance(value, dict) and _declares_dependencies(cast("dict[str, object]", value)))
        for key, value in table.items()
    )


def _entry(node: yaml.Node | None, name: str) -> tuple[yaml.Node, yaml.Node] | None:
    """The last literal ``name:`` pair of a YAML mapping node, as the loader keeps it."""
    if not isinstance(node, yaml.MappingNode):
        return None
    pairs = cast("list[tuple[yaml.Node, yaml.Node]]", node.value)
    for key, value in reversed(pairs):
        if isinstance(key, yaml.ScalarNode) and key.value == name:
            return key, value
    return None


def _child(node: yaml.Node | None, name: str) -> yaml.Node | None:
    found = _entry(node, name)
    return None if found is None else found[1]


def _key_line(node: yaml.Node | None, name: str, *, default: int) -> int:
    found = _entry(node, name)
    return default if found is None else found[0].start_mark.line + 1


def _repository_top(start: Path) -> Path:
    result = run_git(start, "rev-parse", "--show-toplevel")
    if result.returncode != 0:
        raise SetupScanError(
            f"booley setup scan needs a Git repository: {start} is not inside one "
            f"(git: {result.stderr.strip()})"
        )
    return Path(result.stdout.rstrip("\r\n"))


def _is_own_file(file: Path, real_top: Path) -> bool:
    """A regular file inside the repository, reached through no symlink out of it."""
    try:
        mode = file.lstat().st_mode
    except OSError:
        return False
    return stat.S_ISREG(mode) and Path(os.path.realpath(file)).is_relative_to(real_top)


def _repository_files(top: Path) -> list[str]:
    listed = git_ls_files(top, ["--cached", "--others", "--exclude-standard"], [])
    if listed is None:
        raise SetupScanError(f"booley setup scan cannot list the files of {top} with git")
    real_top = Path(os.path.realpath(top))
    return [
        path
        for path in sorted(set(listed))
        if BOOLEY_DIR_NAME not in PurePosixPath(path).parts[:-1]
        and _is_own_file(top / path, real_top)
    ]


def _scan_file(scan: _Scan, path: str) -> None:
    """Read *path* and collect its evidence, if its name makes it one the scan opens."""
    name = PurePosixPath(path)
    suffix = name.suffix.lower()
    makefile = name.name in _MAKEFILE_NAMES or suffix in _MAKEFILE_SUFFIXES
    handle: Callable[[str, str], None]
    if suffix in _FILELIST_SUFFIXES:
        handle = scan.filelist
    elif makefile or suffix in _SCRIPT_SUFFIXES:
        handle = partial(scan.script, makefile=makefile)
    elif suffix in _VERILOG_SUFFIXES:
        handle = scan.hdl
    elif name.name == "pyproject.toml":
        handle = scan.pyproject
    elif suffix == ".txt" and "requirements" in name.name.lower():
        handle = scan.requirements
    elif path == ".gitmodules":
        handle = scan.gitmodules
    else:
        return
    if (text := scan.read(path)) is None:
        return
    handle(path, text)
    if suffix == ".py":
        scan.python(path, text)


def scan_repository(start: Path) -> dict[str, object]:
    """The candidates of the Git repository holding *start*; writes nothing."""
    top = _repository_top(start)
    files = _repository_files(top)
    scan = _Scan(top)
    hdl_sources: Counter[str] = Counter()
    for path in files:
        name = PurePosixPath(path)
        suffix = name.suffix.lower()
        if suffix in scaffold.RTL_SUFFIXES:
            hdl_sources[suffix] += 1
        scan.firmware_file(path)
        _scan_file(scan, path)
    listed = set(files)
    for core_file in core_discovery.discover_cores(top):
        path = core_file.relative_to(top).as_posix()
        if path in listed:
            scan.core(path)
    return scan.document(hdl_sources)


def run(start: Path) -> int:
    """Print the scan of the repository holding *start* as JSON; return the exit code."""
    try:
        document = scan_repository(start)
    except SetupScanError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(document, indent=2))
    return 0
