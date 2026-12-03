"""Contracts for the generator of the Linux shard timing model."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from tests.subprocess_budget import SUBPROCESS_TIMEOUT_S

_SCRIPT = Path(__file__).parents[2] / ".github/scripts/ci_linux_timing_model.py"


def _write_run(root: Path, shards: list[dict[str, float]]) -> Path:
    for index, tests in enumerate(shards):
        path = root / f"shard-linux-3.11-{index}" / "test-timings.json"
        path.parent.mkdir(parents=True)
        path.write_bytes(json.dumps({"schema": 1, "tests": tests}).encode())
    return root


def _generate(output: Path, *runs: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(_SCRIPT), "--output", str(output), *map(str, runs)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=SUBPROCESS_TIMEOUT_S,
        check=False,
    )


def test_model_keeps_median_call_times_above_the_default(tmp_path: Path) -> None:
    runs = [
        _write_run(tmp_path / "a", [{"t::odd": 1.5}, {"t::at": 1.0}, {"t::even": 2.0}]),
        _write_run(tmp_path / "b", [{"t::odd": 9.0}, {"t::near": 1.0004}, {"t::even": 3.0}]),
        _write_run(tmp_path / "c", [{"t::fast": 0.2}, {}, {"t::odd": 3.0}]),
    ]
    output = tmp_path / "model.json"
    output.write_bytes(b'{"schema": 1, "tests": {"tests/gone.py::test_gone": 5.0}}')

    result = _generate(output, *runs)

    assert result.returncode == 0, result.stderr
    first = output.read_bytes()
    assert json.loads(first) == {
        "default_seconds": 1.0,
        "schema": 1,
        "tests": {"t::even": 2.5, "t::odd": 3.0},
    }
    assert _generate(output, *reversed(runs)).returncode == 0
    assert output.read_bytes() == first


@pytest.mark.parametrize(
    "content",
    [
        pytest.param(None, id="missing"),
        pytest.param(b"{", id="invalid-json"),
        pytest.param(b"\xff", id="not-utf-8"),
        pytest.param(b'{"schema": 2, "tests": {}}', id="unknown-schema"),
        pytest.param(b'{"schema": 1, "tests": []}', id="tests-not-object"),
        pytest.param(b'{"schema": 1, "tests": {"": 2.0}}', id="empty-test-id"),
        pytest.param(b'{"schema": 1, "tests": {"t": -1}}', id="negative"),
        pytest.param(b'{"schema": 1, "tests": {"t": NaN}}', id="nan"),
        pytest.param(b'{"schema": 1, "tests": {"t": true}}', id="boolean"),
    ],
)
def test_model_refuses_bad_timing_artifact(tmp_path: Path, content: bytes | None) -> None:
    run = _write_run(tmp_path / "run", [{"t::a": 2.0}, {"t::b": 2.0}, {"t::c": 2.0}])
    bad = run / "shard-linux-3.11-2" / "test-timings.json"
    if content is None:
        bad.unlink()
    else:
        bad.write_bytes(content)
    output = tmp_path / "model.json"
    output.write_bytes(b"unchanged")

    result = _generate(output, run)

    assert result.returncode == 2, result.stderr
    assert f"error: {bad}: " in result.stderr
    assert output.read_bytes() == b"unchanged"
