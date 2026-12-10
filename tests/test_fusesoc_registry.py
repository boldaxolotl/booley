"""Tests for fusesoc_registry: .core enumeration + EDAM resolution (ADR 0022)."""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from pathlib import Path
from typing import Any

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from booley.core import doctor_selftest
from booley.fusesoc import fusesoc_registry
from booley.fusesoc.fusesoc_registry import (
    ResolvedTarget,
    TargetResolutionError,
    all_referenced_files,
    core_target_eda_tool,
    core_target_flow,
    core_target_flow_option,
    discover_cores,
    parse_edam,
    possible_target_parameter_names,
    read_core,
    resolve_target_handle,
    setup_command_for_handle,
    target_parameter_definitions,
    target_source_files_for_ref,
    vendored_files,
)
from booley.fusesoc.launcher import launcher_command
from booley.targets.catalog import TargetCatalog
from booley.targets.domain import (
    AmbiguousTargetError,
    CoreSources,
    TargetHandle,
    TargetRef,
    UnknownTargetError,
    flow_can_drive,
)
from tests.conftest import symlink_or_skip
from tests.fusesoc_test_support import CORE_TEXT as _CORE_TEXT
from tests.fusesoc_test_support import symlinked_booley_dir, touch_declared_sources
from tests.fusesoc_test_support import write_core as _write_core
from tests.git_support import git
from tests.time_budget import hang_guard_s


def _handle(project: Path | str, name: str = "sim") -> TargetHandle:
    return TargetCatalog.build(project).select(name)


def _handles(project: Path | str) -> dict[str, TargetHandle]:
    return {handle.name: handle for handle in TargetCatalog.build(project).list()}


def _ref(project: Path, name: str = "sim") -> TargetRef:
    """The declaration a selected handle names, as resolution passes it to the registry."""
    handle = _handle(project, name)
    return TargetRef(handle.name, handle.vlnv, handle.core_file)


def _sources(project: Path, name: str = "sim", **options: bool) -> CoreSources:
    return target_source_files_for_ref(project, _ref(project, name), **options)


def _setup_cmd(project: Path, name: str = "sim") -> list[str]:
    return setup_command_for_handle(_handle(project, name), build_root=project / "b")


def available_targets(project_root: Path | str) -> list[str]:
    return sorted(_handles(project_root))


def target_eda_tools(project_root: Path | str) -> dict[str, str | None]:
    return {name: handle.eda_tool for name, handle in _handles(project_root).items()}


def _fusesoc_cmd() -> list[str]:
    """The real FuseSoC, through Booley's launcher."""
    return launcher_command()


def _root_core(name: str, dep_key: str) -> str:
    """A selectable-Target core whose fileset depends on *dep_key*."""
    return textwrap.dedent(
        f"""\
        CAPI=2:
        name: acme:lib:{name}:0
        filesets:
          rtl:
            files:
              - rtl/{name}.sv: {{file_type: systemVerilogSource}}
            depend: [{dep_key}]
        targets:
          sim:
            flow: sim
            flow_options: {{tool: verilator}}
            filesets: [rtl]
            toplevel: {name}
        """
    )


def _leaf_core(name: str, extra: str = "") -> str:
    """A plain dependency core: no selectable Target; *extra* adds a fileset key line."""
    return textwrap.dedent(
        f"""\
        CAPI=2:
        name: acme:lib:{name}:0
        filesets:
          rtl:
            {extra}
            files:
              - rtl/{name}.sv: {{file_type: systemVerilogSource}}
        targets:
          default:
            filesets: [rtl]
        """
    )


def test_malformed_unselected_core_does_not_hide_valid_targets(tmp_path: Path) -> None:
    (tmp_path / "valid.core").write_text(_CORE_TEXT, encoding="utf-8")
    (tmp_path / "legacy.core").write_text("targets: [unterminated", encoding="utf-8")

    assert "sim" in available_targets(tmp_path)


def _parsed(tmp_path: Path, text: str, target: str, vlnv: str) -> ResolvedTarget:
    edam = tmp_path / "parsed.eda.yml"
    edam.write_text(text, encoding="utf-8")
    return parse_edam(edam, target=target, vlnv=vlnv)


# ---------------------------------------------------------------------------
# discover_cores / read_core / core_target_names
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Stealth authored cores: .booley/cores/ as a second root (ADR 0036)
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Target enumeration through the catalog
# ---------------------------------------------------------------------------


class TestEnumerate:
    def test_maps_name_to_core_and_vlnv(self, tmp_path: Path):
        core = _write_core(tmp_path / "ip")
        handles = _handles(tmp_path)
        assert set(handles) == {"sim"}  # implicit default target is never selectable
        assert handles["sim"].vlnv == "::demo_core:0"
        assert handles["sim"].core_file == core.resolve()
        assert handles["sim"].eda_tool == "verilator"

    def test_core_without_name_is_skipped(self, tmp_path: Path):
        _write_core(tmp_path / "ip")
        nameless = _CORE_TEXT.replace("name: ::demo_core:0\n", "")
        _write_core(tmp_path / "nameless", nameless)
        assert available_targets(tmp_path) == ["sim"]

    def test_empty_when_no_core(self, tmp_path: Path):
        """No .core authored → no selectable Targets (the legacy configs.toml
        fallback was removed with decision 23's retirement)."""
        assert available_targets(tmp_path) == []

    def test_doctor_selftest_is_resolvable_but_not_public(self, tmp_path: Path, monkeypatch):
        (tmp_path / "doctor.core").write_text(
            "CAPI=2:\nname: ::doctor:0\ntargets:\n"
            "  lint_selftest_bad:\n"
            "    flow: lint\n"
            "    flow_options: {tool: verilator, booley: {doctor_selftest: true}}\n",
            encoding="utf-8",
        )

        assert available_targets(tmp_path) == []
        assert target_eda_tools(tmp_path) == {}
        with pytest.raises(UnknownTargetError, match="Unknown target"):
            TargetCatalog.build(tmp_path).select("lint_selftest_bad")

        monkeypatch.setenv(doctor_selftest.INTERNAL_KIND_ENV, doctor_selftest.BAD_KIND)
        handle = TargetCatalog.build(tmp_path).select("lint_selftest_bad")
        assert handle.selector == "lint_selftest_bad"


# ---------------------------------------------------------------------------
# core_target_eda_tool — declared EDA tool, read from .core YAML
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("target", "expected"),
    [
        ({"flow_options": {"tool": "verilator"}}, "verilator"),  # upstream flow_options.tool
        ({"default_tool": "yosys"}, "yosys"),  # upstream default_tool fallback
        ({}, None),
        (None, None),  # target absent
    ],
)
def test_core_target_eda_tool(target: dict[str, object] | None, expected: str | None):
    doc = {"targets": {} if target is None else {"sim": target}}
    assert core_target_eda_tool(doc, "sim") == expected


