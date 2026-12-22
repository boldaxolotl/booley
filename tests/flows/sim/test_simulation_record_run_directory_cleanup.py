"""Booley-created run_cwd parents and run locks are cleaned up (#1971); claims serialize."""

from __future__ import annotations

import json
import os
import socket
import time
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import pytest

from booley.core import booley_dir_parts
from booley.core.booley_dir import BooleyPaths
from booley.core.directories import safe_rmtree
from booley.core.file_lock import LockContentionError, acquire_file_lock
from booley.flows.sim.build_session import SimulationBuildSession
from booley.flows.sim.config import sim_runs_root
from booley.flows.sim.flow import SimulateFlow
from booley.flows.sim.record import run_directory as run_directory_module
from booley.flows.sim.record.codec import SimulationRecordIntegrityError, canonical_json_bytes
from booley.flows.sim.record.projection import SIMULATION_PROJECTION_SCHEMA
from booley.flows.sim.record.run_directory import (
    RunDirectory,
    claimed_run_directory,
    cleanup_interrupted_run_directory,
    expand_run_directory,
    restore_run_directory_from_project_data,
)
from booley.flows.sim.record.run_directory_sweep import remove_dead_invocation
from booley.flows.sim.record_reports import simulation_record_invocation_lock
from booley.flows.sim.request import SimRequest
from tests.conftest import require_symlinks, running_as_root, symlink_or_skip
from tests.flows.sim.leased_session import pinned_generation
from tests.flows.sim.test_build_reuse import _handle
from tests.flows.sim.test_simulation_record_resume_diagnostics import (
    _interrupted_simulation_record,
    _resume_until_execution,
)
from tests.job_slot_steps import (
    FINISH_STEP_CAP,
    Actor,
    FakeProcessWorld,
    StepScheduler,
    Worker,
    stepped_file_lock_wait,
    stepped_root,
)

TEMPLATE = "work/{record}/{test}/{attempt}"
ATTEMPT_MARKER = ".booley-simulation-attempt.json"
PARENT_MARKER = ".booley-simulation-parent.json"


def _restore(run: RunDirectory, root: Path) -> RunDirectory:
    """Reconstruct a persisted run directory the way resume and prune do."""
    project_data = BooleyPaths.for_checkout(root).checkout_dir
    return restore_run_directory_from_project_data(_document(run), project_data=project_data)


def _run(
    root: Path, simulation_record: str, test: str, attempt: str = "a1", template: str = TEMPLATE
) -> tuple[RunDirectory, dict[str, str]]:
    """Expand one templated run directory and the identity that claims it."""
    run = expand_run_directory(
        template,
        project_root=root,
        simulation_record_id=simulation_record,
        target_key="sim",
        work_item_key=test,
        attempt_key=attempt,
    )
    identity = {
        "simulation_record_id": simulation_record,
        "work_item_id": test,
        "attempt_id": attempt,
    }
    return run, identity


def _document(run: RunDirectory, configured: str = TEMPLATE) -> dict[str, object]:
    """Return the persisted run_directory document ``restore_run_directory_from_project_data`` reads."""
    return {
        "kind": "templated",
        "configured": configured,
        "resolved": str(run.path),
        "collision_key": run.collision_key,
        "owned": run.owned,
    }


def _lock_names(root: Path) -> list[str]:
    """Names of the files in the run-lock directory of the checkout under ``root``."""
    locks = BooleyPaths.for_checkout(root).path(booley_dir_parts.SIMULATION_RUN_LOCKS)
    return sorted(path.name for path in locks.iterdir()) if locks.is_dir() else []


LOCK_WAIT = ("lock_wait", "")


@pytest.fixture
def scheduler(monkeypatch: pytest.MonkeyPatch) -> Iterator[StepScheduler]:
    """Claims run one filesystem step at a time; the run-lock wait is a scheduling point."""
    monkeypatch.setattr(run_directory_module, "wait_for_file_lock", stepped_file_lock_wait)
    machine = StepScheduler(FakeProcessWorld())
    yield machine
    machine.abort()


def _start_claim(
    scheduler: StepScheduler,
    index: int,
    run: RunDirectory,
    identity: dict[str, str],
    events: list[str],
) -> Worker:
    """Start claiming *run* as actor *index*; the claim's body is one file write."""
    actor = Actor(index, scheduler.world, scheduler, Path(), lambda *_: False)
    stepped = replace(run, path=stepped_root(run.path, scheduler))

    def claim() -> None:
        with claimed_run_directory(stepped, identity=identity) as path:
            events.append(f"{actor.name} in")
            (path / f"{actor.name}.log").write_text(actor.name, encoding="utf-8")
            events.append(f"{actor.name} out")

    return scheduler.start(actor, actor.name, claim)


