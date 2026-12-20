"""Shared Simulator Bundle reuse and in-place verification."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from booley.core.file_lock import LockContentionError
from booley.flows.base import SubprocessResult
from booley.flows.sim.coverage_record import DurableTargetIdentity
from booley.flows.sim.coverage_reference import (
    build_coverage_record_reference,
    open_coverage_record_reference_query,
    publish_coverage_record_reference,
)
from booley.flows.sim.coverage_sqlite import publish_coverage_record
from booley.flows.sim.execution import record_executor
from booley.flows.sim.execution.contract import SimulationOptions
from booley.flows.sim.execution.engine import PreparedOrdinaryGroup, SimulationBuildSlotError
from booley.flows.sim.execution.record_executor import SimulationRecordExecutor
from booley.flows.sim.flow import SimulateFlow
from booley.flows.sim.record import SimulationCheckpointWriter, store_records
from booley.flows.sim.record.bundle import verify_bundle_in_place
from booley.flows.sim.record.bundle_store import SimulatorBundleStore
from booley.flows.sim.record.codec import (
    MANIFEST_MAX_BYTES,
    RESULT_SCHEMA,
    SimulationRecordIntegrityError,
    canonical_json_bytes,
    decode_bundle_build_attempt,
    decode_bundle_build_result,
    decode_simulator_bundle,
)
from booley.flows.sim.record.coordinator import (
    NewSimulationRecordRunRequest,
    SimulationRecord,
    SimulationRecordPolicy,
)
from booley.flows.sim.record.model import create_simulation_record_plan
from booley.flows.sim.record.planning import finalize_manifest
from booley.flows.sim.record.projection import SIMULATION_CHECKPOINT_SCHEMA
from booley.flows.sim.record.store_records import capture_private_image
from booley.flows.sim.runtime_inputs import (
    RuntimeInputError,
    materialize_simulation_record_runtime_inputs,
)
from tests.conftest import symlink_or_skip
from tests.flows.sim.coverage_record_test_support import decode_document
from tests.flows.sim.fault_point_support import inject_faults
from tests.flows.sim.simulation_record_boundary import (
    PASS_PROCESS,
    Launch,
    run_simulation_record_sim,
)
from tests.flows.sim.simulation_record_test_support import (
    _admission,
    _build_execution,
    _completed,
    _completed_result_documents,
    _create_build_root,
    _executor,
    _failed_shared_executor,
    _handle,
    _manifest_for,
    _named_manifest,
    _read,
    _request,
    _shared_executor,
    _single_item_selection_manifest,
    _TestExecution,
    _two_item_manifest,
    _write_cocotb_core,
    handed_results,
    mutate_bundle_directory,
    publish_record,
    recorded_manifest,
    recovery_of,
)
from tests.flows.sim.test_coverage_record import _valid_document
from tests.flows.sim.test_simulation_record_manifest_codec import _sha


def _project_with_build(tmp_path: Path) -> tuple[Path, Path]:
    """Return an empty project root and an engine build root holding one image."""
    project = tmp_path / "project"
    project.mkdir()
    build_root = tmp_path / "engine-build"
    build_root.mkdir()
    (build_root / "simv").write_bytes(b"image")
    return project, build_root


def test_shareable_variant_compiles_once_and_isolates_attempt_runtime_inputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project, build_root = _project_with_build(tmp_path)
    (build_root / "input.bin").write_bytes(b"pristine")
    run_log = build_root / "run.log"
    run_log.write_text("PASS\n", encoding="utf-8")
    compile_count = [0]
    launches: list[tuple[str, Path, bytes]] = []
    bindings: list[tuple[str, ...]] = []
    executor = _shared_executor(
        build_root, run_log, _handle(project), launches, compile_count, bindings
    )
    handed = handed_results(monkeypatch)
    outcome, store = _run_new_simulation_record(
        tmp_path, monkeypatch, _two_item_manifest(), executor, project=project
    )
    invocation = tmp_path / "reports" / "000001"
    _assert_shared_simulation_record(
        outcome, compile_count[0], launches, bindings, invocation, handed
    )
    assert [item["cycle_count"] for item in outcome.observations] == [1234, 1234]
    assert recorded_manifest(store).document["$schema"] == SIMULATION_CHECKPOINT_SCHEMA
    results = _completed_result_documents(store)
    assert all(result.document["$schema"] == RESULT_SCHEMA for result in handed)
    assert [result["observations"][0]["test_run"] for result in results] == ["alpha", "beta"]


def _run_new_simulation_record(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    manifest: Any,
    executor: Any,
    *,
    literal_run: bool = False,
    project: Path | None = None,
) -> tuple[Any, SimulatorBundleStore]:
    """Run ``manifest`` as a new Simulation Record under ``executor``; return outcome and store."""
    plan = create_simulation_record_plan(manifest)
    project = project or tmp_path / "project"
    project.mkdir(parents=True, exist_ok=True)
    if literal_run:
        (project / "run").mkdir()  # a literal run_cwd must exist before any build (#881)
    handle = _handle(project)
    monkeypatch.setattr(
        "booley.flows.sim.execution.record_executor.TargetCatalog.build",
        lambda _root: SimpleNamespace(select=lambda *_args, **_kwargs: handle),
    )
    invocation = tmp_path / "reports" / "000001"
    invocation.mkdir(parents=True)
    outcome = SimulationRecord(executor).run(
        NewSimulationRecordRunRequest(
            plan, project, invocation.parent, SimulationRecordPolicy(), invocation, _admission()
        )
    )
    return outcome, SimulatorBundleStore(invocation / "targets/sim/record")


def test_a_build_that_authorized_no_image_is_refused_before_it_is_pinned(tmp_path: Path) -> None:
    project, build_root = _project_with_build(tmp_path)
    manifest = _manifest_for(("alpha",))
    store = publish_record(tmp_path / "record", manifest, tmp_path)
    request = _request(store, manifest, manifest.document["work_items"][0], project, invocation=1)
    directory, attempt = store_records.publish_shared_build_attempt(request)
    executor = _shared_executor(build_root, build_root / "run.log", _handle(project), [], [0], [])
    group: Any = SimpleNamespace(
        compile=lambda: SimpleNamespace(passed=True),
        build_recovery_document=_build_execution,
        artifact_paths=(),
        build_root=build_root,
    )
    with pytest.raises(SimulationRecordIntegrityError, match="no authenticated image"):
        executor._compile_and_capture(directory, attempt, group, {"runtime_inputs": ()})


def _assert_one_shared_failure(store: SimulatorBundleStore, results: list[Any]) -> None:
    """Every blocked item reports the one failed shared build, published once."""
    assert len(tuple(store.root.glob("build-variants/*/attempts/*/build-result.json"))) == 1
    assert len({result.document["build_result"]["sha256"] for result in results}) == 1


def test_failed_shared_build_blocks_each_named_work_item_with_its_own_selection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    counters = {"compile": 0, "launch": 0}
    handed = handed_results(monkeypatch)
    outcome, store = _run_new_simulation_record(
        tmp_path,
        monkeypatch,
        _named_manifest(("tail", "quick")),
        _failed_shared_executor(tmp_path / "engine-build", counters),
    )

    results = _completed_result_documents(store)
    assert outcome.complete is True
    assert outcome.aggregate_grade == "fail"
    assert counters == {"compile": 1, "launch": 0}
    assert [result["state"] for result in results] == ["blocked_by_build"] * 2
    assert [result["observations"][0]["test"] for result in results] == ["tail", "quick"]
    assert all(
        result["observations"][0]["detail"]["reason"] == "compiler reason" for result in results
    )
    _assert_one_shared_failure(store, handed)


def test_recovered_failed_shared_build_blocks_each_pending_item_with_its_own_selection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest = _named_manifest(("tail", "quick", "smoke"))
    plan = create_simulation_record_plan(manifest)  # type: ignore[arg-type]
    project = tmp_path / "project"
    project.mkdir()
    _write_cocotb_core(project)
    invocation = tmp_path / "reports" / "000001"
    invocation.mkdir(parents=True)
    store = SimulatorBundleStore(invocation / "targets/sim/record")
    handed = handed_results(monkeypatch)
    _, seed_counters = _seed_failed_simulation_record(
        store, manifest, project, tmp_path / "seed-build"
    )
    resumed_counters = {"compile": 0, "launch": 0}

    outcome = SimulationRecord(
        _failed_shared_executor(tmp_path / "resumed-build", resumed_counters)
    ).run(
        NewSimulationRecordRunRequest(
            plan,
            project,
            invocation.parent,
            SimulationRecordPolicy(),
            record_directory=store.root,
            invocation_directory=invocation,
            admission=_admission(),
        )
    )

    results = _completed_result_documents(store)
    assert outcome.complete is True
    assert outcome.aggregate_grade == "fail"
    assert seed_counters == {"compile": 1, "launch": 0}
    assert resumed_counters == {"compile": 0, "launch": 0}
    assert [result["observations"][0]["test"] for result in results] == ["tail", "quick", "smoke"]
    assert [result["observations"][0]["detail"]["reason"] for result in results] == [
        "compiler reason",
        "compiler tail",
        "compiler tail",
    ]
    _assert_one_shared_failure(store, handed)


@pytest.mark.parametrize(
    ("kind", "names", "expected"),
    [("default", (), ["sim"]), ("named", ("tail", "quick"), ["tail", "quick"])],
)
def test_shared_build_failure_preserves_each_selection_identity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    names: tuple[str, ...],
    expected: list[str],
) -> None:
    counters = {"compile": 0, "launch": 0}
    _outcome, store = _run_new_simulation_record(
        tmp_path,
        monkeypatch,
        _single_item_selection_manifest(kind, names),
        _failed_shared_executor(tmp_path / "engine-build", counters),
        literal_run=True,
    )

    result = _completed_result_documents(store)[0]
    assert [item["test"] for item in result["observations"]] == expected


def _seed_failed_simulation_record(store, manifest, project, build_root):
    publish_record(store.root, manifest, project)
    items = manifest.document["work_items"]
    counters = {"compile": 0, "launch": 0}
    request = _request(store, manifest, items[0], project, invocation=1)
    result = _failed_shared_executor(build_root, counters).execute(request)
    SimulationCheckpointWriter.open(
        store.root.parent, manifest, checkout_root=project
    ).record_result(items[0]["work_item_id"], result)
    return items, counters


def _assert_shared_simulation_record(
    outcome, compile_count, launches, bindings, invocation, handed
) -> None:
    assert outcome.complete is True
    assert compile_count == 1
    assert [item[0] for item in launches] == ["alpha", "beta"]
    assert bindings == []
    assert launches[0][1] != launches[1][1]
    assert [item[2] for item in launches] == [b"pristine", b"pristine"]
    assert all(not item[1].exists() for item in launches)
    store = SimulatorBundleStore(invocation / "targets/sim/record")
    build_results = tuple(store.root.glob("build-variants/*/attempts/*/build-result.json"))
    assert len(build_results) == 1
    result_documents = [result.document for result in handed]
    assert {item["build_result"]["sha256"] for item in result_documents} == {
        "sha256:" + hashlib.sha256(build_results[0].read_bytes()).hexdigest()
    }
    assert {item["build_result"]["sharing"] for item in result_documents} == {"shared_variant"}


@pytest.mark.parametrize("conflict", [False, True])
def test_literal_runtime_input_materialization_is_attempt_owned_or_a_typed_conflict(
    tmp_path: Path, conflict: bool
) -> None:
    """A different file at the destination is a typed conflict and stays untouched."""
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    (bundle / "input.bin").write_bytes(b"runtime input")
    attempt = tmp_path / "attempt"
    attempt.mkdir()
    run = tmp_path / "literal-run"
    run.mkdir()
    existing = run / ("input.bin" if conflict else "retained.txt")
    existing.write_bytes(b"project-owned")
    declaration = {
        "declaration_id": "sha256:" + "1" * 64,
        "source_artifact_path": "input.bin",
        "destination": "input.bin" if conflict else "generated/nested/input.bin",
    }
    materialized = materialize_simulation_record_runtime_inputs(
        bundle_root=bundle,
        attempt_root=attempt,
        run_cwd=run,
        declarations=(declaration,),
        owned_run_directory=False,
    )

    if conflict:
        with (
            pytest.raises(RuntimeInputError, match="conflicts with an existing path"),
            materialized,
        ):
            pytest.fail("conflicting runtime input must not be exposed")
    else:
        with materialized as bindings:
            assert (run / "generated/nested/input.bin").read_bytes() == b"runtime input"
            assert bindings[0].owned is True
        assert not (run / "generated").exists()
        assert (attempt / "runtime-inputs/generated/nested/input.bin").read_bytes() == (
            b"runtime input"
        )
    assert existing.read_bytes() == b"project-owned"


def test_literal_runtime_input_refuses_symlinked_parent(tmp_path: Path) -> None:
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    (bundle / "input.bin").write_bytes(b"runtime input")
    attempt = tmp_path / "attempt"
    attempt.mkdir()
    run = tmp_path / "run"
    run.mkdir()
    user = tmp_path / "user"
    user.mkdir()
    (user / "input.bin").write_bytes(b"runtime input")
    symlink_or_skip(run / "generated", user, target_is_directory=True)
    declaration = {
        "declaration_id": "sha256:" + "2" * 64,
        "source_artifact_path": "input.bin",
        "destination": "generated/input.bin",
    }

    with (
        pytest.raises(RuntimeInputError, match="contains a symlink"),
        materialize_simulation_record_runtime_inputs(
            bundle_root=bundle,
            attempt_root=attempt,
            run_cwd=run,
            declarations=(declaration,),
            owned_run_directory=False,
        ),
    ):
        pytest.fail("a symlinked parent must be refused")

    assert (user / "input.bin").read_bytes() == b"runtime input"


def _recording_executor(
    build_root: Path, seen: list[SimulationOptions]
) -> SimulationRecordExecutor:
    def factory(options: SimulationOptions) -> _TestExecution:
        seen.append(options)
        return _TestExecution(build_root)

    return SimulationRecordExecutor(
        invoke=lambda *_args, **_kwargs: None,  # type: ignore[arg-type]
        execution_factory=factory,  # type: ignore[arg-type]
    )


def test_shared_recovery_refuses_two_settled_builds_of_one_invocation(tmp_path: Path) -> None:
    from booley.flows.sim.record.bundle_store import SimulatorBundleStore

    completed = _completed(tmp_path)
    variant = _read(completed.build_dir / "build-attempt.json")["build_variant_id"]
    shutil.copytree(completed.build_dir, completed.build_dir.with_name(f"0002-{uuid.uuid4()}"))

    with pytest.raises(SimulationRecordIntegrityError, match="multiple settled shared builds"):
        SimulatorBundleStore(completed.store.root).recover_shared_build(variant, 1)


def test_reused_shared_bundle_changed_on_disk_is_refused_at_launch(tmp_path: Path) -> None:
    manifest = _manifest_for(("alpha", "beta"))
    project, build_root = _project_with_build(tmp_path)
    store = SimulatorBundleStore(tmp_path / "record")
    publish_record(store.root, manifest, tmp_path)
    items = manifest.document["work_items"]
    counters = {"compile": 0, "durable_reuse": 0, "launch": 0}
    _executor(build_root, counters).execute(
        _request(store, manifest, items[0], project, invocation=1)
    )
    (bundle,) = store.root.glob("build-variants/*/attempts/*")
    mutate_bundle_directory(bundle, "changed_artifact")

    with pytest.raises(SimulationRecordIntegrityError, match="bundle artifact changed"):
        _executor(build_root, counters).execute(
            _request(store, manifest, items[1], project, invocation=1)
        )

    assert counters == {"compile": 1, "durable_reuse": 0, "launch": 1}


def test_shared_recovery_ignores_a_build_attempt_of_another_invocation(tmp_path: Path) -> None:
    from booley.flows.sim.record.bundle_store import SimulatorBundleStore

    completed = _completed(tmp_path)
    variant = _read(completed.build_dir / "build-attempt.json")["build_variant_id"]
    assert SimulatorBundleStore(completed.store.root).recover_shared_build(variant, 2) is None


def _compatibility_manifest():
    base = _manifest_for(("alpha", "beta"))
    document = json.loads(canonical_json_bytes(base.document))
    document.pop("fingerprints")
    document["workload"]["trace"] = True
    variant = document["build_variants"][0]
    recipe = {
        "kind": variant["kind"],
        "source_closure": variant["source_closure"],
        "source_recipe": document["workload"]["source_recipe"],
        "build_recipe": document["workload"]["build_recipe"],
        "eda": document["workload"]["eda"],
        "trace": True,
        "coverage": document["workload"]["coverage"],
    }
    variant["recipe_sha256"] = _sha(recipe)
    variant["build_variant_id"] = "variant:" + variant["recipe_sha256"].removeprefix("sha256:")
    for item in document["work_items"]:
        item["build_variant_id"] = variant["build_variant_id"]
        identity = {
            key: value
            for key, value in item.items()
            if key not in {"work_item_id", "fingerprint_sha256"}
        }
        item["fingerprint_sha256"] = _sha(identity)
        item["work_item_id"] = (
            f"item:{item['ordinal']:04d}:"
            + item["fingerprint_sha256"].removeprefix("sha256:")[:16]
        )
    return finalize_manifest(document)


def _normalized_result(result: object) -> dict[str, object]:
    document = json.loads(canonical_json_bytes(result.document))  # type: ignore[attr-defined]
    observation = document["observations"][0]
    assert observation["test_run"] == observation["test"]
    observation["test"] = observation["test_run"] = "selected"
    return {
        "state": document["state"],
        "grade": document["grade"],
        "observations": document["observations"],
        "evidence": [
            (item["kind"], item["bytes"], item["sha256"]) for item in document["evidence"]
        ],
        "build_result": document["build_result"]["sha256"],
        "bundle": document["bundle_verification"]["pre_launch_sha256"],
    }


def test_recovered_bundle_preserves_verdict_log_trace_timeout_and_launch_contract(
    tmp_path: Path,
) -> None:
    manifest = _compatibility_manifest()
    store = SimulatorBundleStore(tmp_path / "record")
    publish_record(store.root, manifest, tmp_path)
    project = tmp_path / "project"
    project.mkdir()
    build_root = _create_build_root(tmp_path / "engine-build")
    items = manifest.document["work_items"]
    seen: list[SimulationOptions] = []
    policy = SimulationRecordPolicy(timeout_seconds=7)
    first, second = (
        _recording_executor(build_root, seen).execute(
            _request(store, manifest, item, project, invocation=1, policy=policy)
        )
        for item in items[:2]
    )

    assert _normalized_result(first) == _normalized_result(second)
    assert seen == [
        SimulationOptions(trace=True, timeout_ms=7000),
        SimulationOptions(trace=True, timeout_ms=7000),
    ]


@pytest.mark.parametrize("declared", ["../image/in.hex", "C:in.hex", ""])
def test_private_image_capture_refuses_an_unsafe_runtime_input_path(
    tmp_path: Path, declared: str
) -> None:
    """A resumed prerequisite manifest is not re-planned; capture must not copy outside."""
    source_root = tmp_path / "image"
    source_root.mkdir()
    (source_root / "sim.bin").write_bytes(b"x")
    (source_root / "in.hex").write_bytes(b"y")
    destination = tmp_path / "private"
    with pytest.raises(SimulationRecordIntegrityError, match="invalid runtime input path"):
        capture_private_image(
            (source_root / "sim.bin",),
            source_root,
            destination,
            ({"source_artifact_path": declared},),  # type: ignore[arg-type]
        )
    assert not (tmp_path / "in.hex").exists()
    assert sorted(path.name for path in destination.iterdir()) == []


def test_authenticated_bundle_rejects_timed_out_compiler_process() -> None:
    evidence = _build_execution()
    evidence["process"]["timed_out"] = True  # type: ignore[index]
    group = PreparedOrdinaryGroup.__new__(PreparedOrdinaryGroup)
    group._lease_active = True
    group._build_process = None
    group._build = None

    with pytest.raises(
        SimulationBuildSlotError, match="recovered bundle evidence is not successful"
    ):
        group.bind_authenticated_bundle(evidence)

    assert group._build_process is None
    assert group._build is None


def test_shared_build_is_recovered_by_a_fresh_executor_and_scoped_per_invocation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest = _manifest_for(("alpha", "beta"))
    project, build_root = _project_with_build(tmp_path)
    store = SimulatorBundleStore(tmp_path / "record")
    publish_record(store.root, manifest, tmp_path)
    items = manifest.document["work_items"]
    counters = {"compile": 0, "durable_reuse": 0, "launch": 0}
    launched: list[Path] = []

    first = _executor(build_root, counters, launched_bundles=launched).execute(
        _request(store, manifest, items[0], project, invocation=1)
    )
    recovered_reads: list[Path] = []
    real_open = Path.open

    def spy_open(self: Path, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        if "r" in mode and "w" not in mode and "a" not in mode and "x" not in mode:
            recovered_reads.append(self.resolve())
        return real_open(self, mode, *args, **kwargs)

    with monkeypatch.context() as scoped:
        scoped.setattr(Path, "open", spy_open)
        recovering = _executor(build_root, counters, launched_bundles=launched)
        second = recovering.execute(_request(store, manifest, items[1], project, invocation=1))
    third = _executor(build_root, counters, launched_bundles=launched).execute(
        _request(store, manifest, items[0], project, invocation=2)
    )

    assert counters == {"compile": 2, "durable_reuse": 1, "launch": 3}
    assert first.document["build_result"]["sha256"] == second.document["build_result"]["sha256"]
    assert third.document["build_result"]["sha256"] != first.document["build_result"]["sha256"]
    assert len(tuple(store.root.glob("build-variants/*/attempts/*/build-result.json"))) == 2
    # The recovered bundle is the one launched: second runs the first's, not a rebuild.
    assert launched[0] == launched[1] != launched[2]
    assert recovered_reads.count((launched[0] / "simv").resolve()) == 1
    for result, bundle in zip((first, second, third), launched, strict=True):
        assert (bundle / "build-result.json").is_file()
        assert result.document["build_result"]["path"].endswith("build-result.json")
        verification = result.document["bundle_verification"]
        assert set(verification.keys()) == {
            "bundle_manifest_sha256",
            "pre_launch_sha256",
            "post_exit_sha256",
            "verified_after_exit",
        }
        assert verification["pre_launch_sha256"] == verification["post_exit_sha256"]
        assert verification["verified_after_exit"] is True
    mutate_bundle_directory(launched[0], "changed_artifact")
    with pytest.raises(SimulationRecordIntegrityError, match="bundle artifact changed"):
        recovering.execute(_request(store, manifest, items[1], project, invocation=1))


def _bundle_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    names: tuple[str, ...] = ("alpha",),
    observe_hooks: bool = False,
    **executor_options: Any,
) -> tuple[Path, dict[str, int], list[Path], Any]:
    """Prepare one record run; return its invocation, counters, launches and a run callable."""
    manifest = _manifest_for(names, access="immutable")
    plan = create_simulation_record_plan(manifest)
    project, build_root = _project_with_build(tmp_path)
    counters = {"compile": 0, "durable_reuse": 0, "launch": 0}
    launched: list[Path] = []
    hooks: list[dict[str, object]] = []
    if observe_hooks:
        monkeypatch.setattr(
            record_executor, "run_pre_sim_commands", lambda *_args, **kwargs: hooks.append(kwargs)
        )
        monkeypatch.setattr(record_executor, "simulation_target_environment", lambda _h: {})
    monkeypatch.setattr(
        record_executor.TargetCatalog,
        "build",
        lambda _root: SimpleNamespace(select=lambda *_args, **_kwargs: _handle(project)),
    )
    invocation = tmp_path / "reports" / "000001"
    invocation.mkdir(parents=True)
    executor = _executor(build_root, counters, launched_bundles=launched, **executor_options)

    def run() -> object:
        return SimulationRecord(executor).run(
            NewSimulationRecordRunRequest(
                plan,
                project,
                invocation.parent,
                SimulationRecordPolicy(),
                invocation,
                _admission(),
            )
        )

    run.hooks = hooks  # type: ignore[attr-defined]
    return invocation, counters, launched, run


def _bundle_directories(invocation: Path) -> list[Path]:
    from booley.flows.sim.record.bundle_store import SimulatorBundleStore

    store = SimulatorBundleStore(invocation / "targets/sim/record")
    return sorted(store.root.glob("build-variants/*/attempts/*"))


def test_shared_bundle_stores_the_simulator_once_and_every_attempt_launches_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    invocation, counters, launched, run = _bundle_run(
        tmp_path, monkeypatch, names=("alpha", "beta", "gamma"), observe_hooks=True
    )
    read_opens: list[Path] = []
    real_open = Path.open

    def spy_open(self: Path, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        if "r" in mode and "w" not in mode and "a" not in mode and "x" not in mode:
            read_opens.append(self.resolve())
        return real_open(self, mode, *args, **kwargs)

    with monkeypatch.context() as spy:
        spy.setattr(Path, "open", spy_open)
        assert run().complete is True  # type: ignore[attr-defined]

    store = SimulatorBundleStore(invocation / "targets/sim/record")
    (bundle,) = _bundle_directories(invocation)
    assert read_opens.count((bundle / "simv").resolve()) == 1
    assert counters == {"compile": 1, "durable_reuse": 0, "launch": 3}
    assert launched == [bundle, bundle, bundle]
    copies = [
        path for path in store.root.rglob("*") if path.is_file() and path.read_bytes() == b"image"
    ]
    assert copies == [bundle / "simv"]
    assert not tuple(store.root.glob("work-items/*/attempts/*/snapshot"))
    # Immutable Pre-Sim Commands never receive the bundle: no build root is exposed.
    assert len(run.hooks) == 3  # type: ignore[attr-defined]
    for kwargs in run.hooks:  # type: ignore[attr-defined]
        assert kwargs["expose_build_root"] is False
        assert str(bundle) not in repr(kwargs)


@pytest.mark.parametrize("mutation", ["changed_artifact", "undeclared_entry", "before_launch"])
def test_bundle_mutation_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mutation: str
) -> None:
    """A changed bundle is refused during an attempt, and one changed before launch never launches."""
    before_launch = mutation == "before_launch"
    options: dict[str, Any] = {} if before_launch else {"mutate_bundle": mutation}

    def change_bundle_before_launch(boundary: str) -> None:
        if boundary == "after:runtime_inputs":
            mutate_bundle_directory(_bundle_directories(invocation)[0], "undeclared_entry")

    invocation, counters, _launched, run = _bundle_run(tmp_path, monkeypatch, **options)
    expected = "bundle artifact changed" if mutation == "changed_artifact" else "undeclared bundle"

    hook = change_bundle_before_launch if before_launch else None
    with inject_faults(hook), pytest.raises(SimulationRecordIntegrityError, match=expected):
        run()

    store = SimulatorBundleStore(invocation / "targets/sim/record")
    assert counters["launch"] == (0 if before_launch else 1)
    if not before_launch:
        assert recovery_of(store).pending == ()
        assert len(recovery_of(store).interrupted) == 1
    assert recovery_of(store).completed == ()


@pytest.mark.skipif(os.name == "nt", reason="Windows has no POSIX permission bits")
def test_ready_bundle_files_are_read_only_and_the_simulator_stays_executable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    invocation, _counters, _launched, run = _bundle_run(tmp_path, monkeypatch)
    assert run().complete is True  # type: ignore[attr-defined]

    (bundle,) = _bundle_directories(invocation)
    manifest = json.loads((bundle / "evidence/bundle.json").read_text(encoding="utf-8"))
    artifacts = manifest["artifacts"]
    assert {artifact["path"] for artifact in artifacts} == {"simv"}
    for artifact in artifacts:
        mode = (bundle / artifact["path"]).stat().st_mode
        assert not mode & (stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH)
        assert (mode & stat.S_IXUSR != 0) is (artifact["kind"] == "simulator_executable")
        if os.geteuid() != 0:
            with pytest.raises(PermissionError):
                (bundle / artifact["path"]).open("r+b")


def _ready_bundle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Run one shared record and return its bundle document, build result and directory."""
    from booley.flows.sim.record.codec import decode_bundle_build_result, decode_simulator_bundle

    invocation, _counters, _launched, run = _bundle_run(tmp_path, monkeypatch)
    assert run().complete is True  # type: ignore[attr-defined]
    (directory,) = _bundle_directories(invocation)
    bundle = decode_simulator_bundle((directory / "evidence/bundle.json").read_bytes())
    result = decode_bundle_build_result((directory / "build-result.json").read_bytes())
    return bundle, result, directory


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ("manifest", "bundle manifest changed"),
        ("evidence", "bundle evidence changed"),
        ("missing", "bundle artifact is unavailable"),
        ("stray_directory", "undeclared bundle entry"),
        ("stray_in_evidence", "undeclared bundle entry"),
        ("stray_link", "undeclared bundle entry"),
        ("hard_link", "another hard link"),
        ("unreadable_digest", "unreadable"),
        ("unreadable_scandir", "unreadable"),
    ],
)
def test_in_place_verification_refuses_every_change_to_the_bundle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str, message: str
) -> None:
    from booley.flows.sim.record import bundle as bundle_module
    from tests.conftest import require_symlinks, symlink_or_skip

    bundle, result, directory = _ready_bundle(tmp_path, monkeypatch)
    verify = bundle_module.verify_bundle_in_place
    # An untouched bundle verifies to its recorded inventory.
    assert verify(bundle, result, directory) == bundle.document["inventory_sha256"]

    def unreadable(*_args: object, **_kwargs: object) -> Any:
        raise PermissionError("denied")

    if change == "stray_link":
        require_symlinks(tmp_path)
        symlink_or_skip(directory / "stray", directory / "simv")
    elif change == "stray_directory":
        (directory / "stray").mkdir()
    elif change == "stray_in_evidence":
        (directory / "evidence" / "stray.json").write_bytes(b"{}")
    elif change == "missing":
        (directory / "simv").unlink()
    elif change == "hard_link":
        os.link(directory / "simv", tmp_path / "alias")
    elif change == "unreadable_digest":
        monkeypatch.setattr(bundle_module, "stream_digest", unreadable)
    elif change == "unreadable_scandir":
        monkeypatch.setattr(os, "scandir", unreadable)
    else:
        name = "bundle.json" if change == "manifest" else "build-execution.json"
        (directory / "evidence" / name).write_bytes(b"changed")

    with pytest.raises(SimulationRecordIntegrityError, match=message):
        verify(bundle, result, directory)