# ---------------------------------------------------------------------------
# Target selection — bare-unique / vlnv#name / shortest-unambiguous VLNV (ADR 0030)
# ---------------------------------------------------------------------------


def _min_core(vlnv: str, targets: list[str]) -> str:
    """A minimal .core declaring *vlnv* and each name in *targets* (no sources)."""
    body = "".join(
        f"  {t}:\n    flow: lint\n    flow_options: {{tool: verilator}}\n    filesets: [rtl]\n"
        for t in targets
    )
    return f"CAPI=2:\nname: {vlnv}\nfilesets:\n  rtl: {{files: []}}\ntargets:\n" + body


_IBEX = "lowrisc:ibex:ibex_top:0.1"


@pytest.mark.parametrize(
    ("token", "expected"),
    [
        ("sim", _IBEX),  # bare and unique
        ("lowrisc:ibex:ibex_top#lint", _IBEX),  # full VLNV qualifier
        ("ibex:ibex_top#lint", _IBEX),  # shortened library:name qualifier
        ("ibex_top#lint", _IBEX),  # the VLNV name segment alone
        # A bare name two cores declare names every candidate so the user can qualify.
        ("lint", (AmbiguousTargetError, rf"2 cores: {_IBEX}, lowrisc:prim:lfsr:0")),
        ("nope", (UnknownTargetError, "Unknown target")),
        # The name exists but no core matches the qualifier: nothing to disambiguate.
        ("zzz#lint", (UnknownTargetError, "no Target 'lint'")),
    ],
)
def test_selector_resolves_one_declaring_core(
    tmp_path: Path, token: str, expected: str | tuple[type[Exception], str]
):
    # Two cores share 'lint' (ambiguous); only ibex declares 'sim' (unique).
    _write_core(tmp_path / "ibex", _min_core(_IBEX, ["lint", "sim"]), create_sources=False)
    _write_core(
        tmp_path / "prim", _min_core("lowrisc:prim:lfsr:0", ["lint"]), create_sources=False
    )
    if isinstance(expected, str):
        assert _handle(tmp_path, token).vlnv == expected
    else:
        with pytest.raises(expected[0], match=expected[1]):
            _handle(tmp_path, token)


def test_too_short_qualifier_matching_two_cores_is_ambiguous(tmp_path: Path):
    # Two distinct cores share the VLNV name segment 'ibex_top' and 'lint'.
    _write_core(
        tmp_path / "a", _min_core("lowrisc:ibex:ibex_top:0", ["lint"]), create_sources=False
    )
    _write_core(tmp_path / "b", _min_core("acme:other:ibex_top:0", ["lint"]), create_sources=False)
    with pytest.raises(AmbiguousTargetError, match="matches 2 cores"):
        _handle(tmp_path, "ibex_top#lint")
    # A longer (library-qualified) form disambiguates.
    assert _handle(tmp_path, "ibex:ibex_top#lint").vlnv == "lowrisc:ibex:ibex_top:0"


def test_same_vlnv_two_versions_collapse_to_first(tmp_path: Path):
    """Two *versions* of one logical core (same vendor:library:name) collapse
    to the first discovered — not a distinct-core ambiguity (ADR 0030)."""
    _write_core(tmp_path / "v0")  # ::demo_core:0 declares 'sim'
    _write_core(tmp_path / "v1", _CORE_TEXT.replace("::demo_core:0", "::demo_core:1"))
    catalog = TargetCatalog.build(tmp_path)
    assert catalog.declaration_count("sim") == 1
    # One logical core → a bare name is NOT ambiguous; it resolves.
    assert catalog.select("sim").vlnv.startswith("::demo_core:")


# ---------------------------------------------------------------------------
# parse_edam — RTL/TB partition by tag (decision 13)
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# parse_edam — include-file partition (asic_synthesize slice)
# ---------------------------------------------------------------------------

_EDAM_WITH_INCLUDE = textwrap.dedent(
    """\
    version: 0.2.1
    name: syn_demo_0
    toplevel: dut
    flow_options:
      tool: yosys
    files:
    - file_type: systemVerilogSource
      is_include_file: true
      name: src/syn_demo_0/rtl/include/defs.svh
      core: '::syn_demo:0'
    - file_type: systemVerilogSource
      is_include_file: true
      name: src/syn_demo_0/rtl/include/macros.svh
      core: '::syn_demo:0'
    - file_type: systemVerilogSource
      name: src/syn_demo_0/rtl/pkg.sv
      core: '::syn_demo:0'
    - file_type: systemVerilogSource
      name: src/syn_demo_0/rtl/dut.sv
      core: '::syn_demo:0'
    - file_type: systemVerilogSource
      tags:
      - tb
      name: src/syn_demo_0/tb/tb_dut.sv
      core: '::syn_demo:0'
    """
)


class TestIncludePartition:
    def test_includes_stay_out_of_the_compiled_set(self, tmp_path: Path):
        r = _parsed(tmp_path, _EDAM_WITH_INCLUDE, "syn", "::syn_demo:0")
        by_name = {f.name.split("/")[-1]: f for f in r.files}
        assert by_name["defs.svh"].is_include is True
        assert by_name["dut.sv"].is_include is False
        # rtl_files keeps headers; rtl_source_files (the compiled set) drops them.
        assert [f.name.split("/")[-1] for f in r.rtl_files] == [
            "defs.svh",
            "macros.svh",
            "pkg.sv",
            "dut.sv",
        ]
        assert [f.name.split("/")[-1] for f in r.rtl_source_files] == ["pkg.sv", "dut.sv"]
        # Two headers share one dir → a single de-duplicated, absolute include dir.
        assert r.rtl_include_dirs == ((tmp_path / "src/syn_demo_0/rtl/include").resolve(),)

    def test_tb_include_excluded_from_synth_views(self, tmp_path: Path):
        """A tb-tagged include would belong to neither synth source nor include dirs."""
        edam_text = _EDAM_WITH_INCLUDE + textwrap.dedent(
            """\
            - file_type: systemVerilogSource
              is_include_file: true
              tags:
              - tb
              name: src/syn_demo_0/tb/tb_defs.svh
              core: '::syn_demo:0'
            """
        )
        r = _parsed(tmp_path, edam_text, "syn", "::syn_demo:0")
        # tb_defs.svh is tb-tagged → not a synth source, and its tb/ dir is not a
        # synth include dir (only the rtl/include dir survives).
        assert all("tb_defs" not in f.name for f in r.rtl_source_files)
        assert r.rtl_include_dirs == ((tmp_path / "src/syn_demo_0/rtl/include").resolve(),)

    def test_sdc_files_surfaces_sdc_fileset_excluding_tb(self, tmp_path: Path):
        """ADR 0029: file_type:SDC files (non-tb) surface via sdc_files; a
        tb-tagged SDC is excluded, and SDCs never leak into the RTL source set."""
        edam_text = _EDAM_WITH_INCLUDE + textwrap.dedent(
            """\
            - file_type: SDC
              name: src/syn_demo_0/sdc/constraints.sdc
              core: '::syn_demo:0'
            - file_type: SDC
              tags:
              - tb
              name: src/syn_demo_0/tb/tb.sdc
              core: '::syn_demo:0'
            """
        )
        r = _parsed(tmp_path, edam_text, "syn", "::syn_demo:0")
        sdc_names = [f.name.split("/")[-1] for f in r.sdc_files]
        assert sdc_names == ["constraints.sdc"]  # tb.sdc excluded
        # An SDC is not (System)Verilog, so it must not reach the HDL source set.
        assert all(not f.name.endswith(".sdc") for f in r.rtl_hdl_source_files)


