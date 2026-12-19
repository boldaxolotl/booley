"""Validate retained Taxi bounded-parallel Simulation Record evidence.

The timeline document is the operator's own measurement of one parallel run:

- ``intervals``: one measured simulator process per Simulation Attempt with
  ``test``, ``start_ns``, ``end_ns``, ``work_item_id``, ``attempt_id``,
  ``run_directory``, ``relative_output``, ``token``, ``output_text``, and
  ``output`` (``path`` and ``sha256`` of the retained copy of the attempt's
  output file, relative to the timeline document).

``token`` must equal the interval's test name: the fixture writes the test
name into its output file, and the attempt's run log is searched for
``+test=<token>``.

The Booley input is the Target's ``simulation.json``, read in place or from a
copy, with the Simulation Attempt directories under ``record/work-items/``
beside it.
"""

from __future__ import annotations

import hashlib
import json
import re
import sys
from pathlib import Path, PurePosixPath
from typing import cast

# Direct script execution must find repository-owned QA helpers without installation.
sys.path.insert(0, str(Path(__file__).resolve().parents[5]))
from qa.shared.campaign_artifacts import attempt_directory, load_simulation_json, work_items

_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
_EVIDENCE_FIELDS = {"path", "bytes", "sha256", "kind", "owner"}
_SHARED_OUTPUT = "qa-shared-name.txt"
_EXPECTED_TESTS = ["slow-first", "slow-fail", "slow-last"]
_EXPECTED_GRADES = ["pass", "fail", "pass"]


def _load(path: Path) -> dict[str, object]:
    value = json.loads(path.read_bytes())
    if not isinstance(value, dict):
        raise ValueError(f"{path}: expected a JSON object")
    return cast("dict[str, object]", value)


