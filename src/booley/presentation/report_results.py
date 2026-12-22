"""Pure, bounded human projections of Flow reports.

The web Dashboard's result cards and the MCP Job notice read the same presentation.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal

from booley.core.boundary import as_float, as_int
from booley.core.exit_codes import EXIT_CANCELLED, EXIT_ERROR, EXIT_FAILURE, EXIT_SUCCESS

_ITEM_LIMIT = 5
_ROW_LIMIT = 24
_METRIC_LIMIT = 4
_FAILURE_HIGHLIGHT_LIMIT = 2
_TEXT_LIMIT = 180
_FAILED_GRADES = frozenset({"inconclusive", "fail", "error"})
_BAD_FUNCTIONAL = frozenset({"fail", "inconclusive", "not_observed"})
_BAD_EXECUTION = frozenset(
    {
        "error",
        "timeout",
        "cancelled",
        "crash",
        "aborted",
        "setup_error",
        "blocked_by_build",
        "not_run",
    }
)
_BAD_ASSERTIONS = frozenset({"fail", "dirty"})
_JSON_MARKERS = ("{'", '{"', "[{'", '[{"', "json.dumps")
_JSON_DELIMITERS = frozenset({"{", "}", "[", "]", "},", "],"})
_Targets = list[tuple[str, Mapping[str, object]]]
# Headline for a Simulation report an older Booley wrote; matches the Flow's refusal in wording only.
_OLDER_SIMULATION_REPORT = "written by an older Booley; no longer supported"
# Endpoints whose reports are Flow reports; any other endpoint is an MCP tool.
_FLOW_ENDPOINTS = frozenset({"sim", "lint", "synth", "fpga", "mutation"})
_MEASURE_COUNT_KEYS = (
    "enforced",
    "unmet",
    "error",
    "enforced_error",
    "enforced_not_evaluated",
    "tracked_error",
    "tracked_not_evaluated",
)
_NO_LINT_MESSAGE = "error message not in report"
_METRICS: dict[str, str] = {
    "area_kge": "Area",
    "area_um2": "Area µm²",
    "cell_count": "Cells",
    "cells": "Cells",  # Legacy v0.4.0 synth report field.
    "wire_count": "Wires",
    "lut_count": "LUTs",
    "ff_count": "FFs",
    "bram_count": "BRAMs",
    "dsp_count": "DSPs",
    "wns_ns": "WNS",
    "whs_ns": "Hold slack",
    "reg2reg_slack_ns": "Register slack",
    "reg2reg_fmax_mhz": "Register Fmax",
    "estimated_fmax_mhz": "Estimated Fmax",
    "fmax_mhz": "Fmax",
    "critical_path_ps": "Critical path",
    "latches": "Latches",
    "unexpected_latches": "Unexpected latches",
    "comb_loops": "Combinational loops",
    "unexpected_comb_loops": "Unexpected combinational loops",
    "multi_driven": "Multiple drivers",
    "has_critical": "Critical",
    "warnings": "Warnings",
}
_CLOCK_METRICS: dict[str, str] = {**_METRICS, "period_ns": "Period"}


@dataclass(frozen=True)
class ResultLine:
    """A literal label/value pair with a UI-independent semantic style key."""

    label: str
    value: str
    semantic: str = ""


@dataclass(frozen=True)
class ReportPresentation:
    """The execution result, alone, with the report's headline, and bounded facts."""

    flow_result: ResultLine
    flow_word: ResultLine
    headline: str = ""
    args: tuple[ResultLine, ...] = ()
    result_rows: tuple[ResultLine, ...] = ()
    metrics: tuple[ResultLine, ...] = ()


def _mapping(value: object) -> Mapping[str, object]:
    return value if isinstance(value, Mapping) else {}


def _sequence(value: object) -> Sequence[object]:
    return value if isinstance(value, (list, tuple)) else ()


def literal(value: object, *, limit: int = _TEXT_LIMIT) -> str:
    """Accept only finite scalar values; terminal controls never reach the UI."""
    if isinstance(value, str):
        if any(
            (ord(char) < 32 and char not in "\n\r\t") or 127 <= ord(char) < 160 for char in value
        ):
            return ""
        value = value.replace("\r\n", " ").replace("\n", " ").replace("\r", " ").replace("\t", " ")
        return value[:limit] + ("…" if len(value) > limit else "")
    if isinstance(value, bool):
        return "yes" if value else "no"
    if as_float(value) is not None:
        return str(value)
    return ""


def _value(value: object) -> str:
    return literal(value) or "unavailable"


def _row(label: str, value: object, semantic: str = "") -> ResultLine:
    return ResultLine(label, _value(value), semantic)


def _targets(value: object) -> _Targets:
    if isinstance(value, Mapping):
        return [(_value(key), _mapping(row)) for key, row in value.items()]
    return [
        (
            _value(row) if isinstance(row, str) else _value(_mapping(row).get("target")),
            _mapping(row),
        )
        for row in _sequence(value)
    ]


def _fields(data: Mapping[str, object], labels: Mapping[str, str]) -> list[ResultLine]:
    return [
        _row(label, data[key])
        for key, label in labels.items()
        if key in data and literal(data.get(key))
    ]


def _cap(rows: list[ResultLine]) -> tuple[ResultLine, ...]:
    if len(rows) <= _ROW_LIMIT:
        return tuple(rows)
    fail_count = sum(row.semantic == "fail" for row in rows)
    room = max(_ROW_LIMIT - 1 - fail_count, 0)
    kept: list[ResultLine] = []
    for row in rows:
        if row.semantic == "fail":
            kept.append(row)
        elif room > 0:
            kept.append(row)
            room -= 1
    dropped = len(rows) - len(kept)
    if dropped > 0:
        return (*kept, _row("More", f"{dropped} facts in report"))
    return tuple(kept)


def _listed(targets: _Targets, failed: Callable[[Mapping[str, object]], bool]) -> _Targets:
    return [item for index, item in enumerate(targets) if index < _ITEM_LIMIT or failed(item[1])]


def _more_targets(targets: _Targets, listed: _Targets) -> list[ResultLine]:
    hidden = len(targets) - len(listed)
    return [_row("Targets", f"{hidden} more Targets in report")] if hidden > 0 else []


def _non_negative_int(value: object) -> int | None:
    if isinstance(value, str) and not literal(value):
        return None
    parsed = as_int(value)
    return parsed if parsed is not None and parsed >= 0 else None


