"""``booley review --verify`` and ``--status``: re-check findings and ask if a commit is Reviewed.

Verify re-checks the open findings of the latest discovery Review Run of the commit or of an
ancestor, against the sources of the commit it is given (a fix commit). It adds no finding:
the Reviewer only judges each open finding fixed, waived or still open. The result is stored
as a verify Review Run that links to its discovery run. ``--status`` reads the stored runs.

Exit status: 0 when nothing is open (verify) or the commit is Reviewed (status), 1 when a
finding is open, the fix commits changed a covered file no review read, or the commit is not
Reviewed, 2 when a Reviewer run failed or the command was refused (nothing is stored for a
refusal).
"""

from __future__ import annotations

import json
import re
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from booley.core import booley_dir_parts
from booley.core.booley_dir import BooleyPaths
from booley.core.timefmt import rfc3339_from_datetime
from booley.evidence.review_vocabulary import OPEN_STATUSES, STATUS_WAIVED
from booley.harness.review_support import (
    ReviewProgress,
    ReviewRefusedError,
    ReviewRequest,
    base_reviews,
    changed_paths,
    exported_commit,
    failure_text,
    key_of,
    listed_paths,
    load_live_settings,
    load_reviews,
    publish_review_report,
    resolve_base_of,
    resolve_commit,
    run_reviewer,
    stored_runs_of,
)
from booley.measurement.base import changed_files
from booley.review.declared_reviews import review_rules_changes
from booley.review.review_report import markdown_report, terminal_report
from booley.review.review_run import (
    DISCOVERY_KIND,
    ERROR,
    NOTHING_TO_REVIEW,
    OPEN,
    PASS,
    VERIFY_KIND,
    PlannedReview,
    ReviewResult,
    VerifiedReview,
    VerifyFacts,
    coverage_reason,
    deciding_run,
    exit_code_of,
    lost_coverage,
    new_run_id,
    open_finding_ids,
    plan_reviews,
    review_declarations,
    review_declarations_of,
    store_review_run,
    unread_reason,
    verify_document,
)
from booley.runtime.pinned_history import FileCommitError, raw_git
from booley.specialists.review_recheck import RecheckInput
from booley.specialists.reviewer import ReviewerSpecialist

_SHORT = 12  # hex digits of a commit shown in a message
_COMMIT_NAME = re.compile(r"[0-9a-f]{40,64}")


def _is_ancestor(project_root: Path, commit: str, descendant: str) -> bool:
    """Whether *commit* is *descendant* or one of its ancestors."""
    try:
        raw_git(project_root, "merge-base", "--is-ancestor", commit, descendant)
    except FileCommitError:
        return False
    return True


def _history(project_root: Path, main: Path, sha: str) -> list[dict[str, Any]]:
    """Every stored run of *sha* or an ancestor, by commit folder."""
    folder = booley_dir_parts.REVIEW_RUNS.under(main)
    names = sorted(p.name for p in folder.iterdir()) if folder.is_dir() else []
    return [
        document
        for name in names
        if _COMMIT_NAME.fullmatch(name) and _is_ancestor(project_root, name, sha)
        for _, document in stored_runs_of(main, name)
    ]


def _latest_discovery(
    history: list[dict[str, Any]], sha: str, base_commit: str, *, requested: bool
) -> dict[str, Any]:
    """The latest discovery run in *history* against the same Base; none is a refusal.

    The same Base is the same commit and the same kind of Base, requested or default.
    """
    found = [
        document
        for document in history
        if document["kind"] == DISCOVERY_KIND
        and document["base"]["commit"] == base_commit
        and (document["base"]["requested"] is not None) == requested
    ]
    if not found:
        kind = "requested Base" if requested else "the default Base"
        raise ReviewRefusedError(
            f"no discovery Review Run of {sha[:_SHORT]} or an ancestor against {kind} "
            f"{base_commit[:_SHORT]}; run booley review first"
        )
    latest = max(found, key=lambda document: document["run_id"])
    where = f"discovery Review Run {latest['run_id']} of {latest['commit'][:_SHORT]}"
    if latest["outcome"] == ERROR:
        raise ReviewRefusedError(f"{where} failed; run a new discovery")
    if not open_finding_ids(latest):
        raise ReviewRefusedError(f"{where} has no open finding to verify")
    return latest


def _chain(
    history: list[dict[str, Any]], discovery: dict[str, Any], document: dict[str, Any]
) -> list[dict[str, Any]]:
    """The discovery run, its earlier verify runs on this line of history, then *document*.

    A verify run on a sibling branch is not in *history*, so it never enters.
    """
    earlier = sorted(
        (
            run
            for run in history
            if run["kind"] == VERIFY_KIND and run["discovery"]["run_id"] == discovery["run_id"]
        ),
        key=lambda run: run["run_id"],
    )
    return [discovery, *earlier, document]


