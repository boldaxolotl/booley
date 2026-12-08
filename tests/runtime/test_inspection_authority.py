"""Complete Runtime inspection with real specs/stamps and one fake command transport."""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest
from tests.docker_cli_guard import (
    route_bounded_captures_through_subprocess_run,
    route_docker_helper_through_subprocess_run,
)
from tests.sandbox_venue_fake import place
from tests.session_issuance_support import (
    install_trusted_validator,
    rewrite_stamp,
    store_issued_spec,
)

from booley.audit.diagnostic_results import Severity
from booley.config.eda import EdaConfig
from booley.core.booley_dir import reset_cache
from booley.eda.provisioning import authority
from booley.runtime.images import image_identity
from booley.runtime.runtime_context import RuntimeLocation
from booley.runtime.sandbox_spec import SandboxSpec
from booley.runtime.session import devcontainer as dc
from booley.runtime.session import inspection, session_issuance


@pytest.fixture(autouse=True)
def _docker_helper_uses_subprocess_run(monkeypatch):
    """This module fakes the Docker CLI and Git through ``subprocess.run``."""
    route_docker_helper_through_subprocess_run(monkeypatch)
    route_bounded_captures_through_subprocess_run(monkeypatch)


def _configured_project(tmp_path, monkeypatch, *, active: bool):
    project = tmp_path / "project"
    data = project / ".booley"
    data.mkdir(parents=True)
    (data / "booley.toml").write_text(
        f"[flows.fpga]\nenabled = {str(active).lower()}\n[eda.vivado]\nprovisioning = 'image'\n"
    )
    reset_cache()
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    executable = install_trusted_validator(tmp_path, monkeypatch)
    monkeypatch.setenv("PATH", str(executable.parent))
    place(monkeypatch, RuntimeLocation.HOST)
    return project


def _fake_runtime_transport(monkeypatch):
    calls = []
    observations = {
        "image": "sha256:" + "a" * 64,
        "revision": "abc123",
        "wheel_source": "wheel-source",
        "inspection_error": None,
        "listing_error": False,
    }
    host_identity = image_identity.BooleyBuildIdentity("1.0", "abc123", None, "wheel-source")
    monkeypatch.setattr(image_identity, "current_host_build_identity", lambda: host_identity)

    def run(argv, **kwargs):
        calls.append((list(argv), kwargs))
        if argv[0] == "git":
            return subprocess.CompletedProcess(argv, 1, "", "not a git repository")
        if argv[1:3] == ["image", "inspect"]:
            if argv[-1] == "{{json .Id}}":
                return subprocess.CompletedProcess(argv, 0, json.dumps(observations["image"]), "")
            if argv[-1] != "{{json .}}":
                return subprocess.CompletedProcess(argv, 0, observations["image"], "")
            if isinstance(observations["inspection_error"], Exception):
                raise observations["inspection_error"]
            document = {
                "Id": observations["image"],
                "Config": {
                    "Labels": {
                        "org.opencontainers.image.version": "1.0",
                        "org.opencontainers.image.revision": observations["revision"],
                        "io.booley.wheel.source-fingerprint": observations["wheel_source"],
                    },
                    "Env": [],
                },
            }
            return subprocess.CompletedProcess(argv, 0, json.dumps(document), "")
        if argv[1] == "run" and "--entrypoint=python3" in argv and "canonical-alias" in argv[-1]:
            return subprocess.CompletedProcess(argv, 0, "directory\n", "")
        if argv[1] == "ps":
            return subprocess.CompletedProcess(argv, int(observations["listing_error"]), "", "")
        pytest.fail(f"unexpected command: {argv}")

    monkeypatch.setattr(subprocess, "run", run)
    return observations, calls


def _issue_runtime_request(project, *, active: bool):
    session_issuance.issue(session_issuance.IssuanceRequest(project, None))
    return inspection.RuntimeInspectionRequest(
        project,
        "sha256:" + "a" * 64,
        "docker",
        eda={"vivado": EdaConfig("vivado")},
        fpga_enabled=active,
    )


@pytest.fixture(params=[False, True], ids=["no-active-eda", "active-image-eda"])
def issued_environment(request, tmp_path, monkeypatch):
    active = request.param
    project = _configured_project(tmp_path, monkeypatch, active=active)
    observations, calls = _fake_runtime_transport(monkeypatch)
    inspection_request = _issue_runtime_request(project, active=active)
    calls.clear()
    return inspection_request, observations, calls


