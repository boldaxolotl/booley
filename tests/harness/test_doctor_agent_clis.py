"""Doctor grades the credential of each Agent CLI the Sandbox offers and each one a
``[models]`` string pins."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
import tomlkit

from booley.audit.diagnostic_results import DiagnosticFinding, Severity
from booley.runtime import auth_token
from tests.gateway_command_support import write_token_command
from tests.harness.agent_auth_support import (
    credential_findings,
    install_agent_clis,
    pin_issued,
    pin_venue,
)
from tests.harness.doctor_environment_support import patch_doctor_environment
from tests.harness.doctor_run_support import run_doctor, write_project
from tests.signin_text import SIGN_IN

_CLAUDE_LOGIN = {
    "claudeAiOauth": {"accessToken": "a", "refreshToken": "r", "expiresAt": 4102444800000}
}
_CODEX_LOGIN = {"tokens": {"access_token": "a", "refresh_token": "r"}}


@pytest.fixture
def home(tmp_path, monkeypatch) -> Path:
    """A host Project with no credentials in the environment or on disk, both CLIs installed."""
    patch_doctor_environment(monkeypatch, tmp_path, write_project(tmp_path))
    home = Path.home()
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    ambient = "CLAUDE_CODE_OAUTH_TOKEN CODEX_HOME BOOLEY_PRIMARY_PROVIDER BOOLEY_PRIMARY_AUTH"
    for name in (*auth_token.CREDENTIAL_ENV_KEYS, *ambient.split(), "BOOLEY_AGENT_CLIS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("BOOLEY_AGENT_APP", raising=False)
    pin_venue(monkeypatch, inside=False)
    install_agent_clis(home)
    (home / ".codex" / "auth.json").unlink(missing_ok=True)
    return home


def _login(home: Path, cli: str) -> None:
    """Leave *cli*'s refreshing login file on the host."""
    path, content = {
        "claude": (home / ".claude/.credentials.json", _CLAUDE_LOGIN),
        "codex": (home / ".codex/auth.json", _CODEX_LOGIN),
    }[cli]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(content), encoding="utf-8")


def _findings(tmp_path, models=None, features=None, **agent) -> list[DiagnosticFinding]:
    """Run the whole Doctor on a Project whose ``[agent]`` is *agent*; return its findings.

    *models* is the Project's ``[models]`` table (Specialist -> model pins).
    """
    path = tmp_path / ".booley" / "config" / "booley.toml"
    document = tomlkit.parse(path.read_bytes().decode("utf-8"))
    document["agent"] = agent
    if models is not None:
        document["models"] = models
    if features is not None:
        document["features"] = features
    path.write_bytes(tomlkit.dumps(document).encode("utf-8"))
    return list(run_doctor(tmp_path).findings)


_PIN = "agent.credential-policy"
_REINIT = "or re-run booley init"


def _pin_fails(findings: list[DiagnosticFinding]) -> list[DiagnosticFinding]:
    return [f for f in findings if f.check_id == _PIN and f.severity is Severity.FAIL]


def _without_pin(findings: list[DiagnosticFinding]) -> list[DiagnosticFinding]:
    return [f for f in findings if f.check_id != _PIN]


def _record_visitor(monkeypatch, cli: str) -> None:
    """Record the visitor mode the way a hand-written Sandbox does, so it is honoured."""
    pin_venue(monkeypatch, inside=True)
    monkeypatch.setenv("BOOLEY_AGENT_APP", cli)


def _agent_fails(findings):
    """The FAILs of the agent credential checks; a whole run has FAILs of other sections too."""
    return [f for f in findings if f.severity is Severity.FAIL and "agent." in str(f.check_id)]


def _with_id(findings, check_id: str, subject: str) -> list[DiagnosticFinding]:
    return [f for f in findings if (f.check_id, f.subject) == (check_id, subject)]


