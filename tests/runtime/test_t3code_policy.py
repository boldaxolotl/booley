"""Narrowing the T3 Code policy of a Sandbox Image to a Project's Agent CLIs."""

from __future__ import annotations

import json

import pytest
from tests.session_issuance_support import SHIPPED_T3_POLICY

from booley.runtime.t3code_policy import narrowed_policy


def test_narrowing_never_adds_a_driver_the_image_does_not_allow() -> None:
    base = b'{"limits": {"providers": {"allowedDrivers": ["codex"]}}}'

    assert narrowed_policy(base, ["claude", "codex"]) == base


def test_narrowed_policy_locks_codex_only_when_requested() -> None:
    assert (
        narrowed_policy(SHIPPED_T3_POLICY, ["claude", "codex"], lock_codex=False)
        == SHIPPED_T3_POLICY
    )
    claude_off = narrowed_policy(SHIPPED_T3_POLICY, ["claude"], lock_codex=False)
    assert claude_off == narrowed_policy(SHIPPED_T3_POLICY, ["claude"])
    assert "instances" not in json.loads(claude_off)["limits"]["providers"]

    locked_both = narrowed_policy(SHIPPED_T3_POLICY, ["claude", "codex"], lock_codex=True)
    assert json.loads(locked_both)["limits"]["providers"] == {
        "allowedDrivers": ["claudeAgent", "codex"],
        "instances": {"codex": {"locked": True}},
    }
    assert narrowed_policy(locked_both, ["claude", "codex"], lock_codex=True) == locked_both

    locked_claude = narrowed_policy(SHIPPED_T3_POLICY, ["claude"], lock_codex=True)
    assert json.loads(locked_claude)["limits"]["providers"] == {
        "allowedDrivers": ["claudeAgent"],
        "instances": {"codex": {"locked": True}},
    }

    with_sibling = (
        b'{"limits": {"providers": {"allowedDrivers": ["codex"], '
        b'"instances": {"claude": {"locked": false}, "codex": {"note": "keep"}}}}}'
    )
    merged = json.loads(narrowed_policy(with_sibling, ["codex"], lock_codex=True))
    assert merged["limits"]["providers"]["instances"] == {
        "claude": {"locked": False},
        "codex": {"note": "keep", "locked": True},
    }

    bad_instances = b'{"limits": {"providers": {"allowedDrivers": ["codex"], "instances": []}}}'
    with pytest.raises(ValueError, match=r"limits\.providers\.instances"):
        narrowed_policy(bad_instances, ["codex"], lock_codex=True)
    bad_codex = (
        b'{"limits": {"providers": {"allowedDrivers": ["codex"], "instances": {"codex": true}}}}'
    )
    with pytest.raises(ValueError, match=r"limits\.providers\.instances\.codex"):
        narrowed_policy(bad_codex, ["codex"], lock_codex=True)
