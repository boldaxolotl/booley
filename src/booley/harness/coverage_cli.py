"""`booley coverage`: views of a coverage run's Coverage Record, and waiver conversion."""

from __future__ import annotations

import argparse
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
    from booley.config.coverage_waiver_inputs import CoverageWaiverConfig
    from booley.flows.sim.coverage_point_query import UncoveredPoints
    from booley.flows.sim.coverage_record import CoveragePoint, CoverageRecord
    from booley.flows.sim.coverage_waiver_conversion import DroppedEntry, WaiverConversion
    from booley.flows.sim.coverage_waivers import CoverageRepositoryRoots

_RECORD_HINT = "Pass sim/<N>/targets/<target>/coverage.json of a retained coverage run."


def add_subparser(sub: argparse._SubParsersAction, features: frozenset[str] = frozenset()) -> None:
    from booley.flows.sim.coverage_waiver_entries import WAIVER_ENTRIES_FLAG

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
    if feature_enabled(WAIVER_ENTRIES_FLAG, features):
        commands.add_parser(
            "convert-waivers",
            help="Convert approval-record waiver files to per-point entries",
            description=(
                "Rewrite each approval-record waiver file of the Project as per-point entries. "
                "Only approvals of an RTL file unchanged since approval are carried; every "
                "dropped approval is listed."
            ),
        )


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
    """Convert waiver files, or list the uncovered points of one record.

    The listing consults a Project only for ``--waiver-entries``, to read its RTL.
    """
    if args.coverage_command == "convert-waivers":
        return _convert_waivers()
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


def _waiver_project() -> tuple[CoverageWaiverConfig, CoverageRepositoryRoots] | None:
    """The Project's waiver configuration and repositories, or None when it names none."""
    import tomllib

    from booley.config.coverage_waiver_inputs import parse_coverage_waiver_config
    from booley.core.config_paths import resolve_toml
    from booley.flows.sim.coverage_waivers import CoverageRepositoryRoots
    from booley.runtime.booley_dir import resolve_checkout_booley_dir
    from booley.runtime.project_discovery import discover_project_root

    project_root = discover_project_root(resolve_booley_dir(cache_result=False))
    data = resolve_checkout_booley_dir(project_root)
    path = resolve_toml(data)
    document = tomllib.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    config = parse_coverage_waiver_config(document)
    return None if config is None else (config, CoverageRepositoryRoots(project_root, data))


def _convert_waivers() -> int:
    """Plan every conversion before the first write, then apply and report it."""
    from booley.flows.sim.coverage_waiver_conversion import (
        WaiverConversionError,
        plan_waiver_conversion,
    )

    try:
        project = _waiver_project()
        if project is None:
            print("No [coverage.waivers] table in booley.toml; nothing to convert.")
            return EXIT_SUCCESS
        config, roots = project
        conversion = plan_waiver_conversion(config, roots)
    except WaiverConversionError as exc:
        for problem in exc.problems:
            print(f"ERROR: {problem}", file=sys.stderr)
        return EXIT_ERROR
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return EXIT_ERROR
    return _apply_conversion(conversion, config.directory)


def _apply_conversion(conversion: WaiverConversion, directory: str) -> int:
    """Write file by file, listing each file's dropped approvals before changing it."""
    from booley.flows.sim.coverage_waiver_conversion import write_converted_file

    for converted in conversion.files:
        for entry in converted.dropped:
            print("\n".join(_dropped_entry(converted.path, entry)))
        try:
            write_converted_file(conversion.directory, converted)
        except OSError as exc:
            print(
                f"ERROR: cannot write {converted.path}: {exc}; "
                "files listed above were converted, rerun to convert the rest",
                file=sys.stderr,
            )
            return EXIT_ERROR
        if converted.content is None:
            print(f"deleted {converted.path}: no entry carried")
        else:
            counts = f"{converted.carried} carried, {len(converted.dropped)} dropped"
            print(f"converted {converted.path}: {counts}")
    if not conversion.files:
        print(f"No approval-record waiver files to convert in {directory}.")
    for proof in conversion.proof_files:
        print(f"proof file no longer used: {proof}")
    if conversion.files:
        print(_conversion_summary(conversion, directory))
    return EXIT_SUCCESS


def _dropped_entry(path: str, entry: DroppedEntry) -> list[str]:
    """One dropped approval, its values ready to paste into a new waiver entry."""
    from booley.flows.sim.coverage_waiver_entries import toml_string

    return [
        f"dropped {path} approval {entry.waiver_id}: {entry.why}",
        f"  point_id = {toml_string(entry.point_id)}",
        f"  target = {toml_string(entry.target)}",
        f"  reason = {toml_string(entry.reason)}",
        f"  justification = {toml_string(entry.justification)}",
    ]


def _conversion_summary(conversion: WaiverConversion, directory: str) -> str:
    rewritten = sum(item.content is not None for item in conversion.files)
    carried = sum(item.carried for item in conversion.files)
    dropped = sum(len(item.dropped) for item in conversion.files)
    entries = "entry" if carried == 1 else "entries"
    return (
        f"{_counted(rewritten, 'waiver file')} rewritten and "
        f"{len(conversion.files) - rewritten} deleted in {directory}: "
        f"{carried} {entries} carried, {dropped} dropped."
    )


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
