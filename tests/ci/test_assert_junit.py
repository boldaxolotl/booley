"""Tests for CI JUnit execution and skip assertions."""

from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path

import pytest
from tests.subprocess_budget import run_bounded_child

_SCRIPT = Path(__file__).parents[2] / ".github/scripts/assert_junit.py"
_MARKERS = Path(__file__).parent / "fixtures/flake_ledger"
# The script imports its sibling, as it does when CI runs it by path.
sys.path.insert(0, str(_SCRIPT.parent))
_SPEC = importlib.util.spec_from_file_location("assert_junit", _SCRIPT)
assert _SPEC is not None and _SPEC.loader is not None
assert_junit = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = assert_junit
_SPEC.loader.exec_module(assert_junit)


def test_reads_pytest_testsuites_document(tmp_path: Path) -> None:
    junit = tmp_path / "junit.xml"
    junit.write_text(
        '<testsuites><testsuite tests="8" failures="1" errors="2" skipped="3"/></testsuites>',
        encoding="utf-8",
    )

    counts = assert_junit.read_counts(junit)

    assert counts == assert_junit.Counts(tests=8, failures=1, errors=2, skipped=3)


@pytest.mark.parametrize(
    ("body", "min_tests", "max_skips", "message"),
    [
        ('<testsuite tests="0"/>', 1, None, "at least 1 tests"),
        ('<testsuite tests="2" skipped="1"/>', 1, 0, "at most 0 skips"),
    ],
)
def test_rejects_required_suite_without_tests_or_with_skips(
    tmp_path: Path, body: str, min_tests: int, max_skips: int | None, message: str
) -> None:
    junit = tmp_path / "junit.xml"
    junit.write_text(body, encoding="utf-8")

    with pytest.raises(ValueError, match=message):
        assert_junit.validate(
            assert_junit.read_counts(junit), min_tests=min_tests, max_skips=max_skips
        )


@pytest.mark.parametrize(
    ("fixture", "counts", "marked"),
    [
        (None, "4 collected, 1 skipped, 0 failed", False),
        ("flaky.xml", "3 collected, 0 skipped, 0 failed", True),
        ("failed_again.xml", "1 collected, 0 skipped, 1 failed", False),
        ("quarantined.xml", "1 collected, 0 skipped, 0 failed", True),
    ],
    ids=["no-flaky", "flaky", "failed-again", "quarantined"],
)
def test_valid_junit_file_prints_summary_and_passes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fixture: str | None,
    counts: str,
    marked: bool,
) -> None:
    junit = tmp_path / "junit.xml"
    summary = tmp_path / "summary.md"
    inline = b'<testsuite tests="4" failures="0" errors="0" skipped="1"/>'
    junit.write_bytes((_MARKERS / fixture).read_bytes() if fixture else inline)
    argv = ["assert_junit.py", str(junit), "--label", "demo", "--summary", str(summary)]
    monkeypatch.setattr(sys, "argv", [*argv, "--flaky-copy", str(tmp_path / "flaky")])

    assert assert_junit.main() == 0

    expected = f"- demo: {counts}, 0 errors\n"
    assert capsys.readouterr().out == expected
    assert summary.read_text(encoding="utf-8") == expected
    copy = tmp_path / "flaky/junit.xml"
    assert copy.exists() == marked
    assert not marked or copy.read_bytes() == junit.read_bytes()


def test_missing_junit_file_fails_with_one_line(tmp_path: Path) -> None:
    missing = tmp_path / "junit.xml"

    result = run_bounded_child([sys.executable, str(_SCRIPT), str(missing)], check=False)

    assert result.returncode == 1
    assert result.stdout == ""
    assert "Traceback" not in result.stderr
    assert result.stderr.strip() == (
        f"no JUnit file at {missing}: pytest didn't run or didn't finish; "
        "see the earlier failed step"
    )


def test_malformed_junit_file_failure_names_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    junit = tmp_path / "junit.xml"
    junit.write_text("<testsuite", encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["assert_junit.py", str(junit)])

    with pytest.raises(SystemExit) as excinfo:
        assert_junit.main()

    assert str(excinfo.value).startswith(f"malformed JUnit file at {junit}")


