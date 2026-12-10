"""Cases from ``test_session_runtime.py`` that exercise real OS behavior on a Windows host."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from booley.core.booley_dir import BooleyPaths
from booley.runtime import execution_records, health
from booley.runtime.images import project_image
from booley.runtime.session import (
    issuance_invalidation,
    runtime_attachment,
    session_argv,
    t3_relay,
)
from booley.runtime.session import session_runtime as sr
from booley.runtime.session.session_refresh import RefreshImage
from tests.fake_docker_executable import FakeDocker
from tests.harness.session_support import (
    attach_commands,
    capture_sandbox_executions,
    isolate_session_cli,
    run_cli,
)
from tests.harness.test_session_runtime import (
    _REAL_DEVCONTAINERS_CONTAINERS,
    _attachments,
    _changes,
    _isolate_session_admission,  # noqa: F401  autouse fixture
    _linked_project,
    _linked_sandbox,
    _record,
    _relay_module,
    _running_headless,
    _sandbox_state,
    _spec,
    _write_spec,
    attached,  # noqa: F401  (fixture)
    cli_project,  # noqa: F401  (fixture)
    fake_docker,  # noqa: F401  (fixture)
    project_sandbox_resolution,  # noqa: F401  (fixture)
    relay_ports,  # noqa: F401  (fixture)
    started,  # noqa: F401  (fixture)
    workspace,  # noqa: F401  (fixture)
)
from tests.lifecycle_lock_support import held_lifecycle_lock, observe_lifecycle_contention
from tests.pipe_holding_tree import (
    heartbeat_tree,
    parent_argv,
    start_deadline_after_tree_start,
    wait_until_heartbeat_stops,
)
from tests.time_budget import hang_guard_s, scaled


@pytest.mark.parametrize("entry", [sr.up, sr.ensure])  # `ensure` is what starts the relay
def test_session_up_waits_for_lifecycle_lock(
    workspace: Path,  # noqa: F811 -- shared fixture keeps its required name
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    entry: Callable[[Path], object],
) -> None:
    lock_path = tmp_path / "host-config" / "locks" / "docker-lifecycle.lock"
    waiting = observe_lifecycle_contention(monkeypatch)

    with held_lifecycle_lock(lock_path) as holder, ThreadPoolExecutor(max_workers=1) as executor:
        result = executor.submit(entry, workspace)
        assert waiting.wait(hang_guard_s())
        # Without a spec `up` refuses at once, so only a held lock keeps it pending.
        assert not result.done()
        holder.release()
        with pytest.raises(sr.SessionError, match="booley session refresh"):
            result.result(timeout=hang_guard_s())

    assert "host Docker lifecycle is busy" in caplog.text


def test_doctor_start_checks_recovery_after_taking_lifecycle_lock(
    workspace: Path,  # noqa: F811 -- shared fixture keeps its required name
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lock_path = tmp_path / "host-config" / "locks" / "docker-lifecycle.lock"
    waiting = observe_lifecycle_contention(monkeypatch)

    with held_lifecycle_lock(lock_path) as holder, ThreadPoolExecutor(max_workers=1) as executor:
        result = executor.submit(sr.up_without_recovery, workspace)
        assert waiting.wait(hang_guard_s())
        issuance_invalidation.prepare(str(tmp_path / "another-project"))
        holder.release()
        with pytest.raises(sr.RecoveryPendingError):
            result.result(timeout=hang_guard_s())

    assert issuance_invalidation.pending_invalidations() == (str(tmp_path / "another-project"),)


class TestContainerName:
    def test_same_basename_projects_do_not_collide(self, tmp_path: Path):
        first = tmp_path / "one" / "i2c"
        second = tmp_path / "two" / "i2c"
        first.mkdir(parents=True)
        second.mkdir(parents=True)
        assert sr.session_container_name(first) != sr.session_container_name(second)


class TestSessionRefresh:
    def test_session_command_coordinator_fits_on_a_screen(self):
        import inspect

        from booley.harness import booley

        # Pins source structure, which #4359 owns; the public CLI cannot reach a line count.
        assert len(inspect.getsourcelines(booley._cmd_session)[0]) <= 50

    def test_refresh_configures_progress_before_reconciling_image(
        self,
        workspace: Path,  # noqa: F811 -- shared fixture keeps its required name
        cli_project: FakeDocker,  # noqa: F811 -- shared fixture keeps its required name
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from booley.harness import session_refresh
        from booley.harness.setup import common as setup_common
        from booley.runtime.session.session_refresh import RefreshResult

        result = RefreshResult(
            RefreshImage("sha256:fresh", None, None, False), "replaced", "old", "new"
        )
        events: list[str] = []
        # Only call order is pinned: the real refresh needs a Docker image rebuild, and the
        # progress configuration has no public effect to observe before it runs.
        monkeypatch.setattr(
            setup_common, "configure_progress_output", lambda: events.append("configure")
        )
        monkeypatch.setattr(
            session_refresh,
            "refresh",
            lambda *_args, **_kwargs: events.append("reconcile") or result,
        )

        assert run_cli(monkeypatch, ["-C", str(workspace), "session", "refresh"]) == 0

        assert events == ["configure", "reconcile"]

    def test_enter_strips_the_separator_and_allocates_a_tty_for_two_terminals(
        self,
        workspace: Path,  # noqa: F811 -- shared fixture keeps its required name
        attached: SimpleNamespace,  # noqa: F811 -- shared fixture keeps its required name
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        isolate_session_cli(monkeypatch, workspace.parent)
        # The Doctor-due check reads host health state that no session command can set up.
        monkeypatch.setattr(health, "due_reason", lambda _root: None)
        monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
        monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
        _running_headless(attached.docker, workspace)

        argv = ["-C", str(workspace), "session", "enter", "--", "echo", "ready"]
        assert run_cli(monkeypatch, argv) == 0

        ((_, command, kwargs),) = _attachments(attached)
        assert command == ["echo", "ready"]
        assert kwargs["tty"] is True

    @pytest.mark.parametrize(
        ("expected", "output", "failure"),
        [
            pytest.param(
                {"source": "wheel-source", "sha256": "b" * 64},
                {"source": "wheel-source", "sha256": "b" * 64},
                None,
                id="exact-identity",
            ),
            pytest.param({}, None, None, id="no-expectations"),
            pytest.param({"source": "wheel-source"}, "not-json", "wheel identity", id="malformed"),
            pytest.param(
                {"source": "wheel-source", "sha256": "b" * 64},
                {"source": "other-source", "sha256": "b" * 64},
                "source_fingerprint wheel-source -> other-source",
                id="other-source",
            ),
        ],
    )
    def test_verify_refreshed_session(
        self,
        workspace: Path,  # noqa: F811 -- shared fixture keeps its required name
        fake_docker: FakeDocker,  # noqa: F811 -- shared fixture keeps its required name
        expected: dict[str, str],
        output: dict[str, str] | str | None,
        failure: str | None,
    ) -> None:
        image_id = "sha256:" + "a" * 64
        name = sr.session_container_name(workspace)
        fake_docker.containers[name] = image_id
        stdout = (
            output
            if isinstance(output, str)
            else json.dumps(
                {**(output or {}), "package_version": "0.2.6", "module_version": "0.2.6"}
            )
        )
        fake_docker.answer("exec", name, "python3 -I -c", stdout=stdout, stderr="probe failed")

        def verify() -> None:
            sr.verify_refreshed_session(
                workspace,
                image_id,
                expected_wheel_source_fingerprint=expected.get("source"),
                expected_wheel_sha256=expected.get("sha256"),
            )

        if failure is None:
            verify()
        else:
            with pytest.raises(sr.SessionError, match="wheel identity") as caught:
                verify()
            assert failure in str(caught.value)
            assert "wheel_sha256" not in str(caught.value)

        probes = [call for call in fake_docker.calls if call[0] == "exec"]
        if expected:
            assert [call[:2] for call in probes] == [["exec", name]]
            assert probes[0][2:5] == ["python3", "-I", "-c"]
        else:
            assert probes == []

    def test_down_up_never_announces_persisted_stale_doctor_findings(
        self,
        workspace: Path,  # noqa: F811 -- shared fixture keeps its required name
        cli_project: FakeDocker,  # noqa: F811 -- shared fixture keeps its required name
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        from booley.harness import doctor_deep

        down = ["-C", str(workspace), "session", "down"]
        monkeypatch.setattr(sr, "down", lambda _root, **_kwargs: sr.DownResult(headless=True))
        assert run_cli(monkeypatch, down) == 0
        capsys.readouterr()

        monkeypatch.setattr(
            sr, "ensure", lambda *_args, **_kwargs: sr.EnsureResult("session", True)
        )
        monkeypatch.setattr(health, "due_reason", lambda _root: "Doctor inputs changed")
        monkeypatch.setattr(
            health,
            "consume_changed_snapshot",
            lambda *_args, **_kwargs: pytest.fail("stale Doctor summary was consumed"),
        )
        # The deep status would probe the Sandbox through Docker.
        monkeypatch.setattr(
            doctor_deep,
            "observe_deep_status",
            lambda *_args, **_kwargs: SimpleNamespace(render=lambda: "deep status"),
        )

        assert run_cli(monkeypatch, ["-C", str(workspace), "session", "up"]) == 0

        output = capsys.readouterr()
        assert "Automatic Doctor is running" in output.err
        assert "Doctor inputs changed" in output.err
        assert "Sandbox ready: session" in output.out


def test_spawn_passes_credential_in_child_env_without_secret_argv(
    workspace,  # noqa: F811 -- shared fixture keeps its required name
    monkeypatch,
    fake_docker,  # noqa: F811 -- shared fixture keeps its required name
):
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "SYNTHETIC_SECRET")
    spec = _spec(workspace, credentials={"CLAUDE_CODE_OAUTH_TOKEN": "PLAN_VALUE_UNUSED"})
    fake_docker.images[spec.image] = spec.image
    command = session_argv.docker_run_argv_from_spec(spec, "test")
    # Only `run_argv` handing `DockerRunArgv.environment` to the child can now carry the secret.
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "changed-after-build")

    assert sr.run_argv(command).returncode == 0

    assert "SYNTHETIC_SECRET" not in str(fake_docker.calls)
    environment = fake_docker.containers["test"]["Env"]
    assert "CLAUDE_CODE_OAUTH_TOKEN=SYNTHETIC_SECRET" in environment


@pytest.mark.parametrize("action", ["up", "enter", "down", "status", "pair"])
def test_devcontainers_container_is_never_the_sandbox(
    workspace: Path,  # noqa: F811 -- shared fixture keeps its required name
    attached: SimpleNamespace,  # noqa: F811 -- shared fixture keeps its required name
    monkeypatch: pytest.MonkeyPatch,
    action: str,
) -> None:
    from booley.runtime.session import session_admission

    if _REAL_DEVCONTAINERS_CONTAINERS is not None:
        monkeypatch.setattr(
            session_admission, "devcontainers_containers", _REAL_DEVCONTAINERS_CONTAINERS
        )
    if action in ("up", "enter"):
        image = project_image.project_image_name(workspace)
        _write_spec(workspace, _spec(workspace, egress="unproxied", image=image))
        attached.docker.networks = {}
    attached.docker.containers["editor"] = _record(
        _sandbox_state(workspace, vscode=True, name="editor", running=True)
    )
    stop_cmd = "& 'docker' 'stop' 'editor'" if os.name == "nt" else "docker stop editor"
    rm_cmd = "& 'docker' 'rm' 'editor'" if os.name == "nt" else "docker rm editor"

    if action in ("up", "enter"):
        with pytest.raises(sr.SandboxEntrySkippedError) as caught:
            sr.up(workspace) if action == "up" else sr.enter(workspace, ["hostname"], tty=False)
        assert type(caught.value).__name__ == "DevContainersContainerError"
        message = str(caught.value)
        assert "'editor'" in message
        assert f"`{stop_cmd}`" in message
        assert f"`{rm_cmd}`" in message
        assert "booley session up" in message
        assert "VS Code" not in message
    elif action == "down":
        assert not sr.down(workspace)
    elif action == "status":
        assert sr.status(workspace) == "absent"
    else:
        with pytest.raises(sr.SessionError) as caught:
            sr.pairing_link(workspace)
        assert str(caught.value) == "no running Sandbox; run `booley session up`"
        assert "VS Code" not in str(caught.value)

    assert _changes(attached.docker) == []
    assert "editor" in attached.docker.containers


def test_project_sandbox_resolution_symlink_alias(workspace, project_sandbox_resolution):  # noqa: F811 -- shared fixture keeps its required name
    alias = workspace.parent / "alias"
    alias.symlink_to(workspace, target_is_directory=True)
    assert sr.resolve_running_sandbox(alias).container_id == project_sandbox_resolution.state["Id"]


@pytest.mark.parametrize("mode", ["command", "shell"])
def test_session_enter_from_booley_worktree_uses_owner_and_worktree_cwd(
    tmp_path, monkeypatch, mode
):
    root, linked = _linked_project(tmp_path, monkeypatch, sandbox_pointer=True)
    _linked_sandbox(tmp_path, monkeypatch, root)
    (linked / ".booley").mkdir()
    child = linked / "rtl"
    child.mkdir()
    monkeypatch.chdir(child)
    calls = attach_commands(monkeypatch)
    command = ["printf", "%s", "a b;$HOME"] if mode == "command" else ["/bin/bash", "-l"]
    result = run_cli(
        monkeypatch, ["session", "enter", *(["--", *command] if mode == "command" else [])]
    )
    container = "id-" + sr.session_container_name(root)
    observed = [(r, n, c, kw.get("cwd")) for r, n, c, kw in calls]
    assert observed == [(root, container, command, "/work/.booley/worktrees/goal/rtl")], (
        "session enter must use the owning Project and mapped worktree cwd"
    )
    assert result == 0
    assert calls[0][3]["tty"] is False


def test_session_enter_selected_worktree_ignores_unrelated_cwd(tmp_path, monkeypatch):
    root, linked = _linked_project(tmp_path, monkeypatch)
    _linked_sandbox(tmp_path, monkeypatch, root)
    (linked / ".booley").mkdir()
    monkeypatch.chdir(tmp_path)
    calls = attach_commands(monkeypatch)
    run_cli(monkeypatch, ["-C", str(linked), "session", "enter", "--", "pwd"])
    assert [(r, kw.get("cwd")) for r, _, _, kw in calls] == [
        (root, "/work/.booley/worktrees/goal")
    ], "explicit worktree selection must control session cwd"


def test_enter_passes_worktree_cwd_to_docker_exec(tmp_path, monkeypatch):
    root, linked = _linked_project(tmp_path, monkeypatch)
    docker = _linked_sandbox(tmp_path, monkeypatch, root)
    (linked / ".booley").mkdir()
    runs = capture_sandbox_executions(monkeypatch, exit_code=7)
    assert run_cli(monkeypatch, ["session", "enter", "--", "printf", "a b;$HOME"]) == 7
    container = "id-" + sr.session_container_name(root)
    cwd = "/work/.booley/worktrees/goal"
    argv = runs[0].argv
    assert argv[argv.index("--workdir") + 1] == cwd, "linked worktree cwd must reach docker exec"
    assert argv.index("--workdir") < argv.index(container)
    # No shell starts the command, so Booley sets the PWD a shell would (Claude's header).
    at = argv.index(f"PWD={cwd}")
    assert argv[at - 1] == "-e"
    assert at < argv.index(container)
    assert argv[-2:] == ["printf", "a b;$HOME"]
    assert any(argv[i : i + 3] == ["python3", "-P", "-m"] for i in range(len(argv))), (
        "supervisor bootstrap must ignore worktree import shadowing"
    )
    assert runs[0].project_data == root / ".booley"
    probe = next(c for c in docker.calls if c[0] == "exec")
    assert probe[:9] == [
        *("exec", "--user", "agent", "--workdir", "/"),
        *(container, "python3", "-I", "-c"),
    ]
    assert probe[-1] == cwd


@pytest.mark.parametrize("mode", ["command", "shell"])
def test_external_worktree_enter_refuses_before_runtime(tmp_path, monkeypatch, capsys, mode):
    root, _linked = _linked_project(tmp_path, monkeypatch, external=True)
    docker = _linked_sandbox(tmp_path, monkeypatch, root)
    calls = attach_commands(monkeypatch)
    result = run_cli(
        monkeypatch, ["session", "enter", *(["--", "pwd"] if mode == "command" else [])]
    )
    text = capsys.readouterr().err
    assert (
        result == 2
        and not calls
        and not docker.calls
        and "run from the Project Root" in text
        and "mount" in text
    ), "unmounted linked enter must refuse before runtime selection"


def test_enter_rejects_unavailable_mapped_cwd(tmp_path, monkeypatch):
    root, linked = _linked_project(tmp_path, monkeypatch)
    docker = _linked_sandbox(tmp_path, monkeypatch, root)
    (linked / ".booley").mkdir()
    docker.answer("exec --user agent", code=1, stderr="inaccessible")
    runs = capture_sandbox_executions(monkeypatch)
    with pytest.raises(sr.SessionError, match="directory"):
        sr.enter(root, ["pwd"], tty=False, cwd="/work/.booley/worktrees/goal")
    assert runs == []


def test_run_timeout_kills_the_tree_and_returns_promptly(tmp_path, monkeypatch):
    """A timed call ends with ``TimeoutExpired`` soon and leaves no descendant running."""
    with heartbeat_tree(tmp_path) as paths:
        argv = parent_argv(tmp_path, sys.executable, paths, "live")
        started = start_deadline_after_tree_start(monkeypatch, paths)
        with pytest.raises(subprocess.TimeoutExpired):
            sr.run_argv(argv, timeout=scaled(2))
        elapsed = time.monotonic() - started[0]
        assert elapsed < scaled(25), f"run_argv hung {elapsed:.1f}s on a pipe held by a grandchild"
        assert wait_until_heartbeat_stops(paths["heartbeat"]), (
            "grandchild still running after the timeout"
        )


class TestT3CodeRelay:
    def test_the_relay_never_imports_from_its_working_directory(
        self,
        workspace: Path,  # noqa: F811 -- shared fixture keeps its required name
        tmp_path: Path,
        relay_ports: range,  # noqa: F811 -- shared fixture keeps its required name
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _relay_module(monkeypatch, relay_ports)
        shadow, marker = tmp_path / "shadow", tmp_path / "ran"
        shadow.mkdir()
        (shadow / "booley.py").write_bytes(f"open({str(marker)!r}, 'w').close()\n".encode())
        monkeypatch.chdir(shadow)
        try:
            t3_relay.start(workspace, "one")
        finally:
            t3_relay.stop(workspace)

        assert not marker.exists()

    @pytest.mark.skipif(sys.platform != "win32", reason="only Windows gives a child a console")
    def test_the_relay_starts_without_a_console_window(
        self,
        workspace: Path,  # noqa: F811 -- shared fixture keeps its required name
        relay_ports: range,  # noqa: F811 -- shared fixture keeps its required name
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _relay_module(monkeypatch, relay_ports)
        real_popen = subprocess.Popen
        relay_flags: list[int] = []

        def spy(argv: list[str], **kwargs: Any) -> subprocess.Popen[str]:
            if "booley.runtime.session.t3_relay" in argv:
                relay_flags.append(kwargs.get("creationflags", 0))
            return real_popen(argv, **kwargs)

        monkeypatch.setattr(  # boundary: process creation; the spy forwards to the real Popen
            subprocess, "Popen", spy
        )
        try:
            started_relay = t3_relay.start(workspace, "one")
        finally:
            t3_relay.stop(workspace)

        assert started_relay.port in relay_ports
        assert len(relay_flags) == 1
        assert relay_flags[0] & subprocess.CREATE_NO_WINDOW
        assert relay_flags[0] & subprocess.CREATE_NEW_PROCESS_GROUP


_TRANSPORT_CHILD = """
import json, os, sys
execution_id, booley_dir = sys.argv[1], sys.argv[2]
root = os.path.join(booley_dir, ".runtime", "executions", execution_id)
record = {
    "schema_version": int(sys.argv[3]),
    "state": "terminal",
    "exit_code": 3,
    "tree_terminal": True,
    "terminal_cause": "exited",
}
with open(os.path.join(root, "record.json.tmp"), "w", encoding="utf-8") as stream:
    json.dump(record, stream)
