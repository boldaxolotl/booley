"""Booley MCP server — exposes Flows and Specialists as structured MCP tools.

Two transports (``--transport``, or ``BOOLEY_MCP_TRANSPORT``):

- ``stdio`` (default) — spawned by the agent app / SDK as a child process
  inside the Sandbox. The agent client owns the child process lifetime.
- ``http`` — a streamable-HTTP server on ``127.0.0.1``. Used by
  the Sandbox: the devcontainer ``postStartCommand`` starts it
  on every container start (including resume), and the agent app *connects*
  to a URL instead of owning a child process — so a devcontainer stop→start
  no longer strands the client with a dead stdio pipe it never re-spawns.

Each MCP tool call dispatches to the endpoint's canonical Python module,
inheriting env vars (BOOLEY_SLUG, BOOLEY_LOGS_DIR, etc.) from the container.

B-Wave MCP tools are registered separately with hand-authored schemas since
bwave uses subparsers + REMAINDER, not cleanly auto-extractable.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import hashlib
import logging
import os
import sys
import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from mcp import MCPError
from mcp.server import Server
from mcp.server.request_state import RequestStateBoundary, RequestStateSecurity
from mcp.server.stdio import stdio_server
from mcp.types import (
    INTERNAL_ERROR,
    INVALID_PARAMS,
    CallToolRequestParams,
    CallToolResult,
    ElicitRequest,
    ElicitRequestFormParams,
    InputRequiredResult,
    ListToolsResult,
    PaginatedRequestParams,
    TextContent,
)
from mcp.types import Tool as McpSdkTool

from booley import __version__
from booley.config.feature_flags import FeatureConfigError
from booley.core import booley_dir_parts
from booley.core.booley_dir import BooleyPaths, common_path
from booley.core.booley_layout import (
    BOOLEY_DIR_NAME,
    JOB_LOGS_DIR_NAME,
    BooleyLayoutError,
    OldBooleyLayoutError,
)
from booley.core.checkout_role import SourceCheckoutProjectError
from booley.mcp import (
    _bootstrap,
    _job_dispatch,
    _protocol_handlers,
    _subprocess_runner,
    caller_checkout,
    catalog,
    handle_pruning,
    job_ownership,
)
from booley.mcp.agent_thread import resolve_agent_thread
from booley.mcp.application import (
    McpApplication,
    McpInputRequired,
    McpRequestContext,
    McpToolDefinition,
    McpToolPayload,
    UnknownMcpToolError,
)
from booley.mcp.caller_checkout import CallerCheckout
from booley.mcp.registry import custom_directory, selected_directory
from booley.runtime import loopback_http, runtime_context
from booley.runtime.heartbeat import REAPER_HEARTBEAT_PATH, touch_reaper_heartbeat
from booley.runtime.mcp_config import (
    DEFAULT_HTTP_PORT,
    DEVELOPER_AGENT_ENV,
    HTTP_CATALOG_PATH,
    HTTP_ENDPOINT_PATH,
    HTTP_IDENTITY_PATH,
    HTTP_PORT_ENV,
    http_identity,
    http_port,
)
from booley.runtime.owned_scratch import sweep_stale_scratch

if TYPE_CHECKING:
    from mcp.server.context import ServerRequestContext

logger = logging.getLogger(__name__)

# Route logging to stderr — stdout is the MCP JSON-RPC pipe.
logging.basicConfig(
    level=logging.INFO, stream=sys.stderr, format="[mcp] %(levelname)s %(message)s"
)

# In-Sandbox MCP servers are Docker containers spawned by Codex/Claude tabs.
# Clients do not always tear them down promptly, so the server exits itself
# after sitting idle. Set BOOLEY_MCP_IDLE_TIMEOUT_SECONDS=0 to disable.
_DEFAULT_MCP_IDLE_TIMEOUT_SECONDS = 2 * 60 * 60
_DEFAULT_MCP_MAX_AGE_SECONDS = 12 * 60 * 60
_MCP_WATCHDOG_POLL_SECONDS = 30.0

# HTTP transport (the Sandbox, ADR 0023). Loopback only — the URL is
# reachable from agent apps inside the same container, never from the host.
_HTTP_HOST = "127.0.0.1"

# The reaper (booley.docker.reaper) reads this epoch-seconds heartbeat via
# ``docker exec`` to decide if a Sandbox is idle (ADR 0018 WS2/WS4).
# Canonical path + touch helper live in booley.runtime.heartbeat; the module-level
# alias stays monkeypatchable for tests.
_MCP_HEARTBEAT_PATH = REAPER_HEARTBEAT_PATH


class _McpLifetime:
    """Track activity and decide when an interactive MCP server is stale."""

    def __init__(
        self,
        idle_timeout_seconds: float | None,
        max_age_seconds: float | None,
        *,
        now: Callable[[], float] = time.monotonic,
        heartbeat_path: str | None = None,
    ) -> None:
        self.idle_timeout_seconds = idle_timeout_seconds
        self.max_age_seconds = max_age_seconds
        self._now = now
        self._started_at = now()
        self._last_activity_at = self._started_at
        self._in_flight = 0
        # Wall-clock heartbeat for the external reaper (None disables it).
        self._heartbeat_path = heartbeat_path
        self._write_heartbeat()

    @classmethod
    def from_env(cls, *, self_exit: bool = True) -> _McpLifetime:
        """Build the lifetime policy for this process from the environment.

        ``self_exit=False`` (HTTP transport) keeps the reaper heartbeat but
        disables the idle/max-age self-exit: the HTTP server must stay up for
        the whole container lifetime — clients reconnect to its URL on demand,
        and a self-exited server would recreate the dead-endpoint bug the HTTP
        transport exists to fix. Container-level idle reaping (ADR 0018 WS2)
        remains the resource backstop.
        """
        if os.environ.get(DEVELOPER_AGENT_ENV) != "1":
            # Client-owned server lifetime: no self-exit, but MCP activity feeds
            # the Sandbox reaper heartbeat so active work does not read as idle
            # (ADR 0028 Decision 11).
            return cls(None, None, heartbeat_path=_MCP_HEARTBEAT_PATH)
        if not self_exit:
            return cls(None, None, heartbeat_path=_MCP_HEARTBEAT_PATH)
        return cls(
            _subprocess_runner.env_timeout_seconds(
                "BOOLEY_MCP_IDLE_TIMEOUT_SECONDS", _DEFAULT_MCP_IDLE_TIMEOUT_SECONDS
            ),
            _subprocess_runner.env_timeout_seconds(
                "BOOLEY_MCP_MAX_AGE_SECONDS", _DEFAULT_MCP_MAX_AGE_SECONDS
            ),
            heartbeat_path=_MCP_HEARTBEAT_PATH,
        )

    def _write_heartbeat(self) -> None:
        """Record wall-clock activity for the reaper (best-effort)."""
        touch_reaper_heartbeat(self._heartbeat_path)

    def mark_activity(self) -> None:
        self._last_activity_at = self._now()
        self._write_heartbeat()

    def mark_mcp_endpoint_start(self) -> None:
        self._in_flight += 1
        self.mark_activity()

    def mark_mcp_endpoint_end(self) -> None:
        self._in_flight = max(0, self._in_flight - 1)
        self.mark_activity()

    def should_exit(self) -> tuple[bool, str]:
        """Return whether the server should exit and the reason."""
        if self._in_flight > 0:
            return False, ""
        now = self._now()
        if (
            self.idle_timeout_seconds is not None
            and now - self._last_activity_at >= self.idle_timeout_seconds
        ):
            return True, f"idle for {int(now - self._last_activity_at)}s"
        if self.max_age_seconds is not None and now - self._started_at >= self.max_age_seconds:
            return True, f"older than {int(now - self._started_at)}s"
        return False, ""

    async def wait_until_stale(self) -> str:
        """Sleep until the configured lifetime policy says to exit."""
        while self.idle_timeout_seconds is not None or self.max_age_seconds is not None:
            should_exit, reason = self.should_exit()
            if should_exit:
                return reason
            await asyncio.sleep(_MCP_WATCHDOG_POLL_SECONDS)
        await asyncio.Event().wait()
        return ""


def build_mcp_probe_payload() -> dict[str, Any]:
    """Build the real Sandbox catalog and return Doctor's payload, creating nothing.

    The log location is resolved and checked, not made.
    """
    _load_agent_settings_from_toml()
    application, _mcp_tools, discovery_errors = _bootstrap.build_mcp_catalog(
        _McpLifetime(None, None)
    )
    return _catalog_payload(application, discovery_errors, _configured_logs_dir())


def _configured_logs_dir() -> str:
    """The interactive log directory: ``BOOLEY_LOGS_DIR``, else the Sandbox default, else ``""``."""
    return os.environ.get("BOOLEY_LOGS_DIR") or str(_job_logs_dir() or "")


def _catalog_payload(
    application: McpApplication, discovery_errors: list[str], logs_dir: str
) -> dict[str, Any]:
    """Doctor's payload for a built catalog: tools, discovery errors and the log checks.

    The log checks run on each call and create nothing.
    """
    return {
        "tools": [tool.name for tool in application.list_tools()],
        "errors": discovery_errors,
        "logs_dir": logs_dir,
        "logs_dir_ok": _logs_dir_in_own_booley_dir(logs_dir),
        "logs_dir_writable": _logs_dir_writable(logs_dir),
    }


def _logs_dir_writable(logs_dir: str) -> bool:
    """Whether *logs_dir* could be created and written, checked without creating it."""
    from booley.flows.endpoint_cli import ReportDirError, require_usable_report_dir

    if not logs_dir:
        return False
    try:
        require_usable_report_dir(logs_dir)
    except ReportDirError:
        return False
    return True


def _logs_dir_in_own_booley_dir(logs_dir: str) -> bool:
    """Whether *logs_dir* sits under the checkout's own Booley Directory (``.booley``)."""
    return f"/{BOOLEY_DIR_NAME}/{JOB_LOGS_DIR_NAME}/" in logs_dir.replace("\\", "/")


