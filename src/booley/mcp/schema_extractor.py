"""Extract JSON schemas from argparse parsers for MCP tool registration.

Runs inside the MCP server (Docker runtime) where full imports are safe.
The existing registry uses AST-only parsing (no imports) for host-side
prompt building — this module is separate and complementary.
"""

from __future__ import annotations

import argparse
import logging
from pathlib import Path
from typing import Any

from booley.core.boundary import parse_positive_int_arg

logger = logging.getLogger(__name__)

# Args injected by McpTool._add_common_args() and Specialist._add_args() —
# infrastructure-only, not agent-facing.
_FILTERED_DESTS = frozenset(
    {
        "report_dir",  # McpTool._add_common_args()
        "instruction",  # Specialist._add_args()
        "transcript_dir",
        "timeout",  # Project endpoint legacy infrastructure
        "help",  # standard argparse
    }
)

# Specialist controls stay private through both parser and custom-schema routes.
SPECIALIST_CLI_ONLY_DESTS = frozenset({"timeout", "timeout_ms", "report_dir", "transcript_dir"})

# Agent-facing schema for the shared --work-dir arg. Curated rather than
# extracted: the argparse default is Path.cwd() evaluated at server import —
# a non-JSON-serializable Path baked to whatever directory the server started
# in — and the CLI help text lacks the worktree guidance agents need. Omitting
# the property runs the endpoint on the server cwd for a caller outside a linked
# worktree and is refused for one inside (`_endpoint_dispatch.unroutable_endpoint_error`).
WORK_DIR_PROPERTY: dict[str, Any] = {
    "type": "string",
    "description": (
        "Run the endpoint against this checkout instead of the session "
        "workspace. Must be the root of a linked git worktree of the "
        "workspace repo, such as a T3 Code thread's worktree. "
        "Omit to use the current workspace."
    ),
}

DEFAULT_JOB_INLINE_WAIT_SECONDS = 240.0
WAIT_SECONDS_MAX = 270
JOB_WAIT_SECONDS_PROPERTY: dict[str, Any] = {
    "type": "number",
    "minimum": 0,
    "maximum": WAIT_SECONDS_MAX,
    "description": (
        "Inline wait: block up to this many seconds for the Job to finish "
        f"before returning a run_id handoff (0-{WAIT_SECONDS_MAX}; longer would "
        "die at the HTTP layer's ~300s cap). 0 returns the run_id immediately. "
        "Omit to use the server default inline wait "
        f"(BOOLEY_MCP_JOB_INLINE_WAIT_SECONDS, {DEFAULT_JOB_INLINE_WAIT_SECONDS:g}s). "
        f"Calls you make back to back share one wait ({DEFAULT_JOB_INLINE_WAIT_SECONDS:g}s "
        "by default), so a later call can hand back its run_id at once: start several "
        "Targets in one call (comma-separated 'target'), and wait on several Jobs with "
        "one booley_poll without a run_id."
    ),
}

# object: a schema property's values are arbitrary JSON; the checker needs a common value type.
_Prop = dict[str, object]


def _argparse_type_to_schema(action: argparse.Action) -> dict[str, Any]:
    """Map a single argparse action to a JSON schema property."""
    if isinstance(action, argparse._StoreTrueAction):
        return {"type": "boolean", "default": False}
    if isinstance(action, argparse._StoreFalseAction):
        return {"type": "boolean", "default": True}
    if isinstance(action, argparse._AppendAction):
        item: dict[str, Any] = {"type": "string"}
        if isinstance(action.nargs, int) and action.nargs > 1:
            item = {
                "type": "array",
                "items": item,
                "minItems": action.nargs,
                "maxItems": action.nargs,
            }
        return {"type": "array", "items": item}

    # nargs produces arrays
    if action.nargs in ("+", "*", argparse.REMAINDER):
        item_type = _map_type_func(action.type)
        return {"type": "array", "items": {"type": item_type}}

    # choices → enum
    if action.choices is not None:
        return {"type": "string", "enum": [str(c) for c in action.choices]}

    # Scalar type mapping
    return {"type": _map_type_func(action.type)}


