"""Project-declared custom simulation-log metrics (issue #6958)."""

from __future__ import annotations

import math
import re
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Literal, cast

from booley.core import booley_dir_parts
from booley.core.boundary import BoundaryError, require_finite_number_value
from booley.flows.metric_declarations import (
    Better,
    CostTier,
    MetricDeclaration,
    MetricKind,
    MetricValue,
)
from booley.flows.sim.config import resolve_cycle_sentinels
from booley.flows.sim.record_reports import simulation_booley_dir

DEFAULT_SIM_METRIC_SENTINEL = "[SIM_METRIC]"
DEFAULT_CYCLE_SENTINEL = "[SIM_CYCLES]"
CUSTOM_METRIC_STATUSES: frozenset[str] = frozenset(
    {"observed", "unnamed", "duplicate", "wrong_test", "missing", "malformed"}
)
_OBSERVED_STATUSES = frozenset({"observed", "unnamed"})
_BUILTIN_SIM_METRICS = frozenset({"tests_failed", "tests_total", "cycle_count"})
_RESERVED_METRICS_KEYS = frozenset({"track", "off", "notes"})
_ALLOWED_FIELDS = frozenset({"better", "unit", "sentinel"})
_METRIC_NAME_RE = re.compile(r"[a-z][a-z0-9_]*\Z", re.ASCII)
_INT_VALUE_RE = re.compile(r"[+-]?[0-9]+\Z", re.ASCII)
_FLOAT_VALUE_RE = re.compile(
    r"[+-]?(?:(?:[0-9]+\.[0-9]*|\.[0-9]+)(?:[eE][+-]?[0-9]+)?|[0-9]+[eE][+-]?[0-9]+)\Z", re.ASCII
)
_UNOBSERVED_REASONS: Mapping[str, str] = MappingProxyType(
    {
        "missing": "its log has no record of it",
        "duplicate": "its log has more than one record of it",
        "wrong_test": "its log records it only for another test",
        "malformed": "its record has no number",
    }
)
_DEFAULT_TAG = "__default__"
_IGNORE_TAG = "__ignore__"

CustomMetricStatus = Literal[
    "observed", "unnamed", "duplicate", "wrong_test", "missing", "malformed"
]


@dataclass(frozen=True, slots=True)
class CustomSimMetric:
    """One project-declared simulation metric from ``[sim_metrics.<name>]``."""

    name: str
    better: Better
    unit: str = ""
    sentinel: str | None = None

    def to_metric_declaration(self) -> MetricDeclaration:
        return MetricDeclaration(
            name=self.name,
            unit=self.unit,
            better=self.better,
            cost_tier=CostTier.MEDIUM,
            kind=MetricKind.PER_TEST,
        )


@dataclass(frozen=True, slots=True)
class SimMetricDeclarationError:
    """One validation error in ``metrics.toml`` ``[sim_metrics]``."""

    table: str
    key: str | None
    message: str

    def render(self) -> str:
        prefix = f"[{self.table}]" if self.table else "metrics.toml"
        location = f"{prefix} {self.key}" if self.key else prefix
        return f"{location}: {self.message}"


class CustomSimMetricsError(ValueError):
    """Raised when ``metrics.toml`` cannot be read or ``[sim_metrics]`` is invalid."""

    def __init__(self, errors: Sequence[SimMetricDeclarationError]) -> None:
        self.errors: tuple[SimMetricDeclarationError, ...] = tuple(errors)
        super().__init__("; ".join(error.render() for error in self.errors))


@dataclass(frozen=True, slots=True)
class CustomMetricObservation:
    """Extracted observation of one custom simulation metric for a single Test Run."""

    status: CustomMetricStatus
    value: MetricValue | None = None


def _validate_metric_name(name: str, table: str) -> list[SimMetricDeclarationError]:
    if not _METRIC_NAME_RE.fullmatch(name):
        return [SimMetricDeclarationError(table, None, "metric name must match [a-z][a-z0-9_]*")]
    if name.endswith(("_max", "_min")):
        return [SimMetricDeclarationError(table, None, "metric name must not end with _max/_min")]
    if name in _BUILTIN_SIM_METRICS:
        return [SimMetricDeclarationError(table, None, f"collides with built-in metric {name!r}")]
    if name in _RESERVED_METRICS_KEYS:
        return [SimMetricDeclarationError(table, None, f"collides with reserved key {name!r}")]
    return []