def _sdk_tool_result(
    payload: McpToolPayload | McpInputRequired,
) -> CallToolResult | InputRequiredResult:
    """Project transport-neutral results at the SDK boundary."""
    if isinstance(payload, McpInputRequired):
        return InputRequiredResult(
            request_state=payload.request_state,
            input_requests={
                payload.response_key: ElicitRequest(
                    method="elicitation/create",
                    params=ElicitRequestFormParams(
                        mode="form", message=payload.message, requested_schema=payload.form_schema
                    ),
                )
            },
        )
    return CallToolResult(
        content=[TextContent(type="text", text=block.text) for block in payload.content],
        structured_content=payload.structured_content,
        is_error=payload.is_error,
    )


def _tool_refusal(text: str) -> CallToolResult:
    """A refusal the calling agent reads and acts on, such as a layout that names Doctor."""
    return CallToolResult(content=[TextContent(type="text", text=text)], is_error=True)


async def _call_application_tool(
    application: McpApplication,
    params: CallToolRequestParams,
    context: ServerRequestContext | None = None,
) -> CallToolResult | InputRequiredResult:
    """Translate one application result or failure into MCP SDK types."""
    caller = await _caller_checkout(context, params)
    if caller is not None and caller.refusal is not None:
        return _tool_refusal(caller.refusal)
    request = await _request_context(context, params, caller)
    try:
        if context is None:
            payload = await application.call_tool(params.name, params.arguments or {})
        else:
            payload = await application.call_tool(
                params.name, params.arguments or {}, request_context=request
            )
        # Last, so the notice ends the response.
        payload = application.finalize(payload, request)
        return _sdk_tool_result(payload)
    except UnknownMcpToolError as exc:
        raise MCPError(INVALID_PARAMS, f"Unknown MCP tool: {exc.name}") from None
    except MCPError:
        raise
    except BooleyLayoutError as exc:
        return _tool_refusal(str(exc))
    except Exception as exc:
        logger.exception("Unexpected MCP tool failure for %s", params.name)
        message = "Internal server error"
        raise MCPError(INTERNAL_ERROR, message) from exc


