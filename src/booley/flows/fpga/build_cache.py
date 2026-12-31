"""Content-addressed reuse of a Target's last completed FPGA build, for every tool set."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from booley.core.boundary import as_dict, as_positive_int, as_str
from booley.core.directories import make_directories
from booley.core.file_hash import file_sha256_and_size
from booley.core.sharing_retry import replace_file

from .recipe import normalized_fpga_flow_options

CACHE_SCHEMA = 3
CACHE_FILE = ".booley-fpga-cache.json"
_IMPLEMENTATION_REVISION = 4


def _input_file_evidence(resolved: Any) -> list[dict[str, Any]]:
    """Describe every resolved input byte that participates in cache identity."""
    files: list[dict[str, Any]] = []
    for item in resolved.rtl_files:
        path = item.absolute(resolved.build_root)
        try:
            digest, size = file_sha256_and_size(path)
            missing = False
        except OSError:
            digest, size, missing = hashlib.sha256(b"").hexdigest(), 0, True
        files.append(
            {
                "name": item.name,
                "file_type": item.file_type,
                "tags": list(item.tags),
                "core": item.core,
                "is_include": item.is_include,
                "sha256": digest,
                "size": size,
                "missing": missing,
            }
        )
    return files


def _folder_files(folder: Path, *, recursive: bool) -> list[Path]:
    """Regular files in *folder*; the whole tree without following links if *recursive*."""
    if not recursive:
        try:
            return [p for p in folder.iterdir() if p.is_file()]
        except OSError:
            return []
    found: list[Path] = []
    for dirpath, _dirs, names in os.walk(folder, followlinks=False):
        found.extend(Path(dirpath) / name for name in names if (Path(dirpath) / name).is_file())
    return found


def reachable_files(resolved: Any, reachable_dirs: Sequence[Path]) -> set[Path]:
    """Files a tool can read through *reachable_dirs*.

    A folder inside the build root is a clean export folder, so it is walked
    recursively; a folder outside it is a user folder, so only its own files
    count (a checkout's ``.booley/`` or ``.git`` is never walked).
    """
    build_root = Path(resolved.build_root).resolve()
    folders = {Path(folder).resolve() for folder in reachable_dirs}
    return {
        path.resolve()
        for folder in folders
        for path in _folder_files(folder, recursive=folder.is_relative_to(build_root))
    }


def _reachable_file_evidence(
    resolved: Any, reachable_dirs: Sequence[Path]
) -> list[dict[str, Any]]:
    """Hash the files reachable beyond ``rtl_files``."""
    build_root = Path(resolved.build_root).resolve()
    skipped = {item.absolute(resolved.build_root).resolve() for item in resolved.rtl_files}
    # FuseSoC's build description repeats the raw flow options, which the payload
    # already carries normalized; no tool reads it.
    skipped.update(build_root.glob("*.eda.yml"))
    evidence: list[dict[str, Any]] = []
    for path in reachable_files(resolved, reachable_dirs) - skipped:
        try:
            digest, size = file_sha256_and_size(path)
        except OSError:
            digest, size, missing = hashlib.sha256(b"").hexdigest(), 0, True
        else:
            missing = False
        name = (
            path.relative_to(build_root).as_posix()
            if path.is_relative_to(build_root)
            else str(path)
        )
        evidence.append({"name": name, "sha256": digest, "size": size, "missing": missing})
    return sorted(evidence, key=lambda item: item["name"])


def input_fingerprint(
    resolved: Any,
    edam: Mapping[str, Any],
    *,
    tool: Mapping[str, Any],
    out_of_context: bool,
    recipe_sha256: str = "",
    reachable_dirs: Sequence[Path] = (),
    synth_waiver_modules: Sequence[str],
) -> str:
    """Hash the resolved design intent, every input byte, and tool identity.

    *edam* is the generated project and *tool* names the tool set and its versions.
    *reachable_dirs* are folders the tool resolves a relative ``include`` in; their
    files join the key so an edit to any header it can read changes it. Empty
    leaves them out of the payload. *synth_waiver_modules* are the modules whose
    hierarchy the structural trace keeps.
    """
    # The normalized recipe digest carries the resolved profile and mapping.
    # Avoid treating an explicit ``balanced`` spelling as different from its
    # identical omitted default.
    flow_options = normalized_fpga_flow_options(resolved.flow_options)
    payload = {
        "schema": CACHE_SCHEMA,
        "implementation_revision": _IMPLEMENTATION_REVISION,
        "recipe_sha256": recipe_sha256,
        "target": {
            "name": resolved.name,
            "vlnv": resolved.vlnv,
            "toplevel": resolved.toplevel,
            "eda_tool": resolved.eda_tool,
            "flow_options": flow_options,
            "parameters": dict(resolved.parameters),
            "out_of_context": out_of_context,
        },
        "edam": dict(edam),
        "files": _input_file_evidence(resolved),
        "tool": dict(tool),
    }
    if reachable_dirs:
        payload["reachable_files"] = _reachable_file_evidence(resolved, reachable_dirs)
    payload["synth_waivers"] = sorted(set(synth_waiver_modules))
    encoded = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str
    ).encode()
    return hashlib.sha256(encoded).hexdigest()


def store(
    work_root: Path, fingerprint: str, paths: Sequence[Path], *, producer_evidence: dict[str, Any]
) -> bool:
    """Atomically record the digests of a completed build's artifacts *paths*."""
    if not _valid_producer_evidence(producer_evidence):
        return False
    artifacts: list[dict[str, Any]] = []
    try:
        for path in paths:
            digest, size = file_sha256_and_size(path)
            artifacts.append(
                {"path": path.relative_to(work_root).as_posix(), "sha256": digest, "size": size}
            )
    except (OSError, ValueError):
        return False
    payload = {
        "schema": CACHE_SCHEMA,
        "fingerprint": fingerprint,
        "producer_evidence": producer_evidence,
        "artifacts": artifacts,
    }
    make_directories(work_root)
    descriptor, temporary = tempfile.mkstemp(prefix=".fpga-cache.", dir=work_root)
    temp_path = Path(temporary)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        replace_file(temp_path, work_root / CACHE_FILE)
    except OSError:
        temp_path.unlink(missing_ok=True)
        return False
    finally:
        temp_path.unlink(missing_ok=True)
    return True


def load(work_root: Path, fingerprint: str, paths: Sequence[Path]) -> dict[str, Any] | None:
    """The producer's evidence, only when the key and every byte of *paths* still match."""
    raw = _read_metadata(work_root)
    if not _metadata_matches(raw, fingerprint):
        return None
    assert raw is not None
    if not _artifacts_match(work_root, raw["artifacts"], paths):
        return None
    return dict(raw["producer_evidence"])


def _read_metadata(work_root: Path) -> dict[str, Any] | None:
    try:
        raw = json.loads((work_root / CACHE_FILE).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return as_dict(raw)


def _metadata_matches(raw: dict[str, Any] | None, fingerprint: str) -> bool:
    return bool(
        raw is not None
        and raw.get("schema") == CACHE_SCHEMA
        and raw.get("fingerprint") == fingerprint
        and _valid_producer_evidence(raw.get("producer_evidence"))
        and isinstance(raw.get("artifacts"), list)
    )


def _valid_producer_evidence(value: Any) -> bool:
    """Return whether cache metadata identifies its producing run."""
    evidence = as_dict(value)
    if evidence is None or as_positive_int(evidence.get("version"), 0) != 1:
        return False
    return all(
        as_str(evidence.get(key))
        for key in ("run_id", "source_revision", "source_sha256", "recipe_sha256")
    )


def _artifacts_match(work_root: Path, records: list[Any], expected_paths: Sequence[Path]) -> bool:
    expected_rel = {path.relative_to(work_root).as_posix() for path in expected_paths}
    recorded_rel: set[str] = set()
    for item in records:
        if not isinstance(item, dict) or not isinstance(item.get("path"), str):
            return False
        path = (work_root / item["path"]).resolve()
        if not path.is_relative_to(work_root.resolve()) or not path.is_file():
            return False
        try:
            digest, size = file_sha256_and_size(path)
        except OSError:
            return False
        if digest != item.get("sha256") or size != item.get("size"):
            return False
        recorded_rel.add(item["path"])
    return recorded_rel == expected_rel
