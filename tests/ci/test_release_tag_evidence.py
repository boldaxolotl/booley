"""Gathering the release tag evidence record.

Nothing here touches the network. ``fixtures/release_tag_evidence/recorded.json`` holds
trimmed answers in the shapes GitHub gave on 2026-12-01, for release pull request 77 of
1.2.10.
"""

from __future__ import annotations

import functools
import importlib
import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from tests.ci.https_opener_fake import Answer, HttpsOpenerFake

sys.path.insert(0, str(Path(__file__).parents[2] / ".github" / "scripts"))

_RECORDED = Path(__file__).parent / "fixtures/release_tag_evidence/recorded.json"
_CANDIDATE = "c" * 40
_UPDATE = "d" * 40
_G = "https://api.github.com/repos/boldaxolotl/booley"
_PULL = f"{_G}/pulls/77"
_REVIEWS = f"{_PULL}/reviews?per_page=100&page=1"
_COMMITS = f"{_PULL}/commits?per_page=100&page=1"
_STATUSES = f"{_G}/commits/{_CANDIDATE}/statuses?per_page=100&page=1"
_COMPARE = f"{_G}/compare/{_CANDIDATE}...main?per_page=1"


@functools.cache
def _script() -> Any:
    """Load the script on first use so a missing script fails the test body (red evidence)."""
    return importlib.import_module("release_tag_evidence")


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> HttpsOpenerFake:
    monkeypatch.setenv("GH_TOKEN", "ghs_test")
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    recorded = json.loads(_RECORDED.read_text(encoding="utf-8"))
    return HttpsOpenerFake({url: Answer(**entry) for url, entry in recorded.items()})


def _body(fake: HttpsOpenerFake, url: str) -> Any:
    answer = fake.answers[url]
    assert isinstance(answer, Answer)
    return answer.body


def _command(version: str = "1.2.10") -> list[str]:
    return ["gather-tag-evidence", "--pull-request", "77", "--version", version]


def test_gather_tag_evidence_records_a_merged_release_pull_request(
    fake: HttpsOpenerFake, capsys: pytest.CaptureFixture[str]
) -> None:
    _script()
    release = importlib.import_module("release")

    assert release.main(_command(), opener=fake) == 0

    record = json.loads(capsys.readouterr().out)
    approval = {"association": "OWNER", "state": "APPROVED", "commit": _CANDIDATE}
    comment = {"association": "NONE", "state": "COMMENTED", "commit": _UPDATE}
    assert record == {
        "version": "1.2.10",
        "pull_request": 77,
        "merged": True,
        "author": "booley-release[bot]",
        "head_repository": "boldaxolotl/Booley",
        "head_branch": "release/1.2.10",
        "reviews": [{"user": "boldaxolotl", **approval}, {"user": "reviewer", **comment}],
        "commits": [
            {
                "commit": _CANDIDATE,
                "author": "booley-release[bot]",
                "subject": "chore: release 1.2.10",
            },
            {
                "commit": _UPDATE,
                "author": "mergify[bot]",
                "subject": "Merge branch 'main' into release/1.2.10",
            },
        ],
        "candidate": _CANDIDATE,
        "candidate_status": "success",
        "candidate_in_main": True,
        "collisions": {
            "tag": False,
            "github_release": False,
            "pypi_release": False,
            "sandbox_image": False,
            "sandbox_riscv_image": False,
        },
    }
    assert {request.method for request in fake.requests} == {"GET"}
    decision = release.release_tag.decide(record, "boldaxolotl")
    # Neither the merge commit nor the branch head the answers also give.
    pull = _body(fake, _PULL)
    assert _CANDIDATE not in (pull["merge_commit_sha"], pull["head"]["sha"])
    assert (decision.outcome, decision.tag_target) == ("proceed", _CANDIDATE)


Change = Callable[[HttpsOpenerFake], None]


def _set(url: str, *path: str | int, value: object) -> Change:
    def apply(fake: HttpsOpenerFake) -> None:
        target = _body(fake, url)
        for key in path[:-1]:
            target = target[key]
        target[path[-1]] = value

    return apply


