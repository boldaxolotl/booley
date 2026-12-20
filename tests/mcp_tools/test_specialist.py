"""Tests for Specialist — model and Agent CLI resolution, argparse, failure reports."""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import os
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from booley.core.models import AgentCallParams
from booley.mcp.base import EXIT_FAILURE, EXIT_SUCCESS, McpToolResult
from booley.runtime.agents import AgentTimeoutError, TransientAPIError, UsageLimitError
from booley.runtime.agents._policy import AgentAuthError
from booley.runtime.runtime_context import RuntimeLocation
from booley.specialists.specialist import Specialist
from tests.adapter_call_support import adapter_call
from tests.booley_checkouts_support import assert_booley_dir_classified, enter_worktree
from tests.runtime.test_execution_ports import FAR_RESET_MESSAGE
from tests.sandbox_venue_fake import place


def _env_with_state(state_file: Path, slug: str = "test") -> dict[str, str]:
    env = os.environ.copy()
    env["BOOLEY_SLUG"] = slug
    env["BOOLEY_STATE_FILE"] = str(state_file)
    return env


class ReviewSpecialist(Specialist):
    """Concrete Specialist for testing."""

    name = "review_test"
    description = "Test review endpoint"

    def _add_agent_args(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument("--diff-ref", default="HEAD~1")

    def _build_prompt(self) -> str:
        return f"Review changes since {self.args.diff_ref}"

    def _interpret_output(self, output: str, structured: dict | None) -> McpToolResult:
        if structured and structured.get("approved"):
            return McpToolResult(exit_code=EXIT_SUCCESS)
        return McpToolResult(exit_code=EXIT_FAILURE)


class TestSpecialistArgparse:
    @pytest.mark.parametrize(
        ("argv", "instruction", "diff_ref"),
        [
            (
                ["--instruction", "focus on timing", "--diff-ref", "HEAD~3"],
                "focus on timing",
                "HEAD~3",
            ),
            ([], "", "HEAD~1"),
        ],
    )
    def test_agent_args_and_defaults(self, tmp_path: Path, argv, instruction, diff_ref):
        with patch.dict(os.environ, _env_with_state(tmp_path / "state.json")):
            args = ReviewSpecialist().parse_args(argv)
        assert (args.instruction, args.diff_ref) == (instruction, diff_ref)

    @pytest.mark.parametrize("value", ["0", "-1", "1.5", "words"])
    def test_max_turns_must_be_a_positive_integer(self, value: str):
        with pytest.raises(SystemExit):
            ReviewSpecialist().parse_args(["--max-turns", value])

    def test_hidden_options_do_not_accept_abbreviations(self):
        with pytest.raises(SystemExit):
            ReviewSpecialist().parse_args(["--transcript", "injected"])


def test_reviewer_model_calls_use_the_raised_minimum():
    """The reviewer overrides ``_run`` without the base clamp, so every model call is raised here."""
    from booley.specialists.reviewer import ReviewerSpecialist

    reviewer = adapter_call(ReviewerSpecialist())
    reviewer.parse_args(["--timeout-ms", "300000"])
    assert reviewer.model_call_timeout_ms(300_000) == 600_000
    assert reviewer.timeout_seconds() == 600  # asked for 5m
    reviewer.parse_args(["--timeout-ms", "3600000"])
    assert reviewer.timeout_seconds() == 3600  # above the minimum: unchanged


def test_provider_exception_preserves_report_and_persists_traceback(
    tmp_path: Path, capsys, caplog, monkeypatch
) -> None:
    state_file = tmp_path / "state.json"
    state_file.write_text("{}")
    endpoint = ReviewSpecialist()
    monkeypatch.setattr(
        "booley.runtime.runtime_context.container_only_error", lambda _command: None
    )
    message = "provider failed\nsecret detail " + "x" * 2_000
    caplog.set_level("DEBUG")

    with (
        patch.dict(os.environ, _env_with_state(state_file)),
        # A provider failure cannot be provoked through the public path without a backend.
        patch.object(endpoint, "_invoke_agent", side_effect=RuntimeError(message)),
    ):
        result = adapter_call(endpoint).execute_cli(
            [
                "--work-dir",
                str(tmp_path),
                "--report-dir",
                str(tmp_path / "reports"),
                "--transcript-dir",
                str(tmp_path / "transcripts"),
            ]
        )

    assert result.exit_code == 2
    diagnosis = result.outcome.report_text.split(". Diagnostic: ", 1)[0]
    assert diagnosis.startswith("review_test failed: RuntimeError: provider failed secret detail")
    assert "\n" not in diagnosis
    assert len(diagnosis) < 1_100
    diagnostic = Path(result.outcome.report_text.rsplit(". Diagnostic: ", 1)[1])
    assert diagnostic.parent == tmp_path / "transcripts"
    assert diagnostic.name.startswith("review_test.")
    assert diagnostic.name.endswith(".error.log")
    assert message in diagnostic.read_text(encoding="utf-8")
    assert "Traceback" not in capsys.readouterr().err
    assert any(record.exc_info for record in caplog.records if record.levelname == "DEBUG")


def _named(name: str) -> ReviewSpecialist:
    """A test Specialist that resolves its model and Agent CLI under *name*."""
    endpoint = ReviewSpecialist()
    endpoint.name = name
    return endpoint


@pytest.fixture
def per_cli_backends(monkeypatch):
    """Install settings with one recording fake backend per Agent CLI.

    ``install(settings, respond=None)`` returns ``(built, calls)``: ``built`` lists each
    ``(cli, auth)`` backend construction and ``calls`` each ``(cli, params)`` call.
    ``respond(params)`` replaces the default approving reply (it may raise).
    """
    from booley.core.models import AgentResult
    from booley.runtime.agents import _composition as agent_config

    built: list[tuple[str, str]] = []
    calls: list[tuple[str, AgentCallParams]] = []

    def approve(_params: AgentCallParams) -> AgentResult:
        return AgentResult(structured={"approved": True})

    def install(settings, respond=approve):
        class FakeBackend:
            def __init__(self, cli: str) -> None:
                self.cli = cli

            async def call(self, params, *, on_event=None, on_start=None):
                calls.append((self.cli, params))
                return respond(params)

        def make_backend(cli: str, auth: str) -> FakeBackend:
            built.append((cli, auth))
            return FakeBackend(cli)

        # The one seam that swaps the real Agent CLI backend for the recording fake.
        monkeypatch.setattr(agent_config, "_make_backend", make_backend)
        agent_config.set_backend_config(agent_config.configure_backend(settings))
        return built, calls

    monkeypatch.setattr(
        "booley.runtime.runtime_context.container_only_error", lambda _command: None
    )
    monkeypatch.setattr(
        "booley.specialists.specialist.parent_death_watchdog", lambda *_: contextlib.nullcontext()
    )
    yield install
    agent_config.set_backend_config(None)


def _launch(endpoint: Specialist, tmp_path: Path, *extra: str) -> McpToolResult:
    """Run *endpoint* as the CLI does: model and CLI resolution, invocation, finalization."""
    state_file = tmp_path / "state.json"
    state_file.write_text("{}")
    with patch.dict(os.environ, _env_with_state(state_file)):
        return (
            adapter_call(endpoint)
            .execute_cli(
                [
                    "--work-dir",
                    str(tmp_path),
                    "--report-dir",
                    str(tmp_path / "reports"),
                    "--transcript-dir",
                    str(tmp_path / "transcripts"),
                    *extra,
                ]
            )
            .outcome
        )


@pytest.mark.parametrize(("asked_ms", "expected_s"), [(300_000, 600), (3_600_000, 3600)])
def test_model_call_timeout_is_raised_to_the_minimum(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    per_cli_backends,
    asked_ms: int,
    expected_s: int,
) -> None:
    """A below-minimum ``--timeout-ms`` is raised to the Specialist's minimum; above it is kept."""
    from booley.config.agent import AgentSettings

    _built, calls = per_cli_backends(AgentSettings(default_cli="claude"))

    _launch(_named("reviewer"), tmp_path, "--timeout-ms", str(asked_ms))

    assert [params.timeout_seconds for _cli, params in calls] == [expected_s]
    err = capsys.readouterr().err
    if asked_ms < 600_000:
        assert err.count("WARN: reviewer:") == 1
        assert "5m (300s)" in err and "10m (600s)" in err
    else:
        assert err == ""


def test_reviewer_dry_run_prints_timeout_clamp_notice_once(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch, logins
) -> None:
    """A dry run invokes no Specialist, so it succeeds with nothing signed in."""
    from booley.specialists.reviewer import ReviewerSpecialist

    place(monkeypatch, RuntimeLocation.ISSUED_SANDBOX)
    monkeypatch.setenv("BOOLEY_AGENT_APP", "claude")  # offers a CLI a real run would refuse
    (tmp_path / ".booley").mkdir()
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    monkeypatch.delenv("_BOOLEY_CLI_INVOCATION_ORIGIN", raising=False)
    rtl = tmp_path / "rtl" / "dut.sv"
    rtl.parent.mkdir()
    rtl.write_text("module dut; endmodule\n", encoding="utf-8")

    argv = ["--project", str(tmp_path), "--category", "rtl", "--focus", "bugs"]
    result = ReviewerSpecialist().execute_cli(
        [*argv, "--scope", "rtl/dut.sv", "--dry-run", "--timeout", "5"]
    )

    assert result.exit_code == EXIT_SUCCESS
    assert result.outcome.detail["mode"] == "dry_run"
    expected = (
        "WARN: reviewer: requested --timeout 5s is below the Specialist minimum; using 10m (600s)."
    )
    assert capsys.readouterr().err.count(expected) == 1


@pytest.mark.parametrize(
    ("cli", "extra", "expected_exit", "expected_max_turns"),
    [
        pytest.param("codex", ("--max-turns", "1"), 2, None, id="codex-explicit"),
        pytest.param(
            "codex", ("--max-turns", "30"), 2, None, id="codex-explicit-matching-default"
        ),
        pytest.param("codex", (), EXIT_SUCCESS, 30, id="codex-omitted-default"),
        pytest.param("claude", ("--max-turns", "5"), EXIT_SUCCESS, 5, id="claude-explicit"),
    ],
)
def test_max_turns_handling_across_backends(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    per_cli_backends,
    cli: str,
    extra: tuple[str, ...],
    expected_exit: int,
    expected_max_turns: int | None,
) -> None:
    from booley.config.agent import AgentSettings

    class DefaultTurnsSpecialist(ReviewSpecialist):
        name = "reviewer"
        default_max_turns = 30

    _built, calls = per_cli_backends(AgentSettings(default_cli=cli))
    result = _launch(DefaultTurnsSpecialist(), tmp_path, *extra)
    err = capsys.readouterr().err

    assert result.exit_code == expected_exit
    if expected_exit == 2:
        assert calls == []
        assert "--max-turns is not supported on the codex Agent CLI" in result.report_text
        assert "--max-turns is not supported on the codex Agent CLI" in err
    else:
        assert len(calls) == 1 and calls[0][1].max_turns == expected_max_turns


@pytest.mark.parametrize("case", ["claude-not-logged-in", "claude-refused"])
def test_max_turns_refused_when_model_list_falls_back_to_codex(
    tmp_path: Path, per_cli_backends, logins, case: str
) -> None:
    if case == "claude-not-logged-in":
        logins.update({"codex"})
        _built, calls = per_cli_backends(_list_settings())
    else:
        logins.update({"claude", "codex"})
        _built, calls = per_cli_backends(
            _list_settings(), respond=_refuse_model("claude-opus-5-5")
        )

    result = _launch(_named("reviewer"), tmp_path, "--max-turns", "3")

    assert result.exit_code == 2
    assert not any(cli == "codex" for cli, _params in calls)
    assert "--max-turns" in result.report_text and "codex" in result.report_text
    assert "Diagnostic:" not in result.report_text
    assert "ValueError" not in result.report_text


def test_reviewer_multi_guide_max_turns_fallback_refuses_without_retry_or_diagnostic(
    tmp_path: Path, monkeypatch, per_cli_backends, logins
) -> None:
    import subprocess

    from booley.specialists.reviewer import ReviewerSpecialist

    logins.update({"claude", "codex"})
    _built, calls = per_cli_backends(_list_settings(), respond=_refuse_model("claude-opus-5-5"))
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / ".booley").mkdir()
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    monkeypatch.delenv("_BOOLEY_CLI_INVOCATION_ORIGIN", raising=False)
    rtl = tmp_path / "rtl" / "dut.sv"
    rtl.parent.mkdir()
    rtl.write_text("module dut; endmodule\n", encoding="utf-8")
    (tmp_path / "dut.core").write_text(
        "CAPI=2:\nname: ::dut\nfilesets:\n  rtl: {files: [rtl/dut.sv]}\n"
        "targets:\n  default: {filesets: [rtl], toplevel: dut}\n",
        encoding="utf-8",
    )

    result = ReviewerSpecialist().execute_cli(
        [
            "--project",
            str(tmp_path),
            "--category",
            "rtl",
            "--focus",
            "bugs",
            "--scope",
            "rtl/dut.sv",
            "--max-turns",
            "3",
        ]
    )

    assert result.exit_code == 2
    assert not any(cli == "codex" for cli, _params in calls)
    report = result.outcome.report_text
    assert "--max-turns is not supported on the codex Agent CLI" in report
    assert "Diagnostic:" not in report
    assert "retrying it once" not in report
    assert not list((tmp_path / ".booley").rglob("*.log"))


