"""Shared builders and fakes for the Simulation Record suites: its executor, execution, sizing,
admission endpoint and record publication.
"""

from __future__ import annotations

import copy
import hashlib
import itertools
import json
import os
import shutil
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from booley.flows import endpoint_admission
from booley.flows.endpoint_admission import AdmissionContext, _Claim
from booley.flows.sim.build_session import TargetCompileSurface
from booley.flows.sim.config import own_run_cwd
from booley.flows.sim.coverage_invocation import (
    CoverageInvocationRequest,
    prepare_coverage_invocation,
)
from booley.flows.sim.execution.contract import (
    SimulationArtifactEvidence,
    SimulationPreview,
    SimulationTargetOutcome,
    SimulationTestOutcome,
)
from booley.flows.sim.execution.record_executor import SimulationRecordExecutor
from booley.flows.sim.record import (
    CheckpointRecovery,
    SimulationCheckpointWriter,
    recover_simulation_checkpoint,
)
from booley.flows.sim.record import capacity as simulation_record_capacity
from booley.flows.sim.record.bundle_store import SimulatorBundleStore
from booley.flows.sim.record.child_protocol import ChildExecutionRegistry
from booley.flows.sim.record.codec import (
    RESULT_SCHEMA,
    canonical_json_bytes,
    decode_bundle_build_attempt,
    decode_bundle_build_result,
    encode_simulation_record_document,
)
from booley.flows.sim.record.coordinator import (
    NewSimulationRecordRunRequest,
    SimulationRecord,
    SimulationRecordOutcome,
    SimulationRecordPolicy,
    SimulationRecordRecoveryStatus,
    WorkExecutionRequest,
)
from booley.flows.sim.record.coverage_execution import CoverageAggregateExecutor
from booley.flows.sim.record.flow_planning import plan_coarse_simulation_record
from booley.flows.sim.record.model import (
    SimulationAttempt,
    SimulationRecordManifest,
    SimulationRecordTarget,
    SimulationResult,
    create_simulation_record_plan,
    simulation_status_from_observations,
)
from booley.flows.sim.record.planning import PLAN_FIELDS, finalize_manifest, manifest_digest
from booley.flows.sim.record.scheduler import ScheduledAttempt
from booley.flows.sim.verilator_coverage import SimulationBuildResult
from booley.flows.test_runs import TestRun, build_test_run, discovered_test_run
from booley.runtime.execution_records import ExecutionId
from booley.runtime.job_slots import CLASS_MEMORY, MemoryClaim, SlotStore, SlotToken
from booley.targets.catalog import TargetCatalog
from booley.targets.domain import TargetHandle, TargetInput, TargetInspection
from tests.booley_checkouts_support import commit_all, init_repo
from tests.flows.sim.leased_session import FAKE_GENERATION
from tests.flows.sim.test_coverage_invocation import project
from tests.flows.sim.test_coverage_transaction import NativeExecution
from tests.flows.sim.test_simulation_record_manifest_codec import (
    _TARGET_TESTS,
    _manifest,
    _selection_test_runs,
    _sha,
)
from tests.time_budget import hang_guard_s


def publish_record(
    directory: Path, manifest: SimulationRecordManifest, project_root: Path
) -> SimulatorBundleStore:
    """Publish a record as a run does: its root, then the checkpoint holding *manifest*."""
    store = SimulatorBundleStore(directory)
    store.ensure_root()
    SimulationCheckpointWriter.open(
        store.root.parent, manifest, checkout_root=project_root
    ).publish_initial()
    return store


def recovery_of(store: SimulatorBundleStore) -> CheckpointRecovery:
    """What ``simulation.json`` says about each work item of *store*'s record."""
    return recover_simulation_checkpoint(store.root.parent / "simulation.json")


def committed_results(store: SimulatorBundleStore) -> dict[str, Mapping[str, Any]]:
    """The results ``simulation.json`` holds for *store*'s record, by work item."""
    return {
        item.work_item_id: cast(Mapping[str, Any], item.result)
        for item in recovery_of(store).items
        if item.state == "complete" and item.result is not None
    }


def recorded_manifest(store: SimulatorBundleStore) -> SimulationRecordManifest:
    """The manifest ``simulation.json`` holds for *store*'s record."""
    return recovery_of(store).plan


def handed_results(monkeypatch: pytest.MonkeyPatch) -> list[SimulationResult]:
    """Collect each full result the coordinator hands the checkpoint.

    The checkpoint omits ``build_result``, ``bundle_verification`` and ``runtime_inputs``,
    so tests of those read the in-memory result.
    """
    handed: list[SimulationResult] = []
    record_result = SimulationCheckpointWriter.record_result

    def collect(writer: SimulationCheckpointWriter, work_item_id: str, result: SimulationResult):
        record_result(writer, work_item_id, result)
        handed.append(result)

    monkeypatch.setattr(SimulationCheckpointWriter, "record_result", collect)
    return handed


def announced_attempts(monkeypatch: pytest.MonkeyPatch) -> list[Mapping[str, Any]]:
    """Collect each attempt the executor announces to the checkpoint.

    ``simulation.json`` keeps only the attempt of an unfinished work item.
    """
    announced: list[Mapping[str, Any]] = []
    record_active_attempt = SimulationCheckpointWriter.record_active_attempt

    def collect(writer: SimulationCheckpointWriter, attempt: SimulationAttempt) -> None:
        record_active_attempt(writer, attempt)
        announced.append(attempt.document)

    monkeypatch.setattr(SimulationCheckpointWriter, "record_active_attempt", collect)
    return announced


def _recovery_status(
    tmp_path: Path, manifest_sha256: str = "sha256:" + "1" * 64
) -> SimulationRecordRecoveryStatus:
    return SimulationRecordRecoveryStatus(tmp_path / "manifest.json", manifest_sha256, (), (), ())


@dataclass(frozen=True)
class _RecordedSimulationRecord:
    """A current-schema manifest written under a test root, one work item per Test Run."""

    manifest_path: Path
    manifest: SimulationRecordManifest

    @property
    def digest(self) -> str:
        """The digest the outcome's recovery names the recorded manifest by."""
        return manifest_digest(self.manifest)

    def fact(
        self, run: TestRun, *, discovered: str | None = None, **members: object
    ) -> dict[str, object]:
        """*members* as a v2 observation fact of *run*, as the manifest recorded it.

        Sets ``work_item_id`` (the item recording *run*), ``test_run`` and
        ``test_run_fingerprint`` over *members* (plus ``target`` for a *discovered*
        fact, which the report reads to name the discovered Test Run). *discovered* names a Test an
        unfiltered batch of the unnamed *run* found: the fact's ``test`` is that
        name and its Test Run is production ``discovered_test_run``'s. The
        caller's ``test`` member is otherwise kept as given.
        """
        (item,) = (
            item
            for item in cast(Sequence[Mapping[str, Any]], self.manifest.document["work_items"])
            if any(doc["name"] == run.name for doc in item["test_runs"])
        )
        selector = cast(Mapping[str, Any], item["target"])["selector"]
        observed = (
            run if discovered is None else discovered_test_run(discovered, run, target=selector)
        )
        stamped: dict[str, object] = {
            "work_item_id": item["work_item_id"],
            "test_run": observed.name,
            "test_run_fingerprint": observed.fingerprint,
        }
        if discovered is not None:
            stamped["test"] = discovered
            stamped["target"] = item["target"]
        return members | stamped


def _recorded_simulation_record(
    root: Path, runs: Sequence[TestRun], required: tuple[str, ...] = ("reset", "count")
) -> _RecordedSimulationRecord:
    """Plan *runs* with the real planner and write the manifest as ``manifest.json``.

    Each call plans in a fresh directory under *root*: the planner's fixture
    creates ``.booley/`` and sources there, so one root cannot plan twice and
    tests that use *root* as a work directory stay free of them.
    """
    from tests.flows.sim.test_simulation_record_test_runs import _hdl_plan

    directory = Path(tempfile.mkdtemp(prefix="recorded-record-", dir=root))
    manifest = _hdl_plan(directory, tuple((run,) for run in runs), required).manifest
    manifest_path = directory / "manifest.json"
    manifest_path.write_bytes(canonical_json_bytes(manifest.document))
    return _RecordedSimulationRecord(manifest_path, manifest)


_TARGET: dict[str, object] = {
    "vlnv": "acme:lib:dut:1",
    "name": "sim",
    "selector": "sim",
    "project_identity": "project",
    "revision": "abc",
    "role": "candidate",
    "display_name": "sim",
}

#: The members an observation fact of a hand-built outcome takes when its caller names none.
_STUB_OBSERVATION: dict[str, object] = {
    "execution": "completed",
    "functional": "pass",
    "assertions": "clean",
    "failure_class": None,
    "assertion_count": 0,
}


def _typed_observation(fact: Mapping[str, object]) -> Any:
    from booley.flows.sim.record.observation import SimulationRecordObservation

    return SimulationRecordObservation.from_fact({**_STUB_OBSERVATION, **fact})


