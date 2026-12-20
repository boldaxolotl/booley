"""Validate retained Taxi Cocotb-batch and MCP Simulation Record evidence.

Both validators read a Target's ``simulation.json`` v5, as Booley 0.6 writes it.
"""

from __future__ import annotations

import hashlib
import json
import re
import sys
from collections import Counter
from pathlib import Path, PurePosixPath
from typing import cast

# Direct script execution must find repository-owned QA helpers without installation.
sys.path.insert(0, str(Path(__file__).resolve().parents[5]))
from qa.shared.campaign_artifacts import (
    attempt_directory,
    canonical,
    frozen_manifest,
    load_simulation_json,
    manifest_digest,
    work_items,
)

_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
_OBSERVATION_PREVIEW_LIMIT = 32
_OBSERVATION_FIELDS = {
    "test",
    "execution",
    "failure_class",
    "functional",
    "assertions",
    "assertion_count",
    "cycle_count",
    "detail",
    # Paths of the Test Run's own log and trace, relative to its ``simulation.json``.
    "log",
    "trace",
}
_ARTIFACT_FIELDS = {"path_base", "path", "bytes", "sha256", "kind", "owner"}
# Simulation Record artifact name -> typed reference kind; ``coverage`` exists only for coverage runs.
_REQUIRED_ARTIFACTS = {"simulation": "simulation_projection"}
_OPTIONAL_ARTIFACTS = {"coverage": "coverage_record_reference"}
# Booley 0.5 also referenced the record manifest, which Booley 0.6 no longer writes.
_OLDER_ARTIFACT = "manifest"


def _load(path: Path) -> dict[str, object]:
    return _decode(path.read_bytes(), str(path))


def _decode(raw: bytes, label: str) -> dict[str, object]:
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError(f"{label}: expected a JSON object")
    return value


