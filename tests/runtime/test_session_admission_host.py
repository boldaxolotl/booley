"""Cases from ``test_session_admission.py`` that exercise real OS behavior on a Windows host."""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

import pytest
from tests.fake_docker_executable import FakeDocker
from tests.runtime.test_session_admission import (
    _cap,
    docker,  # noqa: F401  autouse fixture
)
from tests.session_issuance_support import write_leftover_start_claim
from tests.time_budget import scaled

from booley.runtime import platform_paths
from booley.runtime.session import session_admission, session_runtime


@pytest.mark.parametrize("entry", ["admit", "status", "down"])
def test_leftover_start_claim_is_ignored(tmp_path: Path, docker: FakeDocker, entry: str) -> None:  # noqa: F811 -- shared fixture keeps its required name
    """A claim file an earlier version left neither holds a slot nor shows in any command."""
    project = tmp_path / "project"
    project.mkdir()
    _cap(1)
    write_leftover_start_claim(project)
    write_leftover_start_claim(tmp_path / "elsewhere")
    docker.answer("inspect", code=1, stderr="No such object")

    if entry == "admit":
        session_admission.admit_start(project, target_name="headless")
    elif entry == "status":
        assert session_runtime.status(project) == "absent", "status must ignore the claim"
    else:
        result = session_runtime.down(project)
        assert result == session_runtime.DownResult(), "down must ignore the claim"


def test_project_root_identity_preserves_posix_case_and_symlinks(tmp_path, docker):  # noqa: F811 -- shared fixture keeps its required name
    upper, lower = tmp_path / "Project", tmp_path / "project"
    upper.mkdir()
    lower.mkdir(exist_ok=True)
    if upper.samefile(lower):
        pytest.skip("case-insensitive filesystem")
    assert not platform_paths.same_host_path(str(upper), str(lower))
    alias = tmp_path / "alias"
    alias.symlink_to(upper, target_is_directory=True)
    docker.answer("ps", "-a", stdout=f"bad\trelative/path\neditor\t{upper}\n")
    assert session_admission.devcontainers_containers(alias) == ("editor",)
    docker.answer("ps", "-a", stdout=f"editor\t{lower}\n")
    assert session_admission.devcontainers_containers(alias) == ()
    assert platform_paths.same_host_path(str(alias), str(upper))


def _hung_docker(timeouts: list[float | None], hung: list[str]):
    """The session runtime's own runner with ``docker ps`` replaced by a hanging child.

    A stand-in of the injected Session runner port: the logic above it is that each
    inventory listing hands its runner a finite timeout, which a ``docker`` on ``PATH``
    cannot observe.

    Records each call's ``timeout`` and runs the hung child with a 1 s timeout when
    the listing gave one.
    """

    def run(args: list[str], timeout: int):
        assert args[:1] == ["ps"], args
        timeouts.append(timeout)
        # The runner the Session runtime injects (`docker_runner` wraps it).
        # Production's 30 s bound cannot elapse within a test, so no public entry point
        # shows a hung listing ending.
        return session_runtime.run_argv(hung, timeout=scaled(1) if timeout else None)

    return run


def test_every_listing_is_bounded_through_the_session_runner(tmp_path: Path) -> None:
    """Each inventory listing hands its runner a finite timeout, so a hung ``docker ps`` ends."""
    project = tmp_path / "project"
    project.mkdir()
    listings = {
        "running_sandboxes": lambda run: session_admission.running_sandboxes(run=run),
        "devcontainers_containers": lambda run: session_admission.devcontainers_containers(
            project, run=run
        ),
        "running_project_sandboxes": lambda run: session_admission.running_project_sandboxes(
            project, run=run
        ),
    }
    hung = [sys.executable, "-c", "import time; time.sleep(10)"]
    for name, listing in listings.items():
        timeouts: list[float | None] = []
        hung_docker = _hung_docker(timeouts, hung)

        start = time.monotonic()
        with pytest.raises((session_admission.AdmissionError, subprocess.TimeoutExpired)):
            listing(hung_docker)
        elapsed = time.monotonic() - start
        assert elapsed < scaled(25), f"{name} hung {elapsed:.1f}s"
        assert timeouts, name
        assert all(t is not None and t > 0 for t in timeouts), (name, timeouts)
