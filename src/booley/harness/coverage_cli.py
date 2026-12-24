"""`booley coverage`: views of a coverage run's Coverage Record."""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, cast

from booley.core.booley_dir import BooleyPaths
from booley.core.exit_codes import EXIT_ERROR, EXIT_SUCCESS
from booley.flows.sim.coverage_metrics import SCORED_METRICS

if TYPE_CHECKING:
    from booley.flows.sim.coverage_point_query_contract import CoveragePointQuery
    from booley.flows.sim.coverage_record import CoveragePoint
    from booley.flows.sim.coverage_waiver_files import SecureTree

_RECORD_HINT = "Pass sim/<N>/targets/<target>/coverage.json of a retained coverage run."


def add_subparser(sub: argparse._SubParsersAction) -> None:
    parser = sub.add_parser("coverage", help="List uncovered coverage points")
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
    uncovered.add_argument(
        "--waiver-entries",
        action="store_true",
        help="Print each point as a waiver entry with its source-line digest",
    )


def run(args: argparse.Namespace, project_root: Path) -> int:  # noqa: ARG001 — _EARLY_COMMANDS handlers take (args, project_root)
    """List the uncovered points of one record.

    The listing consults a Project only for ``--waiver-entries``, to read its RTL.
    """
    from booley.flows.sim.coverage_analysis_input import open_coverage_point_query
    from booley.flows.sim.coverage_record_types import CoverageRecordStoreError

    # `..` is normalized lexically so a typed relative path works; the shared reader
    # refuses every symlinked folder.
    record = Path(os.path.normpath(Path.cwd() / args.coverage_json))
    try:
        query = open_coverage_point_query(record)
    except (OSError, ValueError, RecursionError) as exc:
        return _cannot_read(args.coverage_json, exc.__cause__ or exc)
    with query:
        problem = _collection_problem(query)
        if problem is not None:
            print(
                f"WARNING: coverage collection is {problem}; the list may be incomplete "
                "and is not a coverage result",
                file=sys.stderr,
            )
        try:
            return _list_points(query, args)
        except CoverageRecordStoreError as exc:
            # Page damage shows only when a query runs; the error already names the file.
            return _cannot_read(args.coverage_json, exc)


def _cannot_read(coverage_json: Path, reason: object) -> int:
    print(f"ERROR: cannot read Coverage Record {coverage_json}: {reason}", file=sys.stderr)
    print(_RECORD_HINT, file=sys.stderr)
    return EXIT_ERROR


def _list_points(query: CoveragePointQuery, args: argparse.Namespace) -> int:
    if args.waiver_entries:
        return _print_waiver_entries(query, metric=args.metric, source=args.source)
    waived_omitted = _waived_omitted_count(query, metric=args.metric, source=args.source)
    listed = 0
    for point in _iter_uncovered_points(query, metric=args.metric, source=args.source):
        print(_line(point))
        listed += 1
    print(_summary(listed, waived_omitted))
    return EXIT_SUCCESS


def _waived_omitted_count(
    query: CoveragePointQuery, *, metric: str | None, source: str | None
) -> int:
    """Count never-hit waived points matching the active filters without fetching point rows."""
    return query.points(
        metric=metric, source=source, covered=False, disposition="waived", offset=0, limit=0
    ).matched_points


def _iter_uncovered_points(
    query: CoveragePointQuery, *, metric: str | None, source: str | None
) -> Iterator[CoveragePoint]:
    """Stream uncovered eligible points in listing order across bounded pages."""
    from booley.flows.sim.coverage_point_query_contract import COVERAGE_POINT_QUERY_CONTRACT

    page_size = COVERAGE_POINT_QUERY_CONTRACT.max_point_limit
    max_pages = query.metadata.total_points + 1
    offset = 0
    for _ in range(max_pages):
        page = query.points(
            metric=metric,
            source=source,
            covered=False,
            disposition="eligible",
            order="listing",
            offset=offset,
            limit=page_size,
        )
        for item in page.items:
            yield item.point
        if not page.has_more:
            return
        if not page.items:
            break
        offset += len(page.items)
    raise RuntimeError("Coverage Point query pagination did not terminate within page bound")


