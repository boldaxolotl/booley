"""Cases from ``test_doctor_agent_clis.py`` that exercise real OS behavior on a Windows host."""

from __future__ import annotations

from pathlib import Path

import pytest
import tomlkit

from booley.audit.diagnostic_results import Severity
from booley.runtime import auth_token
from tests.harness.agent_auth_support import pin_venue
from tests.harness.doctor_run_support import place_on_host, run_host_doctor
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
    """Doctor grades every Agent CLI on the host; inside a Sandbox offering none, each CLI a
    [models] string pins. Each under the policy the runtime resolves for it."""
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
    audit = doctor_agent_credentials._agent_audit(project)

    runtime = settings_from_data(data, lazy=False, keep_retired_auth=True)
    pinned = ("codex",) if models is _PINNED_CODEX else ()
    assert audit.graded == (pinned if inside else ("claude", "codex"))
    # The runtime holds a policy for every Agent CLI; Doctor grades the ones it uses.
    assert {c: audit.policy(c) for c in audit.graded} == {
        c: runtime.auth_for(c) for c in audit.graded
    }
    if codex_policy is not None:
        assert audit.policy("codex") == codex_policy


def _write_agent(root: Path, agent: dict[str, object], models: object) -> None:
    """Set the Project's ``[agent]`` table to *agent* and its ``[models]`` to *models*."""
    path = root / ".booley" / "config" / "booley.toml"
    document = tomlkit.parse(path.read_bytes().decode("utf-8"))
    document["agent"] = agent
    document["models"] = models
    path.write_bytes(tomlkit.dumps(document).encode("utf-8"))


def _linked_worktree_without_features(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, agent: dict[str, object], models: object
) -> Path:
    from tests.booley_checkouts_support import commit_all, init_repo, isolate_git, snapshot

    isolate_git(tmp_path, monkeypatch)
    _write_agent(tmp_path, agent, models)
    init_repo(tmp_path)
    commit_all(tmp_path)
    return snapshot(tmp_path)


@pytest.mark.parametrize(
    "case",
    [
        "host-signed-out",
        "host-signed-in",
        "no-auth",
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
    """AC2: host Doctor defers subscription CLIs to the Sandbox without host-login or rotation findings."""
    target = tmp_path
    agent: dict[str, object] = {"auth": "subscription"}
    if case == "host-signed-in":
        _login(home, "claude")
        _login(home, "codex")
    elif case == "no-auth":
        agent = {}
    elif case == "mixed-api-key":
        agent["auth"] = {"claude": "subscription", "codex": "api_key"}
    elif case == "mixed-gateway":
        _login(home, "codex")
        agent["auth"] = {"claude": "subscription", "codex": "gateway"}
    elif case == "external-booley-dir":
        ext = tmp_path.parent / f"{tmp_path.name}-ext-booley"
        (ext / "config").mkdir(parents=True, exist_ok=True)
        (ext / "config" / "booley.toml").write_bytes(b'[agent]\nauth = "subscription"\n')
        monkeypatch.setenv("BOOLEY_DIR", str(ext))
    elif case == "linked-worktree":
        target = _linked_worktree_without_features(tmp_path, monkeypatch, agent, _LISTED_CODEX)
    if case != "linked-worktree":
        _write_agent(target, agent, _LISTED_CODEX)
    place_on_host(monkeypatch)
    findings = list(run_host_doctor(monkeypatch, target).findings)
    notes = [f.message for f in findings if f.severity is Severity.NOTE]
    assert any("Claude Code:" in m and "checked inside the Sandbox" in m for m in notes)
    assert not _with_id(findings, "agent.credential-missing", "claude")
    assert not [
        f for f in findings if f.check_id in ("agent.backend-health", "agent.rotation-risk")
    ]
    assert not [f for f in findings if "rotation-free" in f.message]
    # A missing auth fails only in a hand-written Sandbox (ADR 0110).
    assert not [f for f in findings if f.check_id == "agent.credential-policy"]
    if case in ("host-signed-out", "host-signed-in", "no-auth", "linked-worktree"):
        assert any("Codex:" in m and "checked inside the Sandbox" in m for m in notes)
        assert not _with_id(findings, "agent.credential-missing", "codex")
    elif case == "mixed-api-key":
        assert _with_id(findings, "agent.credential-missing", "codex")[0].severity is Severity.WARN
    elif case == "mixed-gateway":
        assert any(
            f.severity is Severity.PASS and f.message.startswith("Codex auth:") for f in findings
        )


def test_doctor_leaves_stored_credential_permissions_to_host_doctor(home, tmp_path, monkeypatch):  # noqa: F811 -- shared fixture keeps its required name
    """A world-readable stored Codex API key is `booley host doctor`'s WARN, not Doctor's."""
    import os

    pin_venue(monkeypatch, inside=True)
    path = auth_token.store_token("sk-synthetic-codex-key", auth_token.APP_CODEX)
    path.chmod(0o644)
    if os.name == "nt":
        monkeypatch.setattr(auth_token, "stored_token_mode", lambda _app: 0o644)
        monkeypatch.setattr(auth_token, "stored_token_is_private", lambda _app: False)
    findings = _findings(tmp_path, models=_PINNED_CODEX, auth="api_key")
    assert not [f for f in findings if f.check_id == "agent.stored-credential-permissions"]

    place_on_host(monkeypatch)
    host_findings = run_host_doctor(monkeypatch, tmp_path).findings
    (perm,) = _with_id(host_findings, "agent.stored-credential-permissions", "codex")
    assert perm.severity is Severity.WARN
    assert "chmod 600" in perm.fix
