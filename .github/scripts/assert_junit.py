#!/usr/bin/env python3
"""Summarize pytest JUnit evidence and enforce required-suite execution."""

from __future__ import annotations

import argparse
import shutil
from dataclasses import dataclass
from pathlib import Path
from xml.etree import ElementTree

from ci_pytest_rerun import HIT_TAGS


@dataclass(frozen=True)
class Counts:
    tests: int
    failures: int
    errors: int
    skipped: int


def read_counts(path: Path) -> Counts:
    """Read aggregate counts from a pytest JUnit XML document."""
    root = ElementTree.parse(path).getroot()
    suites = [root] if root.tag == "testsuite" else root.findall("testsuite")
    if not suites:
        raise ValueError(f"{path} contains no testsuite")
    return Counts(
        tests=sum(int(suite.attrib.get("tests", 0)) for suite in suites),
        failures=sum(int(suite.attrib.get("failures", 0)) for suite in suites),
        errors=sum(int(suite.attrib.get("errors", 0)) for suite in suites),
        skipped=sum(int(suite.attrib.get("skipped", 0)) for suite in suites),
    )


def copy_if_flaky(junit: Path, directory: Path) -> None:
    """Copy a report that records a flake-ledger hit to *directory*/junit.xml."""
    cases = ElementTree.parse(junit).iter("testcase")
    if any(child.tag in HIT_TAGS for case in cases for child in case):
        directory.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(junit, directory / "junit.xml")


def summary_line(label: str, counts: Counts) -> str:
    """Render one stable Markdown summary row."""
    return (
        f"- {label}: {counts.tests} collected, {counts.skipped} skipped, "
        f"{counts.failures} failed, {counts.errors} errors\n"
    )


def validate(counts: Counts, *, min_tests: int, max_skips: int | None) -> None:
    """Fail when a required suite silently collected too little or skipped too much."""
    if counts.tests < min_tests:
        raise ValueError(f"expected at least {min_tests} tests, collected {counts.tests}")
    if max_skips is not None and counts.skipped > max_skips:
        raise ValueError(f"expected at most {max_skips} skips, observed {counts.skipped}")


def _read_reports(paths: list[Path]) -> Counts:
    """Sum the counts of every report; a sharded suite is one leg across several files."""
    total = Counts(tests=0, failures=0, errors=0, skipped=0)
    for path in paths:
        try:
            counts = read_counts(path)
        except FileNotFoundError:
            raise SystemExit(
                f"no JUnit file at {path}: pytest didn't run or didn't finish; "
                "see the earlier failed step"
            ) from None
        except ElementTree.ParseError as exc:
            raise SystemExit(f"malformed JUnit file at {path}: {exc}") from None
        total = Counts(
            tests=total.tests + counts.tests,
            failures=total.failures + counts.failures,
            errors=total.errors + counts.errors,
            skipped=total.skipped + counts.skipped,
        )
    return total


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("junit", type=Path, nargs="+")
    parser.add_argument("--label", default="pytest")
    parser.add_argument("--min-tests", type=int, default=1)
    parser.add_argument("--max-skips", type=int)
    parser.add_argument("--summary", type=Path)
    parser.add_argument("--flaky-copy", type=Path, metavar="DIR")
    args = parser.parse_args()
    if args.flaky_copy is not None and len(args.junit) != 1:
        parser.error("--flaky-copy takes exactly one JUnit file")

    counts = _read_reports(args.junit)
    # Before validate, so a report that fails a floor still publishes its marker.
    if args.flaky_copy is not None:
        copy_if_flaky(args.junit[0], args.flaky_copy)
    line = summary_line(args.label, counts)
    print(line, end="")
    if args.summary is not None:
        with args.summary.open("a", encoding="utf-8") as stream:
            stream.write(line)
    validate(counts, min_tests=args.min_tests, max_skips=args.max_skips)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
