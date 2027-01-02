"""Tests for the built-in fpga Booley Flow."""

from __future__ import annotations

import copy
import dataclasses
import hashlib
import importlib.metadata
import io
import json
import math
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from collections import Counter
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest
import yaml

from booley.core.build_paths import work_root_for
from booley.evidence.timing import make_clock_timing, per_clock_to_json
from booley.flows import edam as edam_layer
from booley.flows import run_evidence
from booley.flows.base import SubprocessResult
from booley.flows.fpga.backends.vivado import edam as fpga_edam
from booley.flows.fpga.flow import FpgaImplFlow
from booley.flows.implementation_report_blocks import implementation_report_blocks
from booley.flows.job_estimates import JobRequest
from booley.flows.progress_lifecycle import abort_open_progress
from booley.flows.source_paths import ProjectSourcePaths
from booley.flows.target_parameters import ParameterValue
from booley.fusesoc import target_setup
from booley.fusesoc.launcher import launcher_command
from booley.fusesoc.target_setup import ResolvedFile, ResolvedTarget
from booley.mcp.base import EXIT_ERROR, EXIT_FAILURE, EXIT_SUCCESS
from booley.presentation.report_results import present_report
from booley.runtime import resource_history
from booley.runtime.endpoint_execution import EndpointOutcome
from booley.targets.catalog import TargetCatalog
from booley.targets.domain import FuseSocError, TargetHandle, TargetResolutionError
from tests.adapter_call_support import adapter_call
from tests.booley_checkouts_support import assert_booley_dir_classified
from tests.canned_process_support import canned_command
from tests.conftest import FeatureFlagHelper, TtyOut
from tests.flows.fpga.vivado_fake import (
    EDALIZE_LEAKS_HANDLE,
    FakeVivado,
    run_fpga,
    write_fpga_project,
)
from tests.flows.test_terminal_progress import observer, shown_steps
from tests.flows.work_root_lease_support import is_work_root_leased
from tests.git_support import git, repository
from tests.path_tool_fake import PathToolFake
from tests.subprocess_budget import run_bounded_child
from tests.target_test_support import install_lenient_target_catalog, make_target_handle
from tests.time_budget import hang_guard_s, scaled

# Modules the seam added or moved are imported where used, so this file collects on the
# base commit, where the red evidence runs it.
if TYPE_CHECKING:
    from booley.flows.fpga.metrics import FpgaMetrics

_REAL_CATALOG_BUILD = TargetCatalog.build
# Captured before the autouse fixtures patch them, so the real-fusesoc run can
# restore the genuine resolver and setup command.
_REAL_RESOLVE_HANDLE = target_setup.resolve_target_handle
_REAL_SETUP_HANDLE = target_setup.setup_command_for_handle


