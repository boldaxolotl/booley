"""The Yosys Target arch owner: the rule asserted on its returned report."""

from __future__ import annotations

from pathlib import Path

from booley.audit.diagnostic_results import DiagnosticReport, Severity
from booley.targets.catalog import TargetCatalog
from booley.targets.domain import TargetHandle

_CORE = """\
CAPI=2:
name: ::arch:0
filesets:
  rtl: {files: [rtl/dut.sv]}
targets:
  synth_arch:
    flow: generic
    flow_options: {tool: yosys, arch: xilinx}
    filesets: [rtl]
    toplevel: dut
  synth_noarch:
    flow: generic
    flow_options: {tool: yosys}
    filesets: [rtl]
    toplevel: dut
  sim_other:
    flow: sim
    flow_options: {tool: verilator}
    filesets: [rtl]
    toplevel: dut
"""


def _inspect(targets: tuple[TargetHandle, ...]) -> DiagnosticReport:
    # Imported here so a missing owner fails the test body, not collection.
    from booley.flows.synth import target_arch_inspection

    return target_arch_inspection.inspect_yosys_target_arch(
        target_arch_inspection.YosysTargetArchRequest(targets)
    )


def test_yosys_target_arch(tmp_path: Path) -> None:
    (tmp_path / "arch.core").write_text(_CORE, encoding="utf-8")
    targets = tuple(TargetCatalog.build(tmp_path).list(include_rejected=True))

    report = _inspect(targets)

    assert [(f.severity, f.message, f.check_id, f.subject) for f in report.findings] == [
        (
            Severity.PASS,
            "synth Target 'synth_arch' (yosys) declares flow_options.arch",
            None,
            None,
        ),
        (
            Severity.WARN,
            "synth Target 'synth_noarch' (yosys) has no flow_options.arch — "
            "edalize's yosys backend requires it and --deep resolution will "
            "fail with \"yosys requires tool option 'arch'\"; add e.g. "
            "flow_options: {tool: yosys, arch: xilinx}",
            "core.yosys-arch-missing",
            "synth_noarch",
        ),
    ]


def test_unreadable_core_is_left_to_the_core_audit(tmp_path: Path) -> None:
    core = tmp_path / "arch.core"
    core.write_text(_CORE, encoding="utf-8")
    targets = tuple(TargetCatalog.build(tmp_path).list(include_rejected=True))
    core.write_bytes(b"\xff\xfe not utf-8")

    report = _inspect(targets)

    assert report.findings == ()
