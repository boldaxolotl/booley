"""OpenAI Codex CLI backend implementation.

Includes the live usage bridge for the Console status bar (:class:`CodexLiveUsage`)
and the text-only composition (:func:`prepare_codex_text_only`).
"""

from __future__ import annotations

import asyncio
import atexit
import contextlib
import copy
import json
import logging
import os
import shutil
import threading
from collections.abc import Callable, Coroutine, Mapping
from pathlib import Path
from typing import Any

import anyio

from booley.config.gateway import (
    GATEWAY_AUTH,
    GATEWAY_TOKEN_COMMAND_ENV,
    GATEWAY_TOKEN_ENV,
    GatewayConfigError,
    gateway_settings_from_env,
)
from booley.config.pricing import estimate_cost
from booley.core.boundary import as_dict, as_int, require_dict, require_list
from booley.core.directories import make_directories
from booley.core.models import AgentArtifactPaths, AgentCallParams, AgentResult
from booley.core.sandbox_detection import container_marker_file, inside_session_runtime
from booley.runtime.gateway_token import gateway_token_for, refresh_gateway_token
from booley.runtime.mcp_config import generate_codex_config
from booley.runtime.owned_scratch import mark_owned, remove_owned, scratch_root
from booley.runtime.pid import capture_process_identity

from ._artifacts import (
    adjacent_artifact_paths,
    parse_codex_events,
    transcript_path_for_attempt,
    transcript_path_for_label,
    write_codex_markdown,
    write_prompt_artifacts,
)
from ._policy import (
    MAX_API_RETRIES,
    AgentAuthError,
    AgentProviderError,
    AgentTimeoutError,
    ContextExhaustedError,
    TransientAPIError,
    UsageLimitError,
    compute_backoff,
    extract_json,
    format_usage_log,
    is_auth_failure,
    is_context_exhausted,
    is_model_refusal,
    is_transient_error,
    is_usage_limit,
    model_unavailable_error,
)

logger = logging.getLogger(__name__)


def _codex_sandbox_mode(allowed_agent_capabilities: list[str] | None) -> str:
    """Map Booley MCP tool lists to Codex CLI sandbox modes.

    EDIT_TOOLS includes Bash but should NOT get full-auto — only FULL_TOOLS
    (which adds Write) warrants unrestricted access.

    NOTE: ``codex exec`` has a known bug where ``--full-auto`` and
    ``-s workspace-write`` are silently ignored, resolving to read-only.
    We use ``danger-full-access`` as workaround for write-capable tiers
    (safe — harness already runs in isolated worktrees).
    See https://github.com/openai/codex/issues/18113
    """
    if allowed_agent_capabilities is None:
        return "danger-full-access"
    has_write = "Write" in allowed_agent_capabilities
    has_bash = "Bash" in allowed_agent_capabilities
    if has_write and has_bash:
        return "danger-full-access"
    if "Edit" in allowed_agent_capabilities or has_write or has_bash:
        return "danger-full-access"
    return "read-only"


def _codex_ensure_additional_properties(schema: dict) -> dict:
    """Deep-clone schema and make it OpenAI strict-mode compliant.

    Injects ``additionalProperties: false`` and ``required: [all keys]``
    at every object level that declares ``properties``.
    """
    schema = copy.deepcopy(schema)

    def _patch(node: Any, path: str = "") -> None:
        if isinstance(node, dict):
            if node.get("type") == "object":
                ap = node.get("additionalProperties")
                if isinstance(ap, dict):
                    raise ValueError(
                        f"Schema at '{path}' uses additionalProperties as a "
                        f"schema (dynamic-key map) — incompatible with OpenAI "
                        f"strict mode. Convert to array-of-objects instead."
                    )
                if "properties" in node:
                    node.setdefault("additionalProperties", False)
                    node["required"] = list(node["properties"].keys())
            for k, v in node.items():
                _patch(v, f"{path}.{k}")
        elif isinstance(node, list):
            for i, item in enumerate(node):
                _patch(item, f"{path}[{i}]")

    _patch(schema)
    return schema


def _deny_patterns_to_prompt(patterns: list[str]) -> str | None:
    """Convert ``Bash(*dir/*)`` deny patterns into a prompt-level prohibition.

    The Codex CLI has no ``disallowed_agent_capabilities`` mechanism, so this is the only
    way to enforce category boundaries — inject the restriction into the prompt.
    """
    import re

    dirs: set[str] = set()
    for p in patterns:
        m = re.match(r"Bash\(\*([^/\\]+)[/\\]", p)
        if m:
            dirs.add(m.group(1))
    if not dirs:
        return None
    dir_list = ", ".join(f"{d}/" for d in sorted(dirs))
    return (
        "**IMPORTANT — file-access restriction (enforced by harness):**\n"
        f"Do NOT read, write, list, grep, or access any files under: {dir_list}\n"
        "These directories are out of scope. Attempts to access them will be "
        "treated as a boundary violation."
    )


def _codex_build_prompt(
    prompt: str, system_prompt: str | None, disallowed_agent_capabilities: list[str] | None = None
) -> str:
    """Assemble the full prompt with optional system prefix."""
    parts: list[str] = []
    if system_prompt:
        parts.append(system_prompt)
        parts.append("---")
    if disallowed_agent_capabilities:
        deny_msg = _deny_patterns_to_prompt(disallowed_agent_capabilities)
        if deny_msg:
            parts.append(deny_msg)
    parts.append(prompt)
    return "\n\n".join(parts)


def _codex_transcript_prompt(params: AgentCallParams) -> str | None:
    """Return the prompt header for the Codex Markdown transcript, if any."""
    return (
        _codex_build_prompt(params.prompt, params.system_prompt)
        if params.system_prompt or params.prompt
        else None
    )


