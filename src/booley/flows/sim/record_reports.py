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
from booley.config.feature_flags import feature_enabled
from booley.core.atomic_files import atomic_replace_bytes
from booley.core.booley_dir import resolve_checkout_booley_dir
from booley.core.booley_dir_links import is_booley_dir_entry
from booley.core.booley_dir_parts import RETIRED_GOALS_DIR
from booley.core.booley_layout import DOCTOR_TMP_DIR, JOB_LOGS_DIR_NAME, BooleyLayoutError
from booley.core.boundary import as_str, require_dict, require_list
from booley.core.checkout_role import SourceCheckoutProjectError
from booley.flows.base import ResultCardLink
from booley.flows.sim import faults
from booley.runtime.file_lock import nonblocking_file_lock
from booley.runtime.session_paths import RUNTIME_DIR

_MAX_PROJECTION_BYTES = 2 * 1024 * 1024
_READ_CHUNK_BYTES = 64 * 1024


def target_report_directory(invocation: Path, selector: str) -> Path:
    """Encode qualified selectors as one portable, collision-free path component."""
    return invocation / "targets" / quote(selector, safe="")


def write_simulation_record_json(path: Path, document: dict[str, object]) -> None:
    """Publish a complete JSON document, never a partially written report."""
    text = json.dumps(document, sort_keys=True, indent=2, allow_nan=False) + "\n"
    atomic_replace_bytes(path, text.encode("utf-8"))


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
    """Return the checkout's lexical Booley Directory entry, or ``None`` without one.

    This is the derivation a Simulation place that knows its Project Root uses to learn
    which single symlinked component (#2191) it may follow; an invocation path, which has no
    Project Root, goes through ``invocation_booley_dir``. A checkout with no Booley
    Directory, or a layout the resolver refuses, has no entry to follow.
    """
    try:
        return resolve_checkout_booley_dir(project_root)
    except (FileNotFoundError, BooleyLayoutError, SourceCheckoutProjectError):
        return None


# Booley Directory children whose ``<id>/.runtime`` holds Flow reports for agent runs:
# in-Sandbox MCP sessions and the Goal Record directories an earlier version left behind.
_RUNTIME_OWNER_DIRS = frozenset({JOB_LOGS_DIR_NAME, RETIRED_GOALS_DIR})


def invocation_booley_dir(root: Path) -> Path | None:
    """Return the Booley Directory entry an invocation root lives under, if it is one.

    *root* is ``<reports_root>/sim/<N>``. The
    reports root is ``<entry>/flow-reports``, ``<entry>/.runtime/flow-reports``, deep
    Doctor's ``<entry>/tmp/doctor/flow-reports``, or a per-run runtime root
    ``<entry>/<owner>/<id>/.runtime/flow-reports`` (see :data:`_RUNTIME_OWNER_DIRS`);
    the candidate counts only when it is exactly the configured Booley Directory of the
    checkout containing it (#2191). Custom report roots get ``None`` and stay strict.
    """
    reports_root = root.parent.parent
    if reports_root.name != "flow-reports":
        return None
    candidate = reports_root.parent
    if _ends_with(candidate, DOCTOR_TMP_DIR):
        candidate = candidate.parents[len(DOCTOR_TMP_DIR.parts) - 1]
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


def report_link_ancestor(path: Path, booley_dir: Path | None = None) -> Path | None:
    """Return the first of *path* and its parents that is a link other than the entry."""
    for candidate in (path, *path.parents):
        if is_report_link(candidate) and not is_booley_dir_entry(candidate, booley_dir):
            return candidate
    return None


@contextmanager
def simulation_record_invocation_lock(
    invocation: Path, *, booley_dir: Path | None = None
) -> Iterator[None]:
    """Exclude a second producer or resume of this invocation; OS ownership ends automatically on interruption."""
    lock = invocation.with_name(f".invocation-{invocation.name}.lock")
    if report_link_ancestor(lock, booley_dir) is not None:
        raise ValueError("Invocation lock paths must not contain symlinks")
    with lock.open("a+", encoding="utf-8") as handle, nonblocking_file_lock(handle):
        yield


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


