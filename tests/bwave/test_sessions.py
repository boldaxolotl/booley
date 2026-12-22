"""Tests for the B-Wave session (register --as / query @alias) workflow."""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from booley.bwave import sessions
from booley.bwave.waveform_store import waveform_cache_dir
from booley.core.host_shell import quote_arg
from tests.bwave.native_binary import require_native_binary as _native_bwave_binary
from tests.bwave.session_store_support import (
    isolate_temporary_store,
    stored_sessions,
    write_sessions,
)
from tests.conftest import FST_HEADER_BYTES, MINIMAL_FST_BYTES
from tests.sharing_error_support import hold_replaces, hold_writes
from tests.subprocess_budget import run_bounded_child
from tests.time_budget import hang_guard_s

BOOLEY_ROOT = Path(__file__).resolve().parent.parent.parent
FIXTURE_DIR = BOOLEY_ROOT / "crates" / "bwave" / "tests" / "fixtures"
BWAVE = FIXTURE_DIR / "test_distance.test.fst"
# A committed simulator-written store: registration reads its top scope.
COUNTER_FST = FIXTURE_DIR / "native_verilator_counter.fst"


@pytest.fixture(autouse=True)
def _inside_session_runtime(monkeypatch):
    """bwave is container-only; simulate the Sandbox.

    The native binary subprocess inherits os.environ, so the venue guard passes
    on a host machine.
    """
    monkeypatch.setenv("BOOLEY_CONTAINER", "1")


@pytest.fixture(autouse=True)
def session_file(monkeypatch, tmp_path) -> Path:
    """An empty temporary-directory session store of the test's own."""
    return isolate_temporary_store(monkeypatch, tmp_path)


def _ensure_bwave_fixture() -> None:
    native_bwave = _native_bwave_binary()
    if BWAVE.exists():
        return
    src = FIXTURE_DIR / "test_distance.vcd"
    if not src.exists():
        pytest.skip("test_distance.vcd fixture missing")
    result = run_bounded_child(
        [str(native_bwave), "build", str(src), "-o", str(BWAVE)], timeout=2 * hang_guard_s()
    )
    if result.returncode != 0:
        pytest.fail(f"failed to build {BWAVE}: {result.stderr}")


def _make_entry(trace: str, **overrides) -> dict:
    return {"trace": trace, "registered_at": datetime.now(UTC).isoformat(), **overrides}


def _registered(tmp_path: Path, markers: dict | None = None, alias: str = "dut") -> Path:
    """A registered trace file under *alias*, with *markers* when given."""
    trace = tmp_path / "trace.fst"
    trace.write_bytes(MINIMAL_FST_BYTES)
    entry = _make_entry(str(trace))
    if markers is not None:
        entry["markers"] = markers
    write_sessions({alias: entry})
    return trace


def _native(*args: str) -> subprocess.CompletedProcess[str]:
    """Run the native binary itself; it reads the same temporary-directory store."""
    return run_bounded_child([str(_native_bwave_binary()), *args])


def _register_file(path: Path, *flags: str) -> tuple[int, str, str]:
    """``bwave register PATH --as dut``: exit code, stdout, stderr."""
    child = _native("register", str(path), "--as", "dut", *flags)
    return child.returncode, child.stdout, child.stderr


def _markers(*extra: str) -> tuple[int, str, str]:
    """``bwave markers *extra``: exit code, stdout, stderr."""
    child = _native("markers", *extra)
    return child.returncode, child.stdout, child.stderr


def test_register_keeps_an_unreadable_store_aside(capsys, session_file):
    session_file.parent.mkdir(parents=True, exist_ok=True)
    session_file.write_text("not json {{{")

    sessions.register_trace(Path("/tmp/a.fst"), alias="a")

    kept = list(session_file.parent.glob("bwave_sessions.json.unreadable-*"))
    assert [path.read_text() for path in kept] == ["not json {{{"]
    assert "a" in stored_sessions()
    assert str(kept[0]) in capsys.readouterr().err


def test_register_leaves_a_store_it_cannot_move_aside(monkeypatch, session_file):
    session_file.parent.mkdir(parents=True, exist_ok=True)
    session_file.write_text("not json {{{")

    def refuse(path):
        raise PermissionError("denied")

    # No public entry point reaches this: the move must fail while the store stays readable,
    # and its timestamped target name cannot be held in advance.
    monkeypatch.setattr(sessions, "keep_unreadable", refuse)
    with pytest.raises(OSError, match="denied"):
        sessions.register_trace(Path("/tmp/a.fst"), alias="a")

    assert session_file.read_text() == "not json {{{"


def test_register_does_not_replace_a_store_it_cannot_read(session_file):
    session_file.mkdir(parents=True)

    with pytest.raises(OSError):
        sessions.register_trace(Path("/tmp/a.fst"), alias="a")

    assert session_file.is_dir()


# ── query via session ────────────────────────────────────────────────


_NO_SESSION_HELP = [
    "No trace path given and no registered session",
    "bwave register SIM_DIR --as ALIAS",
    "booley flow sim",
    "--trace",
    "trace: true",
]


