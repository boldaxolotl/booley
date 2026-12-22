"""AsicSynthesizeFlow — run ASIC synthesis per config with optional baseline comparison.

Wraps the Yosys synthesis flow (sv2v + Yosys + ABC) with structured reporting,
critical-condition detection, and optional delta computation against a baseline
git ref. The baseline is synthesized in a throwaway commit export (see
:mod:`booley.flows.baseline_worktree`) rather than by checking the ref out in place, so
``--baseline`` never touches the caller's working tree.

The configure half renders the scripts into the per-target build dir in-process
(:mod:`booley.flows.synth.backends.pipeline`), the Flow runs sv2v, Yosys and
OpenROAD as separate commands in that directory, and the interpret half
parses the result files they leave there.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import tempfile
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from decimal import Decimal
from pathlib import Path
from typing import Any, ClassVar

from booley.config import synth_waivers as waiver_config
from booley.config.feature_flags import feature_enabled, readable_features
from booley.core.boundary import (
    BoundaryError,
    as_dict,
    as_float,
    as_int,
    as_str,
    as_str_list,
    require_bool,
    require_positive_int,
)
from booley.core.build_paths import prepare_work_roots, work_root_for
from booley.core.directories import make_directories
from booley.core.file_hash import file_sha256_or_none
from booley.core.timefmt import format_clock, format_duration, rfc3339_from_epoch, utc_now_rfc3339
from booley.evidence.timing import (
    ClockTiming,
    make_clock_timing,
    per_clock_from_json,
    per_clock_to_json,
    worst_clock,
)
from booley.flows import synth_waivers
from booley.flows.cli_help import CliHelp
from booley.flows.eda_failures import (
    EdaFailure,
    classify_eda_failure,
    first_tool_diagnostic,
    strip_failure_markers,
)
from booley.flows.job_estimates import JobRequest
from booley.flows.job_resources import (
    SYNTH_PHASES,
    JudgedCommands,
    judged_commands,
    resolved_source_bytes,
    resource_phase,
    unjudged_commands,
)
from booley.flows.memory_admission import job_thread_count
from booley.flows.metric_declarations import (
    Better,
    CostTier,
    FlowMetricValues,
    MetricDeclaration,
    MetricKind,
    MetricsUnavailable,
    metric_values,
)
from booley.flows.plan import (
    CommandPlan,
    FlowPlan,
    WorkUnitPlan,
    WorkUnitRole,
    normalize_plan_argv,
    normalize_plan_path,
    stable_unit_id,
)
from booley.flows.reservation_phases import report_phase_end
from booley.flows.result_table import MISSING, TARGET_WIDTH, note_line, status_cell
from booley.flows.run_log import RUN_LOG_NAME, persist_run_log
from booley.flows.source_paths import ProjectSourcePaths
from booley.flows.synth import openroad_reuse, yosys_reuse
from booley.flows.synth.backends.openroad.reporting import OpenRoadResults
from booley.flows.synth.backends.pipeline import (
    READ_SLANG_LOG,
    READ_SLANG_PROBE,
    BoundaryOutcome,
    StageCommand,
    StageResults,
    Sv2vInputs,
    SynthPlan,
    missing_stage_input,
    missing_stage_output,
    read_slang_failure,
    stage_commands,
    tool_phases,
    tool_source_names,
    yosys_tmpdir,
)
from booley.flows.synth.backends.yosys.core import (
    DEFAULT_FRONTEND,
    NAND2_AREA_UM2,
    adds_slang_keep_hierarchy,
    echoed_source_lines,
    load_timing_config,
    resolve_frontend,
    structure_traces_instances,
)
from booley.flows.synth.backends.yosys.discovery import resolve_liberty_lenient
from booley.flows.synth.backends.yosys.parsing import ModuleArea
from booley.flows.synth.backends.yosys.structure import (
    STRUCTURE_ARGV,
    STRUCTURE_LOG,
    parse_structure_report,
    structure_report_name,
)
from booley.flows.synth.cli import SynthArguments
from booley.flows.synth.mode import SynthMode
from booley.flows.synth.request import SynthRequest
from booley.flows.synth.timing import DEFAULT_TIMING_REPORT_PATHS, PerClockRow, UnconstrainedTiming
from booley.flows.synth.warnings import WarningSummary
from booley.flows.terminal_progress import (
    ProgressText,
    announce_unit,
    observe_logs,
    observe_source_names,
)
from booley.flows.tool_runs import setup_runner
from booley.fusesoc import target_setup
from booley.presentation.terminal_table import render_table
from booley.runtime.commit_export import measurement_git_refusal_marker
from booley.runtime.endpoint_execution import (
    EXIT_ERROR,
    EXIT_FAILURE,
    EXIT_SUCCESS,
    EndpointOutcome,
)
from booley.runtime.platform_paths import posix_relpath
from booley.targets.catalog import TargetCatalog
from booley.targets.domain import FuseSocError, TargetHandle, TargetResolutionError
from booley.targets.flow_names import config_section

from .. import artifacts
from ..base import ChildIo, SubprocessResult
from ..baseline_worktree import BaselineWorktreeError, baseline_worktree, git_full_sha
from ..implementation_comparison import (
    ImplementationComparisonError,
    TargetPairPlan,
    baseline_execution_context,
    resolve_target_execution_ref,
)
from ..implementation_flow import ImplementationFlow
from ..implementation_publication import target_report_slug
from ..implementation_report import (
    ImplementationAggregate,
    ImplementationContext,
    ImplementationReport,
)
from ..invocation import resolve_timeout_ms
from ..run_evidence import build_flow_run_evidence
from ..target_parameters import vlogdefine_args as _vlogdefine_args
from .implementation_report import (
    build_synth_implementation_report,
    synth_metrics_from_baseline_payload,
)
from .recipe import (
    effective_synth_mode,
    resolve_synth_mode,
    sv2v_inputs,
    synthesis_recipe_snapshot,
    synthesis_recipe_snapshot_fingerprint,
    synthesis_spec,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class _PlannedSynthRecipe:
    """Resolved synthesis recipe for one planning or execution pass."""

    resolved: Any
    project_paths: ProjectSourcePaths
    #: The root the Target resolved into: scratch for a candidate plan.
    work_root: Path


@dataclass(frozen=True)
class _PreparedCandidateSynth:
    """Invocation-owned candidate FuseSoC staging prepared during planning."""

    scratch_dir: Path
    planned: _PlannedSynthRecipe
    evidence: tuple[dict[str, Any], str, dict[str, Any]] | None
    external_inputs: tuple[tuple[Path, Path, str | None], ...]


def _rebase_path(path: Path, old_root: Path, new_root: Path) -> Path:
    """Rebase *path* from *old_root* to *new_root* when it lies inside *old_root*."""
    resolved_path = path.resolve()
    resolved_old = old_root.resolve()
    if resolved_path.is_relative_to(resolved_old):
        return new_root / resolved_path.relative_to(resolved_old)
    return path


def _rebase_planned_recipe(planned: _PlannedSynthRecipe, work_root: Path) -> _PlannedSynthRecipe:
    """Return a copy of *planned* pointing at *work_root* instead of planning scratch."""
    resolved = planned.resolved
    old_root = planned.work_root
    new_build_root = _rebase_path(Path(resolved.build_root), old_root, work_root)
    new_edam_path = _rebase_path(Path(resolved.edam_path), old_root, work_root)
    rebased_resolved = replace(resolved, build_root=new_build_root, edam_path=new_edam_path)
    return replace(planned, resolved=rebased_resolved, work_root=work_root)


def _remove_path(path: Path) -> None:
    """Remove a directory, file, or symlink at *path* if present."""
    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)
    elif path.exists():
        shutil.rmtree(path)


def _external_input_digests(
    resolved: target_setup.ResolvedTarget, scratch_root: Path
) -> tuple[tuple[Path, Path, str | None], ...]:
    """Snapshot paths and digests for RTL/include/SDC inputs located outside *scratch_root*."""
    resolved_scratch = scratch_root.resolve()
    build_root = Path(resolved.build_root).resolve()
    seen: set[Path] = set()
    digests: list[tuple[Path, Path, str | None]] = []
    for item in resolved.rtl_files:
        if not (item.is_hdl or item.is_include or item.file_type == "SDC"):
            continue
        resolved_path = item.absolute(resolved.build_root)
        if resolved_path.is_relative_to(resolved_scratch):
            continue
        raw_path = Path(os.path.normpath(build_root / item.name))
        if raw_path in seen:
            continue
        seen.add(raw_path)
        digests.append((raw_path, resolved_path, file_sha256_or_none(resolved_path)))
    return tuple(digests)


def _require_external_inputs_unchanged(
    target: str, digests: Sequence[tuple[Path, Path, str | None]]
) -> None:
    """Fail closed if any unexported input changed, retargeted, or disappeared since planning."""
    for raw_path, expected_resolved, expected_digest in digests:
        current_resolved = raw_path.resolve()
        if (
            current_resolved != expected_resolved
            or file_sha256_or_none(current_resolved) != expected_digest
        ):
            raise TargetResolutionError(
                f"Target {target!r} input {raw_path} changed after planning; rerun synthesis"
            )


@dataclass(frozen=True)
class _Reuse:
    """What one stage's reuse needs after interpretation."""

    #: Set on a hit: the run whose outputs were restored.
    producer: openroad_reuse.Producer | None = None
    #: Set on a fresh run with a provable pre-run key: store under it.
    key: str | None = None
    identity: tuple[tuple[str, str], ...] | None = None
    #: The stage ran to the end: exit 0, in time, every required output.
    completed: bool = False


@dataclass(frozen=True)
class _SynthRun:
    """One run of the stages plus what stage reuse needs after interpretation."""

    result: SubprocessResult
    #: The tool last attempted or restored.
    stage: str | None = None
    #: What a check before or after a stage found missing.
    failure: EdaFailure | None = None
    #: ``(tool, index in the judged records)`` of each stage command recorded.
    started: tuple[tuple[str, int], ...] = ()
    openroad: _Reuse | None = None
    yosys: _Reuse | None = None
    #: What a complete structure check found; None when none completed.
    structural_findings: tuple[synth_waivers.StructuralFinding, ...] | None = None


@dataclass
class _StageProgress:
    """What the stages of one run have used and produced so far."""

    commands: JudgedCommands
    #: Seconds every command of the run shares.
    timeout: int
    yosys_tmp: Path
    start: float = field(default_factory=time.monotonic)
    started_unix: float = field(default_factory=time.time)
    spawned: bool = False
    results: list[SubprocessResult] = field(default_factory=list[SubprocessResult])
    started: list[tuple[str, int]] = field(default_factory=list[tuple[str, int]])
    structural_findings: tuple[synth_waivers.StructuralFinding, ...] | None = None
    yosys: _Reuse | None = None

    def budget(self) -> int:
        """The next command's timeout: the whole budget, then what is left of it."""
        if not self.spawned:
            self.spawned = True
            return self.timeout
        return max(1, int(self.timeout - (time.monotonic() - self.start)))

    def finish(
        self, stage: str, failure: EdaFailure | None = None, *, openroad: _Reuse | None = None
    ) -> _SynthRun:
        """The run ending at *stage*; a *failure* the Flow found exits 2."""
        result = _fold_stage_results(self.results, self.started_unix)
        if failure is not None:
            result = replace(result, returncode=2)
        return _SynthRun(
            result,
            stage,
            failure,
            tuple(self.started),
            openroad=openroad,
            yosys=self.yosys,
            structural_findings=self.structural_findings,
        )


def _parse_structure(
    plan: SynthPlan, report: Path
) -> tuple[synth_waivers.StructuralFinding, ...] | None:
    """The findings of *report*, a structure check's output; None unless it completed."""
    return parse_structure_report(
        report.read_text(encoding="utf-8", errors="replace"),
        frontend=plan.spec.frontend,
        top=plan.spec.design_name,
        flatten=plan.spec.flatten,
        traced=structure_traces_instances(plan.spec),
    )


def _fold_stage_results(
    results: Sequence[SubprocessResult], started_unix: float
) -> SubprocessResult:
    """One result for a run: the last command's exit over the whole run's span."""
    if not results:
        return SubprocessResult(dispatched_unix=started_unix)
    peaks = [r.peak_rss_mb for r in results if r.peak_rss_mb is not None]
    return replace(
        results[-1],
        duration_s=sum(r.duration_s for r in results),
        # The first stage's dispatch time keeps its artifacts fresh for the stale guard.
        dispatched_unix=results[0].dispatched_unix,
        peak_rss_mb=max(peaks) if peaks else None,
    )


def synth_target_report_slug(target: str) -> str:
    """Filesystem-safe, collision-resistant name for one Target selector."""
    return target_report_slug(target)


def _load_flow_config(work_dir: Path) -> dict[str, Any]:
    """Read the ``[flows.synth]`` runtime-policy section."""
    try:
        from booley.runtime.shared_infra import load_rtl_config

        cfg = load_rtl_config(work_dir) or {}
    except Exception:  # noqa: BLE001 — best-effort config read; any failure degrades to empty knobs
        cfg = {}
    flows = cfg.get("flows", {})
    return config_section(flows, "synth") if isinstance(flows, dict) else {}


def _resolve_synth_timeout_ms(work_dir: Path | None, requested: Any = None) -> int:
    """Resolve the per-target synthesis budget for MCP and Flow callers."""
    return resolve_timeout_ms("synth", work_dir, requested)


def _fail_on_timing_violation(work_dir: Path) -> bool:
    """``[flows.synth].fail_on_timing_violation`` — timing gates the exit code.

    Default **false**, preserving the historical policy: negative slack prints
    ``RESULT: WARN -- timing VIOLATED`` and exits 0, because synthesis (a
    structural pass over the RTL) succeeded and the constraints are frequently
    a placeholder the project has not tuned yet. But an rc-only consumer — a
    ticket gate, a CI step, a review agent reading exit codes — then reads a
    -2.633 ns design as success (ravenoc F-37). A project that has real
    constraints flips this to ``true`` and a violated path becomes exit 1.

    Raises ``BoundaryError`` on a non-bool value: silently ignoring a
    ``fail_on_timing_violation = "yes"`` would leave the gate the author asked
    for quietly disarmed.
    """
    return require_bool(
        _load_flow_config(work_dir),
        "fail_on_timing_violation",
        default=False,
        field="[flows.synth] 'fail_on_timing_violation'",
    )


def _timing_report_paths(work_dir: Path) -> int | None:
    """``[flows.synth].timing_report_paths`` — worst setup and hold paths per timing report.

    ``None`` when unset, so the backend default applies. The count is a
    report-size policy, not a recipe input: it must not enter the recipe
    fingerprint, which is why it lives here and not in a Target's
    ``advanced_settings_openroad``.

    Raises ``BoundaryError`` on anything but an integer of at least 1.
    """
    raw = _load_flow_config(work_dir).get("timing_report_paths")
    if raw is None:
        return None
    return require_positive_int(raw, field="[flows.synth] 'timing_report_paths'")


# Standard-cell NAND2_X1 equivalent conversion for Nangate.
# 1 GE is one NAND2_X1 cell; 1 kGE is 1000 NAND2_X1 cells.
KGE_DIVISOR = NAND2_AREA_UM2 * 1000.0
# Rows of the per-module area note a kept-hierarchy run prints.
_AREA_ROWS = 10


# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------


# Metrics the synthesis Flow declares; names are the ones ``metrics.toml`` bounds use.
# area_um2/area_kge/cell_count are the mapped netlist in logical mode and the placed netlist
# after repair in OpenROAD modes.
_SYNTH_COST_TIER = CostTier.HIGH
SYNTH_METRIC_DECLARATIONS: tuple[MetricDeclaration, ...] = (
    MetricDeclaration(
        "area_um2", "μm²", Better.LOWER, _SYNTH_COST_TIER, MetricKind.PLAIN, minimum=0
    ),
    MetricDeclaration(
        "area_kge", "kGE", Better.LOWER, _SYNTH_COST_TIER, MetricKind.PLAIN, minimum=0
    ),
    MetricDeclaration(
        "cell_count", "cells", Better.LOWER, _SYNTH_COST_TIER, MetricKind.PLAIN, minimum=0
    ),
    MetricDeclaration(
        "reg2reg_fmax_mhz", "MHz", Better.HIGHER, _SYNTH_COST_TIER, MetricKind.PLAIN, minimum=0
    ),
    MetricDeclaration(
        "fmax_mhz", "MHz", Better.HIGHER, _SYNTH_COST_TIER, MetricKind.PER_CLOCK, minimum=0
    ),
    MetricDeclaration(
        "critical_path_ps", "ps", Better.LOWER, _SYNTH_COST_TIER, MetricKind.PER_CLOCK, minimum=0
    ),
    MetricDeclaration("wns_ns", "ns", Better.HIGHER, _SYNTH_COST_TIER, MetricKind.PER_CLOCK),
    MetricDeclaration("whs_ns", "ns", Better.HIGHER, _SYNTH_COST_TIER, MetricKind.PER_CLOCK),
)


