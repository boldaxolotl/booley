"""`bwave gui`: the Waveform Viewer helper.

Run as `python3 -m booley.bwave.gui_view ARGS`. The CLI wrapper and the native
binary both hand their `gui` arguments to it. It imports nothing from the wrapper.
"""

from __future__ import annotations

import argparse
import hashlib
import secrets
import sys
from collections.abc import Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import IO, Any

from booley.bwave import gui_selection, native_query, view_records, view_url, waveform_store
from booley.bwave.contract import exit_usage
from booley.bwave.sessions import (
    DEFAULT_ALIAS,
    WRAPPER_COMMANDS,
    alias_markers,
    find_trace,
    is_time_token,
    no_trace_found_message,
    resolve_session_trace,
    session_store,
)
from booley.bwave.waveform_store import ExistingStorePolicy, conversion_failure_messages
from booley.core import booley_dir_parts
from booley.core.booley_dir import BooleyPaths
from booley.core.booley_layout import BooleyLayoutError
from booley.core.boundary import as_dict, as_int, as_str
from booley.core.checkout_role import SourceCheckoutProjectError
from booley.core.sandbox_layout import DASHBOARD_PORT
from booley.core.sharing_retry import replace_file, unlink_file
from booley.runtime import runtime_context
from booley.runtime.project_discovery import (
    ProjectRootDiscoveryError,
    discover_project_root,
    session_store_checkout,
)

DASHBOARD_HOST = "127.0.0.1"
_LIST_LIMIT = 1_000_000
_RADIX = {"binary": "b", "hexadecimal": "h", "decimal": "d"}
_DISCOVERY_ERRORS = (
    BooleyLayoutError,
    ProjectRootDiscoveryError,
    SourceCheckoutProjectError,
    OSError,
)


GUI_SUMMARY = "Build a scoped Waveform Viewer URL for T3 Code's preview panel"
_GUI_TIME_HELP = (
    "Time range to bracket; same time tokens as query -t "
    "(cycles, Nc/Nt/Nns..., markers); requires --signals or --group; "
    "either end may be omitted"
)
_GUI_CURSOR_HELP = (
    "Place the cursor at time T (same time tokens; requires --signals or --group); "
    "an error when past the end of the trace"
)

_GUI_EPILOG = """
`bwave gui` prints a Waveform Viewer URL served by the Sandbox's Dashboard.
Open that URL with T3 Code's `preview_open` when that MCP tool is offered.
Otherwise, give the engineer the link and say it opens only in
T3 Code's preview panel, because the server listens on the Sandbox's loopback
and the host's browser cannot reach it. To change a view, repeat the full selection.
To read values directly, use `signal`/`find`/`value`/`stats`.

The target resolves like `query`: `@ALIAS` uses a registered session, an
explicit `.fst` path is used directly, an explicit `.vcd` path is converted to
a cached `.fst` store, and no argument means the latest registered trace.
A sim directory is accepted like `register` (finds `.fst`, falls back to `.vcd`).

Selection: omitting `--signals` and `--group` opens a default view of top-level
signals. `--signals` / `--group` select signals by glob (`GLOB[%RADIX][@COLOR]`
with `%b`, `%h`, or `%d` and `@red`, `@blue`, or `@green`). The detected clock is
added automatically unless `--no-clock` is given; combined expansion is capped by
`--max-signals` (and the 256-row ceiling). `--time START:END` and `--cursor T`
take the same tokens as `query -t` and require `--signals` or `--group`.
"""


def dashboard_origin() -> str:
    return f"http://{DASHBOARD_HOST}:{DASHBOARD_PORT}"


def resolve_gui_worktree() -> Path | None:
    try:
        if (checkout := session_store_checkout(Path.cwd())) is not None:
            return checkout.resolve()
        found = discover_project_root(Path.cwd(), required=True)
    except _DISCOVERY_ERRORS:
        return None
    return found.resolve() if found is not None else None


