"""A coverage run takes its Coverage Record from the run that published it."""

from __future__ import annotations

import json
from pathlib import Path

import pytest


def test_a_coverage_run_never_reopens_its_published_coverage_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Acceptance, progress, report and metrics take the metadata the run itself published."""
    from tests.flows.sim.test_coverage_flow import _coverage, _coverage_project

    _coverage_project(tmp_path, monkeypatch, '[sim_0]\ntests = ["reset", "wrap"]\n')
    target_root = tmp_path / "reports/sim/1/targets/sim_0"
    deleted: list[str] = []

    def delete_what_a_reader_would_open(boundary: str) -> None:
        """Remove each file the moment it is published: a later read of it fails the run."""
        if boundary == "after:coverage_record":
            for nested in target_root.glob("record/work-items/*/attempts/*/coverage-record"):
                (nested / "coverage.json").unlink()
                (nested / "coverage.sqlite").unlink()
                deleted.append("nested")
        if boundary == "after:coverage_reference":
            (target_root / "coverage.json").unlink()
            deleted.append("public")

    result = _coverage(tmp_path, checkpoint=delete_what_a_reader_would_open)

    assert result.exit_code == 0, result.outcome.report_text
    assert deleted == ["nested", "public"]
    target = result.outcome.detail["targets"]["sim_0"]
    assert target["collection"] == "complete"
    assert target["evaluation"] == "not_requested"
    assert target["coverage_metrics"]["line"]["percent"] == 100.0
    assert target["coverage_record"]["path"] == "targets/sim_0/coverage.json"
    record = result.outcome.detail["records"]["sim_0"]
    assert record["artifacts"]["coverage"]["path"] == "targets/sim_0/coverage.json"
    assert record["metrics"]["plain"]["line_coverage"] == 100.0
    assert record["metrics"]["plain"]["tests_total"] == 2
    projection = json.loads((target_root / "simulation.json").read_bytes())
    assert projection["coverage_record"]["path"] == "coverage.json"
    assert projection["collection"] == "complete"
    progress = json.loads((tmp_path / "reports/sim/1/progress.json").read_bytes())
    assert progress["completed_targets"] == ["sim_0"]
    assert progress["detail"]["sim_0"]["exit_code"] == 0
