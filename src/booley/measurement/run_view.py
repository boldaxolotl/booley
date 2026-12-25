"""The view of a stored Measurement Run for one asked commit (ADR 0092, #3045, #3747).

Contract for the caller (``booley measure``, #3507; rendering and ``--json`` are #3505):
call :func:`run_view` with a stored run and the full sha of the commit the user asked
about. The result is the stored document, unchanged, plus a ``view`` block that holds
everything derived at read time: the commit and its Base (each with its subject and how
it relates to the repository's ``HEAD``), the changed files, the rules diff
and what turns the header amber (including the coverage waiver diff), Δ and base-run
warnings, the run's place among the runs
of its key, verdict counts and excerpts, the Targets that no rules table names (from the run's stored Target list), and where
the evidence is. Everything in it is JSON, and the result equals its own JSON round trip.

The view is derived on every call and never stored. It never changes the stored
document, a verdict or whether the run is Measured, and it never starts a run.

A commit other than the one measured is accepted when its tree is the run's: the run is
then reported as "measured as" the stored commit, while the Base, changed files and
rules diff are those of the asked commit. A commit whose tree differs is refused.
``view.history`` counts readable runs only; the place of an unreadable document is
unknown, so it is carried in ``problems`` instead.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Mapping
from dataclasses import asdict
from pathlib import Path
from typing import Any

from booley.measurement.base import (
    Base,
    ChangedFiles,
    ProtectedPaths,
    amber_reasons,
    changed_files,
    config_edits,
    is_config_or_waiver,
    protected_paths,
    resolve_base,
)
from booley.measurement.base_run import base_run_view
from booley.measurement.run_document import RunStatus, Verdict
from booley.measurement.run_store import MeasurementStore, StoredRun
from booley.runtime.pinned_history import FileCommitError, raw_git, validate_pin

_REPORTED_VERDICTS = (Verdict.ERROR, Verdict.UNMET)


class TreeMismatchError(ValueError):
    """The asked commit's tree is not the run's measured tree."""


def _git_text(repository: Path, *args: str) -> str:
    return raw_git(repository, *args).decode("utf-8", "replace").strip()


def _commit_message(repository: Path, commit: str) -> str:
    """The message of the commit object itself, so no ``log.*`` user configuration changes it."""
    raw = raw_git(repository, "cat-file", "commit", commit).decode("utf-8", "replace")
    return raw.partition("\n\n")[2]


def _subject_and_body(message: str) -> tuple[str, str]:
    """Git's subject is the whole first paragraph, its lines joined by a space."""
    paragraph, _, body = message.partition("\n\n")
    return " ".join(line.strip() for line in paragraph.splitlines()), body.strip()


def _head_relation(repository: Path, commit: str) -> dict[str, int] | None:
    """The commits only *commit* has and only ``HEAD`` has; None when ``HEAD`` is unreadable."""
    try:
        counts = _git_text(
            repository, "rev-list", "--left-right", "--count", f"{commit}...HEAD", "--"
        )
    except FileCommitError:
        return None
    ahead, behind = counts.split()
    return {"ahead": int(ahead), "behind": int(behind)}


def _base_block(repository: Path, base: Base) -> dict[str, Any]:
    block: dict[str, Any] = {**asdict(base), "subject": None, "head": None}
    if base.commit is not None:
        block["subject"] = _subject_and_body(_commit_message(repository, base.commit))[0]
        block["head"] = _head_relation(repository, base.commit)
    return block


def _check_tree(repository: Path, commit: str, run: StoredRun) -> str:
    """The tree of *commit*; it must be the run's measured tree."""
    validate_pin(repository, commit)
    tree = _git_text(repository, "rev-parse", "--verify", f"{commit}^{{tree}}")
    if tree != run.key.project_tree:
        raise TreeMismatchError(
            f"commit {commit[:12]} has tree {tree}, but run {run.run_id} measured "
            f"tree {run.key.project_tree}"
        )
    return tree


def _commit_block(
    repository: Path, commit: str, tree: str, document: Mapping[str, Any]
) -> dict[str, Any]:
    stored_sha = document["commit"]["sha"]
    subject, body = _subject_and_body(_commit_message(repository, commit))
    return {
        "sha": commit,
        "tree": tree,
        "subject": subject,
        "body": body,
        "head": _head_relation(repository, commit),
        "measured_as": stored_sha if stored_sha != commit else None,
        "booley_commit": document["booley_commit"],
        "booley_tree": document["key"]["booley_tree"],
    }


def _changed_block(
    changed: ChangedFiles | None, protected: ProtectedPaths
) -> dict[str, Any] | None:
    """What the commit changed since the Base; None without a Base commit."""
    if changed is None:
        return None
    return {
        "files": [
            {
                "path": file.path,
                "status": file.status,
                "protected": is_config_or_waiver(file.path, protected),
                "constraint": file.constraint,
            }
            for file in changed.files
        ],
        "submodules": [{**asdict(change), "protected": False} for change in changed.submodules],
        "file_count": len(changed.files),
        "submodule_count": len(changed.submodules),
    }


def _outcome(document: Mapping[str, Any]) -> str:
    """The first that applies of cancelled, stopped, error, unmet, met."""
    if document["status"] in (RunStatus.CANCELLED, RunStatus.STOPPED):
        return str(document["status"])
    verdicts = {result["verdict"] for result in _results(document)}
    for verdict in _REPORTED_VERDICTS:
        if verdict in verdicts:
            return str(verdict)
    return Verdict.MET.value


def _results(document: Mapping[str, Any]) -> list[dict[str, Any]]:
    return [result for table in document["tables"] for result in table["results"]]


