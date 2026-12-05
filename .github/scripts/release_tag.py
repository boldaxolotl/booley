"""Decide, from a recorded evidence record, whether a release pull request may be tagged.

The record is a JSON object with the keys of ``_Record``. ``reviews`` are in GitHub's
chronological order and ``commits`` are the release branch's own. ``head_repository`` (a
deleted fork), a review's ``user`` and ``commit``, and a commit's ``author`` are null when
GitHub gives none. Nothing here reads a file, the clock or the network.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import NamedTuple

import release_demo
import release_readiness
from release_readiness import COMMIT, PREFIX, ReadinessError, matching, record_fields

from booley.core.boundary import (
    BoundaryError,
    require_bool_value,
    require_list,
    require_positive_int,
    require_str_value,
)
from booley.runtime.changelog import StableVersion

RELEASE_APP = "booley-release[bot]"
MERGIFY = "mergify[bot]"
# The commit status the candidate validation workflow writes on the candidate.
CANDIDATE_STATUS = "booley-release/candidate"
APPROVAL_STATUS = "booley-release/approval"
BRANCH_GUARD_STATUS = "booley-release/branch-guard"
STATUS_CONTEXTS = (CANDIDATE_STATUS, APPROVAL_STATUS, BRANCH_GUARD_STATUS)
REQUIRED_CHECKS = ("ci-required", "confidential-content")
_MERGIFY_COMMITTERS = (MERGIFY, "web-flow")
BRANCH_EVENTS = (
    "head_ref_force_pushed",
    "head_ref_deleted",
    "head_ref_restored",
    "base_ref_changed",
)
# A login, repository or branch is printed in a reason, so it must not break a line.
NAME = re.compile(r"\S+")
REVIEW_STATE = re.compile("APPROVED|CHANGES_REQUESTED|COMMENTED|DISMISSED|PENDING")
ASSOCIATION = re.compile(
    "COLLABORATOR|CONTRIBUTOR|FIRST_TIMER|FIRST_TIME_CONTRIBUTOR|MANNEQUIN|MEMBER|NONE|OWNER"
)
STATUS_STATE = re.compile("error|failure|pending|success")
# As on GitHub, a comment (each reply in a review thread is one) keeps an approval.
_DECIDING = ("APPROVED", "CHANGES_REQUESTED", "DISMISSED")
# Anyone can review a public repository, and a renamed account frees its login.
_ASSOCIATED = ("OWNER", "MEMBER", "COLLABORATOR")


class Review(NamedTuple):
    user: str | None
    association: str
    state: str
    commit: str | None


class Commit(NamedTuple):
    commit: str
    author: str | None
    subject: str


class _Record(NamedTuple):
    version: StableVersion
    pull_request: int
    merged: bool
    author: str
    head_repository: str | None
    head_branch: str
    reviews: list[Review]
    commits: list[Commit]
    candidate: str | None
    candidate_status: str | None
    candidate_in_main: bool
    collisions: list[str]


class TagDecision(NamedTuple):
    """``proceed`` with the commit to tag, or ``refuse`` with every failing precondition."""

    outcome: str
    version: StableVersion
    tag_target: str
    reason: str

    def lines(self) -> list[str]:
        """Return the ``key=value`` lines a workflow step reads."""
        return [
            f"outcome={self.outcome}",
            f"version={self.version}",
            f"tag_target={self.tag_target}",
            f"reason={self.reason}",
        ]


def find_candidate(commits: Sequence[Commit], version: StableVersion) -> str | None:
    """Return the release App's one release commit, or None when there is not exactly one."""
    subject = f"chore: release {version}"
    found = [c.commit for c in commits if c.author == RELEASE_APP and c.subject == subject]
    return found[0] if len(found) == 1 else None


def _optional(value: object, name: str, pattern: re.Pattern[str]) -> str | None:
    return None if value is None else matching(value, name, pattern)


def read_review(value: object) -> Review:
    item = record_fields(value, "reviews[]", Review._fields)
    return Review(
        _optional(item["user"], "reviews[].user", NAME),
        matching(item["association"], "reviews[].association", ASSOCIATION),
        matching(item["state"], "reviews[].state", REVIEW_STATE),
        _optional(item["commit"], "reviews[].commit", COMMIT),
    )


