"""The release tag decision and the foreign-commit check on recorded evidence records."""

from __future__ import annotations

import functools
import importlib
import json
import sys
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).parents[2] / ".github" / "scripts"))

_CANDIDATE = "c" * 40
_UPDATE = "d" * 40
_OLD = "a" * 40
_APP = "booley-release[bot]"
_NO_COMMIT = 'no single release commit "chore: release 1.2.10" by booley-release[bot]'
_SURFACES = ("tag", "github_release", "pypi_release", "sandbox_image", "sandbox_riscv_image")


@functools.cache
def _script() -> Any:
    """Load the script on first use so a missing script fails the test body (red evidence)."""
    return importlib.import_module("release_tag")


def _commit(
    sha: str, author: str | None, subject: str = "chore: release 1.2.10"
) -> dict[str, Any]:
    return {"commit": sha, "author": author, "subject": subject}


def _review(
    state: str = "APPROVED",
    commit: str | None = _CANDIDATE,
    user: str = "boldaxolotl",
    association: str = "OWNER",
) -> dict[str, Any]:
    return {"user": user, "association": association, "state": state, "commit": commit}


_RELEASE = _commit(_CANDIDATE, _APP)
_MERGE = _commit(_UPDATE, "mergify[bot]", "Merge branch 'main'")


def _record(**changes: Any) -> dict[str, Any]:
    """Return a record that proceeds; the later comment does not replace the approval."""
    record = {
        "version": "1.2.10",
        "pull_request": 77,
        "merged": True,
        "author": _APP,
        "head_repository": "boldaxolotl/booley",
        "head_branch": "release/1.2.10",
        "reviews": [_review("CHANGES_REQUESTED", _OLD), _review(), _review("COMMENTED", _UPDATE)],
        "commits": [_RELEASE, _MERGE],
        "candidate": _CANDIDATE,
        "candidate_status": "success",
        "candidate_in_main": True,
        "collisions": dict.fromkeys(_SURFACES, False),
    }
    return {**record, **changes}


def _no_candidate(*commits: dict[str, Any]) -> dict[str, Any]:
    return {
        "commits": list(commits),
        "candidate": None,
        "candidate_status": None,
        "candidate_in_main": None,
    }


def _run(tmp_path: Path, record: dict[str, Any], *command: str) -> int:
    evidence = tmp_path / "evidence.json"
    evidence.write_bytes(json.dumps(record).encode())
    release = importlib.import_module("release")
    return release.main([*command, "--evidence", str(evidence)])