def _unusable_row(findings, cli: str) -> DiagnosticFinding:
    """The one row on *cli*'s missing credential: a FAIL or WARN by its ID, or a NOTE by its text."""
    note = f"{auth_token.AGENT_CLI_LABELS[cli]} is optional while"
    notes = [f for f in findings if f.message.startswith(note)]
    (row,) = _with_id(findings, "agent.credential-missing", cli) + notes
    return row


# A [models] list entry on Codex pins no CLI; a string pin does.
_LISTED_CODEX = {"reviewer": ["claude-opus-5-5", "gpt-5"]}
_PINNED_CODEX = {"reviewer": "gpt-5"}


@pytest.mark.parametrize(
    ("codex_auth", "models", "severity"),
    [
        # With Claude usable, an unpinned Codex without a credential is a note.
        ("subscription", _LISTED_CODEX, Severity.NOTE),
        ("api_key", _LISTED_CODEX, Severity.NOTE),
        # A CLI a [models] string runs a Specialist on FAILs under every policy.
        ("subscription", _PINNED_CODEX, Severity.FAIL),
        ("api_key", _PINNED_CODEX, Severity.FAIL),
        # Guard: a pin on Claude leaves an api_key Codex at its NOTE.
        (
            "api_key",
            {"reviewer": "claude-sonnet-5-5", "coverage_analyst": ["claude-opus-5-5", "gpt-5"]},
            Severity.NOTE,
        ),
    ],
    ids=["subscription", "api-key", "pinned-subscription", "pinned-api-key", "pin-on-default"],
)
def test_other_allowed_cli_missing_credentials(
    home, tmp_path, monkeypatch, codex_auth, models, severity
):
    pin_issued(monkeypatch, f"claude=subscription,codex={codex_auth}")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "sk-ant-oat01-x")
    auth = {"claude": "subscription", "codex": codex_auth}

    findings = _without_pin(_findings(tmp_path, models=models, auth=auth))

    missing = _unusable_row(findings, "codex")
    assert missing.severity is severity
    # A FAIL names the [models] entry that runs on Codex.
    assert ("[models] reviewer runs on it" in missing.message) == (models is _PINNED_CODEX)
    assert auth_token.missing_credential_fix("codex", codex_auth) in missing.fix
    assert ("Sign in to Codex" in missing.fix) == (codex_auth == "subscription")
    assert [f for f in _agent_fails(findings) if f is not missing] == []
    assert not _with_id(findings, "agent.rotation-risk", "codex")


@pytest.mark.parametrize(
    ("models", "severity"), [(_PINNED_CODEX, Severity.FAIL), (_LISTED_CODEX, Severity.NOTE)]
)
def test_specialist_pinned_gateway_codex_grades_like_default(
    home, tmp_path, monkeypatch, models, severity
):
    """With Claude usable, a pinned Codex fails on a token-command error; unpinned it is a note."""
    command, _ = write_token_command(tmp_path, [], stderr="no token yet\n", exit_code=1)
    pin_issued(monkeypatch, "claude=subscription,codex=gateway")
    monkeypatch.setenv("BOOLEY_GATEWAY_URL", "https://gateway.example/v1")
    monkeypatch.setenv("BOOLEY_GATEWAY_TOKEN_COMMAND", command)
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "sk-ant-oat01-x")

    findings = _findings(tmp_path, models=models)

    missing = _unusable_row(findings, "codex")
    assert missing.severity is severity
    assert "BOOLEY_GATEWAY_TOKEN_COMMAND exited 1" in missing.message


@pytest.mark.parametrize(
    ("auth", "policy"),
    [
        ("subscription", "subscription"),
        (None, "subscription"),
        (auth_token.VISITOR_AUTH, auth_token.VISITOR_AUTH),
    ],
)
def test_default_cli_missing_credential_carries_login_fix(
    home, tmp_path, monkeypatch, auth, policy
):
    if auth == auth_token.VISITOR_AUTH:
        _record_visitor(monkeypatch, "claude")
    else:
        pin_issued(monkeypatch)
    findings = _findings(tmp_path, **({"auth": auth} if auth else {}))

    (missing,) = _with_id(findings, "agent.credential-missing", "claude")
    assert missing.fix == auth_token.missing_credential_fix("claude", policy)
    if policy == "subscription":
        assert missing.fix == SIGN_IN["claude"]
    else:
        assert missing.fix == "run claude and use /login"


