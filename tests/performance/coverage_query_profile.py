"""Reproduce Coverage evidence query time and traced-memory characterization."""

from __future__ import annotations

import argparse
import json
import os
import platform
import resource
import subprocess
import sys
import tempfile
import time
import tracemalloc
from pathlib import Path

from booley.flows.sim.coverage_evidence import CoverageEvidenceSession
from booley.flows.sim.coverage_record_store import publish_coverage_record
from booley.flows.sim.coverage_sqlite import open_coverage_sqlite_query
from tests.flows.sim.coverage_scale_fixture import scale_coverage_record

WORKER_TIMEOUT_SECONDS = 300
SAMPLE_TIMEOUT_SECONDS = WORKER_TIMEOUT_SECONDS + 60
RSS_SAMPLE_INTERVAL_SECONDS = 0.01


def _measure(call):
    tracemalloc.start()
    started = time.perf_counter()
    result = call()
    elapsed = time.perf_counter() - started
    peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    return result, elapsed, peak


def _worker(coverage_record_path: Path, point_count: int) -> dict[str, object]:
    query, open_seconds, open_peak = _measure(
        lambda: open_coverage_sqlite_query(coverage_record_path)
    )
    try:
        session, session_seconds, session_peak = _measure(
            lambda: CoverageEvidenceSession(query, None)
        )
        point_id = query.points(offset=point_count // 2, limit=1).items[0].point.id
        _, exact_seconds, exact_peak = _measure(
            lambda: session.query({"view": "points", "point_ids": [point_id], "limit": 1})
        )
        request: dict[str, object] = {
            "view": "points",
            "metric": "line",
            "disposition": "eligible",
            "limit": 50,
        }
        pages = []
        for _ in range(10):
            page, elapsed, peak = _measure(lambda request=request: session.query(request))
            pages.append({"seconds": elapsed, "traced_peak_bytes": peak})
            cursor = page["next_cursor"]
            if cursor is None:
                break
            request = {**request, "cursor": cursor}
        summary = query.metadata.summary
        assert summary is not None and summary.point_store is not None
        return {
            "coverage_record_id": query.metadata.coverage_record_id,
            "points": point_count,
            "python": platform.python_version(),
            "platform": platform.platform(),
            "point_store_bytes": summary.point_store.bytes,
            "open_seconds": open_seconds,
            "open_traced_peak_bytes": open_peak,
            "session_seconds": session_seconds,
            "session_traced_peak_bytes": session_peak,
            "exact_seconds": exact_seconds,
            "exact_traced_peak_bytes": exact_peak,
            "filtered_pages": pages,
            "evidence_process_max_rss_kib": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
        }
    finally:
        query.close()


def _resident_kib(process_id: int) -> int:
    try:
        status = Path(f"/proc/{process_id}/status").read_text(encoding="utf-8")
    except (FileNotFoundError, ProcessLookupError):
        # The process exited before or during the read.
        return 0
    for line in status.splitlines():
        if line.startswith("VmRSS:"):
            return int(line.split()[1])
    return 0


def _sample(coverage_record_path: Path, point_count: int) -> dict[str, object]:
    analyzer, analyzer_open_seconds, analyzer_open_peak = _measure(
        lambda: open_coverage_sqlite_query(coverage_record_path)
    )
    try:
        return _run_sample_worker(
            analyzer.metadata.coverage_record_id,
            coverage_record_path,
            point_count,
            analyzer_open_seconds,
            analyzer_open_peak,
        )
    finally:
        analyzer.close()


def _run_sample_worker(
    coverage_record_id: str,
    coverage_record_path: Path,
    point_count: int,
    analyzer_open_seconds: float,
    analyzer_open_peak: int,
) -> dict[str, object]:
    command = [
        sys.executable,
        "-m",
        "tests.performance.coverage_query_profile",
        "--worker",
        "--points",
        str(point_count),
        "--record",
        str(coverage_record_path),
    ]
    process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    deadline = time.monotonic() + WORKER_TIMEOUT_SECONDS
    analyzer_peak_rss = evidence_peak_rss = process_tree_peak_rss = 0
    while process.poll() is None:
        analyzer_rss = _resident_kib(os.getpid())
        evidence_rss = _resident_kib(process.pid)
        analyzer_peak_rss = max(analyzer_peak_rss, analyzer_rss)
        evidence_peak_rss = max(evidence_peak_rss, evidence_rss)
        process_tree_peak_rss = max(process_tree_peak_rss, analyzer_rss + evidence_rss)
        if time.monotonic() >= deadline:
            process.kill()
            stdout, stderr = process.communicate()
            raise subprocess.TimeoutExpired(
                command, WORKER_TIMEOUT_SECONDS, output=stdout, stderr=stderr
            )
        time.sleep(RSS_SAMPLE_INTERVAL_SECONDS)
    # Kept on Popen: standalone script outside pytest, cannot import the test helper.
    stdout, stderr = process.communicate(timeout=5)
    if process.returncode:
        raise subprocess.CalledProcessError(process.returncode, command, stdout, stderr)
    evidence = json.loads(stdout)
    evidence_peak_rss = max(evidence_peak_rss, int(evidence["evidence_process_max_rss_kib"]))
    analyzer_peak_rss = max(analyzer_peak_rss, resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
    assert coverage_record_id == evidence["coverage_record_id"]
    return {
        **evidence,
        "analyzer_open_seconds": analyzer_open_seconds,
        "analyzer_open_traced_peak_bytes": analyzer_open_peak,
        "analyzer_process_max_rss_kib": analyzer_peak_rss,
        "evidence_process_max_rss_kib": evidence_peak_rss,
        "process_tree_peak_rss_kib": process_tree_peak_rss,
    }


def _controller(point_count: int, samples: int) -> None:
    command = [sys.executable, "-m", "tests.performance.coverage_query_profile"]
    with tempfile.TemporaryDirectory(prefix="booley-coverage-profile-") as raw_directory:
        coverage_record_path = publish_coverage_record(
            Path(raw_directory), scale_coverage_record(point_count)
        ).coverage_record
        for sample in range(samples):
            # Kept on subprocess.run: standalone script outside pytest, cannot import the test helper.
            completed = subprocess.run(
                [
                    *command,
                    "--sample-process",
                    "--points",
                    str(point_count),
                    "--record",
                    str(coverage_record_path),
                ],
                check=False,
                capture_output=True,
                text=True,
                timeout=SAMPLE_TIMEOUT_SECONDS,
            )
            if completed.returncode:
                raise RuntimeError(f"characterization sample failed:\n{completed.stderr}")
            result = json.loads(completed.stdout)
            print(json.dumps({"sample": sample + 1, **result}, sort_keys=True), flush=True)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--points", type=int, required=True)
    parser.add_argument("--samples", type=int, default=3)
    parser.add_argument("--record", dest="coverage_record", type=Path)
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--sample-process", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.points <= 0 or args.samples <= 0:
        parser.error("points and samples must be positive")
    if args.worker:
        if args.coverage_record is None:
            parser.error("--record is required with --worker")
        print(json.dumps(_worker(args.coverage_record, args.points), sort_keys=True))
        return
    if args.sample_process:
        if args.coverage_record is None:
            parser.error("--record is required with --sample-process")
        print(json.dumps(_sample(args.coverage_record, args.points), sort_keys=True))
        return
    _controller(args.points, args.samples)


if __name__ == "__main__":
    main()
