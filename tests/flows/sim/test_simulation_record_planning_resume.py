"""Planning and resume behavior of Simulation Records."""

from __future__ import annotations

import json
import os
import time
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import cast

import pytest

from booley.core.atomic_files import atomic_write_json
from booley.flows.endpoint_admission import AdmissionGate
from booley.flows.sim.config import parse_run_cwd_template, resolve_pre_sim_build_access
from booley.flows.sim.flow import SimulateFlow
from booley.flows.sim.record import SimulationCheckpointWriter
from booley.flows.sim.record.bundle_store import SimulatorBundleStore
from booley.flows.sim.record.child_protocol import ChildExecutionRegistry
from booley.flows.sim.record.codec import SimulationRecordIntegrityError, canonical_json_bytes
from booley.flows.sim.record.coordinator import (
    NewSimulationRecordRunRequest,
    SimulationRecord,
    SimulationRecordCancellationError,
    SimulationRecordPolicy,
)
from booley.flows.sim.record.model import create_simulation_record_plan
from booley.flows.sim.record.planning import finalize_manifest, manifest_digest
from booley.flows.sim.record.resume import ValidatedManifestNode, ValidatedResumeManifest
from booley.flows.sim.request import SimRequest
from booley.runtime.endpoint_execution import EXIT_CANCELLED, EXIT_ERROR
from booley.runtime.execution_records import ExecutionId, execution_paths
from booley.runtime.job_slots import CLASS_MEMORY
from tests.flows.sim.simulation_record_test_support import (
    _admission,
    _interrupted_simulation_record,
    _manifest_for,
    _NoEdaExecutor,
    _own_attempt_run_directory,
    _request,
    _SimulationRecordAdmissionEndpoint,
    publish_record,
    recorded_manifest,
    recovery_of,
)
from tests.flows.sim.test_simulation_record_resume_diagnostics import (
    _interrupted_simulation_record as _interrupted_project_record,
)
from tests.time_budget import scaled


def test_run_directory_parser_rejects_an_unclosed_format_field() -> None:
    with pytest.raises(ValueError):
        parse_run_cwd_template("run/{")


def test_pre_sim_build_access_is_strict(tmp_path: Path) -> None:
    (tmp_path / ".booley" / "config").mkdir(parents=True, exist_ok=True)
    (tmp_path / ".booley/config/booley.toml").write_text(
        '[flows.sim]\npre_sim_build_access = "unsafe"\n', encoding="utf-8"
    )
    with pytest.raises(ValueError, match="pre_sim_build_access"):
        resolve_pre_sim_build_access(tmp_path)


def _child_parent_ids(project: Path) -> set[str]:
    """Parent execution IDs named by the lane context sidecars under the Booley Directory."""
    contexts = (project / ".booley/common/.runtime/executions").glob("*/context.json")
    return {json.loads(path.read_text())["parent_execution_id"] for path in contexts}


@pytest.mark.parametrize("runtime_execution_id", ["b" * 32, None])
def test_interrupted_managed_simulation_record_exact_resume_preserves_parent_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, runtime_execution_id: str | None
) -> None:
    case = _interrupted_simulation_record(tmp_path, monkeypatch, runtime_execution_id)
    assert len(case.state.completion_order) == 3
    parent_ids = _child_parent_ids(case.project)
    # Private seam: _invocation_id is the invocation id this stub admission endpoint carries;
    # it is a class attribute of the stub with no public accessor, and the test asserts the
    # lanes' parent id is the runtime execution id rather than that value.
    if runtime_execution_id is not None:
        assert parent_ids == {runtime_execution_id}
    assert (
        len(parent_ids) == 1
        and _SimulationRecordAdmissionEndpoint._invocation_id not in parent_ids
    )
    ExecutionId(next(iter(parent_ids)))

    case.fault_enabled[0] = False
    checkpoints, outcomes = _resume_simulation_record_twice(case, runtime_execution_id)
    assert checkpoints[0] == checkpoints[1]
    assert all(outcome.complete for outcome in outcomes)
    assert len(case.state.completion_order) == 3
    assert recorded_manifest(case.store).document["origin"]["execution_id"] == (
        runtime_execution_id or ""
    )
    assert case.slots.snapshot(CLASS_MEMORY) == ([], [])


def _resume_simulation_record_twice(case, runtime_execution_id):
    checkpoints = []
    outcomes = []
    for _ in range(2):
        with AdmissionGate(
            _SimulationRecordAdmissionEndpoint(case.slots, runtime_execution_id)  # type: ignore[arg-type]
        ).enter() as admission:
            outcomes.append(
                case.simulation_record.run(
                    NewSimulationRecordRunRequest(
                        case.plan,
                        case.project,
                        case.invocation.parent,
                        SimulationRecordPolicy(),
                        record_directory=case.store.root,
                        invocation_directory=case.invocation,
                        admission=admission,
                    )
                )
            )
        checkpoints.append((case.store.root.parent / "simulation.json").read_bytes())
    return checkpoints, outcomes


