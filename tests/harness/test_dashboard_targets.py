"""The Flows a worktree's settings leave enabled, as the Run form lists them."""

from __future__ import annotations

import pytest

from booley.harness.dashboard.targets import TargetsReader, enabled_flows, targets_problem


@pytest.mark.parametrize(
    "layout",
    [
        {".booley/config/booley.toml": '[flows.sim]\nenabled = "yes"\n'},
        {"booley.toml": '[project]\ndir = "state"\n', ".booley/config/booley.toml": ""},
    ],
    ids=["invalid-flow-config", "removed-project-dir"],
)
def test_enabled_flows_keeps_a_flow_whose_setting_cannot_be_read(tmp_path, layout):
    for name, text in layout.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_bytes(text.encode())
    assert enabled_flows(("fpga", "sim"), tmp_path) == ("fpga", "sim")


def test_targets_reader_excludes_fusesoc_rejected_core(tmp_path):
    (tmp_path / "good.core").write_bytes(
        b"CAPI=2:\nname: acme:ip:good:1.0\ntargets:\n  sim:\n"
        b"    flow: sim\n    flow_options: {tool: verilator}\n"
    )
    (tmp_path / "bad.core").write_bytes(
        b"CAPI=2:\nname: acme:ip:broken:1.0\nfilesets:\n  tb:\n    depend:\n"
        b"targets:\n  bad_sim:\n    flow: sim\n    flow_options: {tool: verilator}\n"
        b"    filesets: [tb]\n"
    )
    reader = TargetsReader()

    mixed = reader.listing(tmp_path)
    assert [row.selector for row in mixed.rows] == ["sim"]
    assert mixed.problem == ""

    (tmp_path / "good.core").unlink()
    only_bad = reader.listing(tmp_path)
    assert only_bad.rows == ()
    assert only_bad.problem == (
        "bad.core: FuseSoC rejects this .core (Targets unusable): filesets.tb.depend must be array"
    )


def test_targets_problem_reports_rejected_cores_across_flows_and_multi_core(tmp_path):
    (tmp_path / "good_lint.core").write_bytes(
        b"CAPI=2:\nname: acme:ip:lint:1.0\ntargets:\n  lint:\n"
        b"    flow: lint\n    flow_options: {tool: verilator}\n"
    )
    (tmp_path / "bad_a.core").write_bytes(
        b"CAPI=2:\nname: acme:ip:broken_a:1.0\nfilesets:\n  tb:\n    depend:\n"
        b"targets:\n  sim:\n    flow: sim\n    flow_options: {tool: verilator}\n"
        b"    filesets: [tb]\n"
    )
    (tmp_path / "bad_b.core").write_bytes(
        b"CAPI=2:\nname: acme:ip:broken_b:1.0\nfilesets:\n  tb:\n    depend:\n"
        b"targets:\n  sim_b:\n    flow: sim\n    flow_options: {tool: verilator}\n"
        b"    filesets: [tb]\n"
    )
    reader = TargetsReader()

    mixed = reader.listing(tmp_path)
    assert targets_problem(mixed, "lint") == ""
    sim_problem = targets_problem(mixed, "sim")
    assert "bad_a.core" in sim_problem and "bad_b.core" in sim_problem

    (tmp_path / "good_lint.core").unlink()
    only_bad = reader.listing(tmp_path)
    assert "bad_a.core" in only_bad.problem and "bad_b.core" in only_bad.problem