def _no_release_commit(fake: HttpsOpenerFake) -> None:
    _body(fake, _COMMITS)[0]["commit"]["message"] = "chore: release 1.2.9"
    del fake.answers[_STATUSES], fake.answers[_COMPARE]


def _statuses(*items: tuple[int, str, str]) -> Change:
    def apply(fake: HttpsOpenerFake) -> None:
        listed = [
            {
                "id": number,
                "context": name,
                "state": state,
                "creator": {"login": "booley-release[bot]"},
            }
            for number, name, state in items
        ]
        fake.answers[_STATUSES] = Answer(listed)

    return apply


def _forgotten(fake: HttpsOpenerFake) -> None:
    _body(fake, _REVIEWS)[0].update(commit_id=None)
    _body(fake, _REVIEWS)[1].update(user=None)


_CONTEXT = "booley-release/candidate"
_MESSAGE = "chore: release 1.2.10\n\nNotes.\n\nSigned-off-by: bot"
_ANSWERS: dict[str, tuple[Change, dict[str, Any]]] = {
    "deleted fork": (_set(_PULL, "head", "repo", value=None), {"head_repository": None}),
    "author without account": (
        _set(_COMMITS, 1, "author", value=None),
        {"commits.1.author": None},
    ),
    "no release commit": (
        _no_release_commit,
        {"candidate": None, "candidate_status": None, "candidate_in_main": None},
    ),
    "newest status fails": (
        _statuses((9, _CONTEXT, "failure"), (2, _CONTEXT, "success")),
        {"candidate_status": "failure"},
    ),
    "newest status listed last": (
        _statuses((2, _CONTEXT, "success"), (9, _CONTEXT, "pending")),
        {"candidate_status": "pending"},
    ),
    "no candidate status": (_statuses((9, "other", "success")), {"candidate_status": None}),
    "diverged": (_set(_COMPARE, "status", value="diverged"), {"candidate_in_main": False}),
    "forgotten review commit and user": (
        _forgotten,
        {"reviews.0.commit": None, "reviews.1.user": None},
    ),
    "message with a body": (
        _set(_COMMITS, 0, "commit", "message", value=_MESSAGE),
        {"candidate": _CANDIDATE, "commits.0.subject": "chore: release 1.2.10"},
    ),
}


@pytest.mark.parametrize(("change", "expected"), _ANSWERS.values(), ids=_ANSWERS.keys())
def test_gather_tag_evidence_records_each_answer_as_github_gives_it(
    fake: HttpsOpenerFake, change: Change, expected: dict[str, Any]
) -> None:
    module = _script()
    change(fake)

    record = module.gather(77, "1.2.10", fake)

    for path, value in expected.items():
        found: Any = record
        for key in path.split("."):
            found = found[int(key)] if key.isdigit() else found[key]
        assert found == value, path


def _bad_gateway(url: str) -> Change:
    def apply(fake: HttpsOpenerFake) -> None:
        fake.answers[url] = Answer({}, status=502)

    return apply


def _unexpected(url: str) -> str:
    return f"GET {url}: unexpected answer"


_UNREADABLE: dict[str, tuple[Change, str, str]] = {
    "merged": (_set(_PULL, "merged", value="yes"), "1.2.10", _unexpected(_PULL)),
    "review commit": (
        _set(_REVIEWS, 0, "commit_id", value="HEAD"),
        "1.2.10",
        _unexpected(_REVIEWS),
    ),
    "commit sha": (_set(_COMMITS, 0, "sha", value="c" * 12), "1.2.10", _unexpected(_COMMITS)),
    "status state": (_statuses((9, _CONTEXT, "green")), "1.2.10", _unexpected(_STATUSES)),
    # GitHub lists at most 250 commits and sends no next link past them.
    "truncated commits": (
        _set(_PULL, "commits", value=3),
        "1.2.10",
        "the pull request has 3 commits, but 2 are listed",
    ),
    "version": (lambda fake: None, "1.2", "unsupported version '1.2'"),
    **{
        url: (_bad_gateway(url), "1.2.10", f"GET {url}: HTTP 502")
        for url in json.loads(_RECORDED.read_text(encoding="utf-8"))
    },
}