def _codex_extract_structured(output: str) -> tuple[dict | None, bool]:
    """Extract structured JSON from Codex output, preferring the last message.

    Multi-turn Codex sessions may emit intermediate agent_messages before the
    final corrected answer.  When multiple segments exist, try the last one
    first (the final answer), then fall back to earlier segments.

    Returns (structured_dict_or_None, is_fallback).
    """
    try:
        return json.loads(output), False
    except (json.JSONDecodeError, ValueError):
        pass

    segments = [s.strip() for s in output.split("\n\n") if s.strip()]
    if len(segments) > 1:
        for segment in reversed(segments):
            try:
                return json.loads(segment), True
            except (json.JSONDecodeError, ValueError):
                pass
            extracted = extract_json(segment)
            if extracted is not None:
                return extracted, True

    extracted = extract_json(output)
    return extracted, True


def _codex_write_transcript(events: list[dict], transcript_path: Path | None) -> None:
    """Write raw JSONL events to transcript file."""
    if transcript_path is None or not events:
        return
    make_directories(transcript_path.parent)
    with transcript_path.open("w", encoding="utf-8") as f:
        for event in events:
            f.write(json.dumps(event, default=str) + "\n")


_transcript_path_for_attempt = transcript_path_for_attempt


class CodexBackend:
    """Agent backend using the OpenAI Codex CLI (codex exec --json).

    Spawns `codex exec` as a subprocess, feeds the prompt via stdin,
    and parses JSONL events from stdout.  Auth is handled by the CLI
    itself (subscription login via `codex login`).
    """

    def __init__(self, auth_mode: str = "subscription") -> None:
        # The resolved [agent] auth policy. Under "subscription" the spawn env
        # is scrubbed of OPENAI_API_KEY (Codex then authenticates via its
        # auth.json login); under "api_key" the health check fails loud when no
        # key is available.
        self._auth_mode = auth_mode

    @staticmethod
    def _log_start(params: AgentCallParams) -> str:
        """Log call start and return the tag prefix string."""
        short_model = (
            params.model.rsplit("/", maxsplit=1)[-1] if "/" in params.model else params.model
        )
        effort_tag = f", effort={params.reasoning_effort}" if params.reasoning_effort else ""
        tag = f"{params.label} " if params.label else ""
        logger.info("%sCodex agent started (%s%s)", tag, short_model, effort_tag)
        return tag

    @property
    def name(self) -> str:
        return "Codex"

    def health_check(self) -> str | None:
        from booley.runtime import auth_token

        plan = auth_token.credential_plan(auth_token.APP_CODEX, self._auth_mode)
        codex_bin = shutil.which("codex")
        if codex_bin is None:
            return "Codex CLI not found on PATH (npm i -g @openai/codex)"
        if self._auth_mode == GATEWAY_AUTH:
            try:
                gateway_settings_from_env()
            except GatewayConfigError as exc:
                return str(exc)
            return None
        if self._auth_mode == "api_key" and plan.selected is None:
            return (
                "[agent] auth = 'api_key' but no OPENAI_API_KEY is exported or stored — "
                "export it, run `booley auth --cli codex`, or switch auth"
            )
        if self._auth_mode == "subscription" and plan.selected is None:
            fix = auth_token.missing_credential_fix(auth_token.APP_CODEX, self._auth_mode)
            return (
                "[agent] auth = 'subscription' but codex is not signed in inside the Sandbox "
                f"— {fix}"
            )
        return None

    async def call(self, params: AgentCallParams, **kwargs: Any) -> AgentResult:
        on_event = kwargs.pop("on_event", None)
        on_start = kwargs.pop("on_start", None)
        tag = self._log_start(params)
        full_prompt = _codex_build_prompt(
            params.prompt, params.system_prompt, params.disallowed_agent_capabilities
        )

        last_exc: Exception | None = None
        transient_failures = 0
        refresh_available = self._auth_mode == GATEWAY_AUTH and _gateway_token_command_active()
        # One launch slot beyond MAX_API_RETRIES is reserved for the token refresh.
        for launch in range(1, MAX_API_RETRIES + 2):
            try:
                result = await self._call_once(
                    params,
                    full_prompt=full_prompt,
                    transcript_path=_transcript_path_for_attempt(params.transcript_path, launch),
                    on_event=on_event,
                    on_start=on_start,
                )
            except (UsageLimitError, ContextExhaustedError):
                raise
            except AgentAuthError as exc:
                if not refresh_available:
                    raise
                refresh_available = False
                last_exc = exc
                logger.warning(
                    "Codex gateway rejected the token; re-running %s once",
                    GATEWAY_TOKEN_COMMAND_ENV,
                )
                # Off the event loop: the cache lock may be held by a running command.
                await anyio.to_thread.run_sync(refresh_gateway_token)
            except TransientAPIError as exc:
                last_exc = exc
                transient_failures += 1
                if transient_failures >= MAX_API_RETRIES:
                    break
                backoff = compute_backoff(transient_failures)
                _log_transient_retry(transient_failures, exc, backoff)
                await anyio.sleep(backoff)
            else:
                _log_agent_done(tag, result)
                return result

        raise last_exc or AgentProviderError("Codex agent exhausted retries", provider="codex")

    async def _call_once(
        self,
        params: AgentCallParams,
        *,
        full_prompt: str,
        transcript_path: Path | None,
        on_event: Any = None,
        on_start: Callable[[], None] | None = None,
    ) -> AgentResult:
        """Single Codex CLI invocation."""
        source = transcript_path_for_label(transcript_path, params.label)
        paths = (params.artifact_paths or adjacent_artifact_paths)(source)
        transcript_path, cmd, schema_file = self._prepare_call(
            params, full_prompt=full_prompt, transcript_path=transcript_path, paths=paths
        )
        try:
            raw_output, raw_stderr, returncode = await _codex_run_subprocess(
                cmd,
                params,
                full_prompt=full_prompt,
                on_event=on_event,
                auth_mode=self._auth_mode,
                on_start=on_start,
            )
            return _build_codex_result(
                raw_output, raw_stderr, returncode, params, transcript_path, paths
            )
        finally:
            if schema_file is not None:
                with contextlib.suppress(OSError):
                    Path(schema_file.name).unlink()

    def _prepare_call(
        self,
        params: AgentCallParams,
        *,
        full_prompt: str,
        transcript_path: Path | None,
        paths: AgentArtifactPaths | None = None,
    ) -> tuple[Path | None, list[str], Any]:
        """Resolve the transcript, write prompt artifacts, and build the cmd.

        Returns (transcript_path, cmd, schema_file) for the try-body.
        """
        transcript_path = transcript_path_for_label(transcript_path, params.label)
        write_prompt_artifacts(
            paths or adjacent_artifact_paths(transcript_path),
            system_prompt=params.system_prompt,
            user_prompt=params.prompt or full_prompt,
            full_prompt=full_prompt,
            metadata={
                "backend": "codex",
                "label": params.label,
                "model": params.model,
                "cwd": str(params.cwd),
                "reasoning_effort": params.reasoning_effort,
                "allowed_agent_capabilities": params.allowed_agent_capabilities,
            },
        )
        cmd, schema_file = _codex_build_cmd(
            params.model,
            params.cwd,
            params.allowed_agent_capabilities,
            params.output_format,
            params.reasoning_effort,
            session_id=params.session_id if params.resume_session else None,
        )
        return transcript_path, cmd, schema_file


