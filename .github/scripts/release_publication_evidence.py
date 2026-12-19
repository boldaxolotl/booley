"""Gather the publication evidence record that ``release_publication`` verifies.

``gather`` reads GitHub, PyPI and the container registry for one release ``X.Y.Z`` and
its tag ``vX.Y.Z``. It writes nothing in the checkout or anywhere remote; it uses
temporary directories for the tagged changelog and the B-Wave binary. A surface that is
absent is recorded as absent; an answer it cannot read fails, and so does a listed asset
that cannot be downloaded. A missing tag or tagged changelog entry fails. PyPI's Simple
API answers from a CDN cache that trails an upload by minutes, so after a successful
``publish.yml`` run it asks again for a few minutes before recording the PyPI release
absent.

It runs the released ``bwave`` binary with ``--version`` and an empty environment, which
needs Linux x86-64 and an executable temporary directory; without them the record holds no
reported version. A process of the same user can still read this command's environment,
so give it a read-only token in ``GH_TOKEN`` (else ``GITHUB_TOKEN``).
"""

from __future__ import annotations

import functools
import hashlib
import io
import os
import re
import subprocess
import tarfile
import tempfile
import time
import urllib.request
import zlib
from collections.abc import Callable
from pathlib import Path

import release_changelog
import release_publication
import release_readiness
import release_readiness_evidence as sources
from release_readiness_evidence import EvidenceError

from booley.core.boundary import (
    BoundaryError,
    require_bool_value,
    require_dict,
    require_finite_number,
    require_list,
    require_str_value,
)
from booley.runtime.changelog import StableVersion, parse_stable_version

_DOWNLOADS = f"https://github.com/{sources.REPOSITORY}/releases/download"
_RAW = f"https://raw.githubusercontent.com/{sources.REPOSITORY}"
PUBLICATION_WORKFLOWS = ("publish.yml", "docker-publish.yml")
_MAX_CONSECUTIVE_ERRORS = 5
_HTTP_4XX = re.compile(r": HTTP 4\d\d\b")
# The Simple API's CDN cache usually lists a new upload within a few minutes.
_PYPI_ATTEMPTS = 11
_PYPI_RETRY_S = 30.0

Runner = Callable[..., "subprocess.CompletedProcess[str]"]
_RUN: Runner = functools.partial(
    subprocess.run, capture_output=True, text=True, errors="replace", timeout=60, check=False
)


def token(command: str = "gather-publication-evidence") -> str:
    value = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
    if sources.PRINTABLE.fullmatch(value) is None:
        raise EvidenceError(f"{command} needs a printable GH_TOKEN or GITHUB_TOKEN")
    return value


def _tag_commit(http_: sources.Http, version: StableVersion) -> str:
    """The commit of tag ``vX.Y.Z``, dereferencing an annotated tag once."""
    url = f"{sources.GITHUB}/git/ref/tags/v{version}"
    kind, sha = sources.git_object(http_, url)
    if kind == "tag":
        url = f"{sources.GITHUB}/git/tags/{sha}"
        kind, sha = sources.git_object(http_, url)
    sources.require_commit(kind, url)
    return sha


def _changelog_entry(http_: sources.Http, commit: str, version: StableVersion) -> str:
    """The entry ``extract`` cuts at the tag, as the publishing workflow did."""
    with tempfile.TemporaryDirectory() as directory:
        for name in ("CHANGELOG.md", "VERSION"):
            (Path(directory) / name).write_bytes(http_.download(f"{_RAW}/{commit}/{name}"))
        return release_changelog.extract(Path(directory) / "CHANGELOG.md", str(version))


def demo_smoke_job(http_: sources.Http, run_id: int) -> dict[str, str | None] | None:
    url = f"{sources.GITHUB}/actions/runs/{run_id}/jobs?filter=latest&per_page=100"
    value, headers = http_.github(url)
    found = None
    with sources.reading(url):
        if 'rel="next"' in headers.get("Link", ""):
            raise ValueError("more than one page of jobs")
        for item in require_list(require_dict(value).get("jobs"), field="jobs"):
            job = require_dict(item, field="jobs[]")
            if require_str_value(job.get("name"), field="jobs[].name") != (
                release_publication.DEMO_JOB
            ):
                continue
            conclusion = job.get("conclusion")
            if conclusion is not None:
                pattern = release_readiness.CONCLUSION
                conclusion = sources.matching(conclusion, "jobs[].conclusion", pattern)
            found = {"conclusion": conclusion}
    return found


