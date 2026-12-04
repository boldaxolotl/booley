"""``PreToolUse`` hook: block T3 Code calls the Sandbox does not allow (#5511, #5927).

It blocks the tools the Sandbox turns off and a worktree start from the remote, whose fetch
default egress refuses. The Sandbox Image installs this file, with ``t3code-denied-tools.txt``
beside it, in ``/usr/local/libexec/booley``. Codex's managed requirements run it for T3 Code
tool calls, Claude's managed settings for the tools that can start a worktree. The clients
block a call on exit 2 with a reason on stderr; any other failure lets the call proceed. A
call this hook cannot check is therefore blocked the same way.

Standard library only: the client waits for it before the call.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

DENIED_TOOLS = Path(__file__).with_name("t3code-denied-tools.txt")
# Claude names the server ``t3-code``. Codex shows hooks the servers ``t3-code`` and
# ``t3-code-direct`` with ``-`` turned into ``_``. It appends ``_<12 hex>`` to a server name
# when a second server's name turns into the same, and to a tool name when another server's
# tool spells the same server and tool joined.
T3CODE_TOOL = re.compile(
    r"mcp__(?:t3-code|t3_code(?:_direct)?(?:_[0-9a-f]{12})?)__(?P<tool>.+?)(?:_[0-9a-f]{12})?"
)
# The tools that can start a worktree from the remote, and the argument object that holds
# ``startFromOrigin``: a nested one, or ``None`` for the arguments themselves.
REMOTE_START_TOOLS: dict[str, str | None] = {
    "t3_thread_launch": "workspaceStrategy",
    "t3_worktree_handoff": None,
}
REMOTE_START_REFUSAL = (
    "The Booley Sandbox starts worktrees from the local base: "
    "repeat this call without startFromOrigin."
)


def _object(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise TypeError("the tool's arguments are not an object")
    return value


def _starts_from_remote(tool: str, tool_input: object) -> bool:
    """Whether *tool*'s arguments ask for anything but a local start."""
    arguments = _object(tool_input)
    key = REMOTE_START_TOOLS[tool]
    if key is not None:
        if key not in arguments:
            return False
        arguments = _object(arguments[key])
    # Anything but ``false``, so that T3 Code's coercion of other values does not matter.
    return arguments.get("startFromOrigin", False) is not False


def denial(tool_name: str, tool_input: object, denied: frozenset[str]) -> str | None:
    """Return why the call is blocked, or ``None`` when it may run."""
    match = T3CODE_TOOL.fullmatch(tool_name)
    if match is None:
        return None
    tool = match["tool"]
    if tool in denied:
        return f"The Booley Sandbox turns off the T3 Code tool {tool}."
    if tool in REMOTE_START_TOOLS and _starts_from_remote(tool, tool_input):
        return REMOTE_START_REFUSAL
    return None


def main() -> int:
    """Hook entry point: read the event from stdin; exit 2 blocks the call."""
    try:
        event = json.loads(sys.stdin.buffer.read())
        tool_name = event["tool_name"]
        denied = frozenset(DENIED_TOOLS.read_text(encoding="utf-8").split())
        reason = denial(tool_name, event.get("tool_input"), denied)
    except (OSError, ValueError, KeyError, TypeError, RecursionError) as exc:
        reason = f"The Booley Sandbox could not check this T3 Code tool call: {exc}"
    if reason is None:
        return 0
    print(reason, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
