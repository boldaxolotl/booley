from __future__ import annotations

import json
import os
import re
import shlex
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from booley.flows import job_resources
from booley.flows.base import SubprocessResult
from booley.flows.sim import verilator_coverage_execution
from booley.flows.sim.adapter_transport import (
    AdapterResult,
    AdapterTestResult,
    AdapterTraceResult,
    AdapterTransportIdentity,
    partial_result_identity,
    write_adapter_result,
)
from booley.flows.sim.build import PreparedSimulationBuild
from booley.flows.sim.build_session import SimulationBuildSlotError
from booley.flows.sim.execution import engine
from booley.flows.sim.execution.contract import PreSimEvidence, SimulationOptions
from booley.flows.sim.flow import SimRequest, SimulateFlow
from booley.flows.sim.record.checkpoint import recover_simulation_checkpoint
from booley.flows.sim.record.coverage_execution import _coverage_observation
from booley.flows.sim.verilator_coverage import (
    PINNED_VERILATOR,
    VERILATOR_COVERAGE_INSTRUMENTATION,
    CoverageCollectionRequest,
    CoverageTarget,
    SelectedCoverageRun,
    SimulationBuildRequest,
    SimulationBuildResult,
    SimulationBuildVariant,
    SimulationCommandRequest,
    SimulationRunRequest,
    collect,
)
from booley.flows.sim.verilator_coverage_execution import (
    VerilatorCoverageExecution,
    collect_target_coverage,
    prepare_coverage_collection,
)
from booley.flows.target_test_plan_loading import load_target_test_plan
from booley.fusesoc.target_setup import ResolvedFile
from booley.runtime import resource_history
from booley.runtime.sandbox_apply import UNKNOWN_SANDBOX_STEPS
from booley.targets.catalog import TargetCatalog
from tests.canned_process_support import canned_command, measured_flow
from tests.flows.sim.test_verilator_coverage_collector import _HEADER as _COV_HEADER
from tests.flows.sim.test_verilator_coverage_collector import _native_entry, _PresenceExecution


def _pre_sim_config(root: Path, text: str) -> None:
    """Write the project's `.booley/booley.toml`."""
    config = root / ".booley"
    (config / "config").mkdir(parents=True, exist_ok=True)
    (config / "config" / "booley.toml").write_text(text, encoding="utf-8")


def _build_coverage(
    execution: VerilatorCoverageExecution, target: CoverageTarget
) -> SimulationBuildResult:
    return execution.build(
        SimulationBuildRequest(
            target,
            SimulationBuildVariant(trace=False, coverage=True),
            VERILATOR_COVERAGE_INSTRUMENTATION,
        )
    )


@contextmanager
def _built_coverage(
    execution: VerilatorCoverageExecution, target: CoverageTarget
) -> Iterator[SimulationBuildResult]:
    """Build and keep the build lease, as every caller that runs unbound does."""
    with execution.retaining_build_lease():
        yield _build_coverage(execution, target)


def _write_target(root: Path, *, custom_main: bool = False) -> None:
    hooks = "          custom_main_hooks: [start_hook, write_hook]\n" if custom_main else ""
    main = "      - tb/main.cpp: {file_type: cppSource, tags: [tb]}\n" if custom_main else ""
    (root / "rtl").mkdir(parents=True)
    (root / "tb").mkdir()
    (root / "rtl" / "counter.sv").write_text("module counter; endmodule\n")
    (root / "tb" / "counter_tb.sv").write_text("module counter_tb; endmodule\n")
    if custom_main:
        (root / "tb" / "main.cpp").write_text("int main() { return 0; }\n")
    (root / "counter.core").write_text(
        "CAPI=2:\n"
        "name: acme:demo:counter:1\n"
        "filesets:\n"
        "  rtl:\n"
        "    files:\n"
        "      - rtl/counter.sv: {file_type: systemVerilogSource}\n"
        "  tb:\n"
        "    files:\n"
        "      - tb/counter_tb.sv: {file_type: systemVerilogSource}\n"
        f"{main}"
        "    tags: [tb]\n"
        "targets:\n"
        "  sim:\n"
        "    flow: sim\n"
        "    default_tool: verilator\n"
        "    flow_options:\n"
        "      tool: verilator\n"
        "      booley:\n"
        "        coverage:\n"
        f"          reset_included: {str(not custom_main).lower()}\n"
        f"{hooks}"
        "    filesets: [rtl, tb]\n"
        "    toplevel: counter_tb\n",
        encoding="utf-8",
    )


def test_prepare_collection_projects_resolved_sources_and_custom_main_recipe(
    tmp_path: Path,
) -> None:
    _write_target(tmp_path, custom_main=True)
    handle = TargetCatalog.build(tmp_path).select("sim", for_flow="sim")

    request = prepare_coverage_collection(
        handle, selected_tests=("wrap",), artifact_root=tmp_path / "coverage", trace=True
    )

    assert request.target.identity == handle.identity
    assert request.target.harness == "custom_main"
    assert request.target.custom_main_hooks == ("start_hook", "write_hook")
    assert request.reset_included is False
    assert request.trace is True
    assert [(source.path, source.kind) for source in request.target.sources] == [
        ("rtl/counter.sv", "rtl"),
        ("tb/counter_tb.sv", "testbench"),
    ]


def test_prepare_collection_defaults_to_reset_inclusive_coverage(tmp_path: Path) -> None:
    _write_target(tmp_path)
    core = tmp_path / "counter.core"
    core.write_text(
        core.read_text().replace(
            "      booley:\n        coverage:\n          reset_included: true\n", ""
        )
    )
    handle = TargetCatalog.build(tmp_path).select("sim", for_flow="sim")

    request = prepare_coverage_collection(
        handle, selected_tests=("reset",), artifact_root=tmp_path / "coverage"
    )

    assert request.reset_included is True


def test_prepare_collection_rejects_invalid_inherited_coverage_recipe(tmp_path: Path) -> None:
    _write_target(tmp_path)
    core = tmp_path / "counter.core"
    core.write_text(
        core.read_text()
        .replace(
            "targets:\n  sim:\n",
            "targets:\n"
            "  defaults: &defaults\n"
            "    flow_options:\n"
            "      booley:\n"
            '        coverage: {reset_included: "false"}\n'
            "  sim:\n"
            "    <<: *defaults\n",
        )
        .replace(
            "    flow_options:\n"
            "      tool: verilator\n"
            "      booley:\n"
            "        coverage:\n"
            "          reset_included: true\n",
            "    flow_options: {tool: verilator}\n",
        )
    )
    handle = TargetCatalog.build(tmp_path).select("sim", for_flow="sim")

    with pytest.raises(
        ValueError,
        match=r"targets\.sim\.flow_options\.booley\.coverage\.reset_included "
        r"must be a boolean",
    ):
        prepare_coverage_collection(
            handle, selected_tests=("reset",), artifact_root=tmp_path / "coverage"
        )


def test_execution_uses_simulation_build_and_authenticated_run_adapters(
    tmp_path: Path, monkeypatch
) -> None:
    execution, target, raw_path, captured = _execution_fixture(tmp_path, monkeypatch)
    with _built_coverage(execution, target) as build:
        run = execution.run(_run_request(target, raw_path))

        assert build.success is True
        assert build.collector == PINNED_VERILATOR
        assert captured["prepare"]["variant"] == "coverage"
        assert "g" in captured["prepare"]["build_root"].parts
        patch = captured["prepare"]["option_patch"]
        assert patch is not None, "a coverage build resolves the authored Target with a patch"
        switches = VERILATOR_COVERAGE_INSTRUMENTATION
        assert patch.add_options["verilator_options"] == switches
        assert patch.remove_options["verilator_options"] == ("--coverage", *switches)
        assert captured["work"].plusargs[-1] == f"+verilator+coverage+file+{raw_path}"
        assert "BOOLEY_COVERAGE_RUN_ID=run:001:wrap" in captured["run_script"]
        assert run.verdict == "pass"


_VARIANT_TESTS_TOML = (
    '[sim]\ntests = ["wrap"]\n\n[sim.variants.wrap]\ndefault = "short"\nshort = []\n'
    'soak = { args = ["+iters=9"], env = { SOAK = "1" } }\n'
)


def _declare_variants(root: Path) -> None:
    data = root / ".booley"
    (data / "config").mkdir(parents=True, exist_ok=True)
    (data / "config" / "tests.toml").write_text(_VARIANT_TESTS_TOML, encoding="utf-8")


def test_execution_launches_the_test_run_with_its_variant_and_seed(
    tmp_path: Path, monkeypatch
) -> None:
    _declare_variants(tmp_path)
    execution, target, raw_path, captured = _execution_fixture(tmp_path, monkeypatch)
    run = load_target_test_plan(tmp_path, "sim", identity="sim", adapter="verilator").run(
        "wrap", "soak", 7
    )
    with _built_coverage(execution, target):
        result = execution.run(
            replace(_run_request(target, raw_path), test=SelectedCoverageRun("wrap", run))
        )

        assert result.verdict == "pass"
        # select, then the Variant's arguments, then the seed, then coverage's own.
        # (The shared launch path stores its own plusargs without their ``+``.)
        assert captured["work"].plusargs[-3:] == (
            "iters=9",
            "verilator+seed+7",
            f"+verilator+coverage+file+{raw_path}",
        )
        assert captured["work"].test_runs == (run,)
        assert "export SOAK=1\n" in captured["run_script"]


def test_coverage_run_labels_its_test_variant_and_source_bytes(
    tmp_path: Path, monkeypatch
) -> None:
    _declare_variants(tmp_path)
    sources = tuple(
        ResolvedFile(str(tmp_path / name), "systemVerilogSource")
        for name in ("rtl/counter.sv", "tb/counter_tb.sv")
    )
    execution, target, raw_path, _captured = _execution_fixture(
        tmp_path, monkeypatch, files=sources
    )
    expected_bytes = sum(
        (tmp_path / name).stat().st_size for name in ("rtl/counter.sv", "tb/counter_tb.sv")
    )
    run = load_target_test_plan(tmp_path, "sim", identity="sim", adapter="verilator").run(
        "wrap", "soak", 7
    )
    labels: dict[str, job_resources.ResourceLabel | None] = {}
    invoke = execution._invoke

    def spy(command, *, timeout, cwd=None):
        text = " ".join(command)
        for marker, name in (("BOOLEY_BUILD_STAGE", "build"), ("BOOLEY_COVERAGE_RUN_ID", "run")):
            if marker in text:
                labels[name] = job_resources.current_label()
        return invoke(command, timeout=timeout)

    execution._invoke = spy
    job_resources.clear_label()
    with _built_coverage(execution, target):
        result = execution.run(
            replace(_run_request(target, raw_path), test=SelectedCoverageRun("wrap", run))
        )
        job_resources.clear_label()

        assert result.verdict == "pass"
        # The Test Variant is named; the seed is not.
        assert labels["run"].tests == ("wrap+soak",)
        assert labels["build"] == job_resources.ResourceLabel(
            "sim", "sim_build", source_bytes=expected_bytes
        )
        assert labels["run"] == job_resources.ResourceLabel(
            "sim", "sim_run", ("wrap+soak",), source_bytes=expected_bytes
        )
        assert expected_bytes > 0


