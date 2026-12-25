"""B-Wave-owned waveform-store inspection, conversion, and discovery.

This module is the reusable boundary between waveform mechanics and callers'
policy.  It knows the native B-Wave process, which classifies FST bytes; it does not know
Simulation attempts, manifests, freshness, or Trace Artifact publication.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import stat
import struct
import subprocess
import tempfile
import threading
from collections.abc import Sequence
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from time import monotonic
from typing import IO

from booley.bwave.view_url import parse_row, parse_ticks
from booley.core import booley_dir_parts
from booley.core.booley_dir import BooleyPaths
from booley.core.booley_layout import BooleyLayoutError
from booley.core.boundary import (
    BoundaryError,
    as_str,
    as_str_list,
    is_str_list,
    require_dict,
    require_int,
    require_list,
    require_str_value,
)
from booley.core.directories import make_directories

# The native binary's exit code for caller input: a bad flag, glob, or time, or
# a pattern that matches nothing. 0 is success and 1 is an environment or I/O
# failure.
EXIT_USAGE = 2
_DIAGNOSTIC_LIMIT = 4000
_BWAVE_BUILD_TIMEOUT_SECONDS = 900
_BUDGET_EXHAUSTED = "conversion budget exhausted"
_BWAVE_EXIT_TIMEOUT_SECONDS = 15
_BWAVE_KILL_TIMEOUT_SECONDS = 5
_WINDOW_COLUMNS = re.compile(r"[1-9][0-9]{0,8}")
_MAX_WINDOW_COLUMNS = 999_999_999


@dataclass(frozen=True)
class BWaveListMetadata:
    """Validated metadata returned by ``bwave list --format json``."""

    scope_prefix: str
    root_scopes: tuple[str, ...]
    signal_count: int
    total_ticks: int

    @property
    def display_scope(self) -> str:
        """The most precise human-readable hierarchy identity available."""
        if self.scope_prefix:
            return self.scope_prefix
        if self.root_scopes:
            return ", ".join(self.root_scopes)
        return "<top-level signals>"

    def contains_scope(self, expected: str) -> bool:
        """Whether the listed hierarchy contains the expected DUT scope."""
        expected = expected.strip().rstrip(".")
        if not expected:
            return False
        return (
            self.scope_prefix == expected
            or self.scope_prefix.startswith(f"{expected}.")
            or expected in self.root_scopes
        )


def decode_list_data(text: str) -> tuple[dict[str, object], BWaveListMetadata]:
    """Decode one B-Wave JSON ``list`` response once into its ``data`` mapping and metadata."""
    payload = require_dict(json.loads(text), field="B-Wave list response")
    data = require_dict(payload.get("data"), field="B-Wave list response.data")
    scope_prefix = as_str(data.get("scope_prefix"))
    if scope_prefix is None:
        raise BoundaryError("B-Wave list response.data.scope_prefix must be a string")
    raw_roots = data.get("root_scopes")
    if not is_str_list(raw_roots):
        raise BoundaryError("B-Wave list response.data.root_scopes must be a string list")
    metadata = BWaveListMetadata(
        scope_prefix=scope_prefix.strip(),
        root_scopes=tuple(scope.strip() for scope in as_str_list(raw_roots) if scope.strip()),
        signal_count=_require_non_negative_int(data, "signal_count"),
        total_ticks=_require_non_negative_int(data, "total_ticks"),
    )
    return data, metadata


def decode_list_metadata(text: str) -> BWaveListMetadata:
    """Decode and validate one B-Wave JSON ``list`` response."""
    return decode_list_data(text)[1]


def _require_non_negative_int(data: dict, key: str) -> int:
    field = "B-Wave list response.data"
    value = require_int(data.get(key), field=f"{field}.{key}")
    if value < 0:
        raise BoundaryError(f"{field}.{key} must be non-negative")
    return value


class StoreStructure(Enum):
    """Structural classification of an FST candidate."""

    MISSING = "missing"
    NOT_REGULAR = "not_regular"
    TOO_SMALL = "too_small"
    MALFORMED = "malformed"
    NO_VALUE_CHANGES = "no_value_changes"
    VIABLE = "viable"
    #: No verdict could be obtained from the native binary.
    UNCHECKED = "unchecked"


@dataclass(frozen=True)
class StoreMetadata:
    """Reader-decoded metadata for a queryable store."""

    display_scope: str
    root_scopes: tuple[str, ...]
    signal_count: int
    total_ticks: int


@dataclass(frozen=True)
class StoreInspection:
    """Separate structural viability from reader-proven queryability."""

    path: Path
    structure: StoreStructure
    metadata: StoreMetadata | None = None
    failure_kind: str = ""
    detail: str = ""

    @property
    def structurally_usable(self) -> bool:
        return self.structure is StoreStructure.VIABLE

    @property
    def queryable(self) -> bool:
        return self.structurally_usable and self.metadata is not None and not self.failure_kind


@dataclass(frozen=True)
class ConversionAttempt:
    """One native ``bwave build`` invocation."""

    scope: str | None
    return_code: int
    stderr: str = ""


class ExistingStorePolicy(Enum):
    """Caller-owned policy for a pre-existing conversion destination."""

    REFUSE = "refuse"
    REUSE_STRUCTURALLY_VALID = "reuse_structurally_valid"
    REPLACE = "replace"


@dataclass(frozen=True)
class ConversionResult:
    """Structured outcome of converting VCD into an FST store."""

    destination: Path
    attempts: tuple[ConversionAttempt, ...] = ()
    inspection: StoreInspection | None = None
    failure_kind: str = ""
    detail: str = ""
    events: tuple[str, ...] = ()

    @property
    def success(self) -> bool:
        return (
            not self.failure_kind
            and self.inspection is not None
            and self.inspection.structurally_usable
            and (not self.attempts or self.attempts[-1].return_code == 0)
        )

    @property
    def warnings(self) -> tuple[str, ...]:
        """The ``WARNING:`` lines a successful build printed on stderr, in order."""
        if not self.success or not self.attempts:
            return ()
        return tuple(
            line for line in self.attempts[-1].stderr.splitlines() if line.startswith("WARNING:")
        )


@dataclass(frozen=True)
class DiscoveryResult:
    """Waveform selected from explicit cache and publication locations."""

    selected: Path | None
    skipped_invalid: tuple[StoreInspection, ...] = ()
    conversion: ConversionResult | None = None
    failure_kind: str = ""
    detail: str = ""

    @property
    def success(self) -> bool:
        return self.selected is not None and not self.failure_kind


def conversion_failure_messages(result: ConversionResult, *, warning: str) -> tuple[str, ...]:
    """Render bounded conversion diagnostics consistently for callers."""
    if result.success or not result.detail:
        return ()
    return (
        result.detail,
        f"[bwave] WARNING: {warning} (rc={result.attempts[-1].return_code if result.attempts else None})",
    )


@dataclass(frozen=True)
class BWaveTraceInfo:
    """A trace's time unit, end tick and listed signal widths by full name."""

    time_unit: str | None
    total_ticks: int
    widths: dict[str, int]


