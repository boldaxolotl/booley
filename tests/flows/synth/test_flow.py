"""Tests for AsicSynthesizeFlow — parsing, delta computation, baseline flow, dry-run."""

from __future__ import annotations

import dataclasses
import hashlib
import itertools
import json
import logging
import math
import os
import re
import shutil
import time
import tomllib
from collections.abc import Callable, Collection
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import pytest

from booley.core.build_paths import work_root_for
from booley.flows import artifacts, run_evidence
from booley.flows import base as flow_base
from booley.flows.base import SubprocessResult
from booley.flows.edam import work_root_lease
from booley.flows.progress_lifecycle import abort_open_progress
from booley.flows.synth.backends import pipeline as syn_make
from booley.flows.synth.backends.yosys import parsing as yosys_parsing
from booley.flows.synth.backends.yosys.structure import STRUCTURE_ARGV
from booley.flows.synth.flow import AsicSynthesizeFlow, SynthMetrics, synth_target_report_slug
from booley.flows.synth.mode import SynthMode
from booley.flows.synth.recipe import (
    default_recipe_args,
    resolve_synth_mode,
    synthesis_recipe_changes,
    synthesis_recipe_snapshot,
    synthesis_recipe_snapshot_fingerprint,
)
from booley.flows.synth.request import SynthRequest
from booley.flows.synth.timing import StaTimingConfig
from booley.fusesoc import target_setup
from booley.mcp.base import EXIT_ERROR, EXIT_FAILURE, EXIT_SUCCESS
from booley.presentation.report_results import present_report
from booley.runtime.endpoint_execution import EndpointOutcome, ExecutionResult
from booley.targets.catalog import TargetCatalog
from booley.targets.domain import TargetHandle, TargetResolutionError
from tests.adapter_call_support import adapter_call
from tests.canned_process_support import canned_command
from tests.conftest import TtyOut, symlink_or_skip
from tests.flows.synth.captured_yosys import load_capture
from tests.flows.work_root_lease_support import is_work_root_leased
from tests.git_support import repository
from tests.path_tool_fake import PathToolFake
from tests.subprocess_budget import SUBPROCESS_TIMEOUT_S, run_bounded_child
from tests.target_test_support import install_lenient_target_catalog, make_target_handle
from tests.time_budget import hang_guard_s, scaled

if TYPE_CHECKING:
    from booley.flows.base import ChildIo

_REAL_CATALOG_BUILD = TargetCatalog.build


class TestEdaFailureClassification:
    @pytest.mark.parametrize(
        ("stage", "executable"), (("sv2v", "sv2v"), ("yosys", "yosys"), ("openroad", "openroad"))
    )
    def test_missing_executable_is_infrastructure_error(self, stage: str, executable: str) -> None:
        from booley.flows.eda_failures import classify_eda_failure

        result = classify_eda_failure(
            SubprocessResult(
                returncode=2, stdout=f"/bin/sh: 1: {executable}: not found\n", stderr=""
            ),
            expected_stage=stage,
            expected_executable=executable,
        )
        assert result is not None
        assert result.kind == "infrastructure"
        assert f"missing tool: {executable}" in result.reason


def _layer_target_handle(project_root: Path | str, selector: str) -> TargetHandle:
    return make_target_handle(
        project_root, selector, flow="generic", eda_tool="yosys", drivable_by=("synth",)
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


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def test_synth_target_report_slug_is_safe_and_collision_resistant():
    first = synth_target_report_slug("vendor:lib:core#asic")
    second = synth_target_report_slug("vendor_lib_core_asic")

    assert re.fullmatch(r"[A-Za-z0-9_.-]+", first)
    assert first != second
    assert second == "vendor_lib_core_asic"


@pytest.fixture()
def state_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Set the slug env var and return the unused state path."""
    monkeypatch.setenv("BOOLEY_SLUG", "test-ticket")
    return tmp_path / "state.json"


@pytest.fixture()
def flow_and_state(state_file: Path, tmp_path: Path):
    """Return (Flow, state_file) with common args parsed and state loaded."""
    flow = AsicSynthesizeFlow()
    adapter_call(flow).parse_args(
        [
            "--target",
            "lite",
            "--work-dir",
            str(tmp_path),
            "--report-dir",
            str(tmp_path / "reports"),
        ]
    )
    return flow, state_file


_FAKE_RECIPE_KEYS = frozenset(
    {
        "flatten",
        "frontend",
        "advanced_settings_openroad",
        "advanced_settings_yosys",
        "openroad",
        "ppa_profile",
        "sdc",
        "slang_options",
        "synth_mode",
        "timing_engine",
        "yosys",
    }
)
_FAKE_RECIPE_FILE = "_fake_target_recipe.json"


def _strip_fake_recipe_lines(body: str) -> str:
    """Drop fake Target recipe keys and subtables from a ``[flows.synth]`` TOML body."""
    kept: list[str] = []
    section = "flows.synth"
    skip_section = False
    for line in body.splitlines(keepends=True):
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            header = stripped.strip("[]").strip()
            section = header
            subkey = (
                header.removeprefix("flows.synth.") if header.startswith("flows.synth.") else ""
            )
            skip_section = subkey in _FAKE_RECIPE_KEYS
            if not skip_section:
                kept.append(line)
            continue
        if skip_section:
            continue
        if section == "flows.synth" and "=" in stripped and not stripped.startswith("#"):
            key = stripped.split("=", 1)[0].strip()
            if key in _FAKE_RECIPE_KEYS:
                continue
        kept.append(line)
    return "".join(kept)


def _write_execution_config(tmp_path: Path, body: str) -> None:
    """Write ``[flows.synth]`` policy to ``booley.toml`` and fake Target recipe keys beside it."""
    booley_dir = tmp_path / ".booley"
    config_dir = booley_dir / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    parsed = tomllib.loads(f"[flows.synth]\n{body}")
    synth_cfg = parsed.get("flows", {}).get("synth", {})
    fake_recipe = {
        key: synth_cfg[key]
        for key in _FAKE_RECIPE_KEYS
        if isinstance(synth_cfg, dict) and key in synth_cfg
    }
    recipe_path = config_dir / _FAKE_RECIPE_FILE
    if fake_recipe:
        recipe_path.write_text(json.dumps(fake_recipe), encoding="utf-8")
        booley_body = _strip_fake_recipe_lines(body)
    else:
        recipe_path.unlink(missing_ok=True)
        booley_body = body
    (config_dir / "booley.toml").write_text(f"[flows.synth]\n{booley_body}", encoding="utf-8")


# A minimal synth `.core` for the real-fusesoc resolution e2e. The `arch`
# flow_option is plumbing the edalize yosys backend's configure() requires; it
# is ignored — Booley reruns yosys its own way (the command-gen exception), so
# FuseSoC is used only to resolve sources/top/params. The header is an
# `is_include_file` (surfaced as an include dir, not a source); the TB file is
# `tb`-tagged and excluded from synthesis.
_SYN_CORE_TEXT = """\
CAPI=2:
name: ::syn_demo:0
description: synth slice fixture
filesets:
  rtl:
    files:
      - rtl/include/defs.svh: {file_type: systemVerilogSource, is_include_file: true}
      - rtl/pkg.sv: {file_type: systemVerilogSource}
      - rtl/dut.sv: {file_type: systemVerilogSource}
    file_type: systemVerilogSource
  tb:
    files:
      - tb/tb_dut.sv: {file_type: systemVerilogSource}
    tags: [tb]
  constraints:
    files:
      - constraints/dut.sdc: {file_type: SDC}
parameters:
  WIDTH: {datatype: int, default: 8, paramtype: vlogparam}
  SYNTHESIS: {datatype: bool, paramtype: vlogdefine, default: true}
targets:
  default:
    filesets: [rtl]
  syn:
    default_tool: yosys
    flow: generic
    flow_options: {tool: yosys, arch: xilinx}
    filesets: [rtl, tb, constraints]
    parameters: [WIDTH, SYNTHESIS]
    toplevel: dut
"""


def _fake_synth_resolved(
    work_dir: Path, *, config: str = "lite", toplevel: str = "dut"
) -> target_setup.ResolvedTarget:
    """A ResolvedTarget shaped like a real synth EDAM, under synth's work root."""
    build_root = (
        Path(work_dir) / ".booley" / "build" / "edalize" / "synth" / config / "syn_demo_0" / "syn"
    )
    for rel, body in (
        ("rtl/include/defs.svh", b"`define WIDTH 8\n"),
        ("rtl/pkg.sv", b"package pkg; endpackage\n"),
        ("rtl/dut.sv", b"module dut(input logic clk); endmodule\n"),
        ("constraints/dut.sdc", b"create_clock -name clk -period 4.0 [get_ports clk]\n"),
    ):
        staged = build_root / "src" / "syn_demo_0" / rel
        staged.parent.mkdir(parents=True, exist_ok=True)
        staged.write_bytes(body)
    files = (
        target_setup.ResolvedFile(
            name="src/syn_demo_0/rtl/include/defs.svh",
            file_type="systemVerilogSource",
            is_include=True,
        ),
        target_setup.ResolvedFile(
            name="src/syn_demo_0/rtl/pkg.sv", file_type="systemVerilogSource"
        ),
        target_setup.ResolvedFile(
            name="src/syn_demo_0/rtl/dut.sv", file_type="systemVerilogSource"
        ),
        # A file_type:SDC fileset is required for a synth Target (its absence is
        # a hard error) — so the default fake carries one, exercising the timing
        # SDC path.
        target_setup.ResolvedFile(name="src/syn_demo_0/constraints/dut.sdc", file_type="SDC"),
        target_setup.ResolvedFile(
            name="src/syn_demo_0/tb/tb_dut.sv", file_type="systemVerilogSource", tags=("tb",)
        ),
    )
    params = {
        "WIDTH": {"datatype": "int", "paramtype": "vlogparam", "default": 8},
        "SYNTHESIS": {"datatype": "bool", "paramtype": "vlogdefine", "default": True},
    }
    # Many boundary tests use SynthCli.config() as a compact way to author the
    # fake Target recipe; _write_execution_config writes those Target-owned keys
    # to _FAKE_RECIPE_FILE so booley.toml keeps only valid [flows.synth] policy.
    recipe: dict = {
        "tool": "yosys",
        "synth_mode": "logical",
    }  # upstream FuseSoC flow_options fields
    recipe_path = Path(work_dir) / ".booley" / "config" / _FAKE_RECIPE_FILE
    if recipe_path.is_file():
        recipe.update(json.loads(recipe_path.read_text(encoding="utf-8")))
    return target_setup.ResolvedTarget(
        name=config,
        vlnv="::syn_demo:0",
        toplevel=toplevel,
        eda_tool="yosys",
        flow_options=recipe,
        files=files,
        parameters=params,
        build_root=build_root,
        edam_path=build_root / "syn_demo_0.eda.yml",
    )


def _with_synth_mode(
    resolved: target_setup.ResolvedTarget, mode: str
) -> target_setup.ResolvedTarget:
    """Return a fake Target with an explicit synthesis mode."""
    return dataclasses.replace(
        resolved, flow_options={**resolved.flow_options, "synth_mode": mode}
    )


def _write_syn_demo_project(work_dir: Path) -> None:
    """Materialize the syn_demo fixture on disk: RTL + include + tb + SDC + core."""
    (work_dir / "rtl" / "include").mkdir(parents=True)
    (work_dir / "tb").mkdir(parents=True)
    (work_dir / "rtl" / "include" / "defs.svh").write_text("`define FOO 1\n", encoding="utf-8")
    (work_dir / "rtl" / "pkg.sv").write_text("package pkg; endpackage\n", encoding="utf-8")
    (work_dir / "rtl" / "dut.sv").write_text(
        "module dut #(parameter WIDTH=8)(input logic clk); endmodule\n", encoding="utf-8"
    )
    (work_dir / "tb" / "tb_dut.sv").write_text(
        "module tb_dut; dut d(.clk(1'b0)); endmodule\n", encoding="utf-8"
    )
    (work_dir / "constraints").mkdir()
    (work_dir / "constraints" / "dut.sdc").write_text(
        "create_clock -name clk -period 4.0 [get_ports clk]\n", encoding="utf-8"
    )
    (work_dir / "syn_demo.core").write_text(_SYN_CORE_TEXT, encoding="utf-8")


# The Target-handle entry points that fixtures here replace per test; the AC4
# test needs the genuine ones.
_REAL_RESOLVE_HANDLE = target_setup.resolve_target_handle
_REAL_SETUP_HANDLE = target_setup.setup_command_for_handle


def _real_resolve_handle(handle, **kwargs):
    """Run the genuine Target-handle resolver on the installed FuseSoC, through the launcher."""
    return _REAL_RESOLVE_HANDLE(handle, **kwargs)


@dataclasses.dataclass
class _Resolution:
    """The FuseSoC resolver the autouse fake delegates to; a test swaps ``resolve``."""

    resolve: Callable[..., target_setup.ResolvedTarget]


@pytest.fixture(autouse=True)
def _stub_fusesoc_resolution(tmp_path: Path):
    """Default every test's FuseSoC resolution to a fake synth EDAM.

    A real ``fusesoc run --setup`` against a project with no ``.core`` fails, so
    the execution-path tests resolve through this fake. It yields the holder
    whose ``resolve`` a test replaces to shape the resolved Target; tests that
    exercise resolution itself re-patch ``resolve_target_handle`` inside a ``with``
    block, and the real-FuseSoC tests set ``resolve`` to ``_real_resolve_handle``.
    """
    resolution = _Resolution(
        resolve=lambda handle, **_kwargs: _fake_synth_resolved(tmp_path, config=handle.selector)
    )

    def resolve(*args, **kwargs):
        return resolution.resolve(*args, **kwargs)  # a test may have replaced it

    # Same seam as `_REAL_RESOLVE_HANDLE`: no FuseSoC run or `.core` exists on a test host.
    with patch.object(target_setup, "resolve_target_handle", side_effect=resolve):
        yield resolution


def _stub_plan(
    work_dir: Path, target: str, *, mode: str = "logical", design: str = "dut"
) -> syn_make.SynthPlan:
    """A minimal configured SynthPlan under *target*'s real build dir."""
    build_dir = Path(work_dir) / ".booley" / "build" / "edalize" / "synth" / target / "synth"
    build_dir.mkdir(parents=True, exist_ok=True)
    spec = syn_make.SynthSpec(
        design_name=design,
        sources=(),
        inc_dirs=(),
        defines=(),
        params={},
        liberty=Path(work_dir) / ".booley" / "fake.lib",
        liberty_found=True,
        flatten=True,
        abc_recipe=None,
        frontend="sv2v",
        timing=StaTimingConfig(mode=mode),
    )
    spec.liberty.write_bytes(b"library(cells) {}\n")
    return syn_make.SynthPlan(build_dir=build_dir, spec=spec)


def _write_pdk(lib: Path) -> None:
    """The physical files OpenROAD's preflight reads under ``$PRJ_LIB_DIR``."""
    (lib / "nangate45").mkdir(parents=True, exist_ok=True)
    for name in ("Nangate45_tech.lef", "Nangate45_stdcell.lef", "Nangate45.rc"):
        (lib / "nangate45" / name).write_bytes(b"# pdk\n")


_REAL_CONFIGURE_SYNTH = AsicSynthesizeFlow._configure_synth


def _canned_configure(flow: AsicSynthesizeFlow, target: str, planned: Any) -> syn_make.SynthPlan:
    mode = resolve_synth_mode(planned.resolved.flow_options, target=target)
    if getattr(flow.args, "synth_mode", None) == "logical":  # a screening call lowers the mode
        mode = SynthMode.LOGICAL
    return _stub_plan(Path(flow.args.work_dir), target, mode=mode)


@dataclasses.dataclass
class _Configure:
    """The configure half a test runs, and the plan it returned per Target."""

    configure: Callable[[AsicSynthesizeFlow, str, Any], syn_make.SynthPlan] = _canned_configure
    plans: dict[str, syn_make.SynthPlan] = dataclasses.field(default_factory=dict)


@pytest.fixture(autouse=True)
def _stub_configure_synth():
    """Default the configure half to a canned plan.

    The execution-path tests mock the boundary executor and write canned stage
    files; real script rendering would fail on a host without a Liberty file.
    Tests of what the configure half builds swap the real one back in
    (``SynthCli.configure_for_real``).
    """
    stub = _Configure()

    def fake_configure(self, target, planned):
        stub.plans[target] = stub.configure(self, target, planned)
        return stub.plans[target]

    # `_configure_synth` renders the build dir the EDA tools read, and no test
    # host has them; no public name reaches that step alone.
    with patch.object(AsicSynthesizeFlow, "_configure_synth", fake_configure):
        yield stub


# ===========================================================================
# Commands and invocation (through the Flow's CLI)
# ===========================================================================

_CLEAN_CHECK = "Found and reported 0 problems.\n"
_FINAL_LOOP_WARNING = "Warning: found logic loop in module dut:\n    wire \\feedback\n"


def _yosys_outputs(stat: str) -> dict[str, str]:
    """The files a finished Yosys stage leaves: the stat twice, clean checks, the netlists."""
    return {
        "stat_dut.txt": stat,
        "yosys.log": stat,
        "premap_check_dut.txt": _CLEAN_CHECK,
        "check_dut.txt": _CLEAN_CHECK,
        "synth_dut.v": "module dut; endmodule\n",
        "sv2v_converted.v": "module dut; endmodule\n",
    }


def _stat_files(area: float, cells: int, log: str = "") -> dict[str, str]:
    """A finished Yosys stage with *area* and *cells*; *log* is appended to ``yosys.log``."""
    stat = f"Number of cells: {cells}\nChip area for top module dut: {area}\n"
    mapped = f"Chip area for top module '\\dut': {area}\nNumber of cells: {cells}\n"
    return {**_yosys_outputs(stat), "yosys.log": mapped + log}


def _latch_loop_files(area: float, latches: int) -> dict[str, str]:
    """A Yosys stage whose log names *latches* latches and whose check found one loop."""
    stat = f"Chip area for top module dut: {area}\n"
    mentions = "".join(f"$dlatch cell {index}\n" for index in range(latches))
    return {
        **_yosys_outputs(stat),
        "yosys.log": stat + mentions,
        "premap_check_dut.txt": _FINAL_LOOP_WARNING + "Found and reported 1 problems.\n",
    }


def _leave(build: Path, files: dict[str, str]) -> None:
    """Write *files* under *build* as a run in progress would (newer than its dispatch)."""
    fresh = time.time() + 1
    for name, text in files.items():
        path = build / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode("utf-8"))
        os.utime(path, (fresh, fresh))


#: A fake command's result, alone or with the files it leaves in its build dir.
_Run = SubprocessResult | tuple[SubprocessResult, dict[str, str]]


def _split(run: _Run) -> tuple[SubprocessResult, dict[str, str]]:
    return run if isinstance(run, tuple) else (run, {})


def _ok(**process: Any) -> SubprocessResult:
    return SubprocessResult(returncode=0, stdout="", stderr="", duration_s=1.0, **process)


_PASS_OUTPUT: _Run = (_ok(), _stat_files(6400.0, 100))
_SYNTH_ROOT = ".booley/build/edalize/synth/lite"
_STAGED_SRC = f"{_SYNTH_ROOT}/syn_demo_0/syn/src/syn_demo_0"


@dataclasses.dataclass
class SynthCli:
    """Drive the ASIC Synthesis Flow through ``execute_cli`` against a temporary Project.

    The faked tool output carries no OpenROAD result, so a physical Target's run
    ends in a failed verdict; tests of the configure half read ``configure.plans``
    instead of the exit code.
    """

    project: Path
    resolution: _Resolution
    configure: _Configure
    tool_output: _Run | Callable[[list[str]], _Run] = dataclasses.field(
        default_factory=lambda: _PASS_OUTPUT
    )
    commands: list[list[str]] = dataclasses.field(default_factory=list)
    #: Each command's directory, log and environment.
    children: list[ChildIo] = dataclasses.field(default_factory=list)
    flow: AsicSynthesizeFlow | None = None
    #: Cleared by a test whose sv2v stage ``tool_output`` answers.
    silent_sv2v: bool = True
    #: Each command's timeout.
    timeouts: list[int | None] = dataclasses.field(default_factory=list)
    #: The Flow class to run; a subclass may observe a Target's metrics.
    flow_type: type[AsicSynthesizeFlow] = AsicSynthesizeFlow

    @property
    def child(self) -> ChildIo:
        """The command running now: its build dir is where it leaves files."""
        return self.children[-1]

    def configure_for_real(self, monkeypatch: pytest.MonkeyPatch, pdk: Path) -> None:
        """Run the real configure half against a Liberty file written under *pdk*."""
        liberty = pdk / "cell" / "lib" / "NangateOpenCellLibrary_typical_ccs.lib"
        liberty.parent.mkdir(parents=True)
        liberty.write_bytes(b"library(cells) {}\n")
        _write_pdk(pdk)
        monkeypatch.setenv("PRJ_LIB_DIR", str(pdk))
        self.configure.configure = _REAL_CONFIGURE_SYNTH

    def config(self, body: str) -> None:
        """Write ``[flows.synth]`` plus *body* into the Project's ``booley.toml``."""
        _write_execution_config(self.project, body)

    def run(self, *argv: str, target: str = "lite", human: bool = False) -> EndpointOutcome:
        """Run the Flow on *target* through its CLI; *human* runs it as a terminal user."""
        directory = ["-C"] if human else ["--work-dir"]
        return self._drive(
            lambda flow: (flow if human else adapter_call(flow)).execute_cli(
                ["--target", target, *directory, str(self.project), *argv]
            )
        )

    def run_request(self, target: str = "lite") -> EndpointOutcome:
        """Run the Flow on a typed request, which keeps the Project path as spelled.

        The CLI resolves ``--work-dir``; a typed caller may pass a path behind a link.
        """
        return self._drive(
            lambda flow: flow.execute(SynthRequest(target=target, work_dir=self.project))
        )

    def _drive(self, invoke: Callable[[AsicSynthesizeFlow], ExecutionResult]) -> EndpointOutcome:
        def execute(
            _flow: AsicSynthesizeFlow, cmd: list[str], *, child: ChildIo, **kwargs: Any
        ) -> SubprocessResult:
            """Answer sv2v with a silent success (unless cleared) and the rest from the test."""
            self.commands.append(list(cmd))
            self.children.append(child)
            self.timeouts.append(kwargs.get("timeout"))
            dispatched = time.time()
            if cmd[0] == "sv2v" and self.silent_sv2v:
                result = SubprocessResult(returncode=0)
            else:
                run = self.tool_output(cmd) if callable(self.tool_output) else self.tool_output
                result, files = _split(run)
                _leave(child.directory, files)
            if tuple(cmd) == STRUCTURE_ARGV:
                self._leave_clean_structure(child.directory, dispatched)
            if result.returncode == 0:
                self._leave_outputs(cmd[0], child.directory)
            return result

        self.flow = self.flow_type()
        # No EDA tool runs on test hosts, so the Sandbox subprocess boundary is
        # the one faked seam.
        with patch.object(AsicSynthesizeFlow, "_execute", execute):
            return invoke(self.flow).outcome

    def _leave_clean_structure(self, build_dir: Path, dispatched: float) -> None:
        """Leave a completed structure check that finds nothing, unless the test left one."""
        plan = next(p for p in self.configure.plans.values() if p.build_dir == build_dir)
        report = build_dir / f"structure_{plan.spec.design_name}.txt"
        if not report.exists() or report.stat().st_mtime < dispatched:
            _leave(build_dir, {report.name: _only_structure(_SV2V_STRUCTURE)})

    def _leave_outputs(self, tool: str, build_dir: Path) -> None:
        """Create what *tool* leaves and the test did not, as stale files.

        The Flow requires the files to exist; interpretation must not read them.
        """
        plan = next(p for p in self.configure.plans.values() if p.build_dir == build_dir)
        for name, _ in syn_make.required_outputs(plan.spec.design_name, tool):
            path = build_dir / name
            if not path.exists():
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"stale\n")
                os.utime(path, (1, 1))

    def plan(self, *argv: str, target: str = "lite") -> dict:
        """Dry-run *target* and return the published plan."""
        outcome = self.run("--dry-run", *argv, target=target)
        assert outcome.exit_code == EXIT_SUCCESS, outcome.report_text
        return outcome.detail

    @property
    def run_plan(self):
        """The plan the last run executed.

        A real run publishes no plan (only ``--dry-run`` does), and the dry/real
        equality is the behavior under test, so this reads the Flow's own record.
        """
        assert self.flow is not None
        return self.flow._flow_plan  # the public result carries no real-run plan

    def report(self, target: str = "lite") -> dict:
        """The ``implementation`` object of the per-Target JSON report the last run wrote."""
        path = self.project / ".booley" / "build" / "flow-reports" / f"synth_{target}.json"
        saved = json.loads(path.read_text(encoding="utf-8"))
        assert list(saved) == ["implementation"]
        return saved["implementation"]


@pytest.fixture
def synth_cli(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path_factory: pytest.TempPathFactory,
    pin_memory_budget: Callable[[int], None],
    _stub_fusesoc_resolution: _Resolution,
    _stub_configure_synth: _Configure,
) -> SynthCli:
    tools = tmp_path_factory.mktemp("eda")
    for name in ("sv2v", "yosys", "openroad"):  # found on PATH, never run
        PathToolFake.install(tools / "bin", name, monkeypatch)
    _write_pdk(tools / "lib")
    monkeypatch.setenv("PRJ_LIB_DIR", str(tools / "lib"))
    # The in-process CLI runs only inside the Sandbox.
    monkeypatch.setenv("BOOLEY_CONTAINER", "1")
    # An inherited runtime dir would send reports and events away from the Project.
    monkeypatch.delenv("BOOLEY_RUNTIME_DIR", raising=False)
    pin_memory_budget(64 * 1024)
    return SynthCli(tmp_path, _stub_fusesoc_resolution, _stub_configure_synth)


def _operands(argv: list[str], flag: str) -> list[str]:
    return [argv[index + 1] for index, arg in enumerate(argv) if arg == flag]


def _has_tokens(argv: list[str], *tokens: str) -> bool:
    """Whether *tokens* appear in *argv* as one adjacent run."""
    return any(argv[i : i + len(tokens)] == list(tokens) for i in range(len(argv)))


def _staged(
    resolved: target_setup.ResolvedTarget, data: bytes | None = None
) -> target_setup.ResolvedTarget:
    """Write the resolved files under the build root, as a FuseSoC setup does.

    Files that already exist keep their content unless *data* is given.
    """
    for item in resolved.files:
        path = item.absolute(resolved.build_root)
        if data is not None or not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data or b"x")
    return resolved


def _resolving(make: Callable[[Path], target_setup.ResolvedTarget]):
    """A resolver that builds and stages its Target for the checkout it is asked about."""

    def resolve(handle, **_kwargs):
        return _staged(make(Path(handle.project_root)))

    return resolve


def test_dry_run_plans_every_selected_target(synth_cli: SynthCli) -> None:
    outcome = synth_cli.run("--dry-run", target="lite,full")

    assert outcome.exit_code == EXIT_SUCCESS
    assert "Dry run" in outcome.report_text
    assert outcome.report_blocks is None
    assert [unit["selector"] for unit in outcome.detail["work_units"]] == ["lite", "full"]
    assert list((synth_cli.project / _SYNTH_ROOT).parent.glob(".plan-*")) == []


def test_dry_run_setup_writes_only_inside_the_booley_directory(synth_cli: SynthCli) -> None:
    mine = synth_cli.project / ".booley-synth-plan-mine" / "notes.txt"
    other = (synth_cli.project / _SYNTH_ROOT).parent / ".plan-other" / "notes.txt"
    for path in (mine, other):
        path.parent.mkdir(parents=True)
        path.write_bytes(b"mine")
    before = sorted(synth_cli.project.iterdir())
    during: list[list[str]] = []
    ignores: list[bytes] = []
    resolve = synth_cli.resolution.resolve

    def watch(*args, **kwargs):
        during.append(sorted(synth_cli.project.iterdir()))
        # The planning scratch lies below build/, which already ignores itself.
        ignores.append((synth_cli.project / ".booley" / "build" / ".gitignore").read_bytes())
        return resolve(*args, **kwargs)

    synth_cli.resolution.resolve = watch

    assert synth_cli.run("--dry-run").exit_code == EXIT_SUCCESS
    assert synth_cli.run().exit_code == EXIT_SUCCESS
    assert during[0] == before
    assert ignores[0] == b"*\n"
    assert [path.read_bytes() for path in (mine, other)] == [b"mine", b"mine"]


def test_dry_and_real_runs_plan_the_same_work(synth_cli: SynthCli, tmp_path: Path) -> None:
    sentinel = work_root_for(tmp_path, "synth", "lite") / "sentinel.txt"
    sentinel.parent.mkdir(parents=True, exist_ok=True)
    sentinel.write_bytes(b"keep")

    dry = synth_cli.plan()
    assert sentinel.read_bytes() == b"keep"

    outcome = synth_cli.run()

    assert outcome.exit_code == EXIT_SUCCESS, outcome.report_text
    assert dry["semantic_plan_fingerprint"] == synth_cli.run_plan.semantic_plan_fingerprint