def test_prepare_collection_gives_every_selected_test_its_default_test_run(tmp_path: Path) -> None:
    _write_target(tmp_path)
    _declare_variants(tmp_path)
    handle = TargetCatalog.build(tmp_path).select("sim", for_flow="sim")

    request = prepare_coverage_collection(
        handle, selected_tests=("wrap",), artifact_root=tmp_path / "coverage"
    )

    assert [item.run_name for item in request.selected_tests] == ["wrap+short@1"]


def test_prepare_collection_keeps_several_test_runs_of_one_test(tmp_path: Path) -> None:
    _write_target(tmp_path)
    _declare_variants(tmp_path)
    handle = TargetCatalog.build(tmp_path).select("sim", for_flow="sim")
    plan = load_target_test_plan(tmp_path, "sim", identity="sim", adapter="verilator")
    runs = (plan.run("wrap", "soak", 7), plan.run("wrap"))

    request = prepare_coverage_collection(
        handle, selected_tests=("wrap",), artifact_root=tmp_path / "coverage", test_runs=runs
    )

    assert [(item.name, item.run) for item in request.selected_tests] == [
        ("wrap", runs[0]),
        ("wrap", runs[1]),
    ]
    with pytest.raises(ValueError, match="distinct runs of exactly the selected Tests"):
        prepare_coverage_collection(
            handle,
            selected_tests=("wrap",),
            artifact_root=tmp_path / "coverage",
            test_runs=(runs[0], runs[0]),
        )
    with pytest.raises(ValueError, match="distinct runs of exactly the selected Tests"):
        prepare_coverage_collection(
            handle, selected_tests=("reset",), artifact_root=tmp_path / "coverage", test_runs=runs
        )


def test_coverage_runs_pre_sim_commands_before_the_adapter(tmp_path: Path, monkeypatch) -> None:
    marker = tmp_path / "pre-sim.txt"
    staged = tmp_path / "staged-input.txt"
    staged.write_text("stale", encoding="utf-8")
    _pre_sim_config(
        tmp_path,
        "[flows.sim]\n"
        'pre_run_commands = [\'printf "%s\\n%s\\n%s\\n%s\\n%s" '
        '"$BOOLEY_TEST_NAME" "$BOOLEY_TEST_NAMES" "$BOOLEY_TARGET" '
        '"$BOOLEY_RUN_CWD" "${BOOLEY_BUILD_ROOT-unset}" > pre-sim.txt\', '
        '\'printf "%s" "$BOOLEY_TEST_NAME" > staged-input.txt\']\n',
    )
    execution, target, raw_path, captured = _execution_fixture(tmp_path, monkeypatch)
    captured["staged_input_path"] = staged
    with _built_coverage(execution, target) as built:
        assert built.success

        result = execution.run(_run_request(target, raw_path))

        assert result.verdict == "pass"
        lines = marker.read_text(encoding="utf-8").splitlines()
        assert lines[:3] == ["wrap", "wrap", "sim"]
        assert lines[4:] == ["unset"]
        run_cwd = Path(lines[3]).resolve()
        assert run_cwd == tmp_path.resolve() or run_cwd.is_relative_to(
            (tmp_path / ".booley" / "build" / "sim-runs").resolve()
        )
        assert captured["staged_values"] == ["wrap"]
        assert "run_script" in captured


def test_cocotb_coverage_runs_pre_sim_once_per_selected_test_process(
    tmp_path: Path, monkeypatch
) -> None:
    _pre_sim_config(
        tmp_path,
        "[flows.sim]\n"
        'pre_run_commands = [\'printf "%s\\n" "$BOOLEY_TEST_NAME" >> firings.txt\', '
        '\'printf "%s" "$BOOLEY_TEST_NAME" > staged-input.txt\']\n',
    )
    execution, target, raw_path, captured = _execution_fixture(tmp_path, monkeypatch, cocotb=True)
    staged = tmp_path / "staged-input.txt"
    staged.write_text("stale", encoding="utf-8")
    captured["staged_input_path"] = staged
    with _built_coverage(execution, target) as built:
        assert built.success

        for index, name in enumerate(("gap", "full"), start=1):
            request = replace(
                _run_request(target, raw_path),
                test=SelectedCoverageRun(name),
                run_id=f"run:{index:03d}:{name}",
            )
            assert execution.run(request).verdict == "pass"

        assert (tmp_path / "firings.txt").read_text(encoding="utf-8").splitlines() == [
            "gap",
            "full",
        ]
        assert len(captured["run_scripts"]) == 2
        assert captured["staged_values"] == ["gap", "full"]
        assert captured["work"].adapter == "cocotb"
        assert captured["work"].tests == ("full",)


def test_direct_collection_launches_each_test_under_its_build_lease(
    tmp_path: Path, monkeypatch
) -> None:
    execution, _target, _raw_path, _captured = _execution_fixture(tmp_path, monkeypatch)

    result = _collect_wrap(execution, tmp_path, monkeypatch)

    assert [run.simulation_verdict for run in result.runs] == ["pass"]
    assert [run.collection for run in result.runs] == ["included"]


def _collect_wrap(execution, tmp_path: Path, monkeypatch):
    monkeypatch.setattr(
        verilator_coverage_execution,
        "_PROVENANCE_PATH",
        tmp_path / "BOOLEY-SOURCE.txt",  # boundary: the host's Verilator provenance file
    )
    return collect_target_coverage(
        execution._handle,
        selected_tests=("wrap",),
        artifact_root=tmp_path / "coverage",
        invoke=execution._invoke,
        options=SimulationOptions(),
    )


def _bind_attempt(
    execution, tmp_path: Path, run_cwd: Path, before_launch=None
) -> tuple[Path, Path]:
    """Bind the execution to one attempt of the built image, where the build left it."""
    build_root, _artifacts = execution.authenticated_image()
    evidence_root = tmp_path / "attempt" / "execution-evidence"
    evidence_root.mkdir(parents=True)
    if run_cwd.is_absolute():  # a relative one would land in the working directory
        run_cwd.mkdir(parents=True, exist_ok=True)
    execution.bind_attempt(evidence_root, run_cwd, before_launch or (lambda: None))
    return build_root, evidence_root


def _build_entries(root: Path) -> dict[str, bytes]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def test_attempt_bound_coverage_launches_from_the_pinned_build_and_writes_evidence_outside_it(
    tmp_path: Path, monkeypatch
) -> None:
    _pre_sim_config(
        tmp_path,
        '[flows.sim]\npre_run_commands = [\'printf "%s" "$BOOLEY_RUN_CWD" > bound-cwd.txt\']\n',
    )
    observed: list[dict[str, object]] = []
    real_observe = engine.observe_stage

    def record_observation(*args, **kwargs):
        observed.append(kwargs)
        return real_observe(*args, **kwargs)

    # No public entry point reports where each launch observation puts its evidence.
    monkeypatch.setattr(engine, "observe_stage", record_observation)
    _patch_pre_move_launch(monkeypatch, "observe_stage", record_observation)
    execution, target, raw_path, captured = _execution_fixture(tmp_path, monkeypatch)
    with _built_coverage(execution, target) as built:
        assert built.success
        run_cwd = tmp_path / "attempt" / "run"
        build_root, evidence_root = _bind_attempt(execution, tmp_path, run_cwd)
        before = _build_entries(build_root)
        observed.clear()

        result = execution.run(_run_request(target, raw_path))

        assert result.verdict == "pass"
        assert (tmp_path / "bound-cwd.txt").read_text(encoding="utf-8") == str(run_cwd)
        work = captured["work"]
        assert (tmp_path / work.build_dir).resolve() == build_root.resolve()
        assert Path(work.work_dir) == evidence_root
        assert Path(work.adapter_result_path).parent == evidence_root
        assert _build_entries(build_root) == before
        assert [path.name for path in evidence_root.glob("*.json")] == [
            f"adapter-{work.attempt_token}.json"
        ]
        assert not list(tmp_path.rglob(".booley-coverage-adapter-*"))
        logs = [Path(item["log"].path) for item in observed if item.get("log") is not None]
        assert logs
        assert all(log.parent == evidence_root and log.name == "run.log" for log in logs)
        assert {item["evidence_root"] for item in observed if "evidence_root" in item} == {
            evidence_root
        }


class _BeforeLaunchError(Exception):
    """Raised by the before-launch callback; the execution must not catch it."""


def test_bound_run_calls_before_launch_after_pre_sim_and_before_launch(
    tmp_path: Path, monkeypatch
) -> None:
    build_holder: list[Path] = []
    stray = "touch {}"
    execution, target, raw_path, captured = _execution_fixture(tmp_path, monkeypatch)
    with _built_coverage(execution, target) as built:
        assert built.success

        def before_launch() -> None:
            if (build_holder[0] / "stray.so").exists():
                raise _BeforeLaunchError("stray.so")

        build_root, _evidence = _bind_attempt(
            execution, tmp_path, tmp_path / "attempt" / "run", before_launch
        )
        build_holder.append(build_root)
        monkeypatch.setattr(
            "booley.flows.sim.verilator_coverage_execution.resolve_pre_sim_commands",
            lambda _root: (stray.format(shlex.quote(str(build_root / "stray.so"))),),
        )

        with pytest.raises(_BeforeLaunchError, match=r"stray\.so"):
            execution.run(_run_request(target, raw_path))

        assert "run_script" not in captured


