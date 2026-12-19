"""Cases from ``test_issuance_invalidation.py`` that exercise real OS behavior on a Windows host."""

from __future__ import annotations

import threading
from collections.abc import Callable
from contextlib import contextmanager, suppress
from pathlib import Path
from unittest.mock import Mock

import pytest
from tests.lifecycle_lock_support import observe_lifecycle_contention
from tests.runtime.test_issuance_invalidation import docker  # noqa: F401  autouse fixture
from tests.time_budget import hang_guard_s

from booley.eda.provisioning import authority
from booley.harness import eda_grants
from booley.runtime.session import issuance_invalidation, session_refresh, session_runtime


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

    class _RefreshReachedError(Exception):
        pass

    def reached(_project: Path) -> None:
        events.append("refresh")
        raise _RefreshReachedError  # the lock is held here; nothing later is under test

    images = Mock(spec=session_refresh.RuntimeImageOperations)
    images.inspect.side_effect = reached

    # Needs a real issued Sandbox to answer, and no public input provides one: refresh
    # sees no Dev Containers container and ends at the first image step, after taking the lock.
    monkeypatch.setattr(session_runtime, "refuse_devcontainers_containers", lambda _root: None)

    def run() -> object:
        with suppress(_RefreshReachedError):
            session_refresh.refresh(project, images)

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