@dataclass
class SynthMetrics:
    """Parsed synthesis metrics for a single config run."""

    area_um2: float | None = None
    # Provenance for the canonical area selected by ``synth_mode``.
    area_source: str = ""
    area_kge: float | None = None
    cells: int | None = None
    # Provenance for ``cells``, like ``area_source``.
    cell_count_source: str = ""
    wire_count: int = 0
    process_count: int = 0
    # Worst setup slack in ns from OpenROAD's embedded STA (negative == timing VIOLATED). The
    # honest whole-design aggregate worst — kept as a scalar (unlike Fmax/critical
    # path, which are per-clock below) so the report can flag violations without
    # re-deriving them from the period. Named ``wns_ns`` to match fpga_impl's
    # aggregate-setup-slack field (the two Flows' output schemas are kept
    # consistent); the per-clock breakdown carries its own ``wns_ns`` too.
    wns_ns: float | None = None
    # Per-clock timing keyed by clock name. Fmax and critical-path delay are
    # inherently per-clock, so the old single ``critical_path_ps``/``fmax_mhz``
    # scalars were removed in favour of this map (one entry per ``create_clock``;
    # a single-clock design has exactly one). Empty when STA reported no clock.
    per_clock: dict[str, ClockTiming] = field(default_factory=dict)
    # Public synthesis intent. None only for synthetic/unit-test metrics that
    # did not pass through the configured seam.
    synth_mode: SynthMode | None = None
    # Logical-mode frequency estimate derived from ABC's final liberty-mapped
    # combinational delay. This is not STA: placement, wiring, clock-to-Q, and
    # setup time are absent, so it is deliberately separate from ``per_clock``
    # and must never participate in timing thresholds.
    estimated_fmax_mhz: float | None = None
    # Worst register-to-register (internal) setup slack + Fmax from STA. Reported
    # alongside the overall worst path because a non-zero set_input/output_delay
    # budget lets an I/O path dominate the overall worst path and hide the true
    # reg->reg critical path. None when STA emitted no reg->reg marker (e.g. a
    # purely combinational design).
    reg2reg_slack_ns: float | None = None
    reg2reg_fmax_mhz: float | None = None
    # What the authored SDC leaves untimed. None when no check ran (logical mode,
    # or OpenROAD did not reach it); zero counts mean it ran and found nothing.
    unconstrained: UnconstrainedTiming | None = None
    elapsed_s: float = 0.0
    latches: int = 0
    latch_types: dict[str, int] | None = None
    comb_loops: int = 0
    multi_driven: int = 0
    warning_summary: WarningSummary = field(default_factory=WarningSummary)
    returncode: int = 0
    timed_out: bool = False
    # Terminal classification is deliberately separate from returncode: make
    # commonly collapses a child rc137 into rc2, and a timeout may leave valid
    # intermediate area/stat artifacts behind.
    termination: str = "completed"
    yosys_complete: bool = True
    timing_complete: bool = True
    structural_checks_complete: bool = True
    ppa_complete: bool = True
    peak_rss_mb: float | None = None
    infra_error: str = ""
    # Error tail of the synth output when a builtin run fails
    # without metrics. Surfaced so the real diagnostic (missing EDA tool,
    # unresolved liberty, a yosys/sv2v error out of the stage logs, ...)
    # reaches the report instead of being swallowed behind a generic
    # "no metrics" line.
    failure_output: str = ""
    # Project-relative path of the persisted full synth output (run.log in the
    # per-target Edalize work dir), written on pass AND fail. Empty when the
    # run never produced output to persist (e.g. resolution failure).
    log_path: str = ""
    #: Work-dir-relative directories holding this run's artifacts (``build``,
    #: ``timing``). The report names directories, not a file inventory — see
    #: :mod:`booley.flows.artifacts`.
    dirs: dict[str, str] = field(default_factory=dict)
    #: Normalized Target recipe used for this exact run. Kept with the metrics
    #: so a baseline pass cannot be overwritten by the later current pass.
    recipe_snapshot: dict[str, Any] = field(default_factory=dict)
    recipe_fingerprint: str = ""
    run_evidence: dict[str, Any] = field(default_factory=dict)
    #: Set only when OpenROAD was reused: ``producer_run_id`` and
    #: ``producer_started_at`` (UTC RFC 3339) of the run that produced its outputs.
    openroad_reuse: dict[str, str] | None = None
    #: Set only when Yosys was reused: the same two keys as ``openroad_reuse``.
    yosys_reuse: dict[str, str] | None = None
    #: Latches, loops and multi-driven nets per module definition, before
    #: optimization; None without a complete structure check.
    structural_findings: tuple[synth_waivers.StructuralFinding, ...] | None = None
    #: The Project's Synth Waivers; None for metrics rebuilt from a stored baseline
    #: (raw counts judge it) or for an infrastructure error.
    synth_waivers: tuple[waiver_config.SynthWaiver, ...] | None = None
    #: Pre-placement Yosys mapped area per definition of a kept-hierarchy run,
    #: largest first. Text only: the JSON report does not carry it.
    area_by_module: tuple[ModuleArea, ...] | None = None

    def __post_init__(self) -> None:
        """Normalize string-compatible construction at the metrics interface."""
        if isinstance(self.synth_mode, str):
            self.synth_mode = SynthMode(self.synth_mode)

    def flow_metrics(self) -> FlowMetricValues:
        """Return this run's typed values for :data:`SYNTH_METRIC_DECLARATIONS`."""
        return metric_values(
            SYNTH_METRIC_DECLARATIONS,
            plain={
                "area_um2": self.area_um2,
                "area_kge": self.area_kge,
                "cell_count": self.cells,
                "reg2reg_fmax_mhz": self.reg2reg_fmax_mhz,
            },
            per_clock=self.per_clock,
        )

    def qor_detail(self) -> dict[str, Any]:
        """Return the canonical QoR fields shared by every report surface."""
        detail: dict[str, Any] = {
            "area_um2": self.area_um2,
            "area_source": self.area_source,
            "area_kge": self.area_kge,
            "cell_count": self.cells,
            "cell_count_source": self.cell_count_source,
            "wire_count": self.wire_count,
            "synth_mode": self.synth_mode.value if self.synth_mode else "",
            "per_clock": per_clock_to_json(self.per_clock),
            "wns_ns": self.wns_ns,
            "whs_ns": _worst_hold_slack_ns(self),
            "reg2reg_slack_ns": self.reg2reg_slack_ns,
            "reg2reg_fmax_mhz": self.reg2reg_fmax_mhz,
        }
        if self.estimated_fmax_mhz is not None:
            detail["estimated_fmax_mhz"] = self.estimated_fmax_mhz
        return detail

    def status_detail(self) -> dict[str, Any]:
        """Return completion and terminal-state fields shared by reports."""
        return {
            "passed": self.passed,
            "returncode": self.returncode,
            "timed_out": self.timed_out,
            "termination": self.termination,
            "infra_error": self.infra_error,
            "has_metrics": self.has_metrics,
            "yosys_complete": self.yosys_complete,
            "timing_complete": self.timing_complete,
            "structural_checks_complete": self.structural_checks_complete,
            "ppa_complete": self.ppa_complete,
            "peak_rss_mb": self.peak_rss_mb,
        }

    def structural_detail(self) -> dict[str, Any]:
        """Return canonical structural-check counts and verdict."""
        return {
            "has_critical": self.has_critical,
            "latches": self.latches,
            "unexpected_latches": self.unexpected_latches,
            "comb_loops": self.comb_loops,
            "unexpected_comb_loops": self.unexpected_comb_loops,
            "multi_driven": self.multi_driven,
            "warning_summary": self.warning_summary.to_detail(),
        }

    def warning_detail(self) -> dict[str, Any]:
        """Return warning evidence shared by legacy report surfaces."""
        return {
            "total_warnings": self.warning_summary.total_warnings,
            "warning_summary": self.warning_summary.to_detail(),
        }

    @property
    def has_timing_evidence(self) -> bool:
        """Whether OpenROAD surfaced at least one numeric timing result."""
        scalar_evidence = (self.wns_ns, self.reg2reg_slack_ns, self.reg2reg_fmax_mhz)
        if any(value is not None for value in scalar_evidence):
            return True
        return any(
            timing.wns_ns is not None or timing.whs_ns is not None
            for timing in self.per_clock.values()
        )

    @property
    def unexpected_latches(self) -> int:
        """Latches no Synth Waiver accepts; every latch without a waiver match."""
        return self._unexpected(synth_waivers.StructuralFindingKind.LATCH, self.latches)

    @property
    def unexpected_comb_loops(self) -> int:
        """Combinational loops no Synth Waiver accepts; every loop without a waiver match."""
        return self._unexpected(synth_waivers.StructuralFindingKind.COMB_LOOP, self.comb_loops)

    def _unexpected(self, kind: synth_waivers.StructuralFindingKind, raw: int) -> int:
        """The unwaived findings of *kind*; the raw count when nothing was matched."""
        match = self.synth_waiver_match
        if match is None:
            return raw
        return sum(finding.kind is kind for finding in match.unwaived)

    @property
    def judged(self) -> bool:
        """Whether Synth Waivers judge latches and loops; false for a stored baseline or an infrastructure error."""
        return self.synth_waivers is not None

    @property
    def synth_waiver_match(self) -> synth_waivers.SynthWaiverMatch | None:
        """The findings split by the Synth Waivers; None unless judged and checked."""
        if self.synth_waivers is None or self.structural_findings is None:
            return None
        return synth_waivers.match_synth_waivers(self.synth_waivers, self.structural_findings)

    @property
    def has_critical(self) -> bool:
        match = self.synth_waiver_match
        if self.judged:
            # Each unwaived finding fails, multi-driven ones included, removed or not.
            structure = match is not None and bool(match.unwaived)
        else:
            structure = self.unexpected_latches > 0 or self.unexpected_comb_loops > 0
        return self.structural_checks_complete and (
            structure or self.multi_driven > 0 or self.process_count > 0
        )

    @property
    def has_metrics(self) -> bool:
        """True when synthesis produced enough data to be actionable."""
        return self.cells is not None or self.area_um2 is not None

    @property
    def passed(self) -> bool:
        """True only when the EDA tool exited cleanly and produced usable metrics."""
        return (
            self.returncode == 0
            and not self.timed_out
            and self.ppa_complete
            and self.structural_checks_complete
            and not self.has_critical
        )

    def failure_reason(self) -> str:
        """One-line cause of a failed run, as the implementation report and RESULT line name it."""
        if self.timed_out:
            return "timeout"
        killed = {"oom": "OOM", "resource_killed": "resource-killed"}
        if self.termination in killed:
            return killed[self.termination]
        if self.termination == "design_failure":
            return _design_failure_reason(self)
        if self.returncode != 0:
            return f"rc={self.returncode}" + ("" if self.has_metrics else ", no metrics")
        if not self.has_metrics:
            return "no metrics"
        return self._check_reason()

    def _check_reason(self) -> str:
        """Why a run that produced metrics failed its checks."""
        if self.has_critical:
            return "critical conditions"
        if self.judged and self.structural_findings is None:
            return "structure check did not complete"
        return "failed"


# ---------------------------------------------------------------------------
# Parsing helpers
# ---------------------------------------------------------------------------


def _per_clock_timing(rows: Mapping[str, PerClockRow]) -> dict[str, ClockTiming]:
    """Build the per-clock timing map from the ``STA_PERCLOCK`` rows.

    Each clock's ``critical_path_ps``/``fmax_mhz`` is derived from its period and
    worst setup slack by the shared :mod:`booley.evidence.timing` helper, so
    the STA and Vivado flows share one ns→ps→MHz derivation, but only when
    that worst path is launched by the same clock. A path launched by another
    clock is not timed against this clock's period, so the row keeps its
    slacks and has no critical path or Fmax. ``critical_path_ps``
    intentionally means STA timing — ABC ``delay =`` mapper estimates are never
    a source here.
    """
    per_clock: dict[str, ClockTiming] = {}
    for name, row in rows.items():
        if row.setup_same_clock:
            per_clock[name] = make_clock_timing(name, row.period_ns, row.wns_ns, row.whs_ns)
        else:
            per_clock[name] = ClockTiming(
                clock=name,
                period_ns=row.period_ns,
                wns_ns=row.wns_ns,
                whs_ns=row.whs_ns,
                critical_path_ps=None,
                fmax_mhz=None,
            )
    return per_clock


# Tolerance (ns) for the overall-vs-reg2reg slack comparison below. The two
# numbers come from separate STA queries printed at 6-decimal precision; a gap
# smaller than this is noise, not a distinct I/O path.
_IO_BOUND_SLACK_EPS_NS = 1e-3


def _is_io_bound_critical(metrics: SynthMetrics) -> bool:
    """True when the design's binding (worst) timing path is I/O-bound.

    The *overall* worst path is the single most-negative-slack path in the
    design; the *reg2reg* group is the worst path constrained to register
    endpoints on both ends. When the overall worst slack is strictly worse than
    the reg2reg worst slack, the binding path is NOT a reg->reg path — it starts
    at an input port or ends at an output port (in->reg, reg->out, or a pure
    in->out feedthrough).

    That matters because an I/O path's slack depends on the external delays the
    Target's SDC declares for that port, so the fix is there: a realistic
    ``set_input_delay`` / ``set_output_delay``, or ``set_false_path`` for a port
    that should not be timed. (SETUP-28)
    """
    worst = metrics.wns_ns
    r2r = metrics.reg2reg_slack_ns
    if worst is None or r2r is None:
        return False
    return worst < r2r - _IO_BOUND_SLACK_EPS_NS


def _worst_critical_path_ps(metrics: SynthMetrics) -> float | None:
    """Timing-worst clock's critical path (ps) for one-number display/deltas.

    A representative scalar for the summary line and area/timing delta only —
    never a stored metric (Fmax/critical-path are per-clock; that is the whole
    point of :attr:`SynthMetrics.per_clock`). ``None`` when no clock has timing.
    """
    worst = worst_clock(metrics.per_clock)
    return worst.critical_path_ps if worst else None


def _worst_hold_slack_ns(metrics: SynthMetrics) -> float | None:
    """Most pessimistic per-clock hold slack, or ``None`` when unavailable."""
    slacks = [row.whs_ns for row in metrics.per_clock.values() if row.whs_ns is not None]
    return min(slacks) if slacks else None


def _cell_count(
    mode: SynthMode, openroad: OpenRoadResults | None, yosys_cells: int | None
) -> tuple[int | None, str]:
    """Return the canonical cell count and its provenance for ``mode``.

    OpenROAD modes use the placed netlist's instance count; a run that never
    reached the final report, and logical mode, use the mapped Yosys count.
    """
    if mode.runs_openroad and openroad is not None and openroad.instance_count is not None:
        return openroad.instance_count, SynthMode.PHYSICAL.area_source
    if yosys_cells is None:
        return None, ""
    return yosys_cells, SynthMode.LOGICAL.area_source


def _latch_diagnostic(metrics: SynthMetrics) -> str:
    """Bounded structural evidence shared by console and diagnostic excerpts."""
    types = (
        ", ".join(f"{cell}={count}" for cell, count in sorted(metrics.latch_types.items()))
        if metrics.latch_types is not None
        else "unavailable"
    )
    return f"{metrics.latches} latches (types: {types or 'none'})"


def _comb_loop_diagnostic(metrics: SynthMetrics) -> str:
    """The combinational loop count for console and excerpts."""
    return f"{metrics.comb_loops} comb loops"


def _critical_diagnostic(metrics: SynthMetrics) -> str:
    """Name each unwaived finding, or each raw count of an unjudged stored baseline."""
    match = metrics.synth_waiver_match
    if match is not None and match.unwaived:
        return synth_waivers.unwaived_summary(match.unwaived)
    parts = []
    if metrics.unexpected_latches and not metrics.judged:
        parts.append(_latch_diagnostic(metrics))
    if metrics.unexpected_comb_loops and not metrics.judged:
        parts.append(_comb_loop_diagnostic(metrics))
    return "; ".join(parts) or "critical structural conditions"


# Header prepended to a design diagnostic when the tool exited 0 but its log
# still reported an error; it describes the exit code, not the design problem.
_EXIT_ZERO_ERROR_HEADER = "ERROR: synthesis log reports an error despite exit 0:"