# ---------------------------------------------------------------------------
# Codex _call_once helpers
# ---------------------------------------------------------------------------


def _codex_build_cmd(
    model: str,
    cwd: str | Path,
    allowed_agent_capabilities: list[str] | None,
    output_format: dict[str, Any] | None,
    reasoning_effort: str | None,
    session_id: str | None = None,
) -> tuple[list[str], Any]:
    """Build the codex exec command and optional schema tempfile."""
    import tempfile

    cwd_path = str(Path(cwd).resolve())
    sandbox = _codex_sandbox_mode(allowed_agent_capabilities)
    codex_bin = shutil.which("codex")
    if codex_bin is None:
        raise AgentProviderError("Codex CLI not found on PATH", provider="codex")

    if session_id:
        cmd = [codex_bin, "exec", "resume", "--json", "-m", model]
    else:
        cmd = [codex_bin, "exec", "--json", "-m", model, "-C", cwd_path]
    # Search is provider-hosted and does not traverse the container network.
    # Pin it off for harness calls; /etc/codex/requirements.toml enforces the
    # same rule for interactive sessions and rejects conflicting overrides.
    cmd.extend(["-c", 'web_search="disabled"'])
    if reasoning_effort:
        cmd.extend(["-c", f'model_reasoning_effort="{reasoning_effort}"'])

    # Codex's bwrap sandbox cannot run in a Sandbox or in any container whose
    # runtime left a marker file (no user namespaces): always bypass there.
    if inside_session_runtime() or container_marker_file() or sandbox == "danger-full-access":
        cmd.append("--dangerously-bypass-approvals-and-sandbox")
    elif session_id:
        cmd.extend(["-c", f'sandbox_mode="{sandbox}"'])
    else:
        cmd.extend(["-s", sandbox])

    schema_file = None
    if output_format is not None:
        patched = _codex_ensure_additional_properties(output_format)
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".json", delete=False, encoding="utf-8"
        ) as sf:
            json.dump(patched, sf)
            schema_file = sf
        cmd.extend(["--output-schema", schema_file.name])

    if session_id:
        cmd.append(session_id)
    cmd.append("-")
    logger.debug("Codex cmd: %s", " ".join(cmd[:10]))
    return cmd, schema_file


def _codex_thread_id(events: list[dict[str, Any]]) -> str | None:
    """Return the resumable thread identifier emitted by ``codex exec``."""
    for event in events:
        if event.get("type") == "thread.started" and isinstance(event.get("thread_id"), str):
            return event["thread_id"]
    return None


_NESTED_HOMES: dict[str, str] = {}
# Serializes the check-then-create of _NESTED_HOMES: parallel searches in one
# process share a cache key and would otherwise create the same home at once.
_NESTED_HOMES_LOCK = threading.Lock()


def _remove_nested_homes() -> None:
    """Remove every nested home this process created (runs at normal interpreter exit)."""
    for home in list(_NESTED_HOMES.values()):
        remove_owned(Path(home))
    _NESTED_HOMES.clear()


# A SIGKILL or default-disposition SIGTERM skips this; the next sweep reclaims it.
atexit.register(_remove_nested_homes)


def _ticket_home_scope() -> str:
    """Return a filesystem-safe namespace unique to this process incarnation.

    The process start token keeps a reused PID from re-adopting the
    deterministic home path of a dead process.
    """
    import hashlib

    slug = os.environ.get("BOOLEY_SLUG", "").strip() or "ticket"
    process = capture_process_identity(os.getpid())
    start_token = process.start_token if process is not None else 0
    identity = f"{slug}-pid-{os.getpid()}-{start_token}"
    safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in identity)[:32]
    digest = hashlib.sha1(identity.encode("utf-8")).hexdigest()[:8]
    return f"{safe or 'ticket'}-{digest}"


