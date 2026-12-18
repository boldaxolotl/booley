"""What can reach the release App's write token, and what a release run may do."""

from __future__ import annotations

import importlib
import os
import re
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml
from tests.path_tool_fake import PathToolFake
from tests.subprocess_budget import run_bounded_child

_REPO = Path(__file__).resolve().parents[2]
_WORKFLOW = _REPO / ".github/workflows/release.yml"
_RELEASE_WORKFLOWS = (
    "release.yml",
    "release-guard.yml",
    "release-review-relay.yml",
    "release-post-merge.yml",
)
_MAIN_ONLY = "github.ref == 'refs/heads/main'"
_NOT_DRY_RUN = "inputs.dry_run != true"
_BASE_REFS = ("main", "${{ needs.readiness.outputs.release_base }}")
sys.path.insert(0, str(_REPO / ".github/scripts"))


def _workflow(name: str = "release.yml") -> dict[Any, Any]:
    path = _REPO / ".github/workflows" / name
    assert path.is_file(), f"missing workflow {name}"
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _top_level_conjuncts(condition: str) -> list[str] | None:
    """Top-level ``&&`` terms, or None when a top-level ``||`` makes no single term mandatory."""
    expression = condition.strip().removeprefix("${{").removesuffix("}}").strip()
    if not expression:
        return []
    terms, depth, quoted, start = [], 0, False, 0
    for index, character in enumerate(expression):
        if character == "'":
            quoted = not quoted
        elif not quoted and character in "()":
            depth += 1 if character == "(" else -1
        elif not quoted and depth == 0:
            pair = expression[index : index + 2]
            if pair == "||":
                return None
            if pair == "&&":
                terms.append(expression[start:index].strip())
                start = index + 2
    return [*terms, expression[start:].strip()]


def _conjuncts(job: dict[str, Any]) -> list[str]:
    """The top-level ``&&`` terms of the job's ``if``: each one alone can turn the job off."""
    condition = str(job.get("if", "")).strip()
    terms = _top_level_conjuncts(condition)
    assert terms is not None, f"a top-level || leaves no term in force: {condition}"
    return terms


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
    for wf_name in _RELEASE_WORKFLOWS:
        workflow = _workflow(wf_name)
        assert workflow["permissions"] == {}, wf_name
        for name, job in workflow["jobs"].items():
            assert isinstance(job["permissions"], dict), f"{wf_name}:{name}"
            assert "write" not in job["permissions"].values(), f"{wf_name}:{name}"


def _app_token_permissions(job: dict[str, Any]) -> dict[str, str]:
    steps = [
        s for s in job["steps"] if s.get("uses", "").startswith("actions/create-github-app-token@")
    ]
    assert len(steps) == 1
    return {k: v for k, v in steps[0]["with"].items() if k.startswith("permission-")}


def _assert_minting_job_safe(wf_name: str, name: str, job: dict[str, Any]) -> None:
    label = f"{wf_name}:{name}"
    assert job.get("environment") == "release", label
    assert _MAIN_ONLY in _conjuncts(job), label
    for step in job["steps"]:
        assert "${{" not in step.get("run", ""), label
        if "uses" in step:
            assert re.fullmatch(r"[^@]+@[0-9a-f]{40}", step["uses"]), label
        if step.get("uses", "").startswith("actions/checkout@"):
            assert step["with"]["ref"] in _BASE_REFS, label
            assert step["with"]["persist-credentials"] is False, label


