"""Candidate commit validation: evidence gathering, bounded polling, and decision policy."""

from __future__ import annotations

import functools
import re
import time
import urllib.request
from collections.abc import Callable, Mapping
from typing import Any, NamedTuple

import ci_changes
import release_publication
import release_publication_evidence
import release_readiness
import release_readiness_evidence as sources
from release_readiness import COMMIT, CONCLUSION, PREFIX, ReadinessError, matching, record_fields
from release_readiness_evidence import EvidenceError

from booley.core.boundary import (
    BoundaryError,
    require_dict,
    require_finite_number,
    require_positive_int,
    require_str_value,
)

VALIDATION_WORKFLOWS = (
    ("tests_run", "test.yml", "Tests"),
    ("confidential_content_run", "confidential-content.yml", "Confidential content"),
    ("docker_publish_run", "docker-publish.yml", "Publish Docker image"),
)
TESTS_DISPATCH_INPUTS = {
    "windows_shard_count": str(ci_changes.DEFAULT_WINDOWS_SHARD_COUNT),
    "windows_shard_benchmark": "false",
    "linux_shard_count": str(ci_changes.NIGHTLY_LINUX_SHARD_COUNT),
    "linux_scheduler": ci_changes.DEFAULT_LINUX_SCHEDULER,
    "linux_shard_benchmark": "false",
    "riscv_measurement": "automatic",
}
_RECORD_KEYS = (
    "candidate",
    "wait_status",
    "tests_run",
    "confidential_content_run",
    "docker_publish_run",
    "demo_smoke_job",
)
_RUN_KEYS = ("run_id", "conclusion", "commit")
_WAIT_STATUSES = ("completed", "timed_out", "failed", "skipped")
_MAX_CONSECUTIVE_ERRORS = 5
_HTTP_4XX = re.compile(r": HTTP 4\d\d\b")


class ValidationDecision(NamedTuple):
    outcome: str
    state: str
    candidate: str
    reason: str

    def lines(self) -> list[str]:
        return [
            f"outcome={self.outcome}",
            f"state={self.state}",
            f"candidate={self.candidate}",
            f"reason={self.reason}",
        ]


class _RunRecord(NamedTuple):
    run_id: int
    conclusion: str | None
    commit: str


def wait_status_from_job(wait_result: str, wait_output: str) -> str:
    """Map ``wait-validation`` job result and output to a recorded ``wait_status``."""
    if wait_result == "success" and wait_output == "completed":
        return "completed"
    if (wait_result == "success" and wait_output == "timed_out") or wait_result == "cancelled":
        return "timed_out"
    return "skipped" if wait_result == "skipped" else "failed"


def _http(command: str, opener: sources.Opener | None) -> sources.Http:
    default = functools.partial(urllib.request.urlopen, timeout=sources.TIMEOUT)
    return sources.Http(release_publication_evidence.token(command), opener or default)


def _fetch_run(
    http_: sources.Http, workflow: str, run_id: int, *, allow_missing: bool
) -> tuple[str, dict[str, object]] | None:
    url = f"{sources.GITHUB}/actions/runs/{run_id}"
    answer = http_.github_optional(url) if allow_missing else http_.github(url)
    if answer is None:
        return None
    with sources.reading(url):
        run = require_dict(answer[0], field="workflow_run")
        if require_positive_int(run.get("id"), field="id") != run_id:
            raise ValueError(f"id must be {run_id}, got {run.get('id')!r}")
        for key, expected in (
            ("path", f".github/workflows/{workflow}"),
            ("event", "workflow_dispatch"),
        ):
            if require_str_value(run.get(key), field=key) != expected:
                raise ValueError(f"{key} must be {expected!r}, got {run.get(key)!r}")
        status = require_str_value(run.get("status"), field="status")
        if status not in sources.RUN_STATUSES:
            raise ValueError(f"unknown status {status!r}")
        conclusion = (
            sources.matching(run.get("conclusion"), "conclusion", CONCLUSION)
            if status == "completed"
            else None
        )
        commit = sources.matching(run.get("head_sha"), "head_sha", COMMIT)
    return status, {"run_id": run_id, "conclusion": conclusion, "commit": commit}


def gather(
    candidate: str,
    run_ids: Mapping[str, int | None],
    *,
    wait_status: str = "completed",
    opener: sources.Opener | None = None,
) -> dict[str, object]:
    """Return the candidate validation evidence record for *candidate*."""
    if COMMIT.fullmatch(candidate) is None:
        raise EvidenceError(f"candidate must be a 40-hex commit SHA, got {candidate!r}")
    if wait_status not in _WAIT_STATUSES:
        raise EvidenceError(f"unknown wait_status {wait_status!r}")
    http_ = _http("gather-candidate-evidence", opener)
    record: dict[str, object] = {"candidate": candidate, "wait_status": wait_status}
    docker_run: dict[str, object] | None = None
    for key, workflow, _ in VALIDATION_WORKFLOWS:
        run_id = run_ids.get(key)
        fetched = (
            None if run_id is None else _fetch_run(http_, workflow, run_id, allow_missing=True)
        )
        record[key] = None if fetched is None else fetched[1]
        if key == "docker_publish_run":
            docker_run = None if fetched is None else fetched[1]
    record["demo_smoke_job"] = (
        release_publication_evidence.demo_smoke_job(http_, int(str(docker_run["run_id"])))
        if docker_run is not None and docker_run["conclusion"] is not None
        else None
    )
    return record


