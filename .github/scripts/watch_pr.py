#!/usr/bin/env python3
"""Read-only, deadline-bounded CI and Mergify queue watcher."""

from __future__ import annotations

import argparse
import json
import os
import re
import signal
import subprocess
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from enum import StrEnum
from typing import Any, Protocol
from urllib.parse import quote

from booley.core.boundary import (
    BoundaryError,
    as_str,
    require_dict,
    require_int,
    require_list,
    require_str_value,
)

MAX_LINKS = 8
MAX_LINK_LENGTH = 256
MAX_REPO_LENGTH = 256
MAX_HEAD_LENGTH = 64
MAX_OUTPUT_LINE_LENGTH = 16_384
MAX_PR_NUMBER = 2_147_483_647
MAX_TIMEOUT_SECONDS = 31 * 24 * 60 * 60
MAX_PRODUCER_REGISTRATION_GRACE_SECONDS = 60 * 60
QUEUE_POLL_SECONDS = 10 * 60
CI_POLL_SECONDS = 60
RETRY_DELAYS = (1, 2)
CONTROL_COMMAND = re.compile(r"(?im)^\s*@mergifyio\s+(queue\b|dequeue\b)")
TRANSIENT_ERROR = re.compile(
    r"(?:timed out|timeout|temporar|connection|network|502|503|504)", re.I
)
IMMEDIATE_ERROR = re.compile(
    r"(?:auth|permission|forbidden|unauthor|invalid|unknown field|schema)", re.I
)
# Mergify labels configured in .mergify.yml. On a requeue Mergify adds the
# active labels before it removes the prior attempt's dequeued label, and for a
# few seconds after the queue command it still shows only that stale label.
DEQUEUED_LABEL = "dequeued"
ACTIVE_QUEUE_LABELS = frozenset({"queued", "merge-queue-checking"})
# Mergify's queue status. It also posts "Mergify Merge Protections", whose
# result says nothing about the queue.
MERGE_QUEUE_CHECK = "Mergify Merge Queue"
# How long a dequeued label older than the newest queue command is tolerated
# before the watcher concludes Mergify never acted on that command.
STALE_DEQUEUE_GRACE_SECONDS = QUEUE_POLL_SECONDS
# gh prints "no checks reported on the '<branch>' branch" for a plain read and
# "no required checks reported on ..." under --required (checked against gh
# 2.96.0). Both mean no check has registered yet, not a read failure.
NO_CHECKS_REPORTED = re.compile(r"^no (?:required )?checks reported on .+ branch$", re.I)
NONTERMINAL_PRODUCER_STATUSES = {
    "action_required",
    "in_progress",
    "pending",
    "queued",
    "requested",
    "waiting",
}
PRODUCER_STATUSES = NONTERMINAL_PRODUCER_STATUSES | {
    "cancelled",
    "completed",
    "failure",
    "neutral",
    "skipped",
    "stale",
    "startup_failure",
    "success",
    "timed_out",
}


class WatchError(RuntimeError):
    """An observation could not be obtained or validated."""


class CancelledWatchError(WatchError):
    """The caller requested cancellation."""


class Transport(Protocol):
    query_count: int

    def ci_snapshot(self, repo: str, pr: int, deadline: float) -> Snapshot: ...

    def queue_snapshot(self, repo: str, pr: int, deadline: float) -> Snapshot: ...


@dataclass(frozen=True)
class Check:
    name: str
    bucket: str
    state: str
    link: str | None = None
    head_sha: str | None = None
    attempt: int | None = None
    started_at: str | None = None
    workflow: str | None = None


@dataclass(frozen=True)
class Comment:
    identifier: str
    body: str
    author: str | None = None
    created_at: datetime | None = None


@dataclass(frozen=True)
class ProducerRun:
    workflow: str
    event: str
    status: str
    conclusion: str | None
    head_sha: str
    attempt: int
    created_at: str
    database_id: int
    url: str


REQUIRED_CHECK_PRODUCERS: dict[str, tuple[str, str]] = {
    "ci-required": ("Tests", "pull_request"),
    "confidential-content": ("Confidential content", "pull_request_target"),
}


@dataclass(frozen=True)
class Snapshot:
    url: str
    state: str
    merged_at: str | None
    head_sha: str | None
    labels: frozenset[str] = frozenset()
    checks: tuple[Check, ...] = ()
    required_check_names: frozenset[str] = frozenset()
    mergify_state: str | None = None
    comments: tuple[Comment, ...] = ()
    producer_runs: tuple[ProducerRun, ...] = ()
    # When the current dequeued label was applied; read only for a lone label.
    dequeued_at: datetime | None = None