@pytest.mark.native_bwave
@pytest.mark.parametrize(
    ("store", "extra", "messages"),
    [
        (None, ["wave", "-t", "1:5"], _NO_SESSION_HELP),
        ("not json {{{", ["wave", "-t", "1:5"], _NO_SESSION_HELP),
        (
            {"baseline": {"trace": "x.fst"}},
            ["@nonexistent", "wave"],
            ["No registered alias '@nonexistent'", "@baseline"],
        ),
        ({"dut": {"registered_at": "2026-05-14T12:00:00+00:00"}}, ["@dut", "list"], ["malformed"]),
        ({"dut": "not-an-object"}, ["@dut", "list"], ["malformed"]),
        ({"dut": {"trace": "/nonexistent/x.fst"}}, ["@dut", "list"], ["no longer exists"]),
        (None, ["@", "list"], ["Empty alias '@'"]),
    ],
    ids=[
        "no-store",
        "unreadable",
        "unknown-alias",
        "no-trace-key",
        "non-object",
        "missing-trace",
        "empty-alias",
    ],
)
def test_query_refuses_a_session_it_cannot_resolve(session_file, store, extra, messages):
    if isinstance(store, str):
        session_file.parent.mkdir(parents=True, exist_ok=True)
        session_file.write_text(store, encoding="utf-8")
    elif store is not None:
        write_sessions(store)

    child = _native(*extra)

    assert child.returncode == 1, child.stderr
    assert [text for text in messages if text not in child.stderr] == []


@pytest.mark.native_bwave
@pytest.mark.parametrize(
    ("age_days", "registered_at", "warns"),
    [
        # Registering an old file now does not make its data younger.
        (2, None, True),
        # Re-simulating in place refreshes the data, whatever the registration says.
        (0, "2026-05-12T00:00:00+00:00", False),
        (0, "yesterday-ish", False),
    ],
    ids=["old-data", "old-registration", "bad-timestamp"],
)
def test_query_warns_on_stale_trace_data(tmp_path, age_days, registered_at, warns):
    trace = tmp_path / "trace.fst"
    trace.write_bytes(MINIMAL_FST_BYTES)
    written = (datetime.now(UTC) - timedelta(days=age_days)).timestamp()
    os.utime(trace, (written, written))
    overrides = {} if registered_at is None else {"registered_at": registered_at}
    write_sessions({"dut": _make_entry(str(trace), **overrides)})

    err = _native("@dut", "list").stderr

    assert ("older than 24h" in err) is warns


@pytest.mark.native_bwave
def test_subcommand_help_needs_no_session():
    """Help names no trace: an unknown alias or no session at all still prints it."""
    for argv in (["@nope", "value", "--help"], ["value", "--help"]):
        child = _native(*argv)

        assert child.returncode == 0, child.stderr
        assert "--at <T>" in child.stdout


@pytest.mark.parametrize(
    ("trace", "registered_at", "warns"),
    [
        (None, None, False),
        (12345, None, False),
        ("no/such/trace.fst", None, False),
        ("no/such/trace.fst", "not-a-timestamp", False),
        ("no/such/trace.fst", "2000-01-01T00:00:00+00:00", True),
    ],
)
def test_stale_check_falls_back_to_the_registration_time(capsys, trace, registered_at, warns):
    # Private: a query stats the trace right after `exists()` succeeds, so the registration
    # fallback and its bad-input guards run only when the file vanishes in between.
    sessions._warn_if_trace_stale(trace, registered_at)

    assert ("older than 24h" in capsys.readouterr().err) is warns


_LIMIT_CAP = 10_000


