"""Read what a Vivado run left behind: evidence, metrics and failure ownership."""

from __future__ import annotations

import logging
import re
from contextlib import suppress
from dataclasses import replace
from pathlib import Path
from typing import Any

from booley.core.boundary import as_float, as_int
from booley.evidence.timing import per_clock_from_json
from booley.flows import artifacts, synth_waivers
from booley.flows.base import SubprocessResult
from booley.flows.eda_failures import (
    EdaFailure,
    classify_eda_failure,
    first_tool_diagnostic,
    strip_failure_markers,
)
from booley.flows.source_paths import ProjectSourcePaths

from ...metrics import FpgaMetrics
from ...tool_set import FpgaBuild
from . import cache as fpga_cache
from . import edam as fpga_edam
from . import structural as fpga_structural
from .profiles import VIVADO_PROFILES

logger = logging.getLogger(__name__)


def _float_metric(data: dict[str, Any], key: str) -> float | None:
    """Report metric as float, or None when absent/non-numeric (bool rejected)."""
    return as_float(data.get(key), None)


def _int_metric(data: dict[str, Any], key: str) -> int | None:
    """Report metric as int, or None when absent/non-numeric (bool rejected)."""
    return as_int(data.get(key), None)


def read_run(
    build: FpgaBuild, result: SubprocessResult, project_paths: ProjectSourcePaths
) -> tuple[FpgaMetrics, str]:
    """Interpret one run; also return the log text to persist."""
    work_root = build.work_root
    # The edalize project-mode vivado flow (launch_runs/wait_on_run) writes
    # its utilization/timing/DRC reports to *files*, not stdout — unlike the
    # legacy non-project tcl that printed report_* to the console. So the
    # log alone has no metrics; concatenate the Vivado-generated route
    # report files (read off the shared workspace — interpretation stays in
    # Booley) before the post-processor parses them.
    log_text, stderr_text = result.stdout, result.stderr
    # Age-gate the on-disk reports against the dispatch instant: only reports
    # written by THIS run count. Otherwise a run that did nothing (e.g. an
    # empty/detached workspace bind-mount) lets the previous run's stale
    # *_routed.rpt files parse into a bogus "cached" pass with old metrics,
    # masking the real infra failure.
    report_text = _collect_evidence(work_root, min_mtime=result.dispatched_unix)
    metric_dict = fpga_edam.parse_fpga_reports(
        log_text + "\n" + report_text if report_text else log_text
    )

    # A boardless soft IP cannot write a
    # bitstream (write_bitstream's NSTD-1/UCIO-1 DRC precondition fails with
    # no pinout), so ``make`` exits non-zero even when synth+place+route fully
    # succeed. fpga_impl is a QoR Flow — route completion (the report files +
    # the route-done marker parse_fpga_reports keys ``status`` on) defines
    # success, NOT the bitstream/make exit code. Only when route did *not*
    # complete do we surface the boundary command's exit code as the failure.
    # Profiles requiring post-route work must also pass the completion gate below.
    route_completed, report_error = _route_evidence(work_root, min_mtime=result.dispatched_unix)
    metric_dict["exit_code"] = 0 if route_completed else result.returncode
    metrics = metrics_from_reports(metric_dict, result.duration_s)
    metrics.route_completed = route_completed
    metrics.cache_fingerprint = build.fingerprint
    _apply_route_report_error(metrics, report_error)
    completion_error = fpga_edam.profile_completion_error(
        log_text + "\n" + report_text, VIVADO_PROFILES[build.profile]
    )
    if completion_error and route_completed:
        metrics.returncode = 2
        metrics.infra_error = completion_error
    if result.timed_out:
        metrics.timed_out = True
    report_failure(metrics, result, report_text, project_paths)
    # Where this run's artifacts live, for the reader to list.
    metrics.dirs = _artifact_dirs(work_root, build.work_dir)
    combined = f"{log_text}\n{stderr_text}" + (f"\n{report_text}" if report_text else "")
    return metrics, combined


