from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from booley.evidence.timing import ClockTiming, make_clock_timing
from booley.flows import implementation_report as impl_report
from booley.flows.fpga import implementation_report as fpga_impl_report
from booley.flows.fpga.backends.vivado.metrics import FpgaMetrics
from booley.flows.fpga.implementation_report import build_fpga_implementation_report
from booley.flows.implementation_publication import (
    ImplementationProgress,
    ImplementationProgressRun,
    ImplementationPublisher,
    target_report_path,
    target_report_slug,
)
from booley.flows.implementation_report import (
    ENVELOPE_KEY,
    ImplementationContext,
    ImplementationRun,
    MetricPolicy,
    build_implementation_report,
)
from booley.flows.progress_lifecycle import ProgressPublicationError
from booley.flows.synth import implementation_report as synth_impl_report
from booley.flows.synth.flow import SynthMetrics
from booley.flows.synth.implementation_report import build_synth_implementation_report
from booley.flows.synth.mode import SynthMode
from booley.flows.synth.warnings import WarningGroup, WarningSummary
from booley.runtime.endpoint_execution import EXIT_ERROR, EndpointOutcome


def _context(**overrides) -> ImplementationContext:
    values = {"flow": "synth", "target": "asic", "eda_tool": "yosys", "invocation_run_id": "run-1"}
    values.update(overrides)
    return ImplementationContext(**values)


def _run(**overrides) -> ImplementationRun:
    values = {"passed": True, "tool_returncode": 0, "metrics": {"area": 10.0}}
    values.update(overrides)
    return ImplementationRun(**values)


def test_comparison_records_per_metric_unavailability() -> None:
    report = build_implementation_report(
        _context(
            baseline_target="old", requested_baseline_ref="main~1", resolved_baseline_ref="a" * 40
        ),
        _run(metrics={"area": 12.0, "optional": None}),
        _run(metrics={"area": 0.0, "optional": 5.0}),
        MetricPolicy(("area", "optional"), required_comparison_metrics=("area",)),
    )

    comparison = report.canonical["comparison"]
    assert comparison["basis_valid"] is True
    assert comparison["resolved_ref"] == "a" * 40
    assert comparison["deltas"]["area"]["unavailable_reason"] == "baseline metric is zero"
    assert comparison["deltas"]["optional"]["unavailable_reason"] == (
        "current metric is unavailable"
    )


def test_adapter_inputs_are_defensively_copied() -> None:
    metrics = {"area": 10.0}
    recipe = {"mode": "physical"}
    report = build_implementation_report(
        _context(), _run(metrics=metrics, recipe_snapshot=recipe), None, MetricPolicy(("area",))
    )
    metrics["area"] = 99.0
    recipe["mode"] = "logical"
    exposed = report.canonical
    exposed["metrics"]["area"] = -1

    assert report.canonical["metrics"]["area"] == 10.0
    assert report.canonical["recipe"]["snapshot"]["mode"] == "physical"


def test_context_rejects_missing_identity_and_diagnostics_are_bounded() -> None:
    with pytest.raises(ValueError, match="flow and target must be non-empty"):
        ImplementationContext(flow="", target="asic")

    report = build_implementation_report(
        _context(), _run(diagnostic_excerpt="x" * 5_000), None, MetricPolicy(("area",))
    )

    diagnostic = report.canonical["status"]["diagnostic_excerpt"]
    assert diagnostic.startswith("[... 1000 character(s) omitted ...]")
    assert diagnostic.endswith("x" * 4_000)


def test_synth_and_fpga_adapters_share_structure_but_keep_unique_metrics() -> None:
    synth = build_synth_implementation_report(
        _context(flow="synth", target="new", eda_tool="yosys"),
        SynthMetrics(area_um2=100.0, area_kge=1.0, cells=10),
        None,
        fatal_timing=False,
    ).canonical
    fpga = build_fpga_implementation_report(
        _context(flow="fpga", target="new", eda_tool="vivado"),
        FpgaMetrics(lut_count=10, ff_count=20, wns_ns=0.1, whs_ns=0.1),
        None,
    ).canonical

    assert set(synth) == set(fpga)
    assert "area_kge" in synth["metrics"] and "area_kge" not in fpga["metrics"]
    assert "lut_count" in fpga["metrics"] and "lut_count" not in synth["metrics"]


