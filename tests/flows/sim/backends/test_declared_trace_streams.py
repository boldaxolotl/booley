"""#2929: declared ``trace_files`` VCDs stream through named pipes on POSIX.

Each case runs a real adapter (Verilator or Icarus) whose simulator is a small
Python script acting on the declared path, with the native B-Wave binary fake
standing in for the native ``bwave build``.
"""

from __future__ import annotations

import json
import math
import os
import sys
from pathlib import Path
from typing import NamedTuple

import pytest
from tests.bwave.native_binary import answer_vcd_build, fake_native_binary
from tests.conftest import MINIMAL_FST_BYTES
from tests.time_budget import hang_guard_s, scaled

from booley.bwave import waveform_store
from booley.flows.sim import trace_session
from booley.flows.sim.adapter_transport import AdapterTransportIdentity, read_adapter_result
from booley.flows.sim.backends import icarus as icarus_adapter
from booley.flows.sim.backends import verilator as verilator_adapter
from booley.flows.sim.backends.declared_streams import DeclaredTraceStreams
from booley.flows.sim.trace_session import TraceSession

pytestmark = pytest.mark.skipif(os.name != "posix", reason="named pipes need POSIX")

_RUN_TIMEOUT_S = hang_guard_s()
_VCD = (
    "$timescale 1ns $end\n$scope module tb $end\n$var wire 1 ! clk $end\n"
    "$upscope $end\n$enddefinitions $end\n#0\n0!\n#5\n1!\n"
)

# A simulator that follows FAKE_SIM: ``;``-separated ``op:arg`` steps in its cwd.
_FAKE_SIM = f"""#!{sys.executable}
import json, os, stat, time

VCD = {_VCD!r}
FST = {MINIMAL_FST_BYTES!r}


def kind(path):
    try:
        mode = os.lstat(path).st_mode
    except OSError:
        return "missing"
    return "fifo" if stat.S_ISFIFO(mode) else "file"


types = {{}}
for step in os.environ["FAKE_SIM"].split(";"):
    op, _, arg = step.partition(":")
    if op == "record":
        types.update({{path: kind(path) for path in arg.split(",")}})
        with open("types.json", "w") as out:
            json.dump(types, out)
    elif op == "write":
        with open(arg, "w") as out:
            out.write(VCD)
    elif op == "write_fst":
        with open(arg, "wb") as out:
            out.write(FST)
    elif op == "write_cut":
        with open(arg, "w") as out:
            out.write(VCD[:-1])
    elif op == "flood":
        with open(arg, "w") as out:
            out.write(VCD + "#9\\n1!\\n" * 150000)
    elif op == "unlink":
        if os.path.lexists(arg):
            os.unlink(arg)
        with open(arg, "w") as out:
            out.write(VCD)
    elif op == "replace":
        with open("swap.tmp", "w") as out:
            out.write(VCD)
        os.replace("swap.tmp", arg)
    elif op == "hang":
        time.sleep(60)
print("[SIM_RESULT] PASSED")
"""


class Dirs(NamedTuple):
    build: Path
    run: Path
    work: Path


class Outcome(NamedTuple):
    output: str
    dirs: Dirs

    def types(self) -> dict[str, str]:
        return json.loads((self.dirs.run / "types.json").read_text(encoding="utf-8"))

    def attempts(self, kind: str) -> list[dict[str, str]]:
        status = json.loads((self.dirs.work / "trace_status.json").read_text(encoding="utf-8"))
        return [attempt for attempt in status["attempts"] if attempt["kind"] == kind]


