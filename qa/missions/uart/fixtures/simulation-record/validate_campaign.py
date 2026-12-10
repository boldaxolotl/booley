"""Read-only structural checks for retained UART Simulation Record evidence.

Every check takes a Target's ``simulation.json`` from Booley 0.6 or later.
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path, PurePath
from typing import cast

# Direct script execution must find repository-owned QA helpers without installation.
sys.path.insert(0, str(Path(__file__).resolve().parents[5]))
from qa.shared.campaign_artifacts import attempt_directory, load_simulation_json, work_items

_Finished = tuple[dict[str, object], dict[str, object], Path]
_VARIANT = re.compile(r"variant:([0-9a-f]{64})")


def _need(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def _object(value: object, message: str) -> dict[str, object]:
    _need(isinstance(value, dict), message)
    return cast("dict[str, object]", value)


def _load(path: Path) -> dict[str, object]:
    return _object(json.loads(path.read_bytes()), f"{path}: expected a JSON object")


def _workload(checkpoint: dict[str, object]) -> dict[str, object]:
    return _object(checkpoint.get("workload"), "checkpoint workload is missing")


def _run_cwd_kind(workload: dict[str, object]) -> object:
    return _object(workload.get("run_cwd"), "checkpoint run_cwd is missing").get("kind")


def _finished(simulation_path: Path, checkpoint: dict[str, object], case: str) -> list[_Finished]:
    """Return two finished work items with their results and attempt directories."""
    finished: list[_Finished] = []
    for item in work_items(checkpoint):
        result = item.get("result")
        if item.get("state") == "complete" and isinstance(result, dict):
            result = cast("dict[str, object]", result)
            finished.append((item, result, attempt_directory(simulation_path, item, result)))
    _need(
        len(finished) == len(work_items(checkpoint)) == 2,
        f"{case} case requires two finished attempts",
    )
    return finished


def _bundle_id(document: dict[str, object]) -> str:
    value = document.get("bundle_id")
    _need(isinstance(value, str) and bool(value), "Simulator Bundle identity is missing")
    return cast(str, value)


def _build_results(simulation_path: Path, pattern: str) -> list[Path]:
    return sorted((simulation_path.parent / "record").glob(pattern))


def _shared_bundle(simulation_path: Path, variant_id: object) -> dict[str, object]:
    """Return the bundle of the one published build of *variant_id*."""
    match = _VARIANT.fullmatch(variant_id) if isinstance(variant_id, str) else None
    _need(match is not None, "runtime attempts do not bind one shared build")
    digest = cast("re.Match[str]", match).group(1)
    builds = _build_results(
        simulation_path, f"build-variants/{digest}/attempts/*/build-result.json"
    )
    _need(len(builds) == 1, "shared Simulator Bundle was not published once")
    return _object(_load(builds[0]).get("bundle"), "shared build bundle is missing")


def _require_owned_copy(simulation_path: Path, attempt_dir: Path, destination: object) -> None:
    """Require the attempt's own regular-file copy of one declared runtime input."""
    relative = PurePath(destination) if isinstance(destination, str) and destination else None
    _need(
        relative is not None and not relative.anchor and ".." not in relative.parts,
        "runtime-input binding is invalid",
    )
    copy = attempt_dir / "runtime-inputs" / cast(PurePath, relative)
    where = f"{relative} of attempt {attempt_dir.name}"
    _need(copy.is_file(), f"runtime input copy {where} is missing")
    # A link or junction anywhere below the record directory moves the resolved path.
    record = simulation_path.parent / "record"
    expected = record.resolve() / copy.relative_to(record)
    _need(
        os.path.normcase(copy.resolve()) == os.path.normcase(expected),
        f"runtime input copy {where} is not owned by its attempt",
    )


def validate_runtime_isolation(simulation_path: Path) -> None:
    """Require one shared build and attempt-owned runtime-input copies."""
    _projection, checkpoint, _raw = load_simulation_json(simulation_path)
    workload = _workload(checkpoint)
    _need(_run_cwd_kind(workload) == "templated", "run_cwd is not templated")
    finished = _finished(simulation_path, checkpoint, "runtime")
    variants = {item.get("build_variant_id") for item, _result, _dir in finished}
    _need(len(variants) == 1, "runtime attempts do not bind one shared build")
    bundle = _shared_bundle(simulation_path, variants.pop())
    _need(
        bundle.get("sharing") == "shared_variant", "result does not use a shared Simulator Bundle"
    )
    shared_id = _bundle_id(bundle)
    _need(
        all(_bundle_id(result) == shared_id for _i, result, _d in finished),
        "runtime attempts do not bind one shared build",
    )
    inputs = workload.get("runtime_inputs")
    _need(isinstance(inputs, list) and bool(inputs), "result runtime inputs are missing")
    for _item, _result, attempt_dir in finished:
        for binding in cast("list[object]", inputs):
            declaration = _object(binding, "runtime-input binding is invalid")
            _require_owned_copy(simulation_path, attempt_dir, declaration.get("destination"))


