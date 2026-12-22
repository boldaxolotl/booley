"""The FPGA Flow's structural trace: the project patch and the recorded netlist query.

The code under test is imported in each test body, so on a base without it each
test fails in its body rather than at collection.
"""

from __future__ import annotations

from pathlib import Path

import pytest

# Recorded with Vivado 2025.2 from design.sv; its README names each case.
_FIXTURES = Path(__file__).resolve().parents[4] / "fixtures" / "vivado_structural"
_RECORDED = _FIXTURES / "booley_structural_findings.txt"
# The Synth Waivers the recording kept; "absent" names no module of design.sv.
_RECORDING_WAIVERS = ("absent", "al", "al_attr", "icg", "inc_a", "prim_lat", "ring_ro", "ro_wrap")


@pytest.mark.parametrize(
    ("kind", "module", "instance", "instances", "count"),
    [
        pytest.param("comb_loop", "ro_wrap", "u_ro0", (), 1, id="ro-plain"),
        pytest.param("comb_loop", "ro_wrap", "u_ro1", (), 1, id="ro-parameterized"),
        pytest.param("comb_loop", "ro_wrap", "u_mid/u_ro", (), 1, id="ro-nested"),
        pytest.param("comb_loop", "ro_wrap", "u_ro2", (), 1, id="ro-in-outer-loop"),
        pytest.param("comb_loop", "top", "", (), 1, id="top-loop"),
        # The loop runs through u_ro2 and the top module, so it belongs to the top module.
        pytest.param(
            "comb_loop",
            "top",
            "",
            (("", "top"), ("u_ro2", "ro_wrap")),
            1,
            id="cross-instance-loop",
        ),
        pytest.param(
            "comb_loop",
            "ring_ro",
            "u_ring",
            (
                ("u_ring/g[0].u_inv", "ro_inv"),
                ("u_ring/u_inv0", "ro_inv"),
                ("u_ring/u_nand", "ro_nand"),
            ),
            1,
            id="ring-of-instances",
        ),
        pytest.param(
            "comb_loop",
            "top",
            "",
            (("u_t0", "ro_inv"), ("u_t1", "ro_inv")),
            1,
            id="siblings-under-top",
        ),
        pytest.param("comb_loop", "al", "u_al", (), 1, id="xdc-allowed-loop"),
        pytest.param("comb_loop", "al_attr", "u_aa", (), 1, id="attribute-allowed-loop"),
        pytest.param("latch", "icg", "u_icg", (), 1, id="icg-latch"),
        pytest.param("latch", "prim_lat", "u_pl", (), 1, id="primitive-latch"),
        pytest.param("latch", "inc_a", "u_ia", (), 1, id="include-a"),
        pytest.param("latch", "inc_b", "u_ib", (), 1, id="include-b"),
        # Two nets, each with two drivers: one finding per net, not per driver.
        pytest.param("multi_driven", "top", "", (), 2, id="multi-driven"),
    ],
)
def test_recorded_trace_maps_each_case(
    kind: str,
    module: str | None,
    instance: str | None,
    instances: tuple[tuple[str, str], ...],
    count: int,
) -> None:
    from booley.flows.fpga.backends.vivado.structural import parse_structural_findings
    from booley.flows.synth_waivers import StructuralFinding, StructuralFindingKind

    recorded = parse_structural_findings(_RECORDED.read_bytes().decode())

    finding = StructuralFinding(StructuralFindingKind(kind), module, instance, instances=instances)
    assert recorded.count(finding) == count


@pytest.mark.parametrize("name", ["booley_structural_trace.tcl", "booley_synth_waivers.xdc"])
def test_recording_used_the_current_hook_and_constraint(tmp_path: Path, name: str) -> None:
    """A changed hook or constraint fails here until the fixture is re-recorded."""
    from booley.flows.fpga.backends.vivado.structural import enable_structural_trace

    (tmp_path / "rec.tcl").write_bytes(b"")

    enable_structural_trace(tmp_path, "rec", _RECORDING_WAIVERS)

    assert (tmp_path / name).read_bytes() == (_FIXTURES / name).read_bytes()