@pytest.mark.parametrize("attempt_bound", [False, True])
@pytest.mark.parametrize(
    "mutation",
    [
        pytest.param(
            "chmod",
            marks=pytest.mark.skipif(
                os.name == "nt", reason="Windows has no POSIX execute-bit contract"
            ),
        ),
        pytest.param(
            "symlink",
            marks=pytest.mark.skipif(
                os.name == "nt", reason="Windows CI does not grant symlink privileges"
            ),
        ),
        pytest.param(
            "rewrite-same-size",
            marks=pytest.mark.skipif(os.name == "nt", reason="POSIX shell redirection"),
        ),
        "delete",
        "no-commands",
    ],
)
def test_pre_sim_reauthenticates_direct_and_attempt_bound_images(
    tmp_path: Path, monkeypatch, attempt_bound: bool, mutation: str
) -> None:
    execution, target, raw_path, captured = _execution_fixture(tmp_path, monkeypatch)
    with _built_coverage(execution, target) as built:
        assert built.success
        _source_root, artifacts = execution.authenticated_image()
        image = artifacts[0]
        if attempt_bound:
            _bind_attempt(execution, tmp_path, tmp_path / "attempt" / "run")
        # The same number of bytes and the same mode; only the times and inode state tell.
        same_size = f"sleep 0.05 && printf 'COMPILED IMAGE' > {shlex.quote(str(image))}"
        assert len(image.read_bytes()) == len("COMPILED IMAGE")
        commands = {
            "rewrite-same-size": same_size,
            "chmod": f"chmod -x {shlex.quote(str(image))}",
            "symlink": (
                f"cp {shlex.quote(str(image))} {shlex.quote(str(image) + '.copy')} && "
                f"rm {shlex.quote(str(image))} && "
                f"ln -s {shlex.quote(str(image) + '.copy')} {shlex.quote(str(image))}"
            ),
            "delete": f"rm {shlex.quote(str(image))}",
        }
        monkeypatch.setattr(
            "booley.flows.sim.verilator_coverage_execution.resolve_pre_sim_commands",
            lambda _root: (commands[mutation],) if mutation in commands else (),
        )
        if mutation == "no-commands":
            image.unlink()
        result = execution.run(_run_request(target, raw_path))

        assert result.verdict == "inconclusive"
        assert result.infrastructure_error is True
        assert "coverage image" in result.output
        if mutation == "rewrite-same-size":
            assert "changed during Pre-Sim Commands" in result.output
        assert "run_script" not in captured


def test_bound_run_still_launches_after_the_build_lease_ends(tmp_path: Path, monkeypatch) -> None:
    source = "src/acme_demo_counter_1/rtl/counter.sv"
    execution, target, raw_path, captured = _execution_fixture(
        tmp_path, monkeypatch, files=(ResolvedFile(source, "systemVerilogSource"),)
    )
    holder = tmp_path / "pin-holder"
    holder.mkdir()
    with execution.retaining_build_lease():
        built = _build_coverage(execution, target)
        assert built.success
        generation = captured["prepare"]["build_root"]
        (generation / source).parent.mkdir(parents=True)
        (generation / source).write_bytes(b"module counter; endmodule\n")
        execution.pin_generation(holder)
        _bind_attempt(execution, tmp_path, tmp_path / "attempt" / "run")

    # The pin keeps the generation, and a launch hashes none of its files.
    assert generation.is_dir()
    read_opens: list[Path] = []
    real_open = Path.open

    def spy_open(self: Path, mode: str = "r", *args: object, **kwargs: object) -> object:
        if "r" in mode and not set(mode) & set("wax"):
            read_opens.append(self.resolve())
        return real_open(self, mode, *args, **kwargs)

    with monkeypatch.context() as spy:
        spy.setattr(Path, "open", spy_open)
        verdicts = [execution.run(_run_request(target, raw_path)).verdict for _ in range(2)]

    assert verdicts == ["pass", "pass"]
    assert [(tmp_path / work.build_dir).resolve() for work in captured["launched"]] == [
        generation.resolve()
    ] * 2
    assert [path for path in read_opens if generation.resolve() in path.parents] == []


@pytest.mark.skipif(os.name == "nt", reason="chmod mutation is POSIX-specific")
def test_protected_surface_change_takes_priority_over_hook_failure(
    tmp_path: Path, monkeypatch
) -> None:
    execution, target, raw_path, captured = _execution_fixture(tmp_path, monkeypatch)
    with _built_coverage(execution, target) as built:
        assert built.success
        _source_root, artifacts = execution.authenticated_image()
        command = f"chmod -x {shlex.quote(str(artifacts[0]))}; false"
        monkeypatch.setattr(
            "booley.flows.sim.verilator_coverage_execution.resolve_pre_sim_commands",
            lambda _root: (command,),
        )

        result = execution.run(_run_request(target, raw_path))

        assert result.verdict == "inconclusive"
        assert result.infrastructure_error is True
        assert result.pre_sim is not None and result.pre_sim.status == "failed"
        assert "coverage image" in result.output
        assert "run_script" not in captured


@pytest.mark.parametrize("status", ["failed", "timed_out"])
def test_pre_sim_failure_skips_the_coverage_adapter(
    tmp_path: Path, monkeypatch, status: str
) -> None:
    execution, target, raw_path, captured = _execution_fixture(tmp_path, monkeypatch)
    with _built_coverage(execution, target) as built:
        assert built.success
        monkeypatch.setattr(
            "booley.flows.sim.verilator_coverage_execution.run_pre_sim_commands",
            lambda *_args, **_kwargs: PreSimEvidence(
                ("prepare",), ("wrap",), status, 0.1, "staging failed"
            ),
        )

        result = execution.run(_run_request(target, raw_path))

        assert result.verdict == "elab_error"
        assert result.pre_sim is not None
        assert result.pre_sim.status == status
        assert result.infrastructure_error is False
        assert "staging failed" in result.output
        assert "run_script" not in captured


def test_pre_sim_missing_executable_is_an_infrastructure_error(
    tmp_path: Path, monkeypatch
) -> None:
    _pre_sim_config(
        tmp_path, "[flows.sim]\npre_run_commands = ['booley-command-that-does-not-exist']\n"
    )
    execution, target, raw_path, captured = _execution_fixture(tmp_path, monkeypatch)
    with _built_coverage(execution, target) as built:
        assert built.success

        result = execution.run(_run_request(target, raw_path))

        assert result.verdict == "elab_error"
        assert result.pre_sim is not None
        assert result.pre_sim.status == "spawn_error"
        assert result.infrastructure_error is True
        assert "booley-command-that-does-not-exist" in result.output
        assert "run_script" not in captured


@pytest.mark.parametrize(
    "surface",
    [
        pytest.param(
            "image",
            marks=pytest.mark.skipif(
                os.name == "nt", reason="find mutation command is POSIX-specific"
            ),
        ),
        pytest.param(
            "build_input",
            marks=pytest.mark.skipif(
                os.name == "nt", reason="find mutation command is POSIX-specific"
            ),
        ),
        "raw",
        "hook_evidence",
    ],
)
def test_pre_sim_cannot_mutate_authenticated_coverage_surfaces(
    tmp_path: Path, monkeypatch, surface: str
) -> None:
    raw_path = tmp_path / "artifacts" / "raw.dat"
    hook_path = tmp_path / "artifacts" / "hook.json"
    paths: dict[str, Path] = {"raw": raw_path, "hook_evidence": hook_path}
    generated = {"image": "Vcounter_tb", "build_input": "target.eda.yml"}
    # Scope find to .booley/build so it does not walk tmp_path while
    # JobResourceMonitor creates and renames .common.*.tmp into common/.
    build_dir = tmp_path / ".booley" / "build"
    command = (
        f"find {shlex.quote(str(build_dir))} -name {generated[surface]} -exec "
        "sh -c 'printf changed >> \"$1\"' _ {} \\;"
        if surface in generated
        else f"printf changed >> {shlex.quote(str(paths[surface]))}"
    )
    refused = {
        "image": "Simulation build input",
        "build_input": "Simulation build input",
        "raw": "native coverage database",
        "hook_evidence": "Coverage Window evidence",
    }[surface]
    _pre_sim_config(tmp_path, f"[flows.sim]\npre_run_commands = [{json.dumps(command)}]\n")
    execution, target, raw_path, captured = _execution_fixture(tmp_path, monkeypatch)
    with _built_coverage(execution, target) as built:
        assert built.success
        request = _run_request(target, raw_path)
        if surface == "hook_evidence":
            request = replace(request, hook_evidence_path=hook_path)

        result = execution.run(request)

        assert result.verdict == "inconclusive"
        assert f"{refused} changed during Pre-Sim Commands" in result.output
        assert result.pre_sim is not None
        assert result.pre_sim.status == "passed"
        assert "run_script" not in captured


@pytest.mark.parametrize(
    ("version_output", "provenance_revision", "fragments"),
    [
        pytest.param(
            "Verilator 5.050 2026-08-31 rev UNKNOWN.REV\n",
            None,
            (
                "Verilator 5.050 is not the pinned coverage collector "
                f"(expected __PIN__); "
                f"recreate the Sandbox on a rebuilt Sandbox Image: {UNKNOWN_SANDBOX_STEPS}",
            ),
            id="unpinned",
        ),
        pytest.param(
            "unexpected output\n",
            None,
            (
                "Verilator coverage collector version could not be determined",
                "expected __PIN__",
                UNKNOWN_SANDBOX_STEPS,
            ),
            id="undetermined",
        ),
        pytest.param(
            None,
            "0" * 40,
            (
                "Verilator coverage collector provenance does not match the pinned collector",
                "expected __PIN__",
            ),
            id="provenance-mismatch",
        ),
    ],
)
def test_build_reports_collector_version_and_provenance_problems(
    tmp_path: Path,
    monkeypatch,
    version_output: str | None,
    provenance_revision: str | None,
    fragments: tuple[str, ...],
) -> None:
    execution, target, _raw_path, captured = _execution_fixture(tmp_path, monkeypatch)
    if version_output is not None:
        captured["version"] = SubprocessResult(returncode=0, stdout=version_output)
    if provenance_revision is not None:
        (tmp_path / "BOOLEY-SOURCE.txt").write_text(
            f"release={PINNED_VERILATOR.tag}\nsource_revision={provenance_revision}\n",
            encoding="utf-8",
        )

    build = _build_coverage(execution, target)

    assert build.success is False
    assert "prepare" not in captured  # the collector is checked before any build
    pin = f"{PINNED_VERILATOR.tag} @ {PINNED_VERILATOR.commit}"
    for fragment in fragments:
        assert fragment.replace("__PIN__", pin) in build.output
    if version_output is not None and "UNKNOWN.REV" in version_output:
        assert "(booley session refresh)" not in build.output


