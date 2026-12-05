"""Candidate commit validation: gathering, bounded waiting, and decision policy."""

from __future__ import annotations

import functools
import importlib
import json
import sys
from pathlib import Path
from typing import Any

import pytest
from tests.ci.https_opener_fake import Answer, HttpsOpenerFake

sys.path.insert(0, str(Path(__file__).parents[2] / ".github/scripts"))

_CANDIDATE = "a" * 40
_OTHER = "b" * 40
_G = "https://api.github.com/repos/boldaxolotl/booley"
_RUN_URLS = {
    101: f"{_G}/actions/runs/101",
    102: f"{_G}/actions/runs/102",
    103: f"{_G}/actions/runs/103",
}
_JOBS_URL = f"{_G}/actions/runs/103/jobs?filter=latest&per_page=100"


@functools.cache
def _script(name: str = "release_candidate") -> Any:
    """Load the script on first use so a missing script fails the test body (red evidence)."""
    return importlib.import_module(name)


def _run_record(
    run_id: int, conclusion: str | None = "success", commit: str = _CANDIDATE
) -> dict[str, object]:
    return {"run_id": run_id, "conclusion": conclusion, "commit": commit}


def _valid_record(**overrides: object) -> dict[str, object]:
    record: dict[str, object] = {
        "candidate": _CANDIDATE,
        "wait_status": "completed",
        "tests_run": _run_record(101),
        "confidential_content_run": _run_record(102),
        "docker_publish_run": _run_record(103),
        "demo_smoke_job": {"conclusion": "success"},
    }
    record.update(overrides)
    return record


def _api_run(
    run_id: int,
    workflow: str,
    *,
    status: str = "completed",
    conclusion: str | None = "success",
    commit: str = _CANDIDATE,
    event: str = "workflow_dispatch",
    started_at: str | None = "2026-12-05T10:00:00Z",
) -> dict[str, object]:
    return {
        "id": run_id,
        "path": f".github/workflows/{workflow}",
        "event": event,
        "head_sha": commit,
        "status": status,
        "conclusion": conclusion,
        "run_started_at": started_at,
    }


def _api_answers() -> dict[str, Answer | OSError]:
    return {
        _RUN_URLS[101]: Answer(_api_run(101, "test.yml")),
        _RUN_URLS[102]: Answer(_api_run(102, "confidential-content.yml")),
        _RUN_URLS[103]: Answer(_api_run(103, "docker-publish.yml")),
        _JOBS_URL: Answer({"jobs": [{"name": "PicoRV32 demo flows", "conclusion": "success"}]}),
    }


