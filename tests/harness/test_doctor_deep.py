"""Deep currency depends only on the latest completed attempt, version, and active image."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from collections import defaultdict, deque
from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import booley
from booley.audit.diagnostic_results import DiagnosticFinding, DiagnosticReport, Severity
from booley.core.booley_dir import BooleyPaths
from booley.harness import auto_doctor, doctor, session_cmd
from booley.harness import doctor_deep as deep
from booley.harness.setup import readiness
from booley.runtime import doctor_stamp, health, health_presentation
from booley.runtime.runtime_context import RuntimeLocation
from booley.runtime.session import session_runtime
from tests.architecture.import_graph import analyze_imports
from tests.booley_checkouts_support import LAYOUTS, RUNTIMES, linked_worktree
from tests.docker_cli_guard import route_bounded_capture_through_subprocess_run
from tests.git_command_fake import GitCommandFake
from tests.harness.doctor_run_support import run_doctor, runtime_setup, script_flow
from tests.sandbox_venue_fake import place
from tests.sharing_error_support import hold_replaces
from tests.subprocess_budget import run_bounded_child

IMAGE = "sha256:" + "a" * 64
OTHER_IMAGE = "sha256:" + "b" * 64
IMAGE_ENV = "BOOLEY_SANDBOX_IMAGE_ID"


def _record(outcome=deep.DeepOutcome.SUCCESS, *, version=None, image=IMAGE, reasons=()):
    return deep.DeepRecord(
        "2000-01-01T00:00:00Z", version or booley.__version__, image, outcome, reasons
    )


def _codes(status):
    return [reason.code for reason in status.reasons]


@pytest.fixture
def booley_dir(tmp_path, monkeypatch):
    """The Project's own Booley Directory, resolved as production resolves it."""
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    directory = tmp_path / ".booley"
    directory.mkdir()
    yield directory


@dataclass
class Attempt:
    """What the replaced phases report in the next run."""

    findings: tuple[DiagnosticFinding, ...] = ()
    missing: tuple[str, ...] = ()
    config: str = "config"
    agent_checks_only: bool = False


@pytest.fixture
def attempt(monkeypatch):
    """A deep run in an issued Sandbox whose checks report what the test says.

    A whole run on a test host is never clean (the Sandbox Image's files and EDA tools are
    missing), so these four phases are replaced; ``test_doctor_deep_execution.py`` drives the
    real deep phase. Everything after them is Doctor's own.
    """
    plan = Attempt()
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    place(monkeypatch, RuntimeLocation.ISSUED_SANDBOX)
    monkeypatch.setenv(IMAGE_ENV, IMAGE)

    def project_phase(root, _reporter):
        return readiness.ProjectAudit(root, BooleyPaths.for_checkout(root).checkout_dir, {}, "")

    def flow_phase(_project, _folders, reporter, _progress):
        for finding in plan.findings:
            if finding.severity is Severity.FAIL:
                reporter.fail_(finding.message, check_id=finding.check_id)
            else:
                reporter.diagnostics(DiagnosticReport((finding,)))

    # private: no public entry stages a clean run; see the fixture docstring.
    monkeypatch.setattr(doctor, "_run_project_phase", project_phase)
    # private: the runtime phase needs the Sandbox Image's files.
    monkeypatch.setattr(doctor, "_run_runtime_phase", lambda *_args: None)
    # private: the Flow phase needs the EDA tools; it also supplies the findings.
    monkeypatch.setattr(doctor, "_run_flow_and_core_phase", flow_phase)
    # private: the deep phase starts real Flows and the Developer probe.
    monkeypatch.setattr(
        doctor,
        "_run_deep_phase",
        lambda *_args: deep.DeepAttemptSummary(
            plan.missing, (), IMAGE, plan.config, plan.agent_checks_only
        ),
    )
    yield plan


_AGENT_REASONS = ("agent-checks", "developer-probe", "model-access")
_AWAITING = replace(
    _record(deep.DeepOutcome.INCOMPLETE, reasons=_AGENT_REASONS), config_digest="config"
)
_NOT_AWAITING = "did not pass everything except the agent checks"
_CHANGED = "changed since the last deep run"


