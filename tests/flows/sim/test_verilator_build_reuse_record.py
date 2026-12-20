"""Verilator build reuse through the real ``booley flow sim`` path.

``SimulateFlow.execute`` runs every ordinary Simulation as a Simulation
Simulation Record: ``SimulationRecordExecutor`` drives
``SimulationExecution.ordinary_group`` and ``PreparedOrdinaryGroup.compile``.
These tests pin build reuse on that path, so a
second identical ``sim`` call is served by the retained image and its durable
``build-execution.json`` records why.

The fake Verilator toolchain is shared with ``test_verilator_build_reuse_engine``;
the production ``verilator_identity`` and read-closure checks run unpatched.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from pathlib import Path

import pytest

from booley.flows.sim import build_reuse
from booley.flows.sim.build_session import simulation_build_slot
from booley.flows.sim.flow import SimulateFlow
from booley.flows.sim.record.bundle_store import SimulatorBundleStore
from booley.flows.sim.record.checkpoint import recover_simulation_checkpoint
from booley.flows.sim.record.codec import canonical_json_bytes
from booley.flows.sim.request import SimRequest
from tests.flows.sim.simulation_record_test_support import recorded_manifest
from tests.flows.sim.test_verilator_build_reuse_engine import (
    _clear_ambient_toolchain_env,
    _edit_keeping_mtime,
    _select,
    _write_core,
    _write_fake_verilator,
    _write_project,
)
from tests.time_budget import hang_guard_s

pytestmark = pytest.mark.skipif(
    os.name == "nt", reason="Verilator build reuse is proven in the POSIX Sandbox"
)

_SRC_ROOT = Path(__file__).resolve().parents[3] / "src"


@pytest.fixture
def flow_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A fake-Verilator Project that ``SimulateFlow`` can run in-Sandbox."""
    pytest.importorskip("fusesoc")
    pytest.importorskip("edalize")
    verilator_bin = _write_fake_verilator(tmp_path)
    path = os.pathsep.join((str(verilator_bin), str(tmp_path / "toolbin"), os.environ["PATH"]))
    monkeypatch.setenv("PATH", path)
    monkeypatch.setenv("BOOLEY_SANDBOX_IMAGE_ID", "sha256:test-sandbox-image")
    _clear_ambient_toolchain_env(monkeypatch)
    # The adapter runs as ``python -m``; it must import this checkout's source.
    python_path = os.pathsep.join(
        part for part in (str(_SRC_ROOT), os.environ.get("PYTHONPATH", "")) if part
    )
    monkeypatch.setenv("PYTHONPATH", python_path)
    monkeypatch.setenv("BOOLEY_CONTAINER", "1")
    # The fake installation is written moments before the first build; the
    # production race guard would (correctly) refuse to trust its files.
    monkeypatch.setattr(build_reuse, "RACE_MARGIN_NS", 0)
    project = _write_project(tmp_path)
    (project / ".booley" / "config" / "tests.toml").write_text(
        '[sim]\ntests = ["first", "second", "third"]\nselect = "+test={name}"\n', encoding="utf-8"
    )
    return project


def _flow_sim(project: Path, report_root: Path, test: str) -> dict[str, object]:
    """Run ``booley flow sim --target sim --test <test>``; return its build record.

    Shared-variant builds (immutable Pre-Sim access) and private per-test builds
    (``legacy-per-test``) both record ``evidence/build-execution.json``.
    """
    before = _report_runs(report_root)
    result = SimulateFlow().execute(
        SimRequest(
            target="sim",
            work_dir=project,
            report_dir=report_root,
            test=(test,),
            timeout_ms=hang_guard_s() * 1000,
        )
    )
    assert result.exit_code == 0, result.outcome.report_text
    (run,) = _report_runs(report_root) - before
    (document,) = run.glob("targets/sim/record/**/evidence/build-execution.json")
    return json.loads(document.read_text(encoding="utf-8"))["build"]


def _report_runs(report_root: Path) -> set[Path]:
    """Numbered per-invocation report directories (lock files excluded)."""
    return {path for path in report_root.glob("sim/*") if path.is_dir()}


def _generations(project: Path) -> list[Path]:
    return sorted((simulation_build_slot(_select(project)) / "g").iterdir())


def _recorded_build(project: Path, report_root: Path, run: int) -> str:
    """The generation run *run* records, checked against that generation's manifest."""
    path = report_root / "sim" / str(run) / "targets" / "sim" / "simulation.json"
    checkpoint = recover_simulation_checkpoint(path).document
    (entry,) = checkpoint["build_generations"].values()
    generation = simulation_build_slot(_select(project)) / "g" / entry["generation"]
    (manifest,) = generation.rglob(".booley-build-manifest.json")
    assert entry["build_identity_key"] == json.loads(manifest.read_bytes())["input_key"]
    return str(entry["generation"])


def _current_generation(project: Path) -> str:
    slot = simulation_build_slot(_select(project))
    return str(json.loads((slot / "current.json").read_text(encoding="utf-8"))["generation"])


def _assert_built(build: dict[str, object], decision: str) -> None:
    assert build["ran"] is True
    assert str(build["cache_decision"]).startswith(f"{decision};"), build["cache_decision"]


