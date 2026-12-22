"""Cross-process pins for the native B-Wave/Python contract.

``booley.bwave.contract`` documents what the Rust binary promises;
these tests run the *built binary* and assert the promise holds, so a
metadata or diagnostic change fails here instead of silently breaking a Python
consumer (TraceSession and bwave_sessions'
identity probe). The Rust side pins the same markers in ``crates/bwave/src/cache/tests.rs``
(contract tests at the bottom of its test mod).
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator
from starlette.datastructures import QueryParams

from booley.bwave.contract import (
    BEYOND_RANGE_MARKER,
    EXIT_ENV,
    EXIT_OK,
    EXIT_USAGE,
    NO_MATCH_MARKER,
    NO_SIGNALS_IN_STORE_MARKER,
    SCOPE_LINE_PREFIX,
    BWaveListMetadata,
    decode_list_metadata,
)
from booley.bwave.waveform_store import decode_trace_info, window_options
from booley.flows.sim.trace_session import TraceSession
from booley.harness.dashboard.web_waveform import (
    EngineQueries,
    RecordedTraces,
    WindowQuery,
    point,
    window_command,
)
from tests.bwave.native_binary import require_native_binary as _native_bwave_binary
from tests.subprocess_budget import run_bounded_child
from tests.time_budget import hang_guard_s

BOOLEY_ROOT = Path(__file__).resolve().parent.parent.parent
FIXTURE_DIR = BOOLEY_ROOT / "crates" / "bwave" / "tests" / "fixtures"
PYTHON_FIXTURE_DIR = Path(__file__).with_name("fixtures")
pytestmark = pytest.mark.native_bwave

# A VCD that declares no signals — the header-only shape a Verilator sim
# traced via the auto-generated --main produces.
EMPTY_VCD = (
    "$timescale 1ns $end\n$scope module tb $end\n$upscope $end\n$enddefinitions $end\n#0\n#10\n"
)


def _run(*args: str) -> subprocess.CompletedProcess[str]:
    return run_bounded_child([str(_native_bwave_binary()), *args], timeout=2 * hang_guard_s())


def _build_store(vcd: Path, out: Path) -> Path:
    result = _run("build", str(vcd), "-o", str(out))
    assert result.returncode == EXIT_OK, result.stderr
    assert out.exists(), "successful build did not create an FST store"
    return out


def _list_metadata(store: Path) -> tuple[BWaveListMetadata, list[object]]:
    result = _run("list", str(store), "--format", "json", "--limit", "1")
    assert result.returncode == EXIT_OK, result.stderr
    payload = json.loads(result.stdout)
    return decode_list_metadata(result.stdout), payload["data"]["signals"]


@pytest.fixture(scope="module")
def store(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A small real store built from a fixture VCD."""
    vcd = FIXTURE_DIR / "test_basic.vcd"
    out = tmp_path_factory.mktemp("contract") / "basic.fst"
    return _build_store(vcd, out)