def _map_type_func(type_func: Any) -> str:
    """Map an argparse type= callable to a JSON schema type string."""
    if type_func is None:
        return "string"
    if type_func in (int, parse_positive_int_arg):
        return "integer"
    if type_func is float:
        return "number"
    if type_func is str:
        return "string"
    if type_func is Path:
        return "string"
    # Fallback for unrecognized callables
    return "string"


def _boolean_pairs(
    parser: argparse.ArgumentParser,
) -> dict[str, tuple[argparse.Action, argparse.Action]]:
    """Map each ``dest`` to its (``--x`` store_true, ``--no-x`` store_false) options.

    Only optional flags count, and only a ``dest`` with exactly one of each kind
    is a pair; every other boolean stays an independent single flag.
    """
    positives: dict[str, list[argparse.Action]] = {}
    negatives: dict[str, list[argparse.Action]] = {}
    for action in parser._actions:
        if not action.option_strings:
            continue
        if isinstance(action, argparse._StoreTrueAction):
            positives.setdefault(action.dest, []).append(action)
        elif isinstance(action, argparse._StoreFalseAction):
            negatives.setdefault(action.dest, []).append(action)
    return {
        dest: (positive[0], negatives[dest][0])
        for dest, positive in positives.items()
        if len(positive) == 1 and len(negatives.get(dest, [])) == 1
    }


def negative_flags(parser: argparse.ArgumentParser) -> dict[str, str]:
    """Return ``dest`` -> ``--no-x`` option string for each paired boolean option.

    MCP sends ``false`` for these as the negative flag, so a per-call value can
    override a Target default instead of being dropped.
    """
    return {
        dest: negative.option_strings[0] for dest, (_, negative) in _boolean_pairs(parser).items()
    }


def extract_schema(parser: argparse.ArgumentParser) -> dict[str, Any]:
    """Extract a JSON schema from an argparse ArgumentParser.

    Returns:
        ``{"type": "object", "properties": {...}, "required": [...]}``
    """
    actions = list(parser._actions)
    action_dests = {action.dest for action in actions}
    is_specialist = {"instruction", "transcript_dir", "timeout_ms"} <= action_dests
    pairs = _boolean_pairs(parser)
    negative_actions = {id(negative) for _, negative in pairs.values()}
    properties: dict[str, Any] = {}
    required: list[str] = []

    for action in actions:
        if isinstance(action, argparse._SubParsersAction):
            continue
        # A paired option is one tri-state property, described by its positive
        # side and without a default: omission leaves the choice to the Target.
        if id(action) in negative_actions:
            continue

        dest = action.dest
        if dest in _FILTERED_DESTS or (is_specialist and dest in SPECIALIST_CLI_ONLY_DESTS):
            continue

        if dest == "work_dir":
            # Curated schema (see WORK_DIR_PROPERTY) — the extracted default
            # would leak the server's import-time cwd as a Path object.
            properties[dest] = dict(WORK_DIR_PROPERTY)
            continue

        # CLI repetition is normalized back to the public comma-separated
        # scalar before any endpoint consumes it.
        prop: _Prop = {"type": "string"} if dest == "target" else _argparse_type_to_schema(action)
        if action.type is parse_positive_int_arg:
            prop["minimum"] = 1

        # Add description from help text
        if action.help and action.help != argparse.SUPPRESS:
            # Plain text only: help may carry a separate CLI wording.
            prop["description"] = str(action.help)

        # Add default if present and not None/SUPPRESS
        if (
            action.default is not None
            and action.default is not argparse.SUPPRESS
            and "default" not in prop  # don't override store_true/false defaults
        ):
            prop["default"] = action.default
        if dest in pairs:
            prop.pop("default", None)

        properties[dest] = prop

        # Required: no default and not optional (positional args)
        if action.required or (not action.option_strings and action.default is None):
            required.append(dest)

    schema: dict[str, Any] = {"type": "object", "properties": properties}
    if is_specialist:
        schema["additionalProperties"] = False
    if required:
        schema["required"] = required
    return schema
