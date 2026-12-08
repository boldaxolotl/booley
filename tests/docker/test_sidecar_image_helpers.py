"""Tests for sidecar image Docker-daemon isolation helpers."""

from __future__ import annotations

import json
import math
import os
import sys
from pathlib import Path

import pytest
from tests import sidecar_image_helpers
from tests.fake_docker_executable import install_fake_docker
from tests.sidecar_image_helpers import DockerClient, isolated_docker_daemon
from tests.time_budget import scaled

# Stall bound the bounded Docker child must hit (whole seconds: DockerClient takes int).
_STALL_BOUND_S = math.ceil(scaled(1))
_SOCKET = "unix:///var/run/docker.sock"


def _inspected(network_mode="none", port_bindings=None, mounts=None) -> str:
    host_config = {"NetworkMode": network_mode, "PortBindings": port_bindings or {}}
    volume = {"Source": "volume", "Destination": "/var/lib/docker"}
    return json.dumps([{"HostConfig": host_config, "Mounts": mounts or [volume]}])


# A candidate that loads into a safe daemon; "" answers every other call with success.
_SAFE_DIND = {
    "": (0, ""),
    "image inspect": (0, "sha256:candidate\tlinux/amd64"),
    "info": (0, "outer-daemon"),
    "exec info": (0, "inner-daemon"),
    "inspect": (0, _inspected()),
    "image ls": (0, "sha256:candidate"),
    "exec ps": (0, "inner-container"),
}


@pytest.fixture
def install(tmp_path: Path, monkeypatch):
    """Install the shared Docker CLI fake, alone on ``PATH``, with reply overrides."""

    def with_replies(overrides=None, **options):
        replies = {**_SAFE_DIND, **(overrides or {})}
        return install_fake_docker(tmp_path / "bin", monkeypatch, replies, images={}, **options)

    return with_replies


@pytest.mark.skipif(sys.platform == "win32", reason="the fake docker is a shebang script")
def test_docker_client_stall_fails_with_elapsed_time_and_partial_output(
    monkeypatch, tmp_path: Path
) -> None:
    """A stalled Docker child fails through the shared bounded helper, not a bare timeout."""
    fake_docker = tmp_path / "docker"
    fake_docker.write_bytes(b"#!/bin/sh\necho partial-docker-output\nexec sleep 60\n")
    fake_docker.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")

    with pytest.raises(pytest.fail.Exception) as stalled:
        DockerClient().run("info", timeout=_STALL_BOUND_S)

    message = str(stalled.value)
    assert f"docker info timed out after {_STALL_BOUND_S} s" in message
    assert "elapsed" in message
    assert "partial-docker-output" in message


def test_isolated_daemon_routes_commands_and_cleans_up(install, tmp_path: Path) -> None:
    docker = install()

    with isolated_docker_daemon("candidate", tmp_path, name_prefix="booley-test") as daemon:
        assert daemon.image_id == "sha256:candidate"
        assert daemon.client.run("ps").stdout == "inner-container\n"

    calls = docker.calls
    export_index = next(i for i, call in enumerate(calls) if call[:2] == ["image", "save"])
    start_index = next(i for i, call in enumerate(calls) if call[0] == "run")
    assert export_index < start_index
    export = calls[export_index]
    assert export[export.index("--platform") + 1] == "linux/amd64"
    start = calls[start_index]
    assert "--network" in start and start[start.index("--network") + 1] == "none"
    assert "--mount" not in start
    assert "-v" not in start
    assert "-p" not in start
    assert "--tmpfs" in start and start[start.index("--tmpfs") + 1] == "/var/lib/docker:exec"
    assert "dockerd" in start
    assert start.count(f"--host={_SOCKET}") == 1
    assert not any(argument.startswith("--host=tcp") for argument in start)
    name = start[start.index("--name") + 1]
    assert ["exec", name, "docker", "--host", _SOCKET, "ps"] in calls
    assert calls[-1][:2] == ["rm", "-f"]