def test_fpga_cache_separates_producer_and_consumer_provenance() -> None:
    current = FpgaMetrics(
        lut_count=10,
        ff_count=20,
        wns_ns=0.1,
        whs_ns=0.1,
        cached=True,
        cache_fingerprint="cache-key",
        cache_consumer_run_id="consumer-run",
        run_evidence={"run_id": "producer-run", "source_revision": "abc"},
    )

    report = build_fpga_implementation_report(
        _context(flow="fpga", target="board", eda_tool="vivado"), current, None
    ).canonical

    assert report["cache"] == {"cached": True, "fingerprint": "cache-key"}
    assert report["provenance"]["producer"]["run_id"] == "producer-run"
    assert report["provenance"]["consumer_run_id"] == "consumer-run"


@pytest.mark.parametrize(
    ("metrics", "reasons"),
    [
        (SynthMetrics(area_kge=1.0, cells=10, wns_ns=-0.2), ["setup slack -0.200 ns"]),
        (
            SynthMetrics(
                area_kge=1.0,
                cells=10,
                wns_ns=-0.2,
                returncode=1,
                termination="design_failure",
                failure_output=(
                    "unmapped generic cell: [ERROR ORD-2013] instance flop LEF master "
                    "$_DFF_P_ not found."
                ),
            ),
            ["unmapped generic cell", "setup slack -0.200 ns"],
        ),
    ],
)
def test_synthesis_fatal_timing_is_persisted_as_failure(
    metrics: SynthMetrics, reasons: list[str]
) -> None:
    report = build_synth_implementation_report(_context(), metrics, None, fatal_timing=True)

    assert report.grade == "fail"
    assert report.canonical["status"]["failure_reasons"] == reasons


def test_publication_writes_numbered_report_before_stable_alias(tmp_path: Path) -> None:
    report_dir = tmp_path / "reports"
    invocation = report_dir / "synth" / "1"
    invocation.mkdir(parents=True)
    log = invocation / "artifacts" / "asic" / "run.log"
    log.parent.mkdir(parents=True)
    log.write_text("complete log\n", encoding="utf-8")
    baseline_log = invocation / "artifacts" / "baseline" / "run.log"
    baseline_log.parent.mkdir(parents=True)
    baseline_log.write_text("baseline log\n", encoding="utf-8")
    report = build_implementation_report(
        _context(
            target="vendor:core#asic",
            requested_baseline_ref="main~1",
            resolved_baseline_ref="a" * 40,
        ),
        _run(artifacts={"log": log.relative_to(tmp_path).as_posix(), "dirs": {"build": "build"}}),
        _run(artifacts={"log": baseline_log.relative_to(tmp_path).as_posix()}),
        MetricPolicy(("area",)),
    )
    publisher = ImplementationPublisher(tmp_path, report_dir, invocation)

    published = publisher.publish_report(report, {"passed": True})

    stable = target_report_path("synth", "vendor:core#asic", report_dir)
    numbered = invocation / "targets" / f"{target_report_slug('vendor:core#asic')}.json"
    assert published.stable_path == stable
    assert published.invocation_path == numbered
    assert stable.read_bytes() == numbered.read_bytes()
    payload = json.loads(stable.read_text(encoding="utf-8"))
    assert payload["passed"] is True
    assert payload[ENVELOPE_KEY]["artifacts"]["report"].endswith(
        numbered.relative_to(tmp_path).as_posix()
    )
    snapshot = tmp_path / payload[ENVELOPE_KEY]["artifacts"]["log"]
    assert snapshot == log
    assert snapshot.read_text(encoding="utf-8") == "complete log\n"
    assert payload[ENVELOPE_KEY]["artifacts"]["live_dirs"] == {"build": "build"}
    baseline_artifacts = payload[ENVELOPE_KEY]["comparison"]["baseline"]["artifacts"]
    baseline_snapshot = tmp_path / baseline_artifacts["log"]
    assert baseline_snapshot == baseline_log
    assert baseline_snapshot.read_text(encoding="utf-8") == "baseline log\n"