def _picked_at_launch(monkeypatch, venue=RuntimeLocation.HOST, **fields: Any):
    """Settings that name no default CLI, at *venue* (the host offers every Agent CLI)."""
    from booley.config.agent import AgentSettings

    place(monkeypatch, venue)
    return AgentSettings(default_picked_at_launch=True, **fields)


@pytest.mark.parametrize("default", ["named", "picked-at-launch"])
def test_specialist_launch_runs_on_its_models_cli(
    tmp_path: Path, monkeypatch, per_cli_backends, logins, default: str
) -> None:
    from booley.config.agent import AgentSettings

    logins.update({"claude", "codex"})
    fields: dict[str, Any] = {
        "auth": {"claude": "subscription", "codex": "api_key"},
        "specialist_models": {"reviewer": "gpt-6-luna"},
        "codex_effort": "medium",
    }
    built, calls = per_cli_backends(
        AgentSettings(default_cli="claude", **fields)
        if default == "named"
        else _picked_at_launch(monkeypatch, **fields)
    )

    assert _launch(_named("reviewer"), tmp_path).exit_code == EXIT_SUCCESS
    assert _launch(_named("coverage_analyst"), tmp_path).exit_code == EXIT_SUCCESS

    (reviewer_cli, reviewer), (coverage_cli, coverage) = calls
    assert (reviewer_cli, reviewer.model, reviewer.reasoning_effort) == (
        "codex",
        "gpt-6-luna",
        "medium",
    )
    assert (coverage_cli, coverage.model, coverage.reasoning_effort) == (
        "claude",
        "claude-opus-5-5",
        None,
    )
    # The default CLI's backend is built up front; codex's once, on first use, with its auth.
    assert built == [("claude", "subscription"), ("codex", "api_key")]


