"""``booley measure``: parse the command's options and route them.

This module reads the ``booley measure`` arguments; ``measure_command`` does the measuring.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from booley.core.booley_dir import BooleyPaths
from booley.harness.cli_interrupt import CancelledRun


def _measure_commit(args: argparse.Namespace, project_root: Path) -> int:
    """`booley measure [<sha>]`: measure one commit as a Standalone Job."""
    from booley.harness.measure_command import MeasureRequest, run_measure

    shown = [args.revision] if args.revision != "HEAD" else []
    if args.base is not None:
        shown += ["--base", args.base]
    if args.target is not None:
        shown += ["--target", args.target]
    shown += ["--all"] * args.all + ["--again"] * args.again + ["--json"] * args.json
    request = MeasureRequest(
        revision=args.revision,
        base=args.base,
        all_tables=args.all,
        again=args.again,
        as_json=args.json,
        argv=tuple(shown),
        target=args.target,
    )
    try:
        return run_measure(project_root, request)
    except KeyboardInterrupt:
        # The Job runner recorded the run as cancelled with exit 130.
        print("interrupted; measurement cancelled", file=sys.stderr)
        raise CancelledRun from None


def run_measure_cli(args: argparse.Namespace, project_root: Path) -> int:
    """`booley measure`: measure a commit, or with `--validate` read metrics.toml; run no Flow."""
    from booley.measurement.metrics_file import MetricsFileError, load_metrics_rules, table_header

    if not args.validate:
        return _measure_commit(args, project_root)
    if (
        args.revision != "HEAD"
        or args.base is not None
        or args.all
        or args.again
        or args.json
        or args.target is not None
    ):
        print(
            "ERROR: --validate checks the working tree's metrics.toml and takes no other option",
            file=sys.stderr,
        )
        return 2
    try:
        rules = load_metrics_rules(project_root)
    except MetricsFileError as exc:
        for error in exc.errors:
            print(error.render(), file=sys.stderr)
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    if not rules.path.exists():
        print(f"no metrics.toml in {rules.path.parent}: declares nothing")
    elif not rules.tables:
        print("metrics.toml is valid and declares no `[<target>.<flow>]` table")
    else:
        count = len(rules.tables)
        print(f"metrics.toml is valid: {count} table{'s' if count != 1 else ''}")
        for table in rules.tables:
            print(
                f"  {table_header(table.target, table.flow)} {len(table.bounds)} bounds, "
                f"{len(table.tracked)} tracked"
            )
        from booley.measurement.clock_prefixes import unreported_clock_warnings
        from booley.measurement.run_store import MeasurementStore

        store = MeasurementStore(BooleyPaths.for_checkout(project_root).common_dir)
        for warning in unreported_clock_warnings(rules.tables, store):
            print(f"warning: {warning}", file=sys.stderr)
    return 0
