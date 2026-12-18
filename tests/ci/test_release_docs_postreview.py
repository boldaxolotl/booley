"""Contracts for the release pull request Docs post-review section and digest handover."""

from __future__ import annotations

import importlib
import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from tests.git_command_fake import GitCommandFake
from tests.subprocess_budget import run_bounded_child

_ROOT = Path(__file__).parents[2]
sys.path.insert(0, str(_ROOT / ".github/scripts"))

import release_github
from doc_change_class import ClassifierError

_DIGEST_CUTOFF = "2026-11-09T06:00:00Z"
_RELEASE1_CUTOFF = "2026-11-16T06:00:00Z"
_RELEASE2_CUTOFF = "2026-11-23T06:00:00Z"


def _postreview() -> Any:
    # Deferred import so red-proof runs against base fail each criterion test rather than collection.
    try:
        return importlib.import_module("release_docs_postreview")
    except ModuleNotFoundError as exc:
        raise AssertionError(f"release_docs_postreview module is not implemented: {exc}") from exc


def _pr(
    number: int, merged_at: str, title: str | None = None, sha: str | None = None
) -> dict[str, Any]:
    return {
        "number": number,
        "title": title or f"Change {number}",
        "url": f"https://github.com/o/r/pull/{number}",
        "mergedAt": merged_at,
        "mergeCommit": {"oid": sha or f"sha{number}"},
    }


def _issue(number: int, state: str, body: str) -> dict[str, Any]:
    return {"number": number, "state": state, "body": body}


def _release_pr(
    number: int,
    state: str,
    body: str,
    *,
    author: str | None = "booley-release",
    head_ref: str = "release/1.2.3",
    head_repo: str | None = "o/r",
) -> dict[str, Any]:
    return {
        "number": number,
        "state": state,
        "body": body,
        "author": {"login": author} if author is not None else None,
        "headRefName": head_ref,
        "headRepository": {"nameWithOwner": head_repo} if head_repo is not None else None,
    }


def _digest_body(cutoff: str, entries: list[tuple[int, str, str, str]]) -> str:
    """An earlier digest issue body: entries are (pr, kinds, reviewed mark, needed mark)."""
    lines = [f"<!-- docs-postreview-digest cutoff={cutoff} -->", "", "## Pull requests", ""]
    for pr, kinds, reviewed, needed in entries:
        lines += [
            f"### #{pr} Title",
            f"<!-- docs-postreview-digest-entry pr={pr} kinds={kinds} -->",
            "",
            f"- [{reviewed}] reviewed",
            f"- [{needed}] needed edits",
            "",
        ]
    return "\n".join(lines)


def _release_body(
    cutoff: str,
    entries: list[tuple[int, str, str, str]],
    *,
    prefix: str = "### Added\n\n- [ ] Note\n\n",
) -> str:
    """An earlier release PR body with changelog text above the Docs post-review section."""
    lines = [
        prefix.rstrip("\n"),
        "",
        "## Docs post-review",
        "",
        f"<!-- docs-postreview cutoff={cutoff} -->",
    ]
    for pr, kinds, reviewed, needed in entries:
        lines += [
            "",
            f"#### #{pr} Title",
            f"<!-- docs-postreview-entry pr={pr} kinds={kinds} -->",
            "",
            f"- [{reviewed}] reviewed",
            f"- [{needed}] needed edits",
        ]
    return "\n".join(lines) + "\n"


