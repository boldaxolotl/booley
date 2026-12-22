"""Plan the reviews of a commit and write its Review Run (issue #3272).

A Review Run is the JSON document ``booley review`` stores for one discovery run of a
commit (or, with ``--verify``, one verify run of a fix commit): every Declared Review that
had a changed file, what it found, and the Base the change was taken from. This module
holds the pure parts: which reviews a change needs (one per distinct review, however many
Targets declare it), the documents, their storage, and which commits are Reviewed. It runs
no Reviewer and prints nothing.
"""

from __future__ import annotations

import json
import re
import secrets
from collections.abc import Collection, Mapping
from dataclasses import asdict, dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from booley.core import booley_dir_parts
from booley.core.atomic_files import atomic_replace_bytes, atomic_write_json
from booley.core.booley_dir import common_path
from booley.core.file_hash import file_sha256
from booley.core.timefmt import compact_utc_now
from booley.evidence.review_vocabulary import OPEN_STATUSES
from booley.measurement.base import Base
from booley.review.review_resolution import DeclaredReview
from booley.specialists.review_contract import reviewable
from booley.specialists.reviewer import at_or_above

SCHEMA_VERSION = 1
DISCOVERY_KIND = "discovery"
VERIFY_KIND = "verify"
NOT_NEEDED = "not-needed"
PASS = "pass"
OPEN = "open"
ERROR = "error"
NOTHING_TO_REVIEW = "nothing-to-review"
UNREVIEWED_CHANGES = "unreviewed-changes"  # a verify run's outcome
# How a verify run read a file changed since its discovery commit.
RECHECKED = "re-checked"
UNREVIEWED = "unreviewed"
UNCOVERED = "uncovered"
# The temporary roots a Reviewer may spell in an absolute finding path: the exported
# commit, and the Specialist's snapshot of it.
_EXPORT_ROOT = re.compile(r"^.*?/booley-(?:review-[^/]+/checkout|specialist-ro-[^/]+/workspace)/")


@dataclass(frozen=True)
class TargetFiles:
    """One Target's share of a review: its reviewable files, and whether a change needs it."""

    target: str  # identity (vlnv#name)
    files: tuple[str, ...]
    needed: bool


@dataclass(frozen=True)
class PlannedReview:
    """One distinct review: the Targets that declare it and the files one run covers."""

    role: str
    focus: str
    spec: str | None
    resolve: str
    targets: tuple[TargetFiles, ...]
    spec_digest: str | None = None  # "sha256:<hex>" of the spec file's bytes, null without one

    @property
    def needed(self) -> bool:
        return any(target.needed for target in self.targets)

    @property
    def files(self) -> tuple[str, ...]:
        """The union of the files of the Targets that need the review."""
        return tuple(sorted({f for t in self.targets if t.needed for f in t.files}))


@dataclass(frozen=True)
class ReviewResult:
    """What one planned review found; ``not-needed`` reviews carry nothing."""

    outcome: str
    introduced: tuple[dict[str, Any], ...] = ()
    pre_existing: tuple[dict[str, Any], ...] = ()
    error: str | None = None


@dataclass(frozen=True)
class RunFacts:
    """What a Review Run document records besides its reviews."""

    run_id: str
    started_at: str
    finished_at: str
    commit: str
    base: Base
    changed_files: tuple[str, ...]  # paths changed since the Base, deleted files included
    reviews: tuple[tuple[PlannedReview, ReviewResult], ...]
    message: str  # the commit message
    rules_changed: tuple[str, ...]  # review rules changed since the Base, as declared
    earlier: tuple[tuple[str, str], ...]  # (run id, outcome) of earlier discovery runs
    lost_coverage: tuple[dict[str, Any], ...]  # see ``lost_coverage``
    base_error: str | None  # why the Base's Declared Reviews could not be compared


def new_run_id() -> str:
    """A run id that sorts by start time, to the microsecond, and does not repeat."""
    return f"{compact_utc_now(microseconds=True)}-{secrets.token_hex(3)}"


def spec_digest(checkout: Path, spec: str | None) -> str | None:
    """``sha256:<hex>`` of the bytes of *spec* in *checkout*; null without a spec."""
    if spec is None:
        return None
    return "sha256:" + file_sha256(checkout / spec)