def _need(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def _file_digest(raw: bytes) -> str:
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def _is_digest(value: object) -> bool:
    return isinstance(value, str) and _DIGEST.fullmatch(value) is not None


def _is_count(value: object) -> bool:
    return type(value) is int and value >= 0


def _selected_tests(items: list[dict[str, object]]) -> list[object]:
    """Return every test the checkpoint selects, in work-item order."""
    _need(bool(items), "checkpoint work items are missing")
    names: list[object] = []
    for item in items:
        selection = item.get("selection")
        _need(isinstance(selection, dict), "checkpoint selection is missing")
        selected = cast("dict[str, object]", selection).get("names")
        _need(isinstance(selected, list) and bool(selected), "checkpoint selection names no test")
        names.extend(cast("list[object]", selected))
    return names


def validate_cocotb_batch(simulation_path: Path, interrupted_copy_path: Path) -> None:
    """Require one interrupted batch attempt followed by one whole-batch retry.

    ``simulation_path`` is the Target's ``simulation.json`` after the resume.
    ``interrupted_copy_path`` is the copy of that file taken after the
    interruption and before the resume.
    """
    _, checkpoint, _ = load_simulation_json(simulation_path)
    _, copy_checkpoint, _ = load_simulation_json(interrupted_copy_path)
    frozen = frozen_manifest(checkpoint)
    # The frozen workload carries the Simulation Record identity and manifest digest.
    _need(
        canonical(frozen_manifest(copy_checkpoint)) == canonical(frozen),
        "interrupted copy and resumed simulation.json do not bind the same frozen workload",
    )
    _need_sealed_workload(checkpoint)
    work_item = _batch_work_item(frozen)
    _need_workload_fingerprint(frozen)
    interrupted = _interrupted_attempt(work_items(copy_checkpoint)[0])
    result = _resumed_result(work_items(checkpoint)[0], interrupted)
    expected = {
        attempt_directory(simulation_path, work_item, attempt) for attempt in (interrupted, result)
    }
    attempts = next(iter(expected)).parent
    _need(
        attempts.parent.is_dir() and not attempts.parent.is_symlink(),
        "work-item directory is missing",
    )
    present = set(attempts.iterdir()) if attempts.is_dir() else set()
    _need(
        present == expected and all(path.is_dir() and not path.is_symlink() for path in present),
        "batch does not have one interrupted and one resumed attempt",
    )
    _validate_batch_observations(result, work_item)


def _batch_work_item(manifest: dict[str, object]) -> dict[str, object]:
    work_items = manifest.get("work_items")
    _need(isinstance(work_items, list) and len(work_items) == 1, "expected one work item")
    work_item = work_items[0]
    _need(isinstance(work_item, dict), "Cocotb work item is invalid")
    _need(work_item.get("kind") == "cocotb_batch", "work item is not a Cocotb batch")
    return work_item


def _need_sealed_workload(checkpoint: dict[str, object]) -> None:
    _need(
        manifest_digest(checkpoint) == checkpoint["manifest_sha256"],
        "checkpoint manifest digest differs from its frozen workload",
    )


def _need_workload_fingerprint(manifest: dict[str, object]) -> None:
    fingerprints = manifest.get("fingerprints")
    _need(isinstance(fingerprints, dict), "manifest fingerprints are missing")
    _need(
        _is_digest(cast("dict[str, object]", fingerprints).get("workload_sha256")),
        "manifest workload fingerprint is missing",
    )


def _interrupted_attempt(item: dict[str, object]) -> dict[str, object]:
    """Return the first attempt the interruption left active in the pre-resume copy."""
    active = item.get("active_attempt")
    _need(
        item.get("state") == "running"
        and item.get("attempt_count") == 1
        and item.get("result") is None
        and isinstance(active, dict)
        and cast("dict[str, object]", active).get("attempt_ordinal") == 1,
        "interrupted copy has no interrupted first attempt",
    )
    return cast("dict[str, object]", active)


def _resumed_result(item: dict[str, object], interrupted: dict[str, object]) -> dict[str, object]:
    """Return the terminal result, which binds the one attempt the resume started."""
    result = item.get("result")
    _need(
        item.get("state") == "complete"
        and item.get("active_attempt") is None
        and isinstance(result, dict)
        and cast("dict[str, object]", result).get("state") == "completed",
        "resumed batch did not complete",
    )
    result = cast("dict[str, object]", result)
    _need(
        item.get("attempt_count") == 2 and result.get("attempt_ordinal") == 2,
        "terminal result does not bind the resumed second attempt",
    )
    _need(
        result.get("attempt_id") != interrupted.get("attempt_id"), "batch retry reused an attempt"
    )
    return result


def _validate_batch_observations(result: dict[str, object], work_item: dict[str, object]) -> None:
    observations = result.get("observations")
    _need(
        isinstance(observations, list) and len(observations) > 1,
        "batch has no per-test observations",
    )
    names = []
    for observation in observations:
        _need(isinstance(observation, dict), "Cocotb observation is invalid")
        name = observation.get("test")
        _need(isinstance(name, str) and name, "Cocotb observation has no test name")
        names.append(name)
    _need(len(names) == len(set(names)), "Cocotb observation names repeat")
    selection = work_item.get("selection")
    _need(isinstance(selection, dict), "Cocotb selection is missing")
    _need(selection.get("kind") == "named", "Cocotb selection is not exact named selection")
    _need(selection.get("names") == names, "Cocotb observations differ from exact selection")
    _need(
        all(observation.get("attempt_id") is None for observation in observations),
        "per-test observations claim independent Simulation Attempts",
    )


def validate_mcp_response(
    response_path: Path,
    max_bytes: int,
    report_invocation: Path,
    *,
    external_origin_target: Path | None = None,
) -> None:
    """Require a bounded response whose artifact references and tests authenticate.

    ``report_invocation`` is the retained numbered invocation directory of the
    MCP run (``.../flow-reports/sim/<n>``). ``external_origin_target`` is the
    origin Simulation Record's Target directory, needed only when the response
    refers to a Simulation Record another invocation produced.
    """
    raw = response_path.read_bytes()
    _need(0 < len(raw) <= max_bytes, "MCP response exceeds the declared bound")
    response = _load(response_path)
    envelope = response.get("result", response)
    _need(isinstance(envelope, dict), "MCP result envelope is missing")
    content = envelope.get("content")
    _need(isinstance(content, list) and content, "MCP text card is missing")
    text = "\n".join(item.get("text", "") for item in content if isinstance(item, dict))
    # MCP clients serialize the structured payload under either spelling.
    structured = envelope.get("structuredContent", envelope.get("structured_content"))
    _need(isinstance(structured, dict), "MCP structured output is missing")
    reports = structured.get("reports")
    _need(isinstance(reports, list) and reports, "MCP structured report is missing")
    report = reports[0]
    _need(isinstance(report, dict), "MCP structured report is invalid")
    exit_code = report.get("exit_code")
    _need(type(exit_code) is int, "MCP exit code is missing")
    _need(f"EXIT_CODE: {exit_code}" in text, "MCP text card exit code differs")
    detail = report.get("detail")
    _need(isinstance(detail, dict), "MCP report detail is missing")
    simulation_records = detail.get("records")
    _need(
        isinstance(simulation_records, dict) and simulation_records,
        "MCP Simulation Record details are missing",
    )
    bases = {
        "report_invocation": report_invocation,
        "reports_root": report_invocation.parent.parent,
        "external_origin_target": external_origin_target,
    }
    for simulation_record in simulation_records.values():
        _validate_mcp_simulation_record(simulation_record, bases)


def _validate_mcp_simulation_record(value: object, bases: dict[str, Path | None]) -> None:
    _need(isinstance(value, dict), "MCP Simulation Record detail is invalid")
    _need(
        value.get("grade") in {"pass", "fail", "error", "inconclusive"},
        "MCP Simulation Record grade is invalid",
    )
    _need(isinstance(value.get("complete"), bool), "MCP Simulation Record completion is missing")
    # A passing record is sent as a stub without the observation preview.
    preview = "observations" in value
    if preview:
        total = _validate_mcp_observations(value)
    else:
        _need(value["grade"] == "pass", "MCP observation preview is missing")
        total = _validate_mcp_passing_counts(value)
    retained = _read_mcp_artifacts(value, bases)
    _validate_mcp_checkpoint_binding(value, retained["simulation"], total, preview=preview)


def _read_mcp_artifacts(
    simulation_record: dict[str, object], bases: dict[str, Path | None]
) -> dict[str, Path]:
    """Authenticate every Simulation Record artifact reference and return the retained files."""
    owner = simulation_record.get("simulation_record_id")
    _need(isinstance(owner, str) and owner, "MCP Simulation Record identity is missing")
    artifacts = simulation_record.get("artifacts")
    _need(isinstance(artifacts, dict), "MCP Simulation Record artifacts are missing")
    _need(
        _OLDER_ARTIFACT not in artifacts,
        "MCP response carries a record manifest reference from an older Booley; "
        "rerun the step with Booley 0.6 or later",
    )
    known = _REQUIRED_ARTIFACTS | _OPTIONAL_ARTIFACTS
    _need(set(artifacts) <= set(known), "MCP Simulation Record artifacts are unexpected")
    for key in _REQUIRED_ARTIFACTS:
        _need(key in artifacts, f"MCP {key} artifact reference is missing")
    return {
        key: _read_artifact(f"MCP {key} artifact reference", reference, known[key], owner, bases)
        for key, reference in artifacts.items()
    }


def _read_artifact(
    label: str, reference: object, kind: str, owner: str, bases: dict[str, Path | None]
) -> Path:
    """Authenticate one typed artifact reference against its retained file."""
    _need(
        isinstance(reference, dict) and set(reference) == _ARTIFACT_FIELDS,
        f"{label} is not a typed artifact reference",
    )
    _need(reference["path_base"] in bases, f"{label} base is invalid")
    _need(reference["kind"] == kind, f"{label} kind differs")
    _need(reference["owner"] == owner, f"{label} owner differs")
    path = reference["path"]
    _need(isinstance(path, str) and path, f"{label} path is missing")
    relative = PurePosixPath(path)
    _need(not relative.is_absolute() and ".." not in relative.parts, f"{label} path escapes")
    _need(_is_count(reference["bytes"]) and reference["bytes"] > 0, f"{label} size is invalid")
    _need(_is_digest(reference["sha256"]), f"{label} digest is invalid")
    base = bases[reference["path_base"]]
    _need(base is not None, f"{label} base location is not retained")
    retained = base / relative
    _need(retained.is_file() and not retained.is_symlink(), f"{label} file is not retained")
    raw = retained.read_bytes()
    _need(len(raw) == reference["bytes"], f"{label} retained size differs")
    _need(_file_digest(raw) == reference["sha256"], f"{label} retained digest differs")
    return retained


def _validate_mcp_checkpoint_binding(
    simulation_record: dict[str, object], simulation_path: Path, total: int, *, preview: bool
) -> None:
    """Bind the response to the authenticated checkpoint's identity and selected tests."""
    projection, checkpoint, _ = load_simulation_json(simulation_path)
    _need(
        projection["simulation_record_id"] == simulation_record["simulation_record_id"],
        "MCP response names a foreign Simulation Record",
    )
    _need_sealed_workload(checkpoint)
    selected = _selected_tests(work_items(checkpoint))
    _need(total == len(selected), "MCP observation total differs from the checkpoint selection")
    if not preview:
        return
    _need(
        simulation_record.get("manifest_sha256") == checkpoint["manifest_sha256"],
        "MCP manifest digest differs from the retained checkpoint",
    )
    observed = [item["test"] for item in simulation_record["observations"]]
    _need(
        observed == selected[:_OBSERVATION_PREVIEW_LIMIT],
        "MCP observations differ from the checkpoint selection",
    )


def _validate_mcp_observations(value: dict[str, object]) -> int:
    """Check a full record's preview against its counts; return the observation total."""
    observations = value.get("observations")
    total = value.get("observation_total")
    truncated = value.get("observations_truncated")
    _need(isinstance(observations, list), "MCP observation preview is missing")
    _need(_is_count(total), "MCP observation total is invalid")
    _need(isinstance(truncated, bool), "MCP observation truncation flag is missing")
    _need(
        len(observations) == min(total, _OBSERVATION_PREVIEW_LIMIT),
        "MCP observation preview length disagrees",
    )
    _need(truncated == (total > len(observations)), "MCP observation truncation flag disagrees")
    for observation in observations:
        _validate_mcp_observation(observation)
    counts = _mcp_observation_counts(value)
    for key, counter in counts.items():
        preview = Counter(str(item[key]) for item in observations)
        _need(
            all(counter.get(name, 0) >= count for name, count in preview.items()),
            f"MCP {key} counts contradict preview",
        )
        if not truncated:
            _need(dict(counter) == dict(preview), f"MCP {key} counts differ from preview")
    _need(_mcp_observation_total(counts) == total, "MCP observation totals disagree")
    return total


def _mcp_observation_counts(value: dict[str, object]) -> dict[str, dict[str, int]]:
    counts = value.get("observation_counts")
    _need(isinstance(counts, dict), "MCP observation counts are missing")
    for key in ("execution", "functional", "assertions"):
        counter = counts.get(key)
        _need(isinstance(counter, dict) and counter, f"MCP {key} observations are missing")
        _need(
            all(isinstance(name, str) and _is_count(count) for name, count in counter.items()),
            f"MCP {key} observation counts are invalid",
        )
    return {key: counts[key] for key in ("execution", "functional", "assertions")}


def _mcp_observation_total(counts: dict[str, dict[str, int]]) -> int:
    """The one positive total all three observation axes sum to."""
    totals = {sum(counter.values()) for counter in counts.values()}
    _need(len(totals) == 1 and min(totals) > 0, "MCP observation totals disagree")
    return totals.pop()


def _validate_mcp_passing_counts(value: dict[str, object]) -> int:
    """Require a stub's counts to agree with its ``pass`` grade; return their total."""
    counts = _mcp_observation_counts(value)
    _need(
        set(counts["execution"]) == {"completed"}
        and set(counts["functional"]) == {"pass"}
        and set(counts["assertions"]) <= {"clean", "not_observed"},
        "MCP passing counts contradict the grade",
    )
    return _mcp_observation_total(counts)


def _validate_mcp_observation(value: object) -> None:
    _need(
        isinstance(value, dict) and set(value) == _OBSERVATION_FIELDS,
        "MCP observation fields differ",
    )
    _need(
        value["test"] is None or isinstance(value["test"], str), "MCP observation test is invalid"
    )
    _need(
        value["execution"]
        in {
            "completed",
            "timeout",
            "crash",
            "setup_error",
            "blocked_by_build",
            "aborted",
            "not_run",
        },
        "MCP execution observation is invalid",
    )
    _need(
        value["failure_class"] in {None, "design", "infrastructure"},
        "MCP failure class is invalid",
    )
    _need(
        value["functional"] in {"pass", "fail", "inconclusive", "not_observed"},
        "MCP functional observation is invalid",
    )
    _need(
        value["assertions"] in {"clean", "dirty", "not_observed"},
        "MCP assertion observation is invalid",
    )
    _need(_is_count(value["assertion_count"]), "MCP assertion count is invalid")
    cycles = value["cycle_count"]
    _need(cycles is None or _is_count(cycles), "MCP cycle count is invalid")
    _need(isinstance(value["detail"], dict), "MCP observation detail is invalid")
    for key in ("log", "trace"):
        # ``None`` means the Test Run left no such file.
        path = value[key]
        _need(
            path is None
            or (
                isinstance(path, str)
                and bool(path)
                and not PurePosixPath(path).is_absolute()
                and ".." not in PurePosixPath(path).parts
            ),
            f"MCP observation {key} path is invalid",
        )
