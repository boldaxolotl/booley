"""Universal host-issued Sandbox specification tests."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import sys
import threading
import zoneinfo
from collections import Counter
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import asdict, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest
from tests import eda_grant_support
from tests.conftest import symlink_or_skip
from tests.docker_host_support import fake_docker_host
from tests.fake_docker_executable import FakeDocker, install_fake_docker
from tests.git_support import git
from tests.path_tool_fake import PathToolFake
from tests.session_issuance_support import (
    PREVIOUS_EDITOR_KEYS,
    SANDBOX_IMAGE_ID,
    issue_project,
    rewrite_stamp,
    sandbox_image,
    write_v5_spec_file,
)
from tests.sharing_error_support import hold_os_opens, hold_replaces, hold_unlinks
from tests.subprocess_budget import run_bounded_child
from tests.time_budget import hang_guard_s

from booley.audit.diagnostic_results import Severity
from booley.config.agent import SANDBOX_IMAGE
from booley.config.host_config import host_config_path
from booley.config.sandbox import project_image_name
from booley.core import docker_cli
from booley.core.sandbox_layout import devcontainer_path
from booley.core.user_paths import config_dir
from booley.eda.provisioning import authority
from booley.eda.provisioning import session_requirements as eda_requirements
from booley.eda.provisioning.licensing import flexnet_docker
from booley.eda.provisioning.policies.vivado import CONTAINER_TARGET, POLICY_REVISION, wrapper_path
from booley.harness import booley, eda_grants, init_cmd

# private: see `_HeldImages`.
from booley.harness.session_refresh import _RuntimeImages
from booley.runtime import auth_token, sandbox_spec
from booley.runtime import host_docker as idk
from booley.runtime.images import project_image
from booley.runtime.platform_paths import docker_mount_path, host_path_from_docker_mount
from booley.runtime.session import (
    inspection,
    issuance_invalidation,
    session_argv,
    session_refresh,
    session_runtime,
)
from booley.runtime.session import session_issuance as runtime_spec

# Issuance fixtures replace PATH with a synthetic launcher directory.
_HOST_PATH = os.environ.get("PATH", os.defpath)
_HOST_GIT = shutil.which("git", path=_HOST_PATH)
_NEEDS_ZONE_DATABASE = pytest.mark.skipif(
    "Asia/Tbilisi" not in zoneinfo.available_timezones(),
    reason="needs the IANA zone database (Windows has none without tzdata)",
)


@pytest.fixture
def docker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeDocker:
    """A Docker host holding the Sandbox Image the issuance tests pin."""
    image = sandbox_image("sha256:image")
    # A built spec names the base image or, for an Agent CLI spec, the Project's tag.
    images = {SANDBOX_IMAGE: image, project_image_name(tmp_path / "project"): image}
    return install_fake_docker(tmp_path / "docker-bin", monkeypatch, {}, images=images)


@pytest.fixture
def installed_host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, docker: FakeDocker) -> None:
    """A host with the Docker fake and an installed ``booley`` that issuance must not name."""
    prefix = tmp_path / "host-install"
    launcher = prefix / "bin" / ("booley.exe" if os.name == "nt" else "booley")
    launcher.parent.mkdir(parents=True)
    launcher.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    for path in (prefix, launcher.parent, launcher):
        path.chmod(0o755)
    # The running installation's prefix, which no test may write.
    monkeypatch.setattr(sys, "prefix", str(prefix))
    monkeypatch.setenv("PATH", os.pathsep.join([str(launcher.parent), str(docker.path.parent)]))


def _new_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    project = tmp_path / "project"
    (project / ".booley").mkdir(parents=True)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    return project


@pytest.fixture
def issuable_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, installed_host: None
) -> Path:
    """A Project whose plain spec issues against the Docker fake and an empty host config."""
    return _new_project(tmp_path, monkeypatch)


_RELAY_ID = "sha256:" + "d" * 64


def _enable_vivado(project: Path, provisioning: str) -> None:
    """Give *project* an active Vivado Flow with the given provisioning."""
    (project / ".booley" / "booley.toml").write_bytes(
        f'[flows.fpga]\nenabled = true\n[eda.vivado]\nprovisioning = "{provisioning}"\n'.encode()
    )


@pytest.fixture
def licensed_project(issuable_project: Path, docker: FakeDocker) -> Path:
    """An issuable Project granted License Profile ``site``, with the relay image present."""
    _enable_vivado(issuable_project, "image")
    docker.images[flexnet_docker.RELAY_IMAGE] = _RELAY_ID
    profile = eda_grant_support.register_license("site")
    eda_grant_support.add_grant(issuable_project, "vivado", license_profile=profile.name)
    return issuable_project


def _corrupt_authority_store() -> Path:
    """Write an unreadable EDA authority registry in private directories; return its path."""
    store = authority.state_dir()
    store.mkdir(parents=True, mode=0o700)
    store.parent.chmod(0o700)
    store.parent.parent.chmod(0o700)
    registry = authority.state_path()
    registry.write_bytes(b"not valid authority JSON")
    registry.chmod(0o600)
    return registry


def test_pin_image_keeps_a_reconciled_id(docker: FakeDocker) -> None:
    image_id = "sha256:" + "a" * 64
    docker.images = {image_id: image_id}
    spec = sandbox_spec.SandboxSpec(image="booley-sandbox")

    pinned = runtime_spec.pin_image(spec, expected_image_id=image_id)

    assert pinned.image == image_id
    assert pinned.env[runtime_spec.SANDBOX_IMAGE_ID_ENV] == image_id


@pytest.mark.parametrize(
    ("image", "expected_id", "match"),
    [
        pytest.param("booley-sandbox", "sha256:moved", "no longer resolves", id="changed-id"),
        pytest.param("missing:latest", None, "cannot resolve Sandbox Image", id="missing"),
        pytest.param("busy:latest", None, r"'busy:latest'.*daemon down", id="docker-failure"),
    ],
)
def test_pin_image_refuses_an_unresolvable_image(
    docker: FakeDocker, image: str, expected_id: str | None, match: str
) -> None:
    docker.images = {"sha256:moved": "sha256:other"}
    docker.answer("image", "inspect", "busy:latest", code=1, stderr="daemon down")

    with pytest.raises(runtime_spec.RuntimeSpecError, match=match):
        runtime_spec.pin_image(
            sandbox_spec.SandboxSpec(image=image), expected_image_id=expected_id
        )


def test_licensed_preview_carries_the_licence_and_writes_nothing(licensed_project: Path) -> None:
    project = licensed_project
    lock = authority.state_dir() / "authority.lock"
    lock.unlink(missing_ok=True)
    before = authority.state_path().read_bytes()

    preview = runtime_spec.preview_issuance(
        runtime_spec.IssuanceRequest(project, None, agent_app=sandbox_spec.APP_NONE)
    )

    assert preview.spec.image == "sha256:image"
    assert preview.spec.env["XILINXD_LICENSE_FILE"] == "27000@booley-license-xilinx"
    assert preview.prospective_issuance.license_profile == "site"
    assert preview.issued is None
    assert "withdrawn" in preview.mismatch
    assert not (project / ".devcontainer").exists()
    assert authority.state_path().read_bytes() == before
    assert not lock.exists()


def _set_host_egress(mode: str) -> None:
    """Write host ``[sandbox] egress`` into the test's isolated config dir."""
    path = host_config_path()
    for directory in (path.parent.parent, path.parent):
        # Private like the issuance stamp store that later shares this root.
        directory.mkdir(mode=0o700, exist_ok=True)
    path.write_text(f'[sandbox]\negress = "{mode}"\n', encoding="utf-8")


def test_issue_refuses_authority_drift_since_its_preview(
    licensed_project: Path, docker: FakeDocker
) -> None:
    project = licensed_project
    ask = runtime_spec.IssuanceRequest(project, None, agent_app=sandbox_spec.APP_NONE)
    before = runtime_spec.preview_issuance(ask)
    eda_grant_support.revoke_grant(project, "vivado")
    other = eda_grant_support.register_license("other")
    eda_grant_support.add_grant(project, "vivado", license_profile=other.name)
    docker.forget_calls()

    with pytest.raises(runtime_spec.RuntimeSpecError, match="inputs changed after"):
        runtime_spec.issue(ask, expected=before)

    assert not any(flexnet_docker.RELAY_IMAGE in call for call in docker.calls)
    assert not runtime_spec.stamp_path(project).exists()


def _fail_directory_sync(monkeypatch: pytest.MonkeyPatch, directory: Path) -> None:
    """Fail ``fsync`` of *directory* alone: the last step of replacing a file in it."""
    target = directory.stat()
    sync = os.fsync

    def failing(descriptor: int) -> None:
        if os.path.samestat(os.fstat(descriptor), target):
            raise OSError("disk full")
        sync(descriptor)

    monkeypatch.setattr(os, "fsync", failing)


_POSIX_SYNC = pytest.mark.skipif(os.name == "nt", reason="the directory sync is POSIX")