def _client_name_and_meta(
    context: ServerRequestContext | None, params: CallToolRequestParams
) -> tuple[str, dict[str, Any]]:
    """The calling client's reported name and the call's ``_meta``."""
    client = context.session.client_params if context is not None else None
    name = client.client_info.name if client is not None else ""
    return name, dict(params.meta) if params.meta is not None else {}


async def _caller_checkout(
    context: ServerRequestContext | None, params: CallToolRequestParams
) -> CallerCheckout | None:
    """Look up the calling agent's checkout for a call that names none.

    ``None`` means no lookup was made: no SDK request (stdio, stateless) or an
    explicit ``work_dir``. A Codex call whose metadata names no workspace comes
    back with ``refusal`` set. Routing runs apart from the caller's agent lookup, so
    a failure there cannot change the checkout.
    """
    if context is None or context.request is None or (params.arguments or {}).get("work_dir"):
        return None
    name, meta = _client_name_and_meta(context, params)
    try:
        return await asyncio.to_thread(
            caller_checkout.caller_checkout, context.request, client_name=name, metadata=meta
        )
    except Exception:
        logger.debug("Caller checkout lookup unavailable", exc_info=True)
        return None


async def _request_context(
    context: ServerRequestContext | None,
    params: CallToolRequestParams,
    caller: CallerCheckout | None,
) -> McpRequestContext:
    """The request's verified inputs, its routed checkout and the agent behind it."""
    request = (
        McpRequestContext() if context is None else _application_request_context(context, params)
    )
    if caller is not None and caller.checkout is not None:
        request = replace(request, checkout=caller.checkout)
    name, meta = _client_name_and_meta(context, params)
    transport = None if context is None else context.request
    return replace(request, agent=resolve_agent_thread(name, meta, transport))


