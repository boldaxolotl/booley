"""``booley session down`` names the Standalone Jobs that die with the Sandbox (#2300)."""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import Any

import pytest

from booley.core import booley_dir as booley_dir_module
from booley.harness import sandbox_stop_warning
from booley.harness.standalone_job import standalone_jobs_dir
from booley.runtime import job_records
from booley.runtime.pid import capture_process_identity
from booley.runtime.session import session_admission
from tests.fake_docker_executable import install_fake_docker
from tests.harness.session_support import isolate_session_cli, run_cli
from tests.time_budget import scaled

linux_only = pytest.mark.skipif(
    not sys.platform.startswith("linux"),
    reason="the Sandbox probe reads Linux /proc; Sandboxes are Linux containers",
)

NOW = 1_800_000_000.0  # 2027-01-15T08:00:00Z
STARTED_AT = "2027-01-15T06:58:00Z"  # 1h 02m before NOW
DEAD_PID = 4_194_305  # above the Linux pid_max ceiling: never a live process


def _write(
    booley_dir: Path,
    run_id: str,
    *,
    status: str = "running",
    identity: dict[str, Any] | None = None,
    argv: list[str] | None = None,
) -> None:
    record = job_records.JobRecord(
        run_id=run_id,
        endpoint="sim",
        started_at=STARTED_AT,
        timeout_s=60,
        argv=argv or ["booley", "flow", "sim", "--target", "sim_fifo"],
        status=status,
        work_dir="/workspace/wt",
        process_identity=identity,
    )
    job_records.write_record_strict(record, booley_dir / standalone_jobs_dir(Path()))


def _own_identity() -> dict[str, Any]:
    identity = capture_process_identity(os.getpid())
    assert identity is not None
    return identity.to_payload()