def test_inspection_preserves_stamp_and_conditional_authority_effects(issued_environment):
    request, _, calls = issued_environment
    stamp = session_issuance.stamp_path(request.project_root)
    before = stamp.read_bytes()
    # No registered grants: removing this test-only empty store lets inspection
    # demonstrate its conditional directory/lock effects from a clean state.
    if authority.state_dir().exists():
        shutil.rmtree(authority.state_dir())
    report = inspection.inspect_runtime(request).issuance
    assert all(f.severity is Severity.PASS for f in report.findings)
    assert stamp.read_bytes() == before
    assert authority.state_dir().exists() is request.fpga_enabled
    assert not authority.state_path().exists()
    if request.fpga_enabled:
        assert list(authority.state_dir().glob("*.lock"))
        # The authority owner can immediately reacquire its lock after inspection.
        with authority.resolve_for_issuance(request.project_root, False):
            pass
    identity_call = next(
        (argv, kw)
        for argv, kw in calls
        if argv[1:3] == ["image", "inspect"] and argv[-1] == "{{json .}}"
    )
    assert identity_call[1]["timeout"] == 15
    assert identity_call[0][3] == request.image


def test_host_issuance_check_reads_the_stored_spec(issued_environment):
    request, _, _calls = issued_environment
    dc.devcontainer_path(request.project_root).unlink()
    report = inspection.inspect_runtime(request).issuance
    assert any("valid host issuance" in f.message for f in report.findings)
    assert all(f.severity is Severity.PASS for f in report.findings)


def test_owner_detects_issuance_drift_without_doctor_wiring_changes(issued_environment):
    request, _, calls = issued_environment
    rewrite_stamp(request.project_root, lambda doc: doc["sandbox_spec"].update(cap_drop=[]))
    report = inspection.inspect_runtime(request).issuance
    assert any(
        f.severity is Severity.FAIL and "host issuance is invalid" in f.message
        for f in report.findings
    )
    assert not any(
        argv[1:3] == ["image", "inspect"] and argv[-1] == "{{json .}}" for argv, _ in calls
    )


def test_identity_inspection_timeout_is_unknown_and_keeps_live_checks(issued_environment):
    request, observations, _ = issued_environment
    observations["inspection_error"] = subprocess.TimeoutExpired("docker", 15)
    report = inspection.inspect_runtime(request).issuance
    assert not any("different Booley code" in f.message for f in report.findings)
    assert any("no stale live" in f.message for f in report.findings)


def test_identity_mismatch_reports_revision_and_source_values(issued_environment):
    request, observations, _ = issued_environment
    observations["revision"] = "def456"
    observations["wheel_source"] = "wheel-other"

    report = inspection.inspect_runtime(request).issuance

    failure = next(f for f in report.findings if "different Booley code" in f.message)
    assert failure.severity is Severity.FAIL
    assert "revision abc123 -> def456" in failure.message
    assert "wheel_source_fingerprint wheel-source -> wheel-other" in failure.message


def test_failed_live_enumeration_is_not_an_empty_success(issued_environment):
    request, observations, _ = issued_environment
    observations["listing_error"] = True
    report = inspection.inspect_runtime(request).issuance
    assert any(
        f.severity is Severity.FAIL and "could not list" in f.message for f in report.findings
    )
    assert not any("no stale live" in f.message for f in report.findings)


@pytest.mark.parametrize("raw", ["[]", "null", "42", "{broken"])
def test_malformed_spec_returns_independent_configuration_and_issuance_failures(
    tmp_path, monkeypatch, raw
):
    place(monkeypatch, RuntimeLocation.HOST)
    store_issued_spec(tmp_path, SandboxSpec(image="image"))
    session_issuance.stamp_path(tmp_path).write_text(raw, encoding="utf-8")
    result = inspection.inspect_runtime(
        inspection.RuntimeInspectionRequest(tmp_path, "image", None)
    )
    assert any("no issued Sandbox spec" in f.message for f in result.configuration.findings)
    assert any(f.severity is Severity.FAIL for f in result.issuance.findings)


def test_doctor_issuance_owner_reports_alias_probe_failure_without_mutation(
    issued_environment, monkeypatch
):
    from booley.runtime.images import project_image

    request, _observations, _calls = issued_environment
    project = request.project_root
    monkeypatch.setattr(project_image, "project_data_alias_capable", lambda _image: True)
    session_issuance.issue(session_issuance.IssuanceRequest(project, None))
    stamp = session_issuance.stamp_path(project)
    before = stamp.read_bytes()

    def unavailable(_image):
        raise project_image.DockerImageError("Docker alias probe unavailable")

    monkeypatch.setattr(project_image, "project_data_alias_capable", unavailable)
    report = inspection.inspect_runtime(request).issuance
    assert any(
        f.severity is Severity.FAIL and "alias probe unavailable" in f.message
        for f in report.findings
    )
    assert stamp.read_bytes() == before
