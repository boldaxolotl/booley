"""Cases from ``test_doctor_agent_clis.py`` that exercise real OS behavior on a Windows host."""

from __future__ import annotations

from pathlib import Path

import pytest
import tomlkit

from booley.audit.diagnostic_results import Severity
from booley.runtime import auth_token
from tests.harness.agent_auth_support import pin_venue
from tests.harness.doctor_run_support import run_doctor
from tests.harness.test_doctor_agent_clis import (
    _BOTH,
    _LISTED_CODEX,
    _PINNED_CODEX,
    _findings,
    _login,
    _with_id,
    home,  # noqa: F401  (fixture)
)

_CODEX_GATEWAY = {"auth": {"codex": "gateway"}}


@pytest.mark.parametrize(
    ("agent", "models", "inside", "handoff", "codex_policy"),
    [
        pytest.param({}, None, False, None, None, id="claude-only"),
        pytest.param(
            {"clis": _BOTH, "default": "claude"}, None, False, None, None, id="retired-keys"
        ),
        pytest.param({}, _PINNED_CODEX, False, None, "subscription", id="models-pin"),
        pytest.param(
            {"auth": {"claude": "api_key", "codex": "api_key"}},
            _LISTED_CODEX,
            False,
            None,
            "api_key",
            id="auth-table",
        ),
        pytest.param(
            _CODEX_GATEWAY, _PINNED_CODEX, False, None, "subscription", id="gateway-on-host"
        ),
        pytest.param(
            _CODEX_GATEWAY, _PINNED_CODEX, True, None, "gateway", id="gateway-in-sandbox"
        ),
        pytest.param({}, _PINNED_CODEX, True, "gateway", "gateway", id="gateway-handoff"),
    ],
)
def test_doctor_audits_what_the_runtime_resolves(
    tmp_path, monkeypatch, agent, models, inside, handoff, codex_policy
):
    """Doctor audits Claude, then each CLI a [models] entry runs on, each under the policy
    the runtime resolves for it."""
    from booley.config.agent import settings_from_data
    from booley.harness import doctor, doctor_agent_credentials

    for name in ("BOOLEY_PRIMARY_PROVIDER", "BOOLEY_AGENT_APP", "BOOLEY_AGENT_CLIS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("BOOLEY_PRIMARY_AUTH", raising=False)
    if handoff:
        monkeypatch.setenv("BOOLEY_PRIMARY_AUTH", handoff)
    pin_venue(monkeypatch, inside=inside)
    data = {"agent": agent, **({"models": models} if models else {})}
    project = doctor.ProjectAudit(tmp_path, tmp_path / ".booley", data, "")

    # private: a whole run shows the audit only through each CLI's rows.
    audit = doctor_agent_credentials._agent_audit(project, None)

    runtime = settings_from_data(data, lazy=False, keep_retired_auth=True)
    expected = ("claude",) if codex_policy is None else ("claude", "codex")
    assert (audit.default_cli, audit.allowed) == ("claude", expected)
    # The runtime holds a policy for every Agent CLI; Doctor audits the ones it uses.
    assert {c: audit.policy(c) for c in audit.allowed} == {
        c: runtime.auth_for(c) for c in audit.allowed
    }
    if codex_policy is not None:
        assert audit.policy("codex") == codex_policy


def _linked_worktree_without_features(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, agent: dict[str, object], models: object
) -> Path:
    from tests.booley_checkouts_support import commit_all, init_repo, isolate_git, snapshot

    isolate_git(tmp_path, monkeypatch)
    path = tmp_path / ".booley" / "booley.toml"
    doc = tomlkit.parse(path.read_bytes().decode("utf-8"))
    doc["agent"] = agent
    doc["models"] = models
    path.write_bytes(tomlkit.dumps(doc).encode("utf-8"))
    init_repo(tmp_path)
    commit_all(tmp_path)
    return snapshot(tmp_path)


@pytest.mark.parametrize(
    "case",
    [
        "host-signed-out",
        "host-signed-in",
        "mixed-api-key",
        "mixed-gateway",
        "external-booley-dir",
        "linked-worktree",
    ],
)
def test_sandbox_login_on_host_defers_subscription_without_host_login_or_rotation(
    home,  # noqa: F811 -- shared fixture keeps its required name
    tmp_path,
    monkeypatch,
    case,
):
    """AC2: on the host, subscription CLIs defer to the Sandbox without host-login or rotation findings."""
    target = tmp_path
    agent: dict[str, object] = {"auth": "subscription"}
    if case == "host-signed-in":
        _login(home, "claude")
        _login(home, "codex")
    elif case == "mixed-api-key":
        agent["auth"] = {"claude": "subscription", "codex": "api_key"}
    elif case == "mixed-gateway":
        _login(home, "codex")
        agent["auth"] = {"claude": "subscription", "codex": "gateway"}
    elif case == "external-booley-dir":
        ext = tmp_path.parent / f"{tmp_path.name}-ext-booley"
        ext.mkdir(exist_ok=True)
        (ext / "booley.toml").write_bytes(b'[agent]\nauth = "subscription"\n')
        monkeypatch.setenv("BOOLEY_DIR", str(ext))
    elif case == "linked-worktree":
        target = _linked_worktree_without_features(tmp_path, monkeypatch, agent, _LISTED_CODEX)
    findings = (
        list(run_doctor(target).findings)
        if case == "linked-worktree"
        else _findings(target, models=_LISTED_CODEX, **agent)
    )
    notes = [f.message for f in findings if f.severity is Severity.NOTE]
    assert any("Claude Code:" in m and "checked inside the Sandbox" in m for m in notes)
    assert not _with_id(findings, "agent.credential-missing", "claude")
    assert not [
        f for f in findings if f.check_id in ("agent.backend-health", "agent.rotation-risk")
    ]
    assert not [f for f in findings if "rotation-free" in f.message]
    if case in ("host-signed-out", "host-signed-in", "linked-worktree"):
        assert any("Codex:" in m and "checked inside the Sandbox" in m for m in notes)
        assert not _with_id(findings, "agent.credential-missing", "codex")
    elif case == "mixed-api-key":
        assert _with_id(findings, "agent.credential-missing", "codex")[0].severity is Severity.WARN
    elif case == "mixed-gateway":
        assert any(
            f.severity is Severity.PASS and f.message.startswith("Codex auth:") for f in findings
        )


def test_doctor_warns_when_stored_codex_api_key_is_world_readable(home, tmp_path, monkeypatch):  # noqa: F811 -- shared fixture keeps its required name
    """Doctor keeps warning on a world-readable stored Codex API key under api_key."""
    import os

    pin_venue(monkeypatch, inside=False)
    path = auth_token.store_token("sk-synthetic-codex-key", auth_token.APP_CODEX)
    path.chmod(0o644)
    if os.name == "nt":
        monkeypatch.setattr(auth_token, "stored_token_mode", lambda _app: 0o644)
        monkeypatch.setattr(auth_token, "stored_token_is_private", lambda _app: False)
    findings = _findings(tmp_path, models=_PINNED_CODEX, auth="api_key")
    (perm,) = _with_id(findings, "agent.stored-credential-permissions", "codex")
    assert perm.severity is Severity.WARN
    assert "chmod 600" in perm.fix