def _grant_until(scheduler: StepScheduler, worker: Worker, *stops: tuple[str, str]) -> None:
    """Grant *worker* steps until it ends or its next step is one of *stops*."""
    for _ in range(FINISH_STEP_CAP):
        scheduler.grant(worker)
        if worker.state != "parked" or worker.pending in stops:
            return
    raise AssertionError(f"{worker.label} never reached {stops}")


def _drain_ok(scheduler: StepScheduler) -> None:
    """Run every claim to its end; a claim left unfinished or ended by an OSError fails."""
    scheduler.drain()
    assert [w.oserror for w in scheduler.workers if w.state != "done" or w.oserror] == []


def test_cleanup_keeps_preexisting_parent_and_template_root(tmp_path: Path) -> None:
    (tmp_path / "work/c1").mkdir(parents=True)
    for simulation_record in ("c1", "c2"):
        run, identity = _run(tmp_path, simulation_record, "t")
        with claimed_run_directory(run, identity=identity):
            pass
    assert (tmp_path / "work").is_dir()
    assert list((tmp_path / "work/c1").iterdir()) == []
    assert not (tmp_path / "work/c2").exists()


def test_cleanup_stops_at_parent_with_foreign_content(tmp_path: Path) -> None:
    run, identity = _run(tmp_path, "c", "t")
    with claimed_run_directory(run, identity=identity):
        (tmp_path / "work/c/notes.txt").write_text("mine", encoding="utf-8")
    assert not (tmp_path / "work/c/t").exists()
    assert (tmp_path / "work/c/notes.txt").read_text(encoding="utf-8") == "mine"


def test_overlapping_sibling_attempts_keep_each_others_directories(tmp_path: Path) -> None:
    # Sequential overlap: the creator of the shared parent finishes before its sibling.
    first, first_identity = _run(tmp_path, "c", "t1")
    second, second_identity = _run(tmp_path, "c", "t2")
    first_cm = claimed_run_directory(first, identity=first_identity)
    second_cm = claimed_run_directory(second, identity=second_identity)
    first_cm.__enter__()
    live = second_cm.__enter__()
    (live / "payload.log").write_text("live", encoding="utf-8")
    first_cm.__exit__(None, None, None)
    assert not (tmp_path / "work/c/t1").exists()
    assert (live / "payload.log").read_text(encoding="utf-8") == "live"
    assert (live / ATTEMPT_MARKER).is_file()
    assert (tmp_path / "work/c").is_dir()
    second_cm.__exit__(None, None, None)
    assert not (tmp_path / "work/c").exists()
    assert list((tmp_path / "work").iterdir()) == []


def _kill_at(
    monkeypatch: pytest.MonkeyPatch, method: str, name: str, *, empty_first: bool = False
) -> None:
    """Make ``Path.<method>`` raise ``KeyboardInterrupt`` for the path named ``name``."""
    real = getattr(Path, method)

    def killed(self: Path, *args: object, **kwargs: object) -> None:
        if self.name == name:
            if empty_first:
                real(self, b"")
            raise KeyboardInterrupt
        real(self, *args, **kwargs)

    monkeypatch.setattr(Path, method, killed)


def _killed_claim(
    monkeypatch: pytest.MonkeyPatch,
    run: RunDirectory,
    identity: dict[str, str],
    method: str,
    name: str,
    **kw: bool,
) -> None:
    """Run a claim that a kill stops at ``Path.<method>`` on ``name``."""
    with monkeypatch.context() as scoped:
        _kill_at(scoped, method, name, **kw)
        with pytest.raises(KeyboardInterrupt), claimed_run_directory(run, identity=identity):
            pass


@pytest.mark.parametrize(
    "state",
    [
        "attempt-survives",
        "parents-survive",
        "killed-before-attempt-marker",
        "killed-with-empty-attempt-marker",
        "killed-before-parent-marker",
        "killed-before-attempt-mkdir",
        "recovery-killed-before-parent-rmdir",
    ],
)
def test_resume_cleanup_removes_recorded_empty_parents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    run, identity = _run(tmp_path, "c", "t")
    if state == "attempt-survives":
        # Crash before tree removal: the attempt dir and its marked parents survive.

        real_unlink = Path.unlink

        def interrupted(self: Path, missing_ok: bool = False) -> None:
            if self.name == ATTEMPT_MARKER:
                raise KeyboardInterrupt
            real_unlink(self, missing_ok=missing_ok)

        with monkeypatch.context() as scoped:
            scoped.setattr(Path, "unlink", interrupted)
            with pytest.raises(KeyboardInterrupt), claimed_run_directory(run, identity=identity):
                pass
        assert (run.path / ATTEMPT_MARKER).is_file()
    elif state.startswith("killed-") or state.startswith("recovery-"):
        # Killed while creating: the directories exist and Booley has not marked them.
        method, marker = "write_bytes", PARENT_MARKER if "parent" in state else ATTEMPT_MARKER
        if "mkdir" in state:
            # The note is written, the directory not yet confirmed.
            method, marker = "mkdir", "a1"
        _killed_claim(monkeypatch, run, identity, method, marker, empty_first="empty" in state)
        if state.startswith("recovery-"):
            with monkeypatch.context() as scoped:
                _kill_at(scoped, "rmdir", "c")
                with pytest.raises(KeyboardInterrupt):
                    cleanup_interrupted_run_directory(_restore(run, tmp_path), identity=identity)
    else:
        # Crash after tree removal: only the marked, otherwise empty parents survive.
        for parent in (tmp_path / "work/c", tmp_path / "work/c/t"):
            parent.mkdir(parents=True, exist_ok=True)
            (parent / PARENT_MARKER).write_bytes(b"{}")
        assert not run.path.exists()
    restored = _restore(run, tmp_path)
    cleanup_interrupted_run_directory(restored, identity=identity)
    assert not run.path.exists()
    assert not (tmp_path / "work/c").exists()
    assert (tmp_path / "work").is_dir()
    assert _lock_names(tmp_path) in ([], ["parents.lock"])
    with claimed_run_directory(run, identity=identity):
        pass
    assert not (tmp_path / "work/c").exists()


