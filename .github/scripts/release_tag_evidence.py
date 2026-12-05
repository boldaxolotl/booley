"""Gather the release tag evidence record that ``release_tag`` decides on.

``gather`` reads one pull request, its reviews and commits, the candidate's commit
statuses and ancestry on ``main`` from GitHub, and whether the version already exists
anywhere. It writes nothing. An answer it cannot read fails; it is never recorded as
absent. The token rules are those of ``release_readiness_evidence``.
"""

from __future__ import annotations

import functools
import urllib.request
from collections.abc import Sequence
from typing import Any

import release_demo
import release_publication_evidence
import release_readiness
import release_readiness_evidence as sources
import release_tag

from booley.core.boundary import (
    require_bool_value,
    require_dict,
    require_list,
    require_positive_int,
    require_str_value,
)
from booley.runtime.changelog import parse_stable_version


def _login(value: object, field: str) -> str | None:
    """The login of a GitHub account object, or None where GitHub gives no account."""
    if value is None:
        return None
    login = require_dict(value, field=field).get("login")
    return require_str_value(login, field=f"{field}.login")


def _pull(http_: sources.Http, number: int) -> tuple[dict[str, object], int]:
    """The pull request's record fields, and how many commits it has."""
    url = f"{sources.GITHUB}/pulls/{number}"
    value, _ = http_.github(url)
    with sources.reading(url):
        pull = require_dict(value)
        head = require_dict(pull.get("head"), field="head")
        repository = head.get("repo")
        if repository is not None:
            repository = sources.matching(
                require_dict(repository, field="head.repo").get("full_name"),
                "head.repo.full_name",
                release_tag.NAME,
            )
        record: dict[str, object] = {
            "merged": require_bool_value(pull.get("merged"), field="merged"),
            "author": sources.matching(
                _login(pull.get("user"), "user"), "user.login", release_tag.NAME
            ),
            "head_repository": repository,
            "head_branch": sources.matching(head.get("ref"), "head.ref", release_tag.NAME),
        }
        return record, require_positive_int(pull.get("commits"), field="commits")


# The record parsers check each item; ``reading`` names the request one refuses.
def _reviews(http_: sources.Http, number: int) -> list[release_tag.Review]:
    reviews: list[release_tag.Review] = []
    for request, item in sources.listing(http_, f"{sources.GITHUB}/pulls/{number}/reviews"):
        with sources.reading(request):
            fields = {
                "user": _login(item.get("user"), "user"),
                "association": item.get("author_association"),
                "state": item.get("state"),
                "commit": item.get("commit_id"),
            }
            reviews.append(release_tag.read_review(fields))
    return reviews


def _commits(http_: sources.Http, number: int, count: int) -> list[release_tag.Commit]:
    url = f"{sources.GITHUB}/pulls/{number}/commits"
    commits: list[release_tag.Commit] = []
    for request, item in sources.listing(http_, url):
        with sources.reading(request):
            detail = require_dict(item.get("commit"), field="commit")
            message = require_str_value(
                detail.get("message"), field="commit.message", allow_empty=True
            )
            fields = {
                "commit": item.get("sha"),
                "author": _login(item.get("author"), "author"),
                "subject": message.partition("\n")[0].rstrip("\r"),
            }
            commits.append(release_tag.read_commit(fields))
    # GitHub lists at most 250 of them, and then sends no next link.
    if len(commits) != count:
        raise sources.EvidenceError(
            f"GET {url}: the pull request has {count} commits, but {len(commits)} are listed"
        )
    return commits


def commit_status(
    http_: sources.Http, commit: str, context: str, *, creator: str | None = None
) -> str | None:
    """The state of the newest status with *context* on *commit*, by ID."""
    found: list[tuple[int, str]] = []
    url = f"{sources.GITHUB}/commits/{commit}/statuses"
    for request, item in sources.listing(http_, url):
        with sources.reading(request):
            if require_str_value(item.get("context"), field="context") != context:
                continue
            if creator is not None and _login(item.get("creator"), "creator") != creator:
                continue
            state = sources.matching(item.get("state"), "state", release_tag.STATUS_STATE)
            found.append((require_positive_int(item.get("id"), field="id"), state))
    return max(found)[1] if found else None