def _design_failure_reason(metrics: SynthMetrics) -> str:
    """Keep the rejected generic master distinct from allowed latch evidence."""
    if "unmapped generic cell:" in metrics.failure_output:
        reason = "unmapped generic cell"
        return f"{reason}; {_latch_diagnostic(metrics)}" if metrics.latches else reason
    match = metrics.synth_waiver_match
    if match is not None and match.unwaived:
        return synth_waivers.unwaived_summary(match.unwaived)
    loops = metrics.unexpected_comb_loops and not metrics.judged
    if metrics.latches or loops:
        return "; ".join(
            part
            for part in (
                _latch_diagnostic(metrics) if metrics.latches else "",
                _comb_loop_diagnostic(metrics) if loops else "",
            )
            if part
        )
    if "unmapped latch:" in metrics.failure_output:
        return "unmapped latch"
    # The exit-0 header names the exit code, not the design problem: skip it.
    lines = [
        line.strip()
        for line in metrics.failure_output.splitlines()
        if line.strip() and line.strip() != _EXIT_ZERO_ERROR_HEADER
    ]
    # A short Yosys run's excerpt starts with its banner: name the tool's error line,
    # never an echoed source line (an RTL comment may read ``ERROR: ...``).
    echoed = echoed_source_lines(lines)
    candidates = "\n".join(line for index, line in enumerate(lines) if index not in echoed)
    return first_tool_diagnostic(candidates, default=lines[0] if lines else "design failure")


def _stage_metrics(results: StageResults, elapsed_s: float, mode: SynthMode) -> SynthMetrics:
    """Build the metrics of one run from its parsed stage result files.

    Loop and multi-driven counts come later, from the completed structural checks.
    """
    stat, openroad = results.stat, results.openroad
    cells, cell_count_source = _cell_count(mode, openroad, stat.cells)
    estimated_fmax_mhz = None
    if mode.runs_openroad:
        area_um2 = openroad.area_um2 if openroad else None
    else:
        area_um2 = stat.area_um2
        if results.abc_delay_ps:
            estimated_fmax_mhz = 1_000_000.0 / results.abc_delay_ps
    inventory = stat.latch_types if stat.section is not None else None
    return SynthMetrics(
        area_um2=area_um2,
        area_source=mode.area_source if area_um2 is not None else "",
        area_kge=area_um2 / KGE_DIVISOR if area_um2 is not None else None,
        cells=cells,
        cell_count_source=cell_count_source,
        wire_count=stat.wires,
        process_count=stat.processes,
        wns_ns=openroad.worst_slack_ns if openroad else None,
        per_clock=_per_clock_timing(openroad.per_clock) if openroad else {},
        estimated_fmax_mhz=estimated_fmax_mhz,
        reg2reg_slack_ns=openroad.reg2reg_slack_ns if openroad else None,
        reg2reg_fmax_mhz=openroad.reg2reg_fmax_mhz if openroad else None,
        unconstrained=openroad.unconstrained if openroad else None,
        synth_mode=mode,
        elapsed_s=elapsed_s,
        latches=results.latch_mentions if inventory is None else sum(inventory.values()),
        latch_types=inventory,
        area_by_module=results.area_by_module,
    )


_RESOURCE_KILL_RE = re.compile(
    r"(?:\b(?:exit|code|error)\s*137\b|\breturncode\s*[=:]\s*137\b|^\s*(?:/bin/(?:ba)?sh:[^\n]*Killed(?:\s|$)|[0-9]+\s+Killed(?:\s|$)|Killed\s*$))",
    re.IGNORECASE | re.MULTILINE,
)
_INPUT_ERROR_RE = re.compile(r"BOOLEY_INPUT_ERROR:\s*([^\r\n]+)")


def _termination_reason(result: SubprocessResult, output: str) -> str:
    """Classify the boundary's terminal state without overclaiming OOM."""
    if result.timed_out:
        return "timeout"
    if result.returncode == 0:
        return "completed"
    if result.oom_blamed:
        return "oom"
    if result.returncode in {-9, 137} or _RESOURCE_KILL_RE.search(output):
        return "resource_killed"
    if result.returncode == -1:
        return "infrastructure_error"
    return "eda_tool_failure"


def _infra_metrics(message: str) -> SynthMetrics:
    """Build an explicitly incomplete result for pre-boundary failures."""
    return SynthMetrics(
        returncode=2,
        infra_error=message,
        termination="infrastructure_error",
        yosys_complete=False,
        timing_complete=False,
        structural_checks_complete=False,
        ppa_complete=False,
    )


# ---------------------------------------------------------------------------
# Report helpers
# ---------------------------------------------------------------------------


def _result_line(
    failed: list[str],
    violated: list[str],
    eda_warnings: list[str] | None = None,
    exit_code: int | None = None,
) -> str:
    """The single ``RESULT:`` headline, in strict severity order.

    The canonical aggregate determines ERROR versus FAIL, which outrank WARN.
    Warnings exit 0 unless timing violations are explicitly configured fatal.
    """
    if failed or exit_code in {EXIT_FAILURE, EXIT_ERROR}:
        reasons = failed or [
            "aggregate infrastructure error"
            if exit_code == EXIT_ERROR
            else "aggregate design failure"
        ]
        return (
            "RESULT: ERROR — " + "; ".join(reasons)
            if exit_code == EXIT_ERROR
            else f"RESULT: FAIL ({'; '.join(reasons)})"
        )
    if violated:
        # Structurally clean but timing is VIOLATED. Exit stays 0 by default
        # (timing does not gate synthesis), yet the user must clearly see it.
        timing = f"timing VIOLATED ({'; '.join(violated)})"
        if eda_warnings:
            return f"RESULT: WARN -- {timing}; {'; '.join(eda_warnings)}"
        return f"RESULT: WARN -- {timing}"
    if eda_warnings:
        return f"RESULT: WARN -- {'; '.join(eda_warnings)}"
    return "RESULT: PASS"


def _first_valid_display(
    targets: list[str], current_results: dict[str, SynthMetrics]
) -> list[str]:
    """Build concise display line from the first target with valid metrics."""
    for tgt in targets:
        cur = current_results[tgt]
        critical_path_ps = _worst_critical_path_ps(cur)
        if cur.cells is not None and cur.synth_mode is SynthMode.LOGICAL:
            return [f"{cur.cells:,} cells, logical area only"]
        if cur.cells is not None and critical_path_ps is not None:
            return [f"{cur.cells:,} cells, {critical_path_ps:.0f}ps"]
    return []


_BASELINE_DETAIL_FIELDS = (
    "area_um2",
    "area_source",
    "area_kge",
    "cell_count",
    "cell_count_source",
    "wire_count",
    "per_clock",
    "estimated_fmax_mhz",
)
_REPORT_QOR_FIELDS = (
    "area_kge",
    "area_um2",
    "area_source",
    "cell_count",
    "cell_count_source",
    "synth_mode",
    "per_clock",
    "estimated_fmax_mhz",
    "wns_ns",
    "whs_ns",
    "reg2reg_slack_ns",
    "reg2reg_fmax_mhz",
)
_REPORT_BASELINE_FIELDS = (
    "area_kge",
    "area_um2",
    "area_source",
    "synth_mode",
    "cell_count",
    "cell_count_source",
    "per_clock",
    "estimated_fmax_mhz",
)


def _select_present(detail: dict[str, Any], fields: tuple[str, ...]) -> dict[str, Any]:
    """Select named fields, retaining explicit None values when present."""
    return {name: detail[name] for name in fields if name in detail}


def _report_qor_detail(metrics: SynthMetrics) -> dict[str, Any]:
    """Return canonical QoR fields with absent optional timing values omitted."""
    detail = _select_present(metrics.qor_detail(), _REPORT_QOR_FIELDS)
    optional = {"estimated_fmax_mhz", "wns_ns", "whs_ns", "reg2reg_slack_ns", "reg2reg_fmax_mhz"}
    return {
        name: value for name, value in detail.items() if name not in optional or value is not None
    }


def _baseline_report_detail(
    metrics: SynthMetrics,
    baseline_ref: str,
    *,
    reused: bool = False,
    measurement_run_id: str | None = None,
) -> dict[str, Any]:
    """Return the baseline subset used by per-target JSON reports."""
    return {
        "ref": baseline_ref,
        "reused": reused,
        "measurement_run_id": measurement_run_id,
        **_select_present(metrics.qor_detail(), _REPORT_BASELINE_FIELDS),
        **metrics.warning_detail(),
    }


def _add_report_deltas(
    report: dict[str, Any], current: SynthMetrics, baseline: SynthMetrics, compute_delta: Any
) -> None:
    """Add meaningful area and timing deltas to a per-target report."""
    area_delta = compute_delta(current.area_kge, baseline.area_kge)
    timing_delta = compute_delta(
        _worst_critical_path_ps(current), _worst_critical_path_ps(baseline)
    )
    if area_delta is not None:
        report["delta_pct"] = round(area_delta, 1)
    if timing_delta is not None:
        report["timing_delta_pct"] = round(timing_delta, 1)


def _target_summary(metrics: SynthMetrics, baseline: SynthMetrics | None = None) -> dict[str, Any]:
    """QoR + verdict for one target, as carried in the aggregate detail."""
    summary: dict[str, Any] = {
        **metrics.status_detail(),
        **metrics.qor_detail(),
        "has_critical": metrics.has_critical,
        "unexpected_latches": metrics.unexpected_latches,
        "comb_loops": metrics.comb_loops,
        "unexpected_comb_loops": metrics.unexpected_comb_loops,
        "multi_driven": metrics.multi_driven,
        **metrics.warning_detail(),
        # The aggregate detail is what reaches the agent as MCP
        # structuredContent, so the pointers ride along with the numbers.
        "artifacts": {
            **({"log": metrics.log_path} if metrics.log_path else {}),
            **({"live_dirs": dict(metrics.dirs)} if metrics.dirs else {}),
        },
    }
    if metrics.unconstrained is not None:
        summary["unconstrained"] = metrics.unconstrained.to_detail()
    if metrics.yosys_reuse:
        summary["yosys_reuse"] = dict(metrics.yosys_reuse)
    if metrics.openroad_reuse:
        summary["openroad_reuse"] = dict(metrics.openroad_reuse)
    if baseline is not None:
        summary["baseline_metrics"] = {
            "passed": baseline.passed,
            "returncode": baseline.returncode,
            "infra_error": baseline.infra_error,
            "ppa_complete": baseline.ppa_complete,
            **_select_present(baseline.qor_detail(), _BASELINE_DETAIL_FIELDS),
            **baseline.warning_detail(),
        }
    return summary


def _aggregate_detail(
    targets: list[str],
    current_results: dict[str, SynthMetrics],
    baseline_results: dict[str, SynthMetrics] | None = None,
    baseline_sha: str | None = None,
    *,
    baseline_reused: bool = False,
    baseline_measurement_run_id: str | None = None,
) -> dict[str, Any]:
    """Detail for the run-level ``asic_synthesize.json`` (SETUP-F-29b).

    A consumer that reads the Flow's own report file (the MCP poll path, triage)
    needs the QoR behind a verdict, not only the verdict. Mirror the per-target
    summaries here, keyed by target,
    with an explicit ``targets`` list so the run's scope is readable even when
    a target produced no metrics at all.
    """
    baseline_results = baseline_results or {}
    current_passed = all(current_results[t].passed for t in targets) if targets else False
    baseline_infra = any(metrics.infra_error for metrics in baseline_results.values())
    detail: dict[str, Any] = {
        "targets": list(targets),
        "passed": current_passed and not baseline_infra,
    }
    for tgt in targets:
        detail[tgt] = _target_summary(current_results[tgt], baseline_results.get(tgt))
    if baseline_sha:
        detail["baseline_ref"] = baseline_sha
        detail["baseline_reused"] = baseline_reused
        detail["baseline_measurement_run_id"] = baseline_measurement_run_id
    return detail


def _incomplete_reason(summary: dict[str, Any]) -> str | None:
    """Why a Target summary's run did not complete, or ``None`` when it did.

    A summary without ``ppa_complete`` is not a completed run: the reader fails closed.
    """
    if infra_error := as_str(summary.get("infra_error")):
        return infra_error
    if summary.get("ppa_complete") is not True:
        termination = as_str(summary.get("termination"))
        return (
            f"the synthesis run did not complete{f' ({termination})' if termination else ''}; "
            "its partial numbers are not final QoR"
        )
    return None


def report_metric_values(
    detail: dict[str, Any],
) -> dict[str, FlowMetricValues | MetricsUnavailable]:
    """Read each Target's :data:`SYNTH_METRIC_DECLARATIONS` values from an aggregate *detail*.

    The inverse of :func:`_aggregate_detail`. A Target whose summary is missing or
    malformed is skipped: judging an absent measurement belongs to the caller. A Target
    whose run did not complete (timeout, out of memory, infrastructure error, partial
    PPA) is :class:`MetricsUnavailable` with the reason, never its partial numbers.
    """
    values: dict[str, FlowMetricValues | MetricsUnavailable] = {}
    for target in as_str_list(detail.get("targets")):
        summary = as_dict(detail.get(target))
        if summary is None:
            continue
        reason = _incomplete_reason(summary)
        if reason is not None:
            values[target] = MetricsUnavailable(reason)
            continue
        values[target] = metric_values(
            SYNTH_METRIC_DECLARATIONS,
            plain={
                "area_um2": as_float(summary.get("area_um2")),
                "area_kge": as_float(summary.get("area_kge")),
                "cell_count": as_int(summary.get("cell_count")),
                "reg2reg_fmax_mhz": as_float(summary.get("reg2reg_fmax_mhz")),
            },
            per_clock=per_clock_from_json(summary.get("per_clock")),
        )
    return values


def _publish_timing_dir(
    invocation_dir: Path, source_dir: Path, components: tuple[str, ...], root: Path, label: str
) -> str | None:
    """Copy every file under *source_dir* to ``invocation_dir/<components>``.

    Returns the project-relative destination directory, ``""`` when there was
    nothing to copy (no directory, or an empty one), and ``None`` when the copy
    failed: the partial copy is removed and a warning naming *label* is logged.
    Publication never changes a run's verdict, so failures are not raised.
    """
    if not source_dir.is_dir():
        return ""
    destination = invocation_dir.joinpath(*components)
    try:
        copied_any = False
        for source in sorted(path for path in source_dir.rglob("*") if path.is_file()):
            artifacts.publish_file(
                invocation_dir,
                (*components, *source.relative_to(source_dir).parts),
                source,
                work_dir=root,
            )
            copied_any = True
    except (OSError, ValueError):
        shutil.rmtree(destination, ignore_errors=True)
        logger.warning("could not publish %s", label, exc_info=True)
        return None
    return posix_relpath(destination, root) if copied_any else ""


def _build_report_dict(
    flow_name: str,
    target: str,
    metrics: SynthMetrics,
    baseline_metrics: SynthMetrics | None,
    baseline_ref: str | None,
    compute_delta: Any,
    eda_tool: str | None = None,
    *,
    baseline_reused: bool = False,
    baseline_measurement_run_id: str | None = None,
) -> dict[str, Any]:
    """Build the per-target report dict for JSON serialization.

    *eda_tool* is the underlying EDA binary ("yosys" on the builtin flow).
    """
    report: dict[str, Any] = {
        "flow": flow_name,
        "target": target,
        "eda_tool": eda_tool,
        "timestamp": utc_now_rfc3339(),
        "elapsed_s": round(metrics.elapsed_s, 1),
        **metrics.status_detail(),
        **_report_qor_detail(metrics),
    }
    if _is_io_bound_critical(metrics):
        report["io_bound_critical"] = True
    if metrics.unconstrained is not None:
        report["unconstrained"] = metrics.unconstrained.to_detail()
    if metrics.yosys_reuse:
        report["yosys_reuse"] = dict(metrics.yosys_reuse)
    if metrics.openroad_reuse:
        report["openroad_reuse"] = dict(metrics.openroad_reuse)
    if "synth_mode_override" in metrics.recipe_snapshot:
        report["synth_mode_override"] = dict(metrics.recipe_snapshot["synth_mode_override"])
    if baseline_metrics and baseline_ref:
        report["baseline"] = _baseline_report_detail(
            baseline_metrics,
            baseline_ref,
            reused=baseline_reused,
            measurement_run_id=baseline_measurement_run_id,
        )
        _add_report_deltas(report, metrics, baseline_metrics, compute_delta)
    if metrics.failure_output:
        report["failure_output"] = metrics.failure_output
    report["conditions"] = metrics.structural_detail()
    report.update(metrics.warning_detail())
    return report


