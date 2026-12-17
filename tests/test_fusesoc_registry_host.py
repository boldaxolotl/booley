"""Cases from ``test_fusesoc_registry.py`` that exercise real OS behavior on a Windows host."""

from __future__ import annotations

import json
import textwrap
from pathlib import Path

import pytest

from booley.core.host_shell import quote_arg
from booley.fusesoc import core_schema, target_sources
from booley.fusesoc.core_discovery import (
    core_setup_hazards,
    core_target_doctor_flows,
    core_target_is_doctor_selftest,
    core_target_names,
    discover_cores,
    prepare_core_library_plan,
    read_core,
)
from booley.fusesoc.core_schema import core_schema_errors, core_target_coverage_errors
from booley.fusesoc.launcher import launcher_command
from booley.fusesoc.target_setup import parse_edam, resolve_target_handle, setup_command_for_handle
from booley.fusesoc.target_sources import (
    missing_target_sources_for_ref,
    preflight_target_sources_for_ref,
    target_fileset_names,
    target_parameter_specs,
)
from booley.targets.catalog import TargetCatalog
from booley.targets.domain import FuseSocError, MissingSourceError, TargetResolutionError
from tests.conftest import require_symlinks, symlink_or_skip
from tests.fusesoc_test_support import CORE_TEXT as _CORE_TEXT
from tests.fusesoc_test_support import (
    INHERITED_CORE_TEXT,
    count_core_reads,
    fusesoc_setup_runner,
    symlinked_booley_dir,
    write_comparison_project,
)
from tests.fusesoc_test_support import write_core as _write_core
from tests.test_fusesoc_registry import _handle, _leaf_core, _parsed, _ref, _root_core, _sources


def _missing_sources(project: Path, name: str = "sim") -> list[str]:
    return missing_target_sources_for_ref(_ref(project, name))


def doctor_target_selectors(project_root: Path | str, flow_name: str) -> list[str]:
    return [
        handle.selector
        for handle in TargetCatalog.build(project_root).list()
        if flow_name in handle.doctor_flows
    ]


def doctor_target_seed(project_root: Path | str) -> list[str]:
    return list(
        dict.fromkeys(
            handle.selector
            for handle in TargetCatalog.build(project_root).list()
            if handle.doctor_flows
        )
    )


# Exactly the shape `fusesoc run --setup` emits (captured from the spike).
_EDAM_TEXT = textwrap.dedent(
    """\
    version: 0.2.1
    name: demo_core_0
    toplevel: tb_counter
    parameters:
      TESTID:
        datatype: int
        paramtype: plusarg
        description: test selector
    flow_options:
      tool: verilator
      flatten: false
    files:
    - file_type: systemVerilogSource
      name: src/demo_core_0/rtl/counter_pkg.sv
      core: '::demo_core:0'
    - file_type: systemVerilogSource
      name: src/demo_core_0/rtl/counter.sv
      core: '::demo_core:0'
    - file_type: systemVerilogSource
      tags:
      - tb
      name: src/demo_core_0/tb/tb_counter.sv
      core: '::demo_core:0'
    """
)


class TestDiscovery:
    def test_discovers_authored_cores(self, tmp_path: Path):
        _write_core(tmp_path / "ip")
        _write_core(tmp_path / "ip" / "sub")
        found = discover_cores(tmp_path)
        assert len(found) == 2
        assert all(p.suffix == ".core" for p in found)

    @pytest.mark.parametrize(
        ("skipped", "marker"),
        [
            (("build/demo_core_0", ".runtime/x"), None),  # generated artifacts
            ((".git/objects/ab",), None),
            # FuseSoC's scanner convention: a FUSESOC_IGNORE file excludes its tree.
            (("vendored", "vendored/nested"), "vendored"),
            # Linked / leftover baseline worktrees under .booley/ carry stale VLNV-colliding
            # copies that would shadow the Project Root's cores and drop its Targets.
            ((".booley/common/worktrees/scalar_1bfe1733", ".booley/.baseline-wt-123-abc"), None),
        ],
        ids=["build-and-runtime", "git-internals", "fusesoc-ignore", "booley-state"],
    )
    def test_skips_generated_and_ignored_trees(
        self, tmp_path: Path, skipped: tuple[str, ...], marker: str | None
    ):
        _write_core(tmp_path / "ip")
        for directory in skipped:
            _write_core(tmp_path / directory)
        if marker is not None:
            (tmp_path / marker / "FUSESOC_IGNORE").write_text("", encoding="utf-8")
        assert [p.parent.name for p in discover_cores(tmp_path)] == ["ip"]

    def test_read_core_parses_capi2_header(self, tmp_path: Path):
        doc = read_core(_write_core(tmp_path))
        assert doc["name"] == "::demo_core:0"
        assert set(doc["targets"]) == {"default", "sim"}
        assert core_target_names(doc) == ["sim"]

    def test_read_core_resolves_inheritance_like_fusesoc(self, tmp_path: Path):
        core = _write_core(tmp_path, INHERITED_CORE_TEXT)  # #5077
        fusesoc_doc = core_schema.fusesoc_core_parser().read(str(core))
        assert read_core(core)["targets"]["synth_child"] == fusesoc_doc["targets"]["synth_child"]

    @pytest.mark.parametrize(
        "text",
        [
            "- just\n- a\n- list\n",
            "CAPI=2:\na: &a [x]\nb: {<<: *a}\n",
            "CAPI=2:\na: &a {k: s}\nb: {<<: *a, k: {z: 1}}\n",
            "CAPI=2:\ntargets: {sim: &sim {<<: *sim}}\n",
        ],
    )
    def test_read_core_rejects_non_mapping(self, tmp_path: Path, text: str):
        bad = tmp_path / "bad.core"
        bad.write_text(text, encoding="utf-8")
        with pytest.raises(FuseSocError):
            read_core(bad)

    def test_read_core_rejects_non_utf8(self, tmp_path: Path):
        bad = tmp_path / "bad.core"
        bad.write_bytes(b"CAPI=2:\nname: ::a:\xff\n")
        with pytest.raises(FuseSocError, match=r"could not read \.core .*bad\.core"):
            read_core(bad)


