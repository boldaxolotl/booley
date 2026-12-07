"""Universal host-issued Sandbox specification tests."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import shutil
import stat
import sys
import sysconfig
import threading
import zoneinfo
from collections import Counter
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import asdict, dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest
from tests import eda_grant_support
from tests.conftest import symlink_or_skip
from tests.devcontainer_spec_support import build_spec
from tests.docker_host_support import fake_docker_host
from tests.fake_docker_executable import FakeDocker, install_fake_docker
from tests.session_issuance_support import (
    PREVIOUS_EDITOR_KEYS,
    RELEASE_051_EDITOR_KEYS,
    SANDBOX_IMAGE_ID,
    install_trusted_validator,
    issue_project,
    reseal,
    rewrite_stamp,
    sandbox_image,
)
from tests.sharing_error_support import hold_opens, hold_os_opens, hold_replaces, hold_unlinks
from tests.subprocess_budget import run_bounded_child
from tests.time_budget import hang_guard_s

from booley.audit.diagnostic_results import Severity
from booley.config.host_config import host_config_path
from booley.config.sandbox import project_image_name
from booley.core.booley_dir import reset_cache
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
from booley.runtime.session import devcontainer as dc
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
    images = {dc.SANDBOX_IMAGE: image, project_image_name(tmp_path / "project"): image}
    return install_fake_docker(tmp_path / "docker-bin", monkeypatch, {}, images=images)


@pytest.fixture
def trusted_validator(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, docker: FakeDocker) -> Path:
    executable = install_trusted_validator(tmp_path, monkeypatch)
    path = os.pathsep.join((str(executable.parent), str(docker.path.parent)))
    monkeypatch.setenv("PATH", path)
    return executable


def _new_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    project = tmp_path / "project"
    (project / ".booley").mkdir(parents=True)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    return project


@pytest.fixture
def issuable_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, trusted_validator: Path
) -> Path:
    """A Project whose plain spec issues against the Docker fake and an empty host config."""
    del trusted_validator
    return _new_project(tmp_path, monkeypatch)


_RELAY_ID = "sha256:" + "d" * 64


def _enable_vivado(project: Path, provisioning: str) -> None:
    """Give *project* an active Vivado Flow with the given provisioning."""
    (project / ".booley" / "booley.toml").write_bytes(
        f'[flows.fpga]\nenabled = true\n[eda.vivado]\nprovisioning = "{provisioning}"\n'.encode()
    )
    reset_cache()


@pytest.fixture
def licensed_project(
    issuable_project: Path, docker: FakeDocker, request: pytest.FixtureRequest
) -> Path:
    """An issuable Project granted License Profile ``site``, with the relay image present."""
    request.addfinalizer(reset_cache)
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
    spec = {"image": "booley-sandbox"}

    assert runtime_spec.pin_image(spec, expected_image_id=image_id) == image_id
    assert spec["image"] == image_id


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
        runtime_spec.pin_image({"image": image}, expected_image_id=expected_id)


def test_licensed_preview_carries_the_licence_and_writes_nothing(licensed_project: Path) -> None:
    project = licensed_project
    lock = authority.state_dir() / "authority.lock"
    lock.unlink(missing_ok=True)
    before = authority.state_path().read_bytes()

    preview = runtime_spec.preview_issuance(
        runtime_spec.IssuanceRequest(project, None, agent_app=dc.APP_NONE)
    )

    assert preview.spec["image"] == "sha256:image"
    assert preview.spec["containerEnv"]["XILINXD_LICENSE_FILE"] == "27000@booley-license-xilinx"
    assert preview.prospective_issuance.license_profile == "site"
    assert preview.issued is None
    assert "missing" in preview.mismatch
    assert not dc.devcontainer_path(project).exists()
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
    ask = runtime_spec.IssuanceRequest(project, None, agent_app=dc.APP_NONE)
    before = runtime_spec.preview_issuance(ask)
    eda_grant_support.revoke_grant(project, "vivado")
    other = eda_grant_support.register_license("other")
    eda_grant_support.add_grant(project, "vivado", license_profile=other.name)
    docker.forget_calls()

    with pytest.raises(runtime_spec.RuntimeSpecError, match="inputs changed after"):
        runtime_spec.issue(ask, expected=before)

    assert not any(flexnet_docker.RELAY_IMAGE in call for call in docker.calls)
    assert not dc.devcontainer_path(project).exists()
    assert runtime_spec.stamp_is_absent(project)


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
    "failure",
    [
        "first-issue",
        pytest.param("spec-sync", marks=_POSIX_SYNC),
        pytest.param("stamp-sync", marks=_POSIX_SYNC),
    ],
)
def test_failed_issuance_restores_the_prior_issuance(
    issuable_project: Path, docker: FakeDocker, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    project = issuable_project
    path = dc.devcontainer_path(project)
    stamp = runtime_spec.stamp_path(project)
    reissue = failure != "first-issue"
    if reissue:
        _, _, _previous = issue_project(project)
        before = path.read_bytes(), stamp.read_bytes()
        docker.images[project_image_name(project)] = sandbox_image("sha256:new")
    if reissue:
        # Fails after the new file replaced the old one: either the spec or the stamp.
        _fail_directory_sync(monkeypatch, (path if failure == "spec-sync" else stamp).parent)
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
    # The rollback's own file calls meet one Windows sharing error and retry.
    held = {"first-issue": (hold_unlinks, path), "spec-sync": (hold_replaces, stamp)}
    if failure in held:
        hold, target = held[failure]
        attempts = hold(monkeypatch, {target: 1})
    docker.forget_calls()

    with pytest.raises((OSError, runtime_spec.RuntimeSpecError), match="disk full"):
        issue_project(project)

    if failure in held:
        assert attempts[target] == 2
    if reissue:
        assert (path.read_bytes(), stamp.read_bytes()) == before
    else:
        assert not path.exists()
        assert runtime_spec.stamp_is_absent(project)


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
            ask = runtime_spec.IssuanceRequest(project, None, agent_app=dc.APP_NONE)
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
    reset_cache()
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
        pytest.param("preview", "agent-config", "not in the Project.s Agent CLIs", id="seal-time"),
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
            reset_cache()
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


def test_issuance_refuses_a_symlinked_devcontainer_spec(issued, tmp_path: Path) -> None:
    project, _spec, path, _stamp = issued
    destination = tmp_path / "outside-devcontainer.json"
    destination.write_bytes(b"{}\n")
    path.unlink()
    symlink_or_skip(path, destination)
    planted_target = path.readlink()

    with pytest.raises(runtime_spec.RuntimeSpecError, match="symlinked"):
        issue_project(project)

    assert destination.read_bytes() == b"{}\n"
    assert path.readlink() == planted_target


def test_issued_spec_seals_pinned_image_identity(issued) -> None:
    project, spec, path, stamp = issued
    assert spec["containerEnv"].get("BOOLEY_SANDBOX_IMAGE_ID") == stamp.image_id
    spec["containerEnv"]["BOOLEY_SANDBOX_IMAGE_ID"] = "sha256:" + "f" * 64
    with pytest.raises(runtime_spec.RuntimeSpecError, match="differs from its host-issued"):
        runtime_spec.validate(project, spec, path)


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
    spec, path, _stamp = issue_project(project)
    _set_host_egress(host_mode)
    with pytest.raises(runtime_spec.EgressDriftError, match=f"egress = '{host_mode}'"):
        runtime_spec.validate(project, spec, path)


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
    spec, path, stamp = issue_project(project)

    if "local_timezone" in options:
        assert spec["containerEnv"]["TZ"] == options["local_timezone"]
    assert runtime_spec.validate(project, spec, path) == stamp
    assert spec["image"] == stamp.image == stamp.image_id == "sha256:image"
    assert [call for call in docker.calls if call[:2] == ["image", "tag"]] == []
    stamp_doc = json.loads(runtime_spec.stamp_path(project).read_text(encoding="utf-8"))
    assert "keeper_image" not in stamp_doc
    for removed in (
        "keeper_image",
        "keeper_image_for_identity",
        "_require_project_keeper",
        "_require_retained_keeper",
    ):
        assert not hasattr(runtime_spec, removed)


def test_policy_switch_is_cured_by_reissuing_in_host_mode(issued) -> None:
    project, spec, path, _stamp = issued
    _set_host_egress("unproxied")
    with pytest.raises(runtime_spec.EgressDriftError):
        runtime_spec.validate(project, spec, path)

    ask = runtime_spec.IssuanceRequest(project, None)
    preview = runtime_spec.preview_issuance(ask)
    assert preview.issued is None
    assert "differs from the prepared" in preview.mismatch
    runtime_spec.issue(ask)
    assert runtime_spec.validate(project, json.loads(path.read_text(encoding="utf-8")), path)


_WITHDRAWN_ISSUANCE = (
    "Sandbox issuance was withdrawn (EDA grant change, invalidation or Project forget)"
)


@pytest.mark.parametrize("reader", ["validate", "authenticate", "issued"])
@pytest.mark.parametrize("remove_parent", [False, True])
def test_missing_issuance_is_withdrawn(issued, reader, remove_parent) -> None:
    project, spec, path, _stamp = issued
    current = runtime_spec.stamp_path(project)
    current.unlink()
    if remove_parent:
        current.parent.rmdir()
    readers = {
        "validate": lambda: runtime_spec.validate(project, spec, path),
        "authenticate": lambda: runtime_spec.authenticate(project, spec, path),
        "issued": lambda: runtime_spec.load_issued_snapshot(project),
    }
    with pytest.raises(runtime_spec.RuntimeSpecError) as raised:
        readers[reader]()
    assert str(raised.value) == _WITHDRAWN_ISSUANCE
    assert isinstance(raised.value.__cause__, FileNotFoundError)


@pytest.mark.parametrize("damage", ["json", "utf8", "schema", "version", "type", "permission"])
def test_corrupt_issuance_is_not_withdrawn(issued, monkeypatch, damage) -> None:
    project, spec, path, _stamp = issued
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
        runtime_spec.validate(project, spec, path)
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


def _issue_with_retired_mcp_variable(project: Path) -> None:
    """Re-issue the Sandbox as a Booley that set only the retired MCP variable (issue 4547)."""

    def retire(spec: dict) -> None:
        spec["remoteEnv"].pop("BOOLEY_MCP_DEVELOPER_AGENT", None)
        spec["remoteEnv"]["BOOLEY_MCP_MODE"] = "interactive"

    reseal(project, retire)


def _issue_with_editor_keys(editor_keys: dict):
    """Re-issue the Sandbox as a release that still wrote *editor_keys* (issue 6097)."""

    def damage(project: Path) -> None:
        reseal(project, lambda spec: spec.update(copy.deepcopy(editor_keys)))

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
            lambda project: _write_project_toml("[flows.lint]\na = true\n[flows.lint]\n")(
                project, project
            ),
            "booley.toml (line 3), then rerun `booley doctor`",
            None,
            id="project-config",
        ),
        pytest.param(
            lambda project: rewrite_stamp(project, lambda doc: doc.pop("project_data_layout")),
            "booley init --seed",
            None,
            id="missing-layout",
        ),
        # A Sandbox issued with only the retired variable is stale: refresh reissues it.
        pytest.param(
            _issue_with_retired_mcp_variable,
            "booley session refresh",
            "BOOLEY_MCP_DEVELOPER_AGENT",
            id="retired-mcp-variable",
        ),
        pytest.param(
            _issue_with_editor_keys(PREVIOUS_EDITOR_KEYS),
            "booley session refresh",
            "postAttachCommand",
            id="pre-change-spec",
        ),
        pytest.param(
            _issue_with_editor_keys(RELEASE_051_EDITOR_KEYS),
            "booley session refresh",
            "postAttachCommand",
            id="release-0.5.1-spec",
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
    issued, docker: FakeDocker, request, damage, fix, detail
) -> None:
    """Doctor FAILs a rejected issuance and names the repair that applies."""
    project, _spec, _path, stamp = issued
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
    reset_cache()
    request.addfinalizer(reset_cache)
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
    spec, path, stamp = issue_project(project)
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
        runtime_spec.validate(project, spec, path)

    for entry in (session_runtime.up, session_runtime.validate):
        with pytest.raises(session_runtime.SessionError) as raised:
            entry(project)
        message = str(raised.value)
        assert expected_detail in message
        assert expected_remedy in message
        assert forbidden_remedy not in message
        if failure == "pruned":
            assert stamp.image_id in message


def _write_project_toml(text: str):
    def damage(project: Path, _devcontainer: Path) -> None:
        (project / ".booley" / "booley.toml").write_bytes(text.encode("utf-8"))

    return damage


def _edit_remote_user(_project: Path, devcontainer: Path) -> None:
    spec = json.loads(devcontainer.read_text(encoding="utf-8"))
    spec["remoteUser"] = "someone-else"
    devcontainer.write_text(json.dumps(spec), encoding="utf-8")


def _write_host_egress(_project: Path, _devcontainer: Path) -> None:
    config = host_config_path()
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_bytes(b'[sandbox]\negress = "proxied"\n')


def _issue_previous_release_spec(project: Path, _devcontainer: Path) -> None:
    _issue_with_editor_keys(PREVIOUS_EDITOR_KEYS)(project)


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
        pytest.param(_edit_remote_user, None, id="devcontainer-drift"),
        pytest.param(_issue_previous_release_spec, None, id="pre-change-spec"),
        pytest.param(
            _write_host_egress,
            "fix {config} on the host, then start the Sandbox again",
            id="invalid-host-config",
        ),
    ],
)
def test_spec_refusal_names_the_repair_for_its_cause(
    issued, monkeypatch, request, damage, tail
) -> None:
    """A Project config error says to fix the file; drift keeps its refresh remedy."""
    project, _spec, path, _stamp = issued
    damage(project, path)
    reset_cache()
    request.addfinalizer(reset_cache)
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
        assert message.endswith("; run `booley session refresh` on the host")
        assert "VS Code" not in message
        assert "headless," not in message


def test_credential_policy_refusal_keeps_the_parser_line_of_the_stamped_directory(tmp_path):
    """The credential reader may read another Booley Directory than EDA; its line survives."""
    stamped = tmp_path / "stamped"
    stamped.mkdir()
    (stamped / "booley.toml").write_bytes(b"[agent]\n[agent]\n")
    with pytest.raises(runtime_spec.ProjectConfigError) as raised:
        # private: through `validate`, the EDA and Flow readers parse the same booley.toml
        # first and raise, so only a direct call reaches the credential reader's refusal.
        runtime_spec._validate_credential_policy({}, tmp_path, stamped, "claude", {})
    assert raised.value.path == stamped / "booley.toml"
    assert raised.value.line == 2


def test_real_grant_add_writes_no_journal_and_removes_stamp(issued, monkeypatch) -> None:
    project, _spec, _path, _stamp = issued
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
    project, _spec, _path, _stamp = issued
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


@pytest.mark.parametrize("case", ["accept", "other-spec", "missing"])
def test_preview_judges_the_issued_spec(issued, request: pytest.FixtureRequest, case: str) -> None:
    project, _spec, path, stamp = issued
    if case == "other-spec":
        _set_toml(project, request, '[sandbox]\nmask_paths = ["x"]\n')
    elif case == "missing":
        path.unlink()

    preview = runtime_spec.preview_issuance(runtime_spec.IssuanceRequest(project, None))

    if case == "accept":
        assert preview.issued == stamp
    else:
        assert preview.issued is None
        assert (
            "missing" if case == "missing" else "differs from the prepared"
        ) in preview.mismatch
    assert path.exists() is (case != "missing")


def test_recovery_snapshot_uses_sealed_issuance_without_current_authority(
    issued, monkeypatch: pytest.MonkeyPatch
) -> None:
    project, _spec, _path, stamp = issued
    monkeypatch.setattr(
        authority,
        "resolve_for_issuance",
        lambda *_args, **_kwargs: pytest.fail("recovery consulted current authority"),
    )

    assert runtime_spec.load_issued_snapshot(project) == stamp


def test_recovery_snapshot_rejects_a_foreign_stamp(issued) -> None:
    project, _spec, _path, _stamp = issued
    # Absolute on every host: a stamp with a relative root is rejected as corrupt.
    foreign = str(project.parent / "other")
    rewrite_stamp(project, lambda document: document.__setitem__("project_root", foreign))

    with pytest.raises(runtime_spec.RuntimeSpecError, match="identity mismatch"):
        runtime_spec.load_issued_snapshot(project)


def test_no_eda_issuance_and_validation_never_open_authority_store(
    issuable_project: Path, docker: FakeDocker, request: pytest.FixtureRequest
) -> None:
    reset_cache()
    request.addfinalizer(reset_cache)
    project = issuable_project
    registry = _corrupt_authority_store()  # opening the store raises
    registry.chmod(0o400)

    spec, path, stamp = issue_project(project)

    assert PREVIOUS_EDITOR_KEYS.keys().isdisjoint(spec)

    assert runtime_spec.validate(project, spec, path) == stamp
    docker.networks[dc.EGRESS_NETWORK] = {}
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
def test_active_vivado_flow_consults_authority(
    issuable_project: Path, request: pytest.FixtureRequest, provisioning: str
) -> None:
    """A spec without the licence marker cannot skip the authority an active Flow needs."""
    request.addfinalizer(reset_cache)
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
    assert not dc.devcontainer_path(project).exists()


def test_requested_license_requires_issued_profile_identity(issuable_project: Path) -> None:
    project = issuable_project
    profile = eda_grant_support.register_license("site")
    eda_grant_support.add_grant(project, "vivado", license_profile=profile.name)

    assert runtime_spec.requested_license(project, expected_name="site") == profile
    with pytest.raises(runtime_spec.RuntimeSpecError, match="differs from the issued Sandbox"):
        runtime_spec.requested_license(project, expected_name="other")


def _run_operation(operation: str, project: Path, spec: dict, path: Path) -> runtime_spec.Issuance:
    """Run the issue-time or validate-time path over one issued spec."""
    if operation == "issue":
        return issue_project(project)[2]
    return runtime_spec.validate(project, spec, path)


def test_issuance_paths_reject_any_missing_generated_bind_source(
    issuable_project: Path,
    tmp_path: Path,
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project = issuable_project
    _set_toml(project, request, "[sandbox]\nmount_host_skills = true\n")
    home = tmp_path / "home"
    host_skill = home / ".agents" / "skills" / "example-skill"
    host_skill.mkdir(parents=True)
    (host_skill / "SKILL.md").write_text("# Example skill\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    spec, path, _stamp = issue_project(project)
    (host_skill / "SKILL.md").unlink()
    host_skill.rmdir()

    with pytest.raises(runtime_spec.RuntimeSpecError) as caught:
        runtime_spec.validate(project, spec, path)

    message = str(caught.value)
    assert "generated bind source" in message
    assert docker_mount_path(host_skill) in message
    assert f"{dc.HOST_SKILLS_SIDECAR}/example-skill" in message
    assert "missing" in message


@pytest.mark.parametrize("case", ["creatable", "uncreatable"])
def test_issue_handles_the_empty_mask_source_its_spec_binds(
    issuable_project: Path, request: pytest.FixtureRequest, case: str
) -> None:
    # Callers no longer create it; docker --mount refuses a missing bind source.
    _set_toml(issuable_project, request, '[sandbox]\nmask_paths = ["private"]\n')
    empty = config_dir() / "empty-mask"
    if case == "creatable":
        issue_project(issuable_project)
        assert empty.is_dir() and not any(empty.iterdir())
        return
    runtime_spec.stamp_store().private.ensure_directory()
    empty.write_bytes(b"")
    with pytest.raises(runtime_spec.RuntimeSpecError, match="cannot create the empty mask"):
        issue_project(issuable_project)


@pytest.mark.parametrize("missing", ["source", "target"])
def test_validate_rejects_a_bind_without_source_or_target(
    issued, tmp_path: Path, missing: str
) -> None:
    project, _spec, _path, _stamp = issued
    mount, refusal = {
        "source": (
            "target=/missing-source,type=bind,readonly",
            "generated bind source for /missing-source is missing",
        ),
        "target": (
            f"source={tmp_path},type=bind,readonly",
            f"generated bind target for {tmp_path} is missing",
        ),
    }[missing]
    spec, path = reseal(project, lambda spec: spec["mounts"].insert(0, mount))

    with pytest.raises(runtime_spec.RuntimeSpecError, match=re.escape(refusal)):
        runtime_spec.validate(project, spec, path)


@pytest.mark.parametrize("operation", ["issue", "validate"])
def test_missing_project_data_bind_names_source_and_target(issued, operation: str) -> None:
    project, spec, path, _stamp = issued
    source = project / ".booley"
    source.rmdir()

    with pytest.raises(runtime_spec.RuntimeSpecError) as caught:
        _run_operation(operation, project, spec, path)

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
    spec, path, _stamp = issue_project(project, agent_app=dc.APP_NONE)
    vivado_root.rmdir()

    @contextmanager
    def unavailable(*_args):
        raise authority.InstallationValidationError(
            f"registered Vivado installation failed revalidation: "
            f"Vivado source is unavailable: {vivado_root}"
        )
        yield  # pragma: no cover - makes this an intentionally failing context manager

    monkeypatch.setattr(authority, "resolve_for_issuance", unavailable)
    issued_bytes = path.read_bytes()

    with pytest.raises(runtime_spec.RuntimeSpecError) as caught:
        _run_operation(operation, project, spec, path)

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
        assert path.read_bytes() == issued_bytes


def _drift_image_digest(_project: Path, _stamp: runtime_spec.Issuance, docker: FakeDocker) -> None:
    docker.images["sha256:image"] = "sha256:other"


def _rewrite_validator(project: Path, _stamp: runtime_spec.Issuance, _docker: FakeDocker) -> None:
    spec = json.loads(dc.devcontainer_path(project).read_text(encoding="utf-8"))
    Path(spec["initializeCommand"][0]).write_bytes(b"#!/bin/sh\nexit 1\n")


def _remove_validator(project: Path, _stamp: runtime_spec.Issuance, _docker: FakeDocker) -> None:
    spec = json.loads(dc.devcontainer_path(project).read_text(encoding="utf-8"))
    Path(spec["initializeCommand"][0]).unlink()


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
        pytest.param(_rewrite_validator, "validator has changed", id="validator-bytes"),
        pytest.param(_remove_validator, "not a trusted absolute path", id="validator-removed"),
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
    project, spec, path, stamp = issued
    drift(project, stamp, docker)

    with pytest.raises(runtime_spec.RuntimeSpecError, match=match):
        runtime_spec.validate(project, spec, path)


def _set(section: str, key: str, value: object):
    return lambda spec: spec[section].__setitem__(key, value)


def _pop(section: str, key: str):
    return lambda spec: spec[section].pop(key)


def _add_mount(mount: str, *, last: bool = False):
    return lambda spec: spec["mounts"].insert(len(spec["mounts"]) if last else 0, mount)


def _add_run_args(*args: str):
    return lambda spec: spec["runArgs"].extend(args)


def _initialize_word(index: int, word: str):
    return lambda spec: spec["initializeCommand"].__setitem__(index, word)


def _definition_writable_false(spec: dict) -> None:
    spec["mounts"][-1] = spec["mounts"][-1].replace("readonly", "readonly=false")


def _drop_workspace_view(spec: dict) -> None:
    spec["mounts"] = [m for m in spec["mounts"] if "target=/work/.booley," not in m]


def _edit_mount(target: str, edit):
    """Replace the mounts of *target* with *edit* of each one."""

    def mutate(spec: dict) -> None:
        spec["mounts"] = [
            new
            for mount in spec["mounts"]
            for new in (edit(mount) if f"target={target}," in mount else [mount])
        ]

    return mutate


def _codex_app_under_another_name(spec: dict) -> None:
    spec["remoteEnv"]["BOOLEY_AGENT_APP"] = "codex"
    spec["name"] = "wrong"


def _link_beside_launcher(spec: dict) -> None:
    executable = Path(spec["initializeCommand"][0])
    link = executable.with_name("booley-link")
    symlink_or_skip(link, executable)
    spec["initializeCommand"][0] = str(link)


_NO_FIXED_COMMAND = "no fixed host validation command"
_IDENTITY = r"^devcontainer\.json Sandbox identity has drifted: "
_GIT_DRIFT = r"\[agent.git\].*drifted"
_MOUNT_GRAMMAR = "canonical lowercase unquoted grammar"
_CONFLICT = "conflicting or repeated fields"
_FORBIDDEN = "forbidden host authority"
_CREDENTIALS = "credential environment has drifted"


@pytest.mark.parametrize(
    "mutate,match",
    [
        (lambda spec: spec["runArgs"].append("--privileged"), "forbidden host authority"),
        (
            lambda spec: spec["mounts"].insert(
                -1, "source=/var/run/docker.sock,target=/var/run/docker.sock,type=bind"
            ),
            "forbidden host authority",
        ),
        (
            lambda spec: spec["mounts"].insert(-1, "source=/,target=/host,type=bind"),
            "host bind must be read-only",
        ),
        (lambda spec: spec.__setitem__("dockerComposeFile", "compose.yml"), "escape surface"),
        (lambda spec: spec.__setitem__("remoteUser", "root"), "workspace/user"),
        (lambda spec: spec.__setitem__("updateRemoteUserUID", True), "immutable user policy"),
        (
            lambda spec: spec.__setitem__("initializeCommand", "sh project-script"),
            "validation command",
        ),
        (_set("remoteEnv", "BOOLEY_HOST_MCP_URL", "http://host:19750"), "Host MCP environment"),
        (_set("containerEnv", "LD_PRELOAD", "/evil"), "unsupported container environment"),
        (_pop("containerEnv", "BOOLEY_SANDBOX_IMAGE_ID"), "Sandbox Image identity"),
        (
            lambda spec: spec.__setitem__("postStartCommand", "sh /work/owned.sh"),
            "postStartCommand",
        ),
        (
            lambda spec: spec.__setitem__("postStartCommand", dc.mcp_post_start_command()),
            "postStartCommand",
        ),
        (
            lambda spec: spec.__setitem__(
                "postStartCommand", f"{dc.git_identity_command()}; {dc.mcp_post_start_command()}"
            ),
            "postStartCommand",
        ),
        (
            lambda spec: spec.__setitem__(
                "postStartCommand", f"{dc.mcp_post_start_command()} && {dc.git_identity_command()}"
            ),
            "postStartCommand",
        ),
        (
            lambda spec: spec.__setitem__(
                "postStartCommand",
                f"{dc.git_identity_command()} && sh /work/owned.sh "
                f"&& {dc.mcp_post_start_command()}",
            ),
            "postStartCommand",
        ),
        (  # a stale spec that still registers through the retired Runtime module
            lambda spec: spec.__setitem__(
                "postStartCommand",
                f"{dc.git_identity_command()} && python -m booley.runtime.incontainer_register",
            ),
            "postStartCommand",
        ),
        (
            lambda spec: spec.__setitem__("workspaceMount", "source=/,target=/work,type=bind"),
            "workspace mount",
        ),
        # Allowed only with T3 Code's state volume, which this app-less spec lacks.
        (_set("containerEnv", "BOOLEY_T3_BASE_DIR", "/work/t3"), "unsupported container"),
        (_set("containerEnv", "TZ", "+04:00"), "IANA zone name"),
        pytest.param(_set("containerEnv", "TZ", ["UTC"]), "IANA zone name", id="tz-not-a-string"),
        pytest.param(_definition_writable_false, "exact read-only", id="readonly-false"),
        pytest.param(_drop_workspace_view, "workspace view must be pinned", id="view-missing"),
        pytest.param(
            _edit_mount("/work/.booley", lambda m: [m + ",readonly"]),
            "exact host-authorized bind",
            id="view-readonly",
        ),
        pytest.param(
            _codex_app_under_another_name,
            _IDENTITY + r"name Booley Interactive \(codex\) -> wrong$",
            id="name-drift",
        ),
        pytest.param(
            _set("remoteEnv", "BOOLEY_AGENT_APP", "other"),
            _IDENTITY + r"app \[claude, codex, none\] -> other$",
            id="unknown-app",
        ),
        pytest.param(
            _pop("remoteEnv", "HTTP_PROXY"),
            r"HTTP_PROXY present -> <missing>$",
            id="fixed-env-missing",
        ),
        pytest.param(
            _set("remoteEnv", "NO_PROXY", "example.test"),
            r"NO_PROXY localhost,127\.0\.0\.1 -> example\.test$",
            id="fixed-env-drift",
        ),
        pytest.param(
            _pop("remoteEnv", "BOOLEY_COMPILER_CACHE_ROOT"),
            "Compiler-cache root differs",
            id="cache-root-remote",
        ),
        pytest.param(
            _pop("containerEnv", "BOOLEY_COMPILER_CACHE_ROOT"),
            "Compiler-cache root differs",
            id="cache-root-container",
        ),
        pytest.param(
            lambda spec: spec.__setitem__(
                "postStartCommand", "python -m booley.runtime.incontainer_git_identity"
            ),
            "postStartCommand",
            id="old-identity-lifecycle",
        ),
        pytest.param(
            _add_mount("type=tmpfs,Target=/booley/hidden", last=True),
            _MOUNT_GRAMMAR,
            id="mount-key-case",
        ),
        pytest.param(
            _add_mount('type=tmpfs,"dst=/booley/hidden"', last=True),
            _MOUNT_GRAMMAR,
            id="mount-key-quoted",
        ),
        pytest.param(
            _add_mount("type=tmpfs,target=/safe,dst=/booley/hidden", last=True),
            _CONFLICT,
            id="two-targets",
        ),
        pytest.param(
            _add_mount("source=/owned,src=/other,target=/safe,type=bind,readonly"),
            _CONFLICT,
            id="two-sources",
        ),
        pytest.param(
            _add_mount("source=/owned,target=/var/run//docker.sock,type=bind,readonly"),
            _FORBIDDEN,
            id="unnormalized-socket-target",
        ),
        pytest.param(
            _pop("containerEnv", "GIT_CONFIG_VALUE_1"), _GIT_DRIFT, id="git-value-missing"
        ),
        pytest.param(
            _set("remoteEnv", "GIT_CONFIG_KEY_0", "different"), _GIT_DRIFT, id="git-key-drift"
        ),
        pytest.param(
            _set("remoteEnv", "GIT_CONFIG_COUNT", "${localEnv:GITHUB_TOKEN}"),
            _GIT_DRIFT,
            id="git-count-placeholder",
        ),
        pytest.param(
            _set("containerEnv", "GIT_CONFIG_VALUE_0", "different"),
            _GIT_DRIFT,
            id="git-value-drift",
        ),
        pytest.param(
            _initialize_word(3, "--project-root"), _NO_FIXED_COMMAND, id="validator-legacy-form"
        ),
        pytest.param(
            lambda spec: spec["initializeCommand"].append("extra"),
            _NO_FIXED_COMMAND,
            id="validator-extra-word",
        ),
        pytest.param(
            _initialize_word(4, "/untrusted/workspace"),
            _NO_FIXED_COMMAND,
            id="validator-other-workspace",
        ),
        pytest.param(_initialize_word(2, "up"), _NO_FIXED_COMMAND, id="validator-other-command"),
        pytest.param(_link_beside_launcher, "not a trusted absolute path", id="validator-symlink"),
        *(
            pytest.param(
                _set("remoteEnv", key, f"${{localEnv:{key}}}"),
                _CREDENTIALS,
                id=f"credential-{key}",
            )
            for key in (
                "ANTHROPIC_API_KEY",
                "ANTHROPIC_WORKSPACE_ID",
                "CLAUDE_CODE_OAUTH_TOKEN",
                "OPENAI_API_KEY",
            )
        ),
        pytest.param(
            _pop("remoteEnv", "BOOLEY_CREDENTIAL_SCHEMA"),
            "credential policy/schema has drifted",
            id="credential-schema-missing",
        ),
        pytest.param(
            _add_run_args("--memory", "8g", "--memory-swap", "4g"),
            "swap limit is invalid",
            id="swap-below-memory",
        ),
        pytest.param(
            _add_run_args("--memory", "8g", "--memory-swap", "lots"),
            "swap limit is invalid",
            id="swap-not-a-size",
        ),
        pytest.param(
            _add_run_args("--memory", "8g", "--memory-swap"),
            "swap limit is invalid",
            id="swap-without-value",
        ),
        pytest.param(
            _add_run_args("--memory-swap", "10g"), "issuance labels", id="swap-without-memory"
        ),
        pytest.param(
            _edit_mount("/booley", lambda m: [m, m]),
            "one exact host-authorized bind",
            id="directory-duplicate",
        ),
        pytest.param(
            _edit_mount("/booley", lambda m: [m + ",readonly"]),
            "one exact host-authorized bind",
            id="directory-readonly",
        ),
        pytest.param(
            lambda spec: spec.__setitem__(
                "postAttachCommand", copy.deepcopy(PREVIOUS_EDITOR_KEYS["postAttachCommand"])
            ),
            "unsupported escape surface: postAttachCommand",
            id="previous-release-attach-hook",
        ),
        pytest.param(
            lambda spec: spec.__setitem__(
                "customizations", copy.deepcopy(PREVIOUS_EDITOR_KEYS["customizations"])
            ),
            "unsupported escape surface: customizations",
            id="previous-release-customizations",
        ),
    ],
)
def test_dangerous_full_spec_drift_is_rejected(issued, mutate, match: str) -> None:
    project, _spec, _path, _stamp = issued
    spec, path = reseal(project, mutate)

    with pytest.raises(runtime_spec.RuntimeSpecError, match=match):
        runtime_spec.validate(project, spec, path)


@pytest.mark.parametrize(
    "limits",
    [
        pytest.param(("--memory", "8g"), id="memory"),
        pytest.param(("--memory", "8g", "--memory-swap", "10g"), id="larger-swap"),
        pytest.param(("--memory", "8g", "--memory-swap", "8g"), id="equal-swap"),
    ],
)
def test_validate_accepts_memory_limits(issued, limits: tuple[str, ...]) -> None:
    """Specs issued before the swap limit existed and specs with it both validate."""
    project, _spec, _path, _stamp = issued
    spec, path = reseal(project, _add_run_args(*limits))

    assert runtime_spec.validate(project, spec, path) == runtime_spec.load_issued_snapshot(project)


@pytest.mark.skipif(os.name == "nt", reason="host provisioning is rejected on Windows")
def test_disabled_fpga_does_not_request_host_vivado(
    issuable_project: Path, request: pytest.FixtureRequest
) -> None:
    project = issuable_project
    request.addfinalizer(reset_cache)
    (project / ".booley" / "booley.toml").write_bytes(
        b'[flows.fpga]\nenabled = false\n\n[eda.vivado]\nprovisioning = "host"\n'
    )
    reset_cache()
    _corrupt_authority_store()  # any authority read raises

    _spec, _path, stamp = issue_project(project)

    assert stamp.installation is None
    assert runtime_spec.requested_license(project) is None


@pytest.mark.parametrize("egress", ["proxy", "unproxied"])
def test_licensed_seal_gives_vscode_and_headless_the_same_networks_and_labels(
    licensed_project: Path, docker: FakeDocker, egress: str
) -> None:
    project = licensed_project
    if egress == "unproxied":
        _set_host_egress("unproxied")
    ask = runtime_spec.IssuanceRequest(project, None, agent_app=dc.APP_NONE)
    spec = runtime_spec.preview_issuance(ask).spec
    shared = dc.UNPROXIED_NETWORK if egress == "unproxied" else dc.EGRESS_NETWORK
    private = flexnet_docker.resources_for_session(str(project.resolve())).private_network

    def flag_values(argv: list[str], flag: str) -> set[str]:
        return {argv[index + 1] for index, item in enumerate(argv) if item == flag}

    headless = session_argv.docker_run_argv(spec, project, "session")
    assert flag_values(spec["runArgs"], "--network") == {shared, private}
    assert flag_values(headless, "--network") == {shared, private}

    stamp = runtime_spec.issue(ask).issuance

    assert set(runtime_spec.labels(stamp)) <= flag_values(spec["runArgs"], "--label")
    docker.images[flexnet_docker.RELAY_IMAGE] = "sha256:" + "b" * 64
    with pytest.raises(runtime_spec.RuntimeSpecError, match="relay image has drifted"):
        runtime_spec.validate(project, spec, dc.devcontainer_path(project))


def test_issue_refuses_an_image_id_docker_resolves_elsewhere(
    issuable_project: Path, docker: FakeDocker
) -> None:
    project = issuable_project
    # Docker answers the pinned ID with another. The ID is deliberately non-canonical, so
    # `_project_data_alias_capable` skips its Docker probe.
    docker.images["sha256:image"] = "sha256:other"

    with pytest.raises(runtime_spec.RuntimeSpecError, match="image is mutable"):
        issue_project(project)

    assert not dc.devcontainer_path(project).exists()
    assert runtime_spec.stamp_is_absent(project)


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

    ask = runtime_spec.IssuanceRequest(project, None, agent_app=dc.APP_NONE)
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
    runtime_spec.issue(ask)
    spec_path = dc.devcontainer_path(project)
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    rewrite_stamp(project, lambda document: document.update(project_data_source=str(external)))
    docker.forget_calls()
    with pytest.raises(runtime_spec.RuntimeSpecError, match="outside Project Root"):
        runtime_spec.validate(project, spec, spec_path)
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


_LAUNCHER = "booley.exe" if os.name == "nt" else "booley"
_SCRIPTS = "Scripts" if os.name == "nt" else "bin"
_POSIX_HOST = pytest.mark.skipif(os.name == "nt", reason="POSIX symlink and group policy")


def _launcher(path: Path, mode: int = 0o755) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"#!/bin/sh\nexit 0\n")
    path.chmod(mode)
    return path


@dataclass
class _Host:
    """The host locations a launcher case installs into."""

    root: Path
    monkeypatch: pytest.MonkeyPatch

    @property
    def project(self) -> Path:
        return self.root / "project"

    @property
    def home(self) -> Path:
        return self.root / "home"

    @property
    def prefix(self) -> Path:
        return self.root / "prefix"

    @property
    def user_launcher(self) -> Path:
        """Trusted: under the home directory's ``.local/bin``."""
        return self.home / ".local" / "bin" / _LAUNCHER

    @property
    def environment_launcher(self) -> Path:
        """Trusted: in the interpreter environment's script directory."""
        return self.prefix / _SCRIPTS / _LAUNCHER