@pytest.mark.parametrize(
    ("logged_in", "cli", "model", "effort"),
    [
        pytest.param({"claude", "codex"}, "claude", "claude-opus-5-5", None, id="both"),
        pytest.param({"codex"}, "codex", "gpt-6.1-sol", "high", id="codex-only"),
    ],
)
def test_unpinned_specialist_runs_on_the_first_usable_cli(
    tmp_path: Path, monkeypatch, per_cli_backends, logins, logged_in, cli, model, effort
) -> None:
    """No ``[models]`` entry and no named default: the first signed-in CLI, Claude first."""
    logins.update(logged_in)
    _built, calls = per_cli_backends(_picked_at_launch(monkeypatch))

    result = _launch(_named("reviewer"), tmp_path)

    assert result.exit_code == EXIT_SUCCESS
    assert [(c, p.model, p.reasoning_effort) for c, p in calls] == [(cli, model, effort)]
    assert result.detail["specialist_model"] == {"model": model, "agent_cli": cli}


_CLAUDE_SIGN_IN = "claude: run 'Sign in to Claude' in T3 Code"
_CODEX_SIGN_IN = "codex: run 'Sign in to Codex' in T3 Code"
_CODEX_PIN = {"reviewer": "gpt-6.1-sol"}
_CODEX_PIN_NAMED = "`[models] reviewer` = 'gpt-6.1-sol'"


