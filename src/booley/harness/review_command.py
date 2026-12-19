"""``booley review [<sha>]``: discover findings in one commit and store the Review Run (#3272).

The command composes existing pieces. It chooses the commit's Base as ``booley measure``
does, exports the commit into a clean checkout, reads that checkout's own Declared Reviews,
and for each distinct review that has a changed file runs the Reviewer in the export, one
run after another and in this process. Two Targets that declare the same review share one
Reviewer run. The result is stored as a Review Run in the Main Booley Directory, unless
``--target`` is given: such a run is only printed. ``--verify`` and ``--status`` are routed
to ``review_verify``. Under an MCP ``review`` Job the document is also the Job's report,
which the Dashboard links.

Exit status: 0 when no finding is open, 1 when a finding the commit introduced is open at
or above its review's ``resolve`` level, 2 when a Reviewer run failed or the command was
refused (nothing is stored for a refusal before any Reviewer run).
"""

from __future__ import annotations

import json
import signal
import sys
import traceback
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import FrameType
from typing import Any

from booley.core.booley_dir import BooleyPaths
from booley.core.timefmt import rfc3339_from_datetime
from booley.evidence.review_vocabulary import ORIGIN_PRE_EXISTING
from booley.harness.review_support import (
    ERROR_LINE,
    ReviewProgress,
    ReviewRefusedError,
    ReviewRequest,
    exported_commit,
    failure_text,
    key_of,
    load_live_settings,
    load_reviews,
    publish_review_report,
    resolve_base_of,
    resolve_commit,
    run_reviewer,
    stored_runs_of,
)
from booley.harness.review_verify import review_status, verify_review
from booley.measurement.base import ChangedFiles, changed_files
from booley.review.declared_reviews import review_rules_changes
from booley.review.review_report import markdown_report, terminal_report
from booley.review.review_resolution import DeclaredReview
from booley.review.review_run import (
    DISCOVERY_KIND,
    ERROR,
    NOT_NEEDED,
    OPEN,
    PASS,
    PlannedReview,
    ReviewResult,
    RunFacts,
    exit_code_of,
    new_run_id,
    plan_reviews,
    review_document,
    store_review_run,
)
from booley.specialists.review_change import committed_review_change, under_folder
from booley.specialists.reviewer import ReviewerSpecialist

_EXIT_REFUSED = 2
_CANCEL_SIGNALS = ("SIGTERM", "SIGHUP")  # a cancel of the MCP Job, or a closed terminal


@contextmanager
def _interrupts_on_cancel() -> Iterator[None]:
    """Make SIGTERM and SIGHUP raise ``KeyboardInterrupt``, as Ctrl-C does, for the run.

    The post-setup hook runs in a process group of its own that only an unwinding
    exception stops; the default SIGTERM action would end this process and orphan it.
    """

    def interrupt(_signum: int, _frame: FrameType | None) -> None:
        raise KeyboardInterrupt

    previous: dict[int, Any] = {}
    try:
        for number in (getattr(signal, name, None) for name in _CANCEL_SIGNALS):
            if number is not None:  # Windows has no SIGHUP
                previous[number] = signal.signal(number, interrupt)
        yield
    finally:
        for number, handler in previous.items():
            signal.signal(number, signal.SIG_DFL if handler is None else handler)


def run_review(project_root: Path, request: ReviewRequest) -> int:
    """Review the commit *request* names; print the outcome and return the exit status.

    A refusal or an unexpected failure prints its error and exits 2. A
    ``KeyboardInterrupt``, also raised by SIGTERM and SIGHUP, passes through.
    """
    try:
        with _interrupts_on_cancel():
            return _dispatch(project_root, request)
    except ReviewRefusedError as refusal:
        print(f"ERROR: {refusal}", file=sys.stderr)
    except Exception as failure:  # noqa: BLE001 - the command boundary: infrastructure failures
        print(f"ERROR: review failed: {failure}", file=sys.stderr)
        traceback.print_exc()
    return _EXIT_REFUSED


def _dispatch(project_root: Path, request: ReviewRequest) -> int:
    """Refuse options that do not go together, then run status, verify or discovery."""
    _refuse_conflicts(request)
    if request.status:
        return review_status(project_root, request)
    if request.verify:
        return verify_review(project_root, request)
    return _review(project_root, request)


def _refuse_conflicts(request: ReviewRequest) -> None:
    """An option the chosen mode cannot honor is a refusal, before anything runs."""
    if request.waive and not request.verify:
        raise ReviewRefusedError("--waive needs --verify")
    mode = "--status" if request.status else "--verify" if request.verify else None
    if mode and request.target is not None:
        raise ReviewRefusedError(f"--target cannot be used with {mode}")
    if request.status:
        for option, given in (("--base", request.base is not None), ("--json", request.as_json)):
            if given:
                raise ReviewRefusedError(f"{option} cannot be used with --status")