def read_commit(value: object) -> Commit:
    item = record_fields(value, "commits[]", Commit._fields)
    subject = require_str_value(
        item["subject"], field=f"{PREFIX}commits[].subject", allow_empty=True
    )
    return Commit(
        matching(item["commit"], "commits[].commit", COMMIT),
        _optional(item["author"], "commits[].author", NAME),
        subject,
    )


def _read_record(record: object) -> _Record:
    item = record_fields(record, "", _Record._fields)
    version = release_readiness.version_field(item["version"], "version")
    commits = [read_commit(c) for c in require_list(item["commits"], field=f"{PREFIX}commits")]
    candidate = _optional(item["candidate"], "candidate", COMMIT)
    if candidate != find_candidate(commits, version):
        raise ReadinessError(f"{PREFIX}candidate is not the release commit its commits name")
    status = _optional(item["candidate_status"], "candidate_status", STATUS_STATE)
    in_main = item["candidate_in_main"]
    if candidate is None and (status, in_main) != (None, None):
        raise ReadinessError(f"{PREFIX}a status or ancestry is recorded without a candidate")
    return _Record(
        version,
        require_positive_int(item["pull_request"], field=f"{PREFIX}pull_request"),
        require_bool_value(item["merged"], field=f"{PREFIX}merged"),
        matching(item["author"], "author", NAME),
        _optional(item["head_repository"], "head_repository", NAME),
        matching(item["head_branch"], "head_branch", NAME),
        [read_review(r) for r in require_list(item["reviews"], field=f"{PREFIX}reviews")],
        commits,
        candidate,
        status,
        candidate is not None and require_bool_value(in_main, field=f"{PREFIX}candidate_in_main"),
        release_readiness.read_collisions(item["collisions"]),
    )


def _decidable(record: object) -> _Record:
    try:
        return _read_record(record)
    except BoundaryError as exc:
        raise ReadinessError(str(exc)) from exc


def _pull_request_reasons(record: _Record, *, require_merged: bool = True) -> list[str]:
    reasons: list[str] = []
    pull = f"pull request #{record.pull_request}"
    if require_merged and not record.merged:
        reasons.append(f"{pull} is not merged")
    if record.author != RELEASE_APP:
        reasons.append(f"{pull} was opened by {record.author}, not {RELEASE_APP}")
    repository = release_demo.BOOLEY_REPOSITORY
    # GitHub repository names ignore case.
    if (record.head_repository or "").casefold() != repository.casefold():
        head = record.head_repository or "a deleted fork"
        reasons.append(f"head repository is {head}, not {repository}")
    if record.head_branch != f"release/{record.version}":
        reasons.append(f"head branch is {record.head_branch}, not release/{record.version}")
    return reasons


def _approval_reasons(record: _Record, candidate: str, maintainer: str) -> list[str]:
    login = maintainer.casefold()
    deciding = [
        review
        for review in record.reviews
        if (review.user or "").casefold() == login and review.state in _DECIDING
    ]
    if not deciding:
        return [f"{maintainer} has not reviewed"]
    latest = deciding[-1]
    if latest.state != "APPROVED":
        return [f"{maintainer}'s latest review is {latest.state}, not an approval"]
    if latest.commit != candidate:
        approved = latest.commit[:12] if latest.commit else "a commit GitHub no longer has"
        return [f"{maintainer} approved {approved}, not the candidate {candidate[:12]}"]
    if latest.association not in _ASSOCIATED:
        return [
            f"{maintainer}'s approval comes from an account with association {latest.association}"
        ]
    return []


def _foreign_commits(record: _Record, candidate: str) -> list[str]:
    # The release App branches from ``main`` with the candidate first: the rest is after it.
    return [
        f"commit {c.commit[:12]} by {c.author or 'an author with no GitHub account'} "
        f"is not by {MERGIFY}"
        for c in record.commits
        if c.commit != candidate and c.author != MERGIFY
    ]


def _no_candidate(version: StableVersion) -> str:
    return f'no single release commit "chore: release {version}" by {RELEASE_APP}'


def _candidate_reasons(record: _Record, maintainer: str) -> list[str]:
    candidate = record.candidate
    if candidate is None:
        return [_no_candidate(record.version)]
    reasons = _approval_reasons(record, candidate, maintainer)
    if record.candidate_status != "success":
        state = record.candidate_status or "missing"
        reasons.append(f"candidate status {CANDIDATE_STATUS} is {state}")
    reasons += _foreign_commits(record, candidate)
    if not record.candidate_in_main:
        reasons.append(f"candidate {candidate[:12]} is not contained in main")
    return reasons