def test_app_token_only_in_release_environment_on_default_branch_code() -> None:
    minting_by_wf: dict[str, dict[str, dict[str, Any]]] = {}
    for wf_name in _RELEASE_WORKFLOWS:
        workflow = _workflow(wf_name)
        assert "secrets." not in yaml.safe_dump(workflow.get("env", {})), wf_name
        minting = {name: job for name, job in workflow["jobs"].items() if _can_mint(job)}
        minting_by_wf[wf_name] = minting
        for name, job in workflow["jobs"].items():
            if job.get("environment") != "release":
                assert "secrets" not in yaml.safe_dump(job), f"{wf_name}:{name}"
        for name, job in minting.items():
            _assert_minting_job_safe(wf_name, name, job)

    release_minting = minting_by_wf["release.yml"]
    assert {"readiness", "prepare", "dispatch-validation", "candidate-status", "notify"} <= set(
        release_minting
    )
    assert _app_token_permissions(release_minting["readiness"]) == {
        "permission-contents": "write",
        "permission-actions": "read",
        "permission-issues": "read",
        "permission-pull-requests": "read",
    }
    assert _app_token_permissions(release_minting["prepare"]) == {
        "permission-contents": "write",
        "permission-issues": "read",
        "permission-pull-requests": "write",
    }
    assert _app_token_permissions(release_minting["dispatch-validation"]) == {
        "permission-actions": "write",
        "permission-contents": "read",
    }
    assert _app_token_permissions(release_minting["candidate-status"]) == {
        "permission-statuses": "write"
    }
    guard_minting = minting_by_wf["release-guard.yml"]
    assert set(guard_minting) == {"fail-release", "approval-gate"}
    assert _app_token_permissions(guard_minting["fail-release"]) == {
        "permission-issues": "write",
        "permission-statuses": "write",
    }
    assert _app_token_permissions(guard_minting["approval-gate"]) == {
        "permission-statuses": "write"
    }
    assert minting_by_wf["release-review-relay.yml"] == {}
    post_minting = minting_by_wf["release-post-merge.yml"]
    assert set(post_minting) == {"tag", "repin", "notify", "cleanup-branch"}
    assert _app_token_permissions(post_minting["tag"]) == {
        "permission-contents": "write",
        "permission-pull-requests": "read",
        "permission-statuses": "read",
    }
    assert _app_token_permissions(post_minting["repin"]) == {
        "permission-contents": "write",
        "permission-pull-requests": "write",
        "permission-actions": "read",
        "permission-statuses": "read",
    }
    repin_token_step = next(
        s
        for s in post_minting["repin"]["steps"]
        if s.get("uses", "").startswith("actions/create-github-app-token@")
    )
    repin_repos = {
        line.strip()
        for line in str(repin_token_step["with"].get("repositories", "")).splitlines()
        if line.strip()
    }
    assert repin_repos == {"booley", "booley-prj-picorv32"}
    assert _app_token_permissions(post_minting["notify"]) == {"permission-issues": "write"}
    assert _app_token_permissions(post_minting["cleanup-branch"]) == {
        "permission-contents": "write",
        "permission-pull-requests": "read",
    }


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
    """Without ``!cancelled()`` a failed need skips ``candidate-status`` or ``notify`` (AC2)."""
    jobs = _workflow()["jobs"]
    assert {"wait-validation", "candidate-status", "notify"} <= set(jobs)
    wait_job, status_job, notify_job = (
        jobs["wait-validation"],
        jobs["candidate-status"],
        jobs["notify"],
    )
    assert "status" in wait_job.get("outputs", {})
    assert "!cancelled()" in _conjuncts(status_job)
    assert "!cancelled()" in _conjuncts(notify_job)
    gather_step = next(
        s for s in status_job["steps"] if "gather-candidate-evidence" in s.get("run", "")
    )
    assert gather_step["env"]["WAIT_RESULT"] == "${{ needs.wait-validation.result }}"
    assert gather_step["env"]["WAIT_OUTPUT"] == "${{ needs.wait-validation.outputs.status }}"
    token_step = next(
        s for s in status_job["steps"] if "create-github-app-token@" in s.get("uses", "")
    )
    set_step = next(s for s in status_job["steps"] if "set-candidate-status" in s.get("run", ""))
    assert "!cancelled()" in str(token_step.get("if", ""))
    assert "!cancelled()" in str(set_step.get("if", ""))
    assert "|| 'failure'" in set_step["env"]["STATE"]
    assert "candidate-status" in notify_job["needs"]
    notify_if = str(notify_job["if"])
    assert "needs.candidate-status.result" in notify_if
    assert "needs.candidate-status.outputs.outcome == 'fail'" in notify_if
    assert any("notify --stage validation" in s.get("run", "") for s in notify_job["steps"])