@pytest.mark.parametrize(
    ("report_dir", "invocation", "stable", "numbered", "artifacts"),
    [
        # The live log pointer survives when no invocation folder exists.
        (
            "reports",
            None,
            "reports/synth_asic.json",
            None,
            {"report": "reports/synth_asic.json", "log": "build/missing.log"},
        ),
        # A log missing from the invocation snapshot is dropped.
        (
            "reports",
            "reports/synth/1",
            "reports/synth_asic.json",
            "reports/synth/1/targets/asic.json",
            {"report": "reports/synth/1/targets/asic.json"},
        ),
        # Publication can be disabled without losing the envelope.
        (None, None, None, None, None),
    ],
    ids=["live-log-pointer", "missing-log-dropped", "disabled"],
)
def test_publication_paths_and_artifacts_follow_the_folders_given(
    report_dir: str | None,
    invocation: str | None,
    stable: str | None,
    numbered: str | None,
    artifacts: dict[str, str] | None,
    tmp_path: Path,
) -> None:
    report = build_implementation_report(
        _context(),
        _run(artifacts={"log": "build/missing.log"} if report_dir else None),
        None,
        MetricPolicy(("area",)),
    )

    published = ImplementationPublisher(
        tmp_path,
        tmp_path / report_dir if report_dir else None,
        tmp_path / invocation if invocation else None,
    ).publish_report(report, {"passed": True})

    assert published.stable_path == (tmp_path / stable if stable else None)
    assert published.invocation_path == (tmp_path / numbered if numbered else None)
    assert published.payload[ENVELOPE_KEY]["identity"]["target"] == "asic"
    assert published.payload[ENVELOPE_KEY]["artifacts"] == artifacts


