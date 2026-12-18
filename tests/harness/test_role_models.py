"""Tests for the Agent CLI set (``[agent]``) and per-Specialist model pins (``[models]``).

Covers parsing/validation, resolution in AgentSettings, the eager loader and the
Specialist subprocess (lazy) path, Sandbox credential policy, and Doctor's audits.
Symbols added with the per-Specialist model table are imported inside test bodies so
these tests fail in their bodies, not at collection, against older code.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

from booley.audit import project_schema
from booley.audit.config_common import ConfigFindingSeverity
from booley.config import agent as bc
from booley.config.agent import AgentSettings, BackendConfigError, load_agent_settings
from tests.harness.agent_auth_support import pin_venue

# Booley's built-in models per Agent CLI: (Specialist model, internal model, Specialist effort).
_BUILTIN = {
    "claude": ("claude-opus-5-5", "claude-sonnet-5-5", None),
    "codex": ("gpt-6.1-sol", "gpt-6-luna", "high"),
}


# Literal (not bc.SPECIALISTS) so collection works on any version; the drift guard
# below keeps the Specialist vocabulary itself honest.
_SPECIALIST_NAMES = ("coverage_analyst", "reviewer")


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    """Isolate from ambient harness hand-offs and any installed global config."""
    for var in (
        "BOOLEY_PRIMARY_PROVIDER",
        "BOOLEY_PRIMARY_AUTH",
        "BOOLEY_DIR",
        "BOOLEY_AGENT_APP",
    ):
        monkeypatch.delenv(var, raising=False)
    bc.set_agent_settings(None)
    pin_venue(monkeypatch, inside=False)
    yield
    bc.set_agent_settings(None)


def _write_toml(root: Path, body: str) -> Path:
    """Create a project whose .booley/booley.toml holds *body*."""
    project_data = root / ".booley"
    (project_data / "config").mkdir(parents=True, exist_ok=True)
    (project_data / "config" / "booley.toml").write_text(body)
    return root


# --- load path ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("cli", "body"),
    [
        ("claude", '[agent]\nprovider = "claude"\nauth = "subscription"\n'),
        (
            "codex",
            '[agent]\nauth = "subscription"\n\n[models]\n'
            'coverage_analyst = "gpt-6.1-sol"\nreviewer = "gpt-6.1-sol"\n',
        ),
    ],
)
def test_older_config_and_its_migration_keep_todays_models(tmp_path, cli, body):
    """A Claude ``provider`` + string ``auth`` loads as before; Codex keeps its models
    through the ``[models]`` lines the retired-key refusal gives."""
    _write_toml(tmp_path, body)
    settings = load_agent_settings(tmp_path)
    specialist_model, _internal, effort = _BUILTIN[cli]

    assert settings.auth_for(cli) == "subscription"
    for name in sorted(bc.SPECIALISTS):
        assert settings.cli_for_specialist(name) == cli
        assert settings.model_for_specialist(name) == specialist_model
    assert settings.internal_model() == _BUILTIN["claude"][1]
    assert settings.effort_for(cli) == effort


_EFFORT_KEYS = ("codex_effort", "medium", "high")


@pytest.mark.parametrize(
    ("body", "keys"),
    [
        ('[models]\nreviewer = "o3-mini"\n', ("reviewer",)),
        ('[agent]\ndefault = "claude"\nprovider = "codex"\n', ("default", "provider")),
        ('[agent.auth]\nclaude = "gateway"\n', ("[agent.auth] claude",)),
        pytest.param('[models]\ncodex_effort = "turbo"\n', _EFFORT_KEYS, id="effort-bad"),
        pytest.param('[models]\ncodex_effort = ""\n', _EFFORT_KEYS, id="effort-empty"),
        pytest.param('[models]\ncodex_effort = "HIGH"\n', _EFFORT_KEYS, id="effort-case"),
        pytest.param('[models]\ncodex_effort = " high "\n', _EFFORT_KEYS, id="effort-pad"),
        pytest.param("[models]\ncodex_effort = 3\n", _EFFORT_KEYS, id="effort-int"),
        pytest.param('[models]\ncodex_effort = ["medium"]\n', _EFFORT_KEYS, id="effort-list"),
    ],
)
def test_invalid_config_fails_loading_naming_key(tmp_path, body, keys):
    """Loading and Doctor's audit refuse the same config with the same message."""
    from booley.audit.agent_schema import audit_agent_table, audit_models_table

    _write_toml(tmp_path, body)
    with pytest.raises(BackendConfigError) as excinfo:
        load_agent_settings(tmp_path)
    message = str(excinfo.value)
    for key in keys:
        assert key in message

    data = tomllib.loads(body)
    findings = audit_agent_table(data).findings + audit_models_table(data).findings
    fails = [f for f in findings if f.severity is ConfigFindingSeverity.FAIL]
    assert [f.message for f in fails] == [message]
    if "codex_effort" in keys:
        assert "codex_effort" in fails[0].fix and "high" in fails[0].fix


