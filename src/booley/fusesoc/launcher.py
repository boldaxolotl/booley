"""Run FuseSoC with Stealth core filesets rooted at the Project Root (ADR 0099).

FuseSoC resolves a local core's fileset paths against the directory of its ``.core``
file. A Stealth core lives in the Booley Directory but names files of the Project, so
this launcher gives every local core under the Stealth core root the Project Root as
its fileset root and leaves its core root alone. Booley runs it by path as
``python -P launcher.py --stealth-core-root=R --project-root=P <fusesoc arguments>``;
see ``launcher_command``. The ``=`` form makes a plain FuseSoC reject the options as
unrecognized arguments instead of reading their values as a subcommand.

The launcher imports only FuseSoC, the standard library, and its sibling
``simplesat_compat.py`` by path: it runs where ``booley`` cannot be imported (a Measured
Commit's environment, a checkout-run preflight).

A third leading option, ``--option-patch=JSON`` (``OptionPatch``), edits the resolved build
description of this one run: tool options to add or remove, and extra files. It needs no roots.

A fourth, ``--ignored-dirs-file=PATH``, names a JSON file mapping a library root to the real
paths its walk must prune (the directories Booley's core library plan ignores);
``IgnoringCoreManager`` adds them to the user's FuseSoC configuration ``ignored_dirs``. It needs
no roots either. A file, because the list can outgrow one command-line argument: Booley writes
it outside the Project Root and deletes it after the run.
"""

from __future__ import annotations

import argparse
import functools
import importlib.util
import json
import os
import sys
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any


# Coverage measures the booley package by module name, and a script runs as __main__;
# tests/test_simplesat_compat.py runs this path in a child process.
def _install_simplesat_compat() -> None:  # pragma: no cover - subprocess entry-point
    """Load the sibling ``simplesat_compat`` by path: run as a script, booley may be absent."""
    path = Path(__file__).with_name("simplesat_compat.py")
    spec = importlib.util.spec_from_file_location("_booley_simplesat_compat", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.install()


# Imported as booley.fusesoc.launcher, the package has already installed it (#7146).
if __name__ == "__main__":  # pragma: no cover - subprocess entry-point
    _install_simplesat_compat()

# Below the install: fusesoc.coremanager imports simplesat (#7146).
import fusesoc.coremanager
import fusesoc.edalizer
import fusesoc.fusesoc
from fusesoc.coremanager import CoreDB, CoreManager

LAUNCHER = Path(__file__).resolve()

_LEADING = ("--stealth-core-root=", "--project-root=", "--option-patch=", "--ignored-dirs-file=")


@dataclass(frozen=True)
class PatchFile:
    """A file the patch adds to the build description, by absolute path."""

    name: str
    file_type: str
    include_path: str | None = None  # an absolute directory: the file is an include file

    def entry(self) -> dict[str, Any]:
        """The EDAM ``files`` entry; ``include_path`` is what Edalize reads for include files."""
        entry: dict[str, Any] = {
            "name": self.name,
            "file_type": self.file_type,
            "is_include_file": self.include_path is not None,
        }
        if self.include_path is not None:
            entry["include_path"] = self.include_path
        return entry


def _option_lists(edam: Mapping[str, Any]) -> dict[str, Any] | None:
    """The tool's option mapping in *edam*, by CAPI2's rule: flow API, else the sole tool."""
    flow_options = edam.get("flow_options") or {}
    if "tool" in flow_options:
        return flow_options
    tool_options = edam.get("tool_options") or {}
    return next(iter(tool_options.values())) if len(tool_options) == 1 else None


def _strings(value: object) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):  # pyright: ignore[reportUnknownVariableType]
        raise ValueError("expected a list of strings")
    return tuple(value)  # pyright: ignore[reportUnknownArgumentType]


