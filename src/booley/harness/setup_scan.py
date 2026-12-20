"""``booley setup scan``: print Project Setup candidates from a Git repository.

The scan is read-only. It reads the files ``git ls-files`` reports as tracked or
untracked and not ignored, outside any Booley Directory. It reads no symlink and
nothing outside the repository.
It opens only filelists, build and flow scripts, and ``.core`` files, each at
most :data:`MAX_READ_BYTES` long. It reports what the files say, with no
resolution and no confidence verdict.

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
      "skipped": [{"path", "bytes"}]
    }

``native_synthesis`` repeats the ``eda_tools`` items that name a synthesis tool.
``skipped`` lists files that would be opened but are too large or unreadable.
A core's ``line`` is that of its ``name`` key; a key the file does not spell out
(inherited through ``<<:``) takes the line of its parent key, or 1.
"""

from __future__ import annotations

import json
import os
import re
import stat
import sys
from collections import Counter
from collections.abc import Mapping
from pathlib import Path, PurePosixPath
from typing import Any, cast

import yaml

from booley.core.booley_dir import BOOLEY_DIR_NAME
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
_EDA_TOOLS = ("verilator", "iverilog", "vcs", "xrun", "xcelium", "vsim", "vlog", "qrun", "questa")
_EDA_WORD = re.compile(rf"\b({'|'.join(_EDA_TOOLS + _SYNTHESIS_TOOLS)})\b")

# One argument as written: $(VAR) and ${VAR} stay whole; quotes and brackets end it.
_VALUE = r"(?:\$\([^()\s]*\)|\$\{[^{}\s]*\}|[^\s\"';,()\[\]{}\\#])+"
_INCDIR = re.compile(rf"\+incdir\+({_VALUE})")
_DASH_I = re.compile(rf"(?<![\w-])-I\s*({_VALUE})")
_TOP_FLAGS = tuple(
    (source, re.compile(rf"(?<![\w-]){source}{separator}(?!-)({_VALUE})"))
    for source, separator in (
        ("--top-module", r"(?:\s+|=)"),
        ("--top", r"(?:\s+|=)"),
        ("-top", r"\s+"),
    )
)
_IVERILOG_TOP = re.compile(rf"(?<![\w-])-s\s+(?!-)({_VALUE})")
_MAKE_TOP = re.compile(
    rf"^\s*(?:(?:export|override)\s+)?(TOPLEVEL|TOP|TOP_MODULE)\s*(?:[:?]?=)\s*({_VALUE})"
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

    def read(self, path: str) -> str | None:
        """The text of *path*, or ``None`` after listing it as skipped."""
        file = self.top / path
        size = file.lstat().st_size
        if size <= MAX_READ_BYTES:
            try:
                return file.read_bytes().decode("utf-8", errors="replace")
            except OSError:
                pass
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
        for number, line in enumerate(text.split("\n"), 1):
            words = set(_EDA_WORD.findall(line))
            self.eda_tools.update((path, number, word) for word in words)
            self._include_flags(path, number, line, dash_i=bool(words))
            for source, pattern in _TOP_FLAGS:
                self._tops(path, number, source, pattern.findall(line))
            if "iverilog" in words:
                self._tops(path, number, "-s", _IVERILOG_TOP.findall(line))
            if makefile and (assigned := _MAKE_TOP.match(line)):
                self._tops(path, number, assigned[1], [assigned[2]])

    def _include_flags(self, path: str, number: int, line: str, *, dash_i: bool) -> None:
        found = [part for group in _INCDIR.findall(line) for part in group.split("+") if part]
        if dash_i:
            found += _DASH_I.findall(line)
        self.include_dirs.update((path, number, directory) for directory in found)

    def _tops(self, path: str, number: int, source: str, names: list[str]) -> None:
        self.toplevels.update((path, number, name, source) for name in names)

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
        loader = yaml.CSafeLoader if hasattr(yaml, "CSafeLoader") else yaml.SafeLoader
        root = yaml.compose(text, Loader=loader)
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
        for key in _mapping(document.get("targets")):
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
        for key, fileset in _mapping(document.get("filesets")).items():
            name = str(key)
            line = _key_line(node, name, default=parent)
            listed = _mapping(fileset).get("files")
            files = cast("list[object]", listed) if isinstance(listed, list) else []
            found.append((line, name, len(files)))
            for entry in files:
                for attributes in _mapping(entry).values():
                    directory = _mapping(attributes).get("include_path")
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
            "native_synthesis": [item for item in tools if item["tool"] in _SYNTHESIS_TOOLS],
            "toplevels": [
                {"name": name, "source": source, "path": path, "line": line}
                for path, line, name, source in sorted(self.toplevels)
            ],
            "skipped": [
                {"path": path, "bytes": size} for path, size in sorted(self.skipped.items())
            ],
        }


def _mapping(value: object) -> Mapping[Any, Any]:
    return cast("Mapping[Any, Any]", value) if isinstance(value, Mapping) else {}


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
        makefile = name.name in _MAKEFILE_NAMES or suffix in _MAKEFILE_SUFFIXES
        filelist = suffix in _FILELIST_SUFFIXES
        if not (filelist or makefile or suffix in _SCRIPT_SUFFIXES):
            continue
        if (text := scan.read(path)) is None:
            continue
        if filelist:
            scan.filelist(path, text)
        else:
            scan.script(path, text, makefile=makefile)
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