class FakeGh:
    """Answers GraphQL queries from canned data and records every call."""

    def __init__(
        self,
        *,
        prs: list[list[dict[str, Any]]] | None = None,
        issues: list[dict[str, Any]] | None = None,
        releases: list[dict[str, Any]] | None = None,
        pr_comments: dict[int, list[dict[str, Any]]] | None = None,
        raw_response: str | None = None,
    ) -> None:
        self.prs = prs or [[]]
        self.issues = issues or []
        self.releases = releases or []
        self.pr_comments = pr_comments or {}
        self.raw_response = raw_response
        self.calls: list[tuple[list[str], str | None]] = []
        self.pr_cursors: list[str | None] = []

    def __call__(self, args: list[str], stdin: str | None = None) -> str:
        self.calls.append((args, stdin))
        if self.raw_response is not None:
            return self.raw_response
        assert args == ["api", "graphql", "--input", "-"]
        assert stdin is not None
        payload = json.loads(stdin)
        query: str = payload["query"]
        cursor: str | None = payload["variables"].get("cursor")
        if "docs-postreview-digest" in query:
            conn = {"nodes": self.issues, "pageInfo": {"hasNextPage": False, "endCursor": None}}
            return json.dumps({"data": {"repository": {"issues": conn}}})
        if "pullRequest(number:" in query:
            number = int(payload["variables"]["number"])
            nodes = self.pr_comments.get(number, [])
            conn = {"nodes": nodes, "pageInfo": {"hasNextPage": False, "endCursor": None}}
            return json.dumps({"data": {"repository": {"pullRequest": {"comments": conn}}}})
        if '"release"' in query:
            conn = {"nodes": self.releases, "pageInfo": {"hasNextPage": False, "endCursor": None}}
            return json.dumps({"data": {"repository": {"pullRequests": conn}}})
        self.pr_cursors.append(cursor)
        index = 0 if cursor is None else int(cursor.removeprefix("c"))
        more = index + 1 < len(self.prs)
        conn = {
            "nodes": self.prs[index],
            "pageInfo": {"hasNextPage": more, "endCursor": f"c{index + 1}" if more else None},
        }
        return json.dumps({"data": {"repository": {"pullRequests": conn}}})


def _files(*files: tuple[str, str, str]) -> Any:
    def classifier(sha: str) -> dict[str, object]:
        return {
            "class": "postreview",
            "files": [
                {"path": p, "status": "modified", "class": c, "rule": r} for p, c, r in files
            ],
        }

    return classifier


_DEFAULT = _files(("docs/internals/ARCHITECTURE.md", "postreview", "default"))


def _merge_repo(tmp_path: Path) -> tuple[Path, str]:
    """A main branch with a merge commit that brings a feature branch's doc edits."""
    repo = tmp_path / "repo"
    repo.mkdir()
    env = os.environ | {
        "GIT_AUTHOR_NAME": "CI Test",
        "GIT_AUTHOR_EMAIL": "ci@example.invalid",
        "GIT_COMMITTER_NAME": "CI Test",
        "GIT_COMMITTER_EMAIL": "ci@example.invalid",
    }

    def git(*args: str) -> str:
        return run_bounded_child(
            ["git", "-C", str(repo), *args], check=True, env=env
        ).stdout.strip()

    def write(name: str, text: str) -> None:
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_bytes(text.encode("utf-8"))

    git("init", "-b", "main")
    write("CHANGELOG.md", "# Changelog\n")
    write("docs/internals/ARCHITECTURE.md", "# Architecture\n")
    git("add", "-A")
    git("commit", "-m", "base")
    git("checkout", "-b", "feature")
    write("CHANGELOG.md", "# Changelog\n\n- entry\n")
    write("docs/internals/ARCHITECTURE.md", "# Architecture\n\nMore\n")
    git("add", "-A")
    git("commit", "-m", "feature")
    git("checkout", "main")
    write("src/y.py", "y = 1\n")
    git("add", "-A")
    git("commit", "-m", "main moves")
    git("merge", "--no-ff", "feature", "-m", "Merge pull request #9")
    return repo, git("rev-parse", "HEAD")


def test_compose_release_body_keeps_exact_changelog_entry_and_renders_entries(
    tmp_path: Path,
) -> None:
    mod = _postreview()
    repo, merge = _merge_repo(tmp_path)
    pr = _pr(9, "2026-11-12T08:00:00Z", "Explain <!-- the --> thing", sha=merge)
    gh = FakeGh(prs=[[pr]])
    section = mod.build_section(
        gh, mod.default_classifier(repo), "o/r", mod.parse_cutoff(_RELEASE1_CUTOFF)
    )
    notes = "### Added\n\n- Ship release notes verbatim.\n"
    body = mod.compose_release_body(notes, section)

    assert body.startswith(f"{notes}\n## Docs post-review\n")
    assert mod.compose_release_body("Notes", section).startswith("Notes\n\n## Docs post-review\n")
    assert mod.compose_release_body("Notes\n\n", section).startswith(
        "Notes\n\n## Docs post-review\n"
    )
    assert f"<!-- docs-postreview cutoff={_RELEASE1_CUTOFF} -->" in section
    entry = section[section.index("#### #9") :]
    assert entry == (
        "#### #9 Explain &lt;!-- the --> thing\n"
        "<!-- docs-postreview-entry pr=9 kinds=default -->\n"
        "https://github.com/o/r/pull/9\n"
        "\n"
        "- `CHANGELOG.md`: `changelog`\n"
        "- `docs/internals/ARCHITECTURE.md`: `default`\n"
        "\n"
        "- [ ] reviewed\n"
        "- [ ] needed edits\n"
    )


