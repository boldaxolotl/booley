"""Host-shell quoting and steps for commands Booley prints for the user to paste."""

from __future__ import annotations

import os
import shlex

__all__ = ["quote_arg", "writable_first"]


def quote_arg(arg: str) -> str:
    """Quote one argument for the host shell: POSIX ``shlex.quote``, PowerShell on Windows."""
    if os.name == "nt":
        return "'" + arg.replace("'", "''") + "'"
    return shlex.quote(arg)


def writable_first(target: str) -> str:
    """The `chmod` to run before removing worktree *target* on POSIX, or "" on Windows.

    A build a Simulation Record kept is read-only, its folders too on POSIX
    (``build_session._seal_generation``), so ``git worktree remove`` stops there with
    "Permission denied". *target* is already quoted, or a placeholder.
    """
    if os.name == "nt":
        return ""
    return (
        f"`chmod -R u+w {target}` (if it holds a read-only build a Simulation Record kept), then "
    )