def load_stored(build: FpgaBuild) -> FpgaMetrics | None:
    """Re-parse a byte-validated hit so current verdict logic still applies.

    A judged hit always holds its stored trace (the cache misses without it);
    the Flow reuses it only while the current Synth Waivers cover its findings.
    """
    hit = fpga_cache.load(
        build.work_root, build.fingerprint, require_bitstream=not build.out_of_context
    )
    if hit is None:
        return None
    route_completed, report_error = _route_evidence(build.work_root)
    if not route_completed or report_error:
        return None
    parsed = fpga_edam.parse_fpga_reports(hit.report_text)
    parsed["exit_code"] = 0
    metrics = metrics_from_reports(parsed, 0.0)
    metrics.structural_findings = fpga_structural.parse_structural_findings(hit.structural_text)
    metrics.route_completed = True
    metrics.cached = True
    metrics.cache_fingerprint = hit.fingerprint
    metrics.run_evidence = hit.producer_evidence
    metrics.dirs = _artifact_dirs(build.work_root, build.work_dir)
    return metrics


def read_findings(
    work_root: Path, *, min_mtime: float | None
) -> tuple[synth_waivers.StructuralFinding, ...] | None:
    """Parse the synthesis run's fresh structural trace; None when synthesis wrote none.

    An empty trace file is a complete trace that found nothing. The trace
    stays out of the run log and the report text, so counts and failure
    tails are the same as without it.
    """
    parts: list[str] = []
    for trace in sorted(work_root.glob(f"*.runs/synth_1/{fpga_structural.FINDINGS_FILE}")):
        if fpga_cache.is_fresh(trace, min_mtime):
            with suppress(OSError):
                parts.append(trace.read_text(encoding="utf-8", errors="replace"))
    if not parts:
        return None
    return fpga_structural.parse_structural_findings("\n".join(parts))


def metrics_from_reports(raw: dict[str, Any], elapsed_s: float) -> FpgaMetrics:
    if not isinstance(raw, dict):
        return FpgaMetrics(returncode=2, infra_error="parsed reports were not an object")
    # Fmax/critical-path are inherently per-clock (parse_fpga_reports joins
    # Vivado's Clock Summary periods with the Intra Clock Table slacks); the
    # aggregate wns_ns/whs_ns below stay as honest whole-design worst-case.
    metrics = FpgaMetrics(
        lut_count=_int_metric(raw, "lut_count"),
        ff_count=_int_metric(raw, "ff_count"),
        bram_count=_float_metric(raw, "bram_count"),
        dsp_count=_int_metric(raw, "dsp_count"),
        wns_ns=_float_metric(raw, "wns_ns"),
        whs_ns=_float_metric(raw, "whs_ns"),
        per_clock=per_clock_from_json(raw.get("per_clock")),
        elapsed_s=elapsed_s,
        latches=_int_metric(raw, "latch_count") or 0,
        comb_loops=_int_metric(raw, "comb_loop_count") or 0,
        multi_driven=_int_metric(raw, "multi_driven_count") or 0,
    )
    status = raw.get("status")
    if status not in (None, "pass", "success"):
        metrics.returncode = 1
    exit_code = _int_metric(raw, "exit_code")
    if exit_code not in (None, 0):
        metrics.returncode = exit_code
    return metrics


def report_failure(
    metrics: FpgaMetrics,
    result: SubprocessResult,
    evidence: str,
    project_paths: ProjectSourcePaths,
) -> None:
    """Classify a failed Vivado run, then name Project paths in the text it reports."""
    # Map before classifying: the diagnostic line is capped, which would cut a
    # long build-tree path before it could be replaced.
    project = replace(
        result,
        stdout=project_paths.project_text(result.stdout),
        stderr=project_paths.project_text(result.stderr),
    )
    _apply_failure(
        metrics, project, project_paths.project_text(evidence), project.stdout, project.stderr
    )