def _require_booley_paths(worktree: Path) -> BooleyPaths:
    try:
        paths = BooleyPaths.for_authoritative_root(worktree)
    except (BooleyLayoutError, OSError) as exc:
        sys.exit(f"ERROR: worktree {worktree} has no Booley Directory: {exc}")
    if not paths.checkout_dir.is_dir():
        sys.exit(
            f"ERROR: worktree {worktree} has no Booley Directory ({paths.checkout_dir}); "
            "initialize it before opening unregistered traces or long selections."
        )
    return paths


def _convert_direct_vcd(worktree: Path, path: Path) -> str:
    stores_dir = (
        _require_booley_paths(worktree).build_path(booley_dir_parts.BWAVE_SESSIONS) / "stores"
    )
    path_hash = hashlib.sha256(str(path.resolve()).encode("utf-8")).hexdigest()[:12]
    dest = stores_dir / f"{path.stem}-{path_hash}.fst"
    if (
        dest.is_file()
        and waveform_store.inspect_store(dest, probe_reader=False).structurally_usable
        and dest.stat().st_mtime_ns >= path.stat().st_mtime_ns
    ):
        return str(dest.resolve())
    staged = stores_dir / f"{dest.name}.{secrets.token_hex(8)}.tmp"
    try:
        result = waveform_store.convert_vcd(
            path, staged, existing_store=ExistingStorePolicy.REPLACE
        )
        for line in (
            *(f"[bwave] {e}" for e in result.events),
            *conversion_failure_messages(result, warning="VCD conversion failed"),
        ):
            print(line, file=sys.stderr)
        if not result.success:
            sys.exit(f"ERROR: could not build a queryable waveform store from {path}")
        replace_file(staged, dest)
    finally:
        unlink_file(staged, missing_ok=True)
    return str(dest.resolve())


def ensure_waveform_store(worktree: Path, trace_abs: str, *, from_directory: bool = False) -> str:
    path = Path(trace_abs)
    if path.suffix.lower() == ".vcd":
        if from_directory:
            sys.exit(f"ERROR: could not build a queryable .fst store from {path}")
        return _convert_direct_vcd(worktree, path)
    inspection = waveform_store.inspect_store(path, probe_reader=False)
    if not inspection.structurally_usable:
        exit_usage(f"ERROR: {path} is not a queryable waveform store ({inspection.detail})")
    return str(path.resolve())


def full_list_query(trace_abs: str) -> dict[str, Any]:
    data = native_query.list_query(trace_abs, [], limit=_LIST_LIMIT)
    count = as_int(data.get("signal_count"))
    signals = data.get("signals")
    if count is not None and isinstance(signals, list) and count > len(signals):
        data = native_query.list_query(trace_abs, [], limit=count)
    return data


def _row(sig: Any) -> view_url.ViewRow:
    return view_url.ViewRow(sig.bwave_name, _RADIX.get(sig.number_format or "", "h"), sig.color)


def _session_markers(
    alias: str, resolver: Any, listing: Mapping[str, Any] | None
) -> tuple[view_url.ViewMarker, ...]:
    listing_dict = as_dict(listing)
    if listing_dict is None or not as_str(listing_dict.get("clock")):
        return ()
    stored = alias_markers(alias)
    return tuple(
        view_url.ViewMarker(name, tick)
        for name in sorted(stored)
        if not is_time_token(name)
        and (tick := resolver.tick_within_trace(f"{stored[name]}c")) is not None
    )


def _resolver(trace_abs: str, alias: str | None, listing: Mapping[str, Any] | None) -> Any:
    listing_dict = as_dict(listing)
    total_ticks = as_int(listing_dict.get("total_ticks")) if listing_dict is not None else None
    return gui_selection.TickResolver(trace_abs, alias, total_ticks=total_ticks)


