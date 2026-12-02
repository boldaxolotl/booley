"""Tests for the Sandbox Project Initialization planning seam."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from booley.harness import session_refresh
from booley.harness.setup import interactive
from booley.runtime import session_issuance
from booley.runtime.booley_dir import reset_cache
from booley.runtime.git import add_git_excludes
from tests.fake_docker_executable import install_fake_docker
from tests.git_support import repository


def _preview(issued: object | None = None, mismatch: str = "") -> session_issuance.IssuancePreview:
    return session_issuance.IssuancePreview(
        {"image": "sha256:prepared", "runArgs": []},
        "prepared-digest",
        SimpleNamespace(license_profile=None),
        issued,
        mismatch,
        session_issuance.SandboxMounts("claude", (), False, (), (), ""),
    )


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A Git checkout on a host without Docker; Booley's exclude writer falls back to files."""
    root = repository(tmp_path / "project")
    (root / ".booley").mkdir()
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    monkeypatch.setenv("PATH", str(tmp_path / "no-tools"))
    reset_cache()
    return root


def _enable_stealth(project: Path, enabled: bool) -> None:
    (project / ".booley" / "booley.toml").write_text(
        f"[stealth]\nenabled = {str(enabled).lower()}\n", encoding="utf-8"
    )


@pytest.mark.parametrize("stealth", [False, True])
def test_inspect_returns_one_complete_pending_plan(
    project: Path, monkeypatch: pytest.MonkeyPatch, stealth: bool
) -> None:
    _enable_stealth(project, stealth)
    add_git_excludes(project, (".devcontainer", ".claude"))  # a non-Stealth init's exclusions
    preview = _preview(mismatch="spec drifted")
    monkeypatch.setattr(interactive.session_issuance, "preview_issuance", lambda _request: preview)
    # Stopped-Sandbox planning reads Docker state; `session_runtime`'s tests own it.
    runtime_plan = Mock(return_value=SimpleNamespace(pending=True))
    monkeypatch.setattr(
        interactive.session_runtime, "plan_stopped_headless_runtime_reconciliation", runtime_plan
    )

    request = session_issuance.IssuanceRequest(project, None)
    plan = interactive.inspect(request)

    assert plan.preview is preview
    assert plan.pending_details == (
        "Sandbox specification/issuance (spec drifted)",
        *(["Git exclusions"] if stealth else []),
        "stopped Sandbox resources",
    )
    runtime_plan.assert_called_once_with(project, preview.prospective_issuance)


@pytest.mark.parametrize("stealth", [False, True])
@pytest.mark.parametrize("current", [False, True], ids=["missing", "current"])
def test_apply_issues_only_a_missing_plan_and_excludes_the_history_policy_names(
    project: Path, monkeypatch: pytest.MonkeyPatch, current: bool, stealth: bool
) -> None:
    from booley.runtime import license_relay

    docker = install_fake_docker(project.parent / "docker-bin", monkeypatch, {}, images={})
    orphan = license_relay.resources(project).private_network
    docker.networks[orphan] = {}
    _enable_stealth(project, stealth)
    issuance = SimpleNamespace(license_profile=None)
    preview = _preview(issuance if current else None)
    persist = Mock(return_value=session_issuance.IssuedSandbox(issuance, preview.mounts))
    monkeypatch.setattr(interactive.session_issuance, "issue", persist)
    # Stopped-Sandbox removal drives Docker; `session_runtime`'s tests own it.
    monkeypatch.setattr(
        interactive.session_runtime, "reconcile_stopped_headless_runtime", lambda *_a: False
    )
    request = session_issuance.IssuanceRequest(project, None)
    plan = interactive.InteractiveInitPlan(request, preview)

    changes = interactive.apply(plan)

    expected_issue = [] if current else [call(request, force=False)]
    assert persist.call_args_list == expected_issue
    assert (changes.issuance, changes.issued) == (issuance, not current)
    assert changes.relay_removed
    assert orphan not in docker.networks
    excluded = (project / ".git" / "info" / "exclude").read_text(encoding="utf-8")
    hidden = ["/.devcontainer", "/.claude", *(["/.booley"] if stealth else [])]
    assert [line for line in excluded.splitlines() if line.startswith("/")] == hidden


def test_refresh_preview_does_not_plan_or_apply_stopped_runtime_cleanup(tmp_path, monkeypatch):
    # private: `_RuntimeImages` is the refresh adapter `booley session refresh` builds inside a
    # Docker image rebuild.
    from booley.harness.session_refresh import _RuntimeImages
    from booley.runtime.session_refresh import RefreshImage

    forbidden = Mock(side_effect=AssertionError("init cleanup must not run during refresh"))
    monkeypatch.setattr(interactive, "inspect", forbidden)
    monkeypatch.setattr(interactive, "apply", forbidden)
    adapter = _RuntimeImages()
    # Host cache state the request reads; the Nangate45 cache is not set up here.
    monkeypatch.setattr(session_refresh.nangate_pdk, "ready_cache_root", lambda: None)
    preview = Mock(return_value=_preview())
    monkeypatch.setattr(session_issuance, "preview_issuance", preview)
    adapter.prepare_spec(tmp_path, RefreshImage("sha256:prepared", None, None, True))
    preview.assert_called_once_with(
        session_issuance.IssuanceRequest(tmp_path, "sha256:prepared", nangate_pdk_root=None)
    )
    forbidden.assert_not_called()


def test_exclude_names_cover_relocated_booley_dir_in_stealth(tmp_path, monkeypatch):
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    (tmp_path / "booley.toml").write_bytes(b'[project]\ndir = "tools/booley"\n')
    (tmp_path / "tools/booley").mkdir(parents=True)
    (tmp_path / "tools/booley/booley.toml").write_bytes(b"[stealth]\nenabled = true\n")
    reset_cache()

    assert interactive.exclude_names(tmp_path) == (
        ".devcontainer",
        ".claude",
        ".booley",
        "tools/booley",
    )
    reset_cache()