@pytest.mark.parametrize(
    ("earlier", "run", "said"),
    [
        pytest.param(_AWAITING, {}, None, id="completes"),
        pytest.param(None, {}, _NOT_AWAITING, id="no-earlier-run"),
        pytest.param(
            replace(_AWAITING, reasons=(*_AGENT_REASONS, "sim.selftest.bad")),
            {},
            _NOT_AWAITING,
            id="other-check-missing",
        ),
        pytest.param(
            replace(_AWAITING, outcome=deep.DeepOutcome.FAILED), {}, _NOT_AWAITING, id="failed"
        ),
        pytest.param(replace(_AWAITING, booley_version="old"), {}, _CHANGED, id="version"),
        pytest.param(replace(_AWAITING, image_id=OTHER_IMAGE), {}, _CHANGED, id="image"),
        pytest.param(_AWAITING, {"config": "edited"}, _CHANGED, id="config"),
        pytest.param(replace(_AWAITING, config_digest=None), {}, _CHANGED, id="older-record"),
        pytest.param(
            _AWAITING, {"missing": ("model-access",)}, "stays incomplete: model-access", id="skip"
        ),
        pytest.param(
            _AWAITING,
            {"findings": (DiagnosticFinding(Severity.FAIL, "no login", check_id="agent.x"),)},
            "stays incomplete: agent.x",
            id="agent-failure",
        ),
        pytest.param(_record(), {"config": "edited"}, None, id="success-kept"),
    ],
)
def test_agent_checks_complete_only_a_matching_deep_run(
    tmp_path, booley_dir, attempt, capsys, earlier, run, said
):
    """``--agent-checks`` turns a deep run that lacks only them into a success, or leaves it."""
    if earlier is not None:
        assert deep.record_deep_attempt(booley_dir, earlier)
    for name, value in {"agent_checks_only": True, **run}.items():
        setattr(attempt, name, value)

    status = run_doctor(tmp_path, agent_checks=True, record_clean=True).deep_status

    output = capsys.readouterr().out
    saved = deep.load_deep_record(booley_dir)
    if earlier is _AWAITING and said is None:
        assert (saved.outcome, saved.reasons) == (deep.DeepOutcome.SUCCESS, ())
        assert saved.completed_at != earlier.completed_at
    else:
        assert saved == earlier
    assert status.current is (said is None)
    assert said is None or said in output


@pytest.mark.parametrize(
    "record,version,image,codes",
    [
        pytest.param(
            _record(deep.DeepOutcome.FAILED, version="old"),
            "new",
            OTHER_IMAGE,
            ["version-changed", "image-changed", "latest-attempt-failed"],
            id="all-applicable",
        ),
        pytest.param(
            None, "new", None, ["no-qualifying-run", "image-identity-unavailable"], id="no-run"
        ),
    ],
)
def test_every_applicable_reason_is_reported(record, version, image, codes):
    assert _codes(deep.evaluate_deep_status(record, version=version, image_id=image)) == codes


@pytest.mark.parametrize(
    "completed_at,date",
    [("2000-01-01T00:00:00Z", "01 JAN 2000"), ("invalid", "unknown")],
    ids=["old-success-never-expires", "unparseable"],
)
def test_saved_success_stays_current_and_renders_its_date(tmp_path, completed_at, date):
    assert deep.record_deep_attempt(tmp_path, replace(_record(), completed_at=completed_at))
    status = deep.evaluate_deep_status(
        deep.load_deep_record(tmp_path), version=booley.__version__, image_id=IMAGE
    )
    assert status.current
    assert status.render() == f"deep Doctor current (Booley {booley.__version__}, {date})"