# ---------------------------------------------------------------------------
# Flow implementation
# ---------------------------------------------------------------------------


def _tool_source_paths(planned: _PlannedSynthRecipe, build_dir: Path) -> ProjectSourcePaths:
    """The Project path of each Target source, by every name synthesis output gives it."""
    export_root = Path(planned.resolved.build_root)

    def spellings(name: str) -> tuple[str, str]:
        return tool_source_names((export_root / name).resolve(), build_dir)

    return planned.project_paths.with_spellings(spellings)


def _boundary_failure(
    termination: str, outcome: Any, result: SubprocessResult, output: str
) -> EdaFailure | None:
    """What a check found missing, else what the last stage's exit and log say.

    A stopped run reports neither.
    """
    if termination in {"timeout", "oom", "resource_killed"}:
        return None
    found = getattr(outcome, "stage_failure", None)
    stage = getattr(outcome, "stage", None)
    if found is not None or stage not in {"sv2v", "yosys", "openroad"}:
        return found
    return classify_eda_failure(
        replace(result, stdout=output, stderr=""), expected_stage=stage, expected_executable=stage
    )


def _producer_detail(producer: openroad_reuse.Producer) -> dict[str, str]:
    """The report's label for a reused stage."""
    return {"producer_run_id": producer.run_id, "producer_started_at": producer.started_at}


def _judge_stage_commands(
    commands: JudgedCommands,
    run: _SynthRun,
    metrics: SynthMetrics,
    outcome: BoundaryOutcome,
    failure: EdaFailure | None,
) -> None:
    """Judge the run's commands: only the one whose own output failed the run is failed."""
    if metrics.returncode == 0:
        commands.judge(True)
        return
    yosys_owned = (
        outcome.forced_failure is not None
        or not outcome.yosys_complete
        or (metrics.termination == "design_failure" and outcome.openroad_diagnostic is None)
    )
    if failure is not None:
        tool = failure.stage
    elif yosys_owned:
        tool = "sv2v" if outcome.stage == "sv2v" else "yosys"
    else:
        tool = outcome.stage
    index = next((i for name, i in reversed(run.started) if name == tool), None)
    if index is not None:
        commands.judge(False, index)


def _planned_commands(
    stages: Sequence[StageCommand], root: Path, cwd: str
) -> tuple[CommandPlan, ...]:
    """The commands a run executes: the structure check follows the ``yosys`` stage."""
    argvs = [
        argv
        for stage in stages
        for argv in ((stage.argv, STRUCTURE_ARGV) if stage.tool == "yosys" else (stage.argv,))
    ]
    return tuple(
        CommandPlan(normalize_plan_argv(argv, root), cwd=cwd, template=True) for argv in argvs
    )


