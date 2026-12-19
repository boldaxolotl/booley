"""The ``.core`` tree audit owner returns complete reports; its rules need no Doctor.

Every assertion reads the returned ``DiagnosticReport``: severity, message, fix,
check ID, subject and the uncounted details.
"""

from __future__ import annotations

from pathlib import Path

from booley.audit import core_tree_inspection, target_matrix
from booley.audit.diagnostic_results import DiagnosticReport, Severity

_BAD_DEPEND_CORE = """\
CAPI=2:
name: ::demo:0
filesets:
  tb:
    files: [tb/tb.sv: {file_type: systemVerilogSource}]
    depend: not_a_list
targets:
  sim:
    flow: sim
    flow_options: {booley: {doctor: [sim]}}
    filesets: [tb]
"""

_BAD_FILE_KEY_CORE = """\
CAPI=2:
name: ::demo:0
filesets:
  rtl:
    files: [rtl/dut.sv: {file_type: systemVerilogSource, vendored: true}]
targets:
  sim:
    flow: sim
    flow_options: {booley: {doctor: [sim]}}
    filesets: [rtl]
"""

_GOOD_CORE = """\
CAPI=2:
name: ::demo:0
filesets:
  rtl: {files: [rtl/dut.sv: {file_type: systemVerilogSource}]}
targets:
  lint: {flow: lint, flow_options: {tool: verilator}, filesets: [rtl], toplevel: dut}
"""

_UNKNOWN_PROPERTY_CORE = """\
CAPI=2:
name: ::demo:0
filesets:
  rtl: {files: [rtl/dut.sv: {file_type: systemVerilogSource}]}
targets:
  lint:
    filesetz: [rtl]
    flow: lint
    flow_options: {tool: verilator, booley: {doctor: [lint]}}
    filesets: [rtl]
    toplevel: dut
"""

_SOLE_MISPLACED_CORE = """\
CAPI=2:
name: ::solo:0
filesets:
  rtl: {files: [rtl/dut.sv: {file_type: systemVerilogSource}]}
targets:
  fpga_core:
    flow: generic
    flow_options: {tool: vivado, part: xc7a35tcsg324-1}
    booley: {doctor: [fpga]}
    filesets: [rtl]
    toplevel: dut
"""

_PROVIDER_CORE = """\
CAPI=2:
name: ::demo:0
provider: {name: github, user: acme, repo: demo}
targets:
  sim:
    flow: sim
    flow_options: {tool: verilator, booley: {doctor: [sim]}}
"""

_SIM_CORE_WITH_GENERATOR = """\
CAPI=2:
name: ::demo:0
filesets:
  rtl: {files: [rtl/dut.sv]}
  tb: {files: [tb/tb_dut.sv], tags: [tb]}
targets:
  sim:
    flow: sim
    flow_options: {tool: verilator, booley: {doctor: [sim]}}
    filesets: [rtl, tb]
    toplevel: tb_dut
generators:
  check_reqs:
    command: rtl/check_tool_requirements.py
"""

_EXPRESSION_PARAMETER_CORE = """\
CAPI=2:
name: ::demo:0
filesets:
  rtl: {files: [rtl/dut.sv]}
  tb: {files: [tb/tb_dut.sv], tags: [tb]}
targets:
  sim:
    flow: sim
    flow_options: {tool: verilator}
    filesets: [rtl, tb]
    toplevel: tb_dut
parameters:
  width:
    datatype: expression
    paramtype: vlogparam
"""

_FPGA_HOOK_CORE = """\
CAPI=2:
name: ::demo:0
targets:
  impl:
    flow_options: {tool: vivado}
    hooks:
      post_build: [run_bitstream]
"""

_NO_HAZARDS = ".core tree has no provider or recursive-symlink setup hazards"


def _write_core(root: Path, text: str, name: str = "design.core") -> Path:
    core = root / name
    core.write_text(text, encoding="utf-8", newline="\n")
    return core


def _tree_report(root: Path) -> DiagnosticReport:
    """Setup hazards then schema, with the seed Targets Doctor would hand over."""
    seeds = target_matrix.build_doctor_target_matrix(root).seed_targets
    return core_tree_inspection.inspect_core_tree(
        core_tree_inspection.CoreTreeInspectionRequest(root, seeds)
    )


def _security_report(root: Path) -> DiagnosticReport:
    return core_tree_inspection.inspect_core_security(
        core_tree_inspection.CoreSecurityInspectionRequest(root)
    )


