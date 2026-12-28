"""Narrowing the T3 Code policy of a Sandbox Image to a Project's Agent CLIs."""

from __future__ import annotations

import json

import pytest
from tests.session_issuance_support import SHIPPED_T3_POLICY

from booley.runtime.t3code_policy import narrowed_policy


def test_narrowing_never_adds_a_driver_the_image_does_not_allow() -> None:
    base = b'{"limits": {"providers": {"allowedDrivers": ["codex"], "instances": {"codex": {"locked": true}}}}}'

    narrowed = narrowed_policy(base, {"claude": "api_key", "codex": "api_key"})

    assert _providers(narrowed)["allowedDrivers"] == ["codex"]


def _script_ids(raw: bytes) -> list[str]:
    return [s["id"] for s in json.loads(raw)["settings"]["defaultProjectScripts"]["value"]]


def _providers(raw: bytes) -> dict[str, object]:
    return json.loads(raw)["limits"]["providers"]


def test_narrowed_policy_always_locks_codex() -> None:
    both = {"claude": "api_key", "codex": "api_key"}
    claude, codex = {"claude": "api_key"}, {"codex": "api_key"}
    lock = {
        "codex": {
            "locked": True,
            "binaryPath": "/usr/local/libexec/booley/t3code_codex_launcher.py",
        }
    }
    locked_both = narrowed_policy(SHIPPED_T3_POLICY, both)
    assert _providers(locked_both) == {
        "allowedDrivers": ["claudeAgent", "codex"],
        "instances": lock,
    }
    assert narrowed_policy(locked_both, both) == locked_both
    assert _providers(narrowed_policy(SHIPPED_T3_POLICY, claude)) == {
        "allowedDrivers": ["claudeAgent"],
        "instances": lock,
    }
    sub_both = narrowed_policy(
        SHIPPED_T3_POLICY, {"claude": "subscription", "codex": "subscription"}
    )
    assert _script_ids(sub_both) == [
        "booley-worktree-prepare",
        "booley-dashboard",
        "booley-signin-claude",
        "booley-signin-codex",
    ]

    def raw(inst: object) -> bytes:
        return json.dumps(
            {"limits": {"providers": {"allowedDrivers": ["codex"], "instances": inst}}}
        ).encode()

    sib = raw({"claude": {"locked": False}, "codex": {"note": "keep"}})
    assert _providers(narrowed_policy(sib, codex))["instances"] == {
        "claude": {"locked": False},
        "codex": {"note": "keep", "locked": True},
    }
    for inst, pat in (([], "instances"), ({"codex": True}, r"instances\.codex")):
        with pytest.raises(ValueError, match=pat):
            narrowed_policy(raw(inst), codex)


@pytest.mark.parametrize(
    "settings",
    [
        pytest.param(
            {"worktreesDirectory": {"value": "/booley/t3-worktrees", "locked": True}},
            id="old-image-path",
        ),
        pytest.param(
            {"worktreesDirectory": {"value": "/work/.booley/t3-worktrees", "locked": False}},
            id="unlocked",
        ),
        pytest.param({}, id="absent"),
        pytest.param(None, id="no-settings"),
    ],
)
def test_narrowed_policy_locks_the_worktree_directory(settings: dict[str, object] | None) -> None:
    document: dict[str, object] = {
        "limits": {"providers": {"allowedDrivers": ["codex"], "instances": {}}}
    }
    if settings is not None:
        document["settings"] = {"keep": {"value": 1}, **settings}
    narrowed = narrowed_policy(json.dumps(document).encode(), {"codex": "api_key"})

    result = json.loads(narrowed)["settings"]
    assert result["worktreesDirectory"] == {"value": "/work/.booley/t3-worktrees", "locked": True}
    assert result.get("keep") == (None if settings is None else {"value": 1})
    assert narrowed_policy(narrowed, {"codex": "api_key"}) == narrowed


def test_narrowed_policy_refuses_a_settings_value_that_is_not_an_object() -> None:
    base = json.dumps({"limits": {"providers": {"allowedDrivers": ["codex"]}}, "settings": []})

    with pytest.raises(ValueError, match="settings is not a JSON object"):
        narrowed_policy(base.encode(), {"codex": "api_key"})


def test_sandbox_login_adds_signin_actions_only_for_subscription_clis() -> None:
    base_ids = ["booley-worktree-prepare", "booley-dashboard"]
    both = json.loads(
        narrowed_policy(SHIPPED_T3_POLICY, {"claude": "subscription", "codex": "subscription"})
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
        "command": (
            "BROWSER=true claude auth login && python -m booley.harness.incontainer_t3 post-signin"
        ),
        "icon": "configure",
        "runOnWorktreeCreate": False,
    }
    assert scripts["value"][3] == {
        "id": "booley-signin-codex",
        "name": "Sign in to Codex",
        "command": (
            "codex login --device-auth && python -m booley.harness.incontainer_t3 post-signin"
        ),
        "icon": "configure",
        "runOnWorktreeCreate": False,
    }

    mixed = narrowed_policy(SHIPPED_T3_POLICY, {"claude": "subscription", "codex": "api_key"})
    assert _script_ids(mixed) == [*base_ids, "booley-signin-claude"]
    codex_only = narrowed_policy(SHIPPED_T3_POLICY, {"codex": "subscription"})
    assert json.loads(codex_only)["limits"]["providers"]["allowedDrivers"] == ["codex"]
    assert _script_ids(codex_only) == [*base_ids, "booley-signin-codex"]
    non_sub = narrowed_policy(SHIPPED_T3_POLICY, {"claude": "api_key", "codex": "gateway"})
    assert _script_ids(non_sub) == base_ids
    assert json.loads(non_sub)["limits"]["providers"]["instances"] == {
        "codex": {
            "locked": True,
            "binaryPath": "/usr/local/libexec/booley/t3code_codex_launcher.py",
        }
    }
    assert _script_ids(narrowed_policy(SHIPPED_T3_POLICY, {"claude": "visitor"})) == base_ids
    codex_image = json.dumps(
        json.loads(SHIPPED_T3_POLICY) | {"limits": {"providers": {"allowedDrivers": ["codex"]}}}
    ).encode("utf-8")
    assert _script_ids(
        narrowed_policy(codex_image, {"claude": "subscription", "codex": "subscription"})
    ) == [*base_ids, "booley-signin-codex"]
    from booley.runtime.t3code_policy import narrowed_policy_with_status

    no_driver_bytes, no_driver_changed = narrowed_policy_with_status(
        codex_image, {"claude": "subscription"}
    )
    assert no_driver_changed is True
    assert _script_ids(no_driver_bytes) == base_ids
    assert _providers(no_driver_bytes)["instances"] == {"codex": {"locked": True}}
    assert narrowed_policy_with_status(no_driver_bytes, {"claude": "subscription"}) == (
        no_driver_bytes,
        False,
    )
    malformed = b'{"limits": {"providers": {"allowedDrivers": ["codex"]}}, "settings": {}}'
    with pytest.raises(ValueError, match="defaultProjectScripts"):
        narrowed_policy(malformed, {"codex": "subscription"})