# ---------------------------------------------------------------------------
# resolve_target_handle — the FuseSoC setup command replaced by the shared runner fake
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# resolve_target_handle — real fusesoc end-to-end (gated on fusesoc being importable)
# ---------------------------------------------------------------------------


# FuseSoC's own command line, not the launcher; booley.fusesoc loads simplesat on 3.15 (#7146).
_PLAIN_FUSESOC = [
    sys.executable,
    "-c",
    "import booley.fusesoc; from fusesoc.main import main; main()",
]


class TestResolveTargetHandleReal:
    def test_isolated_constraint_is_exported_and_file_parameter_remains_authored(
        self, tmp_path: Path
    ) -> None:
        pytest.importorskip("fusesoc")
        project = tmp_path / "proj"
        cores = project / ".booley" / "cores"
        cores.mkdir(parents=True)
        (project / ".booley" / "booley.toml").write_text(
            "[stealth]\nenabled = true\nignore_native_cores = true\n", encoding="utf-8"
        )
        (project / "rtl").mkdir()
        (project / "constraints").mkdir()
        (project / "rtl" / "top.sv").write_text(
            "module top(input logic clk); endmodule\n", encoding="utf-8"
        )
        physical = project / "constraints" / "physical.sdc"
        physical.write_text("create_clock -period 10 [get_ports clk]\n", encoding="utf-8")
        symlink_or_skip(project / "constraints" / "timing.sdc", physical)
        (cores / "design.core").write_text(
            "CAPI=2:\n"
            "name: ::isolated:0\n"
            "filesets:\n"
            "  rtl:\n"
            "    files: [rtl/top.sv]\n"
            "    file_type: systemVerilogSource\n"
            "  constraints:\n"
            "    files:\n"
            "      - constraints/timing.sdc: {file_type: SDC}\n"
            "parameters:\n"
            "  CONFIG: {datatype: file, paramtype: plusarg, default: config/authored.cfg}\n"
            "targets:\n"
            "  synth:\n"
            "    default_tool: yosys\n"
            "    flow: generic\n"
            "    flow_options: {tool: yosys, arch: xilinx}\n"
            "    filesets: [rtl, constraints]\n"
            "    parameters: [CONFIG]\n"
            "    toplevel: top\n",
            encoding="utf-8",
        )

        resolved = resolve_target_handle(_handle(project, "synth"), build_root=project / "out")

        assert (
            Path(resolved.sdc_files[0].name).as_posix() == "src/isolated_0/constraints/timing.sdc"
        )
        assert resolved.parameters["CONFIG"]["default"] == "config/authored.cfg"

    def test_reused_work_root_switches_layout_and_eda_tool(self, tmp_path: Path) -> None:
        pytest.importorskip("fusesoc")
        p, b = tmp_path / "proj", tmp_path / "out"
        (p / "rtl").mkdir(parents=True)
        for i in range(1, 5):
            (p / "rtl" / f"top_v{i}.v").write_text(
                f"module top_v{i}; endmodule\n", encoding="utf-8"
            )
        foreign = [b / "other_0/sim/other_0.eda.yml", b / "design_0/sim-strict/design_0.eda.yml"]
        for f in foreign:
            f.parent.mkdir(parents=True)
            f.write_text("name: foreign\ntoplevel: foreign\nfiles: []\n", encoding="utf-8")
        env = {k: v for k, v in os.environ.items() if k != "FUSESOC_CORES"}
        env.update(
            {f"XDG_{k}_HOME": str(tmp_path / f"xdg-{k}") for k in ("CONFIG", "CACHE", "DATA")}
        )
        cmd = _fusesoc_cmd()
        steps = [
            ("flow: sim\n    flow_options: {tool: verilator}", "top_v1", "sim", "verilator"),
            ("default_tool: icarus", "top_v2", "sim-icarus", "icarus"),
            ("default_tool: verilator", "top_v3", "sim-verilator", "verilator"),
            ("flow: sim\n    flow_options: {tool: verilator}", "top_v4", "sim", "verilator"),
        ]
        for cfg, top, wd, eda_tool in steps:
            text = (
                f"CAPI=2:\nname: ::design:0\nfilesets:\n  rtl: {{files: [rtl/{top}.v], file_type: verilogSource}}\n"
                f"targets:\n  sim:\n    {cfg}\n    filesets: [rtl]\n    toplevel: {top}\n"
            )
            (p / "design.core").write_text(text, encoding="utf-8")
            r = resolve_target_handle(_handle(p, "sim"), build_root=b, fusesoc_cmd=cmd, env=env)
            assert (r.edam_path.parent.name, r.toplevel, r.configured_eda_tool) == (
                wd,
                top,
                eda_tool,
            )
        assert all(f.is_file() for f in foreign)

    @pytest.mark.parametrize(
        "root_file", ["none", "owned", "foreign", "foreign-registered"], ids=str
    )
    def test_real_setup_resolves_stealth_core_in_place(self, tmp_path: Path, root_file: str):
        pytest.importorskip("fusesoc")
        project = _stealth_layout(tmp_path, "projected")
        state = project / ".booley"
        git(project, "init", "-q", "-b", "main")
        (project / ".git" / "info" / "exclude").write_text(
            f"{state.name}\n.booley\n", encoding="utf-8"
        )
        core = next(iter(discover_cores(project)))
        stray = project / ".booley-projected-design.core"
        body = core.read_text(encoding="utf-8").split("\n", 1)[1].replace("tb_counter", "other")
        marker = "# Booley stealth core projection: .booley/cores/design.core\n"
        if root_file.startswith("foreign"):
            stray.write_text("CAPI=2:\n" + body, encoding="utf-8")
        if root_file == "foreign-registered":
            (project / "fusesoc.conf").write_text(
                f"[library.stealth]\nlocation = {core.parent.resolve()}\nsync-type = local\n",
                encoding="utf-8",
            )
        git(project, "add", "-A")
        git(project, "commit", "-qm", "fixture")
        if root_file == "owned":
            stray.write_text("CAPI=2:\n" + marker + body, encoding="utf-8")

        resolved = resolve_target_handle(_handle(project, "sim"), build_root=tmp_path / "out")

        assert resolved.toplevel == "tb_counter"
        assert stray.exists() is (root_file != "none")
        assert list(project.glob(".booley-projected-*")) == ([stray] if stray.exists() else [])
        assert git(project, "status", "--porcelain", "--untracked-files=no") == ""

    def test_plain_fusesoc_command_rejects_the_launcher_options(self, tmp_path: Path):
        pytest.importorskip("fusesoc")
        project = _stealth_layout(tmp_path, "projected", symlinked=False)

        with pytest.raises(
            TargetResolutionError, match="unrecognized arguments: --stealth-core-root="
        ):
            resolve_target_handle(
                _handle(project, "sim"), build_root=tmp_path / "out", fusesoc_cmd=_PLAIN_FUSESOC
            )

    def test_real_setup_ignores_invalid_native_core(self, tmp_path: Path):
        pytest.importorskip("fusesoc")
        project = tmp_path / "proj"
        (project / ".booley" / "cores").mkdir(parents=True)
        (project / ".booley" / "booley.toml").write_text(
            "[stealth]\nenabled = true\nignore_native_cores = true\n", encoding="utf-8"
        )
        (project / "rtl").mkdir()
        (project / "tb").mkdir()
        (project / "rtl" / "counter_pkg.sv").touch()
        (project / "rtl" / "counter.sv").touch()
        (project / "tb" / "tb_counter.sv").touch()
        _write_core(project / ".booley" / "cores", create_sources=False)
        (project / "broken.core").write_text(
            "CAPI=2:\nname: ::broken:0\nfilesets:\n  bad:\n    files: []\n    depend:\n",
            encoding="utf-8",
        )

        resolved = resolve_target_handle(_handle(project, "sim"), build_root=project / "out")

        assert resolved.toplevel == "tb_counter"

    @pytest.mark.parametrize("kind", ["generator", "script", "provider"])
    def test_isolated_project_resolves_imperative_cores(self, tmp_path: Path, kind: str):
        pytest.importorskip("fusesoc")
        project = tmp_path / "proj"
        (project / ".booley" / "cores").mkdir(parents=True)
        (project / ".booley" / "booley.toml").write_text(
            "[stealth]\nenabled = true\nignore_native_cores = true\n", encoding="utf-8"
        )
        (project / "rtl").mkdir()
        (project / "rtl" / "top.v").write_text("module top; endmodule\n", encoding="utf-8")
        (project / "gen.py").write_text(
            "import pathlib; pathlib.Path('generated.txt').write_text('ran')\n", encoding="utf-8"
        )
        (project / "broken.core").write_text("CAPI=2:\nname: [broken\n", encoding="utf-8")
        upstream = tmp_path / "upstream" / "dep.v"
        upstream.parent.mkdir()
        upstream.write_text("module dep; endmodule\n", encoding="utf-8")
        python = Path(sys.executable).as_posix()
        top: dict = {
            "name": "::design:0",
            "filesets": {"rtl": {"files": ["rtl/top.v"], "file_type": "verilogSource"}},
            "targets": {"sim": {"filesets": ["rtl"], "toplevel": "top", "default_tool": "icarus"}},
        }
        if kind == "generator":
            top["generators"] = {"gen": {"interpreter": python, "command": "gen.py"}}
            top["generate"] = {"gen1": {"generator": "gen"}}
            top["targets"]["sim"]["generate"] = ["gen1"]
        elif kind == "script":
            top["scripts"] = {"hook": {"cmd": [python, "-c", "pass"]}}
            top["targets"]["sim"]["hooks"] = {"pre_build": ["hook"]}
        else:
            top["filesets"]["rtl"]["depend"] = ["::dep:0"]
            dep = {
                "name": "::dep:0",
                "provider": {
                    "name": "url",
                    "url": f"file:{upstream.as_posix()}",
                    "filetype": "simple",
                },
                "filesets": {"rtl": {"files": ["dep.v"], "file_type": "verilogSource"}},
                "targets": {"default": {"filesets": ["rtl"]}},
            }
            (project / ".booley" / "cores" / "dep.core").write_text(
                "CAPI=2:\n" + yaml.safe_dump(dep), encoding="utf-8"
            )
        (project / ".booley" / "cores" / "design.core").write_text(
            "CAPI=2:\n" + yaml.safe_dump(top), encoding="utf-8"
        )
        env = {
            **os.environ,
            "XDG_CONFIG_HOME": str(tmp_path / "config"),
            "XDG_CACHE_HOME": str(tmp_path / "cache"),
            "XDG_DATA_HOME": str(tmp_path / "data"),
        }

        resolved = resolve_target_handle(_handle(project), build_root=project / "out", env=env)

        edam = yaml.safe_load(resolved.edam_path.read_text(encoding="utf-8"))
        assert {
            "generator": bool(list((project / "out").rglob("generated.txt"))),
            "script": bool(edam.get("hooks", {}).get("pre_build")),
            "provider": any(Path(file.name).name == "dep.v" for file in resolved.files),
        }[kind]

    @pytest.mark.parametrize(
        "copy", [None, ".booley/worktrees/stale", "build", "_build", ".runtime", "bulk"]
    )
    def test_real_setup_resolves_edam(self, tmp_path: Path, copy: str | None):
        pytest.importorskip("fusesoc")
        # Build a runnable project on disk.
        project = tmp_path / "proj"
        (project / "rtl").mkdir(parents=True)
        (project / "tb").mkdir(parents=True)
        (project / "rtl" / "counter_pkg.sv").write_text(
            "package counter_pkg; parameter int W=8; endpackage\n", encoding="utf-8"
        )
        (project / "rtl" / "counter.sv").write_text(
            "module counter(input logic clk); endmodule\n", encoding="utf-8"
        )
        (project / "tb" / "tb_counter.sv").write_text(
            "module tb_counter; counter dut(.clk(1'b0)); endmodule\n", encoding="utf-8"
        )
        _write_core(project)
        bulk = copy == "bulk"
        if bulk:  # enough ignored directories to outgrow one command-line argument
            for index in range(1500):
                (project / f"d{index:04d}{'x' * 90}" / "build").mkdir(parents=True)
            copy = f"d1499{'x' * 90}/build"
        if copy is not None:  # a same-VLNV copy with empty sources, and no FUSESOC_IGNORE marker
            _write_core(project / copy)
            for source in ("rtl/counter_pkg.sv", "rtl/counter.sv", "tb/tb_counter.sv"):
                (project / copy / source).parent.mkdir(parents=True, exist_ok=True)
                (project / copy / source).write_bytes(b"")

        handoffs: list[tuple[Path, int]] = []

        def runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            done = subprocess.run(cmd, check=False, timeout=hang_guard_s(), **kwargs)
            for argument in cmd:
                if argument.startswith("--ignored-dirs-file="):
                    path = Path(argument.partition("=")[2])
                    handoffs.append((path, path.stat().st_size))
            return done

        result = resolve_target_handle(
            _handle(project, "sim"),
            build_root=tmp_path / "build",
            fusesoc_cmd=_fusesoc_cmd(),
            runner=runner,
        )
        for path, _size in handoffs:  # outside the Project Root, and gone after the run
            assert not path.exists()
            assert not path.resolve().is_relative_to(project.resolve())
        if copy is not None:
            assert len(handoffs) == 1
        if bulk:
            assert handoffs[0][1] > 131072  # more than one command-line argument holds
        assert result.toplevel == "tb_counter"
        for rtl_file in result.rtl_files:  # the authored RTL is exported, not the copy's
            exported = (result.build_root / rtl_file.name).read_text(encoding="utf-8")
            assert exported.strip(), "the copy replaced the authored core"
        assert result.eda_tool == "verilator"
        assert [f.name.split("/")[-1] for f in result.tb_files] == ["tb_counter.sv"]
        assert len(result.rtl_files) == 2
        assert (result.build_root / "Makefile").exists()