def _populate_private_codex_home(
    codex_dir: Path,
    booley_env: dict[str, str],
    enabled_mcp_tools: list[str] | None = None,
    auth_mode: str = "subscription",
) -> None:
    """Regenerate one destination config and link the existing native credential."""
    from booley.runtime.mcp_config import generate_codex_config

    config_path = codex_dir / "config.toml"
    existing = config_path.read_text(encoding="utf-8") if config_path.exists() else None
    gateway_url = None
    if auth_mode == GATEWAY_AUTH:
        gateway_url = gateway_settings_from_env().url
    config_path.write_text(
        generate_codex_config(
            enabled_mcp_tools=enabled_mcp_tools,
            extra_env=booley_env,
            existing_config=existing,
            gateway_url=gateway_url,
            gateway_cwd=str(codex_dir),
        ),
        encoding="utf-8",
    )
    from booley.runtime.auth_token import link_codex_auth, subscription_creds_path

    link_codex_auth(subscription_creds_path("codex"), codex_dir / "auth.json", auth_mode)


def _ensure_nested_codex_home(
    parent_label: str,
    allowed_mcp_tools: list[str] | None,
    extra_env: dict[str, str] | None = None,
    auth_mode: str = "subscription",
) -> str:
    """Create a cached private home exposing only the nested agent's MCP allowlist.

    Developer homes expose Specialists; allowing a Specialist to inherit that
    configuration can recursively spawn itself. Each caller declares its safe
    Flow allowlist. Empty/None lists expose no MCP tools. The cache identity is
    the ticket scope, allowlist and explicitly scoped environment; a cache hit
    leaves the existing config untouched.
    """
    import hashlib

    allowlist = list(allowed_mcp_tools or [])
    # Deterministic cache key from the allowlist content. Empty -> "_none".
    allowlist_str = ",".join(sorted(allowlist))
    ticket_scope = _ticket_home_scope()
    env_str = json.dumps(extra_env or {}, sort_keys=True, separators=(",", ":"))
    cache_key = f"{ticket_scope}:{allowlist_str or '_none'}:{env_str}:{auth_mode}"
    with _NESTED_HOMES_LOCK:
        cached = _NESTED_HOMES.get(cache_key)
        if cached is not None:
            from booley.runtime.auth_token import link_codex_auth, subscription_creds_path

            link_codex_auth(
                subscription_creds_path("codex"), Path(cached) / ".codex" / "auth.json", auth_mode
            )
            return cached

        # Dir name: short hash of the cache key, plus a hint of the parent_label
        # for easier debugging when poking around /tmp.
        digest = hashlib.sha1(cache_key.encode("utf-8")).hexdigest()[:8]
        safe_label = "".join(
            c if c.isalnum() or c in "-_" else "_" for c in (parent_label or "anon")
        )[:40]
        nested = scratch_root() / f"codex-nested-home-{ticket_scope}-{safe_label}-{digest}"
        _create_nested_codex_home(nested, allowlist, extra_env, auth_mode)
        _NESTED_HOMES[cache_key] = str(nested)
        return _NESTED_HOMES[cache_key]


def _create_nested_codex_home(
    nested: Path, allowlist: list[str], extra_env: dict[str, str] | None, auth_mode: str
) -> None:
    """Create and populate the nested home at *nested* (callers hold the cache lock)."""
    codex_dir = nested / ".codex"
    codex_dir.mkdir(parents=True, exist_ok=True)
    mark_owned(nested)

    # Forward all BOOLEY_* env so MCP-spawned MCP endpoint subprocesses (run_sim_batch,
    # bwave, etc.) can locate the project, logs dir, and ticket slug. Codex
    # *replaces* the MCP process env when [env] is present, so we have to
    # enumerate everything the child needs.
    # The gateway token (and the command that mints it) reaches Codex only
    # through its inherited environment; neither may be written into the
    # generated config.toml.
    secret_names = {GATEWAY_TOKEN_ENV, GATEWAY_TOKEN_COMMAND_ENV}
    booley_env = {
        k: v for k, v in os.environ.items() if k.startswith("BOOLEY_") and k not in secret_names
    }
    booley_env.update(extra_env or {})
    booley_env["BOOLEY_NESTED_AGENT"] = "1"
    booley_env["BOOLEY_NESTED_MCP_TOOLS"] = ",".join(allowlist)

    _populate_private_codex_home(codex_dir, booley_env, auth_mode=auth_mode)


def _log_agent_done(tag: str, result: AgentResult) -> None:
    """Log the usage summary of a finished Codex run."""
    logger.info(
        "%sCodex agent done (%s)",
        tag,
        format_usage_log(
            result.input_tokens, result.cached_tokens, result.output_tokens, result.cost_usd
        ),
    )


def _log_transient_retry(failures: int, exc: Exception, backoff: float) -> None:
    """Log a transient Codex failure that will be retried after *backoff* seconds."""
    logger.warning(
        "Codex transient error (attempt %d/%d): %s -- retrying in %.0fs",
        failures,
        MAX_API_RETRIES,
        exc,
        backoff,
    )


def _gateway_token_command_active() -> bool:
    """Whether the gateway's token comes from ``BOOLEY_GATEWAY_TOKEN_COMMAND``."""
    try:
        return gateway_settings_from_env().token_command is not None
    except GatewayConfigError:
        return False


def _with_command_token(env: dict[str, str] | None, token: str) -> dict[str, str]:
    """Return the Codex child env carrying the command's *token*.

    Codex's unchanged auth helper reads the token from its inherited env; the
    command that minted it stays out so the helper sees exactly one source.
    """
    child_env = dict(os.environ) if env is None else env
    child_env[GATEWAY_TOKEN_ENV] = token
    child_env.pop(GATEWAY_TOKEN_COMMAND_ENV, None)
    return child_env


async def _resolve_gateway_command_token() -> str | None:
    """Validate the gateway config before spawning; return the command's token if any.

    Raises :class:`GatewayConfigError` naming the missing variable, or the token
    command's failure. The command runs in a worker thread so a slow one never
    blocks the event loop.
    """
    settings = gateway_settings_from_env()
    if settings.token_command is None:
        return None
    return await anyio.to_thread.run_sync(gateway_token_for, settings)


