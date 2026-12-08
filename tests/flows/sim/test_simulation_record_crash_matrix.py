"""Process-death matrix for the ordinary-HDL serial publication protocol."""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import signal
import time
import traceback
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from booley.flows.sim.execution.contract import (
    PreSimEvidence,
    SimulationArtifactEvidence,
    SimulationInfrastructureFailure,
    SimulationTargetOutcome,
    SimulationTestOutcome,
)
from booley.flows.sim.execution.record_executor import SimulationRecordExecutor
from booley.flows.sim.record import collect_pre_sim_firings
from booley.flows.sim.record.codec import SimulationRecordIntegrityError, canonical_json_bytes
from booley.flows.sim.record.coordinator import (
    NewSimulationRecordRunRequest,
    SimulationRecord,
    SimulationRecordPolicy,
)
from booley.flows.sim.record.coverage_execution import CoverageAggregateExecutor
from booley.flows.sim.record.model import create_simulation_record_plan
from booley.flows.sim.record.planning import finalize_manifest
from booley.flows.sim.record.store import SimulationRecordStore
from booley.flows.sim.record_reports import write_compatibility_projection
from tests.flows.sim.fault_point_support import inject_faults
from tests.flows.sim.simulation_record_test_support import (
    _admission,
    _coverage_simulation_record_plan,
)
from tests.flows.sim.test_coverage_transaction import NativeExecution
from tests.flows.sim.test_simulation_record_manifest_codec import _manifest
from tests.time_budget import hang_guard_s

_DURABLE_BOUNDARIES = (
    "manifest_commit",
    "simulation_attempt",
    "build_attempt",
    "bundle_evidence",
    "build_result",
    "runtime_inputs",
    "execution_evidence",
    "simulation_result",
    "summary_replace",
)
_CRASH_POINTS = (
    *(f"{side}:{boundary}" for boundary in _DURABLE_BOUNDARIES for side in ("before", "after")),
)


def _build_execution() -> dict[str, object]:
    return {
        "$schema": "booley.simulation-build-execution/v1",
        "process": {
            "returncode": 0,
            "stdout": "build\n",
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
            "output": "build\n",
            "returncode": 0,
            "timed_out": False,
            "peak_rss_mb": None,
            "oom_kill_delta": 0,
            "terminal_record": True,
            "reason": "",
            "cache_decision": "",
        },
    }


class _InjectedProcessDeath(BaseException):
    pass


class _CrashOnce:
    def __init__(self, selected: str) -> None:
        self.selected = selected
        self.seen: list[str] = []
        self.tripped = False

    def __call__(self, boundary: str) -> None:
        self.seen.append(boundary)
        if boundary == self.selected and not self.tripped:
            self.tripped = True
            raise _InjectedProcessDeath(boundary)


class _CrashCatalog:
    def __init__(self, project: Path) -> None:
        self.project = project

    def select(self, token: str, *, for_flow: str):
        assert (token, for_flow) == ("sim", "sim")
        return SimpleNamespace(
            identity="acme:lib:dut:1#sim",
            project_root=self.project,
            selector="sim",
            eda_tool="icarus",
        )


class _CrashGroup:
    def __init__(self, build_root: Path, run_log: Path, launches: list[int]) -> None:
        self.build_root = build_root
        self.run_log = run_log
        self.launches = launches
        self.artifact_paths = (build_root / "simv",)
        self.compile_surface = SimpleNamespace(
            project_root=build_root.parent.resolve(), authored_paths=(), optional_paths=()
        )

    def compile(self):
        return SimpleNamespace(passed=True)

    def planning_disclosure(self):
        return {}

    def for_work_item(self, _names, _test_runs):
        return self

    def build_recovery_document(self):
        return _build_execution()

    def bind_authenticated_bundle(self, evidence):
        assert evidence == _build_execution()

    def launch_bundle(self, bundle_root: Path, evidence_root: Path, run_cwd: Path):
        self.launches.append(1)
        assert (bundle_root / "simv").is_file()
        assert evidence_root.name == "execution-evidence"
        assert (run_cwd / "inputs/input.bin").read_bytes() == b"runtime"
        # The engine writes the run log into the evidence root and reports it.
        evidence_root.mkdir(exist_ok=True)
        log = evidence_root / "run.log"
        log.write_bytes(self.run_log.read_bytes())
        test = SimulationTestOutcome("sim", "pass", True, str(log))
        artifact = SimulationArtifactEvidence(
            "live_run_log", str(log), log.stat().st_size, ("sim",)
        )
        return SimulationTargetOutcome(
            "sim",
            "acme:lib:dut:1#sim",
            "tb",
            "icarus",
            True,
            "pass",
            0.1,
            (test,),
            artifacts=(artifact,),
        )


class _CrashExecution:
    def __init__(self, group: _CrashGroup) -> None:
        self.group = group

    @contextmanager
    def ordinary_group(self, handle, names, _test_runs=None):
        del handle
        assert names == ()
        yield self.group


def _crash_manifest(*, shared: bool = True):
    """Crash fixture manifest: Shared Simulator Bundle route or private build."""
    document = _manifest()
    document.pop("fingerprints")
    identity = {"source_artifact_path": "input.bin", "destination": "inputs/input.bin"}
    declaration_id = (
        "sha256:" + hashlib.sha256(canonical_json_bytes(identity).rstrip(b"\n")).hexdigest()
    )
    document["workload"]["runtime_inputs"] = [  # type: ignore[index]
        {"declaration_id": declaration_id, **identity}
    ]
    # Routing reads only ``pre_sim_build_access``: immutable access shares one
    # Simulator Bundle, legacy-per-test access compiles a private per-attempt build.
    # Planning derives ``sharing_eligible`` from the same access, so keep them aligned.
    access = "immutable" if shared else "legacy-per-test"
    document["workload"]["pre_sim_build_access"] = access  # type: ignore[index]
    document["build_variants"][0]["sharing_eligible"] = shared  # type: ignore[index]
    return finalize_manifest(document)


def _crash_environment(tmp_path: Path):
    project = tmp_path / "project"
    project.mkdir()
    (project / "run").mkdir()
    build_root = tmp_path / "engine-build"
    build_root.mkdir()
    (build_root / "simv").write_bytes(b"image")
    (build_root / "input.bin").write_bytes(b"runtime")
    run_log = build_root / "run.log"
    run_log.write_text("PASS\n", encoding="utf-8")
    return project, build_root, run_log


