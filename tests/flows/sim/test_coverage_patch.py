"""What a coverage Simulation build's launcher patch changes in the authored Target."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
import yaml

from booley.flows.sim.verilator_coverage import (
    VERILATOR_COVERAGE_INSTRUMENTATION,
    SimulationBuildVariant,
)
from booley.fusesoc.fusesoc_registry import FuseSocError
from booley.targets.catalog import TargetCatalog
from tests.flows.sim import test_verilator_build_reuse_engine as engine
from tests.flows.sim.test_verilator_coverage_build_reuse import (
    _build,
    _build_plain,
    _execution,
    _Invoker,
    _resolved_edam,
    coverage_env,  # noqa: F401  (fixture)
)
from tests.fusesoc_test_support import CORE_TEXT, write_core

_posix_build = pytest.mark.skipif(
    os.name == "nt", reason="Verilator coverage builds are proven in the POSIX Sandbox"
)
_AUTHORED = ["--timing", "--coverage", "--coverage-line", "-CFLAGS", "-DKEEP", "--no-timing"]


@_posix_build
@pytest.mark.parametrize("trace", [False, True], ids=["coverage", "trace-coverage"])
def test_coverage_builds_replace_authored_collector_switches(
    coverage_env: Path,  # noqa: F811
    trace: bool,
) -> None:
    engine._write_core(coverage_env, options=", ".join(_AUTHORED))
    authored_core = (coverage_env / "demo.core").read_bytes()
    invoker = _Invoker(coverage_env)
    covered = SimulationBuildVariant(trace=trace, coverage=True)
    uncovered = SimulationBuildVariant(trace=trace, coverage=False)

    _build(_execution(coverage_env, invoker), coverage_env, covered)
    _build_plain(coverage_env, invoker, trace=trace)

    edam = _resolved_edam(coverage_env, covered)
    assert list(edam["cores"]) == ["acme:lib:demo:1"]
    options = edam["flow_options"]["verilator_options"]
    switches = list(VERILATOR_COVERAGE_INSTRUMENTATION)
    assert options[-len(switches) :] == switches
    assert all(options.count(switch) == 1 for switch in switches)
    assert "--coverage" not in options
    assert ("--trace" in options) is trace
    assert options[:4] == ["--timing", "-CFLAGS", "-DKEEP", "--no-timing"]
    plain = _resolved_edam(coverage_env, uncovered)["flow_options"]["verilator_options"]
    assert plain[: len(_AUTHORED)] == _AUTHORED
    assert plain.count("--coverage-line") == 1
    assert (coverage_env / "demo.core").read_bytes() == authored_core


@_posix_build
@pytest.mark.parametrize(
    ("section", "bridged"),
    [
        ("{custom_main_hooks: [start_hook, write_hook]}", True),
        ("{reset_included: false}", True),
        ("{}", False),
    ],
    ids=["hooks", "excluded-reset", "none"],
)
def test_hook_bridge_is_compiled_when_the_target_needs_it(
    coverage_env: Path,  # noqa: F811
    section: str,
    bridged: bool,
) -> None:
    core = coverage_env / "demo.core"
    tool = "      tool: verilator\n"
    text = core.read_text(encoding="utf-8")
    core.write_text(
        text.replace(tool, f"{tool}      booley: {{coverage: {section}}}\n"), encoding="utf-8"
    )
    variant = SimulationBuildVariant(trace=False, coverage=True)

    execution = _execution(coverage_env, _Invoker(coverage_env))

    # The bridge's absolute include keeps reuse off, so only the leased image remains to read.
    with execution.retaining_build_lease():
        _build(execution, coverage_env, variant)
        (built,) = execution.authenticated_image()[0].rglob("*.eda.yml")
        edam = yaml.safe_load(built.read_bytes())
    assert list(edam["cores"]) == ["acme:lib:demo:1"]
    bridge = {
        Path(item["name"]).name: item
        for item in edam["files"]
        if Path(item["name"]).name.startswith("booley_coverage.")
    }
    assert sorted(bridge) == (["booley_coverage.cpp", "booley_coverage.h"] if bridged else [])
    if bridged:
        header = bridge["booley_coverage.h"]
        assert header["is_include_file"] is True
        assert Path(header["include_path"]) == Path(header["name"]).parent
        assert all(item["file_type"] == "cppSource" for item in bridge.values())


def test_coverage_patch_rejects_non_verilator_sim_target(tmp_path: Path) -> None:
    from booley.flows.sim.coverage_patch import coverage_option_patch

    core = CORE_TEXT.replace("tool: verilator", "tool: icarus").replace(
        "default_tool: verilator", "default_tool: icarus"
    )
    write_core(tmp_path / "ip", core)

    with pytest.raises(FuseSocError, match="only Verilator"):
        coverage_option_patch(
            TargetCatalog.build(tmp_path).select("sim"),
            instrumentation=VERILATOR_COVERAGE_INSTRUMENTATION,
            trace=False,
        )