def outcome_stub(selector: str, **fields: object) -> SimpleNamespace:
    """An outcome the presentation reads, for hand-built cases.

    ``observations`` takes fact mappings, which become typed observations. It has no
    ``manifest``, so the presentation skips the Test Run rows it joins from one.
    """
    target = SimulationRecordTarget.from_document({**_TARGET, "selector": selector})
    observations = tuple(
        _typed_observation(fact)
        for fact in cast(Sequence[Mapping[str, object]], fields.pop("observations", ()))
    )
    target_root = cast(Path, fields.pop("target_root", Path("/stub-target-root")))
    return SimpleNamespace(
        **{
            "target": target,
            "simulation_record_id": "f47ac10b-58cc-4372-a567-0e02b2c3d479",
            "origin_invocation_id": 1,
            "manifest_sha256": "",
            "target_root": target_root,
            "simulation_report_path": target_root / "simulation.json",
            "coverage_report_path": target_root / "coverage.json",
            "observations": observations,
            "simulation_status": simulation_status_from_observations(
                tuple(item.document for item in observations)
            ),
            "consumed_results": (),
            "coverage_reference": None,
            "coverage_metadata": None,
            "diagnostics": (),
            **fields,
        }
    )


def _observation(test: str | None) -> dict[str, object]:
    return {
        "work_item_id": "item:0000:0123456789abcdef",
        "role": "candidate",
        "revision": "abc",
        "target": _TARGET,
        "result_sha256": "sha256:" + "3" * 64,
        "test": test,
        "execution": "completed",
        "failure_class": None,
        "functional": "pass",
        "assertions": "clean",
        "assertion_count": 0,
        "detail": {},
        "cycle_count": None,
    }


def _simulation_outcome(
    tmp_path: Path,
    observations: list[dict[str, object]],
    *,
    required: tuple[str, ...] = ("half", "full"),
    complete: bool = True,
    seeds: Mapping[str, int] | None = None,
) -> SimulationRecordOutcome:
    """A Simulation Record outcome of *observations*; *seeds* names the seed of a test's Test Run."""
    runs: dict[str | None, TestRun] = {}
    for observation in observations:
        test = cast("str | None", observation["test"])
        seed = None if test is None or seeds is None else seeds.get(test)
        runs.setdefault(test, build_test_run(test, seed=seed))
    recorded = _recorded_simulation_record(tmp_path, tuple(runs.values()), required)
    normalized = [
        recorded.fact(
            runs[cast("str | None", observation["test"])], **cast("dict[str, Any]", observation)
        )
        | {"target": _TARGET, "role": "candidate"}
        for observation in observations
    ]
    passing = all(
        item["execution"] == "completed"
        and item["functional"] == "pass"
        and item["assertions"] != "dirty"
        for item in normalized
    )
    selected = {item["test"] for item in normalized}
    acceptance_ready = (
        complete
        and passing
        and (
            len(normalized) == 1 and None in selected
            if not required
            else set(required).issubset(selected)
        )
    )
    from booley.flows.sim.record.observation import SimulationRecordObservation

    return SimulationRecordOutcome(
        tuple(SimulationRecordObservation.from_fact(item) for item in normalized),
        "pass" if passing else "fail",
        complete,
        None,
        (),
        acceptance_ready,
        _recovery_status(tmp_path, recorded.digest),
        manifest=recorded.manifest,
        target_root=recorded.manifest_path.parent,
    )


def _admission() -> AdmissionContext:
    return AdmissionContext("unmanaged", None, None, "interactive", "", None, lambda: False)


def _build_execution() -> dict[str, object]:
    return {
        "$schema": "booley.simulation-build-execution/v1",
        "process": {
            "returncode": 0,
            "stdout": "compile\n",
            "stderr": "",
            "timed_out": False,
            "duration_s": 0.1,
            "dispatched_unix": 1.0,
            "peak_rss_mb": None,
            "oom_kill_delta": 0,
        },
        "build": {
            "ran": True,
            "verdict": "pass",
            "failure_kind": None,
            "elapsed_s": 0.1,
            "output": "compile\n",
            "returncode": 0,
            "timed_out": False,
            "peak_rss_mb": None,
            "oom_kill_delta": 0,
            "terminal_record": True,
            "reason": "",
            "cache_decision": "",
        },
    }


def _two_item_manifest() -> object:
    return _named_manifest(("alpha", "beta"))


def _named_manifest(
    names: tuple[str, ...], run_cwd: tuple[str, ...] = ("runs/{test}/{attempt}", "templated")
) -> object:
    configured, kind, *view = run_cwd  # an optional third value is the in-directory ``cwd``
    document = _manifest()
    document.pop("fingerprints")
    document["workload"]["run_cwd"] = {  # type: ignore[index]
        "configured": configured,
        "kind": kind,
        "placeholders": [
            name for name in ("record", "test", "attempt") if "{" + name in configured
        ],
        **({"cwd": view[0]} if view else {}),
    }
    runtime_identity = {"source_artifact_path": "input.bin", "destination": "inputs/input.bin"}
    document["workload"]["runtime_inputs"] = [  # type: ignore[index]
        {
            "declaration_id": "sha256:"
            + hashlib.sha256(canonical_json_bytes(runtime_identity).rstrip(b"\n")).hexdigest(),
            **runtime_identity,
        }
    ]
    suite_raw = "".join(f"[test.{name}]\n" for name in names).encode()
    document["required_suite"] = {
        "names": list(names),
        "default_invocation": False,
        "target_tests": _TARGET_TESTS,
        "source_path": "tests.toml",
        "source_bytes": len(suite_raw),
        "source_sha256": "sha256:" + hashlib.sha256(suite_raw).hexdigest(),
    }
    target = document["target"]
    variant = document["build_variants"][0]  # type: ignore[index]
    document["work_items"] = [
        _work_item(ordinal, name, target, variant["build_variant_id"], run_cwd)
        for ordinal, name in enumerate(names)
    ]
    return finalize_manifest(document)


def _unfiltered_cocotb_manifest() -> object:
    document = _manifest()
    document.pop("fingerprints")
    item = document["work_items"][0]  # type: ignore[index]
    item_identity = {
        key: value
        for key, value in item.items()
        if key not in {"work_item_id", "fingerprint_sha256"}
    }
    item_identity["kind"] = "cocotb_batch"
    item_identity["selection"] = {"kind": "unfiltered", "names": []}
    item_identity["arguments"] = []
    fingerprint = _sha(item_identity)
    document["work_items"] = [
        {
            "work_item_id": "item:0000:" + fingerprint.removeprefix("sha256:")[:16],
            **item_identity,
            "fingerprint_sha256": fingerprint,
        }
    ]
    return finalize_manifest(document)


def _single_item_selection_manifest(kind: str, names: tuple[str, ...]) -> object:
    document = _manifest()
    document.pop("fingerprints")
    item = document["work_items"][0]  # type: ignore[index]
    identity = {
        key: value
        for key, value in item.items()
        if key not in {"work_item_id", "fingerprint_sha256"}
    }
    identity["selection"] = {"kind": kind, "names": list(names)}
    identity["test_runs"] = _selection_test_runs(names)
    identity["arguments"] = list(names)
    if len(names) > 1:
        identity["kind"] = "cocotb_batch"
    fingerprint = _sha(identity)
    document["work_items"] = [
        {
            "work_item_id": "item:0000:" + fingerprint.removeprefix("sha256:")[:16],
            **identity,
            "fingerprint_sha256": fingerprint,
        }
    ]
    return finalize_manifest(document)


def _work_item(
    ordinal: int,
    name: str,
    target: object,
    variant_id: object,
    run_cwd: tuple[str, ...] = ("runs/{test}/{attempt}", "templated"),
) -> dict:
    identity = {
        "ordinal": ordinal,
        "kind": "ordinary_hdl",
        "role": "candidate",
        "revision": "abc123",
        "target": target,
        "selection": {"kind": "named", "names": [name]},
        "test_runs": _selection_test_runs((name,)),
        "arguments": [name],
        "build_variant_id": variant_id,
        "run_directory": {
            "configured": run_cwd[0],
            "kind": run_cwd[1],
            "collision_template": run_cwd[0].replace("{", "").replace("}", ""),
            **({"cwd": run_cwd[2]} if len(run_cwd) > 2 else {}),
        },
    }
    fingerprint = _sha(identity)
    return {
        "work_item_id": f"item:{ordinal:04d}:" + fingerprint.removeprefix("sha256:")[:16],
        **identity,
        "fingerprint_sha256": fingerprint,
    }


def _handle(project: Path) -> SimpleNamespace:
    return SimpleNamespace(
        identity="acme:lib:dut:1#sim", project_root=project, selector="sim", eda_tool="icarus"
    )