def test_dry_run_lists_the_commands_the_run_executes(
    synth_cli: SynthCli, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    synth_cli.configure_for_real(monkeypatch, tmp_path / "pdk")

    def resolve(handle, *, build_root: Path, **_kwargs):
        # As FuseSoC does, stage under the build root asked for: a dry run asks elsewhere.
        resolved = _fake_synth_resolved(Path(handle.project_root))
        return _staged(dataclasses.replace(resolved, build_root=build_root / "syn_demo_0" / "syn"))

    synth_cli.resolution.resolve = resolve
    (unit,) = synth_cli.plan()["work_units"]
    synth_cli.run()

    planned = [command["argv"] for command in unit["commands"]]
    assert planned == synth_cli.commands
    assert [argv[0] for argv in planned] == ["sv2v", "yosys", "yosys"]
    assert planned[-1] == list(STRUCTURE_ARGV)


def test_physical_dry_run_discloses_runtime_clock_validation(
    synth_cli: SynthCli, tmp_path: Path
) -> None:
    synth_cli.resolution.resolve = lambda *_a, **_k: _with_synth_mode(
        _fake_synth_resolved(tmp_path), "physical"
    )

    recipe = synth_cli.plan()["work_units"][0]["recipe"]

    assert "clock creation is validated by OpenROAD at runtime" in recipe["clock_validation"]


@pytest.mark.skipif(
    shutil.which("git") is None or os.name == "nt",
    reason="`booley worktree prepare` runs only in the Sandbox on POSIX with git",
)
def test_synth_plan_identity_matches_in_booley_worktree(
    synth_cli: SynthCli, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same Target and inputs plan identically in the main and a worktree checkout.

    Sources are named by FuseSoC's export name, so the identity does not
    depend on the checkout.
    """
    import argparse

    pytest.importorskip("fusesoc")
    pytest.importorskip("edalize")
    from booley.harness import worktree_cmd

    # `booley worktree prepare` refuses a foreign ambient BOOLEY_DIR.
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    root = tmp_path / "repo"
    _write_syn_demo_project(root)
    booley_dir = root / ".booley"
    (booley_dir / "config").mkdir(parents=True, exist_ok=True)
    (booley_dir / "config" / "booley.toml").write_text("[flows.synth]\n", encoding="utf-8")
    (booley_dir / "FUSESOC_IGNORE").write_text("", encoding="utf-8")
    for args in (
        ("init",),
        ("config", "user.name", "Test User"),
        ("config", "user.email", "test@example.com"),
        ("add", "rtl", "tb", "constraints", "syn_demo.core"),
        ("commit", "-m", "init"),
    ):
        run_bounded_child(["git", *args], cwd=root, check=True)
    worktree = tmp_path / "wt"
    run_bounded_child(
        ["git", "worktree", "add", "-q", "-b", "wt", str(worktree), "HEAD"], cwd=root, check=True
    )
    # Prepared before any run, so the Snapshot holds no generated state.
    assert (
        worktree_cmd.run(argparse.Namespace(worktree_command="prepare", path=worktree), worktree)
        == 0
    )

    def plans(checkout: Path):
        synth_cli.project = checkout
        with (
            patch.object(target_setup, "resolve_target_handle", side_effect=_real_resolve_handle),
            patch.object(target_setup, "setup_command_for_handle", _REAL_SETUP_HANDLE),
        ):
            dry = synth_cli.plan(target="syn")
            synth_cli.run(target="syn")
        return dry, synth_cli.run_plan

    main_dry, main_real = plans(root)
    wt_dry, wt_real = plans(worktree)

    assert main_dry["semantic_plan_fingerprint"] == wt_dry["semantic_plan_fingerprint"]
    assert main_real.semantic_plan_fingerprint == wt_real.semantic_plan_fingerprint
    unit = main_dry["work_units"][0]
    prefix = "src/syn_demo_0/"
    assert unit["sources"] == [
        prefix + name
        for name in ("rtl/include/defs.svh", "rtl/pkg.sv", "rtl/dut.sv", "tb/tb_dut.sv")
    ]
    assert unit["constraints"] == [f"{prefix}constraints/dut.sdc"]


_ABC_SCRIPT = '[flows.synth.advanced_settings_yosys]\nabc_script = "+strash;map"\n'
_ABC_RECIPE = '[flows.synth.advanced_settings_yosys]\nabc_recipe = "fast"\n'


def _recipe_argv_cases() -> list[Any]:
    return [
        pytest.param(
            "",
            [],
            [("--ppa-profile", "balanced"), ("--frontend", "sv2v"), ("--flatten",)],
            ["--no-flatten"],
            id="defaults",
        ),
        pytest.param(
            'ppa_profile = "compact"\nsynth_mode = "physical"\n'
            "[flows.synth.advanced_settings_yosys]\nabc_delay_ps = 3333\n"
            "[flows.synth.advanced_settings_openroad]\n"
            "placement_density = 0.72\nrepair_hold = true\n",
            [],
            [
                ("--synth-mode", "physical"),
                ("--ppa-profile", "compact"),
                ("--abc-delay-ps", "3333"),
                ("--placement-density", "0.72"),
                ("--repair-hold",),
            ],
            [],
            id="profile-and-backend-settings",
        ),
        pytest.param(
            'ppa_profile = "compact"\n' + _ABC_RECIPE,
            ["--ppa-profile", "balanced"],
            [("--ppa-profile", "balanced")],
            ["--abc-recipe"],
            id="cli-profile-resets-backend-settings",
        ),
        pytest.param(
            _ABC_SCRIPT,
            ["--abc-recipe", "fast"],
            [("--abc-recipe", "fast")],
            ["--abc-script"],
            id="cli-abc-recipe-replaces-script",
        ),
        pytest.param(
            _ABC_RECIPE,
            ["--abc-script", "+strash;map"],
            [("--abc-script", "+strash;map")],
            ["--abc-recipe"],
            id="cli-abc-script-replaces-recipe",
        ),
        pytest.param(
            "flatten = true\nsdc = true\n",
            [],
            [("--flatten",)],
            ["--sdc", "--no-flatten"],
            id="flatten-true-and-retired-sdc-flag",
        ),
        pytest.param(
            "flatten = true\n",
            ["--no-flatten"],
            [("--no-flatten",)],
            ["--flatten"],
            id="cli-no-flatten-beats-config",
        ),
        pytest.param(
            "flatten = false\n", [], [("--no-flatten",)], ["--flatten"], id="flatten-false"
        ),
        pytest.param(
            "", ["--frontend", "slang"], [("--frontend", "slang")], [], id="cli-frontend"
        ),
        pytest.param(
            'frontend = "slang"\nslang_options = ["--single-unit", "--allow-use-before-declare"]\n',
            [],
            [
                ("--frontend", "slang"),
                ("--slang-option=--single-unit",),
                ("--slang-option=--allow-use-before-declare",),
            ],
            [],
            id="target-frontend-and-slang-options",
        ),
    ]


def test_recipe_carries_the_target_and_call_options(synth_cli: SynthCli) -> None:
    for case in _recipe_argv_cases():
        config, args, present, absent = case.values
        synth_cli.config(config)

        argv = synth_cli.plan(*args)["work_units"][0]["recipe"]["recipe_args"]

        for tokens in present:
            assert _has_tokens(argv, *tokens), (case.id, tokens, argv)
        for token in absent:
            assert token not in argv, (case.id, token, argv)


@pytest.mark.parametrize(
    ("config", "message"),
    [
        pytest.param("synth_mode = true\n", "synth_mode", id="bool-synth-mode"),
        pytest.param('synth_mode = "placed"\n', "must be one of", id="unknown-synth-mode"),
        pytest.param(
            'timing_engine = "opensta"\n', "timing_engine is retired", id="timing-engine"
        ),
        pytest.param(
            "[flows.synth.yosys]\n", r"yosys is retired.*advanced_settings_yosys", id="yosys-table"
        ),
        pytest.param(
            "[flows.synth.openroad]\n",
            r"openroad is retired.*advanced_settings_openroad",
            id="openroad-table",
        ),
        pytest.param(
            'synth_mode = "logical"\n'
            "[flows.synth.advanced_settings_openroad]\nplacement_density = 0.72\n",
            r"cannot be set.*logical",
            id="openroad-settings-in-logical-mode",
        ),
        pytest.param('flatten = "yes"\n', "flatten", id="non-bool-flatten"),
        pytest.param('ppa_profile = "speed"\n', "ppa_profile", id="unknown-ppa-profile"),
        pytest.param(
            'synth_mode = "physical"\n'
            '[flows.synth.advanced_settings_openroad]\nrepair_hold = "yes"\n',
            r"advanced_settings_openroad\.repair_hold must be a boolean",
            id="non-bool-repair-hold",
        ),
        pytest.param(
            'synth_mode = "physical"\n[flows.synth.advanced_settings_openroad]\nutilization_pct = 0\n',
            r"advanced_settings_openroad\.utilization_pct must be greater than zero",
            id="zero-utilization",
        ),
        pytest.param(
            '[flows.synth.advanced_settings_yosys]\nabc_recipe = "fast"\nabc_script = "+strash"\n',
            "cannot set both",
            id="both-abc-controls",
        ),
        pytest.param(
            "[flows.synth.advanced_settings_yosys]\nabc_delay_ps = 3333.5\n",
            "positive integer",
            id="fractional-abc-delay",
        ),
        pytest.param(
            '[flows.synth.advanced_settings_yosys]\nabc_recip = "fast"\n',
            "unknown setting",
            id="unknown-yosys-setting",
        ),
        pytest.param(
            'synth_mode = "physical"\n[flows.synth.advanced_settings_openroad]\n'
            "repair_setp = false\n",
            "unknown setting",
            id="unknown-openroad-setting",
        ),
        pytest.param(
            'synth_mode = "physical"\n[flows.synth.advanced_settings_openroad]\nmax_fanout = 50\n',
            "unknown setting",
            id="retired-openroad-setting",
        ),
        pytest.param('frontend = "verilator"\n', r"frontend must be one of", id="frontend"),
        pytest.param(
            'frontend = "verilog"\n',
            r"SystemVerilog sources \(\S+pkg\.sv, \S+dut\.sv\).*'sv2v' or 'slang'",
            id="systemverilog-target",
        ),
        pytest.param(
            'slang_options = "--single-unit"\n',
            r"slang_options must be a non-empty list",
            id="slang-options",
        ),
        pytest.param(
            "timing_report_paths = 0\n", r"^synth: .*timing_report_paths", id="report-paths"
        ),
        pytest.param('[flows.synth.timing]\nengine = "sta"\n', "'engine' is retired", id="key"),
        pytest.param(
            'synth_mode = "physical"\n[flows.synth.advanced_settings_openroad]\nutilization_pct = 150\n',
            r"candidate lite: utilization_pct must be between 0 and 100",
            id="ppa",
        ),
    ],
)
def test_invalid_recipe_fails_planning(synth_cli: SynthCli, config: str, message: str) -> None:
    synth_cli.config(config)

    for outcome in (synth_cli.run("--dry-run"), synth_cli.run()):
        assert outcome.exit_code == EXIT_ERROR
        assert re.search(message, outcome.report_text), outcome.report_text
    assert list((synth_cli.project / _SYNTH_ROOT).parent.glob(".plan-*")) == []


def test_report_size_reaches_the_backend_but_not_the_recipe(
    synth_cli: SynthCli, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    synth_cli.configure_for_real(monkeypatch, tmp_path / "pdk")
    synth_cli.resolution.resolve = _resolving(
        lambda root: _with_synth_mode(_fake_synth_resolved(root), "physical")
    )
    default_recipe = synth_cli.plan()["work_units"][0]["recipe"]
    synth_cli.config("timing_report_paths = 3\n")

    assert synth_cli.plan()["work_units"][0]["recipe"] == default_recipe
    # The rendered build dir has no tool output here, so the verdict is not the claim.
    synth_cli.run()
    plan = synth_cli.configure.plans["lite"]
    assert plan.spec.timing.report_paths == 3
    script = (plan.build_dir / "run_openroad.tcl").read_text(encoding="utf-8")
    assert "report_checks -path_delay min -sort_by_slack -group_path_count 3 " in script
    assert "reports/timing/hold.rpt" in script


def _physical_target_without_usable_sdc(case: str, project: Path):
    """A physical Target whose SDC is unusable in way *case*."""
    resolved = _with_synth_mode(_fake_synth_resolved(project), "physical")
    if case == "outside":
        outside = project.parent / "outside.sdc"
        outside.write_text("create_clock -period 4 [get_ports clk]\n", encoding="utf-8")
        return dataclasses.replace(
            resolved, files=(target_setup.ResolvedFile(name=str(outside), file_type="SDC"),)
        )
    if case == "missing":
        resolved.sdc_files[0].absolute(resolved.build_root).unlink()
    if case == "none":
        return dataclasses.replace(
            resolved, files=tuple(f for f in resolved.files if f.file_type != "SDC")
        )
    return resolved


@pytest.mark.parametrize(
    ("case", "message"),
    [
        ("outside", "escapes the selected checkout"),
        ("missing", "SDC file not found"),
        ("unreadable", "SDC file is not readable"),
        ("none", "no timing constraints"),
    ],
)
def test_unusable_sdc_fails_physical_planning(
    case: str, message: str, synth_cli: SynthCli, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    synth_cli.project = project
    resolved = _physical_target_without_usable_sdc(case, project)
    synth_cli.resolution.resolve = lambda *_a, **_k: resolved
    if case == "unreadable":
        sdc = resolved.sdc_files[0].absolute(resolved.build_root)
        read_bytes = Path.read_bytes

        def read_bytes_or_deny(path: Path) -> bytes:
            if path == sdc:
                raise OSError("permission denied")
            return read_bytes(path)

        monkeypatch.setattr(Path, "read_bytes", read_bytes_or_deny)

    # A screening run of a physical Target still needs the Target's SDC.
    for extra in ((), ("--synth-mode", "logical")):
        outcome = synth_cli.run("--dry-run", *extra)

        assert outcome.exit_code == EXIT_ERROR
        assert message in outcome.report_text, outcome.report_text


def test_synth_mode_override_keeps_the_target_rules(synth_cli: SynthCli) -> None:
    # The fake `lite` Target is logical: asking for its own mode changes nothing.
    assert (
        synth_cli.plan("--synth-mode", "logical")["work_units"][0]["recipe"]
        == synth_cli.plan()["work_units"][0]["recipe"]
    )

    outcome = synth_cli.run("--synth-mode", "physical")

    assert outcome.exit_code == EXIT_ERROR
    assert "'lite'" in outcome.report_text
    assert "only lower" in outcome.report_text
    assert synth_cli.commands == []

    # The Target's own OpenROAD settings are validated as authored, then ignored.
    synth_cli.config(
        'synth_mode = "physical"\n[flows.synth.advanced_settings_openroad]\nutilization_pct = 150\n'
    )
    outcome = synth_cli.run("--dry-run", "--synth-mode", "logical")
    assert outcome.exit_code == EXIT_ERROR
    assert "utilization_pct must be between 0 and 100" in outcome.report_text


def test_paths_resolve_from_a_worktree_behind_a_linked_ancestor(
    synth_cli: SynthCli, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Codespace worktree sits under the symlinked ``.booley`` entry.

    ``/workspaces/picorv32/.booley/common/worktrees/zbb`` is physically
    ``/workspaces/booley-prj-picorv32/common/worktrees/zbb``. Resolved source
    paths are physical, so a relative path taken against the linked
    spelling climbed out of the checkout (``../../../../booley-prj-...``)
    and synthesis reported "Extra RTL file not found".
    """
    physical = tmp_path / "workspaces" / "booley-prj" / "common" / "worktrees" / "zbb"
    physical.mkdir(parents=True)
    project = tmp_path / "workspaces" / "picorv32"
    project.mkdir()
    symlink_or_skip(project / ".booley", physical.parent.parent.parent)
    work_dir = project / ".booley" / "common" / "worktrees" / "zbb"
    resolved = _with_synth_mode(_fake_synth_resolved(work_dir), "physical")
    synth_cli.project = work_dir
    # The work root is wiped before each resolution, so the files are staged per call.
    synth_cli.resolution.resolve = lambda *_a, **_k: _staged(resolved)

    synth_cli.configure_for_real(monkeypatch, tmp_path / "pdk")

    outcome = synth_cli.run_request()

    # Every path names the staged file the Target means, physically inside the checkout.
    spec = synth_cli.configure.plans["lite"].spec
    staged = {item.name: item.absolute(resolved.build_root) for item in resolved.files}
    assert spec.sources == (
        staged["src/syn_demo_0/rtl/pkg.sv"],
        staged["src/syn_demo_0/rtl/dut.sv"],
    )
    assert spec.inc_dirs == (staged["src/syn_demo_0/rtl/include/defs.svh"].parent,)
    staged_sdc = work_root_for(physical, "synth", "lite").resolve() / "synth" / "sdc" / "0_dut.sdc"
    assert tuple(spec.timing.sdc) == (staged_sdc,)
    assert all(
        path.is_relative_to(physical.resolve()) for path in (*spec.sources, *spec.timing.sdc)
    )
    assert "not found" not in outcome.report_text
    assert "escapes" not in outcome.report_text


@pytest.mark.parametrize(
    ("top", "defines", "expected"),
    [
        ("core_tb", {}, ["testbench"]),
        ("MY_TB", {}, ["testbench"]),
        ("u_tb_ctrl", {"SIMULATION_SPEED": 2}, []),
        ("dut", {"SIMULATION": True}, ["SIMULATION"]),
        ("dut", {"SIMULATION": 1}, ["SIMULATION"]),
        ("foo_tb", {"SIMULATION": True}, ["testbench", "SIMULATION"]),
    ],
)
def test_simulation_shaped_target_warns(
    synth_cli: SynthCli,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    top: str,
    defines: dict[str, object],
    expected: list[str],
) -> None:
    resolved = dataclasses.replace(
        _fake_synth_resolved(tmp_path, toplevel=top),
        parameters={
            name: {"paramtype": "vlogdefine", "default": value} for name, value in defines.items()
        },
    )
    synth_cli.resolution.resolve = lambda *_a, **_k: resolved

    with caplog.at_level(logging.WARNING):
        synth_cli.plan()

    warnings = [
        r.getMessage() for r in caplog.records if r.getMessage().startswith("Synth lite: ")
    ]
    assert len(warnings) == len(expected), warnings
    for warning, fragment in zip(warnings, expected, strict=True):
        assert fragment in warning


@pytest.mark.parametrize(
    ("config", "args", "timeout_ms"),
    [
        ("", [], 1800000),
        ("timeout_ms = 5400000\n", [], 5400000),
        ("timeout_ms = 5400000\n", ["--timeout-ms", "900000"], 900000),
    ],
    ids=["default", "config", "cli-over-config"],
)
def test_timeout_precedence(
    synth_cli: SynthCli, config: str, args: list[str], timeout_ms: int
) -> None:
    synth_cli.config(config)

    assert synth_cli.plan(*args)["work_units"][0]["timeout_ms"] == timeout_ms


def test_resolution_gets_a_clean_isolated_build_root(synth_cli: SynthCli, tmp_path: Path) -> None:
    """Planning stages once in unleased scratch; execution promotes it under the lease."""
    work_roots = {t: work_root_for(tmp_path, "synth", t) for t in ("lite", "full")}
    stale_files: dict[str, Path] = {}
    for target, work_root in work_roots.items():
        stale = work_root / "core_0" / target / "src" / "old.sv"
        stale.parent.mkdir(parents=True)
        stale.write_text("module old; endmodule\n", encoding="utf-8")
        stale_files[target] = stale
    seen: dict[str, list[tuple[Path, Path, bool, bool]]] = {"lite": [], "full": []}

    def resolve(handle, *, build_root, **_kwargs):
        target = handle.selector
        seen[target].append(
            (
                Path(handle.project_root).resolve(),
                Path(build_root),
                stale_files[target].exists(),
                is_work_root_leased(work_roots[target]),
            )
        )
        resolved = _fake_synth_resolved(tmp_path, config=target)
        staged_root = Path(build_root) / "syn_demo_0" / "syn"
        return _staged(
            dataclasses.replace(
                resolved, build_root=staged_root, edam_path=staged_root / "syn_demo_0.eda.yml"
            )
        )

    synth_cli.resolution.resolve = resolve
    assert synth_cli.run(target="lite,full").exit_code == EXIT_SUCCESS
    for target, work_root in work_roots.items():
        assert len(seen[target]) == 1
        plan_root, plan_dir, plan_stale, plan_leased = seen[target][0]
        assert (plan_root, plan_stale, plan_leased) == (tmp_path.resolve(), True, False)
        assert plan_dir.parent == work_root.parent
        assert plan_dir.name.startswith(f".plan-{target}-")
        assert not stale_files[target].exists()
        assert (
            work_root / "syn_demo_0" / "syn" / "src" / "syn_demo_0" / "rtl" / "dut.sv"
        ).is_file()
        assert list(work_root.parent.glob(".plan-*")) == []


def _write_logical_syn_demo_git_project(
    tmp_path: Path, *, absolute_sdc: bool = False, sdc_override: str | None = None
) -> None:
    _write_syn_demo_project(tmp_path)
    (tmp_path / ".booley").mkdir(exist_ok=True)
    core_path = tmp_path / "syn_demo.core"
    text = core_path.read_text(encoding="utf-8").replace(
        "arch: xilinx", "arch: xilinx, synth_mode: logical"
    )
    if sdc_override is not None:
        text = text.replace("constraints/dut.sdc", sdc_override)
    elif absolute_sdc:
        sdc_abs = (tmp_path / "constraints" / "dut.sdc").resolve().as_posix()
        text = text.replace("constraints/dut.sdc", sdc_abs)
    core_path.write_text(text, encoding="utf-8")
    _git_project(tmp_path)


def test_candidate_reuses_planned_setup_without_splitting_rtl_and_evidence(
    synth_cli: SynthCli, tmp_path: Path
) -> None:
    """Promoting planned staging wipes workspace corruption without splitting RTL and evidence."""
    _write_logical_syn_demo_git_project(tmp_path)
    work_root = work_root_for(tmp_path, "synth", "syn")
    staged_rtl = work_root / "syn_demo_0" / "syn" / "src" / "syn_demo_0" / "rtl" / "dut.sv"
    v1_rtl = (tmp_path / "rtl" / "dut.sv").read_bytes()
    v1_sdc = (tmp_path / "constraints" / "dut.sdc").read_bytes()
    expected_v1_src = run_evidence.capture_flow_source_evidence(tmp_path, "syn").source_sha256
    v2_rtl = b"module dut #(parameter WIDTH=8)(input logic clk); wire v2; endmodule\n"
    v2_sdc = b"create_clock -name clk -period 2.5 [get_ports clk]\n"
    candidate_calls: list[tuple[Path, bool]] = []
    executed_rtl: list[bytes] = []
    corrupted = False

    def resolve(handle, *, build_root, **kwargs):
        nonlocal corrupted
        if Path(handle.project_root).resolve() == tmp_path.resolve():
            candidate_calls.append((Path(build_root), is_work_root_leased(work_root)))
        elif not corrupted:
            corrupted = True
            (tmp_path / "rtl" / "dut.sv").write_bytes(v2_rtl)
            (tmp_path / "constraints" / "dut.sdc").write_bytes(v2_sdc)
            staged_rtl.parent.mkdir(parents=True, exist_ok=True)
            staged_rtl.write_bytes(b"// CORRUPTED\n")
        return _real_resolve_handle(handle, build_root=build_root, **kwargs)

    def tool_output(_cmd: list[str]) -> _Run:
        if getattr(synth_cli.flow, "_execution_role", "candidate") == "candidate":
            executed_rtl.append(staged_rtl.read_bytes())
        return _PASS_OUTPUT

    synth_cli.resolution.resolve = resolve
    synth_cli.tool_output = tool_output
    assert synth_cli.run("--baseline", "HEAD", target="syn").exit_code == EXIT_SUCCESS
    assert len(candidate_calls) == 1
    assert candidate_calls[0][0].name.startswith(".plan-syn-") and candidate_calls[0][1] is False
    assert executed_rtl == [v1_rtl] * 2  # synthesis, then its structure check
    report = synth_cli.report("syn")
    assert report["provenance"]["producer"]["source_sha256"] == expected_v1_src
    assert (
        report["recipe"]["snapshot"]["constraints"][0]["sha256"]
        == hashlib.sha256(v1_sdc).hexdigest()
    )
    assert list(work_root.parent.glob(".plan-*")) == []


def _setup_stale_mutation_project(tmp_path: Path, mutation: str) -> None:
    if mutation == "absolute-sdc-symlink":
        ext_sdc = tmp_path / "ext_sdc"
        ext_sdc.mkdir(parents=True, exist_ok=True)
        sdc_a = ext_sdc / "a.sdc"
        sdc_b = ext_sdc / "b.sdc"
        sdc_a.write_bytes(b"create_clock -name clk -period 10.0 [get_ports clk]\n")
        sdc_b.write_bytes(b"create_clock -name clk -period 2.5 [get_ports clk]\n")
        link = ext_sdc / "active.sdc"
        symlink_or_skip(link, sdc_a)
        _write_logical_syn_demo_git_project(
            tmp_path, sdc_override=(tmp_path.resolve() / "ext_sdc" / "active.sdc").as_posix()
        )
        return
    _write_logical_syn_demo_git_project(tmp_path, absolute_sdc=(mutation == "absolute-sdc"))
    if mutation == "missing-scratch":
        stale = (
            work_root_for(tmp_path, "synth", "syn")
            / "syn_demo_0"
            / "syn"
            / "src"
            / "syn_demo_0"
            / "rtl"
            / "dut.sv"
        )
        stale.parent.mkdir(parents=True, exist_ok=True)
        stale.write_bytes(b"module dut; wire stale; endmodule\n")


def _apply_stale_mutation(tmp_path: Path, mutation: str, candidate_scratch: Path | None) -> None:
    if mutation == "core":
        core_path = tmp_path / "syn_demo.core"
        core_path.write_text(
            core_path.read_text(encoding="utf-8") + "\n# edited after planning\n", encoding="utf-8"
        )
    elif mutation == "absolute-sdc":
        (tmp_path / "constraints" / "dut.sdc").write_bytes(
            b"create_clock -name clk -period 2.5 [get_ports clk]\n"
        )
    elif mutation == "absolute-sdc-symlink":
        link = tmp_path / "ext_sdc" / "active.sdc"
        link.unlink()
        symlink_or_skip(link, tmp_path / "ext_sdc" / "b.sdc")
    elif mutation == "missing-scratch" and candidate_scratch is not None:
        shutil.rmtree(candidate_scratch)


@pytest.mark.parametrize(
    "mutation", ["core", "absolute-sdc", "absolute-sdc-symlink", "missing-scratch"]
)
def test_execution_stale_catalog_error_surfaces_as_infra_error(
    synth_cli: SynthCli, tmp_path: Path, mutation: str
) -> None:
    """Post-plan .core, unexported input, or scratch loss fails closed as a per-Target error."""
    _setup_stale_mutation_project(tmp_path, mutation)
    work_root = work_root_for(tmp_path, "synth", "syn")
    edited = False
    candidate_calls = 0
    candidate_dispatched = 0
    candidate_scratch: Path | None = None

    def resolve(handle, *, build_root, **kwargs):
        nonlocal edited, candidate_calls, candidate_scratch
        if Path(handle.project_root).resolve() == tmp_path.resolve():
            candidate_calls += 1
            candidate_scratch = Path(build_root)
        elif not edited:
            edited = True
            _apply_stale_mutation(tmp_path, mutation, candidate_scratch)
        return _real_resolve_handle(handle, build_root=build_root, **kwargs)

    def tool_output(_cmd: list[str]) -> _Run:
        nonlocal candidate_dispatched
        if getattr(synth_cli.flow, "_execution_role", "candidate") == "candidate":
            candidate_dispatched += 1
        return _PASS_OUTPUT

    synth_cli.resolution.resolve = resolve
    synth_cli.tool_output = tool_output
    outcome = synth_cli.run("--baseline", "HEAD", target="syn")
    assert outcome.exit_code == EXIT_ERROR
    assert candidate_calls == 1
    assert candidate_dispatched == 0
    report = synth_cli.report("syn")
    expected_msg = {
        "core": "stale",
        "absolute-sdc": "changed after planning",
        "absolute-sdc-symlink": "changed after planning",
        "missing-scratch": "prepared staging missing",
    }[mutation]
    assert expected_msg in report["status"]["infra_error"].lower()
    assert report["recipe"]["fingerprint"] is None
    assert report["recipe"]["snapshot"] is None
    assert list(work_root.parent.glob(".plan-*")) == []


def test_resolution_failure_is_an_infrastructure_error(
    synth_cli: SynthCli, tmp_path: Path
) -> None:
    def fail(*_args, **_kwargs):
        raise TargetResolutionError("no such target")

    synth_cli.resolution.resolve = fail

    outcome = synth_cli.run()

    assert outcome.exit_code == EXIT_ERROR
    assert "synth planning failed" in outcome.report_text
    assert "no such target" in outcome.report_text
    assert outcome.detail["plan"]["flow"] == "synth"
    assert outcome.detail["plan"]["aggregate_errors"]
    assert outcome.detail["lite"]["infra_error"]

    work_root = work_root_for(tmp_path, "synth", "lite")
    sentinel = work_root / "sentinel.txt"
    sentinel.parent.mkdir(parents=True, exist_ok=True)
    sentinel.write_bytes(b"keep")

    def fail_full(handle, *, build_root, **_kwargs):
        if handle.selector == "full":
            raise TargetResolutionError("no such target full")
        resolved = _fake_synth_resolved(tmp_path, config=handle.selector)
        staged_root = Path(build_root) / "syn_demo_0" / "syn"
        return _staged(dataclasses.replace(resolved, build_root=staged_root))

    synth_cli.resolution.resolve = fail_full
    partial = synth_cli.run(target="lite,full")
    assert partial.exit_code == EXIT_ERROR
    assert [unit["selector"] for unit in partial.detail["plan"]["work_units"]] == ["lite"]
    assert any("full" in err for err in partial.detail["plan"]["aggregate_errors"])
    assert sentinel.read_bytes() == b"keep"
    assert list(work_root.parent.glob(".plan-*")) == []


@pytest.mark.parametrize("dry_run", [False, True], ids=["normal", "dry-run"])
def test_planning_keyboard_interrupt_cleans_up_scratch(
    synth_cli: SynthCli, tmp_path: Path, dry_run: bool
) -> None:
    """Interrupting FuseSoC setup during planning removes its .plan-* scratch directory."""
    work_root = work_root_for(tmp_path, "synth", "lite")

    def interrupt(*_args, **_kwargs):
        raise KeyboardInterrupt

    synth_cli.resolution.resolve = interrupt
    with pytest.raises(KeyboardInterrupt):
        synth_cli.run(*(["--dry-run"] if dry_run else []))
    assert list(work_root.parent.glob(".plan-*")) == []


@pytest.mark.skipif(os.name != "posix", reason="the short root is the Linux Sandbox's /tmp")
@pytest.mark.parametrize(
    ("result", "physical"),
    [
        pytest.param(_PASS_OUTPUT, False, id="success"),
        pytest.param(SubprocessResult(returncode=2), False, id="failure"),
        pytest.param(SubprocessResult(returncode=-1, timed_out=True), False, id="timeout"),
        pytest.param(_PASS_OUTPUT, True, id="physical"),
    ],
)
def test_sandbox_gives_yosys_a_short_tmpdir_removed_after_the_run(
    synth_cli: SynthCli,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    result: _Run,
    physical: bool,
) -> None:
    """Yosys's ABC hangs under a TMPDIR over 35 characters (#4730): it gets its own."""
    long_tmp = tmp_path / ("j" * 80)
    long_tmp.mkdir()
    monkeypatch.setenv("TMPDIR", str(long_tmp))
    monkeypatch.setattr("tempfile.tempdir", str(long_tmp))
    carried: list[tuple[str, Path, bool]] = []

    def record(cmd: list[str]) -> _Run:
        if "TMPDIR" in synth_cli.child.env:
            directory = Path(synth_cli.child.env["TMPDIR"])
            carried.append((cmd[0], directory, directory.is_dir()))
        return result

    synth_cli.tool_output = record
    if physical:
        synth_cli.resolution.resolve = lambda *_a, **_k: _with_synth_mode(
            _fake_synth_resolved(synth_cli.project), "physical"
        )
    synth_cli.run()

    # Only Yosys, for synthesis and then the structure check, gets its own TMPDIR.
    checked = _split(result)[0].returncode == 0
    assert [tool for tool, _, _ in carried] == ["yosys", *["yosys"] * checked]
    for _, directory, existed in carried:
        assert existed
        assert directory.parent == Path("/tmp")
        assert len(str(directory)) <= 35
        assert not directory.exists()


def test_synth_label_carries_target_source_bytes(synth_cli: SynthCli) -> None:
    from booley.flows import job_resources

    labels: list[job_resources.ResourceLabel | None] = []

    def record_label(_cmd: list[str]) -> _Run:
        labels.append(job_resources.current_label())
        return _PASS_OUTPUT

    resolved = _fake_synth_resolved(synth_cli.project)
    synth_cli.tool_output = record_label
    synth_cli.resolution.resolve = lambda *_a, **_k: _staged(resolved, b"0123456789")

    assert synth_cli.run().exit_code == EXIT_SUCCESS

    label, check_label = labels  # synthesis, then the structure check
    assert check_label == label
    assert label is not None
    assert [log.name for log in label.kill_logs] == ["sv2v.log", "yosys.log", "openroad.log"]
    assert label == job_resources.ResourceLabel(
        "lite",
        "synth",
        split=job_resources.SYNTH_PHASES,
        source_bytes=50,
        kill_logs=label.kill_logs,
    )


def test_real_fusesoc_synth_setup(
    synth_cli: SynthCli, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """End-to-end: a real `fusesoc run --setup` leaves a resolved synth EDAM.

    Proves the RTL sources/top/typed-params resolve, the build dir is
    relocatable, and synth feeds the resolved filelist + include
    dir + defines to the synthesis spec.
    """
    pytest.importorskip("fusesoc")
    pytest.importorskip("edalize")
    work_dir = tmp_path / "proj"
    _write_syn_demo_project(work_dir)
    synth_cli.project = work_dir
    synth_cli.resolution.resolve = _real_resolve_handle

    synth_cli.configure_for_real(monkeypatch, tmp_path / "pdk")

    synth_cli.run(target="syn")

    spec = synth_cli.configure.plans["syn"].spec
    assert spec.design_name == "dut"
    # Resolved RTL sources; the include header surfaces as an include dir, not a source.
    sources = [path.as_posix() for path in spec.sources]
    assert [path.rsplit("/", 2)[-2:] for path in sources] == [["rtl", "pkg.sv"], ["rtl", "dut.sv"]]
    assert any(path.as_posix().endswith("rtl/include") for path in spec.inc_dirs)
    # The file_type:SDC fileset supplies the timing SDC (a Target with no SDC
    # would have hard-errored).
    assert [Path(path).name.endswith("dut.sdc") for path in spec.timing.sdc] == [True]
    assert spec.defines == ("SYNTHESIS",)
    assert spec.params == {"WIDTH": "8"}
    # Resolved build dir lives under the worktree and is relocatable.
    edam = next((work_dir / ".booley" / "build").rglob("*.eda.yml"))
    assert str(work_dir) not in edam.read_text(encoding="utf-8")


# How sv2v and the slang frontend are handed the staged copy of the syn_demo `rtl/` directory.
_RTL_COPY = "../syn_demo_0/syn/src/syn_demo_0/rtl"


@pytest.mark.parametrize(
    ("log", "error", "failure", "provenance"),
    [
        pytest.param(
            "sv2v",
            f"cannot read {_RTL_COPY}/dut.sv: invalid byte\n{_RTL_COPY}/gen.sv:1: note",
            ("sv2v: cannot read rtl/dut.sv: invalid byte\n", f"{_RTL_COPY}/gen.sv:1: note"),
            (),
            id="sv2v",
        ),
        pytest.param(
            "yosys",
            f"{_RTL_COPY}/dut.sv:2:3: error: expected expression",
            ("rtl/dut.sv:2:3: error: expected expression",),
            (),
            id="slang",
        ),
        pytest.param(
            "yosys",
            "ERROR: syntax error at sv2v_converted.v:2",
            ("ERROR: syntax error at sv2v_converted.v:2",),
            ("  - rtl/pkg.sv", "  - rtl/dut.sv"),
            id="converted",
        ),
    ],
)
def test_4996_synthesis_output_names_project_paths(
    synth_cli: SynthCli,
    tmp_path: Path,
    log: str,
    error: str,
    failure: tuple[str, ...],
    provenance: tuple[str, ...],
) -> None:
    """Issue #4996: warnings, failure text and the source list name Project paths.

    The tools read FuseSoC's staged copies, so they print paths no checkout has. A
    path that is no Target source (`gen.sv`, `sv2v_converted.v`) stays as printed,
    and `run.log` keeps the tools' own text.
    """
    pytest.importorskip("fusesoc")
    work_dir = tmp_path / "proj"
    _write_syn_demo_project(work_dir)
    (work_dir / ".booley").mkdir()
    synth_cli.project = work_dir
    synth_cli.resolution.resolve = _real_resolve_handle
    warning = f"WARNING: {_RTL_COPY}/dut.sv:1:1: ignored attribute"

    def configure(flow: AsicSynthesizeFlow, target: str, planned: Any) -> syn_make.SynthPlan:
        plan = _stub_plan(work_dir, target)
        resolved = planned.resolved
        sources = tuple(f.absolute(resolved.build_root) for f in resolved.rtl_hdl_source_files)
        return dataclasses.replace(plan, spec=dataclasses.replace(plan.spec, sources=sources))

    def tool(cmd: list[str]) -> SubprocessResult:
        if cmd[0] != log:
            return SubprocessResult(returncode=0)
        build_dir = synth_cli.child.directory
        (build_dir / "sv2v.log").write_bytes((warning + "\n").encode())
        with (build_dir / f"{log}.log").open("a", encoding="utf-8", newline="\n") as stage_log:
            stage_log.write(error + "\n")
        # Windows file times lag the dispatch clock: date the logs past it so they read as fresh.
        future = time.time() + 60
        for name in {"sv2v", log}:
            os.utime(build_dir / f"{name}.log", (future, future))
        return SubprocessResult(returncode=2)

    synth_cli.tool_output = tool
    synth_cli.silent_sv2v = False
    # This canned plan also carries the Target's sources, which the source list prints.
    synth_cli.configure.configure = configure
    outcome = synth_cli.run(target="syn")

    report = synth_cli.report("syn")
    (group,) = report["conditions"]["warning_summary"]["representatives"]
    assert group["message"] == "WARNING: rtl/dut.sv:1:1: ignored attribute"
    failure_text = (
        (report["status"]["infra_error"] or "") + "\n" + report["status"]["diagnostic_excerpt"]
    )
    for fragment in failure:
        assert fragment in failure_text
    assert "syn_demo_0/rtl/dut.sv" not in failure_text + outcome.report_text
    run_log = (work_dir / ".booley" / "build" / "edalize" / "synth" / "syn" / "run.log").read_text(
        encoding="utf-8"
    )
    assert warning in run_log
    for line in provenance:
        assert line in run_log


def test_failed_fusesoc_setup_is_recorded_as_synth_prepare(
    synth_cli: SynthCli, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The Synthesis Flow's own setup runner measures the setup, whatever its outcome."""
    from booley.runtime import resource_history

    work_dir = tmp_path / "proj"
    _write_syn_demo_project(work_dir)
    monkeypatch.setattr(TargetCatalog, "build", _REAL_CATALOG_BUILD)
    monkeypatch.setattr(target_setup, "setup_command_for_handle", _REAL_SETUP_HANDLE)
    failing_setup = canned_command(SubprocessResult(returncode=1, stderr="setup broke"))
    synth_cli.project = work_dir
    synth_cli.resolution.resolve = lambda handle, **kwargs: _REAL_RESOLVE_HANDLE(
        handle, **{**kwargs, "fusesoc_cmd": failing_setup}
    )

    outcome = synth_cli.run(target="syn")

    assert outcome.exit_code == EXIT_ERROR
    assert "failed (exit 1)" in outcome.report_text
    assert "setup broke" in outcome.report_text
    assert synth_cli.commands == []
    (record,) = resource_history.load_records(tmp_path)
    key = record["key"]
    assert (
        record["flow"],
        key["target"],
        key["phase"],
        record["outcome"],
        record["returncode"],
    ) == ("synth", "syn", "synth_prepare", "exit_nonzero", 1)


def test_recipe_identity_ignores_isolated_checkout_path(tmp_path: Path) -> None:
    left_root = tmp_path / "baseline"
    right_root = tmp_path / "candidate"
    constraint = Path("constraints/dut.sdc")
    for root in (left_root, right_root):
        path = root / constraint
        path.parent.mkdir(parents=True)
        path.write_text("create_clock -period 4 [get_ports clk]\n", encoding="utf-8")

    left = _fake_synth_resolved(tmp_path / "left-build")
    right = _fake_synth_resolved(tmp_path / "right-build")
    left = dataclasses.replace(
        left,
        files=(
            target_setup.ResolvedFile(
                name=str(left_root / constraint), file_type="SDC", core="::syn_demo:0"
            ),
        ),
    )
    right = dataclasses.replace(
        right,
        files=(
            target_setup.ResolvedFile(
                name=str(right_root / constraint), file_type="SDC", core="::syn_demo:0"
            ),
        ),
    )

    left_snapshot = synthesis_recipe_snapshot(left, default_recipe_args(), target="lite")
    right_snapshot = synthesis_recipe_snapshot(right, default_recipe_args(), target="lite")

    assert left_snapshot == right_snapshot
    assert synthesis_recipe_snapshot_fingerprint(
        left_snapshot
    ) == synthesis_recipe_snapshot_fingerprint(right_snapshot)
    assert left_snapshot["flow"] == "synth"
    assert left_snapshot["constraints"] == [
        {
            "core": "::syn_demo:0",
            "sha256": hashlib.sha256((left_root / constraint).read_bytes()).hexdigest(),
        }
    ]

    (right_root / constraint).write_text(
        "create_clock -period 5 [get_ports clk]\n", encoding="utf-8"
    )
    changed_snapshot = synthesis_recipe_snapshot(right, default_recipe_args(), target="lite")
    assert synthesis_recipe_snapshot_fingerprint(
        changed_snapshot
    ) != synthesis_recipe_snapshot_fingerprint(left_snapshot)


def test_recipe_schema_bumps_without_default_clock(tmp_path: Path):
    for mode, schema in [("logical", 4), ("physical", 5)]:
        snapshot = synthesis_recipe_snapshot(
            dataclasses.replace(_fake_synth_resolved(tmp_path), flow_options={"synth_mode": mode}),
            default_recipe_args(),
            target="lite",
        )
        assert snapshot["schema"] == schema
        assert "default_clock_ps" not in snapshot
        assert "ppa_profile_settings" not in snapshot

        previous = {**snapshot, "schema": 3}
        assert synthesis_recipe_snapshot_fingerprint(previous) != (
            synthesis_recipe_snapshot_fingerprint(snapshot)
        )
        assert synthesis_recipe_changes(previous, snapshot) == [
            {"path": "schema", "before": 3, "after": schema}
        ]


def test_physical_fanout_policy_invalidates_old_recipe(tmp_path):
    snapshot = synthesis_recipe_snapshot(
        dataclasses.replace(
            _fake_synth_resolved(tmp_path), flow_options={"synth_mode": "physical"}
        ),
        default_recipe_args(),
        target="lite",
    )
    previous = {
        **snapshot,
        "technology": {**snapshot["technology"], "physical_fanout_policy": "native-point-v1"},
    }
    assert synthesis_recipe_snapshot_fingerprint(previous) != (
        synthesis_recipe_snapshot_fingerprint(snapshot)
    )


def test_config_error_surfaces_as_infra_error(synth_cli: SynthCli) -> None:
    """The run path reports a config error like a resolution failure
    (returncode-2 infra error), not an unhandled crash of the Flow.

    A CLI run rejects a bad recipe while planning, so only a Target resolved at
    run time without a plan reaches the ``BoundaryError`` branch of
    ``AsicSynthesizeFlow._synthesize_target``, which only ``_execute_target``
    drives without one.
    """
    synth_cli.config("synth_mode = true\n")
    flow = AsicSynthesizeFlow()
    adapter_call(flow).parse_args(["--target", "lite", "--work-dir", str(synth_cli.project)])

    metrics, output = flow._execute_target("lite")

    assert metrics.returncode == 2
    assert "synth_mode" in (metrics.infra_error or "")
    assert "synth_mode" in output


def test_empty_selection_is_an_error(tmp_path: Path) -> None:
    """Through the CLI an empty ``--target`` turns into automatic Target selection
    (and the lenient test catalog has no ``list``), so only ``_run`` reaches the
    ``no Target selected`` refusal in ``ImplementationFlow._run``."""
    flow = AsicSynthesizeFlow()
    adapter_call(flow).parse_args(["--target", "", "--work-dir", str(tmp_path)])

    assert flow._run().exit_code == EXIT_ERROR


def _perclock_marker(name: str, period_ns, wns_ns, whs_ns, same_clock: bool = True) -> str:
    """Render one canonical STA_PERCLOCK marker line for tests.

    ``None`` is emitted as the ``NA`` sentinel the parser maps back to None.
    """

    def _tok(v):
        return "NA" if v is None else f"{v:.6f}"

    return (
        f"STA_PERCLOCK: name={name} period_ns={period_ns:.6f} "
        f"wns_ns={_tok(wns_ns)} whs_ns={_tok(whs_ns)} "
        f"setup_same_clock={int(same_clock)}\n"
    )


# ===========================================================================
# Yosys stat grammar and tool output (public parser and the Flow's own run)
# ===========================================================================


def _synthesize(
    synth_cli: SynthCli,
    files: dict[str, str] | None = None,
    *,
    mode: str = "logical",
    toml: str = "",
    stale: Collection[str] = (),
    plan: dict[str, Any] | None = None,
    at: str = "",
    structure: _Run | Callable[[], _Run] | None = None,
    **process: Any,
) -> tuple[EndpointOutcome, dict[str, Any]]:
    """Run the Flow once; the fake command leaves *files* under the build dir.

    Names in *stale* get an mtime older than the dispatch. *process* shapes the fake
    result for the stage *at* (the last one by default); the other stages succeed.
    A *plan* dict replaces those fields of the configured plan's spec. *structure*
    answers the structure check.
    """
    synth_cli.config(f'synth_mode = "{mode}"\n{toml}')
    build = synth_cli.project / _SYNTH_ROOT / "synth"
    process.setdefault("returncode", 0)
    process.setdefault("stdout", "")
    process.setdefault("stderr", "")

    at = at or ("openroad" if mode == "physical" else "yosys")
    synth_cli.silent_sv2v = at != "sv2v"

    def tool_output(argv: list[str]) -> SubprocessResult:
        fresh = time.time() + 1
        for name, text in (files or {}).items():
            path = build / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(text.encode("utf-8"))
            stamp = 0 if name in stale else fresh
            os.utime(path, (stamp, stamp))
        if structure is not None and argv[-1] == "structure.ys":
            return structure() if callable(structure) else structure
        return SubprocessResult(**process) if argv[0] == at else SubprocessResult(returncode=0)

    synth_cli.tool_output = tool_output
    if plan is not None:

        def configure(_flow: AsicSynthesizeFlow, target: str, _planned: Any) -> syn_make.SynthPlan:
            stub = _stub_plan(synth_cli.project, target, mode=mode)
            return dataclasses.replace(stub, spec=dataclasses.replace(stub.spec, **plan))

        synth_cli.configure.configure = configure
    return synth_cli.run(), synth_cli.report()


def _report_view(outcome: EndpointOutcome, report: dict[str, Any]) -> dict[str, Any]:
    """The ``implementation`` object with metrics, conditions, grade and exit code on one level."""
    return {
        **report,
        **report["metrics"],
        **report["conditions"],
        **report["status"],
        **report["status"]["completion"],
        "grade": report["status"]["grade"],
        "failure_reasons": report["status"]["failure_reasons"],
        "exit_code": outcome.exit_code,
    }


def _implementation(path: Path) -> dict[str, Any]:
    """The ``implementation`` object a per-Target report file holds as its only key."""
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert list(saved) == ["implementation"]
    return saved["implementation"]


def _stat_view(stat_text: str, log: str | None = None) -> dict[str, Any]:
    stat = yosys_parsing.parse_stage_stat(stat_text, log)
    return {
        "area": stat.area_um2,
        "cells": stat.cells,
        "wires": stat.wires,
        "processes": stat.processes,
        # None: no usable stat section, so the Flow counts `$dlatch` mentions instead.
        "latches": sum(stat.latch_types.values()) if stat.section is not None else None,
        "latch_types": stat.latch_types,
    }


_CAPTURED_YOSYS_068_STAT = (
    "3. Printing statistics.\n\n=== latch ===\n\n"
    "        +----------Local Count, excluding submodules.\n        | \n"
    "        5 wires\n        5 wire bits\n        5 public wires\n"
    "        5 public wire bits\n        4 ports\n        4 port bits\n"
    "        2 cells\n        1   $_DFF_P_\n        1   $_DLATCH_P_\n"
)
_CAPTURED_LIBERTY_STAT = (
    "4. Printing statistics.\n\n=== latch ===\n\n"
    "        +----------Local Count, excluding submodules.\n"
    "        |        +-Local Area, excluding submodules.\n        |        | \n"
    "        5        - wires\n        5        - wire bits\n"
    "        5        - public wires\n        5        - public wire bits\n"
    "        4        - ports\n        4        - port bits\n        2        2 cells\n"
    "        1        2   $_DFF_P_\n        1        -   $_DLATCH_P_\n\n"
    "   Area for cell type $_DLATCH_P_ is unknown!\n\n"
    "   Chip area for module '\\latch': 2.000000\n"
    "     of which used for sequential elements: 0.000000 (0.00%)\n"
)
_CAPTURED_HIERARCHY_STAT = (
    "3. Printing statistics.\n\n=== top ===\n\n"
    "        +----------Local Count, excluding submodules.\n        | \n"
    "        3 wires\n        4 wire bits\n        3 public wires\n"
    "        4 public wire bits\n        3 ports\n        4 port bits\n"
    "        2 submodules\n        2   child\n\n=== child ===\n\n"
    "        +----------Local Count, excluding submodules.\n        | \n"
    "        3 wires\n        3 wire bits\n        3 public wires\n"
    "        3 public wire bits\n        3 ports\n        3 port bits\n"
    "        1 cells\n        1   $_DLATCH_P_\n\n=== design hierarchy ===\n\n"
    "        +----------Count including submodules.\n        | \n"
    "        2 top\n        1 child\n\n"
    "        +----------Count including submodules.\n        | \n"
    "        9 wires\n       10 wire bits\n        9 public wires\n"
    "       10 public wire bits\n        9 ports\n       10 port bits\n"
    "        - memories\n        - memory bits\n        - processes\n"
    "        2 cells\n        2   $_DLATCH_P_\n        2 submodules\n        2   child\n"
)
_STAT_STAGE = "Printing statistics.\n"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        pytest.param(
            "Chip area for top module '\\x': 12345\n", {"area": 12345.0}, id="integer-area"
        ),
        pytest.param(
            "Number of cells: 12345\nChip area for top module '\\m': 1000.0\n",
            {"area": 1000.0, "cells": 12345},
            id="cell-count",
        ),
        pytest.param("", {"area": None, "cells": None, "wires": 0, "processes": 0}, id="empty"),
        # #1078: a complete but malformed token leaves the area unknown.
        pytest.param("Chip area for top module dut: e+-\n", {"area": None}, id="token-e+-"),
        pytest.param("no wire info", {"wires": 0}, id="no-wires"),
        pytest.param("synthesis completed", {"processes": 0}, id="no-processes"),
        pytest.param(
            "3. Printing statistics.\n=== child ===\n  1 cells\n  1 $_DLATCH_P_\n"
            "=== design hierarchy ===\n  9 wires\n  - processes\n  2 cells\n  2 $_DLATCH_P_\n",
            {"latches": 2, "wires": 9, "processes": 0},
            id="hierarchy-inventory-is-aggregate-only",
        ),
        pytest.param(
            "1. Printing statistics.\n=== dut ===\n  Number of cells: 8\n"
            "  $_DLATCH_P_ 8\n  Chip area for top module dut: 10\n"
            "2. Printing statistics.\n=== dut ===\n  5 - wires\n  0 - processes\n"
            "  2 - cells\n  2 1e1 NAND2\n  Chip area for top module dut: 2e1\n"
            "3. Printing statistics.\n=== dut ===\n",
            {"latches": 0, "area": 20.0, "cells": 2, "wires": 5, "processes": 0},
            id="latest-modern-zero-overrides-legacy-and-truncated-tail",
        ),
        pytest.param(
            "Printing statistics.\n  9 cells\n  2 - $adlatch\n  3 - $_DLATCHSR_PPP_\n"
            "  2 - $_SR_PP_\n  2 - DLH_X1\n",
            {"latches": 5},
            id="variants-exclude-sr-and-mapped-names",
        ),
        pytest.param(
            _CAPTURED_YOSYS_068_STAT,
            {"area": None, "cells": 2, "wires": 5, "latches": 1, "processes": 0},
            id="captured-logical",
        ),
        pytest.param(
            _CAPTURED_LIBERTY_STAT,
            {"area": 2.0, "cells": 2, "wires": 5, "latches": 1, "processes": 0},
            id="captured-liberty",
        ),
        pytest.param(
            _CAPTURED_HIERARCHY_STAT,
            {"area": None, "cells": 2, "wires": 9, "latches": 2, "processes": 0},
            id="captured-hierarchy",
        ),
        pytest.param(
            "    \\DLH_X1 _DLATCH_P_ (.D( D), .G( E), .Q( Q));\n"
            "    \\DLL_X1 _DLATCH_N_ (.D( D), .GN( E), .Q( Q));\n"
            "Printing statistics.\n=== top ===\n  2 cells\n  2 child\n"
            "=== child ===\n  1 cells\n  1 2.66 DLH_X1\n"
            "=== design hierarchy ===\n  2 cells\n  2 5.32 DLH_X1\n"
            "End of script.\n",
            {"latches": 2},
            id="mapped-latches-count-hierarchy-once-and-ignore-unused-mapping",
        ),
        pytest.param(
            "Printing statistics.\n=== top ===\n  2 cells\n  1 DLH_X1\n  1 latch_buffer\n",
            {"latches": 0},
            id="latch-like-library-names-without-mapping",
        ),
        pytest.param(
            "Printing statistics.\n=== top ===\n  Number of cells: 2\n"
            "  Chip area for top module top: 20\n"
            "=== child ===\n  Number of cells: 1\n  $_DLATCH_P_ 1\n"
            "  Chip area for module child: 5\n",
            {"area": 20.0, "cells": 1},
            id="top-area-survives-module-inventory-selection",
        ),
        pytest.param(
            (
                "=== dut ===\n  2 2e1 cells\n  5 - wires\n"
                "  10 - wire bits\n  99 - public wires\n  99 - memory bits\n"
                "  2 - processes\n  2 2e1 NAND2\n",
                "Printing statistics.\n  8 cells\n  8 $_DLATCH_P_\nEnd of script.\n",
            ),
            {"cells": 2, "wires": 5, "processes": 2, "latch_types": {}},
            id="stat-file-overrides-the-earlier-log-stage",
        ),
        pytest.param(
            "Warning: found $dlatch in cell A\n  9 $_DFF_P_\nPrinting statistics.\n=== dut ===\n",
            {"latches": None},
            id="unusable-stat-headers-ignore-pre-stat-tally-decoy",
        ),
        # F-19: a `$dlatch` named in a techmap trace is not an extra inferred latch.
        pytest.param(
            "Executing TECHMAP pass: mapping $dlatch cells\n"
            "Warning: found $dlatch in cell A\n"
            "Number of cells:                 42\n"
            "  $dlatch                          1\n"
            "  NAND2_X1                        41\n",
            {"latches": 1},
            id="stat-tally-over-occurrences",
        ),
        pytest.param(
            _STAT_STAGE + "     $_DLATCH_P_    3\nblah $dlatch blah\n",
            {"latches": 3},
            id="prefers-stat-tally",
        ),
        pytest.param(
            _STAT_STAGE + "        1   $_DLATCH_P_\n", {"latches": 1}, id="count-first-tally"
        ),
        pytest.param(
            (_STAT_STAGE + "        1   $_DLATCH_P_\n")
            + "Executing Verilog backend.\n"
            + (_STAT_STAGE + "        1   $_DLATCH_P_\n")
            + (_STAT_STAGE + "        1   $_DLATCH_P_\n"),
            {"latches": 1},
            id="repeated-stat-blocks-are-not-summed",
        ),
        pytest.param(
            _STAT_STAGE + "        2   $_DLATCH_P_\n     $_DLATCH_N_    3\n",
            {"latches": 5},
            id="variants-accumulate-in-the-final-block",
        ),
        pytest.param(
            "Warning: found $dlatch in cell A\n"
            + _STAT_STAGE
            + "        1   $_DLATCH_P_\n"
            + "Executing Verilog backend.\n"
            + _STAT_STAGE
            + "        4   $_DFF_PP0_\n",
            {"latches": 0},
            id="final-clean-stat-overrides-earlier-mentions",
        ),
        pytest.param(
            "13. Printing statistics.\n        1 cells\n        1   $_DLATCH_P_\n"
            "\nWarnings: 1 unique messages, 1 total\nEnd of script.\n"
            "ERROR: diagnostic excerpt follows:\n        9   $_DLATCH_N_\n",
            {"latches": 1},
            id="tally-shaped-appended-diagnostic-is-ignored",
        ),
        pytest.param(
            "Warning: found $dlatch in cell A\n13. Printing statistics.\n",
            {"latches": None},
            id="incomplete-stat-marker",
        ),
        # F-29: `$driver$...($dlatch)` helper cells that opt folds away leave no latch row.
        pytest.param(
            "Setting constant 0-bit at position 0 on $driver$x.fifo_ff[1] ($dlatch)\n" * 20
            + _STAT_STAGE
            + "     $_DFF_PP0_   4160\n",
            {"latches": 0},
            id="stat-ran-with-no-latch-row",
        ),
        pytest.param("proc $dlatch here\nanother $dlatch\n", {"latches": None}, id="no-stat"),
        pytest.param(
            "Number of cells: 1234\n"
            "Chip area for module '\\sub_mod': 100.50\n"
            "Chip area for top module '\\design': 456.78\n",
            {"area": 456.78},
            id="top-module-area",
        ),
        pytest.param(
            "Chip area for module '\\a': 100.0\nChip area for module '\\b': 200.0\n",
            {"area": 200.0},
            id="fallback-last-match",
        ),
        # #1078: a non-finite or partial number is no area; the latest complete
        # statistics section is the one selected.
        *(
            pytest.param(f"Chip area for top module dut: {token}\n", {"area": None}, id=token)
            for token in ("1.2.3", "1e999", "NaN", "inf", "-")
        ),
        pytest.param(
            "1. Printing statistics.\n=== dut ===\n  Number of cells: 1\n"
            "  Chip area for top module dut: 1\n"
            "2. Printing statistics.\n=== dut ===\n  2 - cells\n"
            "  Chip area for top module dut: 2e1\n"
            "3. Printing statistics.\n=== dut ===\n",
            {"area": 20.0},
            id="latest-complete-section",
        ),
    ],
)
def test_final_stat_inventory(text: str | tuple[str, str], expected: dict[str, Any]) -> None:
    view = _stat_view(text) if isinstance(text, str) else _stat_view(*text)
    assert {key: view[key] for key in expected} == expected


@pytest.mark.parametrize("area", ["", "- ", "12 ", "12.5 ", "1.2e+2 "])
@pytest.mark.parametrize("cell_first", [False, True])
def test_modern_stat_latch_columns(area: str, cell_first: bool) -> None:
    row = f"$_DLATCH_P_ 8 {area}" if cell_first else f"8 {area}$_DLATCH_P_"
    view = _stat_view(f"13. Printing statistics.\n=== dut ===\n  16 {area}cells\n  {row}\n")
    assert (view["latches"], view["cells"]) == (8, 16)


@pytest.mark.parametrize("cell", ["DLH_X1", "DLL_X1", "custom_latch"])
@pytest.mark.parametrize("row", ["  {cell} 2", "  2 {cell}", "  2 5.32 {cell}"])
def test_mapped_latches_use_dfflibmap_types_and_final_inventory(cell: str, row: str) -> None:
    log = (
        f"    \\{cell} _DLATCH_P_ (.D( D), .G( E), .Q( Q));\n"
        "    \\DFF_X1 _DFF_P_ (.CK( C), .D( D), .Q( Q));\n"
        "Printing statistics.\n=== top ===\n  3 cells\n  3 $_DLATCH_P_\n"
        "End of script.\n"
    )
    stat = (
        "Printing statistics.\n=== top ===\n  4 10.0 cells\n"
        f"{row.format(cell=cell)}\n  1 2.66 $_DLATCH_N_\n  1 4.52 DFF_X1\n"
    )
    expected = {cell: 2, "$_DLATCH_N_": 1}
    assert yosys_parsing.parse_stage_stat(stat, log).latch_types == expected
    # A stat file without an inventory falls back to the log's last statistics.
    assert yosys_parsing.parse_stage_stat("no inventory\n", log + stat).latch_types == expected


@pytest.mark.parametrize(
    "cell", ["$dlatchsr", "$_DLATCH_NN0_", "$_DLATCH_NP1_", "$_DLATCH_PN0_", "$_DLATCH_PP1_"]
)
@pytest.mark.parametrize("cell_first", [False, True])
def test_reset_and_set_reset_latch_inventory(cell: str, cell_first: bool) -> None:
    row = f"{cell} 3 -" if cell_first else f"3 - {cell}"
    assert _stat_view(f"Printing statistics.\n  3 - cells\n  {row}\n")["latches"] == 3


_MAPPED_STAT = (
    "Chip area for top module '\\design_top': 52480.00\n"
    "Number of cells: 12345\n"
    "Number of wires: 42\n"
)
_ABC_NETLIST = "ABC: netlist : i/o = 4/2 area =10.0 delay ={delay} lev = 3\n"
_PLACED_STAT = "Number of cells: 100\nChip area for top module '\\top': 500.0\n"
_PLACED_AREA = "Design area 640.25 u^2 50% utilization.\nOPENROAD_INSTANCE_COUNT: 112\n"
_PHYSICAL_TIMING = (
    # period 2.0 ns, wns +0.75 ns -> crit path (2.0-0.75)*1000 = 1250 ps, Fmax 800 MHz.
    "STA_PERCLOCK: name=clk period_ns=2.000000 wns_ns=0.750000 whs_ns=0.100000"
    " setup_same_clock=1\n"
    # A cross-clock worst path has a slack but no critical path or Fmax.
    "STA_PERCLOCK: name=x period_ns=8.000000 wns_ns=1.429488 whs_ns=0.200000"
    " setup_same_clock=0\n"
    "STA_PERCLOCK: name=slow period_ns=4.000000 wns_ns=NA whs_ns=NA setup_same_clock=1\n"
    "STA_WORST_SLACK_NS: 0.500000\n"
    "STA_WORST_SLACK_NS: -0.200000\n"
    "STA_REG2REG_SLACK_NS: -0.400000\n"
    "STA_REG2REG_CLOCKS: same_clock=1 capture_period_ns=1.700000\n"
)


@pytest.mark.parametrize(
    ("mode", "files", "expected", "clocks"),
    [
        pytest.param(
            "logical",
            {
                **_yosys_outputs(_MAPPED_STAT),
                "log_abc_dut.txt": _ABC_NETLIST.format(delay="125.00")
                + _ABC_NETLIST.format(delay="400.00"),
            },
            {
                "area_um2": 52480.0,
                "area_kge": pytest.approx(65.7644),
                "area_source": "yosys_mapped",
                "cell_count": 12345,
                "cell_count_source": "yosys_mapped",
                "wire_count": 42,
                "wns_ns": None,
                "reg2reg_slack_ns": None,
                "reg2reg_fmax_mhz": None,
                "estimated_fmax_mhz": pytest.approx(2500.0),
                "yosys": True,
                "structural_checks": True,
                "passed": True,
            },
            {},
            id="logical",
        ),
        pytest.param(
            "logical",
            {
                **_yosys_outputs("Chip area for top module '\\t': 100.0\n"),
                "log_abc_dut.txt": _ABC_NETLIST.format(delay="0.00"),
            },
            {
                "area_um2": 100.0,
                "wns_ns": None,
                "reg2reg_fmax_mhz": None,
                "estimated_fmax_mhz": None,
            },
            {},
            id="logical-no-timing",
        ),
        pytest.param(
            "physical",
            {
                **_yosys_outputs(_PLACED_STAT + "Number of wires: 42\n"),
                "log_abc_dut.txt": _ABC_NETLIST.format(delay="250.00"),
                "openroad.log": _PLACED_AREA + _PHYSICAL_TIMING,
            },
            {
                "area_um2": 640.25,
                "area_source": "openroad_post_optimization",
                "cell_count": 112,
                "cell_count_source": "openroad_post_optimization",
                "wire_count": 42,
                "wns_ns": -0.2,
                "reg2reg_slack_ns": -0.4,
                "reg2reg_fmax_mhz": 476.19,
                "estimated_fmax_mhz": None,
            },
            {
                "clk": {
                    "wns_ns": 0.75,
                    "whs_ns": 0.1,
                    "critical_path_ps": 1250.0,
                    "fmax_mhz": 800.0,
                },
                "x": {"wns_ns": 1.429488, "whs_ns": 0.2, "critical_path_ps": None},
                "slow": {"wns_ns": None, "whs_ns": None, "critical_path_ps": None},
            },
            id="physical",
        ),
        pytest.param(
            "physical",
            {**_yosys_outputs(_PLACED_STAT), "openroad.log": "no placement report\n"},
            {"cell_count": 100, "cell_count_source": "yosys_mapped"},
            {},
            id="physical-no-instance-count",
        ),
    ],
)
def test_tool_output_reaches_the_report(
    synth_cli: SynthCli,
    mode: str,
    files: dict[str, str],
    expected: dict[str, Any],
    clocks: dict[str, Any],
) -> None:
    outcome, report = _synthesize(synth_cli, files, mode=mode)
    view = _report_view(outcome, report)
    # An absent value is omitted from the report; the table spells it None.
    assert {key: view.get(key) for key in expected} == expected
    per_clock = view["per_clock"]
    assert per_clock.keys() == clocks.keys()
    for clock, values in clocks.items():
        assert {key: per_clock[clock][key] for key in values} == pytest.approx(values)


_INLINE_AREA = "Chip area for module 'dut': 100.0\n"


@pytest.mark.parametrize(
    ("log", "expected"),
    [
        pytest.param(
            _INLINE_AREA + "Warning: found $dlatch in cell A\nWarning: found $dlatch in cell B\n",
            # The structure check, not the count, decides a latch's verdict.
            {"latches": 2, "has_critical": False},
            id="dlatch-mentions",
        ),
        pytest.param(
            "Executing TECHMAP pass: mapping $dlatch cells\n"
            "Warning: found $dlatch in cell A\n"
            "Number of cells:                 42\n"
            "  $dlatch                          1\n"
            "  NAND2_X1                        41\n" + _INLINE_AREA,
            {"latches": 1},
            id="stat-tally",
        ),
        pytest.param(
            "Number of processes: 3\nNumber of cells: 10\n" + _INLINE_AREA,
            {
                "process_count": 3,
                "has_critical": True,
                "failure_reasons": ["critical structural conditions"],
            },
            id="processes",
        ),
        # F-29: `$driver$...($dlatch)` helper cells fold away; stat then prints no latch row.
        pytest.param(
            "Setting constant 0-bit at position 0 on $driver$x.fifo_ff[1] ($dlatch)\n"
            * 20
            + "Printing statistics.\n  4160 cells\n  4160 $_DFF_PP0_\n"
            "Chip area for top module dut: 100.0\n",
            {"latches": 0, "passed": True},
            id="stat-without-latches",
        ),
        pytest.param(
            _INLINE_AREA + "Warning: found $dlatch in cell A\n13. Printing statistics.\n",
            {"latches": 1},
            id="incomplete-stat-marker-keeps-the-mention-count",
        ),
        pytest.param(
            _INLINE_AREA + "synthesis completed OK\n",
            {
                "latches": 0,
                "comb_loops": 0,
                "multi_driven": 0,
                "has_critical": False,
                "passed": True,
            },
            id="clean",
        ),
    ],
)
def test_yosys_stage_files_decide_the_structural_verdict(
    synth_cli: SynthCli, log: str, expected: dict[str, Any]
) -> None:
    files = {**_yosys_outputs(_INLINE_AREA), "yosys.log": log}
    outcome, report = _synthesize(synth_cli, files)
    view = _report_view(outcome, report)
    assert {key: view[key] for key in expected} == expected


_LOADER_LINE = "{exe}: error while loading shared libraries: libx.so: missing"
_PHYSICAL_FILES = {
    "openroad_dut.v": "module dut; endmodule\n",
    "reports/timing/overall.rpt": "timing report\n",
    "reports/timing/overall.csv.rpt": "",
    "reports/timing/hold.rpt": "hold timing report\n",
    "reports/timing/reg2reg.rpt": "reg2reg timing report\n",
}


# An exit-0 loader line is read from the last stage only, so sv2v has no exit-0 case.
@pytest.mark.parametrize(
    ("executable", "mode", "returncode"),
    [
        ("sv2v", "logical", 127),
        ("yosys", "logical", 0),
        ("yosys", "logical", 127),
        ("openroad", "physical", 0),
        ("openroad", "physical", 127),
    ],
)
def test_synth_loader_failure_is_infrastructure(
    synth_cli: SynthCli, executable: str, mode: str, returncode: int
) -> None:
    stat = "Printing statistics.\n=== dut ===\n  2 cells\n  Chip area for top module dut: 3.0\n"
    files = {**_yosys_outputs(stat), **(_PHYSICAL_FILES if mode == "physical" else {})}
    _outcome, report = _synthesize(
        synth_cli,
        files if returncode == 0 else None,
        mode=mode,
        at=executable,
        returncode=returncode,
        stderr=_LOADER_LINE.format(exe=executable),
    )
    assert report["status"]["tool_returncode"] == 2
    assert report["status"]["termination"] == "infrastructure_error"
    assert f"{executable} startup failed" in report["status"]["infra_error"]
    assert "libx.so" in report["status"]["infra_error"]
    assert report["status"]["completion"]["timing"] is False
    assert report["status"]["passed"] is False
    if returncode and executable != "openroad":
        assert report["status"]["completion"]["yosys"] is False


_ECHOED_INPUT_ERROR = "    5 | // BOOLEY_INPUT_ERROR: echoed comment\n      | ^\n"


@pytest.mark.parametrize(
    ("mode", "plan", "process", "expected", "infra_has", "infra_lacks"),
    [
        pytest.param(
            "physical",
            None,
            {
                "returncode": 2,
                "stdout": "BOOLEY_INPUT_ERROR: synth Target 'lite' SDC files"
                " [constraints/a.sdc] created no clocks",
            },
            {"tool_returncode": 2, "termination": "infrastructure_error"},
            ["created no clocks"],
            [],
            id="clockless-sdc",
        ),
        # #3673: an RTL comment echoed into an exit-0 log is not an input error.
        pytest.param(
            "logical",
            None,
            {"files": _yosys_outputs(_INLINE_AREA), "stdout": _ECHOED_INPUT_ERROR},
            {"tool_returncode": 0, "passed": True},
            [],
            [],
            id="echoed-input-error",
        ),
        # A failed stage that wrote no log has no diagnostic to show.
        pytest.param(
            "logical",
            {},
            {"returncode": 2},
            {"tool_returncode": 2, "termination": "infrastructure_error"},
            ["no diagnostic available"],
            [],
            id="no-stage-log",
        ),
    ]
    + [
        # #1075: a loader failure of a tool the Yosys stage does not run is not its startup.
        pytest.param(
            "logical",
            {},
            {"returncode": 1, "stderr": _LOADER_LINE.format(exe=executable)},
            {"termination": "infrastructure_error"},
            [],
            ["missing tool:", "startup failed"],
            id=f"unrelated-loader-{executable}",
        )
        for executable in ("vivado", "vvp", "verible-verilog-lint", "openroad")
    ],
)
def test_boundary_output_classifies_the_run(
    synth_cli: SynthCli,
    mode: str,
    plan: dict[str, Any] | None,
    process: dict[str, Any],
    expected: dict[str, Any],
    infra_has: list[str],
    infra_lacks: list[str],
) -> None:
    _outcome, report = _synthesize(synth_cli, mode=mode, plan=plan, **process)
    assert {key: _report_view(_outcome, report)[key] for key in expected} == expected
    assert all(text in report["status"]["infra_error"] for text in infra_has)
    assert not any(text in report["status"]["infra_error"] for text in infra_lacks)


# ===========================================================================
# Results, baselines and reporting (through the public run)
# ===========================================================================

_PHYSICAL_STAT = (
    "Printing statistics.\n=== dut ===\n"
    "  16 36.176 cells\n  8 - NAND2\n  Chip area for top module dut: 36.176\n"
)
_OPENROAD_AREA = "Design area 52480 u^2 50% utilization.\nOPENROAD_INSTANCE_COUNT: 12345\n"
_BUILD_FILES = (
    "stat_soc_top.txt",
    "log_abc_soc_top.txt",
    "synth_soc_top.v",
    "sta_soc_top.v",
    "sta.log",
    "synth.ys",
)
_CORRUPT_RC = "ERROR: frontend rejected converted Verilog\n"


def _physical_files(openroad: str) -> dict[str, str]:
    """The files a finished physical pass leaves, with *openroad* as its OpenROAD log."""
    return {**_yosys_outputs(_PHYSICAL_STAT), "openroad.log": openroad, **_PHYSICAL_FILES}


def _physical(
    synth_cli: SynthCli, openroad: str, **process: Any
) -> tuple[EndpointOutcome, dict[str, Any]]:
    """Run a physical Target whose OpenROAD log is *openroad*."""
    return _synthesize(synth_cli, _physical_files(openroad), mode="physical", **process)


def _sta(
    worst: float,
    *clocks: tuple[str, float, float | None, float | None],
    reg2reg_slack: float | None = None,
    reg2reg_period: float | None = None,
) -> str:
    """An OpenROAD log with the area, the worst slack, per-clock markers and reg2reg results."""
    text = f"{_OPENROAD_AREA}STA_WORST_SLACK_NS: {worst:.6f}\n"
    if reg2reg_slack is not None:
        text += f"STA_REG2REG_SLACK_NS: {reg2reg_slack:.6f}\n"
    if reg2reg_period is not None:
        text += f"STA_REG2REG_CLOCKS: same_clock=1 capture_period_ns={reg2reg_period:.6f}\n"
    return text + "".join(_perclock_marker(*clock) for clock in clocks)


def _path(marker: str, levels: int, start: str, end: str) -> str:
    """A path marker line; each end is its ``Q`` net, ``QN`` net and cell, comma-separated."""
    ends = (
        "{0}_Q={1} {0}_QN={2} {0}_cell={3}".format(role, *names.split(","))
        for role, names in (("start", start), ("end", end))
    )
    return f"{marker}: levels={levels} {' '.join(ends)}\n"


_REG2REG_ENDS = (41, "u_ctrl.state[1],_7_,_489486_", "u_core.acc[95],,_12_")
_TIMING_DIR = ".booley/build/flow-reports/synth/1/artifacts/synth_lite/timing"


def _violated(slack: float = -0.1, *clocks: tuple[str, float, float, None]) -> _Run:
    """A finished physical run whose worst setup slack is *slack*."""
    return _ok(), _physical_files(_sta(slack, *clocks))


def _by_target(synth_cli: SynthCli, outputs: dict[str, _Run]) -> None:
    """Answer each Target's tools from *outputs*; an OpenROAD log makes it physical."""
    synth_cli.silent_sv2v = False
    physical = {name for name, run in outputs.items() if "openroad.log" in _split(run)[1]}
    resolve = synth_cli.resolution.resolve

    def resolve_mode(handle, **kwargs):
        resolved = resolve(handle, **kwargs)
        # The fake stages its SDC under the Project, so a baseline export stays logical.
        in_project = Path(handle.project_root).resolve() == synth_cli.project.resolve()
        if in_project and handle.selector in physical:
            return _with_synth_mode(resolved, "physical")
        return resolved

    synth_cli.resolution.resolve = resolve_mode
    synth_cli.tool_output = lambda _argv: outputs[synth_cli.child.directory.parent.name]


def _git_project(project: Path) -> str:
    """Make *project* a Git repository with one commit and return its short revision."""

    def git(*args: str) -> str:
        identity = [
            "-c",
            "core.autocrlf=false",
            "-c",
            "user.name=Booley",
            "-c",
            "user.email=booley@example.invalid",
        ]
        argv = ["git", *identity, "-c", "commit.gpgsign=false", *args]
        return run_bounded_child(argv, cwd=project, check=True).stdout.strip()

    git("init", "-q")
    (project / ".git" / "info" / "exclude").write_bytes(b"/.booley\n")
    (project / "rtl.v").write_bytes(b"module dut; endmodule\n")
    git("add", "-A")
    git("commit", "-q", "-m", "baseline")
    return git("rev-parse", "--short", "HEAD")


def _baseline_then_candidate(
    synth_cli: SynthCli, baseline: _Run | dict[str, _Run], candidate: _Run | dict[str, _Run]
) -> list[str]:
    """Answer the tools from *baseline* while running in the baseline export, else *candidate*."""
    roles: list[str] = []

    def run(_argv: list[str]) -> SubprocessResult:
        assert synth_cli.flow is not None
        active = Path(synth_cli.flow.args.work_dir)
        is_baseline = active.resolve() != synth_cli.project.resolve()
        roles.append("baseline" if is_baseline else "candidate")
        spec = baseline if is_baseline else candidate
        if isinstance(spec, dict):
            spec = spec[synth_cli.child.directory.parent.name]
        result, files = _split(spec)
        _leave(synth_cli.child.directory, files)
        return result

    synth_cli.tool_output = run
    return roles


_SUMMARY_CASES: dict[str, dict[str, Any]] = {
    "pass": {
        "openroad": _sta(0.12, ("clk", 2.5, 0.12, 0.1), reg2reg_slack=0.12, reg2reg_period=3.916)
        + _path("STA_WORST_PATH", *_REG2REG_ENDS)
        + _path("STA_REG2REG_PATH", *_REG2REG_ENDS),
        "has": [
            "RESULT: PASS",
            "65.8 kGE (52,480 µm²)",
            "12,345 cells",
            "2,380 ps",
            "420.168 MHz",
            "+0.120 ns",
            "hold slack +0.100 ns, reg2reg Fmax 263.435 MHz",
            "lite: worst reg2reg path: u_ctrl.state[1] -> u_core.acc[95], slack +0.120 ns, "
            f"41 levels; full path: {_TIMING_DIR}/reg2reg.rpt\n",
        ],
        "lacks": ["I/O-bound", "worst overall path"],
        "fields": {
            "passed": True,
            "io_bound_critical": False,
            "worst_paths": {
                "reg2reg": {
                    "start": "u_ctrl.state[1]",
                    "end": "u_core.acc[95]",
                    "slack_ns": 0.12,
                    "levels": 41,
                    "report": "reg2reg.rpt",
                }
            },
        },
    },
    # A report_checks that failed leaves no report, so the result names none.
    "path-report-not-written": {
        "files": {
            **_stat_files(6400.0, 100),
            "openroad.log": _sta(0.12, reg2reg_slack=0.12)
            + _path("STA_REG2REG_PATH", *_REG2REG_ENDS),
            **{k: v for k, v in _PHYSICAL_FILES.items() if not k.endswith("/reg2reg.rpt")},
        },
        "mode": "physical",
        "has": ["slack +0.120 ns, 41 levels\n"],
        "lacks": ["reg2reg.rpt"],
        "fields": {
            "worst_paths": {
                "reg2reg": {
                    "start": "u_ctrl.state[1]",
                    "end": "u_core.acc[95]",
                    "slack_ns": 0.12,
                    "levels": 41,
                }
            }
        },
    },
    "multiclock": {
        "openroad": _sta(0.0, ("fast", 1.0, 0.5, 0.1), ("slow", 4.0, 0.0, 0.1)),
        "has": ["65.8 kGE (52,480 µm²)", "4,000 ps", "250.000 MHz [slow]"],
    },
    "setup-violated": {
        "openroad": _sta(-1.25, ("clk", 4.0, -1.25, 0.1)),
        "has": ["RESULT: WARN", "VIOLATED", "-1.250 ns"],
    },
    "hold-violated": {
        "openroad": _sta(0.25, ("clk", 2.0, 0.25, -0.125)),
        "has": ["RESULT: WARN", "hold slack -0.125 ns"],
    },
    "reg2reg-only": {
        "openroad": _sta(-0.5, reg2reg_slack=-0.5),
        "has": ["reg2reg slack -0.500 ns"],
    },
    "logical-estimate": {
        "files": {
            **_yosys_outputs("Chip area for top module '\\t': 6400.25\n"),
            "log_abc_dut.txt": "ABC: netlist : area =10.0 delay =3796.00 lev = 3\n",
        },
        "has": [
            "8.0 kGE (6,400.25 µm²)",
            "logical estimate",
            "estimated Fmax 263.435 MHz",
            "estimated Fmax is probably inaccurate",
            "excludes placement and wire delays",
            "RESULT: PASS",
        ],
        "lacks": ["-- ps", "no timing was reported", " path: "],
        "fields": {"synth_mode": "logical", "area_source": "yosys_mapped"},
    },
    "io-bound": {
        "openroad": _sta(-2.0, ("clk", 4.0, -2.0, 0.1), reg2reg_slack=-0.25)
        + _path("STA_WORST_PATH", 1, ",,late_i", "u_core.acc[2],_9_,_12_")
        + _path("STA_REG2REG_PATH", *_REG2REG_ENDS),
        "has": [
            "u_ctrl.state[1] -> u_core.acc[95], slack -0.250 ns, 41 levels",
            "worst overall path: late_i -> u_core.acc[2], slack -2.000 ns, 1 level; "
            f"full path: {_TIMING_DIR}/overall.rpt\n",
            "-2.000 ns",
            "-0.250 ns",
            "file_type: SDC",
            "set_input_delay",
            "set_output_delay",
            "set_false_path",
        ],
        "lacks": ["period_ps", "[flows.synth.timing]"],
        "fields": {"io_bound_critical": True},
    },
    "io-bound-within-epsilon": {
        "openroad": _sta(-0.2505, ("clk", 4.0, -0.2505, 0.1), reg2reg_slack=-0.25),
        "lacks": ["I/O-bound"],
        "fields": {"io_bound_critical": False},
    },
    "latches-and-loop": {
        "files": _latch_loop_files(52480.0, 2),
        "structure": lambda: (
            _ok(),
            {"structure_dut.txt": _only_structure(_SV2V_STRUCTURE, "icg_wrap/", "u_o.")},
        ),
        "exit_code": EXIT_FAILURE,
        "has": ["FAIL", "CRITICAL", "latch in icg_wrap: en_l", "comb_loop in osc (u_o)"],
    },
    "physical-without-timing": {
        "files": {
            **_stat_files(6400.0, 100),
            "openroad.log": "no timing\n",
            "openroad_dut.v": "module dut; endmodule\n",
            "reports/timing/overall.rpt": "timing report\n",
            "reports/timing/overall.csv.rpt": "",
            "reports/timing/hold.rpt": "hold timing report\n",
        },
        "mode": "physical",
        "exit_code": EXIT_FAILURE,
        "has": ["RESULT: FAIL", "PARTIAL"],
    },
    "tool-error": {
        "stdout": "Yosys failed before stat output\n",
        "stderr": _CORRUPT_RC,
        "returncode": 1,
        "exit_code": EXIT_ERROR,
        "has": ["RESULT: ERROR", _CORRUPT_RC.strip()],
        "fields": {"passed": False},
        "failure_output": _CORRUPT_RC.strip(),
    },
}


@pytest.mark.parametrize("name", list(_SUMMARY_CASES))
def test_run_result_reaches_the_summary(synth_cli: SynthCli, name: str) -> None:
    case = _SUMMARY_CASES[name]
    if "openroad" in case:
        outcome, report = _physical(synth_cli, case["openroad"])
    else:
        outcome, report = _synthesize(
            synth_cli,
            case.get("files"),
            mode=case.get("mode", "logical"),
            stdout=case.get("stdout", ""),
            stderr=case.get("stderr", ""),
            returncode=case.get("returncode", 0),
            structure=case.get("structure"),
        )
    view = _report_view(outcome, report)

    assert outcome.exit_code == case.get("exit_code", EXIT_SUCCESS), outcome.report_text
    for text in case.get("has", []):
        assert text in outcome.report_text
    for text in case.get("lacks", []):
        assert text not in outcome.report_text
    fields = case.get("fields", {})
    assert {key: view.get(key) for key in fields} == fields
    assert report["conditions"].get("io_bound_critical", False) is fields.get(
        "io_bound_critical", False
    )
    assert case.get("failure_output", "") in (view.get("diagnostic_excerpt") or "")


@pytest.mark.parametrize("case", ["pass", "fail", "physical"])
def test_run_publishes_report_log_and_build_dir(synth_cli: SynthCli, case: str) -> None:
    from booley.mcp.flow_result_text import name_files

    files = dict.fromkeys(_BUILD_FILES, "x\n")
    failed = case == "fail"
    if case == "physical":
        outcome, report = _physical(synth_cli, _sta(0.5, ("clk", 4.0, 0.5, 0.1)), stdout="out\n")
    else:
        outcome, report = _synthesize(
            synth_cli,
            files if failed else {**files, **_stat_files(6400.0, 100)},
            returncode=1 if failed else 0,
            stdout="Yosys died before stat output\n" if failed else "",
            stderr=_CORRUPT_RC if failed else "",
        )
    published = report["artifacts"]
    live = synth_cli.project / published["live_dirs"]["build"]
    published_log = synth_cli.project / published["log"]

    assert outcome.exit_code == (EXIT_ERROR if failed else EXIT_SUCCESS)
    identity = report["identity"]
    assert (identity["flow"], identity["target"], report["status"]["passed"]) == (
        "synth",
        "lite",
        not failed,
    )
    # No per-file map: the entry points plus the directories holding everything else.
    assert set(published) == {"report", "log", "live_dirs"} | (
        {"timing"} if case == "physical" else set()
    )
    assert ("timing" in published["live_dirs"]) is (case == "physical")
    assert published["report"] == ".booley/build/flow-reports/synth/1/targets/lite.json"
    assert published["live_dirs"]["build"].endswith("synth/lite/synth")
    assert not published["live_dirs"]["build"].startswith("/")
    if case != "physical":
        assert set(files) <= {path.name for path in live.iterdir()}
    log_text = published_log.read_text(encoding="utf-8")
    assert (_CORRUPT_RC in log_text) is failed
    assert ("Yosys died before stat output" in log_text) is failed
    assert (_YOSYS_AREA in log_text) is (case == "pass")
    assert f"lite: log: {published['log']}" in outcome.report_text
    rows = name_files("", {"flow": "synth", "detail": outcome.detail}, None).splitlines()
    assert f"lite: build folder: {published['live_dirs']['build']}" in rows
    assert (f"lite: timing folder: {published.get('timing')}" in rows) is (case == "physical")
    if case == "pass":
        assert (report["metrics"]["cell_count"], report["metrics"]["area_kge"]) == (
            100,
            pytest.approx(8.02005),
        )

    # The published copy is a snapshot: the live log changing later does not change it.
    live_log = work_root_for(synth_cli.project, "synth", "lite") / "run.log"
    live_log.write_text("rewritten later\n", encoding="utf-8")
    assert published_log.read_text(encoding="utf-8") == log_text
    if case == "physical":
        for name, content in (
            ("overall.rpt", "timing report\n"),
            ("hold.rpt", "hold timing report\n"),
        ):
            live_report = synth_cli.project / published["live_dirs"]["timing"] / name
            live_report.write_text("rewritten later\n", encoding="utf-8")
            copied = synth_cli.project / published["timing"] / name
            assert copied.read_text(encoding="utf-8") == content


def test_numbered_log_publication_failure_is_best_effort(synth_cli: SynthCli) -> None:
    # A full evidence disk cannot be produced on a test host, so the write itself fails.
    with patch(
        "booley.flows.synth.flow.artifacts.publish_bytes",
        side_effect=OSError("evidence disk full"),
    ):
        outcome = synth_cli.run()

    assert outcome.exit_code == EXIT_SUCCESS
    assert "log" not in outcome.detail["lite"]["artifacts"]
    assert work_root_for(synth_cli.project, "synth", "lite").joinpath("run.log").is_file()


def test_timing_snapshot_failure_cleans_partial_evidence(synth_cli: SynthCli) -> None:
    real_publish = artifacts.publish_file
    timing_calls = 0

    def fail_second_timing_file(invocation_dir, components, source, **kwargs):
        nonlocal timing_calls
        if "timing" in components:
            timing_calls += 1
            if timing_calls == 2:
                # A full evidence disk cannot be produced on a test host.
                raise OSError("evidence disk full")
        return real_publish(invocation_dir, components, source, **kwargs)

    with patch(
        "booley.flows.synth.flow.artifacts.publish_file", side_effect=fail_second_timing_file
    ):
        log = _sta(0.5, ("clk", 4.0, 0.5, 0.1), reg2reg_slack=0.5)
        outcome, report = _physical(synth_cli, log + _path("STA_REG2REG_PATH", *_REG2REG_ENDS))

    assert timing_calls == 2
    # Without a published copy the result names the live report.
    live = report["artifacts"]["live_dirs"]["timing"]
    assert f"full path: {live}/reg2reg.rpt\n" in outcome.report_text
    assert "timing" not in report["artifacts"]
    published = synth_cli.project / ".booley/build/flow-reports/synth/1/artifacts/synth_lite"
    assert not (published / "timing").exists()


class TestSingleConfigRun:
    """Concurrency, lease and publication failures of one Target's run."""

    def test_configure_render_error_is_infrastructure_error(self, synth_cli: SynthCli) -> None:
        # The autouse fixture already replaces the configure half, and the render error
        # is raised from it: no public name reaches that step alone.
        with patch.object(
            AsicSynthesizeFlow, "_configure_synth", side_effect=OSError("disk full")
        ):
            outcome = synth_cli.run()

        lite = outcome.detail["lite"]
        assert outcome.exit_code == EXIT_ERROR
        assert (lite["returncode"], lite["termination"]) == (2, "infrastructure_error")
        assert "failed to render synthesis build dir: disk full" in outcome.report_text

    def test_concurrent_dry_run_cannot_delete_live_target_workspace(
        self, synth_cli: SynthCli
    ) -> None:
        started = Event()
        release = Event()
        marker = work_root_for(synth_cli.project, "synth", "lite") / "synth" / "owner.marker"

        def held_eda_run(_argv: list[str]) -> SubprocessResult:
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.write_text("live\n", encoding="utf-8")
            started.set()
            if not release.wait(hang_guard_s()):
                raise TimeoutError("test did not release held synthesis")
            return _PASS_OUTPUT

        synth_cli.tool_output = held_eda_run
        dry_run = AsicSynthesizeFlow()

        with ThreadPoolExecutor(max_workers=1) as pool:
            running = pool.submit(synth_cli.run)
            assert started.wait(hang_guard_s())
            try:
                preview = adapter_call(dry_run).execute_cli(
                    ["--target", "lite", "--work-dir", str(synth_cli.project), "--dry-run"]
                )
                assert marker.read_text(encoding="utf-8") == "live\n"
                assert preview.exit_code == EXIT_SUCCESS
            finally:
                release.set()
            outcome = running.result(timeout=hang_guard_s())

        assert outcome.exit_code == EXIT_SUCCESS

    def test_captured_output_publication_does_not_copy_shared_log(
        self, synth_cli: SynthCli
    ) -> None:
        with patch.object(shutil, "copy2", wraps=shutil.copy2) as copy2:
            outcome = synth_cli.run()

        assert outcome.exit_code == EXIT_SUCCESS
        copy2.assert_not_called()

    def test_workspace_lease_timeout_is_an_infrastructure_error(self, synth_cli: SynthCli) -> None:
        synth_cli.config(f"timeout_ms = {math.ceil(scaled(1)) * 1000}\n")
        build_root = work_root_for(synth_cli.project, "synth", "lite")

        with work_root_lease(build_root, timeout_s=hang_guard_s()):
            outcome = synth_cli.run()

        assert outcome.exit_code == EXIT_ERROR
        error = outcome.detail["lite"]["infra_error"]
        assert "cannot lease" in error
        assert str(build_root) in error

    def test_workspace_lease_release_failure_is_an_infrastructure_error(
        self, synth_cli: SynthCli
    ) -> None:
        # The lease lives in the filesystem lock; an unlock failure cannot be provoked otherwise.
        with patch("booley.flows.edam.release_file_lock", side_effect=OSError("unlock failed")):
            outcome = synth_cli.run()

        assert outcome.exit_code == EXIT_ERROR
        assert "unlock failed" in outcome.detail["lite"]["infra_error"]


_RUN_PASS: _Run = (_ok(), _stat_files(52480.0, 100))


def _run_latch(cmd: list[str]) -> _Run:
    """A run whose structure check finds ``icg_wrap``'s latch (real Yosys 0.71 output)."""
    if tuple(cmd) == STRUCTURE_ARGV:
        return _ok(), {"structure_dut.txt": _only_structure(_SV2V_STRUCTURE, "icg_wrap/")}
    return _ok(), _latch_loop_files(52480.0, 1)


_RUN_CRASH = SubprocessResult(returncode=1, stdout="", stderr="yosys crashed", duration_s=1.0)


@pytest.mark.parametrize("named_state", [True, False], ids=["state-file", "no-state-file"])
@pytest.mark.parametrize(
    ("process", "exit_code", "verdict"),
    [(_RUN_PASS, EXIT_SUCCESS, 0), (_run_latch, EXIT_FAILURE, 0), (_RUN_CRASH, EXIT_ERROR, 2)],
    ids=["pass", "fail", "crash"],
)
def test_synthesis_run_records_no_criterion(
    synth_cli: SynthCli,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process: _Run | Callable[[list[str]], _Run],
    exit_code: int,
    verdict: int,
    named_state: bool,
) -> None:
    """A hand-run Synthesis keeps its exit status and metric verdict, records no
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

    state_path = tmp_path / "state.json"
    monkeypatch.delenv("BOOLEY_STATE_FILE", raising=False)
    if named_state:
        state_path.write_bytes(b'{"opaque": true}\n')
        monkeypatch.setenv("BOOLEY_STATE_FILE", str(state_path))
        before = state_path.read_bytes()
    synth_cli.tool_output = process

    result = synth_cli.run()

    assert result.exit_code == exit_code
    if named_state:
        assert state_path.read_bytes() == before
    else:
        assert list(tmp_path.rglob("state.json")) == []
    assert not (tmp_path / "logs").exists()
    rules = TableRules(
        "t",
        "vlnv:x#t",
        "synth",
        (Bound("area_um2_max", "area_um2", "max", 60000, None, None, None),),
        (),
    )
    values = report_metric_values("synth", result.detail).get("lite")
    outcome = (
        FlowValues(values, values.clocks)
        if isinstance(values, FlowMetricValues)
        else FlowFailed("synthesis returned no values")
    )
    judged = evaluate_table(rules, outcome)
    assert measure_exit_code(item.verdict for item in judged) == verdict


def test_timed_out_synthesis_returns_no_values_and_names_the_timeout_on_every_row(
    synth_cli: SynthCli, monkeypatch: pytest.MonkeyPatch
) -> None:
    from booley.measurement.metrics_file import Bound, TableRules
    from booley.measurement.verdicts import FlowFailed, evaluate_table
    from tests.harness.test_checkout_flow_metrics import RUN_ID, checkout_result

    monkeypatch.setenv("BOOLEY_RUN_ID", RUN_ID)
    outer = synth_cli.project / "out"
    flow = AsicSynthesizeFlow()
    adapter_call(flow).parse_args(["--target", "lite", "--work-dir", str(synth_cli.project)])
    flow.begin_invocation()
    flow.args.report_dir = outer / "flow-reports"
    timed_out = SubprocessResult(
        returncode=-9, timed_out=True, stdout="Yosys running\n", duration_s=1.0
    )
    with patch.object(flow, "_execute", return_value=timed_out):
        outcome = flow._run()
    report = outer / "flow-reports" / "synth" / "1" / "report.json"
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text(
        json.dumps(
            {"run_id": RUN_ID, "detail": outcome.detail, "report_text": outcome.report_text}
        ),
        encoding="utf-8",
    )
    result = checkout_result(outer, "synth", outcome.exit_code)
    assert result.metrics == {}
    assert result.unavailable == {"lite": "synthesis execution timeout"}
    assert result.excerpt is not None
    bounds = tuple(
        Bound(name, metric, "max", 99999, None, None, None)
        for name, metric in (("cells", "cell_count"), ("area", "area_um2"))
    )
    rules = TableRules("t", "vlnv:x#t", "synth", bounds, ())
    verdicts = evaluate_table(rules, FlowFailed(result.excerpt))
    assert [v.verdict.value for v in verdicts] == ["error"] * 2
    assert all(v.detail.startswith("lite: synthesis execution timeout") for v in verdicts)


# ===========================================================================
# Stage files (results come from files under the build dir, stale-gated by dispatch time)
# ===========================================================================

_UNKNOWN_AREA_STAT = (
    "13. Printing statistics.\n"
    "\n=== dut ===\n"
    "\n        1 cells\n"
    "        1   $_DLATCH_P_\n"
    "\n   Area for cell type $_DLATCH_P_ is unknown!\n"
)
_YOSYS_AREA = "Chip area for top module '\\dut': 6400.0\nNumber of cells: 100\n"
_STAT_AREA = "Number of cells: 100\nChip area for top module dut: 6400.0\n"
_STA_CLOCK = (
    "STA_PERCLOCK: name=clk period_ns=4.000000 wns_ns={wns} whs_ns={whs} setup_same_clock=1\n"
)


def _final_structural_failure(returncode: int) -> dict[str, str]:
    """Completed structural evidence, followed by a tool crash when *returncode* is set."""
    yosys_log = _FINAL_LOOP_WARNING + _YOSYS_AREA
    if returncode:
        yosys_log += "ERROR: unknown tool exception after final outputs\n"
    return {
        "yosys.log": yosys_log,
        "stat_dut.txt": "Number of cells: 100\n",
        # The loop survives optimisation, so the pre-mapping check owns it; the
        # final check, run after mapping, sees only the multi-driven net.
        "premap_check_dut.txt": _FINAL_LOOP_WARNING + "Found and reported 1 problems.\n",
        "check_dut.txt": "Warning: multiple conflicting drivers for dut.sig:\n"
        "    port Q[0] of cell $procdff$1 ($dff)\n"
        "Found and reported 1 problems.\n",
        "synth_dut.v": "module dut; endmodule\n",
        "sv2v_converted.v": "module dut; endmodule\n",
    }


def _report_log(synth_cli: SynthCli, report: dict[str, Any]) -> str:
    return (synth_cli.project / report["artifacts"]["log"]).read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("mode", "files", "stale", "returncode", "text_has", "text_lacks", "log_has", "expected"),
    [
        pytest.param(
            "logical",
            _yosys_outputs(_UNKNOWN_AREA_STAT),
            (),
            0,
            ["synthesis log reports an error despite exit 0"],
            [],
            ["Area for cell type $_DLATCH_P_ is unknown!"],
            {
                "exit_code": EXIT_FAILURE,
                "passed": False,
                "tool_returncode": 1,
                "termination": "design_failure",
                "ppa": False,
                "area_um2": None,
                "latches": 1,
                # The structure check found no latch; the unknown area fails the run.
                "unexpected_latches": 0,
                "has_critical": False,
            },
            id="unknown-area",
        ),
        pytest.param(
            "logical",
            {
                **_yosys_outputs(_STAT_AREA),
                "yosys.log": _YOSYS_AREA + "ABC: Warning: The network has multiple outputs.\n",
            },
            (),
            0,
            ["RESULT: WARN", "1 EDA warning"],
            [],
            [],
            {"exit_code": EXIT_SUCCESS, "passed": True, "grade": "warn"},
            id="advisory-warning",
        ),
        # A leftover log predating the dispatch is never a fresh result.
        pytest.param(
            "logical",
            {
                **_yosys_outputs(_STAT_AREA),
                "yosys.log": _YOSYS_AREA.replace("6400.0", "52480.0").replace("100", "12345"),
            },
            ("yosys.log",),
            0,
            ["RESULT: ERROR", "yosys did not produce required output: yosys.log"],
            ["12,345"],
            [],
            {"exit_code": EXIT_ERROR},
            id="stale-log",
        ),
        # yosys and ABC can print ERROR: lines yet exit 0.
        pytest.param(
            "logical",
            {"yosys.log": _YOSYS_AREA + "ERROR: ABC gave up on this netlist\n"},
            (),
            0,
            ["RESULT: ERROR"],
            [],
            ["despite exit 0"],
            {"exit_code": EXIT_ERROR},
            id="error-despite-exit-0",
        ),
        # A clock label without numeric setup/hold evidence cannot complete PPA.
        pytest.param(
            "physical",
            {
                **_yosys_outputs(_STAT_AREA),
                **_PHYSICAL_FILES,
                "yosys.log": _YOSYS_AREA,
                "openroad.log": _STA_CLOCK.format(wns="NA", whs="NA")
                + "Design area 7000 u^2 50% utilization.\n",
            },
            (),
            0,
            ["PARTIAL"],
            [],
            [],
            {"exit_code": EXIT_FAILURE, "timing": False, "ppa": False},
            id="all-na-clock",
        ),
        # The failure tail skips Booley's constraint check block; the log keeps it.
        pytest.param(
            "physical",
            {
                **_yosys_outputs(_STAT_AREA),
                **_PHYSICAL_FILES,
                "yosys.log": _YOSYS_AREA,
                "openroad.log": "last tool line\nSTA_CONSTRAINT_CHECK: begin\n"
                + "STA_CONSTRAINT_CHECK:   data[3]\n" * 12
                + "STA_CONSTRAINT_CHECK: end\n",
            },
            (),
            1,
            ["last tool line"],
            ["STA_CONSTRAINT_CHECK"],
            ["STA_CONSTRAINT_CHECK:   data[3]"],
            {"exit_code": EXIT_ERROR},
            id="failure-after-constraint-check",
        ),
    ],
)
def test_stage_files_decide_the_verdict(
    synth_cli: SynthCli,
    mode: str,
    files: dict[str, str],
    stale: tuple[str, ...],
    returncode: int,
    text_has: list[str],
    text_lacks: list[str],
    log_has: list[str],
    expected: dict[str, Any],
) -> None:
    outcome, report = _synthesize(synth_cli, files, mode=mode, stale=stale, returncode=returncode)
    view = _report_view(outcome, report)
    assert {key: view[key] for key in expected} == expected
    assert all(text in outcome.report_text for text in text_has)
    assert not any(text in outcome.report_text for text in text_lacks)
    run_log = _report_log(synth_cli, report)
    assert all(text in run_log for text in log_has)


def test_inline_tool_output_cannot_stand_in_for_stale_stage_files(synth_cli: SynthCli) -> None:
    outcome, report = _synthesize(
        synth_cli, _stat_files(6400.0, 100), stale=("stat_dut.txt",), stdout=_YOSYS_AREA
    )
    assert outcome.exit_code == EXIT_ERROR
    assert "yosys did not produce required output: stat_dut.txt" in outcome.report_text
    assert report["status"]["completion"]["yosys"] is False


@pytest.mark.parametrize("returncode", [0, 2])
def test_final_check_structural_findings_fail_and_reach_every_report_surface(
    synth_cli: SynthCli, returncode: int
) -> None:
    files = {
        **_final_structural_failure(returncode),
        "structure_dut.txt": _only_structure(_LOOPS_STRUCTURE, "u_g."),
    }
    outcome, report = _synthesize(synth_cli, files, returncode=returncode)

    assert outcome.exit_code == (EXIT_ERROR if returncode else EXIT_FAILURE)
    # The structure check judges the loop and the multi-driven net fails a completed
    # run. A crash leaves the check unrun and the counts inconclusive.
    assert ("CRITICAL -- comb_loop in" in outcome.report_text) is not bool(returncode)
    assert (
        "INCONCLUSIVE" if returncode else "1 unwaived structural finding"
    ) in outcome.report_text
    target = outcome.detail["lite"]
    assert target["total_warnings"] == 2
    assert target["warning_summary"]["by_disposition"] == {"informational": 2}
    assert target["comb_loops"] == 1
    assert target["multi_driven"] == 1
    assert report["status"]["termination"] == (
        "infrastructure_error" if returncode else "design_failure"
    )
    assert report["status"]["tool_returncode"] == (2 if returncode else 1)
    if returncode:
        assert "unknown tool exception" in report["status"]["infra_error"]
        assert "RESULT: ERROR" in outcome.report_text
    assert report["conditions"]["warning_summary"]["total_warnings"] == 2


def _constraint_check_block(scenario: str) -> str:
    """The block run_openroad.tcl prints: every captured check_setup line
    carries the prefix so OpenSTA's "Warning:" text is not an EDA warning."""
    if scenario == "unchecked":
        return ""
    check_lines: list[str] = []
    if scenario == "clock_only":
        inputs = [f"in{i}" for i in range(10)] + ["data[3]", "end"]
        endpoints = [f"out{i}" for i in range(13)] + ["r1/D"]
        check_lines = [
            "Warning: There are 12 input ports missing set_input_delay.",
            *(f"  {name}" for name in inputs),
            "Warning: There is 1 output port missing set_output_delay.",
            "  y",
            "Warning: There are 14 unconstrained endpoints.",
            *(f"  {name}" for name in endpoints),
        ]
    return "".join(f"STA_CONSTRAINT_CHECK: {line}\n" for line in ["begin", *check_lines, "end"])


def _assert_constraint_outcome(
    synth_cli: SynthCli, outcome: EndpointOutcome, report: dict[str, Any], scenario: str
) -> None:
    if scenario == "unchecked":
        # No block means no check ran (logical mode, or OpenROAD died first):
        # no key and no NOTE, not zero counts.
        assert "unconstrained" not in report["conditions"]
        assert "unconstrained" not in outcome.detail["lite"]
        assert "constrained paths" not in outcome.report_text
        return
    detail = report["conditions"]["unconstrained"]
    assert outcome.detail["lite"]["unconstrained"] == detail
    if scenario == "constrained":
        assert "timing covers only constrained paths" not in outcome.report_text
        assert detail == {
            key: {"count": 0, "sample": []}
            for key in ("endpoints", "inputs_without_delay", "outputs_without_delay")
        }
        return
    note = next(line for line in outcome.report_text.splitlines() if "constrained paths" in line)
    assert "NOTE" in note
    assert note.endswith(
        "14 unconstrained endpoints; 12 inputs without set_input_delay; "
        f"1 output without set_output_delay; full lists: {report['artifacts']['log']}"
    )
    assert detail["inputs_without_delay"] == {"count": 12, "sample": [f"in{i}" for i in range(10)]}
    assert detail["endpoints"]["count"] == 14
    assert len(detail["endpoints"]["sample"]) == 10
    assert detail["outputs_without_delay"] == {"count": 1, "sample": ["y"]}
    # The bounded sample drops names the run log keeps.
    run_log = _report_log(synth_cli, report)
    assert "data[3]" in run_log
    assert "r1/D" in run_log


@pytest.mark.parametrize("scenario", ["clock_only", "constrained", "unchecked"])
def test_openroad_log_decides_timing_and_constraint_note(
    synth_cli: SynthCli, scenario: str
) -> None:
    """Timing is read from the STA log file, and the constraint check block
    becomes a NOTE that never moves the verdict."""
    files = {
        **_yosys_outputs(_STAT_AREA),
        "yosys.log": _YOSYS_AREA,
        **_PHYSICAL_FILES,
        "openroad.log": "STA_WORST_SLACK_NS: 2.000000\n"
        + _STA_CLOCK.format(wns="2.000000", whs="0.1")
        + "Design area 7000 u^2 50% utilization.\n"
        + _constraint_check_block(scenario),
    }
    outcome, report = _synthesize(synth_cli, files, mode="physical")

    assert outcome.exit_code == EXIT_SUCCESS
    # period 4 ns, wns 2 ns -> crit path 2000 ps -> Fmax 500 MHz, derived
    # from the log file (not from process stdout).
    assert "8.8 kGE (7,000 µm²)" in outcome.report_text
    assert "2,000 ps" in outcome.report_text
    assert "500.000 MHz" in outcome.report_text
    assert "+2.000 ns" in outcome.report_text
    # The check never changes the verdict or exit code (the raw OpenSTA
    # "Warning:" form would have turned this PASS into WARN).
    assert "RESULT: PASS" in outcome.report_text
    _assert_constraint_outcome(synth_cli, outcome, report, scenario)


# ===========================================================================
# Baseline comparison flow
# ===========================================================================


@contextmanager
def _fake_baseline_worktree(project_root: Path, ref: str):
    """Stand-in for ``baseline_worktree``: yields a real dir under the project
    (so path derivations work) without touching git. Records nothing itself;
    tests that need enter/exit tracking define their own."""
    wt = Path(project_root) / ".booley" / f".baseline-wt-fake-{ref}"
    wt.mkdir(parents=True, exist_ok=True)
    yield wt


def _assert_baseline_failure_blocks(outcome: EndpointOutcome) -> None:
    """What the run stores for its report page, result card and Job notice."""
    blocks = outcome.report_blocks
    assert blocks is not None
    assert blocks["headline"] == "Synthesis: 3 Targets · 1/3 Targets passed"
    tables = {section["title"]: section["blocks"][0] for section in blocks["sections"]}
    assert list(tables) == ["ASIC Synthesis Targets", "Failure and Warning Reasons", "Timing"]
    targets = tables["ASIC Synthesis Targets"]
    assert [row[0] for row in targets["rows"]] == ["broken", "slow", "ok"]
    assert targets["tones"] == ["fail", "fail", "met"]
    assert targets["rows"][0][2] == ("1 latches (0 unwaived) · 1 combinational loops (0 unwaived)")
    reasons = tables["Failure and Warning Reasons"]["rows"]
    assert [
        "broken",
        "baseline required metric 'area_kge' is unavailable",
        "comparison error",
    ] in reasons
    assert ["slow", "setup slack -0.100 ns", "warning"] in reasons
    card = present_report({"report_blocks": blocks, "exit_code": EXIT_ERROR})
    assert card.headline == "Synthesis: 3 Targets · 1/3 Targets passed"
    failing = {row.label for row in card.result_rows if row.semantic == "fail"}
    assert {"broken", "slow"} <= failing


class TestBaselineFlow:
    """Baseline comparison synthesizes the ``--baseline`` ref in a throwaway commit
    export — never the caller's tree — so it works in both Ticket and
    a Developer Agent session (see also test_interactive_smoke)."""

    def test_baseline_dual_run(
        self,
        synth_cli: SynthCli,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ):
        monkeypatch.delenv("BOOLEY_DIR")
        sha = _git_project(synth_cli.project)
        synth_cli.config('synth_mode = "physical"\n')
        synth_cli.resolution.resolve = _resolving(
            lambda root: _with_synth_mode(_fake_synth_resolved(root), "physical")
        )
        advisory = "ABC: Warning: The network has multiple outputs.\n"

        def sta(wns: float, area: float) -> dict[str, str]:
            # period 4 ns: wns 2.0 -> 2,000 ps critical path, wns 1.5 -> 2,500 ps.
            return {
                "openroad.log": f"STA_WORST_SLACK_NS: {wns:.6f}\n"
                + _STA_CLOCK.format(wns=f"{wns:.6f}", whs="0.1")
                + f"Design area {area} u^2 50% utilization.\n",
                **_PHYSICAL_FILES,
            }

        roles = _baseline_then_candidate(
            synth_cli,
            baseline={
                "lite": (_ok(), {**_stat_files(51200.0, 100, advisory), **sta(2.0, 7000.0)}),
                "full": (_ok(), {**_stat_files(6400.0, 100), **sta(2.0, 7000.0)}),
            },
            candidate={
                "lite": (_ok(), {**_stat_files(52480.0, 110), **sta(1.5, 7175.0)}),
                "full": (_ok(), {**_stat_files(6300.0, 100), **sta(2.0, 6890.0)}),
            },
        )

        outcome = synth_cli.run(
            "--baseline", "HEAD", "--report-dir", "reports", target="lite,full", human=True
        )

        assert outcome.exit_code == EXIT_SUCCESS
        text = outcome.report_text
        assert f"baseline: {sha}" in text
        assert "RESULT: PASS" in text
        _, rows = TestSummaryTable._table(text)
        # Area delta, then critical-path delta, per row.
        assert [re.findall(r"[+-]\d+\.\d%", row) for row in rows] == [
            ["+2.5%", "+25.0%"],
            ["-1.6%", "+0.0%"],
        ]
        assert "9.0 kGE (7,175 µm²)" in rows[0] and "400.000 MHz" in rows[0]
        assert "8.6 kGE (6,890 µm²)" in rows[1] and "500.000 MHz" in rows[1]
        err = capsys.readouterr().err
        assert "(delta +2.5%)" in err
        assert "9.0 kGE (7,175 µm²)" in err and "8.6 kGE (6,890 µm²)" in err
        assert [(unit.role, unit.selector) for unit in synth_cli.run_plan.work_units] == [
            ("baseline", "lite"),
            ("baseline", "full"),
            ("candidate", "lite"),
            ("candidate", "full"),
        ]
        # The baseline ran in the throwaway export first and left no worktree behind.
        assert [role for role, _ in itertools.groupby(roles)] == ["baseline", "candidate"]
        assert not list((synth_cli.project / ".booley").glob(".baseline-wt-*"))
        assert synth_cli.flow is not None
        assert Path(synth_cli.flow.args.work_dir) == synth_cli.project

        report = _implementation(synth_cli.project / "reports/synth_lite.json")
        assert report["comparison"]["resolved_ref"].startswith(sha)
        assert outcome.detail["baseline_ref"] == sha
        # Each Target's own metrics, not the first Target's, ride in the run detail.
        assert [outcome.detail[name]["cell_count"] for name in ("lite", "full")] == [110, 100]
        assert report["comparison"]["deltas"]["area_kge"]["delta_pct"] == pytest.approx(
            2.5, rel=0.1
        )
        assert report["metrics"]["cell_count"] == 110
        comparison = report["comparison"]
        assert comparison["baseline"]["metrics"]["cell_count"] == 100
        assert comparison["deltas"]["cell_count"]["delta_pct"] == pytest.approx(10.0)
        assert comparison["baseline"]["conditions"]["warning_summary"]["total_warnings"] == 1
        assert outcome.detail["lite"]["baseline_metrics"]["total_warnings"] == 1

    def test_worktree_setup_failure_rejected(self, synth_cli: SynthCli):
        """An export that cannot be created (bad ref) is surfaced as an error
        rather than crashing the run."""
        _git_project(synth_cli.project)

        outcome = synth_cli.run("--baseline", "no-such-ref")

        assert outcome.exit_code == EXIT_ERROR
        assert "synth planning failed" in outcome.report_text
        assert "no-such-ref" in outcome.report_text
        assert synth_cli.commands == []

    def test_baseline_resolution_failure_is_published_with_canonical_error(
        self, synth_cli: SynthCli
    ):
        _git_project(synth_cli.project)
        message = "FuseSoC could not resolve submodule source vendor/ip/top.sv"
        resolve = synth_cli.resolution.resolve
        baseline_calls: dict[str, int] = {}

        def failing_baseline_execution(handle, **kwargs):
            # Planning resolves the baseline once; the failure comes on its execution.
            if (
                Path(handle.project_root).resolve() != synth_cli.project.resolve()
                and handle.selector != "ok"
            ):
                baseline_calls[handle.selector] = baseline_calls.get(handle.selector, 0) + 1
                if baseline_calls[handle.selector] > 1:
                    raise TargetResolutionError(message)
            return resolve(handle, **kwargs)

        synth_cli.resolution.resolve = failing_baseline_execution
        _by_target(
            synth_cli,
            {
                "broken": (_ok(), _latch_loop_files(6400.0, 1)),
                "ok": _PASS_OUTPUT,
                "slow": _violated(),
            },
        )

        outcome = synth_cli.run(
            "--baseline", "HEAD", "--report-dir", "reports", target="broken,ok,slow"
        )

        text = outcome.report_text
        assert outcome.exit_code == EXIT_ERROR
        assert synth_cli.commands, "planning passed: the candidate ran"
        assert "baseline broken: ERROR" in text
        assert message in text
        assert TestSummaryTable._status_by_target(text) == {
            "broken": "ERROR (baseline)",
            "ok": "PASS",
            "slow": "ERROR (baseline)",
        }
        assert TestSummaryTable._result_line(text).startswith("RESULT: ERROR")
        assert outcome.detail["broken"]["baseline_metrics"]["infra_error"] == message
        _assert_baseline_failure_blocks(outcome)
        reports = synth_cli.project / "reports"
        report = _implementation(reports / "synth_broken.json")
        assert report["status"]["grade"] == "error"
        progress = json.loads(next(reports.glob("synth/*/progress.json")).read_text("utf-8"))
        assert progress["complete"] is True

    def test_baseline_without_a_full_revision_names_the_short_one(self, synth_cli: SynthCli):
        sha = _git_project(synth_cli.project)

        # Git always resolves a ref the baseline checkout was made from, so the lookup
        # failing is simulated.
        with patch("booley.flows.implementation_flow.git_full_sha", return_value=None):
            outcome = synth_cli.run("--baseline", "HEAD", "--report-dir", "reports")

        assert outcome.exit_code == EXIT_SUCCESS
        report = _implementation(synth_cli.project / "reports/synth_lite.json")
        assert report["comparison"]["resolved_ref"] == sha

    def test_worktree_cleaned_up_and_workdir_restored_on_crash(self, synth_cli: SynthCli):
        """Even if baseline synth crashes, the export is removed and ``work_dir`` is
        restored to the real project tree."""
        _git_project(synth_cli.project)
        captured: list[Path] = []

        def crash(_argv: list[str]) -> SubprocessResult:
            assert synth_cli.flow is not None
            active = Path(synth_cli.flow.args.work_dir)
            assert active.resolve() != synth_cli.project.resolve()
            assert active.exists()
            captured.append(active)
            raise RuntimeError("synthesis exploded")

        synth_cli.tool_output = crash

        outcome = synth_cli.run("--baseline", "HEAD")

        assert outcome.exit_code == EXIT_ERROR
        assert "synthesis exploded" in outcome.report_text
        assert captured and not captured[0].exists()
        listing = run_bounded_child(
            ["git", "worktree", "list", "--porcelain"], cwd=synth_cli.project, check=True
        ).stdout
        assert listing.count("worktree ") == 1
        assert synth_cli.flow is not None
        assert Path(synth_cli.flow.args.work_dir) == synth_cli.project


# ===========================================================================
# Build command
# ===========================================================================


# ===========================================================================
# Flow-config trust boundary (plan P2 2026-07-05)
# ===========================================================================


# ===========================================================================
# Typed-parameter mapping (vlogdefine/vlogparam)
# ===========================================================================


# ===========================================================================
# Synth-target sanity warnings (testbench top / SIMULATION define)
# ===========================================================================


# ===========================================================================
# Truncation-resilient output (demoted logger noise)
# ===========================================================================


def test_failure_logger_is_single_line_with_log_pointer(
    synth_cli: SynthCli, caplog: pytest.LogCaptureFixture
):
    """The no-metrics failure logs ONE single-line ERROR pointing at the persisted log:
    the multi-line excerpt already lives in the report text."""
    synth_cli.tool_output = SubprocessResult(
        returncode=1, stdout="Yosys died\n", stderr=_CORRUPT_RC
    )

    with caplog.at_level(logging.ERROR, logger="booley.flows.synth.flow"):
        synth_cli.run()

    errors = [
        r.getMessage()
        for r in caplog.records
        if r.levelno == logging.ERROR and r.name == "booley.flows.synth.flow"
    ]
    assert len(errors) == 1
    assert "\n" not in errors[0]  # single line, no excerpt dump
    assert "run.log" in errors[0]  # pointer to the durable copy
    assert "rc=1" in errors[0]


@pytest.mark.parametrize("case", ["published", "absent", "publish-fails"])
def test_baseline_timing_reports_are_published_beside_candidate(
    synth_cli: SynthCli, case: str, caplog: pytest.LogCaptureFixture
) -> None:
    """The baseline commit export is deleted on exit, so a published copy has to outlive it."""
    _git_project(synth_cli.project)
    # The baseline checkout holds no Booley config, so the physical recipe comes from here.
    synth_cli.resolution.resolve = _resolving(
        # "absent": the baseline revision's Target runs no OpenROAD, so it times nothing.
        lambda root: _with_synth_mode(
            _fake_synth_resolved(root),
            "logical" if case == "absent" and root != synth_cli.project else "physical",
        )
    )
    timing = _sta(0.5, ("clk", 4.0, 0.5, 0.1))
    baseline = {
        **_physical_files(timing),
        "reports/timing/overall.rpt": "baseline timing",
        "reports/timing/hold.rpt": "baseline hold",
    }
    if case == "absent":
        baseline = {k: v for k, v in baseline.items() if not k.startswith("reports/")}
    candidate = {
        **_physical_files(timing),
        "reports/timing/overall.rpt": "candidate timing",
        "reports/timing/hold.rpt": "candidate hold",
    }
    _baseline_then_candidate(synth_cli, (_ok(), baseline), (_ok(), candidate))
    real_publish = artifacts.publish_file

    def failing_publish(invocation_dir, components, source, **kwargs):
        if "baseline_timing" in components:
            # A full evidence disk cannot be produced on a test host.
            raise OSError("disk full")
        return real_publish(invocation_dir, components, source, **kwargs)

    with (
        caplog.at_level("WARNING", logger="booley.flows.synth.flow"),
        patch.object(
            artifacts, "publish_file", failing_publish if case == "publish-fails" else real_publish
        ),
    ):
        outcome = synth_cli.run("--baseline", "HEAD", "--report-dir", "reports")

    project = synth_cli.project
    report = _implementation(project / "reports/synth_lite.json")
    published = project / "reports/synth/1/artifacts/synth_lite"
    pointer = report["artifacts"].get("baseline_timing")
    assert outcome.exit_code == EXIT_SUCCESS
    assert report["status"]["grade"] == "pass"
    assert report["artifacts"]["timing"] == "reports/synth/1/artifacts/synth_lite/timing"
    assert (published / "timing" / "overall.rpt").read_text("utf-8") == "candidate timing"
    assert (published / "timing" / "hold.rpt").read_text("utf-8") == "candidate hold"
    if case == "published":
        assert pointer == "reports/synth/1/artifacts/synth_lite/baseline_timing"
        assert (published / "baseline_timing" / "overall.rpt").read_text(encoding="utf-8") == (
            "baseline timing"
        )
        assert (published / "baseline_timing" / "hold.rpt").read_text(encoding="utf-8") == (
            "baseline hold"
        )
        assert "baseline_timing_unavailable" not in report["artifacts"]
        return
    assert pointer is None
    assert not (published / "baseline_timing").exists()
    assert (
        report["artifacts"]["baseline_timing_unavailable"]
        == {
            "absent": "baseline run produced no timing reports",
            "publish-fails": "baseline timing reports could not be published",
        }[case]
    )
    assert any("baseline synth timing" in r.getMessage() for r in caplog.records) is (
        case == "publish-fails"
    )


_TIMING_POLICY_CASES = {
    "default": ("", -2.633, EXIT_SUCCESS, "warn", {"lite": "WARN (timing)", "ok": "PASS"}),
    "on": (
        "fail_on_timing_violation = true\n",
        -2.633,
        EXIT_FAILURE,
        "fail",
        {"lite": "FAIL (timing)", "ok": "PASS"},
    ),
    "clean": (
        "fail_on_timing_violation = true\n",
        0.4,
        EXIT_SUCCESS,
        "pass",
        {"lite": "PASS", "ok": "PASS"},
    ),
}


@pytest.mark.parametrize("case", [*_TIMING_POLICY_CASES, "wrong-type"])
def test_fail_on_timing_violation_policy(synth_cli: SynthCli, case: str) -> None:
    """[flows.synth].fail_on_timing_violation: a -2.633 ns design printed
    ``RESULT: WARN -- timing VIOLATED`` and exited 0, so an rc-only consumer read it
    as success. The default stays 0, but a project with real constraints can make
    negative slack a design FAIL."""
    if case == "wrong-type":
        # A `"yes"` string must not quietly leave the gate disarmed.
        synth_cli.config('fail_on_timing_violation = "yes"\n')
        outcome = synth_cli.run()
        assert outcome.exit_code == EXIT_ERROR
        assert "fail_on_timing_violation" in outcome.report_text
        return
    toml, slack, exit_code, grade, statuses = _TIMING_POLICY_CASES[case]
    synth_cli.config(toml)
    lite = _violated(slack, ("clk", 4.0, slack, None))
    _by_target(synth_cli, {"lite": lite, "ok": _PASS_OUTPUT})

    outcome = synth_cli.run(target="lite,ok")

    text = outcome.report_text
    assert outcome.exit_code == exit_code
    assert TestSummaryTable._status_by_target(text) == statuses
    report = synth_cli.report()
    assert report["status"]["grade"] == grade
    assert report["status"]["passed"] is (grade != "fail")
    if case == "default":
        assert "RESULT: WARN -- timing VIOLATED" in text
    if case == "on":
        # The verdict names the policy so nobody hunts for a structural failure that
        # does not exist.
        assert "RESULT: FAIL" in text
        assert "fail_on_timing_violation = true" in text
        assert "-2.633" in text
    if case == "clean":
        assert "RESULT: PASS" in text


_ADVISORY = "Warning: something advisory\n"
_SLANG = (Path(__file__).parent / "fixtures/slang_warning_yosys_0_70.txt").read_text("utf-8")
_ACTIONABLE_REASON = "1 actionable EDA warning occurrence(s) across 1 unique diagnostic(s)"


@pytest.mark.parametrize(
    ("case", "yosys_logs", "openroad_log"),
    [
        pytest.param(
            "benign",
            [""],
            "[WARNING STA-0503] find_timing_paths -group_count is deprecated. "
            "Use -group_path_count instead.\n",
            id="benign",
        ),
        pytest.param("frontend", [_SLANG], "", id="frontend"),
        pytest.param(
            "actionable", [_ADVISORY, _ADVISORY + _SLANG], "", id="actionable-and-frontend"
        ),
    ],
)
def test_eda_warnings_reach_the_verdict(
    synth_cli: SynthCli, case: str, yosys_logs: list[str], openroad_log: str
) -> None:
    statuses = []
    for yosys_log in yosys_logs:
        files = _physical_files(_sta(0.5, ("clk", 4.0, 0.5, 0.1)) + openroad_log)
        files["yosys.log"] += yosys_log
        outcome, report = _synthesize(synth_cli, files, mode="physical")
        status = report["status"]
        statuses.append({key: value for key, value in status.items() if key != "elapsed_s"})
        by_disposition = report["conditions"]["warning_summary"]["by_disposition"]
        text = outcome.report_text
        assert outcome.exit_code == EXIT_SUCCESS
        if case == "actionable":
            assert "WARNING --" in text
            assert "1 actionable EDA warning(s)" in text
            assert status["grade"] == "warn"
            assert _ACTIONABLE_REASON in " ".join(status["warning_reasons"])
            continue
        assert "RESULT: PASS" in text
        assert status["grade"] == "pass"
        if case == "benign":
            assert "NOTE -- 1 EDA warning" in text
            assert by_disposition == {"benign": 1}
        else:
            assert "NOTE -- 2 EDA warnings" in text
            assert "actionable EDA warning" not in text
            assert by_disposition == {"informational": 2}
    # A frontend warning next to an actionable one leaves the status unchanged.
    assert all(status == statuses[0] for status in statuses)


class TestIncompleteResourceResults:
    def test_partial_structural_counts_are_not_critical(self):
        metrics = SynthMetrics(
            area_um2=100.0,
            cells=10,
            latches=512,
            termination="timeout",
            structural_checks_complete=False,
            ppa_complete=False,
        )
        assert metrics.has_metrics
        assert not metrics.has_critical
        assert not metrics.passed

    def test_baseline_failure_returns_before_current_matrix(self, tmp_path: Path):
        # This guards the execution-time return in ``ImplementationFlow._run_planned``:
        # it needs the baseline pass to fail after planning succeeded, and a real
        # checkout cannot make the second export creation fail after the first.
        flow = AsicSynthesizeFlow()
        adapter_call(flow).parse_args(
            [
                "--work-dir",
                str(tmp_path),
                "--report-dir",
                str(tmp_path / "reports"),
                "--target",
                "asic",
            ]
        )
        failure = EndpointOutcome(exit_code=EXIT_ERROR, report_text="baseline failed")

        with patch.object(flow, "_run_baseline_configs", return_value=(failure, None)):
            result = flow._run()

        assert result is failure

    @pytest.mark.parametrize("signalled", [False, True])
    def test_completed_target_survives_later_matrix_crash(
        self, synth_cli: SynthCli, signalled: bool
    ):
        report_dir = synth_cli.project / "reports"
        calls = 0
        published: list[dict[str, object]] = []

        def run_one(_argv: list[str]) -> SubprocessResult:
            nonlocal calls
            calls += 1
            if calls <= 2:  # the first Target's synthesis and structure check
                return _PASS_OUTPUT
            if signalled:  # a signal ends the process here, without unwinding
                abort_open_progress()
                published.append(
                    json.loads(next(report_dir.glob("synth/*/progress.json")).read_text())
                )
            raise RuntimeError("simulated outer interruption")

        synth_cli.tool_output = run_one

        outcome = synth_cli.run("--report-dir", str(report_dir), target="asic_a,asic_b")

        assert outcome.exit_code == EXIT_ERROR
        assert "outer interruption" in outcome.report_text
        assert (report_dir / "synth_asic_a.json").is_file()
        invocation_dirs = sorted((report_dir / "synth").iterdir())
        progress = json.loads((invocation_dirs[-1] / "progress.json").read_text())
        assert progress["complete"] is True
        assert progress["phase"] == "aborted"
        assert progress["completed_targets"] == ["asic_a"]
        assert progress["pending_targets"] == ["asic_b"]
        assert (invocation_dirs[-1] / "targets" / "asic_a.json").is_file()
        if signalled:
            (snapshot,) = published
            assert (snapshot["phase"], snapshot["pending_targets"]) == ("aborted", ["asic_b"])


@pytest.mark.parametrize(
    ("metrics", "reason"),
    [
        (SynthMetrics(returncode=1), "rc=1, no metrics"),
        (SynthMetrics(returncode=1, cells=2, area_kge=1.0), "rc=1"),
    ],
)
def test_failure_reason_names_the_return_code(metrics: SynthMetrics, reason: str) -> None:
    assert metrics.failure_reason() == reason


_OOM_KILL = SubprocessResult(returncode=2, oom_kill_delta=1, oom_killed=True)


@pytest.mark.parametrize(
    ("mode", "results", "termination"),
    [
        pytest.param(
            "logical",
            [SubprocessResult(returncode=2, stderr="make: Error 137")],
            "resource_killed",
            id="ambiguous-137",
        ),
        pytest.param("logical", [_OOM_KILL], "oom", id="own-oom"),
        # Confirmed OOM outranks the ambiguous kill text the same run printed.
        pytest.param(
            "logical",
            [dataclasses.replace(_OOM_KILL, stderr="make: Error 137")],
            "oom",
            id="oom-with-kill-text",
        ),
        # The container's OOM counter moved, but this command's own process was not killed.
        pytest.param(
            "logical",
            [SubprocessResult(returncode=1, stdout="Yosys exited\n", oom_kill_delta=1)],
            "infrastructure_error",
            id="other-jobs-oom",
        ),
        pytest.param(
            "physical",
            # Yosys and its structure check pass, then OpenROAD is OOM-killed.
            [SubprocessResult(returncode=0), SubprocessResult(returncode=0), _OOM_KILL],
            "oom",
            id="openroad-oom-after-yosys",
        ),
    ],
)
def test_tool_termination_is_classified(
    synth_cli: SynthCli, mode: str, results: list[SubprocessResult], termination: str
) -> None:
    pending = list(results)
    synth_cli.config(f'synth_mode = "{mode}"\n')
    synth_cli.tool_output = lambda _argv: pending.pop(0)

    synth_cli.run()

    assert synth_cli.report()["status"]["termination"] == termination
    assert not pending


@pytest.mark.parametrize("cell", ["$_DLATCH_P_", "$_DLATCH_PN0_"])
@pytest.mark.parametrize("mode", ["logical", "physical"])
@pytest.mark.parametrize("frontend", ["sv2v", "slang", "verilog"])
def test_public_flow_modern_latch_design_failure(synth_cli: SynthCli, mode, frontend, cell):
    result, report = _run_latch_case(
        synth_cli,
        {
            "mode": mode,
            "frontend": frontend,
            "cell": cell,
            "openroad": f"[ERROR ORD-2013] instance latch LEF master {cell} not found."
            if mode == "physical"
            else "",
            "process": {"returncode": 2 if mode == "physical" else 0},
        },
    )
    assert result.exit_code == EXIT_FAILURE
    assert report["status"]["tool_returncode"] == 1
    assert report["status"]["termination"] == "design_failure"
    assert report["conditions"]["latches"] == 8
    assert report["conditions"]["unexpected_latches"] == 1
    assert report["conditions"]["has_critical"] is True
    assert cell in report["status"]["diagnostic_excerpt"]
    assert "8 latches" in result.report_text
    assert report["status"]["completion"]["yosys"] is True
    if mode == "physical":
        assert report["status"]["completion"]["timing"] is False
        assert report["status"]["completion"]["ppa"] is False


_LATCH_ORD = "[ERROR ORD-2013] instance latch LEF master $_DLATCH_P_ not found."


def _run_latch_case(
    synth_cli: SynthCli, case: dict[str, Any]
) -> tuple[EndpointOutcome, dict[str, Any]]:
    """Run a Target whose Yosys stat holds 8 of ``case["cell"]``; the other keys shape the run.

    A latch cell's design also leaves the structure check its unwaived latch
    (real Yosys 0.71 output for ``icg_wrap``), unless the case gives a structure.
    """
    cell = case.get("cell", "$_DLATCH_P_")
    structure = case.get("structure")
    if structure is None and "DLATCH" in cell:
        structure = (_ok(), {"structure_dut.txt": _only_structure(_SV2V_STRUCTURE, "icg_wrap/")})
    stat = (
        "Printing statistics.\n=== dut ===\n"
        f"  16 36.176 cells\n  8 - {cell}\n  Chip area for top module dut: 36.176\n"
    )
    if case.get("unknown_area"):
        stat += f"Area for cell type {cell} is unknown!\n"
    stat += case.get("yosys_decoy", "")
    files = _yosys_outputs(stat)
    if case.get("openroad"):
        files["openroad.log"] = case["openroad"]
    files.update(case.get("artifacts", {}))
    for flag, name in (
        ("missing_check", "check_dut.txt"),
        ("missing_premap", "premap_check_dut.txt"),
        ("missing_netlist", "synth_dut.v"),
    ):
        if case.get(flag):
            del files[name]
    stale = {
        name
        for flag, name in (
            ("stale", "openroad.log"),
            ("stale_check", "check_dut.txt"),
            ("stale_premap", "premap_check_dut.txt"),
        )
        if case.get(flag)
    }
    return _synthesize(
        synth_cli,
        files,
        mode=case.get("mode", "logical"),
        toml=case.get("extra_toml", ""),
        stale=stale,
        plan={"frontend": case.get("frontend", "sv2v"), **case.get("plan", {})},
        structure=structure,
        **case.get("process", {}),
    )


@pytest.mark.parametrize("waived", [False, True])
def test_captured_mapped_latch_physical_report(synth_cli: SynthCli, waived: bool):
    # Mapping rows and final stat captured from the one-latch physical probe
    # using bundled Yosys 0.70+ (28ba3cb92) and pinned Nangate45 Liberty.
    captured = (Path(__file__).parent / "fixtures/mapped_latch_yosys_0_70.txt").read_text()
    yosys, stat = captured.split("--- stat_latch_probe.txt ---\n")
    result, report = _run_latch_case(
        synth_cli,
        {
            "mode": "physical",
            "extra_toml": _waiver("icg_wrap", "latch") if waived else "",
            "openroad": (
                "STA_WORST_SLACK_NS: 0.000000\n"
                "STA_PERCLOCK: name=clk period_ns=100.000000 wns_ns=0.000000 whs_ns=0.1 setup_same_clock=1\n"
                "Design area 63 u^2 50% utilization.\n"
                "OPENROAD_INSTANCE_COUNT: 23\n"
            ),
            "artifacts": {
                "yosys.log": yosys,
                "stat_dut.txt": stat,
                "openroad_dut.v": "module dut; endmodule\n",
                "reports/timing/overall.rpt": "timing report\n",
                "reports/timing/overall.csv.rpt": "",
                "reports/timing/hold.rpt": "hold timing report\n",
            },
        },
    )
    assert result.exit_code == (EXIT_SUCCESS if waived else EXIT_FAILURE)
    conditions = report["conditions"]
    assert conditions["latches"] == 1
    assert conditions["unexpected_latches"] == (0 if waived else 1)
    assert conditions["has_critical"] is (not waived)
    assert report["status"]["completion"]["yosys"] is True
    assert report["status"]["completion"]["structural_checks"] is True
    assert report["status"]["passed"] is waived
    if waived:
        assert report["status"]["completion"]["timing"] is True
        assert report["status"]["completion"]["ppa"] is True
        assert report["metrics"]["cell_count"] == 23
        assert report["metrics"]["cell_count_source"] == "openroad_post_optimization"


_NO_PATH_OPENROAD_LOG = (
    "[INFO GPL-0028] Bin count (X, Y):           4 ,      4\n"
    "STA_PERCLOCK: name=clk period_ns=10.000000 wns_ns=NA whs_ns=NA setup_same_clock=1\n"
    "Design area 63 u^2 50% utilization.\n"
)


def _no_path_physical_case(*, waived: bool, **extra) -> dict:
    """Physical latch case whose STA found no paths (empty CSV, GPL-0028 in the log)."""
    return {
        "mode": "physical",
        "extra_toml": _waiver("icg_wrap", "latch") if waived else "",
        "openroad": _NO_PATH_OPENROAD_LOG,
        "artifacts": {
            "openroad_dut.v": "module dut; endmodule\n",
            "reports/timing/overall.rpt": "No paths found.\n",
            "reports/timing/overall.csv.rpt": "",
            "reports/timing/hold.rpt": "No paths found.\n",
        },
        **extra,
    }


def test_no_path_latch_failure_reports_no_slack_and_names_design_check(
    synth_cli: SynthCli, caplog
):
    with caplog.at_level(logging.ERROR, logger="booley.flows.synth.flow"):
        result, report = _run_latch_case(synth_cli, _no_path_physical_case(waived=False))
    assert report["status"]["termination"] == "design_failure"
    assert result.detail["lite"]["wns_ns"] is None
    assert report["metrics"]["wns_ns"] is None
    assert report["metrics"]["per_clock"]["clk"]["wns_ns"] is None
    run_log = (synth_cli.project / report["artifacts"]["log"]).read_text()
    assert "STA_WORST_SLACK_NS" not in run_log
    assert "STA_FMAX_MHZ" not in run_log
    assert "+4.000" not in result.report_text
    messages = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    finding = "design check failed: 1 unwaived structural finding: latch in icg_wrap"
    assert any(finding in m for m in messages)
    assert not any("rc=" in m for m in messages)


def test_no_path_completed_run_has_no_timing_evidence(synth_cli: SynthCli):
    """Accepted rule (#2804 Q1): no STA path means no numeric timing evidence."""
    result, report = _run_latch_case(synth_cli, _no_path_physical_case(waived=True))
    assert result.detail["lite"]["wns_ns"] is None
    assert report["status"]["completion"]["timing"] is False
    assert report["status"]["completion"]["ppa"] is False
    assert result.exit_code == EXIT_FAILURE
    assert "+4.000" not in result.report_text


@pytest.mark.parametrize(
    ("process", "expected"),
    [
        ({"returncode": 139}, "rc=139, timed_out=False"),
        ({"returncode": -9, "timed_out": True}, "rc=-9, timed_out=True"),
    ],
)
def test_tool_failure_log_keeps_exit_code_and_timeout_state(
    synth_cli: SynthCli, caplog, process, expected
):
    with caplog.at_level(logging.ERROR, logger="booley.flows.synth.flow"):
        _run_latch_case(
            synth_cli,
            {"mode": "physical", "extra_toml": _waiver("icg_wrap", "latch"), "process": process},
        )
    messages = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert any(expected in m for m in messages)
    assert not any("design check failed" in m for m in messages)


@pytest.mark.parametrize(
    ("diagnostic", "log", "process"),
    [
        ("ERROR: syntax error at rtl.sv:3", "ERROR: syntax error at rtl.sv:3\n", None),
        (
            "sv2v_converted.v:3936: ERROR: syntax error, unexpected '['",
            (Path(__file__).parent / "fixtures/frontend_error_banner_yosys.txt").read_text(),
            {"returncode": 2},
        ),
        (
            "Area for cell type $_DFF_P_ is unknown!",
            "top.sv:8: Warning: unknown character escape sequence '\\q'\n"
            'ERROR: assert property (a != 4\'hf) else $display("\\q");\n'
            "                                                ^\n"
            "Area for cell type $_DFF_P_ is unknown!\n",
            None,
        ),
    ],
    ids=["exit-zero-header", "banner-before-error", "echoed-error-before-unknown-area"],
)
def test_design_failure_reason_is_the_tool_error_line(
    synth_cli: SynthCli, caplog, diagnostic, log, process
):
    """The reason is the tool error line: not the exit-0 header, nor (issue #4897) Yosys's
    banner or an echoed source line."""
    with caplog.at_level(logging.ERROR, logger="booley.flows.synth.flow"):
        result, report = _run_latch_case(
            synth_cli,
            {
                "cell": "$_DFF_P_",
                "artifacts": {"yosys.log": log},
                **({"process": process} if process else {}),
            },
        )
    assert report["status"]["termination"] == "design_failure"
    messages = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert any(f"design check failed: {diagnostic}" in m for m in messages), messages
    assert not any("despite exit 0" in m for m in messages), messages
    # The status cell and RESULT line show the same reason, not the header.
    assert f"FAIL ({diagnostic})" in result.report_text
    assert f"RESULT: FAIL (lite: {diagnostic})" in result.report_text
    assert report["status"]["failure_reasons"] == [diagnostic]


@pytest.mark.parametrize(
    "openroad",
    [
        "[ERROR ORD-2013] instance gate LEF master NAND2_X1 not found.",
        "[ERROR STA-9999] failed unrelated timing command.",
    ],
)
def test_unrelated_openroad_failure_preserves_tool_status_and_latch_evidence(
    synth_cli: SynthCli, openroad
):
    result, report = _run_latch_case(
        synth_cli, {"mode": "physical", "openroad": openroad, "process": {"returncode": 2}}
    )
    assert result.exit_code == EXIT_ERROR
    assert report["status"]["tool_returncode"] == 2
    assert report["status"]["termination"] == "infrastructure_error"
    assert report["conditions"]["unexpected_latches"] == 1
    assert openroad in report["status"]["infra_error"]
    assert "8 latches (types: $_DLATCH_P_=8)" in report["status"]["diagnostic_excerpt"]


def test_nonlatch_generic_master_failure_does_not_manufacture_latch_evidence(synth_cli: SynthCli):
    diagnostic = "[ERROR ORD-2013] instance flop LEF master $_DFF_P_ not found."
    result, report = _run_latch_case(
        synth_cli,
        {
            "mode": "physical",
            "cell": "$_DFF_P_",
            "openroad": diagnostic,
            "process": {"returncode": 2},
        },
    )
    assert result.exit_code == EXIT_FAILURE
    assert report["status"]["termination"] == "design_failure"
    assert report["conditions"]["latches"] == 0
    assert report["conditions"]["has_critical"] is False
    assert "unmapped generic cell" in result.report_text
    assert "latches" not in report["status"]["diagnostic_excerpt"]
    assert report["status"]["failure_reasons"] == ["unmapped generic cell"]


@pytest.mark.parametrize("stale", [False, True])
def test_incidental_or_stale_ord_cannot_reclassify_unrelated_error(synth_cli: SynthCli, stale):
    result, report = _run_latch_case(
        synth_cli,
        {
            "mode": "physical",
            "openroad": _LATCH_ORD if stale else "[ERROR STA-9999] unrelated.",
            "stale": stale,
            "yosys_decoy": _LATCH_ORD + "\n",
            "process": {"returncode": 2, "stdout": _LATCH_ORD},
        },
    )
    assert result.exit_code == EXIT_ERROR
    assert report["status"]["tool_returncode"] == 2
    assert report["status"]["termination"] == "infrastructure_error"


@pytest.mark.parametrize(
    ("case", "termination", "reasons"),
    [
        ({"process": {"returncode": 2, "timed_out": True}}, "timeout", ["timeout"]),
        ({"process": {"returncode": 2, "oom_kill_delta": 1, "oom_killed": True}}, "oom", ["OOM"]),
        ({"process": {"returncode": 137}}, "resource_killed", ["resource-killed"]),
        (
            {
                "process": {
                    "returncode": 2,
                    "stderr": "openroad: error while loading shared libraries: libx.so: missing",
                }
            },
            "infrastructure_error",
            [],
        ),
        (
            {"mode": "logical", "missing_netlist": True, "process": {"returncode": 0}},
            "infrastructure_error",
            [],
        ),
    ],
)
def test_latch_and_fresh_ord_do_not_override_stronger_execution_failure(
    synth_cli: SynthCli, case, termination, reasons
):
    result, report = _run_latch_case(
        synth_cli, {"mode": "physical", "openroad": _LATCH_ORD, **case}
    )
    assert report["status"]["termination"] == termination
    assert report["status"]["failure_reasons"] == reasons
    assert report["conditions"]["unexpected_latches"] == 1
    assert result.exit_code == EXIT_ERROR
    assert report["status"]["tool_returncode"] == 2
    assert report["status"]["infra_error"]
    assert report["status"]["grade"] == "error"
    assert "RESULT: ERROR —" in result.report_text
    assert report["status"]["completion"]["ppa"] is False
    assert report["status"]["completion"]["timing"] is False


def _fake_latch_eda_bin(tmp_path):
    fake_bin = tmp_path / "fake-eda"
    fake_bin.mkdir()
    scripts = {
        "sv2v": '#!/bin/sh\necho "module dut; endmodule" > sv2v_converted.v\n',
        "yosys": "#!/bin/sh\ncat > stat_dut.txt <<'STAT'\n13. Printing statistics.\n=== dut ===\n  16 36.176 cells\n  8 - $_DLATCH_P_\n  Area for cell type $_DLATCH_P_ is unknown!\nSTAT\ncat stat_dut.txt\necho 'Found and reported 0 problems.' > premap_check_dut.txt\necho 'Found and reported 0 problems.' > check_dut.txt\necho 'module dut; endmodule' > synth_dut.v\n",
        "openroad": "#!/bin/sh\necho '[ERROR ORD-2013] instance latch LEF master $_DLATCH_P_ not found.'\nexit 1\n",
    }
    for name, script in scripts.items():
        executable = fake_bin / name
        # Longer than the coarse file clock's step, so no output looks older than its run.
        executable.write_text(script.replace("\n", "\n/bin/sleep 0.05\n", 1))
        executable.chmod(0o755)
    return fake_bin


def _run_generated_latch_case(
    synth_cli: SynthCli, frontend: str, mode: str
) -> tuple[EndpointOutcome, dict[str, Any]]:
    tmp_path = synth_cli.project
    liberty = tmp_path / "cells.lib"
    liberty.write_text("library(cells) {}")
    sdc = tmp_path / "timing.sdc"
    sdc.write_text("create_clock -name clk -period 4 [get_ports clk]\n")
    source = tmp_path / "dut.sv"
    source.write_text("module dut(input clk); endmodule\n")
    fake_bin = _fake_latch_eda_bin(tmp_path)

    def configure(_flow, target, _planned):
        stub = _stub_plan(tmp_path, target, mode=mode)
        spec = dataclasses.replace(
            stub.spec,
            sources=(source,),
            liberty=liberty,
            frontend=frontend,
            timing=StaTimingConfig(mode=mode, sdc=(sdc,)),
        )
        return syn_make.configure_synthesis(spec, stub.build_dir)

    def run_tool(cmd: list[str]) -> _Run:
        if tuple(cmd) == STRUCTURE_ARGV:  # real Yosys 0.71 output for a latch
            return _ok(), {"structure_dut.txt": _only_structure(_SV2V_STRUCTURE, "icg_wrap/")}
        process = run_bounded_child(
            cmd,
            cwd=synth_cli.child.directory,
            env={**os.environ, "PATH": str(fake_bin) + os.pathsep + os.environ["PATH"]},
            timeout=SUBPROCESS_TIMEOUT_S,
        )
        synth_cli.child.log.write_text(process.stdout + process.stderr, encoding="utf-8")
        return SubprocessResult(returncode=process.returncode)

    synth_cli.config(f'synth_mode = "{mode}"\n')
    synth_cli.tool_output = run_tool
    synth_cli.silent_sv2v = False
    # The real configure half needs sources and a Liberty file the stub Target does not stage.
    synth_cli.configure.configure = configure
    outcome = synth_cli.run()
    return outcome, synth_cli.report()


@pytest.mark.skipif(os.name == "nt", reason="the stage fakes are POSIX shell scripts")
@pytest.mark.parametrize("frontend", ["sv2v", "slang", "verilog"])
@pytest.mark.parametrize("mode", ["logical", "physical"])
def test_public_generated_latch_failure(synth_cli: SynthCli, frontend, mode, monkeypatch):
    # A runner's file clock can lag its dispatch clock; the fakes' outputs must still be fresh.
    lagging = SimpleNamespace(time=lambda: time.time() + 0.02, monotonic=time.monotonic)
    monkeypatch.setattr(flow_base, "time", lagging)
    result, report = _run_generated_latch_case(synth_cli, frontend, mode)
    assert result.exit_code == EXIT_FAILURE
    assert report["status"]["tool_returncode"] == 1
    assert report["status"]["termination"] == "design_failure"
    assert report["status"]["grade"] == "fail"
    assert report["conditions"]["latches"] == 8
    assert report["conditions"]["has_critical"] is True
    assert report["status"]["completion"]["yosys"] is True
    assert report["status"]["completion"]["ppa"] is False
    assert report["status"]["completion"]["timing"] is False
    assert "8 latches (types: $_DLATCH_P_=8)" in result.report_text
    assert "$_DLATCH_P_" in report["status"]["diagnostic_excerpt"]


@pytest.mark.parametrize(
    ("tool", "diagnostic", "expected_exit", "termination"),
    [
        ("sv2v", "sv2v: unrecognized option --bogus", EXIT_ERROR, "infrastructure_error"),
        (
            "sv2v",
            "dut.sv:2:3: Parse error: unexpected token 'killed'",
            EXIT_FAILURE,
            "design_failure",
        ),
        (
            "yosys",
            "dut.sv:2:3: error: include file missing.vh not found",
            EXIT_ERROR,
            "infrastructure_error",
        ),
    ],
)
def test_1095_public_frontend_failure(
    synth_cli: SynthCli, tool, diagnostic, expected_exit, termination
):
    result, report = _synthesize(
        synth_cli, {f"{tool}.log": diagnostic + "\n"}, at=tool, returncode=2
    )
    assert result.exit_code == expected_exit
    assert report["status"]["termination"] == termination
    assert diagnostic in result.report_text
    assert report["status"]["grade"] == ("error" if expected_exit == EXIT_ERROR else "fail")
    if expected_exit == EXIT_ERROR:
        # Issue #2808: the tool prefix appears exactly once, never doubled.
        expected_reason = (
            diagnostic if diagnostic.startswith(f"{tool}:") else f"{tool}: {diagnostic}"
        )
        assert report["status"]["infra_error"] == expected_reason
        assert f"{tool}: {tool}:" not in result.report_text
        assert f"RESULT: ERROR — lite: {report['status']['infra_error']}" in result.report_text
    else:
        assert not report["status"]["infra_error"]
        # No line is a tool error line: the reason stays the first excerpt line.
        assert f"RESULT: FAIL (lite: {diagnostic})" in result.report_text


def test_2808_missing_sv2v_reason_names_the_remediation(
    synth_cli: SynthCli, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    """Issue #2808: a missing sv2v reports its remediation."""
    which = shutil.which
    # No sv2v, whatever the host installs; PATH stays, so the Flow still finds git.
    monkeypatch.setattr(  # boundary: the search for host-installed tools
        shutil, "which", lambda cmd, *a, **k: None if cmd == "sv2v" else which(cmd, *a, **k)
    )
    with caplog.at_level(logging.ERROR, logger="booley.flows.synth.flow"):
        result, report = _synthesize(synth_cli)
    assert synth_cli.commands == []
    assert result.exit_code == EXIT_ERROR
    assert report["status"]["grade"] == "error"
    assert report["status"]["termination"] == "infrastructure_error"
    assert report["status"]["infra_error"].startswith("missing tool: sv2v")
    assert "RESULT: ERROR — lite: missing tool: sv2v. Rebuild" in result.report_text
    assert report["status"]["infra_error"] in result.report_text
    failed = [r.getMessage() for r in caplog.records if "boundary run failed" in r.getMessage()]
    assert len(failed) == 1
    assert "missing tool: sv2v" in failed[0]


@pytest.mark.parametrize("tool", ["sv2v", "openroad"])
def test_1095_first_diagnostic_survives_long_stage_tail(synth_cli: SynthCli, tool):
    diagnostic = (
        "sv2v: unrecognized option --bogus"
        if tool == "sv2v"
        else "[ERROR STA-9999] unknown timing failure"
    )
    log = (
        "Errors: 0\nReading error_model.v\nunknown cells: 0\n"
        + diagnostic
        + "\n"
        + "\n".join(f"context {i}" for i in range(40))
    )
    result, report = _synthesize(
        synth_cli,
        {f"{tool}.log": log},
        mode="logical" if tool == "sv2v" else "physical",
        at=tool,
        returncode=2,
    )
    assert result.exit_code == EXIT_ERROR
    assert diagnostic in report["status"]["infra_error"]
    assert diagnostic in result.report_text
    assert "context 39" in result.report_text
    assert "context 27" not in result.report_text
    assert "PPA_PROFILE" not in report["status"]["diagnostic_excerpt"]


@pytest.mark.parametrize("returncode", [0, 2])
def test_1095_public_parameter_mismatch_is_design(synth_cli: SynthCli, returncode):
    files = {
        **_yosys_outputs("Number of cells: 2\n"),
        "effective_params_dut.il": "module \\dut\n  parameter \\ENABLE_ZBB 1'0\nend\n",
    }
    result, report = _synthesize(
        synth_cli, files, plan={"defines": ("ENABLE_ZBB=1",)}, returncode=returncode
    )
    assert result.exit_code == EXIT_FAILURE
    assert report["status"]["termination"] == "design_failure"
    assert report["status"]["grade"] == "fail"
    assert "effective top-level parameter mismatch" in result.report_text
    assert not report["status"]["infra_error"]


@pytest.mark.parametrize("kind", ["comparison", "fallback"])
def test_1095_aggregate_error_reasons_match_exit(flow_and_state, kind):
    from booley.flows.implementation_report import ImplementationReport

    # A comparison-basis error and an error grade with no failing Target come only from an
    # implementation report that the faked configure half cannot produce, so the
    # aggregate is built from one directly. The other aggregate error reasons (a mixed
    # design/infrastructure failure, a broken baseline) are pinned through the run in
    # TestSummaryTable and TestBaselineFlow.
    flow, _ = flow_and_state
    good = SynthMetrics(cells=2, area_kge=1)
    report = flow._implementation_report("lite", good, None, None)
    canonical = {
        **report.canonical,
        "status": {**report.canonical["status"], "grade": "error", "passed": False},
        "comparison": {
            "basis_errors": ["comparison recipe evidence missing"] if kind == "comparison" else []
        },
    }
    flow._implementation_reports = {"lite": ImplementationReport(canonical)}
    result = flow._aggregate_results(["lite"], {"lite": good}, {}, None)
    assert result.exit_code == EXIT_ERROR
    assert "RESULT: ERROR —" in result.report_text
    assert (
        "aggregate infrastructure error"
        if kind == "fallback"
        else "comparison recipe evidence missing"
    ) in result.report_text


def test_synth_baseline_materializes_project_topologies(
    synth_cli: SynthCli, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.flows.test_baseline_worktree import (
        _assert_topology_baseline,
        _git,
        _project_topology_checkout,
    )

    root, revision = _project_topology_checkout(tmp_path, monkeypatch)
    _git(root, "reset", "--mixed", revision)
    monkeypatch.setattr(TargetCatalog, "build", _REAL_CATALOG_BUILD)
    roots: list[Path] = []
    resolve = synth_cli.resolution.resolve

    def resolve_on_historical_checkout(handle, **kwargs):
        checkout = Path(handle.project_root)
        if checkout != root:
            _assert_topology_baseline(checkout, root, handle.selector)
            roots.append(checkout)
        return resolve(handle, **kwargs)

    synth_cli.resolution.resolve = resolve_on_historical_checkout
    cli = SynthCli(root, synth_cli.resolution, synth_cli.configure)

    outcome = cli.run("--baseline", "HEAD", target="synth_core")

    assert outcome.exit_code == EXIT_SUCCESS, outcome.report_text
    assert roots and all(not path.exists() for path in roots)
    assert [(unit.role, unit.selector) for unit in cli.run_plan.work_units] == [
        ("baseline", "synth_core"),
        ("candidate", "synth_core"),
    ]
    assert cli.flow is not None
    assert Path(cli.flow.args.work_dir) == root


@pytest.mark.parametrize(
    ("degraded", "final"),
    [
        ("final_check", "Found and reported 0 problems.\n"),
        ("final_check", "Checking module dut...\n"),
        ("final_check", None),
        ("final_check", "stale"),
        ("premap_check", "Checking module dut...\n"),
        ("premap_check", None),
        ("premap_check", "stale"),
    ],
)
def test_earlier_loop_physical_native_boundary(synth_cli: SynthCli, degraded, final):
    """Either structural check missing, stale, or unterminated gives the same outcome."""
    loop = (
        "Warning: found logic loop in module dut:\n    cell $add$rtl.sv:7$1\n    wire \\feedback\n"
    )
    artifacts = {
        "yosys.log": loop,
        "stat_dut.txt": "=== dut ===\n  16 36.176 cells\n  16 36.176 NAND2\n",
        "openroad_dut.v": "module dut; endmodule\n",
        "reports/timing/overall.rpt": "timing report\n",
        "reports/timing/overall.csv.rpt": "",
        "reports/timing/hold.rpt": "hold timing report\n",
    }
    artifact_name = "check_dut.txt" if degraded == "final_check" else "premap_check_dut.txt"
    if final is not None:
        artifacts[artifact_name] = (
            "Found and reported 0 problems.\n" if final == "stale" else final
        )
    prefix = "check" if degraded == "final_check" else "premap"
    result, report = _run_latch_case(
        synth_cli,
        {
            "mode": "physical",
            "cell": "NAND2",
            "artifacts": artifacts,
            f"missing_{prefix}": final is None,
            f"stale_{prefix}": final == "stale",
            "openroad": "STA_WORST_SLACK_NS: 0.000000\nSTA_PERCLOCK: name=clk period_ns=100.000000 wns_ns=0.000000 whs_ns=0.1 setup_same_clock=1\nDesign area 63 u^2 50% utilization.\n",
        },
    )
    clean = final == "Found and reported 0 problems.\n"
    available = final not in (None, "stale")
    assert report["status"]["completion"]["yosys"] is available
    assert report["status"]["completion"]["timing"] is available
    assert report["status"]["completion"]["ppa"] is available
    assert report["status"]["completion"]["structural_checks"] is clean
    assert report["status"]["passed"] is clean
    assert result.exit_code == (
        EXIT_SUCCESS if clean else EXIT_FAILURE if available else EXIT_ERROR
    )
    assert (
        "completed structural checks find no combinational loops" in result.report_text
    ) is clean
    if clean:
        # The structure check judges the loop, so its removed warnings only inform.
        assert report["status"]["grade"] == "pass"
        assert "RESULT: PASS" in result.report_text
        assert report["conditions"]["has_critical"] is False
        assert "CRITICAL" not in result.report_text
        for evidence in ("$add$rtl.sv:7$1", "\\feedback"):
            assert evidence in result.report_text


@pytest.mark.parametrize(
    ("fixture", "keep", "exit_code", "comb_loops"),
    [
        ("comb_loop_yosys_0_70.txt", ("u_g.",), EXIT_FAILURE, 1),
        ("transient_loop_yosys_0_70.txt", (), EXIT_SUCCESS, 0),
    ],
    ids=["comb_loop", "transient_loop"],
)
def test_captured_comb_loop_cases_reach_verdict(
    synth_cli: SynthCli, fixture, keep, exit_code, comb_loops
):
    # Real Yosys 0.70+ output for a loop that survives optimisation (the run
    # fails) and for a loop that optimisation removes (#1417; the run passes).
    # Real Yosys 0.71 structure check output judges each loop.
    captured = load_capture(fixture)
    structure = (_ok(), {"structure_dut.txt": _only_structure(_LOOPS_STRUCTURE, *keep)})
    result, report = _run_latch_case(
        synth_cli, {"cell": "NAND2", "artifacts": captured, "structure": structure}
    )

    assert result.exit_code == exit_code
    assert report["status"]["completion"]["structural_checks"] is True
    conditions = report["conditions"]
    assert conditions["comb_loops"] == comb_loops
    assert conditions["has_critical"] is bool(comb_loops)
    if comb_loops:
        assert report["status"]["passed"] is False
        assert "CRITICAL -- comb_loop in gated (u_g)" in result.report_text
        assert conditions["unexpected_comb_loops"] == 1
        assert report["status"]["failure_reasons"] == [
            "1 unwaived structural finding: comb_loop in gated (u_g)"
        ]
    else:
        assert report["status"]["passed"] is True
        assert report["status"]["grade"] == "pass"
        assert "completed structural checks find no combinational loops" in (result.report_text)


@pytest.mark.parametrize(
    ("fixture", "frontend", "exit_code", "multi_driven", "area_um2"),
    [
        ("tristate_sv2v_yosys_0_71.txt", "sv2v", EXIT_SUCCESS, 0, 28.196),
        ("tristate_sv2v_yosys_0_71.txt", "verilog", EXIT_SUCCESS, 0, 28.196),
        ("tristate_slang_yosys_0_71.txt", "slang", EXIT_SUCCESS, 0, 28.196),
        ("tristate_hier_sv2v_yosys_0_71.txt", "sv2v", EXIT_SUCCESS, 0, None),
        ("tristate_short_sv2v_yosys_0_71.txt", "sv2v", EXIT_FAILURE, 4, None),
    ],
    ids=["sv2v", "verilog", "slang", "hier", "short"],
)
def test_captured_tristate_cases_reach_verdict(
    synth_cli: SynthCli, fixture, frontend, exit_code, multi_driven, area_um2
):
    # Real Yosys 0.71 output (#7057). Tristate buses synthesize with no finding,
    # and their mapped buffers count in the area. The short design drives
    # outputs and internal nets from two ordinary drivers, a tristate plus an
    # ordinary driver, and a constant tristate plus an ordinary driver: all four
    # still fail as multi-driven.
    captured = load_capture(fixture)
    result, report = _run_latch_case(
        synth_cli, {"cell": "NAND2", "frontend": frontend, "artifacts": captured}
    )

    assert result.exit_code == exit_code
    assert report["status"]["completion"]["structural_checks"] is True
    conditions = report["conditions"]
    assert conditions["multi_driven"] == multi_driven
    assert "$_TBUF_" not in captured["stat_dut.txt"]
    assert "TBUF_X1" in captured["stat_dut.txt"]
    if multi_driven:
        assert report["status"]["passed"] is False
        assert "4 multi-driven" in result.report_text
    else:
        assert report["status"]["passed"] is True
        area_kge = report["metrics"]["area_kge"]
        assert area_kge > 0
        if area_um2 is not None:
            assert area_kge == pytest.approx(yosys_parsing.area_to_kge(area_um2), rel=1e-3)


def _module_stat(name: str, area: float, children: tuple[tuple[str, int], ...] = ()) -> str:
    """One module's ``stat -liberty`` section, with its child instance counts."""
    kids = "".join(f"  {count}  -   {child}\n" for child, count in children)
    submodules = f"  {len(children)}  -  submodules\n{kids}" if children else ""
    return (
        f"=== {name} ===\n\n  1  {area}  cells\n{submodules}\n"
        f"   Chip area for module '\\{name}': {area}\n\n"
    )


def _stat_report(*sections: str, top_area: float) -> str:
    hierarchy = f"=== design hierarchy ===\n\n  1  {top_area}  cells\n\n"
    top = f"   Chip area for top module '\\dut': {top_area}\n"
    return "8. Printing statistics.\n\n" + "".join(sections) + hierarchy + top


_AREA_NOTE = (
    "  lite: NOTE -- area by module{suffix}, pre-placement Yosys mapped area with hierarchy "
    "kept (differs from a flattened run and, in physical mode, from the Area column):"
)
_LEAF_MID_DUT = [
    "    leaf: 0.1 kGE (80.864 µm²), 72.4%, 4 instances",
    "    dut: 0.0 kGE (18.088 µm²), 16.2%",
    "    mid: 0.0 kGE (12.768 µm²), 11.4%, 2 instances",
]
_TEN_CHILDREN = tuple((f"c{index}", 1) for index in range(11))
_TOP_TEN = [
    "    c10: 0.0 kGE (11 µm²), 16.7%",
    "    c9: 0.0 kGE (10 µm²), 15.2%",
    "    c8: 0.0 kGE (9 µm²), 13.6%",
    "    c7: 0.0 kGE (8 µm²), 12.1%",
    "    c6: 0.0 kGE (7 µm²), 10.6%",
    "    c5: 0.0 kGE (6 µm²), 9.1%",
    "    c4: 0.0 kGE (5 µm²), 7.6%",
    "    c3: 0.0 kGE (4 µm²), 6.1%",
    "    c2: 0.0 kGE (3 µm²), 4.5%",
    "    c1: 0.0 kGE (2 µm²), 3.0%",
]


def _paramod_without(pattern: str) -> str:
    return re.sub(pattern, "", load_capture("area_hier_yosys_0_71.txt")["paramod/stat_dut.txt"])


@pytest.mark.parametrize(
    ("stat", "frontend", "flatten", "suffix", "rows"),
    [
        ("paramod/stat_dut.txt", "sv2v", False, "", _LEAF_MID_DUT),
        ("specialized/stat_dut.txt", "sv2v", False, "", _LEAF_MID_DUT),
        ("slang/stat_dut.txt", "slang", False, "", _LEAF_MID_DUT),
        (
            _stat_report(_module_stat("dut", 9.044), top_area=9.044),
            "sv2v",
            False,
            "",
            ["    dut: 0.0 kGE (9.044 µm²), 100.0%"],
        ),
        (
            _stat_report(
                _module_stat("dut", 0, _TEN_CHILDREN),
                *(_module_stat(f"c{index}", index + 1) for index in range(11)),
                top_area=66,
            ),
            "sv2v",
            False,
            ", top 10 of 11",
            _TOP_TEN,
        ),
        ("paramod/stat_dut.txt", "sv2v", True, None, []),
        (_paramod_without(r"   Chip area for module '\\mid'.*\n"), "sv2v", False, None, []),
        (
            _paramod_without(r"(?s)=== \$paramod.*?(?==== design hierarchy)"),
            "sv2v",
            False,
            None,
            [],
        ),
    ],
    ids=[
        "sv2v-paramod",
        "sv2v-specialized",
        "slang",
        "single-module",
        "top-10",
        "flattened",
        "module-area-missing",
        "missing-child",
    ],
)
def test_area_by_module_note(synth_cli: SynthCli, stat, frontend, flatten, suffix, rows):
    # Real Yosys 0.71 output (#7702): leaf is instantiated twice under mid, and
    # mid twice under dut. Rows are own area times total instances, folded into
    # RTL definitions, and sum to the top module's area. A flattened run and
    # unusable per-module data print no breakdown; the verdict is unchanged.
    text = load_capture("area_hier_yosys_0_71.txt").get(stat, stat)
    result, report = _synthesize(
        synth_cli, _yosys_outputs(text), plan={"frontend": frontend, "flatten": flatten}
    )

    assert result.exit_code == EXIT_SUCCESS
    assert report["status"]["passed"] is True
    lines = result.report_text.splitlines()
    if suffix is None:
        assert not any("area by module" in line for line in lines)
        return
    start = lines.index(_AREA_NOTE.format(suffix=suffix))
    assert lines[start + 1 : start + 1 + len(rows)] == rows
    assert not lines[start + 1 + len(rows)].startswith("    ")
    if not suffix:
        listed = sum(float(re.search(r"\(([\d.]+) µm²\)", row)[1]) for row in rows)
        assert listed == pytest.approx(report["metrics"]["area_um2"])
    # The breakdown is text only: no definition name reaches the JSON report.
    assert "leaf" not in json.dumps(report) + json.dumps(result.detail)


_SV2V_STRUCTURE = ("structure_sv2v_yosys_0_71.txt", "structure_dut.txt")
_LOOPS_STRUCTURE = ("structure_loops_yosys_0_71.txt", "sv2v/structure_dut.txt")
_LISTING_HEADERS = ("BOOLEY_LATCH_CELLS", "BOOLEY_LATCH_SIGNALS", "BOOLEY_TRISTATE_PORTS")


def _only_structure(capture: tuple[str, str], *keep: str) -> str:
    """A captured structure report without the listing lines and warnings that name none of *keep*."""
    name, section = capture
    lines = load_capture(name)[section].splitlines(keepends=True)
    kept: list[str] = []
    listing = False
    index = 0
    while index < len(lines):
        line = lines[index]
        index += 1
        if line.startswith("Warning: "):
            block = [line]
            while index < len(lines) and lines[index].startswith("  "):
                block.append(lines[index])
                index += 1
            if any(part in "".join(block) for part in keep):
                kept.extend(block)
            continue
        if line.strip() in _LISTING_HEADERS:
            listing = True
        elif listing and (not line.strip() or line.startswith("Checking") or "CHECK" in line):
            listing = False
        elif listing and not any(part in line for part in keep):
            continue
        kept.append(line)
    return "".join(kept)


def _waiver(module: str, kind: str, reason: str = "on purpose") -> str:
    return f'\n[[synth_waivers]]\nmodule = "{module}"\nkind = "{kind}"\nreason = "{reason}"\n'


def _judged_case(
    synth_cli: SynthCli,
    structure: str,
    waivers: str = "",
    *,
    artifacts: dict[str, str] | None = None,
    structure_rc: int = 0,
    frontend: str = "sv2v",
) -> tuple[EndpointOutcome, dict[str, Any]]:
    """A clean run whose structure check writes *structure*; *waivers* is TOML."""
    return _run_latch_case(
        synth_cli,
        {
            "cell": "NAND2",
            "frontend": frontend,
            "artifacts": artifacts or {},
            "extra_toml": waivers,
            "structure": (
                SubprocessResult(returncode=structure_rc),
                {"structure_dut.txt": structure},
            ),
        },
    )


def _pasted_entries(text: str) -> str:
    """The ready-to-paste ``[[synth_waivers]]`` entries a report prints, as TOML."""
    lines: list[str] = []
    entry = False
    for line in text.splitlines():
        entry = line.strip() == "[[synth_waivers]]" or (entry and line.startswith("    "))
        if entry:
            lines.append(line.strip())
    return "".join(f"{line}\n" for line in lines)


def _critical_rows(text: str) -> list[str]:
    return [line for line in text.splitlines() if "CRITICAL --" in line]


@pytest.mark.parametrize(
    ("frontend", "icg"), [("sv2v", "icg_wrap"), ("verilog", "icg_00010")], ids=["sv2v", "verilog"]
)
def test_waived_icg_latch_and_ring_oscillator_pass(
    synth_cli: SynthCli, frontend: str, icg: str
) -> None:
    # Real Yosys 0.71 output (#7183, #7184) reduced to the ICG wrapper's latch
    # and the ring oscillator `u_o`.
    # Only under sv2v can a hex-looking suffix be its type specialization.
    structure = _only_structure(_SV2V_STRUCTURE, "icg_wrap/", "u_o.").replace("icg_wrap", icg)

    first, _ = _judged_case(synth_cli, structure, frontend=frontend)

    assert first.exit_code == EXIT_FAILURE
    waivers = _pasted_entries(first.report_text)
    assert waivers.count("[[synth_waivers]]") == 2
    waivers += _waiver("spare", "latch")

    second, report = _judged_case(synth_cli, structure, waivers, frontend=frontend)

    text = second.report_text
    assert second.exit_code == EXIT_SUCCESS
    assert report["status"]["passed"] is True
    assert "RESULT: PASS" in text
    assert f"WAIVED -- latch in {icg}: TODO: why {icg} holds this latch on purpose" in text
    assert (
        "WAIVED -- comb_loop in osc (u_o): TODO: why osc holds this comb_loop on purpose" in text
    )
    assert "NOTE -- Synth Waiver spare (latch) is unused in this Target" in text
    assert _critical_rows(text) == []

    # A completed check that finds nothing passes and lists every waiver unused.
    clean, _ = _judged_case(
        synth_cli, _only_structure(_SV2V_STRUCTURE), waivers, frontend=frontend
    )

    assert clean.exit_code == EXIT_SUCCESS
    unused = re.findall(r"Synth Waiver (\S+ \(\w+\)) is unused", clean.report_text)
    assert unused == [f"{icg} (latch)", "osc (comb_loop)", "spare (latch)"]


@pytest.mark.parametrize(
    ("capture", "keep", "waivers", "row", "entries"),
    [
        pytest.param(_SV2V_STRUCTURE, "icg_wrap/", "", "latch in icg_wrap: en_l", 1, id="latch"),
        pytest.param(_LOOPS_STRUCTURE, "u_g.", "", "comb_loop in gated (u_g)", 1, id="loop"),
        pytest.param(
            _LOOPS_STRUCTURE,
            "u_i0.",
            _waiver("inv", "comb_loop"),
            "comb_loop in dut (top): u_i0 (inv), u_i1 (inv)",
            0,
            id="two-instances",
        ),
        pytest.param(
            _LOOPS_STRUCTURE,
            "u_m.",
            _waiver("inv", "comb_loop") + _waiver("nand2", "comb_loop"),
            "comb_loop in dut (top): u_m (inv), u_n (nand2)",
            0,
            id="two-definitions",
        ),
        pytest.param(
            _LOOPS_STRUCTURE,
            "u_bank.",
            _waiver("ro_bank", "comb_loop"),
            "comb_loop in ro_wrap (u_bank.g[0].u_r)",
            1,
            id="waived-parent",
        ),
    ],
)
@pytest.mark.parametrize("frontend", ["sv2v", "verilog"])
def test_each_unwaived_or_unattributable_finding_fails(
    synth_cli: SynthCli,
    capture: tuple[str, str],
    keep: str,
    waivers: str,
    row: str,
    entries: int,
    frontend: str,
) -> None:
    # Real Yosys 0.71 output (#7183, #7184), each reduced to one finding.
    result, report = _judged_case(
        synth_cli, _only_structure(capture, keep), waivers, frontend=frontend
    )

    text = result.report_text
    assert result.exit_code == EXIT_FAILURE
    assert report["status"]["passed"] is False
    assert _critical_rows(text) == [f"  lite: CRITICAL -- {row}"]
    # The counts name the unwaived findings, not the clean final netlist.
    conditions = report["conditions"]
    unwaived = {"latches": int(row.startswith("latch ")), "comb_loops": int("loop" in row)}
    assert {kind: conditions[f"unexpected_{kind}"] for kind in unwaived} == unwaived
    assert _pasted_entries(text).count("[[synth_waivers]]") == entries
    # A loop through instances in the top module names no entry, but where to put it.
    assert ("dedicated wrapper module that holds nothing else" in text) == (" (top):" in row)
    assert len(re.findall(r"Synth Waiver \S+ \(comb_loop\) is unused", text)) == waivers.count(
        "[[synth_waivers]]"
    )


@pytest.mark.parametrize("frontend", ["sv2v", "verilog"])
def test_waived_wrapper_accepts_its_ring_of_instances(synth_cli: SynthCli, frontend: str) -> None:
    # Real Yosys 0.71 output: a wrapper whose ring runs through a nand2 and two
    # inv instances, one in a generate block.
    structure = load_capture("structure_loops_yosys_0_71.txt")["ring/sv2v/structure_dut.txt"]

    first, _ = _judged_case(synth_cli, structure, frontend=frontend)

    assert first.exit_code == EXIT_FAILURE
    assert _critical_rows(first.report_text) == [
        "  lite: CRITICAL -- comb_loop in ring_ro (u_ring): "
        "u_ring.g[0].u_inv (inv), u_ring.u_inv0 (inv), u_ring.u_nand (nand2)"
    ]
    waivers = _pasted_entries(first.report_text)
    assert waivers.count("[[synth_waivers]]") == 1
    assert 'module = "ring_ro"' in waivers

    second, report = _judged_case(synth_cli, structure, waivers, frontend=frontend)

    text = second.report_text
    assert second.exit_code == EXIT_SUCCESS
    assert report["status"]["passed"] is True
    assert "WAIVED -- comb_loop in ring_ro (u_ring): TODO:" in text
    assert _critical_rows(text) == []
    assert "is unused" not in text


@pytest.mark.parametrize("case", ["removed", "survives", "check-failed"])
def test_multi_driven_fails_even_in_a_waived_module(synth_cli: SynthCli, case: str) -> None:
    # Real Yosys 0.71 output: `dead` holds a latch and a driver conflict that
    # `synth` removes; the short `sh` survives, so its final check counts 4 nets.
    if case == "survives":
        structure = _only_structure(_SV2V_STRUCTURE, "dut.\\sh")
        waivers = _waiver("dut", "comb_loop")
        artifacts = load_capture("tristate_short_sv2v_yosys_0_71.txt")
    else:
        structure = _only_structure(_SV2V_STRUCTURE, "dead/", "dead.")
        waivers, artifacts = _waiver("dead", "latch"), None

    result, report = _judged_case(
        synth_cli,
        structure,
        waivers,
        artifacts=artifacts,
        structure_rc=int(case == "check-failed"),
    )

    text = result.report_text
    assert result.exit_code == EXIT_FAILURE
    assert report["status"]["passed"] is False
    structure_runs = [argv for argv in synth_cli.commands if argv[-1] == "structure.ys"]
    assert structure_runs == [["yosys", "-s", "structure.ys"]]
    assert "[[synth_waivers]]" not in text
    if case == "check-failed":
        assert report["status"]["completion"]["structural_checks"] is False
        assert "structure check did not complete" in text
    elif case == "removed":
        assert "WAIVED -- latch in dead: on purpose" in text
        assert _critical_rows(text) == ["  lite: CRITICAL -- multi_driven in dead"]
    else:
        assert _critical_rows(text) == ["  lite: CRITICAL -- multi_driven in dut: sh"]
        assert "Synth Waiver dut (comb_loop) is unused" in text


@pytest.mark.parametrize(
    "baseline_waivers",
    [
        pytest.param(_waiver("other", "latch"), id="own-list"),
        pytest.param(_waiver("icg_wrap", "latch", reason=""), id="invalid-list"),
    ],
)
def test_a_baseline_is_judged_by_its_own_synth_waivers(
    synth_cli: SynthCli, baseline_waivers: str
) -> None:
    _git_project(synth_cli.project)
    synth_cli.config(baseline_waivers)
    for args in (("add", "-f", ".booley/config/booley.toml"), ("commit", "-q", "-m", "waivers")):
        identity = ("-c", "user.name=Booley", "-c", "user.email=booley@example.invalid")
        argv = ["git", *identity, "-c", "commit.gpgsign=false", *args]
        run_bounded_child(argv, cwd=synth_cli.project, check=True)
    structure = _only_structure(_SV2V_STRUCTURE, "icg_wrap/")
    _judged_case(synth_cli, structure, _waiver("icg_wrap", "latch"))

    outcome = synth_cli.run("--baseline", "HEAD")

    # The candidate's waiver covers its latch; the baseline's own list does not.
    assert outcome.exit_code == EXIT_SUCCESS
    assert outcome.detail["lite"]["passed"] is True
    assert outcome.detail["lite"]["baseline_metrics"]["passed"] is False


@pytest.mark.parametrize("key", ["expected_latches", "expected_comb_loops"])
def test_synth_waivers_refuse_the_expected_keys(synth_cli: SynthCli, key: str) -> None:
    synth_cli.config(f"{key} = 1\n")

    outcome = synth_cli.run()

    assert outcome.exit_code == EXIT_ERROR
    assert outcome.refused is True
    assert f"[flows.synth].{key}" in outcome.report_text
    assert "[[synth_waivers]]" in outcome.report_text
    assert synth_cli.commands == []


def test_structure_check_leaves_later_stages_their_time(
    synth_cli: SynthCli, tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The check's time is not charged to OpenROAD: a check that took most of
    # the budget leaves OpenROAD the timeout it gets after a quick check.
    from booley.flows.synth import flow as synth_flow

    skew = [0.0]
    clock = SimpleNamespace(monotonic=lambda: time.monotonic() + skew[0], time=time.time)
    monkeypatch.setattr(synth_flow, "time", clock)
    timeouts: dict[str, int | None] = {}
    for case in ("quick", "slow"):
        cli = SynthCli(tmp_path_factory.mktemp(case), synth_cli.resolution, synth_cli.configure)

        def structure_takes(cli: SynthCli = cli, share: float = 0.9 * (case == "slow")) -> _Run:
            budget = cli.timeouts[0]  # sv2v's: the whole budget
            assert budget is not None
            skew[0] += share * budget
            return _ok()

        # An empty *plan* configures the physical stub Target.
        _synthesize(cli, _physical_files(""), mode="physical", plan={}, structure=structure_takes)
        (index,) = [i for i, argv in enumerate(cli.commands) if argv[0] == "openroad"]
        timeouts[case] = cli.timeouts[index]
        checks = [argv for argv in cli.commands if tuple(argv) == STRUCTURE_ARGV]
        assert len(checks) == 1

    assert timeouts["quick"] is not None and timeouts["slow"] is not None
    assert abs(timeouts["slow"] - timeouts["quick"]) <= 1


@pytest.mark.parametrize("listing", ["dut/pad\ndut/y\n", ""], ids=["ports", "empty-listing"])
def test_captured_missing_tristate_cell_fails_naming_ports(synth_cli: SynthCli, listing):
    # Real Yosys 0.71 output (#7057): a liberty with no tristate-buffer cell stops
    # Yosys at the port guard, before stat, with exit 1. With an empty listing the
    # failure still comes from the guard's assertion in the log.
    captured = load_capture("tristate_no_cell_sv2v_yosys_0_71.txt")
    captured["tristate_ports_dut.txt"] = listing
    result, report = _run_latch_case(
        synth_cli, {"artifacts": captured, "process": {"returncode": 1}}
    )

    assert result.exit_code == EXIT_FAILURE
    assert report["status"]["termination"] == "design_failure"
    named = "dut.pad, dut.y" if listing else "the design's tristate outputs"
    for text in (report["status"]["diagnostic_excerpt"], result.report_text):
        assert named in text
        assert "no tristate-buffer cell" in text
    for wording in ("multi-driven", "conflicting", "unknown"):
        assert wording not in report["status"]["diagnostic_excerpt"]


@pytest.mark.parametrize("mode", ["logical", "physical"])
@pytest.mark.parametrize("huge", [False, True])
def test_earlier_loop_report_survives_representative_saturation(
    synth_cli: SynthCli, mode: str, huge: bool
) -> None:
    padding = " x" * 2000 if huge else ""
    loop = f"Warning: found logic loop in module dut:\n    cell $add$rtl.sv:7$1{padding}\n    wire \\feedback\n"
    files = (
        _physical_files(_sta(0.25, ("clk", 2.0, 0.75, 0.1)))
        if mode == "physical"
        else _yosys_outputs(_PHYSICAL_STAT)
    )
    files["yosys.log"] = loop + "".join(f"ABC: Warning: unrelated {n}\n" for n in range(12))

    result, report = _synthesize(synth_cli, files, mode=mode, stdout=loop)

    assert result.exit_code == EXIT_SUCCESS
    assert "RESULT: WARN" in result.report_text
    assert "CRITICAL" not in result.report_text
    assert "$add$rtl.sv:7$1" in result.report_text
    assert "completed structural checks find no combinational loops" in result.report_text
    assert report["artifacts"]["log"] in result.report_text
    groups = report["conditions"]["warning_summary"]["representatives"]
    assert len(groups) == 8
    loop_group = groups[0]
    assert loop_group["category"] == "combinational_loop"
    assert loop_group["truncated"] is huge
    assert len(loop_group["message"].encode()) <= 2048
    assert "\\feedback" in _report_log(synth_cli, report)
    if not huge:
        assert "\\feedback" in result.report_text
    assert report["status"]["grade"] == "warn"


# ===========================================================================
# Per-Target summary table (#2428)
# ===========================================================================

_GREEN = "\x1b[32m"
_RED = "\x1b[31m"
_AMBER = "\x1b[38;5;208m"


_LONG_NAME = "a_very_long_target_name_" * 3
_VIOLATED = _violated()
_ADVISORY_FILES = _stat_files(6400.0, 100, "ABC: Warning: The network has multiple outputs.\n")
_PARSE_ERROR = "dut.sv:2:3: Parse error: unexpected token 'killed'"
_DESIGN_FAILURE = (SubprocessResult(returncode=2), {"sv2v.log": f"{_PARSE_ERROR}\n"})
_INFRA_FAILURE = (
    SubprocessResult(returncode=2),
    {"sv2v.log": "sv2v: unrecognized option --bogus\n"},
)


class TestSummaryTable:
    @staticmethod
    def _force_color(monkeypatch: pytest.MonkeyPatch) -> None:
        from booley.presentation import colors

        monkeypatch.setattr(colors, "COLORS_ENABLED", True)

    @staticmethod
    def _table(report_text: str) -> tuple[str, list[str]]:
        """Return the header line and the lines under its rule up to the first blank."""
        lines = report_text.splitlines()
        starts = [i for i, line in enumerate(lines) if line.lstrip().startswith("Target ")]
        assert starts, f"no table header in:\n{report_text}"
        header = lines[starts[0]]
        assert set(lines[starts[0] + 1].replace(" ", "")) == {"─"}, "no rule under the header"
        rows: list[str] = []
        for line in lines[starts[0] + 2 :]:
            if not line.strip():
                break
            rows.append(line)
        return header, rows

    @staticmethod
    def _status_by_target(report_text: str) -> dict[str, str]:
        """Map each table row's Target to its Status cell (the row's trailing text)."""
        _, rows = TestSummaryTable._table(report_text)
        statuses: dict[str, str] = {}
        for row in rows:
            target = row.split()[0]
            # Status is the last column; its text starts at PASS/WARN/FAIL/ERROR.
            marker = min(
                i for word in ("PASS", "WARN", "FAIL", "ERROR") if (i := row.find(word)) >= 0
            )
            statuses[target] = row[marker:].rstrip()
        return statuses

    @staticmethod
    def _result_line(report_text: str) -> str:
        return next(ln for ln in report_text.splitlines() if ln.startswith("RESULT:"))

    @pytest.mark.parametrize("targets", [("lite",), ("lite", _LONG_NAME)], ids=["one", "two"])
    def test_targets_share_one_aligned_table(
        self, synth_cli: SynthCli, capsys: pytest.CaptureFixture[str], targets: tuple[str, ...]
    ) -> None:
        runs: dict[str, _Run] = {"lite": _PASS_OUTPUT}
        runs[_LONG_NAME] = (_ok(), _stat_files(1200.0, 100))
        _by_target(synth_cli, runs)

        outcome = synth_cli.run(target=",".join(targets))
        captured = capsys.readouterr()
        assert captured.out.count("RESULT: PASS") == 1
        assert "RESULT:" not in captured.err

        header, rows = self._table(outcome.report_text)
        assert len(rows) == len(targets)
        area_col = header.index("Area")
        assert rows[0][area_col:].startswith("8.0 kGE (6,400 µm²)")
        assert "Time" in header and "Status" in header
        assert "Δ" not in header, "no baseline, no delta columns"
        if len(targets) == 2:
            assert rows[1][area_col:].startswith("1.5 kGE (1,200 µm²)")
            name_cell = rows[1][:area_col].strip()
            assert len(name_cell) <= 40 and name_cell.endswith("…")
        # The invocation report records the EDA tool, or the tool of each Target.
        invocation = json.loads(
            (synth_cli.project / "build/flow-reports/synth.json").read_text(encoding="utf-8")
        )
        expected = (
            {"eda_tool": "yosys"}
            if len(targets) == 1
            else {"eda_tools": dict.fromkeys(targets, "yosys")}
        )
        assert {
            key: invocation[key] for key in ("eda_tool", "eda_tools") if key in invocation
        } == (expected)

        # Typed execution does not print the verdict directly.
        synth_cli.run_request(target=",".join(targets))
        typed = capsys.readouterr()
        assert "RESULT:" not in typed.out and "RESULT:" not in typed.err

    def test_passing_tty_table_is_coloured_on_stdout_and_record_is_plain(
        self,
        synth_cli: SynthCli,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        from booley.presentation.colors import strip_ansi

        self._force_color(monkeypatch)
        out = TtyOut()
        monkeypatch.setattr("sys.stdout", out)
        _by_target(synth_cli, {"lite": _PASS_OUTPUT})

        outcome = synth_cli.run(target="lite")

        printed = out.getvalue()
        assert capsys.readouterr().err == ""
        assert outcome.exit_code == 0
        assert printed.count(f"RESULT: {_GREEN}PASS\x1b[0m") == 1
        assert f"{_GREEN}PASS\x1b[0m" in printed
        assert "\x1b" not in outcome.report_text
        assert strip_ansi(printed).rstrip() == outcome.report_text.rstrip()

    def test_tty_table_is_coloured_once_and_record_is_plain(
        self,
        synth_cli: SynthCli,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        from booley.presentation.colors import strip_ansi

        self._force_color(monkeypatch)
        err = TtyOut()
        monkeypatch.setattr("sys.stderr", err)
        _by_target(
            synth_cli,
            {
                "lite": _PASS_OUTPUT,
                "slow": _VIOLATED,
                "latched": (
                    _ok(),
                    {
                        **_latch_loop_files(6400.0, 2),
                        "structure_dut.txt": _only_structure(_SV2V_STRUCTURE, "icg_wrap/"),
                    },
                ),
                "dead": SubprocessResult(returncode=2, stdout="", stderr="boom"),
            },
        )

        outcome = synth_cli.run(target="lite,slow,latched,dead")

        printed = err.getvalue()
        stdout = capsys.readouterr().out
        text = outcome.report_text
        statuses = self._status_by_target(text)
        assert (statuses["lite"], statuses["slow"]) == ("PASS", "WARN (timing)")
        assert statuses["latched"].startswith("FAIL") and statuses["dead"] == "ERROR"
        _, rows = self._table(text)
        assert "—" in rows[3]
        assert "RESULT:" not in stdout
        assert printed.count("RESULT:") == 1
        assert f"RESULT: {_RED}ERROR\x1b[0m — " in printed
        assert f"{_GREEN}PASS\x1b[0m" in printed
        assert f"{_AMBER}WARN (timing)\x1b[0m" in printed
        assert f"{_RED}ERROR\x1b[0m" in printed
        assert f"{_RED}CRITICAL\x1b[0m" in printed
        assert "\x1b" not in text
        assert strip_ansi(printed).rstrip() == text.rstrip()
        # Notes follow the table, without the Flow prefix, up to the RESULT line.
        lines = text.splitlines()
        assert not [line for line in lines if line.lstrip().startswith("[synth]")]
        notes = lines[
            lines.index(rows[-1]) + 1 : max(
                i for i, ln in enumerate(lines) if ln.startswith("RESULT:")
            )
        ]
        assert any("latched: CRITICAL --" in line for line in notes)
        pointer = "build/flow-reports/synth/1/artifacts/synth_latched/run.log"
        assert any(line.strip() == f"latched: log: {pointer}" for line in notes)

    @pytest.mark.parametrize(
        ("runs", "expected_rows", "verdict"),
        [
            pytest.param(
                {"core": _PASS_OUTPUT, "edge": _PASS_OUTPUT},
                {"core": "PASS", "edge": "PASS"},
                "PASS",
                id="pass",
            ),
            pytest.param(
                {"core": _PASS_OUTPUT, "slow": _VIOLATED, "noisy": (_ok(), _ADVISORY_FILES)},
                {"core": "PASS", "slow": "WARN (timing)", "noisy": "WARN (EDA warnings)"},
                "WARN",
                id="warn",
            ),
            pytest.param(
                {"core": _PASS_OUTPUT, "broken": _DESIGN_FAILURE},
                {"core": "PASS", "broken": f"FAIL ({_PARSE_ERROR})"},
                "FAIL",
                id="fail",
            ),
            pytest.param(
                {"broken": _DESIGN_FAILURE, "slow": _VIOLATED},
                {"broken": f"FAIL ({_PARSE_ERROR})", "slow": "WARN (timing)"},
                "FAIL",
                id="fail-with-warn-elsewhere",
            ),
            pytest.param(
                {"lite": _DESIGN_FAILURE, "full": _INFRA_FAILURE},
                {"lite": f"FAIL ({_PARSE_ERROR})", "full": "ERROR"},
                "ERROR",
                id="mixed-error",
            ),
        ],
    )
    def test_row_statuses_agree_with_result_reasons(
        self,
        synth_cli: SynthCli,
        runs: dict[str, _Run],
        expected_rows: dict[str, str],
        verdict: str,
    ) -> None:
        _by_target(synth_cli, runs)

        outcome = synth_cli.run(target=",".join(runs))

        statuses = self._status_by_target(outcome.report_text)
        assert statuses == expected_rows
        result_line = self._result_line(outcome.report_text)
        assert result_line.startswith(f"RESULT: {verdict}")
        for target, status in statuses.items():
            if f"{target}:" in result_line and verdict != "ERROR":
                # A Target the RESULT line names carries the RESULT verdict word.
                assert status.startswith(verdict), (target, status, result_line)
            if status == "PASS":
                assert f"{target}:" not in result_line
        assert outcome.detail["targets"] == list(runs)
        assert {name: outcome.detail[name]["passed"] for name in runs} == {
            name: status.startswith(("PASS", "WARN")) for name, status in statuses.items()
        }
        if verdict == "ERROR":
            assert "lite:" in result_line and "full:" in result_line
            assert "unrecognized option" in result_line


@pytest.mark.parametrize("case", ["plain", "baseline"])
def test_synth_output_matches_golden(
    case: str, state_file: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One Target's report, progress record, RESULT line and exit code stay as pinned."""
    # The golden pins the shared implementation-parity output for fixed metrics and a
    # fixed revision (`a` * 40): a real run's metrics and revision would change it, so
    # the run is driven below the public boundary, with these private names.
    from tests.flows.implementation_golden_support import render_implementation_output
    from tests.golden.conftest import assert_matches_golden

    monkeypatch.setenv("BOOLEY_RUN_ID", "golden-run")
    flow = AsicSynthesizeFlow()
    args = ["--target", "lite", "--work-dir", str(tmp_path)]
    args += ["--report-dir", str(tmp_path / "reports")]
    if case == "baseline":
        args += ["--baseline", "v1.0"]
    adapter_call(flow).parse_args(args)
    baseline = SynthMetrics(area_kge=12.0, cells=100, wns_ns=0.5, elapsed_s=3.0)
    current = SynthMetrics(area_kge=12.3, cells=110, wns_ns=0.4, elapsed_s=4.0)

    def run_one(_target: str) -> tuple[SynthMetrics, str]:
        return (baseline if flow._execution_role == "baseline" else current), "done"

    with (
        patch("booley.flows.synth.flow.baseline_worktree", _fake_baseline_worktree),
        patch("booley.flows.implementation_flow.baseline_worktree", _fake_baseline_worktree),
        patch("booley.flows.implementation_flow.git_short_sha", return_value="abc1234"),
        patch("booley.flows.synth.flow.git_full_sha", return_value="a" * 40),
        patch("booley.flows.implementation_flow.git_full_sha", return_value="a" * 40),
        patch.object(flow, "_execute_target", side_effect=run_one),
    ):
        outcome = flow._run()

    text = render_implementation_output(flow, "synth_lite.json", outcome, tmp_path)
    assert_matches_golden(f"implementation/synth_{case}.txt", text)
    header, rows = TestSummaryTable._table(outcome.report_text)
    area_col = header.index("Area")
    assert rows[0][area_col:].startswith("12.3 kGE")
    assert "µm²" not in rows[0] and "None" not in rows[0]


@pytest.mark.parametrize("topology", ["plain", "non-versioned"])
def test_synth_baseline_commit_export_topologies_and_delta(
    synth_cli: SynthCli, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, topology: str
) -> None:
    from tests.flows.test_baseline_worktree import (
        _isolate_tmpdir,
        _make_baseline_topology_project,
        _worktree_count,
    )

    temp_root = _isolate_tmpdir(tmp_path, monkeypatch)
    project, revision, rtl_rel = _make_baseline_topology_project(tmp_path, topology)
    synth_cli.project = project
    monkeypatch.setenv("BOOLEY_DIR", str(project / ".booley"))
    seen: list[tuple[Path, bool, int]] = []

    def run(argv: list[str]) -> _Run:
        if tuple(argv) == STRUCTURE_ARGV:
            return _ok()  # the fake leaves a clean structure report
        assert synth_cli.flow is not None
        active = Path(synth_cli.flow.args.work_dir)
        seen.append((active, (active / ".git").exists(), _worktree_count(project)))
        rtl = (active / rtl_rel).read_text(encoding="utf-8")
        area = 6400.0 if "historical" in rtl else 8000.0
        cells = 100 if "historical" in rtl else 125
        return _ok(), _stat_files(area, cells)

    synth_cli.tool_output = run
    outcome = synth_cli.run("--baseline", revision, "--report-dir", str(project / "reports"))

    assert outcome.exit_code == EXIT_SUCCESS, outcome.report_text
    assert len(seen) == 2
    baseline_dir, has_git, wt_count = seen[0]
    assert baseline_dir.resolve().is_relative_to(temp_root.resolve())
    assert not has_git
    assert wt_count == 1
    report = _implementation(project / "reports/synth_lite.json")
    assert report["comparison"]["deltas"]["area_kge"]["delta_pct"] == pytest.approx(25.0, rel=0.05)
    assert (
        report["comparison"]["baseline"]["provenance"]["producer"]["source_revision"] == revision
    )
    assert (work_root_for(project, "synth", "lite", variant="baseline") / "run.log").is_file()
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
def test_synth_baseline_refuses_git_filter_before_build(
    synth_cli: SynthCli,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    attr_line: str,
    expected_cause: str,
) -> None:
    from tests.flows.test_baseline_worktree import _commit_attribute_repo, _isolate_tmpdir

    temp_root = _isolate_tmpdir(tmp_path, monkeypatch)
    project = tmp_path / "project"
    project.mkdir()
    head = _commit_attribute_repo(project, attr_line)
    synth_cli.project = project

    outcome = synth_cli.run("--baseline", head)

    assert outcome.exit_code == EXIT_ERROR
    assert "unsupported committed input transformation" in outcome.report_text
    assert expected_cause in outcome.report_text
    assert synth_cli.commands == []
    assert list(temp_root.iterdir()) == []


def _setup_synth_reuse_project(
    synth_cli: SynthCli, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, baseline_toml: str = ""
) -> tuple[Path, Path, str, list[Path]]:
    from tests.flows.baseline_reuse_helpers import (
        install_stub_tool_versions,
        make_versioned_baseline_project,
    )
    from tests.flows.test_baseline_worktree import _commit_all, _git, _isolate_tmpdir

    temp_root = _isolate_tmpdir(tmp_path, monkeypatch)
    install_stub_tool_versions(tmp_path, monkeypatch, {"yosys": "Yosys 0.45"})
    project, revision, rtl_rel = make_versioned_baseline_project(tmp_path)
    if baseline_toml:
        (project / ".booley/config/booley.toml").write_bytes(baseline_toml.encode("utf-8"))
        _commit_all(project, "baseline policy")
        revision = _git(project, "rev-parse", "HEAD")
    synth_cli.project = project
    monkeypatch.setenv("BOOLEY_DIR", str(project / ".booley"))
    runs: list[Path] = []

    def run(argv: list[str]) -> _Run:
        if tuple(argv) == STRUCTURE_ARGV:
            return _ok()  # the fake leaves a clean structure report
        assert synth_cli.flow is not None
        active = Path(synth_cli.flow.args.work_dir)
        runs.append(active)
        rtl = (active / rtl_rel).read_text(encoding="utf-8")
        area = 6400.0 if "historical" in rtl else 8000.0
        cells = 100 if "historical" in rtl else 125
        return _ok(), _stat_files(area, cells)

    synth_cli.tool_output = run
    return temp_root, project, revision, runs


@pytest.mark.parametrize("verdict", ["met", "unmet", "met-in-git-hook"])
def test_synth_baseline_reuses_stored_measurement_run(
    synth_cli: SynthCli, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, verdict: str
) -> None:
    from booley.measurement.run_document import Verdict
    from tests.flows.baseline_reuse_helpers import (
        baseline_payload_from_report,
        write_stored_baseline_run,
    )

    temp_root, project, revision, runs = _setup_synth_reuse_project(
        synth_cli, tmp_path, monkeypatch
    )
    if verdict == "met-in-git-hook":  # Git runs a hook with its own repository selected
        monkeypatch.setenv("GIT_DIR", str(repository(tmp_path / "foreign") / ".git"))
    (project / "f.txt").write_text("dirty\n", encoding="utf-8")
    fresh = synth_cli.run(
        "--baseline", revision, "--no-cache", "--report-dir", str(project / "fresh-reports")
    )
    assert fresh.exit_code == EXIT_SUCCESS, fresh.report_text
    assert len(runs) == 2
    fresh_report = _implementation(project / "fresh-reports/synth_lite.json")
    assert f"baseline: {revision[:7]} (fresh)" in fresh.report_text
    assert fresh_report["comparison"]["baseline_reused"] is False

    run_id = f"mrun-synth-{verdict}"
    write_stored_baseline_run(
        project,
        revision,
        flow="synth",
        target="lite",
        identity=fresh_report["comparison"]["baseline_target_identity"],
        payload=baseline_payload_from_report(fresh_report, flow="synth"),
        run_id=run_id,
        verdict=Verdict.UNMET if verdict == "unmet" else Verdict.MET,
    )

    runs.clear()
    dry = synth_cli.run("--baseline", revision, "--dry-run")
    assert dry.exit_code == EXIT_SUCCESS, dry.report_text
    assert len(dry.detail["work_units"]) == 1
    assert any(
        f"reused from Measurement Run {run_id}" in d for d in dry.detail["planning_disclosures"]
    )
    assert list(temp_root.iterdir()) == []

    reused = synth_cli.run("--baseline", revision, "--report-dir", str(project / "reused-reports"))
    assert reused.exit_code == EXIT_SUCCESS, reused.report_text
    assert len(runs) == 1
    assert runs[0].resolve() == project.resolve()
    assert list(temp_root.iterdir()) == []
    assert f"baseline: {revision[:7]} (reused from Measurement Run {run_id})" in reused.report_text

    reused_report = _implementation(project / "reused-reports/synth_lite.json")
    reused_baseline = reused_report["comparison"]["baseline"]["metrics"]
    assert (
        reused_baseline["area_kge"]
        == fresh_report["comparison"]["baseline"]["metrics"]["area_kge"]
    )
    assert (
        reused_report["comparison"]["deltas"]["area_kge"]["delta_pct"]
        == fresh_report["comparison"]["deltas"]["area_kge"]["delta_pct"]
    )
    comp = reused_report["comparison"]
    assert comp["baseline_reused"] is True
    assert comp["baseline_measurement_run_id"] == run_id


@pytest.mark.parametrize(
    "reason",
    [
        "no_cache",
        "cli_override",
        "errored_latest",
        "missing_payload",
        "toolchain_mismatch",
        "liberty_mismatch",
        "corrupt_store",
        "counts_only",
        "judged_counts_only",
        "no_waivers",
        "malformed_findings",
        "malformed_waivers",
    ],
)
def test_synth_baseline_falls_back_to_fresh_worktree(
    synth_cli: SynthCli, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reason: str
) -> None:
    from tests.flows.baseline_reuse_helpers import baseline_payload_from_report, seed_fallback_case

    _, project, revision, runs = _setup_synth_reuse_project(synth_cli, tmp_path, monkeypatch)
    seed = synth_cli.run(
        "--baseline", revision, "--no-cache", "--report-dir", str(project / "seed")
    )
    assert seed.exit_code == EXIT_SUCCESS, seed.report_text
    seed_report = _implementation(project / "seed/synth_lite.json")
    extra = seed_fallback_case(
        project,
        tmp_path,
        monkeypatch,
        commit=revision,
        flow="synth",
        target="lite",
        identity=seed_report["comparison"]["baseline_target_identity"],
        payload=baseline_payload_from_report(seed_report, flow="synth"),
        reason=reason,
    )
    runs.clear()
    outcome = synth_cli.run("--baseline", revision, *extra, "--report-dir", str(project / "check"))
    assert outcome.exit_code == EXIT_SUCCESS, outcome.report_text
    assert len(runs) == 2
    assert f"baseline: {revision[:7]} (fresh)" in outcome.report_text
    report = _implementation(project / "check/synth_lite.json")
    assert report["comparison"]["baseline_reused"] is False
    assert report["comparison"]["baseline_measurement_run_id"] is None


def test_screening_baseline_runs_logical_and_never_reuses_a_physical_baseline(
    synth_cli: SynthCli, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.flows.baseline_reuse_helpers import (
        baseline_payload_from_report,
        write_stored_baseline_run,
    )

    # As a loaded host's Vivado does: it answers one version probe and not the next (#8602).
    host_vivado = PathToolFake.install(tmp_path / "host", "vivado", monkeypatch)
    host_vivado.answer("-version", stdout="vivado v2025.2\n")
    host_vivado.answer("-version", returncode=1)
    _, project, revision, runs = _setup_synth_reuse_project(synth_cli, tmp_path, monkeypatch)
    seed = synth_cli.run(
        "--baseline", revision, "--no-cache", "--report-dir", str(project / "seed")
    )
    assert seed.exit_code == EXIT_SUCCESS, seed.report_text
    seed_report = _implementation(project / "seed/synth_lite.json")
    payload = baseline_payload_from_report(seed_report, flow="synth")
    payload["metrics"]["synth_mode"] = "physical"
    payload["metrics"]["area_source"] = "openroad_post_optimization"
    payload["status"]["completion"]["timing"] = True
    write_stored_baseline_run(
        project,
        revision,
        flow="synth",
        target="lite",
        identity=seed_report["comparison"]["baseline_target_identity"],
        payload=payload,
        run_id="mrun-synth-physical",
    )
    synth_cli.resolution.resolve = _resolving(
        lambda root: _with_synth_mode(_fake_synth_resolved(root), "physical")
    )
    dry = synth_cli.run("--baseline", revision, "--dry-run")
    assert any(
        "reused from Measurement Run mrun-synth-physical" in d
        for d in dry.detail["planning_disclosures"]
    ), dry.report_text

    runs.clear()
    synth_cli.commands.clear()
    outcome = synth_cli.run(
        "--baseline", revision, "--synth-mode", "logical", "--report-dir", str(project / "check")
    )

    assert outcome.exit_code == EXIT_SUCCESS, outcome.report_text
    assert len(runs) == 2
    assert f"baseline: {revision[:7]} (fresh)" in outcome.report_text
    report = _implementation(project / "check/synth_lite.json")
    assert report["comparison"]["baseline_reused"] is False
    assert report["comparison"]["baseline"]["metrics"]["synth_mode"] == "logical"
    assert report["metrics"]["synth_mode"] == "logical"
    assert not any(cmd[0] == "openroad" for cmd in synth_cli.commands)
    assert host_vivado.calls() == []


_REUSE_TOML = "[flows.synth]\nenabled = true\n"
_ICG_WAIVED = _waiver("icg_wrap", "latch")


@pytest.mark.parametrize(
    ("capture", "keep", "waivers", "passed"),
    [
        pytest.param(_SV2V_STRUCTURE, "icg_wrap/", _ICG_WAIVED, True, id="waived-latch"),
        pytest.param(_SV2V_STRUCTURE, "icg_wrap/", "", False, id="unwaived-latch"),
        pytest.param(
            _LOOPS_STRUCTURE, "u_g.", _waiver("gated", "comb_loop"), True, id="waived-loop"
        ),
        pytest.param(_LOOPS_STRUCTURE, "u_i0.", "", False, id="unwaived-loop"),
        pytest.param(_SV2V_STRUCTURE, "dead.", "", False, id="multi-driven"),
        pytest.param(
            _SV2V_STRUCTURE,
            "icg_wrap/",
            _ICG_WAIVED + _waiver("spare", "latch"),
            True,
            id="unused",
        ),
    ],
)
def test_stored_synth_baseline_matches_a_fresh_run(
    synth_cli: SynthCli,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capture: tuple[str, str],
    keep: str,
    waivers: str,
    passed: bool,
) -> None:
    from tests.flows import baseline_reuse_helpers as reuse

    _, project, revision, runs = _setup_synth_reuse_project(
        synth_cli, tmp_path, monkeypatch, _REUSE_TOML + waivers
    )
    # The candidate's own waivers must not judge the baseline.
    (project / ".booley/config/booley.toml").write_bytes(_REUSE_TOML.encode("utf-8"))
    structure = {"structure_dut.txt": _only_structure(capture, keep)}

    def run(argv: list[str]) -> _Run:
        if argv[-1] == "structure.ys":
            return _ok(), structure
        assert synth_cli.flow is not None
        runs.append(Path(synth_cli.flow.args.work_dir))
        return _ok(), _yosys_outputs("Chip area for top module dut: 36.176\n  8 - $_DLATCH_P_\n")

    synth_cli.configure_for_real(monkeypatch, tmp_path / "pdk")
    synth_cli.tool_output = run
    synth_cli.run("--baseline", revision, "--no-cache", "--report-dir", str(project / "seed"))
    seed = _implementation(project / "seed/synth_lite.json")
    payload = reuse.baseline_payload_from_report(seed, flow="synth")
    ident = seed["comparison"]["baseline_target_identity"]
    reuse.write_stored_baseline_run(
        project, revision, flow="synth", target="lite", identity=ident, payload=payload, run_id="r"
    )
    runs.clear()
    synth_cli.run("--baseline", revision, "--report-dir", str(project / "rerun"))
    rerun = _implementation(project / "rerun/synth_lite.json")
    assert (rerun["comparison"]["baseline_reused"], len(runs)) == (True, 1)
    fresh, reused = (r["comparison"]["baseline"] for r in (seed, rerun))
    assert fresh["status"]["passed"] is passed
    assert {**reused, "provenance": None} == {**fresh, "provenance": None}


def test_synth_baseline_old_layout_config_and_cores_refusal(
    synth_cli: SynthCli, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.flows.test_baseline_worktree import (
        _commit_all,
        _git,
        _isolate_tmpdir,
        _make_baseline_topology_project,
    )

    temp_root = _isolate_tmpdir(tmp_path, monkeypatch)
    project, _, _ = _make_baseline_topology_project(tmp_path, "plain")
    (project / ".booley/config/booley.toml").unlink()
    (project / ".booley/config").rmdir()
    (project / ".booley/booley.toml").write_bytes((_REUSE_TOML + _ICG_WAIVED).encode("utf-8"))
    _git(project, "add", "-f", ".booley/booley.toml")
    _commit_all(project, "old waived")
    old_waived = _git(project, "rev-parse", "HEAD")
    (project / ".booley/booley.toml").write_bytes(_REUSE_TOML.encode("utf-8"))
    _commit_all(project, "old unwaived")
    old_unwaived = _git(project, "rev-parse", "HEAD")
    (project / ".booley/cores").mkdir()
    (project / ".booley/cores/top.core").write_bytes(b"CAPI=2:\nname: x:ip:top:1\n")
    _git(project, "add", "-f", ".booley/cores/top.core")
    _commit_all(project, "old with cores")
    old_cores = _git(project, "rev-parse", "HEAD")
    _git(project, "rm", "-q", "-rf", ".booley")
    (project / ".booley/config").mkdir(parents=True)
    (project / ".booley/config/booley.toml").write_bytes(_REUSE_TOML.encode("utf-8"))
    _git(project, "add", "-f", ".booley/config/booley.toml")
    _commit_all(project, "migrated")

    synth_cli.project = project
    monkeypatch.setenv("BOOLEY_DIR", str(project / ".booley"))
    synth_cli.configure_for_real(monkeypatch, tmp_path / "pdk")
    structure = {"structure_dut.txt": _only_structure(_SV2V_STRUCTURE, "icg_wrap/")}
    synth_cli.tool_output = lambda argv: (
        (_ok(), structure)
        if argv[-1] == "structure.ys"
        else (_ok(), _yosys_outputs("Chip area for top module dut: 36.176\n  8 - $_DLATCH_P_\n"))
    )

    for rev, today_toml, expect_base, expect_cand, tag in (
        (old_waived, _REUSE_TOML, True, False, "old-waives"),
        (old_unwaived, _REUSE_TOML + _ICG_WAIVED, False, True, "today-waives"),
    ):
        (project / ".booley/config/booley.toml").write_bytes(today_toml.encode("utf-8"))
        out = synth_cli.run("--baseline", rev, "--no-cache", "--report-dir", str(project / tag))
        assert out.exit_code == (EXIT_SUCCESS if expect_cand else EXIT_FAILURE), out.report_text
        report = _implementation(project / tag / "synth_lite.json")
        assert report["comparison"]["baseline"]["status"]["passed"] is expect_base
        assert report["status"]["passed"] is expect_cand

    synth_cli.commands.clear()
    refused = synth_cli.run("--baseline", old_cores)
    assert refused.exit_code == EXIT_ERROR
    assert old_cores[:12] in refused.report_text and "after the move" in refused.report_text
    assert synth_cli.commands == [] and list(temp_root.iterdir()) == []
