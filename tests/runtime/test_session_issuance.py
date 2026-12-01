"""Universal host-issued Sandbox specification tests."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import shutil
import threading
import zoneinfo
from contextlib import contextmanager, nullcontext
from dataclasses import replace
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
    PREVIOUS_EDITOR_KEYS,
    RELEASE_051_EDITOR_KEYS,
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
from booley.core.user_paths import config_dir
from booley.eda.provisioning import authority
from booley.eda.provisioning import session_requirements as eda_requirements
from booley.eda.provisioning.licensing import flexnet_docker
from booley.eda.provisioning.policies.vivado import CONTAINER_TARGET, POLICY_REVISION, wrapper_path
from booley.harness import booley, eda_grants
from booley.runtime import devcontainer as dc
from booley.runtime import host_docker as idk
from booley.runtime import (
    inspection,
    issuance_invalidation,
    session_admission,
    session_refresh,
    session_runtime,
)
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
    images = {"sha256:image": sandbox_image("sha256:image")}
    return install_fake_docker(tmp_path / "docker-bin", monkeypatch, {}, images=images)


@pytest.fixture
def trusted_validator(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, docker: FakeDocker) -> Path:
    executable = install_trusted_validator(tmp_path, monkeypatch)
    path = os.pathsep.join((str(executable.parent), str(docker.path.parent)))
    monkeypatch.setenv("PATH", path)
    return executable


def test_pin_image_preserves_reconciled_immutable_id(monkeypatch: pytest.MonkeyPatch) -> None:
    image_id = "sha256:" + "a" * 64
    spec = {"image": "booley-sandbox"}
    monkeypatch.setattr(runtime_spec, "_resolve_image_id", lambda image: image)

    assert runtime_spec.pin_image(spec, expected_image_id=image_id) == image_id
    assert spec["image"] == image_id


def test_pin_image_rejects_reconciled_id_that_changed(monkeypatch: pytest.MonkeyPatch) -> None:
    expected = "sha256:" + "a" * 64
    monkeypatch.setattr(runtime_spec, "_resolve_image_id", lambda _image: "sha256:other")

    with pytest.raises(runtime_spec.RuntimeSpecError, match="no longer resolves"):
        runtime_spec.pin_image({"image": "booley-sandbox"}, expected_image_id=expected)


def _stub_preview_dependencies(
    project: Path,
    monkeypatch: pytest.MonkeyPatch,
    requirements: eda_requirements.SessionEdaRequirements | None = None,
) -> list[runtime_spec.SessionSpecInputs]:
    captured: list[runtime_spec.SessionSpecInputs] = []
    previewed = requirements or eda_requirements._requirements(project, None, None)
    monkeypatch.setattr(runtime_spec, "flow_enabled", lambda *_args: True)
    monkeypatch.setattr(
        runtime_spec.eda_requirements,
        "inspect_build_requirements",
        lambda *_args, **_kwargs: previewed,
    )
    monkeypatch.setattr(runtime_spec, "authorized_project_data_source", lambda _root: project)
    monkeypatch.setattr(
        runtime_spec,
        "pin_image",
        lambda spec, **_kwargs: spec.update(image="sha256:pinned") or spec["image"],
    )
    monkeypatch.setattr(runtime_spec, "_pin_initialize_command", lambda *_args: None)
    monkeypatch.setattr(runtime_spec, "_pin_project_data_mount", lambda *_args: None)
    monkeypatch.setattr(runtime_spec, "_pin_devcontainer_mount", lambda *_args: None)
    monkeypatch.setattr(runtime_spec, "_seal_with_requirements", lambda *_args: "digest")
    monkeypatch.setattr(
        runtime_spec,
        "_issuance",
        lambda *_args, **_kwargs: SimpleNamespace(project_data_layout="legacy"),
    )
    return captured


def test_preview_exposes_only_detached_inputs_and_does_not_persist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    installation = authority.Installation("vivado", "vivado", "/host/tool", "2025.2", "x86_64", 1)
    profile = authority.LicenseProfile("floating", "flexnet", "192.0.2.1", "0", 2100, 2101)
    captured = _stub_preview_dependencies(
        project, monkeypatch, eda_requirements._requirements(project, installation, profile)
    )

    def build(inputs: runtime_spec.SessionSpecInputs) -> dict:
        captured.append(inputs)
        return {"image": "booley-sandbox"}

    prepared = runtime_spec.preview(project, build)

    assert prepared.digest == "digest"
    assert prepared.spec["image"] == "sha256:pinned"
    assert captured == [prepared.inputs]
    assert prepared.inputs.project_data_source == project
    assert prepared.inputs.trusted_eda_mounts == (("/host/tool", CONTAINER_TARGET),)
    assert dict(prepared.inputs.fixed_container_environment)["XILINXD_LICENSE_FILE"] == (
        "2100@booley-license-xilinx"
    )
    assert (prepared.inputs.installation_name, prepared.inputs.license_profile_name) == (
        "vivado",
        "floating",
    )
    assert not (project / ".devcontainer" / "devcontainer.json").exists()


def test_prepared_spec_requires_prospective_issuance(tmp_path: Path) -> None:
    """A prepared spec always carries the issuance that `issue_prepared` re-derives."""
    inputs = runtime_spec.SessionSpecInputs(tmp_path, (), (), None, None)
    spec = {"image": "sha256:pinned"}

    with pytest.raises(TypeError, match="prospective_issuance"):
        runtime_spec.PreparedSessionSpec(spec, "digest", inputs)  # pyright: ignore[reportCallIssue]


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


def test_preview_inputs_carry_host_egress_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    _set_host_egress("unproxied")
    _stub_preview_dependencies(project, monkeypatch)

    prepared = runtime_spec.preview(project, lambda _inputs: {"image": "booley-sandbox"})

    assert prepared.inputs.egress == "unproxied"


def test_licensed_preview_does_not_create_authority_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = _concurrent_licensed_project(tmp_path, monkeypatch)
    lock = authority.state_dir() / "authority.lock"
    lock.unlink()
    before = authority.state_path().read_bytes()

    prepared = runtime_spec.preview(project, lambda _inputs: {"image": "booley-sandbox"})

    assert prepared.inputs.license_profile_name == "site"
    assert authority.state_path().read_bytes() == before
    assert not lock.exists()


def test_issue_prepared_revalidates_authority_and_persists_exact_preview(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    inputs = runtime_spec.SessionSpecInputs(project, (), (), None, None)
    spec = {"image": "sha256:pinned", "runArgs": []}
    prospective = SimpleNamespace(project_data_layout="legacy")
    prepared = runtime_spec.PreparedSessionSpec(spec, "digest", inputs, prospective)
    leased = SimpleNamespace()
    requirements = SimpleNamespace()
    issuance = SimpleNamespace()
    persist = Mock(return_value=issuance)
    events: list[str] = []
    monkeypatch.setattr(runtime_spec, "_spec_digest", lambda value: "digest")
    monkeypatch.setattr(runtime_spec, "flow_enabled", lambda *_args: False)
    monkeypatch.setattr(
        runtime_spec.eda_requirements,
        "lease_requirements",
        lambda *_args, **_kwargs: nullcontext(leased),
    )
    monkeypatch.setattr(
        runtime_spec,
        "_session_spec_inputs",
        lambda *_args: events.append("validate authority") or inputs,
    )
    monkeypatch.setattr(
        runtime_spec,
        "_issuance",
        lambda *_args, **_kwargs: events.append("validate policy") or prospective,
    )
    monkeypatch.setattr(
        runtime_spec.eda_requirements,
        "prepare_runtime_dependencies",
        lambda *_args, **_kwargs: events.append("prepare dependencies") or requirements,
    )
    monkeypatch.setattr(runtime_spec, "_persist_prepared", persist)

    result = runtime_spec.issue_prepared(project, prepared)

    assert result is issuance
    assert events == ["validate authority", "validate policy", "prepare dependencies"]
    persist.assert_called_once_with(project, prepared, requirements=requirements)


def test_issue_prepared_rejects_authority_drift_before_persisting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    prospective = SimpleNamespace(project_data_layout="legacy")
    prepared = runtime_spec.PreparedSessionSpec(
        {"image": "sha256:pinned", "runArgs": []},
        "digest",
        runtime_spec.SessionSpecInputs(project, (), (), None, None),
        prospective,
    )
    changed = runtime_spec.SessionSpecInputs(project, (), (), "vivado-new", "license-new")
    leased = SimpleNamespace()
    persist = Mock()
    prepare_dependencies = Mock(side_effect=pytest.fail)
    monkeypatch.setattr(runtime_spec, "_spec_digest", lambda value: "digest")
    monkeypatch.setattr(runtime_spec, "flow_enabled", lambda *_args: False)
    monkeypatch.setattr(
        runtime_spec.eda_requirements,
        "lease_requirements",
        lambda *_args, **_kwargs: nullcontext(leased),
    )
    monkeypatch.setattr(runtime_spec, "_session_spec_inputs", lambda *_args: changed)
    monkeypatch.setattr(runtime_spec, "_issuance", lambda *_args, **_kwargs: prospective)
    monkeypatch.setattr(
        runtime_spec.eda_requirements, "prepare_runtime_dependencies", prepare_dependencies
    )
    monkeypatch.setattr(runtime_spec, "_persist_prepared", persist)

    with pytest.raises(runtime_spec.RuntimeSpecError, match="authority changed") as caught:
        runtime_spec.issue_prepared(project, prepared)

    assert "installation_name <none> -> vivado-new" in str(caught.value)
    assert "license_profile_name <none> -> license-new" in str(caught.value)

    prepare_dependencies.assert_not_called()
    persist.assert_not_called()


def _preview_for_rollback(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> runtime_spec.PreparedSessionSpec:
    """Preview an empty-EDA spec that `issue_prepared` accepts after revalidation."""
    _stub_preview_dependencies(project, monkeypatch)
    monkeypatch.setattr(runtime_spec, "_spec_digest", lambda _spec: "digest")
    return runtime_spec.preview(project, lambda _inputs: {"image": "booley-sandbox"})


def test_prepared_issue_restores_previous_spec_when_issuance_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, docker: FakeDocker
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    path = project / ".devcontainer" / "devcontainer.json"
    path.parent.mkdir()
    path.write_text("previous\n", encoding="utf-8")
    previous_issuance = runtime_spec.Issuance(
        version=runtime_spec.STAMP_VERSION,
        project_root=str(project),
        spec_sha256="a" * 64,
        image="sha256:old",
        image_id="sha256:old",
        keeper_image=runtime_spec.keeper_image(project),
        policy_revision=0,
        installation=None,
        license_profile=None,
        wrapper_sha256=None,
        relay_image_id=None,
        validator_sha256="b" * 64,
        file_sha256="c" * 64,
        project_data_source=str(project),
    )
    stamp = runtime_spec.stamp_path(project)
    runtime_spec._write_stamp(stamp, previous_issuance)
    docker.images["sha256:old"] = "sha256:old"
    monkeypatch.setattr(runtime_spec, "_resolve_image_id", lambda _image: "sha256:old")
    monkeypatch.setattr(runtime_spec, "_keeper_image_id", lambda _image: "sha256:old")

    def write_devcontainer(_project: Path, _spec: dict) -> Path:
        path.write_text("prospective\n", encoding="utf-8")
        return path

    def fail_after_stamp_write(*_args) -> None:
        stamp.write_text("replacement", encoding="utf-8")
        raise runtime_spec.RuntimeSpecError("failed")

    monkeypatch.setattr(dc, "write_devcontainer", write_devcontainer)
    monkeypatch.setattr(runtime_spec, "_issue_document_with_requirements", fail_after_stamp_write)
    prepared = _preview_for_rollback(project, monkeypatch)

    with pytest.raises(runtime_spec.RuntimeSpecError, match="failed"):
        runtime_spec.issue_prepared(project, prepared)

    assert path.read_text(encoding="utf-8") == "previous\n"
    assert runtime_spec._load_stamp(stamp) == previous_issuance
    assert docker.images[previous_issuance.keeper_image] == "sha256:old"
    assert ["image", "tag", "sha256:old", previous_issuance.keeper_image] in docker.calls


def test_prepared_issue_restores_spec_when_writer_partially_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, docker: FakeDocker
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    path = project / ".devcontainer" / "devcontainer.json"
    path.parent.mkdir()
    path.write_text("previous\n", encoding="utf-8")
    prepared = _preview_for_rollback(project, monkeypatch)

    def partial_write(_project: Path, _spec: dict) -> Path:
        path.write_text("partial", encoding="utf-8")
        raise OSError("disk full")

    monkeypatch.setattr(dc, "write_devcontainer", partial_write)

    with pytest.raises(OSError, match="disk full"):
        runtime_spec.issue_prepared(project, prepared)

    assert path.read_text(encoding="utf-8") == "previous\n"


def test_failed_first_issue_removes_new_keeper_tag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, docker: FakeDocker
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    prepared = _preview_for_rollback(project, monkeypatch)
    monkeypatch.setattr(
        dc, "write_devcontainer", lambda *_args: (_ for _ in ()).throw(OSError("disk full"))
    )

    with pytest.raises(OSError, match="disk full"):
        runtime_spec.issue_prepared(project, prepared)

    assert docker.removals() == [["image", "rm", "--no-prune", runtime_spec.keeper_image(project)]]


def test_issue_fails_before_writing_when_keeper_state_cannot_be_inspected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, docker: FakeDocker
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    prepared = _preview_for_rollback(project, monkeypatch)
    writer = Mock()
    monkeypatch.setattr(dc, "write_devcontainer", writer)
    docker.answer("image", "inspect", code=1, stderr="Cannot connect to the Docker daemon")

    with pytest.raises(runtime_spec.RuntimeSpecError, match="cannot snapshot"):
        runtime_spec.issue_prepared(project, prepared)

    writer.assert_not_called()


def _concurrent_licensed_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    reset_cache()
    project = tmp_path / "project"
    booley_dir = project / ".booley"
    booley_dir.mkdir(parents=True)
    (booley_dir / "booley.toml").write_text(
        '[flows.fpga]\nenabled = true\n[eda.vivado]\nprovisioning = "image"\n', encoding="utf-8"
    )
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    profile = eda_grant_support.register_license("site")
    eda_grant_support.add_grant(project, "vivado", license_profile=profile.name)
    monkeypatch.setattr(eda_requirements, "ensure_relay_image", lambda **_kwargs: False)
    monkeypatch.setattr(eda_requirements, "_relay_image_id", lambda _runner: "sha256:" + "d" * 64)
    monkeypatch.setattr(runtime_spec, "pin_image", lambda *_args, **_kwargs: "sha256:image")
    monkeypatch.setattr(runtime_spec, "_pin_initialize_command", lambda *_args: None)
    monkeypatch.setattr(runtime_spec, "_pin_project_data_mount", lambda *_args: None)
    monkeypatch.setattr(runtime_spec, "_pin_devcontainer_mount", lambda *_args: None)
    monkeypatch.setattr(runtime_spec, "_seal_with_requirements", lambda *_args: "digest")
    monkeypatch.setattr(runtime_spec, "_spec_digest", lambda _spec: "digest")
    monkeypatch.setattr(
        runtime_spec,
        "_issuance",
        lambda *_args, **_kwargs: SimpleNamespace(project_data_layout="legacy"),
    )
    monkeypatch.setattr(
        flexnet_docker, "cleanup_project_resources_for_identity", lambda _root, **_kwargs: ()
    )
    return project


def test_builder_issuance_serializes_with_concurrent_grant_revoke(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = _concurrent_licensed_project(tmp_path, monkeypatch)

    persistence_entered = threading.Event()
    allow_persistence = threading.Event()
    issue_done = threading.Event()
    revoke_done = threading.Event()
    errors: list[BaseException] = []

    def persist(*_args, **_kwargs):
        persistence_entered.set()
        if not allow_persistence.wait(2 * hang_guard_s()):
            raise runtime_spec.RuntimeSpecError("test persistence gate timed out")
        return object()

    monkeypatch.setattr(runtime_spec, "_persist_prepared", persist)

    def run_issue() -> None:
        try:
            prepared = runtime_spec.preview(project, lambda _inputs: {"image": "booley-sandbox"})
            runtime_spec.issue_prepared(project, prepared)
        except RuntimeError as exc:  # pragma: no cover - asserted below
            errors.append(exc)
        finally:
            issue_done.set()

    def run_revoke() -> None:
        try:
            eda_grants.GrantCoordinator().revoke(project, "vivado")
        except RuntimeError as exc:  # pragma: no cover - asserted below
            errors.append(exc)
        finally:
            revoke_done.set()

    issuer = threading.Thread(target=run_issue)
    issuer.start()
    assert persistence_entered.wait(hang_guard_s())
    revoker = threading.Thread(target=run_revoke)
    revoker.start()
    assert not revoke_done.wait(0.2)
    allow_persistence.set()
    issuer.join(hang_guard_s())
    revoker.join(hang_guard_s())

    assert issue_done.is_set() and revoke_done.is_set()
    assert errors == []
    reset_cache()


def test_resolve_image_id_rejects_missing_runtime_image(docker: FakeDocker) -> None:
    with pytest.raises(runtime_spec.RuntimeSpecError, match="cannot resolve Sandbox Image"):
        runtime_spec._resolve_image_id("missing:latest")


def test_resolve_image_id_reports_docker_failure_naming_the_image(docker: FakeDocker) -> None:
    docker.answer("image", "inspect", "busy:latest", code=1, stderr="daemon down")

    with pytest.raises(runtime_spec.RuntimeSpecError, match=r"'busy:latest'.*daemon down"):
        runtime_spec._resolve_image_id("busy:latest")


@pytest.fixture
def issued_preview(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, trusted_validator: Path):
    del trusted_validator
    project = tmp_path / "project"
    project.mkdir()
    (project / ".booley").mkdir()
    host_skill = tmp_path / "host-skills" / "example-skill"
    host_skill.mkdir(parents=True)
    (host_skill / "SKILL.md").write_text("# Example skill\n", encoding="utf-8")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setattr(runtime_spec, "_resolve_image_id", lambda _image: "sha256:image")
    monkeypatch.setattr(
        runtime_spec, "_keeper_image_id", lambda _image: "sha256:image", raising=False
    )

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
    _project, spec, _path, stamp = issued
    assert spec["containerEnv"].get("BOOLEY_SANDBOX_IMAGE_ID") == stamp.image_id
    assert runtime_spec._spec_digest(spec) == stamp.spec_sha256
    spec["containerEnv"]["BOOLEY_SANDBOX_IMAGE_ID"] = "sha256:" + "f" * 64
    assert runtime_spec._spec_digest(spec) != stamp.spec_sha256


def test_every_project_requires_exact_host_stamp(issued) -> None:
    project, spec, path, stamp = issued
    assert runtime_spec.validate(project, spec, path) == stamp
    runtime_spec.stamp_path(project).unlink()
    with pytest.raises(runtime_spec.RuntimeSpecError) as raised:
        runtime_spec.validate(project, spec, path)
    assert str(raised.value) == _WITHDRAWN_ISSUANCE
    assert isinstance(raised.value.__cause__, FileNotFoundError)


def _egress_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    project = tmp_path / "project"
    (project / ".booley").mkdir(parents=True)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setattr(runtime_spec, "_resolve_image_id", lambda _image: "sha256:image")
    monkeypatch.setattr(runtime_spec, "_keeper_image_id", lambda _image: "sha256:image")
    return project


def _license_profile_stubs(monkeypatch: pytest.MonkeyPatch, profile: SimpleNamespace) -> None:
    """Make an active image-provisioned Vivado Flow resolve *profile* at preview and issue time.

    Stubs the Flow and EDA config instead of writing ``booley.toml``, because host
    provisioning configuration is rejected on Windows.
    """

    @contextmanager
    def leased(_project: Path, _host_provisioning: bool):
        yield None, profile

    monkeypatch.setattr(runtime_spec, "flow_enabled", lambda *_args: True)
    monkeypatch.setattr(
        eda_requirements,
        "load_eda_config",
        lambda _project: {"vivado": SimpleNamespace(provisioning="image")},
    )
    monkeypatch.setattr(authority, "resolve_for_inspection", lambda *_args: (None, profile))
    monkeypatch.setattr(authority, "resolve_for_issuance", leased)


def _issue_in_mode(
    project: Path, egress: str, monkeypatch: pytest.MonkeyPatch
) -> tuple[dict, Path]:
    """Preview and issue an unlicensed spec in one egress mode."""

    prepared, path, _stamp = issue_built(project, plain_builder(project, egress=egress))
    return prepared.spec, path


@pytest.mark.parametrize(
    "spec_mode, host_mode",
    [
        pytest.param("proxy", "unproxied", id="proxy-spec-under-unproxied-policy"),
        pytest.param("unproxied", "proxy", id="unproxied-spec-under-proxy-policy"),
    ],
)
def test_validate_rejects_spec_in_other_egress_mode(
    tmp_path, monkeypatch, trusted_validator, spec_mode, host_mode
) -> None:
    del trusted_validator
    project = _egress_project(tmp_path, monkeypatch)
    _set_host_egress(spec_mode)
    spec, path = _issue_in_mode(project, spec_mode, monkeypatch)
    _set_host_egress(host_mode)
    with pytest.raises(runtime_spec.EgressDriftError, match=f"egress = '{host_mode}'"):
        runtime_spec.validate(project, spec, path)


@pytest.mark.skipif(
    "Asia/Tbilisi" not in zoneinfo.available_timezones(),
    reason="needs the IANA zone database (Windows has none without tzdata)",
)
def test_iana_local_timezone_spec_issues_and_validates(
    tmp_path, monkeypatch, trusted_validator
) -> None:
    del trusted_validator
    project = _egress_project(tmp_path, monkeypatch)
    prepared, path, _stamp = issue_built(
        project, plain_builder(project, local_timezone="Asia/Tbilisi")
    )
    assert prepared.spec["containerEnv"]["TZ"] == "Asia/Tbilisi"
    runtime_spec.validate(project, prepared.spec, path)


def test_unproxied_policy_issues_and_validates_unproxied_spec(
    tmp_path, monkeypatch, trusted_validator
) -> None:
    del trusted_validator
    project = _egress_project(tmp_path, monkeypatch)
    _set_host_egress("unproxied")
    spec, path = _issue_in_mode(project, "unproxied", monkeypatch)
    assert runtime_spec.validate(project, spec, path).spec_sha256 == runtime_spec._spec_digest(
        spec
    )


def test_policy_switch_is_cured_by_reissuing_in_host_mode(issued) -> None:
    project, spec, path, _stamp = issued
    _set_host_egress("unproxied")
    with pytest.raises(runtime_spec.EgressDriftError):
        runtime_spec.validate(project, spec, path)

    def build(inputs: runtime_spec.SessionSpecInputs) -> dict:
        return build_spec(
            dc.APP_NONE,
            mcp_start_command=dc.mcp_post_start_command(),
            protected_devcontainer_source=str(project / ".devcontainer"),
            fixed_container_env=dict(inputs.fixed_container_environment),
            egress=inputs.egress,
        )

    prepared = runtime_spec.preview(project, build)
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


def _pre_030_stamp_path(project: Path) -> Path:
    """Where releases before 0.3.0 kept the host-issued stamp."""
    identity = hashlib.sha256(str(project.resolve()).encode()).hexdigest()
    return config_dir() / "eda" / "session-specs" / f"{identity}.json"


def _rewrite_stamp(project: Path, mutate) -> None:
    """Rewrite the persisted stamp document in place, keeping its private mode."""
    path = runtime_spec.stamp_path(project)
    document = json.loads(path.read_text(encoding="utf-8"))
    mutate(document)
    path.write_text(json.dumps(document), encoding="utf-8")
    path.chmod(0o600)


def test_pre_bump_stamp_version_is_rejected(issued) -> None:
    project, spec, path, _stamp = issued
    _rewrite_stamp(project, lambda document: document.__setitem__("version", 4))
    with pytest.raises(runtime_spec.RuntimeSpecError, match=r"corrupt.*unsupported version"):
        runtime_spec.validate(project, spec, path)


def test_stamp_at_legacy_location_is_not_read(issued) -> None:
    project, spec, path, _stamp = issued
    current = runtime_spec.stamp_path(project)
    legacy = _pre_030_stamp_path(project)
    legacy.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    current.replace(legacy)
    with pytest.raises(runtime_spec.RuntimeSpecError) as raised:
        runtime_spec.validate(project, spec, path)
    assert str(raised.value) == _WITHDRAWN_ISSUANCE
    assert legacy.is_file()


def _move_stamp_to_legacy_location(project: Path) -> None:
    legacy = _pre_030_stamp_path(project)
    legacy.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    runtime_spec.stamp_path(project).replace(legacy)


def _reissue(project: Path, mutate) -> None:
    """Re-issue the Sandbox as another Booley would have written it, after *mutate*."""
    path = dc.devcontainer_path(project)
    spec = json.loads(path.read_text(encoding="utf-8"))
    mutate(spec)
    digest = runtime_spec._spec_digest(spec)
    run_args = spec["runArgs"]
    old = next(arg for arg in run_args if arg.startswith("booley.spec-digest="))
    run_args[run_args.index(old)] = f"booley.spec-digest={digest}"
    written = dc.write_devcontainer(project, spec)

    def restamp(document: dict) -> None:
        document["spec_sha256"] = digest
        document["file_sha256"] = runtime_spec._file_sha256(written)

    _rewrite_stamp(project, restamp)


def _issue_with_retired_mcp_variable(project: Path) -> None:
    """Re-issue the Sandbox as a Booley that set only the retired MCP variable (issue 4547)."""

    def retire(spec: dict) -> None:
        spec["remoteEnv"].pop("BOOLEY_MCP_DEVELOPER_AGENT", None)
        spec["remoteEnv"]["BOOLEY_MCP_MODE"] = "interactive"

    _reissue(project, retire)


def _issue_with_editor_keys(editor_keys: dict):
    """Re-issue the Sandbox as a release that still wrote *editor_keys* (issue 6097)."""

    def damage(project: Path) -> None:
        _reissue(project, lambda spec: spec.update(copy.deepcopy(editor_keys)))

    return damage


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


def _issue_previous_release_spec(project: Path, _devcontainer: Path) -> None:
    _issue_with_editor_keys(PREVIOUS_EDITOR_KEYS)(project)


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
        pytest.param(_issue_previous_release_spec, None, id="pre-change-spec"),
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
        assert booley._cmd_session(args, project) == 2
        error = capsys.readouterr().err
        assert _WITHDRAWN_ISSUANCE in error
        assert "corrupt" not in error
    assert docker.calls == []


def test_inspect_prepared_accepts_exact_current_issuance(issued) -> None:
    project, spec, _path, stamp = issued
    prepared = runtime_spec.PreparedSessionSpec(
        spec=spec,
        digest=stamp.spec_sha256,
        inputs=runtime_spec.SessionSpecInputs(project / ".booley", (), (), None, None),
        prospective_issuance=stamp,
    )

    assert runtime_spec.inspect_prepared(project, prepared) == stamp


def test_inspect_prepared_rejects_different_desired_spec(issued) -> None:
    project, spec, _path, stamp = issued
    desired = json.loads(json.dumps(spec))
    desired["name"] = "changed desired spec"
    prepared = runtime_spec.PreparedSessionSpec(
        spec=desired,
        digest=runtime_spec._spec_digest(desired),
        inputs=runtime_spec.SessionSpecInputs(project / ".booley", (), (), None, None),
        prospective_issuance=stamp,
    )

    with pytest.raises(runtime_spec.RuntimeSpecError, match="prepared specification"):
        runtime_spec.inspect_prepared(project, prepared)


def test_inspect_prepared_rejects_missing_document_without_creating_it(issued) -> None:
    project, spec, path, stamp = issued
    path.unlink()
    prepared = runtime_spec.PreparedSessionSpec(
        spec=spec,
        digest=stamp.spec_sha256,
        inputs=runtime_spec.SessionSpecInputs(project / ".booley", (), (), None, None),
        prospective_issuance=stamp,
    )

    with pytest.raises(runtime_spec.RuntimeSpecError, match="missing"):
        runtime_spec.inspect_prepared(project, prepared)

    assert not path.exists()


def _use_legacy_registrar(spec: dict) -> None:
    for key in ("postCreateCommand", "postStartCommand"):
        spec[key] = spec[key].replace("booley.harness.incontainer", "booley.runtime.incontainer")


def _drop_editor_keys(spec: dict) -> None:
    for key in PREVIOUS_EDITOR_KEYS:
        spec.pop(key, None)


def _add_previous_editor_key(key: str):
    def mutate(spec: dict) -> None:
        spec[key] = copy.deepcopy(PREVIOUS_EDITOR_KEYS[key])

    return mutate


@pytest.mark.parametrize(
    ("mutate", "refusal"),
    [
        pytest.param(lambda _spec: None, None, id="current"),
        pytest.param(
            _use_legacy_registrar, "differs from fixed Booley policy", id="legacy-registrar"
        ),
        pytest.param(_drop_editor_keys, None, id="no-editor-keys"),
        pytest.param(
            _add_previous_editor_key("postAttachCommand"),
            "unsupported escape surface: postAttachCommand",
            id="previous-release-attach-hook",
        ),
        pytest.param(
            _add_previous_editor_key("customizations"),
            "unsupported escape surface: customizations",
            id="previous-release-customizations",
        ),
    ],
)
def test_issued_spec_accepts_only_the_current_lifecycle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    trusted_validator: Path,
    mutate,
    refusal: str | None,
) -> None:
    """Issue-time preview and `validate()` of an on-disk spec share one spec check.

    Both run `_validate_generated_spec`, so the refusal at issuance is the one a stale
    issued spec meets.
    """
    del trusted_validator
    project = tmp_path / "project"
    project.mkdir()
    (project / ".booley").mkdir()
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setattr(runtime_spec, "_resolve_image_id", lambda _image: "sha256:image")
    monkeypatch.setattr(runtime_spec, "_keeper_image_id", lambda _image: "sha256:image")

    def build(_inputs):
        spec = build_spec(
            dc.APP_NONE,
            mcp_start_command=dc.mcp_post_start_command(),
            protected_devcontainer_source=str(project / ".devcontainer"),
        )
        mutate(spec)
        return spec

    if refusal is not None:
        with pytest.raises(runtime_spec.RuntimeSpecError, match=refusal):
            issue_built(project, build)
        return
    prepared, path, stamp = issue_built(project, build)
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


def test_recovery_snapshot_rejects_different_project_identity(issued, monkeypatch) -> None:
    project, _spec, _path, stamp = issued
    monkeypatch.setattr(
        runtime_spec,
        "_load_stamp",
        lambda _path: replace(stamp, project_root=str(project.parent / "other")),
    )

    with pytest.raises(runtime_spec.RuntimeSpecError, match="different Project"):
        runtime_spec.load_issued_snapshot(project)


def test_recovery_snapshot_rejects_different_keeper(issued, monkeypatch) -> None:
    project, _spec, _path, stamp = issued
    monkeypatch.setattr(
        runtime_spec, "_load_stamp", lambda _path: replace(stamp, keeper_image="foreign:session")
    )

    with pytest.raises(runtime_spec.RuntimeSpecError, match="keeper differs from this Project"):
        runtime_spec.load_issued_snapshot(project)


def test_no_eda_issuance_and_validation_never_open_authority_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, trusted_validator: Path
) -> None:
    del trusted_validator
    reset_cache()
    project = tmp_path / "project"
    project.mkdir()
    (project / ".booley").mkdir()
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setattr(runtime_spec, "_resolve_image_id", lambda _image: "sha256:image")
    monkeypatch.setattr(runtime_spec, "_keeper_image_id", lambda _image: "sha256:image")

    authority.state_dir().mkdir(parents=True, mode=0o700)
    authority.state_dir().parent.chmod(0o700)
    authority.state_dir().parent.parent.chmod(0o700)
    authority.state_path().write_text("not valid authority JSON", encoding="utf-8")
    authority.state_path().chmod(0o400)
    for resolver in ("resolve_for_inspection", "resolve_for_issuance"):
        monkeypatch.setattr(
            authority,
            resolver,
            lambda *_args, **_kwargs: pytest.fail("no-EDA runtime opened the authority store"),
        )

    prepared, path, stamp = issue_built(project, plain_builder(project))

    assert PREVIOUS_EDITOR_KEYS.keys().isdisjoint(prepared.spec)
    assert runtime_spec.validate(project, prepared.spec, path) == stamp
    assert authority.state_path().read_text(encoding="utf-8") == "not valid authority JSON"
    assert not (authority.state_dir() / "authority.lock").exists()

    authority.state_dir().chmod(0o500)
    try:
        monkeypatch.setattr(session_runtime, "_warn_on_image_drift", lambda *_args: None)
        monkeypatch.setattr(session_runtime, "_warn_on_stale_booley_bake", lambda *_args: None)
        monkeypatch.setattr(
            session_runtime, "_warn_on_stale_session_containers", lambda *_args: None
        )
        monkeypatch.setattr(session_runtime, "_preflight", lambda *_args, **_kwargs: None)
        monkeypatch.setattr(session_admission, "admit_start", lambda *_args, **_kwargs: None)
        monkeypatch.setattr(
            session_admission, "running_project_sandboxes", lambda *_args, **_kwargs: ()
        )
        monkeypatch.setattr(session_runtime.idk, "container_exists", lambda _name: False)
        monkeypatch.setattr(session_runtime, "_strict_all_sandbox_states", lambda _project_id: [])
        monkeypatch.setattr(session_runtime, "_create_session_container", lambda *_args: None)
        monkeypatch.setattr(session_runtime, "_run_hook", lambda *_args: None)

        assert session_runtime.up(project).startswith("booley-session-")
    finally:
        authority.state_dir().chmod(0o700)


def test_runtime_spec_rejects_non_mapping_container_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, trusted_validator: Path
) -> None:
    del trusted_validator
    project = tmp_path / "project"
    project.mkdir()
    (project / ".booley").mkdir()
    monkeypatch.setattr(runtime_spec, "_resolve_image_id", lambda _image: "sha256:image")
    monkeypatch.setattr(runtime_spec, "_keeper_image_id", lambda _image: "sha256:image")
    prepared = runtime_spec.preview(
        project,
        lambda _inputs: build_spec(
            dc.APP_NONE, protected_devcontainer_source=str(project / ".devcontainer")
        ),
    )
    stale = damaged(prepared, lambda spec: spec.update(containerEnv=[]))

    with pytest.raises(
        runtime_spec.RuntimeSpecError, match="environment sections must be objects"
    ):
        runtime_spec.issue_prepared(project, stale)


def test_host_eda_issuance_still_requires_authority(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, trusted_validator: Path
) -> None:
    del trusted_validator
    project = tmp_path / "project"
    booley_dir = project / ".booley"
    booley_dir.mkdir(parents=True)
    (booley_dir / "booley.toml").write_text(
        '[eda.vivado]\nprovisioning = "host"\n', encoding="utf-8"
    )
    monkeypatch.setattr(
        eda_requirements,
        "load_eda_config",
        lambda _project: {"vivado": SimpleNamespace(provisioning="host")},
    )
    monkeypatch.setattr(runtime_spec, "flow_enabled", lambda *_args: True)
    monkeypatch.setattr(runtime_spec, "_resolve_image_id", lambda _image: "sha256:image")
    monkeypatch.setattr(runtime_spec, "_keeper_image_id", lambda _image: "sha256:image")

    build = plain_builder(project)

    def inspected(_project: Path, host_provisioning: bool):
        assert host_provisioning is True
        return None, None

    @contextmanager
    def required(_project: Path, host_provisioning: bool):
        assert host_provisioning is True
        raise authority.AuthorityError("host EDA authority was checked")
        yield None, None

    monkeypatch.setattr(authority, "resolve_for_inspection", inspected)
    prepared = runtime_spec.preview(project, build)
    monkeypatch.setattr(authority, "resolve_for_issuance", required)
    monkeypatch.setattr(
        authority,
        "resolve_for_inspection",
        lambda *_args: (_ for _ in ()).throw(authority.AuthorityError("host EDA preview checked")),
    )

    with pytest.raises(runtime_spec.RuntimeSpecError, match="host EDA preview checked"):
        runtime_spec.preview(project, build)
    with pytest.raises(runtime_spec.RuntimeSpecError, match="host EDA authority was checked"):
        runtime_spec.issue_prepared(project, prepared)


def test_requested_license_requires_issued_profile_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    profile = SimpleNamespace(name="site")
    monkeypatch.setattr(eda_requirements, "_optional_license", lambda _project: profile)

    assert runtime_spec.requested_license(tmp_path, expected_name="site") is profile
    with pytest.raises(runtime_spec.RuntimeSpecError, match="differs from the issued Sandbox"):
        runtime_spec.requested_license(tmp_path, expected_name="other")


def test_active_image_vivado_cannot_omit_license_marker_to_bypass_authority(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, trusted_validator: Path
) -> None:
    del trusted_validator
    project = tmp_path / "project"
    project.mkdir()
    (project / ".booley").mkdir()
    monkeypatch.setattr(runtime_spec, "flow_enabled", lambda *_args: True)
    monkeypatch.setattr(
        eda_requirements,
        "load_eda_config",
        lambda _project: {"vivado": SimpleNamespace(provisioning="image")},
    )
    monkeypatch.setattr(runtime_spec, "_resolve_image_id", lambda _image: "sha256:image")
    monkeypatch.setattr(runtime_spec, "_keeper_image_id", lambda _image: "sha256:image")

    @contextmanager
    def required(*_args):
        raise authority.AuthorityError("active Vivado authority was checked")
        yield None, None

    build = plain_builder(project)

    monkeypatch.setattr(authority, "resolve_for_inspection", lambda *_args: (None, None))
    prepared = runtime_spec.preview(project, build)
    monkeypatch.setattr(authority, "resolve_for_issuance", required)

    with pytest.raises(runtime_spec.RuntimeSpecError, match="active Vivado authority was checked"):
        runtime_spec.issue_prepared(project, prepared)
    monkeypatch.setattr(
        authority,
        "resolve_for_inspection",
        lambda *_args: (_ for _ in ()).throw(authority.AuthorityError("active Vivado inspected")),
    )
    with pytest.raises(runtime_spec.RuntimeSpecError, match="active Vivado inspected"):
        runtime_spec.preview(project, build)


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


def test_generated_bind_without_source_is_rejected() -> None:
    with pytest.raises(
        runtime_spec.RuntimeSpecError,
        match=r"generated bind source for /missing-source is missing",
    ):
        runtime_spec._validate_bind_sources(["target=/missing-source,type=bind,readonly"])


def test_generated_bind_without_target_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(
        runtime_spec.RuntimeSpecError,
        match=re.escape(f"generated bind target for {tmp_path} is missing"),
    ):
        runtime_spec._validate_bind_sources([f"source={tmp_path},type=bind,readonly"])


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
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, trusted_validator: Path, operation: str
) -> None:
    del trusted_validator
    project = tmp_path / "project"
    project.mkdir()
    (project / ".booley").mkdir()
    vivado_root = tmp_path / "Vivado-2025.2"
    vivado_root.mkdir()
    vivado_source = docker_mount_path(vivado_root)
    installation = authority.Installation(
        "site-vivado", "vivado", vivado_source, "2025.2", "linux-x86_64", POLICY_REVISION
    )
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setattr(runtime_spec, "flow_enabled", lambda *_args: True)
    monkeypatch.setattr(
        eda_requirements,
        "load_eda_config",
        lambda _project: {"vivado": SimpleNamespace(provisioning="host")},
    )
    monkeypatch.setattr(runtime_spec, "_resolve_image_id", lambda _image: "sha256:image")
    monkeypatch.setattr(runtime_spec, "_keeper_image_id", lambda _image: "sha256:image")
    monkeypatch.setattr(runtime_spec, "_validate_image_contract", lambda _image: None)

    @contextmanager
    def resolved(*_args):
        yield installation, None

    monkeypatch.setattr(authority, "resolve_for_inspection", lambda *_args: (installation, None))
    monkeypatch.setattr(authority, "resolve_for_issuance", resolved)
    prepared, path, _stamp = issue_built(
        project,
        lambda inputs: build_spec(
            dc.APP_NONE,
            mcp_start_command=dc.mcp_post_start_command(),
            trusted_eda_mounts=inputs.trusted_eda_mounts,
            protected_devcontainer_source=str(project / ".devcontainer"),
        ),
    )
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


def test_issuance_records_project_scoped_image_keeper(issued) -> None:
    project, _spec, _path, stamp = issued
    assert stamp.keeper_image == runtime_spec.keeper_image(project)
    assert stamp.keeper_image.startswith("booley-issued-")
    assert stamp.keeper_image.endswith(":session")


def test_validate_rejects_missing_issued_image_keeper(issued, monkeypatch) -> None:
    project, spec, path, _stamp = issued

    monkeypatch.setattr(runtime_spec, "_keeper_image_id", lambda _image: None)
    with pytest.raises(runtime_spec.RuntimeSpecError, match="keeper is missing"):
        runtime_spec.validate(project, spec, path)


# Captured at import, before any test patches them, so a test that needs the
# real image lookups (not a fixture's constant stand-ins) can put them back.
_REAL_IMAGE_LOOKUPS = {
    name: getattr(runtime_spec, name)
    for name in ("_resolve_image_id", "_keeper_image_id")
    if hasattr(runtime_spec, name)
}


def _use_real_image_lookups(monkeypatch: pytest.MonkeyPatch) -> None:
    """Replace the ``issued`` fixtures' constant stand-ins, so Docker answers the lookups."""
    for name, real in _REAL_IMAGE_LOOKUPS.items():
        monkeypatch.setattr(runtime_spec, name, real)