@pytest.fixture(autouse=True)
def _streaming_host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Re-enable streaming (the sim conftest disables it) and keep the cache local."""
    monkeypatch.setattr(waveform_store, "can_stream_waveform", lambda: True)
    answer_vcd_build(fake_native_binary(tmp_path / "bwave", monkeypatch))
    cache = tmp_path / "cache"
    monkeypatch.setattr(
        trace_session,
        "waveform_cache_dir",
        lambda *_args, **_kwargs: cache.mkdir(exist_ok=True) or cache,
    )


def _refusing_bwave(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = fake_native_binary(tmp_path / "refusing", monkeypatch)
    fake.answer("build", stderr="fake bwave refused the input\n", returncode=1)


def _stage(adapter: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, steps: str) -> Dirs:
    """Create the build, run and work directories and the fake simulator for *adapter*."""
    dirs = Dirs(tmp_path / "build", tmp_path / "run", tmp_path / "work")
    for directory in dirs:
        directory.mkdir(parents=True, exist_ok=True)
    sim = dirs.build / "fake_sim"
    sim.write_text(_FAKE_SIM, encoding="utf-8")
    sim.chmod(0o755)
    monkeypatch.setenv("FAKE_SIM", steps)
    if adapter == "icarus":
        (dirs.build / "sim_cfg.scr").write_text("", encoding="utf-8")
        # The adapter resolves `vvp` on PATH: a directory holding only the fake simulator.
        fake_bin = tmp_path / "fake-bin"
        fake_bin.mkdir(exist_ok=True)
        (fake_bin / "vvp").symlink_to(sim)
        monkeypatch.setenv("PATH", f"{fake_bin}{os.pathsep}{os.environ['PATH']}")
    else:
        (dirs.build / "Vtb_top").symlink_to(sim)
    return dirs


def _run(
    adapter: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    steps: str,
    entries: list[str],
    *,
    precreate: dict[str, str] | None = None,
    timeout: int = _RUN_TIMEOUT_S,
    trace_mode: verilator_adapter.TraceMode = verilator_adapter.TraceMode.NATIVE_FST,
    transport: AdapterTransportIdentity | None = None,
    stream_declared_traces: bool = True,
) -> Outcome:
    """Run one traced simulation of *adapter* whose simulator performs *steps*."""
    dirs = _stage(adapter, tmp_path, monkeypatch, steps)
    for name, content in (precreate or {}).items():
        (dirs.run / name).write_text(content, encoding="utf-8")
    if adapter == "icarus":
        run = icarus_adapter.run_icarus_image(
            build_dir=dirs.build,
            run_cwd=dirs.run,
            work_dir=dirs.work,
            vcd=True,
            trace_files=entries,
            timeout=timeout,
            transport=transport,
            stream_declared_traces=stream_declared_traces,
        )
    else:
        run = verilator_adapter.run_verilated_binary(
            top_module="tb_top",
            bin_dir=dirs.build,
            run_cwd=dirs.run,
            work_dir=dirs.work,
            vcd=True,
            trace_mode=trace_mode,
            trace_args=["--trace={file}"],
            trace_files=entries,
            timeout=timeout,
            transport=transport,
            stream_declared_traces=stream_declared_traces,
        )
    return Outcome(run.output, dirs)


_CUT_WARNING = (
    "WARNING: input does not end with a newline; the final line (byte {offset}) "
    "may be a truncated record"
)


@pytest.mark.parametrize(
    ("adapter", "steps", "entries", "mode", "offset"),
    [
        pytest.param("icarus", "write_cut:dump.vcd", [], None, 109, id="post_run"),
        pytest.param(
            "verilator",
            "write_cut:../work/trace.fifo",
            [],
            verilator_adapter.TraceMode.VCD_FIFO,
            109,
            id="fifo",
        ),
        pytest.param(
            "verilator", "write_cut:fpu.vcd", ["fpu.vcd"], None, 109, id="declared_stream"
        ),
    ],
)
def test_conversion_warning_reaches_the_trace_result(
    adapter, steps, entries, mode, offset, tmp_path, monkeypatch
):
    """#5059: a successful conversion's `WARNING:` lines travel with its trace result."""
    identity = AdapterTransportIdentity(
        adapter=adapter,
        attempt_token="token",
        target_identity="target",
        selected_tests=(),
        result_path=tmp_path / "result.json",
    )
    kwargs = {"trace_mode": mode} if mode else {}
    out = _run(adapter, tmp_path, monkeypatch, steps, entries, transport=identity, **kwargs)

    warning = _CUT_WARNING.format(offset=offset)
    assert warning in out.output
    result = read_adapter_result(identity)
    trace = result.trace
    assert result.passed
    assert trace is not None
    assert (trace.status, trace.warnings) == ("ok", (warning,))


