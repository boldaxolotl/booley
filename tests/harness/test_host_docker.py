"""Tests for the Sandbox Docker probes (ADR 0018).

The Docker CLI is the shared fake program, so these run without Docker installed.
The last two tests run real processes through `run_docker`, the CLI boundary itself.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Iterator, Mapping
from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import Any

import pytest

from booley.runtime import host_docker as idk
from booley.runtime.images import image_identity, image_inspection, project_image
from tests.fake_docker_executable import FakeDocker, install_fake_docker
from tests.pipe_holding_tree import (
    heartbeat_tree,
    parent_argv,
    start_deadline_after_tree_start,
    wait_until_heartbeat_stops,
)
from tests.time_budget import hang_guard_s, scaled

_DEADLINE_S = scaled(2)
_ID_A = "sha256:" + "a" * 64
# A reply is `(exit code, stdout, stderr)`, or the name of a failure no reply can express.
_DAEMON_DOWN = (125, "", "Cannot connect to the Docker daemon")


@pytest.fixture
def docker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeDocker:
    return install_fake_docker(tmp_path / "docker-bin", monkeypatch, {}, images={})


@contextmanager
def _broken(
    docker: FakeDocker, monkeypatch: pytest.MonkeyPatch, rules: Mapping[str, Any]
) -> Iterator[None]:
    """Fail each call holding a rule's words as its reply says, for the body."""
    for words, reply in rules.items():
        if isinstance(reply, tuple):
            docker.answer(words, code=reply[0], stdout=reply[1], stderr=reply[2])
        elif reply == "not-executable":
            if os.name == "nt":
                pytest.skip("file modes are POSIX")
            docker.path.chmod(0o644)
        elif reply == "timeout":
            docker.route_run_docker(monkeypatch)
            docker.raise_on(words, error=subprocess.TimeoutExpired("docker", 30))
    with docker.absent() if "absent" in rules.values() else nullcontext():
        yield


def _record(image_id: str, **labels: str) -> dict[str, Any]:
    return {"Id": image_id, "Layers": ["sha256:l"], "Labels": labels}


def test_image_lookups_read_the_stored_image(docker: FakeDocker) -> None:
    large = "x" * 1_048_577
    docker.images["keeper"] = _record(_ID_A, large=large)

    assert idk.image_id("keeper") == _ID_A
    metadata = image_inspection.inspect_image_metadata("keeper")

    assert metadata is not None
    assert (metadata.layers, metadata.labels) == (("sha256:l",), {"large": large})
    assert docker.calls == [
        ["image", "inspect", "keeper", "--format", "{{json .Id}}"],
        ["image", "inspect", "keeper", "--format", "{{json .}}"],
    ]
    assert idk.image_id("gone") is None
    docker.answer("image", "inspect", code=1, stderr="Error: no such object: gone")
    assert image_inspection.inspect_image_metadata("keeper") is None


_LOOKUP_FAILURES = {
    "missing-cli": ("absent", "docker", "image_id"),
    "timeout": ("timeout", "timed out", "image_id"),
    "not-executable": ("not-executable", "Permission denied", "image_id"),
    "daemon-down": (_DAEMON_DOWN, "Cannot connect", "image_id"),
    "exit-without-text": ((1, "", ""), "exited 1", "image_id"),
    "no-id": ((0, "", ""), "no image ID", "image_id"),
    # Only Docker's own no-such-image answer is absence.
    "no-such-container": (
        (1, "", "Error: No such container: keeper:tag"),
        "No such container",
        "inspect_image_metadata",
    ),
    "not-json": ((0, "not json", ""), "invalid metadata", "inspect_image_metadata"),
    "no-rootfs": (
        (0, json.dumps({"Id": "sha256:x", "RootFS": None}), ""),
        "invalid metadata: RootFS",
        "inspect_image_metadata",
    ),
}


@pytest.mark.parametrize("failure", _LOOKUP_FAILURES)
def test_image_lookups_refuse_to_answer_when_docker_cannot(
    failure: str, docker: FakeDocker, monkeypatch: pytest.MonkeyPatch
) -> None:
    reply, cause, lookup = _LOOKUP_FAILURES[failure]

    broken = _broken(docker, monkeypatch, {"": reply})
    owner = image_inspection if lookup == "inspect_image_metadata" else idk
    with broken, pytest.raises(idk.ImageInspectError, match=cause) as caught:
        getattr(owner, lookup)("keeper:tag")

    assert "'keeper:tag'" in str(caught.value)


