"""Focused init ownership tests for the production FlexNet relay image/orphans."""

from __future__ import annotations

from pathlib import Path

import pytest

from booley.eda.provisioning.licensing.flexnet_docker import resources_for_session
from booley.harness.setup import interactive as interactive_init
from tests.fake_docker_executable import install_fake_docker


@pytest.mark.parametrize("orphan", ["relay_container", "private_network", None])
def test_unlicensed_reseed_removes_only_an_orphan_topology(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, orphan: str | None
) -> None:
    resources = resources_for_session(str(tmp_path.resolve()))
    docker = install_fake_docker(tmp_path / "docker-bin", monkeypatch, {}, images={})
    if orphan == "relay_container":
        docker.containers[resources.relay_container] = "sha256:relay"
    elif orphan == "private_network":
        docker.networks[resources.private_network] = {}

    # private: its only caller, `interactive.apply`, runs after Sandbox Issuance,
    # which needs a Docker-backed Sandbox Image.
    assert interactive_init._remove_unlicensed_relay(tmp_path) is (orphan is not None)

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