def _changed_paths(
    changes: ChangedFiles, checkout: Path, declared: dict[str, frozenset[DeclaredReview]]
) -> tuple[frozenset[str], tuple[str, ...]]:
    """What the commit changed that can be reviewed, and the submodules it moved.

    A submodule is one entry in the superproject, so the files changed inside it count. Where
    they are unknown (the Base's pin is not in the initialized submodule) or are themselves a
    nested submodule's pin, every declared file under that folder counts as changed.
    """
    changed = {file.path for file in changes.files if file.status != "D"}
    folders = [sub.path for sub in changes.submodules]
    opaque = [sub.path for sub in changes.submodules if sub.files is None]
    for sub in changes.submodules:
        changed.update(sub.files or ())
    nested = [path for path in changed if (checkout / path).is_dir()]
    opaque += nested
    folders += nested
    for reviews in declared.values():
        for review in reviews:
            changed.update(f for f in review.files if any(under_folder(f, o) for o in opaque))
    return frozenset(changed), tuple(folders)


@dataclass(frozen=True)
class _Commit:
    """The commit under review, in the live repository and in its clean export."""

    project_root: Path
    checkout: Path
    base: str
    commit: str
    changed: frozenset[str]
    submodules: tuple[str, ...]  # paths of the submodules whose pin moved


def _run_reviewer(
    planned: PlannedReview, under: _Commit, progress: ReviewProgress
) -> ReviewResult:
    """Run one planned review in the export; a failed run is an ``error`` result."""
    if not planned.needed:
        return ReviewResult(NOT_NEEDED)
    with progress.running(planned.role, planned.focus):
        try:
            return _call_reviewer(planned, under)
        except (OSError, ValueError) as exc:  # Git, evidence or snapshot failure of this review
            return ReviewResult(ERROR, error=" ".join(str(exc).split())[:ERROR_LINE])


def _call_reviewer(planned: PlannedReview, under: _Commit) -> ReviewResult:
    files = planned.files
    change = committed_review_change(
        under.project_root,
        under.checkout,
        under.base,
        under.commit,
        files,
        under.changed,
        under.submodules,
    )
    argv = [
        *("--project", str(under.checkout)),
        *("--category", planned.role, "--focus", planned.focus),
        *("--scope", ",".join(files), "--fail-on", planned.resolve),
        *(("--spec", planned.spec) if planned.spec else ()),
    ]
    outcome = run_reviewer(ReviewerSpecialist(change=change), argv)
    if outcome.exit_code not in (0, 1):
        return ReviewResult(ERROR, error=failure_text(outcome))
    rows = outcome.detail.get("issue_list", [])
    pre = tuple(row for row in rows if row.get("origin") == ORIGIN_PRE_EXISTING)
    introduced = tuple(row for row in rows if row.get("origin") != ORIGIN_PRE_EXISTING)
    return ReviewResult(OPEN if outcome.exit_code == 1 else PASS, introduced, pre)


def _earlier_discovery(main: Path, commit: str) -> tuple[tuple[str, str], ...]:
    """(run id, outcome) of the discovery runs of *commit* stored so far, oldest first."""
    return tuple(
        (run["run_id"], run["outcome"])
        for _, run in stored_runs_of(main, commit)
        if run["kind"] == DISCOVERY_KIND
    )


def _review(project_root: Path, request: ReviewRequest) -> int:
    load_live_settings(project_root)
    started_at = datetime.now(UTC)
    commit = resolve_commit(project_root, request.revision)
    base, base_commit = resolve_base_of(project_root, commit, request.base)
    key_of(project_root, commit)  # a refusal now saves the export
    main = BooleyPaths.for_checkout(project_root).common_dir
    earlier = _earlier_discovery(main, commit) if request.target is None else ()
    run_id = new_run_id()
    with exported_commit(project_root, commit, main, run_id) as checkout:
        keyed = key_of(project_root, commit)
        declared = load_reviews(checkout, request.target)
        changed, folders = _changed_paths(
            changed_files(project_root, base_commit, commit), checkout, declared
        )
        under = _Commit(project_root, checkout, base_commit, commit, changed, folders)
        plans = plan_reviews(declared, changed, checkout)
        progress = ReviewProgress(sum(planned.needed for planned in plans))
        results = tuple((planned, _run_reviewer(planned, under, progress)) for planned in plans)
        rules_changed = review_rules_changes(project_root, commit, base_commit)
    facts = RunFacts(
        run_id,
        rfc3339_from_datetime(started_at),
        rfc3339_from_datetime(datetime.now(UTC)),
        commit,
        base,
        tuple(sorted(changed)),
        results,
        keyed.message,
        rules_changed,
        earlier,
    )
    return _report(main, request, review_document(facts), results)


def _report(
    main: Path,
    request: ReviewRequest,
    document: dict[str, Any],
    results: tuple[tuple[PlannedReview, ReviewResult], ...],
) -> int:
    """Store the run and its report (unless ``--target``), print it, and return the exit status."""
    where = "not stored (--target)"
    if request.target is None:
        where = f"Review Run {store_review_run(main, document, markdown_report([document]))}"
    publish_review_report(document)
    if request.as_json:
        print(json.dumps(document, indent=2))
        print(where, file=sys.stderr)
    else:
        print(terminal_report([document], stored=request.target is None), end="")
        print(f"\n{where}")
    for planned, result in results:
        if result.error is not None:
            print(
                f"ERROR: {planned.role} {planned.focus} review failed: {result.error}",
                file=sys.stderr,
            )
    return exit_code_of(document["outcome"])