_KEEPER = "booley-issued-" + "a" * 64 + ":session"
_KEEPER_FAILURES = {
    # A daemon-failure remove must surface, while an already-missing keeper is fine (acfa2af08).
    "remove-missing": ("image rm", (1, "", "No such image: keeper"), None),
    "remove-daemon-down": ("image rm", _DAEMON_DOWN, "Cannot connect"),
    "remove-missing-cli": ("image rm", "absent", "cannot remove"),
    "tag-no-space": ("image tag", (1, "", "no space"), "no space"),
    "tag-missing-cli": ("image tag", "absent", "cannot retain"),
}


@pytest.mark.parametrize("change", _KEEPER_FAILURES)
def test_keeper_tag_changes_surface_docker_failures(
    change: str, docker: FakeDocker, monkeypatch: pytest.MonkeyPatch
) -> None:
    words, reply, cause = _KEEPER_FAILURES[change]
    action = idk.remove_image_tag if "rm" in words else lambda t: idk.tag_image("sha256:a", t)

    with _broken(docker, monkeypatch, {words: reply}):
        if cause is None:
            action(_KEEPER)
            return
        with pytest.raises(RuntimeError, match=cause):
            action(_KEEPER)


def test_lists_only_well_formed_keeper_tags(docker: FakeDocker) -> None:
    docker.images = dict.fromkeys([_KEEPER, "ubuntu", "booley-issued-bad:session"], _ID_A)

    assert idk.issued_image_tags() == (_KEEPER,)


_LISTING = {"container ls": (0, "c" * 64, "")}


def _inspected(image_id_json: str) -> dict[str, Any]:
    return _LISTING | {"container inspect": (0, image_id_json, "")}


_UNAVAILABLE = {"": (1, "", "daemon unavailable")}
_TAGS, _IMAGES = "issued_image_tags", "container_image_ids_strict"
_INVENTORY_FAILURES = {
    "empty-image-id": (_inspected('""'), "invalid immutable", _IMAGES),
    "short-image-id": (_inspected('"short"'), "invalid immutable", _IMAGES),
    "uppercase-image-id": (_inspected('"sha256:' + "A" * 64 + '"'), "invalid immutable", _IMAGES),
    "tags-daemon-failure": (_UNAVAILABLE, "daemon unavailable", _TAGS),
    "containers-daemon-failure": (_UNAVAILABLE, "daemon unavailable", _IMAGES),
    "tags-missing-cli": ({"": "absent"}, "cannot observe", _TAGS),
    "containers-timeout": ({"": "timeout"}, "cannot observe", _IMAGES),
    "non-string-image-id": (_inspected("7"), "invalid inspection .*must be", _IMAGES),
    "inspect-timeout": (_LISTING | {"container inspect": "timeout"}, "cannot observe", _IMAGES),
    # The container listed by `container ls` is gone when it is inspected.
    "disappearing-container": (_LISTING, "No such container", _IMAGES),
}


@pytest.mark.parametrize("failure", _INVENTORY_FAILURES)
def test_keeper_inventory_fails_closed(
    failure: str, docker: FakeDocker, monkeypatch: pytest.MonkeyPatch
) -> None:
    rules, cause, operation = _INVENTORY_FAILURES[failure]

    with _broken(docker, monkeypatch, rules), pytest.raises(RuntimeError, match=cause):
        getattr(idk, operation)()


def test_ensure_unproxied_network_creates_only_a_missing_routed_network(
    docker: FakeDocker,
) -> None:
    assert idk.ensure_unproxied_network() is True
    assert idk.UNPROXIED_NETWORK in docker.networks
    assert idk.ensure_unproxied_network() is False
    assert [c[:2] for c in docker.calls if c[1:2] == ["create"]] == [["network", "create"]]


def test_ensure_unproxied_network_refuses_an_internal_network(docker: FakeDocker) -> None:
    docker.networks[idk.UNPROXIED_NETWORK] = {"Internal": True, "Labels": {}}

    with pytest.raises(RuntimeError, match=f"docker network rm {idk.UNPROXIED_NETWORK}"):
        idk.ensure_unproxied_network()

    assert not any(call[:2] == ["network", "create"] for call in docker.calls)


def test_ensure_unproxied_network_names_a_reason_docker_printed_on_stdout(
    docker: FakeDocker,
) -> None:
    docker.answer("network", "create", code=1, stdout="address pools exhausted")

    with pytest.raises(RuntimeError, match=r"booley-.*: address pools exhausted"):
        idk.ensure_unproxied_network()


