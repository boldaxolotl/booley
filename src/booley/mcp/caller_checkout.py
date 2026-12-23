"""The one place that decides which checkout a call without ``work_dir`` targets.

A call that omits ``work_dir`` runs in the checkout its calling agent works in,
instead of the MCP server's cwd, when that checkout is the root of a linked
worktree of the server's repository. Every other case (main checkout, which is the
Sandbox server's cwd; unrelated directory; subdirectory; another repository;
missing, empty, unexpanded or unreadable declaration) keeps the server cwd.

A non-Codex client names its checkout in the ``X-Booley-Checkout`` request header
(Claude Code expands ``${PWD}`` into it). A Codex caller's checkout is the workspace root in the call's ``_meta``
``x-codex-turn-metadata.workspaces``, because one shared ``codex app-server``
serves every thread and its process cwd names no thread. A Codex call whose
metadata names no workspace is refused with a retry message.

The result only seeds the call's routed checkout; dispatch then
treats it exactly like an explicit ``work_dir`` argument.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from itertools import islice
from pathlib import Path
from typing import Any

from starlette.requests import Request

from booley.core.booley_dir import BOOLEY_DIR_NAME
from booley.core.boundary import as_dict
from booley.runtime.mcp_config import CHECKOUT_HEADER
from booley.runtime.worktrees import is_prepared

NO_WORKSPACE_REFUSAL = (
    "ERROR: Codex named no workspace for this call, so Booley cannot tell which checkout "
    "it is for. Retry the call, or pass `work_dir`."
)


@dataclass(frozen=True)
class CallerCheckout:
    """One call's checkout (``None`` = server cwd) and any refusal."""

    checkout: Path | None
    refusal: str | None = None


def codex_client(client_name: str, metadata: Mapping[str, Any]) -> bool:
    """Whether a call comes from Codex, which is identified by thread rather than process."""
    return "codex" in client_name.lower() or metadata.get("threadId") is not None


def _git_fact(path: Path) -> str:
    with path.open(encoding="utf-8", newline="") as handle:
        value = handle.read(16385)
    if len(value) > 16384:
        raise ValueError("Git metadata exceeds observation bound")
    return value.strip()


def git_checkout_metadata(root: Path) -> tuple[Path, Path, Path] | None:
    """Nearest enclosing checkout of *root* as ``(checkout root, git dir, common dir)``.

    ``None`` when no ``.git`` is found. A main checkout has ``git == common``; a linked
    worktree's ``git`` is a subdirectory of its ``common``.
    """
    # Observational filesystem facts avoid invoking Git on the MCP response path.
    for candidate in islice((root, *root.parents), 128):
        marker = candidate / ".git"
        if marker.is_dir():
            return candidate, marker.resolve(), marker.resolve()
        if marker.is_file():
            raw = _git_fact(marker)
            if not raw.startswith("gitdir: "):
                raise ValueError("invalid Git worktree marker")
            git = (candidate / raw.removeprefix("gitdir: ")).resolve()
            common_file = git / "commondir"
            common = (git / _git_fact(common_file)).resolve() if common_file.exists() else git
            return candidate, git, common
    return None


def git_branch(git_dir: Path) -> str:
    """The branch *git_dir*'s ``HEAD`` names; empty when detached or unreadable."""
    try:
        head = _git_fact(git_dir / "HEAD")
    except (OSError, ValueError, UnicodeError):
        return ""
    prefix = "ref: refs/heads/"
    return head.removeprefix(prefix) if head.startswith(prefix) else ""


def routable_checkout(cwd: Path, *, server_cwd: Path) -> Path | None:
    """*cwd* when it is the root of a linked worktree the server can route to, else ``None``."""
    server, caller = git_checkout_metadata(server_cwd), git_checkout_metadata(cwd)
    if server is None or caller is None:
        return None  # Not Git checkouts: nothing to match against.
    _, _, server_common = server
    caller_root, caller_git, caller_common = caller
    # A linked worktree (git dir != common dir) of the server's repository, named by
    # its own root rather than a subdirectory, and not the directory the server is in.
    routable = (
        caller_root == cwd
        and caller_git != caller_common
        and caller_common == server_common
        and cwd != server_cwd
    )
    return cwd if routable else None


def unprepared_worktree(checkout: Path | None) -> Path | None:
    """The root of the unprepared linked worktree *checkout* (``None`` = server cwd) is in.

    ``None`` for a prepared worktree, the main checkout, a directory outside the server's
    Project, and when Git metadata cannot say.
    """
    try:
        server_cwd = Path.cwd()
        server = git_checkout_metadata(server_cwd.resolve())
        target = git_checkout_metadata((checkout or server_cwd).resolve())
        if server is None or target is None:
            return None
        root, git_dir, common = target
        in_project = common == server[2] and (common.parent / BOOLEY_DIR_NAME).is_dir()
        if not in_project or git_dir == common or is_prepared(root, git_dir):
            return None
    except Exception:  # noqa: BLE001 — advice must never break the call it precedes
        return None
    return root


def codex_workspaces(metadata: Mapping[str, Any]) -> list[Path]:
    """The workspace roots a Codex call's turn metadata names (none when absent or odd)."""
    turn = as_dict(metadata.get("x-codex-turn-metadata"), default={}) or {}
    return [Path(root) for root in as_dict(turn.get("workspaces"), default={}) or {}]


def first_routable_workspace(roots: list[Path], *, server_cwd: Path) -> Path | None:
    """The first of *roots* that routes; one whose Git marker cannot be read is skipped."""
    for root in roots:
        try:
            routed = routable_checkout(root, server_cwd=server_cwd)
        except (OSError, ValueError, RuntimeError, UnicodeError):
            continue
        if routed is not None:
            return routed
    return None


def declared_header(request: Request | None, name: str) -> str | None:
    """The header *name* of *request*; ``None`` when absent, empty or an unexpanded template."""
    value = None if request is None else request.headers.get(name)
    return value if value and "${" not in value else None


def declared_checkout(request: Request | None) -> Path | None:
    """The directory the request's checkout header names, resolved; else ``None``."""
    value = declared_header(request, CHECKOUT_HEADER)
    if value is None:
        return None
    path = Path(value).resolve()
    return path if path.is_dir() else None


def caller_checkout(
    request: Request | None, *, client_name: str, metadata: Mapping[str, Any]
) -> CallerCheckout:
    """The checkout the call routes to; any failure routes nowhere."""
    try:
        server_cwd = Path.cwd().resolve()
        if codex_client(client_name, metadata):
            roots = codex_workspaces(metadata)
            if not roots:
                return CallerCheckout(None, NO_WORKSPACE_REFUSAL)
            return CallerCheckout(first_routable_workspace(roots, server_cwd=server_cwd))
        declared = declared_checkout(request)
        if declared is not None:
            return CallerCheckout(routable_checkout(declared, server_cwd=server_cwd))
    except (OSError, ValueError, RuntimeError, UnicodeError):
        pass  # An unreadable declaration keeps the server cwd.
    return CallerCheckout(None)
