"""Tests for the `booley targets` CLI verb (listing / filters / detail / --json)."""

from __future__ import annotations

import json
import os
import re
import sys
import textwrap
from pathlib import Path
from unittest import mock

import pytest

from booley.fusesoc import target_setup
from booley.harness import booley as tlr
from booley.presentation import colors
from booley.runtime.runtime_context import RuntimeLocation
from booley.targets.domain import TargetResolutionError
from tests.fusesoc_test_support import INHERITED_CORE_TEXT
from tests.sandbox_venue_fake import place

_CORE = textwrap.dedent(
    """\
    CAPI=2:
    name: acme:ip:alpha:1.0

    filesets:
      rtl:
        files:
          - rtl/alpha.sv: {file_type: systemVerilogSource}
      tb:
        files:
          - tb/tb_alpha.sv: {file_type: systemVerilogSource}
        tags: [tb]

    targets:
      default:
        filesets: [rtl]
      sim:
        flow: sim
        flow_options: {tool: verilator, booley: {doctor: [sim]}}
        filesets: [rtl, tb]
        toplevel: tb_alpha
      synth:
        flow: generic
        flow_options: {tool: yosys, arch: xilinx}
        filesets: [rtl]
        toplevel: alpha
      lint_selftest_bad:
        flow: lint
        flow_options: {tool: verilator, booley: {doctor_selftest: true}}
        filesets: [rtl]
    """
)


@pytest.fixture
def project(tmp_path: Path) -> Path:
    (tmp_path / "alpha.core").write_text(_CORE, encoding="utf-8")
    (tmp_path / ".booley" / "config").mkdir(parents=True, exist_ok=True)
    (tmp_path / ".booley" / "config" / "booley.toml").write_text("[flows.sim]\n", encoding="utf-8")
    return tmp_path


_EXTRA_CORE = textwrap.dedent(
    """\
    CAPI=2:
    name: acme:ip:extra:1.0

    targets:
      lint_bad:
        flow: lint
        flow_options: {tool: slang}
      sim_cocotb:
        flow: sim
        flow_options: {tool: verilator, cocotb_module: tb_alpha_tests}
    """
)

_SYNTH_CORE = textwrap.dedent(
    """\
    CAPI=2:
    name: acme:ip:modes:1.0

    targets:
      synth_physical:
        flow: generic
        flow_options: {tool: yosys, arch: xilinx, synth_mode: physical, frontend: slang}
      synth_logical:
        flow: generic
        flow_options: {tool: yosys, arch: xilinx, synth_mode: logical, frontend: slang}
      synth_bad:
        flow: generic
        flow_options: {tool: yosys, arch: xilinx, synth_mode: fast}
      sim_sv2v:
        flow: sim
        flow_options: {tool: icarus, frontends: [sv2v]}
    """
)

_SUPPORTED = r"verilator, verible, or veriblelint.*explicit"
_LISTING = "booley targets --for lint"
_NO_DEFAULT = "default_tool does not supply it"
_FOOTER = (
    "✓ = selected by flow_options.booley.doctor · "
    "`booley targets <name>` resolves parameters/files/SDC/XDC"
)


def _cells(line: str) -> list[str]:
    """Split a table line into cells at runs of two or more spaces."""
    return re.split(r"\s{2,}", line.strip())


def _run(project: Path, *argv: str) -> int:
    """``booley -C <project> targets <argv>`` through ``main()``; output goes to stdout.

    ``BOOLEY_EGRESS=unproxied`` stops the CLI writing the Sandbox proxy into ``os.environ``;
    ``patch.dict`` restores the environment afterwards.
    """
    argv = ["booley", "-C", str(project), "targets", *argv]
    with (
        mock.patch.object(sys, "argv", argv),
        mock.patch.dict(os.environ, BOOLEY_EGRESS="unproxied"),
    ):
        return tlr.main()


