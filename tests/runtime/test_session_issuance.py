"""Universal host-issued Sandbox specification tests."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sys
import sysconfig
import threading
import zoneinfo
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from tests import eda_grant_support
from tests.conftest import symlink_or_skip
from tests.devcontainer_spec_support import build_spec
from tests.docker_host_support import fake_docker_host
from tests.fake_docker_executable import FakeDocker, install_fake_docker
from tests.session_issuance_support import (
    SANDBOX_IMAGE_ID,
    damaged,
    fixed,
    install_trusted_validator,
    issue_built,
    plain_builder,
    sandbox_image,
)
from tests.subprocess_budget import run_bounded_child
from tests.time_budget import hang_guard_s

from booley.audit.diagnostic_results import Severity
from booley.config.host_config import host_config_path
from booley.config.sandbox import project_image_name
from booley.core import booley_dir_pin
from booley.core.file_hash import file_sha256
from booley.core.user_paths import config_dir
from booley.eda.provisioning import authority
from booley.eda.provisioning import session_requirements as eda_requirements
from booley.eda.provisioning.licensing import flexnet_docker
from booley.eda.provisioning.policies.vivado import CONTAINER_TARGET, POLICY_REVISION, wrapper_path
from booley.harness import booley, eda_grants
from booley.runtime import (
    auth_token,
    image_lifecycle,
    inspection,
    issuance_invalidation,
    project_image,
    session_refresh,
    session_runtime,
)
from booley.runtime import devcontainer as dc
from booley.runtime import host_docker as idk
from booley.runtime import session_issuance as runtime_spec
from booley.runtime.booley_dir import reset_cache
from booley.runtime.platform_paths import docker_mount_path
from booley.runtime.sandbox_apply import Attachment

# Issuance fixtures replace PATH with a synthetic launcher directory.
_HOST_PATH = os.environ.get("PATH", os.defpath)
_HOST_GIT = shutil.which("git", path=_HOST_PATH)


@pytest.fixture
def docker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeDocker:
    """A Docker host holding the Sandbox Image the issuance tests pin, and no keeper."""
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


def _inputs_builder(project: Path) -> runtime_spec.SpecBuilder:
    """Return a builder that forwards the inputs' environment, egress and EDA mounts."""

    def build(inputs: runtime_spec.SessionSpecInputs) -> dict:
        return build_spec(
            dc.APP_NONE,
            mcp_start_command=dc.mcp_post_start_command(),
            fixed_container_env=dict(inputs.fixed_container_environment),
            egress=inputs.egress,
            trusted_eda_mounts=inputs.trusted_eda_mounts,
            protected_devcontainer_source=str(project / ".devcontainer"),
        )

    return build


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


def test_licensed_preview_hands_the_builder_its_inputs_and_writes_nothing(
    licensed_project: Path,
) -> None:
    project = licensed_project
    lock = authority.state_dir() / "authority.lock"
    lock.unlink(missing_ok=True)
    before = authority.state_path().read_bytes()
    build = _inputs_builder(project)
    seen: list[runtime_spec.SessionSpecInputs] = []

    prepared = runtime_spec.preview(project, lambda inputs: seen.append(inputs) or build(inputs))

    assert seen == [prepared.inputs]
    assert prepared.spec["image"] == "sha256:image"
    assert dict(prepared.inputs.fixed_container_environment)["XILINXD_LICENSE_FILE"] == (
        "27000@booley-license-xilinx"
    )
    assert prepared.inputs.license_profile_name == "site"
    assert not dc.devcontainer_path(project).exists()
    assert authority.state_path().read_bytes() == before
    assert not lock.exists()


def test_issue_prepared_refuses_prospective_issuance_that_differs_from_current(
    issued_preview, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stamp prepared under another policy revision is refused with the difference named."""
    project, prepared, _path, _stamp = issued_preview
    stale = replace(
        prepared,
        prospective_issuance=replace(
            prepared.prospective_issuance,
            policy_revision=prepared.prospective_issuance.policy_revision + 1,
        ),
    )

    with pytest.raises(runtime_spec.RuntimeSpecError, match="Sandbox policy changed") as caught:
        runtime_spec.issue_prepared(project, stale)

    assert "policy_revision" in str(caught.value)


def _set_host_egress(mode: str) -> None:
    """Write host ``[sandbox] egress`` into the test's isolated config dir."""
    path = host_config_path()
    for directory in (path.parent.parent, path.parent):
        # Private like the issuance stamp store that later shares this root.
        directory.mkdir(mode=0o700, exist_ok=True)
    path.write_text(f'[sandbox]\negress = "{mode}"\n', encoding="utf-8")


def test_issue_prepared_rejects_authority_drift_before_persisting(
    licensed_project: Path, docker: FakeDocker
) -> None:
    project = licensed_project
    prepared = runtime_spec.preview(project, _inputs_builder(project))
    eda_grant_support.revoke_grant(project, "vivado")
    other = eda_grant_support.register_license("other")
    eda_grant_support.add_grant(project, "vivado", license_profile=other.name)
    docker.forget_calls()

    with pytest.raises(runtime_spec.RuntimeSpecError, match="authority changed") as caught:
        runtime_spec.issue_prepared(project, prepared)

    assert "license_profile_name site -> other" in str(caught.value)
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
    keeper = runtime_spec.keeper_image(project)
    reissue = failure != "first-issue"
    if reissue:
        _, _, previous = issue_built(project, plain_builder(project))
        before = path.read_bytes(), stamp.read_bytes()
        docker.images[dc.SANDBOX_IMAGE] = sandbox_image("sha256:new")
    prepared = runtime_spec.preview(project, plain_builder(project))
    if reissue:
        # Fails after the new file replaced the old one: the spec before the keeper
        # retag, or the stamp after it.
        _fail_directory_sync(monkeypatch, (path if failure == "spec-sync" else stamp).parent)
    else:
        docker.answer("image", "tag", prepared.spec["image"], code=1, stderr="disk full")
    docker.forget_calls()

    with pytest.raises((OSError, runtime_spec.RuntimeSpecError), match="disk full"):
        runtime_spec.issue_prepared(project, prepared)

    if reissue:
        assert (path.read_bytes(), stamp.read_bytes()) == before
        retagged = ["image", "tag", "sha256:new", keeper] in docker.calls
        assert retagged == (failure == "stamp-sync")
        assert docker.images[keeper]["Id"] == previous.image_id
    else:
        assert not path.exists()
        assert runtime_spec.stamp_is_absent(project)
        assert docker.removals() == [["image", "rm", "--no-prune", keeper]]


def test_issue_fails_before_writing_when_keeper_state_cannot_be_inspected(
    issuable_project: Path, docker: FakeDocker
) -> None:
    project = issuable_project
    prepared = runtime_spec.preview(project, plain_builder(project))
    keeper = runtime_spec.keeper_image(project)
    docker.answer("image", "inspect", keeper, code=1, stderr="Cannot connect to the Docker daemon")

    with pytest.raises(runtime_spec.RuntimeSpecError, match="cannot snapshot"):
        runtime_spec.issue_prepared(project, prepared)

    assert not dc.devcontainer_path(project).exists()


def test_builder_issuance_serializes_with_concurrent_grant_revoke(
    licensed_project: Path, docker: FakeDocker
) -> None:
    project = licensed_project
    prepared = runtime_spec.preview(project, _inputs_builder(project))
    docker.pause_after("image", "tag")  # the keeper retag, inside the authority lease
    revoke_done = threading.Event()
    stamps: list[runtime_spec.Issuance] = []
    errors: list[BaseException] = []

    def run_issue() -> None:
        try:
            stamps.append(runtime_spec.issue_prepared(project, prepared))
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


@pytest.fixture
def issued_preview(tmp_path: Path, issuable_project: Path):
    project = issuable_project
    host_skill = tmp_path / "host-skills" / "example-skill"
    host_skill.mkdir(parents=True)
    (host_skill / "SKILL.md").write_text("# Example skill\n", encoding="utf-8")

    def build(_inputs: runtime_spec.SessionSpecInputs) -> dict:
        return build_spec(
            dc.APP_NONE,
            mcp_start_command=dc.mcp_post_start_command(),
            host_skills=(("example-skill", docker_mount_path(host_skill)),),
            protected_devcontainer_source=str(project / ".devcontainer"),
        )

    prepared, path, stamp = issue_built(project, build)
    return project, prepared, path, stamp


@pytest.fixture
def issued(issued_preview):
    project, prepared, path, stamp = issued_preview
    return project, prepared.spec, path, stamp


def test_issuance_refuses_a_symlinked_devcontainer_spec(issued_preview, tmp_path: Path) -> None:
    project, prepared, path, _stamp = issued_preview
    destination = tmp_path / "outside-devcontainer.json"
    destination.write_bytes(b"{}\n")
    path.unlink()
    symlink_or_skip(path, destination)
    planted_target = path.readlink()

    with pytest.raises(runtime_spec.RuntimeSpecError, match="symlinked"):
        runtime_spec.issue_prepared(project, prepared)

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
    prepared, path, _stamp = issue_built(project, plain_builder(project, egress=spec_mode))
    _set_host_egress(host_mode)
    with pytest.raises(runtime_spec.EgressDriftError, match=f"egress = '{host_mode}'"):
        runtime_spec.validate(project, prepared.spec, path)


@pytest.mark.parametrize(
    "options",
    [
        pytest.param({"egress": "unproxied"}, id="unproxied"),
        pytest.param(
            {"local_timezone": "Asia/Tbilisi"},
            id="iana-timezone",
            marks=pytest.mark.skipif(
                "Asia/Tbilisi" not in zoneinfo.available_timezones(),
                reason="needs the IANA zone database (Windows has none without tzdata)",
            ),
        ),
    ],
)
def test_spec_issues_and_validates(issuable_project: Path, options: dict[str, str]) -> None:
    project = issuable_project
    if "egress" in options:
        _set_host_egress(options["egress"])
    prepared, path, stamp = issue_built(project, plain_builder(project, **options))

    if "local_timezone" in options:
        assert prepared.spec["containerEnv"]["TZ"] == options["local_timezone"]
    assert runtime_spec.validate(project, prepared.spec, path) == stamp


def test_policy_switch_is_cured_by_reissuing_in_host_mode(issued) -> None:
    project, spec, path, _stamp = issued
    _set_host_egress("unproxied")
    with pytest.raises(runtime_spec.EgressDriftError):
        runtime_spec.validate(project, spec, path)

    prepared = runtime_spec.preview(project, _inputs_builder(project))
    with pytest.raises(runtime_spec.RuntimeSpecError, match="differs from the prepared"):
        runtime_spec.inspect_prepared(project, prepared)
    runtime_spec.issue_prepared(project, prepared)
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


def _rewrite_stamp(project: Path, mutate) -> None:
    """Rewrite the persisted stamp document in place, keeping its private mode."""
    path = runtime_spec.stamp_path(project)
    document = json.loads(path.read_text(encoding="utf-8"))
    mutate(document)
    path.write_text(json.dumps(document), encoding="utf-8")
    path.chmod(0o600)


def _move_stamp_to_legacy_location(project: Path) -> None:
    """Move the stamp to where releases before 0.3.0 kept it."""
    identity = hashlib.sha256(str(project.resolve()).encode()).hexdigest()
    legacy = config_dir() / "eda" / "session-specs" / f"{identity}.json"
    legacy.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    runtime_spec.stamp_path(project).replace(legacy)


def _issue_with_retired_mcp_variable(project: Path) -> None:
    """Re-issue the Sandbox as a Booley that set only the retired MCP variable (issue 4547)."""
    path = dc.devcontainer_path(project)
    spec = json.loads(path.read_text(encoding="utf-8"))
    spec["remoteEnv"].pop("BOOLEY_MCP_DEVELOPER_AGENT", None)
    spec["remoteEnv"]["BOOLEY_MCP_MODE"] = "interactive"
    # private: no public entry point seals a spec that current Booley refuses.
    digest = runtime_spec._spec_digest(spec)
    run_args = spec["runArgs"]
    old = next(arg for arg in run_args if arg.startswith("booley.spec-digest="))
    run_args[run_args.index(old)] = f"booley.spec-digest={digest}"
    written = dc.write_devcontainer(project, spec)

    def restamp(document: dict) -> None:
        document["spec_sha256"] = digest
        document["file_sha256"] = file_sha256(written)

    _rewrite_stamp(project, restamp)


@pytest.mark.parametrize(
    ("damage", "fix", "detail"),
    [
        pytest.param(
            lambda project: _rewrite_stamp(project, lambda doc: doc.__setitem__("version", 4)),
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
            lambda project: _rewrite_stamp(project, lambda doc: doc.pop("project_data_layout")),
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
    ],
)
def test_doctor_names_repair_for_rejected_issuance(
    issued, monkeypatch, request, damage, fix, detail
) -> None:
    """Doctor FAILs a rejected pre-0.3.0 issuance and names the repair that applies."""
    project, _spec, _path, _stamp = issued
    monkeypatch.setattr(session_runtime, "sandbox_attachment", lambda _root: Attachment.HEADLESS)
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
    assert detail is None or detail in failures[0].message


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


_CONFIG_REMEDY = "fix {toml}, then start the Sandbox again"
_INIT_REMEDY = "on the host run `booley init`, then use Dev Containers: Rebuild Container"


@pytest.mark.parametrize("entry", ["up", "prepare"])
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
        pytest.param(
            _write_host_egress,
            "fix {config} on the host, then start the Sandbox again",
            id="invalid-host-config",
        ),
    ],
)
def test_spec_refusal_names_the_repair_for_its_cause(
    issued, monkeypatch, request, entry, damage, tail
) -> None:
    """A Project config error says to fix the file; drift keeps its refresh remedy."""
    project, _spec, path, _stamp = issued
    damage(project, path)
    reset_cache()
    request.addfinalizer(reset_cache)
    toml = project / ".booley" / "booley.toml"
    with pytest.raises(session_runtime.SessionError) as raised:
        getattr(session_runtime, entry)(project)
    message = str(raised.value)
    if tail is not None:
        assert message.endswith("; " + tail.format(toml=toml.resolve(), config=host_config_path()))
        assert "session refresh" not in message
        assert "Rebuild Container" not in message
        assert "session down" not in message
        if damage is _write_host_egress:
            assert "sandbox.egress" in message
    elif entry == "prepare":
        assert message.endswith("; " + _INIT_REMEDY)
    else:
        assert message.endswith(
            f"in VS Code, {_INIT_REMEDY}; headless, run `booley session refresh` on the host"
        )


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