def test_shard_reports_are_summed_against_the_floor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A sharded leg passes the floor only when its shard reports reach it together."""
    reports = []
    for index, body in enumerate(
        ['<testsuite tests="6" failures="1" skipped="2"/>', '<testsuite tests="5" errors="1"/>']
    ):
        report = tmp_path / f"shard-{index}.xml"
        report.write_text(body, encoding="utf-8")
        reports.append(str(report))
    monkeypatch.setattr(sys, "argv", ["assert_junit.py", *reports, "--min-tests", "11"])

    assert assert_junit.main() == 0
    assert capsys.readouterr().out == "- pytest: 11 collected, 2 skipped, 1 failed, 1 errors\n"

    monkeypatch.setattr(sys, "argv", ["assert_junit.py", reports[0], "--min-tests", "11"])
    with pytest.raises(ValueError, match="at least 11 tests, collected 6"):
        assert_junit.main()


def test_missing_shard_report_fails_the_leg(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    present = tmp_path / "shard-0.xml"
    present.write_text('<testsuite tests="20000"/>', encoding="utf-8")
    missing = tmp_path / "shard-1.xml"
    monkeypatch.setattr(sys, "argv", ["assert_junit.py", str(present), str(missing)])

    with pytest.raises(SystemExit) as excinfo:
        assert_junit.main()

    assert str(excinfo.value).startswith(f"no JUnit file at {missing}")


def test_flaky_copy_rejects_several_reports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One marker copy cannot stand for several reports, so the call fails instead."""
    report = tmp_path / "junit.xml"
    report.write_text('<testsuite tests="1"/>', encoding="utf-8")
    argv = ["assert_junit.py", str(report), str(report), "--flaky-copy", str(tmp_path / "f")]
    monkeypatch.setattr(sys, "argv", argv)

    with pytest.raises(SystemExit) as excinfo:
        assert_junit.main()

    assert excinfo.value.code == 2
    assert not (tmp_path / "f").exists()


_GITHUB_DIR = Path(__file__).parents[2] / ".github"

# The evidence floors allowed to exceed 1: deliberate order-of-magnitude sanity
# floors against collection collapse of the weekly full matrix, one per leg OS (a
# verify matrix `min_tests` value); the workflow documents their measured sizes.
_DOCUMENTED_SANITY_FLOORS = {
    (".github/workflows/full-python-matrix.yml", "10000"),
    (".github/workflows/full-python-matrix.yml", "3000"),
}
# How an invocation reads its leg's floor from the matrix.
_MATRIX_FLOOR = '"${MIN_TESTS}"'

# Files whose assert_junit.py invocations deliberately set no skip limit
# (sharded legs and the full suite may skip legitimately).
_NO_SKIP_LIMIT_FILES = {
    ".github/actions/publish-pytest-evidence/action.yml",
    ".github/workflows/full-python-matrix.yml",
}


_SCRIPT_SUFFIXES = {".sh", ".py", ".ps1", ".bash"}


def _ci_files_using_assert_junit() -> dict[str, str]:
    """Return repo-relative path -> text for every .github file that calls assert_junit.py."""
    files: dict[str, str] = {}
    candidates = [
        *_GITHUB_DIR.rglob("*.yml"),
        *_GITHUB_DIR.rglob("*.yaml"),
        *(p for p in (_GITHUB_DIR / "scripts").rglob("*") if p.suffix in _SCRIPT_SUFFIXES),
    ]
    for path in candidates:
        if path == _SCRIPT:
            continue
        text = path.read_text(encoding="utf-8")
        if "assert_junit.py" in text:
            files[path.relative_to(_GITHUB_DIR.parent).as_posix()] = text
    return files


def test_ci_junit_floors_do_not_encode_suite_sizes() -> None:
    """Evidence floors are 1 plus --max-skips 0, never a count that drifts from the suite."""
    files = _ci_files_using_assert_junit()
    violations: list[str] = []
    floor_one_count = 0
    for rel, text in sorted(files.items()):
        matrix_floors = re.findall(r"^\s*min_tests:\s*(\S+)\s*$", text, re.MULTILINE)
        for value in [*re.findall(r"--min-tests[=\s]+(\S+)", text), *matrix_floors]:
            if value == _MATRIX_FLOOR and matrix_floors:
                continue
            if value == "1":
                floor_one_count += 1
            elif (rel, value) not in _DOCUMENTED_SANITY_FLOORS:
                violations.append(f"{rel}: --min-tests {value}")
        invocations = text.count("assert_junit.py")
        skip_limited = len(re.findall(r"--max-skips[=\s]+0\b", text))
        expected = 0 if rel in _NO_SKIP_LIMIT_FILES else invocations
        if skip_limited != expected:
            violations.append(
                f"{rel}: {invocations} assert_junit.py calls but {skip_limited} "
                f"with --max-skips 0 (expected {expected})"
            )

    assert floor_one_count, "found no --min-tests 1 floor; the scan is vacuous"
    assert not violations, (
        "CI JUnit floors must not encode suite sizes; use '--min-tests 1 --max-skips 0' "
        "(or document a sanity floor in _DOCUMENTED_SANITY_FLOORS):\n" + "\n".join(violations)
    )