class TestTargetsListing:
    def test_listing_has_header_groups_flow_doctor_and_footer(self, project: Path, capsys):
        (project / "x.core").write_text(_EXTRA_CORE, encoding="utf-8")
        assert _run(project) == 0
        out = capsys.readouterr().out
        lines = out.splitlines()

        assert _cells(lines[0]) == ["TARGET", "FLOW", "EDA TOOL", "TOP", "DOCTOR"]
        assert set(lines[1].strip()) <= {"─", " "}
        assert "acme:ip:alpha:1.0  (alpha.core)" in lines
        rows = {_cells(line)[0]: _cells(line) for line in lines if line.startswith("  ")}
        assert rows["sim"] == ["sim", "sim", "verilator", "tb_alpha", "✓ sim"]
        assert rows["synth"][1] == "synth" and rows["synth"][-1] == "alpha"
        assert len(rows["synth"]) == 4  # empty DOCTOR cell leaves no cell behind
        assert rows["lint_bad"][1] == "-"
        assert "generic" not in out and "top=" not in out
        assert lines[-1] == _FOOTER
        assert lines[-2] == ""
        assert "\n\n\n" not in out

    def test_listing_styles_groups_names_and_doctor(self, project: Path, capsys, monkeypatch):
        monkeypatch.setattr(colors, "COLORS_ENABLED", True)
        assert _run(project) == 0
        out = capsys.readouterr().out
        group_line = next(line for line in out.splitlines() if "acme:ip:alpha:1.0" in line)

        assert group_line.startswith(colors.bold_accent("acme:ip:alpha:1.0"))
        assert colors.dim("(alpha.core)") in group_line
        assert colors.bold("sim") in out
        assert colors.green("✓ sim") in out
        assert colors.dim(_FOOTER) in out

    def test_piped_listing_is_aligned_plain_text(self, project: Path, capsys, monkeypatch):
        for var in ("FORCE_COLOR", "NO_COLOR"):
            monkeypatch.delenv(var, raising=False)
        monkeypatch.setenv("TERM", "xterm")
        # The real pipe decision: captured stdout is not a TTY. Colors decide once at import;
        # only this private function re-reads the terminal without reloading the module.
        monkeypatch.setattr(colors, "COLORS_ENABLED", colors._color_supported())
        (project / "x.core").write_text(_EXTRA_CORE, encoding="utf-8")
        assert _run(project) == 0
        lines = capsys.readouterr().out.splitlines()

        assert not any("\x1b" in line for line in lines)
        header = lines[0]
        assert _cells(header)[0] == "TARGET"
        starts = [header.index(h) for h in ("TARGET", "FLOW", "EDA TOOL", "TOP", "DOCTOR")]
        wanted = {"sim", "synth", "lint_bad", "sim_cocotb"}
        found = 0
        for number, line in enumerate(lines):
            if not line.startswith("  ") or line.split()[0] not in wanted:
                continue
            found += 1
            # every cell (runs of text split at 2+ spaces) starts at a header column
            for cell in re.finditer(r"\S+(?: \S+)*", line):
                assert cell.start() in starts, line
            if line.split()[0] == "sim_cocotb":
                assert lines[number + 1].strip() == "cocotb tb_alpha_tests"
        assert found == len(wanted)

    def test_no_cores_message(self, tmp_path: Path, capsys):
        (tmp_path / "empty" / ".booley").mkdir(parents=True)
        assert _run(tmp_path / "empty") == 0
        assert "no .core Targets authored yet" in capsys.readouterr().out

    def test_targets_excludes_fusesoc_rejected_core_and_warns_once(self, project: Path, capsys):
        broken = (
            "CAPI=2:\nname: acme:ip:broken:1.0\nfilesets:\n  tb:\n    depend:\n"
            "targets:\n"
            "  bad_sim_a:\n    flow: sim\n    flow_options: {tool: verilator}\n    filesets: [tb]\n"
            "  bad_sim_b:\n    flow: sim\n    flow_options: {tool: verilator}\n    filesets: [tb]\n"
        )
        (project / "broken.core").write_bytes(broken.encode())
        warning = (
            "broken.core: FuseSoC rejects this .core (Targets unusable): "
            "filesets.tb.depend must be array"
        )

        assert _run(project, "--for", "sim") == 0
        out = capsys.readouterr().out
        assert "sim" in out
        assert "bad_sim_a" not in out and "bad_sim_b" not in out
        assert out.count(f"WARNING: {warning}") == 1

        assert _run(project, "--for", "sim", "--json") == 0
        payload = json.loads(capsys.readouterr().out)
        assert [t["name"] for c in payload["cores"] for t in c["targets"]] == ["sim"]
        assert payload["warnings"] == [warning]

        (project / "alpha.core").unlink()
        assert _run(project) == 0
        all_bad = capsys.readouterr().out
        assert "(no Targets match)" in all_bad
        assert f"WARNING: {warning}" in all_bad
        assert "no .core Targets authored yet" not in all_bad

    def test_host_detail_on_rejected_core_omits_sandbox_entry_hint(
        self, project: Path, capsys, monkeypatch
    ):
        place(monkeypatch, RuntimeLocation.HOST)
        (project / "broken.core").write_bytes(
            b"CAPI=2:\nname: acme:ip:broken:1.0\nfilesets:\n  tb:\n    depend:\n"
            b"targets:\n  bad_sim:\n    flow: sim\n    flow_options: {tool: verilator}\n"
            b"    filesets: [tb]\n"
        )
        assert _run(project, "bad_sim", "--json") == 0
        payload = json.loads(capsys.readouterr().out)
        assert "FuseSoC rejects this .core" in payload["resolved_error"]
        assert "resolution_command" not in payload

    def test_json_listing_parses(self, project: Path, capsys):
        assert _run(project, "--json") == 0
        payload = json.loads(capsys.readouterr().out)
        names = [t["name"] for c in payload["cores"] for t in c["targets"]]
        assert sorted(names) == ["sim", "synth"]
        rows = {t["name"]: t for c in payload["cores"] for t in c["targets"]}
        assert rows["synth"]["synth_mode"] == "physical"  # defaulted: no synth_mode in the core
        assert rows["synth"]["frontend"] == "sv2v"
        assert rows["synth"]["eda_tools"] == ["sv2v", "yosys", "openroad"]
        assert rows["sim"]["synth_mode"] is None
        assert rows["sim"]["frontend"] is None
        assert rows["sim"]["eda_tools"] is None

    def test_json_listing_reads_inherited_flow_options(self, project: Path, capsys):
        (project / "inherit.core").write_text(INHERITED_CORE_TEXT, encoding="utf-8")  # #5077
        assert _run(project, "--json") == 0
        payload = json.loads(capsys.readouterr().out)
        rows = {t["name"]: t for c in payload["cores"] for t in c["targets"]}
        assert rows["synth_child"]["synth_mode"] == "logical"
        assert rows["synth_child"]["frontend"] == "slang"
        assert rows["synth_child"]["doctor_flows"] == ["synth"]
        assert rows["sim_child"]["cocotb_module"] == "test_top"

    def test_listing_names_each_synth_targets_eda_tools(self, project: Path, capsys):
        (project / "modes.core").write_text(_SYNTH_CORE, encoding="utf-8")
        assert _run(project) == 0
        out = capsys.readouterr().out
        cells = {
            _cells(line)[0]: _cells(line)[2] for line in out.splitlines() if line.startswith("  ")
        }
        assert cells["synth_physical"] == "yosys+openroad"
        assert cells["synth_logical"] == "yosys"
        assert cells["synth_bad"] == "yosys"
        assert cells["synth"] == "sv2v+yosys+openroad"
        assert cells["sim_sv2v"] == "sv2v+icarus"
        assert cells["sim"] == "verilator"
        assert (
            "WARNING: Target 'synth_bad' flow_options.synth_mode must be one of "
            "physical, logical; got 'fast'"
        ) in out

        assert _run(project, "--json") == 0
        payload = json.loads(capsys.readouterr().out)
        rows = {t["name"]: t for c in payload["cores"] for t in c["targets"]}
        assert [rows["synth_logical"][k] for k in ("synth_mode", "frontend", "eda_tools")] == [
            "logical",
            "slang",
            ["yosys"],
        ]
        assert [rows["synth_physical"][k] for k in ("synth_mode", "frontend", "eda_tools")] == [
            "physical",
            "slang",
            ["yosys", "openroad"],
        ]
        assert [rows["synth_bad"][k] for k in ("synth_mode", "frontend", "eda_tools")] == [
            None,
            None,
            None,
        ]
        assert rows["sim_sv2v"]["synth_mode"] is None
        assert rows["sim_sv2v"]["eda_tools"] == ["sv2v", "icarus"]

    # --for is a declared option string, not an argparse prefix abbreviation;
    # --for-flow remains an accepted long-form alias.
    @pytest.mark.parametrize("flag", ["--for", "--for-flow"])
    def test_for_filter(self, project: Path, capsys, flag: str):
        assert _run(project, flag, "synth", "--json") == 0
        payload = json.loads(capsys.readouterr().out)
        names = [t["name"] for c in payload["cores"] for t in c["targets"]]
        assert names == ["synth"]

    def test_for_is_declared_not_abbreviated(self, project: Path, capsys):
        with pytest.raises(SystemExit):
            _run(project, "--help")
        # argparse before 3.13 repeats the metavar after each spelling.
        assert re.search(r"--for( FLOW)?, --for-flow FLOW", capsys.readouterr().out)

    def test_for_rejects_specialist(self, project: Path, capsys):
        assert _run(project, "--for", "reviewer") == 2
        err = capsys.readouterr().err
        assert "not a target-aware Booley Flow" in err
        assert "sim" in err  # names the valid choices

    def test_glob_positional_filters(self, project: Path, capsys):
        assert _run(project, "s?m", "--json") == 0
        payload = json.loads(capsys.readouterr().out)
        names = [t["name"] for c in payload["cores"] for t in c["targets"]]
        assert names == ["sim"]

    def test_glob_matching_nothing_is_not_an_error(self, project: Path, capsys):
        assert _run(project, "zzz*") == 0
        assert "(no Targets match)" in capsys.readouterr().out