@dataclass
class _Layout:
    """What one case's host looks like, and the launcher it should pin (``None``: refuse)."""

    expected: Path | None = None
    argv: str = "python"
    path: tuple[Path, ...] = ()
    scripts: Path | None = None
    prefix: Path | None = None
    windows: bool = False


def _invoked_before_path(host: _Host) -> _Layout:
    user = _launcher(host.user_launcher)
    other = _launcher(host.environment_launcher)
    return _Layout(user, argv=str(user), path=(other.parent,))


def _path_order(host: _Host) -> _Layout:
    first = _launcher(host.environment_launcher)
    second = _launcher(host.user_launcher)
    return _Layout(first, path=(first.parent, second.parent))


def _windows_suffix(host: _Host) -> _Layout:
    executable = _launcher(host.prefix / _SCRIPTS / "booley.exe")
    return _Layout(executable, argv=str(executable.with_suffix("")), windows=True)


def _windows_extensionless(host: _Host) -> _Layout:
    executable = _launcher(host.prefix / _SCRIPTS / "booley")
    return _Layout(executable, argv=str(executable), windows=True)


def _normalized_project_launcher(host: _Host) -> _Layout:
    poisoned = _launcher(host.project / ".venv" / "Scripts" / "booley.exe")
    trusted = _launcher(host.user_launcher)
    return _Layout(argv=str(poisoned.with_suffix("")), path=(trusted.parent,), windows=True)