def _apply_failure(
    metrics: FpgaMetrics, result: SubprocessResult, evidence: str, stdout: str, stderr: str
) -> None:
    """Apply design-vs-infrastructure ownership to a failed Vivado run."""
    abnormal = (
        result.timed_out or result.oom_blamed or result.returncode < 0 or result.returncode >= 128
    )
    if metrics.infra_error and not abnormal:
        metrics.failure_output = _failure_tail(stdout + "\n" + evidence, stderr).strip()
        return
    if metrics.route_completed and not abnormal:
        return
    failure = _classify_failure(result, evidence)
    if failure is not None:
        metrics.failure_output = strip_failure_markers(failure.diagnostic)
        metrics.returncode = 2 if failure.kind == "infrastructure" else 1
        if failure.kind == "infrastructure":
            metrics.infra_error = failure.reason
        return
    text = "\n".join((stdout, stderr, evidence))
    cause = first_tool_diagnostic(text, default="no route completion evidence")
    metrics.returncode = 2
    metrics.infra_error = f"Vivado did not reach route_design: {cause}"
    metrics.failure_output = _failure_tail(stdout + "\n" + evidence, stderr).strip()


def _apply_route_report_error(metrics: FpgaMetrics, report_error: str) -> None:
    """A route witness cannot substitute for the evidence needed to grade it."""
    if metrics.route_completed and (
        report_error
        or not metrics.has_primary_metrics
        or metrics.wns_ns is None
        or metrics.whs_ns is None
    ):
        metrics.returncode = 2
        metrics.infra_error = (
            report_error or "Vivado required reports lack usable utilization/timing evidence"
        )


def _route_evidence(work_root: Path, *, min_mtime: float | None = None) -> tuple[bool, str]:
    """Accept only an implementation run's fresh route witness and reports."""
    patterns = ("*_utilization_placed.rpt", "*_timing_summary_routed.rpt", "*_drc_routed.rpt")
    for impl_dir in sorted(work_root.glob("*.runs/impl_1")):
        runlog = impl_dir / "runme.log"
        try:
            if not fpga_cache.is_fresh(runlog, min_mtime):
                continue
            text = runlog.read_text(errors="replace")
        except OSError:
            continue
        if not re.search(
            r"Implementation completed successfully|route_design completed successfully", text
        ):
            continue
        for pattern in patterns:
            valid = False
            for report in impl_dir.glob(pattern):
                with suppress(OSError):
                    valid |= fpga_cache.is_fresh(report, min_mtime) and bool(report.read_bytes())
            if not valid:
                return True, f"Vivado missing fresh nonempty required report: {pattern}"
        return True, ""
    return False, ""


def _classify_failure(result: SubprocessResult, evidence: str) -> EdaFailure | None:
    """Separate narrowly evidenced HDL rejection from execution failure."""
    combined = SubprocessResult(
        returncode=result.returncode,
        stdout="\n".join(part for part in (result.stdout, evidence) if part),
        stderr=result.stderr,
        timed_out=result.timed_out,
        oom_kill_delta=result.oom_kill_delta,
        oom_killed=result.oom_killed,
    )
    infrastructure = classify_eda_failure(
        combined, expected_stage="vivado", expected_executable="vivado"
    )
    if infrastructure is not None:
        return infrastructure
    match = re.search(
        r"^ERROR:\s*\[Synth\s+8-\d+\]"
        r"(?=[^\r\n]*(?:syntax|parse|unexpected\s+token|port))[^\r\n]*$",
        combined.stdout + "\n" + combined.stderr,
        re.IGNORECASE | re.MULTILINE,
    )
    if match is not None:
        diagnostic = match.group(0).strip()
        return EdaFailure("design", "design", "vivado", "", diagnostic, diagnostic)
    return None