def test_codex_is_not_audited_without_a_models_entry(home, tmp_path, monkeypatch):
    """Codex's login is present and installed, yet a hand-written Claude Sandbox does not
    offer it and no [models] entry runs on it: unaudited."""
    _login(home, "claude")
    _login(home, "codex")
    _record_visitor(monkeypatch, "claude")
    findings = _without_pin(_findings(tmp_path, auth=auth_token.VISITOR_AUTH))

    rows = [f for f in findings if f.message.startswith(("Claude Code auth:", "Codex auth:"))]
    assert [(f.severity.name, f.check_id, f.message, f.fix) for f in rows] == [
        ("PASS", None, f"Claude Code auth: {home / '.claude/.credentials.json'}", "")
    ]
    assert not [f for f in findings if f.check_id == "agent.rotation-risk"]
    agent_rows = [f for f in findings if (f.check_id or "").startswith("agent.")]
    assert {f.subject for f in agent_rows} <= {None, "claude"}


_RETIRED = "auth 'auto' is retired"
_NOT_SET = "auth is not set"
_TABLE = "with an [agent.auth] table that "


@pytest.mark.parametrize(
    ("app", "agent", "models", "logins", "env", "expected"),
    [
        # A missing auth fails only in a hand-written Sandbox, which offers BOOLEY_AGENT_APP.
        (
            "claude",
            {},
            None,
            [],
            {"ANTHROPIC_API_KEY": "sk-ant-api03-x"},
            [("claude", _NOT_SET, "api_key", 'set auth = "api_key" under [agent]')],
        ),
        # A retired auto fails everywhere, here on the host.
        (
            None,
            {"auth": "auto"},
            _LISTED_CODEX,
            ["claude"],
            {"OPENAI_API_KEY": "sk-test"},
            [
                ("claude", _RETIRED, "subscription", _TABLE + 'sets claude = "subscription"'),
                ("codex", _RETIRED, "api_key", _TABLE + 'sets codex = "api_key"'),
            ],
        ),
        (
            "codex",
            {"auth": {"claude": "subscription"}},
            _LISTED_CODEX,
            ["claude"],
            {"OPENAI_API_KEY": "sk-test"},
            [("codex", _NOT_SET, "api_key", 'set codex = "api_key" under [agent.auth]')],
        ),
        (
            None,
            {"auth": {"claude": "subscription", "codex": "auto"}},
            _LISTED_CODEX,
            ["codex"],
            {},
            [("codex", _RETIRED, "subscription", 'set codex = "subscription" under [agent.auth]')],
        ),
        # A launch refuses the whole table, so a retired entry fails for an unoffered CLI.
        (
            "codex",
            {"auth": {"claude": "auto", "codex": "subscription"}},
            None,
            ["codex"],
            {},
            [
                (
                    "claude",
                    _RETIRED,
                    "subscription",
                    'set claude = "subscription" under [agent.auth]',
                )
            ],
        ),
    ],
    ids=["missing-string", "auto-string", "missing-table", "auto-table", "auto-table-unoffered"],
)
def test_unrecorded_auth_fails_with_detected_value(
    home, tmp_path, monkeypatch, app, agent, models, logins, env, expected
):
    if app is not None:
        _record_visitor(monkeypatch, app)
    for cli in logins:
        _login(home, cli)
    for name, value in env.items():
        monkeypatch.setenv(name, value)

    fails = _pin_fails(_findings(tmp_path, models=models, **agent))

    assert [(f.subject, f.message) for f in fails] == [
        (cli, f"{cli}: booley.toml [agent] {state}; detected: {value}")
        for cli, state, value, _fragment in expected
    ]
    for fail, (_cli, _state, _value, fragment) in zip(fails, expected, strict=True):
        assert fragment in fail.fix
        assert fail.fix.endswith(_REINIT)