def _patch_pre_move_launch(monkeypatch, name: str, value) -> None:
    """Repeat an engine launch fake in the coverage module.

    This lets these exact tests run against the coverage adapter's own launch,
    from before it moved onto the engine's, for the regression definition of
    that move. On the current adapter it only sets an inert attribute and may be
    removed once that definition is no longer needed.
    """
    monkeypatch.setattr(verilator_coverage_execution, name, value, raising=False)


def _execution_fixture(
    tmp_path: Path,
    monkeypatch,
    *,
    cocotb: bool = False,
    options: SimulationOptions | None = None,
    files: tuple[ResolvedFile, ...] = (),
):
    from tests.booley_checkouts_support import init_repo

    if not (tmp_path / ".git").exists():
        init_repo(tmp_path)
    _write_target(tmp_path)
    handle = TargetCatalog.build(tmp_path).select("sim", for_flow="sim")
    build_root = tmp_path / "build" / "coverage"
    build_root.mkdir(parents=True)
    provenance = tmp_path / "BOOLEY-SOURCE.txt"
    provenance.write_text(
        f"release={PINNED_VERILATOR.tag}\nsource_revision={PINNED_VERILATOR.commit}\n",
        encoding="utf-8",
    )
    prepared = PreparedSimulationBuild(
        target=handle.selector,
        target_identity=handle.identity,
        resolved=SimpleNamespace(
            name=handle.name,
            vlnv="acme:demo:counter:1",
            cocotb_module="test_counter" if cocotb else "",
            parameters={},
            files=files,
            build_root=build_root,
            edam_path=build_root / "target.eda.yml",
            flow_options={},
        ),
        work_root=build_root,
        build_root=build_root,
        eda_tool="verilator",
        toplevel="counter_tb",
        make_argv=("make",),
    )
    captured = {}
    captured["cocotb"] = cocotb
    raw_path = tmp_path / "artifacts" / "raw.dat"
    monkeypatch.setattr(
        "booley.flows.sim.execution.engine.prepare_simulation_build",
        _fake_prepare(prepared, captured),
    )
    # No public entry point exposes the adapter work a launch renders into its command.
    fake_adapter = _fake_adapter(captured)
    monkeypatch.setattr(engine, "prepare_adapter_invocation", fake_adapter)
    _patch_pre_move_launch(monkeypatch, "prepare_adapter_invocation", fake_adapter)
    execution = VerilatorCoverageExecution(
        handle,
        invoke=_fake_invoke(captured),
        options=options or SimulationOptions(),
        provenance_path=provenance,
    )
    target = CoverageTarget(handle.identity, handle.selector, "counter_tb", "generated_main", ())
    return execution, target, raw_path, captured


def _fake_prepare(prepared, captured):
    def fake_prepare(*args, **kwargs):
        captured["prepare"] = kwargs
        root = kwargs["build_root"]
        root.mkdir(parents=True, exist_ok=True)
        edam = root / "target.eda.yml"
        cocotb = "flow_options:\n  cocotb_module: test_counter\n"
        edam.write_text(
            "cores: {}\nfiles: []\n" + (cocotb if prepared.resolved.cocotb_module else "")
        )
        resolved = SimpleNamespace(**{**vars(prepared.resolved), "edam_path": edam})
        return replace(prepared, resolved=resolved, work_root=root, build_root=root)

    return fake_prepare


def _fake_adapter(captured):
    def fake_adapter(work):
        captured["work"] = work
        return ["true"]

    return fake_adapter


def _fake_invoke(captured):
    def fake_invoke(command, *, timeout, cwd=None):
        captured.setdefault("timeouts", []).append((tuple(command), timeout))
        if command == ["verilator", "--version"]:
            return captured.get("version") or SubprocessResult(
                returncode=0,
                stdout=f"Verilator {PINNED_VERILATOR.tag.removeprefix('v')} 2026-09-05\n",
            )
        script = command[2]
        if "\nexec verilator_coverage " in script:
            # The collector's native merge, which no test here drives to success.
            return SubprocessResult(returncode=1)
        if "BOOLEY_BUILD_STAGE" in script:
            token = re.search(r"token=([0-9a-f]+)", script).group(1)
            image = captured["prepare"]["build_root"] / (
                "Vtop" if captured.get("cocotb") else "Vcounter_tb"
            )
            if not captured.get("no_image"):
                image.write_text("compiled image", encoding="utf-8")
                image.chmod(0o755)
            return SubprocessResult(
                returncode=0, stdout=f"BOOLEY_BUILD_STAGE token={token} rc=0 duration_ms=1\n"
            )
        _fake_simulator(captured, script)
        return captured.get("process") or SubprocessResult(
            returncode=0, stdout="[SIM_RESULT] PASSED\n"
        )

    return fake_invoke


def _fake_simulator(captured, script: str) -> None:
    """Write what one simulator process leaves: adapter result, waveform, hooks, raw file."""
    work = captured["work"]
    exports = _exports(script)
    verdict = "pass"
    staged_path = captured.get("staged_input_path")
    if staged_path is not None:
        staged_value = staged_path.read_text(encoding="utf-8")
        captured.setdefault("staged_values", []).append(staged_value)
        verdict = "pass" if staged_value == work.tests[0] else "fail"
    result = captured.get("result") or AdapterResult(
        passed=verdict == "pass",
        inconclusive=False,
        sva_errors=0,
        tests=work.tests,
        test_results=tuple(AdapterTestResult(name, verdict) for name in work.tests),
    )
    if captured.get("trace_file"):
        waveform = Path(work.adapter_result_path).parent / "trace.fst"
        waveform.write_bytes(b"waveform")
        result = replace(result, trace=AdapterTraceResult("ok", str(waveform)))
    if not captured.get("no_result"):
        identity = AdapterTransportIdentity(
            adapter=work.adapter,
            attempt_token=work.attempt_token,
            target_identity=work.target_identity,
            selected_tests=work.tests,
            result_path=Path(work.adapter_result_path),
        )
        if captured.get("partial"):
            identity = partial_result_identity(identity)
        write_adapter_result(identity, result)
    if "hook_events" in captured and "BOOLEY_COVERAGE_HOOK_EVIDENCE" in exports:
        document = {
            "$schema": "booley.coverage-hook/v1",
            "run_id": exports["BOOLEY_COVERAGE_RUN_ID"],
            "events": captured["hook_events"],
        }
        hooks = Path(exports["BOOLEY_COVERAGE_HOOK_EVIDENCE"])
        hooks.write_text(json.dumps(document), encoding="utf-8")
    prefix = "+verilator+coverage+file+"
    raw = next(
        (arg.removeprefix(prefix) for arg in work.plusargs if arg.startswith(prefix)),
        exports.get("BOOLEY_COVERAGE_FILE"),
    )
    if not captured.get("no_raw"):
        # Like Verilator, never create the raw file's parent directory.
        Path(raw).write_bytes(b"# SystemC::Coverage-3\n")
    captured["run_script"] = script
    captured.setdefault("run_scripts", []).append(script)
    captured.setdefault("launched", []).append(work)


def _exports(script: str) -> dict[str, str]:
    lines = (line for line in script.splitlines() if line.startswith("export "))
    return dict(shlex.split(line)[1].split("=", 1) for line in lines)


@pytest.mark.parametrize("case", ["pass", "failed-run", "missing-image"])
def test_coverage_record_outcomes_follow_the_flow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """A coverage build or Test Run records the Flow's verdict, not the exit alone (#4964)."""
    (tmp_path / ".booley").mkdir()
    monkeypatch.setenv("BOOLEY_DIR", str(tmp_path / ".booley"))
    execution, target, raw_path, captured = _execution_fixture(tmp_path, monkeypatch)
    flow = measured_flow(tmp_path)
    replayed = execution._invoke

    def measured(command, *, timeout, cwd=None):
        return flow._execute_boundary(
            canned_command(replayed(command, timeout=timeout)), timeout=timeout
        )

    execution._invoke = measured
    captured["no_image"] = case == "missing-image"
    if case == "failed-run":
        captured["result"] = AdapterResult(
            False, False, 0, ("wrap",), test_results=(AdapterTestResult("wrap", "fail"),)
        )

    with _built_coverage(execution, target) as build:
        run = execution.run(_run_request(target, raw_path)) if build.success else None

        assert build.success == (case != "missing-image")
        records = resource_history.load_records(tmp_path / ".booley")
        by_phase = {r["key"]["phase"]: (r["outcome"], r["returncode"]) for r in records}
        assert by_phase.get("sim_build") == (
            "exit_nonzero" if case == "missing-image" else "exit_zero",
            0,
        )
        if run is not None:
            assert by_phase["sim_run"] == (
                "exit_nonzero" if case == "failed-run" else "exit_zero",
                0,
            )


def test_coverage_build_run_and_identity_keep_distinct_budgets(
    tmp_path: Path, monkeypatch
) -> None:
    execution, target, raw_path, captured = _execution_fixture(
        tmp_path, monkeypatch, options=SimulationOptions(timeout_ms=5000, build_timeout_ms=7000)
    )

    with _built_coverage(execution, target) as built:
        assert built.success
        assert execution.run(_run_request(target, raw_path)).verdict == "pass"

        timeouts = captured["timeouts"]
        assert timeouts[0] == (("verilator", "--version"), 30)
        assert timeouts[1][1] == 7
        assert timeouts[2][1] == 95


def test_traced_coverage_run_deadline_adds_conversion_budget(tmp_path: Path, monkeypatch) -> None:
    execution, target, raw_path, captured = _execution_fixture(
        tmp_path,
        monkeypatch,
        options=SimulationOptions(timeout_ms=5000, build_timeout_ms=7000, trace=True),
    )

    with execution.retaining_build_lease():
        built = execution.build(
            SimulationBuildRequest(
                target,
                SimulationBuildVariant(trace=True, coverage=True),
                VERILATOR_COVERAGE_INSTRUMENTATION,
            )
        )
        assert built.success
        execution.run(replace(_run_request(target, raw_path), trace=True))

        # simulation timeout + default conversion budget (1800 s) + the fixed 90 s margin
        assert captured["timeouts"][2][1] == 5 + 1800 + 90


