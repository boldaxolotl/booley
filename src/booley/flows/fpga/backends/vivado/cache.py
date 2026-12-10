"""Content-addressed cache for completed FPGA implementation artifacts."""

from __future__ import annotations

import hashlib
import importlib.metadata
import json
import os
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from booley.core.boundary import as_dict, as_positive_int, as_str
from booley.core.directories import make_directories
from booley.core.file_hash import file_sha256_and_size
from booley.eda.provisioning.policies.vivado import POLICY_REVISION, SUPPORTED_VERSION
from booley.flows.fpga.backends.vivado.structural import FINDINGS_FILE
from booley.flows.fpga.recipe import normalized_fpga_flow_options

CACHE_SCHEMA = 3
CACHE_FILE = ".booley-fpga-cache.json"
_IMPLEMENTATION_REVISION = 4
_REPORT_PATTERNS = ("*_utilization_placed.rpt", "*_timing_summary_routed.rpt", "*_drc_routed.rpt")


@dataclass(frozen=True)
class CacheHit:
    """Validated artifacts belonging to one exact input fingerprint."""

    fingerprint: str
    report_text: str
    producer_evidence: dict[str, Any]
    # The synthesis run's structural trace; "" when the run had none.
    structural_text: str = ""


def _package_version(name: str) -> str:
    try:
        return importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        return "unavailable"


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


def _reachable_file_evidence(
    resolved: Any, reachable_dirs: Sequence[Path]
) -> list[dict[str, Any]]:
    """Hash files Vivado can read through *reachable_dirs* beyond ``rtl_files``.

    A folder inside the build root is a clean export folder, so it is walked
    recursively; a folder outside it is a user folder, so only its own files
    count (a checkout's ``.booley/`` or ``.git`` is never walked).
    """
    build_root = Path(resolved.build_root).resolve()
    skipped = {item.absolute(resolved.build_root).resolve() for item in resolved.rtl_files}
    # FuseSoC's build description repeats the raw flow options, which the payload
    # already carries normalized; Vivado never reads it.
    skipped.update(build_root.glob("*.eda.yml"))
    evidence: dict[Path, dict[str, Any]] = {}
    for raw_folder in reachable_dirs:
        folder = Path(raw_folder).resolve()
        inside = folder.is_relative_to(build_root)
        for raw_path in _folder_files(folder, recursive=inside):
            path = raw_path.resolve()
            if path in skipped or path in evidence:
                continue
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
            evidence[path] = {"name": name, "sha256": digest, "size": size, "missing": missing}
    return sorted(evidence.values(), key=lambda item: item["name"])