class TestCoreSetupHazards:
    def test_reports_provider_block(self, tmp_path: Path):
        text = _CORE_TEXT.replace(
            "description: spike core",
            "description: spike core\nprovider: {name: github, user: acme, repo: demo}",
        )
        core = _write_core(tmp_path, text)
        hazards = core_setup_hazards(tmp_path)
        assert [(h.kind, h.path) for h in hazards] == [("provider", core)]

    def test_reports_directory_link_back_to_ancestor(self, tmp_path: Path):
        library = tmp_path / "lib"
        library.mkdir()
        link = library / "repo"
        symlink_or_skip(link, tmp_path, target_is_directory=True)
        hazards = core_setup_hazards(tmp_path)
        assert [(h.kind, h.path) for h in hazards] == [("recursive-symlink", link)]
        assert "ancestor" in hazards[0].detail
        assert hazards[0].target == tmp_path.resolve()
        plan = prepare_core_library_plan(tmp_path)
        assert str(link.parent.resolve() / link.name) in plan.ignored_dirs[0]
        assert str(tmp_path.resolve()) not in plan.ignored_dirs[0]

    @pytest.mark.parametrize(
        ("marker", "link", "target"),
        [
            ("lib", "lib/repo", "."),
            (".", "lib/repo", "."),  # marker at the Project scan root
            (None, "links/source", "source"),  # a link that is not recursive
        ],
        ids=["library-marker", "project-marker", "non-recursive"],
    )
    def test_no_hazard_for_ignored_or_non_recursive_link(
        self, tmp_path: Path, marker: str | None, link: str, target: str
    ):
        (tmp_path / target).mkdir(parents=True, exist_ok=True)
        (tmp_path / link).parent.mkdir(parents=True, exist_ok=True)
        if marker is not None:
            (tmp_path / marker / "FUSESOC_IGNORE").write_text("", encoding="utf-8")
        symlink_or_skip(tmp_path / link, tmp_path / target, target_is_directory=True)
        assert core_setup_hazards(tmp_path) == []


class TestDoctorTargetMetadata:
    def test_selects_only_explicitly_marked_targets(self, tmp_path: Path):
        core = tmp_path / "doctor.core"
        core.write_text(
            "CAPI=2:\nname: ::doctor:0\ntargets:\n"
            "  sim_fast:\n"
            "    flow: sim\n"
            "    flow_options: {tool: verilator, booley: {doctor: [sim]}}\n"
            "  sim_manual: {flow: sim, flow_options: {tool: verilator}}\n"
            "  synth_full:\n"
            "    flow: generic\n"
            "    flow_options: {tool: yosys, booley: {doctor: [synth]}}\n",
            encoding="utf-8",
        )

        doc = read_core(core)
        assert core_target_doctor_flows(doc, "sim_fast") == ("sim",)
        assert core_target_doctor_flows(doc, "sim_manual") == ()
        assert doctor_target_selectors(tmp_path, "sim") == ["sim_fast"]
        assert doctor_target_seed(tmp_path) == ["sim_fast", "synth_full"]

    def test_doctor_selftest_metadata_is_independent_of_smoke_selection(self, tmp_path: Path):
        core = tmp_path / "selftest.core"
        core.write_text(
            "CAPI=2:\nname: ::selftest:0\ntargets:\n"
            "  lint_selftest_bad:\n"
            "    flow: lint\n"
            "    flow_options: {tool: verilator, booley: {doctor_selftest: true}}\n",
            encoding="utf-8",
        )

        doc = read_core(core)
        assert core_schema_errors(core) == []
        assert core_target_is_doctor_selftest(doc, "lint_selftest_bad")
        assert core_target_doctor_flows(doc, "lint_selftest_bad") == ()

    def test_schema_requires_doctor_selftests_in_a_dedicated_core(self, tmp_path: Path):
        core = tmp_path / "mixed.core"
        core.write_text(
            "CAPI=2:\nname: ::mixed:0\ntargets:\n"
            "  lint:\n"
            "    flow: lint\n"
            "    flow_options: {tool: verilator}\n"
            "  lint_selftest_bad:\n"
            "    flow: lint\n"
            "    flow_options: {tool: verilator, booley: {doctor_selftest: true}}\n",
            encoding="utf-8",
        )

        assert any("dedicated .core" in error for error in core_schema_errors(core))

    @pytest.mark.parametrize(
        "metadata,needle",
        [
            ("booley: sim", "booley must be a mapping"),
            ("booley: {doctor: sim}", "doctor must be an array"),
            ("booley: {doctor: [sim, sim]}", "must not contain duplicates"),
            ("booley: {doctor_selftest: bad}", "doctor_selftest must be a boolean"),
            ("booley: {doctor: [sim], mystery: true}", "mystery is not a supported"),
            ("booley: {coverage: whole-run}", "coverage must be a mapping"),
            ("booley: {coverage: {reset_included: bad}}", "reset_included must be a boolean"),
            (
                "booley: {coverage: {custom_main_hooks: write_hook}}",
                "custom_main_hooks must be an array",
            ),
            (
                "booley: {coverage: {custom_main_hooks: [[start_hook]]}}",
                "custom_main_hooks must contain only strings",
            ),
            (
                "booley: {coverage: {custom_main_hooks: [write_hook, write_hook]}}",
                "must not contain duplicates",
            ),
            ("booley: {coverage: {custom_main_hooks: [mystery]}}", "contains unknown hook"),
            ("booley: {coverage: {mystery: true}}", "mystery is not a supported coverage key"),
        ],
    )
    def test_schema_rejects_invalid_metadata(self, tmp_path: Path, metadata: str, needle: str):
        core = tmp_path / "invalid.core"
        core.write_text(
            "CAPI=2:\nname: ::invalid:0\ntargets:\n"
            "  sim:\n    flow: sim\n    flow_options:\n"
            f"      {metadata}\n",
            encoding="utf-8",
        )
        assert any(needle in error for error in core_schema_errors(core))

    def test_schema_accepts_coverage_recipe(self, tmp_path: Path):
        core = tmp_path / "coverage.core"
        core.write_text(
            "CAPI=2:\nname: ::coverage:0\ntargets:\n"
            "  sim:\n    flow: sim\n    flow_options:\n"
            "      tool: verilator\n"
            "      booley:\n"
            "        coverage:\n"
            "          reset_included: false\n"
            "          custom_main_hooks: [start_hook, write_hook]\n",
            encoding="utf-8",
        )
        assert core_schema_errors(core) == []

    def test_selected_target_coverage_errors_match_full_schema_message(self, tmp_path: Path):
        core = tmp_path / "coverage.core"
        core.write_text(
            "CAPI=2:\nname: ::coverage:0\ntargets:\n"
            "  sim:\n    flow: sim\n    flow_options:\n"
            "      tool: verilator\n"
            "      booley: {coverage: {reset_included: bad}}\n",
            encoding="utf-8",
        )
        expected = "targets.sim.flow_options.booley.coverage.reset_included must be a boolean"

        assert core_target_coverage_errors(core, "sim") == [expected]
        assert core_schema_errors(core) == [expected]

    def test_selected_target_coverage_accepts_raw_hook_list_and_ignores_sibling(
        self, tmp_path: Path
    ) -> None:
        core = tmp_path / "coverage.core"
        core.write_text(
            "CAPI=2:\nname: ::coverage:0\ntargets:\n"
            "  selected:\n    flow: sim\n    flow_options:\n"
            "      tool: verilator\n"
            "      booley: {coverage: {custom_main_hooks: [start_hook, write_hook]}}\n"
            "  sibling:\n    flow: sim\n    flow_options:\n"
            "      tool: verilator\n"
            "      booley: {coverage: {bogus_key: true}}\n",
            encoding="utf-8",
        )

        assert core_target_coverage_errors(core, "selected") == []
        assert core_target_coverage_errors(core, "sibling") == [
            "targets.sibling.flow_options.booley.coverage.bogus_key "
            "is not a supported coverage key"
        ]

    def test_fpga_doctor_metadata_selects_target(self, tmp_path: Path):
        core = tmp_path / "fpga.core"
        core.write_text(
            "CAPI=2:\nname: ::fpga:0\ntargets:\n"
            "  fpga_board:\n"
            "    flow: generic\n"
            "    flow_options:\n"
            "      tool: verilator\n"
            "      part: xc7a35tcsg324-1\n"
            "      booley: {doctor: [fpga]}\n",
            encoding="utf-8",
        )

        doc = read_core(core)
        assert core_schema_errors(core) == []
        assert core_target_doctor_flows(doc, "fpga_board") == ("fpga",)
        assert doctor_target_selectors(tmp_path, "fpga") == ["fpga_board"]
        assert "fpga_board" in doctor_target_seed(tmp_path)