@dataclass(frozen=True)
class OptionPatch:
    """Tool options to add or remove and files to add in one run's resolved build description."""

    add_options: Mapping[str, tuple[str, ...]]
    remove_options: Mapping[str, tuple[str, ...]]
    files: tuple[PatchFile, ...]

    def adding_file(self, path: Path, file_type: str, *, include: bool = False) -> OptionPatch:
        """This patch, also adding the file at the absolute *path*.

        With *include* it is an include file whose include directory is its folder.
        """
        include_path = str(path.parent) if include else None
        return replace(self, files=(*self.files, PatchFile(str(path), file_type, include_path)))

    def to_json(self) -> str:
        """The canonical form: the only one that crosses the process boundary or is keyed."""
        document = {
            "add_options": {k: list(v) for k, v in self.add_options.items()},
            "remove_options": {k: list(v) for k, v in self.remove_options.items()},
            "files": [{k: v for k, v in vars(f).items() if v is not None} for f in self.files],
        }
        return json.dumps(document, sort_keys=True, separators=(",", ":"))

    @classmethod
    def from_json(cls, text: str) -> OptionPatch:
        """Parse :meth:`to_json`'s form; anything else raises ``ValueError``."""
        try:
            document = json.loads(text)
            if set(document) != {"add_options", "remove_options", "files"}:
                raise ValueError("wrong keys")
            files = tuple(PatchFile(**f) for f in document["files"])
            add, remove = (
                {str(k): _strings(v) for k, v in document[name].items()}
                for name in ("add_options", "remove_options")
            )
            for f in files:
                _strings([f.name, f.file_type, *([f.include_path] if f.include_path else [])])
                if not all(Path(x).is_absolute() for x in (f.name, f.include_path or f.name)):
                    raise ValueError(f"{f.name} is not absolute")
        except (TypeError, AttributeError, KeyError, ValueError) as exc:
            raise ValueError(f"malformed option patch: {exc}") from exc
        return cls(add, remove, files)

    def apply(self, edam: dict[str, Any]) -> None:
        """Edit *edam*: remove, then add, options; then append the files."""
        options = _option_lists(edam)
        if options is None:
            raise RuntimeError("option patch: the build description has no single tool to patch")
        for key, values in self.remove_options.items():
            options[key] = [v for v in options.get(key, []) if v not in values]
        for key, values in self.add_options.items():
            options[key] = [*options.get(key, []), *values]
        edam.setdefault("files", []).extend(f.entry() for f in self.files)

    def unconfirmed(self, edam: Mapping[str, Any]) -> list[str]:
        """What *edam* lacks of this patch: missing additions, surviving removals, absent files."""
        options = _option_lists(edam)
        if options is None:
            return ["the build description has no single tool to patch"]
        problems = [
            f"{key} lacks {value}"
            for key, values in self.add_options.items()
            for value in values
            if value not in options.get(key, [])
        ]
        problems += [
            f"{key} still has {value}"
            for key, values in self.remove_options.items()
            for value in values
            if value in options.get(key, []) and value not in self.add_options.get(key, ())
        ]
        listed = edam.get("files") or []
        problems += [
            f"no file {f.name}"
            for f in self.files
            if not any(f.entry().items() <= entry.items() for entry in listed)
        ]
        return problems


def ignored_dirs_document(ignored_dirs: Mapping[Path, Collection[str]]) -> str | None:
    """Return the ``--ignored-dirs-file`` JSON for *ignored_dirs*, or ``None`` if nothing is pruned."""
    # Every root is listed, even with nothing to prune: a root is exempt from an enclosing one's set.
    pruned = {str(root): sorted(dirs) for root, dirs in ignored_dirs.items()}
    if not any(pruned.values()):
        return None
    return json.dumps(pruned, sort_keys=True, separators=(",", ":"))


def launcher_options(
    *,
    stealth_core_root: Path | None = None,
    project_root: Path | None = None,
    option_patch: OptionPatch | None = None,
    ignored_dirs_file: Path | None = None,
) -> list[str]:
    """Return the leading options in the ``--option=value`` form the launcher parses."""
    options: list[str] = []
    if stealth_core_root is not None and project_root is not None:
        options += [f"--stealth-core-root={stealth_core_root}", f"--project-root={project_root}"]
    if option_patch is not None:
        options.append(f"--option-patch={option_patch.to_json()}")
    if ignored_dirs_file is not None:
        options.append(f"--ignored-dirs-file={ignored_dirs_file}")
    return options


def launcher_command(
    *,
    stealth_core_root: Path | None = None,
    project_root: Path | None = None,
    option_patch: OptionPatch | None = None,
    ignored_dirs_file: Path | None = None,
) -> list[str]:
    """Return the command that runs FuseSoC through this launcher; append FuseSoC's arguments."""
    return [
        sys.executable,
        "-P",
        str(LAUNCHER),
        *launcher_options(
            stealth_core_root=stealth_core_root,
            project_root=project_root,
            option_patch=option_patch,
            ignored_dirs_file=ignored_dirs_file,
        ),
    ]