def test_handover_from_newest_digest_to_release_pr_lists_boundary_pr_once() -> None:
    mod = _postreview()
    prs = [
        _pr(1, "2026-11-08T12:00:00Z"),
        _pr(2, _DIGEST_CUTOFF),
        _pr(3, "2026-11-09T06:00:01Z"),
        _pr(4, _RELEASE1_CUTOFF),
        _pr(5, "2026-11-16T06:00:01Z"),
        _pr(6, _RELEASE2_CUTOFF),
    ]
    digests = [
        _issue(7, "OPEN", _digest_body(_DIGEST_CUTOFF, [])),
        _issue(6, "CLOSED", _digest_body("2026-11-02T06:00:00Z", [])),
    ]
    gh1 = FakeGh(
        prs=[prs[:3], prs[3:]], issues=digests, releases=[_release_pr(10, "MERGED", "old")]
    )
    sec1 = mod.build_section(gh1, _DEFAULT, "o/r", mod.parse_cutoff(_RELEASE1_CUTOFF))
    assert gh1.pr_cursors == [None, "c1"]
    assert "#### #3 " in sec1 and "#### #4 " in sec1
    for excluded in ("#1 ", "#2 ", "#5 ", "#6 "):
        assert f"#### {excluded}" not in sec1

    gh2 = FakeGh(
        prs=[prs],
        issues=digests,
        releases=[_release_pr(10, "MERGED", "old"), _release_pr(11, "MERGED", sec1)],
    )
    sec2 = mod.build_section(gh2, _DEFAULT, "o/r", mod.parse_cutoff(_RELEASE2_CUTOFF))
    assert "#### #5 " in sec2 and "#### #6 " in sec2
    for excluded in ("#1 ", "#2 ", "#3 ", "#4 "):
        assert f"#### {excluded}" not in sec2


def test_closed_unmerged_release_pr_and_regression_cutoff_handling() -> None:
    mod = _postreview()
    digests = [_issue(7, "CLOSED", _digest_body(_DIGEST_CUTOFF, []))]
    unmerged = _release_pr(
        12, "CLOSED", _release_body(_RELEASE1_CUTOFF, [(9, "default", "x", "x")])
    )
    gh = FakeGh(prs=[[_pr(3, "2026-11-10T00:00:00Z")]], issues=digests, releases=[unmerged])
    section = mod.build_section(gh, _DEFAULT, "o/r", mod.parse_cutoff(_RELEASE1_CUTOFF))
    assert "#### #3 " in section
    assert "No earlier digest or release has a reviewed pull request yet." in section

    gh_reg = FakeGh(
        issues=digests, releases=[_release_pr(11, "MERGED", _release_body(_RELEASE2_CUTOFF, []))]
    )
    with pytest.raises(mod.PostReviewError, match="earlier than previous cut-off"):
        mod.build_section(gh_reg, _DEFAULT, "o/r", mod.parse_cutoff(_RELEASE1_CUTOFF))

    untrusted = [
        _release_pr(20, "MERGED", _release_body(_RELEASE2_CUTOFF, []), author="contributor"),
        _release_pr(
            21, "MERGED", "<!-- docs-postreview cutoff=broken -->", head_ref="codex/issue-6004"
        ),
        _release_pr(
            22, "MERGED", _release_body(_RELEASE2_CUTOFF, []), head_ref="release/not-a-version"
        ),
        _release_pr(23, "MERGED", _release_body(_RELEASE2_CUTOFF, []), head_repo="fork/r"),
    ]
    gh_untrusted = FakeGh(
        prs=[[_pr(3, "2026-11-10T00:00:00Z")]], issues=digests, releases=untrusted
    )
    trusted_sec = mod.build_section(
        gh_untrusted, _DEFAULT, "o/r", mod.parse_cutoff(_RELEASE1_CUTOFF)
    )
    assert "#### #3 " in trusted_sec


