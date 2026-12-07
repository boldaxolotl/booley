"""Build the release pull request's Docs post-review section and handle digest handover.

Reads historical ``docs-postreview-digest`` issues and earlier ``MERGED`` ``release``
pull requests via GitHub GraphQL, selects ``docs-postreview`` pull requests merged in
``(previous cut-off, cut-off]``, classifies their doc files against the local checkout,
and renders the ``## Docs post-review`` section with per-kind edit rates.
"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from doc_change_class import ClassifierError, Rules, classify, load_rules

from booley.core.boundary import require_dict, require_int, require_list, require_str
from booley.core.timefmt import parse_timestamp, rfc3339_from_datetime

MAX_PAGES = 100  # 100 nodes per page: far above any real count, so a loop cannot run away
_CUTOFF = re.compile(
    r"<!-- docs-postreview(?:-digest)? cutoff=(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ) -->"
)
_ENTRY = re.compile(r"<!-- docs-postreview(?:-digest)?-entry pr=(\d+) kinds=(\S*) -->")
_REVIEWED = re.compile(r"^- \[([ xX])\] reviewed$", re.MULTILINE)
_NEEDED = re.compile(r"^- \[([ xX])\] needed edits$", re.MULTILINE)

_PR_QUERY = """
query($owner: String!, $name: String!, $cursor: String) {
  repository(owner: $owner, name: $name) {
    pullRequests(states: MERGED, labels: ["docs-postreview"], baseRefName: "main", first: 100,
        after: $cursor, orderBy: {field: CREATED_AT, direction: ASC}) {
      nodes { number title url mergedAt mergeCommit { oid } }
      pageInfo { hasNextPage endCursor }
    }
  }
}
"""
_ISSUE_QUERY = """
query($owner: String!, $name: String!, $cursor: String) {
  repository(owner: $owner, name: $name) {
    issues(labels: ["docs-postreview-digest"], states: [OPEN, CLOSED], first: 100, after: $cursor) {
      nodes { number state body }
      pageInfo { hasNextPage endCursor }
    }
  }
}
"""
_RELEASE_PR_QUERY = """
query($owner: String!, $name: String!, $cursor: String) {
  repository(owner: $owner, name: $name) {
    pullRequests(states: MERGED, labels: ["release"], baseRefName: "main", first: 100,
        after: $cursor, orderBy: {field: CREATED_AT, direction: ASC}) {
      nodes { number state body }
      pageInfo { hasNextPage endCursor }
    }
  }
}
"""

Gh = Callable[[list[str], str | None], str]
ClassifyPr = Callable[[str], dict[str, object]]


class PostReviewError(ValueError):
    """A read, parse, or classification failure while building the Docs post-review section."""


@dataclass(frozen=True)
class Entry:
    pr: int
    kinds: tuple[str, ...]
    reviewed: bool
    needed: bool


@dataclass(frozen=True)
class PostReviewRecord:
    kind: str
    number: int
    settled: bool
    cutoff: datetime
    entries: tuple[Entry, ...]


@dataclass(frozen=True)
class Pr:
    number: int
    title: str
    url: str
    merged_at: datetime
    sha: str


def parse_cutoff(raw: str | None) -> datetime:
    """Parse an explicit-offset RFC 3339 timestamp to second-resolution UTC, or now."""
    if raw is None:
        return datetime.now(UTC).replace(microsecond=0)
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError as error:
        raise PostReviewError(f"cut-off is not an RFC 3339 timestamp: {error}") from error
    if parsed.tzinfo is None:
        raise PostReviewError(f"cut-off must include a UTC offset: {raw!r}")
    return parsed.astimezone(UTC).replace(microsecond=0)


def _nodes(gh: Gh, repo: str, query: str, field: str) -> list[dict[str, Any]]:
    """Read every node of a GraphQL connection, following its item cursors."""
    owner, sep, name = repo.partition("/")
    if not owner or not sep or not name:
        raise PostReviewError(f"invalid repository name: {repo!r}")
    found: list[dict[str, Any]] = []
    cursor: str | None = None
    for _ in range(MAX_PAGES):
        payload = json.dumps(
            {"query": query, "variables": {"owner": owner, "name": name, "cursor": cursor}}
        )
        try:
            data = require_dict(
                json.loads(gh(["api", "graphql", "--input", "-"], payload)), field="response"
            )
            if data.get("errors"):
                raise ValueError(f"GraphQL errors: {data['errors']}")
            repository = require_dict(
                require_dict(data.get("data"), field="data").get("repository")
            )
            connection = require_dict(repository.get(field), field=field)
            found += [
                require_dict(n, field=f"{field} node")
                for n in require_list(connection.get("nodes"))
            ]
            page = require_dict(connection.get("pageInfo"), field="pageInfo")
            more, cursor = page.get("hasNextPage") is True, page.get("endCursor")
            if more and not isinstance(cursor, str):
                raise ValueError("pageInfo.endCursor must be a string while hasNextPage")
        except ValueError as error:
            raise PostReviewError(f"unreadable GitHub {field} response: {error}") from error
        if not more:
            return found
    raise PostReviewError(f"GitHub {field} has more than {MAX_PAGES} pages")


def _parse_entries(section: str, bad: Callable[[str], PostReviewError]) -> tuple[Entry, ...]:
    markers = list(_ENTRY.finditer(section))
    raw_entries = section.count("<!-- docs-postreview-entry") + section.count(
        "<!-- docs-postreview-digest-entry"
    )
    if len(markers) != raw_entries:
        raise bad("an entry marker is malformed")
    if len(_REVIEWED.findall(section)) != len(markers) or len(_NEEDED.findall(section)) != len(
        markers
    ):
        raise bad("a checkbox is not under an entry marker")
    entries: list[Entry] = []
    for i, marker in enumerate(markers):
        end = markers[i + 1].start() if i + 1 < len(markers) else len(section)
        segment = section[marker.end() : end]
        reviewed, needed = _REVIEWED.findall(segment), _NEEDED.findall(segment)
        if len(reviewed) != 1 or len(needed) != 1:
            raise bad(f"entry for #{marker.group(1)} needs one reviewed and one needed edits box")
        kinds = tuple(k for k in marker.group(2).split(",") if k)
        entries.append(Entry(int(marker.group(1)), kinds, reviewed[0] != " ", needed[0] != " "))
    return tuple(entries)


def parse_record(node: dict[str, Any], *, kind: str) -> PostReviewRecord | None:
    """Read an earlier digest issue or release PR; return None for pre-#6004 release PRs."""
    label = "issue" if kind == "issue" else "pull request"
    try:
        number = require_int(node.get("number"), field=f"{label} number")
    except ValueError as error:
        raise PostReviewError(f"unreadable {label} node: {error}") from error
    body = str(node.get("body") or "").replace("\r\n", "\n").replace("\r", "\n")

    def bad(message: str) -> PostReviewError:
        return PostReviewError(f"{label} #{number}: {message}")

    if kind == "pull_request" and "<!-- docs-postreview" not in body:
        return None
    cutoffs = list(_CUTOFF.finditer(body))
    raw_cutoffs = body.count("<!-- docs-postreview cutoff=") + body.count(
        "<!-- docs-postreview-digest cutoff="
    )
    if len(cutoffs) == 0:
        raise bad("no docs post-review cut-off marker")
    if len(cutoffs) > 1 or len(cutoffs) != raw_cutoffs:
        raise bad("multiple or malformed docs post-review cut-off markers")
    cutoff_match = cutoffs[0]
    before = body[: cutoff_match.start()]
    if "<!-- docs-postreview-entry" in before or "<!-- docs-postreview-digest-entry" in before:
        raise bad("an entry marker appears before the cut-off marker")
    entries = _parse_entries(body[cutoff_match.end() :], bad)
    settled = node.get("state") == ("CLOSED" if kind == "issue" else "MERGED")
    return PostReviewRecord(kind, number, settled, parse_timestamp(cutoff_match.group(1)), entries)