def _candidate_status(http_: sources.Http, candidate: str) -> str | None:
    return commit_status(
        http_, candidate, release_tag.CANDIDATE_STATUS, creator=release_tag.RELEASE_APP
    )


def gather(
    pull_request: int, version: str, opener: sources.Opener | None = None
) -> dict[str, object]:
    """Return the evidence record for tagging *version* from *pull_request*."""
    try:
        parsed = parse_stable_version(version)
    except ValueError as exc:
        raise sources.EvidenceError(str(exc)) from exc
    http_ = sources.connect(opener)
    pull, count = _pull(http_, pull_request)
    reviews = _reviews(http_, pull_request)
    commits = _commits(http_, pull_request, count)
    candidate = release_tag.find_candidate(commits, parsed)
    status = in_main = None
    if candidate is not None:
        status = _candidate_status(http_, candidate)
        in_main = sources.contained(http_, candidate, "main")
    return {
        "version": str(parsed),
        "pull_request": pull_request,
        **pull,
        "reviews": [review._asdict() for review in reviews],
        "commits": [commit._asdict() for commit in commits],
        "candidate": candidate,
        "candidate_status": status,
        "candidate_in_main": in_main,
        "collisions": sources.collisions(http_, parsed),
    }


def _guard_http(opener: sources.Opener | None, token: str | None) -> sources.Http:
    default = functools.partial(urllib.request.urlopen, timeout=sources.TIMEOUT)
    resolved = token or release_publication_evidence.token("gather-guard-evidence")
    return sources.Http(resolved, opener or default)


def _guard_commit(item: dict[str, Any]) -> dict[str, object]:
    detail = require_dict(item.get("commit"), field="commit")
    message = require_str_value(detail.get("message"), field="commit.message", allow_empty=True)
    verif = require_dict(detail.get("verification"), field="commit.verification")
    return {
        "commit": sources.matching(item.get("sha"), "sha", release_readiness.COMMIT),
        "author": _login(item.get("author"), "author"),
        "committer": _login(item.get("committer"), "committer"),
        "verified": require_bool_value(
            verif.get("verified"), field="commit.verification.verified"
        ),
        "verification_reason": sources.matching(
            verif.get("reason"), "commit.verification.reason", release_tag.NAME
        ),
        "subject": message.partition("\n")[0].rstrip("\r"),
    }


def _guard_commits(
    http_: sources.Http, number: int, count: int
) -> tuple[list[release_tag.Commit], list[dict[str, object]]]:
    url = f"{sources.GITHUB}/pulls/{number}/commits"
    commits: list[release_tag.Commit] = []
    guarded: list[dict[str, object]] = []
    for request, item in sources.listing(http_, url):
        with sources.reading(request):
            entry = _guard_commit(item)
            guarded.append(entry)
            commits.append(
                release_tag.read_commit(
                    {
                        "commit": entry["commit"],
                        "author": entry["author"],
                        "subject": entry["subject"],
                    }
                )
            )
    if len(commits) != count:
        raise sources.EvidenceError(
            f"GET {url}: the pull request has {count} commits, but {len(commits)} are listed"
        )
    return commits, guarded


def _event_commit(http_: sources.Http, sha: str) -> dict[str, object]:
    url = f"{sources.GITHUB}/commits/{sha}"
    answer = http_.github_optional(url)
    if answer is None:
        return {
            "commit": sha,
            "author": None,
            "committer": None,
            "verified": False,
            "verification_reason": "missing",
            "subject": "",
        }
    with sources.reading(url):
        return _guard_commit(require_dict(answer[0], field="commit"))


_GITHUB_ACTIONS_BOT = "github-actions[bot]"


