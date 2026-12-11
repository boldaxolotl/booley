"""The reviewer's hand-made Run form (#3816): its focuses, rows, command words and drift guard.

Pure model tests. The argument check is tested in ``test_dashboard_specialist_review.py`` and
``test_dashboard_web_run.py``, its parse error in ``test_dashboard_run_specialist.py``.
"""

from __future__ import annotations

import argparse
import json
import shlex
from pathlib import Path

import pytest

from booley.flows.endpoint_cli import human_endpoint_parser
from booley.harness.dashboard.specialist_form import (
    CoverageAnalystForm,
    ReviewerForm,
    SimRun,
    finished_coverage_records,
)
from booley.mcp.registry import discover_mcp_inventory
from booley.specialists.coverage_analyst import CoverageAnalystSpecialist
from booley.specialists.reviewer import RTL_FOCUSES, ReviewerSpecialist

# Every value the form can hold, the More section open.
FULLEST = {
    "category": "rtl",
    "focus": "spec",
    "spec": "docs/spec.md",
    "scope": "fifo.v,ctl.v",
    "instruction": "mind resets",
    "more": "on",
    "max_turns": "12",
    "timeout": "45m",
}

COVERAGE_FULLEST = {
    "coverage_record": ".booley/build/flow-reports/sim/3/targets/sim_fifo/coverage.json",
    "instruction": "focus the FIFO",
    "more": "on",
    "max_turns": "9",
    "timeout": "20m",
}

# The options of a built-in Specialist's parser that its form does not write, each with the reason.
# Every built-in Specialist has a form (FORMS); a new one fails the drift guard until it gets one.
HIDDEN: dict[str, dict[str, str]] = {
    "reviewer": {
        "-C": "the worktree chooses the Project",
        "--project": "the worktree chooses the Project",
        "--work-dir": "the worktree chooses the Project",
        "--timeout-ms": "hidden alias of --timeout, which the form writes",
        "--report-dir": "the Job writes to its default report directory",
        "--transcript-dir": "the Job worker sets it beside job.log",
        "--dry-run": "a Job is a real run; Review already checks the command",
        "--base": "not on the form yet: a later ticket can add it",
        "--steer": "not on the form yet: a later ticket can add it",
        "--spec-text": "not on the form yet: the spec path covers the form's use",
        "--fail-on": "not on the form yet: a later ticket can add it",
        "--recheck": "a re-check reads its evidence file; the form starts a full review",
        "--waive": "a waiver needs --recheck; the form starts a full review",
    },
    "coverage_analyst": {
        "-C": "the worktree chooses the Project",
        "--project": "the worktree chooses the Project",
        "--work-dir": "the worktree chooses the Project",
        "--timeout-ms": "hidden alias of --timeout, which the form writes",
        "--report-dir": "the Job writes to its default report directory",
        "--transcript-dir": "the Job worker sets it beside job.log",
    },
}
# Each built-in Specialist's form, its Specialist and the fullest values its form can hold.
FORMS = {
    "reviewer": (ReviewerForm(), ReviewerSpecialist, FULLEST),
    "coverage_analyst": (CoverageAnalystForm(), CoverageAnalystSpecialist, COVERAGE_FULLEST),
}


def option_strings(parser: argparse.ArgumentParser) -> set[str]:
    """Every option spelling of *parser* except help."""
    # Private to argparse, which offers no public listing of a parser's option strings.
    return set(parser._option_string_actions) - {"-h", "--help"}


def test_focus_choices_follow_the_category():
    form = ReviewerForm()
    choices = {
        category: next(f.choices for f in form.fields({"category": category}) if f.dest == "focus")
        for category in ("rtl", "tb")
    }
    assert choices == {"rtl": RTL_FOCUSES, "tb": ("quality",)}
    # A lone focus replaces one the category lacks; one it has is kept.
    assert form.changed({"category": "tb", "focus": "bugs"})["focus"] == "quality"
    assert form.changed({"category": "rtl", "focus": "quality"})["focus"] == ""
    assert form.changed({"category": "rtl", "focus": "bugs"})["focus"] == "bugs"


def test_spec_path_row_shows_only_for_the_spec_focus():
    form = ReviewerForm()
    values = {"category": "rtl", "focus": "bugs", "spec": "docs/spec.md", "scope": "a.v"}
    rows = ["category", "focus", "scope", "instruction", "more"]
    assert [field.dest for field in form.fields(values)] == rows
    assert "spec" in [field.dest for field in form.fields({**values, "focus": "spec"})]
    # A stale prefill never reaches another focus's command.
    assert form.argv(values) == ("--category", "rtl", "--focus", "bugs", "--scope", "a.v")


def test_reviewer_form_writes_every_value_as_one_command_word():
    form = ReviewerForm()
    assert form.refusal(FULLEST) == ""
    assert form.argv(FULLEST) == tuple(
        shlex.split(
            "--category rtl --focus spec --spec docs/spec.md --scope fifo.v,ctl.v"
            " --instruction 'mind resets' --max-turns 12 --timeout 45m"
        )
    )
    # A value starting with a dash is one value, never an option.
    assert "--instruction=--dry-run" in form.argv({**FULLEST, "instruction": "--dry-run"})