def _fail_keeper_lookup(
    docker: FakeDocker, monkeypatch: pytest.MonkeyPatch, stamp: runtime_spec.Issuance
) -> None:
    """Let the runtime image resolve through Docker but the keeper lookup fail."""
    _use_real_image_lookups(monkeypatch)
    docker.images = {stamp.image: stamp.image_id, stamp.image_id: stamp.image_id}
    error = "Cannot connect to the Docker daemon"
    docker.answer("image", "inspect", stamp.keeper_image, code=1, stderr=error)


def test_keeper_docker_failure_is_not_reported_as_missing(issued, docker, monkeypatch) -> None:
    project, spec, path, stamp = issued
    _fail_keeper_lookup(docker, monkeypatch, stamp)

    with pytest.raises(runtime_spec.RuntimeSpecError, match="Cannot connect") as caught:
        runtime_spec.validate(project, spec, path)

    assert "keeper is missing" not in str(caught.value)
    assert stamp.keeper_image in str(caught.value)


def test_retain_keeper_docker_failure_names_keeper_and_never_retags(
    issued, docker: FakeDocker, monkeypatch
) -> None:
    _project, _spec, _path, stamp = issued
    _fail_keeper_lookup(docker, monkeypatch, stamp)
    docker.forget_calls()

    with pytest.raises(runtime_spec.RuntimeSpecError, match="Cannot connect") as caught:
        runtime_spec._retain_issued_image(stamp)

    assert stamp.keeper_image in str(caught.value)
    assert not any(call[:2] == ["image", "tag"] for call in docker.calls)