def test_declared_string_inspection_remains_read_only(tmp_path: Path):
    (tmp_path / "top.sv").write_text('module top #(parameter string NAME="X")(); endmodule\n')
    (tmp_path / "proof.core").write_text("""CAPI=2:
name: proof:string:inspection:1
filesets:
  rtl:
    files: [top.sv]
    file_type: systemVerilogSource
parameters:
  NAME: {datatype: str, paramtype: vlogparam, default: '"MAC"'}
targets:
  synth:
    flow: generic
    flow_options: {tool: yosys, arch: xilinx}
    filesets: [rtl]
    parameters: [NAME]
    toplevel: top
""")
    before = {
        path.relative_to(tmp_path): path.read_bytes()
        for path in tmp_path.rglob("*")
        if path.is_file()
    }
    catalog = TargetCatalog.build(tmp_path)
    inspection = catalog.inspect(catalog.select("synth", for_flow="synth"))
    assert inspection.parameters["NAME"]["datatype"] == "str"
    assert inspection.parameters["NAME"]["default"] == '"MAC"'
    assert {
        path.relative_to(tmp_path): path.read_bytes()
        for path in tmp_path.rglob("*")
        if path.is_file()
    } == before


# ---------------------------------------------------------------------------
# target_source_files_for_ref — pre-resolve RTL/TB partition from the .core (dec 13)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("filesets", "target", "rtl", "tb"),
    [
        pytest.param(
            "  rtl:\n    files:\n      - rtl/dut.sv: {file_type: systemVerilogSource}\n",
            "sim: {default_tool: yosys, filesets: [rtl], toplevel: dut}",
            ("rtl/dut.sv",),
            (),
            id="rtl-only",
        ),
        pytest.param(
            "  rtl:\n    files:\n"
            "      - rtl/defs.svh: {file_type: systemVerilogSource, is_include_file: true}\n"
            "      - rtl/dut.sv: {file_type: systemVerilogSource}\n"
            "  tb:\n    files: [tb/tb_dut.sv]\n    tags: [tb]\n",
            "sim: {filesets: [rtl, tb], toplevel: tb_dut}",
            ("rtl/dut.sv",),  # the include header is not a compiled source
            ("tb/tb_dut.sv",),
            id="include-header",
        ),
        pytest.param(
            "  src:\n    files:\n"
            "      - rtl/dut.sv: {file_type: systemVerilogSource}\n"
            "      - tb/tb_dut.sv: {file_type: systemVerilogSource, tags: [tb]}\n",
            "sim: {filesets: [src], toplevel: tb_dut}",
            ("rtl/dut.sv",),
            ("tb/tb_dut.sv",),
            id="per-file-tb-tag",
        ),
        pytest.param(
            "  rtl:\n    files: [rtl/dut.sv]\n  tb:\n    files: [tb/tb_dut.sv]\n",
            "sim: {filesets: [rtl, tb], toplevel: tb_dut}",
            ("rtl/dut.sv", "tb/tb_dut.sv"),  # no tags: [tb] → the testbench reads as RTL
            (),
            id="untagged-tb-fileset",
        ),
        pytest.param(
            # CAPI2 `filesets_append` (the `<<: *default_target` idiom) is walked like
            # `filesets`: ibex's booley_sim adds its tb-tagged .vmem fileset that way.
            "  rtl:\n    files: [rtl/counter.sv]\n"
            "  fw:\n    files: [{sw/firmware.vmem: {file_type: user}}]\n    tags: [tb]\n",
            "default: &default_target {filesets: [rtl]}\n"
            "  sim: {<<: *default_target, flow: sim, flow_options: {tool: verilator},"
            " filesets_append: [fw], toplevel: counter}",
            ("rtl/counter.sv",),
            ("sw/firmware.vmem",),
            id="filesets-append",
        ),
    ],
)
def test_target_sources_partition_by_tb_tag(
    tmp_path: Path, filesets: str, target: str, rtl: tuple[str, ...], tb: tuple[str, ...]
):
    text = f"CAPI=2:\nname: ::demo:0\nfilesets:\n{filesets}targets:\n  {target}\n"
    _write_core(tmp_path, text)
    sources = _sources(tmp_path)
    assert sources.rtl_source_files == rtl
    assert sources.tb_files == tb