def _functional(row: Mapping[str, object]) -> Mapping[str, object]:
    return _mapping(_mapping(row.get("observation_counts")).get("functional"))


def _counts(counts: Mapping[str, object]) -> tuple[int, int] | None:
    values = [as_int(value) for value in counts.values()]
    if not counts or any(value is None or value < 0 for value in values):
        return None
    return as_int(counts.get("pass")) or 0, sum(value for value in values if value is not None)


def _ratio(counts: tuple[int, int] | None) -> str:
    return "test counts unavailable" if counts is None else f"{counts[0]}/{counts[1]} tests passed"


def _axis_bad_count(counts: Mapping[str, object], keys: frozenset[str]) -> int:
    total = 0
    for key in keys:
        value = as_int(counts.get(key))
        if value is not None and value > 0:
            total += value
    return total


def _simulation_record_failure_count(simulation_record: Mapping[str, object], preview: int) -> int:
    obs_counts = _mapping(simulation_record.get("observation_counts"))
    return max(
        preview,
        _axis_bad_count(_mapping(obs_counts.get("functional")), _BAD_FUNCTIONAL),
        _axis_bad_count(_mapping(obs_counts.get("execution")), _BAD_EXECUTION),
        _axis_bad_count(_mapping(obs_counts.get("assertions")), _BAD_ASSERTIONS),
    )


def _is_failed_observation(row: Mapping[str, object]) -> bool:
    return (
        literal(row.get("functional")) in _BAD_FUNCTIONAL
        or literal(row.get("execution")) in _BAD_EXECUTION
        or literal(row.get("assertions")) in _BAD_ASSERTIONS
    )


def _simulation_record_failures(simulation_record: Mapping[str, object]) -> list[ResultLine]:
    observations = [_mapping(item) for item in _sequence(simulation_record.get("observations"))]
    failures = [row for row in observations if _is_failed_observation(row)]
    rows: list[ResultLine] = []
    shown = failures[:_ITEM_LIMIT]
    for row in shown:
        reason = literal(row.get("failure_kind")) or literal(row.get("failure_class"))
        detail = _value(row.get("test")) + (f" · {reason}" if reason else "")
        rows.append(_row("  Failed", detail, "fail"))
    total = _simulation_record_failure_count(simulation_record, len(failures))
    if total > len(shown):
        rows.append(_row("  Failures", f"at least {total - len(shown)} more failures in report"))
    if simulation_record.get("observations_truncated") is True or total > len(failures):
        rows.append(
            _row("  Observations", "truncated preview; full report has remaining observations")
        )
    cycles = [
        str(count)
        for row in observations
        if (count := _non_negative_int(row.get("cycle_count"))) is not None
    ]
    if cycles:
        extra = f" (+{len(cycles) - _ITEM_LIMIT} more)" if len(cycles) > _ITEM_LIMIT else ""
        rows.append(_row("  Cycles", ", ".join(cycles[:_ITEM_LIMIT]) + extra))
    return rows


def _grade_failed(row: Mapping[str, object]) -> bool:
    return literal(row.get("grade")) in _FAILED_GRADES


def _simulation_total(targets: _Targets) -> tuple[int, int] | None:
    counts = [_counts(_functional(row)) for _, row in targets]
    known = [count for count in counts if count is not None]
    if len(known) == len(targets) and targets:
        return sum(count[0] for count in known), sum(count[1] for count in known)
    return None


def _simulation_records(detail: Mapping[str, object]) -> tuple[str, list[ResultLine]]:
    targets = _targets(detail.get("records"))
    total = _simulation_total(targets)
    grades = [literal(row.get("grade")) for _, row in targets]
    severity = {"pass": 0, "warn": 1, "inconclusive": 2, "fail": 3, "error": 4}
    grade = (
        max(grades, key=lambda value: severity.get(value, -1))
        if grades and all(value in severity for value in grades)
        else "unavailable"
    )
    headline = _ratio(total) + f" · grade {grade}"
    listed = _listed(targets, _grade_failed)
    rows: list[ResultLine] = [
        _row(
            name,
            f"{_ratio(_counts(_functional(row)))} · grade {_value(row.get('grade'))}",
            "fail" if _grade_failed(row) else "",
        )
        for name, row in listed
    ]
    rows.extend(_more_targets(targets, listed))
    multi = len(targets) > 1
    for name, row in listed:
        for fact in _simulation_record_failures(row):
            label = f"  {name} · {fact.label.strip()}" if multi else fact.label
            rows.append(ResultLine(label, fact.value, fact.semantic))
    return headline, rows


def _compact_number(value: float) -> str:
    if value == 0:
        return "0"
    if 1e-6 <= abs(value) < 1e9:
        return format(Decimal(str(value)).normalize(), "f")
    return str(value)


def _coverage_metric_row(metric: object, entry: object) -> ResultLine | None:
    name = literal(metric)
    data = _mapping(entry)
    percent = as_float(data.get("percent"))
    threshold = as_float(data.get("threshold"))
    raw_met = data.get("met")
    met = raw_met if isinstance(raw_met, bool) else None
    if not name or (percent is None and threshold is None and met is None):
        return None
    base = f"{_compact_number(percent)}%" if percent is not None else "n/a"
    if threshold is not None and met is not None:
        suffix = f" (min {_compact_number(threshold)}%, {'met' if met else 'missed'})"
    elif threshold is not None:
        suffix = f" (min {_compact_number(threshold)}%)"
    elif met is not None:
        suffix = f" ({'met' if met else 'missed'})"
    else:
        suffix = ""
    semantic = "fail" if met is False else "pass" if met is True else ""
    return _row(f"  Coverage {name}", base + suffix, semantic)


def _coverage_metric_rows(row: Mapping[str, object]) -> list[ResultLine]:
    all_rows = [
        metric_row
        for metric, entry in _mapping(row.get("coverage_metrics")).items()
        if (metric_row := _coverage_metric_row(metric, entry)) is not None
    ]
    kept = [
        metric_row
        for index, metric_row in enumerate(all_rows)
        if index < _ITEM_LIMIT or metric_row.semantic == "fail"
    ]
    hidden = len(all_rows) - len(kept)
    if hidden > 0:
        kept.append(_row("  Coverage metrics", f"{hidden} more metrics in report"))
    return kept


def _non_empty_error(value: object) -> bool:
    return bool(value.strip()) if isinstance(value, str) else bool(value)


