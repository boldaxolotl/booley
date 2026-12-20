"""Project context selection: which Project Root a CLI command runs against."""

from __future__ import annotations

import argparse
import os
import warnings
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

from booley.core import booley_dir_parts
from booley.core.booley_dir import BOOLEY_DIR_NAME, BooleyPaths
from booley.harness import cheatsheet
from booley.runtime import runtime_context


class ProjectBinding(Enum):
    """How a command selects Project context before discovery."""

    REQUIRED = "required"
    INDEPENDENT = "independent"
    OPTIONAL = "optional"


COMMAND_PROJECT_BINDINGS = {
    "help": ProjectBinding.INDEPENDENT,
    "dashboard": ProjectBinding.REQUIRED,
    "worktree": ProjectBinding.REQUIRED,
    "cheat": ProjectBinding.OPTIONAL,
    "coverage": ProjectBinding.INDEPENDENT,
    "doctor": ProjectBinding.REQUIRED,
    "bootstrap": ProjectBinding.INDEPENDENT,
    "init": ProjectBinding.REQUIRED,
    "eda": ProjectBinding.INDEPENDENT,
    "auth": ProjectBinding.OPTIONAL,
    "session": ProjectBinding.REQUIRED,
    "projects": ProjectBinding.INDEPENDENT,
    "host": ProjectBinding.REQUIRED,
    "upgrade": ProjectBinding.REQUIRED,
    "targets": ProjectBinding.REQUIRED,
    "resources": ProjectBinding.REQUIRED,
    "flow": ProjectBinding.REQUIRED,
    "specialist": ProjectBinding.REQUIRED,
    "measure": ProjectBinding.REQUIRED,
    "review": ProjectBinding.REQUIRED,
    "cleanup": ProjectBinding.REQUIRED,
    "shell": ProjectBinding.REQUIRED,
    "setup": ProjectBinding.INDEPENDENT,
}


# The diagnostic commands: dispatch lets them report a problem other commands refuse on.
# `host` has one subcommand, `doctor`; a second one would need its own entry rules.
DOCTOR_COMMANDS = frozenset({"doctor", "host"})


def command_project_bindings() -> dict[str, ProjectBinding]:
    """Return the public command Project-binding catalog."""
    return COMMAND_PROJECT_BINDINGS


def command_project_binding(command: str, args: argparse.Namespace) -> ProjectBinding:
    # `cheat --metrics` lists the selected Project's Targets, so it needs one.
    if (
        command == "cheat"
        and getattr(args, "metrics", False)
        and not cheatsheet.lists_sections(args)
    ):
        return ProjectBinding.REQUIRED
    # The path names the worktree, which may sit outside any Project (nothing to do then).
    if command == "worktree" and getattr(args, "worktree_command", None) == "prepare":
        return ProjectBinding.INDEPENDENT
    return command_project_bindings()[command]


def find_project_root() -> Path:
    """Find the main Project Root by walking up from cwd looking for .git.

    Falls back to $RTL_PROJECT_ROOT env var if set.
    """
    from booley.runtime.project_discovery import discover_project_root

    return discover_project_root()


def _resolve_cli_selection(args: argparse.Namespace) -> Path:
    from booley.flows.cli_selection import resolve_selection

    return resolve_selection(args._cli_selection.value)


def _checkout_root_at(start: Path) -> Path:
    """Nearest Git checkout root at or above *start*, else *start* resolved."""
    from booley.core.booley_layout import BOOLEY_DIR_NAME

    current = start.resolve()
    for parent in (current, *current.parents):
        if (parent / ".git").exists() and not (
            parent.name == BOOLEY_DIR_NAME and (parent.parent / ".git").exists()
        ):
            return parent
    return current


def _command_project_root(command: str) -> Path:
    """Resolve the Project Root for *command*."""
    if command == "init" or command in DOCTOR_COMMANDS:
        # Init/Doctor must reach their layout boundary even for an old-only Project.
        return _checkout_root_at(Path.cwd())
    return find_project_root()


class ProjectRequiredError(RuntimeError):
    """A Project-bound CLI command has no initialized Project context."""


