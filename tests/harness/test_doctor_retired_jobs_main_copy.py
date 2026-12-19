"""Doctor project-isolation and unknown-table checks."""

from __future__ import annotations

import argparse

from booley.harness import doctor
from tests.harness.doctor_environment_support import patch_doctor_environment
from tests.harness.doctor_run_support import findings, run_doctor, write_project


def test_doctor_drops_goal_leftover_and_fails_unknown_goals_section(tmp_path, monkeypatch):
    """Doctor drops Goal Mode leftovers and rejects ``[goals]`` as an unknown top-level table."""
    booley_dir = write_project(tmp_path)
    toml_path = booley_dir / "config" / "booley.toml"
    toml_path.write_bytes(toml_path.read_bytes() + b"\n[goals]\nquiet_after = 60\n")
    (booley_dir / "goals" / "g1").mkdir(parents=True)
    (booley_dir / "goals" / "g1" / "record.json").write_bytes(b"{}\n")
    (booley_dir / "goalsets").mkdir()
    (booley_dir / "goalsets" / "default.md").write_bytes(b"# old\n")
    patch_doctor_environment(monkeypatch, tmp_path, booley_dir)

    assert not hasattr(doctor, "_check_goal_leftovers")
    result = run_doctor(tmp_path)

    assert result.exit_code != 0
    assert findings(result, "config.retired-goals") == []
    assert findings(result, "goals.leftover") == []
    assert any(
        f.severity == "fail" and "unknown top-level table/key [goals]" in f.message
        for f in result.findings
    )


def test_doctor_ignores_another_project(tmp_path, monkeypatch):
    other = tmp_path / "other"
    other.mkdir()
    other_booley = write_project(other)
    (other_booley / "config" / "booley.toml").write_bytes(b"[jobs]\nmax_heavy = 2\n")
    project = tmp_path / "project"
    project.mkdir()
    booley_dir = write_project(project)
    patch_doctor_environment(monkeypatch, project, booley_dir)  # BOOLEY_DIR names the Project's
    monkeypatch.chdir(other)

    rc = doctor.run_doctor(argparse.Namespace(verbose=False, deep=False), project)

    assert rc == 0
    assert (booley_dir / "common" / "runtime" / "upgrade_review.json").is_file()
    assert not (other_booley / "common" / "runtime" / "upgrade_review.json").exists()
