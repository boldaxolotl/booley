#!/usr/bin/env python3
"""Summarize one lockfile's cargo-deny advisories run (#7055).

    python3 .github/scripts/cargo_deny_report.py --lockfile PATH REPORT

``REPORT`` holds the records of ``cargo-deny --format json check advisories``.
stdout is the job summary: counts by kind, with no advisory ID or crate name,
because a public repository's job summaries are public. Ignored advisories are
not counted.

Exit 0: no finding. Exit 1: a finding, or the check did not finish (no summary
record, or the registry index for the yanked check failed to load). Exit 2:
unreadable or malformed report.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[2] / "src"))

from booley.core.boundary import require_dict, require_str_value

_ERROR = "::error title=Rust advisories::"
# cargo-deny only warns when it cannot ask the index which crates are yanked.
_INDEX_FAILURES = frozenset({"index-failure", "index-cache-load-failure"})


@dataclass
class Run:
    """What the records say about one check."""

    finished: bool = False
    index_failed: bool = False
    findings: Counter[str] = field(default_factory=Counter[str])
    """Error diagnostics by cargo-deny code."""
    errors: int = 0
    """The tool's own error logs, counted only: their text can name a crate."""


def _load(path: Path) -> Run:
    run = Run()
    for line in path.read_text(encoding="utf-8").splitlines():
        record = require_dict(json.loads(line), field="record")
        kind = require_str_value(record.get("type"), field="type")
        fields = require_dict(record.get("fields"), field="fields")
        if kind == "summary":
            run.finished = True
        elif kind == "log" and fields.get("level") == "ERROR":
            run.errors += 1
        elif kind == "diagnostic":
            code = require_str_value(fields.get("code"), field="code")
            run.index_failed |= code in _INDEX_FAILURES
            if fields.get("severity") == "error":
                run.findings[code] += 1
    return run


def _summary(lockfile: str, run: Run) -> str:
    lines = [f"### Rust advisories: `{lockfile}`", ""]
    if not run.finished or run.index_failed:
        lines.append("cargo-deny did not finish the check; see the job log.")
    elif not run.findings:
        lines.append("No findings.")
    else:
        lines += [f"{run.findings.total()} findings.", "", "| Kind | Count |", "| --- | ---: |"]
        lines += [f"| {code} | {count} |" for code, count in sorted(run.findings.items())]
    return "\n".join([*lines, ""])


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--lockfile", required=True)
    parser.add_argument("report", type=Path)
    args = parser.parse_args(argv)
    try:
        run = _load(args.report)
    # ValueError covers BoundaryError, invalid JSON and non-UTF-8 bytes. The
    # error is not printed: it could quote a record.
    except (OSError, ValueError):
        print(f"{_ERROR}{args.lockfile}: unusable report", file=sys.stderr)
        return 2
    print(_summary(args.lockfile, run))
    if not run.finished or run.index_failed:
        reasons = sorted(run.findings)
        if run.errors:
            reasons.append(f"cargo-deny logged {run.errors} errors")
        if run.index_failed:
            reasons.append("the registry index failed to load")
        for reason in reasons or ["no summary record"]:
            print(f"{_ERROR}{args.lockfile}: {reason}", file=sys.stderr)
        return 1
    return 1 if run.findings else 0


if __name__ == "__main__":
    sys.exit(main())