def _is_tag_push_only(job: dict[str, Any]) -> bool:
    terms = _top_level_conjuncts(str(job.get("if", "")))
    if terms is None:
        return False
    return (
        "github.event_name == 'push'" in terms and "startsWith(github.ref, 'refs/tags/v')" in terms
    )


def test_candidate_path_never_publishes_version_or_latest_image_tag() -> None:
    """No job reachable on candidate validation publishes a version or ``latest`` image tag (AC3)."""
    release_candidate = importlib.import_module("release_candidate")
    release_text = _WORKFLOW.read_text(encoding="utf-8")
    assert "dispatch-candidate-validation" in release_text
    assert "docker push" not in release_text and "imagetools create" not in release_text

    for _, workflow_file, _ in release_candidate.VALIDATION_WORKFLOWS:
        wf = yaml.safe_load(
            (_REPO / ".github/workflows" / workflow_file).read_text(encoding="utf-8")
        )
        tag_only = {name for name, job in wf["jobs"].items() if _is_tag_push_only(job)}
        if workflow_file == "docker-publish.yml":
            assert tag_only == {"promote"}
        for name, job in wf["jobs"].items():
            if name in tag_only:
                continue
            assert "uses" not in job, f"{workflow_file}:{name} calls reusable workflow"
            for step in job.get("steps", []):
                uses = str(step.get("uses", ""))
                assert not uses.startswith("docker/metadata-action@"), f"{workflow_file}:{name}"
                if uses.startswith("docker/build-push-action@") and step.get("with", {}).get(
                    "push"
                ):
                    tags = str(step["with"].get("tags", ""))
                    for forbidden in (
                        ":latest",
                        ":main",
                        ":contract-",
                        "outputs.version",
                        "${VERSION}",
                    ):
                        assert forbidden not in tags, f"{workflow_file}:{name} pushes {tags}"
                run_text = str(step.get("run", ""))
                assert "docker buildx imagetools create" not in run_text, f"{workflow_file}:{name}"
                assert "docker push" not in run_text, f"{workflow_file}:{name}"
                assert ":latest" not in run_text, f"{workflow_file}:{name}"


def test_tests_dispatch_inputs_select_complete_suite() -> None:
    """Dispatched ``test.yml`` inputs satisfy its schema and select the complete suite (AC1)."""
    release_candidate = importlib.import_module("release_candidate")
    ci_changes = importlib.import_module("ci_changes")
    test_wf = yaml.safe_load((_REPO / ".github/workflows/test.yml").read_text(encoding="utf-8"))
    schema = test_wf[True]["workflow_dispatch"]["inputs"]
    sent = release_candidate.TESTS_DISPATCH_INPUTS

    assert set(sent) <= set(schema)
    for name, spec in schema.items():
        if spec.get("required"):
            assert name in sent
        if name in sent:
            if spec["type"] == "choice":
                assert sent[name] in spec["options"]
            elif spec["type"] == "boolean":
                assert sent[name] in ("true", "false")
    assert (sent["windows_shard_benchmark"], sent["linux_shard_benchmark"]) == ("false", "false")

    main_push = ci_changes.is_main_push("workflow_dispatch", "refs/heads/release/1.2.3")
    assert main_push is False
    categories = ci_changes.classify(["docs/guide.md"], force_all=True)
    jobs = ci_changes.required_jobs(categories, main_push=main_push)
    assert jobs == set(ci_changes.ALL_JOBS) - {ci_changes.STRESS_JOB, ci_changes.RISCV_IMAGE_JOB}


