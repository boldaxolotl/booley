"""Run FuseSoC for Booley: one run's option patch and ignored directories (ADR 0099).

``--option-patch=JSON`` (``OptionPatch``) edits the resolved build description of this one
run: tool options to add or remove, and extra files. Booley runs this launcher by path as
``python -P launcher.py --option-patch=JSON <fusesoc arguments>``; see ``launcher_command``.
The ``=`` form makes a plain FuseSoC reject the option as an unrecognized argument instead
of reading its value as a subcommand.

The launcher imports only FuseSoC, the standard library, and its sibling
``simplesat_compat.py`` by path: it runs where ``booley`` cannot be imported (a Measured
Commit's environment, a checkout-run preflight). Booley runs every FuseSoC command through it,
even without options: only the launcher loads simplesat on Python 3.15 (#7146).

A second leading option, ``--ignored-dirs-file=PATH``, names a JSON file mapping a library root
to the paths its walk must prune (the directories Booley's core library plan ignores);
``IgnoringCoreManager`` adds them to the user's FuseSoC configuration ``ignored_dirs``. It is a
file because the list can outgrow one command-line argument.
"""

from __future__ import annotations

import argparse
import functools
import importlib.util
import json
import logging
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
import fusesoc.edalizer
import fusesoc.fusesoc
from fusesoc.core import Core
from fusesoc.coremanager import CoreManager

logger = logging.getLogger("fusesoc.coremanager")

LAUNCHER = Path(__file__).resolve()

_LEADING = ("--option-patch=", "--ignored-dirs-file=")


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
    *, option_patch: OptionPatch | None = None, ignored_dirs_file: Path | None = None
) -> list[str]:
    """Return the leading options in the ``--option=value`` form the launcher parses."""
    options: list[str] = []
    if option_patch is not None:
        options.append(f"--option-patch={option_patch.to_json()}")
    if ignored_dirs_file is not None:
        options.append(f"--ignored-dirs-file={ignored_dirs_file}")
    return options


def launcher_command(
    *, option_patch: OptionPatch | None = None, ignored_dirs_file: Path | None = None
) -> list[str]:
    """Return the command that runs FuseSoC through this launcher; append FuseSoC's arguments."""
    return [
        sys.executable,
        "-P",
        str(LAUNCHER),
        *launcher_options(option_patch=option_patch, ignored_dirs_file=ignored_dirs_file),
    ]


