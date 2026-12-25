"""Tests for `bwave gui`: target resolution, selection checks, and Waveform Viewer URLs."""

from __future__ import annotations

import argparse
import fnmatch
import json
import re
import shlex
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest

from booley.core.host_shell import quote_arg
from booley.mcp.catalog import utility_tool_def
from booley.runtime.runtime_context import RuntimeLocation
from tests.bwave.native_binary import require_native_binary
from tests.bwave.session_store_support import isolate_temporary_store
from tests.conftest import MINIMAL_FST_BYTES
from tests.sandbox_venue_fake import place
from tests.subprocess_budget import run_bounded_child
from tests.waveform_url_support import waveform_query

BOOLEY_ROOT = Path(__file__).resolve().parent.parent.parent

# `gui` never reads the trace contents, but discovery does
# check the store is real — header plus at least one value-change block, so a
# header-only stub does not read as a queryable trace.
_FAKE_TRACE_BYTES = MINIMAL_FST_BYTES


@pytest.fixture(autouse=True)
def _inside_session_runtime(monkeypatch):
    """bwave is container-only; simulate the Sandbox."""
    monkeypatch.setenv("BOOLEY_CONTAINER", "1")


@pytest.fixture(autouse=True)
def _clean_session(monkeypatch, tmp_path):
    """Start every test in a fresh Project checkout with an empty session store."""
    isolate_temporary_store(monkeypatch, tmp_path)
    proj = tmp_path / "project"
    (proj / ".booley").mkdir(parents=True)
    monkeypatch.chdir(proj)


def _write_sessions(entries: dict) -> None:
    from booley.bwave import sessions

    session_file = sessions.session_store(Path.cwd()).path
    session_file.parent.mkdir(parents=True, exist_ok=True)
    session_file.write_text(json.dumps(entries, indent=2) + "\n", encoding="utf-8", newline="\n")


def _make_entry(trace: str, markers: dict | None = None) -> dict:
    entry = {"trace": trace, "registered_at": datetime.now(UTC).isoformat()}
    if markers:
        entry["markers"] = markers
    return entry


def _make_trace(tmp_path: Path, name: str = "trace.fst") -> Path:
    trace = tmp_path / name
    trace.write_bytes(_FAKE_TRACE_BYTES)
    return trace


def _args(target: str | None = None, **kwargs) -> argparse.Namespace:
    ns = argparse.Namespace(
        target=target,
        signals=kwargs.pop("signals", []),
        time=kwargs.pop("time", None),
        cursor=kwargs.pop("cursor", None),
        no_clock=kwargs.pop("no_clock", False),
        groups=kwargs.pop("groups", []),
        max_signals=kwargs.pop("max_signals", None),
    )
    assert not kwargs, f"unknown gui args: {kwargs}"
    return ns


def _gui(target: str | None = None, **kwargs) -> None:
    from booley.bwave import gui_view

    gui_view.cmd_gui(_args(target, **kwargs))


def _plan(trace: Path, **kwargs):
    """The resolved `ViewSelection` `gui` builds for a trace registered as the default."""
    from booley.bwave import gui_view

    return gui_view.build_view_selection(
        Path.cwd(), str(trace.resolve()), "_last", _args(**kwargs), from_session=True
    )


def _names(rows) -> list[str]:
    return [row.name for row in rows]


def _style(rows) -> list[tuple[str, str, str | None]]:
    return [(row.name, row.radix, row.color) for row in rows]


def test_gui_parser_accepts_repeatable_named_groups():
    from booley.bwave import gui_view

    args = gui_view.build_parser().parse_args(
        ["@dut", "--group", "Request=tb.dut.req_*", "-g", "Response=tb.dut.resp_*"]
    )

    assert args.groups == ["Request=tb.dut.req_*", "Response=tb.dut.resp_*"]


def test_gui_help_advertises_composable_radix_and_color_suffixes(capsys):
    from booley.bwave import gui_view

    with pytest.raises(SystemExit):
        gui_view.build_parser().parse_args(["--help"])

    help_text = capsys.readouterr().out
    assert "GLOB[%RADIX][@COLOR]" in help_text
    assert "%b/%h/%d" in help_text
    assert "@red/@blue/@green" in help_text


def test_gui_unknown_alias_errors(tmp_path):
    _write_sessions({"dut": _make_entry(str(_make_trace(tmp_path)))})

    with pytest.raises(SystemExit) as exc:
        _gui("@ghost")

    assert "No registered alias" in str(exc.value)


def test_gui_no_session_errors():
    with pytest.raises(SystemExit) as exc:
        _gui()

    assert "register" in str(exc.value)


def test_gui_nonexistent_path_errors_not_falls_back(tmp_path):
    # `query` treats a nonexistent token as query args and uses the session
    # trace; `open` must refuse rather than silently open a different trace.
    _write_sessions({"_last": _make_entry(str(_make_trace(tmp_path)))})

    with pytest.raises(SystemExit) as exc:
        _gui(str(tmp_path / "missing.fst"))

    assert "not found" in str(exc.value)


def test_gui_empty_alias_errors_not_default_session(tmp_path):
    # `bwave gui @` must not silently resolve `_last`: an empty alias is a typo.
    _write_sessions({"_last": _make_entry(str(_make_trace(tmp_path)))})

    with pytest.raises(SystemExit) as exc:
        _gui("@")

    assert "Empty alias" in str(exc.value)


def test_gui_directory_without_trace_errors(tmp_path):
    sim_dir = tmp_path / "empty_sim"
    sim_dir.mkdir()
    (sim_dir / "sim.log").write_text("no dump\n", encoding="utf-8")

    with pytest.raises(SystemExit) as exc:
        _gui(str(sim_dir))

    assert str(exc.value) == f"ERROR: No trace file found in {sim_dir}"


def test_gui_directory_names_stray_vcd_dump(tmp_path):
    sim_dir = tmp_path / "it's work"
    sim_dir.mkdir()
    dump = sim_dir / "sim.vcd"
    dump.write_bytes(b"")

    with pytest.raises(SystemExit) as exc:
        _gui(str(sim_dir))

    message = str(exc.value)
    assert "not named trace.vcd: sim.vcd" in message
    assert "[flows.sim].trace_files" in message
    assert f"bwave register {quote_arg(str(dump))} --as ALIAS --build" in message
    assert "bwave gui" not in message