def test_recorded_subscription_passes_with_an_exported_api_key(home, tmp_path, monkeypatch):
    _login(home, "claude")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api03-x")

    recorded = _findings(tmp_path, auth="subscription")

    assert _agent_fails(recorded) == []


_VISITOR_STATE = "'visitor' applies only in a Sandbox set up by hand"


@pytest.mark.parametrize(
    ("inside", "env", "auth", "failed", "state"),
    [
        (True, {}, {}, ["codex"], "is not set"),
        (True, {"BOOLEY_PRIMARY_AUTH": "api_key"}, {}, ["codex"], "is not set"),
        (True, {"BOOLEY_AGENT_CLIS": "codex=subscription,claude=subscription"}, {}, [], ""),
        (True, {}, {"auth": "visitor"}, [], ""),
        (
            True,
            {"BOOLEY_AGENT_CLIS": "codex=subscription,claude=subscription"},
            {"auth": "visitor"},
            ["claude", "codex"],
            _VISITOR_STATE,
        ),
        (False, {}, {"auth": "visitor"}, ["claude", "codex"], _VISITOR_STATE),
    ],
    ids=[
        "hand-written-missing",
        "hand-written-api-key",
        "issued-missing",
        "hand-written-visitor",
        "issued-visitor",
        "host-visitor",
    ],
)
def test_auth_check_accepts_visitor_only_in_a_hand_written_sandbox(
    home, tmp_path, monkeypatch, inside, env, auth, failed, state
):
    """Only a recorded ``visitor`` in a hand-written Sandbox passes; a missing ``auth`` fails
    only there, for the CLI ``BOOLEY_AGENT_APP`` names."""
    pin_venue(monkeypatch, inside=inside)
    for name, value in {"BOOLEY_AGENT_APP": "codex", "BOOLEY_AGENT_CLIS": "", **env}.items():
        monkeypatch.setenv(name, value)

    findings = _findings(tmp_path, models=_LISTED_CODEX, **auth)

    assert [f.message for f in _pin_fails(findings)] == [
        f"{cli}: booley.toml [agent] auth {state}; detected: subscription" for cli in failed
    ]
    assert not [f for f in findings if "visitor mode" in f.message]


_BOTH = ["claude", "codex"]


def _project(tmp_path, agent):
    from booley.harness import doctor

    return doctor.ProjectAudit(tmp_path, tmp_path / ".booley", {"agent": agent}, "")


def test_codex_on_the_gateway_never_gateways_claude(tmp_path, monkeypatch):
    from booley.harness import doctor_agent_credentials

    monkeypatch.setenv("BOOLEY_PRIMARY_AUTH", "gateway")
    monkeypatch.setenv("BOOLEY_AGENT_APP", "claude")
    monkeypatch.delenv("BOOLEY_AGENT_CLIS", raising=False)
    pin_venue(monkeypatch, inside=True)
    agent = {"auth": {"claude": "subscription", "codex": "gateway"}}

    audit = doctor_agent_credentials._agent_audit(_project(tmp_path, agent))

    assert audit.graded == ("claude",)
    assert audit.policy("claude") == "subscription"


def test_padded_models_entry_audits_its_cli(tmp_path):
    """A padded ``[models]`` string loads stripped; non-Specialist keys pin no CLI."""
    from booley.config.agent import required_agent_clis
    from booley.harness import doctor, doctor_agent_credentials

    models = {"reviewer": " gpt-6.1-sol ", "codex_effort": "gpt-6-luna"}
    project = doctor.ProjectAudit(tmp_path, tmp_path / ".booley", {"models": models}, "")

    assert doctor_agent_credentials._agent_audit(project).pins == {"codex": ("reviewer",)}
    assert required_agent_clis({"codex_effort": "gpt-6-luna"}) == frozenset()


def test_auto_choice_does_not_undo_a_refused_agent_table(tmp_path, monkeypatch):
    from booley.harness import doctor_agent_credentials

    monkeypatch.delenv("BOOLEY_PRIMARY_AUTH", raising=False)
    pin_venue(monkeypatch, inside=False)
    agent = {"provider": "bogus", "auth": "api_key"}

    audit = doctor_agent_credentials._agent_audit(_project(tmp_path, agent))

    assert audit.policy("claude") == "subscription"