def _use_real_selection_and_setup(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(TargetCatalog, "build", _REAL_CATALOG_BUILD)
    monkeypatch.setattr(target_setup, "setup_command_for_handle", _REAL_SETUP_HANDLE)


def _layer_target_handle(project_root: Path | str, selector: str) -> TargetHandle:
    return make_target_handle(
        project_root, selector, flow="generic", eda_tool="vivado", drivable_by=("fpga",)
    )


@pytest.fixture(autouse=True)
def _lenient_target_selection(monkeypatch):
    """Pass-through target selection for these layer-focused tests.

    ``resolve_target_selection`` validates every token against a real .core
    surface. These unit tests mock the build/run layers and name ad-hoc targets
    (lite/full/...) without authoring cores, so give them pass-through
    selection — the .core-mandatory behavior itself is
    pinned in test_fusesoc_registry.py (test_no_core_rejects_any_token) and
    the .core-authoring integration tests.
    """

    install_lenient_target_catalog(
        monkeypatch, real_catalog_build=_REAL_CATALOG_BUILD, fallback_handle=_layer_target_handle
    )


@pytest.fixture()
def state_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    return tmp_path / "state.json"


def _write_project_config(tmp_path: Path, *, execution_lines: str = "") -> None:
    """Write the fixture project config.

    *execution_lines* can inject a retired spelling to exercise the hard
    migration error.
    """
    booley_dir = tmp_path / ".booley"
    (booley_dir / "config").mkdir(parents=True, exist_ok=True)
    (booley_dir / "config" / "booley.toml").write_text(
        "[jobs.seats]\nvivado = 1\n\n[flows.fpga]\n" + execution_lines, encoding="utf-8"
    )
    (booley_dir / "config" / "configs.toml").write_text(
        '[default]\ntop_module = "dut_top"\ndefines = ["CFG_DEFAULT"]\n', encoding="utf-8"
    )
    (tmp_path / "constraints").mkdir()
    (tmp_path / "constraints" / "timing.xdc").write_bytes(b"create_clock\n")
    (tmp_path / "rtl" / "include").mkdir(parents=True)
    (tmp_path / "rtl" / "include" / "defs.svh").write_bytes(b"`define FOO 1\n")
    (tmp_path / "rtl" / "top.sv").write_bytes(b"module dut_top; endmodule\n")
    (tmp_path / "rtl" / "legacy.v").write_bytes(b"module legacy; endmodule\n")
    (tmp_path / "rtl" / "modern.v").write_bytes(b"module modern; endmodule\n")


def _flow(tmp_path: Path, state_file: Path, *extra_args: str) -> FpgaImplFlow:
    return _fpga_flow(tmp_path, *extra_args)


def _fake_fpga_resolved(
    work_dir: Path, *, config: str = "default", toplevel: str = "dut_top"
) -> ResolvedTarget:
    """A ResolvedTarget shaped like a real vivado-flow EDAM.

    ``build_root`` is *work_dir* so each ``ResolvedFile.absolute()`` lands on the
    real file ``_write_project_config`` created — the Edalize ``configure()`` in
    the integration tests then sees genuine sources. The header is an
    ``is_include_file`` (surfaced as an include dir, not a source); the TB file
    is ``tb``-tagged and excluded from the vivado source set.
    """
    build_root = Path(work_dir)
    files = (
        ResolvedFile(
            name="rtl/include/defs.svh", file_type="systemVerilogSource", is_include=True
        ),
        ResolvedFile(name="rtl/top.sv", file_type="systemVerilogSource"),
        ResolvedFile(name="rtl/legacy.v", file_type="verilogSource"),
        # SystemVerilog in a .v file: the declared type, not the suffix, counts.
        ResolvedFile(name="rtl/modern.v", file_type="systemVerilogSource"),
        # XDC travels with the Target as a file_type:xdc fileset (the sole
        # source of truth; the legacy [flows.fpga].xdc key is gone). TB-tagged
        # constraints would be excluded, like sdc_files.
        ResolvedFile(name="constraints/timing.xdc", file_type="xdc"),
        ResolvedFile(name="tb/tb_top.sv", file_type="systemVerilogSource", tags=("tb",)),
    )
    params = {
        "WIDTH": {"datatype": "int", "paramtype": "vlogparam", "default": 8},
        "CFG_DEFAULT": {"datatype": "bool", "paramtype": "vlogdefine", "default": True},
    }
    return ResolvedTarget(
        name=config,
        vlnv="::fpga_demo:0",
        toplevel=toplevel,
        eda_tool="vivado",
        flow_options={"tool": "vivado", "part": "xc7a200tfbg484-1"},
        files=files,
        parameters=params,
        build_root=build_root,
        edam_path=build_root / "fpga_demo_0.eda.yml",
    )


def _exported(resolved: ResolvedTarget) -> ResolvedTarget:
    """Copy the sources into their own build root, as FuseSoC export does.

    The cache key covers every file in the build root, so a test of a cache hit
    needs one that run reports do not land in.
    """
    export = resolved.build_root / ".booley" / "build" / "fake-export"
    for item in resolved.rtl_files:  # the fixture writes no testbench file
        copy = export / item.name
        copy.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(resolved.build_root / item.name, copy)
    return dataclasses.replace(
        resolved, build_root=export, edam_path=export / resolved.edam_path.name
    )


@dataclasses.dataclass
class _Resolution:
    """What the stubbed FuseSoC resolution saw, and how a test bends its answer."""

    seen: list[tuple[str, Path, Path]] = dataclasses.field(default_factory=list)
    edit: Callable[[ResolvedTarget], ResolvedTarget] = lambda resolved: resolved
    errors: dict[str, Exception] = dataclasses.field(default_factory=dict)
    resolve: Callable[..., ResolvedTarget] | None = None


def _with_options(**options: object) -> Callable[[ResolvedTarget], ResolvedTarget]:
    return lambda resolved: dataclasses.replace(
        resolved, flow_options={**resolved.flow_options, **options}
    )


def _with_parameters(
    **parameters: dict[str, object],
) -> Callable[[ResolvedTarget], ResolvedTarget]:
    return lambda resolved: dataclasses.replace(resolved, parameters=parameters)


@pytest.fixture(autouse=True)
def resolution(_lenient_target_selection):
    """Default every test's FuseSoC resolution to a fake vivado-flow EDAM.

    Without it, preparation would shell out to a real ``fusesoc run --setup``
    against a project with no ``.core``. The stub resolves from the handle's
    Project Root, so a baseline commit export resolves its own files; tests bend the
    answer through the yielded ``_Resolution``.
    """
    resolution = _Resolution()

    def resolve(handle, *, build_root, **kwargs):
        root = Path(handle.project_root)
        resolution.seen.append((handle.selector, root, Path(build_root)))
        if handle.selector in resolution.errors:
            raise resolution.errors[handle.selector]
        if resolution.resolve is not None:
            return resolution.resolve(handle, build_root=build_root, **kwargs)
        return resolution.edit(_fake_fpga_resolved(root, config=handle.selector))

    with patch.object(target_setup, "resolve_target_handle", side_effect=resolve):
        yield resolution


@pytest.fixture
def vivado(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeVivado:
    """Run the whole FPGA Flow on real Edalize configure with a fake Vivado process."""
    return FakeVivado.install(monkeypatch, tmp_path, tmp_path)


def _fpga_flow(project: Path, *args: str, targets: str = "default") -> FpgaImplFlow:
    flow = adapter_call(FpgaImplFlow())
    flow.parse_args(
        [
            "--target",
            targets,
            "--work-dir",
            str(project),
            "--report-dir",
            str(project / "reports"),
            *args,
        ]
    )
    return flow


def _run_fpga(project: Path, *args: str, targets: str = "default"):
    """Run the Flow as the CLI does; return its outcome and ``fpga_default.json``'s ``implementation`` (or None)."""
    outcome = _fpga_flow(project, *args, targets=targets).execute_prepared().outcome
    report = project / "reports" / "fpga_default.json"
    if not report.exists():
        return outcome, None
    return outcome, json.loads(report.read_text(encoding="utf-8"))["implementation"]


def _run_fpga_steps(project: Path, *args: str):
    """``_run_fpga`` under a redirected observer; also return the steps it showed."""
    sink = observer(project, flow="fpga")
    with sink.installed():
        return *_run_fpga(project, *args), shown_steps(sink)


def _implementation(path: Path) -> dict:
    """The ``implementation`` object a per-Target report file holds as its only key."""
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert list(saved) == ["implementation"]
    return saved["implementation"]


def _project_tcl(project: Path, target: str = "default") -> str:
    tcl = work_root_for(project, "fpga", target) / f"fpga_{target}.tcl"
    return tcl.read_text(encoding="utf-8")


# Edalize leaves its Tcl file handle unclosed when it regenerates a project, and a
# second run of the same Target does exactly that.
_EDALIZE_LEAKS_HANDLE = pytest.mark.filterwarnings(
    "ignore::pytest.PytestUnraisableExceptionWarning"
)


@_EDALIZE_LEAKS_HANDLE
def test_cache_hit_omits_unauthenticated_shared_flow_log(
    tmp_path: Path, vivado: FakeVivado, resolution: _Resolution
) -> None:
    resolution.edit = _exported
    _write_project_config(tmp_path)
    _, _, steps = _run_fpga_steps(tmp_path)
    assert steps == ["configure", "Vivado running"]
    work_root = work_root_for(tmp_path, "fpga", "default")
    (work_root / "run.log").write_text("stale unrelated output", encoding="utf-8")

    _, report, steps = _run_fpga_steps(tmp_path)

    assert steps == ["configure", "verified build reuse"]
    assert report["cache"]["cached"] is True
    assert "log" not in report["artifacts"]
    assert len(vivado.calls()) == 1


@_EDALIZE_LEAKS_HANDLE
def test_numbered_log_publication_failure_does_not_skip_cache_store(
    tmp_path: Path, vivado: FakeVivado, resolution: _Resolution
) -> None:
    resolution.edit = _exported
    _write_project_config(tmp_path)
    with patch("booley.flows.fpga.flow.artifacts.publish_bytes", side_effect=OSError("disk full")):
        first, report = _run_fpga(tmp_path)
    assert first.exit_code == EXIT_SUCCESS
    assert "log" not in report["artifacts"]

    _, report = _run_fpga(tmp_path)

    assert report["cache"]["cached"] is True
    assert len(vivado.calls()) == 1


def test_fpga_label_carries_target_source_bytes(tmp_path: Path, vivado: FakeVivado) -> None:
    _write_project_config(tmp_path)
    # The Target's testbench file counts too: its size is known only if it exists.
    (tmp_path / "tb").mkdir()
    (tmp_path / "tb" / "tb_top.sv").write_bytes(b"module tb_top; endmodule\n")
    outcome, _ = _run_fpga(tmp_path)
    assert outcome.exit_code == EXIT_SUCCESS

    (record,) = resource_history.load_records(tmp_path / ".booley")
    assert record["key"]["target"] == "default"
    assert record["key"]["phase"] == "fpga_impl"
    assert record["source_bytes"] == 128  # the six fixture files resolved for the Target
    assert_booley_dir_classified(tmp_path / ".booley")


@pytest.mark.parametrize(
    ("returncode", "route", "exit_code", "outcome"),
    [
        (2, True, EXIT_SUCCESS, "exit_zero"),
        (1, False, EXIT_ERROR, "exit_nonzero"),
        (0, False, EXIT_ERROR, "exit_nonzero"),
    ],
    ids=["boardless", "no-route", "exit-zero-no-route"],
)
def test_fpga_impl_record_outcome_follows_route_completion(
    tmp_path: Path, vivado: FakeVivado, returncode: int, route: bool, exit_code: int, outcome: str
) -> None:
    _write_project_config(tmp_path)
    vivado.answer(returncode=returncode, route=route)

    run, _ = _run_fpga(tmp_path)

    assert run.exit_code == exit_code
    (record,) = resource_history.load_records(tmp_path / ".booley")
    assert (record["outcome"], record["returncode"]) == (outcome, returncode)


@pytest.mark.parametrize("named_state", [True, False], ids=["state-file", "no-state-file"])
@pytest.mark.parametrize(
    ("wns_ns", "returncode", "exit_code", "verdict"),
    [(0.2, 0, EXIT_SUCCESS, 0), (-0.01, 0, EXIT_FAILURE, 0), (0.2, 1, EXIT_ERROR, 2)],
    ids=["pass", "fail", "crash"],
)
def test_fpga_run_records_no_criterion(
    tmp_path: Path,
    state_file: Path,
    monkeypatch: pytest.MonkeyPatch,
    vivado: FakeVivado,
    wns_ns: float,
    returncode: int,
    exit_code: int,
    verdict: int,
    named_state: bool,
) -> None:
    """A hand-run FPGA Flow keeps its exit status and metric verdict, records no
    Criterion and writes no development-state or evidence file."""
    from booley.flows.metric_declarations import FlowMetricValues
    from booley.measurement.flow_metrics import report_metric_values
    from booley.measurement.metrics_file import Bound, TableRules
    from booley.measurement.verdicts import (
        FlowFailed,
        FlowValues,
        evaluate_table,
        measure_exit_code,
    )

    before = b'{"opaque": true}\n'
    if named_state:
        state_file.write_bytes(before)
        monkeypatch.setenv("BOOLEY_STATE_FILE", str(state_file))
    _write_project_config(tmp_path)
    # A run that exits non-zero does not route, so no report states these metrics.
    vivado.answer(
        returncode=returncode, metrics={"lut_count": 1200, "ff_count": 700, "wns_ns": wns_ns}
    )

    result, report = _run_fpga(tmp_path)

    assert result.exit_code == exit_code
    if wns_ns < 0:
        assert report["status"]["passed"] is False
        assert report["status"]["grade"] == "fail"
    if named_state:
        assert state_file.read_bytes() == before
    else:
        assert list(tmp_path.rglob("state.json")) == []
    assert not (tmp_path / "logs").exists()
    rules = TableRules(
        "t",
        "vlnv:x#t",
        "fpga",
        (Bound("lut_count_max", "lut_count", "max", 1500, None, None, None),),
        (),
    )
    values = report_metric_values("fpga", result.detail).get("default")
    outcome = (
        FlowValues(values, values.clocks)
        if isinstance(values, FlowMetricValues)
        else FlowFailed("fpga returned no values")
    )
    judged = evaluate_table(rules, outcome)
    assert measure_exit_code(item.verdict for item in judged) == verdict


def _git(repo: Path, *args: str) -> str:
    return run_bounded_child(["git", *args], cwd=repo, check=True).stdout.strip()


def _commit_project(tmp_path: Path) -> None:
    """Commit the fixture Project so ``--baseline HEAD`` has a revision to check out."""
    _write_project_config(tmp_path)
    (tmp_path / ".gitignore").write_bytes(
        b".booley/.runtime/\nreports/\nruntime/\nfake_vivado.py\nrun*.json\nvivado_calls.jsonl\n"
    )
    _git(tmp_path, "init", "-q")
    # Pin LF line endings so the baseline export matches the fixture bytes on Windows (core.autocrlf=true).
    _git(tmp_path, "config", "core.autocrlf", "false")
    _git(tmp_path, "config", "user.email", "t@example.com")
    _git(tmp_path, "config", "user.name", "Test")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "project")


def test_baseline_runs_the_candidate_target_at_the_baseline_revision(
    tmp_path: Path, vivado: FakeVivado, resolution: _Resolution
) -> None:
    _commit_project(tmp_path)
    flow = _fpga_flow(tmp_path, "--baseline", "HEAD")

    outcome = flow.execute_prepared().outcome

    assert outcome.exit_code == EXIT_SUCCESS
    report = _implementation(tmp_path / "reports/fpga_default.json")
    comparison = report["comparison"]
    assert (comparison["baseline_target"], comparison["candidate_target"]) == (
        "default",
        "default",
    )
    assert comparison["baseline"]["metrics"]["lut_count"] == 1
    # The fresh baseline's log sits at the path docs/user/FLOW-FPGA.md names.
    assert (tmp_path / ".booley/build/edalize/fpga/default-baseline/run.log").is_file()
    # Resolution saw the candidate Project, then the baseline export's copy.
    roots = [root.resolve() for selector, root, _ in resolution.seen if selector == "default"]
    assert roots[0] == tmp_path.resolve()
    assert any(root != tmp_path.resolve() for root in roots)
    assert (tmp_path / report["artifacts"]["live_dirs"]["build"]).is_dir()
    assert list(tmp_path.glob(".baseline-wt-*")) == []
    # The baseline recipe is planned at that revision before either side runs.
    plan, _ = _run_fpga(tmp_path, "--baseline", "HEAD", "--dry-run")
    baseline_units = [unit for unit in plan.detail["work_units"] if unit["role"] == "baseline"]
    assert [(unit["selector"], unit["revision"]) for unit in baseline_units] == [
        ("default", _git(tmp_path, "rev-parse", "HEAD"))
    ]
    assert flow.memory_job_requests((_layer_target_handle(tmp_path, "default"),)) == (
        JobRequest("fpga", "default"),
    )


def test_baseline_setup_records_keep_their_outcome_when_vivado_fails(
    tmp_path: Path, vivado: FakeVivado
) -> None:
    """Judging a Target's failed Vivado run must not rewrite its successful setups."""
    _commit_project(tmp_path)
    vivado.answer(returncode=1)
    real_resolve = target_setup.resolve_target_handle  # the autouse fake

    def resolve(handle, **kwargs):
        # The real resolver runs this command as the setup, through the Flow's runner.
        kwargs.get("runner", subprocess.run)(
            canned_command(SubprocessResult(returncode=0)),
            cwd=handle.project_root,
            env=dict(os.environ),
        )
        return real_resolve(handle, **kwargs)

    with patch.object(target_setup, "resolve_target_handle", side_effect=resolve):
        outcome = _fpga_flow(tmp_path, "--baseline", "HEAD").execute_prepared().outcome

    assert outcome.exit_code == EXIT_ERROR
    outcomes: dict[str, list[str]] = {}
    for record in resource_history.load_records(tmp_path / ".booley"):
        outcomes.setdefault(record["key"]["phase"], []).append(record["outcome"])
    assert outcomes["fpga_prepare"] == ["exit_zero"] * len(outcomes["fpga_prepare"])
    assert len(outcomes["fpga_prepare"]) == 4
    assert set(outcomes["fpga_impl"]) == {"exit_nonzero"}


@pytest.mark.parametrize(
    ("args", "edit", "profile", "mapping"),
    [
        pytest.param([], None, "balanced", {"applied": False}, id="default-profile"),
        pytest.param(
            ["--ppa-profile", "max_frequency"],
            _with_options(ppa_profile="compact"),
            "max_frequency",
            {
                "synthesis_strategy": "Flow_PerfOptimized_high",
                "implementation_strategy": "Performance_ExplorePostRoutePhysOpt",
            },
            id="call-profile-wins",
        ),
    ],
)
def test_dry_run_reports_the_resolved_recipe(
    tmp_path: Path, vivado: FakeVivado, resolution: _Resolution, args, edit, profile, mapping
) -> None:
    _write_project_config(tmp_path)
    resolution.edit = edit or resolution.edit

    outcome, _ = _run_fpga(tmp_path, "--dry-run", *args)

    assert outcome.exit_code == EXIT_SUCCESS
    (unit,) = outcome.detail["work_units"]
    assert (unit["role"], unit["selector"], unit["eda_tool"], unit["timeout_ms"]) == (
        "candidate",
        "default",
        "vivado",
        7_200_000,
    )
    assert unit["constraints"] == ["constraints/timing.xdc"]
    assert unit["sources"] == ["rtl/top.sv", "rtl/legacy.v", "rtl/modern.v"]
    assert unit["recipe"]["flow_options"]["part"] == "xc7a200tfbg484-1"
    assert unit["recipe"]["ppa_profile"]["name"] == profile
    assert {key: unit["recipe"]["ppa_profile"]["mapping"][key] for key in mapping} == mapping
    assert list(work_root_for(tmp_path, "fpga", "default").parent.glob(".plan-*")) == []
    assert len(vivado.calls()) == 0


def test_dry_run_setup_writes_only_inside_the_booley_directory(
    tmp_path: Path, vivado: FakeVivado, resolution: _Resolution
) -> None:
    _write_project_config(tmp_path)
    mine = tmp_path / ".booley-fpga-plan-mine" / "notes.txt"
    other = work_root_for(tmp_path, "fpga", "default").parent / ".plan-other" / "notes.txt"
    for path in (mine, other):
        path.parent.mkdir(parents=True)
        path.write_bytes(b"mine")
    (tmp_path / "runtime").mkdir(exist_ok=True)
    before = sorted(tmp_path.iterdir())
    during: list[list[str]] = []
    seen = resolution.edit

    def watch(resolved: ResolvedTarget) -> ResolvedTarget:
        during.append(sorted(tmp_path.iterdir()))
        return seen(resolved)

    resolution.edit = watch

    assert _run_fpga(tmp_path, "--dry-run")[0].exit_code == EXIT_SUCCESS
    assert _run_fpga(tmp_path)[0].exit_code == EXIT_SUCCESS
    assert during[0] == before
    assert [path.read_bytes() for path in (mine, other)] == [b"mine", b"mine"]


def test_dry_and_real_preparation_have_same_semantic_fingerprint(
    tmp_path: Path, vivado: FakeVivado
) -> None:
    _write_project_config(tmp_path)
    dry, _ = _run_fpga(tmp_path, "--dry-run", "--ppa-profile", "max_frequency")
    _, report = _run_fpga(tmp_path, "--ppa-profile", "max_frequency")

    assert dry.detail["work_units"][0]["recipe"] == report["recipe"]["snapshot"]


def test_run_rejects_non_fpga_axis_before_setup(tmp_path: Path, vivado: FakeVivado) -> None:
    """The FPGA endpoint must enforce the compatibility shown by target discovery."""
    _write_project_config(tmp_path)
    (tmp_path / "design.core").write_bytes(
        b"CAPI=2:\nname: ::design:0\n"
        b"filesets:\n  rtl:\n    files:\n"
        b"      - rtl/top.sv: {file_type: systemVerilogSource}\n"
        b"targets:\n  synth_core:\n    flow: generic\n"
        b"    flow_options: {tool: yosys}\n    filesets: [rtl]\n    toplevel: dut_top\n"
    )

    outcome, _ = _run_fpga(tmp_path, "--dry-run", targets="synth_core")

    assert outcome.exit_code == EXIT_ERROR
    assert "booley targets --for fpga" in outcome.report_text
    assert len(vivado.calls()) == 0


@pytest.mark.parametrize("args", [["--dry-run"], []], ids=["dry", "real"])
def test_source_inspection_fault_stops_dry_and_real_runs(
    tmp_path: Path, vivado: FakeVivado, args: list[str]
) -> None:
    """Dry-run and dispatch must cross the same source-inspection boundary."""
    _write_project_config(tmp_path)
    fault = FuseSocError("source inspection rejected")

    with patch.object(run_evidence, "capture_flow_source_evidence", side_effect=fault):
        outcome, _ = _run_fpga(tmp_path, *args)

    assert outcome.exit_code == EXIT_ERROR
    assert "source inspection rejected" in outcome.report_text
    for leaked in ("target=default", "part=", "top=", "xdc=", "sv_files=", "v_files="):
        assert leaked not in outcome.report_text
    assert len(vivado.calls()) == 0
    assert outcome.report_blocks is None
    if args:
        assert outcome.detail["work_units"] == []
        assert outcome.detail["aggregate_errors"] == [
            "candidate default: source inspection rejected"
        ]


def test_dry_run_reports_no_target_metadata_when_later_target_setup_fails(
    tmp_path: Path, vivado: FakeVivado, resolution: _Resolution
) -> None:
    _write_project_config(tmp_path)
    resolution.errors["bad"] = FuseSocError("setup rejected bad")

    outcome, _ = _run_fpga(tmp_path, "--dry-run", targets="good,bad")

    assert outcome.exit_code == EXIT_ERROR
    assert "setup rejected bad" in outcome.report_text
    assert [unit["selector"] for unit in outcome.detail["work_units"]] == ["good"]
    assert outcome.detail["aggregate_errors"] == ["candidate bad: setup rejected bad"]
    assert list(work_root_for(tmp_path, "fpga", "default").parent.glob(".plan-*")) == []


def test_profile_patch_precedes_out_of_context_and_is_idempotent(tmp_path: Path) -> None:
    """Each Tcl patch lands once however often it is applied, the profile first."""
    from booley.flows.fpga.backends.vivado.profiles import VIVADO_PROFILES

    tcl = tmp_path / "fpga_t.tcl"
    tcl.write_text("create_project fpga_t -force\n", encoding="utf-8")

    fpga_edam.apply_ppa_profile(tmp_path, "fpga_t", VIVADO_PROFILES["compact"])
    fpga_edam.apply_ppa_profile(tmp_path, "fpga_t", VIVADO_PROFILES["compact"])
    fpga_edam.enable_out_of_context(tmp_path, "fpga_t")
    fpga_edam.enable_out_of_context(tmp_path, "fpga_t")

    content = tcl.read_text(encoding="utf-8")
    assert content.count("portable FPGA ppa_profile = compact") == 1
    assert content.count("-mode out_of_context") == 1
    assert "set_property strategy Flow_AreaOptimized_high [get_runs synth_1]" in content
    assert "set_property strategy Area_Explore [get_runs impl_1]" in content
    assert content.index("set_property strategy") < content.index(
        "STEPS.SYNTH_DESIGN.ARGS.MORE OPTIONS"
    )


def test_balanced_profile_leaves_generated_tcl_byte_identical(tmp_path: Path) -> None:
    from booley.flows.fpga.backends.vivado.profiles import VIVADO_PROFILES

    tcl = tmp_path / "fpga_t.tcl"
    original = b"create_project fpga_t -force\n"
    tcl.write_bytes(original)

    fpga_edam.apply_ppa_profile(tmp_path, "fpga_t", VIVADO_PROFILES["balanced"])

    assert tcl.read_bytes() == original


def _apply_compact_to_missing_project(root: Path) -> None:
    from booley.flows.fpga.backends.vivado.profiles import VIVADO_PROFILES

    fpga_edam.apply_ppa_profile(root, "fpga_missing", VIVADO_PROFILES["compact"])


@pytest.mark.parametrize(
    ("patch_tcl", "message"),
    [
        (lambda root: fpga_edam.enable_out_of_context(root, "fpga_missing"), "out_of_context"),
        (_apply_compact_to_missing_project, r"ppa_profile 'compact'.*not found"),
    ],
    ids=["out-of-context", "profile"],
)
def test_missing_project_tcl_raises(tmp_path: Path, patch_tcl, message: str) -> None:
    """A missing project Tcl is a hard setup error (surfaces as infra_error)."""
    with pytest.raises(FileNotFoundError, match=message):
        patch_tcl(tmp_path)


def test_resolution_forwards_sources_top_and_defines(
    tmp_path: Path, vivado: FakeVivado, resolution: _Resolution
) -> None:
    """The resolved RTL sources, include dirs, top, and typed defines reach the
    project Tcl from the one resolved Target."""
    _write_project_config(tmp_path)

    outcome, _ = _run_fpga(tmp_path)

    assert outcome.exit_code == EXIT_SUCCESS
    assert len(resolution.seen) == 2
    plan_sel, plan_root, plan_build_root = resolution.seen[0]
    assert (plan_sel, plan_root) == ("default", tmp_path)
    assert "/.plan-" in plan_build_root.as_posix()
    selector, root, build_root = resolution.seen[1]
    assert (selector, root) == ("default", tmp_path)
    assert build_root.as_posix().endswith("fpga/default-fusesoc")
    # Sources keep Target order and declared types, whatever the suffix; the
    # include header is surfaced as a dir, never a compiled source.
    up = "../../../../../"
    assert [
        line
        for line in _project_tcl(tmp_path).splitlines()
        if line.startswith(("read_", "set_property"))
    ] == [
        "set_property part xc7a200tfbg484-1 [current_project]",
        "set_property generic {WIDTH=8 } [get_filesets sources_1]",
        "set_property verilog_define {CFG_DEFAULT=1 } [get_filesets sources_1]",
        f"read_verilog -sv {{{up}rtl/top.sv}}",
        f"read_verilog {{{up}rtl/legacy.v}}",
        f"read_verilog -sv {{{up}rtl/modern.v}}",
        f"read_xdc {{{up}constraints/timing.xdc}}",
        f"set_property include_dirs [list {up}rtl/include .] [get_filesets sources_1]",
        "set_property top dut_top [current_fileset]",
        "set_property source_mgmt_mode None [current_project]",
        "set_property STEPS.SYNTH_DESIGN.TCL.POST [file normalize [file join [file dirname "
        "[info script]] booley_structural_trace.tcl]] [get_runs synth_1]",
    ]


_DEFINES = {
    "SYNTH": {"paramtype": "vlogdefine", "default": True},
    "WIDTH": {"paramtype": "vlogdefine", "default": 16},
    "OFF": {"paramtype": "vlogdefine", "default": False},
    "NONE": {"paramtype": "vlogdefine"},
    "P": {"datatype": "int", "paramtype": "vlogparam", "default": 4},
    "X": {"paramtype": "plusarg", "default": "y"},
}


@pytest.mark.parametrize(
    ("parameters", "lines"),
    [
        pytest.param(
            _DEFINES,
            (
                "set_property verilog_define {SYNTH=1 WIDTH=16 } [get_filesets sources_1]",
                "set_property generic {P=4 } [get_filesets sources_1]",
            ),
            id="mixed",
        ),
        pytest.param({}, (), id="none"),
    ],
)
def test_vlogdefine_parameters_reach_the_project_tcl(
    tmp_path: Path, vivado: FakeVivado, resolution: _Resolution, parameters, lines
) -> None:
    """Only true or valued vlogdefine parameters become Verilog defines; a vlogparam
    is a generic."""
    _write_project_config(tmp_path)
    resolution.edit = _with_parameters(**parameters)

    outcome, _ = _run_fpga(tmp_path)

    assert outcome.exit_code == EXIT_SUCCESS
    tcl = _project_tcl(tmp_path)
    for line in lines:
        assert line in tcl.splitlines()
    if not lines:
        assert "verilog_define" not in tcl


def test_materialization_applies_profile_before_out_of_context(
    tmp_path: Path, vivado: FakeVivado, resolution: _Resolution
) -> None:
    _write_project_config(tmp_path)
    resolution.edit = _with_options(out_of_context=True)

    outcome, _ = _run_fpga(tmp_path, "--ppa-profile", "compact")

    assert outcome.exit_code == EXIT_SUCCESS
    tcl = _project_tcl(tmp_path)
    assert tcl.index("set_property strategy") < tcl.index("-mode out_of_context")


_SYNTH_WAIVERS = b"""
[[synth_waivers]]
module = "ro_wrap"
kind = "comb_loop"
reason = "ring oscillator"

[[synth_waivers]]
module = "icg"
kind = "latch"
reason = "clock gate"

[[synth_waivers]]
module = "icg"
kind = "comb_loop"
reason = "clock gate feedback"
"""
_RECORDED_TRACE = (
    Path(__file__).resolve().parents[2]
    / "fixtures"
    / "vivado_structural"
    / "booley_structural_findings.txt"
)


def _waive_ro_and_icg(project: Path) -> None:
    """List three Synth Waivers over two modules."""
    toml = project / ".booley" / "config" / "booley.toml"
    toml.write_bytes(toml.read_bytes() + _SYNTH_WAIVERS)


def test_synth_waiver_trace_is_always_added(
    tmp_path: Path, vivado: FakeVivado, resolution: _Resolution
) -> None:
    _write_project_config(tmp_path)
    _waive_ro_and_icg(tmp_path)
    resolution.edit = _with_options(out_of_context=True)

    outcome, _ = _run_fpga(tmp_path, "--ppa-profile", "compact")

    assert outcome.exit_code == EXIT_SUCCESS
    work_root = work_root_for(tmp_path, "fpga", "default")
    tcl = _project_tcl(tmp_path)
    xdc = work_root / "booley_synth_waivers.xdc"
    kept = re.findall(r"KEEP_HIERARCHY TRUE .*ORIG_REF_NAME == (\w+) ", xdc.read_text("utf-8"))
    assert kept == ["icg", "ro_wrap"]
    hook = tcl.index("STEPS.SYNTH_DESIGN.TCL.POST")
    assert tcl.index("set_property strategy") < hook < tcl.index("-mode out_of_context")
    assert "add_files -fileset constrs_1 -norecurse $booley_waiver_xdc" in tcl


_TRACE_FILE = "booley_structural_findings.txt"
# An owner the hook could not name: the instance is known, its module is not.
_UNATTRIBUTED_LATCH = "BOOLEY_STRUCTURAL\tlatch\tu_x/q_reg\tu_x\t"


def _recorded_trace(*picks: tuple[str, str]) -> str:
    """The recorded trace's lines for each ``(kind, latch cell or violation number)``, and its scopes."""
    lines = _RECORDED_TRACE.read_bytes().decode("utf-8").splitlines()
    return "".join(
        f"{line}\n"
        for line in lines
        if line.split("\t")[1] == "scope" or tuple(line.split("\t")[1:3]) in picks
    )


def _judge_with(project: Path, *waivers: tuple[str, str, str]) -> None:
    """List *waivers* as ``(module, kind, reason)``."""
    entries = "".join(
        f'\n[[synth_waivers]]\nmodule = "{module}"\nkind = "{kind}"\nreason = "{reason}"\n'
        for module, kind, reason in waivers
    )
    (project / ".booley" / "config" / "booley.toml").write_bytes(
        (f"[jobs.seats]\nvivado = 1\n\n[flows.fpga]\n{entries}").encode()
    )


_ICG_LATCH = ("icg", "latch", "clock gate")
_RO_LOOP = ("ro_wrap", "comb_loop", "ring oscillator")


@pytest.mark.parametrize(
    ("trace", "waivers", "passed", "rows", "absent"),
    [
        pytest.param(
            _recorded_trace(("latch", "u_icg/en_l_reg")),
            [_ICG_LATCH],
            True,
            ["WAIVED -- latch in icg (u_icg): clock gate"],
            (),
            id="waived-icg-latch",
        ),
        pytest.param(
            _recorded_trace(("loop", "5"), ("loop", "6")),
            [_RO_LOOP],
            True,
            [
                "WAIVED -- comb_loop in ro_wrap (u_mid/u_ro): ring oscillator",
                "WAIVED -- comb_loop in ro_wrap (u_ro0): ring oscillator",
            ],
            (),
            id="waived-ring-oscillator",
        ),
        pytest.param(
            _recorded_trace(("latch", "u_ib/q_reg")),
            [("inc_a", "latch", "incrementer hold")],
            False,
            ["CRITICAL -- latch in inc_b (u_ib)", 'module = "inc_b"'],
            (),
            id="unwaived-latch",
        ),
        pytest.param(
            _recorded_trace(("loop", "3")),
            [],
            False,
            [
                "CRITICAL -- comb_loop in top (top)",
                "Vivado may have flattened",
                "leaf wrapper module",
                "[[synth_waivers]]",
                "booley flow synth",
            ],
            ('module = "top"', "    [[synth_waivers]]"),
            id="unwaived-loop",
        ),
        pytest.param(
            _recorded_trace(("loop", "4")),
            [("al", "latch", "latch body")],
            False,
            [
                "CRITICAL -- comb_loop in al (u_al)",
                '    [[synth_waivers]]\n    module = "al"\n    kind = "comb_loop"',
            ],
            ("Vivado may have flattened",),
            id="constraint-allowed-loop",
        ),
        pytest.param(
            _recorded_trace(("loop", "9")),
            [_RO_LOOP],
            False,
            [
                "CRITICAL -- comb_loop in top (top): top (top), u_ro2 (ro_wrap)",
                "Vivado may have flattened",
            ],
            ('module = "top"',),
            id="loop-across-instances",
        ),
        pytest.param(
            _recorded_trace(("loop", "11")),
            [("ring_ro", "comb_loop", "ring of stages")],
            True,
            ["WAIVED -- comb_loop in ring_ro (u_ring): ring of stages"],
            ("is unused",),
            id="waived-ring-of-instances",
        ),
        pytest.param(
            _recorded_trace(("loop", "10")),
            [("ro_inv", "comb_loop", "stage")],
            False,
            [
                "CRITICAL -- comb_loop in top (top): u_t0 (ro_inv), u_t1 (ro_inv)",
                "Vivado may have flattened",
            ],
            ('module = "top"',),
            id="siblings-under-top",
        ),
        pytest.param(
            f"{_UNATTRIBUTED_LATCH}\n",
            [],
            False,
            ["CRITICAL -- latch in unattributed (u_x)"],
            (),
            id="unattributed-latch",
        ),
        pytest.param(
            _recorded_trace(("multi_driven", "1")),
            [("top", "latch", "top latch"), ("top", "comb_loop", "top loop")],
            False,
            ["CRITICAL -- multi_driven in top (top)"],
            # No Synth Waiver can accept a multi-driven net, so none is offered.
            ("[[synth_waivers]]",),
            id="multi-driven-net",
        ),
        pytest.param(
            _recorded_trace(("latch", "u_icg/en_l_reg")),
            [_ICG_LATCH, ("absent", "latch", "gone")],
            True,
            [
                "WAIVED -- latch in icg (u_icg): clock gate",
                "NOTE -- Synth Waiver absent (latch) is unused",
            ],
            (),
            id="unused-waiver",
        ),
    ],
)
def test_synth_waivers_judge_each_fpga_finding(
    tmp_path: Path,
    vivado: FakeVivado,
    trace: str,
    waivers: list[tuple[str, str, str]],
    passed: bool,
    rows: list[str],
    absent: Sequence[str],
) -> None:
    """Only the trace can fail a case: the fake's latch and loop counts stay 0."""
    _write_project_config(tmp_path)
    _judge_with(tmp_path, *waivers)
    vivado.answer(synth={_TRACE_FILE: trace})

    outcome, report = _run_fpga(tmp_path)

    assert outcome.exit_code == (EXIT_SUCCESS if passed else EXIT_FAILURE), outcome.report_text
    assert report["status"]["passed"] is passed
    for row in rows:
        assert row in outcome.report_text
    for forbidden in absent:
        assert forbidden not in outcome.report_text


@_EDALIZE_LEAKS_HANDLE
@pytest.mark.parametrize(
    ("trace", "second_waivers", "verdicts", "second_cached", "calls"),
    [
        pytest.param(None, [_ICG_LATCH], (False, False), False, 2, id="missing"),
        pytest.param("", [_ICG_LATCH], (True, True), True, 1, id="clean"),
        pytest.param(
            _recorded_trace(("latch", "u_icg/en_l_reg")),
            [_ICG_LATCH],
            (True, True),
            True,
            1,
            id="waived",
        ),
        pytest.param(
            _recorded_trace(("latch", "u_icg/en_l_reg")),
            [("icg", "comb_loop", "clock gate feedback")],
            (True, False),
            False,
            2,
            id="waiver-kind-changed",
        ),
    ],
)
def test_judged_fpga_run_needs_its_trace_fresh_and_cached(
    tmp_path: Path,
    vivado: FakeVivado,
    resolution: _Resolution,
    trace: str | None,
    second_waivers: list[tuple[str, str, str]],
    verdicts: tuple[bool, bool],
    second_cached: bool,
    calls: int,
) -> None:
    """A missing trace fails both runs; an empty one passes and is reused like any other."""
    resolution.edit = _exported
    _write_project_config(tmp_path)
    _judge_with(tmp_path, _ICG_LATCH)
    vivado.answer(synth={} if trace is None else {_TRACE_FILE: trace})

    first, first_report = _run_fpga(tmp_path)
    _judge_with(tmp_path, *second_waivers)
    second, second_report = _run_fpga(tmp_path)

    assert (first_report["status"]["passed"], second_report["status"]["passed"]) == verdicts
    assert second_report["cache"]["cached"] is second_cached
    assert len(vivado.calls()) == calls
    if trace is None:
        for outcome, report in ((first, first_report), (second, second_report)):
            assert "Synth Waiver netlist trace did not complete" in outcome.report_text
            reasons = report["status"]["failure_reasons"]
            assert any("Synth Waiver netlist trace did not complete" in r for r in reasons)
    if trace and second_cached:
        assert "WAIVED -- latch in icg (u_icg): clock gate" in second.report_text


@pytest.mark.parametrize("key", ["expected_latches", "expected_comb_loops"])
def test_synth_waivers_refuse_the_fpga_expected_keys(
    tmp_path: Path, vivado: FakeVivado, key: str
) -> None:
    _write_project_config(tmp_path, execution_lines=f"{key} = 1\n")
    _waive_ro_and_icg(tmp_path)

    outcome, _ = _run_fpga(tmp_path)

    assert outcome.exit_code == EXIT_ERROR
    assert outcome.refused is True
    assert f"[flows.fpga].{key}" in outcome.report_text
    assert "[[synth_waivers]]" in outcome.report_text
    assert vivado.calls() == []


def test_invalid_synth_waiver_list_refuses_the_fpga_run(
    tmp_path: Path, vivado: FakeVivado
) -> None:
    _write_project_config(tmp_path)
    _judge_with(tmp_path, ("icg", "latchy", "clock gate"))

    outcome, _ = _run_fpga(tmp_path)

    assert (outcome.exit_code, outcome.refused) == (EXIT_ERROR, True)
    assert outcome.report_text.startswith("fpga: booley.toml [[synth_waivers]] entry 1")
    assert vivado.calls() == []


def test_judged_run_fails_on_the_drc_multi_driven_count_alone(
    tmp_path: Path, vivado: FakeVivado
) -> None:
    """The DRC count stays fail-closed when the trace names no multi-driven net."""
    _write_project_config(tmp_path)
    _judge_with(tmp_path)
    vivado.answer(synth={_TRACE_FILE: ""}, metrics={"multi_driven_count": 2})

    outcome, report = _run_fpga(tmp_path)

    assert outcome.exit_code == EXIT_FAILURE, outcome.report_text
    assert report["status"]["passed"] is False
    assert "critical conditions: 2 multi-driven" in outcome.report_text
    reasons = report["status"]["failure_reasons"]
    assert reasons == ["critical structural conditions were detected: 2 multi-driven"]


def _without_xdc(resolved: ResolvedTarget) -> ResolvedTarget:
    files = tuple(f for f in resolved.files if f.file_type != "xdc")
    return dataclasses.replace(resolved, files=files)


def _refuse_configure(*_args, **_kwargs):
    raise RuntimeError("edalize rejected")


@pytest.mark.parametrize(
    ("edit", "error", "configure", "message"),
    [
        pytest.param(
            _with_options(out_of_context="false"),
            None,
            None,
            "out_of_context must be a boolean",
            id="string-ooc",
        ),
        pytest.param(
            _with_options(part=123),
            None,
            None,
            "FPGA part must be a non-empty string",
            id="non-string-part",
        ),
        pytest.param(_without_xdc, None, None, "no FPGA constraints", id="missing-xdc"),
        pytest.param(
            None,
            TargetResolutionError("no such target"),
            None,
            "fpga planning failed",
            id="resolution-error",
        ),
        pytest.param(
            None,
            None,
            _refuse_configure,
            "fpga setup failed: edalize rejected",
            id="configure-error",
        ),
    ],
)
def test_invalid_target_recipe_fails_before_vivado(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    vivado: FakeVivado,
    resolution: _Resolution,
    edit,
    error,
    configure,
    message: str,
) -> None:
    """Wrong-typed or missing Target build inputs fail loudly at the trust boundary.

    A string ``"false"`` is truthy and would otherwise *enable* out-of-context mode.
    """
    _write_project_config(tmp_path)
    resolution.edit = edit or resolution.edit
    if error:
        resolution.errors["default"] = error
    if configure:
        monkeypatch.setattr(edam_layer, "configure", configure)

    outcome, _ = _run_fpga(tmp_path)

    assert outcome.exit_code == EXIT_ERROR
    assert message in outcome.report_text
    assert len(vivado.calls()) == 0


@pytest.mark.parametrize(
    ("tool", "mixed", "accepted"),
    [
        ("bogus", False, "vivado"),
        ("verilator", False, "vivado"),
        ("bogus", True, "vivado"),
        ("False", False, "vivado"),
        ("0", False, "vivado"),
        ("nextpnr", False, "vivado"),
        ("bogus", False, "vivado, nextpnr"),
    ],
    ids=["bogus", "verilator", "mixed", "false", "zero", "nextpnr-flag-off", "nextpnr-flag-on"],
)
def test_unsupported_tool_is_an_error_naming_the_accepted_values(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    resolution: _Resolution,
    feature_flags: FeatureFlagHelper,
    tool,
    mixed,
    accepted,
) -> None:
    """Selection precedes FuseSoC setup and Seat admission: neither hides the ``ERROR``."""
    _use_real_selection_and_setup(monkeypatch)
    resolution.resolve = lambda handle, **kwargs: _REAL_RESOLVE_HANDLE(
        handle, fusesoc_cmd=launcher_command(), **kwargs
    )
    project = write_fpga_project(tmp_path / "project")
    core = (project / "demo.core").read_text(encoding="utf-8")
    edited = core.replace("tool: vivado, part", f"tool: {tool}, part")
    if mixed:  # a second Target beside the supported one
        edited = core + edited[edited.index("  fpga:") :].replace("fpga:", "fpga_b:", 1)
    (project / "demo.core").write_bytes(edited.encode())
    (project / ".booley/config/booley.toml").write_bytes(b"[flows.fpga]\n")  # no Seat Cap
    if "nextpnr" in accepted:
        feature_flags.enable(project / ".booley", "fpga-nextpnr")
    vivado = FakeVivado.install(monkeypatch, project)

    outcome, _ = run_fpga(project, *(["--target", "fpga_b"] if mixed else []))

    assert outcome.exit_code == EXIT_ERROR
    assert (
        f"'{tool}' is not supported; accepted values: {accepted}\n" in f"{outcome.report_text}\n"
    )
    assert vivado.calls() == []


_ECP5 = "tool: nextpnr, part: LFE5U-25F-6BG381C"
_LPF = 'FREQUENCY PORT "clk" 200 MHZ;  # not PERIOD;'


@pytest.fixture
def nextpnr_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, resolution: _Resolution
) -> Path:
    """A committed Project whose ``fpga`` Target real FuseSoC resolves for nextpnr.

    It enables no Feature Flag and gives no Seat Cap. The constraints file's name does
    not tell its format: only ``file_type`` does.
    """
    _use_real_selection_and_setup(monkeypatch)
    resolution.resolve = lambda handle, **kwargs: _REAL_RESOLVE_HANDLE(
        handle, fusesoc_cmd=launcher_command(), **kwargs
    )
    project = write_fpga_project(tmp_path / "project")
    _edit(project, "tool: vivado, part: xc7a35tcpg236-1", _ECP5)
    _edit(project, "file_type: xdc", "file_type: LPF")
    (project / "timing.xdc").write_bytes(f"{_LPF}\n".encode())
    (project / ".booley/config/booley.toml").write_bytes(b"[flows.fpga]\n")
    git(project, "init", "-q")
    git(project, "add", "-A")
    git(project, "commit", "-qm", "project")
    FakeVivado.install(monkeypatch, project)
    return project


