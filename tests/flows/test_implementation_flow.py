"""The implementation Flow base: per-Target publication shared by synth and FPGA."""

from __future__ import annotations

import json
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from booley.core.build_paths import work_root_for
from booley.flows import edam
from booley.flows.fpga.cli import FpgaArguments
from booley.flows.fpga.flow import FpgaImplFlow
from booley.flows.fpga.request import FpgaRequest
from booley.flows.implementation_comparison import ImplementationComparisonError
from booley.flows.implementation_report import (
    ImplementationContext,
    ImplementationReport,
    ImplementationRun,
    MetricPolicy,
    build_implementation_report,
)
from booley.flows.synth.flow import AsicSynthesizeFlow
from booley.runtime import job_slots
from booley.runtime.endpoint_execution import EXIT_ERROR, EndpointOutcome
from tests.flows.test_implementation_report import _pair_plan
from tests.time_budget import hang_guard_s


@dataclass
class _ProbeMetrics:
    infra_error: str = ""
    log_path: str = ""
    recipe_fingerprint: str = ""
    rtl_source_digest: str = ""
    area: float = 1.0


def _run(metrics: _ProbeMetrics, *, passed: bool) -> ImplementationRun:
    return ImplementationRun(
        passed=passed,
        tool_returncode=0,
        metrics={"area": metrics.area},
        infra_error=metrics.infra_error or None,
    )


def _probe_class() -> Any:
    """A minimal subclass of the base, built inside the test that uses it."""
    from booley.flows.implementation_flow import ImplementationFlow

    class _Probe(ImplementationFlow[FpgaRequest, _ProbeMetrics]):
        request_type = FpgaRequest
        argument_adapter = FpgaArguments
        # Publication accepts only the two implementation Flow names.
        name = "fpga"

        def _build_implementation_report(
            self,
            context: ImplementationContext,
            current: _ProbeMetrics,
            baseline: _ProbeMetrics | None,
        ) -> ImplementationReport:
            return build_implementation_report(
                context,
                _run(current, passed=False),
                _run(baseline, passed=True) if baseline is not None else None,
                MetricPolicy(("area",)),
            )

        def _target_report_payload(
            self,
            target: str,
            current: _ProbeMetrics,
            baseline: _ProbeMetrics | None,
            baseline_ref: str | None,
            report_path: Path,
        ) -> dict[str, Any]:
            return {"passed": True, "artifacts": {}}

    return _Probe


def _probe(tmp_path: Path | None = None, *args: str) -> Any:
    flow = _probe_class()()
    if tmp_path is not None:
        report_dir = str(tmp_path / "reports")
        flow.parse_args(
            ["--target", "new", "--work-dir", str(tmp_path), "--report-dir", report_dir, *args]
        )
        flow._implementation_reports = {}
    flow._target_plan = lambda _target: _pair_plan("fpga")
    return flow


def test_finished_target_is_published_and_checkpointed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BOOLEY_RUN_ID", "run-3")
    flow = _probe(tmp_path)
    metrics = _ProbeMetrics()

    flow._persist_target_outcome("new", metrics, None, None)
    flow._write_progress_report(["new", "other"], {"new": metrics}, {}, phase="current")

    stable = json.loads((tmp_path / "reports" / "fpga_new.json").read_text(encoding="utf-8"))
    numbered = list((tmp_path / "reports" / "fpga").glob("*/targets/new.json"))
    assert len(numbered) == 1
    # The implementation verdict overrides the payload's own ``passed``.
    assert stable["passed"] is False
    assert json.loads(numbered[0].read_text(encoding="utf-8"))["passed"] is False
    assert flow._implementation_reports["new"].canonical["status"]["grade"] == "fail"
    progress = json.loads(
        next((tmp_path / "reports" / "fpga").glob("*/progress.json")).read_text(encoding="utf-8")
    )
    assert progress["completed_targets"] == ["new"]
    assert progress["pending_targets"] == ["other"]
    assert "new" in progress["implementation"]["results"]


def test_target_report_is_skipped_without_report_dir(tmp_path: Path) -> None:
    flow = _probe(tmp_path)
    flow.args.report_dir = None
    metrics = _ProbeMetrics()

    flow._persist_target_outcome("new", metrics, None, None)

    assert not (tmp_path / "reports").exists()
    assert "new" in flow._implementation_reports