def _failure_tail(log_text: str, stderr_text: str) -> str:
    """Build the log/stderr tail appended to an fpga_impl infra error.

    make's real error lands on stderr (the executor separates the streams),
    so surface both — swallowing stderr is exactly
    what made the original "Entering/Leaving directory"-only failures
    undiagnosable.
    """
    sections = []
    stdout_tail = "\n".join(strip_failure_markers(log_text).splitlines()[-40:])
    if stdout_tail.strip():
        sections.append(f" Log tail:\n{stdout_tail}")
    stderr_tail = "\n".join(strip_failure_markers(stderr_text).splitlines()[-40:])
    if stderr_tail.strip():
        sections.append(f" stderr tail:\n{stderr_tail}")
    return "".join(sections)


def _collect_evidence(work_root: Path, *, min_mtime: float | None = None) -> str:
    """Concatenate fresh Vivado synthesis and implementation evidence.

    The edalize vivado flow runs project-mode (``launch_runs impl_1``), which
    emits its reports as files under ``<project>.runs/impl_1/`` rather than to
    stdout. Gather the routed utilization / timing-summary / DRC reports plus
    the impl run log (its ``route_design completed successfully`` marker is the
    authoritative route-success signal). Best-effort: a missing/unreadable
    report just contributes nothing, so a genuinely failed route yields no
    success marker and the caller falls back to the exit code.

    When *min_mtime* is given (the dispatch instant), files last modified
    before it are skipped: they belong to a previous run, not this one, and
    parsing them would fabricate a stale "cached" result when the current
    boundary command produced no fresh reports.

    Returns the concatenated text only. Pointers to the individual files
    are no longer derived here — the report names the *directories* these
    live in (:func:`_artifact_dirs`) and lets the reader list them, which
    cannot go stale as Vivado's report set changes between versions.
    """
    patterns = ("*_utilization_placed.rpt", "*_timing_summary_routed.rpt", "*_drc_routed.rpt")
    parts: list[str] = []
    for impl_dir in sorted(work_root.glob("*.runs/impl_1")):
        for pattern in patterns:
            for rpt in sorted(impl_dir.glob(pattern)):
                if not fpga_cache.is_fresh(rpt, min_mtime):
                    continue
                try:
                    parts.append(rpt.read_text(errors="replace"))
                except OSError:
                    logger.debug("fpga_impl: could not read %s", rpt, exc_info=True)
        runlog = impl_dir / "runme.log"
        if runlog.is_file() and fpga_cache.is_fresh(runlog, min_mtime):
            try:
                parts.append(runlog.read_text(errors="replace"))
            except OSError:
                logger.debug("fpga_impl: could not read %s", runlog, exc_info=True)
    for synth_dir in sorted(work_root.glob("*.runs/synth_1")):
        runlog = synth_dir / "runme.log"
        if runlog.is_file() and fpga_cache.is_fresh(runlog, min_mtime):
            try:
                parts.append(runlog.read_text(errors="replace"))
            except OSError:
                logger.debug("fpga_impl: could not read %s", runlog, exc_info=True)
    return "\n".join(parts)


def _artifact_dirs(work_root: Path, work_dir: Path) -> dict[str, str]:
    """The directories holding this run's Vivado artifacts, by role.

    ``build`` is the Edalize work root (``vivado.log``, ``run.log``, the
    ``.xpr``); ``impl`` and ``synth`` are the project-mode run dirs holding
    every report, log and checkpoint each stage produced.

    Directories rather than a file inventory on purpose. Vivado writes a
    dozen-plus reports per run and renames them between versions; the
    enumerated version of this cost 90% of the report's bytes to restate
    filenames the reader could have listed, and its kind-derivation logic
    was the source of two bugs (a DRC/methodology-DRC collision and a
    half-stripped design prefix). A directory listing cannot be wrong.
    """
    dirs: dict[str, Path] = {"build": work_root}
    for run_dir in sorted(work_root.glob("*.runs/*")):
        if not run_dir.is_dir():
            continue
        role = "impl" if run_dir.name.startswith("impl") else "synth"
        dirs.setdefault(role, run_dir)
    return artifacts.artifacts_block(work_dir, dirs=dirs).get("dirs", {})  # type: ignore[return-value]