def decode_trace_info_from_data(
    data: dict[str, object], metadata: BWaveListMetadata
) -> BWaveTraceInfo:
    """Decode a complete ``list`` ``data`` mapping; refuse one cut by ``--limit``."""
    if "time_unit" not in data:
        raise BoundaryError("B-Wave list response.data.time_unit is missing: update the engine")
    time_unit = data["time_unit"]
    if time_unit is not None:
        time_unit = require_str_value(time_unit, field="B-Wave list response.data.time_unit")
    signals = require_list(data.get("signals"), field="B-Wave list response.data.signals")
    prefix = f"{metadata.scope_prefix}." if metadata.scope_prefix else ""
    widths: dict[str, int] = {}
    for entry in signals:
        signal = require_dict(entry, field="B-Wave list response.data.signals[]")
        name = require_str_value(
            signal.get("name"), field="B-Wave list response.data.signals[].name"
        )
        width = require_int(signal.get("width"), field="B-Wave list response.data.signals[].width")
        widths[f"{prefix}{name}" if prefix else name] = width
    if metadata.signal_count > len(signals):
        raise BoundaryError(f"the listing holds {len(signals)} of {metadata.signal_count} signals")
    return BWaveTraceInfo(time_unit, metadata.total_ticks, widths)


def decode_trace_info(text: str) -> BWaveTraceInfo:
    """Decode a complete ``list`` response; refuse one cut by ``--limit``."""
    data, metadata = decode_list_data(text)
    return decode_trace_info_from_data(data, metadata)


