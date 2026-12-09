"""Tests for typed SandboxSpec, canonical codec, digest, diffs, and re-exports."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from booley.core.boundary import BoundaryError
from booley.runtime.session import devcontainer


def test_sandbox_spec_codec_round_trip_and_canonical_json() -> None:
    """SandboxSpec round-trips through JSON, preserves CLI order, and isolates caller dicts."""
    from booley.runtime.sandbox_spec import BindMount, SandboxSpec, VolumeMount

    cli_policies = {"codex": "gateway", "claude": "subscription"}
    env = {"Z_VAR": "last", "A_VAR": "first"}
    labels = {"z.label": "2", "a.label": "1", "booley.role": "interactive"}
    spec = SandboxSpec(
        image="booley-sandbox:latest",
        agent_app="codex",
        cli_policies=cli_policies,
        extra_networks=("booley-lic-priv",),
        memory="8g",
        memory_swap="12g",
        pids_limit=2048,
        bind_mounts=(
            BindMount(source="/host/repo", target="/work"),
            BindMount(source="/host/empty", target="/work/secret", readonly=True),
        ),
        volume_mounts=(
            VolumeMount(source="booley-codex-state-proj", target="/home/agent/.codex"),
        ),
        env=env,
        forwarded_env_keys=("OPENAI_API_KEY",),
        labels=labels,
        post_create_command="echo created",
        post_start_command="python -m booley.harness.incontainer_register",
    )
    cli_policies["claude"] = "api_key"
    env["Z_VAR"] = "mutated"
    labels["a.label"] = "mutated"

    encoded = spec.to_dict()
    assert list(encoded["cli_policies"].items()) == [
        ("codex", "gateway"),
        ("claude", "subscription"),
    ]
    assert list(encoded["env"].items()) == [("A_VAR", "first"), ("Z_VAR", "last")]
    assert list(encoded["labels"].items()) == [
        ("a.label", "1"),
        ("booley.role", "interactive"),
        ("z.label", "2"),
    ]
    assert spec.networks == ("booley-egress-v2", "booley-lic-priv")
    loaded = SandboxSpec.from_dict(json.loads(json.dumps(encoded)))
    assert loaded == spec
    assert hash(loaded) == hash(spec)
    assert spec != "not-a-spec"
    assert loaded.to_dict() == encoded


def test_sandbox_spec_codec_rejects_malformed_inputs() -> None:
    """from_dict rejects invalid types, ranges, keys, and overlaps with BoundaryError."""
    from booley.runtime.sandbox_spec import SandboxSpec

    base = SandboxSpec(image="booley-sandbox").to_dict()
    bad_overrides: list[dict[str, Any]] = [
        {"image": ""},
        {"agent_app": "unknown"},
        {"egress": "direct"},
        {"memory": "", "memory_swap": "4g"},
        {"pids_limit": True},
        {"pids_limit": 0},
        {"init": "true"},
        {"cap_drop": "ALL"},
        {"cli_policies": {"claude": "gateway"}},
        {"cli_policies": {"codex": "auto"}},
        {"cli_policies": {"other": "subscription"}},
        {"extra_networks": ["booley-egress-v2"]},
        {"extra_networks": ["net-a", "net-a"]},
        {"env": {"BAD=KEY": "1"}},
        {"env": {"OK": "bad\x00val"}},
        {"env": {"OK": 123}},
        {"labels": {"booley.spec-digest=forged": "x"}},
        {"labels": {"bad\x00key": "x"}},
        {"labels": {"ok": "bad\x00val"}},
        {"env": {"FOO": "1"}, "forwarded_env_keys": ["FOO"]},
        {"forwarded_env_keys": ["DUP", "DUP"]},
    ]
    for override in bad_overrides:
        with pytest.raises(BoundaryError):
            SandboxSpec.from_dict({**base, **override})


def test_sandbox_spec_and_mounts_reject_structural_and_type_errors() -> None:
    """Exact-key, mixed-type extra key, tuple, mount-item, and non-string key guards raise."""
    from booley.runtime.sandbox_spec import BindMount, SandboxSpec, VolumeMount

    base = SandboxSpec(image="booley-sandbox").to_dict()
    with pytest.raises(BoundaryError):
        SandboxSpec.from_dict("not-a-dict")
    with pytest.raises(BoundaryError):
        SandboxSpec.from_dict({**base, "unexpected": 1})
    with pytest.raises(BoundaryError):
        SandboxSpec.from_dict({k: v for k, v in base.items() if k != "image"})
    with pytest.raises(BoundaryError):
        BindMount.from_dict({"source": "/a", "target": "/b"})
    with pytest.raises(BoundaryError):
        BindMount.from_dict({"source": "/a", "target": "/b", "readonly": False, 1: "x", "e": "y"})
    with pytest.raises(BoundaryError):
        VolumeMount.from_dict({"source": "vol", "target": "/t", "readonly": True})
    with pytest.raises(BoundaryError):
        BindMount(source="", target="/work")
    with pytest.raises(BoundaryError):
        BindMount(source="/a", target="/b", readonly="yes")  # type: ignore[arg-type]
    with pytest.raises(BoundaryError):
        SandboxSpec(image="booley-sandbox", cap_drop=["ALL"])  # type: ignore[arg-type]
    with pytest.raises(BoundaryError):
        SandboxSpec(image="booley-sandbox", bind_mounts=("bad",))  # type: ignore[arg-type]
    with pytest.raises(BoundaryError):
        SandboxSpec(image="booley-sandbox", env={123: "v"})  # type: ignore[dict-item]


def test_codec_rejects_secret_credential_and_gateway_keys_in_literal_env() -> None:
    """Forbidden credential/gateway env keys and KEY=SECRET mistakes never echo secrets."""
    from booley.runtime.sandbox_spec import SandboxSpec

    secret_val = "sk-ant-super-secret-value-999"
    forbidden_cases: list[tuple[str, Any]] = [
        ("ANTHROPIC_API_KEY", secret_val),
        ("OPENAI_API_KEY", secret_val),
        ("openai_api_key", secret_val),
        ("CLAUDE_CODE_OAUTH_TOKEN", secret_val),
        ("ANTHROPIC_WORKSPACE_ID", secret_val),
        ("ANTHROPIC_AUTH_TOKEN", secret_val),
        ("BOOLEY_GATEWAY_URL", "https://gw.example.com"),
        ("BOOLEY_GATEWAY_TOKEN", secret_val),
        ("BOOLEY_GATEWAY_CUSTOM", ["sk-secret-nonstring"]),
        ("booley_gateway_token_command", "echo secret-cmd-token"),
    ]
    base = SandboxSpec(image="booley-sandbox").to_dict()
    for key, val in forbidden_cases:
        for fn in (
            lambda k=key, v=val: SandboxSpec(image="booley-sandbox", env={k: v}),
            lambda k=key, v=val: SandboxSpec.from_dict({**base, "env": {k: v}}),
        ):
            with pytest.raises(BoundaryError) as exc:
                fn()
            msg = str(exc.value)
            assert key in msg
            assert secret_val not in msg
            assert "sk-secret-nonstring" not in msg
            assert "secret-cmd-token" not in msg

    with pytest.raises(BoundaryError) as paste_exc:
        SandboxSpec(image="booley-sandbox", env={"OPENAI_API_KEY=sk-ant-secret": "1"})
    assert "sk-ant-secret" not in str(paste_exc.value)

    spec = SandboxSpec(
        image="booley-sandbox",
        forwarded_env_keys=("OPENAI_API_KEY", "BOOLEY_GATEWAY_URL", "BOOLEY_GATEWAY_TOKEN"),
    )
    assert spec.forwarded_env_keys == (
        "OPENAI_API_KEY",
        "BOOLEY_GATEWAY_URL",
        "BOOLEY_GATEWAY_TOKEN",
    )


def test_spec_digest_determinism_and_exclusions() -> None:
    """spec_digest is deterministic and ignores only derived issuance labels and digest env."""
    from booley.runtime.sandbox_spec import (
        EDA_INSTALLATION_LABEL,
        EDA_POLICY_LABEL,
        LICENSE_PROFILE_LABEL,
        SPEC_DIGEST_ENV,
        SPEC_DIGEST_LABEL,
        SandboxSpec,
        spec_digest,
    )

    spec_a = SandboxSpec(
        image="booley-sandbox",
        cli_policies={"claude": "subscription", "codex": "api_key"},
        env={"B": "2", "A": "1"},
        labels={
            "booley.role": "interactive",
            "booley.project-id": "proj-1",
            "io.booley.t3-policy-sha256": "abc",
        },
    )
    spec_b = SandboxSpec(
        image="booley-sandbox",
        cli_policies={"claude": "subscription", "codex": "api_key"},
        env={"A": "1", "B": "2", SPEC_DIGEST_ENV: "stale-digest"},
        labels={
            "io.booley.t3-policy-sha256": "abc",
            "booley.project-id": "proj-1",
            "booley.role": "interactive",
            SPEC_DIGEST_LABEL: "old-digest",
            EDA_POLICY_LABEL: "policy-v1",
            EDA_INSTALLATION_LABEL: "verilator-5",
            LICENSE_PROFILE_LABEL: "flexnet-a",
        },
    )
    digest_a = spec_digest(spec_a)
    assert len(digest_a) == 64
    assert digest_a == spec_digest(spec_b)


def test_spec_digest_and_equality_detect_cli_order_and_ordinary_labels() -> None:
    """Reordering cli_policies changes equality and digest; ordinary labels affect digest."""
    from booley.runtime.sandbox_spec import SandboxSpec, spec_digest

    labels = {"booley.role": "interactive", "booley.project-id": "proj-1"}
    spec_a = SandboxSpec(
        image="booley-sandbox",
        cli_policies={"claude": "subscription", "codex": "api_key"},
        labels=labels,
    )
    reordered = SandboxSpec(
        image="booley-sandbox",
        cli_policies={"codex": "api_key", "claude": "subscription"},
        labels=labels,
    )
    assert reordered != spec_a
    assert spec_digest(reordered) != spec_digest(spec_a)

    for extra_label in (
        {"booley.role": "batch"},
        {"booley.project-id": "proj-2"},
        {"custom.tag": "v1"},
    ):
        changed = SandboxSpec(
            image="booley-sandbox",
            cli_policies={"claude": "subscription", "codex": "api_key"},
            labels={**labels, **extra_label},
        )
        assert spec_digest(changed) != spec_digest(spec_a)


def test_spec_differences_reports_structured_field_drift() -> None:
    """spec_differences reports scalar, mapping, mount, sequence, CLI-order drift and masks secrets."""
    from booley.runtime.sandbox_spec import BindMount, SandboxSpec, spec_differences

    expected = SandboxSpec(
        image="booley-sandbox",
        cli_policies={"claude": "subscription", "codex": "api_key"},
        memory="8g",
        cap_drop=("ALL",),
        bind_mounts=(BindMount(source="/repo", target="/work"),),
        env={"HTTP_PROXY": "http://user:expected-pw@proxy:8080", "MODE": "new"},
        labels={"booley.role": "interactive"},
    )
    assert spec_differences(expected, expected) == []

    actual = SandboxSpec(
        image="booley-sandbox",
        cli_policies={"codex": "api_key", "claude": "subscription"},
        memory="4g",
        cap_drop=("NET_RAW",),
        bind_mounts=(BindMount(source="/repo", target="/work", readonly=True),),
        env={"HTTP_PROXY": "http://user:actual-pw@proxy:8080", "MODE": "old"},
        labels={"booley.role": "interactive"},
    )
    diff = spec_differences(expected, actual)
    assert '-memory: "4g"' in diff
    assert '+memory: "8g"' in diff
    assert '-cap_drop[]: "NET_RAW"' in diff
    assert '+cap_drop[]: "ALL"' in diff
    assert '-env.MODE: "old"' in diff
    assert '+env.MODE: "new"' in diff
    assert '-bind_mounts[]: {"readonly": true, "source": "/repo", "target": "/work"}' in diff
    assert '+bind_mounts[]: {"readonly": false, "source": "/repo", "target": "/work"}' in diff
    assert any(line.startswith(("-cli_policies.", "+cli_policies.")) for line in diff)
    joined = "\n".join(diff)
    assert "http://***@proxy:8080" in joined
    assert "expected-pw" not in joined
    assert "actual-pw" not in joined


def test_shared_constants_and_helpers_reexported_from_devcontainer() -> None:
    """Moved Sandbox constants and helpers live in sandbox_spec and are re-exported identically."""
    import booley.runtime.sandbox_spec

    sandbox_spec = booley.runtime.sandbox_spec

    constants = (
        "APP_CLAUDE",
        "APP_CODEX",
        "APP_NONE",
        "SUPPORTED_APPS",
        "EGRESS_NETWORK",
        "UNPROXIED_NETWORK",
        "PROXY_HOST",
        "PROXY_PORT",
        "PROXY_URL",
        "INTERACTIVE_ROLE_LABEL",
        "SESSION_PIDS_LIMIT",
        "AGENT_HOME",
        "BOOLEY_DIR_BASENAME",
        "APP_STATE_DIR",
    )
    for name in constants:
        assert getattr(devcontainer, name) is getattr(sandbox_spec, name)

    helpers = (
        "state_volume_name",
        "t3_state_volume_name",
        "t3_state_volume_mount",
        "state_volume_names",
        "mask_paths_error",
        "spec_name",
    )
    for name in helpers:
        fn = getattr(sandbox_spec, name)
        assert getattr(devcontainer, name) is fn
        assert fn.__module__ == "booley.runtime.sandbox_spec"

    assert sandbox_spec.state_volume_name("codex", "proj", "api_key") == (
        "booley-codex-state-proj-api_key"
    )
    assert sandbox_spec.state_volume_name("none", "proj") is None
    assert sandbox_spec.t3_state_volume_mount("proj") == (
        "source=booley-t3-state-proj,target=/home/agent/.t3,type=volume"
    )
    assert "booley-t3-state-proj" in sandbox_spec.state_volume_names("proj")
    assert sandbox_spec.mask_paths_error(["../escape"]) is not None
    assert sandbox_spec.spec_name(["claude", "codex"], "claude") == (
        "Booley Interactive (claude, codex)"
    )


def _build(app: str = "claude", policy: str = "subscription", token: str | None = None, **options):
    from booley.runtime import auth_token, sandbox_spec

    plan = auth_token.CredentialPlan(app, policy, None, (), (), token_seed=token and Path(token))
    return sandbox_spec.build_sandbox_spec(
        app,
        cli_seeds=[sandbox_spec.CliSeeds(plan, token)],
        image="img",
        workspace_source="/repo",
        booley_dir_source="/repo/.booley",
        project_id="proj",
        project_label="label",
        **options,
    )


_BASE_BINDS = (("/repo", "/work", False), ("/repo/.booley", "/booley", False))
_CLAUDE_VOLUMES = (
    ("booley-claude-state-proj", "/home/agent/.claude"),
    ("booley-t3-state-proj", "/home/agent/.t3"),
)


@pytest.mark.parametrize(
    ("options", "binds", "volumes"),
    [
        pytest.param(
            {"mask_paths": (".booley/private", "notes/"), "mask_source": "/empty"},
            (
                ("/empty", "/work/.booley/private", True),
                ("/empty", "/booley/private", True),
                ("/empty", "/work/notes", True),
            ),
            _CLAUDE_VOLUMES,
            id="masks",
        ),
        pytest.param(
            {"host_skills": (("custom", "/skills/custom"),)},
            (("/skills/custom", "/home/agent/.booley-host-skills/custom", True),),
            _CLAUDE_VOLUMES,
            id="host-skills",
        ),
        pytest.param(
            {
                "host_skills": (("custom", "/skills/custom"),),
                "trusted_eda_mounts": (
                    ("/xilinx", "/opt/booley-eda/vivado"),
                    ("/pdk", "/opt/pdk"),
                ),
            },
            (
                ("/skills/custom", "/home/agent/.booley-host-skills/custom", True),
                ("/xilinx", "/opt/booley-eda/vivado", True),
                ("/pdk", "/opt/pdk", True),
            ),
            _CLAUDE_VOLUMES,
            id="eda",
        ),
        pytest.param(
            {"app": "codex", "policy": "api_key", "token": "/key"},
            (("/key", "/home/agent/.booley-api-key-seed", True),),
            (
                ("booley-codex-state-proj-api_key", "/home/agent/.codex"),
                ("booley-t3-state-proj", "/home/agent/.t3"),
            ),
            id="codex-api-key-seed",
        ),
        pytest.param(
            {"legacy_clis": frozenset({"claude"})},
            (),
            (("booley-claude-state-proj-subscription", "/home/agent/.claude"), _CLAUDE_VOLUMES[1]),
            id="legacy-subscription-volume",
        ),
    ],
)
def test_build_sandbox_spec_mounts_each_setting(options, binds, volumes) -> None:
    spec = _build(**options)

    assert tuple((m.source, m.target, m.readonly) for m in spec.bind_mounts) == _BASE_BINDS + binds
    assert tuple((m.source, m.target) for m in spec.volume_mounts) == volumes


_PROXY = "http://booley-proxy:8080"


@pytest.mark.parametrize(
    ("options", "network", "env", "limits"),
    [
        pytest.param(
            {}, "booley-egress-v2", {"HTTPS_PROXY": _PROXY, "BOOLEY_EGRESS": None}, ("", "")
        ),
        pytest.param(
            {"egress": "unproxied"},
            "booley-unproxied-v1",
            {"HTTPS_PROXY": None, "BOOLEY_EGRESS": "unproxied"},
            ("", ""),
        ),
        pytest.param(
            {"memory": "8g", "memory_swap": "10g"},
            "booley-egress-v2",
            {"HTTPS_PROXY": _PROXY},
            ("8g", "10g"),
        ),
    ],
    ids=["proxy", "unproxied", "memory"],
)
def test_build_sandbox_spec_egress_limits_and_hardening(options, network, env, limits) -> None:
    spec = _build(**options)

    assert spec.network == network
    assert {key: spec.env.get(key) for key in env} == env
    assert (spec.memory, spec.memory_swap) == limits
    assert (spec.init, spec.pids_limit) == (True, 4096)
    assert (spec.cap_drop, spec.security_opt) == (("ALL",), ("no-new-privileges:true",))
    start = (
        "python -m booley.runtime.incontainer_git_identity_cleanup"
        " && python -m booley.harness.incontainer_register"
    )
    assert (spec.post_create_command, spec.post_start_command) == (start, start)