_FIFO_DIAGNOSTICS = (
    "[bwave] WARNING: bwave exited with rc=1",
    "[bwave] stderr: fake bwave: no VCD header",
)
_POST_RUN_DIAGNOSTICS = ("VCD not found:", "[bwave] WARNING: post-process failed (rc=None)")


@pytest.mark.parametrize(
    ("adapter", "mode", "steps", "entries", "subject", "kind", "evidence", "diagnostics"),
    [
        pytest.param(
            "verilator",
            verilator_adapter.TraceMode.VCD_FIFO,
            "write:fpu.vcd",
            ["fpu.vcd"],
            "the FIFO conversion",
            "fifo_cleanup",
            "fake bwave: no VCD header",
            _FIFO_DIAGNOSTICS,
            id="fifo-recovered",
        ),
        pytest.param(
            "verilator",
            verilator_adapter.TraceMode.VCD_FIFO,
            "",
            [],
            None,
            "fifo_cleanup",
            "fake bwave: no VCD header",
            _FIFO_DIAGNOSTICS,
            id="fifo-no-waveform",
        ),
        pytest.param(
            "icarus",
            verilator_adapter.TraceMode.NATIVE_FST,
            "write:fpu.vcd",
            ["fpu.vcd"],
            "the post-run conversion of dump.vcd",
            "vcd_postprocess_build",
            "VCD not found:",
            _POST_RUN_DIAGNOSTICS,
            id="post-run-recovered",
        ),
        pytest.param(
            "icarus",
            verilator_adapter.TraceMode.NATIVE_FST,
            "",
            [],
            None,
            "vcd_postprocess_build",
            "VCD not found:",
            _POST_RUN_DIAGNOSTICS,
            id="post-run-no-waveform",
        ),
    ],
)
def test_failed_conversion_diagnostics_wait_for_the_waveform_outcome(
    adapter,
    mode,
    steps,
    entries,
    subject,
    kind,
    evidence,
    diagnostics,
    tmp_path,
    monkeypatch,
    capsys,
):
    """#5316: a declared trace that replaces a failed conversion leaves one note, not bwave errors."""
    out = _run(adapter, tmp_path, monkeypatch, steps, entries, trace_mode=mode)

    printed = capsys.readouterr().out
    lines = printed.splitlines()
    notes = [line for line in lines if line.startswith("[trace] note:")]
    stderr_path = tmp_path / "work" / "trace.fst.stderr"
    if subject:
        assert notes == [
            f"[trace] note: {subject} did not produce the trace; used the declared trace "
            f"instead (bwave output: {stderr_path})"
        ]
        assert not any(text in printed for text in diagnostics)
    else:
        assert not notes
        error = next(
            i for i, line in enumerate(lines) if line.startswith("ERROR: trace requested")
        )
        for text in diagnostics:
            assert any(text in line for line in lines[:error])
    assert evidence in out.attempts(kind)[-1]["detail"]
    assert evidence in stderr_path.read_text(encoding="utf-8")


