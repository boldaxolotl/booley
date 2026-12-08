"""Sandbox Git observations: info/exclude entries and tracked scratch logs."""

from __future__ import annotations

from pathlib import Path

import pytest
from tests.subprocess_budget import run_bounded_child

from booley.audit.diagnostic_results import DiagnosticFinding, Severity
from booley.runtime.session import inspection

pytestmark = pytest.mark.usefixtures("isolated_git_excludes")

_LOGS_PASS = "job_logs/ is not tracked in git"
_EXCLUDES_PASS = "Booley files excluded from git (info/exclude)"


def _git(root: Path, *args: str) -> None:
    run_bounded_child(["git", "-C", str(root), *args], check=True)


def _init_repo(root: Path) -> None:
    """Create a repository with a local identity, independent of host config."""
    root.mkdir(parents=True, exist_ok=True)
    run_bounded_child(["git", "init", "-q", str(root)], check=True)
    _git(root, "config", "user.name", "Test User")
    _git(root, "config", "user.email", "test@example.com")


def _write_exclude(root: Path, *entries: str) -> None:
    exclude = root / ".git" / "info" / "exclude"
    exclude.parent.mkdir(parents=True, exist_ok=True)
    exclude.write_bytes("".join(f"{entry}\n" for entry in entries).encode("utf-8"))


def _inspect(project_root: Path, booley_dir: Path) -> tuple[DiagnosticFinding, ...]:
    booley_dir.mkdir(parents=True, exist_ok=True)  # git runs with it as the working dir
    request = inspection.InteractiveGitRequest(project_root, booley_dir)
    return inspection.inspect_interactive_git(request).findings


def _tuples(
    findings: tuple[DiagnosticFinding, ...],
) -> list[tuple[Severity, str, str, str | None, str | None]]:
    return [(f.severity, f.message, f.fix, f.check_id, f.subject) for f in findings]


def _seed_logs(booley_dir: Path) -> None:
    logs = booley_dir / "job_logs"
    logs.mkdir(parents=True)
    (logs / "one.log").write_bytes(b"one\n")
    (logs / "two.log").write_bytes(b"two\n")


@pytest.mark.parametrize(
    ("stealth", "entries", "missing"),
    [(True, (), [".booley"]), (True, ("/.booley",), []), (False, (), [])],
    ids=["stealth-missing", "stealth-complete", "not-stealth"],
)
def test_excludes_require_only_the_booley_directory(
    tmp_path: Path, stealth: bool, entries: tuple[str, ...], missing: list[str]
) -> None:
    _init_repo(tmp_path)
    _write_exclude(tmp_path, *entries)
    # Only an explicit Stealth Project must hide `.booley/`.
    booley_dir = tmp_path / ".booley"
    booley_dir.mkdir()
    if stealth:
        (booley_dir / "booley.toml").write_bytes(b"[stealth]\nenabled = true\n")

    findings = _inspect(tmp_path, booley_dir)

    warnings = [
        (
            Severity.WARN,
            f"git info/exclude missing Booley entry: {name}",
            "",
            "project.git-excludes-missing",
            name,
        )
        for name in missing
    ]
    excludes = warnings or [(Severity.PASS, _EXCLUDES_PASS, "", None, None)]
    assert _tuples(findings) == [*excludes, (Severity.PASS, _LOGS_PASS, "", None, None)]


def test_tracked_job_logs_fail_with_count_and_fix(tmp_path: Path) -> None:
    _init_repo(tmp_path)
    _write_exclude(tmp_path, "/.devcontainer", "/.booley")
    booley_dir = tmp_path / ".booley"
    _seed_logs(booley_dir)
    _git(tmp_path, "add", "-f", "--", ".booley/job_logs")

    findings = _inspect(tmp_path, booley_dir)

    assert _tuples(findings)[1:] == [
        (
            Severity.FAIL,
            "job_logs/ has 2 tracked file(s); committed "
            "scratch breaks fresh clones in the sandbox",
            "git rm -r --cached job_logs && commit the removal",
            None,
            None,
        )
    ]


def test_untracked_job_logs_pass(tmp_path: Path) -> None:
    _init_repo(tmp_path)
    _write_exclude(tmp_path, "/.devcontainer", "/.booley")
    booley_dir = tmp_path / ".booley"
    _seed_logs(booley_dir)

    findings = _inspect(tmp_path, booley_dir)

    assert _tuples(findings)[1:] == [(Severity.PASS, _LOGS_PASS, "", None, None)]


def test_unlistable_booley_dir_reports_no_log_finding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The ceiling stops Git's upward search at tmp_path, so the loose directory is
    # never inside a repository wherever the temp directory lives.
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    project_root = tmp_path / "project"
    _init_repo(project_root)
    _write_exclude(project_root, "/.devcontainer", "/.booley")
    loose = tmp_path / "loose"
    loose.mkdir()

    findings = _inspect(project_root, loose)

    assert [f.message for f in findings] == [_EXCLUDES_PASS]
