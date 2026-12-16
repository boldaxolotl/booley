"""Roll-forward ``booley session refresh``: orchestration, failure states, and rerun convergence.

The runtime half is driven against a stateful fake host (``_Host``) behind the ``sr``
primitives, so a rerun after a failed step sees the state the failure left behind.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from booley.core import docker_cli
from booley.eda.provisioning import authority
from booley.eda.provisioning.licensing import flexnet_docker
from booley.harness import init_cmd
from booley.harness import session_refresh as harness_refresh
from booley.runtime import sandbox_spec
from booley.runtime.images.image_lifecycle import (
    ImageLifecycleError,
    Intent,
    LifecycleResult,
    ProjectImageScope,
    Status,
)
from booley.runtime.runtime_context import RuntimeLocation
from booley.runtime.session import (
    issuance_invalidation,
    license_relay,
    sandbox_up,
    session_admission,
    session_refresh,
)
from booley.runtime.session import session_issuance as runtime_spec
from booley.runtime.session import session_runtime as sr
from tests import eda_grant_support
from tests.fake_docker_executable import FakeDocker, install_fake_docker
from tests.flexnet_relay_topology import relay_inspect
from tests.git_support import repository
from tests.harness import test_session_runtime as session_runtime_tests
from tests.harness.session_support import attach_commands
from tests.runtime import test_session_issuance as issuance_fixtures
from tests.runtime.test_sandbox_remedy_workflows import EXTERNAL, HEADLESS_RESEED
from tests.sandbox_venue_fake import place
from tests.session_issuance_support import (
    issue_project,
    rewrite_stamp,
    sandbox_image,
    write_v5_spec_file,
)

issued = issuance_fixtures.issued
docker = issuance_fixtures.docker
installed_host = issuance_fixtures.installed_host
issuable_project = issuance_fixtures.issuable_project
relay_ports = session_runtime_tests.relay_ports
isolated_relay = session_runtime_tests.isolated_relay

OLD_IMAGE = "sha256:old"
NEW_IMAGE = "sha256:new"
UNCHANGED = "The running Sandbox is unchanged."
RERUN = "Run `booley session refresh` again once the cause is fixed."


def _image(
    selected_id: str = NEW_IMAGE, *, graph_changed: bool = True
) -> session_refresh.RefreshImage:
    return session_refresh.RefreshImage(
        selected_id, "sha256:wheel-src", "wheel-sha", graph_changed
    )


def _sandbox(name: str, container_id: str) -> session_admission.Sandbox:
    return session_admission.Sandbox(
        container_id,
        name,
        "/project",
        "project-id",
        datetime(2026, 1, 1, tzinfo=UTC),
        datetime(2026, 1, 1, tzinfo=UTC),
        True,
    )


_REAL_PREPARE = sandbox_up.prepare_up_request
# `getattr` keeps this file importable when the red-phase check applies it to the base commit.
_REAL_REQUIRE_CURRENT_SPEC = getattr(sandbox_up, "require_current_spec", None)
_REAL_TRANSACTION = sandbox_up.run_up_transaction
_REAL_VALIDATE_ISSUED = runtime_spec.validate_issued
_REAL_MATCHES = sr.container_matches_issuance
_REAL_VERIFY = sr.verify_refreshed_session


@dataclass
class _Host:
    """Stateful fake of the host that refresh's Session runtime and up-transaction names act on.

    The canonical Sandbox lives in the shared Docker fake; ``running`` and ``canonical_exists``
    read it, and the real removal step changes it.
    """

    project: Path
    docker: FakeDocker
    events: list[str] = field(default_factory=list)
    other: session_admission.Sandbox | None = None
    relay_exists: bool = False
    real_runtime: bool = False
    # Failure injections.
    check_error: BaseException | None = None
    start_error: Exception | None = None
    t3_relay_error: Exception | None = None
    leave_candidate_on_start_failure: bool = False
    break_lookup_after_start: bool = False
    lookup_broken: bool = False

    @property
    def canonical(self) -> str:
        return sr.session_container_name(self.project)

    @property
    def canonical_exists(self) -> bool:
        return self.canonical in self.docker.containers

    @property
    def container_image(self) -> str | None:
        record = self.docker.containers.get(self.canonical)
        return record["Image"] if record else None

    @property
    def running(self) -> session_admission.Sandbox | None:
        record = self.docker.containers.get(self.canonical)
        if record and record["Running"]:
            return _sandbox(self.canonical, record["Id"])
        return self.other

    def place_canonical(
        self,
        container_id: str = "old-id",
        image: str = OLD_IMAGE,
        *,
        running: bool = True,
        tamper: Callable[[dict], None] | None = None,
    ) -> None:
        self.docker.add_headless_session(self.project, running=running)
        record = self.docker.containers[self.canonical] | {"Id": container_id, "Image": image}
        if tamper is not None:
            tamper(record)
        self.docker.containers[self.canonical] = record

    def run_old_sandbox(self, container_id: str = "old-id", image: str = OLD_IMAGE) -> None:
        self.place_canonical(container_id, image)

    def run_other_sandbox(self, name: str) -> None:
        self.other = _sandbox(name, "other-id")

    def removal_calls(self) -> list[list[str]]:
        return [call for call in self.docker.calls if call[0] in {"stop", "rm"}]

    def mutations(self) -> list[str]:
        """Events that changed Docker or host state."""
        changed = [
            event
            for event in self.events
            if event in {"reissue", "remove_relay", "start", "finalize"}
        ]
        return changed + (["remove"] if self.removal_calls() else [])

    # -- fakes installed over the Session runtime and up-transaction names ----------------

    def resolve_running_sandbox(self, _project: Path):
        if self.lookup_broken:
            raise sr.SessionError("docker ps failed")
        return self.running

    def validate_issued(self, project: Path):
        if self.real_runtime:
            return _REAL_VALIDATE_ISSUED(project)
        return runtime_spec.IssuedSandboxSpec(
            sandbox_spec.SandboxSpec(image=NEW_IMAGE),
            SimpleNamespace(license_profile=None, relay_image_id=None),  # type: ignore[arg-type]
        )

    def container_matches_issuance(self, *args, **kwargs) -> bool:
        return _REAL_MATCHES(*args, **kwargs) if self.real_runtime else True

    def verify_refreshed_session(self, project: Path, image_id: str, **kwargs) -> None:
        if self.real_runtime:
            _REAL_VERIFY(project, image_id, **kwargs)
        elif self.container_image != image_id:
            raise sr.SessionError("the Sandbox is not running the refreshed image")

    def prepare_up_request(self, project: Path):
        if self.real_runtime:
            return _REAL_PREPARE(project)
        self.events.append("check")
        if self.check_error is not None:
            raise self.check_error
        issuance = SimpleNamespace(license_profile=None, relay_image_id=None)
        spec, relay = (
            sandbox_spec.SandboxSpec(image=NEW_IMAGE),
            license_relay.resources(self.project),
        )
        return sandbox_up.UpRequest(spec, issuance, None, self.canonical, (), relay)  # type: ignore[arg-type]

    def require_current_spec(self, *args: object) -> None:
        # The spec above is fabricated, so there is no configuration to rebuild it from.
        if self.real_runtime:
            _REAL_REQUIRE_CURRENT_SPEC(*args)

    def remove_relay(self, _relay: object) -> bool:
        self.events.append("remove_relay")
        # The relay goes after the predecessor, and before the new Sandbox starts.
        assert not self.canonical_exists
        self.relay_exists = False
        return True

    def run_up_transaction(
        self, project: Path, request, *, rebuild: bool, expected_image_id: str | None, **kwargs
    ) -> None:
        if self.real_runtime:
            _REAL_TRANSACTION(
                project, request, rebuild=rebuild, expected_image_id=expected_image_id, **kwargs
            )
            return
        self.events.append("start")
        self.lookup_broken = self.break_lookup_after_start
        if self.relay_exists:
            raise sr.SessionError("the old license relay is still present")
        if self.start_error is not None:
            if self.leave_candidate_on_start_failure:
                self.place_canonical("candidate-id", NEW_IMAGE, running=False)
            raise self.start_error
        self.place_canonical("new-id", expected_image_id or NEW_IMAGE)

    def start_t3_relay(self, _project: Path, _container: str) -> None:
        self.events.append("start_t3_relay")
        if self.t3_relay_error is not None:
            raise self.t3_relay_error


@pytest.fixture
def host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, docker: FakeDocker) -> _Host:
    """A stateful fake host over the shared Docker fake; real lifecycle lock and guards."""
    from booley.runtime.session import t3_relay

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    project = tmp_path / "project"
    project.mkdir(exist_ok=True)
    docker.answer("booley.harness.incontainer_t3 state", stdout="running running\n")
    fake = _Host(project, docker)
    # The tests prove refresh orchestration (step order, messages, rerun convergence) above these
    # names; the Session runtime, Session Issuance and up-transaction tests cover their Docker
    # calls. The refresh steps themselves run for real over the shared Docker fake.
    monkeypatch.setattr(sr, "resolve_running_sandbox", fake.resolve_running_sandbox)
    monkeypatch.setattr(runtime_spec, "validate_issued", fake.validate_issued)
    monkeypatch.setattr(sr, "container_matches_issuance", fake.container_matches_issuance)
    monkeypatch.setattr(sr, "verify_refreshed_session", fake.verify_refreshed_session)
    monkeypatch.setattr(sandbox_up, "prepare_up_request", fake.prepare_up_request)
    # The fake issues no spec, so the comparison has no configuration to rebuild it from.
    monkeypatch.setattr(
        sandbox_up, "require_current_spec", fake.require_current_spec, raising=False
    )
    monkeypatch.setattr(sandbox_up, "run_up_transaction", fake.run_up_transaction)
    monkeypatch.setattr(license_relay, "remove", fake.remove_relay)
    monkeypatch.setattr(t3_relay, "start", fake.start_t3_relay)  # boundary: host TCP relay process
    return fake


def _images(
    host: _Host, image: session_refresh.RefreshImage, *, spec_current: bool = False
) -> Mock:
    """Fake image operations that record their order next to the host's events."""
    images = Mock(spec=session_refresh.RuntimeImageOperations)

    def record(name: str, result=None):
        def call(*_args, **_kwargs):
            host.events.append(name)
            return result

        return call

    images.inspect.side_effect = record("inspect")
    images.converge.side_effect = record("converge", image)
    images.prepare_spec.side_effect = record(
        "prepare_spec", sandbox_spec.SandboxSpec(image=image.selected_id)
    )
    images.spec_is_current.side_effect = record("spec_is_current", spec_current)
    images.reissue.side_effect = record("reissue")
    images.finalize.side_effect = record("finalize")
    return images


