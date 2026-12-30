"""The blocks an ASIC Synthesis or FPGA run stores in ``report.json`` for its human views.

The report page, the result card and the Job notice read ``report_blocks`` instead of
decoding the ``implementation`` envelope. The builder runs only for a run that has Target
results: it reads the envelope ``build_implementation_aggregate`` has just built.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from booley.presentation.report_blocks import ReportBlocks, Rows, Section, Tone

_NONE = "—"
_MAX_HIGHLIGHTS = 4
_MAX_FAILURE_HIGHLIGHTS = 2
_GRADE_TONE: dict[str, Tone] = {"pass": "met", "warn": "warn", "fail": "fail", "error": "fail"}
_TONE_ORDER: dict[Tone, int] = {"fail": 0, "warn": 1, "met": 2, None: 3}
# One Flow's names: headline, section title, size column.
_FLOW_NAMES = {
    "synth": ("Synthesis", "ASIC Synthesis Targets", "Area"),
    "fpga": ("FPGA", "FPGA Targets", "Utilization"),
}
# A metric only one Flow measures is absent from the other's envelope.
_SIZE = (
    ("area_kge", "kGE"),
    ("area_um2", "µm²"),
    ("cell_count", "cells"),
    ("wire_count", "wires"),
    ("lut_count", "LUTs"),
    ("ff_count", "FFs"),
    ("bram_count", "BRAMs"),
    ("dsp_count", "DSPs"),
)
_TIMING = (
    ("wns_ns", "WNS", "ns"),
    ("whs_ns", "WHS", "ns"),
    ("reg2reg_slack_ns", "Register slack", "ns"),
    ("reg2reg_fmax_mhz", "Register Fmax", "MHz"),
    ("estimated_fmax_mhz", "Estimated Fmax", "MHz"),
)
_CLOCK_TIMING = (
    ("wns_ns", "WNS", "ns"),
    ("whs_ns", "WHS", "ns"),
    ("fmax_mhz", "Fmax", "MHz"),
    ("period_ns", "Period", "ns"),
    ("critical_path_ps", "Critical path", "ps"),
)
_HIGHLIGHTS = (
    ("area_kge", "Area"),
    ("lut_count", "LUTs"),
    ("ff_count", "FFs"),
    ("wns_ns", "WNS"),
    ("estimated_fmax_mhz", "Estimated Fmax"),
    ("reg2reg_fmax_mhz", "Register Fmax"),
    ("cell_count", "Cells"),
    ("area_um2", "Area µm²"),
    ("per_clock", "Clock"),
    ("bram_count", "BRAMs"),
    ("dsp_count", "DSPs"),
)
_Results = Sequence[tuple[str, Mapping[str, Any]]]
_Row = tuple[tuple[str, ...], Tone]


def _quantity(value: object, unit: str) -> str:
    return _NONE if value is None else f"{value} {unit}"


def _joined(parts: Sequence[str]) -> str:
    return " · ".join(parts) or _NONE


def _table(title: str, headers: Sequence[str], rows: Sequence[_Row]) -> list[Section]:
    """One section, gravest rows first, without the columns no row fills; none if empty."""
    if not rows:
        return []
    ordered = sorted(rows, key=lambda row: _TONE_ORDER[row[1]])
    kept = [i for i in range(len(headers)) if any(cells[i] != _NONE for cells, _ in ordered)]
    table = Rows(
        tuple(headers[i] for i in kept),
        tuple(tuple(cells[i] for i in kept) for cells, _ in ordered),
        tuple(tone for _, tone in ordered),
    )
    return [(title, [table])]


def _structure(conditions: Mapping[str, Any]) -> str:
    parts = ["critical"] if conditions.get("has_critical") else []
    for key, noun in (("latches", "latches"), ("comb_loops", "combinational loops")):
        if count := conditions.get(key):
            parts.append(f"{count} {noun} ({conditions[f'unexpected_{key}']} unwaived)")
    if count := conditions.get("multi_driven"):
        parts.append(f"{count} multi-driven")
    return _joined(parts)


def _target_row(target: str, report: Mapping[str, Any]) -> _Row:
    metrics, grade = report["metrics"], report["status"]["grade"]
    size = _joined([f"{metrics[k]} {unit}" for k, unit in _SIZE if metrics.get(k) is not None])
    return (target, size, _structure(report["conditions"]), grade), _GRADE_TONE[grade]


def _reasons(results: _Results) -> list[tuple[str, str, str]]:
    """Target, reason and kind of every reason, the gravest kind first."""
    kinds: dict[str, list[tuple[str, str, str]]] = {
        kind: [] for kind in ("infra error", "failure reason", "comparison error", "warning")
    }
    for target, report in results:
        status = report["status"]
        for kind, texts in (
            ("infra error", [status["infra_error"] or ""]),
            ("failure reason", status["failure_reasons"]),
            ("comparison error", (report["comparison"] or {}).get("basis_errors", [])),
            ("warning", status["warning_reasons"]),
        ):
            kinds[kind].extend((target, text, kind) for text in texts if text.strip())
    return [reason for reasons in kinds.values() for reason in reasons]


def _timing_cells(timing: Mapping[str, Any], fields: Sequence[tuple[str, str, str]]) -> list[str]:
    cells = {key: _quantity(timing.get(key), unit) for key, _, unit in fields}
    if "hold_slack" in timing:  # the tool reports none
        cells["whs_ns"] = timing["hold_slack"]
    return list(cells.values())


def _clock_row(target: str, clock: str, timing: Mapping[str, Any]) -> _Row:
    slacks = [timing[key] for key in ("wns_ns", "whs_ns") if timing[key] is not None]
    status, tone = _NONE, None
    if timing["period_ns"] is None and timing["fmax_mhz"] is not None:
        status = "unconstrained"
    elif slacks:
        status, tone = ("violated", "fail") if min(slacks) < 0 else ("met", "met")
    return (target, clock, *_timing_cells(timing, _CLOCK_TIMING), status), tone


def _sections(flow: str, results: _Results) -> tuple[Section, ...]:
    _, title, size = _FLOW_NAMES[flow]
    results = sorted(
        results, key=lambda item: _TONE_ORDER[_GRADE_TONE[item[1]["status"]["grade"]]]
    )
    timing = [((t, *_timing_cells(r["metrics"], _TIMING)), None) for t, r in results]
    clocks = [
        _clock_row(target, clock, row)
        for target, report in results
        for clock, row in report["metrics"]["per_clock"].items()
    ]
    return (
        *_table(
            title,
            ("Target", size, "Structural conditions", "Grade"),
            [_target_row(target, report) for target, report in results],
        ),
        *_table(
            "Failure and Warning Reasons",
            ("Target", "Reason", "Kind"),
            [
                (reason, "warn" if reason[2] == "warning" else "fail")
                for reason in _reasons(results)
            ],
        ),
        *_table(
            "Timing",
            ("Target", *(label for _, label, _ in _TIMING)),
            [row for row in timing if set(row[0][1:]) != {_NONE}],
        ),
        *_table(
            "Per-Clock Timing",
            ("Target", "Clock", *(label for _, label, _ in _CLOCK_TIMING), "Status"),
            clocks,
        ),
    )


def _measured(name: str, key: str, value: Any) -> tuple[str, str] | None:
    """The highlight label and value of one metric; for ``per_clock``, its first clock."""
    if key != "per_clock":
        return None if value is None else (name, str(value))
    for clock, timing in value.items():
        cells = _timing_cells(timing, _CLOCK_TIMING)
        facts = [
            f"{label}: {cell}"
            for (_, label, _), cell in zip(_CLOCK_TIMING, cells, strict=True)
            if cell != _NONE
        ]
        if facts:
            return f"{name} {clock}", _joined(facts)
    return None


def _highlights(results: _Results, grade: str) -> tuple[tuple[str, str, Tone], ...]:
    """Up to four: the first Target's value of each metric, then the gravest failures."""

    def label(target: str, name: str) -> str:
        return f"{target} · {name}" if len(results) > 1 else name

    reasons = _reasons(results)
    failed = [
        (label(target, kind.capitalize()), text)
        for target, text, kind in reasons
        if kind in ("infra error", "failure reason")
    ][:_MAX_FAILURE_HIGHLIGHTS] or [
        (target, report["status"]["grade"])
        for target, report in results
        if not report["status"]["passed"]
    ][:1]
    failures: list[tuple[str, str, Tone]] = [(name, text, "fail") for name, text in failed]
    shown: list[tuple[str, str, Tone]] = []
    for key, name in _HIGHLIGHTS:
        for target, report in results:
            if fact := _measured(name, key, report["metrics"].get(key)):
                shown.append((label(target, fact[0]), fact[1], None))
                break
    if grade == "warn":
        shown.extend((label(target, "Warning"), text, "warn") for target, text, _ in reasons[:1])
    return (*shown[: _MAX_HIGHLIGHTS - len(failures)], *failures)


def _headline(flow: str, results: _Results) -> str:
    grades = [report["status"]["grade"] for _, report in results]
    name = _FLOW_NAMES[flow][0]
    if len(grades) == 1:
        return f"{name}: 1 Target · grade {grades[0]}"
    passed = sum(_GRADE_TONE[grade] != "fail" for grade in grades)
    return f"{name}: {len(grades)} Targets · {passed}/{len(grades)} Targets passed"


def implementation_report_blocks(flow: str, envelope: Mapping[str, Any]) -> ReportBlocks:
    """The blocks of a run with Target results, from its ``implementation`` envelope alone."""
    results = list(envelope["results"].items())
    return ReportBlocks(
        _headline(flow, results), _highlights(results, envelope["grade"]), _sections(flow, results)
    )