class TestTargetsDetail:
    def test_host_detail_shows_effective_synth_mode(self, project: Path, capsys):
        (project / "modes.core").write_text(_SYNTH_CORE, encoding="utf-8")
        assert _run(project, "synth") == 0
        out = capsys.readouterr().out
        assert "EDA tool      sv2v+yosys+openroad" in out
        assert "synth mode    physical" in out
        assert "frontend      sv2v" in out

        assert _run(project, "synth", "--json") == 0
        assert json.loads(capsys.readouterr().out)["synth_mode"] == "physical"
        assert _run(project, "synth_logical", "--json") == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["synth_mode"] == "logical"
        assert payload["frontend"] == "slang"

    @pytest.mark.parametrize("name", ["ghost", "lint_selftest_bad"])
    def test_unknown_and_doctor_selftest_targets_are_exit_2(self, project: Path, capsys, name):
        assert _run(project, name) == 2
        err = capsys.readouterr().err
        assert f"Unknown target '{name}'; selectable Targets: sim, synth\n" in err

    def test_detail_refuses_for_filter(self, project: Path, capsys):
        assert _run(project, "sim", "--for", "sim") == 2
        assert "--for" in capsys.readouterr().err

    @pytest.fixture
    def fusesoc_fails(self, monkeypatch):
        def failing_resolve(*args, **kwargs):
            raise TargetResolutionError("no fusesoc")

        place(monkeypatch, RuntimeLocation.ISSUED_SANDBOX)
        # `booley targets <name>` takes no injected runner, so FuseSoC fails here.
        monkeypatch.setattr(target_setup, "resolve_target_handle", failing_resolve)

    def test_detail_renders_cheap_half_when_fusesoc_missing(
        self, project: Path, capsys, fusesoc_fails
    ):
        assert _run(project, "sim") == 0
        out = capsys.readouterr().out
        assert "Target sim" in out
        assert "Doctor        ✓ sim" in out
        assert "Resolved view unavailable: no fusesoc" in out
        assert "booley session enter" not in out

        assert _run(project, "sim", "--json") == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["name"] == "sim"
        assert payload["resolved_error"] == "no fusesoc"
        assert "resolution_command" not in payload

    def test_detail_uses_listing_palette_and_flow_meaning(
        self, project: Path, capsys, monkeypatch, fusesoc_fails
    ):
        monkeypatch.setattr(colors, "COLORS_ENABLED", True)
        assert _run(project, "synth") == 0
        synth = capsys.readouterr().out
        assert synth.startswith(colors.bold_accent("Target synth"))
        assert colors.dim("flow".ljust(13)) + " synth" in synth  # drivable Flow, not "generic"
        assert colors.dim(".core flow".ljust(13)) + " generic" in synth
        assert "drivable by" not in synth
        assert colors.dim("Doctor".ljust(13)) + " (not selected)" in synth

        assert _run(project, "sim") == 0
        assert colors.green("✓ sim") in capsys.readouterr().out

    def test_detail_resolved_section_is_styled(self, project: Path, capsys, monkeypatch):
        resolved_files = (
            *(
                target_setup.ResolvedFile(
                    name=f"rtl/src_{i:02d}.sv", file_type="systemVerilogSource"
                )
                for i in range(12)
            ),
            target_setup.ResolvedFile(
                name="rtl/inc/defs.svh", file_type="systemVerilogSource", is_include=True
            ),
            target_setup.ResolvedFile(
                name="tb/tb_alpha.sv", file_type="systemVerilogSource", tags=("tb",)
            ),
            target_setup.ResolvedFile(name="test_alpha.py", file_type="user"),
        )
        resolved = target_setup.ResolvedTarget(
            name="sim",
            vlnv="acme:ip:alpha:1.0",
            toplevel="tb_alpha",
            eda_tool=None,
            configured_eda_tool="verilator",
            files=resolved_files,
            parameters={"WIDTH": {"datatype": "int", "default": 8}, "RAW": 3},
            build_root=project / "build",
            edam_path=project / "build/demo.eda.yml",
        )
        monkeypatch.setattr(colors, "COLORS_ENABLED", True)
        place(monkeypatch, RuntimeLocation.ISSUED_SANDBOX)
        monkeypatch.setattr(target_setup, "resolve_target_handle", lambda *_a, **_k: resolved)

        assert _run(project, "sim") == 0
        out = capsys.readouterr().out
        assert colors.accent("Resolved via `fusesoc run --setup`:") in out
        plain = colors.strip_ansi(out)
        assert plain.count("WIDTH (int) = 8, RAW = 3") == 1
        assert "rtl/src_00.sv" in plain and "rtl/src_09.sv" in plain
        assert "rtl/src_10.sv" not in plain and "2 more; pass --files to show all" in plain
        assert "rtl/inc" in plain and "tb/tb_alpha.sv" in plain and "test_alpha.py" in plain

        assert _run(project, "sim", "--files") == 0
        full = colors.strip_ansi(capsys.readouterr().out)
        assert "rtl/src_10.sv" in full and "rtl/src_11.sv" in full
        assert "pass --files" not in full

        for extra in ((), ("--files",)):
            assert _run(project, "sim", *extra, "--json") == 0
            data = json.loads(capsys.readouterr().out)["resolved"]
            assert data["rtl_hdl_sources"] == 12
            assert data["rtl_include_dirs"] == 1
            assert data["tb_files"] == 1
            assert data["rtl_hdl_source_paths"] == [f"rtl/src_{i:02d}.sv" for i in range(12)]
            assert data["rtl_include_dir_paths"] == ["rtl/inc"]
            assert data["tb_file_paths"] == ["tb/tb_alpha.sv"]
            assert data["user_files"] == ["test_alpha.py"]

    def test_files_flag_validation_and_host_command(self, project: Path, capsys, monkeypatch):
        assert _run(project, "--files") == 2
        assert "--files" in capsys.readouterr().err
        assert _run(project, "s*m", "--files") == 2
        assert "--files" in capsys.readouterr().err

        place(monkeypatch, RuntimeLocation.HOST)
        assert _run(project, "sim", "--files", "--json") == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["resolution_command"] == (
            "booley session enter -- booley targets sim --files --json"
        )
        assert _run(project, "sim", "--files") == 0
        assert "booley session enter -- booley targets sim --files" in capsys.readouterr().out

    def test_host_detail_json_points_to_runtime_without_resolving(
        self, project: Path, capsys, monkeypatch
    ):
        def unexpected_resolve(*args, **kwargs):
            raise AssertionError("host detail must not invoke fusesoc")

        place(monkeypatch, RuntimeLocation.HOST)
        monkeypatch.setattr(target_setup, "resolve_target_handle", unexpected_resolve)

        assert _run(project, "sim", "--json") == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["name"] == "sim"
        assert payload["resolved_error"] == ("detailed Target resolution requires the Sandbox")
        assert payload["resolution_command"] == (
            "booley session enter -- booley targets sim --json"
        )

    def test_host_detail_text_points_to_runtime(self, project: Path, capsys, monkeypatch):
        place(monkeypatch, RuntimeLocation.HOST)

        assert _run(project, "sim") == 0
        out = capsys.readouterr().out
        assert "Resolved view unavailable" in out
        assert "booley session enter -- booley targets sim" in out
        assert "booley session up" in out and "Booley UI thread's terminal" in out