def _application_request_context(
    context: ServerRequestContext, params: CallToolRequestParams
) -> McpRequestContext:
    """Only SDK-boundary-verified request state enters application dispatch."""
    capabilities = context.session.client_capabilities
    form = (
        capabilities is not None
        and capabilities.elicitation is not None
        and capabilities.elicitation.form is not None
    )
    responses = (
        None
        if params.input_responses is None
        else {
            key: value.model_dump(mode="json", by_alias=False)
            for key, value in params.input_responses.items()
        }
    )
    return McpRequestContext(context.protocol_version, form, params.request_state, responses)


_BOUNDARY_EXEMPT_TOOLS = frozenset({catalog.POLL_MCP_TOOL_NAME, catalog.CANCEL_MCP_TOOL_NAME})


def _validate_project_boundary(validate_project: bool) -> None:
    """Re-check Project selection and retired custom-tool directory on requests."""
    if not validate_project:
        return
    custom_directory(BooleyPaths.from_ambient().checkout_dir)


def _build_sdk_server(
    application: McpApplication, lifetime: _McpLifetime, *, validate_project: bool = False
) -> Server:
    """Adapt the Booley MCP application to the MCP SDK server callbacks."""

    async def handle_list_tools(
        _ctx: ServerRequestContext, _params: PaginatedRequestParams | None
    ) -> ListToolsResult:
        lifetime.mark_activity()
        _validate_project_boundary(validate_project)
        return ListToolsResult(tools=[_sdk_tool(tool) for tool in application.list_tools()])

    async def handle_call_tool(
        _ctx: ServerRequestContext, params: CallToolRequestParams
    ) -> CallToolResult | InputRequiredResult:
        lifetime.mark_mcp_endpoint_start()
        try:
            from booley.targets.flow_names import canonical

            if canonical(params.name) not in _BOUNDARY_EXEMPT_TOOLS:
                try:
                    _validate_project_boundary(validate_project)
                except OldBooleyLayoutError as exc:
                    # Only an old layout names Doctor; every other boundary refusal keeps the
                    # MCPError that list_tools also raises.
                    return _tool_refusal(str(exc))
            return await _call_application_tool(application, params, _ctx)
        finally:
            lifetime.mark_mcp_endpoint_end()

    server = Server(
        "booley",
        version=__version__,
        on_list_tools=handle_list_tools,
        on_call_tool=handle_call_tool,
    )
    server.middleware.append(
        RequestStateBoundary(
            RequestStateSecurity.ephemeral(audience="booley"), default_audience="booley"
        )
    )
    return server