_SUBSCRIPTION = {"auth": "subscription"}
_ISSUED = "claude=subscription,codex=subscription"
_CODEX_GATEWAY_RECORD = "claude=subscription,codex=gateway"
_SPLIT = {"auth": {"claude": "subscription", "codex": "api_key"}}
_LABELS = {"claude": "Claude Code auth:", "codex": "Codex auth:"}
_PASS, _NOTE, _FAIL = Severity.PASS, Severity.NOTE, Severity.FAIL


@pytest.mark.parametrize(
    ("record", "agent", "models", "logins", "env", "expected"),
    [
        pytest.param(
            _ISSUED,
            _SUBSCRIPTION,
            None,
            ["claude"],
            {},
            {"claude": _PASS, "codex": _NOTE},
            id="claude-signed-in-codex-not",
        ),
        pytest.param(
            _ISSUED,
            _SUBSCRIPTION,
            None,
            ["codex"],
            {},
            {"claude": _NOTE, "codex": _PASS},
            id="codex-signed-in-claude-not",
        ),
        pytest.param(
            _ISSUED,
            _SUBSCRIPTION,
            None,
            [],
            {},
            {"claude": _FAIL, "codex": _FAIL},
            id="neither-signed-in",
        ),
        pytest.param(
            _ISSUED,
            _SUBSCRIPTION,
            _PINNED_CODEX,
            ["claude"],
            {},
            {"claude": _PASS, "codex": _FAIL},
            id="codex-pinned-signed-out",
        ),
        pytest.param(
            _ISSUED,
            _SUBSCRIPTION,
            _PINNED_CODEX,
            ["claude", "codex"],
            {},
            {"claude": _PASS, "codex": _PASS},
            id="both-signed-in",
        ),
        pytest.param(
            _CODEX_GATEWAY_RECORD,
            {},
            None,
            [],
            {"BOOLEY_HIDDEN_GATEWAY": "1"},
            {"claude": _NOTE, "codex": None},
            id="claude-session-codex-gateway",
        ),
        pytest.param(
            None,
            {"auth": auth_token.VISITOR_AUTH},
            None,
            [],
            {"ANTHROPIC_AUTH_TOKEN": "SYNTHETIC_BEARER"},
            {"claude": _PASS},
            id="visitor-bearer-token",
        ),
        pytest.param(
            None,
            {"auth": auth_token.VISITOR_AUTH},
            None,
            [],
            {},
            {"claude": _FAIL},
            id="visitor-signed-out-not-installed",
        ),
        pytest.param(
            None,
            _SPLIT,
            _PINNED_CODEX,
            ["claude"],
            {"OPENAI_API_KEY": "sk-test"},
            {"claude": _PASS, "codex": _PASS},
            id="codex-pinned-unoffered-usable",
        ),
    ],
)
def test_sandbox_grades_the_offered_cli_set(
    home, tmp_path, monkeypatch, record, agent, models, logins, env, expected
):
    """ADR 0110: inside the Sandbox Doctor fails when no offered Agent CLI is usable or a
    [models] string's CLI is not, and notes any other unusable CLI.

    *record* is the issued spec's Agent CLI record; ``None`` is a hand-written Claude
    Sandbox. In *expected*, ``None`` means the CLI gets no row.
    """
    if record is None:
        _record_visitor(monkeypatch, "claude")
    else:
        pin_issued(monkeypatch, record)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    for cli in logins:
        _login(home, cli)
    if record is None and not env:
        # Claude Code is not installed: an unusable CLI is graded whatever its installation.
        shutil.rmtree(home / ".claude")
        empty = tmp_path / "empty-path"
        empty.mkdir()
        monkeypatch.setenv("PATH", str(empty))

    findings = _findings(tmp_path, models=models, **agent)

    for cli, severity in expected.items():
        passed = [
            f for f in findings if f.severity is _PASS and f.message.startswith(_LABELS[cli])
        ]
        assert bool(passed) == (severity is _PASS)
        if severity not in (_FAIL, _NOTE):
            assert _with_id(findings, "agent.credential-missing", cli) == []
            continue
        missing = _unusable_row(findings, cli)
        assert missing.severity is severity
        # The fix names how to sign in: T3 Code in an issued Sandbox, the CLI's own login by hand.
        assert ("Sign in to" if record else "/login") in missing.fix
        pinned = models is not None and cli == "codex"
        assert ("[models] reviewer runs on it" in missing.message) == pinned
    assert sorted({f.subject for f in _agent_fails(findings)}) == sorted(
        cli for cli, severity in expected.items() if severity is _FAIL
    )
    assert not [f for f in findings if f.check_id == "agent.rotation-risk"]