@pytest.fixture(scope="module")
def wide_store(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A store of 10,002 signals (``tb.clk`` and ``tb.s0``..``tb.s10000``): past every limit."""
    directory = tmp_path_factory.mktemp("wide")
    header = ["$timescale 1ns $end", "$scope module tb $end", "$var wire 1 ! clk $end"]
    names = [f"$var wire 1 s{index} s{index} $end" for index in range(_LIMIT_CAP + 1)]
    footer = ["$upscope $end", "$enddefinitions $end", "#0", "0!", "#5", "1!"]
    vcd = directory / "wide.vcd"
    vcd.write_bytes(("\n".join([*header, *names, *footer]) + "\n").encode("utf-8"))
    store = directory / "wide.fst"
    built = run_bounded_child(
        [str(_native_bwave_binary()), "build", str(vcd), "-o", str(store)],
        timeout=2 * hang_guard_s(),
    )
    assert built.returncode == 0, built.stderr
    return store


def _listing(child: subprocess.CompletedProcess[str]) -> tuple[int, list[str]]:
    """The signal count and warnings of a ``list --format json`` run."""
    assert child.returncode == 0, child.stderr
    envelope = json.loads(child.stdout)
    return len(envelope["data"]["signals"]), envelope["warnings"]


@pytest.mark.native_bwave
@pytest.mark.parametrize(
    ("args", "shown", "capped"),
    [
        (["@dut", "list"], 400, False),
        (["@dut", "list", "--limit", "10001"], _LIMIT_CAP, True),
        (["list", "--limit=20000"], _LIMIT_CAP, True),
        (["@dut", "list", "--limit", "99999999999999999999999"], _LIMIT_CAP, True),
    ],
    ids=["list-default", "alias-cap", "default-cap", "huge-cap"],
)
def test_query_applies_the_list_default_and_the_registered_cap(wide_store, args, shown, capped):
    write_sessions({"dut": _make_entry(str(wide_store)), "_last": _make_entry(str(wide_store))})

    child = _native(*args, "--format", "json")

    count, warnings = _listing(child)
    assert count == shown
    note = f"--limit capped at {_LIMIT_CAP}"
    assert [w for w in warnings if note in w] == ([note] if capped else [])
    assert child.stderr.count(note) == (1 if capped else 0)


@pytest.mark.native_bwave
def test_explicit_store_listing_keeps_a_larger_limit(wide_store):
    """The Dashboard's command form: a store path names its own source, so no session cap."""
    write_sessions({"_last": _make_entry(str(wide_store))})

    child = _native("list", "--format", "json", "--limit", "1000000", "--", str(wide_store))

    count, warnings = _listing(child)
    assert count == _LIMIT_CAP + 2
    assert warnings == []


@pytest.mark.native_bwave
def test_explicit_store_query_takes_a_limit_beyond_usize(wide_store):
    """A store path is not capped, so a limit past ``usize`` must not overflow the held-value read."""
    child = _native("signal", str(wide_store), "-s", "tb.clk", "-t", "2:2", "--limit", "9" * 25)

    assert child.returncode == 0, child.stderr
    assert "2 clk 0" in child.stdout


@pytest.mark.native_bwave
def test_a_limit_with_an_overflowing_prefix_stays_invalid(wide_store):
    child = _native("list", str(wide_store), "--limit", "9" * 25 + "x")

    assert child.returncode == 2
    assert "--limit must be a positive integer" in child.stderr


@pytest.mark.native_bwave
@pytest.mark.parametrize(
    ("args", "code", "stdout", "stderr"),
    [
        (["@dut", "--grep", "s999*"], 0, "s9999", ""),
        (["--format", "json", "--grep", "s999*"], 0, '"s9999"', ""),
        (["{store}", "--grep", "s999*"], 0, "s9999", ""),
        (["@dut", "--grep", "*"], 0, "", "limit (400) reached"),
        (["@dut", "--grep", "[oops"], 2, "", "invalid glob pattern"),
        (["{store}", "--grep", "--wave"], 2, "", "unexpected argument '--wave'"),
        (["@dut", "--grep"], 2, "", "--grep requires a pattern argument"),
        (["@nope", "--grep", "s1"], 1, "", "No registered alias '@nope'"),
    ],
    ids=[
        "alias",
        "default",
        "explicit",
        "list-default",
        "bad-glob",
        "dash-pattern",
        "no-pattern",
        "unknown-alias",
    ],
)
def test_grep_lists_matching_signals(wide_store, args, code, stdout, stderr):
    # An explicit store needs no session store, so only the session cases register one.
    if "{store}" not in args:
        write_sessions(
            {"dut": _make_entry(str(wide_store)), "_last": _make_entry(str(wide_store))}
        )

    child = _native(*(str(wide_store) if arg == "{store}" else arg for arg in args))

    assert child.returncode == code, child.stderr
    assert stdout in child.stdout
    assert stderr in child.stderr


@pytest.mark.native_bwave
@pytest.mark.parametrize(
    ("stored", "args", "signal"),
    [
        ({"_last": "{trace}"}, ["wave", "-t", "1:10", "-s", "*req*"], "req"),
        (
            {"baseline": "{trace}", "_last": "/nonexistent/path.fst"},
            ["@baseline", "wave", "-t", "1:10", "-s", "*req*"],
            "req",
        ),
        (
            {"_last": "/nonexistent/path.fst"},
            ["{trace}", "wave", "-t", "1:5", "-s", "*ack*"],
            "ack",
        ),
        (
            {"_last": "/nonexistent/path.fst"},
            ["{trace}", "value", "-t", "5", "-s", "*ack*"],
            "ack",
        ),
    ],
    ids=["default", "alias", "explicit", "explicit-value-t"],
)
def test_query_resolves_named_and_explicit_traces(stored, args, signal):
    _ensure_bwave_fixture()
    trace = str(BWAVE.resolve())
    write_sessions(
        {alias: _make_entry(path.replace("{trace}", trace)) for alias, path in stored.items()}
    )

    r = _native(*(arg.replace("{trace}", trace) for arg in args))

    assert r.returncode == 0, r.stderr
    assert signal in r.stdout


@pytest.mark.native_bwave
def test_register_dir_names_stray_vcd_dump(tmp_path):
    dump = tmp_path / "sim.vcd"
    dump.write_bytes(b"")
    code, _out, msg = _register_file(tmp_path)
    assert code == 1
    assert msg == (
        f"ERROR: No trace file found in {tmp_path}\n"
        "VCD dumps here that are not named trace.vcd: sim.vcd\n"
        "Declare the dump in [flows.sim].trace_files and re-run the sim, "
        "or pass the file directly (a raw VCD needs --build to register):\n"
        f"  bwave register {quote_arg(str(dump))} --as ALIAS --build\n"
    )


@pytest.mark.native_bwave
def test_register_lists_five_stray_vcds_and_counts_the_rest(tmp_path):
    for name in "gfedcba":
        (tmp_path / f"{name}.vcd").write_bytes(b"")
    code, _out, msg = _register_file(tmp_path)
    assert code == 1
    assert "a.vcd, b.vcd, c.vcd, d.vcd, e.vcd and 2 more" in msg
    assert "f.vcd" not in msg


@pytest.mark.native_bwave
def test_register_missing_trace_includes_incident(tmp_path):
    (tmp_path / "trace_status.json").write_text(
        '{"current_status": "failed", "failure_reason": "no artifact"}\n', encoding="utf-8"
    )
    (tmp_path / "trace_incident.txt").write_text(
        "reason: trace requested but no queryable .fst store or .vcd was produced\n",
        encoding="utf-8",
    )
    code, _out, msg = _register_file(tmp_path)
    assert code == 1
    assert "No trace file found" in msg
    assert "trace_status.json" in msg
    assert "failure_reason" in msg


@pytest.mark.native_bwave
def test_register_raw_vcd_refuses_and_registers_nothing(tmp_path, session_file):
    """A raw .vcd is refused non-zero — never bound as an unqueryable alias.

    The query engine needs a built store, so a VCD alias can only ever answer
    "requires a built waveform store". Registering it rc=0 handed scripted
    callers a green light for a command that could not work (F-32c).
    """
    vcd = tmp_path / "it's waveform.vcd"
    vcd.write_text("$enddefinitions $end\n", encoding="utf-8")

    code, _out, msg = _register_file(vcd)
    assert code == 2, "caller-input refusal must use the usage exit code"
    assert "raw VCD" in msg
    assert "bwave build" in msg
    assert "waveform.fst" in msg
    assert f"bwave register {quote_arg(str(vcd))} --as ALIAS --build" in msg
    assert not session_file.exists(), "a refused registration must not write a session"


@pytest.mark.native_bwave
@pytest.mark.parametrize("outcome", ["built", "failed"])
def test_register_raw_vcd_build(tmp_path, session_file, outcome):
    """`--build` converts the VCD and registers the store, or registers nothing."""
    name = "it's waveform.vcd" if outcome == "failed" else "waveform.vcd"
    vcd = tmp_path / name
    store = vcd.with_suffix(".fst")
    if outcome == "built":
        vcd.write_bytes((FIXTURE_DIR / "test_distance.vcd").read_bytes())

        code, out, err = _register_file(vcd, "--build")

        assert code == 0, err
        assert stored_sessions()["dut"]["trace"] == str(store.resolve())
        assert "wrote waveform.fst" in out
        listed = _native("@dut", "list")
        assert listed.returncode == 0, listed.stderr
        assert "req" in listed.stdout and "ack" in listed.stdout
        return
    vcd.write_text("$enddefinitions $end\n", encoding="utf-8", newline="\n")

    code, _out, msg = _register_file(vcd, "--build")

    assert code == 1
    assert "could not build a queryable store" in msg
    assert f"`bwave build {quote_arg(str(vcd))} -o {quote_arg(str(store))}`" in msg
    log = tmp_path / "trace.fst.stderr"
    assert "declares no signals" in log.read_text(encoding="utf-8")
    assert not session_file.exists()


@pytest.mark.native_bwave
def test_register_build_refuses_to_clobber_an_existing_store(tmp_path, session_file):
    """`--build` writes <name>.fst unscoped; an existing one may be scoped.

    Nothing on disk distinguishes a store someone built with `bwave build
    --scope tb.dut` from one register would write, so overwriting it silently
    is a data loss the user never asked for by typing `register`.
    """
    vcd = tmp_path / "it's waveform.vcd"
    vcd.write_text("$enddefinitions $end\n", encoding="utf-8")
    existing = vcd.with_suffix(".fst")
    existing.write_bytes(b"precious-scoped-store")

    code, _out, msg = _register_file(vcd, "--build")

    assert code == 2, "caller-input refusal must use the usage exit code"
    assert "refusing to overwrite" in msg
    assert "--scope" in msg
    assert f"bwave register {quote_arg(str(existing))}" in msg  # the register-it-as-is way out
    assert f"bwave build {quote_arg(str(vcd))} -o {quote_arg(str(existing))}" in msg
    assert existing.read_bytes() == b"precious-scoped-store"
    assert not session_file.exists()


@pytest.mark.native_bwave
@pytest.mark.parametrize("dump", ["vcd", "fifo"])
def test_register_sim_dir_falling_back_to_vcd_shows_why_conversion_failed(
    tmp_path, session_file, dump
):
    """A sim dir only resolves to a raw VCD when its own VCD→FST already failed.

    Refusing is right (the alias would be unqueryable either way), but pointing
    at `bwave build` without a word about the failure sends the user at the
    command that just lost. The trace manifest carries the reason — show it.
    A dump that is no regular file (a FIFO without a writer) is refused unopened.
    """
    if dump == "vcd":
        (tmp_path / "trace.vcd").write_text("$enddefinitions $end\n", encoding="utf-8")
    else:
        os.mkfifo(tmp_path / "trace.vcd")
    (tmp_path / "trace_status.json").write_text(
        '{"failure_reason": "bwave binary not found"}', encoding="utf-8"
    )

    code, out, msg = _register_file(tmp_path)

    assert code == 2, "caller-input refusal must use the usage exit code"
    assert "raw VCD" in msg
    assert "bwave binary not found" in msg
    assert "VCD conversion failed (rc=" in msg
    assert ("[bwave] post-processing VCD -> .fst" in out) == (dump == "vcd")
    assert not session_file.exists()


@pytest.mark.native_bwave
@pytest.mark.parametrize("layout", ["vcd", "fifo", "read-only"])
def test_register_sim_dir_converts_its_dump(tmp_path, layout):
    """A sim directory's dump is built into the store `register` records.

    The store lands in the sim directory, or in the cache bucket of the
    temporary directory when the sim directory refuses it.
    """
    if layout == "read-only" and (os.name == "nt" or os.geteuid() == 0):
        pytest.skip("a read-only directory only stops an unprivileged POSIX user")
    sim = tmp_path / "sim"
    sim.mkdir()
    dump = sim / ("trace.fifo" if layout == "fifo" else "trace.vcd")
    dump.write_bytes(b"$date today $end\n" + (FIXTURE_DIR / "test_distance.vcd").read_bytes())
    published = sim / "trace.fst"
    expected = waveform_cache_dir(sim) / "trace.fst" if layout == "read-only" else published
    if layout == "read-only":
        sim.chmod(0o555)
    try:
        code, out, err = _register_file(sim)
    finally:
        sim.chmod(0o755)

    assert code == 0, err
    assert "[bwave] post-processing VCD -> .fst" in out
    assert "[bwave] wrote trace.fst (" in out
    assert f"@dut -> {expected}" in out
    assert expected.is_file()
    assert published.exists() == (layout != "read-only")
    assert (sim / "trace.vcd").exists()  # the fifo layout materialized it
    listed = _native("@dut", "list")
    assert listed.returncode == 0, listed.stderr
    assert "req" in listed.stdout


def _lay_out_stores(layout: str, sim: Path, cache: Path) -> tuple[Path | None, Path | None]:
    """Place stores for *layout*; return the one registered and the directory refused as ambiguous."""

    def put(directory: Path, name: str) -> Path:
        store = directory / name
        store.write_bytes(COUNTER_FST.read_bytes())
        return store

    if layout == "published":
        return put(sim, "run.fst"), None
    if layout in ("cached", "locked-tmpdir"):
        return put(cache, "trace.fst"), None
    if layout == "both":
        put(cache, "trace.fst")
        return put(sim, "run.fst"), None
    if layout == "ambiguous":
        put(sim, "a.fst")
        put(sim, "b.fst")
        return None, sim
    put(cache, "a.fst")
    put(cache, "b.fst")
    put(sim, "run.fst")
    return None, cache


@pytest.mark.native_bwave
@pytest.mark.parametrize(
    "layout", ["published", "cached", "both", "locked-tmpdir", "ambiguous", "ambiguous-cache"]
)
def test_register_sim_dir_selects_the_store(tmp_path, monkeypatch, session_file, layout):
    """The sim directory's store wins over the cache's; two viable stores in one are refused."""
    sim = tmp_path / "sim"
    sim.mkdir()
    locked = tmp_path / "locked-tmp"
    if layout == "locked-tmpdir":
        if os.name == "nt" or os.geteuid() == 0:
            pytest.skip("a read-only directory only stops an unprivileged POSIX user")
        # TMPDIR names an existing directory no file can be created in; the
        # temporary directory is the first of TMPDIR, TEMP, TMP that takes a file.
        locked.mkdir()
        locked.chmod(0o555)
        monkeypatch.setenv("TEMP", str(session_file.parent.parent))
        monkeypatch.setenv("TMP", str(session_file.parent.parent))
        monkeypatch.setenv("TMPDIR", str(locked))
        monkeypatch.setattr(tempfile, "tempdir", None)
    expected, ambiguous = _lay_out_stores(layout, sim, waveform_cache_dir(sim))
    try:
        code, out, err = _register_file(sim)
    finally:
        if locked.exists():
            locked.chmod(0o755)

    assert "post-processing" not in out
    if ambiguous is not None:
        assert code == 1
        assert err == f"ERROR: Multiple *.fst files in {ambiguous}:\n  a.fst\n  b.fst\n"
        assert not session_file.exists()
        return
    assert code == 0, err
    assert f"@dut -> {expected}" in out
    assert not (sim / "trace.fst").exists()


@pytest.mark.native_bwave
def test_register_rejects_header_only_fst(tmp_path, session_file):
    """Direct-file register must refuse a header-only (zero-signal) store.

    The suffix check alone let a Verilator auto---main artifact — valid FST
    header, no signal data — get registered, after which every query
    "succeeded" with empty output. Registration is the cheap moment to
    catch it, with an error that names the file and the cause.
    """
    trace = tmp_path / "trace.fst"
    trace.write_bytes(FST_HEADER_BYTES)

    code, _out, msg = _register_file(trace)
    assert code == 2, "caller-input refusal must use the usage exit code"
    assert "trace.fst" in msg, msg
    assert "no signal data" in msg, msg
    assert "header-only" in msg, msg
    # Nothing may be registered on failure.
    assert not session_file.exists()


@pytest.mark.native_bwave
def test_register_dir_with_header_only_store_names_the_real_problem(tmp_path):
    """A sim dir whose only .fst is header-only must not just say "no trace".

    find_trace filters stores through structural inspection, so the header-only file
    was invisible: the search fell to "No trace file found" (or blamed a raw
    VCD) while the actual problem — an unqueryable store sitting right there
    — went unmentioned.
    """
    (tmp_path / "trace.fst").write_bytes(FST_HEADER_BYTES)

    code, _out, msg = _register_file(tmp_path)
    assert code == 1
    assert "No trace file found" in msg, msg
    assert "trace.fst" in msg, msg
    assert "header-only" in msg, msg


def test_register_trace_raises_when_the_store_cannot_be_written(
    tmp_path, monkeypatch, session_file
):
    trace = tmp_path / "trace.fst"
    trace.write_bytes(MINIMAL_FST_BYTES)
    hold_replaces(monkeypatch, {session_file: 6})  # three attempts per registration

    with pytest.raises(OSError, match="could not write session file"):
        sessions.register_trace(trace, alias="dut")

    assert not session_file.exists()


def test_save_sessions_retries_transient_staging_write_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, session_file: Path
) -> None:
    trace = tmp_path / "trace.fst"
    trace.write_bytes(MINIMAL_FST_BYTES)
    attempts = hold_writes(
        monkeypatch,
        lambda path: path.parent == session_file.parent and path != session_file,
        failures=3,
    )

    sessions.register_trace(trace, alias="dut")

    assert len(attempts) == 4
    assert stored_sessions()["dut"]["trace"] == str(trace.resolve())