def _required_checks(http_: sources.Http, commit: str) -> dict[str, str | None]:
    newest: tuple[int, str | None] | None = None
    base_url = f"{sources.GITHUB}/commits/{commit}/check-runs"
    for page in range(1, 11):
        request = f"{base_url}?per_page=100&page={page}"
        value, headers = http_.github(request)
        with sources.reading(request):
            runs = require_list(require_dict(value).get("check_runs"), field="check_runs")
            for raw in runs:
                item = require_dict(raw, field="check_runs[]")
                app = item.get("app")
                if app is None:
                    continue
                if require_dict(app, field="check_runs[].app").get("slug") != "github-actions":
                    continue
                name = require_str_value(item.get("name"), field="check_runs[].name")
                if name != "ci-required":
                    continue
                run_id = require_positive_int(item.get("id"), field="check_runs[].id")
                status = require_str_value(item.get("status"), field="check_runs[].status")
                conclusion = (
                    sources.matching(
                        item.get("conclusion"),
                        "check_runs[].conclusion",
                        release_readiness.CONCLUSION,
                    )
                    if status == "completed"
                    else None
                )
                if newest is None or run_id > newest[0]:
                    newest = (run_id, conclusion)
        if 'rel="next"' not in headers.get("Link", ""):
            break
    else:
        raise sources.EvidenceError(f"GET {base_url}: more than 10 pages of check runs")
    return {
        "ci-required": newest[1] if newest is not None else None,
        "confidential-content": commit_status(
            http_, commit, "confidential-content", creator=_GITHUB_ACTIONS_BOT
        ),
    }


def _timeline(http_: sources.Http, number: int) -> tuple[list[dict[str, object]], list[str]]:
    events: list[dict[str, object]] = []
    shas: list[str] = []
    for request, item in sources.listing(http_, f"{sources.GITHUB}/issues/{number}/timeline"):
        with sources.reading(request):
            kind = require_str_value(item.get("event"), field="timeline[].event")
            if kind == "committed":
                shas.append(sources.matching(item.get("sha"), "sha", release_readiness.COMMIT))
            elif kind in release_tag.BRANCH_EVENTS:
                commit_id = item.get("commit_id")
                checked = (
                    None
                    if commit_id is None
                    else sources.matching(commit_id, "commit_id", release_readiness.COMMIT)
                )
                events.append(
                    {"event": kind, "actor": _login(item.get("actor"), "actor"), "commit": checked}
                )
    return events, shas


def _find_open_release_pr(http_: sources.Http, head_branch: str | None) -> tuple[int, str] | None:
    matches: list[tuple[int, str]] = []
    for request, item in sources.listing(http_, f"{sources.GITHUB}/pulls?state=open&base=main"):
        with sources.reading(request):
            if _login(item.get("user"), "user") != release_tag.RELEASE_APP:
                continue
            head = require_dict(item.get("head"), field="head")
            repo = head.get("repo")
            repo_name = (
                require_str_value(
                    require_dict(repo, field="head.repo").get("full_name"),
                    field="head.repo.full_name",
                )
                if repo is not None
                else ""
            )
            if repo_name.casefold() != release_demo.BOOLEY_REPOSITORY.casefold():
                continue
            ref = require_str_value(head.get("ref"), field="head.ref")
            if head_branch and ref != head_branch:
                continue
            if not ref.startswith("release/"):
                continue
            ver = ref.removeprefix("release/")
            try:
                if str(parse_stable_version(ver)) != ver:
                    continue
            except ValueError:
                continue
            matches.append((require_positive_int(item.get("number"), field="number"), ver))
    if len(matches) > 1:
        raise sources.EvidenceError(
            f"multiple open release pull requests match: {[n for n, _ in matches]}"
        )
    return matches[0] if matches else None