def test_validate_rejects_runtime_image_digest_drift(issued, monkeypatch) -> None:
    project, spec, path, stamp = issued
    monkeypatch.setattr(runtime_spec, "_resolve_image_id", lambda _image: "sha256:other")
    monkeypatch.setattr(runtime_spec, "_keeper_image_id", lambda _image: "sha256:other")

    with pytest.raises(runtime_spec.RuntimeSpecError, match="tag/digest has drifted") as caught:
        runtime_spec.validate(project, spec, path)

    assert f"image_id {stamp.image_id} -> sha256:other" in str(caught.value)
    assert "; image " not in str(caught.value)


def test_validate_rejects_keeper_for_another_project(issued, monkeypatch) -> None:
    project, spec, path, stamp = issued
    monkeypatch.setattr(
        runtime_spec,
        "authenticate",
        lambda *_args: replace(stamp, keeper_image="booley-issued-foreign:session"),
    )

    with pytest.raises(runtime_spec.RuntimeSpecError, match="keeper differs from this Project"):
        runtime_spec.validate(project, spec, path)


def test_validate_rejects_keeper_pointing_at_other_bytes(issued, monkeypatch) -> None:
    project, spec, path, stamp = issued

    monkeypatch.setattr(runtime_spec, "_resolve_image_id", lambda _image: stamp.image_id)
    monkeypatch.setattr(runtime_spec, "_keeper_image_id", lambda _image: "sha256:other")
    with pytest.raises(runtime_spec.RuntimeSpecError, match="keeper points at different bytes"):
        runtime_spec.validate(project, spec, path)


