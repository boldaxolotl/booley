"""Simulation runs write the Record layout, and the layout Booley 0.4.0 used is refused.

``tests/flows/fixtures/booley_0_4_0`` holds three invocation directories (``complete``,
``interrupted`` and ``coverage``) that Booley 0.4.0's own ``SimulateFlow`` wrote over the
tag's fake simulator. They are captured data, not test cases: each text file embeds its
capture's temporary root, replaced by ``/booley-0.4.0-capture``; the lock files, run logs
and simulator executables were dropped. The old ``campaign/`` and ``coverage-campaign/``
directory names refuse it before any record is read; the record schemas it holds are
retired too (``test_simulation_record_names.py``). Content changed after 0.4.0 without a
schema bump (for example the ``simulation.json`` ``tests[]`` rows gained ``log`` and
``trace``, and ``CHANGELOG.md`` Unreleased), which the schema-retiring parts of ADR 0090
(#3687-#3688) must allow for: the layout check refuses before it reads any content.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from booley.flows.sim.coverage_analysis_input import CoverageAnalysisError, read_coverage_record
from booley.flows.sim.flow import SimulateFlow
from booley.flows.sim.record import collect_pre_sim_firings
from booley.flows.sim.record.codec import OlderBooleyRecordError, SimulationRecordIntegrityError
from booley.flows.sim.record.resume import validate_resume_manifest
from booley.flows.sim.request import SimRequest
from tests.flows.sim.test_simulation_record_names import _at_record_layout
from tests.flows.sim.test_simulation_record_resume_diagnostics import (
    _interrupted_simulation_record,
)
from tests.flows.sim.test_simulation_record_unsupported_formats import copy_older_invocation
from tests.flows.sim.test_simulation_record_unsupported_formats import reports as _reports_fixture

# The report-root fixture of the Part 1 tests, collected here under the same name.
reports = _reports_fixture

# The Target of each captured run: ``complete`` ran ``sim``, the others ``sim_0``.
_TARGET = {"complete": "sim", "interrupted": "sim_0", "coverage": "sim_0"}


def _marker(kind: str) -> str:
    """The directory a refusal names: the old Record directory of the run's one Target."""
    return f"targets/{_TARGET[kind]}/campaign"


def _manifest_of(invocation: Path, kind: str) -> Path:
    return invocation / "targets" / _TARGET[kind] / "campaign" / "manifest.json"


def _tree(root: Path) -> dict[str, bytes]:
    """Every file under *root* by relative path, to show a refusal changed nothing."""
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


# A new run writes the Record layout: see ``test_simulation_record_documents.py``.


def test_resume_from_record_manifest_json_is_refused_with_migration_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from booley.flows.sim.record.codec import OlderBooleyRecordError

    reports_root, sim_json, _executions = _interrupted_simulation_record(tmp_path, monkeypatch)
    legacy_manifest = sim_json.parent / "record" / "manifest.json"

    with pytest.raises(OlderBooleyRecordError, match=r"record/manifest\.json") as excinfo:
        validate_resume_manifest(legacy_manifest, project_root=tmp_path)
    assert not isinstance(excinfo.value, SimulationRecordIntegrityError)
    assert str(sim_json) in str(excinfo.value)

    result = SimulateFlow().execute(
        SimRequest(resume_from=legacy_manifest, work_dir=tmp_path, report_dir=reports_root)
    )
    assert result.exit_code == 2
    assert "record/manifest.json" in result.outcome.report_text
    assert str(sim_json) in result.outcome.report_text

    # Without sibling simulation.json, refusal points to fresh run / invocation directory.
    sim_json.unlink()
    without_sibling = SimulateFlow().execute(
        SimRequest(resume_from=legacy_manifest, work_dir=tmp_path, report_dir=reports_root)
    )
    assert without_sibling.exit_code == 2
    assert "record/manifest.json" in without_sibling.outcome.report_text
    assert "simulation.json" in without_sibling.outcome.report_text
    assert str(reports_root / "sim" / "1") in without_sibling.outcome.report_text