def _failed_shared_executor(
    build_root: Path, counters: dict[str, int]
) -> SimulationRecordExecutor:
    build_root.mkdir()

    class FailedGroup:
        artifact_paths: tuple[Path, ...] = ()

        def __init__(self) -> None:
            self.build_root = build_root

        def planning_disclosure(self):
            return {}

        def compile(self):
            counters["compile"] += 1
            return SimpleNamespace(passed=False)

        def finish_build_failure(self):
            return _failed_shared_outcome()

        def launch_bundle(self, *_args, **_kwargs):
            counters["launch"] += 1
            raise AssertionError("failed shared build must not launch")

    class FailedExecution:
        @contextmanager
        def ordinary_group(self, _handle, _names, _test_runs=None):
            yield FailedGroup()

    return SimulationRecordExecutor(
        invoke=lambda *_args, **_kwargs: None,  # type: ignore[arg-type]
        execution_factory=lambda _options: FailedExecution(),  # type: ignore[arg-type,return-value]
    )


def _failed_shared_outcome() -> SimulationTargetOutcome:
    test = SimulationTestOutcome(
        name="tail",
        verdict="elab_error",
        passed=False,
        reason="compiler reason",
        error_tail="compiler tail",
        elab_failed=True,
    )
    return SimulationTargetOutcome(
        target="sim",
        target_identity="acme:lib:dut:1#sim",
        toplevel="tb",
        eda_tool="icarus",
        passed=False,
        verdict="fail",
        elapsed_s=0.1,
        tests=(test,),
    )


def _completed_result_documents(store: SimulatorBundleStore) -> list[Mapping[str, Any]]:
    return list(committed_results(store).values())


def _derived(group, names):
    """A fake of ``PreparedOrdinaryGroup.for_work_item``: the retained group's state, new names."""
    derived = copy.copy(group)
    derived.names = names
    return derived


def _shared_executor(build_root, run_log, handle, launches, compile_count, bindings):
    class FakeGroup:
        def __init__(self, names: tuple[str, ...]) -> None:
            self.names = names
            self.build_root = build_root
            self.artifact_paths = (build_root / "simv",)
            self.compile_surface = SimpleNamespace(
                project_root=build_root.parent.resolve(), authored_paths=()
            )
            self.reused = False

        def planning_disclosure(self):
            return {}

        def for_work_item(self, names, _test_runs):
            return _derived(self, names)

        def compile(self):
            compile_count[0] += 1
            return SimpleNamespace(passed=True)

        def pin_generation(self, holder):
            return dict(FAKE_GENERATION)

        def build_recovery_document(self):
            return _build_execution()

        def bind_authenticated_bundle(self, evidence) -> None:
            assert evidence == _build_execution()
            bindings.append(self.names)

        def bind_pinned_generation(self, generation) -> None:
            assert generation == FAKE_GENERATION

        def launch_bundle(self, bundle_root: Path, evidence_root: Path, run_cwd: Path):
            assert evidence_root.name == "execution-evidence"
            name = self.names[0]
            staged = run_cwd / "inputs/input.bin"
            launches.append((name, run_cwd, staged.read_bytes()))
            staged.write_bytes(name.encode())
            assert (bundle_root / "simv").read_bytes() == b"image"
            return _shared_outcome(name, handle, run_log)

    class FakeExecution:
        @contextmanager
        def ordinary_group(self, _handle, names, _test_runs=None):
            yield FakeGroup(names)

    return SimulationRecordExecutor(
        invoke=lambda *_args, **_kwargs: None,  # type: ignore[arg-type]
        execution_factory=lambda _options: FakeExecution(),  # type: ignore[arg-type,return-value]
    )


def _shared_outcome(name, handle, run_log):
    test = SimulationTestOutcome(
        name=name, verdict="pass", passed=True, cycles=1234, run_log_path=str(run_log)
    )
    return SimulationTargetOutcome(
        target="sim",
        target_identity=handle.identity,
        toplevel="tb",
        eda_tool="icarus",
        passed=True,
        verdict="pass",
        elapsed_s=0.1,
        tests=(test,),
    )


_BAD_DIGEST = "sha256:" + "f" * 64


@dataclass(frozen=True)
class _Completed:
    store: SimulatorBundleStore
    item_id: str
    attempt_dir: Path
    build_dir: Path


class _TestGroup:
    def __init__(self, build_root: Path, name: str) -> None:
        self.build_root = build_root
        self.name = name
        self.artifact_paths = (build_root / "simv", build_root / "helper.so")
        self.compile_surface = SimpleNamespace(
            project_root=build_root.parent.resolve(), authored_paths=()
        )

    def planning_disclosure(self) -> dict[str, object]:
        return {}

    def for_work_item(self, names: tuple[str, ...], _test_runs: object) -> _TestGroup:
        return _TestGroup(self.build_root, names[0])

    def compile(self) -> SimpleNamespace:
        return SimpleNamespace(passed=True)

    def pin_generation(self, holder):
        return dict(FAKE_GENERATION)

    def build_recovery_document(self) -> dict[str, object]:
        return {
            "$schema": "booley.simulation-build-execution/v1",
            "process": {
                "returncode": 0,
                "stdout": "",
                "stderr": "",
                "timed_out": False,
                "duration_s": 0.1,
                "dispatched_unix": 1.0,
                "peak_rss_mb": None,
                "oom_kill_delta": 0,
            },
            "build": {
                "ran": True,
                "verdict": "pass",
                "failure_kind": None,
                "elapsed_s": 0.1,
                "output": "",
                "returncode": 0,
                "timed_out": False,
                "peak_rss_mb": None,
                "oom_kill_delta": 0,
                "terminal_record": True,
                "reason": "",
                "cache_decision": "",
            },
        }

    def bind_authenticated_bundle(self, _evidence: object) -> None:
        return None

    def bind_pinned_generation(self, _generation: object) -> None:
        return None

    def launch_bundle(
        self, bundle_root: Path, evidence_root: Path, run_cwd: Path
    ) -> SimulationTargetOutcome:
        assert (bundle_root / "simv").is_file()
        assert evidence_root.name == "execution-evidence"
        assert run_cwd.is_dir()
        test = SimulationTestOutcome(name=self.name, verdict="pass", passed=True)
        artifacts = tuple(
            SimulationArtifactEvidence(kind, str(self.build_root / name), 4, (self.name,))
            for kind, name in (("run_log", "run.log"), ("trace", "trace.fst"))
        )
        return SimulationTargetOutcome(
            target="sim",
            target_identity="acme:lib:dut:1#sim",
            toplevel="tb",
            eda_tool="icarus",
            passed=True,
            verdict="pass",
            elapsed_s=0.01,
            tests=(test,),
            artifacts=artifacts,
        )


class _TestExecution:
    def __init__(self, build_root: Path) -> None:
        self._build_root = build_root

    @contextmanager
    def ordinary_group(self, _handle: object, names: tuple[str, ...], _test_runs=None):
        yield _TestGroup(self._build_root, names[0])


def _recovery_executor(build_root: Path) -> SimulationRecordExecutor:
    return SimulationRecordExecutor(
        invoke=lambda *_args, **_kwargs: None,  # type: ignore[arg-type]
        execution_factory=lambda _options: _TestExecution(build_root),  # type: ignore[arg-type,return-value]
    )


def _read(path: Path) -> dict[str, Any]:
    return json.loads(path.read_bytes())


def _write(path: Path, document: dict[str, Any]) -> None:
    path.parent.chmod(0o700)
    if path.exists():
        path.chmod(0o600)
    path.write_bytes(canonical_json_bytes(document))


def _create_build_root(root: Path) -> Path:
    root.mkdir()
    (root / "simv").write_bytes(b"image")
    (root / "helper.so").write_bytes(b"library")
    (root / "run.log").write_bytes(b"log\n")
    (root / "trace.fst").write_bytes(b"fst\n")
    return root


def _completed(tmp_path: Path) -> _Completed:
    manifest = _manifest_for(("alpha",))
    project = tmp_path / "project"
    project.mkdir()
    build_root = _create_build_root(tmp_path / "engine-build")
    store = publish_record(tmp_path / "record", manifest, project)
    item = manifest.document["work_items"][0]
    request = _request(store, manifest, item, project, invocation=1, checkpointed=True)
    result = _recovery_executor(build_root).execute(request)
    SimulationCheckpointWriter.open(
        store.root.parent, manifest, checkout_root=project
    ).record_result(item["work_item_id"], result)
    build_dir = next(store.root.glob("build-variants/*/attempts/*"))
    return _Completed(store, item["work_item_id"], request.attempt_directory, build_dir)


def _run_identity() -> dict[str, str]:
    return {
        "simulation_record_id": str(uuid.uuid4()),
        "work_item_id": "item:0000:" + "a" * 16,
        "attempt_id": str(uuid.uuid4()),
    }


