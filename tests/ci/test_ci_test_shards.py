"""Contracts for deterministic CI test sharding."""

from __future__ import annotations

import concurrent.futures
import functools
import json
import os
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).parents[2]
sys.path.insert(0, str(_ROOT / ".github/scripts"))

from ci_changes import DEFAULT_WINDOWS_SHARD_COUNT, build_test_matrix
from ci_test_shards import ShardError, main, nodeid_digest, verify_manifests, write_manifest
from tests.subprocess_budget import run_nested_pytest

_DIGEST = "a" * 64


def _write_group(tmp_path: Path, shards: tuple[tuple[str, ...], ...]) -> list[Path]:
    eligible = [nodeid for shard in shards for nodeid in shard]
    paths = []
    for index, selected in enumerate(shards, start=1):
        path = tmp_path / str(index) / "shard-manifest.json"
        write_manifest(
            path,
            shard_index=index,
            shard_count=len(shards),
            eligible=eligible,
            selected=list(selected),
            durations_sha256=_DIGEST,
        )
        paths.append(path)
    return paths


def test_manifest_verifier_proves_exact_union(tmp_path: Path) -> None:
    paths = _write_group(tmp_path, (("test::a", "test::c"), ("test::b",)))

    assert verify_manifests(paths, shard_count=2) == 3


def test_manifest_verifier_accepts_shards_without_durations(tmp_path: Path) -> None:
    paths = _write_group(tmp_path, (("test::a",), ("test::b",)))
    for path in paths:
        _edit_manifest(path, durations_sha256=None)

    assert verify_manifests(paths, shard_count=2) == 2


def _edit_manifest(path: Path, **fields: object) -> None:
    payload = json.loads(path.read_text(encoding="utf-8"))
    path.write_bytes(json.dumps(payload | fields).encode())


@pytest.mark.parametrize(
    ("index", "fields", "message"),
    [
        pytest.param(1, {"selected": ["test::a"]}, "more than once", id="duplicated"),
        pytest.param(None, {}, r"indexes 1\.\.2", id="missing-shard"),
        pytest.param(1, {"selected": []}, "union mismatch", id="omitted"),
        pytest.param(
            1,
            {"expected_sha256": nodeid_digest(["test::other"])},
            "eligible node-ID set",
            id="different-collection",
        ),
        pytest.param(
            1, {"durations_sha256": "b" * 64}, "different durations", id="different-durations"
        ),
        pytest.param(1, {"durations_sha256": None}, "different durations", id="one-without"),
        pytest.param(0, {"selected": "test::a"}, "selected must be a list", id="not-a-list"),
        pytest.param(0, {"selected": ["test::a", 3]}, "selected must be a list", id="not-ids"),
        pytest.param(0, {"expected_count": True}, "expected_count must be", id="count-bool"),
        pytest.param(0, {"expected_sha256": "not-a-digest"}, "lowercase SHA-256", id="digest"),
        pytest.param(0, {"durations_sha256": "x"}, "lowercase SHA-256", id="durations-digest"),
        pytest.param(1, {"expected_count": 1}, "expected test count", id="count-differs"),
        pytest.param(1, {"shard_count": 3}, "about shard count", id="shard-count"),
        pytest.param(1, {"shard_index": 0}, "shard_index must be", id="zero-index"),
    ],
)
def test_manifest_verifier_rejects(
    tmp_path: Path, index: int | None, fields: dict[str, object], message: str
) -> None:
    paths = _write_group(tmp_path, (("test::a",), ("test::b",)))
    if index is None:
        paths = paths[:1]  # the second shard's manifest is missing
    else:
        _edit_manifest(paths[index], **fields)

    with pytest.raises(ShardError, match=message):
        verify_manifests(paths, shard_count=2)


def _standalone_pytest_environment() -> dict[str, str]:
    """Drop the outer run's variables: a nested pytest would delete this xdist worker's temp."""
    environment = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST_")}
    return environment | {"PYTHONPATH": str(_ROOT / ".github/scripts")}


def _collect_windows_shard(entry: dict[str, object], manifest: Path, durations: Path) -> None:
    """Collect one Windows shard leg over a registered and an unregistered module."""
    result = run_nested_pytest(
        [
            *("--collect-only", "-q", "-p", "no:cacheprovider", "-p", "ci_shard_manifest"),
            *("-m", str(entry["mark_expression"])),
            *("tests/runtime/test_pid.py", "tests/harness/test_cheatsheet.py"),
            *("--splits", str(entry["shard_count"])),
            *("--group", str(entry["shard_index"])),
            *("--splitting-algorithm", "least_duration"),
            *("--durations-path", str(durations)),
            *("--ci-shard-manifest", str(manifest)),
        ],
        cwd=_ROOT,
        env=_standalone_pytest_environment(),
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_windows_shard_group_runs_exactly_the_registered_modules(tmp_path: Path) -> None:
    include = build_test_matrix(DEFAULT_WINDOWS_SHARD_COUNT)["include"]
    entries = [e for e in include if e["os"] == "windows-latest" and e["mode"] == "shard"]
    paths = [tmp_path / str(index) / "shard-manifest.json" for index in range(len(entries))]
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        futures = [
            pool.submit(_collect_windows_shard, entry, path, tmp_path / "no-durations.json")
            for entry, path in zip(entries, paths, strict=True)
        ]
        for fut in futures:
            fut.result()
    verify = functools.partial(verify_manifests, paths, shard_count=DEFAULT_WINDOWS_SHARD_COUNT)
    selected = [json.loads(path.read_text(encoding="utf-8"))["selected"] for path in paths]
    nodeids = [nodeid for shard in selected for nodeid in shard]

    assert verify() == len(nodeids)
    assert {nodeid.split("::")[0] for nodeid in nodeids} == {"tests/runtime/test_pid.py"}
    _edit_manifest(paths[0], selected=selected[0][1:])
    with pytest.raises(ShardError, match="union mismatch"):
        verify()
    _edit_manifest(paths[0], selected=[*selected[0], selected[1][0]])
    with pytest.raises(ShardError, match="more than once"):
        verify()


@pytest.mark.parametrize(
    ("argv", "code", "output"),
    [
        (["--shard-count", "2"], 0, "Verified 2 eligible tests exactly once across 2 shards"),
        (["--shard-count", "3"], 2, "indexes 1..3"),
    ],
)
def test_verifier_command_reports_the_proof(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
    code: int,
    output: str,
) -> None:
    _write_group(tmp_path, (("test::a",), ("test::b",)))
    monkeypatch.setattr(sys, "argv", ["ci_test_shards.py", "--root", str(tmp_path), *argv])

    assert main() == code
    captured = capsys.readouterr()
    assert output in captured.out + captured.err
