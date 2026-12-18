"""Gathering the release readiness evidence record.

Nothing here touches the network. ``fixtures/release_readiness_evidence/recorded.json``
holds trimmed answers in the shapes the live services gave on 2026-12-01, for a release
of 1.2.10 from ``VERSION`` 1.2.9; ``{base}`` stands for the temporary repository's HEAD.
"""

from __future__ import annotations

import functools
import importlib
import json
import os
import sys
import urllib.error
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NamedTuple

import pytest
from tests.ci.https_opener_fake import Answer, HttpsOpenerFake
from tests.git_support import commit_files, git, repository

_ROOT = Path(__file__).parents[2]
sys.path.insert(0, str(_ROOT / ".github/scripts"))

_RECORDED = (
    Path(__file__).parent / "fixtures/release_readiness_evidence/recorded.json"
).read_text(encoding="utf-8")
_NOW = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
_EARLIER = "b" * 40
_FILES: dict[str, str | None] = {
    "VERSION": "1.2.9\n",
    "changelog.d/12.internal.md": "- A change.\n",
    "changelog.d/next-minor/13.feature.md": "- A held change.\n",
}

_G = "https://api.github.com/repos/boldaxolotl/booley"
_MAIN = f"{_G}/git/ref/heads/main"
_ISSUES = f"{_G}/issues?state=open&labels=release-blocker&per_page=100&page=1"
_PULLS = f"{_G}/pulls?state=open&per_page=100&page=1"
_RELEASES = f"{_G}/releases?per_page=100&page=1"
_REFS = f"{_G}/git/matching-refs/tags/v1.2.10"
_PYPI = "https://pypi.org/simple/booley-rtl/"
_TOKEN_URL = (
    "https://ghcr.io/token?scope=repository:boldaxolotl/booley-sandbox:pull&service=ghcr.io"
)
_MANIFEST = "https://ghcr.io/v2/boldaxolotl/booley-sandbox/manifests/1.2.10"
_RISCV_MANIFEST = "https://ghcr.io/v2/boldaxolotl/booley-sandbox-riscv/manifests/1.2.10"
# The registry's content negotiation: without the index types it answers
# ``MANIFEST_UNKNOWN`` for an image index that exists.
_ACCEPT = (
    "application/vnd.oci.image.index.v1+json, "
    "application/vnd.docker.distribution.manifest.list.v2+json, "
    "application/vnd.oci.image.manifest.v1+json, "
    "application/vnd.docker.distribution.manifest.v2+json"
)


def _runs(event: str, workflow: str = "test.yml") -> str:
    return f"{_G}/actions/workflows/{workflow}/runs?branch=main&event={event}&per_page=1"


_SCHEDULED = _runs("schedule")
_PUSH = _runs("push")
_CONTENT_PUSH = _runs("push", "confidential-content.yml")
_CONTENT_DISPATCH = _runs("workflow_dispatch", "confidential-content.yml")


@functools.cache
def _script() -> Any:
    """Load the script on first use so a missing script fails the test body (red evidence)."""
    return importlib.import_module("release_readiness_evidence")


class _World(NamedTuple):
    repo: Path
    base: str
    fake: HttpsOpenerFake

    def gather(self, event: str = "schedule", requested: str = "") -> dict[str, Any]:
        return _script().gather(self.repo, event, requested, self.fake)

    def body(self, url: str) -> Any:
        """The recorded body at *url*, to change in place."""
        answer = self.fake.answers[url.replace("{base}", self.base)]
        assert isinstance(answer, Answer)
        return answer.body


def _answers(base: str) -> dict[str, Answer | OSError]:
    recorded = json.loads(_RECORDED.replace("{base}", base))
    return {url: Answer(**entry) for url, entry in recorded.items()}


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _World:
    repo = repository(tmp_path / "repo")
    base = commit_files(repo, _FILES)
    monkeypatch.setenv("GH_TOKEN", "ghs_test")
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    return _World(repo, base, HttpsOpenerFake(_answers(base)))