def test_decide_tag_proceeds_with_the_candidate_as_tag_target(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _script()
    # The login differs in case from the approving review's on purpose.
    assert _run(tmp_path, _record(), "decide-tag", "--maintainer", "BoldAxolotl") == 0

    assert capsys.readouterr().out.splitlines() == [
        "outcome=proceed",
        "version=1.2.10",
        f"tag_target={_CANDIDATE}",
        "reason=every precondition holds for candidate cccccccccccc",
    ]


_FOREIGN = _commit(_UPDATE, "someone", "fix: slip in")
_ALL: list[tuple[dict[str, Any], str]] = [
    ({"merged": False}, "pull request #77 is not merged"),
    ({"author": "someone"}, f"pull request #77 was opened by someone, not {_APP}"),
    (
        {"head_repository": "someone/booley"},
        "head repository is someone/booley, not boldaxolotl/booley",
    ),
    ({"head_branch": "release/1.2.11"}, "head branch is release/1.2.11, not release/1.2.10"),
    (
        {"reviews": [_review(commit=_OLD)]},
        "boldaxolotl approved aaaaaaaaaaaa, not the candidate cccccccccccc",
    ),
    ({"candidate_status": "failure"}, "candidate status booley-release/candidate is failure"),
    ({"commits": [_RELEASE, _FOREIGN]}, "commit dddddddddddd by someone is not by mergify[bot]"),
    ({"candidate_in_main": False}, "candidate cccccccccccc is not contained in main"),
    (
        {"collisions": {name: name in ("tag", "pypi_release") for name in _SURFACES}},
        "1.2.10 already exists as tag v1.2.10, PyPI release booley-rtl 1.2.10",
    ),
]
_REFUSALS: dict[str, tuple[dict[str, Any], str]] = {
    **dict(
        zip(
            [
                "not merged",
                "other opener",
                "fork",
                "other branch",
                "approval of an earlier commit",
                "status failure",
                "foreign commit",
                "not in main",
                "collision",
            ],
            _ALL,
            strict=True,
        )
    ),
    "deleted fork": (
        {"head_repository": None},
        "head repository is a deleted fork, not boldaxolotl/booley",
    ),
    "no release commit": (_no_candidate(_commit(_CANDIDATE, "someone")), _NO_COMMIT),
    "two release commits": (_no_candidate(_RELEASE, _commit(_UPDATE, _APP)), _NO_COMMIT),
    # Without a candidate nothing is "after" it, so no commit is called foreign.
    "no release commit and a foreign one": (_no_candidate(_FOREIGN), _NO_COMMIT),
    "no maintainer review": (
        {"reviews": [_review(user="reviewer")]},
        "boldaxolotl has not reviewed",
    ),
    "changes requested after approval": (
        {"reviews": [_review(), _review("CHANGES_REQUESTED")]},
        "boldaxolotl's latest review is CHANGES_REQUESTED, not an approval",
    ),
    "dismissed approval": (
        {"reviews": [_review(), _review("DISMISSED")]},
        "boldaxolotl's latest review is DISMISSED, not an approval",
    ),
    "approval of a forgotten commit": (
        {"reviews": [_review(commit=None)]},
        "boldaxolotl approved a commit GitHub no longer has, not the candidate cccccccccccc",
    ),
    "approval without association": (
        {"reviews": [_review(association="NONE")]},
        "boldaxolotl's approval comes from an account with association NONE",
    ),
    "status missing": (
        {"candidate_status": None},
        "candidate status booley-release/candidate is missing",
    ),
    "status pending": (
        {"candidate_status": "pending"},
        "candidate status booley-release/candidate is pending",
    ),
    "commit without account": (
        {"commits": [_RELEASE, _commit(_UPDATE, None)]},
        "commit dddddddddddd by an author with no GitHub account is not by mergify[bot]",
    ),
    "everything": (
        {key: value for change, _ in _ALL for key, value in change.items()},
        "; ".join(reason for _, reason in _ALL),
    ),
}


@pytest.mark.parametrize(("changes", "reason"), _REFUSALS.values(), ids=_REFUSALS.keys())
def test_decide_tag_refuses_naming_each_failing_precondition(
    changes: dict[str, Any], reason: str
) -> None:
    decision = _script().decide(_record(**changes), "boldaxolotl")

    assert (decision.outcome, decision.tag_target, decision.reason) == ("refuse", "", reason)


@pytest.mark.parametrize(
    ("changes", "outcome", "reason"),
    [
        ({}, "clean", "every commit other than the candidate is by mergify[bot]"),
        (
            {"commits": [_RELEASE, _MERGE, _commit(_OLD, "someone")]},
            "foreign",
            "commit aaaaaaaaaaaa by someone is not by mergify[bot]",
        ),
        (
            {"commits": [_RELEASE, _commit(_UPDATE, None)]},
            "foreign",
            "commit dddddddddddd by an author with no GitHub account is not by mergify[bot]",
        ),
        (_no_candidate(_MERGE), "foreign", _NO_COMMIT),
    ],
    ids=["mergify", "other author", "no account", "no release commit"],
)
def test_check_foreign_commits_accepts_only_mergify_after_the_candidate(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    changes: dict[str, Any],
    outcome: str,
    reason: str,
) -> None:
    _script()
    assert _run(tmp_path, _record(**changes), "check-foreign-commits") == 0

    assert capsys.readouterr().out.splitlines() == [f"outcome={outcome}", f"reason={reason}"]


def _without(key: str) -> dict[str, Any]:
    return {name: value for name, value in _record().items() if name != key}


@pytest.mark.parametrize(
    ("record", "error"),
    [
        (_without("merged"), "missing field 'merged'"),
        (_record(x=1), "unknown field 'x'"),
        (_record(candidate="c" * 12), "candidate must match"),
        (_record(reviews=[_review("LGTM")]), "reviews[].state must match"),
        (_record(reviews=[_review(association="FRIEND")]), "reviews[].association must match"),
        (_record(candidate_status="green"), "candidate_status must match"),
        (_record(merged="yes"), "merged"),
        # A line break would forge another output line.
        (_record(head_branch="x\noutcome=proceed"), "head_branch must match"),
        (_record(candidate=_OLD), "candidate is not the release commit its commits name"),
        (_record(candidate_in_main=None), "candidate_in_main"),
        (_record(**{**_no_candidate(), "candidate_status": "success"}), "without a candidate"),
    ],
)
def test_decide_tag_rejects_a_malformed_record(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], record: dict[str, Any], error: str
) -> None:
    _script()
    for command in (["decide-tag", "--maintainer", "boldaxolotl"], ["check-foreign-commits"]):
        assert _run(tmp_path, record, *command) == 2
        output = capsys.readouterr()
        assert output.out == ""
        assert output.err.startswith("error: evidence record: ")
        assert error in output.err