@pytest.mark.parametrize("json_output", [False, True])
def test_lint_listing_excludes_unsupported_authored_eda_tools(
    project: Path, capsys, json_output: bool
):
    (project / "lint.core").write_text(
        "CAPI=2:\nname: acme:ip:lint:1.0\ntargets:\n"
        "  lint_canonical:\n    flow: lint\n    flow_options: {tool: verible}\n"
        "  lint_alias:\n    flow: lint\n    flow_options: {tool: veriblelint}\n"
        "  lint_unsupported:\n    flow: lint\n    flow_options: {tool: slang}\n"
        "  lint_missing:\n    flow: lint\n"
        "  lint_legacy_alias:\n    default_tool: veriblelint\n",
        encoding="utf-8",
    )
    flags = ["--json"] if json_output else []
    assert _run(project, "--for", "lint", *flags) == 0
    output = capsys.readouterr().out
    assert "lint_canonical" in output and "lint_alias" in output
    assert "lint_unsupported" not in output and "lint_missing" not in output
    assert "lint_legacy_alias" not in output
    assert _run(project, "--json") == 0
    payload = json.loads(capsys.readouterr().out)
    targets = {t["name"]: t for c in payload["cores"] for t in c["targets"]}
    for name in ("lint_unsupported", "lint_missing", "lint_legacy_alias"):
        assert "lint" not in targets[name]["drivable_by"]