def test_failed_supervision_still_releases_held_fifo_diagnostics(monkeypatch):
    """finalize_trace never runs when the simulator supervisor raises, so cleanup must release."""
    from types import SimpleNamespace

    events: list[str] = []
    session = SimpleNamespace(
        cleanup_fifo=lambda _conversion: events.append("cleanup"),
        report_failed_conversions=lambda *, declared_trace_used: events.append(
            f"report:{declared_trace_used}"
        ),
    )
    trace = SimpleNamespace(
        session=session, current=None, mode=verilator_adapter.TraceMode.VCD_FIFO, conversion=None
    )

    def _boom(_launch):
        raise KeyboardInterrupt

    monkeypatch.setattr(verilator_adapter, "run_supervised", _boom)

    with pytest.raises(KeyboardInterrupt):
        verilator_adapter._execute_supervised(
            [], SimpleNamespace(run_cwd=None, work_dir=None), {}, 1, trace, 0, ()
        )

    assert events == ["cleanup", "report:False"]


def _no_pipe_left(run_dir: Path, name: str) -> None:
    assert not os.path.lexists(run_dir / name)


@pytest.mark.parametrize("adapter", ["verilator", "icarus"])
def test_declared_vcd_streams_to_trace_ok(adapter, tmp_path, monkeypatch):
    out = _run(adapter, tmp_path, monkeypatch, "record:fpu.vcd;write:fpu.vcd", ["fpu.vcd"])

    assert out.types() == {"fpu.vcd": "fifo"}
    # Published as the session's own trace.fst, so `bwave register SIM_DIR` finds it.
    assert f"TRACE_OK: {tmp_path / 'work' / 'trace.fst'}" in out.output
    # The streamed store is moved onto trace.fst, so the run keeps one copy.
    assert not (tmp_path / "work" / "trace_streams" / "0-fpu.fst").exists()
    assert sorted(p.name for p in (tmp_path / "work").rglob("*.fst")) == ["trace.fst"]
    assert "[SIM_RESULT] PASSED" in out.output
    _no_pipe_left(out.dirs.run, "fpu.vcd")
    # Icarus always converts its own dump.vcd; the declared path is never converted.
    assert not [a for a in out.attempts("vcd_postprocess") if "fpu.vcd" in a.get("detail", "")]


def _assert_host_without_streaming_converts_after_the_run(tmp_path, monkeypatch):
    """Windows or no streaming support: the entry stays a plain file, converted afterwards."""
    monkeypatch.setattr(waveform_store, "can_stream_waveform", lambda: False)
    plain = _run("verilator", tmp_path, monkeypatch, "write:fpu.vcd;record:fpu.vcd", ["fpu.vcd"])

    assert plain.types() == {"fpu.vcd": "file"}
    assert "TRACE_OK" in plain.output
    assert any("fpu.vcd" in a["detail"] for a in plain.attempts("vcd_postprocess"))


@pytest.mark.parametrize(
    ("entry", "written", "op"),
    [
        pytest.param("g*.vcd", "gold.vcd", "write", id="glob"),
        pytest.param("{tmp}/abs.vcd", "{tmp}/abs.vcd", "write", id="absolute"),
        pytest.param("../outside.vcd", "../outside.vcd", "write", id="outside_run_dir"),
        pytest.param("other.fst", "other.fst", "write_fst", id="fst"),
        pytest.param(None, "fpu.vcd", "write", id="no_stream_support"),
    ],
)
def test_ineligible_entries_are_not_piped(entry, written, op, tmp_path, monkeypatch):
    """An entry that cannot stream stays a plain file next to one that does."""
    if entry is None:  # Windows or no streaming support
        _assert_host_without_streaming_converts_after_the_run(tmp_path, monkeypatch)
        return
    written = written.format(tmp=tmp_path)
    entries = [entry.format(tmp=tmp_path), "fpu.vcd"]
    steps = f"{op}:{written};record:fpu.vcd,{written};write:fpu.vcd"
    out = _run("verilator", tmp_path, monkeypatch, steps, entries)

    types = out.types()
    assert types.pop("fpu.vcd") == "fifo"
    assert set(types.values()) <= {"file"}
    assert "TRACE_OK" in out.output
    assert "TRACE_INCIDENT" not in out.output
    if written.endswith(".vcd"):  # the plain VCD was converted after the run
        details = [a["detail"] for a in out.attempts("vcd_postprocess")]
        assert any(Path(written).name in detail for detail in details)