@dataclasses.dataclass(frozen=True)
class _Launch:
    """One row of the launch credential check: the settings, sign-ins and expected refusal."""

    refusal: tuple[str, ...] = ()  # fragments of the refusal; empty when the run proceeds
    default_cli: str | None = None  # None: the launch picks the default
    policy: dict[str, str] = dataclasses.field(default_factory=dict)
    models: dict[str, Any] = dataclasses.field(default_factory=dict)
    logged_in: frozenset[str] = frozenset()
    venue: RuntimeLocation = RuntimeLocation.HOST


@pytest.mark.parametrize(
    "case",
    [
        pytest.param(
            _Launch(("claude Agent CLI", _CLAUDE_SIGN_IN), default_cli="claude"),
            id="named-claude-subscription",
        ),
        pytest.param(
            _Launch(("codex Agent CLI", _CODEX_PIN_NAMED, _CODEX_SIGN_IN), models=_CODEX_PIN),
            id="pinned-codex-subscription",
        ),
        pytest.param(_Launch((_CLAUDE_SIGN_IN, _CODEX_SIGN_IN)), id="nothing-usable"),
        pytest.param(
            _Launch(("export OPENAI_API_KEY",), policy={"codex": "api_key"}, models=_CODEX_PIN),
            id="codex-api-key",
        ),
        pytest.param(
            _Launch(("BOOLEY_GATEWAY_URL",), policy={"codex": "gateway"}, models=_CODEX_PIN),
            id="codex-gateway",
        ),
        pytest.param(
            # A list entry whose CLI this Sandbox does not offer never counts, signed in or not.
            _Launch(
                ("`[models] reviewer` = ('claude-opus-5-5', 'gpt-6-luna')", _CLAUDE_SIGN_IN),
                models={"reviewer": ("claude-opus-5-5", "gpt-6-luna")},
                logged_in=frozenset({"codex"}),
                venue=RuntimeLocation.HAND_WRITTEN_SANDBOX,
            ),
            id="list-unoffered-codex",
        ),
        pytest.param(
            _Launch(default_cli="claude", logged_in=frozenset({"claude"})), id="signed-in"
        ),
        pytest.param(_Launch(default_cli="claude", policy={"claude": "visitor"}), id="visitor"),
    ],
)
def test_launch_credential_check_runs_before_admission(
    tmp_path: Path, monkeypatch, per_cli_backends, logins, case: _Launch
) -> None:
    """A run with no usable credential is refused before the report root and admission."""
    from booley.config.agent import AgentSettings
    from booley.config.gateway import GATEWAY_FORWARDED_ENV

    for name in (*GATEWAY_FORWARDED_ENV, "BOOLEY_AGENT_CLIS", "BOOLEY_PRIMARY_AUTH"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    monkeypatch.setenv("BOOLEY_AGENT_APP", "claude")
    place(monkeypatch, case.venue)
    logins.update(case.logged_in)
    fields: dict[str, Any] = {"auth": case.policy, "specialist_models": case.models}
    settings = (
        AgentSettings(default_picked_at_launch=True, **fields)
        if case.default_cli is None
        else AgentSettings(default_cli=case.default_cli, **fields)
    )
    _built, calls = per_cli_backends(settings)

    result = _launch(_named("reviewer"), tmp_path)

    if not case.refusal:
        assert result.exit_code == EXIT_SUCCESS
        assert [cli for cli, _params in calls] == ["claude"]
        return
    assert (calls, result.exit_code) == ([], 2)
    # The report root is prepared after the start-up gate and written only after admission.
    assert not (tmp_path / "reports").exists()
    assert [part for part in case.refusal if part not in result.report_text] == []
    assert "codex login" not in result.report_text


def test_no_offered_cli_still_fails_at_the_call(
    tmp_path: Path, monkeypatch, per_cli_backends, logins
) -> None:
    """A Sandbox offering no Agent CLI is no credential failure: it still fails at the call."""
    logins.add("claude")
    for name in ("BOOLEY_AGENT_APP", "BOOLEY_AGENT_CLIS", "BOOLEY_PRIMARY_AUTH"):
        monkeypatch.delenv(name, raising=False)
    # A hand-written Sandbox with no BOOLEY_AGENT_APP offers no Agent CLI.
    settings = _picked_at_launch(monkeypatch, RuntimeLocation.HAND_WRITTEN_SANDBOX)
    _built, calls = per_cli_backends(settings)

    result = _launch(_named("reviewer"), tmp_path)

    assert calls == []
    assert result.exit_code == 2
    assert result.report_text.startswith("reviewer failed: AgentAuthError: ")
    assert "this Sandbox offers no Agent CLI" in result.report_text


@pytest.mark.usefixtures("per_cli_backends")  # its Sandbox and watchdog seams
def test_invalid_agent_settings_still_fail_in_the_run(tmp_path: Path, monkeypatch) -> None:
    """Invalid ``[agent]`` values are reported by the run, not by the credential check."""
    config = tmp_path / "booley" / "config"
    config.mkdir(parents=True)
    (config / "booley.toml").write_bytes(b'[agent]\nauth = "bogus"\n')
    monkeypatch.setenv("BOOLEY_DIR", str(config.parent))

    result = _launch(_named("reviewer"), tmp_path)

    assert result.exit_code == 2
    assert result.report_text.startswith("reviewer failed: BackendConfigError:")
    assert (tmp_path / "reports").exists()


@pytest.mark.parametrize(
    ("policy", "pin", "runs"),
    [
        pytest.param("visitor", None, True, id="visitor-unpinned"),
        pytest.param("visitor", "claude-opus-5-5", True, id="visitor-pinned"),
        pytest.param("subscription", None, False, id="subscription-ignores-it"),
    ],
)
def test_visitor_bearer_token_makes_claude_usable(
    tmp_path: Path, monkeypatch, per_cli_backends, logins, policy, pin, runs
) -> None:
    """``visitor`` leaves Claude its own precedence, an inherited bearer token included."""
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "bearer")
    models = {"reviewer": pin} if pin else {}
    settings = _picked_at_launch(monkeypatch, auth={"claude": policy}, specialist_models=models)
    _built, calls = per_cli_backends(settings)

    result = _launch(_named("reviewer"), tmp_path)

    assert result.exit_code == (EXIT_SUCCESS if runs else 2)
    assert [cli for cli, _params in calls] == (["claude"] if runs else [])


