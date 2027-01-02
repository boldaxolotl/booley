"""The flake-stress plugin stops repetitions at its deadline without hiding a failure."""

from __future__ import annotations

import os
import signal
import subprocess
from pathlib import Path
from xml.etree import ElementTree

import pytest
from tests.subprocess_budget import run_nested_pytest
from tests.time_budget import scaled

_SCRIPTS = Path(__file__).parents[2] / ".github/scripts"
# The clock counts started tests, so the deadline falls after a chosen number of them.
_CONFTEST = """\
import os, pathlib
import ci_flake_stress_cutoff

RUNS = pathlib.Path(os.environ["CASE_DIR"]) / "runs"
LATE = RUNS.parent / "late"
ci_flake_stress_cutoff.now = lambda: len(list(RUNS.iterdir())) + 1000 * LATE.exists()
"""
_TESTS = """\
import os, pathlib, threading, time
import pytest

RUNS = pathlib.Path(os.environ["CASE_DIR"]) / "runs"
BREAK = os.environ["CASE_BREAK"]

@pytest.fixture(scope="module")
def shared():
    yield
    assert BREAK != "teardown"
    if BREAK == "teardown-hang":
        threading.Event().wait()

@pytest.fixture(autouse=True)
def own():
    yield
    if BREAK == "finalizer":
        (RUNS.parent / "late").touch()

@pytest.mark.parametrize("n", ["a", "b", "c", "d"])
def test_case(shared, request, n):
    (RUNS / f"{n}.{os.environ['PYTEST_XDIST_WORKER']}.{request.node.name}").touch()
    assert BREAK != "call" or n != "a"
    if BREAK == "stall" and request.node.name == "test_case[a-1-10]":
        while len(list(RUNS.iterdir())) < 11:  # bounded by the test's --timeout
            time.sleep(0.01)
"""


def _run(
    tmp_path: Path, deadline: int, broken: str
) -> tuple[subprocess.CompletedProcess[str], list[list[str]], str]:
    """Run the nested suite; return its result, the started runs and the step summary."""
    (tmp_path / "runs").mkdir()
    (tmp_path / "pytest.ini").write_bytes(b"[pytest]\n")
    (tmp_path / "conftest.py").write_bytes(_CONFTEST.encode())
    (tmp_path / "test_case.py").write_bytes(_TESTS.encode())
    summary = tmp_path / "summary.md"
    env = {name: value for name, value in os.environ.items() if not name.startswith("PYTEST_")}
    env.update(
        CASE_DIR=str(tmp_path),
        CASE_BREAK=broken,
        PYTHONPATH=str(_SCRIPTS),
        GITHUB_STEP_SUMMARY=str(summary),
    )
    arguments = [".", "-q", "-n", "2", "--dist=load", "--count=10", f"--timeout={scaled(5):g}"]
    arguments += ["--repeat-scope=session", "-p", "no:cacheprovider"]
    arguments += ["-p", "ci_flake_stress_cutoff", f"--stress-deadline={deadline}"]
    arguments += ["--junitxml=junit.xml", "--basetemp", str(tmp_path / "base")]

    result = run_nested_pytest(arguments, cwd=tmp_path, env=env)

    runs = [path.name.split(".") for path in (tmp_path / "runs").iterdir()]
    text = summary.read_text(encoding="utf-8") if summary.exists() else ""
    return result, runs, text


@pytest.mark.parametrize(
    ("deadline", "broken", "code"),
    [
        pytest.param(1000, "", 0, id="all-repetitions-run"),
        pytest.param(24, "", 0, id="curtailed"),
        pytest.param(0, "", 1, id="deadline-passed-before-the-first-test"),
        pytest.param(24, "call", 1, id="curtailed-with-a-failed-test"),
        pytest.param(24, "teardown", 1, id="curtailed-with-a-failed-fixture-teardown"),
        pytest.param(
            24,
            "teardown-hang",
            1,
            id="curtailed-with-a-hung-fixture-teardown",
            # Without SIGALRM a timeout kills the worker, which adds crash reports.
            marks=pytest.mark.skipif(not hasattr(signal, "SIGALRM"), reason="needs SIGALRM"),
        ),
        pytest.param(11, "stall", 1, id="one-test-below-the-minimum"),
    ],
)
def test_cutoff(tmp_path: Path, deadline: int, broken: str, code: int) -> None:
    result, runs, text = _run(tmp_path, deadline, broken)

    assert result.returncode == code, result.stdout + result.stderr
    suite = ElementTree.parse(tmp_path / "junit.xml").getroot().find("testsuite")
    assert suite is not None
    assert suite.get("tests") == str(len(runs))
    if deadline == 1000:
        assert (len(runs), text) == (40, "")
        return
    assert deadline <= len(runs) < deadline + 2
    assert f"after {len(runs)} of 40 test runs" in text
    assert ("1 test(s) fewer than 3 times" in text) == (deadline == 11)
    if deadline == 24:  # repetitions that ran still interleave across both workers
        assert all(len({worker for n, worker, _ in runs if n == case}) == 2 for case in "abcd")


def test_cutoff_sees_the_deadline_pass_during_a_test_teardown(tmp_path: Path) -> None:
    result, runs, text = _run(tmp_path, 500, "finalizer")

    assert result.returncode == 1, result.stdout + result.stderr
    workers = [worker for _, worker, _ in runs]
    assert workers and len(workers) == len(set(workers)), "a worker started a second test"
    assert f"after {len(runs)} of 40 test runs" in text