@pytest.mark.native_bwave
def test_register_trace_updates_last_and_keeps_markers(tmp_path):
    a, b, c = (tmp_path / f"{name}.fst" for name in "abc")
    for trace in (a, b, c):
        trace.write_bytes(COUNTER_FST.read_bytes())
    sessions.register_trace(a, alias="a")
    sessions.register_trace(b, alias="b")
    stored = stored_sessions()
    assert stored["a"]["trace"] == str(a.resolve())
    assert stored["b"]["trace"] == stored["_last"]["trace"] == str(b.resolve())
    assert _markers("@a", "set", "start", str(2**64 + 1))[0] == 0
    assert _markers("set", "last_only", "99")[0] == 0

    child = _native("register", str(c), "--as", "a")
    assert (child.returncode, child.stdout) == (0, f"@a -> {c}\n"), child.stderr
    assert "top scope: counter_4bit_tb (written " in child.stderr

    stored = stored_sessions()
    assert stored["a"]["trace"] == stored["_last"]["trace"] == str(c.resolve())
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", stored["a"]["registered_at"])
    assert stored["a"]["markers"] == {"start": 2**64 + 1}
    assert stored["_last"]["markers"] == {"last_only": 99}
    assert stored["b"]["trace"] == str(b.resolve())


@pytest.mark.native_bwave
def test_register_reports_trace_identity_and_age():
    """`register` must say which design it just bound, and how old it is.

    A shared-container cache collision once bound an AXI-bridge query to an
    unrelated serial-comm testbench's waveform; nothing in the register
    output hinted at the mismatch, so the agent debugged a design it was not
    working on. The top scope is the design's identity — print it.
    """
    _ensure_bwave_fixture()

    _code, _out, err = _register_file(BWAVE)
    assert "top scope:" in err, err
    assert "written" in err, err
    assert "confirm this is the design under test" in err, err