def test_target_sources_follow_the_given_declaration(tmp_path: Path):
    """Sources come from the declaration passed in, not a fresh lookup of its bare name."""
    _write_core(tmp_path / "a")
    _write_core(tmp_path / "b", _CORE_TEXT.replace("::demo_core:0", "::other_core:0"))

    sources = _sources(tmp_path, "other_core#sim")

    assert sources.rtl_source_files == ("b/rtl/counter_pkg.sv", "b/rtl/counter.sv")
    assert sources.tb_files == ("b/tb/tb_counter.sv",)


def test_explicit_target_sources_report_only_authored_tb_tags(tmp_path: Path):
    """Doctor's raw tag inventory: an untagged testbench fileset stays RTL, and a
    dependency core contributes its default Target's files."""
    _write_core(
        tmp_path,
        "CAPI=2:\nname: ::untagged:0\nfilesets:\n"
        "  rtl: {files: [rtl/dut.sv], depend: [acme:lib:dep]}\n"
        "  tb: {files: [tb/tb_dut.sv]}\n"
        "  tagged: {files: [tb/tb_tagged.sv], tags: [tb]}\n"
        "targets:\n"
        '  sim: {filesets: [rtl, tb, tagged, "tool_x ? (absent)"], toplevel: tb_dut}\n',
    )
    _write_core(tmp_path / "dep", _leaf_core("dep"))

    sources = fusesoc_registry.explicit_target_sources(tmp_path, _handle(tmp_path))

    assert sources.rtl_source_files == ("dep/rtl/dep.sv", "rtl/dut.sv", "tb/tb_dut.sv")
    assert sources.tb_files == ("tb/tb_tagged.sv",)


