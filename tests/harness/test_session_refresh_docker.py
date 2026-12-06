"""Opt-in namespaced primitive proof; spec acceptance uses real-builder port tests.

A full refresh would acquire the production image graph and host authority. This
proof instead exercises the real roll-forward primitives (ownership-proven removal
of the old Sandbox, start verification, rerun convergence after a failed start)
and owned-ID GC under the production host lock, without acquiring that production
graph.
"""

import os
import subprocess
from pathlib import Path
from uuid import uuid4

import pytest

from booley.core.private_store import PrivateStore
from booley.runtime import session_refresh, session_runtime
from booley.runtime.images import image_lifecycle
from booley.runtime.lifecycle_lock import host_lifecycle_lock
from tests.docker_cli_guard import route_session_helpers_through_subprocess_run
from tests.time_budget import hang_guard_s

pytestmark = [
    pytest.mark.docker_cli,
    pytest.mark.skipif(
        os.environ.get("BOOLEY_RUN_REFRESH_DOCKER_PROOF") != "1",
        reason="opt-in real Docker proof: set BOOLEY_RUN_REFRESH_DOCKER_PROOF=1 and run serially (-n 0)",
    ),
]


def _docker(*args: str) -> str:
    # Kept on subprocess.run: the `_instrument` guard patches it to refuse foreign Docker mutations.
    result = subprocess.run(
        ["docker", *args], capture_output=True, text=True, timeout=hang_guard_s(), check=False
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def _inventory() -> tuple[set[str], set[str], set[str]]:
    return (
        set(_docker("image", "ls", "--all", "--quiet", "--no-trunc").splitlines()),
        set(
            _docker(
                "image", "ls", "--no-trunc", "--format", "{{.Repository}}:{{.Tag}} {{.ID}}"
            ).splitlines()
        ),
        set(_docker("container", "ls", "--all", "--quiet", "--no-trunc").splitlines()),
    )


def _start(name: str, image: str, token: str) -> str:
    return _docker(
        "run",
        "-d",
        "--name",
        name,
        "--network",
        "none",
        "--label",
        "booley.role=interactive",
        "--label",
        "booley.project-id=" + token,
        "--entrypoint",
        "sleep",
        image,
        "infinity",
    )


def _cleanup(tags, containers, owned) -> None:
    current = _inventory()
    for identity in reversed(containers):
        if identity in current[2]:
            _docker("rm", "-f", identity)
    for tag in reversed(tags):
        if any(row.startswith(tag + " ") for row in _inventory()[1]):
            _docker("image", "rm", "--no-prune", tag)
    for identity in reversed(owned):
        if identity in _inventory()[0]:
            _docker("image", "rm", "--no-prune", identity)


def _instrument(monkeypatch, name, tags, containers, owned):
    original = subprocess.run
    mutations = []
    # Caps the production Docker budgets this proof runs; 180 s at factor 1.
    cap = 6 * hang_guard_s()

    def run(argv, *args, **kwargs):
        if argv[0] == "docker":
            allowed = {name, name + "-pre-refresh", name + "-builder", *tags, *containers, *owned}
            command = argv[1]
            targets = []
            if command == "run":
                targets = [argv[argv.index("--name") + 1]]
            elif command in {"stop", "start", "rename", "rm"}:
                targets = [item for item in argv[2:] if not item.startswith("-")]
            elif command == "tag":
                targets = [argv[-1]]
            elif command == "commit":
                targets = [argv[2], argv[-1]]
            elif command == "exec":
                targets = [argv[2]]
            elif command == "image" and argv[2] == "rm":
                assert "--no-prune" in argv and "-f" not in argv
                targets = [item for item in argv[3:] if not item.startswith("-")]
            assert set(targets) <= allowed, f"foreign Docker mutation refused: {argv}"
            if targets:
                mutations.append(tuple(argv))
            kwargs["timeout"] = min(kwargs.get("timeout") or cap, cap)
        return original(argv, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)
    # Timed session listings start with Popen; route them back through the guard above.
    route_session_helpers_through_subprocess_run(monkeypatch)
    return mutations


def _gc_keeps_conflict_then_retries(name, token, containers, project, base, tag) -> None:
    """A stopped container keeps its untagged owned image on conflict; a later pass removes it."""
    image = _docker("image", "inspect", tag, "--format", "{{.Id}}")
    stopped = _start(name + "-pre-refresh", tag, token)
    containers.append(stopped)
    _docker("stop", "--time=0", stopped)
    _docker("tag", base, tag)  # as a refresh moves a managed tag off the superseded image
    (kept,) = image_lifecycle.cleanup_owned_images(project)
    assert kept.startswith(image + ": retained (") and "conflict" in kept
    _docker("rm", stopped)
    assert image_lifecycle.cleanup_owned_images(project) == ()
    assert image not in _inventory()[0]


def _roll_forward_replacement(workspace, token, name, tags, containers, old_image, new_image):
    """Replace an old container on tag A with one on tag B, refusing a foreign owner."""
    foreign = _start(name, tags[0], "foreign-" + token)
    containers.append(foreign)
    # Private seam: a full refresh would acquire the production image graph and host authority.
    with pytest.raises(session_runtime.SessionError, match="not this Project's headless Sandbox"):
        session_refresh._remove_refresh_predecessor(workspace)
    assert foreign in _inventory()[2], "a container with a foreign token must survive"
    _docker("rm", "-f", foreign)

    old = _start(name, tags[0], token)
    containers.append(old)
    with pytest.raises(session_runtime.SessionError, match="expected " + new_image):
        session_runtime.verify_refreshed_session(workspace, new_image)
    session_runtime.verify_refreshed_session(workspace, old_image)

    assert session_refresh._remove_refresh_predecessor(workspace) == old
    assert old not in _inventory()[2]
    assert session_refresh._remove_refresh_predecessor(workspace) is None

    new = _start(name, tags[1], token)
    containers.append(new)
    session_runtime.verify_refreshed_session(workspace, new_image)
    assert old not in _inventory()[2] and new in _inventory()[2]
    return new


def _failed_start_convergence(workspace, token, name, tags, containers, new_image):
    """A candidate left by a start that crashed before verification is replaced on rerun."""
    candidate = _start(name, tags[1], token)
    containers.append(candidate)
    # Kept on subprocess.run: the `_instrument` guard patches it to refuse foreign Docker mutations.
    failed = subprocess.run(
        ["docker", "exec", name, "sh", "-c", "exit 7"], timeout=hang_guard_s(), check=False
    )
    assert failed.returncode == 7  # the start hook failed; nothing cleaned the candidate up

    assert session_refresh._remove_refresh_predecessor(workspace) == candidate
    assert candidate not in _inventory()[2]
    fresh = _start(name, tags[1], token)
    containers.append(fresh)
    session_runtime.verify_refreshed_session(workspace, new_image)
    return fresh


def _commit_candidate_image(name, token, tags, containers) -> str:
    """Tag B's image: tag A's filesystem plus one fixture file."""
    builder = _start(name + "-builder", tags[0], token)
    containers.append(builder)
    _docker("exec", name + "-builder", "sh", "-c", "echo fixture > /tmp/" + token)
    image = _docker("commit", name + "-builder", tags[1])
    _docker("rm", "-f", builder)
    return image


@pytest.mark.timeout(600)
def test_real_roll_forward_replacement_and_failed_start_convergence(tmp_path: Path, monkeypatch):
    assert not os.environ.get("PYTEST_XDIST_WORKER"), "run Docker proof with -n 0"
    token = uuid4().hex
    reference = "booley-proof-" + token
    name = reference + "-runtime"
    tags = [reference + ":root", reference + ":candidate"]
    containers: list[str] = []
    owned: list[str] = []
    # Every Docker mutation, `stop` and `rm` by immutable container ID included, must
    # target a name, tag, or ID this proof created.
    mutations = _instrument(monkeypatch, name, tags, containers, owned)
    workspace = tmp_path.resolve()
    monkeypatch.setattr(session_runtime, "session_container_name", lambda _workspace: name)
    monkeypatch.setattr(session_runtime, "project_label_id", lambda _root: token)
    monkeypatch.setattr(session_refresh, "project_label_id", lambda _root: token)
    # Private seam: no setting relocates the owned-image store without the host lock,
    # which must stay real. Isolate only private authority/provenance.
    anchor = tmp_path / "private"
    store = PrivateStore(
        anchor / "session-refresh-images",
        anchor,
        "proof images",
        image_lifecycle.ImageLifecycleError,
    )
    monkeypatch.setattr(image_lifecycle, "_owned_store", lambda: store)
    with host_lifecycle_lock("issue-3644 isolated Docker primitive proof"):
        before = _inventory()
        base = _docker("image", "inspect", "booley-sandbox", "--format", "{{.Id}}")
        try:
            _docker("tag", base, tags[0])
            new_image = _commit_candidate_image(name, token, tags, containers)
            assert new_image not in before[0]
            owned.append(new_image)
            image_lifecycle.OwnedImages(tmp_path).record({tags[1]: new_image}, (new_image,))

            new = _roll_forward_replacement(
                workspace, token, name, tags, containers, base, new_image
            )
            _docker("rm", "-f", new)
            fresh = _failed_start_convergence(workspace, token, name, tags, containers, new_image)
            _docker("rm", "-f", fresh)
            _gc_keeps_conflict_then_retries(name, token, containers, tmp_path, base, tags[1])
            _docker("image", "rm", "--no-prune", tags[1])
            assert image_lifecycle.cleanup_owned_images(tmp_path) == ()
            assert new_image not in _inventory()[0]
        finally:
            _cleanup(tags, containers, owned)
        assert mutations
        after = _inventory()
        assert before[0] <= after[0], "preexisting image inventory changed during proof"
        assert before[1] <= after[1], "preexisting image references changed during proof"
        assert before[2] <= after[2], "preexisting container inventory changed during proof"