def test_release_guard_fails_and_notifies_on_non_mergify_commit() -> None:
    guard = _workflow("release-guard.yml")
    relay = _workflow("release-review-relay.yml")
    assert set(relay[True]["pull_request_review"]["types"]) == {"submitted", "edited", "dismissed"}
    triggers = guard[True]
    assert set(triggers) == {"pull_request_target", "workflow_run"}
    assert set(triggers["pull_request_target"]["types"]) == {
        "synchronize",
        "reopened",
        "edited",
        "ready_for_review",
        "converted_to_draft",
        "labeled",
        "unlabeled",
    }
    assert set(triggers["workflow_run"]["workflows"]) == {
        "Release PR review signal",
        "Release",
        "Tests",
        "Confidential content",
    }
    assert "concurrency" not in guard
    jobs = guard["jobs"]
    assert set(jobs) == {"foreign-commits", "fail-release", "approval-gate"}
    assert "concurrency" not in jobs["foreign-commits"]
    assert "github.event.changes.base != null" in str(jobs["foreign-commits"]["if"])

    fail_job = jobs["fail-release"]
    assert "!cancelled()" in _conjuncts(fail_job)
    assert "needs.foreign-commits.outputs.outcome == 'foreign'" in str(fail_job["if"])
    notify_step = next(
        s for s in fail_job["steps"] if "notify --stage foreign-commits" in s.get("run", "")
    )
    assert notify_step["env"]["BOOLEY_LEAK_GUARD_KEY_B64"] == (
        "${{ secrets.BOOLEY_LEAK_GUARD_KEY_B64 }}"
    )
    inv_step = next(s for s in fail_job["steps"] if "invalidate-release" in s.get("run", ""))
    assert str(inv_step.get("if", "")) == "${{ !cancelled() }}"
    assert any("exit 1" in s.get("run", "") for s in fail_job["steps"])

    gate_job = jobs["approval-gate"]
    assert gate_job["concurrency"] == {
        "group": "release-approval-gate",
        "cancel-in-progress": False,
    }
    gate_if = str(gate_job["if"])
    for action in ("reopened", "ready_for_review", "converted_to_draft", "labeled", "unlabeled"):
        assert f'"{action}"' in gate_if, action
    assert '["Release","Confidential content"]' in gate_if
    check_step = next(s for s in gate_job["steps"] if s.get("id") == "check")
    assert '--head-branch ""' in check_step["run"]
    assert '--head-branch "${RUN_HEAD_BRANCH}"' in check_step["run"]
    assert any("publish-approval" in s.get("run", "") for s in gate_job["steps"])


def _assert_no_tag_mutation_or_rerun(workflow: dict[Any, Any]) -> None:
    forbidden = (
        r"\bgit\b.*\btag\b[^\n]*(?:\s|^)(-[df]|--force|--delete)\b",
        r"\bgit\b.*\bpush\b[^\n]*(--force\b|-f\b|--delete\b|-d\b|:refs/tags/|\+refs/tags/)",
        r"git/refs?/tags",
        r"gh\s+release\s+delete",
        r"workflow_dispatch|/dispatches\b|/rerun\b|gh\s+(run\s+rerun|workflow\s+run)",
        r"dispatch-candidate-validation",
        r"permission-actions\s*:(?!\s*read\b)",
        r"/check-runs\b",
    )
    text = yaml.safe_dump(workflow)
    for pattern in forbidden:
        assert re.search(pattern, text) is None, f"forbidden pattern matched: {pattern}"