class TestParseEdam:
    def test_core_fields(self, tmp_path: Path):
        r = _parsed(tmp_path, _EDAM_TEXT, "sim", "::demo_core:0")
        assert r.name == "sim"
        assert r.vlnv == "::demo_core:0"
        assert r.toplevel == "tb_counter"
        assert r.eda_tool == "verilator"
        assert r.configured_eda_tool == "verilator"
        assert r.flow_options == {"tool": "verilator", "flatten": False}
        assert r.build_root == tmp_path
        assert "TESTID" in r.parameters
        assert r.parameters["TESTID"]["paramtype"] == "plusarg"

    @pytest.mark.parametrize(
        ("edam_fields", "declared", "configured"),
        (
            (
                "flow_options: {tool: icarus}\ntool_options: {verilator: {mode: lint}}\n",
                "icarus",
                "icarus",
            ),
            ("flow_options: {}\ntool_options: {icarus: {}}\n", None, "icarus"),
            ("flow_options: {}\ntool_options: {icarus: {}, verilator: {}}\n", None, None),
            ("flow_options: {tool: ''}\ntool_options: {icarus: {}}\n", "", ""),
            ("flow_options: {}\ntool_options: {}\n", None, None),
        ),
    )
    def test_configured_eda_tool_uses_capi2_api_precedence(
        self, tmp_path: Path, edam_fields: str, declared: str | None, configured: str | None
    ) -> None:
        resolved = _parsed(
            tmp_path,
            f"name: demo\ntoplevel: tb\nfiles: []\nparameters: {{}}\n{edam_fields}",
            "sim",
            "::demo:0",
        )

        assert resolved.eda_tool == declared
        assert resolved.configured_eda_tool == configured

    def test_rtl_tb_partition_by_tag(self, tmp_path: Path):
        r = _parsed(tmp_path, _EDAM_TEXT, "sim", "::demo_core:0")
        assert [f.name.split("/")[-1] for f in r.rtl_files] == ["counter_pkg.sv", "counter.sv"]
        assert [f.name.split("/")[-1] for f in r.tb_files] == ["tb_counter.sv"]
        assert (
            r.files[0].absolute(r.build_root)
            == (tmp_path / "src/demo_core_0/rtl/counter_pkg.sv").resolve()
        )

    def test_missing_edam_is_resolution_error(self, tmp_path: Path):
        with pytest.raises(TargetResolutionError):
            parse_edam(tmp_path / "nope.eda.yml", target="sim", vlnv="::x:0")

    def test_rtl_hdl_source_files_drop_user_files(self, tmp_path: Path):
        """Dependency cores contribute non-HDL EDAM entries (`user` .vmem data,
        copyto'd scripts); rtl_hdl_source_files keeps them out of sv2v/yosys
        (ibex: a dep's check_tool_requirements.py crashed sv2v)."""
        edam_text = _EDAM_TEXT + textwrap.dedent(
            """\
            - file_type: user
              name: src/demo_core_0/util/check_tool_requirements.py
              core: '::eda_tool_check:0'
            - file_type: user
              name: src/demo_core_0/sw/firmware.vmem
              core: '::demo_core:0'
            """
        )
        r = _parsed(tmp_path, edam_text, "sim", "::demo_core:0")
        # Fingerprint-facing slice still sees the data files...
        names = [f.name.split("/")[-1] for f in r.rtl_source_files]
        assert "check_tool_requirements.py" in names
        assert "firmware.vmem" in names
        # ...but the HDL slice fed to sv2v/yosys does not.
        hdl = [f.name.split("/")[-1] for f in r.rtl_hdl_source_files]
        assert hdl == ["counter_pkg.sv", "counter.sv"]


def _edam_at(build_root: Path) -> tuple[Path, str]:
    """Where FuseSoC lays out ``<build>/<name>/<target>/<name>.eda.yml``, with its text."""
    return build_root / "demo_core_0" / "sim" / "demo_core_0.eda.yml", _EDAM_TEXT


