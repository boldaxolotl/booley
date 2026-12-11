"""FPGA implementation metrics dataclass + display / source-splitting helpers.

Leaf utilities extracted from :mod:`booley.flows.fpga.flow` (SRP, principle 8):
the normalized :class:`FpgaMetrics` record plus the metric-detail, delta,
display, source-split, and CSV helpers it depends on. No behavior
change — a pure move + re-export.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from booley.config import synth_waivers as waiver_config
from booley.core.boundary import as_dict, as_float, as_int, as_str
from booley.evidence.timing import ClockTiming, per_clock_from_json, per_clock_to_json
from booley.flows import synth_waivers
from booley.flows.edam import EdamFile
from booley.flows.metric_declarations import (
    Better,
    CostTier,
    FlowMetricValues,
    MetricDeclaration,
    MetricKind,
    MetricsUnavailable,
    metric_values,
)

# Metrics the FPGA implementation Flow declares; names are the ones ``metrics.toml`` bounds use.
# Per-clock wns_ns/whs_ns cover intra-clock paths only, unlike the design-wide fields.
_FPGA_COST_TIER = CostTier.HIGH
FPGA_METRIC_DECLARATIONS: tuple[MetricDeclaration, ...] = (
    MetricDeclaration(
        "lut_count", "LUTs", Better.LOWER, _FPGA_COST_TIER, MetricKind.PLAIN, minimum=0
    ),
    MetricDeclaration(
        "ff_count", "FFs", Better.LOWER, _FPGA_COST_TIER, MetricKind.PLAIN, minimum=0
    ),
    # Vivado reports fractional BRAM tiles (a RAMB18 is half a tile).
    MetricDeclaration(
        "bram_count", "BRAM tiles", Better.LOWER, _FPGA_COST_TIER, MetricKind.PLAIN, minimum=0
    ),
    MetricDeclaration(
        "dsp_count", "DSPs", Better.LOWER, _FPGA_COST_TIER, MetricKind.PLAIN, minimum=0
    ),
    MetricDeclaration(
        "fmax_mhz", "MHz", Better.HIGHER, _FPGA_COST_TIER, MetricKind.PER_CLOCK, minimum=0
    ),
    MetricDeclaration(
        "critical_path_ps", "ps", Better.LOWER, _FPGA_COST_TIER, MetricKind.PER_CLOCK, minimum=0
    ),
    MetricDeclaration("wns_ns", "ns", Better.HIGHER, _FPGA_COST_TIER, MetricKind.PER_CLOCK),
    MetricDeclaration("whs_ns", "ns", Better.HIGHER, _FPGA_COST_TIER, MetricKind.PER_CLOCK),
)


def _incomplete_reason(entry: object) -> str | None:
    """Why a Target's implementation run did not complete, or ``None`` when it did."""
    status = as_dict((as_dict(entry) or {}).get("status")) or {}
    reason = as_str(status.get("infra_error")) or None
    if status.get("timed_out") is True:
        text = "the FPGA implementation timed out"
        return f"{text}: {reason}" if reason else text
    if reason:
        return reason
    if (as_dict(status.get("completion")) or {}).get("route") is not True:
        return "Vivado did not complete route_design"
    return None


def report_metric_values(
    detail: dict[str, Any],
) -> dict[str, FlowMetricValues | MetricsUnavailable]:
    """Read each Target's :data:`FPGA_METRIC_DECLARATIONS` values from an aggregate *detail*.

    Reads the implementation block's per-Target ``metrics``, mirroring
    :meth:`FpgaMetrics.flow_metrics`. A Target without that block is skipped; one that
    timed out, hit an infrastructure error, or did not route is
    :class:`MetricsUnavailable` with the reason.
    """
    implementation = as_dict(detail.get("implementation")) or {}
    results = as_dict(implementation.get("results")) or {}
    values: dict[str, FlowMetricValues | MetricsUnavailable] = {}
    for target, entry in results.items():
        metrics = as_dict((as_dict(entry) or {}).get("metrics"))
        if metrics is None:
            continue
        reason = _incomplete_reason(entry)
        if reason is not None:
            values[str(target)] = MetricsUnavailable(reason)
            continue
        values[str(target)] = metric_values(
            FPGA_METRIC_DECLARATIONS,
            plain={
                "lut_count": as_int(metrics.get("lut_count")),
                "ff_count": as_int(metrics.get("ff_count")),
                "bram_count": as_float(metrics.get("bram_count")),
                "dsp_count": as_int(metrics.get("dsp_count")),
            },
            per_clock=per_clock_from_json(metrics.get("per_clock")),
        )
    return values