@pytest.mark.parametrize(
    "reply",
    [
        {
            "stdout": "booley-claude-state-a\nbooley-codex-state-b\nbooley-t3-state-c\n"
            "booley-pip-local\nunrelated\n"
        },
        {"code": 1, "stderr": "boom"},
    ],
)
def test_state_volumes_lists_state_volumes_only(reply: Any, docker: FakeDocker) -> None:
    docker.answer("volume", "ls", **reply)

    listed = ["booley-claude-state-a", "booley-codex-state-b", "booley-t3-state-c"]
    assert idk.state_volumes() == ([] if "code" in reply else listed)


def test_issued_image_comparison_follows_provenance(
    docker: FakeDocker, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # No bare `docker` can be found: only the named executable answers the comparisons.
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    managed = project_image.project_image_name(tmp_path)
    same, rebuilt = _record(_ID_A, role="same"), _record("sha256:" + "b" * 64, role="same")
    docker.images.update({_ID_A: same, "external": same, managed: same, "rebuilt": rebuilt})

    def compare(configured: str) -> image_identity.Status:
        return image_inspection.compare_issued_image(
            _ID_A, configured, project_root=tmp_path, executable=str(docker.path)
        ).status

    assert compare("external") is image_identity.Status.MATCH
    # Inherited labels do not make a rebuilt image the issued one (7b576678a).
    assert compare("rebuilt") is image_identity.Status.MISMATCH
    assert compare("missing") is image_identity.Status.UNKNOWN
    assert compare(managed) is image_identity.Status.UNKNOWN
    assert ["image", "inspect", managed, "--format", "{{json .}}"] in docker.calls
    docker.forget_calls()
    monkeypatch.setenv("PATH", str(docker.path.parent))  # record any bare `docker` call
    old = image_inspection.compare_issued_image("old-tag", "external", project_root=tmp_path)
    assert old.status is image_identity.Status.MISMATCH
    assert docker.calls == []


def test_issued_comparisons_report_inspect_failure_cause(docker: FakeDocker) -> None:
    docker.answer(code=125, stderr=_DAEMON_DOWN[2])
    comparisons = {
        "build": lambda: image_inspection.compare_issued_build("issued"),
        "reference": lambda: image_inspection.compare_issued_reference("issued", "configured"),
        "selection": lambda: image_inspection.compare_issued_selection("issued", "configured"),
    }

    for name, compare in comparisons.items():
        result = compare()

        assert result.status is image_identity.Status.UNKNOWN, name
        assert "Cannot connect to the Docker daemon" in result.detail, name
        assert "'issued'" in result.detail, name


# `run_docker` is the Docker CLI boundary itself. Its higher-level callers fix the argv to Docker
# verbs and swallow or wrap the timeout, so only a direct call runs a stand-in process tree.


@pytest.mark.parametrize(
    "mode",
    [
        "live",
        "exit",
        pytest.param(
            "escape",
            marks=pytest.mark.skipif(os.name == "nt", reason="start_new_session is POSIX-only"),
        ),
    ],
)
def test_run_docker_timeout_stops_or_abandons_the_tree(
    mode: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The call raises while the grandchild holding the pipe is still running (2f5537dd3, e990c2e5c).

    The grandchild writes `done` only when it ends by itself, so a runner that waits
    for the pipe to close would return only after `done` exists.
    """
    with heartbeat_tree(tmp_path) as paths:
        # `executable` is the interpreter; the "docker args" are the script.
        python, *args = parent_argv(tmp_path, sys.executable, paths, mode)
        start_deadline_after_tree_start(monkeypatch, paths)

        with pytest.raises(subprocess.TimeoutExpired):
            idk.run_docker(args, timeout=_DEADLINE_S, executable=python)

        assert not paths["done"].exists()
        if mode != "escape":
            assert wait_until_heartbeat_stops(paths["heartbeat"]), "grandchild outlived the kill"


def test_run_docker_decodes_utf8_output_whatever_the_locale() -> None:
    """Admission reads child output as UTF-8, so non-ASCII Sandbox labels survive on Windows."""
    text = "Zo\u00eb \u0141"
    script = f"import sys; sys.stdout.buffer.write({text.encode()!r})"
    result = idk.run_docker(["-c", script], timeout=hang_guard_s(), executable=sys.executable)
    assert result.stdout == text


def test_run_docker_returns_output_and_raises_for_a_missing_cli(tmp_path: Path) -> None:
    code = "import sys; print('out'); print('err', file=sys.stderr); sys.exit(3)"

    result = idk.run_docker(["-c", code], timeout=hang_guard_s(), executable=sys.executable)

    assert (result.returncode, result.stdout.strip(), result.stderr.strip()) == (3, "out", "err")
    with pytest.raises(FileNotFoundError):
        idk.run_docker(
            ["version"], timeout=hang_guard_s(), executable=str(tmp_path / "no-such-docker")
        )
