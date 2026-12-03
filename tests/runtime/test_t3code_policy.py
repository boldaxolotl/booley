"""Narrowing the T3 Code policy of a Sandbox Image to a Project's Agent CLIs."""

from __future__ import annotations

import json

import pytest
from tests.session_issuance_support import SHIPPED_T3_POLICY

from booley.runtime.t3code_policy import narrowed_policy


def test_narrowing_never_adds_a_driver_the_image_does_not_allow() -> None:
    base = b'{"limits": {"providers": {"allowedDrivers": ["codex"]}}}'

    assert narrowed_policy(base, {"claude": "subscription", "codex": "subscription"}) == base


def _script_ids(raw: bytes) -> list[str]:
    return [s["id"] for s in json.loads(raw)["settings"]["defaultProjectScripts"]["value"]]


def test_sandbox_login_adds_signin_actions_only_for_subscription_clis() -> None:
    base_ids = ["booley-worktree-prepare", "booley-dashboard"]
    both = json.loads(
        narrowed_policy(
            SHIPPED_T3_POLICY,
            {"claude": "subscription", "codex": "subscription"},
            sandbox_login=True,
        )
    )
    scripts = both["settings"]["defaultProjectScripts"]
    assert scripts["locked"] is True
    assert [s["id"] for s in scripts["value"]] == [
        *base_ids,
        "booley-signin-claude",
        "booley-signin-codex",
    ]
    assert scripts["value"][2] == {
        "id": "booley-signin-claude",
        "name": "Sign in to Claude",
        "command": "claude auth login && python -m booley.harness.incontainer_t3 post-signin",
        "icon": "configure",
        "runOnWorktreeCreate": False,
    }
    assert scripts["value"][3] == {
        "id": "booley-signin-codex",
        "name": "Sign in to Codex",
        "command": "codex login --device-auth",
        "icon": "configure",
        "runOnWorktreeCreate": False,
    }

    mixed = narrowed_policy(
        SHIPPED_T3_POLICY, {"claude": "subscription", "codex": "api_key"}, sandbox_login=True
    )
    assert _script_ids(mixed) == [*base_ids, "booley-signin-claude"]
    codex_only = narrowed_policy(SHIPPED_T3_POLICY, {"codex": "subscription"}, sandbox_login=True)
    assert json.loads(codex_only)["limits"]["providers"]["allowedDrivers"] == ["codex"]
    assert _script_ids(codex_only) == [*base_ids, "booley-signin-codex"]
    assert (
        narrowed_policy(
            SHIPPED_T3_POLICY, {"claude": "api_key", "codex": "gateway"}, sandbox_login=True
        )
        == SHIPPED_T3_POLICY
    )
    assert (
        _script_ids(narrowed_policy(SHIPPED_T3_POLICY, {"claude": "visitor"}, sandbox_login=True))
        == base_ids
    )
    codex_image = json.dumps(
        json.loads(SHIPPED_T3_POLICY) | {"limits": {"providers": {"allowedDrivers": ["codex"]}}}
    ).encode("utf-8")
    assert _script_ids(
        narrowed_policy(
            codex_image, {"claude": "subscription", "codex": "subscription"}, sandbox_login=True
        )
    ) == [*base_ids, "booley-signin-codex"]
    from booley.runtime.t3code_policy import narrowed_policy_with_signin_status

    no_driver_bytes, no_driver_added = narrowed_policy_with_signin_status(
        codex_image, {"claude": "subscription"}, sandbox_login=True
    )
    assert no_driver_added is False
    assert _script_ids(no_driver_bytes) == base_ids
    malformed = b'{"limits": {"providers": {"allowedDrivers": ["codex"]}}, "settings": {}}'
    with pytest.raises(ValueError, match="defaultProjectScripts"):
        narrowed_policy(malformed, {"codex": "subscription"}, sandbox_login=True)


def test_flag_off_adds_no_signin_actions() -> None:
    policies = {"claude": "subscription", "codex": "subscription"}
    assert narrowed_policy(SHIPPED_T3_POLICY, policies, sandbox_login=False) == SHIPPED_T3_POLICY
    assert narrowed_policy(SHIPPED_T3_POLICY, policies) == SHIPPED_T3_POLICY