def _coverage_failed(row: Mapping[str, object]) -> bool:
    return row.get("evaluation") == "fail" or _non_empty_error(row.get("error"))


def _coverage(detail: Mapping[str, object]) -> tuple[str, list[ResultLine]]:
    targets = _targets(detail.get("targets"))
    if any(literal(row.get("evaluation")) for _, row in targets):
        met = sum(row.get("evaluation") == "pass" for _, row in targets)
        headline = f"Coverage: {met}/{len(targets)} Targets met"
    else:
        headline = "Coverage: evaluation unavailable"
    listed = _listed(targets, _coverage_failed)
    rows: list[ResultLine] = []
    for name, row in listed:
        if any(literal(row.get(key)) for key in ("simulation", "collection", "evaluation")):
            summary = (
                f"simulation {_value(row.get('simulation'))}"
                f" · collection {_value(row.get('collection'))}"
                f" · evaluation {_value(row.get('evaluation'))}"
            )
        else:
            summary = "evaluation unavailable"
        semantic = (
            "fail"
            if _coverage_failed(row)
            else "pass"
            if row.get("evaluation") == "pass"
            else "unknown"
        )
        rows.append(_row(name, summary, semantic))
    rows.extend(_more_targets(targets, listed))
    multi = len(targets) > 1
    for name, row in listed:
        for metric_row in _coverage_metric_rows(row):
            label = f"  {name} · {metric_row.label.strip()}" if multi else metric_row.label
            rows.append(ResultLine(label, metric_row.value, metric_row.semantic))
    if _mapping(detail.get("records")):
        rec_headline, rec_rows = _simulation_records(detail)
        rows.append(_row("Simulation Record", rec_headline))
        rows.extend(rec_rows)
    return headline, rows


def _elab_failed(row: Mapping[str, object]) -> bool:
    return row.get("passed") is False


def _elab_only(detail: Mapping[str, object]) -> tuple[str, list[ResultLine]]:
    targets = _targets(detail.get("targets"))
    passed = sum(row.get("passed") is True for _, row in targets)
    headline = f"{passed}/{len(targets)} Targets elaborated"
    listed = _listed(targets, _elab_failed)
    rows: list[ResultLine] = []
    for name, row in listed:
        verdict = "elaborated" if row.get("passed") is True else _value(row.get("verdict"))
        extras = _fields(row, {"failure_class": "Failure class", "reason": "Reason"})
        parts = [verdict, *(f"{field.label}: {field.value}" for field in extras)]
        rows.append(_row(name, " · ".join(parts), "fail" if _elab_failed(row) else ""))
    rows.extend(_more_targets(targets, listed))
    return headline, rows


def _simulation(detail: Mapping[str, object]) -> tuple[str, list[ResultLine]]:
    if not _mapping(detail.get("records")) and _mapping(detail.get("campaigns")):
        # Booley 0.4.0 wrote ``detail.campaigns``; say so rather than render it as a result.
        return _OLDER_SIMULATION_REPORT, [
            _row(
                "Result",
                "delete its Simulation invocation directory and start a fresh run",
                "attention",
            )
        ]
    if detail.get("coverage") is True and _targets(detail.get("targets")):
        return _coverage(detail)
    if _mapping(detail.get("records")):
        return _simulation_records(detail)
    if literal(detail.get("mode")).replace("_", "-").startswith("elab-only"):
        return _elab_only(detail)
    return _legacy_simulation(detail)


def _legacy_simulation(detail: Mapping[str, object]) -> tuple[str, list[ResultLine]]:
    total, passed = as_int(detail.get("targets")), as_int(detail.get("targets_passed"))
    if total is None:
        return "", []
    passed_text = passed if passed is not None else "unavailable"
    headline = f"{passed_text}/{total} Targets passed"
    rows = [
        _row("Targets", f"{passed_text}/{total} passed"),
        *_fields(detail, {"elab_failed": "Elaboration failed"}),
    ]
    failures = [
        row
        for item in _sequence(detail.get("cycle_counts"))
        if (row := _mapping(item)) and literal(row.get("verdict")).upper() != "PASS"
    ]
    for row in failures[:_ITEM_LIMIT]:
        rows.append(
            _row(
                "  Failed",
                f"{_value(row.get('target'))} · {_value(row.get('test'))} · {_value(row.get('verdict'))}",
                "fail",
            )
        )
    if len(failures) > _ITEM_LIMIT:
        rows.append(_row("Failures", f"{len(failures) - _ITEM_LIMIT} more in report"))
    return headline, rows


def _implementation_failed(data: Mapping[str, object]) -> bool:
    status = _mapping(data.get("status"))
    return literal(status.get("grade")) in _FAILED_GRADES or _non_empty_error(
        status.get("infra_error")
    )


def _reason_rows(
    status: Mapping[str, object],
    key: str,
    label: str,
    overflow_label: str,
    noun: str,
    semantic: str = "",
) -> list[ResultLine]:
    reasons = [text for item in _sequence(status.get(key)) if (text := literal(item).strip())]
    rows = [_row(label, text, semantic) for text in reasons[:_ITEM_LIMIT]]
    if len(reasons) > _ITEM_LIMIT:
        rows.append(
            _row(overflow_label, f"{len(reasons) - _ITEM_LIMIT} more {noun} in report", semantic)
        )
    return rows


def _implementation_target(data: Mapping[str, object]) -> list[ResultLine]:
    status = _mapping(data.get("status"))
    metrics = _mapping(data.get("metrics"))
    rows = [*_fields(metrics, _METRICS), *_fields(_mapping(data.get("conditions")), _METRICS)]
    clock_rows = [
        _row(f"  Clock {clock}", " · ".join(f"{r.label}: {r.value}" for r in facts))
        for clock, timing in _targets(metrics.get("per_clock"))
        if (facts := _fields(timing, _CLOCK_METRICS))
    ]
    rows.extend(clock_rows[:_ITEM_LIMIT])
    if len(clock_rows) > _ITEM_LIMIT:
        rows.append(_row("  Clocks", f"{len(clock_rows) - _ITEM_LIMIT} more clocks in report"))
    if _non_empty_error(status.get("infra_error")):
        rows.append(_row("  Infra error", status.get("infra_error"), "fail"))
    rows.extend(
        _reason_rows(
            status,
            "failure_reasons",
            "  Failure reason",
            "  Failure reasons",
            "failure reasons",
            "fail",
        )
    )
    rows.extend(_reason_rows(status, "warning_reasons", "  Warning", "  Warnings", "warnings"))
    return rows