def test_waiver_for_an_optional_cli_is_harmless(home, tmp_path, monkeypatch):
    """A Project that waived the CLI it leaves out still passes, with the plain note."""
    pin_issued(monkeypatch)
    _login(home, "claude")
    waivers = tmp_path / ".booley" / "config" / "doctor-waivers.toml"
    waivers.write_text(
        'version = 1\n[[waiver]]\ncheck = "agent.credential-missing"\nsubject = "codex"\n'
        'reason = "Claude only"\npermanent = true\n',
        encoding="utf-8",
    )

    result = run_doctor(tmp_path, verbose=True)
    assert result.exit_code == 0
    assert _unusable_row(result.findings, "codex").severity is _NOTE


@pytest.mark.parametrize(
    ("inside", "auth", "env", "missing", "severity"),
    [
        (False, {"claude": "api_key", "codex": "api_key"}, "sk-ant-x", "codex", _NOTE),
        # A host login does not show that the gateway works in the Sandbox.
        (False, {"claude": "api_key", "codex": "gateway"}, "", "claude", Severity.WARN),
        # A key no launch can forward is a policy FAIL, so Claude is not usable and Codex stays a WARN.
        (True, {"claude": "api_key", "codex": "api_key"}, "sk ant x", "codex", Severity.WARN),
    ],
    ids=["host-key", "host-gateway", "malformed-key"],
)
def test_optional_cli_is_a_note_only_beside_a_known_usable_one(
    home, tmp_path, monkeypatch, inside, auth, env, missing, severity
):
    """A CLI Doctor cannot judge here does not make the other one's gap a note."""
    if inside:
        pin_issued(monkeypatch, "claude=api_key,codex=api_key")
    monkeypatch.setenv("ANTHROPIC_API_KEY", env)
    _login(home, "codex")

    findings = credential_findings(tmp_path, {"agent": {"auth": auth}}, host=not inside)

    assert _unusable_row(findings, missing).severity is severity


def test_sandbox_login_in_sandbox_mounted_booley_dir(home, tmp_path, monkeypatch):
    """In-Sandbox BOOLEY_DIR bypasses host mount checks and grades in-Sandbox sign-in."""
    pin_issued(monkeypatch)
    mounted = tmp_path / "mounted-booley"
    (mounted / "config").mkdir(parents=True)
    (mounted / "config" / "booley.toml").write_bytes(b'[agent]\nauth = "subscription"\n')
    monkeypatch.setenv("BOOLEY_DIR", str(mounted))
    findings = _findings(tmp_path, auth="subscription")
    (missing,) = _with_id(findings, "agent.credential-missing", "claude")
    assert missing.severity is Severity.FAIL  # neither offered CLI is signed in
    assert "Sign in to Claude" in missing.message


def _drift_warns(findings: list[DiagnosticFinding]) -> list[DiagnosticFinding]:
    return [f for f in findings if f.check_id == _PIN and f.severity is Severity.WARN]