def plan_reviews(
    declared: Mapping[str, Collection[DeclaredReview]],
    changed: Collection[str],
    checkout: Path | None = None,
) -> list[PlannedReview]:
    """Group the Targets' reviews by what they ask the Reviewer, and mark the needed ones.

    A Target needs a review when one of the review's reviewable files changed, so two
    Targets that share a changed file share one run of the same review. With *checkout*,
    each review records the digest of its spec file there.
    """
    groups: dict[tuple[str, str, str | None, str], list[TargetFiles]] = {}
    for target in sorted(declared):
        for review in declared[target]:
            files = tuple(sorted(f for f in review.files if reviewable(f, review.role)))
            needed = any(f in changed for f in files)
            key = (review.role, review.focus, review.spec, review.resolve)
            groups.setdefault(key, []).append(TargetFiles(target, files, needed))
    return [
        PlannedReview(
            role,
            focus,
            spec,
            resolve,
            tuple(targets),
            spec_digest(checkout, spec) if checkout is not None else None,
        )
        for (role, focus, spec, resolve), targets in sorted(
            groups.items(), key=lambda item: (item[0][0], item[0][1], item[0][2] or "", item[0][3])
        )
    ]


_ReviewKey = tuple[str, str, str | None]  # role, focus, spec


def _coverage(
    declared: Mapping[str, Collection[DeclaredReview]], path: str
) -> dict[_ReviewKey, str]:
    """Per review of *declared* that covers *path*, its strictest ``resolve`` across Targets."""
    covered: dict[_ReviewKey, str] = {}
    for reviews in declared.values():
        for review in reviews:
            key = (review.role, review.focus, review.spec)
            if path in review.files and reviewable(path, review.role):
                kept = covered.get(key)
                if kept is None or at_or_above(kept, review.resolve):
                    covered[key] = review.resolve
    return covered


def lost_coverage(
    base: Mapping[str, Collection[DeclaredReview]],
    head: Mapping[str, Collection[DeclaredReview]],
    changed: Collection[str],
) -> tuple[dict[str, Any], ...]:
    """The reviews a changed file had at the Base and no longer has at the same ``resolve``.

    A review is its role, focus and spec; the head keeps it when it covers the file at the
    Base's ``resolve`` or a stricter one. ``now`` is the laxer ``resolve`` the head still
    covers the file at, null when no review of that kind covers it.
    """
    lost: list[dict[str, Any]] = []
    for path in sorted(changed):
        now = _coverage(head, path)
        for key, resolve in sorted(
            _coverage(base, path).items(),
            key=lambda item: (item[0][0], item[0][1], item[0][2] or ""),
        ):
            if key not in now or not at_or_above(resolve, now[key]):
                role, focus, spec = key
                lost.append(
                    {
                        "path": path,
                        "role": role,
                        "focus": focus,
                        "spec": spec,
                        "resolve": resolve,
                        "now": now.get(key),
                    }
                )
    return tuple(lost)


def run_outcome(results: Collection[ReviewResult]) -> str:
    """The Review Run's outcome: the worst of its reviews'."""
    outcomes = {result.outcome for result in results}
    for worst in (ERROR, OPEN, PASS):
        if worst in outcomes:
            return worst
    return NOTHING_TO_REVIEW


def exit_code_of(outcome: str) -> int:
    """0 when nothing is open, 2 when a review errored.

    1 when a finding is open or a fix commit changed a covered file no review read.
    """
    return {ERROR: 2, OPEN: 1, UNREVIEWED_CHANGES: 1}.get(outcome, 0)


def _since_discovery(
    changed: Collection[str], findings: Collection[str], covered: Collection[str]
) -> list[dict[str, str]]:
    """Each path of *changed*, sorted, with how the verify run read it.

    *findings* holds the files of the re-checked findings as the Reviewer wrote them: with
    ``./``, backslashes, or absolute inside an export that no longer exists. An absolute
    path outside such an export names no changed file. Any other file of *covered* (the
    Declared Reviews' files) is unreviewed.
    """
    rechecked = {
        _EXPORT_ROOT.sub("", str(PurePosixPath(written.replace("\\", "/"))))
        for written in findings
    }

    def mark(path: str) -> str:
        if path in rechecked:
            return RECHECKED
        return UNREVIEWED if path in covered else UNCOVERED

    return [{"path": path, "read": mark(path)} for path in sorted(changed)]


def unread_reason(run: Mapping[str, Any]) -> str:
    """Why unread changes keep a verify *run* from making a Reviewed Commit; else empty.

    Either its fix commits changed a covered file no review read, or it passed without
    recording what they changed (stored by an earlier release, #7925). A failed run says
    so itself.
    """
    if run.get("kind") != VERIFY_KIND or run.get("outcome") == ERROR:
        return ""
    if "since_discovery" not in run:
        if run.get("outcome") != PASS:
            return ""
        return (
            f"verify Review Run {run.get('run_id', '?')} does not record what its fix commits "
            "changed; run booley review --verify again"
        )
    files = [e["path"] for e in run["since_discovery"] if e["read"] == UNREVIEWED]
    return f"fix commits changed files no review read: {', '.join(files)}" if files else ""


