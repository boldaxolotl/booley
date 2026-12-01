"""What can reach the release App's write token, and what a release run may do."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml

_WORKFLOW = Path(__file__).resolve().parents[2] / ".github/workflows/release.yml"
_MAIN_ONLY = "github.ref == 'refs/heads/main'"
_NOT_DRY_RUN = "inputs.dry_run != true"
_BASE_REFS = ("main", "${{ needs.readiness.outputs.release_base }}")


def _workflow() -> dict[Any, Any]:
    return yaml.safe_load(_WORKFLOW.read_text(encoding="utf-8"))


def _conjuncts(job: dict[str, Any]) -> list[str]:
    """The top-level ``&&`` terms of the job's ``if``: each one alone can turn the job off."""
    condition = str(job.get("if", "")).strip()
    expression = condition.removeprefix("${{").removesuffix("}}")
    terms, depth, quoted, start = [], 0, False, 0
    for index, character in enumerate(expression):
        if character == "'":
            quoted = not quoted
        elif not quoted and character in "()":
            depth += 1 if character == "(" else -1
        elif not quoted and depth == 0:
            pair = expression[index : index + 2]
            assert pair != "||", f"a top-level || leaves no term in force: {condition}"
            if pair == "&&":
                terms.append(expression[start:index].strip())
                start = index + 2
    return [*terms, expression[start:].strip()]


def _can_mint(job: dict[str, Any]) -> bool:
    text = yaml.safe_dump(job)
    return "create-github-app-token" in text or "RELEASE_APP_" in text


def test_release_triggers_inputs_and_concurrency() -> None:
    """The literal schedule and inputs are the contract of the brief (AC1)."""
    workflow = _workflow()
    triggers = workflow[True]  # YAML 1.1 reads the key ``on`` as a boolean

    assert set(triggers) == {"schedule", "workflow_dispatch"}
    assert triggers["schedule"] == [{"cron": "0 6 * * 1"}]
    inputs = triggers["workflow_dispatch"]["inputs"]
    assert set(inputs) == {"version", "dry_run"}
    assert (inputs["version"]["type"], inputs["version"]["required"]) == ("string", False)
    assert inputs["dry_run"]["type"] == "boolean"
    group = workflow["concurrency"]["group"]
    assert group and "${{" not in group
    assert workflow["concurrency"]["cancel-in-progress"] is False
    assert all("concurrency" not in job for job in workflow["jobs"].values())


def test_permissions_are_empty_and_no_job_token_writes() -> None:
    workflow = _workflow()

    assert workflow["permissions"] == {}
    for name, job in workflow["jobs"].items():
        assert isinstance(job["permissions"], dict), name
        assert "write" not in job["permissions"].values(), name


def test_app_token_only_in_release_environment_on_default_branch_code() -> None:
    workflow = _workflow()
    minting = {name: job for name, job in workflow["jobs"].items() if _can_mint(job)}

    assert minting
    assert "secrets." not in yaml.safe_dump(workflow.get("env", {}))
    for name, job in workflow["jobs"].items():
        if job.get("environment") != "release":
            assert "secrets" not in yaml.safe_dump(job), name
    for name, job in minting.items():
        assert job.get("environment") == "release", name
        assert _MAIN_ONLY in _conjuncts(job), name
        for step in job["steps"]:
            assert "${{" not in step.get("run", ""), name
            if "uses" in step:
                assert re.fullmatch(r"[^@]+@[0-9a-f]{40}", step["uses"]), name
            if step.get("uses", "").startswith("actions/checkout@"):
                assert step["with"]["ref"] in _BASE_REFS, name
                assert step["with"]["persist-credentials"] is False, name


def test_dry_run_turns_off_every_job_that_can_write() -> None:
    for name, job in _workflow()["jobs"].items():
        if job.get("environment") == "release":
            assert _NOT_DRY_RUN in _conjuncts(job), name
        else:
            # Nothing but the run summary: a read-only job token and no secret.
            assert "environment" not in job, name
            assert set(job["permissions"].values()) <= {"read"}, name
            assert "secrets" not in yaml.safe_dump(job), name


def test_notify_runs_after_a_failed_job() -> None:
    """Without ``!cancelled()`` a failed need skips ``notify``, so no failure is reported (AC3)."""
    assert "!cancelled()" in _conjuncts(_workflow()["jobs"]["notify"])