def _run_request(target: CoverageTarget, raw_path: Path) -> SimulationRunRequest:
    return SimulationRunRequest(
        target=target,
        test=SelectedCoverageRun("wrap"),
        run_id="run:001:wrap",
        raw_path=raw_path,
        hook_evidence_path=None,
        trace=False,
        argv_suffix=(f"+verilator+coverage+file+{raw_path}",),
        environment={"BOOLEY_COVERAGE_RUN_ID": "run:001:wrap"},
    )


@pytest.mark.parametrize(
    ("batch", "verdict"),
    [
        ("timeout", "pass"),
        ("timeout", "fail"),
        ("timeout", "timeout"),
        ("disk_budget", "pass"),
        ("disk_budget", "fail"),
    ],
)
def test_batch_abort_keeps_the_observed_per_test_verdict(
    tmp_path: Path, monkeypatch, batch: str, verdict: str
) -> None:
    execution, target, raw_path, captured = _execution_fixture(tmp_path, monkeypatch)
    detail = "coverage batch timed out"
    aborted = (
        {"detail": detail, "termination": "timeout", "failure_kind": "timeout"}
        if verdict == "timeout"
        else {}
    )
    with _built_coverage(execution, target) as built:
        assert built.success
        captured["result"] = AdapterResult(
            passed=False,
            inconclusive=False,
            sva_errors=0,
            tests=("wrap",),
            termination=batch,
            failure_kind="timeout" if batch == "timeout" else "infrastructure",
            detail=detail,
            test_results=(AdapterTestResult("wrap", verdict, **aborted),),
        )

        result = execution.run(_run_request(target, raw_path))

        assert result.verdict == verdict
        assert result.termination == ("timeout" if aborted else "completed")
        assert result.infrastructure_error is False

    collected = _collect_wrap(execution, tmp_path, monkeypatch)
    assert collected.runs[0].simulation_verdict == verdict
    if aborted:
        assert [finding.code for finding in collected.findings] == ["COV_SIMULATION_ABORTED"]
        assert collected.runs[0].attributes["termination"] == "timeout"
        assert detail in collected.findings[0].message
    else:
        assert collected.runs[0].collection == "included"
        assert not [f for f in collected.findings if f.pointer.startswith("/tests/runs/0")]


@pytest.mark.parametrize(
    ("output", "sentinel", "cycles"),
    [
        ("[SIM_CYCLES] wrap 42", "", 42),
        ("[SIM_CYCLES] 7", "", 7),
        ("[SIM_CYCLES] wrap nope", "", None),
        ("", "", None),
        ("CoreMark completed in: wrap 12", "CoreMark completed in:", 12),
    ],
    ids=["named", "unnamed", "malformed", "missing", "configured-sentinel"],
)
def test_coverage_run_reads_the_cycle_count_as_a_plain_run_does(
    tmp_path: Path, monkeypatch, output: str, sentinel: str, cycles: int | None
) -> None:
    if sentinel:
        data = tmp_path / ".booley"
        (data / "config").mkdir(parents=True, exist_ok=True)
        config = f'[flows.sim]\ncycle_sentinels = ["{sentinel}"]\n'
        (data / "config" / "booley.toml").write_text(config, encoding="utf-8")
    execution, target, raw_path, captured = _execution_fixture(tmp_path, monkeypatch)
    with _built_coverage(execution, target) as built:
        assert built.success
        stdout = f"[SIM_RESULT] PASSED\n{output}\n"
        captured["process"] = SubprocessResult(returncode=0, stdout=stdout)

        assert execution.run(_run_request(target, raw_path)).cycles == cycles


def test_coverage_run_reads_custom_sim_metrics_as_a_plain_run_does(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = tmp_path / ".booley"
    (data / "config").mkdir(parents=True, exist_ok=True)
    (data / "config" / "metrics.toml").write_text(
        "[sim_metrics.loop_cycles]\n"
        'better = "lower"\n'
        "[sim_metrics.ipc]\n"
        'better = "higher"\n'
        'sentinel = "IPC:"\n',
        encoding="utf-8",
        newline="\n",
    )
    execution, target, raw_path, captured = _execution_fixture(tmp_path, monkeypatch)
    with _built_coverage(execution, target) as built:
        assert built.success
        captured["process"] = SubprocessResult(
            returncode=0,
            stdout="[SIM_RESULT] PASSED\n[SIM_METRIC] wrap loop_cycles 55\nIPC: wrap 1.5\n",
        )
        result = execution.run(_run_request(target, raw_path))
    assert {name: (obs.status, obs.value) for name, obs in result.custom_metrics.items()} == {
        "loop_cycles": ("observed", 55),
        "ipc": ("observed", 1.5),
    }

    # Malformed metrics.toml during coverage build reports an infrastructure error, not elab_error.
    (data / "config" / "metrics.toml").write_text(
        '[sim_metrics.bad]\nbetter = "sideways"\n', encoding="utf-8", newline="\n"
    )
    with _built_coverage(execution, target) as bad_result:
        assert not bad_result.success
        assert bad_result.infrastructure_error
        assert "sim_metrics.bad" in bad_result.output


def test_timed_out_coverage_run_without_a_result_reads_the_cycle_count_as_a_plain_run_does(
    tmp_path: Path, monkeypatch
) -> None:
    execution, target, raw_path, captured = _execution_fixture(tmp_path, monkeypatch)
    with _built_coverage(execution, target) as built:
        assert built.success
        captured["no_result"] = True
        captured["process"] = SubprocessResult(
            returncode=-9, timed_out=True, stdout="[SIM_CYCLES] wrap 42\n"
        )

        result = execution.run(_run_request(target, raw_path))

    assert (result.verdict, result.termination, result.cycles) == ("timeout", "completed", 42)


@pytest.mark.parametrize("failure", ["lease-ended", "relative-run-cwd", "unauthenticated"])
def test_coverage_launch_failure_uses_the_ordinary_wording(
    tmp_path: Path, monkeypatch, failure: str
) -> None:
    execution, target, raw_path, captured = _execution_fixture(tmp_path, monkeypatch)
    expected = {
        "lease-ended": "ordinary Simulation build lease has ended",
        "relative-run-cwd": "bundle, evidence and run cwd must be absolute paths",
        "unauthenticated": "omits required per-test verdicts",
    }[failure]
    if failure == "lease-ended":
        assert _build_coverage(execution, target).success
        result = execution.run(_run_request(target, raw_path))
    else:
        captured["result"] = AdapterResult(False, True, 0, ("wrap",))
        with _built_coverage(execution, target):
            if failure == "relative-run-cwd":
                _bind_attempt(execution, tmp_path, Path("relative/run"))
            result = execution.run(_run_request(target, raw_path))

    assert (result.verdict, result.infrastructure_error) == ("inconclusive", True)
    assert expected in result.output
    assert not result.output.startswith(("coverage build", "coverage Target"))
    assert ("run_script" in captured) is (failure == "unauthenticated")


@pytest.mark.parametrize(
    "case",
    [{"result": AdapterResult(False, True, 0, ("wrap",))}, {"process": SubprocessResult(1)}],
    ids=["unauthenticated", "pass-contradicts-exit"],
)
def test_coverage_launch_failure_after_pre_sim_keeps_its_evidence(
    tmp_path: Path, monkeypatch, case: dict
) -> None:
    _pre_sim_config(tmp_path, "[flows.sim]\npre_run_commands = ['printf ok']\n")
    execution, target, raw_path, captured = _execution_fixture(tmp_path, monkeypatch)
    captured.update(case)
    with _built_coverage(execution, target) as built:
        assert built.success

        result = execution.run(_run_request(target, raw_path))

    assert (result.verdict, result.infrastructure_error) == ("inconclusive", True)
    assert result.pre_sim is not None
    assert result.pre_sim.status == "passed"


@pytest.mark.parametrize(
    "termination", ["disk_budget", "sim_time_stall", "trace_stall", "fatal_init"]
)
def test_coverage_infrastructure_guard_preserves_abort_evidence(
    tmp_path: Path, monkeypatch, termination: str
) -> None:
    execution, target, raw_path, captured = _execution_fixture(tmp_path, monkeypatch)
    with _built_coverage(execution, target) as built:
        assert built.success
        detail = f"coverage guard {termination} stopped the simulator"
        captured["result"] = AdapterResult(
            passed=False,
            inconclusive=False,
            sva_errors=0,
            tests=("wrap",),
            termination=termination,
            failure_kind="infrastructure",
            detail=detail,
            test_results=(
                AdapterTestResult(
                    "wrap",
                    "fail",
                    detail=detail,
                    termination=termination,
                    failure_kind="infrastructure",
                ),
            ),
        )

        result = execution.run(_run_request(target, raw_path))

        assert result.infrastructure_error is True
        assert result.verdict == "fail"
        assert result.termination == termination
        assert result.failure_kind == "infrastructure"
        assert result.simulator_returncode == 0
        assert detail in result.output
        # An infrastructure-guarded run stops the aggregate before it publishes observations,
        # so no Flow input reaches the observation mapping for this run result.
        observation = _coverage_observation(
            {
                "name": "wrap",
                "verdict": result.verdict,
                "termination": result.termination,
                "failure_kind": result.failure_kind,
                "error_tail": result.output,
            }
        )
        assert observation["execution"] == "aborted"
        assert observation["failure_class"] == "infrastructure"
        assert observation["functional"] == "not_observed"
        assert observation["assertions"] == "not_observed"
        assert observation["detail"]["termination"] == termination


@pytest.mark.parametrize("verdict", ["pass", "fail", "guard"])
def test_coverage_cleanup_failure_retains_authenticated_result(
    tmp_path: Path, monkeypatch, verdict: str
) -> None:
    from booley.flows.sim.execution.attempt import AdapterAttemptOutcome

    execution, target, raw_path, _captured = _execution_fixture(tmp_path, monkeypatch)
    with _built_coverage(execution, target) as built:
        assert built.success
        guarded = verdict == "guard"
        result = AdapterResult(
            verdict == "pass",
            False,
            0,
            ("wrap",),
            detail="primary diagnostic",
            termination="disk_budget" if guarded else "completed",
            failure_kind="infrastructure" if guarded else "",
            test_results=(
                AdapterTestResult(
                    "wrap",
                    "fail" if guarded else verdict,
                    detail="guard row diagnostic" if guarded else "",
                    termination="disk_budget" if guarded else "completed",
                    failure_kind="infrastructure" if guarded else "",
                ),
            ),
        )

        def cleanup_denied(_invoke, request):
            # execute_adapter_attempt leaves a result file for the launch to stat.
            write_adapter_result(request.identity, result)
            return AdapterAttemptOutcome(
                SubprocessResult(returncode=0), result, "partial cleanup denied", "cleanup"
            )

        # No public entry point can make the adapter's partial cleanup fail.
        monkeypatch.setattr(engine, "execute_adapter_attempt", cleanup_denied)
        _patch_pre_move_launch(monkeypatch, "execute_adapter_attempt", cleanup_denied)

        outcome = execution.run(_run_request(target, raw_path))

        assert outcome.verdict == ("fail" if guarded else verdict)
        assert outcome.termination == result.termination
        assert outcome.infrastructure_error is guarded
        # The ordinary output: nothing for a pass, else the run's tail, not the batch detail.
        assert (outcome.output == "") is (verdict == "pass")
        assert "primary diagnostic" not in outcome.output
        assert ("guard row diagnostic" in outcome.output) is guarded
        assert outcome.diagnostics[0].severity == "warning"
        assert outcome.diagnostics[0].code == "COV_ARTIFACT_PERSISTENCE_CLEANUP_FAILED"


@pytest.mark.parametrize("configured", ["runs/literal", "runs/{test}/{attempt}"])
def test_coverage_pre_sim_project_relative_hook_uses_project_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, configured: str
) -> None:
    from booley.flows.sim.record.run_directory import expand_run_directory

    (tmp_path / "hook.py").write_text(
        "import json, os\n"
        "print(json.dumps(dict(cwd=os.getcwd(), root=os.environ['BOOLEY_PROJECT_ROOT'], "
        "run=os.environ['BOOLEY_RUN_CWD'])))\n",
        encoding="utf-8",
    )
    _pre_sim_config(
        tmp_path,
        "[flows.sim]\nrun_cwd = "
        + json.dumps(configured)
        + "\npre_run_commands = "
        + json.dumps([shlex.quote(sys.executable) + " hook.py"])
        + "\n",
    )
    run = expand_run_directory(
        configured,
        project_root=tmp_path,
        simulation_record_id="record",
        target_key="sim",
        work_item_key="alpha",
        attempt_key="attempt",
    ).path
    run.mkdir(parents=True)
    execution, target, raw_path, captured = _execution_fixture(tmp_path, monkeypatch)
    with _built_coverage(execution, target) as built:
        assert built.success
        _bind_attempt(execution, tmp_path, run)
        result = execution.run(_run_request(target, raw_path))
        assert result.verdict == "pass"
        assert result.pre_sim is not None and result.pre_sim.status == "passed"
        hook = json.loads(result.pre_sim.stdout_tail)
        assert Path(hook["cwd"]).resolve() == tmp_path.resolve()
        assert Path(hook["root"]).resolve() == tmp_path.resolve()
        assert Path(hook["run"]).resolve() == run.resolve() != tmp_path.resolve()
        assert "run_script" in captured


