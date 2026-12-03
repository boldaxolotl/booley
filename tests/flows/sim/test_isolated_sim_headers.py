"""#2895: ``ignore_native_cores`` simulation and coverage builds read only fileset-listed headers.

An ``ignore_native_cores`` Project resolves its Stealth cores in place, like any
Stealth Project, while a deliberately broken native core at the Project Root is
never loaded. FuseSoC exports the listed files into the build, so each include
directory holds only them. These tests use real FuseSoC/Edalize and need no
simulator: they pin the prepared include directories, the source names, the
dry-run preview and the unchanged non-isolated behavior.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import Any

import pytest
import yaml

from booley.core.build_paths import work_root_for
from booley.flows.base import SubprocessResult
from booley.flows.sim.build import (
    PreparedSimulationBuild,
    prepare_simulation_build,
    simulation_setup_command,
)
from booley.flows.sim.build_reuse import stock_verilator_recipe
from booley.flows.sim.build_session import simulation_build_slot
from booley.flows.sim.execution.contract import SimulationOptions
from booley.flows.sim.verilator_coverage import (
    PINNED_VERILATOR,
    VERILATOR_COVERAGE_INSTRUMENTATION,
    CoverageTarget,
    SimulationBuildRequest,
    SimulationBuildVariant,
)
from booley.flows.sim.verilator_coverage_execution import (
    VerilatorCoverageExecution,
    prepare_coverage_collection,
)
from booley.fusesoc.fusesoc_registry import parse_edam, setup_command_for_handle
from booley.fusesoc.stealth_cores import stealth_core_root
from booley.targets.catalog import TargetCatalog
from booley.targets.domain import TargetHandle
from tests.flows.sim.test_verilator_coverage_build_reuse import _Invoker
from tests.flows.test_isolated_build_headers import real_fusesoc  # noqa: F401  (fixture)
from tests.fusesoc_test_support import relocated_project

pytest.importorskip("fusesoc")
pytest.importorskip("edalize")

_HEADER = {"file_type": "verilogSource", "is_include_file": True}
_TOP = '`include "listed.vh"\nmodule top; endmodule\n'


def _core(
    *, dependency: bool = False, absolute_include: Path | None = None, headers: bool = True
) -> str:
    """The fixture core; every header sits in ``rtl/inc``, one with an ``include_path``."""
    files: list = [{"rtl/top.v": {"file_type": "verilogSource"}}]
    if headers:
        files += [
            {"rtl/inc/listed.vh": _HEADER},
            {"rtl/inc/keep.vh": {**_HEADER, "include_path": "rtl/inc"}},
        ]
    files += [
        {"data/plain.hex": {"file_type": "user"}},
        {"data/copied.hex": {"file_type": "user", "copyto": "copied.hex"}},
    ]
    if absolute_include is not None:
        files.append({absolute_include.as_posix(): _HEADER})
    targets = {
        "sim_icarus": {
            "flow": "sim",
            "flow_options": {"tool": "icarus"},
            "filesets": ["rtl"],
            "toplevel": "top",
        },
        "sim_verilator": {
            "flow": "sim",
            "flow_options": {"tool": "verilator", "verilator_options": ["--timing"]},
            "filesets": ["rtl"],
            "toplevel": "top",
        },
    }
    body: dict = {"name": "acme:lib:design:1", "filesets": {"rtl": {"files": files}}}
    if dependency:
        body["filesets"]["rtl"]["depend"] = ["acme:lib:dep:1"]
    body["targets"] = targets
    return "CAPI=2:\n" + yaml.safe_dump(body, sort_keys=False)


_DEPENDENCY_CORE = "CAPI=2:\n" + yaml.safe_dump(
    {
        "name": "acme:lib:dep:1",
        "filesets": {
            "rtl": {
                "files": [
                    {"dep/dep.v": {"file_type": "verilogSource"}},
                    {"dep/inc/dep.vh": _HEADER},
                ]
            }
        },
        "targets": {"default": {"filesets": ["rtl"]}},
    },
    sort_keys=False,
)


def _write_project(
    root: Path,
    variant: str = "isolated",
    *,
    dependency: bool = False,
    absolute_include: Path | None = None,
    relocated: bool = False,
) -> Path:
    """Create a Project: ``isolated`` or ``projected`` (stealth, native core) or ``plain``.

    An ``isolated`` Project also holds a native core that FuseSoC rejects, so
    every test that resolves it shows the core is never loaded.
    """
    (root / "rtl" / "inc").mkdir(parents=True)
    (root / "rtl" / "top.v").write_text(_TOP, encoding="utf-8")
    (root / "data").mkdir()
    for name in ("plain", "copied"):
        (root / "data" / f"{name}.hex").write_text("00\n", encoding="utf-8")
    for name in ("listed", "keep", "unlisted"):
        (root / "rtl" / "inc" / f"{name}.vh").write_text(f"// {name} v1\n", encoding="utf-8")
    booley = relocated_project(root) if relocated else root / ".booley"
    booley.mkdir(exist_ok=True)
    if variant == "isolated":
        (root / "broken.core").write_text("CAPI=2:\nname: [broken\n", encoding="utf-8")
    stealth = {
        "isolated": "[stealth]\nenabled = true\nignore_native_cores = true\n",
        "projected": "[stealth]\nenabled = true\n",
        "plain": "[flows.sim]\n",
    }[variant]
    (booley / "booley.toml").write_text(stealth, encoding="utf-8")
    cores = stealth_core_root(root) if variant == "isolated" else root
    cores.mkdir(parents=True, exist_ok=True)
    (cores / "design.core").write_text(
        _core(dependency=dependency, absolute_include=absolute_include), encoding="utf-8"
    )
    if dependency:
        (root / "dep" / "inc").mkdir(parents=True)
        (root / "dep" / "dep.v").write_text("module dep; endmodule\n", encoding="utf-8")
        (root / "dep" / "inc" / "dep.vh").write_text("// dep\n", encoding="utf-8")
        (cores / "dep.core").write_text(_DEPENDENCY_CORE, encoding="utf-8")
    return root


def _handle(root: Path, selector: str) -> TargetHandle:
    return TargetCatalog.build(root).select(selector, for_flow="sim")


def _prepare(root: Path, selector: str, *, name: str = "build") -> PreparedSimulationBuild:
    """Prepare one build into a fresh build root, as a build generation would."""
    handle = _handle(root, selector)
    return prepare_simulation_build(
        handle, build_root=work_root_for(root, "sim", selector, variant=name)
    )


def _recipe_incdirs(prepared: PreparedSimulationBuild) -> list[Path]:
    """Every ``+incdir+`` folder the generated Verilator/Icarus recipe names."""
    folders = []
    for recipe in (*prepared.build_root.glob("*.vc"), *prepared.build_root.glob("*.scr")):
        for line in recipe.read_text(encoding="utf-8").splitlines():
            if line.startswith("+incdir+"):
                folders.append((prepared.build_root / line.removeprefix("+incdir+")).resolve())
    return folders


def _recipe_text(build_root: Path) -> str:
    return "".join(
        recipe.read_text(encoding="utf-8")
        for recipe in (*build_root.glob("*.vc"), *build_root.glob("*.scr"))
    )


def _holds(folders: list[Path], name: str) -> bool:
    return any((folder / name).exists() for folder in folders)


@pytest.mark.usefixtures("real_fusesoc")
@pytest.mark.parametrize("relocated", [False, True], ids=["default-dir", "relocated-dir"])
@pytest.mark.parametrize("selector", ["sim_icarus", "sim_verilator"])
def test_isolated_sim_include_dirs_hold_only_listed_headers(
    tmp_path: Path, selector: str, relocated: bool
) -> None:
    """AC1: every include directory is inside the build's FuseSoC export."""
    root = _write_project(tmp_path / "proj", relocated=relocated)
    prepared = _prepare(root, selector)
    export = prepared.build_root.resolve()
    folders = [Path(folder).resolve() for folder in prepared.resolved.rtl_include_dirs]
    recipe_folders = _recipe_incdirs(prepared)
    assert folders and recipe_folders
    for folder in (*folders, *recipe_folders):
        assert folder.is_relative_to(export), folder
    assert _holds(folders, "listed.vh")
    assert not _holds(folders, "unlisted.vh")
    # No absolute checkout or generation path reaches the recipe, so the names
    # Verilator records (and coverage point IDs) cannot depend on either.
    text = _recipe_text(prepared.build_root)
    assert str(root) not in text
    assert str(prepared.work_root) not in text
    _write_project_core(root, headers=False)
    assert not list(_prepare(root, selector).work_root.rglob("listed.vh"))


