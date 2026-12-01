"""Gather the release tag evidence record that ``release_tag`` decides on.

``gather`` reads one pull request, its reviews and commits, the candidate's commit
statuses and ancestry on ``main`` from GitHub, and whether the version already exists
anywhere. It writes nothing. An answer it cannot read fails; it is never recorded as
absent. The token rules are those of ``release_readiness_evidence``.
"""

from __future__ import annotations

import release_readiness_evidence as sources
import release_tag

from booley.core.boundary import (
    require_bool_value,
    require_dict,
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
            repository = sources.answer_matching(
                require_dict(repository, field="head.repo").get("full_name"),
                "head.repo.full_name",
                release_tag.NAME,
            )
        record: dict[str, object] = {
            "merged": require_bool_value(pull.get("merged"), field="merged"),
            "author": sources.answer_matching(
                _login(pull.get("user"), "user"), "user.login", release_tag.NAME
            ),
            "head_repository": repository,
            "head_branch": sources.answer_matching(head.get("ref"), "head.ref", release_tag.NAME),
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


def _candidate_status(http_: sources.Http, candidate: str) -> str | None:
    """The state of the newest status with the candidate context, by ID."""
    found: list[tuple[int, str]] = []
    url = f"{sources.GITHUB}/commits/{candidate}/statuses"
    for request, item in sources.listing(http_, url):
        with sources.reading(request):
            if require_str_value(item.get("context"), field="context") != (
                release_tag.CANDIDATE_STATUS
            ):
                continue
            state = sources.answer_matching(item.get("state"), "state", release_tag.STATUS_STATE)
            found.append((require_positive_int(item.get("id"), field="id"), state))
    return max(found)[1] if found else None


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