def test_codex_effort_setting_loads_defaults_and_audits(tmp_path, monkeypatch):
    """Unset codex_effort defaults to high; configured values load on all paths and audit PASS."""
    from booley.audit.agent_schema import audit_models_table

    _write_toml(tmp_path, "")
    default = load_agent_settings(tmp_path)
    assert (default.codex_effort, default.effort_for("codex"), default.effort_for("claude")) == (
        None,
        "high",
        None,
    )
    assert audit_models_table({}).findings == ()

    body = '[models]\ncodex_effort = "medium"\n'
    _write_toml(tmp_path, body)
    monkeypatch.setenv("BOOLEY_DIR", str(tmp_path / ".booley"))
    bc.set_agent_settings(None)
    for loaded in (
        load_agent_settings(tmp_path),
        bc.get_agent_settings(),
        bc.worktree_agent_settings(tmp_path),
    ):
        assert (loaded.codex_effort, loaded.effort_for("codex")) == ("medium", "medium")
        assert loaded.effort_for("claude") is None
    assert bc.parse_models_section(
        {"codex_effort": "low", "reviewer": "gpt-6.1-sol"}, "codex"
    ) == {"reviewer": "gpt-6.1-sol"}
    (finding,) = audit_models_table(tomllib.loads(body)).findings
    assert (finding.severity, finding.message) == (
        ConfigFindingSeverity.PASS,
        "booley.toml [models] codex_effort: medium",
    )


def test_stale_mutation_tester_key_reports_retired_flow(tmp_path):
    """A ``[models] mutation_tester`` left from an older release is reported as retired."""
    from booley.audit.agent_schema import audit_models_table

    expected = (
        "booley.toml [models] mutation_tester is retired: the mutation_tester Specialist "
        "is now the mutation Flow and uses no model; delete the key."
    )
    body = '[models]\nmutation_tester = "claude-opus-5-5"\n'
    _write_toml(tmp_path, body)

    with pytest.raises(BackendConfigError) as excinfo:
        load_agent_settings(tmp_path)
    assert str(excinfo.value) == expected

    (finding,) = audit_models_table(tomllib.loads(body)).findings
    assert finding.severity is ConfigFindingSeverity.FAIL
    assert finding.message == expected
    assert "delete [models] mutation_tester" in finding.fix


def test_unknown_models_key_says_delete_without_rename(tmp_path):
    """A typo'd ``[models]`` key gets delete-only advice, identical in loader and Doctor."""
    from booley.audit.agent_schema import audit_models_table

    expected = (
        "booley.toml [models] has an unknown key 'reviwer'; "
        "valid keys are codex_effort, coverage_analyst, reviewer; delete [models] reviwer."
    )
    body = '[models]\nreviwer = "claude-opus-5-5"\n'
    _write_toml(tmp_path, body)

    with pytest.raises(BackendConfigError) as excinfo:
        load_agent_settings(tmp_path)
    assert str(excinfo.value) == expected
    assert "rename" not in str(excinfo.value)

    (finding,) = audit_models_table(tomllib.loads(body)).findings
    assert finding.message == expected


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (
            '[models]\nstandard = "claude-sonnet-5-5"\n',
            ["[models]", *(f'{n} = "claude-sonnet-5-5"' for n in _SPECIALIST_NAMES)],
        ),
        (
            '[agent]\ndefault = "claude"\n\n[models.roles]\nreviewer = "gpt-6-luna"\n',
            ["[models]", 'reviewer = "gpt-6-luna"', 'coverage_analyst = "claude-opus-5-5"'],
        ),
    ],
)
def test_retired_model_keys_fail_with_migration_entries(tmp_path, body, expected):
    """Tier keys and ``[models.roles]`` fail, showing the equivalent new lines."""
    _write_toml(tmp_path, body)
    with pytest.raises(BackendConfigError) as excinfo:
        load_agent_settings(tmp_path)
    lines = str(excinfo.value).splitlines()
    for line in expected:
        assert line in lines
    assert not any(line.startswith(("[agent]", "clis", "default")) for line in lines)