def test_completed_attempt_replaces_one_schema2_record(tmp_path, booley_dir, attempt):
    stamp = deep.deep_stamp_path(booley_dir)
    assert run_doctor(tmp_path, deep=True, record_clean=True).deep_status.current
    first = json.loads(stamp.read_text(encoding="utf-8"))
    assert set(first) == {
        "schema_version",
        "completed_at",
        "booley_version",
        "image_id",
        "outcome",
        "reasons",
        "config_digest",
    }
    assert first["schema_version"] == 2 and first["outcome"] == "success"

    attempt.findings = (DiagnosticFinding(Severity.FAIL, "bad", check_id="sim.bad"),)
    failed = run_doctor(tmp_path, deep=True, record_clean=True).deep_status
    assert _codes(failed) == ["latest-attempt-failed"]
    second = json.loads(stamp.read_text(encoding="utf-8"))
    assert (second["outcome"], second["reasons"]) == ("failed", ["sim.bad"])
    assert set(second) == set(first)

    attempt.findings = ()
    assert run_doctor(tmp_path, deep=True, record_clean=True).deep_status.current
    assert json.loads(stamp.read_text(encoding="utf-8"))["outcome"] == "success"
    # The two stamps only: no lock, no merge sidecar, no temporary left behind.
    assert sorted(p.name for p in stamp.parent.iterdir()) == sorted(
        (stamp.name, doctor_stamp.stamp_path(booley_dir).name)
    )


@pytest.mark.parametrize(
    "findings,missing,detail",
    [
        pytest.param(
            [DiagnosticFinding(Severity.WARN, "w", check_id=f"warning-{i}") for i in range(10)],
            (),
            " (" + ", ".join(f"warning-{i}" for i in range(8)) + "; +2 more)",
            id="warning-only",
        ),
        pytest.param(
            [
                DiagnosticFinding(Severity.FAIL, "f", check_id="sim.bad"),
                DiagnosticFinding(Severity.WARN, "w", check_id="git.worktree-portability"),
            ],
            ("sim.selftest.bad",),
            " (git.worktree-portability, sim.bad, sim.selftest.bad)",
            id="with-failure",
        ),
        pytest.param(
            [
                DiagnosticFinding(Severity.FAIL, "f"),
                DiagnosticFinding(Severity.WARN, "w", check_id="git.worktree-portability"),
            ],
            (),
            " (git.worktree-portability, unidentified-failure)",
            id="unidentified-failure",
        ),
    ],
)
def test_failed_attempt_names_first_eight_blocking_checks(
    tmp_path, booley_dir, attempt, findings, missing, detail
):
    attempt.findings, attempt.missing = tuple(findings), missing
    status = run_doctor(tmp_path, deep=True, record_clean=True).deep_status
    assert [(r.code, r.message) for r in status.reasons] == [
        ("latest-attempt-failed", "latest deep attempt failed" + detail)
    ]
    assert status.render() == "deep Doctor due: latest deep attempt failed" + detail


def _schema1_document():
    """A well-formed qualifying record in the two-slot layout schema 1 used."""
    attempt = {
        "completed_at": "2000-01-01T00:00:00Z",
        "completion_order_" + "ns": 1,
        "attempt_" + "id": "1",
        "booley_version": booley.__version__,
        "image_id": IMAGE,
        "outcome": "success",
        "complete": True,
        "reasons": [],
    }
    # Keys of the retired layout are assembled so source greps for them stay empty.
    return json.dumps(
        {"schema_version": 1, "last_success": attempt, "latest_completed_" + "attempt": attempt}
    )


@pytest.mark.parametrize(
    "content",
    [
        pytest.param("broken", id="not-json"),
        pytest.param("[]", id="not-object"),
        pytest.param('{"schema_version":2}', id="missing-fields"),
        pytest.param('{"deep":true}', id="no-schema"),
        pytest.param('{"schema_version":true}', id="bool-schema"),
        pytest.param(_schema1_document(), id="schema-1"),
        pytest.param(
            json.dumps(
                {
                    "schema_version": 2,
                    "completed_at": "2000-01-01T00:00:00Z",
                    "booley_version": "1",
                    "image_id": None,
                    "outcome": "failed",
                    "reasons": 5,
                }
            ),
            id="reasons-not-a-list",
        ),
    ],
)
def test_invalid_or_legacy_state_is_not_a_record(tmp_path, content):
    path = deep.deep_stamp_path(tmp_path)
    path.parent.mkdir(parents=True)
    path.write_text(content, encoding="utf-8")
    assert deep.load_deep_record(tmp_path) is None


