"""Doctor's per-check report folders: what a check deletes, and what it must leave alone."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from booley.core.booley_layout import DOCTOR_CHECKS_DIR
from booley.harness.doctor_check_reports import DoctorReportFolders, remove_retired_reports
from tests.conftest import symlink_or_skip

_KEY = "lint.lint_fast"
_ENDED = "0123456789ab"
# Where Doctor wrote its reports before they moved to its checks folder.
_RETIRED_REPORTS = Path("tmp", "doctor", "flow-reports")


def _booley_dir(root: Path) -> Path:
    booley_dir = root / ".booley"
    booley_dir.mkdir()
    return booley_dir


def test_a_live_doctor_runs_folder_survives_another_doctor(tmp_path: Path) -> None:
    booley_dir = _booley_dir(tmp_path)
    live = DoctorReportFolders(booley_dir, tmp_path)
    try:
        running = live.begin(_KEY, "lint").root / "lint" / "1"
        running.mkdir(parents=True)
        assert running.is_relative_to(booley_dir / "build" / "doctor" / "checks")
        assert (booley_dir / "build" / ".gitignore").read_bytes() == b"*\n"

        other = DoctorReportFolders(booley_dir, tmp_path)
        other.begin(_KEY, "lint").finish(failed=False)
        other.close()
        assert running.is_dir()
    finally:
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


@pytest.mark.parametrize("linked", ["endpoint", "invocation"])
def test_a_passing_check_never_deletes_through_a_link(tmp_path: Path, linked: str) -> None:
    outside = tmp_path / "outside"
    (outside / "1").mkdir(parents=True)
    folders = DoctorReportFolders(_booley_dir(tmp_path), tmp_path)
    reports = folders.begin(_KEY, "lint")
    if linked == "endpoint":
        symlink_or_skip(reports.root / "lint", outside, target_is_directory=True)
    else:
        (reports.root / "lint").mkdir()
        symlink_or_skip(reports.root / "lint" / "1", outside / "1", target_is_directory=True)
    reports.finish(failed=False)
    folders.close()

    assert (outside / "1").is_dir()


@pytest.mark.parametrize("linked", ["run", "flow-reports", "lock"])
def test_an_ended_run_is_never_deleted_through_a_link(tmp_path: Path, linked: str) -> None:
    booley_dir = _booley_dir(tmp_path)
    key_dir = booley_dir / DOCTOR_CHECKS_DIR / _KEY
    key_dir.mkdir(parents=True)
    outside = tmp_path / "outside"
    (outside / "sim" / "1").mkdir(parents=True)
    (outside / "lint.json").write_bytes(b"{}")
    if linked == "run":
        symlink_or_skip(key_dir / _ENDED, outside, target_is_directory=True)
    elif linked == "flow-reports":
        (key_dir / _ENDED).mkdir()
        symlink_or_skip(key_dir / _ENDED / "flow-reports", outside, target_is_directory=True)
    else:
        (key_dir / _ENDED).mkdir()
        symlink_or_skip(key_dir / f"{_ENDED}.lock", outside / "lint.json")

    folders = DoctorReportFolders(booley_dir, tmp_path)
    folders.begin(_KEY, "lint").finish(failed=False)
    folders.close()

    assert (outside / "sim" / "1").is_dir()
    assert (outside / "lint.json").is_file()
    assert os.path.lexists(key_dir / _ENDED)


@pytest.mark.parametrize("linked", [_RETIRED_REPORTS, _RETIRED_REPORTS.parent])
def test_a_linked_retired_root_is_left_alone(tmp_path: Path, linked: Path) -> None:
    booley_dir = _booley_dir(tmp_path)
    outside = tmp_path / "outside"
    (outside / "sim" / "1").mkdir(parents=True)
    (outside / "flow-reports" / "lint" / "1").mkdir(parents=True)
    (booley_dir / linked).parent.mkdir(parents=True)
    symlink_or_skip(booley_dir / linked, outside, target_is_directory=True)

    remove_retired_reports(booley_dir, tmp_path)

    assert (outside / "sim" / "1").is_dir()
    assert (outside / "flow-reports" / "lint" / "1").is_dir()


def test_a_lock_without_its_folder_is_kept_for_the_run_about_to_lock_it(tmp_path: Path) -> None:
    booley_dir = _booley_dir(tmp_path)
    key_dir = booley_dir / DOCTOR_CHECKS_DIR / _KEY
    key_dir.mkdir(parents=True)
    starting = key_dir / f"{_ENDED}.lock"
    starting.write_bytes(b"")
    (key_dir / "ba9876543210").mkdir()

    folders = DoctorReportFolders(booley_dir, tmp_path)
    folders.begin(_KEY, "lint").finish(failed=False)
    folders.close()

    assert starting.is_file()
    assert not (key_dir / "ba9876543210").exists()


def test_non_surrogate_reparse_check_folder_is_never_deleted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.reparse_point_support import mark_reparse_points

    booley_dir = _booley_dir(tmp_path)
    ended = booley_dir / DOCTOR_CHECKS_DIR / _KEY / _ENDED / "flow-reports" / "lint" / "1"
    ended.mkdir(parents=True)
    mark_reparse_points(
        monkeypatch, [booley_dir / DOCTOR_CHECKS_DIR / _KEY / _ENDED], reparse_tag=0x9000001A
    )

    folders = DoctorReportFolders(booley_dir, tmp_path)
    folders.begin(_KEY, "lint").finish(failed=False)
    folders.close()

    assert ended.is_dir()