@pytest.mark.usefixtures("fake_sandbox_attachment")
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
def test_inspect_prepared(issued_preview, case: str) -> None:
    project, prepared, path, stamp = issued_preview
    if case == "accept":
        assert runtime_spec.inspect_prepared(project, prepared) == stamp
        return
    match = "missing"
    if case == "other-spec":
        prepared = damaged(prepared, lambda spec: spec.update(name="changed desired spec"))
        match = "prepared specification"
    else:
        path.unlink()

    with pytest.raises(runtime_spec.RuntimeSpecError, match=match):
        runtime_spec.inspect_prepared(project, prepared)

    assert path.exists() is (case == "other-spec")


@pytest.mark.parametrize(
    ("registrar", "accepted"),
    [
        pytest.param("python -m booley.harness.incontainer_register", True, id="current"),
        pytest.param("python -m booley.runtime.incontainer_register", False, id="legacy"),
    ],
)
def test_issued_spec_accepts_only_the_harness_registrar(
    issuable_project: Path, registrar: str, accepted: bool
) -> None:
    """Issue-time preview and `validate()` of an on-disk spec share one lifecycle check.

    Both run `_validate_generated_spec` -> `_validate_lifecycle`, so the refusal at
    issuance is the one a stale issued spec naming the retired Runtime module meets.
    """
    project = issuable_project

    def issue():
        return issue_built(
            project,
            lambda _inputs: build_spec(
                dc.APP_NONE,
                mcp_start_command=registrar,
                protected_devcontainer_source=str(project / ".devcontainer"),
            ),
        )

    if not accepted:
        with pytest.raises(
            runtime_spec.RuntimeSpecError, match="differs from fixed Booley policy"
        ):
            issue()
        return
    prepared, path, stamp = issue()
    assert runtime_spec.validate(project, prepared.spec, path) == stamp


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


@pytest.mark.parametrize(
    ("field", "match"),
    [("project_root", "different Project"), ("keeper_image", "keeper differs from this Project")],
    ids=["project_root", "keeper_image"],
)
def test_recovery_snapshot_rejects_a_foreign_stamp(issued, field: str, match: str) -> None:
    project, _spec, _path, _stamp = issued
    foreign = {
        # Absolute on every host: a stamp with a relative root is rejected as corrupt.
        "project_root": str(project.parent / "other"),
        "keeper_image": "booley-issued-" + "0" * 64 + ":session",
    }[field]
    _rewrite_stamp(project, lambda document: document.__setitem__(field, foreign))

    with pytest.raises(runtime_spec.RuntimeSpecError, match=match):
        runtime_spec.load_issued_snapshot(project)


@pytest.mark.usefixtures("fake_sandbox_attachment")
def test_no_eda_issuance_and_validation_never_open_authority_store(
    issuable_project: Path, docker: FakeDocker, request: pytest.FixtureRequest
) -> None:
    reset_cache()
    request.addfinalizer(reset_cache)
    project = issuable_project
    registry = _corrupt_authority_store()  # opening the store raises
    registry.chmod(0o400)

    prepared, path, stamp = issue_built(project, plain_builder(project))

    assert runtime_spec.validate(project, prepared.spec, path) == stamp
    docker.networks[dc.EGRESS_NETWORK] = {}
    authority.state_dir().chmod(0o500)
    try:
        assert session_runtime.up(project).startswith("booley-session-")
    finally:
        authority.state_dir().chmod(0o700)
    assert registry.read_bytes() == b"not valid authority JSON"
    assert not (authority.state_dir() / "authority.lock").exists()


def test_runtime_spec_rejects_non_mapping_container_environment(issuable_project: Path) -> None:
    project = issuable_project
    prepared = runtime_spec.preview(project, plain_builder(project))
    stale = damaged(prepared, lambda spec: spec.update(containerEnv=[]))

    with pytest.raises(
        runtime_spec.RuntimeSpecError, match="environment sections must be objects"
    ):
        runtime_spec.issue_prepared(project, stale)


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
    _enable_vivado(project, "image")
    build = plain_builder(project)
    prepared = runtime_spec.preview(project, build)
    _enable_vivado(project, provisioning)
    if provisioning == "host":
        refusal = "has no exact vivado grant"  # an image-provisioned Flow needs none
    else:
        _corrupt_authority_store()
        refusal = "EDA authority"

    with pytest.raises(runtime_spec.RuntimeSpecError, match=refusal):
        runtime_spec.issue_prepared(project, prepared)
    with pytest.raises(runtime_spec.RuntimeSpecError, match=refusal):
        runtime_spec.preview(project, build)
    assert not dc.devcontainer_path(project).exists()


def test_requested_license_requires_issued_profile_identity(issuable_project: Path) -> None:
    project = issuable_project
    profile = eda_grant_support.register_license("site")
    eda_grant_support.add_grant(project, "vivado", license_profile=profile.name)

    assert runtime_spec.requested_license(project, expected_name="site") == profile
    with pytest.raises(runtime_spec.RuntimeSpecError, match="differs from the issued Sandbox"):
        runtime_spec.requested_license(project, expected_name="other")


def _run_operation(
    operation: str, project: Path, prepared: runtime_spec.PreparedSessionSpec, path: Path
) -> runtime_spec.Issuance:
    """Run the issue-time or validate-time path over one issued, prepared spec."""
    if operation == "issue":
        return runtime_spec.issue_prepared(project, prepared)
    return runtime_spec.validate(project, prepared.spec, path)


@pytest.mark.parametrize("operation", ["issue", "validate"])
def test_issuance_paths_reject_any_missing_generated_bind_source(
    issued_preview, tmp_path: Path, operation: str
) -> None:
    project, prepared, path, _stamp = issued_preview
    host_skill = tmp_path / "host-skills" / "example-skill"
    (host_skill / "SKILL.md").unlink()
    host_skill.rmdir()

    with pytest.raises(runtime_spec.RuntimeSpecError) as caught:
        _run_operation(operation, project, prepared, path)

    message = str(caught.value)
    assert "generated bind source" in message
    assert docker_mount_path(host_skill) in message
    assert f"{dc.HOST_SKILLS_SIDECAR}/example-skill" in message
    assert "missing" in message


@pytest.mark.parametrize("missing", ["source", "target"])
def test_issue_rejects_a_bind_without_source_or_target(
    issued_preview, tmp_path: Path, missing: str
) -> None:
    project, prepared, _path, _stamp = issued_preview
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
    stale = damaged(prepared, lambda spec: spec["mounts"].insert(0, mount))

    with pytest.raises(runtime_spec.RuntimeSpecError, match=re.escape(refusal)):
        runtime_spec.issue_prepared(project, stale)


@pytest.mark.parametrize("operation", ["issue", "validate"])
def test_missing_project_data_bind_names_source_and_target(issued_preview, operation: str) -> None:
    project, prepared, path, _stamp = issued_preview
    source = project / ".booley"
    source.rmdir()

    with pytest.raises(runtime_spec.RuntimeSpecError) as caught:
        _run_operation(operation, project, prepared, path)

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
    prepared, path, _stamp = issue_built(project, _inputs_builder(project))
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
        _run_operation(operation, project, prepared, path)

    message = str(caught.value)
    assert "unavailable" in message
    if operation == "validate":
        # Only validation decorates the lease failure with its bind context.
        assert vivado_source in message
        assert CONTAINER_TARGET in message
    else:
        # `issue_prepared` reports the lease failure unchanged, before persisting anything.
        assert str(vivado_root) in message
        assert isinstance(caught.value.__cause__, eda_requirements.SessionRequirementsError)
        assert path.read_bytes() == issued_bytes


def test_validate_rejects_missing_issued_image_keeper(issued, docker: FakeDocker) -> None:
    project, spec, path, stamp = issued

    del docker.images[stamp.keeper_image]
    with pytest.raises(runtime_spec.RuntimeSpecError, match="keeper is missing"):
        runtime_spec.validate(project, spec, path)


@pytest.mark.parametrize("case", ["moves", "docker-failure", "unverifiable"])
def test_reissue_moves_the_keeper_only_once_verified(
    issued, docker: FakeDocker, case: str
) -> None:
    project, _spec, _path, stamp = issued
    docker.images[dc.SANDBOX_IMAGE] = sandbox_image("sha256:new")
    prepared = runtime_spec.preview(project, plain_builder(project))
    keeper = stamp.keeper_image
    retag = ["image", "tag", "sha256:new", keeper]

    if case == "moves":
        runtime_spec.issue_prepared(project, prepared)

        assert docker.images[keeper]["Id"] == "sha256:new"
        assert retag in docker.calls
        return
    # The last answer is the rollback's check that the old keeper is back.
    restored = (0, '"sha256:image"\n', "")
    if case == "docker-failure":
        answers = [(1, "", "Cannot connect to the Docker daemon"), restored]
        match = rf"keeper {re.escape(keeper)}: .*Cannot connect"
    else:
        answers = [(1, "", "Error: No such image"), (0, '"sha256:other"\n', ""), restored]
        match = "keeper could not be verified"
    docker.answer_in_turn("image", "inspect", keeper, answers=answers)

    with pytest.raises(runtime_spec.RuntimeSpecError, match=match):
        runtime_spec.issue_prepared(project, prepared)

    # A keeper that could not be read is not retagged to the new bytes.
    assert (retag in docker.calls) == (case == "unverifiable")


def _drift_image_digest(_project: Path, _stamp: runtime_spec.Issuance, docker: FakeDocker) -> None:
    docker.images["sha256:image"] = "sha256:other"


def _fail_keeper_lookup(_project: Path, stamp: runtime_spec.Issuance, docker: FakeDocker) -> None:
    error = "Cannot connect to the Docker daemon"
    docker.answer("image", "inspect", stamp.keeper_image, code=1, stderr=error)


def _name_foreign_keeper(
    project: Path, _stamp: runtime_spec.Issuance, _docker: FakeDocker
) -> None:
    foreign = "booley-issued-" + "0" * 64 + ":session"
    _rewrite_stamp(project, lambda document: document.update(keeper_image=foreign))


def _move_keeper(_project: Path, stamp: runtime_spec.Issuance, docker: FakeDocker) -> None:
    docker.images[stamp.keeper_image] = "sha256:other"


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
    (project / ".booley").symlink_to(replacement, target_is_directory=True)  # unpinned


def _uncanonical_source(project: Path, _stamp: runtime_spec.Issuance, _docker: FakeDocker) -> None:
    (project / "existing").mkdir()
    source = str(project / "existing" / ".." / ".booley")
    _rewrite_stamp(project, lambda document: document.update(project_data_source=source))