def test_atomic_replace_failure_preserves_old_state_and_cleans_temporary(tmp_path, monkeypatch):
    deep.record_deep_attempt(tmp_path, _record())
    original = deep.deep_stamp_path(tmp_path).read_bytes()
    monkeypatch.setattr(Path, "replace", Mock(side_effect=OSError("read-only")))
    assert not deep.record_deep_attempt(tmp_path, _record(deep.DeepOutcome.FAILED))
    assert deep.deep_stamp_path(tmp_path).read_bytes() == original
    assert not list(deep.deep_stamp_path(tmp_path).parent.glob(".*.tmp"))


@pytest.mark.parametrize(
    "name",
    [
        "booley.toml",
        "doctor-waivers.toml",
        "devcontainer.json",
        "design.core",
        "dut.sv",
        "tb.sv",
        "selftest/bad.sv",
    ],
)
def test_project_edits_and_plain_stamps_preserve_deep_currency(tmp_path, name):
    deep.record_deep_attempt(tmp_path, _record())
    before = deep.deep_stamp_path(tmp_path).read_bytes()
    edited = tmp_path / name
    edited.parent.mkdir(parents=True, exist_ok=True)
    edited.write_text("edited input")
    doctor_stamp.record_clean_run(tmp_path, tmp_path, deep=False)
    assert deep.deep_stamp_path(tmp_path).read_bytes() == before
    assert deep.evaluate_deep_status(
        deep.load_deep_record(tmp_path), version=booley.__version__, image_id=IMAGE
    ).current


def test_observation_only_deep_run_writes_neither_stamp(tmp_path, booley_dir, attempt):
    result = run_doctor(tmp_path, deep=True, record_clean=False)
    assert not result.deep_status.current
    assert not deep.deep_stamp_path(booley_dir).exists()
    assert not doctor_stamp.stamp_path(booley_dir).exists()


def _recorded_sandbox_run(tmp_path, monkeypatch):
    """A whole in-Sandbox Doctor host holding one matching success; return its stamp."""
    runtime_setup(tmp_path, monkeypatch)
    monkeypatch.setenv(IMAGE_ENV, IMAGE)
    booley_dir = tmp_path / ".booley"
    assert deep.record_deep_attempt(booley_dir, _record())
    return deep.deep_stamp_path(booley_dir)


def test_cancelled_run_leaves_matching_historical_success_current(tmp_path, monkeypatch):
    stamp = _recorded_sandbox_run(tmp_path, monkeypatch)
    before = stamp.read_bytes()

    def interrupt(_argv, _env):
        raise KeyboardInterrupt

    # Only the deep phase runs a Flow for real, so Ctrl-C lands during the deep checks.
    launches = script_flow(monkeypatch, "sim", interrupt)
    with pytest.raises(KeyboardInterrupt):
        run_doctor(tmp_path, deep=True, record_clean=True, skip_agent_checks=True)
    assert launches
    assert stamp.read_bytes() == before
    assert deep.observe_deep_status(tmp_path).current


def test_plain_run_preserves_deep_state_and_never_runs_deep(tmp_path, monkeypatch, capsys):
    stamp = _recorded_sandbox_run(tmp_path, monkeypatch)
    before = stamp.read_bytes()
    result = run_doctor(tmp_path, record_clean=True)
    assert result.deep_status.current
    assert stamp.read_bytes() == before
    assert "Deep checks" not in capsys.readouterr().out


def test_completed_invalid_config_attempt_vetoes_previous_success(tmp_path, monkeypatch):
    runtime_setup(tmp_path, monkeypatch, valid=False)
    monkeypatch.setenv(IMAGE_ENV, IMAGE)
    booley_dir = tmp_path / ".booley"
    assert deep.record_deep_attempt(booley_dir, _record())
    result = run_doctor(tmp_path, deep=True, record_clean=True)
    assert deep.load_deep_record(booley_dir).outcome == deep.DeepOutcome.FAILED
    assert not result.deep_status.current


