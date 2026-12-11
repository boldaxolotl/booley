"""Sandbox detection and entry-point guards.

Booley workflows execute inside the per-project Sandbox.  This module
depends only on the stdlib and ``booley.core``, so it sits at the bottom of the
import graph and every entry point can detect that runtime and restore its
fixed egress proxy environment.
"""

from __future__ import annotations

import os
from enum import Enum
from pathlib import Path

from booley.core import booley_dir_parts
from booley.core.booley_dir import BOOLEY_DIR_NAME, BooleyPaths, linked_worktree_main
from booley.core.egress_modes import EGRESS_MODES
from booley.core.host_shell import quote_arg
from booley.core.sandbox_detection import (
    inside_session_runtime,
    issued_mount_points,
    mount_filesystem_type,
)
from booley.core.sandbox_detection import sandbox_doctor as _sandbox_doctor


class RuntimeLocation(Enum):
    """Where this process runs, as far as `booley init` needs to tell."""

    HOST = "host"
    HAND_WRITTEN_SANDBOX = "hand-written Sandbox"
    ISSUED_SANDBOX = "Booley-issued Sandbox"


#: Bind-mount filesystems of VM-backed hosts (Docker Desktop, Podman machine) that remap ownership.
_REMAPPING_FILESYSTEMS = frozenset(
    {"fakeowner", "fuse.grpcfuse", "osxfs", "fuse.osxfs", "virtiofs", "9p"}
)


def remaps_ownership(path: Path) -> bool | None:
    """Return whether the mount holding *path* shows ownership other than the host's.

    ``None`` when the mount table is unreadable or names no mount for *path*.
    """
    filesystem = mount_filesystem_type(path)
    return None if filesystem is None else filesystem in _REMAPPING_FILESYSTEMS


def runtime_location() -> RuntimeLocation:
    """Classify the runtime as host, hand-written Sandbox or Booley-issued Sandbox.

    Not cached, so long-lived processes see the current mounts. Only the
    host/Sandbox split reads ``BOOLEY_CONTAINER``; the issued verdict reads mounts alone.
    """
    if not inside_session_runtime():
        return RuntimeLocation.HOST
    if issued_mount_points(unreadable=True):
        return RuntimeLocation.ISSUED_SANDBOX
    return RuntimeLocation.HAND_WRITTEN_SANDBOX


def in_hand_written_sandbox() -> bool:
    """Whether this process runs in a Sandbox Booley did not create."""
    return runtime_location() is RuntimeLocation.HAND_WRITTEN_SANDBOX


def located_worktree_owner(
    checkout: Path, directories: tuple[booley_dir_parts.BooleyDirPath, ...]
) -> Path | None:
    """Return the Project whose Booley Directory holds *checkout* in one of *directories*.

    Location alone proves it, so unreadable ``/work/...`` Git pointers do not matter.
    """
    for candidate in checkout.parents:
        own = Path(os.path.normpath(candidate.absolute())) / BOOLEY_DIR_NAME
        if (
            any(checkout.parent == entry.under(own).resolve() for entry in directories)
            and BooleyPaths.for_authoritative_root(candidate).checkout_dir.is_dir()
        ):
            return candidate
    return None


def linked_worktree_owner(checkout: Path) -> Path | None:
    """Return the main checkout that owns the linked worktree *checkout*, or ``None``.

    A Sandbox-created worktree, T3 Code's included, may record container paths in its
    Git pointers; only its location then attributes it to its owner.
    """
    main = linked_worktree_main(checkout)
    if main is not None or not (checkout / ".git").is_file():
        return main
    return located_worktree_owner(
        checkout.resolve(), (booley_dir_parts.WORKTREES, booley_dir_parts.T3_WORKTREES)
    )


def booley_init_command(
    checkout: Path | None = None, *, seed: bool = False, code: bool = False
) -> str:
    """Return `booley init` (or `--seed`), naming the main checkout from a linked worktree.

    On the host, `booley init` in a linked worktree would set it up as a Project of
    its own, so there the command names the main checkout that owns *checkout*.
    Everywhere else, and without *checkout*, it is the bare command.
    ``code=True`` wraps the command in backticks for prose.
    """
    command = "booley init --seed" if seed else "booley init"
    if checkout is not None and runtime_location() is RuntimeLocation.HOST:
        main = linked_worktree_owner(checkout)
        if main is not None:
            command += f" --project {quote_arg(str(main))}"
    return f"`{command}`" if code else command