class AsicSynthesizeFlow(ImplementationFlow[SynthRequest, SynthMetrics]):
    """Run ASIC synthesis for one or more Targets with optional baseline comparison."""

    request_type = SynthRequest
    argument_adapter = SynthArguments
    _baseline_reuse_tools: ClassVar[frozenset[str]] = frozenset({"yosys"})

    name: str = "synth"
    description: str = (
        "Run ASIC synthesis for one or more Targets with optional baseline comparison. "
        "This is a QUICK PPA (power/performance/area) ESTIMATE to optimize RTL "
        "against — not tape-out sign-off (which is out of scope for Booley), "
        "whatever engine backs it. "
        "Design timing constraints (clock period, I/O delays, false/multicycle "
        "paths) come from the Target's `file_type: SDC` fileset in the .core, "
        "NOT booley.toml: add an SDC file with your create_clock / "
        "set_input_delay / set_output_delay / set_false_path to the Target. A "
        "physical Target with NO SDC is a hard configuration error; logical "
        "synthesis remains valid without timing constraints. "
        "Persistent ppa_profile (compact|balanced|max_frequency), flatten, "
        "frontend, synth_mode, and advanced_settings_yosys/advanced_settings_openroad "
        "recipe knobs belong in the selected .core Target's flow_options. "
        "Per-call flags can override ppa_profile, flatten, frontend, and expert "
        'backend settings. synth_mode: "logical" lowers a physical Target to Yosys-only '
        "synthesis for one call (mapped area and estimated Fmax): use it for area-only "
        "exploration, and run physical for timing, Fmax, changes on the critical path, "
        'and anything measured; "physical" on a logical Target is refused. '
        "[flows.synth] in "
        "booley.toml is only for enablement, verdict, and report "
        "policy such as enabled, timeout_ms, fail_on_timing_violation, and "
        "timing_report_paths."
    )
    cli_help: ClassVar[CliHelp | None] = CliHelp(
        summary=(
            "Run ASIC synthesis for one or more Targets. Use it for a quick PPA (power, "
            "performance, area) estimate while optimizing RTL; it is not tape-out "
            "sign-off. Timing constraints come from the SDC file in the Target's .core "
            "fileset; a physical Target needs one. The flags below override the "
            "Target's flow_options for one run."
        ),
        example="booley flow synth --target synth_soc --baseline main",
    )
    code_modifying: bool = False
    # ``[flows.synth].timing_report_paths``, latched by ``_run_policy_error``.
    _report_path_count: int | None = None
    # ``[[synth_waivers]]``, latched by ``_run_policy_error``.
    _synth_waivers: tuple[waiver_config.SynthWaiver, ...] = ()
    # Candidate selector -> published baseline timing dir (None: publishing failed).
    _baseline_timing: dict[str, str | None]
    # Minimum outer MCP kill budget (seconds).
    default_timeout: ClassVar[int] = 7200

    # The configure half renders the build tree, each tool runs as its own command
    # there, and results are interpreted from files under that same directory.

    # -- Planning one config --------------------------------------------------

    def _check_sta_constraints(
        self,
        resolved: target_setup.ResolvedTarget,
        target: str,
        work_dir: Path,
        synth_mode: SynthMode,
    ) -> None:
        """Refuse a physical Target whose SDC fileset cannot constrain the run."""
        if not synth_mode.runs_openroad:
            return
        # STA constraints come from the Target's file_type:SDC fileset.
        for sdc_file in resolved.sdc_files:
            path = sdc_file.absolute(resolved.build_root).resolve()
            try:
                path.relative_to(work_dir.resolve())
            except ValueError as exc:
                raise BoundaryError(
                    f"synth: Target {target!r} SDC escapes the selected checkout "
                    f"{work_dir.resolve()}: {path}"
                ) from exc
            if not path.is_file():
                raise BoundaryError(f"synth: Target {target!r} SDC file not found: {path}")
            try:
                path.read_bytes()
            except OSError as exc:
                raise BoundaryError(
                    f"synth: Target {target!r} SDC file is not readable: {path}: {exc}"
                ) from exc
        if not resolved.sdc_files:
            raise BoundaryError(
                f"synth: physical Target {target!r} has no timing constraints. "
                "Add a `file_type: SDC` fileset containing a clock to the Target. "
                "Logical synthesis may run without SDC."
            )

    def _warn_if_simulation_target(
        self, resolved: target_setup.ResolvedTarget, target: str
    ) -> None:
        """Warn early when the Target looks aimed at simulation.

        A testbench top or a SIMULATION define otherwise fails deep inside Yosys.
        """
        defines = _vlogdefine_args(resolved.parameters)
        for warning in _synth_target_warnings(resolved.toplevel, defines):
            logger.warning("Synth %s: %s", target, warning)

    def _resolve_synth_target(
        self, target: str, *, build_root: Path | None = None
    ) -> target_setup.ResolvedTarget:
        """Resolve one FuseSoC Target into its build root, cleaning the shared root when none is given."""
        selected_root = build_root or self._target_work_root(target)
        if build_root is None:
            shutil.rmtree(selected_root, ignore_errors=True)
        handle = self._target_handle(target)
        runner = setup_runner(self.name, target, "synth_prepare")
        ref = getattr(self, "_target_execution_refs", {}).get(target)
        if ref is not None:
            return resolve_target_execution_ref(
                handle, ref, build_root=selected_root, runner=runner
            )
        return target_setup.resolve_target_handle(handle, build_root=selected_root, runner=runner)

    def _record_recipe_evidence(self, target: str, resolved: Any) -> None:
        """Freeze the normalized recipe and run evidence for one Target."""
        snapshot = synthesis_recipe_snapshot(resolved, self.args, target=target)
        recipe_fingerprint = synthesis_recipe_snapshot_fingerprint(snapshot)
        source_revision = (
            getattr(self, "_baseline_full_sha", None)
            if getattr(self, "_execution_role", "candidate") == "baseline"
            else None
        )
        run_evidence = build_flow_run_evidence(
            flow=self.name,
            target=target,
            recipe_sha256=recipe_fingerprint,
            work_dir=Path(self.args.work_dir),
            source_revision=source_revision,
        )
        evidence = getattr(self, "_recipe_evidence", None)
        if evidence is None:
            evidence = self._recipe_evidence = {}
        evidence[target] = (snapshot, recipe_fingerprint, run_evidence.as_dict())

    def _resolve_synth_recipe(
        self, target: str, *, build_root: Path | None = None
    ) -> _PlannedSynthRecipe:
        """Resolve *target* and run its planning checks.

        Baselines point ``work_dir`` at a separate commit export, so resolution and
        artifacts remain isolated.
        """
        resolved = self._resolve_synth_target(target, build_root=build_root)
        self._record_recipe_evidence(target, resolved)
        work_dir = Path(self.args.work_dir)
        synth_mode = resolve_synth_mode(resolved.flow_options, target=target)
        self._check_sta_constraints(resolved, target, work_dir, synth_mode)
        self._warn_if_simulation_target(resolved, target)
        try:
            load_timing_config(work_dir)
        except SystemExit as exc:
            raise BoundaryError(str(exc.code)) from None
        paths = ProjectSourcePaths.for_target(self._target_handle(target), resolved)
        return _PlannedSynthRecipe(resolved, paths, build_root or self._target_work_root(target))

    def _synth_build_dir(self, target: str) -> Path:
        """The synth build dir for *target* (under its work root).

        A ``synth/`` leaf inside the per-target Edalize work root keeps the
        rendered scripts and logs clear of the FuseSoC-staged tree that
        shares the root. Wiped together with the root by
        ``_resolve_synth_target``'s pre-resolution cleanup.
        """
        return self._target_work_root(target) / "synth"

    def _configure_synth(self, target: str, planned: _PlannedSynthRecipe) -> Any:
        """Render *target*'s synth build dir.

        The configure half: builds the spec of the resolved Target and renders it
        into scripts. Returns the
        :class:`booley.flows.synth.backends.pipeline.SynthPlan` the interpret half consumes.

        The liberty existence check is hard because configuration and execution
        share the Sandbox filesystem.

        Raises ``SystemExit`` (the spec's validation guards), ``BoundaryError`` or
        ``OSError`` (render failure); ``_synthesize_target`` maps them to infra errors.
        """
        from booley.flows.synth.backends import pipeline as syn_make

        report_paths = self._report_path_count
        spec = synthesis_spec(
            planned.resolved,
            self.args,
            target=target,
            project_root=Path(self.args.work_dir),
            report_paths=(DEFAULT_TIMING_REPORT_PATHS if report_paths is None else report_paths),
        )
        return syn_make.configure_synthesis(spec, self._synth_build_dir(target))

    def _stage_commands(self, plan: SynthPlan) -> tuple[StageCommand, ...]:
        """The tool commands of one configured plan, in run order."""
        spec = plan.spec
        sv2v = Sv2vInputs(spec.sources, spec.inc_dirs, spec.defines)
        return stage_commands(spec.frontend, spec.timing.mode, sv2v, plan.build_dir)

    # -- Single-target run ----------------------------------------------------

    def _execute_target(self, target: str, /) -> tuple[SynthMetrics, str]:
        """Run synthesis for one target."""
        return self._synthesize_target(target)

    def _infra_error_metrics(self, message: str, /) -> SynthMetrics:
        return _infra_metrics(message)

    def _after_leased_baseline(self, metrics: SynthMetrics, target: str, /) -> None:
        self._publish_baseline_timing(metrics, target, self._target_pairs, self._project_root)

    def _finish_target_phases(self, target: str, /) -> None:
        # Whatever ran, a phase the Target never reached must not hold its estimate.
        self._end_phases(target, "sv2v", "yosys", "openroad", "synth")

    def _end_phases(self, target: str, *phases: str) -> None:
        """Report *phases* of *target* ended, unless this is a baseline run.

        A baseline's Target may be the candidate's, whose phases it must not
        count out of the Job's Memory Reservation. A phase the Job did not plan
        or already ended changes nothing.
        """
        if getattr(self, "_execution_role", "candidate") != "baseline":
            for phase in phases:
                report_phase_end(target, phase)

    def memory_job_requests(
        self, handles: tuple[TargetHandle, ...]
    ) -> tuple[JobRequest, ...] | None:
        """One request per Target, planning the tools its mode and frontend run.

        With ``--baseline`` every Target plans all three tools: the baseline
        revision's mode and frontend are known only once its commit export exists,
        and the baselines run first, under the largest tool estimate.
        """
        catalog = TargetCatalog.build(self.args.work_dir)
        requests: list[JobRequest] = []
        for handle in dict.fromkeys(handles):
            phases = self._planned_phases(catalog, handle)
            self._planned_tool_phases[handle.selector] = phases
            requests.append(JobRequest(self.name, handle.selector, split_phases=phases))
        return tuple(requests)

    def _planned_phases(self, catalog: TargetCatalog, handle: TargetHandle) -> tuple[str, ...]:
        """The tool phases to plan for *handle*; ``()`` plans the whole command."""
        if self.args.baseline:
            return tool_phases(SynthMode.PHYSICAL, "sv2v")
        try:
            options = catalog.inspect(handle).flow_options
            mode = effective_synth_mode(
                resolve_synth_mode(options, target=handle.selector),
                self.args.synth_mode,
                target=handle.selector,
            )
            frontend = (
                resolve_frontend(dict(options), override=self.args.frontend) or DEFAULT_FRONTEND
            )
        except (BoundaryError, FuseSocError, OSError, ValueError):
            return ()  # the run reports the same error
        return tool_phases(mode, frontend)

    def begin_invocation(self) -> None:
        """Forget the tool phases and prepared staging an earlier invocation planned."""
        self._planned_tool_phases: dict[str, tuple[str, ...]] = {}
        self._discard_prepared_candidates()

    def _run(self) -> EndpointOutcome:
        """Run synthesis and discard any unconsumed candidate planning scratch on exit."""
        try:
            return super()._run()
        finally:
            self._discard_prepared_candidates()

    def _discard_prepared_candidates(self) -> None:
        """Remove and forget any invocation-owned candidate planning scratch directories."""
        prepared: dict[str, _PreparedCandidateSynth] = getattr(self, "_prepared_candidates", {})
        self._prepared_candidates: dict[str, _PreparedCandidateSynth] = {}
        for entry in prepared.values():
            shutil.rmtree(entry.scratch_dir, ignore_errors=True)

    def _store_prepared_candidate(self, target: str, entry: _PreparedCandidateSynth) -> None:
        """Record *entry* for *target*, discarding any prior scratch for the same Target."""
        prepared: dict[str, _PreparedCandidateSynth] | None = getattr(
            self, "_prepared_candidates", None
        )
        if prepared is None:
            prepared = self._prepared_candidates = {}
        previous = prepared.pop(target, None)
        if previous is not None:
            shutil.rmtree(previous.scratch_dir, ignore_errors=True)
        prepared[target] = entry

    def _allocate_candidate_plan_dir(self, target: str) -> Path:
        """Create an invocation-owned sibling scratch directory beside *target*'s work root."""
        work_root = self._target_work_root(target)
        prepare_work_roots(self.args.work_dir)
        make_directories(work_root.parent)
        return Path(tempfile.mkdtemp(prefix=f".plan-{work_root.name}-", dir=work_root.parent))

    def _consume_prepared_candidate(
        self, target: str, prepared: _PreparedCandidateSynth
    ) -> _PlannedSynthRecipe:
        """Validate and promote *prepared* staging into *target*'s leased work root."""
        work_root = self._target_work_root(target)
        try:
            rebased = _rebase_planned_recipe(prepared.planned, work_root)
            target_setup.require_current_target_handle(
                self._target_handle(target), project_root=self.args.work_dir
            )
            _require_external_inputs_unchanged(target, prepared.external_inputs)
            staged_in_scratch = rebased.resolved.build_root != Path(
                prepared.planned.resolved.build_root
            )
            has_staging = prepared.planned.work_root.is_dir() and any(
                prepared.planned.work_root.iterdir()
            )
            if staged_in_scratch and not has_staging:
                raise TargetResolutionError(
                    f"Target {target!r} prepared staging missing before execution; rerun synthesis"
                )
            if has_staging:
                _remove_path(work_root)
                prepared.planned.work_root.rename(work_root)
        finally:
            shutil.rmtree(prepared.scratch_dir, ignore_errors=True)
        if prepared.evidence is not None:
            evidence = getattr(self, "_recipe_evidence", None)
            if evidence is None:
                evidence = self._recipe_evidence = {}
            evidence[target] = prepared.evidence
        return rebased

    def _prepare_execution_recipe(self, target: str) -> _PlannedSynthRecipe:
        """Reuse planned candidate staging when available; otherwise resolve freshly."""
        if getattr(self, "_execution_role", "candidate") == "candidate":
            prepared = getattr(self, "_prepared_candidates", {}).pop(target, None)
            if prepared is not None:
                return self._consume_prepared_candidate(target, prepared)
        return self._resolve_synth_recipe(target)

    def _synthesize_target(self, target: str) -> tuple[SynthMetrics, str]:
        """Run synthesis for one target. Returns (metrics, raw_output).

        Baseline runs are isolated by their separate commit export.
        """
        # Resolved once per run in _run (defaults to builtin/sandbox when a
        # test drives this method directly without going through _run).
        # The builtin flow is fixed: Yosys drives synthesis (plus the configured
        # STA timing engine). Recorded for run/report observability.
        if getattr(self, "_execution_role", "candidate") == "candidate":
            self.record_eda_tool(target, "yosys")

        if getattr(self, "_recipe_evidence", None) is not None:
            self._recipe_evidence.pop(target, None)

        # FuseSoC resolution happens in-process now; a setup failure
        # becomes an infra error for this target, not an unhandled crash of the
        # whole _run.
        try:
            planned = self._prepare_execution_recipe(target)
        except FuseSocError as exc:
            logger.warning("Synth %s: FuseSoC resolution failed: %s", target, exc)
            return _infra_metrics(str(exc)), str(exc)
        except (BoundaryError, OSError, ValueError) as exc:
            # Wrong-typed [flows.synth] knob or invalid source/constraint input —
            # surfaced as a returncode-2 infra error so the fix-hint reaches the
            # report instead of crashing the whole Flow run.
            logger.warning("Synth %s: invalid Flow config or inputs: %s", target, exc)
            return _infra_metrics(str(exc)), str(exc)

        role = getattr(self, "_execution_role", "candidate")
        announce_unit(f"{role}: configure", target=target)
        timeout_s = self._timeout_ms() / 1000.0

        # Configure half: render the yosys/STA scripts into the build dir. The
        # spec's resolution guards report via sys.exit("ERROR: ..."); in-process
        # that is a SystemExit to map onto the infra-error path.
        try:
            plan = self._configure_synth(target, planned)
        except SystemExit as exc:
            msg = str(exc.code) if exc.code is not None else "synthesis configure failed"
            logger.warning("Synth %s: configure failed: %s", target, msg)
            return self._attach_recipe_evidence(target, _infra_metrics(msg)), msg
        except (BoundaryError, OSError) as exc:
            msg = f"failed to render synthesis build dir: {exc}"
            logger.warning("Synth %s: %s", target, msg)
            return self._attach_recipe_evidence(target, _infra_metrics(msg)), msg

        logger.info("Synth %s: running the stages (timeout=%.0fs)", target, timeout_s)

        # F-26: the full log only lands at the END of a multi-minute
        # synth, so claim the log now — a tail during the wait must not see
        # the previous run's area/timing tail as this run's progress.
        self._open_run_log(target, self._target_work_root(target))
        return self._run_configured(target, plan, planned)

    def _run_configured(
        self, target: str, plan: Any, planned: _PlannedSynthRecipe
    ) -> tuple[SynthMetrics, str]:
        """Run and interpret one configured plan, then refresh its OpenROAD reuse slot."""
        paths = _tool_source_paths(planned, plan.build_dir)
        observe_source_names(paths)
        with judged_commands() as commands:
            start = time.monotonic()
            source_bytes = resolved_source_bytes(planned.resolved)
            run = self._run_synth_stages(target, plan, source_bytes, commands)
            elapsed = time.monotonic() - start
            metrics, output = self._interpret_boundary_run(
                target, plan, run, elapsed, commands=commands, project_paths=paths
            )
        metrics = self._attach_recipe_evidence(target, metrics)
        self._store_yosys_result(target, plan, metrics, run)
        self._store_openroad_result(target, plan, metrics, run)
        return metrics, output

    def _run_synth_stages(
        self, target: str, plan: SynthPlan, source_bytes: int | None, commands: JudgedCommands
    ) -> _SynthRun:
        """Run each tool's command; sv2v, Yosys and OpenROAD are measured as phases.

        The first command that fails, or leaves a required file missing, ends the
        run. A finished tool leaves the Job's Memory Reservation only when the
        plan holds every later one: a Target admitted as logical but run as
        physical keeps its reservation through OpenROAD.
        """
        # A tool reports a killed helper (ABC under Yosys) only in its own log.
        logs = tuple(plan.build_dir / f"{tool}.log" for tool in ("sv2v", "yosys", "openroad"))
        with (
            resource_phase(
                target, "synth", split=SYNTH_PHASES, source_bytes=source_bytes, kill_logs=logs
            ),
            yosys_tmpdir() as yosys_tmp,
        ):
            progress = _StageProgress(commands, self._get_timeout(), yosys_tmp)
            stages = self._stage_commands(plan)
            planned = self._planned_tool_phases.get(target, ())
            for position, command in enumerate(stages):
                stopped = self._run_stage(target, plan, command, progress)
                if stopped is not None:
                    return stopped
                if command.tool == "yosys" and not (progress.yosys and progress.yosys.producer):
                    self._record_structure(target, plan, progress)
                if all(later.tool in planned for later in stages[position + 1 :]):
                    # Yosys also ends a planned sv2v that its slang frontend skips.
                    skipped = ("sv2v",) if command.tool == "yosys" else ()
                    self._end_phases(target, *skipped, command.tool)
            return progress.finish(stages[-1].tool)

    def _run_stage(
        self, target: str, plan: SynthPlan, command: StageCommand, progress: _StageProgress
    ) -> _SynthRun | None:
        """Check and run one stage; the finished run when nothing may follow it."""
        tool = command.tool
        label = f"{getattr(self, '_execution_role', 'candidate')}: {tool}"
        announce_unit(label, target=target)
        failure = missing_stage_input(plan.spec, command)
        if failure is None and tool == "yosys" and plan.spec.frontend == "slang":
            if self._probe_read_slang(target, plan, progress).returncode == -1:
                return progress.finish(tool)  # refused or timed out: nothing may start
            failure = read_slang_failure(plan.build_dir)
            announce_unit(label, target=target)
        if failure is not None:
            return progress.finish(tool, failure)
        if tool == "openroad":
            return self._run_or_reuse_openroad(target, plan, command, progress)
        if (
            tool == "yosys"
            and self._yosys_reuse_on()
            and self._reuse_yosys(target, plan, progress)
        ):
            return None
        failure = self._spawn_stage(target, plan, command, progress)
        last = progress.results[-1]
        if failure is None and last.returncode == 0 and not last.timed_out:
            if progress.yosys is not None:
                progress.yosys = replace(progress.yosys, completed=True)
            return None
        return progress.finish(tool, failure)

    def _probe_read_slang(
        self, target: str, plan: SynthPlan, progress: _StageProgress
    ) -> SubprocessResult:
        """Ask Yosys for ``read_slang``; recorded on its own, outside the judged stages."""
        role = getattr(self, "_execution_role", "candidate")
        announce_unit(f"{role}: read_slang check", target=target)
        child = ChildIo(plan.build_dir, plan.build_dir / READ_SLANG_LOG)
        with unjudged_commands():
            result = self._execute_boundary(
                list(READ_SLANG_PROBE), timeout=progress.budget(), child=child
            )
        if result.returncode == -1:
            progress.results.append(result)
        return result

    def _record_structure(self, target: str, plan: SynthPlan, progress: _StageProgress) -> None:
        """Run the structure check and keep its findings for the Synth Waiver verdict.

        Its exit is not a judged command: a failed check leaves no findings, so a
        judged run is incomplete.

        All its time is given back to the stage budget: later stages keep their timeouts.
        """
        role = getattr(self, "_execution_role", "candidate")
        announce_unit(f"{role}: structure check", target=target)
        env = {"TMPDIR": progress.yosys_tmp.as_posix()}
        child = ChildIo(plan.build_dir, plan.build_dir / STRUCTURE_LOG, env)
        start = time.monotonic()
        with unjudged_commands():
            result = self._execute_boundary(
                list(STRUCTURE_ARGV), timeout=progress.budget(), child=child
            )
        report = plan.build_dir / structure_report_name(plan.spec.design_name)
        # A missing report is stale too; a timed-out run exits -1.
        stale = self._is_stale_artifact(report, result.dispatched_unix or None)
        if result.returncode == 0 and not stale:
            progress.structural_findings = _parse_structure(plan, report)
        progress.start += time.monotonic() - start

    def _spawn_stage(
        self, target: str, plan: SynthPlan, command: StageCommand, progress: _StageProgress
    ) -> EdaFailure | None:
        """Run *command* in the build dir; the output an exit-0 stage did not produce."""
        tool = command.tool
        log = plan.build_dir / f"{tool}.log"
        role = getattr(self, "_execution_role", "candidate")
        # Per command: the observer forgets its files when a command ends.
        observe_logs([log], target=target, temporary=role == "baseline")
        argv = list(command.argv)
        threads = job_thread_count()
        if tool == "openroad" and threads is not None:
            argv[1:1] = ["-threads", str(threads)]
        env = {"TMPDIR": progress.yosys_tmp.as_posix()} if tool == "yosys" else {}
        recorded = len(progress.commands)
        result = self._execute_boundary(
            argv, timeout=progress.budget(), child=ChildIo(plan.build_dir, log, env)
        )
        progress.results.append(result)
        if len(progress.commands) > recorded:
            progress.started.append((tool, recorded))
        if result.returncode != 0 or result.timed_out:
            return None
        return missing_stage_output(plan.spec, plan.build_dir, tool)

    def _openroad_slot(self, target: str) -> openroad_reuse.ReuseSlot:
        """The Target's reuse slot, beside its work root (which every run wipes)."""
        root = work_root_for(self.args.work_dir, self.name, target, variant="openroad_reuse")
        return openroad_reuse.ReuseSlot(root)

    def _yosys_reuse_on(self) -> bool:
        """Whether this run reads and writes the Yosys slot.

        Not a baseline (its commit export dies with it) and not a ``booley measure``
        child (every Measurement Run starts from a fresh export).
        """
        return (
            getattr(self, "_execution_role", "candidate") == "candidate"
            and measurement_git_refusal_marker() is None
            and feature_enabled(yosys_reuse.FLAG, readable_features(Path(self.args.work_dir)))
        )

    def _yosys_slot(self, target: str) -> openroad_reuse.ReuseSlot:
        """The Target's Yosys slot, beside its work root (which every run wipes)."""
        root = work_root_for(self.args.work_dir, self.name, target, variant="yosys_reuse")
        return openroad_reuse.ReuseSlot(root)

    def _reuse_yosys(self, target: str, plan: SynthPlan, progress: _StageProgress) -> bool:
        """Restore Yosys's outputs from the Target's slot; whether they were reused.

        The slot is invalidated unless it hit, so a run that declines, fails,
        times out or is interrupted leaves no slot that can hit.
        """
        inputs = yosys_reuse.collect_yosys_inputs(plan)
        key = openroad_reuse.openroad_reuse_key(inputs)
        identity = yosys_reuse.identity_of(inputs) if inputs is not None else None
        progress.yosys = _Reuse(key=key, identity=identity)
        slot = self._yosys_slot(target)
        entry = slot.lookup(key) if key is not None and not self.args.no_cache else None
        if entry is not None:
            announce_unit("candidate: Yosys reused", target=target)
            if self._restore_yosys(plan, slot, entry, progress):
                progress.yosys = _Reuse(producer=entry.producer)
                return True
        slot.invalidate()
        return False

    def _restore_yosys(
        self,
        plan: SynthPlan,
        slot: openroad_reuse.ReuseSlot,
        entry: openroad_reuse.SlotEntry,
        progress: _StageProgress,
    ) -> bool:
        """Restore *entry* into the build dir and keep its findings; ``False`` leaves no file.

        Unusable outputs must not stay: a fresh Yosys that then fails to write a
        file would otherwise pass the stale guard on the restored one.
        """
        if not slot.restore(entry, plan.build_dir):
            return False
        report = plan.build_dir / structure_report_name(plan.spec.design_name)
        findings = _parse_structure(plan, report)
        if (
            findings is not None
            and missing_stage_output(plan.spec, plan.build_dir, "yosys") is None
        ):
            progress.structural_findings = findings
            return True
        for name in entry.files:
            (plan.build_dir / name).unlink(missing_ok=True)
        return False

    def _store_yosys_result(
        self, target: str, plan: Any, metrics: SynthMetrics, run: _SynthRun
    ) -> None:
        """Refresh the Yosys slot after a fresh Yosys run that completed cleanly.

        Stores only when Yosys and the structure check completed, the run ended in
        a verdict that restoring reproduces (Synth Waivers are applied fresh), and
        the key recomputed now equals the one computed before Yosys ran. A store
        failure never fails the run.
        """
        reuse = run.yosys
        if (
            reuse is None
            or reuse.key is None
            or not reuse.completed
            or run.structural_findings is None
            or metrics.termination not in {"completed", "design_failure"}
        ):
            return
        post = openroad_reuse.openroad_reuse_key(
            yosys_reuse.collect_yosys_inputs(plan, reuse.identity)
        )
        if post != reuse.key:
            logger.info("Synth %s: Yosys inputs changed during the run; not stored", target)
            return
        producer = openroad_reuse.Producer(
            run_id=str(metrics.run_evidence.get("run_id", "")),
            started_at=rfc3339_from_epoch(run.result.dispatched_unix),
        )
        try:
            self._yosys_slot(target).store(
                reuse.key,
                plan.build_dir,
                yosys_reuse.yosys_outputs(plan.build_dir, plan.spec.design_name),
                producer,
            )
        except OSError:
            logger.warning("Synth %s: could not store the Yosys result", target, exc_info=True)

    def _run_or_reuse_openroad(
        self, target: str, plan: SynthPlan, command: StageCommand, progress: _StageProgress
    ) -> _SynthRun:
        """Run OpenROAD unless the Target's reuse slot matches every input.

        A baseline runs in a throwaway commit export, so it neither reads nor
        writes a slot. Before OpenROAD runs, the slot is invalidated: a run
        that fails, times out or is interrupted leaves no slot that can hit.
        """
        key = identity = None
        if getattr(self, "_execution_role", "candidate") == "candidate":
            identity = openroad_reuse.sandbox_identity("openroad", "-version")
            key = openroad_reuse.openroad_reuse_key(
                openroad_reuse.collect_openroad_inputs(plan, identity)
            )
            slot = self._openroad_slot(target)
            entry = slot.lookup(key) if key is not None and not self.args.no_cache else None
            if entry is not None:
                announce_unit("candidate: OpenROAD reused", target=target)
                if slot.restore(entry, plan.build_dir):
                    self._end_phases(target, "openroad")
                    failure = missing_stage_output(plan.spec, plan.build_dir, "openroad")
                    reuse = _Reuse(producer=entry.producer)
                    return progress.finish("openroad", failure, openroad=reuse)
            slot.invalidate()
        failure = self._spawn_stage(target, plan, command, progress)
        self._end_phases(target, "openroad")
        reuse = _Reuse(key=key, identity=identity)
        return progress.finish("openroad", failure, openroad=reuse)

    def _store_openroad_result(
        self, target: str, plan: Any, metrics: SynthMetrics, run: _SynthRun
    ) -> None:
        """Refresh the reuse slot after a fresh OpenROAD run that completed cleanly.

        Stores only when the key recomputed now equals the one computed
        before OpenROAD ran, so an input changed during the run stores
        nothing. A store failure never fails the run.
        """
        reuse = run.openroad
        if (
            reuse is None
            or reuse.key is None
            or not (
                metrics.termination == "completed"
                and metrics.returncode == 0
                and metrics.timing_complete
                and metrics.ppa_complete
            )
        ):
            return
        post = openroad_reuse.openroad_reuse_key(
            openroad_reuse.collect_openroad_inputs(plan, reuse.identity)
        )
        if post != reuse.key:
            logger.info("Synth %s: OpenROAD inputs changed during the run; not stored", target)
            return
        producer = openroad_reuse.Producer(
            run_id=str(metrics.run_evidence.get("run_id", "")),
            started_at=rfc3339_from_epoch(run.result.dispatched_unix),
        )
        try:
            self._openroad_slot(target).store(
                reuse.key,
                plan.build_dir,
                openroad_reuse.openroad_outputs(plan.build_dir, plan.spec.design_name),
                producer,
            )
        except OSError:
            logger.warning("Synth %s: could not store the OpenROAD result", target, exc_info=True)

    def _attach_recipe_evidence(self, target: str, metrics: SynthMetrics) -> SynthMetrics:
        """Attach the recipe resolved before this run to its metrics."""
        evidence = getattr(self, "_recipe_evidence", {}).get(target)
        if evidence is not None:
            (metrics.recipe_snapshot, metrics.recipe_fingerprint, metrics.run_evidence) = evidence
        return metrics

    def _read_boundary_output(
        self, plan: Any, run: _SynthRun, project_paths: ProjectSourcePaths
    ) -> tuple[BoundaryOutcome, str]:
        """Interpret the fresh stage artifacts and join the run output."""
        from booley.flows.synth.backends import pipeline as syn_make

        result = run.result
        outcome = syn_make.boundary_output(
            plan,
            result.returncode,
            stage=run.stage,
            is_stale=lambda p: self._is_stale_artifact(p, result.dispatched_unix or None),
            project_paths=project_paths,
        )
        output = "\n".join(
            part for part in (result.stdout, result.stderr, outcome.run_log) if part
        )
        return replace(outcome, stage_failure=run.failure or outcome.stage_failure), output

    def _apply_boundary_completion(
        self, metrics: SynthMetrics, outcome: Any, result: SubprocessResult, output: str
    ) -> EdaFailure | None:
        """Apply terminal and mode-specific completeness policy; return the failure it read."""
        metrics.warning_summary = outcome.diagnostics.warnings
        metrics.returncode = result.returncode
        metrics.timed_out = result.timed_out
        metrics.termination = _termination_reason(result, output)
        # The producer is a Tcl ``error`` that makes OpenROAD exit non-zero, so an
        # exit-0 log mentioning the token (echoed RTL comment) is not an input error.
        input_error = _INPUT_ERROR_RE.search(output) if result.returncode != 0 else None
        if input_error is not None:
            metrics.returncode = 2
            metrics.infra_error = input_error.group(1).strip()
            metrics.termination = "infrastructure_error"
        failure = _boundary_failure(metrics.termination, outcome, result, output)
        if failure is not None and failure.kind == "infrastructure":
            metrics.returncode = 2
            metrics.infra_error = failure.reason
            metrics.termination = "infrastructure_error"
        metrics.peak_rss_mb = result.peak_rss_mb
        if outcome.forced_failure and metrics.returncode == 0:
            metrics.returncode = 1
            metrics.termination = "eda_tool_failure"
            metrics.failure_output = outcome.forced_failure
        metrics.yosys_complete = outcome.yosys_complete
        metrics.timing_complete = (
            metrics.termination == "completed"
            and metrics.synth_mode is not None
            and metrics.synth_mode.runs_openroad
            and metrics.has_timing_evidence
        )
        self._apply_structural_completion(metrics, outcome)
        if metrics.synth_mode is not None and metrics.synth_mode.runs_openroad:
            metrics.ppa_complete = (
                metrics.termination == "completed"
                and metrics.area_source == "openroad_post_optimization"
                and metrics.timing_complete
            )
        else:
            metrics.ppa_complete = (
                metrics.termination == "completed" and metrics.area_source == "yosys_mapped"
            )
        self._apply_design_failure(metrics, outcome, result, output)
        self._apply_unknown_failure(metrics, outcome, result)
        return failure

    @staticmethod
    def _apply_unknown_failure(
        metrics: SynthMetrics, outcome: Any, result: SubprocessResult
    ) -> None:
        """Unknown failure is execution evidence, never an implicit RTL verdict."""
        if metrics.termination in {"timeout", "oom", "resource_killed"}:
            metrics.infra_error = f"synthesis execution {metrics.termination}"
            metrics.returncode = 2
        elif metrics.termination == "infrastructure_error" and not metrics.infra_error:
            metrics.infra_error = "synthesis boundary could not start"
            metrics.returncode = 2
        elif metrics.returncode and metrics.termination not in {
            "design_failure",
            "infrastructure_error",
        }:
            stage = (
                getattr(outcome, "stage_marker", None)
                or getattr(outcome, "stage", None)
                or "synthesis"
            )
            log = getattr(outcome, "stage_log", "") or "\n".join((result.stdout, result.stderr))
            metrics.infra_error = _prefix_tool(stage, first_tool_diagnostic(log))
            metrics.returncode = 2
            metrics.termination = "infrastructure_error"
        if metrics.termination != "completed":
            log = getattr(outcome, "stage_log", "")
            if log:
                tail = _error_excerpt(log)
                if metrics.failure_output and metrics.failure_output not in tail:
                    tail = metrics.failure_output + "\n" + tail
                metrics.failure_output = tail

    @staticmethod
    def _apply_design_failure(
        metrics: SynthMetrics, outcome: Any, result: SubprocessResult, output: str
    ) -> None:
        """Normalize recognized design failures after stronger execution gates."""
        if metrics.termination in {"timeout", "oom", "resource_killed", "infrastructure_error"}:
            return
        diagnostic = getattr(outcome, "openroad_diagnostic", None)
        if diagnostic:
            kind = (
                "latch" if re.search(r"\$_DLATCH", diagnostic, re.IGNORECASE) else "generic cell"
            )
            diagnostic = f"unmapped {kind}: {diagnostic}"
        elif getattr(outcome, "design_diagnostic", None):
            diagnostic = outcome.design_diagnostic
        elif result.returncode == 0 and metrics.has_critical:
            diagnostic = _critical_diagnostic(metrics)
        elif (
            metrics.has_critical
            and result.returncode != 0
            and not outcome.yosys_complete
            and getattr(outcome, "stage", None) in {None, "yosys"}
        ):
            diagnostic = "critical structural conditions"
        if not diagnostic:
            return
        failure = classify_eda_failure(
            replace(result, stdout=output, stderr=""),
            expected_stage=getattr(outcome, "stage", None) or "yosys",
            design_diagnostic=diagnostic,
        )
        if failure is not None and failure.kind == "design":
            metrics.returncode = 1
            metrics.termination = "design_failure"
            metrics.failure_output = (
                f"{_EXIT_ZERO_ERROR_HEADER}\n  "
                if result.returncode == 0 and outcome.forced_failure
                else ""
            ) + failure.diagnostic

    @staticmethod
    def _apply_structural_completion(metrics: SynthMetrics, outcome: Any) -> None:
        """Apply the pre-mapping and final check evidence, once both completed."""
        structural = outcome.diagnostics.structural
        # A judged run's verdict needs the structure check too; an empty one is clean.
        metrics.structural_checks_complete = structural.complete and not (
            metrics.judged and metrics.structural_findings is None
        )
        if structural.complete:
            metrics.comb_loops = structural.comb_loops
            metrics.multi_driven = structural.multi_driven

    def _record_boundary_diagnostics(
        self,
        target: str,
        metrics: SynthMetrics,
        result: SubprocessResult,
        elapsed: float,
        output: str,
        project_paths: ProjectSourcePaths,
    ) -> None:
        """Persist output and surface terminal diagnostics without duplicating it."""
        log_path = self._target_work_root(target) / RUN_LOG_NAME
        persist_run_log(log_path, output, root=self.args.work_dir)
        metrics.log_path = ""
        if getattr(self, "_execution_role", "candidate") == "candidate":
            invocation_dir = self.reserve_invocation_dir()
            if invocation_dir is not None:
                try:
                    metrics.log_path = artifacts.publish_bytes(
                        invocation_dir,
                        ("artifacts", f"synth_{target_report_slug(target)}", "run.log"),
                        output.encode(),
                        work_dir=Path(self.args.work_dir),
                    )
                except OSError:
                    logger.warning(
                        "could not publish numbered synth log for %s", target, exc_info=True
                    )
        metrics.dirs = self._artifact_dirs(target, metrics.synth_mode)
        if metrics.termination == "oom":
            logger.warning("Synth %s was killed by the OOM killer", target)
        elif metrics.termination == "resource_killed":
            logger.warning("Synth %s was resource-killed", target)
        elif result.timed_out:
            logger.warning("Synth %s timed out after %.1fs", target, elapsed)
        elif result.returncode != 0:
            logger.warning("Synth %s failed with rc=%d", target, result.returncode)
        if metrics.termination != "completed" or (not metrics.has_metrics and result.returncode):
            self._log_boundary_failure(target, metrics, result, project_paths)

    def _log_boundary_failure(
        self,
        target: str,
        metrics: SynthMetrics,
        result: SubprocessResult,
        project_paths: ProjectSourcePaths,
    ) -> None:
        """Settle the failure text, naming sources by Project path, and log its first line.

        The line is a design check, or the tool's exit state.
        """
        metrics.failure_output = metrics.failure_output or _error_excerpt(
            "\n".join((result.stdout, result.stderr))
        )
        if metrics.latches and not metrics.failure_output.startswith(_latch_diagnostic(metrics)):
            metrics.failure_output = _latch_diagnostic(metrics) + "\n" + metrics.failure_output
        metrics.failure_output = project_paths.project_text(metrics.failure_output)
        metrics.infra_error = project_paths.project_text(metrics.infra_error)
        if metrics.termination == "design_failure":
            # The tool ran to completion; the design failed a check. The
            # process exit code and timeout state say nothing about that.
            logger.error(
                "Synth %s: design check failed: %s (full output: %s)",
                target,
                _design_failure_reason(metrics),
                metrics.log_path or "not persisted",
            )
            return
        reason_lines = metrics.failure_output.splitlines()
        logger.error(
            "Synth %s: boundary run failed (rc=%d, timed_out=%s): %s (full output: %s)",
            target,
            result.returncode,
            result.timed_out,
            metrics.infra_error or (reason_lines[0] if reason_lines else "(no output)"),
            metrics.log_path or "not persisted",
        )

    def _interpret_boundary_run(
        self,
        target: str,
        plan: Any,
        run: _SynthRun,
        elapsed: float,
        *,
        commands: JudgedCommands,
        project_paths: ProjectSourcePaths,
    ) -> tuple[SynthMetrics, str]:
        """Interpret a run from its freshness-gated artifacts.

        The run's recorded commands are judged from that interpretation.

        A run with a producer restored a stage's outputs from its reuse slot;
        they are interpreted exactly as a fresh run's, and labelled.
        """
        proc_result = run.result
        outcome, output = self._read_boundary_output(plan, run, project_paths)
        metrics = _stage_metrics(outcome.results, elapsed, SynthMode(plan.spec.timing.mode))
        metrics.structural_findings = run.structural_findings
        metrics.synth_waivers = self._checkout_synth_waivers()
        # At the end: run.log keeps only the tail of very long output.
        if run.yosys is not None and run.yosys.producer is not None:
            producer = run.yosys.producer
            output += (
                f"\nBOOLEY_YOSYS_REUSED: run_id={producer.run_id} started_at={producer.started_at}"
            )
            metrics.yosys_reuse = _producer_detail(producer)
        if run.openroad is not None and run.openroad.producer is not None:
            producer = run.openroad.producer
            output += (
                f"\nBOOLEY_OPENROAD_REUSED: run_id={producer.run_id} "
                f"started_at={producer.started_at}"
            )
            metrics.openroad_reuse = _producer_detail(producer)
        failure = self._apply_boundary_completion(metrics, outcome, proc_result, output)
        _judge_stage_commands(commands, run, metrics, outcome, failure)
        self._record_boundary_diagnostics(
            target, metrics, proc_result, elapsed, output, project_paths
        )
        _add_keep_hierarchy_hint(metrics, outcome, plan.spec)

        return metrics, output

    def _artifact_dirs(self, target: str, synth_mode: SynthMode | None) -> dict[str, str]:
        """The directories holding *target*'s synth artifacts, by role.

        Two of them in physical mode: the build dir (Yosys/OpenROAD logs, the ``stat_*.txt``
        area report, both netlists, the rendered ``synth.ys``, the SDC fed to
        STA, the sv2v output) and the STA report dir under it.

        Directories rather than a file inventory on purpose. An earlier version
        enumerated all sixteen files: it was 80% of the report's bytes, and
        every key hardcoded a filename that would silently vanish the day the
        flow renamed its output — the "drop missing pointers" rule turns a
        rename into an absent key nobody notices. A directory cannot go stale,
        and the agent has ``ls``.
        """
        build_dir = self._synth_build_dir(target)
        dirs: dict[str, Path | str | None] = {"build": build_dir}
        if synth_mode is not None and synth_mode.runs_openroad:
            dirs["timing"] = build_dir / "reports" / "timing"
        return artifacts.artifacts_block(self.args.work_dir, dirs=dirs).get("dirs", {})  # type: ignore[return-value]

    # -- Formatting helpers ---------------------------------------------------

    @staticmethod
    def _fmt_area_um2(area_um2: float) -> str:
        value = Decimal("0") if area_um2 == 0 else Decimal(str(area_um2)).normalize()
        return f"{value:,f} µm²"

    @staticmethod
    def _fmt_fmax(mhz: float) -> str:
        return f"{mhz:.3f} MHz"

    @classmethod
    def _fmt_area(
        cls,
        kge: float | None,
        area_um2: float | None = None,
        *,
        pad: bool = True,
        missing: str = "   -- kGE",
    ) -> str:
        if kge is None:
            return missing
        kge_text = f"{kge:>6.1f} kGE" if pad else f"{kge:.1f} kGE"
        return f"{kge_text} ({cls._fmt_area_um2(area_um2)})" if area_um2 is not None else kge_text

    @staticmethod
    def _fmt_timing(ps: float | None) -> str:
        return f"{ps:,.0f} ps" if ps is not None else "-- ps"

    @staticmethod
    def _fmt_delta(pct: float | None) -> str:
        if pct is None:
            return ""
        sign = "+" if pct >= 0 else ""
        return f"(delta {sign}{pct:.1f}%)"

    @staticmethod
    def _compute_delta_pct(current: float | None, baseline: float | None) -> float | None:
        if current is None or baseline is None or baseline == 0.0:
            return None
        return ((current - baseline) / baseline) * 100.0

    # -- Report writing -------------------------------------------------------

    def _build_implementation_report(
        self, context: ImplementationContext, current: SynthMetrics, baseline: SynthMetrics | None
    ) -> ImplementationReport:
        """Adapt native synthesis evidence to the shared canonical schema."""
        return build_synth_implementation_report(
            context,
            current,
            baseline,
            fatal_timing=getattr(self, "_timing_violation_is_fatal", False),
        )

    def _target_report_payload(
        self,
        target: str,
        current: SynthMetrics,
        baseline: SynthMetrics | None,
        baseline_ref: str | None,
        report_path: Path,
    ) -> dict[str, Any]:
        """Return the per-Target JSON report before the canonical verdict is set."""
        report = _build_report_dict(
            self.name,
            target,
            current,
            baseline,
            baseline_ref,
            self._compute_delta_pct,
            eda_tool=self._eda_tool,
            baseline_reused=self._baseline_reused,
            baseline_measurement_run_id=self._baseline_measurement_run_id,
        )
        plan = self._target_plan(target)
        report["baseline_target"] = plan.baseline.selector
        report["candidate_target"] = plan.candidate.selector
        report["baseline_target_identity"] = plan.baseline.identity
        report["candidate_target_identity"] = plan.candidate.identity
        report["run_evidence"] = current.run_evidence or None
        report["baseline_run_evidence"] = baseline.run_evidence if baseline else None
        run_id = os.environ.get("BOOLEY_RUN_ID", "")
        if run_id:
            report["run_id"] = run_id
        self._add_report_artifacts(report, report_path, target, current)
        return report

    def _add_report_artifacts(
        self, report: dict[str, Any], report_path: Path, target: str, metrics: SynthMetrics
    ) -> None:
        """Set ``report["artifacts"]``: this file, the run log, and preserved evidence."""
        # The run.log pointer lived only in the stdout ``log:`` line, which the
        # MCP layer tail-truncates; ``reports`` was already here but not the log
        # itself. Both now travel together in the shared ``artifacts`` shape,
        # alongside this file's own path.
        preserved = self._snapshot_report_artifacts(synth_target_report_slug(target), metrics)
        report["artifacts"] = {
            "report": posix_relpath(report_path, self.args.work_dir),
            **preserved,
        }
        if "baseline" in report:
            self._add_baseline_timing_pointer(report, target)

    def _add_baseline_timing_pointer(self, report: dict[str, Any], target: str) -> None:
        """Name the published baseline timing reports, or say why there are none."""
        # A missing entry means the baseline wrote no timing reports.
        published = getattr(self, "_baseline_timing", {}).get(target, "")
        if published:
            report["artifacts"]["baseline_timing"] = published
        elif self._baseline_reused:
            report["baseline"]["timing_unavailable"] = (
                f"baseline reused from Measurement Run {self._baseline_measurement_run_id}"
            )
        elif published is None:
            report["baseline"]["timing_unavailable"] = (
                "baseline timing reports could not be published"
            )
        else:
            report["baseline"]["timing_unavailable"] = "baseline run produced no timing reports"

    def _snapshot_report_artifacts(
        self, safe_target: str, metrics: SynthMetrics
    ) -> dict[str, Any]:
        """Copy mutable log/timing evidence beside this invocation's report."""
        root = Path(self.args.work_dir)
        invocation_dir = self.reserve_invocation_dir()
        assert invocation_dir is not None
        result: dict[str, Any] = {
            **({"log": metrics.log_path} if metrics.log_path else {}),
            **({"live_dirs": dict(metrics.dirs)} if metrics.dirs else {}),
        }
        timing = metrics.dirs.get("timing") if metrics.dirs else None
        if timing:
            published = _publish_timing_dir(
                invocation_dir,
                root / timing,
                ("artifacts", f"synth_{safe_target}", "timing"),
                root,
                f"numbered synth timing evidence for {safe_target}",
            )
            if published:
                result["timing"] = published
        return result

    # -- Main run logic -------------------------------------------------------

    def _run_policy_error(self) -> str | None:
        """Latch the per-run policy state, or return the message that blocks the run.

        The ``fail_on_timing_violation`` gate (F-37) must be settled before a
        half-hour synthesis starts: a mistyped knob has to fail now, not while
        formatting the report at the end.
        """
        try:
            self._timing_violation_is_fatal = _fail_on_timing_violation(self.args.work_dir)
            self._report_path_count = _timing_report_paths(self.args.work_dir)
            self._synth_waivers = synth_waivers.project_synth_waivers(self.args.work_dir)
        except BoundaryError as exc:
            return f"synth: {exc}"
        except waiver_config.SynthWaiverConfigError as exc:
            return f"synth: booley.toml {exc}"
        refused = waiver_config.refused_count_keys(_load_flow_config(self.args.work_dir))
        return (
            "\n".join(
                f"synth: {waiver_config.refused_count_key_message('synth', key)}"
                for key in refused
            )
            or None
        )

    def _checkout_synth_waivers(self) -> tuple[waiver_config.SynthWaiver, ...]:
        """The Synth Waivers of the checkout this run built.

        A baseline export is judged by its own list; a list it cannot load
        waives nothing.
        """
        if getattr(self, "_execution_role", "candidate") != "baseline":
            return self._synth_waivers
        try:
            return synth_waivers.project_synth_waivers(self.args.work_dir)
        except waiver_config.SynthWaiverConfigError:
            return ()

    def _begin_run(self, targets: list[str], /) -> None:  # noqa: ARG002 — overrides ImplementationFlow._begin_run
        """Reset per-run state so a reused instance never leaks a stale value."""
        self._baseline_timing = {}
        self._recipe_evidence = {}

    def _result_text(
        self,
        targets: list[str],
        current: dict[str, SynthMetrics],
        baseline: dict[str, SynthMetrics],
        reports: dict[str, ImplementationReport],
        aggregate: ImplementationAggregate,
        /,
    ) -> tuple[list[str], list[str], str]:
        """Build the synthesis table, notes and ``RESULT:`` headline from policy-resolved evidence."""
        notes, failed_targets = self._baseline_error_notes(baseline, reports)
        violated = self._append_target_blocks(notes, failed_targets, targets, current)
        self._append_fatal_timing_failure(failed_targets, violated)
        headline = _result_line(
            failed_targets,
            violated,
            self._eda_warning_headlines(targets, current),
            aggregate.exit_code,
        )
        table = self._summary_table_lines(targets, current, baseline, reports)
        return table, notes, headline

    def _result_detail(
        self,
        targets: list[str],
        current: dict[str, SynthMetrics],
        baseline: dict[str, SynthMetrics],
        short_sha: str | None,
        reports: dict[str, ImplementationReport],
        aggregate: ImplementationAggregate,
        /,
    ) -> dict[str, Any]:
        return self._implementation_aggregate_detail(
            targets, current, baseline, short_sha, reports, aggregate
        )

    def _display_lines(self, targets: list[str], current: dict[str, SynthMetrics], /) -> list[str]:
        return _first_valid_display(targets, current)

    def _synth_work_unit(
        self,
        target: str,
        planned: _PlannedSynthRecipe,
        *,
        role: WorkUnitRole,
        revision: str | None,
    ) -> WorkUnitPlan:
        """Project one resolved ASIC recipe into the shared plan contract."""
        resolved = planned.resolved
        root = Path(self.args.work_dir)
        sources = tuple(
            Path(item.name).as_posix()
            for item in resolved.files
            if item.file_type.lower() != "sdc"
        )
        constraints = tuple(Path(item.name).as_posix() for item in resolved.sdc_files)
        snapshot = synthesis_recipe_snapshot(resolved, self.args, target=target)
        plan_recipe = dict(snapshot)
        recipe_args = snapshot["recipe_args"]
        if recipe_args[recipe_args.index("--synth-mode") + 1] == "physical":
            plan_recipe["clock_validation"] = (
                "Target SDC clock creation is validated by OpenROAD at runtime"
            )
        stages = stage_commands(
            recipe_args[recipe_args.index("--frontend") + 1],
            recipe_args[recipe_args.index("--synth-mode") + 1],
            sv2v_inputs(resolved),
            planned.work_root / "synth",
        )
        cwd = normalize_plan_path(self._synth_build_dir(target), root)
        handle = self._target_handle(target)
        return WorkUnitPlan(
            unit_id=stable_unit_id("synth", target, (target,), role=role, revision=revision),
            role=role,
            revision=revision,
            selector=target,
            target_identity=handle.identity,
            test_or_module_scope=(target,),
            eda_tool="yosys",
            timeout_ms=self._timeout_ms(),
            sources=sources,
            constraints=constraints,
            parameters=resolved.parameters,
            recipe=plan_recipe,
            commands=_planned_commands(stages, root, cwd),
            expected_artifacts=(
                normalize_plan_path(self._target_work_root(target) / "run.log", root),
            ),
        )

    def _plan_candidate_unit(self, target: str, revision: str | None) -> WorkUnitPlan:
        """Plan one candidate Target in invocation-owned scratch."""
        scratch_dir = self._allocate_candidate_plan_dir(target)
        stored = False
        try:
            planned = self._resolve_synth_recipe(target, build_root=scratch_dir)
            unit = self._synth_work_unit(target, planned, role="candidate", revision=revision)
            if self.args.dry_run:
                return unit
            evidence = getattr(self, "_recipe_evidence", {}).get(target)
            external_inputs = _external_input_digests(planned.resolved, scratch_dir)
            self._store_prepared_candidate(
                target,
                _PreparedCandidateSynth(
                    scratch_dir=scratch_dir,
                    planned=planned,
                    evidence=evidence,
                    external_inputs=external_inputs,
                ),
            )
            stored = True
            return unit
        finally:
            if not stored:
                shutil.rmtree(scratch_dir, ignore_errors=True)

    def _plan_implementation(self, targets: list[str]) -> FlowPlan:
        """Resolve candidate and baseline recipes before either revision runs."""
        self._discard_prepared_candidates()
        candidate_units: list[WorkUnitPlan] = []
        baseline_units: list[WorkUnitPlan] = []
        errors: list[str] = []
        candidate_revision = git_full_sha("HEAD", Path(self.args.work_dir))
        for target in targets:
            try:
                candidate_units.append(self._plan_candidate_unit(target, candidate_revision))
            except (BoundaryError, FuseSocError, OSError, ValueError) as exc:
                errors.append(f"candidate {target}: {exc}")

        baseline_ref = self.args.baseline
        disclosures = [
            "FuseSoC setup may run in invocation-owned disposable scratch; "
            "EDA commands are not executed."
        ]
        if baseline_ref:
            baseline_units, baseline_errors, reuse_disclosures = self._plan_baseline_or_reuse(
                baseline_ref, self._plan_synth_baselines
            )
            errors.extend(baseline_errors)
            disclosures.extend(reuse_disclosures)
        self._recipe_evidence = {}
        if errors:
            self._discard_prepared_candidates()
        return FlowPlan(
            flow="synth",
            mode="implementation",
            work_units=(*baseline_units, *candidate_units),
            aggregate_errors=tuple(errors),
            planning_disclosures=tuple(disclosures),
        )

    def _reconstruct_baseline_metrics(self, payload: Mapping[str, Any], /) -> SynthMetrics | None:
        return synth_metrics_from_baseline_payload(payload)

    def _baseline_payload_matches(
        self, payload: Mapping[str, Any], _plan: TargetPairPlan, /
    ) -> bool:
        snapshot = payload.get("recipe", {}).get("snapshot")
        if not isinstance(snapshot, Mapping):
            return False
        tech = snapshot.get("technology")
        if not isinstance(tech, Mapping):
            return False
        stored_liberty = tech.get("liberty")
        current_liberty, _found = resolve_liberty_lenient(None)
        return isinstance(stored_liberty, str) and stored_liberty == current_liberty.as_posix()

    def _plan_synth_baselines(self, baseline_ref: str) -> tuple[list[WorkUnitPlan], list[str]]:
        """Resolve each unique baseline Target in a disposable commit export."""
        units: list[WorkUnitPlan] = []
        errors: list[str] = []
        project_root = Path(self.args.work_dir)
        revision = git_full_sha(baseline_ref, project_root) or baseline_ref
        candidate_handles = self._target_handles
        candidate_refs = self._target_execution_refs
        try:
            with baseline_worktree(project_root, baseline_ref) as worktree:
                self.args.work_dir = worktree
                self._target_handles, self._target_execution_refs = baseline_execution_context(
                    self._target_pairs, worktree
                )
                seen: set[str] = set()
                for pair in self._target_pairs:
                    target = pair.baseline.selector
                    if target in seen:
                        continue
                    seen.add(target)
                    try:
                        planned = self._resolve_synth_recipe(target)
                        units.append(
                            self._synth_work_unit(
                                target, planned, role="baseline", revision=revision
                            )
                        )
                    except (BoundaryError, FuseSocError, OSError, ValueError) as exc:
                        errors.append(f"baseline {target}: {exc}")
        except (BaselineWorktreeError, ImplementationComparisonError) as exc:
            errors.append(f"baseline: {exc}")
        finally:
            self.args.work_dir = project_root
            self._target_handles = candidate_handles
            self._target_execution_refs = candidate_refs
        return units, errors

    def _publish_baseline_timing(
        self,
        metrics: SynthMetrics,
        baseline: str,
        pairs: Sequence[TargetPairPlan],
        project_root: Path,
    ) -> None:
        """Copy the baseline's timing reports out of the ephemeral commit export.

        Runs while the commit export and the work-root lease still exist. The copy
        lands beside each paired candidate's own ``timing/`` directory.
        """
        invocation_dir = self.reserve_invocation_dir()
        timing = metrics.dirs.get("timing") if metrics.dirs else None
        if invocation_dir is None or not timing:
            return
        for plan in pairs:
            if plan.baseline.selector != baseline:
                continue
            candidate = plan.candidate.selector
            published = _publish_timing_dir(
                invocation_dir,
                Path(self.args.work_dir) / timing,
                ("artifacts", f"synth_{synth_target_report_slug(candidate)}", "baseline_timing"),
                project_root,
                f"baseline synth timing evidence for {candidate}",
            )
            if published != "":
                self._baseline_timing[candidate] = published

    @classmethod
    def _area_note_lines(cls, tgt: str, cur: SynthMetrics) -> list[str]:
        """The per-definition area breakdown of a kept-hierarchy run, whatever its verdict."""
        rows = cur.area_by_module
        if not rows:
            return []
        total = sum(row.area_um2 for row in rows)
        suffix = "" if len(rows) <= _AREA_ROWS else f", top {_AREA_ROWS} of {len(rows)}"
        lines = [
            note_line(
                tgt,
                "NOTE",
                f"area by module{suffix}, pre-placement Yosys mapped area with hierarchy kept "
                "(differs from a flattened run and, in physical mode, from the Area column):",
            )
        ]
        for row in rows[:_AREA_ROWS]:
            area = cls._fmt_area(row.area_um2 / KGE_DIVISOR, round(row.area_um2, 3), pad=False)
            count = f", {row.instances} instances" if row.instances > 1 else ""
            lines.append(f"    {row.name}: {area}, {row.area_um2 / total * 100:.1f}%{count}")
        return lines

    def _target_note_lines(self, tgt: str, cur: SynthMetrics) -> list[str]:
        """Render the notes (everything but the table row) for one target."""
        lines: list[str] = []
        if "synth_mode_override" in cur.recipe_snapshot:
            lines.append(
                note_line(
                    tgt,
                    "OVERRIDE",
                    "synth_mode logical for this run; the Target declares physical. "
                    "Mapped area and estimated Fmax only; run physical for timing, "
                    "Fmax and anything measured",
                )
            )
        if cur.passed:
            detail = self._format_detail_note(tgt, cur)
            if detail:
                lines.append(detail)
            if cur.estimated_fmax_mhz is not None:
                lines.append(
                    note_line(
                        tgt,
                        "WARNING",
                        "estimated Fmax is probably inaccurate; "
                        "logical mode excludes placement and wire delays",
                    )
                )
        elif cur.has_metrics and not cur.ppa_complete:
            lines.append(
                note_line(
                    tgt,
                    "PARTIAL",
                    "Yosys emitted intermediate area/cell data, but the synthesis/PPA "
                    "run did not complete; do not use these numbers as final QoR",
                )
            )
        lines.extend(self._area_note_lines(tgt, cur))
        if not cur.structural_checks_complete and (
            cur.latches or cur.comb_loops or cur.multi_driven or cur.process_count
        ):
            lines.append(
                note_line(
                    tgt,
                    "INCONCLUSIVE",
                    "structural counts were emitted before the final synthesis checks completed",
                )
            )
        lines.extend(self._constraint_note_lines(tgt, cur))
        lines.extend(self._structural_note_lines(tgt, cur))
        if cur.warning_summary.total_warnings:
            lines.append(self._format_warning_line(tgt, cur))
            lines.extend(self._removed_warning_lines(tgt, cur))
        if cur.yosys_reuse:
            lines.append(self._format_reuse_line(tgt, "Yosys", cur.yosys_reuse))
        if cur.openroad_reuse:
            lines.append(self._format_reuse_line(tgt, "OpenROAD", cur.openroad_reuse))
        if cur.failure_output:
            lines.append(self._format_failure_output(tgt, cur))
        if cur.log_path:
            lines.append(f"  {tgt}: log: {cur.log_path}")
        return lines

    @staticmethod
    def _timing_violation(tgt: str, cur: SynthMetrics) -> str | None:
        """Return one aggregate timing-violation message for *tgt*."""
        timing_violations: list[str] = []
        if cur.wns_ns is not None and cur.wns_ns < 0:
            timing_violations.append(f"setup slack {cur.wns_ns:.3f} ns")
        worst_hold = _worst_hold_slack_ns(cur)
        if worst_hold is not None and worst_hold < 0:
            timing_violations.append(f"hold slack {worst_hold:.3f} ns")
        return f"{tgt}: {', '.join(timing_violations)}" if timing_violations else None

    def _emit_target_block(
        self, tgt: str, cur: SynthMetrics
    ) -> tuple[list[str], str | None, str | None]:
        """Return note lines, timing violation, and failure summary for one target."""
        failure = None if cur.passed else self._format_failure_summary(tgt, cur)
        return self._target_note_lines(tgt, cur), self._timing_violation(tgt, cur), failure

    @staticmethod
    def _implementation_aggregate_detail(
        targets: list[str],
        current: dict[str, SynthMetrics],
        baseline: dict[str, SynthMetrics],
        baseline_ref: str | None,
        reports: dict[str, ImplementationReport],
        aggregate: ImplementationAggregate,
    ) -> dict[str, Any]:
        detail = _aggregate_detail(
            targets,
            current,
            baseline,
            baseline_ref,
            baseline_reused=bool(aggregate.detail.get("baseline_reused")),
            baseline_measurement_run_id=aggregate.detail.get("baseline_measurement_run_id"),
        )
        detail["passed"] = aggregate.exit_code == EXIT_SUCCESS
        for target, report in reports.items():
            detail[target]["passed"] = report.passed
        detail["implementation"] = aggregate.detail
        return detail

    @staticmethod
    def _eda_warning_headlines(
        targets: list[str], current_results: dict[str, SynthMetrics]
    ) -> list[str]:
        """Return concise actionable-warning summaries for the result headline."""
        return [
            f"{target}: {current_results[target].warning_summary.actionable_warnings} "
            "actionable EDA warning(s)"
            for target in targets
            if current_results[target].warning_summary.actionable_warnings
        ]

    def _append_target_blocks(
        self,
        lines: list[str],
        failures: list[str],
        targets: list[str],
        current_results: dict[str, SynthMetrics],
    ) -> list[str]:
        """Append every target's notes to *lines*; return the timing violations."""
        violated: list[str] = []
        for target in targets:
            target_lines, violation, failure = self._emit_target_block(
                target, current_results[target]
            )
            lines.extend(target_lines)
            if violation is not None:
                violated.append(violation)
            if failure is not None:
                failures.append(failure)
        return violated

    def _append_fatal_timing_failure(self, failures: list[str], violated: list[str]) -> None:
        if violated and getattr(self, "_timing_violation_is_fatal", False):
            failures.append(
                f"timing VIOLATED ({'; '.join(violated)}) "
                "-- [flows.synth] fail_on_timing_violation = true"
            )

    def _format_config_line(
        self, tgt: str, cur: SynthMetrics, base: SynthMetrics | None, *, human: bool = False
    ) -> str:
        """Format one target's area/timing/elapsed line."""
        area_str = self._fmt_area(cur.area_kge, cur.area_um2)
        timing_str = (
            "logical estimate"
            if cur.synth_mode is SynthMode.LOGICAL
            else self._fmt_timing(_worst_critical_path_ps(cur))
        )
        elapsed_str = format_duration(cur.elapsed_s) if human else f"{cur.elapsed_s:.1f}s"
        if base:
            area_delta = self._compute_delta_pct(cur.area_kge, base.area_kge)
            timing_delta = self._compute_delta_pct(
                _worst_critical_path_ps(cur), _worst_critical_path_ps(base)
            )
            line = (
                f"[synth] {tgt:<10}"
                f"{area_str} {self._fmt_delta(area_delta):>20}   "
                f"{timing_str} {self._fmt_delta(timing_delta):>20}   "
                f" {elapsed_str}{self._format_status_suffix(cur)}"
            )
        else:
            line = (
                f"[synth] {tgt:<10}"
                f"{area_str}   {timing_str}    {elapsed_str}"
                f"{self._format_status_suffix(cur)}"
            )

        return (
            ProgressText(line, record_text=self._format_config_line(tgt, cur, base))
            if human
            else line
        )

    @staticmethod
    def _format_failure_output(tgt: str, cur: SynthMetrics) -> str:
        """Render the captured subprocess error tail under the config line."""
        indented = "\n".join(f"    {ln}" for ln in cur.failure_output.splitlines())
        return f"  {tgt}: subprocess output:\n{indented}"

    @classmethod
    def _format_detail_note(cls, tgt: str, cur: SynthMetrics) -> str | None:
        """Metrics the table has no column for (cells, estimated Fmax, hold, reg2reg).

        These numbers otherwise land only in ``util/syn/`` report files; a
        concise note keeps the happy-path output actionable. ``None`` when the
        run produced none of them.
        """
        parts: list[str] = []
        if cur.cells is not None:
            parts.append(f"{cur.cells:,} cells")
        if cur.estimated_fmax_mhz is not None:
            parts.append(f"estimated Fmax {cls._fmt_fmax(cur.estimated_fmax_mhz)}")
        worst_hold = _worst_hold_slack_ns(cur)
        if worst_hold is not None:
            parts.append(f"hold slack {worst_hold:+.3f} ns")
        if cur.reg2reg_fmax_mhz is not None:
            parts.append(f"reg2reg Fmax {cls._fmt_fmax(cur.reg2reg_fmax_mhz)}")
        elif cur.reg2reg_slack_ns is not None:
            parts.append(f"reg2reg slack {cur.reg2reg_slack_ns:+.3f} ns")
        return f"  {tgt}: {', '.join(parts)}" if parts else None

    def _summary_table_lines(
        self,
        targets: list[str],
        current: dict[str, SynthMetrics],
        baseline: dict[str, SynthMetrics],
        reports: dict[str, ImplementationReport],
    ) -> list[str]:
        """The per-Target table: one row per Target; ``Δ`` columns only against a baseline."""
        with_delta = any(target in baseline for target in targets)
        delta = ["Δ"] if with_delta else []
        headers = ["Target", "Area", *delta, "Crit path", *delta, "Fmax", "Setup slack", "Time"]
        headers.append("Status")
        rows = [
            self._summary_row(
                target,
                current[target],
                baseline.get(target),
                with_delta,
                comparison_error=reports[target].grade == "error",
            )
            for target in targets
        ]
        return render_table(headers, rows, max_widths={0: TARGET_WIDTH})

    def _summary_row(
        self,
        target: str,
        cur: SynthMetrics,
        base: SynthMetrics | None,
        with_delta: bool,
        *,
        comparison_error: bool,
    ) -> list[str]:
        """Cells of one Target's table row (``—`` for a metric the run lacks)."""
        worst = worst_clock(cur.per_clock)
        # Per-clock metrics: the timing-worst clock, named only for multi-clock designs.
        tag = f" [{worst.clock}]" if worst and len(cur.per_clock) > 1 else ""
        logical = cur.synth_mode is SynthMode.LOGICAL
        crit_ps = _worst_critical_path_ps(cur)
        if logical:
            crit = "logical estimate"
        else:
            crit = f"{crit_ps:,.0f} ps" if crit_ps is not None else MISSING
        fmax = (
            f"{self._fmt_fmax(worst.fmax_mhz)}{tag}"
            if worst is not None and worst.fmax_mhz is not None and not logical
            else MISSING
        )
        area = self._fmt_area(cur.area_kge, cur.area_um2, pad=False, missing=MISSING)
        slack = f"{cur.wns_ns:+.3f} ns" if cur.wns_ns is not None else MISSING
        status = self._format_status_suffix(cur).strip() or self._run_status(target, cur)
        if comparison_error and not status.startswith("ERROR"):
            # RESULT is ERROR and names this Target, whatever else its own run did.
            status = "ERROR (baseline)"
        cells = [target, area]
        if with_delta:
            cells.append(self._delta_cell(cur.area_kge, base.area_kge if base else None))
        cells.append(crit)
        if with_delta:
            cells.append(
                self._delta_cell(crit_ps, _worst_critical_path_ps(base) if base else None)
            )
        return [*cells, fmax, slack, f"{cur.elapsed_s:.1f}s", status_cell(status)]

    def _run_status(self, target: str, cur: SynthMetrics) -> str:
        """Status of a Target whose run passed, agreeing with the ``RESULT:`` line.

        ``FAIL (timing)`` for a fatal timing violation, ``WARN (<reasons>)``
        for every WARN reason this Target adds, else ``PASS``. The inputs are the
        ones ``_result_line`` is fed: ``_timing_violation`` and the actionable EDA
        warnings.
        """
        timing = self._timing_violation(target, cur)
        if timing and getattr(self, "_timing_violation_is_fatal", False):
            return "FAIL (timing)"
        reasons = [
            reason
            for reason, applies in (
                ("timing", bool(timing)),
                ("EDA warnings", bool(cur.warning_summary.actionable_warnings)),
            )
            if applies
        ]
        return f"WARN ({', '.join(reasons)})" if reasons else "PASS"

    @classmethod
    def _delta_cell(cls, current: float | None, baseline: float | None) -> str:
        """``+1.2%`` against the baseline, ``—`` when it cannot be computed."""
        pct = cls._compute_delta_pct(current, baseline)
        return f"{pct:+.1f}%" if pct is not None else MISSING

    @staticmethod
    def _format_reuse_line(tgt: str, tool: str, producer: dict[str, str]) -> str:
        """Name the run whose *tool* results this run reused."""
        when = format_clock(producer.get("producer_started_at"))
        run = producer.get("producer_run_id")
        return note_line(tgt, "REUSED", f"{tool} results reused from run {run} ({when})")

    def _constraint_note_lines(self, tgt: str, cur: SynthMetrics) -> list[str]:
        """The I/O-bound and unconstrained-timing NOTEs, when they apply."""
        lines: list[str] = []
        if _is_io_bound_critical(cur):
            lines.append(self._format_io_bound_line(tgt, cur))
        if cur.unconstrained is not None and cur.unconstrained.found:
            lines.append(self._format_unconstrained_line(tgt, cur, cur.unconstrained))
        return lines

    @staticmethod
    def _format_unconstrained_line(
        tgt: str, cur: SynthMetrics, unconstrained: UnconstrainedTiming
    ) -> str:
        """Advisory: timing numbers cover only the paths the SDC constrains."""

        def ports(names: tuple[str, ...], noun: str, command: str) -> str:
            shown = ", ".join(names[:3])
            more = len(names) - 3
            if more > 0:
                shown += f", +{more} more"
            plural = noun if len(names) == 1 else f"{noun}s"
            return f"{len(names)} {plural} without {command} ({shown})"

        parts: list[str] = []
        if unconstrained.endpoints:
            count = len(unconstrained.endpoints)
            parts.append(f"{count} unconstrained endpoint{'' if count == 1 else 's'}")
        if unconstrained.inputs_without_delay:
            parts.append(ports(unconstrained.inputs_without_delay, "input", "set_input_delay"))
        if unconstrained.outputs_without_delay:
            parts.append(ports(unconstrained.outputs_without_delay, "output", "set_output_delay"))
        return note_line(
            tgt,
            "NOTE",
            f"timing covers only constrained paths: {'; '.join(parts)}; "
            f"full lists: {cur.log_path or 'run.log'}",
        )

    @staticmethod
    def _format_io_bound_line(tgt: str, cur: SynthMetrics) -> str:
        """Advisory: the worst path is I/O-bound; its remedy is in the Target's SDC."""
        worst = cur.wns_ns
        r2r = cur.reg2reg_slack_ns
        return note_line(
            tgt,
            "NOTE",
            f"critical path is I/O-bound "
            f"(worst slack {worst:+.3f} ns vs reg2reg {r2r:+.3f} ns); "
            "set the port's real external delay with set_input_delay / "
            "set_output_delay, or exclude it with set_false_path, in the Target's "
            "file_type: SDC fileset",
        )

    @staticmethod
    def _format_critical_line(tgt: str, cur: SynthMetrics) -> str:
        """Format a CRITICAL conditions warning line."""
        parts = []
        if cur.unexpected_latches:
            parts.append(_latch_diagnostic(cur))
        if cur.unexpected_comb_loops:
            parts.append(_comb_loop_diagnostic(cur))
        if cur.multi_driven:
            parts.append(f"{cur.multi_driven} multi-driven")
        return note_line(tgt, "CRITICAL", ", ".join(parts))

    @classmethod
    def _structural_note_lines(cls, tgt: str, cur: SynthMetrics) -> list[str]:
        """The Synth Waiver rows of a judged run, else the counts' CRITICAL line."""
        if not cur.judged:
            return [cls._format_critical_line(tgt, cur)] if cur.has_critical else []
        match = cur.synth_waiver_match
        if match is None:
            return []
        lines = [note_line(tgt, label, text) for label, text in synth_waivers.report_rows(match)]
        if cur.multi_driven and not match.unwaived:
            lines.append(note_line(tgt, "CRITICAL", f"{cur.multi_driven} multi-driven"))
        return lines

    @staticmethod
    def _removed_warning_lines(tgt: str, cur: SynthMetrics) -> list[str]:
        """Show each earlier-pass loop or driver warning that optimization removed, with its reason."""
        return [
            note_line(
                tgt,
                "NOTE" if group.disposition == "informational" else "WARNING",
                f"{group.message} {group.rationale}",
            )
            for group in cur.warning_summary.representatives
            if group.removed
        ]

    @staticmethod
    def _format_warning_line(tgt: str, cur: SynthMetrics) -> str:
        """Format the bounded warning inventory without replaying the log."""
        summary = cur.warning_summary
        label = "WARNING" if summary.actionable_warnings else "NOTE"
        noun = "warning" if summary.total_warnings == 1 else "warnings"
        return note_line(
            tgt,
            label,
            f"{summary.total_warnings} EDA {noun}, "
            f"{summary.unique_warnings} unique; full diagnostics: "
            f"{cur.log_path or 'run.log'}",
        )

    @staticmethod
    def _format_status_suffix(cur: SynthMetrics) -> str:
        """Append a concise failure reason to the per-config summary line."""
        if cur.passed:
            return ""
        reason = ""
        if cur.timed_out:
            reason = "timeout"
        elif cur.termination == "oom":
            reason = "OOM"
        elif cur.termination == "resource_killed":
            reason = "resource-killed"
        elif cur.infra_error:
            return "   ERROR"
        elif cur.termination == "design_failure":
            reason = _design_failure_reason(cur)
        elif cur.returncode != 0 and not cur.has_metrics:
            reason = f"rc={cur.returncode}, no metrics"
        elif cur.returncode != 0:
            reason = f"rc={cur.returncode}"
        elif not cur.has_metrics:
            reason = "no metrics"
        return f"   FAIL ({reason})" if reason else "   FAIL"

    @staticmethod
    def _format_failure_summary(tgt: str, cur: SynthMetrics) -> str:
        """Format one target failure for the final RESULT line."""
        return f"{tgt}: {cur.infra_error or cur.failure_reason()}"