def test_reissuance_moves_keeper_to_new_immutable_image(
    issued, docker: FakeDocker, monkeypatch
) -> None:
    _project, _spec, _path, stamp = issued
    old_id = "sha256:" + "a" * 64
    new_id = "sha256:" + "b" * 64
    _use_real_image_lookups(monkeypatch)
    docker.images = {stamp.keeper_image: old_id, old_id: old_id, new_id: new_id}
    docker.forget_calls()

    runtime_spec._retain_issued_image(replace(stamp, image=new_id, image_id=new_id))

    tags = [call for call in docker.calls if call[:2] == ["image", "tag"]]
    assert tags == [["image", "tag", new_id, stamp.keeper_image]]
    assert docker.images[stamp.keeper_image] == new_id


def test_reissuance_rejects_unverifiable_keeper(issued, docker: FakeDocker, monkeypatch) -> None:
    _project, _spec, _path, stamp = issued
    _use_real_image_lookups(monkeypatch)
    answers = [(1, "", "Error: No such image"), (0, '"sha256:other"\n', "")]
    docker.answer_in_turn("image", "inspect", stamp.keeper_image, answers=answers)

    with pytest.raises(runtime_spec.RuntimeSpecError, match="keeper could not be verified"):
        runtime_spec._retain_issued_image(stamp)


def test_legacy_no_eda_spec_cannot_bypass_issuance(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    (project / ".booley").mkdir()
    spec = build_spec(dc.APP_NONE)
    path = dc.write_devcontainer(project, spec)
    with pytest.raises(runtime_spec.RuntimeSpecError):
        runtime_spec.validate(project, spec, path)


def test_valid_agent_app_is_omitted_from_name_only_drift(issued) -> None:
    _project, spec, _path, _stamp = issued
    spec["remoteEnv"]["BOOLEY_AGENT_APP"] = "codex"
    spec["name"] = "wrong"

    with pytest.raises(runtime_spec.RuntimeSpecError, match="Sandbox identity") as caught:
        runtime_spec._validate_spec_identity(spec)

    assert "name Booley Interactive (codex) -> wrong" in str(caught.value)
    assert "app " not in str(caught.value)


def test_invalid_agent_app_does_not_invent_expected_name(issued) -> None:
    _project, spec, _path, _stamp = issued
    spec["remoteEnv"]["BOOLEY_AGENT_APP"] = "other"

    with pytest.raises(runtime_spec.RuntimeSpecError, match="Sandbox identity") as caught:
        runtime_spec._validate_spec_identity(spec)

    assert "app [claude, codex, none] -> other" in str(caught.value)
    assert "name " not in str(caught.value)


def test_missing_fixed_environment_uses_missing_marker(issued) -> None:
    project, spec, _path, _stamp = issued
    del spec["remoteEnv"]["HTTP_PROXY"]

    with pytest.raises(runtime_spec.RuntimeSpecError, match="missing fixed") as caught:
        runtime_spec._validate_environment(spec, None, "proxy", project)

    assert "HTTP_PROXY present -> <missing>" in str(caught.value)


def test_fixed_environment_drift_names_field_and_values(issued) -> None:
    project, spec, _path, _stamp = issued
    spec["remoteEnv"]["NO_PROXY"] = "example.test"

    with pytest.raises(runtime_spec.RuntimeSpecError, match="fixed Sandbox") as caught:
        runtime_spec._validate_environment(spec, None, "proxy", project)

    assert "NO_PROXY localhost,127.0.0.1 -> example.test" in str(caught.value)


def test_run_args_validate_with_and_without_swap_limit():
    """Specs issued before the swap limit existed and specs with it both validate."""
    labels = ("booley.test=1",)
    kwargs = {"expected_labels": labels, "private_network": None, "egress": "proxy"}

    def check(limits: list[str]) -> None:
        raw = [*runtime_spec._FIXED_RUN_ARGS, *limits, "--label", labels[0]]
        runtime_spec._validate_run_args(raw, **kwargs)

    for accepted in (
        [],
        ["--memory", "8g"],
        ["--memory", "8g", "--memory-swap", "10g"],
        ["--memory", "8g", "--memory-swap", "8g"],
    ):
        check(accepted)
    for refused, error in (
        (["--memory", "8g", "--memory-swap", "4g"], "swap limit"),
        (["--memory", "8g", "--memory-swap", "lots"], "swap limit"),
        (["--memory", "8g", "--memory-swap"], "swap limit"),
        (["--memory-swap", "10g"], "issuance labels"),
    ):
        with pytest.raises(runtime_spec.RuntimeSpecError, match=error):
            check(refused)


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
        (
            lambda spec: spec.setdefault("remoteEnv", {}).__setitem__(
                "BOOLEY_HOST_MCP_URL", "http://host:19750"
            ),
            "Host MCP environment",
        ),
        (
            lambda spec: spec.setdefault("containerEnv", {}).__setitem__("LD_PRELOAD", "/evil"),
            "unsupported container environment",
        ),
        (
            lambda spec: spec["containerEnv"].pop("BOOLEY_SANDBOX_IMAGE_ID", None),
            "Sandbox Image identity",
        ),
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
        (
            # Allowed only with T3 Code's state volume, which this app-less spec lacks.
            lambda spec: spec["containerEnv"].__setitem__("BOOLEY_T3_BASE_DIR", "/work/t3"),
            "unsupported container environment",
        ),
        (lambda spec: spec["containerEnv"].__setitem__("TZ", "+04:00"), "IANA zone name"),
        pytest.param(
            lambda spec: spec["containerEnv"].__setitem__("TZ", ["UTC"]),
            "IANA zone name",
            id="tz-not-a-string",
        ),
    ],
)
def test_dangerous_full_spec_drift_is_rejected_before_issuance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, trusted_validator: Path, mutate, match: str
) -> None:
    del trusted_validator
    project = tmp_path / "project"
    project.mkdir()
    (project / ".booley").mkdir()
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setattr(runtime_spec, "_resolve_image_id", lambda _image: "sha256:image")
    monkeypatch.setattr(runtime_spec, "_keeper_image_id", lambda _image: "sha256:image")
    prepared = runtime_spec.preview(project, plain_builder(project))
    with pytest.raises(runtime_spec.RuntimeSpecError, match=match):
        runtime_spec.issue_prepared(project, damaged(prepared, mutate))


