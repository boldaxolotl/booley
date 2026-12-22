"""The typed members of a decoded Simulation Record manifest (#4207, #8102)."""

from __future__ import annotations

import ast
import json
from dataclasses import replace
from pathlib import Path

import pytest

import booley.flows.sim as sim_package
from booley.flows.sim.record import SimulationRecordIntegrityError, SimulationRecordManifest
from booley.flows.sim.record import model as record_model
from booley.flows.sim.record.codec import canonical_json_bytes
from booley.flows.sim.record.flow_planning import (
    plan_coarse_simulation_record,
    plan_ordinary_hdl_simulation_record,
)
from booley.flows.test_runs import build_test_run
from tests.flows.sim.test_simulation_record_flow_planning import _planning_fixture
from tests.flows.sim.test_simulation_record_test_runs import _cocotb_plan

_RESET = build_test_run("reset", seed=1)
_SOAK = build_test_run("count", variant="soak", seed=42, args=("+iters=9",))


def _decoded(manifest: SimulationRecordManifest) -> SimulationRecordManifest:
    return SimulationRecordManifest(json.loads(canonical_json_bytes(manifest.document)))


def _coverage_plan(tmp_path: Path, *, no_waivers: bool, trace: bool = False):
    _project, handle, inspection, preview = _planning_fixture(tmp_path)
    runs = (_RESET, _SOAK)
    preview = replace(
        preview, groups=(("reset", "count"),), run_groups=(runs,), commands=(("run",),)
    )
    return plan_coarse_simulation_record(
        handle=handle,
        inspection=inspection,
        preview=preview,
        selected_tests=("reset", "count"),
        required_suite=("reset", "count"),
        revision="abc123",
        invocation_id=1,
        execution_id="",
        trace=trace,
        kind="coverage_test_run",
        no_waivers=no_waivers,
    )


def _traced_hdl_plan(tmp_path: Path):
    _project, handle, inspection, preview = _planning_fixture(tmp_path)
    preview = replace(preview, groups=(("reset",), ("count",)), run_groups=((_RESET,), (_SOAK,)))
    return plan_ordinary_hdl_simulation_record(
        handle=handle,
        inspection=inspection,
        preview=preview,
        groups=preview.groups,
        required_suite=("reset", "count"),
        revision="abc123",
        invocation_id=1,
        execution_id="",
        trace=True,
    )


def test_manifest_reads_an_ordinary_hdl_plan_unchanged(tmp_path: Path) -> None:
    plan = _traced_hdl_plan(tmp_path)
    manifest = _decoded(plan.manifest)

    assert manifest.work_item_kind == "ordinary_hdl"
    assert manifest.is_coverage is False
    assert manifest.test_run_groups == ((_RESET,), (_SOAK,))
    assert manifest.work_item_ids == plan.work_item_ids
    assert manifest.trace is True
    assert manifest.no_waivers is False
    assert manifest.target == record_model.SimulationRecordTarget(
        "sim", "acme:lib:dut:1", "sim", "candidate", "abc123"
    )
    assert manifest.target is manifest.target
    assert manifest.target.identity == "acme:lib:dut:1#sim"
    assert manifest.eda_tool_kind == "icarus"
    assert manifest.origin_invocation_id == 1
    assert manifest.simulation_record_id == plan.manifest.document["simulation_record_id"]


def test_manifest_reads_a_cocotb_batch_plan_unchanged(tmp_path: Path) -> None:
    runs = ((_RESET,), (build_test_run("count", variant="fault", seed=7),))
    plan = _cocotb_plan(tmp_path, runs)
    manifest = _decoded(plan.manifest)

    assert manifest.work_item_kind == "cocotb_batch"
    assert manifest.is_coverage is False
    assert manifest.test_run_groups == runs
    assert manifest.work_item_ids == plan.work_item_ids
    assert manifest.trace is False
    assert manifest.no_waivers is False


def test_manifest_reads_a_coverage_aggregate_plan_unchanged(tmp_path: Path) -> None:
    plan = _coverage_plan(tmp_path, no_waivers=True, trace=True)
    manifest = _decoded(plan.manifest)

    assert manifest.work_item_kind == "coverage_test_run"
    assert manifest.is_coverage is True
    assert manifest.test_run_groups == ((_RESET,), (_SOAK,), ())
    assert manifest.work_item_ids == plan.work_item_ids
    assert manifest.coverage_merge_work_item_ids == (plan.work_item_ids[-1],)
    assert manifest.trace is True
    assert manifest.no_waivers is True

    # Pre-cutover single-work-item coverage_aggregate manifest still classifies as coverage.
    pre_doc = dict(_decoded(plan.manifest).document)
    work_items = pre_doc["work_items"]
    assert isinstance(work_items, tuple)
    first = dict(work_items[0])
    first["kind"] = "coverage_aggregate"
    pre_doc["work_items"] = (first,)
    pre_manifest = SimulationRecordManifest(pre_doc)
    assert pre_manifest.work_item_kind == "coverage_aggregate"
    assert pre_manifest.is_coverage is True
    assert pre_manifest.coverage_merge_work_item_ids == ()


def test_manifest_lists_coverage_merge_work_item_ids() -> None:
    manifest = SimulationRecordManifest(
        {
            "work_items": (
                {"work_item_id": "item:0000:a", "kind": "coverage_test_run"},
                {"work_item_id": "item:0001:b", "kind": "coverage_merge"},
            )
        }
    )
    assert manifest.coverage_merge_work_item_ids == ("item:0001:b",)


def test_a_manifest_without_no_waivers_reads_as_waivers_apply(tmp_path: Path) -> None:
    manifest = _decoded(_coverage_plan(tmp_path, no_waivers=False).manifest)

    assert "no_waivers" not in manifest.document["workload"]  # type: ignore[operator]
    assert manifest.no_waivers is False


def test_a_field_the_codec_accepts_malformed_is_an_integrity_error(tmp_path: Path) -> None:
    plan = _coverage_plan(tmp_path, no_waivers=True)
    document = json.loads(canonical_json_bytes(plan.manifest.document))
    document["workload"]["no_waivers"] = "yes"
    document["simulation_record_id"] = None
    manifest = SimulationRecordManifest(document)

    for field in ("no_waivers", "simulation_record_id"):
        for _read in range(2):
            with pytest.raises(SimulationRecordIntegrityError):
                getattr(manifest, field)


def _direct_manifest_reads(path: Path) -> list[int]:
    hits: list[int] = []
    for node in ast.walk(ast.parse(path.read_bytes())):
        if isinstance(node, ast.Attribute) and node.attr == "document":
            receiver = node.value
            name = receiver.id if isinstance(receiver, ast.Name) else None
            if isinstance(receiver, ast.Attribute):
                name = receiver.attr
            if name is not None and name.endswith("manifest"):
                hits.append(node.lineno)
        if isinstance(node, ast.Compare) and any(
            isinstance(part, ast.Constant) and part.value == "coverage_aggregate"
            for part in ast.walk(node)
        ):
            hits.append(node.lineno)
    return hits


def test_the_simulation_flow_reads_manifests_only_through_typed_members() -> None:
    root = Path(next(iter(sim_package.__path__)))
    record = root / "record"
    found = [
        f"{path.relative_to(root).as_posix()}:{line}"
        for path in sorted(root.rglob("*.py"))
        if record not in path.parents
        for line in _direct_manifest_reads(path)
    ]

    assert found == []
