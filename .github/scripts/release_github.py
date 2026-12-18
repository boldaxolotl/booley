"""The GitHub writes of the release workflow, done as the release App.

Run as ``release.py open-release-pr`` and ``release.py notify``. ``gh`` and ``git`` come
from ``PATH``; ``GH_TOKEN`` holds the App token and the environment holds Booley's
confidential vocabulary key. Every title and body is scanned before anything is
written, and the scanned bytes are the ones sent.
"""

from __future__ import annotations

import functools
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager, redirect_stdout
from pathlib import Path

import confidential_content_guard
import release_candidate
import release_changelog
import release_demo
import release_docs_postreview
import release_publication_evidence
import release_readiness
import release_readiness_evidence as sources
import release_tag
import release_tag_evidence

from booley.core.boundary import (
    BoundaryError,
    require_bool_value,
    require_dict,
    require_finite_number,
    require_int,
    require_list,
    require_positive_int,
    require_str,
    require_str_value,
)
from booley.runtime.changelog import parse_stable_version

_REPOSITORY, _DEMO_REPOSITORY = release_demo.BOOLEY_REPOSITORY, release_demo.DEMO_REPOSITORY
_DEMO_GITHUB = f"https://api.github.com/repos/{_DEMO_REPOSITORY}"
_DEMO_REMOTE = f"https://github.com/{_DEMO_REPOSITORY}.git"
_MAX_PAGES, _PAGE_SIZE, _MAX_CONSECUTIVE_ERRORS = 10, 100, 5
_HTTP_4XX = re.compile(r"\bHTTP 4\d\d\b")
_ACTIONS_BOT, _CC_CONTEXT = "github-actions[bot]", "confidential-content"
_ALLOWED_RUN_CONCLUSIONS = ("success", "skipped", "neutral")
_LABEL = "release"
_BLOCKER_LABEL = "release-blocker"
_BOT_NAME = "booley-release[bot]"
_BOT_EMAIL = "363449203+booley-release[bot]@users.noreply.github.com"
_GIT_HELPER = ("-c", "credential.helper=", "-c", "credential.helper=!gh auth git-credential")
_TIMEOUT_S = 600
_DETAIL_CHARS = 2000
_OUTCOMES = {
    "skip-for-cause": "skipped for cause",
    "fail": "failed",
    "foreign": "failed",
    "refuse": "refused",
    "timed_out": "timed out",
    "uncertain": "failed",
}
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


def _child_env() -> dict[str, str]:
    environment = {name: value for name, value in os.environ.items() if name not in _KEY_ENV}
    environment.pop("GH_REPO", None)
    environment.update(GH_PROMPT_DISABLED="1", GIT_TERMINAL_PROMPT="0")
    return environment


def _run(argv: list[str], *, cwd: Path, stdin: str = "") -> str:
    result = subprocess.run(
        argv,
        cwd=cwd,
        input=stdin.encode("utf-8"),
        env=_child_env(),
        capture_output=True,
        check=True,
        timeout=_TIMEOUT_S,
    )
    return result.stdout.decode("utf-8")


def _gh_runner(repo: Path) -> Callable[[list[str], str | None], str]:
    def run_gh(args: list[str], stdin: str | None = None) -> str:
        return _run(["gh", *args], cwd=repo, stdin=stdin or "")

    return run_gh


def _scan(repo: Path, title: str, body: str, *extras: str) -> None:
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        names = ["title", "body", *(f"extra-{i}" for i in range(1, len(extras) + 1))]
        files = [root / name for name in names]
        for file, text in zip(files, (title, body, *extras), strict=True):
            file.write_bytes(text.encode("utf-8"))
        with redirect_stdout(sys.stderr):
            blocked = confidential_content_guard.pr_text_main(repo, files)
        if blocked:
            raise ValueError("the confidential-content guard refused the text")


def _push(repo: Path, branch: str, commit: str) -> None:
    ref = f"refs/heads/{branch}"
    # An empty lease refuses a branch that exists, even one this push would fast-forward.
    lease = f"--force-with-lease={ref}:"
    try:
        _run(["git", *_GIT_HELPER, "push", "origin", lease, f"{commit}:{ref}"], cwd=repo)
    except subprocess.CalledProcessError as exc:
        if b"stale info" not in exc.stderr:
            raise
        raise ValueError(
            f"{branch} already exists on origin; delete it if no open pull request uses it"
        ) from exc