def test_violation_without_a_named_owner_carries_no_module() -> None:
    from booley.flows.fpga.backends.vivado.structural import parse_structural_findings
    from booley.flows.synth_waivers import StructuralFinding, StructuralFindingKind

    text = (
        "\n"
        "BOOLEY_STRUCTURAL\tloop\t1\t\t\t\n"
        "BOOLEY_STRUCTURAL\tmulti_driven\t2\tu_x/d\tu_x\t\n"
        "BOOLEY_STRUCTURAL\tlatch\tu_y/q_reg\tu_y\t\n"
        "BOOLEY_STRUCTURAL\tloop\t3\tu_a/c\tu_a\tra\n"
        "BOOLEY_STRUCTURAL\tloop\t3\tu_y/c\tu_y\t\n"
        "BOOLEY_STRUCTURAL\tscope\t\t\ttop\n"
        "BOOLEY_STRUCTURAL\tscope\tu_a\t\tra\n"
        "BOOLEY_STRUCTURAL\tscope\tu_y\t\t\n"
    )

    assert parse_structural_findings(text) == (
        StructuralFinding(StructuralFindingKind.LATCH, None, "u_y"),
        StructuralFinding(StructuralFindingKind.COMB_LOOP, None, None),
        StructuralFinding(StructuralFindingKind.MULTI_DRIVEN, None, "u_x"),
        StructuralFinding(
            StructuralFindingKind.COMB_LOOP, None, None, instances=(("u_a", "ra"), ("u_y", None))
        ),
    )


@pytest.mark.parametrize(
    "line",
    ["BOOLEY_STRUCTURAL\tlatch\tq_reg\t\ttop\textra", "BOOLEY_STRUCTURAL\tmystery\t1\tc\t\ttop"],
)
def test_unreadable_trace_line_is_refused(line: str) -> None:
    from booley.flows.fpga.backends.vivado.structural import parse_structural_findings

    with pytest.raises(ValueError, match="unreadable Synth Waiver netlist query line"):
        parse_structural_findings(line)


def test_trace_without_waivers_keeps_no_hierarchy(tmp_path: Path) -> None:
    from booley.flows.fpga.backends.vivado.structural import WAIVER_XDC, enable_structural_trace

    (tmp_path / "p.tcl").write_bytes(b"create_project p\n")
    (tmp_path / WAIVER_XDC).write_bytes(b"left by an earlier run\n")

    enable_structural_trace(tmp_path, "p", ())

    tcl = (tmp_path / "p.tcl").read_text(encoding="utf-8")
    assert not (tmp_path / WAIVER_XDC).exists()
    assert "constrs_1" not in tcl
    assert "booley_structural_trace.tcl]] [get_runs synth_1]" in tcl.splitlines()[-1]
    assert (tmp_path / "booley_structural_trace.tcl").is_file()


def test_trace_refuses_a_module_name_vivado_cannot_filter(tmp_path: Path) -> None:
    from booley.flows.fpga.backends.vivado.structural import enable_structural_trace

    (tmp_path / "p.tcl").write_bytes(b"create_project p\n")

    with pytest.raises(ValueError, match=r"'ro\} \|\| 1'"):
        enable_structural_trace(tmp_path, "p", ("ok", "ro} || 1"))

    assert (tmp_path / "p.tcl").read_bytes() == b"create_project p\n"


def test_trace_needs_the_generated_project_tcl(tmp_path: Path) -> None:
    from booley.flows.fpga.backends.vivado.structural import enable_structural_trace

    with pytest.raises(FileNotFoundError, match="generated project tcl not found"):
        enable_structural_trace(tmp_path, "p", ("ro",))