@pytest.mark.parametrize("pinned", [True, False], ids=["pinned", "built_in"])
def test_refused_model_raises_refusal_and_tries_no_other_model(
    tmp_path: Path, per_cli_backends, pinned: bool
) -> None:
    from booley.config.agent import AgentSettings
    from booley.runtime.agents._policy import model_unavailable_error

    refused = "gpt-6-luna" if pinned else "gpt-built-in"  # no `[models]` key selects the latter

    def refuse(params: AgentCallParams):
        # Built as the Codex backend builds it: inside the call, from the live settings.
        raise model_unavailable_error(
            refused, "codex", '{"status":400,"error":{"code":"model_not_found"}}'
        )

    _built, calls = per_cli_backends(
        AgentSettings(default_cli="codex", specialist_models={"reviewer": "gpt-6-luna"}),
        respond=refuse,
    )

    result = _launch(_named("reviewer"), tmp_path)

    assert [(cli, params.model) for cli, params in calls] == [("codex", "gpt-6-luna")]
    assert result.exit_code == 2
    report = result.report_text
    assert report.startswith("reviewer failed: ModelUnavailableError: ")
    assert f"'{refused}'" in report
    if pinned:
        assert "`[models] reviewer`" in report
        assert "Protected Input" in report
    else:
        assert "use an account that can run it." in report
    assert "model_not_found" not in report
    assert (
        "booley.toml is a Protected Input, so change it before the next measurement. Diagnostic: "
        in report
    )
    assert "Goal" not in report


# --- hidden [models] fallback list (#2836, ADR 0084 amendment) ---------------------


_OPUS_THEN_LUNA = ("claude-opus-5-5", "gpt-6-luna")