class Outcome(StrEnum):
    PENDING = "pending"
    CI_PASSED = "ci_passed"
    MERGED = "merged"
    TIMEOUT = "timeout"
    CANCELLED = "cancelled"
    HEAD_CHANGED = "head_changed"
    CLOSED = "closed"
    CHECK_FAILED = "check_failed"
    REQUIRED_CHECKS_MISSING = "required_checks_missing"
    QUEUE_FAILED = "queue_failed"
    DEQUEUED = "dequeued"
    COMPETING_CONTROL = "competing_control"
    OBSERVATION_ERROR = "observation_error"


@dataclass(frozen=True)
class Decision:
    outcome: Outcome
    links: tuple[str, ...] = ()
    missing_checks: tuple[str, ...] = ()

    @property
    def terminal(self) -> bool:
        return self.outcome is not Outcome.PENDING


@dataclass
class QueueMemory:
    baseline_comment_ids: set[str] | None = None
    # Monotonic time of the first observation of a stale dequeued label.
    stale_dequeue_since: float | None = None


@dataclass(frozen=True)
class WatchResult:
    outcome: Outcome
    url: str
    observed_head: str | None
    elapsed_seconds: int
    query_count: int
    links: tuple[str, ...]
    missing_checks: tuple[str, ...] = ()


def _redact_error(text: str) -> str:
    """Keep subprocess diagnostics generic and bounded."""
    compact = " ".join(text.split())
    return compact[:240] or "gh read failed"


def _is_transient(text: str) -> bool:
    return bool(TRANSIENT_ERROR.search(text)) and not IMMEDIATE_ERROR.search(text)


def _empty_json_response(
    returncode: int, stderr: str, *, empty_exit_codes: frozenset[int]
) -> list[Any]:
    message = _redact_error(stderr)
    expected_empty = not stderr.strip() or NO_CHECKS_REPORTED.fullmatch(message)
    if returncode in empty_exit_codes and expected_empty:
        return []
    if _is_transient(message):
        raise ConnectionError(message)
    if stderr.strip():
        raise WatchError("gh read failed")
    raise WatchError("gh returned empty JSON")


def _opt_str(value: Any, field: str) -> str | None:
    if value is None or value == "":
        return None
    return require_str_value(value, field=field)


def _opt_int(value: Any, field: str) -> int | None:
    return None if value is None else require_int(value, field=field)


def _instant(value: Any, field_name: str) -> datetime:
    """Parse a GitHub RFC 3339 timestamp into an aware datetime."""
    text = require_str_value(value, field=field_name)
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as error:
        raise WatchError(f"invalid {field_name} value") from error
    if parsed.tzinfo is None:
        raise WatchError(f"invalid {field_name} value")
    return parsed


def _flatten_pages(value: Any, field_name: str) -> list[Any]:
    """Flatten either a normal or gh --paginate --slurp list response."""
    pages = require_list(value, field=field_name)
    try:
        return [entry for page in pages for entry in require_list(page, field=field_name)]
    except BoundaryError:
        return pages


def _parse_check(raw: Any, field_name: str) -> Check:
    entry = require_dict(raw, field=field_name)
    return Check(
        name=require_str_value(entry.get("name"), field=f"{field_name}.name"),
        bucket=require_str_value(entry.get("bucket"), field=f"{field_name}.bucket").lower(),
        state=require_str_value(entry.get("state"), field=f"{field_name}.state").lower(),
        link=_opt_str(entry.get("link"), f"{field_name}.link"),
        head_sha=_opt_str(entry.get("headSha", entry.get("head_sha")), f"{field_name}.headSha"),
        attempt=_opt_int(entry.get("attempt"), f"{field_name}.attempt"),
        started_at=_opt_str(entry.get("startedAt"), f"{field_name}.startedAt"),
        workflow=_opt_str(entry.get("workflow"), f"{field_name}.workflow"),
    )


def _parse_checks(checks: Any) -> tuple[Check, ...]:
    return tuple(
        _parse_check(item, f"checks[{index}]")
        for index, item in enumerate(require_list(checks, field="required checks"))
    )


def _parse_comments(value: Any) -> tuple[Comment, ...]:
    comments: list[Comment] = []
    for index, raw in enumerate(_flatten_pages(value, "comments")):
        entry = require_dict(raw, field=f"comments[{index}]")
        identifier = entry.get("id")
        comment_id = as_str(identifier) or str(
            require_int(identifier, field=f"comments[{index}].id")
        )
        body = require_str_value(entry.get("body"), field=f"comments[{index}].body")
        author_value = entry.get("user", entry.get("author"))
        author = (
            require_str_value(
                require_dict(author_value, field=f"comments[{index}].author").get("login"),
                field=f"comments[{index}].author.login",
            )
            if author_value is not None
            else None
        )
        created_raw = entry.get("created_at", entry.get("createdAt"))
        created_at = (
            _instant(created_raw, f"comments[{index}].created_at")
            if created_raw is not None
            else None
        )
        comments.append(Comment(comment_id, body, author, created_at))
    return tuple(comments)


