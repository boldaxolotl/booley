"""Shared lifecycle policy for Flow-owned progress documents.

``progress.json`` observes one run. It is never liveness or resume authority:
resume decides from the durable manifest.
"""

from __future__ import annotations

import json
import os
import stat
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from pathlib import Path
from typing import Any, Literal

from booley.core.atomic_files import atomic_write_json
from booley.core.progress_shape import TERMINAL_PHASES, validate_progress_shape
from booley.core.sharing_retry import is_transient_read_error, open_with_sharing_retry
from booley.core.timefmt import utc_now_rfc3339
from booley.runtime.regular_file import open_regular_nofollow

_MAX_PROGRESS_BYTES = 2 * 1024 * 1024


class ProgressPublicationError(OSError):
    """A Flow could not publish its terminal progress state."""


# Entered lifecycles not yet terminal: a signal handler that ends the process without
# unwinding publishes their ``aborted`` state.
_OPEN: set[ProgressLifecycle] = set()


def abort_open_progress() -> None:
    """Publish ``aborted`` once for every entered lifecycle not yet terminal.

    For a signal handler that is about to end the process without unwinding; best
    effort, a failed publication is dropped.
    """
    for lifecycle in tuple(_OPEN):
        if lifecycle._terminal_attempted:
            continue
        lifecycle._terminal_attempted = True
        _OPEN.discard(lifecycle)
        with suppress(Exception):
            lifecycle._publish("aborted")


class ProgressLifecycle:
    """Publish a terminal checkpoint exactly once on every catchable exit.

    A signal that ends the process without unwinding publishes it through
    :func:`abort_open_progress`.
    """

    def __init__(self, publish: Callable[[str], None]) -> None:
        self._publish = publish
        self._terminal_attempted = False

    def __enter__(self) -> ProgressLifecycle:
        _OPEN.add(self)
        return self

    def complete(self) -> None:
        """Publish normal completion, repairing once as aborted on failure."""
        if self._terminal_attempted:
            raise RuntimeError("progress lifecycle was already terminalized")
        try:
            self._publish("complete")
        except Exception as first:
            try:
                with suppress(Exception):
                    self._publish("aborted")
            finally:
                self._terminal_attempted = True
                _OPEN.discard(self)
            raise ProgressPublicationError(str(first)) from first
        self._terminal_attempted = True
        _OPEN.discard(self)

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> Literal[False]:
        del traceback
        if self._terminal_attempted:
            return False
        try:
            self._publish_aborted(exc_type)
        finally:
            self._terminal_attempted = True
            _OPEN.discard(self)
        return False

    def _publish_aborted(self, exc_type: object) -> None:
        try:
            self._publish("aborted")
        except Exception as cleanup:
            if exc_type is None:
                raise ProgressPublicationError(str(cleanup)) from cleanup


def progress_document(
    *,
    flow: str,
    run_id: str,
    phase: str,
    targets: Sequence[str],
    completed_targets: Sequence[str],
    detail: Mapping[str, object],
    extra: Mapping[str, object] | None = None,
) -> dict[str, object]:
    """Build and validate the common lifecycle portion of progress JSON."""
    completed = list(completed_targets)
    completed_set = set(completed)
    document: dict[str, object] = {
        "flow": flow,
        "run_id": run_id,
        "timestamp": utc_now_rfc3339(),
        "phase": phase,
        "complete": phase in TERMINAL_PHASES,
        "targets": list(targets),
        "completed_targets": completed,
        "pending_targets": [target for target in targets if target not in completed_set],
        "detail": dict(detail),
    }
    if extra:
        document.update(extra)
    validate_progress_shape(document)
    return document


def write_progress_json(path: Path, document: Mapping[str, object]) -> None:
    """Atomically publish one progress document."""
    if document.get("phase") in TERMINAL_PHASES:
        document = dict(document)
        document.pop("active", None)
    atomic_write_json(path, document)


def read_progress_for_run(
    report_roots: Sequence[Path], endpoint: str, run_id: str
) -> tuple[Path, dict[str, Any]] | None:
    """Return the newest trusted run-scoped checkpoint and its exact path.

    A checkpoint held by a lasting Windows sharing error raises its ``OSError``
    when no other candidate matches.
    """
    candidates: list[tuple[int, Path]] = []
    for root in report_roots:
        try:
            endpoint_root = root / endpoint
            if not endpoint_root.is_dir() or _has_link_between(endpoint_root, root):
                continue
            invocations = tuple(endpoint_root.iterdir())
        except (OSError, ValueError):
            continue
        for invocation in invocations:
            path = invocation / "progress.json"
            if not invocation.name.isdigit():
                continue
            try:
                candidates.append((path.lstat().st_mtime_ns, path))
            except OSError:
                continue
    unreadable: OSError | None = None
    for _mtime, path in sorted(candidates, key=lambda item: item[0], reverse=True):
        try:
            document = _read_trusted_progress(path, report_roots)
        except OSError as exc:
            # A held checkpoint of another run must not hide this run's.
            unreadable = unreadable or exc
            continue
        if (
            document is not None
            and document.get("flow") == endpoint
            and document.get("run_id") == run_id
        ):
            return path, document
    if unreadable is not None:
        raise unreadable
    return None


def repair_progress_after_reap(report_roots: Sequence[Path], endpoint: str, run_id: str) -> bool:
    """Best-effort terminalization after the supervisor proved a child dead."""
    try:
        found = read_progress_for_run(report_roots, endpoint, run_id)
    except (OSError, ValueError):
        return False
    if found is None:
        return False
    path, document = found
    if document.get("complete") is True:
        return False
    repaired = dict(document)
    repaired.update(
        {
            "complete": True,
            "phase": "aborted",
            "terminal_timestamp": utc_now_rfc3339(),
            "terminal_reason": "producer process exited before terminal publication",
        }
    )
    validate_progress_shape(repaired)
    try:
        write_progress_json(path, repaired)
    except (OSError, ValueError):
        return False
    return True


def _read_trusted_progress(path: Path, report_roots: Sequence[Path]) -> dict[str, Any] | None:
    try:
        root = _containing_root(path, report_roots)
        if _has_link_between(path, root):
            return None
        document = _read_json_object_nofollow(path)
        validate_progress_shape(document)
        return document
    except OSError as exc:
        # A sharing error that outlasted the retry budget is not "absent".
        if is_transient_read_error(exc):
            raise
        return None
    except (ValueError, UnicodeError):
        return None


def _containing_root(path: Path, roots: Sequence[Path]) -> Path:
    absolute = path.absolute()
    for root in roots:
        candidate = root.absolute()
        try:
            absolute.relative_to(candidate)
        except ValueError:
            continue
        return candidate
    raise ValueError("progress path is outside configured report roots")


def _has_link_between(path: Path, root: Path) -> bool:
    current = path.absolute()
    root = root.absolute()
    current.relative_to(root)
    while True:
        try:
            info = current.lstat()
        except FileNotFoundError:
            return False
        if stat.S_ISLNK(info.st_mode):
            return True
        if current == root:
            return False
        current = current.parent


def _read_json_object_nofollow(path: Path) -> dict[str, Any]:
    descriptor = open_with_sharing_retry(lambda: open_regular_nofollow(path), path)
    with os.fdopen(descriptor, "r", encoding="utf-8") as stream:
        if os.fstat(stream.fileno()).st_size > _MAX_PROGRESS_BYTES:
            raise ValueError("progress exceeds the size limit")
        document = json.load(stream)
    if not isinstance(document, dict):
        raise ValueError("progress must be a JSON object")
    return document