def _snapshot(repo: Path) -> tuple[dict[str, bytes], str]:
    files = {
        path.relative_to(repo).as_posix(): path.read_bytes()
        for path in repo.rglob("*")
        if path.is_file() and ".git" not in path.relative_to(repo).parts
    }
    return files, git(repo, "status", "--porcelain", "--ignored")


def _run_record(commit: str, started: str = "2026-11-30T11:00:00Z") -> dict[str, Any]:
    return {"conclusion": "success", "started_at": started, "commit": commit}


def _collisions(*taken: str) -> dict[str, bool]:
    names = ("tag", "github_release", "pypi_release", "sandbox_image", "sandbox_riscv_image")
    return {name: name in taken for name in names}


def test_gather_records_the_evidence_of_a_release_ready_main(
    world: _World, capsys: pytest.CaptureFixture[str]
) -> None:
    _script()
    release = importlib.import_module("release")
    command = ["--repo", str(world.repo), "gather-readiness-evidence", "--event", "schedule"]
    before = _snapshot(world.repo)
    # A stale stat entry makes ``git status`` rewrite the index unless told not to.
    os.utime(world.repo / "VERSION", (1, 1))
    index = (world.repo / ".git/index").read_bytes()

    assert release.main(command, opener=world.fake) == 0
    assert (world.repo / ".git/index").read_bytes() == index

    record = json.loads(capsys.readouterr().out)
    scheduled = _run_record(_EARLIER, "2026-11-30T10:39:26Z")
    expected = {
        "version_at_base": "1.2.9",
        "selected_version": "1.2.10",
        "release_base": world.base,
        "release_blockers": [],
        "release_pull_requests": [],
        "fragments": ["12.internal.md"],
        "scheduled_tests": {**scheduled, "contained_in_base": True},
        "push_tests": _run_record(world.base),
        "confidential_content": _run_record(world.base),
        "collisions": _collisions(),
    }
    assert record == expected
    assert list(record) == list(expected)
    assert list(record["collisions"]) == list(expected["collisions"])
    decision = release.release_readiness.decide(record, "schedule", "", _NOW)
    assert decision.outcome == "proceed"
    assert _snapshot(world.repo) == before
    for request in world.fake.requests:
        assert request.method == "GET"
        assert "Authorization" not in request.redirected
        sent = request.headers.get("Authorization")
        if request.url.startswith("https://api.github.com/"):
            assert sent == "Bearer ghs_test"
        elif request.url.startswith("https://ghcr.io/v2/"):
            assert sent == "Bearer registry-token"
            assert request.headers["Accept"] == _ACCEPT
        else:
            assert sent is None
    assert {_MANIFEST, _RISCV_MANIFEST} <= {request.url for request in world.fake.requests}

    world.fake.answers[_PYPI] = Answer({}, status=502)
    assert release.main(command, opener=world.fake) == 2
    output = capsys.readouterr()
    assert output.out == ""
    assert output.err.startswith(f"error: GET {_PYPI}: ")


def test_gather_selects_fragments_as_the_changelog_cut_does(world: _World) -> None:
    script = _script()
    base = commit_files(world.repo, {"changelog.d/12.internal.md": None})
    world.fake.answers.update(_answers(base))
    before = _snapshot(world.repo)

    patch = world.gather()

    assert patch["fragments"] == []
    decision = script.release_readiness.decide(patch, "schedule", "", _NOW)
    assert decision.outcome == "quiet-skip"
    for url in (_REFS, _MANIFEST, _RISCV_MANIFEST):
        world.fake.answers[url.replace("1.2.10", "1.3.0")] = world.fake.answers[url]
    minor = world.gather("workflow_dispatch", "1.3.0")
    assert minor["selected_version"] == "1.3.0"
    assert minor["fragments"] == ["next-minor/13.feature.md"]
    assert _snapshot(world.repo) == before