@pytest.mark.usefixtures("real_fusesoc")
@pytest.mark.parametrize("relocated", [False, True], ids=["default-dir", "relocated-dir"])
def test_isolated_traced_sim_resolves_in_place(tmp_path: Path, relocated: bool) -> None:
    """AC1 for traced Simulation: the dump module is Booley's own file, named by its real path."""
    from booley.flows.sim.trace_patch import packaged_vcd_dump_source, trace_option_patch

    root = _write_project(tmp_path / "proj", relocated=relocated)
    handle = _handle(root, "sim_icarus")
    prepared = prepare_simulation_build(
        handle,
        build_root=work_root_for(root, "sim", "sim_icarus", variant="trace"),
        option_patch=trace_option_patch(handle).option_patch,
    )
    dump = [item.name for item in prepared.resolved.files if "booley_vcd_dump" in item.name]
    assert dump == [str(packaged_vcd_dump_source())]


@pytest.mark.usefixtures("real_fusesoc")
def test_isolated_traced_verilator_sim_resolves_in_place(tmp_path: Path) -> None:
    """AC1 for traced Verilator in a Stealth Project: the trace options reach the build."""
    from booley.flows.sim.trace_patch import trace_option_patch

    root = _write_project(tmp_path / "proj")
    handle = _handle(root, "sim_verilator")
    prepared = prepare_simulation_build(
        handle,
        build_root=work_root_for(root, "sim", "sim_verilator", variant="trace"),
        option_patch=trace_option_patch(handle).option_patch,
    )
    assert "--trace" in prepared.resolved.edam_path.read_text(encoding="utf-8")


