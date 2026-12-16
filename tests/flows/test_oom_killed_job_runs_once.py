"""A Job the OOM killer takes at the Sandbox's limit runs once and fails with its diagnostic.

It drives a real Flow through ``execute`` with a memory-admitted Job, so it holds across
the Job's admission and execution internals (#7278, ADR 0087).
"""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

from booley.flows.base import TargetSelectionInvocation
from booley.flows.job_estimates import JobRequest
from booley.flows.reservation_phases import report_phase_end
from booley.flows.synth.flow import AsicSynthesizeFlow
from booley.runtime import job_slots
from booley.runtime.endpoint_execution import EXIT_FAILURE, EXIT_SUCCESS, EndpointOutcome
from booley.runtime.execution_records import RUNTIME_EXECUTION_ENV
from booley.runtime.resource_history import DOCTOR_RUN_ENV, SCHEMA
from booley.runtime.runtime_context import RuntimeLocation
from tests.flows.invocation_doubles import prepare_as
from tests.memory_budget_support import pin_budget
from tests.oom_events_support import rising_oom_events
from tests.sandbox_venue_fake import place

_KILL_ITSELF = "import os, signal; os.kill(os.getpid(), signal.SIGKILL)"


@pytest.fixture
def booley_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pin_memory_budget: Callable[[int], None]
) -> Path:
    """A session runtime with a real slots root, a pinned 1,000 MiB Memory Budget, and a
    Resource History saying the Target's synth peak is 400 MiB (it reserves 500 MiB).
    """
    place(monkeypatch, RuntimeLocation.ISSUED_SANDBOX)
    monkeypatch.chdir(tmp_path)
    for name in (
        "BOOLEY_TICKET_FILE",
        "BOOLEY_LOGS_DIR",
        "BOOLEY_RUNTIME_DIR",
        RUNTIME_EXECUTION_ENV,
        job_slots.INHERITED_SLOT_ENV,
    ):
        monkeypatch.delenv(name, raising=False)
    directory = tmp_path / ".booley"
    directory.mkdir()
    pin_memory_budget(1000)
    monkeypatch.delenv("BOOLEY_SLOTS_DIR", raising=False)
    monkeypatch.setenv("BOOLEY_DIR", str(directory))
    record = {
        "key": {"target": "demo", "phase": "synth", "flags": [], "test_run": ""},
        "peak_memory_mb": 400,
        "wall_s": 1.0,
    }
    history = directory / "common" / "runtime" / "resources" / "history.json"
    history.parent.mkdir(parents=True)
    history.write_text(json.dumps({"$schema": SCHEMA, "records": [record]}), encoding="utf-8")
    monkeypatch.setattr(
        TargetSelectionInvocation,
        "job_requests",
        lambda _self: (JobRequest(flow="synth", target="demo"),),
    )
    return directory


@pytest.mark.skipif(sys.platform == "win32", reason="the command kills itself with SIGKILL")
@pytest.mark.parametrize("verdict", [EXIT_FAILURE, EXIT_SUCCESS], ids=["failed", "passed"])
def test_a_job_killed_at_the_sandbox_limit_runs_once_and_fails(
    verdict: int, booley_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A kill at the Sandbox's limit is never rerun: the Job fails, whatever its own verdict."""
    rising_oom_events(monkeypatch, limit_reached=True)
    flow = AsicSynthesizeFlow()
    request = flow.request_type(target="demo", work_dir=tmp_path, report_dir=tmp_path / "reports")
    runs: list[int] = []

    def run() -> EndpointOutcome:
        runs.append(1)
        # Private seam: the Flow's command runner has no public caller short of a real EDA tool.
        flow._execute_local([sys.executable, "-c", _KILL_ITSELF])
        return EndpointOutcome(exit_code=verdict, report_text="design verdict")

    prepare_as(monkeypatch, flow, TargetSelectionInvocation(flow, None, run))

    result = flow.execute(request)

    assert len(runs) == 1
    assert result.exit_code == EXIT_FAILURE
    assert result.outcome.oom_killed
    assert result.outcome.report_text.startswith(
        "Killed for out-of-memory: the Sandbox reached its 1.3 GiB limit ([sandbox].memory) "
        "and the OOM killer took "
    )
    assert (
        "; the next run reserves 750 MiB. Raise [sandbox].memory, or run with less in parallel."
        in result.outcome.report_text
    )
    assert result.outcome.report_text.endswith("design verdict")
    assert (
        job_slots.SlotStore(job_slots.slots_dir(booley_dir)).observe(job_slots.CLASS_MEMORY)[0]
        == []
    )


@pytest.mark.skipif(sys.platform == "win32", reason="the command kills itself with SIGKILL")
def test_oom_killed_job_includes_swap_limit_active_margin_and_omits_reservation_under_doctor(
    booley_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Multi-Target Job keeps whole-Job sizing with swap margin; Doctor omits reservation."""
    rising_oom_events(monkeypatch, limit_reached=True)
    pin_budget(monkeypatch, 8192, swap_mib=2048)
    history = booley_dir / "common" / "runtime" / "resources" / "history.json"
    history.write_text(
        json.dumps(
            {
                "$schema": SCHEMA,
                "records": [
                    {
                        "key": {"target": "big", "phase": "synth", "flags": [], "test_run": ""},
                        "peak_memory_mb": 1000,
                        "wall_s": 1.0,
                    },
                    {
                        "key": {"target": "small", "phase": "synth", "flags": [], "test_run": ""},
                        "peak_memory_mb": 200,
                        "wall_s": 1.0,
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    class _MultiTargetInvocation(TargetSelectionInvocation):
        def job_requests(self) -> tuple[JobRequest, ...]:
            return (
                JobRequest(flow="synth", target="big"),
                JobRequest(flow="synth", target="small"),
            )

    def _run_killed() -> str:
        flow = AsicSynthesizeFlow()
        request = flow.request_type(
            target="small", work_dir=tmp_path, report_dir=tmp_path / "reports"
        )

        def run() -> EndpointOutcome:
            from booley.flows.job_resources import resource_phase

            report_phase_end("big", "synth")
            with resource_phase("small", "synth"):
                flow._execute_local([sys.executable, "-c", _KILL_ITSELF])
            return EndpointOutcome(exit_code=EXIT_FAILURE, report_text="design verdict")

        prepare_as(monkeypatch, flow, _MultiTargetInvocation(flow, None, run))
        return flow.execute(request).outcome.report_text

    normal_text = _run_killed()
    assert normal_text.startswith(
        "Killed for out-of-memory: the Sandbox reached its 8 GiB + 2 GiB swap limit "
        "([sandbox].memory) and the OOM killer took "
    )
    assert (
        "; the next run reserves 1.1 GiB. Raise [sandbox].memory, or run with less in parallel."
        in normal_text
    )

    monkeypatch.setenv(DOCTOR_RUN_ENV, "1")
    doctor_text = _run_killed()
    assert doctor_text.startswith(
        "Killed for out-of-memory: the Sandbox reached its 8 GiB + 2 GiB swap limit "
        "([sandbox].memory) and the OOM killer took "
    )
    assert ". Raise [sandbox].memory, or run with less in parallel." in doctor_text
    assert "the next run reserves" not in doctor_text