# ── format gate ────────────────────────────────────────────────────────────


def test_gui_legacy_bwave_rejected(tmp_path, capsys):
    legacy = tmp_path / "trace.bwave"
    legacy.write_bytes(_FAKE_TRACE_BYTES)
    _write_sessions({"dut": _make_entry(str(legacy))})

    with pytest.raises(SystemExit) as exc:
        _gui("@dut")

    # Exit 2 matches the Rust binary's own legacy-.bwave rejection.
    assert exc.value.code == 2
    msg = capsys.readouterr().err
    assert "legacy .bwave" in msg
    assert "re-run the sim" in msg


def test_gui_legacy_bwave_gate_is_case_insensitive(tmp_path, capsys):
    # A case-insensitive host FS resolves TRACE.BWAVE to a real .bwave file;
    # the gate must not be fooled by suffix casing.
    legacy = tmp_path / "TRACE.BWAVE"
    legacy.write_bytes(_FAKE_TRACE_BYTES)
    _write_sessions({"dut": _make_entry(str(legacy))})

    with pytest.raises(SystemExit) as exc:
        _gui("@dut")

    assert exc.value.code == 2
    assert "legacy .bwave" in capsys.readouterr().err


def _seed_default(tmp_path) -> Path:
    trace = _make_trace(tmp_path)
    _write_sessions({"_last": _make_entry(str(trace))})
    return trace


# ── selection (--signals / --group / --time / --cursor) ─────────────────────
#
# The Rust binary is faked at the subprocess seam with canned JSON envelopes:
# list → signal paths, value --at TOKEN → target_tick, stats → total_ticks.

# What `bwave list` prints: (name, width). The vector is the crux of this
# fixture — its name carries the bit range, which the plan splits off.
_CANNED_SIGNALS = [
    ("tb.dut.fifo.full", 1),
    ("tb.dut.fifo.empty", 1),
    ("tb.dut.fifo.count[3:0]", 4),
]
# token → tick; the fake uses a 10-tick clock and a 1-ps file timescale.
_TICKS_PER_CYCLE = 10
_TICKS_PER_NS = 1000


def _fake_async_target_tick(token: str) -> int:
    if token.endswith("ps"):
        return int(token[:-2])
    if token.endswith("ns"):
        return int(token[:-2]) * _TICKS_PER_NS
    if token.endswith("us"):
        return int(token[:-2]) * _TICKS_PER_NS * 1000
    if token.endswith("ms"):
        return int(token[:-2]) * _TICKS_PER_NS * 1_000_000
    if token.endswith("t"):
        return int(token[:-1])
    if token.endswith("c"):
        return int(token[:-1]) * _TICKS_PER_CYCLE
    raise AssertionError(f"unexpected async time token: {token}")


def _list_row(sig) -> dict:
    """One `bwave list` JSON row; a bare string is shorthand for a 1-bit signal."""
    name, width = sig if isinstance(sig, tuple) else (sig, 1)
    return {"name": name, "width": width}


def _fake_signal_matches(name: str, pattern: str) -> bool:
    """Model B-Wave's public glob contract, including literal indices."""
    index = re.search(r"\[(?:\d+|\d+:\d+)\]$", pattern)
    meta_scan = pattern[: index.start()] if index else pattern
    wrapped = pattern if any(char in meta_scan for char in "*?[") else f"*{pattern}"
    original = wrapped
    if index:
        open_bracket = len(wrapped) - (len(pattern) - index.start())
        original = f"{wrapped[:open_bracket]}[[]{wrapped[open_bracket + 1 :]}"
    stripped_name = name.split("[", 1)[0]
    stripped_pattern = wrapped.split("[", 1)[0]
    return fnmatch.fnmatchcase(name, original) or fnmatch.fnmatchcase(
        stripped_name, stripped_pattern
    )


@pytest.fixture()
def fake_rust(monkeypatch):
    """Fake the Rust bwave binary; returns the recorded query argv list."""
    from booley.bwave import native_query

    monkeypatch.setattr(native_query, "bwave_cmd", lambda: ["bwave-rust"])
    state = {"signals": list(_CANNED_SIGNALS), "total_ticks": 1_000_000, "clock": "tb.clk"}
    calls: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        if cmd[0] != "bwave-rust":  # editor-CLI probes etc. keep real behavior
            raise AssertionError(f"unexpected subprocess in scoped test: {cmd}")
        calls.append(cmd)
        sub = cmd[1]
        if sub == "list":
            # `list` carries the trace header too: the clock the Rust binary
            # detected (gui makes it row 1) and the end of the trace. Both used
            # to come off `stats`, which walks every transition and times out on
            # a large store.
            patterns = [cmd[index + 1] for index, token in enumerate(cmd) if token == "-s"]
            selected = [
                signal
                for signal in state["signals"]
                if not patterns
                or any(
                    _fake_signal_matches(
                        signal[0] if isinstance(signal, tuple) else signal, pattern
                    )
                    for pattern in patterns
                )
            ]
            limit = int(cmd[cmd.index("--limit") + 1]) if "--limit" in cmd else None
            total_matches = len(selected)
            shown = selected[:limit] if limit is not None else selected
            data = {
                "scope_prefix": state.get("scope_prefix", ""),
                "clock": state["clock"],
                "total_ticks": state["total_ticks"],
                "signal_count": total_matches,
                "signals": [_list_row(s) for s in shown],
            }
            if not selected and "suggestions" in state:
                data["suggestions"] = state["suggestions"]
        elif sub == "value":
            token = cmd[cmd.index("--at") + 1]
            async_mode = "--async" in cmd
            if async_mode:
                target_tick = _fake_async_target_tick(token)
            else:
                cycles = int(token[:-1]) if token.endswith("c") else int(token)
                target_tick = cycles * _TICKS_PER_CYCLE
            if target_tick > state["total_ticks"]:
                # Like the binary: a time past the trace end is a usage error
                # with a `past_end` envelope. Python reads only the exit code
                # and the envelope, so the stderr text is a placeholder.
                past_end = {
                    "scope_prefix": "",
                    "mode": "async" if async_mode else "sync",
                    "target_tick": 0,
                    "time_label": "",
                    "signals": [],
                    "past_end": True,
                }
                return subprocess.CompletedProcess(
                    cmd,
                    2,
                    stdout=json.dumps({"command": "value", "data": past_end, "warnings": []}),
                    stderr="ERROR: native past-the-end diagnostic\n",
                )
            data = {
                "scope_prefix": "",
                "mode": "async" if async_mode else "sync",
                "at": target_tick if async_mode else cycles,
                "at_unit": "tick" if async_mode else "cycle",
                "target_tick": target_tick,
                "time_label": token,
                "signals": [],
            }
        elif sub == "find":
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        elif sub == "stats":
            data = {
                "simulation_ns": 1000,
                "total_ticks": state["total_ticks"],
                "total_cycles": state["total_ticks"] // _TICKS_PER_CYCLE,
                "clock_period_ns": 10,
                "signals": [],
            }
        else:
            raise AssertionError(f"unexpected bwave subcommand: {cmd}")
        envelope = {"command": sub, "data": data, "warnings": state.get("warnings", [])}
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(envelope), stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    calls_and_state = state
    calls_and_state["calls"] = calls
    return calls_and_state


