"""Tests for session_runtime: headless Sandbox lifecycle (F-4).

The spec -> `docker run` translation is the part that must not drift from
`devcontainer.build_devcontainer_spec`, so it is tested against a real spec
rather than a hand-written dict.
"""

from __future__ import annotations

import copy
import functools
import json
import logging
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
from _thread import interrupt_main
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext, suppress
from dataclasses import replace as dc_replace
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar
from unittest.mock import Mock

import pytest

from booley.core.booley_dir import reset_cache
from booley.core.host_shell import quote_arg
from booley.core.project_identity import project_label_id
from booley.runtime import health, platform_paths, sandbox_spec
from booley.runtime.images import image_identity, project_image
from booley.runtime.runtime_context import RuntimeLocation
from booley.runtime.session import (
    _session_ops,
    issuance_invalidation,
    sandbox_up,
    session_argv,
    session_refresh,
)
from booley.runtime.session import devcontainer as dc
from booley.runtime.session import session_admission as _session_admission_mod
from booley.runtime.session import session_issuance as runtime_spec
from booley.runtime.session import session_runtime as sr
from booley.runtime.session.session_admission import (
    running_project_sandboxes as real_running_project_sandboxes,
)

# `getattr` keeps this test file importable when the red-phase check applies it to the base commit.
_REAL_DEVCONTAINERS_CONTAINERS = getattr(_session_admission_mod, "devcontainers_containers", None)
from booley.runtime.session.session_refresh import RefreshImage
from tests.booley_checkouts_support import committed_linked_worktree, isolate_git
from tests.devcontainer_spec_support import build_spec
from tests.fake_docker_executable import FakeDocker, install_fake_docker
from tests.flexnet_relay_topology import healthy_topology
from tests.harness.booley_dir_support import select_booley_dir
from tests.harness.session_support import (
    attach_commands,
    capture_sandbox_executions,
    isolate_session_cli,
    run_cli,
)
from tests.lifecycle_lock_support import held_lifecycle_lock, observe_lifecycle_contention
from tests.pipe_holding_tree import (
    heartbeat_tree,
    parent_argv,
    start_deadline_after_tree_start,
    wait_until_heartbeat_stops,
)
from tests.sandbox_venue_fake import place
from tests.session_issuance_support import install_trusted_validator, issue_project, sandbox_image
from tests.subprocess_budget import run_bounded_child
from tests.t3code_fake import TOKEN, echo_listener, serve_t3_code
from tests.time_budget import hang_guard_s, scaled


