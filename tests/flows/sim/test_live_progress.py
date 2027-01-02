"""Active Simulation lifecycle observations at the persisted execution seam."""

import json
from unittest.mock import patch

import pytest

from booley.flows.base import SubprocessResult
from booley.flows.progress_lifecycle import progress_document
from booley.flows.sim.adapter_transport import AdapterResult
from booley.flows.sim.execution import SimulationExecution, SimulationOptions
from booley.flows.sim.live_progress import (
    LiveProgressSink,
    attempt_scope,
    install_progress,
    observe_stage,
    publish_checkpoint,
)
from tests.booley_checkouts_support import commit_all, init_repo, isolate_git
from tests.conftest import symlink_or_skip
from tests.flows.sim.leased_session import canned_build_session
from tests.flows.sim.prepared_group import run_prepared_group
from tests.flows.sim.simulation_record_boundary import (
    FAIL_PROCESS,
    PASS_PROCESS,
    run_simulation_record_sim,
)
from tests.flows.sim.test_execution_engine import (
    _compile_surface_patch,
    _handle,
    _inspection,
    _prepared,
    _write_transport,
)
from tests.target_test_support import write_sim_preview_project
from tests.time_budget import hang_guard_s


@pytest.fixture(autouse=True)
def _current_run(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BOOLEY_RUN_ID", "current-run")


def test_authenticated_build_publishes_execution_before_blocking_invoker(tmp_path, monkeypatch):
    handle = _handle(tmp_path)
    prepared = _prepared(handle, cocotb=False)
    path = tmp_path / "reports/sim/1/progress.json"
    sink = LiveProgressSink(path, tmp_path, "current-run")
    observations = []

    def invoke(command, *, timeout):
        del timeout
        document = json.loads(path.read_text(encoding="utf-8"))
        observations.append(document)
        assert document["complete"] is False
        assert document["pending_targets"] == ["sim"]
        stage = document["active"][0]
        if "BOOLEY_BUILD_STAGE" in command[-1]:
            assert stage["stage"] == "building"
            return SubprocessResult(returncode=0, stdout="BOOLEY_BUILD_STAGE token=abc123 rc=0\n")
        assert document["phase"] == "running"
        assert stage["stage"] == "executing"
        assert stage["log"]["live"] is True
        assert (tmp_path / stage["log"]["path"]).is_file()
        _write_transport(
            handle,
            prepared,
            (),
            AdapterResult(passed=True, inconclusive=False, sva_errors=0, tests=()),
        )
        return SubprocessResult(returncode=0)

    execution = SimulationExecution(invoke=invoke, options=SimulationOptions())
    with (
        install_progress(sink),
        canned_build_session(),
        _compile_surface_patch(handle),
        patch(
            "booley.flows.sim.execution.engine.TargetCatalog.build",
            return_value=_inspection(cocotb=False),
        ),
        patch("booley.flows.sim.execution.engine.prepare_simulation_build", return_value=prepared),
        patch("booley.flows.sim.execution.engine.new_attempt_token", return_value="abc123"),
    ):
        publish_checkpoint(
            path,
            progress_document(
                flow="sim",
                run_id="current-run",
                phase="starting",
                targets=["sim"],
                completed_targets=[],
                detail={},
                extra={"mode": "simulate"},
            ),
        )
        outcome = run_prepared_group(
            execution, handle, attempt_root=handle.project_root / "attempt", copy_build_root=True
        )
    assert outcome.passed
    assert len(observations) == 2


def _observe_log(target, root, project, *, stage="executing", token="owned"):
    """Observe *stage* of *target* with a fresh owned run log under *root*."""
    from booley.flows.sim.live_progress import prepare_attempt_log

    log = prepare_attempt_log(root, target, token, project)
    observe_stage(target, stage, evidence_root=root, attempt_token=token, log=log)


def _checkpoint(path, *, completed=(), coverage=False, phase="starting"):
    publish_checkpoint(
        path,
        progress_document(
            flow="sim",
            run_id="current-run",
            phase=phase,
            targets=["active", "sim"],
            completed_targets=completed,
            detail={"active": {"verdict": "pass"}} if completed else {},
            extra={"mode": "simulate", "coverage": coverage},
        ),
    )


def test_concurrent_attempts_retain_results_and_close_before_late_event(tmp_path, monkeypatch):  # noqa: PLR0915 — one bounded interleaving verifies preserved checkpoints and terminal closure
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier, Event

    path = tmp_path / "progress.json"
    sink = LiveProgressSink(path, tmp_path, "current-run")
    both = Barrier(3, timeout=hang_guard_s())
    first_release, second_release = Event(), Event()
    writes = []
    from booley.flows.sim import live_progress

    original = live_progress.write_progress_json

    def publish(path, document):
        writes.append("active" in document)
        original(path, document)

    monkeypatch.setattr(live_progress, "write_progress_json", publish)

    def worker(name, release):
        item = live_progress.WorkItemScope(name, name, lambda _tests: (f"{name}@1",))
        with (
            install_progress(sink),
            attempt_scope(name, attempt_id=name, work_item=item),
            live_progress.watch_test_runs(None),
        ):
            observe_stage(name, "executing")
            both.wait()
            assert release.wait(hang_guard_s())
            observe_stage(name, "building")

    with install_progress(sink), ThreadPoolExecutor(max_workers=2) as pool:
        _checkpoint(path, completed=["active"], coverage=True)
        sink.count_test_runs(
            {name: live_progress.WorkItemProgress(name, 1) for name in ("one", "two")}
        )
        first = pool.submit(worker, "one", first_release)
        second = pool.submit(worker, "two", second_release)
        try:
            both.wait()
            _checkpoint(path, completed=["active"], coverage=True)
            doc = json.loads(path.read_text())
            assert doc["phase"] == "running" and len(doc["active"]) == 2
            assert doc["coverage"] is True and doc["completed_targets"] == ["active"]
            assert doc["detail"]["active"] == {"verdict": "pass"}
            assert {run["name"] for run in doc["test_runs"]["running_named"]} == {"one@1", "two@1"}
            first_release.set()
            first.result(timeout=hang_guard_s())
            sink.count_test_runs({"one": live_progress.WorkItemProgress("one", 1, 1)})
            doc = json.loads(path.read_text())
            assert doc["phase"] == "running" and len(doc["active"]) == 1
            runs = doc["test_runs"]
            assert (runs["total"], runs["finished"], runs["running"]) == (2, 1, 1)
            _checkpoint(path, completed=["active"], coverage=True, phase="aborted")
            second_release.set()
            second.result(timeout=hang_guard_s())
            final = json.loads(path.read_text())
            assert final["phase"] == "aborted" and "active" not in final
            assert len(writes) <= 13
        finally:
            first_release.set()
            second_release.set()


def test_terminal_retry_remains_possible_after_event_admission_closes(tmp_path, monkeypatch):
    from booley.flows.progress_lifecycle import ProgressLifecycle, ProgressPublicationError
    from booley.flows.sim import live_progress

    path = tmp_path / "progress.json"
    original = live_progress.write_progress_json

    def publish(path, document, **kwargs):
        if document["phase"] == "complete":
            observe_stage("sim", "executing")
            raise OSError("terminal disk failure")
        original(path, document, **kwargs)

    monkeypatch.setattr(live_progress, "write_progress_json", publish)
    with install_progress(LiveProgressSink(path, tmp_path, "current-run")):
        _checkpoint(path)
        with (
            pytest.raises(ProgressPublicationError),
            ProgressLifecycle(lambda phase: _checkpoint(path, phase=phase)) as lifecycle,
        ):
            lifecycle.complete()
        observe_stage("sim", "executing")
    assert json.loads(path.read_text())["phase"] == "aborted"
    assert "active" not in json.loads(path.read_text())


def test_advisory_write_failures_retry_without_changing_checkpoint_authority(
    tmp_path, monkeypatch
):
    from booley.flows.sim import live_progress

    path = tmp_path / "progress.json"
    sink = LiveProgressSink(path, tmp_path, "current-run")
    original = live_progress.write_progress_json
    errors = iter([TimeoutError("timed out"), ValueError("invalid progress"), OSError("full")])

    def publish(path, document):
        if "active" in document:
            error = next(errors, None)
            if error is not None:
                raise error
        original(path, document)

    monkeypatch.setattr(live_progress, "write_progress_json", publish)
    with install_progress(sink):
        _checkpoint(path, completed=["active"])
        for stage in ("preparing", "building", "executing", "postprocessing"):
            observe_stage("sim", stage)
        doc = json.loads(path.read_text())
        assert doc["phase"] == "running"
        assert doc["completed_targets"] == ["active"]
        assert doc["observation_health"]["error"] == "OSError: full"
        _checkpoint(path, completed=["active"], phase="complete")
    assert json.loads(path.read_text())["complete"] is True


@pytest.mark.parametrize("link_kind", ["symlink", "hardlink"])
def test_active_pointer_requires_exact_owned_root_token_and_header(
    tmp_path, monkeypatch, link_kind
):

    path = tmp_path / "progress.json"
    root = tmp_path / "current"
    other = tmp_path / "older"
    root.mkdir()
    other.mkdir()
    sink = LiveProgressSink(path, tmp_path, "current-run")
    with install_progress(sink), attempt_scope("sim"):
        _checkpoint(path)
        _observe_log("sim", root, tmp_path, stage="preparing")
        observe_stage("sim", "executing", evidence_root=root, attempt_token="owned")
        assert json.loads(path.read_text())["active"][0]["log"]["live"] is True
        (other / "run.log").write_text((root / "run.log").read_text())
        for invalid_root, token in ((other, "owned"), (root, "stale")):
            observe_stage("sim", "executing", evidence_root=invalid_root, attempt_token=token)
            assert "log" not in json.loads(path.read_text())["active"][0]
        (root / "run.log").write_text("[BOOLEY RUN_LOG] run=foreign flow=sim target=sim\n")
        observe_stage("sim", "executing", evidence_root=root, attempt_token="owned")
        assert "log" not in json.loads(path.read_text())["active"][0]
        (root / "run.log").unlink()
        observe_stage("sim", "executing", evidence_root=root, attempt_token="owned")
        assert "log" not in json.loads(path.read_text())["active"][0]
        protected = tmp_path / "protected"
        protected.write_text("unchanged")
        if link_kind == "hardlink":
            (root / "run.log").hardlink_to(protected)
        else:
            symlink_or_skip(root / "run.log", protected)
        with attempt_scope("sim", attempt_id="unsafe"):
            _observe_log("sim", root, tmp_path)
            active = json.loads(path.read_text())["active"][-1]
            assert active["stage"] == "executing"
            assert protected.read_text() == "unchanged"
            assert sink.error is not None
            assert "log" not in active


def test_ephemeral_baseline_is_removed_before_cleanup_and_never_completes_candidate(
    tmp_path, monkeypatch
):

    project = tmp_path / "project"
    project.mkdir()
    baseline = tmp_path / "baseline"
    baseline.mkdir()
    path = project / "progress.json"
    with install_progress(LiveProgressSink(path, project, "current-run")):
        _checkpoint(path)
        with attempt_scope(
            "older_target", role="baseline", revision="abc", ephemeral_root=baseline
        ):
            _observe_log("older_target", baseline, project, token="baseline")
            doc = json.loads(path.read_text())
            assert doc["phase"] == "baseline"
            assert doc["active"][0]["revision"] == "abc"
            assert doc["active"][0]["log"]["path"] == str(baseline / "run.log")
            assert doc["completed_targets"] == []
        assert "active" not in json.loads(path.read_text())


@pytest.mark.parametrize("origin_phase", ["running", "starting"])
def test_reap_removes_active_pointers(tmp_path, origin_phase):
    from booley.flows.progress_lifecycle import repair_progress_after_reap, write_progress_json

    root = tmp_path / "reports"
    path = root / "sim/1/progress.json"
    document = progress_document(
        flow="sim",
        run_id="killed",
        phase=origin_phase,
        targets=["sim"],
        completed_targets=[],
        detail={},
        extra={
            "coverage": True,
            "active": [{"stage": "executing", "log": {"path": "old/run.log", "live": True}}],
        },
    )
    write_progress_json(path, document)
    assert not repair_progress_after_reap([root], "sim", "other-run")
    assert repair_progress_after_reap([root], "sim", "killed")
    repaired = json.loads(path.read_text())
    assert repaired["phase"] == "aborted" and "active" not in repaired


def test_coverage_build_and_launch_stages_survive_observation_failure(tmp_path, monkeypatch):
    from booley.flows.sim import live_progress
    from tests.flows.sim.test_verilator_coverage_execution import (
        _built_coverage,
        _execution_fixture,
        _run_request,
    )

    execution, target, raw, _captured = _execution_fixture(tmp_path, monkeypatch)
    path = tmp_path / "progress.json"
    # Private seam: `_invoke` is the tool-process spawn; the public run API takes no spawner.
    original_invoke = execution._invoke
    seen = []

    def invoke(command, *, timeout, cwd=None):
        if command != ["verilator", "--version"]:
            document = json.loads(path.read_text())
            active = document["active"][0]
            seen.append(active["stage"])
            assert active["log"]["live"] is True
            assert document["complete"] is False and document["coverage"] is True
        return original_invoke(command, timeout=timeout)

    execution._invoke = invoke
    sink = LiveProgressSink(path, tmp_path, "current-run")
    with install_progress(sink), attempt_scope("sim", identity=target.identity):
        _checkpoint(path, coverage=True)
        with _built_coverage(execution, target) as build:
            run = execution.run(_run_request(target, raw))
            original_write = live_progress.write_progress_json

            def failing_write(path, document):
                if "active" in document:
                    raise ValueError("advisory progress write failed")
                original_write(path, document)

            monkeypatch.setattr(live_progress, "write_progress_json", failing_write)
            execution._invoke = original_invoke
            retry = execution.run(_run_request(target, raw))
        _checkpoint(path, phase="complete", coverage=True)
    assert build.success is True
    assert run == retry
    assert run.verdict == "pass" and raw.exists()
    assert seen == ["building", "executing"]
    assert sink.error is not None


def test_failed_mandatory_checkpoint_does_not_become_worker_base(tmp_path, monkeypatch):
    from booley.flows.sim import live_progress

    path = tmp_path / "progress.json"
    original = live_progress.write_progress_json
    with install_progress(LiveProgressSink(path, tmp_path, "current-run")):
        _checkpoint(path)

        def publish(path, document):
            if "active" not in document:
                raise OSError("required checkpoint unavailable")
            original(path, document)

        monkeypatch.setattr(live_progress, "write_progress_json", publish)
        with pytest.raises(OSError):
            _checkpoint(path, completed=["active"])
        observe_stage("sim", "executing")
        document = json.loads(path.read_text())
        assert document["completed_targets"] == []
        assert document["detail"] == {}


def test_hdl_backend_exceptions_are_visible_before_child_completion(tmp_path, monkeypatch):
    import os
    import subprocess
    import sys
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from booley.flows.run_log import begin_run_log
    from booley.flows.sim.backends import shared
    from booley.flows.sim.backends.supervision import SimulatorLaunch, run_supervised

    evidence = tmp_path / "evidence"
    evidence.mkdir()
    log = begin_run_log(evidence, flow="sim", target="sim", run="hdl-live")
    observed = Event()
    children = []
    popen = subprocess.Popen
    observe = shared.RunLogProgress.observe

    def spawn(*args, **kwargs):
        child = popen(*args, **kwargs, stdin=subprocess.PIPE)
        children.append(child)
        return child

    def observe_line(progress, line):
        observe(progress, line)
        observed.set()

    monkeypatch.setattr(subprocess, "Popen", spawn)
    monkeypatch.setattr(shared, "RUN_LOG_PROGRESS_INTERVAL_S", 0)
    monkeypatch.setattr(shared.RunLogProgress, "observe", observe_line)
    command = [
        sys.executable,
        "-u",
        "-c",
        "import sys; print('CPU exception handler'); sys.stdin.readline()",
    ]
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(
            run_supervised,
            SimulatorLaunch(
                label="Verilator",
                command=command,
                run_cwd=tmp_path,
                env=os.environ.copy(),
                timeout_s=hang_guard_s(),
                work_dir=evidence,
            ),
        )
        try:
            assert observed.wait(hang_guard_s())
            assert not future.done()
            assert "CPU exception handler" in log.read_text()
            assert "run=hdl-live" in log.read_text()
        finally:
            if children:
                children[0].stdin.write("release\n")
                children[0].stdin.flush()
                children[0].stdin.close()
            future.result(timeout=hang_guard_s())


def test_nested_same_attempt_retains_active_log_until_owning_scope_exits(tmp_path, monkeypatch):

    path = tmp_path / "progress.json"
    root = tmp_path / "evidence"
    root.mkdir()
    with install_progress(LiveProgressSink(path, tmp_path, "current-run")):
        _checkpoint(path)
        with attempt_scope("sim", attempt_id="durable-attempt"):
            with attempt_scope("sim"):
                _observe_log("sim", root, tmp_path)
            observe_stage("sim", "postprocessing", evidence_root=root, attempt_token="owned")
            document = json.loads(path.read_text())
            assert len(document["active"]) == 1
            assert document["active"][0]["log"]["live"] is True
            assert document["active"][0]["attempt_id"] == "durable-attempt"
        assert "active" not in json.loads(path.read_text())


def test_symlinked_project_uses_canonical_owned_evidence_root(tmp_path, monkeypatch):

    project = tmp_path / "project"
    evidence = project / "build"
    evidence.mkdir(parents=True)
    alias = tmp_path / "alias"
    symlink_or_skip(alias, project, target_is_directory=True)
    path = project / "progress.json"
    sink = LiveProgressSink(path, alias, "current-run")
    with install_progress(sink), attempt_scope("sim"):
        _checkpoint(path)
        _observe_log("sim", evidence, project)
        document = json.loads(path.read_text())
        assert document["active"][0]["log"]["path"] == str(
            (evidence / "run.log").relative_to(project)
        )
        assert sink.error is None


def test_baseline_under_symlinked_temporary_root_uses_exact_canonical_pointer(
    tmp_path, monkeypatch
):

    project = tmp_path / "project"
    project.mkdir()
    baseline = tmp_path / "temporary" / "baseline"
    baseline.mkdir(parents=True)
    alias = tmp_path / "temp-alias"
    symlink_or_skip(alias, baseline.parent, target_is_directory=True)
    path = project / "progress.json"
    sink = LiveProgressSink(path, project, "current-run")
    with (
        install_progress(sink),
        attempt_scope("sim", role="baseline", ephemeral_root=alias / "baseline"),
    ):
        _checkpoint(path)
        _observe_log("sim", baseline, project)
        document = json.loads(path.read_text())
        assert document["active"][0]["log"]["path"] == str(baseline / "run.log")
        assert document["phase"] == "baseline" and sink.error is None


def test_retired_owner_cannot_reappear_while_another_attempt_is_active(tmp_path, monkeypatch):
    from contextvars import copy_context

    path = tmp_path / "progress.json"
    with install_progress(LiveProgressSink(path, tmp_path, "current-run")):
        _checkpoint(path)
        with attempt_scope("one"):
            delayed = copy_context()
        with attempt_scope("two"):
            observe_stage("two", "executing")
            before = json.loads(path.read_text())
            delayed.run(observe_stage, "one", "building")
            after = json.loads(path.read_text())
            assert after["active"] == before["active"]
            assert after["phase"] == "running" and after["complete"] is False


def test_unchanged_log_is_not_reopened_on_stage_update(tmp_path, monkeypatch):
    import os

    path = tmp_path / "progress.json"
    root = tmp_path / "evidence"
    root.mkdir()
    with install_progress(LiveProgressSink(path, tmp_path, "current-run")), attempt_scope("sim"):
        _checkpoint(path)
        _observe_log("sim", root, tmp_path, stage="preparing")
        observe_stage("sim", "building", evidence_root=root, attempt_token="owned")
        inode = (root / "run.log").stat().st_ino
        original = os.fdopen
        reads = []

        def opened(fd, mode="r", *args, **kwargs):
            if "r" in mode and os.fstat(fd).st_ino == inode:
                reads.append(fd)
            return original(fd, mode, *args, **kwargs)

        monkeypatch.setattr(os, "fdopen", opened)
        observe_stage("sim", "executing", evidence_root=root, attempt_token="owned")
        assert json.loads(path.read_text())["active"][0]["log"]["live"] is True
        assert reads == []


def test_scope_exit_during_log_observation_preserves_progress(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from contextvars import copy_context
    from threading import Event

    from booley.flows.sim.live_progress import prepare_attempt_log

    path = tmp_path / "progress.json"
    root = tmp_path / "evidence"
    root.mkdir()
    sink = LiveProgressSink(path, tmp_path, "current-run")
    reading, released = Event(), Event()
    retire = sink.retire

    def retiring(key):
        released.set()
        retire(key)

    monkeypatch.setattr(sink, "retire", retiring)
    identity = prepare_attempt_log(root, "sim", "owned", tmp_path)

    class DelayedLog:
        @property
        def target(self):
            reading.set()
            assert released.wait(hang_guard_s())
            return identity.target

        def pointer(self, *args):
            return identity.pointer(*args)

    with ThreadPoolExecutor(max_workers=1) as pool, install_progress(sink):
        _checkpoint(path)
        with attempt_scope("sim"):
            observed = pool.submit(
                copy_context().run,
                observe_stage,
                "sim",
                "executing",
                evidence_root=root,
                attempt_token="owned",
                log=DelayedLog(),
            )
            assert reading.wait(hang_guard_s())
        observed.result(timeout=hang_guard_s())
        assert "active" not in json.loads(path.read_text())


def _observe_pointer_after_log_growth(tmp_path, monkeypatch, failures):
    """Run one observation whose log pointer must re-read the grown run log."""
    from booley.flows import run_log
    from tests.sharing_error_support import flaky, no_retry_delay

    path = tmp_path / "progress.json"
    root = tmp_path / "current"
    root.mkdir()
    sink = LiveProgressSink(path, tmp_path, "current-run")
    opener, calls = flaky(run_log.open_regular_nofollow, failures)
    with install_progress(sink), attempt_scope("sim"):
        _checkpoint(path)
        _observe_log("sim", root, tmp_path, stage="preparing")
        with (root / "run.log").open("a", encoding="utf-8") as stream:
            stream.write("output\n")
        no_retry_delay(monkeypatch)
        monkeypatch.setattr(run_log, "open_regular_nofollow", opener)
        observe_stage("sim", "executing", evidence_root=root, attempt_token="owned")
        document = json.loads(path.read_text())
    return document, calls


@pytest.mark.parametrize("failures", [1, 100], ids=["transient", "lasting"])
def test_log_pointer_sharing_error_is_retried_then_recorded_as_observation_health(
    tmp_path, monkeypatch, failures
):
    document, calls = _observe_pointer_after_log_growth(tmp_path, monkeypatch, failures)
    if failures == 1:
        assert document["active"][0]["log"]["live"] is True
        assert calls == [2]
        assert "observation_health" not in document
    else:
        assert calls[0] > 1
        assert "log" not in document["active"][0]
        assert document["observation_health"]["error"].startswith("PermissionError: ")


def test_resumed_record_counts_its_finished_test_runs(tmp_path, monkeypatch):
    targets = {"sim": ["a", "b", "c"]}
    reports = tmp_path / "reports"

    def interrupted(launch):
        if launch.tests == ("b",):
            raise KeyboardInterrupt
        return FAIL_PROCESS

    seen = []
    isolate_git(tmp_path, monkeypatch)

    def resumed(launch):
        newest = max(reports.glob("sim/[0-9]*/progress.json"), key=lambda p: int(p.parent.name))
        seen.append(
            (launch.tests, json.loads(newest.read_text(encoding="utf-8")).get("test_runs"))
        )
        return PASS_PROCESS

    init_repo(tmp_path)
    write_sim_preview_project(tmp_path, targets)
    commit_all(tmp_path)
    with pytest.raises(KeyboardInterrupt):
        run_simulation_record_sim(tmp_path, monkeypatch, targets, interrupted, target="sim")
    record = reports / "sim/1/targets/sim/simulation.json"
    run_simulation_record_sim(tmp_path, monkeypatch, targets, resumed, resume_from=record)

    tests, runs = seen[0]
    assert tests == ("b",)
    assert (runs["total"], runs["finished"], runs["failed"]) == (3, 1, 1)
    assert runs["failed_named"] == [{"target": "sim", "name": "a@1"}]
    assert [run["name"] for run in runs["running_named"]] == ["b@1"]
