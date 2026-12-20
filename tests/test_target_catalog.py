"""Contract tests for the Project-scoped Target catalog."""

from __future__ import annotations

import re
import textwrap
from pathlib import Path
from typing import Any

import pytest
from fusesoc.coremanager import CoreManager

from booley.core import doctor_selftest
from booley.core.booley_dir import BooleyPaths
from booley.flows.baseline_worktree import baseline_worktree
from booley.fusesoc import core_schema, target_setup, target_sources
from booley.targets.catalog import PreparedTargetSelection, TargetCatalog
from booley.targets.domain import (
    AmbiguousTargetError,
    CoreSources,
    DuplicateTargetError,
    ForeignTargetHandleError,
    FuseSocError,
    IncompatibleTargetError,
    StaleTargetCatalogError,
    TargetRef,
    TargetResolutionError,
    UnknownTargetError,
)
from tests.fusesoc_test_support import count_core_reads, write_comparison_project
from tests.subprocess_budget import run_bounded_child


def _write_core(root: Path, filename: str, vlnv: str, targets: str) -> Path:
    path = root / filename
    target_block = textwrap.indent(textwrap.dedent(targets).strip() + "\n", "  ")
    path.write_text(
        "CAPI=2:\n"
        f"name: {vlnv}\n"
        "filesets:\n"
        "  rtl:\n"
        "    files:\n"
        "      - target_lint_a ? (rtl/a.sv)\n"
        "      - target_lint_b ? (rtl/b.sv)\n"
        "targets:\n" + target_block,
        encoding="utf-8",
    )
    return path


def _git(root: Path, *args: str) -> str:
    result = run_bounded_child(["git", *args], cwd=root, check=True)
    return result.stdout.strip()


def _init_repository(root: Path) -> None:
    root.mkdir()
    _git(root, "init", "-b", "main")
    _git(root, "config", "user.name", "Test")
    _git(root, "config", "user.email", "test@example.invalid")


@pytest.fixture
def project(tmp_path: Path) -> Path:
    (tmp_path / "rtl").mkdir()
    (tmp_path / "rtl" / "a.sv").write_text("module a; endmodule\n", encoding="utf-8")
    (tmp_path / "rtl" / "b.sv").write_text("module b; endmodule\n", encoding="utf-8")
    _write_core(
        tmp_path,
        "alpha.core",
        "acme:ip:alpha:1.0",
        """
        lint_a:
          flow: lint
          flow_options: {tool: verilator}
          filesets: [rtl]
          toplevel: a
        lint_b:
          flow: lint
          flow_options: {tool: verilator}
          filesets: [rtl]
          toplevel: b
        sim:
          flow: sim
          flow_options: {tool: icarus}
          filesets: [rtl]
          toplevel: a
        lint_private:
          flow: lint
          flow_options:
            tool: verilator
            booley: {doctor_selftest: true}
          filesets: [rtl]
          toplevel: a
        """,
    )
    _write_core(
        tmp_path,
        "beta.core",
        "acme:ip:beta:1.0",
        """
        sim:
          flow: sim
          flow_options: {tool: verilator}
          filesets: [rtl]
          toplevel: b
        """,
    )
    return tmp_path


def test_catalog_selects_and_lists_from_one_snapshot(project: Path) -> None:
    catalog = TargetCatalog.build(project)

    assert [handle.name for handle in catalog.list(for_flow="lint")] == ["lint_a", "lint_b"]
    assert catalog.select("alpha#sim", for_flow="sim").identity == "acme:ip:alpha:1.0#sim"
    with pytest.raises(AmbiguousTargetError):
        catalog.select("sim")
    with pytest.raises(IncompatibleTargetError):
        catalog.select("lint_a", for_flow="sim")
    with pytest.raises(UnknownTargetError):
        catalog.select("lint_private")


def test_catalog_rejects_duplicate_canonical_target_identities(project: Path) -> None:
    catalog = TargetCatalog.build(project)

    with pytest.raises(DuplicateTargetError, match=r"'lint_a'.*already selected by 'lint_a'"):
        catalog.select_many("lint_a,lint_a", for_flow="lint")
    with pytest.raises(
        DuplicateTargetError, match=r"'alpha#lint_a'.*acme:ip:alpha:1.0#lint_a.*'lint_a'"
    ):
        catalog.select_many("lint_a,alpha#lint_a", for_flow="lint")


def test_sim_selection_error_names_supported_tool_declarations(tmp_path: Path) -> None:
    _write_core(
        tmp_path,
        "missing-tool.core",
        "acme:ip:missing:1.0",
        """
        sim_missing:
          flow: sim
          filesets: []
          toplevel: top
        """,
    )

    with pytest.raises(IncompatibleTargetError) as exc:
        TargetCatalog.build(tmp_path).select("sim_missing", for_flow="sim")

    message = str(exc.value)
    assert "flow_options.tool" in message
    assert "default_tool" in message
    assert "Verilator or Icarus" in message


