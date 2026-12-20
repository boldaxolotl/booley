"""Check the mutation QA fixture's hand-written oracle against the fixture text.

The oracle (`qa/shared/mutation/expected.json`) lists every Mutant site by hand.
These tests only read files: they keep the oracle and the fixture from drifting
apart, and never run the Mutation Flow or any simulator.
"""

import json
import math
import re
from pathlib import Path
from typing import Any

import pytest
import yaml

MUTATION_ROOT = Path(__file__).resolve().parents[2] / "qa" / "shared" / "mutation"
PROJECT = MUTATION_ROOT / "project"
OPERATORS = ("relational", "arithmetic-logical", "condition", "constant", "bit-select", "deletion")
# Replacements the user doc names for each operator whose set is closed.
RELATIONAL_SWAPS = {"<=", "!="}
# Operator swaps, plus `>>` for the `>>>` signedness exchange.
ARITHMETIC_SWAPS = {"-", "|", ">>", "&&", "<<<"}
# Unary removal and reduction swaps, by the operator that leads the site.
UNARY_REPLACEMENTS = {
    "~": "({})",
    "-": "({})",
    "!": "(({}) != 0)",
    "^": "(|({}))",
    "~&": "(&({}))",
}
# The identity a dropped logical operand takes -> the operator it belongs to.
LOGICAL_IDENTITIES = {"1'b0": "||", "1'b1": "&&"}
DELETION_PLACEHOLDERS = {"/* deleted */", "begin end"}
FILE_TAGS = {"tb", "vendored", "generated"}


def _oracle() -> dict[str, Any]:
    path = MUTATION_ROOT / "expected.json"
    assert path.is_file(), "qa/shared/mutation/expected.json is missing"
    oracle: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return oracle


