"""Validate refusal of an unfinished aggregate coverage Simulation Record resume."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import cast

# Direct script execution must find repository-owned QA helpers without installation.
sys.path.insert(0, str(Path(__file__).resolve().parents[4]))
from qa.shared.campaign_artifacts import attempt_directory, load_simulation_json, work_items


def _load(path: Path) -> dict[str, object]:
    value = json.loads(path.read_bytes())
    if not isinstance(value, dict):
        raise ValueError(f"{path}: expected a JSON object")
    return value


def _need(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def _validate_interrupted(simulation_path: Path) -> None:
    _projection, checkpoint, _raw = load_simulation_json(simulation_path)
    items = work_items(checkpoint)
    _need(len(items) == 1, "expected one coverage work item")
    work_item = items[0]
    _need(work_item.get("kind") == "coverage_aggregate", "work item is not coverage aggregate")
    _need(work_item.get("result") is None, "interrupted aggregate has a terminal result")
    _need(work_item.get("state") == "running", "interrupted aggregate is not running")
    count = work_item.get("attempt_count")
    _need(type(count) is int and count >= 1, "interrupted aggregate has no attempt")
    attempt = work_item.get("active_attempt")
    _need(isinstance(attempt, dict), "interrupted aggregate has no active attempt")
    directory = attempt_directory(simulation_path, work_item, cast("dict[str, object]", attempt))
    path = simulation_path.parent
    for part in directory.relative_to(path).parts:
        path = path / part
        _need(not path.is_symlink(), f"{path}: interrupted attempt directory is a link")
    _need(directory.is_dir(), "interrupted attempt directory is missing")


def validate(simulation_path: Path, rejection_path: Path) -> None:
    """Require refusal of an unfinished coverage aggregate resume without mutation."""
    _validate_interrupted(simulation_path)
    rejection = _load(rejection_path)
    _need(rejection.get("exit_code") == 2, "unfinished coverage resume did not exit 2")
    _need(rejection.get("dry_run_exit_code") == 2, "unfinished coverage dry-run did not exit 2")
    diagnostic = rejection.get("diagnostic")
    _need(
        isinstance(diagnostic, str)
        and "booley flow sim" in diagnostic
        and "--coverage" in diagnostic,
        "refusal does not name a new coverage run",
    )
    before = rejection.get("attempts_before")
    _need(
        isinstance(before, list) and before == rejection.get("attempts_after"),
        "refused resume changed or omitted the attempt inventory",
    )
    _need(rejection.get("eda_launches") == 0, "refused resume launched EDA")
    _need(rejection.get("control_exit_code") == 0, "fresh coverage control did not succeed")
