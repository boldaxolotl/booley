"""Generate agent MCP config with the Booley MCP server entry.

The generated config tells the agent CLI (Codex or Claude) to spawn the
Booley MCP server as a child process (STDIO transport), giving the agent
structured MCP tool definitions instead of relying on CLI syntax in the prompt.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sys
from types import ModuleType

from booley import __version__
from booley.config.gateway import GATEWAY_TOKEN_ENV

logger = logging.getLogger(__name__)

HTTP_PORT_ENV = "BOOLEY_MCP_HTTP_PORT"
# Marks the Developer Agent's MCP server: its tools and self-exiting lifetime.
DEVELOPER_AGENT_ENV = "BOOLEY_MCP_DEVELOPER_AGENT"
DEFAULT_HTTP_PORT = 8814
HTTP_ENDPOINT_PATH = "/mcp"
# Claude Code expands these ${VAR} templates from its own environment for each
# session. T3 Code's launcher `cd`s into the thread's checkout (which sets PWD)
# and exports T3CODE_THREAD_ID, so the server learns both without any lookup of
# the calling process.
CHECKOUT_HEADER = "X-Booley-Checkout"
T3_THREAD_HEADER = "X-Booley-T3-Thread"
CLAUDE_CALLER_HEADERS: dict[str, str] = {
    CHECKOUT_HEADER: "${PWD}",
    T3_THREAD_HEADER: "${T3CODE_THREAD_ID:-}",
}
HTTP_IDENTITY_PATH = "/.well-known/booley/mcp"
# The running server's catalog, discovery errors and log directory, read by Doctor.
HTTP_CATALOG_PATH = "/.well-known/booley/mcp/catalog"
HTTP_IDENTITY_SERVER = "booley-mcp"  # the marker a Booley MCP server answers with


def http_identity() -> dict[str, str]:
    """The identity reply of Booley's HTTP MCP server: its marker and the Booley version."""
    return {"server": HTTP_IDENTITY_SERVER, "version": __version__}


def http_port() -> int:
    """Return the configured loopback HTTP transport port."""
    raw = os.environ.get(HTTP_PORT_ENV, "")
    try:
        port = int(raw)
    except ValueError:
        if raw:
            logger.warning("Ignoring invalid %s=%r", HTTP_PORT_ENV, raw)
        return DEFAULT_HTTP_PORT
    return port if 0 < port < 65536 else DEFAULT_HTTP_PORT


# Codex replaces (not extends) the MCP server's environment when [env]
# is present. Without PATH/HOME the spawned python process can't start.  PATH
# is only a fallback here: generate_codex_config preserves the issued Session
# Runtime's actual PATH so image/project toolchains remain visible to B-tools.
#
# BOOLEY_MCP_NESTED=1 tells the spawned MCP server it is a sub-agent (not
# an outer harness session) and should skip orphan-lock reconciliation.
# Without this, the nested server bogusly reconciles the parent's
# in-flight MCP endpoint start events.
_BASELINE_ENV: dict[str, str] = {
    "PATH": "/home/agent/.local/bin:/usr/local/bin:/usr/bin:/bin",
    "HOME": "/home/agent",
    "PYTHONUSERBASE": "/home/agent/.local",
    "BOOLEY_MCP_NESTED": "1",
    "CODEX_MCP_PROTOCOL_VERSION": "2026-07-28",
}

# Env vars forwarded from this process into the Codex-spawned MCP server when
# set (Codex REPLACES the env, so anything not listed here is lost).
# The proxy vars carry the sandbox's sole egress path (booley-proxy) — without
# them every nested agent/API call under the MCP server dies on direct DNS.
_FORWARDED_ENV_VARS = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "http_proxy",
    "https_proxy",
    "NO_PROXY",
    "no_proxy",
)


def _codex_server_env(
    enabled_mcp_tools: list[str] | None, extra_env: dict[str, str] | None
) -> dict[str, str]:
    """Build the complete environment for Codex's Booley MCP child."""
    merged_env = dict(_BASELINE_ENV)
    parent_path = os.environ.get("PATH")
    if parent_path:
        merged_env["PATH"] = parent_path
    for var in _FORWARDED_ENV_VARS:
        val = os.environ.get(var)
        if val:
            merged_env[var] = val
    if extra_env:
        merged_env.update(extra_env)
    if enabled_mcp_tools is not None:
        merged_env["BOOLEY_MCP_TOOLS"] = ",".join(enabled_mcp_tools)
    return merged_env


def codex_editor() -> ModuleType:
    """Lazily import tomlkit; a missing, broken or too-old install is not a user-config fault."""
    try:
        import tomlkit

        # The first three numbers against the pin in pyproject.toml; none is too old.
        if tuple(map(int, re.findall(r"\d+", tomlkit.__version__)[:3])) < (0, 15, 2):
            raise ValueError(f"tomlkit {tomlkit.__version__} is older than the pinned minimum")
    except Exception as exc:  # Installation failures only; user input is parsed elsewhere.
        raise RuntimeError(
            "Incompatible Booley installation: Codex config requires tomlkit>=0.15.2 with "
            "TOML1.1; reinstall dependencies or rebuild the compatible base"
        ) from exc
    return tomlkit