class PatchedEdalizer(fusesoc.edalizer.Edalizer):
    """FuseSoC's Edalizer, applying the option patch after its own EDAM filters."""

    def __init__(self, *args: Any, option_patch: OptionPatch, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._option_patch = option_patch

    def apply_filters(self, global_filters: Sequence[str]) -> None:
        super().apply_filters(global_filters)
        self._option_patch.apply(self.edam)


# Mirror booley.fusesoc.projected_core_cleanup's constants: this file imports no Booley.
_PROJECTED_CORE_PREFIX = ".booley-projected-"
_PROJECTION_MARKER = b"# Booley stealth core projection: "


def _is_owned_projection(path: Path) -> bool:
    """Whether *path* is a copy older Booley versions wrote: that name, then the marker line."""
    if not path.name.startswith(_PROJECTED_CORE_PREFIX):
        return False
    try:
        with path.open("rb") as stream:
            stream.readline()
            return stream.readline().startswith(_PROJECTION_MARKER)
    except OSError:
        return False


class StealthCoreDB(CoreDB):
    """A core database that roots local Stealth cores' filesets at the Project Root."""

    def __init__(self, *, stealth_core_root: Path, project_root: Path) -> None:
        super().__init__()
        self._stealth_stat = Path(stealth_core_root).stat()
        self._project_root = os.path.realpath(project_root)
        self._stealth_names: set[str] = set()

    def add(self, core: Any, library: Any) -> None:
        if _is_owned_projection(Path(str(core.core_file))):
            return  # a copy older Booley versions left in the Project Root; never a core
        stealth = core.provider is None and self._under_stealth_core_root(core.core_file)
        if stealth:
            core.files_root = self._project_root
            self._stealth_names.add(str(core.name))
        elif str(core.name) in self._stealth_names:
            return  # a Stealth core is never replaced by a core of the same name elsewhere
        super().add(core, library)

    def _under_stealth_core_root(self, core_file: str | Path) -> bool:
        # Directory identity, not spelling: a case-insensitive file system names one
        # directory several ways, and a symlink names another.
        # The core file's real path: a symlink under the root that leaves it is outside.
        for parent in Path(os.path.realpath(core_file)).parents:
            if os.path.samestat(parent.stat(), self._stealth_stat):
                return True
        return False


class IgnoringCoreManager(CoreManager):
    """A core manager that prunes each library's walk by Booley's ignored directories.

    The closest mapped root containing a library's location picks the set, so a Stealth core
    root is never pruned by the Project root's set. The configuration's ``ignored_dirs`` stay.
    """

    def __init__(
        self, *args: Any, ignored_dirs: Mapping[str, frozenset[str]], **kwargs: Any
    ) -> None:
        super().__init__(*args, **kwargs)
        self._ignored_by_root = ignored_dirs

    def add_library(self, library: Any, ignored_dirs: Collection[str]) -> None:
        location = os.path.realpath(Path(library.location).expanduser())
        root = max(
            (r for r in self._ignored_by_root if _is_within(location, r)), key=len, default=None
        )
        # Outside every mapped root, only a symlink target a root's walk prunes still applies.
        pruned = (
            self._ignored_by_root[root]
            if root is not None
            else frozenset().union(*self._ignored_by_root.values())
        )
        if location not in self._ignored_by_root and any(_is_within(location, p) for p in pruned):
            return  # a library rooted in a pruned directory would load the copy first
        super().add_library(
            library, [*ignored_dirs, *pruned] if root is not None else ignored_dirs
        )


def _is_within(path: str, root: str) -> bool:
    """Whether the real *path* is *root* or below it."""
    path, root = os.path.normcase(path), os.path.normcase(root)
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


def _ignored_dirs_file_option(
    parser: argparse.ArgumentParser, path: Path
) -> dict[str, frozenset[str]]:
    """Read ``--ignored-dirs-file``: an object of absolute library roots to absolute path lists."""
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(document, dict):
            raise ValueError("not an object")
        mapping: dict[str, frozenset[str]] = {}
        for root, dirs in document.items():  # pyright: ignore[reportUnknownVariableType]
            paths = _strings(dirs)
            if not all(Path(p).is_absolute() for p in (root, *paths)):
                raise ValueError("paths must be absolute")
            mapping[os.path.realpath(root)] = frozenset(os.path.realpath(p) for p in paths)
    except OSError as exc:
        parser.error(f"cannot read --ignored-dirs-file {path}: {exc.strerror or exc}")
    except ValueError as exc:  # JSONDecodeError and UnicodeDecodeError are ValueErrors
        parser.error(f"malformed --ignored-dirs-file {path}: {exc}")
    return mapping


def main(argv: Sequence[str]) -> None:
    """Run FuseSoC's command line, *argv* being the leading options and then FuseSoC's."""
    parser = argparse.ArgumentParser(prog="fusesoc", allow_abbrev=False, add_help=False)
    parser.add_argument("--stealth-core-root", type=Path)
    parser.add_argument("--project-root", type=Path)
    parser.add_argument("--option-patch")
    parser.add_argument("--ignored-dirs-file", type=Path)
    leading = 0
    while leading < len(argv) and argv[leading].startswith(_LEADING):
        leading += 1
    options = parser.parse_args(list(argv[:leading]))
    roots = (options.stealth_core_root, options.project_root)
    if (roots[0] is None) != (roots[1] is None):
        parser.error("--stealth-core-root and --project-root go together")
    for flag, root in zip(("--stealth-core-root", "--project-root"), roots, strict=True):
        if root is not None and not root.is_dir():
            parser.error(f"{flag} is not a directory: {root}")
    if roots[0] is not None:
        fusesoc.coremanager.CoreDB = functools.partial(
            StealthCoreDB, stealth_core_root=roots[0], project_root=roots[1]
        )
    if options.option_patch is not None:
        try:
            patch = OptionPatch.from_json(options.option_patch)
        except ValueError as exc:
            parser.error(str(exc))
        fusesoc.fusesoc.Edalizer = functools.partial(PatchedEdalizer, option_patch=patch)
    if options.ignored_dirs_file is not None:
        ignored = _ignored_dirs_file_option(parser, options.ignored_dirs_file)
        fusesoc.fusesoc.CoreManager = functools.partial(IgnoringCoreManager, ignored_dirs=ignored)
    sys.argv = ["fusesoc", *argv[leading:]]
    from fusesoc.main import main as run_fusesoc  # late: importing it takes over SIGINT

    run_fusesoc()


if __name__ == "__main__":
    main(sys.argv[1:])