def test_readonly_false_does_not_satisfy_protected_mount(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, trusted_validator: Path
) -> None:
    del trusted_validator
    project = tmp_path / "project"
    project.mkdir()
    (project / ".booley").mkdir()
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setattr(runtime_spec, "_resolve_image_id", lambda _image: "sha256:image")
    monkeypatch.setattr(runtime_spec, "_keeper_image_id", lambda _image: "sha256:image")
    prepared = runtime_spec.preview(project, plain_builder(project))

    def make_writable(spec: dict) -> None:
        spec["mounts"][-1] = spec["mounts"][-1].replace("readonly", "readonly=false")

    with pytest.raises(runtime_spec.RuntimeSpecError, match="exact read-only"):
        runtime_spec.issue_prepared(project, damaged(prepared, make_writable))


def test_nested_definition_mount_is_final() -> None:
    spec = build_spec(
        dc.APP_NONE,
        trusted_eda_mounts=(("/opt/Xilinx/2025.2", "/opt/booley-eda/vivado"),),
        protected_devcontainer_source="/repo/.devcontainer",
    )
    assert spec["mounts"][-1] == (
        "source=/repo/.devcontainer,target=/work/.devcontainer,type=bind,readonly"
    )


def test_disabled_fpga_does_not_request_host_vivado(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
    trusted_validator: Path,
) -> None:
    del trusted_validator
    reset_cache()
    request.addfinalizer(reset_cache)
    project = tmp_path / "project"
    booley_dir = project / ".booley"
    booley_dir.mkdir(parents=True)
    (booley_dir / "booley.toml").write_text(
        """\
[flows.fpga]
enabled = false

[eda.vivado]
provisioning = "host"
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    # Only the host provisioning check sees Linux: the fake `docker` needs the real
    # platform to be found on Windows.
    linux = SimpleNamespace(platform="linux")
    monkeypatch.setattr("booley.eda.provisioning.configuration.sys", linux)
    monkeypatch.setattr(runtime_spec, "_resolve_image_id", lambda _image: "sha256:image")
    monkeypatch.setattr(runtime_spec, "_keeper_image_id", lambda _image: "sha256:image")
    requested: list[bool] = []

    @contextmanager
    def resolved(_project: Path, host_provisioning: bool):
        requested.append(host_provisioning)
        yield None, None

    monkeypatch.setattr(runtime_spec.authority, "resolve_for_issuance", resolved)
    monkeypatch.setattr(
        runtime_spec.authority,
        "resolve_for_inspection",
        lambda _project, host_provisioning: requested.append(host_provisioning) or (None, None),
    )
    issue_built(project, plain_builder(project))

    assert runtime_spec.requested_license(project) is None
    assert requested == []


def test_licensed_seal_gives_vscode_and_headless_the_same_networks_and_labels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, trusted_validator: Path
) -> None:
    del trusted_validator
    project = tmp_path / "project"
    project.mkdir()
    (project / ".booley").mkdir()
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setattr(runtime_spec, "_resolve_image_id", lambda _image: "sha256:image")
    monkeypatch.setattr(runtime_spec, "_keeper_image_id", lambda _image: "sha256:image")
    profile = SimpleNamespace(name="site", lmgrd_port=2100)
    _license_profile_stubs(monkeypatch, profile)
    prepared = runtime_spec.preview(
        project,
        lambda inputs: build_spec(
            dc.APP_NONE,
            mcp_start_command=dc.mcp_post_start_command(),
            protected_devcontainer_source=str(project / ".devcontainer"),
            fixed_container_env=dict(inputs.fixed_container_environment),
        ),
    )
    spec = prepared.spec

    from booley.eda.provisioning.licensing.flexnet_docker import resources_for_session
    from booley.runtime.session_runtime import docker_run_argv

    expected_networks = {
        dc.EGRESS_NETWORK,
        resources_for_session(str(project.resolve())).private_network,
    }
    run_args = spec["runArgs"]
    spec_networks = {
        run_args[index + 1] for index, item in enumerate(run_args) if item == "--network"
    }
    argv = docker_run_argv(spec, project, "session")
    headless_networks = {argv[index + 1] for index, item in enumerate(argv) if item == "--network"}
    assert spec_networks == headless_networks == expected_networks
    expected_labels = set(
        runtime_spec.labels(
            runtime_spec._issuance(
                project.resolve(),
                spec,
                runtime_spec._spec_digest(spec),
                eda_requirements._requirements(project.resolve(), None, profile),
                file_sha256=None,
            )
        )
    )
    actual_labels = {
        run_args[index + 1] for index, item in enumerate(run_args) if item == "--label"
    }
    assert expected_labels.issubset(actual_labels)


def test_unproxied_licensed_seal_joins_routed_and_private_networks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, trusted_validator: Path
) -> None:
    del trusted_validator
    project = _egress_project(tmp_path, monkeypatch)
    _set_host_egress("unproxied")
    profile = SimpleNamespace(name="site", lmgrd_port=2100)
    _license_profile_stubs(monkeypatch, profile)
    monkeypatch.setattr(eda_requirements, "ensure_relay_image", lambda **_kwargs: False)
    monkeypatch.setattr(eda_requirements, "_relay_image_id", lambda _runner: "sha256:" + "d" * 64)
    prepared = runtime_spec.preview(
        project,
        lambda inputs: build_spec(
            dc.APP_NONE,
            mcp_start_command=dc.mcp_post_start_command(),
            protected_devcontainer_source=str(project / ".devcontainer"),
            fixed_container_env=dict(inputs.fixed_container_environment),
            egress=inputs.egress,
        ),
    )
    spec = prepared.spec

    from booley.eda.provisioning.licensing.flexnet_docker import resources_for_session
    from booley.runtime.session_runtime import docker_run_argv

    expected_networks = {
        dc.UNPROXIED_NETWORK,
        resources_for_session(str(project.resolve())).private_network,
    }
    run_args = spec["runArgs"]
    spec_networks = {
        run_args[index + 1] for index, item in enumerate(run_args) if item == "--network"
    }
    argv = docker_run_argv(spec, project, "session")
    headless_networks = {argv[index + 1] for index, item in enumerate(argv) if item == "--network"}
    assert spec_networks == headless_networks == expected_networks
    assert runtime_spec.issue_prepared(project, prepared)


def test_issue_rejects_mutable_image_reference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, trusted_validator: Path
) -> None:
    del trusted_validator
    project = tmp_path / "project"
    project.mkdir()
    (project / ".booley").mkdir()
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setattr(runtime_spec, "_resolve_image_id", lambda _image: "sha256:image")
    monkeypatch.setattr(runtime_spec, "_keeper_image_id", lambda _image: "sha256:image")
    prepared = runtime_spec.preview(project, plain_builder(project))

    def use_mutable_tag(spec: dict) -> None:
        spec["image"] = dc.SANDBOX_IMAGE
        spec["containerEnv"]["BOOLEY_SANDBOX_IMAGE_ID"] = dc.SANDBOX_IMAGE

    stale = damaged(prepared, use_mutable_tag, image=dc.SANDBOX_IMAGE)
    with pytest.raises(runtime_spec.RuntimeSpecError, match="image is mutable"):
        runtime_spec.issue_prepared(project, stale)


@pytest.mark.parametrize("source", ["/", "/home", "/tmp/evil,data"])
def test_project_data_mount_rejects_broad_and_mount_grammar_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    (project / ".booley").mkdir()
    monkeypatch.setenv("BOOLEY_DIR", source)
    # On macOS /home is a symlink, so the symlink check rejects it first.
    with pytest.raises(
        runtime_spec.RuntimeSpecError,
        match=r"too broad|mount grammar|unavailable|must be an absolute host path|must not be a symlink",
    ):
        runtime_spec.authorized_project_data_source(project)


def test_project_authored_external_mount_is_not_authority(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    (project / ".booley").mkdir()
    (project / "booley.toml").write_text('[project]\ndir = "/home"\n', encoding="utf-8")
    with pytest.raises(runtime_spec.RuntimeSpecError, match="cannot authorize"):
        runtime_spec.authorized_project_data_source(project)


def test_project_data_mount_rejects_symlink_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    actual = tmp_path / "project-data"
    actual.mkdir()
    linked = tmp_path / "linked-data"
    linked.symlink_to(actual, target_is_directory=True)
    monkeypatch.setenv("BOOLEY_DIR", str(linked))
    with pytest.raises(runtime_spec.RuntimeSpecError, match="symlink"):
        runtime_spec.authorized_project_data_source(project)


def test_project_data_mount_rejects_nested_workspace_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "project"
    nested = project / "state" / "data"
    nested.mkdir(parents=True)
    monkeypatch.setenv("BOOLEY_DIR", str(nested))
    with pytest.raises(runtime_spec.RuntimeSpecError, match="overlaps the Project"):
        runtime_spec.authorized_project_data_source(project)


def test_seal_rejects_project_controlled_mount_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, trusted_validator: Path
) -> None:
    del trusted_validator
    project = tmp_path / "project"
    project.mkdir()
    (project / ".booley").mkdir()
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setattr(runtime_spec, "_resolve_image_id", lambda _image: "sha256:image")
    monkeypatch.setattr(runtime_spec, "_keeper_image_id", lambda _image: "sha256:image")
    with pytest.raises(runtime_spec.RuntimeSpecError, match="not authorized"):
        runtime_spec.preview(project, plain_builder(project, booley_dir_source="/home/victim"))


def test_seal_rejects_workspace_path_poisoned_booley(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    trusted = install_trusted_validator(tmp_path, monkeypatch)
    project = tmp_path / "project"
    project.mkdir()
    (project / ".booley").mkdir()
    poisoned = project / ".venv" / "bin" / "booley"
    poisoned.parent.mkdir(parents=True)
    poisoned.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    poisoned.chmod(0o755)
    monkeypatch.setenv("PATH", str(poisoned.parent))
    monkeypatch.setattr(runtime_spec, "_resolve_image_id", lambda _image: "sha256:image")
    monkeypatch.setattr(runtime_spec, "_keeper_image_id", lambda _image: "sha256:image")
    with pytest.raises(runtime_spec.RuntimeSpecError, match="trusted host Booley"):
        runtime_spec.preview(project, plain_builder(project))
    assert trusted.is_file()


def test_seal_skips_tmp_path_poisoned_booley(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    (project / ".booley").mkdir()
    poisoned = tmp_path / "untrusted-bin" / "booley"
    poisoned.parent.mkdir()
    poisoned.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    poisoned.chmod(0o755)
    trusted = install_trusted_validator(tmp_path, monkeypatch)
    monkeypatch.setenv("PATH", os.pathsep.join((str(poisoned.parent), str(trusted.parent))))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setattr(runtime_spec, "_resolve_image_id", lambda _image: "sha256:image")
    monkeypatch.setattr(runtime_spec, "_keeper_image_id", lambda _image: "sha256:image")
    prepared = runtime_spec.preview(project, plain_builder(project))
    assert Path(prepared.spec["initializeCommand"][0]) == trusted


def test_finder_uses_current_absolute_entry_point_before_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    invoked = install_trusted_validator(tmp_path, monkeypatch)
    fallback = tmp_path / "other-prefix" / "bin" / invoked.name
    fallback.parent.mkdir(parents=True)
    fallback.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fallback.chmod(0o755)
    anchors = {
        invoked.parent.resolve(): invoked.parent.parent.resolve(),
        fallback.parent.resolve(): fallback.parent.parent.resolve(),
    }
    monkeypatch.setattr(runtime_spec, "_validator_prefix_anchors", lambda: anchors)
    monkeypatch.setattr(runtime_spec.sys, "argv", [str(invoked)])
    monkeypatch.setenv("PATH", str(fallback.parent))

    assert runtime_spec._find_trusted_validator(project) == invoked


def test_finder_restores_windows_console_launcher_suffix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    prefix = tmp_path / "Python313"
    scripts = prefix / "Scripts"
    executable = scripts / "booley.exe"
    scripts.mkdir(parents=True)
    executable.write_text("launcher", encoding="utf-8")
    executable.chmod(0o755)
    invoked = executable.with_suffix("")
    monkeypatch.setattr(runtime_spec, "_IS_WINDOWS", True)
    monkeypatch.setattr(runtime_spec.sys, "argv", [str(invoked)])
    monkeypatch.setattr(
        runtime_spec, "_validator_prefix_anchors", lambda: {scripts.resolve(): prefix.resolve()}
    )

    assert not invoked.exists()
    assert runtime_spec._resolve_trusted_validator(executable, project) == executable
    assert runtime_spec._find_trusted_validator(project) == executable


def test_finder_preserves_existing_windows_extensionless_launcher(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    prefix = tmp_path / "Python313"
    scripts = prefix / "Scripts"
    invoked = scripts / "booley"
    scripts.mkdir(parents=True)
    invoked.write_text("launcher", encoding="utf-8")
    invoked.chmod(0o755)
    monkeypatch.setattr(runtime_spec, "_IS_WINDOWS", True)
    monkeypatch.setattr(runtime_spec.sys, "argv", [str(invoked)])
    monkeypatch.setattr(
        runtime_spec, "_validator_prefix_anchors", lambda: {scripts.resolve(): prefix.resolve()}
    )

    assert runtime_spec._resolve_trusted_validator(invoked, project) == invoked
    assert runtime_spec._find_trusted_validator(project) == invoked


def test_normalized_project_launcher_does_not_fall_back_to_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    trusted = install_trusted_validator(tmp_path, monkeypatch)
    poisoned = project / ".venv" / "Scripts" / "booley.exe"
    poisoned.parent.mkdir(parents=True)
    poisoned.write_text("launcher", encoding="utf-8")
    poisoned.chmod(0o755)
    invoked = poisoned.with_suffix("")
    monkeypatch.setattr(runtime_spec, "_IS_WINDOWS", True)
    monkeypatch.setenv("PATH", str(trusted.parent))

    monkeypatch.setattr(runtime_spec.sys, "argv", ["python"])
    assert runtime_spec._find_trusted_validator(project) == trusted

    monkeypatch.setattr(runtime_spec.sys, "argv", [str(invoked)])
    assert not invoked.exists()
    assert runtime_spec._find_trusted_validator(project) is None


def test_finder_uses_trusted_interpreter_scripts_directory_off_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    scripts = tmp_path / "Python313" / ("Scripts" if os.name == "nt" else "bin")
    executable = scripts / ("booley.exe" if os.name == "nt" else "booley")
    scripts.mkdir(parents=True)
    executable.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    executable.chmod(0o755)
    monkeypatch.setattr(runtime_spec.sys, "argv", ["python"])
    monkeypatch.setenv("PATH", "")
    monkeypatch.setattr(
        runtime_spec, "_validator_script_directories", lambda: (scripts,), raising=False
    )
    monkeypatch.setattr(
        runtime_spec,
        "_validator_prefix_anchors",
        lambda: {scripts.resolve(): scripts.parent.resolve()},
    )

    assert runtime_spec._find_trusted_validator(project) == executable


def test_finder_preserves_path_precedence_over_interpreter_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    name = "booley.exe" if os.name == "nt" else "booley"
    selected = tmp_path / "selected" / "bin" / name
    fallback = tmp_path / "fallback" / "bin" / name
    for executable in (selected, fallback):
        executable.parent.mkdir(parents=True)
        executable.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        executable.chmod(0o755)
    monkeypatch.setattr(runtime_spec.sys, "argv", ["python"])
    monkeypatch.setenv("PATH", str(selected.parent))
    monkeypatch.setattr(
        runtime_spec, "_validator_script_directories", lambda: (fallback.parent,), raising=False
    )
    monkeypatch.setattr(
        runtime_spec,
        "_validator_prefix_anchors",
        lambda: {
            selected.parent.resolve(): selected.parent.parent.resolve(),
            fallback.parent.resolve(): fallback.parent.parent.resolve(),
        },
    )

    assert runtime_spec._find_trusted_validator(project) == selected


@pytest.mark.skipif(os.name == "nt", reason="uv uses a launcher executable on Windows")
def test_find_trusted_validator_resolves_managed_cli_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    trusted = install_trusted_validator(tmp_path, monkeypatch)
    launcher = tmp_path / ".local" / "bin" / "booley"
    launcher.parent.mkdir(parents=True)
    launcher.symlink_to(trusted)
    monkeypatch.setenv("PATH", str(launcher.parent))

    assert runtime_spec._find_trusted_validator(project) == trusted.resolve()
    assert not runtime_spec._trusted_validator(launcher, project)


def test_validator_script_directories_ignore_unavailable_user_scheme(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scripts = tmp_path / "scripts"

    def unavailable_user_scheme(_name: str) -> str:
        raise KeyError("user")

    monkeypatch.setattr(runtime_spec.sysconfig, "get_path", lambda *_args, **_kwargs: scripts)
    monkeypatch.setattr(runtime_spec.sysconfig, "get_preferred_scheme", unavailable_user_scheme)

    assert runtime_spec._validator_script_directories() == (scripts.resolve(),)


def test_is_executable_file_accepts_an_executable(tmp_path: Path) -> None:
    executable = tmp_path / "booley"
    executable.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    executable.chmod(0o755)

    assert runtime_spec._is_executable_file(executable)


def test_find_trusted_validator_returns_none_without_candidates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.setattr(runtime_spec.sys, "argv", ["python"])
    monkeypatch.setattr(runtime_spec.shutil, "which", lambda _name: None)
    monkeypatch.setattr(runtime_spec, "_validator_script_directories", tuple)
    monkeypatch.setenv("PATH", "")

    assert runtime_spec._find_trusted_validator(project) is None


def test_trusted_validator_rejects_group_writable_executable_for_shared_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    trusted = home / ".local" / "bin" / "booley"
    trusted.parent.mkdir(parents=True)
    trusted.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    trusted.chmod(0o775)
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(runtime_spec, "_private_primary_group", lambda *_args: False)
    assert not runtime_spec._trusted_validator(trusted, project)


def test_trusted_validator_rejects_group_writable_parent_for_shared_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    trusted = home / ".local" / "bin" / "booley"
    trusted.parent.mkdir(parents=True)
    trusted.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    trusted.chmod(0o755)
    trusted.parent.chmod(0o775)
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(runtime_spec, "_private_primary_group", lambda *_args: False)
    assert not runtime_spec._trusted_validator(trusted, project)


@pytest.mark.skipif(os.name == "nt", reason="Windows has no POSIX primary-group mode policy")
def test_trusted_validator_allows_exclusive_primary_group_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    trusted = home / ".local" / "bin" / "booley"
    trusted.parent.mkdir(parents=True)
    trusted.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    trusted.chmod(0o775)
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(runtime_spec, "_private_primary_group", lambda *_args: True)
    assert runtime_spec._trusted_validator(trusted, project)


def test_seal_pins_absolute_host_executable_and_canonical_mount(issued) -> None:
    project, spec, _path, stamp = issued
    command = spec["initializeCommand"]
    assert Path(command[0]).is_absolute()
    assert project not in Path(command[0]).parents
    expected_source = str((project / ".booley").resolve())
    assert stamp.project_data_source == expected_source
    expected_mount_source = docker_mount_path(Path(expected_source))
    assert f"source={expected_mount_source},target=/booley,type=bind" in spec["mounts"]
    assert spec["mounts"][1] == (f"source={expected_mount_source},target=/work/.booley,type=bind")
    assert spec["mounts"][-1] == runtime_spec.expected_devcontainer_mount(project)


def test_issue_rejects_missing_project_data_workspace_bind(issued_preview) -> None:
    project, prepared, _path, _stamp = issued_preview

    def drop_workspace_view(spec: dict) -> None:
        spec["mounts"] = [m for m in spec["mounts"] if "target=/work/.booley," not in m]

    with pytest.raises(runtime_spec.RuntimeSpecError, match="workspace view must be pinned"):
        runtime_spec.issue_prepared(project, damaged(prepared, drop_workspace_view))


def test_issue_rejects_readonly_project_data_workspace_bind(issued_preview) -> None:
    project, prepared, _path, _stamp = issued_preview

    def make_workspace_view_readonly(spec: dict) -> None:
        shadow = next(
            index for index, mount in enumerate(spec["mounts"]) if "target=/work/.booley," in mount
        )
        spec["mounts"][shadow] += ",readonly"

    with pytest.raises(runtime_spec.RuntimeSpecError, match="exact host-authorized bind"):
        runtime_spec.issue_prepared(project, damaged(prepared, make_workspace_view_readonly))


def test_validator_bytes_are_bound_into_issuance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, trusted_validator: Path
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    (project / ".booley").mkdir()
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setattr(runtime_spec, "_resolve_image_id", lambda _image: "sha256:image")
    monkeypatch.setattr(runtime_spec, "_keeper_image_id", lambda _image: "sha256:image")
    prepared, path, _stamp = issue_built(project, plain_builder(project))
    trusted_validator.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    with pytest.raises(runtime_spec.RuntimeSpecError, match="validator has changed"):
        runtime_spec.validate(project, prepared.spec, path)


def test_relay_image_bytes_are_bound_into_licensed_issuance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, trusted_validator: Path
) -> None:
    del trusted_validator
    project = tmp_path / "project"
    project.mkdir()
    (project / ".booley").mkdir()
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setattr(runtime_spec, "_resolve_image_id", lambda _image: "sha256:image")
    monkeypatch.setattr(runtime_spec, "_keeper_image_id", lambda _image: "sha256:image")
    profile = authority.LicenseProfile(
        "site", "flexnet", "10.20.30.40", "license-server-01", 2100, 2101
    )

    _license_profile_stubs(monkeypatch, profile)
    monkeypatch.setattr(eda_requirements, "ensure_relay_image", lambda **_kwargs: False)
    first = "sha256:" + "a" * 64
    monkeypatch.setattr(eda_requirements, "_relay_image_id", lambda _runner: first)
    prepared, path, stamp = issue_built(
        project,
        lambda inputs: build_spec(
            dc.APP_NONE,
            mcp_start_command=dc.mcp_post_start_command(),
            protected_devcontainer_source=str(project / ".devcontainer"),
            fixed_container_env=dict(inputs.fixed_container_environment),
        ),
    )
    assert stamp.relay_image_id == first
    monkeypatch.setattr(eda_requirements, "_relay_image_id", lambda _runner: "sha256:" + "b" * 64)
    with pytest.raises(runtime_spec.RuntimeSpecError, match="relay image has drifted"):
        runtime_spec.validate(project, prepared.spec, path)


def test_validate_rejects_post_issuance_project_data_symlink_swap(issued) -> None:
    project, spec, path, _stamp = issued
    source = project / ".booley"
    replacement = project / "replacement-data"
    source.rename(replacement)
    source.symlink_to(replacement, target_is_directory=True)
    with pytest.raises(runtime_spec.RuntimeSpecError, match="symlink"):
        runtime_spec.validate(project, spec, path)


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
@pytest.mark.parametrize("alias_capable", [False, True], ids=["legacy", "canonical-alias"])
def test_symlinked_booley_dir_entry_issues_the_real_directory_mounts(
    issued, monkeypatch, tmp_path: Path, alias_capable: bool
) -> None:
    """A symlinked ``.booley`` entry issues the same mounts as a real directory."""
    from booley.runtime import project_image

    project, _spec, _path, _stamp = issued
    monkeypatch.setattr(project_image, "project_data_alias_capable", lambda _image: alias_capable)
    entry = project / ".booley"
    (entry / "booley.toml").write_text("[project]\n", encoding="utf-8")
    real_directory_mounts = list(_fresh_preview(project).spec["mounts"])

    external = tmp_path / "external-data"
    entry.rename(external)
    _link_booley_dir_entry(project, external)
    from booley.core import booley_dir_pin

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
    assert stamp.project_data_layout == ("canonical-alias" if alias_capable else "legacy")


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

    from booley.core import booley_dir_pin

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
        pytest.param("mount-grammar", "mount grammar", id="mount-grammar"),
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
    project = tmp_path / ("proj,x" if case == "mount-grammar" else "project")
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


def test_seal_requires_canonical_hash_scoped_state_volume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, trusted_validator: Path
) -> None:
    del trusted_validator
    project = tmp_path / "project"
    project.mkdir()
    (project / ".booley").mkdir()
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setattr(runtime_spec, "_resolve_image_id", lambda _image: "sha256:image")
    monkeypatch.setattr(runtime_spec, "_keeper_image_id", lambda _image: "sha256:image")
    with pytest.raises(runtime_spec.RuntimeSpecError, match="canonical Project"):
        runtime_spec.preview(project, plain_builder(project, dc.APP_CLAUDE))

    scoped = runtime_spec.preview(
        project, plain_builder(project, dc.APP_CLAUDE, project_id=dc.canonical_project_id(project))
    )
    expected = dc.state_volume_mount(dc.APP_CLAUDE, dc.canonical_project_id(project))
    assert expected in scoped.spec["mounts"]


def test_image_contract_is_inspected_without_starting_candidate_code(docker: FakeDocker) -> None:
    library = "\x7fELFfixture"
    files = {
        "/usr/local/bin/vivado": wrapper_path().read_bytes().decode("utf-8"),
        "/usr/lib/x86_64-linux-gnu/libudev.so.1": library,
        "/usr/lib/x86_64-linux-gnu/libpixman-1.so.0": library,
        "/usr/lib/locale/locale-archive": "archive:en_US.utf8",
    }
    docker.images["sha256:trusted"] = {"Id": "sha256:trusted", "Files": files}

    runtime_spec._validate_image_contract("sha256:trusted")

    calls = docker.calls
    assert not any(call[:2] in (["run", "--rm"], ["container", "start"]) for call in calls)
    create = calls[0]
    assert create[:2] == ["container", "create"]
    assert {"--network", "none", "--read-only", "--cap-drop", "ALL"}.issubset(create)
    # Image libraries are symlinks: every copy must follow them.
    copies = [call for call in calls if call[:2] == ["container", "cp"]]
    assert [call[2] for call in copies] == ["-L"] * len(files)
    assert calls[-1][:3] == ["container", "rm", "-f"]


def test_image_contract_rejects_failed_inert_container_creation(docker: FakeDocker) -> None:
    docker.answer("container", "create", code=1, stderr="failed")
    with pytest.raises(runtime_spec.RuntimeSpecError, match="cannot create inert container"):
        runtime_spec._validate_image_contract("sha256:trusted")


def test_extracted_image_contract_rejects_fake_library(tmp_path: Path) -> None:
    (tmp_path / "vivado-wrapper").write_bytes(wrapper_path().read_bytes())
    (tmp_path / "libudev.so.1").write_bytes(b"not-elf")
    (tmp_path / "libpixman-1.so.0").write_bytes(b"\x7fELFfixture")
    (tmp_path / "locale-archive").write_bytes(b"archive:en_US.utf8")
    with pytest.raises(eda_requirements.SessionRequirementsError, match="invalid libudev"):
        eda_requirements.validate_image_observations(tmp_path)


def test_extracted_image_contract_rejects_wrong_wrapper(tmp_path: Path) -> None:
    (tmp_path / "vivado-wrapper").write_bytes(b"wrong")
    with pytest.raises(
        eda_requirements.SessionRequirementsError, match="wrong Vivado wrapper digest"
    ):
        eda_requirements.validate_image_observations(tmp_path)


def test_extracted_image_contract_rejects_unreadable_library(tmp_path: Path) -> None:
    (tmp_path / "vivado-wrapper").write_bytes(wrapper_path().read_bytes())
    with pytest.raises(
        eda_requirements.SessionRequirementsError, match="cannot inspect Sandbox Image library"
    ):
        eda_requirements.validate_image_observations(tmp_path)


def test_extracted_image_contract_requires_en_us_locale(tmp_path: Path) -> None:
    (tmp_path / "vivado-wrapper").write_bytes(wrapper_path().read_bytes())
    (tmp_path / "libudev.so.1").write_bytes(b"\x7fELFfixture")
    (tmp_path / "libpixman-1.so.0").write_bytes(b"\x7fELFfixture")
    (tmp_path / "locale-archive").write_bytes(b"archive:C.UTF-8")
    with pytest.raises(
        eda_requirements.SessionRequirementsError, match="lacks the required en_US"
    ):
        eda_requirements.validate_image_observations(tmp_path)


@pytest.mark.parametrize("section", ["remoteEnv", "containerEnv"])
def test_compiler_cache_identity_is_fixed_and_old_specs_need_refresh(issued, section):
    project, spec, path, _stamp = issued
    assert spec[section]["BOOLEY_COMPILER_CACHE_ROOT"] == "/booley/.runtime/compiler-cache/ccache"
    spec[section].pop("BOOLEY_COMPILER_CACHE_ROOT")
    with pytest.raises(runtime_spec.RuntimeSpecError):
        runtime_spec.validate(project, spec, path)
    # An old Sandbox authenticates against its own stamp; the environment
    # check must then name the actionable fix, not a generic key diff.
    with pytest.raises(runtime_spec.RuntimeSpecError, match="Compiler-cache root differs"):
        runtime_spec._validate_environment(spec, None, "proxy", project)


@pytest.mark.parametrize(
    "target", ["/booley/hidden", "//booley/hidden", "/booley/../booley/hidden"]
)
def test_canonical_alias_seal_keeps_shadow_and_rejects_alias_subtree_drift(
    issued, monkeypatch, target
):
    from booley.runtime import project_image

    project, _legacy, _path, _stamp = issued
    monkeypatch.setattr(project_image, "project_data_alias_capable", lambda _image: True)
    prepared, path, stamp = issue_built(project, plain_builder(project))
    spec = prepared.spec
    assert not any("target=/booley," in mount for mount in spec["mounts"])
    expected_source = docker_mount_path(project / ".booley")
    assert f"source={expected_source},target=/work/.booley,type=bind" in spec["mounts"]
    assert stamp.project_data_layout == "canonical-alias"
    assert runtime_spec.validate(project, spec, path) == stamp

    def add_alias_subtree_mount(drifted: dict) -> None:
        drifted["mounts"].insert(1, f"source={expected_source},target={target},type=bind,readonly")

    with pytest.raises(runtime_spec.RuntimeSpecError, match="alias-subtree"):
        runtime_spec.issue_prepared(project, damaged(prepared, add_alias_subtree_mount))


@pytest.mark.parametrize("alias_capable", [False, True], ids=["legacy", "canonical-alias"])
def test_previewed_spec_issues_for_every_project_data_layout(
    issued, monkeypatch, alias_capable
) -> None:
    """Init's preview -> issue_prepared round trip must accept its own layout.

    An in-repository Booley Directory on an alias-capable image yields a
    canonical-alias spec; that prepared spec must issue without being mistaken
    for authority drift (the 0.3.0 release-candidate init Step 15 failure).
    """
    from booley.runtime import project_image

    project, _spec, _path, _stamp = issued
    monkeypatch.setattr(project_image, "project_data_alias_capable", lambda _image: alias_capable)
    expected_layout = "canonical-alias" if alias_capable else "legacy"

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


@pytest.mark.parametrize("key", ["dst", "destination"])
def test_canonical_alias_rejects_nonbind_mount_destination_synonyms(issued, monkeypatch, key):
    from booley.runtime import project_image

    project, _legacy, _path, _stamp = issued
    monkeypatch.setattr(project_image, "project_data_alias_capable", lambda _image: True)
    prepared = runtime_spec.preview(project, plain_builder(project))

    def add_tmpfs_alias_mount(spec: dict) -> None:
        spec["mounts"].append(f"type=tmpfs,{key}=//booley/hidden")

    with pytest.raises(runtime_spec.RuntimeSpecError, match="alias-subtree"):
        runtime_spec.issue_prepared(project, damaged(prepared, add_tmpfs_alias_mount))


def test_sealing_alias_probe_failure_is_a_runtime_spec_error(issued, monkeypatch):
    from booley.runtime import project_image

    project, _legacy, _path, _stamp = issued

    def unavailable(_image):
        raise project_image.DockerImageError("Docker alias probe unavailable")

    monkeypatch.setattr(project_image, "project_data_alias_capable", unavailable)
    with pytest.raises(runtime_spec.RuntimeSpecError, match="alias probe unavailable"):
        runtime_spec.preview(project, plain_builder(project))


def test_validation_alias_probe_failure_is_a_runtime_spec_error(issued, monkeypatch):
    from booley.runtime import project_image

    project, _legacy, _path, _stamp = issued
    monkeypatch.setattr(project_image, "project_data_alias_capable", lambda _image: True)
    prepared, path, _stamp = issue_built(project, plain_builder(project))

    def unavailable(_image):
        raise project_image.DockerImageError("Docker alias probe unavailable")

    monkeypatch.setattr(project_image, "project_data_alias_capable", unavailable)
    with pytest.raises(runtime_spec.RuntimeSpecError, match="alias probe unavailable"):
        runtime_spec.validate(project, prepared.spec, path)


@pytest.mark.parametrize(
    "mount",
    [
        "type=tmpfs,Target=/booley/hidden",
        'type=tmpfs,"dst=/booley/hidden"',
        "type=tmpfs,target=/safe,dst=/booley/hidden",
    ],
)
def test_mount_parser_rejects_noncanonical_or_conflicting_destination_authority(mount):
    with pytest.raises(runtime_spec.RuntimeSpecError):
        runtime_spec._mount_target(mount)


def test_mount_parser_normalizes_source_alias_and_rejects_conflict():
    fields = runtime_spec._mount_fields("src=/owned,target=/safe,type=bind,readonly")
    assert fields["source"] == "/owned"
    with pytest.raises(runtime_spec.RuntimeSpecError, match="conflicting or repeated fields"):
        runtime_spec._mount_fields("source=/owned,src=/other,target=/safe,type=bind,readonly")


def test_mount_surface_rejects_normalized_forbidden_target():
    with pytest.raises(runtime_spec.RuntimeSpecError, match="forbidden host authority"):
        runtime_spec._validate_mount_surfaces(
            ["source=/owned,target=/var/run//docker.sock,type=bind,readonly"], None
        )


def test_issuance_document_requires_project_data_layout(
    issued: tuple[Path, dict, Path, runtime_spec.Issuance],
) -> None:
    from dataclasses import asdict

    _project, _spec, _path, stamp = issued
    raw = asdict(stamp)
    assert runtime_spec.issuance_from_document(raw) == stamp
    raw.pop("project_data_layout")
    with pytest.raises(runtime_spec.RuntimeSpecError, match="unexpected or missing fields"):
        runtime_spec.issuance_from_document(raw)
    with pytest.raises(runtime_spec.RuntimeSpecError, match="unexpected or missing fields"):
        runtime_spec.issuance_from_document({**raw, "project_data_layout": "legacy", "unknown": 1})


@pytest.mark.parametrize("layout", [[], {}, None, 42, "unknown-layout"])
def test_issuance_document_rejects_malformed_layout_as_spec_error(
    issued: tuple[Path, dict, Path, runtime_spec.Issuance], layout: object
) -> None:
    from dataclasses import asdict

    _project, _spec, _path, stamp = issued
    with pytest.raises(runtime_spec.RuntimeSpecError):
        runtime_spec.issuance_from_document({**asdict(stamp), "project_data_layout": layout})


@pytest.mark.parametrize("section", ["containerEnv", "remoteEnv"])
@pytest.mark.parametrize(
    "key",
    [
        "GIT_CONFIG_COUNT",
        "GIT_CONFIG_KEY_0",
        "GIT_CONFIG_VALUE_0",
        "GIT_CONFIG_KEY_1",
        "GIT_CONFIG_VALUE_1",
    ],
)
@pytest.mark.parametrize("drift", [None, "different", "${localEnv:GITHUB_TOKEN}"])
def test_issued_git_environment_rejects_missing_and_drift(issued, section, key, drift):
    _project, spec, _path, stamp = issued
    assert spec["containerEnv"][key] == spec["remoteEnv"][key]
    if drift is None:
        spec[section].pop(key)
    else:
        spec[section][key] = drift
    with pytest.raises(runtime_spec.RuntimeSpecError, match=r"\[agent.git\].*drifted"):
        runtime_spec._validate_git_identity_environment(spec, Path(stamp.project_data_source))


def test_issuance_pins_authoritative_external_identity_and_detects_stale_config(issued, tmp_path):
    _project, spec, _path, _stamp = issued
    (tmp_path / "booley.toml").write_text(
        '[agent.git]\nname="External Agent"\nemail="external@example.invalid"\n'
    )
    runtime_spec._pin_git_identity(spec, tmp_path)
    for section in ("containerEnv", "remoteEnv"):
        assert spec[section]["GIT_CONFIG_VALUE_0"] == "External Agent"
        assert spec[section]["GIT_CONFIG_VALUE_1"] == "external@example.invalid"
    runtime_spec._validate_git_identity_environment(spec, tmp_path)
    (tmp_path / "booley.toml").write_text('[agent.git]\nname="Changed Agent"\n')
    with pytest.raises(runtime_spec.RuntimeSpecError, match="identity has drifted"):
        runtime_spec._validate_git_identity_environment(spec, tmp_path)


def test_old_identity_lifecycle_is_rejected(issued):
    _project, spec, _path, _stamp = issued
    spec["postStartCommand"] = "python -m booley.runtime.incontainer_git_identity"
    with pytest.raises(runtime_spec.RuntimeSpecError, match="postStartCommand"):
        runtime_spec._validate_lifecycle(spec)


def test_seal_pins_external_project_identity_over_builder_defaults(issued, tmp_path, monkeypatch):
    project, _spec, _path, _stamp = issued
    external = tmp_path / "external-data"
    external.mkdir()
    (external / "booley.toml").write_text(
        '[agent.git]\nname="Mounted Agent"\nemail="mounted@example.invalid"\n'
    )
    monkeypatch.setenv("BOOLEY_DIR", str(external))
    built = build_spec(dc.APP_NONE, protected_devcontainer_source=str(project / ".devcontainer"))
    assert built["remoteEnv"]["GIT_CONFIG_VALUE_0"] == "Dev"
    spec = runtime_spec.preview(project, fixed(built)).spec
    for section in ("containerEnv", "remoteEnv"):
        assert spec[section]["GIT_CONFIG_VALUE_0"] == "Mounted Agent"
        assert spec[section]["GIT_CONFIG_VALUE_1"] == "mounted@example.invalid"


def test_pipx_symlink_resolves_to_active_persistent_venv(tmp_path, monkeypatch):
    home = tmp_path / "home"
    prefix = home / ".local/share/pipx/venvs/booley-rtl"
    scripts = "Scripts" if os.name == "nt" else "bin"
    name = "booley.exe" if os.name == "nt" else "booley"
    launcher = prefix / scripts / name
    launcher.parent.mkdir(parents=True)
    launcher.write_text("#!/bin/sh\nexit 0\n")
    launcher.chmod(0o755)
    linked = home / ".local/bin" / name
    linked.parent.mkdir(parents=True)
    linked.symlink_to(launcher)
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.setattr(runtime_spec.sys, "prefix", str(prefix))
    monkeypatch.setattr(runtime_spec.sys, "base_prefix", "/usr")
    monkeypatch.setattr(runtime_spec.sys, "argv", [str(linked)])
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    assert runtime_spec._find_trusted_validator(project) == launcher.resolve()


def test_missing_launcher_repair_names_canonical_installed_launcher(monkeypatch, tmp_path):
    monkeypatch.setattr(runtime_spec, "_find_trusted_validator", lambda _project: None)
    with pytest.raises(runtime_spec.RuntimeSpecError, match="canonical installed Booley launcher"):
        runtime_spec._pin_initialize_command(
            tmp_path, {"initializeCommand": runtime_spec.initialize_command()}
        )


def test_initialize_validator_accepts_only_approved_complete_forms(
    tmp_path, monkeypatch, trusted_validator
):
    project = tmp_path / "project"
    project.mkdir()
    command = runtime_spec.initialize_command(str(trusted_validator))
    runtime_spec._validate_initialize_command(project, command)
    for altered in (
        [*command[:3], "--project-root", *command[4:]],
        [*command, "extra"],
        [*command[:4], "/untrusted/workspace"],
        ["relative-booley", *command[1:]],
        [command[0], "session", "up", *command[3:]],
    ):
        with pytest.raises(runtime_spec.RuntimeSpecError):
            runtime_spec._validate_initialize_command(project, altered)


def test_pinning_rejects_legacy_initialize_form(tmp_path, monkeypatch):
    project = tmp_path / "project"
    executable = tmp_path / "trusted/bin/booley"
    monkeypatch.setattr(runtime_spec, "_find_trusted_validator", lambda _project: executable)
    current = {"initializeCommand": runtime_spec.initialize_command()}
    runtime_spec._pin_initialize_command(project, current)
    assert current["initializeCommand"] == runtime_spec.initialize_command(str(executable))
    legacy = runtime_spec.initialize_command()
    legacy[3] = "--project-root"
    with pytest.raises(runtime_spec.RuntimeSpecError, match="no fixed host validation command"):
        runtime_spec._pin_initialize_command(project, {"initializeCommand": legacy})


def test_previously_issued_legacy_initialize_command_is_rejected(
    tmp_path, monkeypatch, trusted_validator
):
    """Model an old issuer: a spec sealed with the `--project-root` command no longer issues."""
    del trusted_validator
    project = tmp_path / "project"
    project.mkdir()
    (project / ".booley").mkdir()
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setattr(runtime_spec, "_resolve_image_id", lambda _image: "sha256:image")
    monkeypatch.setattr(runtime_spec, "_keeper_image_id", lambda _image: "sha256:image")
    original_pin = runtime_spec._pin_initialize_command

    def old_issuer_pin(root, spec):
        original_pin(root, spec)
        spec["initializeCommand"][3] = "--project-root"

    monkeypatch.setattr(runtime_spec, "_pin_initialize_command", old_issuer_pin)
    with pytest.raises(runtime_spec.RuntimeSpecError, match="no fixed host validation command"):
        prepared = runtime_spec.preview(project, plain_builder(project))
        runtime_spec.issue_prepared(project, prepared)


def test_project_label_preserves_exact_full_digest_for_deleted_root():
    stamp = runtime_spec.Issuance(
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
    labels = dict(label.split("=", 1) for label in runtime_spec.labels(stamp))
    # SHA-256 of the exact root spelling "/deleted/Project" (case preserved).
    assert (
        labels["booley.project-id"]
        == "40a9a00ad95eff5ad063a2c00dddc31669d637d22842c9716636e3b378dc09d4"
    )
    assert labels["booley.spec-digest"] == "a" * 64


def test_labels_cover_requires_every_issuance_label_value() -> None:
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


def test_real_git_issued_environment_preserves_host_identity(issued, monkeypatch):
    import sys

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


def test_validation_refuses_lost_canonical_alias_capability(issued, monkeypatch):
    from booley.runtime import project_image

    project, _legacy, _path, _stamp = issued
    monkeypatch.setattr(project_image, "project_data_alias_capable", lambda _image: True)
    prepared, path, _stamp = issue_built(project, plain_builder(project))
    monkeypatch.setattr(project_image, "project_data_alias_capable", lambda _image: False)
    with pytest.raises(runtime_spec.RuntimeSpecError, match="canonical Booley Directory alias"):
        runtime_spec.validate(project, prepared.spec, path)


def test_authorized_directory_source_refuses_an_ordinary_file(issued, monkeypatch, tmp_path):
    project, _spec, _path, _stamp = issued
    source = tmp_path / "not-a-directory"
    source.write_text("keep", encoding="utf-8")
    monkeypatch.setenv("BOOLEY_DIR", str(source.resolve()))
    with pytest.raises(runtime_spec.RuntimeSpecError, match="mount source is not a directory"):
        runtime_spec.authorized_project_data_source(project)
    assert source.read_text(encoding="utf-8") == "keep"


@pytest.mark.parametrize("count", [0, 2])
def test_seal_refuses_missing_or_duplicate_directory_authority(issued, count):
    project, _issued_spec, _path, _stamp = issued
    spec = build_spec(
        dc.APP_NONE,
        mcp_start_command=dc.mcp_post_start_command(),
        protected_devcontainer_source=str(project / ".devcontainer"),
    )
    mounts = spec["mounts"]
    selected = [raw for raw in mounts if runtime_spec._mount_target(raw) == "/booley"]
    assert len(selected) == 1
    spec["mounts"] = [raw for raw in mounts if raw not in selected] + selected * count
    with pytest.raises(runtime_spec.RuntimeSpecError, match="one exact writable bind"):
        runtime_spec.preview(project, fixed(spec))


def test_seal_refuses_an_already_mounted_directory_workspace_view(issued):
    project, _issued_spec, _path, _stamp = issued
    spec = build_spec(
        dc.APP_NONE,
        mcp_start_command=dc.mcp_post_start_command(),
        protected_devcontainer_source=str(project / ".devcontainer"),
    )
    spec["mounts"].append("source=/untrusted,target=/work/.booley,type=bind")
    with pytest.raises(runtime_spec.RuntimeSpecError, match="workspace view is already mounted"):
        runtime_spec.preview(project, fixed(spec))


def test_runtime_directory_mount_requires_host_source_authority(issued):
    project, _spec, _path, _stamp = issued
    with pytest.raises(
        runtime_spec.RuntimeSpecError, match="lacks an authorized Booley Directory"
    ):
        runtime_spec._require_project_data_mount([], None, project)


def test_runtime_directory_mount_requires_canonical_source(issued):
    project, _spec, _path, _stamp = issued
    intermediate = project / "existing"
    intermediate.mkdir()
    source = intermediate / ".." / ".booley"
    with pytest.raises(runtime_spec.RuntimeSpecError, match="mount source is no longer canonical"):
        runtime_spec._require_project_data_mount([], str(source), project)


def test_canonical_alias_rejects_external_directory_authority(issued, tmp_path):
    project, _spec, _path, _stamp = issued
    external = tmp_path / "external"
    external.mkdir()
    with pytest.raises(runtime_spec.RuntimeSpecError, match="checkout-local Booley Directory"):
        runtime_spec._require_project_data_mount(
            [], str(external), project, layout="canonical-alias"
        )


@pytest.mark.parametrize("damage", ["missing", "duplicate", "readonly"])
def test_runtime_directory_mount_refuses_inexact_host_bind(issued, damage):
    project, _spec, _path, _stamp = issued
    source = project / ".booley"
    mount = f"source={docker_mount_path(source)},target=/booley,type=bind"
    mounts = {"missing": [], "duplicate": [mount, mount], "readonly": [mount + ",readonly"]}[
        damage
    ]
    with pytest.raises(runtime_spec.RuntimeSpecError, match="one exact host-authorized bind"):
        runtime_spec._require_project_data_mount(mounts, str(source), project)


@pytest.mark.parametrize("boundary", ["issuance", "runtime", "lifecycle"])
def test_directory_alias_proof_refuses_missing_image_identity_before_docker(monkeypatch, boundary):
    from booley.runtime import image_lifecycle, project_image

    probe = Mock(side_effect=AssertionError("malformed identity must not reach Docker"))
    monkeypatch.setattr(project_image, "project_data_alias_capable", probe)
    checks = {
        "issuance": (runtime_spec._project_data_alias_capable, runtime_spec.RuntimeSpecError),
        "runtime": (session_runtime._project_data_alias_capable, session_runtime.SessionError),
        "lifecycle": (image_lifecycle._layout_alias_capable, image_lifecycle.ImageLifecycleError),
    }
    check, error = checks[boundary]
    with pytest.raises(error, match="Sandbox image identity is unavailable"):
        check(None)
    probe.assert_not_called()


@pytest.mark.parametrize("section", ["remoteEnv", "containerEnv"])
@pytest.mark.parametrize(
    "key",
    ["ANTHROPIC_API_KEY", "ANTHROPIC_WORKSPACE_ID", "CLAUDE_CODE_OAUTH_TOKEN", "OPENAI_API_KEY"],
)
def test_issued_spec_rejects_unplanned_credential_environment(issued, section, key):
    project, spec, path, _ = issued
    spec[section][key] = f"${{localEnv:{key}}}"
    with pytest.raises(runtime_spec.RuntimeSpecError):
        runtime_spec.validate(project, spec, path)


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


def test_old_credential_schema_requires_refresh(issued):
    project, spec, path, _ = issued
    del spec["remoteEnv"]["BOOLEY_CREDENTIAL_SCHEMA"]
    with pytest.raises(runtime_spec.RuntimeSpecError):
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
    from booley.runtime import auth_token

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
    docker.images = {"sha256:image": sandbox_image("sha256:image", image_policy)}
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
    docker.images = {"sha256:image": sandbox_image("sha256:image", image_policy)}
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
