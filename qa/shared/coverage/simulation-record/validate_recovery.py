"""Validate retained corrupt-terminal recovery evidence for a Target's ``simulation.json``."""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

# Direct script execution must find repository-owned QA helpers without installation.
sys.path.insert(0, str(Path(__file__).resolve().parents[4]))
from qa.shared.campaign_artifacts import load_simulation_json, work_items


def _need(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def _digest(value: bytes) -> str:
    return "sha256:" + hashlib.sha256(value).hexdigest()


def _load(path: Path) -> dict[str, object]:
    value = json.loads(path.read_bytes())
    if not isinstance(value, dict):
        raise ValueError(f"{path}: expected a JSON object")
    return value


def validate_corrupt_terminal(
    archived_simulation_path: Path, restored_simulation_path: Path, rejection_path: Path
) -> None:
    """Require fail-closed refusal of a corrupt checkpoint result and byte-exact restoration."""
    _projection, checkpoint, archived = load_simulation_json(archived_simulation_path)
    restored = restored_simulation_path.read_bytes()
    _need(archived == restored, "restored simulation.json bytes differ from archived baseline")
    items = work_items(checkpoint)
    _need(
        len(items) == 1
        and items[0].get("state") == "complete"
        and isinstance(items[0].get("result"), dict),
        "archived simulation.json has no terminal result",
    )
    rejection = _load(rejection_path)
    _need(rejection.get("exit_code") == 2, "corrupt resume did not exit 2")
    # The 0.6.0 release QA Run confirms the wording; until then any refusal passes.
    diagnostic = rejection.get("diagnostic")
    _need(
        isinstance(diagnostic, str) and bool(diagnostic.strip()),
        "corrupt resume diagnostic is missing",
    )
    attempts = rejection.get("attempts_before")
    _need(attempts == rejection.get("attempts_after"), "corrupt resume created an attempt")
    control = rejection.get("control_diagnostic")
    _need(
        rejection.get("control_exit_code") == 2
        and isinstance(control, str)
        and "booley flow sim" in control
        and "--coverage" in control,
        "restored control was not refused with a new --coverage run",
    )
    _need(
        attempts == rejection.get("attempts_after_restore"), "restored completed work item reran"
    )
    _need(rejection.get("eda_processes_started") == [], "corrupt resume launched EDA")
    valid_sha256 = _digest(archived)
    _need(rejection.get("valid_sha256") == valid_sha256, "archived simulation.json digest differs")
    _need(
        rejection.get("restored_sha256") == valid_sha256, "restored simulation.json digest differs"
    )
    _need(
        rejection.get("corrupt_sha256") != valid_sha256, "corrupt simulation.json digest unchanged"
    )