def _manifest_for(names: tuple[str, ...], *, access: str = "immutable"):
    document = _manifest()
    document.pop("fingerprints")
    document["workload"]["pre_sim_build_access"] = access  # type: ignore[index]
    document["workload"]["run_cwd"] = {  # type: ignore[index]
        "configured": "runs/{test}/{attempt}",
        "kind": "templated",
        "placeholders": ["test", "attempt"],
    }
    suite_raw = "".join(f"[test.{name}]\n" for name in names).encode()
    document["required_suite"] = {
        "names": list(names),
        "default_invocation": False,
        "target_tests": _TARGET_TESTS,
        "source_path": "tests.toml",
        "source_bytes": len(suite_raw),
        "source_sha256": "sha256:" + hashlib.sha256(suite_raw).hexdigest(),
    }
    target = document["target"]
    variant = document["build_variants"][0]  # type: ignore[index]
    # Planning writes this flag as ``pre_sim_build_access == "immutable"``.
    variant["sharing_eligible"] = access == "immutable"
    items = []
    for ordinal, name in enumerate(names):
        identity = {
            "ordinal": ordinal,
            "kind": "ordinary_hdl",
            "role": "candidate",
            "revision": "abc123",
            "target": target,
            "selection": {"kind": "named", "names": [name]},
            "test_runs": _selection_test_runs((name,)),
            "arguments": [name],
            "build_variant_id": variant["build_variant_id"],
            "run_directory": {
                "configured": "runs/{test}/{attempt}",
                "kind": "templated",
                "collision_template": "runs/test/attempt",
            },
        }
        fingerprint = _sha(identity)
        items.append(
            {
                "work_item_id": f"item:{ordinal:04d}:" + fingerprint.removeprefix("sha256:")[:16],
                **identity,
                "fingerprint_sha256": fingerprint,
            }
        )
    document["work_items"] = items
    return finalize_manifest(document)


class _Group:
    def __init__(
        self,
        names: tuple[str, ...],
        build_root: Path,
        counters: dict[str, int],
        *,
        launch_error: Exception | None = None,
        bind_error: Exception | None = None,
        disclosure: object | None = None,
        launched_bundles: list[Path] | None = None,
        bound_generations: list[Mapping[str, str]] | None = None,
    ) -> None:
        self.names = names
        self.build_root = build_root
        self.compile_surface = TargetCompileSurface(build_root.parent, ())
        self.artifact_paths = (build_root / "simv",)
        self._counters = counters
        self._launch_error = launch_error
        self._bind_error = bind_error
        self._disclosure = disclosure or {}
        self._launched_bundles = [] if launched_bundles is None else launched_bundles
        self._bound_generations = [] if bound_generations is None else bound_generations

    def planning_disclosure(self):
        return self._disclosure

    def for_work_item(self, names, _test_runs):
        return _derived(self, names)

    def compile(self):
        self._counters["compile"] += 1
        return SimpleNamespace(passed=True)

    def pin_generation(self, holder):
        return dict(FAKE_GENERATION)

    def build_recovery_document(self):
        return _build_execution()

    def bind_authenticated_bundle(self, evidence) -> None:
        assert evidence == _build_execution()
        self._counters["durable_reuse"] += 1

    def bind_pinned_generation(self, generation: Mapping[str, str]) -> None:
        self._bound_generations.append(generation)
        if self._bind_error is not None:
            raise self._bind_error

    def launch_bundle(self, bundle_root: Path, _evidence_root: Path, _run_cwd: Path):
        self._counters["launch"] += 1
        self._launched_bundles.append(bundle_root)
        if self._launch_error is not None:
            raise self._launch_error
        name = self.names[0]
        test = SimulationTestOutcome(name=name, verdict="pass", passed=True)
        return SimulationTargetOutcome(
            target="sim",
            target_identity="acme:lib:dut:1#sim",
            toplevel="tb",
            eda_tool="icarus",
            passed=True,
            verdict="pass",
            elapsed_s=0.01,
            tests=(test,),
        )


class _Execution:
    def __init__(
        self,
        build_root: Path,
        counters: dict[str, int],
        *,
        launch_error: Exception | None = None,
        bind_error: Exception | None = None,
        disclosures: dict[str, object] | None = None,
        launched_bundles: list[Path] | None = None,
        bound_generations: list[Mapping[str, str]] | None = None,
    ) -> None:
        self._launched_bundles = launched_bundles
        self._bound_generations = bound_generations
        self._build_root = build_root
        self._counters = counters
        self._launch_error = launch_error
        self._bind_error = bind_error
        self._disclosures = disclosures or {}

    def pinned_build_root(self, _handle: object, _generation: Mapping[str, str]) -> Path:
        return self._build_root

    @contextmanager
    def ordinary_group(self, _handle: object, names: tuple[str, ...], _test_runs=None):
        yield _Group(
            names,
            self._build_root,
            self._counters,
            launch_error=self._launch_error,
            bind_error=self._bind_error,
            disclosure=self._disclosures.get(names[0]),
            launched_bundles=self._launched_bundles,
            bound_generations=self._bound_generations,
        )


def _executor(
    build_root: Path,
    counters: dict[str, int],
    *,
    launch_error: Exception | None = None,
    bind_error: Exception | None = None,
    disclosures: dict[str, object] | None = None,
    launched_bundles: list[Path] | None = None,
    bound_generations: list[Mapping[str, str]] | None = None,
) -> SimulationRecordExecutor:
    return SimulationRecordExecutor(
        invoke=lambda *_args, **_kwargs: None,  # type: ignore[arg-type]
        execution_factory=lambda _options: _Execution(
            build_root,
            counters,
            launch_error=launch_error,
            bind_error=bind_error,
            disclosures=disclosures,
            launched_bundles=launched_bundles,
            bound_generations=bound_generations,
        ),  # type: ignore[arg-type,return-value]
    )


def _request(
    store: SimulatorBundleStore,
    manifest,
    item: object,
    project: Path,
    *,
    invocation: int,
    policy: SimulationRecordPolicy | None = None,
    checkpointed: bool = False,
) -> WorkExecutionRequest:
    """One work item's request; *checkpointed* records its attempt in ``simulation.json``."""
    item_id = item["work_item_id"]  # type: ignore[index]
    attempt_id = str(uuid.uuid4())
    ordinal, directory = store.allocate_attempt_directory(item_id, attempt_id)
    writer = None
    if checkpointed:
        writer = SimulationCheckpointWriter.open(
            store.root.parent, manifest, checkout_root=project
        )
        writer.publish_initial()
    return WorkExecutionRequest(
        store,
        manifest,
        item,  # type: ignore[arg-type]
        attempt_id,
        ordinal,
        directory,
        invocation,
        policy or SimulationRecordPolicy(),
        _admission(),
        project,
        _handle(project),  # type: ignore[arg-type]
        attempt_published=None if writer is None else writer.record_active_attempt,
    )


def _maximum_hook_selection_manifest(names):
    from tests.flows.sim.test_endpoint_record_lifecycle import _pre_sim_manifest

    def transform(document):
        workload = document["workload"]
        workload["coverage"] = True
        item = document["work_items"][0]
        item.update(
            kind="coverage_test_run",
            selection={"kind": "named", "names": names},
            test_runs=_selection_test_runs(names),
            arguments=list(names),
        )
        suite = document["required_suite"]
        source = "\n".join(names).encode()
        suite.update(
            names=list(names),
            source_bytes=len(source),
            source_sha256="sha256:" + hashlib.sha256(source).hexdigest(),
        )

    return _pre_sim_manifest("immutable", ("true",), transform)


def _maximum_hook_selection_plan(names):
    from booley.flows.sim.record.model import create_simulation_record_plan

    manifest, disclosures = _maximum_hook_selection_manifest(names)
    return create_simulation_record_plan(manifest), disclosures


def _hook_publication_request(root, names=("alpha", "beta"), invocation=1):
    plan, _ = _maximum_hook_selection_plan(names)
    store = publish_record(root / "record", plan.manifest, root)
    request = _request(
        store,
        plan.manifest,
        plan.manifest.document["work_items"][0],
        root,
        invocation=invocation,
        checkpointed=True,
    )
    _executor(root / "build", {}).prepare_attempt(request)
    return request


def _publish_request_hook(request, name="alpha", ordinal=1, status="passed", returncode=0):
    from booley.flows.sim.execution.contract import PreSimEvidence
    from booley.flows.sim.record.coordinator import publish_pre_sim_firing

    return publish_pre_sim_firing(
        request,
        PreSimEvidence(("true",), (name,), status, 0.0, returncode=returncode),
        ordinal=ordinal,
    )


def _forge_firing_identity(firing) -> None:
    """Rewrite *firing*'s sidecar so it names another manifest than its checkpoint."""
    document = json.loads(firing.path.read_bytes())
    document["manifest_sha256"] = "sha256:" + "0" * 64
    firing.path.chmod(0o600)
    firing.path.write_bytes(canonical_json_bytes(document))