@pytest.fixture(autouse=True)
def _isolate_session_admission(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    from booley.runtime.session import session_admission

    _ISSUED_SPECS.clear()
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setattr(session_admission, "admit_start", lambda *_args, **_kwargs: None)
    if hasattr(session_admission, "devcontainers_containers"):
        monkeypatch.setattr(
            session_admission, "devcontainers_containers", lambda *_args, **_kwargs: ()
        )
    monkeypatch.setattr(
        session_admission, "running_project_sandboxes", lambda *_args, **_kwargs: ()
    )


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    ws = tmp_path / "i2c"
    ws.mkdir()
    return ws


@pytest.mark.parametrize("entry", [sr.up, sr.ensure])  # `ensure` is what starts the relay
def test_session_up_waits_for_lifecycle_lock(
    workspace: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    entry: Callable[[Path], object],
) -> None:
    lock_path = tmp_path / "host-config" / "locks" / "docker-lifecycle.lock"
    waiting = observe_lifecycle_contention(monkeypatch)

    with held_lifecycle_lock(lock_path) as holder, ThreadPoolExecutor(max_workers=1) as executor:
        result = executor.submit(entry, workspace)
        assert waiting.wait(hang_guard_s())
        # Without a spec `up` refuses at once, so only a held lock keeps it pending.
        assert not result.done()
        holder.release()
        with pytest.raises(sr.SessionError, match="booley session refresh"):
            result.result(timeout=hang_guard_s())

    assert "host Docker lifecycle is busy" in caplog.text


def test_doctor_start_checks_recovery_after_taking_lifecycle_lock(
    workspace: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lock_path = tmp_path / "host-config" / "locks" / "docker-lifecycle.lock"
    waiting = observe_lifecycle_contention(monkeypatch)

    with held_lifecycle_lock(lock_path) as holder, ThreadPoolExecutor(max_workers=1) as executor:
        result = executor.submit(sr.up_without_recovery, workspace)
        assert waiting.wait(hang_guard_s())
        issuance_invalidation.prepare(str(tmp_path / "another-project"))
        holder.release()
        with pytest.raises(sr.RecoveryPendingError):
            result.result(timeout=hang_guard_s())

    assert issuance_invalidation.pending_invalidations() == (str(tmp_path / "another-project"),)


def _spec(app: str = "claude", **kwargs) -> dict:
    defaults = {
        "booley_dir_source": "/c/ws/i2c/.booley",
        "mcp_start_command": dc.mcp_post_start_command(),
    }
    return build_spec(app, **{**defaults, **kwargs})


def _flag_values(argv: list[str], flag: str) -> list[str]:
    return [argv[i + 1] for i, a in enumerate(argv) if a == flag]


def test_container_matches_issuance_ignores_leftover_claude_token(
    pinnable: FakeDocker, workspace: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    legacy = tmp_path / "config" / "booley" / "claude-oauth-token"
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_bytes(b"SYNTHETIC_STORED_TOKEN\n")
    (workspace / ".booley").mkdir()
    (workspace / ".booley" / "booley.toml").write_bytes(b'[agent]\nclis = ["claude"]\n')
    spec = _issued_spec(workspace, credentials={"CLAUDE_CODE_OAUTH_TOKEN": "PLAN_VALUE_UNUSED"})
    state = _issued_container(spec, workspace)
    state["Config"]["Env"] = [
        item for item in state["Config"]["Env"] if not item.startswith("CLAUDE_CODE_OAUTH_TOKEN=")
    ]

    assert _resumes(pinnable, spec, workspace, state)

    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "SYNTHETIC_EXPORTED_TOKEN")
    assert not _resumes(pinnable, spec, workspace, state)
    state["Config"]["Env"].append("CLAUDE_CODE_OAUTH_TOKEN=SYNTHETIC_EXPORTED_TOKEN")
    assert _resumes(pinnable, spec, workspace, state)


class TestContainerName:
    def test_same_basename_projects_do_not_collide(self, tmp_path: Path):
        first = tmp_path / "one" / "i2c"
        second = tmp_path / "two" / "i2c"
        first.mkdir(parents=True)
        second.mkdir(parents=True)
        assert sr.session_container_name(first) != sr.session_container_name(second)


def _test_issuance(workspace: Path) -> SimpleNamespace:
    return SimpleNamespace(
        project_root=str(workspace),
        spec_sha256="current-spec",
        policy_revision=1,
        installation=None,
        license_profile=None,
        relay_image_id="sha256:" + "a" * 64,
        image_id="sha256:" + "b" * 64,
        project_data_source=str(workspace / ".booley"),
        project_data_layout="legacy",
    )


_PATH_WITH_GIT = os.environ.get("PATH", "")
_OLD_IMAGE = "sha256:" + "d" * 64
_AMBIGUOUS = (
    "inspect ambiguous Sandbox resource(s) 'editor'; Booley will not remove them automatically"
)


@pytest.fixture
def fake_docker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeDocker:
    """The shared Docker CLI fake, on which a Sandbox's lifecycle commands succeed silently."""
    replies = {"exec -lc": (0, "")}
    return install_fake_docker(tmp_path / "docker-bin", monkeypatch, replies, images={})


def _record(state: dict) -> dict:
    """The shared fake's record of a `docker container inspect` document."""
    record = {
        "Image": state["Image"],
        "Labels": state["Config"].get("Labels", {}),
        "Mounts": state.get("Mounts", []),
        "Networks": list(state.get("NetworkSettings", {}).get("Networks", {})),
        "Running": state.get("State", {}).get("Running", True),
        # `Name` follows the record, so a rename shows.
        "Inspect": {key: value for key, value in state.items() if key != "Name"},
    }
    return record | {key: state[key] for key in ("Id",) if key in state}


def _place(fake: FakeDocker, name: str, state: dict | str) -> None:
    """Put *state* on the fake; a string is inspect output Docker could not encode."""
    if isinstance(state, str):
        fake.answer("container inspect", name, stdout=state)
    else:
        fake.containers[name] = _record(state)


def _changes(fake: FakeDocker) -> list[list[str]]:
    """The recorded Docker calls that change a container or network."""
    return [
        call
        for call in fake.calls
        if call[0] in {"run", "start", "stop", "rename", "rm", "exec"}
        or call[:2]
        in (
            ["container", "run"],
            ["container", "rm"],
            ["network", "create"],
            ["network", "connect"],
            ["network", "rm"],
        )
    ]


_NO_JOBS = '{"running": [], "unreadable": []}'  # the Standalone Job probe finding nothing


def _answer_layouts(fake: FakeDocker, layouts: dict[str, str]) -> None:
    """Answer the real Booley Directory layout probe per image from *layouts*."""
    from booley.runtime.images import project_image

    project_image.project_data_alias_capable.cache_clear()
    for image, layout in layouts.items():
        fake.answer("--entrypoint=python3", image, stdout=f"{layout}\n")


@pytest.fixture
def issued(workspace: Path, monkeypatch: pytest.MonkeyPatch, fake_docker: FakeDocker) -> Mock:
    """A Project whose host-issued spec validates as `_test_issuance`; returns the `validate_issued` mock."""
    (workspace / ".booley").mkdir()
    spec = _spec()
    _write_spec(workspace, spec)
    fake_docker.networks[dc.EGRESS_NETWORK] = {}
    fake_docker.images[spec["image"]] = spec["image"]
    validate_issued = Mock(
        side_effect=lambda project: runtime_spec.IssuedSandboxSpec(
            _ISSUED_SPECS[project.resolve()], _test_issuance(project)
        )
    )
    # The host-issued authority store and its licence record, not Docker.
    monkeypatch.setattr(runtime_spec, "validate_issued", validate_issued)
    monkeypatch.setattr(
        runtime_spec, "authorized_project_data_source", lambda _path: workspace / ".booley"
    )
    monkeypatch.setattr(runtime_spec, "requested_license", lambda _path, **_kwargs: None)
    return validate_issued


class TestIssuedRuntimeDriftFix:
    @pytest.mark.parametrize(
        ("drifted_names", "expected"),
        [
            pytest.param(
                ("editor", "{canonical}"),
                f"{_AMBIGUOUS}; run `booley session refresh` on the host",
                id="ambiguous-and-canonical",
            ),
            pytest.param(("editor",), _AMBIGUOUS, id="ambiguous-only"),
            pytest.param(
                ("{canonical}",), "run `booley session refresh` on the host", id="canonical-only"
            ),
            pytest.param((), "run `booley session refresh` on the host", id="empty"),
        ],
    )
    def test_names_the_repair_of_each_drifted_container(
        self, workspace: Path, drifted_names: tuple[str, ...], expected: str
    ) -> None:
        canonical = sr.session_container_name(workspace)
        drifted = [canonical if name == "{canonical}" else name for name in drifted_names]

        fix = sr.issued_runtime_drift_fix(workspace, drifted)

        assert fix == expected

    def test_a_linked_worktree_remedy_names_the_main_checkout(
        self, workspace: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        place(monkeypatch, RuntimeLocation.HOST)
        isolate_git(tmp_path, monkeypatch)
        location = tmp_path / "linked-thread"
        linked = committed_linked_worktree(workspace, location, monkeypatch, _PATH_WITH_GIT)
        canonical = sr.session_container_name(workspace)
        scope = f" --project {quote_arg(str(workspace.resolve()))}`"

        assert (
            sr.issued_runtime_drift_fix(workspace, [canonical], checkout=linked)
            == "run `booley session refresh` on the host"
        )
        (workspace / ".booley").mkdir(exist_ok=True)
        (workspace / ".booley" / "booley.toml").write_bytes(b'[sandbox]\nimage = "own:1"\n')
        assert f"`booley init --seed{scope}" in sr.issued_runtime_drift_fix(
            workspace, [canonical], checkout=linked
        )
        assert f"`booley init --seed{scope}" in sr.issued_runtime_drift_fix(
            workspace, [], checkout=linked
        )


# ---------------------------------------------------------------------------
# up() / down() / status()
# ---------------------------------------------------------------------------


_ISSUED_SPECS: dict[Path, sandbox_spec.SandboxSpec] = {}


def _dict_to_sandbox_spec(spec: dict, workspace: Path) -> sandbox_spec.SandboxSpec:
    """Build a typed ``SandboxSpec`` from a test dict spec for ``validate_issued`` fixtures."""
    binds, vols = [], []
    for raw in (spec.get("workspaceMount"), *(spec.get("mounts") or ())):
        if isinstance(raw, str):
            f = dict(
                p.split("=", 1)
                for p in session_argv.substitute(raw, workspace).split(",")
                if "=" in p
            )
            if f.get("type") == "bind" and f.get("source") and f.get("target"):
                binds.append(
                    sandbox_spec.BindMount(f["source"], f["target"], readonly="readonly" in raw)
                )
            elif f.get("type") == "volume" and f.get("source") and f.get("target"):
                vols.append(sandbox_spec.VolumeMount(f["source"], f["target"]))
    args = spec.get("runArgs") or []
    nets = _flag_values(args, "--network") or [dc.EGRESS_NETWORK]
    raw_env = {**(spec.get("remoteEnv") or {}), **(spec.get("containerEnv") or {})}
    env = {
        k: session_argv.substitute(str(v), workspace)
        for k, v in raw_env.items()
        if not session_argv.LOCAL_ENV_RE.search(str(v))
    }
    app = env.get("BOOLEY_AGENT_APP", dc.APP_NONE)
    pol = {
        k.strip(): v.strip()
        for e in env.get(dc.AGENT_CLIS_ENV, "").split(",")
        if "=" in e
        for k, v in (e.split("=", 1),)
    }
    return sandbox_spec.SandboxSpec(
        image=str(spec["image"]),
        workspace_folder=str(spec.get("workspaceFolder") or "/work"),
        remote_user=str(spec.get("remoteUser") or "agent"),
        agent_app=app,
        cli_policies=pol or ({app: "subscription"} if app != dc.APP_NONE else {}),
        network=nets[0],
        extra_networks=tuple(nets[1:]),
        egress="unproxied" if dc.UNPROXIED_NETWORK in nets else "proxy",
        memory=(_flag_values(args, "--memory") or [""])[0],
        memory_swap=(_flag_values(args, "--memory-swap") or [""])[0],
        bind_mounts=tuple(binds),
        volume_mounts=tuple(vols),
        env=env,
        forwarded_env_keys=tuple(
            k for k, v in raw_env.items() if session_argv.LOCAL_ENV_RE.search(str(v))
        ),
        labels=dict(x.split("=", 1) for x in _flag_values(args, "--label") if "=" in x),
        post_create_command=str(spec.get("postCreateCommand") or ""),
        post_start_command=str(spec.get("postStartCommand") or ""),
    )


def _write_spec(workspace: Path, spec: dict) -> None:
    dc.write_devcontainer(workspace, spec)
    _ISSUED_SPECS[workspace.resolve()] = _dict_to_sandbox_spec(spec, workspace)


def _refresh_state(
    *, running: bool = False, networks: dict | None = None, labels: dict | None = None
) -> dict:
    return {
        "Config": {
            "Labels": labels
            or {
                "booley.role": "interactive",
                "booley.project-id": "project-id",
                "booley.license-profile": "none",
            }
        },
        "State": {"Running": running},
        "NetworkSettings": {"Networks": networks or {}},
    }


_LICENSE_PROFILE = SimpleNamespace(
    server_ipv4="10.20.30.40", server_hostid="license-server-01", lmgrd_port=2100, vendor_port=2101
)


def _relay(workspace: Path):
    """The Project's deterministic license relay objects."""
    from booley.eda.provisioning.licensing import flexnet_docker

    return flexnet_docker.resources_for_session(str(workspace.resolve()))


def _issued_state(workspace: Path, image: str, labels: dict[str, str | None]) -> dict:
    """Strict inspect data of a container carrying `_test_issuance`'s labels and *labels*."""
    merged = dict(label.split("=", 1) for label in runtime_spec.labels(_test_issuance(workspace)))
    merged.update(labels)
    state = _refresh_state(labels={k: v for k, v in merged.items() if v is not None})
    state.update(Id="c" * 64, Image=image)
    return state


def _headless_state(
    workspace: Path, *, running: bool = True, image: str | None = None, **labels: str | None
) -> dict:
    """This Project's headless Sandbox, current for `_test_issuance` unless overridden."""
    image = image or _test_issuance(workspace).image_id
    state = _issued_state(workspace, image, {"booley.role": "interactive", **labels})
    state["State"]["Running"] = running
    return state


def _relay_state(workspace: Path, *, image: str | None = None, **labels: str) -> dict:
    """This Project's license relay, current for `_test_issuance` unless overridden."""
    owner = {"booley.role": "license-relay", "booley.session-id": _relay(workspace).session_id}
    image = image or _test_issuance(workspace).relay_image_id
    return _issued_state(workspace, image, {**owner, **labels})


class TestInitReconciliation:
    @pytest.mark.parametrize(
        "drift",
        [{"booley.spec-digest": "older-spec"}, {"image": _OLD_IMAGE}],
        ids=["labels", "image"],
    )
    def test_plans_then_removes_stopped_runtime_from_an_old_issuance(
        self, workspace: Path, fake_docker: FakeDocker, drift: dict
    ) -> None:
        name = sr.session_container_name(workspace)
        _place(fake_docker, name, _headless_state(workspace, running=False, **drift))
        issuance = _test_issuance(workspace)

        assert sr.plan_stopped_headless_runtime_reconciliation(workspace, issuance).pending
        assert _changes(fake_docker) == []
        assert sr.reconcile_stopped_headless_runtime(workspace, issuance)
        assert [call[-1] for call in fake_docker.calls if call[0] == "rm"] == [name]
        assert name not in fake_docker.containers

    @pytest.mark.parametrize("running", [True, False])
    def test_preserves_current_runtime(
        self, workspace: Path, fake_docker: FakeDocker, running: bool
    ) -> None:
        name = sr.session_container_name(workspace)
        _place(fake_docker, name, _headless_state(workspace, running=running))

        assert not sr.reconcile_stopped_headless_runtime(workspace, _test_issuance(workspace))
        assert _changes(fake_docker) == []

    @pytest.mark.parametrize("withdrawn", [True, False], ids=["grant-change", "issuance-stands"])
    def test_stale_running_runtime_names_session_refresh(
        self,
        workspace: Path,
        fake_docker: FakeDocker,
        monkeypatch: pytest.MonkeyPatch,
        withdrawn: bool,
    ) -> None:
        """The refusal names the workflow Sandbox validation prints, also after a Grant change."""

        def snapshot(_root: Path) -> SimpleNamespace:
            if withdrawn:
                raise runtime_spec.IssuanceUnavailableError("withdrawn")
            return SimpleNamespace(license_profile=None)

        # These select the remedy text, above the Docker boundary.
        place(monkeypatch, RuntimeLocation.HOST)
        monkeypatch.setattr(runtime_spec, "load_issued_snapshot", snapshot)
        monkeypatch.setattr(project_image, "project_sandbox_image", lambda _root: "selected")
        monkeypatch.setattr(project_image, "is_managed_sandbox_image", lambda *_args: True)
        name = sr.session_container_name(workspace)
        _place(fake_docker, name, _headless_state(workspace, image=_OLD_IMAGE))

        with pytest.raises(sr.SessionError) as refusal:
            sr.reconcile_stopped_headless_runtime(workspace, _test_issuance(workspace))

        assert str(refusal.value).endswith(
            "uses an older host issuance; run `booley session refresh` on the host"
        )
        assert _changes(fake_docker) == []

    def test_other_project_session_blocks_relay_mutation(
        self, workspace: Path, fake_docker: FakeDocker
    ) -> None:
        relay = _relay(workspace)
        name = sr.session_container_name(workspace)
        _place(fake_docker, name, _headless_state(workspace, running=False, image=_OLD_IMAGE))
        _place(fake_docker, "vscode-session", _headless_state(workspace))
        _place(fake_docker, relay.relay_container, _relay_state(workspace, image=_OLD_IMAGE))

        with pytest.raises(
            sr.SessionError, match="other Project Sessions exist: 'vscode-session'"
        ):
            sr.reconcile_stopped_headless_runtime(workspace, _test_issuance(workspace))

        assert _changes(fake_docker) == []

    @pytest.mark.parametrize(
        ("relay_state", "stale"),
        [
            (None, True),
            ({}, False),
            ({"booley.spec-digest": "older-spec"}, True),
            ({"image": _OLD_IMAGE}, True),
        ],
        ids=["only-networks-left", "current", "older-labels", "other-image"],
    )
    def test_retry_finishes_stale_relay_cleanup_after_container_is_gone(
        self, workspace: Path, fake_docker: FakeDocker, relay_state: dict | None, stale: bool
    ) -> None:
        relay = _relay(workspace)
        fake_docker.networks[relay.private_network] = {}
        if relay_state is not None:
            _place(fake_docker, relay.relay_container, _relay_state(workspace, **relay_state))

        assert sr.reconcile_stopped_headless_runtime(workspace, _test_issuance(workspace)) is stale
        assert (relay.private_network in fake_docker.networks) is not stale
        assert (relay.relay_container in fake_docker.containers) is (
            relay_state is not None and not stale
        )

    @pytest.mark.parametrize("owner", ["sandbox", "relay"])
    def test_preserves_foreign_container(
        self, workspace: Path, fake_docker: FakeDocker, owner: str
    ) -> None:
        if owner == "sandbox":
            name = sr.session_container_name(workspace)
            state = _headless_state(workspace, running=False, **{"booley.project-id": None})
        else:
            name = _relay(workspace).relay_container
            state = _relay_state(workspace, **{"booley.role": "interactive"})
        _place(fake_docker, name, state)

        with pytest.raises(sr.SessionError, match="it was not modified"):
            sr.reconcile_stopped_headless_runtime(workspace, _test_issuance(workspace))

        assert _changes(fake_docker) == []


class TestRefreshContainerTransactions:
    @pytest.mark.parametrize(
        ("state", "message"),
        [
            (None, "cannot inspect Sandbox"),
            ("not-json", "invalid inspection"),
            ("[]", "invalid inspection"),
            (
                json.dumps(
                    {
                        "Config": {},
                        "State": {"Running": False},
                        "NetworkSettings": {"Networks": {}},
                    }
                ),
                "incomplete inspection",
            ),
            (json.dumps(_refresh_state(labels={"booley.role": 7})), "invalid labels"),
        ],
        ids=["docker-error", "not-json", "not-an-object", "incomplete", "non-string-label"],
    )
    def test_strict_inspect_rejects_untrusted_docker_output(
        self, workspace: Path, fake_docker: FakeDocker, state: str | None, message: str
    ) -> None:
        name = sr.session_container_name(workspace)
        if state is None:
            fake_docker.answer("container inspect", name, code=1, stderr="daemon unavailable")
        else:
            _place(fake_docker, name, state)

        with pytest.raises(sr.SessionError, match=message):
            found = sandbox_up.probe_headless_container(workspace)
            assert found is not None and found.labels  # the labels are checked when read

        assert _changes(fake_docker) == []


def _sandbox_state(
    workspace: Path, *, vscode: bool = False, running: bool = True, name: str | None = None
) -> dict:
    """Inspect state of a Sandbox of `_test_issuance`: what the real matcher and selection accept."""
    spec = json.loads(dc.devcontainer_path(workspace).read_text(encoding="utf-8"))
    issuance = _test_issuance(workspace)
    state = _issued_container(spec, workspace, vscode=vscode)
    state["Image"] = issuance.image_id
    state["Config"]["Labels"].update(
        {**dict(label.split("=", 1) for label in runtime_spec.labels(issuance))}
    )
    name = name or sr.session_container_name(workspace)
    state["Config"]["Labels"].update(
        {
            "booley.role": "interactive",
            "booley.project-id": project_label_id(str(workspace.resolve())),
        }
    )
    state.update(Id=f"id-{name}", Name=f"/{name}", Created="2026-01-01T00:00:00Z")
    state["State"] = {"Running": running, "StartedAt": "2026-01-01T00:00:01Z"}
    return state


def _issue_spec(root: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    """Give *root* a spec on disk that validates as `_test_issuance`; return the spec's image."""
    (root / ".booley").mkdir(exist_ok=True)
    image = project_image.project_image_name(root)
    _write_spec(root, _spec(image=image))
    # The host-issued authority store and its licence record lie outside these entry points.
    monkeypatch.setattr(
        runtime_spec,
        "validate_issued",
        lambda project: runtime_spec.IssuedSandboxSpec(
            _ISSUED_SPECS[project.resolve()], _test_issuance(project)
        ),
    )
    monkeypatch.setattr(
        runtime_spec, "authorized_project_data_source", lambda path: path / ".booley"
    )
    monkeypatch.setattr(runtime_spec, "requested_license", lambda _path, **_kwargs: None)
    return image


def _issue_on(fake: FakeDocker, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Give *root* a spec on disk, and its image and the egress network on the shared fake."""
    image = _issue_spec(root, monkeypatch)
    fake.networks[dc.EGRESS_NETWORK] = {}
    fake.images[image] = {"Id": _test_issuance(root).image_id}


@pytest.fixture
def started(
    workspace: Path, monkeypatch: pytest.MonkeyPatch, fake_docker: FakeDocker
) -> FakeDocker:
    """A Project with a spec on disk, and the egress network and spec image on the shared fake."""
    _issue_on(fake_docker, workspace, monkeypatch)
    return fake_docker


@pytest.fixture
def attached(started: FakeDocker, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """`started` with the real Sandbox selection and a stand-in attachment."""
    from booley.runtime.session import session_admission

    # The autouse fixture stubs the selection; these tests read the fake through the real one.
    monkeypatch.setattr(
        session_admission, "running_project_sandboxes", real_running_project_sandboxes
    )
    return SimpleNamespace(docker=started, commands=attach_commands(monkeypatch))


def _configure_image(monkeypatch: pytest.MonkeyPatch, workspace: Path, image: str) -> None:
    """Point `[sandbox].image` of the Project's real `booley.toml` at *image*."""
    from booley.core.booley_dir import reset_cache

    (workspace / ".booley" / "booley.toml").write_text(
        f'[sandbox]\nimage = "{image}"\n', encoding="utf-8"
    )
    monkeypatch.setenv("BOOLEY_DIR", str(workspace / ".booley"))
    reset_cache()


def _add_post_setup_hook(workspace: Path) -> None:
    hooks = workspace / ".booley" / "hooks"
    hooks.mkdir(parents=True, exist_ok=True)
    (hooks / "post-setup.sh").write_bytes(b"#!/bin/sh\n")


def _setup_failed_rebuild_case(
    workspace: Path, docker: FakeDocker, monkeypatch: pytest.MonkeyPatch, case: str, name: str
) -> str | None:
    if case == "startability-refusal":
        spec = json.loads(dc.devcontainer_path(workspace).read_text(encoding="utf-8"))
        spec["remoteEnv"].update({"BOOLEY_AGENT_CLIS": _GATEWAY_RECORD, **_GATEWAY_REFS})
        _write_spec(workspace, spec)
        _place(docker, name, _sandbox_state(workspace, running=True))
        _export_gateway(monkeypatch, BOOLEY_GATEWAY_URL=None)
    elif case in {"stop-fails", "rm-fails"}:
        _place(docker, name, _sandbox_state(workspace, running=True))
        verb = "stop" if case == "stop-fails" else "rm -f"
        docker.answer(verb, f"id-{name}", code=1, stderr=f"{verb.split(maxsplit=1)[0]} denied")
    elif case == "foreign-owner":
        foreign = _sandbox_state(workspace, running=False)
        foreign["Config"]["Labels"]["booley.project-id"] = "other-project"
        _place(docker, name, foreign)
    elif case == "relay-rm-fails":
        _place(docker, name, _sandbox_state(workspace, running=False))
        relay = _relay(workspace).relay_container
        docker.containers[relay] = {"Id": "id-relay", "Running": False}
        docker.answer("container rm -f", relay, code=1, stderr="relay busy")
    elif case in {"run-fails", "state-lookup-fails"}:
        if case == "run-fails":
            _place(docker, name, _sandbox_state(workspace, running=True))
        else:
            docker.answer_in_turn("ps", answers=[(0, "", ""), (0, "", ""), (1, "", "daemon down")])
        docker.answer("run -d --name", name, code=1, stderr="boom")
    elif case in {"verify-image-mismatch", "verify-labels-mismatch"}:
        replacement = _sandbox_state(workspace)
        if case == "verify-image-mismatch":
            _place(docker, name, _sandbox_state(workspace, running=False))
        else:
            replacement["Config"]["Labels"]["booley.project-id"] = "other-project"
        docker.after_run = _record(replacement)
        return "sha256:fresh"
    elif case in {"candidate-cleanup-fails-running", "candidate-cleanup-fails-stopped"}:
        running = case.endswith("running")
        docker.after_run = _record(_sandbox_state(workspace, running=running))
        docker.answer("rm -f", name, code=1, stderr="busy")
        return "sha256:fresh"
    return None


class TestUp:
    def test_new_sandbox_refusal_happens_before_relay_or_docker_mutation(
        self, workspace: Path, started: FakeDocker, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from booley.eda.provisioning.licensing.flexnet_docker import RELAY_IMAGE
        from booley.runtime.session import session_admission

        started.images[RELAY_IMAGE] = {"Id": _test_issuance(workspace).relay_image_id}
        # The licence grant lives in the host authority store, not Docker.
        monkeypatch.setattr(runtime_spec, "requested_license", lambda *_a, **_k: _LICENSE_PROFILE)
        # The refusal text under test is the admission's; the fake Docker cannot hold a
        # host-wide session count, so the public boundary cannot make the real admission refuse.
        monkeypatch.setattr(
            session_admission,
            "admit_start",
            Mock(side_effect=session_admission.AdmissionError("host is at max_sessions=1")),
        )

        with pytest.raises(sr.SessionError, match="max_sessions=1"):
            sr.up(workspace)

        assert _changes(started) == []

    @pytest.mark.parametrize("own", [True, False], ids=["own", "other"])
    def test_doctor_start_refuses_pending_recovery_that_up_completes(
        self, workspace: Path, started: FakeDocker, own: bool
    ) -> None:
        identity = str(workspace.resolve() if own else workspace / "other")
        _place(started, sr.session_container_name(workspace), _sandbox_state(workspace))
        issuance_invalidation.prepare(identity)
        stamps = runtime_spec.stamp_store()
        stamps.write(identity, "{}")

        with pytest.raises(sr.RecoveryPendingError):
            sr.up_without_recovery(workspace)

        assert issuance_invalidation.pending_invalidations() == (identity,)
        assert stamps.path(identity).read_bytes() == b"{}"
        assert _changes(started) == []
        with pytest.raises(sr.SessionError, match="recovered interrupted Sandbox host state"):
            sr.up(workspace)
        assert issuance_invalidation.pending_invalidations() == ()

    @pytest.mark.parametrize("entry", ["up", "up_without_recovery"])
    @pytest.mark.parametrize(
        ("state", "verbs", "hooks"),
        [
            pytest.param(None, ["run"], ["postCreateCommand", "postStartCommand"], id="absent"),
            pytest.param(False, ["start"], ["postStartCommand"], id="stopped"),
            # A resumed container must not re-copy the credential seed.
            pytest.param(True, [], ["postStartCommand"], id="running"),
        ],
    )
    @pytest.mark.parametrize("hooked", [False, True], ids=["no-hook", "hook"])
    def test_lifecycle_verbs_and_hooks(
        self,
        workspace: Path,
        started: FakeDocker,
        caplog: pytest.LogCaptureFixture,
        capfd: pytest.CaptureFixture[str],
        state: bool | None,
        verbs: list[str],
        hooks: list[str],
        entry: str,
        hooked: bool,
    ) -> None:
        name = sr.session_container_name(workspace)
        if state is not None:
            _place(started, name, _sandbox_state(workspace, running=state))
        if hooked:
            _add_post_setup_hook(workspace)
        hook = "booley.harness.incontainer_post_setup"
        started.answer("exec -lc", hook, stdout="hook output\n")
        spec = json.loads(dc.devcontainer_path(workspace).read_text(encoding="utf-8"))

        assert getattr(sr, entry)(workspace) == name

        assert [call[0] for call in started.calls if call[0] in {"run", "start"}] == verbs
        # Before the lifecycle commands, whose registrar launches the Automatic Doctor.
        setup = [f"python -m {hook}"] if hooked else []
        assert [call for call in started.calls if call[0] == "exec"] == [
            ["exec", name, "bash", "-lc", command]
            for command in [*setup, *(spec[key] for key in hooks)]
        ]
        # The hook's output and warning reach the `session up` terminal only uncaptured.
        assert capfd.readouterr().out.count("hook output") == len(setup)
        assert "superseded" not in caplog.text

    def test_a_sandbox_recreated_after_down_keeps_its_t3_code_state(
        self, workspace: Path, started: FakeDocker
    ) -> None:
        name = sr.session_container_name(workspace)
        _place(started, name, _sandbox_state(workspace, running=False))
        sr.up(workspace)
        started.forget_calls()

        sr.down(workspace)
        sr.up(workspace)

        later = started.calls
        (created,) = [call for call in later if call[0] == "run"]
        mounts = _flag_values(created, "--mount")
        assert "source=booley-t3-state-i2c,target=/home/agent/.t3,type=volume" in mounts
        assert "BOOLEY_T3_BASE_DIR=/home/agent/.t3-i2c" in _flag_values(created, "-e")
        assert any(mount.endswith("target=/booley,type=bind") for mount in mounts)
        assert not any(c[0] == "volume" or (c[0] == "rm" and "-v" in c) for c in later)

    def test_existing_container_with_runtime_drift_is_never_started(
        self, workspace: Path, started: FakeDocker
    ) -> None:
        name = sr.session_container_name(workspace)
        _place(started, name, {**_sandbox_state(workspace, running=False), "Mounts": []})

        with pytest.raises(sr.SessionError, match="does not match the current host issuance"):
            sr.up(workspace)

        assert _changes(started) == []

    @pytest.mark.parametrize("running", [True, False], ids=["running", "stopped-container"])
    def test_rebuild_rolls_forward_directly(
        self, workspace: Path, attached: SimpleNamespace, running: bool
    ) -> None:
        docker = attached.docker
        name = sr.session_container_name(workspace)
        legacy_backup = f"{name}-pre-refresh"
        _place(docker, name, _sandbox_state(workspace, running=running))
        _place(docker, legacy_backup, _sandbox_state(workspace, running=False, name=legacy_backup))
        warned: list[tuple[str, list[list[str]]]] = []

        sr.ensure(
            workspace,
            rebuild=True,
            ui=False,
            before_stop=lambda sandbox: warned.append((sandbox.name, _changes(docker))),
        )

        verbs = [call for call in _changes(docker) if call[0] != "exec"]
        assert warned == ([(name, [])] if running else [])  # warned before any change
        assert not any(call[0] == "rename" for call in docker.calls)
        if running:
            assert verbs.pop(0) == ["stop", f"id-{name}"]
        assert verbs[0] == ["rm", "-f", f"id-{name}"]
        assert verbs[1][0] == "run"
        assert legacy_backup in docker.containers

    @pytest.mark.parametrize(
        ("case", "expected_fragments"),
        [
            pytest.param(
                "startability-refusal",
                (
                    "removing the previous Sandbox",
                    "BOOLEY_GATEWAY_URL is not set",
                    "Sandbox '{name}' is still running.",
                    "Run `booley session up --rebuild` again",
                ),
                id="startability-refusal",
            ),
            pytest.param(
                "stop-fails",
                (
                    "removing the previous Sandbox",
                    "stop denied",
                    "Sandbox '{name}' is still running.",
                    "Run `booley session up --rebuild` again",
                ),
                id="stop-fails",
            ),
            pytest.param(
                "rm-fails",
                (
                    "removing the previous Sandbox",
                    "rm denied",
                    "Container '{name}' was left in place; no Sandbox is running.",
                    "Run `booley session up --rebuild` again",
                ),
                id="rm-fails",
            ),
            pytest.param(
                "foreign-owner",
                (
                    "removing the previous Sandbox",
                    "not this Project's headless Sandbox",
                    "Container '{name}' was left in place; no Sandbox is running.",
                ),
                id="foreign-owner",
            ),
            pytest.param(
                "relay-rm-fails",
                (
                    "removing the license relay",
                    "could not clean up license relay",
                    "No Sandbox is running.",
                ),
                id="relay-rm-fails",
            ),
            pytest.param(
                "run-fails",
                (
                    "starting the replacement Sandbox",
                    "docker run failed",
                    "No Sandbox is running.",
                    "Run `booley session up --rebuild` again",
                ),
                id="run-fails",
            ),
            pytest.param(
                "verify-image-mismatch",
                (
                    "starting the replacement Sandbox",
                    "refreshed Sandbox uses",
                    "No Sandbox is running.",
                ),
                id="verify-image-mismatch",
            ),
            pytest.param(
                "verify-labels-mismatch",
                (
                    "starting the replacement Sandbox",
                    "labels or network topology",
                    "No Sandbox is running.",
                ),
                id="verify-labels-mismatch",
            ),
            pytest.param(
                "candidate-cleanup-fails-running",
                (
                    "starting the replacement Sandbox",
                    "could not remove failed Session candidate",
                    "An unverified replacement Sandbox '{name}' is running.",
                ),
                id="candidate-cleanup-fails-running",
            ),
            pytest.param(
                "candidate-cleanup-fails-stopped",
                (
                    "starting the replacement Sandbox",
                    "could not remove failed Session candidate",
                    "An unverified Sandbox container '{name}' was left in place; no Sandbox is running.",
                ),
                id="candidate-cleanup-fails-stopped",
            ),
            pytest.param(
                "state-lookup-fails",
                (
                    "starting the replacement Sandbox",
                    "docker run failed",
                    "The Sandbox state could not be read:",
                ),
                id="state-lookup-fails",
            ),
        ],
    )
    def test_failed_rebuild_reports_state_without_rollback(
        self,
        workspace: Path,
        attached: SimpleNamespace,
        monkeypatch: pytest.MonkeyPatch,
        case: str,
        expected_fragments: tuple[str, ...],
    ) -> None:
        docker = attached.docker
        name = sr.session_container_name(workspace)
        warned: list[str] = []
        expected_image_id = _setup_failed_rebuild_case(workspace, docker, monkeypatch, case, name)

        with pytest.raises(sr.SessionError) as exc_info:
            if expected_image_id is None:
                sr.ensure(
                    workspace,
                    rebuild=True,
                    ui=False,
                    before_stop=lambda sandbox: warned.append(sandbox.name),
                )
            else:
                sr.up(workspace, rebuild=True, expected_image_id=expected_image_id)

        message = str(exc_info.value)
        for fragment in expected_fragments:
            assert fragment.format(name=name) in message
        assert not any(call[0] == "rename" for call in docker.calls)
        if case in {"startability-refusal", "foreign-owner"}:
            assert _changes(docker) == []
            assert warned == []
        elif case == "stop-fails":
            assert not any(call[0] in {"rm", "run"} for call in docker.calls)
        elif case in {"rm-fails", "relay-rm-fails"}:
            assert not any(call[0] in {"start", "run"} for call in docker.calls)
        elif case in {"run-fails", "verify-image-mismatch", "verify-labels-mismatch"}:
            assert name not in docker.containers
            assert not any(call[0] == "start" for call in docker.calls)

    @pytest.mark.parametrize(
        ("reply", "detail"),
        [
            pytest.param(None, "run failed: container is running", id="stderr"),
            pytest.param(("invalid mount config\n", ""), "invalid mount config", id="stdout-only"),
            pytest.param(("", ""), "exit 125", id="no-output"),
        ],
    )
    def test_docker_run_failure_raises(
        self, workspace: Path, started: FakeDocker, reply: tuple[str, str] | None, detail: str
    ) -> None:
        code, (stdout, stderr) = (
            (1, ("", "run failed: container is running")) if reply is None else (125, reply)
        )
        started.answer("run -d --name", code=code, stdout=stdout, stderr=stderr)

        with pytest.raises(sr.SessionError, match=f"docker run failed: {detail}"):
            sr.up(workspace)

    def test_failing_hook_warns_but_leaves_container_up(
        self, workspace: Path, started: FakeDocker, caplog: pytest.LogCaptureFixture
    ) -> None:
        _add_post_setup_hook(workspace)
        started.answer("exec -lc", code=1, stderr="registrar boom")

        assert sr.up(workspace) == sr.session_container_name(workspace)

        assert "post-setup hook in the main checkout failed (exit 1)" in caplog.text
        assert "postCreateCommand failed" in caplog.text
        assert sr.session_container_name(workspace) in started.containers

    @pytest.mark.parametrize("state", [None, False], ids=["absent", "stopped"])
    def test_interrupted_main_checkout_hook_keeps_no_new_sandbox(
        self, workspace: Path, started: FakeDocker, state: bool | None
    ) -> None:
        name = sr.session_container_name(workspace)
        if state is not None:
            _place(started, name, _sandbox_state(workspace, running=state))
        _add_post_setup_hook(workspace)
        started.pause_after("booley.harness.incontainer_post_setup")

        def interrupt() -> None:
            """Ctrl-C while the hook's `docker exec` is running."""
            started.wait_until_paused()
            interrupt_main()
            started.resume()

        with ThreadPoolExecutor(max_workers=1) as executor:
            interrupted = executor.submit(interrupt)
            with pytest.raises(KeyboardInterrupt):
                sr.up(workspace)
        interrupted.result()

        # A new Sandbox without its lifecycle commands would be reused as it is.
        assert (name in started.containers) is (state is not None)


def _docker_mounts(spec: dict, workspace: Path, booley_dir_target: str) -> list[dict]:
    """Docker's view of the spec's mounts, with the Booley Directory bound at *booley_dir_target*."""
    mounts: list[dict] = []
    for raw in [spec["workspaceMount"], *spec["mounts"]]:
        fields = dict(
            f.split("=", 1) for f in session_argv.substitute(raw, workspace).split(",") if "=" in f
        )
        target = fields["target"]
        mount = {
            "Destination": booley_dir_target if target == dc.BOOLEY_DIR_TARGET else target,
            "Source": fields["source"],
            "Type": fields["type"],
            "RW": "readonly" not in raw,
        }
        if fields["type"] == "volume":
            mount.update(
                Name=fields["source"], Source=f"/var/lib/docker/volumes/{fields['source']}"
            )
        mounts.append(mount)
    return mounts


def _issued_container(spec: dict, workspace: Path, *, vscode: bool = False) -> dict:
    """Inspect state of a container started exactly as *spec* issues it."""
    container = {
        key: session_argv.substitute(str(v), workspace) for key, v in spec["containerEnv"].items()
    }
    sections = (container,) if vscode else (spec["remoteEnv"], container)
    environment = {key: value for section in sections for key, value in section.items()}
    labels = dict(
        item.split("=", 1)
        for item in _flag_values(spec.get("runArgs", []), "--label")
        if "=" in item
    )
    if vscode:
        labels["devcontainer.local_folder"] = str(workspace)
    return {
        "Image": spec["image"],
        "Config": {
            "Image": spec["image"],
            "User": "agent",
            "WorkingDir": "/work",
            "Env": [f"{key}={value}" for key, value in environment.items()],
            "Labels": labels,
        },
        "HostConfig": {
            "Init": True,
            "CapDrop": ["ALL"],
            "Privileged": False,
            "PublishAllPorts": False,
            "SecurityOpt": ["no-new-privileges"],
            "PidsLimit": dc.SESSION_PIDS_LIMIT,
            "Memory": 0,
        },
        "NetworkSettings": {
            "Networks": {n: {} for n in _flag_values(spec["runArgs"], "--network")}
        },
        "Mounts": _docker_mounts(spec, workspace, dc.BOOLEY_DIR_TARGET),
    }


def _resumes(
    fake: FakeDocker, spec: dict | sandbox_spec.SandboxSpec, workspace: Path, state: dict
) -> bool:
    """Whether `session up` would resume *state* as the Sandbox *spec* issues."""
    typed = _dict_to_sandbox_spec(spec, workspace) if isinstance(spec, dict) else spec
    issuance = _test_issuance(workspace)
    issuance.image_id = typed.image
    state["Config"]["Labels"].update(
        label.split("=", 1) for label in runtime_spec.labels(issuance)
    )
    _place(fake, "sandbox", state)
    return sr.container_matches_issuance("sandbox", issuance, spec=typed)


@pytest.fixture
def pinnable(fake_docker: FakeDocker) -> FakeDocker:
    """The shared fake holding the image `_issued_spec` pins."""
    fake_docker.images["sha256:test"] = "sha256:test"
    return fake_docker


def _issued_spec(workspace: Path, **options: object) -> dict:
    spec = build_spec(
        "claude", image="sha256:test", booley_dir_source=str(workspace / ".booley"), **options
    )
    runtime_spec.pin_image(spec)
    return spec


_VSCODE_VOLUME = {"Destination": "/vscode", "Name": "vscode", "Type": "volume", "RW": True}
_HOST_SECRET = {"Destination": "/host-secret", "Source": "/etc", "Type": "bind", "RW": False}


class TestContainerResumeChecks:
    @pytest.mark.parametrize(
        ("edit", "matches"),
        [
            pytest.param(lambda mounts: None, True, id="issued"),
            pytest.param(lambda m: m.append(_VSCODE_VOLUME), False, id="headless-vscode-volume"),
            pytest.param(lambda m: m.append(_HOST_SECRET), False, id="headless-extra"),
            pytest.param(lambda m: m[0].update(Source=None), False, id="unreadable-source"),
            pytest.param(
                lambda m: m[1].update(Destination="/former-mount"), False, id="former-booley-dir"
            ),
            pytest.param(lambda m: m[2].update(Name="other"), False, id="other-volume"),
            pytest.param(lambda m: m.pop(1), False, id="missing-booley-dir"),
        ],
    )
    def test_resume_accepts_only_issued_mounts(
        self, workspace: Path, pinnable: FakeDocker, edit, matches: bool
    ) -> None:
        spec = _issued_spec(workspace)
        state = _issued_container(spec, workspace)
        edit(state["Mounts"])

        assert _resumes(pinnable, spec, workspace, state) is matches

    @pytest.mark.parametrize("spec_source", ["/c/Users/dev/project", "/C/Users/dev/project"])
    def test_wsl2_mount_path_matches_spec(
        self, pinnable: FakeDocker, monkeypatch: pytest.MonkeyPatch, spec_source: str
    ) -> None:
        workspace = Path("/c/Users/dev/project")
        spec = _issued_spec(workspace)
        state = _issued_container(spec, workspace)
        # Docker Desktop reports this source only on a Windows host, where a POSIX runner cannot
        # run `docker` with IS_WINDOWS forced: drive the mount check above the Docker boundary.
        monkeypatch.setattr(platform_paths, "IS_WINDOWS", True)
        spec["workspaceMount"] = f"source={spec_source},target=/work,type=bind"
        state["Mounts"][0]["Source"] = "/run/desktop/mnt/host/c/Users/dev/project"

        assert _session_ops._mounts_match_spec(state["Mounts"], spec, workspace)

    @pytest.mark.parametrize(
        "drift",
        [
            None,
            ("GIT_CONFIG_VALUE_0", None),
            ("GIT_CONFIG_VALUE_0", "Human"),
            ("BOOLEY_SANDBOX_IMAGE_ID", None),
        ],
        ids=["issued", "missing", "changed", "pre-image-identity"],
    )
    def test_resume_requires_issued_git_environment(
        self, workspace: Path, pinnable: FakeDocker, drift
    ) -> None:
        spec = _issued_spec(workspace)
        state = _issued_container(spec, workspace)
        if drift is not None:
            key, value = drift
            env = [item for item in state["Config"]["Env"] if not item.startswith(f"{key}=")]
            state["Config"]["Env"] = env + ([f"{key}={value}"] if value else [])

        assert _resumes(pinnable, spec, workspace, state) is (drift is None)

    @pytest.mark.parametrize(
        ("network", "matches"),
        [(dc.UNPROXIED_NETWORK, True), (dc.EGRESS_NETWORK, False)],
        ids=["routed-network", "egress-network"],
    )
    def test_resume_matches_issued_egress_topology(
        self, workspace: Path, pinnable: FakeDocker, network: str, matches: bool
    ) -> None:
        spec = _issued_spec(workspace, egress="unproxied")
        state = _issued_container(spec, workspace)
        state["NetworkSettings"]["Networks"] = {network: {}}

        assert _resumes(pinnable, spec, workspace, state) is matches


def _provisionable_relay(fake: FakeDocker, workspace: Path) -> None:
    """Answer the relay's start, which the fake's state does not model, and its health poll."""
    relay = _relay(workspace).relay_container
    fake.answer("container run", relay)
    fake.answer("network connect --alias")
    fake.answer("inspect", relay, "{{.State.Status}}", stdout="running healthy")


def _healthy_relay(
    fake: FakeDocker, workspace: Path, session: str | None, issuance: SimpleNamespace | None = None
) -> None:
    """Answer every inspect of one issued, healthy relay topology, with *session* on it."""
    issuance = issuance or _test_issuance(workspace)
    topology = healthy_topology(
        _relay(workspace), session, issuance.relay_image_id, runtime_spec.labels(issuance)
    )
    for words, (_code, text) in topology.items():
        fake.answer(words, stdout=text)


def _relay_started(fake: FakeDocker) -> bool:
    return any(call[:2] == ["container", "run"] for call in fake.calls)


class TestLicensedRelayLifecycle:
    @pytest.fixture
    def licensed(
        self, workspace: Path, monkeypatch: pytest.MonkeyPatch, started: FakeDocker
    ) -> FakeDocker:
        """License the `started` Project and put the issued relay image on the fake."""
        from booley.eda.provisioning.licensing.flexnet_docker import RELAY_IMAGE

        # The licence grant lives in the host authority store, not Docker.
        monkeypatch.setattr(runtime_spec, "requested_license", lambda *_a, **_k: _LICENSE_PROFILE)
        started.images[RELAY_IMAGE] = {"Id": _test_issuance(workspace).relay_image_id}
        return started

    def test_relay_start_failure_prevents_session_create(
        self, workspace: Path, licensed: FakeDocker
    ) -> None:
        relay = _relay(workspace)
        licensed.answer("container run", relay.relay_container, code=1, stderr="unhealthy")

        with pytest.raises(sr.SessionError, match=r"could not start licensed Sandbox.*unhealthy"):
            sr.up(workspace)

        assert not any(call[0] == "run" for call in licensed.calls)

    @pytest.mark.parametrize(
        ("failure", "message"),
        [("create", "docker run failed"), ("connect", "licensed Sandbox topology failed")],
        ids=["create", "connect"],
    )
    def test_failed_start_removes_session_and_relay(
        self, workspace: Path, licensed: FakeDocker, failure: str, message: str
    ) -> None:
        name, relay = sr.session_container_name(workspace), _relay(workspace)
        _provisionable_relay(licensed, workspace)
        if failure == "create":
            licensed.answer("run -d --name", name, code=1, stderr="create failed")
        else:  # the new Session never joined the private license network
            _healthy_relay(licensed, workspace, name)
            licensed.answer("inspect", name, "{{json .NetworkSettings.Networks}}", stdout="{}")

        with pytest.raises(sr.SessionError, match=message):
            sr.up(workspace)

        calls = licensed.calls
        created = next(i for i, call in enumerate(calls) if call[0] == "run")
        for network in (relay.private_network, relay.outbound_network):
            assert ["network", "rm", network] in calls[created:]
        assert ["container", "rm", "-f", relay.relay_container] in calls[created:]
        assert (["rm", "-f", name] in calls) is (failure == "connect")

    def test_resume_validates_exact_relay_before_start(
        self, workspace: Path, licensed: FakeDocker
    ) -> None:
        name = sr.session_container_name(workspace)
        _place(licensed, name, _sandbox_state(workspace, running=False))
        _healthy_relay(licensed, workspace, name)

        sr.up(workspace)

        calls = licensed.calls
        nets = "{{json .NetworkSettings.Networks}}"
        session_networks = ["container", "inspect", name, "--format", nets]
        assert calls.index(session_networks) < calls.index(["start", name])
        assert not _relay_started(licensed)

    def test_resume_refuses_a_drifted_relay(self, workspace: Path, licensed: FakeDocker) -> None:
        name = sr.session_container_name(workspace)
        _place(licensed, name, _sandbox_state(workspace, running=False))
        _healthy_relay(licensed, workspace, name)
        licensed.answer("inspect", name, "{{json .NetworkSettings.Networks}}", stdout="{}")

        with pytest.raises(sr.SessionError, match="licensed Sandbox topology is invalid"):
            sr.up(workspace)

        assert ["start", name] not in licensed.calls

    def test_licensed_rebuild_replaces_sandbox_and_relay(
        self, workspace: Path, licensed: FakeDocker
    ) -> None:
        name, relay = sr.session_container_name(workspace), _relay(workspace)
        _place(licensed, name, _sandbox_state(workspace, running=False))
        licensed.containers[relay.relay_container] = {"Id": "id-relay", "Running": True}
        _provisionable_relay(licensed, workspace)
        _healthy_relay(licensed, workspace, name)

        assert sr.up(workspace, rebuild=True) == name

        calls = licensed.calls
        assert ["rm", "-f", f"id-{name}"] in calls
        assert ["container", "rm", "-f", relay.relay_container] in calls
        assert _relay_started(licensed)
        assert any(call[0] == "run" for call in calls)
        assert not any(call[0] == "rename" for call in calls)


class TestPreflight:
    @pytest.mark.parametrize(
        ("missing", "message"),
        [
            pytest.param("network", "booley init", id="egress-network"),
            pytest.param("image", "not built", id="sandbox-image"),
            pytest.param("relay-image", r"license relay image.*booley init", id="relay-image"),
        ],
    )
    def test_start_refused_before_create(
        self,
        workspace: Path,
        started: FakeDocker,
        monkeypatch: pytest.MonkeyPatch,
        missing: str,
        message: str,
    ) -> None:
        if missing == "network":
            started.networks = {}
        elif missing == "image":
            started.images = {}
        else:
            # The licence grant lives in the host authority store, not Docker.
            monkeypatch.setattr(
                runtime_spec, "requested_license", lambda *_a, **_k: _LICENSE_PROFILE
            )

        with pytest.raises(sr.SessionError, match=message):
            sr.up(workspace)

        assert _changes(started) == []

    def test_missing_issued_spec_names_sandbox_remedy(self, workspace: Path):
        with pytest.raises(sr.SessionError, match="booley session refresh"):
            sr.up(workspace)

    def test_unproxied_spec_creates_routed_network_without_egress_network(
        self, workspace: Path, started: FakeDocker
    ) -> None:
        image = project_image.project_image_name(workspace)
        _write_spec(workspace, _spec(egress="unproxied", image=image))
        started.networks = {}

        assert sr.up(workspace) == sr.session_container_name(workspace)

        creates = [call for call in started.calls if call[:2] == ["network", "create"]]
        assert [call[-1] for call in creates] == [dc.UNPROXIED_NETWORK]


_DIGEST = "sha256:" + "a" * 64
_OTHER_DIGEST = "sha256:" + "b" * 64


def _provenance(fingerprint: str) -> dict:
    """Image record of a Booley-built Sandbox Image selected by *fingerprint*."""
    labels = {
        "io.booley.provenance.schema": "3",
        "io.booley.artifact.role": "wheel-overlay",
        "io.booley.build.recipe-fingerprint": "wheel-recipe",
        "io.booley.sandbox.selection-fingerprint": fingerprint,
    }
    return {"Labels": labels}


class TestImageDriftWarning:
    """F-6: [sandbox].image changed after init leaves the untracked spec frozen
    on the old image, and `session up` would silently start it. doctor already
    WARNs on the drift; `up` must surface it inline (warn only, never rewrite
    the spec)."""

    @pytest.mark.parametrize(
        ("configured", "issued", "images", "warns", "moved"),
        [
            # The spec on disk says the default image; the toml was pointed at a project image.
            pytest.param("i2c-booley-sandbox", "booley-sandbox", {}, True, 0, id="spec-vs-toml"),
            pytest.param("booley-sandbox", None, {}, False, 0, id="matching"),
            pytest.param(None, None, {}, False, 0, id="no-project-config"),
            pytest.param(
                None,
                _DIGEST,
                {_DIGEST: {"Id": _DIGEST}, "PROJECT": {"Id": _DIGEST}},
                False,
                0,
                id="pinned-digest-same-id",
            ),
            # #786: the tag moved but the selection is the same: a DEBUG note, never a WARNING.
            pytest.param(
                None,
                _DIGEST,
                {
                    _DIGEST: {"Id": _DIGEST, **_provenance("f" * 64)},
                    "PROJECT": {"Id": _OTHER_DIGEST, **_provenance("f" * 64)},
                },
                False,
                1,
                id="same-selection-tag-move",
            ),
            pytest.param(
                None,
                _DIGEST,
                {
                    _DIGEST: {"Id": _DIGEST, **_provenance("f" * 64)},
                    "PROJECT": {"Id": _OTHER_DIGEST, **_provenance("e" * 64)},
                },
                True,
                0,
                id="logically-different",
            ),
            # 7b576678a: an external image rebuilt on the same labels is another image.
            pytest.param(
                "custom-sandbox",
                _DIGEST,
                {_DIGEST: {"Id": _DIGEST}, "custom-sandbox": {"Id": _OTHER_DIGEST}},
                True,
                0,
                id="rebuilt-external",
            ),
        ],
    )
    def test_drift_warning(
        self,
        workspace: Path,
        started: FakeDocker,
        caplog: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
        configured: str | None,
        issued: str | None,
        images: dict[str, dict],
        warns: bool,
        moved: int,
    ) -> None:
        project = project_image.project_image_name(workspace)
        if configured is not None:
            _configure_image(monkeypatch, workspace, configured)
        spec_image = issued or project
        stored = {project if k == "PROJECT" else k: v for k, v in images.items()}
        started.images = {spec_image: {"Id": _DIGEST}, **stored}
        _write_spec(workspace, _spec(image=spec_image))

        with caplog.at_level("DEBUG", logger=sandbox_up.logger.name):
            sandbox_up.prepare_up_request(workspace)

        expected = configured or project
        message = f"!= [sandbox].image '{expected}'"
        warnings = [r for r in caplog.records if r.levelname == "WARNING"]
        assert [message in r.getMessage() for r in warnings] == [True] * warns
        if warns:
            assert "`booley session " in caplog.text
            assert "VS Code" not in caplog.text
        notes = [r for r in caplog.records if "equivalent Sandbox Image" in r.getMessage()]
        assert [r.levelname for r in notes] == ["DEBUG"] * moved


_CURRENT_BUILD_LABELS = {
    "org.opencontainers.image.version": "1.0",
    "org.opencontainers.image.revision": "abc123",
    "io.booley.wheel.source-fingerprint": "current",
}
_STALE_BUILD_LABELS = {
    "org.opencontainers.image.version": "1.0",
    "org.opencontainers.image.revision": "def456",
    "io.booley.wheel.source-fingerprint": "stale",
}
_STALE_REMEDY = "run `booley session refresh` on the host"


class TestStaleBooleyBakeWarning:
    """Unified Sandbox startup staleness warnings: spec-image drift and stale
    Booley code merge into at most one WARNING with one remedy, while equivalent
    same-source rebuilds and unlabeled images stay silent."""

    @pytest.mark.parametrize(
        ("issued_fp", "project_fp", "labels", "drift_warns", "bake_warns", "moved"),
        [
            pytest.param(None, None, _STALE_BUILD_LABELS, False, True, 0, id="mismatch"),
            pytest.param(None, None, _CURRENT_BUILD_LABELS, False, False, 0, id="match"),
            pytest.param(None, None, {}, False, False, 0, id="unknown-identity"),
            pytest.param(
                "f" * 64,
                "f" * 64,
                _CURRENT_BUILD_LABELS,
                False,
                False,
                1,
                id="same-selection-current-code",
            ),
            pytest.param(
                "f" * 64,
                "e" * 64,
                _CURRENT_BUILD_LABELS,
                True,
                False,
                0,
                id="spec-image-drift-only",
            ),
            pytest.param(
                "f" * 64,
                "f" * 64,
                _STALE_BUILD_LABELS,
                False,
                True,
                1,
                id="same-selection-stale-code",
            ),
            pytest.param("f" * 64, "e" * 64, _STALE_BUILD_LABELS, True, True, 0, id="both-stale"),
        ],
    )
    def test_warns_only_when_the_issued_image_proves_drift(
        self,
        workspace: Path,
        started: FakeDocker,
        caplog: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
        issued_fp: str | None,
        project_fp: str | None,
        labels: dict[str, str],
        drift_warns: bool,
        bake_warns: bool,
        moved: int,
    ) -> None:
        monkeypatch.setattr(  # boundary: host installation build identity
            image_identity,
            "current_host_build_identity",
            lambda: image_identity.BooleyBuildIdentity("1.0", "abc123", None, "current"),
        )
        project = project_image.project_image_name(workspace)
        if issued_fp is not None and project_fp is not None:
            _write_spec(workspace, _spec(image=_DIGEST))
            started.images = {
                _DIGEST: {"Id": _DIGEST, "Labels": {**_provenance(issued_fp)["Labels"], **labels}},
                project: {"Id": _OTHER_DIGEST, **_provenance(project_fp)},
            }
        else:
            started.images[project] = {"Id": _DIGEST, "Labels": labels}

        with caplog.at_level("DEBUG", logger=sandbox_up.logger.name):
            sandbox_up.prepare_up_request(workspace)

        warnings = [r for r in caplog.records if r.levelname == "WARNING"]
        assert len(warnings) == int(drift_warns or bake_warns)
        if warnings:
            message = warnings[0].getMessage()
            assert (f"!= [sandbox].image '{project}'" in message) is drift_warns
            assert ("[sandbox].image" in message) is drift_warns
            assert ("stale Booley code" in message) is bake_warns
            if bake_warns:
                assert "revision abc123 -> def456" in message
                assert "wheel_source_fingerprint current -> stale" in message
            assert message.count(_STALE_REMEDY) == 1
        notes = [r for r in caplog.records if "equivalent Sandbox Image" in r.getMessage()]
        assert [r.levelname for r in notes] == ["DEBUG"] * moved

    def test_no_staleness_warning_when_preflight_refuses_startup(
        self, workspace: Path, started: FakeDocker, caplog: pytest.LogCaptureFixture
    ) -> None:
        project = project_image.project_image_name(workspace)
        _write_spec(workspace, _spec(image=_DIGEST))
        started.images = {
            _DIGEST: {"Id": _DIGEST, **_provenance("f" * 64)},
            project: {"Id": _OTHER_DIGEST, **_provenance("e" * 64)},
        }
        started.networks = {}

        with (
            caplog.at_level("WARNING", logger=sandbox_up.logger.name),
            pytest.raises(sr.SessionError, match="booley init"),
        ):
            sandbox_up.prepare_up_request(workspace)

        assert [r for r in caplog.records if r.levelname == "WARNING"] == []


_RELAY_SLOT_WIDTH = 16
_RELAY_SLOTS = 300


class TestT3CodeRelay:
    @pytest.fixture
    def relay_ports(self) -> Iterator[range]:
        """Claim a port range of this test's own: concurrent test processes share the host.

        The product range is 100 ports from 3780 that every test process would prefer first, so
        one test's relay (or its "nothing listens here" probe) would answer another's. A slot's
        lock port is held for the test, which makes its range exclusive among test processes.
        """
        start = os.getpid() % _RELAY_SLOTS
        for offset in range(_RELAY_SLOTS):
            slot = (start + offset) % _RELAY_SLOTS
            lock = socket.socket()
            try:
                lock.bind(("127.0.0.1", 25000 + slot))
            except OSError:
                lock.close()
                continue
            break
        else:  # pragma: no cover - every slot is held by another test process
            pytest.fail("no free relay port slot")
        with lock:
            yield range(20000 + slot * _RELAY_SLOT_WIDTH, 20000 + (slot + 1) * _RELAY_SLOT_WIDTH)

    @staticmethod
    def relay_module(monkeypatch: pytest.MonkeyPatch, ports: range):
        """The relay module, pointed at *ports* instead of the product range."""
        from booley.runtime.session import t3_relay

        monkeypatch.setattr(t3_relay, "PORTS", ports)
        return t3_relay

    @pytest.fixture
    def relay_cli(
        self,
        started: FakeDocker,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        relay_ports: range,
    ):
        """Run `booley session up` and `down` on the Docker fake; stop every relay at teardown."""
        from booley.harness import booley as cli
        from booley.harness import doctor_deep

        isolate_session_cli(monkeypatch, tmp_path)
        # Doctor, its due check and upgrade advice need a real image and host state that the
        # Docker fake lacks, and they are not what these tests observe.
        monkeypatch.setattr(health, "due_reason", lambda _root: None)
        monkeypatch.setattr(cli, "_report_upgrade_before_session", lambda _root: None)
        monkeypatch.setattr(
            doctor_deep,
            "observe_deep_status",
            lambda *_a, **_k: SimpleNamespace(render=lambda: ""),
        )
        # `session down` warns of Standalone Jobs.
        started.answer("exec", "TERM=dumb", "python3", stdout=_NO_JOBS)
        roots: dict[Path, None] = {}
        for port in relay_ports:  # a pairing request gets a link on the relay port it names
            self.answer_pairing(started, port, (0, self.pairing_reply(port, "t"), ""))

        def run(command: list[str], root: Path) -> tuple[str, str]:
            self.relay_module(monkeypatch, relay_ports)
            roots[root] = None
            assert run_cli(monkeypatch, ["-C", str(root), "session", *command]) == 0
            captured = capsys.readouterr()
            return captured.out, captured.err

        def up(root: Path) -> tuple[int, str]:
            out, err = run(["up"], root)
            assert "localhost" not in out
            match = re.search(r"T3 Code relay: 127\.0\.0\.1:(\d+)", out)
            assert match, f"no T3 Code relay address in: {out}"
            return int(match[1]), err

        yield SimpleNamespace(up=up, run=run, down=lambda root: run(["down"], root)[0])
        for root in roots:
            run(["down"], root)

    @staticmethod
    def pairing_reply(port: int, token: str) -> str:
        return json.dumps({"pairUrl": f"http://127.0.0.1:{port}/pair#token={token}"})

    @staticmethod
    def answer_pairing(fake: FakeDocker, port: int, *replies: tuple[int, str, str]) -> None:
        """Answer the in-Sandbox pairing for the relay on *port* with *replies* in turn."""
        fake.answer_in_turn("booley.harness.incontainer_t3", "pair", str(port), answers=replies)

    linux_only = pytest.mark.skipif(
        sys.platform != "linux", reason="the relay splices into this host; 127.0.0.2 is Linux"
    )

    @linux_only
    def test_session_up_relays_host_loopback_into_the_sandbox_until_down(
        self, workspace: Path, relay_cli: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def connect(host: str, port: int) -> socket.socket:
            return socket.create_connection((host, port), timeout=hang_guard_s())

        from booley.runtime.session import t3_relay

        with echo_listener() as echo:
            monkeypatch.setattr(
                t3_relay, "T3_PORT", echo.port
            )  # boundary: a host test cannot bind the Sandbox's port 3773
            port, _ = relay_cli.up(workspace)
            with connect("127.0.0.1", port) as client:
                client.sendall(b"ping")
                client.shutdown(socket.SHUT_WR)
                assert b"".join(iter(lambda: client.recv(64), b"")) == b"ping"
            with pytest.raises(
                OSError
            ):  # a wildcard bind would accept this other loopback address
                connect("127.0.0.2", port)
            down = relay_cli.down(workspace)

        assert "stopped the T3 Code relay" in down
        with pytest.raises(OSError):
            connect("127.0.0.1", port)

    @linux_only
    def test_a_client_reset_ends_the_connection_into_the_sandbox(
        self, workspace: Path, relay_cli: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from booley.runtime.session import t3_relay

        with echo_listener() as echo:
            monkeypatch.setattr(
                t3_relay, "T3_PORT", echo.port
            )  # boundary: a host test cannot bind the Sandbox's port 3773
            port, _ = relay_cli.up(workspace)
            with socket.create_connection(("127.0.0.1", port), timeout=hang_guard_s()) as client:
                client.sendall(b"ping")
                assert client.recv(64) == b"ping"
                # Closing with a zero linger time sends a reset, not a graceful close.
                client.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))

            assert echo.closed.wait(hang_guard_s())

    def test_the_relay_never_imports_from_its_working_directory(
        self, workspace: Path, tmp_path: Path, relay_ports: range, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        t3_relay = self.relay_module(monkeypatch, relay_ports)
        shadow, marker = tmp_path / "shadow", tmp_path / "ran"
        shadow.mkdir()
        (shadow / "booley.py").write_bytes(f"open({str(marker)!r}, 'w').close()\n".encode())
        monkeypatch.chdir(shadow)
        try:
            t3_relay.start(workspace, "one")
        finally:
            t3_relay.stop(workspace)

        assert not marker.exists()

    def test_relay_starts_cleanly_under_pythonwarnings_error(
        self, workspace: Path, relay_ports: range, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Importing booley.runtime.session must not pre-load t3_relay before runpy runs it."""
        probe = subprocess.run(
            [
                sys.executable,
                "-P",
                "-W",
                "error",
                "-c",
                "import sys, booley.runtime.session; "
                "assert 'booley.runtime.session.t3_relay' not in sys.modules",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert probe.returncode == 0, probe.stderr

        t3_relay = self.relay_module(monkeypatch, relay_ports)
        monkeypatch.setenv("PYTHONWARNINGS", "error")
        try:
            started = t3_relay.start(workspace, "one")
            assert started.port in relay_ports
        finally:
            t3_relay.stop(workspace)

    def test_start_reuses_a_running_relay_and_replaces_one_for_another_container(
        self, workspace: Path, relay_ports: range, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        t3_relay = self.relay_module(monkeypatch, relay_ports)

        def record() -> dict[str, object]:
            document = t3_relay.relay_store().read(str(workspace.resolve()))
            assert document is not None
            return document

        first = t3_relay.start(workspace, "one")
        try:
            one = record()
            assert t3_relay.start(workspace, "one") == first
            assert record() == one
            # The old relay holds the port until it ends, so the same port is a new relay.
            assert t3_relay.start(workspace, "two") == first
            assert record()["container"] == "two"
            assert record()["process"] != one["process"]
        finally:
            assert t3_relay.stop(workspace)

    @pytest.mark.parametrize(
        ("changes", "problem"),
        [
            ({"port": 80}, "port 80 is outside"),
            ({"process": {"pid": 1}}, "not a process identity"),
            ({"schema_version": 2}, "schema_version must be 1"),
        ],
    )
    def test_session_up_refuses_an_invalid_relay_record(
        self,
        workspace: Path,
        relay_cli: SimpleNamespace,
        relay_ports: range,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        changes: dict[str, object],
        problem: str,
    ) -> None:
        t3_relay = self.relay_module(monkeypatch, relay_ports)
        root = str(workspace.resolve())
        record = {
            "schema_version": 1,
            "project_root": root,
            "port": t3_relay.PORTS[0],
            "container": "c",
            "process": None,
        }
        t3_relay.relay_store().write(root, json.dumps({**record, **changes}))

        assert run_cli(monkeypatch, ["-C", root, "session", "up"]) == 2

        assert problem in capsys.readouterr().err
        t3_relay.relay_store().path(root).unlink()

    def test_relay_port_is_per_project_stable_and_moves_off_a_held_port(
        self,
        workspace: Path,
        tmp_path: Path,
        started: FakeDocker,
        relay_cli: SimpleNamespace,
        relay_ports: range,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        other = tmp_path / "other"
        other.mkdir()
        _issue_on(started, other, monkeypatch)
        (other / ".booley" / "booley.toml").write_text('[project]\nname = "other"\n', newline="\n")

        first, _ = relay_cli.up(workspace)
        second, _ = relay_cli.up(other)
        relay_cli.down(other)  # stopped, its root still there: its record keeps its port
        relay_cli.down(workspace)
        again, notice = relay_cli.up(workspace)
        relay_cli.down(workspace)
        with socket.socket() as holder:
            with suppress(OSError):  # already held by another process is as good
                holder.bind(("127.0.0.1", first))
                holder.listen()
            moved, warning = relay_cli.up(workspace)

        assert {first, second, moved} <= set(relay_ports)
        assert first != second
        assert (again, notice) == (first, "")
        assert moved not in {first, second}
        assert f"127.0.0.1:{first} is held" in warning
        assert "must pair again" in warning
        assert relay_cli.up(other) == (second, "")

    def record_port(self, root: Path, port: int) -> None:
        """Record *port* for the Project at *root*, as an earlier `session up` and `down` did."""
        from booley.runtime.session import t3_relay

        document = {
            "schema_version": 1,
            "project_root": str(root.resolve()),
            "port": port,
            "container": "c",
            "process": None,
        }
        t3_relay.relay_store().write(str(root.resolve()), json.dumps(document))

    @pytest.mark.parametrize("gone", ["missing-root", "no-project-file", "root-is-file"])
    def test_session_up_drops_relay_records_of_projects_that_are_gone(
        self,
        workspace: Path,
        tmp_path: Path,
        relay_cli: SimpleNamespace,
        relay_ports: range,
        monkeypatch: pytest.MonkeyPatch,
        gone: str,
    ) -> None:
        t3_relay = self.relay_module(monkeypatch, relay_ports)
        roots = [tmp_path / "gone-a", tmp_path / "gone-b"]
        for root in roots:
            if gone == "no-project-file":
                (root / ".booley" / "logs").mkdir(parents=True)
                (root / ".booley" / "logs" / "run.log").write_bytes(b"left over\n")
            elif gone == "root-is-file":
                root.write_bytes(b"")
        for root, port in zip(roots, relay_ports, strict=False):
            self.record_port(root, port)

        assert relay_cli.up(workspace) == (relay_ports[0], "")

        assert not any(t3_relay.relay_store().path(str(root.resolve())).exists() for root in roots)

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX permissions")
    @pytest.mark.skipif(
        sys.platform != "win32" and os.geteuid() == 0, reason="root ignores permissions"
    )
    def test_session_up_keeps_the_relay_record_of_an_unreadable_root(
        self,
        workspace: Path,
        tmp_path: Path,
        relay_cli: SimpleNamespace,
        relay_ports: range,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        t3_relay = self.relay_module(monkeypatch, relay_ports)
        locked = tmp_path / "locked"
        (locked / "project" / ".booley").mkdir(parents=True)
        self.record_port(locked / "project", relay_ports[0])
        locked.chmod(0)
        try:
            port, _ = relay_cli.up(workspace)
        finally:
            locked.chmod(0o700)

        assert port != relay_ports[0]
        assert t3_relay.relay_store().path(str((locked / "project").resolve())).exists()

    def test_session_up_keeps_the_relay_record_of_a_running_relay_whose_root_is_gone(
        self,
        workspace: Path,
        tmp_path: Path,
        relay_cli: SimpleNamespace,
        relay_ports: range,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        t3_relay = self.relay_module(monkeypatch, relay_ports)
        gone = tmp_path / "gone"
        gone.mkdir()
        t3_relay.start(gone, "c")
        key = str(gone.resolve())
        gone.rmdir()
        try:
            relay_cli.up(workspace)
            record = t3_relay.relay_store().read(key)
        finally:
            assert t3_relay.stop(gone)

        assert record is not None
        assert record["process"] is not None

    def test_session_up_drops_the_relay_record_whose_process_has_exited(
        self,
        workspace: Path,
        tmp_path: Path,
        relay_cli: SimpleNamespace,
        relay_ports: range,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from booley.core.process_identity import ProcessIdentity

        t3_relay = self.relay_module(monkeypatch, relay_ports)
        gone = tmp_path / "gone"
        gone.mkdir()
        t3_relay.start(gone, "c")
        key = str(gone.resolve())
        document = t3_relay.relay_store().read(key)
        assert document is not None
        identity = ProcessIdentity.from_payload(document["process"])
        assert identity is not None
        t3_relay._terminate(identity.pid)  # the relay dies; its record still names it

        assert relay_cli.up(workspace) == (relay_ports[0], "")

        assert not t3_relay.relay_store().path(key).exists()

    def test_session_up_keeps_the_relay_record_of_a_project_with_an_external_booley_dir(
        self,
        workspace: Path,
        tmp_path: Path,
        relay_cli: SimpleNamespace,
        relay_ports: range,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        t3_relay = self.relay_module(monkeypatch, relay_ports)
        external = tmp_path / "external"
        external.mkdir()
        (external / "booley.toml").write_text('[project]\nname = "ext"\n', newline="\n")
        stopped = tmp_path / "stopped"
        stopped.mkdir()
        with monkeypatch.context() as scoped:
            scoped.setenv("BOOLEY_DIR", str(external))
            kept = t3_relay.start(stopped, "c").port
            t3_relay.stop(stopped)

        port, _ = relay_cli.up(workspace)

        assert port != kept
        assert t3_relay.relay_store().path(str(stopped.resolve())).exists()

    def test_a_held_recorded_port_moves_to_the_next_port_up_not_the_first_free_one(
        self, workspace: Path, relay_cli: SimpleNamespace, relay_ports: range
    ) -> None:
        recorded = relay_ports[10]
        self.record_port(workspace, recorded)
        assert relay_cli.up(workspace) == (recorded, "")
        relay_cli.down(workspace)

        with socket.socket() as holder:
            with suppress(OSError):  # already held by another process is as good
                holder.bind(("127.0.0.1", recorded))
                holder.listen()
            moved, warning = relay_cli.up(workspace)

        assert moved > recorded
        assert f"127.0.0.1:{recorded} is held" in warning

    def test_a_free_recorded_port_stays_when_another_project_recorded_it_too(
        self,
        workspace: Path,
        tmp_path: Path,
        started: FakeDocker,
        relay_cli: SimpleNamespace,
        relay_ports: range,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        other = tmp_path / "other"
        other.mkdir()
        _issue_on(started, other, monkeypatch)
        recorded = relay_ports[10]
        self.record_port(other, recorded)
        self.record_port(workspace, recorded)

        assert relay_cli.up(workspace) == (recorded, "")

    def test_session_up_fails_when_the_range_has_no_free_port(
        self,
        workspace: Path,
        relay_cli: SimpleNamespace,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        from booley.runtime.session import t3_relay

        with socket.socket() as holder:
            holder.bind(("127.0.0.1", 0))
            holder.listen()
            port = holder.getsockname()[1]
            # The real range is 100 ports on a shared host: a one-port range stands in for it.
            monkeypatch.setattr(t3_relay, "PORTS", range(port, port + 1))

            assert run_cli(monkeypatch, ["-C", str(workspace), "session", "up"]) == 2

        assert f"no free port in 127.0.0.1:{port}-{port}" in capsys.readouterr().err

    @linux_only
    def test_pairing_links_ui_state_and_no_ui(
        self,
        workspace: Path,
        tmp_path: Path,
        started: FakeDocker,
        relay_cli: SimpleNamespace,
        relay_ports: range,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        from booley.runtime.session import session_admission

        caplog.set_level(logging.DEBUG)
        monkeypatch.setattr(
            session_admission, "running_project_sandboxes", real_running_project_sandboxes
        )
        started.after_run = _record(_sandbox_state(workspace))
        started.answer_in_turn(
            "booley.harness.incontainer_t3 state",
            answers=[(0, "off off\n", ""), (0, "running running\n", ""), (0, "running off\n", "")],
        )
        for port in relay_ports:
            links = [self.pairing_reply(port, f"{TOKEN}-{number}") for number in (1, 2)]
            self.answer_pairing(started, port, *((0, link, "") for link in links))

        no_ui, _ = relay_cli.run(["up", "--no-ui"], workspace)
        hooks = [call for call in started.calls if call[0] == "exec" and "-lc" in call]
        off, _ = relay_cli.run(["status"], workspace)
        up, _ = relay_cli.run(["up"], workspace)
        pair, _ = relay_cli.run(["pair"], workspace)
        status, _ = relay_cli.run(["status"], workspace)

        assert "pair#token" not in no_ui
        assert "T3 Code thread" in up and "T3 Code thread" not in no_ui
        assert "booley session enter" in no_ui
        assert any(call[1:3] == ["-e", "BOOLEY_NO_UI=1"] for call in hooks)
        assert off == "running\nUI: off\nDashboard: off\n"
        (port,) = re.findall(r"T3 Code relay: 127\.0\.0\.1:(\d+)", up)
        base = f"http://127.0.0.1:{port}"
        assert f"{base}/pair#token={TOKEN}-1" in up
        assert f"{base}/pair#token={TOKEN}-2" in pair
        ui = f"T3 Code: running\nT3 Code relay: 127.0.0.1:{port}\nDashboard: "
        assert status.endswith(f"{ui}running\n")
        # The fake's own folder holds the reply rules, which carry the token by construction.
        files = (
            f.read_text(errors="replace")
            for f in tmp_path.rglob("*")
            if f.is_file() and not f.is_relative_to(started.path.parent)
        )
        assert TOKEN not in "".join([caplog.text, *files])
        dead, _ = relay_cli.run(["status"], workspace)
        assert dead.endswith(f"{ui}not answering on 127.0.0.1:8090\n")

    @linux_only
    @pytest.mark.parametrize("running", [True, False], ids=["running", "stopped"])
    def test_session_up_refuses_a_devcontainers_container_until_removed(
        self,
        workspace: Path,
        started: FakeDocker,
        relay_cli: SimpleNamespace,
        relay_ports: range,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        running: bool,
    ) -> None:
        from booley.runtime.session import session_admission

        monkeypatch.setattr(
            session_admission, "running_project_sandboxes", real_running_project_sandboxes
        )
        if _REAL_DEVCONTAINERS_CONTAINERS is not None:
            monkeypatch.setattr(
                session_admission, "devcontainers_containers", _REAL_DEVCONTAINERS_CONTAINERS
            )
        started.containers["editor"] = _record(
            _sandbox_state(workspace, vscode=True, name="editor", running=running)
        )
        started.after_run = _record(_sandbox_state(workspace))

        relay = self.relay_module(monkeypatch, relay_ports)
        try:
            assert run_cli(monkeypatch, ["-C", str(workspace), "session", "up"]) == 2
        finally:
            relay.stop(workspace)
        err = capsys.readouterr().err
        assert "'editor'" in err
        assert "`docker stop editor`" in err
        assert "`docker rm editor`" in err
        assert "booley session up" in err
        assert "VS Code" not in err
        assert _changes(started) == []
        assert "editor" in started.containers

        started.containers.pop("editor")
        out, _ = relay_cli.run(["up"], workspace)
        assert "T3 Code relay: 127.0.0.1:" in out
        assert "T3 Code thread" in out

    @linux_only
    def test_a_foreign_listener_on_the_t3_code_port_gets_no_pairing_link(
        self,
        workspace: Path,
        started: FakeDocker,
        relay_cli: SimpleNamespace,
        relay_ports: range,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from booley.runtime.session import session_admission

        monkeypatch.setattr(
            session_admission, "running_project_sandboxes", real_running_project_sandboxes
        )
        started.after_run = _record(_sandbox_state(workspace))
        started.answer("booley.harness.incontainer_t3 state", stdout="port-taken running\n")
        for port in relay_ports:
            self.answer_pairing(started, port, (1, "port-taken\n", ""))

        up, warned = relay_cli.run(["up"], workspace)
        status, _ = relay_cli.run(["status"], workspace)

        held = "127.0.0.1:3773 in the Sandbox is held by another process"
        assert "pair#token" not in up and held in warned
        assert f"T3 Code: off ({held}" in status
        with pytest.raises(sr.SessionError, match=held):
            sr.pairing_link(workspace)

    def test_session_up_warns_and_succeeds_when_the_pairing_link_fails(
        self, workspace: Path, started: FakeDocker, relay_cli: SimpleNamespace, relay_ports: range
    ) -> None:
        for port in relay_ports:
            self.answer_pairing(started, port, (1, TOKEN, ""))

        _, err = relay_cli.up(workspace)

        assert "no T3 Code pairing link: t3 auth pairing create failed (exit 1)" in err
        assert TOKEN not in err

    def test_status_and_pair_report_an_unobservable_relay(
        self, workspace: Path, attached: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from booley.runtime.session import t3_relay

        _running_headless(attached.docker, workspace)
        attached.docker.answer("booley.harness.incontainer_t3 state", stdout="running running\n")
        _record_relay(workspace, monkeypatch, "UNKNOWN")

        status = "T3 Code: running\nT3 Code relay: unknown\nDashboard: running"
        assert sr.ui_status(workspace) == status
        with pytest.raises(t3_relay.T3RelayError, match="cannot tell whether"):
            sr.pairing_link(workspace)


@pytest.mark.parametrize(
    ("reply", "problem"),
    [
        (subprocess.CompletedProcess([], 1, TOKEN, TOKEN), r"failed \(exit 1\)"),
        (subprocess.CompletedProcess([], 0, f"not json {TOKEN}", ""), "is not a link"),
        (
            subprocess.CompletedProcess(
                [], 0, json.dumps({"pairUrl": f"http://localhost:3780/pair#token={TOKEN}"}), ""
            ),
            "is not a link",
        ),
        (subprocess.TimeoutExpired("docker", 1), r"no pairing link in \d+ seconds"),
    ],
    ids=["exit", "not-json", "localhost", "timeout"],
)
def test_a_bad_pairing_reply_is_refused_without_its_token(
    reply: subprocess.CompletedProcess[str] | Exception,
    problem: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def answer(*_args: object, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        if isinstance(reply, Exception):
            raise reply
        return reply

    caplog.set_level(logging.DEBUG)
    # No program can show the Docker CLI's 60 s timeout in time.
    monkeypatch.setattr(
        _session_ops, "run_captured_bounded", answer
    )  # boundary: runs the Docker CLI

    with pytest.raises(sr.SessionError, match=problem) as refused:
        sr.create_pairing_link("c", 3780)

    assert TOKEN not in f"{refused.value}{caplog.text}"


@pytest.mark.parametrize("argv", [[], ["unknown"], ["pair"], ["pair", "not-a-port"]])
def test_the_in_sandbox_t3_entry_refuses_a_bad_verb_or_port(argv: list[str]) -> None:
    from booley.harness import incontainer_t3

    with pytest.raises(SystemExit) as refused:
        incontainer_t3.main(argv)

    assert refused.value.code == 2


@pytest.mark.parametrize(
    ("sandbox", "problem"), [(None, "no running Sandbox"), ("headless", "the UI is off")]
)
def test_pair_is_refused_without_a_headless_sandbox_and_relay(
    workspace: Path, attached: SimpleNamespace, sandbox: str | None, problem: str
) -> None:
    if sandbox is not None:
        name = sr.session_container_name(workspace)
        _place(attached.docker, name, _sandbox_state(workspace, name=name))

    with pytest.raises(sr.SessionError, match=problem):
        sr.pairing_link(workspace)


def _record_relay(workspace: Path, monkeypatch: pytest.MonkeyPatch, process: str) -> None:
    """Record a relay into the canonical Sandbox whose process is observed as *process*."""
    from booley.core.process_identity import ProcessIdentity
    from booley.runtime.pid import ProcessState, capture_process_identity
    from booley.runtime.session import t3_relay

    identity = capture_process_identity(os.getpid())
    assert isinstance(identity, ProcessIdentity)
    root = str(workspace.resolve())
    record = {"schema_version": 1, "project_root": root, "port": 3780}
    record.update(container=sr.session_container_name(workspace), process=identity.to_payload())
    t3_relay.relay_store().write(root, json.dumps(record))
    state = SimpleNamespace(state=ProcessState[process])
    # The process observation is the boundary: no test starts a relay process.
    monkeypatch.setattr(t3_relay, "observe_process", lambda _identity: state)


def _ui_findings(workspace: Path) -> list[tuple[str, str, str]]:
    from booley.runtime.session import t3_inspection

    report = t3_inspection.inspect_ui(workspace)
    return [(str(f.severity), f.message, f.fix) for f in report.findings]


def _t3_not_applicable(reason: str) -> list[tuple[str, str, str]]:
    return [
        ("skip", f"T3 Code {check} check not applicable - {reason}", "")
        for check in ("server", "relay")
    ]


_SERVER_OK = ("pass", "T3 Code answers on 127.0.0.1:3773 in the Sandbox", "")
_SERVER_OFF = (
    "fail",
    "T3 Code does not answer on 127.0.0.1:3773 in the Sandbox",
    "run `booley session up`, which starts T3 Code",
)
_SERVER_UNKNOWN = (
    "fail",
    "Doctor cannot tell whether T3 Code answers in the Sandbox",
    "run `booley session up`, then rerun `booley doctor`",
)
_SERVER_TAKEN = (
    "fail",
    "127.0.0.1:3773 in the Sandbox is held by another process, so T3 Code is off",
    "stop that process, then run `booley session up`",
)
_RELAY_OK = ("pass", "T3 Code relay runs on 127.0.0.1:3780", "")
_RELAY_DOWN = (
    "fail",
    "the T3 Code relay is not running for this Sandbox",
    "run `booley session up`, which starts the relay",
)
_RELAY_UNOBSERVABLE = (
    "fail",
    f"cannot tell whether the T3 Code relay (process {os.getpid()}) still runs; "
    "run `booley session up` again",
    "rerun `booley doctor` after the repair the message names",
)
_RELAY_UNJUDGED = (
    "skip",
    "T3 Code relay check skipped - no relay is recorded and Doctor cannot tell whether "
    "T3 Code runs",
    "",
)


def _dashboard_not_applicable(reason: str) -> tuple[str, str, str]:
    return ("skip", f"Dashboard check not applicable - {reason}", "")


_NO_UI = "the UI is off (booley session up --no-ui)"
_UI_OFF = [*_t3_not_applicable(_NO_UI), _dashboard_not_applicable(_NO_UI)]
_STOPPED = "the Sandbox is not running"
_DASH_OK = ("pass", "Dashboard answers on 127.0.0.1:8090 in the Sandbox", "")
_DASH_DOWN = ("fail", "Dashboard does not answer on 127.0.0.1:8090 in the Sandbox")
_DASH_OFF = (*_DASH_DOWN, "run `booley session up`, which starts the Dashboard")
_DASH_UNKNOWN = (
    "fail",
    "Doctor cannot tell whether the Dashboard answers in the Sandbox",
    "run `booley session up`, then rerun `booley doctor`",
)


@pytest.mark.parametrize(
    ("sandbox", "reply", "relay", "expected"),
    [
        pytest.param(
            "headless",
            "running running",
            "RUNNING",
            [_SERVER_OK, _RELAY_OK, _DASH_OK],
            id="healthy",
        ),
        pytest.param(
            "headless",
            "off running",
            "RUNNING",
            [_SERVER_OFF, _RELAY_OK, _DASH_OK],
            id="server-off",
        ),
        pytest.param(
            "headless",
            "running running",
            "DEAD",
            [_SERVER_OK, _RELAY_DOWN, _DASH_OK],
            id="relay-died",
        ),
        pytest.param(
            "headless", "off running", "DEAD", [_SERVER_OFF, _RELAY_DOWN, _DASH_OK], id="both-died"
        ),
        pytest.param(
            "headless",
            "running running",
            "UNKNOWN",
            [_SERVER_OK, _RELAY_UNOBSERVABLE, _DASH_OK],
            id="relay-unobservable",
        ),
        pytest.param(
            "headless",
            "running running",
            None,
            [_SERVER_OK, _RELAY_DOWN, _DASH_OK],
            id="relay-unrecorded",
        ),
        pytest.param(
            "headless",
            "",
            None,
            [_SERVER_UNKNOWN, _RELAY_UNJUDGED, _DASH_UNKNOWN],
            id="server-unknown",
        ),
        pytest.param(
            "headless",
            "running off",
            "RUNNING",
            [_SERVER_OK, _RELAY_OK, _DASH_OFF],
            id="dashboard-off",
        ),
        pytest.param(
            "stopped",
            "off off",
            "RUNNING",
            [*_t3_not_applicable(_STOPPED), _dashboard_not_applicable(_STOPPED)],
            id="stopped",
        ),
        pytest.param("headless", "off off", None, _UI_OFF, id="no-ui"),
        pytest.param(
            "headless",
            "port-taken running",
            "RUNNING",
            [_SERVER_TAKEN, _RELAY_OK, _DASH_OK],
            id="port-taken",
        ),
        pytest.param("headless", "port-taken off", None, _UI_OFF, id="no-ui-port-taken"),
        pytest.param(
            "headless",
            "off running",
            None,
            [*_t3_not_applicable(_NO_UI), _DASH_OK],
            id="no-ui-hand-started",
        ),
    ],
)
def test_t3_code_ui_inspection(
    workspace: Path,
    attached: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    sandbox: str,
    reply: str,
    relay: str | None,
    expected: list[tuple[str, str, str]],
) -> None:
    name = sr.session_container_name(workspace)
    running = sandbox != "stopped"
    state = _sandbox_state(workspace, running=running, name=name)
    _place(attached.docker, name, state)
    attached.docker.answer(
        "booley.harness.incontainer_t3 state", code=0 if reply else 1, stdout=f"{reply}\n"
    )
    if relay is not None:
        _record_relay(workspace, monkeypatch, relay)

    assert _ui_findings(workspace) == expected


@pytest.mark.parametrize(
    ("foreign", "server", "dashboard"),
    [
        pytest.param(
            False,
            "T3 Code does not answer in the Sandbox; ",
            ("skip", "Dashboard does not answer in the Sandbox; "),
            id="off",
        ),
        pytest.param(
            True,
            "127.0.0.1:3773 in the Sandbox is held by",
            ("pass", "Dashboard answers on 127.0.0.1:8090 in the Sandbox"),
            id="port-taken",
        ),
    ],
)
def test_t3_code_inspection_in_the_sandbox_skips_an_unproven_server(
    monkeypatch: pytest.MonkeyPatch, foreign: bool, server: str, dashboard: tuple[str, str]
) -> None:
    from booley.runtime.session import t3_inspection

    serve_t3_code(monkeypatch, foreign=foreign).dashboard_running = foreign

    report = t3_inspection.inspect_ui_in_sandbox()

    first, last = report.findings[0], report.findings[-1]
    assert [str(f.severity) for f in report.findings] == ["skip", "skip", dashboard[0]]
    assert first.message.startswith(server)
    assert last.message.startswith(dashboard[1])


def test_status_shows_off_where_no_agent_cli_starts_the_dashboard(
    workspace: Path, attached: SimpleNamespace
) -> None:
    name = sr.session_container_name(workspace)
    _place(attached.docker, name, _sandbox_state(workspace, name=name))
    attached.docker.answer("booley.harness.incontainer_t3 state", stdout="off skipped\n")

    assert sr.ui_status(workspace) == "UI: off\nDashboard: off"


def test_t3_code_ui_inspection_skips_when_the_sandbox_cannot_be_listed(
    workspace: Path, attached: SimpleNamespace
) -> None:
    attached.docker.answer("ps", code=1, stderr="ps failed")

    ((severity, message, _fix),) = _ui_findings(workspace)

    assert severity == "skip"
    assert message.startswith("T3 Code server and relay checks could not run: ")


def test_no_ui_start_of_a_stopped_sandbox_leaves_no_ui_to_check(
    workspace: Path, attached: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    name = sr.session_container_name(workspace)
    _place(attached.docker, name, _sandbox_state(workspace, running=False))
    attached.docker.answer("booley.harness.incontainer_t3 state", stdout="off off\n")
    _record_relay(workspace, monkeypatch, "DEAD")

    assert sr.ensure(workspace, ui=False).started

    assert _ui_findings(workspace) == _UI_OFF


def test_no_ui_start_of_a_running_sandbox_keeps_its_relay_record(
    workspace: Path, attached: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    _running_headless(attached.docker, workspace)
    attached.docker.answer("booley.harness.incontainer_t3 state", stdout="off off\n")
    _record_relay(workspace, monkeypatch, "DEAD")

    assert not sr.ensure(workspace, ui=False).started

    assert _ui_findings(workspace) == [_SERVER_OFF, _RELAY_DOWN, _DASH_OFF]


def test_no_ui_start_fails_when_it_cannot_tell_whether_the_old_relay_runs(
    workspace: Path, attached: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    from booley.runtime.session import t3_relay

    name = sr.session_container_name(workspace)
    _place(attached.docker, name, _sandbox_state(workspace, running=False))
    _record_relay(workspace, monkeypatch, "UNKNOWN")

    with pytest.raises(t3_relay.T3RelayError, match="cannot tell whether"):
        sr.ensure(workspace, ui=False)


class TestDownAndStatus:
    @pytest.mark.parametrize("relay_exists", [False, True], ids=["nothing", "relay-only"])
    def test_down_without_a_sandbox_removes_only_the_relay(
        self, workspace: Path, fake_docker: FakeDocker, relay_exists: bool
    ) -> None:
        relay = _relay(workspace)
        if relay_exists:
            fake_docker.networks[relay.private_network] = {}
            _place(fake_docker, relay.relay_container, _relay_state(workspace))
        hook = Mock()

        assert sr.down(workspace, before_stop=hook) == sr.DownResult(relay=relay_exists)

        removed = [call for call in _changes(fake_docker) if call[:2] == ["container", "rm"]]
        expected = [["container", "rm", "-f", relay.relay_container]]
        assert removed == (expected if relay_exists else [])
        assert relay.private_network not in fake_docker.networks
        assert not any(call[0] in {"stop", "rm"} for call in fake_docker.calls)
        hook.assert_not_called()

    def test_down_refuses_before_any_mutation(
        self, workspace: Path, fake_docker: FakeDocker, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from booley.runtime.session import session_admission

        def found(*_args: object, **_kwargs: object) -> tuple[SimpleNamespace, ...]:
            raise session_admission.AdmissionError("identity disagrees")

        monkeypatch.setattr(session_admission, "running_project_sandboxes", found)
        _place(fake_docker, sr.session_container_name(workspace), _headless_state(workspace))
        hook = Mock()

        with pytest.raises(sr.SessionError, match="identity disagrees"):
            sr.down(workspace, before_stop=hook)

        assert fake_docker.calls == []
        hook.assert_not_called()

    @pytest.mark.parametrize("running", [True, False], ids=["running", "stopped-container"])
    def test_down_runs_before_stop_then_stops(
        self,
        workspace: Path,
        fake_docker: FakeDocker,
        monkeypatch: pytest.MonkeyPatch,
        running: bool,
    ) -> None:
        from booley.runtime.session import session_admission

        name = sr.session_container_name(workspace)
        _place(fake_docker, name, _headless_state(workspace, running=running))
        item = SimpleNamespace(container_id="c" * 64, name=name, running=True, vscode=False)
        found = (item,) if running else ()
        monkeypatch.setattr(
            session_admission, "running_project_sandboxes", lambda *_args, **_kwargs: found
        )
        hooked: list[tuple[object, int]] = []

        result = sr.down(
            workspace, before_stop=lambda sandbox: hooked.append((sandbox, len(fake_docker.calls)))
        )

        assert result.headless is True
        stopped = item.container_id if running else name
        ((sandbox, at),) = hooked
        assert sandbox == (item if running else None)
        assert fake_docker.calls[at:] == [["stop", stopped], ["rm", "-f", stopped]]

    @pytest.mark.parametrize("failure", ["stop", "rm"])
    def test_down_reports_headless_docker_failure(
        self, workspace: Path, fake_docker: FakeDocker, failure: str
    ) -> None:
        _place(fake_docker, sr.session_container_name(workspace), _headless_state(workspace))
        fake_docker.answer(failure, code=1, stderr=f"{failure} failed")

        message = "cannot remove" if failure == "rm" else "cannot stop"
        with pytest.raises(sr.SessionError, match=message):
            sr.down(workspace)

    @pytest.mark.parametrize(
        ("running", "expected"), [(None, "absent"), (False, "stopped"), (True, "running")]
    )
    def test_status_reports_each_state(
        self,
        workspace: Path,
        fake_docker: FakeDocker,
        monkeypatch: pytest.MonkeyPatch,
        running: bool | None,
        expected: str,
    ) -> None:
        if running is not None:
            state = _headless_state(workspace, running=running)
            _place(fake_docker, sr.session_container_name(workspace), state)

        assert sr.status(workspace) == expected


# ---------------------------------------------------------------------------
# conflicting_vscode_session()
# ---------------------------------------------------------------------------


class TestSessionsOnStaleImage:
    """F-9: `booley init` rebuilds the tag, but a container born from the old
    image keeps serving it — and the tag being unchanged is what hides that. The
    probe therefore compares resolved image IDs. It only gates an advisory
    warning, so it never raises: a missing image is silent, and a Docker failure
    resolving the image logs a warning and reports no stale sessions."""

    NEW_ID = "sha256:aaa"
    OLD_ID = "sha256:bbb"
    IMAGE = "i2c-booley-sandbox"

    @pytest.fixture
    def docker(self, fake_docker: FakeDocker) -> FakeDocker:
        fake_docker.images[self.IMAGE] = {"Id": self.NEW_ID}
        return fake_docker

    @staticmethod
    def _running(image: str, folder: Path | None = None) -> dict:
        labels = {"booley.role": "interactive"}
        if folder is not None:
            labels["devcontainer.local_folder"] = str(folder)
        return {"Image": image, "State": {"Running": True}, "Config": {"Labels": labels}}

    @pytest.mark.parametrize(
        ("container", "image", "stale"),
        [
            pytest.param("ours", OLD_ID, True, id="ours-on-old-image"),
            # The rebuild was a no-op (all layers cached): nothing to restart for.
            pytest.param("ours", NEW_ID, False, id="same-image-id"),
            pytest.param("other", OLD_ID, False, id="another-container"),
        ],
    )
    def test_reports_only_containers_on_a_superseded_image(
        self, workspace: Path, docker: FakeDocker, container: str, image: str, stale: bool
    ) -> None:
        name = sr.session_container_name(workspace) if container == "ours" else "goofy_ellis"
        _place(docker, name, self._running(image))

        assert sr.sessions_on_stale_image(workspace, self.IMAGE) == ([name] if stale else [])

    @pytest.mark.parametrize("case", ["none-running", "unbuilt-image", "vanished-container"])
    def test_silent_without_evidence(self, workspace: Path, docker: FakeDocker, case: str) -> None:
        ours = sr.session_container_name(workspace)
        if case != "none-running":
            _place(docker, ours, self._running(self.OLD_ID))
        if case == "unbuilt-image":
            docker.images = {}
        if case == "vanished-container":  # gone between `docker ps` and the inspect
            docker.answer("container inspect", ours, code=1, stderr="No such object")

        assert sr.sessions_on_stale_image(workspace, self.IMAGE) == []

    def test_docker_failure_warns_and_reports_no_stale_sessions(
        self, workspace: Path, docker: FakeDocker, caplog: pytest.LogCaptureFixture
    ) -> None:
        # The probe stays advisory, but says why it is blind.
        with docker.absent(), caplog.at_level("WARNING", logger=_session_ops.logger.name):
            assert sr.sessions_on_stale_image(workspace, self.IMAGE) == []
        warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
        assert len(warnings) == 1
        assert self.IMAGE in warnings[0]
        assert "cannot check running Sandboxes" in warnings[0]
        assert "docker" in warnings[0]

    def test_stale_headless_session_is_told_to_refresh(self, workspace: Path) -> None:
        advice = sr.stale_image_advice(workspace)

        assert "booley session refresh" in advice
        assert "session down" not in advice


def _running_headless(fake: FakeDocker, workspace: Path) -> None:
    _place(fake, sr.session_container_name(workspace), _sandbox_state(workspace))


class TestRunProjectCommand:
    COMMAND: ClassVar[list[str]] = ["claude", "setup-token"]

    @staticmethod
    def _attachments(attached: SimpleNamespace) -> list[tuple[str, list[str], dict]]:
        return [
            (container, command, kwargs) for _, container, command, kwargs in attached.commands
        ]

    def test_starts_headless_runtime_when_none_is_running(
        self, workspace: Path, attached: SimpleNamespace
    ) -> None:
        name = sr.session_container_name(workspace)
        attached.docker.after_run = _record(_sandbox_state(workspace))

        assert sr.run_project_command(workspace, self.COMMAND, tty=False) == 0

        assert [call[0] for call in attached.docker.calls if call[0] == "run"] == ["run"]
        ((container, command, kwargs),) = self._attachments(attached)
        assert (container, command, kwargs["tty"]) == (f"id-{name}", self.COMMAND, False)

    def test_recovers_interrupted_invalidation_before_selecting_runtime(
        self, workspace: Path, attached: SimpleNamespace
    ) -> None:
        issuance_invalidation.prepare(str(workspace.resolve()))

        with pytest.raises(sr.SessionError, match="recovered interrupted Sandbox host state"):
            sr.run_project_command(workspace, self.COMMAND)

        assert attached.commands == []
        assert not any(call[0] == "run" for call in attached.docker.calls)

    def test_parallel_enters_wait_then_execute_concurrently(
        self, workspace: Path, started: FakeDocker, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from booley.runtime import lifecycle_lock
        from booley.runtime.session import session_admission

        first_selecting, second_waiting = threading.Event(), threading.Event()
        execution_barrier = threading.Barrier(2)
        real_wait = lifecycle_lock.wait_for_file_lock

        def observed_wait(handle, *, timeout_s, on_wait=None) -> None:
            if first_selecting.is_set():
                second_waiting.set()
            real_wait(handle, timeout_s=timeout_s, on_wait=on_wait)

        monkeypatch.setattr(lifecycle_lock, "wait_for_file_lock", observed_wait)
        monkeypatch.setattr(
            session_admission, "running_project_sandboxes", real_running_project_sandboxes
        )
        commands = attach_commands(
            monkeypatch, before=lambda: execution_barrier.wait(timeout=hang_guard_s())
        )
        _running_headless(started, workspace)
        # Holds the first `enter` inside its Docker calls, under the lifecycle lock.
        started.pause_after("ps")

        with ThreadPoolExecutor(max_workers=2) as executor:
            first = executor.submit(sr.enter, workspace, ["bwave", "first"], tty=False)
            started.wait_until_paused()
            first_selecting.set()
            second = executor.submit(sr.enter, workspace, ["bwave", "second"], tty=False)
            assert second_waiting.wait(timeout=hang_guard_s())
            assert not second.done()
            started.resume()
            assert first.result(timeout=hang_guard_s()) == 0
            assert second.result(timeout=hang_guard_s()) == 0

        assert sorted(command[-1] for _, _, command, _ in commands) == ["first", "second"]

    def test_stale_running_runtime_blocks_headless_creation(
        self, workspace: Path, attached: SimpleNamespace
    ) -> None:
        stale = _sandbox_state(workspace)
        stale["Image"] = _OLD_IMAGE
        _place(attached.docker, sr.session_container_name(workspace), stale)

        with pytest.raises(sr.SessionError, match="does not match the current host issuance"):
            sr.run_project_command(workspace, self.COMMAND)

        assert not any(call[0] == "run" for call in attached.docker.calls)

    def test_multiple_running_runtimes_are_refused(
        self, workspace: Path, attached: SimpleNamespace
    ) -> None:
        _running_headless(attached.docker, workspace)
        _place(attached.docker, "other", _sandbox_state(workspace, name="other"))

        with pytest.raises(sr.SessionError, match="multiple running Sandboxes"):
            sr.run_project_command(workspace, self.COMMAND)

        assert not any(call[0] == "run" for call in attached.docker.calls)

    def test_attachment_failure_is_reported_as_session_error(
        self, workspace: Path, attached: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _running_headless(attached.docker, workspace)
        attach_commands(monkeypatch, error=OSError("docker disappeared"))

        with pytest.raises(sr.SessionError, match=r"could not attach.*docker disappeared"):
            sr.run_project_command(workspace, self.COMMAND)

    @pytest.mark.parametrize(
        ("command", "warns"),
        [
            pytest.param(["python3", "-m", "x", "--report-dir", "C:/Temp/rep"], True, id="path"),
            pytest.param(["--report-dir=C:\\Temp\\rep"], True, id="equals-form"),
            pytest.param(["python3", "--report-dir", "/tmp/rep-lint"], False, id="container-path"),
        ],
    )
    def test_mangled_arguments_warn_and_pass_verbatim(
        self,
        workspace: Path,
        attached: SimpleNamespace,
        caplog: pytest.LogCaptureFixture,
        command: list[str],
        warns: bool,
    ) -> None:
        _running_headless(attached.docker, workspace)

        assert sr.enter(workspace, command, tty=False) == 0

        # The warning is advisory: only the caller knows which arguments are paths.
        assert [attached_command for _, attached_command, _ in self._attachments(attached)] == [
            command
        ]
        assert ("Windows host paths" in caplog.text) is warns
        assert ("MSYS_NO_PATHCONV" in caplog.text) is warns


class TestSessionRefresh:
    def test_session_command_coordinator_fits_on_a_screen(self):
        import inspect

        from booley.harness import booley

        # Pins source structure, which #4359 owns; the public CLI cannot reach a line count.
        assert len(inspect.getsourcelines(booley._cmd_session)[0]) <= 50

    @pytest.fixture
    def cli_project(
        self,
        workspace: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        fake_docker: FakeDocker,
    ) -> FakeDocker:
        """A Project under isolated host state, and the Docker fake its commands reach."""
        (workspace / ".booley").mkdir()
        monkeypatch.delenv("BOOLEY_DIR", raising=False)
        isolate_session_cli(monkeypatch, tmp_path)
        # The Doctor-due check reads host health state that no session command can set up.
        monkeypatch.setattr(health, "due_reason", lambda _root: None)
        return fake_docker

    @pytest.mark.skipif(os.name != "posix", reason="POSIX mode validation")
    @pytest.mark.parametrize("command", ["up", "enter", "down", "status", "validate", "refresh"])
    def test_public_session_commands_report_unsafe_private_store(
        self,
        command: str,
        workspace: Path,
        tmp_path: Path,
        cli_project: FakeDocker,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        issuance_invalidation.prepare(str(workspace.resolve()))
        issuance_invalidation.cancel(str(workspace.resolve()))
        booley_config = tmp_path / "xdg-config" / "booley"
        booley_config.chmod(0o755)

        assert run_cli(monkeypatch, ["-C", str(workspace), "session", command]) == 2

        captured = capsys.readouterr()
        assert str(booley_config) in captured.err
        assert "0755" in captured.err
        assert f"chmod 700 {booley_config}" in captured.err
        assert "Traceback" not in captured.out
        assert "Traceback" not in captured.err
        assert cli_project.calls == []  # unsafe recovery must precede Docker mutation

    def test_refresh_configures_progress_before_reconciling_image(
        self, workspace: Path, cli_project: FakeDocker, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from booley.harness import session_refresh
        from booley.harness.setup import common as setup_common
        from booley.runtime.session.session_refresh import RefreshResult

        result = RefreshResult(
            RefreshImage("sha256:fresh", None, None, False), "replaced", "old", "new"
        )
        events: list[str] = []
        # Only call order is pinned: the real refresh needs a Docker image rebuild, and the
        # progress configuration has no public effect to observe before it runs.
        monkeypatch.setattr(
            setup_common, "configure_progress_output", lambda: events.append("configure")
        )
        monkeypatch.setattr(
            session_refresh,
            "refresh",
            lambda *_args, **_kwargs: events.append("reconcile") or result,
        )

        assert run_cli(monkeypatch, ["-C", str(workspace), "session", "refresh"]) == 0

        assert events == ["configure", "reconcile"]

    def test_enter_strips_the_separator_and_allocates_a_tty_for_two_terminals(
        self, workspace: Path, attached: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        isolate_session_cli(monkeypatch, workspace.parent)
        # The Doctor-due check reads host health state that no session command can set up.
        monkeypatch.setattr(health, "due_reason", lambda _root: None)
        monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
        monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
        _running_headless(attached.docker, workspace)

        argv = ["-C", str(workspace), "session", "enter", "--", "echo", "ready"]
        assert run_cli(monkeypatch, argv) == 0

        ((_, command, kwargs),) = TestRunProjectCommand._attachments(attached)
        assert command == ["echo", "ready"]
        assert kwargs["tty"] is True

    @pytest.mark.parametrize(
        ("expected", "output", "failure"),
        [
            pytest.param(
                {"source": "wheel-source", "sha256": "b" * 64},
                {"source": "wheel-source", "sha256": "b" * 64},
                None,
                id="exact-identity",
            ),
            pytest.param({}, None, None, id="no-expectations"),
            pytest.param({"source": "wheel-source"}, "not-json", "wheel identity", id="malformed"),
            pytest.param(
                {"source": "wheel-source", "sha256": "b" * 64},
                {"source": "other-source", "sha256": "b" * 64},
                "source_fingerprint wheel-source -> other-source",
                id="other-source",
            ),
        ],
    )
    def test_verify_refreshed_session(
        self,
        workspace: Path,
        fake_docker: FakeDocker,
        expected: dict[str, str],
        output: dict[str, str] | str | None,
        failure: str | None,
    ) -> None:
        image_id = "sha256:" + "a" * 64
        name = sr.session_container_name(workspace)
        fake_docker.containers[name] = image_id
        stdout = (
            output
            if isinstance(output, str)
            else json.dumps(
                {**(output or {}), "package_version": "0.2.6", "module_version": "0.2.6"}
            )
        )
        fake_docker.answer("exec", name, "python3 -I -c", stdout=stdout, stderr="probe failed")

        def verify() -> None:
            sr.verify_refreshed_session(
                workspace,
                image_id,
                expected_wheel_source_fingerprint=expected.get("source"),
                expected_wheel_sha256=expected.get("sha256"),
            )

        if failure is None:
            verify()
        else:
            with pytest.raises(sr.SessionError, match="wheel identity") as caught:
                verify()
            assert failure in str(caught.value)
            assert "wheel_sha256" not in str(caught.value)

        probes = [call for call in fake_docker.calls if call[0] == "exec"]
        if expected:
            assert [call[:2] for call in probes] == [["exec", name]]
            assert probes[0][2:5] == ["python3", "-I", "-c"]
        else:
            assert probes == []

    def test_down_up_never_announces_persisted_stale_doctor_findings(
        self,
        workspace: Path,
        cli_project: FakeDocker,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        from booley.harness import doctor_deep

        down = ["-C", str(workspace), "session", "down"]
        monkeypatch.setattr(sr, "down", lambda _root, **_kwargs: sr.DownResult(headless=True))
        assert run_cli(monkeypatch, down) == 0
        capsys.readouterr()

        monkeypatch.setattr(
            sr, "ensure", lambda *_args, **_kwargs: sr.EnsureResult("session", True)
        )
        monkeypatch.setattr(health, "due_reason", lambda _root: "Doctor inputs changed")
        monkeypatch.setattr(
            health,
            "consume_changed_snapshot",
            lambda *_args, **_kwargs: pytest.fail("stale Doctor summary was consumed"),
        )
        # The deep status would probe the Sandbox through Docker.
        monkeypatch.setattr(
            doctor_deep,
            "observe_deep_status",
            lambda *_args, **_kwargs: SimpleNamespace(render=lambda: "deep status"),
        )

        assert run_cli(monkeypatch, ["-C", str(workspace), "session", "up"]) == 0

        output = capsys.readouterr()
        assert "Automatic Doctor is running" in output.err
        assert "Doctor inputs changed" in output.err
        assert "Sandbox ready: session" in output.out


def _container_matches_swap(fake, tmp_path, monkeypatch, memory_swap, swap_limit="{}"):
    spec = sandbox_spec.SandboxSpec(
        image="sha256:test",
        memory="8g",
        memory_swap="10g",
        bind_mounts=(sandbox_spec.BindMount(str(tmp_path), "/work"),),
    )
    state = _issued_container(build_spec(dc.APP_NONE, image="sha256:test"), tmp_path)
    state["Config"]["Env"] = []
    state["Config"]["Labels"] = {}
    state["HostConfig"] |= {"Memory": 8 * 1024**3, "MemorySwap": memory_swap}
    state["Mounts"] = [
        {"Type": "bind", "Source": str(tmp_path), "Destination": "/work", "RW": True}
    ]
    monkeypatch.setattr(runtime_spec, "labels", lambda _stamp: ())
    _place(fake, "test", state)
    fake.answer("info", stdout=swap_limit)
    return sr.container_matches_issuance(
        "test", SimpleNamespace(image_id="sha256:test"), spec=spec
    )


def test_container_swap_limit_must_match_spec(fake_docker, tmp_path, monkeypatch):
    """Docker's default of twice the memory and ``-1`` do not match the issued limit."""
    matches = functools.partial(_container_matches_swap, fake_docker, tmp_path, monkeypatch)
    assert matches(10 * 1024**3) is True
    assert matches(16 * 1024**3) is False
    assert matches(-1) is False


def test_container_swap_limit_unsupported_host_reports_unlimited(
    fake_docker, tmp_path, monkeypatch
):
    """A Docker host without swap-limit support drops the issued limit to ``-1``."""
    matches = functools.partial(_container_matches_swap, fake_docker, tmp_path, monkeypatch)
    assert matches(-1, swap_limit="false") is True
    assert matches(-1, swap_limit="true") is False
    assert matches(16 * 1024**3, "false") is False


def test_docker_run_carries_literal_identity_and_cleanup_hooks(tmp_path):
    spec = build_spec(dc.APP_NONE)
    argv = session_argv.docker_run_argv(spec, tmp_path, "test")
    for key, value in spec["containerEnv"].items():
        if key.startswith("GIT_CONFIG_"):
            assert argv.count(f"{key}={value}") == 2
    assert "incontainer_git_identity_cleanup" in spec["postCreateCommand"]
    assert "incontainer_git_identity_cleanup" in spec["postStartCommand"]


@pytest.mark.parametrize(
    ("entry", "stopped_headless", "error", "remedy", "absent"),
    [
        pytest.param(
            "up",
            False,
            runtime_spec.RuntimeSpecError(
                "[agent.git] Sandbox identity has drifted; refresh and recreate"
            ),
            r"\[agent.git\].*refresh and recreate",
            (),
            id="identity",
        ),
        pytest.param(
            "up",
            True,
            runtime_spec.EgressDriftError(
                "Sandbox spec egress mode 'proxy' differs from host [sandbox] egress = 'unproxied'"
            ),
            r"egress = 'unproxied'.*run `booley session refresh` on the host$",
            ("--seed", "Rebuild Container"),
            id="headless-egress",
        ),
    ],
)
def test_startup_names_the_remedy_for_a_refused_spec(
    workspace, fake_docker, monkeypatch, entry, stopped_headless, error, remedy, absent
):
    place(monkeypatch, RuntimeLocation.HOST)
    _write_spec(workspace, _spec())
    Path(os.environ["BOOLEY_DIR"]).mkdir()
    if stopped_headless:
        fake_docker.add_headless_session(workspace, running=False)
    # The host issuance store and its stamp lie outside these entry points.
    monkeypatch.setattr(runtime_spec, "validate_issued", Mock(side_effect=error))

    with pytest.raises(sr.SessionError, match=remedy) as raised:
        getattr(sr, entry)(workspace)

    message = str(raised.value)
    assert str(error) in message
    assert not [text for text in absent if text in message]
    assert _changes(fake_docker) == []


def test_spawn_passes_credential_in_child_env_without_secret_argv(
    workspace, monkeypatch, fake_docker
):
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "SYNTHETIC_SECRET")
    spec = _spec(credentials={"CLAUDE_CODE_OAUTH_TOKEN": "PLAN_VALUE_UNUSED"})
    fake_docker.images[spec["image"]] = spec["image"]
    command = session_argv.docker_run_argv(spec, workspace, "test")
    # Only `run_argv` handing `DockerRunArgv.environment` to the child can now carry the secret.
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "changed-after-build")

    assert sr.run_argv(command).returncode == 0

    assert "SYNTHETIC_SECRET" not in str(fake_docker.calls)
    environment = fake_docker.containers["test"]["Env"]
    assert "CLAUDE_CODE_OAUTH_TOKEN=SYNTHETIC_SECRET" in environment


def _project_resolution_data(workspace, issuance):
    spec = {
        "image": issuance.image_id,
        "remoteUser": "agent",
        "workspaceFolder": "/work",
        "workspaceMount": "source=${localWorkspaceFolder},target=/work,type=bind",
        "mounts": [],
        "containerEnv": {"CONTAINER": "yes"},
        "remoteEnv": {
            "BOOLEY_DIR": "/booley",
            _CREDENTIAL_KEY: "${localEnv:" + _CREDENTIAL_KEY + "}",
        },
        "runArgs": ["--network", "sandbox-network"],
    }
    labels = {
        "booley.role": "interactive",
        "booley.project-id": project_label_id(str(workspace.resolve())),
        **dict(label.split("=", 1) for label in runtime_spec.labels(issuance)),
    }
    state = {
        "Id": "a" * 64,
        "Name": "/" + sr.session_container_name(workspace),
        "Image": issuance.image_id,
        "Created": "2026-01-01T00:00:00Z",
        "State": {"Running": True, "StartedAt": "2026-01-01T00:00:00Z"},
        "Config": {
            "Labels": labels,
            "Image": spec["image"],
            "User": "agent",
            "WorkingDir": "/work",
            "Env": [
                "CONTAINER=yes",
                "BOOLEY_DIR=/booley",
                f"{_CREDENTIAL_KEY}=container-held-secret",
            ],
        },
        "HostConfig": {
            "Init": True,
            "CapDrop": ["ALL"],
            "Privileged": False,
            "PublishAllPorts": False,
            "SecurityOpt": ["no-new-privileges"],
            "PidsLimit": 4096,
            "Memory": 0,
        },
        "NetworkSettings": {"Networks": {"sandbox-network": {}}},
        "Mounts": [{"Type": "bind", "Source": str(workspace), "Destination": "/work", "RW": True}],
    }
    return spec, state


@pytest.fixture
def project_sandbox_resolution(workspace, monkeypatch, fake_docker):
    """Actual selection and issuance matching over the Docker CLI fake."""
    from booley.runtime.session import session_admission

    issuance = _test_issuance(workspace)
    issuance.image_id = "sha256:" + "f" * 64
    dict_spec, state = _project_resolution_data(workspace, issuance)
    typed_spec = dc_replace(
        _dict_to_sandbox_spec(dict_spec, workspace),
        agent_app="claude",
        cli_policies={"claude": "subscription"},
        labels=dict(state["Config"]["Labels"]),
    )

    placed: list[str] = []

    def place_state() -> None:
        """Put *state*, as a test has edited it, on the fake in place of its last copy."""
        for name in placed:
            fake_docker.containers.pop(name, None)
        placed[:] = [state["Name"].removeprefix("/")]
        _place(fake_docker, placed[0], state)

    place_state()
    fake_docker.images[dict_spec["image"]] = dict_spec["image"]
    # Restores the real selection over the autouse stub.
    monkeypatch.setattr(
        session_admission, "running_project_sandboxes", real_running_project_sandboxes
    )
    validate = Mock(return_value=issuance)
    fixture = SimpleNamespace(
        state=state,
        place=place_state,
        fake=fake_docker,
        spec=typed_spec,
        dict_spec=dict_spec,
        issuance=issuance,
        validate=validate,
    )

    def _validate_issued(project: Path) -> runtime_spec.IssuedSandboxSpec:
        return runtime_spec.IssuedSandboxSpec(fixture.spec, validate(project))

    # The host issuance store and its stamp lie outside these entry points.
    monkeypatch.setattr(runtime_spec, "validate_issued", _validate_issued)
    return fixture


def _answer_document(fake: FakeDocker, state: dict) -> None:
    """Answer every whole-document inspect with *state*, which a container record cannot express."""
    fake.answer("container inspect", "{{json .}}", stdout=json.dumps(state))


def _place_problem(fixture: SimpleNamespace, extras: dict, *, raw: bool) -> None:
    """Place the edited state and the *extras*; *raw* answers a state no record can express."""
    fixture.place()
    for name, extra in extras.items():
        _place(fixture.fake, name, extra)
    if raw:
        _answer_document(fixture.fake, fixture.state)


def _inspections(fake: FakeDocker) -> list[list[str]]:
    return [call for call in fake.calls if call[:2] == ["container", "inspect"]]


@pytest.mark.parametrize("action", ["up", "enter", "down", "status", "pair"])
def test_devcontainers_container_is_never_the_sandbox(
    workspace: Path, attached: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    from booley.runtime.session import session_admission

    if _REAL_DEVCONTAINERS_CONTAINERS is not None:
        monkeypatch.setattr(
            session_admission, "devcontainers_containers", _REAL_DEVCONTAINERS_CONTAINERS
        )
    if action in ("up", "enter"):
        image = project_image.project_image_name(workspace)
        _write_spec(workspace, _spec(egress="unproxied", image=image))
        attached.docker.networks = {}
    attached.docker.containers["editor"] = _record(
        _sandbox_state(workspace, vscode=True, name="editor", running=True)
    )
    stop_cmd = "& 'docker' 'stop' 'editor'" if os.name == "nt" else "docker stop editor"
    rm_cmd = "& 'docker' 'rm' 'editor'" if os.name == "nt" else "docker rm editor"

    if action in ("up", "enter"):
        with pytest.raises(sr.SandboxEntrySkippedError) as caught:
            sr.up(workspace) if action == "up" else sr.enter(workspace, ["hostname"], tty=False)
        assert type(caught.value).__name__ == "DevContainersContainerError"
        message = str(caught.value)
        assert "'editor'" in message
        assert f"`{stop_cmd}`" in message
        assert f"`{rm_cmd}`" in message
        assert "booley session up" in message
        assert "VS Code" not in message
    elif action == "down":
        assert not sr.down(workspace)
    elif action == "status":
        assert sr.status(workspace) == "absent"
    else:
        with pytest.raises(sr.SessionError) as caught:
            sr.pairing_link(workspace)
        assert str(caught.value) == "no running Sandbox; run `booley session up`"
        assert "VS Code" not in str(caught.value)

    assert _changes(attached.docker) == []
    assert "editor" in attached.docker.containers


def test_enter_attaches_to_running_headless_sandbox_alongside_devcontainers_container(
    workspace: Path, attached: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    from booley.runtime.session import session_admission

    if _REAL_DEVCONTAINERS_CONTAINERS is not None:
        monkeypatch.setattr(
            session_admission, "devcontainers_containers", _REAL_DEVCONTAINERS_CONTAINERS
        )
    headless_name = sr.session_container_name(workspace)
    attached.docker.containers[headless_name] = _record(
        _sandbox_state(workspace, vscode=False, name=headless_name, running=True)
    )
    attached.docker.containers["editor"] = _record(
        _sandbox_state(workspace, vscode=True, name="editor", running=True)
    )

    assert sr.enter(workspace, ["hostname"], tty=False) == 0
    assert len(attached.commands) == 1
    assert attached.commands[0][-1]["sandbox_name"] == headless_name
    assert _changes(attached.docker) == []
    assert "editor" in attached.docker.containers


@pytest.mark.parametrize("change", ["stale", "user", "workdir", "id", "stopped"])
@pytest.mark.parametrize("consumer", ["enter", "validate"])
def test_project_sandbox_resolution_refuses_drift_before_attachment(
    workspace, project_sandbox_resolution, monkeypatch, change, consumer
):
    fixture = project_sandbox_resolution
    if change == "stale":
        fixture.state["Config"]["Labels"]["booley.spec-digest"] = "old"
    elif change == "user":
        fixture.state["Config"]["User"] = "root"
    elif change == "workdir":
        fixture.state["Config"]["WorkingDir"] = "/"
    fixture.place()
    if change in ("id", "stopped"):
        # The issuance check reads the labels, then the whole document: change only that one.
        changed = copy.deepcopy(fixture.state)
        if change == "id":
            changed["Id"] = "b" * 64
        else:
            changed["State"]["Running"] = False
        fixture.fake.answer_in_turn(
            "container inspect",
            "{{json .}}",
            answers=[(0, json.dumps(d), "") for d in (fixture.state, fixture.state, changed)],
        )
    attached = attach_commands(monkeypatch)
    with pytest.raises(sr.SessionError, match="current host issuance"):
        if consumer == "enter":
            sr.enter(workspace, tty=False)
        else:
            sr.validate(workspace)
    assert attached == []


@pytest.mark.parametrize("consumer", ["status", "up", "enter", "down", "validate"])
@pytest.mark.parametrize(
    "problem",
    [
        "duplicate",
        "project-label",
        "owner",
        "owner-missing",
        "canonical-owner-missing",
        "canonical-relay",
        "relay-owner",
        "running",
        "id",
        "mount",
    ],
)
def test_project_sandbox_resolution_fail_closed(
    workspace, project_sandbox_resolution, consumer, problem
):
    fixture = project_sandbox_resolution
    state = fixture.state
    extras = {}
    if problem == "duplicate":
        extras["other-sandbox"] = {
            **copy.deepcopy(state),
            "Id": "b" * 64,
            "Name": "/other-sandbox",
        }
    elif problem == "project-label":
        state["Config"]["Labels"].pop("booley.project-id")
    elif problem == "owner":
        state["Config"]["Labels"]["booley.role"] = "other"
    elif problem == "owner-missing":
        state["Config"]["Labels"].pop("booley.role")
    elif problem == "canonical-owner-missing":
        state["Name"] = "/" + sr.session_container_name(workspace)
        state["Config"]["Labels"].clear()
    elif problem == "canonical-relay":
        state["Name"] = "/" + sr.session_container_name(workspace)
        state["Config"]["Labels"]["booley.role"] = "license-relay"
        state["Mounts"] = []
    elif problem == "relay-owner":
        state["Name"] = "/other-relay"
        state["Config"]["Labels"]["booley.role"] = "license-relay"
    elif problem == "running":
        state["State"].pop("Running")
    elif problem == "id":
        state.pop("Id")
    else:
        state["Mounts"][0]["Source"] = str(workspace.parent)
    _place_problem(fixture, extras, raw=problem in ("running", "id"))
    with pytest.raises(sr.SessionError):
        getattr(sr, consumer)(workspace)
    assert _changes(fixture.fake) == []


@pytest.mark.parametrize("problem", ["listing", "inspect", "malformed", "changed-id"])
def test_project_sandbox_resolution_inventory_errors(
    workspace, project_sandbox_resolution, problem
):
    fixture = project_sandbox_resolution
    fake = fixture.fake
    if problem == "listing":
        fake.answer("ps", code=1, stderr="Docker unavailable")
    elif problem == "inspect":
        fake.answer("container inspect", code=1, stderr="Docker unavailable")
    elif problem == "malformed":
        fake.answer("ps", stdout="missing-fields")
    else:  # the container is replaced after the listing
        _answer_document(fake, {**fixture.state, "Id": "c" * 64})
    with pytest.raises(sr.SessionError):
        sr.up(workspace)


def test_project_sandbox_resolution_stale_headless_rebuild_keeps_transaction(workspace, attached):
    name = sr.session_container_name(workspace)
    state = _sandbox_state(workspace)
    state["Config"]["Labels"]["booley.spec-digest"] = "stale"
    _place(attached.docker, name, state)
    assert sr.resolve_running_sandbox(workspace).name == name
    assert sr.up(workspace, rebuild=True) == name
    assert ["stop", f"id-{name}"] in attached.docker.calls
    assert ["rm", "-f", f"id-{name}"] in attached.docker.calls
    assert any(call[0] == "run" for call in attached.docker.calls)
    assert not any(call[0] == "rename" for call in attached.docker.calls)


def test_project_sandbox_resolution_current_headless_reuses_immutable_id(
    workspace, project_sandbox_resolution, monkeypatch
):
    fixture = project_sandbox_resolution
    attached = attach_commands(monkeypatch)
    assert sr.status(workspace) == "running"
    assert sr.up(workspace) == sr.session_container_name(workspace)
    assert sr.enter(workspace, ["hostname"], tty=False) == 0
    assert [container for _, container, _, _ in attached] == [fixture.state["Id"]]


@pytest.mark.parametrize("stopped", [False, True])
def test_project_sandbox_resolution_no_live_runtime(
    workspace, project_sandbox_resolution, stopped
):
    fixture = project_sandbox_resolution
    if stopped:
        fixture.state["State"]["Running"] = False
        fixture.place()
    else:
        fixture.fake.containers = {}
    assert sr.resolve_running_sandbox(workspace) is None
    assert sr.status(workspace) == ("stopped" if stopped else "absent")


def test_project_sandbox_resolution_symlink_alias(workspace, project_sandbox_resolution):
    alias = workspace.parent / "alias"
    alias.symlink_to(workspace, target_is_directory=True)
    assert sr.resolve_running_sandbox(alias).container_id == project_sandbox_resolution.state["Id"]


def test_project_sandbox_resolution_ignores_uninspectable_foreign(
    workspace, project_sandbox_resolution
):
    fixture = project_sandbox_resolution
    foreign = copy.deepcopy(fixture.state)
    root = workspace.parent / "foreign"
    foreign["Id"], foreign["Name"] = "c" * 64, "/foreign-editor"
    foreign["Config"]["Labels"].update(
        {"devcontainer.local_folder": str(root), "booley.project-id": project_label_id(str(root))}
    )
    _place(fixture.fake, "foreign-editor", foreign)
    fixture.fake.answer(
        "container inspect", foreign["Id"], code=1, stderr="foreign inspection denied"
    )
    assert sr.resolve_running_sandbox(workspace).container_id == fixture.state["Id"]
    assert sr.status(workspace) == "running"


@pytest.mark.parametrize("kind", ["ordinary-service", "license-relay"])
def test_project_sandbox_resolution_ignores_noninteractive_resources(
    workspace, project_sandbox_resolution, kind
):
    fixture = project_sandbox_resolution
    resource = copy.deepcopy(fixture.state)
    resource["Id"], resource["Name"] = "d" * 64, "/" + kind
    labels = resource["Config"]["Labels"]
    if kind == "ordinary-service":
        labels.clear()
    else:
        labels["booley.role"] = "license-relay"
    resource["Mounts"] = []
    _place(fixture.fake, kind, resource)
    assert sr.resolve_running_sandbox(workspace).container_id == fixture.state["Id"]
    if kind == "ordinary-service":
        assert not any(resource["Id"] in call for call in _inspections(fixture.fake))


@pytest.mark.parametrize(
    "state,problem",
    [
        (None, "immutable container identity"),
        ({"Id": "", "State": {"Running": True}}, "immutable container identity"),
        ({"Id": "immutable", "State": {"Running": False}}, "not running"),
        ({"Id": "immutable-container", "State": {"Running": True}}, None),
    ],
)
def test_refresh_identity_requires_running_immutable_container(
    workspace, fake_docker, state, problem
):
    if state is not None:
        document = {**state, "Image": "sha256:x", "Config": {"Labels": {}}}
        _place(fake_docker, sr.session_container_name(workspace), document)
    if problem is None:
        assert sr.refresh_container_id(workspace) == "immutable-container"
    else:
        with pytest.raises(sr.SessionError, match=problem):
            sr.refresh_container_id(workspace)


@pytest.mark.parametrize("problem", ["changed-id", "malformed", "denied"])
def test_project_sandbox_resolution_revalidation_fails_closed(
    workspace, project_sandbox_resolution, problem
):
    fixture = project_sandbox_resolution
    first = (0, json.dumps(fixture.state), "")
    changed = copy.deepcopy(fixture.state)
    if problem == "changed-id":
        changed["Id"] = "b" * 64
    else:
        changed.pop("Mounts")
    second = (1, "", "inspection denied") if problem == "denied" else (0, json.dumps(changed), "")
    fixture.fake.answer_in_turn("container inspect", answers=[first, second])
    with pytest.raises(sr.SessionError, match=r"identity changed|cannot revalidate"):
        sr.down(workspace)
    assert len(_inspections(fixture.fake)) == 2
    assert _changes(fixture.fake) == []


@pytest.mark.parametrize("command", [None, ["hostname"]])
def test_enter_preserves_container_credentials_without_literal_placeholder_overrides(
    workspace, tmp_path, request, project_sandbox_resolution, monkeypatch, command
):
    from booley.config.gateway import GATEWAY_FORWARDED_ENV
    from booley.runtime import auth_token

    select_booley_dir(request, monkeypatch, tmp_path)

    fixture = project_sandbox_resolution
    fixture.spec = dc_replace(
        fixture.spec,
        cli_policies={"claude": "api_key", "codex": "gateway"},
        forwarded_env_keys=("ANTHROPIC_API_KEY", "BOOLEY_GATEWAY_URL", "BOOLEY_GATEWAY_TOKEN"),
    )
    _export_gateway(monkeypatch)
    fixture.state["Config"]["Env"] = [
        item
        for item in fixture.state["Config"]["Env"]
        if not item.startswith(f"{_CREDENTIAL_KEY}=")
    ] + [
        "ANTHROPIC_API_KEY=container-held-api-key",
        *(f"{key}={os.environ[key]}" for key in ("BOOLEY_GATEWAY_URL", "BOOLEY_GATEWAY_TOKEN")),
    ]
    fixture.place()
    runs = capture_sandbox_executions(monkeypatch)
    assert sr.enter(workspace, command, tty=False) == 0
    argv = runs[0].argv
    overrides = [argv[index + 1] for index, value in enumerate(argv) if value == "-e"]
    kept_by_container = {*auth_token.CREDENTIAL_ENV_KEYS, *GATEWAY_FORWARDED_ENV}
    assert not any(item.split("=", 1)[0] in kept_by_container for item in overrides)
    assert "BOOLEY_DIR=/booley" in overrides
    assert fixture.state["Id"] in argv
    assert argv[-len(command or ["/bin/bash", "-l"]) :] == (command or ["/bin/bash", "-l"])


def _replace_file(path, text):
    """Rewrite a file Git may have marked hidden; Windows refuses to truncate hidden files."""
    path.unlink()
    path.write_text(text)


def _linked_project(tmp_path, monkeypatch, *, external=False, sandbox_pointer=False):
    from booley.core.booley_dir import reset_cache
    from booley.harness import booley as cli

    root = tmp_path / "owner"
    root.mkdir()
    data = root / ".booley"
    data.mkdir()
    for argv in (
        ["git", "init", str(root)],
        [
            "git",
            "-C",
            str(root),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "--allow-empty",
            "-m",
            "initial",
        ],
    ):
        run_bounded_child(argv, check=True)
    linked = tmp_path / "linked" if external else data / "worktrees" / "goal"
    run_bounded_child(
        ["git", "-C", str(root), "worktree", "add", "--detach", str(linked)], check=True
    )
    if sandbox_pointer:
        # A Sandbox-created worktree records both Git pointers as container paths.
        admin = Path((linked / ".git").read_text().removeprefix("gitdir:").strip())
        _replace_file(linked / ".git", "gitdir: /work/.git/worktrees/goal\n")
        _replace_file(admin / "gitdir", "/work/.booley/worktrees/goal/.git\n")
    for key in ("BOOLEY_DIR", "RTL_PROJECT_ROOT", "BOOLEY_CONTAINER"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    # Private: the gate reads the test runner's install location, which no CLI argument sets.
    monkeypatch.setattr(cli, "_host_install_authority_error", lambda *_: None)
    monkeypatch.setattr(
        "booley.runtime.lifecycle_lock.host_lifecycle_lock", lambda *_: nullcontext()
    )
    reset_cache()
    monkeypatch.chdir(linked)
    return root, linked


def test_ctrl_c_while_session_enter_prepares_the_sandbox_prints_one_line(
    tmp_path, monkeypatch, capsys
):
    _linked_project(tmp_path, monkeypatch)
    monkeypatch.setattr(sys, "excepthook", sys.__excepthook__)

    def interrupted(_root):
        raise KeyboardInterrupt

    # This is where the host Sandbox preparation (the Docker image checks) runs; no Docker fake
    # can deliver a Ctrl-C into it.
    monkeypatch.setattr(sr, "_select_or_start_project_runtime", interrupted)

    with pytest.raises(KeyboardInterrupt) as raised:
        run_cli(monkeypatch, ["session", "enter", "--", "true"])

    assert type(raised.value) is KeyboardInterrupt
    assert capsys.readouterr().err.splitlines()[-1:] == ["interrupted; session enter cancelled"]
    sys.excepthook(KeyboardInterrupt, KeyboardInterrupt(), None)
    assert capsys.readouterr().err == ""


def _linked_sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, root: Path) -> FakeDocker:
    """A running headless Sandbox of the linked owner *root*, on the Docker CLI fake.

    Installed only now: the store-backed fake is alone on ``PATH``, and the caller ran Git.
    """
    from booley.runtime.session import session_admission

    git = shutil.which("git")
    assert git is not None
    replies = {"exec -lc": (0, ""), "exec --user agent": (0, "")}  # hooks and the cwd probe
    fake = install_fake_docker(tmp_path / "docker-bin", monkeypatch, replies, images={})
    # The CLI also runs Git; the fake stays first.
    monkeypatch.setenv("PATH", f"{fake.path.parent}{os.pathsep}{Path(git).parent}")
    _issue_on(fake, root, monkeypatch)
    _running_headless(fake, root)
    # Restores the real selection over the autouse stub.
    monkeypatch.setattr(
        session_admission, "running_project_sandboxes", real_running_project_sandboxes
    )
    return fake


@pytest.mark.parametrize("mode", ["command", "shell"])
def test_session_enter_from_booley_worktree_uses_owner_and_worktree_cwd(
    tmp_path, monkeypatch, mode
):
    root, linked = _linked_project(tmp_path, monkeypatch, sandbox_pointer=True)
    _linked_sandbox(tmp_path, monkeypatch, root)
    (linked / ".booley").mkdir()
    child = linked / "rtl"
    child.mkdir()
    monkeypatch.chdir(child)
    calls = attach_commands(monkeypatch)
    command = ["printf", "%s", "a b;$HOME"] if mode == "command" else ["/bin/bash", "-l"]
    result = run_cli(
        monkeypatch, ["session", "enter", *(["--", *command] if mode == "command" else [])]
    )
    container = "id-" + sr.session_container_name(root)
    observed = [(r, n, c, kw.get("cwd")) for r, n, c, kw in calls]
    assert observed == [(root, container, command, "/work/.booley/worktrees/goal/rtl")], (
        "session enter must use the owning Project and mapped worktree cwd"
    )
    assert result == 0
    assert calls[0][3]["tty"] is False


@pytest.mark.parametrize(
    "action", ["default", "up", "up-rebuild", "down", "status", "validate", "refresh"]
)
def test_session_lifecycle_from_user_worktree_uses_owner(tmp_path, monkeypatch, action):
    from booley.harness import booley as cli

    root, _linked = _linked_project(tmp_path, monkeypatch, external=True)
    observations = []
    leaf = "up" if action in ("default", "up-rebuild") else action
    # Private: `up`, `--rebuild` and `refresh` start T3 Code or rebuild images, which no
    # Docker fake answers; only the Project the CLI routes to is under test.
    monkeypatch.setattr(
        cli, "_session_" + leaf, lambda args, selected: observations.append(selected) or 0
    )
    argv = ["session"] + (
        [] if action == "default" else ["up", "--rebuild"] if action == "up-rebuild" else [action]
    )
    run_cli(monkeypatch, argv)
    assert observations == [root], "session lifecycle must use the owning Project"


def test_session_enter_selected_worktree_ignores_unrelated_cwd(tmp_path, monkeypatch):
    root, linked = _linked_project(tmp_path, monkeypatch)
    _linked_sandbox(tmp_path, monkeypatch, root)
    (linked / ".booley").mkdir()
    monkeypatch.chdir(tmp_path)
    calls = attach_commands(monkeypatch)
    run_cli(monkeypatch, ["-C", str(linked), "session", "enter", "--", "pwd"])
    assert [(r, kw.get("cwd")) for r, _, _, kw in calls] == [
        (root, "/work/.booley/worktrees/goal")
    ], "explicit worktree selection must control session cwd"


def test_enter_passes_worktree_cwd_to_docker_exec(tmp_path, monkeypatch):
    root, linked = _linked_project(tmp_path, monkeypatch)
    docker = _linked_sandbox(tmp_path, monkeypatch, root)
    (linked / ".booley").mkdir()
    runs = capture_sandbox_executions(monkeypatch, exit_code=7)
    assert run_cli(monkeypatch, ["session", "enter", "--", "printf", "a b;$HOME"]) == 7
    container = "id-" + sr.session_container_name(root)
    cwd = "/work/.booley/worktrees/goal"
    argv = runs[0].argv
    assert argv[argv.index("--workdir") + 1] == cwd, "linked worktree cwd must reach docker exec"
    assert argv.index("--workdir") < argv.index(container)
    # No shell starts the command, so Booley sets the PWD a shell would (Claude's header).
    at = argv.index(f"PWD={cwd}")
    assert argv[at - 1] == "-e"
    assert at < argv.index(container)
    assert argv[-2:] == ["printf", "a b;$HOME"]
    assert any(argv[i : i + 3] == ["python3", "-P", "-m"] for i in range(len(argv))), (
        "supervisor bootstrap must ignore worktree import shadowing"
    )
    assert runs[0].project_data == root / ".booley"
    probe = next(c for c in docker.calls if c[0] == "exec")
    assert probe[:9] == [
        *("exec", "--user", "agent", "--workdir", "/"),
        *(container, "python3", "-I", "-c"),
    ]
    assert probe[-1] == cwd


@pytest.mark.parametrize("mode", ["command", "shell"])
def test_external_worktree_enter_refuses_before_runtime(tmp_path, monkeypatch, capsys, mode):
    root, _linked = _linked_project(tmp_path, monkeypatch, external=True)
    docker = _linked_sandbox(tmp_path, monkeypatch, root)
    calls = attach_commands(monkeypatch)
    result = run_cli(
        monkeypatch, ["session", "enter", *(["--", "pwd"] if mode == "command" else [])]
    )
    text = capsys.readouterr().err
    assert (
        result == 2
        and not calls
        and not docker.calls
        and "run from the Project Root" in text
        and "mount" in text
    ), "unmounted linked enter must refuse before runtime selection"


@pytest.mark.parametrize(
    "selection", ["implicit", "explicit", "root", "legacy-flag", "bare-folder"]
)
def test_session_prepare_refuses_and_names_session_up(tmp_path, monkeypatch, capsys, selection):
    """VS Code's host hook changes nothing on the host, whatever folder it runs for."""
    if selection == "bare-folder":
        folder = tmp_path / "folder"
        folder.mkdir()
        isolate_session_cli(monkeypatch, tmp_path)
        for key in ("BOOLEY_DIR", "RTL_PROJECT_ROOT", "BOOLEY_CONTAINER"):
            monkeypatch.delenv(key, raising=False)
        monkeypatch.chdir(folder)
        argv = ["--project", str(folder)]
    else:
        root, linked = _linked_project(tmp_path, monkeypatch)
        (linked / ".booley").mkdir()
        if selection == "root":
            monkeypatch.chdir(root)
        argv = {
            "implicit": [],
            "explicit": ["--project", str(linked)],
            "root": ["--project", str(root)],
            # The flag an earlier version's spec issued.
            "legacy-flag": ["--project-root", str(root)],
        }[selection]
    before = set(tmp_path.rglob("*"))

    result = run_cli(monkeypatch, ["session", "prepare", *argv])

    error = capsys.readouterr().err
    assert result == 2 and "booley session up" in error, "prepare must refuse naming session up"
    assert len(error.splitlines()) == 1, "the refusal is the only message"
    assert set(tmp_path.rglob("*")) == before


def test_main_project_subdirectory_retains_work_start(tmp_path, monkeypatch):
    root, _ = _linked_project(tmp_path, monkeypatch)
    _linked_sandbox(tmp_path, monkeypatch, root)
    child = root / "rtl"
    child.mkdir()
    monkeypatch.chdir(child)
    calls = attach_commands(monkeypatch)
    assert run_cli(monkeypatch, ["session", "enter", "--", "pwd"]) == 0
    assert calls[0][0] == root
    assert calls[0][3].get("cwd") is None


def test_enter_rejects_unavailable_mapped_cwd(tmp_path, monkeypatch):
    root, linked = _linked_project(tmp_path, monkeypatch)
    docker = _linked_sandbox(tmp_path, monkeypatch, root)
    (linked / ".booley").mkdir()
    docker.answer("exec --user agent", code=1, stderr="inaccessible")
    runs = capture_sandbox_executions(monkeypatch)
    with pytest.raises(sr.SessionError, match="directory"):
        sr.enter(root, ["pwd"], tty=False, cwd="/work/.booley/worktrees/goal")
    assert runs == []


@pytest.mark.parametrize("route", ["global-long", "leaf-short", "leaf-long", "environment"])
def test_session_owner_selection_routes(tmp_path, monkeypatch, capsys, route):
    root, linked = _linked_project(tmp_path, monkeypatch, external=True)
    docker = _linked_sandbox(tmp_path, monkeypatch, root)
    docker.answer("exec", "TERM=dumb", "python3", stdout=_NO_JOBS)
    monkeypatch.chdir(tmp_path)
    argv = ["session", "validate"]
    if route == "environment":
        monkeypatch.setenv("RTL_PROJECT_ROOT", str(linked))
    elif route == "global-long":
        argv = ["--project", str(linked), *argv]
    else:
        flag = "-p" if route == "leaf-short" else "--project-root"
        argv = ["session", "down", flag, str(linked)]
    assert run_cli(monkeypatch, argv) == 0
    if "validate" in argv:
        assert capsys.readouterr().out.strip() == "current-spec"
    else:
        removed = [call for call in docker.calls if call[:2] == ["rm", "-f"]]
        assert removed == [["rm", "-f", f"id-{sr.session_container_name(root)}"]]


@pytest.mark.parametrize("held", [1, 99], ids=["transient", "lasting"])
def test_spec_read_retries_sharing_errors(workspace, monkeypatch, fake_docker, held):
    from tests.sharing_error_support import hold_os_opens

    root = str(workspace.resolve())
    runtime_spec.stamp_store().write(root, json.dumps({"project_root": root}))
    stamp = runtime_spec.stamp_path(workspace)
    attempts = hold_os_opens(monkeypatch, {stamp: held})
    # The stamp is incomplete, so a stamp that was read is still refused.
    with pytest.raises(sr.SessionError) as caught:
        sr.validate(workspace)
    if held == 1:
        assert "cannot read" not in str(caught.value)
        assert attempts[stamp] >= 2
    else:
        assert "cannot read" in str(caught.value)
        assert caught.value.__cause__.__cause__.winerror == 32
        assert attempts[stamp] > 1


def _two_cli_spec(*, app: str = "claude", record: str, **remote_env: str) -> dict:
    """A Claude-default spec recording *record* as its Agent CLI set."""
    spec = _spec()
    spec["remoteEnv"]["BOOLEY_AGENT_APP"] = app
    spec["remoteEnv"]["BOOLEY_AGENT_CLIS"] = record
    spec["remoteEnv"].update(remote_env)
    return spec


_GATEWAY_REFS = {
    "BOOLEY_GATEWAY_URL": "${localEnv:BOOLEY_GATEWAY_URL}",
    "BOOLEY_GATEWAY_TOKEN": "${localEnv:BOOLEY_GATEWAY_TOKEN}",
}
_GATEWAY_RECORD = "claude=subscription,codex=gateway"
_GATEWAY_ENV = {
    "BOOLEY_GATEWAY_URL": "https://gateway.example.test/v1",
    "BOOLEY_GATEWAY_TOKEN": "SYNTHETIC_GATEWAY_TOKEN",
}
_OPENAI_REF = {"OPENAI_API_KEY": "${localEnv:OPENAI_API_KEY}"}
_API_KEY_REFS = {**_OPENAI_REF, "ANTHROPIC_API_KEY": "${localEnv:ANTHROPIC_API_KEY}"}


def _gateway_spec(**remote_env: str) -> dict:
    """A Claude-default issued-shape spec with Codex on the gateway (one token ref)."""
    return _two_cli_spec(record=_GATEWAY_RECORD, **{**_GATEWAY_REFS, **remote_env})


def _export_gateway(monkeypatch: pytest.MonkeyPatch, **overrides: str | None) -> None:
    """Export a valid gateway configuration; ``None`` in *overrides* unsets a variable."""
    values: dict[str, str | None] = {
        **_GATEWAY_ENV,
        "BOOLEY_GATEWAY_TOKEN_COMMAND": None,
        **overrides,
    }
    for key, value in values.items():
        if value is None:
            monkeypatch.delenv(key, raising=False)
        else:
            monkeypatch.setenv(key, value)


def _api_policy_spec() -> dict:
    """A Claude-only spec that requires an API key and refers to the host's."""
    return _two_cli_spec(
        record="claude=api_key",
        BOOLEY_PRIMARY_AUTH="api_key",
        ANTHROPIC_API_KEY=_API_KEY_REFS["ANTHROPIC_API_KEY"],
    )


def _spec_without_transport(app: str) -> dict:
    """A spec of *app* that requires an API key but forwards no credential."""
    spec = _spec()
    spec["remoteEnv"]["BOOLEY_AGENT_APP"] = app
    spec["remoteEnv"]["BOOLEY_PRIMARY_AUTH"] = "api_key"
    for credential in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"):
        spec["remoteEnv"].pop(credential, None)
    return spec


def _both_api_key_spec() -> dict:
    return _two_cli_spec(
        record="claude=api_key,codex=api_key", BOOLEY_PRIMARY_AUTH="api_key", **_API_KEY_REFS
    )


def _export_only(monkeypatch: pytest.MonkeyPatch, env: dict[str, str | None]) -> None:
    """Clear every credential and gateway variable of the host, then export *env*."""
    from booley.config.gateway import GATEWAY_FORWARDED_ENV
    from booley.runtime import auth_token

    for key in (
        *auth_token.CREDENTIAL_ENV_KEYS,
        *GATEWAY_FORWARDED_ENV,
        "BOOLEY_GATEWAY_TOKEN_COMMAND",
    ):
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        if value is not None:
            monkeypatch.setenv(key, value)


@pytest.mark.parametrize(
    ("build", "env", "message"),
    [
        pytest.param(_api_policy_spec, {}, r"requires.*credential", id="api-key-missing"),
        pytest.param(
            lambda: _spec_without_transport("claude"),
            {"ANTHROPIC_API_KEY": "SYNTHETIC_LATE_KEY"},
            "refresh",
            id="late-claude-export",
        ),
        pytest.param(
            lambda: _spec_without_transport("codex"),
            {"OPENAI_API_KEY": "SYNTHETIC_LATE_KEY"},
            "refresh",
            id="late-codex-export",
        ),
        pytest.param(
            lambda: _two_cli_spec(record="claude=subscription", **_OPENAI_REF),
            {"OPENAI_API_KEY": "SYNTHETIC_OPENAI"},
            "credential environment",
            id="unlisted-cli",
        ),
        pytest.param(_both_api_key_spec, {}, r"requires.*credential", id="default-key-missing"),
        pytest.param(
            lambda: _two_cli_spec(record="claude=subscription,bogus=subscription"),
            {},
            "Agent CLI record",
            id="malformed-record",
        ),
        pytest.param(
            lambda: _two_cli_spec(record="claude=auto"),
            {},
            r"retired auth 'auto'.*refresh the Sandbox",
            id="retired-auto",
        ),
        pytest.param(
            _gateway_spec,
            {**_GATEWAY_ENV, "BOOLEY_GATEWAY_URL": None},
            "BOOLEY_GATEWAY_URL",
            id="gateway-url-unset",
        ),
        # Another token source exported than the one the spec issued.
        pytest.param(
            _gateway_spec,
            {
                **_GATEWAY_ENV,
                "BOOLEY_GATEWAY_TOKEN": None,
                "BOOLEY_GATEWAY_TOKEN_COMMAND": "print-token",
            },
            "BOOLEY_GATEWAY_TOKEN is not set",
            id="other-token-source",
        ),
        pytest.param(
            _gateway_spec,
            {**_GATEWAY_ENV, "BOOLEY_GATEWAY_TOKEN_COMMAND": "print-token"},
            "exactly one",
            id="both-token-sources",
        ),
        pytest.param(
            _gateway_spec,
            {**_GATEWAY_ENV, "BOOLEY_GATEWAY_URL": "http://gateway.example.test"},
            "BOOLEY_GATEWAY_URL",
            id="invalid-gateway-url",
        ),
        pytest.param(
            lambda: _gateway_spec(BOOLEY_GATEWAY_TOKEN="SYNTHETIC_LITERAL"),
            _GATEWAY_ENV,
            "credential environment",
            id="literal-gateway-value",
        ),
    ],
)
def test_docker_run_argv_refuses_unusable_credentials(workspace, monkeypatch, build, env, message):
    _export_only(monkeypatch, env)
    with pytest.raises(sr.SessionError, match=message):
        session_argv.docker_run_argv(build(), workspace, "test")


@pytest.mark.parametrize(
    ("build", "env"),
    [
        pytest.param(
            lambda: _two_cli_spec(record="claude=subscription,codex=api_key", **_OPENAI_REF),
            {"OPENAI_API_KEY": "SYNTHETIC_OPENAI"},
            id="listed-cli",
        ),
        # A missing key for the non-default Codex must not block the whole Sandbox.
        pytest.param(
            _both_api_key_spec,
            {"ANTHROPIC_API_KEY": "SYNTHETIC_ANTHROPIC"},
            id="non-default-key-missing",
        ),
        pytest.param(_gateway_spec, _GATEWAY_ENV, id="gateway"),
    ],
)
def test_docker_run_argv_forwards_credentials_by_name(workspace, monkeypatch, build, env):
    _export_only(monkeypatch, env)

    command = session_argv.docker_run_argv(build(), workspace, "test")

    flags = _flag_values(command, "-e")
    for key, value in env.items():
        assert command.environment[key] == value
        assert key in flags
        assert value not in " ".join(command)
    assert not any("localEnv" in flag for flag in flags)


def test_docker_run_argv_keeps_literal_gateway_values_without_gateway_record(
    workspace, monkeypatch
):
    """A hand-written spec (no record) keeps its literal environment and no refusal."""
    for key in ("BOOLEY_GATEWAY_URL", "BOOLEY_GATEWAY_TOKEN"):
        monkeypatch.delenv(key, raising=False)
    spec = _spec()
    spec["remoteEnv"].update(
        BOOLEY_GATEWAY_URL="https://gateway.example.test/v1", BOOLEY_GATEWAY_TOKEN="LITERAL"
    )
    command = session_argv.docker_run_argv(spec, workspace, "test")
    assert "BOOLEY_GATEWAY_TOKEN=LITERAL" in _flag_values(command, "-e")


def test_enter_running_headless_gateway_sandbox_without_exports_names_variable(
    workspace, project_sandbox_resolution, monkeypatch
):
    fixture = project_sandbox_resolution
    fixture.spec = dc_replace(
        fixture.spec,
        cli_policies={"claude": "subscription", "codex": "gateway"},
        forwarded_env_keys=("BOOLEY_GATEWAY_URL", "BOOLEY_GATEWAY_TOKEN"),
    )
    fixture.place()
    _export_gateway(monkeypatch, BOOLEY_GATEWAY_URL=None)

    with pytest.raises(sr.SessionError, match="BOOLEY_GATEWAY_URL") as caught:
        sr.enter(workspace, ["hostname"], tty=False)
    assert "does not match" not in str(caught.value)


# ---------------------------------------------------------------------------
# Refresh steps, through session refresh (issue #3644)
# ---------------------------------------------------------------------------

_REFRESH_IMAGE_ID = "sha256:" + "f" * 64
_CREDENTIAL_KEY = "CLAUDE_CODE_OAUTH_TOKEN"


def _refresh_image() -> RefreshImage:
    """The Sandbox Image facts a refresh verifies, matching the resolution fixture."""
    return RefreshImage(_REFRESH_IMAGE_ID, None, None, False)


def _kept_container(workspace: Path, image: RefreshImage | None = None) -> str | None:
    """The ID refresh keeps for the running Sandbox, or None when it went on to reissue."""
    images = Mock(spec=session_refresh.RuntimeImageOperations)
    images.converge.return_value = image or _refresh_image()
    images.spec_is_current.return_value = True
    images.reissue.side_effect = RuntimeError("reissue reached")
    try:
        return session_refresh.refresh(workspace, images).container_id
    except sr.SessionError as exc:
        assert "failed while reissuing the Sandbox spec: reissue reached" in str(exc)
        return None


def test_refresh_keeps_sandbox_ignoring_calling_shell_env(
    workspace, project_sandbox_resolution, monkeypatch
):
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    fixture = project_sandbox_resolution
    container_id = fixture.state["Id"]

    # A key the calling shell does not export is skipped: the container holds its own.
    monkeypatch.delenv(_CREDENTIAL_KEY, raising=False)
    assert _kept_container(workspace) == container_id
    # An exported value must match, as `session up` requires; a changed one is not current.
    monkeypatch.setenv(_CREDENTIAL_KEY, "container-held-secret")
    assert _kept_container(workspace) == container_id
    monkeypatch.setenv(_CREDENTIAL_KEY, "a-different-shell-value")
    assert _kept_container(workspace) is None
    monkeypatch.delenv(_CREDENTIAL_KEY)

    # A drifted non-`localEnv` key or another image is not current.
    fixture.state["Config"]["Env"][1] = "BOOLEY_DIR=/elsewhere"
    fixture.place()
    assert _kept_container(workspace) is None
    fixture.state["Config"]["Env"][1] = "BOOLEY_DIR=/booley"
    fixture.place()
    assert _kept_container(workspace) == container_id
    other_image = RefreshImage("sha256:" + "e" * 64, None, None, False)
    assert _kept_container(workspace, other_image) is None


def test_refresh_keeps_licensed_sandbox_only_with_running_relay(
    workspace, project_sandbox_resolution, monkeypatch
):
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    fixture = project_sandbox_resolution
    fixture.issuance.license_profile = "site"
    # The running Sandbox carries the licensed issuance's labels.
    fixture.state["Config"]["Labels"].update(
        label.split("=", 1) for label in runtime_spec.labels(fixture.issuance)
    )
    fixture.spec = dc_replace(fixture.spec, labels=dict(fixture.state["Config"]["Labels"]))
    fixture.place()
    monkeypatch.setattr(runtime_spec, "requested_license", lambda *_a, **_k: _LICENSE_PROFILE)
    issued, name = fixture.issuance.relay_image_id, sr.session_container_name(workspace)
    fixture.fake.images[issued] = {"Id": issued}
    _healthy_relay(fixture.fake, workspace, name, fixture.issuance)

    assert _kept_container(workspace) == fixture.state["Id"]

    # A stopped (or otherwise drifted) relay makes the matching Sandbox not current.
    relay = _relay(workspace).relay_container
    fixture.fake.answer(f"inspect {relay} {{{{.State.Health.Status}}}}", stdout="unhealthy")
    assert _kept_container(workspace) is None


def _refresh_request(fake: FakeDocker, workspace: Path, *, licensed: bool) -> sandbox_up.UpRequest:
    """A reissued spec, and a fake that runs the replacement Sandbox the refresh transaction wants."""
    spec = _ISSUED_SPECS[workspace.resolve()]
    name = sr.session_container_name(workspace)
    issuance = _test_issuance(workspace)
    issuance.image_id = _REFRESH_IMAGE_ID
    issuance.license_profile = "site" if licensed else None
    fake.images[spec.image] = {"Id": _REFRESH_IMAGE_ID}
    replacement = _sandbox_state(workspace)
    replacement.update(Id="new-id", Image=_REFRESH_IMAGE_ID)
    replacement["Config"]["Labels"].update(
        label.split("=", 1) for label in runtime_spec.labels(issuance)
    )
    fake.after_run = _record(replacement)
    profile = _LICENSE_PROFILE if licensed else None
    labels = runtime_spec.labels(issuance)
    return sandbox_up.UpRequest(spec, issuance, profile, name, labels, _relay(workspace))


def test_refresh_transaction_provisions_relay_for_new_issuance(workspace, started, monkeypatch):
    from booley.eda.provisioning.licensing.flexnet_docker import RELAY_IMAGE

    request = _refresh_request(started, workspace, licensed=True)
    # The tag has moved since issuance, so only the issued ID passes.
    issued = request.issuance.relay_image_id
    started.images[issued] = {"Id": issued}
    started.images[RELAY_IMAGE] = {"Id": "sha256:" + "b" * 64}
    _provisionable_relay(started, workspace)
    _healthy_relay(started, workspace, request.name, request.issuance)

    sandbox_up.run_up_transaction(
        workspace, request, rebuild=False, expected_image_id=_REFRESH_IMAGE_ID
    )

    assert sr.refresh_container_id(workspace) == "new-id"
    calls = started.calls
    relay = _relay(workspace)
    # Relay first, then the Sandbox, then the exact topology check.
    (provisioned,) = [i for i, call in enumerate(calls) if call[:2] == ["container", "run"]]
    created = next(i for i, call in enumerate(calls) if call[0] == "run")
    network = ["network", "inspect", relay.private_network, "--format", "{{json .}}"]
    joined = [
        "container",
        "inspect",
        request.name,
        "--format",
        "{{json .NetworkSettings.Networks}}",
    ]
    assert provisioned < created < calls.index(network, created)
    assert joined in calls[created:]
    assert {request.issuance.relay_image_id, *request.labels} <= set(calls[provisioned])


# ---------------------------------------------------------------------------
# _run timeout contract (real processes, no Docker needed)
# ---------------------------------------------------------------------------
# `_run` is the module's only process runner, and every public entry passes it a Docker
# argv; these tests run real non-Docker processes through it, so they call it directly.


def test_run_timeout_kills_the_tree_and_returns_promptly(tmp_path, monkeypatch):
    """A timed call ends with ``TimeoutExpired`` soon and leaves no descendant running."""
    with heartbeat_tree(tmp_path) as paths:
        argv = parent_argv(tmp_path, sys.executable, paths, "live")
        started = start_deadline_after_tree_start(monkeypatch, paths)
        with pytest.raises(subprocess.TimeoutExpired):
            sr.run_argv(argv, timeout=scaled(2))
        elapsed = time.monotonic() - started[0]
        assert elapsed < scaled(25), f"run_argv hung {elapsed:.1f}s on a pipe held by a grandchild"
        assert wait_until_heartbeat_stops(paths["heartbeat"]), (
            "grandchild still running after the timeout"
        )


def test_run_keeps_its_result_contract():
    """Timed and untimed calls return text, return non-zero exits, and raise on a missing program."""
    for timeout in (None, hang_guard_s()):
        ok = sr.run_argv(
            [sys.executable, "-c", "import sys; print('out'); print('err', file=sys.stderr)"],
            timeout=timeout,
        )
        assert (ok.returncode, ok.stdout.strip(), ok.stderr.strip()) == (0, "out", "err"), timeout
        failed = sr.run_argv([sys.executable, "-c", "raise SystemExit(3)"], timeout=timeout)
        assert failed.returncode == 3, timeout
        with pytest.raises(FileNotFoundError):
            sr.run_argv(["booley-no-such-program-3858"], timeout=timeout)
        env = {**os.environ, "BOOLEY_TEST_3858": "seen"}
        argv = session_argv.DockerRunArgv(
            [sys.executable, "-c", "import os; print(os.environ['BOOLEY_TEST_3858'])"], env
        )
        assert sr.run_argv(argv, timeout=timeout).stdout.strip() == "seen", timeout


@pytest.mark.parametrize("key", ["ANTHROPIC_API_KEY", "OPENAI_API_KEY"])
@pytest.mark.parametrize("running", [True, False], ids=["running", "stopped"])
def test_sandbox_holding_an_api_key_is_entered_from_a_shell_without_it(
    workspace: Path, attached: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, key, running
) -> None:
    spec = json.loads(dc.devcontainer_path(workspace).read_text(encoding="utf-8"))
    spec["remoteEnv"]["BOOLEY_AGENT_APP"] = "claude" if key == "ANTHROPIC_API_KEY" else "codex"
    spec["remoteEnv"][dc.AGENT_CLIS_ENV] = "claude=api_key,codex=api_key"
    spec["remoteEnv"][key] = "${localEnv:" + key + "}"
    _write_spec(workspace, spec)
    state = _sandbox_state(workspace, running=running)
    env = state["Config"]["Env"]
    env[env.index(f"{key}=${{localEnv:{key}}}")] = f"{key}=SYNTHETIC_HELD"
    _place(attached.docker, sr.session_container_name(workspace), state)
    monkeypatch.delenv(key, raising=False)

    assert sr.enter(workspace, ["hostname"], tty=False) == 0
    assert sr.validate(workspace) == "current-spec"
    monkeypatch.setenv(key, "SYNTHETIC_HELD")
    assert sr.enter(workspace, ["hostname"], tty=False) == 0
    monkeypatch.setenv(key, "SYNTHETIC_OTHER")
    with pytest.raises(sr.SessionError, match="does not match the current host issuance"):
        sr.enter(workspace, ["hostname"], tty=False)


@pytest.mark.parametrize(
    ("policy", "forwarded", "warns"),
    [("api_key", False, True), ("api_key", True, False), ("subscription", False, False)],
)
def test_session_up_warns_when_an_exported_api_key_is_not_forwarded(
    workspace, project_sandbox_resolution, monkeypatch, caplog, policy, forwarded, warns
):
    fixture = project_sandbox_resolution
    fixture.spec = dc_replace(
        fixture.spec,
        agent_app="codex",
        cli_policies={"codex": "subscription", "claude": policy},
        forwarded_env_keys=("ANTHROPIC_API_KEY",) if forwarded else (),
    )
    fixture.state["Config"]["Env"] = [
        item
        for item in fixture.state["Config"]["Env"]
        if not item.startswith(f"{_CREDENTIAL_KEY}=")
    ]
    if forwarded:
        fixture.state["Config"]["Env"].append("ANTHROPIC_API_KEY=SYNTHETIC_KEY")
    fixture.place()
    monkeypatch.setenv("ANTHROPIC_API_KEY", "SYNTHETIC_KEY")
    with caplog.at_level("WARNING", logger=sr.logger.name):
        assert not sr.ensure(workspace, ui=False).started
    warned = [r.getMessage() for r in caplog.records if "ANTHROPIC_API_KEY" in r.getMessage()]
    assert [("`booley init`" in message) for message in warned] == [True] * warns


def test_stopped_gateway_sandbox_without_exports_is_refused_by_name(
    workspace: Path, attached: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    spec = json.loads(dc.devcontainer_path(workspace).read_text(encoding="utf-8"))
    spec["remoteEnv"].update({"BOOLEY_AGENT_CLIS": _GATEWAY_RECORD, **_GATEWAY_REFS})
    _write_spec(workspace, spec)
    name = sr.session_container_name(workspace)
    _place(attached.docker, name, _sandbox_state(workspace, running=False))
    _export_gateway(monkeypatch, BOOLEY_GATEWAY_URL=None)

    with pytest.raises(sr.SessionError, match="BOOLEY_GATEWAY_URL is not set"):
        sr.ensure(workspace, ui=False)
    assert not any(call[0] == "start" for call in attached.docker.calls)


def _real_issued_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, toml: str | None = None
) -> tuple[Path, FakeDocker]:
    """Create a real issuable Project with FakeDocker and real running-sandbox selection."""
    project = tmp_path / "project"
    (project / ".booley").mkdir(parents=True)
    if toml is not None:
        (project / ".booley" / "booley.toml").write_bytes(toml.encode("utf-8"))
    reset_cache()
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    image = sandbox_image("sha256:image")
    images = {dc.SANDBOX_IMAGE: image, project_image.project_image_name(project): image}
    docker = install_fake_docker(tmp_path / "docker-bin", monkeypatch, {}, images=images)
    docker.networks[dc.EGRESS_NETWORK] = {}
    executable = install_trusted_validator(tmp_path, monkeypatch)
    monkeypatch.setenv("PATH", os.pathsep.join((str(executable.parent), str(docker.path.parent))))
    # Restores real Docker container selection over the autouse stub.
    monkeypatch.setattr(
        _session_admission_mod, "running_project_sandboxes", real_running_project_sandboxes
    )
    return project, docker


def _keep_guard_images(image_id: str, *, allow_reissue: bool = False):
    from tests.runtime.test_session_issuance import _HeldImages

    images = _HeldImages(image_id)
    images.spec_is_current = lambda _root: not allow_reissue  # type: ignore[method-assign]
    if not allow_reissue:
        images.reissue = Mock(side_effect=RuntimeError("reissue-attempted"))  # type: ignore[method-assign]
    return images


def test_runtime_and_refresh_execute_from_private_store_sandbox_spec(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    """Session runtime, sandbox_up, and session_refresh execute from PrivateStore SandboxSpec."""
    request.addfinalizer(reset_cache)
    project, docker = _real_issued_project(tmp_path, monkeypatch)
    _spec, spec_path, stamp = issue_project(project)
    spec_path.unlink()
    assert sr.validate(project) == stamp.spec_sha256
    name = sr.up(project)
    assert f"BOOLEY_SPEC_DIGEST={stamp.spec_sha256}" in docker.containers[name]["Env"]
    assert sr.ensure(project, ui=False) == sr.EnsureResult(name, False)
    assert sr.validate(project) == stamp.spec_sha256
    kept = session_refresh.refresh(project, _keep_guard_images(stamp.image_id))
    assert (kept.outcome, kept.container_id) == ("kept", docker.containers[name].get("Id", name))
    assert (
        session_refresh.refresh(
            project, _keep_guard_images(stamp.image_id, allow_reissue=True)
        ).outcome
        == "replaced"
    )
    digest = runtime_spec.validate_issued(project).issuance.spec_sha256
    assert f"BOOLEY_SPEC_DIGEST={digest}" in docker.containers[name]["Env"]
    with pytest.raises(TypeError, match="workspace is required"):
        sr.container_matches_issuance(
            name, runtime_spec.validate_issued(project).issuance, spec={}
        )  # type: ignore[call-overload]


def _refuse(match: str, *calls: Callable[[], object]) -> None:
    for call in calls:
        with pytest.raises(sr.SessionError, match=match):
            call()


def _assert_resume_refused(project: Path, image_id: str, docker: FakeDocker, name: str) -> None:
    _refuse(
        "does not match the current host issuance",
        lambda: sr.up(project),
        lambda: sr.enter(project, ["true"], tty=False),
        lambda: sr.validate(project),
    )
    _refuse(
        "reissue-attempted", lambda: session_refresh.refresh(project, _keep_guard_images(image_id))
    )
    assert name in docker.containers


def _check_env_or_gateway_case(
    case: str, project: Path, image_id: str, docker: FakeDocker, name: str, mp: pytest.MonkeyPatch
) -> None:
    if case == "mismatched-exported-env":
        mp.setenv("CLAUDE_CODE_OAUTH_TOKEN", "SYNTHETIC_NEW")
        _assert_resume_refused(project, image_id, docker, name)
        (project / ".booley" / "booley.toml").write_bytes(
            b'[agent]\nprovider = "claude"\nauth = "api_key"\n'
        )
        reset_cache()
        mp.setenv("ANTHROPIC_API_KEY", "SYNTHETIC_KEY")
        issue_project(project)[1].unlink()
        docker.containers.pop(name, None)
        mp.delenv("ANTHROPIC_API_KEY")
        before = sum(1 for c in docker.calls if c[:1] == ["run"])
        _refuse("API-key policy requires the launching process credential", lambda: sr.up(project))
        assert sum(1 for c in docker.calls if c[:1] == ["run"]) == before
        return
    mp.delenv("BOOLEY_GATEWAY_URL")
    mp.delenv("BOOLEY_GATEWAY_TOKEN")
    entries = (
        lambda: sr.up(project),
        lambda: sr.ensure(project, ui=False),
        lambda: sr.enter(project, ["true"], tty=False),
    )
    _refuse("BOOLEY_GATEWAY_URL is not set", *entries)
    _refuse("does not match the current host issuance", lambda: sr.validate(project))
    _refuse(
        "BOOLEY_GATEWAY_URL",
        lambda: session_refresh.refresh(project, _keep_guard_images(image_id, allow_reissue=True)),
    )
    assert name in docker.containers and docker.containers[name].get("Running", True)
    docker.containers[name] = docker.containers[name] | {"Running": False}
    _refuse("BOOLEY_GATEWAY_URL is not set", *entries)


def _check_wrong_container_id_case(
    project: Path, image_id: str, docker: FakeDocker, name: str
) -> None:
    from booley.core import docker_cli

    cid = docker.containers[name].get("Id", name)
    doc = docker_cli.inspect(_session_ops.docker_runner, "container", cid, timeout=hang_guard_s())
    issued = runtime_spec.validate_issued(project)
    assert not sr.container_matches_issuance(
        cid, issued.issuance, spec=issued.spec, expected_id="wrong-id"
    )
    changed = copy.deepcopy(doc)
    changed["Id"] = "wrong-id"
    for match, call in (
        ("does not match the current host issuance", lambda: sr.ensure(project, ui=False)),
        (
            "does not match the current host issuance",
            lambda: sr.enter(project, ["true"], tty=False),
        ),
        ("does not match the current host issuance", lambda: sr.validate(project)),
        (
            "reissue-attempted",
            lambda: session_refresh.refresh(project, _keep_guard_images(image_id)),
        ),
    ):
        docker.answer_in_turn(
            "container inspect",
            "{{json .}}",
            answers=[(0, json.dumps(d), "") for d in (doc, doc, changed)],
        )
        _refuse(match, call)


@pytest.mark.parametrize(
    "case",
    [
        "mismatched-exported-env",
        "missing-gateway-on-resume",
        "unexpected-writable-mount",
        "elevated-host-settings",
        "wrong-container-id",
    ],
)
def test_runtime_creation_and_resume_admission_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest, case: str
) -> None:
    """Creation and resume enforce PrivateStore SandboxSpec admission parity."""
    request.addfinalizer(reset_cache)
    toml = (
        '[agent]\nclis = ["claude", "codex"]\n[agent.auth]\nclaude = "subscription"\ncodex = "gateway"\n'
        if case == "missing-gateway-on-resume"
        else None
    )
    project, docker = _real_issued_project(tmp_path, monkeypatch, toml=toml)
    if case == "mismatched-exported-env":
        monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "SYNTHETIC_OLD")
    elif case == "missing-gateway-on-resume":
        monkeypatch.setenv("BOOLEY_GATEWAY_URL", "https://gateway.invalid")
        monkeypatch.setenv("BOOLEY_GATEWAY_TOKEN", "SYNTHETIC_GW_TOKEN")
    _spec, spec_path, stamp = issue_project(
        project, **({"agent_app": "claude"} if case == "mismatched-exported-env" else {})
    )
    spec_path.unlink()
    name = sr.up(project)
    assert sr.validate(project) == stamp.spec_sha256 and not sr.ensure(project, ui=False).started
    if case in {"mismatched-exported-env", "missing-gateway-on-resume"}:
        _check_env_or_gateway_case(case, project, stamp.image_id, docker, name, monkeypatch)
    elif case == "unexpected-writable-mount":
        rec, orig = docker.containers[name], copy.deepcopy(docker.containers[name]["Mounts"])
        extra = {"Type": "bind", "Source": str(tmp_path), "Destination": "/extra", "RW": True}
        rw = [
            m | ({"RW": True} if m["Destination"] == "/work/.devcontainer" else {}) for m in orig
        ]
        for mounts in (rw, [*orig, extra]):
            docker.containers[name] = rec | {"Mounts": mounts}
            _assert_resume_refused(project, stamp.image_id, docker, name)
    elif case == "elevated-host-settings":
        rec, base = docker.containers[name], copy.deepcopy(docker.containers[name]["HostConfig"])
        for key, val in (
            ("Init", False),
            ("UTSMode", "host"),
            ("NetworkMode", "host"),
            ("Privileged", True),
            ("CapAdd", ["SYS_PTRACE"]),
        ):
            docker.containers[name] = rec | {"HostConfig": base | {key: val}}
            _assert_resume_refused(project, stamp.image_id, docker, name)
    else:
        _check_wrong_container_id_case(project, stamp.image_id, docker, name)
