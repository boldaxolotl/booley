"""Contract tests for transport-independent endpoint execution sequencing."""

from __future__ import annotations

import os
import sys
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import patch

import pytest
from tests.adapter_call_support import adapter_call
from tests.flows.test_flow_base import EchoFlow, _flow_env
from tests.oom_events_support import rising_oom_events

from booley.runtime.endpoint_execution import (
    EXIT_CANCELLED,
    EXIT_ERROR,
    EXIT_SUCCESS,
    EndpointOutcome,
    EndpointRejectedError,
    ExecutionResult,
    LimitOomContext,
    execute_endpoint,
    job_attempt,
    limit_oom_kill_explanation,
    normalize_completion_error,
    note_final_work_item_oom_kill,
    note_job_oom_kill,
    oom_kill_reason,
    work_item_oom_kill_reason,
)
from booley.runtime.resource_history import DOCTOR_RUN_ENV


@dataclass
class _ReleaseWitness(AbstractContextManager[object]):
    events: list[str]
    borrowed: object

    def __enter__(self) -> object:
        self.events.append("admit")
        return self.borrowed

    def __exit__(self, *exc_info: object) -> None:
        self.events.append("release")


class _Endpoint:
    """Small fake exposing the lifecycle operations owned outside the coordinator."""

    def __init__(
        self,
        *,
        fail: bool = False,
        reject_gate: bool = False,
        reject_admission: bool = False,
        unexpected_failure: bool = False,
    ) -> None:
        self.events: list[str] = []
        self.fail = fail
        self.reject_gate = reject_gate
        self.reject_admission = reject_admission
        self.unexpected_failure = unexpected_failure
        self.borrowed = object()

    def admission(self, prepared: object) -> AbstractContextManager[object]:
        assert prepared == "prepared"
        if self.reject_gate:
            self.events.append("gate-rejected")
            raise EndpointRejectedError(
                EndpointOutcome(exit_code=EXIT_ERROR, report_text="unbound target")
            )
        if self.reject_admission:
            self.events.append("admission-rejected")
            raise EndpointRejectedError(
                EndpointOutcome(exit_code=EXIT_ERROR, report_text="admission refused")
            )
        return _ReleaseWitness(self.events, self.borrowed)

    def invoke_endpoint(self, prepared: object, *, admission: object) -> EndpointOutcome:
        assert prepared == "prepared"
        assert admission is self.borrowed
        self.events.append("invoke")
        if self.unexpected_failure:
            raise RuntimeError("unexpected adapter failure")
        if self.fail:
            self.events.append("normalize-error")
            return EndpointOutcome(exit_code=EXIT_ERROR)
        return EndpointOutcome(exit_code=EXIT_SUCCESS, report_text="ok")

    def finish_execution(self, prepared: object, outcome: EndpointOutcome) -> ExecutionResult:
        assert prepared == "prepared"
        self.events.append(f"finish:{outcome.exit_code}")
        return ExecutionResult(exit_code=outcome.exit_code, outcome=outcome)


@pytest.mark.parametrize(
    ("flags", "exit_code", "report", "events"),
    [
        pytest.param(
            {}, EXIT_SUCCESS, "ok", ["admit", "invoke", "finish:0", "release"], id="success"
        ),
        pytest.param(
            {"fail": True},
            EXIT_ERROR,
            "",
            ["admit", "invoke", "normalize-error", "finish:2", "release"],
            id="failure",
        ),
        pytest.param(
            {"reject_admission": True},
            EXIT_ERROR,
            "admission refused",
            ["admission-rejected", "finish:2"],
            id="admission-rejected",
        ),
        pytest.param(
            {"reject_gate": True},
            EXIT_ERROR,
            "unbound target",
            ["gate-rejected", "finish:2"],
            id="gate-rejected",
        ),
    ],
)
def test_execute_endpoint_owns_lifecycle_order(
    flags: dict[str, bool], exit_code: int, report: str, events: list[str]
) -> None:
    endpoint = _Endpoint(**flags)

    result = execute_endpoint(endpoint, "prepared")

    assert result.exit_code == result.outcome.exit_code == exit_code
    assert result.outcome.report_text == report
    assert endpoint.events == events


