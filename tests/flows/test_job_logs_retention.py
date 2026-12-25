"""A Flow start deletes the Project's old ``job_logs`` sessions (#7248)."""

from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path
from types import ModuleType

import pytest

from booley.core import booley_dir_parts
from booley.core.file_lock import try_file_lock
from booley.core.timefmt import rfc3339_from_epoch
from booley.flows.lint.flow import LintFlow
from booley.runtime.endpoint_execution import EndpointOutcome, ExecutionResult
from booley.runtime.job_records import JobRecord
from booley.runtime.pid import capture_process_identity
from booley.runtime.runtime_context import RuntimeLocation
from tests.adapter_call_support import adapter_call
from tests.booley_checkouts_support import linked_worktree
from tests.conftest import symlink_or_skip
from tests.flows.invocation_doubles import replace_run
from tests.sandbox_venue_fake import place

DAY = 86_400.0
_RETENTION_LOGGER = "booley.flows.state_retention"
# Above the kernel's PID limit: no process has it, and the record's deadline decides alone.
_NO_PROCESS = 4_194_305
_IDENTITY = capture_process_identity(os.getpid())
needs_identity = pytest.mark.skipif(
    _IDENTITY is None, reason="the platform cannot identify a process"
)


def _retention() -> ModuleType:
    """The cleanup module, imported per test so each test fails on its own without it."""
    from booley.flows import state_retention

    return state_retention


def _project(root: Path, config: str = "") -> Path:
    """Give *root* a Booley Directory with *config*; return that directory."""
    booley_dir = root / ".booley"
    (booley_dir / "config").mkdir(parents=True, exist_ok=True)
    (booley_dir / "config" / "booley.toml").write_text(config, encoding="utf-8", newline="\n")
    return booley_dir


def _age(tree: Path, days: float, now: float, *, directories: bool = True) -> None:
    """Make every entry below *tree*, and *tree* itself, *days* old without following links."""
    when = now - days * DAY
    for directory, names, files in os.walk(tree):
        for name in files if not directories else (*names, *files):
            entry = Path(directory, name)
            if not entry.is_symlink():
                os.utime(entry, (when, when))
            elif os.utime in os.supports_follow_symlinks:
                os.utime(entry, (when, when), follow_symlinks=False)
    if directories:
        os.utime(tree, (when, when))


def _record(
    run_id: str,
    now: float,
    *,
    status: str = "running",
    timeout_days: float = 60,
    started_days: float = 40,
    queued: bool = False,
    pid: int | None = _NO_PROCESS,
    process_identity: dict[str, object] | None = None,
) -> JobRecord:
    started = rfc3339_from_epoch(now - started_days * DAY)
    return JobRecord(
        run_id=run_id,
        endpoint="lint",
        started_at=started,
        timeout_s=int(timeout_days * DAY),
        pid=pid,
        status=status,
        run_started_at=None if queued else started,
        process_identity=process_identity,
    )


def _session(
    common: Path, name: str, days: float, now: float, *, record: JobRecord | None = None
) -> Path:
    """Create ``job_logs/<name>`` with a report and an optional Job record, all *days* old."""
    session = booley_dir_parts.JOB_LOGS.under(common) / name
    report = session / "flow-reports" / "lint" / "1" / "report.json"
    report.parent.mkdir(parents=True)
    report.write_bytes(b"{}\n")
    if record is not None:
        jobs = session / ".runtime" / "jobs"
        jobs.mkdir(parents=True)
        payload = json.dumps(record.to_dict()) + "\n"
        (jobs / f"{record.run_id}.json").write_bytes(payload.encode("utf-8"))
    _age(session, days, now)
    return session


def _report_run(booley_dir: Path, days: float, now: float) -> Path:
    run = booley_dir_parts.FLOW_REPORTS.under(booley_dir) / "lint" / "1"
    run.mkdir(parents=True)
    (run / "report.json").write_bytes(b"{}\n")
    _age(run, days, now)
    return run


def _clean(root: Path, booley_dir: Path, now: float, **options: object) -> None:
    _retention().clean_flow_start_state(
        root,
        booley_dir,
        flow="lint",
        keeps=lambda _run: False,
        now=now,
        **options,  # type: ignore[arg-type]
    )


def _start_lint(root: Path, monkeypatch: pytest.MonkeyPatch) -> ExecutionResult:
    """Start ``booley flow lint`` in *root* with an ordinary run that reports success."""
    place(monkeypatch, RuntimeLocation.ISSUED_SANDBOX)
    monkeypatch.delenv("BOOLEY_RUNTIME_DIR", raising=False)
    flow = LintFlow()
    replace_run(monkeypatch, flow, lambda: EndpointOutcome(report_text="lint ok"))
    return adapter_call(flow).execute_cli(["--target", "demo", "--work-dir", str(root)])