def _synth_target_warnings(top: str, defines: list[str]) -> list[str]:
    """Flag a synth target that looks aimed at simulation rather than the DUT.

    Two common misconfigurations make synthesis fail deep inside Yosys with
    opaque errors instead of up front:

    * the resolved toplevel is a testbench (``*_tb``) — testbenches instantiate
      stimulus/clock generators that don't synthesize;
    * a ``SIMULATION`` define is set — it gates simulation-only constructs such
      as ``$fatal`` assertions that Yosys can't synthesize.

    Both point at the same fix: synthesize a dedicated synth target whose
    toplevel is the DUT and that leaves ``SIMULATION`` undefined (see the
    ``booley-setup`` skill, Step 2, ASIC synthesis). Returns human-readable
    warnings.
    """
    warnings: list[str] = []
    if top and top.lower().endswith("_tb"):
        warnings.append(
            f"synth toplevel {top!r} looks like a testbench (ends in '_tb'); "
            "synthesis expects the DUT as top. Point synth at a "
            "dedicated synth target whose toplevel is the DUT."
        )
    sim = [d for d in defines if d == "SIMULATION" or d.startswith("SIMULATION=")]
    if sim:
        warnings.append(
            "synth defines SIMULATION; it enables simulation-only constructs "
            "(e.g. $fatal assertions) that Yosys cannot synthesize. Use a synth "
            "target that leaves SIMULATION undefined."
        )
    return warnings