@pytest.mark.native_bwave
@pytest.mark.parametrize(
    ("name", "hint"),
    [
        ("123", "t123"),
        ("5c", "at_5c"),
        ("10ns", "at_10ns"),
        ("7t", "at_7t"),
        ("3us", "at_3us"),
        ("+5c", "at_+5c"),
        ("a:b", "a_b"),
        (":x", "_x"),
        ("\uff11\uff12\uff13", None),
        ("", None),
        ("-bad", None),
        ("has space", None),
        ("wave", None),
    ],
)
def test_markers_set_refuses_names_typed_arguments_claim(tmp_path, name, hint):
    _registered(tmp_path)

    code, out, err = _markers("@dut", "set", name, "10")

    assert (code, out) == (1, "")
    assert "invalid marker name" in err
    if hint is not None:
        assert f"'{hint}'" in err
    assert "markers" not in stored_sessions()["dut"]


@pytest.mark.native_bwave
@pytest.mark.parametrize("name", ["t12", "irq_start", "cyc_5", "5C"])
def test_markers_set_accepts_names_with_a_label(tmp_path, name):
    _registered(tmp_path)

    code, out, err = _markers("@dut", "set", name, "10")

    assert (code, out) == (0, f"@dut: {name} = 10\n"), err
    assert stored_sessions()["dut"]["markers"] == {name: 10}