def test_completion_error_message_is_bounded() -> None:
    outcome = EndpointOutcome()

    normalize_completion_error(outcome, RuntimeError("x" * 600), "publish report")

    message = outcome.detail["completion_error"]["message"]
    assert len(message) == 500
    assert message.endswith("…")


def test_identical_completion_error_is_recorded_once() -> None:
    outcome = EndpointOutcome()
    for _ in range(2):
        normalize_completion_error(outcome, OSError(5, "disk"), "publish report", path="r.json")
    normalize_completion_error(outcome, OSError(28, "full"), "publish report", path="r.json")
    assert outcome.report_text.count("Completion failure") == 2
    assert outcome.exit_code == EXIT_ERROR
    assert [error["message"] for error in outcome.detail["completion_errors"]] == [
        "[Errno 28] full"
    ]


def test_unexpected_adapter_failure_propagates_and_releases_admission() -> None:
    endpoint = _Endpoint(unexpected_failure=True)

    with pytest.raises(RuntimeError, match="unexpected adapter failure"):
        execute_endpoint(endpoint, "prepared")

    assert endpoint.events == ["admit", "invoke", "release"]


class _ScriptedEndpoint(_Endpoint):
    """Endpoint whose one attempt follows a scripted behaviour."""

    def __init__(self, attempt: Callable[[], EndpointOutcome]) -> None:
        super().__init__()
        self.attempt = attempt

    def invoke_endpoint(self, prepared: object, *, admission: object) -> EndpointOutcome:
        self.events.append("invoke")
        return self.attempt()


_COMMAND = "verilator (sim_build, Target sim_soc)"


def _oom_failure(verdict: str = "verdict", *, host: bool = False) -> Callable[[], EndpointOutcome]:
    """An attempt whose command was OOM-killed (by the host's killer if *host*) and failed."""

    def attempt() -> EndpointOutcome:
        note_job_oom_kill(_COMMAND, host=host)
        return EndpointOutcome(exit_code=EXIT_ERROR, report_text=verdict)

    return attempt


_LIMIT_LINE = (
    "Killed for out-of-memory: the Sandbox reached its [sandbox].memory limit and the OOM killer "
    "took verilator (sim_build, Target sim_soc); the next run reserves the raised memory "
    "estimate. Raise [sandbox].memory, or run with less in parallel."
)
_HOST_JOB_LINE = (
    "Killed for host out-of-memory: the host ran out of memory while the Sandbox stayed within "
    "its [sandbox].memory limit, so the Job is not retried. Free memory on the host, "
    "or lower [sandbox].memory and recreate the Sandbox, then run it again."
)


def test_limit_oom_kill_leads_with_its_diagnostic() -> None:
    def killed_twice() -> EndpointOutcome:
        note_job_oom_kill(_COMMAND)
        note_job_oom_kill(_COMMAND)
        note_job_oom_kill("make (sim_run, Target sim_soc)")
        return EndpointOutcome(exit_code=EXIT_ERROR, report_text="verdict")

    endpoint = _ScriptedEndpoint(killed_twice)

    result = execute_endpoint(endpoint, "prepared")

    assert endpoint.events == ["admit", "invoke", "finish:2", "release"]
    # Each killed command is named once, in kill order.
    assert (
        result.outcome.report_text
        == _LIMIT_LINE.replace(
            "took verilator (sim_build, Target sim_soc);",
            "took verilator (sim_build, Target sim_soc), make (sim_run, Target sim_soc);",
        )
        + "\nverdict"
    )
    assert result.outcome.oom_killed is True