def open_release_pr(repo: Path, target: str, *, cutoff: str | None = None) -> list[str]:
    """Push the release commit at ``HEAD`` and open its pull request.

    The description is the changelog entry for *target*, followed by the
    Docs post-review section (spilling overflow entries into bot comments).
    """
    command = "open-release-pr"
    with _step(command, "read the release notes"):
        parse_stable_version(target)
        notes = release_changelog.extract(repo / "CHANGELOG.md", target)
    with _step(command, "build the docs post-review section"):
        cutoff_dt = release_docs_postreview.parse_cutoff(cutoff)
        classifier = release_docs_postreview.default_classifier(repo, env=_child_env())
        section = release_docs_postreview.build_section(
            _gh_runner(repo), classifier, _REPOSITORY, cutoff_dt
        )
        body, comments = release_docs_postreview.split_release_body(notes, section)
    title, branch = f"chore: release {target}", f"release/{target}"
    with _step(command, "scan the pull request text"):
        _scan(repo, title, body, *comments)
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
    if comments:
        comment_advice = (
            f"; pull request {url} was already opened for {branch} with an incomplete "
            "docs post-review list"
        )
        post = ["gh", "pr", "comment", url, "--repo", _REPOSITORY, "--body-file", "-"]
        with _step(command, "post docs post-review continuation comments", comment_advice):
            for comment in comments:
                _run(post, cwd=repo, stdin=comment)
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
    opener: sources.Opener | None = None,
) -> list[str]:
    """Re-gather fresh guard evidence and publish ``booley-release/approval``."""
    command = "publish-approval"
    with _step(command, "validate arguments"):
        _validate_target_url(target_url)
        target = release_tag.guard_target(initial_record)
    if target is None:
        return ["outcome=closed", "state=failure", "candidate=", "status=skipped"]
    pr_number, version, initial_candidate = target
    read_token = os.environ.get("READ_TOKEN") or os.environ.get("GH_TOKEN")
    with _step(command, "revalidate guard evidence"):
        fresh = release_tag_evidence.gather_guard(
            pr_number, version, opener=opener, token=read_token
        )
        decision = release_tag.decide_approval(fresh, maintainer)
    if decision.outcome == "closed":
        return ["outcome=closed", "state=failure", "candidate=", "status=skipped"]
    outcome, state = decision.outcome, decision.state
    candidate, reason = decision.candidate, decision.reason
    # Status is posted on the candidate commit (not any later commit), so a
    # Mergify update after the candidate fails safe and requires a new run.
    target_sha = candidate or (initial_candidate or "")
    if initial_candidate is not None and candidate != initial_candidate:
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


def _open_issue(repo: Path, title: str, *, label: str = _LABEL) -> int | None:
    """The lowest-numbered open release issue titled exactly *title*."""
    command = ["gh", "issue", "list", "--repo", _REPOSITORY, "--state", "open"]
    command += ["--label", label, "--json", "number,title", "--limit", "1000"]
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
    *,
    blocker: bool = False,
    published: str | None = None,
) -> list[str]:
    """Open an issue for a skip for cause or a failure, or comment on the open one."""
    report = _report(stage, job_result, outcome, reason)
    if report is None:
        return ["notification=none"]
    what, why = report
    label = _BLOCKER_LABEL if blocker else _LABEL
    title = f"Release {version}: {what}" if version else f"Release: {what}"
    surfaces = ""
    if blocker:
        detail = (
            "unknown (publication evidence could not be gathered)"
            if published is None
            else (published.strip() or "none (verified)")
        )
        surfaces = f"\n\nPublished surfaces: {detail}"
    body = f"The release workflow reports: {what}.\n\nReason: {why}{surfaces}\n\nRun: {run_url}\n"
    with _step("notify", "scan the notification text"):
        _scan(repo, title, body)
    with _step("notify", "list the open issues"):
        number = _open_issue(repo, title, label=label)
    if number is not None:
        comment = ["gh", "issue", "comment", str(number), "--repo", _REPOSITORY]
        with _step("notify", "comment on the issue"):
            _run([*comment, "--body-file", "-"], cwd=repo, stdin=body)
        return [f"commented=#{number}"]
    create = ["gh", "issue", "create", "--repo", _REPOSITORY, "--title", title]
    create += ["--label", label, "--body-file", "-"]
    # An unset maintainer variable must not lose the notification.
    if assignee:
        create += ["--assignee", assignee]
    with _step("notify", "open the issue"):
        url = _run(create, cwd=repo, stdin=body).strip()
    return [f"opened={url}"]