@pytest.mark.usefixtures("real_fusesoc")
def test_isolated_absolute_include_keeps_reuse_off(tmp_path: Path) -> None:
    """An author-written absolute include keeps its real folder, so Verilator reuse declines."""
    root = _write_project(tmp_path / "proj")
    assert stock_verilator_recipe(_prepare(root, "sim_verilator").build_root) is not None
    outside = root.resolve() / "ext"
    outside.mkdir()
    (outside / "abs.vh").write_text("// abs\n", encoding="utf-8")
    (outside / "other.vh").write_text("// other\n", encoding="utf-8")
    _write_project_core(root, absolute_include=outside / "abs.vh")
    prepared = _prepare(root, "sim_verilator", name="absolute")
    assert _holds(_recipe_incdirs(prepared), "other.vh")
    assert stock_verilator_recipe(prepared.build_root) is None


def _write_project_core(root: Path, **core_options: Any) -> None:
    """Rewrite the isolated Project core under the Stealth core root."""
    path = stealth_core_root(root) / "design.core"
    path.write_text(_core(**core_options), encoding="utf-8")


@pytest.mark.usefixtures("real_fusesoc")
@pytest.mark.parametrize("variant", ["plain", "projected"])
def test_non_isolated_sim_preparation_is_unchanged(tmp_path: Path, variant: str) -> None:
    """AC4: build roots untouched, literal include dirs and names, same key records."""
    root = _write_project(tmp_path / "proj", variant)
    sentinel = work_root_for(root, "sim", "sim_verilator", variant="build") / "sentinel"
    sentinel.mkdir(parents=True)
    prepared = _prepare(root, "sim_verilator")
    assert sentinel.is_dir()
    export = prepared.build_root.resolve() / "src" / "acme_lib_design_1" / "rtl" / "inc"
    assert [Path(d).resolve() for d in prepared.resolved.rtl_include_dirs] == [export]
    assert prepared.core_closure is not None
    assert all("<generation>" not in value for value in prepared.core_closure.values())


