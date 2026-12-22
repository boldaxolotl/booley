"""The Target metadata owner: rules asserted on its returned report."""

from __future__ import annotations

from pathlib import Path

import pytest

from booley.audit.diagnostic_results import DiagnosticFinding, DiagnosticReport, Severity
from booley.targets.catalog import TargetCatalog
from booley.targets.domain import TargetHandle

_FILESETS = "filesets:\n  rtl: {files: [rtl/dut.sv]}\n"


def _core(targets: str) -> str:
    return f"CAPI=2:\nname: ::meta:0\n{_FILESETS}targets:\n{targets}"


def _target(name: str, options: str, flow: str = "generic") -> str:
    return (
        f"  {name}:\n    flow: {flow}\n    flow_options: {{{options}}}\n"
        "    filesets: [rtl]\n    toplevel: dut\n"
    )


def _inspect(root: Path, targets: tuple[TargetHandle, ...] | None = None) -> DiagnosticReport:
    # Imported here so a missing owner fails the test body, not collection.
    from booley.audit import target_metadata_inspection

    if targets is None:
        first: dict[str, TargetHandle] = {}
        for handle in TargetCatalog.build(root).list(include_rejected=True):
            first.setdefault(handle.name, handle)
        targets = tuple(first.values())
    return target_metadata_inspection.inspect_target_metadata(
        target_metadata_inspection.TargetMetadataInspectionRequest(root, targets)
    )


def _rows(report: DiagnosticReport) -> list[tuple[Severity, str, str]]:
    return [(f.severity, f.message, f.fix) for f in report.findings]


def _warnings(report: DiagnosticReport) -> list[DiagnosticFinding]:
    return [f for f in report.findings if f.severity is Severity.WARN]


def test_doctor_target_compatibility_reports_each_pair(tmp_path: Path) -> None:
    (tmp_path / "meta.core").write_text(
        _core(
            _target("sim_ok", "tool: verilator, booley: {doctor: [sim]}", flow="sim")
            + _target("sim_bad", "tool: verilator, booley: {doctor: [synth]}", flow="sim")
        ),
        encoding="utf-8",
    )

    assert _rows(_inspect(tmp_path)) == [
        (
            Severity.FAIL,
            "Target 'sim_bad' selects incompatible Doctor Flow 'synth' "
            "(CAPI2 flow=sim, EDA tool=verilator)",
            "remove 'synth' from flow_options.booley.doctor or fix the "
            "Target's `flow` and `flow_options.tool` fields",
        ),
        (Severity.PASS, "Doctor Target matrix valid: 2 Target/Flow pair(s)", ""),
    ]


def test_doctor_target_matrix_without_a_marked_target_is_empty(tmp_path: Path) -> None:
    (tmp_path / "meta.core").write_text(
        _core(_target("sim_plain", "tool: verilator", flow="sim")), encoding="utf-8"
    )

    assert _rows(_inspect(tmp_path)) == [(Severity.PASS, "Doctor Target matrix is empty", "")]


@pytest.mark.parametrize(
    ("key", "value", "replacement"),
    [
        ("timing_engine", "openroad", "synth_mode = physical or logical"),
        ("yosys", "{}", "advanced_settings_yosys"),
        ("openroad", "{}", "advanced_settings_openroad"),
    ],
)
@pytest.mark.parametrize("marked", [True, False])
def test_retired_synth_recipe_option_warns(
    tmp_path: Path, key: str, value: str, replacement: str, marked: bool
) -> None:
    marker = ", booley: {doctor: [synth]}" if marked else ""
    (tmp_path / "meta.core").write_text(
        _core(_target("synth_fast", f"tool: yosys, arch: xilinx, {key}: {value}{marker}")),
        encoding="utf-8",
    )

    (warning,) = _warnings(_inspect(tmp_path))

    assert (warning.check_id, warning.subject) == (
        "core.synth-recipe-migration",
        f"synth_fast:{key}",
    )
    assert warning.message.startswith(f"Target 'synth_fast' flow_options.{key} is retired; ")
    assert replacement in warning.message


def test_retired_option_is_ignored_on_a_target_no_synth_flow_drives(tmp_path: Path) -> None:
    (tmp_path / "meta.core").write_text(
        _core(_target("sim_main", "tool: verilator, yosys: {}", flow="sim")), encoding="utf-8"
    )

    assert _warnings(_inspect(tmp_path)) == []


def test_flow_option_defines_fail_by_presence(tmp_path: Path) -> None:
    def shapes(label: str, cases: tuple[tuple[str, str], ...]) -> None:
        targets = "".join(
            _target(
                f"sim_{name}",
                f"tool: verilator, defines: {shape}, booley: {{doctor: [sim]}}",
                flow="sim",
            )
            for name, shape in cases
        )
        (tmp_path / f"defines_{label}.core").write_text(
            f"CAPI=2:\nname: ::defines_{label}:0\n{_FILESETS}targets:\n{targets}", encoding="utf-8"
        )

    shapes("values", (("map", "{A: 1}"), ("list", "[A, B=2]"), ("string", "A")))
    # A null value also fails CAPI2 validation, so FuseSoC ignores its whole core.
    shapes("null", (("null", ""),))
    (tmp_path / "unmarked.core").write_text(
        _core(_target("sim_unmarked", "tool: verilator, defines: {A: 1}", flow="sim")),
        encoding="utf-8",
    )

    failures = {
        f.message: f.fix
        for f in _inspect(tmp_path).findings
        if f.severity is Severity.FAIL and "flow_options.defines" in f.message
    }

    assert len(failures) == 4
    for name in ("map", "list", "string", "null"):
        [fix] = [fix for message, fix in failures.items() if f"#sim_{name}'" in message]
        assert fix == (
            "delete flow_options.defines and declare each define as a vlogdefine "
            "parameter on the Target"
        )
    assert not any("sim_unmarked" in message for message in failures)


def test_unreadable_core_is_left_to_the_core_audit(tmp_path: Path) -> None:
    core = tmp_path / "meta.core"
    core.write_text(
        _core(_target("synth_fast", "tool: yosys, yosys: {}, booley: {doctor: [synth]}")),
        encoding="utf-8",
    )
    handles = tuple(TargetCatalog.build(tmp_path).list(include_rejected=True))
    core.write_bytes(b"\xff\xfe not utf-8")

    report = _inspect(tmp_path, handles)

    assert _warnings(report) == []
    assert not any("flow_options.defines" in f.message for f in report.findings)
