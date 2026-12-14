"""Validate retained coverage Simulation Record resume and recovery evidence."""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path
from typing import cast

# Direct script execution must find repository-owned QA helpers without installation.
sys.path.insert(0, str(Path(__file__).resolve().parents[4]))
from qa.shared.campaign_artifacts import (
    attempt_directory,
    canonical,
    frozen_manifest,
    load_simulation_json,
    work_items,
)


def _need(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def _is_int(value: object, expected: int) -> bool:
    return type(value) is int and value == expected


def _digest(value: bytes) -> str:
    return "sha256:" + hashlib.sha256(value).hexdigest()


def _load(path: Path) -> dict[str, object]:
    value = json.loads(path.read_bytes())
    if not isinstance(value, dict):
        raise ValueError(f"{path}: expected a JSON object")
    return cast("dict[str, object]", value)


def _selection_names(item: dict[str, object]) -> list[object]:
    selection = item.get("selection")
    _need(isinstance(selection, dict), "work item selection is invalid")
    names = cast("dict[str, object]", selection).get("names")
    _need(isinstance(names, list), "work item selection names are invalid")
    return cast("list[object]", names)


def _coverage_items(checkpoint: dict[str, object]) -> list[dict[str, object]]:
    items = work_items(checkpoint)
    _need(len(items) >= 2, "expected per-Test-Run coverage work items and a merge item")
    for item in items[:-1]:
        _need(
            item.get("kind") == "coverage_test_run", "coverage work item is not coverage_test_run"
        )
        names = _selection_names(item)
        _need(
            len(names) == 1 and isinstance(names[0], str) and bool(names[0]),
            "coverage_test_run must select one test",
        )
    _need(
        items[-1].get("kind") == "coverage_merge",
        "trailing coverage work item is not coverage_merge",
    )
    _need(_selection_names(items[-1]) == [], "coverage_merge must not select individual tests")
    return items


def _check_running_attempt(simulation_path: Path, item: dict[str, object]) -> None:
    count = item.get("attempt_count")
    _need(type(count) is int and count >= 1, "interrupted work item has no attempt")
    attempt = item.get("active_attempt")
    _need(isinstance(attempt, dict), "interrupted work item has no active attempt")
    directory = attempt_directory(simulation_path, item, cast("dict[str, object]", attempt))
    path = simulation_path.parent
    for part in directory.relative_to(path).parts:
        path = path / part
        _need(not path.is_symlink(), f"{path}: interrupted attempt directory is a link")
    _need(directory.is_dir(), "interrupted attempt directory is missing")


def _validate_interrupted_items(
    simulation_path: Path, items: list[dict[str, object]]
) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
    completed: list[dict[str, object]] = []
    unfinished: list[dict[str, object]] = []
    for item in items:
        state = item.get("state")
        if state == "complete":
            _need(
                isinstance(item.get("result"), dict), "completed work item has no terminal result"
            )
            completed.append(item)
        elif state == "running":
            _need(item.get("result") is None, "running work item has a terminal result")
            _check_running_attempt(simulation_path, item)
            unfinished.append(item)
        else:
            _need(state == "pending", f"unexpected interrupted work item state: {state!r}")
            _need(item.get("result") is None, "pending work item has a terminal result")
            _need(
                _is_int(item.get("attempt_count"), 0) and item.get("active_attempt") is None,
                "pending work item has an active attempt",
            )
            unfinished.append(item)
    _need(bool(completed), "interrupted coverage record has no completed work items")
    _need(bool(unfinished), "interrupted coverage record has no unfinished work items")
    return completed, unfinished


def _validate_resumed_items(
    before: list[dict[str, object]], after: list[dict[str, object]]
) -> None:
    _need(len(before) == len(after), "resumed work item count changed")
    bundles: set[str] = set()
    for prev, curr in zip(before, after, strict=True):
        _need(
            curr.get("state") == "complete"
            and curr.get("active_attempt") is None
            and isinstance(curr.get("result"), dict),
            "resumed work item is not complete",
        )
        prev_count, curr_count = prev.get("attempt_count"), curr.get("attempt_count")
        _need(type(prev_count) is int and type(curr_count) is int, "attempt_count is invalid")
        if prev.get("state") == "complete":
            _need(
                curr_count == prev_count
                and canonical(curr["result"]) == canonical(prev["result"]),
                "completed work item changed on resume",
            )
        else:
            _need(
                curr_count == prev_count + 1,
                "unfinished work item did not record one resume attempt",
            )
        bundle_id = cast("dict[str, object]", curr["result"]).get("bundle_id")
        _need(
            isinstance(bundle_id, str) and bool(bundle_id),
            "resumed work item result is missing bundle_id",
        )
        bundles.add(cast("str", bundle_id))
    _need(len(bundles) == 1, "resumed coverage items do not share one bundle_id")


def _check_unfinished_attempts(before: object, after: object, added: int) -> None:
    _need(
        isinstance(before, list)
        and isinstance(after, list)
        and all(isinstance(entry, str) and bool(entry) for entry in before)
        and all(isinstance(entry, str) and bool(entry) for entry in after),
        "unfinished work item attempt inventory is invalid",
    )
    before_list = cast("list[str]", before)
    after_list = cast("list[str]", after)
    _need(
        len(set(before_list)) == len(before_list) and len(set(after_list)) == len(after_list),
        "unfinished work item attempt inventory contains duplicates",
    )
    _need(
        set(before_list).issubset(after_list),
        "unfinished work item attempt inventory dropped a prior attempt",
    )
    _need(
        len(after_list) == len(before_list) + added,
        "unfinished work item attempt inventory count is wrong",
    )


def _validate_resume_evidence(
    evidence_path: Path, interrupted_raw: bytes, unfinished: list[dict[str, object]]
) -> None:
    evidence = _load(evidence_path)
    _need(_is_int(evidence.get("dry_run_exit_code"), 0), "coverage resume dry-run did not exit 0")
    _need(_is_int(evidence.get("dry_run_eda_launches"), 0), "coverage resume dry-run launched EDA")
    _need(
        evidence.get("dry_run_sha256") == _digest(interrupted_raw),
        "coverage resume dry-run mutated simulation.json",
    )
    output = evidence.get("dry_run_output")
    _need(
        isinstance(output, str) and "mismatches: 0" in output,
        "coverage resume dry-run output missing mismatches: 0",
    )
    for item in unfinished:
        if item.get("kind") == "coverage_test_run":
            test_name = str(_selection_names(item)[0])
            _need(
                test_name in output,
                f"coverage resume dry-run output missing unfinished test {test_name}",
            )
    _need(_is_int(evidence.get("resume_exit_code"), 0), "coverage resume did not exit 0")
    _need(
        _is_int(evidence.get("builds_on_resume"), 0),
        "coverage resume rebuilt the simulator bundle",
    )
    completed_before = evidence.get("completed_attempts_before")
    _need(
        isinstance(completed_before, list)
        and completed_before == evidence.get("completed_attempts_after"),
        "completed work item attempt inventory changed on resume",
    )
    _check_unfinished_attempts(
        evidence.get("unfinished_attempts_before"),
        evidence.get("unfinished_attempts_after"),
        len(unfinished),
    )


def validate_coverage_resume(
    interrupted_simulation_path: Path, resumed_simulation_path: Path, evidence_path: Path
) -> None:
    """Validate per-Test-Run coverage resume without rerunning completed work items."""
    interrupted_proj, interrupted_cp, interrupted_raw = load_simulation_json(
        interrupted_simulation_path
    )
    resumed_proj, resumed_cp, _resumed_raw = load_simulation_json(resumed_simulation_path)
    _need(interrupted_proj["complete"] is False, "interrupted simulation.json is already complete")
    _need(resumed_proj["complete"] is True, "resumed simulation.json is not complete")
    before_items = _coverage_items(interrupted_cp)
    after_items = _coverage_items(resumed_cp)
    _need(
        interrupted_proj["simulation_record_id"] == resumed_proj["simulation_record_id"],
        "resumed simulation_record_id changed",
    )
    _need(
        interrupted_cp["manifest_sha256"] == resumed_cp["manifest_sha256"]
        and canonical(frozen_manifest(interrupted_cp)) == canonical(frozen_manifest(resumed_cp)),
        "resumed frozen manifest changed",
    )
    _completed, unfinished = _validate_interrupted_items(interrupted_simulation_path, before_items)
    _validate_resumed_items(before_items, after_items)
    _validate_resume_evidence(evidence_path, interrupted_raw, unfinished)


def validate_corrupt_terminal(
    archived_simulation_path: Path, restored_simulation_path: Path, rejection_path: Path
) -> None:
    """Require fail-closed refusal of a corrupt checkpoint result and byte-exact restoration."""
    projection, checkpoint, archived = load_simulation_json(archived_simulation_path)
    restored = restored_simulation_path.read_bytes()
    _need(archived == restored, "restored simulation.json bytes differ from archived baseline")
    _need(projection["complete"] is True, "archived simulation.json is not complete")
    items = _coverage_items(checkpoint)
    _need(
        all(
            item.get("state") == "complete" and isinstance(item.get("result"), dict)
            for item in items
        ),
        "archived simulation.json has no terminal result",
    )
    rejection = _load(rejection_path)
    _need(_is_int(rejection.get("exit_code"), 2), "corrupt resume did not exit 2")
    diagnostic = rejection.get("diagnostic")
    _need(
        isinstance(diagnostic, str) and bool(diagnostic.strip()),
        "corrupt resume diagnostic is missing",
    )
    attempts = rejection.get("attempts_before")
    _need(
        isinstance(attempts, list) and attempts == rejection.get("attempts_after"),
        "corrupt resume created an attempt",
    )
    _need(rejection.get("eda_processes_started") == [], "corrupt resume launched EDA")
    _need(_is_int(rejection.get("control_exit_code"), 0), "restored control did not exit 0")
    _need(
        attempts == rejection.get("attempts_after_restore"), "restored completed work item reran"
    )
    _need(rejection.get("control_eda_processes_started") == [], "restored control launched EDA")
    valid_sha256 = _digest(archived)
    _need(rejection.get("valid_sha256") == valid_sha256, "archived simulation.json digest differs")
    _need(
        rejection.get("restored_sha256") == valid_sha256, "restored simulation.json digest differs"
    )
    _need(
        rejection.get("corrupt_sha256") != valid_sha256, "corrupt simulation.json digest unchanged"
    )
