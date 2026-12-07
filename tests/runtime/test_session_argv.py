"""Tests for session_argv: the Session spec -> ``docker run`` argv translation."""

from __future__ import annotations

from pathlib import Path

import pytest
from tests.devcontainer_spec_support import build_spec

from booley.runtime.session import devcontainer as dc
from booley.runtime.session import session_argv, session_runtime


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    ws = tmp_path / "i2c"
    ws.mkdir()
    return ws


def _spec(app: str = "claude", **kwargs) -> dict:
    defaults = {
        "booley_dir_source": "/c/ws/i2c/.booley",
        "mcp_start_command": dc.mcp_post_start_command(),
    }
    return build_spec(app, **{**defaults, **kwargs})


def _argv(spec: dict, workspace: Path) -> session_argv.DockerRunArgv:
    return session_argv.docker_run_argv(spec, workspace, "booley-session-i2c")


def _flag_values(argv: list[str], flag: str) -> list[str]:
    return [argv[i + 1] for i, a in enumerate(argv) if a == flag]


def test_session_runtime_does_not_expose_the_translation() -> None:
    names = {"substitute", "docker_run_argv", "DockerRunArgv", "exec_argv", "hook_argv"}
    assert not names & vars(session_runtime).keys()


# ---------------------------------------------------------------------------
# substitute()
# ---------------------------------------------------------------------------


class TestSubstitute:
    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            ("${localEnv:CLAUDE_CODE_OAUTH_TOKEN}", ""),
            # Fail loudly at docker, rather than silently mounting the wrong path.
            ("${containerEnv:HOME}", "${containerEnv:HOME}"),
        ],
        ids=["unset-local-env", "unknown-variable"],
    )
    def test_unresolved_variables(
        self, workspace: Path, monkeypatch: pytest.MonkeyPatch, value: str, expected: str
    ) -> None:
        monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
        assert session_argv.substitute(value, workspace) == expected


# ---------------------------------------------------------------------------
# docker_run_argv()
# ---------------------------------------------------------------------------


class TestDockerRunArgv:
    def test_names_a_detached_container(self, workspace: Path):
        argv = _argv(_spec(), workspace)
        assert argv[:5] == ["docker", "run", "-d", "--name", "booley-session-i2c"]

    def test_ends_with_image_then_keepalive(self, workspace: Path):
        argv = _argv(_spec(image="booley-sandbox"), workspace)
        assert argv[-3:] == ["booley-sandbox", "sleep", "infinity"]

    def test_workspace_and_booley_dir_are_mounted(self, workspace: Path):
        from booley.runtime.platform_paths import docker_mount_path

        mounts = _flag_values(_argv(_spec(), workspace), "--mount")
        assert f"source={docker_mount_path(workspace)},target=/work,type=bind" in mounts
        assert "source=/c/ws/i2c/.booley,target=/booley,type=bind" in mounts

    def test_readonly_credential_mounts_survive_translation(
        self, workspace: Path, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setenv("OPENAI_API_KEY", "SYNTHETIC_CODEX_KEY")
        spec = _spec(
            app=dc.APP_CODEX,
            policy="api_key",
            token_source="/c/home/openai-api-key",
            credentials={"OPENAI_API_KEY": "SYNTHETIC_CODEX_KEY"},
        )
        mounts = _flag_values(_argv(spec, workspace), "--mount")
        creds = [m for m in mounts if "booley-api-key-seed" in m]
        assert creds and creds[0].endswith(",readonly")

    def test_state_volume_basename_is_substituted(self, workspace: Path):
        mounts = _flag_values(_argv(_spec(), workspace), "--mount")
        assert "source=booley-claude-state-i2c,target=/home/agent/.claude,type=volume" in mounts

    def test_remote_env_becomes_e_flags(self, workspace: Path):
        env = _flag_values(_argv(_spec(), workspace), "-e")
        assert "BOOLEY_MCP_DEVELOPER_AGENT=1" in env
        assert "BOOLEY_DIR=/booley" in env
        assert "BOOLEY_AGENT_APP=claude" in env
        assert "HTTP_PROXY=http://booley-proxy:8080" in env

    def test_user_and_workdir(self, workspace: Path):
        argv = _argv(_spec(), workspace)
        assert _flag_values(argv, "--user") == ["agent"]
        assert _flag_values(argv, "--workdir") == ["/work"]

    def test_run_args_carry_network_label_and_hardening(self, workspace: Path):
        argv = _argv(_spec(memory="8g"), workspace)
        assert "--init" in argv
        assert _flag_values(argv, "--network") == [dc.EGRESS_NETWORK]
        assert _flag_values(argv, "--label") == [dc.INTERACTIVE_ROLE_LABEL]
        assert _flag_values(argv, "--cap-drop") == ["ALL"]
        assert _flag_values(argv, "--security-opt") == ["no-new-privileges"]
        assert _flag_values(argv, "--pids-limit") == [str(dc.SESSION_PIDS_LIMIT)]
        assert _flag_values(argv, "--memory") == ["8g"]

    def test_no_image_is_a_session_error(self, workspace: Path):
        with pytest.raises(session_argv.SessionError, match="no 'image'"):
            session_argv.docker_run_argv({}, workspace, "x")

    def test_oauth_token_is_resolved_not_passed_literally(self, workspace: Path, monkeypatch):
        monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "sk-tok")
        spec = _spec(credentials={"CLAUDE_CODE_OAUTH_TOKEN": "PLAN_VALUE_UNUSED"})
        argv = _argv(spec, workspace)
        env = _flag_values(argv, "-e")
        assert "CLAUDE_CODE_OAUTH_TOKEN" in env
        assert "sk-tok" not in str(argv)
        assert argv.environment["CLAUDE_CODE_OAUTH_TOKEN"] == "sk-tok"


def test_docker_run_argv_ignores_leftover_claude_token_and_forwards_export(
    workspace: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    legacy = tmp_path / "config" / "booley" / "claude-oauth-token"
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_bytes(b"SYNTHETIC_STORED_TOKEN\n")
    (workspace / ".booley").mkdir()
    (workspace / ".booley" / "booley.toml").write_bytes(b'[agent]\nclis = ["claude"]\n')
    spec = _spec(credentials={"CLAUDE_CODE_OAUTH_TOKEN": "PLAN_VALUE_UNUSED"})

    argv_unset = _argv(spec, workspace)
    assert argv_unset.environment["CLAUDE_CODE_OAUTH_TOKEN"] == ""

    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "SYNTHETIC_EXPORTED_TOKEN")
    argv_exported = _argv(spec, workspace)
    assert argv_exported.environment["CLAUDE_CODE_OAUTH_TOKEN"] == "SYNTHETIC_EXPORTED_TOKEN"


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