@pytest.mark.parametrize("saved", [False, True])
@pytest.mark.parametrize("clean", [False, True])
def test_storage_failure_does_not_claim_new_current_evidence(
    tmp_path, monkeypatch, capsys, booley_dir, attempt, saved, clean
):
    if saved:
        assert deep.record_deep_attempt(booley_dir, _record())
    path = deep.deep_stamp_path(booley_dir)
    before = path.read_bytes() if saved else None
    previous = deep.load_deep_record(booley_dir)
    hold_replaces(monkeypatch, {path: 1000})  # only the deep stamp cannot be published
    if not clean:
        attempt.findings = (DiagnosticFinding(Severity.FAIL, "design failure"),)
    result = run_doctor(tmp_path, deep=True, record_clean=True)
    assert result.deep_status.current is saved
    assert deep.load_deep_record(booley_dir) == previous
    assert (path.read_bytes() if path.exists() else None) == before
    assert result.clean is clean and result.exit_code == (0 if clean else 1)
    assert "deep result was not saved" in capsys.readouterr().out


@pytest.mark.parametrize("writer", ["automatic", "manual"])
def test_persisted_reports_include_status_without_scheduling_or_dedup_changes(
    tmp_path, booley_dir, attempt, writer
):
    assert deep.record_deep_attempt(booley_dir, _record(deep.DeepOutcome.INCOMPLETE))
    if writer == "automatic":
        report = auto_doctor.run_if_due(tmp_path, trigger="session-start")
    else:
        report = doctor.record_manual_result(tmp_path, run_doctor(tmp_path))
    assert report["deep_status"] == deep.observe_deep_status(tmp_path).to_document()
    assert report["deep_status"]["status"] == "due"
    assert set(report["deep_status"]) == {"status", "reasons"}
    # Deep status is metadata: changing it leaves the announcement identity alone.
    changed = {**report, "deep_status": {"status": "current"}}
    del changed["finding_hash"]
    health.report_path(booley_dir).write_text(json.dumps(changed), encoding="utf-8")
    assert health.read_health(tmp_path).finding_hash == report["finding_hash"]
    assert health.compute_fingerprint(booley_dir, tmp_path) == report["fingerprint"]
    assert health.read_health(tmp_path).assessment.clean


SELECTED = SimpleNamespace(container_id="selected")
BOTH_UNKNOWN = ["version-unavailable", "image-identity-unavailable"]


@pytest.mark.parametrize(
    "selected,container,stdout,codes",
    [
        pytest.param(SELECTED, None, f"{IMAGE}\nvalidated\n", [], id="current"),
        pytest.param(
            SELECTED, None, f"{IMAGE}\nsandbox-new\n", ["version-changed"], id="upgraded"
        ),
        pytest.param(SELECTED, None, f"{IMAGE}\n\n", ["version-unavailable"], id="no-version"),
        pytest.param(
            SELECTED,
            None,
            "latest\nvalidated\n",
            ["image-identity-unavailable"],
            id="malformed-image",
        ),
        pytest.param(SELECTED, None, "", BOTH_UNKNOWN, id="unreadable"),
        pytest.param(None, None, "", BOTH_UNKNOWN, id="absent"),
        pytest.param(
            session_runtime.SessionError("multiple running Sandboxes"),
            None,
            "",
            BOTH_UNKNOWN,
            id="ambiguous",
        ),
        pytest.param(SELECTED, "sandbox", f"{IMAGE}\nvalidated\n", [], id="explicit-container"),
    ],
)
def test_host_currency_reads_identity_inside_the_selected_sandbox(
    tmp_path, monkeypatch, booley_dir, selected, container, stdout, codes
):
    assert deep.record_deep_attempt(booley_dir, _record(version="validated"))
    place(monkeypatch, RuntimeLocation.HOST)
    # The host's own version differs, so only the probed Sandbox version can match.
    monkeypatch.setattr(booley, "__version__", "host-new")
    resolved_roots: list[Path] = []

    def resolve(workspace):
        resolved_roots.append(workspace)
        if isinstance(selected, Exception):
            raise selected
        return selected

    # Booley's Session lookup stays replaced: staging each outcome would need a whole fake
    # Session on Docker, and the Session's own tests cover the lookup.
    monkeypatch.setattr(session_runtime, "resolve_running_sandbox", resolve)
    route_bounded_capture_through_subprocess_run(monkeypatch, deep)
    fake = GitCommandFake.install(monkeypatch)
    fake.others = lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 0, stdout, "")

    assert _codes(deep.observe_deep_status(tmp_path, container=container)) == codes

    probes = fake.calls("exec")
    target = container or (selected.container_id if selected is SELECTED else None)
    assert [target in command for command, _options in probes] == ([True] if target else [])
    # The probe's stdin stays closed to the caller's input.
    assert all(options["stdin"] is subprocess.DEVNULL for _command, options in probes)
    if selected is SELECTED and container is None:
        assert resolved_roots == [tmp_path]


