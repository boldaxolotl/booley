"""Sandbox e2e: the locked T3 Code policy passes ``t3 policy check`` in the Sandbox Image."""

from __future__ import annotations

import os
import shutil

import pytest
from tests.docker.isolation.container_names import next_ci_container_name
from tests.session_issuance_support import SHIPPED_T3_POLICY
from tests.subprocess_budget import run_bounded_child

from booley.runtime.t3code_policy import narrowed_policy

_IMAGE = os.environ.get("BOOLEY_T3_POLICY_E2E_IMAGE", "booley-sandbox")
_SECURITY_FLAGS = ("--rm", "--network", "none", "--cap-drop", "ALL", "--security-opt")
_CHECK_SCRIPT = (
    "import pathlib, subprocess, sys, tempfile; "
    "p = pathlib.Path(tempfile.mkdtemp()) / 'policy.json'; "
    "p.write_text(sys.argv[1], encoding='utf-8'); "
    "raise SystemExit(subprocess.run(['t3', 'policy', 'check', str(p)]).returncode)"
)


def _docker_run_prefix() -> list[str]:
    docker = shutil.which("docker")
    if docker is None:
        pytest.skip("docker not available")
    name = next_ci_container_name()
    named = ["--name", name] if name else []
    return [docker, "run", *named, *_SECURITY_FLAGS, "no-new-privileges:true", _IMAGE]


@pytest.mark.parametrize(
    "cli_policies",
    [{"claude": "subscription", "codex": "subscription"}, {"claude": "subscription"}],
    ids=["claude-codex", "claude-only"],
)
def test_locked_policy_passes_t3_policy_check(cli_policies: dict[str, str]) -> None:
    policy = narrowed_policy(SHIPPED_T3_POLICY, cli_policies, sandbox_login=True)
    if run_bounded_child([*_docker_run_prefix(), "t3", "--version"]).returncode != 0:
        pytest.skip(f"{_IMAGE} is missing or lacks t3; rebuild it")
    run = run_bounded_child(
        [*_docker_run_prefix(), "python3", "-c", _CHECK_SCRIPT, policy.decode()]
    )
    assert run.returncode == 0, run.stderr
    assert '"locked": true' in run.stdout