_BAD_INSPECT = "invalid Docker inspect response for 'booley-test-dind-"
_BIND = "must not bind-mount a host path"


def _bind(source: str, destination: str) -> str:
    return _inspected(mounts=[{"Type": "bind", "Source": source, "Destination": destination}])


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        pytest.param(
            {"exec info": (0, "outer-daemon")}, "resolved to the outer", id="outer-daemon"
        ),
        pytest.param({"exec info": (1, "not ready")}, "did not become ready", id="never-ready"),
        pytest.param({"run": (1, "start failed")}, "start failed", id="start"),
        pytest.param({"cp": (1, "copy failed")}, "copy failed", id="copy"),
        pytest.param({"exec image load": (1, "load failed")}, "load failed", id="load"),
        *(
            pytest.param({"inspect": (0, payload)}, _BAD_INSPECT, id=f"malformed-{index}")
            for index, payload in enumerate(
                [
                    "not JSON",
                    "{}",
                    '[{"HostConfig": []}]',
                    '[{"HostConfig": {"PortBindings": {}}, "Mounts": []}]',
                    '[{"HostConfig": {"NetworkMode": "none", "PortBindings": []}, "Mounts": []}]',
                    '[{"HostConfig": {"NetworkMode": "none"}, "Mounts": [42]}]',
                    '[{"HostConfig": {"NetworkMode": "none"}, "Mounts": [{}]}]',
                ]
            )
        ),
        pytest.param(
            {"inspect": (0, _inspected("bridge"))}, "must have no outer network", id="network"
        ),
        pytest.param(
            {"inspect": (0, _inspected(port_bindings={"2375/tcp": [{"HostPort": "12345"}]}))},
            "must publish no ports",
            id="ports",
        ),
        pytest.param(
            {"inspect": (0, _bind("/var/run/docker.sock", "/var/run/docker.sock"))},
            _BIND,
            id="socket-bind",
        ),
        pytest.param(
            {"inspect": (0, _bind("/srv/docker/second.sock", "/outer.sock"))},
            _BIND,
            id="renamed-socket-bind",
        ),
    ],
)
def test_unsafe_or_failed_daemon_fails_closed(
    install, tmp_path: Path, overrides, message: str
) -> None:
    docker = install(overrides)
    never_ready = message == "did not become ready"
    options = {"readiness_timeout": scaled(0.01)} if never_ready else {}

    with (
        pytest.raises(AssertionError, match=message),
        isolated_docker_daemon("candidate", tmp_path, name_prefix="booley-test", **options),
    ):
        pytest.fail("unsafe daemon was yielded")

    assert docker.calls[-1][:2] == ["rm", "-f"]


@pytest.mark.parametrize("failure", ["timeout", "cli-gone"])
def test_cleanup_failure_does_not_mask_body_failure(
    install, monkeypatch, tmp_path: Path, failure: str
) -> None:
    # "cli-gone": the Docker CLI disappears after the log read, so removal raises OSError.
    install(remove_after="logs" if failure == "cli-gone" else "")
    if failure == "timeout":
        run_child = sidecar_image_helpers.run_bounded_child

        def stalls_on_removal(argv, **kwargs):
            if argv[1:3] == ["rm", "-f"]:
                pytest.fail("docker rm -f timed out after 30 s")
            return run_child(argv, **kwargs)

        # The real timeout failure takes a hang-guard wait.
        monkeypatch.setattr(  # boundary: run_bounded_child's timeout failure
            sidecar_image_helpers, "run_bounded_child", stalls_on_removal
        )

    with (
        pytest.raises(ValueError, match="body failed") as caught,
        isolated_docker_daemon("candidate", tmp_path, name_prefix="booley-test"),
    ):
        raise ValueError("body failed")

    assert any(
        "failed to remove isolated Docker daemon" in note for note in caught.value.__notes__
    )