@pytest.mark.parametrize(
    ("record", "agent", "expected_drifts"),
    [
        pytest.param(
            "claude=subscription,codex=subscription",
            {"auth": {"claude": "subscription", "codex": "api_key"}},
            {"codex": ("api_key", "subscription")},
            id="drifted-table-api-key",
        ),
        pytest.param(
            "claude=api_key,codex=api_key",
            None,
            {"claude": ("subscription", "api_key"), "codex": ("subscription", "api_key")},
            id="drifted-deleted-agent",
        ),
        pytest.param(
            "claude=subscription,codex=subscription",
            {"auth": {"claude": "subscription", "codex": "gateway"}},
            {"codex": ("gateway", "subscription")},
            id="drifted-gateway",
        ),
    ],
)
def test_doctor_in_sandbox_policy_drift(
    home, tmp_path, monkeypatch, record, agent, expected_drifts
):
    """Doctor WARNs on issued-vs-declared [agent.auth] drift and names booley session refresh."""
    pin_issued(monkeypatch, record)
    if agent is None:
        path = tmp_path / ".booley" / "config" / "booley.toml"
        doc = tomlkit.parse(path.read_bytes().decode("utf-8"))
        doc.pop("agent", None)
        path.write_bytes(tomlkit.dumps(doc).encode("utf-8"))
        findings = list(run_doctor(tmp_path).findings)
    else:
        findings = _findings(tmp_path, **agent)

    warns = {f.subject: f for f in _drift_warns(findings)}
    assert set(warns) == set(expected_drifts)
    for cli, (declared, issued) in expected_drifts.items():
        row = warns[cli]
        assert f"'{declared}'" in row.message
        assert f"'{issued}'" in row.message
        assert "booley session refresh" in row.fix


def _set_agent_auth(root: Path, auth: str | dict[str, str]) -> None:
    path = root / ".booley" / "config" / "booley.toml"
    doc = tomlkit.parse(path.read_bytes().decode("utf-8"))
    doc["agent"] = {"auth": auth}
    path.write_bytes(tomlkit.dumps(doc).encode("utf-8"))


def test_doctor_and_auth_status_report_linked_worktree_only_policy_drift(
    home, tmp_path, monkeypatch, capsys
):
    """Linked-worktree-only [agent.auth] drift is surfaced by both Doctor and auth --status."""
    import argparse

    from booley.harness import auth_cmd
    from tests.git_support import git, repository

    main = repository(tmp_path / "main")
    write_project(main)
    _set_agent_auth(main, "subscription")
    git(main, "add", "-A")
    git(main, "commit", "-q", "-m", "init")
    wt = tmp_path / "wt"
    git(main, "worktree", "add", "-q", str(wt), "-b", "wt-branch")
    if not (wt / ".booley").exists():
        shutil.copytree(main / ".booley", wt / ".booley")
    drifted = {"claude": "subscription", "codex": "api_key"}
    _set_agent_auth(wt, drifted)

    pin_issued(monkeypatch, "claude=subscription,codex=subscription")
    monkeypatch.setenv("OPENAI_API_KEY", "SYNTHETIC_API_KEY")

    warns = _drift_warns(list(run_doctor(wt).findings))
    assert len(warns) == 1
    assert warns[0].subject == "codex"
    assert "linked worktree" in warns[0].message
    assert str(main) in warns[0].fix and "booley session refresh" in warns[0].fix

    capsys.readouterr()
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    assert auth_cmd.run_auth(argparse.Namespace(status=True, app=None), wt) == 1
    out = capsys.readouterr().out
    assert "linked worktree" in out and str(main) in out and "booley session refresh" in out

    # When BOOLEY_DIR points at main/.booley (Sandbox layout), linked-worktree drift is still
    # surfaced, and deduplicated once main declares the same drifted policy.
    monkeypatch.setenv("BOOLEY_DIR", str(main / ".booley"))
    assert auth_cmd.run_auth(argparse.Namespace(status=True, app=None), wt) == 1
    out_mounted = capsys.readouterr().out
    assert "linked worktree" in out_mounted and str(main) in out_mounted

    _set_agent_auth(main, drifted)
    assert len(_drift_warns(list(run_doctor(wt).findings))) == 1
    capsys.readouterr()
    auth_cmd.run_auth(argparse.Namespace(status=True, app=None), wt)
    out_both = capsys.readouterr().out
    assert out_both.count("booley session refresh") == 1
    assert "linked worktree" not in out_both