def _assert_post_merge_repin(repin_job: dict[str, Any]) -> None:
    assert repin_job["needs"] == ["tag", "verify"]
    assert repin_job["environment"] == "release"
    assert repin_job["permissions"] == {"contents": "read"}
    assert {
        "!cancelled()",
        _MAIN_ONLY,
        "needs.tag.result == 'success'",
        "needs.tag.outputs.tagged == 'true'",
        "needs.verify.result == 'success'",
        "needs.verify.outputs.verdict == 'pass'",
        "needs.verify.outputs.wait_status == 'completed'",
    } <= set(_conjuncts(repin_job))
    by_id = {s["id"]: s for s in repin_job["steps"] if "id" in s}
    repin_step = by_id["repin"]
    assert repin_step["env"]["BOOLEY_LEAK_GUARD_KEY_B64"] == (
        "${{ secrets.BOOLEY_LEAK_GUARD_KEY_B64 }}"
    )
    assert (
        "363449203+booley-release[[]bot[]]@users.noreply.github.com"
        in repin_step["env"]["BOOLEY_LEAK_GUARD_ALLOWED_AUTHORS"]
    )
    merge_step = by_id["merge-demo"]
    assert "BOOLEY_LEAK_GUARD_KEY_B64" not in merge_step.get("env", {})
    assert merge_step["env"]["DEMO_PR"] == "${{ steps.repin.outputs.pull_request_number }}"
    assert merge_step["env"]["DEMO_COMMIT"] == "${{ steps.repin.outputs.commit }}"
    assert "wait-and-merge-demo-pr" in merge_step["run"]
    for step_id in ("commit-demo-pins", "open-demo-pins-pr"):
        assert (
            by_id[step_id]["env"]["DEMO_MERGE_COMMIT"]
            == "${{ steps.merge-demo.outputs.merge_commit }}"
        )
    assert by_id["open-demo-pins-pr"]["env"]["BOOLEY_LEAK_GUARD_KEY_B64"] == (
        "${{ secrets.BOOLEY_LEAK_GUARD_KEY_B64 }}"
    )
    cleanup_step = by_id["cleanup-demo-branch"]
    assert {"!cancelled()", "steps.repin.outcome == 'success'"} <= set(_conjuncts(cleanup_step))
    assert "BOOLEY_LEAK_GUARD_KEY_B64" not in cleanup_step.get("env", {})
    assert cleanup_step["env"]["DEMO_COMMIT"] == "${{ steps.repin.outputs.commit }}"
    assert "--repository boldaxolotl/booley-prj-picorv32" in cleanup_step["run"]
    assert "--allow-open" in cleanup_step["run"]


def _assert_post_merge_verify_and_notify(jobs: dict[str, dict[str, Any]]) -> None:
    verify_job, notify_job, cleanup_job = jobs["verify"], jobs["notify"], jobs["cleanup-branch"]
    assert verify_job["needs"] == "tag" and "environment" not in verify_job
    assert verify_job["permissions"] == {"contents": "read", "actions": "read"}
    assert {"!cancelled()", "needs.tag.outputs.tagged == 'true'"} <= set(_conjuncts(verify_job))
    assert {"verdict", "published", "wait_status", "verified", "version", "reason"} <= set(
        verify_job["outputs"]
    )
    verify_step = next(s for s in verify_job["steps"] if "verify-publication" in s.get("run", ""))
    assert "!cancelled()" in str(verify_step.get("if", ""))
    assert "gather-publication-evidence" in verify_step["run"]

    assert notify_job["needs"] == ["tag", "verify", "repin"]
    assert "!cancelled()" in _conjuncts(notify_job)
    assert "needs.tag.result != 'success'" in str(notify_job["if"])
    assert "needs.repin.result != 'success'" in str(notify_job["if"])
    tag_report = next(s for s in notify_job["steps"] if s.get("id") == "report-tag")
    pub_report = next(s for s in notify_job["steps"] if s.get("id") == "report-publication")
    repin_report = next(s for s in notify_job["steps"] if s.get("id") == "report-repin")
    assert str(tag_report.get("if", "")) == "${{ needs.tag.outputs.tagged != 'true' }}"
    pub_if = str(pub_report.get("if", ""))
    assert "needs.tag.outputs.tagged == 'true'" in _conjuncts(pub_report)
    assert "needs.verify.result != 'success'" in pub_if
    assert "needs.verify.outputs.verdict != 'pass'" in pub_if
    assert "needs.verify.outputs.wait_status != 'completed'" in pub_if
    assert {
        "needs.tag.result == 'success'",
        "needs.tag.outputs.tagged == 'true'",
        "needs.verify.result == 'success'",
        "needs.verify.outputs.verdict == 'pass'",
        "needs.verify.outputs.wait_status == 'completed'",
        "needs.repin.result != 'success'",
    } <= set(_conjuncts(repin_report))
    assert "--stage repin" in repin_report["run"] and "--blocker" not in repin_report["run"]
    for step in (tag_report, pub_report, repin_report):
        assert step["env"]["BOOLEY_LEAK_GUARD_KEY_B64"] == (
            "${{ secrets.BOOLEY_LEAK_GUARD_KEY_B64 }}"
        )

    assert cleanup_job["needs"] == ["tag", "verify", "repin", "notify"]
    assert "!cancelled()" in _conjuncts(cleanup_job)
    assert "github.event.pull_request.merged == true" not in _conjuncts(cleanup_job)
    assert "startsWith(github.event.pull_request.head.ref, 'demo-pins/booley-')" in str(
        cleanup_job["if"]
    )
    delete_step = next(s for s in cleanup_job["steps"] if "delete-branch" in s.get("run", ""))
    assert delete_step["env"]["HEAD_SHA"] == "${{ github.event.pull_request.head.sha }}"
    assert '--head-sha "${HEAD_SHA}"' in delete_step["run"]


