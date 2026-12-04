"""`bwave gui` waveform view URL builder and Dashboard flag agreement (`waveform-view` flag)."""

from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import secrets
import sys
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

from booley.bwave import view_records, view_url, waveform_store
from booley.bwave.contract import exit_usage
from booley.bwave.sessions import alias_markers, is_time_token, session_store
from booley.bwave.waveform_store import ExistingStorePolicy, conversion_failure_messages
from booley.config.feature_flags import feature_enabled, readable_features
from booley.core.booley_dir import resolve_authoritative_booley_dir
from booley.core.booley_layout import BooleyLayoutError
from booley.core.boundary import as_dict, as_int, as_str
from booley.core.checkout_role import SourceCheckoutProjectError
from booley.core.sandbox_layout import DASHBOARD_PORT
from booley.core.sharing_retry import replace_file, unlink_file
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


def waveform_view_enabled(worktree: Path | None) -> bool:
    return worktree is not None and feature_enabled("waveform-view", readable_features(worktree))


def probe_dashboard_waveform_flag(
    host: str = DASHBOARD_HOST, port: int = DASHBOARD_PORT, *, timeout_s: float = 1.5
) -> bool | None:
    """Return True if Dashboard serves /waveform, False if it 404s, else None."""
    conn = http.client.HTTPConnection(host, port, timeout=timeout_s)
    headers = {"Host": f"{host}:{port}"}
    try:
        conn.request("HEAD", "/waveform", headers=headers)
        resp = conn.getresponse()
        resp.read()
        if resp.status == 200:
            return True
        if resp.status != 404:
            return None
        conn.request("GET", "/api/snapshot", headers=headers)
        snap = conn.getresponse()
        raw = snap.read()
        if snap.status == 400:
            body = as_dict(json.loads(raw.decode("utf-8")))
            if body is not None and "worktree" in (as_str(body.get("error")) or "").lower():
                return False
        return None
    except (OSError, http.client.HTTPException, ValueError):
        return None
    finally:
        conn.close()


def require_dashboard_flag_agreement() -> None:
    if probe_dashboard_waveform_flag(DASHBOARD_HOST, DASHBOARD_PORT) is False:
        print(
            f"ERROR: Dashboard server at {dashboard_origin()} started with 'waveform-view' "
            "disabled, so waveform URLs would 404. Restart the Dashboard server after enabling "
            "'waveform-view' in booley.toml.",
            file=sys.stderr,
        )
        raise SystemExit(1)


def _require_booley_dir(worktree: Path) -> Path:
    try:
        data = resolve_authoritative_booley_dir(worktree)
    except (BooleyLayoutError, OSError) as exc:
        sys.exit(f"ERROR: worktree {worktree} has no Booley Directory: {exc}")
    if not data.is_dir():
        sys.exit(
            f"ERROR: worktree {worktree} has no Booley Directory ({data}); "
            "initialize it before opening unregistered traces or long selections."
        )
    return data


def _convert_direct_vcd(worktree: Path, path: Path) -> str:
    stores_dir = _require_booley_dir(worktree) / ".runtime" / "bwave" / "stores"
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
    from booley.bwave import cli

    data = cli.list_query(trace_abs, [], limit=_LIST_LIMIT)
    count = as_int(data.get("signal_count"))
    signals = data.get("signals")
    if count is not None and isinstance(signals, list) and count > len(signals):
        data = cli.list_query(trace_abs, [], limit=count)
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


def _resolver(trace_abs: str, alias: str, listing: Mapping[str, Any] | None) -> Any:
    from booley.bwave import cli

    listing_dict = as_dict(listing)
    total_ticks = as_int(listing_dict.get("total_ticks")) if listing_dict is not None else None
    return cli.TickResolver(trace_abs, alias, total_ticks=total_ticks)


def build_view_selection(
    worktree: Path, trace_abs: str, alias: str, args: argparse.Namespace, *, from_session: bool
) -> view_url.ViewSelection:
    from booley.bwave import cli

    wt_str = str(worktree.resolve())
    if args.signals or args.groups:
        flat, groups, listing = cli.resolve_gui_selection_parts(trace_abs, args)
        resolver = _resolver(trace_abs, alias, listing)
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
    inline = origin + view_url.view_url(selection)
    if (
        len(inline) <= view_url.MAX_INLINE_URL_LENGTH
        and Path(selection.trace).resolve() in session_store(worktree).named_traces()
    ):
        return inline
    try:
        return origin + view_records.write_view_record(worktree, selection).url
    except view_records.ViewRecordError as exc:
        sys.exit(f"ERROR: {exc}")


def run_gui_waveform_view(args: argparse.Namespace, worktree: Path) -> None:
    from booley.bwave import cli

    if args.append:
        exit_usage(
            "ERROR: --append is not supported with waveform-view; repeat the full selection."
        )
    if (args.time or args.cursor) and not (args.signals or args.groups):
        exit_usage(
            f"ERROR: {'--time' if args.time else '--cursor'} requires --signals or --group."
        )
    if args.max_signals is not None and args.max_signals <= 0:
        exit_usage("ERROR: --max-signals must be greater than zero")
    require_dashboard_flag_agreement()
    from_dir = bool(args.target and not args.target.startswith("@") and Path(args.target).is_dir())
    trace_abs, alias = cli.resolve_gui_target(args.target, progress_stream=sys.stderr)
    trace_abs = ensure_waveform_store(worktree, trace_abs, from_directory=from_dir)
    sel = build_view_selection(
        worktree,
        trace_abs,
        alias,
        args,
        from_session=args.target is None or args.target.startswith("@"),
    )
    print(publish_view_url(worktree, sel))