# ── selection resolution (checked through the ViewSelection `gui` builds) ──


def test_selection_resolves_clock_vector_and_range(tmp_path, fake_rust):
    sel = _plan(_seed_default(tmp_path), signals=["tb.dut.fifo.*"], time="100c:200c")

    assert _names(sel.all_rows) == [
        "tb.clk",
        "tb.dut.fifo.full",
        "tb.dut.fifo.empty",
        "tb.dut.fifo.count[3:0]",
    ]
    assert (sel.start, sel.end) == (1000, 2000)
    assert sel.bracket is not None and (sel.bracket.start, sel.bracket.end) == (1000, 2000)


@pytest.mark.parametrize(
    ("kwargs", "window", "cursor"),
    [
        ({"time": "100c:200c", "cursor": "120c"}, (1000, 2000), 1200),
        ({"time": "100c:"}, (1000, 1_000_000), None),
    ],
    ids=["cursor-inside-range", "open-ended-range"],
)
def test_time_and_cursor_resolve_to_viewport_and_markers(
    tmp_path, fake_rust, kwargs, window, cursor
):
    sel = _plan(_seed_default(tmp_path), signals=["tb.dut.fifo.full"], **kwargs)

    assert ((sel.start, sel.end), sel.cursor) == (window, cursor)
    assert sel.bracket is not None and (sel.bracket.start, sel.bracket.end) == window
    # `stats` walks every transition and times out on a large store.
    assert "stats" not in [call[1] for call in fake_rust["calls"]]


@pytest.mark.parametrize(
    ("groups", "expected"),
    [
        (
            ["Status=tb.dut.fifo.full", "Status=tb.dut.fifo.empty"],
            [("Status", ["tb.dut.fifo.full", "tb.dut.fifo.empty"])],
        ),
        (
            ["Backpressure=tb.dut.fifo.full", "Availability=tb.dut.fifo.empty"],
            [("Backpressure", ["tb.dut.fifo.full"]), ("Availability", ["tb.dut.fifo.empty"])],
        ),
    ],
    ids=["same-name-merges", "distinct-names-keep-order"],
)
def test_named_groups_merge_by_name_and_keep_requested_order(
    tmp_path, fake_rust, groups, expected
):
    fake_rust["signals"] = [("tb.dut.fifo.full", 1), ("tb.dut.fifo.empty", 1)]

    sel = _plan(_seed_default(tmp_path), groups=groups)

    assert [(group.name, _names(group.rows)) for group in sel.groups] == expected


def test_radix_and_color_suffixes_apply_to_flat_grouped_and_clock_rows(tmp_path, fake_rust):
    fake_rust["signals"] = [("tb.clk", 1), ("tb.dut.fifo.full", 1), ("tb.dut.fifo.count[3:0]", 4)]

    sel = _plan(
        _seed_default(tmp_path),
        signals=["tb.clk%b@red", "tb.dut.fifo.full%b@green"],
        groups=["State=tb.dut.fifo.count*%d@blue"],
    )

    # Annotations are wrapper syntax; only clean signal globs reach B-Wave.
    list_calls = [call for call in fake_rust["calls"] if call[1] == "list"]
    assert all("%" not in token and "@" not in token for call in list_calls for token in call)
    assert _style(sel.all_rows) == [
        ("tb.clk", "b", "red"),
        ("tb.dut.fifo.full", "b", "green"),
        ("tb.dut.fifo.count[3:0]", "d", "blue"),
    ]
    assert _style(sel.groups[0].rows) == [("tb.dut.fifo.count[3:0]", "d", "blue")]


@pytest.mark.parametrize(
    ("selector", "signal", "expected"),
    [
        ("words[56]%h@blue", ("tb.dut.words[56]", 1), ("tb.dut.words", 56, "hexadecimal", "blue")),
        ("tb.dut.mem*", ("tb.dut.mem[0]", 8), ("tb.dut.mem[0]", None, None, None)),
    ],
    ids=["exact-index-keeps-style", "wide-bracketed-identifier-is-not-split"],
)
def test_bracketed_names_split_only_when_they_are_a_bit_select(
    tmp_path, fake_rust, selector, signal, expected
):
    from booley.bwave import gui_selection

    fake_rust["signals"] = [signal]
    trace = _seed_default(tmp_path)

    flat, _groups, _listing = gui_selection.resolve_gui_selection_parts(
        str(trace.resolve()), _args(signals=[selector], no_clock=True)
    )
    (resolved,) = flat

    path, msb, number_format, color = expected
    assert (resolved.instance_path, resolved.msb, resolved.number_format, resolved.color) == (
        path,
        msb,
        number_format,
        color,
    )