@pytest.mark.parametrize(
    ("surface", "url", "answer"),
    [
        ("tag", _REFS, Answer([{"ref": "refs/tags/v1.2.100"}, {"ref": "refs/tags/v1.2.10"}])),
        ("github_release", _RELEASES, Answer([{"tag_name": "v1.2.10", "draft": True}])),
        ("pypi_release", _PYPI, Answer({"versions": ["1.2.9", "1.2.10"]})),
        ("sandbox_image", _MANIFEST, Answer({"schemaVersion": 2})),
        ("sandbox_riscv_image", _RISCV_MANIFEST, Answer({"schemaVersion": 2})),
    ],
    ids=["tag", "github_release", "pypi_release", "sandbox_image", "sandbox_riscv_image"],
)
def test_gather_records_each_collision_surface(
    world: _World, surface: str, url: str, answer: Answer
) -> None:
    world.fake.answers[url] = answer

    assert world.gather()["collisions"] == _collisions(surface)


@pytest.mark.parametrize(
    ("token", "scopes"),
    [("ghp_test", "public_repo, read:org"), ("gho_test", "gist, repo")],
    ids=["classic public_repo", "oauth repo"],
)
def test_gather_accepts_a_classic_token_with_a_repository_scope(
    world: _World, monkeypatch: pytest.MonkeyPatch, token: str, scopes: str
) -> None:
    monkeypatch.delenv("GH_TOKEN")
    monkeypatch.setenv("GITHUB_TOKEN", token)
    world.fake.answers[_G] = Answer(
        {"permissions": {"push": True}}, headers={"x-oauth-scopes": scopes}
    )

    assert world.gather()["collisions"] == _collisions()


