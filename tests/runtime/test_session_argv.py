"""Tests for session_argv: the Session spec -> ``docker run`` argv translation."""

from __future__ import annotations

import copy
from collections.abc import Mapping
from pathlib import Path
from types import MappingProxyType
from typing import Any

import pytest
from tests.fake_docker_executable import install_fake_docker
from tests.host_platform_fake import use_windows_paths
from tests.subprocess_budget import run_bounded_child
from tests.time_budget import hang_guard_s

from booley.audit import resource_policy
from booley.config import gateway
from booley.core import docker_cli
from booley.runtime import auth_token, sandbox_spec
from booley.runtime.platform_paths import docker_mount_path
from booley.runtime.sandbox_spec import BindMount, SandboxSpec, VolumeMount
from booley.runtime.session import session_argv, session_runtime


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    ws = tmp_path / "i2c"
    ws.mkdir()
    return ws


def _flag_values(argv: list[str], flag: str) -> list[str]:
    return [argv[i + 1] for i, a in enumerate(argv) if a == flag]


def test_only_the_typed_launch_translation_remains() -> None:
    names = {"substitute", "docker_run_argv", "DockerRunArgv", "exec_argv", "hook_argv"}
    assert not names & vars(session_runtime).keys()
    retired = {
        "LOCAL_ENV_RE",
        "substitute",
        "docker_run_argv",
        "allowed_credential_keys",
        "require_forwarded_gateway",
    }
    assert not retired & vars(session_argv).keys()