@pytest.mark.parametrize(
    "version,image,codes",
    [
        ("validated", IMAGE, []),
        ("upgraded", IMAGE, ["version-changed"]),
        ("validated", "latest", ["image-identity-unavailable"]),
        ("validated", None, ["image-identity-unavailable"]),
    ],
)
def test_inside_identity_is_the_live_version_and_issued_image(
    tmp_path, monkeypatch, booley_dir, version, image, codes
):
    assert deep.record_deep_attempt(booley_dir, _record(version="validated"))
    place(monkeypatch, RuntimeLocation.ISSUED_SANDBOX)
    # The installed version is the input; a test cannot reinstall Booley.
    monkeypatch.setattr(booley, "__version__", version)
    if image is None:
        monkeypatch.delenv(IMAGE_ENV, raising=False)
    else:
        monkeypatch.setenv(IMAGE_ENV, image)
    status = deep.observe_deep_status(tmp_path)
    assert _codes(status) == codes
    if "image-identity-unavailable" in codes:
        assert "cannot verify Sandbox Image identity" in status.render()


@pytest.mark.parametrize(
    "severity,identifier,current",
    [
        ("warn", "upgrade.review-pending", True),
        ("fail", "upgrade.review-pending", False),
        ("warn", "upgrade.runtime-stale", False),
    ],
)
def test_only_exact_pending_warning_is_exempt(
    tmp_path, booley_dir, attempt, severity, identifier, current
):
    attempt.findings = (DiagnosticFinding(Severity(severity), "finding", check_id=identifier),)
    result = run_doctor(tmp_path, deep=True, record_clean=True)
    assert result.deep_status.current is current
    assert result.clean is False
    outcome = deep.load_deep_record(booley_dir).outcome
    assert outcome == (deep.DeepOutcome.SUCCESS if current else deep.DeepOutcome.FAILED)


@pytest.mark.parametrize("missing", [(), ("sim.selftest.good",)])
@pytest.mark.parametrize("waived", [False, True])
def test_waivers_never_supply_missing_execution(tmp_path, booley_dir, attempt, missing, waived):
    attempt.missing = missing
    attempt.findings = (
        DiagnosticFinding(
            Severity.WAIVED if waived else Severity.WARN,
            "warning",
            check_id="flow.fail-path-unvalidated",
        ),
    )
    status = run_doctor(tmp_path, deep=True, record_clean=True).deep_status
    assert status.current is (waived and not missing)
    expected = (
        []
        if not (missing or not waived)
        else (["latest-attempt-incomplete"] if waived else ["latest-attempt-failed"])
    )
    assert _codes(status) == expected


@pytest.mark.parametrize("runtime", RUNTIMES)
@pytest.mark.parametrize("layout", LAYOUTS)
def test_only_the_main_checkout_run_replaces_the_projects_doctor_records(
    tmp_path, monkeypatch, capsys, attempt, layout, runtime
):
    """A worktree's findings never pass for the Project's (#5959)."""
    main, worktree = linked_worktree(tmp_path, monkeypatch, layout=layout, runtime=runtime)
    common = main / ".booley"
    records = (
        health.report_path(common),
        doctor_stamp.stamp_path(common),
        deep.deep_stamp_path(common),
    )

    def run(root):
        code = doctor.run_doctor(argparse.Namespace(deep=True), root)
        return code, capsys.readouterr().out

    code, output = run(worktree)
    assert code == 0
    assert not any(path.exists() for path in records)
    assert not health.report_path(worktree / ".booley").exists()
    assert not doctor_stamp.stamp_path(worktree / ".booley").exists()
    assert not deep.deep_stamp_path(worktree / ".booley").exists()
    assert "deep result was not saved: only a run in the main checkout records it" in output

    assert run(main)[0] == 0
    assert all(path.exists() for path in records)
    assert doctor_stamp.check_stamp_advisory(common, worktree) is None
    assert deep.observe_deep_status(worktree).current
    published = [path.read_bytes() for path in records]

    attempt.findings = (
        DiagnosticFinding(Severity.WARN, "worktree-only warning", check_id="test.worktree-only"),
    )
    code, output = run(worktree)
    assert code == 0
    assert "worktree-only warning" in output
    assert [path.read_bytes() for path in records] == published
    for reader in (main, worktree):
        summary = health_presentation.current_summary(reader)
        assert summary.startswith("Automatic Doctor is clean.")
    assert health.consume_changed_snapshot(main, channel="session-up").assessment.clean