@pytest.mark.parametrize(
    ("kwargs", "clock", "signals", "expected"),
    [
        ({"signals": ["tb.dut.fifo.full"]}, "tb.clk", [], ["tb.clk", "tb.dut.fifo.full"]),
        ({"signals": ["tb.dut.fifo.full"], "no_clock": True}, "tb.clk", [], ["tb.dut.fifo.full"]),
        ({"signals": ["tb.*"]}, "tb.clk", [("tb.clk", 1)], ["tb.clk", "tb.dut.fifo.full"]),
        ({"signals": ["tb.dut.fifo.full"]}, None, [], ["tb.dut.fifo.full"]),
    ],
    ids=["new-view", "no-clock", "glob-matched-clock", "async-trace"],
)
def test_clock_is_row_one_unless_the_selection_opts_out(
    tmp_path, fake_rust, kwargs, clock, signals, expected
):
    fake_rust["clock"] = clock
    fake_rust["signals"] = [*signals, ("tb.dut.fifo.full", 1)]

    sel = _plan(_seed_default(tmp_path), **kwargs)

    assert _names(sel.all_rows) == expected
    # The clock rides on the `list` call gui already makes.
    assert [call[1] for call in fake_rust["calls"]] == ["list"]


def test_unmatched_signal_glob_warns_and_keeps_the_rest(tmp_path, fake_rust, capsys):
    fake_rust["signals"] = [("tb.dut.fifo.full", 1)]

    sel = _plan(_seed_default(tmp_path), signals=["tb.dut.fifo.full", "tb.nope"])

    assert _names(sel.all_rows) == ["tb.clk", "tb.dut.fifo.full"]
    err = capsys.readouterr().err
    assert "no signals match --signals 'tb.nope'" in err
    assert "tb.dut.fifo.full'" not in err


def test_max_signals_raises_the_cap(tmp_path, fake_rust):
    fake_rust["signals"] = [f"tb.dut.bus.bit{i}" for i in range(65)]

    sel = _plan(_seed_default(tmp_path), signals=["tb.dut.bus.*"], max_signals=100, no_clock=True)

    assert _names(sel.all_rows) == fake_rust["signals"]


# ── time tokens ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("time", "viewport"), [("10000t:20000t", (10000, 20000)), ("100ns:200ns", (100000, 200000))]
)
def test_absolute_time_tokens_resolve_exactly_on_a_clockless_trace(
    tmp_path, fake_rust, time, viewport
):
    fake_rust["clock"] = None

    sel = _plan(_seed_default(tmp_path), signals=["tb.dut.fifo.full"], time=time, no_clock=True)

    assert (sel.start, sel.end) == viewport
    assert all("--async" in call for call in fake_rust["calls"] if call[1] == "value")


def test_physical_time_range_is_not_shifted_by_sync_origin(tmp_path, fake_rust):
    sel = _plan(_seed_default(tmp_path), signals=["tb.dut.fifo.full"], time="50ns:150ns")

    assert (sel.start, sel.end) == (50000, 150000)
    assert all("--async" in call for call in fake_rust["calls"] if call[1] == "value")


@pytest.mark.native_bwave
def test_marker_names_resolve_in_time_range(tmp_path, fake_rust, capsys):
    from booley.bwave import gui_view

    trace = _make_trace(tmp_path)
    # `set` refuses the time-token name `1400c`; a session written before it did holds one.
    _write_sessions({"dut": _make_entry(str(trace), markers={"1400c": 7})})
    child = run_bounded_child(
        [str(require_native_binary()), "markers", "@dut", "set", "overflow", "1200"]
    )
    assert child.returncode == 0, child.stderr
    capsys.readouterr()

    sel = gui_view.build_view_selection(
        Path.cwd(),
        str(trace.resolve()),
        "dut",
        _args(signals=["tb.dut.fifo.full"], time="overflow:1400c"),
        from_session=True,
    )

    # The marker resolves to its cycle with an explicit 'c' suffix before
    # hitting the Rust converter.
    value_tokens = [c[c.index("--at") + 1] for c in fake_rust["calls"] if c[1] == "value"]
    assert value_tokens[:2] == ["1200c", "1400c"]
    assert (sel.start, sel.end) == (1200 * _TICKS_PER_CYCLE, 1400 * _TICKS_PER_CYCLE)
    assert "marker '1400c' on @dut does not apply" in capsys.readouterr().err


def test_time_end_past_the_trace_is_clamped(tmp_path, fake_rust, capsys):
    end = fake_rust["total_ticks"]

    sel = _plan(_seed_default(tmp_path), signals=["tb.dut.fifo.full"], time="100c:999999c")

    assert (sel.start, sel.end) == (1000, end)
    assert f"--time end 999999c is past the end of the trace; checking up to tick {end}" in (
        capsys.readouterr().err
    )


# ── selector errors are still reported ──────────────────────────────────────


def test_invalid_display_suffix_is_a_usage_error(tmp_path, fake_rust, capsys):
    _seed_default(tmp_path)

    for selector, message in [
        ("tb.dut.fifo.full%u", "unknown radix suffix '%u'"),
        ("tb.dut.fifo.full@orange", "unknown waveform color '@orange'"),
        ("tb.dut.fifo.full@red%h", "radix must precede color"),
    ]:
        with pytest.raises(SystemExit) as exc:
            _gui(signals=[selector])

        assert exc.value.code == 2
        assert message in capsys.readouterr().err
    assert fake_rust["calls"] == []


def test_group_rejects_a_missing_name_glob_separator(tmp_path, capsys):
    _seed_default(tmp_path)

    with pytest.raises(SystemExit) as exc:
        _gui(groups=["Status"])

    assert exc.value.code == 2
    assert "NAME=GLOB" in capsys.readouterr().err


def test_group_rejects_html_control_characters_in_the_group_name(tmp_path, capsys):
    _seed_default(tmp_path)

    with pytest.raises(SystemExit) as exc:
        _gui(groups=["<script>=tb.dut.fifo.full"])

    assert exc.value.code == 2
    assert "cannot contain" in capsys.readouterr().err