def edit_rates(records: list[PostReviewRecord]) -> dict[str, tuple[int, int]]:
    """Per kind, (reviewed PRs, those that needed edits) from settled digests and releases."""
    counts: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    for record in records:
        for entry in record.entries if record.settled else ():
            for kind in entry.kinds if entry.reviewed else ():
                counts[kind][0] += 1
                counts[kind][1] += entry.needed
    return {kind: (reviewed, needed) for kind, (reviewed, needed) in sorted(counts.items())}


def _pr(node: dict[str, Any]) -> Pr:
    commit = require_dict(node.get("mergeCommit"), field="mergeCommit")
    return Pr(
        require_int(node.get("number"), field="number"),
        str(node.get("title") or ""),
        require_str(node, "url"),
        parse_timestamp(require_str(node, "mergedAt")),
        require_str(commit, "oid"),
    )


def merged_prs(gh: Gh, repo: str, previous: datetime | None, cutoff: datetime) -> list[Pr]:
    """The labeled merged PRs with previous < mergedAt <= cutoff, oldest first."""
    try:
        prs = [_pr(node) for node in _nodes(gh, repo, _PR_QUERY, "pullRequests")]
    except ValueError as error:
        raise PostReviewError(f"unreadable pull request: {error}") from error
    kept = [
        p for p in prs if (previous is None or previous < p.merged_at) and p.merged_at <= cutoff
    ]
    return sorted(kept, key=lambda p: (p.merged_at, p.number))


def _files(result: dict[str, object]) -> list[tuple[str, str, str]]:
    try:
        rows = [require_dict(f) for f in require_list(result.get("files"), field="files")]
        return [
            (require_str(f, "path"), require_str(f, "class"), require_str(f, "rule")) for f in rows
        ]
    except ValueError as error:
        raise PostReviewError(f"unreadable classifier result: {error}") from error


def _text(value: str) -> str:
    """One line with no comment opener, so it cannot forge a post-review marker."""
    return " ".join(value.split()).replace("<", "&lt;")