class TestExecArgv:
    @pytest.mark.parametrize(
        ("tty", "env", "expected"),
        [
            # F-43a: only the non-tty branch lacked TERM, and only it gets a value.
            pytest.param(False, None, ["-e", "TERM=dumb", "-i"], id="non-tty-dumb-term"),
            # `docker exec -t` sets TERM itself; a forwarded host TERM has no terminfo in the image.
            pytest.param(True, None, ["-t", "-i"], id="tty-leaves-term"),
            pytest.param(
                True, {"BOOLEY_TEST": "bad"}, ["-t", "-e", "BOOLEY_TEST=bad", "-i"], id="env"
            ),
        ],
    )
    def test_terminal_and_environment_flags(
        self, tty: bool, env: dict[str, str] | None, expected: list[str]
    ) -> None:
        argv = session_argv.exec_argv("c1", ["echo", "hi"], tty=tty, env=env)

        assert argv == ["docker", "exec", *expected, "c1", "echo", "hi"]

    def test_tty_never_forwards_an_exotic_host_term(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("TERM", "xterm-kitty")

        assert session_argv.exec_argv("c1", ["ls"], tty=True) == [
            "docker",
            "exec",
            "-t",
            "-i",
            "c1",
            "ls",
        ]


_IMAGE_ID = "sha256:" + "a" * 64
_CONTAINER_ID = "cid-6782"


def _isolate_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    for key in (*auth_token.CREDENTIAL_ENV_KEYS, *gateway.GATEWAY_ENV_KEYS):
        monkeypatch.delenv(key, raising=False)


def _typed_spec(workspace: Path, **overrides: Any) -> SandboxSpec:
    defaults: dict[str, Any] = {
        "image": "booley-sandbox:test",
        "workspace_folder": "/work",
        "remote_user": "agent",
        "agent_app": "claude",
        "cli_policies": {"claude": "subscription"},
        "network": sandbox_spec.EGRESS_NETWORK,
        "extra_networks": ("booley-license",),
        "memory": "8g",
        "memory_swap": "8g",
        "pids_limit": sandbox_spec.SESSION_PIDS_LIMIT,
        "bind_mounts": (
            BindMount(source=docker_mount_path(workspace), target="/work"),
            BindMount(
                source=docker_mount_path(workspace / ".booley"),
                target="/work/.booley",
                readonly=True,
            ),
        ),
        "volume_mounts": (
            VolumeMount(source="booley-claude-state-i2c", target="/home/agent/.claude"),
        ),
        "env": {
            "BOOLEY_DIR": "/work/.booley",
            "LITERAL": "${localWorkspaceFolder}/${localEnv:HOME}",
        },
        "labels": {docker_cli.ROLE_LABEL: "interactive", "booley.spec-digest": "abc123"},
    }
    return SandboxSpec(**{**defaults, **overrides})


def _matching_state(spec: SandboxSpec, *, extra_env: list[str] | None = None) -> dict[str, Any]:
    env = [f"{k}={v}" for k, v in sorted(spec.env.items())] + (extra_env or [])
    mounts = [
        {"Type": "bind", "Source": m.source, "Destination": m.target, "RW": not m.readonly}
        for m in spec.bind_mounts
    ] + [
        {"Type": "volume", "Name": m.source, "Destination": m.target, "RW": True}
        for m in spec.volume_mounts
    ]
    return {
        "Id": _CONTAINER_ID,
        "Image": _IMAGE_ID,
        "State": {"Running": True},
        "Config": {
            "Image": spec.image,
            "User": spec.remote_user,
            "WorkingDir": spec.workspace_folder,
            "Labels": {**dict(spec.labels), "org.opencontainers.image.title": "booley"},
            "Env": env or None,
            "ExposedPorts": {},
        },
        "HostConfig": {
            "Init": True,
            "CapAdd": None,
            "CapDrop": list(spec.cap_drop),
            "SecurityOpt": list(spec.security_opt),
            "Privileged": False,
            "PidMode": "",
            "IpcMode": "private",
            "UsernsMode": "",
            "UTSMode": "",
            "NetworkMode": spec.network,
            "Devices": [],
            "DeviceRequests": None,
            "PortBindings": {},
            "PublishAllPorts": False,
            "PidsLimit": spec.pids_limit,
            "Memory": 8 * 1024**3 if spec.memory == "8g" else 0,
            "MemorySwap": 8 * 1024**3 if spec.memory_swap == "8g" else 0,
        },
        "NetworkSettings": {"Networks": {net: {} for net in spec.networks}},
        "Mounts": mounts,
    }


def test_launch_ignores_leftover_claude_token_and_forwards_export(
    workspace: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_env(monkeypatch, tmp_path)
    legacy = tmp_path / "xdg" / "booley" / "claude-oauth-token"
    legacy.parent.mkdir(parents=True)
    legacy.write_bytes(b"SYNTHETIC_STORED_TOKEN\n")
    spec = _typed_spec(workspace, forwarded_env_keys=("CLAUDE_CODE_OAUTH_TOKEN",))

    argv = session_argv.docker_run_argv_from_spec(spec, "c1")
    assert argv.environment["CLAUDE_CODE_OAUTH_TOKEN"] == ""

    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "SYNTHETIC_EXPORTED_TOKEN")
    argv = session_argv.docker_run_argv_from_spec(spec, "c1")
    assert argv.environment["CLAUDE_CODE_OAUTH_TOKEN"] == "SYNTHETIC_EXPORTED_TOKEN"


_POLICY = "credential environment violates Sandbox policy"
_MISSING_ANTHROPIC = (
    r"^API-key policy requires ANTHROPIC_API_KEY, which is not set in this "
    r"environment; export ANTHROPIC_API_KEY and retry$"
)
_MISSING_OPENAI = (
    r"^API-key policy requires OPENAI_API_KEY, which is not set in this "
    r"environment; export OPENAI_API_KEY and retry$"
)
_UNFORWARDED_ANTHROPIC = (
    r"^API-key policy requires ANTHROPIC_API_KEY, which this Sandbox spec does not "
    r"forward; refresh the Sandbox$"
)
_UNFORWARDED_OPENAI = (
    r"^API-key policy requires OPENAI_API_KEY, which this Sandbox spec does not "
    r"forward; refresh the Sandbox$"
)
_GATEWAY_KEYS = (gateway.GATEWAY_URL_ENV, gateway.GATEWAY_TOKEN_ENV)


def _gateway_overrides(*forwarded: str) -> dict[str, Any]:
    return {
        "agent_app": "codex",
        "cli_policies": {"codex": gateway.GATEWAY_AUTH},
        "forwarded_env_keys": forwarded,
    }


class TestDockerRunArgvFromSpec:
    def test_serializes_spec_flags_verbatim_without_template_substitution(
        self, workspace: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _isolate_env(monkeypatch, tmp_path)
        argv = session_argv.docker_run_argv_from_spec(_typed_spec(workspace), "booley-session-i2c")

        assert argv[:5] == ["docker", "run", "-d", "--name", "booley-session-i2c"]
        assert argv[-3:] == ["booley-sandbox:test", "sleep", "infinity"]
        assert "--init" in argv
        assert _flag_values(argv, "--user") == ["agent"]
        assert _flag_values(argv, "--workdir") == ["/work"]
        assert _flag_values(argv, "--network") == [sandbox_spec.EGRESS_NETWORK, "booley-license"]
        assert _flag_values(argv, "--cap-drop") == ["ALL"]
        assert _flag_values(argv, "--security-opt") == ["no-new-privileges:true"]
        assert _flag_values(argv, "--pids-limit") == [str(sandbox_spec.SESSION_PIDS_LIMIT)]
        assert _flag_values(argv, "--memory") == ["8g"]
        assert _flag_values(argv, "--memory-swap") == ["8g"]
        assert _flag_values(argv, "--label") == [
            f"{docker_cli.ROLE_LABEL}=interactive",
            "booley.spec-digest=abc123",
        ]
        assert _flag_values(argv, "--mount") == [
            f"source={docker_mount_path(workspace)},target=/work,type=bind",
            f"source={docker_mount_path(workspace / '.booley')},target=/work/.booley,type=bind,readonly",
            "source=booley-claude-state-i2c,target=/home/agent/.claude,type=volume",
        ]
        assert _flag_values(argv, "-e") == [
            "BOOLEY_DIR=/work/.booley",
            "LITERAL=${localWorkspaceFolder}/${localEnv:HOME}",
        ]
        unlimited = session_argv.docker_run_argv_from_spec(
            _typed_spec(workspace, memory="", memory_swap=""), "booley-session-unlimited"
        )
        assert "--memory" not in unlimited and "--memory-swap" not in unlimited

    @pytest.mark.parametrize(
        ("name", "overrides"),
        [
            ("   ", {}),
            ("c1", {"image": "   "}),
            ("c1", {"image": "--privileged"}),
            ("c1", {"init": False}),
            ("c1", {"cap_drop": ()}),
            ("c1", {"security_opt": ()}),
            ("c1", {"network": "host"}),
            ("c1", {"extra_networks": ("container:other",)}),
            ("c1", {"memory": "bogus", "memory_swap": ""}),
            ("c1", {"memory": "8g", "memory_swap": "bad"}),
            ("c1", {"bind_mounts": (BindMount(source="/a,readonly", target="/work"),)}),
            ("c1", {"bind_mounts": (BindMount(source="relative/dir", target="/work"),)}),
            (
                "c1",
                {
                    "bind_mounts": (BindMount(source="/a", target="/work"),),
                    "volume_mounts": (VolumeMount(source="vol", target="/work/"),),
                },
            ),
        ],
    )
    def test_rejects_weakened_hardening_or_invalid_limits(
        self, workspace: Path, name: str, overrides: dict[str, Any]
    ) -> None:
        with pytest.raises(session_argv.SessionError):
            session_argv.docker_run_argv_from_spec(_typed_spec(workspace, **overrides), name)

    def test_memory_parser_agrees_with_resource_policy(
        self, workspace: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _isolate_env(monkeypatch, tmp_path)
        for valid in ("8g", "512M", "2048"):
            assert resource_policy.parse_memory_limit(valid) is not None, valid
            session_argv.docker_run_argv_from_spec(
                _typed_spec(workspace, memory=valid, memory_swap=valid), "c1"
            )
        for invalid in ("8 gigs", "8 g", " 8g ", "0", "0g", "08g"):
            assert resource_policy.parse_memory_limit(invalid) is None, invalid
            with pytest.raises(session_argv.SessionError):
                session_argv.docker_run_argv_from_spec(
                    _typed_spec(workspace, memory=invalid, memory_swap=""), "c1"
                )

    def test_forwards_permitted_secrets_via_child_env_only(
        self, workspace: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _isolate_env(monkeypatch, tmp_path)
        stored = tmp_path / "xdg" / "booley" / "openai-api-key"
        stored.parent.mkdir(parents=True, exist_ok=True)
        stored.write_bytes(b"SYNTHETIC_STORED_CODEX_KEY\n")
        monkeypatch.setenv("OPENAI_API_KEY", "   ")
        monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "SYNTHETIC_CLAUDE_TOK")
        monkeypatch.setenv(gateway.GATEWAY_URL_ENV, "https://gw.example.test")
        monkeypatch.setenv(gateway.GATEWAY_TOKEN_ENV, "SYNTHETIC_GW_TOK")

        spec = _typed_spec(
            workspace,
            agent_app="codex",
            cli_policies={"claude": "subscription", "codex": "api_key"},
            forwarded_env_keys=("CLAUDE_CODE_OAUTH_TOKEN", "OPENAI_API_KEY"),
        )
        argv = session_argv.docker_run_argv_from_spec(spec, "c1")
        assert {"CLAUDE_CODE_OAUTH_TOKEN", "OPENAI_API_KEY"} <= set(_flag_values(argv, "-e"))
        assert "SYNTHETIC_CLAUDE_TOK" not in str(argv)
        assert "SYNTHETIC_STORED_CODEX_KEY" not in str(argv)
        assert argv.environment["CLAUDE_CODE_OAUTH_TOKEN"] == "SYNTHETIC_CLAUDE_TOK"
        assert argv.environment["OPENAI_API_KEY"] == "SYNTHETIC_STORED_CODEX_KEY"

        gw_spec = _typed_spec(
            workspace,
            agent_app="codex",
            cli_policies={"codex": gateway.GATEWAY_AUTH},
            forwarded_env_keys=(gateway.GATEWAY_URL_ENV, gateway.GATEWAY_TOKEN_ENV),
        )
        gw_argv = session_argv.docker_run_argv_from_spec(gw_spec, "c2")
        assert gateway.GATEWAY_TOKEN_ENV in _flag_values(gw_argv, "-e")
        assert "SYNTHETIC_GW_TOK" not in str(gw_argv)
        assert gw_argv.environment[gateway.GATEWAY_TOKEN_ENV] == "SYNTHETIC_GW_TOK"

        monkeypatch.delenv(gateway.GATEWAY_TOKEN_ENV, raising=False)
        monkeypatch.setenv(gateway.GATEWAY_TOKEN_COMMAND_ENV, "print-token")
        gw_cmd_spec = _typed_spec(
            workspace,
            agent_app="codex",
            cli_policies={"codex": gateway.GATEWAY_AUTH},
            forwarded_env_keys=(gateway.GATEWAY_URL_ENV, gateway.GATEWAY_TOKEN_COMMAND_ENV),
        )
        gw_cmd_argv = session_argv.docker_run_argv_from_spec(gw_cmd_spec, "c3")
        assert gateway.GATEWAY_TOKEN_COMMAND_ENV in _flag_values(gw_cmd_argv, "-e")
        assert gw_cmd_argv.environment[gateway.GATEWAY_TOKEN_COMMAND_ENV] == "print-token"

        # A missing key for the non-default Codex must not block the whole Sandbox.
        monkeypatch.setenv("ANTHROPIC_API_KEY", "SYNTHETIC_ANTHROPIC")
        monkeypatch.delenv("OPENAI_API_KEY")
        stored.unlink()
        both = _typed_spec(
            workspace,
            cli_policies={"claude": "api_key", "codex": "api_key"},
            forwarded_env_keys=("ANTHROPIC_API_KEY", "OPENAI_API_KEY"),
        )
        both_argv = session_argv.docker_run_argv_from_spec(both, "c4")
        assert both_argv.environment["ANTHROPIC_API_KEY"] == "SYNTHETIC_ANTHROPIC"
        assert both_argv.environment["OPENAI_API_KEY"] == ""
        assert "SYNTHETIC_ANTHROPIC" not in str(both_argv)

    @pytest.mark.parametrize(
        ("overrides", "env_set", "literal_key", "message"),
        [
            pytest.param({}, {}, "OPENAI_API_KEY", _POLICY, id="literal-api-key"),
            pytest.param({}, {}, gateway.GATEWAY_TOKEN_ENV, _POLICY, id="literal-gateway-value"),
            pytest.param(
                {"forwarded_env_keys": ("ANTHROPIC_API_KEY",)},
                {},
                None,
                _POLICY,
                id="unlisted-key",
            ),
            pytest.param(
                {"forwarded_env_keys": (gateway.GATEWAY_URL_ENV,)},
                {},
                None,
                _POLICY,
                id="gateway-key-without-gateway-policy",
            ),
            pytest.param(
                _gateway_overrides(gateway.GATEWAY_URL_ENV),
                {},
                None,
                _POLICY,
                id="no-token-source-issued",
            ),
            pytest.param(
                _gateway_overrides(*_GATEWAY_KEYS),
                {},
                None,
                "BOOLEY_GATEWAY_URL is not set",
                id="gateway-url-unset",
            ),
            pytest.param(
                _gateway_overrides(*_GATEWAY_KEYS),
                {gateway.GATEWAY_URL_ENV: "http://bad.example", gateway.GATEWAY_TOKEN_ENV: "tok"},
                None,
                "BOOLEY_GATEWAY_URL",
                id="invalid-gateway-url",
            ),
            pytest.param(
                _gateway_overrides(*_GATEWAY_KEYS),
                {
                    gateway.GATEWAY_URL_ENV: "https://gw.example.test",
                    gateway.GATEWAY_TOKEN_COMMAND_ENV: "print-token",
                },
                None,
                "BOOLEY_GATEWAY_TOKEN is not set",
                id="other-token-source",
            ),
            pytest.param(
                _gateway_overrides(*_GATEWAY_KEYS),
                {
                    gateway.GATEWAY_URL_ENV: "https://gw.example.test",
                    gateway.GATEWAY_TOKEN_ENV: "tok",
                    gateway.GATEWAY_TOKEN_COMMAND_ENV: "print-token",
                },
                None,
                "exactly one",
                id="both-token-sources-exported",
            ),
            pytest.param(
                _gateway_overrides(*_GATEWAY_KEYS, gateway.GATEWAY_TOKEN_COMMAND_ENV),
                {},
                None,
                _POLICY,
                id="both-token-sources-issued",
            ),
            pytest.param(
                _gateway_overrides(*_GATEWAY_KEYS, gateway.GATEWAY_MODEL_ENV),
                {},
                None,
                _POLICY,
                id="unforwardable-gateway-key",
            ),
            pytest.param(
                {"cli_policies": {"claude": "api_key"}},
                {},
                None,
                _MISSING_ANTHROPIC,
                id="api-key-not-forwarded",
            ),
            pytest.param(
                {"cli_policies": {"claude": "api_key"}},
                {"ANTHROPIC_API_KEY": "SYNTHETIC_LATE_KEY"},
                None,
                _UNFORWARDED_ANTHROPIC,
                id="late-claude-export",
            ),
            pytest.param(
                {"agent_app": "codex", "cli_policies": {"codex": "api_key"}},
                {"OPENAI_API_KEY": "SYNTHETIC_LATE_KEY"},
                None,
                _UNFORWARDED_OPENAI,
                id="late-codex-export",
            ),
            pytest.param(
                {
                    "cli_policies": {"claude": "api_key"},
                    "forwarded_env_keys": ("ANTHROPIC_API_KEY",),
                },
                {"ANTHROPIC_API_KEY": "  "},
                None,
                _MISSING_ANTHROPIC,
                id="blank-api-key",
            ),
            pytest.param(
                {"agent_app": "codex", "cli_policies": {"codex": "api_key"}},
                {},
                None,
                _MISSING_OPENAI,
                id="codex-api-key-missing",
            ),
        ],
    )
    def test_rejects_secret_env_violations_and_missing_credentials(
        self,
        workspace: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        overrides: dict[str, Any],
        env_set: dict[str, str],
        literal_key: str | None,
        message: str,
    ) -> None:
        _isolate_env(monkeypatch, tmp_path)
        for k, v in env_set.items():
            monkeypatch.setenv(k, v)
        spec = _typed_spec(workspace, **overrides)
        if literal_key:
            object.__setattr__(spec, "env", MappingProxyType({literal_key: "SYNTHETIC_LEAK"}))
        with pytest.raises(session_argv.SessionError, match=message):
            session_argv.docker_run_argv_from_spec(spec, "c1")


class TestContainerMatchesSandboxSpec:
    def test_admits_matching_container_including_fake_docker_round_trip(
        self, workspace: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _isolate_env(monkeypatch, tmp_path)
        fake = install_fake_docker(
            tmp_path / "docker-bin", monkeypatch, {}, images={"booley-sandbox:test": _IMAGE_ID}
        )
        spec = _typed_spec(workspace, env={}, forwarded_env_keys=())
        argv = session_argv.docker_run_argv_from_spec(spec, "booley-session-rt")
        result = run_bounded_child(argv, env=argv.environment)
        assert result.returncode == 0, result.stderr
        inspected = docker_cli.inspect(
            fake.runner, "container", "booley-session-rt", timeout=hang_guard_s()
        )
        assert session_argv.container_matches_sandbox_spec(inspected, spec, image_id=_IMAGE_ID)

        state = _matching_state(spec)
        state["HostConfig"]["SecurityOpt"] = ["no-new-privileges"]
        state["HostConfig"]["MemorySwap"] = -1
        assert session_argv.container_matches_sandbox_spec(
            state,
            spec,
            image_id=_IMAGE_ID,
            expected_id=_CONTAINER_ID,
            swap_limit_supported=lambda: False,
        )

    @pytest.mark.parametrize(
        ("spec_overrides", "mutate_state", "kwargs"),
        [
            ({}, None, {"expected_id": "different-id"}),
            ({}, lambda s: s["State"].__setitem__("Running", False), {}),
            ({}, None, {"image_id": "sha256:" + "b" * 64}),
            ({}, lambda s: s["Config"].__setitem__("Image", "other:latest"), {}),
            ({}, lambda s: s["Config"].__setitem__("User", "root"), {}),
            ({}, lambda s: s["Config"].__setitem__("WorkingDir", "/tmp"), {}),
            ({}, lambda s: s["Config"]["Labels"].pop("booley.spec-digest"), {}),
            ({}, lambda s: s["NetworkSettings"]["Networks"].__setitem__("bridge", {}), {}),
            ({}, lambda s: s["Mounts"][1].__setitem__("RW", True), {}),
            (
                {},
                lambda s: s["Mounts"].append(
                    {"Type": "bind", "Source": "/etc", "Destination": "/etc", "RW": False}
                ),
                {},
            ),
            ({}, lambda s: s["Mounts"][0].__setitem__("Source", "relative/path"), {}),
            ({}, lambda s: s["Mounts"][0].__setitem__("Source", "C:/ws/i2c"), {}),
            ({}, lambda s: s["Mounts"][0].__setitem__("Source", "\\ws\\i2c"), {}),
            ({}, lambda s: s["Mounts"][0].__setitem__("Source", "/work\x00evil"), {}),
            ({}, lambda s: s["Mounts"][2].__setitem__("Name", "other-volume"), {}),
            (
                {"memory": "", "memory_swap": ""},
                lambda s: s["HostConfig"].__setitem__("Memory", 0.0),
                {},
            ),
            (
                {"memory": "", "memory_swap": ""},
                lambda s: s["HostConfig"].__setitem__("Memory", "0"),
                {},
            ),
            ({}, lambda s: s["HostConfig"].__setitem__("PidsLimit", True), {}),
            ({}, lambda s: s["HostConfig"].__setitem__("PidsLimit", "2048"), {}),
            ({}, lambda s: s["HostConfig"].__setitem__("MemorySwap", 1024), {}),
            (
                {"memory": "8g", "memory_swap": "bad"},
                lambda s: s["HostConfig"].__setitem__("MemorySwap", -1),
                {"swap_limit_supported": lambda: False},
            ),
            (
                {
                    "bind_mounts": (BindMount(source="/a", target="/work"),),
                    "volume_mounts": (VolumeMount(source="vol", target="/work"),),
                },
                None,
                {},
            ),
        ],
    )
    def test_rejects_identity_topology_mount_and_limit_drift(
        self,
        workspace: Path,
        spec_overrides: dict[str, Any],
        mutate_state: Any,
        kwargs: dict[str, Any],
    ) -> None:
        spec = _typed_spec(workspace, **spec_overrides)
        state = _matching_state(spec)
        if mutate_state is not None:
            mutate_state(state)
        call_kwargs: dict[str, Any] = {"image_id": _IMAGE_ID, "expected_id": _CONTAINER_ID}
        call_kwargs.update(kwargs)
        assert not session_argv.container_matches_sandbox_spec(state, spec, **call_kwargs)

    @pytest.mark.parametrize(
        ("section", "key", "value"),
        [
            ("HostConfig", "Init", False),
            ("HostConfig", "CapAdd", ["SYS_PTRACE"]),
            ("HostConfig", "CapDrop", []),
            ("HostConfig", "Privileged", True),
            ("HostConfig", "PidMode", "host"),
            ("HostConfig", "IpcMode", "host"),
            ("HostConfig", "UsernsMode", "host"),
            ("HostConfig", "UTSMode", "host"),
            ("HostConfig", "NetworkMode", "host"),
            ("HostConfig", "NetworkMode", "container:other"),
            ("HostConfig", "Devices", [{"PathOnHost": "/dev/fuse"}]),
            ("HostConfig", "DeviceRequests", [{"Driver": "nvidia"}]),
            ("HostConfig", "PortBindings", {"80/tcp": []}),
            ("HostConfig", "PublishAllPorts", True),
            ("HostConfig", "SecurityOpt", ["seccomp=unconfined"]),
            ("Config", "ExposedPorts", {"80/tcp": {}}),
        ],
    )
    def test_rejects_elevated_host_settings(
        self, workspace: Path, section: str, key: str, value: Any
    ) -> None:
        spec = _typed_spec(workspace)
        state = _matching_state(spec)
        state[section][key] = value
        assert not session_argv.container_matches_sandbox_spec(state, spec, image_id=_IMAGE_ID)

    def test_resume_env_and_gateway_parity(
        self, workspace: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _isolate_env(monkeypatch, tmp_path)
        spec = _typed_spec(workspace, forwarded_env_keys=("CLAUDE_CODE_OAUTH_TOKEN",))
        base_state = _matching_state(spec, extra_env=["CLAUDE_CODE_OAUTH_TOKEN=SYNTHETIC_OLD"])
        assert session_argv.container_matches_sandbox_spec(
            base_state, spec, image_id=_IMAGE_ID, environ={}
        )
        assert not session_argv.container_matches_sandbox_spec(
            base_state,
            spec,
            image_id=_IMAGE_ID,
            environ={"CLAUDE_CODE_OAUTH_TOKEN": "SYNTHETIC_NEW"},
        )
        bad_env = copy.deepcopy(base_state)
        bad_env["Config"]["Env"] = ["MALFORMED_NO_EQUALS"]
        assert not session_argv.container_matches_sandbox_spec(
            bad_env, spec, image_id=_IMAGE_ID, environ={}
        )
        api_spec = _typed_spec(workspace, agent_app="claude", cli_policies={"claude": "api_key"})
        assert not session_argv.container_matches_sandbox_spec(
            _matching_state(api_spec), api_spec, image_id=_IMAGE_ID, environ={}
        )
        api_fwd = _typed_spec(
            workspace,
            agent_app="claude",
            cli_policies={"claude": "api_key"},
            forwarded_env_keys=("ANTHROPIC_API_KEY",),
        )
        assert not session_argv.container_matches_sandbox_spec(
            _matching_state(api_fwd), api_fwd, image_id=_IMAGE_ID, environ={}
        )
        assert not session_argv.container_matches_sandbox_spec(
            _matching_state(api_fwd, extra_env=["ANTHROPIC_API_KEY=   "]),
            api_fwd,
            image_id=_IMAGE_ID,
            environ={},
        )
        assert not session_argv.container_matches_sandbox_spec(
            _matching_state(spec, extra_env=["ANTHROPIC_API_KEY=SYNTHETIC_LEAK"]),
            spec,
            image_id=_IMAGE_ID,
            environ={},
        )
        assert not session_argv.container_matches_sandbox_spec(
            _matching_state(spec, extra_env=[f"{gateway.GATEWAY_TOKEN_ENV}=SYNTHETIC_LEAK"]),
            spec,
            image_id=_IMAGE_ID,
            environ={},
        )

        gw_spec = _typed_spec(
            workspace,
            agent_app="codex",
            cli_policies={"codex": gateway.GATEWAY_AUTH},
            forwarded_env_keys=(gateway.GATEWAY_URL_ENV, gateway.GATEWAY_TOKEN_ENV),
        )
        gw_env: Mapping[str, str] = {
            gateway.GATEWAY_URL_ENV: "https://gw.example.test",
            gateway.GATEWAY_TOKEN_ENV: "SYNTHETIC_GW_TOK",
        }
        gw_state = _matching_state(gw_spec, extra_env=[f"{k}={v}" for k, v in gw_env.items()])
        assert session_argv.container_matches_sandbox_spec(
            gw_state, gw_spec, image_id=_IMAGE_ID, environ=gw_env
        )
        assert not session_argv.container_matches_sandbox_spec(
            gw_state, gw_spec, image_id=_IMAGE_ID, environ={}
        )
        assert not session_argv.container_matches_sandbox_spec(
            _matching_state(gw_spec), gw_spec, image_id=_IMAGE_ID, environ=gw_env
        )

        gw_cmd_spec = _typed_spec(
            workspace,
            agent_app="codex",
            cli_policies={"codex": gateway.GATEWAY_AUTH},
            forwarded_env_keys=(gateway.GATEWAY_URL_ENV, gateway.GATEWAY_TOKEN_COMMAND_ENV),
        )
        gw_cmd_env: Mapping[str, str] = {
            gateway.GATEWAY_URL_ENV: "https://gw.example.test",
            gateway.GATEWAY_TOKEN_COMMAND_ENV: "print-token",
        }
        gw_cmd_state = _matching_state(
            gw_cmd_spec, extra_env=[f"{k}={v}" for k, v in gw_cmd_env.items()]
        )
        assert session_argv.container_matches_sandbox_spec(
            gw_cmd_state, gw_cmd_spec, image_id=_IMAGE_ID, environ=gw_cmd_env
        )

    def test_wsl2_bind_mount_source_matches_sandbox_spec(
        self, workspace: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        use_windows_paths(monkeypatch, windows=True)
        spec = _typed_spec(
            workspace,
            bind_mounts=(BindMount(source="/c/ws/i2c", target="/work"),),
            volume_mounts=(),
        )
        state = _matching_state(spec)
        state["Mounts"][0]["Source"] = "/run/desktop/mnt/host/c/ws/i2c"
        assert session_argv.container_matches_sandbox_spec(state, spec, image_id=_IMAGE_ID)

        for rejected in ("/var/lib/docker/daemon-private", "C:ws\\i2c", "\\ws\\i2c"):
            state["Mounts"][0]["Source"] = rejected
            assert not session_argv.container_matches_sandbox_spec(state, spec, image_id=_IMAGE_ID)