def _resume_crashed_simulation_record(simulation_record, request, store, plan, crash_point):
    if crash_point == "before:manifest_commit":
        assert not store.manifest_path.exists()
        return simulation_record.run(request)
    assert store.manifest_path.is_file()
    return simulation_record.run(
        NewSimulationRecordRunRequest(
            plan,
            request.project_root,
            request.report_root,
            request.policy,
            record_directory=store.root,
            invocation_directory=request.invocation_directory,
            admission=request.admission,
        )
    )


def _assert_crash_recovery(outcome, store, crash_point, launches, crash) -> None:
    recovered = store.scan().items[0]
    committed = crash_point in {
        "after:simulation_result",
        "before:summary_replace",
        "after:summary_replace",
    }
    pre_attempt = crash_point in {"before:manifest_commit", "after:manifest_commit"}
    assert outcome.complete is True
    assert recovered.state == "complete"
    assert recovered.attempt_count == (1 if committed or pre_attempt else 2)
    assert len(launches) == 1 if committed else 1 <= len(launches) <= 2
    assert crash.tripped is True
    assert crash_point in crash.seen


@pytest.mark.parametrize("route", ("shared", "private"))
@pytest.mark.parametrize("crash_point", _CRASH_POINTS)
def test_serial_publication_boundary_resume_matrix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, crash_point: str, route: str
) -> None:
    """Every durable prefix resumes on both build routes; only a committed Result suppresses rerun."""
    crash = _CrashOnce(crash_point)
    case = _serial_case(tmp_path / "case", monkeypatch, route == "shared")
    manifest, store = case.manifest, case.store

    with inject_faults(crash):
        with pytest.raises(_InjectedProcessDeath, match=crash_point):
            case.record.run(case.request)
        outcome = _resume_crashed_simulation_record(
            case.record, case.request, store, case.plan, crash_point
        )
    _assert_crash_recovery(outcome, store, crash_point, case.launches, crash)
    # The route axis must really reach its build: private builds live under the attempt.
    private_builds = list(store.root.glob("work-items/*/attempts/*/private-build"))
    assert bool(private_builds) == (route == "private")
    from booley.flows.sim.record.codec import MANIFEST_SCHEMA, RESULT_SCHEMA

    assert store.load_manifest().document["$schema"] == MANIFEST_SCHEMA
    result_paths = list(store.root.glob("work-items/*/result.json"))
    assert len(result_paths) == len(manifest.document["work_items"])
    for path in result_paths:
        result = json.loads(path.read_bytes())
        assert result["$schema"] == RESULT_SCHEMA
        assert result["bundle_verification"]["verified_after_exit"] is True
        assert all("test_run" in observation for observation in result["observations"])
        attempt = (
            path.parent / "attempts" / f"{result['attempt_ordinal']:04d}-{result['attempt_id']}"
        )
        (log,) = [item for item in result["evidence"] if item["kind"] == "live_run_log"]
        assert log["path"] == "execution-evidence/run.log"
        kept = (attempt / log["path"]).read_bytes()
        assert log["sha256"] == "sha256:" + hashlib.sha256(kept).hexdigest()
    assert not list(store.root.glob("work-items/*/attempts/*/snapshot"))


@pytest.mark.parametrize(
    "crash_point",
    [
        f"{side}:{boundary}"
        for boundary in (
            "simulation_attempt",
            "build_attempt",
            "bundle_evidence",
            "build_result",
            "runtime_inputs",
        )
        for side in ("before", "after")
    ],
)
def test_coverage_aggregate_boundary_resume_matrix(tmp_path: Path, crash_point: str) -> None:
    """The coverage aggregate's own durable boundaries resume to one terminal Result."""
    crash = _CrashOnce(crash_point)
    record, request, resume, store, _target_directory = _coverage_case(tmp_path / "case")

    with inject_faults(crash):
        with pytest.raises(_InjectedProcessDeath, match=crash_point):
            record.run(request)
        outcome = record.run(resume)

    assert outcome.complete is True
    assert crash.tripped is True
    # The crashed attempt stays on disk; the resume adds exactly one.
    assert store.scan().items[0].attempt_count == 2
    assert len(list(store.root.glob("work-items/*/result.json"))) == 1


# --- Process death in the middle of a durable write (#4213) -------------------------

_KILLED = 57
_STAGED = ".booley-staged"
_needs_fork = pytest.mark.skipif(not hasattr(os, "fork"), reason="the kill matrix forks a worker")


class _KillAtWrite:
    """Fault hook: arm on ``before:<boundary>``, then die inside the next write.

    ``mid-write`` kills inside the first byte-stream write after arming, having
    written half of it; ``after-link`` kills right after the next hard link
    claimed a final name. Either way the worker exits like a SIGKILL: no
    ``finally`` and no cleanup. The path involved goes to ``side_file`` first.
    """

    def __init__(
        self, boundary: str, phase: str, side_file: Path, *, hook_path_opens: bool = False
    ) -> None:
        self.boundary = boundary
        self.phase = phase
        self.side_file = side_file
        # The Acceptance Journal and the Development State write through
        # ``Path.open``/``Path.write_text``, not ``os.fdopen``.
        self.hook_path_opens = hook_path_opens
        self.test_process = os.getpid()
        self.seen: list[str] = []

    def __call__(self, name: str) -> None:
        self.seen.append(name)
        # The resume in the test process shares this hook and must not die.
        if name == f"before:{self.boundary}" and os.getpid() != self.test_process:
            self._arm()

    def _arm(self) -> None:
        paths: dict[int, str] = {}
        real_open, real_fdopen, real_link = os.open, os.fdopen, os.link
        side_file = self.side_file

        real_io_open = io.open

        def die(path: object) -> None:
            with real_io_open(side_file, "w", encoding="utf-8") as record:
                record.write(str(path))
            os._exit(_KILLED)

        def remembering_open(path, *args, **kwargs):
            descriptor = real_open(path, *args, **kwargs)
            paths[descriptor] = str(path)
            return descriptor

        def dying_fdopen(descriptor, mode="r", *args, **kwargs):
            writer = real_fdopen(descriptor, mode, *args, **kwargs)
            if "b" not in mode or "w" not in mode:
                return writer
            return _HalfWriter(writer, lambda: die(paths.get(descriptor, "")))

        def dying_link(source, destination, **kwargs):
            real_link(source, destination, **kwargs)
            die(destination)

        def dying_io_open(path, mode="r", *args, **kwargs):
            writer = real_io_open(path, mode, *args, **kwargs)
            if "w" not in mode:
                return writer
            return _HalfWriter(writer, lambda: die(paths.get(path, path)))

        os.open = remembering_open  # type: ignore[assignment]
        if self.phase == "mid-write":
            os.fdopen = dying_fdopen  # type: ignore[assignment]
            if self.hook_path_opens:
                io.open = dying_io_open  # type: ignore[assignment]
        else:
            os.link = dying_link  # type: ignore[assignment]