def booley_dir_init_checkout(directory: Path, checkout: Path) -> Path | None:
    """Return *checkout* when *directory* is its main checkout's Booley Directory.

    A linked worktree without a Booley Directory of its own reads the main one, so an init
    remedy for that directory takes the checkout and names main. For any other directory,
    the worktree's own included, it is ``None`` and the remedy stays bare.
    """
    main = linked_worktree_owner(checkout)
    if (
        main is None
        or BooleyPaths.for_authoritative_root(main).checkout_dir.resolve() != directory.resolve()
    ):
        return None
    return checkout


def sandbox_doctor(options: str = "") -> str:
    """Name `booley doctor` as reached from this side, for Doctor's own remedies."""
    return _sandbox_doctor(options)


def booley_init_hint(*, code: bool = False, checkout: Path | None = None) -> str:
    """Name the `booley init` command together with where to run it.

    The host says only the command (see :func:`booley_init_command` for *checkout*);
    a hand-written Sandbox runs it in place; a Booley-issued Sandbox refuses it, so
    the hint sends the user to the host.
    """
    command = booley_init_command(checkout, code=code)
    location = runtime_location()
    if location is RuntimeLocation.HAND_WRITTEN_SANDBOX:
        return f"{command} in this Sandbox"
    if location is RuntimeLocation.ISSUED_SANDBOX:
        return f"{command} on the host"
    return command


_PROXY_URL = "http://booley-proxy:8080"
_PROXY_ENV_VARS = ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy")


class EgressModeError(ValueError):
    """``BOOLEY_EGRESS`` names no Sandbox egress mode."""


def egress_mode() -> str:
    """Return the Sandbox egress mode declared by ``BOOLEY_EGRESS``.

    Unset means ``proxy``. The variable is a declaration, not the isolation
    boundary: it only decides whether Booley forces its proxy environment.
    """
    declared = os.environ.get("BOOLEY_EGRESS")
    if declared is None:
        return "proxy"
    if declared not in EGRESS_MODES:
        raise EgressModeError(
            f"BOOLEY_EGRESS={declared!r} is not a Sandbox egress mode; set it to "
            "`proxy` (the default when unset) or `unproxied`"
        )
    return declared


def ensure_proxy_env() -> bool:
    """Restore the fixed proxy environment for bare ``docker exec`` calls.

    Raises :class:`EgressModeError` for an invalid ``BOOLEY_EGRESS``; an
    ``unproxied`` Sandbox keeps whatever proxy environment it was given.
    """
    if os.environ.get("BOOLEY_CONTAINER") != "1":
        return False
    if egress_mode() == "unproxied":
        return False
    if any(os.environ.get(var) for var in _PROXY_ENV_VARS):
        return False
    for var in _PROXY_ENV_VARS:
        os.environ[var] = _PROXY_URL
    os.environ.setdefault("NO_PROXY", "localhost,127.0.0.1")
    return True


def agent_session_app() -> str | None:
    """Return the agent CLI whose shell spawned this process, if known."""
    for app, markers in _AGENT_SESSION_MARKERS:
        if any(os.environ.get(marker) for marker in markers):
            return app
    return None


_AGENT_SESSION_MARKERS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("claude", ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT")),
    ("codex", ("CODEX_SANDBOX", "CODEX_HOME")),
)


def container_only_error(what: str) -> str | None:
    """Return an actionable refusal when *what* runs outside the runtime."""
    if inside_session_runtime():
        return None
    return (
        f"ERROR: `{what}` runs inside the Booley Sandbox, not on the host.\n\n"
        f"  Run `booley session up` on the host, open the pairing link it prints, and\n"
        f"  run this command in a T3 Code thread's terminal. From a host shell, use:\n"
        f"      booley session enter -- {what}\n\n"
        f"  See `booley session --help` for Sandbox entry options, "
        f"`booley --help` for public commands,\n"
        f"  and `booley cheat --skills` for guided agent workflows."
    )


def host_only_error(what: str) -> str | None:
    """Return an actionable refusal when host administration runs in-container."""
    if not inside_session_runtime():
        return None
    return (
        f"ERROR: `{what}` is a host-side command and cannot run inside the "
        f"Booley container.\n\n"
        f"  Run it from a HOST terminal (outside the Sandbox).\n"
        f"  A container that is itself a Booley host sets BOOLEY_CONTAINER=0.\n"
        f"  See `booley --help` for public commands and "
        f"`booley cheat --skills` for guided agent workflows."
    )