@pytest.mark.parametrize(
    "state",
    ["user-content", "replaced-directory", "preexisting-parent", "preexisting-empty-directory"],
)
def test_recovery_after_killed_creation_spares_what_booley_did_not_create(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    run, identity = _run(tmp_path, "c", "t")
    if state == "preexisting-parent":
        (tmp_path / "work/c").mkdir(parents=True)
    if state == "preexisting-empty-directory":
        run.path.mkdir(parents=True)
    elif state == "replaced-directory":
        _killed_claim(monkeypatch, run, identity, "mkdir", "a1")
        run.path.mkdir()
        (run.path / ATTEMPT_MARKER).write_bytes(b"")
    else:
        _killed_claim(monkeypatch, run, identity, "write_bytes", ATTEMPT_MARKER)
    if state == "user-content":
        (run.path / "mine.txt").write_bytes(b"keep")
    restored = _restore(run, tmp_path)
    if state == "preexisting-parent":
        assert cleanup_interrupted_run_directory(restored, identity=identity) is True
        assert not (tmp_path / "work/c/t").exists()
        assert (tmp_path / "work/c").is_dir()
        return
    with pytest.raises(
        SimulationRecordIntegrityError,
        match=r"refusing to clean unowned run.*move the directory elsewhere",
    ):
        cleanup_interrupted_run_directory(restored, identity=identity)
    assert run.path.is_dir()
    assert state != "user-content" or (run.path / "mine.txt").read_bytes() == b"keep"


@pytest.mark.parametrize("who", ["recovery", "uninterrupted-run"])
def test_noted_parent_the_user_filled_keeps_everything(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, who: str
) -> None:
    run, identity = _run(tmp_path, "c", "t")
    _killed_claim(monkeypatch, run, identity, "mkdir", "c")  # note written, no directory yet
    mine = tmp_path / "work/c"
    mine.mkdir()
    (mine / PARENT_MARKER).mkdir()  # not a file: Booley never writes or removes through it
    (mine / "mine.txt").write_bytes(b"mine")
    if who == "recovery":
        cleanup_interrupted_run_directory(_restore(run, tmp_path), identity=identity)
    else:
        other, other_identity = _run(tmp_path, "c", "t2")
        with claimed_run_directory(other, identity=other_identity):
            pass
    assert (mine / "mine.txt").read_bytes() == b"mine"
    assert (mine / PARENT_MARKER).is_dir()
    assert [entry.name for entry in (mine / PARENT_MARKER).iterdir()] == []


def test_noted_empty_parent_the_user_created_is_removed_only_by_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run, identity = _run(tmp_path, "c", "t")
    _killed_claim(monkeypatch, run, identity, "mkdir", "c")
    (tmp_path / "work/c").mkdir()
    other, other_identity = _run(tmp_path, "c", "t2")
    with claimed_run_directory(other, identity=other_identity):
        pass
    assert (tmp_path / "work/c").is_dir()
    cleanup_interrupted_run_directory(_restore(run, tmp_path), identity=identity)
    assert not (tmp_path / "work/c").exists()


def test_resume_cleanup_leaves_unrecorded_parents(tmp_path: Path) -> None:
    run, identity = _run(tmp_path, "c", "t")
    # Legacy layout: plain mkdir(parents=True) plus the attempt marker only.
    run.path.mkdir(parents=True)
    (run.path / ATTEMPT_MARKER).write_bytes(
        run_directory_module.canonical_json_bytes(dict(identity))
    )
    restored = _restore(run, tmp_path)
    assert cleanup_interrupted_run_directory(restored, identity=identity) is True
    assert not run.path.exists()
    assert (tmp_path / "work/c/t").is_dir()


def test_templated_run_locks_do_not_accumulate(tmp_path: Path) -> None:
    first = True
    for simulation_record in ("c1", "c2"):
        for test in ("t1", "t2", "t3"):
            run, identity = _run(tmp_path, simulation_record, test)
            if first:
                # Expanding the run directory prepares build/; only the claim makes the lock.
                assert (tmp_path / "build" / ".gitignore").read_bytes() == b"*\n"
                assert not (tmp_path / "build" / "simulation-run-locks").exists()
            with claimed_run_directory(run, identity=identity):
                if first:
                    assert (tmp_path / "build" / "simulation-run-locks").is_dir()
                    first = False
    run, identity = _run(tmp_path, "c3", "t1")
    restored = _restore(run, tmp_path)
    cleanup_interrupted_run_directory(restored, identity=identity)
    assert _lock_names(tmp_path) in ([], ["parents.lock"])


def test_unlinked_run_lock_still_serializes_waiters(
    tmp_path: Path, scheduler: StepScheduler
) -> None:
    events: list[str] = []
    claims = [_run(tmp_path, "c", "t", attempt, "work/{test}") for attempt in ("h", "w", "l")]
    holder = _start_claim(scheduler, 0, *claims[0], events)
    _grant_until(scheduler, holder, ("write_text", "A.log"))
    waiter = _start_claim(scheduler, 1, *claims[1], events)
    _grant_until(scheduler, waiter, LOCK_WAIT)
    scheduler.finish(holder)  # POSIX unlinks the lock the waiter has open; Windows keeps it
    late = _start_claim(scheduler, 2, *claims[2], events)
    _grant_until(scheduler, late, ("write_text", "C.log"))  # holds the lock; a new file on POSIX
    _grant_until(scheduler, waiter, LOCK_WAIT, ("write_text", "B.log"))
    assert waiter.pending == LOCK_WAIT
    _drain_ok(scheduler)
    assert events == ["A in", "A out", "C in", "C out", "B in", "B out"]
    assert [name for name in _lock_names(tmp_path) if name != "parents.lock"] == []


def test_sibling_cleanup_waits_for_a_sibling_filling_the_parent(
    tmp_path: Path, scheduler: StepScheduler
) -> None:
    events: list[str] = []
    remover = _start_claim(scheduler, 0, *_run(tmp_path, "c", "t", "a1"), events)
    # The remover found the shared parent work/c/t holding only its marker and removes it next.
    _grant_until(scheduler, remover, ("unlink", PARENT_MARKER))
    filler = _start_claim(scheduler, 1, *_run(tmp_path, "c", "t", "a2"), events)
    _grant_until(scheduler, filler, LOCK_WAIT, ("write_text", "B.log"))
    scheduler.finish(remover)
    _drain_ok(scheduler)
    assert list((tmp_path / "work").iterdir()) == []


def test_canonical_collision_keys_serialize_aliased_claims(
    tmp_path: Path, scheduler: StepScheduler
) -> None:
    literal = tmp_path / "literal"
    literal.mkdir()
    (first, mine), (alias, theirs) = (
        _run(tmp_path, "c", "t", attempt, str(configured))
        for attempt, configured in (("a1", literal), ("a2", literal / ".." / "literal"))
    )
    events: list[str] = []
    owner = _start_claim(scheduler, 0, first, mine, events)
    _grant_until(scheduler, owner, ("write_text", "A.log"))
    other = _start_claim(scheduler, 1, alias, theirs, events)
    _grant_until(scheduler, other, LOCK_WAIT, ("write_text", "B.log"))
    assert other.pending == LOCK_WAIT
    _drain_ok(scheduler)
    assert first.collision_key == alias.collision_key
    assert events == ["A in", "A out", "B in", "B out"]


_TEMPLATED = '[flows.sim]\nrun_cwd = "runs/{record}/{test}/{attempt}"\n'


_OWN = ""


def _interrupted_attempt(simulation_json: Path) -> dict[str, object]:
    """The identity and run directory of the attempt ``simulation.json`` left running."""
    checkpoint = json.loads(simulation_json.read_bytes())["checkpoint"]
    (item,) = [item for item in checkpoint["work_item_states"] if item.get("active_attempt")]
    return {
        **item["active_attempt"],
        "simulation_record_id": checkpoint["simulation_record_id"],
        "work_item_id": item["work_item_id"],
    }


def _killed_with_leftover(
    root: Path, monkeypatch: pytest.MonkeyPatch, reports: Path, booley_toml: str = _TEMPLATED
):
    """A killed record plus the owned run directory a SIGKILL during its simulation leaves."""
    if booley_toml == _OWN:
        require_symlinks(root)
    reports, manifest, executions = _interrupted_simulation_record(
        root, monkeypatch, booley_toml=booley_toml, report_dir=reports
    )
    document = _interrupted_attempt(manifest)
    leftover = Path(document["run_directory"]["resolved"])
    leftover.mkdir(parents=True)
    (leftover / ATTEMPT_MARKER).write_bytes(
        canonical_json_bytes(
            {
                "simulation_record_id": document["simulation_record_id"],
                "work_item_id": document["work_item_id"],
                "attempt_id": document["attempt_id"],
            }
        )
    )
    (leftover / "out.log").write_bytes(b"partial")
    if booley_toml == _OWN:  # a built own directory: links to the Project's entries
        symlink_or_skip(leftover / "tracked.txt", root / "tracked.txt")
    return reports, manifest, executions, leftover


def _run_again(root: Path, reports: Path, executions: list[str]) -> None:
    """Start the next run of the same Target; it stops when it reaches execution."""
    before = len(executions)
    with pytest.raises(KeyboardInterrupt, match="durable ordinary interruption"):
        SimulateFlow().execute(SimRequest(target="sim_0", work_dir=root, report_dir=reports))
    assert len(executions) == before + 1


@pytest.mark.parametrize("booley_toml", [_TEMPLATED, _OWN], ids=["templated", "own"])
def test_next_run_removes_a_killed_records_owned_directory_and_resume_still_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, booley_toml: str
) -> None:
    (tmp_path / "tracked.txt").write_bytes(b"tracked")
    reports, manifest, executions, leftover = _killed_with_leftover(
        tmp_path, monkeypatch, tmp_path / ".booley/build/flow-reports", booley_toml
    )
    handle = _handle(tmp_path)
    holder = manifest.parents[2] / "held"
    holder.mkdir()
    generation, _identity = pinned_generation(handle, holder)

    _run_again(tmp_path, reports, executions)

    with SimulationBuildSession(handle, wait_s=60):
        pass
    assert generation.is_dir()  # the sweep leaves a killed record's pins alone
    assert not leftover.exists()
    assert (tmp_path / "tracked.txt").read_bytes() == b"tracked"  # the link, not its target, went
    _resume_until_execution(monkeypatch)
    with pytest.raises(KeyboardInterrupt, match="resume reached execution"):
        SimulateFlow().execute(
            SimRequest(resume_from=manifest, work_dir=tmp_path, report_dir=reports)
        )


