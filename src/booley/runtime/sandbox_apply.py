"""The host workflows that recreate a Sandbox, worded once.

``docs/user/SANDBOX.md`` ("Applying Sandbox changes") is the authority for the
``booley session`` steps. It does not list the VS Code steps, which go with
#4777. Every remedy that tells a user to recreate a Sandbox builds its text here,
and ``tests/docs/test_sandbox_apply_docs.py`` compares the ``booley session``
commands with the documented ones. A hand-written Sandbox is rebuilt from its
own spec.
"""

from __future__ import annotations

import os
import shlex
from enum import StrEnum
from pathlib import Path

from booley.core.booley_layout import SymlinkedBooleyDirError
from booley.core.host_shell import quote_arg
from booley.runtime.docs_links import docs_url
from booley.runtime.runtime_context import booley_init_command, in_hand_written_sandbox

__all__ = [
    "APPLY_DOC_URL",
    "HAND_WRITTEN_SANDBOX_STEPS",
    "REBUILD_CONTAINER",
    "UNKNOWN_SANDBOX_STEPS",
    "Attachment",
    "apply_steps",
    "image_is_managed",
    "in_sandbox_steps",
    "shell_command",
    "unknown_sandbox_steps",
]


class Attachment(StrEnum):
    """How a Sandbox is entered: VS Code Dev Containers or ``booley session``."""

    VSCODE = "vscode"
    HEADLESS = "headless"


REBUILD_CONTAINER = "use Dev Containers: Rebuild Container"
APPLY_DOC_URL = docs_url("SANDBOX.md", "applying-sandbox-changes")


def shell_command(argv: list[str]) -> str:
    """Quote *argv* for the host shell: POSIX ``shlex.join``, PowerShell on Windows."""
    if os.name == "nt":
        return "& " + " ".join(quote_arg(arg) for arg in argv)
    return shlex.join(argv)


def image_is_managed(project_root: Path) -> bool:
    """Whether Booley builds the Project's Sandbox Image (the rule refresh uses).

    An invalid ``[sandbox].image`` or a symlinked ``.booley`` entry counts as
    managed: the remedy is advice, and ``booley init`` reports either itself.
    """
    from booley.runtime import image_lifecycle

    try:
        return not image_lifecycle.is_externally_managed(project_root)
    except (image_lifecycle.ImageLifecycleError, SymlinkedBooleyDirError):
        return True


def _command(words: str, project: str | None) -> str:
    """Return one backticked ``booley`` command; only the Project Root needs quoting."""
    scope = f" --project {quote_arg(project)}" if project is not None else ""
    return f"`booley {words}{scope}`"


def _init_command(seed: bool, project: str | None, checkout: Path | None) -> str:
    """The backticked `booley init` step: for *project*, else as run from *checkout*."""
    if project is None:
        return booley_init_command(checkout, seed=seed, code=True)
    return _command("init --seed" if seed else "init", project)


def _vscode(managed: bool, project: str | None, checkout: Path | None) -> str:
    init = _init_command(not managed, project, checkout)
    return f"on the host run {init}, then {REBUILD_CONTAINER}"


def _headless(managed: bool, refreshable: bool, project: str | None, checkout: Path | None) -> str:
    if managed and refreshable:
        return f"run {_command('session refresh', project)} on the host"
    down = _command("session down", project)
    seed = _init_command(True, project, checkout)
    up = _command("session up", project)
    return f"run {down}, {seed}, and {up} on the host"


def apply_steps(
    attachment: Attachment | None,
    *,
    managed: bool,
    refreshable: bool = True,
    project: str | None = None,
    checkout: Path | None = None,
) -> str:
    """Return the documented steps for one Sandbox owner and image kind.

    ``refreshable=False`` (an unusable issuance stamp) sends a headless Sandbox
    through the reseed steps, because ``session refresh`` cannot use that stamp.
    ``project`` adds ``--project <root>`` to every ``booley`` command.
    ``None`` is an unknown owner and lists both workflows. Without ``project``, the
    ``booley init`` steps name the main checkout when *checkout* is a linked worktree.
    """
    if attachment is Attachment.VSCODE:
        return _vscode(managed, project, checkout)
    if attachment is Attachment.HEADLESS:
        return _headless(managed, refreshable, project, checkout)
    return (
        f"in VS Code, {_vscode(managed, project, checkout)}; "
        f"headless, {_headless(managed, refreshable, project, checkout)}"
    )


OWN_IMAGE_STEPS = f"with your own image, follow the steps in {APPLY_DOC_URL}"


def unknown_sandbox_steps(checkout: Path | None = None) -> str:
    """Return the steps for a Sandbox whose owner is unknown, as read from *checkout*."""
    return f"{apply_steps(None, managed=True, checkout=checkout)}; {OWN_IMAGE_STEPS}"


UNKNOWN_SANDBOX_STEPS = unknown_sandbox_steps()

HAND_WRITTEN_SANDBOX_STEPS = (
    "change this Sandbox's devcontainer spec, then rebuild the Sandbox from it"
)


def in_sandbox_steps() -> str:
    """The recreate steps named from inside a Sandbox; a hand-written one is rebuilt from its own spec."""
    if in_hand_written_sandbox():
        return HAND_WRITTEN_SANDBOX_STEPS
    return UNKNOWN_SANDBOX_STEPS