def test_baseline_and_comparison_errors_become_notes_and_reasons() -> None:
    from booley.flows.implementation_flow import ImplementationFlow

    comparison_report = build_implementation_report(
        ImplementationContext(
            flow="fpga",
            target="b",
            eda_tool="vivado",
            invocation_run_id="run-1",
            baseline_target="b",
            baseline_target_identity="x#b",
            candidate_target_identity="x#b",
            requested_baseline_ref="main",
            resolved_baseline_ref="a" * 40,
        ),
        _run(_ProbeMetrics(), passed=True),
        _run(_ProbeMetrics(infra_error="baseline broke"), passed=True),
        MetricPolicy(("area",), ("lut_count",)),
    )
    errors = comparison_report.canonical["comparison"]["basis_errors"]
    assert comparison_report.canonical["comparison"]["basis_valid"] is False
    assert errors[0] == "baseline infrastructure error: baseline broke"

    notes, failures = ImplementationFlow._baseline_error_notes(
        {"a": _ProbeMetrics(infra_error="baseline broke")}, {"b": comparison_report}
    )

    assert errors[1:] == [
        "current required metric 'lut_count' is unavailable",
        "baseline required metric 'lut_count' is unavailable",
    ]
    assert failures == [
        "baseline a: baseline broke",
        "comparison b: current required metric 'lut_count' is unavailable",
        "comparison b: baseline required metric 'lut_count' is unavailable",
    ]
    assert [line.split(" -- ")[0].strip() for line in notes] == [
        "baseline a: ERROR",
        "comparison b: ERROR",
        "comparison b: ERROR",
    ]
    assert notes[0].endswith("-- baseline broke")
    assert not any("baseline infrastructure error" in line for line in notes + failures)


def test_report_context_carries_refs_and_pair_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    """The report identity: refs, Targets and eda tool."""
    monkeypatch.setenv("BOOLEY_RUN_ID", "run-7")
    flow = _probe()
    flow._args = SimpleNamespace(baseline="main~1")
    flow._eda_tool = "tool-x"
    current, baseline = _ProbeMetrics(), _ProbeMetrics()

    flow._baseline_full_sha = "a" * 40
    with_baseline = flow._implementation_report("new", current, baseline, "short").canonical
    flow._baseline_full_sha = None
    short_ref = flow._implementation_report("new", current, baseline, "short").canonical
    without_baseline = flow._implementation_report("new", current, None, None).canonical

    comparison = with_baseline["comparison"]
    assert comparison["requested_ref"] == "main~1"
    assert comparison["resolved_ref"] == "a" * 40
    assert comparison["baseline_target"] == "old"
    assert comparison["baseline_target_identity"] == "acme:lib:dut:1#old"
    assert comparison["candidate_target_identity"] == "acme:lib:dut:1#new"
    assert comparison.get("baseline_reused") is False
    assert comparison.get("baseline_measurement_run_id") is None
    flow._baseline_full_sha = "a" * 40
    flow._reused_baseline = SimpleNamespace(run_id="measure-99")  # type: ignore[assignment]
    reused_canonical = flow._implementation_report("new", current, baseline, "short").canonical
    assert reused_canonical["comparison"]["baseline_reused"] is True
    assert reused_canonical["comparison"]["baseline_measurement_run_id"] == "measure-99"
    flow._reused_baseline = None
    assert short_ref["comparison"]["resolved_ref"] == "short"
    assert without_baseline["comparison"] is None
    for canonical in (with_baseline, without_baseline):
        identity = canonical["identity"]
        assert identity["flow"] == "fpga"
        assert identity["target"] == "new"
        assert identity["target_identity"] == "acme:lib:dut:1#new"
        assert identity["eda_tool"] == "tool-x"
        assert identity["invocation_run_id"] == "run-7"


def test_implementation_flows_are_memory_jobs() -> None:
    assert _probe()._resolve_job_class() == job_slots.CLASS_MEMORY