def _observe_pre_sim_reads(monkeypatch):
    from collections import Counter

    from booley.flows.sim.record import pre_sim_evidence

    accesses = Counter()
    read_sidecar = pre_sim_evidence.read_bounded

    def count_sidecar(path, **kwargs):
        accesses[path] += 1
        return read_sidecar(path, **kwargs)

    # No public result exposes how many times a recorded firing is read.
    monkeypatch.setattr(pre_sim_evidence, "read_bounded", count_sidecar)
    return accesses


_BUDGET_MIB = 1000.0


def _holder_claim(holders: int) -> MemoryClaim:
    """A claim sized so that exactly *holders* of them fit the 1,000 MiB budget at once."""
    return MemoryClaim(budget_mb=_BUDGET_MIB, reservation_mb=_BUDGET_MIB / (holders + 0.5))


def _outer_claim(store: SlotStore) -> SlotToken:
    """The Flow's own claim, as an admitted Simulation Record holds it once its items take their own."""
    return store.acquire(
        CLASS_MEMORY,
        pid=os.getpid(),
        execution_id=ExecutionId("a" * 32),
        memory=MemoryClaim(budget_mb=_BUDGET_MIB, reservation_mb=1.0),
    )


def _planned(claim: MemoryClaim) -> Any:
    """*claim* as an item takes it: planned once, never planned again."""
    from booley.flows.memory_admission import MemoryAdmissionPlan, PlannedClaim

    return PlannedClaim(lambda: MemoryAdmissionPlan(claim), None)


class _FixedSizing:
    """Stands in for ``MemorySizing``: every work item claims the same reservation."""

    def __init__(self, claim: MemoryClaim) -> None:
        self.claim = claim
        self.warnings: list[str] = []
        self.booley_dir: Path | None = None  # no Resource History to order items by

    def plan_work_item(self, _request: object, *, build: bool) -> Any:
        return _planned(self.claim)


def _managed(store: SlotStore, outer, *, holders: int = 2, **overrides: Any) -> AdmissionContext:
    """A managed admission whose Simulation Record lends *holders* claims' worth of memory."""
    return AdmissionContext(
        "managed",
        store,
        outer,
        "interactive",
        "a" * 32,
        _PARALLEL_SYNC_TIMEOUT_S,
        lambda: False,
        memory_sizing=_FixedSizing(_holder_claim(holders)),  # type: ignore[arg-type]
        **overrides,
    )


def _pinned_lanes(
    *args: Any, lanes: int, **kwargs: Any
) -> simulation_record_capacity.SimulationRecordCapacity:
    """Real capacity whose lane bound a test pins, not the machine's cores."""

    class _PinnedLanes(simulation_record_capacity.SimulationRecordCapacity):
        @property
        def max_lanes(self) -> int:
            return lanes

    return _PinnedLanes(*args, **kwargs)


def _item_capacity(
    admission: AdmissionContext, manifest, project_data: Path, *, lanes: int = 2
) -> simulation_record_capacity.SimulationRecordCapacity:
    """Capacity whose every work item takes the admission's claim for itself."""
    sizing = admission.memory_sizing
    claim = sizing.claim if isinstance(sizing, _FixedSizing) else _holder_claim(lanes)
    planned = _planned(claim)
    return _pinned_lanes(admission, manifest, project_data, lambda _item: planned, lanes=lanes)


def _capacity(
    admission: AdmissionContext, tmp_path: Path, *, lanes: int = 2
) -> simulation_record_capacity.SimulationRecordCapacity:
    """Real capacity, with its lane registry, over a fresh Booley Directory."""
    project_data = tmp_path / "project" / ".booley"
    project_data.mkdir(parents=True, exist_ok=True)
    if admission.memory_sizing is None:  # a Simulation Record that sizes no item claims
        return simulation_record_capacity.SimulationRecordCapacity(
            admission, _two_item_manifest(), project_data
        )
    return _item_capacity(admission, _two_item_manifest(), project_data, lanes=lanes)


def _lane_registry(tmp_path: Path) -> ChildExecutionRegistry:
    """A registry over the Booley Directory ``_capacity`` uses, to read lane records."""
    project_data = tmp_path / "project" / ".booley"
    return ChildExecutionRegistry.from_project_data(_two_item_manifest(), project_data)


def _three_item_manifest(execution_id: str = ""):
    document = json.loads(canonical_json_bytes(_two_item_manifest().document))
    document.pop("fingerprints")
    document["origin"]["execution_id"] = execution_id
    document["required_suite"]["names"] = ["alpha", "beta", "gamma"]
    identity = {
        key: value
        for key, value in document["work_items"][1].items()
        if key not in {"work_item_id", "fingerprint_sha256"}
    }
    identity["ordinal"] = 2
    identity["selection"] = {"kind": "named", "names": ["gamma"]}
    from tests.flows.sim.test_simulation_record_manifest_codec import _selection_test_runs

    identity["test_runs"] = _selection_test_runs(("gamma",))
    identity["arguments"] = ["gamma"]
    fingerprint = _sha(identity)
    document["work_items"].append(
        {
            "work_item_id": "item:0002:" + fingerprint.removeprefix("sha256:")[:16],
            **identity,
            "fingerprint_sha256": fingerprint,
        }
    )
    return finalize_manifest(document)


_PARALLEL_SYNC_TIMEOUT_S = hang_guard_s()


def _wait_until(predicate, timeout: float = _PARALLEL_SYNC_TIMEOUT_S) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("condition did not become true before the deadline")


def _remove_slot_entry(slots: SlotStore, token: SlotToken) -> None:
    """Remove *token*'s row from the SQLite admission store as a reaper would."""
    from booley.runtime import admission_db

    db_path = admission_db.slots_db_path(slots.root)

    def removed() -> bool:
        if not db_path.is_file():
            return True
        with admission_db.open_write(db_path) as conn:
            conn.execute("DELETE FROM claims WHERE lease_id = ?", (token.lease_id,))
        return True

    _wait_until(removed, timeout=_PARALLEL_SYNC_TIMEOUT_S)


def _remove_child_lease(slots: SlotStore, child_id: str) -> None:
    """Make exactly this child's lease disappear, as a reaper reclaiming it does."""
    for token in slots.snapshot(CLASS_MEMORY)[0]:
        if str(token.execution_id) == child_id:
            _remove_slot_entry(slots, token)


def _scheduled_attempt(store: SimulatorBundleStore, item) -> ScheduledAttempt:
    attempt_id = os.urandom(16).hex()
    ordinal, directory = store.allocate_attempt_directory(str(item["work_item_id"]), attempt_id)
    return ScheduledAttempt(item, attempt_id, ordinal, directory, attempt_id)


class _ParallelState:
    def __init__(self, build_root, run_log, handle):
        self.build_root = build_root
        self.run_log = run_log
        self.handle = handle
        self.clock: Callable[[], float] = itertools.count().__next__  # a tick per reading
        self.interval_gate = threading.Lock()
        self.intervals: list[tuple[str, float, float]] = []
        self.completion_order: list[str] = []
        self.compile_count = 0
        self.on_launch: Callable[[Path], None] | None = None  # sees each launch's run_cwd


class _ParallelGroup:
    def __init__(self, state: _ParallelState, names: tuple[str, ...]) -> None:
        self.state = state
        self.names = names
        self.build_root = state.build_root
        self.artifact_paths = (state.build_root / "simv",)
        self.compile_surface = SimpleNamespace(
            project_root=state.build_root.parent.resolve(), authored_paths=()
        )

    def planning_disclosure(self):
        return {}

    def for_work_item(self, names, _test_runs):
        return _derived(self, names)

    def compile(self):
        self.state.compile_count += 1
        return SimpleNamespace(passed=True)

    def pin_generation(self, holder):
        return dict(FAKE_GENERATION)

    def build_recovery_document(self):
        return _build_execution()

    def bind_authenticated_bundle(self, evidence) -> None:
        assert evidence == _build_execution()

    def bind_pinned_generation(self, _generation) -> None:
        return None

    def launch_bundle(self, bundle_root: Path, evidence_root: Path, run_cwd: Path):
        del bundle_root, evidence_root
        if self.state.on_launch is not None:
            self.state.on_launch(run_cwd)
        name = self.names[0]
        started = self.state.clock()
        finished = self.state.clock()
        with self.state.interval_gate:
            self.state.intervals.append((name, started, finished))
            self.state.completion_order.append(name)
        passed = name != "beta"
        test = SimulationTestOutcome(
            name, "pass" if passed else "fail", passed, str(self.state.run_log)
        )
        return SimulationTargetOutcome(
            "sim",
            self.state.handle.identity,
            "tb",
            "icarus",
            passed,
            "pass" if passed else "fail",
            0.1,
            (test,),
        )


class _ParallelExecution:
    def __init__(self, state: _ParallelState) -> None:
        self.state = state

    @contextmanager
    def ordinary_group(self, _handle, names, _test_runs=None):
        yield _ParallelGroup(self.state, names)