def _parse_sentinel_field(
    raw: object,
    table: str,
    cycle_set: frozenset[str],
    seen_sentinels: dict[str, str],
    metric_name: str,
) -> tuple[str | None, list[SimMetricDeclarationError]]:
    if not isinstance(raw, str) or not raw.strip() or "\n" in raw or "\r" in raw:
        return None, [
            SimMetricDeclarationError(table, "sentinel", "must be a non-empty single-line string")
        ]
    if raw == DEFAULT_SIM_METRIC_SENTINEL:
        return None, [
            SimMetricDeclarationError(
                table,
                "sentinel",
                f"{DEFAULT_SIM_METRIC_SENTINEL!r} is reserved for default metrics",
            )
        ]
    if raw in cycle_set:
        return None, [
            SimMetricDeclarationError(table, "sentinel", f"collides with cycle sentinel {raw!r}")
        ]
    if raw in seen_sentinels:
        other = seen_sentinels[raw]
        return None, [
            SimMetricDeclarationError(
                table, "sentinel", f"duplicates sentinel {raw!r} already used by {other!r}"
            )
        ]
    seen_sentinels[raw] = metric_name
    return raw, []


def _parse_metric_entry(
    name: str, raw_body: object, cycle_set: frozenset[str], seen_sentinels: dict[str, str]
) -> tuple[CustomSimMetric | None, list[SimMetricDeclarationError]]:
    table = f"sim_metrics.{name}"
    errors = _validate_metric_name(name, table)
    if not isinstance(raw_body, Mapping):
        errors.append(SimMetricDeclarationError(table, None, "must be a table"))
        return None, errors
    body = cast(Mapping[str, object], raw_body)
    for unknown in sorted(set(body) - _ALLOWED_FIELDS):
        errors.append(SimMetricDeclarationError(table, unknown, "unknown field"))
    raw_better = body.get("better")
    better: Better | None = None
    if isinstance(raw_better, str) and raw_better in ("lower", "higher"):
        better = Better(raw_better)
    else:
        errors.append(SimMetricDeclarationError(table, "better", "must be 'lower' or 'higher'"))
    raw_unit = body.get("unit", "")
    if not isinstance(raw_unit, str):
        errors.append(SimMetricDeclarationError(table, "unit", "must be a string"))
        unit = ""
    else:
        unit = raw_unit
    sentinel: str | None = None
    if "sentinel" in body:
        sentinel, sent_errors = _parse_sentinel_field(
            body["sentinel"], table, cycle_set, seen_sentinels, name
        )
        errors.extend(sent_errors)
    if errors or better is None:
        return None, errors
    return CustomSimMetric(name=name, better=better, unit=unit, sentinel=sentinel), []


def parse_sim_metrics_section(
    raw_section: object, *, cycle_sentinels: Sequence[str] = ()
) -> tuple[tuple[CustomSimMetric, ...], tuple[SimMetricDeclarationError, ...]]:
    """Parse and validate a ``[sim_metrics]`` mapping, accumulating all errors."""
    if raw_section is None:
        return (), ()
    if not isinstance(raw_section, Mapping):
        err = SimMetricDeclarationError("", "sim_metrics", "must be a table")
        return (), (err,)
    cycle_set = frozenset({DEFAULT_CYCLE_SENTINEL, *cycle_sentinels})
    seen_sentinels: dict[str, str] = {}
    declarations: list[CustomSimMetric] = []
    errors: list[SimMetricDeclarationError] = []
    for raw_name, raw_body in cast(Mapping[object, object], raw_section).items():
        metric, entry_errors = _parse_metric_entry(
            str(raw_name), raw_body, cycle_set, seen_sentinels
        )
        errors.extend(entry_errors)
        if metric is not None:
            declarations.append(metric)
    return tuple(declarations), tuple(errors)