@pytest.mark.usefixtures("real_fusesoc")
@pytest.mark.parametrize("variant", ["isolated", "plain", "projected"])
def test_sim_dry_run_command_by_layout(tmp_path: Path, variant: str) -> None:
    """The preview is the setup command the run uses and writes nothing."""
    root = _write_project(tmp_path / "proj", variant)
    handle = _handle(root, "sim_icarus")
    build_root = work_root_for(root, "sim", "sim_icarus", variant="preview")
    command = simulation_setup_command(handle, build_root=build_root)
    assert command == setup_command_for_handle(handle, build_root=build_root)
    assert not build_root.exists()
    if variant == "isolated":
        assert command[command.index("--cores-root") + 1] == str(stealth_core_root(root).resolve())
        assert any(argument.startswith("--stealth-core-root=") for argument in command)


def _coverage_build_description(root: Path, seen: Path, *, trace: bool) -> Path:
    """Run a coverage build up to its compile stage; return a copy of what FuseSoC resolved."""
    handle = _handle(root, "sim_verilator")
    variant = SimulationBuildVariant(trace=trace, coverage=True)
    invoker = _Invoker(root)

    def stop_before_compiling(_script: str) -> SubprocessResult:
        (edam,) = simulation_build_slot(handle, variant.name).rglob("*.eda.yml")
        shutil.copytree(edam.parent, seen)
        return SubprocessResult(returncode=1)

    invoker.build_stage = stop_before_compiling
    provenance = seen.with_name("BOOLEY-SOURCE.txt")
    provenance.write_text(
        f"release={PINNED_VERILATOR.tag}\nsource_revision={PINNED_VERILATOR.commit}\n",
        encoding="utf-8",
    )
    execution = VerilatorCoverageExecution(
        handle, invoke=invoker, options=SimulationOptions(), provenance_path=provenance
    )
    target = CoverageTarget(handle.identity, handle.selector, "top", "hdl_testbench", ())
    execution.build(SimulationBuildRequest(target, variant, VERILATOR_COVERAGE_INSTRUMENTATION))
    return seen


@pytest.mark.skipif(os.name == "nt", reason="Verilator coverage builds run in the POSIX Sandbox")
@pytest.mark.usefixtures("real_fusesoc")
@pytest.mark.parametrize("trace", [False, True], ids=["plain", "trace"])
@pytest.mark.parametrize("relocated", [False, True], ids=["default-dir", "relocated-dir"])
def test_isolated_coverage_build_resolves_in_place(
    tmp_path: Path, trace: bool, relocated: bool
) -> None:
    """Coverage builds read only listed headers and name sources by Project path."""
    root = _write_project(tmp_path / "proj", dependency=True, relocated=relocated)
    seen = _coverage_build_description(root, tmp_path / "seen", trace=trace)
    (edam,) = seen.glob("*.eda.yml")
    resolved = parse_edam(edam, target="sim_verilator", vlnv="acme:lib:design:1")
    folders = [folder.resolve() for folder in resolved.rtl_include_dirs]
    assert folders
    assert all(folder.is_relative_to(seen.resolve()) for folder in folders)
    assert _holds(folders, "listed.vh")
    assert not _holds(folders, "unlisted.vh")
    # The names Verilator records (hence coverage point IDs) do not depend on the checkout.
    assert str(root) not in _recipe_text(seen)
    request = prepare_coverage_collection(
        _handle(root, "sim_verilator"),
        selected_tests=(),
        artifact_root=tmp_path / "artifacts",
        trace=trace,
    )
    compiled = {s.path for s in request.target.sources if s.kind == "rtl"}
    headers = {
        (s.native_path, s.path)
        for s in request.target.sources
        if s.kind == "foreign" and s.export_qualified
    }
    assert compiled == {"rtl/top.v", "dep/dep.v"}
    assert headers == {
        ("src/acme_lib_design_1/rtl/inc/listed.vh", "rtl/inc/listed.vh"),
        ("src/acme_lib_design_1/rtl/inc/keep.vh", "rtl/inc/keep.vh"),
        ("src/acme_lib_dep_1/dep/inc/dep.vh", "dep/inc/dep.vh"),
    }
    assert not any(s.export_qualified for s in request.target.sources if s.kind == "rtl")
    exports = {Path(f.name).parts[:2] for f in resolved.files if f.is_include}
    assert exports == {("src", "acme_lib_design_1"), ("src", "acme_lib_dep_1")}