def _implementation(endpoint: str, detail: Mapping[str, object]) -> tuple[str, list[ResultLine]]:
    targets = _targets(_mapping(detail.get("implementation")).get("results"))
    if not targets:
        return "", []
    grades = [literal(_mapping(data.get("status")).get("grade")) for _, data in targets]
    summary = f"grade {grades[0]}"
    if len(targets) > 1:
        passed = sum(grade in {"pass", "warn"} for grade in grades)
        summary = (
            f"{passed}/{len(targets)} Targets passed"
            if all(grade in {"pass", "warn", "fail", "error"} for grade in grades)
            else "Target results unavailable"
        )
    headline = (
        f"{'Synthesis' if endpoint == 'synth' else 'FPGA'}: {len(targets)} Target{'s' if len(targets) != 1 else ''}"
        + (f" · {summary}" if summary else "")
    )
    listed = _listed(targets, _implementation_failed)
    rows: list[ResultLine] = [
        _row(
            name,
            _mapping(data.get("status")).get("grade"),
            "fail" if _implementation_failed(data) else "",
        )
        for name, data in listed
    ]
    rows.extend(_more_targets(targets, listed))
    multi = len(targets) > 1
    for name, data in listed:
        for fact in _implementation_target(data):
            label = f"  {name} · {fact.label.strip()}" if multi else fact.label
            rows.append(ResultLine(label, fact.value, fact.semantic))
    return headline, rows


def _lint_error(detail: Mapping[str, object], target: str) -> str | None:
    metrics = _mapping(_mapping(detail.get("metrics")).get(target))
    errors = [
        row
        for item in _sequence(detail.get("findings"))
        if (row := _mapping(item)).get("severity") == "error" and row.get("target") == target
    ]
    counted_errors = _sequence(_mapping(metrics.get("counted_items")).get("errors"))
    messages = [
        metrics.get("unavailable"),
        *counted_errors,
        *(row.get("message") for row in errors),
    ]
    message = next((text for item in messages if (text := literal(item).strip())), "")
    counts = (
        _mapping(metrics.get("plain")).get("errors"),
        _mapping(_mapping(detail.get("findings_by_target")).get(target)).get("errors"),
    )
    has_unavailable = "unavailable" in metrics and metrics["unavailable"] is not None
    any_positive_count = any((as_int(n) or 0) > 0 for n in counts)
    if message or errors or counted_errors or has_unavailable or any_positive_count:
        return message or _NO_LINT_MESSAGE
    return None


def _lint_targets(
    detail: Mapping[str, object], eda_tools: Mapping[str, object]
) -> list[ResultLine]:
    targets: _Targets = []
    for raw_name, eda_tool in eda_tools.items():
        error = _lint_error(detail, raw_name)
        row_data: dict[str, object] = {"eda_tool": eda_tool}
        if error is not None:
            row_data["error"] = error
        targets.append((_value(raw_name), row_data))
    listed = _listed(targets, lambda row: "error" in row)
    rows: list[ResultLine] = [
        _row(name, row["eda_tool"], "fail" if "error" in row else "")
        for name, row in listed
        if literal(row["eda_tool"]) or "error" in row
    ]
    rows.extend(_more_targets(targets, listed))
    multi = len(targets) > 1
    for name, row in listed:
        if "error" in row:
            rows.append(_row(f"  {name} · Error" if multi else "  Error", row["error"], "fail"))
    return rows


def _lint(detail: Mapping[str, object]) -> tuple[str, list[ResultLine]]:
    if "plan" in detail:  # preparation failed: no EDA tool ran
        return "", _lint_targets(
            detail, dict.fromkeys(_mapping(detail.get("metrics")), "unavailable")
        )
    warnings = as_int(detail.get("total_warnings"))
    eda_tools = _mapping(detail.get("eda_tools"))
    if warnings is None and not (
        eda_tools
        or literal(detail.get("total_warnings"))
        or any(literal(target) for target in _sequence(detail.get("targets")))
    ):
        return "", []
    rows = _lint_targets(detail, eda_tools)
    rows.extend(_fields(detail, {"total_warnings": "Warnings"}))
    if not eda_tools:
        fallback_targets = [
            target for target in _sequence(detail.get("targets")) if literal(target)
        ]
        rows.extend(_row("Target", target) for target in fallback_targets[:_ITEM_LIMIT])
        if len(fallback_targets) > _ITEM_LIMIT:
            rows.append(
                _row("Targets", f"{len(fallback_targets) - _ITEM_LIMIT} more Targets in report")
            )
    headline = (
        f"Lint: {warnings} warnings" if warnings is not None else "Lint: warning count unavailable"
    )
    names = list(
        dict.fromkeys(literal(eda_tool) for eda_tool in eda_tools.values() if literal(eda_tool))
    )
    return headline + (" · " + ", ".join(names[:_ITEM_LIMIT]) if names else ""), rows


def _review(detail: Mapping[str, object], mode: str) -> tuple[str, list[ResultLine]]:
    outcome = literal(detail.get("review_outcome")) if mode == "done" else ""
    issues = as_int(detail.get("issues"))
    rows = _fields(
        detail,
        {
            "CRITICAL": "Critical",
            "MAJOR": "Major",
            "MINOR": "Minor",
            "observation_count": "Observations",
        },
    )
    gate_passed = detail.get("gate_passed")
    if isinstance(gate_passed, bool):
        rows.append(
            _row("Gate", "passed" if gate_passed else "failed", "pass" if gate_passed else "fail")
        )
    if not (outcome or issues is not None or rows):
        return "", []
    headline = (
        f"Review: {outcome}"
        if outcome
        else f"Review: {issues if issues is not None else 'unavailable'} pending"
    )
    return headline, rows