def test_glob_without_match_errors_before_the_viewer(tmp_path, fake_rust, capsys):
    _seed_default(tmp_path)
    fake_rust["signals"] = []

    with pytest.raises(SystemExit) as exc:
        _gui(signals=["tb.nope.*"])

    # Caller-input class: exit 2, message on stderr — same contract as the
    # Rust binary's total-miss.
    assert exc.value.code == 2
    assert "no signals match" in capsys.readouterr().err


def test_glob_total_miss_relays_the_binary_suggestion(tmp_path, fake_rust, capsys):
    """The anchored form the binary suggests rides on gui's own total-miss error."""
    _seed_default(tmp_path)
    fake_rust["signals"] = []
    fake_rust["suggestions"] = ["tb.dut.fifo.*"]
    fake_rust["warnings"] = ["unrelated warning"]

    with pytest.raises(SystemExit) as exc:
        _gui(signals=["fifo.*"])

    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "no signals match --signals 'fifo.*'" in err
    assert "; did you mean 'tb.dut.fifo.*'?" in err
    assert "unrelated warning" not in err


def test_signal_cap_is_a_hard_error(tmp_path, fake_rust, capsys):
    _seed_default(tmp_path)
    fake_rust["signals"] = [f"tb.dut.bus.bit{i}" for i in range(65)]

    with pytest.raises(SystemExit) as exc:
        _gui(signals=["tb.dut.bus.*"])

    assert exc.value.code == 2
    msg = capsys.readouterr().err
    assert "65 signals" in msg and "--max-signals" in msg


def test_signal_cap_counts_flat_and_grouped_selections_together(tmp_path, fake_rust, capsys):
    _seed_default(tmp_path)
    fake_rust["signals"] = [f"tb.dut.bus.bit{i}" for i in range(10)]

    with pytest.raises(SystemExit) as exc:
        _gui(signals=["tb.dut.bus.bit0"], groups=["Bus=tb.dut.bus.bit[1-9]"], max_signals=9)

    assert exc.value.code == 2
    msg = capsys.readouterr().err
    assert "10 signals" in msg and "--max-signals" in msg


def test_signal_cap_counts_unique_signals_across_groups(tmp_path, fake_rust, capsys):
    _seed_default(tmp_path)
    fake_rust["signals"] = [f"tb.dut.bus.bit{i}" for i in range(10)]

    with pytest.raises(SystemExit) as exc:
        _gui(groups=["Lo=tb.dut.bus.bit[0-4]", "Hi=tb.dut.bus.bit[5-9]"], max_signals=9)

    assert exc.value.code == 2
    assert "--group matches 10 unique signals (cap 9)" in capsys.readouterr().err


def test_time_starting_past_the_trace_fails_before_the_viewer(tmp_path, fake_rust):
    _seed_default(tmp_path)

    with pytest.raises(SystemExit) as exc:
        _gui(signals=["tb.dut.fifo.full"], time="200000c:300000c")

    assert "--time start 200000c is past the end of the trace" in str(exc.value)
    assert "--at-time" not in str(exc.value)  # no hint aimed at `bwave value`


def test_cursor_past_the_trace_fails_before_the_viewer(tmp_path, fake_rust):
    _seed_default(tmp_path)

    with pytest.raises(SystemExit) as exc:
        _gui(signals=["tb.dut.fifo.full"], time="100c:200c", cursor="999999c")

    assert "--cursor 999999c is past the end of the trace" in str(exc.value)


def test_empty_time_range_rejected(tmp_path, fake_rust):
    _seed_default(tmp_path)

    with pytest.raises(SystemExit) as exc:
        _gui(signals=["tb.dut.fifo.full"], time="200c:100c")

    assert "empty --time range" in str(exc.value)


def test_time_without_colon_rejected(tmp_path, fake_rust):
    _seed_default(tmp_path)

    with pytest.raises(SystemExit) as exc:
        _gui(signals=["tb.dut.fifo.full"], time="150c")

    assert "START:END" in str(exc.value)


# ── inner-binary errors reach the user (F-47) ───────────────────────────────

# What the Rust binary actually does on an out-of-range --at-time: writes a
# legible ERROR + did-you-mean HINT to stderr, emits NO json, and exits 0.
_OUT_OF_RANGE_STDERR = (
    "ERROR: --at-time 160000 (cycle) is beyond simulation range (sim length: 15 cycles)\n"
    "HINT: did you mean --at-time 160000 with --async? In sync mode, --at-time "
    "expects a cycle number (0..15).\n"
)


@pytest.fixture()
def failing_rust(monkeypatch):
    """Fake the Rust binary as a failure; the test picks rc/stdout/stderr."""
    from booley.bwave import native_query

    monkeypatch.setattr(native_query, "bwave_cmd", lambda: ["bwave-rust"])
    outcome = {"rc": 0, "stdout": "", "stderr": _OUT_OF_RANGE_STDERR}

    def fake_run(cmd, **kwargs):
        return subprocess.CompletedProcess(
            cmd, outcome["rc"], stdout=outcome["stdout"], stderr=outcome["stderr"]
        )

    monkeypatch.setattr(subprocess, "run", fake_run)
    return outcome


def test_gui_surfaces_the_inner_preflight_error(tmp_path, failing_rust):
    """gui's preflight must relay the binary's message, not its plumbing."""
    _seed_default(tmp_path)

    with pytest.raises(SystemExit) as exc:
        _gui(signals=["tb.dut.fifo.full"], time="160000c:160100c")

    msg = str(exc.value)
    assert "beyond simulation range (sim length: 15 cycles)" in msg
    assert "HINT: did you mean" in msg  # the hint the user actually needed
    assert "non-JSON" not in msg  # plumbing stays on the debug channel
    assert "ERROR: ERROR" not in msg  # and it does not stutter the prefix


def test_nonzero_exit_message_is_not_double_prefixed(tmp_path, failing_rust, capsys):
    _seed_default(tmp_path)
    failing_rust["rc"] = 2
    failing_rust["stderr"] = "ERROR: could not open store: bad magic\n"

    with pytest.raises(SystemExit) as exc:
        _gui(signals=["tb.dut.fifo.full"], time="100c:200c")

    assert exc.value.code == 2
    assert capsys.readouterr().err.strip() == "ERROR: could not open store: bad magic"