@pytest.mark.parametrize(
    ("body", "lines"),
    [
        pytest.param(
            '[agent]\ndefault = "codex"\n\n[models]\nreviewer = "gpt-6.1-sol"\n',
            ['coverage_analyst = "gpt-6.1-sol"'],
            id="default-codex",
        ),
        pytest.param(
            '[agent]\nclis = ["codex"]\n',
            ['coverage_analyst = "gpt-6.1-sol"', 'reviewer = "gpt-6.1-sol"'],
            id="clis-codex",
        ),
    ],
)
def test_retired_cli_choice_fails_loading_with_models_lines(tmp_path, monkeypatch, body, lines):
    """A retired key that would run Specialists on Codex refuses, giving the lines that keep
    each unpinned Specialist there, in the eager and the lazy loader alike."""
    _write_toml(tmp_path, body)
    with pytest.raises(BackendConfigError) as eager:
        load_agent_settings(tmp_path)
    monkeypatch.setenv("BOOLEY_DIR", str(tmp_path / ".booley"))
    with pytest.raises(BackendConfigError) as lazy:
        bc.get_agent_settings()

    message = str(eager.value)
    assert str(lazy.value) == message
    shown = message.splitlines()
    assert shown[shown.index("[models]") + 1 :][: len(lines)] == lines
    assert "retired" in message and "delete [agent]" in message


@pytest.mark.parametrize(
    ("env", "body", "expected"),
    [
        pytest.param(
            {"BOOLEY_PRIMARY_PROVIDER": "codex"},
            '[agent]\nauth = "subscription"\n',
            "claude",
            id="provider-env",
        ),
        # BOOLEY_AGENT_APP no longer names the CLI: the launch picks it (placeholder Claude).
        pytest.param({"BOOLEY_AGENT_APP": "codex"}, "", "claude", id="agent-app-codex"),
        pytest.param({"BOOLEY_AGENT_APP": "none"}, "", "claude", id="agent-app-none"),
        # Retired keys that keep Specialists on Claude are ignored.
        pytest.param(
            {},
            '[agent]\nclis = ["claude", "codex"]\ndefault = "claude"\n',
            "claude",
            id="retired-claude-keys",
        ),
        # A [models] string of either prefix loads.
        pytest.param({}, '[models]\nreviewer = "gpt-6.1-sol"\n', "claude", id="models-only-gpt"),
    ],
)
def test_eager_and_lazy_resolve_the_same_default_cli(
    tmp_path, monkeypatch, caplog, env, body, expected
):
    """The MCP server's eager loader and a Specialist's lazy loader agree on the CLI, and
    every load leaves the default CLI to the launch."""
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    _write_toml(tmp_path, body)

    with caplog.at_level("WARNING", logger=bc.__name__):
        eager = load_agent_settings(tmp_path)
        bc.set_agent_settings(None)
        monkeypatch.setenv("BOOLEY_DIR", str(tmp_path / ".booley"))
        lazy = bc.get_agent_settings()

    assert (eager.default_cli, lazy.default_cli) == (expected, expected)
    for settings in (eager, lazy):
        assert settings.default_picked_at_launch
        if "[models]" in body:
            assert settings.cli_for_specialist("reviewer") == "codex"
    ignored = "BOOLEY_PRIMARY_PROVIDER is retired and ignored; remove it from the environment"
    assert caplog.messages.count(ignored) == (2 if "BOOLEY_PRIMARY_PROVIDER" in env else 0)


def test_model_settings_maps_each_model_to_its_keys():
    """Every Specialist model maps to the key selecting it."""
    settings = AgentSettings(specialist_models={"reviewer": "gpt-6-luna"})
    assert settings.model_settings() == {
        "claude-opus-5-5": ("[models] coverage_analyst",),
        "gpt-6-luna": ("[models] reviewer",),
    }


def test_project_cli_policies_accept_codex_gateway(tmp_path):
    """A Booley-issued Sandbox may route Codex through the gateway; Claude never."""
    booley_dir = tmp_path / ".booley"
    _write_toml(tmp_path, '[agent]\nauth = "gateway"\n')
    assert bc.project_cli_policies(tmp_path, booley_dir=booley_dir) == (
        ("claude", "subscription"),
        ("codex", "gateway"),
    )

    _write_toml(tmp_path, '[agent.auth]\nclaude = "subscription"\ncodex = "gateway"\n')
    assert bc.project_credential_policies(tmp_path, booley_dir=booley_dir).policies == {
        "claude": "subscription",
        "codex": "gateway",
    }

    _write_toml(tmp_path, '[agent.auth]\nclaude = "gateway"\n')
    with pytest.raises(BackendConfigError, match="gateway"):
        bc.project_cli_policies(tmp_path, booley_dir=booley_dir)

    _write_toml(tmp_path, '[agent.auth]\nclaude = "api_key"\ncodex = "subscription"\n')
    assert bc.project_cli_policies(tmp_path, booley_dir=booley_dir) == (
        ("claude", "api_key"),
        ("codex", "subscription"),
    )