@pytest.mark.parametrize(
    ("change", "version", "error"), _UNREADABLE.values(), ids=_UNREADABLE.keys()
)
def test_gather_tag_evidence_fails_on_an_answer_it_cannot_read(
    fake: HttpsOpenerFake,
    capsys: pytest.CaptureFixture[str],
    change: Change,
    version: str,
    error: str,
) -> None:
    _script()
    release = importlib.import_module("release")
    change(fake)

    assert release.main(_command(version), opener=fake) == 2

    output = capsys.readouterr()
    assert output.out == ""
    assert error in output.err


def _guard_fake(monkeypatch: pytest.MonkeyPatch) -> HttpsOpenerFake:
    monkeypatch.setenv("GH_TOKEN", "ghs_test")
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    foreign = "f" * 40
    gc_sha = "e" * 40
    pull = {
        "number": 77,
        "state": "open",
        "merged": False,
        "draft": False,
        "labels": [{"name": "release"}],
        "commits": 2,
        "user": {"login": "booley-release[bot]"},
        "head": {
            "ref": "release/1.2.10",
            "sha": _UPDATE,
            "repo": {"full_name": "boldaxolotl/Booley"},
        },
    }
    return HttpsOpenerFake(
        {
            f"{_G}/pulls?state=open&base=main&per_page=100&page=1": Answer([pull]),
            _PULL: Answer(pull),
            _REVIEWS: Answer(
                [
                    {
                        "id": 1,
                        "user": {"login": "boldaxolotl"},
                        "author_association": "OWNER",
                        "state": "APPROVED",
                        "commit_id": _CANDIDATE,
                    }
                ]
            ),
            _COMMITS: Answer(
                [
                    {
                        "sha": _CANDIDATE,
                        "author": {"login": "booley-release[bot]"},
                        "committer": {"login": "booley-release[bot]"},
                        "commit": {
                            "message": "chore: release 1.2.10",
                            "verification": {"verified": True, "reason": "valid"},
                        },
                    },
                    {
                        "sha": _UPDATE,
                        "author": {"login": "mergify[bot]"},
                        "committer": {"login": "web-flow"},
                        "commit": {
                            "message": "Merge branch 'main'",
                            "verification": {"verified": True, "reason": "valid"},
                        },
                    },
                ]
            ),
            _STATUSES: Answer(
                [
                    {
                        "id": 2,
                        "context": "booley-release/candidate",
                        "state": "success",
                        "creator": {"login": "booley-release[bot]"},
                    },
                    {
                        "id": 99,
                        "context": "booley-release/candidate",
                        "state": "failure",
                        "creator": {"login": "someone-else"},
                    },
                    {
                        "id": 3,
                        "context": "booley-release/branch-guard",
                        "state": "failure",
                        "creator": {"login": "booley-release[bot]"},
                    },
                    {
                        "id": 4,
                        "context": "confidential-content",
                        "state": "success",
                        "creator": {"login": "github-actions[bot]"},
                    },
                    {
                        "id": 5,
                        "context": "confidential-content",
                        "state": "failure",
                        "creator": {"login": "someone-else"},
                    },
                ]
            ),
            f"{_G}/commits/{_CANDIDATE}/check-runs?per_page=100&page=1": Answer(
                {
                    "total_count": 3,
                    "check_runs": [
                        {
                            "id": 10,
                            "name": "ci-required",
                            "app": {"slug": "other-app"},
                            "status": "completed",
                            "conclusion": "failure",
                        },
                        {
                            "id": 11,
                            "name": "ci-required",
                            "app": {"slug": "github-actions"},
                            "status": "completed",
                            "conclusion": "success",
                        },
                        {
                            "id": 12,
                            "name": "confidential-content",
                            "app": {"slug": "github-actions"},
                            "status": "completed",
                            "conclusion": "success",
                        },
                    ],
                }
            ),
            f"{_G}/issues/77/timeline?per_page=100&page=1": Answer(
                [
                    {"event": "committed", "sha": foreign},
                    {
                        "event": "head_ref_force_pushed",
                        "actor": {"login": "someone"},
                        "commit_id": foreign,
                    },
                    {"event": "base_ref_changed", "actor": {"login": "someone"}},
                ]
            ),
            f"{_G}/commits/{foreign}": Answer(
                {
                    "sha": foreign,
                    "author": {"login": "someone"},
                    "committer": {"login": "someone"},
                    "commit": {
                        "message": "slip in",
                        "verification": {"verified": False, "reason": "unsigned"},
                    },
                }
            ),
            f"{_G}/commits/{gc_sha}": Answer({}, status=404),
        }
    )


