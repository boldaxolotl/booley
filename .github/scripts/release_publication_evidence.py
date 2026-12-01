"""Gather the publication evidence record that ``release_publication`` verifies.

``gather`` reads GitHub, PyPI and the container registry for one release ``X.Y.Z`` and
its tag ``vX.Y.Z``. It writes nothing in the checkout or anywhere remote; it uses
temporary directories for the tagged changelog and the B-Wave binary. A surface that is
absent is recorded as absent; an answer it cannot read fails.

It runs the released ``bwave`` binary with ``--version`` and an empty environment, which
needs Linux x86-64; elsewhere the record holds no reported version. A process of the same
user can still read this command's environment, so give it a read-only token in
``GH_TOKEN`` (else ``GITHUB_TOKEN``).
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
import urllib.request
import zlib
from collections.abc import Callable
from pathlib import Path

import release_changelog
import release_demo
import release_publication
import release_readiness
import release_readiness_evidence as sources
from release_readiness_evidence import EvidenceError

from booley.core.boundary import require_bool_value, require_dict, require_list, require_str_value
from booley.runtime.changelog import StableVersion, parse_stable_version

_DOWNLOADS = f"https://github.com/{release_demo.BOOLEY_REPOSITORY}/releases/download"
_RAW = f"https://raw.githubusercontent.com/{release_demo.BOOLEY_REPOSITORY}"
_PRINTABLE = re.compile(r"[!-~]+")  # Safe in a header.

Runner = Callable[..., "subprocess.CompletedProcess[str]"]
_RUN: Runner = functools.partial(
    subprocess.run, capture_output=True, text=True, errors="replace", timeout=60, check=False
)


def _token() -> str:
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
    if _PRINTABLE.fullmatch(token) is None:
        raise EvidenceError(
            "gather-publication-evidence needs a printable GH_TOKEN or GITHUB_TOKEN"
        )
    return token


def _tag_commit(http_: sources.Http, version: StableVersion) -> str:
    """The commit of tag ``vX.Y.Z``, dereferencing an annotated tag once."""
    url = f"{sources.GITHUB}/git/ref/tags/v{version}"
    value, _ = http_.github(url)
    with sources.reading(url):
        target = require_dict(require_dict(value).get("object"), field="object")
        kind = require_str_value(target.get("type"), field="object.type")
        sha = sources.matching(target.get("sha"), "object.sha", release_readiness.COMMIT)
    if kind == "tag":
        url = f"{sources.GITHUB}/git/tags/{sha}"
        value, _ = http_.github(url)
        with sources.reading(url):
            target = require_dict(require_dict(value).get("object"), field="object")
            kind = require_str_value(target.get("type"), field="object.type")
            sha = sources.matching(target.get("sha"), "object.sha", release_readiness.COMMIT)
    with sources.reading(url):
        if kind != "commit":
            raise ValueError("object.type must be 'commit'")
    return sha


def _changelog_entry(http_: sources.Http, commit: str, version: StableVersion) -> str:
    """The entry ``extract`` cuts at the tag, as the publishing workflow did."""
    with tempfile.TemporaryDirectory() as directory:
        for name in ("CHANGELOG.md", "VERSION"):
            (Path(directory) / name).write_bytes(http_.download(f"{_RAW}/{commit}/{name}"))
        return release_changelog.extract(Path(directory) / "CHANGELOG.md", str(version))


def _demo_smoke_job(http_: sources.Http, run_id: int) -> dict[str, str | None] | None:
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


def gather(
    target: str, opener: sources.Opener | None = None, run: Runner | None = None
) -> dict[str, object]:
    """Return the publication evidence record of release *target*."""
    version = parse_stable_version(target)
    http_ = sources.Http(
        _token(), opener or functools.partial(urllib.request.urlopen, timeout=sources.TIMEOUT)
    )
    commit = _tag_commit(http_, version)
    entry = _changelog_entry(http_, commit, version)
    publish = sources.latest_run(http_, "publish.yml", "push", f"v{version}")
    docker = sources.latest_run(http_, "docker-publish.yml", "push", f"v{version}")
    job = None if docker is None else _demo_smoke_job(http_, docker.run_id)
    release = _release(http_, version)
    checksums, archive = _assets(http_, version, release[1] if release else [], run or _RUN)
    return {
        "version": str(version),
        "tag_commit": commit,
        "publish_run": None if publish is None else publish.fields,
        "docker_publish_run": None if docker is None else docker.fields,
        "demo_smoke_job": job,
        "pypi_release": sources.pypi_release(http_, version),
        "github_release": None if release is None else {"body": release[0], "assets": release[1]},
        "changelog_entry": entry,
        "checksum_file": checksums,
        "bwave_archive": archive,
        **{
            key: sources.image_exists(http_, name, version) for key, name in sources.IMAGES.items()
        },
    }