def _seed_authenticated_states(
    store: SimulatorBundleStore, project: Path, executor: _NoEdaExecutor
) -> None:
    """Leave the first work item complete and the second interrupted."""
    manifest = recorded_manifest(store)
    writer = SimulationCheckpointWriter.open(store.root.parent, manifest, checkout_root=project)
    items = cast(tuple[Mapping[str, object], ...], manifest.document["work_items"])
    for index, item in enumerate(items[:2]):
        item_id = cast(str, item["work_item_id"])
        request = _request(store, manifest, item, project, invocation=1)
        attempt, build_attempt, build_result, result = executor.documents(request)
        executor.calls += 1
        build_root = executor.build_directory(request)
        build_root.mkdir(parents=True, exist_ok=True)
        store.publish_build_attempt(build_root, build_attempt)
        store.publish_build_result(build_root, build_result)
        writer.record_active_attempt(attempt)
        if index < 1:
            writer.record_result(item_id, result)


def _validated_manifest(store: SimulatorBundleStore) -> ValidatedResumeManifest:
    manifest = recorded_manifest(store)
    return ValidatedResumeManifest(
        ValidatedManifestNode(
            store.root.parent / "simulation.json", manifest, manifest_digest(manifest)
        ),
        (),
    )


# Windows CI: 3x the slowest observed duration (tests/timeout_headroom.py).
@pytest.mark.timeout(90)
def test_maximum_simulation_record_inspects_mixed_resume_without_eda(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(os, "fsync", lambda _descriptor: None)
    manifest = _manifest_for(tuple(f"case_{index:04d}" for index in range(1_000)))
    project = tmp_path / "project"
    project.mkdir()
    (project / ".booley").mkdir()
    invocation = tmp_path / "reports" / "sim" / "1"
    store = SimulatorBundleStore(invocation / "targets" / "sim" / "record")
    publish_record(store.root, manifest, tmp_path)
    executor = _NoEdaExecutor()
    _seed_authenticated_states(store, project, executor)
    recovery = recovery_of(store)
    assert (len(recovery.completed), len(recovery.interrupted), len(recovery.pending)) == (
        1,
        1,
        998,
    )
    validated = _validated_manifest(store)

    started = time.monotonic()
    status = SimulationRecord().inspect_resume(validated)
    elapsed = time.monotonic() - started

    assert executor.calls == 2
    assert status.manifest_path == store.root.parent / "simulation.json"
    assert status.manifest_sha256 == manifest_digest(manifest)
    assert status.completed == recovery.completed
    assert status.interrupted == recovery.interrupted
    assert status.pending == recovery.pending
    assert elapsed < scaled(15)


@pytest.mark.parametrize("cancelled", [False, True])
def test_resume_endpoint_refreshes_recovery_after_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, cancelled: bool
) -> None:
    reports, sim_json, _executions = _interrupted_project_record(tmp_path, monkeypatch)
    store = SimulatorBundleStore(sim_json.parent / "record")
    pending_before = recovery_of(store).pending
    assert pending_before

    def fail_after_attempts(_executor: object, _request: object) -> None:
        # Every still-pending item gets an interrupted attempt before the run fails.
        doc = json.loads(sim_json.read_text(encoding="utf-8"))
        for entry in doc["checkpoint"]["work_item_states"]:
            if entry["state"] == "pending":
                store.allocate_attempt_directory(entry["work_item_id"], "interrupted")
                entry["state"] = "running"
                entry["attempt_count"] = 1
        sim_json.write_text(json.dumps(doc), encoding="utf-8")
        if cancelled:
            raise SimulationRecordCancellationError("cancelled")
        raise OSError("failed")

    monkeypatch.setattr(
        "booley.flows.sim.execution.record_executor.SimulationRecordExecutor.execute",
        fail_after_attempts,
    )

    result = SimulateFlow().execute(
        SimRequest(resume_from=sim_json, work_dir=tmp_path, report_dir=reports)
    )

    # The detail shows what the failed run left behind, not the pre-run view.
    assert result.exit_code == (EXIT_CANCELLED if cancelled else EXIT_ERROR)
    assert result.outcome.detail["completed"] == []
    assert result.outcome.detail["pending"] == []
    assert result.outcome.detail["interrupted"] == [
        item["work_item_id"] for item in recorded_manifest(store).document["work_items"]
    ]