def test_auth_table_may_name_one_cli(tmp_path):
    """Every Sandbox offers both CLIs; the one the table leaves out bills its subscription."""
    _write_toml(tmp_path, '[agent.auth]\ncodex = "api_key"\n')

    assert load_agent_settings(tmp_path).auth_for("codex") == "api_key"
    found = bc.project_credential_policies(tmp_path, booley_dir=tmp_path / ".booley")
    assert dict(found.policies) == {"claude": "subscription", "codex": "api_key"}


def test_malformed_clis_entries_fail_naming_the_key(tmp_path):
    """A nested list or table in ``clis`` is a config error, not an unhashable crash."""
    for entry in ('["claude"]', "{ a = 1 }", '"claude", "claude"', '"gemini"'):
        _write_toml(tmp_path, f"[agent]\nclis = [{entry}]\n")
        with pytest.raises(BackendConfigError, match="clis"):
            load_agent_settings(tmp_path)


def test_models_audit_reports_an_environment_error_without_an_agent_table(monkeypatch):
    """With no ``[agent]`` table to report it, the ``[models]`` audit reports the failure."""
    from booley.audit.agent_schema import audit_models_table

    def _boom(_data):
        raise BackendConfigError("environment boom")

    monkeypatch.setattr(bc, "retired_cli_keys", _boom)
    audit = audit_models_table({"models": {"reviewer": "claude-opus-5-5"}})

    assert [f.message for f in audit.findings] == ["environment boom"]


# --- vocabulary drift guard --------------------------------------------------


def test_specialists_match_registered_specialist_names():
    """SPECIALISTS is hand-maintained; this fails if a Specialist is added or renamed.

    The config layer can't import the MCP tool registry (bare Specialist
    subprocesses import it at startup), so the vocabulary is a literal. This
    test keeps it honest, including for Specialists hidden via registry.SKIP_MODULES.
    """
    from booley.mcp.registry import extract_mcp_tool_info

    specialists_dir = Path(bc.__file__).resolve().parent.parent / "specialists"
    specialists = {
        info.name
        for py_file in sorted(specialists_dir.glob("*.py"))
        if (info := extract_mcp_tool_info(py_file, builtin=True)) and info.kind == "specialist"
    }
    assert specialists, "no specialists discovered — the AST probe broke, not the vocabulary"
    assert specialists == bc.SPECIALISTS


# --- Doctor ------------------------------------------------------------------


def test_models_is_a_recognized_top_level_table():
    audit = project_schema.audit_known_tables({"models": {}})
    assert audit.findings == ()


@pytest.mark.parametrize(
    ("record", "hand_off", "expected"),
    [
        (
            "claude=subscription,codex=api_key",
            "subscription",
            {"claude": "subscription", "codex": "api_key"},
        ),
        (
            "claude=gateway,codex=subscription",  # malformed: Claude never takes the gateway
            "api_key",
            {"claude": "api_key", "codex": "api_key"},
        ),
    ],
    ids=["spec-record", "malformed-record"],
)
def test_sandbox_settings_take_each_cli_policy_from_spec_record(
    monkeypatch, record, hand_off, expected
):
    """A Specialist subprocess reads each CLI's policy from the issued spec record, and
    applies the hand-off to every CLI when the record is malformed."""
    data: dict[str, object] = {}
    monkeypatch.setenv("BOOLEY_AGENT_CLIS", record)
    monkeypatch.setenv("BOOLEY_PRIMARY_AUTH", hand_off)

    settings = bc.settings_from_data(data, lazy=True)

    assert dict(settings.auth) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "claude",
        "claude=bogus",
        "gemini=subscription",
        "claude=subscription,claude=subscription",
        "claude=gateway",
        "=subscription",
        "claude=auto",
    ],
)
def test_cli_record_decoding_is_strict(raw):
    with pytest.raises(ValueError):
        bc.decode_cli_policies(raw)


def test_cli_record_round_trips_in_order():
    policies = {"codex": "api_key", "claude": "subscription"}
    assert bc.decode_cli_policies(bc.encode_cli_policies(policies)) == policies
    assert bc.decode_cli_policies("") == {}


