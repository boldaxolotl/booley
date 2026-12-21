"""Shared runtime primitives for ``booley review`` discovery, verification, and status."""

from __future__ import annotations

import subprocess
import sys
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from booley.core.booley_dir import BooleyPaths
from booley.core.directories import safe_rmtree
from booley.flows.cli_selection import CliInvocation
from booley.flows.prepared_invocation import PreparedInvocation
from booley.harness.checkout_flow import run_post_setup_hook
from booley.harness.standalone_job import standalone_log_root
from booley.measurement.base import Base, BaseError, ChangedFiles, resolve_base
from booley.measurement.mcp_job import REVIEW_ENDPOINT, McpCommandJob
from booley.measurement.run_key import KeyedCommit, RulesNotVersionedError, resolve_measurement_key
from booley.review.declared_reviews import ReviewsFileError
from booley.review.review_resolution import DeclaredReview, load_declared_reviews
from booley.review.review_run import load_review_runs
from booley.runtime.commit_export import CommitExportError, export_commit
from booley.runtime.endpoint_execution import EndpointOutcome
from booley.runtime.pinned_history import FileCommitError, raw_git
from booley.specialists.review_change import under_folder
from booley.specialists.reviewer import ReviewerSpecialist
from booley.specialists.specialist_workspace import initialize_snapshot_git
from booley.targets.catalog import TargetCatalog
from booley.targets.domain import FuseSocError

ERROR_LINE = 300  # characters of a Reviewer error kept in the Review Run


@dataclass(frozen=True)
class ReviewRequest:
    """What the user asked ``booley review`` to do."""

    revision: str  # the user's <sha>; ``HEAD`` by default
    base: str | None  # --base
    target: str | None  # --target
    as_json: bool  # --json
    verify: bool = False  # --verify
    status: bool = False  # --status
    waive: tuple[tuple[str, str], ...] = ()  # --waive <finding-id> <justification>


class ReviewRefusedError(Exception):
    """The review cannot run: exit 2, and nothing is stored."""


class ReviewProgress:
    """The reviews finished of the total, published while this process is an MCP ``review`` Job."""

    def __init__(self, total: int) -> None:
        self._job = McpCommandJob.find(REVIEW_ENDPOINT)
        self._total = total
        self._finished = 0

    def _record(self, running: tuple[str, ...]) -> None:
        if self._job is not None:
            self._job.record_progress(self._finished, self._total, running)

    @contextmanager
    def running(self, role: str, focus: str) -> Iterator[None]:
        """Publish ``<role> <focus>`` as running for the block, then count it finished."""
        self._record((f"{role} {focus}",))
        yield
        self._finished += 1
        self._record(())


def resolve_commit(project_root: Path, revision: str) -> str:
    """The full sha of *revision*; an option-like or unknown revision is a refusal."""
    try:
        if revision.startswith("-"):
            raise FileCommitError(f"{revision!r} is not a revision")
        raw = raw_git(project_root, "rev-parse", "--verify", f"{revision}^{{commit}}")
    except FileCommitError as exc:
        raise ReviewRefusedError(f"{revision!r} is not a commit of this Project: {exc}") from exc
    return raw.decode("utf-8", "replace").strip()


def resolve_base_of(project_root: Path, commit: str, requested: str | None) -> tuple[Base, str]:
    """The Base, chosen as ``booley measure`` chooses it, and its sha; none is a refusal."""
    try:
        base = resolve_base(project_root, commit, requested)
    except (FileCommitError, BaseError) as exc:
        raise ReviewRefusedError(f"--base {requested!r} cannot be used: {exc}") from exc
    if base.commit is None:
        raise ReviewRefusedError(
            f"no Base: {base.no_base}; pass --base <sha> "
            "(a run against a requested Base never makes a Reviewed Commit)"
        )
    return base, base.commit


def key_of(project_root: Path, commit: str) -> KeyedCommit:
    """The commit's key: rules that are not versioned cannot be reviewed as of a commit."""
    try:
        return resolve_measurement_key(project_root, commit)
    except (RulesNotVersionedError, ValueError, FileCommitError) as exc:
        raise ReviewRefusedError(str(exc)) from exc


def stored_runs_of(main: Path, commit: str) -> list[tuple[Path, dict[str, Any]]]:
    """The stored Review Runs of *commit*; a run that cannot be read is a refusal."""
    try:
        return load_review_runs(main, commit)
    except ValueError as exc:
        raise ReviewRefusedError(str(exc)) from exc


def _resolved_reviews(checkout: Path, target: str | None) -> dict[str, frozenset[DeclaredReview]]:
    """The checkout's Declared Reviews by Target identity, narrowed to *target* when given.

    Raises ``ReviewsFileError``, ``FuseSocError`` or another ``ValueError`` when they cannot be read.
    """
    declared = load_declared_reviews(checkout).reviews
    identity = None if target is None else TargetCatalog.build(checkout).select(target).identity
    return {key: value for key, value in declared.items() if identity in (None, key)}