def test_gather_guard_evidence_records_provenance_timeline_checks_and_branch_discovery(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _script()
    release = importlib.import_module("release")
    fake = _guard_fake(monkeypatch)
    foreign, gc_sha = "f" * 40, "e" * 40

    assert (
        release.main(
            [
                "gather-guard-evidence",
                "--pull-request",
                "77",
                "--version",
                "1.2.10",
                "--event-commit",
                gc_sha,
            ],
            opener=fake,
        )
        == 0
    )
    rec = json.loads(capsys.readouterr().out)
    assert (rec["open"], rec["draft"], rec["labels"]) == (True, False, ["release"])
    assert rec["tag"]["candidate_status"] == "success"
    assert rec["branch_guard_status"] == "failure"
    assert rec["required_checks"] == {"ci-required": "success", "confidential-content": "success"}
    assert rec["guard_commits"][1]["committer"] == "web-flow"
    assert rec["guard_commits"][1]["verified"] is True
    assert {e["event"] for e in rec["branch_events"]} == {
        "head_ref_force_pushed",
        "base_ref_changed",
    }
    by_sha = {c["commit"]: c for c in rec["event_commits"]}
    assert by_sha[foreign]["author"] == "someone"
    assert (by_sha[gc_sha]["verified"], by_sha[gc_sha]["verification_reason"]) == (
        False,
        "missing",
    )

    for branch_arg in ("release/1.2.10", ""):
        assert (
            release.main(["gather-guard-evidence", "--head-branch", branch_arg], opener=fake) == 0
        )
        found = json.loads(capsys.readouterr().out)
        assert found["open"] is True and found["tag"]["pull_request"] == 77

    fake.answers[f"{_G}/pulls?state=open&base=main&per_page=100&page=1"] = Answer([])
    assert (
        release.main(["gather-guard-evidence", "--head-branch", "release/1.2.10"], opener=fake)
        == 0
    )
    assert json.loads(capsys.readouterr().out) == {"open": False}

    # Malformed event commit, truncated check-runs pagination, and bad pull state fail loudly.
    assert (
        release.main(
            [
                "gather-guard-evidence",
                "--pull-request",
                "77",
                "--version",
                "1.2.10",
                "--event-commit",
                "not-a-sha",
            ],
            opener=fake,
        )
        == 2
    )
    capsys.readouterr()

    paged = _guard_fake(monkeypatch)
    for page in range(1, 11):
        paged.answers[f"{_G}/commits/{_CANDIDATE}/check-runs?per_page=100&page={page}"] = Answer(
            {"total_count": 1100, "check_runs": []},
            headers={
                "Link": f'<{_G}/commits/{_CANDIDATE}/check-runs?page={page + 1}>; rel="next"'
            },
        )
    assert (
        release.main(
            ["gather-guard-evidence", "--pull-request", "77", "--version", "1.2.10"], opener=paged
        )
        == 2
    )
    assert "more than 10 pages" in capsys.readouterr().err

    bad_pull = _guard_fake(monkeypatch)
    _body(bad_pull, _PULL)["state"] = "unknown"
    assert (
        release.main(
            ["gather-guard-evidence", "--pull-request", "77", "--version", "1.2.10"],
            opener=bad_pull,
        )
        == 2
    )
    capsys.readouterr()

    bad_timeline = _guard_fake(monkeypatch)
    bad_timeline.answers[f"{_G}/issues/77/timeline?per_page=100&page=1"] = Answer([{}])
    assert (
        release.main(
            ["gather-guard-evidence", "--pull-request", "77", "--version", "1.2.10"],
            opener=bad_timeline,
        )
        == 2
    )
    capsys.readouterr()
