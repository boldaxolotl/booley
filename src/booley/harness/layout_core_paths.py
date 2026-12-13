"""Audit `.core` files for relative fileset paths escaping `config/cores/`."""

from __future__ import annotations

import os
import posixpath
import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fusesoc.capi2 import exprs as capi2_exprs

from booley.core import booley_dir_parts
from booley.fusesoc import core_discovery
from booley.targets.domain import FuseSocError

_URI_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://")
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")


@dataclass(frozen=True)
class CorePathAudit:
    """`.core` files with escaping relative fileset paths and unreadable/malformed entries."""

    escaping: tuple[Path, ...] = ()
    unreadable: tuple[tuple[Path, str], ...] = ()


def _iter_ast_strings(node: object) -> Iterator[str]:
    if isinstance(node, str):
        yield node
    elif isinstance(node, tuple) and len(node) == 3:
        yield from _iter_ast_strings(node[2])
    elif isinstance(node, list):
        for item in node:
            yield from _iter_ast_strings(item)


def _expand_capi2_paths(raw: str) -> tuple[list[str], str | None]:
    try:
        parsed = capi2_exprs.parse(raw)
    except ValueError as exc:
        return [], str(exc)
    expanded = list(_iter_ast_strings(parsed))
    return (expanded or [raw]), None


def _extract_attr_paths(attrs: object) -> tuple[list[str], str | None]:
    if attrs is None:
        return [], None
    if not isinstance(attrs, Mapping):
        return [], "file entry attributes must be a mapping"
    include_path = attrs.get("include_path")
    if include_path is None:
        return [], None
    if not isinstance(include_path, str):
        return [], "include_path must be a string"
    return _expand_capi2_paths(include_path)


def _extract_entry_paths(entry: object) -> tuple[list[str], str | None]:
    if isinstance(entry, str):
        return _expand_capi2_paths(entry)
    if isinstance(entry, Mapping):
        if "name" in entry and isinstance(entry["name"], str):
            paths, err = _expand_capi2_paths(entry["name"])
            if err is not None:
                return [], err
            inc_paths, inc_err = _extract_attr_paths(entry)
            return (paths + inc_paths), inc_err
        if len(entry) == 1:
            ((key, attrs),) = entry.items()
            if isinstance(key, str):
                paths, err = _expand_capi2_paths(key)
                if err is not None:
                    return [], err
                inc_paths, inc_err = _extract_attr_paths(attrs)
                return (paths + inc_paths), inc_err
    return [], "malformed entry"


def _escapes_cores_root(core_file: Path, cores_root: Path, raw_path: str) -> bool:
    text = raw_path.strip()
    if not text or _URI_SCHEME_RE.match(text):
        return False
    normalized_sep = text.replace("\\", "/")
    if normalized_sep.startswith("/") or _WINDOWS_DRIVE_RE.match(normalized_sep):
        return False
    rel_dir = core_file.parent.relative_to(cores_root).as_posix()
    joined = normalized_sep if rel_dir == "." else f"{rel_dir}/{normalized_sep}"
    normalized = posixpath.normpath(joined)
    return normalized == ".." or normalized.startswith("../")


def _audit_fileset(
    core_file: Path, cores_root: Path, name: object, fileset: object
) -> tuple[bool, str | None]:
    if not isinstance(fileset, Mapping):
        return False, f"fileset {name!r} must be a mapping"
    for field in ("files", "files_append"):
        entries = fileset.get(field)
        if entries is None:
            continue
        if not isinstance(entries, (list, tuple)):
            return False, f"fileset {name!r}.{field} must be a list"
        for entry in entries:
            paths, err = _extract_entry_paths(entry)
            if err is not None:
                return False, f"fileset {name!r}.{field}: {err}"
            if any(_escapes_cores_root(core_file, cores_root, raw) for raw in paths):
                return True, None
    return False, None


def _audit_core_document(
    core_file: Path, cores_root: Path, doc: Mapping[str, Any]
) -> tuple[bool, str | None]:
    filesets = doc.get("filesets")
    if filesets is None:
        return False, None
    if not isinstance(filesets, Mapping):
        return False, "filesets must be a mapping"
    for name, fileset in filesets.items():
        if fileset is None:
            continue
        has_escape, error = _audit_fileset(core_file, cores_root, name, fileset)
        if has_escape or error is not None:
            return has_escape, error
    return False, None


def _scan_cores_root(
    cores_root: Path, escaping: list[Path], unreadable: list[tuple[Path, str]]
) -> None:
    def on_error(exc: OSError) -> None:
        bad_path = Path(exc.filename) if exc.filename else cores_root
        unreadable.append((bad_path, str(exc)))

    for current, dirnames, filenames in os.walk(cores_root, followlinks=False, onerror=on_error):
        dirnames[:] = sorted(name for name in dirnames if name != ".git")
        for filename in sorted(filenames):
            if not filename.endswith(".core") or filename.startswith(
                core_discovery.PROJECTED_CORE_PREFIX
            ):
                continue
            core_file = Path(current) / filename
            try:
                doc = core_discovery.read_core(core_file)
            except FuseSocError as exc:
                unreadable.append((core_file, str(exc)))
                continue
            has_escape, error = _audit_core_document(core_file, cores_root, doc)
            if error is not None:
                unreadable.append((core_file, error))
            elif has_escape:
                escaping.append(core_file)


_LEGACY_CORES_PATHS: tuple[booley_dir_parts.BooleyDirPath, ...] = tuple(
    booley_dir_parts.BooleyDirPath(old, row.booley_class)
    for old, row in booley_dir_parts.MOVED_BOOLEY_DIR_PATHS.items()
    if row == booley_dir_parts.CORES
)


def escaping_core_files(booley_dir: Path) -> CorePathAudit:
    """Inspect `.core` files under `cores/` and `config/cores/` without modifying them."""
    candidates = [entry.under(booley_dir) for entry in _LEGACY_CORES_PATHS]
    if not booley_dir_parts.CONFIG_FOLDER.under(booley_dir).is_symlink():
        candidates.append(booley_dir_parts.CORES.under(booley_dir))
    escaping: list[Path] = []
    unreadable: list[tuple[Path, str]] = []
    for root in candidates:
        if not root.is_symlink() and root.is_dir():
            _scan_cores_root(root, escaping, unreadable)
    return CorePathAudit(tuple(escaping), tuple(unreadable))