def test_every_builtin_specialist_option_is_on_its_form_or_hidden():
    names = sorted(info.name for info in discover_mcp_inventory() if info.kind == "specialist")
    assert names == sorted(FORMS), "give the new built-in Specialist a form and a FORMS entry"
    for name, (form, specialist, fullest) in FORMS.items():
        options = option_strings(human_endpoint_parser(specialist()))
        hidden = set(HIDDEN[name])
        placed = {word.split("=")[0] for word in form.argv(fullest) if word.startswith("--")}
        assert options - placed - hidden == set(), f"{name}: place or hide each new option"
        assert hidden <= options, f"{name}: drop the hidden options its parser lacks"
        # The form writes only options the parser has and none it hides (--dry-run, ...).
        assert placed <= options - hidden, name


# --- the coverage_analyst form (#2305) ---------------------------------------------------------


def test_coverage_form_writes_the_record_and_the_optional_words():
    form = CoverageAnalystForm()
    assert [field.dest for field in form.fields({"more": "on"})][-2:] == ["max_turns", "timeout"]
    assert form.refusal({"coverage_record": "  "}) == "Choose a Coverage Record"
    assert form.refusal(COVERAGE_FULLEST) == ""
    assert form.argv({"coverage_record": "a/coverage.json"}) == ("--record", "a/coverage.json")
    assert form.argv(COVERAGE_FULLEST) == tuple(
        shlex.split(
            f"--record {COVERAGE_FULLEST['coverage_record']} --instruction 'focus the FIFO'"
            " --max-turns 9 --timeout 20m"
        )
    )
    assert "--instruction=--x" in form.argv({**COVERAGE_FULLEST, "instruction": "--x"})


def write_coverage_record(invocation: Path, target: str, *, complete: bool | str = True) -> Path:
    """One Target's Coverage Record under *invocation*; ``complete="bad"`` writes a malformed projection."""
    directory = invocation / "targets" / target
    directory.mkdir(parents=True)
    path = directory / "coverage.json"
    path.write_text("{}\n", encoding="utf-8")
    projection = directory / "simulation.json"
    if complete == "bad":
        projection.write_text("[not json", encoding="utf-8")
    else:
        projection.write_text(
            json.dumps({"complete": complete, "target": target}), encoding="utf-8"
        )
    return path


def test_finished_coverage_records_are_listed_newest_first_with_target_and_date(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("BOOLEY_LOCAL_TIMEZONE", "+00:00")
    worktree = tmp_path / "wt"
    reports = worktree / ".booley" / "build" / "flow-reports" / "sim"
    write_coverage_record(reports / "2", "sim_fifo")
    write_coverage_record(reports / "10", "sim_fifo")
    write_coverage_record(reports / "10", "sim_wide")
    write_coverage_record(reports / "11", "sim_fifo", complete=False)
    write_coverage_record(reports / "11", "sim_wide", complete="bad")
    (
        reports / "11" / "targets" / "sim_bare"
    ).mkdir()  # a Target directory without a Coverage Record
    (reports / "13").mkdir()  # an invocation without a targets directory
    outside = tmp_path / "runtime" / "sim" / "12"
    outside_path = write_coverage_record(outside, "sim_fifo")
    runs = [
        SimRun(reports / "10", "2024-03-01T10:00:00Z"),
        SimRun(reports / "2", "2024-03-02T09:00:00Z"),
        SimRun(reports / "11", "2024-03-03T09:00:00Z"),
        SimRun(reports / "13", "2024-03-04T09:00:00Z"),
        SimRun(outside, "not a time"),
    ]
    found = finished_coverage_records(worktree, runs)
    base = ".booley/build/flow-reports/sim"
    assert [choice.path for choice in found] == [
        f"{base}/2/targets/sim_fifo/coverage.json",
        f"{base}/10/targets/sim_fifo/coverage.json",
        f"{base}/10/targets/sim_wide/coverage.json",
        outside_path.as_posix(),
    ]
    assert [choice.label for choice in found] == [
        "sim_fifo  2024-03-02 09:00  sim #2",
        "sim_fifo  2024-03-01 10:00  sim #10",
        "sim_wide  2024-03-01 10:00  sim #10",
        "sim_fifo  unknown  sim #12",
    ]
    assert finished_coverage_records(worktree, []) == ()


def test_an_unreadable_coverage_record_does_not_hide_the_readable_ones(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    reports = tmp_path / "wt" / ".booley" / "build" / "flow-reports" / "sim"
    write_coverage_record(reports / "1", "sim_a")
    write_coverage_record(reports / "1", "sim_b")
    real_is_file = Path.is_file

    def is_file(self: Path) -> bool:
        if self.parent.name == "sim_a":  # e.g. a link into a folder the user cannot enter
            raise PermissionError(13, "denied", str(self))
        return real_is_file(self)

    monkeypatch.setattr(Path, "is_file", is_file)
    found = finished_coverage_records(
        tmp_path / "wt", [SimRun(reports / "1", "2024-03-01T10:00:00Z")]
    )
    assert [choice.path for choice in found] == [
        ".booley/build/flow-reports/sim/1/targets/sim_b/coverage.json"
    ]
