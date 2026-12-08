"""Draft PRs skip heavy CI, but Mergify's speculative draft PRs never do.

Mergify validates queue candidates through draft PRs on
``mergify/merge-queue/`` branches. If the draft gate ever loses that
exemption, queue checks skip and ``ci-required`` stops proving anything.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

from booley.core.boundary import require_dict

WORKFLOWS = Path(__file__).parents[2] / ".github" / "workflows"
_MERGIFY_PATH = WORKFLOWS.parents[1] / ".mergify.yml"

# Workflow file -> the job whose `if:` carries the draft gate.
GATED_JOBS = {"test.yml": "changes", "picorv32-demo.yml": "base-plan", "pages.yml": "build"}
DRAFT_GATE = (
    "github.event_name != 'pull_request' || !github.event.pull_request.draft"
    " || startsWith(github.head_ref, 'mergify/merge-queue/')"
)
PR_TYPES = ["opened", "synchronize", "reopened", "ready_for_review"]


def _load(name: str) -> dict[Any, Any]:
    parsed = yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))
    return require_dict(parsed, field=name)


def _triggers(workflow: dict[Any, Any], name: str) -> dict[Any, Any]:
    # PyYAML reads the bare `on:` key as boolean True.
    return require_dict(workflow[True], field=f"{name}.on")


@pytest.mark.parametrize(("name", "job"), sorted(GATED_JOBS.items()))
def test_draft_gate_exempts_mergify_queue_drafts(name: str, job: str) -> None:
    workflow = _load(name)

    assert workflow["jobs"][job]["if"] == DRAFT_GATE


def test_demo_contract_runs_on_the_gate_even_when_base_selection_fails() -> None:
    """``demo-contract`` needs ``base-plan``; a failed plan must fail the check, not skip it."""
    job = _load("picorv32-demo.yml")["jobs"]["demo-contract"]

    assert job["needs"] == "base-plan"
    assert job["if"] == f"${{{{ !cancelled() && ({DRAFT_GATE}) }}}}"


@pytest.mark.parametrize("name", sorted(GATED_JOBS))
def test_marking_a_draft_ready_starts_ci(name: str) -> None:
    pull_request = _triggers(_load(name), name)["pull_request"]

    assert pull_request["types"] == PR_TYPES


def test_every_tests_job_skips_with_the_gated_changes_job() -> None:
    jobs = _load("test.yml")["jobs"]

    # ci-metrics hangs off ci-required, whose own `if` (pinned in
    # test_pytest_configuration.py) skips it when `changes` skips.
    for job_name, job in jobs.items():
        if job_name in {"changes", "ci-metrics"}:
            continue
        needs = job["needs"]
        needs = [needs] if isinstance(needs, str) else needs
        assert "changes" in needs, job_name
    assert jobs["ci-metrics"]["needs"] == "ci-required"


def test_mergify_never_accepts_a_skipped_ci_required() -> None:
    # A draft's skipped ci-required satisfies branch protection, so queueing
    # must keep demanding an explicit success.
    mergify = yaml.safe_load(_MERGIFY_PATH.read_text(encoding="utf-8"))
    rule = require_dict(mergify["queue_rules"][0], field="queue_rules[0]")

    for key in ("queue_conditions", "merge_conditions"):
        assert "check-success = @github-actions/ci-required" in rule[key], key


def _mergify_config() -> dict[str, Any]:
    return require_dict(yaml.safe_load(_MERGIFY_PATH.read_text(encoding="utf-8")), field="mergify")


def _eval_mergify_leaf(expr: str, pr: dict[str, Any]) -> bool:
    negated = expr.startswith("-")
    body = expr[1:] if negated else expr
    if body in ("draft", "from-fork"):
        matched = bool(pr[body])
    elif " ~= " in body:
        attr, pattern = body.split(" ~= ", 1)
        assert attr == "head", f"unsupported regex attribute: {attr}"
        matched = re.search(pattern, str(pr[attr])) is not None
    elif " = " in body:
        attr, value = body.split(" = ", 1)
        if attr in ("base", "author"):
            matched = pr[attr] == value
        elif attr == "label":
            matched = value in pr["labels"]
        elif attr == "approved-reviews-by":
            matched = value in pr["approved_by"]
        elif attr == "check-success":
            matched = pr["checks"].get(value) == "success"
        elif attr == "check-failure":
            matched = pr["checks"].get(value) == "failure"
        else:
            raise AssertionError(f"unsupported Mergify attribute: {attr}")
    else:
        raise AssertionError(f"unsupported Mergify expression: {expr}")
    return (not matched) if negated else matched


def _eval_mergify(condition: Any, pr: dict[str, Any]) -> bool:
    if isinstance(condition, str):
        return _eval_mergify_leaf(condition, pr)
    if isinstance(condition, list):
        return all(_eval_mergify(item, pr) for item in condition)
    if isinstance(condition, dict) and set(condition) == {"and"}:
        return all(_eval_mergify(item, pr) for item in condition["and"])
    if isinstance(condition, dict) and set(condition) == {"or"}:
        return any(_eval_mergify(item, pr) for item in condition["or"])
    raise AssertionError(f"unsupported Mergify condition node: {condition!r}")


def _mergify_priority(config: dict[str, Any], pr: dict[str, Any]) -> str:
    for rule in config.get("priority_rules", []):
        if _eval_mergify(rule["conditions"], pr):
            return str(rule["priority"])
    return "medium"


def _release_pr(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "base": "main",
        "author": "booley-release[bot]",
        "labels": ["release"],
        "from-fork": False,
        "head": "release/1.2.10",
        "draft": False,
        "approved_by": ["boldaxolotl"],
        "checks": {
            "booley-release/approval": "success",
            "booley-release/candidate": "success",
            "@github-actions/ci-required": "success",
            "@github-actions/confidential-content": "success",
        },
    }
    return {**base, **overrides}


def _queue_rules_by_name(config: dict[str, Any]) -> dict[str, dict[str, Any]]:
    rules = config.get("pull_request_rules") or []
    matching = [r for r in rules if "queue" in (r.get("actions") or {})]
    assert len(matching) == 2, (
        f"expected release and demo-pins queue rules in pull_request_rules, got {rules}"
    )
    return {str(rule["name"]): rule for rule in matching}


def _release_queue_rule(config: dict[str, Any]) -> dict[str, Any]:
    rules = _queue_rules_by_name(config)
    assert "queue approved release pull request" in rules
    return rules["queue approved release pull request"]


def _demo_pins_queue_rule(config: dict[str, Any]) -> dict[str, Any]:
    rules = _queue_rules_by_name(config)
    assert "queue demo-pins pull request" in rules
    return rules["queue demo-pins pull request"]


def _demo_pins_pr(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "base": "main",
        "author": "booley-release[bot]",
        "labels": [],
        "from-fork": False,
        "head": "demo-pins/booley-1.2.10",
        "draft": False,
        "approved_by": [],
        "checks": {
            "@github-actions/ci-required": "success",
            "@github-actions/confidential-content": "success",
        },
    }
    return {**base, **overrides}


def test_mergify_queues_only_approved_validated_release_pr_at_ordinary_priority() -> None:
    config = _mergify_config()
    queue_rule = _release_queue_rule(config)
    dismiss_rules = [
        r for r in config["pull_request_rules"] if "dismiss_reviews" in (r.get("actions") or {})
    ]
    assert len(dismiss_rules) == 1
    assert dismiss_rules[0]["actions"]["dismiss_reviews"] == {
        "approved": True,
        "changes_requested": False,
        "when": "synchronize",
    }
    # Dismissal must still fire if the PR is temporarily retargeted away from main.
    assert _eval_mergify(dismiss_rules[0]["conditions"], _release_pr(base="other"))
    assert queue_rule["actions"]["queue"] == {"name": "default"}

    valid = _release_pr()
    default_queue = config["queue_rules"][0]
    assert _eval_mergify(queue_rule["conditions"], valid)
    assert _eval_mergify(default_queue["queue_conditions"], valid)
    assert _mergify_priority(config, valid) == "medium"
    expedited_release = _release_pr(labels=["release", "urgent", "ci"])
    assert _mergify_priority(config, expedited_release) == "medium"
    high_rules = [r for r in config["priority_rules"] if r["priority"] == "high"]
    assert all(not _eval_mergify(r["conditions"], expedited_release) for r in high_rules)
    ordinary = _release_pr(author="contributor", labels=[], head="feat/demo", approved_by=[])
    assert not _eval_mergify(queue_rule["conditions"], ordinary)
    assert _eval_mergify(default_queue["queue_conditions"], ordinary)
    assert _mergify_priority(config, {**ordinary, "labels": ["urgent"]}) == "high"


_MISSING_RELEASE_CONDITIONS: list[tuple[str, dict[str, Any]]] = [
    ("missing-maintainer-approval", {"approved_by": []}),
    ("other-reviewer-only", {"approved_by": ["someone-else"]}),
    (
        "missing-approval-status",
        {
            "checks": {
                "booley-release/candidate": "success",
                "@github-actions/ci-required": "success",
                "@github-actions/confidential-content": "success",
            }
        },
    ),
    (
        "missing-candidate-status",
        {
            "checks": {
                "booley-release/approval": "success",
                "@github-actions/ci-required": "success",
                "@github-actions/confidential-content": "success",
            }
        },
    ),
    (
        "branch-guard-failed",
        {
            "checks": {
                "booley-release/approval": "success",
                "booley-release/candidate": "success",
                "booley-release/branch-guard": "failure",
                "@github-actions/ci-required": "success",
                "@github-actions/confidential-content": "success",
            }
        },
    ),
    (
        "missing-ci-required",
        {
            "checks": {
                "booley-release/approval": "success",
                "booley-release/candidate": "success",
                "@github-actions/confidential-content": "success",
            }
        },
    ),
    (
        "missing-confidential-content",
        {
            "checks": {
                "booley-release/approval": "success",
                "booley-release/candidate": "success",
                "@github-actions/ci-required": "success",
            }
        },
    ),
    ("missing-release-label", {"labels": []}),
    ("non-release-branch", {"head": "feat/release"}),
    ("invalid-version-branch", {"head": "release/v1.2.10"}),
    ("wrong-author", {"author": "someone-else"}),
    ("from-fork", {"from-fork": True}),
    ("draft-pr", {"draft": True}),
]


@pytest.mark.parametrize(
    ("case_id", "overrides"),
    _MISSING_RELEASE_CONDITIONS,
    ids=[case for case, _ in _MISSING_RELEASE_CONDITIONS],
)
def test_mergify_refuses_release_pr_when_any_condition_is_missing(
    case_id: str, overrides: dict[str, Any]
) -> None:
    config = _mergify_config()
    queue_rule = _release_queue_rule(config)
    demo_pins_rule = _demo_pins_queue_rule(config)
    default_queue = config["queue_rules"][0]
    assert _eval_mergify(queue_rule["conditions"], _release_pr())
    assert _eval_mergify(default_queue["queue_conditions"], _release_pr())

    broken = _release_pr(**overrides)
    assert not _eval_mergify(queue_rule["conditions"], broken), case_id
    assert not _eval_mergify(demo_pins_rule["conditions"], broken), case_id
    if case_id != "draft-pr":
        assert not _eval_mergify(default_queue["queue_conditions"], broken), case_id


def test_mergify_queues_only_valid_demo_pins_pr_without_weakening_release_gate() -> None:
    config = _mergify_config()
    demo_rule = _demo_pins_queue_rule(config)
    release_rule = _release_queue_rule(config)
    default_queue = config["queue_rules"][0]
    assert demo_rule["actions"]["queue"] == {"name": "default"}

    valid = _demo_pins_pr()
    assert _eval_mergify(demo_rule["conditions"], valid)
    assert _eval_mergify(default_queue["queue_conditions"], valid)
    assert not _eval_mergify(release_rule["conditions"], valid)
    assert not _eval_mergify(demo_rule["conditions"], _release_pr())

    invalid_cases: list[tuple[str, dict[str, Any]]] = [
        ("wrong-base", {"base": "develop"}),
        ("wrong-author", {"author": "someone-else"}),
        ("release-label", {"labels": ["release"]}),
        ("from-fork", {"from-fork": True}),
        ("release-branch", {"head": "release/1.2.10"}),
        ("v-prefixed-branch", {"head": "demo-pins/booley-v1.2.10"}),
        ("other-branch", {"head": "demo-pins/other-1.2.10"}),
        ("draft-pr", {"draft": True}),
        ("missing-ci-required", {"checks": {"@github-actions/confidential-content": "success"}}),
        ("missing-confidential-content", {"checks": {"@github-actions/ci-required": "success"}}),
    ]
    for case_id, overrides in invalid_cases:
        assert not _eval_mergify(demo_rule["conditions"], _demo_pins_pr(**overrides)), case_id
