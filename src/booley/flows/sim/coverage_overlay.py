"""Simulation-owned FuseSoC build overlays for Verilator-native coverage."""

from __future__ import annotations

import copy
import logging
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from booley.fusesoc.constants import TRACE_OVERLAY_MARKER
from booley.runtime.booley_dir import resolve_checkout_booley_dir
from booley.targets.domain import FuseSocError, TargetHandle

from .staged_input_ledger import StagedInputLedger
from .trace_patch import DEFAULT_TRACE_DEPTH
from .trace_recipe import TraceMode, TraceRecipeError, resolve_verilator_trace_mode

logger = logging.getLogger(__name__)

_COVERAGE_VLNV_SUFFIX = "-booleycoverage"
_TRACE_COVERAGE_VLNV_SUFFIX = "-booleytracecoverage"
_BRIDGE_FILESET = "booley_verilator_coverage_bridge"


def _create_overlay_file(ledger: StagedInputLedger, path: Path, content: bytes, what: str) -> None:
    """Create *path* beside the Target's core through *ledger*; never replace a file."""
    try:
        ledger.create_file(Path(path.name), content)
    except FileExistsError as exc:
        if ledger.is_leftover(Path(path.name)):
            raise FuseSocError(
                f"cannot write {what} {path}: a cancelled Booley run left a file there "
                "and it is safe to delete"
            ) from exc
        raise FuseSocError(
            f"cannot write {what} {path}: a file this run did not create is already there, "
            "and Booley will not overwrite it"
        ) from exc
    except OSError as exc:
        raise FuseSocError(f"could not write {what} {path}: {exc}") from exc


def _with_trace_options(verilator_options: Sequence[Any], trace_depth: int) -> list[str]:
    """Return *verilator_options* with a single canonical ``--trace``/``--trace-depth``.

    Used only when the Target has no authored trace format, so the overlay's
    fixed VCD pair can be appended without rewriting project-owned options.
    """
    out: list[str] = []
    skip_value = False
    for raw_opt in verilator_options:
        opt = str(raw_opt)
        if skip_value:  # consume the value that followed a dropped --trace-depth
            skip_value = False
            continue
        if opt == "--trace-depth":
            skip_value = True
            continue
        out.append(opt)
    out += ["--trace", "--trace-depth", str(trace_depth)]
    return out


def _write_overlay_core_file(
    ledger: StagedInputLedger, overlay_path: Path, overlay_doc: dict, what: str
) -> None:
    """Serialize *overlay_doc* to *overlay_path* as a CAPI2 ``.core`` file."""
    # A ``.core`` is YAML with a leading ``CAPI=2:`` marker line; read_core parses
    # that marker into a harmless ``CAPI=2`` key on read, so re-emit it
    # explicitly and drop the round-tripped key from the body.
    body = {k: v for k, v in overlay_doc.items() if k != "CAPI=2"}
    text = "CAPI=2:\n" + yaml.safe_dump(body, sort_keys=False)
    _create_overlay_file(ledger, overlay_path, text.encode("utf-8"), what)


def coverage_overlay_vlnv(base_vlnv: str, *, trace: bool) -> str:
    """Derive the coverage build VLNV without changing the authored core."""
    parts = base_vlnv.split(":")
    name_index = len(parts) - 2 if len(parts) >= 2 else 0
    suffix = _TRACE_COVERAGE_VLNV_SUFFIX if trace else _COVERAGE_VLNV_SUFFIX
    parts[name_index] = f"{parts[name_index]}{suffix}"
    return ":".join(parts)


def _with_coverage_options(
    verilator_options: Sequence[object], instrumentation: Sequence[str]
) -> list[str]:
    """Append one canonical copy of every collector-owned coverage switch."""
    owned = {"--coverage", *instrumentation}
    return [str(o) for o in verilator_options if str(o) not in owned] + list(instrumentation)


def _custom_main_hooks(flow_options: dict) -> tuple[str, ...]:
    booley = flow_options.get("booley")
    coverage = booley.get("coverage") if isinstance(booley, dict) else None
    hooks = coverage.get("custom_main_hooks") if isinstance(coverage, dict) else None
    return tuple(str(hook) for hook in hooks) if isinstance(hooks, list) else ()