class _SimulationRecordAdmissionEndpoint:
    _invocation_id = "sim-20260925T153819Z-1"

    def __init__(self, slots: SlotStore, runtime_execution_id: str | None) -> None:
        self._slots = slots
        self._runtime_execution_id = runtime_execution_id

    def _memory_admitted(self) -> bool:
        return True

    def _claim_slot(self) -> _Claim:
        """Hold one small Memory Reservation in this stub's store, carrying the run's identity (private ``_Claim``: the admission builds it itself)."""
        execution_id = (
            ExecutionId(self._runtime_execution_id) if self._runtime_execution_id else None
        )
        token = self._slots.acquire(
            CLASS_MEMORY,
            pid=os.getpid(),
            execution_id=execution_id,
            memory=MemoryClaim(budget_mb=_BUDGET_MIB, reservation_mb=1.0),
        )
        return _Claim(self._slots, token)


def _interrupted_simulation_record(tmp_path, monkeypatch, runtime_execution_id):
    manifest = _three_item_manifest(runtime_execution_id or "")
    plan = create_simulation_record_plan(manifest)
    project, state = _parallel_environment(tmp_path)
    _write_cocotb_core(project)
    state.handle = TargetCatalog.build(project).select("sim", for_flow="sim")
    executor = SimulationRecordExecutor(
        invoke=lambda *_args, **_kwargs: None,  # type: ignore[arg-type]
        execution_factory=lambda _options: _ParallelExecution(state),  # type: ignore[arg-type,return-value]
    )
    invocation = tmp_path / "reports/000001"
    invocation.mkdir(parents=True)
    slots = SlotStore(tmp_path / "slots")
    # The stub endpoint claims into the case's own store, not the project's.
    monkeypatch.setattr(
        endpoint_admission,
        "_acquire_memory_reservation",
        lambda endpoint, _prepared: endpoint._claim_slot(),
    )
    _set_runtime_execution_id(monkeypatch, runtime_execution_id)
    monkeypatch.setenv("BOOLEY_RUN_ID", _SimulationRecordAdmissionEndpoint._invocation_id)
    fault_enabled, original_mark = [True], ChildExecutionRegistry.mark_terminal
    checkpoint = invocation / "targets/sim/simulation.json"

    def interrupted_mark(registry, prepared, terminal_cause) -> None:
        if fault_enabled[0]:
            # Interrupt only after every item has published its result.
            _wait_until(
                lambda: len(recover_simulation_checkpoint(checkpoint).completed) == 3,
                timeout=_PARALLEL_SYNC_TIMEOUT_S,
            )
            raise RuntimeError("injected terminal-record interruption")
        original_mark(registry, prepared, terminal_cause)

    monkeypatch.setattr(ChildExecutionRegistry, "mark_terminal", interrupted_mark)
    simulation_record = SimulationRecord(executor, work_item_request=lambda *_args: None)
    execution_id = ExecutionId(runtime_execution_id) if runtime_execution_id else None
    # The Flow's claim, with three item claims' worth of memory left to lend its Simulation Record.
    outer = slots.acquire(
        CLASS_MEMORY,
        pid=os.getpid(),
        execution_id=execution_id,
        memory=MemoryClaim(budget_mb=_BUDGET_MIB, reservation_mb=1.0),
    )
    admission = replace(_managed(slots, outer, holders=3), execution_id=execution_id)
    try:
        with pytest.raises(RuntimeError, match="injected terminal-record interruption"):
            simulation_record.run(
                NewSimulationRecordRunRequest(
                    plan,
                    project,
                    invocation.parent,
                    SimulationRecordPolicy(),
                    invocation,
                    admission,
                )
            )
    finally:
        slots.release(outer)
    store = SimulatorBundleStore(invocation / "targets/sim/record")
    return SimpleNamespace(
        simulation_record=simulation_record,
        fault_enabled=fault_enabled,
        invocation=invocation,
        manifest=manifest,
        plan=plan,
        project=project,
        slots=slots,
        state=state,
        store=store,
    )


def _set_runtime_execution_id(
    monkeypatch: pytest.MonkeyPatch, runtime_execution_id: str | None
) -> None:
    if runtime_execution_id is None:
        monkeypatch.delenv("BOOLEY_RUNTIME_EXECUTION_ID", raising=False)
    else:
        monkeypatch.setenv("BOOLEY_RUNTIME_EXECUTION_ID", runtime_execution_id)


