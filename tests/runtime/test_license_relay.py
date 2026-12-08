"""Tests for the License Relay of one Sandbox."""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from tests.fake_docker_executable import install_fake_docker


@pytest.mark.parametrize(
    "orphan", ["relay_container", "private_network", None, "unanswered", "timed_out"]
)
def test_remove_deletes_only_an_existing_topology(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, orphan: str | None
) -> None:
    from booley.runtime.session import license_relay

    resources = license_relay.resources(tmp_path)
    docker = install_fake_docker(tmp_path / "docker-bin", monkeypatch, {}, images={})
    if orphan == "relay_container":
        docker.containers[resources.relay_container] = "sha256:relay"
    elif orphan == "private_network":
        docker.networks[resources.private_network] = {}
    elif orphan == "unanswered":
        # A probe Docker cannot answer does not prove absence, so cleanup still runs.
        docker.answer(
            "container inspect", resources.relay_container, code=1, stderr="Cannot connect"
        )
    elif orphan == "timed_out":
        docker.route_run_docker(monkeypatch)
        docker.raise_on(
            "container inspect",
            resources.relay_container,
            error=subprocess.TimeoutExpired("docker", 15),
        )

    assert license_relay.remove(resources) is (orphan is not None)

    removals = [argv for argv in docker.calls if "rm" in argv[:2]]
    # The relay goes first, then its two networks, in reverse creation order.
    assert removals == (
        []
        if orphan is None
        else [
            ["container", "rm", "-f", resources.relay_container],
            ["network", "rm", resources.outbound_network],
            ["network", "rm", resources.private_network],
        ]
    )


@pytest.mark.parametrize(
    ("code", "stdout", "message"),
    [
        (1, "", "cannot inspect Sandbox"),
        (0, "nonsense", "invalid inspection"),
        (0, '{"Config": null}', "incomplete inspection"),
        (0, '{"Config": {"Labels": {"a": 1}}}', "invalid labels"),
    ],
)
def test_matches_issuance_refuses_an_unreadable_relay_container(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: int, stdout: str, message: str
) -> None:
    from booley.runtime.session import license_relay
    from booley.runtime.session.session_runtime import SessionError

    resources = license_relay.resources(tmp_path)
    docker = install_fake_docker(tmp_path / "docker-bin", monkeypatch, {}, images={})
    docker.answer("container inspect", code=code, stdout=stdout, stderr="boom" if code else "")

    with pytest.raises(SessionError, match=message):
        license_relay.matches_issuance(resources, SimpleNamespace())