def _edit(project: Path, old: str, new: str) -> None:
    path = project / ("timing.xdc" if old == _LPF else "demo.core")
    text = path.read_text(encoding="utf-8")
    assert old in text
    path.write_bytes(text.replace(old, new).encode())


def test_nextpnr_dry_run_plans_an_ecp5_target(
    nextpnr_project: Path, feature_flags: FeatureFlagHelper
) -> None:
    feature_flags.enable(nextpnr_project / ".booley", "fpga-nextpnr")

    outcome, _ = run_fpga(nextpnr_project, "--dry-run")

    assert outcome.exit_code == EXIT_SUCCESS, outcome.report_text
    (unit,) = outcome.detail["work_units"]
    assert unit["eda_tool"] == "nextpnr"
    assert [Path(path).name for path in unit["constraints"]] == ["timing.xdc"]
    # ADR 0115 has Booley fix and record the placer seed.
    assert unit["recipe"]["ppa_profile"] == {
        "name": "balanced",
        "adapter": "nextpnr",
        "mapping": {"placer_seed": 1, "synth_options": []},
    }
    # Booley sets the ``arch`` Edalize requires, so a written one changes nothing.
    _edit(nextpnr_project, _ECP5, f"{_ECP5}, arch: ice40")
    written, _ = run_fpga(nextpnr_project, "--dry-run")
    assert written.detail["work_units"] == [unit]


def test_nextpnr_trellis_target_is_set_up_as_written(
    nextpnr_project: Path, feature_flags: FeatureFlagHelper
) -> None:
    """``trellis`` fixes ``arch`` itself and refuses it as an argument."""
    _edit(nextpnr_project, "flow: generic", "flow: trellis")
    feature_flags.enable(nextpnr_project / ".booley", "fpga-nextpnr")

    outcome, _ = run_fpga(nextpnr_project, "--dry-run")

    assert outcome.exit_code == EXIT_SUCCESS, outcome.report_text


@pytest.mark.parametrize(
    ("old", "new", "args", "message"),
    [
        (
            "",
            "",
            ["--ppa-profile", "max_frequency"],
            "no measured setting reached its goal on most designs "
            "(https://github.com/boldaxolotl/booley/issues/8306); use 'compact' or 'balanced'",
        ),
        # The extension does not make a constraints file: an XDC is no LPF.
        ("file_type: LPF", "file_type: xdc", [], "Add a `file_type: LPF` fileset"),
        ("LFE5U-25F-6BG381C", "xc7a35tcpg236-1", [], "families: Lattice ECP5"),
        ("LFE5U-25F-6BG381C", "LFE5U-45F-6BG756C", [], "families: Lattice ECP5"),
        ("LFE5U-25F-6BG381C", "LFE5UM5G-45F-7BG381C", [], "families: Lattice ECP5"),
        ("LFE5U-25F-6BG381C", "iCE40HX8K, out_of_context: true", [], "no out-of-context mode"),
        (
            _ECP5,
            "tool: vivado, part: xc7a35tcpg236-1",
            ["--dry-run", "--baseline", "HEAD"],
            "the baseline builds with nextpnr and the current Target with vivado",
        ),
        (_ECP5, f"{_ECP5}, frontend: yosys", [], "frontend must be one of sv2v, slang, verilog"),
        (
            _ECP5,
            f"{_ECP5}, frontend: verilog",
            [],
            "but frontend 'verilog' reads only plain Verilog",
        ),
        (_ECP5, f"{_ECP5}, slang_options: []", [], "slang_options must be a non-empty list"),
        # nextpnr skips the last two without a word.
        (_LPF, "FREQUENCY 100 MHZ;", [], "ignores the clock constraint 'FREQUENCY 100 MHZ'"),
        (_LPF, 'PERIOD PORT "clk" 10 NS;', [], "ignores the clock constraint 'PERIOD PORT"),
        (_LPF, 'frequency port "clk" 9 mhz;', [], "ignores the clock constraint 'frequency port"),
        # Swallowed by the command before it, not ASCII, or followed by more words.
        (_LPF, f"BLOCK RESETPATHS\n{_LPF}", [], "ignores the clock constraint 'BLOCK"),
        (_LPF, f"\ufeff{_LPF}", [], "ignores the clock constraint"),
        (_LPF, _LPF.replace(" ", "\u00a0", 1), [], "ignores the clock constraint"),
        (_LPF, _LPF.replace(";", f" {_LPF}"), [], "ignores the clock constraint"),
    ],
    ids=[
        "max-frequency",
        "no-lpf",
        "other-family",
        "package-the-device-lacks",
        "speed-grade-5g-lacks",
        "out-of-context-on-another-family",
        "baseline-of-another-tool-set",
        "frontend",
        "verilog-frontend",
        "slang-options",
        "frequency-of-nothing",
        "period",
        "lower-case-frequency",
        "no-semicolon",
        "byte-order-mark",
        "no-break-space",
        "two-in-one",
    ],
)
def test_nextpnr_run_is_refused(
    nextpnr_project: Path, feature_flags: FeatureFlagHelper, old, new, args, message
) -> None:
    _edit(nextpnr_project, old, new)
    # After the commit: a baseline export carries no flag, so it reads this checkout's.
    feature_flags.enable(nextpnr_project / ".booley", "fpga-nextpnr")

    outcome, _ = run_fpga(nextpnr_project, *args)

    assert outcome.exit_code == EXIT_ERROR
    assert message in outcome.report_text
    assert "is not supported" not in outcome.report_text


_ICE40 = "tool: nextpnr, part: iCE40HX8K-CT256"


@pytest.fixture
def ice40_project(nextpnr_project: Path) -> Path:
    """:func:`nextpnr_project` for an iCE40 part."""
    _edit(nextpnr_project, _ECP5, _ICE40)
    _edit(nextpnr_project, "file_type: LPF", "file_type: PCF")
    _edit(nextpnr_project, _LPF, "set_frequency clk 200 MHz # not 200kHz")
    return nextpnr_project


def test_nextpnr_ice40_target_is_planned_only_with_the_flag(
    nextpnr_project: Path, feature_flags: FeatureFlagHelper, request: pytest.FixtureRequest
) -> None:
    ecp5, _ = run_fpga(nextpnr_project, "--dry-run")
    project = request.getfixturevalue("ice40_project")
    refused, _ = run_fpga(project, "--dry-run")
    assert refused.exit_code == EXIT_ERROR
    assert refused.report_text == ecp5.report_text
    feature_flags.enable(project / ".booley", "fpga-nextpnr")

    planned, _ = run_fpga(project, "--dry-run")

    assert planned.exit_code == EXIT_SUCCESS, planned.report_text
    (unit,) = planned.detail["work_units"]
    assert unit["recipe"]["flow_options"]["arch"] == "ice40"
    _edit(project, _ICE40, f"{_ICE40}, out_of_context: true")
    out_of_context, _ = run_fpga(project, "--dry-run")
    assert out_of_context.exit_code == EXIT_ERROR
    assert "has no out-of-context mode" in out_of_context.report_text


@pytest.mark.parametrize(
    ("old", "new", "args", "message"),
    [
        ("HX8K-CT256", "HX8K-SG48", [], "iCE40 (iCE40LP, iCE40HX, iCE40UP, iCE5LP)"),
        ("HX8K-CT256", "UL1K-SWG16", [], "iCE40 (iCE40LP, iCE40HX, iCE40UP, iCE5LP)"),
        ("file_type: PCF", "file_type: LPF", [], "Add a `file_type: PCF` fileset"),
        ("", "", ["--ppa-profile", "compact"], "'compact' is not measured for iCE40"),
        ("", "", ["--ppa-profile", "max_frequency"], "use 'balanced'"),
        *(
            (_LPF, constraint, [], f"misreads the clock constraint {constraint!r}")
            for constraint in (
                *("set_frequency clk 100kHz", "set_frequency clk 100 kHz"),
                *("set_frequency clk 1,000", "set_frequency clk 0", "set_frequency clk"),
                "set_io clk J3 set_frequency clk 900",
            )
        ),
    ],
    ids=[
        *("package-the-device-lacks", "unknown-device", "no-pcf", "compact", "max-frequency"),
        *("glued-unit", "other-unit", "thousands", "zero", "no-number", "after-set-io"),
    ],
)
def test_nextpnr_ice40_run_is_refused(
    ice40_project: Path, feature_flags: FeatureFlagHelper, old, new, args, message
) -> None:
    if old == _LPF:
        (ice40_project / "timing.xdc").write_bytes(new.encode())
    else:
        _edit(ice40_project, old, new)
    feature_flags.enable(ice40_project / ".booley", "fpga-nextpnr")

    outcome, _ = run_fpga(ice40_project, *args)

    assert outcome.exit_code == EXIT_ERROR
    assert message in outcome.report_text


_NEXTPNR_STRUCTURES = json.loads(
    (Path(__file__).parents[2] / "fixtures/nextpnr_structural/recorded.json").read_text("utf-8")
)
_REJECTED = "ERROR: Found 1 problems in 'check -assert'."
_LOOPS = "ERROR: Timing analysis failed due to combinational loops."
_EMPTY_NETLIST = {"modules": {"top": {"cells": {}, "netnames": {}}}}
_CLEAN_STRUCTURE = {
    "structure.json": _EMPTY_NETLIST,
    "elaborated.json": _EMPTY_NETLIST,
    "drivers.txt": "",
}


def _ecp5_answer(
    *, clk: float | None = 200, g: float | None = 200, g_pin: str = "a", **answer: object
) -> dict:
    """nextpnr's answer for clocks ``clk``, from pin ``a``, and ``g[1]``, from *g_pin*.

    One enable gates both. A target of 12 MHz is nextpnr's default for a clock without a
    constraint; ``None`` is a constrained clock with no path of its own, which
    ``report.json`` leaves out.
    """
    rows = {"$glbnet$clk$TRELLIS_IO_IN": clk, "$glbnet$g[1]": g}
    bels = {"TRELLIS_COMB": 75, "TRELLIS_FF": 96, "DP16KD": 2, "MULT18X18D": 1}
    ends = answer.get("crossing", ("posedge", "posedge", 4.0))
    nets = {"a": [2], "b": [3], "enable": [4], "clk": [5], "g": ["0", 6], "half": [7]}
    constrained = [*answer.get("roots", ("a", "b"))]
    constrained += [*(["clk"] if clk != 12 else []), *(["g[1]"] if g != 12 else [])]
    targets = {"clk": clk or 200, "g[1]": g or 200}
    log = [
        f"Info: constraining clock net '{net}' to {targets.get(net, 200):.2f} MHz"
        for net in constrained
    ]
    gates = {
        str(output): {
            "type": cell,
            "port_directions": {clock: "input", "B": "input", "C0": "input", out: "output"},
            "connections": {clock: nets[pin][-1:], "B": nets[side], "C0": ["1"], out: [output]},
            # A LUT gives A & B.
            "parameters": {
                "INIT": "1000" * 4,
                **(answer.get("parameters", {}) if output == 6 else {}),
            },
        }
        for pin, side, output, (cell, clock, out) in (
            (answer.get("clk_pin", "a"), "enable", 5, ("LUT4", "A", "Z")),
            (g_pin, answer.get("side", "enable"), 6, answer.get("gate", ("LUT4", "A", "Z"))),
        )
    }
    # ``half`` is ``a`` a half turn late, from a PLL of its own.
    gates["7"] = {
        "type": "EHXPLLL",
        "port_directions": {"CLKI": "input", "CLKOS": "output"},
        "connections": {"CLKI": nets["a"], "CLKOS": nets["half"]},
        "parameters": {"CLKOP_DIV": "110", "CLKOS_DIV": "110", "CLKOS_CPHASE": "11"},
    }
    for name in ("clk", "g"):
        gates[f"{name}_register"] = {
            "type": "TRELLIS_FF",
            "port_directions": {"CLK": "input"},
            "connections": {"CLK": nets[name][-1:]},
        }
    return {
        "report": {
            "utilization": {bel: {"used": used, "available": 999} for bel, used in bels.items()},
            "fmax": {
                net: {"achieved": 250.0, "constraint": target}
                for net, target in rows.items()
                if target is not None
            },
            "critical_paths": [
                {"from": "<async>", "to": "posedge $glbnet$g[1]", "path": [{"delay": 99.0}]},
                {
                    "from": f"{ends[0]} $glbnet$clk$TRELLIS_IO_IN",
                    "to": f"{ends[1]} $glbnet$g[1]",
                    "path": [{"delay": 1.0}, {"delay": ends[2] - 1.0}],
                },
                *answer.get("paths", ()),
            ],
        },
        "log": "\n".join([*log, str(answer.get("log", ""))]) + "\n",
        "netlist": {
            "modules": {
                "LUT4": {"attributes": {}},
                "top": {
                    "attributes": {"top": "1"},
                    "netnames": {name: {"bits": bits} for name, bits in nets.items()},
                    "cells": gates,
                },
            }
        },
        **_CLEAN_STRUCTURE,
    }