def _history_block(store: MeasurementStore, run: StoredRun) -> dict[str, Any]:
    runs, problems = store.readable_history(run.key)
    position = [stored.run_id for stored in runs].index(run.run_id)
    earlier: list[dict[str, str]] = []
    unreadable = list(problems)
    for stored in runs[:position]:
        try:
            earlier.append({"run_id": stored.run_id, "outcome": _outcome(stored.document)})
        except (KeyError, TypeError):
            # The loader reads only the results it needs: a damaged later result passes it.
            unreadable.append(f"{stored.path}: results cannot be read")
    return {
        "position": position + 1,
        "total": len(runs),
        "earlier": earlier,
        "problems": unreadable,
    }


def _enforced_count(results: list[dict[str, Any]], verdict: Verdict) -> int:
    return sum(result["verdict"] == verdict and result["bound"] is not None for result in results)


def _counts_block(document: Mapping[str, Any]) -> dict[str, int]:
    results = _results(document)
    tally = Counter(result["verdict"] for result in results)
    counts = {verdict.value: tally[verdict] for verdict in Verdict}
    counts["enforced"] = sum(result["bound"] is not None for result in results)
    counts["enforced_error"] = _enforced_count(results, Verdict.ERROR)
    counts["tracked_error"] = counts["error"] - counts["enforced_error"]
    counts["enforced_not_evaluated"] = _enforced_count(results, Verdict.NOT_EVALUATED)
    counts["tracked_not_evaluated"] = counts["not_evaluated"] - counts["enforced_not_evaluated"]
    return counts


def _excerpts(document: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The stored detail of every error or unmet result, in document order."""
    return [
        {
            "identity": table["identity"],
            "flow": table["flow"],
            "key": result["key"],
            "verdict": result["verdict"],
            "excerpt": result["detail"],
        }
        for table in document["tables"]
        for result in table["results"]
        if result["verdict"] in _REPORTED_VERDICTS
    ]


def _evidence(run: StoredRun) -> list[dict[str, Any]]:
    """Per table: the full path of each kept report and each dropped one with its size."""
    document = run.document
    return [
        {
            "identity": table["identity"],
            "flow": table["flow"],
            "reports": [
                str(run.path.parent / report["path"])
                for report in document["reports"]
                if (report["identity"], report["flow"]) == (table["identity"], table["flow"])
            ],
            "dropped": [
                {"name": report["name"], "bytes": report["bytes"]}
                for report in document["dropped_reports"]
                if (report["identity"], report["flow"]) == (table["identity"], table["flow"])
            ],
        }
        for table in document["tables"]
    ]


def _base_run_block(
    repository: Path, store: MeasurementStore, document: Mapping[str, Any], base: Base
) -> dict[str, Any]:
    block = asdict(base_run_view(repository, store, document, base))
    del block["base"]  # the Base is the view's ``base`` block
    return block


def _repo_edits(
    repository: Path, commit: str, resolved: Base
) -> tuple[ChangedFiles | None, tuple[str, ...], ProtectedPaths]:
    protected = protected_paths(repository, commit, resolved.commit)
    changed = (
        None if resolved.commit is None else changed_files(repository, resolved.commit, commit)
    )
    edits = () if changed is None else config_edits(changed, protected)
    return changed, edits, protected


def _view(
    repository: Path,
    store: MeasurementStore,
    run: StoredRun,
    commit: str,
    base: str | None,
    target: str | None,
) -> dict[str, Any]:
    document = run.document
    tree = _check_tree(repository, commit, run)
    resolved = resolve_base(repository, commit, base)
    changed, repo_edits, protected = _repo_edits(repository, commit, resolved)
    tabled = {rules["identity"] for rules in document["rules"]}
    return {
        "commit": _commit_block(repository, commit, tree, document),
        "base": _base_block(repository, resolved),
        # ``rules_base`` and ``booley_directory`` stay empty: stored 0.5.x views fill them.
        "rules_base": None,
        "changed": _changed_block(changed, protected),
        "protected_edits": {"repository": list(repo_edits), "booley_directory": []},
        "amber": amber_reasons(repo_edits, protected),
        "base_run": _base_run_block(repository, store, document, resolved),
        "excerpts": _excerpts(document),
        "target": target,
        "history": None if target is not None else _history_block(store, run),
        "counts": _counts_block(document),
        "targets_without_table": [t for t in document["targets"] if t not in tabled],
        "evidence": _evidence(run),
        "paths": {"json": str(run.path), "markdown": str(run.markdown)},
    }


def run_view(
    repository: Path,
    store: MeasurementStore,
    run: StoredRun,
    commit: str,
    *,
    base: str | None,
    target: str | None = None,
) -> dict[str, Any]:
    """The stored document of *run* plus a ``view`` block for the asked *commit*.

    *commit* is a full sha the caller resolved from user input (#3507); *base* is the
    user's ``--base`` or None. *target* is the identity of a ``--target`` run, which is
    kept outside *store* (the Project's store, still the source of Base runs): its
    ``history`` is None and the view's ``target`` names it; a full run's ``target`` is None.
    Everything is a deep copy in JSON types: ``run.document`` is never changed.

    Raises:
        TreeMismatchError: the tree of *commit* is not the run's.
        BaseError: *base* is not a commit or shares no history with *commit*.
        FileCommitError: *commit* does not exist.
    """
    view = _view(repository, store, run, commit, base, target)
    result: dict[str, Any] = json.loads(
        json.dumps({**run.document, "view": view}, allow_nan=False)
    )
    return result
