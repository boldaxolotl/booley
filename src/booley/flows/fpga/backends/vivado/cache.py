"""Which artifacts of a completed Vivado build are kept for reuse, and its tool identity."""

from __future__ import annotations

import importlib.metadata
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from booley.eda.provisioning.policies.vivado import POLICY_REVISION, SUPPORTED_VERSION

from ... import build_cache
from .structural import FINDINGS_FILE

_REPORT_PATTERNS = ("*_utilization_placed.rpt", "*_timing_summary_routed.rpt", "*_drc_routed.rpt")


@dataclass(frozen=True)
class CacheHit:
    """Validated artifacts belonging to one exact input fingerprint."""

    fingerprint: str
    report_text: str
    producer_evidence: dict[str, Any]
    # The synthesis run's structural trace; "" when it found nothing.
    structural_text: str = ""


def _package_version(name: str) -> str:
    try:
        return importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        return "unavailable"


def input_fingerprint(resolved: Any, edam: Mapping[str, Any], **inputs: Any) -> str:
    """:func:`build_cache.input_fingerprint` for Vivado."""
    tool = {
        "name": "vivado",
        "version": SUPPORTED_VERSION,
        "policy_revision": POLICY_REVISION,
        "edalize": _package_version("edalize"),
        "fusesoc": _package_version("fusesoc"),
    }
    return build_cache.input_fingerprint(resolved, edam, tool=tool, **inputs)


def is_fresh(path: Path, min_mtime: float | None) -> bool:
    """True unless *path* predates the dispatched command (or cannot be read)."""
    if min_mtime is None:
        return True
    try:
        return path.stat().st_mtime >= min_mtime
    except OSError:
        return False


def _artifact_paths(
    work_root: Path, *, require_bitstream: bool, min_mtime: float | None = None
) -> list[Path] | None:
    traces = sorted(
        path
        for path in work_root.glob(f"*.runs/synth_1/{FINDINGS_FILE}")
        if path.is_file() and is_fresh(path, min_mtime)
    )
    if not traces:
        return None
    artifacts = list(traces)
    impl_dirs = sorted(path for path in work_root.glob("*.runs/impl_1") if path.is_dir())
    if not impl_dirs:
        return None
    for pattern in _REPORT_PATTERNS:
        matches = sorted(
            path for impl in impl_dirs for path in impl.glob(pattern) if is_fresh(path, min_mtime)
        )
        if not matches:
            return None
        artifacts.extend(matches)
    runlogs = [
        impl / "runme.log"
        for impl in impl_dirs
        if (impl / "runme.log").is_file() and is_fresh(impl / "runme.log", min_mtime)
    ]
    if not runlogs:
        return None
    artifacts.extend(runlogs)
    bitstreams = sorted(
        path for impl in impl_dirs for path in impl.glob("*.bit") if is_fresh(path, min_mtime)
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
) -> bool:
    """Record a successful route, whose fresh structural trace is one of the artifacts."""
    paths = _artifact_paths(work_root, require_bitstream=require_bitstream, min_mtime=min_mtime)
    return paths is not None and build_cache.store(
        work_root, fingerprint, paths, producer_evidence=producer_evidence
    )


def load(work_root: Path, fingerprint: str, *, require_bitstream: bool) -> CacheHit | None:
    """Return a hit only when metadata and every artifact byte still match.

    The stored structural trace is required, and returned apart from the
    report text.
    """
    paths = _artifact_paths(work_root, require_bitstream=require_bitstream)
    producer_evidence = build_cache.load(work_root, fingerprint, paths) if paths else None
    texts = _read_report_text(paths) if paths else None
    if producer_evidence is None or texts is None:
        return None
    return CacheHit(
        fingerprint=fingerprint,
        report_text="\n".join(text for path, text in texts if path.name != FINDINGS_FILE),
        producer_evidence=producer_evidence,
        structural_text="\n".join(text for path, text in texts if path.name == FINDINGS_FILE),
    )


def _read_report_text(paths: list[Path]) -> list[tuple[Path, str]] | None:
    parts: list[tuple[Path, str]] = []
    try:
        for path in paths:
            if path.suffix != ".bit":
                parts.append((path, path.read_text(encoding="utf-8", errors="replace")))
    except OSError:
        return None
    return parts