@pytest.mark.parametrize("via_batch", [False, True], ids=["run", "iter_batch"])
def test_a_new_run_request_continues_the_record_it_names(tmp_path: Path, via_batch: bool) -> None:
    project = tmp_path / "project"
    (project / ".booley").mkdir(parents=True)
    store = SimulatorBundleStore(tmp_path / "reports/sim/1/targets/sim/record")
    publish_record(store.root, _manifest_for(("a", "b", "c")), project)
    _seed_authenticated_states(store, project, _NoEdaExecutor())  # complete, interrupted
    manifest_bytes = canonical_json_bytes(recorded_manifest(store).document)
    document = json.loads(manifest_bytes)
    del document["fingerprints"]
    # What a re-planned new run of the same workload differs in.
    document |= {
        "simulation_record_id": str(uuid.uuid4()),
        "created_at": "2026-11-27T00:00:00Z",
        "origin": {"execution_id": "", "invocation_id": 2},
    }
    replanned = create_simulation_record_plan(finalize_manifest(document))
    simulation = store.root.parent / "simulation.json"
    envelope = json.loads(simulation.read_bytes())
    # The checkpoint was first written inside a v4 envelope.
    envelope |= {"$schema": "booley.simulation-projection/v4", "simulation_record_manifest": {}}
    atomic_write_json(simulation, envelope)

    for number, ran in ((2, 2), (3, 0)):
        executor = _NoEdaExecutor()
        request = NewSimulationRecordRunRequest(
            replanned,
            project,
            None,
            SimulationRecordPolicy(),
            tmp_path / f"reports/sim/{number}",
            _admission(),
            record_directory=store.root,
        )
        coordinator = SimulationRecord(executor)
        outcome = (
            next(coordinator.iter_batch([request])) if via_batch else coordinator.run(request)
        )
        assert executor.calls == ran
        assert outcome.recovery.manifest_path == store.root.parent / "simulation.json"
        assert len(outcome.recovery.completed) == 3

    assert canonical_json_bytes(recorded_manifest(store).document) == manifest_bytes
    continued = json.loads(simulation.read_bytes())
    assert continued["$schema"] == "booley.simulation-projection/v5"
    assert "simulation_record_manifest" not in continued


@pytest.mark.parametrize("write", [SimulationRecord.publish_new, SimulationRecord.run])
def test_a_continued_record_without_its_checkpoint_is_refused(tmp_path: Path, write) -> None:
    project = tmp_path / "project"
    (project / ".booley").mkdir(parents=True)
    store = SimulatorBundleStore(tmp_path / "reports/sim/1/targets/sim/record")
    store.root.mkdir(parents=True)
    request = NewSimulationRecordRunRequest(
        create_simulation_record_plan(_manifest_for(("a",))),
        project,
        None,
        SimulationRecordPolicy(),
        tmp_path / "reports/sim/2",
        _admission(),
        record_directory=store.root,
    )

    with pytest.raises(SimulationRecordIntegrityError):
        write(SimulationRecord(_NoEdaExecutor()), request)

    assert not (store.root.parent / "simulation.json").exists()


def test_resume_recovers_interrupted_lanes_before_it_runs_pending_items(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "project"
    (project / ".booley").mkdir(parents=True)
    store = SimulatorBundleStore(tmp_path / "reports/sim/1/targets/sim/record")
    manifest = _manifest_for(("smoke",))
    publish_record(store.root, manifest, tmp_path)
    item = manifest.document["work_items"][0]
    interrupted = _request(store, manifest, item, project, invocation=1)
    attempt = _NoEdaExecutor().documents(interrupted)[0]
    SimulationCheckpointWriter.open(
        store.root.parent, manifest, checkout_root=project
    ).record_active_attempt(attempt)
    lane = uuid.uuid4().hex
    run_directory, _ = _own_attempt_run_directory(tmp_path, store, item["work_item_id"], lane)
    record = execution_paths(ExecutionId(lane), booley_dir=project / ".booley").record
    record.parent.mkdir(parents=True)
    atomic_write_json(record, {"state": "waiting", "tree_terminal": False})
    # Patched: no public entry point makes a child's recovery fail.
    monkeypatch.setattr(ChildExecutionRegistry, "cancel", lambda _registry, _execution_id: False)
    executor = _NoEdaExecutor()

    with pytest.raises(SimulationRecordIntegrityError, match="recovery is incomplete"):
        SimulationRecord(executor).run(
            NewSimulationRecordRunRequest(
                create_simulation_record_plan(manifest),
                project,
                None,
                SimulationRecordPolicy(),
                record_directory=store.root,
                invocation_directory=tmp_path / "reports/sim/2",
                admission=_admission(),
            )
        )

    assert executor.calls == 0
    assert run_directory.exists()