def load_custom_sim_metrics(project_root: Path) -> tuple[CustomSimMetric, ...]:
    """Load and validate ``[sim_metrics]`` from ``<booley_dir>/metrics.toml``."""
    booley_dir = simulation_booley_dir(project_root)
    if booley_dir is None:
        return ()
    metrics_path = booley_dir_parts.METRICS_TOML.under(booley_dir)
    try:
        raw_text = metrics_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ()
    except UnicodeDecodeError as exc:
        raise CustomSimMetricsError(
            [SimMetricDeclarationError("", None, f"invalid UTF-8: {exc}")]
        ) from exc
    try:
        data = tomllib.loads(raw_text)
    except tomllib.TOMLDecodeError as exc:
        raise CustomSimMetricsError(
            [SimMetricDeclarationError("", None, f"invalid TOML: {exc}")]
        ) from exc
    cycle_sentinels = resolve_cycle_sentinels(project_root)
    declarations, errors = parse_sim_metrics_section(
        data.get("sim_metrics"), cycle_sentinels=cycle_sentinels
    )
    if errors:
        raise CustomSimMetricsError(errors)
    return declarations


def custom_metric_declarations(
    metrics: Sequence[CustomSimMetric],
) -> tuple[MetricDeclaration, ...]:
    """Convert declared custom simulation metrics into ``MetricDeclaration`` entries."""
    return tuple(metric.to_metric_declaration() for metric in metrics)


def _parse_numeric_value(token: str) -> MetricValue | None:
    if _INT_VALUE_RE.fullmatch(token):
        try:
            return int(token)
        except ValueError:
            return None
    if _FLOAT_VALUE_RE.fullmatch(token):
        parsed = float(token)
        return parsed if math.isfinite(parsed) else None
    return None


def _record_default_line(
    parts: list[str],
    test_name: str,
    test_tokens: list[str],
    default_names: frozenset[str],
    records: dict[str, list[list[str]]],
) -> None:
    if len(parts) >= 3 and parts[-2] in default_names:
        records[parts[-2]].append([*parts[:-2], parts[-1]])
    elif len(parts) >= 2 and " ".join(parts[:-1]) == test_name and parts[-1] in default_names:
        records[parts[-1]].append([])
    elif len(parts) == 2 and parts[0] in default_names:
        records[parts[0]].append([parts[1]])
    elif len(parts) == 1 and parts[0] in default_names:
        records[parts[0]].append([])
    elif (
        test_tokens
        and len(parts) > len(test_tokens)
        and parts[: len(test_tokens)] == test_tokens
        and parts[len(test_tokens)] in default_names
    ):
        records[parts[len(test_tokens)]].append([])
    elif (
        len(parts) >= 3
        and parts[0] in default_names
        and _parse_numeric_value(parts[1]) is not None
    ):
        records[parts[0]].append([])


def _record_custom_line(
    parts: list[str], test_name: str, test_tokens: list[str], bucket: list[list[str]]
) -> None:
    if not parts:
        bucket.append([])
    elif len(parts) >= 2 and " ".join(parts[:-1]) == test_name:
        bucket.append(parts)
    elif (
        test_tokens
        and (
            parts == test_tokens
            or (len(parts) > len(test_tokens) + 1 and parts[: len(test_tokens)] == test_tokens)
        )
    ) or (len(parts) >= 2 and _parse_numeric_value(parts[0]) is not None):
        bucket.append([])
    else:
        bucket.append(parts)


def _classify_metric_records(
    recs: Sequence[Sequence[str]], test_name: str
) -> CustomMetricObservation:
    named = [p for p in recs if len(p) >= 2 and " ".join(p[:-1]) == test_name]
    unnamed = [p[0] for p in recs if len(p) == 1]
    if len(named) == 1:
        value = _parse_numeric_value(named[0][-1])
        return (
            CustomMetricObservation("observed", value)
            if value is not None
            else CustomMetricObservation("malformed")
        )
    if len(named) > 1 or len(unnamed) > 1:
        return CustomMetricObservation("duplicate")
    if len(unnamed) == 1:
        value = _parse_numeric_value(unnamed[0])
        return (
            CustomMetricObservation("unnamed", value)
            if value is not None
            else CustomMetricObservation("malformed")
        )
    if any(not p for p in recs):
        return CustomMetricObservation("malformed")
    return CustomMetricObservation("wrong_test" if recs else "missing")


