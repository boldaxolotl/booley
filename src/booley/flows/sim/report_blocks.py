"""The blocks a Simulation run stores in ``report.json``.

The report page, the result card and the Job notice read ``report_blocks`` instead of
decoding the coverage results, the Simulation Records or the Elaboration Check results.
The builder reads the detail the Flow has just built and trusts it.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from booley.presentation.report_blocks import Block, ReportBlocks, Rows, Section, Text, Tone

_MAX_CELL = 500
_MAX_HIGHLIGHTS = 4
_HIGHLIGHTED_FAILURES = 2
_STATES = ("simulation", "collection", "evaluation")
_LISTED_CYCLES = 5
_NONE = "—"
_GRADES = ("pass", "inconclusive", "fail", "error")  # mildest first
_TONE_ORDER: dict[Tone, int] = {"fail": 0, "warn": 1, "met": 2, None: 3}
_Row = tuple[tuple[str, ...], Tone]
_Highlight = tuple[str, str, Tone]  # label, value, tone


def _cell(value: object) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return text if len(text) <= _MAX_CELL else text[:_MAX_CELL] + "…"


def _table(headers: tuple[str, ...], rows: Sequence[_Row]) -> Rows:
    """The table with failing rows first, then warnings."""
    ordered = sorted(rows, key=lambda row: _TONE_ORDER[row[1]])
    return Rows(headers, tuple(row for row, _ in ordered), tuple(tone for _, tone in ordered))


def _failed(run: Mapping[str, Any]) -> bool:
    return (
        run["execution"] != "completed"
        or run["functional"] != "pass"
        or run["assertions"] == "dirty"
    )


@dataclass(frozen=True)
class _Counts:
    """Test Runs of one or more Targets; ``failed`` is a lower bound unless ``exact``."""

    failed: int
    total: int
    exact: bool = True

    @property
    def failed_text(self) -> str:
        return f"{'' if self.exact else '≥'}{self.failed}"

    @property
    def passed_text(self) -> str:
        return f"{'' if self.exact else '≤'}{self.total - self.failed}"


def _counts(record: Mapping[str, Any]) -> _Counts:
    """The one failure count of a record.

    A truncated preview hides Test Runs, and ``observation_counts`` counts each axis on
    its own. The worst axis bounds the failures from below; the sum of the axes, and the
    shown failures plus every hidden Test Run, bound them from above.
    """
    total = record["observation_total"]
    shown = sum(map(_failed, record["observations"]))
    if not record["observations_truncated"]:
        return _Counts(shown, total)
    counts = record["observation_counts"]
    axes = (
        total - counts["execution"].get("completed", 0),
        total - counts["functional"].get("pass", 0),
        counts["assertions"].get("dirty", 0),
    )
    failed = max(shown, *axes)
    most = min(sum(axes), shown + total - len(record["observations"]))
    return _Counts(failed, total, exact=failed == most)


def _record_tone(record: Mapping[str, Any], counts: _Counts) -> Tone:
    if record["grade"] != "pass" or counts.failed:
        return "fail"
    return "warn" if record.get("warnings") else "met"


def _target_section(records: Mapping[str, Any], counts: Mapping[str, _Counts]) -> Section:
    rows: list[_Row] = []
    notes: list[Block] = []
    for target, record in records.items():
        warnings = record.get("warnings", [])
        notes.extend(Text(f"{target}: {_cell(warning)}", "warn") for warning in warnings)
        count = counts[target]
        cells = (
            target,
            count.passed_text,
            count.failed_text,
            str(count.total),
            str(len(warnings)),
            record["grade"] + ("" if record["complete"] else " (incomplete)"),
        )
        rows.append((cells, _record_tone(record, count)))
    headers = ("Target", "Passed", "Failed", "Total", "Warnings", "Grade")
    return "Simulation Targets", [_table(headers, rows), *notes]


def _run_row(run: Mapping[str, Any], target: str) -> _Row:
    execution, functional = run["execution"], run["functional"]
    cells = (
        run["test"] or _NONE,
        *((target,) if target else ()),
        run["failure_class"] or _NONE,
        run["assertions"],
        _NONE if run["cycle_count"] is None else str(run["cycle_count"]),
        _cell(run["detail"]) if any(run["detail"].values()) else _NONE,
        functional if execution == "completed" else f"{functional} · {execution}",
    )
    return cells, "fail" if _failed(run) else "met"


def _runs_section(target: str, record: Mapping[str, Any], counts: _Counts, multi: bool) -> Section:
    """One Target's Test Runs; with several Targets each row names its own, for the card."""
    runs = record["observations"]
    headers: tuple[str, ...] = (
        "Test",
        *(("Target",) if multi else ()),
        "Failure",
        "Assertions",
        "Cycles",
        "Detail",
        "Functional",
    )
    blocks: list[Block] = [
        _table(headers, [_run_row(run, target if multi else "") for run in runs])
    ]
    if hidden := counts.total - len(runs):
        text = f"Showing {len(runs)} of {counts.total} Test Runs"
        failed = counts.failed - sum(map(_failed, runs))
        if failed:
            text += (
                f"; {'' if counts.exact else 'at least '}{failed} of the {hidden} others failed"
            )
        blocks.append(Text(f"{text}.", "fail" if failed else None))
    return f"Test Runs · {target}" if multi else "Test Runs", blocks