def _writing(files: dict) -> str:
    """A fake tool's script that writes *files*, JSON unless text; None is left out."""
    texts = {
        name: text if isinstance(text, str) else json.dumps(text)
        for name, text in files.items()
        if text is not None
    }
    return f"for n, t in {texts!r}.items(): open(n, 'w').write(t)"


@pytest.fixture
def build_ecp5(
    nextpnr_project: Path, monkeypatch: pytest.MonkeyPatch, feature_flags: FeatureFlagHelper
) -> Callable[..., tuple[EndpointOutcome, dict]]:
    """Run the Flow with sv2v, Yosys and nextpnr answering from *files*; *failed* names a
    step that prints a message and exits with a code instead. *baseline* is nextpnr's report
    in the first of two runs, and *versions* what a tool prints as its version."""
    from tests.flows.baseline_reuse_helpers import install_stub_tool_versions

    feature_flags.enable(nextpnr_project / ".booley", "fpga-nextpnr")
    tools = install_stub_tool_versions(nextpnr_project.parent, monkeypatch, {})

    def build(
        files: dict,
        failed: tuple[str, int, str] | None = None,
        *args: str,
        baseline: dict | None = None,
        versions: dict[str, str] | None = None,
    ):
        shown = {"yosys": "Yosys 0.71+", "nextpnr-ecp5": "nextpnr-0.11.1", "sv2v": "v0.0.13"}
        shown["nextpnr-ice40"] = shown["nextpnr-ecp5"]
        shown |= versions or {}
        writes = {
            "sv2v": {},
            "yosys": {"netlist.json": files["netlist"], "yosys.log": ""},
            "nextpnr-ecp5": {"report.json": files["report"], "nextpnr.log": files["log"]},
        }
        writes["nextpnr-ice40"] = writes["nextpnr-ecp5"]
        for tool, outputs in writes.items():
            fake = PathToolFake.install(tools, tool, monkeypatch)
            fake.log_file.unlink(missing_ok=True)
            fake.answer("-V", stdout=f"{shown[tool]}\n")
            fake.answer("--version", stderr=f"{shown[tool]}\n")
            if failed and failed[0] == tool:
                fake.answer(returncode=failed[1], stderr=f"{failed[2]}\n")
                continue
            runs = (
                [{**outputs, "report.json": baseline}]
                if baseline and "report.json" in outputs
                else []
            )
            # As the real tools do: a latch or loop is an error unless the script allows it.
            structure = json.dumps(files["structure.json"])
            if tool == "yosys":
                fake.answer(
                    "structure.ys", script=_writing({n: files[n] for n in _CLEAN_STRUCTURE})
                )
            for run in (*runs, outputs):
                write = _writing(run)
                if tool == "yosys":
                    refused = f"{'$_DLATCH_' in structure} and '-latches info' not in open('synth.ys').read()"
                    write = f"if {refused}: returncode, stderr = 1, {_REJECTED!r}\nelse:\n {write}"
                elif tool.startswith("nextpnr"):
                    refused = f"('--ignore-loops' in args) is not {files.get('loops', False)}"
                    write = f"if {refused}: returncode, stderr = 125, {_LOOPS!r}\nelse:\n {write}"
                fake.answer(script=write)
        return run_fpga(nextpnr_project, *args)

    return build


@pytest.mark.parametrize("out_of_context", [False, True], ids=["whole-chip", "out-of-context"])
def test_nextpnr_constraint_behind_the_designs_own_buffer(
    nextpnr_project: Path, build_ecp5, out_of_context: bool
) -> None:
    _edit(nextpnr_project, _ECP5, f"{_ECP5}, out_of_context: {str(out_of_context).lower()}")
    answer = _ecp5_answer()
    buffer = {"type": "TRELLIS_IO", "parameters": {"DIR": "INPUT"}, "port_directions": {}}
    cells = answer["netlist"]["modules"]["top"]["cells"]
    cells["buffer"] = {**buffer, "connections": {"B": [5]}}  # the pad of ``clk``

    outcome, _ = build_ecp5(answer)

    assert outcome.exit_code == (EXIT_ERROR if out_of_context else EXIT_SUCCESS)
    assert ("use FREQUENCY NET" in outcome.report_text) is out_of_context


_ABORT = "what():  Assertion failure: it->second.pip != PipId() (/src/route/router1.cc:445)"
_ASSERT = "ERROR: Assert `valid_wires_for_net.count(w)' failed in /src/route/router1.cc:354."


@pytest.mark.parametrize(
    ("gate", "out_of_context", "code", "said", "named"),
    [
        (("DCCA", "CLKI", "CLKO"), "true", 134, _ABORT, True),
        (("DCSC", "CLK0", "DCSOUT"), "true", 134, _ABORT, True),
        (("DCCA", "CLKI", "CLKO"), "true", 125, _ASSERT, True),
        (("DCCA", "CLKI", "CLKO"), "true", 125, "ERROR: failed to place PLL 'p'", False),
        (("DCCA", "CLKI", "CLKO"), "false", 134, _ABORT, False),
        (("LUT4", "A", "Z"), "true", 134, _ABORT, False),
    ],
    ids=["dcca", "dcsc", "dcca-assert-125", "other-error", "whole-chip", "no-buffer"],
)
def test_nextpnr_names_a_clock_buffer_it_cannot_build_out_of_context(
    nextpnr_project: Path, build_ecp5, gate, out_of_context, code, said, named
) -> None:
    _edit(nextpnr_project, _ECP5, f"{_ECP5}, out_of_context: {out_of_context}")

    outcome, _ = build_ecp5(_ecp5_answer(gate=gate), ("nextpnr-ecp5", code, said))

    assert outcome.exit_code == EXIT_ERROR, outcome.report_text
    message = f"nextpnr cannot build {gate[0]} '6' with out_of_context: true; build the whole chip"
    assert ((message if named else "cannot build") in outcome.report_text) is named


def _pll(output: str, **dividers: int) -> dict:
    """``g`` as an *output* of a PLL on clock pin ``a``, with its ``<name>_DIV`` values."""
    parameters = {f"{name}_DIV": format(value, "b") for name, value in dividers.items()}
    return {"gate": ("EHXPLLL", "CLKI", output), "parameters": parameters}


@pytest.mark.parametrize(
    ("profile", "out_of_context"),
    [("balanced", False), ("compact", False), ("balanced", True), ("compact", True)],
    ids=["balanced", "compact", "balanced-out-of-context", "compact-out-of-context"],
)
def test_nextpnr_run_reports_utilization_and_timing(
    nextpnr_project: Path, build_ecp5, profile: str, out_of_context: bool
) -> None:
    options = ["-nowidelut"] if profile == "compact" else []
    _edit(nextpnr_project, _ECP5, f"{_ECP5}, out_of_context: {str(out_of_context).lower()}")
    answer = _ecp5_answer(g=12, crossing=("posedge", "posedge", 9.0))
    outcome, report = build_ecp5(answer, None, "--ppa-profile", profile)

    assert outcome.exit_code == EXIT_SUCCESS, outcome.report_text
    work_root = work_root_for(nextpnr_project, "fpga", "fpga")
    assert "-p 'script synth.ys'\n" in (work_root / "build.sh").read_text(encoding="utf-8")
    synth_ys = (work_root / "synth.ys").read_text(encoding="utf-8")
    assert synth_ys.count(" ".join(["-latches info", *options, "-run"])) == 2
    row = next(line for line in outcome.report_text.splitlines() if line.startswith("  fpga "))
    assert re.split(r"\s{2,}", row.strip())[1:7] == [
        "75",
        "96",
        "2",
        "1",
        "1.000 ns",
        "not reported",
    ]
    assert "clock g[1] is unconstrained" in outcome.report_text
    metrics = report["metrics"]
    assert (metrics["whs_ns"], metrics["hold_slack"]) == (None, "not reported")
    clocks = {
        name: (c["period_ns"], c["wns_ns"], c["fmax_mhz"])
        for name, c in metrics["per_clock"].items()
    }
    assert clocks == {"clk": (5.0, 1.0, 250.0), "g[1]": (None, None, 250.0)}
    assert report["recipe"]["snapshot"]["ppa_profile"] == {
        "name": profile,
        "adapter": "nextpnr",
        "mapping": {"placer_seed": 1, "synth_options": options},
    }
    assert report["recipe"]["snapshot"]["flow_options"]["out_of_context"] is out_of_context
    *_, build = PathToolFake(nextpnr_project.parent / "stub-tools", "nextpnr-ecp5").calls()
    assert ("--out-of-context" in build.args) is out_of_context
    versions = report["provenance"]["producer"]["tool_versions"]
    assert versions == {"yosys": "Yosys 0.71+", "nextpnr": "nextpnr-0.11.1"}
    blocks = implementation_report_blocks("fpga", outcome.detail["implementation"])
    page = dict(blocks.sections)
    assert page["Timing"][0].rows == (("fpga", "1.0 ns", "not reported"),)
    assert [cells[-1] for cells in page["Per-Clock Timing"][0].rows] == ["met", "unconstrained"]


@pytest.mark.parametrize(
    ("answer", "slack"),
    [
        ({"crossing": ("posedge", "posedge", 9.0)}, -4.0),
        ({"crossing": ("posedge", "negedge", 3.0)}, -0.5),
        ({"crossing": ("posedge", "posedge", 9.0), "clk": None, "g": None}, -4.0),
        (
            {
                "crossing": ("posedge", "posedge", 5.0),
                "clk": 100,
                "g": 150,
                **_pll("CLKOS", CLKOP=6, CLKOS=4),
            },
            -1.667,
        ),
        ({"crossing": ("posedge", "posedge", 81.02), "clk": 12.344, "g": 12.344}, -0.009),
        (
            {"crossing": ("posedge", "posedge", 9.0), "gate": ("ECLKBRIDGECS", "CLK0", "ECSOUT")},
            -4.0,
        ),
        ({"crossing": ("posedge", "posedge", 9.0), "g_pin": "b"}, 1.0),
        ({"crossing": ("posedge", "posedge", 9.0), "gate": ("PFUMX", "ALUT", "Z")}, -4.0),
        # One side mixes a constrained clock in; the unconstrained one they share still counts.
        ({"crossing": ("posedge", "posedge", 9.0), "roots": ("b",), "side": "b"}, -4.0),
        ({"g_pin": "half", **_pll("CLKOP", CLKOP=6)}, -1.5),
        (
            {
                "crossing": ("posedge", "posedge", 9.0),
                "clk": 100,
                "g": None,
                "log": "Info: Derived frequency constraint of 25.0 MHz for net g[1]",
                # From the slow clock to the fast one, where the rounding broke the ratio.
                "paths": [
                    {
                        "from": "posedge $glbnet$g[1]",
                        "to": "posedge $glbnet$clk$TRELLIS_IO_IN",
                        "path": [{"delay": 9.0}],
                    }
                ],
                **_pll("CLKOS", CLKOP=6, CLKOS=24),
            },
            0.98,
        ),
        # An output at 7/192 of the input, a ratio beyond any one divider.
        (
            {
                "crossing": ("posedge", "posedge", 3.0),
                "clk": 100,
                "g": 3.645833,
                **_pll("CLKOS", CLKI=3, CLKFB=2, CLKOP=7, CLKOS=128),
            },
            -1.571,
        ),
        (
            {
                "crossing": ("posedge", "posedge", 9.0),
                "gate": ("EHXPLLL", "CLKI", "CLKOS"),
                "parameters": {"OUTDIVIDER_MUXB": "REFCLK", "CLKOS_DIV": "100"},
            },
            -4.0,
        ),
        ({"g": 100, "gate": ("CLKDIVF", "CLKI", "CDIVX"), "parameters": {"DIV": "2.0"}}, 1.0),
        (
            {
                "paths": [
                    {
                        "from": "negedge $glbnet$clk$TRELLIS_IO_IN",
                        "to": "posedge $glbnet$clk$TRELLIS_IO_IN",
                        "path": [{"delay": 2.0}],
                    }
                ]
            },
            0.5,
        ),
        # Two taps of a waived ring oscillator, which one stage enables.
        (
            {
                "crossing": ("posedge", "posedge", 9.0),
                "clk_pin": "g",
                "g_pin": "clk",
                "side": "clk",
            },
            -4.0,
        ),
    ],
    ids=[
        "missed",
        "half-a-period",
        "clocks-without-own-paths",
        "two-rates",
        "rounded-log",
        "clock-bridge",
        "unrelated",
        "wide-gate",
        "unconstrained-source",
        "cascaded-pll",
        "derived-rounding",
        "large-ratio",
        "pll-bypass",
        "clock-divider",
        "half-cycle-path",
        "ring-oscillator",
    ],
)
def test_nextpnr_run_judges_paths_between_related_clocks(build_ecp5, answer, slack) -> None:
    outcome, report = build_ecp5(_ecp5_answer(**answer))

    assert outcome.exit_code == (EXIT_FAILURE if slack < 0 else EXIT_SUCCESS)
    assert report["metrics"]["wns_ns"] == slack
    assert ("posedge clk -> " in outcome.report_text) is (slack < 0)


@pytest.mark.parametrize(
    ("change", "failed", "code", "message"),
    [
        (
            {"log": "Warning: net 'h' does not exist in design, ignoring clock constraint\n"},
            None,
            EXIT_ERROR,
            "constraint on 'h'",
        ),
        (
            {
                "log": "Info: constraining clock net 'clk' to 400.00 MHz\n"
                "Info: constraining clock net 'clk' to 50.00 MHz\n"
            },
            None,
            EXIT_ERROR,
            "400.00 MHz on 'clk' and 50.00 MHz on 'clk'",
        ),
        ({"report": None}, None, EXIT_ERROR, "report.json is missing or unreadable"),
        ({"report": "{"}, None, EXIT_ERROR, "report.json is missing or unreadable"),
        (
            {"report": {"utilization": {}, "fmax": {}}},
            None,
            EXIT_ERROR,
            "report.json is missing or unreadable",
        ),
        (
            {},
            ("sv2v", 1, "rtl/top.sv:2:33: Parse error: unexpected token ';'"),
            EXIT_FAILURE,
            "2:33: Parse error",
        ),
        (
            {},
            ("yosys", 1, "rtl/top.sv:2: ERROR:unknown module 'sub'"),
            EXIT_FAILURE,
            "unknown module 'sub'",
        ),
        (
            {},
            ("yosys", 1, "ERROR: Combinational cycle through \\q in top"),
            EXIT_FAILURE,
            "Combinational cycle through",
        ),
        (
            {"structure.json": None},
            None,
            EXIT_FAILURE,
            "Synth Waiver netlist trace did not complete",
        ),
        (
            {"structure.json": '{"modules": {'},
            None,
            EXIT_FAILURE,
            "Synth Waiver netlist trace did not complete",
        ),
        ({}, ("nextpnr-ecp5", 125, _LOOPS), EXIT_FAILURE, "combinational loops"),
        (
            {},
            ("yosys", 1, "rtl/top.sv:1: ERROR: 'x.svh': No such file or directory"),
            EXIT_ERROR,
            "'x.svh': No such file",
        ),
        (
            {},
            ("nextpnr-ecp5", 125, "ERROR: Unable to place cell 'r'"),
            EXIT_ERROR,
            "ERROR: Unable to place",
        ),
        (
            {},
            ("nextpnr-ecp5", 127, "build.sh: 6: nextpnr-ecp5: not found"),
            EXIT_ERROR,
            "missing tool: nextpnr-ecp5",
        ),
    ],
    ids=[
        "dropped-clock",
        "overwritten-clock",
        "no-report",
        "broken-report",
        "partial-report",
        "syntax",
        "missing-module",
        "cycle-abc9-cannot-break",
        "no-structure",
        "partial-structure",
        "loop",
        "missing-include",
        "does-not-fit",
        "missing-tool",
    ],
)
def test_nextpnr_run_that_measured_nothing_is_classified(
    nextpnr_project: Path, build_ecp5, change, failed, code, message
) -> None:
    build_ecp5(_ecp5_answer())  # leaves a passing report behind

    outcome, report = build_ecp5({**_ecp5_answer(), **change}, failed, "--no-cache")

    assert outcome.exit_code == code, outcome.report_text
    assert message in outcome.report_text
    assert report["status"]["passed"] is False
    log = (nextpnr_project / report["artifacts"]["log"]).read_text(encoding="utf-8")
    steps = re.findall(r"^BOOLEY_STAGE: (\S+)$", log, re.MULTILINE)
    assert steps[:2] == ["yosys", "nextpnr-ecp5"]  # the version probes, which may hang too
    assert steps[-1] == (failed[0] if failed else "nextpnr-ecp5")


def test_nextpnr_second_run_reuses_the_build(build_ecp5) -> None:
    answer = _ecp5_answer(g=12)
    _, first = build_ecp5(answer)

    outcome, second = build_ecp5(answer)

    assert outcome.exit_code == EXIT_SUCCESS, outcome.report_text
    row = next(line for line in outcome.report_text.splitlines() if line.startswith("  fpga "))
    assert re.split(r"\s{2,}", row.strip())[-2:] == ["cached", "PASS"]
    assert second["cache"]["cached"] is True
    assert second["metrics"] == first["metrics"]
    assert second["provenance"]["producer"] == first["provenance"]["producer"]
    _, forced = build_ecp5(answer, None, "--no-cache")
    assert forced["cache"]["cached"] is False


@pytest.mark.parametrize(
    ("old", "new", "versions"),
    [
        ("", "", {"yosys": "Yosys 0.72"}),
        ("", "", {"nextpnr-ecp5": "nextpnr-0.12"}),
        ("", "", {"sv2v": "v0.0.14"}),
        (_ECP5, f"{_ECP5}, frontend: slang", {}),
        ("LFE5U-25F", "LFE5U-45F", {}),
        (_ECP5, f"{_ECP5}, out_of_context: true", {}),
        (_LPF, _LPF.replace("200", "100"), {}),
        (_ECP5, f"{_ECP5}, ppa_profile: compact", {}),
    ],
    ids=[
        *("yosys", "nextpnr", "sv2v", "frontend", "part"),
        *("out-of-context", "constraints", "profile"),
    ],
)
def test_nextpnr_changed_input_forces_a_fresh_build(
    nextpnr_project: Path, build_ecp5, old, new, versions
) -> None:
    build_ecp5(_ecp5_answer())
    _, again = build_ecp5(_ecp5_answer())
    _edit(nextpnr_project, old, new)

    outcome, changed = build_ecp5(_ecp5_answer(), versions=versions)

    assert outcome.exit_code == EXIT_SUCCESS, outcome.report_text
    assert (again["cache"]["cached"], changed["cache"]["cached"]) == (True, False)


def test_nextpnr_ice40_build_is_reused_until_nextpnr_changes(
    ice40_project: Path, build_ecp5
) -> None:
    answer = _ecp5_answer()
    cells = ["SB_LUT4"] * 3 + ["SB_DFF", "SB_DFFNESR", "SB_CARRY"]
    top = answer["netlist"]["modules"]["top"]
    top["cells"] = {
        str(index): {"type": cell, "port_directions": {}, "connections": {}}
        for index, cell in enumerate(cells)
    }
    used = {"ICESTORM_LC": 9, "ICESTORM_RAM": 2, "ICESTORM_DSP": 1}
    answer["report"] = {
        "utilization": {bel: {"used": count} for bel, count in used.items()},
        "fmax": {"clk$SB_IO_IN_$glb_clk": {"achieved": 250.0, "constraint": 200}},
        "critical_paths": [],
    }

    _, first = build_ecp5(answer)
    reused, again = build_ecp5(answer)
    outcome, changed = build_ecp5(answer, versions={"nextpnr-ice40": "nextpnr-0.12"})

    assert outcome.exit_code == EXIT_SUCCESS, outcome.report_text
    assert [run["cache"]["cached"] for run in (first, again, changed)] == [False, True, False]
    names = ("lut_count", "ff_count", "bram_count", "dsp_count", "wns_ns")
    assert [again["metrics"][name] for name in names] == [3, 2, 2, 1, 1.0]
    assert "counts a path through one without registers as two paths" in reused.report_text
    assert list(again["metrics"]["per_clock"]) == ["clk"]