@pytest.mark.parametrize("how", ["unlink", "replace"])
def test_unlinked_or_replaced_path_falls_back(how, tmp_path, monkeypatch):
    """A testbench that swaps the pipe for a file keeps the verdict; that file is converted."""
    out = _run("verilator", tmp_path, monkeypatch, f"record:fpu.vcd;{how}:fpu.vcd", ["fpu.vcd"])

    assert out.types() == {"fpu.vcd": "fifo"}
    assert "[SIM_RESULT] PASSED" in out.output
    assert f"TRACE_OK: {tmp_path / 'work' / 'trace.fst'}" in out.output
    assert [a["status"] for a in out.attempts("declared_stream")] == ["started", "failed"]
    assert any("fpu.vcd" in a["detail"] for a in out.attempts("vcd_postprocess"))
    _no_pipe_left(out.dirs.run, "fpu.vcd")


_NO_HEADER_TEXT = (
    "streaming fpu.vcd failed: fake bwave: no VCD header (if the testbench seeks in, "
    "reads back, or reopens this dump, make it write the dump once, front to back, "
    "or dump FST instead)"
)


def _finished_streams(tmp_path: Path, budget_s: float) -> DeclaredTraceStreams:
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    session = TraceSession(tmp_path / "work")
    session.start_conversion_budget(budget_s)
    streams = DeclaredTraceStreams.start(session, ("fpu.vcd",), run_dir)
    streams.close_inputs()
    streams.finish()
    return streams


def test_budget_exhausted_stream_keeps_its_text(tmp_path, monkeypatch):
    fake_native_binary(tmp_path / "idle", monkeypatch).answer("build", hang_s=hang_guard_s())
    streams = _finished_streams(tmp_path, 0)

    assert streams.failures == {
        "fpu.vcd": "streaming fpu.vcd failed: no usable waveform was written"
    }


def test_never_opened_pipe_keeps_verdict_and_reports_incident(tmp_path, monkeypatch):
    out = _run("verilator", tmp_path, monkeypatch, "record:fpu.vcd", ["fpu.vcd"])

    assert "[SIM_RESULT] PASSED" in out.output
    assert "TRACE_INCIDENT" in out.output
    assert _NO_HEADER_TEXT in out.output
    _no_pipe_left(out.dirs.run, "fpu.vcd")


def test_converter_exit_does_not_block_writer(tmp_path, monkeypatch):
    """A converter that died is drained, so a simulator writing 1 MiB still finishes."""
    _refusing_bwave(tmp_path, monkeypatch)
    out = _run(
        "verilator", tmp_path, monkeypatch, "flood:fpu.vcd", ["fpu.vcd"], timeout=hang_guard_s()
    )

    assert "[SIM_RESULT] PASSED" in out.output
    assert "streaming fpu.vcd failed: fake bwave refused the input" in out.output
    _no_pipe_left(out.dirs.run, "fpu.vcd")


def test_pipe_removed_after_timeout_kill(tmp_path, monkeypatch):
    out = _run(
        "verilator",
        tmp_path,
        monkeypatch,
        "record:fpu.vcd;hang",
        ["fpu.vcd"],
        timeout=math.ceil(scaled(3)),
    )

    assert "timed out" in out.output
    assert out.types() == {"fpu.vcd": "fifo"}
    _no_pipe_left(out.dirs.run, "fpu.vcd")