def decide(record: object, maintainer: str) -> TagDecision:
    """Validate *record* whole, then proceed only when every precondition holds."""
    if NAME.fullmatch(maintainer) is None:
        raise ReadinessError(f"the maintainer must be a GitHub login, got {maintainer!r}")
    evidence = _decidable(record)
    reasons = _pull_request_reasons(evidence) + _candidate_reasons(evidence, maintainer)
    if evidence.collisions:
        reasons.append(release_readiness.existing(evidence.version, evidence.collisions))
    if reasons or evidence.candidate is None:
        return TagDecision("refuse", evidence.version, "", "; ".join(reasons))
    reason = f"every precondition holds for candidate {evidence.candidate[:12]}"
    return TagDecision("proceed", evidence.version, evidence.candidate, reason)


def check_foreign(record: object) -> list[str]:
    """Return the ``key=value`` lines saying whether only Mergify added to the candidate."""
    evidence = _decidable(record)
    if evidence.candidate is None:
        foreign = [_no_candidate(evidence.version)]
    else:
        foreign = _foreign_commits(evidence, evidence.candidate)
    if foreign:
        return ["outcome=foreign", f"reason={'; '.join(foreign)}"]
    return ["outcome=clean", f"reason=every commit other than the candidate is by {MERGIFY}"]


class GuardCommit(NamedTuple):
    commit: str
    author: str | None
    committer: str | None
    verified: bool
    verification_reason: str
    subject: str


class BranchEvent(NamedTuple):
    event: str
    actor: str | None
    commit: str | None


class _GuardRecord(NamedTuple):
    open: bool
    tag: _Record
    draft: bool
    labels: list[str]
    guard_commits: list[GuardCommit]
    branch_guard_status: str | None
    required_checks: dict[str, str | None]
    branch_events: list[BranchEvent]
    event_commits: list[GuardCommit]


def _read_guard_commit(value: object, field: str) -> GuardCommit:
    item = record_fields(value, field, GuardCommit._fields)
    subject = require_str_value(
        item["subject"], field=f"{PREFIX}{field}.subject", allow_empty=True
    )
    return GuardCommit(
        matching(item["commit"], f"{field}.commit", COMMIT),
        _optional(item["author"], f"{field}.author", NAME),
        _optional(item["committer"], f"{field}.committer", NAME),
        require_bool_value(item["verified"], field=f"{PREFIX}{field}.verified"),
        matching(item["verification_reason"], f"{field}.verification_reason", NAME),
        subject,
    )


def _read_branch_event(value: object) -> BranchEvent:
    item = record_fields(value, "branch_events[]", BranchEvent._fields)
    event = require_str_value(item["event"], field=f"{PREFIX}branch_events[].event")
    if event not in BRANCH_EVENTS:
        raise ReadinessError(f"{PREFIX}unknown branch event {event!r}")
    return BranchEvent(
        event,
        _optional(item["actor"], "branch_events[].actor", NAME),
        _optional(item["commit"], "branch_events[].commit", COMMIT),
    )


def _read_required_checks(value: object) -> dict[str, str | None]:
    raw = record_fields(value, "required_checks", REQUIRED_CHECKS)
    return {
        name: _optional(raw[name], f"required_checks.{name}", release_readiness.CONCLUSION)
        for name in REQUIRED_CHECKS
    }


def _decidable_guard(record: object) -> _GuardRecord:
    try:
        item = record_fields(record, "", _GuardRecord._fields)
        is_open = require_bool_value(item["open"], field=f"{PREFIX}open")
        if not is_open:
            raise ReadinessError(f"{PREFIX}open must be true for a full guard record")
        labels = [
            require_str_value(lbl, field=f"{PREFIX}labels[]")
            for lbl in require_list(item["labels"], field=f"{PREFIX}labels")
        ]
        return _GuardRecord(
            is_open,
            _read_record(item["tag"]),
            require_bool_value(item["draft"], field=f"{PREFIX}draft"),
            labels,
            [
                _read_guard_commit(c, "guard_commits[]")
                for c in require_list(item["guard_commits"], field=f"{PREFIX}guard_commits")
            ],
            _optional(item["branch_guard_status"], "branch_guard_status", STATUS_STATE),
            _read_required_checks(item["required_checks"]),
            [
                _read_branch_event(e)
                for e in require_list(item["branch_events"], field=f"{PREFIX}branch_events")
            ],
            [
                _read_guard_commit(c, "event_commits[]")
                for c in require_list(item["event_commits"], field=f"{PREFIX}event_commits")
            ],
        )
    except BoundaryError as exc:
        raise ReadinessError(str(exc)) from exc