async def _codex_spawn(
    cmd: list[str], params: AgentCallParams, auth_mode: str = "subscription"
) -> tuple[asyncio.subprocess.Process, Path]:
    """Spawn the codex subprocess with piped I/O.

    In a Sandbox, a private HOME exposes the recursion-safe MCP tools
    in ``params.nested_mcp_tools`` and carries the scoped MCP environment.
    An unlabeled caller uses "_anonymous" with an empty allowlist.
    """
    command_token = await _resolve_gateway_command_token() if auth_mode == GATEWAY_AUTH else None
    env = None
    from booley.runtime.auth_token import credential_plan, defers_to_cli, subscription_creds_path

    if not defers_to_cli(auth_mode) and os.environ.get("CODEX_HOME"):
        env = {**os.environ, "CODEX_HOME": str(subscription_creds_path("codex").parent)}
    if inside_session_runtime() and not params.text_only:
        env = dict(os.environ)
        env["HOME"] = _ensure_nested_codex_home(
            params.label or "_anonymous",
            params.nested_mcp_tools,
            params.nested_mcp_env,
            auth_mode=auth_mode,
        )
        env["CODEX_HOME"] = str(Path(env["HOME"]) / ".codex")

    if auth_mode == "subscription":
        # [agent] auth = "subscription": drop the API key so Codex bills the
        # auth.json login instead of the key. Host-side the env is otherwise
        # inherited, so the scrub forces an explicit copy.
        env = dict(os.environ) if env is None else env
        env.pop("OPENAI_API_KEY", None)

    if params.text_only:
        cmd, env = prepare_codex_text_only(cmd, params, dict(os.environ), auth_mode=auth_mode)
        if auth_mode == "subscription":
            env.pop("OPENAI_API_KEY", None)

    plan = credential_plan("codex", auth_mode)
    plan.require_credential()
    if not defers_to_cli(auth_mode) or plan.values:
        env = plan.child_environment(dict(os.environ) if env is None else env)
    if command_token is not None:
        env = _with_command_token(env, command_token)

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        limit=16 * 1024 * 1024,
        cwd=str(Path(params.cwd).resolve()),
        env=env,
    )
    codex_home = (env or os.environ).get("CODEX_HOME")
    if codex_home:
        session_root = Path(codex_home) / "sessions"
    else:
        home = (env or os.environ).get("HOME", str(Path.home()))
        session_root = Path(home) / ".codex" / "sessions"
    return proc, session_root


async def _drain_stream(stream: asyncio.StreamReader, buf: bytearray) -> None:
    """Read all chunks from *stream* into *buf* until EOF."""
    while True:
        chunk = await stream.read(8192)
        if not chunk:
            break
        buf.extend(chunk)


def _build_codex_result(
    raw_output: str,
    raw_stderr: str,
    returncode: int,
    params: AgentCallParams,
    transcript_path: Path | None,
    paths: AgentArtifactPaths,
) -> AgentResult:
    """Parse Codex output, persist transcripts, classify errors, and build AgentResult."""
    output, in_tok, out_tok, cached_tok, error_msg, events = parse_codex_events(raw_output)
    _codex_write_transcript(events, transcript_path)
    write_codex_markdown(
        events,
        transcript_path,
        markdown_path=paths.transcript_markdown,
        actual_prompt=_codex_transcript_prompt(params),
    )
    _codex_check_errors(error_msg, output, returncode, raw_stderr, raw_output, model=params.model)
    structured, structured_fallback = _codex_resolve_structured(params.output_format, output)
    return AgentResult(
        output=output,
        structured=structured,
        input_tokens=in_tok,
        output_tokens=out_tok,
        cached_tokens=cached_tok,
        cost_usd=estimate_cost(params.model, in_tok, cached_tok, out_tok),
        structured_fallback=structured_fallback,
        session_id=_codex_thread_id(events),
    )


async def _codex_run_subprocess(
    cmd: list[str],
    params: AgentCallParams,
    *,
    full_prompt: str,
    on_event: Any,
    auth_mode: str = "subscription",
    on_start: Callable[[], None] | None = None,
) -> tuple[str, str, int]:
    """Spawn codex exec, stream I/O, return (stdout, stderr, returncode)."""
    proc, session_root = await _codex_spawn(cmd, params, auth_mode)
    stdout_buf = bytearray()
    stderr_buf = bytearray()
    live_usage = CodexLiveUsage(params.model, on_event, session_root)
    prompt_fed = False

    async def _stream_and_drain() -> None:
        nonlocal prompt_fed
        # The child exists: the start is confirmed. Inside the timeout/cancel
        # cleanup of ``_run_codex_work``, so the notice never outlives a kill.
        if on_start is not None:
            on_start()
        assert proc.stdin is not None
        prompt_fed = await _feed_prompt(proc.stdin, full_prompt)

        assert proc.stderr is not None
        stderr_task = asyncio.create_task(_drain_stream(proc.stderr, stderr_buf))
        try:
            assert proc.stdout is not None
            await _read_stdout(proc.stdout, stdout_buf, on_event, live_usage)
            await proc.wait()
        finally:
            await live_usage.close()
            stderr_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await stderr_task

    await _run_codex_work(_stream_and_drain(), proc, timeout_seconds=params.timeout_seconds)
    # ``_stream_and_drain`` awaited ``proc.wait()``, so the exit status is set here.
    assert proc.returncode is not None
    if not prompt_fed and proc.returncode == 0:
        # A success would answer a truncated prompt; a non-zero exit is
        # classified from Codex's own output by the caller.
        raise AgentProviderError(
            "Codex exited 0 before reading the whole prompt", provider="codex"
        )

    return (
        bytes(stdout_buf).decode("utf-8", errors="replace"),
        bytes(stderr_buf).decode("utf-8", errors="replace"),
        proc.returncode,
    )