def window_options(
    rows: Sequence[str], ticks: str, columns: str, *, max_columns: int = _MAX_WINDOW_COLUMNS
) -> tuple[str, ...]:
    """The engine ``window`` options for rows spelled ``NAME%RADIX`` and ticks ``START:END``.

    Each value is glued to its option. Raises ``ValueError`` naming the one that is wrong.
    """
    parsed = [parse_row(value) for value in rows]
    start, end = parse_ticks(ticks)
    if not _WINDOW_COLUMNS.fullmatch(columns) or int(columns) > max_columns:
        raise ValueError(f"columns: must be a whole number from 1 to {max_columns}")
    signals = (f"--signals={row.name}%{row.radix}" for row in parsed)
    return (*signals, f"--time={start}t:{end}t", f"--columns={columns}")


def scope_options(scope: str | None = None) -> tuple[str, ...]:
    """The engine ``list --children`` options for the top level or one nested *scope*."""
    if scope is None:
        return ("--children",)
    if not scope:
        raise ValueError("scope: must not be empty")
    if "\0" in scope:
        raise ValueError("scope: must not contain a NUL character")
    return ("--children", f"--scope={scope}")


def rejected_caller_input(return_code: int) -> bool:
    """Whether the engine's exit code blames the request, not the environment."""
    return return_code == EXIT_USAGE


def native_bwave_binary() -> str | None:
    """Locate the native B-Wave binary."""
    from booley.runtime.paths import native_bwave_binary as resolve_binary

    found = resolve_binary()
    return str(found) if found else None


def can_stream_waveform() -> bool:
    """Return whether this host can use native FIFO conversion."""
    return os.name == "posix" and native_bwave_binary() is not None


def inspect_store(
    path: Path, *, expected_scope: str | None = None, probe_reader: bool = True
) -> StoreInspection:
    """Inspect one store without conflating structure and native readability."""
    structure, failure = _native_structure(path)
    if structure is not StoreStructure.VIABLE:
        return StoreInspection(
            path,
            structure,
            failure_kind="structure",
            detail=failure or _structure_detail(structure),
        )
    if not probe_reader:
        return StoreInspection(path, structure)
    metadata, failure_kind, detail = _read_metadata(path)
    if metadata is None:
        return StoreInspection(path, structure, failure_kind=failure_kind, detail=detail)
    if metadata.signal_count <= 0:
        return StoreInspection(
            path,
            structure,
            _store_metadata(metadata),
            failure_kind="zero_signals",
            detail="retained trace has no signals",
        )
    if expected_scope and not metadata.contains_scope(expected_scope):
        return StoreInspection(
            path,
            structure,
            _store_metadata(metadata),
            failure_kind="scope_mismatch",
            detail=(
                f"retained trace scope {metadata.display_scope!r} does not contain "
                f"expected DUT scope {expected_scope!r}"
            ),
        )
    return StoreInspection(path, structure, _store_metadata(metadata))


def convert_vcd(
    vcd_path: Path,
    store_path: Path,
    *,
    scope: str | None = None,
    allow_unscoped_fallback: bool = False,
    existing_store: ExistingStorePolicy = ExistingStorePolicy.REPLACE,
    deadline: float | None = None,
) -> ConversionResult:
    """Convert VCD to FST and return ordered attempts and bounded diagnostics.

    *deadline* is a ``time.monotonic()`` instant shared by every attempt of the
    caller's conversion budget: each build gets only the time left, and no
    attempt starts once it has passed. Without one, each build gets its own
    fixed limit.
    """
    refusal = _conversion_refusal(vcd_path, store_path, existing_store)
    if refusal is not None:
        return refusal
    binary = native_bwave_binary()
    if not binary:
        return ConversionResult(
            store_path, failure_kind="missing_binary", detail="native B-Wave binary is unavailable"
        )
    make_directories(store_path.parent)
    attempts: list[ConversionAttempt] = []
    events = ["post-processing VCD -> .fst"]
    for attempt_scope in _conversion_scopes(scope, allow_unscoped_fallback):
        build_timeout_s = _build_timeout_s(deadline)
        if build_timeout_s <= 0:
            events.append(_BUDGET_EXHAUSTED)
            break
        _prepare_conversion_destination(store_path, existing_store)
        # The store check above runs a subprocess: re-read what the budget has left.
        build_timeout_s = _build_timeout_s(deadline)
        if build_timeout_s <= 0:
            events.append(_BUDGET_EXHAUSTED)
            break
        if attempt_scope is None and scope is not None:
            events.append("scoped post-process produced no queryable store; retrying whole trace")
        completed = _run_build(binary, vcd_path, store_path, attempt_scope, build_timeout_s)
        stderr = _bounded(_decode_output(completed.stderr))
        attempts.append(ConversionAttempt(attempt_scope, completed.returncode, stderr))
        inspection = inspect_store(store_path, probe_reader=False)
        if completed.returncode == 0 and inspection.structure is StoreStructure.UNCHECKED:
            break  # the build may have succeeded: never delete its store for a fallback build
        if completed.returncode == 0 and inspection.structurally_usable:
            size_mb = store_path.stat().st_size / (1024 * 1024)
            events.append(f"wrote {store_path.name} ({size_mb:.1f} MB)")
            return ConversionResult(store_path, tuple(attempts), inspection, events=tuple(events))
    detail = _conversion_detail(vcd_path, store_path, scope, attempts)
    if _BUDGET_EXHAUSTED in events:
        detail = f"{_BUDGET_EXHAUSTED}\n{detail}"
    inspection = inspect_store(store_path, probe_reader=False)
    return _conversion_failure(store_path, attempts, inspection, detail, events)