def _refusal_memory() -> dict:
    """The process refusal memory of the model fallback list.

    Empty when the module is absent, so the regression tests fail in their bodies, not in
    fixture setup, on a base that predates the list form.
    """
    try:
        from booley.runtime.agents import _composition as model_fallback
    except ImportError:
        return {}
    # The module-global refusal memory has no public reset; each test must start it empty.
    return model_fallback._REFUSED


@pytest.fixture
def logins(monkeypatch):
    """Set which Agent CLIs have a login, on the host (which offers every Agent CLI); the
    process refusal memory starts empty."""
    from booley.runtime import auth_token

    place(monkeypatch, RuntimeLocation.HOST)
    logged_in: set[str] = set()
    monkeypatch.setattr(
        auth_token, "cli_logged_in", lambda cli, *_a, **_kw: cli in logged_in, raising=False
    )
    refused = _refusal_memory()
    refused.clear()
    yield logged_in
    refused.clear()


def _list_settings(models=_OPUS_THEN_LUNA, *, codex_effort: str | None = None):
    from booley.config.agent import AgentSettings

    extra = {"codex_effort": codex_effort} if codex_effort is not None else {}
    return AgentSettings(
        auth={"claude": "subscription", "codex": "api_key"},
        specialist_models={"reviewer": tuple(models)},
        **extra,
    )


def _refuse_model(refused: str):
    """A backend reply that refuses *refused* as the real backends do, else approves."""
    from booley.core.models import AgentResult
    from booley.runtime.agents._policy import model_unavailable_error

    def respond(params: AgentCallParams):
        if params.model == refused:
            cli = "claude" if refused.startswith("claude-") else "codex"
            raise model_unavailable_error(params.model, cli, "model_not_found")
        return AgentResult(structured={"approved": True})

    return respond


@pytest.mark.parametrize(
    ("logged_in", "venue", "reason"),
    [
        pytest.param(
            {"codex"},
            RuntimeLocation.HOST,
            "Agent CLI claude is not logged in",
            id="claude-not-logged-in",
        ),
        pytest.param(
            {"claude", "codex"},
            RuntimeLocation.HAND_WRITTEN_SANDBOX,
            "this Sandbox does not offer Agent CLI claude",
            id="claude-not-offered",
        ),
    ],
)
def test_model_list_skips_entry_whose_cli_cannot_run(
    tmp_path: Path, monkeypatch, per_cli_backends, logins, logged_in, venue, reason
) -> None:
    """A list entry is skipped without a model call when its CLI has no login, or when
    the Sandbox does not offer it (a hand-written spec offers only BOOLEY_AGENT_APP)."""
    logins.update(logged_in)
    place(monkeypatch, venue)
    monkeypatch.setenv("BOOLEY_AGENT_APP", "codex")
    monkeypatch.delenv("BOOLEY_AGENT_CLIS", raising=False)
    _built, calls = per_cli_backends(_list_settings(codex_effort="medium"))

    result = _launch(_named("reviewer"), tmp_path)

    assert result.exit_code == EXIT_SUCCESS
    # No model call for the skipped Claude entry; Luna runs with Codex's configured effort.
    assert [(cli, p.model, p.reasoning_effort) for cli, p in calls] == [
        ("codex", "gpt-6-luna", "medium")
    ]
    note = result.detail["specialist_model"]
    assert note["model"] == "gpt-6-luna"
    assert note["fallback"]["first_choice"] == "claude-opus-5-5"
    assert note["fallback"]["skipped"] == [{"model": "claude-opus-5-5", "reason": reason}]


def test_model_list_fallback_keeps_the_session_of_the_model_that_ran(
    tmp_path: Path, per_cli_backends, logins
) -> None:
    """Retry rounds resume the session the fallback model made, not a fresh one."""
    logins.add("codex")
    _built, calls = per_cli_backends(_list_settings())
    endpoint = _named("reviewer")
    _launch(endpoint, tmp_path)  # round 1 runs on Luna (Claude has no login)

    # A resumed call is only built inside the reviewer's multi-round loop, so build it here.
    params = endpoint._agent_call_params()  # the reviewer builds this inside its round loop
    resumed = dataclasses.replace(params, session_id="codex-session", resume_session=True)
    endpoint._invoke_agent(resumed)  # the call the reviewer makes on a retry round

    cli, params = calls[-1]
    assert (cli, params.model) == ("codex", "gpt-6-luna")
    assert (params.session_id, params.resume_session) == ("codex-session", True)


def test_model_list_runs_first_entry_when_both_clis_are_logged_in(
    tmp_path: Path, per_cli_backends, logins
) -> None:
    logins.update({"claude", "codex"})
    _built, calls = per_cli_backends(_list_settings())

    result = _launch(_named("reviewer"), tmp_path)

    assert result.exit_code == EXIT_SUCCESS
    assert [(cli, params.model) for cli, params in calls] == [("claude", "claude-opus-5-5")]
    assert result.detail["specialist_model"] == {"model": "claude-opus-5-5", "agent_cli": "claude"}
    assert "Ran on" not in result.report_text


