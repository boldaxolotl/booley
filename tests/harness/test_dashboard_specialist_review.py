"""The Run form's reviewer review lines: model, token use, timeout and sign-in (#3817).

The real argument check child resolves the worktree's settings and runs the Agent CLI's
real health check in an empty home.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from booley.harness.dashboard import launch
from booley.harness.dashboard.review import SpecialistFacts, specialist_lines
from tests.harness import test_dashboard_run as run_tests
from tests.harness.test_dashboard_run import write_config
from tests.harness.test_dashboard_run_specialist import empty_home as empty_home_fixture
from tests.signin_text import SIGN_IN as SIGN_IN_TEXT

# Fixtures of the Run tests, shared by assignment so a test finds them by name.
checkout = run_tests.checkout
empty_home = empty_home_fixture

SIGN_IN = "run claude and use /login"
BASE_ARGUMENTS = ("--category", "rtl", "--focus", "bugs", "--scope", "fifo.v")


def check_facts(checkout: Path, *extra: str) -> SpecialistFacts:
    """The real check child's Specialist facts for the reviewer in *checkout*."""
    result = launch.check(checkout, "specialist", "reviewer", (*BASE_ARGUMENTS, *extra))
    assert result.error == ""
    specialist = getattr(result.facts, "specialist", None)
    assert specialist is not None, "the check reports no Specialist facts"
    return specialist


def test_review_shows_the_first_usable_fallback_entry(checkout, empty_home, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    write_config(
        checkout,
        '[agent]\nclis = ["claude", "codex"]\nauth = "api_key"\n\n'
        '[models]\nreviewer = ["gpt-6-luna", "claude-sonnet-5-5"]\n',
    )
    facts = check_facts(checkout)  # Codex has no login here, so its entry is skipped
    assert specialist_lines(facts)[0] == "Model: claude-sonnet-5-5 on the claude Agent CLI"
    assert facts.refusal == ""
    # With no usable entry the launch would refuse, and so does the check.
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    refusal = check_facts(checkout).refusal
    assert refusal.startswith(
        "cannot check the agent settings: ValueError: no usable [models] reviewer"
    )
    assert "gpt-6-luna: " in refusal


@pytest.mark.parametrize(
    ("clis", "policy", "warnings", "refusal"),
    [
        # Visitor mode shows as auto (the spelling a hand-written spec uses) and only warns.
        pytest.param(
            "claude=auto",
            "auto",
            [
                "Warning: no claude credential found in this Sandbox; a proxy token or cloud"
                f" provider may still work. To sign in: {SIGN_IN}"
            ],
            "",
            id="visitor-warns",
        ),
        # A missing auth bills the subscription, which has no login here.
        pytest.param("", "subscription", [], "not signed in inside the Sandbox", id="host"),
    ],
)
def test_a_missing_credential_warns_a_visitor_and_refuses_a_host(
    checkout, empty_home, monkeypatch, clis, policy, warnings, refusal
):
    if clis:
        monkeypatch.setenv("BOOLEY_AGENT_CLIS", clis)
    write_config(checkout, "")

    facts = check_facts(checkout)

    assert facts.policy == policy
    assert [line for line in specialist_lines(facts) if line.startswith("Warning")] == warnings
    assert refusal in facts.refusal and bool(facts.refusal) == bool(refusal)
    if refusal:
        assert SIGN_IN_TEXT["claude"] in facts.refusal


def test_timeout_line_shows_a_raised_minimum(checkout, empty_home):
    write_config(checkout, "")
    assert (
        "Timeout: 10m 00s per model call (raised to the Specialist's minimum;"
        " the form asked for 5m 00s)"
    ) in specialist_lines(check_facts(checkout, "--timeout", "5m"))


def test_an_error_the_check_cannot_evaluate_refuses_with_its_message(
    checkout, empty_home, monkeypatch
):
    write_config(checkout, '[models]\nbogus = "x"\n')
    unknown_key = check_facts(checkout)
    assert unknown_key.refusal.startswith(
        "cannot check the agent settings: BackendConfigError:"
        " booley.toml [models] has an unknown key 'bogus'"
    )
    # Settings that could not be read name no model; the timeout line still shows.
    assert specialist_lines(unknown_key) == ["Timeout: 30m 00s per model call"]
    write_config(checkout, "")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "a b")
    assert "credential contains whitespace" in check_facts(checkout).refusal


def test_malformed_specialist_facts_are_no_facts():
    good = {
        "model": "m",
        "cli": "claude",
        "policy": "subscription",
        "timeout_ms": 5,
        "asked_ms": 5,
        "refusal": "",
        "warning": "",
    }
    base = {"job_class": "memory", "dry_run": False}

    def parsed(specialist: object) -> object:
        # Private: check() reads these facts from its child, which always prints well-formed
        # ones; no public entry point feeds it a malformed line without faking that child.
        return launch._parse_facts(json.dumps({**base, "specialist": specialist}))

    assert parsed(good) is not None
    for bad in (
        "text",
        {**good, "model": 1},
        {**good, "asked_ms": "5"},
        {**good, "asked_ms": True},
    ):
        assert parsed(bad) is None
