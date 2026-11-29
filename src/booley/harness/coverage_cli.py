"""`booley coverage`: read-only views of a finished coverage run's Coverage Record."""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, cast

from booley.config.feature_flags import feature_enabled
from booley.core.booley_dir import resolve_booley_dir
from booley.core.exit_codes import EXIT_ERROR, EXIT_SUCCESS
from booley.flows.sim.coverage_metrics import SCORED_METRICS

if TYPE_CHECKING:
    from booley.flows.sim.coverage_point_query import UncoveredPoints
    from booley.flows.sim.coverage_record import CoveragePoint, CoverageRecord

_RECORD_HINT = "Pass sim/<N>/targets/<target>/coverage.json of a retained coverage run."


def add_subparser(sub: argparse._SubParsersAction, features: frozenset[str] = frozenset()) -> None:
    parser = sub.add_parser(
        "coverage", help="List uncovered coverage points of a finished coverage run"
    )
    commands = parser.add_subparsers(dest="coverage_command", required=True, metavar="<command>")
    uncovered = commands.add_parser(
        "uncovered",
        help="List every uncovered scored point of one Coverage Record",
        description=(
            "List every point no Test Run hit, as `source:line  metric  detail  hierarchy`, "
            "sorted by source, line, and metric. Waived and unscored points are not listed."
        ),
    )
    uncovered.add_argument(
        "coverage_json",
        metavar="COVERAGE_JSON",
        type=Path,
        help="sim/<N>/targets/<target>/coverage.json of a retained coverage run",
    )
    uncovered.add_argument("--metric", choices=SCORED_METRICS, help="List only this metric")
    uncovered.add_argument(
        "--source", metavar="PATH", help="List only this Project-relative source (exact match)"
    )
    _add_waiver_entries_option(uncovered, features)


def _add_waiver_entries_option(
    uncovered: argparse.ArgumentParser, features: frozenset[str]
) -> None:
    from booley.flows.sim.coverage_waiver_entries import WAIVER_ENTRIES_FLAG

    uncovered.set_defaults(waiver_entries=False)
    if feature_enabled(WAIVER_ENTRIES_FLAG, features):
        uncovered.add_argument(
            "--waiver-entries",
            action="store_true",
            help="Print each point as a waiver entry with its source-line digest",
        )


def run(args: argparse.Namespace, project_root: Path) -> int:  # noqa: ARG001 — _EARLY_COMMANDS handlers take (args, project_root)
    """List the uncovered points of one record.

    Only ``--waiver-entries`` consults a Project, to read its RTL.
    """
    from booley.flows.sim.coverage_analysis_input import read_coverage_record
    from booley.flows.sim.coverage_point_query import uncovered_points

    # `..` is normalized lexically so a typed relative path works; the shared reader
    # still refuses every symlinked folder except the `.booley` entry.
    record = Path(os.path.normpath(Path.cwd() / args.coverage_json))
    try:
        coverage_record = read_coverage_record(record).coverage_record
    except (OSError, ValueError, RecursionError) as exc:
        reason = exc.__cause__ or exc
        print(
            f"ERROR: cannot read Coverage Record {args.coverage_json}: {reason}", file=sys.stderr
        )
        print(_RECORD_HINT, file=sys.stderr)
        return EXIT_ERROR
    problem = _collection_problem(coverage_record)
    if problem is not None:
        print(
            f"WARNING: coverage collection is {problem}; the list may be incomplete "
            "and is not a coverage result",
            file=sys.stderr,
        )
    selection = uncovered_points(coverage_record.points, metric=args.metric, source=args.source)
    if args.waiver_entries:
        return _print_waiver_entries(coverage_record, selection)
    for point in selection.points:
        print(_line(point))
    print(_summary(selection))
    return EXIT_SUCCESS


def _print_waiver_entries(coverage_record: CoverageRecord, selection: UncoveredPoints) -> int:
    """Print the listing as the body of a waiver file; the listing text becomes comments."""
    from booley.runtime.project_discovery import ProjectRootDiscoveryError, discover_project_root

    # RTL comes from the Project whose Booley Directory turned this option on.
    try:
        project_root = discover_project_root(resolve_booley_dir(cache_result=False))
    except ProjectRootDiscoveryError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return EXIT_ERROR
    digests = _line_digests(coverage_record, selection.points, project_root)
    target = coverage_record.target.identity
    for point in selection.points:
        print("\n".join(_waiver_entry(point, target, digests[point.id])))
    print(f"# {_summary(selection)}")
    return EXIT_SUCCESS


def _line_digests(
    coverage_record: CoverageRecord, points: Sequence[CoveragePoint], project_root: Path
) -> dict[str, str | None]:
    """Each point's source-line digest, or None when its RTL file is not as collected."""
    from booley.flows.sim.coverage_json import content_digest
    from booley.flows.sim.coverage_waiver_entries import point_source_lines_sha256
    from booley.flows.sim.coverage_waiver_files import SecurePathError, SecureTree

    rtl = cast("tuple[Mapping[str, str], ...]", coverage_record.source_closure["rtl"])
    collected = {item["path"]: item["sha256"] for item in rtl}
    sources: dict[str, bytes | None] = {}
    digests: dict[str, str | None] = {}
    with SecureTree(project_root) as tree:
        for point in points:
            source = point.identity.source
            if source not in sources:
                try:
                    raw = tree.read_file(source)
                except SecurePathError:
                    raw = None
                current = raw is not None and content_digest(raw) == collected.get(source)
                sources[source] = raw if current else None
            data = sources[source]
            digests[point.id] = None if data is None else point_source_lines_sha256(point, data)
    return digests


def _waiver_entry(point: CoveragePoint, target: str, digest: str | None) -> list[str]:
    """One `[[waiver]]` table, ending with a blank line, for the person to complete."""
    if digest is None:
        source = point.identity.source
        lines_digest = f"# source_lines_sha256 unavailable: {source} changed since collection"
    else:
        lines_digest = f"source_lines_sha256 = {_toml_string(digest)}"
    return [
        f"# {_line(point)}",
        "[[waiver]]",
        f"point_id = {_toml_string(point.id)}",
        f"target = {_toml_string(target)}",
        'reason = "<excluded or unreachable>"',
        'justification = "<why this point need not be covered>"',
        lines_digest,
        "",
    ]


def _toml_string(value: str) -> str:
    # A JSON string is a TOML basic string.
    return json.dumps(value, ensure_ascii=False)


def _collection_problem(coverage_record: CoverageRecord) -> str | None:
    """Name why the record may lack points, or None when collection is complete and compatible."""
    status = str(coverage_record.collection["status"])
    if status != "complete":
        return status.upper()
    if coverage_record.collector.native_format["compatibility"] != "compatible":
        return "INCOMPATIBLE"
    return None


def _line(point: CoveragePoint) -> str:
    """One listing line: `source:line  metric  detail  hierarchy`."""
    from booley.flows.sim.coverage_point_query import coverage_point_detail, coverage_point_line

    identity = point.identity
    where = f"{identity.source}:{coverage_point_line(point)}"
    return f"{where}  {identity.metric}  {coverage_point_detail(point)}  {identity.hierarchy}"


def _summary(selection: UncoveredPoints) -> str:
    """The closing count line; waived points are mentioned only when some were left out."""
    text = _counted(len(selection.points), "uncovered point")
    if selection.waived_omitted:
        text += f"; {_counted(selection.waived_omitted, 'waived point')} not listed"
    return text


def _counted(count: int, noun: str) -> str:
    return f"{count} {noun}" if count == 1 else f"{count} {noun}s"
