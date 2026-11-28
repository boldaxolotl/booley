"""Durable upgrade-review state and compare-and-swap contracts."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from booley.harness import upgrade_review
from booley.runtime import paths
from booley.runtime.changelog import parse_releases
from tests.sharing_error_support import hold_replaces
from tests.source_checkout_support import copy_source_checkout
from tests.time_budget import hang_guard_s

_NOW = "2026-08-31T12:00:00Z"


def _project(tmp_path: Path) -> Path:
    booley_dir = tmp_path / ".booley"
    (booley_dir / "runtime").mkdir(parents=True)
    return booley_dir


def _changelog(tmp_path: Path, version: str = "2.0.0") -> Path:
    path = tmp_path / "CHANGELOG.md"
    path.write_text(
        f"# Changelog\n\n## {version} - 31 AUG 2026\n\n### Upgrade notes\n\n- Review.\n",
        encoding="utf-8",
    )
    return path


def _payload(booley_dir: Path) -> dict:
    return json.loads(upgrade_review.state_path(booley_dir).read_text(encoding="utf-8"))


def test_fresh_install_establishes_quiet_baseline(tmp_path: Path) -> None:
    booley_dir = _project(tmp_path)

    status = upgrade_review.observe(booley_dir, current_version="1.2.3", now=_NOW)

    assert status.condition is upgrade_review.ReviewCondition.CURRENT
    assert _payload(booley_dir) == {"schema": 1, "reviewed_through": "1.2.3"}


def test_observations_never_lower_review_or_pending_target(tmp_path: Path) -> None:
    booley_dir = _project(tmp_path)
    upgrade_review.observe(booley_dir, current_version="1.0.0", now=_NOW)
    upgrade_review.observe(booley_dir, current_version="1.3.0", now=_NOW)

    stale = upgrade_review.observe(booley_dir, current_version="1.1.0", now=_NOW)

    assert stale.condition is upgrade_review.ReviewCondition.STALE_RUNTIME
    assert stale.pending_target == "1.3.0"
    assert _payload(booley_dir)["pending_target"] == "1.3.0"


def test_concurrent_observers_preserve_highest_target(tmp_path: Path) -> None:
    booley_dir = _project(tmp_path)
    upgrade_review.observe(booley_dir, current_version="1.0.0", now=_NOW)

    with ThreadPoolExecutor(max_workers=4) as executor:
        list(
            executor.map(
                lambda version: upgrade_review.observe(
                    booley_dir, current_version=version, now=_NOW
                ),
                ["1.1.0", "1.5.0", "1.2.0", "1.4.0"],
            )
        )

    assert _payload(booley_dir)["pending_target"] == "1.5.0"


def test_cross_process_observers_preserve_highest_target(tmp_path: Path) -> None:
    booley_dir = _project(tmp_path)
    upgrade_review.observe(booley_dir, current_version="1.0.0", now=_NOW)
    script = (
        "from pathlib import Path; "
        "from booley.harness.upgrade_review import observe; "
        "import sys; observe(Path(sys.argv[1]), current_version=sys.argv[2])"
    )
    source_root = Path(__file__).resolve().parents[2] / "src"
    python_path = os.pathsep.join(
        part for part in (str(source_root), os.environ.get("PYTHONPATH", "")) if part
    )
    env = os.environ | {"PYTHONPATH": python_path}
    processes = [
        subprocess.Popen([sys.executable, "-c", script, str(booley_dir), version], env=env)
        for version in ["1.1.0", "1.5.0", "1.2.0", "1.4.0"]
    ]

    # Kept on subprocess.Popen: four children must run concurrently
    assert [process.wait(timeout=hang_guard_s()) for process in processes] == [0, 0, 0, 0]
    assert _payload(booley_dir)["pending_target"] == "1.5.0"


@pytest.mark.parametrize(
    "content",
    [
        b"{broken",
        b"\xff\xfe",
        b"[]",
        b'{"schema": 1, "reviewed_through": 123}',
        b'{"schema": 1, "reviewed_through": "1.0.0", "pending_target": 200}',
        b'{"schema": 1, "reviewed_through": "1.0.0", "pending_target": "2.0.0", "first_seen_at": 1}',
    ],
)
def test_corrupt_state_is_preserved_for_diagnosis(tmp_path: Path, content: bytes) -> None:
    booley_dir = _project(tmp_path)
    path = upgrade_review.state_path(booley_dir)
    path.write_bytes(content)

    status = upgrade_review.observe(booley_dir, current_version="2.0.0", now=_NOW)

    assert status.condition is upgrade_review.ReviewCondition.CORRUPT
    assert path.read_bytes() == content


def test_unsupported_version_does_not_guess_or_write_state(tmp_path: Path) -> None:
    booley_dir = _project(tmp_path)

    status = upgrade_review.observe(booley_dir, current_version="2.0.0rc1", now=_NOW)

    assert status.condition is upgrade_review.ReviewCondition.UNSUPPORTED
    assert not upgrade_review.state_path(booley_dir).exists()


def test_unwritable_runtime_shape_is_reported_fail_soft(tmp_path: Path) -> None:
    booley_dir = tmp_path / ".booley"
    booley_dir.mkdir()
    (booley_dir / "runtime").write_text("not a directory", encoding="utf-8")

    status = upgrade_review.observe(booley_dir, current_version="2.0.0", now=_NOW)

    assert status.condition is upgrade_review.ReviewCondition.UNAVAILABLE


def test_acknowledgment_clears_exact_pending_target_once(tmp_path: Path, monkeypatch) -> None:
    booley_dir = _project(tmp_path)
    upgrade_review.observe(booley_dir, current_version="1.0.0", now=_NOW)
    upgrade_review.observe(booley_dir, current_version="2.0.0", now=_NOW)

    first = upgrade_review.acknowledge(
        booley_dir, "2.0.0", current_version="2.0.0", packaged_changelog=_changelog(tmp_path)
    )

    assert first.condition is upgrade_review.ReviewCondition.CURRENT and not first.already_current
    assert _payload(booley_dir) == {"schema": 1, "reviewed_through": "2.0.0"}
    path = upgrade_review.state_path(booley_dir)
    before = path.read_bytes()
    writes = hold_replaces(monkeypatch, {path: 0})
    # A repeat neither reads the changelog nor writes the state.
    repeated = upgrade_review.acknowledge(
        booley_dir, "2.0.0", current_version="2.0.0", packaged_changelog=tmp_path / "missing"
    )
    assert repeated.condition is upgrade_review.ReviewCondition.CURRENT
    assert repeated.already_current
    assert "already_current" not in repeated.as_dict()
    assert (path.read_bytes(), writes[path]) == (before, 0)


def test_unbuilt_source_checkout_has_no_packaged_changelog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without the build step the packaged changelog is absent and no reader falls back (#4356)."""
    checkout = tmp_path / "checkout"
    copy_source_checkout(
        Path(__file__).resolve().parents[2], checkout, "CHANGELOG.md", "src/booley/data/refs"
    )
    root_changelog = (checkout / "CHANGELOG.md").read_text(encoding="utf-8")
    newest = str(parse_releases(root_changelog)[0].version)
    assert not (checkout / "src/booley/data/refs/CHANGELOG.md").exists()
    # Point the default lookup at the unbuilt checkout's package data.
    monkeypatch.setattr(paths, "package_data_dir", lambda: checkout / "src/booley/data")
    booley_dir = _project(tmp_path)
    upgrade_review.observe(booley_dir, current_version="0.0.1", now=_NOW)
    upgrade_review.observe(booley_dir, current_version=newest, now=_NOW)

    with pytest.raises(
        upgrade_review.AcknowledgmentError, match="packaged changelog is unreadable"
    ):
        upgrade_review.acknowledge(booley_dir, newest, current_version=newest)
    assert _payload(booley_dir)["pending_target"] == newest


