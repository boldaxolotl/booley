"""The GitHub writes of the release workflow, done as the release App.

Run as ``release.py open-release-pr`` and ``release.py notify``. ``gh`` and ``git`` come
from ``PATH``; ``GH_TOKEN`` holds the App token and the environment holds Booley's
confidential vocabulary key. Every title and body is scanned before anything is
written, and the scanned bytes are the ones sent.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from collections.abc import Iterator, Sequence
from contextlib import contextmanager, redirect_stdout
from pathlib import Path

import confidential_content_guard
import release_candidate
import release_changelog
import release_demo
import release_readiness
import release_readiness_evidence
import release_tag
import release_tag_evidence

from booley.core.boundary import (
    require_dict,
    require_int,
    require_list,
    require_positive_int,
    require_str,
    require_str_value,
)
from booley.runtime.changelog import parse_stable_version

_REPOSITORY = release_demo.BOOLEY_REPOSITORY
_LABEL = "release"
_TIMEOUT_S = 600
_DETAIL_CHARS = 2000
_OUTCOMES = {"skip-for-cause": "skipped for cause", "fail": "failed", "foreign": "failed"}
# The scan key stays in this process: no tool it starts needs it.
_KEY_ENV = ("BOOLEY_LEAK_GUARD_KEY_B64", "BOOLEY_LEAK_GUARD_KEY_DIR")


class GitHubWriteError(ValueError):
    """A release write failed; the message names the command and the step."""


@contextmanager
def _step(command: str, name: str, advice: str = "") -> Iterator[None]:
    try:
        yield
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        detail = str(exc)
        if isinstance(exc, subprocess.CalledProcessError):
            output = (exc.stderr or exc.stdout or b"").decode("utf-8", errors="replace")
            detail = f"{exc.cmd[0]} exited {exc.returncode}: {output.strip()[-_DETAIL_CHARS:]}"
        raise GitHubWriteError(f"{command} failed at {name}: {detail}{advice}") from exc


def _run(argv: list[str], *, cwd: Path, stdin: str = "") -> str:
    environment = {name: value for name, value in os.environ.items() if name not in _KEY_ENV}
    environment.pop("GH_REPO", None)
    environment.update(GH_PROMPT_DISABLED="1", GIT_TERMINAL_PROMPT="0")
    result = subprocess.run(
        argv,
        cwd=cwd,
        input=stdin.encode("utf-8"),
        env=environment,
        capture_output=True,
        check=True,
        timeout=_TIMEOUT_S,
    )
    return result.stdout.decode("utf-8")


def _scan(repo: Path, title: str, body: str) -> None:
    with tempfile.TemporaryDirectory() as directory:
        files = [Path(directory) / "title", Path(directory) / "body"]
        for file, text in zip(files, (title, body), strict=True):
            file.write_bytes(text.encode("utf-8"))
        with redirect_stdout(sys.stderr):
            blocked = confidential_content_guard.pr_text_main(repo, files)
        if blocked:
            raise ValueError("the confidential-content guard refused the text")


def _push(repo: Path, branch: str, commit: str) -> None:
    ref = f"refs/heads/{branch}"
    # The checkout keeps no credential: hand Git the token that ``gh`` holds.
    helper = ["-c", "credential.helper=", "-c", "credential.helper=!gh auth git-credential"]
    # An empty lease refuses a branch that exists, even one this push would fast-forward.
    lease = f"--force-with-lease={ref}:"
    try:
        _run(["git", *helper, "push", "origin", lease, f"{commit}:{ref}"], cwd=repo)
    except subprocess.CalledProcessError as exc:
        if b"stale info" not in exc.stderr:
            raise
        raise ValueError(
            f"{branch} already exists on origin; delete it if no open pull request uses it"
        ) from exc


def open_release_pr(repo: Path, target: str) -> list[str]:
    """Push the release commit at ``HEAD`` and open its pull request.

    The description is the changelog entry for *target*.
    """
    command = "open-release-pr"
    with _step(command, "read the release notes"):
        parse_stable_version(target)
        body = release_changelog.extract(repo / "CHANGELOG.md", target)
    title, branch = f"chore: release {target}", f"release/{target}"
    with _step(command, "scan the pull request text"):
        _scan(repo, title, body)
    with _step(command, "push the branch"):
        candidate = _run(["git", "rev-parse", "HEAD"], cwd=repo).strip()
        _push(repo, branch, candidate)
    advice = (
        f"; if no pull request was opened for {branch}, delete that branch before running again"
    )
    create = ["gh", "pr", "create", "--repo", _REPOSITORY, "--base", "main", "--head", branch]
    create += ["--title", title, "--label", _LABEL, "--body-file", "-"]
    with _step(command, "open the pull request", advice):
        url = _run(create, cwd=repo, stdin=body).strip()
    return [f"branch={branch}", f"candidate={candidate}", f"pull_request={url}"]


def dispatch_candidate_validation(repo: Path, target: str, candidate: str) -> list[str]:
    """Verify ``release/<target>`` points at *candidate*, then dispatch all validation runs."""
    command = "dispatch-candidate-validation"
    with _step(command, "validate arguments"):
        parse_stable_version(target)
        if release_readiness.COMMIT.fullmatch(candidate) is None:
            raise ValueError(f"candidate must be a 40-hex commit SHA, got {candidate!r}")
    branch = f"release/{target}"
    with _step(command, "verify the release branch"):
        ref_raw = _run(["gh", "api", f"repos/{_REPOSITORY}/git/ref/heads/{branch}"], cwd=repo)
        obj = require_dict(
            require_dict(json.loads(ref_raw), field="ref").get("object"), field="object"
        )
        kind = require_str_value(obj.get("type"), field="object.type")
        sha = require_str_value(obj.get("sha"), field="object.sha")
        if kind != "commit" or sha != candidate:
            raise ValueError(
                f"{branch} points to {kind} {sha[:12]}, not candidate {candidate[:12]}"
            )
    lines: list[str] = []
    for key, workflow, _ in release_candidate.VALIDATION_WORKFLOWS:
        payload: dict[str, object] = {"ref": branch, "return_run_details": True}
        if workflow == "test.yml":
            payload["inputs"] = release_candidate.TESTS_DISPATCH_INPUTS
        endpoint = f"repos/{_REPOSITORY}/actions/workflows/{workflow}/dispatches"
        with _step(command, f"dispatch {workflow}"):
            raw = _run(
                ["gh", "api", "--method", "POST", endpoint, "--input", "-"],
                cwd=repo,
                stdin=json.dumps(payload),
            )
            data = require_dict(json.loads(raw), field="dispatch")
            run_id = require_positive_int(data.get("workflow_run_id"), field="workflow_run_id")
        lines.append(f"{key}_id={run_id}")
    return lines


def _validate_target_url(target_url: str) -> None:
    if (
        not target_url.startswith("https://")
        or len(target_url) <= len("https://")
        or any(ch.isspace() for ch in target_url)
    ):
        raise ValueError(f"target_url must be an https URL without whitespace, got {target_url!r}")


def set_candidate_status(
    repo: Path,
    candidate: str,
    state: str,
    description: str,
    target_url: str,
    *,
    context: str = release_tag.CANDIDATE_STATUS,
) -> list[str]:
    """Set a ``booley-release/*`` commit status on *candidate*."""
    command = "set-candidate-status"
    with _step(command, "validate arguments"):
        if release_readiness.COMMIT.fullmatch(candidate) is None:
            raise ValueError(f"candidate must be a 40-hex commit SHA, got {candidate!r}")
        if state not in ("success", "failure"):
            raise ValueError(f"state must be 'success' or 'failure', got {state!r}")
        if context not in release_tag.STATUS_CONTEXTS:
            raise ValueError(f"unsupported status context {context!r}")
        _validate_target_url(target_url)
    text = " ".join(description.split()) or f"candidate validation {state}"
    if len(text) > 140:
        text = text[:137] + "..."
    payload = {"context": context, "state": state, "description": text, "target_url": target_url}
    with _step(command, "post the commit status"):
        _run(
            [
                "gh",
                "api",
                "--method",
                "POST",
                f"repos/{_REPOSITORY}/statuses/{candidate}",
                "--input",
                "-",
            ],
            cwd=repo,
            stdin=json.dumps(payload),
        )
    return [f"context={context}", f"state={state}"]


def invalidate_release_commits(
    repo: Path, commits: Sequence[str], description: str, target_url: str
) -> list[str]:
    """Post failure on branch-guard and approval statuses for each unique valid commit."""
    command = "invalidate-release"
    with _step(command, "validate arguments"):
        _validate_target_url(target_url)
        unique: list[str] = []
        for raw in commits:
            sha = raw.strip()
            if not sha or sha == "0" * 40:
                continue
            if release_readiness.COMMIT.fullmatch(sha) is None:
                raise ValueError(f"commit must be a 40-hex SHA, got {sha!r}")
            if sha not in unique:
                unique.append(sha)
        if not unique:
            raise ValueError("at least one commit SHA is required")
    lines: list[str] = []
    for sha in unique:
        for ctx in (release_tag.BRANCH_GUARD_STATUS, release_tag.APPROVAL_STATUS):
            set_candidate_status(repo, sha, "failure", description, target_url, context=ctx)
        lines.append(f"invalidated={sha}")
    return lines


def publish_approval(
    repo: Path,
    initial_record: object,
    maintainer: str,
    target_url: str,
    *,
    opener: release_readiness_evidence.Opener | None = None,
) -> list[str]:
    """Re-gather fresh guard evidence and publish ``booley-release/approval``."""
    command = "publish-approval"
    if initial_record == {"open": False}:
        return ["outcome=closed", "state=failure", "candidate=", "status=skipped"]
    with _step(command, "validate arguments"):
        _validate_target_url(target_url)
        release_tag.decide_approval(initial_record, maintainer)
        initial = require_dict(initial_record, field="initial_record")
        tag = require_dict(initial.get("tag"), field="initial_record.tag")
        pr_number = require_positive_int(tag.get("pull_request"), field="pull_request")
        version = require_str_value(tag.get("version"), field="version")
        initial_candidate = tag.get("candidate")
    read_token = os.environ.get("READ_TOKEN") or os.environ.get("GH_TOKEN")
    with _step(command, "revalidate guard evidence"):
        fresh = release_tag_evidence.gather_guard(
            pr_number, version, opener=opener, token=read_token
        )
        decision = dict(
            line.split("=", 1) for line in release_tag.decide_approval(fresh, maintainer)
        )
    if decision["outcome"] == "closed":
        return ["outcome=closed", "state=failure", "candidate=", "status=skipped"]
    outcome, state = decision["outcome"], decision["state"]
    candidate, reason = decision["candidate"], decision["reason"]
    target_sha = candidate or (
        str(initial_candidate) if isinstance(initial_candidate, str) else ""
    )
    if isinstance(initial_candidate, str) and candidate != initial_candidate:
        outcome, state = "refused", "failure"
        reason = (
            f"candidate changed from {initial_candidate[:12]} "
            f"to {candidate[:12] or 'none'} during revalidation"
        )
        target_sha = initial_candidate
    if target_sha:
        set_candidate_status(
            repo, target_sha, state, reason, target_url, context=release_tag.APPROVAL_STATUS
        )
    return [f"outcome={outcome}", f"state={state}", f"candidate={target_sha}", f"reason={reason}"]


def _report(stage: str, job_result: str, outcome: str, reason: str) -> tuple[str, str] | None:
    """What happened to the stage and why, if the maintainer must hear of it."""
    if job_result == "failure":
        return f"{stage} failed", f"the {stage} job failed; its log says why"
    # The notifying job does not run in a cancelled run, so this is the job's own limit.
    if job_result == "cancelled":
        return f"{stage} failed", f"the {stage} job was cancelled, likely by its time limit"
    if job_result != "success" or outcome not in _OUTCOMES:
        return None
    return f"{stage} {_OUTCOMES[outcome]}", reason


def _open_issue(repo: Path, title: str) -> int | None:
    """The lowest-numbered open release issue titled exactly *title*."""
    command = ["gh", "issue", "list", "--repo", _REPOSITORY, "--state", "open"]
    command += ["--label", _LABEL, "--json", "number,title", "--limit", "1000"]
    numbers: list[int] = []
    for item in require_list(json.loads(_run(command, cwd=repo)), field="issues"):
        issue = require_dict(item, field="issue")
        if require_str(issue, "title") == title:
            numbers.append(require_int(issue.get("number"), field="number"))
    return min(numbers, default=None)


def notify(
    repo: Path,
    stage: str,
    job_result: str,
    outcome: str,
    reason: str,
    version: str,
    run_url: str,
    assignee: str,
) -> list[str]:
    """Open an issue for a skip for cause or a failure, or comment on the open one."""
    report = _report(stage, job_result, outcome, reason)
    if report is None:
        return ["notification=none"]
    what, why = report
    title = f"Release {version}: {what}" if version else f"Release: {what}"
    body = f"The release workflow reports: {what}.\n\nReason: {why}\n\nRun: {run_url}\n"
    with _step("notify", "scan the notification text"):
        _scan(repo, title, body)
    with _step("notify", "list the open issues"):
        number = _open_issue(repo, title)
    if number is not None:
        comment = ["gh", "issue", "comment", str(number), "--repo", _REPOSITORY]
        with _step("notify", "comment on the issue"):
            _run([*comment, "--body-file", "-"], cwd=repo, stdin=body)
        return [f"commented=#{number}"]
    create = ["gh", "issue", "create", "--repo", _REPOSITORY, "--title", title]
    create += ["--label", _LABEL, "--body-file", "-"]
    # An unset maintainer variable must not lose the notification.
    if assignee:
        create += ["--assignee", assignee]
    with _step("notify", "open the issue"):
        url = _run(create, cwd=repo, stdin=body).strip()
    return [f"opened={url}"]