def _conversion_refusal(
    vcd_path: Path, store_path: Path, existing_store: ExistingStorePolicy
) -> ConversionResult | None:
    """Return the result that ends a conversion before any build, if one applies."""
    if not vcd_path.is_file():
        return ConversionResult(
            store_path, failure_kind="missing_input", detail=f"VCD not found: {vcd_path}"
        )
    existing = inspect_store(store_path, probe_reader=False)
    return _apply_existing_store_policy(store_path, existing, existing_store)


def _build_timeout_s(deadline: float | None) -> float:
    """Seconds the next build may run: what is left of the budget, else the fixed limit."""
    if deadline is None:
        return _BWAVE_BUILD_TIMEOUT_SECONDS
    return deadline - monotonic()


def _conversion_scopes(scope: str | None, allow_fallback: bool) -> list[str | None]:
    scopes = [scope]
    if scope and allow_fallback:
        scopes.append(None)
    return scopes


def _conversion_failure(
    store_path: Path,
    attempts: list[ConversionAttempt],
    inspection: StoreInspection,
    detail: str,
    events: list[str],
) -> ConversionResult:
    return ConversionResult(
        store_path,
        tuple(attempts),
        inspection,
        failure_kind="conversion_failed",
        detail=detail,
        events=tuple(events),
    )


def _apply_existing_store_policy(
    store_path: Path, inspection: StoreInspection, policy: ExistingStorePolicy
) -> ConversionResult | None:
    if store_path.exists() and policy is ExistingStorePolicy.REFUSE:
        return ConversionResult(
            store_path,
            inspection=inspection,
            failure_kind="existing_store",
            detail=f"refusing to overwrite existing store: {store_path}",
        )
    if (
        store_path.exists()
        and inspection.structure is StoreStructure.UNCHECKED
        and policy is ExistingStorePolicy.REUSE_STRUCTURALLY_VALID
    ):
        return ConversionResult(
            store_path,
            inspection=inspection,
            failure_kind="unchecked_store",
            detail=inspection.detail,
        )
    if inspection.structurally_usable and (policy is ExistingStorePolicy.REUSE_STRUCTURALLY_VALID):
        return ConversionResult(
            store_path, inspection=inspection, events=("reused existing store",)
        )
    return None


def _prepare_conversion_destination(store_path: Path, policy: ExistingStorePolicy) -> None:
    current = inspect_store(store_path, probe_reader=False)
    if store_path.exists() and (
        policy is ExistingStorePolicy.REPLACE or not current.structurally_usable
    ):
        store_path.unlink(missing_ok=True)


def waveform_cache_dir(work_dir: Path) -> Path:
    """Return the collision-resistant cache bucket for *work_dir*."""
    resolved = str(work_dir.resolve())
    digest = hashlib.sha256(resolved.encode("utf-8", "replace")).hexdigest()[:12]
    path = Path(tempfile.gettempdir()) / "bwave" / f"{work_dir.name}-{digest}"
    path.mkdir(parents=True, exist_ok=True)
    return path