os.replace(os.path.join(root, "record.json.tmp"), os.path.join(root, "record.json"))
"""


@pytest.mark.skipif(sys.platform != "win32", reason="Windows has no SIGHUP to capture")
def test_host_attachment_supervises_a_transport_child_on_windows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "project"
    (root / ".booley").mkdir(parents=True)
    monkeypatch.setenv("BOOLEY_DIR", str(root / ".booley"))
    booley_dir = BooleyPaths.for_checkout(root).checkout_dir

    def transport(
        _container: str, _supervisor: list[str], *, env: Mapping[str, str], **_kwargs: object
    ) -> list[str]:
        """A real child in place of `docker exec`: no Docker runs on the Windows runners."""
        execution_id = env[execution_records.RUNTIME_EXECUTION_ENV]
        version = str(execution_records.PROTOCOL_VERSION)
        return [sys.executable, "-c", _TRANSPORT_CHILD, execution_id, str(booley_dir), version]

    monkeypatch.setattr(  # boundary: the `docker exec` argv; Windows runners have no Docker
        runtime_attachment, "exec_argv", transport
    )
    # Host signals are captured only on the main thread, where the SIGHUP probe runs.
    assert threading.current_thread() is threading.main_thread()
    handlers = {signum: signal.getsignal(signum) for signum in (signal.SIGINT, signal.SIGTERM)}

    result = runtime_attachment.run_command(root, "container", ["true"], tty=False)

    assert result == runtime_attachment.ExecutionResult(3, "terminal", True, "exited")
    assert {signum: signal.getsignal(signum) for signum in handlers} == handlers
