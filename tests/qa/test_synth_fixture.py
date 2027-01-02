"""Check the synthesis QA fixture's hand-written expected results against its files.

These tests only read files: they keep `qa/shared/synth/expected.json` and the
fixture Project from drifting apart, and never run the Synthesis Flow.
"""

import json
import re
import tomllib
from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast

import yaml

SYNTH_ROOT = Path(__file__).resolve().parents[2] / "qa" / "shared" / "synth"
PROJECT = SYNTH_ROOT / "project"
MEASUREMENT = re.compile(r"\d\.\d|\b(?:ns|ps|um2|µm²|kGE|MHz)\b")
# The only numbers an expectation may hold: counts and shares, never an area or a slack.
COUNTS = {"registers", "gates", "instances", "percent", "endpoints"}


def _expected() -> dict[str, dict[str, Any]]:
    oracle = json.loads((SYNTH_ROOT / "expected.json").read_text(encoding="utf-8"))
    targets: dict[str, dict[str, Any]] = oracle["targets"]
    return targets


def _rtl(core: dict[str, Any], target: str) -> str:
    """Return the HDL text of the Target's filesets without comments."""
    entries = [
        entry
        for fileset in core["targets"][target]["filesets"]
        for entry in core["filesets"][fileset]["files"]
    ]
    paths = [next(iter(entry)) if isinstance(entry, dict) else entry for entry in entries]
    text = "\n".join(
        (PROJECT / path).read_text(encoding="utf-8")
        for path in paths
        if Path(path).suffix in {".sv", ".v"}
    )
    return re.sub(r"//.*", "", text)


def _number_keys(value: Any, key: str) -> Iterator[str]:
    """Yield the key that holds each number in an expected value."""
    if isinstance(value, dict):
        for name, item in cast(dict[str, Any], value).items():
            yield from _number_keys(item, name)
    elif isinstance(value, list):
        for item in cast(list[Any], value):
            yield from _number_keys(item, key)
    elif type(value) in {int, float}:
        yield key


def test_expected_results_and_project_agree_on_names() -> None:
    core = yaml.safe_load((PROJECT / "synth.core").read_text(encoding="utf-8"))
    expected = _expected()
    assert set(expected) == set(core["targets"])
    declared: set[str] = set()
    for target, entry in expected.items():
        rtl = _rtl(core, target)
        in_target = set(re.findall(r"^module (\w+)", rtl, re.MULTILINE))
        declared |= in_target
        assert entry["modules"][0] == core["targets"][target]["toplevel"], target
        assert set(entry["modules"]) <= in_target, target
        facts = {name: fact["expect"] for name, fact in entry["facts"].items()}
        for path in ("worst_reg2reg", "worst_overall"):
            for name in [name for ends in facts.get(path, {}).values() for name in ends]:
                assert re.search(rf"\b{name}\b", rtl), (target, name)
        named = [row["module"] for row in facts.get("area_by_module", [])]
        named += [module for module, _ in facts.get("waived", []) + facts.get("critical", [])]
        assert set(named) <= set(entry["modules"]), target
    assert {module for entry in expected.values() for module in entry["modules"]} == declared
    # A run reports every waiver as used or unused.
    waivers = tomllib.loads(
        (PROJECT / "project-data" / "synth-waivers.toml").read_text(encoding="utf-8")
    )["synth_waivers"]
    for target in ("synth_waived", "synth_multi"):
        facts = expected[target]["facts"]
        reported = [
            row
            for name in ("waived", "unused_waivers")
            if name in facts
            for row in facts[name]["expect"]
        ]
        assert reported == [[waiver["module"], waiver["kind"]] for waiver in waivers], target


def test_expectations_state_a_rule_and_no_measurement() -> None:
    for target, entry in _expected().items():
        for expectation in (entry, *entry["facts"].values()):
            assert expectation["rule"].strip(), target
        for name, fact in entry["facts"].items():
            assert set(_number_keys(fact["expect"], name)) <= COUNTS, (target, name)
            assert not MEASUREMENT.search(json.dumps(fact["expect"], ensure_ascii=False)), (
                f"{target}: {name} is an absolute measurement"
            )
