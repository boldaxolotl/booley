"""Tests for stale-triggered automatic Doctor execution and reporting."""

from __future__ import annotations

import hashlib
import json
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from booley.audit.diagnostic_results import DiagnosticFinding, DiagnosticReport, Severity
from booley.harness import auto_doctor, doctor
from booley.runtime import (
    bundled_extensions,
    doctor_stamp,
    health,
    health_presentation,
    inspection,
)
from booley.runtime.booley_dir import reset_cache, resolve_booley_dir
from tests.docker_cli_guard import route_bounded_capture_through_subprocess_run
from tests.harness.doctor_host_support import answer_doctor_commands
from tests.harness.doctor_run_support import runtime_setup
from tests.harness.process_fake import record_module_launches


@pytest.fixture(autouse=True)
def _route_bounded_capture_through_subprocess_run(monkeypatch: pytest.MonkeyPatch) -> None:
    """Let this file's ``subprocess.run`` fakes see the bounded Docker commands of the owners."""
    route_bounded_capture_through_subprocess_run(monkeypatch, bundled_extensions, inspection)


@pytest.fixture(autouse=True)
def _isolated_project_resolution(monkeypatch):
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    reset_cache()
    yield
    reset_cache()


def _project(root: Path) -> Path:
    booley_dir = root / ".booley"
    booley_dir.mkdir()
    (booley_dir / "booley.toml").write_text("[project]\nname = 'unit'\n", encoding="utf-8")
    return booley_dir


def _mounted_view(root: Path, view: Path) -> Path:
    try:
        view.symlink_to(root, target_is_directory=True)
    except OSError:
        shutil.copytree(root, view)
    return view


_SANDBOX_MISSING = DiagnosticFinding(Severity.FAIL, "sandbox image missing", "run booley init")
_REVIEW_PENDING = DiagnosticFinding(
    Severity.WARN, "release review pending", "invoke heal", "upgrade.review-pending"
)


def _publish(root: Path, *findings: DiagnosticFinding) -> dict:
    return health.publish_result(
        root, trigger="test", duration_s=0, diagnostics=DiagnosticReport(findings), transcript=""
    )


@pytest.mark.parametrize("manual_stamp", [False, True])
def test_missing_automatic_result_is_due_even_with_a_clean_manual_stamp(tmp_path, manual_stamp):
    booley_dir = _project(tmp_path)
    if manual_stamp:
        doctor_stamp.record_clean_run(booley_dir, tmp_path, deep=False)

    assert health.due_reason(tmp_path) == "no automatic Doctor result"


@pytest.mark.parametrize(
    "finding,age,reason",
    [
        pytest.param(_SANDBOX_MISSING, timedelta(hours=23), None, id="failure-within-a-day"),
        pytest.param(
            _SANDBOX_MISSING,
            timedelta(hours=25),
            "automatic Doctor result expired",
            id="failure-after-a-day",
        ),
        pytest.param(_REVIEW_PENDING, timedelta(days=2), None, id="upgrade-review-is-weekly"),
    ],
)
def test_unhealthy_result_cadence(tmp_path, finding, age, reason):
    _project(tmp_path)
    _publish(tmp_path, finding)

    assert health.due_reason(tmp_path, now=datetime.now(tz=UTC) + age) == reason


@pytest.mark.parametrize(
    "files,reason",
    [
        pytest.param(["booley.toml"], "booley.toml", id="config"),
        pytest.param(["runtime/upgrade_review.json"], "upgrade review", id="upgrade-review"),
        pytest.param(
            ["tests.toml", "configs.toml", "booley.toml", "doctor-waivers.toml"],
            "booley.toml, doctor-waivers.toml, tests.toml, +1 more",
            id="ordered-and-bounded",
        ),
    ],
)
def test_changed_inputs_invalidate_and_are_named(tmp_path, files, reason):
    directory = _project(tmp_path)
    _publish(tmp_path)
    for name in files:
        edited = directory / name
        edited.parent.mkdir(parents=True, exist_ok=True)
        edited.write_text("changed", encoding="utf-8")

    assert health.due_reason(tmp_path) == f"Doctor inputs changed: {reason}"