def coverage_reason(run: Mapping[str, Any]) -> str:
    """Why lost review coverage keeps *run* from making a Reviewed Commit; else empty.

    Either it lost the coverage of a changed file, or it passed without recording coverage
    (stored by an earlier release, #7936). A failed run says so itself.
    """
    if run.get("lost_coverage"):
        return "review coverage reduced"
    if "lost_coverage" in run or run.get("outcome") != PASS:
        return ""
    command = "booley review --verify" if run.get("kind") == VERIFY_KIND else "booley review"
    return (
        f"{run.get('kind', '?')} Review Run {run.get('run_id', '?')} does not record review "
        f"coverage; run {command} again"
    )


def review_document(facts: RunFacts) -> dict[str, Any]:
    """The Review Run document of *facts*."""
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": DISCOVERY_KIND,
        "run_id": facts.run_id,
        "started_at": facts.started_at,
        "finished_at": facts.finished_at,
        "commit": facts.commit,
        "message": facts.message,
        "rules_changed": list(facts.rules_changed),
        "lost_coverage": list(facts.lost_coverage),
        "coverage_base_error": facts.base_error,
        "base": asdict(facts.base),  # the choice is a StrEnum: JSON writes its wording
        "changed_files": list(facts.changed_files),
        "earlier_discovery": [{"run_id": i, "outcome": o} for i, o in facts.earlier],
        "reviews": [
            {
                "role": planned.role,
                "focus": planned.focus,
                "spec": planned.spec,
                "resolve": planned.resolve,
                "spec_digest": planned.spec_digest,
                "targets": [asdict(target) for target in planned.targets],
                "outcome": result.outcome,
                "introduced": list(result.introduced),
                "pre_existing": list(result.pre_existing),
                "error": result.error,
            }
            for planned, result in facts.reviews
        ],
        "outcome": run_outcome([result for _, result in facts.reviews]),
    }


def store_review_run(main_booley_dir: Path, document: dict[str, Any], markdown: str) -> Path:
    """Write *markdown* and then *document* under ``common/reviews/<commit>/<run id>``.

    Earlier runs stay.

    The JSON is the source of truth: a failure between the two writes leaves a Markdown file
    no loader reads. Returns the JSON path.
    """
    path = (
        common_path(main_booley_dir, booley_dir_parts.REVIEW_RUNS)
        / document["commit"]
        / f"{document['run_id']}.json"
    )
    atomic_replace_bytes(path.with_suffix(".md"), markdown.encode("utf-8"), mode=0o644)
    atomic_write_json(path, document)
    return path


Declaration = tuple[str, str, str | None, str, str | None, tuple[tuple[str, tuple[str, ...]], ...]]


def review_declarations(planned: Collection[PlannedReview]) -> frozenset[Declaration]:
    """What each planned review covers: role, focus, spec and its digest, resolve, Target files."""
    return frozenset(
        (
            review.role,
            review.focus,
            review.spec,
            review.resolve,
            review.spec_digest,
            tuple(sorted((target.target, target.files) for target in review.targets)),
        )
        for review in planned
    )


def review_declarations_of(document: Mapping[str, Any]) -> frozenset[Declaration]:
    """The declarations of a stored discovery run, comparable with ``review_declarations``."""
    return frozenset(
        (
            review["role"],
            review["focus"],
            review["spec"],
            review["resolve"],
            review.get("spec_digest"),
            tuple(
                sorted((target["target"], tuple(target["files"])) for target in review["targets"])
            ),
        )
        for review in document["reviews"]
    )


def open_finding_ids(document: Mapping[str, Any]) -> dict[int, frozenset[str]]:
    """Per review index of a run, the IDs of its introduced findings that are still open."""
    return {
        index: ids
        for index, review in enumerate(document["reviews"])
        if (
            ids := frozenset(
                r["finding_id"] for r in review["introduced"] if r["status"] in OPEN_STATUSES
            )
        )
    }


@dataclass(frozen=True)
class VerifiedReview:
    """One discovery review re-checked: the stored review, what the Reviewer said, the waivers."""

    review: Mapping[str, Any]
    result: ReviewResult
    waivers: tuple[dict[str, Any], ...]