@pytest.mark.parametrize(
    ("issues", "expected"),
    [
        (
            [_issue(7, "CLOSED", _digest_body(_DIGEST_CUTOFF, []))],
            f"No docs-postreview pull request merged after {_DIGEST_CUTOFF} up to {_RELEASE1_CUTOFF}.",
        ),
        ([], f"No docs-postreview pull request merged up to {_RELEASE1_CUTOFF}."),
    ],
    ids=["after-cutoff", "no-prior-cutoff"],
)
def test_empty_window_renders_section_saying_none_merged(
    issues: list[dict[str, Any]], expected: str
) -> None:
    mod = _postreview()
    gh = FakeGh(prs=[[_pr(1, "2026-11-01T00:00:00Z")] if issues else []], issues=issues)
    section = mod.build_section(gh, _DEFAULT, "o/r", mod.parse_cutoff(_RELEASE1_CUTOFF))
    assert f"<!-- docs-postreview cutoff={_RELEASE1_CUTOFF} -->" in section
    assert expected in section
    assert "#### #" not in section


def test_edit_rate_reads_closed_digests_and_merged_releases() -> None:
    mod = _postreview()
    closed_digest = _digest_body(
        "2026-11-02T06:00:00Z",
        [(1, "default", "x", "x"), (2, "default", "X", " "), (3, "glossary", " ", "x")],
    )
    open_digest = _digest_body(_DIGEST_CUTOFF, [(4, "adr", "x", "x")])
    merged_release = _release_body(
        _RELEASE1_CUTOFF,
        [(5, "default,glossary", "x", "x"), (6, "default", "x", " "), (7, "", "x", "x")],
    ).replace("\n", "\r\n")
    closed_unmerged = _release_body(_RELEASE2_CUTOFF, [(8, "adr", "x", "x")])
    gh = FakeGh(
        prs=[[_pr(10, "2026-11-20T08:00:00Z")]],
        issues=[_issue(5, "CLOSED", closed_digest), _issue(6, "OPEN", open_digest)],
        releases=[
            _release_pr(11, "MERGED", merged_release),
            _release_pr(12, "CLOSED", closed_unmerged),
        ],
    )
    section = mod.build_section(gh, _DEFAULT, "o/r", mod.parse_cutoff(_RELEASE2_CUTOFF))
    assert "| `default` | 4 | 2 | 50% |" in section
    assert "| `glossary` | 1 | 1 | 100% |" in section
    assert "`adr`" not in section


@pytest.mark.parametrize(
    ("kind", "body"),
    [
        ("issue", "<!-- docs-postreview-digest cutoff=yesterday -->"),
        ("pull_request", "<!-- docs-postreview cutoff=yesterday -->"),
        (
            "pull_request",
            f"<!-- docs-postreview cutoff={_RELEASE1_CUTOFF} -->\n"
            f"<!-- docs-postreview cutoff={_RELEASE2_CUTOFF} -->\n",
        ),
        (
            "pull_request",
            f"<!-- docs-postreview-entry pr=1 kinds=a -->\n"
            f"<!-- docs-postreview cutoff={_RELEASE1_CUTOFF} -->\n",
        ),
        (
            "pull_request",
            _release_body(_RELEASE1_CUTOFF, [(1, "a", "x", "x")]).replace(
                "- [x] needed edits", ""
            ),
        ),
        (
            "pull_request",
            _release_body(_RELEASE1_CUTOFF, [(1, "a", "x", "x")]).replace("kinds=a", "kinds=a b"),
        ),
        (
            "pull_request",
            _release_body(_RELEASE1_CUTOFF, [(1, "a", "x", "x"), (2, "a", "x", " ")]).replace(
                "<!-- docs-postreview-entry pr=1 kinds=a -->\n", ""
            ),
        ),
        ("pull_request", "### Added\n\n- Entry\n\n## Docs post-review\n\nNo marker left.\n"),
        ("pull_request", "<!-- docs-postreview cutoff=2026-02-30T00:00:00Z -->"),
    ],
    ids=[
        "bad-digest",
        "bad-pr-cutoff",
        "dup-cutoff",
        "entry-before-cutoff",
        "missing-box",
        "bad-kinds",
        "orphan-box",
        "heading-without-cutoff",
        "invalid-calendar-date",
    ],
)
def test_parse_record_rejects_malformed_markers(kind: str, body: str) -> None:
    mod = _postreview()
    state = "CLOSED" if kind == "issue" else "MERGED"
    with pytest.raises(mod.PostReviewError, match="#7"):
        mod.parse_record({"number": 7, "state": state, "body": body}, kind=kind)