def _print_waiver_entries(
    query: CoveragePointQuery, *, metric: str | None, source: str | None
) -> int:
    """Print the listing as the body of a waiver file; the listing text becomes comments."""
    from booley.flows.sim.coverage_waiver_entries import point_source_lines_sha256
    from booley.flows.sim.coverage_waiver_files import SecureTree
    from booley.runtime.project_discovery import ProjectRootDiscoveryError, discover_project_root

    # RTL comes from the current Project checkout.
    try:
        project_root = discover_project_root(BooleyPaths.from_ambient().checkout_dir)
    except ProjectRootDiscoveryError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return EXIT_ERROR
    waived_omitted = _waived_omitted_count(query, metric=metric, source=source)
    rtl = cast("tuple[Mapping[str, str], ...]", query.metadata.source_closure["rtl"])
    collected = {item["path"]: item["sha256"] for item in rtl}
    target = query.metadata.target.identity
    sources: dict[str, bytes | None] = {}
    listed = 0
    with SecureTree(project_root) as tree:
        for point in _iter_uncovered_points(query, metric=metric, source=source):
            data = _verified_source_bytes(tree, collected, sources, point.identity.source)
            digest = None if data is None else point_source_lines_sha256(point, data)
            print("\n".join(_waiver_entry(point, target, digest)))
            listed += 1
    print(f"# {_summary(listed, waived_omitted)}")
    return EXIT_SUCCESS


def _verified_source_bytes(
    tree: SecureTree, collected: Mapping[str, str], cache: dict[str, bytes | None], source: str
) -> bytes | None:
    """Verified RTL bytes for *source*, or None when missing or changed since collection."""
    if source not in cache:
        from booley.flows.sim.coverage_json import content_digest
        from booley.flows.sim.coverage_waiver_files import SecurePathError

        try:
            raw = tree.read_file(source)
        except SecurePathError:
            raw = None
        current = raw is not None and content_digest(raw) == collected.get(source)
        cache[source] = raw if current else None
    return cache[source]


def _waiver_entry(point: CoveragePoint, target: str, digest: str | None) -> list[str]:
    """One `[[waiver]]` table, ending with a blank line, for the person to complete."""
    from booley.flows.sim.coverage_waiver_entries import toml_string

    if digest is None:
        source = point.identity.source
        lines_digest = f"# source_lines_sha256 unavailable: {source} changed since collection"
    else:
        lines_digest = f"source_lines_sha256 = {toml_string(digest)}"
    return [
        f"# {_line(point)}",
        "[[waiver]]",
        f"point_id = {toml_string(point.id)}",
        f"target = {toml_string(target)}",
        'reason = "<excluded or unreachable>"',
        'justification = "<why this point need not be covered>"',
        lines_digest,
        "",
    ]


def _collection_problem(query: CoveragePointQuery) -> str | None:
    """Name why the record may lack points, or None when collection is complete and compatible."""
    metadata = query.metadata
    status = str(metadata.collection["status"])
    if status != "complete":
        return status.upper()
    if metadata.collector.native_format["compatibility"] != "compatible":
        return "INCOMPATIBLE"
    return None


def _line(point: CoveragePoint) -> str:
    """One listing line: `source:line  metric  detail  hierarchy`."""
    from booley.flows.sim.coverage_point_query_contract import (
        coverage_point_detail,
        coverage_point_line,
    )

    identity = point.identity
    where = f"{identity.source}:{coverage_point_line(point)}"
    return f"{where}  {identity.metric}  {coverage_point_detail(point)}  {identity.hierarchy}"


def _summary(uncovered: int, waived_omitted: int) -> str:
    """The closing count line; waived points are mentioned only when some were left out."""
    text = _counted(uncovered, "uncovered point")
    if waived_omitted:
        text += f"; {_counted(waived_omitted, 'waived point')} not listed"
    return text


def _counted(count: int, noun: str) -> str:
    return f"{count} {noun}" if count == 1 else f"{count} {noun}s"