def _parse_dequeued_at(value: Any) -> datetime | None:
    """Return when the dequeued label was most recently applied, if ever."""
    latest: datetime | None = None
    for index, raw in enumerate(_flatten_pages(value, "issue events")):
        entry = require_dict(raw, field=f"issue events[{index}]")
        if entry.get("event") != "labeled":
            continue
        label = require_dict(entry.get("label"), field=f"issue events[{index}].label")
        name = require_str_value(label.get("name"), field=f"issue events[{index}].label.name")
        if name.lower() != DEQUEUED_LABEL:
            continue
        applied = _instant(entry.get("created_at"), f"issue events[{index}].created_at")
        latest = applied if latest is None else max(latest, applied)
    return latest


def _parse_rollup(value: Any) -> str | None:
    """Return the lowercase state of Mergify's merge queue check, if present."""
    mergify_state: str | None = None
    for index, raw in enumerate(require_list(value, field="statusCheckRollup")):
        entry = require_dict(raw, field=f"statusCheckRollup[{index}]")
        if entry.get("name", entry.get("context")) != MERGE_QUEUE_CHECK:
            continue
        state = as_str(entry.get("state")) or as_str(entry.get("conclusion"))
        if state is not None:
            mergify_state = state.lower()
    return mergify_state


def _parse_required_check_names(value: Any) -> frozenset[str]:
    names: set[str] = set()
    for index, raw in enumerate(require_list(value, field="branch rules")):
        rule = require_dict(raw, field=f"branch rules[{index}]")
        if (
            require_str_value(rule.get("type"), field=f"branch rules[{index}].type")
            != "required_status_checks"
        ):
            continue
        parameters = require_dict(
            rule.get("parameters"), field=f"branch rules[{index}].parameters"
        )
        checks = require_list(
            parameters.get("required_status_checks"),
            field=f"branch rules[{index}].required_status_checks",
        )
        for check_index, check_raw in enumerate(checks):
            check = require_dict(check_raw, field=f"required_status_checks[{check_index}]")
            names.add(
                require_str_value(
                    check.get("context"), field=f"required_status_checks[{check_index}].context"
                )
            )
    return frozenset(names)


def _parse_producer_runs(value: Any) -> tuple[ProducerRun, ...]:
    runs: list[ProducerRun] = []
    for index, raw in enumerate(require_list(value, field="workflow runs")):
        entry = require_dict(raw, field=f"workflow runs[{index}]")
        conclusion = _opt_str(entry.get("conclusion"), f"workflow runs[{index}].conclusion")
        status = require_str_value(
            entry.get("status"), field=f"workflow runs[{index}].status"
        ).lower()
        if status not in PRODUCER_STATUSES:
            raise WatchError(f"invalid workflow runs[{index}].status value")
        runs.append(
            ProducerRun(
                workflow=require_str_value(
                    entry.get("workflowName"), field=f"workflow runs[{index}].workflowName"
                ),
                event=require_str_value(entry.get("event"), field=f"workflow runs[{index}].event"),
                status=status,
                conclusion=conclusion.lower() if conclusion else None,
                head_sha=require_str_value(
                    entry.get("headSha"), field=f"workflow runs[{index}].headSha"
                ),
                attempt=require_int(entry.get("attempt"), field=f"workflow runs[{index}].attempt"),
                created_at=require_str_value(
                    entry.get("createdAt"), field=f"workflow runs[{index}].createdAt"
                ),
                database_id=require_int(
                    entry.get("databaseId"), field=f"workflow runs[{index}].databaseId"
                ),
                url=require_str_value(entry.get("url"), field=f"workflow runs[{index}].url"),
            )
        )
    return tuple(runs)


def _snapshot_from_json(
    pull: Any,
    checks: tuple[Check, ...],
    comments: Any = (),
    *,
    require_comments: bool = False,
    required_check_names: frozenset[str] = frozenset(),
    producer_runs: tuple[ProducerRun, ...] = (),
) -> Snapshot:
    pr = require_dict(pull, field="pull request")
    labels = frozenset(
        require_str_value(
            require_dict(raw, field=f"labels[{index}]").get("name"), field=f"labels[{index}].name"
        ).lower()
        for index, raw in enumerate(require_list(pr.get("labels", []), field="labels"))
    )
    return Snapshot(
        url=require_str_value(pr.get("url"), field="pull request.url"),
        state=require_str_value(pr.get("state"), field="pull request.state").lower(),
        merged_at=_opt_str(pr.get("mergedAt"), "pull request.mergedAt"),
        head_sha=_opt_str(pr.get("headRefOid"), "pull request.headRefOid"),
        labels=labels,
        checks=checks,
        required_check_names=required_check_names,
        mergify_state=_parse_rollup(pr.get("statusCheckRollup", [])),
        comments=_parse_comments(comments) if require_comments else (),
        producer_runs=producer_runs,
    )


