"""Child process of one built-in MCP call: ``python -m booley.mcp.builtin_call``.

The argv is the server's own protocol, read by position:
``<name> --mcp-input <json> [--transcript-dir <dir>]``. The JSON is the call's
input, which is validated against the endpoint's input model and handed to the
endpoint without passing through its command-line parser.
"""

from __future__ import annotations

import importlib
import json
import sys
from pathlib import Path
from typing import Any

from booley.core.boundary import require_dict
from booley.flows import builtin_cli, endpoint_cli
from booley.flows.base import BuiltinFlow
from booley.mcp.registry import BUILTIN_ENDPOINTS, builtin_input_model
from booley.runtime.job_records import MCP_INPUT_OPTION


def _builtin_endpoint(name: str) -> tuple[type, Any]:
    """The class and input model of the built-in endpoint *name*."""
    entry = next(entry for entry in BUILTIN_ENDPOINTS if entry.name == name)
    module = importlib.import_module(entry.module_name)
    endpoint_class = next(
        candidate
        for candidate in vars(module).values()
        if isinstance(candidate, type)
        and getattr(candidate, "name", None) == name
        and builtin_input_model(candidate)
    )
    return endpoint_class, builtin_input_model(endpoint_class)


def prepare_call(argv: list[str]) -> tuple[Any, Any]:
    """Return the endpoint *argv* names and the request its input builds.

    A Flow gets its typed request, a Specialist the namespace its parser would
    have produced. The server validated the same input, so an error here is a
    protocol misuse and is not caught.
    """
    name, option, text, *rest = argv
    transcript_dir = None
    if rest:
        flag, transcript_dir = rest
        assert flag == "--transcript-dir", argv
    assert option == MCP_INPUT_OPTION, argv
    endpoint_class, model = _builtin_endpoint(name)
    values = require_dict(json.loads(text), field=MCP_INPUT_OPTION)
    work_dir = values.pop("work_dir", None)
    validated = model.model_validate(values).model_dump()
    endpoint = endpoint_class()
    if isinstance(endpoint, BuiltinFlow):
        return endpoint, builtin_cli.request_from_input(endpoint.request_type, validated, work_dir)
    return endpoint, endpoint.transport_arguments(
        validated,
        work_dir=work_dir,
        transcript_dir=None if transcript_dir is None else Path(transcript_dir),
    )


def main(argv: list[str]) -> int:
    """Run one built-in call and return its process exit code."""
    endpoint, request = prepare_call(argv)
    endpoint_cli.configure_cli_logging(endpoint)
    if isinstance(endpoint, BuiltinFlow):
        return builtin_cli.execute_request(endpoint, request, argv).exit_code
    return endpoint_cli.execute_arguments(endpoint, request, argv).exit_code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