def _warning_preference(existing_config: str | None) -> bool:
    """Recover only the destination's root preference; interrupted scratch heals."""
    if existing_config is None or existing_config == "":
        return True
    editor = codex_editor()
    try:
        parsed = editor.parse(existing_config).unwrap()
    except (ValueError, editor.exceptions.TOMLKitError):
        logger.warning(
            "Cannot recover warning preference from malformed scratch Codex config; regenerating"
        )
        return True
    value = parsed.get("suppress_unstable_features_warning", True)
    if not isinstance(value, bool):
        raise ValueError("suppress_unstable_features_warning must be a boolean")
    return value


GATEWAY_PROVIDER_ID = "booley_gateway"


_SPECIALIST_AUTH_TIMEOUT_MS = 20000  # a cold-container import can exceed the 5 s default


def gateway_provider_toml(url: str, token_cwd: str, *, timeout_ms: int) -> str:
    """The ``booley_gateway`` provider tables: URL plus the token helper as ``auth``.

    ``auth.command`` prints the token from Codex's environment, so it is never
    written to disk. ``-P`` stops a Project ``booley/`` directory shadowing us.
    """
    table = f"model_providers.{GATEWAY_PROVIDER_ID}"
    lines = [
        f"[{table}]",
        'name = "Booley gateway"',
        f"base_url = {json.dumps(url)}",
        'wire_api = "responses"',
        "",
        f"[{table}.auth]",
        f"command = {json.dumps(sys.executable)}",
        'args = ["-P", "-m", "booley.runtime.gateway_token"]',
        f"cwd = {json.dumps(token_cwd)}",
        f"timeout_ms = {timeout_ms}",
    ]
    return "\n".join(lines) + "\n"


def _gateway_provider_lines(url: str, token_cwd: str) -> list[str]:
    """Specialist provider tables plus the shell-tool token exclusion."""
    provider = gateway_provider_toml(url, token_cwd, timeout_ms=_SPECIALIST_AUTH_TIMEOUT_MS)
    return [
        "",
        *provider.splitlines(),
        "",
        # Do not rely on Codex's default *TOKEN* filter (it was ignored in 0.160): exclude explicitly.
        "[shell_environment_policy]",
        f"exclude = [{json.dumps(GATEWAY_TOKEN_ENV)}]",
    ]


def _booley_server_lines(
    enabled_mcp_tools: list[str] | None, extra_env: dict[str, str] | None
) -> list[str]:
    """The ``[mcp_servers.booley]`` table and its ``[...env]`` table."""
    lines = [
        "",
        "[mcp_servers.booley]",
        'command = "python"',
        'args = ["-m", "booley.mcp.server"]',
        # Codex CLI defaults to 120s MCP tool timeout — far too short for
        # long-running Flows or Specialists such as asic_synthesize / mutation
        # (up to 7200s subprocess timeout).
        "tool_timeout_sec = 3600",
        "",
        "[mcp_servers.booley.env]",
    ]
    for key, val in sorted(_codex_server_env(enabled_mcp_tools, extra_env).items()):
        # JSON string escaping is compatible with TOML basic strings and
        # protects Windows paths such as C:\\Users\\... from becoming invalid
        # escape sequences in the generated config.
        lines.append(f"{key} = {json.dumps(val)}")
    return lines


def generate_codex_config(
    enabled_mcp_tools: list[str] | None = None,
    extra_env: dict[str, str] | None = None,
    *,
    existing_config: str | None = None,
    gateway_url: str | None = None,
    gateway_cwd: str = "/",
    booley_server: bool = True,
) -> str:
    """Generate config.toml content for the Codex MCP server.

    Args:
        enabled_mcp_tools: If provided, only these MCP tools are exposed
            to the agent. None = all MCP tools available.
        extra_env: Additional env vars to forward to the MCP server.
            Codex replaces (not extends) the MCP process environment
            when [env] is present, so callers must pass through any
            container-level vars (BOOLEY_*, etc.) that MCP endpoints need.
        gateway_url: When set, route model traffic through the gateway at this
            https base URL (``BOOLEY_PRIMARY_AUTH=gateway``).
        gateway_cwd: Working directory of the gateway token command.
        booley_server: False omits the Booley MCP server tables, leaving the
            root keys, features and gateway provider (a run with no tools).

    Returns:
        TOML-formatted string.
    """
    preference = _warning_preference(existing_config)
    lines = [
        f"suppress_unstable_features_warning = {str(preference).lower()}",
        'web_search = "disabled"',
        *([f'model_provider = "{GATEWAY_PROVIDER_ID}"'] if gateway_url else []),
        "",
        "[features]",
        "mcp_2026_07_28 = true",
        *(["fast_mode = false"] if gateway_url else []),
    ]
    if booley_server:
        lines.extend(_booley_server_lines(enabled_mcp_tools, extra_env))

    if gateway_url:
        lines.extend(_gateway_provider_lines(gateway_url, gateway_cwd))

    return "\n".join(lines) + "\n"
