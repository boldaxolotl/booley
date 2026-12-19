"""The Flow runtime-reality owner grades each Target's EDA binary without Doctor.

Every assertion reads the returned ``DiagnosticReport``. The probe runs in place,
in the current Sandbox: a test sets ``PATH`` to one folder holding only the fakes
it puts there.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from booley.audit.diagnostic_results import DiagnosticReport, Severity
from booley.flows import runtime_reality as owner
from booley.runtime import sandbox_apply
from booley.runtime.runtime_context import RuntimeLocation
from booley.runtime.sandbox_apply import UNKNOWN_SANDBOX_STEPS
from tests.path_tool_fake import PathToolFake
from tests.sandbox_venue_fake import place

_BAKE = "bake verilator into the Sandbox Image, then recreate the Sandbox: "
_BAKE_FIX_INSIDE = _BAKE + UNKNOWN_SANDBOX_STEPS


@pytest.fixture
def lint_core(tmp_path):
    """One lint Target, ``lint_style``, graded by the ``verilator`` binary."""
    _write_lint_core(tmp_path, {"lint_style": "verilator"})


def _write_lint_core(root: Path, targets: dict[str, str]) -> None:
    """Write one ``.core`` whose lint Targets map name -> ``flow_options`` tool."""
    body = "".join(
        f"  {name}:\n    flow: lint\n    flow_options: {{tool: {tool}}}\n"
        for name, tool in targets.items()
    )
    (root / "lint.core").write_text(
        "CAPI=2:\nname: acme:ip:lint:1.0\ntargets:\n" + body, encoding="utf-8"
    )


def _request(
    root: Path, targets: tuple[str, ...] = ("lint_style",), *, flow_name: str = "lint"
) -> owner.FlowRuntimeInspectionRequest:
    return owner.FlowRuntimeInspectionRequest(
        flow_name=flow_name, targets=targets, project_root=root
    )


def _summary(report: DiagnosticReport) -> list[tuple[Severity, str, str]]:
    return [(f.severity, f.message, f.fix) for f in report.findings]


def _path_holding(monkeypatch, root: Path, *binaries: str) -> None:
    """Make ``PATH`` one folder that holds only a fake of each of *binaries*."""
    folder = root / "path"
    folder.mkdir()
    monkeypatch.setenv("PATH", str(folder))
    for binary in binaries:
        PathToolFake.install(folder, binary, monkeypatch)


def _missing(report: DiagnosticReport) -> list[str]:
    """The binaries *report* FAILs as missing, in probe order."""
    assert {f.severity for f in report.findings} <= {Severity.FAIL}
    return [f.message.split("'")[1] for f in report.findings]


def test_present_binary_passes(tmp_path, lint_core, monkeypatch):
    """A binary found on the Sandbox PATH is one PASS."""
    _path_holding(monkeypatch, tmp_path, "verilator")

    report = owner.inspect_flow_runtime_reality(_request(tmp_path))

    assert _summary(report) == [(Severity.PASS, "lint: 'verilator' on the Sandbox PATH", "")]


def test_missing_binary_fails(tmp_path, lint_core, monkeypatch):
    """An absent binary FAILs with the in-Sandbox wording and the bake fix."""
    place(monkeypatch, RuntimeLocation.ISSUED_SANDBOX)
    _path_holding(monkeypatch, tmp_path)

    report = owner.inspect_flow_runtime_reality(_request(tmp_path))

    assert _summary(report) == [
        (Severity.FAIL, "lint: 'verilator' is not on this container's PATH", _BAKE_FIX_INSIDE)
    ]

    place(monkeypatch, RuntimeLocation.HAND_WRITTEN_SANDBOX)
    (finding,) = owner.inspect_flow_runtime_reality(_request(tmp_path)).findings
    assert finding.fix == _BAKE + sandbox_apply.HAND_WRITTEN_SANDBOX_STEPS


def test_binary_selection_follows_target_eda_tool(tmp_path, monkeypatch):
    """Each Target's tool maps to one executable; duplicates and bad Targets drop out."""
    _write_lint_core(
        tmp_path,
        {
            "lint_a": "verilator",
            "lint_b": "verible",
            "lint_c": "veriblelint",
            "lint_d": "verilator",
        },
    )
    (tmp_path / "sim.core").write_text(
        "CAPI=2:\nname: acme:ip:sim:1.0\ntargets:\n"
        "  sim_icarus:\n    flow: sim\n    flow_options: {tool: icarus}\n"
        "  sim_yosys:\n    flow: sim\n    flow_options: {tool: yosys}\n",
        encoding="utf-8",
    )
    _path_holding(monkeypatch, tmp_path)
    request = _request(
        tmp_path,
        ("lint_a", "lint_b", "lint_c", "lint_d", "missing_target", "sim_icarus", "sim_yosys"),
    )

    report = owner.inspect_flow_runtime_reality(request)

    assert _missing(report) == ["verilator", "verible-verilog-lint", "iverilog", "yosys"]


def test_unbuildable_catalog_probes_nothing(tmp_path, monkeypatch):
    """A Project whose ``.core`` files cannot be read yields an empty report."""
    (tmp_path / "broken.core").write_text("CAPI=2:\nname: [unterminated\n", encoding="utf-8")
    _path_holding(monkeypatch, tmp_path)

    report = owner.inspect_flow_runtime_reality(_request(tmp_path))

    assert report.findings == ()