def test_decide_candidate_validation_passes_only_when_all_three_and_demo_succeeded(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    module = _script()
    release = _script("release")
    record = _valid_record()
    evidence = tmp_path / "candidate.json"
    evidence.write_text(json.dumps(record), encoding="utf-8")

    decision = module.decide(record, _CANDIDATE)

    assert (decision.outcome, decision.state, decision.candidate) == (
        "pass",
        "success",
        _CANDIDATE,
    )
    assert f"all three validation runs succeeded on candidate {_CANDIDATE[:12]}" == decision.reason
    assert (
        release.main(
            ["decide-candidate-validation", "--candidate", _CANDIDATE, "--evidence", str(evidence)]
        )
        == 0
    )
    assert capsys.readouterr().out.splitlines() == decision.lines()


@pytest.mark.parametrize(
    ("key", "label"),
    [
        ("tests_run", "Tests"),
        ("confidential_content_run", "Confidential content"),
        ("docker_publish_run", "Publish Docker image"),
    ],
)
def test_decide_candidate_validation_rejects_run_from_another_commit(key: str, label: str) -> None:
    module = _script()
    record = _valid_record(**{key: _run_record(101, conclusion="success", commit=_OTHER)})

    decision = module.decide(record, _CANDIDATE)

    assert (decision.outcome, decision.state) == ("fail", "failure")
    assert f"{label} run ran on {_OTHER[:12]}, not candidate {_CANDIDATE[:12]}" in decision.reason


@pytest.mark.parametrize(
    ("overrides", "fragment"),
    [
        pytest.param(
            {"tests_run": _run_record(101, "failure")}, "Tests run concluded failure", id="failed"
        ),
        pytest.param(
            {"confidential_content_run": _run_record(102, "cancelled")},
            "Confidential content run concluded cancelled",
            id="cancelled",
        ),
        pytest.param(
            {"docker_publish_run": _run_record(103, "timed_out")},
            "Publish Docker image run concluded timed_out",
            id="timed-out",
        ),
        pytest.param(
            {"tests_run": _run_record(101, "skipped")}, "Tests run concluded skipped", id="skipped"
        ),
        pytest.param(
            {"confidential_content_run": None}, "no Confidential content run", id="missing"
        ),
        pytest.param(
            {"tests_run": _run_record(101, None)}, "Tests run has not finished", id="unfinished"
        ),
        pytest.param(
            {"demo_smoke_job": None},
            "no PicoRV32 demo flows job in the Publish Docker image run",
            id="missing-demo",
        ),
        pytest.param(
            {"demo_smoke_job": {"conclusion": "failure"}},
            "PicoRV32 demo flows job concluded failure",
            id="failed-demo",
        ),
        pytest.param(
            {"wait_status": "timed_out"}, "candidate validation wait timed out", id="wait-timeout"
        ),
        pytest.param(
            {"wait_status": "failed"}, "candidate validation wait failed", id="wait-failed"
        ),
        pytest.param(
            {"wait_status": "skipped"}, "candidate validation wait did not run", id="wait-skipped"
        ),
        pytest.param(
            {"tests_run": None, "confidential_content_run": _run_record(102, "failure")},
            "no Tests run; Confidential content run concluded failure",
            id="combined",
        ),
    ],
)
def test_decide_candidate_validation_fails_on_failed_cancelled_missing_or_unfinished_run(
    overrides: dict[str, object], fragment: str
) -> None:
    module = _script()

    decision = module.decide(_valid_record(**overrides), _CANDIDATE)

    assert (decision.outcome, decision.state) == ("fail", "failure")
    assert fragment in decision.reason


@pytest.mark.parametrize(
    ("record", "candidate"),
    [
        pytest.param(
            {k: v for k, v in _valid_record().items() if k != "tests_run"},
            _CANDIDATE,
            id="missing-key",
        ),
        pytest.param({**_valid_record(), "extra": 1}, _CANDIDATE, id="unknown-key"),
        pytest.param(_valid_record(candidate="not-a-sha"), _CANDIDATE, id="bad-sha"),
        pytest.param(_valid_record(), _OTHER, id="candidate-mismatch"),
        pytest.param(_valid_record(wait_status="bogus"), _CANDIDATE, id="bad-wait-status"),
        pytest.param(
            _valid_record(tests_run=_run_record(101, "BAD!")), _CANDIDATE, id="bad-conclusion"
        ),
        pytest.param(
            _valid_record(docker_publish_run=None, demo_smoke_job={"conclusion": "success"}),
            _CANDIDATE,
            id="orphan-demo-job",
        ),
    ],
)
def test_decide_candidate_validation_rejects_malformed_record(
    record: dict[str, object], candidate: str
) -> None:
    module = _script()
    readiness = _script("release_readiness")

    with pytest.raises(readiness.ReadinessError):
        module.decide(record, candidate)


def _scripted_opener(queues: dict[str, list[Answer]], hits: dict[str, int]) -> Any:
    def opener(request: Any) -> Any:
        url = request.full_url
        hits[url] = hits.get(url, 0) + 1
        queue = queues[url]
        answer = queue.pop(0) if len(queue) > 1 else queue[0]
        return HttpsOpenerFake({url: answer})(request)

    return opener


def test_gather_candidate_evidence_records_dispatched_runs_and_rejects_wrong_workflow_or_event(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    module, release, sources = _script(), _script("release"), _script("release_readiness_evidence")
    monkeypatch.setenv("GH_TOKEN", "ghs_test")
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    argv = [
        "gather-candidate-evidence",
        "--candidate",
        _CANDIDATE,
        "--tests-run-id",
        "101",
        "--confidential-content-run-id",
        "102",
        "--docker-publish-run-id",
        "103",
        "--wait-result",
        "success",
        "--wait-output",
        "completed",
    ]
    assert release.main(argv, opener=HttpsOpenerFake(_api_answers())) == 0
    record = json.loads(capsys.readouterr().out)
    assert record == _valid_record()
    assert module.decide(record, _CANDIDATE).outcome == "pass"

    empty_argv = [
        "gather-candidate-evidence",
        "--candidate",
        _CANDIDATE,
        "--tests-run-id",
        "",
        "--confidential-content-run-id",
        "",
        "--docker-publish-run-id",
        "",
        "--wait-result",
        "skipped",
        "--wait-output",
        "",
    ]
    assert release.main(empty_argv, opener=HttpsOpenerFake({})) == 0
    empty_record = json.loads(capsys.readouterr().out)
    assert empty_record == {
        "candidate": _CANDIDATE,
        "wait_status": "skipped",
        "tests_run": None,
        "confidential_content_run": None,
        "docker_publish_run": None,
        "demo_smoke_job": None,
    }

    answers = _api_answers()
    answers[_RUN_URLS[101]] = Answer(
        _api_run(101, "test.yml", status="queued", conclusion=None, started_at=None)
    )
    answers[_RUN_URLS[103]] = Answer({"message": "Not Found"}, status=404)
    partial = module.gather(
        _CANDIDATE,
        {"tests_run": 101, "confidential_content_run": None, "docker_publish_run": 103},
        wait_status=module.wait_status_from_job("success", "timed_out"),
        opener=HttpsOpenerFake(answers),
    )
    assert (partial["wait_status"], partial["tests_run"]) == ("timed_out", _run_record(101, None))
    assert (
        partial["confidential_content_run"],
        partial["docker_publish_run"],
        partial["demo_smoke_job"],
    ) == (None, None, None)
    assert module.wait_status_from_job("cancelled", "") == "timed_out"
    assert module.wait_status_from_job("skipped", "") == "skipped"
    assert module.wait_status_from_job("failure", "") == "failed"

    for bad in (
        Answer(_api_run(101, "other.yml")),
        Answer(_api_run(101, "test.yml", event="push")),
        Answer({"message": "Bad Gateway"}, status=502),
    ):
        bad_answers = _api_answers()
        bad_answers[_RUN_URLS[101]] = bad
        with pytest.raises(sources.EvidenceError):
            module.gather(_CANDIDATE, {"tests_run": 101}, opener=HttpsOpenerFake(bad_answers))


def test_wait_candidate_validation_polls_until_complete_handles_timeout_and_transient_errors(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    module, release, sources = _script(), _script("release"), _script("release_readiness_evidence")
    monkeypatch.setenv("GH_TOKEN", "ghs_test")
    wait_argv = [
        "wait-candidate-validation",
        "--candidate",
        _CANDIDATE,
        "--tests-run-id",
        "101",
        "--confidential-content-run-id",
        "102",
        "--docker-publish-run-id",
        "103",
        "--poll-interval",
        "1",
        "--timeout-seconds",
        "10",
    ]
    assert release.main(wait_argv, opener=HttpsOpenerFake(_api_answers())) == 0
    assert capsys.readouterr().out.splitlines() == ["status=completed"]
    run_ids = {"tests_run": 101, "confidential_content_run": 102, "docker_publish_run": 103}
    now, sleeps, hits = [0.0], [], {}

    def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        now[0] += seconds

    queues: dict[str, list[Answer]] = {
        _RUN_URLS[101]: [
            Answer(_api_run(101, "test.yml", status="queued", conclusion=None, started_at=None)),
            Answer({"message": "Bad Gateway"}, status=502),
            Answer(_api_run(101, "test.yml", status="completed", conclusion="success")),
        ],
        _RUN_URLS[102]: [Answer(_api_run(102, "confidential-content.yml", status="completed"))],
        _RUN_URLS[103]: [
            Answer(_api_run(103, "docker-publish.yml", status="in_progress", conclusion=None)),
            Answer(_api_run(103, "docker-publish.yml", status="completed")),
        ],
    }
    lines = module.wait(
        _CANDIDATE,
        run_ids,
        poll_interval=10.0,
        timeout_seconds=100.0,
        opener=_scripted_opener(queues, hits),
        clock=lambda: now[0],
        sleep=fake_sleep,
    )
    assert (lines, hits[_RUN_URLS[102]], sleeps) == (["status=completed"], 1, [10.0, 10.0])

    now[0] = 0.0
    sleeps.clear()
    stuck = HttpsOpenerFake(
        {
            _RUN_URLS[101]: Answer(
                _api_run(101, "test.yml", status="in_progress", conclusion=None)
            ),
            _RUN_URLS[102]: Answer(
                _api_run(102, "confidential-content.yml", status="in_progress", conclusion=None)
            ),
            _RUN_URLS[103]: Answer(
                _api_run(103, "docker-publish.yml", status="in_progress", conclusion=None)
            ),
        }
    )
    timed = module.wait(
        _CANDIDATE,
        run_ids,
        poll_interval=10.0,
        timeout_seconds=15.0,
        opener=stuck,
        clock=lambda: now[0],
        sleep=fake_sleep,
    )
    assert (timed, sleeps) == (["status=timed_out"], [10.0, 5.0])

    for status, expected_sleeps in ((404, 0), (502, 4)):
        now[0] = 0.0
        sleeps.clear()
        failing = HttpsOpenerFake(
            {url: Answer({"message": "err"}, status=status) for url in _RUN_URLS.values()}
        )
        with pytest.raises(sources.EvidenceError):
            module.wait(
                _CANDIDATE,
                run_ids,
                poll_interval=5.0,
                timeout_seconds=100.0,
                opener=failing,
                clock=lambda: now[0],
                sleep=fake_sleep,
            )
        assert len(sleeps) == expected_sleeps

    wrong_commit = _api_answers()
    wrong_commit[_RUN_URLS[101]] = Answer(
        _api_run(101, "test.yml", status="in_progress", conclusion=None, commit=_OTHER)
    )
    sleeps.clear()
    with pytest.raises(sources.EvidenceError, match="not candidate"):
        module.wait(
            _CANDIDATE,
            run_ids,
            poll_interval=5.0,
            timeout_seconds=100.0,
            opener=HttpsOpenerFake(wrong_commit),
            clock=lambda: now[0],
            sleep=fake_sleep,
        )
    assert sleeps == []
