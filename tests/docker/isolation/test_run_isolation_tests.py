"""Unit contracts for the host-side sandbox isolation runner."""

from __future__ import annotations

from tests.docker.isolation import run_isolation_tests
from tests.fake_docker_executable import install_fake_docker


def test_each_probe_has_a_unique_cleanup_addressable_name(tmp_path, monkeypatch) -> None:
    docker = install_fake_docker(tmp_path, monkeypatch, {})
    monkeypatch.setenv("BOOLEY_DOCKER_NAME_PREFIX", "booley-ci-123-1-isolation")

    run_isolation_tests.run("false")
    run_isolation_tests.run("false")

    names = [call[call.index("--name") + 1] for call in docker.calls]
    assert len(set(names)) == 2
    assert all(name.startswith("booley-ci-123-1-isolation-") for name in names)