def test_catalog_select_many_preserves_authored_order(project: Path) -> None:
    selected = TargetCatalog.build(project).select_many("lint_b,lint_a", for_flow="lint")

    assert [handle.name for handle in selected] == ["lint_b", "lint_a"]


def test_unrelated_malformed_core_does_not_hide_valid_targets(project: Path) -> None:
    (project / "broken.core").write_text("CAPI=2:\n- not\n- a\n- mapping\n", encoding="utf-8")
    (project / "unreadable.core").write_bytes(b"CAPI=2:\nname: \xff\n")

    catalog = TargetCatalog.build(project)

    assert catalog.select("lint_a").identity == "acme:ip:alpha:1.0#lint_a"
    # Inspection still refuses a Project with an unreadable core, as its own read did.
    with pytest.raises(FuseSocError, match=r"could not read \.core .*unreadable\.core"):
        catalog.inspect(catalog.select("lint_a"))


def test_catalog_rejects_same_root_drift(project: Path) -> None:
    catalog = TargetCatalog.build(project)
    handle = catalog.select("lint_a")
    (project / "alpha.core").write_text(
        (project / "alpha.core").read_text(encoding="utf-8") + "\n# changed\n", encoding="utf-8"
    )

    with pytest.raises(StaleTargetCatalogError):
        catalog.list()
    with pytest.raises(StaleTargetCatalogError):
        catalog.select("lint_a")
    with pytest.raises(StaleTargetCatalogError):
        catalog.inspect(handle)
    with pytest.raises(StaleTargetCatalogError):
        catalog.core_closure([handle])
    with pytest.raises(StaleTargetCatalogError):
        target_setup.setup_command_for_handle(handle, build_root=project / "build")


def test_catalog_rejects_handle_from_another_snapshot(project: Path) -> None:
    first = TargetCatalog.build(project)
    handle = first.select("lint_a")
    (project / "alpha.core").write_text(
        (project / "alpha.core").read_text(encoding="utf-8") + "\n# generation two\n",
        encoding="utf-8",
    )
    second = TargetCatalog.build(project)

    with pytest.raises(ForeignTargetHandleError):
        second.inspect(handle)
    with pytest.raises(ForeignTargetHandleError):
        second.core_closure([handle])


def test_catalog_rejects_unknown_flow_filter(project: Path) -> None:
    with pytest.raises(ValueError, match="target-aware"):
        TargetCatalog.build(project).list(for_flow="unknown")