def input_fingerprint(
    resolved: Any,
    edam: Mapping[str, Any],
    *,
    out_of_context: bool,
    recipe_sha256: str = "",
    reachable_dirs: Sequence[Path] = (),
    synth_waiver_modules: Sequence[str] | None = None,
) -> str:
    """Hash the resolved design intent, every input byte, and tool identity.

    *reachable_dirs* are folders Vivado resolves a relative ``include`` in; their
    files join the key so an edit to any header Vivado can read changes it. Empty
    leaves them out of the payload. *synth_waiver_modules* are the modules whose
    hierarchy the structural trace keeps; ``None`` (the flag is off) leaves the
    trace out of the payload.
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
        "tool": {
            "name": "vivado",
            "version": SUPPORTED_VERSION,
            "policy_revision": POLICY_REVISION,
            "edalize": _package_version("edalize"),
            "fusesoc": _package_version("fusesoc"),
        },
    }
    if reachable_dirs:
        payload["reachable_files"] = _reachable_file_evidence(resolved, reachable_dirs)
    if synth_waiver_modules is not None:
        payload["synth_waivers"] = sorted(set(synth_waiver_modules))
    encoded = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str
    ).encode()
    return hashlib.sha256(encoded).hexdigest()


def _fresh(path: Path, min_mtime: float | None) -> bool:
    if min_mtime is None:
        return True
    try:
        return path.stat().st_mtime >= min_mtime
    except OSError:
        return False


def _artifact_paths(
    work_root: Path,
    *,
    require_bitstream: bool,
    min_mtime: float | None = None,
    structural: bool = False,
) -> list[Path] | None:
    artifacts: list[Path] = []
    if structural:
        traces = sorted(
            path
            for path in work_root.glob(f"*.runs/synth_1/{FINDINGS_FILE}")
            if path.is_file() and _fresh(path, min_mtime)
        )
        if not traces:
            return None
        artifacts.extend(traces)
    impl_dirs = sorted(path for path in work_root.glob("*.runs/impl_1") if path.is_dir())
    if not impl_dirs:
        return None
    for pattern in _REPORT_PATTERNS:
        matches = sorted(
            path for impl in impl_dirs for path in impl.glob(pattern) if _fresh(path, min_mtime)
        )
        if not matches:
            return None
        artifacts.extend(matches)
    runlogs = [
        impl / "runme.log"
        for impl in impl_dirs
        if (impl / "runme.log").is_file() and _fresh(impl / "runme.log", min_mtime)
    ]
    if not runlogs:
        return None
    artifacts.extend(runlogs)
    bitstreams = sorted(
        path for impl in impl_dirs for path in impl.glob("*.bit") if _fresh(path, min_mtime)
    )
    if require_bitstream and not bitstreams:
        return None
    artifacts.extend(bitstreams)
    return sorted(set(artifacts))


def store(
    work_root: Path,
    fingerprint: str,
    *,
    require_bitstream: bool,
    producer_evidence: dict[str, Any],
    min_mtime: float | None = None,
    structural: bool = False,
) -> bool:
    """Atomically record validated artifact digests after a successful route.

    *structural* also requires the synthesis run's fresh structural trace.
    """
    if not _valid_producer_evidence(producer_evidence):
        return False
    paths = _artifact_paths(
        work_root, require_bitstream=require_bitstream, min_mtime=min_mtime, structural=structural
    )
    if paths is None:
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
        "require_bitstream": require_bitstream,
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
        temp_path.replace(work_root / CACHE_FILE)
    except OSError:
        temp_path.unlink(missing_ok=True)
        return False
    finally:
        temp_path.unlink(missing_ok=True)
    return True


def load(
    work_root: Path, fingerprint: str, *, require_bitstream: bool, structural: bool = False
) -> CacheHit | None:
    """Return a hit only when metadata and every artifact byte still match.

    *structural* also requires the stored structural trace, returned apart from
    the report text.
    """
    raw = _read_metadata(work_root)
    if not _metadata_matches(raw, fingerprint, require_bitstream):
        return None
    assert raw is not None
    expected_paths = _artifact_paths(
        work_root, require_bitstream=require_bitstream, structural=structural
    )
    if expected_paths is None or not _artifacts_match(work_root, raw["artifacts"], expected_paths):
        return None
    texts = _read_report_text(expected_paths)
    if texts is None:
        return None
    return CacheHit(
        fingerprint=fingerprint,
        report_text="\n".join(text for path, text in texts if path.name != FINDINGS_FILE),
        producer_evidence=dict(raw["producer_evidence"]),
        structural_text="\n".join(text for path, text in texts if path.name == FINDINGS_FILE),
    )


def _read_metadata(work_root: Path) -> dict[str, Any] | None:
    try:
        raw = json.loads((work_root / CACHE_FILE).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return as_dict(raw)


def _metadata_matches(
    raw: dict[str, Any] | None, fingerprint: str, require_bitstream: bool
) -> bool:
    return bool(
        raw is not None
        and raw.get("schema") == CACHE_SCHEMA
        and raw.get("fingerprint") == fingerprint
        and raw.get("require_bitstream") is require_bitstream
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


def _artifacts_match(work_root: Path, records: list[Any], expected_paths: list[Path]) -> bool:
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


def _read_report_text(paths: list[Path]) -> list[tuple[Path, str]] | None:
    parts: list[tuple[Path, str]] = []
    try:
        for path in paths:
            if path.suffix != ".bit":
                parts.append((path, path.read_text(encoding="utf-8", errors="replace")))
    except OSError:
        return None
    return parts