def _entry(pr: Pr, files: list[tuple[str, str, str]]) -> str:
    kinds = sorted({rule for _, cls, rule in files if cls != "none"})
    lines = [
        f"#### #{pr.number} {_text(pr.title)}",
        f"<!-- docs-postreview-entry pr={pr.number} kinds={','.join(kinds)} -->",
        pr.url,
        "",
        *(f"- `{_text(path)}`: `{rule}`" for path, _, rule in sorted(files)),
        "",
        "- [ ] reviewed",
        "- [ ] needed edits",
    ]
    return "\n".join(lines) + "\n"


def _rate_section(rates: dict[str, tuple[int, int]]) -> str:
    if not rates:
        return "No earlier digest or release has a reviewed pull request yet.\n"
    rows = ["| Kind | Reviewed PRs | Needed edits | Share |", "| --- | --- | --- | --- |"]
    for kind, (reviewed, needed) in rates.items():
        share = (200 * needed + reviewed) // (2 * reviewed)  # round half up
        rows.append(f"| `{kind}` | {reviewed} | {needed} | {share}% |")
    return "\n".join(rows) + "\n"


def render_section(
    entries: list[tuple[Pr, list[tuple[str, str, str]]]],
    previous: datetime | None,
    cutoff: datetime,
    rates: dict[str, tuple[int, int]],
) -> str:
    """Render the ``## Docs post-review`` section for a release pull request."""
    since = rfc3339_from_datetime(previous) if previous else "the first labeled merge"
    cut = rfc3339_from_datetime(cutoff)
    if entries:
        pr_block = "\n".join(_entry(pr, files) for pr, files in entries)
    else:
        after = f"after {rfc3339_from_datetime(previous)} " if previous else ""
        pr_block = f"No docs-postreview pull request merged {after}up to {cut}.\n"
    body = [
        "## Docs post-review",
        "",
        f"<!-- docs-postreview cutoff={cut} -->",
        "Docs of the pull requests below merged without the maintainer's pre-merge "
        f"sign-off between {since} and {cut}.",
        "",
        "### Maintainer steps",
        "",
        "1. For each pull request below, read its doc files and tick `reviewed`.",
        "2. Tick `needed edits` when the docs needed an edit. File a ticket for each "
        "correction and name the pull request in it.",
        "3. When the same mistake repeats, amend `docs/internals/DOCS_PRINCIPLES.md`, "
        "or `docs/internals/USER_DOCS_PRINCIPLES.md` for a rule only user docs follow.",
        "4. Merge this release pull request once every box is settled. Closed digests and "
        "merged release pull requests feed the edit rate.",
        "",
        "Edit only the boxes; the hidden markers must stay.",
        "",
        "### Edit rate",
        "",
        _rate_section(rates),
        "### Pull requests",
        "",
        pr_block,
    ]
    return "\n".join(body)


def compose_release_body(notes: str, section: str) -> str:
    """Keep *notes* byte-for-byte as the prefix and append *section* after a blank line."""
    sep = "" if notes.endswith("\n\n") else ("\n" if notes.endswith("\n") else "\n\n")
    return f"{notes}{sep}{section}"


def default_classifier(repo: Path, *, env: Mapping[str, str] | None = None) -> ClassifyPr:
    """Classify a merged PR commit inside *repo* using the checked-in rules."""
    rules_path = Path(__file__).with_name("doc_change_rules.toml")
    loaded: Rules | None = None

    def classify_sha(sha: str) -> dict[str, object]:
        nonlocal loaded
        if loaded is None:
            loaded = load_rules(rules_path)
        return classify(loaded, f"{sha}^1", sha, cwd=repo, env=env)

    return classify_sha


def build_section(gh: Gh, classify_pr: ClassifyPr, repo: str, cutoff: datetime) -> str:
    """Read earlier digests and merged releases, classify window PRs, and render the section."""
    if cutoff.tzinfo is None:
        raise PostReviewError("cut-off must be timezone-aware")
    cutoff = cutoff.astimezone(UTC).replace(microsecond=0)
    digests = [
        record
        for node in _nodes(gh, repo, _ISSUE_QUERY, "issues")
        if (record := parse_record(node, kind="issue")) is not None
    ]
    releases = [
        record
        for node in _nodes(gh, repo, _RELEASE_PR_QUERY, "pullRequests")
        if node.get("state") == "MERGED"
        and (record := parse_record(node, kind="pull_request")) is not None
    ]
    previous = (
        max(r.cutoff for r in releases)
        if releases
        else max((d.cutoff for d in digests), default=None)
    )
    if previous is not None and cutoff < previous:
        raise PostReviewError(
            f"cut-off {rfc3339_from_datetime(cutoff)} is earlier than previous cut-off "
            f"{rfc3339_from_datetime(previous)}"
        )
    prs = merged_prs(gh, repo, previous, cutoff)
    entries: list[tuple[Pr, list[tuple[str, str, str]]]] = []
    for pr in prs:
        try:
            entries.append((pr, _files(classify_pr(pr.sha))))
        except ClassifierError as error:
            raise PostReviewError(f"pull request #{pr.number}: {error}") from error
    return render_section(entries, previous, cutoff, edit_rates([*digests, *releases]))