def test_nextpnr_profile_and_out_of_context_never_share_a_build(
    nextpnr_project: Path, build_ecp5
) -> None:
    """Each step changes one of the two, for the current build and the ``--baseline`` one."""
    options, ooc = _ECP5, ", out_of_context: true"
    for step in ("compact", f"compact{ooc}", f"balanced{ooc}", "balanced"):
        new = f"{_ECP5}, ppa_profile: {step}"
        _edit(nextpnr_project, options, new)
        options = new
        git(nextpnr_project, "commit", "-qam", step)

        outcome, report = build_ecp5(_ecp5_answer(), None, "--baseline", "HEAD")

        assert outcome.exit_code == EXIT_SUCCESS, outcome.report_text
        sides = (report, report["comparison"]["baseline"])
        assert [side["cache"]["cached"] for side in sides] == [False, False], new


def test_nextpnr_reuse_key_covers_the_seed(tmp_path: Path, build_ecp5) -> None:
    """The Flow gives every profile the same seed, so only the tool set shows it."""
    from booley.flows.fpga.backends.nextpnr.tool_set import NEXTPNR, NextpnrProfile
    from booley.flows.fpga.recipe import (
        ResolvedFpgaRecipe,
        fpga_recipe_snapshot,
        fpga_recipe_snapshot_fingerprint,
    )

    build_ecp5(_ecp5_answer())  # puts the tools on PATH
    resolved = dataclasses.replace(
        _fake_fpga_resolved(tmp_path / "root"), files=(), flow_options={"tool": "nextpnr"}
    )

    def key(seed: int, waived: tuple[str, ...] = ()) -> str:
        chosen = NextpnrProfile("balanced", seed)
        # Imported here: a base without them then fails on the profile's seed above.
        from booley.evidence.measurement_runs import probe_tool_version
        from booley.flows.fpga import build_cache

        snapshot = fpga_recipe_snapshot(resolved, target="t", profile=chosen, constraints=())
        recipe = ResolvedFpgaRecipe(
            target="t",
            resolved=resolved,
            part="LFE5U-25F-6BG381C",
            top="top",
            constraint_files=(),
            sources=(),
            include_dirs=(),
            defines=(),
            vlogparams={},
            out_of_context=False,
            ppa_profile=chosen,
            recipe_snapshot=snapshot,
            recipe_fingerprint=fpga_recipe_snapshot_fingerprint(snapshot),
            source_evidence=None,
        )
        work_root = tmp_path / "work"
        built = NEXTPNR.prepare(
            recipe, work_dir=tmp_path, work_root=work_root, synth_waiver_modules=waived
        ).fingerprint
        scripts = ("synth.ys", "build.sh", "structure.ys", "loop_cells.v")
        tools = ("yosys", "nextpnr-ecp5", "sv2v")
        assert built == build_cache.input_fingerprint(
            resolved,
            {script: (work_root / script).read_text(encoding="utf-8") for script in scripts},
            tool={"name": "nextpnr", **{tool: probe_tool_version(tool) for tool in tools}},
            out_of_context=False,
            recipe_sha256=recipe.recipe_fingerprint,
            synth_waiver_modules=waived,
        )
        return built

    assert "" != key(2) != key(1) != ""
    assert key(1, ("icg",)) != key(1)


def _hide_an_input(project: Path, unknown: str) -> dict[str, str]:
    """Commit RTL or options that may read outside the Project, or versions that lack one."""
    if unknown == "slang-options":
        _edit(project, _ECP5, f"{_ECP5}, frontend: slang, slang_options: [-I, /headers]")
        git(project, "commit", "-qam", "headers")
    if unknown == "memory-file":
        rtl = b'module top; initial $readmemh("/rom.hex", rom); endmodule\n'
        (project / "rtl" / "top.sv").write_bytes(rtl)
        git(project, "commit", "-qam", "rom")
    return {"sv2v": ""} if unknown == "version" else {}


@pytest.mark.parametrize("unknown", ["version", "memory-file", "slang-options"])
def test_nextpnr_build_with_an_unknown_input_is_not_reused(
    nextpnr_project: Path, build_ecp5, unknown: str
) -> None:
    versions = _hide_an_input(nextpnr_project, unknown)
    for _ in range(2):
        outcome, report = build_ecp5(_ecp5_answer(), versions=versions)

    assert outcome.exit_code == EXIT_SUCCESS, outcome.report_text
    assert report["cache"]["cached"] is False


def test_nextpnr_design_the_tools_refuse_is_never_reused(
    nextpnr_project: Path, build_ecp5
) -> None:
    build_ecp5(_ecp5_answer())  # leaves a passing build in the same work root
    rtl = nextpnr_project / "rtl" / "top.sv"
    rtl.write_bytes(rtl.read_bytes() + b"// now instantiates a missing module\n")
    refused = ("yosys", 1, "ERROR: Module `\\rom' referenced in module `top' is not part of it.")

    for _ in range(2):
        outcome, report = build_ecp5(_ecp5_answer(), refused)

        assert outcome.exit_code == EXIT_FAILURE, outcome.report_text
        assert report["cache"]["cached"] is False


@pytest.mark.parametrize(
    "stored", ["nextpnr", "vivado", "version", "memory-file", "no-slack-keys"]
)
def test_nextpnr_baseline_reuses_only_a_matching_stored_run(
    nextpnr_project: Path, build_ecp5, monkeypatch: pytest.MonkeyPatch, stored: str
) -> None:
    """*stored* is the tool set of the stored run, or the input of it that is unknown."""
    from tests.flows import baseline_reuse_helpers as reuse

    host_vivado = PathToolFake.install(nextpnr_project.parent / "host", "vivado", monkeypatch)
    host_vivado.answer("-version", stdout="vivado v2025.2\n")
    answer = _ecp5_answer(clk=12, g=12)  # so there is no setup slack to store either
    old = copy.deepcopy(answer["report"])
    old["utilization"] |= {
        "TRELLIS_COMB": {"used": 60},
        "TRELLIS_FF": {"used": 64},
        "DP16KD": {"used": 1},
        "MULT18X18D": {"used": 2},
    }
    versions = _hide_an_input(nextpnr_project, stored)

    def compare(*args: str):
        return build_ecp5(
            answer, None, "--baseline", "HEAD", *args, baseline=old, versions=versions
        )

    fresh, report = compare("--no-cache")

    assert fresh.exit_code == EXIT_SUCCESS, fresh.report_text
    assert re.search(r"Δ \+25.0% +Δ \+50.0% +Δ \+100.0% +Δ -50.0%", fresh.report_text)
    revision = git(nextpnr_project, "rev-parse", "HEAD").strip()
    payload = copy.deepcopy(reuse.baseline_payload_from_report(report, flow="fpga"))
    payload["recipe"]["snapshot"]["flow_options"]["tool"] = (
        "vivado" if stored == "vivado" else "nextpnr"
    )
    if stored == "no-slack-keys":
        del payload["metrics"]["wns_ns"], payload["metrics"]["whs_ns"]
    reuse.write_stored_baseline_run(
        nextpnr_project,
        revision,
        flow="fpga",
        target="fpga",
        identity=report["comparison"]["baseline_target_identity"],
        payload=payload,
        run_id="stored",
    )

    outcome, again = compare()

    assert outcome.exit_code == EXIT_SUCCESS, outcome.report_text
    comparison = again["comparison"]
    assert comparison["baseline_reused"] is (stored in {"nextpnr", "no-slack-keys"})
    assert comparison["deltas"] == report["comparison"]["deltas"]
    assert comparison["baseline"]["metrics"] == report["comparison"]["baseline"]["metrics"]
    assert host_vivado.calls() == []


@pytest.mark.parametrize(
    ("design", "waivers", "rows"),
    [
        (
            "clock-gate",
            [_ICG_LATCH, ("absent", "latch", "gone")],
            [
                "WAIVED -- latch in icg (u_icg): clock gate",
                "NOTE -- Synth Waiver absent (latch) is unused",
            ],
        ),
        (
            "clock-gate",
            [("icg", "comb_loop", "clock gate feedback")],
            [
                "CRITICAL -- latch in icg (u_icg)",
                '    [[synth_waivers]]\n    module = "icg"\n    kind = "latch"',
            ],
        ),
        ("slang-latch", [("hold", "latch", "hold")], ["WAIVED -- latch in hold (u_hold): hold"]),
        (
            "ring",
            [("ro", "comb_loop", "ring oscillator")],
            ["WAIVED -- comb_loop in ro (u_ro): ring oscillator"],
        ),
        (
            "loop-of-two",
            [("stage", "comb_loop", "stage")],
            [
                "CRITICAL -- comb_loop in top (top): u_t0 (stage), u_t1 (stage)",
                "Put an intentional loop in a dedicated wrapper module",
            ],
        ),
        (
            "two-drivers",
            [("bus", "latch", "bus latch"), ("bus", "comb_loop", "bus loop")],
            ["CRITICAL -- multi_driven in bus (u_bus)"],
        ),
        ("carry-chain", [], []),
        ("ram-feedback", [], []),
        ("multiplier-loop", [], ["CRITICAL -- comb_loop in top (top)"]),
        ("constant-driver", [], ["CRITICAL -- multi_driven in bus (u_bus)"]),
        (
            "child-const-mux",
            [("w", "comb_loop", "wrapper")],
            ["CRITICAL -- comb_loop in hold (u_w.u_hold)"],
        ),
        (
            "dotted-names",
            [("solo", "comb_loop", "solo")],
            ["CRITICAL -- comb_loop in top (top): u.a (stage), u.b (stage)"],
        ),
        (
            "clock-buffer-ring",
            [("hold", "latch", "hold")],
            ["WAIVED -- latch in hold (u_hold): hold", "CRITICAL -- comb_loop in top (top)"],
        ),
    ],
    ids=[
        "waived-latch",
        "unwaived-latch",
        "slang-latch",
        "waived-loop",
        "loop-across-instances",
        "multi-driven-net",
        "carry-chain",
        "ram-feedback",
        "multiplier-loop",
        "constant-driver",
        "waived-wrapper-of-a-removed-driver",
        "dotted-instance-names",
        "loop-through-a-clock-buffer",
    ],
)
def test_synth_waivers_judge_each_nextpnr_finding(
    build_ecp5, nextpnr_project: Path, feature_flags: FeatureFlagHelper, design, waivers, rows
) -> None:
    """Judges what the Sandbox Image's Yosys wrote for *design*."""
    recorded = _NEXTPNR_STRUCTURES[design]
    _edit(nextpnr_project, _ECP5, f"{_ECP5}, frontend: {recorded['frontend']}")
    if recorded["frontend"] == "verilog":
        _edit(nextpnr_project, "systemVerilogSource", "verilogSource")
    _judge_with(nextpnr_project, *waivers)
    feature_flags.enable(nextpnr_project / ".booley", "fpga-nextpnr")

    loops = any(finding["kind"] != "multi_driven" for finding in recorded["findings"])
    outcome, report = build_ecp5({**_ecp5_answer(), **recorded["files"], "loops": loops})

    failing = any("CRITICAL" in row for row in rows)
    assert outcome.exit_code == (EXIT_FAILURE if failing else EXIT_SUCCESS), outcome.report_text
    for row in rows:
        assert row in outcome.report_text
    # A loop of one instance is pasteable too, also in the top module.
    single = ("clock-gate", "child-const-mux", "multiplier-loop", "clock-buffer-ring")
    pasted = design in single and failing
    assert ("[[synth_waivers]]\n" in outcome.report_text) is pasted
    found = Counter(finding["kind"] for finding in recorded["findings"])
    waived = {(module, kind) for module, kind, _ in waivers}
    unexpected = Counter(
        f["kind"] for f in recorded["findings"] if (f["module"], f["kind"]) not in waived
    )
    assert report["conditions"] == {
        "has_critical": failing,
        "latches": found["latch"],
        "unexpected_latches": unexpected["latch"],
        "comb_loops": found["comb_loop"],
        "unexpected_comb_loops": unexpected["comb_loop"],
        "multi_driven": found["multi_driven"],
        "structural_findings": recorded["findings"],
        "synth_waivers": [
            dict(zip(("module", "kind", "reason"), w, strict=True)) for w in waivers
        ],
    }
    work_root = work_root_for(nextpnr_project, "fpga", "fpga")
    script = (work_root / "synth.ys").read_text(encoding="utf-8")
    assert ("--keep-hierarchy" in script) is (recorded["frontend"] == "slang")
    for module, _, _ in waivers:
        assert re.search(rf"^setattr -mod -set keep_hierarchy 1 .*\b{module}\b", script, re.M)


def test_nextpnr_slang_hierarchy_of_the_target_leaves_findings_unattributed(
    build_ecp5, nextpnr_project: Path, feature_flags: FeatureFlagHelper
) -> None:
    options = "frontend: slang, slang_options: [--best-effort-hierarchy]"
    _edit(nextpnr_project, _ECP5, f"{_ECP5}, {options}")
    _judge_with(nextpnr_project, ("hold", "latch", "hold"))
    feature_flags.enable(nextpnr_project / ".booley", "fpga-nextpnr")
    files = _NEXTPNR_STRUCTURES["slang-latch"]["files"]

    outcome, report = build_ecp5({**_ecp5_answer(), **files, "loops": True})

    assert outcome.exit_code == EXIT_FAILURE, outcome.report_text
    (finding,) = report["conditions"]["structural_findings"]
    assert (finding["kind"], finding["module"]) == ("latch", None)
    script = work_root_for(nextpnr_project, "fpga", "fpga") / "synth.ys"
    assert "--keep-hierarchy" not in script.read_text(encoding="utf-8")


def test_nextpnr_refuses_a_waiver_module_it_cannot_select(
    build_ecp5, nextpnr_project: Path, feature_flags: FeatureFlagHelper
) -> None:
    _judge_with(nextpnr_project, ("a b", "latch", "x"))
    feature_flags.enable(nextpnr_project / ".booley", "fpga-nextpnr")

    outcome, _ = build_ecp5(_ecp5_answer())

    assert outcome.exit_code == EXIT_ERROR, outcome.report_text
    assert "not plain identifiers: 'a b'" in outcome.report_text


def _waived_clock_gate(project: Path, *waivers: tuple[str, str, str]) -> dict:
    """Commit the Synth Waivers and return the tools' answer for a design with one latch."""
    _judge_with(project, *waivers)
    git(project, "commit", "-qam", "waivers", "--allow-empty")
    files = _NEXTPNR_STRUCTURES["clock-gate"]["files"]
    return {**_ecp5_answer(), **files, "loops": True}


def _rows(outcome: EndpointOutcome) -> list[str]:
    return [line for line in outcome.report_text.splitlines() if "WAIVED" in line]


@pytest.mark.parametrize(
    ("later", "passes"),
    [
        ([], False),
        ([("icg", "comb_loop", "gate")], False),
        ([("absent", "latch", "gate")], False),
        ([_ICG_LATCH, ("absent", "latch", "gate")], True),  # only the key sees this change
    ],
    ids=["removed", "other-kind", "other-module", "one-more-module"],
)
def test_nextpnr_reused_build_is_judged_as_the_fresh_one(
    nextpnr_project: Path, build_ecp5, feature_flags: FeatureFlagHelper, later, passes
) -> None:
    answer = _waived_clock_gate(nextpnr_project, _ICG_LATCH)
    feature_flags.enable(nextpnr_project / ".booley", "fpga-nextpnr")
    fresh, first = build_ecp5(answer)

    reused, second = build_ecp5(answer)

    assert fresh.exit_code == reused.exit_code == EXIT_SUCCESS, reused.report_text
    assert second["cache"]["cached"] is True
    assert second["conditions"] == first["conditions"]
    assert second["conditions"]["latches"] == 1
    assert second["metrics"] == first["metrics"]
    assert _rows(reused) == _rows(fresh) != []
    work_root = work_root_for(nextpnr_project, "fpga", "fpga")
    for name in ("structure.json", "elaborated.json", "drivers.txt"):
        assert (work_root / name).is_file()

    _judge_with(nextpnr_project, *later)
    feature_flags.enable(nextpnr_project / ".booley", "fpga-nextpnr")
    outcome, changed = build_ecp5(answer)

    assert outcome.exit_code == (EXIT_SUCCESS if passes else EXIT_FAILURE), outcome.report_text
    assert changed["cache"]["cached"] is False


def test_nextpnr_baseline_keeps_the_structural_judgement(
    nextpnr_project: Path, build_ecp5, feature_flags: FeatureFlagHelper
) -> None:
    """A baseline built afresh, then the same run stored from a reused build."""
    from tests.flows import baseline_reuse_helpers as reuse

    answer = _waived_clock_gate(nextpnr_project, _ICG_LATCH)
    feature_flags.enable(nextpnr_project / ".booley", "fpga-nextpnr")
    git(nextpnr_project, "commit", "-qam", "flag", "--allow-empty")
    build_ecp5(answer)

    fresh, report = build_ecp5(answer, None, "--baseline", "HEAD")

    assert fresh.exit_code == EXIT_SUCCESS, fresh.report_text
    assert report["cache"]["cached"] is True
    baseline = report["comparison"]["baseline"]
    assert baseline["conditions"] == report["conditions"]
    assert baseline["conditions"]["structural_findings"]
    revision = git(nextpnr_project, "rev-parse", "HEAD").strip()
    reuse.write_stored_baseline_run(
        nextpnr_project,
        revision,
        flow="fpga",
        target="fpga",
        identity=report["comparison"]["baseline_target_identity"],
        payload=reuse.baseline_payload_from_report(report, flow="fpga"),
        run_id="stored",
    )

    outcome, again = build_ecp5(answer, None, "--baseline", "HEAD")

    assert outcome.exit_code == EXIT_SUCCESS, outcome.report_text
    assert again["comparison"]["baseline_reused"] is True
    assert again["comparison"]["baseline"]["conditions"] == baseline["conditions"]


def test_target_without_a_tool_runs_on_vivado(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, resolution: _Resolution
) -> None:
    """``default_tool`` does not select the tool set; only a written ``tool`` does."""
    _use_real_selection_and_setup(monkeypatch)
    resolution.resolve = lambda handle, **kwargs: _REAL_RESOLVE_HANDLE(
        handle, fusesoc_cmd=launcher_command(), **kwargs
    )
    project = write_fpga_project(tmp_path / "project")
    core = (project / "demo.core").read_text(encoding="utf-8")
    core = core.replace("default_tool: vivado", "default_tool: icarus")
    core = core.replace("flow: generic", "flow: vivado").replace("tool: vivado, part", "part")
    (project / "demo.core").write_bytes(core.encode())
    vivado = FakeVivado.install(monkeypatch, project)

    outcome, _ = run_fpga(project)

    assert outcome.exit_code == EXIT_SUCCESS, outcome.report_text
    assert len(vivado.calls()) == 1