def _needs_coverage_bridge(flow_options: dict) -> bool:
    booley = flow_options.get("booley")
    coverage = booley.get("coverage") if isinstance(booley, dict) else None
    if not isinstance(coverage, dict):
        return False
    return coverage.get("reset_included") is False or bool(_custom_main_hooks(flow_options))


def _inject_coverage_bridge(document: dict, target: str) -> None:
    """Compile Booley's hook implementation into a hook-bearing Target."""
    from booley.fusesoc.fusesoc_registry import FuseSocError
    from booley.runtime.paths import refs_dir

    filesets = document.setdefault("filesets", {})
    if _BRIDGE_FILESET in filesets:
        raise FuseSocError(
            f"Target {target!r} already defines reserved fileset {_BRIDGE_FILESET!r}"
        )
    root = refs_dir()
    source = (root / "booley_coverage.cpp").resolve()
    header = (root / "booley_coverage.h").resolve()
    if not source.is_file() or not header.is_file():
        raise FuseSocError("packaged custom-main coverage bridge is missing")
    filesets[_BRIDGE_FILESET] = {
        "files": [
            {str(header): {"file_type": "cppSource", "is_include_file": True}},
            {str(source): {"file_type": "cppSource"}},
        ]
    }
    document["targets"][target].setdefault("filesets", []).append(_BRIDGE_FILESET)


@dataclass(frozen=True)
class CoverageOverlay:
    """One temporary coverage core and the trace recipe its run half needs."""

    core_file: Path
    vlnv: str
    trace_mode: TraceMode
    ledger: StagedInputLedger

    def cleanup(self) -> None:
        """Remove the generated core without touching the authored Target."""
        self.ledger.remove_created()


def _write_overlay(
    handle: TargetHandle,
    project_root: Path | str,
    overlay_path: Path,
    document: dict,
    overlay_vlnv: str,
    mode: TraceMode,
) -> CoverageOverlay:
    """Create the overlay core through a ledger, removing it again when that fails."""
    ledger = StagedInputLedger(
        resolve_checkout_booley_dir(Path(project_root)), handle.core_file.parent
    )
    try:
        _write_overlay_core_file(ledger, overlay_path, document, "coverage overlay")
    except BaseException:
        ledger.remove_created()
        raise
    return CoverageOverlay(overlay_path, overlay_vlnv, mode, ledger)


def write_coverage_overlay(
    handle: TargetHandle,
    *,
    instrumentation: Sequence[str],
    trace: bool,
    trace_depth: int = DEFAULT_TRACE_DEPTH,
) -> CoverageOverlay:
    """Write an isolated Verilator coverage or trace-plus-coverage Target."""
    from booley.fusesoc.fusesoc_registry import (
        FuseSocError,
        read_core,
        require_current_target_handle,
    )

    project_root = require_current_target_handle(handle)
    if handle.flow != "sim" or handle.eda_tool != "verilator":
        raise FuseSocError(
            f"coverage overlay unsupported for Target {handle.name!r} "
            f"(flow={handle.flow!r}, EDA tool={handle.eda_tool!r}); only Verilator "
            "sim Targets support native coverage."
        )

    document = copy.deepcopy(read_core(handle.core_file))
    overlay_vlnv = coverage_overlay_vlnv(handle.vlnv, trace=trace)
    document["name"] = overlay_vlnv
    flow_options = document["targets"][handle.name].setdefault("flow_options", {})
    authored_options = flow_options.get("verilator_options") or []
    try:
        mode = resolve_verilator_trace_mode(authored_options)
    except TraceRecipeError as exc:
        raise FuseSocError(str(exc)) from exc
    if mode is None:
        mode = TraceMode.VCD_FIFO
        if trace:
            authored_options = _with_trace_options(authored_options, trace_depth)
    flow_options["verilator_options"] = _with_coverage_options(authored_options, instrumentation)
    if _needs_coverage_bridge(flow_options):
        _inject_coverage_bridge(document, handle.name)

    kind = "trace-coverage" if trace else "coverage"
    overlay_path = handle.core_file.with_name(
        f"{handle.core_file.stem}{TRACE_OVERLAY_MARKER}.{kind}{handle.core_file.suffix}"
    )
    return _write_overlay(handle, project_root, overlay_path, document, overlay_vlnv, mode)


__all__ = ["CoverageOverlay", "coverage_overlay_vlnv", "write_coverage_overlay"]
