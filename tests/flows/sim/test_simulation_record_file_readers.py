"""Refusals and success paths of the shared record readers."""

from __future__ import annotations

import datetime
import os
import stat
from pathlib import Path

import pytest

from booley.core import timefmt
from booley.flows.sim import record_files
from booley.flows.sim.coverage_json import content_digest
from booley.flows.sim.record import bundle_store, pre_sim_evidence, store_records


class _DomainError(Exception):
    """Stands in for a caller's own domain error type."""


def test_read_bounded_refuses_a_file_over_the_limit(tmp_path: Path) -> None:
    path = tmp_path / "record.bin"
    path.write_bytes(b"abcd")

    with pytest.raises(_DomainError, match="size limit"):
        record_files.read_bounded(path, limit=3, error=_DomainError)


def test_read_bounded_refuses_a_file_that_grows_past_the_limit_while_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "record.bin"
    path.write_bytes(b"ab")
    real_read = os.read

    def read_extra(descriptor: int, count: int) -> bytes:
        return real_read(descriptor, count) or b"cd"

    monkeypatch.setattr(os, "read", read_extra)

    with pytest.raises(_DomainError, match="size limit"):
        record_files.read_bounded(path, limit=3, error=_DomainError)


@pytest.mark.parametrize("kind", ["missing", "fifo", "directory"])
def test_read_bounded_refuses_a_path_that_is_not_a_regular_file(tmp_path: Path, kind: str) -> None:
    path = tmp_path / "record.bin"
    if kind == "fifo":
        if not hasattr(os, "mkfifo"):
            pytest.skip("os.mkfifo is unavailable")
        # Without the refusal before the open, reading a FIFO blocks until the test times out.
        os.mkfifo(path)
    elif kind == "directory":
        path.mkdir()

    with pytest.raises(_DomainError, match="not a regular file"):
        record_files.read_bounded(path, limit=3, error=_DomainError)


def test_read_bounded_and_stream_digest_read_a_hard_linked_file(tmp_path: Path) -> None:
    path = tmp_path / "record.bin"
    path.write_bytes(b"abc")
    (tmp_path / "alias.bin").hardlink_to(path)

    assert record_files.read_bounded(path, limit=3, error=_DomainError) == b"abc"
    assert record_files.stream_digest(path) == (3, content_digest(b"abc"))


def test_canonical_json_refuses_a_value_that_is_not_json() -> None:
    with pytest.raises(ValueError, match="not JSON serializable"):
        record_files.canonical_json({"day": datetime.date(2026, 1, 1)})


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        (b"\xff", "not a JSON object"),
        (b'\xef\xbb\xbf{"a":1}\n', "not a JSON object"),
        (b"[]", "not a JSON object"),
        (b'{"b": 1}\n', "not canonical JSON"),
        (b'{"a":NaN}\n', "not canonical JSON"),
    ],
)
def test_parse_json_object_refuses_non_canonical_documents(raw: bytes, message: str) -> None:
    with pytest.raises(_DomainError, match=message):
        record_files.parse_json_object(raw, error=_DomainError, canonical=True)


def test_create_immutable_writes_bytes_mode_and_refuses_overwrite(tmp_path: Path) -> None:
    assert hasattr(record_files, "create_immutable")
    default_path = tmp_path / "default.json"
    record_files.create_immutable(default_path, b"first")
    assert default_path.read_bytes() == b"first"
    if os.name != "nt":
        assert stat.S_IMODE(default_path.stat().st_mode) == 0o600
    with pytest.raises(FileExistsError):
        record_files.create_immutable(default_path, b"second")
    assert default_path.read_bytes() == b"first"

    readonly_path = tmp_path / "readonly.bin"
    record_files.create_immutable(readonly_path, b"ro", mode=0o444)
    assert readonly_path.read_bytes() == b"ro"
    if os.name != "nt":
        assert stat.S_IMODE(readonly_path.stat().st_mode) == 0o444
    else:
        readonly_path.chmod(stat.S_IWRITE)

    assert bundle_store.create_immutable is record_files.create_immutable
    assert store_records.create_immutable is record_files.create_immutable
    assert not hasattr(store_records, "_create_immutable")
    assert store_records.utc_now_rfc3339 is timefmt.utc_now_rfc3339
    assert not hasattr(store_records, "_now")


def test_record_reference_streams_file_bytes_identical_to_in_memory(tmp_path: Path) -> None:
    assert hasattr(record_files, "record_reference")
    points = tmp_path / "coverage-record" / "points.sqlite3"
    points.parent.mkdir()
    raw = b"sqlite-bytes"
    points.write_bytes(raw)

    streamed = record_files.record_reference(
        points, tmp_path, None, "coverage_point_store", "attempt-1"
    )
    in_memory = record_files.record_reference(
        points, tmp_path, raw, "coverage_point_store", "attempt-1"
    )
    expected_digest = "sha256:6a70d98b55f71fa10b6d012fbd7aebc45daa182bf722e9b7f07f855dabf2703f"
    assert (
        streamed
        == in_memory
        == {
            "path": "coverage-record/points.sqlite3",
            "bytes": 12,
            "sha256": expected_digest,
            "kind": "coverage_point_store",
            "owner": "attempt-1",
        }
    )

    pre_sim_path = tmp_path / "pre-sim" / "0001.json"
    assert pre_sim_evidence.pre_sim_reference(pre_sim_path, raw, "attempt-1") == {
        "path": "pre-sim/0001.json",
        "bytes": 12,
        "sha256": expected_digest,
        "kind": "pre_sim_commands",
        "owner": "attempt-1",
    }