def _mutation(detail: Mapping[str, object]) -> tuple[str, list[ResultLine]]:
    rows = _fields(detail, {"not_detected": "Not detected", "min_detected": "Minimum detected"})
    classified_survivors = [
        f"{_value(row.get('category'))} · {_value(row.get('file'))}:{_value(row.get('line'))}"
        for item in _sequence(detail.get("classified"))
        if (row := _mapping(item)).get("status") == "not_detected"
    ]
    plain_survivors = [
        text for item in _sequence(detail.get("survivors")) if (text := literal(item).strip())
    ]
    all_survivors = [*classified_survivors, *plain_survivors]
    rows.extend(_row("Survivor", entry) for entry in all_survivors[:_ITEM_LIMIT])
    if len(all_survivors) > _ITEM_LIMIT:
        rows.append(_row("Survivors", f"{len(all_survivors) - _ITEM_LIMIT} more in report"))
    if not rows and all(as_int(detail.get(key)) is None for key in ("detected", "total_valid")):
        return "", []
    headline = (
        f"Mutation: {_value(detail.get('detected'))}/{_value(detail.get('total_valid'))} detected"
    )
    minimum = literal(detail.get("min_detected"))
    return headline + (f" (min {minimum})" if minimum else ""), rows


def _analysis(detail: Mapping[str, object]) -> tuple[str, list[ResultLine]]:
    rows = _fields(detail, {"eligibility": "Eligibility"})
    for key, label in (
        ("recommendations", "Recommendations"),
        ("waiver_candidates", "Waiver candidates"),
        ("hypotheses", "Hypotheses"),
    ):
        if isinstance(detail.get(key), (list, tuple)):
            rows.append(_row(label, len(_sequence(detail[key]))))
    outcome = literal(detail.get("closure_recommendation"))
    if not (outcome or rows):
        return "", []
    return f"Coverage analysis: {outcome or 'unavailable'}", rows


def configuration(argv: object) -> tuple[ResultLine, ...]:
    """Expose only public selection options, never interpreter or internal flags."""
    args = _sequence(argv)
    labels = {"--target": "Target", "--test": "Test", "--tests": "Tests", "--mode": "Mode"}
    rows: list[ResultLine] = []
    for index, arg in enumerate(args):
        # A built-in MCP call's JSON input; ``runtime.job_records.MCP_INPUT_OPTION``.
        if arg == "--mcp-input":
            rows.extend(_input_configuration(args[index + 1] if index + 1 < len(args) else None))
        flag, _, inline = arg.partition("=") if isinstance(arg, str) else ("", "", "")
        if flag in labels:
            value = inline or (args[index + 1] if index + 1 < len(args) else None)
            if literal(value):
                rows.append(_row(labels[flag], value))
    return tuple(rows)


def _input_configuration(text: object) -> list[ResultLine]:
    """The selection rows of one JSON call input; none when it cannot be read."""
    if not isinstance(text, str):
        return []
    try:
        values = _mapping(json.loads(text))
    except (ValueError, RecursionError):
        return []
    rows: list[ResultLine] = []
    for key, label in (("target", "Target"), ("test", "Test"), ("mode", "Mode")):
        value = values.get(key)
        items = _sequence(value) if isinstance(value, (list, tuple)) else (value,)
        rows.extend(_row(label, item) for item in items if literal(item))
    return rows


def _mode(report: Mapping[str, object]) -> str:
    detail = _mapping(report.get("detail"))
    return (
        literal(detail.get("mode"))
        or literal(_mapping(detail.get("contract")).get("mode"))
        or next(
            (row.value for row in configuration(report.get("argv")) if row.label == "Mode"), ""
        )
    )


def _is_json_container(text: str) -> bool:
    if not text.startswith(("{", "[")):
        return False
    try:
        parsed: object = json.loads(text)
    except RecursionError:
        return True
    except ValueError:
        return False
    return isinstance(parsed, (dict, list))


def _looks_like_json(text: str) -> bool:
    if any(marker in text for marker in _JSON_MARKERS) or text in _JSON_DELIMITERS:
        return True
    if text.startswith('"') and '":' in text:
        return True
    return _is_json_container(text)


def _fallback(report: Mapping[str, object]) -> list[ResultLine]:
    text = report.get("report_text")
    if isinstance(text, str):
        if _is_json_container(text.strip()):
            return [_row("Result", "Summary unavailable", "unknown")]
        lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
        rows: list[ResultLine] = []
        for line in lines[:20]:
            raw = line.strip()
            clean = literal(line, limit=120).strip()
            if not clean or _looks_like_json(raw) or _looks_like_json(clean):
                continue
            rows.append(_row("Report", clean))
            if len(rows) == 3:
                break
        if rows:
            return rows
    return [_row("Result", "Summary unavailable", "unknown")]


def _endpoint(report: Mapping[str, object]) -> str:
    return (
        literal(report.get("flow"))
        or literal(report.get("mcp_tool"))
        or literal(report.get("endpoint"))
    )


def _measure_count(count: int, noun: str) -> str:
    return f"{count} {noun}" if count == 1 else f"{count} {noun}s"


def _measure_verdict(counts: Mapping[str, int]) -> str:
    parts = [
        f"{counts['unmet']} unmet" if counts["unmet"] else "",
        _measure_count(counts["enforced_error"], "error") if counts["enforced_error"] else "",
        (
            f"{counts['enforced_not_evaluated']} not evaluated"
            if counts["enforced_not_evaluated"]
            else ""
        ),
    ]
    enforced = counts["enforced"]
    failing = ", ".join(part for part in parts if part)
    text = (
        f"{failing} of {enforced} enforced"
        if failing
        else f"{enforced} of {enforced} enforced met"
    )
    if counts["tracked_error"]:
        text += f"; {_measure_count(counts['tracked_error'], 'tracked error')}"
    if counts["tracked_not_evaluated"]:
        text += f"; {counts['tracked_not_evaluated']} tracked not evaluated"
    return text


def _measure_is_measured(report: Mapping[str, object], status: str) -> bool:
    raw_tables = report.get("tables")
    if status != "completed" or not isinstance(raw_tables, list):
        return False
    tables: Sequence[object] = raw_tables
    results: list[Mapping[str, object]] = []
    for raw_table in tables:
        raw_results = (
            _mapping(raw_table).get("results") if isinstance(raw_table, Mapping) else None
        )
        if not isinstance(raw_results, list):
            return False
        items: Sequence[object] = raw_results
        if not all(isinstance(item, Mapping) for item in items):
            return False
        results.extend(_mapping(item) for item in items)
    return bool(results) and all(
        item.get("verdict") == ("met" if item.get("bound") is not None else "tracked")
        for item in results
    )