def test_decide_tag_rejects_an_unset_maintainer() -> None:
    module = _script()
    with pytest.raises(module.ReadinessError, match="maintainer"):
        module.decide(_record(), "")


def _guard_commit(
    sha: str,
    author: str | None,
    *,
    committer: str | None = "web-flow",
    verified: bool = True,
    reason: str = "valid",
    subject: str = "chore: release 1.2.10",
) -> dict[str, Any]:
    return {
        "commit": sha,
        "author": author,
        "committer": committer,
        "verified": verified,
        "verification_reason": reason,
        "subject": subject,
    }


def _guard_record(*, tag_changes: dict[str, Any] | None = None, **changes: Any) -> dict[str, Any]:
    tag = _record(
        merged=False,
        head_repository="boldaxolotl/Booley",
        candidate_in_main=False,
        **(tag_changes or {}),
    )
    record: dict[str, Any] = {
        "open": True,
        "tag": tag,
        "draft": False,
        "labels": ["release"],
        "guard_commits": [
            _guard_commit(_CANDIDATE, _APP, committer=_APP),
            _guard_commit(_UPDATE, "mergify[bot]", subject="Merge branch 'main'"),
        ],
        "branch_guard_status": None,
        "required_checks": {"ci-required": "success", "confidential-content": "success"},
        "branch_events": [],
        "event_commits": [],
    }
    return {**record, **changes}