def _guard_pull(
    http_: sources.Http, number: int
) -> tuple[dict[str, object], int, bool, bool, list[str]]:
    url = f"{sources.GITHUB}/pulls/{number}"
    value, _ = http_.github(url)
    with sources.reading(url):
        pull = require_dict(value)
        state = require_str_value(pull.get("state"), field="state")
        if state not in ("open", "closed"):
            raise sources.EvidenceError(f"unexpected pull request state {state!r}")
        is_open = state == "open"
        draft = require_bool_value(pull.get("draft"), field="draft")
        labels = [
            require_str_value(
                require_dict(lbl, field="labels[]").get("name"), field="labels[].name"
            )
            for lbl in require_list(pull.get("labels"), field="labels")
        ]
        head = require_dict(pull.get("head"), field="head")
        repository = head.get("repo")
        if repository is not None:
            repository = sources.matching(
                require_dict(repository, field="head.repo").get("full_name"),
                "head.repo.full_name",
                release_tag.NAME,
            )
        record: dict[str, object] = {
            "merged": require_bool_value(pull.get("merged"), field="merged"),
            "author": sources.matching(
                _login(pull.get("user"), "user"), "user.login", release_tag.NAME
            ),
            "head_repository": repository,
            "head_branch": sources.matching(head.get("ref"), "head.ref", release_tag.NAME),
        }
        return (
            record,
            require_positive_int(pull.get("commits"), field="commits"),
            is_open,
            draft,
            labels,
        )


def _extra_event_commits(
    http_: sources.Http,
    guarded: Sequence[dict[str, object]],
    event_commits: Sequence[str],
    timeline_shas: Sequence[str],
) -> list[dict[str, object]]:
    seen = {str(c["commit"]) for c in guarded}
    extras: list[dict[str, object]] = []
    for raw in (*event_commits, *timeline_shas):
        sha = raw.strip()
        if not sha or sha == "0" * 40:
            continue
        if release_readiness.COMMIT.fullmatch(sha) is None:
            raise sources.EvidenceError(f"event commit must be a 40-hex SHA, got {sha!r}")
        if sha not in seen:
            seen.add(sha)
            extras.append(_event_commit(http_, sha))
    return extras


def _resolve_pr_version(
    http_: sources.Http, pull_request: int | None, version: str | None, head_branch: str | None
) -> tuple[int, release_tag.StableVersion] | None:
    if pull_request is None:
        found = _find_open_release_pr(http_, head_branch)
        if found is None:
            return None
        pull_request, version = found
    if not version:
        raise sources.EvidenceError("--version is required with --pull-request")
    try:
        return pull_request, parse_stable_version(version)
    except ValueError as exc:
        raise sources.EvidenceError(str(exc)) from exc


def gather_guard(
    pull_request: int | None,
    version: str | None,
    *,
    head_branch: str | None = None,
    event_commits: Sequence[str] = (),
    opener: sources.Opener | None = None,
    token: str | None = None,
) -> dict[str, object]:
    """Gather guard evidence for an open release PR (approval gate and foreign-commit check)."""
    http_ = _guard_http(opener, token)
    resolved = _resolve_pr_version(http_, pull_request, version, head_branch)
    if resolved is None:
        return {"open": False}
    pr_number, parsed = resolved
    pull, count, is_open, draft, labels = _guard_pull(http_, pr_number)
    if not is_open:
        return {"open": False}
    reviews = _reviews(http_, pr_number)
    commits, guarded = _guard_commits(http_, pr_number, count)
    candidate = release_tag.find_candidate(commits, parsed)
    cand_status = guard_status = None
    checks: dict[str, str | None] = dict.fromkeys(release_tag.REQUIRED_CHECKS, None)
    if candidate is not None:
        cand_status = commit_status(
            http_, candidate, release_tag.CANDIDATE_STATUS, creator=release_tag.RELEASE_APP
        )
        guard_status = commit_status(
            http_, candidate, release_tag.BRANCH_GUARD_STATUS, creator=release_tag.RELEASE_APP
        )
        checks = _required_checks(http_, candidate)
    branch_events, timeline_shas = _timeline(http_, pr_number)
    return {
        "open": True,
        "tag": {
            "version": str(parsed),
            "pull_request": pr_number,
            **pull,
            "reviews": [r._asdict() for r in reviews],
            "commits": [c._asdict() for c in commits],
            "candidate": candidate,
            "candidate_status": cand_status,
            "candidate_in_main": False if candidate is not None else None,
            "collisions": dict.fromkeys(release_readiness.SURFACES, False),
        },
        "draft": draft,
        "labels": labels,
        "guard_commits": guarded,
        "branch_guard_status": guard_status,
        "required_checks": checks,
        "branch_events": branch_events,
        "event_commits": _extra_event_commits(http_, guarded, event_commits, timeline_shas),
    }