@pytest.mark.parametrize("where", ["main", "linked-worktree"])
def test_flow_start_deletes_old_job_logs_sessions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    now = time.time()
    if where == "main":
        root = tmp_path
        common = _project(root)
    else:
        main, root = linked_worktree(tmp_path, monkeypatch, layout="snapshot", runtime="sandbox")
        common = main / ".booley"
    old = _session(common, "old-session", 40, now)
    recent = _session(common, "recent-session", 1, now)

    result = _start_lint(root, monkeypatch)

    assert result.exit_code == 0, result.outcome.report_text
    assert not old.exists()
    assert not (old.parent / ".pruned-old-session").exists()
    assert (recent / "flow-reports" / "lint" / "1" / "report.json").is_file()


@pytest.mark.parametrize(
    ("days", "deleted"), [(29, False), (31, True)], ids=["29-days-kept", "31-days-deleted"]
)
def test_job_logs_age_cut_off(
    tmp_path: Path, days: int, deleted: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = time.time()
    booley_dir = _project(tmp_path, "[retention]\njob_logs_days = 30\n")
    session = _session(booley_dir, "session", days, now)

    _start_lint(tmp_path, monkeypatch)

    assert session.exists() is not deleted


def test_zero_days_keeps_every_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    now = time.time()
    booley_dir = _project(tmp_path, "[retention]\njob_logs_days = 0\n")
    session = _session(booley_dir, "ancient", 400, now)
    run = _report_run(booley_dir, 400, now)

    _start_lint(tmp_path, monkeypatch)

    assert (session / "flow-reports" / "lint" / "1" / "report.json").is_file()
    assert not run.exists()


@pytest.mark.parametrize("where", ["main", "linked-worktree"])
def test_job_logs_days_is_read_from_the_checkout_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    now = time.time()
    config = "[retention]\njob_logs_days = 5\n"
    if where == "main":
        root = tmp_path
        common = _project(root, config)
    else:
        main, root = linked_worktree(tmp_path, monkeypatch, layout="snapshot", runtime="sandbox")
        _project(root, config)  # only the checkout that runs the Flow says 5 days
        common = main / ".booley"
    session = _session(common, "session", 6, now)

    _start_lint(root, monkeypatch)

    assert not session.exists()


def test_session_whose_job_record_cannot_run_is_deleted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A malformed record, or a file that is no record at all, never keeps its session."""
    now = time.time()
    booley_dir = _project(tmp_path)
    bad = _session(booley_dir, "bad-record", 40, now, record=_record("a-1", now))
    (bad / ".runtime" / "jobs" / "a-1.json").write_bytes(b"{not json")
    _age(bad, 40, now)
    other = _session(booley_dir, "other-file", 40, now, record=_record("a-2", now))
    (other / ".runtime" / "jobs" / "a-2.json").rename(other / ".runtime" / "jobs" / "a-2.txt")
    _age(other, 40, now)

    _start_lint(tmp_path, monkeypatch)

    assert not bad.exists()
    assert not other.exists()


@pytest.mark.parametrize("queued", [False, True], ids=["running", "queued"])
def test_session_with_unfinished_job_is_kept(
    tmp_path: Path, queued: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = time.time()
    booley_dir = _project(tmp_path)
    busy = _session(booley_dir, "busy", 40, now, record=_record("lint-1", now, queued=queued))
    idle = _session(booley_dir, "idle", 40, now)

    _start_lint(tmp_path, monkeypatch)

    assert (busy / ".runtime" / "jobs" / "lint-1.json").is_file()
    assert not idle.exists()


@pytest.mark.parametrize(
    "record",
    [
        pytest.param({"status": "done"}, id="done"),
        pytest.param({"status": "failed"}, id="failed"),
        pytest.param({"timeout_days": 7}, id="past-its-deadline"),
        pytest.param({"pid": None}, id="no-process"),
    ],
)
def test_session_whose_job_ended_or_expired_is_deleted(
    tmp_path: Path, record: dict[str, object], monkeypatch: pytest.MonkeyPatch
) -> None:
    now = time.time()
    booley_dir = _project(tmp_path)
    session = _session(booley_dir, "ended", 40, now, record=_record("lint-1", now, **record))  # type: ignore[arg-type]

    _start_lint(tmp_path, monkeypatch)

    assert not session.exists()


@needs_identity
def test_live_job_past_its_deadline_keeps_its_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = time.time()
    booley_dir = _project(tmp_path)
    assert _IDENTITY is not None
    live = _record(
        "lint-1", now, timeout_days=7, pid=os.getpid(), process_identity=_IDENTITY.to_payload()
    )
    busy = _session(booley_dir, "busy", 40, now, record=live)
    idle = _session(booley_dir, "idle", 40, now)

    _start_lint(tmp_path, monkeypatch)

    assert busy.exists()
    assert not idle.exists()


@needs_identity
def test_recycled_process_does_not_keep_its_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = time.time()
    booley_dir = _project(tmp_path)
    assert _IDENTITY is not None
    foreign = {**_IDENTITY.to_payload(), "start_token": _IDENTITY.start_token + 1}
    record = _record("lint-1", now, timeout_days=7, pid=os.getpid(), process_identity=foreign)
    session = _session(booley_dir, "recycled", 40, now, record=record)

    _start_lint(tmp_path, monkeypatch)

    assert not session.exists()


def test_recent_job_record_keeps_its_session_without_reading_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = time.time()
    booley_dir = _project(tmp_path)
    session = _session(booley_dir, "fresh-record", 40, now, record=_record("lint-1", now))
    record = session / ".runtime" / "jobs" / "lint-1.json"
    record.write_bytes(b"{not json")  # unparseable, but newer than the age

    _start_lint(tmp_path, monkeypatch)

    assert record.is_file()


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs POSIX named pipes")
def test_unreadable_job_record_keeps_its_session_without_blocking(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = time.time()
    booley_dir = _project(tmp_path)
    stuck = _session(booley_dir, "stuck", 40, now)
    jobs = stuck / ".runtime" / "jobs"
    jobs.mkdir(parents=True)
    os.mkfifo(jobs / "stuck.json")
    _age(stuck, 40, now)
    idle = _session(booley_dir, "idle", 40, now)

    with caplog.at_level(logging.WARNING, logger=_RETENTION_LOGGER):
        _start_lint(tmp_path, monkeypatch)

    assert stuck.exists()
    assert "cannot delete" in caplog.text and "stuck" in caplog.text
    assert not idle.exists()


def test_held_lock_skips_job_logs_and_never_waits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = time.time()
    booley_dir = _project(tmp_path)
    session = _session(booley_dir, "old-session", 40, now)
    run = _report_run(booley_dir, 40, now)
    lock = booley_dir_parts.JOB_LOGS_RETENTION_LOCK.under(booley_dir)
    lock.parent.mkdir(parents=True, exist_ok=True)

    with lock.open("a+b") as handle, try_file_lock(handle) as taken:
        assert taken
        result = _start_lint(tmp_path, monkeypatch)

    assert result.exit_code == 0, result.outcome.report_text
    assert (session / "flow-reports" / "lint" / "1" / "report.json").is_file()
    assert not run.exists()
    _start_lint(tmp_path, monkeypatch)
    assert not session.exists()


def test_no_job_logs_leaves_no_lock_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    booley_dir = _project(tmp_path)

    _start_lint(tmp_path, monkeypatch)

    assert not booley_dir_parts.JOB_LOGS_RETENTION_LOCK.under(booley_dir).exists()


@pytest.mark.parametrize("kind", ["fresh-file-deep-kept", "old-files-fresh-directory-deleted"])
def test_job_logs_age_follows_the_newest_file(
    tmp_path: Path, kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = time.time()
    booley_dir = _project(tmp_path)
    session = _session(booley_dir, "session", 40, now)
    deep = session / "a" / "b" / "c"
    deep.mkdir(parents=True)
    note = deep / "note.log"
    note.write_bytes(b"x\n")
    if kind == "fresh-file-deep-kept":
        _age(session, 40, now)
        os.utime(note, (now - DAY, now - DAY))
    else:
        _age(session, 40, now, directories=False)  # every directory stays as new as today

    _start_lint(tmp_path, monkeypatch)

    assert session.exists() is (kind == "fresh-file-deep-kept")


def test_empty_session_is_judged_by_its_own_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = time.time()
    booley_dir = _project(tmp_path)
    logs = booley_dir_parts.JOB_LOGS.under(booley_dir)
    fresh, stale = logs / "fresh", logs / "stale"
    fresh.mkdir(parents=True)
    stale.mkdir()
    _age(stale, 40, now)

    _start_lint(tmp_path, monkeypatch)

    assert fresh.is_dir()
    assert not stale.exists()


def test_entries_that_are_not_plain_sessions_are_left_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = time.time()
    booley_dir = _project(tmp_path)
    logs = booley_dir_parts.JOB_LOGS.under(booley_dir)
    outside = tmp_path / "outside"
    (outside / "keep").mkdir(parents=True)
    _age(outside, 400, now)
    logs.mkdir(parents=True)
    (logs / "notes.txt").write_bytes(b"x\n")
    (logs / ".hidden").mkdir()
    symlink_or_skip(logs / "linked", outside)
    for entry in (logs / "notes.txt", logs / ".hidden"):
        os.utime(entry, (now - 400 * DAY, now - 400 * DAY))

    _start_lint(tmp_path, monkeypatch)

    assert (logs / "notes.txt").is_file()
    assert (logs / ".hidden").is_dir()
    assert (outside / "keep").is_dir()


def test_session_holding_a_measure_target_run_is_kept(tmp_path: Path) -> None:
    """A ``measure --target`` run is stored below its Job's folder and is never deleted."""
    now = time.time()
    booley_dir = _project(tmp_path)
    standalone = _session(booley_dir, "standalone", 0, now)
    stored = (
        standalone
        / "run-1"
        / booley_dir_parts.MEASUREMENTS.pattern.rstrip("/")
        / "tree"
        / "r.json"
    )
    stored.parent.mkdir(parents=True)
    stored.write_bytes(b"{}\n")
    (standalone / "run-2").write_bytes(b"not a Job folder\n")
    (standalone / "run-3").mkdir()
    ended = _session(booley_dir, "ended", 40, now)
    _age(standalone, 40, now)

    _clean(tmp_path, booley_dir, now)

    assert stored.is_file()
    assert not ended.exists()


def test_session_without_a_measure_run_is_deleted_whatever_its_job_folders_hold(
    tmp_path: Path,
) -> None:
    now = time.time()
    booley_dir = _project(tmp_path)
    standalone = _session(booley_dir, "standalone", 0, now)
    (standalone / "run-1" / "other").mkdir(parents=True)
    _age(standalone, 40, now)

    _clean(tmp_path, booley_dir, now)

    assert not standalone.exists()


@pytest.mark.skipif(not hasattr(os, "O_DIRECTORY"), reason="checks a descriptor's directory entry")
def test_session_replaced_while_it_is_inspected_is_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = time.time()
    booley_dir = _project(tmp_path)
    old = _session(booley_dir, "old-session", 40, now)
    logs = old.parent
    real_scandir = os.scandir
    listings = 0

    def scandir(
        path: object,
    ) -> object:  # another process takes the name while the files are listed
        nonlocal listings
        if isinstance(path, int):
            listings += 1
            if listings == 2:  # the first descriptor listing is the sessions themselves
                old.rename(logs / "elsewhere")
                (logs / "old-session").mkdir()
                (logs / "old-session" / "live.log").write_bytes(b"x\n")
        return real_scandir(path)  # type: ignore[arg-type]

    monkeypatch.setattr(os, "scandir", scandir)  # boundary: the swap races the listing
    _clean(tmp_path, booley_dir, now)

    assert (logs / "old-session" / "live.log").is_file()
    assert not (logs / ".pruned-old-session").exists()
    assert (logs / "elsewhere").is_dir()


def test_budget_spent_deletes_no_session(tmp_path: Path) -> None:
    now = time.time()
    booley_dir = _project(tmp_path)
    session = _session(booley_dir, "old-session", 40, now)

    ticks = iter(range(10_000))

    # The first reading sets the deadline two seconds ahead; every later one is far past it.
    _clean(tmp_path, booley_dir, now, clock=lambda: 0.0 if next(ticks) == 0 else 1e9)

    assert session.exists()


def test_job_logs_deletion_error_never_changes_the_flow_outcome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    now = time.time()
    booley_dir = _project(tmp_path)
    session = _session(booley_dir, "old-session", 40, now)
    real_unlink = os.unlink

    def failing_unlink(path: str | os.PathLike[str], *args: object, **kwargs: object) -> None:
        name = os.fspath(path)
        # By path the tombstone is in the name; by descriptor only the entry's own name is.
        in_tombstone = ".pruned-" in name or (
            kwargs.get("dir_fd") is not None and Path(name).name == "report.json"
        )
        if in_tombstone:
            raise PermissionError(13, "denied", name)
        real_unlink(path, *args, **kwargs)  # type: ignore[arg-type]

    with caplog.at_level(logging.WARNING, logger=_RETENTION_LOGGER):
        monkeypatch.setattr(os, "unlink", failing_unlink)  # boundary: the filesystem refuses
        result = _start_lint(tmp_path, monkeypatch)
        monkeypatch.setattr(os, "unlink", real_unlink)

    tombstone = session.parent / ".pruned-old-session"
    assert result.exit_code == 0, result.outcome.report_text
    assert (tombstone / "flow-reports" / "lint" / "1" / "report.json").is_file()
    assert "cannot delete" in caplog.text and ".pruned-old-session" in caplog.text
    _start_lint(tmp_path, monkeypatch)
    assert not tombstone.exists()
