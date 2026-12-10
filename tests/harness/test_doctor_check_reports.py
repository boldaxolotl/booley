"""Doctor's per-check report folders: what a check deletes, and what it must leave alone."""

from __future__ import annotations

from pathlib import Path

from booley.core.booley_layout import DOCTOR_CHECKS_DIR
from booley.harness.doctor_check_reports import DoctorReportFolders
from tests.conftest import symlink_or_skip

_KEY = "lint.lint_fast"


def _booley_dir(root: Path) -> Path:
    booley_dir = root / ".booley"
    booley_dir.mkdir()
    return booley_dir


def test_a_live_doctor_runs_folder_survives_another_doctor(tmp_path: Path) -> None:
    booley_dir = _booley_dir(tmp_path)
    live = DoctorReportFolders(booley_dir, tmp_path)
    running = live.begin(_KEY, "lint").root / "lint" / "1"
    running.mkdir(parents=True)

    other = DoctorReportFolders(booley_dir, tmp_path)
    other.begin(_KEY, "lint").finish(failed=False)
    other.close()
    assert running.is_dir()

    live.close()
    later = DoctorReportFolders(booley_dir, tmp_path)
    later.begin(_KEY, "lint").finish(failed=False)
    later.close()
    assert not (booley_dir / DOCTOR_CHECKS_DIR / _KEY).exists()


def test_a_failed_check_keeps_its_reports_through_a_later_check_of_the_same_run(
    tmp_path: Path,
) -> None:
    folders = DoctorReportFolders(_booley_dir(tmp_path), tmp_path)
    dry_run = folders.begin(_KEY, "lint")
    # A dry-run that fails before reserving an invocation folder leaves only its flat report.
    (dry_run.root / "lint.json").write_bytes(b"{}")
    dry_run.finish(failed=True)
    deep = folders.begin(_KEY, "lint")
    (deep.root / "lint" / "1").mkdir(parents=True)
    deep.finish(failed=False)
    folders.close()

    assert (dry_run.root / "lint.json").is_file()
    assert not (deep.root / "lint" / "1").exists()


def test_a_linked_check_folder_is_never_cleaned(tmp_path: Path) -> None:
    booley_dir = _booley_dir(tmp_path)
    outside = tmp_path / "outside"
    ended = outside / "0123456789ab" / "flow-reports" / "lint" / "1"
    ended.mkdir(parents=True)
    (booley_dir / DOCTOR_CHECKS_DIR).mkdir(parents=True)
    symlink_or_skip(booley_dir / DOCTOR_CHECKS_DIR / _KEY, outside, target_is_directory=True)

    folders = DoctorReportFolders(booley_dir, tmp_path)
    reports = folders.begin(_KEY, "lint")
    (reports.root / "lint" / "1").mkdir(parents=True)
    reports.finish(failed=False)
    folders.close()

    assert ended.is_dir()
    assert (reports.root / "lint" / "1").is_dir()