def load_reviews(checkout: Path, target: str | None) -> dict[str, frozenset[DeclaredReview]]:
    """The checkout's Declared Reviews by Target identity, narrowed to *target* when given."""
    try:
        return _resolved_reviews(checkout, target)
    except ReviewsFileError as exc:
        for error in exc.errors:
            print(error.render(), file=sys.stderr)
        raise ReviewRefusedError(str(exc)) from exc
    except FuseSocError as exc:
        raise ReviewRefusedError(f"the Declared Reviews cannot be read: {exc}") from exc


def base_reviews(
    project_root: Path, base_commit: str, main: Path, run_id: str, target: str | None
) -> tuple[dict[str, frozenset[DeclaredReview]], str | None]:
    """The Base's Declared Reviews, resolved as a Review Run resolves the reviewed commit's.

    A Base that cannot be exported, prepared or read covers nothing: the result is empty and
    the reason, on one line, is returned beside it. A cancel still propagates.
    """
    try:
        with exported_commit(project_root, base_commit, main, f"{run_id}-base") as checkout:
            return _resolved_reviews(checkout, target), None
    except (
        ReviewRefusedError,
        ValueError,
        FuseSocError,
        OSError,
        subprocess.SubprocessError,
    ) as exc:
        return {}, " ".join(str(exc).split())[:ERROR_LINE]


def changed_paths(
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


def listed_paths(changes: ChangedFiles, changed: frozenset[str]) -> tuple[str, ...]:
    """What a Review Run records as changed: *changed*, and what no review can read.

    That is a deleted file, and a submodule whose changed files are unknown.
    """
    deleted = (file.path for file in changes.files if file.status == "D")
    unknown = (sub.path for sub in changes.submodules if sub.files is None)
    return tuple(sorted(changed.union(deleted, unknown)))


def run_reviewer(reviewer: ReviewerSpecialist, argv: list[str]) -> EndpointOutcome:
    """Run *reviewer* with *argv* in this process and return its outcome.

    The Reviewer is parsed as a person's command, whatever started this process: an MCP
    Job's transport origin would refuse the ``--project`` the export is selected with.
    """
    reviewer._cli_invocation = CliInvocation()
    reviewer.parse_args(argv)
    prepared = reviewer.prepare_endpoint_invocation()
    return prepared.run(None) if isinstance(prepared, PreparedInvocation) else prepared


def failure_text(outcome: EndpointOutcome) -> str:
    """A failed Reviewer run's report on one line, trimmed for the Review Run."""
    text = " ".join(outcome.report_text.split()) or "the Reviewer failed"
    return text[:ERROR_LINE]


def load_live_settings(project_root: Path) -> None:
    """Validate the live Project's ambient Booley Directory layout and prime agent settings.

    Runs before any Reviewer invocation exports the reviewed commit so layout errors fail
    up front and cached agent settings come from the live Project rather than the export.
    """
    from booley.config.agent import get_agent_settings

    BooleyPaths.from_ambient(project_root)
    get_agent_settings()


@contextmanager
def exported_commit(project_root: Path, commit: str, main: Path, run_id: str) -> Iterator[Path]:
    """A clean, prepared export of *commit*; it goes on exit."""
    scratch = Path(tempfile.mkdtemp(prefix="booley-review-"))
    try:
        checkout = scratch / "checkout"
        try:
            export_commit(project_root, commit, checkout)
        except CommitExportError as exc:
            raise ReviewRefusedError(f"the commit cannot be exported: {exc}") from exc
        _prepare_checkout(checkout, main, run_id)
        yield checkout
    finally:
        with suppress(OSError):
            safe_rmtree(scratch, protect_git_root=False)


def _prepare_checkout(checkout: Path, main: Path, run_id: str) -> None:
    """Run the post-setup hook, then let Git record the export so the Reviewer can snapshot it."""
    try:
        run_post_setup_hook(
            checkout, main, slug=run_id, log=standalone_log_root(main) / run_id / "post-setup.log"
        )
    except ValueError as exc:  # includes CheckoutFlowError and FlowConfigError
        raise ReviewRefusedError(str(exc)) from exc
    # The export stays the clean checkout; Git only lists its files. Forced, so a tracked
    # file the commit's .gitignore matches and an input the hook built stay visible.
    initialize_snapshot_git(checkout, include_ignored=True)


def publish_review_report(document: dict[str, Any]) -> None:
    """Keep *document*, which ``--json`` prints, as the report of an MCP ``review`` Job."""
    job = McpCommandJob.find(REVIEW_ENDPOINT)
    if job is not None:
        job.publish_report(document)