@pytest.mark.parametrize(
    "name,declaration,expected,absent",
    [
        ("lint_bad", "flow: lint\n    flow_options: {tool: slang}", _SUPPORTED, None),
        ("lint_bad", "default_tool: veriblelint", _SUPPORTED, None),
        ("fpga_top", "flow: lint\n    flow_options: {tool: verilator}", _LISTING, "Declare"),
        ("fpga_missing", "flow: lint\n    default_tool: verible", _LISTING, "Declare"),
        ("sim_control", "flow: sim\n    flow_options: {tool: verilator}", _LISTING, "Declare"),
        ("lint_missing", "flow: lint", "Explicit lint requires flow_options.tool.", _NO_DEFAULT),
    ],
)
def test_lint_selection_guidance(project, name, declaration, expected, absent):
    from booley.targets.catalog import TargetCatalog
    from booley.targets.domain import IncompatibleTargetError

    (project / "other.core").write_text(
        f"CAPI=2:\nname: acme:ip:other:1.0\ntargets:\n  {name}:\n    {declaration}\n",
        encoding="utf-8",
    )
    with pytest.raises(IncompatibleTargetError) as exc:
        TargetCatalog.build(project).select(name, for_flow="lint")
    assert re.search(expected, str(exc.value))
    assert absent is None or absent not in str(exc.value)


