"""Prove in-Sandbox MCP exposure, EDA readiness, and Simulation Doctor self-test isolation."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any, cast

from booley.config.flow_enablement import FlowConfigError, flow_enabled_from_config
from booley.core.boundary import is_str_list
from booley.harness.setup.git_repo_policy import worktree_policy_repositories
from release_validation.host_doctor import doctor_reports_no_failures

_GOOD = re.compile(r"sim self-test good case .* passes")
_BAD = re.compile(r"sim self-test bad case .* correctly graded a failure")
_BASE_REQUIRED_MCP_TOOLS = frozenset({"bwave"})
_REQUIRED_FLOW_ENDPOINTS = ("sim", "lint", "synth")
# Clear exposure-narrowing and log-dir env vars so the probe inspects the Project's own surface.
_EXPOSURE_OVERRIDE_ENV_VARS = (
    "BOOLEY_LOGS_DIR",
    "BOOLEY_NESTED_AGENT",
    "BOOLEY_NESTED_MCP_TOOLS",
    "BOOLEY_MCP_TOOLS",
    "BOOLEY_COVERAGE_RECORD",
    "BOOLEY_COVERAGE_PROJECT",
)
_EDA_TOOL_PROBES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("verilator", ("verilator", "--version")),
    ("yosys", ("yosys", "-V")),
    ("iverilog", ("iverilog", "-V")),
    ("sv2v", ("sv2v", "--version")),
)


def _doctor(project: Path, booley: Path) -> str:
    result = subprocess.run(
        [str(booley), "doctor", "--deep", "--skip-agent-checks"],
        cwd=project,
        capture_output=True,
        text=True,
        # Doctor prints UTF-8 glyphs whatever the runner's locale is.
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=900,
    )
    output = result.stdout + result.stderr
    if result.returncode != 0:
        raise RuntimeError(f"deep Doctor failed ({result.returncode})\n{output}")
    return output


def _required_mcp_tools(project: Path) -> set[str]:
    config_path = project / ".booley" / "booley.toml"
    try:
        config = tomllib.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise RuntimeError(f"failed to read {config_path}: {exc}") from exc
    try:
        enabled_flows = {
            flow for flow in _REQUIRED_FLOW_ENDPOINTS if flow_enabled_from_config(flow, config)
        }
    except FlowConfigError as exc:
        raise RuntimeError(f"invalid flow configuration in {config_path}: {exc}") from exc
    return set(_BASE_REQUIRED_MCP_TOOLS) | enabled_flows


def _parse_probe_payload(stdout: str) -> dict[str, Any]:
    lines = [line.strip() for line in stdout.splitlines() if line.strip()]
    if not lines:
        raise RuntimeError("in-Sandbox MCP probe returned empty stdout")
    try:
        payload: object = json.loads(lines[-1])
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"in-Sandbox MCP probe returned invalid JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise RuntimeError("in-Sandbox MCP probe did not return a JSON object")
    return cast("dict[str, Any]", payload)


def _validate_mcp_exposure(project: Path, python: Path) -> list[str]:
    env = os.environ.copy()
    for name in _EXPOSURE_OVERRIDE_ENV_VARS:
        env.pop(name, None)
    # Use <project>/.booley rather than a separate /booley bind-mount alias so logs_dir matches.
    env["BOOLEY_DIR"] = str(project / ".booley")
    env["BOOLEY_MCP_DEVELOPER_AGENT"] = "1"
    try:
        result = subprocess.run(
            [str(python), "-m", "booley.mcp.probe"],
            cwd=project,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f"in-Sandbox MCP probe failed to run: {exc}") from exc
    if result.returncode != 0:
        detail = result.stderr or result.stdout
        raise RuntimeError(f"in-Sandbox MCP probe failed ({result.returncode})\n{detail}")
    payload = _parse_probe_payload(result.stdout)
    raw_tools = payload.get("tools")
    raw_errors = payload.get("errors")
    if not is_str_list(raw_tools) or not is_str_list(raw_errors):
        raise RuntimeError("in-Sandbox MCP probe returned malformed tools or errors")
    tools = cast("list[str]", raw_tools)
    errors = cast("list[str]", raw_errors)
    if errors:
        raise RuntimeError(f"in-Sandbox MCP probe reported discovery errors: {errors}")
    if payload.get("logs_dir_ok") is not True or payload.get("logs_dir_writable") is not True:
        raise RuntimeError(
            "in-Sandbox MCP probe reported unwritable or invalid logs_dir "
            f"(logs_dir={payload.get('logs_dir')!r}, "
            f"logs_dir_ok={payload.get('logs_dir_ok')!r}, "
            f"logs_dir_writable={payload.get('logs_dir_writable')!r})"
        )
    missing = _required_mcp_tools(project) - set(tools)
    if missing:
        raise RuntimeError(
            f"in-Sandbox MCP probe missing required MCP tool(s): {', '.join(sorted(missing))}"
        )
    return sorted(tools)


def _validate_eda_readiness(project: Path) -> list[str]:
    ready: list[str] = []
    for name, command in _EDA_TOOL_PROBES:
        try:
            result = subprocess.run(
                list(command),
                cwd=project,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
                timeout=30,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise RuntimeError(f"in-Sandbox EDA tool check failed for {name}: {exc}") from exc
        if result.returncode != 0:
            detail = result.stderr or result.stdout
            raise RuntimeError(
                f"in-Sandbox EDA tool check failed for {name} ({result.returncode})\n{detail}"
            )
        ready.append(name)
    return ready


def _prepare_clone_state(project: Path) -> None:
    """Restore the local-only state that a fresh CI checkout cannot carry."""
    # Doctor's prune guard checks every repository that creates worktrees,
    # including a standalone nested Booley Directory's repository.
    for repository in worktree_policy_repositories(project):
        result = subprocess.run(
            ["git", "config", "--local", "gc.worktreePruneExpire", "never"],
            cwd=repository,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        if result.returncode != 0:
            raise RuntimeError(
                f"failed to configure worktree guard for {repository}\n{result.stderr}"
            )


def validate(
    *,
    project: Path,
    booley: Path,
    candidate_sha: str,
    image_digest: str,
    python: Path = Path(sys.executable),
) -> dict[str, object]:
    resolved_project = project.resolve()
    mcp_tools = _validate_mcp_exposure(resolved_project, python)
    eda_tools = _validate_eda_readiness(resolved_project)
    output = _doctor(resolved_project, booley.resolve())
    if _GOOD.search(output) is None:
        raise RuntimeError("deep Doctor did not prove the good Simulation self-test")
    if _BAD.search(output) is None:
        raise RuntimeError("deep Doctor did not reject the bad runtime overlay")
    if not doctor_reports_no_failures(output):
        raise RuntimeError("deep Doctor summary contains failures")
    return {
        "schema": 1,
        "candidate": {"sha": candidate_sha, "image_digest": image_digest},
        "identity": {"uid": os.getuid(), "gid": os.getgid()},
        "mcp_tools": mcp_tools,
        "eda_tools": eda_tools,
        "checks": [
            {"id": "sandbox.mcp-tools", "status": "pass"},
            {"id": "sandbox.eda-tools", "status": "pass"},
            {"id": "simulation-selftest.good", "status": "pass"},
            {"id": "simulation-selftest.bad-overlay", "status": "pass"},
            {"id": "doctor.summary", "status": "pass"},
        ],
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--project", type=Path, default=Path.cwd())
    parser.add_argument("--booley", type=Path, default=Path("/usr/local/bin/booley"))
    parser.add_argument("--python", type=Path, default=Path(sys.executable))
    parser.add_argument("--candidate-sha", default=os.environ.get("GITHUB_SHA", "unknown"))
    parser.add_argument("--image-digest", required=True)
    parser.add_argument("--evidence", required=True, type=Path)
    args = parser.parse_args()
    _prepare_clone_state(args.project.resolve())
    evidence = validate(
        project=args.project,
        booley=args.booley,
        candidate_sha=args.candidate_sha,
        image_digest=args.image_digest,
        python=args.python,
    )
    args.evidence.parent.mkdir(parents=True, exist_ok=True)
    args.evidence.write_text(json.dumps(evidence, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
