"""The CI plugin records pytest-rerunfailures reruns as flake-ledger hits and applies the quarantine."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from xml.etree import ElementTree

import coverage
import pytest
from tests.subprocess_budget import run_bounded_child

_ROOT = Path(__file__).parents[2]
_SCRIPTS = _ROOT / ".github/scripts"

_HEADER = """\
import os
import pathlib

import pytest

DIR = pathlib.Path(os.environ["CASE_DIR"])


def attempt(name):
    worker = os.environ.get("PYTEST_XDIST_WORKER", "serial")
    with (DIR / f"log-{worker}.txt").open("a") as log:
        log.write(f"{name}\\n")
    marker = DIR / f"{name}.seen"
    first = not marker.exists()
    marker.touch()
    return first, worker


def crash(request):
    # pytest-rerunfailures sends a test's rerun budget to the controller without an
    # acknowledgement; a read on the same connection returns only after it is stored.
    # A crash before that loses the budget, and xdist then does not rerun the test.
    request.config.failures_db.get_test_reruns(request.node.nodeid)
    os._exit(1)
"""
_FLAKY = """
class TestGroup:
    def test_flaky(self):
        assert not attempt("test_flaky")[0], "flaked"


def test_crash(request):
    if attempt("test_crash")[0]:
        crash(request)


def test_steady():
    attempt("test_steady")
"""
_TWICE = """

@pytest.mark.parametrize("n", [1, 2])
def test_broken(n):
    attempt("test_broken")
    assert False, "broken"


def test_skips_on_rerun():
    if not attempt("test_skips_on_rerun")[0]:
        pytest.skip("not again")
    assert False, "first"
"""
_CRASHES = """

def test_always_crash(request):
    attempt("test_always_crash")
    crash(request)


def test_steady():
    attempt("test_steady")
"""
_BRANCHES = """
import covmod


def test_flaky():
    assert not attempt("test_flaky")[0], "flaked"
    covmod.pick(True)


def test_other():
    covmod.pick(False)