def test_catalog_fails_loudly_when_frozen_document_is_missing(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    catalog = TargetCatalog.build(project)
    # private: discovery and the snapshot read the same cores, so no Project
    # layout reaches this guard; only blanking the snapshot's documents does.
    monkeypatch.setattr(catalog._state, "documents", {})  # pyright: ignore[reportPrivateUsage]

    with pytest.raises(RuntimeError, match="omitted declaration document"):
        catalog.list()


def test_catalog_reuses_condition_safe_inspection(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    managers = 0
    resolutions = 0
    real_manager = core_schema.IgnoringCoreManager
    real_get_depends = core_schema.IgnoringCoreManager.get_depends

    def counting_manager(*args, **kwargs):
        nonlocal managers
        managers += 1
        return real_manager(*args, **kwargs)

    def counting_get_depends(self, *args, **kwargs):
        nonlocal resolutions
        resolutions += 1
        return real_get_depends(self, *args, **kwargs)

    monkeypatch.setattr(real_manager, "get_depends", counting_get_depends)
    monkeypatch.setattr(core_schema, "IgnoringCoreManager", counting_manager)
    catalog = TargetCatalog.build(project)
    a = catalog.select("lint_a")
    b = catalog.select("lint_b")

    observed = [catalog.inspect(handle).rtl_files for handle in (a, b, a)]

    assert observed == [("rtl/a.sv",), ("rtl/b.sv",), ("rtl/a.sv",)]
    assert managers == 1
    assert resolutions == 2


def test_cached_inspection_mappings_are_deeply_immutable(project: Path) -> None:
    catalog = TargetCatalog.build(project)
    handle = catalog.select("lint_a")
    inspection = catalog.inspect(handle)

    with pytest.raises(TypeError):
        inspection.flow_options["tool"] = "other"  # type: ignore[index]
    with pytest.raises(TypeError):
        inspection.inputs[0].attributes["mutated"] = True  # type: ignore[index]

    cached = catalog.inspect(handle)
    assert cached.flow_options["tool"] == "verilator"
    assert "mutated" not in cached.inputs[0].attributes


@pytest.mark.parametrize(
    ("target_body", "expected_flow", "expected_tool"),
    (
        (
            "flow: sim\nflow_options:\n  tool: verilator\n  make_options: [OPT_FAST=-O3]",
            ("OPT_FAST=-O3",),
            (),
        ),
        ("default_tool: verilator\ntools:\n  verilator:\n    make_options: [-j7]", (), ("-j7",)),
    ),
    ids=("modern-flow-api", "legacy-tool-api"),
)
def test_inspection_exposes_condition_selected_backend_options(
    tmp_path: Path,
    target_body: str,
    expected_flow: tuple[str, ...],
    expected_tool: tuple[str, ...],
) -> None:
    (tmp_path / "rtl").mkdir()
    (tmp_path / "rtl" / "a.sv").write_text("module a; endmodule\n", encoding="utf-8")
    _write_core(
        tmp_path,
        "options.core",
        "acme:ip:options:1.0",
        f"sim:\n{textwrap.indent(target_body, '  ')}\n  filesets: [rtl]\n  toplevel: a\n",
    )

    catalog = TargetCatalog.build(tmp_path)
    inspection = catalog.inspect(catalog.select("sim", for_flow="sim"))

    assert tuple(inspection.flow_options.get("make_options", ())) == expected_flow
    assert tuple(inspection.tool_options.get("make_options", ())) == expected_tool


def test_inspection_normalizes_windows_fileset_paths_on_posix(tmp_path: Path) -> None:
    (tmp_path / "rtl").mkdir()
    (tmp_path / "rtl" / "a.sv").write_text("module a; endmodule\n", encoding="utf-8")
    (tmp_path / "portable.core").write_text(
        "CAPI=2:\n"
        "name: acme:portable:path:1.0\n"
        "filesets:\n"
        "  rtl:\n"
        "    files: ['rtl\\\\a.sv']\n"
        "targets:\n"
        "  lint:\n"
        "    flow: lint\n"
        "    flow_options: {tool: verilator}\n"
        "    filesets: [rtl]\n"
        "    toplevel: a\n",
        encoding="utf-8",
    )

    catalog = TargetCatalog.build(tmp_path)
    inspection = catalog.inspect(catalog.select("lint", for_flow="lint"))

    assert inspection.rtl_files == ("rtl/a.sv",)


def test_real_baseline_worktree_receives_an_independent_catalog(tmp_path: Path) -> None:
    root = tmp_path / "project"
    _init_repository(root)
    (root / ".booley").mkdir()
    (root / ".gitignore").write_text("/.booley/\n", encoding="utf-8")
    (root / "rtl").mkdir()
    (root / "rtl" / "a.sv").write_text("module a; endmodule\n", encoding="utf-8")
    _write_core(
        root,
        "design.core",
        "acme:worktree:design:1.0",
        """
        lint:
          flow: lint
          flow_options: {tool: verilator}
          filesets: [rtl]
          toplevel: baseline_top
        """,
    )
    _git(root, "add", ".")
    _git(root, "commit", "-m", "baseline")
    baseline_sha = _git(root, "rev-parse", "HEAD")
    core = root / "design.core"
    core.write_text(
        core.read_text(encoding="utf-8").replace("baseline_top", "active_top"), encoding="utf-8"
    )
    _git(root, "add", "design.core")
    _git(root, "commit", "-m", "active")
    active_catalog = TargetCatalog.build(root)
    active = active_catalog.select("lint")

    with baseline_worktree(root, baseline_sha) as checkout:
        baseline_catalog = TargetCatalog.build(checkout)
        baseline = baseline_catalog.select("lint")

        assert active.declared_toplevel == "active_top"
        assert baseline.declared_toplevel == "baseline_top"
        assert baseline.project_root == checkout.resolve()
        with pytest.raises(ForeignTargetHandleError):
            active_catalog.inspect(baseline)
        with pytest.raises(ForeignTargetHandleError):
            target_setup.require_current_target_handle(active, project_root=baseline.project_root)


def test_external_booley_directory_does_not_retarget_catalog_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    external = tmp_path / "project-data"
    external.mkdir()
    monkeypatch.setenv("BOOLEY_DIR", str(external))
    (checkout / "rtl").mkdir()
    (checkout / "rtl" / "a.sv").write_text("module a; endmodule\n", encoding="utf-8")
    _write_core(
        checkout,
        "external.core",
        "acme:external:checkout:1.0",
        """
        lint:
          flow: lint
          flow_options: {tool: verilator}
          filesets: [rtl]
          toplevel: a
        """,
    )

    catalog = TargetCatalog.build(checkout)
    handle = catalog.select("lint", for_flow="lint")

    assert BooleyPaths.for_checkout(checkout).checkout_dir == external.resolve()
    assert handle.project_root == checkout.resolve()
    assert handle.core_file == (checkout / "external.core").resolve()


def test_prospective_surface_refresh_rebuilds_its_catalog(tmp_path: Path) -> None:
    prospective = tmp_path / "prospective"
    (prospective / "rtl").mkdir(parents=True)
    (prospective / "rtl" / "a.sv").write_text("module a; endmodule\n", encoding="utf-8")
    (prospective / "rtl" / "b.sv").write_text("module b; endmodule\n", encoding="utf-8")
    _write_core(
        prospective,
        "surface.core",
        "acme:surface:prospective:1.0",
        """
        sim:
          flow: sim
          flow_options: {tool: icarus}
          filesets: [rtl]
          toplevel: a
        """,
    )
    catalog = TargetCatalog.build(prospective)
    handle = catalog.select("sim", for_flow="sim")
    _write_core(
        prospective,
        "provider-composed.core",
        "acme:provider:composed:1.0",
        """
        lint:
          flow: lint
          flow_options: {tool: verilator}
          filesets: [rtl]
          toplevel: b
        """,
    )
    with pytest.raises(StaleTargetCatalogError):
        catalog.inspect(handle)
    refreshed = TargetCatalog.build(prospective)
    assert refreshed.select("lint", for_flow="lint").identity.endswith("#lint")


def test_inspection_rejects_invalid_parameter_before_missing_source_deferral(
    tmp_path: Path,
) -> None:
    (tmp_path / "invalid.core").write_text(
        "CAPI=2:\n"
        "name: acme:ip:invalid:1.0\n"
        "filesets:\n"
        "  rtl: {files: [rtl/not-yet-authored.sv]}\n"
        "parameters:\n"
        "  ENABLE_ZBB: {datatype: int, paramtype: vlogparam, default: 0}\n"
        "targets:\n"
        "  lint_new:\n"
        "    flow: lint\n"
        "    flow_options: {tool: verilator}\n"
        "    filesets: [rtl]\n"
        "    parameters: [ENABLE_ZBB=not-an-int]\n"
        "    toplevel: future\n",
        encoding="utf-8",
    )

    catalog = TargetCatalog.build(tmp_path)

    with pytest.raises(FuseSocError, match="invalid literal"):
        catalog.inspect(catalog.select("lint_new"))


def test_inspection_resolves_parameter_supplied_by_dependency(tmp_path: Path) -> None:
    (tmp_path / "rtl").mkdir()
    (tmp_path / "rtl" / "top.sv").write_text("module top; endmodule\n", encoding="utf-8")
    (tmp_path / "dependency.core").write_text(
        "CAPI=2:\n"
        "name: acme:ip:dependency:1.0\n"
        "parameters:\n"
        "  WIDTH: {datatype: int, paramtype: vlogparam, default: 8}\n"
        "targets:\n"
        "  default: {parameters: [WIDTH]}\n",
        encoding="utf-8",
    )
    (tmp_path / "top.core").write_text(
        "CAPI=2:\n"
        "name: acme:ip:top:1.0\n"
        "filesets:\n"
        "  rtl: {files: [rtl/top.sv], depend: [acme:ip:dependency:1.0]}\n"
        "targets:\n"
        "  lint:\n"
        "    flow: lint\n"
        "    flow_options: {tool: verilator}\n"
        "    filesets: [rtl]\n"
        "    parameters: [WIDTH=16]\n"
        "    toplevel: top\n",
        encoding="utf-8",
    )

    inspection = TargetCatalog.build(tmp_path).inspect(
        TargetCatalog.build(tmp_path).select("lint")
    )

    assert inspection.parameters["WIDTH"]["default"] == 16


def test_handle_setup_does_not_resolve_selector_again(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(doctor_selftest.INTERNAL_KIND_ENV, doctor_selftest.BAD_KIND)
    handle = TargetCatalog.build(project).select("lint_private", for_flow="lint")
    # Selecting the token again without Doctor authority would hide the Target.
    monkeypatch.delenv(doctor_selftest.INTERNAL_KIND_ENV)

    command = target_setup.setup_command_for_handle(handle, build_root=project / "build")

    assert handle.doctor_private is True
    assert command[-3:] == ["--target", "lint_private", "acme:ip:alpha:1.0"]


def test_builtin_lint_fixture_is_visible_only_to_its_self_test(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vlnv = "booley:doctor:lint_fail_fixture:0"
    selectors = doctor_selftest.LINT_FIXTURE_SELECTORS
    for kind in (None, "good", doctor_selftest.BAD_KIND):
        monkeypatch.delenv(doctor_selftest.INTERNAL_KIND_ENV, raising=False)
        if kind is not None:
            monkeypatch.setenv(doctor_selftest.INTERNAL_KIND_ENV, kind)
        catalog = TargetCatalog.build(project)
        assert vlnv not in {handle.vlnv for handle in catalog.list(include_rejected=True)}
        for selector in selectors.values():
            with pytest.raises(UnknownTargetError):
                catalog.select(selector)

    monkeypatch.setenv(doctor_selftest.INTERNAL_KIND_ENV, doctor_selftest.LINT_FIXTURE_KIND)
    catalog = TargetCatalog.build(project)
    for family, selector in selectors.items():
        handle = catalog.select(selector, for_flow="lint")
        assert (handle.vlnv, handle.eda_tool, handle.doctor_private) == (vlnv, family, True)
        command = target_setup.setup_command_for_handle(handle, build_root=project / "build")
        roots = [command[i + 1] for i, arg in enumerate(command) if arg == "--cores-root"]
        assert str(doctor_selftest.lint_fixture_root()) in roots


@pytest.mark.parametrize("eda_tool", ["verible", "veriblelint"])
@pytest.mark.parametrize("missing", [False, True])
def test_mixed_lint_unfiltered_conditional_inputs_control(tmp_path, eda_tool, missing):
    for filename in ("top.sv", "rules.cfg", "waivers.txt"):
        (tmp_path / filename).write_text("module top; endmodule\n" if filename == "top.sv" else "")
    selection = (
        f"default_tool: {eda_tool}"
        if missing
        else f"flow_options: {{tool: {eda_tool}, ruleset: all}}"
    )
    (tmp_path / "conditional.core").write_text(
        "CAPI=2:\nname: acme:ip:conditional:1.0\nfilesets:\n  rtl:\n    files: [top.sv]\n    file_type: systemVerilogSource\n  config:\n    files:\n      - rules.cfg: {file_type: veribleLintRules}\n      - waivers.txt: {file_type: veribleLintWaiver}\ntargets:\n  lint_style:\n    flow: lint\n"
        f"    {selection}\n    filesets: [rtl, 'tool_{eda_tool} ? (config)']\n    toplevel: top\n"
    )
    catalog = TargetCatalog.build(tmp_path)
    handle = catalog.select("lint_style")
    inspection = catalog.inspect(handle)
    assert handle.eda_tool == eda_tool
    assert {item.path for item in inspection.inputs} == {"top.sv", "rules.cfg", "waivers.txt"}
    assert inspection.eda_tool == eda_tool
    if not missing:
        assert inspection.flow_options["tool"] == eda_tool
        assert inspection.flow_options["ruleset"] == "all"


def test_authored_flag_selects_parameter_and_dependency(tmp_path):
    import yaml

    (tmp_path / "dependency.sv").write_text("module dependency; endmodule\n")
    (tmp_path / "top.sv").write_text("module top; endmodule\n")
    (tmp_path / "conditional_tb.sv").write_text("module conditional_tb; endmodule\n")

    (tmp_path / "dep.core").write_text(
        "CAPI=2:\n"
        + yaml.safe_dump(
            {
                "name": "proof:param:dependency:1",
                "parameters": {"W": {"datatype": "int", "paramtype": "vlogparam", "default": 4}},
                "filesets": {"rtl": {"files": ["dependency.sv"]}},
                "targets": {"default": {"parameters": ["W"], "filesets": ["rtl"]}},
            }
        )
    )
    (tmp_path / "top.core").write_text(
        "CAPI=2:\n"
        + yaml.safe_dump(
            {
                "name": "proof:param:conditional:1",
                "filesets": {
                    "rtl": {
                        "files": ["top.sv", {"owned ? (conditional_tb.sv)": {"tags": ["tb"]}}],
                        "depend": ["owned ? (proof:param:dependency:1)"],
                    }
                },
                "targets": {
                    "sim": {
                        "flow": "sim",
                        "flow_options": {"tool": "verilator"},
                        "flags": {"owned": True},
                        "filesets": ["rtl"],
                        "parameters": ["owned ? (W)"],
                        "toplevel": "top",
                    }
                },
            }
        )
    )
    catalog = TargetCatalog.build(tmp_path)
    handle = catalog.select("sim", for_flow="sim")
    inspection = catalog.inspect(handle)
    assert inspection.parameters["W"]["default"] == 4
    assert {item.path for item in inspection.inputs} == {"top.sv", "dependency.sv"}
    ref = TargetRef("sim", "proof:param:conditional:1", tmp_path / "top.core")
    sources = target_sources.target_source_files_for_ref(tmp_path, ref)
    assert "conditional_tb.sv" in sources.tb_files
    assert "top.sv" in sources.rtl_source_files


def _category_sim_core(root: Path) -> None:
    """Typed harnesses share the source directory and default/lint filesets."""
    (root / "shared").mkdir(exist_ok=True)
    for name in ("dut.sv", "tb.sv", "main.cpp", "driver.c", "api.h", "unused.cpp"):
        (root / "shared" / name).write_text("// source\n")
    (root / "design.core").write_text("""CAPI=2:
name: ::category:0
filesets:
  rtl: {files: [shared/dut.sv], file_type: systemVerilogSource}
  tb: {files: [shared/tb.sv], file_type: systemVerilogSource, tags: [tb]}
  harness:
    files:
      - shared/main.cpp
      - shared/api.h: {is_include_file: true}
      - shared/driver.c: {file_type: cSource}
      - target_other ? (shared/unused.cpp)
    file_type: cppSource
targets:
  default: {filesets: [rtl, harness], toplevel: dut}
  sim:
    flow: sim
    flow_options: {tool: verilator}
    filesets: [rtl, tb, harness]
    toplevel: tb
  lint:
    flow: lint
    flow_options: {tool: verilator}
    filesets: [rtl, harness]
    toplevel: dut
  broken_synth:
    default_tool: yosys
    filesets: [undefined]
""")


def test_typed_sim_harness_roles_preserve_selected_compile_inputs(tmp_path):
    _category_sim_core(tmp_path)
    catalog = TargetCatalog.build(tmp_path)
    for name in ("sim", "lint"):
        inspection = catalog.inspect(catalog.select(name))
        assert inspection.rtl_files == ("shared/dut.sv",)
        assert {"shared/main.cpp", "shared/driver.c"} <= set(inspection.tb_files)
        assert "shared/unused.cpp" not in {item.path for item in inspection.inputs}
        header = next(item for item in inspection.inputs if item.path == "shared/api.h")
        assert header.is_include
        assert "tb" in header.tags
        assert (
            next(item for item in inspection.inputs if item.path == "shared/driver.c").file_type
            == "cSource"
        )
    sources = target_sources.classified_sources(tmp_path, strict=True)
    assert sources.rtl_source_files == ("shared/dut.sv",)
    assert set(sources.tb_files) == {
        "shared/tb.sv",
        "shared/main.cpp",
        "shared/api.h",
        "shared/driver.c",
        "shared/unused.cpp",
    }


def test_explicit_role_wins_over_sim_inference_and_conflicts_refuse(tmp_path):
    _category_sim_core(tmp_path)
    core = tmp_path / "design.core"
    core.write_text(
        core.read_text().replace("- shared/main.cpp", "- shared/main.cpp: {tags: [rtl]}")
    )
    sources = target_sources.classified_sources(tmp_path, strict=True)
    assert "shared/main.cpp" in sources.rtl_source_files
    catalog = TargetCatalog.build(tmp_path)
    inspection = catalog.inspect(catalog.select("sim"))
    assert "shared/main.cpp" in inspection.rtl_files
    core.write_text(
        core.read_text().replace("files: [shared/tb.sv]", "files: [shared/tb.sv, shared/main.cpp]")
    )
    with pytest.raises(FuseSocError, match=r"conflicting source roles.*main.cpp"):
        target_sources.classified_sources(tmp_path, strict=True)


def test_prepared_omitted_selection_is_opt_in(project):
    assert PreparedTargetSelection.resolve(project, "", for_flow="lint").handles == ()
    assert TargetCatalog.build(project).select_many("") == ()
    selection = PreparedTargetSelection.resolve(project, "alpha#sim", for_flow="sim")
    assert selection.target_arg == "alpha#sim" and not selection.automatic


@pytest.mark.parametrize(
    ("flow", "eligible"),
    [("lint", "lint_a, lint_b"), ("sim", "alpha#sim, beta#sim"), ("synth", "(none)")],
)
def test_prepared_omission_rejects_zero_or_many_with_eligible_selectors(project, flow, eligible):
    with pytest.raises(TargetResolutionError, match=f"Eligible Targets: {re.escape(eligible)}$"):
        PreparedTargetSelection.resolve(project, "", for_flow=flow, select_omitted=True)


def test_prepared_sole_omission_keeps_one_snapshot(project):
    (project / "beta.core").unlink()
    selection = PreparedTargetSelection.resolve(project, "", for_flow="sim", select_omitted=True)
    assert selection.automatic
    assert selection.handles == (selection.catalog.select("sim", for_flow="sim"),)
    assert selection.target_arg == "sim"
    assert selection.matches(project, "sim")
    assert not selection.matches(project, "")


def test_inspection_failure_names_unprovided_dependency(tmp_path: Path) -> None:
    (tmp_path / "top.core").write_bytes(
        b"CAPI=2:\nname: acme:lib:top:0\nfilesets:\n  rtl:\n    depend: ['>=::vlog_tb_utils:1.1']\n"
        b"targets:\n  sim:\n    flow: sim\n    flow_options: {tool: verilator}\n"
        b"    filesets: [rtl]\n"
    )
    catalog = TargetCatalog.build(tmp_path)

    with pytest.raises(FuseSocError) as excinfo:
        catalog.inspect(catalog.select("sim"))

    assert str(excinfo.value).endswith(
        "\n"
        "no Project .core provides '>=::vlog_tb_utils:1.1': the Sandbox has no FuseSoC libraries "
        "and cannot fetch them; copy it into the repository as a .core, or drop the depend: "
        "(check first whether the testbench guards its use with an `ifdef` or defines the module "
        "itself)"
    )


@pytest.mark.parametrize("case", ["conditional", "version", "rejected", "inherited"])
def test_static_inventory_and_active_inspection_answer_apart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    root = write_comparison_project(tmp_path, case)
    catalog = TargetCatalog.build(root)
    handle = catalog.select("sim")

    with monkeypatch.context() as patch:
        reads = count_core_reads(patch)
        if case in {"version", "rejected"}:
            with pytest.raises(FuseSocError, match="could not inspect Target"):
                catalog.inspect(handle)
            active = None
        else:
            active = [(item.path, item.tags) for item in catalog.inspect(handle).inputs]
        assert reads == [], f"catalog.inspect re-read .core files: {reads}"

    if case == "conditional":
        assert active == [("rtl/dut.sv", ()), ("tb/vl.sv", ("tb",))]
        assert target_sources.classified_sources(root).tb_files == ("tb/ic.sv", "tb/vl.sv")
        assert target_sources.explicit_target_sources(root, handle) == CoreSources(
            rtl_source_files=("rtl/dut.sv",), tb_files=("tb/vl.sv", "tb/ic.sv")
        )
    elif case == "inherited":
        assert active == [("dep/tb/harness.cpp", ("tb",)), ("rtl/top.sv", ())]
        assert target_sources.classified_sources(root).tb_files == ("dep/tb/harness.cpp",)
        assert target_sources.explicit_target_sources(root, handle) == CoreSources(
            rtl_source_files=("dep/tb/harness.cpp", "rtl/top.sv"), tb_files=()
        )
    else:
        closure = catalog.core_closure([handle])
        assert closure is not None
        assert root / "dep" / "dep.core" in closure
        assert catalog.unprovided_dependencies(handle) == ()
    if case == "rejected":
        rejection = core_schema.fusesoc_core_rejection(root / "dep" / "dep.core")
        assert rejection is not None
        assert "bogus" in rejection.message


def test_first_inspection_refuses_a_core_edited_while_fusesoc_scans(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # FuseSoC scans the live cores while this catalog's documents classify them, so a
    # core edited in between would mix two generations of the Project (#6983).
    root = write_comparison_project(tmp_path, "inherited")
    catalog = TargetCatalog.build(root)
    handle = catalog.select("sim")
    add_library = CoreManager.add_library

    def edit_then_scan(manager: CoreManager, *args: Any, **kwargs: Any) -> None:
        with (root / "dep" / "dep.core").open("a", encoding="utf-8", newline="\n") as core:
            core.write("# edited\n")
        add_library(manager, *args, **kwargs)

    monkeypatch.setattr(CoreManager, "add_library", edit_then_scan)  # FuseSoC, outside Booley

    with pytest.raises(StaleTargetCatalogError, match="is stale"):
        catalog.inspect(handle)


def test_catalog_excludes_fusesoc_rejected_cores_from_runnable_listings(tmp_path: Path) -> None:
    (tmp_path / "01_bad.core").write_bytes(
        b"CAPI=2:\nname: acme:ip:demo:1.0\nfilesets:\n  tb:\n    depend:\n"
        b"targets:\n"
        b"  sim:\n    flow: sim\n    flow_options: {tool: verilator}\n    filesets: [tb]\n"
        b"  bad_only:\n    flow: sim\n    flow_options: {tool: verilator}\n    filesets: [tb]\n"
    )
    (tmp_path / "02_good.core").write_bytes(
        b"CAPI=2:\nname: acme:ip:demo:2.0\n"
        b"targets:\n  sim:\n    flow: sim\n    flow_options: {tool: verilator}\n"
    )

    catalog = TargetCatalog.build(tmp_path)
    assert [handle.identity for handle in catalog.list()] == ["acme:ip:demo:2.0#sim"]
    assert catalog.list()[0].selector == "sim"
    assert catalog.select("sim").identity == "acme:ip:demo:2.0#sim"
    assert catalog.rejected_cores() == {
        (tmp_path / "01_bad.core").resolve(): "filesets.tb.depend must be array"
    }
    assert catalog.select("bad_only").core_file == (tmp_path / "01_bad.core").resolve()
    assert any(handle.name == "bad_only" for handle in catalog.list(include_rejected=True))
    selected = PreparedTargetSelection.resolve(tmp_path, "", for_flow="sim", select_omitted=True)
    assert [handle.identity for handle in selected.handles] == ["acme:ip:demo:2.0#sim"]


def test_catalog_select_unknown_omits_rejected_and_malformed_yaml_warns(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    (tmp_path / "01_bad.core").write_bytes(
        b"CAPI=2:\nname: acme:ip:demo:1.0\nfilesets:\n  tb:\n    depend:\n"
        b"targets:\n"
        b"  sim:\n    flow: sim\n    flow_options: {tool: verilator}\n    filesets: [tb]\n"
        b"  bad_only:\n    flow: sim\n    flow_options: {tool: verilator}\n    filesets: [tb]\n"
    )
    (tmp_path / "02_good.core").write_bytes(
        b"CAPI=2:\nname: acme:ip:demo:2.0\n"
        b"targets:\n  sim:\n    flow: sim\n    flow_options: {tool: verilator}\n"
    )
    (tmp_path / "03_yaml.core").write_bytes(b"CAPI=2:\nname: acme:ip:yaml:1.0\ntargets: [bad\n")

    with caplog.at_level("WARNING"):
        catalog = TargetCatalog.build(tmp_path)

    assert (tmp_path / "03_yaml.core").resolve() in catalog.rejected_cores()
    assert any("skipping unreadable core" in rec.message for rec in caplog.records)
    assert catalog.select("sim", include_rejected=True).identity == "acme:ip:demo:1.0#sim"

    with pytest.raises(UnknownTargetError) as bare_exc:
        catalog.select("nonexistent")
    assert "sim" in str(bare_exc.value)
    assert "bad_only" not in str(bare_exc.value)

    with pytest.raises(UnknownTargetError) as qual_exc:
        catalog.select("nonexistent#sim")
    assert "acme:ip:demo:1.0" not in str(qual_exc.value)


def test_closure_and_inspect_exclude_outside_root_symlinked_dependency(tmp_path: Path) -> None:
    outside, project = tmp_path / "outside", tmp_path / "project"
    outside.mkdir()
    project.mkdir()
    (outside / "ext.sv").write_bytes(b"module ext; endmodule\n")
    (outside / "ext.core").write_bytes(
        b"CAPI=2:\nname: acme:lib:ext:0\nfilesets: {rtl: {files: [ext.sv]}}\n"
        b"targets: {default: {filesets: [rtl]}}\n"
    )
    (project / "top.sv").write_bytes(b"module top; endmodule\n")
    (project / "top.core").write_bytes(
        b"CAPI=2:\nname: acme:lib:top:0\nfilesets: {rtl: {files: [top.sv], depend: [acme:lib:ext]}}\n"
        b"targets: {sim: {flow: sim, flow_options: {tool: verilator}, filesets: [rtl], toplevel: top}}\n"
    )
    try:
        (project / "ip").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks unavailable")
    catalog = TargetCatalog.build(project)
    handle = catalog.select("sim")
    assert catalog.inspect(handle).toplevel == "top"
    assert catalog.core_closure([handle]) == frozenset({(project / "top.core").resolve()})


def test_closure_and_inspect_exclude_leftover_projected_core(tmp_path: Path) -> None:
    (tmp_path / "top.sv").write_bytes(b"module top; endmodule\n")
    (tmp_path / "dep.sv").write_bytes(b"module dep; endmodule\n")
    (tmp_path / "top.core").write_bytes(
        b"CAPI=2:\nname: acme:lib:top:0\nfilesets: {rtl: {files: [top.sv], depend: [acme:lib:dep]}}\n"
        b"targets: {sim: {flow: sim, flow_options: {tool: verilator}, filesets: [rtl], toplevel: top}}\n"
    )
    (tmp_path / ".booley-projected-dep.core").write_bytes(
        b"CAPI=2:\nname: acme:lib:dep:0\nfilesets: {rtl: {files: [dep.sv]}}\n"
        b"targets: {default: {filesets: [rtl]}}\n"
    )
    catalog = TargetCatalog.build(tmp_path)
    handle = catalog.select("sim")
    assert catalog.inspect(handle).toplevel == "top"
    assert catalog.core_closure([handle]) == frozenset({(tmp_path / "top.core").resolve()})


def test_inspect_with_sim_dependencies_does_not_scale_quadratically(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "top.sv").write_bytes(b"module top; endmodule\n")
    (tmp_path / "dep.sv").write_bytes(b"module dep; endmodule\n")
    (tmp_path / "dep.core").write_bytes(
        b"CAPI=2:\nname: acme:lib:dep:0\nfilesets: {rtl: {files: [dep.sv]}}\n"
        b"targets: {default: {filesets: [rtl]}}\n"
    )
    (tmp_path / "top.core").write_bytes(
        b"CAPI=2:\nname: acme:lib:top:0\nfilesets: {rtl: {files: [top.sv], depend: [acme:lib:dep]}}\n"
        b"targets:\n"
        b"  sim_a: {flow: sim, flow_options: {tool: verilator}, filesets: [rtl], toplevel: top}\n"
        b"  sim_b: {flow: sim, flow_options: {tool: verilator}, filesets: [rtl], toplevel: top}\n"
        b"  lint: {flow: lint, flow_options: {tool: verilator}, filesets: [rtl], toplevel: top}\n"
    )
    managers, solves = 0, 0
    real_manager = core_schema.IgnoringCoreManager
    real_get_depends = real_manager.get_depends

    def counting_manager(*args: Any, **kwargs: Any) -> Any:
        nonlocal managers
        managers += 1
        return real_manager(*args, **kwargs)

    def counting_get_depends(self: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal solves
        solves += 1
        return real_get_depends(self, *args, **kwargs)

    monkeypatch.setattr(core_schema, "IgnoringCoreManager", counting_manager)  # boundary: FuseSoC
    monkeypatch.setattr(real_manager, "get_depends", counting_get_depends)

    catalog = TargetCatalog.build(tmp_path)
    catalog.compile_inputs(catalog.select("sim_a"))
    catalog.inspect(catalog.select("lint"))
    assert managers == 1
    assert solves == 5


def test_strict_classification_rejects_non_string_file_key_and_tolerant_reader_skips_multi_key(
    tmp_path: Path,
) -> None:
    (tmp_path / "bad.core").write_bytes(
        b"CAPI=2:\nname: ::bad:0\nfilesets: {rtl: {files: [{42: {tags: [tb]}}]}}\n"
    )
    with pytest.raises(FuseSocError):
        target_sources.classified_sources(tmp_path, strict=True)
    (tmp_path / "bad.core").unlink()
    (tmp_path / "multi.core").write_bytes(
        b"CAPI=2:\nname: ::multi:0\nfilesets:\n  rtl:\n    files:\n"
        b"      - a.sv\n      - {b.sv: {tags: [tb]}, c.sv: {tags: [rtl]}}\n"
    )
    assert target_sources.all_referenced_files(tmp_path) == ["a.sv"]