async def _feed_prompt(stdin: asyncio.StreamWriter, prompt: str) -> bool:
    """Write the prompt to Codex's stdin and close it; return whether it all went.

    Codex may exit before reading stdin (a rejected token, a bad config). The
    pipe then breaks mid-write. That is not the failure to report: Codex's own
    stdout, stderr, and exit code are, so a broken pipe only ends the feed.
    """
    try:
        stdin.write(prompt.encode("utf-8"))
        await stdin.drain()
        stdin.close()
        await stdin.wait_closed()
    except (BrokenPipeError, ConnectionResetError) as exc:
        logger.debug("Codex closed stdin before reading the whole prompt: %r", exc)
        return False
    return True


async def _terminate_process(proc: asyncio.subprocess.Process) -> None:
    """Kill a backend process and wait for its resources to be reaped."""
    if proc.returncode is None:
        proc.kill()
    await proc.wait()


async def _run_codex_work(
    work: Coroutine[Any, Any, None], proc: asyncio.subprocess.Process, *, timeout_seconds: int
) -> None:
    """Run streamed Codex work and always terminate its process on cancellation."""
    try:
        await asyncio.wait_for(work, timeout=timeout_seconds)
    except TimeoutError as err:
        await _terminate_process(proc)
        raise AgentTimeoutError(f"Codex timed out after {timeout_seconds}s") from err
    except asyncio.CancelledError:
        await _terminate_process(proc)
        raise


async def _read_stdout(
    stdout: asyncio.StreamReader,
    buf: bytearray,
    on_event: Any,
    live_usage: CodexLiveUsage | None = None,
) -> None:
    """Read stdout, optionally dispatching on_event for agent messages."""
    if on_event is not None:
        async for raw_line in stdout:
            buf.extend(raw_line)
            decoded = raw_line.decode("utf-8", errors="replace").strip()
            if not decoded:
                continue
            try:
                ev = json.loads(decoded)
                if not isinstance(ev, dict):
                    continue
                _dispatch_stdout_event(ev, on_event, live_usage)
            except Exception:  # noqa: BLE001 — tolerate malformed/partial JSON lines in the event stream
                pass
    else:
        while True:
            chunk = await stdout.read(8192)
            if not chunk:
                break
            buf.extend(chunk)


def _dispatch_stdout_event(event: dict, on_event: Any, live_usage: CodexLiveUsage | None) -> None:
    """Route one validated ``codex exec --json`` record."""
    etype = event.get("type")
    item = event.get("item", {})
    if etype == "thread.started" and live_usage is not None:
        thread_id = event.get("thread_id")
        if isinstance(thread_id, str) and thread_id:
            live_usage.start(thread_id)
        return
    if etype == "turn.completed" and live_usage is not None:
        live_usage.completed(event.get("usage", {}))
        return
    if etype != "item.completed":
        return
    if on_event is None:
        return
    if item.get("type") == "agent_message" and item.get("text"):
        on_event({"type": "agent_text", "text": item["text"]})
    elif item.get("type") == "file_change":
        changes = item.get("changes", [])
        on_event(
            {
                "type": "file_change",
                "paths": [
                    change["path"]
                    for change in changes
                    if isinstance(change, dict) and isinstance(change.get("path"), str)
                ],
            }
        )


def _codex_check_errors(
    error_msg: str | None,
    output: str,
    returncode: int,
    raw_stderr: str,
    raw_output: str,
    *,
    model: str,
) -> None:
    """Raise appropriate exceptions for Codex error conditions."""
    # Progress messages are not a successful result when the usage cap ends the call.
    if error_msg and (not output or is_usage_limit(error_msg)):
        _raise_for_codex_detail(error_msg, prefix="Codex error", model=model)

    if returncode != 0:
        # Classify the full provider diagnostic, never agent text in JSONL stdout.
        if is_usage_limit(raw_stderr):
            _raise_for_codex_detail(
                raw_stderr, prefix=f"Codex exit code {returncode}", model=model
            )
        if not output:
            detail = (raw_stderr or raw_output)[:500]
            _raise_for_codex_detail(detail, prefix=f"Codex exit code {returncode}", model=model)


def _raise_for_codex_detail(detail: str, *, prefix: str, model: str) -> None:
    """Classify an error string and raise the appropriate exception."""
    if is_usage_limit(detail):
        raise UsageLimitError(detail, provider="codex")
    if is_context_exhausted(detail):
        raise ContextExhaustedError(detail, provider="codex")
    # Before the transient check: a refusal body can contain digits like "500".
    if is_model_refusal(detail):
        raise model_unavailable_error(model, "codex", detail)
    if is_auth_failure(detail) and _gateway_token_command_active():
        raise AgentAuthError(f"{prefix}: {detail}", provider="codex")
    if is_transient_error(RuntimeError(detail)):
        raise TransientAPIError(f"{prefix}: {detail}", retry_after=10)
    raise AgentProviderError(f"{prefix}: {detail}", provider="codex")


def _codex_resolve_structured(
    output_format: dict[str, Any] | None, output: str
) -> tuple[dict | None, bool]:
    """Resolve structured output from Codex response."""
    if output_format is None or not output:
        return None, False
    structured, structured_fallback = _codex_extract_structured(output)
    if structured_fallback and structured is not None:
        logger.info("Codex structured output recovered via last-segment extraction")
    elif structured is None:
        logger.warning("Codex structured output: JSON extraction failed")
    return structured, structured_fallback