def _measure_excerpts(
    report: Mapping[str, object], view: Mapping[str, object]
) -> list[ResultLine]:
    targets: dict[tuple[str, str], str] = {}
    for raw_rule in _sequence(report.get("rules")):
        rule = _mapping(raw_rule)
        identity, flow = literal(rule.get("identity")), literal(rule.get("flow"))
        if identity and flow:
            targets[(identity, flow)] = literal(rule.get("target")) or identity
    excerpts = [
        _mapping(item) for item in _sequence(view.get("excerpts")) if isinstance(item, Mapping)
    ]
    rows: list[ResultLine] = []
    for item in excerpts[:_ITEM_LIMIT]:
        identity, flow = literal(item.get("identity")), literal(item.get("flow"))
        label = targets.get((identity, flow), identity)
        head = " ".join(part for part in (label, flow, literal(item.get("key"))) if part)
        verdict = literal(item.get("verdict"))
        text = f"{head} · {verdict}" if head and verdict else (head or verdict)
        if text:
            rows.append(_row("  Failed", text, "fail"))
    if len(excerpts) > _ITEM_LIMIT:
        rows.append(
            _row("  Failures", f"{len(excerpts) - _ITEM_LIMIT} more failing metrics in report")
        )
    return rows


def _measure_view(report: Mapping[str, object]) -> tuple[str, list[ResultLine]]:
    view = _mapping(report.get("view"))
    raw_counts = _mapping(view.get("counts"))
    if not raw_counts:
        return "", []
    counts: dict[str, int] = {}
    for key in _MEASURE_COUNT_KEYS:
        value = _non_negative_int(raw_counts.get(key))
        if value is None:
            return "", []
        counts[key] = value
    status = literal(report.get("status"))
    failing = bool(counts["unmet"] or counts["error"])
    amber = [text for item in _sequence(view.get("amber")) if (text := literal(item).strip())]
    target = view.get("target")
    measured = _measure_is_measured(report, status)
    states = [] if status in {"", "completed"} else [status]
    if failing:
        states.append("failing")
    states.extend(amber)
    if not states:
        states.append(
            "not stored" if target is not None else "measured" if measured else "not measured"
        )
    verdict = _measure_verdict(counts)
    state_text = ", ".join(states)
    semantic = (
        "fail" if failing else "warn" if amber or target is not None or not measured else "pass"
    )
    rows = [_row("Verdict", verdict, semantic), _row("State", state_text, semantic)]
    rows.extend(_measure_excerpts(report, view))
    return f"{verdict} · {state_text}", rows


def _measure_summary_semantic(code: int | None, state: str) -> str:
    parts = [part.strip() for part in state.split(",") if part.strip()]
    if code in (EXIT_FAILURE, EXIT_ERROR) or "failing" in parts:
        return "fail"
    if code == EXIT_SUCCESS:
        return "pass" if state in {"", "measured"} else "warn"
    return ""


def _measure_summary_overflow(extra_lines: int, truncated_line: str) -> list[ResultLine]:
    more = extra_lines
    if truncated_line:
        parts = truncated_line.removeprefix("... and ").split(None, 1)
        if parts and parts[0].isascii() and parts[0].isdigit():
            more += int(parts[0])
        elif more == 0:
            return [_row("  Failures", truncated_line)]
    if more > 0:
        return [_row("  Failures", f"{more} more failing metrics in report")]
    return []


def _measure_summary(report: Mapping[str, object]) -> tuple[str, list[ResultLine]]:
    raw = report.get("summary")
    if not isinstance(raw, str) or _is_json_container(raw.strip()):
        return "", []
    lines: list[str] = []
    for line in raw.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        stripped = line.strip()
        clean = literal(line).strip()
        if not clean or _looks_like_json(stripped) or _looks_like_json(clean):
            continue
        if clean.startswith(("Markdown: ", "JSON: ")):
            continue
        lines.append(clean)
    if not lines:
        return "", []
    verdict, code = lines[0], as_int(report.get("exit_code"))
    if len(lines) >= 2 and lines[1].startswith("Run ") and ": " in lines[1]:
        state = lines[1].partition(": ")[2].strip()
        semantic = _measure_summary_semantic(code, state)
        rows = [_row("Verdict", verdict, semantic)]
        if state:
            rows.append(_row("State", state, semantic))
        failed = [line for line in lines[2:] if not line.startswith("... and ")]
        truncated = next((line for line in lines[2:] if line.startswith("... and ")), "")
        rows.extend(_row("  Failed", line, "fail") for line in failed[:_ITEM_LIMIT])
        rows.extend(_measure_summary_overflow(max(len(failed) - _ITEM_LIMIT, 0), truncated))
        return (f"{verdict} · {state}" if state else verdict), rows
    semantic = _measure_summary_semantic(code, "")
    rows = [_row("Verdict", verdict, semantic)]
    extra = lines[1:]
    rows.extend(_row("Summary", line) for line in extra[:_ITEM_LIMIT])
    if len(extra) > _ITEM_LIMIT:
        rows.append(_row("Summary", f"{len(extra) - _ITEM_LIMIT} more lines in report"))
    return verdict, rows


def _measure(report: Mapping[str, object]) -> tuple[str, list[ResultLine]]:
    headline, rows = _measure_view(report)
    return (headline, rows) if headline or rows else _measure_summary(report)


def _report_rows(report: Mapping[str, object]) -> tuple[str, list[ResultLine]]:
    endpoint = _endpoint(report)
    if endpoint == "measure":
        return _measure(report)
    detail = _mapping(report.get("detail"))
    if not detail:
        return "", []
    if endpoint in {"synth", "fpga"}:
        return _implementation(endpoint, detail)
    if endpoint == "reviewer":
        return _review(detail, _mode(report))
    renderer = {
        "sim": _simulation,
        "lint": _lint,
        "mutation": _mutation,
        "coverage_analyst": _analysis,
    }.get(endpoint)
    return renderer(detail) if renderer is not None else ("", [])


def _warning(report: Mapping[str, object]) -> bool:
    detail = _mapping(report.get("detail"))
    endpoint = literal(report.get("flow"))
    if endpoint == "lint":
        return (as_int(detail.get("total_warnings")) or 0) > 0
    return (
        endpoint in {"synth", "fpga"}
        and _mapping(detail.get("implementation")).get("grade") == "warn"
    )


