"""Validate retained Taxi shared Simulator Bundle Simulation Record evidence.

The input is the Target's ``simulation.json``, read in place or from a copy,
with the build attempts under ``record/build-variants/`` beside it.
"""

from __future__ import annotations

import hashlib
import json
import re
import sys
from pathlib import Path
from typing import cast

# Direct script execution must find repository-owned QA helpers without installation.
sys.path.insert(0, str(Path(__file__).resolve().parents[5]))
from qa.shared.campaign_artifacts import load_simulation_json, work_items

_BUILD_VARIANT = re.compile(r"variant:([0-9a-f]{64})")


def _need(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def _object(value: object, message: str) -> dict[str, object]:
    _need(isinstance(value, dict), message)
    return cast("dict[str, object]", value)


def _selected_test(item: dict[str, object]) -> object:
    selection = _object(item.get("selection"), "work item selection is missing")
    names = selection.get("names")
    _need(
        isinstance(names, list) and len(cast("list[object]", names)) == 1,
        "work item is not one test",
    )
    return cast("list[object]", names)[0]


def _shared_variant(items: list[dict[str, object]]) -> str:
    """Return the hex of the one build variant every work item names."""
    variants = [item.get("build_variant_id") for item in items]
    variant = variants[0] if variants and variants.count(variants[0]) == len(variants) else None
    match = _BUILD_VARIANT.fullmatch(variant) if isinstance(variant, str) else None
    _need(match is not None, "work items do not share one build variant")
    return cast("re.Match[str]", match).group(1)


def _shared_build(
    simulation_path: Path, checkpoint: dict[str, object], variant_hex: str
) -> tuple[dict[str, object], bytes]:
    """Read the one ready shared build result of the checkpoint's build variant."""
    attempts = simulation_path.parent / "record" / "build-variants" / variant_hex / "attempts"
    paths = sorted(attempts.glob("*/build-result.json"))
    _need(len(paths) == 1, "shared build was not published once")
    raw = paths[0].read_bytes()
    build = _object(json.loads(raw), "build result is not a JSON object")
    _need(
        build.get("$schema") == "booley.bundle-build-result/v2", "unexpected build-result schema"
    )
    _need(build.get("state") == "ready", "shared build is not ready")
    _need(
        build.get("build_variant_id") == f"variant:{variant_hex}"
        and build.get("simulation_record_id") == checkpoint.get("simulation_record_id")
        and build.get("manifest_sha256") == checkpoint.get("manifest_sha256"),
        "shared build belongs to another Simulation Record",
    )
    bundle = _object(build.get("bundle"), "shared build has no Simulator Bundle")
    _need(bundle.get("sharing") == "shared_variant", "build is not shared_variant")
    bundle_id = bundle.get("bundle_id")
    _need(
        isinstance(bundle_id, str) and bool(bundle_id),
        "shared build has no Simulator Bundle identity",
    )
    return bundle, raw


def _result_identity(item: dict[str, object], bundle_id: object) -> tuple[object, object]:
    result = _object(item.get("result"), "work item has no Simulation Result")
    _need(result.get("bundle_id") == bundle_id, "result uses a private build")
    observations = result.get("observations")
    _need(
        isinstance(observations, list) and len(cast("list[object]", observations)) == 1,
        "ordinary result must contain one observation",
    )
    observation = _object(cast("list[object]", observations)[0], "result observation is invalid")
    return observation.get("test"), result.get("attempt_id")


def validate(simulation_path: Path, expected_tests: list[str]) -> dict[str, object]:
    """Prove one ready shared build is bound by every expected test result."""
    _need(len(expected_tests) == len(set(expected_tests)), "expected tests contain duplicates")
    _projection, checkpoint, _raw = load_simulation_json(simulation_path)
    items = work_items(checkpoint)
    _need(
        [_selected_test(item) for item in items] == expected_tests, "checkpoint test order differs"
    )
    bundle, build_raw = _shared_build(simulation_path, checkpoint, _shared_variant(items))
    identities = [_result_identity(item, bundle.get("bundle_id")) for item in items]
    result_tests = [test for test, _attempt in identities]
    attempt_ids = {attempt for _test, attempt in identities}
    _need(result_tests == expected_tests, "result test order differs")
    _need(len(attempt_ids) == len(expected_tests), "simulation attempts are not independent")
    return {
        "build_result_sha256": "sha256:" + hashlib.sha256(build_raw).hexdigest(),
        "bundle_id": bundle.get("bundle_id"),
        "compile_count": 1,
        "tests": result_tests,
    }