def _build_server(
    lifetime: _McpLifetime | None = None, *, server_identity: str | None = None
) -> tuple[Server, Callable[[], dict[str, Any]]]:
    """Build the MCP v2 adapter around the Booley MCP application.

    Also returns a reader of the catalog payload for the catalog just built, its log
    directory made absolute here, so a relative ``BOOLEY_LOGS_DIR`` is reported against
    this server's working directory.
    """
    _job_dispatch.reconcile_orphaned_jobs()
    lifetime = lifetime or _McpLifetime(None, None)
    application, mcp_tools, discovery_errors = _bootstrap.build_mcp_catalog(
        lifetime, server_identity
    )
    if discovery_errors:
        _bootstrap.log_discovery_errors(mcp_tools, discovery_errors)
    project_dir = None
    with contextlib.suppress(SourceCheckoutProjectError):
        project_dir = selected_directory()
    server = _build_sdk_server(application, lifetime, validate_project=project_dir is not None)
    logs_dir = _configured_logs_dir()
    if logs_dir:
        logs_dir = str(Path(logs_dir).absolute())
    return server, functools.partial(_catalog_payload, application, discovery_errors, logs_dir)


def _sdk_tool(tool: McpToolDefinition) -> McpSdkTool:
    """Convert one Booley-owned definition at the MCP SDK seam."""
    return McpSdkTool(
        name=tool.name,
        description=tool.description,
        input_schema=tool.input_schema,
        output_schema=tool.output_schema,
    )


def _job_logs_dir(*, create: bool = False) -> Path | None:
    """The Sandbox's per-session logs directory under the Main Booley Directory, unmade.

    The Sandbox is detected by a Project resolving from the server's environment
    and CWD; ``None`` means there is no Project or no usable Booley Directory.
    With *create*, ``common/`` is made first, holding its ``.gitignore``.
    """
    try:
        paths = BooleyPaths.from_ambient()
        selected = paths.checkout_dir
        common = paths.common_dir
        booley_dir = common
    except (FileNotFoundError, SourceCheckoutProjectError):
        return None
    except (OSError, ValueError, RuntimeError) as exc:
        logger.warning("Job logs directory unavailable: %s", exc)
        return None
    if not booley_dir.is_dir():
        return None
    session_id = _protocol_handlers.interactive_session_id()
    if selected.resolve() != common.resolve():
        # Host servers of different checkouts share a hostname: keep their Job
        # records, reports and Specialist sessions apart in the shared directory.
        session_id += "-" + hashlib.sha256(str(selected.resolve()).encode()).hexdigest()[:8]
    if create:
        return common_path(booley_dir, booley_dir_parts.JOB_LOGS) / session_id
    return booley_dir_parts.JOB_LOGS.under(booley_dir) / session_id