@pytest.mark.native_bwave
def test_markers_set_list_delete(tmp_path):
    # A session written before `set` refused time-token names holds one (#4735),
    # and Python writes integers of any size.
    _registered(tmp_path, {"5c": 30, "big": 2**64 + 1})

    code, out, err = _markers("@dut", "set", "done", "2_0")
    assert (code, out) == (0, "@dut: done = 20\n"), err
    assert _markers("@dut", "set", "start", "10")[:2] == (0, "@dut: start = 10\n")
    code, out, err = _markers("@dut", "set", "late", "10000000001")
    assert (code, out) == (0, "@dut: late = 10000000001\n")
    assert "implausibly large (>1e+10)" in err

    code, out, err = _markers("@dut", "list")
    assert (code, err) == (0, "")
    assert out == (
        "@dut markers:\n"
        "  start                10\n"
        "  done                 20\n"
        "  5c                   30\n"
        "  late                 10000000001\n"
        "  big                  18446744073709551617\n"
    )

    for name in ("start", "5c"):
        code, out, err = _markers("@dut", "delete", name)
        assert (code, out) == (0, f"@dut: deleted marker '{name}'\n"), err
    # The Dashboard Waveform Viewer's reader.
    assert sessions.alias_markers("dut") == {"done": 20, "late": 10000000001, "big": 2**64 + 1}