def build_view_selection(
    worktree: Path, trace_abs: str, alias: str, args: argparse.Namespace, *, from_session: bool
) -> view_url.ViewSelection:
    wt_str = str(worktree.resolve())
    if args.signals or args.groups:
        flat, groups, listing = gui_selection.resolve_gui_selection_parts(trace_abs, args)
        resolver = _resolver(trace_abs, alias if from_session else None, listing)
        if args.time:
            start, end = resolver.range_to_ticks(args.time)
            bracket: view_url.ViewBracket | None = view_url.ViewBracket(start, end)
        else:
            start, end, bracket = 0, max(1, resolver.total_ticks()), None
        selection = view_url.ViewSelection(
            wt_str,
            trace_abs,
            tuple(_row(s) for s in flat),
            start,
            end,
            groups=tuple(
                view_url.ViewGroup(g.name, tuple(_row(s) for s in g.signals))
                for g in groups
                if g.signals
            ),
            markers=_session_markers(alias, resolver, listing) if from_session else (),
            bracket=bracket,
            cursor=resolver.to_tick(args.cursor, option="--cursor") if args.cursor else None,
        )
    else:
        cap = args.max_signals if args.max_signals is not None else view_url.DEFAULT_SIGNAL_CAP
        listing = full_list_query(trace_abs)
        try:
            selection = view_url.default_view_selection(
                wt_str, trace_abs, listing, cap=cap, include_clock=not args.no_clock
            )
        except view_url.ViewUrlError as exc:
            exit_usage(f"ERROR: {exc}")
        if from_session and (
            markers := _session_markers(alias, _resolver(trace_abs, alias, listing), listing)
        ):
            selection = replace(selection, markers=markers)
    if len(selection.all_rows) > view_url.MAX_VIEW_ROWS:
        exit_usage(
            f"ERROR: selection resolves to {len(selection.all_rows)} rows, exceeding the viewer "
            f"limit of {view_url.MAX_VIEW_ROWS} rows (including any implicit clock row). "
            "Narrow your selection or pass --no-clock."
        )
    return selection


def publish_view_url(worktree: Path, selection: view_url.ViewSelection) -> str:
    origin = dashboard_origin()
    force_record = Path(selection.trace).resolve() not in session_store(worktree).named_traces()
    try:
        built = view_records.build_view_link(
            worktree, selection, origin=origin, force_record=force_record
        )
    except view_records.ViewRecordError as exc:
        sys.exit(f"ERROR: {exc}")
    return origin + built.url


def run_gui_view(args: argparse.Namespace, worktree: Path) -> None:
    if (args.time or args.cursor) and not (args.signals or args.groups):
        exit_usage(
            f"ERROR: {'--time' if args.time else '--cursor'} requires --signals or --group."
        )
    if args.max_signals is not None and args.max_signals <= 0:
        exit_usage("ERROR: --max-signals must be greater than zero")
    from_dir = bool(args.target and not args.target.startswith("@") and Path(args.target).is_dir())
    trace_abs, alias = resolve_gui_target(args.target, progress_stream=sys.stderr)
    trace_abs = ensure_waveform_store(worktree, trace_abs, from_directory=from_dir)
    sel = build_view_selection(
        worktree,
        trace_abs,
        alias,
        args,
        from_session=args.target is None or args.target.startswith("@"),
    )
    print(publish_view_url(worktree, sel))


def resolve_gui_target(
    target: str | None, *, progress_stream: IO[str] | None = None
) -> tuple[str, str]:
    """Resolve `gui`'s positional to (absolute trace path, alias for markers)."""
    # `query` treats a nonexistent first token as query args and falls back to
    # the session trace; `gui` takes no trailing args, so a nonexistent
    # explicit path can only be a typo: error instead of silently checking a
    # different trace.
    if target and not target.startswith("@") and not Path(target).exists():
        sys.exit(f"ERROR: Trace file not found: {target}")
    # Marker names in --time/--cursor resolve against the alias actually used
    # (same rule as query: bare invocations read the default session).
    alias = target[1:] if target and target.startswith("@") else DEFAULT_ALIAS
    trace_path = _target_trace(target)
    # Users type `bwave gui SIM_DIR` by analogy with `bwave register
    # SIM_DIR`. Reuse register's discovery (.fst preferred, .vcd fallback
    # with auto-conversion) to find the trace in the directory.
    if Path(trace_path).is_dir():
        found = find_trace(Path(trace_path), progress_stream=progress_stream)
        if found is None:
            sys.exit(no_trace_found_message(trace_path))
        trace_path = str(found)
    # .lower(): the host FS may be case-insensitive (TRACE.BWAVE resolves).
    # Exit 2 to match the Rust binary's own legacy-.bwave rejection.
    if Path(trace_path).suffix.lower() == ".bwave":
        exit_usage("ERROR: legacy .bwave cache -- not viewable; re-run the sim to produce FST")
    return str(Path(trace_path).resolve()), alias