def test_failed_stable_refresh_preserves_previous_alias(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    report_dir = tmp_path / "reports"
    invocation = report_dir / "synth" / "2"
    invocation.mkdir(parents=True)
    stable = target_report_path("synth", "asic", report_dir)
    stable.parent.mkdir(parents=True, exist_ok=True)
    stable.write_text("previous stable report\n", encoding="utf-8")
    report = build_implementation_report(_context(), _run(), None, MetricPolicy(("area",)))
    original_replace = Path.replace

    def fail_stable_refresh(source: Path, destination: Path) -> Path:
        if destination == stable:
            raise OSError("simulated stable refresh failure")
        return original_replace(source, destination)

    monkeypatch.setattr(Path, "replace", fail_stable_refresh)

    with pytest.raises(OSError, match="stable refresh failure"):
        ImplementationPublisher(tmp_path, report_dir, invocation).publish_report(
            report, {"passed": True}
        )

    assert stable.read_text(encoding="utf-8") == "previous stable report\n"
    assert (invocation / "targets" / "asic.json").is_file()
    assert list(report_dir.glob(".*.tmp")) == []


def test_progress_run_owns_start_and_complete_publication() -> None:
    phases: list[tuple[str, bool]] = []

    def publish(
        _current: dict[str, object],
        _baseline: dict[str, object],
        phase: str,
        _baseline_ref: str | None,
        complete: bool,
    ) -> None:
        phases.append((phase, complete))

    outcome = EndpointOutcome()
    with ImplementationProgressRun("synth", publish) as run:
        assert run.complete(outcome) is outcome

    assert phases == [("starting", False), ("complete", True)]


def test_progress_run_retains_outcome_when_terminal_publication_fails() -> None:
    def publish(
        _current: dict[str, object],
        _baseline: dict[str, object],
        phase: str,
        _baseline_ref: str | None,
        _complete: bool,
    ) -> None:
        if phase != "starting":
            raise OSError("disk unavailable")

    outcome = EndpointOutcome(report_text="existing report")
    run = ImplementationProgressRun("fpga", publish)
    run.__enter__()
    with pytest.raises(ProgressPublicationError) as raised:
        run.complete(outcome)

    failed = run.publication_failure(raised.value)
    assert failed is outcome
    assert failed.exit_code == EXIT_ERROR
    assert failed.detail["progress_error"] == "disk unavailable"
    assert failed.report_text == "existing report"


def test_progress_run_builds_report_for_publication_failure_without_outcome() -> None:
    run = ImplementationProgressRun("synth", lambda *_args: None)

    outcome = run.publication_failure(ProgressPublicationError("read-only filesystem"))

    assert outcome.exit_code == EXIT_ERROR
    assert outcome.report_text == "synth: progress publication failed: read-only filesystem"


def test_progress_without_invocation_directory_is_not_published(tmp_path: Path) -> None:
    progress = ImplementationProgress(flow="synth", run_id="run-1", targets=("asic",))

    assert ImplementationPublisher(tmp_path, tmp_path, None).publish_progress(progress) is None


def test_progress_rejects_inconsistent_terminal_shape(tmp_path: Path) -> None:
    progress = ImplementationProgress(
        flow="synth", run_id="run-1", targets=("asic",), phase="complete", complete=False
    )

    with pytest.raises(ValueError, match="complete and phase disagree"):
        ImplementationPublisher(tmp_path, tmp_path, tmp_path / "1").publish_progress(progress)


def _pair_plan(flow: str) -> SimpleNamespace:
    """Duck-typed pair plan with distinct baseline and candidate Targets."""
    return SimpleNamespace(
        flow=flow,
        baseline=SimpleNamespace(selector="old", identity="acme:lib:dut:1#old"),
        candidate=SimpleNamespace(selector="new", identity="acme:lib:dut:1#new"),
    )


def test_context_of_a_skipped_baseline_drops_its_refs_but_keeps_its_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from booley.flows.implementation_report import implementation_context

    monkeypatch.setenv("BOOLEY_RUN_ID", "run-42")

    skipped = implementation_context(
        _pair_plan("fpga"),
        target="new",
        eda_tool="vivado",
        baseline_ran=False,
        requested_baseline_ref="main~1",
        resolved_baseline_ref="a" * 40,
    )

    assert (skipped.requested_baseline_ref, skipped.resolved_baseline_ref) == (None, None)
    assert skipped.baseline_target_identity == "acme:lib:dut:1#old"


def _sample_warning_summary() -> WarningSummary:
    reps = (
        WarningGroup(
            tool="yosys",
            code=None,
            category="other",
            disposition="advisory",
            message="Warning: signal unused",
            message_sha256="a" * 64,
            original_bytes=22,
            truncated=False,
            count=3,
            rationale="earlier pass warning",
        ),
        WarningGroup(
            tool="openroad",
            code="STA-0503",
            category="deprecation",
            disposition="benign",
            message="[WARNING STA-0503] deprecated",
            message_sha256="b" * 64,
            original_bytes=29,
            truncated=False,
            count=1,
            rationale="benign query",
        ),
    )
    return WarningSummary(
        total_warnings=15,
        unique_warnings=12,
        by_tool={"openroad": 1, "yosys": 14},
        by_category={"deprecation": 1, "other": 14},
        by_disposition={"advisory": 14, "benign": 1},
        representatives=reps,
        actionable_unique_warnings=11,
    )


def _sample_synth_metrics(mode: SynthMode, *, wns_ns: float | None = 0.25) -> SynthMetrics:
    physical = mode is SynthMode.PHYSICAL
    per_clock = (
        {
            "clk_sys": make_clock_timing("clk_sys", 10.0, wns_ns, 0.15),
            "clk_sys->clk_io": ClockTiming("clk_sys->clk_io", 10.0, -0.05, 0.08, None, None),
        }
        if physical
        else {}
    )
    return SynthMetrics(
        area_um2=1200.5,
        area_source=mode.area_source,
        area_kge=1.5,
        cells=420,
        cell_count_source=mode.area_source,
        wire_count=310,
        process_count=0,
        wns_ns=wns_ns if physical else None,
        per_clock=per_clock,
        synth_mode=mode,
        estimated_fmax_mhz=None if physical else 240.0,
        reg2reg_slack_ns=0.45 if physical else None,
        reg2reg_fmax_mhz=104.7 if physical else None,
        elapsed_s=12.345,
        latches=0,
        comb_loops=0,
        multi_driven=0,
        warning_summary=_sample_warning_summary(),
        timing_complete=physical,
        peak_rss_mb=512.5,
        recipe_fingerprint="sha256:" + "1" * 64,
        recipe_snapshot={"target": "asic", "mode": mode.value},
        run_evidence={"run_id": "prod-synth-1", "source_revision": "deadbeef"},
        log_path="reports/synth/1/artifacts/asic/run.log",
        dirs={"build": "build/asic"},
    )


def _sample_fpga_metrics(*, wns_ns: float = 0.4, cached: bool = True) -> FpgaMetrics:
    return FpgaMetrics(
        lut_count=250,
        ff_count=410,
        bram_count=2.5,
        dsp_count=4,
        wns_ns=wns_ns,
        whs_ns=0.12,
        per_clock={
            "clk_a": make_clock_timing("clk_a", 10.0, wns_ns, 0.12),
            "clk_b": make_clock_timing("clk_b", 20.0, 1.5, 0.2),
        },
        elapsed_s=45.678,
        cached=cached,
        cache_fingerprint="cache-fp-1" if cached else "",
        latches=0,
        comb_loops=0,
        multi_driven=0,
        route_completed=True,
        recipe_fingerprint="sha256:" + "2" * 64,
        recipe_snapshot={"target": "board", "part": "xc7a35t"},
        run_evidence={"run_id": "prod-fpga-1", "source_revision": "cafebabe"},
        cache_consumer_run_id="cons-fpga-1" if cached else "",
        log_path="reports/fpga/1/artifacts/board/run.log",
        dirs={"impl": "build/board/impl"},
    )


@pytest.mark.parametrize(
    ("mode", "wns_ns", "fatal_timing"),
    [
        pytest.param(SynthMode.PHYSICAL, 0.25, False, id="physical-pass"),
        pytest.param(SynthMode.LOGICAL, None, False, id="logical-pass"),
        pytest.param(SynthMode.PHYSICAL, -0.25, True, id="physical-fatal-timing"),
    ],
)
def test_synth_baseline_payload_round_trips_metrics_and_reports(
    mode: SynthMode, wns_ns: float | None, fatal_timing: bool
) -> None:
    metrics = _sample_synth_metrics(mode, wns_ns=wns_ns)
    payload = synth_impl_report.synth_baseline_payload(
        metrics, fatal_timing=fatal_timing, invocation_run_id="run-base"
    )
    raw = json.loads(json.dumps(payload, allow_nan=False))
    restored = synth_impl_report.synth_metrics_from_baseline_payload(raw)

    assert "artifacts" not in raw and "comparison" not in raw
    assert restored.qor_detail() == metrics.qor_detail()
    assert restored.structural_detail() == metrics.structural_detail()
    assert restored.warning_summary == metrics.warning_summary
    assert restored.synth_mode is metrics.synth_mode
    assert restored.peak_rss_mb == metrics.peak_rss_mb
    assert restored.recipe_fingerprint == metrics.recipe_fingerprint
    assert restored.recipe_snapshot == metrics.recipe_snapshot
    assert restored.run_evidence == metrics.run_evidence

    ctx = _context(requested_baseline_ref="main~1", resolved_baseline_ref="a" * 40)
    current = _sample_synth_metrics(mode, wns_ns=0.5 if mode is SynthMode.PHYSICAL else None)
    fresh_baseline = _sample_synth_metrics(mode, wns_ns=wns_ns)
    fresh_baseline.log_path = ""
    fresh_baseline.dirs = {}
    assert (
        build_synth_implementation_report(
            ctx, current, restored, fatal_timing=fatal_timing
        ).canonical
        == build_synth_implementation_report(
            ctx, current, fresh_baseline, fatal_timing=fatal_timing
        ).canonical
    )


def _declared_latches_payload(variant: str) -> dict[str, Any]:
    # Written by synth_baseline_payload before every run was judged: 8 latches against 8
    # declared, unmarked. Its `expected_*` keys are the legacy shape a reused payload may hold.
    fixture = Path(__file__).parent / "fixtures/synth_flag_off_declared_latches_payload.json"
    raw = json.loads(fixture.read_text(encoding="utf-8"))
    conditions = raw["conditions"]
    if variant != "declared-latches":
        conditions["latches"] = conditions["unexpected_latches"] = 0
    if variant == "judged":
        conditions["synth_waivers_judged"] = True
    if variant == "loop-count":
        conditions["comb_loops"] = 1
    if variant in {"loop-warning", "multi-driver-warning"}:
        category = "combinational_loop" if variant == "loop-warning" else "multi_driver"
        conditions["warning_summary"]["by_category"][category] = 1
    return raw


@pytest.mark.parametrize(
    ("variant", "reproduces"),
    [
        pytest.param("declared-latches", False, id="declared-latches"),
        pytest.param("clean", True, id="clean"),
        pytest.param("judged", False, id="judged"),
        pytest.param("loop-count", False, id="loop-count"),
        pytest.param("loop-warning", False, id="loop-warning"),
        pytest.param("multi-driver-warning", False, id="multi-driver-warning"),
    ],
)
def test_stored_payload_counts_reproduce_its_verdict(variant: str, reproduces: bool) -> None:
    payload = impl_report.validate_implementation_baseline(
        _declared_latches_payload(variant), expected_flow="synth"
    )
    assert impl_report.counts_reproduce_verdict(payload) is reproduces


def test_fpga_payload_with_a_stray_warning_summary_still_reproduces_its_verdict() -> None:
    # FPGA validation leaves `warning_summary` unchecked; a malformed one must not crash reuse.
    raw = fpga_impl_report.fpga_baseline_payload(_sample_fpga_metrics())
    raw["conditions"]["warning_summary"] = None
    payload = impl_report.validate_implementation_baseline(raw, expected_flow="fpga")
    assert impl_report.counts_reproduce_verdict(payload) is True


@pytest.mark.parametrize(
    ("wns_ns", "cached"),
    [
        pytest.param(0.4, True, id="routed-pass-cached"),
        pytest.param(-0.3, False, id="routed-timing-violated"),
    ],
)
def test_fpga_baseline_payload_round_trips_metrics_and_reports(
    wns_ns: float, cached: bool
) -> None:
    metrics = _sample_fpga_metrics(wns_ns=wns_ns, cached=cached)
    payload = fpga_impl_report.fpga_baseline_payload(metrics, invocation_run_id="run-fpga")
    raw = json.loads(json.dumps(payload, allow_nan=False))
    restored = fpga_impl_report.fpga_metrics_from_baseline_payload(raw)

    assert "artifacts" not in raw and "comparison" not in raw
    assert restored.per_clock == metrics.per_clock
    assert (restored.lut_count, restored.ff_count, restored.bram_count, restored.dsp_count) == (
        metrics.lut_count,
        metrics.ff_count,
        metrics.bram_count,
        metrics.dsp_count,
    )
    assert (restored.wns_ns, restored.whs_ns) == (metrics.wns_ns, metrics.whs_ns)
    assert (restored.cached, restored.cache_fingerprint, restored.cache_consumer_run_id) == (
        metrics.cached,
        metrics.cache_fingerprint,
        metrics.cache_consumer_run_id,
    )
    assert restored.recipe_fingerprint == metrics.recipe_fingerprint
    assert restored.recipe_snapshot == metrics.recipe_snapshot
    assert restored.run_evidence == metrics.run_evidence

    ctx = _context(
        flow="fpga",
        target="board",
        eda_tool="vivado",
        requested_baseline_ref="main~1",
        resolved_baseline_ref="b" * 40,
    )
    current = _sample_fpga_metrics(wns_ns=0.6, cached=False)
    fresh_baseline = _sample_fpga_metrics(wns_ns=wns_ns, cached=cached)
    fresh_baseline.log_path = ""
    fresh_baseline.dirs = {}
    assert (
        build_fpga_implementation_report(ctx, current, restored).canonical
        == build_fpga_implementation_report(ctx, current, fresh_baseline).canonical
    )


@pytest.mark.parametrize(
    "case",
    [
        "synth-infra-error",
        "synth-timed-out",
        "synth-nonzero-rc",
        "synth-incomplete-ppa",
        "synth-missing-area",
        "synth-missing-recipe",
        "synth-inconsistent-whs",
        "status-error-grade",
        "synth-bad-peak-rss-bool",
        "synth-bad-peak-rss-str",
        "synth-bad-area-source",
        "synth-bad-warning-summary",
        "synth-bad-warning-group",
        "judged-marker-not-true",
        "fpga-unrouted",
        "fpga-missing-lut",
        "fpga-infra-error",
        "flow-mismatch",
        "non-impl-flow",
    ],
)
def test_implementation_baseline_payload_rejects_incomplete_or_invalid_inputs(case: str) -> None:
    synth_mutations: dict[str, tuple[str, object]] = {
        "synth-infra-error": ("infra_error", "tool crashed"),
        "synth-timed-out": ("timed_out", True),
        "synth-nonzero-rc": ("returncode", 2),
        "synth-incomplete-ppa": ("ppa_complete", False),
        "synth-missing-area": ("area_kge", None),
        "synth-missing-recipe": ("recipe_fingerprint", ""),
    }
    fpga_mutations: dict[str, tuple[str, object]] = {
        "fpga-unrouted": ("route_completed", False),
        "fpga-missing-lut": ("lut_count", None),
        "fpga-infra-error": ("infra_error", "license error"),
    }
    if case in synth_mutations:
        metrics = _sample_synth_metrics(SynthMode.PHYSICAL)
        setattr(metrics, *synth_mutations[case])
        with pytest.raises(ValueError):
            synth_impl_report.synth_baseline_payload(metrics)
        return
    if case in fpga_mutations:
        metrics_fpga = _sample_fpga_metrics()
        setattr(metrics_fpga, *fpga_mutations[case])
        with pytest.raises(ValueError):
            fpga_impl_report.fpga_baseline_payload(metrics_fpga)
        return
    payload = synth_impl_report.synth_baseline_payload(_sample_synth_metrics(SynthMode.PHYSICAL))
    expected_flow = (
        "fpga"
        if case == "flow-mismatch"
        else "synth"
        if case == "synth-inconsistent-whs"
        else None
    )
    if case == "synth-inconsistent-whs":
        payload["metrics"]["whs_ns"] = 9.99
    elif case == "status-error-grade":
        payload["status"]["grade"] = "error"
    elif case == "synth-bad-peak-rss-bool":
        payload["status"]["resources"]["peak_rss_mb"] = True
    elif case == "synth-bad-peak-rss-str":
        payload["status"]["resources"]["peak_rss_mb"] = "inf"
    elif case == "synth-bad-area-source":
        payload["metrics"]["area_source"] = None
    elif case == "synth-bad-warning-summary":
        payload["conditions"]["warning_summary"] = {}
    elif case == "synth-bad-warning-group":
        payload["conditions"]["warning_summary"]["representatives"] = [{"tool": "yosys"}]
    elif case == "non-impl-flow":
        payload["flow"] = "sim"
    elif case == "judged-marker-not-true":
        payload["conditions"]["synth_waivers_judged"] = "yes"
    with pytest.raises(ValueError):
        impl_report.validate_implementation_baseline(payload, expected_flow=expected_flow)
