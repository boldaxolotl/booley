#!/usr/bin/env python3
"""Summarize one Sandbox Image's Trivy JSON report and decide its verdict (#7052).

    python3 .github/scripts/image_scan_report.py --flavor NAME [--check] REPORT_JSON

stdout is the job summary: counts by severity, with no vulnerability ID or
package name, because a public repository's job summaries are public. ``--check``
only tests that the report is usable, with no summary and no verdict.

Exit 0: no High or Critical finding has a fix. Exit 1: one has, or the report
lists no package, so nothing was scanned. Exit 2: unreadable or malformed report.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[2] / "src"))

from booley.core.boundary import BoundaryError, require_dict, require_list, require_str_value

_SEVERITIES = ("CRITICAL", "HIGH", "MEDIUM", "LOW", "UNKNOWN")
_BLOCKING = ("CRITICAL", "HIGH")
_ERROR = "::error title=Sandbox Image scan::"


@dataclass(frozen=True)
class Scan:
    """What the report says about one image."""

    image: str
    has_packages: bool
    findings: list[tuple[str, bool]]
    """Each finding's severity and whether a fix is available."""


def _finding(value: object) -> tuple[str, bool]:
    finding = require_dict(value, field="vulnerability")
    severity = require_str_value(finding.get("Severity"), field="Severity")
    if severity not in _SEVERITIES:
        raise BoundaryError(f"unknown Severity {severity!r}")
    # "fixed" is the one status Trivy's own --ignore-unfixed keeps; `trivy convert`,
    # which writes the SARIF from this report, has no such filter.
    return severity, require_str_value(finding.get("Status"), field="Status") == "fixed"


def _load(path: Path) -> Scan:
    report = require_dict(json.loads(path.read_text(encoding="utf-8")), field="report")
    results = [
        require_dict(result, field="result")
        for result in require_list(report.get("Results"), field="Results")
    ]
    return Scan(
        require_str_value(report.get("ArtifactName"), field="ArtifactName"),
        bool(
            [
                require_dict(package, field="package")
                for result in results
                for package in require_list(result.get("Packages", []), field="Packages")
            ]
        ),
        [
            _finding(value)
            for result in results
            for value in require_list(result.get("Vulnerabilities", []), field="Vulnerabilities")
        ],
    )


def _summary(flavor: str, scan: Scan, blocking: int) -> str:
    lines = [
        f"### Sandbox Image scan: {flavor}",
        "",
        f"`{scan.image}`",
        "",
        "| Severity | Findings | With a fix |",
        "| --- | ---: | ---: |",
    ]
    for severity in _SEVERITIES:
        fixable = [fix for found, fix in scan.findings if found == severity]
        lines.append(f"| {severity} | {len(fixable)} | {sum(fixable)} |")
    verdict = "Failed" if blocking else "Passed"
    lines += ["", f"{verdict}: {blocking} High/Critical findings have a fix.", ""]
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--flavor", required=True)
    parser.add_argument("--check", action="store_true")
    parser.add_argument("report", type=Path)
    args = parser.parse_args(argv)
    try:
        scan = _load(args.report)
    # ValueError covers BoundaryError, invalid JSON and non-UTF-8 bytes.
    except (OSError, ValueError) as error:
        print(f"{_ERROR}{args.flavor}: unusable report: {error}", file=sys.stderr)
        return 2
    if not scan.has_packages:
        print(f"{_ERROR}{scan.image} scanned no packages", file=sys.stderr)
        return 1
    if args.check:
        return 0
    blocking = sum(fix for severity, fix in scan.findings if severity in _BLOCKING)
    print(_summary(args.flavor, scan, blocking))
    if blocking:
        print(
            f"{_ERROR}{args.flavor}: {blocking} High/Critical findings have a fix", file=sys.stderr
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