@pytest.mark.parametrize("observed", [False, True])
@pytest.mark.parametrize("stage", ["build", "run"])
def test_coverage_log_failure_matches_the_plain_build_and_stays_advisory_at_run(
    tmp_path, monkeypatch, observed, stage
):
    from contextlib import nullcontext
    from unittest.mock import patch

    from booley.flows.sim.live_progress import LiveProgressSink, install_progress

    execution, target, raw, captured = _execution_fixture(tmp_path, monkeypatch)
    sink = LiveProgressSink(tmp_path / "progress.json", tmp_path, "coverage")
    full = patch("booley.flows.run_log.begin_run_log", side_effect=OSError("full"))
    with install_progress(sink) if observed else nullcontext():
        if stage == "build":
            # A plain build needs its preparation log, so a coverage build does too.
            with full, pytest.raises(OSError, match="full"):
                _build_coverage(execution, target)
        else:
            with _built_coverage(execution, target) as built, full:
                assert built.success
                assert execution.run(_run_request(target, raw)).verdict == "pass"
            assert raw.exists()
    assert captured["timeouts"]
    if observed:
        assert sink.error == "OSError: full"


_HARNESS_CASES = [
    pytest.param("generated_main", True, (), id="generated_main"),
    pytest.param("hdl_testbench", False, ("start",), id="hdl_testbench"),
    pytest.param("custom_main", True, ("start", "write"), id="custom_main"),
    pytest.param("cocotb", True, (), id="cocotb"),
]


@pytest.mark.parametrize(("harness", "reset_included", "events"), _HARNESS_CASES)
def test_each_harness_launches_one_process_per_test_run(
    tmp_path: Path, monkeypatch, harness: str, reset_included: bool, events: tuple[str, ...]
) -> None:
    _declare_variants(tmp_path)
    cocotb = harness == "cocotb"
    if cocotb:
        # A Cocotb Target's Test Variants carry environment only.
        toml = _VARIANT_TESTS_TOML.replace('args = ["+iters=9"], ', "")
        (tmp_path / ".booley" / "config" / "tests.toml").write_text(toml, encoding="utf-8")
    execution, base, _raw_path, captured = _execution_fixture(tmp_path, monkeypatch, cocotb=cocotb)
    captured["hook_events"] = [
        {"hook": name, "sequence": number, "success": True}
        for number, name in enumerate(events, start=1)
    ]
    adapter = "cocotb" if cocotb else "verilator"
    plan = load_target_test_plan(tmp_path, "sim", identity="sim", adapter=adapter)
    runs = (plan.run("wrap", "short"), plan.run("wrap", "soak"))
    request = CoverageCollectionRequest(
        target=replace(
            base,
            harness=harness,
            custom_main_hooks=("write_hook",) if harness == "custom_main" else (),
        ),
        selected_tests=tuple(SelectedCoverageRun("wrap", run) for run in runs),
        artifact_root=tmp_path / "coverage",
        reset_included=reset_included,
    )

    with execution.retaining_build_lease():
        result = collect(request, execution)

    assert len(captured["run_scripts"]) == 2
    assert [work.tests for work in captured["launched"]] == [("wrap",), ("wrap",)]
    names = [f"{number:03d}-{run.name}" for number, run in enumerate(runs, start=1)]
    raw_paths = [tmp_path / "coverage" / "native" / "raw" / f"{name}.dat" for name in names]
    _assert_coverage_destinations(captured, raw_paths, harness, hooks_expected=bool(events))
    assert [run.collection for run in result.runs] == ["included", "included"]
    paths = [item.path for item in result.artifacts if item.kind == "raw_native"]
    assert [path for path in paths if path.startswith("native/raw/")] == [
        f"native/raw/{name}.dat" for name in names
    ]
    hooks = ("artifact:hook:001", "artifact:hook:002") if events else ()
    assert result.coverage_window.hook_artifacts == hooks


def _assert_coverage_destinations(
    captured, raw_paths: list[Path], harness: str, *, hooks_expected: bool
) -> None:
    """Each launch names its own raw coverage file the way its harness reads it."""
    for script, work, raw in zip(
        captured["run_scripts"], captured["launched"], raw_paths, strict=True
    ):
        exports = _exports(script)
        plusargs = [arg for arg in work.plusargs if arg.startswith("+verilator+coverage")]
        if harness == "custom_main":
            assert plusargs == []
            assert Path(exports["BOOLEY_COVERAGE_FILE"]) == raw
        else:
            assert plusargs == [f"+verilator+coverage+file+{raw}"]
            assert "BOOLEY_COVERAGE_FILE" not in exports
        assert ("BOOLEY_COVERAGE_HOOK_EVIDENCE" in exports) == hooks_expected


def _row(verdict: str, **fields) -> AdapterResult:
    """A one-Test adapter result whose row carries the given abort evidence, if any."""
    return AdapterResult(
        passed=verdict == "pass",
        inconclusive=False,
        sva_errors=0,
        tests=("wrap",),
        test_results=(AdapterTestResult("wrap", verdict, **fields),),
        **fields,
    )


_ABORTED = "collector_error"
_OUTCOME_CASES = [
    pytest.param({}, ("pass", "included"), [], id="pass"),
    pytest.param({"result": _row("fail")}, ("fail", "included"), [], id="fail"),
    pytest.param(
        {"result": _row("timeout", detail="t", termination="timeout", failure_kind="timeout")},
        ("timeout", _ABORTED),
        ["COV_SIMULATION_ABORTED"],
        id="timeout",
    ),
    pytest.param(
        {
            "result": replace(
                _row("timeout", detail="t", termination="timeout", failure_kind="timeout"),
                trace=AdapterTraceResult("incident", detail="trace conversion had not finished"),
            ),
            "partial": True,
            "process": SubprocessResult(returncode=1),
        },
        ("timeout", _ABORTED),
        ["COV_SIMULATION_ABORTED"],
        id="pending-partial-timeout",
    ),
    pytest.param(
        {
            "result": _row(
                "fail", detail="d", termination="fatal_init", failure_kind="missing_input"
            )
        },
        ("fail", _ABORTED),
        ["COV_SIMULATION_ABORTED"],
        id="design-abort",
    ),
    pytest.param({"no_raw": True}, ("pass", _ABORTED), ["COV_RAW_FILE_MISSING"], id="missing-raw"),
    pytest.param(
        {"lease": False},
        ("inconclusive", _ABORTED),
        ["COV_INFRASTRUCTURE_ERROR"],
        id="launch-infrastructure",
    ),
    pytest.param({"trace": True, "trace_file": True}, ("pass", "included"), [], id="traced"),
    pytest.param(
        {"process": SubprocessResult(returncode=-9), "no_result": True, "no_raw": True},
        ("inconclusive", _ABORTED),
        ["COV_RAW_FILE_MISSING"],
        id="crash",
    ),
    pytest.param(
        {"process": SubprocessResult(returncode=1), "no_result": True},
        ("inconclusive", _ABORTED),
        ["COV_INFRASTRUCTURE_ERROR"],
        id="no-result",
    ),
    pytest.param(
        {
            "process": SubprocessResult(returncode=-9, timed_out=True),
            "no_result": True,
            "no_raw": True,
        },
        ("timeout", _ABORTED),
        ["COV_RAW_FILE_MISSING"],
        id="wrapper-timeout",
    ),
    pytest.param({"trace": True}, ("inconclusive", "included"), [], id="traced-no-waveform"),
    pytest.param(
        {"result": AdapterResult(False, True, 0, ("wrap",))},
        ("inconclusive", _ABORTED),
        ["COV_INFRASTRUCTURE_ERROR"],
        id="unauthenticated",
    ),
    pytest.param(
        {
            "result": AdapterResult(False, True, 0, ("wrap",)),
            "process": SubprocessResult(returncode=-9, timed_out=True),
        },
        ("inconclusive", _ABORTED),
        ["COV_INFRASTRUCTURE_ERROR"],
        id="unauthenticated-timeout",
    ),
    pytest.param(
        {"process": SubprocessResult(returncode=1)},
        ("inconclusive", _ABORTED),
        ["COV_INFRASTRUCTURE_ERROR"],
        id="pass-contradicts-exit",
    ),
]