def test_parse_record_scopes_release_pr_to_section_and_validates_state() -> None:
    mod = _postreview()
    body = _release_body(
        _RELEASE1_CUTOFF,
        [(1, "default", "x", " ")],
        prefix="### Changed\n\n- Quote `<!-- docs-postreview cutoff=example -->` in changelog.\n\n",
    )
    record = mod.parse_record({"number": 7, "state": "MERGED", "body": body}, kind="pull_request")
    assert record is not None
    assert record.settled is True
    assert record.cutoff == datetime(2026, 11, 16, 6, 0, 0, tzinfo=UTC)
    assert len(record.entries) == 1

    with pytest.raises(mod.PostReviewError, match="issue state"):
        mod.parse_record({"number": 7, "body": _digest_body(_DIGEST_CUTOFF, [])}, kind="issue")
    with pytest.raises(mod.PostReviewError, match="unexpected state"):
        mod.parse_record(
            {"number": 7, "state": "MERGED", "body": _digest_body(_DIGEST_CUTOFF, [])},
            kind="issue",
        )
    with pytest.raises(mod.PostReviewError, match="unexpected state"):
        mod.parse_record({"number": 7, "state": "DRAFT", "body": body}, kind="pull_request")


@pytest.mark.parametrize(
    "response",
    [
        "not json",
        '{"errors": [{"message": "rate limited"}]}',
        '{"data": null}',
        '{"data": {"repository": {"issues": {"nodes": 1}}}}',
        '{"data": {"repository": {"issues": {"nodes": [], "pageInfo": {"endCursor": null}}}}}',
        '{"data": {"repository": {"issues": {"nodes": [], "pageInfo": {"hasNextPage": "true", "endCursor": "c1"}}}}}',
        '{"data": {"repository": {"issues": {"nodes": [], "pageInfo": {"hasNextPage": true, "endCursor": ""}}}}}',
    ],
    ids=[
        "not-json",
        "graphql-errors",
        "null-data",
        "bad-nodes",
        "missing-has-next-page",
        "non-bool-has-next-page",
        "empty-end-cursor",
    ],
)
def test_malformed_graphql_response_and_paging_bound_fail(response: str) -> None:
    mod = _postreview()
    with pytest.raises(mod.PostReviewError):
        mod.build_section(
            FakeGh(raw_response=response), _DEFAULT, "o/r", mod.parse_cutoff(_RELEASE1_CUTOFF)
        )


def test_cutoff_validation_and_runtime_errors() -> None:
    mod = _postreview()
    assert mod.parse_cutoff("2026-11-16T08:00:00.999999+02:00") == datetime(
        2026, 11, 16, 6, 0, 0, tzinfo=UTC
    )
    assert mod.parse_cutoff(None).microsecond == 0
    with pytest.raises(mod.PostReviewError, match="UTC offset"):
        mod.parse_cutoff("2026-11-16T06:00:00")
    with pytest.raises(mod.PostReviewError, match="RFC 3339"):
        mod.parse_cutoff("not-a-timestamp")

    pr = _pr(3, "2026-11-12T08:00:00Z")
    pr["mergeCommit"] = None
    with pytest.raises(mod.PostReviewError, match="pull request"):
        mod.build_section(FakeGh(prs=[[pr]]), _DEFAULT, "o/r", mod.parse_cutoff(_RELEASE1_CUTOFF))

    def broken(sha: str) -> dict[str, object]:
        raise ClassifierError("git diff failed")

    with pytest.raises(mod.PostReviewError, match="pull request #3: git diff failed"):
        mod.build_section(
            FakeGh(prs=[[_pr(3, "2026-11-12T08:00:00Z")]]),
            broken,
            "o/r",
            mod.parse_cutoff(_RELEASE1_CUTOFF),
        )

    with pytest.raises(mod.PostReviewError, match=f"more than {mod.MAX_PAGES} pages"):
        mod.build_section(
            FakeGh(prs=[[]] * (mod.MAX_PAGES + 1)),
            _DEFAULT,
            "o/r",
            mod.parse_cutoff(_RELEASE1_CUTOFF),
        )