def _doctor_reports_layout_failure(project_root: Path) -> bool:
    """Whether ``run_doctor`` should report this checkout's layout failure as a FAIL."""
    from booley.core.booley_dir import require_supported_layout
    from booley.core.booley_layout import (
        BOOLEY_DIR_NAME,
        BooleyLayoutError,
        SymlinkedBooleyDirError,
    )

    try:
        require_supported_layout(project_root)
    except SymlinkedBooleyDirError:
        if not (project_root / BOOLEY_DIR_NAME).is_symlink():
            raise
        return True  # run_doctor reports this checkout's symlinked .booley as a FAIL
    except BooleyLayoutError:
        return True  # run_doctor reports the refusal as a FAIL
    return False


def _require_command_project(command: str, project_root: Path) -> None:
    """Validate required Project context before dispatch, allowing initialization."""
    from booley.core.booley_layout import (
        BOOLEY_DIR_NAME,
        BooleyLayoutError,
        SymlinkedBooleyDirError,
    )

    # Initialization creates the context this guard requires, including in non-Git folders.
    if command == "init":
        return
    if command in DOCTOR_COMMANDS and _doctor_reports_layout_failure(project_root):
        return
    local_symlink = (project_root / BOOLEY_DIR_NAME).is_symlink()
    try:
        with warnings.catch_warnings():
            # Replace the stale-selection warning with the CLI's actionable error.
            warnings.filterwarnings(
                "ignore",
                message=r"BOOLEY_DIR=.*does not exist; using anyway",
                category=UserWarning,
            )
            present = BooleyPaths.for_checkout(project_root).checkout_dir.is_dir()
    except FileNotFoundError:
        present = False
    except PermissionError as exc:
        raise ProjectRequiredError(f"cannot access Booley Directory: {exc}") from exc
    except SymlinkedBooleyDirError:
        # Doctor reports this checkout's own symlinked .booley as a FAIL; an ancestor's
        # symlink is not Doctor's to report, so it refuses like any other command.
        if command not in DOCTOR_COMMANDS or not local_symlink:
            raise
        present = True
    except BooleyLayoutError:
        if command in DOCTOR_COMMANDS:
            return  # run_doctor reports the refusal as a FAIL
        raise
    if not present:
        from booley.runtime.project_discovery import linked_project_owner

        try:
            main = linked_project_owner(project_root)
        except PermissionError:
            main = None  # An unreadable main checkout is not proven to be a Project.
        # Under the Project Root, location is not the cause: keep the generic refusal.
        if main is not None and not project_root.resolve().is_relative_to(main):
            raise ProjectRequiredError(
                f"this is a linked worktree of {main}; run from the Project Root {main}."
            )
        raise ProjectRequiredError(
            f"not a Booley Project; cd into one or run {runtime_context.booley_init_hint(code=True)}."
        )


def _optional_project_root(args: argparse.Namespace) -> Path | None:
    from booley.core.checkout_role import SourceCheckoutProjectError, require_project_checkout
    from booley.runtime.project_discovery import ProjectRootDiscoveryError

    if getattr(args, "command", None) == "cheat" and cheatsheet.lists_sections(args):
        return None
    try:
        root = (
            _resolve_cli_selection(args)
            if hasattr(args, "_cli_selection")
            else Path(args.project_root).resolve()
            if getattr(args, "project_root", None)
            else find_project_root()
        )
        root = require_project_checkout(root)
        booley_dir = BooleyPaths.for_checkout(root).checkout_dir
        require_project_checkout(booley_dir)
        require_project_checkout(booley_dir_parts.MCP_TOOLS.under(booley_dir))
        return root
    except (
        ProjectRootDiscoveryError,
        SourceCheckoutProjectError,
        FileNotFoundError,
        PermissionError,
    ) as exc:
        if hasattr(args, "_cli_selection"):
            raise ProjectRootDiscoveryError(str(exc)) from exc
        return None


def _linked_auth_error(selected: Path | None) -> str | None:
    """Refuse host credential mutation only for a proven linked Project checkout."""
    from booley.runtime.project_discovery import linked_project_owner

    # Without a proven owner, auth keeps its Project-independent behavior.
    if os.environ.get("BOOLEY_CONTAINER") == "1" or linked_project_owner(selected) is None:
        return None
    return "Auth mutation from a linked worktree is unsupported; run from the Project Root."