def test_changed_image_replaces_running_sandbox(host: _Host) -> None:
    host.run_old_sandbox()
    image = _image()
    images = _images(host, image)

    result = session_refresh.refresh(
        host.project,
        images,
        verbose=True,
        before_stop=lambda sandbox: host.events.append(f"warn {sandbox.container_id}"),
    )

    assert result == session_refresh.RefreshResult(image, "replaced", "old-id", "new-id")
    assert result.message == "replaced old-id → new-id"
    # The spec is reissued and proven startable before the old Sandbox is removed.
    assert host.events == [
        "inspect",
        "converge",
        "prepare_spec",
        "reissue",
        "check",
        "warn old-id",
        "remove_relay",
        "start",
        "start_t3_relay",
        "finalize",
    ]
    images.converge.assert_called_once_with(host.project.resolve(), verbose=True)
    images.prepare_spec.assert_called_once_with(host.project.resolve(), image)
    assert host.running is not None and host.running.container_id == "new-id"
    # The previous Sandbox is stopped, then removed, by its immutable ID.
    assert host.removal_calls() == [["stop", "old-id"], ["rm", "-f", "old-id"]]


def test_rerun_after_success_is_kept_without_docker_mutation(host: _Host) -> None:
    host.run_old_sandbox()
    first = session_refresh.refresh(host.project, _images(host, _image()))
    assert first.outcome == "replaced"
    host.events.clear()
    host.docker.forget_calls()

    # The rerun finds the graph unchanged and the spec current: nothing to replace.
    stable = _image(graph_changed=False)
    hook = Mock()
    second = session_refresh.refresh(
        host.project, _images(host, stable, spec_current=True), before_stop=hook
    )
    hook.assert_not_called()

    assert second == session_refresh.RefreshResult(stable, "kept", "new-id", "new-id")
    assert second.message == "kept: already current"
    assert host.mutations() == ["finalize"]
    assert host.running is not None and host.running.container_id == "new-id"

    # A stale spec, or a changed graph, is not kept even when the Sandbox is running.
    for spec_current, graph_changed in ((False, False), (True, True)):
        host.events.clear()
        again = session_refresh.refresh(
            host.project,
            _images(host, _image(graph_changed=graph_changed), spec_current=spec_current),
        )
        assert again.outcome == "replaced"


