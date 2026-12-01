"""The verdict on a recorded release publication evidence record."""

from __future__ import annotations

import functools
import importlib
import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).parents[2] / ".github/scripts"))

_COMMIT = "a" * 40
_DIGEST = "d" * 64
_WHEEL = "booley_rtl-1.2.10-py3-none-any.whl"
_SDIST = "booley_rtl-1.2.10.tar.gz"
_BWAVE = "bwave-v1.2.10-linux-x86_64.tar.gz"
_ASSETS = [_WHEEL, _SDIST, _BWAVE, "SHA256SUMS", "THIRD_PARTY_NOTICES.md"]
_ENTRY = "### Bug fixes\n\n- Fixed a thing.\n\n"
_STANDARD = "Sandbox Image ghcr.io/boldaxolotl/booley-sandbox:1.2.10"
_RISCV = "Sandbox Image ghcr.io/boldaxolotl/booley-sandbox-riscv:1.2.10"

Change = Callable[[dict[str, Any]], object]


@functools.cache
def _script(name: str = "release_publication") -> Any:
    """Load the script on first use so a missing script fails the test body (red evidence)."""
    return importlib.import_module(name)


def _record() -> dict[str, Any]:
    run = {"conclusion": "success", "started_at": "2026-11-30T10:00:00Z", "commit": _COMMIT}
    return {
        "version": "1.2.10",
        "tag_commit": _COMMIT,
        "publish_run": dict(run),
        "docker_publish_run": dict(run),
        "demo_smoke_job": {"conclusion": "success"},
        "pypi_release": True,
        "github_release": {"body": _ENTRY, "assets": list(_ASSETS)},
        "changelog_entry": _ENTRY,
        "checksum_file": f"{_DIGEST}  {_BWAVE}\n",
        "bwave_archive": {"sha256": _DIGEST, "reported_version": "bwave 1.2.10"},
        "sandbox_image": True,
        "sandbox_riscv_image": True,
    }


def _lines(record: dict[str, Any]) -> list[str]:
    return _script().verify(record, "1.2.10").lines()


def _set(path: str, value: object) -> Change:
    def change(record: dict[str, Any]) -> None:
        *parents, key = path.split("/")
        for parent in parents:
            record = record[parent]
        record[key] = value

    return change


def _drop_asset(name: str) -> Change:
    return lambda record: record["github_release"]["assets"].remove(name)


def test_verify_passes_on_a_complete_release() -> None:
    published = [
        "PyPI release booley-rtl 1.2.10",
        "GitHub Release v1.2.10",
        *(f"GitHub Release asset {name}" for name in _ASSETS),
        _STANDARD,
        _RISCV,
    ]

    assert _lines(_record()) == [
        "verdict=pass",
        "version=1.2.10",
        f"published={', '.join(published)}",
        "reason=every surface of 1.2.10 is published and matches",
    ]