class TestResolveTargetHandleMocked:
    @pytest.mark.parametrize("case", ["unpatched", "stale", "stale-both-layouts"])
    def test_unconfirmed_option_patch_fails_naming_the_target(self, tmp_path: Path, case: str):
        from booley.fusesoc.launcher import OptionPatch

        project = tmp_path / "proj"
        _write_core(project / "ip")
        build_root = tmp_path / "build"
        patch = OptionPatch({"verilator_options": ("--trace",)}, {}, ())
        edam_path, text = _edam_at(build_root)
        runner = fusesoc_setup_runner(edam=(edam_path, text) if case == "unpatched" else None)
        if case != "unpatched":  # a reused work root holds EDAMs that already have the patch
            patched = text.replace(
                "flatten: false\n", "flatten: false\n  verilator_options: [--trace]\n"
            )
            stale = [edam_path]
            if case == "stale-both-layouts":
                stale.append(edam_path.parent.with_name("sim-verilator") / edam_path.name)
            for path in stale:
                path.parent.mkdir(parents=True)
                path.write_text(patched, encoding="utf-8")
        calls: list[dict[str, object]] = []

        with pytest.raises(TargetResolutionError, match="Target 'sim'"):
            resolve_target_handle(
                _handle(project),
                build_root=build_root,
                runner=lambda cmd, **kw: (calls.append({"cmd": cmd}), runner(cmd, **kw))[1],
                option_patch=patch,
            )

        cmd = calls[0]["cmd"]
        assert Path(cmd[2]).name == "launcher.py"
        assert [a for a in cmd if a.startswith("--option-patch=")] == [
            f"--option-patch={patch.to_json()}"
        ]

    def test_builds_expected_cli_and_parses_edam(self, tmp_path: Path):
        project = tmp_path / "proj"
        _write_core(project / "ip")
        build_root = tmp_path / "build"
        calls: list[dict[str, object]] = []

        result = resolve_target_handle(
            _handle(project),
            build_root=build_root,
            runner=fusesoc_setup_runner(edam=_edam_at(build_root), calls=calls),
        )
        assert result.toplevel == "tb_counter"
        assert result.eda_tool == "verilator"
        assert result.configured_eda_tool == "verilator"
        # CLI shape: cores-root at project, build-root isolated, --setup, target, vlnv.
        cmd = calls[0]["cmd"]
        assert cmd[: len(launcher_command())] == launcher_command()
        assert "--cores-root" in cmd and str(project) in cmd
        assert "--build-root" in cmd and str(build_root) in cmd
        assert "--setup" in cmd
        assert cmd[cmd.index("--target") + 1] == "sim"
        assert cmd[-1] == "::demo_core:0"  # VLNV is the positional core spec
        assert calls[0]["cwd"] == str(project)

    def test_resolution_reads_the_selected_cores_edam(self, tmp_path: Path):
        project = tmp_path / "proj"
        _write_core(project / "ip")
        build_root = tmp_path / "build"
        other = build_root / "aaa_other_0" / "sim" / "aaa_other_0.eda.yml"
        other.parent.mkdir(parents=True)
        other.write_text("name: aaa_other_0\ntoplevel: tb_other\nfiles: []\n", encoding="utf-8")

        result = resolve_target_handle(
            _handle(project),
            build_root=build_root,
            runner=fusesoc_setup_runner(edam=_edam_at(build_root)),
        )

        assert result.toplevel == "tb_counter"
        assert result.edam_path == build_root / "demo_core_0" / "sim" / "demo_core_0.eda.yml"

    @pytest.mark.parametrize(
        ("target_yaml", "work_dir"),
        [
            ("default_tool: verilator", "sim-verilator"),
            ("flags: {tool: icarus}", "sim-icarus"),
            ("default_tool: verilator\n    flags: {tool: icarus}", "sim-verilator"),
            ("default_tool: icarus\n    flow_options: {tool: verilator}", "sim-icarus"),
            ("default_tool: verilator\n    flags: {flow: sim}", "sim"),
        ],
    )
    def test_resolution_reads_the_tool_api_edam_layout(
        self, tmp_path: Path, target_yaml: str, work_dir: str
    ):
        p, b = tmp_path / "proj", tmp_path / "build"
        core = f"CAPI=2:\nname: ::demo_core:0\ntargets:\n  sim:\n    {target_yaml}\n"
        _write_core(p / "ip", core)
        edam = b / "demo_core_0" / work_dir / "demo_core_0.eda.yml"
        r = resolve_target_handle(
            _handle(p), build_root=b, runner=fusesoc_setup_runner(edam=(edam, _EDAM_TEXT))
        )
        assert r.edam_path == edam

    @pytest.mark.parametrize("with_patch", [False, True], ids=["plain", "option-patch"])
    def test_shared_build_root_never_yields_or_removes_other_edams(
        self, tmp_path: Path, with_patch: bool
    ):
        from booley.fusesoc.launcher import OptionPatch

        p, b = tmp_path / "proj", tmp_path / "build"
        core = "CAPI=2:\nname: ::demo_core:0\ntargets:\n  sim: {default_tool: verilator}\n"
        _write_core(p / "ip", core)
        foreign = [
            b / "aaa_other_0/sim/aaa_other_0.eda.yml",
            b / "demo_core_0/sim-strict/demo_core_0.eda.yml",
        ]
        for path in (*foreign, b / "demo_core_0/sim/demo_core_0.eda.yml"):
            path.parent.mkdir(parents=True)
            path.write_text("name: stale\ntoplevel: stale_top\nfiles: []\n", encoding="utf-8")
        edam = b / "demo_core_0/sim-verilator/demo_core_0.eda.yml"
        txt = _EDAM_TEXT.replace(
            "flatten: false\n", "flatten: false\n  verilator_options: [--trace]\n"
        )
        opt = OptionPatch({"verilator_options": ("--trace",)}, {}, ()) if with_patch else None
        run = fusesoc_setup_runner(edam=(edam, txt))
        r = resolve_target_handle(_handle(p), build_root=b, runner=run, option_patch=opt)
        assert r.edam_path == edam and all(f.is_file() for f in foreign)
        empty = fusesoc_setup_runner()
        with pytest.raises(TargetResolutionError, match=r"no \.eda\.yml for ::demo_core:0"):
            resolve_target_handle(_handle(p), build_root=b, runner=empty, option_patch=opt)
        assert all(f.is_file() for f in foreign)

    @pytest.mark.parametrize(
        ("first", "second"), [("sim", "sim-verilator"), ("sim-verilator", "sim")]
    )
    def test_shared_build_root_rejects_colliding_target_work_dir(
        self, tmp_path: Path, first: str, second: str
    ):
        p, b = tmp_path / "proj", tmp_path / "build"
        core = (
            "CAPI=2:\nname: ::demo_core:0\ntargets:\n  sim: {default_tool: verilator}\n"
            "  sim-verilator: {flow: sim, flow_options: {tool: verilator}}\n"
        )
        _write_core(p / "ip", core)
        edam = b / "demo_core_0/sim-verilator/demo_core_0.eda.yml"
        run = fusesoc_setup_runner(edam=(edam, _EDAM_TEXT))
        for _ in range(2):
            resolve_target_handle(_handle(p, first), build_root=b, runner=run)
        # Failed setup that writes expected_edam before exiting nonzero must keep ownership.
        with pytest.raises(TargetResolutionError, match="exit 1"):
            resolve_target_handle(
                _handle(p, first),
                build_root=b,
                runner=fusesoc_setup_runner(edam=(edam, _EDAM_TEXT), returncode=1),
            )
        calls: list[dict[str, object]] = []
        spy = fusesoc_setup_runner(calls=calls)
        with pytest.raises(TargetResolutionError, match=f"{second!r}.*{first!r}"):
            resolve_target_handle(_handle(p, second), build_root=b, runner=spy)
        # Unmarked legacy EDAM must also be rejected when another Target maps to the same dir.
        (b / "demo_core_0/.booley-target-sim-verilator").unlink()
        with pytest.raises(TargetResolutionError, match=f"{second!r}.*{first!r}"):
            resolve_target_handle(_handle(p, second), build_root=b, runner=spy)
        assert calls == [] and edam.read_text(encoding="utf-8") == _EDAM_TEXT

    def test_shared_build_root_rejects_colliding_vlnv_work_dir(self, tmp_path: Path):
        p, b = tmp_path / "proj", tmp_path / "build"
        for sub, vlnv in (("c1", "a_b:c:d:0"), ("c2", "a:b_c:d:0")):
            _write_core(
                p / sub, f"CAPI=2:\nname: {vlnv}\ntargets:\n  sim: {{default_tool: verilator}}\n"
            )
        edam = b / "a_b_c_d_0/sim-verilator/a_b_c_d_0.eda.yml"
        resolve_target_handle(
            _handle(p, "a_b:c:d:0#sim"),
            build_root=b,
            runner=fusesoc_setup_runner(edam=(edam, _EDAM_TEXT)),
        )
        calls: list[dict[str, object]] = []
        with pytest.raises(TargetResolutionError, match=r"a:b_c:d:0.*a_b:c:d:0"):
            resolve_target_handle(
                _handle(p, "a:b_c:d:0#sim"), build_root=b, runner=fusesoc_setup_runner(calls=calls)
            )
        assert calls == [] and edam.read_text(encoding="utf-8") == _EDAM_TEXT

    @pytest.mark.parametrize("others", [1, 2])
    def test_resolution_refuses_another_cores_edam_when_ambiguous(
        self, tmp_path: Path, others: int
    ):
        project = tmp_path / "proj"
        _write_core(project / "ip")
        build_root = tmp_path / "build"
        for index in range(others):
            other = build_root / f"other{index}_0" / "sim" / f"other{index}_0.eda.yml"
            other.parent.mkdir(parents=True)
            other.write_text("name: other\ntoplevel: tb_other\nfiles: []\n", encoding="utf-8")

        with pytest.raises(TargetResolutionError) as excinfo:
            resolve_target_handle(
                _handle(project), build_root=build_root, runner=fusesoc_setup_runner()
            )

        assert "::demo_core:0" in str(excinfo.value)
        assert f"{others} EDAMs of other resolutions" in str(excinfo.value)

    @pytest.mark.parametrize(
        ("stderr", "expected"),
        [("boom", "(exit 1):\nboom"), ("", "no diagnostic output")],
        ids=["stderr", "silent"],
    )
    def test_setup_failure_reports_diagnostic(self, tmp_path: Path, stderr: str, expected: str):
        project = tmp_path / "proj"
        _write_core(project / "ip")

        with pytest.raises(TargetResolutionError) as excinfo:
            resolve_target_handle(
                _handle(project),
                build_root=tmp_path / "build",
                runner=fusesoc_setup_runner(returncode=1, stderr=stderr),
            )
        assert expected in str(excinfo.value)

    def test_setup_failure_names_unprovided_dependency(self, tmp_path: Path):
        def fail_message(name: str, depend: str) -> str:
            project = tmp_path / name
            _write_core(project / "ip", _root_core("top", depend))
            _write_core(project / "dep", _leaf_core("dep"))
            with pytest.raises(TargetResolutionError) as excinfo:
                resolve_target_handle(
                    _handle(project),
                    build_root=tmp_path / f"build-{name}",
                    runner=fusesoc_setup_runner(returncode=1, stderr="boom"),
                )
            return str(excinfo.value)

        missing = fail_message("missing", "acme:lib:dep, '>=::vlog_tb_utils:1.1'")
        assert missing.endswith(
            "(exit 1):\nboom\nno Project .core provides '>=::vlog_tb_utils:1.1': the Sandbox "
            "has no FuseSoC libraries and cannot fetch them; copy it into the repository as "
            "a .core, or drop the depend: (check first whether the testbench guards its use "
            "with an `ifdef` or defines the module itself)"
        )
        # Provided-but-other-failure: FuseSoC's text stays, no hint is added.
        assert fail_message("provided", "acme:lib:dep").endswith("(exit 1):\nboom")

    @pytest.mark.parametrize("case", ["preview", "exit-1", "oserror"])
    def test_ignored_dirs_file_handoff(self, tmp_path: Path, case: str):
        project = tmp_path / "proj"
        _write_core(project / "ip")
        (project / "build").mkdir()
        handle = _handle(project)
        if case == "preview":
            command = setup_command_for_handle(handle, build_root=tmp_path / "build")
            assert not [argument for argument in command if argument.startswith("--ignored-dirs")]
            return
        seen: list[tuple[Path, str]] = []
        failing = fusesoc_setup_runner(
            **(
                {"returncode": 1, "stderr": "boom"}
                if case == "exit-1"
                else {"error": OSError("x")}
            )
        )

        def runner(cmd: list[str], **kwargs: object):
            (argument,) = [a for a in cmd if a.startswith("--ignored-dirs-file=")]
            path = Path(argument.partition("=")[2])
            seen.append((path, path.read_text(encoding="utf-8")))
            return failing(cmd, **kwargs)

        with pytest.raises(TargetResolutionError):
            resolve_target_handle(handle, build_root=tmp_path / "out", runner=runner)

        (path, text) = seen[0]
        assert json.loads(text) == {str(project.resolve()): [str((project / "build").resolve())]}
        assert not path.resolve().is_relative_to(project.resolve())
        assert not path.exists()

    def test_missing_fusesoc_binary_raises(self, tmp_path: Path):
        project = tmp_path / "proj"
        _write_core(project / "ip")

        with pytest.raises(TargetResolutionError, match="could not invoke"):
            resolve_target_handle(
                _handle(project),
                build_root=tmp_path / "build",
                runner=fusesoc_setup_runner(error=FileNotFoundError("fusesoc")),
            )

    def test_explicit_tb_tag_is_restored_when_nonstrict_inventory_skips_core(self, tmp_path: Path):
        # FuseSoC 2.4.7's EDAM writer drops the tb tag; the authored one comes back even
        # though a malformed sibling Target makes strict classification refuse the core.
        (tmp_path / "tb.sv").touch()
        (tmp_path / "design.core").write_text(
            "CAPI=2:\nname: ::explicit:0\nfilesets:\n"
            "  tb: {files: [tb.sv], tags: [tb]}\n"
            "targets:\n  sim: {filesets: [tb], toplevel: tb}\n"
            "  malformed: {filesets: [42]}\n",
            encoding="utf-8",
        )
        build_root = tmp_path / "build"
        edam = (
            build_root / "explicit_0" / "sim" / "explicit_0.eda.yml",
            "name: explicit_0\ntoplevel: tb\n"
            "files:\n- {name: tb.sv, file_type: systemVerilogSource}\n",
        )

        resolved = resolve_target_handle(
            _handle(tmp_path), build_root=build_root, runner=fusesoc_setup_runner(edam=edam)
        )

        assert resolved.files[0].is_tb
        with pytest.raises(FuseSocError, match=r"design\.core"):
            target_sources.classified_sources(tmp_path, strict=True)

    def test_inherited_untagged_tb_tag_is_restored_from_one_core_read(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        # A dependency's untagged harness is a TB by inference; the restore reads each
        # core once to recover that role FuseSoC's EDAM writer dropped (#6983).
        root = write_comparison_project(tmp_path / "proj", "inherited")
        handle = TargetCatalog.build(root).select("sim")
        build_root = tmp_path / "build"
        edam = (
            build_root / "acme_ip_top_1.0" / "sim" / "acme_ip_top_1.0.eda.yml",
            "name: top\ntoplevel: top\nfiles:\n"
            "- {name: ../../dep/tb/harness.cpp, file_type: cppSource}\n"
            "- {name: ../../rtl/top.sv, file_type: systemVerilogSource}\n",
        )
        reads = count_core_reads(monkeypatch)

        resolved = resolve_target_handle(
            handle, build_root=build_root, runner=fusesoc_setup_runner(edam=edam)
        )

        roles = {Path(item.name).name: item.is_tb for item in resolved.files}
        assert roles == {"harness.cpp": True, "top.sv": False}
        assert reads.count("dep.core") == 1, f"resolution re-read dep.core: {reads}"

    def test_resolving_target_runs_no_extra_core_graph_inspection(self, tmp_path, monkeypatch):
        from booley.fusesoc import target_inspection

        (tmp_path / "plain.core").write_text(
            "CAPI=2:\nname: acme:ip:plain:1.0\nparameters:\n"
            "  W: {datatype: int, paramtype: vlogparam, default: 8}\n"
            "targets:\n  sim:\n    flow: sim\n    flow_options: {tool: verilator}\n"
            "    parameters: [W]\n    toplevel: top\n"
        )
        handle = TargetCatalog.build(tmp_path).select("sim")
        inspected = []
        # private: resolution has no output that shows whether it ran the FuseSoC
        # core-graph inspection; only a spy on the inspector's one graph read can (#1646).
        original = target_inspection._TargetSourceInspector._cores

        def spy(self, **kwargs):
            inspected.append(kwargs["identity"])
            return original(self, **kwargs)

        monkeypatch.setattr(target_inspection._TargetSourceInspector, "_cores", spy)
        build_root = tmp_path / "build"
        edam = (
            build_root / "acme_ip_plain_1.0" / "sim" / "acme_ip_plain_1.0.eda.yml",
            "name: plain\ntoplevel: top\nfiles: []\n",
        )
        resolve_target_handle(
            handle, build_root=build_root, runner=fusesoc_setup_runner(edam=edam)
        )
        assert inspected == []

    def test_fusesoc_setup_sees_the_checkouts_booley_dir(self, tmp_path, monkeypatch):
        """Generators run by ``fusesoc run --setup`` read the checkout's inputs, not Main's."""

        project = tmp_path / "proj"
        _write_core(project / "ip")
        (project / ".booley").mkdir(parents=True)
        main = tmp_path / "main-booley"
        main.mkdir()
        monkeypatch.setenv("BOOLEY_DIR", str(main))
        build_root = tmp_path / "build"

        calls: list[dict[str, object]] = []

        resolve_target_handle(
            _handle(project),
            build_root=build_root,
            runner=fusesoc_setup_runner(edam=_edam_at(build_root), calls=calls),
        )

        assert calls[0]["env"]["BOOLEY_DIR"] == str((project / ".booley").resolve())


class TestMissingSourcePreflight:
    """resolve_target_handle fails fast when a Target's fileset paths don't exist."""

    # A core whose sim target references a baseline under worktrees/ (the
    # motivating incident: the user is expected to `git worktree add` it).
    _BASELINE_CORE = textwrap.dedent(
        """\
        CAPI=2:
        name: ::baseline_core:0

        filesets:
          rtl:
            files:
              - rtl/top.sv: {file_type: systemVerilogSource}
              - worktrees/scalar_1bfe1733/rtl/alu.sv: {file_type: systemVerilogSource}
              - worktrees/scalar_1bfe1733/rtl/mul.sv: {file_type: systemVerilogSource}

        targets:
          sim_base:
            flow: sim
            flow_options: {tool: verilator}
            filesets: [rtl]
            toplevel: top
        """
    )

    def test_lists_all_missing_paths_and_never_invokes_fusesoc(self, tmp_path: Path):
        core = _write_core(tmp_path, self._BASELINE_CORE, create_sources=False)
        (tmp_path / "rtl").mkdir()
        (tmp_path / "rtl" / "top.sv").touch()  # exists → not reported

        calls: list[dict[str, object]] = []

        with pytest.raises(MissingSourceError) as exc_info:
            resolve_target_handle(
                _handle(tmp_path, "sim_base"),
                build_root=tmp_path / "build",
                runner=fusesoc_setup_runner(calls=calls),
            )
        assert calls == []  # FuseSoC is never invoked
        msg = str(exc_info.value)
        # Header names the target, the count, and the declaring core.
        assert "cannot resolve Target 'sim_base'" in msg
        assert "2 source path(s)" in msg
        assert str(core) in msg
        # ALL missing paths are listed, not just the first.
        assert "  - worktrees/scalar_1bfe1733/rtl/alu.sv" in msg
        assert "  - worktrees/scalar_1bfe1733/rtl/mul.sv" in msg
        assert "top.sv" not in msg  # the existing file is not reported
        # One worktree hint, deduped across the two files under the same root.
        assert msg.count("git worktree add") == 1
        assert (
            "hint: 'worktrees/scalar_1bfe1733' looks like a git worktree "
            "baseline; create it with: git worktree add "
            f"{quote_arg('worktrees/scalar_1bfe1733')} <commit-ish>"
        ) in msg

    def test_worktree_hint_quotes_the_root(self, tmp_path: Path):
        root = "worktrees/it's base"
        core = self._BASELINE_CORE.replace("worktrees/scalar_1bfe1733", root)
        _write_core(tmp_path, core, create_sources=False)
        with pytest.raises(MissingSourceError) as exc_info:
            resolve_target_handle(
                _handle(tmp_path, "sim_base"),
                build_root=tmp_path / "build",
                runner=fusesoc_setup_runner(),
            )
        assert f"git worktree add {quote_arg(root)} <commit-ish>" in str(exc_info.value)

    def test_no_worktree_hint_for_plain_missing_paths(self, tmp_path: Path):
        core = textwrap.dedent(
            """\
            CAPI=2:
            name: ::plain_core:0
            filesets:
              rtl:
                files:
                  - rtl/gone.sv: {file_type: systemVerilogSource}
            targets:
              sim_plain:
                flow_options: {tool: verilator}
                filesets: [rtl]
                toplevel: top
            """
        )
        _write_core(tmp_path, core, create_sources=False)
        with pytest.raises(MissingSourceError) as exc_info:
            preflight_target_sources_for_ref(_ref(tmp_path, "sim_plain"))
        msg = str(exc_info.value)
        assert "  - rtl/gone.sv" in msg
        assert "git worktree add" not in msg

    def test_paths_resolve_relative_to_core_dir_not_project_root(self, tmp_path: Path):
        # Core nested under ip/: its rtl/ lives beside the .core, not at root.
        _write_core(tmp_path / "ip")
        preflight_target_sources_for_ref(_ref(tmp_path))  # must not raise
        assert _missing_sources(tmp_path) == []

    def test_glob_and_conditional_entries_are_not_hard_failed(self, tmp_path: Path):
        core = textwrap.dedent(
            """\
            CAPI=2:
            name: ::globby_core:0
            filesets:
              rtl:
                files:
                  - rtl/real.sv: {file_type: systemVerilogSource}
                  - rtl/*.svh: {file_type: systemVerilogSource}
            targets:
              sim_glob:
                flow_options: {tool: verilator}
                filesets: [rtl, "tool_verilator ? (cond_fs)"]
                toplevel: top
            """
        )
        _write_core(tmp_path, core, create_sources=False)
        (tmp_path / "rtl").mkdir()
        (tmp_path / "rtl" / "real.sv").touch()
        # Only the literal path is checked; the glob and the conditional
        # fileset are left for FuseSoC itself to judge.
        assert _missing_sources(tmp_path, "sim_glob") == []

    def test_missing_target_sources_walks_filesets_append(self, tmp_path: Path):
        """An appended fileset's missing file must be reported, or every built-in's
        fail-fast preflight silently skips it."""
        text = textwrap.dedent(
            """\
            CAPI=2:
            name: ::demo_core:0
            filesets:
              rtl:
                files:
                  - rtl/counter.sv: {file_type: systemVerilogSource}
              fw:
                files:
                  - sw/firmware.vmem: {file_type: user}
            targets:
              default: &default_target
                filesets: [rtl]
              sim:
                <<: *default_target
                filesets_append: [fw]
                toplevel: counter
            """
        )
        _write_core(tmp_path, text, create_sources=False)  # nothing on disk
        missing = _missing_sources(tmp_path)
        assert "sw/firmware.vmem" in missing  # the appended path is walked


class TestCoreSchemaErrors:
    @pytest.mark.parametrize(
        "files",
        [
            "[rtl/foo.sv]",  # a plain path string carries no attrs — nothing to reject
            # Every CAPI2-valid per-file key passes (fusesoc 2.4.6 json_schema.py's
            # ``files`` $def allowlist).
            "[{rtl/foo.sv: {file_type: systemVerilogSource, is_include_file: false,"
            " include_path: rtl, logical_name: work, copyto: build/foo.sv, tags: [synth],"
            " define: {WIDTH: 8}}}]",
        ],
        ids=["bare-string", "every-per-file-key"],
    )
    def test_valid_core_has_no_errors(self, tmp_path: Path, files: str):
        assert core_schema_errors(_write_core(tmp_path)) == []
        text = f"CAPI=2:\nname: ::demo:0\nfilesets:\n  rtl: {{files: {files}}}\n"
        text += "targets:\n  sim: {flow: sim, filesets: [rtl]}\n"
        assert core_schema_errors(_write_core(tmp_path / "valid", text)) == []

    @pytest.mark.parametrize(
        ("fileset", "target", "error"),
        [
            ("{files: [], depend: not_a_list}", "{filesets: [rtl]}", "filesets.rtl.depend"),
            # A bare ``depend:`` parses to None — FuseSoC still rejects it (the exact
            # upstream trap: it passed plain doctor and exploded only at --deep).
            ("{files: [], depend: }", "{filesets: [rtl]}", "filesets.rtl.depend"),
            # A scalar filesets_append splat into per-character fileset names
            # ["r","t","l"] inside target_fileset_names.
            (
                "{files: []}",
                "{filesets: [rtl], filesets_append: rtl}",
                "targets.sim.filesets_append",
            ),
            ("{files: []}", "{filesets: rtl}", "targets.sim.filesets"),
            ("{files: []}", "{parameters_append: WIDTH=8}", "targets.sim.parameters_append"),
        ],
    )
    def test_scalar_array_field_flagged(
        self, tmp_path: Path, fileset: str, target: str, error: str
    ):
        text = f"CAPI=2:\nname: ::demo:0\nfilesets:\n  rtl: {fileset}\n"
        text += f"targets:\n  sim: {target}\n"
        assert f"{error} must be array" in core_schema_errors(_write_core(tmp_path, text))

    def test_unreadable_core_reports_error(self, tmp_path: Path):
        core = tmp_path / "broken.core"
        core.write_text("- just\n- a\n- list\n", encoding="utf-8")
        assert core_schema_errors(core)  # non-mapping .core is itself a violation

    def test_unknown_per_file_key_flagged(self, tmp_path: Path):
        # QA-3: ``vendored`` is not a CAPI2 per-file attribute; fusesoc's schema
        # (additionalProperties: false) drops the whole core. Booley's tolerant
        # reader used to greenlight it and only explode at --deep — catch it here.
        text = textwrap.dedent(
            """\
            CAPI=2:
            name: ::demo:0
            filesets:
              rtl:
                files:
                  - rtl/foo.sv: {file_type: systemVerilogSource, vendored: true}
            targets:
              sim: {flow: sim, filesets: [rtl]}
            """
        )
        core = _write_core(tmp_path, text)
        errors = core_schema_errors(core)
        assert any("vendored" in e and "not a valid CAPI2 per-file key" in e for e in errors), (
            errors
        )

    @pytest.mark.parametrize(
        ("reader", "target_def"),
        [
            (target_fileset_names, {"filesets": ["rtl"]}),
            (target_parameter_specs, {"parameters": ["WIDTH=8"]}),
        ],
        ids=["filesets", "parameters"],
    )
    def test_every_target_key_a_reader_splats_is_schema_audited(
        self, tmp_path: Path, reader, target_def: dict[str, object]
    ):
        """Drift guard: the pre-resolve readers and the schema's array-field table are
        kept by hand in two places; ``filesets_append`` once existed only on the reader
        side, so a malformed scalar passed the audit and splat into per-character
        names. The consumed keys come from the reader itself."""
        consumed: set[str] = set()

        class _Recorder(dict):
            def get(self, key, default=None):
                consumed.add(key)
                return super().get(key, default)

        # Non-empty so the reader's `target_def or {}` guard keeps the recorder.
        reader(_Recorder(target_def))

        assert consumed, "reader consumed no keys — recorder wiring broken"
        for key in sorted(consumed):
            core = tmp_path / f"{key}.core"
            core.write_text(
                f"CAPI=2:\nname: ::demo:0\ntargets:\n  sim: {{{key}: scalar}}\n", encoding="utf-8"
            )
            assert f"targets.sim.{key} must be array" in core_schema_errors(core)


def test_canonical_path_does_not_special_case_booley_dir_link(tmp_path: Path):
    real_project = tmp_path / "real"
    (real_project / ".booley" / "sim").mkdir(parents=True)
    (real_project / ".booley" / "sim" / "a.cc").write_text("", encoding="utf-8")
    assert (
        target_sources.canonical_project_path(real_project, ".booley/sim/a.cc")
        == ".booley/sim/a.cc"
    )

    linked_project = tmp_path / "linked"
    (linked_project / "rtl").mkdir(parents=True)
    external = symlinked_booley_dir(linked_project, tmp_path / "external-booley")
    (external / "sim").mkdir()
    (external / "sim" / "a.cc").write_text("", encoding="utf-8")
    symlink_or_skip(linked_project / "rtl" / "sneaky.cc", external / "sim" / "a.cc")
    physical = (external / "sim" / "a.cc").resolve().as_posix()

    assert target_sources.canonical_project_path(linked_project, ".booley/sim/a.cc") == physical
    assert target_sources.canonical_project_path(linked_project, "rtl/sneaky.cc") == physical
    assert (
        target_sources.canonical_project_path(linked_project, "../external-booley/sim/a.cc")
        == physical
    )
    assert (
        target_sources.canonical_project_path(linked_project, external / "sim" / "a.cc")
        == physical
    )


class TestTargetSourceFilesDependencyClosure:
    """F-27: the DUT commonly arrives through a dependency, not the root core.

    Ibex's sim Target's root fileset owns the C++/firmware harness while
    `ibex_top_tracing.sv` is contributed transitively, so a root-core-only
    read returned no RTL at all and the Mutation Flow failed before injection.
    """

    def test_target_source_files_resolves_every_in_project_symlink(self, tmp_path: Path):
        """RTL and TB resolution links collapse to their tracked repo paths."""
        require_symlinks(tmp_path)
        rtl = tmp_path / "rtl"
        tb = tmp_path / "tb"
        rtl.mkdir()
        tb.mkdir()
        (rtl / "counter.sv").write_text("module counter; endmodule\n")
        (tb / "tb_counter.sv").write_text("module tb_counter; endmodule\n")
        hw = tmp_path / "hw"
        hw.mkdir()
        (hw / "rtl").symlink_to(rtl, target_is_directory=True)
        (hw / "tb").symlink_to(tb, target_is_directory=True)
        _write_core(
            hw,
            textwrap.dedent(
                """\
                CAPI=2:
                name: ::demo_core:0
                filesets:
                  rtl: {files: [rtl/counter.sv]}
                  tb:
                    files: [tb/tb_counter.sv]
                    tags: [tb]
                targets:
                  sim: {filesets: [rtl, tb], toplevel: tb_counter}
                """
            ),
        )

        src = _sources(tmp_path)

        assert src.rtl_source_files == ("rtl/counter.sv",)
        assert src.tb_files == ("tb/tb_counter.sv",)
