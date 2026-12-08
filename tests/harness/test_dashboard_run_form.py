"""The Run form's model: generated from each Flow's human parser.

The drift tests build the real parsers of every built-in Flow, so a Flow that
gains an option fails here until the option is shown or routed to extra
arguments. The placement rules run on small parsers built here.
"""

from __future__ import annotations

import argparse
from typing import Any

import pytest

from booley.flows.builtin_cli import build_cli_parser
from booley.flows.cli_help import option_groups
from booley.flows.cli_selection import CliInvocation
from booley.harness.dashboard import launch, run_form
from tests.flows.test_cli_help import FLOWS

FLOW_NAMES = sorted(flow.name for flow in FLOWS)
# Never offered: the help action, the Project selector, hidden compatibility aliases.
NEVER_OFFERED = {"-h", "--help", "-C", "--project"}
HIDDEN_ALIASES = {"--work-dir", "--timeout-ms", "--elab-only", "--build-only", "--standalone"}


def parser_for(flow: str) -> argparse.ArgumentParser:
    """The human parser ``booley flow <flow>`` builds, as the form reads it."""
    return build_cli_parser(next(cls for cls in FLOWS if cls.name == flow)(), CliInvocation())


def one_option_parser(title: str, *flags: str, **options: Any) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser()
    parser.add_argument_group(title).add_argument(*flags, **options)
    return parser


@pytest.mark.parametrize("flow", FLOW_NAMES)
def test_every_offered_option_is_placed(flow):
    parser = parser_for(flow)
    form = launch.form(flow)  # raises FormError for an unplaced group or option
    visible = {
        spelling
        for _title, actions in option_groups(parser)
        for action in actions
        if action.help != argparse.SUPPRESS
        for spelling in action.option_strings
    }
    assert form.placed() == visible - NEVER_OFFERED
    assert form.placed().isdisjoint(HIDDEN_ALIASES | NEVER_OFFERED)
    for field in form.fields:
        for value in field.choices:
            assert parser.parse_args([field.flag, value]) is not None


@pytest.mark.parametrize(
    ("title", "flags", "options"),
    [
        ("Brand new", ("--x",), {}),
        ("Lint options", ("--many",), {"nargs": "+"}),
        ("Lint options", ("--count",), {"action": "count"}),
        ("Lint options", ("--only-off",), {"action": "store_false"}),
        ("Lint options", ("path",), {}),  # a positional has no option spelling to write
    ],
    ids=["unknown-group", "many-values", "count", "off-only", "positional"],
)
def test_an_option_the_form_cannot_place_fails_naming_it(title, flags, options):
    with pytest.raises(run_form.FormError) as failure:
        run_form.describe(one_option_parser(title, *flags, **options))
    assert flags[0] in str(failure.value)
    assert title in str(failure.value)


def test_extra_group_takes_any_kind():
    form = run_form.describe(one_option_parser("Output", "--many", nargs="+"))
    assert form.placed() == {"--many"}
    assert form.extra_hint().endswith("Options: --many")
    assert form.fields == ()


@pytest.mark.parametrize("required", [False, True])
def test_target_and_test_fields_are_pickers(required):
    parser = one_option_parser("Common", "--target", required=required)
    simulation = parser.add_argument_group("Simulation options")
    simulation.add_argument("--test")
    simulation.add_argument("--seed", help="Own help.")
    fields = {field.label: field for field in run_form.describe(parser).fields}
    assert (fields["--target"].kind, fields["--target"].required) == ("target", required)
    assert fields["--test"].kind == "tests"
    assert fields["--seed"].hint.startswith("Own help.")  # a text field shows the option's help


def test_the_form_follows_the_placement_rule():
    synth = launch.form("synth")
    labels = {field.label: field for field in synth.fields}
    assert labels["--dry-run"].kind == "toggle"
    assert labels["--flatten/--no-flatten"].kind == "three-way"
    assert labels["--frontend"].choices == ("sv2v", "slang")
    assert labels["--timeout"].kind == "text"
    assert "--report-dir" not in labels  # Output is extra arguments
    assert "-q/--quiet" in synth.extra_hint()
    assert "--repair-hold/--no-repair-hold" in synth.extra_hint()
    coverage = [field for field in launch.form("sim").fields if "--cov" in field.spellings]
    assert [(field.label, field.spellings) for field in coverage] == [
        ("--coverage", ("--coverage", "--cov"))
    ]


def test_choice_spellings_are_what_the_human_types():
    sim = {field.label: field for field in launch.form("sim").fields}
    # The --help metavar spells the choices with hyphens; the parser takes those.
    assert sim["--mode"].choices == ("simulate", "elab-only", "elab-only-standalone")
    fpga = {field.label: field for field in launch.form("fpga").fields}
    # No metavar: str(choice), which is what its parser accepts (no hyphen).
    assert fpga["--ppa-profile"].choices == ("compact", "balanced", "max_frequency")


SYNTH_VALUES = {
    "target": "a,b",
    "dry_run": "on",
    "flatten": "off",
    "frontend": "slang",
    "no_cache": "on",
    "baseline": "  main ",
}
SYNTH_ARGV = ("--target", "a,b", "--dry-run", "--baseline", "main", "--no-flatten")


@pytest.mark.parametrize(
    ("flow", "values", "extra", "expected"),
    [
        (
            "synth",
            SYNTH_VALUES,
            "--report-dir 'out dir' -q",
            (*SYNTH_ARGV, "--frontend", "slang", "--no-cache", "--report-dir", "out dir", "-q"),
        ),
        ("synth", {"flatten": "on", "dry_run": ""}, "", ("--flatten",)),
        ("synth", {}, "", ()),
        (
            "sim",
            {"target": "t", "test": ("a", "b+v")},
            "",
            ("--target", "t", "--test", "a", "--test", "b+v"),
        ),
        ("sim", {"test": ""}, "", ()),
        ("lint", {"scope": "-x.sv"}, "", ("--scope=-x.sv",)),
        ("lint", {"scope": "a b.sv"}, "", ("--scope", "a b.sv")),
        ("lint", {"target": "t"}, "-- --scope a.sv", ("--target", "t", "--scope", "a.sv")),
        ("lint", {}, "-- --", ("--",)),  # only the first one is dropped
    ],
    ids=[
        "group-order-then-extra",
        "unset-toggle",
        "nothing-set",
        "one-test-option-per-test-run",
        "empty-test-run",
        "dash-value-with-equals",
        "spaced-value",
        "leading-double-dash",
        "second-double-dash-kept",
    ],
)
def test_command_argv(flow, values, extra, expected):
    assert run_form.command_argv(launch.form(flow), values, extra) == expected