class _SessionDown:
    """Run `booley session down` for one Session of a Project whose Booley Directory is here."""

    def __init__(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        self._monkeypatch = monkeypatch
        self._capsys = capsys
        self.root = tmp_path / "project"
        self.booley_dir = self.root / ".booley"
        self.booley_dir.mkdir(parents=True)
        # The warnings name each Job's run time, so the wall clock is fixed.
        monkeypatch.setattr(sandbox_stop_warning, "wall_clock", lambda: NOW)
        monkeypatch.chdir(self.root)
        monkeypatch.setenv("BOOLEY_DIR", str(self.booley_dir))
        booley_dir_module.reset_cache()
        isolate_session_cli(monkeypatch, tmp_path)
        # The probe's `docker exec` runs here, as in a Sandbox that mounts this Booley Directory.
        self.docker = install_fake_docker(tmp_path / "docker", monkeypatch, {}, images={})
        self.name = self.docker.add_headless_session(self.root)

    def answer(self, code: int = 0, stdout: str = "", stderr: str = "") -> None:
        """Answer the probe's `docker exec` instead of running it."""
        self.docker.answer("exec", "python3", code=code, stdout=stdout, stderr=stderr)

    def __call__(self, *, running: bool = True) -> str:
        """Return stderr; the command exits 0 and removes the Session."""
        if not running:
            self.docker.containers[self.name] = self.docker.containers[self.name] | {
                "Running": False
            }
        code = run_cli(self._monkeypatch, ["-C", str(self.root), "session", "down"])
        out = self._capsys.readouterr()
        assert code == 0, out.err
        assert out.out == f"removed {self.name}\n"
        return out.err

    def probes(self) -> list[list[str]]:
        return [call for call in self.docker.calls if call[0] == "exec"]


@pytest.fixture
def session_down(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> _SessionDown:
    return _SessionDown(monkeypatch, tmp_path, capsys)


def _answer(
    session_down: _SessionDown, running: list[Any], unreadable: list[str] | None = None
) -> None:
    session_down.answer(stdout=json.dumps({"running": running, "unreadable": unreadable or []}))


def test_session_down_names_running_standalone_job_and_completes(
    session_down: _SessionDown,
) -> None:
    record = job_records.JobRecord(
        run_id="r1",
        endpoint="sim",
        started_at=STARTED_AT,
        timeout_s=60,
        argv=["booley", "flow", "sim", "--target", "sim_fifo"],
        work_dir="/workspace/wt",
    )

    _answer(session_down, [record.to_dict()])
    err = session_down()

    assert err == (
        "warning: Standalone Job flow sim (Target sim_fifo, worktree /workspace/wt) "
        "has run for 1h 02m and stops with the Sandbox\n"
    )
    (argv,) = session_down.probes()
    assert argv[argv.index("-i") + 1] == f"id-{session_down.name}"
    assert argv[argv.index("python3") :][:2] == ["python3", "-I"]
    verbs = [call[0] for call in session_down.docker.calls]
    assert verbs.index("exec") < verbs.index("stop"), "the probe runs before the stop"


@linux_only
def test_probe_keeps_only_live_running_records(session_down: _SessionDown) -> None:
    own = _own_identity()
    booley = session_down.booley_dir

    def write(run_id: str, **kwargs: Any) -> None:
        _write(booley, run_id, argv=["booley", "flow", "sim", "--target", run_id], **kwargs)

    write("live", identity=own)
    write("no-identity", identity=None)
    write("dead", identity={**own, "pid": DEAD_PID})
    write("reused", identity={**own, "start_token": own["start_token"] + 1})
    write("earlier-sandbox", identity={**own, "identity_scope": "pid:[1]"})
    write("finished", status="done", identity=own)
    # An identity the probe cannot judge counts as live: warn rather than hide the Job.
    write("scopeless", identity={"pid": own["pid"], "start_token": own["start_token"]})

    err = session_down()

    assert sorted(re.findall(r"\(Target (\S+),", err)) == ["live", "no-identity", "scopeless"]
    assert err.count("\n") == 3


@linux_only
def test_probe_reports_nothing_without_records_dir(session_down: _SessionDown) -> None:
    err = session_down()

    assert err == ""


@pytest.mark.parametrize(
    ("reply", "reason"),
    [
        ((1, "", "docker: no such container\n"), "no such container"),
        ((0, "not json", ""), "Expecting value"),
        ((0, '{"running": "x"}', ""), "no 'running' list"),
        (None, "the Sandbox is not running"),
    ],
    ids=["exit-code", "not-json", "bad-shape", "sandbox-stopped"],
)
def test_session_down_skips_check_and_completes(
    session_down: _SessionDown, reply: tuple[int, str, str] | None, reason: str
) -> None:
    if reply is not None:
        session_down.answer(*reply)

    err = session_down(running=reply is not None)

    assert err.startswith("warning: skipped the running Standalone Job check: ")
    assert reason in err
    assert err.count("\n") == 1


def test_session_down_completes_after_the_probe_times_out(
    session_down: _SessionDown, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Private: the probe's 15 s bound is a module constant no caller sets; the test needs
    # it to expire while the shared fake holds the probe's `docker exec`.
    monkeypatch.setattr(sandbox_stop_warning, "_PROBE_TIMEOUT_S", scaled(0.5))
    session_down.answer()  # no probe process runs inside that bound
    session_down.docker.pause_after("exec")

    err = session_down()

    assert err.startswith("warning: skipped the running Standalone Job check: ")
    assert "timed out" in err


def test_probe_without_a_docker_cli_is_skipped(session_down: _SessionDown) -> None:
    (sandbox,) = session_admission.running_project_sandboxes(session_down.root)

    with session_down.docker.absent():
        (line,) = sandbox_stop_warning.standalone_job_warnings(sandbox)

    assert line.startswith("warning: skipped the running Standalone Job check: ")
    assert "No such file or directory" in line


@linux_only
def test_unreadable_record_is_named_and_live_jobs_still_warned(session_down: _SessionDown) -> None:
    booley = session_down.booley_dir
    _write(booley, "live", identity=_own_identity(), argv=["booley", "specialist", "rtl"])
    records_dir = booley / standalone_jobs_dir(Path())
    (records_dir / "broken.json").write_bytes(b"{not json")
    (records_dir / "bad-schema.json").write_bytes(b'{"status": "running", "run_id": "bad-schema"}')

    err = session_down()

    assert err.splitlines() == [
        "warning: Standalone Job specialist sim (worktree /workspace/wt) "
        "has run for 1h 02m and stops with the Sandbox",
        "warning: skipped the running Standalone Job check: "
        "unreadable Job records: bad-schema.json, broken.json",
    ]


@pytest.mark.parametrize(
    "bad_fields",
    [{"argv": {"x": 1, "y": 2}}, {"started_at": 5}],
    ids=["argv-not-a-list", "started-at-not-a-string"],
)
def test_wrong_typed_running_record_is_unreadable_not_a_crash(
    session_down: _SessionDown, bad_fields: dict[str, Any]
) -> None:
    good = job_records.JobRecord(
        run_id="good", endpoint="sim", started_at=STARTED_AT, timeout_s=60, argv=["booley", "flow"]
    )
    bad = {**good.to_dict(), "run_id": "bad", **bad_fields}

    _answer(session_down, [good.to_dict(), bad])
    err = session_down()

    assert err.splitlines() == [
        "warning: Standalone Job flow sim (worktree unknown) has run for 1h 02m "
        "and stops with the Sandbox",
        "warning: skipped the running Standalone Job check: unreadable Job records: bad.json",
    ]