def test_doctor_run_limit_oom_notice_omits_future_sizing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(DOCTOR_RUN_ENV, "1")
    result = execute_endpoint(_ScriptedEndpoint(_oom_failure()), "prepared")
    assert result.outcome.report_text == (
        "Killed for out-of-memory: the Sandbox reached its [sandbox].memory limit and the OOM "
        "killer took verilator (sim_build, Target sim_soc); raise [sandbox].memory, or run with "
        "less in parallel.\nverdict"
    )
    with job_attempt(), job_attempt(work_item=True):
        note_job_oom_kill(_COMMAND)
        assert work_item_oom_kill_reason() == (
            "OOM-killed at the Sandbox's [sandbox].memory limit; "
            "raise [sandbox].memory, or run with less in parallel."
        )

    monkeypatch.delenv(DOCTOR_RUN_ENV, raising=False)
    assert execute_endpoint(_ScriptedEndpoint(_oom_failure()), "prepared").outcome.report_text == (
        f"{_LIMIT_LINE}\nverdict"
    )
    assert oom_kill_reason(host=False) == (
        "OOM-killed at the Sandbox's [sandbox].memory limit; the next run reserves the raised "
        "memory estimate. Raise [sandbox].memory, or run with less in parallel."
    )


def test_oom_kill_lines_lead_the_result_host_first() -> None:
    def run_items() -> EndpointOutcome:
        note_final_work_item_oom_kill("outside-item", passed=False)  # no work item attempt
        with job_attempt(work_item=True):
            note_job_oom_kill(_COMMAND, host=True)
            note_final_work_item_oom_kill("alpha", passed=False)
        with job_attempt(work_item=True):
            note_job_oom_kill(_COMMAND)
            note_final_work_item_oom_kill("gamma", passed=False)
        with job_attempt(work_item=True):
            note_job_oom_kill(_COMMAND)
            note_final_work_item_oom_kill("passed", passed=True)
        with job_attempt(work_item=True):
            note_final_work_item_oom_kill("unkilled", passed=False)
        return EndpointOutcome(exit_code=EXIT_ERROR, report_text="verdict")

    result = execute_endpoint(_ScriptedEndpoint(run_items), "prepared")

    assert result.outcome.report_text == (
        "Killed for host out-of-memory: the host ran out of memory while the Sandbox stayed "
        "within its [sandbox].memory limit, so work item alpha is not retried. "
        "Free memory on the host, or lower [sandbox].memory and recreate the Sandbox, "
        "then run it again.\n"
        "Killed for out-of-memory: the Sandbox reached its [sandbox].memory limit and the OOM "
        "killer took work item gamma; the next run reserves the raised memory estimate. "
        "Raise [sandbox].memory, or run with less in parallel.\nverdict"
    )
    assert result.exit_code == EXIT_ERROR


def _host_then_limit_kill() -> EndpointOutcome:
    note_job_oom_kill(_COMMAND, host=True)
    note_job_oom_kill(_COMMAND)
    with job_attempt(work_item=True):
        note_job_oom_kill(_COMMAND, host=True)
        note_job_oom_kill(_COMMAND)
        # The host's pressure stays: the item's kill is the host's, whatever else hit the limit.
        note_final_work_item_oom_kill("alpha", passed=False)
    return EndpointOutcome(exit_code=EXIT_ERROR, report_text="verdict")


@pytest.mark.parametrize(
    ("attempt", "line"),
    [
        pytest.param(_oom_failure(host=True), _HOST_JOB_LINE, id="host-kill"),
        # A host kill vetoes a limit kill in the same attempt: more memory would not help.
        pytest.param(
            _host_then_limit_kill,
            _HOST_JOB_LINE.replace("the Job is", "the Job, work item alpha are"),
            id="host-then-limit-kill",
        ),
    ],
)
def test_host_oom_kill_names_host_memory(
    attempt: Callable[[], EndpointOutcome], line: str
) -> None:
    endpoint = _ScriptedEndpoint(attempt)

    result = execute_endpoint(endpoint, "prepared")

    assert endpoint.events.count("invoke") == 1
    assert result.exit_code == EXIT_ERROR
    # The host line leads; the Flow's own error stays visible below it.
    assert result.outcome.report_text == f"{line}\nverdict"
    assert result.outcome.oom_killed is True