def test_flow_hooks_must_be_overridden() -> None:
    from booley.flows.implementation_flow import ImplementationFlow

    class _Bare(ImplementationFlow[FpgaRequest, _ProbeMetrics]):
        request_type = FpgaRequest
        argument_adapter = FpgaArguments
        name = "fpga"

    flow = _Bare()
    with pytest.raises(NotImplementedError):
        flow._build_implementation_report(None, None, None)  # type: ignore[arg-type]
    with pytest.raises(NotImplementedError):
        flow._target_report_payload("t", None, None, None, Path("x"))  # type: ignore[arg-type]


_FLOW_CLASSES = {"synth": AsicSynthesizeFlow, "fpga": FpgaImplFlow}


def _two_targets_one_baseline(
    name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Any, list[Any], Path, list[str]]:
    """A real Flow with Targets ``a`` and ``b`` both paired with baseline ``old``."""
    flow = _FLOW_CLASSES[name]()
    flow.parse_args(["--target", "a", "--work-dir", str(tmp_path), "--baseline", "v1"])
    worktree = tmp_path / "baseline-worktree"
    events: list[str] = []

    @contextmanager
    def fake_worktree(_root: Path, _ref: str, *, paired_project: object):
        events.append("enter")
        try:
            yield worktree
        finally:
            events.append("exit")

    def pair(candidate: str) -> Any:
        return SimpleNamespace(
            candidate=SimpleNamespace(selector=candidate, identity=f"{candidate}-id"),
            baseline=SimpleNamespace(selector="old", identity="old-id"),
        )

    module = "booley.flows.implementation_flow"
    monkeypatch.setattr(f"{module}.baseline_worktree", fake_worktree)
    monkeypatch.setattr(f"{module}.git_short_sha", lambda *_args: "abc1234")
    monkeypatch.setattr(f"{module}.git_full_sha", lambda *_args: "a" * 40)
    monkeypatch.setattr(f"{module}.baseline_execution_context", lambda *_args: ({}, {}))
    monkeypatch.setattr(flow, "_write_progress_report", lambda *_args, **_kwargs: None)
    return flow, [pair("a"), pair("b")], worktree, events