@dataclass
class FpgaMetrics:
    """Normalized FPGA implementation metrics for one config."""

    lut_count: int | None = None
    ff_count: int | None = None
    bram_count: float | None = None
    dsp_count: int | None = None
    wns_ns: float | None = None
    whs_ns: float | None = None
    # Per-clock timing keyed by clock name (Fmax/critical-path are inherently
    # per-clock; the old single scalars were removed). Aggregate wns_ns/whs_ns
    # above stay as honest whole-design worst-case. Empty when Vivado reported no
    # constrained clock (e.g. a purely combinational impl).
    per_clock: dict[str, ClockTiming] = field(default_factory=dict)
    elapsed_s: float = 0.0
    cached: bool = False
    cache_fingerprint: str = ""
    latches: int = 0
    comb_loops: int = 0
    multi_driven: int = 0
    #: Latches / combinational loops the design is declared to contain on
    #: purpose (``[flows.fpga].expected_latches`` / ``expected_comb_loops``).
    #: Raw counts are always reported; only the excess is critical. A judged run
    #: leaves both at 0 and never reads them.
    expected_latches: int = 0
    expected_comb_loops: int = 0
    returncode: int = 0
    route_completed: bool = False
    timed_out: bool = False
    infra_error: str = ""
    # Error tail (log/stderr) surfaced on failure so the real diagnostic reaches
    # the report instead of hiding behind the concise infra_error reason.
    failure_output: str = ""
    # Project-relative path of the persisted full run log (route reports + make
    # log/stderr), written on pass AND fail — including baseline runs, which
    # persist under the Project's baseline work root before the export is removed.
    log_path: str = ""
    # Work-dir-relative directories holding this run's artifacts (``build``,
    # ``impl``, ``synth``). The report names directories, not a file inventory
    # — see :mod:`booley.flows.artifacts`.
    dirs: dict[str, str] = field(default_factory=dict)
    #: Normalized Target recipe used for this exact implementation run.
    recipe_snapshot: dict[str, Any] = field(default_factory=dict)
    recipe_fingerprint: str = ""
    #: Provenance for the run that produced these artifacts.
    run_evidence: dict[str, Any] = field(default_factory=dict)
    #: Current run consuming a prior producer's cached artifacts.
    cache_consumer_run_id: str = ""
    #: Latch cells and loop or multiple-driver alerts traced to modules while the
    #: ``synth-waivers`` Feature Flag is on (ADR 0109). ``None`` means no complete
    #: trace (flag off, or synthesis wrote no fresh trace file); ``()`` means a
    #: trace that found nothing.
    structural_findings: tuple[synth_waivers.StructuralFinding, ...] | None = None
    #: The checkout's Synth Waivers; set only while its ``synth-waivers`` flag is on.
    synth_waivers: tuple[waiver_config.SynthWaiver, ...] | None = None

    def flow_metrics(self) -> FlowMetricValues:
        """Return this run's typed values for :data:`FPGA_METRIC_DECLARATIONS`.

        The design-wide ``wns_ns``/``whs_ns`` fields are not part of these values:
        they include inter-clock paths that the per-clock rows exclude.
        """
        return metric_values(
            FPGA_METRIC_DECLARATIONS,
            plain={
                "lut_count": self.lut_count,
                "ff_count": self.ff_count,
                "bram_count": self.bram_count,
                "dsp_count": self.dsp_count,
            },
            per_clock=self.per_clock,
        )

    @property
    def has_primary_metrics(self) -> bool:
        return self.lut_count is not None and self.ff_count is not None

    @property
    def timing_met(self) -> bool:
        return (
            self.wns_ns is not None
            and self.whs_ns is not None
            and self.wns_ns >= 0.0
            and self.whs_ns >= 0.0
        )

    @property
    def unexpected_latches(self) -> int:
        """Latches beyond the declared intentional count, or unwaived when judged."""
        return self._unexpected(
            synth_waivers.StructuralFindingKind.LATCH, self.latches - self.expected_latches
        )

    @property
    def unexpected_comb_loops(self) -> int:
        """Combinational loops beyond the declared count, or unwaived when judged."""
        return self._unexpected(
            synth_waivers.StructuralFindingKind.COMB_LOOP,
            self.comb_loops - self.expected_comb_loops,
        )

    def _unexpected(self, kind: synth_waivers.StructuralFindingKind, excess: int) -> int:
        """A judged run counts its unwaived findings of *kind* (none without a trace)."""
        if not self.judged:
            return max(0, excess)
        match = self.synth_waiver_match
        return 0 if match is None else sum(finding.kind is kind for finding in match.unwaived)

    @property
    def judged(self) -> bool:
        """Whether Synth Waivers, not the declared counts, judge latches and loops."""
        return self.synth_waivers is not None

    @property
    def synth_waiver_match(self) -> synth_waivers.SynthWaiverMatch | None:
        """The findings split by the Synth Waivers; None unless judged with a complete trace."""
        if self.synth_waivers is None or self.structural_findings is None:
            return None
        return synth_waivers.match_synth_waivers(self.synth_waivers, self.structural_findings)

    @property
    def structural_trace_complete(self) -> bool:
        """False only for a judged run whose synthesis left no complete trace."""
        return not self.judged or self.structural_findings is not None

    @property
    def has_critical(self) -> bool:
        if self.judged:
            # Each unwaived finding fails, multi-driven ones included; the DRC count
            # still fails a run whose trace named no multi-driven net.
            match = self.synth_waiver_match
            return (match is not None and bool(match.unwaived)) or self.multi_driven > 0
        return (
            self.unexpected_latches > 0 or self.unexpected_comb_loops > 0 or self.multi_driven > 0
        )

    def critical_summary(self) -> str:
        """Name each unwaived finding, or each critical count with its actual, expected, excess."""
        if self.judged:
            return self._judged_critical_summary()
        parts = []
        if self.unexpected_latches:
            parts.append(
                f"{self.latches} latches (actual={self.latches}, "
                f"expected={self.expected_latches}, excess={self.unexpected_latches})"
            )
        if self.unexpected_comb_loops:
            parts.append(
                f"{self.comb_loops} comb loops (actual={self.comb_loops}, "
                f"expected={self.expected_comb_loops}, excess={self.unexpected_comb_loops})"
            )
        if self.multi_driven:
            parts.append(f"{self.multi_driven} multi-driven")
        return ", ".join(parts)

    def _judged_critical_summary(self) -> str:
        """The unwaived findings, or the DRC count when the trace named none."""
        match = self.synth_waiver_match
        if match is not None and match.unwaived:
            return synth_waivers.unwaived_summary(match.unwaived)
        return f"{self.multi_driven} multi-driven" if self.multi_driven else ""

    @property
    def passed(self) -> bool:
        return (
            self.returncode == 0
            and not self.timed_out
            and not self.infra_error
            and self.has_primary_metrics
            and self.timing_met
            and not self.has_critical
            and self.structural_trace_complete
        )