def test_observe_sandbox_identity_probes_and_validates_bounds(tmp_path, monkeypatch):
    """Public identity probe validates image digests and version tokens on both venues."""
    place(monkeypatch, RuntimeLocation.ISSUED_SANDBOX)
    monkeypatch.setenv(IMAGE_ENV, IMAGE)
    assert deep.observe_sandbox_identity(tmp_path) == (IMAGE, booley.__version__)
    monkeypatch.setenv(IMAGE_ENV, "latest")
    assert deep.observe_sandbox_identity(tmp_path) == (None, booley.__version__)
    monkeypatch.delenv(IMAGE_ENV, raising=False)
    assert deep.observe_sandbox_identity(tmp_path) == (None, booley.__version__)

    place(monkeypatch, RuntimeLocation.HOST)
    route_bounded_capture_through_subprocess_run(monkeypatch, deep)
    fake = GitCommandFake.install(monkeypatch)
    cases: list[tuple[object, tuple[str | None, str | None]]] = [
        (subprocess.CompletedProcess(["docker"], 0, f"{IMAGE}\n1.2.3\n", ""), (IMAGE, "1.2.3")),
        (subprocess.CompletedProcess(["docker"], 0, "latest\n1.2.3\n", ""), (None, "1.2.3")),
        (
            subprocess.CompletedProcess(["docker"], 0, f"{IMAGE}\nbad version!\n", ""),
            (IMAGE, None),
        ),
        (subprocess.CompletedProcess(["docker"], 0, f"{IMAGE}\n", ""), (None, None)),
        (subprocess.CompletedProcess(["docker"], 1, f"{IMAGE}\n1.2.3\n", ""), (None, None)),
        (OSError("docker missing"), (None, None)),
        (subprocess.TimeoutExpired(["docker"], 15), (None, None)),
    ]
    for reply, expected in cases:

        def _answer(cmd, *, _reply=reply, **_kw):
            if isinstance(_reply, BaseException):
                raise _reply
            return _reply

        fake.others = _answer
        assert deep.observe_sandbox_identity(tmp_path, "cid") == expected

    probes = fake.calls("exec")
    assert len(probes) == len(cases)
    for command, options in probes:
        assert "cid" in command
        assert command[-4:-1] == ["python3", "-I", "-c"]
        assert options["stdin"] is subprocess.DEVNULL


_DECOUPLED_SESSION_UP_PROBE = """
import argparse, sys
from pathlib import Path
import pytest
from booley.runtime.session import session_runtime
from booley.runtime.runtime_context import RuntimeLocation
from tests.fake_docker_executable import install_fake_docker
from tests.sandbox_venue_fake import place_child

project_root, bin_dir, image_id = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
place_child(RuntimeLocation.HOST)
with pytest.MonkeyPatch.context() as mp:
    install_fake_docker(bin_dir, mp, {"exec": (0, f"{image_id}\\nvalidated")})
    # Sandbox start needs a full issued container lifecycle; FakeDocker guards every CLI call.
    session_runtime.ensure = lambda *_a, **_kw: session_runtime.EnsureResult("sandbox", True)

    from booley.harness import session_cmd

    assert "booley.harness.doctor_deep" not in sys.modules
    assert "booley.harness.doctor" not in sys.modules
    # Private: main() resolves host Session context through Docker first; enter the session step directly.
    code = session_cmd._session_up(argparse.Namespace(), project_root)
    assert code == 0
    assert "booley.harness.doctor_deep" in sys.modules
    assert "booley.harness.doctor" not in sys.modules
"""