def _success_result(report: Mapping[str, object]) -> tuple[str, str]:
    endpoint = literal(report.get("mcp_tool"))
    detail = _mapping(report.get("detail"))
    key = (
        "closure_recommendation"
        if endpoint == "coverage_analyst"
        else "review_outcome"
        if endpoint == "reviewer" and _mode(report) == "done"
        else ""
    )
    outcome = literal(detail.get(key))
    if outcome:
        return outcome, "unknown"
    return ("PASSED with warnings", "warn") if _warning(report) else ("PASSED", "pass")


def present_job_report(
    report: Mapping[str, object], *, endpoint: str, exit_code: int | None, argv: Sequence[str]
) -> ReportPresentation:
    """Project a Job's report with the Job's own exit code, Flow or tool, and arguments.

    The record's facts override whatever the report carries. The Dashboard and the
    MCP notice both use it; each supplies the exit code it resolved for the Job.
    """
    stamped = dict(report)
    stamped["exit_code"] = exit_code
    stamped["argv"] = list(argv)
    stamped["flow" if endpoint in _FLOW_ENDPOINTS else "mcp_tool"] = endpoint
    return present_report(stamped)


_FAILURE_LEAF_PRIORITY: dict[str, int] = {
    "Infra error": 0,
    "Failure reason": 1,
    "Error": 2,
    "Failed": 3,
}
_IMPL_HIGHLIGHT_ORDER: dict[str, tuple[str, ...]] = {
    "synth": (
        "Area",
        "WNS",
        "Fmax",
        "Estimated Fmax",
        "Register Fmax",
        "Cells",
        "Area µm²",
        "Critical path",
        "Clock",
        "Warnings",
    ),
    "fpga": ("LUTs", "FFs", "WNS", "Fmax", "Register Fmax", "Clock", "BRAMs", "DSPs", "Warnings"),
}


def _leaf(label: str) -> str:
    return label.strip().rpartition(" · ")[2]


def _pass_fail(ok: bool, bad: bool) -> str:
    return "pass" if ok else "fail" if bad else ""


def _failure_priority(row: ResultLine) -> int | None:
    if row.semantic != "fail":
        return None
    clean = row.label.strip()
    leaf = _leaf(clean)
    if leaf in _FAILURE_LEAF_PRIORITY:
        return _FAILURE_LEAF_PRIORITY[leaf]
    if leaf.startswith("Coverage ") and leaf != "Coverage metrics":
        return 4
    return 5 if clean == "Gate" else None


def _primary_failures(rows: Sequence[ResultLine]) -> list[ResultLine]:
    ranked = sorted(
        (
            (prio, idx, ResultLine(row.label.strip(), row.value, row.semantic))
            for idx, row in enumerate(rows)
            if (prio := _failure_priority(row)) is not None
        ),
        key=lambda item: (item[0], item[1]),
    )
    out: list[ResultLine] = []
    seen: set[tuple[str, str]] = set()
    for _, _, item in ranked:
        if (item.label, item.value) not in seen:
            seen.add((item.label, item.value))
            out.append(item)
            if len(out) == _FAILURE_HIGHLIGHT_LIMIT:
                return out
    if out:
        return out
    for wanted in ("fail", "attention"):
        if match := next((row for row in rows if row.semantic == wanted), None):
            return [ResultLine(match.label.strip(), match.value, match.semantic)]
    return []


def _tests_highlight(total: tuple[int, int], flow_word: ResultLine) -> ResultLine:
    passed, count = total
    sem = _pass_fail(
        passed == count and flow_word.semantic == "pass",
        passed < count or flow_word.semantic in {"fail", "attention"},
    )
    return ResultLine("Tests", f"{passed}/{count} passed", sem)


def _coverage_highlights(
    detail: Mapping[str, object], targets: _Targets, rows: Sequence[ResultLine]
) -> list[ResultLine]:
    out = [
        ResultLine(row.label.strip(), row.value, row.semantic)
        for row in rows
        if (leaf := _leaf(row.label)).startswith("Coverage ") and leaf != "Coverage metrics"
    ]
    if not out and any(literal(row.get("evaluation")) for _, row in targets):
        met = sum(row.get("evaluation") == "pass" for _, row in targets)
        out.append(
            ResultLine(
                "Coverage",
                f"{met}/{len(targets)} Targets met",
                _pass_fail(met == len(targets), True),
            )
        )
    if _mapping(detail.get("records")):
        rec_targets = _targets(detail["records"])
        if (total := _simulation_total(rec_targets)) is not None:
            passed, count = total
            rec_ok = passed == count and all(
                literal(row.get("grade")) == "pass" for _, row in rec_targets
            )
            rec_bad = passed < count or any(_grade_failed(row) for _, row in rec_targets)
            out.append(
                ResultLine("Tests", f"{passed}/{count} passed", _pass_fail(rec_ok, rec_bad))
            )
    return out


def _sim_highlights(
    detail: Mapping[str, object], rows: Sequence[ResultLine], flow_word: ResultLine
) -> list[ResultLine]:
    if not _mapping(detail.get("records")) and _mapping(detail.get("campaigns")):
        return []
    if detail.get("coverage") is True and (targets := _targets(detail.get("targets"))):
        return _coverage_highlights(detail, targets, rows)
    if _mapping(detail.get("records")):
        targets = _targets(detail.get("records"))
        total = _simulation_total(targets)
        out = [_tests_highlight(total, flow_word)] if total is not None else []
        if len(targets) == 1 and (cyc := next((r for r in rows if r.label == "  Cycles"), None)):
            out.append(ResultLine("Cycles", cyc.value, ""))
        return out
    if literal(detail.get("mode")).replace("_", "-").startswith("elab-only"):
        targets = _targets(detail.get("targets"))
        passed = sum(row.get("passed") is True for _, row in targets)
        sem = _pass_fail(passed == len(targets) and bool(targets), passed < len(targets))
        return [ResultLine("Elaborated", f"{passed}/{len(targets)} Targets", sem)]
    if (total_t := as_int(detail.get("targets"))) is not None:
        passed = as_int(detail.get("targets_passed"))
        sem = _pass_fail(
            passed == total_t and total_t > 0, passed is not None and passed < total_t
        )
        return [ResultLine("Targets", f"{_value(passed)}/{total_t} passed", sem)]
    return []