def test_acknowledgment_rejects_stale_runtime_and_missing_entry(tmp_path: Path) -> None:
    booley_dir = _project(tmp_path)
    upgrade_review.observe(booley_dir, current_version="1.0.0", now=_NOW)
    upgrade_review.observe(booley_dir, current_version="2.0.0", now=_NOW)

    with pytest.raises(upgrade_review.AcknowledgmentError, match="running Booley"):
        upgrade_review.acknowledge(
            booley_dir, "2.0.0", current_version="1.0.0", packaged_changelog=_changelog(tmp_path)
        )
    with pytest.raises(upgrade_review.AcknowledgmentError, match="no release entry"):
        upgrade_review.acknowledge(
            booley_dir,
            "2.0.0",
            current_version="2.0.0",
            packaged_changelog=_changelog(tmp_path, "1.9.0"),
        )
    assert _payload(booley_dir)["pending_target"] == "2.0.0"


def test_newer_observation_wins_before_acknowledgment(tmp_path: Path) -> None:
    booley_dir = _project(tmp_path)
    upgrade_review.observe(booley_dir, current_version="1.0.0", now=_NOW)
    upgrade_review.observe(booley_dir, current_version="2.0.0", now=_NOW)
    upgrade_review.observe(booley_dir, current_version="3.0.0", now=_NOW)

    with pytest.raises(upgrade_review.AcknowledgmentError, match="pending target changed"):
        upgrade_review.acknowledge(
            booley_dir, "2.0.0", current_version="2.0.0", packaged_changelog=_changelog(tmp_path)
        )

    assert _payload(booley_dir)["pending_target"] == "3.0.0"