def extract_custom_metrics(
    output: str,
    test_name: str,
    declared: Sequence[CustomSimMetric],
    *,
    cycle_sentinels: Sequence[str] = (),
) -> dict[str, CustomMetricObservation]:
    """Extract and classify all declared custom metrics from simulation log *output*."""
    if not declared:
        return {}
    sentinels: list[tuple[str, str]] = [
        (spec.sentinel, spec.name) for spec in declared if spec.sentinel is not None
    ]
    sentinels.append((DEFAULT_SIM_METRIC_SENTINEL, _DEFAULT_TAG))
    for cs in {DEFAULT_CYCLE_SENTINEL, *cycle_sentinels}:
        sentinels.append((cs, _IGNORE_TAG))
    sentinels.sort(key=lambda item: len(item[0]), reverse=True)
    default_names = frozenset(spec.name for spec in declared if spec.sentinel is None)
    test_tokens = test_name.split()
    records: dict[str, list[list[str]]] = {spec.name: [] for spec in declared}
    for line in output.splitlines():
        matched = next(((s, tag) for s, tag in sentinels if s in line), None)
        if matched is None or matched[1] == _IGNORE_TAG:
            continue
        parts = line.split(matched[0], 1)[1].strip().split()
        if matched[1] == _DEFAULT_TAG:
            _record_default_line(parts, test_name, test_tokens, default_names, records)
        else:
            _record_custom_line(parts, test_name, test_tokens, records[matched[1]])
    return {
        spec.name: _classify_metric_records(records[spec.name], test_name) for spec in declared
    }


def unobserved_reason(status: CustomMetricStatus) -> str | None:
    """Why a Test Run has no value for a custom metric; ``None`` when it observed one."""
    return _UNOBSERVED_REASONS.get(status)


def serialize_custom_metrics(
    observations: Mapping[str, CustomMetricObservation],
) -> dict[str, dict[str, object]]:
    """Serialize custom metric observations for Simulation Record JSON storage."""
    return {name: {"status": obs.status, "value": obs.value} for name, obs in observations.items()}


def deserialize_custom_metrics(raw: object) -> Mapping[str, CustomMetricObservation]:
    """Leniently read stored ``custom_metrics`` JSON into a frozen mapping."""
    if not isinstance(raw, Mapping):
        return MappingProxyType({})
    result: dict[str, CustomMetricObservation] = {}
    for name, entry in cast(Mapping[object, object], raw).items():
        if not isinstance(name, str) or not name or not isinstance(entry, Mapping):
            continue
        entry_map = cast(Mapping[object, object], entry)
        status = entry_map.get("status")
        if not isinstance(status, str) or status not in CUSTOM_METRIC_STATUSES:
            continue
        if status in _OBSERVED_STATUSES:
            try:
                value = require_finite_number_value(entry_map.get("value"), field=name)
            except BoundaryError:
                continue
            result[name] = CustomMetricObservation(cast(CustomMetricStatus, status), value)
        else:
            result[name] = CustomMetricObservation(cast(CustomMetricStatus, status), None)
    return MappingProxyType(result)


def validate_observation_custom_metrics(raw: object) -> None:
    """Strictly validate stored ``custom_metrics`` at the Simulation Record boundary."""
    if not isinstance(raw, Mapping):
        raise ValueError("observation custom_metrics must be a mapping")
    for name, entry in cast(Mapping[object, object], raw).items():
        if not isinstance(name, str) or not name:
            raise ValueError("custom_metrics keys must be non-empty strings")
        if not isinstance(entry, Mapping):
            raise ValueError(f"custom_metrics[{name!r}] must be a mapping")
        entry_map = cast(Mapping[object, object], entry)
        if set(entry_map) != {"status", "value"}:
            raise ValueError(f"custom_metrics[{name!r}] must have only status and value")
        status = entry_map["status"]
        if not isinstance(status, str) or status not in CUSTOM_METRIC_STATUSES:
            raise ValueError(f"custom_metrics[{name!r}] has invalid status {status!r}")
        value = entry_map["value"]
        if status in _OBSERVED_STATUSES:
            require_finite_number_value(value, field=f"custom_metrics[{name!r}].value")
        elif value is not None:
            raise ValueError(f"custom_metrics[{name!r}] value must be null for status {status!r}")