def _rows(report: DiagnosticReport, severity: Severity) -> list[str]:
    return [finding.message for finding in report.findings if finding.severity is severity]


def test_schema_violation_in_driven_core_is_one_fail(tmp_path):
    """A violation in a core the project drives is exactly one FAIL.

    The Booley subset and FuseSoC's own verdict describe the same CAPI2 entry,
    so the FuseSoC row must not duplicate the subset row.
    """
    for name, core_text, expected in (
        ("scalar-depend", _BAD_DEPEND_CORE, "depend must be array"),
        ("per-file-key", _BAD_FILE_KEY_CORE, "vendored"),
    ):
        root = tmp_path / name
        root.mkdir()
        _write_core(root, core_text)
        failures = [f for f in _tree_report(root).findings if f.severity is Severity.FAIL]
        assert len(failures) == 1, name
        assert expected in failures[0].message
        assert failures[0].message.startswith(".core schema design.core:")
        assert "fix the .core" in failures[0].fix


def test_vendored_core_schema_violation_is_a_note(tmp_path):
    """A core no Doctor Target selects is a NOTE: FuseSoC skips it at resolve, the
    configured flows are unaffected, and 'fix the .core' is unfollowable for a
    pristine upstream checkout (the YosysHQ picorv32.core ships a bare ``depend:``)."""
    _write_core(
        tmp_path, _BAD_DEPEND_CORE.replace("    flow_options: {booley: {doctor: [sim]}}\n", "")
    )
    report = _tree_report(tmp_path)
    assert not report.active_findings
    assert any(
        "depend must be array" in message and "vendored" in message
        for message in _rows(report, Severity.NOTE)
    )


def test_clean_core_passes_both_rows(tmp_path):
    _write_core(tmp_path, _GOOD_CORE)
    report = _tree_report(tmp_path)
    assert _rows(report, Severity.PASS) == [_NO_HAZARDS, ".core CAPI2 schema valid"]
    assert not report.active_findings
    assert report.details == ()


def test_unknown_target_property_is_one_fail_naming_the_key(tmp_path):
    _write_core(tmp_path, _UNKNOWN_PROPERTY_CORE)
    (failure,) = [f for f in _tree_report(tmp_path).findings if f.severity is Severity.FAIL]
    assert "design.core" in failure.message
    assert "targets.lint" in failure.message
    assert "filesetz" in failure.message
    assert "flow_options" not in failure.fix


def test_misplaced_booley_in_sole_target_core_is_an_owned_fail_with_hint(tmp_path):
    """The misplaced marker is the core's only Doctor intent, yet the core is driven.

    No Doctor-selected Target remains for Booley's reader, so ownership comes from
    the misplaced marker; otherwise the row is a hint-less vendored-core NOTE.
    """
    _write_core(tmp_path, _SOLE_MISPLACED_CORE)
    report = _tree_report(tmp_path)
    assert _rows(report, Severity.NOTE) == []
    (failure,) = [f for f in report.findings if f.severity is Severity.FAIL]
    assert "fpga_core" in failure.message
    assert "targets.fpga_core.flow_options" in failure.fix


def test_booley_only_schema_row_does_not_hide_fusesoc_reason(tmp_path):
    """An unsupported Booley key does not say why FuseSoC ignores the file."""
    _write_core(
        tmp_path, _UNKNOWN_PROPERTY_CORE.replace("{doctor: [lint]}", "{doctor: [lint], bogus: 1}")
    )
    failures = _rows(_tree_report(tmp_path), Severity.FAIL)
    assert any("not a supported Booley Target key" in message for message in failures)
    assert any("filesetz" in message for message in failures)


def test_selected_provider_block_fails(tmp_path):
    core = _write_core(tmp_path, _PROVIDER_CORE)
    (failure,) = [
        f for f in _tree_report(tmp_path).findings if f.message.startswith("in-tree .core")
    ]
    assert failure.severity is Severity.FAIL
    assert core.name in failure.message
    assert "remote fetch" in failure.message
    assert failure.fix == "remove provider: from the in-tree core"


def test_unselected_provider_block_is_a_note(tmp_path):
    _write_core(
        tmp_path,
        _PROVIDER_CORE.replace("flow_options: {tool: verilator, booley: {doctor: [sim]}}", ""),
    )
    report = _tree_report(tmp_path)
    assert not [m for m in _rows(report, Severity.FAIL) if "remote fetch" in m]
    assert any("no Doctor Target selects it" in m for m in _rows(report, Severity.NOTE))


