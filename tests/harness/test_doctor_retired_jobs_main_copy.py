"""Doctor audits the booley.toml the retired-key refusal reads: the Main Booley Directory's."""

from __future__ import annotations

import argparse

from booley.core.booley_dir import reset_cache, resolve_booley_dir
from booley.harness import doctor
from booley.presentation import colors
from tests.harness.doctor_environment_support import patch_doctor_environment
from tests.harness.doctor_run_support import findings, run_doctor, write_project


def test_a_linked_worktrees_doctor_reports_the_main_copys_keys(tmp_path, monkeypatch, capsys):
    """The worktree's own copy is clean; the main copy's key is what every command refuses on."""
    booley_dir = write_project(tmp_path)
    patch_doctor_environment(monkeypatch, tmp_path, booley_dir)
    main_dir = tmp_path / "main-booley"
    main_dir.mkdir()
    (main_dir / "booley.toml").write_bytes(b"[jobs]\nmax_heavy = 2\n")
    monkeypatch.setenv("BOOLEY_DIR", str(main_dir))

    rc = doctor.run_doctor(argparse.Namespace(verbose=False, deep=False), tmp_path)

    output = colors.strip_ansi(capsys.readouterr().out)
    assert rc != 0
    assert "retired [jobs] key max_heavy (line 2)" in output
    assert str(main_dir.resolve() / "booley.toml") in output


def test_doctor_drops_goal_leftover_and_goals_section_checks_while_keeping_jobs_refusal(
    tmp_path, monkeypatch
):
    """Doctor drops Goal Mode leftovers and ``[goals]`` refusal; ``[goals]`` warns as unknown."""
    booley_dir = write_project(tmp_path)
    toml_path = booley_dir / "booley.toml"
    toml_path.write_bytes(toml_path.read_bytes() + b"\n[goals]\nquiet_after = 60\n")
    (booley_dir / "goals" / "g1").mkdir(parents=True)
    (booley_dir / "goals" / "g1" / "record.json").write_bytes(b"{}\n")
    (booley_dir / "goalsets").mkdir()
    (booley_dir / "goalsets" / "default.md").write_bytes(b"# old\n")
    patch_doctor_environment(monkeypatch, tmp_path, booley_dir)

    assert not hasattr(doctor, "_check_goal_leftovers")
    result = run_doctor(tmp_path)

    assert result.exit_code == 0
    assert findings(result, "config.retired-goals") == []
    assert findings(result, "goals.leftover") == []
    unknown = [f for f in findings(result, "config.unknown-table") if f.subject == "goals"]
    assert len(unknown) == 1
    assert unknown[0].severity == "warn"


def test_doctor_ignores_warm_legacy_cache_from_another_project(tmp_path, monkeypatch):
    other = tmp_path / "other"
    other.mkdir()
    other_booley = write_project(other)
    (other_booley / "booley.toml").write_bytes(b"[jobs]\nmax_heavy = 2\n")
    project = tmp_path / "project"
    project.mkdir()
    booley_dir = write_project(project)
    patch_doctor_environment(monkeypatch, project, booley_dir)
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    reset_cache()
    assert resolve_booley_dir(other) == other_booley.resolve()

    rc = doctor.run_doctor(argparse.Namespace(verbose=False, deep=False), project)

    assert rc == 0
    assert (booley_dir / "runtime" / "upgrade_review.json").is_file()
    assert not (other_booley / "runtime" / "upgrade_review.json").exists()