def _external_alias(project: Path, _stamp: runtime_spec.Issuance, _docker: FakeDocker) -> None:
    external = project.parent / "external"
    external.mkdir()
    _rewrite_stamp(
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
            _fail_keeper_lookup,
            r"cannot inspect issued Sandbox Image keeper .*Cannot connect",
            id="keeper-docker-failure",
        ),
        pytest.param(
            _name_foreign_keeper, "keeper differs from this Project", id="foreign-keeper"
        ),
        pytest.param(_move_keeper, "keeper points at different bytes", id="keeper-bytes"),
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
        pytest.param(
            _external_alias, "requires checkout-local Booley Directory", id="alias-external"
        ),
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
    ],
)
def test_dangerous_full_spec_drift_is_rejected_before_issuance(
    issued_preview, mutate, match: str
) -> None:
    project, prepared, _path, _stamp = issued_preview

    with pytest.raises(runtime_spec.RuntimeSpecError, match=match):
        runtime_spec.issue_prepared(project, damaged(prepared, mutate))


@pytest.mark.parametrize(
    "limits",
    [
        pytest.param(("--memory", "8g"), id="memory"),
        pytest.param(("--memory", "8g", "--memory-swap", "10g"), id="larger-swap"),
        pytest.param(("--memory", "8g", "--memory-swap", "8g"), id="equal-swap"),
    ],
)
def test_issue_accepts_memory_limits(issued_preview, limits: tuple[str, ...]) -> None:
    """Specs issued before the swap limit existed and specs with it both issue."""
    project, prepared, _path, _stamp = issued_preview
    limited = damaged(prepared, _add_run_args(*limits))

    assert runtime_spec.issue_prepared(project, limited).spec_sha256 == limited.digest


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

    _prepared, _path, stamp = issue_built(project, plain_builder(project))

    assert stamp.installation is None
    assert runtime_spec.requested_license(project) is None


@pytest.mark.parametrize("egress", ["proxy", "unproxied"])
def test_licensed_seal_gives_vscode_and_headless_the_same_networks_and_labels(
    licensed_project: Path, docker: FakeDocker, egress: str
) -> None:
    project = licensed_project
    if egress == "unproxied":
        _set_host_egress("unproxied")
    prepared = runtime_spec.preview(project, _inputs_builder(project))
    spec = prepared.spec
    shared = dc.UNPROXIED_NETWORK if egress == "unproxied" else dc.EGRESS_NETWORK
    private = flexnet_docker.resources_for_session(str(project.resolve())).private_network

    def flag_values(argv: list[str], flag: str) -> set[str]:
        return {argv[index + 1] for index, item in enumerate(argv) if item == flag}

    headless = session_runtime.docker_run_argv(spec, project, "session")
    assert flag_values(spec["runArgs"], "--network") == {shared, private}
    assert flag_values(headless, "--network") == {shared, private}

    stamp = runtime_spec.issue_prepared(project, prepared)

    assert set(runtime_spec.labels(stamp)) <= flag_values(spec["runArgs"], "--label")
    docker.images[flexnet_docker.RELAY_IMAGE] = "sha256:" + "b" * 64
    with pytest.raises(runtime_spec.RuntimeSpecError, match="relay image has drifted"):
        runtime_spec.validate(project, spec, dc.devcontainer_path(project))


def test_issue_rejects_mutable_image_reference(issued_preview) -> None:
    project, prepared, _path, _stamp = issued_preview

    def use_mutable_tag(spec: dict) -> None:
        spec["image"] = dc.SANDBOX_IMAGE
        spec["containerEnv"]["BOOLEY_SANDBOX_IMAGE_ID"] = dc.SANDBOX_IMAGE

    stale = damaged(prepared, use_mutable_tag, image=dc.SANDBOX_IMAGE)
    with pytest.raises(runtime_spec.RuntimeSpecError, match="image is mutable"):
        runtime_spec.issue_prepared(project, stale)


@pytest.mark.parametrize(
    "case", ["root", "broad", "mount-grammar", "symlink", "project-authored", "ordinary-file"]
)
def test_project_data_source_refusals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    project = _new_project(tmp_path, monkeypatch)
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    # On macOS /home is a symlink, so the symlink check rejects it first.
    refused = (
        "too broad|mount grammar|unavailable|must be an absolute host path|must not be a symlink"
    )
    if case in ("root", "broad"):
        monkeypatch.setenv("BOOLEY_DIR", {"root": "/", "broad": "/home"}[case])
    elif case == "mount-grammar":
        # A real directory: only the grammar check may refuse it.
        comma = tmp_path / "evil,data"
        comma.mkdir()
        monkeypatch.setenv("BOOLEY_DIR", str(comma.resolve()))
        refused = "unsafe Docker mount grammar"
    elif case == "symlink":
        actual = tmp_path / "project-data"
        actual.mkdir()
        symlink_or_skip(tmp_path / "linked-data", actual, target_is_directory=True)
        monkeypatch.setenv("BOOLEY_DIR", str(tmp_path / "linked-data"))
        refused = "symlink"
    elif case == "project-authored":
        (project / "booley.toml").write_bytes(b'[project]\ndir = "/home"\n')
        refused = "cannot authorize"
    else:
        ordinary = tmp_path / "not-a-directory"
        ordinary.write_bytes(b"keep")
        monkeypatch.setenv("BOOLEY_DIR", str(ordinary.resolve()))
        refused = "mount source is not a directory"

    with pytest.raises(runtime_spec.RuntimeSpecError, match=refused):
        runtime_spec.authorized_project_data_source(project)


def _mount_untrusted_view(spec: dict) -> None:
    spec["mounts"].append("source=/untrusted,target=/work/.booley,type=bind")


@pytest.mark.parametrize(
    ("app", "edit", "match"),
    [
        pytest.param(
            dc.APP_NONE,
            _edit_mount("/booley", lambda _m: []),
            "one exact writable bind",
            id="directory-missing",
        ),
        pytest.param(
            dc.APP_NONE,
            _edit_mount("/booley", lambda m: [m, m]),
            "one exact writable bind",
            id="directory-duplicate",
        ),
        pytest.param(
            dc.APP_NONE,
            _mount_untrusted_view,
            "workspace view is already mounted",
            id="view-mounted",
        ),
        pytest.param(
            dc.APP_NONE,
            _edit_mount("/booley", lambda _m: ["source=/home/victim,target=/booley,type=bind"]),
            "was not authorized by the host",
            id="unauthorized-source",
        ),
        pytest.param(
            dc.APP_NONE,
            _initialize_word(3, "--project-root"),
            _NO_FIXED_COMMAND,
            id="legacy-initialize",
        ),
        pytest.param(
            dc.APP_CLAUDE,
            lambda _spec: None,
            "persistent agent state is not scoped",
            id="unscoped-state-volume",
        ),
    ],
)
def test_preview_refuses_an_unsafe_builder_spec(
    issuable_project: Path, app: str, edit, match: str
) -> None:
    project = issuable_project
    spec = build_spec(
        app,
        mcp_start_command=dc.mcp_post_start_command(),
        protected_devcontainer_source=str(project / ".devcontainer"),
    )
    edit(spec)

    with pytest.raises(runtime_spec.RuntimeSpecError, match=match):
        runtime_spec.preview(project, fixed(spec))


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

    if layout.expected is None:
        with pytest.raises(
            runtime_spec.RuntimeSpecError, match="canonical installed Booley launcher"
        ):
            runtime_spec.preview(project, plain_builder(project))
        return
    spec = runtime_spec.preview(project, plain_builder(project)).spec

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
def alias_probe(docker: FakeDocker, request: pytest.FixtureRequest):
    """Pin an image the Booley Directory probe reaches Docker for, and answer that probe.

    The returned setter takes the layout the image reports, or ``None`` for a failing
    probe. Clearing the cache models a later process: production caches per image ID.
    """
    docker.images[dc.SANDBOX_IMAGE] = sandbox_image(SANDBOX_IMAGE_ID)
    request.addfinalizer(project_image.project_data_alias_capable.cache_clear)

    def answer(layout: str | None) -> None:
        project_image.project_data_alias_capable.cache_clear()
        words = ("run", "--entrypoint=python3")
        if layout is None:
            docker.answer(*words, code=1, stderr="Docker alias probe unavailable")
        else:
            docker.answer(*words, stdout=layout + "\n")

    return answer


def _fresh_preview(project: Path) -> runtime_spec.PreparedSessionSpec:
    """Preview a default Sandbox spec for *project*."""
    return runtime_spec.preview(project, plain_builder(project))


def _link_booley_dir_entry(project: Path, target: Path) -> None:
    """Replace or create ``<project>/.booley`` as a directory symlink to *target*."""
    entry = project / ".booley"
    if entry.is_dir() and not entry.is_symlink():
        entry.rmdir()
    entry.symlink_to(target, target_is_directory=True)


@pytest.mark.skipif(os.name == "nt", reason="directory symlink requires host privilege")
@pytest.mark.parametrize("layout", ["directory", "canonical-alias"], ids=["legacy", "alias"])
def test_symlinked_booley_dir_entry_issues_the_real_directory_mounts(
    issued, alias_probe, tmp_path: Path, layout: str
) -> None:
    """A symlinked ``.booley`` entry issues the same mounts as a real directory."""
    project, _spec, _path, _stamp = issued
    alias_probe(layout)
    entry = project / ".booley"
    (entry / "booley.toml").write_text("[project]\n", encoding="utf-8")
    real_directory_mounts = list(_fresh_preview(project).spec["mounts"])

    external = tmp_path / "external-data"
    entry.rename(external)
    _link_booley_dir_entry(project, external)
    booley_dir_pin.write_pin(project, booley_dir_pin.current_target(entry))
    prepared = _fresh_preview(project)
    spec = prepared.spec

    assert spec["mounts"] == real_directory_mounts
    expected_source = docker_mount_path(entry)
    assert f"source={expected_source},target=/work/.booley,type=bind" in spec["mounts"]
    stamp = runtime_spec.issue_prepared(project, prepared)
    path = dc.devcontainer_path(project)
    assert runtime_spec.validate(project, spec, path) == stamp
    assert stamp.project_data_source == str(entry)
    assert stamp.project_data_layout == ("legacy" if layout == "directory" else layout)