def _collect_two_runs(tmp_path: Path, monkeypatch, case: dict):
    """Collect the ``short`` and ``soak`` Test Runs of ``wrap`` for one outcome case."""
    _declare_variants(tmp_path)
    execution, _target, _raw_path, captured = _execution_fixture(tmp_path, monkeypatch)
    captured.update(case)
    monkeypatch.setattr(
        verilator_coverage_execution,
        "_PROVENANCE_PATH",
        tmp_path / "BOOLEY-SOURCE.txt",  # boundary: the host's Verilator provenance file
    )
    plan = load_target_test_plan(tmp_path, "sim", identity="sim", adapter="verilator")
    request = {
        "selected_tests": ("wrap",),
        "artifact_root": tmp_path / "coverage",
        "test_runs": (plan.run("wrap", "short"), plan.run("wrap", "soak")),
    }
    options = SimulationOptions(trace=case.get("trace", False))
    if case.get("lease", True):
        return collect_target_coverage(
            execution._handle, invoke=execution._invoke, options=options, **request
        )
    collection = prepare_coverage_collection(execution._handle, trace=options.trace, **request)
    return collect(collection, execution)


@pytest.mark.parametrize(("case", "first", "codes"), _OUTCOME_CASES)
def test_collected_run_status_and_finding_per_outcome(
    tmp_path: Path, monkeypatch, case: dict, first: tuple[str, str], codes: list[str]
) -> None:
    result = _collect_two_runs(tmp_path, monkeypatch, case)

    run = result.runs[0]
    assert (run.simulation_verdict, run.collection) == first
    # The fake merge fails by design, so only the first run's and the aggregate's findings count.
    assert {
        finding.code
        for finding in result.findings
        if finding.pointer.startswith("/tests/runs/0") or finding.pointer == "/collection"
    } == set(codes)
    if codes == ["COV_INFRASTRUCTURE_ERROR"]:
        assert result.runs[1].attributes["execution"] == "not_run"


def test_unwritable_run_log_does_not_stop_a_coverage_test_run(tmp_path: Path, monkeypatch) -> None:
    execution, target, raw_path, _captured = _execution_fixture(tmp_path, monkeypatch)
    with _built_coverage(execution, target) as built:
        assert built.success
        _build_root, evidence_root = _bind_attempt(
            execution, tmp_path, tmp_path / "attempt" / "run"
        )
        # Neither the live log nor a final log can be written over a directory.
        (evidence_root / "run.log").mkdir()

        result = execution.run(_run_request(target, raw_path))

        assert (result.verdict, result.infrastructure_error) == ("pass", False)