def _write_readonly(path: Path, data: bytes) -> None:
    mode = path.stat().st_mode
    path.chmod(mode | stat.S_IWRITE)
    path.write_bytes(data)
    path.chmod(mode)


def test_warm_bundle_cache_refuses_mutations_and_rehashes_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from booley.flows.sim.record.bundle import BundleVerificationCache, verify_bundle_in_place

    bundle, result, directory = _ready_bundle(tmp_path, monkeypatch)
    cache = BundleVerificationCache()
    read_opens: list[Path] = []
    real_open = Path.open

    def spy_open(self: Path, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        if "r" in mode and "w" not in mode and "a" not in mode and "x" not in mode:
            read_opens.append(self.resolve())
        return real_open(self, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", spy_open)
    expected = bundle.document["inventory_sha256"]
    assert verify_bundle_in_place(bundle, result, directory, cache) == expected
    assert verify_bundle_in_place(bundle, result, directory, cache) == expected
    simv = (directory / "simv").resolve()
    manifest_path = (directory / "evidence/bundle.json").resolve()
    evidence_path = (directory / "evidence/build-execution.json").resolve()
    assert read_opens.count(simv) == 1
    assert read_opens.count(manifest_path) == 2
    assert read_opens.count(evidence_path) == 2

    alias = tmp_path / "simv-alias"
    os.link(simv, alias)
    try:
        with pytest.raises(SimulationRecordIntegrityError, match="another hard link"):
            verify_bundle_in_place(bundle, result, directory, cache)
    finally:
        alias.unlink()

    original = simv.read_bytes()
    _write_readonly(simv, b"imXge")
    with pytest.raises(SimulationRecordIntegrityError, match="bundle artifact changed"):
        verify_bundle_in_place(bundle, result, directory, cache)
    _write_readonly(simv, original)
    assert verify_bundle_in_place(bundle, result, directory, cache) == expected

    stray = directory / "stray.txt"
    stray.write_bytes(b"extra")
    with pytest.raises(SimulationRecordIntegrityError, match="undeclared bundle entry"):
        verify_bundle_in_place(bundle, result, directory, cache)
    stray.unlink()

    manifest_path.write_bytes(b"changed")
    with pytest.raises(SimulationRecordIntegrityError, match="bundle manifest changed"):
        verify_bundle_in_place(bundle, result, directory, cache)


def test_forty_test_runs_configure_their_shared_build_once(tmp_path: Path, monkeypatch) -> None:
    """Every lane after the first launches from the retained preparation (#4843)."""
    names = [f"t{index:02d}" for index in range(40)]

    run = run_simulation_record_sim(tmp_path, monkeypatch, {"sim": names}, PASS_PROCESS)

    assert run.result.exit_code == 0, run.result.outcome.report_text
    assert run.launched == [("sim", (name,)) for name in names]
    # 40 disclosure preparations from planning (one per work item), then one build.
    assert run.configures == 41


def test_resume_configures_its_recovered_shared_build_once(tmp_path: Path, monkeypatch) -> None:
    """A build recovered from disk is configured by the first lane that needs it only."""
    for module in ("flow", "record.resume"):
        monkeypatch.setattr(f"booley.flows.sim.{module}.git_full_sha", lambda *_a: "a" * 40)

    def interrupt_at_t1(launch: Launch) -> SubprocessResult:
        if launch.tests == ("t1",):
            raise KeyboardInterrupt("interrupted at t1")
        return PASS_PROCESS

    targets = {"sim": ["t0", "t1", "t2", "t3"]}
    flow = SimulateFlow()
    with pytest.raises(KeyboardInterrupt, match="interrupted at t1"):
        run_simulation_record_sim(tmp_path, monkeypatch, targets, interrupt_at_t1, flow=flow)
    (manifest,) = (tmp_path / "reports").rglob("simulation.json")

    resumed = run_simulation_record_sim(
        tmp_path, monkeypatch, targets, PASS_PROCESS, flow=flow, resume_from=manifest
    )

    assert resumed.result.exit_code == 0, resumed.result.outcome.report_text
    assert resumed.launched == [("sim", (name,)) for name in ("t1", "t2", "t3")]
    # Resume re-plans one disclosure per group (4), then configures the recovered build once.
    assert resumed.configures == 5


def _assert_coverage_reference_layout(
    target_dir: Path, work_item_id: str, attempt_id: str, attempt_dir: Path
) -> None:
    target_identity = "acme:demo:counter:1.0#sim_counter"
    coverage_record = decode_document(_valid_document(), DurableTargetIdentity(target_identity))
    nested = publish_coverage_record(
        attempt_dir / "coverage-record", coverage_record
    ).coverage_record
    assert nested.relative_to(target_dir).parts == (
        "record",
        "work-items",
        "0001-0123456789abcdef",
        "attempts",
        f"0001-{attempt_id}",
        "coverage-record",
        "coverage.json",
    )
    reference = build_coverage_record_reference(
        simulation_record_id="12345678-1234-4234-9234-123456789abc",
        simulation_manifest_sha256="sha256:" + "a" * 64,
        target_identity=target_identity,
        target_selector="sim_counter",
        origin_invocation_id=12,
        producer_invocation_id=19,
        simulation_work_item_id=work_item_id,
        simulation_attempt_id=attempt_id,
        origin_target_directory=target_dir,
        coverage_record_path=nested,
    )
    ref_path = target_dir / "coverage.json"
    publish_coverage_record_reference(ref_path, reference)
    with open_coverage_record_reference_query(ref_path) as resolved:
        assert resolved.coverage_record_path.resolve() == nested.resolve()


def _assert_pre_sim_sidecars_without_manifest(
    store: Any, attempt_dir: Path, attempt_id: str
) -> None:
    callbacks: list[str] = []
    first = store.publish_pre_sim_evidence(
        attempt_dir, 2, b'{"ordinal":2}\n', on_published=lambda: callbacks.append("second")
    )
    second = store.publish_pre_sim_evidence(attempt_dir, 1, b'{"ordinal":1}\n')
    assert callbacks == ["second"]
    assert first.name == "0002.json" and second.name == "0001.json"
    with pytest.raises(FileExistsError):
        store.publish_pre_sim_evidence(attempt_dir, 1, b'{"ordinal":1}\n')
    with pytest.raises(SimulationRecordIntegrityError, match="exceeds byte limit"):
        store.publish_pre_sim_evidence(attempt_dir, 3, b"x" * (MANIFEST_MAX_BYTES + 1))
    refs = store.pre_sim_references(attempt_dir)
    assert [ref["path"] for ref in refs] == ["pre-sim/0001.json", "pre-sim/0002.json"]
    assert [ref["owner"] for ref in refs] == [attempt_id, attempt_id]


def _assert_invalid_identities_refused(store: Any, work_item_id: str) -> None:
    for bad_item in (123, "bad", "item:0000:../escape", "item:0000:not-hex-digest!!"):
        with pytest.raises(SimulationRecordIntegrityError):
            store.work_item_directory(bad_item)
    for bad_attempt in (123, "", " padded", "a/b", "a\\b", "a\x00b"):
        with pytest.raises(SimulationRecordIntegrityError):
            store.allocate_attempt_directory(work_item_id, bad_attempt)


def test_bundle_store_manifest_free_root_lock_and_attempt_layout(tmp_path: Path) -> None:
    from booley.flows.sim.record.bundle_store import SimulatorBundleStore, require_safe_parents

    target_dir = tmp_path / "targets" / "sim_counter"
    record_root = target_dir / "record"
    store = SimulatorBundleStore(record_root)
    with (
        pytest.raises(SimulationRecordIntegrityError, match="directory disappeared"),
        store.mutation_lock(),
    ):
        pytest.fail("lock must not open a missing record root")
    assert not record_root.exists()

    assert store.ensure_root() == record_root.absolute()
    assert store.ensure_root() == record_root.absolute()
    assert not (record_root / "manifest.json").exists()

    file_root = tmp_path / "file-root"
    file_root.write_bytes(b"not-a-dir")
    with pytest.raises(SimulationRecordIntegrityError, match="not a directory"):
        SimulatorBundleStore(file_root).ensure_root()

    target_staged = target_dir / ".report.json.0123456789abcdef.tmp"
    record_staged = record_root / ".summary.json.tmp"
    target_staged.write_bytes(b"staged")
    record_staged.write_bytes(b"staged")
    with store.mutation_lock():
        assert not target_staged.exists() and not record_staged.exists()
        with pytest.raises(LockContentionError), store.mutation_lock():
            pytest.fail("concurrent lock must be rejected")

    work_item_id = "item:0000:0123456789abcdef"
    attempt_id = "87654321-4321-4432-a234-cba987654321"
    ordinal, attempt_dir = store.allocate_attempt_directory(work_item_id, attempt_id)
    assert ordinal == 1 and not (record_root / "manifest.json").exists()
    _assert_coverage_reference_layout(target_dir, work_item_id, attempt_id, attempt_dir)
    _assert_pre_sim_sidecars_without_manifest(store, attempt_dir, attempt_id)
    _assert_invalid_identities_refused(store, work_item_id)

    with pytest.raises(SimulationRecordIntegrityError, match="escapes store"):
        require_safe_parents(record_root / ".." / "escape", record_root)
    with pytest.raises(SimulationRecordIntegrityError, match="escapes store"):
        store.publish_pre_sim_evidence(record_root / ".." / "escape", 1, b"{}")


def test_bundle_store_refuses_symlinked_paths(tmp_path: Path) -> None:
    from booley.flows.sim.record.bundle_store import SimulatorBundleStore, attempt_directories

    real_parent = tmp_path / "real-parent"
    real_parent.mkdir()
    link_parent = tmp_path / "link-parent"
    symlink_or_skip(link_parent, real_parent, target_is_directory=True)
    with pytest.raises(SimulationRecordIntegrityError, match="contains a link"):
        SimulatorBundleStore(link_parent / "record").ensure_root()

    dangling_attempts = tmp_path / "dangling-attempts"
    symlink_or_skip(dangling_attempts, tmp_path / "missing-target", target_is_directory=True)
    with pytest.raises(SimulationRecordIntegrityError, match="invalid attempts directory"):
        attempt_directories(dangling_attempts)

    variant_id = "variant:" + "a" * 64
    link_root = tmp_path / "link-variants" / "record"
    link_store = SimulatorBundleStore(link_root)
    link_store.ensure_root()
    symlink_or_skip(link_root / "build-variants", real_parent, target_is_directory=True)
    with pytest.raises(SimulationRecordIntegrityError, match="contains a link"):
        link_store.recover_shared_build(variant_id, 1)

    dangling_store = SimulatorBundleStore(tmp_path / "dangling-files" / "record")
    dangling_store.ensure_root()
    _, attempt_dir = dangling_store.allocate_build_attempt_directory(variant_id, "attempt-1")
    symlink_or_skip(attempt_dir / "build-attempt.json", tmp_path / "missing-attempt.json")
    with pytest.raises(SimulationRecordIntegrityError):
        dangling_store.recover_shared_build(variant_id, 1)

    src_dangling = tmp_path / "src-dangling"
    src_dangling.mkdir()
    completed = _completed(src_dangling)
    attempt_raw = (completed.build_dir / "build-attempt.json").read_bytes()
    dangling_result_store = SimulatorBundleStore(tmp_path / "dangling-result" / "record")
    dangling_result_store.ensure_root()
    _, res_dir = dangling_result_store.allocate_build_attempt_directory(variant_id, "attempt-2")
    dangling_result_store.publish_build_attempt(res_dir, decode_bundle_build_attempt(attempt_raw))
    symlink_or_skip(res_dir / "build-result.json", tmp_path / "missing-result.json")
    with pytest.raises(SimulationRecordIntegrityError):
        dangling_result_store.recover_shared_build(variant_id, 1)


def _copy_ready_build_into_bundle_store(
    source_build_dir: Path, store: Any, variant_id: str, attempt_id: str
) -> tuple[Path, dict[str, Any]]:
    ordinal, directory = store.allocate_build_attempt_directory(variant_id, attempt_id)
    assert ordinal == 1
    attempt_doc = decode_bundle_build_attempt(
        (source_build_dir / "build-attempt.json").read_bytes()
    )
    bundle_doc = decode_simulator_bundle((source_build_dir / "evidence/bundle.json").read_bytes())
    result_doc = decode_bundle_build_result((source_build_dir / "build-result.json").read_bytes())
    for artifact in bundle_doc.document["artifacts"]:
        rel = Path(artifact["path"])
        dest = directory / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source_build_dir / rel, dest)
    (directory / "evidence").mkdir(exist_ok=True)
    (directory / "evidence" / "build-execution.json").write_bytes(
        (source_build_dir / "evidence" / "build-execution.json").read_bytes()
    )
    store.publish_build_attempt(directory, attempt_doc)
    store.publish_bundle_manifest(directory, bundle_doc)
    store.publish_build_result(directory, result_doc)
    return directory, json.loads((source_build_dir / "build-result.json").read_bytes())


def _assert_non_ready_and_escaping_shared_builds(
    tmp_path: Path,
    source_build_dir: Path,
    directory: Path,
    result_json: dict[str, Any],
    variant_id: str,
    attempt_id: str,
) -> None:
    from booley.flows.sim.record.bundle_store import SimulatorBundleStore

    for state, expect_none in (("infrastructure_error", True), ("design_failure", False)):
        sub_store = SimulatorBundleStore(tmp_path / state / "record")
        sub_store.ensure_root()
        _, sub_dir = sub_store.allocate_build_attempt_directory(variant_id, attempt_id)
        sub_store.publish_build_attempt(
            sub_dir,
            decode_bundle_build_attempt((source_build_dir / "build-attempt.json").read_bytes()),
        )
        mutated = json.loads(json.dumps(result_json))
        mutated["state"] = state
        mutated["bundle"] = None
        mutated["observation"] = {
            "kind": "build_failure",
            "category": "infrastructure" if state == "infrastructure_error" else "design",
            "message": "failed",
        }
        (sub_dir / "build-result.json").write_bytes(canonical_json_bytes(mutated))
        got = sub_store.recover_shared_build(variant_id, 1)
        assert got is None if expect_none else (got is not None and got.bundle is None)

    for field in ("bundle", "evidence"):
        esc_store = SimulatorBundleStore(tmp_path / f"esc-{field}" / "record")
        esc_store.ensure_root()
        esc_dir, esc_result = _copy_ready_build_into_bundle_store(
            source_build_dir, esc_store, variant_id, attempt_id
        )
        src_name = "build-execution.json" if field == "evidence" else "bundle.json"
        (esc_dir.parent / "escaped.json").write_bytes(
            (directory / "evidence" / src_name).read_bytes()
        )
        if field == "bundle":
            esc_result["bundle"]["manifest_path"] = "../escaped.json"
        else:
            esc_result["evidence"][0]["path"] = "../escaped.json"
        (esc_dir / "build-result.json").write_bytes(canonical_json_bytes(esc_result))
        with pytest.raises(SimulationRecordIntegrityError):
            esc_store.recover_shared_build(variant_id, 1)


def _assert_large_bundle_and_invalid_state_recovery(
    tmp_path: Path,
    source_build_dir: Path,
    result_json: dict[str, Any],
    variant_id: str,
    attempt_id: str,
) -> None:
    from booley.flows.sim.record.bundle_store import SimulatorBundleStore
    from booley.flows.sim.record.codec import RECORD_MAX_BYTES
    from booley.flows.sim.record.model import SimulatorBundle

    bad_state_store = SimulatorBundleStore(tmp_path / "bad-state" / "record")
    bad_state_store.ensure_root()
    bad_dir, bad_result = _copy_ready_build_into_bundle_store(
        source_build_dir, bad_state_store, variant_id, attempt_id
    )
    bad_result["state"] = "corrupt"
    (bad_dir / "build-result.json").write_bytes(canonical_json_bytes(bad_result))
    with pytest.raises(SimulationRecordIntegrityError, match="unexpected shared build state"):
        bad_state_store.recover_shared_build(variant_id, 1)

    large_store = SimulatorBundleStore(tmp_path / "large-bundle" / "record")
    large_store.ensure_root()
    _, large_dir = large_store.allocate_build_attempt_directory(variant_id, attempt_id)
    large_store.publish_build_attempt(
        large_dir,
        decode_bundle_build_attempt((source_build_dir / "build-attempt.json").read_bytes()),
    )
    (large_dir / "evidence").mkdir(exist_ok=True)
    (large_dir / "evidence" / "build-execution.json").write_bytes(
        (source_build_dir / "evidence" / "build-execution.json").read_bytes()
    )
    bundle_dict = json.loads((source_build_dir / "evidence/bundle.json").read_bytes())
    bundle_dict["padding"] = "x" * (RECORD_MAX_BYTES + 1024)
    large_store.publish_bundle_manifest(large_dir, SimulatorBundle(bundle_dict))
    large_store.publish_build_result(
        large_dir, decode_bundle_build_result(canonical_json_bytes(result_json))
    )
    recovered = large_store.recover_shared_build(variant_id, 1)
    assert recovered is not None and recovered.bundle is not None


def test_bundle_store_shared_build_persistence_and_recovery_without_manifest(
    tmp_path: Path,
) -> None:
    from booley.flows.sim.record.bundle_store import SharedBuildRecovery, SimulatorBundleStore

    source_root = tmp_path / "source"
    source_root.mkdir()
    completed = _completed(source_root)
    attempt_raw = _read(completed.build_dir / "build-attempt.json")
    variant_id = attempt_raw["build_variant_id"]
    attempt_id = attempt_raw["build_attempt_id"]

    fresh_root = tmp_path / "fresh" / "targets" / "sim" / "record"
    store = SimulatorBundleStore(fresh_root)
    store.ensure_root()
    directory, result_json = _copy_ready_build_into_bundle_store(
        completed.build_dir, store, variant_id, attempt_id
    )
    assert not (fresh_root / "manifest.json").exists()

    recovered = store.recover_shared_build(variant_id, 1)
    assert isinstance(recovered, SharedBuildRecovery)
    assert recovered.directory == directory
    assert recovered.bundle is not None and recovered.build_execution is not None
    assert (
        verify_bundle_in_place(recovered.bundle, recovered.result, recovered.directory)
        == recovered.bundle.document["inventory_sha256"]
    )
    assert store.recover_shared_build(variant_id, 99) is None
    _assert_non_ready_and_escaping_shared_builds(
        tmp_path, completed.build_dir, directory, result_json, variant_id, attempt_id
    )
    _assert_large_bundle_and_invalid_state_recovery(
        tmp_path, completed.build_dir, result_json, variant_id, attempt_id
    )


def _assert_coverage_cross_invocation_recovery(tmp_path: Path):
    from booley.flows.sim.record.coverage_execution import CoverageAggregateExecutor
    from tests.flows.sim.test_coverage_transaction import NativeExecution
    from tests.flows.sim.test_simulation_record_cocotb_coverage_items import (
        _coverage_simulation_record_plan,
    )

    cov_root = tmp_path / "cov"
    cov_root.mkdir()
    cov_plan, cov_target = _coverage_simulation_record_plan(cov_root, kind="coverage_test_run")

    class _StopOnSecond(NativeExecution):
        def run(self, req):
            if self.runs:
                raise KeyboardInterrupt("stop after first Test Run")
            return super().run(req)

    first_native = _StopOnSecond()
    cov_exec_1 = CoverageAggregateExecutor(
        plans={cov_target.handle.identity: cov_target}, execution_factory=lambda *_a: first_native
    )
    inv1 = cov_root / "reports/1"
    inv1.mkdir(parents=True)
    cov_req_1 = NewSimulationRecordRunRequest(
        cov_plan, cov_root, inv1.parent, SimulationRecordPolicy(), inv1, _admission()
    )
    with pytest.raises(KeyboardInterrupt):
        SimulationRecord(cov_exec_1).run(cov_req_1)
    assert first_native.builds == 1 and len(first_native.runs) == 1

    resumed_native = NativeExecution()
    cov_exec_2 = CoverageAggregateExecutor(
        plans={cov_target.handle.identity: cov_target},
        execution_factory=lambda *_a: resumed_native,
    )
    inv2 = cov_root / "reports/2"
    inv2.mkdir(parents=True)
    cov_store = SimulatorBundleStore(inv1 / "targets/sim_0/record")
    cov_req_2 = NewSimulationRecordRunRequest(
        cov_plan,
        cov_root,
        inv1.parent,
        SimulationRecordPolicy(),
        inv2,
        _admission(),
        record_directory=cov_store.root,
    )
    cov_outcome = SimulationRecord(cov_exec_2).run(cov_req_2)
    assert cov_outcome.complete is True
    assert resumed_native.builds == 0 and len(resumed_native.runs) == 1
    return cov_exec_2


def _gated_shared_executor(build_root: Path, handle, entered, release, compile_count, launches):
    from contextlib import contextmanager

    from tests.time_budget import hang_guard_s

    base_exec = _shared_executor(build_root, "ok", handle, launches, compile_count, [])
    orig_factory = base_exec._execution_factory

    def _gated_factory(options):
        exec_obj = orig_factory(options)
        orig_group = exec_obj.ordinary_group

        @contextmanager
        def _group(*args, **kwargs):
            with orig_group(*args, **kwargs) as group:
                orig_compile = group.compile

                def _compile():
                    entered.set()
                    assert release.wait(timeout=hang_guard_s())
                    return orig_compile()

                group.compile = _compile
                yield group

        exec_obj.ordinary_group = _group
        return exec_obj

    base_exec._execution_factory = _gated_factory
    return base_exec


def _lane_request(manifest, item, project, store, handle, inv_id: int):
    from booley.flows.sim.record.coordinator import WorkExecutionRequest

    aid = str(uuid.uuid4())
    ordinal, adir = store.allocate_attempt_directory(item["work_item_id"], aid)
    return WorkExecutionRequest(
        manifest=manifest,
        work_item=item,
        project_root=project,
        bundle_store=store,
        policy=SimulationRecordPolicy(),
        attempt_id=aid,
        attempt_ordinal=ordinal,
        attempt_directory=adir,
        admission=_admission(),
        producer_invocation_id=inv_id,
        target_handle=handle,
    )


def _install_settle_signal(base_exec):
    import threading

    entering, in_settle = threading.Event(), threading.Event()
    orig_settle = base_exec._shared.settle

    def _observed_settle(*args, **kwargs):
        if entering.is_set():
            in_settle.set()
        return orig_settle(*args, **kwargs)

    base_exec._shared.settle = _observed_settle  # type: ignore[method-assign]
    return entering, in_settle


def _run_concurrent_hdl_lanes(tmp_path: Path):
    import threading

    from tests.time_budget import hang_guard_s

    hdl_root = tmp_path / "hdl"
    hdl_root.mkdir()
    project, build_root = _project_with_build(hdl_root)
    (build_root / "input.bin").write_bytes(b"data")
    handle, manifest = _handle(project), _two_item_manifest()
    store = SimulatorBundleStore(hdl_root / "reports/1/targets/sim/record")
    store.ensure_root()
    entered, release = threading.Event(), threading.Event()
    compile_count, launches = [0], []
    base_exec = _gated_shared_executor(
        build_root, handle, entered, release, compile_count, launches
    )
    t1_entering, t1_in_settle = _install_settle_signal(base_exec)
    items, results, errors = manifest.document["work_items"], [], []

    def _run_lane(idx: int, inv_id: int) -> None:
        try:
            req = _lane_request(manifest, items[idx], project, store, handle, inv_id)
            if idx == 1:
                t1_entering.set()
            results.append(base_exec.execute(req))
        except BaseException as exc:  # noqa: BLE001 — capture thread failures for main thread assert
            errors.append(exc)
            entered.set()
            t1_in_settle.set()

    t0, t1 = (
        threading.Thread(target=_run_lane, args=(0, 1)),
        threading.Thread(target=_run_lane, args=(1, 1)),
    )
    t0.start()
    try:
        assert entered.wait(timeout=hang_guard_s())
        t1.start()
        assert t1_in_settle.wait(timeout=hang_guard_s())
    finally:
        release.set()
        t0.join(timeout=hang_guard_s())
        if t1.ident is not None:
            t1.join(timeout=hang_guard_s())
    assert (
        not t0.is_alive()
        and not t1.is_alive()
        and not errors
        and len(results) == 2
        and compile_count == [1]
        and len(launches) == 2
        and results[0].document["bundle_id"] == results[1].document["bundle_id"]
    ), errors
    _run_lane(0, 2)
    assert not errors and compile_count == [2]
    return base_exec


def test_both_executors_use_one_shared_build_memo_and_concurrent_hdl_lanes_build_once(
    tmp_path: Path,
) -> None:
    _assert_coverage_cross_invocation_recovery(tmp_path)
    _run_concurrent_hdl_lanes(tmp_path)
