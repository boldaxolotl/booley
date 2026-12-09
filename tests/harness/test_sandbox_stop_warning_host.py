"""Cases from ``test_sandbox_stop_warning.py`` that exercise real OS behavior on a Windows host."""

from __future__ import annotations

import pytest

from booley.harness import sandbox_stop_warning
from booley.runtime.session import session_admission
from tests.harness.test_sandbox_stop_warning import (
    _SessionDown,
    session_down,  # noqa: F401  (fixture)
)
from tests.time_budget import scaled


def test_session_down_completes_after_the_probe_times_out(
    session_down: _SessionDown,  # noqa: F811 -- shared fixture keeps its required name
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Private: the probe's 15 s bound is a module constant no caller sets; the test needs
    # it to expire while the shared fake holds the probe's `docker exec`.
    monkeypatch.setattr(sandbox_stop_warning, "_PROBE_TIMEOUT_S", scaled(0.5))
    session_down.answer()  # no probe process runs inside that bound
    session_down.docker.pause_after("exec")

    err = session_down()

    assert err.startswith("warning: skipped the running Standalone Job check: ")
    assert "timed out" in err


def test_probe_without_a_docker_cli_is_skipped(session_down: _SessionDown) -> None:  # noqa: F811 -- shared fixture keeps its required name
    (sandbox,) = session_admission.running_project_sandboxes(session_down.root)

    with session_down.docker.absent():
        (line,) = sandbox_stop_warning.standalone_job_warnings(sandbox)

    assert line.startswith("warning: skipped the running Standalone Job check: ")
    assert "No such file or directory" in line