def test_resume_from_a_record_with_an_executable_snapshot_is_refused_before_any_work(
    tmp_path: Path, monkeypatch
) -> None:
    import json

    reports_root, sim_json, _executions = _interrupted_simulation_record(tmp_path, monkeypatch)
    # A retired booley.simulation-projection/v3 simulation.json is refused before any work.
    doc = json.loads(sim_json.read_text(encoding="utf-8"))
    doc["$schema"] = "booley.simulation-projection/v3"
    sim_json.write_text(json.dumps(doc), encoding="utf-8")
    original = reports_root / "sim" / "1"
    before = _tree(original)

    def reached(_executor, _request):
        raise AssertionError("resume reached execution")

    monkeypatch.setattr(
        "booley.flows.sim.execution.record_executor.SimulationRecordExecutor.execute", reached
    )

    result = SimulateFlow().execute(
        SimRequest(resume_from=sim_json, work_dir=tmp_path, report_dir=reports_root)
    )

    assert result.exit_code == 2
    assert "unsupported simulation.json $schema 'booley.simulation-projection/v3'" in (
        result.outcome.report_text
    )
    assert "older Booley" not in result.outcome.report_text
    # The refusal reads the record only: it neither changes it nor starts a new one.
    assert _tree(original) == before
    assert not list(reports_root.glob("sim/2/**/simulation.json"))


# --- AC2: --resume-from an older layout is refused before any work ----------------------


@pytest.mark.parametrize(
    ("version", "kind", "relayout"),
    [
        ("0.4.0", "interrupted", False),
        ("0.4.0", "coverage", False),
        ("0.3.0", "interrupted", False),
        # Renamed to the Record layout, so 0.5 record/manifest.json refusal applies.
        ("0.4.0", "interrupted", True),
        ("0.4.0", "coverage", True),
    ],
)
def test_resume_from_an_older_layout_manifest_is_refused_before_any_work(
    tmp_path: Path, reports: Path, version: str, kind: str, relayout: bool
) -> None:
    invocation = copy_older_invocation(version, kind, reports)
    manifest = _manifest_of(invocation, kind)
    if relayout:
        _at_record_layout(invocation)
        manifest = invocation / "targets" / _TARGET[kind] / "record" / "manifest.json"
    before = _tree(invocation)

    result = SimulateFlow().execute(
        SimRequest(resume_from=manifest, work_dir=tmp_path, report_dir=reports)
    )

    assert result.exit_code == 2
    if relayout:
        assert "record/manifest.json" in result.outcome.report_text
    else:
        assert "must name one exact targets/<Target>/simulation.json" in result.outcome.report_text
    assert not (reports / "sim" / "2").exists()
    assert _tree(invocation) == before


# --- AC3: Coverage analysis and waiver binding ---------------------------------------------


def test_coverage_entry_points_refuse_an_older_layout(reports: Path) -> None:
    invocation = copy_older_invocation("0.4.0", "coverage", reports)
    coverage_json = invocation / "targets" / "sim_0" / "coverage.json"

    with pytest.raises(CoverageAnalysisError) as excinfo:
        read_coverage_record(coverage_json)

    assert "COV_SCHEMA_VERSION_UNSUPPORTED" in str(excinfo.value)
    assert "booley.coverage-campaign-reference/v1" in str(excinfo.value)
    assert "older Booley" not in str(excinfo.value)


# --- AC4: the old names are not aliases --------------------------------------------------


def test_the_old_directory_names_are_not_aliases(reports: Path) -> None:
    from booley.flows.sim import record_layout
    from booley.flows.sim.record import codec

    older = copy_older_invocation("0.4.0", "complete", reports)
    older_manifest = _manifest_of(older, "complete")

    for read in (
        lambda: validate_resume_manifest(older_manifest, project_root=reports),
        lambda: collect_pre_sim_firings(older_manifest),
        lambda: collect_pre_sim_firings(older_manifest.parents[1] / "simulation.json"),
    ):
        with pytest.raises(SimulationRecordIntegrityError) as refused:
            read()
        assert not isinstance(refused.value, OlderBooleyRecordError)
        assert "older Booley" not in str(refused.value)

    for module, name in (
        (record_layout, "refuse_older_manifest_path"),
        (record_layout, "refuse_older_target_directory"),
        (record_layout, "refuse_older_nested_path"),
        (codec, "UnsupportedSimulationRecordFormatError"),
        (codec, "_RETIRED_SCHEMAS"),
    ):
        assert not hasattr(module, name)


@pytest.mark.parametrize(
    "typed",
    [
        # A new run's invocation is never called an older record, whatever path is typed.
        "sim/1/targets/sim/campaign/manifest.json",
        # A Mutation manifest keeps its own ``campaign/`` name.
        "mutation/1/campaign/manifest.json",
    ],
)
def test_a_manifest_path_naming_no_older_record_is_not_called_one(
    tmp_path: Path, reports: Path, typed: str
) -> None:
    path = reports / typed
    if typed.startswith("sim/"):
        (path.parent.parent / "record").mkdir(parents=True)

    with pytest.raises(SimulationRecordIntegrityError) as excinfo:
        validate_resume_manifest(path, project_root=tmp_path)

    assert "must name one exact targets/<Target>/simulation.json" in str(excinfo.value)
    assert "older Booley" not in str(excinfo.value)
