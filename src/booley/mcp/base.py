"""MCP tool base class shared by Booley Flows and Specialists.

Exit code contract:
  0 — success (criterion met)
  1 — failure (criterion not met, but endpoint ran correctly)
  2 — error (endpoint itself failed, infrastructure problem)

Every MCP tool:
  - Parses CLI args via argparse
  - Writes a structured JSON report to the stage log directory

Extensions import from the defining modules; the package ``__init__`` files do
not re-export the bases:

  ``booley.flows.base``             ``BooleyFlow``
  ``booley.specialists.specialist`` ``Specialist``
  ``booley.mcp.base``               ``McpTool``, ``McpToolResult``, ``EXIT_ERROR``,
                                    ``EXIT_FAILURE``
"""

from __future__ import annotations

from booley.flows.endpoint_context import EndpointContext
from booley.runtime.endpoint_execution import (
    EXIT_ERROR,
    EXIT_FAILURE,
    EXIT_SUCCESS,
    EndpointOutcome,
)

__all__ = ["EXIT_ERROR", "EXIT_FAILURE", "EXIT_SUCCESS", "McpTool", "McpToolResult"]

# Source-compatible result name for Project-local endpoint extensions.
McpToolResult = EndpointOutcome


class McpTool(EndpointContext):
    """Legacy MCP endpoint extension; execution services are transport independent.

    A direct subclass implements ``_add_args`` and ``_run``; prefer
    ``BooleyFlow`` for a deterministic subprocess. Declare literal ``name`` and
    ``description`` class attributes, and ``code_modifying = True`` if the
    endpoint edits sources: the base then sets ``lines_added`` and
    ``lines_removed`` on the returned ``McpToolResult``, counted from the
    commits the run made. Temporary: Booley does not yet persist or show these
    counts (#8122).
    ``target_required`` defaults to ``False`` here and on ``Specialist``
    (``BooleyFlow`` sets it).

    Every endpoint inherits ``-C``/``--project`` on the human CLI (MCP and the
    internal parser use ``work_dir``), ``--report-dir`` (where ``report.json``
    lands), and, unless ``accepts_target`` is ``False``, ``--target``: repeat it
    or pass a comma-separated list; ``self.args.target`` is one comma-separated
    string, ``""`` when omitted. The MCP schema is generated from the argparse
    parser; a built-in Specialist's comes from its Pydantic input model instead
    (``booley.mcp.input_models``). An ``mcp_schema()`` override must keep
    ``work_dir``, or the endpoint is unusable from a linked worktree.
    ``wait_seconds`` is reserved: the server adds and strips it on
    memory-admitted endpoints.

    An option the endpoint defines under the same spelling as a
    shared one keeps the endpoint's meaning.
    """
