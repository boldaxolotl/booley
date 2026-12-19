"""Read-only structural validator for retained PicoRV32 Simulation Record QA evidence."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import cast

# Direct script execution must find repository-owned QA helpers without installation.
sys.path.insert(0, str(Path(__file__).resolve().parents[5]))
from qa.shared.campaign_artifacts import (
    canonical,
    canonical_sha256,
    frozen_manifest,
    load_simulation_json,
    work_items,
)


def _need(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def _selected_test(item: dict[str, object]) -> str:
    selection = item.get("selection")
    _need(isinstance(selection, dict), "work-item selection is missing")
    selected = cast("dict[str, object]", selection).get("names")
    _need(
        isinstance(selected, list) and len(cast("list[object]", selected)) == 1,
        "ordinary work item must select one test",
    )
    name = cast("list[object]", selected)[0]
    _need(isinstance(name, str), "work-item test name is invalid")
    return cast(str, name)


def validate_record(simulation_path: Path) -> dict[str, object]:
    """Require a consistent checkpoint whose complete record has every result."""
    projection, checkpoint, _raw = load_simulation_json(simulation_path)
    if projection.get("complete") is True:
        _need(
            all(
                item.get("state") == "complete" and isinstance(item.get("result"), dict)
                for item in work_items(checkpoint)
            ),
            "complete Simulation Record has an unfinished work item",
        )
    return {
        "simulation_record_id": projection.get("simulation_record_id"),
        "manifest_sha256": checkpoint.get("manifest_sha256"),
    }


def _item_for(checkpoint: dict[str, object], test: str) -> dict[str, object]:
    for item in work_items(checkpoint):
        if _selected_test(item) == test:
            return item
    raise ValueError(f"no work item selects {test!r}")


def validate_interrupted_resume(
    simulation_before: Path,
    simulation_after: Path,
    *,
    completed_test: str,
    completed_attempts_before: int,
    completed_attempts_after: int,
    interrupted_attempts_before: int,
    interrupted_attempts_after: int,
) -> None:
    """Prove completed work stayed immutable while interrupted work retried."""
    _before, checkpoint_before, _raw = load_simulation_json(simulation_before)
    _after, checkpoint_after, _raw = load_simulation_json(simulation_after)
    _need(
        checkpoint_before.get("manifest_sha256") == checkpoint_after.get("manifest_sha256")
        and canonical(frozen_manifest(checkpoint_before))
        == canonical(frozen_manifest(checkpoint_after)),
        "resume changed the frozen manifest",
    )
    completed = _item_for(checkpoint_before, completed_test)
    _need(
        completed.get("state") == "complete" and isinstance(completed.get("result"), dict),
        "completed work item had no result before resume",
    )
    after = _item_for(checkpoint_after, completed_test)
    _need(
        after.get("state") == "complete"
        and after.get("active_attempt") is None
        and after.get("attempt_count") == completed.get("attempt_count"),
        "completed work item was reopened during resume",
    )
    _need(
        canonical(completed.get("result")) == canonical(after.get("result")),
        "completed result changed during resume",
    )
    _need(
        completed_attempts_before == completed_attempts_after,
        "completed work received another attempt",
    )
    _need(
        interrupted_attempts_after == interrupted_attempts_before + 1,
        "interrupted work did not receive exactly one retry",
    )


def validate_rejection(
    *,
    exit_code: int,
    attempts_before: list[str],
    attempts_after: list[str],
    simulator_started: bool,
    diagnostic: str,
) -> None:
    """Validate duplicate-selection or workload-mismatch fail-closed evidence."""
    _need(exit_code == 2, "rejection did not exit 2")
    _need(attempts_before == attempts_after, "rejection created an attempt")
    _need(not simulator_started, "rejection launched a simulator")
    _need(bool(diagnostic.strip()), "rejection diagnostic is missing")


def validate(simulation_path: Path, expected: list[str]) -> dict[str, object]:
    _need(len(expected) == len(set(expected)), "duplicate expected test name")
    _projection, checkpoint, raw = load_simulation_json(simulation_path)
    _need(raw.endswith(b"\n"), "simulation.json is not newline-terminated")
    _need(
        [_selected_test(item) for item in work_items(checkpoint)] == expected,
        "work-item order differs",
    )
    required = checkpoint.get("required_suite")
    _need(isinstance(required, dict), "Required Simulation Suite is missing")
    fingerprints = checkpoint.get("fingerprints")
    _need(isinstance(fingerprints, dict), "checkpoint fingerprints are missing")
    _need(
        isinstance(cast("dict[str, object]", fingerprints).get("workload_sha256"), str),
        "workload fingerprint is missing",
    )
    return {
        "simulation": str(simulation_path.resolve()),
        "manifest_sha256": checkpoint.get("manifest_sha256"),
        "frozen_sha256": canonical_sha256(frozen_manifest(checkpoint)),
        "selection": expected,
        "required_suite": cast("dict[str, object]", required).get("names"),
        "work_items": len(expected),
    }


def _lines(path: Path) -> list[str]:
    """Read a newline-separated listing, ignoring blank lines."""
    return [line.strip() for line in path.read_text().splitlines() if line.strip()]


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    selection = commands.add_parser("selection", help="exact ordered selection and checkpoint")
    selection.add_argument("simulation", type=Path)
    selection.add_argument("--expected-test", action="append", required=True)
    record = commands.add_parser("record", help="checkpoint identity and complete results")
    record.add_argument("simulation", type=Path)
    resume = commands.add_parser("resume", help="completed work immutable across resume")
    resume.add_argument("--before", type=Path, required=True)
    resume.add_argument("--after", type=Path, required=True)
    resume.add_argument("--completed-test", required=True)
    for name in ("completed", "interrupted"):
        for when in ("before", "after"):
            resume.add_argument(f"--{name}-attempts-{when}", type=int, required=True)
    rejection = commands.add_parser("rejection", help="fail-closed rejection evidence")
    rejection.add_argument("--exit-code", type=int, required=True)
    rejection.add_argument("--attempts-before", type=Path, required=True)
    rejection.add_argument("--attempts-after", type=Path, required=True)
    rejection.add_argument("--simulator-started", action="store_true")
    rejection.add_argument("--diagnostic", type=Path, required=True)
    return parser


def _run(args: argparse.Namespace) -> dict[str, object]:
    if args.command == "selection":
        return validate(args.simulation, args.expected_test)
    if args.command == "record":
        return validate_record(args.simulation)
    if args.command == "resume":
        validate_interrupted_resume(
            args.before,
            args.after,
            completed_test=args.completed_test,
            completed_attempts_before=args.completed_attempts_before,
            completed_attempts_after=args.completed_attempts_after,
            interrupted_attempts_before=args.interrupted_attempts_before,
            interrupted_attempts_after=args.interrupted_attempts_after,
        )
    else:
        validate_rejection(
            exit_code=args.exit_code,
            attempts_before=_lines(args.attempts_before),
            attempts_after=_lines(args.attempts_after),
            simulator_started=args.simulator_started,
            diagnostic=args.diagnostic.read_text(),
        )
    return {"check": args.command, "valid": True}


def main() -> None:
    parser = _parser()
    args = parser.parse_args()
    try:
        result = _run(args)
    except (OSError, ValueError, json.JSONDecodeError) as error:
        parser.exit(2, f"Simulation Record evidence invalid: {error}\n")
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