def test_plain_text_failure_on_stdout_is_surfaced(tmp_path, failing_rust):
    """No stderr, non-JSON stdout: stdout is the message."""
    _seed_default(tmp_path)
    failing_rust["stderr"] = ""
    failing_rust["stdout"] = "could not open store: bad magic"

    with pytest.raises(SystemExit) as exc:
        _gui(signals=["tb.dut.fifo.full"], time="100c:200c")

    assert "could not open store: bad magic" in str(exc.value)


def test_silent_failure_still_names_the_plumbing(tmp_path, failing_rust):
    """Nothing to relay -> the plumbing detail is all the user can be given."""
    _seed_default(tmp_path)
    failing_rust["stderr"] = ""

    with pytest.raises(SystemExit) as exc:
        _gui(signals=["tb.dut.fifo.full"], time="100c:200c")

    msg = str(exc.value)
    assert "non-JSON output" in msg and "list" in msg


def test_missing_data_object_relays_the_binary_message(tmp_path, failing_rust):
    """Well-formed JSON without `data`: still the binary's own words, not ours."""
    _seed_default(tmp_path)
    failing_rust["stdout"] = json.dumps({"command": "list", "warnings": []})
    failing_rust["stderr"] = "ERROR: store has no signals\n"

    with pytest.raises(SystemExit) as exc:
        _gui(signals=["tb.dut.fifo.full"], time="100c:200c")

    assert str(exc.value) == "ERROR: store has no signals"


def test_long_inner_output_is_tail_capped(tmp_path, failing_rust):
    _seed_default(tmp_path)
    failing_rust["stderr"] = "x" * 20_000 + "\nERROR: the part that matters"

    with pytest.raises(SystemExit) as exc:
        _gui(signals=["tb.dut.fifo.full"], time="100c:200c")

    msg = str(exc.value)
    assert "ERROR: the part that matters" in msg
    assert "truncated" in msg
    assert len(msg) < 5000


def test_gui_is_container_only(monkeypatch, capsys):
    """`gui` runs only in the Sandbox: on the host it refuses before any selection."""
    from booley.bwave import gui_view

    place(monkeypatch, RuntimeLocation.HOST)

    with pytest.raises(SystemExit) as exc:
        gui_view.main([])

    assert exc.value.code == 2
    assert "Sandbox" in capsys.readouterr().err


def test_list_envelope_refuses_native_usage_error(monkeypatch, capsys):
    """#4898: a native exit 2 (a bit-slice selector) makes ``gui`` exit 2."""
    from booley.bwave import native_query

    failed = subprocess.CompletedProcess([], 2, "", "bit range [9:8] exceeds width 8")
    monkeypatch.setattr(native_query, "run_query", lambda _args: failed)

    with pytest.raises(SystemExit) as raised:
        native_query.list_envelope("trace.fst", ["data[9:8]"])

    assert raised.value.code == 2
    assert "exceeds width 8" in capsys.readouterr().err


# ── Waveform Viewer URL building, default selection, row cap, refusals ──────