def _proposals(discovery: dict[str, Any], waive: tuple[tuple[str, str], ...]) -> dict[str, str]:
    """The waiver proposals as ``{finding ID: justification}``; refuse one that cannot be judged."""
    open_ids = frozenset().union(*open_finding_ids(discovery).values())
    proposals: dict[str, str] = {}
    for finding_id, justification in waive:
        if finding_id not in open_ids:
            problem = f"not an open finding of discovery Review Run {discovery['run_id']}"
        elif not justification.strip():
            problem = "the justification is empty"
        elif finding_id in proposals:
            problem = "proposed more than once"
        else:
            proposals[finding_id] = justification.strip()
            continue
        raise ReviewRefusedError(f"--waive {finding_id}: {problem}")
    return proposals


def _recheck(review: dict[str, Any], run_path: str, checkout: Path) -> RecheckInput:
    """The re-check input of one stored review: its contract and its introduced findings."""
    targets = [t for t in review["targets"] if t["needed"]]
    scope = tuple(sorted({file for target in targets for file in target["files"]}))
    contract: dict[str, Any] = {
        "category": review["role"],
        "focus": review["focus"],
        "scope": list(scope),
    }
    if review["spec"]:
        contract["spec_source"] = str(checkout / review["spec"])
    return RecheckInput(
        Path(run_path),
        contract,
        review["role"],
        review["focus"],
        scope,
        list(review["introduced"]),
    )


def _verify_one(
    review: dict[str, Any], run_path: str, checkout: Path, proposals: dict[str, str]
) -> VerifiedReview:
    """Re-check one stored review's open findings in the export; a failed run is ``error``."""
    open_ids = frozenset(
        row["finding_id"] for row in review["introduced"] if row["status"] in OPEN_STATUSES
    )
    mine = {key: value for key, value in proposals.items() if key in open_ids}
    argv = [
        *("--project", str(checkout), "--fail-on", review["resolve"]),
        *(word for pair in mine.items() for word in ("--waive", *pair)),
    ]
    reviewer = ReviewerSpecialist(recheck=_recheck(review, run_path, checkout))
    unchanged = ReviewResult(ERROR, tuple(review["introduced"]))
    try:
        outcome = run_reviewer(reviewer, argv)
    except (OSError, ValueError) as exc:
        failed = ReviewResult(ERROR, unchanged.introduced, error=" ".join(str(exc).split()))
        return VerifiedReview(review, failed, _waivers(mine, None, ()))
    if outcome.exit_code not in (0, 1):
        failed = ReviewResult(ERROR, unchanged.introduced, error=failure_text(outcome))
        return VerifiedReview(review, failed, _waivers(mine, None, ()))
    rows = tuple(outcome.detail["issue_list"])
    verdict = OPEN if outcome.exit_code == 1 else PASS
    refused = tuple(outcome.detail["refused_waivers"])
    return VerifiedReview(review, ReviewResult(verdict, rows), _waivers(mine, rows, refused))


def _verify_all(
    discovery: dict[str, Any], run_path: str, checkout: Path, proposals: dict[str, str]
) -> tuple[VerifiedReview, ...]:
    """Re-check every review of *discovery* that has an open finding, one after another."""
    stored = [discovery["reviews"][index] for index in open_finding_ids(discovery)]
    progress = ReviewProgress(len(stored))
    verified: list[VerifiedReview] = []
    for review in stored:
        with progress.running(review["role"], review["focus"]):
            verified.append(_verify_one(review, run_path, checkout, proposals))
    return tuple(verified)


def _waivers(
    mine: dict[str, str],
    rows: tuple[dict[str, Any], ...] | None,
    refused: tuple[dict[str, Any], ...],
) -> tuple[dict[str, Any], ...]:
    """Every proposal routed to a review, with whether the Reviewer accepted it (null on error)."""
    by_id = {row["finding_id"]: row for row in rows or ()}
    refusals = {row["finding_id"]: row for row in refused}
    waivers: list[dict[str, Any]] = []
    for finding_id, justification in mine.items():
        accepted = None if rows is None else by_id[finding_id]["status"] == STATUS_WAIVED
        given = by_id.get(finding_id, {}).get("waiver_ruling") or refusals.get(finding_id, {}).get(
            "ruling"
        )
        waivers.append(
            {
                "finding_id": finding_id,
                "justification": justification,
                "accepted": accepted,
                "ruling": given or None,
            }
        )
    return tuple(waivers)


def _refuse_changed_declarations(
    discovery: dict[str, Any], planned: list[PlannedReview], sha: str
) -> None:
    """The Declared Reviews must cover what the discovery run reviewed (ADR 0074, ADR 0091)."""
    if review_declarations(planned) != review_declarations_of(discovery):
        raise ReviewRefusedError(
            f"the Declared Reviews changed since discovery Review Run {discovery['run_id']}; "
            f"run a new discovery: booley review {sha[:_SHORT]}"
        )