def _scripts_off_path(host: _Host) -> _Layout:
    def no_user_scheme(_key: str) -> str:
        raise KeyError("user")

    host.monkeypatch.setattr(sysconfig, "get_preferred_scheme", no_user_scheme)
    executable = _launcher(host.home / "scripts" / _LAUNCHER)
    return _Layout(executable, scripts=executable.parent)


def _path_before_scripts(host: _Host) -> _Layout:
    fallback = _launcher(host.home / "scripts" / _LAUNCHER)
    executable = _launcher(host.user_launcher)
    return _Layout(executable, path=(executable.parent,), scripts=fallback.parent)


def _symlinked_launcher(host: _Host) -> _Layout:
    target = _launcher(host.user_launcher)
    link = host.root / "links" / _LAUNCHER
    link.parent.mkdir()
    link.symlink_to(target)
    return _Layout(target, path=(link.parent,))


def _no_launcher(_host: _Host) -> _Layout:
    return _Layout()


def _workspace_poisoned(host: _Host) -> _Layout:
    fallback = _launcher(host.home / "scripts" / _LAUNCHER)
    poisoned = _launcher(host.project / ".venv" / _SCRIPTS / _LAUNCHER)
    return _Layout(path=(poisoned.parent,), scripts=fallback.parent)


def _untrusted_path_entry(host: _Host) -> _Layout:
    untrusted = _launcher(host.root / "untrusted" / _LAUNCHER)
    trusted = _launcher(host.user_launcher)
    return _Layout(trusted, path=(untrusted.parent, trusted.parent))


