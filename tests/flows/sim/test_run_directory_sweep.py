"""The run-directory sweep's entry checks, which must also pass on a Windows host."""

from __future__ import annotations

import json
from pathlib import Path
from typing import cast

import pytest

from booley.flows.sim.record import projection
from booley.flows.sim.record import run_directory_sweep as sweep_module
from booley.flows.sim.record.bundle_store import SimulatorBundleStore
from booley.flows.sim.record.codec import canonical_json_bytes
from booley.flows.sim.record.run_directory import restore_run_directory_from_project_data
from tests.conftest import symlink_or_skip
from tests.flows.sim import simulation_record_test_support as support

_ATTEMPT_MARKER = ".booley-simulation-attempt.json"


def _invocation(root: Path, reports: Path) -> Path:
    invocation = reports / "sim/2"
    invocation.mkdir(parents=True)
    return invocation


def test_sweep_logs_when_the_checkout_data_cannot_be_resolved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    invocation = _invocation(tmp_path, tmp_path / ".booley/build/flow-reports")

    def fail(*_args: object, **_kwargs: object) -> Path:
        raise OSError("unreadable")

    monkeypatch.setattr(sweep_module.BooleyPaths, "for_checkout", fail)  # boundary: disk read
    with caplog.at_level("WARNING"):
        sweep_module.sweep_dead_run_directories(invocation, tmp_path)

    assert "unreadable" in caplog.text


def test_sweep_ignores_a_custom_report_root(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    invocation = _invocation(tmp_path, tmp_path / "reports")
    (invocation.parent / "1/targets").mkdir(parents=True)

    with caplog.at_level("WARNING"):
        sweep_module.sweep_dead_run_directories(invocation, tmp_path)

    assert not caplog.text


def _seed_pre_checkpoint_interrupted(
    target_dir: Path, project_root: Path
) -> tuple[Path, dict[str, object]]:
    from collections.abc import Mapping

    from booley.flows.sim.record import coordinator

    manifest = support._manifest_for(("reset",))
    st = SimulatorBundleStore(target_dir / "record")
    st.ensure_root()  # a record that never published its checkpoint
    item = cast(dict[str, object], manifest.document["work_items"][0])
    wid = cast(str, item["work_item_id"])
    aid = "11111111-1111-4111-8111-111111111111"
    ordinal, attempt_dir = st.allocate_attempt_directory(wid, aid)
    exec_req = coordinator.WorkExecutionRequest(
        st,
        manifest,
        item,
        aid,
        ordinal,
        attempt_dir,
        1,
        coordinator.SimulationRecordPolicy(),
        support._admission(),
        project_root,
    )
    attempt, _, _, _ = support._NoEdaExecutor().documents(exec_req)
    run = restore_run_directory_from_project_data(
        cast(Mapping[str, object], attempt.document["run_directory"]),
        project_data=project_root / ".booley",
    )
    run.path.mkdir(parents=True, exist_ok=True)
    identity = {
        "simulation_record_id": cast(str, manifest.document["simulation_record_id"]),
        "work_item_id": wid,
        "attempt_id": aid,
    }
    (run.path / _ATTEMPT_MARKER).write_bytes(canonical_json_bytes(identity))
    (run.path / "leftover.log").write_bytes(b"partial")
    return run.path, {
        "$schema": projection.SIMULATION_PROJECTION_SCHEMA,
        "complete": True,
        "checkpoint": {
            "$schema": projection.SIMULATION_CHECKPOINT_SCHEMA,
            "simulation_record_id": manifest.document["simulation_record_id"],
            "manifest_sha256": "sha256:" + "a" * 64,
            "checkout_root": str(project_root.resolve()),
            "coverage_reference": None,
            "work_items": [],
        },
    }


def test_a_seeded_attempt_restores_through_a_linked_project_root(tmp_path: Path) -> None:
    """The seeded collision key is the resolved, case-normalized path production derives."""
    real = tmp_path / "real"
    real.mkdir()
    linked = tmp_path / "linked"
    symlink_or_skip(linked, real, target_is_directory=True)

    leftover, _ = _seed_pre_checkpoint_interrupted(tmp_path / "targets/pre_cp", linked)

    assert leftover.resolve() == real.resolve()


def test_sweep_skips_elab_only_complete_v4_and_pre_checkpoint_records(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Sweep skips elab_only, complete v4, complete checkpoints, and pre-checkpoint records cleanly."""
    reports = tmp_path / ".booley/build/flow-reports"
    invocation = _invocation(tmp_path, reports)
    targets = reports / "sim/1/targets"
    for name, payload in (
        ("elab", {"flow": "sim", "mode": "elab_only", "target": "elab", "passed": True}),
        (
            "elab_standalone",
            {"flow": "sim", "mode": "elab_only_standalone", "target": "e2", "passed": True},
        ),
        ("complete_v4", {"$schema": "booley.simulation-projection/v4", "complete": True}),
    ):
        (targets / name).mkdir(parents=True)
        (targets / name / "simulation.json").write_bytes(json.dumps(payload).encode("utf-8"))
    leftover, complete_cp = _seed_pre_checkpoint_interrupted(targets / "pre_cp", tmp_path)
    (targets / "complete_cp").mkdir(parents=True)
    (targets / "complete_cp/simulation.json").write_bytes(json.dumps(complete_cp).encode("utf-8"))

    with caplog.at_level("WARNING"):
        sweep_module.sweep_dead_run_directories(invocation, tmp_path)

    assert not caplog.text
    assert (leftover / "leftover.log").read_bytes() == b"partial"

    (targets / "corrupt").mkdir(parents=True)
    (targets / "corrupt/simulation.json").write_bytes(b"{not json")
    with caplog.at_level("WARNING"):
        sweep_module.sweep_dead_run_directories(invocation, tmp_path)

    assert "cannot sweep run directories" in caplog.text