def _is_verified_mergify(commit: GuardCommit) -> bool:
    return (
        commit.author == MERGIFY
        and commit.committer in _MERGIFY_COMMITTERS
        and commit.verified
        and commit.verification_reason == "valid"
    )


def _tampering_reasons(
    guard: _GuardRecord, *, include_missing_candidate: bool = True
) -> list[str]:
    candidate = guard.tag.candidate
    reasons: list[str] = []
    if candidate is None:
        if include_missing_candidate:
            reasons.append(_no_candidate(guard.tag.version))
    else:
        for commit in (*guard.guard_commits, *guard.event_commits):
            if commit.commit != candidate and not _is_verified_mergify(commit):
                author = commit.author or "an author with no GitHub account"
                reasons.append(
                    f"commit {commit.commit[:12]} by {author} "
                    f"(committer={commit.committer or 'none'}, "
                    f"verification={commit.verification_reason}) is not verified by {MERGIFY}"
                )
    for event in guard.branch_events:
        if event.actor != MERGIFY:
            actor = event.actor or "an unknown actor"
            reasons.append(f"branch event {event.event} by {actor} is not by {MERGIFY}")
    return reasons


def decide_foreign_guard(record: object) -> list[str]:
    """Return ``key=value`` lines for the release PR foreign-commit and tampering guard."""
    if record == {"open": False}:
        return ["outcome=clean", "version=", "candidate=", "reason=no open release pull request"]
    guard = _decidable_guard(record)
    reasons = _tampering_reasons(guard)
    candidate = guard.tag.candidate or ""
    if reasons:
        return [
            "outcome=foreign",
            f"version={guard.tag.version}",
            f"candidate={candidate}",
            f"reason={'; '.join(reasons)}",
        ]
    return [
        "outcome=clean",
        f"version={guard.tag.version}",
        f"candidate={candidate}",
        f"reason=every commit other than the candidate is verified by {MERGIFY}",
    ]


class ApprovalDecision(NamedTuple):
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


def guard_target(record: object) -> tuple[int, str, str | None] | None:
    """Validate *record* once and return ``(pull_request, version, candidate)`` or ``None``."""
    if record == {"open": False}:
        return None
    guard = _decidable_guard(record)
    return guard.tag.pull_request, str(guard.tag.version), guard.tag.candidate


def decide_approval(record: object, maintainer: str) -> ApprovalDecision:
    """Decide whether ``booley-release/approval`` may be set to ``success``."""
    if record == {"open": False}:
        return ApprovalDecision("closed", "failure", "", "no open release pull request")
    if NAME.fullmatch(maintainer) is None:
        raise ReadinessError(f"the maintainer must be a GitHub login, got {maintainer!r}")
    guard = _decidable_guard(record)
    evidence = guard.tag
    reasons = _pull_request_reasons(evidence, require_merged=False)
    if guard.draft:
        reasons.append(f"pull request #{evidence.pull_request} is a draft")
    if "release" not in {label.lower() for label in guard.labels}:
        reasons.append(f"pull request #{evidence.pull_request} lacks the release label")
    candidate = evidence.candidate
    if candidate is None:
        reasons.append(_no_candidate(evidence.version))
    else:
        reasons += _approval_reasons(evidence, candidate, maintainer)
        if evidence.candidate_status != "success":
            state = evidence.candidate_status or "missing"
            reasons.append(f"candidate status {CANDIDATE_STATUS} is {state}")
        for name in REQUIRED_CHECKS:
            conclusion = guard.required_checks.get(name)
            if conclusion != "success":
                reasons.append(f"required check {name} is {conclusion or 'missing'}")
    reasons += _tampering_reasons(guard, include_missing_candidate=False)
    if guard.branch_guard_status == "failure":
        reasons.append(f"branch guard status {BRANCH_GUARD_STATUS} is failure")
    if reasons or candidate is None:
        return ApprovalDecision("refused", "failure", candidate or "", "; ".join(reasons))
    return ApprovalDecision(
        "approved", "success", candidate, f"candidate {candidate[:12]} is approved by {maintainer}"
    )