@EDALIZE_LEAKS_HANDLE
def test_build_stored_before_the_tool_set_seam_is_reused(
    tmp_path: Path, vivado: FakeVivado, resolution: _Resolution, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The key literal is the one the Flow stored before the seam; update it only when a
    key input changes on purpose."""
    monkeypatch.setattr(importlib.metadata, "version", lambda _name: "1.0")
    _write_project_config(tmp_path)
    resolution.edit = _exported
    _run_fpga(tmp_path)
    work_root = work_root_for(tmp_path, "fpga", "default")
    record = work_root / ".booley-fpga-cache.json"
    stored = json.loads(record.read_text(encoding="utf-8"))
    for artifact in stored["artifacts"]:
        artifact["sha256"] = hashlib.sha256(
            (work_root / artifact["path"]).read_bytes()
        ).hexdigest()
    stored["schema"] = 3
    stored["fingerprint"] = "1d0fce6537cd19c6e01c51108d83fe0663bcfebefbf331fe4be4ba83e990993b"
    record.write_bytes(json.dumps(stored).encode())

    outcome, _ = _run_fpga(tmp_path)

    assert outcome.exit_code == EXIT_SUCCESS, outcome.report_text
    report = json.loads((tmp_path / "reports" / "fpga_default.json").read_text(encoding="utf-8"))
    assert report["implementation"]["cache"]["cached"] is True
    assert len(vivado.calls()) == 1


def test_top_parameter_intent_is_checked_before_vivado(
    tmp_path: Path, vivado: FakeVivado, resolution: _Resolution
) -> None:
    """An enabled vlogdefine that the top hides behind a zero-default parameter of
    the same name is refused before Vivado runs."""
    _write_project_config(tmp_path)
    (tmp_path / "rtl" / "top.sv").write_bytes(
        b"module dut_top #(parameter WIDTH = 0); endmodule\n"
    )
    resolution.edit = _with_parameters(WIDTH={"paramtype": "vlogdefine", "default": 16})

    outcome, _ = _run_fpga(tmp_path)

    assert outcome.exit_code == EXIT_ERROR
    assert "enables WIDTH" in outcome.report_text
    assert len(vivado.calls()) == 0


def test_xdc_resolves_from_fileset(
    tmp_path: Path, vivado: FakeVivado, resolution: _Resolution
) -> None:
    """The Target's file_type:xdc fileset is the XDC source of truth, and its
    files resolve from the work root to the Project's files."""
    _write_project_config(tmp_path)
    resolution.edit = lambda resolved: dataclasses.replace(
        resolved,
        files=(*resolved.files, ResolvedFile(name="constraints/pins.xdc", file_type="xdc")),
    )

    outcome, _ = _run_fpga(tmp_path)

    assert outcome.exit_code == EXIT_SUCCESS
    work_root = work_root_for(tmp_path, "fpga", "default")
    xdc = [
        line.removeprefix("read_xdc {").removesuffix("}")
        for line in _project_tcl(tmp_path).splitlines()
        if line.startswith("read_xdc")
    ]
    assert [(work_root / path).resolve() for path in xdc] == [
        tmp_path.resolve() / "constraints" / name for name in ("timing.xdc", "pins.xdc")
    ]


def test_non_string_parameter_value_renders_as_its_value() -> None:
    """The Yosys slang ``-G NAME=VALUE`` encoder formats a non-string parameter with ``str()``."""
    assert str(ParameterValue("int", "8")) == "8"


def test_unlocatable_top_module_does_not_block_the_run(
    tmp_path: Path, vivado: FakeVivado, resolution: _Resolution
) -> None:
    """A top absent from the sources is left to the EDA tool, not refused up front."""
    _write_project_config(tmp_path)
    resolution.edit = lambda resolved: dataclasses.replace(resolved, toplevel="elsewhere")

    outcome, _ = _run_fpga(tmp_path)

    assert outcome.exit_code == EXIT_SUCCESS
    assert "set_property top elsewhere [current_fileset]" in _project_tcl(tmp_path)


def _real_fusesoc_fpga_outcome(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Run the Flow on a project whose Target a real `fusesoc run --setup` resolves."""
    pytest.importorskip("fusesoc")

    _use_real_selection_and_setup(monkeypatch)
    project = tmp_path / "proj"
    monkeypatch.setenv("BOOLEY_DIR", str(project / ".booley"))
    sources = {
        "rtl/include/defs.svh": "`define FOO 1\n",
        "rtl/pkg.sv": "package pkg; endpackage\n",
        "rtl/dut.sv": "module dut_top #(parameter WIDTH=8)(input logic clk); endmodule\n",
        "rtl/legacy.v": "module legacy; endmodule\n",
        "tb/tb_dut.sv": "module tb_dut; dut_top d(.clk(1'b0)); endmodule\n",
        "constraints/timing.xdc": "create_clock\n",
        "fpga_demo.core": _FPGA_CORE_TEXT,
        ".booley/config/booley.toml": "[jobs.seats]\nvivado = 1\n[flows.fpga]\n",
    }
    for name, text in sources.items():
        (project / name).parent.mkdir(parents=True, exist_ok=True)
        (project / name).write_bytes(text.encode())
    fusesoc_cmd = launcher_command()

    def resolve(handle, **kwargs):
        return _REAL_RESOLVE_HANDLE(handle, **kwargs, fusesoc_cmd=fusesoc_cmd)

    with patch.object(target_setup, "resolve_target_handle", side_effect=resolve):
        outcome = _fpga_flow(project, targets="fpga").execute_prepared().outcome
    return project, outcome


def test_real_fusesoc_fpga_setup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, vivado: FakeVivado
):
    """End-to-end: a real `fusesoc run --setup` leaves a resolved vivado EDAM.

    Proves the RTL sources/top/typed-params resolve, the build dir is
    relocatable, and fpga feeds the resolved filelist + include dir +
    defines into the vivado EDAM builder.
    """
    project, outcome = _real_fusesoc_fpga_outcome(tmp_path, monkeypatch)

    assert outcome.exit_code == EXIT_SUCCESS
    tcl = _project_tcl(project, "fpga")
    assert "set_property top dut_top [current_fileset]" in tcl
    names = [line.split()[-1] for line in tcl.splitlines() if line.startswith("read_verilog")]
    for expected in ("rtl/dut.sv}", "rtl/pkg.sv}", "rtl/legacy.v}"):
        assert any(name.endswith(expected) for name in names)
    # The include header surfaces as a dir, the TB file is excluded from sources.
    assert not any("defs.svh" in name or "tb_dut.sv" in name for name in names)
    assert "rtl/include ." in tcl
    assert "set_property verilog_define {SYNTH=1 } [get_filesets sources_1]" in tcl
    assert "set_property generic {WIDTH=8 } [get_filesets sources_1]" in tcl
    assert "portable FPGA ppa_profile = compact" in tcl
    # The resolved build dir lives under the project and is relocatable: no
    # absolute project path (in either separator form) leaked into the EDAM.
    edam = next((project / ".booley" / "build").rglob("*.eda.yml"))
    edam_text = edam.read_text(encoding="utf-8")
    assert str(project) not in edam_text
    assert project.as_posix() not in edam_text
    assert yaml.safe_load(edam_text)["parameters"]["WIDTH"]["datatype"] == "int"


def test_vivado_failure_text_names_project_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, vivado: FakeVivado
) -> None:
    """A Vivado error names a source or constraint file by Project path in each spelling."""
    pad = "x" * 450
    # FuseSoC builds the Target beside its work root; Vivado names files in both spellings.
    build = "{work_root}-fusesoc/fpga_demo_0/fpga"
    stdout = (
        "# read_verilog -sv {../fpga-fusesoc/fpga_demo_0/fpga/src/fpga_demo_0/rtl/dut.sv}",
        f"ERROR: [Common 17-55] {pad} [{build}/src/fpga_demo_0/rtl/dut.sv:3]",
        f"ERROR: [Common 17-55] bad object [{build}/src/fpga_demo_0/constraints/timing.xdc:2]",
        f"ERROR: [Common 17-55] bad object [{build}/src/fpga_demo_0/rtl/generated.sv:1]",
        "ERROR: [Common 17-55] bad object [/opt/ip/pins.xdc:2]",
    )
    vivado.answer(returncode=1, stdout="\n".join(stdout))
    project, _ = _real_fusesoc_fpga_outcome(tmp_path, monkeypatch)

    report = _implementation(project / "reports" / "fpga_fpga.json")
    # The build-tree path starts before the 500-character diagnostic cap and ends after it.
    assert report["status"]["infra_error"] == (
        f"Vivado did not reach route_design: ERROR: [Common 17-55] {pad} [rtl/dut.sv:3]"
    )
    tail = report["status"]["diagnostic_excerpt"].split("Log tail:\n", 1)[1].splitlines()
    build = build.format(work_root=work_root_for(project, "fpga", "fpga").resolve().as_posix())
    assert tail == [
        "# read_verilog -sv {rtl/dut.sv}",
        f"ERROR: [Common 17-55] {pad} [rtl/dut.sv:3]",
        "ERROR: [Common 17-55] bad object [constraints/timing.xdc:2]",
        f"ERROR: [Common 17-55] bad object [{build}/src/fpga_demo_0/rtl/generated.sv:1]",
        "ERROR: [Common 17-55] bad object [/opt/ip/pins.xdc:2]",
    ]
    log = (project / report["artifacts"]["log"]).read_text(encoding="utf-8")
    assert f"[{build}/src/fpga_demo_0/rtl/dut.sv:3]" in log


def test_failed_fusesoc_setup_is_recorded_as_fpga_prepare(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, vivado: FakeVivado
) -> None:
    """The FPGA Flow's own setup runner measures the setup, whatever its outcome."""
    _use_real_selection_and_setup(monkeypatch)
    project = tmp_path / "proj"
    monkeypatch.setenv("BOOLEY_DIR", str(project / ".booley"))
    for name, text in {
        "rtl/include/defs.svh": "`define FOO 1\n",
        "rtl/pkg.sv": "package pkg; endpackage\n",
        "rtl/dut.sv": "module dut_top(input logic clk); endmodule\n",
        "rtl/legacy.v": "module legacy; endmodule\n",
        "tb/tb_dut.sv": "module tb_dut; endmodule\n",
        "constraints/timing.xdc": "create_clock\n",
        "fpga_demo.core": _FPGA_CORE_TEXT,
        ".booley/config/booley.toml": "[jobs.seats]\nvivado = 1\n[flows.fpga]\n",
    }.items():
        (project / name).parent.mkdir(parents=True, exist_ok=True)
        (project / name).write_bytes(text.encode())
    failing_setup = canned_command(SubprocessResult(returncode=1, stderr="setup broke"))

    def resolve(handle, **kwargs):
        return _REAL_RESOLVE_HANDLE(handle, **kwargs, fusesoc_cmd=failing_setup)

    with patch.object(target_setup, "resolve_target_handle", side_effect=resolve):
        outcome = _fpga_flow(project, targets="fpga").execute_prepared().outcome

    assert outcome.exit_code == EXIT_ERROR
    assert "failed (exit 1)" in outcome.report_text
    assert "setup broke" in outcome.report_text
    assert vivado.calls() == []
    (record,) = resource_history.load_records(project / ".booley")
    key = record["key"]
    assert (
        record["flow"],
        key["target"],
        key["phase"],
        record["outcome"],
        record["returncode"],
    ) == ("fpga", "fpga", "fpga_prepare", "exit_nonzero", 1)


_CLOCKS = {
    "clk": {
        "period_ns": 10.0,
        "wns_ns": 0.25,
        "whs_ns": 0.1,
        "critical_path_ps": 9750.0,
        "fmax_mhz": 102.56410256410257,
    },
    "clk2": {
        "period_ns": 5.0,
        "wns_ns": -0.1,
        "whs_ns": 0.05,
        "critical_path_ps": 5100.0,
        "fmax_mhz": 196.07843137254903,
    },
}


@pytest.mark.parametrize("per_clock", [_CLOCKS, {}], ids=["two-clocks", "no-clock"])
def test_report_carries_per_clock_timing_without_flat_scalars(
    tmp_path: Path, vivado: FakeVivado, per_clock: dict
) -> None:
    """Timing is a per_clock map; the removed flat Fmax and critical-path scalars stay gone."""
    _write_project_config(tmp_path)
    vivado.answer(metrics={"per_clock": per_clock})

    _, report = _run_fpga(tmp_path)

    metrics = report["metrics"]
    assert metrics["per_clock"] == per_clock
    assert "critical_path_ps" not in metrics
    assert "fmax_mhz" not in metrics
    # The aggregate whole-design scalars ride alongside per_clock.
    assert (metrics["wns_ns"], metrics["whs_ns"]) == (0.1, 0.1)


# A minimal vivado-flow `.core` for the real-fusesoc resolution e2e. Part and
# constraints ride the Target. The header
# is an `is_include_file`; the TB file is `tb`-tagged and excluded from synthesis.
_FPGA_CORE_TEXT = """\
CAPI=2:
name: ::fpga_demo:0
description: fpga slice fixture
filesets:
  rtl:
    files:
      - rtl/include/defs.svh: {file_type: systemVerilogSource, is_include_file: true}
      - rtl/pkg.sv: {file_type: systemVerilogSource}
      - rtl/dut.sv: {file_type: systemVerilogSource}
      - rtl/legacy.v: {file_type: verilogSource}
    file_type: systemVerilogSource
  tb:
    files:
      - tb/tb_dut.sv: {file_type: systemVerilogSource}
    tags: [tb]
  constraints:
    files:
      - constraints/timing.xdc: {file_type: xdc}
parameters:
  WIDTH: {datatype: int, default: 8, paramtype: vlogparam}
  SYNTH: {datatype: bool, paramtype: vlogdefine, default: true}
targets:
  default:
    filesets: [rtl]
  fpga:
    default_tool: vivado
    flow: generic
    flow_options: {tool: vivado, part: xc7a200tfbg484-1, ppa_profile: compact}
    filesets: [rtl, tb, constraints]
    parameters: [WIDTH, SYNTH]
    toplevel: dut_top
"""


# ===========================================================================
# Run outcome, failure reporting and the per-Target summary: the public run
# ===========================================================================


def _progress(project: Path) -> dict:
    (path,) = (project / "reports" / "fpga").glob("*/progress.json")
    return json.loads(path.read_text(encoding="utf-8"))


def test_route_not_reached_reports_the_failure_and_its_artifacts(
    tmp_path: Path, vivado: FakeVivado
) -> None:
    """A route-not-reached failure keeps ``infra_error`` concise, surfaces the log and
    stderr tail in ``failure_output``, persists ``run.log`` and names the run's directories."""
    from booley.mcp.flow_result_text import name_files

    _write_project_config(tmp_path)
    vivado.answer(
        returncode=1,
        stdout="make: Entering directory\n| Slice LUTs | 10 |\nmake: Leaving directory",
        stderr="ERROR: no rule to make target. Stop.\n",
        synth={},
    )

    outcome, report = _run_fpga(tmp_path)

    assert outcome.exit_code == EXIT_ERROR
    assert report["status"]["infra_error"] == (
        "Vivado did not reach route_design: ERROR: no rule to make target. Stop."
    )
    assert report["status"]["diagnostic_excerpt"] == (
        "Log tail:\nmake: Entering directory\n| Slice LUTs | 10 |\nmake: Leaving directory "
        "stderr tail:\nERROR: no rule to make target. Stop."
    )
    # The report's persisted contract: directories, not a file inventory.
    assert report["artifacts"] == {
        "report": "reports/fpga/1/targets/default.json",
        "log": "reports/fpga/1/artifacts/fpga_default/run.log",
        "live_dirs": {
            "build": ".booley/build/edalize/fpga/default",
            "impl": ".booley/build/edalize/fpga/default/top.runs/impl_1",
        },
    }
    assert outcome.detail["artifacts"]["default"] == {
        key: report["artifacts"][key] for key in ("log", "live_dirs")
    }
    assert (tmp_path / report["artifacts"]["log"]).is_file()
    rows = name_files("", {"flow": "fpga", "detail": outcome.detail}, None)
    assert "default: impl folder: .booley/build/edalize/fpga/default/top.runs/impl_1" in rows
    assert report["status"]["grade"] == "error"
    assert report["metrics"]["lut_count"] == 10
    progress = _progress(tmp_path)
    assert (progress["complete"], progress["completed_targets"]) == (True, ["default"])
    assert "default: subprocess output:" in outcome.report_text
    assert "default: log:" in outcome.report_text
    flat = json.loads((tmp_path / "reports" / "fpga.json").read_text(encoding="utf-8"))
    assert flat["eda_tool"] == "vivado"
    assert "eda_tools" not in flat


def _seed(project: Path, files: dict[str, tuple[str, str]]) -> None:
    """Leave files in the Target's work root: ``(text, age)``, age ``stale`` or ``fresh``."""
    now = time.time()
    for name, (text, age) in files.items():
        path = work_root_for(project, "fpga", "default") / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode())
        stamp = 100 if age == "stale" else now + 3600  # fresh: after the dispatch instant
        os.utime(path, (stamp, stamp))


_NO_ROUTE = {"route": False}
_ROUTE_MARKER = "route_design completed successfully\n"
_STARTUP_NOISE = '0 Critical Warnings and 0 Errors encountered.\nputs "error"\n'
_SYNTH_SYNTAX = "ERROR: [Synth 8-2715] syntax error near endmodule"
_NOT_REACHED = "Vivado did not reach route_design: "
_MISSING_REPORT = "Vivado missing fresh nonempty required report: "


@pytest.mark.parametrize(
    ("answer", "seed", "exit_code", "infra_error", "route"),
    [
        pytest.param(
            {
                **_NO_ROUTE,
                "returncode": 0,
                "stdout": _STARTUP_NOISE
                + "ERROR: Tcl initialization failed: libncurses.so.5 unavailable",
            },
            {},
            EXIT_ERROR,
            _NOT_REACHED + "ERROR: Tcl initialization failed: libncurses.so.5 unavailable",
            False,
            id="startup-cause",
        ),
        pytest.param(
            {
                **_NO_ROUTE,
                "returncode": 0,
                "stdout": _STARTUP_NOISE
                + "application-specific initialization failed: libncurses.so.5 unavailable",
            },
            {},
            EXIT_ERROR,
            _NOT_REACHED
            + "application-specific initialization failed: libncurses.so.5 unavailable",
            False,
            id="startup-cause-tcl-shell",
        ),
        pytest.param(
            {**_NO_ROUTE, "returncode": 0, "stdout": ""},
            {},
            EXIT_ERROR,
            _NOT_REACHED + "no route completion evidence",
            False,
            id="silent-startup",
        ),
        pytest.param(
            {**_NO_ROUTE, "returncode": 0, "stderr": _SYNTH_SYNTAX},
            {},
            EXIT_FAILURE,
            None,
            False,
            id="stderr-syntax-is-design",
        ),
        pytest.param(
            {**_NO_ROUTE, "returncode": 1},
            {"dut.runs/synth_1/runme.log": (_SYNTH_SYNTAX + "\n", "fresh")},
            EXIT_FAILURE,
            None,
            False,
            id="synth-log-syntax-is-design",
        ),
        pytest.param(
            {"returncode": 0, "stdout": "/bin/sh: lsb_release: command not found"},
            {},
            EXIT_SUCCESS,
            None,
            True,
            id="routed-with-missing-program-noise",
        ),
        pytest.param(
            {"returncode": 137, "route": True},
            {},
            EXIT_ERROR,
            "EDA execution terminated abnormally",
            True,
            id="abnormal-exit-after-route",
        ),
        pytest.param(
            {"broken_report": "utilization_placed:missing"},
            {},
            EXIT_ERROR,
            _MISSING_REPORT + "*_utilization_placed.rpt",
            True,
            id="missing-report",
        ),
        pytest.param(
            {"broken_report": "timing_summary_routed:empty"},
            {},
            EXIT_ERROR,
            _MISSING_REPORT + "*_timing_summary_routed.rpt",
            True,
            id="empty-report",
        ),
        pytest.param(
            {"broken_report": "drc_routed:stale"},
            {},
            EXIT_ERROR,
            _MISSING_REPORT + "*_drc_routed.rpt",
            True,
            id="stale-report",
        ),
        pytest.param(
            {**_NO_ROUTE, "returncode": 1},
            {
                "top.runs/impl_1/runme.log": (_ROUTE_MARKER + "stale", "stale"),
                "top.runs/impl_1/top_timing_summary_routed.rpt": ("stale", "stale"),
            },
            EXIT_ERROR,
            _NOT_REACHED + "no route completion evidence",
            False,
            id="stale-route-witness",
        ),
        pytest.param(
            {**_NO_ROUTE, "returncode": 1},
            {"top.runs/impl_1/top_timing_summary_routed.rpt": (_ROUTE_MARKER, "fresh")},
            EXIT_ERROR,
            _NOT_REACHED + "no route completion evidence",
            False,
            id="report-is-no-route-witness",
        ),
    ],
)
def test_vivado_outcome_is_classified_from_its_evidence(
    tmp_path: Path, vivado: FakeVivado, answer, seed, exit_code, infra_error, route
) -> None:
    """The exit code, reason and route fact come from what Vivado left, never from stale files."""
    _write_project_config(tmp_path)
    _seed(tmp_path, seed)
    vivado.answer(**answer)

    outcome, report = _run_fpga(tmp_path)

    assert (
        outcome.exit_code,
        report["status"]["infra_error"],
        report["status"]["completion"]["route"],
    ) == (exit_code, infra_error, route)
    log = (tmp_path / report["artifacts"]["log"]).read_text(encoding="utf-8")
    assert "stale" not in log
    if route and not seed and "broken_report" not in answer:
        assert "WNS(ns) : 0.1" in log  # the fresh routed report was collected


@pytest.mark.parametrize(
    ("answer", "exit_code"),
    [
        pytest.param(
            {**_NO_ROUTE, "returncode": 0, "stdout": ""}, EXIT_ERROR, id="silent-startup"
        ),
        pytest.param(
            {**_NO_ROUTE, "returncode": 0, "stderr": _SYNTH_SYNTAX}, EXIT_FAILURE, id="syntax"
        ),
    ],
)
def test_max_frequency_profile_classifies_pre_route_failures_as_balanced_does(
    tmp_path: Path, vivado: FakeVivado, answer: dict, exit_code: int
) -> None:
    """A profile that needs post-route work must not turn a pre-route failure into an error."""
    _write_project_config(tmp_path)
    vivado.answer(**answer)

    outcome, report = _run_fpga(tmp_path, "--ppa-profile", "max_frequency")

    assert outcome.exit_code == exit_code
    assert report["status"]["completion"]["route"] is False
    if exit_code == EXIT_FAILURE:
        assert not report["status"]["infra_error"]


_FPGA_MARKER = (
    "BOOLEY_EDA_FAILURE token=0123456789abcdef0123456789abcdef "
    "kind=missing_eda_tool stage=vivado subject=vivado"
)


@pytest.mark.parametrize(
    ("stdout", "stderr", "expected"),
    [
        pytest.param(
            f"make: Entering directory '/wr'\n{_FPGA_MARKER}\n"
            "/bin/sh: lsb_release: command not found\n"
            "WARNING: [Vivado 12-584] port foo not found\n",
            "ERROR: [Common 17-69] Command failed: bogus option\n"
            "make: *** [Makefile:9: impl] Error 1\n",
            _NOT_REACHED + "ERROR: [Common 17-69] Command failed: bogus option",
            id="error-line",
        ),
        pytest.param(
            f"make: Entering directory '/wr'\n{_FPGA_MARKER}\n"
            "/bin/sh: lsb_release: command not found\n"
            "WARNING: [Vivado 12-584] port foo not found\n",
            "vivado: unrecognized option -bogus\nmake: *** [Makefile:9: impl] Error 1\n",
            _NOT_REACHED + "vivado: unrecognized option -bogus",
            id="unrecognized",
        ),
        pytest.param(
            f"{_FPGA_MARKER}\n",
            "make: vivado: No such file or directory\n",
            "missing tool: vivado",
            id="infrastructure-hides-marker",
        ),
    ],
)
def test_2808_fpga_failure_text_follows_shared_rules(
    tmp_path: Path, vivado: FakeVivado, stdout: str, stderr: str, expected: str
) -> None:
    """Issue #2808: FPGA cause skips noise lines and no marker reaches failure text."""
    _write_project_config(tmp_path)
    vivado.answer(returncode=1, route=False, stdout=stdout, stderr=stderr)

    outcome, report = _run_fpga(tmp_path)

    assert outcome.exit_code == EXIT_ERROR
    assert report["status"]["infra_error"].startswith(expected)
    assert "BOOLEY_EDA_FAILURE" not in report["status"]["diagnostic_excerpt"]
    assert "BOOLEY_EDA_FAILURE" not in outcome.report_text


@pytest.mark.parametrize(
    ("config_line", "args", "timeout_ms"),
    [
        pytest.param("timeout_ms = 300000\n", ["--timeout-ms", "5000"], 5000, id="cli-wins"),
        pytest.param("timeout_ms = 300000\n", [], 300000, id="config"),
        # docs/user/FLOW-FPGA.md documents the two-hour default, so this value is the contract.
        pytest.param("", [], 7_200_000, id="default"),
    ],
)
def test_work_unit_timeout_follows_call_config_default(
    tmp_path: Path, vivado: FakeVivado, config_line: str, args: list[str], timeout_ms: int
) -> None:
    _write_project_config(tmp_path, execution_lines=config_line)

    plan, _ = _run_fpga(tmp_path, "--dry-run", *args)

    assert [unit["timeout_ms"] for unit in plan.detail["work_units"]] == [timeout_ms]


@pytest.mark.parametrize("signalled", [False, True])
def test_completed_target_survives_later_matrix_crash(
    tmp_path: Path, vivado: FakeVivado, monkeypatch: pytest.MonkeyPatch, signalled: bool
) -> None:
    _write_project_config(tmp_path)
    vivado.answer(metrics={"wns_ns": None, "whs_ns": None})  # the completion line omits timing
    flow = _fpga_flow(tmp_path, targets="fpga_a,fpga_b")
    run_target = flow._execute_target
    published: list[dict[str, object]] = []

    def run_one(target: str) -> tuple[FpgaMetrics, str]:
        if target == "fpga_a":
            return run_target(target)
        if signalled:  # a signal ends the process here, without unwinding
            abort_open_progress()
            published.append(_progress(tmp_path))
        raise RuntimeError("simulated outer interruption")

    # Private seam: no external boundary raises out of a Target's run; the Flow turns
    # every command and setup failure into that Target's result.
    monkeypatch.setattr(flow, "_execute_target", run_one)

    outcome = flow.execute_prepared().outcome

    assert outcome.exit_code == EXIT_ERROR
    assert "simulated outer interruption" in outcome.report_text
    progress = _progress(tmp_path)
    assert progress["complete"] is True
    assert progress["phase"] == "aborted"
    assert progress["completed_targets"] == ["fpga_a"]
    assert progress["pending_targets"] == ["fpga_b"]
    if signalled:
        (snapshot,) = published
        assert (snapshot["phase"], snapshot["pending_targets"]) == ("aborted", ["fpga_b"])


def test_planning_error_lists_each_target_error(
    tmp_path: Path, vivado: FakeVivado, resolution: _Resolution
) -> None:
    _write_project_config(tmp_path)
    resolution.errors["default"] = FuseSocError("projected core identity mismatch")

    outcome, _ = _run_fpga(tmp_path)

    assert outcome.exit_code == EXIT_ERROR
    assert "fpga planning failed: " in outcome.report_text
    assert outcome.detail["default"] == {"infra_error": "projected core identity mismatch"}
    assert len(vivado.calls()) == 0


@pytest.mark.parametrize(
    ("process", "expected"),
    [
        pytest.param(
            SubprocessResult(returncode=-9), "EDA execution terminated abnormally", id="signal"
        ),
        pytest.param(
            SubprocessResult(returncode=1, oom_kill_delta=1, oom_killed=True),
            "EDA execution terminated abnormally",
            id="own-oom-kill",
        ),
        pytest.param(
            SubprocessResult(returncode=0, timed_out=True), "EDA execution timed out", id="timeout"
        ),
        pytest.param(
            SubprocessResult(returncode=1, oom_kill_delta=1), "", id="another-jobs-oom-kill"
        ),
    ],
)
def test_route_fact_yields_only_to_abnormal_termination(process, expected) -> None:
    from booley.flows.fpga.backends.vivado import outcome as fpga_outcome
    from booley.flows.fpga.metrics import FpgaMetrics

    metrics = FpgaMetrics(route_completed=True, returncode=0)

    # Below the Flow: a signal, a timeout and the cgroup OOM counters reach Vivado's
    # result only through the measuring runner, which no fake process can drive.
    fpga_outcome.report_failure(metrics, process, "", ProjectSourcePaths())

    assert (metrics.returncode, metrics.infra_error) == (2 if expected else 0, expected)
    assert metrics.route_completed


def test_vivado_run_logs_are_the_commands_kill_logs(
    tmp_path: Path, vivado: FakeVivado, monkeypatch: pytest.MonkeyPatch
) -> None:
    from booley.flows import job_resources

    _write_project_config(tmp_path)
    seen: list[tuple[Path, ...]] = []
    execute = FpgaImplFlow._execute_boundary

    def spy(flow, command, **kwargs):
        label = job_resources.current_label()
        assert label is not None
        seen.append(label.kill_logs)
        return execute(flow, command, **kwargs)

    # boundary: runs the command; its Job label is visible only while it runs
    monkeypatch.setattr(FpgaImplFlow, "_execute_boundary", spy)

    outcome, _ = _run_fpga(tmp_path)

    assert outcome.exit_code == EXIT_SUCCESS, outcome.report_text
    # The top-level Vivado log is the command's own output, not a run script's.
    runs = work_root_for(tmp_path, "fpga", "default") / "fpga_default.runs"
    assert seen == [(runs / "synth_1" / "runme.log", runs / "impl_1" / "runme.log")]


def test_fpga_baseline_materializes_project_topologies(
    tmp_path: Path, vivado: FakeVivado, resolution: _Resolution, monkeypatch
) -> None:
    from tests.flows.test_baseline_worktree import (
        _assert_topology_baseline,
        _project_topology_checkout,
    )

    root, revision = _project_topology_checkout(tmp_path, monkeypatch)
    baselines: list[Path] = []
    edit = resolution.edit

    def resolve(resolved: ResolvedTarget) -> ResolvedTarget:
        seen = Path(resolved.build_root)
        if seen.resolve() != root.resolve():
            _assert_topology_baseline(seen, root, "fpga_core")
            baselines.append(seen)
        return edit(resolved)

    resolution.edit = resolve

    outcome, _ = _run_fpga(root, "--baseline", revision, targets="fpga_core")

    assert outcome.exit_code == EXIT_SUCCESS
    assert baselines and all(not path.exists() for path in baselines)
    report = _implementation(root / "reports" / "fpga_fpga_core.json")
    comparison = report["comparison"]
    assert (comparison["baseline_target"], comparison["candidate_target"]) == (
        "fpga_core",
        "fpga_core",
    )
    assert comparison["baseline_target_identity"] == comparison["candidate_target_identity"]
    assert comparison["candidate_target_identity"].endswith("#fpga_core")
    # The candidate ran back in the Project, not in the baseline export.
    assert (root / report["artifacts"]["live_dirs"]["build"]).is_dir()


# ---------------------------------------------------------------------------
# Per-Target summary table (#2428)
# ---------------------------------------------------------------------------

_GREEN = "\x1b[32m"
_RED = "\x1b[31m"
_DIM = "\x1b[2m"


def _passing_fpga(**overrides) -> FpgaMetrics:
    from booley.flows.fpga.metrics import FpgaMetrics

    fields = {
        "lut_count": 12034,
        "ff_count": 8100,
        "bram_count": 4,
        "dsp_count": 2,
        "wns_ns": 0.123,
        "whs_ns": 0.01,
        "elapsed_s": 125.0,
        "per_clock": {"clk": make_clock_timing("clk", 6.0, 0.123, 0.01)},
    }
    fields.update(overrides)
    return FpgaMetrics(**fields)


def _fpga_table(report_text: str) -> tuple[str, list[str]]:
    """Return the header line and the lines under its rule up to the first blank."""
    lines = report_text.splitlines()
    starts = [i for i, line in enumerate(lines) if line.lstrip().startswith("Target ")]
    assert starts, f"no table header in:\n{report_text}"
    assert set(lines[starts[0] + 1].replace(" ", "")) == {"─"}, "no rule under the header"
    rows: list[str] = []
    for line in lines[starts[0] + 2 :]:
        if not line.strip():
            break
        rows.append(line)
    return lines[starts[0]], rows


def _result_line(report_text: str) -> str:
    return next(line for line in report_text.splitlines() if line.startswith("RESULT:"))


def test_summary_table_aligns_targets_and_colors_only_the_console(
    tmp_path: Path,
    vivado: FakeVivado,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from booley.presentation import colors

    monkeypatch.setattr(colors, "COLORS_ENABLED", True)
    err = TtyOut()
    monkeypatch.setattr("sys.stderr", err)
    _write_project_config(tmp_path)
    long_name = "a_very_long_target_name_" * 3
    passing = {"lut_count": 12034, "ff_count": 8100}
    vivado.answer(metrics=[passing, {**passing, "lut_count": 77, "wns_ns": -0.5}])

    outcome = (
        adapter_call(FpgaImplFlow())
        .execute_cli(
            [
                "--target",
                f"default,{long_name}",
                "--work-dir",
                str(tmp_path),
                "--report-dir",
                str(tmp_path / "reports"),
            ]
        )
        .outcome
    )

    header, rows = _fpga_table(outcome.report_text)
    assert len(rows) == 2
    lut_col = header.index("LUT")
    assert rows[0][lut_col:].startswith("12,034")
    assert rows[1][lut_col:].startswith("77")
    name_cell = rows[1][:lut_col].strip()
    assert len(name_cell) <= 40 and name_cell.endswith("…")
    for column in ("FF", "BRAM", "DSP", "WNS", "WHS", "Fmax", "Time", "Status"):
        assert column in header
    assert "Δ" not in outcome.report_text, "no baseline, no delta row"
    # #2802: a timing violation reads FAIL in the row and in the RESULT line.
    assert [row.split()[-1] for row in rows] == ["PASS", "FAIL"]
    assert f"RESULT: FAIL ({long_name}: timing not met" in outcome.report_text
    printed = err.getvalue()
    assert "RESULT:" not in capsys.readouterr().out
    assert f"{_GREEN}PASS\x1b[0m" in printed
    assert f"{_RED}FAIL\x1b[0m" in printed
    assert "\x1b" not in outcome.report_text
    assert colors.strip_ansi(printed).rstrip("\n") == outcome.report_text.rstrip("\n")
    assert _result_line(colors.strip_ansi(printed)) == _result_line(outcome.report_text)
    flat = json.loads((tmp_path / "reports" / "fpga.json").read_text(encoding="utf-8"))
    assert flat["eda_tools"] == {"default": "vivado", long_name: "vivado"}

    # Typed execution stays silent on both stdout and stderr.
    typed_dir = tmp_path / "typed"
    typed_dir.mkdir()
    _write_project_config(typed_dir)
    err_before = len(err.getvalue())
    vivado.answer(metrics=[passing, {**passing, "lut_count": 77, "wns_ns": -0.5}])
    _run_fpga(typed_dir, targets=f"default,{long_name}")
    assert len(err.getvalue()) == err_before
    assert "RESULT:" not in capsys.readouterr().out


def _assert_baseline_summary_blocks(outcome: EndpointOutcome) -> None:
    """What the run stores for its report page, result card and Job notice."""
    blocks = outcome.report_blocks
    assert blocks is not None
    assert blocks["headline"] == "FPGA: 3 Targets · 0/3 Targets passed"
    tables = {section["title"]: section["blocks"][0] for section in blocks["sections"]}
    assert list(tables) == [
        "FPGA Targets",
        "Failure and Warning Reasons",
        "Timing",
        "Per-Clock Timing",
    ]
    utilization = {row[0]: row[1] for row in tables["FPGA Targets"]["rows"]}
    assert utilization["tight"] == "1010 LUTs · 200 FFs · 4.0 BRAMs · 2 DSPs"
    clocks = {row[1]: row for row in tables["Per-Clock Timing"]["rows"]}
    assert set(clocks) == {"fast", "slow"}
    assert clocks["slow"][2:4] == ["0.123 ns", "0.01 ns"] and clocks["slow"][-1] == "met"
    assert [
        (label, tone)
        for label, value, tone in (
            (item["label"], item["value"], item["tone"]) for item in blocks["highlights"]
        )
        if value.startswith(("timing", "critical"))
    ] == [("default · Failure reason", "fail"), ("tight · Failure reason", "fail")]
    card = present_report({"report_blocks": blocks, "exit_code": EXIT_ERROR})
    assert card.headline == "FPGA: 3 Targets · 0/3 Targets passed"
    assert {"default", "tight", "design"} <= {
        row.label for row in card.result_rows if row.semantic == "fail"
    }


def test_baseline_summary_rows_notes_and_result(
    tmp_path: Path, vivado: FakeVivado, monkeypatch: pytest.MonkeyPatch
) -> None:
    from booley.presentation import colors

    monkeypatch.setattr(colors, "COLORS_ENABLED", True)
    err = TtyOut()
    monkeypatch.setattr("sys.stderr", err)
    _commit_project(tmp_path)
    clocks = per_clock_to_json(
        {
            "fast": make_clock_timing("fast", 2.0, 0.5, 0.1),
            "slow": make_clock_timing("slow", 6.0, 0.123, 0.01),
        }
    )
    # Runs go baseline default, tight, design, then current in the same order.
    vivado.answer(
        stdout="ERROR: baseline broke",
        returncode=[1, 0, 0, 0, 0, 0],
        route=[False, True, False, True, True, True],
        stderr=["", "", _SYNTH_SYNTAX, "", "", ""],
        metrics=[
            {},
            {"lut_count": 1000, "ff_count": 160, "bram_count": 2, "dsp_count": 4},
            {},
            {"wns_ns": -0.3},
            {
                "lut_count": 1010,
                "ff_count": 200,
                "bram_count": 4,
                "dsp_count": 2,
                "wns_ns": 0.123,
                "whs_ns": 0.01,
                "per_clock": clocks,
                "latch_count": 1,
            },
            {},
        ],
        synth=[{_TRACE_FILE: ""}] * 4
        + [{_TRACE_FILE: _recorded_trace(("latch", "u_ib/q_reg"))}, {_TRACE_FILE: ""}],
    )

    outcome = (
        adapter_call(FpgaImplFlow())
        .execute_cli(
            [
                "--target",
                "default,tight,design",
                "--work-dir",
                str(tmp_path),
                "--report-dir",
                str(tmp_path / "reports"),
                "--baseline",
                "HEAD",
            ]
        )
        .outcome
    )

    text = outcome.report_text
    assert outcome.exit_code == EXIT_ERROR
    assert f"baseline: {_git(tmp_path, 'rev-parse', '--short', 'HEAD')}" in text
    header, rows = _fpga_table(text)
    statuses = {
        row.split()[0]: row[
            min(i for w in ("PASS", "FAIL", "ERROR") if (i := row.find(w)) >= 0) :
        ].rstrip()
        for row in rows
        if not row.lstrip().startswith("Δ")
    }
    assert statuses == {
        "default": "ERROR (baseline)",
        "tight": "FAIL",
        "design": "ERROR (baseline)",
    }
    tight = next(row for row in rows if row.split()[0] == "tight")
    delta = rows[rows.index(tight) + 1]
    for column, shown in (
        ("LUT", "Δ +1.0%"),
        ("FF", "Δ +25.0%"),
        ("BRAM", "Δ +100.0%"),
        ("DSP", "Δ -50.0%"),
    ):
        assert delta[header.index(column) :].startswith(shown), column
    for token in ("0.123 ns", "0.010 ns", "170.2 MHz [slow]"):
        assert token in tight, token
    assert "(LUTs" not in text
    line = _result_line(text)
    assert line.startswith("RESULT: ERROR (")
    assert "baseline default: Vivado did not reach route_design: ERROR: baseline broke" in line
    assert "comparison design: baseline required metric 'lut_count' is unavailable" in line
    assert "baseline default: infrastructure error" not in line
    assert "invalid evidence" not in line
    lines = text.splitlines()
    assert not [line for line in lines if line.lstrip().startswith("[fpga]")]
    notes = lines[lines.index(rows[-1]) + 1 : lines.index(line)]
    assert any("tight: CRITICAL --" in note for note in notes)
    assert any("baseline default: ERROR --" in note for note in notes)
    assert any(note.strip().startswith("tight: log:") for note in notes)
    _assert_baseline_summary_blocks(outcome)
    printed = err.getvalue()
    assert f"{_RED}CRITICAL\x1b[0m" in printed
    assert f"{_RED}ERROR\x1b[0m" in printed
    assert f"{_DIM}Δ +1.0%" in printed, "the delta sub-row is dimmed on the console"
    # The baseline ran in an export that is gone: its report paths would point at the
    # current run's files.
    for target, snippet in (
        ("default", "ERROR: baseline broke"),
        ("tight", "route_design completed successfully"),
    ):
        saved = _implementation(tmp_path / "reports" / f"fpga_{target}.json")
        assert not saved["comparison"]["baseline"].get("artifacts")
        expected_log = f".booley/build/edalize/fpga/{target}-baseline/run.log"
        assert snippet in (tmp_path / expected_log).read_text(encoding="utf-8")


@pytest.mark.parametrize("tty", [True, False])
@pytest.mark.parametrize(
    ("wns_ns", "verdict", "color", "stream"),
    [(-0.5, "FAIL", _RED, "stderr"), (0.5, "PASS", _GREEN, "stdout")],
    ids=["fail", "pass"],
)
def test_summary_verdict_prints_once_on_its_stream(
    tmp_path: Path,
    vivado: FakeVivado,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tty: bool,
    wns_ns: float,
    verdict: str,
    color: str,
    stream: str,
) -> None:
    from booley.presentation import colors

    _write_project_config(tmp_path)
    # Holding the parent Job's slot means admission sizes no memory and appends no
    # memory note after the report; a run that claims its own slot is reported separately.
    monkeypatch.setenv("BOOLEY_INHERITED_SLOT", "caller-slot")
    monkeypatch.setattr(colors, "COLORS_ENABLED", True)
    vivado.answer(metrics={"lut_count": 77, "wns_ns": wns_ns})
    sink = TtyOut() if tty else io.StringIO()
    monkeypatch.setattr(f"sys.{stream}", sink)
    capsys.readouterr()  # argument-parsing notices are not the report under test
    monkeypatch.chdir(tmp_path)

    result = FpgaImplFlow().execute_cli(
        ["--target", "default", "--report-dir", str(tmp_path / "reports")]
    )

    printed = sink.getvalue()
    assert result.exit_code == (EXIT_FAILURE if verdict == "FAIL" else EXIT_SUCCESS)
    shown = f"{color}{verdict}\x1b[0m" if tty else verdict
    assert printed.count(f"RESULT: {shown}") == 1
    assert ("\x1b" in printed) is tty
    captured = capsys.readouterr()
    assert "RESULT:" not in captured.out + captured.err


@pytest.mark.parametrize("case", ["plain", "baseline"])
def test_fpga_output_matches_golden(
    case: str, tmp_path: Path, state_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One Target's report, progress record, RESULT line and exit code stay as pinned."""
    from tests.flows.implementation_golden_support import render_implementation_output
    from tests.golden.conftest import assert_matches_golden

    @contextmanager
    def fake_worktree(project_root, ref):
        wt = Path(project_root) / ".booley" / f".baseline-wt-fake-{ref}"
        wt.mkdir(parents=True, exist_ok=True)
        yield wt

    monkeypatch.setenv("BOOLEY_RUN_ID", "golden-run")
    flow = _flow(tmp_path, state_file, *(["--baseline", "v1.0"] if case == "baseline" else []))
    baseline = _passing_fpga(lut_count=12000, ff_count=8000)
    current = _passing_fpga()

    def run_one(_target: str) -> tuple[FpgaMetrics, str]:
        return copy.deepcopy(baseline if flow._execution_role == "baseline" else current), "done"

    # Private seams (also `_execution_role` above and `_run()` below): the golden pins the
    # report's shape; a real run's measured time and fingerprints change on every run, so
    # the Target run, planning and enablement are replaced.
    with (
        patch("booley.flows.fpga.flow.baseline_worktree", fake_worktree),
        patch("booley.flows.implementation_flow.baseline_worktree", fake_worktree),
        patch("booley.flows.implementation_flow.git_short_sha", return_value="abc1234"),
        patch("booley.flows.fpga.flow.git_full_sha", return_value="a" * 40),
        patch("booley.flows.implementation_flow.git_full_sha", return_value="a" * 40),
        patch.object(
            flow, "_plan_implementation", return_value=SimpleNamespace(aggregate_errors=[])
        ),
        patch.object(flow, "_flow_enabled", return_value=True),
        patch.object(flow, "_execute_target", side_effect=run_one),
    ):
        outcome = flow._run()

    text = render_implementation_output(flow, "fpga_default.json", outcome, tmp_path)
    assert_matches_golden(f"implementation/fpga_{case}.txt", text)


def test_fpga_workspace_lease_serializes_and_reports_wait(
    tmp_path: Path, vivado: FakeVivado, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_project_config(tmp_path)
    waiting = threading.Event()
    observed = threading.Event()

    class _StderrSpy(io.StringIO):
        def write(self, text: str) -> int:
            if "[fpga] waiting for fpga target workspace [default]" in text:
                waiting.set()
                observed.set()
            return super().write(text)

    monkeypatch.setattr(sys, "stderr", _StderrSpy())
    work_root = work_root_for(tmp_path, "fpga", "default")

    def _run_serialized():
        try:
            return _run_fpga(tmp_path)
        finally:
            observed.set()

    with ThreadPoolExecutor(max_workers=1) as pool:
        with edam_layer.work_root_lease(work_root, timeout_s=hang_guard_s()):
            future = pool.submit(_run_serialized)
            assert observed.wait(hang_guard_s())
            assert waiting.is_set(), "expected waiting message on stderr"
            assert not future.done()
            dry_run, _ = _run_fpga(tmp_path, "--dry-run")
            assert dry_run.exit_code == EXIT_SUCCESS
        outcome, _ = future.result(timeout=hang_guard_s())

    assert outcome.exit_code == EXIT_SUCCESS


def test_fpga_workspace_lease_timeout_is_infra_error(tmp_path: Path, vivado: FakeVivado) -> None:
    _write_project_config(
        tmp_path, execution_lines=f"timeout_ms = {math.ceil(scaled(1)) * 1000}\n"
    )
    work_root = work_root_for(tmp_path, "fpga", "default")

    with edam_layer.work_root_lease(work_root, timeout_s=hang_guard_s()):
        outcome, report = _run_fpga(tmp_path)

    assert outcome.exit_code == EXIT_ERROR
    assert report is not None
    error = report["status"]["infra_error"]
    assert "cannot lease" in error
    assert str(work_root) in error


def _init_fpga_git_project(tmp_path: Path) -> list[str]:
    write_fpga_project(tmp_path)
    (tmp_path / ".gitignore").write_bytes(
        b".booley/.runtime/\nreports/\nruntime/\nfake_vivado.py\nrun*.json\nvivado_calls.jsonl\n"
    )
    for git_args in (
        ("init", "-q"),
        ("config", "core.autocrlf", "false"),
        ("config", "user.email", "t@example.com"),
        ("config", "user.name", "Test"),
        ("add", "-A"),
        ("commit", "-qm", "project"),
    ):
        _git(tmp_path, *git_args)
    return launcher_command()


def test_candidate_re_resolves_under_execution_lease_after_workspace_overwrite(
    tmp_path: Path, vivado: FakeVivado, resolution: _Resolution
) -> None:
    """Candidate execution re-stages fresh bytes even after a same-size/mtime overwrite."""
    fusesoc_cmd = _init_fpga_git_project(tmp_path)
    work_root = work_root_for(tmp_path, "fpga", "fpga")
    fusesoc_root = work_root_for(tmp_path, "fpga", "fpga", variant="fusesoc")
    staged_rtl = fusesoc_root / "demo_0" / "fpga" / "src" / "demo_0" / "rtl" / "top.sv"
    v2_rtl = b"module top #(parameter WIDTH = 9); endmodule\n"
    v2_xdc = b"create_clock -period 5 [get_ports clk]\n"
    candidate_calls: list[tuple[Path, bool]] = []
    corrupted = False

    def resolve(handle, *, build_root, **kwargs):
        nonlocal corrupted
        if Path(handle.project_root).resolve() == tmp_path.resolve():
            candidate_calls.append((Path(build_root), is_work_root_leased(work_root)))
        elif not corrupted:
            corrupted = True
            (tmp_path / "rtl" / "top.sv").write_bytes(v2_rtl)
            (tmp_path / "timing.xdc").write_bytes(v2_xdc)
            staged_rtl.parent.mkdir(parents=True, exist_ok=True)
            staged_rtl.write_bytes(b"module top #(parameter WIDTH = 0); endmodule\n")
            st = (tmp_path / "rtl" / "top.sv").stat()
            os.utime(staged_rtl, ns=(st.st_atime_ns, st.st_mtime_ns))
        return _REAL_RESOLVE_HANDLE(
            handle, build_root=build_root, fusesoc_cmd=fusesoc_cmd, **kwargs
        )

    resolution.resolve = resolve
    outcome = _fpga_flow(tmp_path, "--baseline", "HEAD", targets="fpga").execute_prepared().outcome
    assert outcome.exit_code == EXIT_SUCCESS
    assert len(candidate_calls) == 2
    assert "/.plan-" in candidate_calls[0][0].as_posix() and candidate_calls[0][1] is False
    assert candidate_calls[1] == (fusesoc_root, True)
    assert staged_rtl.read_bytes() == v2_rtl
    report = _implementation(tmp_path / "reports" / "fpga_fpga.json")
    expected_src = run_evidence.capture_flow_source_evidence(tmp_path, "fpga").source_sha256
    assert report["provenance"]["producer"]["source_sha256"] == expected_src
    constraints = report["recipe"]["snapshot"]["constraints"]
    assert constraints[0]["sha256"] == hashlib.sha256(v2_xdc).hexdigest()


@pytest.mark.parametrize("topology", ["plain", "non-versioned"])
def test_fpga_baseline_commit_export_topologies_and_delta(
    tmp_path: Path, resolution: _Resolution, monkeypatch: pytest.MonkeyPatch, topology: str
) -> None:
    from tests.flows.test_baseline_worktree import (
        _isolate_tmpdir,
        _make_baseline_topology_project,
        _worktree_count,
    )

    temp_root = _isolate_tmpdir(tmp_path, monkeypatch)
    project, revision, rtl_rel = _make_baseline_topology_project(tmp_path, topology)
    resolution.edit = lambda resolved: dataclasses.replace(
        resolved,
        files=(
            ResolvedFile(rtl_rel.as_posix(), "verilogSource"),
            ResolvedFile("constraints/timing.xdc", "xdc"),
        ),
    )
    vivado = FakeVivado.install(monkeypatch, project, tmp_path / "vivado")
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    monkeypatch.chdir(tmp_path)
    seen: list[tuple[Path, bool, int]] = []

    def metrics(_work_root: Path, work_dir: Path) -> dict[str, int]:
        seen.append((work_dir, (work_dir / ".git").exists(), _worktree_count(project)))
        rtl = (work_dir / rtl_rel).read_text(encoding="utf-8")
        return {"lut_count": 100 if "historical" in rtl else 125}

    vivado.answer(metrics=metrics)
    outcome, report = _run_fpga(project, "--baseline", revision)

    assert outcome.exit_code == EXIT_SUCCESS, outcome.report_text
    assert len(seen) == 2
    baseline_dir, has_git, wt_count = seen[0]
    assert baseline_dir.resolve().is_relative_to(temp_root.resolve())
    assert not has_git
    assert wt_count == 1
    assert report is not None
    assert report["comparison"]["deltas"]["lut_count"]["delta_pct"] == (pytest.approx(25.0))
    assert (
        report["comparison"]["baseline"]["provenance"]["producer"]["source_revision"] == revision
    )
    assert (work_root_for(project, "fpga", "default", variant="baseline") / "run.log").is_file()
    assert resource_history.load_records(project / ".booley")
    assert list(temp_root.iterdir()) == []
    assert not list((project / ".booley").glob(".baseline-wt-*"))


@pytest.mark.parametrize(
    ("attr_line", "expected_cause"),
    [
        ("*.v filter=lfs diff=lfs merge=lfs -text\n", "Git LFS"),
        ("*.v filter=custom\n", "filter"),
        ("*.v working-tree-encoding=UTF-16\n", "working-tree-encoding"),
    ],
    ids=["lfs", "filter", "working-tree-encoding"],
)
def test_fpga_baseline_refuses_git_filter_before_build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, attr_line: str, expected_cause: str
) -> None:
    from tests.flows.test_baseline_worktree import _commit_attribute_repo, _isolate_tmpdir

    temp_root = _isolate_tmpdir(tmp_path, monkeypatch)
    project = tmp_path / "project"
    project.mkdir()
    head = _commit_attribute_repo(project, attr_line)
    _write_project_config(project)
    vivado = FakeVivado.install(monkeypatch, project, tmp_path / "vivado")

    outcome, _ = _run_fpga(project, "--baseline", head)

    assert outcome.exit_code == EXIT_ERROR
    assert "unsupported committed input transformation" in outcome.report_text
    assert expected_cause in outcome.report_text
    assert vivado.calls() == []
    assert list(temp_root.iterdir()) == []


def _setup_fpga_reuse_project(
    tmp_path: Path, resolution: _Resolution, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, Path, str, list[Path]]:
    from tests.flows.baseline_reuse_helpers import (
        install_stub_tool_versions,
        make_versioned_baseline_project,
    )
    from tests.flows.test_baseline_worktree import _isolate_tmpdir

    temp_root = _isolate_tmpdir(tmp_path, monkeypatch)
    install_stub_tool_versions(tmp_path, monkeypatch, {"vivado": "Vivado v2024.1"})
    project, revision, rtl_rel = make_versioned_baseline_project(tmp_path)
    resolution.edit = lambda resolved: dataclasses.replace(
        resolved,
        files=(
            ResolvedFile(rtl_rel.as_posix(), "verilogSource"),
            ResolvedFile("constraints/timing.xdc", "xdc"),
        ),
    )
    vivado = FakeVivado.install(monkeypatch, project, tmp_path / "vivado")
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    monkeypatch.chdir(tmp_path)
    runs: list[Path] = []

    def metrics(_work_root: Path, work_dir: Path) -> dict[str, int]:
        runs.append(work_dir)
        rtl = (work_dir / rtl_rel).read_text(encoding="utf-8")
        return {"lut_count": 100 if "historical" in rtl else 125}

    vivado.answer(metrics=metrics)
    return temp_root, project, revision, runs


@_EDALIZE_LEAKS_HANDLE
@pytest.mark.parametrize("verdict", ["met", "unmet", "met-in-git-hook"])
def test_fpga_baseline_reuses_stored_measurement_run(
    tmp_path: Path, resolution: _Resolution, monkeypatch: pytest.MonkeyPatch, verdict: str
) -> None:
    import shutil

    from booley.measurement.run_document import Verdict
    from tests.flows.baseline_reuse_helpers import (
        baseline_payload_from_report,
        write_stored_baseline_run,
    )

    temp_root, project, revision, runs = _setup_fpga_reuse_project(
        tmp_path, resolution, monkeypatch
    )
    edit = resolution.edit
    resolution.edit = lambda resolved: _exported(edit(resolved))  # the last run hits the cache
    if verdict == "met-in-git-hook":  # Git runs a hook with its own repository selected
        monkeypatch.setenv("GIT_DIR", str(repository(tmp_path / "foreign") / ".git"))
    (project / "f.txt").write_text("dirty\n", encoding="utf-8")
    fresh_outcome, fresh_report, steps = _run_fpga_steps(
        project, "--baseline", revision, "--no-cache"
    )
    assert steps == [
        f"{role}: {step}"
        for role in ("baseline", "candidate")
        for step in ("configure", "Vivado running")
    ]
    assert fresh_outcome.exit_code == EXIT_SUCCESS, fresh_outcome.report_text
    assert fresh_report is not None
    assert len(runs) == 2
    assert f"baseline: {revision[:7]} (fresh)" in fresh_outcome.report_text
    assert fresh_report["comparison"]["baseline_reused"] is False

    run_id = f"mrun-fpga-{verdict}"
    write_stored_baseline_run(
        project,
        revision,
        flow="fpga",
        target="default",
        identity=fresh_report["comparison"]["baseline_target_identity"],
        payload=baseline_payload_from_report(fresh_report, flow="fpga"),
        run_id=run_id,
        verdict=Verdict.UNMET if verdict == "unmet" else Verdict.MET,
    )
    shutil.rmtree(work_root_for(project, "fpga", "default"), ignore_errors=True)

    runs.clear()
    dry_outcome, _ = _run_fpga(project, "--baseline", revision, "--dry-run")
    assert dry_outcome.exit_code == EXIT_SUCCESS, dry_outcome.report_text
    assert len(dry_outcome.detail["work_units"]) == 1
    assert any(
        f"reused from Measurement Run {run_id}" in d
        for d in dry_outcome.detail["planning_disclosures"]
    )
    assert list(temp_root.iterdir()) == []

    reused_outcome, reused_report, steps = _run_fpga_steps(project, "--baseline", revision)
    assert steps == [
        f"baseline: reused from Measurement Run {run_id}",
        "candidate: configure",
        "candidate: Vivado running",
    ]
    assert reused_outcome.exit_code == EXIT_SUCCESS, reused_outcome.report_text
    assert reused_report is not None
    assert len(runs) == 1
    assert runs[0].resolve() == project.resolve()
    assert list(temp_root.iterdir()) == []
    assert (
        f"baseline: {revision[:7]} (reused from Measurement Run {run_id})"
        in reused_outcome.report_text
    )
    assert reused_report["comparison"]["baseline_reused"] is True
    assert reused_report["comparison"]["baseline_measurement_run_id"] == run_id
    assert (
        reused_report["comparison"]["baseline"]["metrics"]["lut_count"]
        == (fresh_report["comparison"]["baseline"]["metrics"]["lut_count"])
    )
    assert reused_report["comparison"]["deltas"]["lut_count"]["delta_pct"] == (pytest.approx(25.0))

    _, _, steps = _run_fpga_steps(project, "--baseline", revision)
    assert steps[1:] == ["candidate: configure", "candidate: verified build reuse"]


@pytest.mark.parametrize(
    "reason",
    [
        "no_cache",
        "cli_override",
        "errored_latest",
        "missing_payload",
        "toolchain_mismatch",
        "corrupt_store",
        "counts_only",
        "judged_counts_only",
        "no_waivers",
        "malformed_findings",
        "malformed_waivers",
        "unsupported_tool",
    ],
)
def test_fpga_baseline_falls_back_to_fresh_worktree(
    tmp_path: Path, resolution: _Resolution, monkeypatch: pytest.MonkeyPatch, reason: str
) -> None:
    import shutil

    from tests.flows.baseline_reuse_helpers import baseline_payload_from_report, seed_fallback_case

    temp_root, project, revision, runs = _setup_fpga_reuse_project(
        tmp_path, resolution, monkeypatch
    )
    seed_outcome, seed_report = _run_fpga(project, "--baseline", revision, "--no-cache")
    assert seed_outcome.exit_code == EXIT_SUCCESS, seed_outcome.report_text
    assert seed_report is not None
    payload = baseline_payload_from_report(seed_report, flow="fpga")
    identity = seed_report["comparison"]["baseline_target_identity"]
    extra = seed_fallback_case(
        project,
        tmp_path,
        monkeypatch,
        commit=revision,
        flow="fpga",
        target="default",
        identity=identity,
        payload=payload,
        reason=reason,
    )
    shutil.rmtree(work_root_for(project, "fpga", "default"), ignore_errors=True)
    runs.clear()
    outcome, report = _run_fpga(project, "--baseline", revision, *extra)
    assert outcome.exit_code == EXIT_SUCCESS, outcome.report_text
    assert report is not None
    assert len(runs) == 2
    assert any(p.resolve().is_relative_to(temp_root.resolve()) for p in runs)
    assert f"baseline: {revision[:7]} (fresh)" in outcome.report_text
    assert report["comparison"]["baseline_reused"] is False
    assert report["comparison"]["baseline_measurement_run_id"] is None


@pytest.mark.parametrize(
    ("trace", "waivers", "passed"),
    [
        pytest.param(("latch", "u_icg/en_l_reg"), [_ICG_LATCH], True, id="waived-latch"),
        pytest.param(("latch", "u_icg/en_l_reg"), [], False, id="unwaived-latch"),
        pytest.param(("loop", "5"), [_RO_LOOP], True, id="waived-loop"),
        pytest.param(("loop", "9"), [], False, id="unwaived-loop"),
        pytest.param(("multi_driven", "1"), [], False, id="multi-driven"),
        pytest.param(("latch", "u_icg/en_l_reg"), [_ICG_LATCH, _RO_LOOP], True, id="unused"),
    ],
)
def test_stored_fpga_baseline_matches_a_fresh_run(
    tmp_path: Path,
    resolution: _Resolution,
    monkeypatch: pytest.MonkeyPatch,
    trace: tuple[str, str],
    waivers: list[tuple[str, str, str]],
    passed: bool,
) -> None:
    import shutil

    from tests.flows import baseline_reuse_helpers as reuse
    from tests.flows.test_baseline_worktree import _commit_all, _git

    _, project, _, runs = _setup_fpga_reuse_project(tmp_path, resolution, monkeypatch)
    _judge_with(project, *waivers)
    _commit_all(project, "baseline waivers")
    revision = _git(project, "rev-parse", "HEAD")
    # The candidate's own waivers must not judge the baseline.
    _judge_with(project)
    vivado = FakeVivado.install(monkeypatch, project, tmp_path / "vivado")
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    vivado.answer(
        synth={_TRACE_FILE: _recorded_trace(trace)},
        metrics=lambda _root, wd: runs.append(wd) or {},
    )
    _, seed = _run_fpga(project, "--baseline", revision, "--no-cache")
    payload = reuse.baseline_payload_from_report(seed, flow="fpga")
    ident = seed["comparison"]["baseline_target_identity"]
    reuse.write_stored_baseline_run(
        project,
        revision,
        flow="fpga",
        target="default",
        identity=ident,
        payload=payload,
        run_id="r",
    )
    shutil.rmtree(work_root_for(project, "fpga", "default"), ignore_errors=True)
    runs.clear()
    _, rerun = _run_fpga(project, "--baseline", revision)
    assert (rerun["comparison"]["baseline_reused"], len(runs)) == (True, 1)
    fresh, reused = (r["comparison"]["baseline"] for r in (seed, rerun))
    assert fresh["status"]["passed"] is passed
    assert {**reused, "provenance": None} == {**fresh, "provenance": None}