@pytest.mark.parametrize("eda_tool", ["verilator", "verible", "veriblelint"])
def test_mixed_lint_public_listing_and_selection(project, capsys, eda_tool):
    from booley.targets.catalog import TargetCatalog
    from booley.targets.domain import IncompatibleTargetError

    (project / "mixed.core").write_text(
        "CAPI=2:\nname: acme:ip:mixed:1.0\ntargets:\n  lint_mixed:\n"
        f"    flow: lint\n    default_tool: {eda_tool}\n",
        encoding="utf-8",
    )
    for flags in ([], ["--json"]):
        assert _run(project, "--for", "lint", *flags) == 0
        assert "lint_mixed" not in capsys.readouterr().out
    assert _run(project, "--json") == 0
    payload = json.loads(capsys.readouterr().out)
    entry = next(t for c in payload["cores"] for t in c["targets"] if t["name"] == "lint_mixed")
    assert entry["eda_tool"] == eda_tool
    assert "lint" not in entry["drivable_by"]
    assert "lint_flow_eda_tool_missing" not in entry
    with pytest.raises(IncompatibleTargetError) as exc:
        TargetCatalog.build(project).select("lint_mixed", for_flow="lint")
    assert "booley targets --for lint" in str(exc.value)
    assert _NO_DEFAULT in str(exc.value)