def _pipx(host: _Host) -> _Layout:
    environment = host.home / ".local/share/pipx/venvs/booley-rtl"
    target = _launcher(environment / _SCRIPTS / _LAUNCHER)
    host.user_launcher.parent.mkdir(parents=True)
    host.user_launcher.symlink_to(target)
    return _Layout(target, argv=str(host.user_launcher), prefix=environment)


def _group_writable(host: _Host, *, mode: int, parent_mode: int, members: list[str]) -> Path:
    """A launcher of the user's primary group, whose other *members* the host reports."""
    import grp
    import pwd

    executable = _launcher(host.user_launcher, mode)
    executable.parent.chmod(parent_mode)
    for path in (executable, executable.parent):
        os.chown(path, -1, os.getgid())  # macOS temporary directories lend their own group
    account = pwd.getpwuid(os.getuid())
    host.monkeypatch.setattr(grp, "getgrgid", lambda _gid: SimpleNamespace(gr_mem=members))
    host.monkeypatch.setattr(pwd, "getpwall", lambda: [account])
    return executable


def _group_exclusive(host: _Host) -> _Layout:
    executable = _group_writable(host, mode=0o775, parent_mode=0o755, members=[])
    return _Layout(executable, path=(executable.parent,))


def _group_shared_executable(host: _Host) -> _Layout:
    executable = _group_writable(host, mode=0o775, parent_mode=0o755, members=["intruder"])
    return _Layout(path=(executable.parent,))


def _group_shared_parent(host: _Host) -> _Layout:
    executable = _group_writable(host, mode=0o755, parent_mode=0o775, members=["intruder"])
    return _Layout(path=(executable.parent,))


def _install_host(host: _Host, layout: _Layout, docker: FakeDocker) -> None:
    """Present *layout* as this process's host environment."""
    patch = host.monkeypatch
    patch.setenv("HOME", str(host.home))
    patch.setenv("USERPROFILE", str(host.home))
    patch.setattr(sys, "argv", [layout.argv])
    patch.setattr(sys, "prefix", str(layout.prefix or host.prefix))
    directories = (*layout.path, docker.path.parent)
    patch.setenv("PATH", os.pathsep.join(map(str, directories)))
    scripts = str(layout.scripts or host.root / "no-scripts")
    real_get_path = sysconfig.get_path

    def get_path(name: str, *args: object, **kwargs: object) -> str:
        return scripts if name == "scripts" else real_get_path(name, *args, **kwargs)

    patch.setattr(sysconfig, "get_path", get_path)
    if layout.windows:
        # private: the Windows launcher rule is unreachable on a POSIX runner otherwise,
        # since `os.name` cannot be switched in-process.
        patch.setattr(runtime_spec, "_IS_WINDOWS", True)


@pytest.mark.parametrize(
    "arrange",
    [
        pytest.param(_invoked_before_path, id="invoked-before-path"),
        pytest.param(_path_order, id="path-order"),
        pytest.param(_windows_suffix, id="windows-suffix"),
        pytest.param(_windows_extensionless, id="windows-extensionless"),
        pytest.param(_normalized_project_launcher, id="normalized-project-launcher"),
        pytest.param(_scripts_off_path, id="scripts-off-path"),
        pytest.param(_path_before_scripts, id="path-before-scripts"),
        pytest.param(_symlinked_launcher, id="symlinked-launcher", marks=_POSIX_HOST),
        pytest.param(_no_launcher, id="no-launcher"),
        pytest.param(_workspace_poisoned, id="workspace-poisoned"),
        pytest.param(_untrusted_path_entry, id="untrusted-path-entry-skipped"),
        pytest.param(_pipx, id="pipx", marks=_POSIX_HOST),
        pytest.param(_group_exclusive, id="group-exclusive", marks=_POSIX_HOST),
        pytest.param(_group_shared_executable, id="group-shared-exe", marks=_POSIX_HOST),
        pytest.param(_group_shared_parent, id="group-shared-parent", marks=_POSIX_HOST),
    ],
)
def test_preview_pins_the_trusted_launcher(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, docker: FakeDocker, arrange
) -> None:
    project = _new_project(tmp_path, monkeypatch)
    host = _Host(tmp_path, monkeypatch)
    layout = arrange(host)
    _install_host(host, layout, docker)

    ask = runtime_spec.IssuanceRequest(project, None)
    if layout.expected is None:
        with pytest.raises(
            runtime_spec.RuntimeSpecError, match="canonical installed Booley launcher"
        ):
            runtime_spec.preview_issuance(ask)
        return
    spec = runtime_spec.preview_issuance(ask).spec

    assert Path(spec["initializeCommand"][0]) == layout.expected.resolve()


def test_seal_pins_canonical_directory_mounts(issued) -> None:
    project, spec, _path, stamp = issued
    expected_source = str((project / ".booley").resolve())
    assert stamp.project_data_source == expected_source
    expected_mount_source = docker_mount_path(Path(expected_source))
    assert f"source={expected_mount_source},target=/booley,type=bind" in spec["mounts"]
    assert spec["mounts"][1] == (f"source={expected_mount_source},target=/work/.booley,type=bind")
    assert spec["mounts"][-1] == runtime_spec.expected_devcontainer_mount(project)