def _maybe_configure_job_logs_dir() -> None:
    """In the Sandbox, point ``BOOLEY_LOGS_DIR`` at the Main Booley Directory.

    Without this, transcripts from MCP-driven endpoint
    calls land in an OS tempdir (see ``_endpoint_dispatch.resolve_transcript_dir``), which
    disappears on container exit. An explicitly configured ``BOOLEY_LOGS_DIR``
    takes precedence over this default.

    Logs accumulate at ``<Main Booley Directory>/common/job_logs/<session-id>/``
    (gitignored — see the template emitted by ``booley init``), whichever
    checkout the server runs in, so the Dashboard and handle pruning, which
    read the Main Booley Directory, see this session's Job records.
    """
    if os.environ.get("BOOLEY_LOGS_DIR"):
        return
    logs_dir = _job_logs_dir(create=True)
    if logs_dir is None:
        return
    logs_dir.mkdir(parents=True, exist_ok=True)
    os.environ["BOOLEY_LOGS_DIR"] = str(logs_dir)
    logger.info("MCP server logs: BOOLEY_LOGS_DIR=%s (session %s)", logs_dir, logs_dir.name)


def _load_agent_settings_from_toml() -> None:
    """Honor ``[agent]``/``[sandbox]``/``[models]`` from the project's booley.toml.

    Loading configuration here makes the server honor booley.toml consistently
    with ``booley doctor``. (Specialist endpoint
    subprocesses resolve the provider independently — ``get_backend_config()``
    reads ``BOOLEY_DIR/booley.toml`` when the env hand-off is absent —
    so they no longer silently fall back to a default provider either.)

    ``BOOLEY_DIR`` names the Booley Directory itself when set, so it is passed
    through as-is; the Project Root is its parent (else CWD). A missing/unparseable booley.toml is handled inside
    ``load_agent_settings`` (defaults preserved); the broad guard only covers
    import-time surprises so a config hiccup never blocks server startup.
    """
    try:
        from booley.config.settings import load_agent_settings

        booley_dir = os.environ.get("BOOLEY_DIR", "")
        project_root = Path(booley_dir).parent if booley_dir else Path.cwd()
        load_agent_settings(project_root, booley_dir=Path(booley_dir) if booley_dir else None)
    except Exception:
        logger.debug("Failed to load agent settings from booley.toml", exc_info=True)


async def _main() -> None:
    _maybe_configure_job_logs_dir()
    _load_agent_settings_from_toml()
    lifetime = _McpLifetime.from_env()
    server, _ = _build_server(lifetime)
    handle_pruning.prune_at_start()
    async with stdio_server() as (read_stream, write_stream):
        run_task = asyncio.create_task(
            server.run(read_stream, write_stream, server.create_initialization_options())
        )
        watchdog_task = asyncio.create_task(lifetime.wait_until_stale())
        done, pending = await asyncio.wait(
            {run_task, watchdog_task}, return_when=asyncio.FIRST_COMPLETED
        )
        if run_task in done:
            watchdog_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await watchdog_task
            await run_task
            return

        reason = watchdog_task.result()
        logger.info("Interactive MCP server exiting: %s", reason)
        run_task.cancel()
        for task in pending:
            task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await run_task


def _run_http(port: int) -> None:
    """Serve the MCP tools over protected streamable HTTP on loopback.

    The Sandbox transport (ADR 0023): started by the devcontainer's
    ``postStartCommand`` (via ``incontainer_register.ensure_http_server``), so
    a container stop→start transparently brings the endpoint back — the agent
    apps hold only a URL, not a child process.
    """
    _maybe_configure_job_logs_dir()
    _load_agent_settings_from_toml()
    lifetime = _McpLifetime.from_env(self_exit=False)
    server, catalog = _build_server(
        lifetime,
        server_identity=job_ownership.http_server_identity(
            _protocol_handlers.interactive_session_id(), port
        ),
    )
    handle_pruning.prune_at_start()
    app = _streamable_http_app(server, catalog)
    try:
        sock = loopback_http.listen(_HTTP_HOST, port)
    except loopback_http.PortUnavailableError as exc:
        print(f"ERROR: {exc}; choose another port with --port or {HTTP_PORT_ENV}", file=sys.stderr)
        raise SystemExit(2) from None
    logger.info("Interactive MCP server (HTTP) on %s:%d", _HTTP_HOST, sock.getsockname()[1])
    loopback_http.serve(app, sock)