def _validate_tag_args(target: str, commit: str) -> str:
    parsed = parse_stable_version(target)
    if release_readiness.COMMIT.fullmatch(commit) is None:
        raise ValueError(f"commit must be a 40-hex commit SHA, got {commit!r}")
    return f"v{parsed}"


def _ensure_local_commit(repo: Path, commit: str) -> None:
    try:
        if _run(["git", "cat-file", "-t", commit], cwd=repo).strip() == "commit":
            return
    except subprocess.CalledProcessError:
        pass
    _run(["git", *_GIT_HELPER, "fetch", "--no-tags", "--depth=1", "origin", commit], cwd=repo)
    if _run(["git", "cat-file", "-t", commit], cwd=repo).strip() != "commit":
        raise ValueError(f"commit {commit[:12]} is not a commit object")


def _reconcile_remote_tag(repo: Path, tag: str, commit: str) -> list[str]:
    ref = f"refs/tags/{tag}"
    try:
        raw = _run(["git", *_GIT_HELPER, "ls-remote", "origin", ref, f"{ref}^{{}}"], cwd=repo)
        refs = {name: sha for sha, name in (line.split("\t", 1) for line in raw.splitlines())}
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        detail = " ".join(str(exc).split())[:200]
        return [
            "tagged=uncertain",
            "reconciled=false",
            f"reason=tag push failed and remote tag state could not be determined: {detail}",
        ]
    target = refs.get(f"{ref}^{{}}") or refs.get(ref)
    if target is not None and release_readiness.COMMIT.fullmatch(target) is None:
        return [
            "tagged=uncertain",
            "reconciled=false",
            f"reason=tag push failed and remote tag {tag} returned invalid sha",
        ]
    if target == commit:
        return [
            "tagged=true",
            "reconciled=true",
            f"reason=reconciled tag {tag} on {commit[:12]} after failed push",
        ]
    why = (
        f"remote tag {tag} targets {target[:12]}, not {commit[:12]}"
        if target is not None
        else f"remote tag {tag} was not found on origin"
    )
    return ["tagged=uncertain", "reconciled=false", f"reason=tag push failed and {why}"]


def prepare_tag(repo: Path, target: str, commit: str) -> list[str]:
    """Validate inputs, ensure *commit* is present locally, and create annotated tag ``v<target>``."""
    with _step("prepare-tag", "prepare the annotated tag"):
        tag = _validate_tag_args(target, commit)
        _ensure_local_commit(repo, commit)
        cmd = [
            "git",
            *("-c", f"user.name={_BOT_NAME}", "-c", f"user.email={_BOT_EMAIL}"),
            *("-c", "tag.gpgSign=false", "tag", "-a", tag, commit, "-m", f"Booley {tag}"),
        ]
        _run(cmd, cwd=repo)
    return [f"tag={tag}", f"commit={commit}"]


def _verify_local_tag(repo: Path, tag: str, commit: str) -> bool:
    try:
        kind = _run(["git", "cat-file", "-t", f"refs/tags/{tag}"], cwd=repo).strip()
    except subprocess.CalledProcessError:
        return False
    actual = _run(["git", "rev-parse", f"refs/tags/{tag}^{{commit}}"], cwd=repo).strip()
    if kind != "tag" or actual != commit:
        raise ValueError(f"local tag {tag} ({kind}) targets {actual[:12]}, not {commit[:12]}")
    return True


def push_tag(repo: Path, target: str, commit: str, *, reconcile_only: bool = False) -> list[str]:
    """Push annotated tag ``v<target>`` once without force, or reconcile remote tag state."""
    with _step("push-tag", "validate arguments"):
        tag = _validate_tag_args(target, commit)
    if reconcile_only:
        return _reconcile_remote_tag(repo, tag, commit)
    with _step("push-tag", "prepare the annotated tag"):
        if not _verify_local_tag(repo, tag, commit):
            prepare_tag(repo, target, commit)
    try:
        _run(["git", *_GIT_HELPER, "push", "origin", f"refs/tags/{tag}:refs/tags/{tag}"], cwd=repo)
    except (OSError, subprocess.SubprocessError):
        return _reconcile_remote_tag(repo, tag, commit)
    return [
        "tagged=true",
        "reconciled=false",
        f"reason=pushed annotated tag {tag} on {commit[:12]}",
    ]