@pytest.fixture
def alias_probe(docker: FakeDocker, request: pytest.FixtureRequest, tmp_path: Path):
    """Pin an image the Booley Directory probe reaches Docker for, and answer that probe.

    The returned setter takes the layout the image reports, or ``None`` for a failing
    probe. Clearing the cache models a later process: production caches per image ID.
    """
    # The real sources name the Project's image tag, which the probe resolves to the full ID.
    for name in (dc.SANDBOX_IMAGE, project_image_name(tmp_path / "project")):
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
    project, spec, path, _stamp = issued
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
        lambda: runtime_spec.validate(project, spec, path),
    ):
        with pytest.raises(runtime_spec.RuntimeSpecError) as raised:
            action()
        for expected in (
            str(entry),
            str(external.resolve()),
            "booley init",
            "Versioned Booley Directory",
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


@pytest.mark.parametrize(
    "mount",
    ["/booley/hidden", "//booley/hidden", "/booley/../booley/hidden", "dst", "destination"],
)
def test_canonical_alias_rejects_alias_subtree_mounts(
    issuable_project: Path, alias_probe, mount: str
) -> None:
    project = issuable_project
    alias_probe("canonical-alias")
    issue_project(project)
    source = docker_mount_path(project / ".booley")
    if mount in ("dst", "destination"):
        added = _add_mount(f"type=tmpfs,{mount}=//booley/hidden", last=True)
    else:
        added = _add_mount(f"source={source},target={mount},type=bind,readonly")

    spec, path = reseal(project, added)

    with pytest.raises(runtime_spec.RuntimeSpecError, match="alias-subtree"):
        runtime_spec.validate(project, spec, path)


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
    assert runtime_spec.validate(project, preview.spec, dc.devcontainer_path(project)) == stamp
    if expected_layout == "canonical-alias":
        mounts = preview.spec["mounts"]
        assert not any("target=/booley," in mount for mount in mounts)
        source = docker_mount_path(project / ".booley")
        assert f"source={source},target=/work/.booley,type=bind" in mounts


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
    spec, path, _stamp = issue_project(project)
    if case == "validate-failure":
        alias_probe(None)
        match = "cannot prove Booley Directory layout"
    else:
        alias_probe("directory")
        match = "no longer proves the canonical Booley Directory alias"

    with pytest.raises(runtime_spec.RuntimeSpecError, match=match):
        runtime_spec.validate(project, spec, path)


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
    _project, _spec, _path, stamp = issued
    raw = asdict(stamp)
    assert runtime_spec.issuance_from_document(raw) == stamp
    edit(raw)

    with pytest.raises(runtime_spec.RuntimeSpecError, match=match):
        runtime_spec.issuance_from_document(raw)


def test_issuance_document_ignores_obsolete_keeper_image(issued) -> None:
    """STAMP_VERSION = 5 stamps with or without an obsolete keeper_image field load cleanly."""
    project, spec, path, stamp = issued
    raw_without = asdict(stamp)
    raw_without.pop("keeper_image", None)
    assert "keeper_image" not in raw_without
    assert runtime_spec.issuance_from_document(raw_without) == stamp

    foreign_keeper = "booley-issued-" + "0" * 64 + ":session"
    raw_with_obsolete = {**raw_without, "keeper_image": foreign_keeper}
    assert runtime_spec.issuance_from_document(raw_with_obsolete) == stamp

    rewrite_stamp(project, lambda doc: doc.update(keeper_image=foreign_keeper))
    assert runtime_spec.load_issued_snapshot(project) == stamp
    assert runtime_spec.validate(project, spec, path) == stamp


def test_seal_pins_project_identity_and_detects_stale_config(
    issuable_project: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    project = issuable_project
    request.addfinalizer(reset_cache)
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    config = project / ".booley" / "booley.toml"
    config.write_bytes(b'[agent.git]\nname="Mounted Agent"\nemail="mounted@example.invalid"\n')
    reset_cache()

    spec, path, _stamp = issue_project(project)

    for section in ("containerEnv", "remoteEnv"):
        assert spec[section]["GIT_CONFIG_VALUE_0"] == "Mounted Agent"
        assert spec[section]["GIT_CONFIG_VALUE_1"] == "mounted@example.invalid"
    config.write_bytes(b'[agent.git]\nname="Changed Agent"\n')
    reset_cache()
    with pytest.raises(runtime_spec.RuntimeSpecError, match="identity has drifted"):
        runtime_spec.validate(project, spec, path)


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
        validator_sha256="c" * 64,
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
    project, spec, _path, stamp = issued
    environment = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    environment.update(
        PATH=_HOST_PATH,
        HOME=str(project.parent),
        GIT_CONFIG_GLOBAL=str(project.parent / "global.gitconfig"),
        GIT_CONFIG_NOSYSTEM="1",
        PYTHONPATH=str(Path(dc.__file__).resolve().parents[3]),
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
        **spec["containerEnv"],
        "BOOLEY_DIR": stamp.project_data_source,
        "BOOLEY_MCP_DEVELOPER_AGENT": "1",
    }
    applied = run_bounded_child(
        [sys.executable, *dc.git_identity_command().split()[1:]], cwd=project, env=sandbox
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
    project, _spec, _path, _stamp = issued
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
    project, spec, path, _ = issued
    for key in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"):
        monkeypatch.setenv(key, "SYNTHETIC")
    runtime_spec.validate(project, spec, path)
    (project / ".booley" / "booley.toml").write_text('[agent]\nauth="api_key"\n')
    with pytest.raises(
        runtime_spec.RuntimeSpecError, match=r"credential policy/schema has drifted$"
    ):
        runtime_spec.validate(project, spec, path)


@pytest.mark.parametrize(
    "damage",
    [
        "other-provider",
        "wrong-placeholder",
        "workspace-value",
        "custom-headers",
        "subscription-bind",
        "subscription-hook",
    ],
)
@pytest.mark.parametrize("vivado_requested", [False, True])
def test_validate_rejects_credential_policy_violations(
    issuable_project: Path, monkeypatch, request, damage, vivado_requested
):
    project = issuable_project
    home = project.parent / "credential-home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("ANTHROPIC_WORKSPACE_ID", "wrkspc_SYNTHETIC")
    (project / ".booley" / "booley.toml").write_text(
        '[agent]\nprovider="claude"\nauth="api_key"\n'
        + ('[eda.vivado]\nprovisioning="image"\n' if vivado_requested else "")
    )
    reset_cache()
    request.addfinalizer(reset_cache)
    issue_project(project)  # the undamaged spec issues

    def mutate(spec: dict) -> None:
        if damage == "other-provider":
            spec["remoteEnv"]["OPENAI_API_KEY"] = "${localEnv:OPENAI_API_KEY}"
        elif damage == "wrong-placeholder":
            spec["remoteEnv"]["ANTHROPIC_API_KEY"] = "${localEnv:CLAUDE_CODE_OAUTH_TOKEN}"
        elif damage == "workspace-value":
            spec["remoteEnv"]["ANTHROPIC_WORKSPACE_ID"] = "wrkspc_SYNTHETIC"
        elif damage == "custom-headers":
            spec["remoteEnv"]["ANTHROPIC_CUSTOM_HEADERS"] = "${localEnv:ANTHROPIC_CUSTOM_HEADERS}"
        elif damage == "subscription-bind":
            spec["mounts"].insert(
                0,
                "source=/synthetic/login,target=/home/agent/.claude-creds-seed.json,"
                "type=bind,readonly",
            )
        else:
            fragment = (
                "(cp /home/agent/.claude-creds-seed.json "
                "/home/agent/.claude/.credentials.json && chmod 600 "
                "/home/agent/.claude/.credentials.json) 2>/dev/null || true"
            )
            spec["postStartCommand"] = f"{fragment}; {spec['postStartCommand']}"

    spec, path = reseal(project, mutate)
    with pytest.raises(
        runtime_spec.RuntimeSpecError, match=r"credential|seed|unsupported|fixed Booley policy"
    ):
        runtime_spec.validate(project, spec, path)


def _set_toml(project: Path, request, toml: str) -> None:
    (project / ".booley" / "booley.toml").write_text(toml)
    reset_cache()
    request.addfinalizer(reset_cache)


@pytest.fixture
def init_host(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    issuable_project: Path,
    request: pytest.FixtureRequest,
) -> Path:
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
    _set_toml(issuable_project, request, '[agent]\nprovider="claude"\n')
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
    reset_cache()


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
    before = init_cmd.current_interactive_spec(project, "sha256:image")

    _change_source(setting, project, init_host, tmp_path, monkeypatch)

    after = init_cmd.current_interactive_spec(project, "sha256:image")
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
    issued, init_host: Path, docker: FakeDocker, request: pytest.FixtureRequest
) -> None:
    project, _spec, path, stamp = issued
    docker.networks[dc.EGRESS_NETWORK] = {}

    first = session_refresh.refresh(project, _HeldImages(stamp.image_id))
    kept = session_refresh.refresh(project, _HeldImages(stamp.image_id))
    _set_toml(project, request, _SOURCE_TOMLS["masks"])
    replaced = session_refresh.refresh(project, _HeldImages(stamp.image_id))

    assert first.outcome == "created"
    assert (kept.outcome, kept.container_id) == ("kept", first.container_id)
    assert replaced.outcome == "replaced"
    assert replaced.previous_container_id == first.container_id
    reissued = json.loads(path.read_text(encoding="utf-8"))
    assert any("target=/work/private" in mount for mount in reissued["mounts"])
    runtime_spec.validate(project, reissued, path)


def test_refresh_reissue_refuses_config_changed_since_preparation(
    issued, init_host: Path, request: pytest.FixtureRequest
) -> None:
    project, _spec, path, stamp = issued
    adapter = _HeldImages(stamp.image_id)
    adapter.prepare_spec(project, adapter.image)
    before = path.read_bytes(), runtime_spec.stamp_path(project).read_bytes()
    _set_toml(project, request, _SOURCE_TOMLS["memory"])

    with pytest.raises(runtime_spec.RuntimeSpecError, match="inputs changed"):
        adapter.reissue(project)

    assert (path.read_bytes(), runtime_spec.stamp_path(project).read_bytes()) == before


def test_refresh_reissue_refuses_config_changed_while_taking_the_lease(
    issued, init_host: Path, request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    project, _spec, path, stamp = issued
    adapter = _HeldImages(stamp.image_id)
    adapter.prepare_spec(project, adapter.image)
    before = path.read_bytes(), runtime_spec.stamp_path(project).read_bytes()
    lease = eda_requirements.lease_requirements

    # The authority lease blocks on a host lock that no public input can time to a config write,
    # so the write is injected as the lease is taken.
    @contextmanager
    def changing_lease(*args, **kwargs):
        with lease(*args, **kwargs) as requirements:
            _set_toml(project, request, _SOURCE_TOMLS["memory"])
            yield requirements

    monkeypatch.setattr(eda_requirements, "lease_requirements", changing_lease)
    with pytest.raises(runtime_spec.RuntimeSpecError, match="inputs changed"):
        adapter.reissue(project)

    assert (path.read_bytes(), runtime_spec.stamp_path(project).read_bytes()) == before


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

    issued_spec = json.loads(dc.devcontainer_path(project).read_text(encoding="utf-8"))
    assert init_cmd.current_interactive_spec(project, "sha256:image") == issued_spec
    refreshed = _HeldImages("sha256:image")
    refreshed.prepare_spec(project, refreshed.image)
    assert not refreshed.spec_is_current(project)


def test_disabled_flow_still_checks_the_issued_grant(
    licensed_project: Path, request: pytest.FixtureRequest
) -> None:
    project = licensed_project
    _spec, path, _stamp = issue_project(project, agent_app=dc.APP_NONE)
    _set_toml(project, request, "[flows.fpga]\nenabled = false\n")
    spec = json.loads(path.read_text(encoding="utf-8"))
    assert runtime_spec.validate(project, spec, path).license_profile == "site"

    eda_grant_support.revoke_grant(project)

    with pytest.raises(runtime_spec.RuntimeSpecError, match="XILINXD_LICENSE_FILE"):
        runtime_spec.validate(project, spec, path)


def test_issuance_requirements_rejects_non_mapping_container_env(issued) -> None:
    project, _spec, _path, _stamp = issued
    spec, path = reseal(project, lambda spec: spec.update(containerEnv=[]))

    with pytest.raises(runtime_spec.RuntimeSpecError, match="containerEnv must be a mapping"):
        runtime_spec.validate(project, spec, path)


@pytest.mark.parametrize(
    ("hold", "target", "held", "operation", "refusal"),
    [
        pytest.param(hold_opens, "spec", 1, "authenticate", None, id="spec-hash"),
        pytest.param(
            hold_opens,
            "spec",
            100,
            "authenticate",
            (runtime_spec.RuntimeSpecError, "cannot hash"),
            id="spec-hash-lasting",
        ),
        pytest.param(hold_os_opens, "stamp", 1, "validate", None, id="stamp-read"),
        pytest.param(
            hold_os_opens,
            "stamp",
            100,
            "validate",
            (runtime_spec.IssuanceUnavailableError, None),
            id="stamp-read-lasting",
        ),
        pytest.param(hold_replaces, "stamp", 1, "reissue", None, id="stamp-write"),
        pytest.param(hold_unlinks, "stamp", 1, "invalidate", None, id="invalidation"),
    ],
)
def test_issuance_file_access_retries_a_sharing_error(
    issued,
    monkeypatch: pytest.MonkeyPatch,
    hold: Callable[[pytest.MonkeyPatch, dict[Path, int]], Counter[Path]],
    target: str,
    held: int,
    operation: str,
    refusal: tuple[type[Exception], str | None] | None,
) -> None:
    project, spec, path, _stamp = issued
    stamp = runtime_spec.stamp_path(project)
    file = {"spec": path, "stamp": stamp}[target]
    operations = {
        "authenticate": lambda: runtime_spec.authenticate(project, spec, path),
        "validate": lambda: runtime_spec.validate(project, spec, path),
        "reissue": lambda: issue_project(project),
        "invalidate": lambda: runtime_spec.invalidate_project(str(project.resolve())),
    }
    attempts = hold(monkeypatch, {file: held})

    if refusal is None:
        operations[operation]()
        assert attempts[file] >= 2
        assert stamp.exists() == (operation != "invalidate")
        return
    error, match = refusal
    with pytest.raises(error, match=match) as raised:
        operations[operation]()
    assert "withdrawn" not in str(raised.value)
    assert getattr(raised.value.__cause__, "winerror", None) == 32
    assert attempts[file] > 1


# --- multi-CLI Sandbox issuance (#2894) ----------------------------------------------


def _init_path_spec(project: Path, app: str) -> dict:
    """The sealed spec ``booley init`` previews for *app*."""
    return runtime_spec.preview_issuance(
        runtime_spec.IssuanceRequest(project, None, agent_app=app)
    ).spec


def _multi_cli_host(
    issued, monkeypatch, request, toml: str, *, env: Mapping[str, str] | None = None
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
    _set_toml(project, request, toml)
    return project, home


def _multi_cli_project(
    issued,
    monkeypatch,
    request,
    toml: str,
    app: str = "claude",
    *,
    env: Mapping[str, str] | None = None,
):
    """The sealed spec for *app* that the init path previews from *toml*.

    Returns ``(project, spec, home)``; see `_multi_cli_host` for the host.
    """
    project, home = _multi_cli_host(issued, monkeypatch, request, toml, env=env)
    return project, _init_path_spec(project, app), home


_CLAUDE_AND_CODEX = '[agent]\nclis = ["claude", "codex"]\ndefault = "claude"\n'
_CLAUDE_ONLY = '[agent]\nclis = ["claude"]\n'


def _issued_t3_policy_file(spec: Mapping[str, object]) -> Path:
    mounts = spec["mounts"]
    assert isinstance(mounts, list)
    matches = [m for m in mounts if isinstance(m, str) and ",target=/etc/t3code/policy.json," in m]
    assert len(matches) == 1, f"expected one T3 policy mount, got {matches!r}"
    source = matches[0].split(",", 1)[0].removeprefix("source=")
    resolved = host_path_from_docker_mount(source)
    assert resolved is not None
    return resolved


def test_reissue_after_a_clis_change_rewrites_the_t3_code_policy(
    issued, docker: FakeDocker, monkeypatch, request
):
    image_policy = (
        b'{"limits": {"maxRuntimeMode": "approval",'
        b' "providers": {"allowedDrivers": ["claudeAgent", "codex"]}},'
        b' "settings": {"defaultProjectScripts": {"locked": true, "value": []}}}'
    )
    project, _home = _multi_cli_host(issued, monkeypatch, request, _CLAUDE_ONLY)
    docker.images = dict.fromkeys(docker.images, sandbox_image("sha256:image", image_policy))
    issued_spec, _path, _ = issue_project(project, agent_app="claude")
    policy_dir = config_dir() / "t3code-policies"
    assert not (project.resolve() / ".devcontainer" / "t3code-policy.json").exists()
    policy_file = _issued_t3_policy_file(issued_spec)
    assert policy_file.parent == policy_dir
    narrowed = policy_file.read_bytes()
    assert policy_file.name == f"{hashlib.sha256(narrowed).hexdigest()}.json"
    if os.name != "nt":
        assert stat.S_IMODE(policy_dir.stat().st_mode) == 0o700
        assert stat.S_IMODE(policy_file.stat().st_mode) == 0o644
    mount = (
        f"source={docker_mount_path(policy_file)},"
        "target=/etc/t3code/policy.json,type=bind,readonly"
    )
    assert mount in issued_spec["mounts"]
    limits = json.loads(narrowed)["limits"]
    assert limits["providers"]["allowedDrivers"] == ["claudeAgent"]
    assert limits["maxRuntimeMode"] == "approval"

    def writable(tampered: dict) -> None:
        tampered["mounts"][tampered["mounts"].index(mount)] = mount.removesuffix(",readonly")

    tampered, tampered_path = reseal(project, writable)
    with pytest.raises(runtime_spec.RuntimeSpecError, match="exact read-only"):
        runtime_spec.validate(project, tampered, tampered_path)

    _multi_cli_host(issued, monkeypatch, request, _CLAUDE_AND_CODEX)
    reissued, _, _ = issue_project(project, agent_app="claude")
    assert reissued["image"] == issued_spec["image"]
    reissued_file = _issued_t3_policy_file(reissued)
    assert reissued_file != policy_file
    assert not policy_file.exists()
    assert not (project.resolve() / ".devcontainer" / "t3code-policy.json").exists()
    reissued_policy = json.loads(reissued_file.read_bytes())
    assert reissued_policy["limits"]["providers"] == {
        "allowedDrivers": ["claudeAgent", "codex"],
        "instances": {"codex": {"locked": True}},
    }


@pytest.mark.skipif(os.name == "nt", reason="creating a symlink needs a Windows privilege")
def test_issuance_refuses_a_symlinked_t3_code_policy(issued, monkeypatch, request):
    project, _home = _multi_cli_host(issued, monkeypatch, request, _CLAUDE_ONLY)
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


@pytest.mark.skipif(os.name == "nt", reason="creating a symlink needs a Windows privilege")
def test_issuance_refuses_a_symlinked_devcontainer_folder(issued, monkeypatch, request):
    project, _home = _multi_cli_host(issued, monkeypatch, request, _CLAUDE_ONLY)
    writable = project / ".booley" / "control"
    (project / ".devcontainer").rename(writable)
    (project / ".devcontainer").symlink_to(writable, target_is_directory=True)
    with pytest.raises(runtime_spec.RuntimeSpecError, match="is a symlink"):
        issue_project(project, agent_app="claude")
    assert not (writable / "t3code-policy.json").exists()


def test_interrupted_policy_copy_leaves_the_issued_spec_alone(issued, monkeypatch, request):
    project, _home = _multi_cli_host(issued, monkeypatch, request, _CLAUDE_ONLY)
    answer = idk.run_docker

    # Every call still reaches the shared fake; only a Ctrl-C mid-copy, which a
    # program on PATH cannot deliver to this process, is added.
    def interrupted(args: list[str], **kwargs: object):
        if args[:2] == ["container", "cp"]:
            raise KeyboardInterrupt
        return answer(args, **kwargs)

    monkeypatch.setattr("booley.runtime.host_docker.run_docker", interrupted)
    before = dc.devcontainer_path(project).read_bytes()
    with pytest.raises(KeyboardInterrupt):
        issue_project(project, agent_app="claude")
    assert dc.devcontainer_path(project).read_bytes() == before


@pytest.mark.parametrize(
    ("image_policy", "message"),
    [(None, "has no T3 Code policy"), (b"not json", "limits.providers.allowedDrivers")],
    ids=["missing", "unusable"],
)
def test_issuance_refuses_an_image_without_a_usable_t3_code_policy(
    issued, docker: FakeDocker, monkeypatch, request, image_policy, message
):
    project, _home = _multi_cli_host(issued, monkeypatch, request, _CLAUDE_ONLY)
    docker.images = dict.fromkeys(docker.images, sandbox_image("sha256:image", image_policy))
    with pytest.raises(runtime_spec.RuntimeSpecError, match=message):
        issue_project(project, agent_app="claude")
    assert not (project / ".devcontainer" / "t3code-policy.json").exists()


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
def test_validate_refuses_a_t3_code_policy_changed_since_issuance(
    issued, monkeypatch, request, tamper
):
    project, _home = _multi_cli_host(issued, monkeypatch, request, _CLAUDE_ONLY)
    issued_spec, path, _ = issue_project(project, agent_app="claude")
    runtime_spec.validate(project, issued_spec, path)
    tamper(_issued_t3_policy_file(issued_spec), project)
    with pytest.raises(runtime_spec.RuntimeSpecError, match="T3 Code policy"):
        runtime_spec.validate(project, issued_spec, path)


def test_validate_refuses_a_devcontainer_folder_tracked_by_git(issued, monkeypatch) -> None:
    assert _HOST_GIT is not None, "real Git is required to track the folder"
    project, spec, path, _stamp = issued
    run_bounded_child([_HOST_GIT, "-C", str(project), "init", "-q"], check=True)
    run_bounded_child(
        [_HOST_GIT, "-C", str(project), "add", "-f", ".devcontainer/devcontainer.json"], check=True
    )
    monkeypatch.setenv("PATH", os.pathsep.join((os.environ["PATH"], str(Path(_HOST_GIT).parent))))
    with pytest.raises(runtime_spec.RuntimeSpecError, match="tracked by git"):
        runtime_spec.validate(project, spec, path)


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
    ("toml", "app", "env", "edit", "policies", "primary"),
    [
        pytest.param(
            _CLAUDE_AND_CODEX,
            "claude",
            {},
            None,
            {"claude": "subscription", "codex": "subscription"},
            "subscription",
            id="two-clis",
        ),
        pytest.param(
            _GATEWAY_TOML,
            "claude",
            _GATEWAY_ENV,
            None,
            {"claude": "subscription", "codex": "gateway"},
            "subscription",
            id="gateway",
        ),
        # A spec issued before the record existed allows its single app under the primary policy.
        pytest.param(
            '[agent]\nprovider = "claude"\n',
            "claude",
            {},
            "drop-record",
            {"claude": "subscription"},
            "subscription",
            id="legacy-record",
        ),
        # No CLI is seeded for ``none``.
        pytest.param(
            '[agent]\nauth = "subscription"\n', "none", {}, None, {}, "subscription", id="none-app"
        ),
        pytest.param(
            _mixed_toml("subscription", "api_key"),
            "claude",
            {},
            None,
            {"claude": "subscription", "codex": "api_key"},
            "subscription",
            id="mixed-claude-subscription",
        ),
        pytest.param(
            _mixed_toml("api_key", "subscription"),
            "claude",
            {},
            None,
            {"claude": "api_key", "codex": "subscription"},
            "api_key",
            id="mixed-claude-api-key",
        ),
    ],
)
def test_multi_cli_spec_issues_and_validates(
    issued, monkeypatch, request, toml, app, env, edit, policies, primary
):
    project, spec, _ = _multi_cli_project(issued, monkeypatch, request, toml, app, env=env)

    assert dc.spec_cli_policies(spec) == policies
    assert spec["remoteEnv"]["BOOLEY_PRIMARY_AUTH"] == primary
    project_id = dc.canonical_project_id(project)
    for cli, policy in policies.items():
        assert dc.state_volume_mount(cli, project_id, policy) in spec["mounts"]
    issued_spec, path, _ = issue_project(project, agent_app=app)
    if edit == "drop-record":
        # A record-less spec still infers its apps, so the T3 policy mount and volumes stay.
        issued_spec, path = reseal(project, lambda raw: raw["remoteEnv"].pop("BOOLEY_AGENT_CLIS"))
    runtime_spec.validate(project, issued_spec, path)


# The seed targets and the login copy hook as a hand-edited spec writes them.
_CLAUDE_CREDS_SEED = f"{dc.AGENT_HOME}/.claude-creds-seed.json"
_CODEX_LOGIN_SEED = f"{dc.AGENT_HOME}/.codex-auth-seed.json"
_CODEX_TOKEN_SEED = f"{dc.AGENT_HOME}/{auth_token.TOKEN_SEED_BASENAME['codex']}"
_CODEX_LOGIN_HOOK = (
    f"(cp {_CODEX_LOGIN_SEED} {dc.AGENT_HOME}/.codex/auth.json && "
    f"chmod 600 {dc.AGENT_HOME}/.codex/auth.json) 2>/dev/null || true"
)
_CODEX_LOGIN = ".codex/auth.json"

# damage -> (host file bound into the Sandbox, bind target)
_DAMAGE_BINDS = {
    "login-bind": (_CODEX_LOGIN, _CODEX_LOGIN_SEED),
    "token-bind": (_CODEX_LOGIN, _CODEX_TOKEN_SEED),
    "state-subpath-bind": (_CODEX_LOGIN, f"{dc.AGENT_HOME}/.codex/auth.json"),
    "claude-config-seed": (".claude.json", f"{dc.AGENT_HOME}/.claude-config-seed.json"),
    # A bind at the real Claude config file may carry a primary API key.
    "claude-config-bind": (".claude.json", f"{dc.AGENT_HOME}/.claude.json"),
}
# damage -> the whole Agent CLI record written over the issued one. Codex on the gateway is a
# valid record entry (#2897): the Claude-only Sandbox it is written into differs in name first.
_DAMAGE_RECORDS = {
    "widened-record": "claude=subscription,codex=subscription",
    "app-outside-record": "codex=subscription",
    "malformed-record": "claude=subscription,bogus=subscription",
    "gateway-record": "claude=subscription,codex=gateway",
}
# damage -> host variable the spec newly forwards
_DAMAGE_REFS = {
    "credential-env": "OPENAI_API_KEY",
    "refs-without-gateway": "BOOLEY_GATEWAY_URL",
    "both-token-sources": "BOOLEY_GATEWAY_TOKEN_COMMAND",
    "model-pin-ref": "BOOLEY_GATEWAY_MODEL",
}
_DAMAGE_DROPS = {"no-token-source": "BOOLEY_GATEWAY_TOKEN", "no-url": "BOOLEY_GATEWAY_URL"}


def _damage(spec: dict, project: Path, home: Path, damage: str) -> None:
    """Hand-edit *spec* the way a smuggled seed, record, volume or reference would."""
    remote, mounts = spec["remoteEnv"], spec["mounts"]
    project_id = dc.canonical_project_id(project)
    if damage in _DAMAGE_BINDS:
        source, target = _DAMAGE_BINDS[damage]
        mounts.insert(1, f"source={home / source},target={target},type=bind,readonly")
    elif damage in _DAMAGE_RECORDS:
        remote["BOOLEY_AGENT_CLIS"] = _DAMAGE_RECORDS[damage]
    elif damage in _DAMAGE_REFS:
        remote[_DAMAGE_REFS[damage]] = f"${{localEnv:{_DAMAGE_REFS[damage]}}}"
    elif damage in _DAMAGE_DROPS:
        del remote[_DAMAGE_DROPS[damage]]
    elif damage == "unscoped-claude-volume":
        # The volume a builder given no Project emits: shared by every Project.
        scoped = dc.state_volume_mount("claude", project_id)
        mounts[mounts.index(scoped)] = next(
            mount for mount in build_spec(dc.APP_CLAUDE)["mounts"] if "type=volume" in mount
        )
    elif damage == "literal-value":
        remote["BOOLEY_GATEWAY_URL"] = _GATEWAY_ENV["BOOLEY_GATEWAY_URL"]
    elif damage == "seed-hook":
        spec["postStartCommand"] = f"{_CODEX_LOGIN_HOOK}; {spec['postStartCommand']}"
    elif damage == "t3-base-dir-other-project":
        spec["containerEnv"]["BOOLEY_T3_BASE_DIR"] = f"{dc.AGENT_HOME}/.t3-other"
    elif damage == "t3-volume-other-project":
        mounts[mounts.index(dc.t3_state_volume_mount(project_id))] = dc.t3_state_volume_mount(
            "other"
        )
    elif damage == "app-outside-clis-empty-record":
        # An empty record must not let an app outside ``clis`` forward its own key.
        spec["name"] = "Booley Interactive (codex)"
        remote.update(
            BOOLEY_AGENT_APP="codex",
            BOOLEY_AGENT_CLIS="",
            OPENAI_API_KEY="${localEnv:OPENAI_API_KEY}",
        )
    else:
        volumes = {
            "state-volume": dc.state_volume_mount("codex", project_id),
            "stray-volume": dc.state_volume_mount("codex", project_id).replace(".codex", "/stray"),
            # ``docker run --mount`` defaults a mount with no type to a volume.
            "typeless-volume": f"source=booley-codex-state-{project_id},target={dc.AGENT_HOME}/x",
        }
        mounts.insert(1, volumes[damage])


def _unlisted(damage: str, refusal: str, app: str = "claude"):
    """A refusal row for a Project whose ``[agent] clis`` lists *app* alone."""
    return pytest.param(f'[agent]\nclis = ["{app}"]\n', app, {}, damage, refusal, id=damage)


def _mixed(case: str, claude: str, codex: str, damage: str, refusal: str):
    toml = _mixed_toml(claude, codex)
    return pytest.param(toml, "claude", {}, damage, refusal, id=f"mixed-{case}")


def _gateway(case: str, damage: str, refusal: str, codex: str = "gateway"):
    toml = _GATEWAY_TOML.replace('codex = "gateway"', f'codex = "{codex}"')
    return pytest.param(toml, "claude", _GATEWAY_ENV, damage, refusal, id=case)


_SEED = "credential seed violates"
_UNSCOPED = "agent state is not scoped"
_ENV_DRIFT = "credential environment has drifted"
_GATEWAY_DRIFT = "gateway environment has drifted"


@pytest.mark.parametrize(
    ("toml", "app", "env", "damage", "refusal"),
    [
        _unlisted("login-bind", _SEED),
        _unlisted("token-bind", _SEED),
        _unlisted("seed-hook", "differs from fixed Booley policy"),
        _unlisted("state-subpath-bind", _SEED),
        # Claude-config seeds are only unlisted for a Codex-only Project.
        _unlisted("claude-config-seed", _SEED, "codex"),
        _unlisted("claude-config-bind", _SEED, "codex"),
        _unlisted("state-volume", _UNSCOPED),
        _unlisted("unscoped-claude-volume", _UNSCOPED),
        _unlisted("stray-volume", _UNSCOPED),
        _unlisted("typeless-volume", _UNSCOPED),
        _unlisted("t3-volume-other-project", _UNSCOPED),
        _unlisted("t3-base-dir-other-project", "T3 Code base directory"),
        _unlisted("credential-env", _ENV_DRIFT),
        _unlisted("widened-record", "Sandbox identity has drifted"),
        _unlisted("gateway-record", "Sandbox identity has drifted"),
        _unlisted("app-outside-record", "Agent CLIs codex=subscription differ from"),
        _unlisted("app-outside-clis-empty-record", "Agent CLI codex is not in"),
        _unlisted("malformed-record", "Agent CLI record is malformed"),
        _mixed("codex-api-key-login", "subscription", "api_key", "login-bind", "seed violates"),
        _mixed(
            "codex-subscription-token", "api_key", "subscription", "token-bind", "seed violates"
        ),
        _mixed("codex-subscription-env", "api_key", "subscription", "credential-env", _ENV_DRIFT),
        _gateway("codex-login-seed", "login-bind", _SEED),
        _gateway(
            "refs-without-gateway",
            "refs-without-gateway",
            "forwards gateway environment but Codex is not on the gateway",
            "subscription",
        ),
        _gateway("both-token-sources", "both-token-sources", _GATEWAY_DRIFT),
        _gateway("no-token-source", "no-token-source", _GATEWAY_DRIFT),
        _gateway("no-url", "no-url", _GATEWAY_DRIFT),
        _gateway("literal-value", "literal-value", _GATEWAY_DRIFT),
        _gateway("model-pin-ref", "model-pin-ref", _GATEWAY_DRIFT),
    ],
)
def test_multi_cli_validate_refuses_a_smuggled_credential(
    issued, monkeypatch, request, toml, app, env, damage, refusal
):
    project, home = _multi_cli_host(issued, monkeypatch, request, toml, env=env)
    issue_project(project, agent_app=app)  # the undamaged spec issues
    # Validation matches mounts by target, so `_damage`'s insert at index 1 may precede the
    # `/work/.booley` shadow bind of an issued spec.
    spec, path = reseal(project, lambda raw: _damage(raw, project, home, damage))
    with pytest.raises(runtime_spec.RuntimeSpecError, match=refusal):
        runtime_spec.validate(project, spec, path)


@pytest.mark.parametrize(
    ("toml", "changed", "refusal"),
    [
        pytest.param(
            '[agent]\ndefault = "claude"\n',
            '[agent]\ndefault = "codex"\n',
            r"without \[agent\] clis only \[agent\] default is allowed\)$",
            id="default-without-clis",
        ),
        pytest.param(
            _CLAUDE_ONLY,
            _CLAUDE_AND_CODEX,
            r"Agent CLIs.*differ from \[agent\] clis.*",
            id="clis-change",
        ),
        pytest.param(
            _CLAUDE_ONLY,
            _CLAUDE_ONLY + '[agent.auth]\ncodex = "subscription"\n',
            r"\[agent\] is invalid",
            id="invalid-agent-config",
        ),
    ],
)
def test_agent_config_change_after_issuance_requires_refresh(
    issued, monkeypatch, request, toml, changed, refusal
):
    project, _home = _multi_cli_host(issued, monkeypatch, request, toml)
    issued_spec, path, _ = issue_project(project, agent_app="claude")
    runtime_spec.validate(project, issued_spec, path)
    _set_toml(project, request, changed)
    with pytest.raises(runtime_spec.RuntimeSpecError, match=refusal):
        runtime_spec.validate(project, issued_spec, path)


def _targets(spec: dict) -> list[str]:
    words = (mount.split(",") for mount in spec["mounts"])
    return [w.removeprefix("target=") for ws in words for w in ws if w.startswith("target=")]


def _volumes(spec: dict) -> list[str]:
    return [mount for mount in spec["mounts"] if "type=volume" in mount]


def _hooks(spec: dict) -> str:
    return spec["postCreateCommand"] + "; " + spec["postStartCommand"]


def test_init_path_seeds_each_listed_cli_under_its_own_policy(issued, monkeypatch, request):
    auth_token.store_token("SYNTHETIC_STORED_CODEX", "codex")
    keys = {"OPENAI_API_KEY": "SYNTHETIC_OPENAI", "ANTHROPIC_API_KEY": "SYNTHETIC_ANTHROPIC"}

    project, spec, _ = _multi_cli_project(
        issued, monkeypatch, request, _mixed_toml("subscription", "api_key"), env=keys
    )

    assert spec["name"] == "Booley Interactive (claude, codex)"
    remote = spec["remoteEnv"]
    assert remote["BOOLEY_AGENT_APP"] == "claude"
    assert remote["BOOLEY_AGENT_CLIS"] == "claude=subscription,codex=api_key"
    assert remote["BOOLEY_PRIMARY_AUTH"] == "subscription"
    assert remote["OPENAI_API_KEY"] == "${localEnv:OPENAI_API_KEY}"
    assert "ANTHROPIC_API_KEY" not in remote  # subscription never forwards the key
    targets = _targets(spec)
    assert _CLAUDE_CREDS_SEED not in targets  # subscription never copies host logins
    assert _CODEX_TOKEN_SEED in targets
    assert _CODEX_LOGIN_SEED not in targets  # api_key leaves the Codex login behind
    project_id = dc.canonical_project_id(project)
    assert _volumes(spec) == [
        dc.state_volume_mount("claude", project_id),
        dc.state_volume_mount("codex", project_id, "api_key"),
        dc.t3_state_volume_mount(project_id),
    ]
    assert ".codex/auth.json" not in _hooks(spec)
    assert ".claude/.credentials.json" not in _hooks(spec)


@pytest.mark.parametrize("auth", ["", 'auth = "visitor"\n'], ids=["missing", "recorded-visitor"])
def test_single_cli_spec_seeds_only_claude_as_before(issued, monkeypatch, request, auth):
    project, spec, _ = _multi_cli_project(
        issued,
        monkeypatch,
        request,
        _CLAUDE_ONLY + auth,
        env={"OPENAI_API_KEY": "SYNTHETIC_OPENAI"},
    )

    assert spec["name"] == "Booley Interactive (claude)"
    remote = spec["remoteEnv"]
    assert remote["BOOLEY_AGENT_CLIS"] == "claude=subscription"
    assert remote["BOOLEY_PRIMARY_AUTH"] == "subscription"
    assert "OPENAI_API_KEY" not in remote
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in remote
    assert _CODEX_LOGIN_SEED not in _targets(spec)
    assert _CLAUDE_CREDS_SEED not in _targets(spec)
    project_id = dc.canonical_project_id(project)
    assert _volumes(spec) == [
        dc.state_volume_mount("claude", project_id),
        dc.t3_state_volume_mount(project_id),
    ]
    assert ".codex" not in _hooks(spec)
    assert (
        spec["postStartCommand"] == f"{dc.git_identity_command()} && {dc.mcp_post_start_command()}"
    )


def test_init_path_refuses_a_forbidden_cli(issued, monkeypatch, request):
    project, _spec, _home = _multi_cli_project(issued, monkeypatch, request, _CLAUDE_ONLY)

    with pytest.raises(runtime_spec.RuntimeSpecError, match=r"codex is not in .*clis"):
        _init_path_spec(project, "codex")


@pytest.mark.parametrize(
    "previous",
    [
        pytest.param("/former-mount", id="former-mount"),
        pytest.param("/work", id="unusable-mount"),
        pytest.param(None, id="non-json"),
    ],
)
def test_reissue_ignores_previous_mount(issued, previous: str | None) -> None:
    project, _spec, path, _stamp = issued
    if previous is None:
        path.write_bytes(b"not json")
    else:
        spec = json.loads(path.read_text(encoding="utf-8"))
        spec["remoteEnv"]["BOOLEY_DIR"] = previous
        path.write_bytes(json.dumps(spec).encode("utf-8"))

    issue_project(project)

    assert json.loads(path.read_bytes())["remoteEnv"]["BOOLEY_DIR"] == "/booley"
    source = runtime_spec.authorized_project_data_source(project)
    assert not (source / ".runtime").exists()


def test_issuance_refuses_external_image_without_booley_mount_point(
    issued, docker: FakeDocker
) -> None:
    """An image built for an older Booley (and one the user manages) has no /booley."""
    project, _spec, path, _stamp = issued
    docker.images = dict.fromkeys(docker.images, sandbox_image("sha256:" + "c" * 64))
    docker.answer("run", "--rm", "--entrypoint=python3", stdout="absent")
    before = path.read_bytes()
    project_image.project_data_alias_capable.cache_clear()
    try:
        with pytest.raises(runtime_spec.RuntimeSpecError, match="booley init --seed") as caught:
            runtime_spec.preview_issuance(runtime_spec.IssuanceRequest(project, None))
    finally:
        project_image.project_data_alias_capable.cache_clear()

    assert "rebuild or pull" in str(caught.value)
    assert path.read_bytes() == before


_CLAUDE_SUBSCRIPTION = _CLAUDE_ONLY + '\n[agent.auth]\nclaude = "subscription"\n'
_CLAUDE_API_KEY = _CLAUDE_ONLY + '\n[agent.auth]\nclaude = "api_key"\n'


def _claude_volume(spec: dict) -> str:
    return next(raw for raw in spec["mounts"] if "type=volume" in raw)


def test_unset_to_explicit_subscription_reissue_keeps_the_login_volume(
    issued, monkeypatch, request
):
    project, _home = _multi_cli_host(issued, monkeypatch, request, _CLAUDE_ONLY)
    auto_spec, path, _ = issue_project(project, agent_app="claude")
    auto_volume = _claude_volume(auto_spec)

    _multi_cli_host(issued, monkeypatch, request, _CLAUDE_SUBSCRIPTION)
    subscription_spec, path, _ = issue_project(project, agent_app="claude")

    assert dc.spec_cli_policies(subscription_spec) == {"claude": "subscription"}
    assert _claude_volume(subscription_spec) == auto_volume
    runtime_spec.validate(project, subscription_spec, path)


def test_reissue_keeps_a_legacy_subscription_volume(issued, monkeypatch, request):
    project, _home = _multi_cli_host(issued, monkeypatch, request, _CLAUDE_SUBSCRIPTION)
    project_id = dc.canonical_project_id(project)
    legacy = dc.state_volume_mount("claude", project_id, "subscription", legacy=True)
    issue_project(project, agent_app="claude")

    # A spec issued before the volume was shared mounts the ``-subscription`` volume.
    def mount(volume: str) -> Callable[[dict], None]:
        def swap(spec: dict) -> None:
            spec["mounts"][spec["mounts"].index(_claude_volume(spec))] = volume

        return swap

    legacy_spec, path = reseal(project, mount(legacy))
    runtime_spec.validate(project, legacy_spec, path)

    for _refresh in range(2):  # the kept volume survives every later refresh
        spec = _multi_cli_project(issued, monkeypatch, request, _CLAUDE_SUBSCRIPTION)[1]
        assert _claude_volume(spec) == legacy
        refreshed, path, _ = issue_project(project, agent_app="claude")
        runtime_spec.validate(project, refreshed, path)

    foreign = legacy.replace(project_id, "foreign-project-id")
    foreign_spec, path = reseal(project, mount(foreign))
    with pytest.raises(runtime_spec.RuntimeSpecError, match="canonical Project"):
        runtime_spec.validate(project, foreign_spec, path)

    # Moving the CLI off ``subscription`` takes the policy's own volume.
    spec = _multi_cli_project(issued, monkeypatch, request, _CLAUDE_API_KEY)[1]
    assert _claude_volume(spec) == dc.state_volume_mount("claude", project_id, "api_key")


def _write_agent_toml(project: Path, request, extra: str = "") -> None:
    _set_toml(project, request, _CLAUDE_PROVIDER + extra)


@pytest.mark.parametrize("expected", [False, True], ids=["fresh", "expected"])
def test_issue_never_issues_the_previews_copy(
    issuable_project: Path, init_host: Path, request: pytest.FixtureRequest, expected: bool
) -> None:
    del init_host
    project = issuable_project
    ask = runtime_spec.IssuanceRequest(project, None)
    before = runtime_spec.preview_issuance(ask)
    _write_agent_toml(project, request, '[sandbox]\nmask_paths = ["secret"]\n')

    if expected:
        with pytest.raises(runtime_spec.RuntimeSpecError, match="inputs changed after"):
            runtime_spec.issue(ask, expected=before)
        assert not dc.devcontainer_path(project).exists()
        assert runtime_spec.stamp_is_absent(project)
        return
    outcome = runtime_spec.issue(ask)

    assert "target=/work/secret" in dc.devcontainer_path(project).read_text(encoding="utf-8")
    assert outcome.issuance.spec_sha256 != before.digest
    assert runtime_spec.preview_issuance(ask).issued == outcome.issuance


def test_preview_and_issue_return_the_mask_warning_and_print_nothing(
    issuable_project: Path,
    init_host: Path,
    request: pytest.FixtureRequest,
    capsys: pytest.CaptureFixture[str],
) -> None:
    del init_host
    _write_agent_toml(
        issuable_project, request, '[sandbox]\nmask_paths = ["ok/path", "../escape"]\n'
    )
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
    ask = runtime_spec.IssuanceRequest(licensed_project, None, agent_app=dc.APP_NONE)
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
    _, home = _multi_cli_host((project,), monkeypatch, request, toml, env=env)
    monkeypatch.setenv("TZ", "UTC")
    if skills:
        skill = home / ".agents" / "skills" / "custom" / "SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_bytes(b"fixture")
    cache = tmp_path / "pdk"
    cache.mkdir()
    root = cache if pdk else None

    ask = runtime_spec.IssuanceRequest(project, None, nangate_pdk_root=root)
    preview = runtime_spec.preview_issuance(ask)
    first = runtime_spec.issue(ask)
    assert preview.digest == first.issuance.spec_sha256
    document = dc.devcontainer_path(project)
    # What the preview shows is what `issue` writes.
    assert dc.render_devcontainer_json(preview.spec).encode("utf-8") == document.read_bytes()
    old_bytes = (document.read_bytes(), runtime_spec.stamp_path(project).read_bytes())
    document.unlink()
    runtime_spec.invalidate_project(str(project.resolve()))
    outcome = runtime_spec.issue(ask)

    assert (document.read_bytes(), runtime_spec.stamp_path(project).read_bytes()) == old_bytes
    assert outcome.issuance == first.issuance


def test_subscription_sandbox_never_reads_mounts_or_copies_host_login_or_claude_config(
    issued, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    from tests.harness.init_agent_support import credential_reads

    project, home = _multi_cli_host(issued, monkeypatch, request, _CLAUDE_AND_CODEX)
    claude_stored = auth_token.config_dir() / "claude-oauth-token"
    claude_stored.parent.mkdir(parents=True, exist_ok=True)
    claude_stored.write_bytes(b"SYNTHETIC_STORED_CLAUDE\n")
    (home / ".claude.json").write_bytes(json.dumps({"primaryApiKey": "SYNTHETIC"}).encode())

    with (
        credential_reads(home) as opened_home,
        credential_reads(claude_stored.parent) as opened_cfg,
    ):
        spec, spec_path, _ = issue_project(project, agent_app="claude")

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
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in spec["remoteEnv"]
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
    assert (
        f"io.booley.t3-policy-sha256={hashlib.sha256(policy_bytes).hexdigest()}" in spec["runArgs"]
    )
    runtime_spec.validate(project, spec, spec_path)

    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "SYNTHETIC_EXPORT")
    exp_spec, exp_path, _ = issue_project(project, agent_app="claude")
    assert forbidden_targets.isdisjoint(_targets(exp_spec))
    assert (
        exp_spec["remoteEnv"]["CLAUDE_CODE_OAUTH_TOKEN"] == "${localEnv:CLAUDE_CODE_OAUTH_TOKEN}"
    )
    runtime_spec.validate(project, exp_spec, exp_path)


def test_validate_rejects_mismatched_t3_policy_digest_label(
    issued, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    codex_only = '[agent]\nclis = ["codex"]\n'
    project, _ = _multi_cli_host(issued, monkeypatch, request, codex_only)
    on_spec, on_path, _ = issue_project(project, agent_app="codex")
    tampered = json.loads(json.dumps(on_spec))
    tampered["runArgs"] = [
        "io.booley.t3-policy-sha256=" + "0" * 64
        if arg.startswith("io.booley.t3-policy-sha256=")
        else arg
        for arg in tampered["runArgs"]
    ]
    new_digest = runtime_spec._spec_digest(tampered)
    tampered["runArgs"] = [
        f"booley.spec-digest={new_digest}" if arg.startswith("booley.spec-digest=") else arg
        for arg in tampered["runArgs"]
    ]
    on_path.write_text(dc.render_devcontainer_json(tampered), encoding="utf-8")
    stamp_file = runtime_spec.stamp_path(project)
    stamp_data = json.loads(stamp_file.read_text(encoding="utf-8"))
    stamp_data["spec_sha256"] = new_digest
    stamp_data["file_sha256"] = hashlib.sha256(on_path.read_bytes()).hexdigest()
    stamp_file.write_text(json.dumps(stamp_data), encoding="utf-8")
    assert _issued_t3_policy_file(on_spec).is_file()
    with pytest.raises(
        runtime_spec.RuntimeSpecError, match="T3 Code policy digest label has drifted"
    ):
        runtime_spec.validate(project, tampered, on_path)


def test_v6_persistence_reads_exclusively_via_project_store(issued) -> None:
    project, _spec, _path, stamp = issued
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
    issued, docker: FakeDocker, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    project1, _home = _multi_cli_host(issued, monkeypatch, request, _CLAUDE_ONLY)
    project2 = project1.parent / "project2"
    (project2 / ".booley").mkdir(parents=True)
    (project2 / ".booley" / "booley.toml").write_bytes(_CLAUDE_ONLY.encode("utf-8"))
    docker.images[project_image_name(project2)] = sandbox_image("sha256:image")

    spec1, _, _ = issue_project(project1, agent_app="claude")
    policy1 = _issued_t3_policy_file(spec1)
    assert policy1.parent == config_dir() / "t3code-policies"
    ino_before = policy1.stat().st_ino
    issue_project(project1, agent_app="claude")
    assert policy1.stat().st_ino == ino_before
    assert _issued_t3_policy_file(issue_project(project2, agent_app="claude")[0]) == policy1

    orphan = policy1.parent / ("f" * 64 + ".json")
    orphan.write_bytes(b"{}\n")
    _set_toml(project1, request, _CLAUDE_AND_CODEX)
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
            assert runtime_spec.stamp_is_absent(project1) and policy2.is_file()
        finally:
            policy1.parent.chmod(0o700)
    runtime_spec.invalidate_project(str(project1.resolve()))
    assert not policy2.exists()


def test_physical_disjointness_refuses_private_store_and_t3_policy_overlap(
    issued, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    project, spec, path, _stamp = issued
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
                runtime_spec.validate(project, spec, path)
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
    issued, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    project, _home = _multi_cli_host(issued, monkeypatch, request, _CLAUDE_ONLY)
    spec, path, stamp = issue_project(project, agent_app="claude")

    record = runtime_spec.validate_issued(project)
    assert isinstance(record, runtime_spec.IssuedSandboxSpec)
    assert record.issuance == stamp
    assert record.spec.env[sandbox_spec.SPEC_DIGEST_ENV] == stamp.spec_sha256
    assert record.spec.labels[sandbox_spec.SPEC_DIGEST_LABEL] == stamp.spec_sha256
    assert sandbox_spec.spec_digest(record.spec) == stamp.spec_sha256
    argv = session_argv.docker_run_argv_from_spec(record.spec, "booley-test-sandbox")
    assert f"{sandbox_spec.SPEC_DIGEST_ENV}={stamp.spec_sha256}" in argv

    # Legacy validate() and refusing .devcontainer/devcontainer.json remain intact.
    assert runtime_spec.validate(project, spec, path) == stamp
    assert spec["initializeCommand"][1:] == runtime_spec.initialize_command()[1:]
    assert spec["mounts"][-1] == runtime_spec.expected_devcontainer_mount(project)


def test_validate_issued_preserves_cli_order_and_rejects_drift(
    issued, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    non_alpha = '[agent]\nclis = ["codex", "claude"]\n'
    project, _home = _multi_cli_host(issued, monkeypatch, request, non_alpha)
    spec, _path, _stamp = issue_project(project, agent_app="codex")
    record = runtime_spec.validate_issued(project)
    assert list(record.spec.cli_policies) == ["codex", "claude"]

    stamp_file = runtime_spec.stamp_path(project)
    saved = stamp_file.read_bytes()
    # Digest mismatch is refused.
    rewrite_stamp(project, lambda d: d["sandbox_spec"].__setitem__("remote_user", "root"))
    with pytest.raises(runtime_spec.RuntimeSpecError, match="digest"):
        runtime_spec.validate_issued(project)

    # Unauthorized agent_app with empty cli_policies (resealed) is refused.
    stamp_file.write_bytes(saved)
    _set_toml(project, request, _CLAUDE_ONLY)
    doc = json.loads(saved.decode("utf-8"))
    raw_spec = doc["sandbox_spec"]
    raw_spec["agent_app"] = "codex"
    raw_spec["cli_policies"] = {}
    new_digest = sandbox_spec.spec_digest(sandbox_spec.SandboxSpec.from_dict(raw_spec))
    doc["spec_sha256"] = new_digest
    raw_spec["env"][sandbox_spec.SPEC_DIGEST_ENV] = new_digest
    raw_spec["labels"][sandbox_spec.SPEC_DIGEST_LABEL] = new_digest
    stamp_file.write_text(json.dumps(doc), encoding="utf-8")
    with pytest.raises(runtime_spec.RuntimeSpecError, match="not allowed by \\[agent\\] clis"):
        runtime_spec.validate_issued(project)

    # Invalid booley.toml [agent] raises ProjectConfigError before reading T3 policy file.
    stamp_file.write_bytes(saved)
    _issued_t3_policy_file(spec).unlink()
    _set_toml(project, request, '[agent]\nauth = "auto"\n')
    with pytest.raises(runtime_spec.ProjectConfigError, match="booley\\.toml \\[agent\\]"):
        runtime_spec.validate_issued(project)


def test_atomic_t3_policy_publication_0644_readable_by_container_agent(
    issued, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    project, _home = _multi_cli_host(issued, monkeypatch, request, _CLAUDE_ONLY)
    previous_umask = os.umask(0o077)
    try:
        spec, path, _stamp = issue_project(project, agent_app="claude")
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
                runtime_spec.validate(project, spec, path)
            with pytest.raises(runtime_spec.RuntimeSpecError, match="T3 Code policy"):
                runtime_spec.validate_issued(project)
        policy_file.chmod(0o644)
        assert runtime_spec.validate_issued(project).spec.image == spec["image"]


def test_orphan_t3_policy_pruning_validates_stamp_versions(
    issued, docker: FakeDocker, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    project1, _home = _multi_cli_host(issued, monkeypatch, request, _CLAUDE_ONLY)
    project2 = project1.parent / "project2"
    (project2 / ".booley").mkdir(parents=True)
    (project2 / ".booley" / "booley.toml").write_bytes(_CLAUDE_ONLY.encode("utf-8"))
    docker.images[project_image_name(project2)] = sandbox_image("sha256:image")

    spec1, _, _ = issue_project(project1, agent_app="claude")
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
    licensed_project: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    fake_docker_host(monkeypatch)
    toml = _VIVADO_TOML + _GATEWAY_TOML + '[sandbox]\nmemory = "4g"\n'
    project, _home = _multi_cli_host(
        (licensed_project,), monkeypatch, request, toml, env=_GATEWAY_ENV
    )
    _spec, _path, stamp = issue_project(project, agent_app="claude")

    record = runtime_spec.validate_issued(project)

    assert record.issuance == stamp
    assert record.spec.memory == "4g"
    assert "XILINXD_LICENSE_FILE" in record.spec.env
    assert "BOOLEY_GATEWAY_URL" in record.spec.forwarded_env_keys


def _mutate_core_or_limits(doc: dict[str, Any], case: str) -> None:
    raw_spec = doc["sandbox_spec"]
    if case == "remote-user":
        raw_spec["remote_user"] = "root"
    elif case == "bad-memory":
        raw_spec["memory"] = "not-a-limit"
    elif case == "bad-swap":
        raw_spec["memory"] = "4g"
        raw_spec["memory_swap"] = "2g"
    elif case == "lifecycle":
        raw_spec["post_start_command"] = "echo custom"
    elif case == "egress":
        raw_spec["egress"] = "unproxied"


@pytest.mark.parametrize(
    ("case", "error", "match"),
    [
        ("remote-user", runtime_spec.RuntimeSpecError, "core policy or hardening has drifted"),
        ("bad-memory", runtime_spec.RuntimeSpecError, "memory limit is invalid"),
        ("bad-swap", runtime_spec.RuntimeSpecError, "swap limit is invalid"),
        ("lifecycle", runtime_spec.RuntimeSpecError, "lifecycle command differs"),
        ("egress", runtime_spec.EgressDriftError, "egress mode"),
    ],
)
def test_validate_issued_rejects_drifted_core_limits_and_egress(
    issued, case: str, error: type[Exception], match: str
) -> None:
    project, _spec, _path, _stamp = issued
    _reseal_v6_stamp(project, lambda doc: _mutate_core_or_limits(doc, case))

    with pytest.raises(error, match=match):
        runtime_spec.validate_issued(project)


def _mutate_mounts_or_env(doc: dict[str, Any], case: str) -> None:
    raw_spec = doc["sandbox_spec"]
    binds: list[dict[str, Any]] = raw_spec["bind_mounts"]
    if case == "forbidden-char":
        binds.insert(1, {"source": "/tmp/src", "target": "/work,bad", "readonly": True})
    elif case == "relative-target":
        binds.insert(1, {"source": "/tmp/src", "target": "relative/path", "readonly": True})
    elif case == "drifted-workspace":
        binds[0]["source"] = "/other/workspace"
    elif case == "duplicate-target":
        binds.insert(1, dict(binds[0]))
    elif case == "unauthorized-vivado":
        binds.insert(
            1, {"source": "/opt/Xilinx", "target": runtime_spec.CONTAINER_TARGET, "readonly": True}
        )
    elif case == "host-mcp":
        raw_spec["env"]["BOOLEY_HOST_MCP_URL"] = "http://127.0.0.1:9999"
    elif case == "invalid-tz":
        raw_spec["env"]["TZ"] = "Not/A_Real_Zone"
    elif case == "extra-env":
        raw_spec["env"]["UNEXPECTED_VAR"] = "1"
    elif case == "disallowed-forwarded":
        raw_spec["forwarded_env_keys"] = [*raw_spec["forwarded_env_keys"], "OPENAI_API_KEY"]
    elif case == "drifted-labels":
        raw_spec["labels"]["com.example.extra"] = "1"


@pytest.mark.parametrize(
    ("case", "match"),
    [
        ("forbidden-char", "forbidden characters"),
        ("relative-target", "must be absolute"),
        ("drifted-workspace", r"workspace or \.devcontainer bind has drifted"),
        ("duplicate-target", "duplicate mount target"),
        ("unauthorized-vivado", "Vivado without host authorization"),
        ("host-mcp", "Host MCP environment is forbidden"),
        ("invalid-tz", "IANA zone name"),
        ("extra-env", "environment has drifted"),
        ("disallowed-forwarded", "disallowed environment keys"),
        ("drifted-labels", "labels differ from host authority"),
    ],
)
def test_validate_issued_rejects_drifted_typed_mounts_env_and_labels(
    issued, case: str, match: str
) -> None:
    project, _spec, _path, _stamp = issued
    _reseal_v6_stamp(project, lambda doc: _mutate_mounts_or_env(doc, case))

    with pytest.raises(runtime_spec.RuntimeSpecError, match=match):
        runtime_spec.validate_issued(project)


def test_validate_issued_rejects_gateway_cli_and_policy_mount_drift(
    issued, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    project, _home = _multi_cli_host(issued, monkeypatch, request, _GATEWAY_TOML, env=_GATEWAY_ENV)
    issue_project(project, agent_app="claude")
    stamp_file = runtime_spec.stamp_path(project)
    saved = stamp_file.read_bytes()

    _reseal_v6_stamp(
        project,
        lambda doc: doc["sandbox_spec"].__setitem__(
            "forwarded_env_keys",
            [k for k in doc["sandbox_spec"]["forwarded_env_keys"] if k != "BOOLEY_GATEWAY_URL"],
        ),
    )
    with pytest.raises(runtime_spec.RuntimeSpecError, match="gateway environment has drifted"):
        runtime_spec.validate_issued(project)

    stamp_file.write_bytes(saved)
    _set_toml(project, request, _CLAUDE_ONLY)
    with pytest.raises(runtime_spec.RuntimeSpecError, match=r"differ from \[agent\] clis"):
        runtime_spec.validate_issued(project)

    issue_project(project, agent_app=dc.APP_NONE)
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


def test_validate_issued_and_reissue_handle_corrupt_records_symlinks_and_alias_loss(
    issued, alias_probe
) -> None:
    project, spec, path, _stamp = issued
    stamp_file = runtime_spec.stamp_path(project)

    # Corrupt sandbox_spec payload in stored v6 record raises IssuanceUnavailableError.
    rewrite_stamp(project, lambda doc: doc.__setitem__("sandbox_spec", {"image": 123}))
    with pytest.raises(runtime_spec.IssuanceUnavailableError, match="SandboxSpec is invalid"):
        runtime_spec.validate_issued(project)

    # Corrupt prior stamp JSON is ignored when snapshotting for a fresh reissue.
    stamp_file.write_bytes(b"{not-json")
    alias_probe("canonical-alias")
    reissued_spec, _reissued_path, _reissued_stamp = issue_project(project)
    assert runtime_spec.validate_issued(project).spec.image == reissued_spec["image"]

    # Corrupt devcontainer.json raises RuntimeSpecError on legacy authenticate().
    saved_dc = path.read_bytes()
    path.write_bytes(b"{not-json")
    with pytest.raises(runtime_spec.RuntimeSpecError, match="cannot read generated Sandbox spec"):
        runtime_spec.authenticate(project, spec, path)
    path.write_bytes(saved_dc)

    # Image losing canonical alias capability refuses validate_issued.
    alias_probe("directory")
    with pytest.raises(runtime_spec.RuntimeSpecError, match="canonical Booley Directory alias"):
        runtime_spec.validate_issued(project)

    alias_probe("canonical-alias")
    if os.name != "nt":
        writable = project / ".booley" / "dc-real"
        (project / ".devcontainer").rename(writable)
        (project / ".devcontainer").symlink_to(writable, target_is_directory=True)
        try:
            with pytest.raises(
                runtime_spec.RuntimeSpecError, match=r"cannot protect \.devcontainer"
            ):
                runtime_spec.validate_issued(project)
        finally:
            (project / ".devcontainer").unlink()
            writable.rename(project / ".devcontainer")


def test_t3_policy_artifact_and_pruning_reject_invalid_inputs(
    issued, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    project, _home = _multi_cli_host(issued, monkeypatch, request, _CLAUDE_ONLY)
    with pytest.raises(runtime_spec.RuntimeSpecError, match="64-hex SHA-256"):
        runtime_spec.t3_policy_file("not-a-digest")

    spec, _path, _stamp = issue_project(project, agent_app="claude")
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