@dataclass(frozen=True)
class VerifyFacts:
    """What a verify run document records."""

    run_id: str
    started_at: str
    finished_at: str
    commit: str
    base: Base
    discovery: Mapping[str, Any]  # the discovery run being verified
    commits: tuple[str, ...]  # after the discovery commit, up to ``commit``, oldest first
    reviews: tuple[VerifiedReview, ...]
    message: str  # the commit message
    rules_changed: tuple[str, ...]  # review rules changed since the Base, as declared
    changed_files: tuple[str, ...]  # paths changed since the Base, up to ``commit``
    since_discovery: tuple[str, ...]  # paths changed since the discovery commit
    covered: frozenset[str]  # every file of the Declared Reviews at ``commit``
    lost_coverage: tuple[dict[str, Any], ...]  # see ``lost_coverage``
    base_error: str | None  # why the Base's Declared Reviews could not be compared


def verify_document(facts: VerifyFacts) -> dict[str, Any]:
    """The verify Review Run document of *facts*: it adds no finding to the discovery run's."""
    rechecked = [  # the findings verify was asked about: every open one
        row["file"]
        for review in facts.discovery["reviews"]
        for row in review["introduced"]
        if row["status"] in OPEN_STATUSES
    ]
    since = _since_discovery(facts.since_discovery, rechecked, facts.covered)
    outcome = run_outcome([item.result for item in facts.reviews])
    if outcome != ERROR and any(entry["read"] == UNREVIEWED for entry in since):
        outcome = UNREVIEWED_CHANGES
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": VERIFY_KIND,
        "run_id": facts.run_id,
        "started_at": facts.started_at,
        "finished_at": facts.finished_at,
        "commit": facts.commit,
        "message": facts.message,
        "rules_changed": list(facts.rules_changed),
        "changed_files": list(facts.changed_files),
        "lost_coverage": list(facts.lost_coverage),
        "coverage_base_error": facts.base_error,
        "base": asdict(facts.base),
        "discovery": {"commit": facts.discovery["commit"], "run_id": facts.discovery["run_id"]},
        "commits": list(facts.commits),
        "since_discovery": since,
        "reviews": [
            {
                **{k: item.review[k] for k in ("role", "focus", "spec", "resolve", "targets")},
                "outcome": item.result.outcome,
                "introduced": list(item.result.introduced),
                "waivers": list(item.waivers),
                "error": item.result.error,
            }
            for item in facts.reviews
        ],
        "outcome": outcome,
    }


def load_review_runs(main_booley_dir: Path, commit: str) -> list[tuple[Path, dict[str, Any]]]:
    """The stored runs of *commit*, oldest first; a malformed file raises ``ValueError``."""
    runs: list[tuple[Path, dict[str, Any]]] = []
    for path in sorted(
        (booley_dir_parts.REVIEW_RUNS.under(main_booley_dir) / commit).glob("*.json")
    ):
        try:
            document: Any = json.loads(path.read_bytes())
        except (OSError, ValueError) as exc:
            raise ValueError(f"Review Run {path.name} cannot be read: {exc}") from exc
        if not isinstance(document, dict) or document.get("schema_version") != SCHEMA_VERSION:
            raise ValueError(
                f"Review Run {path.name} is not a schema version {SCHEMA_VERSION} run"
            )
        runs.append((path, document))  # pyright: ignore[reportUnknownArgumentType]
    return runs


def requested_base(run: Mapping[str, Any]) -> str | None:
    """The Base commit of *run* when its caller named one; ``None`` for the default Base."""
    base = run["base"]
    return None if base["requested"] is None else base["commit"]


def deciding_run(
    runs: Collection[tuple[Path, dict[str, Any]]], *, of_requested_base: bool = False
) -> tuple[Path, dict[str, Any], bool] | None:
    """The stored run that decides whether its commit is Reviewed; ``None`` without one.

    The run against the default Base stored last decides, discovery or verify: discovery is
    not reproducible, so an earlier clean run must not outweigh a later open one, nor an
    earlier passing verify a later discovery. A run against a requested Base never decides:
    its Base is a scope choice (ADR 0091). A run is stored as it finishes; the run id (its
    start) breaks a tie. With *of_requested_base* it picks among the requested-Base runs
    instead, only so that the caller can name one: such a run is never a Reviewed verdict.
    Returns its file, its document, and whether the commit is Reviewed: a review ran and left
    nothing open. A verify run must also record what its fix commits changed (#7925), and
    every run its review coverage (#7936); one stored by an earlier release does not.
    """
    eligible = [
        item for item in runs if (requested_base(item[1]) is not None) == of_requested_base
    ]
    if not eligible:
        return None
    path, run = max(eligible, key=lambda item: (item[1]["finished_at"], item[1]["run_id"]))
    reviewed = (
        not of_requested_base
        and run["outcome"] == PASS
        and not unread_reason(run)
        and not coverage_reason(run)
    )
    return path, run, reviewed