"""
_COVMOD = "def pick(flag):\n    if flag:\n        return 1\n    return 2\n"


def _run(
    work: Path,
    test_source: str,
    pytest_args: list[str],
    *,
    quarantine: tuple[str, ...] = (),
    conftest: str = "",
) -> tuple[int, str, str]:
    """Run pytest as the CI steps do in *work*; return its exit code, output, and step summary."""
    work.mkdir(exist_ok=True)
    (work / "pytest.ini").write_text("[pytest]\n", encoding="utf-8", newline="\n")
    (work / "tests").mkdir()
    registry = f"QUARANTINE = {tuple((test, 4242) for test in quarantine)!r}\n"
    (work / "tests/flaky_quarantine.py").write_text(registry, encoding="utf-8", newline="\n")
    (work / "covmod.py").write_text(_COVMOD, encoding="utf-8", newline="\n")
    (work / "pkg").mkdir()
    (work / "pkg/test_case.py").write_text(_HEADER + test_source, encoding="utf-8", newline="\n")
    (work / "pkg/conftest.py").write_text(conftest, encoding="utf-8", newline="\n")
    if "collection" in work.name:
        (work / "pkg/test_bad.py").write_text("import missing_module_4412\n", encoding="utf-8")
    env = {
        name: value
        for name, value in os.environ.items()
        if not name.startswith(("PYTEST_", "COVERAGE_", "COV_CORE_"))
    }
    env.update(
        CASE_DIR=str(work),
        PYTHONPATH=os.pathsep.join([str(_SCRIPTS), str(_ROOT / "src"), str(work)]),
        GITHUB_STEP_SUMMARY=str(work / "summary.md"),
        COVERAGE_FILE=str(work / ".coverage.1"),
    )
    command = [
        sys.executable,
        *("-m", "pytest", "pkg", "-q", "--tb=short", "-p", "no:cacheprovider"),
        *pytest_args,
        *("--junitxml", str(work / "junit.xml"), "--basetemp", str(work / "base")),
        *("-p", "ci_pytest_rerun", "--reruns=1", "--rerun-show-tracebacks"),
    ]
    result = run_bounded_child(command, cwd=work, env=env)
    summary = work / "summary.md"
    text = summary.read_text(encoding="utf-8") if summary.exists() else ""
    return result.returncode, result.stdout, text


def _log(work: Path) -> dict[str, list[str]]:
    seen: dict[str, list[str]] = {}
    for log in sorted(work.glob("log-*.txt")):  # each worker's own file: gw* sorts before serial
        for name in log.read_text(encoding="utf-8").split():
            seen.setdefault(name, []).append(log.stem.removeprefix("log-"))
    return seen


def _children(work: Path, name: str) -> list[str]:
    tree = ElementTree.parse(work / "junit.xml")
    return [c.tag for case in tree.iter("testcase") if case.get("name") == name for c in case]


_BROKEN = ["test_broken[1]", "test_broken[2]"]
_FAILING = [*_BROKEN, "test_skips_on_rerun"]
#: The tests of ``_TWICE`` that each outcome quarantines.
_QUARANTINED = {"quarantined": _FAILING, "one-quarantined": _BROKEN[:1]}
_SKIPPED = "Skipped on rerun: `pkg/test_case.py::test_skips_on_rerun`"


@pytest.mark.parametrize("outcome", ["passes", "fails-twice", "quarantined", "one-quarantined"])
def test_rerun_absorbs_a_flake_and_reports_a_repeated_failure(
    tmp_path: Path, outcome: str
) -> None:
    source = _FLAKY + ("" if outcome == "passes" else _TWICE)
    held = _QUARANTINED.get(outcome, [])
    ids = tuple(f"pkg/test_case.py::{name}" for name in held)
    code, output, summary = _run(tmp_path / "w", source, ["-n", "2"], quarantine=ids)
    work = tmp_path / "w"
    assert code == (0 if outcome in ("passes", "quarantined") else 1), output
    seen = _log(work)
    suite = ElementTree.parse(work / "junit.xml").getroot().find("testsuite")

    assert len(seen["test_steady"]) == 1
    flaky_worker = seen["test_flaky"][0]
    assert flaky_worker.startswith("gw")
    assert seen["test_flaky"] == [flaky_worker, flaky_worker]
    assert len(set(seen["test_crash"])) == 2  # the rerun starts in a replacement worker
    assert "flakyFailure" in _children(work, "test_flaky")
    assert "flakyError" in _children(work, "test_crash")
    assert "Passed on rerun: `pkg/test_case.py::TestGroup::test_flaky`" in summary
    assert "Passed on rerun: `pkg/test_case.py::test_crash`" in summary
    if code == 0:
        assert suite is not None
        assert (suite.get("failures"), suite.get("errors")) == ("0", "0")
    if outcome == "passes":
        return
    if code == 0:
        assert suite is not None
        assert suite.get("tests") == "6"
    for name, test_id in ((name, f"pkg/test_case.py::{name}") for name in _FAILING):
        warning = f"Quarantined test failed again: `{test_id}` (owner issue #4242)"
        children = _children(work, name)
        if name in held:
            assert "quarantinedFailure" in children
            assert warning in summary and warning in output
            assert f"::warning title=Quarantined test::{test_id} " in output
        elif name == "test_skips_on_rerun":
            assert children == ["skipped"]
            assert _SKIPPED in summary
        else:
            assert children == ["failure"]
            assert f"FAILED {test_id}" in output
    if "test_skips_on_rerun" in held:
        assert _SKIPPED not in summary


@pytest.mark.parametrize("when", ["during-a-test", "after-the-last-test"])
def test_a_crashed_coverage_worker_fails_the_job(tmp_path: Path, when: str) -> None:
    during = when == "during-a-test"
    source = (
        "def test_crash(request):\n    if attempt('crash')[0]:\n        crash(request)\n"
        if during
        else "def test_steady():\n    attempt('steady')\n"
    )
    conftest = (
        ""
        if during
        else (
            "import os\n\n\n"
            "def pytest_sessionfinish(session):\n"
            "    if hasattr(session.config, 'workerinput'):\n"
            "        os._exit(1)\n"
        )
    )
    # A quarantined test that passes its rerun must not hide the lost coverage data.
    held = ("pkg/test_case.py::test_crash",) if during else ()
    # One worker: killing the idle second one races pytest-cov's data files.
    args = ["-n", "2" if during else "1", "--cov=covmod", "--cov-report="]
    code, output, summary = _run(tmp_path / "w", source, args, quarantine=held, conftest=conftest)

    assert code == 1, output
    assert "its coverage data is lost" in summary


def test_a_control_character_in_a_failure_keeps_the_junit_parseable(tmp_path: Path) -> None:
    source = "def test_nul():\n    assert not attempt('test_nul')[0], 'bad\\x00value'\n"
    work = tmp_path / "w"
    code, output, _ = _run(work, source, [])

    assert code == 0, output
    assert _children(work, "test_nul") == ["flakyFailure"]


def test_a_quarantined_teardown_failing_again_is_held_once(tmp_path: Path) -> None:
    source = (
        "@pytest.fixture\n"
        "def broken():\n"
        "    yield\n"
        "    attempt('teardown')\n"
        "    raise RuntimeError('teardown')\n\n\n"
        "def test_teardown(broken):\n"
        "    attempt('test_teardown')\n"
    )
    work = tmp_path / "w"
    code, output, _ = _run(work, source, [], quarantine=("pkg/test_case.py::test_teardown",))

    assert code == 0, output
    assert _children(work, "test_teardown") == ["quarantinedError"]


@pytest.mark.parametrize("dist", ["load", "loadscope"])
def test_a_quarantined_crash_is_held_only_after_its_rerun(tmp_path: Path, dist: str) -> None:
    test_id = "pkg/test_case.py::test_always_crash"
    work = tmp_path / "w"
    code, output, _ = _run(work, _CRASHES, ["-n", "2", f"--dist={dist}"], quarantine=(test_id,))

    assert code == (0 if dist == "load" else 1), output
    cases = ElementTree.parse(work / "junit.xml").getroot().iter("testcase")
    crashed = [case for case in cases if case.get("name") == "test_always_crash"]
    tags = {child.tag for case in crashed for child in case}
    if dist == "load":
        assert "quarantinedError" in tags
        assert any(case.get("classname") == "pkg.test_case" for case in crashed)
    else:  # xdist cannot reschedule the crashed test, so it never failed again
        assert not tags & {"quarantinedFailure", "quarantinedError"}


def test_a_collection_error_is_never_rerun(tmp_path: Path) -> None:
    work = tmp_path / "collection"
    code, output, _ = _run(work, "def test_one():\n    attempt('one')\n", ["-n", "2"])

    assert code == 1, output  # xdist reports a collection error and still runs the rest
    assert "RERUN" not in output
    assert all(len(workers) == 1 for workers in _log(work).values())


def test_coverage_after_a_rerun_matches_a_run_without_failures(tmp_path: Path) -> None:
    data: list[tuple[set[int], set[tuple[int, int]]]] = []
    for label in ("rerun", "clean"):
        work = tmp_path / label
        if label == "clean":
            work.mkdir()
            (work / "test_flaky.seen").write_text("", encoding="utf-8")
        args = ["-n", "2", "--cov=covmod", "--cov-branch", "--cov-report="]
        code, output, _ = _run(work, _BRANCHES, args)
        assert code == 0, output
        store = coverage.CoverageData(basename=str(work / ".coverage.1"))
        store.read()
        (name,) = [f for f in store.measured_files() if f.endswith("covmod.py")]
        data.append((set(store.lines(name) or ()), set(store.arcs(name) or ())))
        assert len(_log(work)["test_flaky"]) == (2 if label == "rerun" else 1)

    assert data[0] == data[1]