class TestTargetSourceFilesDependencyClosure:
    """F-27: the DUT commonly arrives through a dependency, not the root core.

    Ibex's sim Target's root fileset owns the C++/firmware harness while
    `ibex_top_tracing.sv` is contributed transitively, so a root-core-only
    read returned no RTL at all and the Mutation Flow failed before injection.
    """

    @pytest.mark.parametrize(
        ("include_dependencies", "rtl"),
        [(False, ()), (True, ("vendor/core/rtl/dut.sv", "vendor/core/rtl/dut_pkg.sv"))],
        ids=["root-only", "closure"],
    )
    def test_closure_read_finds_the_transitive_dut(
        self, tmp_path: Path, include_dependencies: bool, rtl: tuple[str, ...]
    ):
        harness = textwrap.dedent(
            """\
            CAPI=2:
            name: acme:demo:port:0
            filesets:
              harness:
                files:
                  - tb/harness.cpp: {file_type: cppSource}
                  - tb/tb_top.sv: {file_type: systemVerilogSource, tags: [tb]}
                depend: [acme:demo:core]
            targets:
              sim:
                default_tool: verilator
                filesets: [harness]
                toplevel: tb_top
            """
        )
        _write_core(tmp_path, harness)
        dut = textwrap.dedent(
            """\
            CAPI=2:
            name: acme:demo:core:0
            filesets:
              rtl:
                files:
                  - rtl/dut.sv: {file_type: systemVerilogSource}
                  - rtl/dut_pkg.sv: {file_type: systemVerilogSource}
            targets:
              default:
                filesets: [rtl]
            """
        )
        dep_core = tmp_path / "vendor" / "core" / "dut.core"
        dep_core.parent.mkdir(parents=True)
        dep_core.write_text(dut, encoding="utf-8")
        touch_declared_sources(dep_core)

        src = _sources(tmp_path, include_dependencies=include_dependencies)

        assert src.rtl_source_files == rtl
        # Both inferred C++ harness and explicitly tagged HDL remain TB.
        assert src.tb_files == ("tb/harness.cpp", "tb/tb_top.sv")

    def test_unresolvable_dependency_does_not_break_the_read(self, tmp_path: Path):
        core = textwrap.dedent(
            """\
            CAPI=2:
            name: acme:demo:port:0
            filesets:
              harness:
                files:
                  - rtl/top.sv: {file_type: systemVerilogSource}
                depend: [acme:demo:absent]
            targets:
              sim:
                filesets: [harness]
                toplevel: top
            """
        )
        _write_core(tmp_path, core)
        src = _sources(tmp_path, include_dependencies=True)
        assert src.rtl_source_files == ("rtl/top.sv",)

    def test_target_source_files_rebases_stealth_core_paths(self, tmp_path: Path):
        """A CAPI2 fileset path is relative to its .core's directory. For a
        state-zone core (ADR 0036 stealth cores) that is NOT the Project Root,
        so returned paths must be re-based project-relative — consumers join
        them onto the root (doctor's sentinel scan, the Mutation Flow's DUT list)
        and used to silently read the wrong file, or none at all."""
        state_cores = tmp_path / ".booley" / "cores"
        state_cores.mkdir(parents=True)
        text = textwrap.dedent(
            """\
            CAPI=2:
            name: ::demo-booley:0
            filesets:
              rtl:
                files:
                  - rtl/counter.sv: {file_type: systemVerilogSource}
              tb:
                files:
                  - tb_directed.sv: {file_type: systemVerilogSource}
                tags: [tb]
            targets:
              sim:
                flow: sim
                flow_options: {tool: verilator}
                filesets: [rtl, tb]
                toplevel: tb
            """
        )
        _write_core(state_cores, text)
        src = _sources(tmp_path)
        assert src.rtl_source_files == (".booley/cores/rtl/counter.sv",)
        assert src.tb_files == (".booley/cores/tb_directed.sv",)


# ---------------------------------------------------------------------------
# CAPI2 array-field schema (cheap host-side subset — the "must be array" class
# that Booley's tolerant reader accepts but FuseSoC rejects at resolution).
# ---------------------------------------------------------------------------


def test_possible_target_parameters_preserve_values_and_conditionals() -> None:
    target = {
        "parameters": ["MESSAGE=hello world"],
        "parameters_append": ["tool_icarus ? (ENABLE_ZBB=1)", "!tool_icarus ? (ENABLE_ZBB=0)"],
    }

    assert possible_target_parameter_names(target) == ["MESSAGE", "ENABLE_ZBB"]


def test_target_parameter_definitions_return_only_local_declarations() -> None:
    document = {"parameters": {"WIDTH": {"datatype": "int", "paramtype": "vlogparam"}}}
    target = {"parameters": ["WIDTH=8", "DEPENDENCY_MODE=fast"]}

    assert target_parameter_definitions(document, target) == {
        "WIDTH": {"datatype": "int", "paramtype": "vlogparam"}
    }


def test_core_target_flow_option() -> None:
    doc = {"targets": {"synth": {"flow": "generic", "flow_options": {"arch": "xilinx"}}}}
    assert core_target_flow_option(doc, "synth", "arch") == "xilinx"
    assert core_target_flow_option(doc, "synth", "missing") is None
    assert core_target_flow_option(doc, "nope", "arch") is None


# A stealth core's paths are re-based onto the Project Root, as doctor's tracked-file
# check joins them there: its `fw/boot.hex` is `.booley/cores/fw/boot.hex`.
@pytest.mark.parametrize("location", ["", ".booley/cores/"], ids=["project-root", "stealth"])
def test_all_referenced_files_lists_every_fileset_file_including_data(
    tmp_path: Path, location: str
):
    # A file_type: user data file (e.g. firmware hex) must be surfaced so the
    # untracked-file doctor check can see it.
    text = _CORE_TEXT.replace(
        "      - tb/tb_counter.sv: {file_type: systemVerilogSource}\n",
        "      - tb/tb_counter.sv: {file_type: systemVerilogSource}\n"
        "      - firmware/firmware.hex: {file_type: user}\n",
    )
    _write_core(tmp_path / location, text)
    assert sorted(all_referenced_files(tmp_path)) == [
        f"{location}firmware/firmware.hex",
        f"{location}rtl/counter.sv",
        f"{location}rtl/counter_pkg.sv",
        f"{location}tb/tb_counter.sv",
    ]


@pytest.mark.parametrize(
    ("attrs", "expected"),
    [
        ("{file_type: user, tags: [vendored]}", {"tb/test.elf"}),
        ("{file_type: user}", set()),
        # QA-3: the marker is the CAPI2-valid ``tags: [vendored]``; a bare
        # ``vendored: true`` (which real fusesoc rejects) marks nothing.
        ("{file_type: user, vendored: true}", set()),
    ],
    ids=["tag", "no-annotation", "bare-key"],
)
def test_vendored_files(tmp_path: Path, attrs: str, expected: set[str]):
    text = textwrap.dedent(
        f"""\
        CAPI=2:
        name: ::demo:0
        filesets:
          fw:
            files:
              - tb/test.elf: {attrs}
              - firmware/firmware.hex: {{file_type: user}}
        targets:
          sim: {{flow: sim, filesets: [fw]}}
        """
    )
    _write_core(tmp_path, text)
    assert vendored_files(tmp_path) == expected


