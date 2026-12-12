"""Canonical Simulation invocation paths and atomic JSON publication."""

from __future__ import annotations

import json
import os
import stat
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote, unquote

from booley.bwave import view_url, waveform_store
from booley.core.atomic_files import atomic_replace_bytes
from booley.core.booley_dir import BooleyPaths
from booley.core.booley_dir_parts import BUILD
from booley.core.booley_layout import (
    DOCTOR_CHECKS_DIR,
    JOB_LOGS_DIR_NAME,
    RETIRED_DOCTOR_REPORTS_DIR,
    BooleyLayoutError,
)
from booley.core.boundary import as_str, require_dict, require_list
from booley.core.checkout_role import SourceCheckoutProjectError
from booley.core.file_lock import nonblocking_file_lock
from booley.flows import state_retention
from booley.flows.base import ResultCardLink
from booley.flows.sim import faults
from booley.runtime.session_paths import RUNTIME_DIR

_MAX_PROJECTION_BYTES = 64 * 1024 * 1024
_BUILD_NAME = BUILD.under(Path()).name


def target_report_directory(invocation: Path, selector: str) -> Path:
    """Encode qualified selectors as one portable, collision-free path component."""
    return invocation / "targets" / quote(selector, safe="")


def write_simulation_record_json(path: Path, document: dict[str, object]) -> None:
    """Publish a complete JSON document, never a partially written report."""
    text = (
        json.dumps(
            document, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
        )
        + "\n"
    )
    raw = text.encode("utf-8")
    if len(raw) > _MAX_PROJECTION_BYTES:
        raise ValueError(f"Simulation projection exceeds {_MAX_PROJECTION_BYTES} bytes")
    atomic_replace_bytes(path, raw)


def write_compatibility_projection(
    path: Path, document: dict[str, object], *, acceptance_committed: bool
) -> None:
    """Atomically publish a ``simulation.json`` acceptance projection.

    ``complete`` records whether *acceptance_committed*: the Simulation Flow publishes
    ``complete=True`` once its Simulation Record outcomes are terminal.
    """
    projection = dict(document)
    projection["complete"] = acceptance_committed
    faults.fault_point("before:compatibility_projection")
    write_simulation_record_json(path, projection)
    faults.fault_point("after:compatibility_projection")


def simulation_booley_dir(project_root: Path) -> Path | None:
    """Return the checkout's Booley Directory, or ``None`` without one."""
    try:
        return BooleyPaths.for_checkout(project_root).checkout_dir
    except (FileNotFoundError, BooleyLayoutError, SourceCheckoutProjectError):
        return None


# Booley Directory children whose ``<id>/.runtime`` holds Flow reports for in-Sandbox MCP sessions.
_RUNTIME_OWNER_DIRS = frozenset({JOB_LOGS_DIR_NAME})


def invocation_booley_dir(root: Path) -> Path | None:
    """Return the Booley Directory an invocation root ``<reports_root>/sim/<N>`` lives under."""
    return reports_root_booley_dir(root.parent.parent)


def reports_root_booley_dir(reports_root: Path) -> Path | None:
    """Return the Booley Directory a reports root lives under, if it is one.

    The reports root is ``<entry>/build/flow-reports``, a Doctor check's
    ``<entry>/build/doctor/checks/<key>/<run>/flow-reports``, earlier Doctor versions'
    ``<entry>/tmp/doctor/flow-reports``, a per-session runtime root
    ``<entry>/<owner>/<id>/.runtime/flow-reports`` (see :data:`_RUNTIME_OWNER_DIRS`), or
    an older layout's ``<entry>/flow-reports`` or ``<entry>/.runtime/flow-reports``;
    the candidate counts only when it is the configured Booley Directory of the
    checkout containing it. Custom report roots return ``None``.
    """
    if reports_root.name != "flow-reports":
        return None
    candidate = reports_root.parent
    if _ends_with(candidate.parent.parent, DOCTOR_CHECKS_DIR):
        candidate = candidate.parents[len(DOCTOR_CHECKS_DIR.parts) + 1]
    elif _ends_with(candidate, RETIRED_DOCTOR_REPORTS_DIR.parent):
        candidate = candidate.parents[len(RETIRED_DOCTOR_REPORTS_DIR.parts) - 2]
    elif candidate.name == _BUILD_NAME:
        candidate = candidate.parent
    elif candidate.name == RUNTIME_DIR:
        candidate = candidate.parent
        # Per-run runtime roots: strip exactly one ``<owner>/<id>`` pair.
        if candidate.parent.name in _RUNTIME_OWNER_DIRS:
            candidate = candidate.parent.parent
    if simulation_booley_dir(candidate.parent) != candidate:
        return None
    return candidate


def _ends_with(path: Path, suffix: Path) -> bool:
    """Whether *path*'s last components are exactly *suffix*'s (lexical only)."""
    return path.parts[-len(suffix.parts) :] == suffix.parts