def test_project_credential_policies_name_each_cli_policy(tmp_path):
    _write_toml(tmp_path, '[agent.auth]\ncodex = "api_key"\n')
    found = bc.project_credential_policies(tmp_path, booley_dir=tmp_path / ".booley")
    assert dict(found.policies) == {"claude": "subscription", "codex": "api_key"}
    assert (found.issued_clis("codex"), found.issued_clis("none")) == (
        ("claude", "codex"),
        ("none",),
    )


# --- hidden [models] fallback list (#2836, ADR 0084 amendment) -------------------


@pytest.mark.parametrize(
    ("line", "fragment"),
    [
        ("reviewer = []", "[models] reviewer is an empty list"),
        ("reviewer = [1]", "[models] reviewer entry 1 must be a model ID string"),
        ('reviewer = [["gpt-6-luna"]]', "[models] reviewer entry 1 must be a model ID string"),
        (
            'reviewer = ["claude-opus-5-5", ""]',
            "[models] reviewer entry 2 must be a model ID string",
        ),
        ('reviewer = ["llama-3"]', "[models] reviewer entry 'llama-3' names no known Agent CLI"),
    ],
)
def test_model_list_shape_errors_fail_loading_naming_key(tmp_path, line, fragment):
    """An empty list or a bad entry fails loading and names the ``[models]`` key."""
    _write_toml(tmp_path, f"[models]\n{line}\n")

    with pytest.raises(BackendConfigError) as excinfo:
        load_agent_settings(tmp_path)

    assert fragment in str(excinfo.value)


def test_model_list_and_string_pins_load_whatever_their_cli(tmp_path):
    """A list loads with entries of both CLIs; a string pin loads and runs on its CLI."""
    _write_toml(tmp_path, '[models]\nreviewer = ["claude-opus-5-5", "gpt-6-luna"]\n')

    settings = load_agent_settings(tmp_path)

    assert settings.model_candidates("reviewer") == ("claude-opus-5-5", "gpt-6-luna")
    assert settings.model_for_specialist("reviewer") == "claude-opus-5-5"
    assert settings.cli_for_specialist("reviewer") == "claude"
    assert settings.model_candidates("coverage_analyst") is None
    assert settings.model_settings()["gpt-6-luna"] == ("[models] reviewer",)

    _write_toml(tmp_path, '[models]\nreviewer = "gpt-6-luna"\n')
    assert load_agent_settings(tmp_path).cli_for_specialist("reviewer") == "codex"


def test_model_list_gateway_pin_replaces_codex_entries(tmp_path):
    """The gateway fixes the model server-side: Codex entries collapse to the pin."""
    settings = AgentSettings(
        default_cli="claude",
        specialist_models={"reviewer": ("gpt-6-luna", "gpt-6-astra", "claude-opus-5-5")},
        model_pin="gpt-6-luna",
    )

    assert settings.model_candidates("reviewer") == ("gpt-6-luna", "claude-opus-5-5")


def test_worktree_resolver_reads_the_checkout_without_installing(tmp_path, monkeypatch):
    """The read-only resolver gives a checkout's pins and auth and leaves the cache alone."""
    checkout = tmp_path / "checkout"
    _write_toml(
        checkout,
        '[agent.auth]\nclaude = "subscription"\n\n[models]\nreviewer = "claude-pinned-test"\n',
    )
    monkeypatch.setenv("BOOLEY_AGENT_CLIS", "codex=api_key")
    sentinel = bc.settings_from_data({}, lazy=False)
    bc.set_agent_settings(sentinel)
    try:
        settings = bc.worktree_agent_settings(checkout)
        assert bc.get_agent_settings() is sentinel
    finally:
        bc.set_agent_settings(None)

    assert settings.model_for_specialist("reviewer") == "claude-pinned-test"
    assert settings.default_cli == "claude"
    assert settings.auth_for("claude") == "subscription"
    assert settings.auth_for("codex") == "api_key"

    other_project = tmp_path / "other"
    _write_toml(
        other_project, '[agent]\nauth = "subscription"\n\n[models]\nreviewer = "gpt-6-other"\n'
    )
    uninit = tmp_path / "uninit"
    uninit.mkdir()
    monkeypatch.setenv("BOOLEY_DIR", str(other_project / ".booley"))
    assert bc.worktree_agent_settings(uninit).model_for_specialist("reviewer") == "gpt-6-other"
    assert dict(bc.project_credential_policies(uninit).policies) == {
        "claude": "subscription",
        "codex": "subscription",
    }
    assert not (uninit / ".booley").exists()