def test_release_post_merge_structure_and_invariants() -> None:
    """Post-merge workflow enforces tag/verify/repin/notify/cleanup trust boundaries."""
    wf = _workflow("release-post-merge.yml")
    triggers = wf[True]
    assert set(triggers) == {"pull_request_target"}
    assert triggers["pull_request_target"] == {"branches": ["main"], "types": ["closed"]}
    jobs = wf["jobs"]
    assert set(jobs) == {"tag", "verify", "repin", "notify", "cleanup-branch"}

    tag_job = jobs["tag"]
    assert tag_job["environment"] == "release"
    assert {
        _MAIN_ONLY,
        "github.event.pull_request.merged == true",
        "github.event.pull_request.user.login == 'booley-release[bot]'",
    } <= set(_conjuncts(tag_job))
    assert {"tagged", "version", "tag_target", "outcome", "reason", "push_outcome"} <= set(
        tag_job["outputs"]
    )
    for step_id, cmd in (("prepare-tag", "prepare-tag"), ("push", "push-tag")):
        step = next(s for s in tag_job["steps"] if s.get("id") == step_id)
        assert "steps.decide.outputs.outcome == 'proceed'" in _conjuncts(step)
        assert step["env"]["TAG_TARGET"] == "${{ steps.decide.outputs.tag_target }}"
        assert cmd in step["run"] and '--commit "${TAG_TARGET}"' in step["run"]
    reconcile = next(s for s in tag_job["steps"] if s.get("id") == "reconcile")
    assert "--reconcile-only" in reconcile["run"]
    assert {
        "!cancelled()",
        "steps.push.outcome == 'failure'",
        "steps.push.outputs.tagged == ''",
    } <= set(_conjuncts(reconcile))
    _assert_post_merge_repin(jobs["repin"])
    _assert_post_merge_verify_and_notify(jobs)
    _assert_no_tag_mutation_or_rerun(wf)