def test_model_list_refusal_moves_on_and_is_remembered(
    tmp_path: Path, per_cli_backends, logins
) -> None:
    logins.update({"claude", "codex"})
    _built, calls = per_cli_backends(_list_settings(), respond=_refuse_model("claude-opus-5-5"))

    first = _launch(_named("reviewer"), tmp_path)
    second = _launch(_named("reviewer"), tmp_path)

    assert first.exit_code == EXIT_SUCCESS and second.exit_code == EXIT_SUCCESS
    # The refused entry is called once; the second launch goes straight to Luna.
    assert [(cli, params.model) for cli, params in calls] == [
        ("claude", "claude-opus-5-5"),
        ("codex", "gpt-6-luna"),
        ("codex", "gpt-6-luna"),
    ]
    fallback = second.detail["specialist_model"]["fallback"]
    assert fallback["skipped"] == [
        {"model": "claude-opus-5-5", "reason": "refused by the provider earlier in this process"}
    ]


@pytest.mark.parametrize(
    "error",
    [
        AgentAuthError("401 unauthorized", "claude"),
        UsageLimitError(FAR_RESET_MESSAGE, "claude"),
        TransientAPIError("529 overloaded"),
        AgentTimeoutError("deadline reached"),
    ],
    ids=lambda error: type(error).__name__,
)
def test_model_list_non_refusal_errors_do_not_try_next_entry(
    tmp_path: Path, per_cli_backends, logins, error
) -> None:
    logins.update({"claude", "codex"})

    def fail(_params: AgentCallParams):
        raise error

    _built, calls = per_cli_backends(_list_settings(), respond=fail)

    result = _launch(_named("reviewer"), tmp_path)

    assert result.exit_code == 2
    assert [(cli, p.model) for cli, p in calls] == [("claude", "claude-opus-5-5")]
    assert f"{type(error).__name__}: {error}" in result.report_text


def test_model_list_without_usable_entry_names_each_entry_and_reason(
    tmp_path: Path, per_cli_backends, logins
) -> None:
    logins.update({"codex"})  # Claude has no login; Luna is refused
    _built, calls = per_cli_backends(_list_settings(), respond=_refuse_model("gpt-6-luna"))

    result = _launch(_named("reviewer"), tmp_path)

    assert result.exit_code == 2
    assert [(cli, params.model) for cli, params in calls] == [("codex", "gpt-6-luna")]
    report = result.report_text
    assert report.startswith("reviewer failed: ModelUnavailableError: ")
    assert "'claude-opus-5-5' (Agent CLI claude is not logged in)" in report
    assert "'gpt-6-luna' (refused by the provider)" in report
    assert "`[models] reviewer`" in report
    assert "Protected Input" in report


def test_single_model_value_ignores_list_memory_and_never_falls_back(
    tmp_path: Path, per_cli_backends, logins
) -> None:
    from booley.config.agent import AgentSettings

    logins.update({"claude", "codex"})
    # A list refuses Luna first, so the process remembers Luna as refused ...
    _built, list_calls = per_cli_backends(
        _list_settings(("gpt-6-luna", "claude-opus-5-5")), respond=_refuse_model("gpt-6-luna")
    )
    assert _launch(_named("reviewer"), tmp_path).exit_code == EXIT_SUCCESS
    assert [(cli, params.model) for cli, params in list_calls] == [
        ("codex", "gpt-6-luna"),
        ("claude", "claude-opus-5-5"),
    ]

    # ... yet a string pin for Luna still calls it once, and its refusal tries nothing else.
    earlier = len(list_calls)  # the fixture's call log is shared across installs
    _built, calls = per_cli_backends(
        AgentSettings(default_cli="claude", specialist_models={"reviewer": "gpt-6-luna"}),
        respond=_refuse_model("gpt-6-luna"),
    )
    result = _launch(_named("reviewer"), tmp_path)

    assert [(cli, params.model) for cli, params in calls[earlier:]] == [("codex", "gpt-6-luna")]
    assert result.exit_code == 2
    assert result.report_text.startswith("reviewer failed: ModelUnavailableError: ")
    assert "specialist_model" not in result.detail


def test_specialist_result_and_evidence_record_model_and_fallback(
    tmp_path: Path, per_cli_backends, logins
) -> None:
    logins.update({"codex"})
    _built, _calls = per_cli_backends(_list_settings())
    endpoint = _named("reviewer")

    result = _launch(endpoint, tmp_path)

    expected = {
        "model": "gpt-6-luna",
        "agent_cli": "codex",
        "fallback": {
            "first_choice": "claude-opus-5-5",
            "skipped": [
                {"model": "claude-opus-5-5", "reason": "Agent CLI claude is not logged in"}
            ],
        },
    }
    assert result.detail["specialist_model"] == expected
    assert "Ran on gpt-6-luna instead of claude-opus-5-5" in result.report_text