def _read_regular_file_bytes(path: Path, *, max_bytes: int = _MAX_PROJECTION_BYTES) -> bytes:
    """Read a regular file without blocking on FIFOs or exceeding *max_bytes*."""
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0))
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > max_bytes:
            raise OSError(f"{path} is not a readable regular file within {max_bytes} bytes")
        chunks: list[bytes] = []
        total = 0
        while total <= max_bytes:
            chunk = os.read(fd, min(_READ_CHUNK_BYTES, max_bytes - total + 1))
            if not chunk:
                return b"".join(chunks)
            total += len(chunk)
            chunks.append(chunk)
        raise OSError(f"{path} exceeds {max_bytes} bytes")
    finally:
        os.close(fd)


def projection_traces(projection: Path) -> tuple[ProjectionTrace, ...]:
    """The ``trace`` entries the ``tests`` rows of one Target's *projection* name, unresolved."""
    document = require_dict(json.loads(_read_regular_file_bytes(projection).decode("utf-8")))
    target = as_str(document.get("target")) or unquote(projection.parent.name)
    rows = (require_dict(raw) for raw in require_list(document.get("tests")))
    return tuple(
        ProjectionTrace(projection.parent / trace, target, as_str(row.get("name")) or "")
        for row in rows
        if isinstance(trace := row.get("trace"), str) and trace
    )


def invocation_traces(invocation: Path) -> tuple[ProjectionTrace, ...]:
    """Resolved, deduplicated traces recorded under *invocation*'s ``targets/`` directories."""
    try:
        directories = sorted((invocation / "targets").iterdir())
    except OSError:
        return ()
    seen: set[Path] = set()
    entries: list[ProjectionTrace] = []
    for directory in directories:
        try:
            traces = projection_traces(directory / "simulation.json")
        except (OSError, ValueError):
            continue
        for entry in traces:
            try:
                resolved = entry.path.resolve()
            except (OSError, RuntimeError, ValueError):
                continue
            if resolved not in seen:
                seen.add(resolved)
                entries.append(ProjectionTrace(resolved, entry.target, entry.test))
    return tuple(entries)


def _waveform_labels(entries: Sequence[ProjectionTrace]) -> tuple[str, ...]:
    if len(entries) == 1:
        return ("Waveform",)
    targets = {entry.target for entry in entries}
    tests = [entry.test for entry in entries]
    if len(targets) == 1 and all(tests) and len(set(tests)) == len(entries):
        return tuple(f"Waveform ({name})" for name in tests)
    if all(targets) and len(targets) == len(entries):
        return tuple(f"Waveform ({entry.target})" for entry in entries)
    labels = tuple(
        f"Waveform ({' · '.join(p for p in (e.target, e.test) if p) or e.path.name})"
        for e in entries
    )
    return (
        labels
        if len(set(labels)) == len(entries)
        else tuple(f"Waveform ({e.path.name})" for e in entries)
    )


def sim_result_card_links(
    worktree: Path, report_path: Path | None, *, features: frozenset[str] = frozenset()
) -> tuple[ResultCardLink, ...]:
    """Waveform result-card links or unbuilt-store notes for one finished Simulation Job."""
    if not feature_enabled("waveform-view", features) or report_path is None:
        return ()
    skip = (waveform_store.StoreStructure.MISSING, waveform_store.StoreStructure.NOT_REGULAR)
    classified = [
        (entry, insp.structurally_usable)
        for entry in invocation_traces(report_path.parent)
        if (insp := waveform_store.inspect_store(entry.path, probe_reader=False)).structure
        not in skip
    ]
    if not classified:
        return ()
    wt = str(worktree.resolve())
    labels = _waveform_labels([entry for entry, _ in classified])
    single = len(classified) == 1
    return tuple(
        ResultCardLink(label=label, url=view_url.waveform_open_url(wt, str(entry.path)))
        if usable
        else ResultCardLink(
            label=label,
            note="Ask the agent to open the waveform"
            if single
            else f"{label}: ask the agent to open",
        )
        for (entry, usable), label in zip(classified, labels, strict=True)
    )