@pytest.fixture(scope="module")
def multi_root_store(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A real store with two independent root scopes."""
    vcd = PYTHON_FIXTURE_DIR / "test_multi_root.vcd"
    out = tmp_path_factory.mktemp("contract-multi-root") / "multi-root.fst"
    return _build_store(vcd, out)


def test_native_list_metadata_crosses_single_root_python_decoder(store: Path) -> None:
    metadata, signals = _list_metadata(store)

    assert metadata.scope_prefix == "tb"
    assert metadata.root_scopes == ("tb",)
    assert metadata.signal_count == 3
    assert metadata.total_ticks == 200
    assert len(signals) == 1


def test_native_list_crosses_trace_info_python_decoder(store: Path) -> None:
    result = _run("list", str(store), "--format", "json")
    assert result.returncode == EXIT_OK, result.stderr

    info = decode_trace_info(result.stdout)

    assert (info.time_unit, info.total_ticks) == ("1ns", 200)
    assert info.widths["tb.data[7:0]"] == 8


def test_native_window_answers_the_dashboard_window_command(store: Path) -> None:
    options = window_options(("tb.data[7:0]%h", "tb.clk%b"), "0:200", "4")
    command = window_command("bwave", store, WindowQuery("v", options))

    result = _run(*command[1:])

    assert result.returncode == EXIT_OK, result.stderr
    window = json.loads(result.stdout)
    assert (window["start"], window["end"], window["columns"]) == (0, 200, 4)
    assert [row["name"] for row in window["rows"]] == ["tb.data[7:0]", "tb.clk"]


def test_native_point_returns_exact_value_inside_a_thinned_column(
    store: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BOOLEY_BWAVE_BIN", str(_native_bwave_binary()))
    win = json.loads(
        _run(
            *window_command(
                "bwave",
                store,
                WindowQuery("v", window_options(("tb.data[7:0]%h", "tb.clk%b"), "0:200", "4")),
            )[1:]
        ).stdout
    )
    assert (
        win["rows"][0]["changes"][0]["count"] > 1 and win["rows"][0]["changes"][0]["value"] == "4"
    )

    u64_max = (1 << 64) - 1
    big_vcd = tmp_path / "big.vcd"
    big_vcd.write_bytes(
        (
            "$timescale 1ns $end\n$scope module tb $end\n$var wire 1 ! en $end\n$upscope $end\n"
            f"$enddefinitions $end\n#0\n0!\n#{(1 << 63) - 1}\n1!\n#{1 << 63}\n0!\n#{u64_max}\n1!\n"
        ).encode()
    )
    big = _build_store(big_vcd, tmp_path / "big.fst")

    class _NamedTraces(RecordedTraces):
        def __init__(self, traces: frozenset[Path]) -> None:
            self._traces = traces

        def named(self, worktree: Path) -> frozenset[Path]:
            return self._traces

    queries = EngineQueries()
    recorded = _NamedTraces(frozenset({store.resolve(), big.resolve()}))

    def query_point(target: Path, rows: tuple[str, ...], tick: int) -> dict[str, object]:
        params = QueryParams(
            [
                ("trace", str(target)),
                ("view", "v"),
                ("tick", str(tick)),
                *(("row", r) for r in rows),
            ]
        )
        return point(queries, recorded, tmp_path, params)

    at_35 = query_point(store, ("tb.data[7:0]%h", "tb.clk%b"), 35)
    assert [(r["value"], r["bits"]) for r in at_35["rows"]] == [("2", "00000010"), ("1", "1")]
    at_20 = query_point(store, ("tb.data[7:0]%h", "tb.clk%b"), 20)
    assert [(r["value"], r["bits"]) for r in at_20["rows"]] == [("1", "00000001"), ("0", "0")]

    assert query_point(big, ("tb.en%b",), (1 << 63) - 1)["rows"][0]["value"] == "1"
    assert query_point(big, ("tb.en%b",), 1 << 63)["rows"][0]["value"] == "0"
    assert query_point(big, ("tb.en%b",), u64_max)["rows"][0]["value"] == "1"
    fit = _run(
        *window_command(
            "bwave", big, WindowQuery("v", window_options(("tb.en%b",), f"0:{u64_max}", "4"))
        )[1:]
    )
    assert fit.returncode == EXIT_OK, fit.stderr


def test_native_list_metadata_crosses_multi_root_python_decoder(multi_root_store: Path) -> None:
    """Regression for 7146fc1d: multiple roots are not an empty store."""
    metadata, signals = _list_metadata(multi_root_store)

    assert metadata.scope_prefix == ""
    assert metadata.root_scopes == ("$rootio", "uart16550")
    assert metadata.signal_count == 3
    assert metadata.total_ticks == 10
    assert len(signals) == 1


def test_trace_session_accepts_native_multi_root_store(
    multi_root_store: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work_dir = tmp_path / "run"
    monkeypatch.setattr(
        "booley.bwave.waveform_store.native_bwave_binary", lambda: str(_native_bwave_binary())
    )

    inspection = TraceSession(work_dir, trace_scope="uart16550").inspect(multi_root_store)

    assert inspection.usable is True
    assert inspection.artifact is not None
    assert inspection.artifact.top_scope == "$rootio, uart16550"
    assert inspection.artifact.signal_count == 3
    assert inspection.artifact.total_ticks == 10
    status = json.loads((work_dir / "trace_status.json").read_text(encoding="utf-8"))
    assert status["current_status"] == "usable"
    assert status["trace_metadata"]["top_scope"] == "$rootio, uart16550"
    assert status["trace_metadata"]["signal_count"] == 3
    assert status["trace_metadata"]["total_ticks"] == 10


def test_total_miss_is_exit_usage_plus_marker(store: Path) -> None:
    """The native total-miss result remains distinguishable from other errors."""
    result = _run("stats", str(store), "-s", "no_such_signal_anywhere")
    assert result.returncode == EXIT_USAGE, result.stderr
    assert NO_MATCH_MARKER in result.stderr.lower(), result.stderr


def test_value_past_the_trace_end_is_exit_usage_plus_marker(store: Path) -> None:
    """`bwave gui` clamps a --time end on this marker."""
    result = _run("value", str(store), "--async", "--at", "999999999t", "--format", "json")
    assert result.returncode == EXIT_USAGE, result.stderr
    assert BEYOND_RANGE_MARKER in result.stderr.lower(), result.stderr


def test_list_tree_stderr_carries_the_scope_line(store: Path) -> None:
    """bwave_sessions._trace_identity parses `# scope: <top>` off stderr."""
    result = _run("list", str(store), "--tree")
    assert result.returncode == EXIT_OK, result.stderr
    scope_lines = [
        line for line in result.stderr.splitlines() if line.startswith(SCOPE_LINE_PREFIX)
    ]
    assert scope_lines, f"no scope line on stderr:\n{result.stderr}"
    assert scope_lines[0][len(SCOPE_LINE_PREFIX) :].strip(), "scope line names no scope"


def test_build_refuses_zero_signal_vcd(tmp_path: Path) -> None:
    """Producer-side loud-fail: a header-only store must not build silently."""
    vcd = tmp_path / "empty.vcd"
    vcd.write_text(EMPTY_VCD, encoding="utf-8")
    out = tmp_path / "empty.fst"
    result = _run("build", str(vcd), "-o", str(out))
    assert result.returncode == EXIT_USAGE, result.stderr
    assert "declares no signals" in result.stderr, result.stderr
    assert not out.exists(), "refusal must not leave a store file behind"


def test_empty_store_marker_survives_in_binary() -> None:
    """NO_SIGNALS_IN_STORE_MARKER must appear in the binary's diagnostic.

    A header-only store can no longer be produced via `build`, so this pins
    the marker through the compiled-in message rather than a live query (the
    Rust integration suite covers the live query path in-process).
    """
    binary = _native_bwave_binary().read_bytes()
    assert NO_SIGNALS_IN_STORE_MARKER.encode() in binary, (
        "the empty-store diagnostic (cache/diagnostics.rs no_signals_in_store_message) "
        f"no longer contains the pinned marker {NO_SIGNALS_IN_STORE_MARKER!r}"
    )


def test_env_errors_stay_exit_env(tmp_path: Path) -> None:
    """Exit 1 is reserved for environment/I-O: an unreadable store is not usage."""
    missing = tmp_path / "does_not_exist.fst"
    result = _run("stats", str(missing), "-s", "*")
    assert result.returncode == EXIT_ENV, result.stderr


def test_native_open_ended_range_includes_tail_clock_events(
    store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from booley.bwave import gui_selection, native_query, sessions

    # Private: `gui_selection.TickResolver` converts the `--time` viewport of scoped `bwave gui`, which
    # #4757 replaces; no public entry stops before the viewer bridge. `_load_sessions` is
    # stubbed so the resolver takes no Markers from the host's session file.
    monkeypatch.setattr(sessions, "_load_sessions", lambda *_args: {})
    monkeypatch.setattr(native_query, "native_bwave_binary", _native_bwave_binary)
    resolver = gui_selection.TickResolver(str(store), "test")
    assert resolver.range_to_ticks("170ns:") == (170, 200)
    result = _run(
        "find", str(store), "clk", "rising", "--async", "-t", "170t:200t", "--format", "json"
    )
    assert result.returncode == EXIT_OK, result.stderr
    times = [match["time"] for match in json.loads(result.stdout)["data"]["matches"]]
    assert times == [175, 185, 195]


RESET_VCD = (
    "$timescale 1ns $end\n$scope module tb $end\n"
    '$var wire 1 ! clk $end\n$var wire 1 " rst_n $end\n$var wire 1 # flag $end\n'
    "$upscope $end\n$enddefinitions $end\n"
    '#0\n0!\n0"\n0#\n#5\n1!\n#10\n0!\n1#\n#15\n1!\n#20\n0!\n0#\n'
    '#25\n1!\n1"\n#30\n0!\n#35\n1!\n#40\n0!\n'
)
NO_RESET_VCD = (
    RESET_VCD.replace('$var wire 1 " rst_n $end\n', "").replace('0"\n', "").replace('1"\n', "")
)


def test_reset_object_validates_against_published_schema(tmp_path: Path) -> None:
    schema = json.loads(
        (BOOLEY_ROOT / "crates" / "bwave" / "schema" / "bwave.json").read_text(encoding="utf-8")
    )
    validator = Draft202012Validator(schema)
    with_reset = tmp_path / "with_reset.vcd"
    with_reset.write_bytes(RESET_VCD.encode())
    without_reset = tmp_path / "without_reset.vcd"
    without_reset.write_bytes(NO_RESET_VCD.encode())
    stores = {
        "with": _build_store(with_reset, tmp_path / "with_reset.fst"),
        "without": _build_store(without_reset, tmp_path / "without_reset.fst"),
    }
    cases = [
        (stores["with"], ["find", "flag", "'b1"], "tb.rst_n", 2, False),
        (stores["with"], ["overview"], "tb.rst_n", 2, False),
        (stores["with"], ["find", "flag", "'b1", "--with-reset"], "tb.rst_n", 0, True),
        (stores["without"], ["overview"], None, 0, False),
    ]
    for path, command, signal, skipped, with_flag in cases:
        result = _run(command[0], str(path), *command[1:], "--format", "json")
        assert result.returncode == EXIT_OK, result.stderr
        payload = json.loads(result.stdout)
        assert list(validator.iter_errors(payload)) == []
        reset = payload["reset"]
        assert reset["skipped_cycles"] == skipped
        assert reset["with_reset"] is with_flag
        assert reset["signal"] == signal
