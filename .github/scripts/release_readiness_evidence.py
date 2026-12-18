"""Gather the release readiness evidence record that ``release_readiness`` decides on.

``gather`` reads the checkout at the release base (the current ``main``), GitHub, PyPI
and the container registry, and writes nothing. An answer it cannot read fails; it is
never recorded as absent.

GitHub lists draft releases only to a token with push access, so ``GH_TOKEN`` (else
``GITHUB_TOKEN``) must be an Actions or other installation token (``ghs_``), a classic
token (``ghp_``) or an OAuth token (``gho_``), the repository answer must report push
access, and a classic or OAuth token must also hold the ``repo`` or ``public_repo``
scope. Every other token is refused.

For ``ghs_``, the reported push access is assumed, not verified, to be the token's own.
Before relying on an Actions token, a caller must check live that with ``contents: read``
this command refuses it, or reports ``collisions.github_release`` true for a version that
has only a draft release.
"""

from __future__ import annotations

import functools
import http.client
import json
import os
import re
import subprocess
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime
from email.message import Message
from pathlib import Path
from typing import Any, NamedTuple, Protocol, Self

import release_changelog
import release_demo
import release_readiness

from booley.core.boundary import (
    require_bool_value,
    require_dict,
    require_list,
    require_positive_int,
    require_str_value,
)
from booley.runtime.changelog import StableVersion, parse_stable_version

REPOSITORY = release_demo.BOOLEY_REPOSITORY
GITHUB = f"https://api.github.com/repos/{REPOSITORY}"
_PYPI = "https://pypi.org/simple/booley-rtl/"
_REGISTRY = "https://ghcr.io"
IMAGES = {
    "sandbox_image": "boldaxolotl/booley-sandbox",
    "sandbox_riscv_image": "boldaxolotl/booley-sandbox-riscv",
}
_MANIFEST_TYPES = ", ".join(
    (
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    )
)
# GitHub token bodies are opaque (a ``ghs_`` one may be a JWT): only require printable ASCII.
_TOKEN = re.compile(r"(?:ghs|ghp|gho)_[!-~]+")
PRINTABLE = re.compile(r"[!-~]+")  # Printable ASCII, so it is safe in a header.
RUN_STATUSES = ("completed", "in_progress", "queued", "requested", "waiting", "pending")
_MAX_PAGES = 10
_PAGE_SIZE = 100
TIMEOUT = 60


class EvidenceError(ValueError):
    """A source cannot be read, or its answer is not the expected one."""


class _Response(Protocol):
    status: int
    headers: Message

    def geturl(self) -> str: ...
    def read(self) -> bytes: ...
    def __enter__(self) -> Self: ...
    def __exit__(self, *details: object) -> object: ...


Opener = Callable[[urllib.request.Request], _Response]


class Run(NamedTuple):
    order: tuple[datetime, int]  # Creation time, then run ID.
    fields: dict[str, object]

    @property
    def run_id(self) -> int:
        return self.order[1]


@contextmanager
def reading(url: str) -> Iterator[None]:
    """Name the request whose answer a check inside refuses."""
    try:
        yield
    except EvidenceError:
        raise
    except ValueError as exc:
        raise EvidenceError(f"GET {url}: unexpected answer: {exc}") from exc


def matching(value: object, field: str, pattern: re.Pattern[str]) -> str:
    text = require_str_value(value, field=field)
    if pattern.fullmatch(text) is None:
        raise ValueError(f"{field} must match {pattern.pattern}")
    return text


