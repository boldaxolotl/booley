#!/usr/bin/env python3
"""
bwave trace-session + marker persistence.

Owns the "persist/lookup registered traces and named markers on disk"
responsibility, split out of ``cli.py`` (which keeps trace *discovery* and
the CLI dispatch layer). Concretely this module holds:

  - The on-disk session store (``SessionStore``) and its load/save primitives.
  - Trace registration under named aliases (``register`` subcommand).
  - Named markers CRUD for an alias (``markers`` subcommand).

Consumers:
  - ``booley.bwave.cli`` re-exports these symbols for backward compatibility
    and calls a few of them from its CLI dispatch / marker-resolution code.
  - ``booley.bwave.gui_view`` and ``booley.bwave.gui_selection`` resolve
    aliases, Markers, and trace directories through it.
  - ``booley.flows.sim.bwave_registration`` calls ``register_trace`` to register
    a traced simulation run's waveforms into the run's own checkout store.

This module imports nothing from ``booley.bwave.cli``: the native-binary call
plumbing and command tables live in ``booley.bwave.native_query``, and the trace
lookup shared by register, query, and gui lives here.

Store location (issue #3483): every checkout keeps its own sessions, so
``@<target>`` and the default session are that checkout's latest traced run.
The store is ``<Booley Directory>/build/bwave/bwave_sessions.json`` of the
checkout that registers or reads. Outside any Project (no Git checkout or
initialized directory above the working directory, or a checkout with no
Booley Directory of its own) it is ``<temporary directory>/bwave/``, resolved
at call time and never creating a Booley Directory. A trace inside the checkout
is recorded relative to it, so the checkout can move; any other trace is
recorded as an absolute path.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import shutil
import sys
import tempfile
import time
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, NoReturn

from booley.bwave import native_query
from booley.bwave.contract import decode_list_metadata
from booley.bwave.contract import exit_usage as _exit_usage
from booley.bwave.waveform_store import (
    ExistingStorePolicy,
    StoreStructure,
    conversion_failure_messages,
    convert_vcd,
    discover_waveform,
    inspect_store,
    waveform_cache_dir,
)
from booley.core import booley_dir_parts
from booley.core.atomic_files import keep_unreadable
from booley.core.booley_dir import BooleyPaths, create_build_folder
from booley.core.booley_layout import BooleyLayoutError
from booley.core.boundary import BoundaryError, as_dict
from booley.core.checkout_role import SourceCheckoutProjectError
from booley.core.directories import make_directories
from booley.core.file_lock import release_file_lock, wait_for_file_lock
from booley.core.host_shell import quote_arg
from booley.core.sharing_retry import replace_file, unlink_file, write_file_text
from booley.core.timefmt import format_age, parse_timestamp, utc_now_rfc3339
from booley.runtime.project_discovery import session_store_checkout

# ---------------------------------------------------------------------------
# Session file (named aliases)
# ---------------------------------------------------------------------------
DEFAULT_ALIAS = "_last"
# Commands the CLI wrapper owns (or hands to the Waveform Viewer helper): not valid Marker names.
WRAPPER_COMMANDS = ("register", "markers", "gui")
# Bounded wait for the registration lock: a held lock is another registration.
_LOCK_TIMEOUT_S = 5
# Failures that mean "this directory has no Booley Directory to keep sessions in".
_NO_STORE_ERRORS = (SourceCheckoutProjectError, BooleyLayoutError, OSError)


@dataclass(frozen=True)
class SessionStore:
    """One bwave session file and the checkout its in-checkout traces are relative to."""

    path: Path  # The session JSON; its lock is the sibling ``<name>.lock``.
    checkout: Path | None  # Resolved checkout root; ``None`` for the temporary-directory store.

    def record(self, trace: Path) -> str:
        """The text to store for *trace*: relative to the checkout when inside it."""
        resolved = trace.resolve()
        if self.checkout is not None and resolved.is_relative_to(self.checkout):
            return resolved.relative_to(self.checkout).as_posix()
        return str(resolved)

    def trace_path(self, recorded: str) -> Path:
        """The absolute trace path for a stored entry (inverse of ``record``)."""
        path = Path(recorded)
        if path.is_absolute() or self.checkout is None:
            return path
        return self.checkout / path

    def named_traces(self) -> frozenset[Path]:
        """The traces this store's sessions name, symlinks resolved.

        Empty for the temporary-directory store: it is shared by every checkout outside a
        Project, so it grants nothing.
        """
        if self.checkout is None:
            return frozenset()
        entries: object = _load_sessions(self)  # a hand-edited file may hold any JSON
        sessions = as_dict(entries)
        if sessions is None:
            return frozenset()
        named: set[Path] = set()
        for entry in sessions.values():
            trace = (as_dict(entry) or {}).get("trace")
            if not isinstance(trace, str) or not trace:
                continue
            try:
                named.add(self.trace_path(trace).resolve())
            except (OSError, RuntimeError):  # one unresolvable alias must not refuse the others
                continue
        return frozenset(named)


def _temporary_store() -> SessionStore:
    """The store outside any Project, in the temporary directory current at call time."""
    return SessionStore(Path(tempfile.gettempdir()) / "bwave" / "bwave_sessions.json", None)


def session_store(checkout: Path | None) -> SessionStore:
    """The store in *checkout*'s own Booley Directory, else the temporary-directory store.

    Never creates a Booley Directory: a checkout without one of its own (a
    hand-made worktree, or a Project reached only through ``BOOLEY_DIR``) shares
    nothing with the Main Booley Directory and uses the temporary store.
    """
    if checkout is None:
        return _temporary_store()
    try:
        paths = BooleyPaths.for_authoritative_root(checkout)
        if not paths.checkout_dir.is_dir():
            return _temporary_store()
        root = checkout.resolve()
    except _NO_STORE_ERRORS:
        return _temporary_store()
    return SessionStore(paths.path(booley_dir_parts.BWAVE_SESSIONS) / "bwave_sessions.json", root)


def current_session_store() -> SessionStore:
    """The store of the Project checkout containing the working directory."""
    try:
        checkout = session_store_checkout(Path.cwd())
    except _NO_STORE_ERRORS:
        checkout = None
    return session_store(checkout)


def _load_sessions(store: SessionStore | None = None) -> dict:
    """Load all sessions of *store* (default: the current checkout's), alias -> entry."""
    session_file = (store or current_session_store()).path
    if not session_file.exists():
        return {}
    try:
        return json.loads(session_file.read_text())
    except (json.JSONDecodeError, OSError):
        return {}


def _sessions_for_update(store: SessionStore) -> dict:
    """Load the sessions a registration extends; an unreadable store is kept aside.

    The caller holds the store lock. ``OSError`` other than a missing file
    propagates, so nothing is written over a store that could not be read.
    """
    try:
        data = json.loads(store.path.read_text())
    except FileNotFoundError:
        return {}
    except ValueError:
        data = None
    if isinstance(data, dict):
        return data
    kept = keep_unreadable(store.path)
    print(
        f"[bwave] WARNING: session file {store.path} was unreadable; kept it as {kept}",
        file=sys.stderr,
    )
    return {}


def _save_sessions(data: dict, store: SessionStore | None = None) -> bool:
    """Publish the sessions file atomically (creates the directory if needed).

    The document is written to a sibling temp file and renamed over the store,
    so a concurrent reader sees the old or the new sessions, never a torn file
    that ``_load_sessions`` would read as empty.

    Retries on transient sharing errors — Windows or host-remapped bind mounts
    can transiently lock files when another process holds a handle. Returns
    False (after a warning on stderr) when every attempt was refused; other
    OSErrors propagate.
    """
    store = store or current_session_store()
    session_file = store.path
    if store.checkout is not None:
        create_build_folder(BooleyPaths.for_authoritative_root(store.checkout).checkout_dir)
    make_directories(session_file.parent)
    pending = session_file.with_name(f"{session_file.name}.{os.getpid()}.tmp")
    try:
        try:
            write_file_text(pending, json.dumps(data, indent=2) + "\n")
            replace_file(pending, session_file)
            return True
        except PermissionError:
            pass
    finally:
        unlink_file(pending, missing_ok=True)
    # Non-critical for markers — warn and continue
    print(
        f"[bwave] WARNING: could not write session file {session_file} (PermissionError)",
        file=sys.stderr,
    )
    return False


def register_trace(
    trace: Path, alias: str | None = None, *, store: SessionStore | None = None
) -> str:
    """Register a trace under an alias and make it the default session.

    Used by ``bwave register`` and by a traced ``booley flow sim`` run. The
    load-modify-save runs under an exclusive lock on a sidecar file, so two
    registrations finishing together cannot drop each other's aliases.

    Returns the alias used. Raises ``OSError`` when the store cannot be locked
    or written; the caller decides whether that matters. *store* defaults to the
    current checkout's.
    """
    store = store or current_session_store()
    make_directories(store.path.parent)
    with _store_lock(store):
        return _register_trace_locked(trace, alias, store)


@contextlib.contextmanager
def _store_lock(store: SessionStore) -> Iterator[None]:
    """Hold the exclusive lock on *store*'s sidecar file, the one every writer takes.

    The folder of the store exists. Raises ``OSError`` when the lock file cannot
    be opened or stays busy for ``_LOCK_TIMEOUT_S``.
    """
    lock_path = store.path.with_name(f"{store.path.name}.lock")
    with lock_path.open("a+") as lock:
        wait_for_file_lock(lock, timeout_s=_LOCK_TIMEOUT_S)
        try:
            yield
        finally:
            release_file_lock(lock)


def _register_trace_locked(trace: Path, alias: str | None, store: SessionStore) -> str:
    """Load-modify-save one registration; the caller holds the store lock."""
    sessions = _sessions_for_update(store)
    alias = alias or DEFAULT_ALIAS
    entry = {"trace": store.record(trace), "registered_at": utc_now_rfc3339()}
    # Preserve existing markers
    if alias in sessions and "markers" in sessions[alias]:
        entry["markers"] = sessions[alias]["markers"]
    sessions[alias] = entry
    if alias != DEFAULT_ALIAS:
        if DEFAULT_ALIAS not in sessions:
            sessions[DEFAULT_ALIAS] = entry
        else:
            # Update _last trace but keep its own markers
            sessions[DEFAULT_ALIAS]["trace"] = entry["trace"]
            sessions[DEFAULT_ALIAS]["registered_at"] = entry["registered_at"]
    if not _save_sessions(sessions, store):
        raise OSError(f"could not write session file {store.path} (PermissionError)")
    return alias


# ---------------------------------------------------------------------------
# Subcommand: register
# ---------------------------------------------------------------------------
def _trace_identity(trace: Path) -> str:
    """Top-level scope(s) recorded in *trace*, or "" when unreadable/empty.

    Registration is the only moment where a wrong trace is cheap to notice,
    so print what design the file actually contains. A common prefix is useful
    when one exists; otherwise retain every first-level root (Cocotb/Verilator
    normally exposes ``$rootio`` beside the DUT).
    """
    import subprocess

    try:
        result = subprocess.run(
            [*native_query.bwave_cmd(), "list", str(trace), "--format", "json", "--limit", "1"],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired, SystemExit):
        return ""
    if result.returncode != 0:
        # Surface why the probe failed (e.g. a truncated store's cause plus
        # rebuild hint) instead of leaving only the generic warning below.
        cause = result.stderr.strip().splitlines()[-1:] if result.stderr else []
        if cause:
            print(f"[bwave] WARNING: {cause[0]}", file=sys.stderr)
        return ""
    try:
        metadata = decode_list_metadata(result.stdout)
        return metadata.display_scope if metadata.signal_count > 0 else ""
    except (BoundaryError, json.JSONDecodeError):
        return ""


def _headeronly_store_note(directory: Path) -> str:
    """Name .fst files find_trace silently skipped as unqueryable, or "".

    ``find_trace`` filters stores through structural inspection, so a header-only
    trace.fst is invisible to the directory search: the lookup falls back to
    the raw VCD (or to "no trace found") and the resulting message blames the
    wrong thing. This note restores the real diagnosis — the direct-file
    registration path already explains header-only stores; the directory path
    must not hide the same story.
    """
    try:
        skipped = sorted(
            f
            for f in directory.glob("*.fst")
            if not inspect_store(f, probe_reader=False).structurally_usable
        )
    except OSError:
        return ""
    if not skipped:
        return ""
    names = ", ".join(f.name for f in skipped[:3])
    return (
        f"\nNOTE: {names} exists here but is not a queryable store (FST header "
        "missing or no signal data). A header-only trace.fst is what a "
        "Verilator sim traced via the auto-generated --main writes — re-run "
        "the sim with a custom C++ --exe main that drives tracing."
    )


def _resolve_raw_vcd(trace: Path, build: bool, diagnostics: str = "") -> Path:
    """Turn a raw ``.vcd`` into a registerable store, or exit non-zero.

    Registering a raw VCD used to succeed (rc=0) with a NOTE on stderr, leaving
    a booby-trapped alias: every later query against it dies with "requires a
    built waveform store". A scripted caller that checks exit codes — which is
    the point of exit codes — sees a green register and a red query it did not
    cause. So register now guarantees its own contract: the alias it binds is
    queryable, or the command fails.

    The conversion is opt-in (``--build``) rather than automatic because
    ``bwave build`` on a multi-GB VCD is minutes of CPU and a new multi-GB file
    written next to the user's trace — too big a side effect to perform because
    someone typed ``register``.

    *diagnostics* is appended to the refusal. A sim directory only ever resolves
    to a raw VCD when :meth:`TraceSession.find` already TRIED the conversion and
    it failed, so telling that caller to "build one first" without saying what
    went wrong sends them at a command that just failed.
    """
    out = trace.with_suffix(".fst")
    trace_arg, out_arg = quote_arg(str(trace)), quote_arg(str(out))
    if not build:
        _exit_usage(
            f"ERROR: {trace.name} is a raw VCD; the query engine needs a built "
            f".fst store, so registering it would bind an unqueryable alias.\n"
            f"Build one first, then register it:\n"
            f"  bwave build {trace_arg} -o {out_arg}\n"
            f"  bwave register {out_arg} --as ALIAS\n"
            f"Or let register do both: bwave register {trace_arg} --as ALIAS --build" + diagnostics
        )
    if out.exists():
        # --build writes unscoped (scope=None), so silently overwriting would
        # destroy a store someone deliberately built with `bwave build --scope`
        # — and there is no way to tell the two apart from here. Refuse: the
        # user either wants that store (register it) or wants it gone (say so).
        _exit_usage(
            f"ERROR: refusing to overwrite the existing {out} with --build "
            f"(it may have been built with a different --scope).\n"
            f"Register the store that is already there:\n"
            f"  bwave register {out_arg} --as ALIAS\n"
            f"Or rebuild it deliberately, then register:\n"
            f"  bwave build {trace_arg} -o {out_arg}"
        )
    print(f"[bwave] building {out.name} from {trace.name} (--build) ...", file=sys.stderr)
    result = convert_vcd(trace, out, existing_store=ExistingStorePolicy.REFUSE)
    for event in result.events:
        print(f"[bwave] {event}")
    if not result.success:
        (trace.parent / "trace.fst.stderr").write_text(result.detail + "\n", encoding="utf-8")
        sys.exit(
            f"ERROR: could not build a queryable store from {trace}.\n"
            f"Run `bwave build {trace_arg} -o {out_arg}` directly to see the failure."
            + diagnostics
        )
    return out


def find_trace(work_dir: Path, *, progress_stream: IO[str] | None = None) -> Path | None:
    """Find and, when needed, convert a waveform for CLI registration."""
    stream = sys.stdout if progress_stream is None else progress_stream
    result = discover_waveform(work_dir, cache_dir=waveform_cache_dir(work_dir))
    if result.failure_kind == "ambiguous":
        sys.exit(result.detail)
    if result.conversion is not None:
        for event in result.conversion.events:
            print(f"[bwave] {event}", file=stream)
        for message in conversion_failure_messages(
            result.conversion, warning="VCD conversion failed"
        ):
            print(message, file=sys.stderr)
    if result.conversion is not None and result.conversion.success and result.selected:
        return _publish_discovered_store(work_dir, result.selected)
    return result.selected


def _publish_discovered_store(work_dir: Path, selected: Path) -> Path:
    """Materialize a converted result for the CLI's legacy registration path."""
    published = work_dir / "trace.fst"
    try:
        if selected.resolve() != published.resolve():
            shutil.copy2(selected, published)
        return published
    except OSError:
        return selected


def _trace_diagnostics(target: Path) -> str:
    """Return trace manifest/incident diagnostics for a failed registration."""
    manifest = target / "trace_status.json"
    if manifest.exists():
        try:
            detail = manifest.read_text(errors="replace").strip()
            if detail:
                return f"\n\n--- trace_status.json ---\n{detail[-4000:]}"
        except OSError:
            pass
    incident = target / "trace_incident.txt"
    if incident.exists():
        try:
            detail = incident.read_text(errors="replace").strip()
            if detail:
                return f"\n\n--- trace_incident.txt ---\n{detail[-4000:]}"
        except OSError:
            pass
    return ""


_STRAY_VCDS_SHOWN = 5


def _stray_vcd_hint(directory: Path) -> str:
    """Name top-level VCD dumps discovery skipped (it reads only trace.vcd), or ""."""
    stray = sorted(p.name for p in directory.glob("*.vcd") if p.is_file())
    if not stray:
        return ""
    more = len(stray) - _STRAY_VCDS_SHOWN
    names = ", ".join(stray[:_STRAY_VCDS_SHOWN]) + (f" and {more} more" if more > 0 else "")
    example = quote_arg(str(directory / stray[0]))
    return (
        f"\nVCD dumps here that are not named trace.vcd: {names}\n"
        "Declare the dump in [flows.sim].trace_files and re-run the sim, "
        "or pass the file directly (a raw VCD needs --build to register):\n"
        f"  bwave register {example} --as ALIAS --build"
    )


def no_trace_found_message(directory: str | Path, note: str = "") -> str:
    """The `register DIR` / `gui DIR` error when trace discovery finds nothing."""
    path = Path(directory)
    return (
        f"ERROR: No trace file found in {directory}"
        + _stray_vcd_hint(path)
        + note
        + _trace_diagnostics(path)
    )


def resolve_session_trace(alias: str | None = None) -> str:
    """Resolve trace path from session alias, or exit with helpful error."""
    # A bare `@` would fall through to the default session: almost certainly a
    # typo, so refuse rather than silently resolve `_last`. `None` is the default.
    if alias == "":
        sys.exit(
            "ERROR: Empty alias '@'. Use @ALIAS, or omit the alias "
            "to use the last registered trace."
        )
    store = current_session_store()
    sessions = _load_sessions(store)
    key = alias or DEFAULT_ALIAS
    session = sessions.get(key)
    if not session:
        if alias:
            sys.exit(
                f"ERROR: No registered alias '@{alias}'.\n"
                f"Available: {', '.join(f'@{k}' for k in sessions if k != DEFAULT_ALIAS) or '(none)'}"
            )
        sys.exit(
            "ERROR: No trace path given and no registered session.\n"
            "Either pass a trace path or register one:\n"
            "  bwave register SIM_DIR --as ALIAS\n"
            "Or rerun the simulation with tracing; it registers each Target's waveform:\n"
            "  booley flow sim --target TARGET --trace   (MCP: sim with trace: true)"
        )
    # session comes from the on-disk JSON session file (external input): it may
    # be a non-object or lack the "trace" key if hand-edited or corrupted.
    trace = session.get("trace") if isinstance(session, dict) else None
    if not isinstance(trace, str) or not trace:
        sys.exit(
            f"ERROR: Session for @{key} is malformed (no trace path).\n"
            f"Re-register with: bwave register SIM_DIR --as {key}"
        )
    # A trace inside the checkout is stored relative to it, so a moved checkout still resolves.
    trace = str(store.trace_path(trace))
    if not Path(trace).exists():
        sys.exit(
            f"ERROR: Trace for @{key} no longer exists: {trace}\n"
            f"Re-register with: bwave register SIM_DIR --as {key}"
        )
    _warn_if_trace_stale(trace, session.get("registered_at"))
    return trace


def _warn_if_trace_stale(trace: str | Path, registered_at: object = None) -> None:
    """Warn on stderr if the trace *data* is >24h old.

    Staleness is keyed on the trace file's own mtime, not on when the alias
    was registered: re-simulating in place refreshes the data (no warning
    due), while registering an ancient file five minutes ago does not make
    its data any younger. ``registered_at`` (untrusted session-file JSON) is
    only the fallback when the file cannot be stat'ed — and either way a
    broken input silently skips the (non-critical) cosmetic check rather
    than crashing trace resolution.
    """
    age_s: float | None = None
    try:
        age_s = max(0.0, time.time() - Path(trace).stat().st_mtime)
    except (OSError, TypeError):
        if isinstance(registered_at, str):
            try:
                registered = parse_timestamp(registered_at)
            except ValueError:
                return
            age_s = (datetime.now(UTC) - registered).total_seconds()
    if age_s is not None and age_s > 86400:
        print(
            "WARNING: registered trace data is older than 24h -- re-run the sim "
            "(and re-register) before trusting it",
            file=sys.stderr,
        )


def cmd_register(args: argparse.Namespace) -> None:
    """Find trace in a sim directory (or register a file directly) under an alias."""
    target = Path(args.sim_dir)
    if target.is_file() and target.suffix in (".fst", ".vcd"):
        # Direct-file registration used to accept anything with the right
        # suffix; a header-only .fst then answered every query with silence.
        # Gate on the same store validation the directory search applies
        # (find_trace filters through structural inspection).
        inspection = inspect_store(target, probe_reader=False) if target.suffix == ".fst" else None
        if inspection is not None and inspection.structure is StoreStructure.UNCHECKED:
            _exit_usage(f"ERROR: {target} could not be checked: {inspection.detail}")
        if inspection is not None and not inspection.structurally_usable:
            _exit_usage(
                f"ERROR: {target} is not a queryable waveform store: the "
                "FST header is missing or it contains no signal data.\n"
                "A header-only trace.fst is what a Verilator sim traced "
                "via the auto-generated --main writes — re-run the sim "
                "with a custom C++ --exe main that drives tracing."
                + _trace_diagnostics(target.parent)
            )
        trace = target
        diagnostics = ""
    elif target.is_dir():
        trace = find_trace(target)
        if not trace:
            sys.exit(no_trace_found_message(target, _headeronly_store_note(target)))
        # Only read if the search lands on a raw VCD (below) — that means the
        # directory's own VCD→FST conversion failed, and the manifest says why.
        # A header-only .fst find_trace skipped is part of that story too:
        # without it, the refusal diagnoses "raw VCD" when the actual problem
        # is an unqueryable store sitting right next to it.
        diagnostics = (
            _headeronly_store_note(target) + _trace_diagnostics(target)
            if trace.suffix == ".vcd"
            else ""
        )
    else:
        sys.exit(f"ERROR: Not a trace file or directory: {target}")

    if trace.suffix == ".vcd":
        # Reached both ways: a .vcd passed directly, and a sim directory whose
        # VCD→FST conversion did not produce a store (find_trace falls back to
        # the raw VCD). Either way the alias must not be registered as-is.
        trace = _resolve_raw_vcd(trace, getattr(args, "build", False), diagnostics)

    try:
        alias = register_trace(trace, args.alias)
    except OSError as exc:
        # Keep the historical contract: a store that cannot be written warns
        # and the command still reports the trace it found.
        print(f"[bwave] WARNING: {exc}", file=sys.stderr)
        alias = args.alias or DEFAULT_ALIAS
    print(f"@{alias} -> {trace}")
    # Identity + age, so binding the wrong design (or a trace from a sim you
    # already superseded) is visible in the register output instead of being
    # inferred later from nonsense signal names.
    if trace.suffix == ".fst":
        identity = _trace_identity(trace)
        try:
            age = f"(written {format_age(trace.stat().st_mtime)})"
        except OSError:
            age = ""
        identity_label = "top scopes" if ", " in identity else "top scope"
        detail = " ".join(
            part for part in (f"{identity_label}: {identity}" if identity else "", age) if part
        )
        if detail:
            print(f"[bwave] {detail}", file=sys.stderr)
            print(
                "[bwave] confirm this is the design under test before trusting queries.",
                file=sys.stderr,
            )
        if not identity:
            # A queryable store with signals always yields a common scope,
            # root scopes, or the explicit top-level-signals marker. Reaching
            # here therefore means the identity probe itself failed or could
            # not enumerate signals.
            print(
                "[bwave] WARNING: could not read a top scope from this store — "
                "it may have no signals (header-only trace?). Run "
                "`bwave list` on it before trusting queries.",
                file=sys.stderr,
            )


# ---------------------------------------------------------------------------
# Subcommand: markers
# ---------------------------------------------------------------------------
# The native time-token grammar (`TimeToken::parse` in crates/bwave/src/format.rs):
# an integer with an optional sign (Rust's i64 parse accepts '+') and an optional
# case-sensitive unit suffix. ASCII digits only, hence [0-9] and not \d.
_TIME_TOKEN = re.compile(r"[+-]?[0-9]+(?:c|t|ns|us|ms|ps)?")


def is_time_token(name: str) -> bool:
    """True when *name* is a time token the native binary reads as a time."""
    return _TIME_TOKEN.fullmatch(name) is not None


def _is_unresolved_marker_candidate(token: str) -> bool:
    """True when *token* looks like an unresolved marker name rather than time/flag syntax."""
    stripped = token.strip()
    if not stripped or stripped.startswith("-") or ":" in stripped:
        return False
    return not is_time_token(stripped)


def _validate_marker_name(name: str) -> bool:
    """Marker names must contain at least one non-digit character, no
    whitespace or ':' (it separates the ends of a -t range), no leading dash
    (else they'd parse as a CLI flag downstream), must not be a time token, and
    must not collide with a known subcommand name."""
    if not name or name.isdigit() or is_time_token(name) or ":" in name:
        return False
    if name.startswith("-") or any(c.isspace() for c in name):
        return False
    return name not in native_query.NATIVE_SUBCOMMANDS and name not in WRAPPER_COMMANDS


def _marker_name_hint(name: str) -> str:
    """Suggest a valid name for a refused one."""
    if name.isdigit():
        # Pure-digit name was the common mistake: suggest a labelled form.
        return f" (try 't{name}', 'cyc_{name}', or any non-digit prefix)"
    if is_time_token(name):
        return f" ('{name}' is a time token; try 'at_{name}' or a name such as 'irq_start')"
    if ":" in name:
        return f" (':' separates the ends of a -t range; try '{name.replace(':', '_')}')"
    return ""


# Sanity ceiling for a marker cycle — anything past this is almost certainly
# a typo (no real-world Verilog sim runs ~10**10 cycles). Used only for a
# warning; the value is still stored.
_MARKER_CYCLE_SOFT_MAX = 10**10


def _get_markers(sessions: dict, alias: str) -> dict:
    """Get markers dict for an alias (empty if none)."""
    entry = sessions.get(alias)
    markers = entry.get("markers") if isinstance(entry, dict) else None
    return markers if isinstance(markers, dict) else {}


class MarkerLookup:
    """Resolve typed names against an alias's stored Markers.

    A stored Marker whose name is a time token never replaces the time the user
    typed: `cycle` returns None for it and warns once per name.
    """

    def __init__(self, alias: str, markers: dict[str, int]):
        self._alias = alias
        self._markers = markers
        self._warned: set[str] = set()

    def _unknown_marker_message(self, token: str) -> str:
        available = sorted(name for name in self._markers if not is_time_token(name))
        header = (
            f"ERROR: unknown marker '{token}' on @{self._alias} "
            "(not a stored marker or valid time token)."
        )
        if available:
            return f"{header}\nAvailable markers: {', '.join(available)}"
        return f"{header}\nNo markers are set on @{self._alias}."

    def cycle(self, token: str) -> int | None:
        """The stored cycle for *token*, or None for non-marker syntax; exits 2 on unknown markers."""
        if token not in self._markers:
            if _is_unresolved_marker_candidate(token):
                _exit_usage(self._unknown_marker_message(token))
            return None
        if is_time_token(token):
            if token not in self._warned:
                self._warned.add(token)
                delete = f"bwave markers {quote_arg('@' + self._alias)} delete {quote_arg(token)}"
                print(
                    f"WARNING: marker '{token}' on @{self._alias} does not apply: "
                    f"'{token}' is a time token and keeps its time meaning. "
                    f"Delete the marker: {delete}",
                    file=sys.stderr,
                )
            return None
        return self._markers[token]


def alias_markers(alias: str) -> dict[str, int]:
    """Return the stored Markers for *alias* in the current session store."""
    return _get_markers(_load_sessions(), alias)


def _marker_set(sessions: dict, alias: str, extra: list[str], store: SessionStore) -> None:
    if len(extra) < 3:
        sys.exit(
            "ERROR: markers set requires NAME and CYCLE\n  bwave markers [@alias] set NAME CYCLE"
        )
    name = extra[1]
    if not _validate_marker_name(name):
        sys.exit(
            f"ERROR: invalid marker name '{name}'. Names must contain a "
            "non-digit char, have no whitespace or ':', not start with '-', not be "
            "a time token such as '5c' or '10ns', and not collide with a bwave "
            "subcommand (e.g. 'wave', 'find', ...)." + _marker_name_hint(name)
        )
    try:
        cycle = int(extra[2])
    except ValueError:
        sys.exit(f"ERROR: marker cycle must be an integer, got '{extra[2]}'")
    if cycle < 0:
        sys.exit(f"ERROR: marker cycle must be non-negative, got {cycle}")
    if cycle > _MARKER_CYCLE_SOFT_MAX:
        print(
            f"WARNING: marker cycle {cycle} is implausibly large "
            f"(>{_MARKER_CYCLE_SOFT_MAX:.0e}); did you confuse cycles with ticks?",
            file=sys.stderr,
        )
    if "markers" not in sessions[alias]:
        sessions[alias]["markers"] = {}
    sessions[alias]["markers"][name] = cycle
    _save_sessions(sessions, store)
    print(f"@{alias}: {name} = {cycle}")


def _marker_list(sessions: dict, alias: str) -> None:
    markers = _get_markers(sessions, alias)
    if not markers:
        print(f"@{alias}: no markers")
        return
    sorted_markers = sorted(markers.items(), key=lambda x: x[1])
    print(f"@{alias} markers:")
    for name, cycle in sorted_markers:
        print(f"  {name:<20} {cycle}")


def _marker_delete(sessions: dict, alias: str, extra: list[str], store: SessionStore) -> None:
    if len(extra) < 2:
        sys.exit("ERROR: markers delete requires NAME")
    name = extra[1]
    markers = sessions[alias].get("markers", {})
    if name not in markers:
        sys.exit(f"ERROR: marker '{name}' not found in @{alias}")
    del markers[name]
    _save_sessions(sessions, store)
    print(f"@{alias}: deleted marker '{name}'")


def cmd_markers(args: argparse.Namespace) -> None:
    """Manage named markers for a trace alias.

    A write reloads the sessions under the registration lock, so it cannot
    overwrite an alias a registration is adding.
    """
    store = current_session_store()
    alias = DEFAULT_ALIAS
    extra = list(args.extra)
    if extra and extra[0].startswith("@"):
        alias = extra.pop(0)[1:]
    action = extra[0].lower() if extra else None
    writes = action in ("set", "delete")
    if writes and not store.path.parent.is_dir():
        _exit_unregistered(alias, store)
    try:
        with _store_lock(store) if writes else contextlib.nullcontext():
            _run_markers(store, alias, action, extra)
    except OSError as exc:
        sys.exit(f"ERROR: {exc}")


def _exit_unregistered(alias: str, store: SessionStore) -> NoReturn:
    # `--as` (not `-as`) is the flag; show it correctly so copy/paste works.
    sys.exit(
        f"ERROR: No registered alias '@{alias}'.\n"
        f"Register a trace first: bwave register SIM_DIR --as {alias}\n"
        f"Or list known aliases by reading: {store.path}"
    )


def _run_markers(store: SessionStore, alias: str, action: str | None, extra: list[str]) -> None:
    sessions = _load_sessions(store)
    if alias not in sessions:
        _exit_unregistered(alias, store)
    if action is None:
        sys.exit(
            "ERROR: markers requires an action: set, list, or delete\n"
            "  bwave markers [@alias] set NAME CYCLE\n"
            "  bwave markers [@alias] list\n"
            "  bwave markers [@alias] delete NAME"
        )
    dispatch = {
        "set": lambda: _marker_set(sessions, alias, extra, store),
        "list": lambda: _marker_list(sessions, alias),
        "delete": lambda: _marker_delete(sessions, alias, extra, store),
    }
    if action not in dispatch:
        sys.exit(f"ERROR: unknown markers action '{action}'. Use: set, list, delete")
    dispatch[action]()