class GhTransport:
    """Bounded read-only adapter for the GitHub CLI."""

    def __init__(
        self,
        *,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        executable: str = "gh",
    ) -> None:
        self._monotonic = monotonic
        self._sleep = sleep
        self._executable = executable
        self._active: subprocess.Popen[str] | None = None
        self.query_count = 0
        self.cancelled = False

    def cancel(self) -> None:
        self.cancelled = True
        process = self._active
        if process is not None and process.poll() is None:
            try:
                if os.name == "nt":
                    process.terminate()
                else:
                    os.killpg(process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass

    def _run(
        self,
        args: Sequence[str],
        remaining: float,
        *,
        accepted: set[int],
        empty_exit_codes: frozenset[int] = frozenset(),
    ) -> Any:
        if self.cancelled:
            raise CancelledWatchError("cancelled")
        if remaining <= 0:
            raise TimeoutError("deadline expired")
        self.query_count += 1
        process: subprocess.Popen[str] | None = None
        try:
            process = subprocess.Popen(
                [self._executable, *args],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=os.name != "nt",
            )
            self._active = process
            stdout, stderr = process.communicate(timeout=max(0.01, remaining))
        except subprocess.TimeoutExpired as error:
            self.cancel()
            raise TimeoutError("gh read exceeded deadline") from error
        except OSError as error:
            raise WatchError("could not start gh") from error
        finally:
            self._active = None
        assert process is not None
        if self.cancelled:
            raise CancelledWatchError("cancelled")
        if process.returncode not in accepted:
            message = _redact_error(stderr)
            if _is_transient(message):
                raise ConnectionError(message)
            raise WatchError("gh read failed")
        if not stdout.strip():
            return _empty_json_response(
                process.returncode, stderr, empty_exit_codes=empty_exit_codes
            )
        try:
            return json.loads(stdout)
        except json.JSONDecodeError as error:
            raise WatchError("gh returned invalid JSON") from error

    def _read(
        self,
        args: Sequence[str],
        deadline: float,
        *,
        accepted: set[int] | None = None,
        empty_exit_codes: frozenset[int] = frozenset(),
    ) -> Any:
        if accepted is None:
            accepted = {0}
        last_error: Exception | None = None
        for attempt in range(3):
            if self.cancelled:
                raise CancelledWatchError("cancelled")
            remaining = deadline - self._monotonic()
            try:
                return self._run(
                    args, remaining, accepted=accepted, empty_exit_codes=empty_exit_codes
                )
            except ConnectionError as error:
                last_error = error
                if attempt == 2:
                    break
                delay = RETRY_DELAYS[attempt]
                if deadline - self._monotonic() <= delay:
                    break
                self._sleep(delay)
        if last_error is not None:
            raise WatchError("transient gh read failed after three attempts") from last_error
        raise WatchError("gh read failed")

    def _pull(self, repo: str, pr: int, deadline: float) -> Any:
        fields = "state,mergedAt,headRefOid,baseRefName,url,labels,statusCheckRollup"
        return self._read(["pr", "view", str(pr), "--repo", repo, "--json", fields], deadline)

    def _checks(self, repo: str, pr: int, deadline: float) -> Any:
        fields = "name,state,bucket,link,startedAt,completedAt,workflow"
        return self._read(
            ["pr", "checks", str(pr), "--repo", repo, "--required", "--json", fields],
            deadline,
            accepted={0, 1, 8},
            empty_exit_codes=frozenset({1, 8}),
        )

    def ci_snapshot(self, repo: str, pr: int, deadline: float) -> Snapshot:
        try:
            return self._ci_snapshot(repo, pr, deadline)
        except BoundaryError as error:
            raise WatchError(str(error)) from error

    def _ci_snapshot(self, repo: str, pr: int, deadline: float) -> Snapshot:
        first = require_dict(self._pull(repo, pr, deadline), field="pull request")
        if str(first.get("state", "")).lower() == "closed":
            return _snapshot_from_json(first, ())
        first_head = _opt_str(first.get("headRefOid"), "pull request.headRefOid")
        if first_head is None:
            raise WatchError("open pull request has no head SHA")
        base_branch = require_str_value(first.get("baseRefName"), field="pull request.baseRefName")
        rules_path = f"repos/{repo}/rules/branches/{quote(base_branch, safe='')}"
        required = _parse_required_check_names(self._read(["api", rules_path], deadline))
        parsed_checks = _parse_checks(self._checks(repo, pr, deadline))
        observed = {check.name for check in _latest_checks(parsed_checks, first_head)}
        producer_runs: tuple[ProducerRun, ...] = ()
        if not required.issubset(observed):
            run_fields = (
                "databaseId,workflowName,event,status,conclusion,headSha,attempt,createdAt,url"
            )
            runs_raw = self._read(
                [
                    "run",
                    "list",
                    "--repo",
                    repo,
                    "--commit",
                    first_head,
                    "--limit",
                    "100",
                    "--json",
                    run_fields,
                ],
                deadline,
            )
            producer_runs = _parse_producer_runs(runs_raw)
            parsed_checks = _parse_checks(self._checks(repo, pr, deadline))
        final = require_dict(self._pull(repo, pr, deadline), field="pull request")
        final_head = _opt_str(final.get("headRefOid"), "pull request.headRefOid")
        if first_head != final_head:
            first_url = require_str_value(first.get("url"), field="pull request.url")
            raise HeadChangedError(first_head, final_head, first_url)
        return _snapshot_from_json(
            final, parsed_checks, required_check_names=required, producer_runs=producer_runs
        )

    def queue_snapshot(self, repo: str, pr: int, deadline: float) -> Snapshot:
        try:
            pull = self._pull(repo, pr, deadline)
            checks = _parse_checks(self._checks(repo, pr, deadline))
            comments_path = f"repos/{repo}/issues/{pr}/comments?per_page=100"
            comments = self._read(["api", "--paginate", "--slurp", comments_path], deadline)
            snapshot = _snapshot_from_json(pull, checks, comments, require_comments=True)
            if _lone_dequeued_label(snapshot):
                # Only this state needs the label's age, so ordinary polls stay cheap.
                events_path = f"repos/{repo}/issues/{pr}/events?per_page=100"
                events = self._read(["api", "--paginate", "--slurp", events_path], deadline)
                snapshot = replace(snapshot, dequeued_at=_parse_dequeued_at(events))
            return snapshot
        except BoundaryError as error:
            raise WatchError(str(error)) from error


class HeadChangedError(WatchError):
    """The CI observation crossed a fixed-head change."""

    def __init__(self, old: str | None, new: str | None, url: str) -> None:
        super().__init__("head changed")
        self.old = old
        self.new = new
        self.url = url


def _latest_checks(checks: Iterable[Check], current_head: str | None) -> tuple[Check, ...]:
    grouped: dict[tuple[str | None, str], list[Check]] = {}
    for check in checks:
        if check.head_sha is not None and check.head_sha != current_head:
            continue
        grouped.setdefault((check.workflow, check.name), []).append(check)
    latest: list[Check] = []
    for identity, entries in grouped.items():
        if len(entries) == 1:
            latest.append(entries[0])
            continue
        if identity[0] is None:
            raise WatchError(f"ambiguous required check identity for {identity[1]}")
        with_start = [entry for entry in entries if entry.started_at is not None]
        if len(with_start) == len(entries):
            latest.append(
                max(with_start, key=lambda entry: (entry.started_at or "", entry.attempt or -1))
            )
            continue
        with_attempt = [entry for entry in entries if entry.attempt is not None]
        if len(with_attempt) == len(entries):
            latest.append(max(with_attempt, key=lambda entry: entry.attempt or 0))
            continue
        workflow, name = identity
        raise WatchError(f"ambiguous attempts for required check {workflow or '<status>'}/{name}")
    return tuple(latest)


def _bounded_links(links: Iterable[str]) -> tuple[str, ...]:
    result: list[str] = []
    for link in links:
        if isinstance(link, str) and link.startswith(("https://", "http://")):
            short = link[:MAX_LINK_LENGTH]
            if short not in result:
                result.append(short)
        if len(result) == MAX_LINKS:
            break
    return tuple(result)


def classify_ci(snapshot: Snapshot, expected_head: str) -> Decision:
    """Classify one fixed-head CI snapshot without I/O or wall-clock reads."""
    if snapshot.head_sha != expected_head:
        return Decision(Outcome.HEAD_CHANGED)
    if snapshot.state == "closed":
        return Decision(Outcome.CLOSED)
    if not snapshot.required_check_names:
        raise WatchError("no required checks were returned by branch rules")
    current = _latest_checks(snapshot.checks, expected_head)
    failures = tuple(check for check in current if check.bucket in {"fail", "cancel"})
    if failures:
        return Decision(
            Outcome.CHECK_FAILED, _bounded_links(check.link for check in failures if check.link)
        )
    observed_names = {check.name for check in current}
    if not current or not snapshot.required_check_names.issubset(observed_names):
        return Decision(Outcome.PENDING)
    if all(check.bucket == "pass" for check in current):
        return Decision(
            Outcome.CI_PASSED, _bounded_links(check.link for check in current if check.link)
        )
    return Decision(Outcome.PENDING)


def _latest_producer_run(
    runs: Iterable[ProducerRun], *, expected_head: str, workflow: str, event: str
) -> ProducerRun | None:
    matching = [
        run
        for run in runs
        if run.head_sha == expected_head and run.workflow == workflow and run.event == event
    ]
    if not matching:
        return None
    return max(matching, key=lambda run: (run.created_at, run.attempt, run.database_id))


def _producer_is_nonterminal(run: ProducerRun) -> bool:
    return run.status in NONTERMINAL_PRODUCER_STATUSES or run.conclusion == "action_required"


def classify_missing_producers(
    snapshot: Snapshot,
    expected_head: str,
    unregistered_since: dict[str, float],
    *,
    now: float,
    registration_grace_seconds: int,
) -> Decision:
    """Distinguish late check registration from a workflow that never published it."""
    if not snapshot.required_check_names:
        raise WatchError("no required checks were returned by branch rules")
    current = _latest_checks(snapshot.checks, expected_head)
    missing = snapshot.required_check_names - {check.name for check in current}
    for name in tuple(unregistered_since):
        if name not in missing:
            del unregistered_since[name]

    terminal: list[str] = []
    links: list[str] = []
    for name in sorted(missing):
        producer = REQUIRED_CHECK_PRODUCERS.get(name)
        if producer is None:
            raise WatchError(f"no producer mapping for required check {name}")
        workflow, event = producer
        run = _latest_producer_run(
            snapshot.producer_runs, expected_head=expected_head, workflow=workflow, event=event
        )
        if run is not None:
            unregistered_since.pop(name, None)
            if not _producer_is_nonterminal(run):
                terminal.append(name)
                links.append(run.url)
            continue
        first_missing = unregistered_since.setdefault(name, now)
        if now - first_missing >= registration_grace_seconds:
            terminal.append(name)

    if terminal:
        return Decision(
            Outcome.REQUIRED_CHECKS_MISSING,
            links=_bounded_links(links),
            missing_checks=tuple(terminal),
        )
    return Decision(Outcome.PENDING)


def _control_comments(comments: Iterable[Comment]) -> tuple[Comment, ...]:
    return tuple(
        comment for comment in comments if comment.author and CONTROL_COMMAND.search(comment.body)
    )


def _lone_dequeued_label(snapshot: Snapshot) -> bool:
    """A dequeued label beside an active label is a requeue leftover, never terminal."""
    return DEQUEUED_LABEL in snapshot.labels and not snapshot.labels & ACTIVE_QUEUE_LABELS


def _dequeued_label_predates_queue_command(
    snapshot: Snapshot, controls: Sequence[Comment]
) -> bool:
    """Whether the dequeued label was applied before the newest control, a queue command.

    GitHub lists issue comments in ascending order, so the last control is the
    newest. Missing timestamps fail toward reporting the dequeue.
    """
    if not controls or snapshot.dequeued_at is None:
        return False
    newest = controls[-1]
    last_command = CONTROL_COMMAND.findall(newest.body)[-1].lower()
    if last_command != "queue" or newest.created_at is None:
        return False
    return snapshot.dequeued_at < newest.created_at


def _is_dequeued(
    snapshot: Snapshot, controls: Sequence[Comment], memory: QueueMemory, now: float
) -> bool:
    """Report a dequeue unless the label is a bounded-age leftover of a requeue."""
    if not _lone_dequeued_label(snapshot):
        memory.stale_dequeue_since = None
        return False
    if not _dequeued_label_predates_queue_command(snapshot, controls):
        return True
    if memory.stale_dequeue_since is None:
        memory.stale_dequeue_since = now
    return now - memory.stale_dequeue_since >= STALE_DEQUEUE_GRACE_SECONDS


def classify_queue(snapshot: Snapshot, memory: QueueMemory, *, now: float) -> Decision:
    """Classify queue state, preserving uncertainty until the next observation."""
    controls = _control_comments(snapshot.comments)
    baseline = memory.baseline_comment_ids or set()
    if any(item.identifier not in baseline for item in controls):
        return Decision(Outcome.COMPETING_CONTROL)
    if snapshot.merged_at or snapshot.state == "closed":
        return Decision(Outcome.MERGED if snapshot.merged_at else Outcome.CLOSED)
    if _is_dequeued(snapshot, controls, memory, now):
        return Decision(Outcome.DEQUEUED)
    current = _latest_checks(snapshot.checks, snapshot.head_sha)
    failures = tuple(check for check in current if check.bucket in {"fail", "cancel"})
    if failures:
        return Decision(
            Outcome.CHECK_FAILED, _bounded_links(check.link for check in failures if check.link)
        )
    if snapshot.mergify_state in {"failure", "error", "cancelled", "cancel"}:
        return Decision(Outcome.QUEUE_FAILED)
    return Decision(Outcome.PENDING)


def _startup(mode: str, repo: str, pr: int, timeout: int) -> None:
    line = f"watch_pr: started mode={mode} repo={repo} pr={pr} timeout_seconds={timeout}"
    assert len(line) <= MAX_OUTPUT_LINE_LENGTH
    print(line, flush=True)


def _bounded_text(value: str | None, limit: int) -> str | None:
    return value[:limit] if value is not None else None


def _summary(result: WatchResult) -> str:
    payload = {
        "outcome": result.outcome,
        "pr_url": _bounded_text(result.url, MAX_LINK_LENGTH),
        "observed_head": _bounded_text(result.observed_head, MAX_HEAD_LENGTH),
        "elapsed_seconds": result.elapsed_seconds,
        "query_count": result.query_count,
        "links": list(_bounded_links(result.links)),
        "missing_checks": list(result.missing_checks),
    }
    summary = json.dumps(payload, separators=(",", ":"))
    assert len(summary) <= MAX_OUTPUT_LINE_LENGTH
    return summary


def _build_result(
    outcome: Outcome,
    snapshot: Snapshot | None,
    started: float,
    monotonic: Callable[[], float],
    query_count: int,
    *,
    links: tuple[str, ...] = (),
    missing_checks: tuple[str, ...] = (),
) -> WatchResult:
    return WatchResult(
        outcome,
        snapshot.url if snapshot else "",
        snapshot.head_sha if snapshot else None,
        max(0, int(monotonic() - started)),
        query_count,
        links,
        missing_checks,
    )


def _resolve_expected_head(expected_head: str, observed_head: str | None) -> str:
    """Expand an abbreviated or uppercase expected SHA to the PR head it prefixes.

    A prefix that does not match stays as given, so classification reports the
    head change.
    """
    expected = expected_head.lower()
    if observed_head is not None and observed_head.lower().startswith(expected):
        return observed_head
    return expected


def _watch_ci(
    transport: Transport,
    monotonic: Callable[[], float],
    sleep: Callable[[float], None],
    repo: str,
    pr: int,
    expected_head: str,
    deadline: float,
    started: float,
    producer_registration_grace_seconds: int,
) -> WatchResult:
    unregistered_since: dict[str, float] = {}
    snapshot: Snapshot | None = None
    while monotonic() < deadline:
        first_read = snapshot is None
        try:
            snapshot = transport.ci_snapshot(repo, pr, deadline)
        except HeadChangedError as error:
            return _build_result(
                Outcome.HEAD_CHANGED,
                Snapshot(error.url, "open", None, error.new),
                started,
                monotonic,
                transport.query_count,
            )
        if first_read:
            # Resolve once: later reads must match the full SHA exactly.
            expected_head = _resolve_expected_head(expected_head, snapshot.head_sha)
        decision = classify_ci(snapshot, expected_head)
        if not decision.terminal:
            decision = classify_missing_producers(
                snapshot,
                expected_head,
                unregistered_since,
                now=monotonic(),
                registration_grace_seconds=producer_registration_grace_seconds,
            )
        if decision.terminal:
            return _build_result(
                decision.outcome,
                snapshot,
                started,
                monotonic,
                transport.query_count,
                links=decision.links,
                missing_checks=decision.missing_checks,
            )
        sleep(min(CI_POLL_SECONDS, max(0, deadline - monotonic())))
    return _build_result(Outcome.TIMEOUT, snapshot, started, monotonic, transport.query_count)


def _watch_queue(
    transport: Transport,
    monotonic: Callable[[], float],
    sleep: Callable[[float], None],
    repo: str,
    pr: int,
    deadline: float,
    started: float,
) -> WatchResult:
    memory = QueueMemory()
    snapshot: Snapshot | None = None
    while monotonic() < deadline:
        snapshot = transport.queue_snapshot(repo, pr, deadline)
        if memory.baseline_comment_ids is None:
            memory.baseline_comment_ids = {
                comment.identifier for comment in _control_comments(snapshot.comments)
            }
        decision = classify_queue(snapshot, memory, now=monotonic())
        if decision.terminal:
            return _build_result(
                decision.outcome,
                snapshot,
                started,
                monotonic,
                transport.query_count,
                links=decision.links,
                missing_checks=decision.missing_checks,
            )
        sleep(min(QUEUE_POLL_SECONDS, max(0, deadline - monotonic())))
    return _build_result(Outcome.TIMEOUT, snapshot, started, monotonic, transport.query_count)


def watch(
    transport: Transport,
    *,
    mode: str,
    repo: str,
    pr: int,
    timeout_seconds: int,
    expected_head: str | None,
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    producer_registration_grace_seconds: int = 300,
) -> WatchResult:
    """Run one watcher with an overall monotonic deadline."""
    if timeout_seconds <= 0:
        raise ValueError("timeout_seconds must be positive")
    if mode == "ci" and not expected_head:
        raise ValueError("expected_head is required in ci mode")
    started = monotonic()
    deadline = started + timeout_seconds
    if mode == "ci":
        assert expected_head is not None
        return _watch_ci(
            transport,
            monotonic,
            sleep,
            repo,
            pr,
            expected_head,
            deadline,
            started,
            producer_registration_grace_seconds,
        )
    if mode == "queue":
        return _watch_queue(transport, monotonic, sleep, repo, pr, deadline, started)
    raise ValueError(f"unsupported mode: {mode}")


EXIT_CODES = {
    Outcome.PENDING: 2,
    Outcome.CI_PASSED: 0,
    Outcome.MERGED: 0,
    Outcome.TIMEOUT: 124,
    Outcome.HEAD_CHANGED: 1,
    Outcome.CLOSED: 1,
    Outcome.CHECK_FAILED: 1,
    Outcome.REQUIRED_CHECKS_MISSING: 1,
    Outcome.QUEUE_FAILED: 1,
    Outcome.DEQUEUED: 1,
    Outcome.COMPETING_CONTROL: 1,
    Outcome.OBSERVATION_ERROR: 2,
}


def _exit_code(outcome: Outcome, *, signal_number: int | None = None) -> int:
    if outcome is Outcome.CANCELLED:
        return 128 + signal_number if signal_number is not None else 130
    return EXIT_CODES[outcome]


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True, help="OWNER/REPO")
    parser.add_argument("--pr", required=True, type=int, help="pull request number")
    parser.add_argument(
        "--mode",
        required=True,
        choices=("ci", "queue"),
        help="ci: wait for every required check at --expected-head; "
        "queue: wait for Mergify to merge or dequeue the PR",
    )
    parser.add_argument(
        "--expected-head", help="PR head SHA, 7 to 64 hex digits; required in ci mode"
    )
    parser.add_argument(
        "--timeout-seconds", required=True, type=int, help="overall deadline, at most 31 days"
    )
    parser.add_argument(
        "--producer-registration-grace-seconds",
        type=int,
        default=300,
        help="ci mode: how long a required check may lack a producer run before "
        "required_checks_missing (default: %(default)s, at most one hour and --timeout-seconds)",
    )
    return parser