def test_provider_block_in_dependency_closure_fails(tmp_path):
    _write_core(
        tmp_path,
        """\
CAPI=2:
name: acme:demo:top:0
filesets:
  rtl:
    depend: [acme:demo:dep]
targets:
  sim:
    flow: sim
    flow_options: {tool: verilator, booley: {doctor: [sim]}}
    filesets: [rtl]
""",
        name="top.core",
    )
    dep = _write_core(
        tmp_path,
        """\
CAPI=2:
name: acme:demo:dep:0
provider: {name: github, user: acme, repo: dep}
targets:
  default: {}
""",
        name="dep.core",
    )
    (failure,) = [
        f for f in _tree_report(tmp_path).findings if f.message.startswith("in-tree .core")
    ]
    assert dep.name in failure.message


def test_generator_script_passes_without_scope_advisory(tmp_path):
    """Generator scripts do not emit ``core.security-scope-advisory`` warnings."""
    _write_core(tmp_path, _SIM_CORE_WITH_GENERATOR)
    (tmp_path / "rtl").mkdir()
    (tmp_path / "rtl" / "check_tool_requirements.py").write_text(
        "#!/usr/bin/env python3\n", encoding="utf-8", newline="\n"
    )
    report = _security_report(tmp_path)
    assert not report.active_findings
    assert not [f for f in report.findings if f.check_id == "core.security-scope-advisory"]
    assert _rows(report, Severity.PASS) == [
        ".core security validation passed (no fpga hooks / expr-params)"
    ]


def test_security_audit_scope_and_no_seeds_fallback(tmp_path):
    """``audit_scope`` excludes unreachable cores while no-seeds audits every core."""
    _write_core(
        tmp_path,
        """\
CAPI=2:
name: ::library_only:0
parameters:
  width:
    datatype: expression
    paramtype: vlogparam
targets:
  default: {}
""",
        name="library_only.core",
    )
    # No selectable Targets -> core_closure(()) is None -> fallback audits every core.
    (failure,) = _security_report(tmp_path).active_findings
    assert failure.severity is Severity.FAIL
    assert failure.message.startswith(".core security [expr_param] library_only.core:")

    # Once a clean selectable Target exists, audit_scope restricts validation to its closure.
    _write_core(
        tmp_path,
        """\
CAPI=2:
name: ::top:0
filesets:
  rtl: {files: [rtl/dut.sv]}
targets:
  sim:
    flow: sim
    flow_options: {tool: verilator}
    filesets: [rtl]
    toplevel: dut
""",
        name="top.core",
    )
    scoped_report = _security_report(tmp_path)
    assert not scoped_report.active_findings
    assert _rows(scoped_report, Severity.PASS) == [
        ".core security validation passed (no fpga hooks / expr-params)"
    ]


def test_expression_parameter_fails_security(tmp_path):
    """Expression-typed parameters fail structural .core security validation."""
    _write_core(tmp_path, _EXPRESSION_PARAMETER_CORE)
    (failure,) = _security_report(tmp_path).active_findings
    assert failure.severity is Severity.FAIL
    assert failure.message.startswith(".core security [expr_param] design.core:")
    assert failure.fix == (
        "give parameter 'width' a literal datatype (bool, file, int, real or str) "
        "and the literal value as its default"
    )
    assert failure.check_id is None


def test_fpga_hook_fails_security(tmp_path):
    _write_core(tmp_path, _FPGA_HOOK_CORE)
    (failure,) = _security_report(tmp_path).active_findings
    assert failure.severity is Severity.FAIL
    assert "[fpga_hook]" in failure.message
    assert failure.fix == (
        "delete `hooks:` from Target 'impl'; run that step from a `generators:` "
        "entry or outside the .core"
    )


def test_security_pass_needs_at_least_one_target(tmp_path):
    assert _security_report(tmp_path).findings == ()


def test_owned_core_files_are_the_selected_ones(tmp_path):
    selected = _write_core(tmp_path, _PROVIDER_CORE, name="selected.core")
    _write_core(tmp_path, _GOOD_CORE.replace("::demo:0", "::vendored:0"), name="vendored.core")

    seeds = target_matrix.build_doctor_target_matrix(tmp_path).seed_targets

    assert core_tree_inspection.owned_core_files(tmp_path, seeds) == {selected}
    assert core_tree_inspection.owned_core_files(tmp_path, ("no_such_target",)) == set()