def report_link_ancestor(path: Path) -> Path | None:
    """Return the first of *path* and its parents that is a link."""
    for candidate in (path, *path.parents):
        if is_report_link(candidate):
            return candidate
    return None


@contextmanager
def simulation_record_invocation_lock(invocation: Path) -> Iterator[None]:
    """Exclude a second producer or resume of this invocation; OS ownership ends automatically on interruption."""
    lock = invocation_lock_path(invocation)
    if report_link_ancestor(lock) is not None:
        raise ValueError("Invocation lock paths must not contain symlinks")
    with lock.open("a+", encoding="utf-8") as handle, nonblocking_file_lock(handle):
        yield


def invocation_lock_path(invocation: Path) -> Path:
    """The producer lock file beside invocation folder ``<reports_root>/sim/<N>``."""
    return state_retention.invocation_lock_path(invocation)


def is_report_link(path: Path) -> bool:
    """Recognize symlinks and Windows junction/reparse paths without following them."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    )


@dataclass(frozen=True)
class ProjectionTrace:
    """One trace recorded in a Target's ``simulation.json`` acceptance projection."""

    path: Path
    target: str
    test: str
    test_run: str = ""


def _read_regular_file_bytes(path: Path, *, max_bytes: int = _MAX_PROJECTION_BYTES) -> bytes:
    """Read a regular file without blocking on FIFOs or exceeding *max_bytes*."""
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0))
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > max_bytes:
            raise OSError(f"{path} is not a readable regular file within {max_bytes} bytes")
        data = stream.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise OSError(f"{path} exceeds {max_bytes} bytes")
    return data


def projection_traces(projection: Path) -> tuple[ProjectionTrace, ...]:
    """The ``trace`` entries the ``tests`` rows of one Target's *projection* name, unresolved."""
    doc = require_dict(json.loads(_read_regular_file_bytes(projection).decode("utf-8")))
    target = as_str(doc.get("target")) or unquote(projection.parent.name)
    rows = (require_dict(raw) for raw in require_list(doc.get("tests")))
    return tuple(
        ProjectionTrace(
            projection.parent / t,
            target,
            as_str(r.get("name")) or "",
            as_str(r.get("test_run")) or "",
        )
        for r in rows
        if isinstance(t := r.get("trace"), str) and t
    )


def invocation_traces(invocation: Path) -> tuple[ProjectionTrace, ...]:
    """Resolved, deduplicated traces recorded under *invocation*'s ``targets/`` directories."""
    try:
        directories = sorted((invocation / "targets").iterdir())
    except OSError:
        return ()
    entries: dict[Path, ProjectionTrace] = {}
    for directory in directories:
        try:
            traces = projection_traces(directory / "simulation.json")
        except (OSError, ValueError):
            continue
        for e in traces:
            try:
                resolved = e.path.resolve()
            except (OSError, RuntimeError, ValueError):
                continue
            entries.setdefault(resolved, ProjectionTrace(resolved, e.target, e.test, e.test_run))
    return tuple(entries.values())


def _waveform_labels(entries: Sequence[ProjectionTrace]) -> tuple[str, ...]:
    if len(entries) == 1:
        return ("Waveform",)
    one_target = len({e.target for e in entries}) == 1
    candidates = (
        *((lambda e: (e.test,),) if one_target else ()),
        lambda e: (e.target,),
        lambda e: (e.target, e.test),
        lambda e: (e.test_run,) if one_target else (e.target, e.test_run),
    )
    for parts_fn in candidates:
        vals = [" · ".join(p for p in parts_fn(e) if p) for e in entries]
        if all(vals) and len(set(vals)) == len(entries):
            return tuple(f"Waveform ({v})" for v in vals)
    return tuple(f"Waveform ({e.path.name})" for e in entries)


def sim_result_card_links(worktree: Path, report_path: Path | None) -> tuple[ResultCardLink, ...]:
    """Waveform result-card links or unbuilt-store notes for one finished Simulation Job."""
    if report_path is None:
        return ()
    skip = (waveform_store.StoreStructure.MISSING, waveform_store.StoreStructure.NOT_REGULAR)
    items = [
        (
            e,
            e.path
            if insp.structurally_usable
            else waveform_store.existing_vcd_store(worktree, e.path),
        )
        for e in invocation_traces(report_path.parent)
        if (insp := waveform_store.inspect_store(e.path, probe_reader=False)).structure not in skip
    ]
    if not items:
        return ()
    wt, labels, single = (
        str(worktree.resolve()),
        _waveform_labels([e for e, _ in items]),
        len(items) == 1,
    )
    note = "Ask the Developer Agent to open the waveform"
    return tuple(
        ResultCardLink(label=lbl, url=view_url.waveform_open_url(wt, str(store)))
        if store is not None
        else ResultCardLink(
            label=lbl, note=note if single else f"{lbl}: ask the Developer Agent to open"
        )
        for (_, store), lbl in zip(items, labels, strict=True)
    )