def test_gather_accepts_an_installation_token_in_the_jwt_form(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # GitHub's ``ghs_APPID_JWT`` form, which Actions' ``GITHUB_TOKEN`` takes.
    token = "ghs_123_eyJhbGci.eyJpc3Mi-x_y.c2ln"
    monkeypatch.setenv("GH_TOKEN", token)

    world.gather()

    assert world.fake.requests[0].headers["Authorization"] == f"Bearer {token}"


def test_gather_allows_read_only_token_for_dry_run_only(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.fake.answers[_G] = Answer({"permissions": {"push": False}})
    monkeypatch.setenv("GH_TOKEN", "github_pat_read_only")

    with pytest.raises(_script().EvidenceError, match="draft releases"):
        world.gather()

    record = _script().gather(
        world.repo, "workflow_dispatch", "1.2.10", world.fake, require_draft_access=False
    )
    assert record["collisions"] == _collisions()


def test_gather_proves_ghs_contents_write_via_generate_notes_probe(world: _World) -> None:
    probe_url = f"{_G}/releases/generate-notes"
    world.fake.answers[_G] = Answer({"permissions": {"push": False}})
    world.fake.answers[probe_url] = Answer({"message": "Resource not accessible"}, status=403)
    with pytest.raises(_script().EvidenceError, match="draft releases"):
        world.gather()

    world.fake.answers[probe_url] = Answer({"name": "booley-permission-probe", "body": ""})
    assert world.gather()["collisions"] == _collisions()
    assert any(r.method == "POST" and r.url == probe_url for r in world.fake.requests)


def _pull(number: int, ref: str, *labels: str) -> dict[str, Any]:
    return {"number": number, "head": {"ref": ref}, "labels": [{"name": name} for name in labels]}


def test_gather_records_open_release_holds(world: _World) -> None:
    world.fake.answers[_ISSUES] = Answer([{"number": 9}, {"number": 7}])
    world.fake.answers[_PULLS] = Answer(
        [
            _pull(24, "release/v1.2.10"),
            _pull(21, "codex/a", "release"),
            _pull(22, "codex/b", "bug", "Release"),
            _pull(23, "release/1.2.11"),
            _pull(25, "release/notes"),
        ]
    )

    record = world.gather()

    assert record["release_blockers"] == [7, 9]
    assert record["release_pull_requests"] == [21, 22, 23, 24]


_NEXT = {"link": '<https://api.github.com/next>; rel="next"'}


@pytest.mark.parametrize("listing", ["releases", "issues"])
def test_gather_keeps_every_page_of_a_listing(world: _World, listing: str) -> None:
    url, first, second = {
        "releases": (
            _RELEASES,
            [{"tag_name": "v1.2.10"}] + [{"tag_name": "v1.0.0"}] * 99,
            [{"tag_name": "v0.9.0"}],
        ),
        "issues": (
            _ISSUES,
            [{"number": 5}] + [{"number": 6, "pull_request": {}}] * 99,
            [{"number": 8}],
        ),
    }[listing]
    world.fake.answers[url] = Answer(first, headers=_NEXT)
    world.fake.answers[url.replace("&page=1", "&page=2")] = Answer(second)

    record = world.gather()

    if listing == "releases":
        assert record["collisions"]["github_release"] is True
    else:
        assert record["release_blockers"] == [5, 8]


def _change_run(url: str, **changes: Any) -> Callable[[_World], None]:
    def apply(world: _World) -> None:
        world.body(url)["workflow_runs"][0].update(changes)

    return apply


def _no_runs(*urls: str) -> Callable[[_World], None]:
    def apply(world: _World) -> None:
        for url in urls:
            world.body(url)["workflow_runs"].clear()

    return apply


def _compare(status: str) -> Callable[[_World], None]:
    def apply(world: _World) -> None:
        world.body(f"{_G}/compare/{_EARLIER}...{{base}}?per_page=1")["status"] = status

    return apply


@pytest.mark.parametrize(
    ("change", "key", "field", "expected"),
    [
        (_no_runs(_SCHEDULED), "scheduled_tests", None, None),
        (_no_runs(_PUSH), "push_tests", None, None),
        (_no_runs(_CONTENT_PUSH, _CONTENT_DISPATCH), "confidential_content", None, None),
        (
            _change_run(_SCHEDULED, status="in_progress", conclusion=None),
            "scheduled_tests",
            "conclusion",
            None,
        ),
        (_change_run(_PUSH, status="queued"), "push_tests", "conclusion", None),
        (
            _change_run(_CONTENT_PUSH, conclusion="failure"),
            "confidential_content",
            "conclusion",
            "failure",
        ),
        (_compare("diverged"), "scheduled_tests", "contained_in_base", False),
        (_compare("behind"), "scheduled_tests", "contained_in_base", False),
        (_compare("identical"), "scheduled_tests", "contained_in_base", True),
        (
            _change_run(_CONTENT_DISPATCH, created_at="2026-11-30T11:30:00Z"),
            "confidential_content",
            "commit",
            _EARLIER,
        ),
        # The recorded push run was created at the same time with a lower ID.
        (
            _change_run(_CONTENT_DISPATCH, created_at="2026-11-30T11:00:00Z", id=10**12),
            "confidential_content",
            "commit",
            _EARLIER,
        ),
    ],
    ids=[
        "no scheduled",
        "no push",
        "no content",
        "in progress",
        "queued",
        "failure",
        "diverged",
        "behind",
        "identical",
        "newer dispatch",
        "same time, higher id",
    ],
)
def test_gather_records_each_run_as_github_lists_it(
    world: _World, change: Callable[[_World], None], key: str, field: str | None, expected: object
) -> None:
    change(world)

    run = world.gather()[key]

    assert (run if field is None else run[field]) == expected


@pytest.mark.parametrize(
    ("changes", "cause"),
    [
        ({"HEAD": None}, "not release base"),
        ({"VERSION": "1.3.0\n"}, "VERSION"),
        ({"changelog.d/14.fix.md": "- Untracked.\n"}, "changelog.d/14.fix.md"),
    ],
    ids=["behind main", "edited VERSION", "untracked fragment"],
)
def test_gather_refuses_a_checkout_that_is_not_the_release_base(
    world: _World, changes: dict[str, str | None], cause: str
) -> None:
    if "HEAD" in changes:  # main moved on; the checkout stayed one commit behind.
        newer = commit_files(world.repo, {"other": "x\n"})
        git(world.repo, "reset", "-q", "--hard", "HEAD~1")
        world.fake.answers.update(_answers(newer))
    else:
        for name, text in changes.items():
            assert text is not None
            (world.repo / name).write_bytes(text.encode())

    with pytest.raises(_script().EvidenceError, match=cause):
        world.gather()


# Each arrangement breaks one source and returns what the error message must hold.
_Arrange = Callable[[_World, pytest.MonkeyPatch], str]


def _answering(url: str, answer: Answer | OSError) -> _Arrange:
    def arrange(world: _World, monkeypatch: pytest.MonkeyPatch) -> str:
        full = url.replace("{base}", world.base)
        world.fake.answers[full] = answer
        return f"GET {full}"

    return arrange


def _bad_run(url: str, drop: str = "", **changes: Any) -> _Arrange:
    def arrange(world: _World, monkeypatch: pytest.MonkeyPatch) -> str:
        run = world.body(url)["workflow_runs"][0]
        run.update(changes)
        run.pop(drop, None)
        return f"GET {url}"

    return arrange


def _token(token: str, cause: str, repo: Answer | None = None) -> _Arrange:
    def arrange(world: _World, monkeypatch: pytest.MonkeyPatch) -> str:
        monkeypatch.setenv("GH_TOKEN", token)
        if repo is not None:
            world.fake.answers[_G] = repo
        else:
            world.fake.answers.clear()  # A request would fail with another message.
        return cause

    return arrange


def _scopes(scopes: str | None) -> _Arrange:
    headers = {} if scopes is None else {"X-OAuth-Scopes": scopes}
    return _token(
        "ghp_test", "draft releases", Answer({"permissions": {"push": True}}, 200, headers)
    )


def _endless_pulls(world: _World, monkeypatch: pytest.MonkeyPatch) -> str:
    page = [_pull(1, "codex/a")] * 100
    for number in range(1, 11):
        url = _PULLS.replace("&page=1", f"&page={number}")
        world.fake.answers[url] = Answer(page, headers=_NEXT)
    return f"GET {url}: listing is longer than 1000 items"


def _not_a_repository(world: _World, monkeypatch: pytest.MonkeyPatch) -> str:
    (world.repo / ".git").rename(world.repo.parent / "moved.git")
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(world.repo.parent))
    return "rev-parse --show-toplevel"


def _junk_index(world: _World, monkeypatch: pytest.MonkeyPatch) -> str:
    (world.repo / ".git/index").write_bytes(b"junk")
    return "status --porcelain"


def _subdirectory(world: _World, monkeypatch: pytest.MonkeyPatch) -> str:
    return "is not the top of a Git checkout"  # The test passes ``changelog.d`` as --repo.


def _no_token(world: _World, monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.delenv("GH_TOKEN")
    return "needs GH_TOKEN or GITHUB_TOKEN"


def _manifest_error(status: int, code: str, message: str, final: str | None = None) -> _Arrange:
    body = {"errors": [{"code": code, "message": message}]}
    return _answering(_MANIFEST, Answer(body, status, final_url=final))


_UNREADABLE: dict[str, _Arrange] = {
    **{f"502 {url}": _answering(url, Answer({}, status=502)) for url in json.loads(_RECORDED)},
    "not json": _answering(_G, Answer(b"not json")),
    "deeply nested": _answering(_PYPI, Answer(b"[" * 100_000 + b"]" * 100_000)),
    "connection": _answering(_MAIN, urllib.error.URLError("refused")),
    "redirected": _answering(_RELEASES, Answer([], final_url="https://api.github.com/moved")),
    "main is a tag": _answering(_MAIN, Answer({"object": {"type": "tag", "sha": "a" * 40}})),
    "main sha": _answering(_MAIN, Answer({"object": {"type": "commit", "sha": "abc"}})),
    "issue number": _answering(_ISSUES, Answer([{"number": "7"}])),
    "issue pull_request": _answering(_ISSUES, Answer([{"number": 7, "pull_request": None}])),
    "pull labels": _answering(_PULLS, Answer([{**_pull(1, "a"), "labels": "release"}])),
    "endless listing": _endless_pulls,
    "short page": _answering(_RELEASES, Answer([{"tag_name": "v1"}] * 50, headers=_NEXT)),
    "releases object": _answering(_RELEASES, Answer({})),
    "release tag_name": _answering(_RELEASES, Answer([{"tag_name": None}])),
    "head_sha": _bad_run(_PUSH, head_sha="abc"),
    "run event": _bad_run(_CONTENT_PUSH, event="pull_request_target"),
    "run branch": _bad_run(_PUSH, head_branch="feature"),
    "run path": _bad_run(_PUSH, path=".github/workflows/other.yml"),
    "run status": _bad_run(_PUSH, status="unknown"),
    "run without status": _bad_run(_PUSH, drop="status"),
    "run without conclusion": _bad_run(_SCHEDULED, drop="conclusion"),
    "run time": _bad_run(_SCHEDULED, run_started_at="2026-11-30T10:00:00"),
    "run created_at": _bad_run(_CONTENT_DISPATCH, created_at="soon"),
    "run id": _bad_run(_CONTENT_DISPATCH, id="14"),
    "no workflow_runs": _answering(_PUSH, Answer({})),
    "workflow_runs object": _answering(_PUSH, Answer({"workflow_runs": {}})),
    "compare status": _answering(
        f"{_G}/compare/{_EARLIER}...{{base}}?per_page=1", Answer({"status": "unknown"})
    ),
    "refs object": _answering(_REFS, Answer({"ref": "refs/tags/v1.2.10"})),
    "ref item": _answering(_REFS, Answer([{}])),
    "pypi versions": _answering(_PYPI, Answer({})),
    "pypi version item": _answering(_PYPI, Answer({"versions": [1]})),
    "registry token": _answering(_TOKEN_URL, Answer({})),
    "registry token line break": _answering(_TOKEN_URL, Answer({"token": "a\nb"})),
    "manifest name": _manifest_error(404, "NAME_UNKNOWN", "repository name not known"),
    "manifest accept": _manifest_error(
        404, "MANIFEST_UNKNOWN", "OCI index found, but Accept header does not support OCI indexes"
    ),
    "manifest 401": _manifest_error(401, "UNAUTHORIZED", "authentication required"),
    "manifest two errors": _answering(
        _MANIFEST,
        Answer({"errors": [{"code": "MANIFEST_UNKNOWN", "message": "manifest unknown"}] * 2}, 404),
    ),
    "manifest redirected": _manifest_error(
        404, "MANIFEST_UNKNOWN", "manifest unknown", "https://ghcr.io/moved"
    ),
    "push false": _token("ghs_x", "draft releases", Answer({"permissions": {"push": False}})),
    "no permissions": _token("ghs_x", "draft releases", Answer({})),
    "scope read": _scopes("read:org"),
    "scope partial": _scopes("repo:status, admin:repo_hook"),
    "no scopes": _scopes(None),
    "fine-grained token": _token("github_pat_x", "draft releases"),
    "app user token": _token("ghu_x", "draft releases"),
    "padded token": _token("ghs_x\n", "draft releases"),
    "no token": _no_token,
    "not a repository": _not_a_repository,
    "junk index": _junk_index,
    "subdirectory": _subdirectory,
}


@pytest.mark.parametrize("case", list(_UNREADABLE))
def test_gather_fails_on_an_answer_it_cannot_read(
    world: _World, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    script = _script()
    cause = _UNREADABLE[case](world, monkeypatch)

    repo = world.repo / "changelog.d" if case == "subdirectory" else world.repo
    with pytest.raises(script.EvidenceError) as raised:
        script.gather(repo, "schedule", "", world.fake)

    assert cause in str(raised.value)


def test_gather_fails_on_a_malformed_fragment(world: _World) -> None:
    script = _script()
    base = commit_files(world.repo, {"changelog.d/14.odd.md": "- Odd.\n"})
    world.fake.answers.update(_answers(base))

    with pytest.raises(script.release_changelog.ChangelogError, match=r"14\.odd\.md"):
        world.gather()