def _auth_project_root(args: argparse.Namespace) -> Path | None:
    """Keep optional auth authority within the selected checkout's own state."""
    from booley.runtime.project_discovery import ProjectRootDiscoveryError

    root = _optional_project_root(args)
    if root is None:
        return None
    for candidate in (root, *root.parents):
        own_state = (candidate / BOOLEY_DIR_NAME).is_dir() or (candidate / "booley.toml").is_file()
        if own_state and BooleyPaths.for_authoritative_root(candidate).checkout_dir.is_dir():
            return candidate
        if (candidate / ".git").exists():
            break
    if hasattr(args, "_cli_selection") or getattr(args, "project_root", None):
        # A linked worktree needs the Project Root, not `booley init`.
        raise ProjectRootDiscoveryError(
            _linked_auth_error(root)
            or "not a Booley Project; cd into one or run "
            f"{runtime_context.booley_init_hint(code=True)}."
        )
    return None


def _selected_project_root(
    command: str, args: argparse.Namespace, binding: ProjectBinding
) -> Path | None:
    """Select context without discovering Projects for independent commands."""
    if binding is ProjectBinding.INDEPENDENT:
        return Path.cwd()
    if binding is ProjectBinding.OPTIONAL:
        return _auth_project_root(args) if command == "auth" else _optional_project_root(args)
    if hasattr(args, "_cli_selection"):
        from booley.core.booley_layout import BooleyLayoutError

        try:
            return _resolve_cli_selection(args)
        except BooleyLayoutError:
            if command == "init" or command in DOCTOR_COMMANDS:
                return _checkout_root_at(Path(args._cli_selection.value))
            raise
    if getattr(args, "project_root", None):
        return Path(args.project_root).resolve()
    return _command_project_root(command)


def _deleted_session_down_root(command: str, args: argparse.Namespace) -> Path | None:
    """Return the Project Root a `session down` names when that directory is gone.

    Only an absolute, nonexistent selector qualifies: a relative one is still a typo
    and keeps the existing-directory error, and an existing path keeps discovery.
    """
    selection = getattr(args, "_cli_selection", None)
    if command != "session" or getattr(args, "session_command", None) != "down":
        return None
    if selection is None or not Path(selection.value).is_absolute():
        return None
    root = Path(selection.value).resolve()
    return None if root.exists() else root


def _host_session_selection(
    command: str, args: argparse.Namespace, selected: Path | None
) -> Path | None:
    from booley.runtime.project_discovery import (
        ProjectRootDiscoveryError,
        discover_session_context,
    )

    if (
        command == "auth"
        and not getattr(args, "status", False)
        and (message := _linked_auth_error(selected))
    ):
        raise ProjectRequiredError(message)
    if command != "session":
        return selected
    explicit = (
        hasattr(args, "_cli_selection")
        or bool(getattr(args, "project_root", None))
        or bool(os.environ.get("RTL_PROJECT_ROOT"))
    )
    context = discover_session_context(selected, invocation_cwd=None if explicit else Path.cwd())
    sub = getattr(args, "session_command", None) or "up"
    if context.checkout != context.project_root:
        if sub == "enter" and context.cwd is None:
            raise ProjectRootDiscoveryError(
                "Linked worktree is outside the issued Sandbox mounts; run from the Project Root."
            )
        args._session_cwd = context.cwd
    return context.project_root


@dataclass(frozen=True)
class ProjectContext:
    """The Project Root a command runs against, as dispatch selected it."""

    root: Path | None
    features_apply: bool  # the selected Project's Feature Flags may hide the command


def resolve_project_context(command: str, args: argparse.Namespace) -> ProjectContext:
    """Select and validate the Project context of *command*: the one routing entry point."""
    if deleted := _deleted_session_down_root(command, args):
        # A deleted Project has no checkout to discover or guard.
        return ProjectContext(deleted, features_apply=False)
    binding = command_project_binding(command, args)
    root = _selected_project_root(command, args, binding)
    required = binding is ProjectBinding.REQUIRED
    if required:
        assert root is not None, "a REQUIRED command resolves a Project Root"
        # `cheat --metrics` is REQUIRED here but OPTIONAL in the catalog: not source-refused.
        if COMMAND_PROJECT_BINDINGS[command] is ProjectBinding.REQUIRED:
            from booley.core.checkout_role import require_project_checkout

            require_project_checkout(root)  # SourceCheckoutProjectError: main prints it
    if command in {"session", "auth"} and not runtime_context.inside_session_runtime():
        root = _host_session_selection(command, args, root)
    if required:
        assert root is not None, "a REQUIRED command resolves a Project Root"
        _require_command_project(command, root)
    return ProjectContext(root, root is not None and binding is not ProjectBinding.INDEPENDENT)