def _setup_gui_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Create a Project checkout with no Feature Flags configured."""
    proj = tmp_path / "proj"
    (proj / ".booley").mkdir(parents=True)
    monkeypatch.chdir(proj)
    return proj


def _register_in_project(
    proj: Path, trace: Path, alias: str = "dut", markers: dict[str, int] | None = None
) -> None:
    from booley.bwave import sessions

    store = sessions.session_store(proj)
    sessions.register_trace(trace, alias, store=store)
    if markers:
        data = json.loads(store.path.read_text(encoding="utf-8"))
        data[alias]["markers"] = markers
        store.path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8", newline="\n")


def test_gui_view_builds_urls_from_flags(tmp_path, monkeypatch, fake_rust, capsys):
    from booley.bwave import gui_view

    proj = _setup_gui_project(tmp_path, monkeypatch)
    trace = _make_trace(proj)
    _register_in_project(proj, trace, "dut", markers={"start_m": 10, "end_m": 20})

    gui_view.main(
        [
            "@dut",
            "-s",
            "tb.dut.fifo.full%b@green",
            "-g",
            "Bus=tb.dut.fifo.count*%d@blue",
            "-t",
            "start_m:end_m",
            "--cursor",
            "150c",
        ]
    )
    out, err = capsys.readouterr()
    assert err == ""
    url = out.strip()
    assert url.startswith("http://127.0.0.1:8090/waveform?")
    assert waveform_query(url) == [
        ("worktree", str(proj.resolve())),
        ("trace", str(trace.resolve())),
        ("row", "tb.clk%h"),
        ("row", "tb.dut.fifo.full%b@green"),
        ("group", "Bus"),
        ("row", "tb.dut.fifo.count[3:0]%d@blue"),
        ("ticks", "100:200"),
        ("marker", "end_m:200"),
        ("marker", "start_m:100"),
        ("bracket", "100:200"),
        ("cursor", "1500"),
    ]

    # Overlapping groups with --no-clock and on a clockless trace drop empty groups cleanly.
    _gui("@dut", groups=["A=tb.dut.fifo.full", "B=tb.dut.fifo.full"], no_clock=True)
    pairs_no_clk = waveform_query(capsys.readouterr().out.strip())
    assert [v for k, v in pairs_no_clk if k == "group"] == ["A"]

    fake_rust["clock"] = None
    _gui("@dut", groups=["A=tb.dut.fifo.full", "B=tb.dut.fifo.full"])
    pairs_clockless = waveform_query(capsys.readouterr().out.strip())
    assert [v for k, v in pairs_clockless if k == "group"] == ["A"]

    # Header-only FST is refused with exit 2.
    bad_fst = proj / "header_only.fst"
    bad_fst.write_bytes(b"FST_BAD_HEADER")
    with pytest.raises(SystemExit) as exc:
        _gui(str(bad_fst))
    assert exc.value.code == 2


def test_gui_view_enforces_256_vs_257_row_boundary(tmp_path, monkeypatch, fake_rust, capsys):
    from booley.bwave import view_records
    from booley.bwave import view_url as vu

    proj = _setup_gui_project(tmp_path, monkeypatch)
    trace = _make_trace(proj)
    _register_in_project(proj, trace, "dut")
    fake_rust["clock"] = "tb.clk"
    fake_rust["signals"] = [f"tb.s{i}" for i in range(256)]

    # 255 explicit signals + 1 implicit clock = 256 rows -> allowed (spills to record).
    _gui("@dut", signals=[f"tb.s{i}" for i in range(255)], max_signals=256)
    params_256 = dict(waveform_query(capsys.readouterr().out.strip()))
    assert set(params_256) == {"worktree", "record"}
    ref_256 = vu.ViewRecordRef(params_256["worktree"], params_256["record"])
    assert len(view_records.load_view_record(proj, ref_256.record).selection.all_rows) == 256

    # 256 explicit signals + 1 implicit clock = 257 rows -> refused with exit 2.
    with pytest.raises(SystemExit) as exc:
        _gui("@dut", signals=["tb.s*"], max_signals=256)
    assert exc.value.code == 2
    out, err = capsys.readouterr()
    assert out == "" and "256" in err

    # Same 256 explicit signals with --no-clock = 256 rows -> allowed.
    _gui("@dut", signals=["tb.s*"], max_signals=256, no_clock=True)
    params_no_clk = dict(waveform_query(capsys.readouterr().out.strip()))
    assert set(params_no_clk) == {"worktree", "record"}
    ref_no_clk = vu.ViewRecordRef(params_no_clk["worktree"], params_no_clk["record"])
    assert len(view_records.load_view_record(proj, ref_no_clk.record).selection.all_rows) == 256

    # 257 explicit signals with --no-clock -> refused with exit 2.
    fake_rust["signals"] = [f"tb.s{i}" for i in range(257)]
    with pytest.raises(SystemExit) as exc:
        _gui("@dut", signals=["tb.s*"], max_signals=257, no_clock=True)
    assert exc.value.code == 2


def test_gui_view_default_selection_with_and_without_clock(
    tmp_path, monkeypatch, fake_rust, capsys
):
    from booley.bwave import view_url as vu

    proj = _setup_gui_project(tmp_path, monkeypatch)
    trace = _make_trace(proj)
    _register_in_project(proj, trace, "dut")
    fake_rust["scope_prefix"] = "tb"
    fake_rust["clock"] = "tb.clk"
    fake_rust["signals"] = [("dut.z", 1), ("b", 1), ("clk", 1), ("a", 4)]

    _gui("@dut")
    assert waveform_query(capsys.readouterr().out.strip()) == [
        ("worktree", str(proj.resolve())),
        ("trace", str(trace.resolve())),
        ("row", "tb.clk%h"),
        ("row", "tb.a%h"),
        ("row", "tb.b%h"),
        ("ticks", "0:1000000"),
    ]

    fake_rust["clock"] = None
    _gui("@dut")
    pairs_no_clk = waveform_query(capsys.readouterr().out.strip())
    assert [vu.parse_row(v).name for k, v in pairs_no_clk if k == "row"] == [
        "tb.a",
        "tb.b",
        "tb.clk",
    ]

    # Complete listing: top-level signal declared after >10,000 nested signals is still found.
    fake_rust["signals"] = [*(f"dut.n{i}" for i in range(10_001)), "top_late"]
    _gui("@dut")
    pairs_late = waveform_query(capsys.readouterr().out.strip())
    assert [vu.parse_row(v).name for k, v in pairs_late if k == "row"] == ["tb.top_late"]


def test_gui_view_refuses_append_lone_time_or_cursor_and_outside_project(
    tmp_path, monkeypatch, fake_rust, capsys
):
    from booley.bwave import gui_view

    with pytest.raises(SystemExit) as append_exc:
        gui_view.main(["@dut", "--append"])
    assert append_exc.value.code == 2
    append_err = capsys.readouterr().err
    assert "unrecognized arguments: --append" in append_err
    assert gui_view.build_parser().format_usage().replace("usage: ", "", 1) in append_err

    proj = _setup_gui_project(tmp_path, monkeypatch)
    trace = _make_trace(proj)
    _register_in_project(proj, trace, "dut")

    for kwargs, expected_msg in [
        ({"time": "100c:200c"}, "--time"),
        ({"cursor": "100c"}, "--cursor"),
    ]:
        with pytest.raises(SystemExit) as exc:
            _gui("@dut", **kwargs)
        assert exc.value.code == 2
        out, err = capsys.readouterr()
        assert out == "" and expected_msg in err.lower()

    # Outside a Project (including an unowned BOOLEY_DIR) exits cleanly with a project error.
    outside = tmp_path / "outside"
    outside.mkdir()
    monkeypatch.chdir(outside)
    with pytest.raises(SystemExit) as outside_exc:
        _gui(str(trace))
    assert "Booley Project" in str(outside_exc.value)

    unowned = tmp_path / "unowned_booley"
    unowned.mkdir()
    (unowned / "booley.toml").write_bytes(b"[project]\nname = 'x'\n")
    monkeypatch.setenv("BOOLEY_DIR", str(unowned))
    monkeypatch.chdir(unowned)
    with pytest.raises(SystemExit) as unowned_exc:
        _gui(str(trace))
    assert "Booley Project" in str(unowned_exc.value)


def _assert_preview_guidance(text: str) -> None:
    low = text.lower()
    assert "no waveform viewer" not in low
    assert "no viewer" not in low
    assert "shows nothing" not in low
    for phrase in (
        "preview_open",
        "t3 code's preview panel",
        "loopback",
        "host's browser cannot reach",
        "repeat the full selection",
    ):
        assert phrase in low, f"missing {phrase!r} in:\n{text}"


@pytest.mark.native_bwave
def test_gui_guidance_describes_preview_panel(tmp_path, monkeypatch, capfd):
    from booley.bwave import gui_view
    from tests.docs.test_current_version_docs import history_failures

    _setup_gui_project(tmp_path / "proj", monkeypatch)
    top = run_bounded_child([str(require_native_binary()), "--help"])
    assert top.returncode == 0, top.stderr
    assert "no viewer" not in top.stdout.lower() and "preview panel" in top.stdout.lower()

    with pytest.raises(SystemExit) as exc:
        gui_view.main(["--help"])
    gui_help = capfd.readouterr().out
    assert exc.value.code == 0 and "--append" not in gui_help
    _assert_preview_guidance(gui_help)

    assert history_failures({"bwave --help": top.stdout, "bwave gui --help": gui_help}) == []


_RECIPE_NAMES = {
    "<target>": "sim_soc",
    "<bus>": "mem_",
    "<valid>": "tb.dut.mem_valid",
    "<ready>": "tb.dut.mem_ready",
    "<addr>": "tb.dut.mem_addr",
    "<data>": "tb.dut.mem_rdata",
    "<start>": "0",
    "<end>": "12",
}


def _skill_recipe() -> tuple[str, list[list[str]]]:
    """The skill's waveform section and its commands, with the placeholders filled in."""
    skill = BOOLEY_ROOT / "crates" / "bwave" / "docs" / "skills" / "bwave.md"
    section = skill.read_text(encoding="utf-8").split("## Showing the human a waveform")[1]
    filled = re.sub(r"<\w+>", lambda name: _RECIPE_NAMES[name[0]], section)
    lines = [line for line in filled.splitlines() if line.startswith("bwave ")]
    return section, [shlex.split(line)[1:] for line in lines]