_REFUSALS = [
    pytest.param(
        ["@ghost", "list"],
        ["No registered alias '@ghost'", "Or list known aliases by reading:"],
        id="unknown-alias",
    ),
    pytest.param(["@dut"], ["markers requires an action"], id="no-action"),
    pytest.param(["@dut", "Bogus"], ["unknown markers action 'bogus'"], id="unknown-action"),
    pytest.param(["@dut", "set", "x"], ["requires NAME and CYCLE"], id="set-missing-cycle"),
    pytest.param(["@dut", "set", "x", "1.5"], ["must be an integer, got '1.5'"], id="bad-cycle"),
    pytest.param(["@dut", "set", "x", "1" * 4301], ["must be an integer"], id="huge-cycle"),
    pytest.param(["@dut", "set", "x", "-3"], ["must be non-negative, got -3"], id="negative"),
    pytest.param(["@dut", "delete"], ["markers delete requires NAME"], id="delete-no-name"),
    pytest.param(
        ["@dut", "delete", "nope"], ["marker 'nope' not found in @dut"], id="delete-unknown"
    ),
]


@pytest.mark.native_bwave
@pytest.mark.parametrize(("extra", "fragments"), _REFUSALS)
def test_markers_refusals_exit_nonzero(tmp_path, extra, fragments):
    _registered(tmp_path, {"m": 1})
    store = sessions.current_session_store().path
    before = store.read_bytes()

    code, out, err = _markers(*extra)

    assert (code, out) == (1, "")
    for fragment in fragments:
        assert fragment in err
    assert store.read_bytes() == before


@pytest.mark.native_bwave
@pytest.mark.parametrize(
    ("alias", "argv", "name", "target"),
    [
        ("dut", ["@dut", "wave", "-s", "top.dut.state", "-t", "5c:12c"], "5c", "@dut"),
        ("my dut", ["@my dut", "value", "--at", "10ns", "-s", "top.dut.state"], "10ns", "@my dut"),
    ],
    ids=["wave-range", "value-at-spaced-alias"],
)
def test_query_keeps_typed_time_over_a_conflicting_marker(alias, argv, name, target):
    _ensure_bwave_fixture()
    write_sessions({alias: _make_entry(str(BWAVE.resolve()), markers={"5c": 10, "10ns": 3})})
    # `-s *req*` makes a wrong substitution change the rows the query prints.
    argv = ["*req*" if part == "top.dut.state" else part for part in argv]
    native = _native(*argv)
    assert native.returncode == 0, native.stderr
    warnings = [x for x in native.stderr.splitlines() if x.startswith("WARNING: marker")]
    assert len(warnings) == 1
    assert f"marker '{name}' on @{alias} does not apply" in warnings[0]
    assert f"bwave markers {quote_arg(target)} delete {quote_arg(name)}" in warnings[0]


_UNKNOWN_MARKER_CASES: list[tuple[list[str], str, str]] = [
    (["@dut", "value", "--at", "typo"], "typo", "dut"),
    (["@dut", "value", "--at=typo"], "typo", "dut"),
    (["@dut", "value", "-t", "typo"], "typo", "dut"),
    (["@dut", "value", "--at", "typo "], "typo ", "dut"),
    (["@dut", "value", "--format=json", "--at", "typo"], "typo", "dut"),
    (["@dut", "wave", "-s", "*", "-t", "start:typo"], "typo", "dut"),
    (["@dut", "wave", "-s", "*", "-t", "typo"], "typo", "dut"),
    (["@dut", "signal", "-t", ":typo"], "typo", "dut"),
    (["@dut", "find", "sig", "1", "--time=typo:done"], "typo", "dut"),
    (["@dut", "find", "sig", "1", "-ttypo:done"], "typo", "dut"),
    (["@dut", "find", "sig", "1", "--before", "typo"], "typo", "dut"),
    (["@dut", "find", "sig", "1", "--before", "typo", "--async"], "typo", "dut"),
    (["@dut", "sample", "sig", "1", "-s", "*", "--after=typo"], "typo", "dut"),
    (["@dut", "diff", "typo", "done"], "typo", "dut"),
    (["@dut", "diff", "-s", "typo", "start", "typo"], "typo", "dut"),
    (["@dut", "distance", "a", "1", "-t", "typo:"], "typo", "dut"),
    (["@dut", "stats", "-t", "typo:20c"], "typo", "dut"),
    (["value", "--at", "typo"], "typo", "_last"),
]