def test_specialist_fallback_note_publishes_once_with_verdict(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], per_cli_backends, logins
) -> None:
    """A Specialist verdict plus its fallback note publishes once on stdout."""
    logins.update({"codex"})
    _built, _calls = per_cli_backends(_list_settings())
    verdict = "  Target   Status\n  top      PASS\n\nRESULT: PASS"

    class AnnouncedSpecialist(ReviewSpecialist):
        name = "reviewer"
        announce_success_report = True

        def _interpret_output(self, output: str, structured: dict | None) -> McpToolResult:
            return McpToolResult(exit_code=EXIT_SUCCESS, report_text=verdict)

    result = _launch(AnnouncedSpecialist(), tmp_path)
    captured = capsys.readouterr()
    expected_note = (
        "Ran on gpt-6-luna instead of claude-opus-5-5 "
        "(claude-opus-5-5: Agent CLI claude is not logged in)."
    )

    assert captured.out == f"{verdict}\n{expected_note}\n"
    assert captured.err == ""
    assert result.report_text == f"{verdict}\n{expected_note}"


@pytest.mark.parametrize("with_dir", [True, False])
def test_transcript_path_exists_only_when_a_directory_is_given(tmp_path: Path, with_dir: bool):
    endpoint = ReviewSpecialist()
    argv = ["--transcript-dir", str(tmp_path / "transcripts")] if with_dir else []
    with patch.dict(os.environ, _env_with_state(tmp_path / "state.json")):
        endpoint.parse_args(argv)
    path = endpoint.transcript_path()
    if with_dir:
        assert path is not None and path.name == "review_test.jsonl"
        assert path.parent.exists()
    else:
        assert path is None


@pytest.mark.parametrize(
    "where",
    ["logs_dir", "project_runtime", "no_project", "no_session", "env_project", "linked_worktree"],
)
def test_session_id_persists_where_resume_can_find_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, where: str
):
    """SETUP-F-42: outside Ticket Mode there is no BOOLEY_LOGS_DIR, and returning nothing
    there silently disabled resume, so every retry round cold-started the agent."""
    logs = tmp_path / "session-logs"
    logs.mkdir()
    if where == "logs_dir":
        monkeypatch.setenv("BOOLEY_LOGS_DIR", str(logs))
    else:
        monkeypatch.delenv("BOOLEY_LOGS_DIR", raising=False)
    if where == "linked_worktree":
        # Session records are Common Booley State: every checkout resumes from main's.
        main, worktree = enter_worktree(tmp_path, monkeypatch)
        endpoint = ReviewSpecialist()
        endpoint._last_session_id = "sess-abc-123"
        endpoint._persist_session_id("k")
        expected = main / "common" / ".runtime" / "sessions" / "k.session_id"
        assert expected.is_file() and expected.read_text(encoding="utf-8") == "sess-abc-123"
        assert_booley_dir_classified(worktree / ".booley", checkout_only=True)
        assert_booley_dir_classified(main)
        return
    if where == "env_project":
        active = tmp_path / "active" / ".booley"
        active.mkdir(parents=True)
        monkeypatch.setenv("BOOLEY_DIR", str(active))
        endpoint, expected = (
            ReviewSpecialist(),
            active / "common" / ".runtime" / "sessions" / "k.session_id",
        )
        endpoint._last_session_id = "sess-abc-123"
        assert endpoint._session_file_path("k") == expected and not (active / ".runtime").exists()
        endpoint._persist_session_id("k")
        assert expected.read_text(encoding="utf-8") == "sess-abc-123"
        return
    if where == "no_project":
        # No ticket and no Project on disk: nowhere to persist.
        monkeypatch.delenv("BOOLEY_DIR", raising=False)
        monkeypatch.chdir(logs)
    endpoint = ReviewSpecialist()
    # The session id is set by an agent call; this test only covers where it is written.
    endpoint._last_session_id = None if where == "no_session" else "sess-abc-123"

    # The reviewer's multi-round run is the only public caller of these two.
    endpoint._persist_session_id("k")

    written = {
        "logs_dir": logs / "k.session_id",
        # The autouse _set_booley_dir fixture pins BOOLEY_DIR=tmp_path.
        "project_runtime": tmp_path / "common" / ".runtime" / "sessions" / "k.session_id",
    }.get(where)
    if written is None:
        assert not list(logs.iterdir())
        assert not (tmp_path / "common" / ".runtime" / "sessions" / "k.session_id").exists()
    else:
        assert written.read_text(encoding="utf-8") == "sess-abc-123"


@pytest.mark.parametrize("target", ["", "sim,other"])
def test_specialist_without_eda_omits_report_tool(tmp_path, target):
    import json

    endpoint = ReviewSpecialist()
    endpoint.parse_args(["--report-dir", str(tmp_path), "--target", target])
    path = endpoint.write_report(McpToolResult(report_text="review complete"))
    report = json.loads(path.read_text())
    assert "eda_tool" not in report
    assert "eda_tools" not in report
    endpoint.record_eda_tool("sim", "verilator")
    endpoint.reset_report_metadata()
    path = endpoint.write_report(McpToolResult(report_text="second review"))
    assert "eda_tool" not in json.loads(path.read_text())