def _validate_args(args: argparse.Namespace) -> None:
    if (
        len(args.repo) > MAX_REPO_LENGTH
        or "/" not in args.repo
        or any(not part for part in args.repo.split("/", 1))
    ):
        raise ValueError("--repo must be OWNER/REPO")
    if not 0 < args.pr <= MAX_PR_NUMBER:
        raise ValueError(f"--pr must be between 1 and {MAX_PR_NUMBER}")
    if not 0 < args.timeout_seconds <= MAX_TIMEOUT_SECONDS:
        raise ValueError(f"--timeout-seconds must be between 1 and {MAX_TIMEOUT_SECONDS}")
    if args.mode == "ci" and (
        not args.expected_head or not re.fullmatch(r"[0-9a-fA-F]{7,64}", args.expected_head)
    ):
        raise ValueError("--expected-head must be a hexadecimal commit SHA in ci mode")
    if args.mode == "ci" and not (
        0
        < args.producer_registration_grace_seconds
        <= min(MAX_PRODUCER_REGISTRATION_GRACE_SECONDS, args.timeout_seconds)
    ):
        raise ValueError(
            "--producer-registration-grace-seconds must be positive, no greater than "
            "the CI timeout, and at most one hour"
        )


def main(argv: Sequence[str] | None = None) -> int:
    parser = _parser()
    try:
        args = parser.parse_args(argv)
        _validate_args(args)
    except ValueError as error:
        parser.error(str(error))
    transport = GhTransport()
    cancelled_by: int | None = None
    started = time.monotonic()

    def cancel(_signum: int, _frame: Any) -> None:
        nonlocal cancelled_by
        cancelled_by = _signum
        transport.cancel()
        raise CancelledWatchError("cancelled")

    signal.signal(signal.SIGINT, cancel)
    signal.signal(signal.SIGTERM, cancel)
    try:
        _startup(args.mode, args.repo, args.pr, args.timeout_seconds)
        result = watch(
            transport,
            mode=args.mode,
            repo=args.repo,
            pr=args.pr,
            timeout_seconds=args.timeout_seconds,
            expected_head=args.expected_head,
            producer_registration_grace_seconds=args.producer_registration_grace_seconds,
        )
    except CancelledWatchError:
        result = _build_result(
            Outcome.CANCELLED, None, started, time.monotonic, transport.query_count
        )
    except TimeoutError:
        result = _build_result(
            Outcome.TIMEOUT, None, started, time.monotonic, transport.query_count
        )
    except WatchError:
        result = _build_result(
            Outcome.OBSERVATION_ERROR, None, started, time.monotonic, transport.query_count
        )
    print(_summary(result), flush=True)
    return _exit_code(result.outcome, signal_number=cancelled_by)


if __name__ == "__main__":
    raise SystemExit(main())