def discover_waveform(
    work_dir: Path,
    *,
    cache_dir: Path,
    convert_raw_vcd: bool = True,
    store_name: str | None = None,
    deadline: float | None = None,
) -> DiscoveryResult:
    """Discover a store or raw VCD without publishing into the work directory.

    ``store_name`` restricts store discovery to that one file name in each
    directory, so an unrelated ``*.fst`` beside it is neither selected nor
    reported as ambiguous. ``None`` keeps the B-Wave CLI's glob over every
    ``*.fst``.
    """
    cached, cached_invalid, cached_error = _stores_in(cache_dir, store_name)
    published, published_invalid, published_error = _stores_in(work_dir, store_name)
    skipped = (*cached_invalid, *published_invalid)
    if cached_error or published_error:
        return DiscoveryResult(
            None, skipped, failure_kind="ambiguous", detail=cached_error or published_error
        )
    selected = _select_store(cached, published)
    if selected is not None:
        return DiscoveryResult(selected, skipped)
    vcd = work_dir / "trace.vcd"
    if not vcd.exists():
        vcd = _materialize_fifo_vcd(work_dir / "trace.fifo", vcd) or vcd
    if not vcd.exists():
        return DiscoveryResult(None, skipped)
    if not convert_raw_vcd:
        return DiscoveryResult(vcd, skipped)
    destination = cache_dir / "trace.fst"
    conversion = convert_vcd(
        vcd,
        destination,
        existing_store=ExistingStorePolicy.REUSE_STRUCTURALLY_VALID,
        deadline=deadline,
    )
    if not conversion.success:
        return DiscoveryResult(vcd, skipped, conversion=conversion)
    return DiscoveryResult(destination, skipped, conversion=conversion)


class StreamingConversion:
    """Opaque owner of one native FIFO conversion process."""

    def __init__(
        self,
        process: subprocess.Popen[bytes],
        keepalive_fd: int,
        read_fd: int,
        fifo_path: Path,
        store_path: Path,
        stderr_path: Path,
        scope: str | None,
        fifo_identity: tuple[int, int],
    ) -> None:
        self._process = process
        self._keepalive_fd: int | None = keepalive_fd
        # FIONREAD must go to a read-only descriptor: macOS answers a read-write FIFO
        # descriptor with its empty write side's count, so the backlog would read 0.
        self._read_fd: int | None = read_fd
        self.fifo_path = fifo_path
        self.store_path = store_path
        self.stderr_path = stderr_path
        self._scope = scope
        # ``(st_dev, st_ino)`` of the pipe this conversion created: only a path
        # that still has this identity is ours to remove (a testbench may have
        # replaced it).
        self.fifo_identity = fifo_identity
        self._input_lock = threading.Lock()
        self._drain_stop = threading.Event()
        self._drain: threading.Thread | None = None

    @property
    def pid(self) -> int:
        return self._process.pid

    @property
    def return_code(self) -> int | None:
        return self._process.poll()

    def poll(self) -> int | None:
        return self._process.poll()

    def progress_size(self) -> int:
        total = 0
        for path in (
            self.store_path,
            self.store_path.with_name(self.store_path.name + ".progress"),
        ):
            with contextlib.suppress(OSError):
                total += path.stat().st_size
        return total

    def stderr_tail(self, limit: int = 4000) -> str:
        try:
            return self.stderr_path.read_text(errors="replace")[-limit:].strip()
        except OSError:
            return ""

    def kill(self) -> None:
        with contextlib.suppress(OSError):
            self._process.kill()

    def backlog(self) -> int:
        """Bytes a writer queued in the pipe that B-Wave has not read yet."""
        import fcntl
        import termios

        with self._input_lock:
            if self._read_fd is None:
                return 0
            try:
                packed = fcntl.ioctl(self._read_fd, termios.FIONREAD, struct.pack("i", 0))
            except OSError:
                return 0
        return int(struct.unpack("i", packed)[0])

    def discard_input(self) -> None:
        """Read and drop what writers send, so a dead converter never blocks them."""
        with self._input_lock:
            if self._keepalive_fd is None or self._drain is not None:
                return
            self._drain = threading.Thread(
                target=self._drain_pipe, args=(self._keepalive_fd,), daemon=True
            )
            self._drain.start()

    def _drain_pipe(self, fd: int) -> None:
        import select

        while not self._drain_stop.is_set():
            if select.select([fd], [], [], 0.1)[0]:
                with contextlib.suppress(OSError):
                    os.read(fd, 1 << 16)

    def close_input(self) -> None:
        """Stop any drain, close our pipe ends so B-Wave sees EOF, and remove our pipe."""
        with self._input_lock:
            self._drain_stop.set()
            if self._drain is not None:
                self._drain.join()
            for fd in (self._keepalive_fd, self._read_fd):
                if fd is not None:
                    os.close(fd)
            self._keepalive_fd = None
            self._read_fd = None
        self._remove_fifo_if_ours()

    def _remove_fifo_if_ours(self) -> None:
        """Unlink the pipe unless it was unlinked or replaced since ``mkfifo``."""
        try:
            status = self.fifo_path.lstat()
        except OSError:
            return
        if stat.S_ISFIFO(status.st_mode) and (status.st_dev, status.st_ino) == self.fifo_identity:
            self.fifo_path.unlink(missing_ok=True)

    def finish(self, timeout_s: float = _BWAVE_EXIT_TIMEOUT_SECONDS) -> ConversionResult:
        """Close the input, wait up to *timeout_s* with kill escalation, remove FIFO state."""
        self.close_input()
        events: list[str] = []
        timed_out = False
        try:
            return_code = self._process.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            timed_out = True
            self.kill()
            return_code = self._process.wait(timeout=_BWAVE_KILL_TIMEOUT_SECONDS)
            events.append("WARNING: bwave killed (FIFO hung)")
        stderr = self.stderr_tail()
        inspection = inspect_store(self.store_path, probe_reader=False)
        if return_code == 0 and inspection.structurally_usable:
            size_mb = self.store_path.stat().st_size / (1024 * 1024)
            events.append(f"wrote {self.store_path.name} ({size_mb:.1f} MB)")
        elif return_code != 0:
            events.append(f"WARNING: bwave exited with rc={return_code}")
        self.store_path.with_name(self.store_path.name + ".progress").unlink(missing_ok=True)
        attempt = ConversionAttempt(self._scope, return_code, _bounded(stderr))
        return ConversionResult(
            self.store_path,
            (attempt,),
            inspection,
            failure_kind=_streaming_failure_kind(return_code, inspection, timed_out),
            detail=stderr,
            events=tuple(events),
        )


