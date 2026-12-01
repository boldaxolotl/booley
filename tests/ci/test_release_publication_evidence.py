"""Gathering the release publication evidence record.

Nothing here touches the network or starts a process.
``fixtures/release_publication_evidence/recorded.json`` holds trimmed answers in the
shapes the live services gave for v0.5.1, renamed to 1.2.10; the archive beside it
holds a stand-in ``bwave`` member.
"""

from __future__ import annotations

import functools
import gzip
import importlib
import io
import json
import subprocess
import sys
import tarfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from tests.ci.https_opener_fake import Answer, HttpsOpenerFake
from tests.command_runner_fake import CannedRunner

sys.path.insert(0, str(Path(__file__).parents[2] / ".github/scripts"))

_FIXTURES = Path(__file__).parent / "fixtures/release_publication_evidence"
_G = "https://api.github.com/repos/boldaxolotl/booley"
_COMMIT = "a" * 40
_BWAVE = "bwave-v1.2.10-linux-x86_64.tar.gz"
_DOWNLOADS = "https://github.com/boldaxolotl/booley/releases/download/v1.2.10"
_ARCHIVE = f"{_DOWNLOADS}/{_BWAVE}"
_SUMS = f"{_DOWNLOADS}/SHA256SUMS"
_RAW = f"https://raw.githubusercontent.com/boldaxolotl/booley/{_COMMIT}"
_REF = f"{_G}/git/ref/tags/v1.2.10"
_TAG = f"{_G}/git/tags/{'f' * 40}"
_PUBLISH = f"{_G}/actions/workflows/publish.yml/runs?branch=v1.2.10&event=push&per_page=1"
_DOCKER = f"{_G}/actions/workflows/docker-publish.yml/runs?branch=v1.2.10&event=push&per_page=1"
_JOBS = f"{_G}/actions/runs/22/jobs?filter=latest&per_page=100"
_RELEASES = f"{_G}/releases?per_page=100&page=1"
_PYPI = "https://pypi.org/simple/booley-rtl/"
_MANIFEST = "https://ghcr.io/v2/boldaxolotl/booley-sandbox/manifests/1.2.10"
_RISCV = "https://ghcr.io/v2/boldaxolotl/booley-sandbox-riscv/manifests/1.2.10"
_ENTRY = "\n### Bug fixes\n\n- Fixed the tagged thing.\n\n"
_UNKNOWN = Answer({"errors": [{"code": "MANIFEST_UNKNOWN", "message": "manifest unknown"}]}, 404)

Change = Callable[[dict[str, Any]], object]


@functools.cache
def _script(name: str = "release_publication_evidence") -> Any:
    """Load the script on first use so a missing script fails the test body (red evidence)."""
    return importlib.import_module(name)


def _answers() -> dict[str, Any]:
    recorded = json.loads((_FIXTURES / "recorded.json").read_text(encoding="utf-8"))
    answers = {url: Answer(**entry) for url, entry in recorded.items()}
    for url in (f"{_RAW}/CHANGELOG.md", f"{_RAW}/VERSION", _SUMS):
        answers[url] = Answer(answers[url].body.encode())
    answers[_ARCHIVE] = Answer((_FIXTURES / _BWAVE).read_bytes())
    return answers


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> HttpsOpenerFake:
    monkeypatch.setenv("GH_TOKEN", "ghs_test")
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    return HttpsOpenerFake(_answers())


def _runner(**kwargs: Any) -> CannedRunner:
    return CannedRunner(stdout="bwave 1.2.10\n", **kwargs)


def _gather(fake: HttpsOpenerFake, runner: CannedRunner | None = None) -> dict[str, Any]:
    return _script().gather("1.2.10", fake, runner or _runner())


def _release(answers: dict[str, Any]) -> dict[str, Any]:
    [release] = [item for item in answers[_RELEASES].body if item["tag_name"] == "v1.2.10"]
    return release


def _without_asset(name: str) -> Change:
    def change(answers: dict[str, Any]) -> None:
        release = _release(answers)
        release["assets"] = [item for item in release["assets"] if item["name"] != name]

    return change


def _answer(url: str, answer: Answer | OSError) -> Change:
    return lambda answers: answers.update({url: answer})