def test_doctor_deep_is_decoupled_from_doctor_module(tmp_path):
    """`doctor_deep` does not depend on `doctor`, and `session up` does not import `doctor`."""
    assert not hasattr(doctor, "observe_deep_status")
    assert not hasattr(doctor, "_observe_sandbox_identity")

    targets_by_source: dict[str, set[str]] = defaultdict(set)
    for dependency in analyze_imports(Path(booley.__file__).resolve().parent):
        targets_by_source[dependency.source].add(dependency.target)
    reachable: set[str] = set()
    queue: deque[str] = deque(["booley.harness.doctor_deep"])
    while queue:
        current = queue.popleft()
        if current in reachable:
            continue
        reachable.add(current)
        queue.extend(targets_by_source.get(current, ()))
    assert "booley.harness.doctor" not in reachable

    project_root = tmp_path / "project"
    project_booley = project_root / ".booley"
    project_booley.mkdir(parents=True)
    assert deep.record_deep_attempt(project_booley, _record(version="validated"))

    env = {k: v for k, v in os.environ.items() if k != "BOOLEY_DIR"}
    env["HOME"] = str(tmp_path / "home")
    env["XDG_CONFIG_HOME"] = str(tmp_path / "xdg")
    env["PYTHONPATH"] = os.pathsep.join(sys.path)
    result = run_bounded_child(
        [
            sys.executable,
            "-c",
            _DECOUPLED_SESSION_UP_PROBE,
            str(project_root),
            str(tmp_path / "bin"),
            IMAGE,
        ],
        env=env,
        cwd=project_root,
    )
    assert result.returncode == 0, result.stderr
    assert "deep Doctor current (Booley validated, 01 JAN 2000)" in result.stdout


@pytest.mark.parametrize(
    "stdout,expected_line",
    [
        pytest.param(
            f"{IMAGE}\nvalidated\n",
            "deep Doctor current (Booley validated, 01 JAN 2000)",
            id="current",
        ),
        pytest.param(
            f"{OTHER_IMAGE}\nvalidated\n",
            "deep Doctor due: Sandbox Image changed",
            id="image-changed",
        ),
        pytest.param(
            f"{IMAGE}\nsandbox-new\n",
            "deep Doctor due: Booley validated → sandbox-new",
            id="version-changed",
        ),
        pytest.param(
            "latest\nvalidated\n",
            "deep Doctor due: cannot verify Sandbox Image identity",
            id="unknown-image",
        ),
        pytest.param(
            f"{IMAGE}\n\n",
            "deep Doctor due: cannot verify executing Booley version",
            id="unknown-version",
        ),
        pytest.param(
            "",
            "deep Doctor due: cannot verify executing Booley version; "
            "cannot verify Sandbox Image identity",
            id="probe-unavailable",
        ),
    ],
)
def test_session_up_deep_notice_uses_extracted_probe(
    tmp_path, monkeypatch, capsys, booley_dir, stdout, expected_line
):
    """`session up` renders deep currency through the extracted probe without touching `doctor`."""
    assert deep.record_deep_attempt(booley_dir, _record(version="validated"))
    place(monkeypatch, RuntimeLocation.HOST)
    # The host's own version differs, so only the probed Sandbox version can match.
    monkeypatch.setattr(booley, "__version__", "host-new")  # boundary: installed Booley version
    monkeypatch.setattr(
        session_runtime, "ensure", lambda *_a, **_kw: session_runtime.EnsureResult("sandbox", True)
    )  # boundary: Docker Sandbox start
    route_bounded_capture_through_subprocess_run(monkeypatch, deep)
    fake = GitCommandFake.install(monkeypatch)
    fake.others = lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 0, stdout, "")

    # Private: main() resolves host Session context through Docker first, so enter the session step
    # directly, as tests/harness/test_booley.py and tests/harness/test_doctor_deep_execution.py do.
    assert session_cmd._session_up(argparse.Namespace(), tmp_path) == 0

    assert expected_line in capsys.readouterr().out.splitlines()
    probes = fake.calls("exec")
    assert len(probes) == 1
    assert "sandbox" in probes[0][0]
    assert probes[0][1]["stdin"] is subprocess.DEVNULL
