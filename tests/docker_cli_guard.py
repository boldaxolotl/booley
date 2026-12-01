"""Answers and routing at the Docker CLI boundary.

``booley.runtime.host_docker._run_docker`` is the seam the interactive Docker CLI
calls go through; other runtime modules call
``booley.runtime.platform_paths.run_captured_bounded`` directly.  The guard that fails a
test starting ``docker`` is ``tests/docker_cli_guard_plugin.py``.
"""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from types import ModuleType

import pytest

from booley.flows import runtime_reality
from booley.flows.fpga import vivado_startup
from booley.harness import bootstrap, doctor, sandbox, sandbox_stop_warning
from booley.harness import image_lifecycle as harness_image_lifecycle
from booley.harness.setup import readiness
from booley.mcp import server_inspection
from booley.runtime import (
    booley_dir_migration,
    bundled_extensions,
    docker_capacity,
    host_base_acquisition,
    host_docker,
    image_lifecycle,
    inspection,
    platform_paths,
    project_image,
    session_runtime,
)


def _record_run_docker(
    monkeypatch: pytest.MonkeyPatch, reply: Callable[..., subprocess.CompletedProcess[str]]
) -> list[list[str]]:
    """Replace ``_run_docker`` with *reply*; return the argument list of every call."""
    calls: list[list[str]] = []

    def recorded(args: list[str], *rest: object, **options: object):
        calls.append(list(args))
        return reply(args, *rest, **options)

    # Private: no public name starts the interactive Docker CLI, which _run_docker does.
    monkeypatch.setattr(host_docker, "_run_docker", recorded)  # boundary: the Docker CLI
    return calls


def docker_cli_absent(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """Make ``_run_docker`` fail as if ``docker`` were not installed; return each call's arguments."""

    def absent(*_args: object, **_kwargs: object):
        raise FileNotFoundError(2, "No such file or directory", "docker")

    return _record_run_docker(monkeypatch, absent)


def docker_cli_answers(monkeypatch: pytest.MonkeyPatch, stdout: str) -> list[list[str]]:
    """Make every ``_run_docker`` call succeed with *stdout*; return each call's arguments."""

    def answer(args: list[str], *_args: object, **_kwargs: object):
        return subprocess.CompletedProcess(["docker", *args], 0, stdout=stdout, stderr="")

    return _record_run_docker(monkeypatch, answer)


def route_docker_helper_through_subprocess_run(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run the shared Docker helper through ``subprocess.run`` (looked up at call time).

    For modules that fake the Docker CLI by patching ``subprocess.run``: the helper itself
    starts it with ``Popen``, which those fakes cannot see.  It also routes the bounded
    capture of the session runtime, ``host_docker``
    (:func:`route_session_helpers_through_subprocess_run`) and ``HOST_DOCKER_MODULES``.
    """

    def routed(args: list[str], *, timeout: float = 30, executable: str = "docker"):
        # Unbounded child: stands in for production _run_docker; tests' subprocess.run fakes must intercept this call
        return subprocess.run(
            [executable, *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )

    _record_run_docker(monkeypatch, routed)
    route_session_helpers_through_subprocess_run(monkeypatch)
    route_bounded_capture_through_subprocess_run(monkeypatch, *HOST_DOCKER_MODULES)


#: Host-side modules, besides the session runtime and ``host_docker``, whose timed Docker CLI
#: commands go through ``platform_paths.run_captured_bounded``.
HOST_DOCKER_MODULES = (
    bootstrap,
    doctor,
    harness_image_lifecycle,
    readiness,
    runtime_reality,
    sandbox,
    sandbox_stop_warning,
    server_inspection,
    vivado_startup,
    booley_dir_migration,
    docker_capacity,
    host_base_acquisition,
    image_lifecycle,
    inspection,
    project_image,
    bundled_extensions,
)


def _routed_bounded_capture(
    argv: list[str],
    *,
    timeout: float,
    cwd=None,
    env=None,
    errors: str = "replace",
    input: bytes | None = None,  # noqa: A002 - mirrors run_captured_bounded
    stdin=None,
    stdout=None,
    text: bool = True,
):
    """Stand in for ``platform_paths.run_captured_bounded`` using ``subprocess.run``.

    Production starts the child with ``Popen`` to kill its process tree on timeout, which
    ``subprocess.run`` fakes cannot see; this looks ``subprocess.run`` up at call time.
    """
    codec = {"encoding": "utf-8", "errors": errors} if text else {}
    # Unbounded child on purpose: the tests' subprocess.run fakes must intercept this call.
    return subprocess.run(
        argv,
        input=input,
        stdin=stdin,
        stdout=subprocess.PIPE if stdout is None else stdout,
        stderr=subprocess.PIPE,
        text=text,
        timeout=timeout,
        cwd=cwd,
        env=env,
        check=False,
        **codec,
    )


def route_bounded_capture_through_subprocess_run(
    monkeypatch: pytest.MonkeyPatch, *modules: ModuleType
) -> None:
    """Run each given module's timed captures through ``subprocess.run``.

    Name only the modules whose commands the test fakes: a module with real-process
    tests must keep the real helper.
    """
    for module in modules:
        monkeypatch.setattr(module, "run_captured_bounded", _routed_bounded_capture)


def route_session_helpers_through_subprocess_run(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run the session runtime's and ``host_docker``'s timed captures through ``subprocess.run``."""
    route_bounded_capture_through_subprocess_run(monkeypatch, session_runtime, host_docker)


def route_bounded_captures_through_subprocess_run(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run host-side Git captures (``platform_paths.run_captured_bounded``) through ``subprocess.run``.

    Those callers look the helper up on ``platform_paths`` at call time, so one patch
    reaches all of them and a ``subprocess.run`` fake for Git still sees the command.
    """
    route_bounded_capture_through_subprocess_run(monkeypatch, platform_paths)