@pytest.mark.parametrize("reviewed", ["1.0.0", "3.0.0"])
def test_no_pending_requires_exact_current_baseline(tmp_path, monkeypatch, reviewed):
    booley_dir = _project(tmp_path)
    upgrade_review.observe(booley_dir, current_version=reviewed)
    path = upgrade_review.state_path(booley_dir)
    before = path.read_bytes()
    writes = hold_replaces(monkeypatch, {path: 0})
    with pytest.raises(upgrade_review.AcknowledgmentError):
        upgrade_review.acknowledge(booley_dir, "2.0.0", current_version="2.0.0")
    assert (path.read_bytes(), writes[path]) == (before, 0)


@pytest.mark.parametrize(
    "content,expected,running",
    [
        (None, "2.0.0", "2.0.0"),
        ("{broken", "2.0.0", "2.0.0"),
        ('{"schema":1,"reviewed_through":"2.0.0"}', "invalid", "2.0.0"),
        ('{"schema":1,"reviewed_through":"2.0.0"}', "2.0.0", "1.0.0"),
    ],
)
def test_repeat_guard_never_accepts_missing_corrupt_or_mismatched_state(
    tmp_path, content, expected, running
):
    booley_dir = _project(tmp_path)
    path = upgrade_review.state_path(booley_dir)
    if content is not None:
        path.write_text(content)
    with pytest.raises(upgrade_review.AcknowledgmentError):
        upgrade_review.acknowledge(booley_dir, expected, current_version=running)
    assert (path.read_text() if path.exists() else None) == content


def test_newer_observation_interleaved_at_lock_is_not_erased(tmp_path, monkeypatch):
    from contextlib import contextmanager

    booley_dir = _project(tmp_path)
    upgrade_review.observe(booley_dir, current_version="2.0.0")
    # Private on purpose: only a patched lock can run an observer at the exact moment
    # between acknowledge's lock and its read; no public call reaches that interleaving.
    locked = upgrade_review._locked

    @contextmanager
    def interleave(directory):
        with monkeypatch.context() as scoped:
            scoped.setattr(upgrade_review, "_locked", locked)
            upgrade_review.observe(directory, current_version="3.0.0")
        with locked(directory):
            yield

    monkeypatch.setattr(upgrade_review, "_locked", interleave)
    with pytest.raises(upgrade_review.AcknowledgmentError, match="pending target changed"):
        upgrade_review.acknowledge(booley_dir, "2.0.0", current_version="2.0.0")
    assert _payload(booley_dir)["pending_target"] == "3.0.0"


@pytest.mark.parametrize(
    ("held", "holds", "condition"),
    [
        ("state", 1, upgrade_review.ReviewCondition.PENDING),
        ("state", 1000, upgrade_review.ReviewCondition.UNAVAILABLE),
        ("stamp", 1, upgrade_review.ReviewCondition.PENDING),
        ("stamp", 1000, upgrade_review.ReviewCondition.UNAVAILABLE),
    ],
)
def test_review_survives_transient_sharing_errors_and_reports_lasting_ones(
    tmp_path: Path, monkeypatch, held, holds, condition
) -> None:
    from tests.sharing_error_support import hold_opens

    booley_dir = _project(tmp_path)
    if held == "state":
        upgrade_review.observe(booley_dir, current_version="1.2.3", now=_NOW)
        path = upgrade_review.state_path(booley_dir)
    else:  # an old Doctor stamp bootstraps the review before any state exists
        path = booley_dir / "runtime" / "doctor_stamp.json"
        path.write_text(json.dumps({"booley_version": "1.2.3"}), encoding="utf-8")
    before = path.read_bytes()
    attempts = hold_opens(monkeypatch, {path: holds})

    status = upgrade_review.observe(booley_dir, current_version="1.4.0", now=_NOW)

    assert status.condition is condition
    assert attempts[path] == 2  # one retry, then the lasting error is reported
    if holds == 1:
        assert (status.reviewed_through, status.pending_target, status.first_seen_at) == (
            "1.2.3",
            "1.4.0",
            _NOW,
        )
    else:  # reported, and never rebaselined at the running version
        assert str(path) in str(status.diagnostic)
        monkeypatch.undo()
        assert path.read_bytes() == before
        assert upgrade_review.state_path(booley_dir).exists() is (held == "state")


def test_review_state_write_survives_transient_replace_sharing_error(
    tmp_path: Path, monkeypatch
) -> None:
    booley_dir = _project(tmp_path)
    path = upgrade_review.state_path(booley_dir)
    attempts = hold_replaces(monkeypatch, {path: 1})
    status = upgrade_review.observe(booley_dir, current_version="1.2.3", now=_NOW)
    assert status.condition is upgrade_review.ReviewCondition.CURRENT
    assert _payload(booley_dir) == {"schema": 1, "reviewed_through": "1.2.3"}
    assert attempts[path] == 2