@pytest.mark.native_bwave
@pytest.mark.parametrize(("argv", "token", "alias"), _UNKNOWN_MARKER_CASES)
def test_query_unknown_or_deleted_marker_exits_usage(argv, token, alias):
    markers = {"start": 10, "done": 20, "5c": 30}
    _ensure_bwave_fixture()
    write_sessions({alias: _make_entry(str(BWAVE.resolve()), markers=markers)})

    run = _native(*argv)

    assert run.returncode == 2
    assert f"unknown marker '{token}' on @{alias}" in run.stderr
    assert "Available markers: done, start" in run.stderr
    assert "5c" not in run.stderr


_MARKER_CYCLE_PAIRS = [
    ("find *req* 1 --before hs --count", "find *req* 1 --before 25 --count", 0),
    ("find *req* 1 --after hs --first", "find *req* 1 --after 25 --first", 2),
    ("find *req* 1 --before hs", "find *req* 1 --before 25", 0),
    ("find *req* 1 --after hs", "find *req* 1 --after 25", 0),
    (
        "sample *req* 1 -s *data* --before hs --count",
        "sample *req* 1 -s *data* --before 25 --count",
        0,
    ),
    (
        "sample *req* 1 -s *data* --after hs --first",
        "sample *req* 1 -s *data* --after 25 --first",
        2,
    ),
    ("sample *req* 1 -s *data* --after hs", "sample *req* 1 -s *data* --after 25", 0),
    ("find *req* 1 --before=hs --count", "find *req* 1 --before=25 --count", 0),
    ("find *req* 1 --time=hs:he", "find *req* 1 --time=25:35", 0),
    ("find *req* 1 -ths:he", "find *req* 1 -t25:35", 0),
    ("value --at=hs -s *req*", "value --at=25 -s *req*", 0),
    ("diff -s *data* hs he", "diff -s *data* 25 35", 0),
    ("find *req* 1 --before hs --async --count", "find *req* 1 --before 265 --async --count", 0),
    ("signal -s *req* -t hs:he", "signal -s *req* -t 25:35", 0),
    ("diff hs he -s *data*", "diff 25 35 -s *data*", 0),
    ("diff -s *data* -- hs he", "diff -s *data* -- 25 35", 0),
    ("value -t hs -s *req*", "value --at 25 -s *req*", 0),
    ("value -t 25 -s *req*", "value --at 25 -s *req*", 0),
    ("wave -s *req* -t 20:40", "wave -s *req* -t 20:40 --marker hs 25c --marker he 35c", 0),
    ("find *req* 1 --after late --async --count", "find *req* 1 --after 536 --async --count", 0),
    ("find *req* 1 --before late --async --count", "find *req* 1 --before 536 --async --count", 0),
]


@pytest.mark.native_bwave
@pytest.mark.parametrize(
    ("marker_form", "cycle_form", "returncode"),
    [pytest.param(*row, id="-".join(map(str, row))) for row in _MARKER_CYCLE_PAIRS],
)
def test_marker_matches_its_cycle_form(marker_form, cycle_form, returncode):
    """A Marker behaves like its cycle typed in its place: same output, refusal, exit code."""
    _ensure_bwave_fixture()
    markers = {"hs": 25, "he": 35, "late": 1000}
    write_sessions({"dut": _make_entry(str(BWAVE.resolve()), markers=markers)})

    by_marker = _native("@dut", *marker_form.split())
    by_cycle = _native("@dut", *cycle_form.split())

    assert by_marker.returncode == returncode, by_marker.stderr
    assert (by_marker.returncode, by_marker.stdout, by_marker.stderr) == (
        by_cycle.returncode,
        by_cycle.stdout,
        by_cycle.stderr,
    )


@pytest.mark.native_bwave
def test_async_marker_bound_on_a_clockless_trace_is_refused(tmp_path):
    """The native cycle resolver refuses a Marker bound on a trace with no clock."""
    native = _native_bwave_binary()
    store = tmp_path / "no_clock.fst"
    built = run_bounded_child(
        [str(native), "build", str(FIXTURE_DIR / "test_no_clock.vcd"), "-o", str(store)],
        timeout=2 * hang_guard_s(),
    )
    assert built.returncode == 0, built.stderr
    write_sessions({"nc": _make_entry(str(store.resolve()), markers={"m": 2})})

    result = _native("@nc", "find", "*enable*", "1", "--before", "m", "--async")

    assert result.returncode == 2
    assert "no clock detected" in result.stderr
    assert "--before 2c:" in result.stderr


@pytest.mark.native_bwave
def test_native_wave_labels_precede_the_delimiter():
    """Stored Marker labels go before `--`, where `wave` still takes options."""
    _ensure_bwave_fixture()
    write_sessions({"dut": _make_entry(str(BWAVE.resolve()), markers={"hs": 25, "he": 35})})

    result = _native("@dut", "wave", "-s", "*req*", "-t", "20:40", "--")

    assert result.returncode == 0, result.stderr
    lines = result.stdout.splitlines()
    header = next(i for i, line in enumerate(lines) if line.startswith("cycle"))
    assert "hs" in lines[header - 1]
    assert "he" in lines[header - 1]