def test_doctor_in_sandbox_malformed_agent_keeps_issued_policy(home, tmp_path, monkeypatch):
    """Malformed [agent] in booley.toml still grades credentials under issued BOOLEY_AGENT_CLIS."""
    pin_issued(monkeypatch, "claude=api_key,codex=api_key")
    monkeypatch.setenv("OPENAI_API_KEY", "SYNTHETIC_API_KEY")

    findings = credential_findings(tmp_path, {"agent": {"auth": "bogus"}})

    assert any(
        f.severity is Severity.PASS
        and f.message.startswith("Codex auth:")
        and "OPENAI_API_KEY" in f.message
        for f in findings
    )
    assert _drift_warns(findings) == []


def test_doctor_matching_retired_and_host_no_drift(home, tmp_path, monkeypatch):
    """Matching issued policy, retired auth='auto', and host runs emit no policy-drift WARN."""
    pin_issued(monkeypatch, "claude=subscription,codex=subscription")
    assert _drift_warns(_findings(tmp_path, auth="subscription")) == []

    retired = _findings(tmp_path, auth="auto")
    assert _pin_fails(retired)
    assert _drift_warns(retired) == []

    pin_venue(monkeypatch, inside=False)
    monkeypatch.setenv("BOOLEY_AGENT_CLIS", "claude=api_key,codex=api_key")
    assert _drift_warns(_findings(tmp_path, auth="subscription")) == []


def test_auth_status_linked_worktree_main_drift_and_retired_secondary(
    home, tmp_path, monkeypatch, capsys
):
    """Linked-worktree auth --status surfaces main-only/distinct drift and tolerates retired entries."""
    import argparse

    from booley.harness import auth_cmd
    from tests.git_support import git, repository

    main = repository(tmp_path / "main")
    write_project(main)
    _set_agent_auth(main, "subscription")
    git(main, "add", "-A")
    git(main, "commit", "-q", "-m", "init")
    wt = tmp_path / "wt"
    git(main, "worktree", "add", "-q", str(wt), "-b", "wt-branch")
    if not (wt / ".booley").exists():
        shutil.copytree(main / ".booley", wt / ".booley")

    pin_issued(monkeypatch, "claude=subscription,codex=subscription")

    # Main-only drift with BOOLEY_DIR unset still warns about main's drift.
    _set_agent_auth(main, {"claude": "subscription", "codex": "api_key"})
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    capsys.readouterr()
    assert auth_cmd.run_auth(argparse.Namespace(status=True, app=None), wt) == 1
    out_main = capsys.readouterr().out
    assert "codex: booley.toml declares [agent.auth] 'api_key'" in out_main
    assert "booley session refresh" in out_main
    assert "linked worktree" not in out_main

    # Distinct main and worktree drifts with BOOLEY_DIR unset surface both.
    _set_agent_auth(wt, {"claude": "subscription", "codex": "gateway"})
    assert auth_cmd.run_auth(argparse.Namespace(status=True, app=None), wt) == 1
    out_both = capsys.readouterr().out
    assert "codex: booley.toml declares [agent.auth] 'api_key'" in out_both
    assert "linked worktree's booley.toml declares [agent.auth] 'gateway'" in out_both

    # A retired entry in the secondary worktree must not hide another CLI's valid drift.
    _set_agent_auth(main, "subscription")
    _set_agent_auth(wt, {"claude": "auto", "codex": "api_key"})
    monkeypatch.setenv("BOOLEY_DIR", str(main / ".booley"))
    assert auth_cmd.run_auth(argparse.Namespace(status=True, app=None), wt) == 1
    out_retired = capsys.readouterr().out
    assert "linked worktree's booley.toml declares [agent.auth] 'api_key'" in out_retired
    assert "claude:" not in out_retired.split("codex:", 1)[1]