class PatchedEdalizer(fusesoc.edalizer.Edalizer):
    """FuseSoC's Edalizer, applying the option patch after its own EDAM filters."""

    def __init__(self, *args: Any, option_patch: OptionPatch, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._option_patch = option_patch

    def apply_filters(self, global_filters: Sequence[str]) -> None:
        super().apply_filters(global_filters)
        self._option_patch.apply(self.edam)


class IgnoringCoreManager(CoreManager):
    """A core manager that prunes each library's walk by Booley's ignored directories.

    The closest mapped root containing a library's location picks the set; a library outside
    every mapped root, such as one above the Project Root, gets every root's set. The
    configuration's ``ignored_dirs`` stay.
    """

    def __init__(
        self, *args: Any, ignored_dirs: Mapping[str, frozenset[str]] | None = None, **kwargs: Any
    ) -> None:
        super().__init__(*args, **kwargs)
        self._ignored_by_root: Mapping[str, frozenset[str]] = ignored_dirs or {}

    def add_library(self, library: Any, ignored_dirs: Collection[str]) -> None:
        if not self._ignored_by_root:
            super().add_library(library, ignored_dirs)
            return
        raw = Path(library.location).expanduser().absolute()
        location = os.path.realpath(raw)
        root = max(
            (r for r in self._ignored_by_root if _is_within(location, r)), key=len, default=None
        )
        pruned = (
            self._ignored_by_root[root]
            if root is not None
            else frozenset().union(*self._ignored_by_root.values())
        )
        if (
            location not in self._ignored_by_root and any(_is_within(location, p) for p in pruned)
        ) or _traverses_ignored_path(raw, pruned):
            return  # a library rooted in a pruned directory would load the copy first
        super().add_library(library, [*ignored_dirs, *pruned])

    def find_cores(self, library: Any, ignored_dirs: Collection[str]) -> list[Any]:
        path = Path(library.location).expanduser()
        if not path.is_dir():
            raise OSError(f"{path} is not a directory")
        ignored = frozenset(os.path.normcase(_canonical_ignored_path(d)) for d in ignored_dirs)
        root_stat = path.stat()
        visited: set[tuple[int, int]] = {(root_stat.st_dev, root_stat.st_ino)}
        found_cores: list[Any] = []
        for walk_root, dirs, files in os.walk(path, followlinks=True):
            walk_path = Path(walk_root)
            root_real = Path(os.path.realpath(walk_path))
            if (
                "FUSESOC_IGNORE" in files
                or os.path.normcase(root_real) in ignored
                or os.path.normcase(_canonical_ignored_path(walk_path)) in ignored
            ):
                dirs.clear()
                continue
            dirs[:] = self._retained_dirs(walk_path, root_real, dirs, ignored, visited)
            for name in files:
                if name.endswith(".core"):
                    core = self._load_core_file(str(walk_path / name))
                    if core is not None:
                        found_cores.append(core)
        return found_cores

    @staticmethod
    def _retained_dirs(
        walk_path: Path,
        root_real: Path,
        dirs: list[str],
        ignored: frozenset[str],
        visited: set[tuple[int, int]],
    ) -> list[str]:
        kept: list[str] = []
        for name in dirs:
            if name == ".git":
                continue
            child = walk_path / name
            if (
                os.path.normcase(root_real / name) in ignored
                or os.path.normcase(os.path.realpath(child)) in ignored
            ):
                continue
            st = child.stat()
            dirkey = (st.st_dev, st.st_ino)
            if dirkey in visited:
                continue
            visited.add(dirkey)
            kept.append(name)
        return kept

    def _load_core_file(self, core_file: str) -> Any | None:
        try:
            capi_version = self._detect_capi_version(core_file)
            if capi_version != 2:
                if capi_version == 1:
                    logger.error(
                        "Core file %s is in CAPI1 format, which is not supported "
                        "any more since FuseSoC 2.0. The core file is ignored.",
                        core_file,
                    )
                return None
            return Core(
                parser=self.core2parser, core_file=core_file, cache_root=self.config.cache_root
            )
        except SyntaxError as exc:
            logger.warning("Parse error. Ignoring file %s: %s", core_file, exc.msg)
            self.parse_errors.append((core_file, exc.msg))
        except (ImportError, ValueError) as exc:
            logger.warning("Failed to register %s: %s", core_file, exc)
        return None


def _canonical_ignored_path(path: Path | str) -> str:
    """Canonicalize *path* without resolving a final symlink component."""
    normalized = Path(os.path.normpath(path))
    if normalized.is_symlink():
        return str(Path(os.path.realpath(normalized.parent)) / normalized.name)
    return os.path.realpath(normalized)


def _traverses_ignored_path(path: Path, pruned: Collection[str]) -> bool:
    """Whether *path* or any of its symlink/directory ancestors is within *pruned*."""
    normalized = Path(os.path.normpath(path))
    return any(
        _is_within(_canonical_ignored_path(ancestor), ignored)
        for ancestor in (normalized, *normalized.parents)
        for ignored in pruned
    )


def _is_within(path: str, root: str) -> bool:
    """Whether *path* is *root* or below it."""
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
            mapping[os.path.realpath(root)] = frozenset(_canonical_ignored_path(p) for p in paths)
    except OSError as exc:
        parser.error(f"cannot read --ignored-dirs-file {path}: {exc.strerror or exc}")
    # JSONDecodeError and UnicodeDecodeError are ValueErrors; deep nesting is a RecursionError.
    except (ValueError, RecursionError) as exc:
        parser.error(f"malformed --ignored-dirs-file {path}: {exc}")
    return mapping


def main(argv: Sequence[str]) -> None:
    """Run FuseSoC's command line, *argv* being the leading options and then FuseSoC's."""
    parser = argparse.ArgumentParser(prog="fusesoc", allow_abbrev=False, add_help=False)
    parser.add_argument("--option-patch")
    parser.add_argument("--ignored-dirs-file", type=Path)
    leading = 0
    while leading < len(argv) and argv[leading].startswith(_LEADING):
        leading += 1
    options = parser.parse_args(list(argv[:leading]))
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