def validate_immutable_failure(simulation_path: Path, test: str, environment_path: Path) -> None:
    """Require default immutable mode to refuse build mutation without a pass."""
    _projection, checkpoint, _raw = load_simulation_json(simulation_path)
    _need(
        _workload(checkpoint).get("pre_sim_build_access") == "immutable",
        "Simulation Record is not immutable",
    )
    environment = _load(environment_path)
    _need("BOOLEY_BUILD_ROOT" not in environment, "immutable hook disclosed build root")
    selected = [
        item
        for item in work_items(checkpoint)
        if _object(item.get("selection"), "work-item selection is missing").get("names") == [test]
    ]
    _need(len(selected) == 1, f"{test} is not selected by exactly one work item")
    result = _object(selected[0].get("result"), f"work item for {test} has no result")
    _need(result.get("grade") == "fail", "mutation attempt did not fail")
    _need(result.get("state") == "setup_error", "mutation failure is not setup_error")


def validate_legacy_builds(simulation_path: Path) -> None:
    """Require disclosed private per-test builds and forbid shared claims."""
    _projection, checkpoint, _raw = load_simulation_json(simulation_path)
    _need(
        _workload(checkpoint).get("pre_sim_build_access") == "legacy-per-test",
        "Simulation Record does not disclose legacy-per-test",
    )
    finished = _finished(simulation_path, checkpoint, "legacy")
    _need(
        not _build_results(simulation_path, "build-variants/*/attempts/*/build-result.json"),
        "legacy Simulation Record makes a shared Simulator Bundle claim",
    )
    bundles: set[str] = set()
    for _item, result, attempt_dir in finished:
        build = attempt_dir / "private-build" / "build-result.json"
        _need(build.is_file(), f"legacy private build is missing from attempt {attempt_dir.name}")
        bundle = _object(_load(build).get("bundle"), "legacy private build bundle is missing")
        _need(
            bundle.get("sharing") == "private_work_item",
            "legacy result makes a shared Simulator Bundle claim",
        )
        bundle_id = _bundle_id(result)
        _need(
            bundle_id == _bundle_id(bundle),
            f"legacy result of attempt {attempt_dir.name} does not use its private build",
        )
        bundles.add(bundle_id)
    _need(len(bundles) == 2, "legacy tests did not receive distinct private builds")


def validate_literal_cwd_serialization(simulation_path: Path, timeline_path: Path) -> None:
    """Require shared literal-CWD attempts to serialize without global serialization."""
    _projection, checkpoint, _raw = load_simulation_json(simulation_path)
    _need(_run_cwd_kind(_workload(checkpoint)) == "literal", "run_cwd is not literal")
    timeline = _load(timeline_path)
    shared = timeline.get("shared_intervals")
    unrelated = timeline.get("unrelated_intervals")
    _need(isinstance(shared, list) and len(shared) == 2, "expected two shared intervals")
    _need(isinstance(unrelated, list) and unrelated, "unrelated interval is missing")
    resolved = set()
    for interval in shared:
        _need(isinstance(interval, dict), "shared interval is invalid")
        start = interval.get("start_ns")
        end = interval.get("end_ns")
        _need(
            isinstance(start, int) and isinstance(end, int) and start < end,
            "shared interval bounds are invalid",
        )
        resolved.add(interval.get("run_directory"))
    _need(len(resolved) == 1, "shared attempts do not resolve to one literal directory")
    ordered = sorted(shared, key=lambda item: item["start_ns"])
    _need(ordered[0]["end_ns"] <= ordered[1]["start_ns"], "literal CWD attempts overlap")
    overlaps = False
    for other in unrelated:
        _need(isinstance(other, dict), "unrelated interval is invalid")
        start = other.get("start_ns")
        end = other.get("end_ns")
        _need(
            isinstance(start, int) and isinstance(end, int) and start < end,
            "unrelated interval bounds are invalid",
        )
        overlaps = overlaps or any(
            start < interval["end_ns"] and interval["start_ns"] < end for interval in shared
        )
    _need(overlaps, "evidence does not prove unrelated work can overlap")