def test_fingerprint_ignores_project_mount_basename(tmp_path: Path):
    host = tmp_path / "host-project"
    host.mkdir()
    directory = _project(host)
    (host / "design.core").write_text("project core")
    (directory / "cores").mkdir()
    (directory / "cores" / "design.core").write_text("Booley core")
    sandbox = tmp_path / "work"
    _mounted_view(host, sandbox)
    host_fingerprint = health.compute_fingerprint(resolve_booley_dir(host), host)
    reset_cache()
    sandbox_fingerprint = health.compute_fingerprint(resolve_booley_dir(sandbox), sandbox)

    assert host_fingerprint == sandbox_fingerprint, (
        "identical mounted inputs must share a fingerprint"
    )


def test_core_digest_distinguishes_entry_boundaries(tmp_path: Path):
    root = tmp_path / "project"
    root.mkdir()
    directory = _project(root)
    first = root / "a.core"
    second = root / "b.core"
    first.write_bytes(b"A")
    second.write_bytes(b"B")
    before = health.compute_fingerprint(directory, root)
    first.unlink()
    second.unlink()
    joined = root / ("a.core" + hashlib.sha256(b"A").hexdigest() + "project") / "b.core"
    joined.parent.mkdir(parents=True)
    joined.write_bytes(b"B")

    assert health.compute_fingerprint(directory, root) != before, (
        "different core collections must have different fingerprints"
    )


@pytest.mark.parametrize("mutation", ["edit", "add", "delete", "rename", "origin"])
def test_core_digest_tracks_authored_changes(tmp_path, mutation):
    directory = _project(tmp_path)
    (directory / "cores").mkdir()
    core = tmp_path / "design.core"
    core.write_text("first")
    before = health.compute_fingerprint(directory, tmp_path)
    if mutation == "edit":
        core.write_text("second")
    elif mutation == "add":
        (tmp_path / "added.core").write_text("first")
    elif mutation == "delete":
        core.unlink()
    elif mutation == "rename":
        core.rename(tmp_path / "renamed.core")
    else:
        core.rename(directory / "cores" / "design.core")
    assert health.compute_fingerprint(directory, tmp_path) != before


def test_core_origins_with_equal_relative_paths_remain_distinct(tmp_path):
    directory = _project(tmp_path)
    (directory / "cores").mkdir()
    project_core = tmp_path / "design.core"
    booley_core = directory / "cores" / "design.core"
    project_core.write_text("project")
    booley_core.write_text("booley")
    before = health.compute_fingerprint(directory, tmp_path)
    project_core.write_text("booley")
    booley_core.write_text("project")
    assert health.compute_fingerprint(directory, tmp_path) != before


def test_fingerprint_labels_cover_every_input(tmp_path):
    directory = _project(tmp_path)
    # private: the label table is the only list of named inputs, and reaching each label
    # through ``due_reason`` takes one edit per input.
    assert set(health.compute_fingerprint(directory, tmp_path)) == set(health._INPUT_LABELS)


def test_configs_toml_changes_only_by_presence(tmp_path):
    directory = _project(tmp_path)
    configs = directory / "configs.toml"
    configs.write_text("one")
    present = health.compute_fingerprint(directory, tmp_path)
    configs.write_text("two")
    assert health.compute_fingerprint(directory, tmp_path) == present
    configs.unlink()
    assert health.compute_fingerprint(directory, tmp_path) != present


@pytest.mark.parametrize("change", ["missing", "extra", "malformed", "absent"])
def test_incompatible_fingerprints_use_safe_generic_reason(tmp_path, change):
    directory = _project(tmp_path)
    document = _publish(tmp_path)
    recorded = document["fingerprint"]
    if change == "missing":
        del recorded["booley_toml_sha256"]
    elif change == "extra":
        recorded["/secret/hostile-name"] = "secret content"
    elif change == "malformed":
        document["fingerprint"] = ["/secret/hostile-name"]
    else:
        del document["fingerprint"]
    health.report_path(directory).write_text(json.dumps(document))
    assert health.due_reason(tmp_path) == "Doctor inputs changed"


@pytest.mark.parametrize("health_evidence", [True, False], ids=["runtime", "smoke"])
def test_only_a_manual_run_with_health_evidence_replaces_the_status(tmp_path, health_evidence):
    _project(tmp_path)
    previous = _publish(tmp_path, _SANDBOX_MISSING)
    result = doctor.DoctorRunResult(
        counts={"pass": 3, "fail": 0, "warn": 0, "waived": 0, "note": 0, "skip": 0},
        findings=(DiagnosticFinding(Severity.PASS, "environment healthy"),),
        exit_code=0,
        health_evidence=health_evidence,
    )

    payload = doctor.record_manual_result(tmp_path, result)

    if health_evidence:
        assert payload is not None and payload["clean"] is True
        assert payload["trigger"] == "manual-doctor"
        assert "clean" in health_presentation.current_summary(tmp_path)
    else:
        assert payload is None
        assert health.load_report(tmp_path) == previous