def _impl_highlights(
    endpoint: str, rows: Sequence[ResultLine], flow_word: ResultLine
) -> list[ResultLine]:
    out: list[ResultLine] = []
    picked_warnings = False
    for kind in _IMPL_HIGHLIGHT_ORDER.get(endpoint, ()):
        match = next(
            (
                r
                for r in rows
                if (leaf := _leaf(r.label))
                and (
                    leaf.startswith("Clock ")
                    if kind == "Clock"
                    else (leaf == kind and (kind != "Warnings" or as_int(r.value) is not None))
                )
            ),
            None,
        )
        if match is None:
            continue
        is_warn = (
            kind == "Warnings" and (as_int(match.value) or 0) > 0 and flow_word.semantic == "warn"
        )
        out.append(
            ResultLine(match.label.strip(), match.value, "warn" if is_warn else match.semantic)
        )
        picked_warnings = picked_warnings or kind == "Warnings"
    if (
        flow_word.semantic == "warn"
        and not picked_warnings
        and (warn_row := next((r for r in rows if _leaf(r.label) == "Warning"), None))
    ):
        out.append(ResultLine(warn_row.label.strip(), warn_row.value, "warn"))
    return out


def _reviewer_highlights(
    detail: Mapping[str, object], mode: str, flow_word: ResultLine
) -> list[ResultLine]:
    out: list[ResultLine] = []
    outcome = literal(detail.get("review_outcome")) if mode == "done" else ""
    gate_passed = detail.get("gate_passed")
    if outcome:
        out.append(
            ResultLine("Verdict", outcome, _pass_fail(gate_passed is True, gate_passed is False))
        )
    elif (issues := as_int(detail.get("issues"))) is not None:
        sem = "warn" if issues > 0 else "pass" if flow_word.semantic == "pass" else ""
        out.append(ResultLine("Pending", str(issues), sem))
    if isinstance(gate_passed, bool):
        out.append(
            ResultLine(
                "Gate", "passed" if gate_passed else "failed", _pass_fail(gate_passed, True)
            )
        )
    for key, label, sem in (
        ("CRITICAL", "Critical", "fail"),
        ("MAJOR", "Major", "warn"),
        ("MINOR", "Minor", ""),
    ):
        if (count := as_int(detail.get(key))) is not None and count > 0:
            out.append(ResultLine(label, str(count), sem))
    return out


def _mutation_highlights(detail: Mapping[str, object], flow_word: ResultLine) -> list[ResultLine]:
    detected, total = as_int(detail.get("detected")), as_int(detail.get("total_valid"))
    out: list[ResultLine] = []
    if detected is not None or total is not None:
        minimum = literal(detail.get("min_detected"))
        val = f"{_value(detected)}/{_value(total)}" + (f" (min {minimum})" if minimum else "")
        sem = _pass_fail(flow_word.semantic == "pass", flow_word.semantic in {"fail", "attention"})
        out.append(ResultLine("Detected", val, sem))
    if (not_det := as_int(detail.get("not_detected"))) is not None and not_det > 0:
        out.append(
            ResultLine(
                "Not detected", str(not_det), "warn" if flow_word.semantic == "pass" else ""
            )
        )
    return out


def _other_highlights(
    endpoint: str, report: Mapping[str, object], flow_word: ResultLine
) -> list[ResultLine]:
    detail = _mapping(report.get("detail"))
    if not detail:
        return []
    if (
        endpoint == "lint"
        and "plan" not in detail
        and (w := as_int(detail.get("total_warnings"))) is not None
    ):
        return [
            ResultLine(
                "Warnings",
                str(w),
                "warn" if w > 0 else "pass" if flow_word.semantic == "pass" else "",
            )
        ]
    if endpoint == "mutation":
        return _mutation_highlights(detail, flow_word)
    if endpoint == "reviewer":
        return _reviewer_highlights(detail, _mode(report), flow_word)
    if endpoint == "coverage_analyst":
        out = [
            ResultLine(lbl, val, "")
            for key, lbl in (("closure_recommendation", "Verdict"), ("eligibility", "Eligibility"))
            if (val := literal(detail.get(key)))
        ]
        recs = detail.get("recommendations")
        if isinstance(recs, (list, tuple)):
            out.append(ResultLine("Recommendations", str(len(recs)), ""))
        return out
    return []


def _highlights(
    report: Mapping[str, object], rows: Sequence[ResultLine], flow_word: ResultLine
) -> tuple[ResultLine, ...]:
    endpoint = _endpoint(report)
    detail = _mapping(report.get("detail"))
    if endpoint == "sim" and detail:
        candidates = _sim_highlights(detail, rows, flow_word)
    elif endpoint in {"synth", "fpga"}:
        candidates = _impl_highlights(endpoint, rows, flow_word)
    elif endpoint == "measure":
        candidates = [row for row in rows if row.label in {"Verdict", "State"}]
    else:
        candidates = _other_highlights(endpoint, report, flow_word)
    failures = _primary_failures(rows)
    seen = {(row.label, row.value) for row in failures}
    room = max(_METRIC_LIMIT - len(failures), 0)
    kept: list[ResultLine] = []
    for row in candidates:
        if len(kept) >= room:
            break
        if (row.label, row.value) not in seen:
            seen.add((row.label, row.value))
            kept.append(row)
    return (*kept, *failures)


def present_report(report: Mapping[str, object]) -> ReportPresentation:
    """Project producer-owned report fields without IO, UI objects, or inference."""
    headline, rows = _report_rows(report)
    code = as_int(report.get("exit_code"))
    unavailable = ("unavailable", "unknown")
    word, semantic = (
        {
            EXIT_SUCCESS: ("PASSED", "pass"),
            EXIT_FAILURE: ("FAILED", "fail"),
            EXIT_ERROR: ("ERROR", "attention"),
            EXIT_CANCELLED: ("CANCELLED", "unknown"),
        }.get(code, unavailable)
        if code is not None
        else unavailable
    )
    if code == EXIT_SUCCESS:
        word, semantic = _success_result(report)
    flow_word = _row("Flow result", word, semantic)
    flow_result = _row("Flow result", word + (f" · {headline}" if headline else ""), semantic)
    endpoint = _endpoint(report)
    if endpoint in {"synth", "fpga"}:
        rows.extend(_fields(report, _METRICS))
    if literal(report.get("failure_reason")).strip():
        rows.append(_row("Failure reason", report["failure_reason"], "fail"))
    if not headline and not rows:
        rows = _fallback(report)
    capped = _cap(rows)
    return ReportPresentation(
        flow_result,
        flow_word,
        headline,
        configuration(report.get("argv")),
        capped,
        _highlights(report, capped, flow_word),
    )
