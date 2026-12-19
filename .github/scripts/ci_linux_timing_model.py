#!/usr/bin/env python3
"""Rebuild the Linux shard timing model from shard timing artifacts.

Each run directory is what ``gh run download <id> --pattern 'shard-linux-3.11-*'
--dir <run-dir>`` writes: one ``shard-linux-3.11-<index>/test-timings.json`` per
shard. Refresh rules are in ``.github/ci/README.md``.
"""

from __future__ import annotations

import argparse
import json
import math
import statistics
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, cast

from ci_changes import DEFAULT_LINUX_SHARD_COUNT
from ci_test_shards import ShardError

GROUP = "linux-3.11"
DEFAULT_SECONDS = 1.0


def _duration(value: Any) -> float | None:
    """Return a finite non-negative duration, or None for any other value."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    try:
        return float(value) if math.isfinite(value) and value >= 0 else None
    except OverflowError:
        return None


def _read_shard(path: Path) -> dict[str, float]:
    """Return one shard's call times, refusing anything but a schema-1 timing file."""
    try:
        payload: Any = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise ShardError(f"{path}: cannot read timing file: {error}") from error
    if not isinstance(payload, dict) or cast("dict[str, Any]", payload).get("schema") != 1:
        raise ShardError(f"{path}: not a schema-1 timing file")
    raw = cast("dict[str, Any]", payload).get("tests")
    if not isinstance(raw, dict):
        raise ShardError(f"{path}: tests must be an object")
    tests: dict[str, float] = {}
    for nodeid, value in cast("dict[str, Any]", raw).items():
        duration = _duration(value)
        if not nodeid or duration is None:
            raise ShardError(f"{path}: invalid test time for {nodeid!r}")
        tests[nodeid] = duration
    return tests


def read_run(run_dir: Path, shard_count: int) -> dict[str, float]:
    """Return the call times of every shard of one downloaded ``Tests`` run."""
    tests: dict[str, float] = {}
    for index in range(shard_count):
        tests.update(_read_shard(run_dir / f"shard-{GROUP}-{index}" / "test-timings.json"))
    return tests


def build_model(runs: Sequence[Mapping[str, float]]) -> dict[str, object]:
    """Weigh each test at its median call time, keeping those above the default."""
    samples: dict[str, list[float]] = {}
    for run in runs:
        for nodeid, duration in run.items():
            samples.setdefault(nodeid, []).append(duration)
    medians = {nodeid: round(statistics.median(times), 3) for nodeid, times in samples.items()}
    tests = {nodeid: weight for nodeid, weight in medians.items() if weight > DEFAULT_SECONDS}
    return {"default_seconds": DEFAULT_SECONDS, "schema": 1, "tests": tests}


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Rebuild the Linux shard timing model.")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--shard-count", type=int, default=DEFAULT_LINUX_SHARD_COUNT)
    parser.add_argument("runs", type=Path, nargs="+", help="one downloaded directory per run")
    args = parser.parse_args(argv)
    if args.shard_count < 1:
        parser.error("--shard-count must be positive")
    try:
        runs = [read_run(run_dir, args.shard_count) for run_dir in args.runs]
    except ShardError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    model = build_model(runs)
    args.output.write_bytes((json.dumps(model, indent=2, sort_keys=True) + "\n").encode())
    count = len(cast("dict[str, float]", model["tests"]))
    print(f"wrote {count} entries from {len(runs)} runs")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