def _wait_inputs(
    candidate: str, run_ids: Mapping[str, int | None], poll_interval: float, timeout_seconds: float
) -> tuple[float, float, dict[str, tuple[str, int]]]:
    if COMMIT.fullmatch(candidate) is None:
        raise EvidenceError(f"candidate must be a 40-hex commit SHA, got {candidate!r}")
    try:
        interval = require_finite_number(poll_interval, field="poll_interval")
        timeout = require_finite_number(timeout_seconds, field="timeout_seconds")
        pending = {
            key: (workflow, require_positive_int(run_ids.get(key), field=f"{key}_id"))
            for key, workflow, _ in VALIDATION_WORKFLOWS
        }
    except BoundaryError as exc:
        raise EvidenceError(str(exc)) from exc
    if interval <= 0 or timeout < 0:
        raise EvidenceError(
            f"poll_interval must be > 0 and timeout_seconds >= 0, got {poll_interval!r}, {timeout_seconds!r}"
        )
    return interval, timeout, pending


def wait(
    candidate: str,
    run_ids: Mapping[str, int | None],
    *,
    poll_interval: float = 30.0,
    timeout_seconds: float = 13800.0,
    opener: sources.Opener | None = None,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> list[str]:
    """Poll the three validation runs until all complete or *timeout_seconds* elapses."""
    interval, timeout, pending = _wait_inputs(candidate, run_ids, poll_interval, timeout_seconds)
    http_, deadline, errors = _http("wait-candidate-validation", opener), clock() + timeout, 0
    while pending:
        try:
            for key, (workflow, run_id) in list(pending.items()):
                fetched = _fetch_run(http_, workflow, run_id, allow_missing=False)
                if fetched is not None:
                    commit = str(fetched[1]["commit"])
                    if commit != candidate:
                        raise EvidenceError(
                            f"unexpected answer: {workflow} run {run_id} ran on "
                            f"{commit[:12]}, not candidate {candidate[:12]}"
                        )
                    if fetched[0] == "completed":
                        del pending[key]
            errors = 0
        except EvidenceError as exc:
            errors += 1
            transient = "unexpected answer:" not in str(exc) and _HTTP_4XX.search(str(exc)) is None
            if not transient or errors >= _MAX_CONSECUTIVE_ERRORS:
                raise
        if not pending:
            return ["status=completed"]
        remaining = deadline - clock()
        if remaining <= 0:
            return ["status=timed_out"]
        sleep(min(interval, remaining))
    return ["status=completed"]


def _read_run(value: object, name: str) -> _RunRecord | None:
    if value is None:
        return None
    fields = record_fields(value, name, _RUN_KEYS)
    conclusion = (
        None
        if fields["conclusion"] is None
        else matching(fields["conclusion"], f"{name}.conclusion", CONCLUSION)
    )
    return _RunRecord(
        require_positive_int(fields["run_id"], field=f"{PREFIX}{name}.run_id"),
        conclusion,
        matching(fields["commit"], f"{name}.commit", COMMIT),
    )


def _validate_record(
    record: object, candidate: str
) -> tuple[str, dict[str, _RunRecord | None], str | bool | None]:
    if COMMIT.fullmatch(candidate) is None:
        raise ReadinessError(f"candidate must be a 40-hex commit SHA, got {candidate!r}")
    try:
        fields: dict[str, Any] = record_fields(record, "", _RECORD_KEYS)
        recorded = matching(fields["candidate"], "candidate", COMMIT)
        if recorded != candidate:
            raise ReadinessError(
                f"evidence record was gathered for {recorded[:12]}, not candidate {candidate[:12]}"
            )
        wait_status = require_str_value(fields["wait_status"], field=f"{PREFIX}wait_status")
        if wait_status not in _WAIT_STATUSES:
            raise ReadinessError(f"{PREFIX}unknown wait_status {wait_status!r}")
        runs = {key: _read_run(fields[key], key) for key, _, _ in VALIDATION_WORKFLOWS}
        raw_demo = fields["demo_smoke_job"]
        if raw_demo is None:
            demo: str | bool | None = False
        else:
            if runs["docker_publish_run"] is None:
                raise ReadinessError(
                    f"{PREFIX}demo_smoke_job is recorded without docker_publish_run"
                )
            c = record_fields(raw_demo, "demo_smoke_job", ("conclusion",))["conclusion"]
            demo = None if c is None else matching(c, "demo_smoke_job.conclusion", CONCLUSION)
    except BoundaryError as exc:
        raise ReadinessError(str(exc)) from exc
    return wait_status, runs, demo


def decide(record: object, candidate: str) -> ValidationDecision:
    """Validate *record* whole and return ``pass`` only when every check succeeded on *candidate*."""
    wait_status, runs, demo = _validate_record(record, candidate)
    wait_notes = {
        "timed_out": "candidate validation wait timed out",
        "failed": "candidate validation wait failed",
    }
    problems = [wait_notes[wait_status]] if wait_status in wait_notes else []
    if wait_status == "skipped" and all(runs.values()):
        problems.append("candidate validation wait did not run")
    for key, _, label in VALIDATION_WORKFLOWS:
        run = runs[key]
        if run is None:
            problems.append(f"no {label} run")
            continue
        problems += release_readiness.unsuccessful(f"{label} run", run.conclusion)
        if run.commit != candidate:
            problems.append(
                f"{label} run ran on {run.commit[:12]}, not candidate {candidate[:12]}"
            )
    docker = runs["docker_publish_run"]
    if docker is not None and docker.conclusion == "success":
        if demo is False:
            problems.append(
                f"no {release_publication.DEMO_JOB} job in the Publish Docker image run"
            )
        else:
            problems += release_readiness.unsuccessful(
                f"{release_publication.DEMO_JOB} job", None if demo is None else str(demo)
            )
    if problems:
        return ValidationDecision("fail", "failure", candidate, "; ".join(problems))
    return ValidationDecision(
        "pass",
        "success",
        candidate,
        f"all three validation runs succeeded on candidate {candidate[:12]}",
    )
