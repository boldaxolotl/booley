"""``booley flow`` and ``booley specialist``: select an endpoint and dispatch it."""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from booley.core import booley_dir_parts
from booley.core.booley_dir import BOOLEY_DIR_NAME, BooleyPaths
from booley.harness.cli_interrupt import CancelledRun
from booley.harness.terminal_status import section_header
from booley.presentation.terminal_table import render_table, width_budget
from booley.runtime import runtime_context

if TYPE_CHECKING:
    # Type-only: keep the MCP tool registry (and endpoint packages it leads to) out
    # of the import path of every `booley` invocation.
    from booley.mcp.registry import McpToolInfo


def _refuse_disabled_override_flow(endpoint: object, project_root: Path) -> int | None:
    """Refuse a disabled Custom Flow whose entrypoint bypasses the shared lifecycle."""
    from booley.config.flow_enablement import FlowConfigError, flow_enabled
    from booley.core.booley_layout import BooleyLayoutError
    from booley.flows.base import BooleyFlow

    if not isinstance(endpoint, BooleyFlow):
        return None
    try:
        enabled = flow_enabled(endpoint.name, project_root)
    except (FlowConfigError, BooleyLayoutError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    if not enabled:
        print(endpoint._disabled_outcome().report_text, file=sys.stderr)
        return 2
    return None


def _invoke_endpoint(endpoint, argv, args, project_root: Path, **kwargs) -> int:
    from booley.flows.cli_selection import CliInvocation
    from booley.harness.endpoint_help import supports_shared_cli

    selected = getattr(args, "_cli_endpoint_project", None)
    supported = supports_shared_cli(endpoint)
    # A tail selector stays in argv, so an override would receive it raw.
    if (selected is not None or getattr(args, "_cli_tail_selection", False)) and not supported:
        print(
            "ERROR: endpoint overrides the shared CLI entrypoint; implement the common parser "
            "to support --project selection.",
            file=sys.stderr,
        )
        return 2
    if not supported:
        refusal = _refuse_disabled_override_flow(endpoint, project_root)
        if refusal is not None:
            return refusal
    endpoint._cli_invocation = CliInvocation(project=selected)
    return endpoint.main(argv, **kwargs)


def _discover_project_mcp_tools(project_root: Path) -> list[McpToolInfo]:
    """All MCP endpoints visible to the diagnostic CLI commands.

    Discovery is deliberately unfiltered so the diagnostic commands work while
    a project is being configured.
    """
    from booley.mcp.registry import discover_mcp_tools

    return discover_mcp_tools(
        project_mcp_tools_dir=booley_dir_parts.MCP_TOOLS.under(
            Path(os.path.normpath(project_root.absolute())) / BOOLEY_DIR_NAME
        )
    )


def load_mcp_tool_class(info: McpToolInfo) -> type | None:
    """Import the module behind a discovered endpoint.

    Built-in paths include their canonical package. Project-defined endpoints
    are absolute files below ``.booley/config/mcp_tools``.
    """
    import importlib
    import importlib.util

    from booley.flows.base import BooleyFlow, BuiltinFlow
    from booley.mcp.base import McpTool

    path = Path(info.path)
    if path.is_absolute():
        spec = importlib.util.spec_from_file_location(f"booley_custom_tools.{path.stem}", path)
        if spec is None or spec.loader is None:
            return None
        module = importlib.util.module_from_spec(spec)
        sys.modules[module.__name__] = module
        spec.loader.exec_module(module)
    else:
        package = path.parent.as_posix().replace("/", ".")
        module = importlib.import_module(f"booley.{package}.{path.stem}")

    for obj in vars(module).values():
        if (
            isinstance(obj, type)
            and issubclass(obj, (McpTool, BooleyFlow, BuiltinFlow))
            and obj is not McpTool
            and getattr(obj, "name", "") == info.name
        ):
            return obj
    return None


def _flow_listing(flows: list[McpToolInfo]) -> str:
    """Render available Flows for the CLI."""
    from booley.mcp.registry import flow_blurb
    from booley.presentation import colors

    if not flows:
        return "  (none discovered)"
    rows = [
        [colors.accent(flow.name), flow_blurb(flow.description)]
        for flow in sorted(flows, key=lambda item: item.name)
    ]
    return "\n".join(render_table(["Name", "Description"], rows, width=width_budget()))


def retired_specialist_hint(raw_name: object) -> str | None:
    """Return the replacement Flow hint for a statically retired Specialist name."""
    from booley.targets.flow_names import RETIRED_SPECIALIST_TO_FLOW

    if isinstance(raw_name, str) and (flow := RETIRED_SPECIALIST_TO_FLOW.get(raw_name)):
        return f"Use booley flow {flow}."
    return None


def _select_endpoint(
    args,
    endpoints: list[McpToolInfo],
    kind: str,
    *,
    help_requested: bool,
    enforce_location: Callable[[str], None],
) -> McpToolInfo | int:
    """List or select a registered endpoint, with wrong-command guidance."""
    from booley.presentation import colors

    choices = [item for item in endpoints if item.kind == kind]
    heading = "Flows" if kind == "flow" else "Specialists"
    raw_name = getattr(args, "endpoint_name", None)
    if raw_name is None:
        print(f"{section_header(f'Available {heading}')}\n{_flow_listing(choices)}")
        return 0
    info = next((item for item in choices if item.name == raw_name), None)
    if info is not None:
        return info
    if help_requested:
        enforce_location(args.command)
    other = next((item for item in endpoints if item.name == raw_name), None)
    suggestion = f" Use booley {other.kind} {other.name}." if other is not None else ""
    if other is None and (hint := retired_specialist_hint(raw_name)):
        suggestion = f" {hint}"
    # Colour follows stdout, so the stderr listing is printed plain.
    listing = colors.strip_ansi(f"Available {heading}\n{_flow_listing(choices)}")
    print(
        f"ERROR: {raw_name!r} is not a {kind} for booley {kind}.{suggestion}\n\n{listing}",
        file=sys.stderr,
    )
    return 2


def _endpoint_argv(args: argparse.Namespace) -> list[str]:
    argv = list(getattr(args, "endpoint_args", []) or [])
    return argv[1:] if argv and argv[0] == "--" else argv


def _dispatch_endpoint(
    args,
    info: McpToolInfo,
    project_root: Path,
    *,
    help_requested: bool,
    enforce_location: Callable[[str], None],
) -> int:
    """Dispatch a Flow or Specialist through its execution adapter.

    A shell run is a Standalone Job: it gets a Job record and a ``job.log`` copy of its output.
    """
    from booley.harness.standalone_job import StandaloneJob, checkout_report_root

    try:
        endpoint_cls = load_mcp_tool_class(info)
    except Exception as exc:  # noqa: BLE001 — report failures at the Project plugin boundary
        print(
            f"ERROR: could not load endpoint {info.name!r} from {info.path}: {exc}",
            file=sys.stderr,
        )
        return 2
    if endpoint_cls is None:
        print(f"ERROR: could not load endpoint {info.name!r} from {info.path}.", file=sys.stderr)
        return 2
    argv = _endpoint_argv(args)
    # Prepared before the endpoint exists: it reads BOOLEY_RUN_ID as its invocation identity.
    job = StandaloneJob.prepare(
        project_root,
        info.name,
        ["booley", args.command, info.name, *argv],
        report_root=checkout_report_root(project_root),
    )
    try:
        endpoint = endpoint_cls()
        if help_requested:
            from booley.harness.endpoint_help import supports_shared_cli, try_render_help

            if supports_shared_cli(endpoint):
                selected = getattr(args, "_cli_endpoint_project", None)
                try_render_help(endpoint, argv, selected)
            elif not runtime_context.inside_session_runtime():
                print(
                    "ERROR: host help requires the shared CLI; inspect this custom command inside the Sandbox.",
                    file=sys.stderr,
                )
                return 2
            # A custom endpoint prints its own help: not a run.
            elif job is not None:
                job.discard()
                job = None
            enforce_location(args.command)
            runtime_context.ensure_proxy_env()
        if job is None:
            return _invoke_endpoint(endpoint, argv, args, project_root)
        try:
            return job.run(lambda: _invoke_endpoint(endpoint, argv, args, project_root))
        except KeyboardInterrupt:
            # The Job runner records a started run as cancelled with exit 130 (when it can).
            print("interrupted; run cancelled", file=sys.stderr)
            raise CancelledRun from None
    finally:
        if job is not None:
            job.discard()


def run_flow(
    args: argparse.Namespace,
    project_root: Path,
    *,
    help_requested: bool,
    enforce_location: Callable[[str], None],
) -> int:
    """Run a deterministic Flow through its existing entry point."""
    info = _select_endpoint(
        args,
        _discover_project_mcp_tools(project_root),
        "flow",
        help_requested=help_requested,
        enforce_location=enforce_location,
    )
    if isinstance(info, int):
        return info
    return _dispatch_endpoint(
        args, info, project_root, help_requested=help_requested, enforce_location=enforce_location
    )


def run_specialist(
    args: argparse.Namespace,
    project_root: Path,
    *,
    help_requested: bool,
    enforce_location: Callable[[str], None],
) -> int:
    """Run a visible Specialist through its existing entry point."""
    from booley.mcp.endpoint_config import get_endpoint_config
    from booley.mcp.registry import discover_mcp_tools

    config, flows = get_endpoint_config(project_root)
    try:
        project_tools = BooleyPaths.for_checkout(project_root).path(booley_dir_parts.MCP_TOOLS)
    except FileNotFoundError:
        project_tools = None
    endpoints = discover_mcp_tools(
        project_mcp_tools_dir=project_tools, specialist_config=config, flow_config=flows
    )
    info = _select_endpoint(
        args,
        endpoints,
        "specialist",
        help_requested=help_requested,
        enforce_location=enforce_location,
    )
    if isinstance(info, int):
        return info
    return _dispatch_endpoint(
        args, info, project_root, help_requested=help_requested, enforce_location=enforce_location
    )