def _failures(records: Mapping[str, Any], ordered: Sequence[str]) -> list[_Highlight]:
    """The first failing Test Runs shown, worst Target first."""
    label = "Failed" if len(records) == 1 else "{} · Failed"
    found: list[_Highlight] = [
        (
            label.format(target),
            " · ".join(filter(None, (run["test"] or _NONE, run["failure_class"]))),
            "fail",
        )
        for target in ordered
        for run in records[target]["observations"]
        if _failed(run)
    ]
    return list(dict.fromkeys(found))[:_HIGHLIGHTED_FAILURES]


def _cycles(record: Mapping[str, Any]) -> list[_Highlight]:
    cycles = [str(c) for run in record["observations"] if (c := run["cycle_count"]) is not None]
    if not cycles:
        return []
    more = len(cycles) - _LISTED_CYCLES
    extra = f" (+{more} more)" if more > 0 else ""
    return [("Cycles", ", ".join(cycles[:_LISTED_CYCLES]) + extra, None)]


def _record_blocks(records: Mapping[str, Any]) -> ReportBlocks:
    counts = {target: _counts(record) for target, record in records.items()}
    tones: dict[str, Tone] = {
        target: _record_tone(record, counts[target]) for target, record in records.items()
    }
    ordered = sorted(records, key=lambda name: _TONE_ORDER[tones[name]])
    worst = ordered[0]
    all_runs = _Counts(
        sum(count.failed for count in counts.values()),
        sum(count.total for count in counts.values()),
        exact=all(count.exact for count in counts.values()),
    )
    passed = f"{all_runs.passed_text}/{all_runs.total}"
    grade = max((record["grade"] for record in records.values()), key=_GRADES.index)
    failures = _failures(records, ordered)
    if tones[worst] == "fail" and not failures:
        count = counts[worst]
        value = f"{count.passed_text}/{count.total} tests passed · grade {records[worst]['grade']}"
        failures.append((worst, value, "fail"))
    multi = len(records) > 1
    highlights: list[_Highlight] = [
        ("Tests", f"{passed} passed", "fail" if tones[worst] == "fail" else "met")
    ]
    if not multi:
        highlights.extend(_cycles(records[worst]))
    highlights.extend(failures)
    return ReportBlocks(
        f"{passed} tests passed · grade {grade}",
        tuple(highlights),
        (
            _target_section(records, counts),
            *(
                _runs_section(target, records[target], counts[target], multi)
                for target in ordered
                if records[target]["observations"]
            ),
        ),
    )


def _percent(value: float | None) -> str:
    return "n/a" if value is None else f"{Decimal(str(value)).normalize():f}%"


def _coverage_tone(result: Mapping[str, Any]) -> Tone:
    if (
        result["collection"] != "complete"
        or result["simulation"] == "fail"
        or result["evaluation"] in {"fail", "blocked"}
        or result.get("error")
        or any(metric["met"] is False for metric in result.get("coverage_metrics", {}).values())
    ):
        return "fail"
    return "met" if result["evaluation"] == "pass" else None


def _metric(name: str, target: str, entry: Mapping[str, Any]) -> tuple[_Row, _Highlight]:
    """One metric's table row and highlight; *target* is empty when the run has one Target."""
    percent, threshold = _percent(entry["percent"]), entry["threshold"]
    status, minimum, value = _NONE, _NONE, percent
    tone: Tone = None
    if threshold is not None:
        met, minimum = entry["met"], _percent(threshold)
        status, tone = ("met", "met") if met else ("unmet", "fail")
        value = f"{percent} (min {minimum}, {'met' if met else 'missed'})"
    cells = (name, *((target,) if target else ()), percent, minimum, status)
    label = f"{target} · Coverage {name}" if target else f"Coverage {name}"
    return (cells, tone), (label, value, tone)