def test_a_host_kill_the_job_survived_adds_no_line() -> None:
    def survived() -> EndpointOutcome:
        note_job_oom_kill(_COMMAND, host=True)
        return EndpointOutcome(exit_code=EXIT_SUCCESS, report_text="verdict")

    result = execute_endpoint(_ScriptedEndpoint(survived), "prepared")

    assert result.outcome.report_text == "verdict"
    assert result.exit_code == EXIT_SUCCESS


_KILLED = "import os, signal; os.kill(os.getpid(), signal.SIGKILL)"


def _run_command_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, first: str, *, limit_reached: bool
) -> tuple[list[str], ExecutionResult]:
    """A Job that runs *first*, then a plain command, while the container's OOM-kill count rises."""
    flow = adapter_call(EchoFlow())
    with patch.dict(os.environ, _flow_env()):
        flow.parse_args(["--target", "test", "--work-dir", str(tmp_path)])
    rising_oom_events(monkeypatch, limit_reached=limit_reached)
    runs: list[str] = []

    def attempt() -> EndpointOutcome:
        returncodes: list[int] = []
        for code in (first, "raise SystemExit(0)"):
            runs.append(code)
            # private (_execute_local): the generic Flow command runner, which notes a Job's OOM
            # kill; a Flow's public run needs a full Target.
            returncodes.append(flow._execute_local([sys.executable, "-c", code]).returncode)
        return EndpointOutcome(
            exit_code=EXIT_ERROR if any(returncodes) else EXIT_SUCCESS, report_text="verdict"
        )

    return runs, execute_endpoint(_ScriptedEndpoint(attempt), "prepared")


@pytest.mark.skipif(os.name == "nt", reason="POSIX signals")
@pytest.mark.parametrize(
    ("first", "limit_reached", "oom_killed", "leads"),
    [
        pytest.param(
            _KILLED,
            True,
            True,
            "Killed for out-of-memory: the Sandbox reached",
            id="sandbox-limit-kill",
        ),
        pytest.param(_KILLED, False, True, "Killed for host out-of-memory", id="host-kill"),
        pytest.param("raise SystemExit(1)", True, False, "verdict", id="not-its-own-kill"),
    ],
)
def test_job_outcome_records_only_its_own_oom_kill(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    first: str,
    limit_reached: bool,
    oom_killed: bool,
    leads: str,
) -> None:
    runs, result = _run_command_job(tmp_path, monkeypatch, first, limit_reached=limit_reached)

    # The kill stops nothing: the Job's later command runs, and no attempt follows.
    assert runs == [first, "raise SystemExit(0)"]
    assert result.exit_code == EXIT_ERROR
    assert result.outcome.oom_killed is oom_killed
    assert result.outcome.report_text.startswith(leads)


def test_a_cancelled_job_gets_no_oom_line() -> None:
    def oom_cancelled() -> EndpointOutcome:
        note_job_oom_kill(_COMMAND)
        return EndpointOutcome(exit_code=EXIT_CANCELLED)

    def plain_failure() -> EndpointOutcome:
        return EndpointOutcome(exit_code=EXIT_ERROR)

    for name, behaviour in {"cancelled": oom_cancelled, "no-oom-failure": plain_failure}.items():
        endpoint = _ScriptedEndpoint(behaviour)
        result = execute_endpoint(endpoint, "prepared")
        assert endpoint.events.count("invoke") == 1, name
        assert "Killed for" not in result.outcome.report_text, name
    assert result.exit_code == EXIT_ERROR

    killed = _ScriptedEndpoint(oom_cancelled)
    assert execute_endpoint(killed, "prepared").exit_code == EXIT_CANCELLED