def _prefix_tool(tool: str, diagnostic: str) -> str:
    """Name the failing tool once: keep a diagnostic that already starts with it."""
    if re.match(rf"\s*{re.escape(tool)}\s*:", diagnostic, re.IGNORECASE):
        return diagnostic
    return f"{tool}: {diagnostic}"


def _error_excerpt(output: str, max_lines: int = 12) -> str:
    """Retain the bounded nonempty tail of the failing tool's output, minus markers."""
    lines = [line.rstrip() for line in strip_failure_markers(output).splitlines() if line.strip()]
    return "\n".join(lines[-max_lines:])


_KEEP_HIERARCHY_HINT = (
    "hint: flattening is off, so the slang frontend read the RTL with "
    "--keep-hierarchy, which Yosys marks experimental. If this failure "
    "comes from keeping the hierarchy, rerun with --flatten."
)


def _add_keep_hierarchy_hint(metrics: SynthMetrics, outcome: Any, spec: Any) -> None:
    """Point a failed Yosys stage that kept the slang hierarchy at ``--flatten``."""
    if (
        metrics.termination != "completed"
        and getattr(outcome, "stage", None) == "yosys"
        and adds_slang_keep_hierarchy(spec)
    ):
        metrics.failure_output = "\n".join(
            part for part in (metrics.failure_output, _KEEP_HIERARCHY_HINT) if part
        )


if __name__ == "__main__":
    AsicSynthesizeFlow().cli()
