"""CLI contracts for scriptable upgrade status and acknowledgment."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import pytest

from booley.core.booley_dir import reset_cache
from booley.harness import incontainer_register, upgrade_cli, upgrade_review
from booley.runtime import sandbox_apply
from booley.runtime.runtime_context import RuntimeLocation
from tests.booley_checkouts_support import LAYOUTS, RUNTIMES, linked_worktree
from tests.sandbox_venue_fake import place


def _project(tmp_path: Path) -> Path:
    booley_dir = tmp_path / ".booley"
    (booley_dir / "runtime").mkdir(parents=True)
    return booley_dir


def _upgrade(project_root: Path, *argv: str) -> int:
    """Run ``booley upgrade <argv>`` through the subcommand's own parser and runner."""
    parser = argparse.ArgumentParser()
    upgrade_cli.add_subparser(parser.add_subparsers(dest="command"))
    return upgrade_cli.run(parser.parse_args(["upgrade", *argv]), project_root)


@pytest.mark.parametrize("stamp", [None, "1.0.0"])
def test_upgrade_status_observes_without_failing(tmp_path: Path, monkeypatch, capsys, stamp):
    booley_dir = _project(tmp_path)
    if stamp:
        (booley_dir / "runtime" / "doctor_stamp.json").write_text(
            json.dumps({"booley_version": stamp}), encoding="utf-8"
        )
    monkeypatch.setattr("booley.__version__", "1.2.3")

    assert _upgrade(tmp_path, "status", "--json") == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["condition"] == ("pending" if stamp else "current")
    assert Path(payload["state_path"]) == upgrade_review.state_path(booley_dir)
    assert _upgrade(tmp_path, "status") == 0
    assert capsys.readouterr().out == (
        "Booley version changed from 1.0.0 to 1.2.3. Invoke /booley-heal.\n"
        if stamp
        else "Booley release review current through 1.2.3.\n"
    )


@pytest.mark.parametrize("json_output", [False, True])
def test_upgrade_acknowledge_reports_compare_and_swap_error(
    tmp_path: Path, monkeypatch, capsys, json_output
) -> None:
    _project(tmp_path)
    monkeypatch.setattr("booley.__version__", "1.2.3")

    assert (
        _upgrade(
            tmp_path,
            "acknowledge",
            "--expected-target",
            "1.2.3",
            *(["--json"] if json_output else []),
        )
        == 2
    )
    output = capsys.readouterr()
    if json_output:
        payload = json.loads(output.out)
        assert payload["acknowledged"] is False
        assert "does not exist" in payload["error"]
    else:
        assert output.err.startswith("ERROR: upgrade review state does not exist")


def test_unknown_upgrade_command_is_rejected(tmp_path: Path, capsys) -> None:
    _project(tmp_path)

    assert upgrade_cli.run(argparse.Namespace(upgrade_command="mystery"), tmp_path) == 2
    assert "unknown upgrade subcommand" in capsys.readouterr().err


def test_human_status_rendering_covers_actionable_conditions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = "/project/runtime/upgrade_review.json"
    current = upgrade_review.ReviewStatus(
        upgrade_review.ReviewCondition.CURRENT, "2.0.0", path, reviewed_through="2.0.0"
    )
    pending = upgrade_review.ReviewStatus(
        upgrade_review.ReviewCondition.PENDING,
        "2.0.0",
        path,
        reviewed_through="1.0.0",
        pending_target="2.0.0",
    )
    stale = upgrade_review.ReviewStatus(
        upgrade_review.ReviewCondition.STALE_RUNTIME,
        "1.0.0",
        path,
        reviewed_through="1.0.0",
        pending_target="2.0.0",
    )
    corrupt = upgrade_review.ReviewStatus(
        upgrade_review.ReviewCondition.CORRUPT, "2.0.0", path, diagnostic="bad JSON"
    )

    assert "current through 2.0.0" in upgrade_cli.render_status(current)
    assert "version changed from 1.0.0 to 2.0.0" in upgrade_cli.render_status(pending)
    stale_text = upgrade_cli.render_status(stale)
    assert stale_text.endswith("then invoke /booley-heal.")
    assert "Recreate the Sandbox first" in stale_text
    assert "run `booley session refresh` on the host" in stale_text
    assert "VS Code" not in stale_text
    assert "headless," not in stale_text
    assert "corrupt: bad JSON" in upgrade_cli.render_status(corrupt)

    place(monkeypatch, RuntimeLocation.HAND_WRITTEN_SANDBOX)
    hand_written_text = upgrade_cli.render_status(stale)
    assert sandbox_apply.HAND_WRITTEN_SANDBOX_STEPS in hand_written_text
    assert "on the host" not in hand_written_text


@pytest.mark.parametrize(
    ("condition", "check_id"),
    [
        (upgrade_review.ReviewCondition.PENDING, "upgrade.review-pending"),
        (upgrade_review.ReviewCondition.STALE_RUNTIME, "upgrade.runtime-stale"),
        (upgrade_review.ReviewCondition.CORRUPT, "upgrade.review-state-corrupt"),
        (upgrade_review.ReviewCondition.UNSUPPORTED, "upgrade.version-unsupported"),
        (upgrade_review.ReviewCondition.UNAVAILABLE, "upgrade.review-state-unavailable"),
    ],
)
def test_status_presentation_centralizes_doctor_check_ids(
    condition: upgrade_review.ReviewCondition, check_id: str
) -> None:
    status = upgrade_review.ReviewStatus(
        condition,
        "2.0.0",
        "/project/runtime/upgrade_review.json",
        reviewed_through="1.0.0",
        pending_target="2.0.0",
        diagnostic="unavailable",
    )

    presentation = upgrade_cli.status_presentation(status)

    assert presentation.doctor_check_id == check_id
    assert presentation.action is not None