def test_item_attempt_kill_stays_in_the_item() -> None:
    """A work item's OOM kill marks only its own attempt, and says so in its own result."""
    with job_attempt() as flow:
        with job_attempt(work_item=True) as item:
            assert work_item_oom_kill_reason() == ""  # no kill yet
            note_job_oom_kill(_COMMAND)
            assert item.oom_killed.is_set() and not flow.oom_killed.is_set()
            assert work_item_oom_kill_reason().startswith(
                "OOM-killed at the Sandbox's [sandbox].memory limit; the next run reserves "
            )
        with job_attempt(work_item=True):
            note_job_oom_kill(_COMMAND, host=True)
            assert work_item_oom_kill_reason().startswith("OOM-killed: the host ran out of memory")
    # Under the Flow's own claim the current attempt is the Flow's: never a work item's.
    with job_attempt() as flow_only:
        note_job_oom_kill(_COMMAND)
        assert flow_only.oom_killed.is_set()
        assert work_item_oom_kill_reason() == ""
    assert work_item_oom_kill_reason() == ""  # outside any attempt


def test_limit_oom_messages_format_numeric_limit_reservation_and_doctor() -> None:
    mib = 1024 * 1024
    gib = 1024 * mib
    swap_ctx = LimitOomContext(limit_bytes=8 * gib, swap_bytes=2 * gib, next_reservation_mb=750.0)
    mem_only_doctor = LimitOomContext(
        limit_bytes=8 * gib, swap_bytes=0, next_reservation_mb=None, record_history=False
    )
    fallback_ctx = LimitOomContext(limit_bytes=None, swap_bytes=0, next_reservation_mb=None)

    assert oom_kill_reason(host=False, context=swap_ctx) == (
        "OOM-killed at the Sandbox's 8 GiB + 2 GiB swap limit ([sandbox].memory); "
        "the next run reserves 750 MiB. Raise [sandbox].memory, or run with less in parallel."
    )
    assert oom_kill_reason(host=False, context=mem_only_doctor) == (
        "OOM-killed at the Sandbox's 8 GiB limit ([sandbox].memory); "
        "raise [sandbox].memory, or run with less in parallel."
    )
    assert oom_kill_reason(host=False, context=fallback_ctx) == (
        "OOM-killed at the Sandbox's [sandbox].memory limit; "
        "the next run reserves the raised memory estimate. "
        "Raise [sandbox].memory, or run with less in parallel."
    )
    assert limit_oom_kill_explanation(LimitOomContext(next_reservation_mb=1331.2)) == (
        "the next run reserves 1.3 GiB. Raise [sandbox].memory, or run with less in parallel."
    )

    def merged_job() -> EndpointOutcome:
        note_job_oom_kill(
            _COMMAND, context=LimitOomContext(limit_bytes=None, next_reservation_mb=512.0)
        )
        note_job_oom_kill(_COMMAND, context=swap_ctx)
        return EndpointOutcome(exit_code=EXIT_ERROR, report_text="verdict")

    res = execute_endpoint(_ScriptedEndpoint(merged_job), "prepared")
    assert res.outcome.report_text == (
        "Killed for out-of-memory: the Sandbox reached its 8 GiB + 2 GiB swap limit "
        "([sandbox].memory) and the OOM killer took verilator (sim_build, Target sim_soc); "
        "the next run reserves 750 MiB. Raise [sandbox].memory, or run with less in parallel."
        "\nverdict"
    )

    def doctor_job() -> EndpointOutcome:
        note_job_oom_kill(_COMMAND, context=mem_only_doctor)
        return EndpointOutcome(exit_code=EXIT_ERROR, report_text="verdict")

    doc_res = execute_endpoint(_ScriptedEndpoint(doctor_job), "prepared")
    assert doc_res.outcome.report_text == (
        "Killed for out-of-memory: the Sandbox reached its 8 GiB limit ([sandbox].memory) "
        "and the OOM killer took verilator (sim_build, Target sim_soc); "
        "raise [sandbox].memory, or run with less in parallel.\nverdict"
    )