def test_decide_approval_requires_maintainer_approval_of_the_candidate(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _script()
    release = importlib.import_module("release")

    def decide(record: dict[str, Any]) -> dict[str, str]:
        evidence = tmp_path / "guard.json"
        evidence.write_bytes(json.dumps(record).encode())
        assert (
            release.main(
                ["decide-approval", "--maintainer", "boldaxolotl", "--evidence", str(evidence)]
            )
            == 0
        )
        return dict(line.split("=", 1) for line in capsys.readouterr().out.splitlines())

    ok = decide(_guard_record())
    assert (ok["outcome"], ok["state"], ok["candidate"]) == ("approved", "success", _CANDIDATE)

    forged = _guard_commit(
        _UPDATE, "mergify[bot]", committer="someone", verified=False, reason="unsigned"
    )
    bad_cases: list[tuple[str, dict[str, Any], str]] = [
        ("draft", _guard_record(draft=True), "draft"),
        ("no-label", _guard_record(labels=[]), "release label"),
        (
            "ci-pending",
            _guard_record(
                required_checks={"ci-required": None, "confidential-content": "success"}
            ),
            "ci-required",
        ),
        (
            "cc-failed",
            _guard_record(
                required_checks={"ci-required": "success", "confidential-content": "failure"}
            ),
            "confidential-content",
        ),
        (
            "old-approval",
            _guard_record(tag_changes={"reviews": [_review(commit=_OLD)]}),
            "approved aaaaaaaaaaaa",
        ),
        ("no-approval", _guard_record(tag_changes={"reviews": []}), "has not reviewed"),
        (
            "changes-req",
            _guard_record(tag_changes={"reviews": [_review(), _review("CHANGES_REQUESTED")]}),
            "CHANGES_REQUESTED",
        ),
        (
            "dismissed",
            _guard_record(tag_changes={"reviews": [_review(), _review("DISMISSED")]}),
            "DISMISSED",
        ),
        (
            "unassociated",
            _guard_record(tag_changes={"reviews": [_review(association="NONE")]}),
            "association NONE",
        ),
        (
            "no-cand-status",
            _guard_record(tag_changes={"candidate_status": None}),
            "booley-release/candidate is missing",
        ),
        (
            "failed-cand-status",
            _guard_record(tag_changes={"candidate_status": "failure"}),
            "booley-release/candidate is failure",
        ),
        (
            "pending-cand-status",
            _guard_record(tag_changes={"candidate_status": "pending"}),
            "booley-release/candidate is pending",
        ),
        (
            "forged-mergify",
            _guard_record(guard_commits=[_guard_commit(_CANDIDATE, _APP), forged]),
            "not verified by mergify[bot]",
        ),
        (
            "timeline-foreign",
            _guard_record(event_commits=[_guard_commit(_OLD, "someone", subject="slip")]),
            "not verified by mergify[bot]",
        ),
        (
            "force-push",
            _guard_record(
                branch_events=[
                    {"event": "head_ref_force_pushed", "actor": "someone", "commit": _OLD}
                ]
            ),
            "head_ref_force_pushed",
        ),
        (
            "base-retarget",
            _guard_record(
                branch_events=[{"event": "base_ref_changed", "actor": "someone", "commit": None}]
            ),
            "base_ref_changed",
        ),
        (
            "branch-guard",
            _guard_record(branch_guard_status="failure"),
            "booley-release/branch-guard is failure",
        ),
    ]
    for label, rec, needle in bad_cases:
        res = decide(rec)
        assert (res["outcome"], res["state"]) == ("refused", "failure"), label
        assert needle in res["reason"], label

    closed = decide({"open": False})
    assert (closed["outcome"], closed["state"], closed["candidate"]) == ("closed", "failure", "")


def test_decide_foreign_commits_catches_reverted_forged_and_timeline_tampering(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _script()
    release = importlib.import_module("release")

    def decide(record: dict[str, Any]) -> dict[str, str]:
        evidence = tmp_path / "guard.json"
        evidence.write_bytes(json.dumps(record).encode())
        assert release.main(["decide-foreign-commits", "--evidence", str(evidence)]) == 0
        return dict(line.split("=", 1) for line in capsys.readouterr().out.splitlines())

    clean = decide(_guard_record())
    assert (clean["outcome"], clean["version"], clean["candidate"]) == (
        "clean",
        "1.2.10",
        _CANDIDATE,
    )

    forged = _guard_commit(_UPDATE, "mergify[bot]", verified=False, reason="unsigned")
    reverted = _guard_commit(_OLD, "someone", subject="reverted push")
    gc_missing = _guard_commit(
        _OLD, None, committer=None, verified=False, reason="missing", subject=""
    )
    cases: list[tuple[str, dict[str, Any], str]] = [
        (
            "forged",
            _guard_record(guard_commits=[_guard_commit(_CANDIDATE, _APP), forged]),
            "not verified by mergify[bot]",
        ),
        ("reverted", _guard_record(event_commits=[reverted]), "aaaaaaaaaaaa"),
        ("gc-missing", _guard_record(event_commits=[gc_missing]), "aaaaaaaaaaaa"),
        (
            "force-push",
            _guard_record(
                branch_events=[
                    {"event": "head_ref_force_pushed", "actor": "someone", "commit": _OLD}
                ]
            ),
            "head_ref_force_pushed",
        ),
        (
            "retarget",
            _guard_record(
                branch_events=[{"event": "base_ref_changed", "actor": "someone", "commit": None}]
            ),
            "base_ref_changed",
        ),
    ]
    for label, rec, needle in cases:
        res = decide(rec)
        assert res["outcome"] == "foreign", label
        assert needle in res["reason"], label

    # Full guard records with open=False or malformed required_checks fail loudly.
    bad_open = tmp_path / "bad_open.json"
    bad_open.write_text(json.dumps(_guard_record(open=False)), encoding="utf-8")
    assert release.main(["decide-foreign-commits", "--evidence", str(bad_open)]) == 2
    bad_checks = tmp_path / "bad_checks.json"
    bad_checks.write_text(
        json.dumps(_guard_record(required_checks={"ci-required": "success"})), encoding="utf-8"
    )
    assert release.main(["decide-foreign-commits", "--evidence", str(bad_checks)]) == 2
    capsys.readouterr()
