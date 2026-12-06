"""The view of a stored Measurement Run for one asked commit (ADR 0092, #3045, #3747).

Contract for the caller (``booley measure``, #3507; rendering and ``--json`` are #3505):
call :func:`run_view` with a stored run and the full sha of the commit the user asked
about. The result is the stored document, unchanged, plus a ``view`` block that holds
everything derived at read time: the commit, its Base and changed files, the rules diff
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
    amber_reasons,
    changed_files,
    config_edits,
    is_config_or_waiver,
    resolve_base,
    resolve_rules_base,
    rules_base_tree,
    waiver_prefix_for,
)
from booley.measurement.base_run import base_run_view
from booley.measurement.run_document import RunStatus, Verdict
from booley.measurement.run_key import KeyedCommit, MeasurementKey
from booley.measurement.run_store import MeasurementStore, StoredRun
from booley.runtime.commit_export import versioned_booley_dir
from booley.runtime.pinned_history import raw_git, validate_pin

_REPORTED_VERDICTS = (Verdict.ERROR, Verdict.UNMET)


class TreeMismatchError(ValueError):
    """The asked commit's tree is not the run's measured tree."""


def _git_text(repository: Path, *args: str) -> str:
    return raw_git(repository, *args).decode("utf-8", "replace").strip()


def _commit_identity(
    repository: Path, commit: str, document: Mapping[str, Any]
) -> tuple[KeyedCommit, str]:
    """The asked commit as the identity the rules diff reads, and its subject.

    Message and parents come from the commit object itself, so no ``log.*`` user
    configuration changes the text.
    """
    raw = raw_git(repository, "cat-file", "commit", commit).decode("utf-8", "replace")
    headers, _, message = raw.partition("\n\n")
    parents = tuple(line.split()[1] for line in headers.splitlines() if line.startswith("parent "))
    stored = document["key"]
    key = MeasurementKey(stored["project_tree"], stored["booley_tree"])
    return KeyedCommit(key, commit, message, parents, document["booley_commit"]), message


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
    keyed: KeyedCommit, tree: str, message: str, document: Mapping[str, Any]
) -> dict[str, Any]:
    stored_sha = document["commit"]["sha"]
    # Git's subject is the whole first paragraph, its lines joined by a space.
    paragraph, _, body = message.partition("\n\n")
    subject = " ".join(line.strip() for line in paragraph.splitlines())
    return {
        "sha": keyed.commit,
        "tree": tree,
        "subject": subject,
        "body": body.strip(),
        "measured_as": stored_sha if stored_sha != keyed.commit else None,
        "booley_commit": document["booley_commit"],
        "booley_tree": document["key"]["booley_tree"],
    }


def _changed_block(
    changed: ChangedFiles | None, *, waiver_prefix: str | None = None
) -> dict[str, Any] | None:
    """What the commit changed since the Base; None without a Base commit."""
    if changed is None:
        return None
    return {
        "files": [
            {
                "path": file.path,
                "status": file.status,
                "protected": is_config_or_waiver(
                    file.path, versioned_booley=False, waiver_prefix=waiver_prefix
                ),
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
    repository: Path,
    store: MeasurementStore,
    document: Mapping[str, Any],
    base: Base,
    rules_tree: str | None,
) -> dict[str, Any]:
    block = asdict(base_run_view(repository, store, document, base, rules_tree))
    del block["base"]  # the Base is the view's ``base`` block
    return block


def _paired_rules_edits(
    repository: Path, keyed: KeyedCommit
) -> tuple[Base | None, tuple[str, ...], str | None]:
    """The paired rules Base, its config/waiver edits, and waiver prefix."""
    if keyed.booley_commit is None:
        return None, (), None
    paired = versioned_booley_dir(repository)
    if paired is None:
        raise ValueError(
            "run was measured with a Versioned Booley Directory that this checkout no longer has"
        )
    # A vanished paired commit must not read as "shares no history" below.
    validate_pin(paired, keyed.booley_commit)
    rules_base = resolve_rules_base(paired, keyed.booley_commit)
    waiver_prefix = waiver_prefix_for(paired, keyed.booley_commit, versioned_booley=True)
    if rules_base.commit is None:
        return rules_base, (), waiver_prefix
    booley_changed = changed_files(paired, rules_base.commit, keyed.booley_commit)
    return (
        rules_base,
        config_edits(booley_changed, versioned_booley=True, waiver_prefix=waiver_prefix),
        waiver_prefix,
    )


def _repo_edits(
    repository: Path, commit: str, resolved: Base
) -> tuple[ChangedFiles | None, tuple[str, ...], str | None]:
    waivers = waiver_prefix_for(repository, commit, versioned_booley=False)
    changed = (
        None if resolved.commit is None else changed_files(repository, resolved.commit, commit)
    )
    edits = (
        ()
        if changed is None
        else config_edits(changed, versioned_booley=False, waiver_prefix=waivers)
    )
    return changed, edits, waivers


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
    keyed, message = _commit_identity(repository, commit, document)
    resolved = resolve_base(repository, commit, base)
    rules_base, booley_edits, booley_waivers = _paired_rules_edits(repository, keyed)
    changed, repo_edits, repo_waivers = _repo_edits(repository, commit, resolved)
    tabled = {rules["identity"] for rules in document["rules"]}
    rules_tree = rules_base_tree(
        repository, keyed.booley_commit, keyed.key.booley_tree, rules_base
    )
    return {
        "commit": _commit_block(keyed, tree, message, document),
        "base": asdict(resolved),
        "rules_base": None if rules_base is None else asdict(rules_base),
        "changed": _changed_block(changed, waiver_prefix=repo_waivers),
        "protected_edits": {
            "repository": list(repo_edits),
            "booley_directory": list(booley_edits),
        },
        "amber": amber_reasons(
            repo_edits,
            booley_edits,
            repo_waiver_prefix=repo_waivers,
            booley_waiver_prefix=booley_waivers,
        ),
        "base_run": _base_run_block(repository, store, document, resolved, rules_tree),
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
        FileCommitError: *commit*, or the paired commit the run was measured with,
            does not exist.
        ValueError: the run's rules came from a Versioned Booley Directory that this
            checkout no longer has.
    """
    view = _view(repository, store, run, commit, base, target)
    result: dict[str, Any] = json.loads(
        json.dumps({**run.document, "view": view}, allow_nan=False)
    )
    return result
