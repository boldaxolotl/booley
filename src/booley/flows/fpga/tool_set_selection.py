"""Pick the FpgaToolSet a Target's ``flow_options.tool`` names."""

from __future__ import annotations

from booley.config.feature_flags import feature_enabled, readable_features
from booley.fusesoc import core_discovery
from booley.targets.domain import TargetHandle

from .backends.nextpnr.tool_set import NEXTPNR
from .backends.vivado.tool_set import VIVADO
from .tool_set import FpgaToolSet

DEFAULT_TOOL_SET: FpgaToolSet = VIVADO
_TOOL_SETS: dict[str, FpgaToolSet] = {VIVADO.name: VIVADO, NEXTPNR.name: NEXTPNR}
_FLAGS = {NEXTPNR.name: "fpga-nextpnr"}  # tool sets behind a Feature Flag


def _available(features: frozenset[str]) -> list[str]:
    """The ``tool`` values a Project enabling *features* may write."""
    return [
        name
        for name in _TOOL_SETS
        if name not in _FLAGS or feature_enabled(_FLAGS[name], features)
    ]


def is_supported(tool: object, features: frozenset[str]) -> bool:
    """Whether :func:`select_tool_set` accepts *tool*; a missing one is the default."""
    return tool is None or tool == "" or (isinstance(tool, str) and tool in _available(features))


def same_tool_set(tool: str | None, other: str | None) -> bool:
    """Whether two written ``flow_options.tool`` values name one tool set."""
    return (tool or DEFAULT_TOOL_SET.name) == (other or DEFAULT_TOOL_SET.name)


def select_tool_set(tool: str | None, features: frozenset[str], *, target: str) -> FpgaToolSet:
    """Return the tool set of a Target's written ``flow_options.tool``."""
    if not is_supported(tool, features):
        raise ValueError(
            f"fpga: Target {target!r} flow_options.tool {tool!r} is not supported; "
            f"accepted values: {', '.join(_available(features))}"
        )
    return _TOOL_SETS[tool] if tool else DEFAULT_TOOL_SET


def target_tool_set(handle: TargetHandle) -> FpgaToolSet | None:
    """The tool set *handle* builds with; None for a ``tool`` the Flow would refuse."""
    tool, features = handle.flow_options_tool, readable_features(handle.project_root)
    if not is_supported(tool, features):
        return None
    return select_tool_set(tool, features, target=handle.selector)


def inspection_setup_options(handle: TargetHandle) -> dict[str, str]:
    """The ``flow_options`` a FuseSoC setup outside the Flow must add to what the Target writes.

    Empty for a ``tool`` the Flow would refuse. The Flow's own setup also replaces a written
    option, but an inspection shows the Target as written.
    """
    tool_set = target_tool_set(handle)
    options = tool_set.setup_options(handle) if tool_set else {}
    if not options:
        return {}
    core = core_discovery.read_core(handle.core_file)
    written = core_discovery.core_target_flow_options(core, handle.name)
    return {name: value for name, value in options.items() if not written.get(name)}
