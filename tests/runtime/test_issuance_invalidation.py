"""Crash-safe Sandbox invalidation tests."""

from __future__ import annotations

import hashlib
import json
import os
import threading
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path

import pytest
from tests.fake_docker_executable import FakeDocker, install_fake_docker
from tests.lifecycle_lock_support import observe_lifecycle_contention
from tests.session_issuance_support import (
    SANDBOX_IMAGE_ID,
    install_trusted_validator,
    issue_built,
    plain_builder,
    sandbox_image,
)
from tests.time_budget import hang_guard_s

from booley.audit.diagnostic_results import Findings, Severity
from booley.core.host_shell import quote_arg
from booley.core.user_paths import config_dir
from booley.eda.provisioning import authority
from booley.eda.provisioning.licensing import flexnet_docker
from booley.harness import eda_grants, host_diagnostics
from booley.runtime import (
    issuance_invalidation,
    session_issuance,
    session_refresh,
    session_runtime,
)


@pytest.fixture(autouse=True)
def docker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeDocker:
    """Private config and an empty Docker host that real cleanup can run against."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    return install_fake_docker(tmp_path / "docker-bin", monkeypatch, {})


@pytest.mark.parametrize("legacy", [False, True])
def test_recovery_withdraws_stamp_and_cleans_resources(
    tmp_path: Path, docker: FakeDocker, legacy: bool
) -> None:
    identity = str((tmp_path / "project").resolve())
    journal = issuance_invalidation.journal_store().path(identity)
    if legacy:
        document = {"schema_version": 1, "project_root": identity, "cleanup_resources": False}
        issuance_invalidation.journal_store().write(identity, json.dumps(document))
    else:
        issuance_invalidation.prepare(identity)
    stamps = session_issuance.stamp_store()
    stamps.write(identity, json.dumps({"project_root": identity}))
    recovered: list[bool] = []
    recovery = threading.Thread(
        target=lambda: recovered.append(
            issuance_invalidation.shared_recovery_blocks_command(read_only=False)
        )
    )

    docker.pause_after("container", "ls")
    recovery.start()
    try:
        docker.wait_until_paused()
        # Authority is withdrawn before cleanup starts, and the journal outlives it.
        assert not stamps.path(identity).exists()
        assert journal.exists()
    finally:
        docker.resume()
        recovery.join(hang_guard_s())

    assert recovered == [True]
    assert not journal.exists()
    selector = "label=booley.project-id=" + hashlib.sha256(identity.encode()).hexdigest()
    assert ["container", "ls", "-aq", "--filter", selector] in docker.calls
    assert ["network", "ls", "-q", "--filter", selector] in docker.calls


def test_interrupted_cleanup_remains_pending_until_a_later_recovery(
    tmp_path: Path, docker: FakeDocker
) -> None:
    identity = str((tmp_path / "project").resolve())
    issuance_invalidation.prepare(identity)
    stamps = session_issuance.stamp_store()
    stamps.write(identity, json.dumps({"project_root": identity}))
    docker.answer("container", "ls", stdout="stale")
    docker.answer("container", "rm", code=1, stderr="device or resource busy")

    with pytest.raises(issuance_invalidation.InvalidationError, match="residual objects"):
        issuance_invalidation.recover_project_locked(identity)

    assert not stamps.path(identity).exists()
    assert issuance_invalidation.pending_invalidations() == (identity,)
    docker.answer("container", "rm")
    assert issuance_invalidation.recover_all_locked() == (identity,)
    assert issuance_invalidation.pending_invalidations() == ()


def test_misnamed_journal_repair_names_the_cleanup_it_still_owes(
    tmp_path: Path, docker: FakeDocker
) -> None:
    project_identity = str((tmp_path / "project").resolve())
    different_identity = str((tmp_path / "different-project").resolve())
    issuance_invalidation.prepare(project_identity)
    journal = issuance_invalidation.journal_store().path(project_identity)
    journal.write_text(json.dumps({"project_root": different_identity}), encoding="utf-8")
    docker.answer("container", "ls", stdout="relay\n")
    docker.answer("network", "ls", stdout="private\n")
    docker.answer("container", "rm")
    docker.answer("network", "rm")

    # Booley's own cleanup for the Project the misnamed file holds: the printed
    # commands must select exactly what it lists and remove.
    assert (
        flexnet_docker.cleanup_project_resources_for_identity(
            different_identity, runner=docker.runner
        )
        == ()
    )
    calls = docker.calls
    list_calls = [args for args in calls if args[1] == "ls"]
    assert [args for args in calls if args[1] == "rm"] == [
        ["container", "rm", "-f", "relay"],
        ["network", "rm", "private"],
    ]

    for refuse in (
        issuance_invalidation.pending_invalidations,
        lambda: issuance_invalidation.recover_project_locked(project_identity),
    ):
        with pytest.raises(issuance_invalidation.InvalidationError) as caught:
            refuse()
        message = str(caught.value)
        container_rm = (
            "docker container rm -f $(docker container ls -aq --filter label=booley.project-id="
        )
        network_rm = "docker network rm $(docker network ls -q --filter label=booley.project-id="
        assert "identity mismatch" in message
        assert container_rm in message
        assert network_rm in message
        for args in list_calls:
            assert "docker " + " ".join(args) + ")" in message
        assert str(journal) in message
        assert f"booley init --seed --project {quote_arg(different_identity)}" in message
        assert message.index(container_rm) < message.index(f"remove {journal}")
        assert message.index(network_rm) < message.index(f"remove {journal}")
        assert "keep the file and retry" in message
    assert journal.exists()


@pytest.mark.parametrize("identity_kind", ["relative", "parent-segment"])
def test_invalidation_journal_rejects_noncanonical_project_identity(
    tmp_path: Path, identity_kind: str
) -> None:
    identity = (
        "relative/project"
        if identity_kind == "relative"
        else str(tmp_path / "project" / ".." / "other")
    )
    with pytest.raises(issuance_invalidation.InvalidationError, match="not canonical"):
        issuance_invalidation.prepare(identity)


def test_read_only_runtime_validation_blocks_pending_invalidation(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    issuance_invalidation.prepare(str(project.resolve()))

    assert session_runtime.status(project) == "recovery-pending"
    with pytest.raises(session_runtime.SessionError, match="recovery is pending"):
        session_runtime.validate(project)


def _make_invalidation_store_unsafe(tmp_path: Path) -> tuple[Path, Path]:
    project = tmp_path / "unsafe-project"
    project.mkdir()
    issuance_invalidation.prepare(str(project.resolve()))
    issuance_invalidation.cancel(str(project.resolve()))
    booley_config = tmp_path / "config" / "booley"
    booley_config.chmod(0o755)
    return project, booley_config


@pytest.mark.skipif(os.name != "posix", reason="POSIX mode validation")
@pytest.mark.parametrize("operation", ["up", "up_without_recovery", "status", "validate"])
def test_public_session_runtime_translates_unsafe_invalidation_store(
    tmp_path: Path, operation: str
) -> None:
    project, booley_config = _make_invalidation_store_unsafe(tmp_path)

    with pytest.raises(session_runtime.SessionError) as raised:
        getattr(session_runtime, operation)(project)

    message = str(raised.value)
    assert isinstance(raised.value.__cause__, issuance_invalidation.InvalidationError)
    assert str(booley_config) in message
    assert "0755" in message
    assert f"chmod 700 {booley_config}" in message


def test_shared_recovery_reacts_only_to_invalidations(tmp_path: Path) -> None:
    identity = str((tmp_path / "project").resolve())
    leftover = _leftover_refresh_journal("old-refresh-journal")
    blocks = issuance_invalidation.shared_recovery_blocks_command

    # A leftover refresh journal is neither read nor reported.
    assert not blocks(read_only=True)
    assert not blocks(read_only=False)

    issuance_invalidation.prepare(identity)
    # The read-only form reports a pending invalidation and completes nothing.
    assert blocks(read_only=True)
    assert issuance_invalidation.pending_invalidations() == (identity,)
    # The mutating form completes it and reports that it did.
    assert blocks(read_only=False)
    assert issuance_invalidation.pending_invalidations() == ()
    assert not blocks(read_only=False)
    assert leftover.read_bytes() == b"not a journal"


def _leftover_refresh_journal(name: str) -> Path:
    """Plant the garbage file an interrupted pre-roll-forward refresh could have left."""
    directory = config_dir() / "eda" / "session-refresh"
    for parent in (*reversed(directory.parents[:3]), directory):
        parent.mkdir(mode=0o700, exist_ok=True)
    leftover = directory / name
    leftover.write_bytes(b"not a journal")
    return leftover


def test_leftover_refresh_journal_blocks_no_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = (tmp_path / "project").resolve()
    (project / ".booley").mkdir(parents=True)
    docker = install_fake_docker(
        tmp_path / "image-bin",
        monkeypatch,
        # The image's Booley Directory layout probe reports the plain directory form.
        {"run --rm --entrypoint=python3": (0, "directory")},
        images={SANDBOX_IMAGE_ID: sandbox_image(SANDBOX_IMAGE_ID)},
    )
    validator = install_trusted_validator(tmp_path, monkeypatch)
    monkeypatch.setenv("PATH", os.pathsep.join((str(validator.parent), str(docker.path.parent))))
    leftover = _leftover_refresh_journal(hashlib.sha256(str(project).encode()).hexdigest())
    report = Findings()
    # Private: Doctor's public inspect_host also probes the host installation and the network
    # clock, which only patches of Booley names could replace.
    host_diagnostics._inspect_session_stores(project, report)
    assert not [f for f in report.report().findings if f.severity is Severity.FAIL]
    _, _, issuance = issue_built(project, plain_builder(project, image=SANDBOX_IMAGE_ID))

    assert session_runtime.status(project) == "absent"
    assert session_runtime.validate(project) == issuance.spec_sha256
    assert not issuance_invalidation.shared_recovery_blocks_command(read_only=True)
    assert leftover.read_bytes() == b"not a journal"


def _waiting_runtime_command(
    project: Path, monkeypatch: pytest.MonkeyPatch, runtime_command: str, events: list[str]
) -> Callable[[], object]:
    if runtime_command == "up":
        # Private: a real Sandbox start needs an issued image, so no public input reaches
        # the point after the lifecycle lock where this test observes the start.
        monkeypatch.setattr(
            session_runtime, "_up_unlocked", lambda *_args, **_kwargs: events.append("up")
        )

        def run() -> object:
            return session_runtime.up(project)

        return run
    image = session_refresh.RefreshImage("sha256:image", None, None, False)

    class Images:
        def inspect(self, _project: Path) -> None:
            events.append("refresh")

        def converge(self, _project: Path, *, verbose: bool) -> session_refresh.RefreshImage:
            return image

        def prepare_spec(self, _project: Path, _image: session_refresh.RefreshImage) -> None:
            pass

        def spec_is_current(self, _project: Path) -> bool:
            return True

        def finalize(self, _project: Path) -> None:
            pass

    # Both need a real issued Sandbox to answer, and no public input provides one: refresh
    # sees no VS Code Sandbox and a current headless one, so it ends after taking the lock.
    monkeypatch.setattr(session_runtime, "vscode_session_container", lambda _root: None)
    monkeypatch.setattr(session_runtime, "verified_headless_container", lambda *_args: "id")

    def run() -> object:
        return session_refresh.refresh(project, Images())

    return run


def _run_runtime_command(
    operation: Callable[[], object], errors: list[RuntimeError], done: threading.Event
) -> None:
    try:
        operation()
    except RuntimeError as exc:  # pragma: no cover - asserted by the caller
        errors.append(exc)
    finally:
        done.set()


def _start_grant_mutation(project, mutation, monkeypatch, done, errors) -> threading.Thread:
    # Revoke resolves the identity from a stored grant before it commits, and this test
    # stores none: its commit step is replaced below.
    monkeypatch.setattr(authority, "revoke_project_identity", lambda _project, _kind: str(project))
    # Private: only a patched commit step can hold the grant revocation open while the
    # runtime command waits on the real lock.
    monkeypatch.setattr(
        authority, "_prepare_revoke_grant", lambda identity, _kind: mutation(identity)
    )

    def run_grant() -> None:
        try:
            eda_grants.COORDINATOR.revoke(project, "vivado")
        except RuntimeError as exc:  # pragma: no cover - asserted by the caller
            errors.append(exc)
        finally:
            done.set()

    grant = threading.Thread(target=run_grant)
    grant.start()
    return grant


@pytest.mark.parametrize("runtime_command", ["up", "refresh"])
def test_grant_mutation_excludes_concurrent_runtime_start_or_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, runtime_command: str
) -> None:
    project = (tmp_path / "project").resolve()
    project.mkdir()
    commit_entered = threading.Event()
    release_commit = threading.Event()
    grant_done = threading.Event()
    runtime_done = threading.Event()
    events: list[str] = []
    errors: list[RuntimeError] = []

    @contextmanager
    def mutation(_identity: str):
        def commit() -> str:
            commit_entered.set()
            if not release_commit.wait(2 * hang_guard_s()):
                raise RuntimeError("test grant gate timed out")
            events.append("grant-commit")
            return "grant"

        yield commit

    grant = _start_grant_mutation(project, mutation, monkeypatch, grant_done, errors)
    assert commit_entered.wait(hang_guard_s())

    runtime_waiting = observe_lifecycle_contention(monkeypatch)
    operation = _waiting_runtime_command(project, monkeypatch, runtime_command, events)
    runtime = threading.Thread(target=_run_runtime_command, args=(operation, errors, runtime_done))
    runtime.start()
    assert runtime_waiting.wait(hang_guard_s())
    assert events == []
    assert not runtime_done.is_set()

    release_commit.set()
    grant.join(hang_guard_s())
    runtime.join(hang_guard_s())
    assert grant_done.is_set()
    assert runtime_done.is_set()
    assert errors == []
    assert events == ["grant-commit", runtime_command]
    assert issuance_invalidation.pending_invalidations() == ()


@pytest.mark.parametrize("held", [1, 99])
def test_cancel_retries_a_sharing_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, held: int
) -> None:
    """A transient violation is retried to success; a lasting one raises after retrying."""
    from tests.sharing_error_support import hold_unlinks

    identity = str((tmp_path / "project").resolve())
    issuance_invalidation.prepare(identity)
    journal = issuance_invalidation.journal_store().path(identity)
    attempts = hold_unlinks(monkeypatch, {journal: held})
    if held == 1:
        issuance_invalidation.cancel(identity)
        assert attempts[journal] == 2
        assert not journal.exists()
    else:
        with pytest.raises(PermissionError):
            issuance_invalidation.cancel(identity)
        assert attempts[journal] > 1