def test_default_classifier_strips_leak_guard_keys_from_git(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod = _postreview()
    monkeypatch.setenv("BOOLEY_LEAK_GUARD_KEY_B64", "secret-key")
    monkeypatch.setenv("BOOLEY_LEAK_GUARD_KEY_DIR", str(tmp_path / "keys"))
    fake_git = GitCommandFake.install(monkeypatch)
    fake_git.answer("merge-base", returncode=0, stdout=b"abc123\n", stderr=b"")
    fake_git.answer("diff", returncode=0, stdout=b"M\0docs/user/USAGE.md\0", stderr=b"")
    fake_git.answer("show", returncode=0, stdout=b"# Usage\n\n## Commands\n", stderr=b"")

    result = mod.default_classifier(tmp_path, env=release_github._child_env())("def456")

    assert result["class"] == "postreview"
    subcommands = {cmd[1] for cmd in fake_git.commands if cmd[:1] == ["git"] and len(cmd) > 1}
    assert {"merge-base", "diff", "show"} <= subcommands
    for options in fake_git.options:
        env = options.get("env")
        assert env is not None
        assert "BOOLEY_LEAK_GUARD_KEY_B64" not in env
        assert "BOOLEY_LEAK_GUARD_KEY_DIR" not in env


def test_split_release_body_overflows_into_comments_and_roundtrips_edit_rates() -> None:
    mod = _postreview()
    prs = [
        _pr(1, "2026-11-10T00:00:00Z", "First doc change"),
        _pr(2, "2026-11-11T00:00:00Z", "Second doc change"),
        _pr(3, "2026-11-12T00:00:00Z", "Third doc change"),
        _pr(4, "2026-11-13T00:00:00Z", "Fourth doc change"),
    ]
    gh1 = FakeGh(prs=[prs])
    section = mod.build_section(gh1, _DEFAULT, "o/r", mod.parse_cutoff(_RELEASE1_CUTOFF))
    notes = "### Added\n\n- Exact release notes.\n"
    full = mod.compose_release_body(notes, section)
    assert mod.split_release_body(notes, section, max_body_chars=len(full)) == (full, ())

    limit = full.index("#### #2") + 80
    body, comments = mod.split_release_body(notes, section, max_body_chars=limit)
    assert body.startswith(f"{notes}\n## Docs post-review\n")
    assert len(body) <= limit
    assert len(comments) >= 1
    assert all(len(c) <= limit for c in comments)
    assert f"<!-- docs-postreview-continued parts={len(comments)} -->" in body

    body_zero, comments_zero = mod.split_release_body(
        notes, section, max_body_chars=full.index("#### #1") + 110
    )
    assert "#### #1" not in body_zero and "#### #1" in comments_zero[0]

    ticked_body = body.replace("- [ ] reviewed", "- [x] reviewed", 1)
    ticked_comments = [
        {"author": {"login": "contributor"}, "body": comments[0].replace("- [ ]", "- [x]")},
        *[
            {
                "author": {"login": "booley-release"},
                "body": c.replace("- [ ] reviewed", "- [x] reviewed").replace(
                    "- [ ] needed edits", "- [x] needed edits", 1
                ),
            }
            for c in comments
        ],
    ]
    gh2 = FakeGh(
        prs=[[]],
        releases=[_release_pr(11, "MERGED", ticked_body)],
        pr_comments={11: ticked_comments},
    )
    sec2 = mod.build_section(gh2, _DEFAULT, "o/r", mod.parse_cutoff(_RELEASE2_CUTOFF))
    assert f"| `default` | 4 | {len(comments)} |" in sec2


def test_split_and_continuation_reject_impossible_limits_and_bad_comments() -> None:
    mod = _postreview()
    section = mod.build_section(
        FakeGh(prs=[[_pr(1, "2026-11-10T00:00:00Z")]]),
        _DEFAULT,
        "o/r",
        mod.parse_cutoff(_RELEASE1_CUTOFF),
    )
    with pytest.raises(mod.PostReviewError, match="even without docs post-review entries"):
        mod.split_release_body("Notes\n", section, max_body_chars=100)

    body, comments = mod.split_release_body("Notes\n", section, max_body_chars=len(section) - 5)
    node = {"number": 9, "state": "MERGED", "body": body}
    with pytest.raises(mod.PostReviewError, match="missing docs post-review continuation"):
        mod.parse_record(node, kind="pull_request", comments=[])
    bad_cut = comments[0].replace(_RELEASE1_CUTOFF, _RELEASE2_CUTOFF)
    with pytest.raises(mod.PostReviewError, match="does not match pull request"):
        mod.parse_record(
            node,
            kind="pull_request",
            comments=[{"author": {"login": "booley-release"}, "body": bad_cut}],
        )
    dup = {"author": {"login": "booley-release"}, "body": comments[0]}
    with pytest.raises(mod.PostReviewError, match="duplicate"):
        mod.parse_record(node, kind="pull_request", comments=[dup, dup])