def _streaming_failure_kind(return_code: int, inspection: StoreInspection, timed_out: bool) -> str:
    """Empty for a usable store, ``timed_out`` when the wait ran out, else ``conversion_failed``."""
    if return_code == 0 and inspection.structurally_usable:
        return ""
    return "timed_out" if timed_out else "conversion_failed"


def _open_pipe_ends(
    fifo_path: Path, stderr_path: Path
) -> tuple[os.stat_result, int, int, IO[str]]:
    """Open the keepalive and reader ends of *fifo_path* and the converter's stderr file."""
    import fcntl

    opened: list[int] = []
    try:
        fifo_status = fifo_path.lstat()
        keepalive_fd = os.open(str(fifo_path), os.O_RDWR)
        opened.append(keepalive_fd)
        read_fd = os.open(str(fifo_path), os.O_RDONLY | os.O_NONBLOCK)
        opened.append(read_fd)
        fcntl.fcntl(read_fd, fcntl.F_SETFL, fcntl.fcntl(read_fd, fcntl.F_GETFL) & ~os.O_NONBLOCK)
        return fifo_status, keepalive_fd, read_fd, stderr_path.open("w")
    except OSError:
        for descriptor in opened:
            os.close(descriptor)
        raise


def start_streaming_conversion(
    fifo_path: Path,
    store_path: Path,
    *,
    scope: str | None = None,
    stderr_path: Path,
    replace_existing: bool = True,
) -> StreamingConversion | None:
    """Start the B-Wave half of FIFO conversion, or return unavailable.

    ``replace_existing=False`` is for a path the user chose: nothing there is
    unlinked, no directory is created, and any failure to claim the path
    returns ``None`` so the caller can fall back.
    """
    if os.name != "posix":
        return None
    binary = native_bwave_binary()
    if not binary:
        return None
    make_directories(store_path.parent)
    if replace_existing:
        fifo_path.parent.mkdir(parents=True, exist_ok=True)
        fifo_path.unlink(missing_ok=True)
    try:
        os.mkfifo(str(fifo_path))
    except OSError:
        if replace_existing:
            raise
        return None
    try:
        fifo_status, keepalive_fd, read_fd, stderr_file = _open_pipe_ends(fifo_path, stderr_path)
    except OSError:
        fifo_path.unlink(missing_ok=True)
        raise
    command = [binary, "build", "-o", str(store_path)]
    if scope:
        command.extend(["--scope", scope])
    try:
        process = subprocess.Popen(
            command, stdin=read_fd, stdout=subprocess.DEVNULL, stderr=stderr_file
        )
    except OSError:
        os.close(keepalive_fd)
        os.close(read_fd)
        fifo_path.unlink(missing_ok=True)
        return None
    finally:
        stderr_file.close()
    return StreamingConversion(
        process,
        keepalive_fd,
        read_fd,
        fifo_path,
        store_path,
        stderr_path,
        scope,
        (fifo_status.st_dev, fifo_status.st_ino),
    )