# ---------------------------------------------------------------------------
# core_closure — scope host-side .core audits to reachable cores
# ---------------------------------------------------------------------------


class TestSelectableCoreClosure:
    """A 208-core monorepo must not fold every unselectable core into the
    host-side .core audits; the closure walks the selectable Targets' CAPI2
    depend graph so only reachable cores are in scope (SETUP-19)."""

    def test_none_without_seed(self, tmp_path: Path):
        # No seed Targets (ADR 0030) → None → caller audits every core.
        _write_core(tmp_path / "ip")
        catalog = TargetCatalog.build(tmp_path)
        assert catalog.core_closure([]) is None

    def test_closure_reaches_transitive_depends(self, tmp_path: Path):
        # top --depend--> dep --depend--> deep; a fourth, unrelated core stays out.
        top = _write_core(tmp_path / "top", _root_core("top", "acme:lib:dep"))
        dep = _write_core(tmp_path / "dep", _leaf_core("dep", "depend: [acme:lib:deep]"))
        # A dependency core needs no targets: the walk reads its filesets alone.
        deep = _write_core(tmp_path / "deep", "CAPI=2:\nname: acme:lib:deep:0\nfilesets: {}\n")
        _write_core(tmp_path / "island", _leaf_core("island"))  # unreachable

        # Seed the project's declared Target (`sim`, declared only by top).
        catalog = TargetCatalog.build(tmp_path)
        closure = catalog.core_closure([catalog.select("sim")])
        assert closure == frozenset({top, dep, deep})

    def test_version_independent_depend_match(self, tmp_path: Path):
        # A versioned/operator-qualified depend still reaches the dep core.
        top = _write_core(tmp_path / "top", _root_core("top", "(>=acme:lib:dep:1.0)"))
        dep = _write_core(tmp_path / "dep", _leaf_core("dep"))
        catalog = TargetCatalog.build(tmp_path)
        assert catalog.core_closure([catalog.select("sim")]) == frozenset({top, dep})

    def test_unprovided_dependencies_match_by_identity(self, tmp_path: Path):
        # A versioned, operator-prefixed depend on a Project core is provided by
        # identity; an unprovided one is named as written, every spelling of it.
        _write_core(
            tmp_path / "top",
            _root_core("top", '(>=acme:lib:dep:1.0), "tool_verilator? (>=::vlog_tb_utils:1.1)"'),
        )
        _write_core(tmp_path / "dep", _leaf_core("dep", "depend: ['::vlog_tb_utils:2.0']"))
        catalog = TargetCatalog.build(tmp_path)
        assert catalog.unprovided_dependencies(catalog.select("sim")) == (
            "::vlog_tb_utils:2.0",
            ">=::vlog_tb_utils:1.1",
        )

    def test_unprovided_dependencies_include_depend_append(self, tmp_path: Path):
        # FuseSoC merges a fileset's depend_append into depend: both are collected,
        # directly and through a Project core.
        _write_core(
            tmp_path / "top",
            _root_core("top", "acme:lib:dep").replace(
                "    depend:", "    depend_append: ['::appended:0']\n    depend:"
            ),
        )
        _write_core(tmp_path / "dep", _leaf_core("dep", "depend_append: ['::deep_appended:0']"))
        catalog = TargetCatalog.build(tmp_path)
        assert catalog.unprovided_dependencies(catalog.select("sim")) == (
            "::appended:0",
            "::deep_appended:0",
        )

    def test_unprovided_dependency_hint_names_each_of_several(self):
        hint = fusesoc_registry.unprovided_dependency_hint(["::a:0", "::b:0"])
        assert hint.startswith("no Project .core provides '::a:0', '::b:0': ")
        assert "copy each into the repository as a .core, or drop its depend:" in hint

    def test_unselectable_sibling_target_does_not_widen_closure(self, tmp_path: Path):
        # top's seeded `sim` depends on dep; its *unseeded* `alt` target depends on
        # rogue — rogue must NOT enter the closure (precise per-Target seeding).
        top_text = _root_core("top", "acme:lib:dep") + textwrap.dedent(
            """\
              alt:
                flow: sim
                flow_options: {tool: verilator}
                filesets: [alt]
                depend: [acme:lib:rogue]
            """
        )
        # Give `alt` its own fileset so the target is structurally valid.
        top_text = top_text.replace(
            "  rtl:\n",
            "  alt:\n    files:\n      - rtl/alt.sv: {file_type: systemVerilogSource}\n  rtl:\n",
            1,
        )
        top = _write_core(tmp_path / "top", top_text)
        dep = _write_core(tmp_path / "dep", _leaf_core("dep"))
        _write_core(tmp_path / "rogue", _leaf_core("rogue"))
        # Seed only `sim` (not `alt`), so rogue stays out of the closure.
        catalog = TargetCatalog.build(tmp_path)
        closure = catalog.core_closure([catalog.select("sim")])
        assert closure == frozenset({top, dep})


# ---------------------------------------------------------------------------
# setup_command_for_handle — tool_<x> use-flag injection for flow-API Targets
# ---------------------------------------------------------------------------


class TestSetupCommandEdaToolFlag:
    """Flow-API Targets don't set the upstream ``tool_<x>`` use-flag the legacy
    FuseSoC API
    sets, silently dropping `tool_verilator ? (...)` filesets (lowRISC gates
    its C++ harness and lint waivers behind them). setup_command_for_handle re-injects
    the flag for the declared EDA tool."""

    def test_flow_api_target_gets_upstream_tool_flag(self, tmp_path: Path):
        _write_core(tmp_path / "ip")  # 'sim': flow: sim, flow_options.eda_tool: verilator
        cmd = _setup_cmd(tmp_path)
        joined = " ".join(cmd)
        assert "--flag tool_verilator" in joined
        # run-subcommand option: must come after 'run', before the VLNV.
        assert cmd.index("--flag") > cmd.index("run")
        assert cmd.index("--flag") < cmd.index("::demo_core:0")

    def test_legacy_fusesoc_api_target_gets_no_flag(self, tmp_path: Path):
        legacy = _CORE_TEXT.replace("    flow: sim\n", "").replace(
            "    flow_options:\n      tool: verilator\n", ""
        )
        _write_core(tmp_path / "ip", legacy)
        cmd = _setup_cmd(tmp_path)
        assert "--flag" not in cmd  # legacy API sets tool_verilator natively

    def test_handle_setup_transports_backend_options_after_vlnv(self, tmp_path: Path):
        _write_core(tmp_path / "ip")
        handle = TargetCatalog.build(tmp_path).select("sim", for_flow="sim")

        default = setup_command_for_handle(handle, build_root=tmp_path / "b")
        explicit_empty = setup_command_for_handle(
            handle, build_root=tmp_path / "b", backend_arguments=()
        )
        injected = setup_command_for_handle(
            handle, build_root=tmp_path / "b", backend_arguments=("-j4", "VM_PARALLEL_BUILDS=1")
        )

        assert default == explicit_empty
        assert injected[:-1] == default
        assert injected[-1] == "--make_options=-j4 VM_PARALLEL_BUILDS=1"


