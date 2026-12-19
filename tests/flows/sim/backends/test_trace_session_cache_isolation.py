"""Trace-cache isolation — one bucket per sim directory.

Field failure (benchmark batches 1-2): a run invoked
``bwave register <ticket>/sim-trace/.../sim`` and got a waveform belonging to
a completely different design — signals from an unrelated serial-comm
testbench answered questions about an AXI bridge. Root cause: the tmpdir
cache bucket was keyed on ``work_dir.name``, and every ticket's sim output
directory is called ``sim``, so all of them shared ``/tmp/bwave/sim`` inside
one container. ``find()`` checks that cache before the work dir, so whichever
ticket wrote there last answered for everyone, silently.
"""

from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import patch

import pytest
from tests.conftest import MINIMAL_FST_BYTES

from booley.flows.sim.trace_session import TraceSession


@pytest.fixture
def cache_root(tmp_path: Path) -> Path:
    return tmp_path / "bwave"


def _cache_patch(cache_root: Path):
    """Redirect the real ``waveform_cache_dir`` bucket root into *cache_root*."""
    return patch("booley.bwave.waveform_store.tempfile.gettempdir", return_value=str(cache_root))


def test_same_named_work_dirs_get_distinct_cache_buckets(tmp_path, cache_root):
    a = tmp_path / "ticket_a" / "sim"
    b = tmp_path / "ticket_b" / "sim"
    a.mkdir(parents=True)
    b.mkdir(parents=True)

    with _cache_patch(cache_root):
        bucket_a = TraceSession(a).cache_dir
        bucket_b = TraceSession(b).cache_dir

    assert bucket_a != bucket_b, "same-named sim dirs must not share a cache bucket"
    assert bucket_a.name.startswith("sim-"), "readable prefix is kept"
    assert bucket_b.name.startswith("sim-")


def test_other_tickets_trace_is_not_served(tmp_path, cache_root):
    """The exact cross-design bind: B's cached trace must not answer for A."""
    a = tmp_path / "ticket_a" / "sim"
    b = tmp_path / "ticket_b" / "sim"
    a.mkdir(parents=True)
    b.mkdir(parents=True)

    with _cache_patch(cache_root):
        # Ticket B ran first and left a store in its cache bucket.
        (TraceSession(b).cache_dir / "trace.fst").write_bytes(MINIMAL_FST_BYTES)
        # Ticket A has produced nothing at all.
        assert TraceSession(a).find() is None


def test_start_fifo_streams_into_the_session_store_path(tmp_path, cache_root):
    """TraceSession.start_fifo hands the streamer its own ``bwave_path``."""
    work = tmp_path / "sim"
    work.mkdir()
    seen: list[Path] = []

    def _fake_start(_fifo_path, store_path, **_kwargs):
        seen.append(store_path)
        return object()

    with (
        _cache_patch(cache_root),
        patch(
            "booley.flows.sim.trace_session.start_streaming_conversion", side_effect=_fake_start
        ),
    ):
        session = TraceSession(work)
        session.start_fifo()
        assert seen == [session.bwave_path]


@pytest.mark.parametrize(
    ("cached_mtime", "published_mtime"),
    [
        # A re-sim publishes beside the artifacts; the old cached store loses.
        (1_000_000, 2_000_000),
        # copy2 preserves mtime; on that tie reports name the host-visible published file.
        (2_000_000, 2_000_000),
        # Mount timestamp truncation can leave the published copy slightly older than /tmp.
        (2_000_000.5, 2_000_000.0),
    ],
    ids=["fresher-published", "equal-mtime", "truncated-published-mtime"],
)
def test_published_store_beats_cache(tmp_path, cache_root, cached_mtime, published_mtime):
    work = tmp_path / "sim"
    work.mkdir()

    with _cache_patch(cache_root):
        session = TraceSession(work)
        cached = session.cache_dir / "trace.fst"
        cached.write_bytes(MINIMAL_FST_BYTES)
        os.utime(cached, (cached_mtime, cached_mtime))

        published = work / "trace.fst"
        published.write_bytes(MINIMAL_FST_BYTES)
        os.utime(published, (published_mtime, published_mtime))

        assert session.find() == published