def _assert_hit(build: dict[str, object]) -> None:
    assert build["ran"] is False
    assert str(build["cache_decision"]).startswith("hit;"), build["cache_decision"]


def _configure(project: Path, *lines: str) -> None:
    (project / ".booley" / "config" / "booley.toml").write_text(
        "[flows.sim]\n" + "".join(f"{line}\n" for line in lines), encoding="utf-8"
    )


def _edit_rtl(project: Path) -> None:
    _edit_keeping_mtime(
        project / "rtl" / "tb.sv", '`include "defs.svh"\nmodule tb; // NEW\nendmodule\n'
    )


def _edit_include(project: Path) -> None:
    _edit_keeping_mtime(project / "inc" / "defs.svh", "// DEFS v2\n")


def _edit_flag(project: Path) -> None:
    _write_core(project, options="--timing, -DEXTRA_FLAG")


@pytest.mark.parametrize(
    "edit", [_edit_rtl, _edit_include, _edit_flag], ids=["rtl", "include", "flag"]
)
def test_flow_sim_input_edit_misses_then_hits(
    flow_project: Path, tmp_path: Path, edit: Callable[[Path], None]
) -> None:
    """An edit to a source, listed header or flag prevents reuse."""
    reports = tmp_path / "reports"
    _flow_sim(flow_project, reports, "first")
    edit(flow_project)
    _assert_built(_flow_sim(flow_project, reports, "first"), "changed source, recipe, or tool")
    _assert_hit(_flow_sim(flow_project, reports, "first"))
    # The rebuild superseded the first generation, which its record still pins.
    first, rebuilt, hit = (_recorded_build(flow_project, reports, run) for run in (1, 2, 3))
    assert rebuilt == hit == _current_generation(flow_project)
    assert [path.name for path in _generations(flow_project)] == sorted({first, rebuilt})


def test_flow_sim_unlisted_header_edit_is_not_an_input(flow_project: Path, tmp_path: Path) -> None:
    """A header no fileset lists is neither exported nor read, so editing it keeps reuse."""
    unlisted = flow_project / "inc" / "other.svh"
    unlisted.write_text("// OTHER v1\n", encoding="utf-8")
    reports = tmp_path / "reports"
    _flow_sim(flow_project, reports, "first")
    _edit_keeping_mtime(unlisted, "// OTHER v2\n")
    _assert_hit(_flow_sim(flow_project, reports, "first"))


_RUN_CWD_FIRMWARE = 'pre_run_commands = ["printf fw > \\"$BOOLEY_RUN_CWD/firmware.hex\\""]'


def test_flow_sim_pre_sim_firmware_in_run_cwd_keeps_reuse(
    flow_project: Path, tmp_path: Path
) -> None:
    """A Pre-Sim firmware command writing only into the run directory still hits."""
    _configure(flow_project, _RUN_CWD_FIRMWARE)
    reports = tmp_path / "reports"
    _assert_built(_flow_sim(flow_project, reports, "first"), "missing provenance")
    retained = _current_generation(flow_project)
    _assert_hit(_flow_sim(flow_project, reports, "second"))
    # The hit discarded its candidate; only the first, retained build exists.
    assert [path.name for path in _generations(flow_project)] == [retained]
    assert [_recorded_build(flow_project, reports, run) for run in (1, 2)] == [retained] * 2


def test_declared_source_under_booley_directory_stays_in_the_project(
    flow_project: Path, tmp_path: Path
) -> None:
    """A Simulation source a core declares under ``.booley`` is in the Project closure."""
    entry = flow_project / ".booley"
    (entry / "sim").mkdir()
    (flow_project / "dpi" / "helper.cpp").rename(entry / "sim" / "helper.cpp")
    core = flow_project / "demo.core"
    core.write_text(
        core.read_text(encoding="utf-8").replace("dpi/helper.cpp", ".booley/sim/helper.cpp"),
        encoding="utf-8",
    )

    reports = tmp_path / "reports"
    _assert_built(_flow_sim(flow_project, reports, "first"), "missing provenance")
    (record,) = reports.glob("sim/*/targets/sim/record")
    manifest = recorded_manifest(SimulatorBundleStore(record))
    document = json.loads(canonical_json_bytes(manifest.document))
    closure = [item["path"] for item in document["build_variants"][0]["source_closure"]]
    assert ".booley/sim/helper.cpp" in closure
    # The planned sources are named by their export name, with the Project path beside it (so a resumed Simulation Record authenticates).
    generated = document["planning_disclosures"][0]["generated_files"]
    assert {item["path"] for item in generated} == {
        "src/acme_lib_demo_1/rtl/tb.sv",
        "src/acme_lib_demo_1/inc/defs.svh",
        "src/acme_lib_demo_1/.booley/sim/helper.cpp",
    }
    assert {item["source_path"] for item in generated} == {
        "rtl/tb.sv",
        "inc/defs.svh",
        ".booley/sim/helper.cpp",
    }
    # The second identical run reuses the image.
    _assert_hit(_flow_sim(flow_project, reports, "first"))