def _parallel_environment(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    (project / ".booley").mkdir()
    build_root = tmp_path / "engine-build"
    build_root.mkdir()
    (build_root / "simv").write_bytes(b"image")
    (build_root / "input.bin").write_bytes(b"runtime")
    run_log = build_root / "run.log"
    run_log.write_text("PASS\n", encoding="utf-8")
    handle = SimpleNamespace(
        identity="acme:lib:dut:1#sim", project_root=project, selector="sim", eda_tool="icarus"
    )
    return project, _ParallelState(build_root, run_log, handle)


def _facts(
    root: Path, *, cocotb: bool, preview_names: tuple[str, ...] = ("count", "reset")
) -> tuple[TargetHandle, TargetInspection, SimulationPreview]:
    project = root / ".booley"
    (project / "config").mkdir(parents=True)
    if not (root / ".git").exists():
        init_repo(root)
    (project / "config" / "booley.toml").write_text(
        "[flows.sim]\nrun_cwd = '.'\n", encoding="utf-8"
    )
    (project / "config" / "tests.toml").write_text(
        '[sim]\ntests = ["reset", "count"]\n', encoding="utf-8"
    )
    source = root / ("test_counter.py" if cocotb else "tb.sv")
    source.write_text("# cocotb\n" if cocotb else "module tb; endmodule\n", encoding="utf-8")
    if cocotb:
        _write_cocotb_core(root)
    handle = cast(
        TargetHandle,
        SimpleNamespace(
            identity="acme:lib:dut:1#sim",
            selector="sim",
            name="sim",
            vlnv="acme:lib:dut:1",
            project_root=root.resolve(),
        ),
    )
    flow_options = {"cocotb_module": "test_counter"} if cocotb else {}
    inputs = (
        TargetInput(
            source.name,
            "acme:lib:dut:1",
            "user" if cocotb else "systemVerilogSource",
            ("tb",),
            False,
            {},
        ),
    )
    inspection = TargetInspection(handle, "tb", "sim", "verilator", flow_options, {}, inputs)
    preview = SimulationPreview(
        commands=(("run-batch", *preview_names),),
        groups=(preview_names,),
        target_identity=handle.identity,
        toplevel="tb",
        eda_tool="verilator",
        sources=(source.name,),
        constraints=(),
        parameters={},
        flow_options=flow_options,
    )
    return handle, inspection, preview


def _write_cocotb_core(root: Path) -> None:
    (root / "dut.core").write_text(
        "CAPI=2:\n"
        "name: acme:lib:dut:1\n"
        "filesets:\n"
        "  tb:\n"
        "    files:\n"
        "      - test_counter.py: {file_type: user, copyto: test_counter.py}\n"
        "targets:\n"
        "  sim:\n"
        "    filesets: [tb]\n"
        "    toplevel: tb\n"
        "    flow: sim\n"
        "    flow_options:\n"
        "      tool: icarus\n"
        "      cocotb_module: test_counter\n",
        encoding="utf-8",
    )


def _plan(
    root: Path,
    *,
    kind: str,
    names: tuple[str, ...] = ("count", "reset"),
    cocotb: bool,
    no_waivers: bool = False,
):
    handle, inspection, preview = _facts(root, cocotb=cocotb, preview_names=names)
    return plan_coarse_simulation_record(
        handle=handle,
        inspection=inspection,
        preview=preview,
        selected_tests=names,
        required_suite=("reset", "count"),
        revision="abc123",
        invocation_id=7,
        execution_id="7" * 32,
        trace=False,
        kind=kind,
        no_waivers=no_waivers,
    )


class _FailedCoverageBuild(NativeExecution):
    def __init__(self, *, infrastructure: bool, reason: str = "compile failed") -> None:
        super().__init__()
        self.infrastructure = infrastructure
        self.reason = reason

    def build(self, request):
        del request
        return SimulationBuildResult(False, self.reason, infrastructure_error=self.infrastructure)

    def run(self, request):
        raise AssertionError(f"failed build launched {request.run_id}")


def _coverage_runtime_input(root: Path) -> None:
    (root / "stimulus.bin").write_bytes(b"source runtime input")
    core = root / "counter.core"
    core.write_text(
        core.read_text().replace(
            "files: [rtl/counter.sv]",
            "files: [rtl/counter.sv, {stimulus.bin: {file_type: user, "
            "copyto: data/stimulus.bin}}]",
        )
    )


def _coverage_simulation_record_plan(
    root: Path,
    *,
    runtime_input: bool = False,
    pre_sim_commands: tuple[str, ...] = (),
    own: bool = False,
    run_cwd: str | None = None,
    kind: str = "coverage_test_run",
):
    """Plan the coverage record; *own* commits a tracked ``data/stimulus.bin`` (below *run_cwd*)
    of other bytes than the runtime input in a Git Project."""
    context = project(root)
    if runtime_input:
        _coverage_runtime_input(root)
    project_data = root / ".booley"
    (project_data / "config").mkdir(parents=True)
    (project_data / "config" / "booley.toml").write_text(
        "[flows.sim]\npre_run_commands = "
        + json.dumps(pre_sim_commands)
        + (f"\nrun_cwd = {json.dumps(run_cwd)}" if run_cwd else "")
        + "\n",
        encoding="utf-8",
    )
    (project_data / "config" / "tests.toml").write_text(
        '[sim_0]\ntests = ["reset", "wrap"]\n', encoding="utf-8"
    )
    prepared = prepare_coverage_invocation(CoverageInvocationRequest(("sim_0",)), context)
    target = prepared.plan.targets[0]
    inspection = TargetCatalog.build(root).inspect(target.handle)
    names = target.selected_tests
    preview = SimulationPreview(
        commands=(("coverage", *names),),
        groups=(names,),
        target_identity=target.handle.identity,
        toplevel=inspection.toplevel,
        eda_tool=inspection.eda_tool,
        sources=tuple(item.path for item in inspection.inputs),
        constraints=(),
        parameters=inspection.parameters,
        flow_options=inspection.flow_options,
    )
    plan = plan_coarse_simulation_record(
        handle=target.handle,
        inspection=inspection,
        preview=preview,
        selected_tests=names,
        required_suite=target.declared_tests,
        revision="abc123",
        invocation_id=1,
        execution_id="8" * 32,
        trace=False,
        kind=kind,
    )
    if own:
        (root / (run_cwd or ".") / "data").mkdir(parents=True)
        (root / (run_cwd or ".") / "data/stimulus.bin").write_bytes(b"tracked")
        init_repo(root)
        commit_all(root)
    elif own_run_cwd(root) is not None and not (root / ".git").exists():
        init_repo(root)
        commit_all(root)
    return plan, target


def _run_coverage_simulation_record(
    root: Path,
    native: NativeExecution,
    *,
    runtime_input: bool = False,
    pre_sim_commands: tuple[str, ...] = (),
    own: bool = False,
    run_cwd: str | None = None,
):
    plan, target = _coverage_simulation_record_plan(
        root,
        runtime_input=runtime_input,
        pre_sim_commands=pre_sim_commands,
        own=own,
        run_cwd=run_cwd,
    )
    assert tuple(plan.manifest.document["workload"]["source_recipe"]["pre_sim_commands"]) == (
        pre_sim_commands
    )
    assert [
        tuple(item["selection"]["names"]) for item in plan.manifest.document["work_items"]
    ] == [("reset",), ("wrap",), ()]

    def execution_factory(_plan, _options, commands):
        assert tuple(commands) == pre_sim_commands
        return native

    executor = CoverageAggregateExecutor(
        plans={target.handle.identity: target}, execution_factory=execution_factory
    )
    invocation = root / "reports" / "1"
    invocation.mkdir(parents=True)
    request = NewSimulationRecordRunRequest(
        plan, root, invocation.parent, SimulationRecordPolicy(), invocation, _admission()
    )
    outcome = SimulationRecord(executor).run(request)
    return outcome, SimulatorBundleStore(invocation / "targets/sim_0/record")


_STAMP = "2026-09-22T00:00:00Z"


class _RawDocument:
    def __init__(self, raw: bytes) -> None:
        self._raw = raw

    def canonical_bytes(self) -> bytes:
        return self._raw


def _canonical(document: Any) -> bytes:
    if isinstance(document, _RawDocument):
        return document.canonical_bytes()
    return encode_simulation_record_document(document)


def _digest(raw: bytes) -> str:
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def _reference(path: str, raw: bytes, kind: str, owner: str) -> dict[str, object]:
    return {"path": path, "bytes": len(raw), "sha256": _digest(raw), "kind": kind, "owner": owner}


class _NoEdaExecutor:
    """Publish a fully authenticated design-failure chain without spawning EDA."""

    def __init__(self) -> None:
        self.calls = 0

    def prepare_attempt(self, request: WorkExecutionRequest) -> None:
        raise AssertionError("unmanaged records must not prepare child attempts")

    @staticmethod
    def build_directory(request: WorkExecutionRequest) -> Path:
        digest = cast(str, request.work_item["build_variant_id"]).removeprefix("variant:")
        return (
            request.bundle_store.root
            / "build-variants"
            / digest
            / "attempts"
            / f"0001-{request.attempt_id}"
        )

    def execute(self, request: WorkExecutionRequest) -> SimulationResult:
        self.calls += 1
        attempt, build_attempt, build_result, result = self.documents(request)
        if request.attempt_published is not None:
            request.attempt_published(attempt)
        build_root = self.build_directory(request)
        build_root.mkdir(parents=True, exist_ok=True)
        request.bundle_store.publish_build_attempt(build_root, build_attempt)
        request.bundle_store.publish_build_result(build_root, build_result)
        return result

    def documents(self, request: WorkExecutionRequest, *, validate: bool = True):
        common = _common(request)
        attempt = self._attempt(request, common, validate=validate)
        build_attempt = self._build_attempt(request, common, validate=validate)
        build_root = self.build_directory(request)
        build_path = build_root / "build-attempt.json"
        build_result = self._build_result(
            request, common, build_path, build_attempt, validate=validate
        )
        result_path = build_root / "build-result.json"
        result = self._result(request, common, result_path, build_result, validate=validate)
        return attempt, build_attempt, build_result, result

    @staticmethod
    def _attempt(request: WorkExecutionRequest, common: dict[str, object], *, validate: bool):
        workload = cast(Mapping[str, object], request.manifest.document["workload"])
        run_cwd = cast(Mapping[str, object], workload["run_cwd"])
        document = {
            "$schema": "booley.simulation-attempt/v2",
            **common,
            "attempt_id": request.attempt_id,
            "attempt_ordinal": request.attempt_ordinal,
            "producer_invocation_id": request.producer_invocation_id,
            "build_variant_id": request.work_item["build_variant_id"],
            "run_directory": {
                "kind": run_cwd["kind"],
                "configured": run_cwd["configured"],
                "resolved": str(request.project_root),
                "collision_key": str(request.project_root),
                "owned": False,
            },
            "child_execution_id": request.child_execution_id,
            "child_entry_sha256": None,
            "pre_sim_build_access": workload["pre_sim_build_access"],
            "policy": {"timeout_seconds": None, "no_kill": False, "diagnostic": False},
            "started_at": _STAMP,
        }
        raw = canonical_json_bytes(document)
        return SimulationAttempt(document) if validate else _RawDocument(raw)

    @staticmethod
    def _build_attempt(
        request: WorkExecutionRequest, common: dict[str, object], *, validate: bool
    ):
        workload = cast(Mapping[str, object], request.manifest.document["workload"])
        eda = cast(Mapping[str, object], workload["eda"])
        document = {
            "$schema": "booley.bundle-build-attempt/v2",
            **{
                key: common[key]
                for key in ("simulation_record_id", "manifest_sha256", "workload_sha256")
            },
            "build_variant_id": request.work_item["build_variant_id"],
            "build_attempt_id": request.attempt_id,
            "build_attempt_ordinal": 1,
            "producer_invocation_id": request.producer_invocation_id,
            "sharing": "shared_variant",
            "owner": {"work_item_id": None, "simulation_attempt_id": None},
            "tool_provenance": {
                "eda_kind": eda["kind"],
                "eda_version": eda["version"],
                "adapter_contract_version": workload["adapter_contract_version"],
            },
            "started_at": _STAMP,
        }
        raw = canonical_json_bytes(document)
        return decode_bundle_build_attempt(raw) if validate else _RawDocument(raw)

    @staticmethod
    def _build_result(request, common, attempt_path, attempt, *, validate):
        raw = _canonical(attempt)
        document = {
            "$schema": "booley.bundle-build-result/v2",
            **{
                key: common[key]
                for key in ("simulation_record_id", "manifest_sha256", "workload_sha256")
            },
            "build_variant_id": request.work_item["build_variant_id"],
            "build_attempt": _reference(
                attempt_path.name, raw, "bundle_build_attempt", request.attempt_id
            )
            | {"build_attempt_id": request.attempt_id},
            "state": "design_failure",
            "phase": "compile",
            "finished_at": _STAMP,
            "elapsed_seconds": 0.0,
            "bundle": None,
            "observation": {
                "class": "design",
                "code": "synthetic",
                "message": "synthetic no-EDA build failure",
                "detail": {},
            },
            "evidence": [],
        }
        raw = canonical_json_bytes(document)
        return decode_bundle_build_result(raw) if validate else _RawDocument(raw)

    @staticmethod
    def _result(request, common, result_path, build_result, *, validate):
        raw = _canonical(build_result)
        selection = cast(Mapping[str, object], request.work_item["selection"])
        names = cast(tuple[str, ...], selection.get("names", ()))
        observation = {
            "test": names[0] if names else None,
            "execution": "blocked_by_build",
            "failure_class": "design",
            "functional": "not_observed",
            "assertions": "not_observed",
            "assertion_count": 0,
            "detail": {"reason": "synthetic no-EDA build failure"},
            "cycle_count": None,
        }
        observation["test_run"] = request.work_item["test_runs"][0]["name"]
        document = {
            "$schema": RESULT_SCHEMA,
            **common,
            "attempt_id": request.attempt_id,
            "attempt_ordinal": request.attempt_ordinal,
            "producer_invocation_id": request.producer_invocation_id,
            "state": "blocked_by_build",
            "build_result": _reference(
                result_path.relative_to(request.bundle_store.root).as_posix(),
                raw,
                "bundle_build_result",
                request.attempt_id,
            )
            | {
                "build_attempt_id": request.attempt_id,
                "state": "design_failure",
                "sharing": "shared_variant",
            },
            "bundle_id": None,
            "finished_at": _STAMP,
            "elapsed_seconds": 0.0,
            "bundle_verification": None,
            "runtime_inputs": [],
            "observations": [observation],
            "grade": "fail",
            "diagnostics": [],
            "evidence": [],
        }
        raw = canonical_json_bytes(document)
        return SimulationResult(document) if validate else _RawDocument(raw)


def _common(request: WorkExecutionRequest) -> dict[str, object]:
    fingerprints = cast(Mapping[str, object], request.manifest.document["fingerprints"])
    return {
        "simulation_record_id": request.manifest.document["simulation_record_id"],
        "manifest_sha256": manifest_digest(request.manifest),
        "workload_sha256": fingerprints["workload_sha256"],
        "work_item_id": request.work_item["work_item_id"],
    }


def _retained_invocation(
    tmp_path: Path, *, reports: Path | None = None
) -> tuple[Path, Path, SimulatorBundleStore]:
    source = tmp_path / "source"
    source.mkdir()
    (source / ".booley").mkdir()
    source_store = _completed(source).store
    project_data = tmp_path / "project-data"
    reports = reports or project_data / "build" / "flow-reports"
    target = reports / "sim" / "1" / "targets" / "sim"
    target.mkdir(parents=True)
    shutil.move(str(source_store.root), target / "record")
    shutil.move(str(source_store.root.parent / "simulation.json"), target / "simulation.json")
    return reports, project_data, SimulatorBundleStore(target / "record")


def _own_attempt_run_directory(
    tmp_path: Path, store: SimulatorBundleStore, work_item_id: str, lane_id: str | None
) -> tuple[Path, dict[str, object]]:
    """Give one work item's recorded attempt an owned run directory and the lane it ran on."""
    from booley.flows.sim.record.run_directory import expand_run_directory

    checkpoint = store.root.parent / "simulation.json"
    envelope = json.loads(checkpoint.read_bytes())
    record_id = envelope["checkpoint"]["simulation_record_id"]
    (entry,) = (
        item
        for item in envelope["checkpoint"]["work_item_states"]
        if item["work_item_id"] == work_item_id
    )
    attempt = entry["active_attempt"]
    project_root = tmp_path / "checkout"
    project_root.mkdir(exist_ok=True)
    run = expand_run_directory(
        "work/{record}/{test}/{attempt}",
        project_root=project_root,
        simulation_record_id=record_id,
        target_key="sim",
        work_item_key=store.work_item_directory(work_item_id).name,
        attempt_key=f"{attempt['attempt_ordinal']:04d}-{attempt['attempt_id']}",
    )
    attempt["run_directory"] = {
        "kind": "templated",
        "configured": "work/{record}/{test}/{attempt}",
        "resolved": str(run.path),
        "collision_key": run.collision_key,
        "owned": True,
    }
    attempt["child_execution_id"] = lane_id
    checkpoint.write_bytes(canonical_json_bytes(envelope))
    run.path.mkdir(parents=True)
    (run.path / ".booley-simulation-attempt.json").write_bytes(
        canonical_json_bytes(
            {
                "simulation_record_id": record_id,
                "work_item_id": work_item_id,
                "attempt_id": attempt["attempt_id"],
            }
        )
    )
    return run.path, {"simulation_record_id": record_id, **attempt}


@dataclass(frozen=True)
class CoverageInvocation:
    """One completed coverage run in the embedded layout the Simulation Flow writes."""

    reports: Path
    target: Path
    storage: Path

    @property
    def public(self) -> Path:
        """The Target's ``coverage.json`` reference."""
        return self.target / "coverage.json"

    @property
    def coverage_record_path(self) -> Path:
        """The Coverage Record the reference selects, in its nested directory."""
        return self.storage / "coverage.json"

    @property
    def simulation(self) -> Path:
        """The Simulation projection beside the reference."""
        return self.target / "simulation.json"


def coverage_invocation(tmp_path, monkeypatch, *, prepare=None) -> CoverageInvocation:
    """Run a coverage Simulation Flow over ``tmp_path`` and return its invocation layout.

    ``prepare(tmp_path)`` writes the project; the default is the two-test counter project.
    """
    from booley.flows.sim.coverage_reference import open_coverage_record_reference_query
    from booley.flows.sim.flow import SimulateFlow
    from booley.flows.sim.request import SimRequest
    from tests.flows.sim.test_coverage_invocation import project
    from tests.flows.sim.test_coverage_transaction import NativeExecution

    monkeypatch.setenv("BOOLEY_CONTAINER", "1")
    (prepare or project)(tmp_path)
    data = tmp_path / ".booley"
    (data / "config").mkdir(parents=True)
    (data / "config" / "tests.toml").write_text(
        '[sim_0]\ntests = ["reset", "wrap"]\n', encoding="utf-8"
    )
    reports = tmp_path / "reports"
    flow = SimulateFlow(coverage_execution=lambda _handle, _options, _cmds: NativeExecution())
    request = SimRequest(target="sim_0", work_dir=tmp_path, coverage=True, report_dir=reports)
    assert flow.execute(request).exit_code == 0
    target = reports / "sim/1/targets/sim_0"
    with open_coverage_record_reference_query(target / "coverage.json") as resolved:
        storage = resolved.coverage_record_path.parent
    return CoverageInvocation(reports, target, storage)


def prerequisite_documents(plan: Any, manifest_path: Path) -> list[Mapping[str, object]]:
    """The ``cycle_count_baseline`` prerequisite documents a record of *plan* would be given.

    Resume refuses a record with prerequisites; this builds that format.
    """
    raw = canonical_json_bytes(plan.manifest.document)
    manifest_ref = {
        "path_base": "origin_invocation",
        "path": manifest_path.as_posix(),
        "bytes": len(raw),
        "sha256": manifest_digest(plan.manifest),
        "kind": "simulation_record_manifest",
        "owner": plan.manifest.document["simulation_record_id"],
    }
    baseline_target = dict(cast(Mapping[str, object], plan.manifest.document["target"]))
    return [
        {
            "role": "cycle_count_baseline",
            "manifest": manifest_ref,
            "simulation_record_id": plan.manifest.document["simulation_record_id"],
            "target": baseline_target,
            "required_observation": "cycle_count",
            "work_item_id": item["work_item_id"],
        }
        for item in cast(tuple[Mapping[str, object], ...], plan.manifest.document["work_items"])
    ]


def rewrite_as_pre_cutover_coverage_aggregate(
    sim_json: Path, *, checkout_root: Path, state: str = "interrupted"
) -> None:
    """Rewrite *sim_json* as a sealed pre-cutover single-work-item coverage_aggregate checkpoint."""
    cp = json.loads(sim_json.read_text(encoding="utf-8"))["checkpoint"]
    old_items = cp["work_items"]
    test_runs = [run for item in old_items for run in item["test_runs"]]
    names: list[str] = []
    for item in old_items:
        for name in item["selection"]["names"]:
            if name not in names:
                names.append(name)
    first = copy.deepcopy(old_items[0])
    first["kind"] = "coverage_aggregate"
    first["selection"] = {**first["selection"], "names": names}
    first["test_runs"] = test_runs
    plan_doc = {k: copy.deepcopy(cp[k]) for k in PLAN_FIELDS if k != "fingerprints"}
    plan_doc["work_items"] = [first]
    manifest = finalize_manifest(plan_doc)
    sim_json.unlink()
    SimulationCheckpointWriter.open(
        sim_json.parent, manifest, checkout_root=checkout_root
    ).publish_initial()
    if state == "pending":
        return
    envelope = json.loads(sim_json.read_text(encoding="utf-8"))
    item_state = envelope["checkpoint"]["work_item_states"][0]
    if state == "interrupted":
        item_state["attempt_count"] = 1
    elif state == "completed":
        item_state["state"] = "complete"
        item_state["attempt_count"] = 1
        item_state["result"] = {"status": "completed", "grade": "pass"}
        envelope["complete"] = True
    else:
        raise ValueError(f"unsupported pre-cutover checkpoint state {state!r}")
    sim_json.write_bytes(canonical_json_bytes(envelope))
