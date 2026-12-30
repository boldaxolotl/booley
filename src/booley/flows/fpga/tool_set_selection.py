"""Pick the FpgaToolSet a Target's ``flow_options.tool`` names."""

from __future__ import annotations

from .backends.vivado.tool_set import VIVADO
from .tool_set import FpgaToolSet

DEFAULT_TOOL_SET: FpgaToolSet = VIVADO
_TOOL_SETS: dict[str, FpgaToolSet] = {VIVADO.name: VIVADO}


def is_supported(tool: object) -> bool:
    """Whether :func:`select_tool_set` accepts *tool*; a missing one is the default."""
    return tool is None or tool == "" or (isinstance(tool, str) and tool in _TOOL_SETS)


def select_tool_set(tool: str | None, *, target: str) -> FpgaToolSet:
    """Return the tool set of a Target's written ``flow_options.tool``."""
    if not is_supported(tool):
        raise ValueError(
            f"fpga: Target {target!r} flow_options.tool {tool!r} is not supported; "
            f"accepted values: {', '.join(_TOOL_SETS)}"
        )
    return _TOOL_SETS[tool] if tool else DEFAULT_TOOL_SET