def _tool_recipe() -> tuple[str, list[list[str]]]:
    """The MCP tool description and its commands, exactly as written."""
    text = utility_tool_def("bwave")["description"]
    return text, [json.loads(args) for args in re.findall(r"extra_args=(\[.*?\])", text)]


@pytest.mark.native_bwave
@pytest.mark.parametrize("recipe", [_skill_recipe, _tool_recipe], ids=["skill", "tool"])
def test_waveform_recipe_finds_and_opens_the_bus(tmp_path, monkeypatch, capsys, recipe):
    from booley.bwave import gui_view

    guidance, commands = recipe()
    # Before the native binary is needed, so guidance without a recipe fails instead of skipping.
    assert {"list", "find", "gui"} <= {word for command in commands for word in command[:2]}
    assert "do not take a snapshot" in " ".join(guidance.split())

    proj = _setup_gui_project(tmp_path, monkeypatch)
    binary = str(require_native_binary())
    vcd = Path(__file__).with_name("fixtures") / "valid_ready_bus.vcd"
    run_bounded_child([binary, "build", str(vcd), "-o", "bus.fst"], check=True)
    _register_in_project(proj, proj / "bus.fst", "sim_soc")

    output = ""
    names: set[str] = set()
    for command in commands:
        if command[0] == "gui":  # the native binary hands these arguments to this helper
            gui_view.main(command[1:])
            view = waveform_query(capsys.readouterr().out.strip())
        elif "list" in command[:2]:  # compose full names as the guidance says
            listed = json.loads(run_bounded_child([binary, *command], check=True).stdout)["data"]
            prefix = listed["scope_prefix"]
            names = {f"{prefix}.{signal['name']}".split("[")[0] for signal in listed["signals"]}
        else:
            output += run_bounded_child([binary, *command], check=True).stdout

    # The bus spans two scopes, so a name needs the scopes below the shared one.
    bus = {f"tb.dut.mem_{name}" for name in ("valid", "ready", "addr", "rdata")}
    assert names == bus | {"tb.mon.mem_valid"}
    assert re.findall(r"cycle (\d+) dut\.mem_valid 1", output) == ["3", "8"]
    assert re.findall(r"cycle (\d+) hsk 1", output) == ["4", "8", "9"]
    shown = " ".join(value for key, value in view if key in ("group", "row", "ticks"))
    assert shown == (
        "tb.clk%h Handshake tb.dut.mem_valid%h tb.dut.mem_ready%h "
        "Address tb.dut.mem_addr[31:0]%h Data tb.dut.mem_rdata[31:0]%h 0:120"
    )


@pytest.mark.parametrize(
    "kwargs", [{"time": "missing:200c"}, {"cursor": "missing"}], ids=["time-range", "cursor"]
)
def test_gui_unknown_marker_exits_usage(tmp_path, monkeypatch, fake_rust, capsys, kwargs):
    proj = _setup_gui_project(tmp_path, monkeypatch)
    _register_in_project(proj, _make_trace(proj), "dut", markers={"start": 10})
    with pytest.raises(SystemExit) as exc:
        _gui("@dut", signals=["tb.dut.fifo.full"], **kwargs)
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "unknown marker 'missing' on @dut" in err
    assert "Available markers: start" in err
    assert not any(
        c[1] == "value" and c[c.index("--at") + 1] == "missing" for c in fake_rust["calls"]
    )


def test_gui_explicit_trace_skips_session_markers(tmp_path, monkeypatch, fake_rust):
    proj = _setup_gui_project(tmp_path, monkeypatch)
    trace = _make_trace(proj)
    _register_in_project(proj, trace, "_last", markers={"start": 10})

    with pytest.raises(ValueError):
        _gui(str(trace), signals=["tb.dut.fifo.full"], time="start:200c")

    value_tokens = [c[c.index("--at") + 1] for c in fake_rust["calls"] if c[1] == "value"]
    assert "start" in value_tokens


def test_gui_explicit_trace_preserves_unknown_token(tmp_path, monkeypatch, fake_rust):
    proj = _setup_gui_project(tmp_path, monkeypatch)
    trace = _make_trace(proj)
    _register_in_project(proj, trace, "_last", markers={"start": 10})

    with pytest.raises(ValueError, match="missing"):
        _gui(str(trace), signals=["tb.dut.fifo.full"], time="missing:200c")

    value_tokens = [c[c.index("--at") + 1] for c in fake_rust["calls"] if c[1] == "value"]
    assert "missing" in value_tokens