def test_gather_records_a_complete_release(
    fake: HttpsOpenerFake, capsys: pytest.CaptureFixture[str]
) -> None:
    _script()
    release = _script("release")
    runner = _runner()
    command = ["gather-publication-evidence", "--target", "1.2.10"]

    assert release.main(command, opener=fake, run=runner) == 0

    record = json.loads(capsys.readouterr().out)
    run = {"conclusion": "success", "started_at": "2026-11-30T10:00:00Z", "commit": _COMMIT}
    digest = record["checksum_file"].split()[0]
    assert record == {
        "version": "1.2.10",
        "tag_commit": _COMMIT,
        "publish_run": run,
        "docker_publish_run": run,
        "demo_smoke_job": {"conclusion": "success"},
        "pypi_release": True,
        "github_release": {
            "body": _ENTRY,
            "assets": [
                "SHA256SUMS",
                "THIRD_PARTY_NOTICES.md",
                "booley_rtl-1.2.10-py3-none-any.whl",
                "booley_rtl-1.2.10.tar.gz",
                _BWAVE,
            ],
        },
        "changelog_entry": _ENTRY,
        "checksum_file": f"{digest}  {_BWAVE}\n",
        "bwave_archive": {"sha256": digest, "reported_version": "bwave 1.2.10"},
        "sandbox_image": True,
        "sandbox_riscv_image": True,
    }
    assert _script("release_publication").verify(record, "1.2.10").passed
    assert {request.method for request in fake.requests} == {"GET"}
    for request in fake.requests:
        authorization = request.headers.get("Authorization")
        if request.url.startswith(_G):
            assert authorization == "Bearer ghs_test"
        else:
            assert authorization in (None, "Bearer registry-token")
    [argv], [options] = runner.calls, runner.options
    assert (Path(argv[0]).name, argv[1:]) == ("bwave", ["--version"])
    assert options == {"env": {}, "cwd": Path(argv[0]).parent}
    assert not Path(argv[0]).exists()


_NOT_UTF8 = b"\xff  " + _BWAVE.encode() + b"\n"
_ABSENT: dict[str, tuple[Change, str, object]] = {
    "publish-run": (_answer(_PUBLISH, Answer({"workflow_runs": []})), "publish_run", None),
    "docker-run": (_answer(_DOCKER, Answer({"workflow_runs": []})), "demo_smoke_job", None),
    "demo-job": (_answer(_JOBS, Answer({"jobs": []})), "demo_smoke_job", None),
    "unfinished-job": (
        _answer(_JOBS, Answer({"jobs": [{"name": "PicoRV32 demo flows", "conclusion": None}]})),
        "demo_smoke_job",
        {"conclusion": None},
    ),
    "pypi": (_answer(_PYPI, Answer({"versions": ["1.2.9"]})), "pypi_release", False),
    "release": (_answer(_RELEASES, Answer([])), "github_release", None),
    "draft": (lambda a: _release(a).update(draft=True), "github_release", None),
    "null-body": (
        lambda a: _release(a).update(body=None, assets=[]),
        "github_release",
        {"body": "", "assets": []},
    ),
    "starter-asset": (
        lambda a: _release(a).update(assets=[{"name": "SHA256SUMS", "state": "starter"}]),
        "github_release",
        {"body": _ENTRY, "assets": []},
    ),
    "not-utf8-sums": (_answer(_SUMS, Answer(_NOT_UTF8)), "checksum_file", f"�  {_BWAVE}\n"),
    "sums": (_without_asset("SHA256SUMS"), "checksum_file", None),
    "archive": (_without_asset(_BWAVE), "bwave_archive", None),
    "standard-image": (_answer(_MANIFEST, _UNKNOWN), "sandbox_image", False),
    "riscv-image": (_answer(_RISCV, _UNKNOWN), "sandbox_riscv_image", False),
}


@pytest.mark.parametrize("case", _ABSENT)
def test_gather_records_each_absent_surface(fake: HttpsOpenerFake, case: str) -> None:
    change, key, expected = _ABSENT[case]
    change(fake.answers)

    record = _gather(fake)

    assert record[key] == expected
    assert not _script("release_publication").verify(record, "1.2.10").passed


def _tar_gz(name: str, kind: bytes = tarfile.REGTYPE) -> bytes:
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w:gz") as tar:
        info = tarfile.TarInfo(name)
        info.type, info.linkname = kind, "/bin/true" if kind == tarfile.SYMTYPE else ""
        info.size = 4096 if kind == tarfile.REGTYPE else 0
        tar.addfile(info, io.BytesIO(bytes(info.size)))
    return raw.getvalue()