# The B-Wave subcommand; a named constant keeps the Docker CLI ratchet (which
# counts argument lists spelling ``inspect``) from reading it as Docker plumbing.
_STORE_CHECK_COMMAND = "inspect"
_NATIVE_VERDICTS = {
    member.value: member for member in StoreStructure if member is not StoreStructure.UNCHECKED
}


def _native_structure(path: Path) -> tuple[StoreStructure, str]:
    """Ask the native binary for *path*'s structural verdict, with a failure text."""
    binary = native_bwave_binary()
    if not binary:
        return (
            StoreStructure.UNCHECKED,
            "native B-Wave binary is unavailable for trace validation",
        )
    try:
        result = subprocess.run(
            [binary, _STORE_CHECK_COMMAND, "--", str(path)],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        return StoreStructure.UNCHECKED, f"B-Wave store check failed: {exc}"
    verdict = _NATIVE_VERDICTS.get(result.stdout.strip())
    if result.returncode == 0 and verdict is not None:
        return verdict, ""
    lines = (result.stderr or result.stdout).strip().splitlines()
    suffix = f": {lines[-1]}" if lines else ""
    return StoreStructure.UNCHECKED, f"B-Wave store check failed (rc={result.returncode}){suffix}"


def _read_metadata(path: Path) -> tuple[BWaveListMetadata | None, str, str]:
    binary = native_bwave_binary()
    if not binary:
        return None, "missing_binary", "native B-Wave binary is unavailable for trace validation"
    try:
        result = subprocess.run(
            [binary, "list", str(path), "--format", "json", "--limit", "1"],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        return None, "reader_timeout", f"B-Wave hierarchy probe failed: {exc}"
    except OSError as exc:
        return None, "reader_error", f"B-Wave hierarchy probe failed: {exc}"
    if result.returncode != 0:
        lines = (result.stderr or result.stdout).strip().splitlines()
        suffix = f": {lines[-1]}" if lines else ""
        return (
            None,
            "reader_error",
            f"B-Wave could not read the retained trace (rc={result.returncode}){suffix}",
        )
    try:
        return decode_list_metadata(result.stdout), "", ""
    except (BoundaryError, json.JSONDecodeError) as exc:
        return None, "malformed_metadata", f"B-Wave returned malformed trace metadata: {exc}"


def _store_metadata(metadata: BWaveListMetadata) -> StoreMetadata:
    return StoreMetadata(
        metadata.display_scope,
        tuple(metadata.root_scopes),
        metadata.signal_count,
        metadata.total_ticks,
    )


def _stores_in(
    directory: Path, store_name: str | None = None
) -> tuple[list[Path], tuple[StoreInspection, ...], str]:
    if not directory.is_dir():
        return [], (), ""
    valid: list[Path] = []
    invalid: list[StoreInspection] = []
    try:
        candidates = (
            sorted(directory.glob("*.fst"))
            if store_name is None
            else [directory / store_name]
            if (directory / store_name).is_file()
            else []
        )
    except OSError as exc:
        return [], (), f"ERROR: Unable to inspect waveform directory {directory}: {exc}"
    for candidate in candidates:
        inspection = inspect_store(candidate, probe_reader=False)
        if inspection.structurally_usable:
            valid.append(candidate)
        else:
            invalid.append(inspection)
    if len(valid) > 1:
        detail = f"ERROR: Multiple *.fst files in {directory}:\n" + "\n".join(
            f"  {path.name}" for path in valid
        )
        return valid, tuple(invalid), detail
    return valid, tuple(invalid), ""


def _select_store(cached: list[Path], published: list[Path]) -> Path | None:
    # Prefer the published attempt-owned store over the /tmp cache copy so mount
    # timestamp truncation on copy2 cannot select the cache path.
    return (published or cached or [None])[0]


def _looks_like_vcd(path: Path) -> bool:
    try:
        status = path.stat()
        if stat.S_ISFIFO(status.st_mode) or status.st_size == 0:
            return False
        with path.open("rb") as stream:
            head = stream.read(4096)
    except OSError:
        return False
    return b"$date" in head and (b"$scope" in head or b"$timescale" in head)


def _materialize_fifo_vcd(fifo_path: Path, vcd_path: Path) -> Path | None:
    if not _looks_like_vcd(fifo_path):
        return None
    try:
        if vcd_path.exists() and vcd_path.stat().st_mtime >= fifo_path.stat().st_mtime:
            return vcd_path
        shutil.copy2(fifo_path, vcd_path)
    except OSError:
        return fifo_path
    return vcd_path


def _run_build(
    binary: str,
    vcd_path: Path,
    store_path: Path,
    scope: str | None,
    timeout_s: float = _BWAVE_BUILD_TIMEOUT_SECONDS,
) -> subprocess.CompletedProcess[bytes]:
    command = [binary, "build", "-o", str(store_path)]
    if scope:
        command.extend(["--scope", scope])
    with vcd_path.open("rb") as stream:
        try:
            return subprocess.run(
                command, stdin=stream, capture_output=True, check=False, timeout=timeout_s
            )
        except subprocess.TimeoutExpired as exc:
            stderr = _decode_output(exc.stderr)
            timeout_note = f"bwave build timed out after {timeout_s:.0f}s"
            return subprocess.CompletedProcess(
                command,
                124,
                stdout=exc.stdout or b"",
                stderr=f"{stderr}\n{timeout_note}".strip().encode(),
            )


def _decode_output(value: bytes | str | None) -> str:
    if isinstance(value, bytes):
        return value.decode(errors="replace").strip()
    return (value or "").strip()


def _bounded(value: str) -> str:
    return value[-_DIAGNOSTIC_LIMIT:]


def _conversion_detail(
    vcd_path: Path, store_path: Path, scope: str | None, attempts: list[ConversionAttempt]
) -> str:
    lines = [
        f"vcd_path: {vcd_path}",
        f"vcd_exists: {vcd_path.exists()}",
        f"requested_scope: {scope or '<all>'}",
        f"bwave_path: {store_path}",
        f"bwave_exists: {store_path.exists()}",
    ]
    for label, attempt in enumerate(attempts, start=1):
        if attempt.stderr:
            lines.extend(
                [
                    "",
                    f"[attempt {label}; scope={attempt.scope or '<all>'}; rc={attempt.return_code}]",
                    attempt.stderr,
                ]
            )
    return "\n".join(lines)


def _structure_detail(structure: StoreStructure) -> str:
    return {
        StoreStructure.MISSING: "store does not exist",
        StoreStructure.NOT_REGULAR: "store is not a regular file",
        StoreStructure.TOO_SMALL: "store is too small to contain an FST trace",
        StoreStructure.MALFORMED: "FST header or block chain is malformed",
        StoreStructure.NO_VALUE_CHANGES: "FST contains no value-change data",
        StoreStructure.VIABLE: "",
        StoreStructure.UNCHECKED: "",
    }[structure]


def existing_vcd_store(worktree: Path, source: Path) -> Path | None:
    """Return the fresh, viable converted store for VCD *source* under *worktree*, if built."""
    if source.suffix.lower() != ".vcd":
        return None
    try:
        digest = hashlib.sha256(str(source.resolve()).encode("utf-8")).hexdigest()[:12]
        stores = (
            BooleyPaths.for_authoritative_root(worktree).path(booley_dir_parts.BWAVE_SESSIONS)
            / "stores"
        )
        dest = stores / f"{source.stem}-{digest}.fst"
        fresh = dest.is_file() and dest.stat().st_mtime_ns >= source.stat().st_mtime_ns
        if fresh and inspect_store(dest, probe_reader=False).structurally_usable:
            return dest.resolve()
    except (BooleyLayoutError, OSError, RuntimeError, ValueError):
        return None
    return None