def test_failed_converter_start_leaves_no_pipe_and_no_descriptor(tmp_path, monkeypatch):
    """A failure after the pipe exists removes it and closes what was opened."""
    real_open, opened = os.open, []

    def open_once(path: str, flags: int, *args: int) -> int:
        if opened:
            raise OSError("too many open files")
        opened.append(real_open(path, flags, *args))
        return opened[0]

    monkeypatch.setattr(os, "open", open_once)
    fifo = tmp_path / "fpu.vcd"
    with pytest.raises(OSError, match="too many open files"):
        waveform_store.start_streaming_conversion(
            fifo, tmp_path / "t.fst", stderr_path=tmp_path / "t.stderr", replace_existing=False
        )

    assert not fifo.exists()
    with pytest.raises(OSError, match="Bad file descriptor"):
        os.fstat(opened[0])


def test_existing_user_file_is_kept_and_falls_back(tmp_path, monkeypatch):
    out = _run(
        "verilator",
        tmp_path,
        monkeypatch,
        "record:a.vcd,b.vcd;write:b.vcd",
        ["a.vcd", "b.vcd"],
        precreate={"a.vcd": "user data\n"},
    )

    assert out.types() == {"a.vcd": "file", "b.vcd": "fifo"}
    assert (out.dirs.run / "a.vcd").read_text(encoding="utf-8") == "user data\n"
    assert "TRACE_OK" in out.output
    assert any("a.vcd" in a["detail"] for a in out.attempts("declared_stream"))


def test_foreign_fifo_is_kept(tmp_path, monkeypatch):
    """A pre-existing foreign FIFO is never removed or replaced."""
    run = tmp_path / "run"
    run.mkdir()
    foreign = run / "a.vcd"
    os.mkfifo(foreign)
    status = foreign.lstat()

    out = _run(
        "verilator", tmp_path, monkeypatch, "record:a.vcd,b.vcd;write:b.vcd", ["a.vcd", "b.vcd"]
    )

    assert foreign.lstat().st_ino == status.st_ino
    assert foreign.lstat().st_mode == status.st_mode
    assert out.types()["b.vcd"] == "fifo"
    assert [a["status"] for a in out.attempts("declared_stream") if "a.vcd" in a["detail"]] == [
        "skipped"
    ]


@pytest.mark.parametrize("adapter", ["verilator", "icarus"])
def test_unowned_shared_directory_skips_fifo_streaming_and_converts_post_run(
    adapter, tmp_path, monkeypatch
):
    """With stream_declared_traces=False no FIFO is created; post-run conversion handles it."""
    out = _run(
        adapter,
        tmp_path,
        monkeypatch,
        "record:fpu.vcd;write:fpu.vcd",
        ["fpu.vcd"],
        stream_declared_traces=False,
    )

    assert out.types() == {"fpu.vcd": "missing"}
    assert out.attempts("declared_stream") == []
    assert f"TRACE_OK: {tmp_path / 'work' / 'trace.fst'}" in out.output


def test_streamed_store_that_cannot_move_stays_the_trace(tmp_path):
    work = tmp_path / "work"
    store = work / "trace_streams" / "0-fpu.fst"
    store.parent.mkdir(parents=True)
    store.write_bytes(MINIMAL_FST_BYTES)
    session = TraceSession(work)
    # A directory in the way: the rename fails, as a cross-device or busy target would.
    session.work_bwave_path.mkdir()

    assert session.publish_bwave(store, move=True) is None
    assert store.is_file()


def test_streamed_store_moved_before_a_status_write_failure_stays_published(tmp_path, monkeypatch):
    work = tmp_path / "work"
    store = work / "trace_streams" / "0-fpu.fst"
    store.parent.mkdir(parents=True)
    store.write_bytes(MINIMAL_FST_BYTES)
    session = TraceSession(work)

    def failing_event(kind, detail=""):
        raise OSError("status write failed")

    monkeypatch.setattr(session, "record_event", failing_event)

    assert session.publish_bwave(store, move=True) == session.work_bwave_path
    assert session.work_bwave_path.is_file()
    assert not store.exists()