def _run_notify_step(
    step_id: str, extra_env: dict[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> list[str]:
    steps = _workflow("release-post-merge.yml")["jobs"]["notify"]["steps"]
    step = next((s for s in steps if s.get("id") == step_id), None)
    assert step is not None, f"missing notify step {step_id}"
    fake_py = PathToolFake.install(tmp_path / step_id, "python", monkeypatch)
    fake_py.answer(".github/scripts/release.py", "notify", stdout="opened=ok\n")
    env = {
        "PATH": os.environ["PATH"],
        "VERSION": "1.2.3",
        "RUN_URL": "https://example.invalid/run/1",
        "MAINTAINER": "maintainer",
        **extra_env,
    }
    res = run_bounded_child(
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", step["run"]],
        env=env,
        check=False,
    )
    assert res.returncode == 0, res.stderr
    return fake_py.calls()[-1].args


def _flag_value(args: list[str], flag: str) -> str:
    return args[args.index(flag) + 1]


@pytest.mark.parametrize(
    ("step_id", "env", "blocker", "published", "expected_job", "expected_outcome", "reason_part"),
    [
        (
            "report-tag",
            {
                "JOB_RESULT": "success",
                "OUTCOME": "refuse",
                "REASON": "approval missing",
                "TAGGED": "",
                "PUSH_OUTCOME": "skipped",
            },
            False,
            None,
            "success",
            "refuse",
            "approval missing",
        ),
        (
            "report-tag",
            {
                "JOB_RESULT": "failure",
                "OUTCOME": "",
                "REASON": "",
                "TAGGED": "",
                "PUSH_OUTCOME": "skipped",
            },
            False,
            None,
            "failure",
            "",
            "",
        ),
        (
            "report-tag",
            {
                "JOB_RESULT": "success",
                "OUTCOME": "proceed",
                "REASON": "remote tag state unknown",
                "TAGGED": "uncertain",
                "PUSH_OUTCOME": "success",
            },
            True,
            None,
            "success",
            "uncertain",
            "remote tag state unknown",
        ),
        (
            "report-tag",
            {
                "JOB_RESULT": "failure",
                "OUTCOME": "proceed",
                "REASON": "",
                "TAGGED": "",
                "PUSH_OUTCOME": "failure",
            },
            True,
            None,
            "failure",
            "",
            "",
        ),
        (
            "report-tag",
            {
                "JOB_RESULT": "success",
                "OUTCOME": "proceed",
                "REASON": "",
                "TAGGED": "",
                "PUSH_OUTCOME": "",
            },
            True,
            None,
            "success",
            "uncertain",
            "did not confirm tagged=true",
        ),
        (
            "report-publication",
            {
                "JOB_RESULT": "success",
                "VERDICT": "pass",
                "REASON": "still running",
                "PUBLISHED": "PyPI",
                "WAIT_STATUS": "timed_out",
                "VERIFIED": "success",
                "TAG_RESULT": "success",
                "TAG_REASON": "",
            },
            True,
            "PyPI",
            "success",
            "timed_out",
            "publication wait timed out",
        ),
        (
            "report-publication",
            {
                "JOB_RESULT": "success",
                "VERDICT": "fail",
                "REASON": "docker publish still queued",
                "PUBLISHED": "PyPI",
                "WAIT_STATUS": "timed_out",
                "VERIFIED": "success",
                "TAG_RESULT": "success",
                "TAG_REASON": "",
            },
            True,
            "PyPI",
            "success",
            "fail",
            "docker publish still queued",
        ),
        (
            "report-publication",
            {
                "JOB_RESULT": "failure",
                "VERDICT": "fail",
                "REASON": "docker image missing",
                "PUBLISHED": "PyPI",
                "WAIT_STATUS": "",
                "VERIFIED": "success",
                "TAG_RESULT": "success",
                "TAG_REASON": "",
            },
            True,
            "PyPI",
            "success",
            "fail",
            "docker image missing",
        ),
        (
            "report-publication",
            {
                "JOB_RESULT": "failure",
                "VERDICT": "",
                "REASON": "",
                "PUBLISHED": "",
                "WAIT_STATUS": "",
                "VERIFIED": "failure",
                "TAG_RESULT": "success",
                "TAG_REASON": "",
            },
            True,
            None,
            "failure",
            "",
            "",
        ),
        (
            "report-publication",
            {
                "JOB_RESULT": "success",
                "VERDICT": "pass",
                "REASON": "all good",
                "PUBLISHED": "PyPI",
                "WAIT_STATUS": "completed",
                "VERIFIED": "success",
                "TAG_RESULT": "failure",
                "TAG_REASON": "reconciled after timeout",
            },
            True,
            "PyPI",
            "success",
            "fail",
            "tag job failure after tag landed",
        ),
        (
            "report-publication",
            {
                "JOB_RESULT": "success",
                "VERDICT": "",
                "REASON": "",
                "PUBLISHED": "",
                "WAIT_STATUS": "",
                "VERIFIED": "skipped",
                "TAG_RESULT": "success",
                "TAG_REASON": "",
            },
            True,
            None,
            "success",
            "fail",
            "did not pass",
        ),
        pytest.param(
            "report-repin",
            {"JOB_RESULT": "failure"},
            False,
            None,
            "failure",
            "",
            "",
            id="repin-failure",
        ),
        pytest.param(
            "report-repin",
            {"JOB_RESULT": "cancelled"},
            False,
            None,
            "cancelled",
            "",
            "",
            id="repin-cancelled",
        ),
        pytest.param(
            "report-repin",
            {"JOB_RESULT": "skipped"},
            False,
            None,
            "success",
            "fail",
            "skipped",
            id="repin-skipped",
        ),
    ],
)
def test_release_post_merge_notify_routing(
    step_id: str,
    env: dict[str, str],
    blocker: bool,
    published: str | None,
    expected_job: str,
    expected_outcome: str,
    reason_part: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every post-merge notify branch passes the right blocker, published, and non-silent report args."""
    release_github = importlib.import_module("release_github")
    args = _run_notify_step(step_id, env, tmp_path, monkeypatch)
    assert ("--blocker" in args) is blocker
    if published is None:
        assert "--published" not in args
    else:
        assert _flag_value(args, "--published") == published
    job_res = _flag_value(args, "--job-result")
    outcome = _flag_value(args, "--outcome")
    reason = _flag_value(args, "--reason")
    assert (job_res, outcome) == (expected_job, expected_outcome)
    if reason_part:
        assert reason_part in reason
    assert (
        release_github._report(_flag_value(args, "--stage"), job_res, outcome, reason) is not None
    )


def test_release_workflow_wires_docs_postreview_cutoff_and_full_history() -> None:
    """readiness captures cutoff before checkout; prepare fetches full history and passes --cutoff."""
    jobs = _workflow("release.yml")["jobs"]
    readiness = jobs["readiness"]
    assert readiness["outputs"]["cutoff"] == "${{ steps.cutoff.outputs.cutoff }}"
    r_steps = readiness["steps"]
    cutoff_idx = next(i for i, s in enumerate(r_steps) if s.get("id") == "cutoff")
    checkout_idx = next(
        i for i, s in enumerate(r_steps) if str(s.get("uses", "")).startswith("actions/checkout@")
    )
    assert cutoff_idx < checkout_idx
    assert "date -u +%Y-%m-%dT%H:%M:%SZ" in r_steps[cutoff_idx]["run"]

    dry_checkout = next(
        s
        for s in jobs["prepare-dry-run"]["steps"]
        if str(s.get("uses", "")).startswith("actions/checkout@")
    )
    assert "fetch-depth" not in dry_checkout["with"]

    prepare = jobs["prepare"]
    prep_checkout = next(
        s for s in prepare["steps"] if str(s.get("uses", "")).startswith("actions/checkout@")
    )
    assert prep_checkout["with"].get("fetch-depth") == 0
    open_pr = next(s for s in prepare["steps"] if s.get("id") == "open-pr")
    assert open_pr["env"]["CUTOFF"] == "${{ needs.readiness.outputs.cutoff }}"
    assert '--cutoff "${CUTOFF}"' in open_pr["run"]