@pytest.mark.parametrize("live", [False, True], ids=["killed", "live"])
def test_doctor_removes_a_killed_invocation_with_its_run_view(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, live: bool
) -> None:
    run = tmp_path / ".booley/build/doctor/checks/sim.sim_0/0123456789ab/flow-reports"
    reports, _manifest, _executions, leftover = _killed_with_leftover(tmp_path, monkeypatch, run)
    [invocation] = [path for path in (reports / "sim").iterdir() if path.name.isdigit()]
    handle = _handle(tmp_path)
    holder = invocation / "held"
    holder.mkdir()
    generation, _identity = pinned_generation(handle, holder)

    if live:
        with simulation_record_invocation_lock(invocation):
            removed = remove_dead_invocation(invocation, tmp_path)
    else:
        removed = remove_dead_invocation(invocation, tmp_path)

    assert removed is not live
    assert invocation.exists() is live
    assert leftover.exists() is live
    with SimulationBuildSession(handle, wait_s=60):
        pass
    assert generation.is_dir() is live


def test_removing_a_killed_job_invocation_recreates_build_for_its_run_view(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Job's report root lives outside build/: cleanup still recreates build/ with its .gitignore."""
    run = tmp_path / ".booley/common/job_logs/session-1/.runtime/flow-reports"
    reports, _manifest, _executions, leftover = _killed_with_leftover(tmp_path, monkeypatch, run)
    [invocation] = [path for path in (reports / "sim").iterdir() if path.name.isdigit()]
    build = tmp_path / ".booley" / "build"
    safe_rmtree(build)  # build/ is disposable: a user may delete it at any time

    assert remove_dead_invocation(invocation, tmp_path) is True

    assert not invocation.exists()
    assert not leftover.exists()
    assert (build / ".gitignore").read_bytes() == b"*\n"


def test_doctor_keeps_an_invocation_whose_run_view_it_cannot_clean(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_root = tmp_path / ".booley/build/doctor/checks/sim.sim_0/0123456789ab/flow-reports"
    _reports, manifest, _executions, leftover = _killed_with_leftover(
        tmp_path, monkeypatch, run_root
    )
    invocation = manifest.parents[2]
    document = _interrupted_attempt(manifest)
    data = BooleyPaths.for_checkout(tmp_path).checkout_dir
    run = restore_run_directory_from_project_data(document["run_directory"], project_data=data)
    run.lock_path.parent.mkdir(parents=True, exist_ok=True)

    with run.lock_path.open("a+", encoding="utf-8") as holder:
        acquire_file_lock(holder)
        assert remove_dead_invocation(invocation, tmp_path) is False

    assert manifest.is_file()
    assert (leftover / "out.log").read_bytes() == b"partial"
    assert remove_dead_invocation(invocation, tmp_path) is True
    assert not leftover.exists()


def test_retention_keeps_an_unfinished_record_and_deletes_a_finished_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reports, manifest, _executions, leftover = _killed_with_leftover(
        tmp_path, monkeypatch, tmp_path / ".booley/build/flow-reports"
    )
    killed = manifest.parents[2]
    finished = killed.parent / str(int(killed.name) + 1)
    (finished / "targets" / "sim_0").mkdir(parents=True)
    (finished / "targets" / "sim_0" / "simulation.json").write_bytes(
        canonical_json_bytes({"$schema": SIMULATION_PROJECTION_SCHEMA, "complete": True})
    )
    (finished / "report.json").write_bytes(b"{}\n")
    (killed.parent / str(int(killed.name) + 2)).mkdir()
    now = time.time()
    for invocation in (killed, finished):
        for path in (*invocation.iterdir(), invocation):
            os.utime(path, (now - 40 * 86_400, now - 40 * 86_400))

    from booley.flows.state_retention import clean_flow_start_state

    clean_flow_start_state(
        tmp_path, tmp_path / ".booley", flow="sim", keeps=SimulateFlow().report_run_kept, now=now
    )

    assert manifest.is_file()
    assert (leftover / "out.log").read_bytes() == b"partial"
    assert not finished.exists()
    assert reports.is_dir()


def _run_kept(run: Path) -> bool:
    """Whether the Flow-start cleanup keeps *run*, read through the folder it holds open."""
    from booley.flows.state_retention import _Directory  # pyright: ignore[reportPrivateUsage]

    with _Directory.open_root(run) as held:
        return SimulateFlow().report_run_kept(held)


def test_retention_keeps_a_run_whose_records_cannot_be_listed(tmp_path: Path) -> None:
    invocation = tmp_path / "sim" / "1"
    invocation.mkdir(parents=True)
    (invocation / "targets").write_bytes(b"not a directory\n")

    assert _run_kept(invocation) is True
    (invocation / "targets").unlink()
    assert _run_kept(invocation) is False


@pytest.mark.parametrize(
    ("record", "kept"),
    [
        ("absent", False),
        ("stray-file", False),
        ("complete", False),
        ("unfinished", True),
        ("not-json", True),
        ("link", True),
        ("linked-file", True),
        ("fifo", True),
    ],
)
def test_retention_reads_each_record_through_the_held_run(
    tmp_path: Path, record: str, kept: bool
) -> None:
    invocation = tmp_path / "sim" / "1"
    target = invocation / "targets" / "sim_0"
    target.mkdir(parents=True)
    document = tmp_path / "document.json"
    document.write_bytes(
        canonical_json_bytes(
            {"$schema": SIMULATION_PROJECTION_SCHEMA, "complete": record != "unfinished"}
        )
    )
    checkpoint = target / "simulation.json"
    match record:
        case "stray-file":
            target.rmdir()
            target.write_bytes(b"not a record\n")
        case "complete" | "unfinished":
            checkpoint.write_bytes(document.read_bytes())
        case "not-json":
            checkpoint.write_bytes(b"{")
        case "link":
            target.rmdir()
            symlink_or_skip(target, tmp_path, target_is_directory=True)
        case "linked-file":
            symlink_or_skip(checkpoint, document)
        case "fifo":
            if not hasattr(os, "mkfifo"):
                pytest.skip("no FIFOs")
            os.mkfifo(checkpoint)

    assert _run_kept(invocation) is kept


def test_doctor_leaves_an_invocation_outside_the_booley_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _reports, manifest, _executions, leftover = _killed_with_leftover(
        tmp_path, monkeypatch, tmp_path / "reports"
    )

    assert remove_dead_invocation(manifest.parents[2], tmp_path) is False
    assert manifest.is_file()
    assert leftover.exists()


@pytest.mark.parametrize("where", ["inside", "replaced"])
def test_sweep_never_follows_a_link_out_of_the_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    reports, _manifest, executions, leftover = _killed_with_leftover(
        tmp_path, monkeypatch, tmp_path / ".booley/build/flow-reports"
    )
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_bytes(b"keep")
    if where == "inside":
        symlink_or_skip(leftover / "link", outside, target_is_directory=True)
    else:
        moved = tmp_path / "moved"
        leftover.rename(moved)
        symlink_or_skip(leftover, moved, target_is_directory=True)

    _run_again(tmp_path, reports, executions)

    assert (outside / "keep.txt").read_bytes() == b"keep"
    assert leftover.exists() is (where == "replaced")
    if where == "replaced":
        assert (moved / "out.log").read_bytes() == b"partial"


@pytest.mark.parametrize("owner", ["unmarked", "foreign"])
def test_sweep_keeps_a_directory_booley_does_not_own(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, owner: str
) -> None:
    reports, _manifest, executions, leftover = _killed_with_leftover(
        tmp_path, monkeypatch, tmp_path / ".booley/build/flow-reports"
    )
    marker = leftover / ATTEMPT_MARKER
    if owner == "unmarked":
        marker.unlink()
    else:
        marker.write_bytes(canonical_json_bytes({"attempt_id": "another"}))

    _run_again(tmp_path, reports, executions)

    assert (leftover / "out.log").read_bytes() == b"partial"


def test_sweep_skips_a_running_record(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    reports, _manifest, executions, leftover = _killed_with_leftover(
        tmp_path, monkeypatch, tmp_path / ".booley/build/flow-reports"
    )

    with simulation_record_invocation_lock(reports / "sim/1"):
        _run_again(tmp_path, reports, executions)

    assert (leftover / "out.log").read_bytes() == b"partial"


def test_sweep_skips_a_busy_run_lock_without_waiting_and_ignores_other_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reports, manifest, executions, leftover = _killed_with_leftover(
        tmp_path, monkeypatch, tmp_path / ".booley/build/flow-reports"
    )
    document = _interrupted_attempt(manifest)
    data = BooleyPaths.for_checkout(tmp_path).checkout_dir
    run = restore_run_directory_from_project_data(document["run_directory"], project_data=data)
    finished = reports / "sim/0/targets/sim_0/record"
    finished.mkdir(parents=True)
    (finished / "summary.json").write_bytes(b"{}")
    (reports / "sim/.pruned-2").mkdir()
    run.lock_path.parent.mkdir(parents=True, exist_ok=True)

    with run.lock_path.open("a+", encoding="utf-8") as holder:
        acquire_file_lock(holder)
        _run_again(tmp_path, reports, executions)

    assert (leftover / "out.log").read_bytes() == b"partial"


def test_sweep_leaves_a_custom_report_root_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reports, _manifest, executions, leftover = _killed_with_leftover(
        tmp_path, monkeypatch, tmp_path / "reports"
    )

    _run_again(tmp_path, reports, executions)

    assert (leftover / "out.log").read_bytes() == b"partial"


def test_cleanup_without_wait_refuses_a_busy_run_lock(tmp_path: Path) -> None:
    run, identity = _run(tmp_path, "rec", "t")
    run.path.mkdir(parents=True)
    (run.path / ATTEMPT_MARKER).write_bytes(canonical_json_bytes(identity))
    run.lock_path.parent.mkdir(parents=True)
    with run.lock_path.open("a+", encoding="utf-8") as holder:
        acquire_file_lock(holder)
        with pytest.raises(LockContentionError):
            cleanup_interrupted_run_directory(run, identity=identity, wait=False)

    assert run.path.is_dir()
    assert cleanup_interrupted_run_directory(run, identity=identity, wait=False)
    assert not run.path.exists()


def test_cleanup_refusing_links_keeps_a_moved_directory_behind_a_replacing_link(
    tmp_path: Path,
) -> None:
    run, identity = _run(tmp_path, "rec", "t")
    run.path.mkdir(parents=True)
    (run.path / ATTEMPT_MARKER).write_bytes(canonical_json_bytes(identity))
    (run.path / "out.log").write_bytes(b"partial")
    moved = tmp_path / "moved"
    run.path.rename(moved)
    symlink_or_skip(run.path, moved, target_is_directory=True)

    with pytest.raises(SimulationRecordIntegrityError, match="contains a link"):
        cleanup_interrupted_run_directory(run, identity=identity, refuse_links=True)

    assert (moved / "out.log").read_bytes() == b"partial"


def test_sweep_leaves_a_killed_record_with_a_literal_run_cwd_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reports, _manifest, executions = _interrupted_simulation_record(
        tmp_path,
        monkeypatch,
        booley_toml=f"[flows.sim]\nrun_cwd = {json.dumps(str(tmp_path))}\n",
        report_dir=tmp_path / ".booley/build/flow-reports",
    )
    (tmp_path / "keep.txt").write_bytes(b"keep")

    _run_again(tmp_path, reports, executions)

    assert (tmp_path / "keep.txt").read_bytes() == b"keep"


def _sweep_beside_killed_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, Path]:
    reports, _manifest, _executions, leftover = _killed_with_leftover(
        tmp_path, monkeypatch, tmp_path / ".booley/build/flow-reports"
    )
    current = reports / "sim/2"
    current.mkdir()
    return current, leftover


@pytest.mark.parametrize(
    ("name", "error"),
    [
        ("for_checkout", OSError("unreadable")),
        ("_sweep_invocation", ValueError("bad invocation")),
        ("_sweep_record", RuntimeError("bad record")),
    ],
)
def test_sweep_logs_a_failure_and_keeps_the_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    name: str,
    error: Exception,
) -> None:
    from booley.flows.sim.record import run_directory_sweep as sweep_module

    current, leftover = _sweep_beside_killed_record(tmp_path, monkeypatch)

    def fail(*_args: object, **_kwargs: object) -> None:
        raise error

    target = sweep_module.BooleyPaths if name == "for_checkout" else sweep_module
    monkeypatch.setattr(target, name, fail)
    with caplog.at_level("WARNING"):
        sweep_module.sweep_dead_run_directories(current, tmp_path)

    assert str(error) in caplog.text
    assert (leftover / "out.log").read_bytes() == b"partial"


def test_sweep_leaves_a_record_without_interrupted_attempts_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from booley.flows.sim.record import run_directory_sweep as sweep_module

    current, leftover = _sweep_beside_killed_record(tmp_path, monkeypatch)
    for sim_json in current.parent.rglob("simulation.json"):
        doc = json.loads(sim_json.read_text(encoding="utf-8"))
        for item in doc["checkpoint"]["work_item_states"]:
            item.update(state="pending", attempt_count=0, active_attempt=None)
        sim_json.write_bytes(json.dumps(doc).encode("utf-8"))

    sweep_module.sweep_dead_run_directories(current, tmp_path)

    assert (leftover / "out.log").read_bytes() == b"partial"


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs a FIFO")
def test_cleanup_interrupted_run_directory_removes_leftover_fifo(tmp_path: Path) -> None:
    """Cleanup removes an interrupted owned run directory holding a leftover trace FIFO."""
    run, identity = _run(tmp_path, "rec", "t")
    run.path.mkdir(parents=True)
    (run.path / ATTEMPT_MARKER).write_bytes(canonical_json_bytes(identity))
    os.mkfifo(run.path / "declared.vcd")

    cleanup_interrupted_run_directory(run, identity=identity)

    assert not run.path.exists()


def test_is_owned_run_directory_checks_markers_safely(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Owned directories (and subdirs) return True; unowned, symlinked, or unreadable ones do not."""
    unowned = tmp_path / "unowned"
    unowned.mkdir()
    assert run_directory_module.is_owned_run_directory(unowned) is False

    run, identity = _run(tmp_path, "rec", "t")
    with claimed_run_directory(run, identity=identity):
        nested = run.path / "tests" / "work"
        nested.mkdir(parents=True)
        assert run_directory_module.is_owned_run_directory(run.path) is True
        assert run_directory_module.is_owned_run_directory(nested) is True

    real_marker = tmp_path / "real-marker.json"
    real_marker.write_bytes(b"{}")
    spoofed = tmp_path / "spoofed"
    spoofed.mkdir()
    symlink_or_skip(spoofed / ATTEMPT_MARKER, real_marker)
    assert run_directory_module.is_owned_run_directory(spoofed) is False

    def deny_link_check(_path: Path) -> bool:
        raise PermissionError("ancestor unreadable")

    monkeypatch.setattr(run_directory_module, "is_report_link", deny_link_check)
    assert run_directory_module.is_owned_run_directory(unowned) is False


def test_probe_succeeds_when_booley_dir_is_read_only_and_build_is_writable(tmp_path: Path) -> None:
    """Symlink probe uses the deepest existing directory along sim-runs when .booley is 0555."""
    from booley.flows.sim.record.own_run_directory import probe_run_view_symlinks

    if running_as_root():
        pytest.skip("POSIX non-root permission test")
    require_symlinks(tmp_path)
    booley_dir = tmp_path / ".booley"
    build_dir = booley_dir / "build"
    build_dir.mkdir(parents=True)
    booley_dir.chmod(0o555)
    build_dir.chmod(0o700)
    try:
        assert probe_run_view_symlinks(tmp_path) is None
        assert not (build_dir / "sim-runs").exists()
    finally:
        booley_dir.chmod(0o700)


@pytest.mark.skipif(not hasattr(socket, "AF_UNIX"), reason="needs AF_UNIX sockets")
def test_claimed_run_directory_removes_leftover_unix_socket(tmp_path: Path) -> None:
    """Immediate Run View cleanup unlinks a closed Unix socket instead of failing the attempt."""
    template = (sim_runs_root(tmp_path) / "{record}" / "{test}" / "{attempt}").as_posix()
    run, identity = _run(tmp_path, "rec", "t", template=template)
    with claimed_run_directory(run, identity=identity) as claimed:
        previous_cwd = Path.cwd()
        os.chdir(claimed)
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                sock.bind("ipc.sock")
        finally:
            os.chdir(previous_cwd)
        assert (claimed / "ipc.sock").is_socket()

    assert not run.path.exists()