def metrics_detail(metrics: FpgaMetrics, *, baseline: bool = False) -> dict[str, Any]:
    """Detail dict for one run's metrics; *baseline* suppresses the pointers.

    A ``--baseline`` run happens inside a throwaway commit export that is
    deleted on context exit, and its report paths were relativized against
    THAT root — so the same relative string, read back against the real
    Project Root, lands on the CURRENT run's report files. Not a dangling
    path: a silently wrong one, which would make a baseline-vs-current
    comparison read two copies of the same numbers.

    ``log_path`` for baseline runs points at the log persisted under the
    Project's baseline work root; ``dirs`` points inside the deleted export,
    so the artifact block is suppressed here instead of being filtered key by key.
    """
    pointers: dict[str, Any] = (
        {}
        if baseline
        else {
            "artifacts": {
                **({"log": metrics.log_path} if metrics.log_path else {}),
                **({"live_dirs": dict(metrics.dirs)} if metrics.dirs else {}),
            }
        }
    )
    return {
        "lut_count": metrics.lut_count,
        "ff_count": metrics.ff_count,
        "bram_count": metrics.bram_count,
        "dsp_count": metrics.dsp_count,
        "wns_ns": metrics.wns_ns,
        "whs_ns": metrics.whs_ns,
        "per_clock": per_clock_to_json(metrics.per_clock),
        "latches": metrics.latches,
        "comb_loops": metrics.comb_loops,
        "multi_driven": metrics.multi_driven,
        "elapsed_s": metrics.elapsed_s,
        "cached": metrics.cached,
        "cache_fingerprint": metrics.cache_fingerprint or None,
        "failure_output": metrics.failure_output,
        "log_path": metrics.log_path,
        # The pointers under the shared cross-Flow key, so a consumer can read
        # ``artifacts`` from any Booley Flow without a per-Flow special case.
        # ``log_path`` stays as the flat spelling of the same run.log.
        **pointers,
    }


def delta_pct(current: int | float | None, baseline: int | float | None) -> float | None:
    if current is None or baseline is None or baseline == 0:
        return None
    return ((current - baseline) / baseline) * 100.0


def first_valid_display(configs: list[str], results: dict[str, FpgaMetrics]) -> list[str]:
    for cfg in configs:
        metrics = results[cfg]
        if metrics.lut_count is not None and metrics.wns_ns is not None:
            return [f"{metrics.lut_count:,} LUTs, WNS {metrics.wns_ns:.3f} ns"]
    return []


def resolved_sources(resolved: Any) -> tuple[list[EdamFile], list[Path]]:
    """Return a resolved Target's HDL sources and include dirs for Vivado.

    Shared by the real Vivado run and the dry-run preview. Sources keep the
    Target's order and the ``file_type`` its ``.core`` declares, whatever the
    file name; each path is absolute under the FuseSoC build root.
    """
    sources = [
        EdamFile(f.absolute(resolved.build_root), f.file_type)
        for f in resolved.rtl_hdl_source_files
    ]
    return sources, list(resolved.rtl_include_dirs)


def unique_strings(values: list[Any]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for value in values:
        text = str(value)
        if text and text not in seen:
            out.append(text)
            seen.add(text)
    return out


def _split_csv(value: str) -> list[str]:
    return [part for part in value.split(",") if part]