def _candidates(oracle: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """Return (operator, candidate) pairs in oracle order."""
    return [
        (operator, candidate)
        for operator, body in oracle["operators"].items()
        for candidate in body["candidates"]
    ]


def _key(candidate: dict[str, Any]) -> str:
    """Name a Mutant as `file:line:site->replacement`, the oracle's identity."""
    return (
        f"{candidate['file']}:{candidate['line']}:{candidate['site']}->{candidate['replacement']}"
    )


def _line(file: str, number: int) -> str:
    return (PROJECT / file).read_text(encoding="utf-8").splitlines()[number - 1]


def _section(name: str) -> dict[str, Any]:
    """Return the main oracle or its `kinds` section, which has the same shape."""
    oracle = _oracle()
    return oracle if name == "main" else oracle["kinds"]


def _is_arithmetic_form(site: str, replacement: str, line: str) -> bool:
    """True if ``site -> replacement`` on ``line`` is a kind the doc lists under `arithmetic-logical`."""
    if replacement in ARITHMETIC_SWAPS:
        return True  # an operator swap or the `>>>` exchange
    if replacement in LOGICAL_IDENTITIES:
        # A dropped operand of the logical operator on its line takes that operator's identity.
        return f" {LOGICAL_IDENTITIES[replacement]} " in line
    if replacement in {f"(({site}) | ~({site}))", f"(({site}) & ~({site}))"}:
        return True  # a dropped `&` or `|` operand
    if (site, replacement) == ("$signed", "$unsigned"):
        return True
    operator = "~&" if site.startswith("~&") else site[:1]
    form = UNARY_REPLACEMENTS.get(operator)
    return form is not None and replacement == form.format(site[len(operator) :])


@pytest.mark.parametrize("section", ["main", "kinds"])
def test_oracle_candidates_anchor_to_fixture_text(section: str) -> None:
    oracle = _section(section)
    assert list(oracle["operators"]) == list(OPERATORS)
    for operator, body in oracle["operators"].items():
        assert body["count"] == len(body["candidates"]), operator
    pairs = _candidates(oracle)
    keys = [_key(candidate) for _, candidate in pairs]
    assert len(keys) == len(set(keys)), "a candidate is listed twice"
    for operator, candidate in pairs:
        key = _key(candidate)
        assert candidate["file"] in oracle["default_scope"], key
        site, replacement = candidate["site"], candidate["replacement"]
        # The report shows the minimal site: its text occurs once on its line
        # (for an identifier site such as an operand drop, once as a whole word).
        line = _line(candidate["file"], candidate["line"])
        if site.isidentifier():
            assert len(re.findall(rf"\b{re.escape(site)}\b", line)) == 1, key
        else:
            assert line.count(site) == 1, key
        assert candidate["rule"], key
        if operator == "relational":
            assert replacement in RELATIONAL_SWAPS, key
        elif operator == "arithmetic-logical":
            assert _is_arithmetic_form(site, replacement, line), key
        elif operator == "condition":
            assert replacement in {f"!({site})", "1'b1", "1'b0"}, key
        elif operator == "constant":
            # A literal's digits, or an enum member's name.
            assert (site.isdigit() and replacement.isdigit()) or (
                site.isidentifier() and replacement.isidentifier()
            ), key
        elif operator == "bit-select":
            assert not set("[]") & set(site + replacement), key
        else:
            assert site.endswith(";") and replacement in DELETION_PLACEHOLDERS, key


def test_auto_scope_lines_match_the_main_scope() -> None:
    # `--count auto` sizes from the scope's line count: keep it equal to the files.
    oracle = _oracle()
    lines = 0
    for name in oracle["default_scope"]:
        data = (PROJECT / name).read_bytes()
        lines += data.count(b"\n") + int(bool(data) and not data.endswith(b"\n"))
    assert oracle["auto"]["scope_lines"] == lines


def test_oracle_outcomes_name_listed_candidates() -> None:
    oracle = _oracle()
    pairs = _candidates(oracle)
    keys = {_key(candidate) for _, candidate in pairs}
    outcomes = oracle["outcomes"]
    survivors, equivalent = set(outcomes["survivors"]), set(outcomes["equivalent"])
    hanging, does_not_build = set(outcomes["hanging"]), set(outcomes["does_not_build"])
    for group in (survivors, equivalent, hanging, does_not_build):
        assert group <= keys, sorted(group - keys)
    assert equivalent <= survivors
    assert not survivors & hanging
    assert not survivors & does_not_build
    assert not hanging & does_not_build
    # Per-file tallies and the exhaustive totals follow from the lists above.
    for name, tally in oracle["per_file"].items():
        in_file = {_key(c) for _, c in pairs if c["file"] == name}
        assert tally == {
            "candidates": len(in_file),
            "survivors": len(survivors & in_file),
            "does_not_build": len(does_not_build & in_file),
            "hanging": len(hanging & in_file),
        }, name
    total = len(keys)
    exhaustive = oracle["totals"]["exhaustive"]
    assert oracle["totals"]["candidates"] == total == exhaustive["command_count"]
    assert exhaustive["not_detected"] == len(survivors)
    assert exhaustive["does_not_build"] == len(does_not_build)
    assert exhaustive["detected_by_timeout"] == len(hanging)


@pytest.mark.parametrize("section", ["main", "kinds"])
def test_decoys_are_never_candidates(section: str) -> None:
    oracle = _section(section)
    pairs = _candidates(oracle)
    for decoy in oracle["decoys"]:
        where = f"{decoy['file']}:{decoy['line']}"
        assert decoy["text"] in _line(decoy["file"], decoy["line"]), where
        assert decoy["reason"], where
        same_line = [
            candidate
            for _, candidate in pairs
            if (candidate["file"], candidate["line"]) == (decoy["file"], decoy["line"])
        ]
        if decoy["never"] == "*":
            assert not same_line, f"{where} is a decoy but has candidates"
        else:
            forbidden = [
                c
                for c in same_line
                if (c["site"], c["replacement"]) == (decoy["text"], decoy["never"])
            ]
            assert not forbidden, f"{where} lists the forbidden change {decoy['never']!r}"


def _filesets() -> dict[str, dict[str, Any]]:
    core = yaml.safe_load((PROJECT / "mutation.core").read_text(encoding="utf-8"))
    filesets: dict[str, dict[str, Any]] = core["filesets"]
    return filesets


def _fileset_files(fileset: dict[str, Any]) -> list[str]:
    """Return a fileset's file paths; an entry is a path or a one-key mapping."""
    return [next(iter(entry)) if isinstance(entry, dict) else entry for entry in fileset["files"]]


@pytest.mark.parametrize(("section", "design_fileset"), [("main", "rtl"), ("kinds", "kinds")])
def test_unmutated_files_carry_their_tags(section: str, design_fileset: str) -> None:
    oracle = _section(section)
    filesets = _filesets()
    tags_by_file = {
        path: set(fileset.get("tags", []))
        for fileset in filesets.values()
        for path in _fileset_files(fileset)
    }
    candidate_files = {candidate["file"] for _, candidate in _candidates(oracle)}
    for entry in oracle["unmutated"]:
        path = entry["path"]
        assert (PROJECT / path).is_file(), path
        assert entry["tag"] in FILE_TAGS and entry["tag"] in tags_by_file[path], path
        assert path not in oracle["default_scope"], path
        assert path not in candidate_files, path
    # The default scope is every untagged HDL file of the Target, in Target order.
    untagged = [
        path
        for path in _fileset_files(filesets[design_fileset])
        if not FILE_TAGS & tags_by_file[path]
    ]
    assert oracle["default_scope"] == untagged


@pytest.mark.parametrize("target", ["sim_icarus", "sim_cocotb"])
def test_both_targets_share_the_rtl_filesets(target: str) -> None:
    core = yaml.safe_load((PROJECT / "mutation.core").read_text(encoding="utf-8"))
    assert core["targets"][target]["filesets"][:3] == ["rtl", "vendored", "generated"]
    registry = (PROJECT / "project-data" / "tests.toml").read_text(encoding="utf-8")
    assert re.search(rf"\[{target}\]\ntests = \[\"full\", \"smoke\"\]", registry)


def test_kinds_outcomes_follow_the_candidates() -> None:
    """Icarus scores every kinds Mutant; Verilator drops the equivalent one and one per pair."""
    kinds = _oracle()["kinds"]
    keys = {_key(candidate) for _, candidate in _candidates(kinds)}
    outcomes, totals = kinds["outcomes"], kinds["totals"]
    equivalent = set(outcomes["equivalent"])
    icarus, verilator = outcomes["icarus"], outcomes["verilator"]
    pairs = verilator["duplicate_pairs"]
    paired = {key for pair in pairs for key in pair}
    assert equivalent <= keys and paired <= keys
    assert len(paired) == 2 * len(pairs) and not paired & equivalent
    # Icarus compares nothing, so the equivalent Mutant runs and survives.
    assert set(icarus["survivors"]) == equivalent
    assert not icarus["equivalent_dropped"] and not icarus["duplicate_pairs"]
    # Verilator drops it, and the later pick of each duplicate pair; none is left to replace them.
    assert set(verilator["equivalent_dropped"]) == equivalent and not verilator["survivors"]
    total = len(keys)
    assert totals["candidates"] == total
    on_icarus, on_verilator = totals["icarus_exhaustive"], totals["verilator_exhaustive"]
    assert on_icarus["command_count"] == on_icarus["scored"] == total
    assert on_icarus["not_detected"] == len(icarus["survivors"])
    assert on_verilator["command_count"] == total
    assert on_verilator["scored"] == total - len(equivalent) - len(pairs)
    assert on_verilator["not_detected"] == len(verilator["survivors"])
    assert on_verilator["shortfall"] == (
        f"only {on_verilator['scored']} Mutants could be scored ({total} requested)"
    )
    for tally in (on_icarus, on_verilator):
        assert tally["detected"] == tally["scored"] - tally["not_detected"]
        assert tally["equivalent_note"] is bool(tally["not_detected"])
        # An unset `--min-detected` is 80 % of the Mutants scored, rounded up.
        assert tally["threshold"] == math.ceil(0.8 * tally["scored"])
        assert (tally["verdict"], tally["exit"]) == (
            ("PASS", 0) if tally["detected"] >= tally["threshold"] else ("FAIL", 1)
        )


@pytest.mark.parametrize("target", ["kinds_icarus", "kinds_verilator"])
def test_kinds_targets_build_the_kinds_design(target: str) -> None:
    core = yaml.safe_load((PROJECT / "mutation.core").read_text(encoding="utf-8"))
    assert core["targets"][target]["filesets"] == ["kinds", "kinds_tb"]
    assert target in _oracle()["kinds"]["targets"].values()
    registry = (PROJECT / "project-data" / "tests.toml").read_text(encoding="utf-8")
    assert re.search(rf"\[{target}\]\ntests = \[\"full\"\]", registry)