_PUBLISH = "Publish to PyPI run for tag v1.2.10"
_DOCKER = "Publish Docker image run for tag v1.2.10"
_FAILURES: dict[str, tuple[list[Change], str]] = {
    "publish-missing": ([_set("publish_run", None)], "no Publish to PyPI run for tag v1.2.10"),
    "publish-unfinished": ([_set("publish_run/conclusion", None)], f"{_PUBLISH} has not finished"),
    "publish-failed": (
        [_set("publish_run/conclusion", "failure")],
        f"{_PUBLISH} concluded failure",
    ),
    "publish-other-commit": (
        [_set("publish_run/commit", "b" * 40)],
        f"{_PUBLISH} ran on bbbbbbbbbbbb, not tag commit aaaaaaaaaaaa",
    ),
    "docker-missing": (
        [_set("docker_publish_run", None), _set("demo_smoke_job", None)],
        "no Publish Docker image run for tag v1.2.10",
    ),
    "docker-failed": (
        [_set("docker_publish_run/conclusion", "cancelled")],
        f"{_DOCKER} concluded cancelled",
    ),
    "docker-unfinished": (
        [_set("docker_publish_run/conclusion", None)],
        f"{_DOCKER} has not finished",
    ),
    "docker-other-commit": (
        [_set("docker_publish_run/commit", "b" * 40)],
        f"{_DOCKER} ran on bbbbbbbbbbbb, not tag commit aaaaaaaaaaaa",
    ),
    "demo-missing": (
        [_set("demo_smoke_job", None)],
        "no PicoRV32 demo flows job in the Publish Docker image run",
    ),
    "demo-failed": (
        [_set("demo_smoke_job/conclusion", "skipped")],
        "PicoRV32 demo flows job concluded skipped",
    ),
    "demo-unfinished": (
        [_set("demo_smoke_job/conclusion", None)],
        "PicoRV32 demo flows job has not finished",
    ),
    "pypi": ([_set("pypi_release", False)], "PyPI release booley-rtl 1.2.10 is missing"),
    "release": ([_set("github_release", None)], "GitHub Release v1.2.10 is missing"),
    **{
        f"asset-{name}": ([_drop_asset(name)], f"GitHub Release v1.2.10 has no asset {name}")
        for name in (_WHEEL, _SDIST, "THIRD_PARTY_NOTICES.md")
    },
    # A release without an asset has a null record field for it, as gather writes.
    "asset-bwave": (
        [_drop_asset(_BWAVE), _set("bwave_archive", None)],
        f"GitHub Release v1.2.10 has no asset {_BWAVE}",
    ),
    "asset-checksums": (
        [_drop_asset("SHA256SUMS"), _set("checksum_file", None)],
        "GitHub Release v1.2.10 has no asset SHA256SUMS",
    ),
    "checksum": (
        [_set("checksum_file", f"{'0' * 64}  {_BWAVE}\n")],
        f"B-Wave archive {_BWAVE} does not match SHA256SUMS",
    ),
    "checksum-of-other-names": (
        [
            _set(
                "checksum_file",
                f"{_DIGEST}  bwave-v1.2.9-linux-x86_64.tar.gz\n{_DIGEST}  {_BWAVE}.sig\n",
            )
        ],
        f"B-Wave archive {_BWAVE} does not match SHA256SUMS",
    ),
    "other-version": (
        [_set("bwave_archive/reported_version", "bwave 1.2.9")],
        f"B-Wave archive {_BWAVE} reports 'bwave 1.2.9', not bwave 1.2.10",
    ),
    "no-version": (
        [_set("bwave_archive/reported_version", None)],
        f"B-Wave archive {_BWAVE} reports no version",
    ),
    "injected-line": (
        [_set("bwave_archive/reported_version", "bwave 1.2.10\nverdict=pass")],
        f"B-Wave archive {_BWAVE} reports 'bwave 1.2.10\\nverdict=pass', not bwave 1.2.10",
    ),
    "listed-but-unread": (
        [_set("bwave_archive", None), _set("checksum_file", None)],
        f"B-Wave archive {_BWAVE} does not match SHA256SUMS; "
        f"B-Wave archive {_BWAVE} reports no version",
    ),
    "standard-image": ([_set("sandbox_image", False)], f"{_STANDARD} is missing"),
    "riscv-image": ([_set("sandbox_riscv_image", False)], f"{_RISCV} is missing"),
    "body": (
        [_set("github_release/body", _ENTRY.replace("a thing", "one thing"))],
        "GitHub Release v1.2.10 body differs from the changelog entry for 1.2.10",
    ),
}


@pytest.mark.parametrize("case", _FAILURES)
def test_verify_fails_naming_each_missing_or_different_item(case: str) -> None:
    changes, problem = _FAILURES[case]
    record = _record()
    for change in changes:
        change(record)

    lines = _lines(record)

    assert len(lines) == 4
    assert lines[0] == "verdict=fail"
    assert lines[3] == f"reason={problem}"


