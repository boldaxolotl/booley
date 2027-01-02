"""Registry of the metric declarations of every Flow that declares metrics."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any

from booley.flows import fpga
from booley.flows.fpga.metrics import FPGA_METRIC_DECLARATIONS
from booley.flows.fpga.metrics import report_metric_values as _fpga_values
from booley.flows.lint.flow import LINT_METRIC_DECLARATIONS
from booley.flows.metric_declarations import (
    FlowMetricValues,
    FlowSetting,
    MetricDeclaration,
    MetricsUnavailable,
    metrics_by_target,
)
from booley.flows.mutation.metrics import MUTATION_METRIC_DECLARATIONS, MUTATION_SETTINGS
from booley.flows.sim.custom_metrics import CustomSimMetric, custom_metric_declarations
from booley.flows.sim.metrics import (
    COVERAGE_METRIC_DECLARATIONS,
    COVERAGE_METRIC_NAMES,
    SIM_METRIC_DECLARATIONS,
    simulation_report_metric_values,
)
from booley.flows.synth.flow import SYNTH_METRIC_DECLARATIONS
from booley.flows.synth.flow import report_metric_values as _synth_values
from booley.targets.domain import TargetHandle

# The Flow's ``metrics.toml`` table name -> its declarations. Elaboration Check has no table.
_DECLARATIONS_BY_FLOW: dict[str, tuple[MetricDeclaration, ...]] = {
    "lint": LINT_METRIC_DECLARATIONS,
    "sim": SIM_METRIC_DECLARATIONS,
    "coverage": COVERAGE_METRIC_DECLARATIONS,
    "synth": SYNTH_METRIC_DECLARATIONS,
    "fpga": FPGA_METRIC_DECLARATIONS,
    "mutation": MUTATION_METRIC_DECLARATIONS,
}
# The Flow's integer settings a ``metrics.toml`` table may set.
_SETTINGS_BY_FLOW: dict[str, tuple[FlowSetting, ...]] = {"mutation": MUTATION_SETTINGS}
# Booley Flow name -> reader of its typed values from a report's ``detail``. The ``coverage``
# table has no Flow of its own: the ``sim`` reader returns a coverage run's values too.
_READERS_BY_FLOW: dict[
    str, Callable[[dict[str, Any]], Mapping[str, FlowMetricValues | MetricsUnavailable]]
] = {
    "sim": simulation_report_metric_values,
    "lint": metrics_by_target,
    "synth": _synth_values,
    "fpga": _fpga_values,
    "mutation": metrics_by_target,
}


def flows_with_metric_declarations() -> tuple[str, ...]:
    """Names of the Flows that declare metrics."""
    return tuple(_DECLARATIONS_BY_FLOW)


def flow_settings(flow: str) -> tuple[FlowSetting, ...]:
    """The integer settings a *flow* table takes besides its bounds; ``()`` for a Flow with none."""
    return _SETTINGS_BY_FLOW.get(flow, ())


def metric_declarations(
    flow: str, custom: Sequence[CustomSimMetric] = ()
) -> tuple[MetricDeclaration, ...]:
    """Return the metrics *flow* declares; raise ``LookupError`` for any other Flow.

    *custom* are the Project's custom simulation metrics; only ``sim`` takes them.
    """
    try:
        declared = _DECLARATIONS_BY_FLOW[flow]
    except KeyError:
        raise LookupError(
            f"Flow {flow!r} declares no metrics; Flows that do: {', '.join(_DECLARATIONS_BY_FLOW)}"
        ) from None
    return (*declared, *custom_metric_declarations(custom)) if flow == "sim" else declared


def table_metric_declarations(
    flow: str, custom: Sequence[CustomSimMetric] = ()
) -> tuple[MetricDeclaration, ...]:
    """The metrics a ``metrics.toml`` table of *flow* may name.

    A ``coverage`` table names coverage metrics only; its test counts belong to the ``sim`` table.
    """
    declared = metric_declarations(flow, custom)
    if flow != "coverage":
        return declared
    return tuple(item for item in declared if item.name in COVERAGE_METRIC_NAMES.values())


def unreported_metrics(flow: str, handle: TargetHandle) -> Mapping[str, str]:
    """The *flow* metrics that the EDA tool of *handle* never reports, each with the reason."""
    tool_set = fpga.target_tool_set(handle) if flow == "fpga" else None
    return tool_set.unreported_metrics if tool_set else {}


def report_metric_values(
    flow: str, detail: dict[str, Any]
) -> Mapping[str, FlowMetricValues | MetricsUnavailable]:
    """Per Target, a *flow* report's typed metric values or why it has none; ``{}`` if undeclared."""
    reader = _READERS_BY_FLOW.get(flow)
    return {} if reader is None else reader(detail)