def _is_allowlisted_branch(repository: str, branch: str) -> bool:
    prefixes = {
        _REPOSITORY: ("release/", "demo-pins/booley-"),
        _DEMO_REPOSITORY: ("repin/booley-",),
    }.get(repository, ())
    for prefix in prefixes:
        if branch.startswith(prefix):
            try:
                parse_stable_version(branch.removeprefix(prefix))
                return True
            except ValueError:
                return False
    return False


def _delete_remote_branch(repo: Path, remote: str, branch: str, expected_sha: str) -> bool:
    ref, lease = f"refs/heads/{branch}", f"--force-with-lease=refs/heads/{branch}:{expected_sha}"
    try:
        _run(["git", *_GIT_HELPER, "push", remote, lease, f":{ref}"], cwd=repo)
    except subprocess.CalledProcessError as exc:
        if b"stale info" not in (exc.stderr or b""):
            raise
        if _run(["git", *_GIT_HELPER, "ls-remote", remote, ref], cwd=repo).strip():
            raise ValueError(f"{branch} moved on {remote}; refusing to delete") from exc
        return False
    return True


def _verify_branch_pr(
    repo: Path, repository: str, pull_request: int, branch: str, head_sha: str, *, allow_open: bool
) -> None:
    pr = require_dict(
        json.loads(_run(["gh", "api", f"repos/{repository}/pulls/{pull_request}"], cwd=repo)),
        field="pull_request",
    )
    head = require_dict(pr.get("head"), field="head")
    head_repo = require_dict(head.get("repo"), field="head.repo")
    checks = (
        require_str(pr, "state") in (("open", "closed") if allow_open else ("closed",)),
        require_str(require_dict(pr.get("user"), field="user"), "login")
        == release_tag.RELEASE_APP,
        require_str(require_dict(pr.get("base"), field="base"), "ref") == "main",
        require_str(head, "ref") == branch and require_str(head, "sha") == head_sha,
        require_str(head_repo, "full_name").casefold() == repository.casefold(),
    )
    if not all(checks):
        raise ValueError(f"pull request #{pull_request} does not match {repository} {branch}")


def delete_branch(
    repo: Path,
    pull_request: int,
    branch: str,
    head_sha: str,
    *,
    repository: str = _REPOSITORY,
    allow_open: bool = False,
) -> list[str]:
    """Idempotently delete an allowlisted workflow-created branch at *head_sha*."""
    with _step("delete-branch", "validate arguments"):
        require_positive_int(pull_request, field="pull_request")
        if allow_open and repository != _DEMO_REPOSITORY:
            raise ValueError(f"--allow-open is only permitted for {_DEMO_REPOSITORY}")
        if not _is_allowlisted_branch(repository, branch):
            raise ValueError(
                f"refusing to delete non-allowlisted branch {branch!r} on {repository}"
            )
        if release_readiness.COMMIT.fullmatch(head_sha) is None:
            raise ValueError(f"head_sha must be a 40-hex commit SHA, got {head_sha!r}")
    with _step("delete-branch", "verify pull request"):
        _verify_branch_pr(repo, repository, pull_request, branch, head_sha, allow_open=allow_open)
    remote = "origin" if repository == _REPOSITORY else _DEMO_REMOTE
    with _step("delete-branch", "delete the branch"):
        deleted = _delete_remote_branch(repo, remote, branch, head_sha)
    return [f"branch={branch}", f"deleted={'true' if deleted else 'false'}"]


def _check_demo_pull_request(http_: sources.Http, pull_request: int, commit: str) -> None:
    url = f"{_DEMO_GITHUB}/pulls/{pull_request}"
    value, _ = http_.github(url)
    with sources.reading(url):
        pr = require_dict(value, field="pull_request")
        state, draft = require_str(pr, "state"), require_bool_value(pr.get("draft"), field="draft")
        base_ref = require_str(require_dict(pr.get("base"), field="base"), "ref")
        login = require_str(require_dict(pr.get("user"), field="user"), "login")
        head = require_dict(pr.get("head"), field="head")
        head_ref, head_sha = require_str(head, "ref"), require_str(head, "sha")
        head_repo = require_str(require_dict(head.get("repo"), field="head.repo"), "full_name")
    ok = (
        state == "open"
        and draft is False
        and base_ref == "main"
        and login == release_tag.RELEASE_APP
        and head_repo.casefold() == _DEMO_REPOSITORY.casefold()
        and _is_allowlisted_branch(_DEMO_REPOSITORY, head_ref)
        and head_sha == commit
    )
    if not ok:
        raise ValueError(f"demo PR #{pull_request} does not match open repin commit {commit[:12]}")