@pytest.mark.parametrize(
    ("archive", "runner", "calls"),
    [
        (None, {"returncode": 1}, 1),
        (None, {"raises": OSError("exec format error")}, 1),
        (None, {"raises": subprocess.TimeoutExpired("bwave", 60)}, 1),
        (b"not gzip", {}, 0),
        (gzip.compress(gzip.decompress(_tar_gz("bwave"))[:1024]), {}, 0),
        (_tar_gz("other"), {}, 0),
        (_tar_gz("bwave", tarfile.SYMTYPE), {}, 0),
    ],
    ids=["exit-1", "os-error", "timeout", "not-gzip", "truncated", "no-member", "symlink"],
)
def test_gather_records_what_the_archive_reports(
    fake: HttpsOpenerFake, archive: bytes | None, runner: dict[str, Any], calls: int
) -> None:
    if archive is not None:
        fake.answers[_ARCHIVE] = Answer(archive)
    canned = _runner(**runner)

    record = _gather(fake, canned)

    assert record["bwave_archive"]["reported_version"] is None
    assert len(canned.calls) == calls


_URLS = (
    *(_REF, _TAG, f"{_RAW}/CHANGELOG.md", f"{_RAW}/VERSION", _PUBLISH, _DOCKER, _JOBS),
    *(_RELEASES, _SUMS, _ARCHIVE, _PYPI, _MANIFEST, _RISCV),
)
_UNREADABLE: dict[str, tuple[str, Answer]] = {
    "no-tag": (_REF, Answer({"message": "Not Found"}, 404)),
    "tag-of-a-tag": (_TAG, Answer({"object": {"type": "tag", "sha": "c" * 40}})),
    **{f"502-{number}": (url, Answer({}, 502)) for number, url in enumerate(_URLS)},
    "redirected-api": (_PYPI, Answer({"versions": []}, final_url="https://example.invalid/")),
    "malformed-run": (_PUBLISH, Answer({"workflow_runs": [{}]})),
    "malformed-jobs": (_JOBS, Answer({"jobs": [{"name": 3}]})),
    "paged-jobs": (_JOBS, Answer({"jobs": []}, headers={"Link": '<next>; rel="next"'})),
    "malformed-asset": (_RELEASES, Answer([{"tag_name": "v1.2.10", "draft": False}])),
}


@pytest.mark.parametrize("case", _UNREADABLE)
def test_gather_fails_on_an_answer_it_cannot_read(fake: HttpsOpenerFake, case: str) -> None:
    script = _script()
    url, fake.answers[url] = _UNREADABLE[case]

    with pytest.raises(script.EvidenceError) as raised:
        _gather(fake)

    assert str(raised.value).startswith(f"GET {url}: ")


def test_gather_fails_without_a_token_or_a_tagged_entry(
    fake: HttpsOpenerFake, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = _script()
    fake.answers[f"{_RAW}/CHANGELOG.md"] = Answer(b"# Changelog\n\n## Unreleased\n")
    with pytest.raises(_script("release_changelog").ChangelogError, match=r"1\.2\.10"):
        _gather(fake)

    monkeypatch.delenv("GH_TOKEN")
    for token in ("", "two words"):
        monkeypatch.setenv("GITHUB_TOKEN", token)
        with pytest.raises(script.EvidenceError, match="GH_TOKEN or GITHUB_TOKEN"):
            _gather(fake)


def test_gather_publication_cli_reports_an_unreadable_answer(
    fake: HttpsOpenerFake, capsys: pytest.CaptureFixture[str]
) -> None:
    release = _script("release")
    fake.answers[_REF] = Answer({"message": "Not Found"}, 404)

    assert release.main(["gather-publication-evidence", "--target", "1.2.10"], opener=fake) == 2

    output = capsys.readouterr()
    assert output.out == ""
    assert f"GET {_REF}: HTTP 404" in output.err


def test_gather_reads_a_lightweight_tag(fake: HttpsOpenerFake) -> None:
    fake.answers[_REF] = Answer({"object": {"type": "commit", "sha": _COMMIT}})

    assert _gather(fake)["tag_commit"] == _COMMIT
    assert _TAG not in [request.url for request in fake.requests]


def test_gather_falls_back_to_github_token(
    fake: HttpsOpenerFake, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("GH_TOKEN")
    monkeypatch.setenv("GITHUB_TOKEN", "ghs_other")

    _gather(fake)

    [request] = [item for item in fake.requests if item.url == _REF]
    assert request.headers["Authorization"] == "Bearer ghs_other"


def test_gather_follows_a_download_redirect_without_the_token(fake: HttpsOpenerFake) -> None:
    archive = (_FIXTURES / _BWAVE).read_bytes()
    fake.answers[_ARCHIVE] = Answer(archive, final_url="https://objects.example.invalid/a")

    assert _gather(fake)["bwave_archive"]["reported_version"] == "bwave 1.2.10"

    [request] = [item for item in fake.requests if item.url == _ARCHIVE]
    assert "Authorization" not in request.headers