def test_changed_summary_is_consumed_once_per_channel(tmp_path: Path):
    _project(tmp_path)
    report = _publish(tmp_path, _SANDBOX_MISSING)
    announcements = health.state_dir(tmp_path / ".booley") / "announcements.json"
    announcements.write_text(json.dumps({"ntfy": report["finding_hash"]}))

    first = health_presentation.consume_changed_summary(tmp_path, channel="mcp", issues_only=True)
    second = health_presentation.consume_changed_summary(tmp_path, channel="mcp", issues_only=True)
    other = health_presentation.consume_changed_summary(
        tmp_path, channel="runner", issues_only=True
    )

    assert first is not None and "1 FAIL" in first
    assert second is None
    assert other == first
    assert json.loads(announcements.read_text())["ntfy"] == report["finding_hash"]


def test_launch_skips_when_current(tmp_path: Path, monkeypatch):
    _project(tmp_path)
    _publish(tmp_path)
    launches = record_module_launches(monkeypatch, "booley.harness.auto_doctor")

    assert auto_doctor.launch(tmp_path) == "current"
    assert launches == []


def test_launch_starts_detached_worker_when_due(tmp_path: Path, monkeypatch):
    _project(tmp_path)
    spawned = []
    monkeypatch.setattr(auto_doctor.subprocess, "Popen", lambda *a, **k: spawned.append((a, k)))

    assert auto_doctor.launch(tmp_path) == "started"
    assert spawned[0][1]["start_new_session"] is True
    assert "booley.harness.auto_doctor" in spawned[0][0][0]


@pytest.mark.parametrize("change", [False, True], ids=["quiet", "changed-during-run"])
def test_run_if_due_records_a_whole_run_and_reruns_after_a_change(tmp_path, monkeypatch, change):
    """A sign-in mid-run cannot start its own run under the lock; this worker reruns."""
    runtime_setup(tmp_path, monkeypatch, inside=False)
    changes = ["agent app changed"] if change else []

    def sign_in_during_first_command(_argv, _env):
        if changes:
            health.invalidate(tmp_path, reason=changes.pop())

    answer_doctor_commands(monkeypatch, sign_in_during_first_command)
    progress: list[str] = []

    report = auto_doctor.run_if_due(tmp_path, trigger="test", progress=progress.append)

    assert report is not None and report == health.load_report(tmp_path)
    assert report["trigger"] == "test"
    booley_dir = tmp_path / ".booley"
    assert "Booley Doctor" in health.transcript_path(booley_dir).read_text(encoding="utf-8")
    assert progress[0] == "starting (no automatic Doctor result)"
    assert "host/project checks" in progress
    assert progress[-1].startswith("completed in ") and "transcript: " in progress[-1]
    assert sum(line.startswith("starting (") for line in progress) == (2 if change else 1)
    assert auto_doctor.run_if_due(tmp_path, trigger="test") is None
    assert health.due_reason(tmp_path) is None


def test_containment_alias_core_exclusion(tmp_path, monkeypatch):
    root = tmp_path / "checkout"
    selected = tmp_path / "selected"
    alias = root / "data-alias"
    for directory in (selected, alias):
        directory.mkdir(parents=True)
    core = alias / "generated.core"
    core.write_text("first")
    original = Path.samefile
    calls = []

    def samefile(path, other):
        if {path, Path(other)} == {selected, alias}:
            calls.append(path)
            return True
        return original(path, other)

    monkeypatch.setattr(Path, "samefile", samefile)
    before = health.compute_fingerprint(selected, root)
    core.write_text("second")
    assert health.compute_fingerprint(selected, root) == before
    assert calls


def test_containment_checkout_core_symlink_remains_fingerprinted(tmp_path):
    root = tmp_path / "checkout"
    root.mkdir()
    selected = tmp_path / "selected"
    selected.mkdir()
    core = selected / "generated.core"
    core.write_text("first")
    (root / "duplicate.core").symlink_to(core)
    before = health.compute_fingerprint(selected, root)
    core.write_text("second")
    assert health.compute_fingerprint(selected, root) != before