def test_harness_converge_uses_host_init_engine(
    host: _Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    from booley.runtime.images.image_lifecycle import ImageRole

    plan = SimpleNamespace(nodes=(SimpleNamespace(role=ImageRole.PROJECT_OVERLAY),))
    monkeypatch.setattr(init_cmd.image_lifecycle, "plan", lambda *_args: plan)
    reconciled = LifecycleResult(
        "booley-sandbox",
        NEW_IMAGE,
        Status.CHANGED,
        changed_images=("booley-sandbox",),
        payload_fingerprint="payload-123",
        wheel_source_fingerprint="wheel-src",
        wheel_sha256="wheel-sha",
    )
    reconcile = Mock(return_value=reconciled)
    monkeypatch.setattr(harness_refresh.image_lifecycle, "reconcile_planned", reconcile)

    # Private seam: the converged image is observable publicly only once the spec is
    # prepared from a real image graph and a Sandbox runs on it.
    image = harness_refresh._RuntimeImages().converge(host.project, verbose=True)

    reconcile.assert_called_once_with(ProjectImageScope(host.project), Intent.ENSURE, verbose=True)
    assert image == session_refresh.RefreshImage(NEW_IMAGE, "wheel-src", "wheel-sha", True)

    # A lifecycle failure, or a result without an immutable ID to pin the Sandbox to,
    # fails the whole refresh before any spec or Docker change.
    host.run_old_sandbox()
    for failure, cause in (
        (ImageLifecycleError("registry unreachable"), "registry unreachable"),
        (None, "immutable Sandbox Image ID"),
    ):
        reconcile.side_effect = failure
        reconcile.return_value = LifecycleResult("booley-sandbox", None, Status.CHANGED)
        with pytest.raises(sr.SessionError) as caught:
            harness_refresh.refresh(host.project)
        message = str(caught.value)
        assert "session refresh failed while reconciling Sandbox Images" in message
        assert cause in message and UNCHANGED in message and RERUN in message
        assert host.mutations() == [] and {call[0] for call in host.docker.calls} <= {"ps"}
        assert not (host.project / ".devcontainer").exists()

    # An actionable plan error (#1083) reaches the user unchanged, before any image work.
    reconcile.reset_mock()
    plan_error = Mock(side_effect=ImageLifecycleError("user-managed"))
    monkeypatch.setattr(init_cmd.image_lifecycle, "plan", plan_error)
    with pytest.raises(ImageLifecycleError, match=r"^user-managed$"):
        harness_refresh.refresh(host.project)
    reconcile.assert_not_called()


@pytest.mark.parametrize(
    ("leave_candidate", "state", "rerun_message"),
    [
        (False, "No Sandbox is running.", "created new-id"),
        (
            True,
            "An unverified Sandbox container {canonical!r} was left in place; "
            "the next refresh verifies or replaces it.",
            "replaced candidate-id → new-id",
        ),
    ],
    ids=["nothing-left", "candidate-left"],
)
def test_start_failure_names_what_is_left_then_rerun_converges(
    host: _Host, leave_candidate: bool, state: str, rerun_message: str
) -> None:
    host.run_old_sandbox()
    host.start_error = sr.SessionError("docker run failed: no such network")
    host.leave_candidate_on_start_failure = leave_candidate

    with pytest.raises(sr.SessionError) as caught:
        session_refresh.refresh(host.project, _images(host, _image()))

    # The old Sandbox is not restored: it was replaced and only a candidate may remain.
    assert str(caught.value) == (
        "session refresh failed while starting the new Sandbox: docker run failed: no such "
        f"network. {state.format(canonical=host.canonical)} {RERUN}"
    )
    assert host.running is None and host.canonical_exists is leave_candidate
    assert host.removal_calls() == [["stop", "old-id"], ["rm", "-f", "old-id"]]

    host.start_error = None
    stable = _image(graph_changed=False)
    rerun = session_refresh.refresh(host.project, _images(host, stable, spec_current=True))
    assert (rerun.image, rerun.message) == (stable, rerun_message)


@pytest.fixture
def project_local_booley_dir(monkeypatch: pytest.MonkeyPatch) -> None:
    """Drop the harness-wide BOOLEY_DIR so ``issued`` uses its own Project data."""

    monkeypatch.delenv("BOOLEY_DIR")


def _reissue_with(project: Path) -> Callable:
    """A ``reissue`` that issues the real spec and stamp, as the harness does."""

    def reissue(*_args, **_kwargs) -> None:
        runtime_spec.issue(runtime_spec.IssuanceRequest(project, None))

    return reissue


def test_start_failure_keeps_reissued_spec_for_session_up(
    project_local_booley_dir, issued, host: _Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    project, spec, stamp = issued
    assert {"customizations", "postAttachCommand"}.isdisjoint(spec.to_dict())
    host.project = project
    runtime_spec.invalidate_project(str(project))  # the previous stamp is gone
    images = _images(host, _image(stamp.image_id))
    images.reissue.side_effect = _reissue_with(project)
    host.start_error = sr.SessionError("docker run failed")

    with pytest.raises(sr.SessionError, match="starting the new Sandbox"):
        session_refresh.refresh(project, images)
    host.real_runtime = True  # the proof below needs the real spec, request and transaction

    # No journal and no park: the reissued spec is a normal Sandbox spec again.
    assert runtime_spec.stamp_path(project).exists()
    assert sr.validate(project)
    assert sr.status(project) == "absent"
    host.docker.networks[sandbox_spec.EGRESS_NETWORK] = {}
    assert sr.up(project) == sr.session_container_name(project)
    assert sr.session_container_name(project) in host.docker.containers


def test_interruption_after_reissue_keeps_old_sandbox_then_rerun_replaces(host: _Host) -> None:
    host.run_old_sandbox()
    host.check_error = KeyboardInterrupt()

    with pytest.raises(KeyboardInterrupt):
        session_refresh.refresh(host.project, _images(host, _image()))

    # Interrupted after the reissue and before any removal: the old Sandbox still runs.
    assert "reissue" in host.events
    assert not host.removal_calls() and "start" not in host.events
    assert host.running is not None and host.running.container_id == "old-id"

    # The rerun sees an unchanged graph and a current spec, but the old Sandbox is on the
    # old image, so it is replaced rather than kept.
    host.check_error = None
    host.events.clear()
    rerun = session_refresh.refresh(
        host.project, _images(host, _image(graph_changed=False), spec_current=True)
    )
    assert rerun.outcome == "replaced"
    assert (rerun.previous_container_id, rerun.container_id) == ("old-id", "new-id")


def test_missing_or_withdrawn_stamp_refreshes(
    project_local_booley_dir, issued, host: _Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    project, _spec, stamp = issued
    host.project = project
    host.run_old_sandbox()
    root = str(project.resolve())

    for case, outcome in (
        ("no stamp", "replaced"),
        ("withdrawn by an EDA Grant change", "created"),
    ):
        if case == "no stamp":
            runtime_spec.stamp_path(project).unlink()
        else:
            # A revocation prepared its journal and withdrew the stamp, then stopped.
            issuance_invalidation.prepare(root)
            issuance_invalidation.invalidate(root)
            assert issuance_invalidation.has_pending(project)
        assert not runtime_spec.stamp_path(project).exists(), case
        images = _images(host, _image(stamp.image_id))
        images.reissue.side_effect = _reissue_with(project)

        # Refresh completes the pending invalidation itself and carries on to replace.
        result = session_refresh.refresh(project, images)

        # Completing the pending invalidation removes the Project's Sandbox resources,
        # so the withdrawn case has no predecessor left to replace.
        assert result.outcome == outcome, case
        assert runtime_spec.stamp_path(project).exists(), case
        assert not issuance_invalidation.has_pending(project), case
        host.run_old_sandbox()


@pytest.mark.parametrize("sandbox_survives", [False, True])
def test_invalidation_cleanup_failure_reports_the_state_it_left(
    host: _Host, monkeypatch: pytest.MonkeyPatch, sandbox_survives: bool
) -> None:
    """Cleanup of a pending EDA Grant change can remove Sandboxes, so the message looks."""
    if sandbox_survives:
        host.run_old_sandbox()
    monkeypatch.setattr(
        issuance_invalidation,
        "recover_all_locked",
        Mock(side_effect=RuntimeError("could not remove network")),
    )

    with pytest.raises(sr.SessionError) as caught:
        session_refresh.refresh(host.project, _images(host, _image()))

    message = str(caught.value)
    assert "failed while completing pending EDA Grant invalidations" in message
    assert "could not remove network" in message
    if sandbox_survives:
        assert f"Sandbox {host.canonical!r} is running." in message
    else:
        assert "No Sandbox is running; pending EDA Grant cleanup may have removed it." in message
    assert RERUN in message
    assert host.mutations() == []


def test_devcontainers_container_refuses_refresh_before_any_change(host: _Host) -> None:
    name = host.docker.add_headless_session(host.project, running=False)
    record = host.docker.containers.pop(name)
    record["Labels"]["devcontainer.local_folder"] = str(host.project)
    host.docker.containers["vscode-box"] = record
    stop_cmd = "docker stop vscode-box"
    rm_cmd = "docker rm vscode-box"

    images = _images(host, _image())
    images.inspect.side_effect = AssertionError("refresh reached images.inspect")

    with pytest.raises(sr.SandboxEntrySkippedError) as caught:
        session_refresh.refresh(host.project, images)

    message = str(caught.value)
    assert type(caught.value).__name__ == "DevContainersContainerError"
    assert "'vscode-box'" in message
    assert f"`{stop_cmd}`" in message
    assert f"`{rm_cmd}`" in message
    assert "booley session up" in message
    assert "VS Code" not in message
    assert host.events == []
    assert host.mutations() == []
    assert "vscode-box" in host.docker.containers


_EXPORT = "export BOOLEY_GATEWAY_KEY before refreshing"
_NOT_CANONICAL = "is running and is not this Project's canonical headless Sandbox"


def _drop(key: str) -> Callable[[dict], None]:
    return lambda record: record["Labels"].pop(key)


_TAMPERS: dict[str, Callable[[dict], None]] = {
    "foreign-project": lambda record: record["Labels"].update({docker_cli.PROJECT_ID_LABEL: "x"}),
    "no-role": _drop(docker_cli.ROLE_LABEL),
    "empty-id": lambda record: record.update({"Id": ""}),
}
_NOT_OURS = "is not this Project's headless Sandbox"
_NO_IDENTITY = "has no immutable container identity"


@pytest.mark.parametrize(
    ("running", "canonical_exists", "cause", "state", "tamper"),
    [
        ("canonical", True, _EXPORT, "the previous Sandbox {canonical!r} is still running.", None),
        (None, True, _EXPORT, "container {canonical!r} was left in place.", None),
        ("other", True, _NOT_CANONICAL, "Sandbox 'other' is running and was not touched.", None),
        (
            "{canonical}-pre-refresh",
            False,
            _NOT_CANONICAL,
            "Sandbox '{canonical}-pre-refresh' is running and was not touched.",
            None,
        ),
        (None, True, _NOT_OURS, "container {canonical!r} was left in place.", "foreign-project"),
        (None, True, _NOT_OURS, "container {canonical!r} was left in place.", "no-role"),
        (None, True, _NO_IDENTITY, "container {canonical!r} was left in place.", "empty-id"),
    ],
    ids=[
        "previous-running",
        "stopped-left",
        "other-running",
        "parked-running",
        "foreign-project",
        "no-role",
        "empty-id",
    ],
)
def test_failure_before_removal_reports_the_state_it_left(
    host: _Host,
    running: str | None,
    canonical_exists: bool,
    cause: str,
    state: str,
    tamper: str | None,
) -> None:
    """A refused start check, a refused removal, or another running Sandbox removes nothing."""
    if running == "canonical":
        host.run_old_sandbox()
    elif running is not None:
        # Only resolve_running_sandbox is faked, so the real canonical-Sandbox guard runs.
        host.run_other_sandbox(running.format(canonical=host.canonical))
    if canonical_exists and running != "canonical":
        host.place_canonical(running=False, tamper=_TAMPERS.get(tamper or ""))
    host.relay_exists = True
    if tamper is None:  # the others get past the start check and meet the real removal step
        host.check_error = sr.SessionError(_EXPORT)

    with pytest.raises(sr.SessionError) as caught:
        session_refresh.refresh(host.project, _images(host, _image()))

    message = str(caught.value)
    assert message.startswith("session refresh failed while removing the previous Sandbox: ")
    assert cause in message
    assert "The Sandbox spec was reissued; " + state.format(canonical=host.canonical) in message
    assert message.endswith(RERUN)
    assert host.mutations() == ["reissue"] and host.relay_exists


def test_state_lookup_failure_keeps_step_and_rerun_advice(host: _Host) -> None:
    host.run_old_sandbox()
    host.start_error = sr.SessionError("docker run failed")
    host.break_lookup_after_start = True

    with pytest.raises(sr.SessionError) as caught:
        session_refresh.refresh(host.project, _images(host, _image()))

    failure = "starting the new Sandbox: docker run failed"
    state = "The Sandbox state could not be read: docker ps failed."
    assert str(caught.value) == f"session refresh failed while {failure}. {state} {RERUN}"
    assert "finalize" not in host.events


def test_refresh_refuses_external_image_with_owner_steps(
    host: _Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    from booley.runtime.images.image_lifecycle import ImageRole

    host.run_old_sandbox()
    plan = SimpleNamespace(nodes=(SimpleNamespace(role=ImageRole.EXTERNAL),))
    # Not Docker: the host image plan and issuance files; the refusal text is logic above them.
    monkeypatch.setattr(init_cmd.image_lifecycle, "plan", lambda *_args: plan)
    monkeypatch.setattr(session_admission, "image_is_managed", lambda _root: False)
    place(monkeypatch, RuntimeLocation.HOST)
    monkeypatch.setattr(runtime_spec, "load_issued_snapshot", lambda _root: object())

    with pytest.raises(RuntimeError) as caught:
        harness_refresh.refresh(host.project)

    assert str(caught.value) == (
        "the selected Sandbox Image cannot use managed refresh: it is externally managed; "
        + EXTERNAL
        + HEADLESS_RESEED
    )
    assert host.mutations() == []
    assert {call[0] for call in host.docker.calls} <= {"ps", "container"}


def test_harness_refresh_reinitializes_project_after_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outcome = session_refresh.RefreshResult(_image(), "replaced", "old-id", "new-id")
    docker = install_fake_docker(tmp_path, monkeypatch, {"run": (0, "git version 2.50.0")})
    refresh = Mock(return_value=outcome)
    monkeypatch.setattr(session_refresh, "refresh", refresh)
    reinitialize = Mock(return_value=[])
    monkeypatch.setattr(init_cmd, "reinitialize_project", reinitialize)

    hook = Mock()
    assert harness_refresh.refresh(tmp_path, verbose=True, before_stop=hook) is outcome

    assert refresh.call_args.kwargs == {"verbose": True, "before_stop": hook}
    # The Git version comes from the new Sandbox Image, probed after the replacement.
    assert docker.calls == [["run", "--rm", NEW_IMAGE, "git", "--version"]]
    reinitialize.assert_called_once_with(tmp_path, init_cmd.ProjectFacts((2, 50, 0)))


@pytest.mark.parametrize("problem", ["duplicate", "unknown"])
def test_refresh_refuses_ambiguous_project_inventory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, docker: FakeDocker, problem: str
) -> None:
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    workspace = tmp_path / "project"
    workspace.mkdir()
    other = docker.containers.pop(docker.add_headless_session(workspace)) | {"Id": "a" * 64}
    if problem == "duplicate":
        docker.add_headless_session(workspace)
    else:
        del other["Labels"]["booley.project-id"]
    docker.containers["other"] = other
    images = Mock(spec=session_refresh.RuntimeImageOperations)
    images.converge.return_value = _image()
    images.prepare_spec.return_value = sandbox_spec.SandboxSpec(image=NEW_IMAGE)
    cause = "multiple running Sandboxes" if problem == "duplicate" else "identity disagrees"
    with pytest.raises(sr.SessionError, match=cause):
        session_refresh.refresh(workspace, images)
    assert {call[0] for call in docker.calls} <= {"ps", "container"}


@pytest.mark.parametrize(
    ("layout", "excluded"), [("plain", ["/.claude"]), ("stealth", ["/.claude"])]
)
def test_finalization_reconciles_git_excludes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, layout: str, excluded: list[str]
) -> None:

    project = repository(tmp_path / "project")
    source = project / ".booley"
    stealth = "[stealth]\nenabled = true\n"
    monkeypatch.delenv("BOOLEY_DIR")
    (source / "config").mkdir(parents=True, exist_ok=True)
    if layout == "stealth":
        (source / "config" / "booley.toml").write_text(stealth, "utf-8")

    session_refresh.finalize_project(project)

    exclude = (project / ".git" / "info" / "exclude").read_text("utf-8").splitlines()
    assert [line for line in exclude if line.startswith("/")] == excluded


def test_refresh_prepares_spec_in_host_egress_mode(project_local_booley_dir, issued) -> None:
    from booley.config.host_config import host_config_path

    project, _spec, stamp = issued
    host_config_path().parent.mkdir(parents=True, exist_ok=True)
    host_config_path().write_text('[sandbox]\negress = "unproxied"\n', encoding="utf-8")
    # Private seam: the prepared spec reaches Docker only through a full refresh, which
    # needs a converged image graph and a started Sandbox.
    images = harness_refresh._RuntimeImages()

    images.prepare_spec(project, _image(stamp.image_id))

    spec = images._preview.spec
    assert spec.networks == (sandbox_spec.UNPROXIED_NETWORK,)
    assert spec.env["BOOLEY_EGRESS"] == "unproxied"
    assert not images.spec_is_current(project)


def _to_v5_stamp(v5_digest: str) -> Callable[[dict[str, object]], None]:
    def mutate(doc: dict[str, object]) -> None:
        doc["version"] = 5
        doc["project_data_layout"] = "legacy"  # a released v5 stamp carries the layout field
        doc["spec_sha256"] = v5_digest
        doc.pop("sandbox_spec", None)
        doc.pop("keeper_image", None)

    return mutate


def _assert_live_relay(
    docker: FakeDocker, relay: license_relay.RelayResources, issuance: runtime_spec.Issuance
) -> dict[str, object]:
    assert relay.relay_container in docker.containers
    rec = docker.containers[relay.relay_container]
    expected = dict(item.split("=", 1) for item in runtime_spec.labels(issuance)) | {
        "booley.role": "license-relay",
        "booley.session-id": relay.session_id,
    }
    assert rec["Image"] == issuance.relay_image_id
    assert expected.items() <= rec["Labels"].items()
    assert set(rec["Networks"]) == {relay.outbound_network, relay.private_network}
    assert relay.private_network in docker.networks and relay.outbound_network in docker.networks
    return rec


def _answer_relay_health_and_spec(
    docker: FakeDocker, relay: license_relay.RelayResources, image_id: str
) -> None:
    """Answer only health/hardening fields FakeDocker does not synthesize; labels/networks stay live."""
    doc = relay_inspect(
        relay,
        image_id,
        config_overrides={"Labels": {"booley.role": "license-relay"}},
        state_overrides={"Id": relay.relay_container, "Name": f"/{relay.relay_container}"},
    )
    docker.answer("inspect", relay.relay_container, "{{.State.Status}}", stdout="running healthy")
    docker.answer("inspect", relay.relay_container, "{{.State.Health.Status}}", stdout="healthy")
    docker.answer(
        "container", "inspect", relay.relay_container, "{{json .}}", stdout=json.dumps(doc)
    )


def _setup_licensed_v5_project(project: Path, docker: FakeDocker):
    authority.register_license(
        "site",
        server_ipv4="10.20.30.40",
        server_hostid="license-server-01",
        lmgrd_port=2100,
        vendor_port=2101,
    )
    issuance_fixtures._enable_vivado(project, "image")
    docker.images[flexnet_docker.RELAY_IMAGE] = issuance_fixtures._RELAY_ID
    docker.networks[sandbox_spec.EGRESS_NETWORK] = {}
    eda_grant_support.add_grant(project, "vivado", license_profile="site")
    _spec, stamp = issue_project(project)
    v5_digest = hashlib.sha256(write_v5_spec_file(project, [])).hexdigest()
    assert v5_digest != stamp.spec_sha256
    rewrite_stamp(project, _to_v5_stamp(v5_digest))
    canonical, relay = sr.session_container_name(project), license_relay.resources(project)
    v5_labels = dict(item.split("=", 1) for item in runtime_spec.labels(stamp)) | {
        "booley.spec-digest": v5_digest
    }
    docker.add_headless_session(project, running=True)
    docker.containers[canonical]["Labels"].update(v5_labels)
    docker.containers[relay.relay_container] = {
        "Id": "v5-relay-id",
        "Running": True,
        "Image": issuance_fixtures._RELAY_ID,
        "Labels": v5_labels
        | {"booley.role": "license-relay", "booley.session-id": relay.session_id},
    }
    return stamp, v5_digest, canonical, relay


def test_t3_relay_start_failure_reports_running_sandbox_and_rerun_converges(host: _Host) -> None:
    from booley.runtime.session import t3_relay

    host.run_old_sandbox()
    host.t3_relay_error = t3_relay.T3RelayError("no free port")
    with pytest.raises(sr.SessionError) as caught:
        session_refresh.refresh(host.project, _images(host, _image()))
    msg = str(caught.value)
    assert "starting the T3 Code relay" in msg and "The new Sandbox new-id is running." in msg
    assert RERUN in msg and "finalize" not in host.events
    host.t3_relay_error, host.events[:] = None, []
    imgs = _images(host, _image(graph_changed=False), spec_current=True)
    assert session_refresh.refresh(host.project, imgs).outcome == "kept"
    assert {"start_t3_relay", "finalize"} <= set(host.events)


def test_v5_to_v6_upgrade_recovery_preserves_relay_and_is_idempotent(
    project_local_booley_dir: None, issuable_project: Path, docker: FakeDocker, isolated_relay
) -> None:
    """Real v5-to-v6 stamp upgrade emits documented recovery, preserves relay, and is idempotent."""
    project = issuable_project
    isolated_relay(project)
    docker.answer("booley.harness.incontainer_t3 state", stdout="running running\n")
    stamp, v5_digest, canonical, relay = _setup_licensed_v5_project(project, docker)
    mutating = {"run", "stop", "rm", "start"}
    before = len(docker.calls)
    for call in (lambda: sr.validate(project), lambda: sr.up(project)):
        with pytest.raises(sr.SessionError, match=r"run `booley session refresh` on the host"):
            call()
    assert not any(
        c[0] in mutating or c[:2] == ["container", "run"] for c in docker.calls[before:]
    )

    _answer_relay_health_and_spec(docker, relay, stamp.relay_image_id or "")
    replaced = session_refresh.refresh(project, issuance_fixtures._HeldImages(stamp.image_id))
    raw_v6 = json.loads(runtime_spec.stamp_path(project).read_text(encoding="utf-8"))
    v6 = runtime_spec.validate_issued(project).issuance
    assert replaced.outcome == "replaced" and raw_v6["version"] == runtime_spec.STAMP_VERSION
    assert v6.spec_sha256 != v5_digest and isinstance(raw_v6.get("sandbox_spec"), dict)
    assert "keeper_image" not in raw_v6 and "project_data_layout" not in raw_v6
    assert f"BOOLEY_SPEC_DIGEST={v6.spec_sha256}" in docker.containers[canonical]["Env"] and (
        docker.containers[canonical]["Labels"]["booley.spec-digest"] == v6.spec_sha256
    )
    _assert_live_relay(docker, relay, v6)
    assert sr.validate(project) == v6.spec_sha256

    before_second = len(docker.calls)
    kept = session_refresh.refresh(project, issuance_fixtures._HeldImages(stamp.image_id))
    assert kept.outcome == "kept" and kept.container_id == replaced.container_id
    assert not any(
        c[0] in mutating or c[:2] == ["container", "run"] for c in docker.calls[before_second:]
    )
    _assert_live_relay(docker, relay, v6)

    (project / ".booley" / "config" / "booley.toml").write_bytes(
        b'[flows.fpga]\nenabled = true\n[eda.vivado]\nprovisioning = "image"\n'
        b'[sandbox]\nimage = "own:1"\n'
    )
    docker.images["own:1"] = sandbox_image("sha256:own1")
    issue_project(project)
    ext_v5 = write_v5_spec_file(project, [])
    rewrite_stamp(project, _to_v5_stamp(hashlib.sha256(ext_v5).hexdigest()))
    with pytest.raises(sr.SessionError) as caught:
        sr.up(project)
    assert (EXTERNAL + HEADLESS_RESEED) in str(caught.value)
    sr.down(project)
    ext_v6 = issue_project(project)[1]
    sr.up(project)
    _assert_live_relay(docker, relay, ext_v6)
    raw_ext = json.loads(runtime_spec.stamp_path(project).read_text(encoding="utf-8"))
    assert raw_ext["version"] == runtime_spec.STAMP_VERSION
    assert (
        isinstance(raw_ext.get("sandbox_spec"), dict) and not sr.ensure(project, ui=False).started
    )


@pytest.mark.parametrize(
    "initial_auth",
    ["api_key", "subscription"],
    ids=["api-key-running", "switch-from-subscription"],
)
def test_preflight_validation_rejects_missing_api_key_without_reissuing(
    project_local_booley_dir: None,
    issuable_project: Path,
    docker: FakeDocker,
    monkeypatch: pytest.MonkeyPatch,
    initial_auth: str,
) -> None:
    project = issuable_project
    config = project / ".booley" / "config" / "booley.toml"
    docker.networks[sandbox_spec.EGRESS_NETWORK] = {}
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    if initial_auth == "api_key":
        config.write_bytes(b'[agent]\nauth = "api_key"\n')
        monkeypatch.setenv("ANTHROPIC_API_KEY", "SYNTHETIC_ANTHROPIC_KEY")
    _spec, stamp = issue_project(project)
    sr.up(project)
    running_before = sr.refresh_container_id(project)
    stamp_before = runtime_spec.stamp_path(project).read_bytes()

    if initial_auth == "api_key":
        monkeypatch.delenv("ANTHROPIC_API_KEY")
    else:
        config.write_bytes(b'[agent]\nauth = "api_key"\n')

    with pytest.raises(sr.SessionError) as caught:
        session_refresh.refresh(project, issuance_fixtures._HeldImages(stamp.image_id))

    assert str(caught.value) == (
        "session refresh failed while validating Sandbox startup: "
        "API-key policy requires ANTHROPIC_API_KEY, which is not set in this "
        f"environment; export ANTHROPIC_API_KEY and retry. {UNCHANGED} {RERUN}"
    )
    assert runtime_spec.stamp_path(project).read_bytes() == stamp_before
    assert sr.refresh_container_id(project) == running_before
    if initial_auth == "subscription":
        config.unlink()
    attached = attach_commands(monkeypatch)
    assert sr.enter(project, ["true"], tty=False) == 0
    assert attached[-1][1] == running_before