class _HalfWriter:
    """A binary writer that writes half of its first chunk, then runs ``die``."""

    def __init__(self, writer, die) -> None:
        self._writer = writer
        self._die = die

    def __enter__(self):
        return self

    def __exit__(self, *_args) -> None:
        return None

    def write(self, data: bytes) -> None:
        self._writer.write(data[: len(data) // 2])
        self._writer.flush()
        self._die()

    def flush(self) -> None:
        self._writer.flush()


def _run_killed(run, trace: Path) -> None:
    """Run ``run`` in a forked worker and require it to die inside its write.

    The worker has none of the test's own threads. A worker that returns, or
    fails for another reason, fails the test with its traceback; a worker that
    hangs is killed at a deadline so none outlives the test.
    """
    pid = os.fork()
    if pid == 0:
        try:
            try:
                run()
            except BaseException:  # noqa: BLE001 - the worker reports every failure, then exits
                trace.write_text(traceback.format_exc(), encoding="utf-8")
                os._exit(4)
        finally:
            os._exit(3)
    deadline = time.monotonic() + hang_guard_s()
    while True:
        done, status = os.waitpid(pid, os.WNOHANG)
        if done:
            break
        if time.monotonic() > deadline:
            os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)
            pytest.fail("the killed worker hung")
        time.sleep(0.02)
    code = os.waitstatus_to_exitcode(status)
    detail = trace.read_text(encoding="utf-8") if trace.exists() else "the run returned"
    assert code == _KILLED, f"the worker exited {code} before reaching its write: {detail}"


def _assert_killed_inside_the_write(
    side_file: Path, phase: str, target_directory: Path, *, staging: tuple[str, ...] = (_STAGED,)
) -> None:
    """The worker died in a write below the Target directory, never under a reader's name.

    ``staging`` is what a hidden staged file may end with: the durable helper's
    suffix, plus ``.tmp`` where the summary or the Acceptance Journal stage.
    """
    path = Path(side_file.read_text(encoding="utf-8"))
    assert path.is_relative_to(target_directory), path
    if phase == "after-link":
        assert path.is_file()
        assert path.stat().st_nlink == 2
        return
    assert not path.exists() or (path.name.startswith(".") and path.name.endswith(staging)), path


def _check_every_case(tmp_path: Path, cases, check) -> None:
    """Run ``check(case_directory, *case)`` for each case, naming the case that failed."""
    for index, case in enumerate(cases):
        try:
            check(tmp_path / f"case-{index}", *case)
        except Exception as exc:
            raise AssertionError(f"kill case {case}: {exc!r}") from exc


def _staging_of(boundary: str) -> tuple[str, ...]:
    del boundary
    return (_STAGED, ".tmp")


@dataclass
class _SerialCase:
    record: SimulationRecord
    request: NewSimulationRecordRunRequest
    store: SimulationRecordStore
    manifest: object
    plan: object
    launches: list[int]
    target_directory: Path


def _serial_case(root: Path, monkeypatch: pytest.MonkeyPatch, shared: bool):
    manifest = _crash_manifest(shared=shared)
    plan = create_simulation_record_plan(manifest)
    root.mkdir()
    project, build_root, run_log = _crash_environment(root)
    launches: list[int] = []
    group = _CrashGroup(build_root, run_log, launches)
    monkeypatch.setattr(
        "booley.flows.sim.execution.record_executor.TargetCatalog.build",
        lambda _root: _CrashCatalog(project),
    )
    executor = SimulationRecordExecutor(
        invoke=lambda *_args, **_kwargs: None,  # type: ignore[arg-type]
        execution_factory=lambda _options: _CrashExecution(group),  # type: ignore[arg-type,return-value]
    )
    invocation = root / "reports" / "000001"
    invocation.mkdir(parents=True)
    request = NewSimulationRecordRunRequest(
        plan=plan,
        project_root=project,
        report_root=invocation.parent,
        policy=SimulationRecordPolicy(),
        invocation_directory=invocation,
        admission=_admission(),
    )
    return _SerialCase(
        SimulationRecord(executor),
        request,
        SimulationRecordStore(invocation / "targets" / "sim" / "record"),
        manifest,
        plan,
        launches,
        invocation / "targets" / "sim",
    )


_TIMING_KEYS = {
    "attempt_id",
    "attempt_ordinal",
    "producer_invocation_id",
    "finished_at",
    "elapsed_seconds",
    # What the attempt's own Simulator Bundle binds: a fresh identity per attempt.
    "bundle_id",
    "build_result",
    "bundle_manifest_sha256",
    # How a runtime input reached the run directory: the killed attempt left it there.
    "method",
    "owned",
}


_ROOT_KEYS = {
    "kept_run_directory",
    "manifest_sha256",
    "simulation_record_id",
    "work_item_id",
    "workload_sha256",
}


def _comparable(value, *, per_root: bool = False):
    """A Result without attempt identity and timing; references reduced to their digests.

    ``per_root`` also drops what embeds the project's absolute path (the
    record, work item and workload identities) and reduces each reference to
    its kind, for records built under different roots.
    """
    if isinstance(value, list):
        return [_comparable(item, per_root=per_root) for item in value]
    if not isinstance(value, dict):
        return value
    if "sha256" in value and "path" in value:
        return {"kind": value.get("kind")} if per_root else {"sha256": value["sha256"]}
    snapshot = value.get("executable_snapshot")
    if isinstance(snapshot, dict):
        value = {
            **value,
            "executable_snapshot": {k: v for k, v in snapshot.items() if k != "manifest"},
        }
    dropped = _TIMING_KEYS | (_ROOT_KEYS if per_root else set())
    return {
        key: _comparable(item, per_root=per_root)
        for key, item in value.items()
        if key not in dropped
    }


def _comparable_results(store: SimulationRecordStore, *, per_root: bool = False) -> list[object]:
    paths = sorted(store.root.glob("work-items/*/result.json"))
    return [_comparable(json.loads(path.read_bytes()), per_root=per_root) for path in paths]


_STAGED_TMP = re.compile(r"\..+\.[0-9a-f]{16}\.tmp")


def _assert_no_staged_files(target_directory: Path) -> None:
    leftovers = [
        path.name
        for path in target_directory.rglob("*")
        if path.name.endswith(_STAGED)
        or _STAGED_TMP.fullmatch(path.name) is not None
        or (path.name.startswith(".summary.json.") and path.suffix == ".tmp")
    ]
    assert leftovers == []


def _serial_kill_case(
    root: Path, monkeypatch: pytest.MonkeyPatch, boundary: str, route: str, phase: str
) -> None:
    root.mkdir()
    side_file = root / "side.txt"
    kill = _KillAtWrite(boundary, phase, side_file)
    killed = _serial_case(root / "killed", monkeypatch, route == "shared")
    with inject_faults(kill):
        _run_killed(lambda: killed.record.run(killed.request), root / "trace.txt")
        _assert_killed_inside_the_write(
            side_file, phase, killed.target_directory, staging=_staging_of(boundary)
        )

        crash_point = "before:manifest_commit" if not killed.store.manifest_path.exists() else "x"
        outcome = _resume_crashed_simulation_record(
            killed.record, killed.request, killed.store, killed.plan, crash_point
        )
    baseline = _serial_case(root / "baseline", monkeypatch, route == "shared")
    baseline_outcome = baseline.record.run(baseline.request)

    assert outcome.complete is True
    assert baseline_outcome.complete is True
    assert {item.state for item in killed.store.scan().items} == {"complete"}
    _assert_no_staged_files(killed.target_directory)
    assert _comparable_results(killed.store) == _comparable_results(baseline.store)
    assert _comparable_results(killed.store) != []


@_needs_fork
@pytest.mark.timeout(180)
def test_serial_publication_killed_mid_write_resumes_like_an_uninterrupted_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A SIGKILL inside any staged write leaves nothing a reader trusts, and resume completes.

    Every boundary, on both build routes, killed inside its write; ``after-link``
    applies to ``runtime_inputs``, which stages through hard-link publication.
    """
    cases = [
        (boundary, route, phase)
        for boundary in _DURABLE_BOUNDARIES
        for route in ("shared", "private")
        for phase in ("mid-write", "after-link")
        if not (phase == "after-link" and boundary != "runtime_inputs")
    ]
    _check_every_case(
        tmp_path, cases, lambda root, *case: _serial_kill_case(root, monkeypatch, *case)
    )


def _fresh_native_execution(_plan, _options, _commands, _access) -> NativeExecution:
    # Binding the snapshot rewrites the executable path, so each attempt needs its own.
    native = NativeExecution()
    runtime = native.build_root / "data/stimulus.bin"
    runtime.parent.mkdir()
    runtime.write_bytes(b"authenticated runtime input")
    return native


def _coverage_case(root: Path, *, run_cwd: str | None = None):
    root.mkdir()
    plan, target = _coverage_simulation_record_plan(root, runtime_input=True, run_cwd=run_cwd)
    record = SimulationRecord(
        CoverageAggregateExecutor(
            plans={target.handle.identity: target}, execution_factory=_fresh_native_execution
        )
    )
    invocation = root / "reports" / "1"
    invocation.mkdir(parents=True)
    policy = SimulationRecordPolicy()
    request = NewSimulationRecordRunRequest(
        plan, root, invocation.parent, policy, invocation, _admission()
    )
    store = SimulationRecordStore(invocation / "targets/sim_0/record")
    resume = NewSimulationRecordRunRequest(
        plan,
        root,
        invocation.parent,
        policy,
        record_directory=store.root,
        invocation_directory=invocation,
        admission=_admission(),
    )
    return record, request, resume, store, invocation / "targets" / "sim_0"


def _coverage_kill_case(root: Path, boundary: str, phase: str) -> None:
    root.mkdir()
    side_file = root / "side.txt"
    kill = _KillAtWrite(boundary, phase, side_file)
    record, request, resume, store, target_directory = _coverage_case(root / "killed")
    with inject_faults(kill):
        _run_killed(lambda: record.run(request), root / "trace.txt")
        _assert_killed_inside_the_write(
            side_file, phase, target_directory, staging=_staging_of(boundary)
        )
        outcome = record.run(resume)
    base_record, base_request, _resume, base_store, _target = _coverage_case(root / "baseline")
    baseline = base_record.run(base_request)

    assert outcome.complete is True
    assert baseline.complete is True
    assert {item.state for item in store.scan().items} == {"complete"}
    _assert_no_staged_files(target_directory)
    assert _comparable_results(store, per_root=True) == _comparable_results(
        base_store, per_root=True
    )
    assert _comparable_results(store) != []


@_needs_fork
def test_coverage_aggregate_killed_mid_write_resumes(tmp_path: Path) -> None:
    """The coverage aggregate's staged writes survive a SIGKILL like the serial executor's."""
    cases = [
        (boundary, phase)
        for boundary in ("simulation_attempt", "runtime_inputs", "coverage_reference")
        for phase in ("mid-write", "after-link")
        if not (phase == "after-link" and boundary == "simulation_attempt")
    ]
    _check_every_case(tmp_path, cases, _coverage_kill_case)


def _pre_sim_kill_case(root: Path, monkeypatch: pytest.MonkeyPatch, access: str) -> None:
    root.mkdir()
    from tests.flows.sim.test_endpoint_record_lifecycle import _successful_pre_sim_record

    side_file = root / "side.txt"
    kill = _KillAtWrite("pre_sim_evidence", "mid-write", side_file)
    with inject_faults(kill):
        _run_killed(
            lambda: _successful_pre_sim_record(root, monkeypatch, access), root / "trace.txt"
        )
    invocation = root / "reports/1"
    store = SimulationRecordStore(invocation / "targets/sim/record")
    _assert_killed_inside_the_write(side_file, "mid-write", invocation, staging=(_STAGED, ".tmp"))
    # The worker's patches died with it: the resume in this process needs its own.
    from tests.flows.sim.simulation_record_test_support import _handle

    monkeypatch.setattr(
        "booley.flows.sim.execution.record_executor.TargetCatalog.build",
        lambda _root: SimpleNamespace(select=lambda *_args, **_kwargs: _handle(root / "project")),
    )
    monkeypatch.setattr(
        "booley.flows.sim.execution.record_executor.simulation_target_environment",
        lambda _handle: {},
    )

    report = store.root.parent / "simulation.json"
    assert collect_pre_sim_firings(report) == ()
    assert store.scan().interrupted
    resumed, counters = _resume_real_hook_crash(root, invocation, store)
    assert counters["launch"] == 1
    assert len(resumed.pre_sim_firings) == 1
    assert all(
        firing.document["stdout_tail"] == "hook-out\n" for firing in resumed.pre_sim_firings
    )
    assert collect_pre_sim_firings(report) != ()
    _assert_no_staged_files(invocation)


@_needs_fork
def test_pre_sim_evidence_killed_mid_write_resumes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A SIGKILL inside a Pre-Sim firing's evidence write leaves no firing, and resume reruns it."""
    _check_every_case(
        tmp_path,
        [("immutable",), ("legacy-per-test",)],
        lambda root, access: _pre_sim_kill_case(root, monkeypatch, access),
    )


def _write_projection(path: Path) -> None:
    write_compatibility_projection(path, {"target": "sim"}, acceptance_committed=True)


@_needs_fork
def test_compatibility_projection_killed_mid_write_is_retryable(tmp_path: Path) -> None:
    """Guard: the projection is replaced atomically, so a kill mid-write leaves no partial file."""
    path = tmp_path / "simulation.json"
    side_file = tmp_path / "side.txt"
    kill = _KillAtWrite("compatibility_projection", "mid-write", side_file)

    with inject_faults(kill):
        _run_killed(lambda: _write_projection(path), tmp_path / "trace.txt")
        _assert_killed_inside_the_write(side_file, "mid-write", tmp_path, staging=(".tmp",))
        assert not path.exists()
        _write_projection(path)

    assert json.loads(path.read_text(encoding="utf-8")) == {"complete": True, "target": "sim"}


def test_compatibility_projection_boundary_is_retryable(tmp_path: Path) -> None:
    # The ``before:`` side is the arm point of the killed-mid-write test above.
    path = tmp_path / "simulation.json"
    crash_point = "after:compatibility_projection"
    crash = _CrashOnce(crash_point)

    with inject_faults(crash):
        with pytest.raises(_InjectedProcessDeath, match=crash_point):
            _write_projection(path)
        _write_projection(path)

    assert json.loads(path.read_text(encoding="utf-8")) == {"complete": True, "target": "sim"}


def test_invalid_committed_result_fails_closed_before_executor_entry(tmp_path: Path) -> None:
    document = _manifest()
    document.pop("fingerprints")
    manifest = finalize_manifest(document)
    plan = create_simulation_record_plan(manifest)
    invocation = tmp_path / "reports" / "000001"
    store = SimulationRecordStore(invocation / "targets" / "sim" / "record")
    store.publish_manifest(manifest)
    from booley.flows.sim.record.checkpoint import SimulationCheckpointWriter

    SimulationCheckpointWriter.open(
        store.root.parent, manifest, manifest_path=store.manifest_path, checkout_root=tmp_path
    ).publish_initial()
    sim_json = store.root.parent / "simulation.json"
    doc = json.loads(sim_json.read_text(encoding="utf-8"))
    doc["checkpoint"]["work_items"][0]["state"] = "complete"
    doc["checkpoint"]["work_items"][0]["result"] = None
    sim_json.write_text(json.dumps(doc), encoding="utf-8")
    entered: list[str] = []

    class MustNotExecute:
        def execute(self, request):
            entered.append(request.attempt_id)
            raise AssertionError("invalid Result must fail before EDA execution")

    request = NewSimulationRecordRunRequest(
        plan,
        tmp_path,
        invocation.parent,
        SimulationRecordPolicy(),
        record_directory=store.root,
        invocation_directory=invocation,
        admission=_admission(),
    )

    with pytest.raises(SimulationRecordIntegrityError):
        SimulationRecord(MustNotExecute()).run(request)  # type: ignore[arg-type]

    assert entered == []


class _FailedBuildGroup:
    artifact_paths: tuple[Path, ...] = ()

    def __init__(self, root: Path, infrastructure: bool) -> None:
        self.build_root = root
        self.infrastructure = infrastructure

    def planning_disclosure(self):
        return {}

    def compile(self):
        return SimpleNamespace(passed=False)

    def finish_build_failure(self):
        failure = (
            SimulationInfrastructureFailure("spawn", "could not spawn", detail="missing")
            if self.infrastructure
            else None
        )
        test = SimulationTestOutcome(
            name="sim",
            verdict="elab_error",
            passed=False,
            elab_failed=True,
            error_tail="compile failed",
        )
        return SimulationTargetOutcome(
            target="sim",
            target_identity="acme:lib:dut:1#sim",
            toplevel="tb",
            eda_tool="icarus",
            passed=False,
            verdict="error" if self.infrastructure else "fail",
            elapsed_s=0.1,
            tests=(test,),
            infrastructure_failure=failure,
        )


def _failed_build_plan(failure_path):
    document = _manifest()
    document.pop("fingerprints")
    document["workload"]["pre_sim_build_access"] = (  # type: ignore[index]
        "legacy-per-test" if failure_path.startswith("legacy") else "immutable"
    )
    if failure_path.startswith("legacy"):
        from tests.flows.sim.test_simulation_record_manifest_codec import _manifest_work

        workload = document["workload"]
        workload["source_recipe"]["pre_sim_commands"] = ["false"]
        document["build_variants"], document["work_items"] = _manifest_work(
            document["target"], workload["source_recipe"], workload["build_recipe"], workload
        )
    plan = create_simulation_record_plan(finalize_manifest(document))
    return plan


def _failed_build_case(tmp_path, monkeypatch, failure_path):
    plan = _failed_build_plan(failure_path)
    project = tmp_path / "project"
    project.mkdir()
    (project / "run").mkdir()
    engine_root = tmp_path / "build"
    engine_root.mkdir()
    infrastructure = failure_path.endswith("spawn")
    handle = SimpleNamespace(
        identity="acme:lib:dut:1#sim", project_root=project, selector="sim", eda_tool="icarus"
    )
    monkeypatch.setattr(
        "booley.flows.sim.execution.record_executor.TargetCatalog.build",
        lambda _root: SimpleNamespace(select=lambda *_args, **_kwargs: handle),
    )
    if failure_path.startswith("legacy"):
        status = "spawn_error" if infrastructure else "failed"
        monkeypatch.setattr(
            "booley.flows.sim.execution.record_executor.run_pre_sim_commands",
            lambda _handle, *, test_names, commands, **_kwargs: PreSimEvidence(
                commands, test_names, status, 0.1, "hook failed", 127 if infrastructure else 7
            ),
        )
    group = _FailedBuildGroup(engine_root, infrastructure)
    execution = SimpleNamespace(
        ordinary_group=lambda *_args: contextmanager(lambda: (yield group))()
    )
    executor = SimulationRecordExecutor(
        invoke=lambda *_args, **_kwargs: None,  # type: ignore[arg-type]
        execution_factory=lambda _options: execution,  # type: ignore[arg-type,return-value]
    )
    invocation = tmp_path / "reports" / "000001"
    invocation.mkdir(parents=True)
    request = NewSimulationRecordRunRequest(
        plan, project, invocation.parent, SimulationRecordPolicy(), invocation, _admission()
    )
    return executor, request, invocation


@pytest.mark.parametrize(
    "boundary",
    [
        "before:build_result",
        "after:build_result",
        "before:simulation_result",
        "after:simulation_result",
    ],
)
@pytest.mark.parametrize(
    ("failure_path", "expected_state"),
    [
        ("legacy_design", "design_failure"),
        ("legacy_spawn", "infrastructure_error"),
        ("compile_design", "design_failure"),
        ("compile_spawn", "infrastructure_error"),
    ],
)
def test_failed_build_result_publication_is_retryable_and_never_accepted(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    boundary: str,
    failure_path: str,
    expected_state: str,
) -> None:
    crash = _CrashOnce(boundary)
    executor, request, invocation = _failed_build_case(tmp_path, monkeypatch, failure_path)

    with inject_faults(crash):
        with pytest.raises(_InjectedProcessDeath):
            SimulationRecord(executor).run(request)

        store = SimulationRecordStore(invocation / "targets" / "sim" / "record")
        recovery = store.scan()
        committed = boundary == "after:simulation_result"
        assert bool(recovery.complete) is committed
        attempts = sorted(store.root.glob("work-items/*/attempts/*"))
        assert len(attempts) == 1
        result_path = attempts[0] / "private-build" / "build-result.json"
        result = json.loads(result_path.read_text()) if result_path.exists() else None
        assert result is None or result["state"] == expected_state
        if boundary.startswith("before:simulation"):
            outcome = SimulationRecord(executor).run(request)
            assert outcome.acceptance_ready is False
            assert store.scan().items[0].attempt_count == 2
        elif boundary.startswith("after:simulation"):
            outcome = SimulationRecord(executor).run(request)
            assert outcome.acceptance_ready is False
            assert store.scan().items[0].attempt_count == 1


def _new_request(tmp_path: Path) -> NewSimulationRecordRunRequest:
    """A fresh Simulation Record run request for the crash fixture manifest."""
    plan = create_simulation_record_plan(_crash_manifest())
    project, _build, _log = _crash_environment(tmp_path)
    invocation = tmp_path / "reports/000001"
    invocation.mkdir(parents=True)
    return NewSimulationRecordRunRequest(
        plan, project, invocation.parent, SimulationRecordPolicy(), invocation, _admission()
    )


@pytest.mark.parametrize("boundary", ["before:manifest_commit", "after:manifest_commit"])
def test_manifest_notification_is_committed_before_fault_checkpoint(
    tmp_path: Path, boundary: str
) -> None:
    request = _new_request(tmp_path)
    published: list[Path] = []

    def notify(path: Path) -> None:
        assert path.is_file()
        published.append(path)

    simulation_record = SimulationRecord(manifest_published=notify)
    with inject_faults(_CrashOnce(boundary)):
        with pytest.raises(_InjectedProcessDeath):
            simulation_record.publish_new(request)
        assert len(published) == (0 if boundary.startswith("before") else 1)
        if published:
            simulation_record.publish_new(request)
            assert published == [published[0], published[0]]


def test_closed_console_does_not_skip_postcommit_checkpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from booley.flows.sim.flow import SimulateFlow

    flow = SimulateFlow()
    flow._console_publication_requested = True
    stream = io.StringIO()
    stream.close()
    monkeypatch.setattr("booley.flows.sim.flow.sys.stderr", stream)
    published: list[Path] = []
    request = _new_request(tmp_path)
    # Private seam: the publisher is the Flow's own closure around the console; the crash
    # checkpoint must still run after it, and no public run crashes at that point.
    simulation_record = SimulationRecord(manifest_published=flow._manifest_publisher(published))
    with inject_faults(_CrashOnce("after:manifest_commit")), pytest.raises(_InjectedProcessDeath):
        simulation_record.publish_new(request)
    assert len(published) == 1 and published[0].is_file()


def test_baseline_disclosure_uses_exact_format_without_run_reopening_duplicates(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from booley.flows.sim.flow import SimulateFlow

    request = _new_request(tmp_path)
    baseline = replace(
        request,
        plan=create_simulation_record_plan(_baseline_disclosure_manifest(_crash_manifest())),
    )
    requests = [baseline, request]
    flow = SimulateFlow()
    published: list[Path] = []
    # Private seam: the Flow's own closure, as in the closed-console test above.
    publish = flow._manifest_publisher(published)
    # A fresh Flow retains the path without printing it.
    publish(tmp_path / "manifest.json")
    assert published == [(tmp_path / "manifest.json").resolve()]
    assert capsys.readouterr().err == ""
    published.clear()
    flow._console_publication_requested = True
    simulation_record = SimulationRecord(manifest_published=publish)
    paths = [simulation_record.publish_new(request) for request in requests]
    # Repeated publication notifications retain one recovery path per invocation.
    for request in requests:
        simulation_record.publish_new(request)
    # A new successful publication at the same destination needs no repeated pointer.
    paths[0].unlink()
    simulation_record.publish_new(requests[0])
    assert paths[0].is_file()
    assert len(set(paths)) == 2
    assert paths[0].parent.name == "sim%40baseline-abc123"
    assert capsys.readouterr().err == "".join(
        f"Simulation Record manifest: {path.resolve()}\n" for path in paths
    )
    for request in requests:
        # Private seam: no public entry point reopens a published Simulation Record without
        # running it, and that reopening must not announce the manifest again.
        simulation_record._open_simulation_record(request)
    assert capsys.readouterr().err == ""
    assert published == paths


def _baseline_disclosure_manifest(manifest):
    document = json.loads(canonical_json_bytes(manifest.document))
    document.pop("fingerprints")
    document["target"]["role"] = "cycle_count_baseline"
    for item in document["work_items"]:
        item["target"] = document["target"]
        item["role"] = "cycle_count_baseline"
        identity = {
            key: value
            for key, value in item.items()
            if key not in {"work_item_id", "fingerprint_sha256"}
        }
        fingerprint = (
            "sha256:" + hashlib.sha256(canonical_json_bytes(identity).rstrip(b"\n")).hexdigest()
        )
        item["fingerprint_sha256"] = fingerprint
        item["work_item_id"] = (
            f"item:{item['ordinal']:04d}:{fingerprint.removeprefix('sha256:')[:16]}"
        )
    return finalize_manifest(document)


def _resume_real_hook_crash(tmp_path, invocation, store):
    from tests.flows.sim.simulation_record_test_support import _executor, _legacy_disclosures

    manifest = store.load_manifest()
    project = tmp_path / "project"
    destination = invocation.parent / "2"
    destination.mkdir()
    counters = {"compile": 0, "durable_reuse": 0, "launch": 0}
    resumed = SimulationRecord(
        _executor(tmp_path / "build", counters, disclosures=_legacy_disclosures())
    ).run(
        NewSimulationRecordRunRequest(
            create_simulation_record_plan(manifest),
            project,
            invocation.parent,
            SimulationRecordPolicy(),
            record_directory=store.root,
            invocation_directory=destination,
            admission=_admission(),
        )
    )
    return resumed, counters


@pytest.mark.parametrize("access", ["immutable", "legacy-per-test"])
@pytest.mark.parametrize("side", ["before", "after"])
def test_process_death_at_actual_hook_publication_recovers_immutable_evidence(
    tmp_path, monkeypatch, access, side
):
    from tests.flows.sim.test_endpoint_record_lifecycle import _successful_pre_sim_record

    crash = _CrashOnce(f"{side}:pre_sim_evidence")
    with inject_faults(crash), pytest.raises(_InjectedProcessDeath):
        _successful_pre_sim_record(tmp_path, monkeypatch, access)
    assert crash.tripped
    invocation = tmp_path / "reports/1"
    store = SimulationRecordStore(invocation / "targets/sim/record")
    report = store.root.parent / "simulation.json"
    old = collect_pre_sim_firings(report)
    assert len(old) == int(side == "after")
    assert store.scan().interrupted
    before_bytes = {firing.path: firing.path.read_bytes() for firing in old}
    resumed, counters = _resume_real_hook_crash(tmp_path, invocation, store)
    assert counters["launch"] == 1
    assert len(resumed.current_pre_sim_keys) == 1
    assert len(resumed.pre_sim_firings) == 1 + len(old)
    assert all(path.read_bytes() == raw for path, raw in before_bytes.items())
    assert all(
        firing.document["stdout_tail"] == "hook-out\n" for firing in resumed.pre_sim_firings
    )
    for name in ("attempt.json", "result.json", "summary.json", "manifest.json"):
        for legacy in tuple(store.root.rglob(name)):
            legacy.unlink()
    collected = collect_pre_sim_firings(report)
    assert [firing.key for firing in collected] == [f.key for f in resumed.pre_sim_firings]
    assert [firing.terminal for firing in collected] == [False] * len(old) + [True]


def test_result_commit_and_scan_trust_evidence_changed_after_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Booley's own published evidence is trusted on commit and on every scan."""

    def change_published_evidence(boundary: str) -> None:
        # Rewrite a bundle artifact after verification at launch.
        if boundary == "after:execution_evidence":
            for path in case.store.root.glob("build-variants/*/attempts/*/simv"):
                path.chmod(0o600)
                path.write_bytes(b"changed image")

    case = _serial_case(tmp_path / "case", monkeypatch, True)
    with inject_faults(change_published_evidence):
        outcome = case.record.run(case.request)

    assert outcome.complete is True
    assert [item.state for item in case.store.scan().items] == ["complete"]


def test_checkpoint_decode_and_active_attempt_guards(tmp_path: Path) -> None:
    """Checkpoint decoder refuses missing checkpoint, bad digest, and malformed active_attempt."""
    from booley.flows.sim.record import checkpoint as cp_mod
    from booley.flows.sim.record.projection import SIMULATION_PROJECTION_SCHEMA

    document = _manifest()
    document.pop("fingerprints")
    manifest = finalize_manifest(document)
    plan = create_simulation_record_plan(manifest)
    invocation = tmp_path / "reports" / "000001"
    request = NewSimulationRecordRunRequest(
        plan,
        tmp_path,
        invocation.parent,
        SimulationRecordPolicy(),
        invocation_directory=invocation,
        admission=_admission(),
    )
    sim_json = SimulationRecord().publish_new(request)
    base_doc = json.loads(sim_json.read_text(encoding="utf-8"))

    with pytest.raises(SimulationRecordIntegrityError, match="no versioned checkpoint"):
        cp_mod.decode_simulation_checkpoint(
            {"$schema": SIMULATION_PROJECTION_SCHEMA, "complete": False}
        )
    bad_digest = json.loads(json.dumps(base_doc))
    bad_digest["checkpoint"]["manifest_sha256"] = "0" * 64
    with pytest.raises(SimulationRecordIntegrityError, match="digest disagrees"):
        cp_mod.checkpoint_manifest(cp_mod.decode_simulation_checkpoint(bad_digest))

    bad_act = json.loads(json.dumps(base_doc))
    bad_act["checkpoint"]["work_items"][0].update(
        state="running", attempt_count=1, active_attempt={}
    )
    with pytest.raises(SimulationRecordIntegrityError, match="active_attempt missing"):
        cp_mod.decode_simulation_checkpoint(bad_act)

    omitted_act = json.loads(json.dumps(base_doc))
    omitted_act["checkpoint"]["work_items"][0].update(state="running", attempt_count=1)
    omitted_act["checkpoint"]["work_items"][0].pop("active_attempt")
    rec_omitted = cp_mod.decode_simulation_checkpoint(omitted_act)
    assert rec_omitted.interrupted == (manifest.document["work_items"][0]["work_item_id"],)
    cp_mod._reconcile_items(omitted_act["checkpoint"]["work_items"], rec_omitted.items)

    sim_json.write_text('{"corrupt":', encoding="utf-8")
    with pytest.raises(SimulationRecordIntegrityError):
        SimulationRecord().publish_new(request)
    assert sim_json.read_text(encoding="utf-8") == '{"corrupt":'


def test_coordinator_coexistence_symlink_and_v4_guards(tmp_path: Path) -> None:
    """Coexistence check, uncommitted result cleanup, and complete v4 handling fail closed."""
    from booley.flows.sim.record import coordinator as coord_mod
    from booley.flows.sim.record.projection import SIMULATION_PROJECTION_SCHEMA
    from tests.flows.sim import simulation_record_test_support as support

    (tmp_path / "run").mkdir()
    document = _manifest()
    document.pop("fingerprints")
    manifest = finalize_manifest(document)
    plan = create_simulation_record_plan(manifest)
    invocation = tmp_path / "reports" / "000001"
    store = SimulationRecordStore(invocation / "targets" / "sim" / "record")
    request = NewSimulationRecordRunRequest(
        plan,
        tmp_path,
        invocation.parent,
        SimulationRecordPolicy(),
        invocation_directory=invocation,
        admission=_admission(),
    )
    sim_json = SimulationRecord().publish_new(request)
    base_doc = json.loads(sim_json.read_text(encoding="utf-8"))

    sim_json.unlink()
    with pytest.raises(SimulationRecordIntegrityError):
        coord_mod._recover_final_checkpoint(store, manifest)
    mismatch = json.loads(json.dumps(base_doc))
    mismatch["checkpoint"]["simulation_record_id"] = "00000000-0000-4000-8000-000000000000"
    sim_json.write_text(json.dumps(mismatch), encoding="utf-8")
    with pytest.raises(SimulationRecordIntegrityError, match="disagrees with manifest"):
        coord_mod._recover_final_checkpoint(store, manifest)

    wid = str(manifest.document["work_items"][0]["work_item_id"])  # type: ignore[index]
    _assert_uncommitted_result_symlink_rejected(
        tmp_path, store, wid, manifest.document["work_items"]
    )

    sim_json.write_text(json.dumps(base_doc), encoding="utf-8")
    SimulationRecord(support._NoEdaExecutor()).run(request)
    legacy_v4 = {
        "$schema": SIMULATION_PROJECTION_SCHEMA,
        "flow": "sim",
        "mode": "simulate",
        "target": "sim",
        "target_identity": "a:b:c:1#sim",
        "passed": True,
        "inconclusive": False,
        "tests": [],
        "test_runs": [],
        "simulation_record_id": manifest.document["simulation_record_id"],
        "simulation_record_manifest": {},
        "complete": True,
    }
    sim_json.write_bytes(json.dumps(legacy_v4).encode("utf-8"))
    with pytest.raises(SimulationRecordIntegrityError, match="no versioned checkpoint"):
        SimulationRecord(support._NoEdaExecutor()).run(request)
    SimulationRecord().publish_new(request)
    assert json.loads(sim_json.read_text(encoding="utf-8")) == legacy_v4
    with pytest.raises(SimulationRecordIntegrityError, match="no versioned checkpoint"):
        coord_mod._recover_final_checkpoint(store, manifest)

    elab_doc = {"flow": "sim", "mode": "elab_only", "target": "sim", "passed": True}
    sim_json.write_bytes(json.dumps(elab_doc).encode("utf-8"))
    with pytest.raises(SimulationRecordIntegrityError):
        coord_mod._recover_final_checkpoint(store, manifest)

    _assert_probe_and_work_items_symlinks_rejected(tmp_path, store, request)


def _assert_probe_and_work_items_symlinks_rejected(
    tmp_path: Path, store: SimulationRecordStore, request: NewSimulationRecordRunRequest
) -> None:
    import shutil

    from booley.flows.sim.record import coordinator as coord_mod
    from booley.flows.sim.record.checkpoint import probe_simulation_checkpoint

    sim_json = store.root.parent / "simulation.json"
    outside_sim = tmp_path / "outside_sim.json"
    outside_sim.write_bytes(b"{}\n")
    sim_json.unlink()
    try:
        sim_json.symlink_to(outside_sim)
    except OSError:
        return
    with pytest.raises(SimulationRecordIntegrityError, match="must not contain links"):
        probe_simulation_checkpoint(sim_json)
    with pytest.raises(SimulationRecordIntegrityError, match="must not contain links"):
        coord_mod._recover_final_checkpoint(store, request.plan.manifest)
    sim_json.unlink()

    outside_dir = tmp_path / "missing_work_items"
    work_items = store.root / "work-items"
    if work_items.exists():
        shutil.rmtree(work_items)
    try:
        work_items.symlink_to(outside_dir, target_is_directory=True)
    except OSError:
        return
    assert not work_items.exists()
    with pytest.raises(SimulationRecordIntegrityError):
        SimulationRecord().publish_new(request)
    work_items.unlink()


def _assert_uncommitted_result_symlink_rejected(
    tmp_path: Path, store: SimulationRecordStore, wid: str, work_items: object
) -> None:
    from booley.flows.sim.record import coordinator as coord_mod

    outside = tmp_path / "outside.json"
    outside.write_text("keep", encoding="utf-8")
    res_path = store.work_item_directory(wid) / "result.json"
    res_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        res_path.symlink_to(outside)
    except OSError:
        return
    if os.name != "nt":
        outside.chmod(0o400)
    with pytest.raises(SimulationRecordIntegrityError, match="must not contain links"):
        coord_mod._clear_uncommitted_results(store, work_items)  # type: ignore[arg-type]
    assert outside.read_text(encoding="utf-8") == "keep"
    if os.name != "nt":
        assert (outside.stat().st_mode & 0o777) == 0o400
        outside.chmod(0o600)
    res_path.unlink()