# ---------------------------------------------------------------------------
# Legacy tools-section Target (F-6)
# ---------------------------------------------------------------------------


class TestLegacyToolsSectionTarget:
    """Legacy Targets declare no Flow, though their EDA tool remains readable."""

    _LEGACY = """\
CAPI=2:
name: ::oc_i2c:0
filesets:
  rtl: {files: [rtl/i2c.v], file_type: verilogSource}
targets:
  sim:
    filesets: [rtl]
    default_tool: icarus
    toplevel: tb
    tools:
      icarus: {iverilog_options: [-g2012]}
"""

    def test_legacy_target_still_reports_its_eda_tool(self, tmp_path: Path):
        # The EDA tool is readable (via the upstream default_tool mirror); only flow is absent.
        doc = read_core(_write_core(tmp_path, self._LEGACY))
        assert core_target_eda_tool(doc, "sim") == "icarus"
        assert core_target_flow(doc, "sim") is None


@pytest.mark.parametrize("eda_tool", ["verilator", "verible", "veriblelint"])
@pytest.mark.parametrize("options", [None, {}, {"ruleset": "all"}, {"tool": ""}, {"tool": None}])
def test_mixed_lint_enumeration_provenance(tmp_path, eda_tool, options):
    import yaml

    target = {"flow": "lint", "default_tool": eda_tool}
    if options is not None:
        target["flow_options"] = options
    (tmp_path / "mixed.core").write_text(
        "CAPI=2:\n"
        + yaml.safe_dump({"name": "acme:ip:mixed:1.0", "targets": {"lint_mixed": target}})
    )
    handle = _handles(tmp_path)["lint_mixed"]
    assert handle.eda_tool == eda_tool
    assert handle.lint_flow_eda_tool_missing
    command = _setup_cmd(tmp_path, "lint_mixed")
    assert f"tool_{eda_tool}" in command


@pytest.mark.parametrize(
    "flow,eda_tool",
    [
        (None, "verible"),
        (None, "veriblelint"),
        ("sim", "verilator"),
        ("generic", "yosys"),
        ("lint", "yosys"),
        ("lint", "vivado"),
        ("lint", "slang"),
    ],
)
def test_mixed_lint_authored_selection_controls(tmp_path, flow, eda_tool):
    import yaml

    target = {"default_tool": eda_tool}
    if flow is not None:
        target["flow"] = flow
    (tmp_path / "control.core").write_text(
        "CAPI=2:\n"
        + yaml.safe_dump({"name": "acme:ip:control:1.0", "targets": {"control": target}})
    )
    handle = _handles(tmp_path)["control"]
    assert handle.eda_tool == eda_tool
    assert handle.lint_flow_eda_tool_missing is (flow == "lint")


@pytest.mark.parametrize("eda_tool", ["verilator", "verible", "veriblelint", "slang"])
def test_explicit_lint_option_precedence_control(tmp_path, eda_tool):
    (tmp_path / "control.core").write_text(
        "CAPI=2:\nname: acme:ip:control:1.0\ntargets:\n  lint_control:\n    flow: lint\n    default_tool: yosys\n"
        + f"    flow_options: {{tool: {eda_tool}}}\n"
    )
    handle = _handles(tmp_path)["lint_control"]
    assert handle.eda_tool == eda_tool
    assert handle.lint_flow_eda_tool_missing is False
    assert flow_can_drive("lint", handle) is (eda_tool != "slang")


_STEALTH_MODES = {
    "projected": "[stealth]\nenabled = true\n",
    "isolated": "[stealth]\nenabled = true\nignore_native_cores = true\n",
}


def _stealth_layout(
    tmp_path: Path, mode: str, *, symlinked: bool = False, linked_cores: bool = False
) -> Path:
    """One Project whose `.booley` is real (optionally with linked `cores`) or symlinked."""
    name = "linked" if symlinked else ("linked-cores" if linked_cores else "real")
    project = tmp_path / name
    project.mkdir()
    if symlinked:
        booley_dir = symlinked_booley_dir(project, tmp_path / "external-booley")
    else:
        booley_dir = project / ".booley"
        booley_dir.mkdir(parents=True)
        if linked_cores:
            external_cores = tmp_path / "external-cores"
            external_cores.mkdir()
            symlink_or_skip(booley_dir / "cores", external_cores, target_is_directory=True)
        else:
            (booley_dir / "cores").mkdir()
    (booley_dir / "booley.toml").write_text(_STEALTH_MODES[mode], encoding="utf-8")
    (booley_dir / "FUSESOC_IGNORE").write_text("", encoding="utf-8")
    _write_core(booley_dir / "cores", _CORE_TEXT, create_sources=False)
    for relative in ("rtl/counter_pkg.sv", "rtl/counter.sv", "tb/tb_counter.sv"):
        (project / relative).parent.mkdir(parents=True, exist_ok=True)
        (project / relative).write_text("// fixture\n", encoding="utf-8")
    return project


_VERDICT_CORE = """\
CAPI=2:
name: acme:ip:verdict:0
filesets:
  rtl: {{files: [{path}: {{file_type: systemVerilogSource}}]}}
targets:
  lint: {{flow: lint, filesets: [rtl], toplevel: top{extra}}}
"""


def test_fusesoc_core_rejection_matches_fusesoc_on_valid_and_invalid_cores(tmp_path: Path) -> None:
    """Valid cores (incl. Windows separators inspection normalizes) pass; unknown keys fail."""
    valid = tmp_path / "valid.core"
    valid.write_text(_VERDICT_CORE.format(path="rtl\\top.sv", extra=""), encoding="utf-8")
    assert fusesoc_registry.fusesoc_core_rejection(valid) is None

    invalid = tmp_path / "invalid.core"
    invalid.write_text(
        _VERDICT_CORE.format(path="rtl/top.sv", extra=", bogus: 1"), encoding="utf-8"
    )
    rejection = fusesoc_registry.fusesoc_core_rejection(invalid)
    assert rejection is not None
    assert rejection.target == "lint"
    assert "bogus" in rejection.message
    assert not rejection.misplaced_booley


def test_fusesoc_core_rejection_ignores_files_fusesoc_skips_silently(tmp_path: Path) -> None:
    """FuseSoC's scan skips a core without the ``CAPI=2:`` first line: no verdict."""
    headerless = tmp_path / "headerless.core"
    headerless.write_text("name: acme:ip:x:0\ntargets: {a: {bogus: 1}}\n", encoding="utf-8")
    assert fusesoc_registry.fusesoc_core_rejection(headerless) is None