# ----------------------------------------------------------------------------
# Live Codex usage bridge for the Console status bar.
#
# ``codex exec --json`` reports usage only when the whole turn completes.  Codex
# also persists the richer event stream used by its TUI, including cumulative
# ``token_count`` snapshots after each model response.  This module tails that
# stream when available and degrades to the public ``turn.completed`` event.
# ----------------------------------------------------------------------------

_POLL_INTERVAL_S = 0.1


class CodexLiveUsage:
    """Convert cumulative Codex snapshots into Console usage deltas."""

    def __init__(
        self, model: str, on_event: Callable[[dict], None] | None, session_root: Path | None
    ) -> None:
        self._model = model
        self._on_event = on_event
        self._session_root = session_root
        self._totals = (0, 0, 0)
        self._context = (0, None)
        self._stop = asyncio.Event()
        self._watch_task: asyncio.Task | None = None

    def start(self, thread_id: str) -> None:
        """Start tailing the rollout belonging to *thread_id*."""
        if not self._on_event or not self._session_root or self._watch_task:
            return
        self._watch_task = asyncio.create_task(self._watch_rollout(thread_id))

    def completed(self, usage: object) -> None:
        """Consume the public end-of-turn usage as a fallback/final correction."""
        values = as_dict(usage, default={}) or {}
        self._emit_snapshot(
            as_int(values.get("input_tokens"), 0) or 0,
            as_int(values.get("cached_input_tokens"), 0) or 0,
            as_int(values.get("output_tokens"), 0) or 0,
        )

    async def close(self) -> None:
        """Stop the rollout tail after draining its final complete records."""
        self._stop.set()
        if self._watch_task is not None:
            with contextlib.suppress(asyncio.CancelledError):
                await self._watch_task

    def _emit_snapshot(
        self,
        input_tokens: int,
        cached_tokens: int,
        output_tokens: int,
        *,
        context_tokens: int | None = None,
        context_limit: int | None = None,
    ) -> None:
        old_in, old_cached, old_out = self._totals
        if input_tokens < old_in or cached_tokens < old_cached or output_tokens < old_out:
            logger.debug("Ignoring regressive Codex usage snapshot")
            return
        delta = (input_tokens - old_in, cached_tokens - old_cached, output_tokens - old_out)
        context = (
            (context_tokens or 0, context_limit) if context_tokens is not None else self._context
        )
        if not any(delta) and context == self._context:
            return
        self._totals = (input_tokens, cached_tokens, output_tokens)
        self._context = context
        event = {
            "type": "usage",
            "output_tokens": delta[2],
            "cost_usd": estimate_cost(self._model, delta[0], delta[1], delta[2]),
        }
        if context_tokens is not None:
            event["context_tokens"] = context_tokens
        if context_limit is not None:
            event["context_limit"] = context_limit
        try:
            assert self._on_event is not None
            self._on_event(event)
        except Exception:  # display callback must not abort a paid turn
            logger.debug("Codex live usage callback failed", exc_info=True)

    async def _watch_rollout(self, thread_id: str) -> None:
        path = await self._find_rollout(thread_id)
        if path is None:
            return
        position = 0
        while not self._stop.is_set():
            position = self._read_rollout(path, position)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop.wait(), timeout=_POLL_INTERVAL_S)
        self._read_rollout(path, position)

    async def _find_rollout(self, thread_id: str) -> Path | None:
        assert self._session_root is not None
        pattern = f"rollout-*{thread_id}.jsonl"
        while not self._stop.is_set():
            matches = list(self._session_root.glob(f"*/*/*/{pattern}"))
            if matches:
                return max(matches, key=lambda path: path.stat().st_mtime_ns)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop.wait(), timeout=_POLL_INTERVAL_S)
        return None

    def _read_rollout(self, path: Path, position: int) -> int:
        try:
            with path.open("r", encoding="utf-8") as stream:
                stream.seek(position)
                while line := stream.readline():
                    if not line.endswith("\n"):
                        break
                    position = stream.tell()
                    self._consume_rollout_line(line)
        except OSError:
            logger.debug("Codex rollout read failed: %s", path, exc_info=True)
        return position

    def _consume_rollout_line(self, line: str) -> None:
        try:
            record = as_dict(json.loads(line), default={}) or {}
        except json.JSONDecodeError:
            return
        payload = as_dict(record.get("payload"), default={}) or {}
        if record.get("type") != "event_msg" or payload.get("type") != "token_count":
            return
        info = as_dict(payload.get("info"), default={}) or {}
        total = as_dict(info.get("total_token_usage"), default={}) or {}
        last = as_dict(info.get("last_token_usage"), default={}) or {}
        self._emit_snapshot(
            as_int(total.get("input_tokens"), 0) or 0,
            as_int(total.get("cached_input_tokens"), 0) or 0,
            as_int(total.get("output_tokens"), 0) or 0,
            context_tokens=as_int(last.get("input_tokens"), 0) or 0,
            context_limit=as_int(info.get("model_context_window")),
        )


# ----------------------------------------------------------------------------
# Fail-closed Codex composition with no built-in execution capabilities.
#
# The pinned Codex (``data/docker/agent-clis-package.json``) registers
# apply_patch from model metadata independently of shell feature flags. A private
# exact-model catalog removes that metadata; explicit startup overrides remove the
# remaining tool registration gates. No user/project MCP configuration or skills
# are inherited into the empty analysis workspace.
# The catalog entry is generated, not read from the models cache, under the
# gateway policy (that cache comes from the native login the policy excludes) and
# whenever the cache lacks the model.
# ----------------------------------------------------------------------------

# Booley's system prompt already arrives in the stdin prompt.
_GATEWAY_BASE_INSTRUCTIONS = (
    "Follow the instructions in the user message. Use only the tools offered to you."
)