def _uploaded_assets(value: object) -> list[str]:
    names: list[str] = []
    for item in require_list(value, field="assets"):
        asset = require_dict(item, field="assets[]")
        name = require_str_value(asset.get("name"), field="assets[].name")
        if require_str_value(asset.get("state"), field="assets[].state") == "uploaded":
            names.append(name)
    return sorted(names)


def _release(http_: sources.Http, version: StableVersion) -> tuple[str, list[str]] | None:
    """Body and uploaded asset names of the published release of the tag; drafts are none."""
    for request, item in sources.listing(http_, f"{sources.GITHUB}/releases"):
        with sources.reading(request):
            tag = require_str_value(item.get("tag_name"), field="tag_name")
            if tag != f"v{version}" or require_bool_value(item.get("draft"), field="draft"):
                continue
            body = item.get("body")
            if body is not None:
                body = require_str_value(body, field="body", allow_empty=True)
            return body or "", _uploaded_assets(item.get("assets"))
    return None


def _bwave_member(archive: bytes) -> bytes | None:
    """The regular ``bwave`` member, or None; no link is followed and nothing extracted."""
    try:
        with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as tar:
            member = tar.getmember("bwave")
            stream = tar.extractfile(member) if member.isreg() else None
            return None if stream is None else stream.read()
    except (KeyError, tarfile.TarError, OSError, EOFError, zlib.error):
        return None


def _reported_version(archive: bytes, run: Runner) -> str | None:
    data = _bwave_member(archive)
    if data is None:
        return None
    with tempfile.TemporaryDirectory() as directory:
        binary = Path(directory) / "bwave"
        binary.write_bytes(data)
        binary.chmod(0o755)
        try:
            result = run([str(binary), "--version"], cwd=binary.parent, env={})
        except (OSError, subprocess.SubprocessError):
            return None
    return result.stdout.strip() if result.returncode == 0 else None


def _assets(
    http_: sources.Http, version: StableVersion, names: list[str], run: Runner
) -> tuple[str | None, dict[str, str | None] | None]:
    """The checksum file's text and what the B-Wave archive is and reports."""
    # Built from the version, not taken from the answer.
    base = f"{_DOWNLOADS}/v{version}"
    checksums = None
    if release_publication.CHECKSUMS in names:
        data = http_.download(f"{base}/{release_publication.CHECKSUMS}")
        checksums = data.decode("utf-8", errors="replace")
    name = release_publication.bwave_archive_name(version)
    if name not in names:
        return checksums, None
    archive = http_.download(f"{base}/{name}")
    digest = hashlib.sha256(archive).hexdigest()
    return checksums, {"sha256": digest, "reported_version": _reported_version(archive, run)}


def _pypi_release(
    http_: sources.Http,
    version: StableVersion,
    publish: sources.Run | None,
    sleep: Callable[[float], None],
) -> bool:
    """Whether PyPI lists *version*, asking again while a successful upload propagates."""
    published = publish is not None and publish.fields["conclusion"] == "success"
    attempts = _PYPI_ATTEMPTS if published else 1
    for attempt in range(1, attempts + 1):
        if sources.pypi_release(http_, version):
            return True
        if attempt < attempts:
            sleep(_PYPI_RETRY_S)
    return False