def _identity_route(security: Any) -> Any:
    """A read-only route naming this server as Booley's, under the host and origin checks of ``/mcp``.

    It never touches the session manager, so it opens no MCP session.
    """
    from mcp.server.transport_security import TransportSecurityMiddleware
    from starlette.requests import Request
    from starlette.responses import JSONResponse, Response
    from starlette.routing import Route

    middleware = TransportSecurityMiddleware(security)

    async def identity(request: Request) -> Response:
        refusal = await middleware.validate_request(request, False)
        return refusal or JSONResponse(http_identity())

    return Route(HTTP_IDENTITY_PATH, identity, methods=["GET"])


def _catalog_route(security: Any, catalog: Callable[[], dict[str, Any]]) -> Any:
    """A read-only route giving Doctor this server's catalog payload, under ``/mcp``'s checks.

    Like the identity route it opens no MCP session, and the payload's log checks create nothing.
    """
    from mcp.server.transport_security import TransportSecurityMiddleware
    from starlette.requests import Request
    from starlette.responses import JSONResponse, Response
    from starlette.routing import Route

    middleware = TransportSecurityMiddleware(security)

    async def catalog_reply(request: Request) -> Response:
        refusal = await middleware.validate_request(request, False)
        return refusal or JSONResponse(catalog())

    return Route(HTTP_CATALOG_PATH, catalog_reply, methods=["GET"])


def _streamable_http_app(server: Server, catalog: Callable[[], dict[str, Any]]):
    """Build Booley's JSON-response HTTP adapter with loopback-only headers."""
    from mcp.server.transport_security import TransportSecuritySettings

    security = TransportSecuritySettings(
        allowed_hosts=["127.0.0.1", "127.0.0.1:*", "localhost", "localhost:*"],
        allowed_origins=["http://127.0.0.1:*", "http://localhost:*"],
    )
    return server.streamable_http_app(
        streamable_http_path=HTTP_ENDPOINT_PATH,
        json_response=True,
        max_request_body_size=4 * 1024 * 1024,
        transport_security=security,
        host=_HTTP_HOST,
        custom_starlette_routes=[_identity_route(security), _catalog_route(security, catalog)],
    )


def main() -> None:
    import argparse

    from booley.mcp.endpoint_config import EndpointConfigError

    # Runtime-location guard (ADR 0028): the Booley MCP server serves the Session
    # Runtime's MCP-tool stack — it has no meaning host-side.
    location_error = runtime_context.container_only_error("booley-mcp")
    if location_error is not None:
        print(location_error, file=sys.stderr)
        raise SystemExit(2)

    # Codex REPLACES the MCP child env per config.toml [env] (see
    # runtime.mcp_config), so a config that doesn't forward the proxy vars
    # leaves this server — and every endpoint subprocess under it — with no
    # egress path. Self-heal here so the whole endpoint subprocess tree inherits it.
    try:
        if runtime_context.ensure_proxy_env():
            logger.debug("proxy env was absent in-container — defaulted to booley-proxy")
    except runtime_context.EgressModeError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc

    # Reclaim scratch (agent homes, Specialist workspaces) left by killed runs.
    sweep_stale_scratch()

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--transport",
        choices=("stdio", "http"),
        default=os.environ.get("BOOLEY_MCP_TRANSPORT", "stdio"),
        help="stdio: client-spawned child; http: standalone loopback server inside the Sandbox",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help=f"HTTP port (default: ${HTTP_PORT_ENV} or {DEFAULT_HTTP_PORT})",
    )
    args = parser.parse_args()
    try:
        _bootstrap.validate_features()
        if args.transport == "http":
            _run_http(args.port if args.port is not None else http_port())
        else:
            asyncio.run(_main())
    except (EndpointConfigError, FeatureConfigError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        raise SystemExit(2) from None


if __name__ == "__main__":
    main()