def _met(targets: Mapping[str, Any]) -> str:
    met = sum(result["evaluation"] == "pass" for result in targets.values())
    return f"{met}/{len(targets)} Targets met"


def _coverage_sections(targets: Mapping[str, Any], metrics: Sequence[_Row]) -> list[Section]:
    rows: list[_Row] = [
        ((target, *(result[key] for key in _STATES)), _coverage_tone(result))
        for target, result in targets.items()
    ]
    errors = [
        Text(f"{target}: {_cell(error)}", "fail")
        for target, result in targets.items()
        if (error := result.get("error"))
    ]
    headers = ("Target", "Simulation", "Collection", "Evaluation")
    sections: list[Section] = [("Coverage", [_table(headers, rows), *errors])]
    if metrics:
        headers = (
            "Metric",
            *(("Target",) if len(targets) > 1 else ()),
            "Coverage",
            "Minimum",
            "Status",
        )
        sections.append(("Coverage Metrics", [_table(headers, metrics)]))
    return sections


def _coverage_highlights(
    targets: Mapping[str, Any], metrics: Sequence[_Highlight], simulation: Sequence[_Highlight]
) -> tuple[_Highlight, ...]:
    """Metrics and the test count, then the first failures: Test Runs, metrics, or a Target."""
    tones: dict[str, Tone] = {name: _coverage_tone(result) for name, result in targets.items()}
    failing: list[_Highlight] = [
        (target, " · ".join(f"{state} {targets[target][state]}" for state in _STATES), "fail")
        for target, tone in tones.items()
        if tone == "fail"
    ]
    # simulation[0] is the Tests highlight, which _record_blocks puts first
    failures = [item for item in (*simulation[1:], *metrics) if item[2] == "fail"] or failing[:1]
    failures = failures[:_HIGHLIGHTED_FAILURES]
    shown: list[_Highlight] = list(metrics)
    if not metrics:
        met = set(tones.values()) == {"met"}
        shown = [("Coverage", _met(targets), "fail" if failures else "met" if met else None)]
    kept = [item for item in (*shown, *simulation[:1]) if item not in failures]
    return (*kept[: _MAX_HIGHLIGHTS - len(failures)], *failures)


def _coverage_blocks(
    targets: Mapping[str, Any], records: Mapping[str, Any] | None
) -> ReportBlocks:
    """The coverage results, then the Simulation Records of the Targets that have one."""
    metrics = [
        _metric(name, target if len(targets) > 1 else "", entry)
        for target, result in targets.items()
        for name, entry in result.get("coverage_metrics", {}).items()
    ]
    simulation = _record_blocks(records) if records else None
    return ReportBlocks(
        f"Coverage: {_met(targets)}",
        _coverage_highlights(
            targets,
            [highlight for _, highlight in metrics],
            simulation.highlights if simulation else (),
        ),
        (
            *_coverage_sections(targets, [row for row, _ in metrics]),
            *(simulation.sections if simulation else ()),
        ),
    )


def _elaboration_blocks(targets: Sequence[Mapping[str, Any]]) -> ReportBlocks:
    rows: list[_Row] = [
        (
            (
                result["target"],
                result["eda_tool"] or _NONE,
                result["failure_class"] or _NONE,
                _cell(result["reason"]) or _NONE,
                "pass" if result["passed"] else "fail",
            ),
            "met" if result["passed"] else "fail",
        )
        for result in targets
    ]
    failed = [result for result in targets if not result["passed"]]
    passed = f"{len(targets) - len(failed)}/{len(targets)} Targets"
    highlights: list[_Highlight] = [("Elaborated", passed, "fail" if failed else "met")]
    highlights.extend(
        (
            result["target"],
            " · ".join(filter(None, ("fail", result["failure_class"], _cell(result["reason"])))),
            "fail",
        )
        for result in failed[:1]
    )
    headers = ("Target", "EDA tool", "Failure class", "Reason", "Status")
    section: Section = ("Elaboration Check", [_table(headers, rows)])
    return ReportBlocks(f"{passed} elaborated", tuple(highlights), (section,))


def simulation_report_blocks(detail: Mapping[str, Any]) -> ReportBlocks | None:
    """The blocks of a finished run; ``None`` when it has no results."""
    records = detail.get("records")
    targets = detail.get("targets")
    if targets and detail.get("coverage"):
        return _coverage_blocks(targets, records)
    if records:
        return _record_blocks(records)
    if targets:
        return _elaboration_blocks(targets)
    return None