def test_coverage_flow_card_and_results_show_no_test_run_files(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("BOOLEY_CONTAINER", "1")
    fixture, _target, _raw_path, _captured = _execution_fixture(tmp_path, monkeypatch)
    data = tmp_path / ".booley"
    (data / "config").mkdir(parents=True, exist_ok=True)
    (data / "config" / "tests.toml").write_text('[sim]\ntests = ["wrap"]\n', encoding="utf-8")

    def factory(handle, options, commands):
        return VerilatorCoverageExecution(
            handle,
            invoke=fixture._invoke,
            options=options,
            provenance_path=tmp_path / "BOOLEY-SOURCE.txt",
            pre_sim_commands=commands,
        )

    outcome = SimulateFlow(coverage_execution=factory).execute(
        SimRequest(target="sim", coverage=True, work_dir=tmp_path, report_dir=tmp_path / "reports")
    )

    card = outcome.outcome.report_text
    assert not any(name in card for name in ("run.log", ".fst", ".vcd"))
    invocation = tmp_path / "reports" / "sim" / "1"
    report = json.loads((invocation / "report.json").read_text(encoding="utf-8"))
    observations = _observations(report)
    assert observations
    assert {(item["log"], item["trace"]) for item in observations} == {(None, None)}
    kinds = {
        entry["kind"]
        for path in (invocation / "targets").rglob("simulation.json")
        for item in recover_simulation_checkpoint(path).items
        for entry in (item.result or {}).get("evidence", [])
    }
    assert kinds == {"coverage_test_run", "coverage_record_manifest", "coverage_point_store"}
    results = [
        item.result
        for path in (invocation / "targets").rglob("simulation.json")
        for item in recover_simulation_checkpoint(path).items
        if item.result is not None
    ]
    assert results
    for result in results:
        name = result["build_generation"]["generation"]
        assert len(list((tmp_path / ".booley/build/edalize/sim").glob(f"*/g/{name}"))) == 1


def _observations(node) -> list[dict]:
    """Every observation mapping, with a ``log`` and a ``trace``, anywhere in *node*."""
    if isinstance(node, dict):
        found = [node] if {"log", "trace"} <= node.keys() else []
        return found + [item for value in node.values() for item in _observations(value)]
    if isinstance(node, list):
        return [item for value in node for item in _observations(value)]
    return []


def _write_exported_header_project(root: Path, *, version: int = 1) -> None:
    rels = (
        "rtl/counter.sv",
        "tb/counter_tb.sv",
        "defs.svh",
        "rtl/inc/defs.svh",
        "rtl/inc/untyped.svh",
        "rtl/inc/copied.svh",
        "shared/defs.svh",
        "sub/inc/dep.vh",
    )
    for rel in rels:
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text("// stub\n", encoding="utf-8", newline="\n")
    ext = root.parent / "outside" / "ext.svh"
    ext.parent.mkdir(parents=True, exist_ok=True)
    ext.write_text("// ext\n", encoding="utf-8", newline="\n")
    outside = (
        "      - ../outside/ext.svh: {file_type: systemVerilogSource, is_include_file: true}\n"
    )
    esc = root / "rtl" / "inc" / "escape.svh"
    try:
        esc.symlink_to(ext)
    except OSError:
        pass
    else:
        outside += (
            "      - rtl/inc/escape.svh: {file_type: systemVerilogSource, is_include_file: true}\n"
        )
    dep_core = (
        "CAPI=2:\nname: acme:demo:dep:1\nfilesets:\n  rtl:\n    files:\n"
        "      - inc/dep.vh: {file_type: verilogSource, is_include_file: true}\n"
        "      - ../shared/defs.svh: {file_type: systemVerilogSource, is_include_file: true}\n"
        "targets:\n  default:\n    filesets: [rtl]\n"
    )
    main_core = (
        f"CAPI=2:\nname: acme:demo:counter:{version}\nfilesets:\n  rtl:\n    files:\n"
        "      - rtl/counter.sv: {file_type: systemVerilogSource}\n"
        "      - defs.svh: {file_type: systemVerilogSource, is_include_file: true}\n"
        "      - rtl/inc/defs.svh: {file_type: systemVerilogSource, is_include_file: true}\n"
        "      - rtl/inc/copied.svh: {file_type: systemVerilogSource, is_include_file: true, copyto: include/copied.svh}\n"
        f"      - rtl/inc/untyped.svh: {{is_include_file: true}}\n{outside}"
        "    depend: [acme:demo:dep:1]\n  dup_inc:\n    files:\n"
        "      - rtl/counter.sv: {file_type: systemVerilogSource, is_include_file: true}\n"
        "  tb:\n    files:\n      - tb/counter_tb.sv: {file_type: systemVerilogSource}\n    tags: [tb]\n"
        "targets:\n  sim:\n    flow: sim\n    default_tool: verilator\n    flow_options:\n"
        "      tool: verilator\n    filesets: [rtl, dup_inc, tb]\n    toplevel: counter_tb\n"
    )
    (root / "counter.core").write_text(main_core, encoding="utf-8", newline="\n")
    (root / "sub" / "dep.core").write_text(dep_core, encoding="utf-8", newline="\n")


def test_prepare_and_collect_normalizes_exported_headers_in_every_project_mode(
    tmp_path: Path,
) -> None:
    proj, proj_v2 = tmp_path / "proj", tmp_path / "proj_v2"
    _write_exported_header_project(proj, version=1)
    _write_exported_header_project(proj_v2, version=2)
    c1 = "src/acme_demo_counter_1"
    own = (
        "rtl/counter.sv",
        "tb/counter_tb.sv",
        "defs.svh",
        "rtl/inc/defs.svh",
        "rtl/inc/untyped.svh",
    )
    ext = ("/usr/local/share/verilator/include/verilated.v", "src/external_lib_1/defs.svh")
    raw_files = [
        *(f"{c1}/{p}" for p in own),
        "include/copied.svh",
        "src/acme_demo_dep_1/inc/dep.vh",
        *ext,
    ]
    expected = {*own, "rtl/inc/copied.svh", "sub/inc/dep.vh", *ext}
    raw_files.extend(["src/shared/defs.svh", f"{c1}/../outside/ext.svh"])
    expected.update({"shared/defs.svh", f"{c1}/../outside/ext.svh"})
    payload = _COV_HEADER + "".join(
        _native_entry("line", "block", line=idx).replace("rtl/counter.sv", path)
        for idx, path in enumerate(raw_files, start=1)
    )
    req = prepare_coverage_collection(
        TargetCatalog.build(proj).select("sim", for_flow="sim"),
        selected_tests=("wrap",),
        artifact_root=tmp_path / "artifacts",
    )
    declared = {s.path for s in req.target.sources}
    assert not ({"../outside/ext.svh", "rtl/inc/escape.svh"} & declared)
    result = collect(req, _PresenceExecution(payload))
    assert result.status == "complete"
    by_src = {p.identity.source: p for p in result.points}
    assert set(by_src) == expected and set(result.native_sources) == expected
    assert by_src["rtl/counter.sv"].disposition == {"kind": "eligible"}
    assert all(
        by_src[s].disposition == {"kind": "unscored"} for s in expected - {"rtl/counter.sv"}
    )
    req_v2 = prepare_coverage_collection(
        TargetCatalog.build(proj_v2).select("sim", for_flow="sim"),
        selected_tests=("wrap",),
        artifact_root=tmp_path / "artifacts_v2",
    )
    res_v2 = collect(
        req_v2, _PresenceExecution(payload.replace("acme_demo_counter_1", "acme_demo_counter_2"))
    )
    assert {p.identity.source: p.id for p in res_v2.points}["rtl/inc/defs.svh"] == by_src[
        "rtl/inc/defs.svh"
    ].id


def test_exported_header_collisions_and_provider_cores(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    for rel in (
        "rtl/top.sv",
        "c1/defs.svh",
        "c2/defs.svh",
        "rtl/inc/dir_hdr.svh",
        "rtl/inc/c_hdr.h",
        "inc/prov.svh",
    ):
        (proj / rel).parent.mkdir(parents=True, exist_ok=True)
        (proj / rel).write_text("// stub\n", encoding="utf-8", newline="\n")
    (proj / "c1" / "a.core").write_text(
        "CAPI=2:\nname: acme:demo:c1:1\nfilesets:\n  rtl:\n    files:\n"
        "      - defs.svh: {file_type: systemVerilogSource, is_include_file: true, copyto: shared/defs.svh}\n"
        "targets:\n  default:\n    filesets: [rtl]\n",
        encoding="utf-8",
        newline="\n",
    )
    (proj / "c2" / "b.core").write_text(
        "CAPI=2:\nname: acme:demo:c2:1\nfilesets:\n  rtl:\n    files:\n"
        "      - defs.svh: {file_type: systemVerilogSource, is_include_file: true, copyto: shared/defs.svh}\n"
        "targets:\n  default:\n    filesets: [rtl]\n",
        encoding="utf-8",
        newline="\n",
    )
    (proj / "prov.core").write_text(
        "CAPI=2:\nname: acme:demo:prov:1\n"
        "provider: {name: github, user: acme, repo: prov, version: v1}\n"
        "filesets:\n  rtl:\n    files:\n"
        "      - inc/prov.svh: {file_type: systemVerilogSource, is_include_file: true}\n"
        "targets:\n  default:\n    filesets: [rtl]\n",
        encoding="utf-8",
        newline="\n",
    )
    (proj / "top.core").write_text(
        "CAPI=2:\nname: acme:demo:top:1\nfilesets:\n  rtl:\n    files:\n"
        "      - rtl/top.sv: {file_type: systemVerilogSource}\n"
        "      - rtl/inc/dir_hdr.svh: {file_type: systemVerilogSource, is_include_file: true, copyto: incdir/}\n"
        "      - rtl/inc/missing.svh: {file_type: systemVerilogSource, is_include_file: true}\n"
        "    depend: [acme:demo:c1:1, acme:demo:c2:1, acme:demo:prov:1]\n"
        "  chdr:\n    files:\n      - rtl/inc/c_hdr.h: {file_type: cSource, is_include_file: true}\n"
        "targets:\n  sim:\n    flow: sim\n    default_tool: verilator\n    flow_options:\n"
        "      tool: verilator\n    filesets: [rtl]\n    toplevel: top\n"
        "  sim_c:\n    flow: sim\n    default_tool: verilator\n    flow_options:\n"
        "      tool: verilator\n    filesets: [rtl, chdr]\n    toplevel: top\n",
        encoding="utf-8",
        newline="\n",
    )
    catalog = TargetCatalog.build(proj)
    req = prepare_coverage_collection(
        catalog.select("sim", for_flow="sim"),
        selected_tests=("wrap",),
        artifact_root=tmp_path / "artifacts",
    )
    req_c = prepare_coverage_collection(
        catalog.select("sim_c", for_flow="sim"),
        selected_tests=("wrap",),
        artifact_root=tmp_path / "artifacts_c",
    )
    assert "rtl/inc/missing.svh" not in {s.path for s in req.target.sources}
    assert "rtl/inc/c_hdr.h" not in {s.path for s in req_c.target.sources}
    raw = ("shared/defs.svh", "src/acme_demo_prov_1/inc/prov.svh", "incdir/dir_hdr.svh")
    payload = _COV_HEADER + "".join(
        _native_entry("line", "block", line=idx).replace("rtl/counter.sv", path)
        for idx, path in enumerate(raw, start=1)
    )
    result = collect(req, _PresenceExecution(payload))
    assert result.status == "complete"
    assert set(result.native_sources) == {
        "shared/defs.svh",
        "src/acme_demo_prov_1/inc/prov.svh",
        "rtl/inc/dir_hdr.svh",
    }


@pytest.mark.parametrize("host_oom_kill", [False, True], ids=["sandbox_limit", "host"])
def test_command_forwards_oom_kill_flags_to_command_result(
    tmp_path: Path, host_oom_kill: bool
) -> None:
    from booley.runtime.endpoint_execution import LimitOomContext

    _write_target(tmp_path)
    handle = TargetCatalog.build(tmp_path).select("sim", for_flow="sim")
    oom_context = (
        None
        if host_oom_kill
        else LimitOomContext(
            limit_bytes=8 * 1024**3, swap_bytes=2 * 1024**3, next_reservation_mb=750.0
        )
    )
    execution = VerilatorCoverageExecution(
        handle,
        invoke=lambda _cmd, **_kw: SubprocessResult(
            returncode=-9,
            stdout="",
            stderr="",
            oom_killed=True,
            host_oom_kill=host_oom_kill,
            oom_context=oom_context,
        ),
        options=SimulationOptions(),
    )
    out = tmp_path / "artifacts" / "native" / "merged" / "coverage.dat"
    result = execution.command(
        SimulationCommandRequest(
            argv=("verilator_coverage", "--write", str(out)), cwd=tmp_path, output_path=out
        )
    )
    assert result.returncode == -9
    assert result.oom_killed is True
    assert result.host_oom_kill is host_oom_kill
    assert result.oom_context == oom_context


@pytest.mark.parametrize("case", ["hdl", "cocotb", "missing", "rekeyed", "invalid-name"])
def test_verilator_coverage_execution_binds_pinned_generation_without_rebuilding(
    tmp_path: Path, monkeypatch, case: str
) -> None:
    execution, target, raw_path, captured = _execution_fixture(
        tmp_path, monkeypatch, cocotb=case == "cocotb"
    )
    holder = tmp_path / "pin-holder"
    holder.mkdir()
    with _built_coverage(execution, target) as built:
        assert built.success
        build_execution = execution.build_recovery_document()
        _source_root, artifacts = execution.authenticated_image()
        generation = execution.pin_generation(holder)
        launch_paths = tuple(path.name for path in artifacts)
        pinned = captured["prepare"]["build_root"]
    if case == "rekeyed":
        generation = {**generation, "build_identity_key": "0" * 64}
    if case == "missing":
        pinned.rename(pinned.with_name("e" * 16))
    if case == "invalid-name":
        generation = {**generation, "generation": "../escape"}

    captured["timeouts"].clear()
    captured.pop("prepare", None)
    resumed = VerilatorCoverageExecution(
        execution._handle,
        invoke=execution._invoke,
        options=SimulationOptions(),
        provenance_path=tmp_path / "BOOLEY-SOURCE.txt",
    )
    checked = resumed.check_collector_identity()
    assert checked.success and checked.collector == PINNED_VERILATOR
    assert captured["timeouts"] == [(("verilator", "--version"), 30)]
    if case in {"missing", "rekeyed", "invalid-name"}:
        message = {
            "missing": "is missing",
            "rekeyed": "different build identity key",
            "invalid-name": "is invalid",
        }[case]
        with pytest.raises(SimulationBuildSlotError, match=message):
            resumed.pinned_build_root(generation, trace=False)
        with pytest.raises(SimulationBuildSlotError, match=message):
            resumed.bind_pinned_generation(generation, launch_paths, build_execution, trace=False)
        return
    # Finding the pinned build takes no lease and prepares nothing.
    assert resumed.pinned_build_root(generation, trace=False) == pinned
    assert "prepare" not in captured
    bound = resumed.bind_pinned_generation(generation, launch_paths, build_execution, trace=False)
    assert bound.success and bound.collector == PINNED_VERILATOR
    _assert_bound_run_launches_from(resumed, tmp_path, (target, raw_path, captured), pinned)
    if case == "cocotb":
        assert captured["work"].adapter == "cocotb"


def _assert_bound_run_launches_from(
    resumed: VerilatorCoverageExecution,
    tmp_path: Path,
    run: tuple[CoverageTarget, Path, dict],
    pinned: Path,
) -> None:
    target, raw_path, captured = run
    evidence_root = tmp_path / "attempt2" / "execution-evidence"
    evidence_root.mkdir(parents=True)
    run_cwd = tmp_path / "attempt2" / "run"
    run_cwd.mkdir(parents=True)
    before_launch_calls = []
    resumed.bind_attempt(evidence_root, run_cwd, lambda: before_launch_calls.append(True))

    result = resumed.run(_run_request(target, raw_path))

    assert result.verdict == "pass"
    assert before_launch_calls == [True]
    assert not any("BOOLEY_BUILD_STAGE" in " ".join(cmd) for cmd, _ in captured["timeouts"])
    assert (tmp_path / captured["work"].build_dir).resolve() == pinned.resolve()
    assert Path(captured["work"].work_dir) == evidence_root


def test_failed_build_result_extracts_warning_hint_before_50_line_truncation() -> None:
    filler = "\n".join(f"note line {i}" for i in range(60))
    full_output = (
        "%Warning-UNOPTFLAT: rtl/counter.sv:4:5: Signal unoptimizable\n"
        f"{filler}\n"
        "%Error: Exiting due to 1 warning(s)\n"
    )
    tail = "\n".join(full_output.splitlines()[-50:])
    assert "UNOPTFLAT" not in tail
    outcome = SimpleNamespace(
        infrastructure_failure=None,
        tests=[SimpleNamespace(build=SimpleNamespace(output=full_output), error_tail=tail)],
    )
    result = verilator_coverage_execution._failed_build_result(outcome, PINNED_VERILATOR)  # type: ignore[arg-type]
    assert result.warning_hint is not None
    assert "-Wno-UNOPTFLAT" in result.warning_hint
    assert "flow_options.verilator_options" in result.warning_hint