def test_publish_bwave_overwrites_existing_dest_regardless_of_mtime(tmp_path, cache_root):
    work = tmp_path / "sim"
    work.mkdir()
    fresh_bytes = MINIMAL_FST_BYTES[:-1] + b"\x01"

    with _cache_patch(cache_root):
        session = TraceSession(work)
        session.work_bwave_path.write_bytes(MINIMAL_FST_BYTES)
        os.utime(session.work_bwave_path, (2_000_000, 2_000_000))
        session.bwave_path.write_bytes(fresh_bytes)
        os.utime(session.bwave_path, (1_000_000, 1_000_000))

        published = session.publish_bwave(session.bwave_path)

    assert published == session.work_bwave_path
    assert session.work_bwave_path.read_bytes() == fresh_bytes


def test_reset_for_run_removes_every_candidate_from_an_earlier_attempt(tmp_path, cache_root):
    """A failed trace attempt must not earn TRACE_OK from surviving artifacts."""
    work = tmp_path / "sim"
    run_dir = tmp_path / "run"
    work.mkdir()
    run_dir.mkdir()

    with _cache_patch(cache_root):
        session = TraceSession(work)
        old_paths = (
            session.bwave_path,
            session.work_bwave_path,
            work / "trace.vcd",
            run_dir / "dump.vcd",
        )
        for path in old_paths:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(MINIMAL_FST_BYTES)

        session.reset_for_run((run_dir / "dump.vcd",))

        assert all(not path.exists() for path in old_paths)
        assert session.find() is None


def test_successful_postprocess_consumes_raw_vcd_outside_work_dir(tmp_path, cache_root):
    work = tmp_path / "runtime" / "sim"
    run_dir = tmp_path / "project"
    work.mkdir(parents=True)
    run_dir.mkdir()
    raw_vcd = run_dir / "dump.vcd"
    raw_vcd.write_text("$date\n$end\n", encoding="utf-8")

    def _build(_vcd_path: Path, bwave_path: Path, **_kwargs):
        from booley.bwave.waveform_store import ConversionResult, inspect_store

        bwave_path.write_bytes(MINIMAL_FST_BYTES)
        return ConversionResult(
            bwave_path, inspection=inspect_store(bwave_path, probe_reader=False)
        )

    with (
        _cache_patch(cache_root),
        patch("booley.flows.sim.trace_session.convert_vcd", side_effect=_build),
    ):
        session = TraceSession(work, trace_scope="tb")
        session.postprocess(raw_vcd)

        assert not raw_vcd.exists()
        assert not (work / "trace.vcd").exists()
        assert session.work_bwave_path.is_file()


def test_failed_postprocess_moves_raw_vcd_and_diagnostic_into_work_dir(tmp_path, cache_root):
    work = tmp_path / "runtime" / "sim"
    run_dir = tmp_path / "project"
    work.mkdir(parents=True)
    run_dir.mkdir()
    raw_vcd = run_dir / "dump.vcd"
    raw_vcd.write_text("$date\n$end\n", encoding="utf-8")
    beside_vcd = run_dir / "trace.fst.stderr"
    beside_vcd.write_text("mine\n", encoding="utf-8")

    def _fail(_vcd_path: Path, bwave_path: Path, **_kwargs):
        from booley.bwave.waveform_store import ConversionResult

        return ConversionResult(
            bwave_path, failure_kind="conversion_failed", detail="conversion failed"
        )

    with (
        _cache_patch(cache_root),
        patch("booley.flows.sim.trace_session.convert_vcd", side_effect=_fail),
    ):
        session = TraceSession(work, trace_scope="tb")
        session.postprocess(raw_vcd)

        assert not raw_vcd.exists()
        assert (work / "trace.vcd").is_file()
        assert beside_vcd.read_text(encoding="utf-8") == "mine\n"
        assert session.persisted_stderr_path.read_text(encoding="utf-8") == ("conversion failed\n")