def _demo_statuses_ready(http_: sources.Http, commit: str) -> bool:
    latest: dict[str, tuple[int, str]] = {}
    trusted_cc: tuple[int, str] | None = None
    for req, item in sources.listing(http_, f"{_DEMO_GITHUB}/commits/{commit}/statuses"):
        with sources.reading(req):
            sid = require_int(item.get("id"), field="id")
            ctx = require_str(item, "context")
            st = sources.matching(item.get("state"), "state", release_tag.STATUS_STATE)
            creator = item.get("creator")
            login = (
                None
                if creator is None
                else require_str(require_dict(creator, field="creator"), "login")
            )
        if ctx not in latest or sid > latest[ctx][0]:
            latest[ctx] = (sid, st)
        if (
            ctx == _CC_CONTEXT
            and login == _ACTIONS_BOT
            and (trusted_cc is None or sid > trusted_cc[0])
        ):
            trusted_cc = (sid, st)
    if trusted_cc is not None and trusted_cc[1] in ("failure", "error"):
        raise ValueError(f"{_CC_CONTEXT} status from {_ACTIONS_BOT} is {trusted_cc[1]}")
    for ctx, (_, st) in latest.items():
        if st in ("failure", "error"):
            raise ValueError(f"demo commit status {ctx!r} is {st}")
    return (
        trusted_cc is not None
        and trusted_cc[1] == "success"
        and all(st == "success" for _, st in latest.values())
    )


def _demo_runs_ready(http_: sources.Http, commit: str) -> bool:
    runs: list[tuple[str, str | None]] = []
    for page in range(1, _MAX_PAGES + 1):
        url = f"{_DEMO_GITHUB}/actions/runs?head_sha={commit}&per_page={_PAGE_SIZE}&page={page}"
        value, headers = http_.github(url)
        with sources.reading(url):
            batch = require_list(require_dict(value).get("workflow_runs"), field="workflow_runs")
            for raw in batch:
                run = require_dict(raw, field="workflow_run")
                if (
                    sources.matching(run.get("head_sha"), "head_sha", release_readiness.COMMIT)
                    != commit
                ):
                    raise ValueError("workflow run head_sha mismatch")
                status = require_str_value(run.get("status"), field="status")
                if status not in sources.RUN_STATUSES:
                    raise ValueError(f"unexpected workflow run status {status!r}")
                conc = (
                    sources.matching(
                        run.get("conclusion"), "conclusion", release_readiness.CONCLUSION
                    )
                    if status == "completed"
                    else None
                )
                runs.append((status, conc))
        if 'rel="next"' not in headers.get("Link", ""):
            break
        if len(batch) < _PAGE_SIZE or page == _MAX_PAGES:
            with sources.reading(url):
                raise ValueError("invalid pagination")
    if not runs:
        return False
    for status, conc in runs:
        if status == "completed" and conc not in _ALLOWED_RUN_CONCLUSIONS:
            raise ValueError(f"demo workflow run ended with conclusion {conc!r}")
    if any(status != "completed" for status, _ in runs):
        return False
    return any(conc == "success" for _, conc in runs)


def _poll_demo_checks(
    http_: sources.Http,
    pull_request: int,
    commit: str,
    interval: float,
    timeout: float,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
) -> None:
    deadline, errors = clock() + timeout, 0
    while True:
        try:
            _check_demo_pull_request(http_, pull_request, commit)
            statuses_ready = _demo_statuses_ready(http_, commit)
            runs_ready = _demo_runs_ready(http_, commit)
            ready = statuses_ready and runs_ready
            errors = 0
        except sources.EvidenceError as exc:
            errors += 1
            msg = str(exc)
            transient = (
                "unexpected answer:" not in msg
                and "short page links" not in msg
                and "longer than" not in msg
                and _HTTP_4XX.search(msg) is None
            )
            if not transient or errors >= _MAX_CONSECUTIVE_ERRORS:
                raise
            ready = False
        if ready:
            return
        remaining = deadline - clock()
        if remaining <= 0:
            raise ValueError(f"timed out waiting for demo checks on {commit[:12]}")
        sleep(min(interval, remaining))