@pytest.mark.parametrize("name", ["synth", "fpga"])
def test_shared_baseline_target_runs_once(
    name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    flow, pairs, worktree, events = _two_targets_one_baseline(name, tmp_path, monkeypatch)
    ran: list[tuple[str, Path]] = []

    def run_target(target: str, _publish: Any) -> _ProbeMetrics:
        ran.append((target, Path(flow.args.work_dir)))
        return _ProbeMetrics()

    monkeypatch.setattr(flow, "_run_target", run_target)

    results, short_sha = flow._run_baseline_configs(pairs)

    assert ran == [("old", worktree)]
    assert short_sha == "abc1234"
    assert set(results) == {"a", "b"}
    assert results["a"] == results["b"]
    assert results["a"] is not results["b"]
    assert events == ["enter", "exit"]


@pytest.mark.parametrize(
    ("name", "failure"),
    [("synth", "run"), ("synth", "context"), ("fpga", "run"), ("fpga", "context")],
    ids=["synth-run", "synth-context", "fpga-run", "fpga-context"],
)
def test_baseline_failure_restores_selected_checkout(
    name: str, failure: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    flow, pairs, _worktree, events = _two_targets_one_baseline(name, tmp_path, monkeypatch)
    handles = {"a": object()}
    refs = {"a": object()}
    flow._target_handles = handles
    flow._target_execution_refs = refs
    flow._execution_role = "candidate"

    def run_target(_target: str, _publish: Any) -> _ProbeMetrics:
        raise RuntimeError("baseline crashed")

    def refuse_context(*_args: object) -> None:
        raise ImplementationComparisonError("baseline Target gone at ref")

    if failure == "run":
        monkeypatch.setattr(flow, "_run_target", run_target)
    else:
        monkeypatch.setattr(
            "booley.flows.implementation_flow.baseline_execution_context", refuse_context
        )

    if failure == "run":
        with pytest.raises(RuntimeError, match="baseline crashed"):
            flow._run_baseline_configs(pairs)
    else:
        outcome, short_sha = flow._run_baseline_configs(pairs)
        assert isinstance(outcome, EndpointOutcome)
        assert outcome.exit_code == EXIT_ERROR
        assert "baseline Target gone at ref" in outcome.report_text
        assert short_sha is None

    assert events == ["enter", "exit"]
    assert Path(flow.args.work_dir) == tmp_path
    assert flow._target_handles is handles
    assert flow._target_execution_refs is refs
    assert flow._execution_role == "candidate"


def test_base_run_target_leases_and_persists_baseline_log(tmp_path: Path) -> None:
    assert "_run_target" not in AsicSynthesizeFlow.__dict__
    assert "_run_target" not in FpgaImplFlow.__dict__

    flow = _probe(tmp_path)
    flow._project_root = tmp_path
    ended: list[str] = []
    published: list[_ProbeMetrics] = []
    flow._execute_target = lambda _target: (_ProbeMetrics(), "tool output\n")
    flow._infra_error_metrics = lambda msg: _ProbeMetrics(infra_error=msg)
    flow._finish_target_phases = ended.append

    flow._execution_role = "candidate"
    cand = flow._run_target("new", published.append)
    assert cand.log_path == ""
    assert not (work_root_for(tmp_path, "fpga", "new", variant="baseline") / "run.log").exists()

    worktree = tmp_path / "wt"
    worktree.mkdir()
    flow.args.work_dir = worktree
    flow._execution_role = "baseline"
    base_ok = flow._run_target("new", published.append)
    expected_rel = ".booley/.runtime/edalize/fpga/new-baseline/run.log"
    assert base_ok.log_path == expected_rel
    assert (tmp_path / expected_rel).read_text(encoding="utf-8") == "tool output\n"

    flow._get_timeout = lambda: 0
    with edam.work_root_lease(work_root_for(worktree, "fpga", "new"), timeout_s=hang_guard_s()):
        base_err = flow._run_target("new", published.append)
    assert "cannot lease" in base_err.infra_error
    assert base_err.log_path == expected_rel
    assert "cannot lease" in (tmp_path / expected_rel).read_text(encoding="utf-8")
    assert ended == ["new", "new", "new"]
    assert len(published) == 3


def _resolved_for_digest(
    root: Path,
    rtl: bytes,
    hdr: bytes,
    *,
    tb: bytes = b"tb1\n",
    tb_hdr: bytes = b"`define TB 1\n",
    sdc: bytes = b"c1\n",
) -> Any:
    from booley.fusesoc.fusesoc_registry import ResolvedFile, ResolvedTarget

    (root / "rtl").mkdir(parents=True, exist_ok=True)
    (root / "tb").mkdir(parents=True, exist_ok=True)
    for rel, body in (
        ("rtl/a.sv", rtl),
        ("rtl/defs.svh", hdr),
        ("rtl/tb.sv", tb),
        ("tb/defs.svh", tb_hdr),
        ("rtl/c.sdc", sdc),
    ):
        (root / rel).write_bytes(body)
    build_root = root / "build"
    build_root.mkdir(parents=True, exist_ok=True)
    return ResolvedTarget(
        name="a",
        vlnv="::demo:0",
        toplevel="dut",
        eda_tool="yosys",
        files=(
            ResolvedFile(name=str(root / "rtl/a.sv"), file_type="systemVerilogSource"),
            ResolvedFile(name="../rtl/defs.svh", file_type="systemVerilogSource", is_include=True),
            ResolvedFile(name="../rtl/tb.sv", file_type="systemVerilogSource", tags=("tb",)),
            ResolvedFile(
                name="../tb/defs.svh",
                file_type="systemVerilogSource",
                is_include=True,
                tags=("tb",),
            ),
            ResolvedFile(name="../rtl/c.sdc", file_type="SDC"),
        ),
        parameters={},
        build_root=build_root,
        edam_path=build_root / "demo.eda.yml",
    )


def test_resolved_rtl_source_digest_and_relative_includes(tmp_path: Path) -> None:
    from booley.flows.implementation_flow import resolved_rtl_source_digest
    from booley.fusesoc.fusesoc_registry import ResolvedFile, ResolvedTarget

    cur_dir, base_dir = tmp_path / "cur", tmp_path / "base"
    rtl_with_rel_inc = b'`include "../tb/defs.svh"\nmodule a; endmodule\n'
    d_cur = resolved_rtl_source_digest(
        _resolved_for_digest(cur_dir, rtl_with_rel_inc, b"`define X 1\n"), work_dir=cur_dir
    )
    d_same = resolved_rtl_source_digest(
        _resolved_for_digest(
            base_dir, rtl_with_rel_inc, b"`define X 1\n", tb=b"tb2\n", sdc=b"c2\n"
        ),
        work_dir=base_dir,
    )
    d_hdr = resolved_rtl_source_digest(
        _resolved_for_digest(base_dir, rtl_with_rel_inc, b"`define X 2\n"), work_dir=base_dir
    )
    d_rel_tb_hdr = resolved_rtl_source_digest(
        _resolved_for_digest(
            base_dir, rtl_with_rel_inc, b"`define X 1\n", tb_hdr=b"`define TB 2\n"
        ),
        work_dir=base_dir,
    )
    assert d_cur and d_cur == d_same and d_cur not in (d_hdr, d_rel_tb_hdr)

    for name, files in (
        ("e", (ResolvedFile(name="c.xdc", file_type="xdc"),)),
        ("m", (ResolvedFile(name="missing.sv", file_type="systemVerilogSource"),)),
    ):
        rt = ResolvedTarget(
            name=name,
            vlnv=f"::{name}:0",
            toplevel=name,
            eda_tool="yosys",
            files=files,
            parameters={},
            build_root=cur_dir / "build",
            edam_path=cur_dir / "build" / f"{name}.eda.yml",
        )
        assert resolved_rtl_source_digest(rt, work_dir=cur_dir) == ""


def test_self_compared_targets_and_stealth_gating(tmp_path: Path) -> None:
    from booley.flows.implementation_flow import self_compared_targets

    stealth_proj = tmp_path / "stealth"
    (stealth_proj / ".booley" / "cores").mkdir(parents=True)
    (stealth_proj / ".booley" / "booley.toml").write_bytes(b"[stealth]\nenabled = true\n")
    same_m = _ProbeMetrics(recipe_fingerprint="r1", rtl_source_digest="d1")
    diff_m = _ProbeMetrics(recipe_fingerprint="r2", rtl_source_digest="d1")
    err_m = _ProbeMetrics(recipe_fingerprint="r1", rtl_source_digest="d1", infra_error="boom")
    empty_m = _ProbeMetrics(recipe_fingerprint="r1", rtl_source_digest="")
    cur_map = {"alpha": same_m, "beta": diff_m, "err": err_m, "empty": empty_m, "renamed": same_m}
    base_map = {
        "alpha": same_m,
        "beta": same_m,
        "err": same_m,
        "empty": empty_m,
        "renamed": same_m,
    }
    pairs = (
        SimpleNamespace(
            baseline=SimpleNamespace(selector="alpha", identity="demo#alpha"),
            candidate=SimpleNamespace(selector="alpha", identity="demo#alpha"),
        ),
        SimpleNamespace(
            baseline=SimpleNamespace(selector="old", identity="demo#old"),
            candidate=SimpleNamespace(selector="renamed", identity="demo#renamed"),
        ),
    )
    assert self_compared_targets(stealth_proj, list(cur_map), cur_map, base_map, pairs=pairs) == (
        "alpha",
    )
    assert self_compared_targets(
        stealth_proj,
        list(cur_map),
        cur_map,
        {**base_map, "alpha": empty_m},
        pairs=pairs,
        reused_identical_rtl_targets=frozenset({"alpha", "beta", "renamed"}),
    ) == ("alpha",)

    for name, toml_bytes in (
        ("plain", None),
        ("disabled", b"[stealth]\nenabled = false\n"),
        ("omitted", b'[project]\nname = "x"\n'),
        ("corrupt", b"[stealth\n"),
    ):
        proj = tmp_path / name
        (proj / ".booley" / "cores").mkdir(parents=True)
        if toml_bytes is not None:
            (proj / ".booley" / "booley.toml").write_bytes(toml_bytes)
        assert self_compared_targets(proj, ["alpha"], {"alpha": same_m}, {"alpha": same_m}) == ()