def verify_review(project_root: Path, request: ReviewRequest) -> int:
    """Re-check the open findings of the latest discovery run against ``<sha>``; store the run."""
    load_live_settings(project_root)
    started_at = datetime.now(UTC)
    sha = resolve_commit(project_root, request.revision)
    base, base_commit = resolve_base_of(project_root, sha, request.base)
    key_of(project_root, sha)
    main = BooleyPaths.for_checkout(project_root).common_dir
    history = _history(project_root, main, sha)
    discovery = _latest_discovery(history, sha, base_commit, requested=base.requested is not None)
    proposals = _proposals(discovery, request.waive)
    run_id = new_run_id()
    with exported_commit(project_root, sha, main, run_id) as checkout:
        keyed = key_of(project_root, sha)
        declared = load_reviews(checkout, None)
        planned = plan_reviews(declared, frozenset(), checkout)
        _refuse_changed_declarations(discovery, planned, sha)
        old, base_error = base_reviews(project_root, base_commit, main, run_id, None)
        rules_changed = review_rules_changes(project_root, sha, base_commit)
        changes = changed_files(project_root, base_commit, sha)
        changed, _ = changed_paths(changes, checkout, declared)
        lost = lost_coverage(old, declared, changed)
        since = changed_files(project_root, discovery["commit"], sha)
        since_listed = listed_paths(since, changed_paths(since, checkout, declared)[0])
        path = str(
            booley_dir_parts.REVIEW_RUNS.under(main)
            / discovery["commit"]
            / f"{discovery['run_id']}.json"
        )
        reviews = _verify_all(discovery, path, checkout, proposals)
    between = raw_git(project_root, "rev-list", "--reverse", f"{discovery['commit']}..{sha}")
    facts = VerifyFacts(
        run_id,
        rfc3339_from_datetime(started_at),
        rfc3339_from_datetime(datetime.now(UTC)),
        sha,
        base,
        discovery,
        tuple(between.decode("ascii").split()),
        reviews,
        keyed.message,
        rules_changed,
        listed_paths(changes, changed),
        since_listed,
        frozenset(f for review in planned for target in review.targets for f in target.files),
        lost,
        base_error,
    )
    document = verify_document(facts)
    chain = _chain(history, discovery, document)
    stored = store_review_run(main, document, markdown_report(chain))
    publish_review_report(document)
    _print_report(chain, stored, as_json=request.as_json)
    return exit_code_of(document["outcome"])


def _print_report(chain: list[dict[str, Any]], stored: Path, *, as_json: bool) -> None:
    document = chain[-1]
    where = f"Review Run {stored.name}"
    if as_json:
        print(json.dumps(document, indent=2))
        print(where, file=sys.stderr)
    else:
        print(terminal_report(chain), end="")
        print(f"\n{where}")
    for review in document["reviews"]:
        if review["error"] is not None:
            print(
                f"ERROR: {review['role']} {review['focus']} re-check failed: {review['error']}",
                file=sys.stderr,
            )


def review_status(project_root: Path, request: ReviewRequest) -> int:
    """Print whether ``<sha>`` is a Reviewed Commit; exit 0 when it is, 1 when it is not.

    The commit's latest Review Run against the default Base decides. It is named, with its
    Review Report, unless it reviewed nothing.
    """
    sha = resolve_commit(project_root, request.revision)
    main = BooleyPaths.for_checkout(project_root).common_dir
    runs = stored_runs_of(main, sha)
    decided = deciding_run(runs)
    short = sha[:_SHORT]
    if decided is None:
        why = "no Review Run"
        if unused := deciding_run(runs, of_requested_base=True):
            # No link: an older release's report of such a run may say Reviewed.
            run = unused[1]
            why = (
                f"no Review Run against the default Base; latest {run['kind']} Review Run "
                f"{run['run_id']} used requested Base {run['base']['commit'][:_SHORT]}"
            )
        print(f"{short}: not Reviewed ({why})")
        return 1
    path, run, verdict = decided
    lacking = coverage_reason(run)
    if run["outcome"] == NOTHING_TO_REVIEW and not lacking:
        # No link: an older release's report of such a run says Reviewed.
        print(f"{short}: not Reviewed (nothing to review)")
        return 1
    named = f"{run['kind']} Review Run {run['run_id']}"
    if why := lacking or unread_reason(run):
        said = f"not Reviewed ({why})"
    elif verdict:
        said = f"Reviewed ({named})"
    else:
        said = f"not Reviewed (latest {named} is {run['outcome']})"
    print(f"{short}: {said}")
    # No link for a passing run that is not Reviewed: its stored report says Reviewed, unless
    # it lost review coverage, which its report says.
    stale = run["outcome"] == PASS and not verdict and not run.get("lost_coverage")
    if not stale and (report := path.with_suffix(".md")).is_file():
        print(f"Review Report: {report}")
    return 0 if verdict else 1