@pytest.mark.parametrize(
    "failure", ["first-issue", "reissue", pytest.param("stamp-sync", marks=_POSIX_SYNC)]
)
def test_failed_issuance_restores_the_prior_issuance(
    issuable_project: Path, docker: FakeDocker, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    project = issuable_project
    ask = runtime_spec.IssuanceRequest(project, None)
    stamp = runtime_spec.stamp_path(project)
    if failure != "first-issue":
        runtime_spec.issue(ask)
        before = stamp.read_bytes()
    if failure == "stamp-sync":
        docker.images[project_image_name(project)] = sandbox_image("sha256:new")
        # Fails after the new stamp replaced the old one.
        _fail_directory_sync(monkeypatch, stamp.parent)
    else:
        docker.answer_in_turn(
            "image",
            "inspect",
            "sha256:image",
            "--format",
            "{{json .Id}}",
            answers=[
                (0, '"sha256:image"\n', ""),
                (0, '"sha256:image"\n', ""),
                (0, '"sha256:image"\n', ""),
                (1, "", "disk full"),
            ],
        )
    # The rollback's own file call meets one Windows sharing error and retries.
    hold = {"first-issue": hold_unlinks, "reissue": hold_replaces}.get(failure)
    attempts = hold(monkeypatch, {stamp: 1}) if hold is not None else None
    docker.forget_calls()

    with pytest.raises((OSError, runtime_spec.RuntimeSpecError), match="disk full"):
        runtime_spec.issue(ask)

    if attempts is not None:
        assert attempts[stamp] == 2
    if failure != "first-issue":
        assert stamp.read_bytes() == before
    else:
        assert not stamp.exists()


def test_issuance_serializes_with_concurrent_grant_revoke(
    licensed_project: Path, docker: FakeDocker
) -> None:
    project = licensed_project
    docker.pause_after("image", "inspect", "sha256:image")  # inside the authority lease
    revoke_done = threading.Event()
    stamps: list[runtime_spec.Issuance] = []
    errors: list[BaseException] = []

    def run_issue() -> None:
        try:
            ask = runtime_spec.IssuanceRequest(project, None, agent_app=sandbox_spec.APP_NONE)
            stamps.append(runtime_spec.issue(ask).issuance)
        except RuntimeError as exc:  # pragma: no cover - asserted below
            errors.append(exc)

    def run_revoke() -> None:
        try:
            eda_grants.GrantCoordinator().revoke(project, "vivado")
        except RuntimeError as exc:  # pragma: no cover - asserted below
            errors.append(exc)
        finally:
            revoke_done.set()

    issuer = threading.Thread(target=run_issue)
    revoker = threading.Thread(target=run_revoke)
    issuer.start()
    try:
        docker.wait_until_paused()
        revoker.start()
        assert not revoke_done.wait(0.2)
    finally:
        docker.resume()
        for thread in (issuer, revoker):
            if thread.ident is not None:
                thread.join(hang_guard_s())

    assert not issuer.is_alive() and revoke_done.is_set()
    assert errors == []
    assert [stamp.relay_image_id for stamp in stamps] == [_RELAY_ID]
    assert not runtime_spec.stamp_path(project).exists()


def _skill_mounts_enabled(project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (project / ".booley" / "booley.toml").write_text("[sandbox]\nmount_host_skills = true\n")
    home = tmp_path / "home"
    skill = home / ".agents" / "skills" / "example-skill"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("# Example skill\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    return skill


@pytest.mark.parametrize(
    ("operation", "change", "match"),
    [
        pytest.param("preview", "agent-config", r"exceed \[agent\] clis", id="seal-time"),
        pytest.param("issue", "egress", "egress mode", id="persist-egress"),
        pytest.param("issue", "skill", "generated bind source", id="persist-bind"),
    ],
)
def test_issuance_revalidates_what_changed_while_it_ran(
    issuable_project: Path,
    docker: FakeDocker,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
    change: str,
    match: str,
) -> None:
    project = issuable_project
    skill = _skill_mounts_enabled(project, tmp_path, monkeypatch)
    docker.pause_after("image", "inspect", "sha256:image")
    ask = runtime_spec.IssuanceRequest(project, None, agent_app="claude")
    run = runtime_spec.preview_issuance if operation == "preview" else runtime_spec.issue
    errors: list[BaseException] = []

    def work() -> None:
        try:
            run(ask)
        except runtime_spec.RuntimeSpecError as exc:
            errors.append(exc)

    worker = threading.Thread(target=work)
    worker.start()
    try:
        docker.wait_until_paused()
        if change == "agent-config":
            (project / ".booley" / "booley.toml").write_text('[agent]\nprovider="codex"\n')
        elif change == "egress":
            _set_host_egress("unproxied")
        else:
            skill.joinpath("SKILL.md").unlink()
            skill.rmdir()
    finally:
        docker.resume()
        worker.join(hang_guard_s())

    assert len(errors) == 1
    assert re.search(match, str(errors[0]))
    assert not runtime_spec.stamp_path(project).exists()


@pytest.fixture
def issued(issuable_project: Path):
    project = issuable_project
    return (project, *issue_project(project))


@pytest.mark.parametrize(
    "spec_mode, host_mode",
    [
        pytest.param("proxy", "unproxied", id="proxy-spec-under-unproxied-policy"),
        pytest.param("unproxied", "proxy", id="unproxied-spec-under-proxy-policy"),
    ],
)
def test_validate_rejects_spec_in_other_egress_mode(
    issuable_project: Path, spec_mode: str, host_mode: str
) -> None:
    project = issuable_project
    _set_host_egress(spec_mode)
    issue_project(project)
    _set_host_egress(host_mode)
    with pytest.raises(runtime_spec.EgressDriftError, match=f"egress = '{host_mode}'"):
        runtime_spec.validate_issued(project)


@pytest.mark.parametrize(
    "options",
    [
        pytest.param({"egress": "unproxied"}, id="unproxied"),
        pytest.param(
            {"local_timezone": "Asia/Tbilisi"}, id="iana-timezone", marks=_NEEDS_ZONE_DATABASE
        ),
    ],
)
def test_spec_issues_and_validates(
    issuable_project: Path,
    docker: FakeDocker,
    monkeypatch: pytest.MonkeyPatch,
    options: dict[str, str],
) -> None:
    project = issuable_project
    if "egress" in options:
        _set_host_egress(options["egress"])
    if "local_timezone" in options:
        monkeypatch.setenv("TZ", options["local_timezone"])
    spec, stamp = issue_project(project)

    if "local_timezone" in options:
        assert spec.env["TZ"] == options["local_timezone"]
    record = runtime_spec.validate_issued(project)
    assert record.issuance == stamp
    assert record.spec == spec  # the preview carries exactly what issue writes
    assert spec.image == stamp.image == stamp.image_id == "sha256:image"
    assert [call for call in docker.calls if call[:2] == ["image", "tag"]] == []
    stamp_doc = json.loads(runtime_spec.stamp_path(project).read_text(encoding="utf-8"))
    assert "keeper_image" not in stamp_doc
    for removed in (
        "keeper_image",
        "keeper_image_for_identity",
        "_require_project_keeper",
        "_require_retained_keeper",
        "validate",
        "authenticate",
        "without_issuance_labels",
        "_validate_generated_spec",
    ):
        assert not hasattr(runtime_spec, removed)


def test_policy_switch_is_cured_by_reissuing_in_host_mode(issued) -> None:
    project, _spec, _stamp = issued
    _set_host_egress("unproxied")
    with pytest.raises(runtime_spec.EgressDriftError):
        runtime_spec.validate_issued(project)

    ask = runtime_spec.IssuanceRequest(project, None)
    preview = runtime_spec.preview_issuance(ask)
    assert preview.issued is None
    assert "differs from its host-issued record" in preview.mismatch
    runtime_spec.issue(ask)
    assert runtime_spec.validate_issued(project)


_WITHDRAWN_ISSUANCE = (
    "Sandbox issuance was withdrawn (EDA grant change, invalidation or Project forget)"
)


@pytest.mark.parametrize("reader", ["validate_issued", "issued"])
@pytest.mark.parametrize("remove_parent", [False, True])
def test_missing_issuance_is_withdrawn(issued, reader, remove_parent) -> None:
    project, _spec, _stamp = issued
    current = runtime_spec.stamp_path(project)
    current.unlink()
    if remove_parent:
        current.parent.rmdir()
    readers = {
        "validate_issued": lambda: runtime_spec.validate_issued(project),
        "issued": lambda: runtime_spec.load_issued_snapshot(project),
    }
    with pytest.raises(runtime_spec.RuntimeSpecError) as raised:
        readers[reader]()
    assert str(raised.value) == _WITHDRAWN_ISSUANCE
    assert isinstance(raised.value.__cause__, FileNotFoundError)


@pytest.mark.parametrize("damage", ["json", "utf8", "schema", "version", "type", "permission"])
def test_corrupt_issuance_is_not_withdrawn(issued, monkeypatch, damage) -> None:
    project, _spec, _stamp = issued
    current = runtime_spec.stamp_path(project)
    if damage == "permission":
        original_open = os.open

        def denied(file, flags, *args, **kwargs):
            if file == current:
                raise PermissionError("stamp access denied")
            return original_open(file, flags, *args, **kwargs)

        monkeypatch.setattr(os, "open", denied)
    elif damage in {"json", "utf8"}:
        current.write_bytes(b"{" if damage == "json" else b"\xff")
    else:
        document = json.loads(current.read_text(encoding="utf-8"))
        if damage == "schema":
            del document["image"]
        else:
            document["version"] = 999 if damage == "version" else "invalid"
        current.write_text(json.dumps(document), encoding="utf-8")
    with pytest.raises(runtime_spec.RuntimeSpecError) as raised:
        runtime_spec.validate_issued(project)
    assert "corrupt" in str(raised.value)
    assert "withdrawn" not in str(raised.value)
    causes = {
        "json": json.JSONDecodeError,
        "utf8": UnicodeDecodeError,
        "permission": PermissionError,
        "schema": runtime_spec.RuntimeSpecError,
        "version": runtime_spec.RuntimeSpecError,
        "type": runtime_spec.RuntimeSpecError,
    }
    assert isinstance(raised.value.__cause__, causes[damage])


def _move_stamp_to_legacy_location(project: Path) -> None:
    """Move the stamp to where releases before 0.3.0 kept it."""
    identity = hashlib.sha256(str(project.resolve()).encode()).hexdigest()
    legacy = config_dir() / "eda" / "session-specs" / f"{identity}.json"
    legacy.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    runtime_spec.stamp_path(project).replace(legacy)


def _write_project_toml(text: str):
    def damage(project: Path) -> None:
        (project / ".booley" / "booley.toml").write_bytes(text.encode("utf-8"))

    return damage


@pytest.mark.parametrize(
    ("damage", "fix", "detail"),
    [
        pytest.param(
            lambda project: rewrite_stamp(project, lambda doc: doc.__setitem__("version", 4)),
            "booley init --seed",
            None,
            id="old-version",
        ),
        # The legacy-location stamp is not read, so it is absent: refresh reissues it.
        pytest.param(
            _move_stamp_to_legacy_location, "booley session refresh", None, id="legacy-location"
        ),
        pytest.param(
            _write_project_toml("[flows.lint]\na = true\n[flows.lint]\n"),
            "booley.toml (line 3), then rerun `booley host doctor`",
            None,
            id="project-config",
        ),
        pytest.param(
            lambda project: rewrite_stamp(project, lambda doc: doc.pop("project_data_layout")),
            "booley init --seed",
            None,
            id="missing-layout",
        ),
        pytest.param(
            "pruned-image", "booley session refresh", "missing from Docker", id="pruned-image"
        ),
        pytest.param(
            "docker-unavailable",
            "check that Docker is running",
            "Cannot connect to the Docker daemon",
            id="docker-unavailable",
        ),
    ],
)
def test_doctor_names_repair_for_rejected_issuance(
    issued, docker: FakeDocker, damage, fix, detail
) -> None:
    """Doctor FAILs a rejected issuance and names the repair that applies."""
    project, _spec, stamp = issued
    if damage == "pruned-image":
        docker.images = {
            name: info
            for name, info in docker.images.items()
            if (info.get("Id") if isinstance(info, dict) else info) != stamp.image_id
        }
    elif damage == "docker-unavailable":
        docker.answer("image", "inspect", code=1, stderr="Cannot connect to the Docker daemon")
    else:
        damage(project)
    inspected = inspection.RuntimeInspectionRequest(project, "sha256:" + "a" * 64, None)
    failures = [
        finding
        for finding in inspection.inspect_runtime(inspected).issuance.findings
        if finding.severity is Severity.FAIL
    ]
    assert len(failures) == 1
    assert "Sandbox host issuance is invalid" in failures[0].message
    assert fix in failures[0].fix
    if "booley session refresh" not in fix:
        assert "booley session refresh" not in failures[0].fix
    assert detail is None or detail in failures[0].message


@pytest.mark.parametrize("project_kind", ["standard", "licensed"])
@pytest.mark.parametrize("failure", ["pruned", "docker-unavailable"])
def test_session_up_distinguishes_pruned_issued_image_from_docker_unavailable(
    docker: FakeDocker, request: pytest.FixtureRequest, project_kind: str, failure: str
) -> None:
    """Missing issued image ID points to refresh; unavailable Docker points to the daemon."""
    fixture_name = "licensed_project" if project_kind == "licensed" else "issuable_project"
    project: Path = request.getfixturevalue(fixture_name)
    _spec, stamp = issue_project(project)
    if failure == "pruned":
        docker.images = {
            name: info
            for name, info in docker.images.items()
            if (info.get("Id") if isinstance(info, dict) else info) != stamp.image_id
        }
        expected_error = runtime_spec.IssuedImageMissingError
        expected_detail = "missing from Docker"
        expected_remedy = "booley session refresh"
        forbidden_remedy = "check that Docker is running"
    else:
        docker.answer("image", "inspect", code=1, stderr="Cannot connect to the Docker daemon")
        expected_error = runtime_spec.DockerUnavailableError
        expected_detail = "Cannot connect to the Docker daemon"
        expected_remedy = "check that Docker is running"
        forbidden_remedy = "booley session refresh"

    with pytest.raises(expected_error, match=expected_detail):
        runtime_spec.validate_issued(project)

    for entry in (session_runtime.up, session_runtime.validate):
        with pytest.raises(session_runtime.SessionError) as raised:
            entry(project)
        message = str(raised.value)
        assert expected_detail in message
        assert expected_remedy in message
        assert forbidden_remedy not in message
        if failure == "pruned":
            assert stamp.image_id in message


def _drift_sandbox_config(project: Path) -> None:
    (project / ".booley" / "booley.toml").write_bytes(b'[agent.git]\nname = "Other"\n')


def _write_host_egress(_project: Path) -> None:
    config = host_config_path()
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_bytes(b'[sandbox]\negress = "proxied"\n')


_CONFIG_REMEDY = "fix {toml}, then start the Sandbox again"


@pytest.mark.parametrize(
    ("damage", "tail"),
    [
        pytest.param(
            _write_project_toml("[flows.lint]\na = true\n[flows.lint]\nb = false\n"),
            _CONFIG_REMEDY.replace("{toml}", "{toml} (line 3)"),
            id="duplicate-table",
        ),
        pytest.param(
            _write_project_toml('[eda.vivado]\nlicense = "x"\n'),
            _CONFIG_REMEDY,
            id="unknown-eda-key",
        ),
        pytest.param(_write_project_toml("[flows.elab]\n"), _CONFIG_REMEDY, id="retired-flow-key"),
        pytest.param(
            _write_project_toml('[agent]\nauth = "bogus"\n'), _CONFIG_REMEDY, id="invalid-agent"
        ),
        pytest.param(
            _write_project_toml("[agent.git]\nname = 42\n"), _CONFIG_REMEDY, id="invalid-agent-git"
        ),
        pytest.param(_drift_sandbox_config, None, id="sandbox-spec-drift"),
        pytest.param(
            lambda project: rewrite_stamp(
                project, lambda doc: doc.__setitem__("spec_sha256", "f" * 64)
            ),
            None,
            id="stale-spec-digest",
        ),
        pytest.param(
            _write_host_egress,
            "fix {config} on the host, then start the Sandbox again",
            id="invalid-host-config",
        ),
    ],
)
def test_spec_refusal_names_the_repair_for_its_cause(
    issued, docker: FakeDocker, damage, tail
) -> None:
    """A Project config error says to fix the file; drift keeps its refresh remedy."""
    project, _spec, _stamp = issued
    docker.networks[sandbox_spec.EGRESS_NETWORK] = {}
    damage(project)
    toml = project / ".booley" / "booley.toml"
    with pytest.raises(session_runtime.SessionError) as raised:
        session_runtime.up(project)
    message = str(raised.value)
    if tail is not None:
        assert message.endswith("; " + tail.format(toml=toml.resolve(), config=host_config_path()))
        assert "session refresh" not in message
        assert "Rebuild Container" not in message
        assert "session down" not in message
        if damage is _write_host_egress:
            assert "sandbox.egress" in message
    else:
        remedy = "; run `booley session refresh` on the host"
        head, _separator, differences = message.partition(remedy)
        assert _separator and "VS Code" not in message and "headless," not in message
        if damage is _drift_sandbox_config:
            assert "out of date with the Project configuration" in head
            assert "GIT_CONFIG_VALUE_0" in differences
        else:
            assert not differences


def test_credential_policy_refusal_keeps_the_parser_line_of_the_stamped_directory(
    issued, tmp_path
):
    """The credential reader may read another Booley Directory than EDA; its line survives."""
    project = issued[0]
    stamped = tmp_path / "stamped"
    stamped.mkdir()
    (stamped / "booley.toml").write_bytes(b"[agent]\n[agent]\n")
    with pytest.raises(runtime_spec.ProjectConfigError) as raised:
        # private: through `validate_issued`, the EDA and Flow readers parse the same
        # booley.toml first and raise, so only a direct call reaches this reader's refusal.
        runtime_spec._validate_allowed_cli_policies(
            project, stamped, runtime_spec.load_issued_record(project).spec
        )
    assert raised.value.path == stamped / "booley.toml"
    assert raised.value.line == 2


def test_real_grant_add_writes_no_journal_and_removes_stamp(issued, monkeypatch) -> None:
    project, _spec, _stamp = issued
    current = runtime_spec.stamp_path(project)
    monkeypatch.setattr(
        issuance_invalidation, "shared_recovery_blocks_command", lambda **_kw: False
    )
    monkeypatch.setattr(
        issuance_invalidation,
        "prepare",
        lambda *_args, **_kw: pytest.fail("grant add must not write an invalidation journal"),
    )
    profile = authority.register_license(
        "site",
        server_ipv4="10.20.30.40",
        server_hostid="licenses.example.internal",
        lmgrd_port=2100,
        vendor_port=2101,
    )

    grant = eda_grants.GrantCoordinator().add(
        project, "vivado", installation=None, license_profile=profile.name
    )

    assert authority.load_state().grants == (grant,)
    assert not current.exists()
    assert issuance_invalidation.pending_invalidations() == ()


def _revoke_issued_project(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    profile = eda_grant_support.register_license("site")
    grant = eda_grant_support.add_grant(project, "vivado", license_profile=profile.name)
    monkeypatch.setattr(
        issuance_invalidation, "shared_recovery_blocks_command", lambda **_kw: False
    )
    cleanup = Mock(return_value=())
    monkeypatch.setattr(flexnet_docker, "cleanup_project_resources_for_identity", cleanup)
    assert eda_grants.GrantCoordinator().revoke(project, "vivado") == grant
    assert authority.load_state().grants == ()
    assert issuance_invalidation.pending_invalidations() == ()
    assert not runtime_spec.stamp_path(project).exists()
    cleanup.assert_called_once_with(str(project.resolve()), runner=idk.relay_docker)


@pytest.mark.parametrize("boundary", ["up", "ensure", "enter", "cli"])
def test_real_revoke_reports_withdrawal_at_enter_and_cli(
    issued, docker: FakeDocker, monkeypatch, capsys, boundary
) -> None:
    project, _spec, _stamp = issued
    _revoke_issued_project(project, monkeypatch)
    docker.forget_calls()  # no Docker call may follow a withdrawn issuance
    if boundary in {"up", "ensure", "enter"}:
        with pytest.raises(session_runtime.SessionError) as raised:
            if boundary == "enter":
                session_runtime.enter(project, ["true"], tty=False)
            else:
                getattr(session_runtime, boundary)(project)
        assert _WITHDRAWN_ISSUANCE in str(raised.value)
        assert "corrupt" not in str(raised.value)
    else:
        args = SimpleNamespace(session_command="enter", exec_cmd=["--", "true"])
        # private: `booley.main` re-resolves the Project and gates the host install from
        # the runner's location, and `isolate_session_cli` moves XDG_CONFIG_HOME, the stamp's home.
        assert booley._cmd_session(args, project) == 2
        error = capsys.readouterr().err
        assert _WITHDRAWN_ISSUANCE in error
        assert "corrupt" not in error
    assert docker.calls == []


_HAND_WRITTEN_SPEC = b'{"name": "codespaces"}\n'


def _write_hand_written_devcontainer(project: Path) -> Path:
    path = devcontainer_path(project)
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(_HAND_WRITTEN_SPEC)
    return path


@pytest.mark.parametrize("case", ["accept", "other-spec", "hand-written", "stale-record"])
def test_preview_judges_the_issued_spec(issued, case: str) -> None:
    project, _spec, stamp = issued
    if case == "other-spec":
        _set_toml(project, '[sandbox]\nmask_paths = ["x"]\n')
    elif case == "hand-written":
        _write_hand_written_devcontainer(project)
    elif case == "stale-record":
        rewrite_stamp(project, lambda doc: doc["sandbox_spec"].__setitem__("memory", "4g"))

    preview = runtime_spec.preview_issuance(runtime_spec.IssuanceRequest(project, None))

    if case == "other-spec":
        assert preview.issued is None
        assert "differs from" in preview.mismatch
    elif case == "stale-record":
        assert preview.issued is None
        assert "would write now" in preview.mismatch
    else:
        assert preview.issued == stamp


def test_recovery_snapshot_uses_sealed_issuance_without_current_authority(
    issued, monkeypatch: pytest.MonkeyPatch
) -> None:
    project, _spec, stamp = issued
    monkeypatch.setattr(
        authority,
        "resolve_for_issuance",
        lambda *_args, **_kwargs: pytest.fail("recovery consulted current authority"),
    )

    assert runtime_spec.load_issued_snapshot(project) == stamp


def test_recovery_snapshot_rejects_a_foreign_stamp(issued) -> None:
    project, _spec, _stamp = issued
    # Absolute on every host: a stamp with a relative root is rejected as corrupt.
    foreign = str(project.parent / "other")
    rewrite_stamp(project, lambda document: document.__setitem__("project_root", foreign))

    with pytest.raises(runtime_spec.RuntimeSpecError, match="identity mismatch"):
        runtime_spec.load_issued_snapshot(project)


def test_no_eda_issuance_and_validation_never_open_authority_store(
    issuable_project: Path, docker: FakeDocker
) -> None:
    project = issuable_project
    registry = _corrupt_authority_store()  # opening the store raises
    registry.chmod(0o400)

    spec, stamp = issue_project(project)

    assert PREVIOUS_EDITOR_KEYS.keys().isdisjoint(spec.to_dict())

    assert runtime_spec.validate_issued(project).issuance == stamp
    docker.networks[sandbox_spec.EGRESS_NETWORK] = {}
    authority.state_dir().chmod(0o500)
    try:
        assert session_runtime.up(project).startswith("booley-session-")
    finally:
        authority.state_dir().chmod(0o700)
    assert registry.read_bytes() == b"not valid authority JSON"
    assert not (authority.state_dir() / "authority.lock").exists()


@pytest.mark.parametrize(
    "provisioning",
    [
        pytest.param(
            "host",
            id="host",
            marks=pytest.mark.skipif(
                sys.platform != "linux", reason="host provisioning is configurable on Linux only"
            ),
        ),
        pytest.param("image", id="image"),
    ],
)
def test_active_vivado_flow_consults_authority(issuable_project: Path, provisioning: str) -> None:
    """A spec without the licence marker cannot skip the authority an active Flow needs."""
    project = issuable_project
    ask = runtime_spec.IssuanceRequest(project, None)
    _enable_vivado(project, provisioning)
    if provisioning == "host":
        refusal = "has no exact vivado grant"  # an image-provisioned Flow needs none
    else:
        _corrupt_authority_store()
        refusal = "EDA authority"

    with pytest.raises(runtime_spec.RuntimeSpecError, match=refusal):
        runtime_spec.issue(ask)
    with pytest.raises(runtime_spec.RuntimeSpecError, match=refusal):
        runtime_spec.preview_issuance(ask)
    assert not devcontainer_path(project).exists()


def test_requested_license_requires_issued_profile_identity(issuable_project: Path) -> None:
    project = issuable_project
    profile = eda_grant_support.register_license("site")
    eda_grant_support.add_grant(project, "vivado", license_profile=profile.name)

    assert runtime_spec.requested_license(project, expected_name="site") == profile
    with pytest.raises(runtime_spec.RuntimeSpecError, match="differs from the issued Sandbox"):
        runtime_spec.requested_license(project, expected_name="other")


def _run_operation(operation: str, project: Path) -> runtime_spec.Issuance:
    """Run the issue-time or validate-time path over one issued Project."""
    if operation == "issue":
        return issue_project(project)[1]
    return runtime_spec.validate_issued(project).issuance


def test_issuance_paths_reject_any_missing_generated_bind_source(
    issuable_project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = issuable_project
    _set_toml(project, "[sandbox]\nmount_host_skills = true\n")
    home = tmp_path / "home"
    host_skill = home / ".agents" / "skills" / "example-skill"
    host_skill.mkdir(parents=True)
    (host_skill / "SKILL.md").write_text("# Example skill\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    issue_project(project)
    (host_skill / "SKILL.md").unlink()
    host_skill.rmdir()

    with pytest.raises(runtime_spec.RuntimeSpecError) as caught:
        runtime_spec.validate_issued(project)

    message = str(caught.value)
    assert "generated bind source" in message
    assert docker_mount_path(host_skill) in message
    assert f"{sandbox_spec.HOST_SKILLS_SIDECAR}/example-skill" in message
    assert "missing" in message


@pytest.mark.parametrize("case", ["creatable", "uncreatable"])
def test_issue_handles_the_empty_mask_source_its_spec_binds(
    issuable_project: Path, case: str
) -> None:
    # Callers no longer create it; docker --mount refuses a missing bind source.
    _set_toml(issuable_project, '[sandbox]\nmask_paths = ["private"]\n')
    empty = config_dir() / "empty-mask"
    if case == "creatable":
        issue_project(issuable_project)
        assert empty.is_dir() and not any(empty.iterdir())
        return
    runtime_spec.stamp_store().private.ensure_directory()
    empty.write_bytes(b"")
    with pytest.raises(runtime_spec.RuntimeSpecError, match="cannot create the empty mask"):
        issue_project(issuable_project)


@pytest.mark.parametrize("operation", ["issue", "validate"])
def test_missing_project_data_bind_names_source_and_target(issued, operation: str) -> None:
    project, _spec, _stamp = issued
    source = project / ".booley"
    source.rmdir()

    with pytest.raises(runtime_spec.RuntimeSpecError) as caught:
        _run_operation(operation, project)

    message = str(caught.value)
    assert docker_mount_path(source) in message
    assert "/booley" in message
    assert "unavailable" in message


@pytest.mark.parametrize("operation", ["issue", "validate"])
def test_missing_vivado_bind_names_source_and_target(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    issuable_project: Path,
    docker: FakeDocker,
    operation: str,
) -> None:
    project = issuable_project
    docker.images = dict.fromkeys(docker.images, sandbox_image("sha256:image", vivado=True))
    vivado_root = tmp_path / "Vivado-2025.2"
    vivado_root.mkdir()
    vivado_source = docker_mount_path(vivado_root)
    installation = authority.Installation(
        "site-vivado", "vivado", vivado_source, "2025.2", "linux-x86_64", POLICY_REVISION
    )
    # Host provisioning is rejected on Windows and a registered installation needs a real
    # Vivado tree, so no public entry point reaches this on every host: the Flow, its EDA
    # config and (below) the authority lease are replaced.
    monkeypatch.setattr(runtime_spec, "flow_enabled", lambda *_args: True)
    monkeypatch.setattr(
        eda_requirements,
        "load_eda_config",
        lambda _project: {"vivado": SimpleNamespace(provisioning="host")},
    )

    @contextmanager
    def resolved(*_args):
        yield installation, None

    monkeypatch.setattr(authority, "resolve_for_inspection", lambda *_args: (installation, None))
    monkeypatch.setattr(authority, "resolve_for_issuance", resolved)
    issue_project(project, agent_app=sandbox_spec.APP_NONE)
    vivado_root.rmdir()

    @contextmanager
    def unavailable(*_args):
        raise authority.InstallationValidationError(
            f"registered Vivado installation failed revalidation: "
            f"Vivado source is unavailable: {vivado_root}"
        )
        yield  # pragma: no cover - makes this an intentionally failing context manager

    monkeypatch.setattr(authority, "resolve_for_issuance", unavailable)
    issued_bytes = runtime_spec.stamp_path(project).read_bytes()

    with pytest.raises(runtime_spec.RuntimeSpecError) as caught:
        _run_operation(operation, project)

    message = str(caught.value)
    assert "unavailable" in message
    if operation == "validate":
        # Only validation decorates the lease failure with its bind context.
        assert vivado_source in message
        assert CONTAINER_TARGET in message
    else:
        # `issue` reports the lease failure unchanged, before persisting anything.
        assert str(vivado_root) in message
        assert isinstance(caught.value.__cause__, eda_requirements.SessionRequirementsError)
        assert runtime_spec.stamp_path(project).read_bytes() == issued_bytes


def _drift_image_digest(_project: Path, _stamp: runtime_spec.Issuance, docker: FakeDocker) -> None:
    docker.images["sha256:image"] = "sha256:other"


def _swap_source_for_link(
    project: Path, _stamp: runtime_spec.Issuance, _docker: FakeDocker
) -> None:
    replacement = project / "replacement-data"
    (project / ".booley").rename(replacement)
    (project / ".booley").symlink_to(replacement, target_is_directory=True)


def _uncanonical_source(project: Path, _stamp: runtime_spec.Issuance, _docker: FakeDocker) -> None:
    (project / "existing").mkdir()
    source = str(project / "existing" / ".." / ".booley")
    rewrite_stamp(project, lambda document: document.update(project_data_source=source))


def _external_alias(project: Path, _stamp: runtime_spec.Issuance, _docker: FakeDocker) -> None:
    external = project.parent / "external"
    external.mkdir()
    rewrite_stamp(
        project,
        lambda document: document.update(
            project_data_layout="canonical-alias", project_data_source=str(external)
        ),
    )


@pytest.mark.parametrize(
    ("drift", "match"),
    [
        pytest.param(
            _drift_image_digest, r"image_id sha256:image -> sha256:other$", id="image-digest"
        ),
        pytest.param(
            _swap_source_for_link,
            "symlink",
            id="source-symlink-swap",
            marks=pytest.mark.skipif(
                os.name == "nt", reason="directory symlink requires host privilege"
            ),
        ),
        pytest.param(_uncanonical_source, "no longer canonical", id="source-noncanonical"),
        pytest.param(_external_alias, "outside Project Root", id="alias-external"),
    ],
)
def test_validate_refuses_drift_since_issuance(
    issued, docker: FakeDocker, drift, match: str
) -> None:
    project, _spec, stamp = issued
    drift(project, stamp, docker)

    with pytest.raises(runtime_spec.RuntimeSpecError, match=match):
        runtime_spec.validate_issued(project)


@pytest.mark.skipif(os.name == "nt", reason="host provisioning is rejected on Windows")
def test_disabled_fpga_does_not_request_host_vivado(issuable_project: Path) -> None:
    project = issuable_project
    (project / ".booley" / "booley.toml").write_bytes(
        b'[flows.fpga]\nenabled = false\n\n[eda.vivado]\nprovisioning = "host"\n'
    )
    _corrupt_authority_store()  # any authority read raises

    _spec, stamp = issue_project(project)

    assert stamp.installation is None
    assert runtime_spec.requested_license(project) is None


@pytest.mark.parametrize("egress", ["proxy", "unproxied"])
def test_licensed_seal_gives_vscode_and_headless_the_same_networks_and_labels(
    licensed_project: Path, docker: FakeDocker, monkeypatch: pytest.MonkeyPatch, egress: str
) -> None:
    licensed_toml = (licensed_project / ".booley" / "booley.toml").read_text(encoding="utf-8")
    project, _home = _multi_cli_host(
        (licensed_project,),
        monkeypatch,
        licensed_toml + '[agent]\nclis = ["claude"]\nauth = "api_key"\n',
        env={"ANTHROPIC_API_KEY": "SYNTHETIC_ANTHROPIC", "OPENAI_API_KEY": "SYNTHETIC_OPENAI"},
    )
    if egress == "unproxied":
        _set_host_egress("unproxied")
    ask = runtime_spec.IssuanceRequest(project, None, agent_app="claude")
    spec = runtime_spec.preview_issuance(ask).spec
    shared = (
        sandbox_spec.UNPROXIED_NETWORK if egress == "unproxied" else sandbox_spec.EGRESS_NETWORK
    )
    private = flexnet_docker.resources_for_session(str(project.resolve())).private_network

    def flag_values(argv: list[str], flag: str) -> set[str]:
        return {argv[index + 1] for index, item in enumerate(argv) if item == flag}

    assert set(spec.networks) == {shared, private}

    stamp = runtime_spec.issue(ask).issuance
    typed = runtime_spec.validate_issued(project).spec
    headless = session_argv.docker_run_argv_from_spec(typed, "session")

    assert flag_values(headless, "--network") == {shared, private}
    assert set(headless) & auth_token.CREDENTIAL_ENV_KEYS == {"ANTHROPIC_API_KEY"}
    assert headless.environment["ANTHROPIC_API_KEY"] == "SYNTHETIC_ANTHROPIC"
    assert "SYNTHETIC" not in " ".join(headless)
    assert set(runtime_spec.labels(stamp)) <= {f"{k}={v}" for k, v in spec.labels.items()}
    docker.images[flexnet_docker.RELAY_IMAGE] = "sha256:" + "b" * 64
    with pytest.raises(runtime_spec.RuntimeSpecError, match="relay image has drifted"):
        runtime_spec.validate_issued(project)


def test_issue_refuses_an_image_id_docker_resolves_elsewhere(
    issuable_project: Path, docker: FakeDocker
) -> None:
    project = issuable_project
    # Docker answers the pinned ID with another. The ID is deliberately non-canonical, so
    # `_project_data_alias_capable` skips its Docker probe.
    docker.images["sha256:image"] = "sha256:other"

    with pytest.raises(runtime_spec.RuntimeSpecError, match="image is mutable"):
        issue_project(project)

    assert not runtime_spec.stamp_path(project).exists()


@pytest.mark.parametrize(
    "case",
    ["mount-grammar", "project-authored-relative", "project-authored-absolute", "ordinary-file"],
)
def test_project_data_source_refusals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    if case == "mount-grammar":
        project = _new_project(tmp_path / "evil,data", monkeypatch)
        refused = "unsafe Docker mount grammar"
    elif case in ("project-authored-relative", "project-authored-absolute"):
        project = _new_project(tmp_path, monkeypatch)
        value = "state" if case == "project-authored-relative" else "/home"
        toml_path = project / "booley.toml"
        toml_path.write_bytes(f'[project]\ndir = "{value}"\n'.encode())
        refused = (
            r"\[project\]\.dir.*"
            + re.escape(str(toml_path))
            + r".*is removed.*\.booley.*delete the key"
        )
    else:
        project = _new_project(tmp_path, monkeypatch)
        shutil.rmtree(project / ".booley")
        (project / ".booley").write_bytes(b"keep")
        refused = "expected a real directory"
    monkeypatch.delenv("BOOLEY_DIR", raising=False)

    with pytest.raises(runtime_spec.RuntimeSpecError, match=refused):
        runtime_spec.authorized_project_data_source(project)


def test_external_booley_dir_refused_with_variable_value_and_fix(
    licensed_project: Path, monkeypatch: pytest.MonkeyPatch, docker: FakeDocker
) -> None:
    project = licensed_project
    external = project.parent / "external-booley"
    external.mkdir()
    missing = project.parent / "missing-booley"
    escaped = project / ".." / external.name
    cases = [str(external), str(missing), str(escaped)]
    if os.name != "nt":
        linked = project / "linked-data"
        symlink_or_skip(linked, external, target_is_directory=True)
        (external / "sub").mkdir()
        cases.extend([str(linked), str(linked / "sub" / "..")])

    ask = runtime_spec.IssuanceRequest(project, None, agent_app=sandbox_spec.APP_NONE)
    for value in cases:
        monkeypatch.setenv("BOOLEY_DIR", value)
        docker.forget_calls()
        for call in (
            lambda: runtime_spec.authorized_project_data_source(project),
            lambda: runtime_spec.preview_issuance(ask),
            lambda: runtime_spec.issue(ask),
        ):
            with pytest.raises(runtime_spec.RuntimeSpecError) as exc_info:
                call()
            message = str(exc_info.value)
            assert "BOOLEY_DIR" in message
            assert value in message
            assert "unset" in message and ".booley" in message
        assert docker.calls == []

    # A previously-issued licensed external stamp is refused before any Docker call.
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    issue_project(project, agent_app=sandbox_spec.APP_NONE)
    rewrite_stamp(project, lambda document: document.update(project_data_source=str(external)))
    docker.forget_calls()
    with pytest.raises(runtime_spec.RuntimeSpecError, match="outside Project Root"):
        runtime_spec.validate_issued(project)
    assert docker.calls == []


def test_authorized_project_data_source_refuses_env_booley_dir_project_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = _new_project(tmp_path, monkeypatch)
    booley_dir = project / ".booley"
    toml_path = booley_dir / "booley.toml"
    toml_path.write_bytes(b'[project]\ndir = "state"\n')
    monkeypatch.setenv("BOOLEY_DIR", str(booley_dir.resolve()))

    with pytest.raises(runtime_spec.RuntimeSpecError) as exc_info:
        runtime_spec.authorized_project_data_source(project)
    message = str(exc_info.value)
    assert "[project].dir" in message
    assert str(toml_path.resolve()) in message
    assert "delete the key" in message


def test_seal_pins_canonical_directory_mounts(issued) -> None:
    project, spec, stamp = issued
    expected_source = str((project / ".booley").resolve())
    assert stamp.project_data_source == expected_source
    expected_mount_source = docker_mount_path(Path(expected_source))
    assert spec.bind_mounts[1:3] == (
        sandbox_spec.BindMount(expected_mount_source, "/booley"),
        sandbox_spec.BindMount(expected_mount_source, "/work/.booley"),
    )


@pytest.fixture
def alias_probe(docker: FakeDocker, request: pytest.FixtureRequest, tmp_path: Path):
    """Pin an image the Booley Directory probe reaches Docker for, and answer that probe.

    The returned setter takes the layout the image reports, or ``None`` for a failing
    probe. Clearing the cache models a later process: production caches per image ID.
    """
    # The real sources name the Project's image tag, which the probe resolves to the full ID.
    for name in (SANDBOX_IMAGE, project_image_name(tmp_path / "project")):
        docker.images[name] = sandbox_image(SANDBOX_IMAGE_ID)
    request.addfinalizer(project_image.project_data_alias_capable.cache_clear)

    def answer(layout: str | None) -> None:
        project_image.project_data_alias_capable.cache_clear()
        words = ("run", "--entrypoint=python3")
        if layout is None:
            docker.answer(*words, code=1, stderr="Docker alias probe unavailable")
        else:
            docker.answer(*words, stdout=layout + "\n")

    return answer


def _fresh_preview(project: Path) -> runtime_spec.IssuancePreview:
    """Preview a default Sandbox spec for *project*."""
    return runtime_spec.preview_issuance(runtime_spec.IssuanceRequest(project, None))


@pytest.mark.skipif(os.name == "nt", reason="directory symlink requires host privilege")
def test_symlinked_booley_dir_is_refused_with_conversion_steps(
    issued, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Sandbox issuance refuses a symlinked ``.booley`` with conversion steps."""
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    monkeypatch.delenv("BOOLEY_CONTAINER", raising=False)
    project, _spec, _stamp = issued
    entry = project / ".booley"
    external = tmp_path / "external-data"
    entry.rename(external)
    (external / "booley.toml").write_bytes(b"[project]\n")
    entry.symlink_to(external, target_is_directory=True)
    ask = runtime_spec.IssuanceRequest(project, None)

    for action in (
        lambda: runtime_spec.authorized_project_data_source(project),
        lambda: runtime_spec.preview_issuance(ask),
        lambda: runtime_spec.issue(ask),
        lambda: runtime_spec.validate_issued(project),
    ):
        with pytest.raises(runtime_spec.RuntimeSpecError) as raised:
            action()
        for expected in (
            str(entry),
            str(external.resolve()),
            "booley init",
            "Project repository",
            "recreate",
        ):
            assert expected in str(raised.value)

    # A symlink in the BOOLEY_DIR ancestry still fails with the mount-safety message.
    entry.unlink()
    external.rename(entry)
    alias = tmp_path / "alias"
    alias.symlink_to(project, target_is_directory=True)
    monkeypatch.setenv("BOOLEY_DIR", str(alias / ".booley"))
    with pytest.raises(runtime_spec.RuntimeSpecError, match="must not be a symlink"):
        runtime_spec.authorized_project_data_source(project)


@pytest.mark.parametrize("create_fails", [False, True], ids=["readable", "create-fails"])
def test_image_contract_is_read_without_running_image_code(
    docker: FakeDocker, create_fails: bool
) -> None:
    image = sandbox_image("sha256:trusted", None, vivado=True)
    docker.images["sha256:trusted"] = image
    expectation: AbstractContextManager[object] = nullcontext()
    if create_fails:
        docker.answer("container", "create", code=1, stderr="failed")
        expectation = pytest.raises(
            runtime_spec.RuntimeSpecError, match="cannot create inert container"
        )

    with expectation:
        # private: reaching this publicly needs a registered host Vivado installation.
        runtime_spec._validate_image_contract("sha256:trusted")

    if create_fails:
        return
    calls = docker.calls
    assert not any(call[:2] in (["run", "--rm"], ["container", "start"]) for call in calls)
    create = calls[0]
    assert create[:2] == ["container", "create"]
    assert {"--network", "none", "--read-only", "--cap-drop", "ALL"}.issubset(create)
    # Image libraries are symlinks: every copy must follow them.
    copies = [call for call in calls if call[:2] == ["container", "cp"]]
    assert [call[2] for call in copies] == ["-L"] * len(image["Files"])
    assert calls[-1][:3] == ["container", "rm", "-f"]


_ELF = b"\x7fELFfixture"
_EN_US = b"archive:en_US.utf8"


@pytest.mark.parametrize(
    ("wrapper", "libraries", "match"),
    [
        pytest.param(None, (b"not-elf", _ELF, _EN_US), "invalid libudev", id="fake-library"),
        pytest.param(b"wrong", (), "wrong Vivado wrapper digest", id="wrong-wrapper"),
        pytest.param(None, (), "cannot inspect Sandbox Image library", id="unreadable-library"),
        pytest.param(
            None,
            (_ELF, _ELF, b"archive:C.UTF-8"),
            "lacks the required en_US",
            id="no-en-us-locale",
        ),
    ],
)
def test_extracted_image_contract_refusals(
    tmp_path: Path, wrapper: bytes | None, libraries: tuple[bytes, ...], match: str
) -> None:
    """``wrapper=None`` extracts the shipped wrapper."""
    (tmp_path / "vivado-wrapper").write_bytes(wrapper or wrapper_path().read_bytes())
    names = ("libudev.so.1", "libpixman-1.so.0", "locale-archive")
    for name, content in zip(names, libraries, strict=False):
        (tmp_path / name).write_bytes(content)

    with pytest.raises(eda_requirements.SessionRequirementsError, match=match):
        eda_requirements.validate_image_observations(tmp_path)


@pytest.mark.parametrize("answer", ["directory", "canonical-alias"], ids=["legacy", "alias"])
def test_previewed_spec_issues_for_every_project_data_layout(
    issuable_project: Path, alias_probe, answer: str
) -> None:
    """Init's preview -> issue round trip must accept its own layout.

    An in-repository Booley Directory on an alias-capable image yields a
    canonical-alias spec; that previewed spec must issue without being mistaken
    for authority drift (the 0.3.0 release-candidate init Step 15 failure).
    """
    project = issuable_project
    alias_probe(answer)
    expected_layout = "legacy" if answer == "directory" else answer
    ask = runtime_spec.IssuanceRequest(project, None)

    preview = runtime_spec.preview_issuance(ask)
    assert preview.prospective_issuance.project_data_layout == expected_layout

    stamp = runtime_spec.issue(ask).issuance

    assert stamp.project_data_layout == expected_layout
    assert runtime_spec.preview_issuance(ask).issued == stamp
    # The persisted document carries the current version and an explicit layout,
    # and a "legacy" layout at the current version still validates.
    document = json.loads(runtime_spec.stamp_path(project).read_text(encoding="utf-8"))
    assert document["version"] == runtime_spec.STAMP_VERSION == 6
    assert document["project_data_layout"] == expected_layout
    assert document["sandbox_spec"]["env"]["BOOLEY_SPEC_DIGEST"] == stamp.spec_sha256
    assert runtime_spec.validate_issued(project).issuance == stamp
    if expected_layout == "canonical-alias":
        assert "/booley" not in _targets(preview.spec)
        source = docker_mount_path(project / ".booley")
        assert sandbox_spec.BindMount(source, "/work/.booley") in preview.spec.bind_mounts


@pytest.mark.parametrize("case", ["seal-failure", "validate-failure", "validate-lost"])
def test_alias_probe_failure_or_loss_is_a_runtime_spec_error(
    issuable_project: Path, alias_probe, case: str
) -> None:
    project = issuable_project
    if case == "seal-failure":
        alias_probe(None)
        with pytest.raises(runtime_spec.RuntimeSpecError, match="cannot prove Booley Directory"):
            runtime_spec.preview_issuance(runtime_spec.IssuanceRequest(project, None))
        return
    alias_probe("canonical-alias")
    issue_project(project)
    if case == "validate-failure":
        alias_probe(None)
        match = "cannot prove Booley Directory layout"
    else:
        alias_probe("directory")
        match = "no longer proves the canonical Booley Directory alias"

    with pytest.raises(runtime_spec.RuntimeSpecError, match=match):
        runtime_spec.validate_issued(project)


@pytest.mark.parametrize(
    ("edit", "match"),
    [
        pytest.param(
            lambda raw: raw.pop("project_data_layout"),
            "unexpected or missing fields",
            id="missing-layout",
        ),
        pytest.param(
            lambda raw: raw.update(unknown=1), "unexpected or missing fields", id="unknown-field"
        ),
        *(
            pytest.param(
                lambda raw, layout=layout: raw.update(project_data_layout=layout),
                "host-issued spec stamp",
                id=f"layout-{name}",
            )
            for name, layout in (
                ("list", []),
                ("dict", {}),
                ("none", None),
                ("int", 42),
                ("unknown", "unknown-layout"),
            )
        ),
    ],
)
def test_issuance_document_refusals(issued, edit, match: str) -> None:
    _project, _spec, stamp = issued
    raw = asdict(stamp)
    assert runtime_spec.issuance_from_document(raw) == stamp
    edit(raw)

    with pytest.raises(runtime_spec.RuntimeSpecError, match=match):
        runtime_spec.issuance_from_document(raw)


def test_issuance_document_ignores_obsolete_keeper_image(issued) -> None:
    """STAMP_VERSION = 5 stamps with or without an obsolete keeper_image field load cleanly."""
    project, _spec, stamp = issued
    raw_without = asdict(stamp)
    raw_without.pop("keeper_image", None)
    assert "keeper_image" not in raw_without
    assert runtime_spec.issuance_from_document(raw_without) == stamp

    foreign_keeper = "booley-issued-" + "0" * 64 + ":session"
    raw_with_obsolete = {**raw_without, "keeper_image": foreign_keeper}
    assert runtime_spec.issuance_from_document(raw_with_obsolete) == stamp

    rewrite_stamp(project, lambda doc: doc.update(keeper_image=foreign_keeper))
    assert runtime_spec.load_issued_snapshot(project) == stamp
    assert runtime_spec.validate_issued(project).issuance == stamp


def test_seal_pins_project_identity_and_detects_stale_config(
    issuable_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = issuable_project
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    config = project / ".booley" / "booley.toml"
    config.write_bytes(b'[agent.git]\nname="Mounted Agent"\nemail="mounted@example.invalid"\n')

    spec, _stamp = issue_project(project)

    assert spec.env["GIT_CONFIG_VALUE_0"] == "Mounted Agent"
    assert spec.env["GIT_CONFIG_VALUE_1"] == "mounted@example.invalid"
    config.write_bytes(b'[agent.git]\nname="Changed Agent"\n')
    record = runtime_spec.validate_issued(project)
    with pytest.raises(runtime_spec.SpecDriftError, match="out of date"):
        runtime_spec.require_current_spec(project, record)


def test_issuance_labels_name_the_project_and_cover_every_value() -> None:
    issuance = runtime_spec.Issuance(
        version=1,
        project_root="/deleted/Project",
        spec_sha256="a" * 64,
        image="image",
        image_id="sha256:" + "b" * 64,
        policy_revision=1,
        installation=None,
        license_profile=None,
        wrapper_sha256=None,
        relay_image_id=None,
    )
    container_labels = dict(label.split("=", 1) for label in runtime_spec.labels(issuance))

    # SHA-256 of the exact root spelling "/deleted/Project" (case preserved).
    assert (
        container_labels["booley.project-id"]
        == "40a9a00ad95eff5ad063a2c00dddc31669d637d22842c9716636e3b378dc09d4"
    )
    assert container_labels["booley.spec-digest"] == "a" * 64
    assert runtime_spec.missing_labels(issuance, container_labels) == ()
    assert runtime_spec.labels_cover(issuance, {**container_labels, "extra": "kept"})
    assert not runtime_spec.labels_cover(issuance, {**container_labels, "booley.eda-policy": "2"})
    assert runtime_spec.missing_labels(
        issuance, {**container_labels, "booley.eda-policy": "2"}
    ) == ("booley.eda-policy=1",)
    del container_labels["booley.spec-digest"]
    assert runtime_spec.missing_labels(issuance, container_labels) == (
        f"booley.spec-digest={'a' * 64}",
    )


def test_real_git_issued_environment_preserves_host_identity(issued) -> None:
    assert _HOST_GIT is not None, "real Git is required for the identity regression"
    project, spec, stamp = issued
    environment = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    environment.update(
        PATH=_HOST_PATH,
        HOME=str(project.parent),
        GIT_CONFIG_GLOBAL=str(project.parent / "global.gitconfig"),
        GIT_CONFIG_NOSYSTEM="1",
        PYTHONPATH=str(Path(sandbox_spec.__file__).resolve().parents[2]),
    )

    def git(*args, env=environment):
        return run_bounded_child(
            [_HOST_GIT, "-C", str(project), *args], env=env, check=True
        ).stdout.strip()

    git("init", "-q")
    git("config", "--global", "user.name", "Human Global")
    git("config", "--global", "user.email", "global@example.invalid")
    git("config", "user.name", "Human")
    git("config", "user.email", "human@example.invalid")
    sandbox = {
        **environment,
        **spec.env,
        "BOOLEY_DIR": stamp.project_data_source,
        "BOOLEY_MCP_DEVELOPER_AGENT": "1",
    }
    applied = run_bounded_child(
        [sys.executable, *sandbox_spec.git_identity_command().split()[1:]],
        cwd=project,
        env=sandbox,
    )
    assert applied.returncode == 0, applied.stderr
    for env, expected in (
        (environment, "Human <human@example.invalid>"),
        (sandbox, "Dev <dev@localhost>"),
    ):
        git("-c", "commit.gpgSign=false", "commit", "--allow-empty", "-qm", "identity", env=env)
        assert (
            git("show", "-s", "--format=%an <%ae>|%cn <%ce>", env=env) == f"{expected}|{expected}"
        )
    assert git("config", "user.name") == "Human"
    assert git("config", "--global", "user.name") == "Human Global"


def test_runtime_directory_mount_requires_host_source_authority(issued) -> None:
    project, _spec, _stamp = issued
    with pytest.raises(
        runtime_spec.RuntimeSpecError, match="lacks an authorized Booley Directory"
    ):
        # private: the stamp schema refuses an empty source, so no issuance carries one here.
        runtime_spec._require_project_data_mount([], None, project)


def test_directory_alias_proof_refuses_missing_image_identity_before_docker(
    docker: FakeDocker,
) -> None:
    docker.forget_calls()
    # private: no public path hands this proof a missing image identity.
    with pytest.raises(
        runtime_spec.RuntimeSpecError, match="Sandbox image identity is unavailable"
    ):
        runtime_spec._project_data_alias_capable(None)

    assert docker.calls == []


def test_policy_change_requires_refresh_even_when_shell_exports_change(issued, monkeypatch):
    project, _spec, _ = issued
    for key in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"):
        monkeypatch.setenv(key, "SYNTHETIC")
    runtime_spec.validate_issued(project)
    (project / ".booley" / "booley.toml").write_text('[agent]\nauth="api_key"\n')
    record = runtime_spec.validate_issued(project)
    with pytest.raises(runtime_spec.SpecDriftError, match="out of date"):
        runtime_spec.require_current_spec(project, record)


def _set_toml(project: Path, toml: str) -> None:
    (project / ".booley" / "booley.toml").write_text(toml)


@pytest.fixture
def init_host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, issuable_project: Path) -> Path:
    """A host for the init-path builder; returns its disposable home.

    No Claude key and no external Booley Directory, ``TZ=UTC``, a Docker host that
    answers the memory probe, and a Project on the Claude provider.
    """
    home = tmp_path / "home"
    home.mkdir()
    for variable in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(variable, str(home))
    for key in ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY", "BOOLEY_DIR"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("TZ", "UTC")
    fake_docker_host(monkeypatch)
    _set_toml(issuable_project, '[agent]\nprovider="claude"\n')
    return home


_CLAUDE_PROVIDER = '[agent]\nprovider="claude"\n'
_SOURCE_TOMLS = {
    "provider": '[agent]\nprovider="codex"\n',
    "memory": _CLAUDE_PROVIDER + '[sandbox]\nmemory="8g"\n',
    "masks": _CLAUDE_PROVIDER + '[sandbox]\nmask_paths=["private"]\n',
    "skills": _CLAUDE_PROVIDER + "[sandbox]\nmount_host_skills=true\n",
    "token-seed": '[agent]\nprovider="codex"\nauth="api_key"\n',
}


def _change_source(
    setting: str, project: Path, home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Change the one source of the init-path spec that *setting* names."""
    config = project / ".booley" / "booley.toml"
    host_files = {
        "token-seed": (auth_token.token_path("codex"), "fixture"),
        "skills": (home / ".agents" / "skills" / "custom" / "SKILL.md", "fixture"),
    }
    if setting in _SOURCE_TOMLS:
        config.write_bytes(_SOURCE_TOMLS[setting].encode())
    if setting in host_files:
        target, text = host_files[setting]
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(text.encode())
    if setting == "timezone":
        monkeypatch.setenv("TZ", "Asia/Tbilisi")
    if setting == "credential-forwarding":
        monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "SYNTHETIC_REFRESH_OAUTH")
    if setting == "eda-policy":
        # A policy revision bump is a Booley upgrade, which no input reproduces.
        monkeypatch.setattr(
            eda_requirements, "POLICY_REVISION", eda_requirements.POLICY_REVISION + 1
        )


@pytest.mark.parametrize(
    "setting",
    [
        "unchanged",
        "provider",
        "memory",
        "masks",
        pytest.param("timezone", marks=_NEEDS_ZONE_DATABASE),
        "token-seed",
        "credential-forwarding",
        "skills",
        "eda-policy",
    ],
)
def test_current_spec_follows_each_source(
    issuable_project: Path,
    init_host: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    setting: str,
) -> None:
    """Refresh builds from these sources, so one the builder ignores keeps a stale Sandbox."""
    project = issuable_project
    request = runtime_spec.IssuanceRequest(project, "sha256:image")
    before = runtime_spec.preview_issuance(request).spec

    _change_source(setting, project, init_host, tmp_path, monkeypatch)

    after = runtime_spec.preview_issuance(request).spec
    assert (after != before) == (setting != "unchanged")


# private: no public entry runs the refresh adapter without building the image graph
# (`harness.session_refresh.refresh` converges it, then runs Project Initialization).
class _HeldImages(_RuntimeImages):
    """The production refresh adapter with the image lifecycle held at *image_id*."""

    def __init__(self, image_id: str) -> None:
        super().__init__()
        self.image = session_refresh.RefreshImage(image_id, None, None, False)

    def inspect(self, project_root: Path) -> None:
        """Skip: it needs the host runtime base, which these tests hold unchanged."""

    def converge(self, project_root: Path, *, verbose: bool) -> session_refresh.RefreshImage:
        """Skip the image graph build: the image stays, so only the spec can drift."""
        return self.image


def test_refresh_keeps_a_current_sandbox_and_replaces_a_drifted_one(
    issued, init_host: Path, docker: FakeDocker
) -> None:
    project, _spec, stamp = issued
    docker.networks[sandbox_spec.EGRESS_NETWORK] = {}

    first = session_refresh.refresh(project, _HeldImages(stamp.image_id))
    kept = session_refresh.refresh(project, _HeldImages(stamp.image_id))
    _set_toml(project, _SOURCE_TOMLS["masks"])
    replaced = session_refresh.refresh(project, _HeldImages(stamp.image_id))

    assert first.outcome == "created"
    assert (kept.outcome, kept.container_id) == ("kept", first.container_id)
    assert replaced.outcome == "replaced"
    assert replaced.previous_container_id == first.container_id
    reissued = runtime_spec.validate_issued(project).spec
    assert any(mount.target == "/work/private" for mount in reissued.bind_mounts)


def test_refresh_refuses_a_reissued_spec_the_configuration_no_longer_builds(
    issued, init_host: Path, docker: FakeDocker
) -> None:
    """Refresh compares the reissued spec before it removes the running Sandbox."""
    project, _spec, stamp = issued
    docker.networks[sandbox_spec.EGRESS_NETWORK] = {}
    first = session_refresh.refresh(project, _HeldImages(stamp.image_id))
    _set_toml(project, _SOURCE_TOMLS["masks"])
    adapter = _HeldImages(stamp.image_id)
    reissue = adapter.reissue

    def reissue_then_edit(root: Path) -> None:
        reissue(root)
        _set_toml(project, _SOURCE_TOMLS["memory"])

    adapter.reissue = reissue_then_edit  # type: ignore[method-assign]

    with pytest.raises(session_runtime.SessionError, match=r"(?s)out of date.*memory"):
        session_refresh.refresh(project, adapter)
    assert session_runtime.refresh_container_id(project) == first.container_id


def test_refresh_reissue_refuses_config_changed_since_preparation(issued, init_host: Path) -> None:
    project, _spec, stamp = issued
    adapter = _HeldImages(stamp.image_id)
    adapter.prepare_spec(project, adapter.image)
    before = runtime_spec.stamp_path(project).read_bytes()
    _set_toml(project, _SOURCE_TOMLS["memory"])

    with pytest.raises(runtime_spec.RuntimeSpecError, match="inputs changed"):
        adapter.reissue(project)

    assert runtime_spec.stamp_path(project).read_bytes() == before


def test_refresh_reissue_refuses_config_changed_while_taking_the_lease(
    issued, init_host: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project, _spec, stamp = issued
    adapter = _HeldImages(stamp.image_id)
    adapter.prepare_spec(project, adapter.image)
    before = runtime_spec.stamp_path(project).read_bytes()
    lease = eda_requirements.lease_requirements

    # The authority lease blocks on a host lock that no public input can time to a config write,
    # so the write is injected as the lease is taken.
    @contextmanager
    def changing_lease(*args, **kwargs):
        with lease(*args, **kwargs) as requirements:
            _set_toml(project, _SOURCE_TOMLS["memory"])
            yield requirements

    monkeypatch.setattr(eda_requirements, "lease_requirements", changing_lease)
    with pytest.raises(runtime_spec.RuntimeSpecError, match="inputs changed"):
        adapter.reissue(project)

    assert runtime_spec.stamp_path(project).read_bytes() == before


# `init_host` comes first: `licensed_project` then writes the Vivado settings over its own.
def test_refresh_sees_relay_drift_behind_an_unchanged_spec(
    init_host: Path, licensed_project: Path, docker: FakeDocker
) -> None:
    project = licensed_project
    adapter = _HeldImages("sha256:image")
    adapter.prepare_spec(project, adapter.image)
    adapter.reissue(project)
    adapter.prepare_spec(project, adapter.image)
    assert adapter.spec_is_current(project)

    docker.images[flexnet_docker.RELAY_IMAGE] = "sha256:" + "e" * 64

    issued_spec = sandbox_spec.comparable(runtime_spec.load_issued_record(project).spec)
    assert init_cmd.current_interactive_spec(project, "sha256:image") == issued_spec
    refreshed = _HeldImages("sha256:image")
    refreshed.prepare_spec(project, refreshed.image)
    assert not refreshed.spec_is_current(project)


def test_disabled_flow_still_checks_the_issued_grant(licensed_project: Path) -> None:
    project = licensed_project
    issue_project(project, agent_app=sandbox_spec.APP_NONE)
    _set_toml(project, "[flows.fpga]\nenabled = false\n")
    assert runtime_spec.validate_issued(project).issuance.license_profile == "site"

    eda_grant_support.revoke_grant(project)

    with pytest.raises(
        runtime_spec.RuntimeSpecError, match="core policy or hardening has drifted"
    ):
        runtime_spec.validate_issued(project)


@pytest.mark.parametrize(
    ("hold", "held", "operation", "refusal"),
    [
        pytest.param(hold_os_opens, 1, "validate", None, id="stamp-read"),
        pytest.param(
            hold_os_opens,
            100,
            "validate",
            (runtime_spec.IssuanceUnavailableError, None),
            id="stamp-read-lasting",
        ),
        pytest.param(hold_replaces, 1, "reissue", None, id="stamp-write"),
        pytest.param(hold_unlinks, 1, "invalidate", None, id="invalidation"),
    ],
)
def test_issuance_file_access_retries_a_sharing_error(
    issued,
    monkeypatch: pytest.MonkeyPatch,
    hold: Callable[[pytest.MonkeyPatch, dict[Path, int]], Counter[Path]],
    held: int,
    operation: str,
    refusal: tuple[type[Exception], str | None] | None,
) -> None:
    project, _spec, _stamp = issued
    stamp = runtime_spec.stamp_path(project)
    operations = {
        "validate": lambda: runtime_spec.validate_issued(project),
        "reissue": lambda: issue_project(project),
        "invalidate": lambda: runtime_spec.invalidate_project(str(project.resolve())),
    }
    attempts = hold(monkeypatch, {stamp: held})

    if refusal is None:
        operations[operation]()
        assert attempts[stamp] >= 2
        assert stamp.exists() == (operation != "invalidate")
        return
    error, match = refusal
    with pytest.raises(error, match=match) as raised:
        operations[operation]()
    assert "withdrawn" not in str(raised.value)
    assert getattr(raised.value.__cause__, "winerror", None) == 32
    assert attempts[stamp] > 1


# --- multi-CLI Sandbox issuance (#2894) ----------------------------------------------


def _init_path_spec(project: Path, app: str) -> sandbox_spec.SandboxSpec:
    """The sealed spec ``booley init`` previews for *app*."""
    return runtime_spec.preview_issuance(
        runtime_spec.IssuanceRequest(project, None, agent_app=app)
    ).spec


def _multi_cli_host(
    issued, monkeypatch, toml: str, *, env: Mapping[str, str] | None = None
) -> tuple[Path, Path]:
    """Give the Project of *issued* the host *toml* and a login for both Agent CLIs.

    The host home holds a login for both Agent CLIs and a Claude config; *env* is what
    the host exports. Returns ``(project, home)``.
    """
    project = issued[0]
    home = project.parent / "credential-home"
    home.mkdir(exist_ok=True)
    for variable in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(variable, str(home))
    for key in (
        *auth_token.CREDENTIAL_ENV_KEYS,
        "BOOLEY_AGENT_APP",
        "BOOLEY_DIR",
        "BOOLEY_GATEWAY_TOKEN",
        "BOOLEY_GATEWAY_TOKEN_COMMAND",
        "BOOLEY_GATEWAY_URL",
        "BOOLEY_PRIMARY_AUTH",
        "BOOLEY_PRIMARY_PROVIDER",
        "CODEX_HOME",
    ):
        monkeypatch.delenv(key, raising=False)
    for key, value in (env or {}).items():
        monkeypatch.setenv(key, value)
    logins = {
        "claude": {"claudeAiOauth": {"accessToken": "SYNTHETIC_CLAUDE_LOGIN"}},
        "codex": {"tokens": {"access_token": "SYNTHETIC_CODEX_LOGIN"}, "OPENAI_API_KEY": None},
    }
    for cli, body in logins.items():
        login = auth_token.subscription_creds_path(cli)
        login.parent.mkdir(parents=True, exist_ok=True)
        login.write_bytes(json.dumps(body).encode())
    (home / ".claude.json").write_bytes(json.dumps({"hasCompletedOnboarding": True}).encode())
    _set_toml(project, toml)
    return project, home


def _multi_cli_project(
    issued, monkeypatch, toml: str, app: str = "claude", *, env: Mapping[str, str] | None = None
):
    """The sealed spec for *app* that the init path previews from *toml*.

    Returns ``(project, spec, home)``; see `_multi_cli_host` for the host.
    """
    project, home = _multi_cli_host(issued, monkeypatch, toml, env=env)
    return project, _init_path_spec(project, app), home


_CLAUDE_AND_CODEX = '[agent]\nclis = ["claude", "codex"]\ndefault = "claude"\n'
_CLAUDE_ONLY = '[agent]\nclis = ["claude"]\n'


def _issued_t3_policy_file(spec: sandbox_spec.SandboxSpec) -> Path:
    matches = [m for m in spec.bind_mounts if m.target == "/etc/t3code/policy.json"]
    assert len(matches) == 1, f"expected one T3 policy mount, got {matches!r}"
    resolved = host_path_from_docker_mount(matches[0].source)
    assert resolved is not None
    return resolved


def test_reissue_after_a_clis_change_rewrites_the_t3_code_policy(
    issued, docker: FakeDocker, monkeypatch
):
    image_policy = (
        b'{"limits": {"maxRuntimeMode": "approval",'
        b' "providers": {"allowedDrivers": ["claudeAgent", "codex"]}},'
        b' "settings": {"defaultProjectScripts": {"locked": true, "value": []}}}'
    )
    project, _home = _multi_cli_host(issued, monkeypatch, _CLAUDE_ONLY)
    docker.images = dict.fromkeys(docker.images, sandbox_image("sha256:image", image_policy))
    issued_spec, _ = issue_project(project, agent_app="claude")
    policy_dir = config_dir() / "t3code-policies"
    assert not (project.resolve() / ".devcontainer").exists()
    policy_file = _issued_t3_policy_file(issued_spec)
    assert policy_file.parent == policy_dir
    narrowed = policy_file.read_bytes()
    assert policy_file.name == f"{hashlib.sha256(narrowed).hexdigest()}.json"
    if os.name != "nt":
        assert stat.S_IMODE(policy_dir.stat().st_mode) == 0o700
        assert stat.S_IMODE(policy_file.stat().st_mode) == 0o644
    mount = sandbox_spec.BindMount(
        docker_mount_path(policy_file), "/etc/t3code/policy.json", readonly=True
    )
    assert mount in issued_spec.bind_mounts
    limits = json.loads(narrowed)["limits"]
    assert limits["providers"]["allowedDrivers"] == ["claudeAgent"]
    assert limits["maxRuntimeMode"] == "approval"

    def make_policy_writable(doc: dict[str, Any]) -> None:
        for bind in doc["sandbox_spec"]["bind_mounts"]:
            if bind["target"] == runtime_spec.T3_POLICY_TARGET:
                bind["readonly"] = False

    saved = runtime_spec.stamp_path(project).read_bytes()
    _reseal_v6_stamp(project, make_policy_writable)
    with pytest.raises(runtime_spec.RuntimeSpecError, match="exact read-only"):
        runtime_spec.validate_issued(project)
    runtime_spec.stamp_path(project).write_bytes(saved)

    _multi_cli_host(issued, monkeypatch, _CLAUDE_AND_CODEX)
    reissued, _ = issue_project(project, agent_app="claude")
    assert reissued.image == issued_spec.image
    reissued_file = _issued_t3_policy_file(reissued)
    assert reissued_file != policy_file
    assert not policy_file.exists()
    reissued_policy = json.loads(reissued_file.read_bytes())
    assert reissued_policy["limits"]["providers"] == {
        "allowedDrivers": ["claudeAgent", "codex"],
        "instances": {"codex": {"locked": True}},
    }


@pytest.mark.skipif(os.name == "nt", reason="creating a symlink needs a Windows privilege")
def test_issuance_refuses_a_symlinked_t3_code_policy(issued, monkeypatch):
    project, _home = _multi_cli_host(issued, monkeypatch, _CLAUDE_ONLY)
    preview = runtime_spec.preview_issuance(
        runtime_spec.IssuanceRequest(project, None, agent_app="claude")
    )
    link = _issued_t3_policy_file(preview.spec)
    link.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    link.parent.chmod(0o700)
    link.symlink_to(project / "elsewhere.json")
    with pytest.raises(runtime_spec.RuntimeSpecError, match="symlink"):
        issue_project(project, agent_app="claude")
    assert link.is_symlink()


def test_interrupted_policy_copy_leaves_the_issued_spec_alone(issued, monkeypatch):
    project, _home = _multi_cli_host(issued, monkeypatch, _CLAUDE_ONLY)
    answer = idk.run_docker

    # Every call still reaches the shared fake; only a Ctrl-C mid-copy, which a
    # program on PATH cannot deliver to this process, is added.
    def interrupted(args: list[str], **kwargs: object):
        if args[:2] == ["container", "cp"]:
            raise KeyboardInterrupt
        return answer(args, **kwargs)

    monkeypatch.setattr("booley.runtime.host_docker.run_docker", interrupted)
    before = runtime_spec.stamp_path(project).read_bytes()
    with pytest.raises(KeyboardInterrupt):
        runtime_spec.issue(runtime_spec.IssuanceRequest(project, None, agent_app="claude"))
    assert runtime_spec.stamp_path(project).read_bytes() == before


@pytest.mark.parametrize(
    ("image_policy", "message"),
    [(None, "has no T3 Code policy"), (b"not json", "limits.providers.allowedDrivers")],
    ids=["missing", "unusable"],
)
def test_issuance_refuses_an_image_without_a_usable_t3_code_policy(
    issued, docker: FakeDocker, monkeypatch, image_policy, message
):
    project, _home = _multi_cli_host(issued, monkeypatch, _CLAUDE_ONLY)
    docker.images = dict.fromkeys(docker.images, sandbox_image("sha256:image", image_policy))
    with pytest.raises(runtime_spec.RuntimeSpecError, match=message):
        issue_project(project, agent_app="claude")
    assert not (project / ".devcontainer").exists()


def _loosen(policy: Path, _project: Path) -> None:
    loosened = policy.read_bytes().replace(b'"connect": false', b'"connect": true')
    assert loosened != policy.read_bytes()
    policy.write_bytes(loosened)


def _relink(policy: Path, project: Path) -> None:
    # Same bytes, but no longer the regular file issuance wrote.
    writable = project / ".booley" / "policy.json"
    writable.write_bytes(policy.read_bytes())
    policy.unlink()
    symlink_or_skip(policy, writable)


@pytest.mark.parametrize("tamper", [_loosen, _relink], ids=["rewritten", "symlinked"])
def test_validate_refuses_a_t3_code_policy_changed_since_issuance(issued, monkeypatch, tamper):
    project, _home = _multi_cli_host(issued, monkeypatch, _CLAUDE_ONLY)
    issued_spec, _ = issue_project(project, agent_app="claude")
    runtime_spec.validate_issued(project)
    tamper(_issued_t3_policy_file(issued_spec), project)
    with pytest.raises(runtime_spec.RuntimeSpecError, match="T3 Code policy"):
        runtime_spec.validate_issued(project)


def test_a_tracked_devcontainer_is_issued_and_admitted(
    issuable_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _HOST_GIT is not None, "real Git is required to track the folder"
    project = issuable_project
    path = _write_hand_written_devcontainer(project)
    run_bounded_child([_HOST_GIT, "-C", str(project), "init", "-q"], check=True)
    run_bounded_child([_HOST_GIT, "-C", str(project), "add", "-f", str(path)], check=True)
    monkeypatch.setenv("PATH", os.pathsep.join((os.environ["PATH"], str(Path(_HOST_GIT).parent))))
    request = runtime_spec.IssuanceRequest(project, None)

    preview = runtime_spec.preview_issuance(request)
    stamp = runtime_spec.issue(request, expected=preview).issuance

    assert path.read_bytes() == _HAND_WRITTEN_SPEC
    assert runtime_spec.validate_issued(project).issuance == stamp


_GATEWAY_TOML = (
    '[agent]\nclis = ["claude", "codex"]\ndefault = "claude"\n\n'
    '[agent.auth]\nclaude = "subscription"\ncodex = "gateway"\n'
)
_GATEWAY_ENV = {
    "BOOLEY_GATEWAY_URL": "https://gw.example/v1",
    "BOOLEY_GATEWAY_TOKEN": "SYNTHETIC_GATEWAY_TOKEN",
}


def _mixed_toml(claude: str, codex: str) -> str:
    return _CLAUDE_AND_CODEX + f'\n[agent.auth]\nclaude = "{claude}"\ncodex = "{codex}"\n'


@pytest.mark.parametrize(
    ("toml", "app", "env", "policies", "primary"),
    [
        pytest.param(
            _CLAUDE_AND_CODEX,
            "claude",
            {},
            {"claude": "subscription", "codex": "subscription"},
            "subscription",
            id="two-clis",
        ),
        pytest.param(
            _GATEWAY_TOML,
            "claude",
            _GATEWAY_ENV,
            {"claude": "subscription", "codex": "gateway"},
            "subscription",
            id="gateway",
        ),
        # The legacy ``provider`` key allows its single app under the primary policy.
        pytest.param(
            '[agent]\nprovider = "claude"\n',
            "claude",
            {},
            {"claude": "subscription"},
            "subscription",
            id="legacy-provider-key",
        ),
        # No CLI is seeded for ``none``.
        pytest.param(
            '[agent]\nauth = "subscription"\n', "none", {}, {}, "subscription", id="none-app"
        ),
        pytest.param(
            _mixed_toml("subscription", "api_key"),
            "claude",
            {},
            {"claude": "subscription", "codex": "api_key"},
            "subscription",
            id="mixed-claude-subscription",
        ),
        pytest.param(
            _mixed_toml("api_key", "subscription"),
            "claude",
            {},
            {"claude": "api_key", "codex": "subscription"},
            "api_key",
            id="mixed-claude-api-key",
        ),
    ],
)
def test_multi_cli_spec_issues_and_validates(
    issued, monkeypatch, toml, app, env, policies, primary
):
    project, spec, _ = _multi_cli_project(issued, monkeypatch, toml, app, env=env)

    assert spec.cli_policies == policies
    assert spec.env["BOOLEY_PRIMARY_AUTH"] == primary
    project_id = sandbox_spec.canonical_project_id(project)
    for cli, policy in policies.items():
        assert sandbox_spec.state_volume_mount(cli, project_id, policy) in _volumes(spec)
    issue_project(project, agent_app=app)
    runtime_spec.validate_issued(project)


# Login seed targets in the Sandbox home.
_CLAUDE_CREDS_SEED = f"{sandbox_spec.AGENT_HOME}/.claude-creds-seed.json"
_CODEX_LOGIN_SEED = f"{sandbox_spec.AGENT_HOME}/.codex-auth-seed.json"
_CODEX_TOKEN_SEED = f"{sandbox_spec.AGENT_HOME}/{auth_token.TOKEN_SEED_BASENAME['codex']}"


@pytest.mark.parametrize(
    ("toml", "changed", "refusal"),
    [
        pytest.param(
            '[agent]\ndefault = "claude"\n',
            '[agent]\ndefault = "codex"\n',
            r"exceed \[agent\] clis$",
            id="default-without-clis",
        ),
        pytest.param(_CLAUDE_ONLY, _CLAUDE_AND_CODEX, None, id="clis-change"),
        pytest.param(
            _CLAUDE_ONLY,
            _CLAUDE_ONLY + '[agent.auth]\ncodex = "subscription"\n',
            r"\[agent\] is invalid",
            id="invalid-agent-config",
        ),
    ],
)
def test_agent_config_change_after_issuance_requires_refresh(
    issued, monkeypatch, toml, changed, refusal
):
    project, _home = _multi_cli_host(issued, monkeypatch, toml)
    issue_project(project, agent_app="claude")
    runtime_spec.validate_issued(project)
    _set_toml(project, changed)
    if refusal is None:  # the widened list is the rebuild's to refuse, not the validator's
        record = runtime_spec.validate_issued(project)
        with pytest.raises(runtime_spec.SpecDriftError, match="out of date"):
            runtime_spec.require_current_spec(project, record)
        return
    with pytest.raises(runtime_spec.RuntimeSpecError, match=refusal):
        runtime_spec.validate_issued(project)


def _targets(spec: sandbox_spec.SandboxSpec) -> list[str]:
    return [mount.target for mount in (*spec.bind_mounts, *spec.volume_mounts)]


def _volumes(spec: sandbox_spec.SandboxSpec) -> list[str]:
    return [f"source={m.source},target={m.target},type=volume" for m in spec.volume_mounts]


def _hooks(spec: sandbox_spec.SandboxSpec) -> str:
    return spec.post_create_command + "; " + spec.post_start_command


def test_init_path_seeds_each_listed_cli_under_its_own_policy(issued, monkeypatch):
    auth_token.store_token("SYNTHETIC_STORED_CODEX", "codex")
    keys = {"OPENAI_API_KEY": "SYNTHETIC_OPENAI", "ANTHROPIC_API_KEY": "SYNTHETIC_ANTHROPIC"}

    project, spec, _ = _multi_cli_project(
        issued, monkeypatch, _mixed_toml("subscription", "api_key"), env=keys
    )

    assert spec.env["BOOLEY_AGENT_APP"] == "claude"
    assert spec.env["BOOLEY_AGENT_CLIS"] == "claude=subscription,codex=api_key"
    assert spec.env["BOOLEY_PRIMARY_AUTH"] == "subscription"
    # subscription never forwards the Anthropic key
    assert spec.forwarded_env_keys == ("OPENAI_API_KEY",)
    targets = _targets(spec)
    assert _CLAUDE_CREDS_SEED not in targets  # subscription never copies host logins
    assert _CODEX_TOKEN_SEED in targets
    assert _CODEX_LOGIN_SEED not in targets  # api_key leaves the Codex login behind
    project_id = sandbox_spec.canonical_project_id(project)
    assert _volumes(spec) == [
        sandbox_spec.state_volume_mount("claude", project_id),
        sandbox_spec.state_volume_mount("codex", project_id, "api_key"),
        sandbox_spec.t3_state_volume_mount(project_id),
    ]
    assert ".codex/auth.json" not in _hooks(spec)
    assert ".claude/.credentials.json" not in _hooks(spec)


@pytest.mark.parametrize("auth", ["", 'auth = "visitor"\n'], ids=["missing", "recorded-visitor"])
def test_single_cli_spec_seeds_only_claude_as_before(issued, monkeypatch, auth):
    project, spec, _ = _multi_cli_project(
        issued, monkeypatch, _CLAUDE_ONLY + auth, env={"OPENAI_API_KEY": "SYNTHETIC_OPENAI"}
    )

    assert spec.env["BOOLEY_AGENT_CLIS"] == "claude=subscription"
    assert spec.env["BOOLEY_PRIMARY_AUTH"] == "subscription"
    assert spec.forwarded_env_keys == ()
    assert _CODEX_LOGIN_SEED not in _targets(spec)
    assert _CLAUDE_CREDS_SEED not in _targets(spec)
    project_id = sandbox_spec.canonical_project_id(project)
    assert _volumes(spec) == [
        sandbox_spec.state_volume_mount("claude", project_id),
        sandbox_spec.t3_state_volume_mount(project_id),
    ]
    assert ".codex" not in _hooks(spec)
    assert (
        spec.post_start_command
        == f"{sandbox_spec.git_identity_command()} && {sandbox_spec.mcp_post_start_command()}"
    )


def test_init_path_refuses_a_forbidden_cli(issued, monkeypatch):
    project, _spec, _home = _multi_cli_project(issued, monkeypatch, _CLAUDE_ONLY)

    with pytest.raises(runtime_spec.RuntimeSpecError, match=r"codex is not in .*clis"):
        _init_path_spec(project, "codex")


def test_issuance_refuses_external_image_without_booley_mount_point(
    issued, docker: FakeDocker
) -> None:
    """An image built for an older Booley (and one the user manages) has no /booley."""
    project, _spec, _stamp = issued
    docker.images = dict.fromkeys(docker.images, sandbox_image("sha256:" + "c" * 64))
    docker.answer("run", "--rm", "--entrypoint=python3", stdout="absent")
    before = runtime_spec.stamp_path(project).read_bytes()
    project_image.project_data_alias_capable.cache_clear()
    try:
        with pytest.raises(runtime_spec.RuntimeSpecError, match="booley init --seed") as caught:
            runtime_spec.preview_issuance(runtime_spec.IssuanceRequest(project, None))
    finally:
        project_image.project_data_alias_capable.cache_clear()

    assert "rebuild or pull" in str(caught.value)
    assert runtime_spec.stamp_path(project).read_bytes() == before


_CLAUDE_SUBSCRIPTION = _CLAUDE_ONLY + '\n[agent.auth]\nclaude = "subscription"\n'
_CLAUDE_API_KEY = _CLAUDE_ONLY + '\n[agent.auth]\nclaude = "api_key"\n'


def _claude_volume(spec: sandbox_spec.SandboxSpec) -> str:
    return _volumes(spec)[0]


def test_unset_to_explicit_subscription_reissue_keeps_the_login_volume(issued, monkeypatch):
    project, _home = _multi_cli_host(issued, monkeypatch, _CLAUDE_ONLY)
    auto_spec, _ = issue_project(project, agent_app="claude")
    auto_volume = _claude_volume(auto_spec)

    _multi_cli_host(issued, monkeypatch, _CLAUDE_SUBSCRIPTION)
    subscription_spec, _ = issue_project(project, agent_app="claude")

    assert subscription_spec.cli_policies == {"claude": "subscription"}
    assert _claude_volume(subscription_spec) == auto_volume
    runtime_spec.validate_issued(project)


def _issued_claude_volume(project: Path) -> str:
    mount = runtime_spec.load_issued_record(project).spec.volume_mounts[0]
    return f"source={mount.source},target={mount.target},type=volume"


def _record_v5_issuance(project: Path, volume: str) -> Path:
    """Leave *project* as a v5 Booley did: a spec file mounting *volume* and its digest."""
    request = runtime_spec.IssuanceRequest(project, None, agent_app="claude")
    preview = runtime_spec.preview_issuance(request)
    runtime_spec.issue(request)
    mounts = _volumes(preview.spec)
    mounts[0] = volume
    digest = hashlib.sha256(write_v5_spec_file(project, mounts)).hexdigest()
    path = devcontainer_path(project)

    def to_v5(document: dict) -> None:
        document["version"] = 5
        document["file_sha256"] = digest
        document.pop("sandbox_spec")

    rewrite_stamp(project, to_v5)
    return path


@pytest.mark.parametrize("edited", [False, True], ids=["v5-spec", "v5-spec-edited"])
def test_reissue_keeps_a_legacy_subscription_volume(issued, monkeypatch, edited: bool):
    project, _home = _multi_cli_host(issued, monkeypatch, _CLAUDE_SUBSCRIPTION)
    project_id = sandbox_spec.canonical_project_id(project)
    legacy = sandbox_spec.state_volume_mount("claude", project_id, "subscription", legacy=True)
    path = _record_v5_issuance(project, legacy)
    expected = legacy
    if edited:
        # Bytes the v5 record does not vouch for are no evidence: the shared volume.
        path.write_bytes(path.read_bytes() + b"\n")
        expected = sandbox_spec.state_volume_mount("claude", project_id, "subscription")

    for _refresh in range(2):  # the v5-to-v6 re-issue, then one from the v6 record
        runtime_spec.issue(runtime_spec.IssuanceRequest(project, None, agent_app="claude"))
        assert _issued_claude_volume(project) == expected
        runtime_spec.validate_issued(project)
        path.unlink(missing_ok=True)

    # Moving the CLI off ``subscription`` takes the policy's own volume.
    spec = _multi_cli_project(issued, monkeypatch, _CLAUDE_API_KEY)[1]
    assert _claude_volume(spec) == sandbox_spec.state_volume_mount("claude", project_id, "api_key")


def _missing(project: Path, path: Path) -> None:
    path.unlink()


def _directory(project: Path, path: Path) -> None:
    path.unlink()
    path.mkdir()


def _link_to_a_copy(project: Path, path: Path) -> None:
    copy_of_spec = path.rename(project / "v5-copy.json")
    symlink_or_skip(path, copy_of_spec)


def _fifo(project: Path, path: Path) -> None:
    path.unlink()
    os.mkfifo(path)


def _recorded_non_json(project: Path, path: Path) -> None:
    path.write_bytes(b"not json")
    digest = hashlib.sha256(b"not json").hexdigest()
    rewrite_stamp(project, lambda document: document.update(file_sha256=digest))


def _record_without_digest(project: Path, path: Path) -> None:
    rewrite_stamp(project, lambda document: document.pop("file_sha256"))


def _unreadable_v6_record(project: Path, path: Path) -> None:
    rewrite_stamp(project, lambda document: document.update(version=6, sandbox_spec={}))


_POSIX_ONLY = pytest.mark.skipif(os.name == "nt", reason="needs POSIX open flags and FIFOs")


@pytest.mark.parametrize(
    "damage",
    [
        _missing,
        _directory,
        pytest.param(_link_to_a_copy, marks=_POSIX_ONLY),
        pytest.param(_fifo, marks=_POSIX_ONLY),
        _recorded_non_json,
        _record_without_digest,
        _unreadable_v6_record,
    ],
)
def test_reissue_takes_the_shared_volume_without_legacy_evidence(
    issued, monkeypatch: pytest.MonkeyPatch, damage: Callable[[Path, Path], None]
) -> None:
    project, _home = _multi_cli_host(issued, monkeypatch, _CLAUDE_SUBSCRIPTION)
    project_id = sandbox_spec.canonical_project_id(project)
    legacy = sandbox_spec.state_volume_mount("claude", project_id, "subscription", legacy=True)
    damage(project, _record_v5_issuance(project, legacy))

    runtime_spec.issue(runtime_spec.IssuanceRequest(project, None, agent_app="claude"))

    shared = sandbox_spec.state_volume_mount("claude", project_id, "subscription")
    assert _issued_claude_volume(project) == shared


def _v5_spec(issued, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The spec file of a Project a v5 Booley issued; no Git on ``PATH`` yet."""
    project, _home = _multi_cli_host(issued, monkeypatch, _CLAUDE_SUBSCRIPTION)
    project_id = sandbox_spec.canonical_project_id(project)
    legacy = sandbox_spec.state_volume_mount("claude", project_id, "subscription", legacy=True)
    return _record_v5_issuance(project, legacy)


def _host_git(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Make *project* a repository and put the host's Git on ``PATH``, after the fakes."""
    assert _HOST_GIT is not None, "real Git is required to prove a file untracked"
    monkeypatch.setenv("PATH", os.pathsep.join((os.environ["PATH"], str(Path(_HOST_GIT).parent))))
    git(project, "init", "-q")


def _racing_git(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, script: str) -> None:
    """A Git that tracks nothing and runs *script* in the Project before it answers."""
    PathToolFake.install(tmp_path / "git-bin", "git", monkeypatch).answer(
        "ls-files", script=script
    )


def _reissue(project: Path) -> None:
    runtime_spec.issue(runtime_spec.IssuanceRequest(project, None, agent_app="claude"))


@_POSIX_ONLY
@pytest.mark.parametrize("sibling", [None, b"edited\n"], ids=["alone", "edited-sibling"])
def test_v5_reissue_removes_the_v5_spec_file(
    issued, monkeypatch: pytest.MonkeyPatch, sibling: bytes | None
) -> None:
    project = issued[0]
    path = _v5_spec(issued, monkeypatch)
    policy = path.with_name("t3code-policy.json")
    if sibling is not None:
        policy.write_bytes(sibling)
    _host_git(project, monkeypatch)

    _reissue(project)

    assert not path.exists()
    assert path.parent.exists() is (sibling is not None)
    if sibling is not None:
        assert policy.read_bytes() == sibling


@_POSIX_ONLY
@pytest.mark.parametrize(
    "case",
    [
        "git-missing",
        "git-fails",
        "tracked",
        "tracked-gitlink",
        "tracked-other-case",
        "tracked-literal-pathspecs",
        "hardlinked",
        "edited",
        "edited-during-git",
        "linked-directory",
        "fifo",
    ],
)
def test_v5_reissue_keeps_an_unproven_spec_file(
    issued, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, case: str
) -> None:
    project = issued[0]
    path = _v5_spec(issued, monkeypatch)
    expected = path.read_bytes()
    if case == "git-fails":
        fake = PathToolFake.install(tmp_path / "git-bin", "git", monkeypatch)
        fake.answer("ls-files", returncode=128, stderr="fatal: not a git repository\n")
    elif case == "edited-during-git":
        _racing_git(tmp_path, monkeypatch, f"open({str(path)!r}, 'ab').write(b'\\n')")
        expected += b"\n"
    elif case != "git-missing":
        _host_git(project, monkeypatch)
    if case in {"tracked", "tracked-literal-pathspecs"}:
        git(project, "add", "-f", str(path))
        if case == "tracked-literal-pathspecs":
            monkeypatch.setenv("GIT_LITERAL_PATHSPECS", "1")
    elif case in {"tracked-gitlink", "tracked-other-case"}:
        directory = ".devcontainer" if case == "tracked-gitlink" else ".DevContainer"
        entry = f"160000,{'a' * 40},{directory}/module"
        git(project, "update-index", "--add", "--cacheinfo", entry)
    elif case == "hardlinked":
        os.link(path, tmp_path / "other-name")
    elif case == "edited":
        expected += b"\n"
        path.write_bytes(expected)
    elif case == "linked-directory":
        outside = path.parent.rename(tmp_path / "outside")
        symlink_or_skip(path.parent, outside, target_is_directory=True)
    elif case == "fifo":
        _fifo(project, path)

    _reissue(project)

    if case == "fifo":
        assert stat.S_ISFIFO(path.lstat().st_mode)
    else:
        assert path.read_bytes() == expected


@_POSIX_ONLY
@pytest.mark.parametrize("case", ["fsmonitor", "grown-huge", "no-dir-fd"])
def test_v5_spec_cleanup_host_hazards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    project = tmp_path.resolve() / "project"
    path = devcontainer_path(project)
    path.parent.mkdir(parents=True)
    path.write_bytes(b"{}\n")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    git(project, "init", "-q")
    marker = tmp_path / "monitor-ran"
    if case == "fsmonitor":
        monitor = tmp_path / "monitor.sh"
        monitor.write_bytes(f"#!/bin/sh\ntouch '{marker}'\n".encode())
        monitor.chmod(0o755)
        git(project, "config", "core.fsmonitor", str(monitor))
    elif case == "grown-huge":
        os.truncate(path, 1 << 40)  # sparse; reading it whole raises MemoryError
    else:  # what Windows reports
        monkeypatch.setattr(os, "supports_dir_fd", frozenset())

    # Imported here so the base, which lacks the module, still collects this file.
    from booley.runtime.session import legacy_spec_file

    legacy_spec_file.remove_v5_spec_file(project, digest)

    assert path.exists() is (case != "fsmonitor")
    assert not marker.exists()


@_POSIX_ONLY
def test_v5_spec_cleanup_removes_only_from_the_held_directory(
    issued, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    project = issued[0]
    path = _v5_spec(issued, monkeypatch)
    content = path.read_bytes()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / path.name).write_bytes(content)
    # The swap lands between the hash and the removal.
    _racing_git(
        tmp_path,
        monkeypatch,
        "import os; os.rename('.devcontainer', '.devcontainer-held'); "
        f"os.symlink({str(outside)!r}, '.devcontainer')",
    )

    _reissue(project)

    assert (outside / path.name).read_bytes() == content
    assert path.parent.is_symlink()
    assert list((project / ".devcontainer-held").iterdir()) == []


@_POSIX_ONLY
def test_a_v6_record_never_removes_the_v5_spec_file(
    issued, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = issued[0]
    path = _v5_spec(issued, monkeypatch)
    content = path.read_bytes()
    _reissue(project)  # no Git yet, so the version-5 file stays
    _host_git(project, monkeypatch)

    _reissue(project)

    assert path.read_bytes() == content


def _write_agent_toml(project: Path, extra: str = "") -> None:
    _set_toml(project, _CLAUDE_PROVIDER + extra)


@pytest.mark.parametrize("expected", [False, True], ids=["fresh", "expected"])
def test_issue_never_issues_the_previews_copy(
    issuable_project: Path, init_host: Path, expected: bool
) -> None:
    del init_host
    project = issuable_project
    ask = runtime_spec.IssuanceRequest(project, None)
    before = runtime_spec.preview_issuance(ask)
    _write_agent_toml(project, '[sandbox]\nmask_paths = ["secret"]\n')

    if expected:
        with pytest.raises(runtime_spec.RuntimeSpecError, match="inputs changed after"):
            runtime_spec.issue(ask, expected=before)
        assert not runtime_spec.stamp_path(project).exists()
        return
    outcome = runtime_spec.issue(ask)

    binds = runtime_spec.load_issued_record(project).spec.bind_mounts
    assert any(mount.target == "/work/secret" for mount in binds)
    assert outcome.issuance.spec_sha256 != before.digest
    assert runtime_spec.preview_issuance(ask).issued == outcome.issuance


def test_issuance_refuses_what_admission_refuses(issued) -> None:
    """A generated spec admission refuses is not issued (ADR 0104)."""
    project, _spec, _stamp = issued
    before = runtime_spec.stamp_path(project).read_bytes()
    _set_toml(project, '[sandbox]\nmask_paths = ["x", "x/"]\n')
    ask = runtime_spec.IssuanceRequest(project, None)

    for run in (runtime_spec.preview_issuance, runtime_spec.issue):
        with pytest.raises(runtime_spec.RuntimeSpecError, match="duplicate mount target"):
            run(ask)
    assert runtime_spec.stamp_path(project).read_bytes() == before


def test_preview_and_issue_return_the_mask_warning_and_print_nothing(
    issuable_project: Path, init_host: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    del init_host
    _write_agent_toml(issuable_project, '[sandbox]\nmask_paths = ["ok/path", "../escape"]\n')
    ask = runtime_spec.IssuanceRequest(issuable_project, None)

    mounts = [runtime_spec.preview_issuance(ask).mounts, runtime_spec.issue(ask).mounts]

    for seen in mounts:
        assert seen.mask_paths == ()
        assert "no paths will be masked" in seen.mask_paths_warning
    assert capsys.readouterr() == ("", "")


_VIVADO_TOML = '[flows.fpga]\nenabled = true\n[eda.vivado]\nprovisioning = "image"\n'


def test_preview_reports_a_missing_relay_image_as_a_mismatch(
    licensed_project: Path, docker: FakeDocker
) -> None:
    ask = runtime_spec.IssuanceRequest(licensed_project, None, agent_app=sandbox_spec.APP_NONE)
    runtime_spec.issue(ask)
    stamp = runtime_spec.stamp_path(licensed_project)
    stamp_bytes = stamp.read_bytes()
    del docker.images[flexnet_docker.RELAY_IMAGE]

    preview = runtime_spec.preview_issuance(ask)

    assert preview.issued is None
    assert "relay" in preview.mismatch.lower()
    assert stamp.read_bytes() == stamp_bytes


_MATRIX = ("11111", "11010", "10101", "01100", "00011", "00000")


@pytest.mark.parametrize("row", _MATRIX)
def test_issue_writes_identical_bytes_and_stamp_for_the_same_inputs(
    row: str, request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A strength-2 covering array of licensed, masked, skills, gateway and PDK."""
    licensed, masked, skills, gateway, pdk = (flag == "1" for flag in row)
    project = request.getfixturevalue("licensed_project" if licensed else "issuable_project")
    toml = (_VIVADO_TOML if licensed else "") + _CLAUDE_AND_CODEX
    toml += f'[agent.auth]\nclaude = "subscription"\ncodex = "{"gateway" if gateway else "subscription"}"\n'
    toml += (
        "[sandbox]\n"
        + 'mask_paths = ["secret"]\n' * masked
        + "mount_host_skills = true\n" * skills
    )
    env = _GATEWAY_ENV if gateway else {}
    _, home = _multi_cli_host((project,), monkeypatch, toml, env=env)
    monkeypatch.setenv("TZ", "UTC")
    if skills:
        skill = home / ".agents" / "skills" / "custom" / "SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_bytes(b"fixture")
    runtime_spec.stamp_store().private.ensure_directory()  # the private config chain comes first
    cache = config_dir() / "pdk" / "nangate45-fixture"
    cache.mkdir(parents=True)
    root = cache if pdk else None

    ask = runtime_spec.IssuanceRequest(project, None, nangate_pdk_root=root)
    preview = runtime_spec.preview_issuance(ask)
    first = runtime_spec.issue(ask)
    assert preview.digest == first.issuance.spec_sha256
    assert not (project / ".devcontainer").exists()
    stamp = runtime_spec.stamp_path(project)
    record = json.loads(stamp.read_text(encoding="utf-8"))
    assert not {"validator_sha256", "file_sha256"} & record.keys()
    targets = {mount["target"] for mount in record["sandbox_spec"]["bind_mounts"]}
    assert "/work/.devcontainer" not in targets
    old_bytes = stamp.read_bytes()
    runtime_spec.invalidate_project(str(project.resolve()))
    outcome = runtime_spec.issue(ask)

    assert stamp.read_bytes() == old_bytes
    assert outcome.issuance == first.issuance


def test_subscription_sandbox_never_reads_mounts_or_copies_host_login_or_claude_config(
    issued, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.harness.init_agent_support import credential_reads

    project, home = _multi_cli_host(issued, monkeypatch, _CLAUDE_AND_CODEX)
    claude_stored = auth_token.config_dir() / "claude-oauth-token"
    claude_stored.parent.mkdir(parents=True, exist_ok=True)
    claude_stored.write_bytes(b"SYNTHETIC_STORED_CLAUDE\n")
    (home / ".claude.json").write_bytes(json.dumps({"primaryApiKey": "SYNTHETIC"}).encode())

    with (
        credential_reads(home) as opened_home,
        credential_reads(claude_stored.parent) as opened_cfg,
    ):
        spec, _ = issue_project(project, agent_app="claude")

    assert opened_home == [], f"subscription issuance read host home files: {opened_home}"
    assert not any(Path(p) == claude_stored for p in opened_cfg), opened_cfg
    forbidden_targets = {
        "/home/agent/.claude-creds-seed.json",
        "/home/agent/.codex-auth-seed.json",
        "/home/agent/.booley-oauth-token-seed",
        "/home/agent/.claude-config-seed.json",
    }
    assert forbidden_targets.isdisjoint(_targets(spec))
    assert not any(t in _hooks(spec) for t in forbidden_targets)
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in spec.forwarded_env_keys
    policy_bytes = _issued_t3_policy_file(spec).read_bytes()
    policy = json.loads(policy_bytes)
    assert policy["limits"]["providers"] == {
        "allowedDrivers": ["claudeAgent", "codex"],
        "instances": {
            "codex": {
                "locked": True,
                "binaryPath": "/usr/local/libexec/booley/t3code_codex_launcher.py",
            }
        },
    }
    assert [s["id"] for s in policy["settings"]["defaultProjectScripts"]["value"]] == [
        "booley-worktree-prepare",
        "booley-dashboard",
        "booley-signin-claude",
        "booley-signin-codex",
    ]
    assert spec.labels["io.booley.t3-policy-sha256"] == hashlib.sha256(policy_bytes).hexdigest()
    runtime_spec.validate_issued(project)

    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "SYNTHETIC_EXPORT")
    exp_spec, _ = issue_project(project, agent_app="claude")
    assert forbidden_targets.isdisjoint(_targets(exp_spec))
    assert "CLAUDE_CODE_OAUTH_TOKEN" in exp_spec.forwarded_env_keys
    runtime_spec.validate_issued(project)


def test_v6_persistence_reads_exclusively_via_project_store(issued) -> None:
    project, _spec, stamp = issued
    stamp_file = runtime_spec.stamp_path(project)
    raw = json.loads(stamp_file.read_text(encoding="utf-8"))
    assert raw["version"] == 6
    assert "sandbox_spec" in raw
    assert runtime_spec.stamp_store().read(str(project.resolve())) == raw
    if os.name != "nt":
        assert stat.S_IMODE(stamp_file.stat().st_mode) == 0o600

    record = runtime_spec.validate_issued(project)
    assert record.issuance == stamp
    assert record.spec.image == stamp.image_id

    saved = stamp_file.read_bytes()
    rewrite_stamp(project, lambda doc: doc.__setitem__("project_root", str(project.parent / "x")))
    with pytest.raises(runtime_spec.RuntimeSpecError, match="identity mismatch"):
        runtime_spec.validate_issued(project)

    stamp_file.write_bytes(saved)
    if os.name != "nt":
        stamp_file.chmod(0o644)
        with pytest.raises(runtime_spec.RuntimeSpecError, match="mode 600"):
            runtime_spec.validate_issued(project)
        stamp_file.chmod(0o600)

    stamp_file.write_text("{}\n", encoding="utf-8")
    with pytest.raises(runtime_spec.IssuanceUnavailableError, match="corrupt"):
        runtime_spec.validate_issued(project)

    stamp_file.write_bytes(saved)
    rewrite_stamp(project, lambda doc: doc.pop("sandbox_spec", None))
    with pytest.raises(runtime_spec.IssuanceUnavailableError, match="corrupt"):
        runtime_spec.validate_issued(project)

    stamp_file.unlink()
    with pytest.raises(runtime_spec.IssuanceUnavailableError, match="withdrawn") as exc_info:
        runtime_spec.validate_issued(project)
    assert isinstance(exc_info.value.__cause__, FileNotFoundError)


def test_t3_policy_publish_order_retry_withdrawal_and_orphan_pruning(
    issued, docker: FakeDocker, monkeypatch: pytest.MonkeyPatch
) -> None:
    project1, _home = _multi_cli_host(issued, monkeypatch, _CLAUDE_ONLY)
    project2 = project1.parent / "project2"
    (project2 / ".booley").mkdir(parents=True)
    (project2 / ".booley" / "booley.toml").write_bytes(_CLAUDE_ONLY.encode("utf-8"))
    docker.images[project_image_name(project2)] = sandbox_image("sha256:image")

    spec1, _ = issue_project(project1, agent_app="claude")
    policy1 = _issued_t3_policy_file(spec1)
    assert policy1.parent == config_dir() / "t3code-policies"
    ino_before = policy1.stat().st_ino
    issue_project(project1, agent_app="claude")
    assert policy1.stat().st_ino == ino_before
    assert _issued_t3_policy_file(issue_project(project2, agent_app="claude")[0]) == policy1

    orphan = policy1.parent / ("f" * 64 + ".json")
    orphan.write_bytes(b"{}\n")
    _set_toml(project1, _CLAUDE_AND_CODEX)
    policy2 = _issued_t3_policy_file(issue_project(project1, agent_app="claude")[0])
    assert policy2 != policy1 and policy2.is_file() and policy1.is_file() and not orphan.exists()

    runtime_spec.invalidate_project(str(project2.resolve()))
    assert not policy1.exists() and policy2.is_file()
    if os.name != "nt":
        # Unsafe stamp dir refuses commit without rollback writing into the refused dir.
        stamp_dir = runtime_spec.stamp_store().private.root
        stamp_ino = runtime_spec.stamp_path(project1).stat().st_ino
        stamp_dir.chmod(0o755)
        try:
            with pytest.raises(runtime_spec.RuntimeSpecError, match="mode 0755"):
                issue_project(project1, agent_app="claude")
            assert runtime_spec.stamp_path(project1).stat().st_ino == stamp_ino
        finally:
            stamp_dir.chmod(0o700)
        # Unsafe policy dir leaves policies untouched without aborting withdrawal.
        policy1.parent.chmod(0o755)
        try:
            runtime_spec.invalidate_project(str(project1.resolve()))
            assert not runtime_spec.stamp_path(project1).exists() and policy2.is_file()
        finally:
            policy1.parent.chmod(0o700)
    runtime_spec.invalidate_project(str(project1.resolve()))
    assert not policy2.exists()


def test_physical_disjointness_refuses_private_store_and_t3_policy_overlap(
    issued, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    project, _spec, _stamp = issued
    inside_cfg = project / ".host-cfg"
    inside_cfg.mkdir()
    with monkeypatch.context() as ctx:
        ctx.setenv("XDG_CONFIG_HOME", str(inside_cfg))
        ask = runtime_spec.IssuanceRequest(project, None)
        with pytest.raises(runtime_spec.RuntimeSpecError, match="physically disjoint"):
            runtime_spec.preview_issuance(ask)
        with pytest.raises(runtime_spec.RuntimeSpecError, match="physically disjoint"):
            runtime_spec.issue(ask)
        with pytest.raises(runtime_spec.RuntimeSpecError, match="physically disjoint"):
            runtime_spec.validate_auth_reseed_storage(project)

    if os.name != "nt":
        # Isolated T3 Code policy directory symlinked into project refuses admission while
        # PrivateStore remains disjoint.
        policy_dir = config_dir() / "t3code-policies"
        in_work_policies = project / ".in-work-policies"
        in_work_policies.mkdir()
        policy_dir.symlink_to(in_work_policies, target_is_directory=True)
        try:
            with pytest.raises(runtime_spec.RuntimeSpecError, match="T3 Code policy directory"):
                runtime_spec.validate_issued(project)
        finally:
            policy_dir.unlink()

        # Live Booley Directory symlink check is preserved on validate_issued.
        shutil.copytree(project / ".booley", project / "real-booley")
        shutil.rmtree(project / ".booley")
        (project / ".booley").symlink_to(project / "real-booley", target_is_directory=True)
        with pytest.raises(runtime_spec.RuntimeSpecError, match="symlink"):
            runtime_spec.validate_issued(project)
        with pytest.raises(runtime_spec.RuntimeSpecError, match="symlink"):
            runtime_spec.validate_auth_reseed_storage(project)


def test_validate_issued_returns_typed_spec_with_digest_env(
    issued, monkeypatch: pytest.MonkeyPatch
) -> None:
    project, _home = _multi_cli_host(issued, monkeypatch, _CLAUDE_ONLY)
    _spec, stamp = issue_project(project, agent_app="claude")

    record = runtime_spec.validate_issued(project)
    assert isinstance(record, runtime_spec.IssuedSandboxSpec)
    assert record.issuance == stamp
    assert record.spec.env[sandbox_spec.SPEC_DIGEST_ENV] == stamp.spec_sha256
    assert record.spec.labels[sandbox_spec.SPEC_DIGEST_LABEL] == stamp.spec_sha256
    assert sandbox_spec.spec_digest(record.spec) == stamp.spec_sha256
    argv = session_argv.docker_run_argv_from_spec(record.spec, "booley-test-sandbox")
    assert f"{sandbox_spec.SPEC_DIGEST_ENV}={stamp.spec_sha256}" in argv


def test_validate_issued_preserves_cli_order_and_rejects_drift(
    issued, monkeypatch: pytest.MonkeyPatch
) -> None:
    non_alpha = '[agent]\nclis = ["codex", "claude"]\n'
    project, _home = _multi_cli_host(issued, monkeypatch, non_alpha)
    spec, _stamp = issue_project(project, agent_app="codex")
    record = runtime_spec.validate_issued(project)
    assert list(record.spec.cli_policies) == ["codex", "claude"]

    stamp_file = runtime_spec.stamp_path(project)
    saved = stamp_file.read_bytes()
    # Digest mismatch is refused.
    rewrite_stamp(project, lambda d: d["sandbox_spec"].__setitem__("remote_user", "root"))
    with pytest.raises(runtime_spec.RuntimeSpecError, match="digest"):
        runtime_spec.validate_issued(project)

    # Invalid booley.toml [agent] raises ProjectConfigError before reading T3 policy file.
    stamp_file.write_bytes(saved)
    _issued_t3_policy_file(spec).unlink()
    _set_toml(project, '[agent]\nauth = "auto"\n')
    with pytest.raises(runtime_spec.ProjectConfigError, match="booley\\.toml \\[agent\\]"):
        runtime_spec.validate_issued(project)


def test_atomic_t3_policy_publication_0644_readable_by_container_agent(
    issued, monkeypatch: pytest.MonkeyPatch
) -> None:
    project, _home = _multi_cli_host(issued, monkeypatch, _CLAUDE_ONLY)
    previous_umask = os.umask(0o077)
    try:
        spec, _stamp = issue_project(project, agent_app="claude")
    finally:
        os.umask(previous_umask)

    policy_file = _issued_t3_policy_file(spec)
    policy_dir = config_dir() / "t3code-policies"
    assert policy_file.parent == policy_dir
    assert not policy_file.is_symlink()
    if os.name != "nt":
        assert stat.S_IMODE(policy_dir.stat().st_mode) == 0o700
        mode = stat.S_IMODE(policy_file.stat().st_mode)
        assert mode == 0o644
        # Other-read bit allows container user `agent` (UID 1000) to read host-owned file.
        assert mode & stat.S_IROTH
        assert not (mode & (stat.S_IWGRP | stat.S_IWOTH))

        for bad_mode in (0o600, 0o664):
            policy_file.chmod(bad_mode)
            with pytest.raises(runtime_spec.RuntimeSpecError, match="T3 Code policy"):
                runtime_spec.validate_issued(project)
        policy_file.chmod(0o644)
        assert runtime_spec.validate_issued(project).spec.image == spec.image


def test_orphan_t3_policy_pruning_validates_stamp_versions(
    issued, docker: FakeDocker, monkeypatch: pytest.MonkeyPatch
) -> None:
    project1, _home = _multi_cli_host(issued, monkeypatch, _CLAUDE_ONLY)
    project2 = project1.parent / "project2"
    (project2 / ".booley").mkdir(parents=True)
    (project2 / ".booley" / "booley.toml").write_bytes(_CLAUDE_ONLY.encode("utf-8"))
    docker.images[project_image_name(project2)] = sandbox_image("sha256:image")

    spec1, _ = issue_project(project1, agent_app="claude")
    policy1 = _issued_t3_policy_file(spec1)
    issue_project(project2, agent_app="claude")
    stamp2 = runtime_spec.stamp_path(project2)
    saved_stamp2 = stamp2.read_bytes()

    orphan = policy1.parent / ("e" * 64 + ".json")
    orphan.write_bytes(b"{}\n")

    for bad_version in (True, False, "6", 6.0, None, runtime_spec.STAMP_VERSION + 1):
        stamp2.write_bytes(saved_stamp2)
        rewrite_stamp(project2, lambda d, v=bad_version: d.__setitem__("version", v))
        assert runtime_spec.prune_orphan_t3_policies() == ()
        assert orphan.is_file() and policy1.is_file()

    stamp2.write_bytes(saved_stamp2)
    rewrite_stamp(project2, lambda d: d.__setitem__("version", runtime_spec.STAMP_VERSION - 1))
    assert runtime_spec.prune_orphan_t3_policies() == (orphan,)
    assert not orphan.exists() and policy1.is_file()


def _reseal_v6_stamp(project: Path, mutate: Callable[[dict[str, Any]], None]) -> None:
    stamp_file = runtime_spec.stamp_path(project)
    doc = json.loads(stamp_file.read_text(encoding="utf-8"))
    mutate(doc)
    raw_spec = doc["sandbox_spec"]
    new_digest = sandbox_spec.spec_digest(sandbox_spec.SandboxSpec.from_dict(raw_spec))
    doc["spec_sha256"] = new_digest
    raw_spec["env"][sandbox_spec.SPEC_DIGEST_ENV] = new_digest
    raw_spec["labels"][sandbox_spec.SPEC_DIGEST_LABEL] = new_digest
    stamp_file.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")


def test_validate_issued_accepts_memory_gateway_and_vivado_specs(
    licensed_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_docker_host(monkeypatch)
    toml = _VIVADO_TOML + _GATEWAY_TOML + '[sandbox]\nmemory = "4g"\n'
    project, _home = _multi_cli_host((licensed_project,), monkeypatch, toml, env=_GATEWAY_ENV)
    _spec, stamp = issue_project(project, agent_app="claude")

    record = runtime_spec.validate_issued(project)

    assert record.issuance == stamp
    assert record.spec.memory == "4g"
    assert "XILINXD_LICENSE_FILE" in record.spec.env
    assert "BOOLEY_GATEWAY_URL" in record.spec.forwarded_env_keys


def _mutate_mounts_or_labels(doc: dict[str, Any], case: str) -> None:
    raw_spec = doc["sandbox_spec"]
    binds: list[dict[str, Any]] = raw_spec["bind_mounts"]
    if case == "forbidden-char":
        binds.insert(1, {"source": "/tmp/src", "target": "/work,bad", "readonly": True})
    elif case == "relative-target":
        binds.insert(1, {"source": "/tmp/src", "target": "relative/path", "readonly": True})
    elif case == "drifted-workspace":
        binds[0]["source"] = "/other/workspace"
    elif case == "unauthorized-vivado":
        binds.insert(
            1, {"source": "/opt/Xilinx", "target": runtime_spec.CONTAINER_TARGET, "readonly": True}
        )
    elif case == "drifted-labels":
        raw_spec["labels"]["booley.license-profile"] = "other"
    elif case == "missing-derived-label":
        del raw_spec["labels"]["booley.license-profile"]
    elif case == "foreign-project-label":
        raw_spec["labels"][docker_cli.PROJECT_ID_LABEL] = "other"
    elif case == "booley-dir-view-missing":
        binds[:] = [bind for bind in binds if bind["target"] != "/work/.booley"]


@pytest.mark.parametrize(
    ("case", "match"),
    [
        ("forbidden-char", "forbidden characters"),
        ("relative-target", "must be absolute"),
        ("drifted-workspace", "workspace bind has drifted"),
        ("unauthorized-vivado", "Vivado without host authorization"),
        ("drifted-labels", "sealing labels differ"),
        ("missing-derived-label", "sealing labels differ"),
        ("foreign-project-label", "sealing labels differ"),
        ("booley-dir-view-missing", "workspace view must be pinned"),
    ],
)
def test_validate_issued_rejects_drifted_typed_mounts_env_and_labels(
    issued, case: str, match: str
) -> None:
    project, _spec, _stamp = issued
    _reseal_v6_stamp(project, lambda doc: _mutate_mounts_or_labels(doc, case))

    with pytest.raises(runtime_spec.RuntimeSpecError, match=match):
        runtime_spec.validate_issued(project)


def test_validate_issued_rejects_gateway_cli_and_policy_mount_drift(
    issued, monkeypatch: pytest.MonkeyPatch
) -> None:
    project, _home = _multi_cli_host(issued, monkeypatch, _GATEWAY_TOML, env=_GATEWAY_ENV)
    issue_project(project, agent_app="claude")
    stamp_file = runtime_spec.stamp_path(project)
    saved = stamp_file.read_bytes()

    # The Codex token seed belongs to a stored-credential policy, not the gateway.
    token_seed = {"source": "/tmp/src", "target": sandbox_spec.APP_TOKEN_SEED_TARGET["codex"]}
    _reseal_v6_stamp(
        project,
        lambda doc: doc["sandbox_spec"]["bind_mounts"].append({**token_seed, "readonly": True}),
    )
    with pytest.raises(runtime_spec.RuntimeSpecError, match="credential seed violates"):
        runtime_spec.validate_issued(project)

    stamp_file.write_bytes(saved)
    _set_toml(project, _CLAUDE_ONLY)
    with pytest.raises(runtime_spec.RuntimeSpecError, match=r"exceed \[agent\] clis"):
        runtime_spec.validate_issued(project)

    issue_project(project, agent_app=sandbox_spec.APP_NONE)
    _reseal_v6_stamp(
        project,
        lambda doc: doc["sandbox_spec"]["bind_mounts"].insert(
            1,
            {
                "source": str(config_dir() / "t3code-policies" / ("a" * 64 + ".json")),
                "target": runtime_spec.T3_POLICY_TARGET,
                "readonly": True,
            },
        ),
    )
    with pytest.raises(runtime_spec.RuntimeSpecError, match="unexpected T3 Code policy mount"):
        runtime_spec.validate_issued(project)


def _retarget(
    spec: sandbox_spec.SandboxSpec, target: str, source: Path
) -> sandbox_spec.SandboxSpec:
    """*spec* with the bind at *target* reading *source* instead."""
    binds = tuple(
        replace(bind, source=docker_mount_path(source)) if bind.target == target else bind
        for bind in spec.bind_mounts
    )
    return replace(spec, bind_mounts=binds)


def _add_bind(
    spec: sandbox_spec.SandboxSpec, target: str, source: Path, *, readonly: bool = True
) -> sandbox_spec.SandboxSpec:
    bind = sandbox_spec.BindMount(docker_mount_path(source), target, readonly)
    return replace(spec, bind_mounts=(*spec.bind_mounts, bind))


def _mask_bind(spec: sandbox_spec.SandboxSpec) -> sandbox_spec.BindMount:
    return next(bind for bind in spec.bind_mounts if bind.target == "/work/private")


def _no_setup(_project: Path, _tmp: Path, _mp: pytest.MonkeyPatch) -> None:
    """The plain Project needs nothing."""


def _setup_masks(project: Path, _tmp: Path, _mp: pytest.MonkeyPatch) -> None:
    _set_toml(project, '[sandbox]\nmask_paths = ["private"]\n')


def _setup_codex_token(project: Path, tmp: Path, mp: pytest.MonkeyPatch) -> None:
    home = tmp / "home"
    home.mkdir(exist_ok=True)
    for variable in ("HOME", "USERPROFILE"):
        mp.setenv(variable, str(home))
    for key in auth_token.CREDENTIAL_ENV_KEYS:
        mp.delenv(key, raising=False)
    runtime_spec.stamp_store().private.ensure_directory()  # the private config chain comes first
    token = auth_token.token_path("codex")
    token.parent.mkdir(parents=True, exist_ok=True)
    token.write_bytes(b"SYNTHETIC")
    _set_toml(project, '[agent]\nprovider = "codex"\nauth = "api_key"\n')


def _setup_pdk_escape(_project: Path, _tmp: Path, _mp: pytest.MonkeyPatch) -> None:
    runtime_spec.stamp_store().private.ensure_directory()  # the private config chain comes first
    (config_dir() / "pdk").mkdir()
    (config_dir() / "elsewhere").mkdir()


_HARDENING = {
    "cap-drop": {"cap_drop": ()},
    "security-opt": {"security_opt": ()},
    "init": {"init": False},
    "pids-limit": {"pids_limit": sandbox_spec.SESSION_PIDS_LIMIT * 2},
    "remote-user": {"remote_user": "root"},
    "network": {"network": idk.UNPROXIED_NETWORK},
}
_CORE = "core policy or hardening"
_SOURCE = "unauthorized host source"
_SKILL_TARGET = f"{sandbox_spec.HOST_SKILLS_SIDECAR}/example-skill"
_CODEX_SEED = sandbox_spec.APP_TOKEN_SEED_TARGET["codex"]
# id -> (setup, the simulated generator bug, the refusal)
_GENERATOR_BUGS: dict[str, tuple[Any, Callable[..., sandbox_spec.SandboxSpec], str]] = {
    "mask-source": (_setup_masks, lambda s, f: _retarget(s, "/work/private", f), _SOURCE),
    "skill-source": (_skill_mounts_enabled, lambda s, f: _retarget(s, _SKILL_TARGET, f), _SOURCE),
    "nangate-source": (_no_setup, lambda s, f: _add_bind(s, "/opt/pdk", f), _SOURCE),
    "nangate-outside-pdk": (
        _setup_pdk_escape,
        lambda s, f: _add_bind(s, "/opt/pdk", config_dir() / "pdk" / ".." / "elsewhere"),
        _SOURCE,
    ),
    "skill-nested-target": (
        _skill_mounts_enabled,
        lambda s, f: _add_bind(
            s,
            f"{_SKILL_TARGET}/nested",
            f.parent / "home" / ".agents" / "skills" / "example-skill",
        ),
        _SOURCE,
    ),
    "codex-token-source": (
        _setup_codex_token,
        lambda s, f: _retarget(s, _CODEX_SEED, f / "token"),
        _SOURCE,
    ),
    "mask-writable": (
        _setup_masks,
        lambda s, f: replace(
            s,
            bind_mounts=tuple(
                replace(b, readonly=False) if b.target == "/work/private" else b
                for b in s.bind_mounts
            ),
        ),
        "host bind must be read-only",
    ),
    "forbidden-target": (
        _no_setup,
        lambda s, f: _add_bind(s, "/var/run/docker.sock", f),
        "forbidden host authority",
    ),
    "credential-seed": (
        _no_setup,
        lambda s, f: _add_bind(s, "/home/agent/.ssh/id", f),
        "credential seed violates",
    ),
    "overlap": (
        _setup_masks,
        lambda s, f: replace(s, bind_mounts=(*s.bind_mounts, _mask_bind(s))),
        "duplicate mount target",
    ),
    "unnormalized-target": (
        _no_setup,
        lambda s, f: _add_bind(s, CONTAINER_TARGET.replace("/vivado", "/./vivado"), f),
        "Vivado without host authorization",
    ),
    "unclassified-target": (_no_setup, lambda s, f: _add_bind(s, "/opt/extra", f), _SOURCE),
    "nested-overlap": (
        _no_setup,
        lambda s, f: _add_bind(s, f"{CONTAINER_TARGET}/nested", f),
        "overlaps protected target",
    ),
    "foreign-volume": (
        _no_setup,
        lambda s, f: replace(
            s,
            volume_mounts=(
                *s.volume_mounts,
                sandbox_spec.VolumeMount("booley-other-state", "/home/agent/.claude"),
            ),
        ),
        "not scoped to the canonical Project",
    ),
    "host-mcp": (
        _no_setup,
        lambda s, f: replace(s, env={**s.env, "BOOLEY_HOST_MCP_URL": "http://127.0.0.1:9"}),
        "Host MCP environment is forbidden",
    ),
    "forwarded-key": (
        _no_setup,
        lambda s, f: replace(s, forwarded_env_keys=("OPENAI_API_KEY",)),
        "forwards disallowed environment keys",
    ),
    **{
        f"hardening-{name}": (_no_setup, lambda s, f, c=change: replace(s, **c), _CORE)
        for name, change in _HARDENING.items()
    },
}


# Host-skill source authority is checked where a spec is issued or a container starts.
_START_ONLY = frozenset({"skill-source"})


@pytest.mark.parametrize("case", sorted(_GENERATOR_BUGS))
def test_deny_list_refuses_a_generator_bug_the_rebuild_shares(
    issuable_project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """The deny list refuses a spec the current generator would also build."""
    project = issuable_project
    setup, bug, match = _GENERATOR_BUGS[case]
    foreign = tmp_path / "foreign"
    foreign.mkdir()
    (foreign / "token").write_bytes(b"SYNTHETIC")
    setup(project, tmp_path, monkeypatch)
    issue_project(project)
    stamp_file = runtime_spec.stamp_path(project)
    saved = stamp_file.read_bytes()
    real = sandbox_spec.build_sandbox_spec

    def buggy(*args: Any, **kwargs: Any) -> sandbox_spec.SandboxSpec:
        return bug(real(*args, **kwargs), foreign)

    def store_the_bug(doc: dict[str, Any]) -> None:
        stored = sandbox_spec.SandboxSpec.from_dict(doc["sandbox_spec"])
        doc["sandbox_spec"] = bug(stored, foreign).to_dict()

    # The brief asks for a simulated generator bug; no Project input makes the generator emit one.
    monkeypatch.setattr(sandbox_spec, "build_sandbox_spec", buggy)
    with pytest.raises(runtime_spec.RuntimeSpecError, match=match):
        issue_project(project)
    assert stamp_file.read_bytes() == saved

    _reseal_v6_stamp(project, store_the_bug)
    if case not in _START_ONLY:
        with pytest.raises(runtime_spec.RuntimeSpecError, match=match):
            runtime_spec.validate_issued(project)
        return
    # The rebuild shares the bug, so the stored spec is current and only the start check refuses.
    record = runtime_spec.validate_issued(project)
    with pytest.raises(runtime_spec.RuntimeSpecError, match=match):
        runtime_spec.require_current_spec(project, record)


def test_relinked_host_skill_is_drift_at_start_only(
    issuable_project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A re-pointed or removed skill link leaves attach and Doctor alone; a start sees drift."""
    project = issuable_project
    entry = _skill_mounts_enabled(project, tmp_path, monkeypatch)
    first, second = tmp_path / "skill-a", tmp_path / "skill-b"
    for directory in (first, second):
        directory.mkdir()
        (directory / "SKILL.md").write_bytes(b"# Example skill\n")
    shutil.rmtree(entry)
    symlink_or_skip(entry, first, target_is_directory=True)
    issue_project(project)

    entry.unlink()
    symlink_or_skip(entry, second, target_is_directory=True)
    for change in ("relink", "remove"):
        if change == "remove":
            entry.unlink()
        record = runtime_spec.validate_issued(project, read_only=True)
        with pytest.raises(runtime_spec.SpecDriftError, match="out of date") as raised:
            runtime_spec.require_current_spec(project, record)
        assert any("booley-host-skills" in line for line in raised.value.differences), change


def test_deny_list_refuses_a_stored_extra_network(issued) -> None:
    """The private relay network comes from the grant; the seal sets it, so only the store can drift."""
    project, _spec, _stamp = issued
    _reseal_v6_stamp(
        project, lambda doc: doc["sandbox_spec"].__setitem__("extra_networks", ["booley-other"])
    )
    with pytest.raises(runtime_spec.RuntimeSpecError, match=_CORE):
        runtime_spec.validate_issued(project)


def _store_spec_change(case: str) -> Callable[[dict[str, Any]], None]:
    def change(doc: dict[str, Any]) -> None:
        raw = doc["sandbox_spec"]
        if case == "memory-format":
            raw["memory"] = "not-a-limit"
        elif case == "lifecycle":
            raw["post_start_command"] = "echo custom"
        elif case == "role-label":
            raw["labels"][docker_cli.ROLE_LABEL] = "other"
        elif case == "env-value":
            raw["env"]["BOOLEY_DIR"] = "/other"
        elif case == "tz":
            raw["env"]["TZ"] = "Not/A_Real_Zone"
        elif case == "gateway-shape":
            raw["forwarded_env_keys"].remove("BOOLEY_GATEWAY_URL")

    return change


@pytest.mark.parametrize(
    ("case", "field"),
    [
        ("memory-format", "memory"),
        ("lifecycle", "post_start_command"),
        ("role-label", docker_cli.ROLE_LABEL),
        ("env-value", "env.BOOLEY_DIR"),
        pytest.param("tz", "env.TZ"),
        ("gateway-shape", "forwarded_env_keys"),
    ],
)
def test_validate_issued_leaves_spec_shape_to_the_rebuild(
    issued, monkeypatch: pytest.MonkeyPatch, case: str, field: str
) -> None:
    """The validator no longer repeats the generator; the comparison names what differs."""
    project = issued[0]
    if case == "gateway-shape":
        _multi_cli_host(issued, monkeypatch, _GATEWAY_TOML, env=_GATEWAY_ENV)
        issue_project(project, agent_app="claude")
    _reseal_v6_stamp(project, _store_spec_change(case))
    record = runtime_spec.load_issued_record(project)

    with pytest.raises(runtime_spec.SpecDriftError, match="out of date") as raised:
        runtime_spec.require_current_spec(project, record)
    assert any(field in line for line in raised.value.differences)
    assert runtime_spec.validate_issued(project).issuance == record.issuance


def test_a_fresh_issuance_with_a_nangate_cache_is_current(issuable_project: Path) -> None:
    """The rebuild reads the cache from the issued bind, so a Nangate Sandbox shows no drift."""
    runtime_spec.stamp_store().private.ensure_directory()  # the private config chain comes first
    cache = config_dir() / "pdk" / "nangate45-fixture"
    cache.mkdir(parents=True)
    issue_project(issuable_project, nangate_pdk_root=cache)

    record = runtime_spec.validate_issued(issuable_project)

    assert any(bind.target == "/opt/pdk" for bind in record.spec.bind_mounts)
    runtime_spec.require_current_spec(issuable_project, record)


def test_rebuild_failure_is_a_spec_refusal(
    issuable_project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = issuable_project
    skills = _skill_mounts_enabled(project, tmp_path, monkeypatch).parent
    issue_project(project)
    record = runtime_spec.load_issued_record(project)
    listing = Path.iterdir

    def unreadable(path: Path):
        if path == skills:
            raise PermissionError("synthetic unreadable skills")
        return listing(path)

    monkeypatch.setattr(Path, "iterdir", unreadable)

    with pytest.raises(runtime_spec.RuntimeSpecError, match="synthetic unreadable skills"):
        runtime_spec.require_current_spec(project, record)


def test_doctor_issuance_check_leaves_environment_drift_to_the_drift_warning(issued) -> None:
    """A Sandbox issued with only the retired MCP variable is drift, not an invalid issuance."""
    project, _spec, _stamp = issued

    def retire(document: dict) -> None:
        env = document["sandbox_spec"]["env"]
        env.pop("BOOLEY_MCP_DEVELOPER_AGENT", None)
        env["BOOLEY_MCP_MODE"] = "interactive"

    _reseal_v6_stamp(project, retire)
    inspected = inspection.RuntimeInspectionRequest(project, "sha256:" + "a" * 64, None)
    failures = [
        finding
        for finding in inspection.inspect_runtime(inspected).issuance.findings
        if finding.severity is Severity.FAIL
    ]
    assert failures == []


def test_validate_issued_and_reissue_handle_corrupt_records_symlinks_and_alias_loss(
    issued, alias_probe
) -> None:
    project, _spec, _stamp = issued
    stamp_file = runtime_spec.stamp_path(project)

    # Corrupt sandbox_spec payload in stored v6 record raises IssuanceUnavailableError.
    rewrite_stamp(project, lambda doc: doc.__setitem__("sandbox_spec", {"image": 123}))
    with pytest.raises(runtime_spec.IssuanceUnavailableError, match="SandboxSpec is invalid"):
        runtime_spec.validate_issued(project)

    # Corrupt prior stamp JSON is ignored when snapshotting for a fresh reissue.
    stamp_file.write_bytes(b"{not-json")
    alias_probe("canonical-alias")
    reissued_spec, _reissued_stamp = issue_project(project)
    assert runtime_spec.validate_issued(project).spec.image == reissued_spec.image

    # Image losing canonical alias capability refuses validate_issued.
    alias_probe("directory")
    with pytest.raises(runtime_spec.RuntimeSpecError, match="canonical Booley Directory alias"):
        runtime_spec.validate_issued(project)

    alias_probe("canonical-alias")
    issue_project(project)
    hidden = {"source": "/tmp/src", "target": "/booley/hidden", "readonly": True}
    _reseal_v6_stamp(project, lambda doc: doc["sandbox_spec"]["bind_mounts"].append(hidden))
    with pytest.raises(runtime_spec.RuntimeSpecError, match="forbids alias-subtree mounts"):
        runtime_spec.validate_issued(project)


def test_t3_policy_artifact_and_pruning_reject_invalid_inputs(
    issued, monkeypatch: pytest.MonkeyPatch
) -> None:
    project, _home = _multi_cli_host(issued, monkeypatch, _CLAUDE_ONLY)
    with pytest.raises(runtime_spec.RuntimeSpecError, match="64-hex SHA-256"):
        runtime_spec.t3_policy_file("not-a-digest")

    spec, _stamp = issue_project(project, agent_app="claude")
    policy_file = _issued_t3_policy_file(spec)
    policy_bytes = policy_file.read_bytes()

    # Missing policy file and directory-at-policy-path are refused on validate and publish.
    policy_file.unlink()
    with pytest.raises(runtime_spec.RuntimeSpecError, match="cannot read T3 Code policy"):
        runtime_spec.validate_issued(project)

    policy_file.mkdir()
    try:
        with pytest.raises(runtime_spec.RuntimeSpecError, match="regular file"):
            runtime_spec.validate_issued(project)
        with pytest.raises(runtime_spec.RuntimeSpecError, match="regular file"):
            issue_project(project, agent_app="claude")
    finally:
        policy_file.rmdir()

    # Missing policy directory refuses validate_issued.
    policy_file.parent.rmdir()
    with pytest.raises(runtime_spec.RuntimeSpecError, match="directory is missing"):
        runtime_spec.validate_issued(project)

    # Restore policy file and verify orphan pruning aborts safely on malformed stamps.
    policy_file.parent.mkdir(mode=0o700)
    policy_file.write_bytes(policy_bytes)
    if os.name != "nt":
        policy_file.chmod(0o644)
    orphan = policy_file.parent / ("d" * 64 + ".json")
    orphan.write_bytes(b"{}\n")
    stamp_file = runtime_spec.stamp_path(project)
    saved = stamp_file.read_bytes()

    for bad_mounts in (["not-a-dict"], [{"target": runtime_spec.T3_POLICY_TARGET, "source": 123}]):
        stamp_file.write_bytes(saved)
        rewrite_stamp(
            project, lambda doc, m=bad_mounts: doc["sandbox_spec"].__setitem__("bind_mounts", m)
        )
        assert runtime_spec.prune_orphan_t3_policies() == ()
        assert orphan.is_file()

    stamp_file.write_bytes(b"{corrupt-json")
    assert runtime_spec.prune_orphan_t3_policies() == ()
    assert orphan.is_file()
    stamp_file.write_bytes(saved)