def _target_trace(target: str | None) -> str:
    """The trace path `gui`'s positional names: a session alias, a path, or the default session."""
    if target and target.startswith("@"):
        return resolve_session_trace(target[1:])
    if target and not target.startswith("-"):
        return target  # already known to exist (resolve_gui_target checked)
    return resolve_session_trace(None)


def build_parser() -> argparse.ArgumentParser:
    """Build the `bwave gui` argument parser."""
    parser = argparse.ArgumentParser(
        prog="bwave gui", formatter_class=argparse.RawDescriptionHelpFormatter, epilog=_GUI_EPILOG
    )
    parser.add_argument(
        "target",
        metavar="@ALIAS|TRACE_PATH",
        nargs="?",
        help="Registered alias or trace file (default: latest session trace)",
    )
    parser.add_argument(
        "-s",
        "--signals",
        action="append",
        default=[],
        metavar="GLOB[%RADIX][@COLOR]",
        help="Select top-level signals matching GLOB; optional %%b/%%h/%%d radix and "
        "@red/@blue/@green color (repeatable)",
    )
    parser.add_argument(
        "-g",
        "--group",
        dest="groups",
        action="append",
        default=[],
        metavar="NAME=GLOB[%RADIX][@COLOR]",
        help="Select GLOB as a named signal group (repeatable; "
        "repeat NAME to add patterns; optional %%b/%%h/%%d and @red/@blue/@green)",
    )
    parser.add_argument("-t", "--time", metavar="START:END", help=_GUI_TIME_HELP)
    parser.add_argument("--cursor", metavar="T", help=_GUI_CURSOR_HELP)
    parser.add_argument(
        "--no-clock", action="store_true", help="Do not add the trace's clock to the selection"
    )
    parser.add_argument(
        "--max-signals",
        type=int,
        metavar="N",
        help=f"Cap on combined --signals/--group expansion (default {gui_selection.GUI_SIGNAL_CAP})",
    )
    return parser


# The wrapper's top-level usage, kept while the wrapper exists (#7860 removes it): a `gui`
# argument the `gui` parser does not recognize is reported the way the wrapper's parser did.
_WRAPPER_USAGE = f"%(prog)s [-h] [--version] {{{','.join((*WRAPPER_COMMANDS, 'query'))}}} ..."


def cmd_gui(args: argparse.Namespace) -> None:
    """Print a Dashboard Waveform Viewer URL for T3 Code's preview panel."""
    worktree = resolve_gui_worktree()
    if worktree is None:
        sys.exit("ERROR: bwave gui must run inside a Booley Project.")
    run_gui_view(args, worktree)


def main(argv: Sequence[str] | None = None) -> None:
    """Run `bwave gui` with *argv* (default: the process arguments)."""
    # Runtime-location guard: the same one the CLI wrapper applies before any command.
    location_error = runtime_context.container_only_error("bwave")
    if location_error is not None:
        print(location_error, file=sys.stderr)
        raise SystemExit(2)
    args, extra = build_parser().parse_known_args(argv)
    if extra:
        argparse.ArgumentParser(prog="bwave", usage=_WRAPPER_USAGE, add_help=False).error(
            f"unrecognized arguments: {' '.join(extra)}"
        )
    cmd_gui(args)


if __name__ == "__main__":
    main()