def _need(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def _file_digest(raw: bytes) -> str:
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def _is_digest(value: object) -> bool:
    return isinstance(value, str) and _DIGEST.fullmatch(value) is not None


def _is_timestamp(value: object) -> bool:
    return type(value) is int


def _is_name(value: object) -> bool:
    return isinstance(value, str) and bool(value)


def _relative(path: object, label: str) -> PurePosixPath:
    """Return a contained relative path, rejecting absolute and parent-escaping ones."""
    _need(_is_name(path), f"{label} path is missing")
    relative = PurePosixPath(cast(str, path))
    _need(not relative.is_absolute() and ".." not in relative.parts, f"{label} path escapes")
    return relative


def _read_retained(root: Path, path: object, label: str) -> bytes:
    """Read one retained regular file named by a relative path below ``root``."""
    retained = root / _relative(path, label)
    _need(retained.is_file() and not retained.is_symlink(), f"{label} file is not retained")
    return retained.read_bytes()


def _intervals(document: dict[str, object]) -> list[dict[str, object]]:
    value = document.get("intervals")
    _need(isinstance(value, list) and bool(value), "process intervals are missing")
    intervals: list[dict[str, object]] = []
    for item in cast("list[object]", value):
        _need(isinstance(item, dict), "process interval is invalid")
        interval = cast("dict[str, object]", item)
        start, end = interval.get("start_ns"), interval.get("end_ns")
        _need(
            _is_timestamp(start) and _is_timestamp(end) and cast(int, start) < cast(int, end),
            "process interval bounds are invalid",
        )
        intervals.append(interval)
    return intervals


def validate_attempt_isolation(timeline_path: Path, simulation_path: Path) -> None:
    """Require one common relative output name with distinct attempt-owned content.

    ``simulation_path`` is the Target's ``simulation.json``; its Simulation
    Attempt directories sit under ``record/work-items/`` beside it.
    """
    intervals = _intervals(_load(timeline_path))
    _need(len(intervals) >= 3, "attempt-isolation case requires at least three attempts")
    relative_paths = {item.get("relative_output") for item in intervals}
    _need(relative_paths == {_SHARED_OUTPUT}, "relative output names differ")
    directories = [item.get("run_directory") for item in intervals]
    tokens = [item.get("token") for item in intervals]
    measured_items = [item.get("work_item_id") for item in intervals]
    _need(all(_is_name(value) for value in directories), "run directory is missing")
    _need(all(_is_name(value) for value in tokens), "attempt token is missing")
    _need(all(_is_name(value) for value in measured_items), "work-item identity is missing")
    _need(len(set(directories)) == len(directories), "parallel run directories collide")
    _need(len(set(tokens)) == len(tokens), "parallel attempt tokens collide")
    _need(len(set(measured_items)) == len(intervals), "process intervals reuse a work item")
    _projection, checkpoint, _raw = load_simulation_json(simulation_path)
    finished = {
        item.get("work_item_id"): item
        for item in work_items(checkpoint)
        if isinstance(item.get("work_item_id"), str) and isinstance(item.get("result"), dict)
    }
    attempts = _attempt_directories(simulation_path)
    for item in intervals:
        _need(item.get("token") == item.get("test"), "attempt token is not the test name")
        _need(item.get("token") == item.get("output_text"), "attempt output is contaminated")
        work_item = finished.get(item["work_item_id"])
        _need(work_item is not None, "measured work item has no Simulation Result")
        result = cast("dict[str, object]", cast("dict[str, object]", work_item)["result"])
        attempt_id = item.get("attempt_id")
        _need(result.get("attempt_id") == attempt_id, "Simulation Result names another attempt")
        directory = attempt_directory(
            simulation_path, cast("dict[str, object]", work_item), result
        )
        _need(
            attempts.get(cast(str, attempt_id)) == directory,
            "Simulation Attempt identity is missing",
        )
        _need(
            str(attempt_id) in PurePosixPath(str(item["run_directory"])).name,
            "run directory is not attempt-scoped",
        )
        _validate_retained_output(item, timeline_path.parent)
        _validate_attempt_log(item, result, directory, tokens)


def _attempt_directories(simulation_path: Path) -> dict[str, Path]:
    """Index the Target's Simulation Attempt directories by the attempt id they name."""
    attempts: dict[str, Path] = {}
    record = simulation_path.parent / "record"
    for path in sorted(record.glob("work-items/*/attempts/*")):
        _ordinal, _separator, attempt_id = path.name.partition("-")
        _need(attempt_id not in attempts, "Simulation Attempt identity repeats")
        attempts[attempt_id] = path
    _need(bool(attempts), "Simulation Record has no Simulation Attempts")
    return attempts


def _validate_retained_output(item: dict[str, object], evidence_root: Path) -> None:
    token = item["token"]
    artifact = item.get("output")
    _need(isinstance(artifact, dict), "output evidence is missing")
    output = cast("dict[str, object]", artifact)
    path = output.get("path")
    _need(
        isinstance(path, str) and str(item["attempt_id"]) in path,
        "output path is not attempt-scoped",
    )
    _need(_is_digest(output.get("sha256")), "output digest is invalid")
    raw = _read_retained(evidence_root, path, "output")
    _need(_file_digest(raw) == output["sha256"], "output retained digest differs")
    _need(raw.rstrip(b"\n") == str(token).encode(), "output retained token differs")


def _validate_attempt_log(
    item: dict[str, object], result: dict[str, object], attempt_path: Path, tokens: list[object]
) -> None:
    """Authenticate the attempt's own run log and require only its own token in it."""
    evidence = result.get("evidence")
    _need(isinstance(evidence, list), "Simulation Result evidence is missing")
    logs = [
        entry
        for entry in cast("list[object]", evidence)
        if isinstance(entry, dict)
        and cast("dict[str, object]", entry).get("kind") == "live_run_log"
    ]
    _need(len(logs) == 1, "Simulation Result does not reference one run log")
    raw = _read_attempt_evidence(logs[0], item["attempt_id"], attempt_path)
    text = raw.decode(errors="replace")
    _need(f"+test={item['token']}" in text, "log evidence omits the attempt token")
    _need(
        not any(f"+test={other}" in text for other in tokens if other != item["token"]),
        "log evidence is contaminated",
    )


def _need_attempt_evidence(reference: object, attempt_id: object) -> dict[str, object]:
    """Check one attempt-relative typed artifact reference without reading its file."""
    _need(
        isinstance(reference, dict)
        and set(cast("dict[str, object]", reference)) == _EVIDENCE_FIELDS,
        "evidence is not a typed artifact reference",
    )
    typed = cast("dict[str, object]", reference)
    _need(typed["owner"] == attempt_id, "evidence owner differs from the attempt")
    _need(_is_name(typed["kind"]), "evidence kind is missing")
    _relative(typed["path"], "evidence")
    size = typed["bytes"]
    _need(type(size) is int and cast(int, size) > 0, "evidence size is invalid")
    _need(_is_digest(typed["sha256"]), "evidence digest is invalid")
    return typed


def _read_attempt_evidence(reference: object, attempt_id: object, attempt_path: Path) -> bytes:
    """Authenticate one attempt-relative artifact reference against its retained file."""
    typed = _need_attempt_evidence(reference, attempt_id)
    raw = _read_retained(attempt_path, typed["path"], "evidence")
    _need(len(raw) == typed["bytes"], "evidence retained size differs")
    _need(_file_digest(raw) == typed["sha256"], "evidence retained digest differs")
    return raw


def validate_continue_after_failure(simulation_path: Path) -> None:
    """Require pass/fail/pass terminals of a strict failure, in checkpoint work-item order."""
    projection, checkpoint, _raw = load_simulation_json(simulation_path)
    items = work_items(checkpoint)
    _need(
        [_selected_test(item) for item in items] == _EXPECTED_TESTS,
        "checkpoint order differs from pass/fail/pass",
    )
    fingerprints = checkpoint.get("fingerprints")
    _need(
        isinstance(fingerprints, dict)
        and _is_digest(cast("dict[str, object]", fingerprints).get("workload_sha256")),
        "checkpoint workload fingerprint is missing",
    )
    _need(
        projection.get("complete") is True and all(_finished(item) for item in items),
        "Simulation Record reports unfinished work",
    )
    results = [cast("dict[str, object]", item["result"]) for item in items]
    result_order = [_single_observation(result).get("test") for result in results]
    grades = [result.get("grade") for result in results]
    _need(result_order == _EXPECTED_TESTS, "result order differs from the checkpoint")
    _need(grades == _EXPECTED_GRADES, "terminal grades differ")
    for result in results:
        _validate_result_identity(result)
    attempt_ids = [result["attempt_id"] for result in results]
    _need(len(set(attempt_ids)) == len(attempt_ids), "Simulation Results share an attempt")
    _need(
        projection.get("passed") is False and projection.get("inconclusive") is False,
        "Simulation Record is not a strict failure",
    )
    _need(
        _test_run_grades(projection.get("test_runs"))
        == list(zip(_EXPECTED_TESTS, _EXPECTED_GRADES, strict=True)),
        "Test Run rows differ from pass/fail/pass",
    )


def _selected_test(item: dict[str, object]) -> object:
    """Return the one test a work item selects, or ``None``."""
    selection = item.get("selection")
    names = (
        cast("dict[str, object]", selection).get("names") if isinstance(selection, dict) else None
    )
    return cast("list[object]", names)[0] if isinstance(names, list) and len(names) == 1 else None


def _finished(item: dict[str, object]) -> bool:
    count = item.get("attempt_count")
    return (
        item.get("state") == "complete"
        and item.get("active_attempt") is None
        and type(count) is int
        and cast(int, count) >= 1
        and isinstance(item.get("result"), dict)
    )


def _test_run_grades(rows: object) -> list[tuple[object, object]]:
    """Return each Test Run row's ``(test, grade)``; none when the rows are not a list."""
    listed = cast("list[object]", rows) if isinstance(rows, list) else []
    typed = [cast("dict[str, object]", row) for row in listed if isinstance(row, dict)]
    return [(row.get("test"), row.get("grade")) for row in typed]


def _single_observation(result: dict[str, object]) -> dict[str, object]:
    observations = result.get("observations")
    _need(
        isinstance(observations, list)
        and len(cast("list[object]", observations)) == 1
        and isinstance(cast("list[object]", observations)[0], dict),
        "Simulation Result does not carry one observation",
    )
    return cast("list[dict[str, object]]", observations)[0]


def _validate_result_identity(result: dict[str, object]) -> None:
    _need(result.get("state") == "completed", "Simulation Result is not a completed terminal")
    attempt_id = result.get("attempt_id")
    evidence = result.get("evidence")
    _need(
        _is_name(attempt_id) and isinstance(evidence, list) and bool(evidence),
        "Simulation Results do not authenticate work-item/attempt identity",
    )
    for reference in cast("list[object]", evidence):
        _need_attempt_evidence(reference, attempt_id)