@pytest.mark.parametrize("json_output", [False, True])
def test_acknowledge_first_and_repeat_contract(tmp_path, monkeypatch, capsys, json_output):
    from tests.harness.test_upgrade_review import _changelog

    booley_dir = _project(tmp_path)
    monkeypatch.setattr("booley.__version__", "2.0.0")
    monkeypatch.setattr(upgrade_review, "changelog_path", lambda: _changelog(tmp_path))
    upgrade_review.observe(booley_dir, current_version="1.0.0")
    upgrade_review.observe(booley_dir, current_version="2.0.0")
    args = ["acknowledge", "--expected-target", "2.0.0"] + (["--json"] if json_output else [])
    assert _upgrade(tmp_path, *args) == 0
    first = capsys.readouterr().out
    before = upgrade_review.state_path(booley_dir).read_bytes()
    assert _upgrade(tmp_path, *args) == 0
    repeated = capsys.readouterr().out
    assert upgrade_review.state_path(booley_dir).read_bytes() == before
    if json_output:
        assert json.loads(first) == json.loads(repeated)
        assert "already_current" not in json.loads(repeated)
    else:
        assert "already current" not in first
        assert "already current through 2.0.0" in repeated
    upgrade_review.observe(booley_dir, current_version="3.0.0")
    assert _upgrade(tmp_path, *args) == 2
    output = capsys.readouterr()
    assert "pending target changed" in (output.out if json_output else output.err)


@pytest.mark.parametrize("runtime", RUNTIMES)
@pytest.mark.parametrize("layout", LAYOUTS)
def test_acknowledge_from_worktree_clears_main_review(
    tmp_path: Path, monkeypatch, capsys, layout, runtime
) -> None:
    """The upgrade review is Common Booley State: one record serves every checkout."""
    main, worktree = linked_worktree(tmp_path, monkeypatch, layout=layout, runtime=runtime)
    common = main / ".booley"
    (common / "runtime").mkdir(exist_ok=True)
    (common / "runtime" / "doctor_stamp.json").write_text(
        json.dumps({"booley_version": "1.0.0"}), encoding="utf-8"
    )
    monkeypatch.setattr("booley.__version__", "1.2.3")
    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text("# Changelog\n\n## 1.2.3 - 31 AUG 2026\n\n- Review.\n", encoding="utf-8")
    monkeypatch.setattr(upgrade_review, "changelog_path", lambda: changelog)
    assert upgrade_review.observe(common).condition is upgrade_review.ReviewCondition.PENDING
    reset_cache()
    assert _upgrade(worktree, "acknowledge", "--expected-target", "1.2.3") == 0

    reset_cache()
    assert incontainer_register.observe_upgrade(main) == "current"
    assert not (worktree / ".booley" / "runtime" / "upgrade_review.json").exists()


def _seed_warm_cache_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, Path, Path]:
    import booley
    from booley.core.booley_dir import resolve_booley_dir
    from booley.harness import doctor_deep
    from booley.runtime import resource_history

    main, worktree = linked_worktree(tmp_path, monkeypatch, layout=LAYOUTS[0], runtime="host")
    place(monkeypatch, RuntimeLocation.ISSUED_SANDBOX)
    other = tmp_path / "other"
    (other / ".booley").mkdir(parents=True)
    common = main / ".booley"
    (common / "runtime").mkdir(exist_ok=True)
    (common / "runtime" / "doctor_stamp.json").write_bytes(
        json.dumps({"booley_version": "0.0.1"}).encode("utf-8")
    )
    resource_history.append_records(
        common,
        [
            {
                "key": {"target": "sim", "phase": "run", "flags": [], "test_run": ""},
                "finished_at": "2026-12-01T00:00:00Z",
                "peak_memory_mb": 64.0,
                "peak_swap_mb": 0.0,
                "container_peak_delta_mb": 64.0,
                "wall_s": 1.0,
                "solo": True,
            }
        ],
    )
    doctor_deep.record_deep_attempt(
        common,
        doctor_deep.DeepRecord(
            "2026-12-01T00:00:00Z",
            booley.__version__,
            "sha256:" + "a" * 64,
            doctor_deep.DeepOutcome.SUCCESS,
        ),
    )
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    resolve_booley_dir(other)
    return common, worktree, other


def test_harness_common_and_checkout_callers_ignore_warm_cache(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    request: pytest.FixtureRequest,
) -> None:
    from booley.harness import doctor_deep, resources_cli, standalone_job

    request.addfinalizer(reset_cache)
    common, worktree, other = _seed_warm_cache_worktree(tmp_path, monkeypatch)

    assert _upgrade(worktree, "status", "--json") == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["condition"] == "pending"
    assert Path(payload["state_path"]).resolve() == upgrade_review.state_path(common).resolve()
    assert incontainer_register.observe_upgrade(worktree) == "pending"
    assert resources_cli.run(argparse.Namespace(json=True), worktree) == 0
    assert len(json.loads(capsys.readouterr().out)) == 1
    status = doctor_deep.observe_deep_status(worktree)
    assert status.record is not None and status.record.outcome is doctor_deep.DeepOutcome.SUCCESS
    job = standalone_job.StandaloneJob.prepare(
        worktree, "sim", ["booley", "sim"], report_root=None, own_run=True
    )
    assert job is not None
    try:
        job.record_progress(1, 1)
        assert standalone_job.StandaloneJob.adopt(common, job.run_id) is not None
    finally:
        job.discard()
    trust = incontainer_register.sandbox_trust_paths(worktree)
    assert str((worktree / ".booley").resolve()) in trust
    assert str((other / ".booley").resolve()) not in trust