@pytest.mark.skipif(os.name == "nt", reason="directory symlink requires host privilege")
def test_linked_entry_issuance_requires_the_host_pin(
    issued, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A linked entry is issued only while it still resolves to the target ``init`` pinned."""
    monkeypatch.delenv("BOOLEY_CONTAINER", raising=False)
    project, _spec, _path, _stamp = issued
    entry = project / ".booley"
    ext_a, ext_b = tmp_path / "ext-a", tmp_path / "ext-b"
    for directory in (ext_a, ext_b):
        directory.mkdir()
        (directory / "booley.toml").write_text("[project]\n", encoding="utf-8")
    entry.rename(tmp_path / "original-entry")
    entry.symlink_to(ext_a, target_is_directory=True)

    # No host record authorizes the target yet: refuse with the init remedy.
    with pytest.raises(runtime_spec.RuntimeSpecError, match="booley init"):
        runtime_spec.authorized_project_data_source(project)

    booley_dir_pin.write_pin(project, booley_dir_pin.current_target(entry))
    prepared = _fresh_preview(project)
    spec = prepared.spec
    runtime_spec.issue_prepared(project, prepared)
    path = dc.devcontainer_path(project)
    runtime_spec.validate(project, spec, path)

    def assert_refused(action) -> None:
        with pytest.raises(runtime_spec.RuntimeSpecError) as raised:
            action()
        for expected in (str(ext_a.resolve()), str(ext_b.resolve()), "--repin-booley-dir"):
            assert expected in str(raised.value)

    entry.unlink()
    entry.symlink_to(ext_b, target_is_directory=True)
    assert_refused(lambda: runtime_spec.validate(project, spec, path))
    assert_refused(lambda: _fresh_preview(project))
    assert_refused(lambda: runtime_spec.issue_prepared(project, prepared))

    entry.unlink()
    entry.symlink_to(os.path.relpath(ext_b, project), target_is_directory=True)
    assert_refused(lambda: _fresh_preview(project))

    # The pin is on the target, not the spelling: a relative link back to it passes.
    entry.unlink()
    entry.symlink_to(os.path.relpath(ext_a, project), target_is_directory=True)
    runtime_spec.validate(project, spec, path)


@pytest.mark.skipif(os.name == "nt", reason="directory symlink requires host privilege")
@pytest.mark.parametrize(
    ("case", "message"),
    [
        pytest.param("inside-project", "overlaps the Project", id="inside-project"),
        pytest.param("home", "too broad", id="home"),
        pytest.param("link-not-entry", "must not be a symlink", id="link-not-entry"),
        pytest.param(
            "target-without-booley-toml", "not a Booley Directory", id="target-without-booley-toml"
        ),
        pytest.param("linked-booley-toml", "not a Booley Directory", id="linked-booley-toml"),
        pytest.param("link-loop", "unavailable", id="link-loop"),
    ],
)
def test_symlinked_booley_dir_entry_keeps_mount_safety_refusals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str, message: str
) -> None:
    """Only the exact entry may be a link, and its target keeps every mount check."""
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    project = tmp_path / "project"
    project.mkdir()
    booley_files = tmp_path / "booley-files"
    booley_files.mkdir()
    (booley_files / "booley.toml").write_text("[project]\n", encoding="utf-8")
    if case == "inside-project":
        inner = project / "inner"
        inner.mkdir()
        (inner / "booley.toml").write_text("[project]\n", encoding="utf-8")
        _link_booley_dir_entry(project, inner)
    elif case == "home":
        home = tmp_path / "home"
        home.mkdir()
        (home / "booley.toml").write_text("[project]\n", encoding="utf-8")
        monkeypatch.setenv("HOME", str(home))
        _link_booley_dir_entry(project, home)
    elif case == "target-without-booley-toml":
        # Stand-in for a user-owned directory that is not a Booley Directory.
        unrelated = tmp_path / "unrelated-config"
        unrelated.mkdir()
        _link_booley_dir_entry(project, unrelated)
    elif case == "linked-booley-toml":
        # The marker itself may not be a link into an unrelated file.
        (booley_files / "booley.toml").unlink()
        (booley_files / "booley.toml").symlink_to(tmp_path / "unrelated.toml")
        (tmp_path / "unrelated.toml").write_text("", encoding="utf-8")
        _link_booley_dir_entry(project, booley_files)
    elif case == "link-loop":
        _link_booley_dir_entry(project, project / ".booley")
    else:
        _link_booley_dir_entry(project, booley_files)
    if case == "link-not-entry":
        alias = tmp_path / "alias"
        alias.symlink_to(project, target_is_directory=True)
        monkeypatch.setenv("BOOLEY_DIR", str(alias / ".booley"))
    with pytest.raises(runtime_spec.RuntimeSpecError, match=message):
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
    prepared = runtime_spec.preview(project, plain_builder(project))
    source = docker_mount_path(project / ".booley")
    if mount in ("dst", "destination"):
        added = _add_mount(f"type=tmpfs,{mount}=//booley/hidden", last=True)
    else:
        added = _add_mount(f"source={source},target={mount},type=bind,readonly")

    with pytest.raises(runtime_spec.RuntimeSpecError, match="alias-subtree"):
        runtime_spec.issue_prepared(project, damaged(prepared, added))


@pytest.mark.parametrize("answer", ["directory", "canonical-alias"], ids=["legacy", "alias"])
def test_previewed_spec_issues_for_every_project_data_layout(
    issuable_project: Path, alias_probe, answer: str
) -> None:
    """Init's preview -> issue_prepared round trip must accept its own layout.

    An in-repository Booley Directory on an alias-capable image yields a
    canonical-alias spec; that prepared spec must issue without being mistaken
    for authority drift (the 0.3.0 release-candidate init Step 15 failure).
    """
    project = issuable_project
    alias_probe(answer)
    expected_layout = "legacy" if answer == "directory" else answer

    def build(inputs: runtime_spec.SessionSpecInputs) -> dict:
        return build_spec(
            dc.APP_NONE,
            mcp_start_command=dc.mcp_post_start_command(),
            booley_dir_source=docker_mount_path(inputs.project_data_source),
            protected_devcontainer_source=str(project / ".devcontainer"),
        )

    prepared = runtime_spec.preview(project, build)
    assert prepared.prospective_issuance.project_data_layout == expected_layout

    stamp = runtime_spec.issue_prepared(project, prepared)

    assert stamp.project_data_layout == expected_layout
    assert runtime_spec.inspect_prepared(project, prepared) == stamp
    # The persisted document carries the current version and an explicit layout,
    # and a "legacy" layout at the current version still validates.
    document = json.loads(runtime_spec.stamp_path(project).read_text(encoding="utf-8"))
    assert document["version"] == runtime_spec.STAMP_VERSION == 5
    assert document["project_data_layout"] == expected_layout
    assert runtime_spec.validate(project, prepared.spec, dc.devcontainer_path(project)) == stamp
    if expected_layout == "canonical-alias":
        mounts = prepared.spec["mounts"]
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
            runtime_spec.preview(project, plain_builder(project))
        return
    alias_probe("canonical-alias")
    prepared, path, _stamp = issue_built(project, plain_builder(project))
    if case == "validate-failure":
        alias_probe(None)
        match = "cannot prove Booley Directory layout"
    else:
        alias_probe("directory")
        match = "no longer proves the canonical Booley Directory alias"

    with pytest.raises(runtime_spec.RuntimeSpecError, match=match):
        runtime_spec.validate(project, prepared.spec, path)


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


def test_seal_pins_external_project_identity_and_detects_stale_config(
    issuable_project: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> None:
    project = issuable_project
    request.addfinalizer(reset_cache)
    external = tmp_path / "external-data"
    external.mkdir()
    config = external / "booley.toml"
    config.write_bytes(b'[agent.git]\nname="Mounted Agent"\nemail="mounted@example.invalid"\n')
    monkeypatch.setenv("BOOLEY_DIR", str(external))
    reset_cache()
    built = build_spec(
        dc.APP_NONE,
        mcp_start_command=dc.mcp_post_start_command(),
        protected_devcontainer_source=str(project / ".devcontainer"),
    )
    assert built["remoteEnv"]["GIT_CONFIG_VALUE_0"] == "Dev"

    prepared, path, _stamp = issue_built(project, fixed(built))

    for section in ("containerEnv", "remoteEnv"):
        assert prepared.spec[section]["GIT_CONFIG_VALUE_0"] == "Mounted Agent"
        assert prepared.spec[section]["GIT_CONFIG_VALUE_1"] == "mounted@example.invalid"
    config.write_bytes(b'[agent.git]\nname="Changed Agent"\n')
    reset_cache()
    with pytest.raises(runtime_spec.RuntimeSpecError, match="identity has drifted"):
        runtime_spec.validate(project, prepared.spec, path)


def test_issuance_labels_name_the_project_and_cover_every_value() -> None:
    issuance = runtime_spec.Issuance(
        version=1,
        project_root="/deleted/Project",
        spec_sha256="a" * 64,
        image="image",
        image_id="sha256:" + "b" * 64,
        keeper_image="keeper",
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
        PYTHONPATH=str(Path(dc.__file__).resolve().parents[2]),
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


@pytest.mark.parametrize("boundary", ["issuance", "runtime", "lifecycle"])
def test_directory_alias_proof_refuses_missing_image_identity_before_docker(
    docker: FakeDocker, boundary: str
) -> None:
    docker.forget_calls()
    # private: no public path hands any of these three proofs a missing image identity.
    checks = {
        "issuance": (runtime_spec._project_data_alias_capable, runtime_spec.RuntimeSpecError),
        "runtime": (session_runtime._project_data_alias_capable, session_runtime.SessionError),
        "lifecycle": (image_lifecycle._layout_alias_capable, image_lifecycle.ImageLifecycleError),
    }
    check, error = checks[boundary]

    with pytest.raises(error, match="Sandbox image identity is unavailable"):
        check(None)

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
def test_sealing_rejects_policy_violations_before_issuance(
    issued, monkeypatch, request, damage, vivado_requested
):
    project, _, _, _ = issued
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
    spec = dc.build_devcontainer_spec(
        "claude",
        cli_seeds=[dc.CliSeeds(auth_token.credential_plan("claude", "api_key"))],
        project_id=dc.canonical_project_id(project),
        protected_devcontainer_source=str(project / ".devcontainer"),
        mcp_start_command=dc.mcp_post_start_command(),
    )
    spec["remoteEnv"]["BOOLEY_PRIMARY_AUTH"] = "api_key"
    runtime_spec.preview(project, fixed(spec))  # the undamaged spec previews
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
            "source=/synthetic/login,target=/home/agent/.claude-creds-seed.json,type=bind,readonly",
        )
    else:
        fragment = next(
            fragment
            # private: no public builder puts the subscription seed hook into an api_key spec.
            for fragment in runtime_spec._FIXED_SEED_FRAGMENTS
            if ".claude-creds-seed.json" in fragment
        )
        spec["postStartCommand"] = f"{fragment}; {spec['postStartCommand']}"
    with pytest.raises(runtime_spec.RuntimeSpecError, match=r"credential|seed|unsupported"):
        runtime_spec.preview(project, fixed(spec))


def _mutate_issuance_identity(setting, project, tmp_path, config, monkeypatch):
    if setting == "project-data-source":
        source = tmp_path / "new-trusted-source"
        source.mkdir()
        (source / "booley.toml").write_text(config.read_text())
        monkeypatch.setenv("BOOLEY_DIR", str(source))
        reset_cache()
    if setting == "eda-policy":
        monkeypatch.setattr(
            eda_requirements, "POLICY_REVISION", eda_requirements.POLICY_REVISION + 1
        )
    if setting == "validator":
        validator = runtime_spec._find_trusted_validator(project)
        assert validator is not None
        validator.write_text("#!/bin/sh\nexit 1\n")


def _refresh_source_mutator(project, tmp_path, monkeypatch):
    from booley.harness import init_cmd

    fake_docker_host(monkeypatch)
    real_swap_limit = init_cmd.memory_swap_limit
    old_booley = {"on": False}
    monkeypatch.setattr(
        init_cmd,
        "memory_swap_limit",
        lambda *args: "" if old_booley["on"] else real_swap_limit(*args),
    )
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    timezone = {"value": "UTC"}
    monkeypatch.setattr(init_cmd, "detect_host_timezone", lambda: timezone["value"])
    pdk = tmp_path / "pdk"
    pdk.mkdir()
    ready = {"value": False}
    monkeypatch.setattr(init_cmd.nangate_pdk, "is_ready", lambda: ready["value"])
    monkeypatch.setattr(init_cmd.nangate_pdk, "cache_root", lambda: pdk)
    config = project / ".booley" / "booley.toml"
    config.write_text('[agent]\nprovider="claude"\n')

    def mutate(setting):
        changes = {
            "git-name": '[agent.git]\nname="Changed Name"\n',
            "git-email": '[agent.git]\nemail="changed@example.test"\n',
            "provider": '[agent]\nprovider="codex"\n',
            "memory": '[sandbox]\nmemory="8g"\n',
            "swap": '[sandbox]\nmemory="8g"\n',
            "swap-old": '[sandbox]\nmemory="8g"\n',
            "masks": '[sandbox]\nmask_paths=["private"]\n',
            "skills": "[sandbox]\nmount_host_skills=true\n",
        }
        old_booley["on"] = setting == "swap-old"
        if setting in changes:
            prefix = "" if setting == "provider" else '[agent]\nprovider="claude"\n'
            config.write_text(prefix + changes[setting])
        if setting == "timezone":
            timezone["value"] = "Asia/Tbilisi"
        files = {
            "auth-bind": home / ".claude" / ".credentials.json",
            "config-seed": home / ".claude.json",
            "token-seed": init_cmd.auth_token.token_path("claude"),
            "skills": home / ".agents" / "skills" / "custom" / "SKILL.md",
        }
        if setting in files:
            target = files[setting]
            target.parent.mkdir(parents=True, exist_ok=True)
            # The default ``subscription`` policy inspects what it seeds, so the login and
            # the config must be well-formed JSON.
            fixtures = {
                "auth-bind": json.dumps({"claudeAiOauth": {"accessToken": "SYNTHETIC_LOGIN"}}),
                "config-seed": json.dumps({"hasCompletedOnboarding": True}),
            }
            target.write_text(fixtures.get(setting, "fixture"))
        if setting == "credential-forwarding":
            monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "SYNTHETIC_REFRESH_OAUTH")
        if setting == "pdk":
            ready["value"] = True
        _mutate_issuance_identity(setting, project, tmp_path, config, monkeypatch)

    return mutate


@pytest.mark.parametrize(
    "setting",
    [
        "git-name",
        "git-email",
        "provider",
        "memory",
        "swap",
        "masks",
        "timezone",
        "auth-bind",
        "config-seed",
        "token-seed",
        "credential-forwarding",
        "skills",
        "pdk",
        "project-data-source",
        "eda-policy",
        "validator",
    ],
)
def test_refresh_replaces_spec_drift_without_image_change(issued, monkeypatch, tmp_path, setting):
    from booley.harness.session_refresh import _RuntimeImages

    project, _spec, _path, stamp = issued
    mutate = _refresh_source_mutator(project, tmp_path, monkeypatch)
    if setting == "swap":
        mutate("swap-old")  # a Sandbox issued by a Booley that set no swap limit
    image = session_refresh.RefreshImage(stamp.image_id, None, None, False)
    initial = _RuntimeImages()
    initial.prepare_spec(project, image)
    initial.reissue(project)
    current = runtime_spec.load_issued_snapshot(project)
    mutate(setting)
    events = []

    class Images(_RuntimeImages):
        def inspect(self, *_args, **_kwargs):
            pass

        def converge(self, *_args, **_kwargs):
            return image

        def finalize(self, *_args):
            pass

        def reissue(self, *args, **kwargs):
            events.append("reissue")
            super().reissue(*args, **kwargs)

    monkeypatch.setattr(session_runtime, "vscode_session_container", lambda *_: None)
    monkeypatch.setattr(session_runtime, "verified_headless_container", lambda *_: None)
    monkeypatch.setattr(session_runtime, "require_only_canonical_sandbox", lambda *_: None)
    monkeypatch.setattr(
        session_runtime, "check_refresh_start", lambda *_: events.append("check") or object()
    )
    monkeypatch.setattr(
        session_runtime, "remove_refresh_predecessor", lambda *_: events.append("remove") or "old"
    )
    monkeypatch.setattr(session_runtime, "remove_refresh_relay", lambda *_: None)
    monkeypatch.setattr(
        session_runtime, "start_refreshed_sandbox", lambda *_: events.append("start") or "new"
    )
    monkeypatch.setattr(session_refresh, "_cleanup_owned_images", lambda *_: None)
    result = session_refresh.refresh(project, Images())
    assert events == ["reissue", "check", "remove", "start"]
    assert result.outcome == "replaced"
    assert result.previous_container_id == "old" and result.container_id == "new"
    assert runtime_spec.load_issued_snapshot(project) != current
    reissued = json.loads(dc.devcontainer_path(project).read_text())
    assert runtime_spec.validate(project, reissued, dc.devcontainer_path(project))
    if setting == "git-name":
        assert "Changed Name" in reissued["containerEnv"].values()
    if setting == "swap":
        assert reissued["runArgs"][reissued["runArgs"].index("--memory-swap") + 1] == "10g"


def test_refresh_observes_sources_and_preview_once(issued, monkeypatch):
    """Preparing the refresh spec builds sources and previews the spec once."""
    from booley.harness import init_cmd
    from booley.harness.session_refresh import _RuntimeImages

    project, _spec, _path, stamp = issued
    image = session_refresh.RefreshImage(stamp.image_id, None, None, False)
    observed = {"sources": 0, "preview": 0}
    build_sources = init_cmd._sandbox_spec_sources
    preview = runtime_spec.preview

    def count_sources(*args, **kwargs):
        observed["sources"] += 1
        return build_sources(*args, **kwargs)

    def count_preview(*args, **kwargs):
        observed["preview"] += 1
        return preview(*args, **kwargs)

    monkeypatch.setattr(init_cmd, "_sandbox_spec_sources", count_sources)
    monkeypatch.setattr(runtime_spec, "preview", count_preview)
    _RuntimeImages().prepare_spec(project, image)
    assert observed == {"sources": 1, "preview": 1}


def test_refresh_rejects_config_races_without_publishing(issued, monkeypatch):
    from booley.harness.session_refresh import _RuntimeImages

    project, _spec, path, stamp = issued
    fake_docker_host(monkeypatch)
    adapter = _RuntimeImages()
    image = session_refresh.RefreshImage(stamp.image_id, None, None, False)
    adapter.prepare_spec(project, image)
    before = path.read_bytes(), runtime_spec.stamp_path(project).read_bytes()
    config = project / ".booley" / "booley.toml"
    lease = runtime_spec.eda_requirements.lease_requirements

    @contextmanager
    def mutate(*args, **kwargs):
        with lease(*args, **kwargs) as requirements:
            config.write_text('[sandbox]\nmemory="8g"\n')
            yield requirements

    monkeypatch.setattr(runtime_spec.eda_requirements, "lease_requirements", mutate)
    with pytest.raises(runtime_spec.RuntimeSpecError, match="inputs changed"):
        adapter.reissue(project)
    assert (path.read_bytes(), runtime_spec.stamp_path(project).read_bytes()) == before


@pytest.mark.parametrize("setting", ["provider", "memory", "masks", "skills"])
def test_refresh_builder_uses_trusted_external_booley_directory(
    issued, monkeypatch, tmp_path, setting
):
    from booley.harness import init_cmd
    from booley.harness.session_refresh import _RuntimeImages

    project, _spec, _path, stamp = issued
    external = tmp_path / "trusted-data"
    external.mkdir()
    home = tmp_path / "home"
    skill = home / ".agents" / "skills" / "custom"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("fixture")
    monkeypatch.setattr(Path, "home", lambda: home)
    fake_docker_host(monkeypatch)
    monkeypatch.setenv("BOOLEY_DIR", str(external))
    reset_cache()
    values = {
        "provider": '[agent]\nprovider="codex"\n',
        "memory": '[sandbox]\nmemory="8g"\n',
        "masks": '[sandbox]\nmask_paths=["private"]\n',
        "skills": "[sandbox]\nmount_host_skills=true\n",
    }
    (external / "pipeline.toml").write_text(values[setting])
    ctx = init_cmd.InitContext(project_root=project, force=False, verbose=False)
    sources = init_cmd._sandbox_spec_sources(
        ctx, init_cmd._NANGATE_PDK_NOT_REQUESTED, None, stamp.image_id
    )
    assert sources.project_data_source == external
    assert {
        "provider": sources.app == "codex",
        "memory": sources.memory == "8g",
        "masks": sources.mask_paths == ("private",),
        "skills": bool(sources.host_skills),
    }[setting]
    # The actual preview uses this same authorized source.
    adapter = _RuntimeImages()
    adapter.prepare_spec(project, session_refresh.RefreshImage(stamp.image_id, None, None, True))
    monkeypatch.delenv("BOOLEY_DIR")
    reset_cache()
    (project / "booley.toml").write_text('[project]\ndir="' + external.as_posix() + '"\n')
    with pytest.raises(runtime_spec.RuntimeSpecError, match="cannot authorize"):
        init_cmd._sandbox_spec_sources(
            ctx, init_cmd._NANGATE_PDK_NOT_REQUESTED, None, stamp.image_id
        )


@pytest.mark.parametrize("operation", ["add", "revoke"])
def test_real_grant_changes_let_refresh_reissue_with_current_authority(
    issued, monkeypatch, operation
):
    from booley.harness import init_cmd
    from booley.harness.session_refresh import _RuntimeImages

    project, _spec, _path, stamp = issued
    monkeypatch.setattr(session_runtime, "vscode_session_container", lambda _root: None)
    monkeypatch.setattr(
        flexnet_docker, "cleanup_project_resources_for_identity", lambda _identity, **_kwargs: ()
    )
    profile = eda_grant_support.register_license("site")
    if operation == "add":
        eda_grants.GrantCoordinator().add(
            project, "vivado", installation=None, license_profile=profile.name
        )
    else:
        eda_grant_support.add_grant(project, "vivado", license_profile=profile.name)
        eda_grants.GrantCoordinator().revoke(project, "vivado")
    assert not runtime_spec.stamp_path(project).exists()
    # The withdrawn stamp is what refresh repairs: it reaches reissue instead of refusing.
    images = Mock(spec=session_refresh.RuntimeImageOperations)
    images.converge.return_value = session_refresh.RefreshImage(stamp.image_id, None, None, False)
    images.spec_is_current.return_value = False
    monkeypatch.setattr(session_runtime, "require_only_canonical_sandbox", lambda *_: None)
    monkeypatch.setattr(session_runtime, "check_refresh_start", lambda *_: object())
    monkeypatch.setattr(session_runtime, "remove_refresh_predecessor", lambda *_: None)
    monkeypatch.setattr(session_runtime, "remove_refresh_relay", lambda *_: None)
    monkeypatch.setattr(session_runtime, "start_refreshed_sandbox", lambda *_: "new")
    monkeypatch.setattr(session_refresh, "_cleanup_owned_images", lambda *_: None)
    assert session_refresh.refresh(project, images).outcome == "created"
    images.reissue.assert_called_once_with(project.resolve())
    # Host init's builder and issuance boundary can reseed using current authority.
    # This Project does not request EDA; a grant alone never mounts or licenses it.
    adapter = _RuntimeImages()
    adapter.prepare_spec(project, session_refresh.RefreshImage(stamp.image_id, None, None, True))
    monkeypatch.setattr(runtime_spec, "_current_keeper_id", lambda _project: None)
    adapter.reissue(project)
    renewed = runtime_spec.inspect_prepared(project, adapter._spec)
    assert renewed.license_profile is None
    assert renewed.installation is None
    assert init_cmd.authorized_project_data_source(project) == project / ".booley"


def test_licensed_prepared_matching_and_relay_drift_use_full_validation(issued, monkeypatch):
    """Non-withdrawing relay-byte drift; real grant withdrawal is tested separately."""
    from booley.harness.session_refresh import _RuntimeImages

    project, _spec, _path, stamp = issued
    (project / ".booley" / "booley.toml").write_text(
        '[flows.fpga]\nenabled=true\n[eda.vivado]\nprovisioning="image"\n'
    )
    reset_cache()
    profile = eda_grant_support.register_license("site")
    # Initial authenticated fixture, not a real-user add transition.
    eda_grant_support.add_grant(project, "vivado", license_profile=profile.name)
    relay = {"identity": "sha256:" + "d" * 64}
    monkeypatch.setattr(eda_requirements, "ensure_relay_image", lambda **_kwargs: False)
    monkeypatch.setattr(eda_requirements, "_relay_image_id", lambda _runner: relay["identity"])
    adapter = _RuntimeImages()
    image = session_refresh.RefreshImage(stamp.image_id, None, None, True)
    adapter.prepare_spec(project, image)
    adapter.reissue(project)
    assert adapter.spec_is_current(project)
    before = dc.devcontainer_path(project).read_text(encoding="utf-8")
    relay["identity"] = "sha256:" + "e" * 64
    changed = _RuntimeImages()
    changed.prepare_spec(project, image)
    assert dc.render_devcontainer_json(changed._spec.spec) == before
    assert not changed.spec_is_current(project)


def test_fpga_disabled_prior_license_issuance_detects_withdrawn_grant(issued, monkeypatch):
    """A disabled Flow still opens the lease when the prior issuance named a profile."""
    from booley.harness.session_refresh import _RuntimeImages

    project, _spec, path, stamp = issued
    booley_toml = project / ".booley" / "booley.toml"
    booley_toml.write_text('[flows.fpga]\nenabled=true\n[eda.vivado]\nprovisioning="image"\n')
    reset_cache()
    profile = eda_grant_support.register_license("site")
    eda_grant_support.add_grant(project, "vivado", license_profile=profile.name)
    monkeypatch.setattr(eda_requirements, "ensure_relay_image", lambda **_kwargs: False)
    monkeypatch.setattr(eda_requirements, "_relay_image_id", lambda _runner: "sha256:" + "d" * 64)
    adapter = _RuntimeImages()
    adapter.prepare_spec(project, session_refresh.RefreshImage(stamp.image_id, None, None, True))
    adapter.reissue(project)

    booley_toml.write_text("[flows.fpga]\nenabled=false\n")
    reset_cache()
    spec = json.loads(path.read_text(encoding="utf-8"))
    assert runtime_spec.validate(project, spec, path).license_profile == "site"

    eda_grant_support.revoke_grant(project)
    with pytest.raises(runtime_spec.RuntimeSpecError, match="XILINXD_LICENSE_FILE"):
        runtime_spec.validate(project, spec, path)


def test_issuance_requirements_rejects_non_mapping_container_env(tmp_path):
    """`validate` is the only caller left, so the guard is checked on the helper itself."""
    with (
        pytest.raises(runtime_spec.RuntimeSpecError, match="containerEnv must be a mapping"),
        runtime_spec._issuance_requirements(tmp_path, {"containerEnv": []}, None),
    ):
        pass


def test_issuance_requirements_opens_lease_for_prior_stamp_without_marker(tmp_path, monkeypatch):
    seen: list[bool] = []

    @contextmanager
    def lease(_project, *, vivado_enabled, prior_eda):
        seen.append(prior_eda)
        yield SimpleNamespace(license_profile=None)

    monkeypatch.setattr(runtime_spec, "flow_enabled", lambda *_args: False)
    monkeypatch.setattr(eda_requirements, "lease_requirements", lease)
    priors = (
        None,
        SimpleNamespace(installation=None, license_profile="site"),
        SimpleNamespace(installation="vivado", license_profile=None),
    )

    for prior in priors:
        with runtime_spec._issuance_requirements(tmp_path, {"containerEnv": {}}, prior):
            pass

    assert seen == [False, True, True]


def test_spec_hash_survives_transient_sharing_error(issued, monkeypatch) -> None:
    from tests.sharing_error_support import hold_opens

    project, spec, path, _stamp = issued
    attempts = hold_opens(monkeypatch, {path: 1})
    runtime_spec.authenticate(project, spec, path)
    assert attempts[path] >= 2


def test_lasting_spec_hash_sharing_error_is_a_runtime_spec_error(issued, monkeypatch) -> None:
    from tests.sharing_error_support import hold_opens

    project, spec, path, _stamp = issued
    attempts = hold_opens(monkeypatch, {path: 100})
    with pytest.raises(runtime_spec.RuntimeSpecError, match="cannot hash") as raised:
        runtime_spec.authenticate(project, spec, path)
    assert raised.value.__cause__.winerror == 32
    assert attempts[path] > 1


def test_stamp_write_survives_transient_replace_sharing_error(issued, monkeypatch) -> None:
    from tests.sharing_error_support import hold_replaces

    project, _spec, _path, stamp = issued
    target = runtime_spec.stamp_path(project)
    attempts = hold_replaces(monkeypatch, {target: 1})
    runtime_spec._write_stamp(target, stamp)
    assert attempts[target] == 2


def test_stamp_write_retries_before_raising_lasting_sharing_error(issued, monkeypatch) -> None:
    from tests.sharing_error_support import hold_replaces

    project, _spec, _path, stamp = issued
    target = runtime_spec.stamp_path(project)
    attempts = hold_replaces(monkeypatch, {target: 100})
    with pytest.raises(PermissionError):
        runtime_spec._write_stamp(target, stamp)
    assert attempts[target] > 1


def test_rollback_restore_survives_transient_replace_sharing_error(
    tmp_path: Path, monkeypatch
) -> None:
    from tests.sharing_error_support import hold_replaces

    target = tmp_path / "restored.json"
    attempts = hold_replaces(monkeypatch, {target: 1})
    runtime_spec._restore_file(target, b"prior\n", 0o600)
    assert target.read_bytes() == b"prior\n"
    assert attempts[target] == 2


def test_rollback_removal_survives_transient_unlink_sharing_error(
    tmp_path: Path, monkeypatch
) -> None:
    from tests.sharing_error_support import hold_unlinks

    target = tmp_path / "created.json"
    target.write_bytes(b"new\n")
    attempts = hold_unlinks(monkeypatch, {target: 1})
    runtime_spec._restore_file(target, None, 0o600)
    assert not target.exists()
    assert attempts[target] == 2


def test_stamp_read_survives_transient_sharing_error(issued, monkeypatch) -> None:
    from tests.sharing_error_support import hold_os_opens

    project, spec, path, _stamp = issued
    attempts = hold_os_opens(monkeypatch, {runtime_spec.stamp_path(project): 1})
    runtime_spec.validate(project, spec, path)
    assert attempts[runtime_spec.stamp_path(project)] == 2


def test_stamp_read_retries_before_reporting_lasting_sharing_error(issued, monkeypatch) -> None:
    from tests.sharing_error_support import hold_os_opens

    project, spec, path, _stamp = issued
    current = runtime_spec.stamp_path(project)
    attempts = hold_os_opens(monkeypatch, {current: 100})
    with pytest.raises(runtime_spec.IssuanceUnavailableError) as raised:
        runtime_spec.validate(project, spec, path)
    assert "withdrawn" not in str(raised.value)
    assert raised.value.__cause__.winerror == 32
    assert attempts[current] > 1


def test_invalidation_survives_transient_unlink_sharing_error(issued, monkeypatch) -> None:
    from tests.sharing_error_support import hold_unlinks

    project, _spec, _path, _stamp = issued
    current = runtime_spec.stamp_path(project)
    attempts = hold_unlinks(monkeypatch, {current: 1})
    runtime_spec.invalidate_project(str(project.resolve()))
    assert not current.exists()
    assert attempts[current] == 2


# --- multi-CLI Sandbox issuance (#2894) ----------------------------------------------


def _multi_cli_project(issued, monkeypatch, request, toml: str, app: str = "claude"):
    """A pinned, unsealed spec for *app* built by the init path from *toml*.

    The host home holds a login for both Agent CLIs and a Claude config. Returns
    ``(project, spec, home)``.
    """
    from booley.harness import init_cmd
    from booley.harness.setup.common import InitContext
    from booley.runtime import auth_token

    project = issued[0]
    home = project.parent / "credential-home"
    home.mkdir(exist_ok=True)
    for variable in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(variable, str(home))
    for key in (*auth_token.CREDENTIAL_ENV_KEYS, "BOOLEY_PRIMARY_AUTH", "CODEX_HOME"):
        monkeypatch.delenv(key, raising=False)
    logins = {
        "claude": {"claudeAiOauth": {"accessToken": "SYNTHETIC_CLAUDE_LOGIN"}},
        "codex": {"tokens": {"access_token": "SYNTHETIC_CODEX_LOGIN"}, "OPENAI_API_KEY": None},
    }
    for cli, body in logins.items():
        login = auth_token.subscription_creds_path(cli)
        login.parent.mkdir(parents=True, exist_ok=True)
        login.write_text(json.dumps(body))
    (home / ".claude.json").write_text(json.dumps({"hasCompletedOnboarding": True}))
    (project / ".booley" / "booley.toml").write_text(toml)
    reset_cache()
    request.addfinalizer(reset_cache)
    sources = init_cmd._sandbox_spec_sources(
        InitContext(project_root=project), init_cmd._NANGATE_PDK_NOT_REQUESTED, app, None
    )
    spec = sources.build(
        runtime_spec.SessionSpecInputs(sources.project_data_source, (), (), None, None)
    )
    runtime_spec.pin_image(spec)
    return project, spec, home


def _issue_spec(project: Path, spec: dict) -> tuple[dict, Path]:
    """Preview and issue a copy of *spec*; return the issued spec and its document path."""
    prepared, path, _stamp = issue_built(project, fixed(spec))
    return prepared.spec, path


def _with_codex(spec: dict, project: Path, home: Path, policy: str = "subscription") -> None:
    """Turn a Claude-only *spec* into a Claude+Codex one: record, name, login, volume, hook."""
    claude_policy = spec["remoteEnv"]["BOOLEY_PRIMARY_AUTH"]
    spec["name"] = "Booley Interactive (claude, codex)"
    spec["remoteEnv"]["BOOLEY_AGENT_CLIS"] = f"claude={claude_policy},codex={policy}"
    project_id = dc.canonical_project_id(project)
    claude_volume = dc.state_volume_mount("claude", project_id, claude_policy)
    spec["mounts"].insert(
        spec["mounts"].index(claude_volume) + 1, dc.state_volume_mount("codex", project_id, policy)
    )
    spec["mounts"].insert(
        1,
        f"source={home / '.codex' / 'auth.json'},"
        f"target={dc._APP_CREDS_SEED_TARGET['codex']},type=bind,readonly",
    )
    fragment = next(f for f in runtime_spec._FIXED_SEED_FRAGMENTS if ".codex-auth-seed" in f)
    for key in ("postCreateCommand", "postStartCommand"):
        *head, tail = spec[key].split("; ")
        spec[key] = "; ".join([*head, fragment, tail])


_CLAUDE_AND_CODEX = '[agent]\nclis = ["claude", "codex"]\ndefault = "claude"\n'


def test_issued_multi_cli_spec_seals_and_validates(issued, monkeypatch, request):
    project, spec, _ = _multi_cli_project(issued, monkeypatch, request, _CLAUDE_AND_CODEX)
    issued_spec, path = _issue_spec(project, spec)
    runtime_spec.validate(project, issued_spec, path)


def _set_toml(project: Path, request, toml: str) -> None:
    (project / ".booley" / "booley.toml").write_text(toml)
    reset_cache()
    request.addfinalizer(reset_cache)


_CLAUDE_ONLY = '[agent]\nclis = ["claude"]\n'


def test_reissue_after_a_clis_change_rewrites_the_t3_code_policy(
    issued, docker: FakeDocker, monkeypatch, request
):
    image_policy = (
        b'{"limits": {"maxRuntimeMode": "approval",'
        b' "providers": {"allowedDrivers": ["claudeAgent", "codex"]}}}'
    )
    project, spec, _ = _multi_cli_project(issued, monkeypatch, request, _CLAUDE_ONLY)
    docker.images = dict.fromkeys(docker.images, sandbox_image("sha256:image", image_policy))
    prepared, _, _ = issue_built(project, fixed(spec))
    policy_file = project.resolve() / ".devcontainer" / "t3code-policy.json"
    mount = (
        f"source={docker_mount_path(policy_file)},"
        "target=/etc/t3code/policy.json,type=bind,readonly"
    )
    assert mount in prepared.spec["mounts"]
    narrowed = policy_file.read_bytes()
    limits = json.loads(narrowed)["limits"]
    assert limits["providers"]["allowedDrivers"] == ["claudeAgent"]
    assert limits["maxRuntimeMode"] == "approval"

    def writable(tampered: dict) -> None:
        tampered["mounts"][tampered["mounts"].index(mount)] = mount.removesuffix(",readonly")

    with pytest.raises(runtime_spec.RuntimeSpecError, match="exact read-only"):
        runtime_spec.issue_prepared(project, damaged(prepared, writable))
    assert policy_file.read_bytes() == narrowed

    _, both, _ = _multi_cli_project(issued, monkeypatch, request, _CLAUDE_AND_CODEX)
    reissued, _, _ = issue_built(project, fixed(both))
    assert reissued.spec["image"] == prepared.spec["image"]
    assert policy_file.read_bytes() == image_policy


@pytest.mark.skipif(os.name == "nt", reason="creating a symlink needs a Windows privilege")
def test_issuance_refuses_a_symlinked_t3_code_policy(issued, monkeypatch, request):
    project, spec, _ = _multi_cli_project(issued, monkeypatch, request, _CLAUDE_ONLY)
    link = project / ".devcontainer" / "t3code-policy.json"
    link.symlink_to(project / "elsewhere.json")
    with pytest.raises(runtime_spec.RuntimeSpecError, match="refusing to write through symlinked"):
        _issue_spec(project, spec)
    assert link.is_symlink()


@pytest.mark.skipif(os.name == "nt", reason="creating a symlink needs a Windows privilege")
def test_issuance_refuses_a_symlinked_devcontainer_folder(issued, monkeypatch, request):
    project, spec, _ = _multi_cli_project(issued, monkeypatch, request, _CLAUDE_ONLY)
    writable = project / ".booley" / "control"
    (project / ".devcontainer").rename(writable)
    (project / ".devcontainer").symlink_to(writable, target_is_directory=True)
    with pytest.raises(runtime_spec.RuntimeSpecError, match="is a symlink"):
        _issue_spec(project, spec)
    assert not (writable / "t3code-policy.json").exists()


def test_interrupted_policy_copy_leaves_the_issued_spec_alone(issued, monkeypatch, request):
    project, spec, _ = _multi_cli_project(issued, monkeypatch, request, _CLAUDE_ONLY)
    prepared = runtime_spec.preview(project, fixed(spec))
    answer = idk._run_docker

    # Every call still reaches the shared fake; only a Ctrl-C mid-copy, which a program on
    # PATH cannot deliver to this process, is added.
    def interrupted(args: list[str], **kwargs: object):
        if args[:2] == ["container", "cp"]:
            raise KeyboardInterrupt
        return answer(args, **kwargs)

    monkeypatch.setattr("booley.runtime.host_docker._run_docker", interrupted)
    before = dc.devcontainer_path(project).read_bytes()
    with pytest.raises(KeyboardInterrupt):
        runtime_spec.issue_prepared(project, prepared)
    assert dc.devcontainer_path(project).read_bytes() == before


@pytest.mark.parametrize(
    ("image_policy", "message"),
    [(None, "has no T3 Code policy"), (b"not json", "limits.providers.allowedDrivers")],
    ids=["missing", "unusable"],
)
def test_issuance_refuses_an_image_without_a_usable_t3_code_policy(
    issued, docker: FakeDocker, monkeypatch, request, image_policy, message
):
    project, spec, _ = _multi_cli_project(issued, monkeypatch, request, _CLAUDE_ONLY)
    docker.images = dict.fromkeys(docker.images, sandbox_image("sha256:image", image_policy))
    with pytest.raises(runtime_spec.RuntimeSpecError, match=message):
        issue_built(project, fixed(spec))
    assert not (project / ".devcontainer" / "t3code-policy.json").exists()


def test_sealing_accepts_seeds_for_every_listed_cli(issued, monkeypatch, request):
    project, spec, home = _multi_cli_project(
        issued, monkeypatch, request, '[agent]\nclis = ["claude"]\n'
    )
    _set_toml(project, request, _CLAUDE_AND_CODEX)
    _with_codex(spec, project, home)
    runtime_spec.preview(project, fixed(spec))


_DAMAGED_RECORDS = {
    "widened-record": "claude=subscription,codex=subscription",
    "app-outside-record": "codex=subscription",
    "malformed-record": "claude=subscription,bogus=subscription",
    "gateway-record": "claude=subscription,codex=gateway",
}
# Codex on the gateway is a valid record entry since #2897: the Claude-only Sandbox it is
# written into then differs from the record in name before anything else is checked.


_REFUSALS = {
    **dict.fromkeys(
        ("login-bind", "token-bind", "seed-hook", "state-subpath-bind", "claude-config-seed"),
        "credential seed violates",
    ),
    **dict.fromkeys(("state-volume", "stray-volume"), "agent state is not scoped"),
    "credential-env": "credential environment has drifted",
    "widened-record": "Sandbox identity has drifted",
    "app-outside-record": "Agent CLIs codex=subscription differ from",
    "app-outside-clis-empty-record": "Agent CLI codex is not in",
    "typeless-volume": "agent state is not scoped",
    "t3-volume-other-project": "agent state is not scoped",
    "t3-base-dir-other-project": "T3 Code base directory",
    "claude-config-bind": "credential seed violates",
    "malformed-record": "Agent CLI record is malformed",
    "gateway-record": "Sandbox identity has drifted",
}


def _damage_empty_record(spec: dict, project: Path, home: Path) -> None:
    """An empty record must not let an app outside ``clis`` forward its own key."""
    spec["name"] = "Booley Interactive (codex)"
    spec["remoteEnv"].update(
        BOOLEY_AGENT_APP="codex", BOOLEY_AGENT_CLIS="", OPENAI_API_KEY="${localEnv:OPENAI_API_KEY}"
    )


def _damage_typeless_volume(spec: dict, project: Path, home: Path) -> None:
    """``docker run --mount`` defaults a mount with no type to a volume."""
    volume = (
        f"source=booley-codex-state-{dc.canonical_project_id(project)},target={dc.AGENT_HOME}/x"
    )
    spec["mounts"].insert(1, volume)


def _damage_claude_config_bind(spec: dict, project: Path, home: Path) -> None:
    """A bind at the real Claude config file may carry a primary API key."""
    source = home / ".claude.json"
    spec["mounts"].insert(
        1, f"source={source},target={dc._CLAUDE_CONFIG_TARGET},type=bind,readonly"
    )


def _damage_t3_base_dir(spec: dict, project: Path, home: Path) -> None:
    spec["containerEnv"]["BOOLEY_T3_BASE_DIR"] = "/home/agent/.t3-other"


_MOUNT_AND_APP_DAMAGE = {
    "t3-base-dir-other-project": _damage_t3_base_dir,
    "app-outside-clis-empty-record": _damage_empty_record,
    "typeless-volume": _damage_typeless_volume,
    "claude-config-bind": _damage_claude_config_bind,
}


def _damage_spec(spec: dict, project: Path, home: Path, damage: str) -> None:
    """Apply one way of smuggling a seed or record for a CLI outside the set."""
    remote, mounts = spec["remoteEnv"], spec["mounts"]
    codex = dc._APP_CREDS_SEED_TARGET["codex"]
    project_id = dc.canonical_project_id(project)
    codex_fragment = next(f for f in runtime_spec._FIXED_SEED_FRAGMENTS if ".codex-auth" in f)

    def bind(source: str, target: str) -> str:
        return f"source={source},target={target},type=bind,readonly"

    if damage == "login-bind":
        mounts.insert(1, bind(home / ".codex" / "auth.json", codex))
    elif damage == "token-bind":
        mounts.insert(1, bind(home / ".codex" / "auth.json", dc._APP_TOKEN_SEED_TARGET["codex"]))
    elif damage == "seed-hook":
        spec["postStartCommand"] = f"{codex_fragment}; {spec['postStartCommand']}"
    elif damage == "state-volume":
        mounts.insert(1, dc.state_volume_mount("codex", project_id))
    elif damage == "credential-env":
        remote["OPENAI_API_KEY"] = "${localEnv:OPENAI_API_KEY}"
    elif damage in _DAMAGED_RECORDS:
        remote["BOOLEY_AGENT_CLIS"] = _DAMAGED_RECORDS[damage]
    elif damage == "state-subpath-bind":
        mounts.insert(1, bind(home / ".codex" / "auth.json", f"{dc.AGENT_HOME}/.codex/auth.json"))
    elif damage == "claude-config-seed":
        mounts.insert(1, bind(home / ".claude.json", dc._CLAUDE_CONFIG_SEED_TARGET))
    elif damage in _MOUNT_AND_APP_DAMAGE:
        _MOUNT_AND_APP_DAMAGE[damage](spec, project, home)
    elif damage == "stray-volume":
        stray = dc.state_volume_mount("codex", project_id).replace(".codex", "/stray")
        mounts.insert(1, stray)
    elif damage == "t3-volume-other-project":
        index = mounts.index(dc.t3_state_volume_mount(project_id))
        mounts[index] = dc.t3_state_volume_mount("other")
    else:
        raise AssertionError(damage)


def test_sealing_refuses_seed_for_unlisted_cli(issued, monkeypatch, request):
    for damage, refusal in _REFUSALS.items():
        # Claude-config seeds are only unlisted for a Codex-only Project; the rest use Claude-only.
        app = "codex" if damage in {"claude-config-seed", "claude-config-bind"} else "claude"
        project, spec, home = _multi_cli_project(
            issued, monkeypatch, request, f'[agent]\nclis = ["{app}"]\n', app
        )
        runtime_spec.preview(project, fixed(spec))  # the undamaged spec previews
        _damage_spec(spec, project, home, damage)
        try:
            runtime_spec.preview(project, fixed(spec))
        except runtime_spec.RuntimeSpecError as exc:
            assert re.search(refusal, str(exc)), f"{damage}: refused for another reason: {exc}"
        else:
            pytest.fail(f"{damage}: previewed")


def _mixed_policy_spec(issued, monkeypatch, request, claude: str, codex: str):
    """Issue and validate a Claude+Codex spec whose CLIs follow different ``[agent.auth]`` policies."""
    toml = _CLAUDE_AND_CODEX + f'\n[agent.auth]\nclaude = "{claude}"\ncodex = "{codex}"\n'
    project, spec, home = _multi_cli_project(issued, monkeypatch, request, toml)
    policies = {"claude": claude, "codex": codex}
    assert dc.spec_cli_policies(spec) == policies
    project_id = dc.canonical_project_id(project)
    for cli, policy in policies.items():
        assert dc.state_volume_mount(cli, project_id, policy) in spec["mounts"]
    issued_spec, path = _issue_spec(project, spec)  # issues a copy of *spec*
    runtime_spec.validate(project, issued_spec, path)
    return project, spec, home


def _damage_codex_login(spec: dict, home: Path) -> None:
    login = f"source={home / '.codex' / 'auth.json'},target={dc._APP_CREDS_SEED_TARGET['codex']}"
    spec["mounts"].insert(1, f"{login},type=bind,readonly")


def _damage_codex_token(spec: dict, home: Path) -> None:
    token = f"source={home / 'token'},target={dc._APP_TOKEN_SEED_TARGET['codex']}"
    spec["mounts"].insert(1, f"{token},type=bind,readonly")


def _damage_codex_env(spec: dict, home: Path) -> None:
    spec["remoteEnv"]["OPENAI_API_KEY"] = "${localEnv:OPENAI_API_KEY}"


_MIXED_POLICY_CASES = (
    # (case, claude policy, codex policy, damage, expected refusal)
    ("codex-api-key-login", "subscription", "api_key", _damage_codex_login, "seed violates"),
    ("codex-subscription-token", "api_key", "subscription", _damage_codex_token, "seed violates"),
    (
        "codex-subscription-env",
        "api_key",
        "subscription",
        _damage_codex_env,
        "credential environment has drifted",
    ),
)


def test_mixed_policy_spec_seals_and_refuses_forbidden_seed(issued, monkeypatch, request):
    for case, claude, codex, damage, refusal in _MIXED_POLICY_CASES:
        project, spec, home = _mixed_policy_spec(issued, monkeypatch, request, claude, codex)
        damage(spec, home)
        with pytest.raises(runtime_spec.RuntimeSpecError, match=refusal) as caught:
            runtime_spec.preview(project, fixed(spec))
        assert caught.value, case


def test_default_change_without_clis_requires_refresh(issued, monkeypatch, request):
    project, spec, _ = _multi_cli_project(
        issued, monkeypatch, request, '[agent]\ndefault = "claude"\n'
    )
    issued_spec, path = _issue_spec(project, spec)
    runtime_spec.validate(project, issued_spec, path)
    _set_toml(project, request, '[agent]\ndefault = "codex"\n')
    with pytest.raises(
        runtime_spec.RuntimeSpecError,
        match=r"without \[agent\] clis only \[agent\] default is allowed\)$",
    ):
        runtime_spec.validate(project, issued_spec, path)


def test_vscode_prepare_agent_cli_refusal_names_vscode_steps(issued, monkeypatch, request):
    project, spec, _ = _multi_cli_project(
        issued, monkeypatch, request, '[agent]\ndefault = "claude"\n'
    )
    issued_spec, path = _issue_spec(project, spec)
    runtime_spec.validate(project, issued_spec, path)
    _set_toml(project, request, '[agent]\ndefault = "codex"\n')
    monkeypatch.setattr(session_runtime, "_refuse_outdated_vscode_containers", lambda *_: None)

    with pytest.raises(session_runtime.SessionError) as caught:
        session_runtime._refuse_then_validate(project, issued_spec)

    message = str(caught.value)
    assert message.endswith(
        "on the host run `booley init`, then use Dev Containers: Rebuild Container"
    )
    assert "session refresh" not in message


def test_cli_set_change_requires_refresh(issued, monkeypatch, request):
    project, spec, _ = _multi_cli_project(
        issued, monkeypatch, request, '[agent]\nclis = ["claude"]\n'
    )
    issued_spec, path = _issue_spec(project, spec)
    runtime_spec.validate(project, issued_spec, path)
    _set_toml(project, request, _CLAUDE_AND_CODEX)
    with pytest.raises(
        runtime_spec.RuntimeSpecError, match=r"Agent CLIs.*differ from \[agent\] clis.*"
    ):
        runtime_spec.validate(project, issued_spec, path)


def test_invalid_agent_config_fails_validation_as_spec_error(issued, monkeypatch, request):
    project, spec, _ = _multi_cli_project(
        issued, monkeypatch, request, '[agent]\nclis = ["claude"]\n'
    )
    issued_spec, path = _issue_spec(project, spec)
    _set_toml(
        project, request, '[agent]\nclis = ["claude"]\n[agent.auth]\ncodex = "subscription"\n'
    )
    with pytest.raises(runtime_spec.RuntimeSpecError, match=r"\[agent\] is invalid"):
        runtime_spec.validate(project, issued_spec, path)


def test_legacy_single_cli_spec_without_record_still_validates(issued, monkeypatch, request):
    project, spec, _ = _multi_cli_project(
        issued, monkeypatch, request, '[agent]\nprovider = "claude"\n'
    )
    spec["remoteEnv"].pop("BOOLEY_AGENT_CLIS", None)
    # A spec issued before the record existed allows its single app under the primary policy.
    assert dc.spec_cli_policies(spec) == {"claude": "subscription"}
    issued_spec, path = _issue_spec(project, spec)
    runtime_spec.validate(project, issued_spec, path)


def test_none_app_spec_keeps_default_policy(issued, monkeypatch, request):
    project, spec, _ = _multi_cli_project(
        issued, monkeypatch, request, '[agent]\nauth = "subscription"\n', "none"
    )
    assert spec["name"] == "Booley Interactive (none)"
    assert spec["remoteEnv"]["BOOLEY_PRIMARY_AUTH"] == "subscription"
    assert dc.spec_cli_policies(spec) == {}  # no CLI is seeded for ``none``
    issued_spec, path = _issue_spec(project, spec)
    runtime_spec.validate(project, issued_spec, path)


# --- Codex on the gateway in an issued Sandbox (#2897) -------------------------------

_GATEWAY_TOML = (
    '[agent]\nclis = ["claude", "codex"]\ndefault = "claude"\n\n'
    '[agent.auth]\nclaude = "subscription"\ncodex = "gateway"\n'
)


def _gateway_spec(issued, monkeypatch, request, toml: str = _GATEWAY_TOML):
    """A pinned, unsealed Claude+Codex spec with the host gateway variables exported."""
    monkeypatch.setenv("BOOLEY_GATEWAY_URL", "https://gw.example/v1")
    monkeypatch.setenv("BOOLEY_GATEWAY_TOKEN", "SYNTHETIC_GATEWAY_TOKEN")
    monkeypatch.delenv("BOOLEY_GATEWAY_TOKEN_COMMAND", raising=False)
    return _multi_cli_project(issued, monkeypatch, request, toml)


def test_issued_codex_gateway_spec_seals_and_validates(issued, monkeypatch, request):
    project, spec, _ = _gateway_spec(issued, monkeypatch, request)
    assert spec["remoteEnv"]["BOOLEY_AGENT_CLIS"] == "claude=subscription,codex=gateway"
    issued_spec, path = _issue_spec(project, spec)
    runtime_spec.validate(project, issued_spec, path)


def _add_ref(key: str):
    def damage(spec: dict, _home: Path) -> None:
        spec["remoteEnv"][key] = f"${{localEnv:{key}}}"

    return damage


def _drop(key: str):
    def damage(spec: dict, _home: Path) -> None:
        del spec["remoteEnv"][key]

    return damage


def _literal_url(spec: dict, _home: Path) -> None:
    spec["remoteEnv"]["BOOLEY_GATEWAY_URL"] = "https://gw.example/v1"


def _codex_login_seed(spec: dict, home: Path) -> None:
    _damage_codex_login(spec, home)


_GATEWAY_GENERIC = "gateway environment has drifted"
# (case, toml codex policy, damage, expected refusal)
_GATEWAY_REFUSALS = {
    "codex-login-seed": ("gateway", _codex_login_seed, "credential seed violates"),
    "refs-without-gateway": (
        "subscription",
        _add_ref("BOOLEY_GATEWAY_URL"),
        "forwards gateway environment but Codex is not on the gateway",
    ),
    "both-token-sources": ("gateway", _add_ref("BOOLEY_GATEWAY_TOKEN_COMMAND"), _GATEWAY_GENERIC),
    "no-token-source": ("gateway", _drop("BOOLEY_GATEWAY_TOKEN"), _GATEWAY_GENERIC),
    "no-url": ("gateway", _drop("BOOLEY_GATEWAY_URL"), _GATEWAY_GENERIC),
    "literal-value": ("gateway", _literal_url, _GATEWAY_GENERIC),
    "model-pin-ref": ("gateway", _add_ref("BOOLEY_GATEWAY_MODEL"), _GATEWAY_GENERIC),
}


@pytest.mark.parametrize("case", list(_GATEWAY_REFUSALS))
def test_gateway_spec_refusals(issued, monkeypatch, request, case):
    codex_policy, damage, refusal = _GATEWAY_REFUSALS[case]
    toml = _GATEWAY_TOML.replace('codex = "gateway"', f'codex = "{codex_policy}"')
    project, spec, home = _gateway_spec(issued, monkeypatch, request, toml)
    runtime_spec.preview(project, fixed(spec))  # the undamaged spec previews
    damage(spec, home)
    with pytest.raises(runtime_spec.RuntimeSpecError, match=refusal):
        runtime_spec.preview(project, fixed(spec))


def _with_previous_mount(path: Path, mount: str) -> None:
    spec = json.loads(path.read_text(encoding="utf-8"))
    spec["remoteEnv"]["BOOLEY_DIR"] = mount
    path.write_bytes(json.dumps(spec).encode("utf-8"))


def test_reissue_keeps_former_mount_for_unannotated_records(
    issued_preview, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from booley.core import sandbox_layout
    from booley.runtime import job_records

    project, prepared, path, _stamp = issued_preview
    former = str(tmp_path / "former-mount")
    _with_previous_mount(path, former)

    runtime_spec.issue_prepared(project, prepared)

    source = runtime_spec.authorized_project_data_source(project)
    history = json.loads((source / ".runtime" / "sandbox-mounts.json").read_bytes())
    assert history == {"schema": 1, "mounts": [former]}
    runtime_spec.issue_prepared(project, prepared)
    assert json.loads((source / ".runtime" / "sandbox-mounts.json").read_bytes()) == history
    monkeypatch.setattr(sandbox_layout, "BOOLEY_DIR_TARGET", str(source))
    jobs = tmp_path / "jobs"
    jobs.mkdir()
    (jobs / "run-1.json").write_text(
        json.dumps(
            {
                "run_id": "run-1",
                "endpoint": "sim",
                "started_at": "t",
                "timeout_s": 60,
                "work_dir": f"{former}/worktrees/wt",
            }
        ),
        encoding="utf-8",
    )
    record = job_records.read_record("run-1", jobs)
    assert record is not None
    assert record.work_dir == str(source / "worktrees" / "wt")


def test_reissue_rebases_former_mount_records_onto_booley(
    issued_preview, monkeypatch: pytest.MonkeyPatch
) -> None:
    from booley.runtime import mount_history

    project, prepared, path, _stamp = issued_preview
    _with_previous_mount(path, "/former-mount")

    runtime_spec.issue_prepared(project, prepared)

    issued_spec = json.loads(path.read_text(encoding="utf-8"))
    assert issued_spec["remoteEnv"]["BOOLEY_DIR"] == "/booley"
    source = runtime_spec.authorized_project_data_source(project)
    history = json.loads((source / mount_history.MOUNT_HISTORY).read_bytes())
    assert history == {"schema": 1, "mounts": ["/former-mount"]}
    monkeypatch.setattr(
        mount_history, "_history_path", lambda: source / mount_history.MOUNT_HISTORY
    )
    rebased = mount_history.translate_stored_path("/former-mount/worktrees/wt", record="a Job")
    assert rebased == "/booley/worktrees/wt"


def test_issuance_refuses_external_image_without_booley_mount_point(
    issued, docker: FakeDocker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An image built for an older Booley (and one the user manages) has no /booley."""
    from booley.runtime import project_image

    project, _spec, path, _stamp = issued
    project_image.project_data_alias_capable.cache_clear()
    monkeypatch.setattr(runtime_spec, "_resolve_image_id", lambda _image: "sha256:" + "c" * 64)
    docker.answer("run", "--rm", "--entrypoint=python3", stdout="absent")
    before = path.read_bytes()

    with pytest.raises(runtime_spec.RuntimeSpecError, match="booley init --seed") as caught:
        runtime_spec.preview(project, plain_builder(project))
    project_image.project_data_alias_capable.cache_clear()

    assert "rebuild or pull" in str(caught.value)
    assert path.read_bytes() == before


def test_reissue_refuses_former_mount_overlapping_workspace(issued_preview) -> None:
    project, prepared, path, _stamp = issued_preview
    for former in ("/work", "/work/.booley", "/"):
        _with_previous_mount(path, former)
        before = path.read_bytes()

        with pytest.raises(
            runtime_spec.RuntimeSpecError, match=r"devcontainer\.json.*booley init"
        ):
            runtime_spec.issue_prepared(project, prepared)

        assert path.read_bytes() == before


def test_reissue_fails_before_replacing_spec_when_history_is_unwritable(
    issued_preview, tmp_path: Path
) -> None:
    project, prepared, path, _stamp = issued_preview
    _with_previous_mount(path, str(tmp_path / "former-mount"))
    before = path.read_bytes()
    source = runtime_spec.authorized_project_data_source(project)
    (source / ".runtime").write_bytes(b"not a directory")

    with pytest.raises(runtime_spec.RuntimeSpecError):
        runtime_spec.issue_prepared(project, prepared)

    assert path.read_bytes() == before


def test_reissue_ignores_previous_spec_without_a_mount(issued_preview) -> None:
    project, prepared, path, _stamp = issued_preview
    path.write_bytes(b"not json")

    runtime_spec.issue_prepared(project, prepared)

    source = runtime_spec.authorized_project_data_source(project)
    assert not (source / ".runtime" / "sandbox-mounts.json").exists()


def test_posix_former_mount_is_usable_on_a_windows_host(monkeypatch: pytest.MonkeyPatch) -> None:
    from pathlib import PureWindowsPath

    from booley.runtime import mount_history

    monkeypatch.setattr(mount_history, "Path", PureWindowsPath)

    mount_history._require_mount("/former-mount", PureWindowsPath("devcontainer.json"))  # type: ignore[arg-type]
    with pytest.raises(mount_history.MountHistoryError, match="unusable"):
        mount_history._require_mount("/work/x", PureWindowsPath("devcontainer.json"))  # type: ignore[arg-type]


_CLAUDE_ONLY = '[agent]\nclis = ["claude"]\n'
_CLAUDE_SUBSCRIPTION = _CLAUDE_ONLY + '\n[agent.auth]\nclaude = "subscription"\n'
_CLAUDE_API_KEY = _CLAUDE_ONLY + '\n[agent.auth]\nclaude = "api_key"\n'


def _claude_volume(spec: dict) -> str:
    return next(raw for raw in spec["mounts"] if "type=volume" in raw)


def test_unset_to_explicit_subscription_reissue_keeps_the_login_volume(
    issued, monkeypatch, request
):
    project, spec, _ = _multi_cli_project(issued, monkeypatch, request, _CLAUDE_ONLY)
    auto_spec, path = _issue_spec(project, spec)
    auto_volume = _claude_volume(auto_spec)

    project, spec, _ = _multi_cli_project(issued, monkeypatch, request, _CLAUDE_SUBSCRIPTION)
    subscription_spec, path = _issue_spec(project, spec)

    assert dc.spec_cli_policies(subscription_spec) == {"claude": "subscription"}
    assert _claude_volume(subscription_spec) == auto_volume
    runtime_spec.validate(project, subscription_spec, path)


def test_reissue_keeps_a_legacy_subscription_volume(issued, monkeypatch, request):
    project, spec, _ = _multi_cli_project(issued, monkeypatch, request, _CLAUDE_SUBSCRIPTION)
    project_id = dc.canonical_project_id(project)
    legacy = dc.state_volume_mount("claude", project_id, "subscription", legacy=True)
    # A spec issued before the volume was shared mounts the ``-subscription`` volume.
    spec["mounts"][spec["mounts"].index(_claude_volume(spec))] = legacy
    legacy_spec, path = _issue_spec(project, spec)
    runtime_spec.validate(project, legacy_spec, path)

    for _refresh in range(2):  # the kept volume survives every later refresh
        project, spec, _ = _multi_cli_project(issued, monkeypatch, request, _CLAUDE_SUBSCRIPTION)
        assert _claude_volume(spec) == legacy
        refreshed, path = _issue_spec(project, spec)
        runtime_spec.validate(project, refreshed, path)

    # Moving the CLI off ``subscription`` takes the policy's own volume.
    project, spec, _ = _multi_cli_project(issued, monkeypatch, request, _CLAUDE_API_KEY)
    assert _claude_volume(spec) == dc.state_volume_mount("claude", project_id, "api_key")

    foreign = legacy.replace(project_id, "foreign-project-id")
    spec["mounts"][spec["mounts"].index(_claude_volume(spec))] = foreign
    with pytest.raises(runtime_spec.RuntimeSpecError, match="canonical Project"):
        runtime_spec.preview(project, fixed(spec))