_DISABLED_FEATURES = (
    "shell_tool",
    # Redundant with agents.enabled=false on Codex >= 0.145; kept for older host CLIs,
    # where it is the only switch for the V1 subagent tools.
    "multi_agent",
    "multi_agent_v2",
    "apps",
    "plugins",
    "tool_suggest",
    "view_image",
    "js_repl",
    "code_mode",
    "code_mode_only",
    "memories",
    "image_generation",
    "exec_permission_approvals",
    "request_permissions_tool",
    "deferred_executor",
    "current_time_reminder",
    "sleep_tool",
    "token_budget",
    "goals",
)


def prepare_codex_text_only(
    command: list[str],
    params: AgentCallParams,
    environment: Mapping[str, str],
    *,
    auth_mode: str = "subscription",
) -> tuple[list[str], dict[str, str]]:
    """Build an isolated invocation config; a model absent from the cache gets a generated entry."""
    original = Path(
        environment.get("CODEX_HOME") or Path(environment.get("HOME", str(Path.home()))) / ".codex"
    )
    # Fails loud, naming the variable, before any file is written.
    gateway_url = gateway_settings_from_env(environment).url if auth_mode == GATEWAY_AUTH else None
    selected = None if gateway_url else _cached_model(original, params.model)
    if selected is None:
        if not gateway_url:
            logger.warning(
                "Codex models cache lacks %r; using Booley's generated tool-free catalog entry",
                params.model,
            )
        selected = _generated_model(params.model, params.reasoning_effort)
    private = Path(params.cwd) / ".text-only-codex"
    private.mkdir(exist_ok=True, mode=0o700)
    catalog = _write_catalog(private, selected)
    from booley.runtime.auth_token import link_codex_auth

    link_codex_auth(original / "auth.json", private / "auth.json", auth_mode)
    if params.nested_mcp_tools or gateway_url:
        _write_config(private, params, gateway_url)
    env = {**environment, "CODEX_HOME": str(private)}
    settings = [
        f"model_catalog_json={json.dumps(str(catalog))}",
        'web_search="disabled"',
        "agents.enabled=false",
        "tools.update_plan.enabled=false",
        "tools.experimental_request_user_input.enabled=false",
        "project_doc_max_bytes=0",
        *[f"features.{feature}=false" for feature in _DISABLED_FEATURES],
    ]
    overrides = [part for setting in settings for part in ("-c", setting)]
    return [*command[:-1], "--skip-git-repo-check", *overrides, command[-1]], env


def _write_catalog(private: Path, selected: Mapping[str, object]) -> Path:
    """Write the one-model catalog with every tool capability forced off."""
    model = {
        **selected,
        "shell_type": "disabled",
        "apply_patch_tool_type": None,
        "experimental_supported_tools": [],
        "tool_mode": "direct",
        "node_repl_disabled": True,
        "supports_search_tool": False,
    }
    catalog = private / "model-catalog.json"
    catalog.write_text(json.dumps({"models": [model]}), encoding="utf-8")
    return catalog


def _write_config(private: Path, params: AgentCallParams, gateway_url: str | None) -> None:
    """Write ``config.toml``: the nested MCP server (if any) and, under the gateway, its provider."""
    nested_env = {
        **(params.nested_mcp_env or {}),
        "BOOLEY_NESTED_AGENT": "1",
        "BOOLEY_NESTED_MCP_TOOLS": ",".join(params.nested_mcp_tools or ()),
    }
    config_path = private / "config.toml"
    existing = config_path.read_text(encoding="utf-8") if config_path.exists() else None
    config_path.write_text(
        generate_codex_config(
            extra_env=nested_env,
            existing_config=existing,
            gateway_url=gateway_url,
            gateway_cwd=str(private),
            booley_server=bool(params.nested_mcp_tools),
        ),
        encoding="utf-8",
    )


def _generated_model(name: str, effort: str | None) -> dict[str, object]:
    """Catalog entry for *name* when the gateway or a cache without it supplies none.

    Mirrors the pinned Codex's ``model_info_from_slug`` (the fallback for an
    unknown slug) with three deviations: the tool fields (forced off by
    ``_write_catalog``), the reasoning levels (the configured *effort*), and a
    short ``base_instructions`` instead of Codex's coding-agent prompt. Every
    field without a serde default in ``ModelInfo`` is present.
    """
    return {
        "slug": name,
        "display_name": name,
        "description": None,
        "supported_reasoning_levels": (
            [{"effort": effort, "description": effort}] if effort else []
        ),
        **({"default_reasoning_level": effort} if effort else {}),
        "visibility": "none",
        "supported_in_api": True,
        "priority": 99,
        "availability_nux": None,
        "upgrade": None,
        "support_verbosity": False,
        "default_verbosity": None,
        "truncation_policy": {"mode": "bytes", "limit": 10_000},
        "context_window": 272_000,
        "max_context_window": 272_000,
        "effective_context_window_percent": 95,
        "base_instructions": _GATEWAY_BASE_INSTRUCTIONS,
    }


def _cached_model(original: Path, name: str) -> dict[str, object] | None:
    """The cache's entry for *name*, or None when the cache is absent or lacks the model.

    An unreadable, malformed or ambiguous cache is a fault, not a missing model.
    """
    try:
        data = require_dict(
            json.loads((original / "models_cache.json").read_text(encoding="utf-8"))
        )
        matches = [
            model
            for model in require_list(data.get("models"))
            if isinstance(model, dict) and model.get("slug") == name
        ]
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise ValueError(
            "Text-only analysis requires the exact model in the Codex models cache; refresh Codex model metadata first"
        ) from exc
    if len(matches) > 1:
        raise ValueError(
            "Text-only analysis requires exactly one exact model in the Codex models cache"
        )
    return matches[0] if matches else None