def test_verify_lists_what_was_published() -> None:
    record = {**_record(), "checksum_file": None, "bwave_archive": None}
    record["github_release"] = {"body": _ENTRY, "assets": [_WHEEL, _SDIST, "extra.txt"]}
    record["sandbox_riscv_image"] = False

    lines = _lines(record)

    assert lines[2] == (
        "published=PyPI release booley-rtl 1.2.10, GitHub Release v1.2.10, "
        f"GitHub Release asset {_WHEEL}, GitHub Release asset {_SDIST}, {_STANDARD}"
    )
    assert lines[3] == "reason=" + "; ".join(
        [
            *(f"GitHub Release v1.2.10 has no asset {name}" for name in _ASSETS[2:]),
            f"{_RISCV} is missing",
        ]
    )
    nothing = {**record, "pypi_release": False, "github_release": None, "sandbox_image": False}
    assert _lines(nothing)[2] == "published="


@pytest.mark.parametrize(
    ("body", "passed"),
    [
        (_ENTRY, True),
        (_ENTRY[:-1], True),
        (_ENTRY + "\n", True),
        (_ENTRY[:-2], False),
        (_ENTRY + "\n\n", False),
        (_ENTRY.replace("\n", "\r\n"), False),
        ("", False),
    ],
)
def test_verify_compares_the_body_up_to_the_final_newline(body: str, passed: bool) -> None:
    record = _record()
    record["github_release"]["body"] = body

    verdict = _script().verify(record, "1.2.10")

    assert verdict.passed is passed
    # A release whose body differs still exists, so it is listed as published.
    assert "GitHub Release v1.2.10" in verdict.published


def test_verify_finds_the_archive_on_any_checksum_line() -> None:
    record = _record()
    record["checksum_file"] = f"{'0' * 64}  other.tar.gz\n{_DIGEST}  {_BWAVE}\n"

    assert _script().verify(record, "1.2.10").passed


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda record: record.pop("pypi_release"), "missing field 'pypi_release'"),
        (_set("extra", 1), "unknown field 'extra'"),
        (_set("version", "1.2.9"), "gathered for 1.2.9, not 1.2.10"),
        (_set("sandbox_image", "yes"), "sandbox_image"),
        (_set("publish_run/commit", "abc"), "publish_run.commit"),
        (_set("demo_smoke_job/conclusion", "Not Done"), "demo_smoke_job.conclusion"),
        (_set("github_release/assets", "SHA256SUMS"), "github_release.assets"),
        (_set("checksum_file", 3), "checksum_file"),
        (_set("tag_commit", 5), "tag_commit"),
        (_set("docker_publish_run/commit", "abc"), "docker_publish_run.commit"),
        (_set("pypi_release", "false"), "pypi_release"),
        (_set("sandbox_riscv_image", 1), "sandbox_riscv_image"),
        (_set("github_release/body", None), "github_release.body"),
        (_set("github_release/assets", [1]), "github_release.assets"),
        (_set("changelog_entry", None), "changelog_entry"),
        (_set("bwave_archive/sha256", 3), "bwave_archive.sha256"),
        (_set("bwave_archive/reported_version", 3), "bwave_archive.reported_version"),
    ],
)
def test_verify_refuses_a_record_it_cannot_read(change: Change, message: str) -> None:
    script = _script()
    record = _record()
    change(record)

    with pytest.raises(script.PublicationError, match=message):
        script.verify(record, "1.2.10")


def test_verify_publication_cli(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _script()
    release = _script("release")
    evidence = tmp_path / "evidence.json"
    command = ["verify-publication", "--target", "1.2.10", "--evidence", str(evidence)]
    evidence.write_bytes(json.dumps({**_record(), "pypi_release": False}).encode())

    assert release.main(command) == 0
    assert capsys.readouterr().out.splitlines()[0] == "verdict=fail"

    evidence.write_bytes(json.dumps({**_record(), "version": "1.2.9"}).encode())
    assert release.main(command) == 2
    assert "gathered for 1.2.9, not 1.2.10" in capsys.readouterr().err

    evidence.write_bytes(b'{"version": "1.2.10", "version": "1.2.10"}')
    assert release.main(command) == 2
    assert "repeated key 'version'" in capsys.readouterr().err