def wait_and_merge_demo_pr(
    repo: Path,
    pull_request: int,
    commit: str,
    *,
    poll_interval: float = 30.0,
    timeout_seconds: float = 1800.0,
    opener: sources.Opener | None = None,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> list[str]:
    """Wait for demo PR checks on *commit* to pass, then merge pinned to *commit*."""
    command = "wait-and-merge-demo-pr"
    with _step(command, "validate arguments"):
        require_positive_int(pull_request, field="pull_request")
        if release_readiness.COMMIT.fullmatch(commit) is None:
            raise ValueError(f"commit must be a 40-hex commit SHA, got {commit!r}")
        interval = require_finite_number(poll_interval, field="poll_interval")
        timeout = require_finite_number(timeout_seconds, field="timeout_seconds")
        if interval <= 0 or timeout < 0:
            raise ValueError("poll_interval must be > 0 and timeout_seconds >= 0")
    with _step(command, "wait for demo checks"):
        default_open = functools.partial(urllib.request.urlopen, timeout=sources.TIMEOUT)
        http_ = sources.Http(release_publication_evidence.token(command), opener or default_open)
        _poll_demo_checks(http_, pull_request, commit, interval, timeout, clock, sleep)
    endpoint = f"repos/{_DEMO_REPOSITORY}/pulls/{pull_request}/merge"
    with _step(command, "merge the pull request"):
        raw = _run(
            ["gh", "api", "--method", "PUT", endpoint, "--input", "-"],
            cwd=repo,
            stdin=json.dumps({"sha": commit}),
        )
        data = require_dict(json.loads(raw), field="merge")
        if not require_bool_value(data.get("merged"), field="merged"):
            raise ValueError("GitHub did not confirm merged=true")
        merge_commit = require_str_value(data.get("sha"), field="sha")
        if release_readiness.COMMIT.fullmatch(merge_commit) is None:
            raise ValueError(f"unexpected merge commit SHA {merge_commit!r}")
    return ["merged=true", f"merge_commit={merge_commit}"]


def _reconcile_failed_demo_pins_pr(repo: Path, branch: str, commit: str) -> str:
    query = urllib.parse.urlencode(
        {"state": "open", "head": f"boldaxolotl:{branch}", "per_page": "100"}
    )
    try:
        raw = _run(["gh", "api", f"repos/{_REPOSITORY}/pulls?{query}"], cwd=repo)
        for item in require_list(json.loads(raw), field="pulls"):
            pr = require_dict(item, field="pull_request")
            head = require_dict(pr.get("head"), field="head")
            head_repo = require_dict(head.get("repo"), field="head.repo")
            if (
                require_str(pr, "state") == "open"
                and require_str(head, "ref") == branch
                and require_str(head_repo, "full_name").casefold() == _REPOSITORY.casefold()
            ):
                return f"preserved {branch} because an open pull request exists"
    except (BoundaryError, OSError, ValueError, subprocess.SubprocessError):
        return f"could not verify open pull requests; preserved {branch}"
    try:
        deleted = _delete_remote_branch(repo, "origin", branch, commit)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return f"preserved {branch} ({exc})"
    return f"deleted unreferenced {branch}" if deleted else f"{branch} was already absent"


def open_demo_pins_pr(repo: Path, target: str, demo_commit: str) -> list[str]:
    """Push ``demo-pins/booley-<target>`` at ``HEAD`` and open its Booley pull request."""
    command = "open-demo-pins-pr"
    with _step(command, "validate arguments"):
        parse_stable_version(target)
        if release_readiness.COMMIT.fullmatch(demo_commit) is None:
            raise ValueError(f"demo_commit must be a 40-hex commit SHA, got {demo_commit!r}")
    branch, title = f"demo-pins/booley-{target}", f"chore: update demo pins for Booley {target}"
    body = f"Update Booley's PicoRV32 demo pins to `{demo_commit}` after repinning `{_DEMO_REPOSITORY}` for Booley `v{target}`.\n"
    with _step(command, "scan the pull request text"):
        _scan(repo, title, body)
    with _step(command, "push the branch"):
        commit = _run(["git", "rev-parse", "HEAD"], cwd=repo).strip()
        _push(repo, branch, commit)
    create = [
        "gh",
        "pr",
        "create",
        "--repo",
        _REPOSITORY,
        "--base",
        "main",
        "--head",
        branch,
        "--title",
        title,
        "--body-file",
        "-",
    ]
    try:
        with _step(command, "open the pull request"):
            url = _run(create, cwd=repo, stdin=body).strip()
    except GitHubWriteError as exc:
        raise GitHubWriteError(
            f"{exc}; {_reconcile_failed_demo_pins_pr(repo, branch, commit)}"
        ) from exc
    return [f"branch={branch}", f"commit={commit}", f"pull_request={url}"]