def test_rejected_target_core_names_the_core_fusesoc_ignores(tmp_path):
    _write_core(tmp_path, _GOOD_CORE, name="good.core")
    assert core_tree_inspection.fusesoc_rejected_cores(tmp_path) == {}
    core = _write_core(tmp_path, _BAD_DEPEND_CORE)
    rejected = core_tree_inspection.fusesoc_rejected_cores(tmp_path)

    assert list(rejected) == [core]
    assert core_tree_inspection.rejected_target_core(tmp_path, "sim", rejected) == core
    assert core_tree_inspection.rejected_target_core(tmp_path, "no_such_target", rejected) is None
    assert core_tree_inspection.rejected_target_core(tmp_path, "sim", {}) is None


def test_missing_fileset_in_target_fails_core_tree_audit(tmp_path: Path) -> None:
    broken_root = tmp_path / "broken"
    broken_root.mkdir()
    _write_core(
        broken_root,
        (
            "CAPI=2:\nname: ::qa_broken:0\nfilesets:\n  rtl: {files: [rtl/dut.sv]}\ntargets:\n"
            "  default: {filesets: [missing_default]}\n"
            "  sim_qa_broken: {flow: sim, flow_options: {tool: verilator},"
            " filesets: [rtl, missing_fileset], toplevel: dut}\n"
            "  sim_append: {flow: sim, flow_options: {tool: verilator},"
            " filesets: [rtl], filesets_append: [missing_append], toplevel: dut}\n"
            "  sim_tool_flag: {flow: sim, flow_options: {tool: verilator},"
            ' filesets: [rtl, "tool_verilator ? (missing_tool_fs)"], toplevel: dut}\n'
            "  sim_flow_flag: {flow: sim, flow_options: {tool: verilator},"
            ' filesets: [rtl, "flow_sim ? (missing_flow_fs)"], toplevel: dut}\n'
        ),
        name="qa_broken.core",
    )
    report = _tree_report(broken_root)
    failures = _rows(report, Severity.FAIL)
    assert ".core CAPI2 schema valid" not in _rows(report, Severity.PASS)
    for target, fs_name in (
        ("default", "missing_default"),
        ("sim_qa_broken", "missing_fileset"),
        ("sim_append", "missing_append"),
        ("sim_tool_flag", "missing_tool_fs"),
        ("sim_flow_flag", "missing_flow_fs"),
    ):
        assert any("qa_broken.core" in m and target in m and fs_name in m for m in failures)

    clean_root = tmp_path / "clean"
    clean_root.mkdir()
    _write_core(
        clean_root,
        (
            "CAPI=2:\nname: ::cond_clean:0\nfilesets:\n  rtl: {files: [rtl/dut.sv]}\ntargets:\n"
            "  sim_verilator: {flow: sim, flow_options: {tool: verilator},"
            ' filesets: [rtl, "!tool_verilator ? (icarus_only)"], toplevel: dut}\n'
        ),
        name="cond_clean.core",
    )
    _write_core(
        clean_root,
        (
            'CAPI=2:\nname: ::cond_dep:0\nfilesets:\n  "tool_verilator ? (rtl)":'
            " {files: [rtl/dut.sv]}\ntargets:\n  default: {filesets: [rtl]}\n"
        ),
        name="cond_dep.core",
    )
    clean_report = _tree_report(clean_root)
    assert not clean_report.active_findings
    assert ".core CAPI2 schema valid" in _rows(clean_report, Severity.PASS)


def test_owned_and_rejected_target_core_use_raw_selection_on_vlnv_collision(tmp_path):
    bad = _write_core(
        tmp_path,
        "CAPI=2:\nname: acme:ip:demo:1.0\nfilesets:\n  tb:\n    depend:\ntargets:\n"
        "  sim:\n    flow: sim\n    flow_options: {tool: verilator, booley: {doctor: [sim]}}\n"
        "    filesets: [tb]\n",
        name="01_bad.core",
    )
    _write_core(
        tmp_path,
        "CAPI=2:\nname: acme:ip:demo:2.0\ntargets:\n"
        "  sim:\n    flow: sim\n    flow_options: {tool: verilator}\n",
        name="02_good.core",
    )
    rejected = core_tree_inspection.fusesoc_rejected_cores(tmp_path)
    assert core_tree_inspection.owned_core_files(tmp_path, ("sim",)) == {bad}
    assert core_tree_inspection.rejected_target_core(tmp_path, "sim", rejected) == bad