class Http:
    """GET requests through one opener; every failure names its request."""

    def __init__(self, token: str, opener: Opener) -> None:
        self._token = token
        self._opener = opener

    def github(self, url: str) -> tuple[Any, Message]:
        headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
        return self.get_json(url, headers, self._token)

    def github_post(self, url: str, payload: dict[str, Any]) -> tuple[Any, Message]:
        headers = {
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        data = json.dumps(payload).encode("utf-8")
        _, body, answer_headers = self._fetch(url, headers, self._token, data=data, method="POST")
        return self._decode(url, body), answer_headers

    def github_optional(self, url: str) -> tuple[Any, Message] | None:
        headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
        status, body, answer_headers = self._fetch(url, headers, self._token, accepted=404)
        if status == 404:
            return None
        return self._decode(url, body), answer_headers

    def get_json(
        self, url: str, headers: dict[str, str] | None = None, token: str | None = None
    ) -> tuple[Any, Message]:
        _, body, answer_headers = self._fetch(url, headers or {}, token)
        return self._decode(url, body), answer_headers

    def download(self, url: str) -> bytes:
        """The bytes at *url*, sent without a token; only this follows a redirect."""
        return self._fetch(url, {}, None, follow=True)[1]

    def manifest_exists(self, url: str, token: str) -> bool:
        """Whether the registry holds the manifest; only an unknown manifest is absence."""
        status, body, _ = self._fetch(url, {"Accept": _MANIFEST_TYPES}, token, accepted=404)
        if status == 200:
            return True
        value = self._decode(url, body)
        with reading(url):
            errors = require_list(require_dict(value).get("errors"), field="errors")
            if len(errors) == 1:
                error = require_dict(errors[0], field="errors[0]")
                unknown = ("MANIFEST_UNKNOWN", "manifest unknown")
                if (error.get("code"), error.get("message")) == unknown:
                    return False
        raise EvidenceError(f"GET {url}: HTTP 404 is not an unknown manifest: {errors!r}")

    def _fetch(
        self,
        url: str,
        headers: dict[str, str],
        token: str | None,
        accepted: int = 200,
        follow: bool = False,
        *,
        data: bytes | None = None,
        method: str = "GET",
    ) -> tuple[int, bytes, Message]:
        agent = {"User-Agent": "booley-release-evidence"}
        request = urllib.request.Request(
            url, data=data, headers={**agent, **headers}, method=method
        )
        if token is not None:
            # Unredirected, so a redirect never carries the token to another host.
            request.add_unredirected_header("Authorization", f"Bearer {token}")
        try:
            try:
                with self._opener(request) as response:
                    status, final = response.status, response.geturl()
                    answer_headers, body = response.headers, response.read()
            except urllib.error.HTTPError as error:
                with error:
                    status, final = error.code, error.geturl()
                    answer_headers, body = error.headers, error.read()
        except (OSError, http.client.HTTPException) as exc:
            raise EvidenceError(f"{method} {url}: {exc}") from exc
        # A followed redirect drops the token, and an anonymous answer may omit drafts.
        if final != url and not follow:
            raise EvidenceError(f"{method} {url}: redirected to {final}")
        if status not in (200, accepted):
            raise EvidenceError(f"{method} {url}: HTTP {status}")
        return status, body, answer_headers

    @staticmethod
    def _decode(url: str, body: bytes) -> Any:
        try:
            return json.loads(body.decode("utf-8"))
        except (ValueError, RecursionError) as exc:
            raise EvidenceError(f"GET {url}: not valid JSON ({exc})") from exc


def _token(*, require_draft_access: bool = True) -> str:
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if not token:
        raise EvidenceError("the release tool needs GH_TOKEN or GITHUB_TOKEN")
    if require_draft_access and _TOKEN.fullmatch(token) is None:
        raise EvidenceError(
            "the token cannot be shown to list draft releases (not a ghs_, ghp_ or gho_ token)"
        )
    return token


def _draft_refusal(token: str, repository: object, headers: Message) -> str | None:
    """Why the token may not be listing draft releases, or None when it does."""
    try:
        fields = require_dict(repository, field="the answer")
        permissions = require_dict(fields.get("permissions"), field="permissions")
        push = require_bool_value(permissions.get("push"), field="permissions.push")
    except ValueError as exc:
        return str(exc)
    if not push:
        return "permissions.push is false"
    if token.startswith("ghs_"):
        return None
    scopes = headers.get("X-OAuth-Scopes")
    if scopes is None:
        return "no X-OAuth-Scopes header"
    if {"repo", "public_repo"} & {item.strip() for item in scopes.split(",")}:
        return None
    return "X-OAuth-Scopes holds neither repo nor public_repo"


def _probe_installation_contents_write(http_: Http) -> str | None:
    """Prove a ``ghs_`` token holds ``contents: write`` via the read-only generate-notes API.

    GitHub's ``GET /repos/{owner}/{repo}`` reports ``permissions.push: false`` for GitHub App
    installation tokens even when ``contents: write`` is granted, whereas
    ``POST /releases/generate-notes`` requires ``contents: write`` and mutates nothing.
    """
    try:
        http_.github_post(
            f"{GITHUB}/releases/generate-notes", {"tag_name": "booley-permission-probe"}
        )
    except EvidenceError as exc:
        return f"contents:write probe failed ({exc})"
    return None


def _drafts_visible(http_: Http, token: str) -> None:
    repository, headers = http_.github(GITHUB)
    cause = _draft_refusal(token, repository, headers)
    if cause == "permissions.push is false" and token.startswith("ghs_"):
        cause = _probe_installation_contents_write(http_)
    if cause:
        raise EvidenceError(
            f"GET {GITHUB}: the token cannot be shown to list draft releases ({cause})"
        )


def git_object(http_: Http, url: str) -> tuple[str, str]:
    """The type and SHA of the object the ref or annotated tag at *url* names."""
    value, _ = http_.github(url)
    with reading(url):
        target = require_dict(require_dict(value).get("object"), field="object")
        kind = require_str_value(target.get("type"), field="object.type")
        return kind, matching(target.get("sha"), "object.sha", release_readiness.COMMIT)


def require_commit(kind: str, url: str) -> None:
    with reading(url):
        if kind != "commit":
            raise ValueError("object.type must be 'commit'")


def connect(opener: Opener | None, *, require_draft_access: bool = True) -> Http:
    """Return a GitHub client; by default requires a token shown to list draft releases."""
    token = _token(require_draft_access=require_draft_access)
    http_ = Http(token, opener or functools.partial(urllib.request.urlopen, timeout=TIMEOUT))
    if require_draft_access:
        _drafts_visible(http_, token)
    return http_


def _release_base(http_: Http) -> str:
    url = f"{GITHUB}/git/ref/heads/main"
    kind, sha = git_object(http_, url)
    require_commit(kind, url)
    return sha


def _git(repo: Path, *args: str) -> str:
    # No optional locks, so ``status`` does not rewrite the index.
    command = ["git", "--no-optional-locks", "-C", str(repo), *args]
    try:
        result = subprocess.run(command, capture_output=True, check=True, timeout=TIMEOUT)
    except (subprocess.SubprocessError, OSError) as exc:
        stderr = getattr(exc, "stderr", None)
        detail = os.fsdecode(stderr).strip() if stderr else str(exc)
        raise EvidenceError(f"git {' '.join(args)} failed in {repo}: {detail}") from exc
    return os.fsdecode(result.stdout)


def _checkout(repo: Path, base: str) -> None:
    """Require *repo* to be a checkout whose release files are those of *base*."""
    top = _git(repo, "rev-parse", "--show-toplevel").rstrip("\r\n")
    if Path(top).resolve() != repo.resolve():
        raise EvidenceError(f"--repo {repo} is not the top of a Git checkout")
    head = _git(repo, "rev-parse", "HEAD").strip()
    if head != base:
        raise EvidenceError(
            f"checkout {repo} is at {head[:12]}, not release base {base[:12]} (the current main)"
        )
    status = ("status", "--porcelain=v1", "-z", "--untracked-files=all", "--ignored=matching")
    changed = _git(repo, *status, "--", "VERSION", release_changelog.DEFAULT_FRAGMENTS_NAME)
    if changed:
        paths = ", ".join(entry for entry in changed.split("\0") if entry)
        raise EvidenceError(
            f"VERSION or changelog.d differs from release base {base[:12]}: {paths}"
        )


def _fragments(repo: Path, version: StableVersion) -> list[str]:
    directory = repo / release_changelog.DEFAULT_FRAGMENTS_NAME
    selected = release_changelog.select_fragments(directory, version)
    return [fragment.path.relative_to(directory).as_posix() for fragment in selected]


def listing(http_: Http, url: str) -> list[tuple[str, dict[str, Any]]]:
    """Every item of a paged GitHub listing, with the request that returned it."""
    items: list[tuple[str, dict[str, Any]]] = []
    separator = "&" if "?" in url else "?"
    for page in range(1, _MAX_PAGES + 1):
        request = f"{url}{separator}per_page={_PAGE_SIZE}&page={page}"
        value, headers = http_.github(request)
        with reading(request):
            batch = require_list(value, field="the answer")
            items += [(request, require_dict(item, field="item")) for item in batch]
        # GitHub marks the end by sending no next link, not by a short page.
        if 'rel="next"' not in headers.get("Link", ""):
            return items
        if len(batch) < _PAGE_SIZE:
            raise EvidenceError(f"GET {request}: a short page links to a next one")
    raise EvidenceError(f"GET {request}: listing is longer than {_MAX_PAGES * _PAGE_SIZE} items")


def _blockers(http_: Http) -> list[int]:
    numbers: list[int] = []
    for request, item in listing(http_, f"{GITHUB}/issues?state=open&labels=release-blocker"):
        with reading(request):
            if "pull_request" in item:  # The issues listing returns pull requests too.
                require_dict(item["pull_request"], field="pull_request")
            else:
                numbers.append(require_positive_int(item.get("number"), field="number"))
    return sorted(numbers)


def _is_release_branch(ref: str) -> bool:
    if not ref.startswith("release/"):
        return False
    try:
        parse_stable_version(ref.removeprefix("release/").removeprefix("v"))
    except ValueError:
        return False
    return True


def _release_pulls(http_: Http) -> list[int]:
    numbers: list[int] = []
    for request, item in listing(http_, f"{GITHUB}/pulls?state=open"):
        with reading(request):
            number = require_positive_int(item.get("number"), field="number")
            head = require_dict(item.get("head"), field="head")
            ref = require_str_value(head.get("ref"), field="head.ref")
            labels = [
                require_str_value(
                    require_dict(label, field="labels[]").get("name"), field="labels[].name"
                )
                for label in require_list(item.get("labels"), field="labels")
            ]
        # GitHub label names ignore case.
        if any(name.lower() == "release" for name in labels) or _is_release_branch(ref):
            numbers.append(number)
    return sorted(numbers)


def _run_fields(value: object, workflow: str, event: str, branch: str) -> Run:
    run = require_dict(value, field="workflow_runs[0]")
    queried = {"event": event, "head_branch": branch, "path": f".github/workflows/{workflow}"}
    for key, expected in queried.items():
        if require_str_value(run.get(key), field=key) != expected:
            raise ValueError(f"{key} must be {expected!r}, got {run[key]!r}")
    status = require_str_value(run.get("status"), field="status")
    if status not in RUN_STATUSES:
        raise ValueError(f"unknown status {status!r}")
    conclusion = None
    if status == "completed":
        conclusion = matching(run.get("conclusion"), "conclusion", release_readiness.CONCLUSION)
    created_raw = require_str_value(run.get("created_at"), field="created_at")
    created = release_readiness.parse_time(created_raw)
    started_raw = run.get("run_started_at")
    if started_raw is None and status != "completed":
        started = created_raw
    else:
        started = require_str_value(started_raw, field="run_started_at")
        release_readiness.parse_time(started)
    number = require_positive_int(run.get("id"), field="id")
    commit = matching(run.get("head_sha"), "head_sha", release_readiness.COMMIT)
    return Run(
        (created, number), {"conclusion": conclusion, "started_at": started, "commit": commit}
    )


def latest_run(http_: Http, workflow: str, event: str, branch: str = "main") -> Run | None:
    """The newest run on *branch* of *workflow* for *event*; GitHub lists newest first."""
    query = f"runs?branch={branch}&event={event}&per_page=1"
    url = f"{GITHUB}/actions/workflows/{workflow}/{query}"
    value, _ = http_.github(url)
    with reading(url):
        runs = require_list(require_dict(value).get("workflow_runs"), field="workflow_runs")
        return _run_fields(runs[0], workflow, event, branch) if runs else None


def contained(http_: Http, commit: str, base: str) -> bool:
    url = f"{GITHUB}/compare/{commit}...{base}?per_page=1"
    value, _ = http_.github(url)
    with reading(url):
        status = require_str_value(require_dict(value).get("status"), field="status")
        if status not in ("identical", "ahead", "behind", "diverged"):
            raise ValueError(f"unknown status {status!r}")
    return status in ("identical", "ahead")


def _scheduled_tests(http_: Http, base: str) -> dict[str, object] | None:
    run = latest_run(http_, "test.yml", "schedule")
    if run is None:
        return None
    in_base = contained(http_, str(run.fields["commit"]), base)
    return {**run.fields, "contained_in_base": in_base}


def _push_tests(http_: Http) -> dict[str, object] | None:
    run = latest_run(http_, "test.yml", "push")
    return None if run is None else run.fields


def _confidential_content(http_: Http) -> dict[str, object] | None:
    events = ("push", "workflow_dispatch")
    found = [latest_run(http_, "confidential-content.yml", event) for event in events]
    runs = [run for run in found if run is not None]
    return max(runs, key=lambda run: run.order).fields if runs else None


def _tag(http_: Http, version: StableVersion) -> bool:
    # This endpoint is not paged, and matches prefixes (v1.2.10 matches v1.2.100).
    url = f"{GITHUB}/git/matching-refs/tags/v{version}"
    value, _ = http_.github(url)
    with reading(url):
        refs = [
            require_str_value(require_dict(item, field="item").get("ref"), field="ref")
            for item in require_list(value, field="the answer")
        ]
    return f"refs/tags/v{version}" in refs


def _github_release(http_: Http, version: StableVersion) -> bool:
    # The listing includes drafts; ``releases/tags/<tag>`` never returns one.
    tags: list[str] = []
    for request, item in listing(http_, f"{GITHUB}/releases"):
        with reading(request):
            tags.append(require_str_value(item.get("tag_name"), field="tag_name"))
    return f"v{version}" in tags


def pypi_release(http_: Http, version: StableVersion) -> bool:
    value, _ = http_.get_json(_PYPI, {"Accept": "application/vnd.pypi.simple.v1+json"})
    with reading(_PYPI):
        listed = require_list(require_dict(value).get("versions"), field="versions")
        versions = [require_str_value(item, field="versions[]") for item in listed]
    return str(version) in versions


def image_exists(http_: Http, name: str, version: StableVersion) -> bool:
    url = f"{_REGISTRY}/token?scope=repository:{name}:pull&service=ghcr.io"
    value, _ = http_.get_json(url)
    with reading(url):
        token = matching(require_dict(value).get("token"), "token", PRINTABLE)
    return http_.manifest_exists(f"{_REGISTRY}/v2/{name}/manifests/{version}", token)


def collisions(http_: Http, version: StableVersion) -> dict[str, bool]:
    return {
        "tag": _tag(http_, version),
        "github_release": _github_release(http_, version),
        "pypi_release": pypi_release(http_, version),
        **{key: image_exists(http_, name, version) for key, name in IMAGES.items()},
    }


def gather(
    repo: Path,
    event: str,
    requested: str,
    opener: Opener | None = None,
    *,
    require_draft_access: bool = True,
) -> dict[str, object]:
    """Return the evidence record for the release the trigger selects."""
    http_ = connect(opener, require_draft_access=require_draft_access)
    base = _release_base(http_)
    _checkout(repo, base)
    current = parse_stable_version((repo / "VERSION").read_text(encoding="utf-8").strip())
    selected = release_readiness.select_version(event, requested, current)
    fragments = _fragments(repo, selected)
    return {
        "version_at_base": str(current),
        "selected_version": str(selected),
        "release_base": base,
        "release_blockers": _blockers(http_),
        "release_pull_requests": _release_pulls(http_),
        "fragments": fragments,
        "scheduled_tests": _scheduled_tests(http_, base),
        "push_tests": _push_tests(http_),
        "confidential_content": _confidential_content(http_),
        "collisions": collisions(http_, selected),
    }