def gather(
    target: str,
    opener: sources.Opener | None = None,
    run: Runner | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, object]:
    """Return the publication evidence record of release *target*."""
    version = parse_stable_version(target)
    http_ = sources.Http(
        token(), opener or functools.partial(urllib.request.urlopen, timeout=sources.TIMEOUT)
    )
    commit = _tag_commit(http_, version)
    entry = _changelog_entry(http_, commit, version)
    publish = sources.latest_run(http_, "publish.yml", "push", f"v{version}")
    docker = sources.latest_run(http_, "docker-publish.yml", "push", f"v{version}")
    job = None if docker is None else demo_smoke_job(http_, docker.run_id)
    release = _release(http_, version)
    checksums, archive = _assets(http_, version, release[1] if release else [], run or _RUN)
    return {
        "version": str(version),
        "tag_commit": commit,
        "publish_run": None if publish is None else publish.fields,
        "docker_publish_run": None if docker is None else docker.fields,
        "demo_smoke_job": job,
        "pypi_release": _pypi_release(http_, version, publish, sleep),
        "github_release": None if release is None else {"body": release[0], "assets": release[1]},
        "changelog_entry": entry,
        "checksum_file": checksums,
        "bwave_archive": archive,
        **{
            key: sources.image_exists(http_, name, version) for key, name in sources.IMAGES.items()
        },
    }


def _wait_inputs(
    target: str, commit: str, poll_interval: float, timeout_seconds: float
) -> tuple[StableVersion, float, float]:
    version = parse_stable_version(target)
    if release_readiness.COMMIT.fullmatch(commit) is None:
        raise EvidenceError(f"commit must be a 40-hex commit SHA, got {commit!r}")
    try:
        interval = require_finite_number(poll_interval, field="poll_interval")
        timeout = require_finite_number(timeout_seconds, field="timeout_seconds")
    except BoundaryError as exc:
        raise EvidenceError(str(exc)) from exc
    if interval <= 0 or timeout < 0:
        raise EvidenceError(
            f"poll_interval must be > 0 and timeout_seconds >= 0, got {poll_interval!r}, {timeout_seconds!r}"
        )
    return version, interval, timeout


def _publication_run_status(
    http_: sources.Http, workflow: str, version: StableVersion, commit: str
) -> str | None:
    url = f"{sources.GITHUB}/actions/workflows/{workflow}/runs?branch=v{version}&event=push&per_page=1"
    value, _ = http_.github(url)
    with sources.reading(url):
        runs = require_list(require_dict(value).get("workflow_runs"), field="workflow_runs")
        if not runs:
            return None
        run = require_dict(runs[0], field="workflow_runs[0]")
        if require_str_value(run.get("event"), field="event") != "push":
            raise ValueError(f"expected push event for {workflow}")
        if require_str_value(run.get("head_branch"), field="head_branch") != f"v{version}":
            raise ValueError(f"expected head_branch v{version} for {workflow}")
        if require_str_value(run.get("path"), field="path") != f".github/workflows/{workflow}":
            raise ValueError(f"expected workflow path .github/workflows/{workflow}")
        head_sha = sources.matching(run.get("head_sha"), "head_sha", release_readiness.COMMIT)
        if head_sha != commit:
            raise ValueError(f"{workflow} ran on {head_sha[:12]}, not tag commit {commit[:12]}")
        status = require_str_value(run.get("status"), field="status")
        if status not in sources.RUN_STATUSES:
            raise ValueError(f"unexpected status {status!r}")
        if status == "completed":
            sources.matching(run.get("conclusion"), "conclusion", release_readiness.CONCLUSION)
        return status


def wait(
    target: str,
    commit: str,
    *,
    poll_interval: float = 30.0,
    timeout_seconds: float = 13200.0,
    opener: sources.Opener | None = None,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> list[str]:
    """Poll the tag-triggered publication workflows until both complete or timeout elapses."""
    version, interval, timeout = _wait_inputs(target, commit, poll_interval, timeout_seconds)
    http_ = sources.Http(
        token("wait-publication"),
        opener or functools.partial(urllib.request.urlopen, timeout=sources.TIMEOUT),
    )
    pending, deadline, errors = list(PUBLICATION_WORKFLOWS), clock() + timeout, 0
    while pending:
        try:
            for workflow in list(pending):
                if _publication_run_status(http_, workflow, version, commit) == "completed":
                    pending.remove(workflow)
            errors = 0
        except EvidenceError as exc:
            errors += 1
            transient = "unexpected answer:" not in str(exc) and _HTTP_4XX.search(str(exc)) is None
            if not transient or errors >= _MAX_CONSECUTIVE_ERRORS:
                raise
        if not pending:
            return ["status=completed"]
        remaining = deadline - clock()
        if remaining <= 0:
            return ["status=timed_out"]
        sleep(min(interval, remaining))
    return ["status=completed"]
