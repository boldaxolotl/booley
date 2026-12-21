#!/usr/bin/env python3
"""booley -- CLI entry point for the Booley RTL development harness.

Subcommands:
    worktree  Prepare a linked worktree made with Git or T3 Code
    cheat     Print quick-reference cheatsheet
    coverage  List uncovered coverage points
    doctor    Run environment health checks
    bootstrap Prepare Project-independent host resources
    init      Initialize a Project
    auth      Mint + store the agent's long-lived auth token
    flow      Run a deterministic Booley Flow directly
"""

from __future__ import annotations

import argparse
import io
import itertools
import logging
import os
import re
import shlex
import subprocess
import sys
import textwrap
import warnings
from collections.abc import Callable
from datetime import UTC
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Any

from booley.config.agent import AGENT_CLIS
from booley.config.feature_flags import (
    FeatureConfigError,
    enabled_features,
    feature_enabled,
    readable_features,
)
from booley.config.flow_enablement import RetiredConfigError
from booley.core import booley_dir_parts
from booley.core.booley_dir import BOOLEY_DIR_NAME, BooleyPaths
from booley.core.egress_modes import EGRESS_MODES
from booley.harness import cheatsheet, coverage_cli, resources_cli, upgrade_cli
from booley.harness.setup import cleanup_cli
from booley.harness.terminal_status import MAX_WIDTH, section_header
from booley.harness.worktree_cmd import add_subparser as add_worktree_subparser
from booley.harness.worktree_cmd import run as run_worktree
from booley.presentation.terminal_table import render_table, width_budget
from booley.projects import cli as project_inventory_cli
from booley.runtime import runtime_context
from booley.runtime.docs_links import docs_url
from booley.runtime.lifecycle_lock import LifecycleLockError
from booley.runtime.paths import cheatsheet_path

if TYPE_CHECKING:
    from types import TracebackType

    from booley.harness.sandbox import DockerSandboxConfig

    # Type-only: keep the MCP tool registry (and endpoint packages it leads to) out
    # of the import path of every `booley` invocation.
    from booley.mcp.registry import McpToolInfo
    from booley.runtime.session import PairingLink, RelayStart, Sandbox
    from booley.targets.target_surface import TargetDetailPayload

# --- Constants ---


class CommandLocation(Enum):
    """Where one top-level command is valid, including skill commands."""

    HOST = "host"
    SESSION_RUNTIME = "Sandbox"
    EITHER = "either"

    @property
    def heading(self) -> str:
        """The top-level help section that lists this location's commands."""
        return {"host": "Host", "Sandbox": "Sandbox", "either": "Host or Sandbox"}[self.value]


COMMAND_LOCATIONS = {
    "help": CommandLocation.EITHER,
    "dashboard": CommandLocation.SESSION_RUNTIME,
    "worktree": CommandLocation.SESSION_RUNTIME,
    "cheat": CommandLocation.EITHER,
    "coverage": CommandLocation.EITHER,
    "doctor": CommandLocation.SESSION_RUNTIME,
    "bootstrap": CommandLocation.HOST,
    "init": CommandLocation.EITHER,
    "eda": CommandLocation.HOST,
    "auth": CommandLocation.HOST,
    "session": CommandLocation.HOST,
    "projects": CommandLocation.HOST,
    "host": CommandLocation.HOST,
    "upgrade": CommandLocation.EITHER,
    "targets": CommandLocation.EITHER,
    "resources": CommandLocation.EITHER,
    "flow": CommandLocation.SESSION_RUNTIME,
    "specialist": CommandLocation.SESSION_RUNTIME,
    "measure": CommandLocation.SESSION_RUNTIME,
    "review": CommandLocation.SESSION_RUNTIME,
    "cleanup": CommandLocation.EITHER,
    "setup": CommandLocation.EITHER,
}

_HIDDEN_COMMANDS = frozenset({"cleanup", "upgrade", "session", "shell"})
_COMMAND_LOCATION_ORDER = {
    CommandLocation.SESSION_RUNTIME: 0,
    CommandLocation.EITHER: 1,
    CommandLocation.HOST: 2,
}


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

RETIRED_COMMAND_POINTERS = {
    command: f"`booley {command}` is not available; `booley measure` replaces it: "
    "run `booley measure --help`"
    for command in ("run", "board")
}


# Command word -> the Feature Flag that hides it (ADR 0095).
GATED_COMMANDS: dict[str, str] = {"review": "reviewed-commits", "setup": "setup-command"}

# The diagnostic commands: dispatch lets them report a problem other commands refuse on.
# `host` has one subcommand, `doctor`; a second one would need its own entry rules.
_DOCTOR_COMMANDS = frozenset({"doctor", "host"})


def _gated_off(command: str, features: frozenset[str]) -> bool:
    flag = GATED_COMMANDS.get(command)
    return flag is not None and not feature_enabled(flag, features)


def command_locations(features: frozenset[str] = frozenset()) -> dict[str, CommandLocation]:
    """Return human-facing commands in location order, then alphabetically.

    *features* is the enabled Feature Flag set; the default renders every flag off.
    """
    return dict(
        sorted(
            (
                (command, location)
                for command, location in COMMAND_LOCATIONS.items()
                if command not in _HIDDEN_COMMANDS and not _gated_off(command, features)
            ),
            key=lambda item: (_COMMAND_LOCATION_ORDER[item[1]], item[0]),
        )
    )


def command_project_bindings() -> dict[str, ProjectBinding]:
    """Return the public command Project-binding catalog."""
    return COMMAND_PROJECT_BINDINGS


def _command_project_binding(command: str, args: argparse.Namespace) -> ProjectBinding:
    # `cheat --metrics` lists the selected Project's Targets, so it needs one.
    if command == "cheat" and getattr(args, "metrics", False) and not _cheat_lists_sections(args):
        return ProjectBinding.REQUIRED
    # The path names the worktree, which may sit outside any Project (nothing to do then).
    if command == "worktree" and getattr(args, "worktree_command", None) == "prepare":
        return ProjectBinding.INDEPENDENT
    return command_project_bindings()[command]


class _RootHelpAction(argparse.Action):
    def __init__(
        self,
        option_strings: list[str],
        dest: str,
        root_parser: argparse.ArgumentParser,
        **kwargs: Any,
    ) -> None:
        super().__init__(option_strings, dest, nargs=0, **kwargs)
        self._root_parser = root_parser

    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,  # noqa: ARG002 — argparse.Action.__call__ signature
        values: Any,  # noqa: ARG002 — argparse.Action.__call__ signature
        option_string: str | None = None,  # noqa: ARG002 — argparse.Action.__call__ signature
    ) -> None:
        self._root_parser.print_help()
        parser.exit()


def _agent_auth_arg(value: str) -> str:
    """Normalize the CLI's hyphenated auth spelling to the TOML vocabulary."""
    normalized = value.strip().lower().replace("-", "_")
    if normalized not in {"subscription", "api_key"}:
        raise argparse.ArgumentTypeError("choose subscription or api-key")
    return normalized


def _tcp_port(value: str) -> int:
    """A TCP port number, for ``booley dashboard --port``."""
    try:
        port = int(value)
    except ValueError:
        port = 0
    if not 1 <= port <= 65535:
        raise argparse.ArgumentTypeError("port must be a whole number from 1 to 65535")
    return port


logger = logging.getLogger("booley")


# ---------------------------------------------------------------------------
# Project Root detection
# ---------------------------------------------------------------------------


def find_project_root() -> Path:
    """Find the main Project Root by walking up from cwd looking for .git.

    Falls back to $RTL_PROJECT_ROOT env var if set.
    """
    from booley.runtime.project_discovery import discover_project_root

    return discover_project_root()


# ---------------------------------------------------------------------------
# CLI helpers
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Heartbeat-aware execution
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Main loop — helpers
# ---------------------------------------------------------------------------


def _force_utf8() -> None:
    """Force UTF-8 for all text I/O — prevents CP1252 encoding errors on Windows."""
    os.environ.setdefault("PYTHONUTF8", "1")
    if sys.stdout.encoding.lower().replace("-", "") != "utf8":
        for stream in (sys.stdout, sys.stderr):
            if isinstance(stream, io.TextIOWrapper):
                stream.reconfigure(encoding="utf-8", errors="replace")


def _baked_identity() -> tuple[str, str]:
    """``(commit, commit time)`` stamped into the package at wheel-build time.

    A wheel install has no adjacent ``.git``, so without the stamp every image
    would report a bare ``booley 0.1.0`` — leaving no way to confirm which
    commit was actually baked, which is exactly what the freshness check asks
    you to verify (F-5). ``booley.runtime.images.build_stamp.write_build_stamp``
    writes this module just before building the wheel; it is generated, not
    tracked. Unknown parts are ``""``: an older stamp has no ``COMMIT_TIME``.
    """
    try:
        from booley import _build_commit  # type: ignore[attr-defined]
    except ImportError:
        return "", ""
    return (getattr(_build_commit, "COMMIT", ""), getattr(_build_commit, "COMMIT_TIME", ""))


def _code_identity() -> tuple[str, str]:
    """``(short commit, commit time)`` attributed to the imported Booley code.

    The commit may carry ``+dirty``. Live source and installed distributions
    are disjoint: a source failure never borrows a wheel stamp, and a wheel
    never borrows an enclosing repo. Unknown parts are ``""``.
    """
    import booley

    attribution = booley.version_attribution
    if attribution.distribution_name is not None:
        return _baked_identity()
    return attribution.source_git_metadata()


def _utc_date(timestamp: str) -> str:
    """UTC ``YYYY-MM-DD`` of an ISO-8601 *timestamp*, or ``""`` when unparseable."""
    from booley.core.timefmt import parse_timestamp

    try:
        return parse_timestamp(timestamp).astimezone(UTC).date().isoformat()
    except ValueError:
        return ""


def _version_string() -> str:
    """`booley <version>` plus commit and UTC commit date when they are known."""
    from booley import __version__

    commit, commit_time = _code_identity()
    if not commit:
        return f"booley {__version__}"
    date = _utc_date(commit_time)
    return (
        f"booley {__version__} ({commit}, {date})" if date else f"booley {__version__} ({commit})"
    )


class _PrintVersion(argparse.Action):
    """Print the version on one unwrapped line and exit.

    argparse's built-in ``version`` action re-wraps its text to the terminal
    width; this one also defers the (possibly git-backed) lookup until asked.
    """

    def __init__(self, option_strings: list[str], dest: str, **kwargs: Any) -> None:
        super().__init__(option_strings, dest, nargs=0, default=argparse.SUPPRESS, **kwargs)

    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,  # noqa: ARG002 — argparse.Action.__call__ signature
        values: Any,  # noqa: ARG002 — argparse.Action.__call__ signature
        option_string: str | None = None,  # noqa: ARG002 — argparse.Action.__call__ signature
    ) -> None:
        sys.stdout.write(_version_string() + "\n")
        parser.exit()


def _install_project_options(parser: argparse.ArgumentParser) -> None:
    """Install shared controls using the command ownership catalog."""
    from booley.flows.cli_selection import add_project_option

    def install(node, route):
        dest = "_cli_project_" + "_".join(route or ("root",))
        add_project_option(node, dest)
        for action in node._actions:
            if isinstance(action, argparse._SubParsersAction):
                for name, child in action.choices.items():
                    if not route and (
                        command_project_bindings()[name] is ProjectBinding.INDEPENDENT
                    ):
                        continue
                    install(child, (*route, name))

    install(parser, ())


def _resolve_cli_selection(args: argparse.Namespace) -> Path:
    from booley.flows.cli_selection import resolve_selection

    return resolve_selection(args._cli_selection.value)


def _extract_endpoint_selection(parser, args) -> None:
    """Find a built-in endpoint's tail Project selector, leaving the tail untouched.

    The endpoint's own argparse parse says which tokens reach a selector, so option
    values and payload text can never be mistaken for one. The endpoint's real parse
    resolves the same token again, against the same checkout, when it runs.
    """
    if args.command not in {"flow", "specialist"} or not args.endpoint_name:
        return
    tail = args.endpoint_args
    # A superset of the tokens that can reach a selector, including short clusters
    # such as -qC../b; a false positive only costs one probe parse.
    if not any(
        token.split("=", 1)[0] == "--project"
        or (token.startswith("-") and not token.startswith("--") and "C" in token)
        for token in tail
    ):
        return
    from booley.mcp.registry import discover_mcp_tools

    info = next(
        (
            item
            for item in discover_mcp_tools()
            if item.name == args.endpoint_name and item.kind == args.command
        ),
        None,
    )
    if info is None:
        return
    from booley.flows.base import BuiltinFlow
    from booley.flows.builtin_cli import build_cli_parser
    from booley.flows.cli_selection import CliInvocation
    from booley.flows.endpoint_cli import human_endpoint_parser
    from booley.harness.endpoint_help import tail_project_selections

    endpoint_cls = _load_mcp_tool_class(info)
    if endpoint_cls is None:
        return
    endpoint = endpoint_cls()
    # The parser execution will use, so discovery and execution agree on every spelling.
    endpoint_parser = (
        build_cli_parser(endpoint, CliInvocation())
        if isinstance(endpoint, BuiltinFlow)
        else human_endpoint_parser(endpoint)
    )
    selections = tail_project_selections(endpoint_parser, list(tail))
    if len(selections) + int(hasattr(args, "_cli_selection")) > 1:
        parser.error("multiple Project selectors are not supported")
    if selections:
        args._cli_selection = selections[0]
        args._cli_tail_selection = True


def _outer_endpoint_selection(args: argparse.Namespace) -> bool:
    """A selector before the endpoint name; a tail selector stays in the endpoint's argv."""
    return hasattr(args, "_cli_selection") and not getattr(args, "_cli_tail_selection", False)


def _refuse_disabled_override_flow(endpoint: object, project_root: Path) -> int | None:
    """Refuse a disabled Custom Flow whose entrypoint bypasses the shared lifecycle."""
    from booley.config.flow_enablement import FlowConfigError, flow_enabled
    from booley.core.booley_layout import BooleyLayoutError
    from booley.flows.base import BooleyFlow

    if not isinstance(endpoint, BooleyFlow):
        return None
    try:
        enabled = flow_enabled(endpoint.name, project_root)
    except (FlowConfigError, BooleyLayoutError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    if not enabled:
        print(endpoint._disabled_outcome().report_text, file=sys.stderr)
        return 2
    return None


def _invoke_endpoint(endpoint, argv, args, project_root: Path, **kwargs) -> int:
    from booley.flows.cli_selection import CliInvocation
    from booley.harness.endpoint_help import supports_shared_cli

    selected = getattr(args, "_cli_endpoint_project", None)
    supported = supports_shared_cli(endpoint)
    # A tail selector stays in argv, so an override would receive it raw.
    if (selected is not None or getattr(args, "_cli_tail_selection", False)) and not supported:
        print(
            "ERROR: endpoint overrides the shared CLI entrypoint; implement the common parser "
            "to support --project selection.",
            file=sys.stderr,
        )
        return 2
    if not supported:
        refusal = _refuse_disabled_override_flow(endpoint, project_root)
        if refusal is not None:
            return refusal
    endpoint._cli_invocation = CliInvocation(project=selected)
    return endpoint.main(argv, **kwargs)


_MIN_WRAP_WIDTH = 11
_ROOT_DESCRIPTION = "Booley — RTL development harness."
_ROOT_FOOTER = "See `booley cheat --skills` for guided agent workflows."


def _help_width() -> int:
    """Columns top-level help wraps at: the terminal's, capped at ``MAX_WIDTH``.

    A pipe has no terminal, so it wraps at the cap and the same run always prints
    the same bytes. The 2 is argparse's right margin.
    """
    return min(width_budget() or MAX_WIDTH, MAX_WIDTH) - 2


def _wrap(text: str, width: int, indent: str = "") -> list[str]:
    """Wrap *text* at *width* without cutting or splitting a word."""
    return textwrap.wrap(
        text,
        max(width - len(indent), _MIN_WRAP_WIDTH),  # argparse's own floor
        break_long_words=False,
        break_on_hyphens=False,
    )


class _RootHelpFormatter(argparse.RawDescriptionHelpFormatter):
    """Top-level help: prewrapped command groups and footer, lines within ``MAX_WIDTH``."""

    def __init__(self, prog: str) -> None:
        super().__init__(prog, width=_help_width())


def _build_parser(features: frozenset[str] = frozenset()) -> argparse.ArgumentParser:
    """Build the CLI argument parser with subcommands + legacy flags.

    A command gated off by *features* is absent from help and parses as unknown.
    """
    parser = argparse.ArgumentParser(
        prog="booley",
        usage="booley [options] <command> [args]",
        formatter_class=_RootHelpFormatter,
    )
    parser.add_argument(
        "--version",
        action=_PrintVersion,
        help="Show the Booley version, plus its commit and UTC commit date when known, and exit",
    )
    # metavar is the parser's advertised command set, read by the docs guards and
    # argparse's invalid-choice error. Hidden commands (skill adapters, and the
    # debugging-only `shell`) are absent from it and from
    # the grouped listing built by `_describe_commands`.
    sub = parser.add_subparsers(
        dest="command",
        metavar=f"{{{','.join(command_locations(features))}}}",
        help=argparse.SUPPRESS,  # The description lists commands by location instead.
        prog="booley",  # Not the custom usage: subcommand usage stays `booley <command>`.
    )

    help_parser = sub.add_parser(
        "help", add_help=False, help="Show top-level help and exit (same as --help)"
    )
    help_parser.add_argument(
        "-h",
        "--help",
        action=_RootHelpAction,
        root_parser=parser,
        help="Show top-level help and exit",
    )
    add_worktree_subparser(sub)
    _add_utility_subparsers(sub)
    _add_dashboard_subparser(sub)

    for command in GATED_COMMANDS:
        if _gated_off(command, features):
            sub.choices.pop(command, None)

    _install_project_options(parser)
    _describe_commands(parser, sub, features)

    return parser


def _add_dashboard_subparser(sub: argparse._SubParsersAction) -> None:
    from booley.core.sandbox_layout import DASHBOARD_PORT

    dashboard = sub.add_parser(
        "dashboard",
        help="Serve the web Dashboard",
        description="Serve each worktree's Dashboard page and its JSON on 127.0.0.1 until stopped.",
    )
    dashboard.add_argument(
        "--port",
        type=_tcp_port,
        default=None,
        metavar="PORT",
        help=f"Port to serve on (default: {DASHBOARD_PORT})",
    )


def _describe_commands(
    parser: argparse.ArgumentParser,
    subparsers: argparse._SubParsersAction,
    features: frozenset[str],
) -> None:
    """Advertise public commands only, grouped under one header per location.

    Descriptions wrap under one shared column and are never cut: agents read
    this help through a pipe.
    """
    locations = command_locations(features)
    advertised = {action.dest: action for action in subparsers._choices_actions}
    subparsers._choices_actions[:] = [advertised[name] for name in locations]
    width = _help_width()
    indent = " " * (2 + max(map(len, locations)) + 2)
    lines = [_ROOT_DESCRIPTION]
    # command_locations() is ordered by location, so each location is one run.
    for location, names in itertools.groupby(locations, key=locations.__getitem__):
        lines += ["", section_header(location.heading)]
        for name in names:
            first, *rest = _wrap(str(advertised[name].help), width, indent)
            lines += [f"  {name}".ljust(len(indent)) + first, *(indent + part for part in rest)]
    parser.description = "\n".join(lines)
    parser.epilog = "\n".join(_wrap(_ROOT_FOOTER, width))


def _add_cheat_subparser(sub) -> None:
    """Add the `cheat` subparser: one `--<section>` flag per cheatsheet section."""
    cheat_p = sub.add_parser("cheat", help="Print quick-reference cheatsheet")
    cheat_sections = cheat_p.add_argument_group(
        "sections", "Print only these sections (combinable; default: list section flags)"
    )
    for slug in cheatsheet.section_slugs():
        cheat_sections.add_argument(
            *(f"--{flag}" for flag in cheatsheet.section_flags(slug)),
            dest=slug,
            action="store_true",
            help=cheatsheet.section_help(slug),
        )
    cheat_views = cheat_p.add_mutually_exclusive_group()
    cheat_views.add_argument("--list", action="store_true", help="List section flags (default)")
    cheat_views.add_argument(
        "--all", action="store_true", help="Print the whole cheatsheet, overriding section flags"
    )


def _add_auth_subparser(sub) -> None:
    """Add the credential-management and auth-status command."""
    auth_p = sub.add_parser("auth", help="Store an API key for Codex or report agent auth status")
    auth_p.add_argument(
        "--cli",
        dest="app",
        choices=AGENT_CLIS,
        default=None,
        help=(
            "Agent CLI (use --cli codex to store or clear a Codex API key; "
            "status reports this CLI only, else every Agent CLI the Sandbox offers, "
            "Claude first)"
        ),
    )
    # Historical spelling of --cli: same dest, so both parse identically.
    auth_p.add_argument("--app", dest="app", choices=AGENT_CLIS, help=argparse.SUPPRESS)
    auth_p.add_argument(
        "--status", action="store_true", help="Report which credential each agent would use"
    )
    auth_p.add_argument("--clear", action="store_true", help="Remove the stored credential")
    auth_p.add_argument(
        "--token-stdin",
        action="store_true",
        help="Read the credential from stdin instead of prompting",
    )


def _add_report_mode_arguments(doctor_p) -> None:
    """Add Doctor's output modes."""
    output = doctor_p.add_mutually_exclusive_group()
    output.add_argument(
        "--verbose",
        "-v",
        action="store_true",
        help="Show extra detail that the default report omits",
    )
    output.add_argument(
        "--concise",
        action="store_true",
        help="Hide successful check rows while preserving findings and final counts",
    )


def _add_host_subparser(sub) -> None:
    """Add the host-only diagnostics group."""
    help_text = "Check host readiness for the Sandbox without changing it"
    host_p = sub.add_parser("host", help=help_text, description=f"{help_text}.")
    host_sub = host_p.add_subparsers(dest="host_command", required=True)
    doctor_p = host_sub.add_parser(
        "doctor",
        help=help_text,
        description="Check host, Docker, Sandbox Image and Sandbox Issuance readiness. "
        "It changes nothing and never starts the Sandbox.",
    )
    _add_report_mode_arguments(doctor_p)


def _add_doctor_subparser(sub) -> None:
    """Add setup and environment diagnostics."""
    doctor_p = sub.add_parser(
        "doctor",
        help="Run setup and environment health checks",
        description="Check setup and environment health. Deep checks may invoke Specialist provider authorization and model access probes unless skipped.",
    )
    _add_report_mode_arguments(doctor_p)
    doctor_p.add_argument(
        "--deep",
        action="store_true",
        help="Run real sim/lint/synthesis smoke checks and FPGA implementation",
    )
    doctor_p.add_argument(
        "--skip-agent-checks",
        action="store_true",
        help=(
            "With --deep, skip agent credential inspection and the live "
            "Specialist provider authorization and model access probes"
        ),
    )


def _add_init_lint_arguments(init_p) -> None:
    """Add the scaffold lint Target controls to ``booley init``."""
    init_p.add_argument(
        "--lint-eda-tool",
        choices=("verilator", "verible"),
        help=(
            "Scaffold: lint EDA tool of lint_<name> (default verilator, with -Wall; "
            "verible makes it the only, style, lint Target)"
        ),
    )
    init_p.add_argument(
        "--style-lint",
        action=argparse.BooleanOptionalAction,
        default=None,
        dest="style_lint",
        help=(
            "Scaffold: add the Verible style lint Target lint_<name>_style "
            "(default on with the Verilator lint Target)"
        ),
    )


def _add_init_scaffold_arguments(init_p) -> None:
    """Add the optional new-IP scaffold controls to ``booley init``."""
    init_p.add_argument(
        "--scaffold",
        metavar="IP_NAME",
        help="Scaffold a new IP from scratch in a fresh repo: starter RTL, testbench, "
        ".core, and populated config, then run the regular init steps. Asks nothing: "
        "a missing flag below takes the default init reports, and `/booley-setup new` "
        "runs this with your answers. May follow a plain `booley init`",
    )
    init_p.add_argument(
        "--sim-eda-tool",
        choices=("verilator", "icarus"),
        help="Scaffold simulator (default: verilator)",
    )
    init_p.add_argument(
        "--tb-style",
        choices=("sv", "cocotb"),
        help="Scaffold: testbench style (default sv; cocotb is sandbox-sim only)",
    )
    _add_init_lint_arguments(init_p)
    init_p.add_argument(
        "--asic",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Scaffold: ASIC synthesis Target (default on; physical mode adds SDC)",
    )
    init_p.add_argument(
        "--synth-mode",
        choices=("logical", "physical"),
        help="Scaffold: synthesis mode (default physical; logical uses Yosys without SDC)",
    )
    init_p.add_argument(
        "--fpga-part",
        metavar="PART",
        help="Scaffold: enable fpga for this Vivado part (default off)",
    )


def _add_init_subparser(sub) -> None:
    """Add project initialization and Sandbox seeding."""
    init_p = sub.add_parser(
        "init",
        help="Set up a Booley project (in a Sandbox: Project files only)",
        description="Set up a Booley project. On the host this is full setup. Inside a "
        "hand-written Sandbox (for example a Codespace) it runs Project Initialization "
        "only: guidance links, git settings and line endings. It is "
        "idempotent, so a spec can call it from onCreateCommand. A Booley-issued "
        "Sandbox refuses it; run it on the host.",
    )
    init_p.add_argument(
        "--check-only", action="store_true", help="Run health checks without modifying anything"
    )
    init_p.add_argument(
        "--skip-credentials",
        action="store_true",
        help="Skip agent credential inspection; --auth api-key is still recorded",
    )
    init_p.add_argument(
        "--force",
        action="store_true",
        help="Refresh Booley-managed host and Project resources; preserve user-owned files and caches",
    )
    init_p.add_argument(
        "--verbose", "-v", action="store_true", help="Enable verbose logging output"
    )
    init_p.add_argument(
        "--fix-line-endings",
        action="store_true",
        help=argparse.SUPPRESS,  # accepted for compatibility; repair is automatic
    )
    init_p.add_argument(
        "--seed",
        action="store_true",
        help="Issue or re-issue the Sandbox spec for the Project in this folder "
        "or worktree, without scaffolding; run once per worktree",
    )
    init_p.add_argument(
        "--auth",
        type=_agent_auth_arg,
        metavar="{subscription,api-key}",
        help="Bill every Agent CLI through its API key (api-key) or its subscription; "
        "a fresh init records only api-key, since a missing policy bills the subscription",
    )
    _add_init_scaffold_arguments(init_p)


def _non_empty_path_arg(value: str) -> Path:
    if not value.strip():
        raise argparse.ArgumentTypeError("source-checkout path must not be empty")
    return Path(value)


def _add_bootstrap_subparser(sub) -> None:
    """Add Project-independent Host Bootstrap."""
    parser = sub.add_parser("bootstrap", help="Prepare reusable Booley host resources")
    intent = parser.add_mutually_exclusive_group()
    intent.add_argument(
        "--check-only",
        action="store_true",
        help="Inspect Host Bootstrap readiness without modifying anything",
    )
    intent.add_argument(
        "--force",
        action="store_true",
        help="Refresh Booley-managed host resources even when they are current",
    )
    parser.add_argument(
        "--update",
        "--upgrade",
        dest="update",
        action="store_true",
        help="Update Host Bootstrap after upgrading Booley",
    )
    parser.add_argument(
        "--egress",
        choices=EGRESS_MODES,
        help="Record the Sandbox egress mode in the host config, then bootstrap under it",
    )
    qa_skills = parser.add_mutually_exclusive_group()
    qa_skills.add_argument(
        "--with-qa-skills",
        action="store_true",
        help="Persist and reconcile maintainer QA skills from this primary source checkout",
    )
    qa_skills.add_argument(
        "--without-qa-skills",
        action="store_true",
        help="Disable QA skills and remove only Booley-managed QA links",
    )
    parser.add_argument(
        "--source-checkout",
        type=_non_empty_path_arg,
        metavar="PATH",
        help=(
            "Clean Booley source checkout matching an unpublished installed wheel "
            "for local Sandbox Image builds (or set BOOLEY_SOURCE_CHECKOUT)"
        ),
    )
    parser.add_argument(
        "--verbose", "-v", action="store_true", help="Show detailed reconciliation output"
    )


def _add_flow_subparser(sub) -> None:
    """Add direct Flow execution."""
    flow_p = sub.add_parser(
        "flow", help="Run a Booley Flow directly (e.g. `booley flow lint --target lint_soc`)"
    )
    flow_p.add_argument(
        "endpoint_name",
        nargs="?",
        metavar="flow",
        help="Flow to run (omit to list the available Flows)",
    )
    flow_p.add_argument(
        "endpoint_args",
        nargs=argparse.REMAINDER,
        metavar="args",
        help="Arguments for the Flow; see `booley flow <flow> --help`",
    )


def _add_specialist_subparser(sub) -> None:
    """Add direct Specialist selection and verbatim endpoint arguments."""
    parser = sub.add_parser("specialist", help="Run a Specialist directly inside the Sandbox")
    parser.add_argument(
        "endpoint_name",
        nargs="?",
        metavar="specialist",
        help="Specialist to run (omit to list the available Specialists)",
    )
    parser.add_argument(
        "endpoint_args",
        nargs=argparse.REMAINDER,
        metavar="args",
        help="Arguments for the Specialist; see `booley specialist <specialist> --help`",
    )


def _add_measure_subparser(sub) -> None:
    """Add `booley measure`: measure a commit against `metrics.toml`, or validate the file."""
    parser = sub.add_parser(
        "measure", help="Measure a commit against the Target Metrics rules in metrics.toml"
    )
    parser.add_argument(
        "revision",
        nargs="?",
        default="HEAD",
        metavar="<sha>",
        help="The commit to measure (default: HEAD); uncommitted work is never measured",
    )
    parser.add_argument(
        "--base", metavar="<sha>", help="Compare with this commit instead of the default Base"
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="Evaluate every table even after an unmet or error verdict",
    )
    parser.add_argument(
        "--again",
        action="store_true",
        help="Measure again even when the commit is already Measured; "
        "otherwise, without --target, its stored run is shown",
    )
    parser.add_argument(
        "--target",
        metavar="<name>",
        help="Measure only this Target's tables; the run is kept with the Job, "
        "never stored or Measured",
    )
    parser.add_argument("--json", action="store_true", help="Print the report as JSON")
    parser.add_argument(
        "--validate",
        action="store_true",
        help="Check the working tree's metrics.toml against the Flows, Targets and tests; "
        "measure nothing",
    )


def _add_review_subparser(sub) -> None:
    """Add `booley review`: discover findings in a commit's changes with its Declared Reviews."""
    parser = sub.add_parser(
        "review", help="Review a commit with the Declared Reviews in reviews.toml"
    )
    parser.add_argument(
        "revision",
        nargs="?",
        default="HEAD",
        metavar="<sha>",
        help="The commit to review (default: HEAD); uncommitted work is never reviewed",
    )
    parser.add_argument(
        "--base",
        metavar="<sha>",
        help="Compare with this commit instead of the default Base; "
        "the run never makes a Reviewed Commit",
    )
    parser.add_argument(
        "--target",
        metavar="<name>",
        help="Run only this Target's reviews; the run is printed, never stored",
    )
    parser.add_argument(
        "--json", action="store_true", help="Print the Review Run as JSON (not with --status)"
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--verify",
        action="store_true",
        help="Re-check the open findings of the latest discovery Review Run of <sha> or an "
        "ancestor; add no finding",
    )
    mode.add_argument(
        "--status",
        action="store_true",
        help="Print whether <sha> is a Reviewed Commit; exit 0 if it is, 1 if not",
    )
    parser.add_argument(
        "--waive",
        nargs=2,
        action="append",
        default=[],
        metavar=("<finding-id>", "<justification>"),
        help="With --verify: propose waiving an open finding; the Reviewer accepts or refuses "
        "it. Repeatable",
    )


def _add_commit_subparsers(sub) -> None:
    """Add the commands that measure or review one commit."""
    _add_measure_subparser(sub)
    _add_review_subparser(sub)


_ENTER_HELP = (
    "From a host shell, open a shell in the Sandbox or run `-- <cmd>` in it; "
    "in T3 Code, use a thread's terminal"
)


def _add_session_subparser(sub) -> None:
    """Add lifecycle controls for the Sandbox."""

    session_p = sub.add_parser("session", help="Start, enter, pair, refresh, or stop the Sandbox")
    session_sub = session_p.add_subparsers(
        dest="session_command", metavar="{up,enter,pair,down,status,validate,refresh}"
    )
    up_p = session_sub.add_parser("up", help="Create or start the Sandbox (default subcommand)")
    up_p.add_argument(
        "--rebuild",
        action="store_true",
        help="Remove an existing container first, then recreate it",
    )
    up_p.add_argument(
        "--no-ui",
        action="store_true",
        help="Start the Sandbox without T3 Code, its relay, the Dashboard and a pairing link",
    )
    session_sub.add_parser("pair", help="Print a new T3 Code pairing link for the running Sandbox")
    enter_p = session_sub.add_parser("enter", help=_ENTER_HELP)
    enter_p.add_argument(
        "exec_cmd",
        nargs=argparse.REMAINDER,
        help="Optional command, e.g. `booley session enter -- booley doctor`",
    )
    session_sub.add_parser("down", help="Stop and remove the Sandbox")
    session_sub.add_parser("status", help="Print running/stopped/absent, or a pending recovery")
    session_sub.add_parser("validate", help="Validate the host-issued Sandbox specification")
    prepare_p = session_sub.add_parser("prepare")
    # An earlier spec's flag: accepted without the alias warning, as prepare only refuses.
    prepare_p.add_argument("--project-root", help=argparse.SUPPRESS)
    session_sub.add_parser(
        "refresh",
        help="Rebuild the configured image from current Booley sources, recreate the session "
        "and re-apply Project Initialization without rewriting tracked files",
    )


def _add_shell_subparser(sub) -> None:
    """Add the deliberately undocumented host debugging shell."""
    # `booley shell` is deliberately undocumented (no `help=`, left out of
    # the grouped top-level listing): a host-side debugging hatch, kept working but out
    # of the advertised Sandbox workflow.
    shell_p = sub.add_parser(
        "shell",
        description="Open an interactive shell in a fresh sandbox container "
        "(worktree at /work); or run a one-off command with `-- <cmd>`",
    )
    shell_p.add_argument(
        "--net",
        action="store_true",
        help="Enable network egress (via the Booley proxy). Off by default: "
        "the shell runs offline, like the Sandbox.",
    )
    shell_p.add_argument(
        "shell_cmd",
        nargs=argparse.REMAINDER,
        help="Optional command to run non-interactively, e.g. "
        "`booley shell -- verilator --version`. Omit for an interactive shell.",
    )


def _add_setup_subparser(sub) -> None:
    """Add the Project Setup group (read-only repository scan)."""
    help_text = "Inspect a repository for Project Setup"
    setup_p = sub.add_parser("setup", help=help_text, description=f"{help_text}.")
    setup_sub = setup_p.add_subparsers(dest="setup_command", required=True)
    scan_help = "Print Project Setup candidates from this Git repository's files as JSON"
    setup_sub.add_parser("scan", help=scan_help, description=f"{scan_help}. It writes nothing.")


def _add_utility_subparsers(sub) -> None:
    """Add host utilities, setup commands, and direct Flow commands."""
    _add_cheat_subparser(sub)

    from booley.eda import cli as eda_cli

    eda_cli.add_subparser(sub)
    _add_auth_subparser(sub)
    _add_doctor_subparser(sub)
    _add_host_subparser(sub)
    _add_bootstrap_subparser(sub)
    _add_init_subparser(sub)
    _add_setup_subparser(sub)
    _add_flow_subparser(sub)
    _add_specialist_subparser(sub)
    _add_commit_subparsers(sub)
    _add_targets_subparser(sub)
    resources_cli.add_subparser(sub)
    coverage_cli.add_subparser(sub)

    # Skill adapters stay registered; top-level help advertises human commands only.
    cleanup_cli.add_subparser(sub)
    project_inventory_cli.add_subparser(sub)
    upgrade_cli.add_subparser(sub)
    _add_session_subparser(sub)
    _add_shell_subparser(sub)


def _cmd_dashboard(args: argparse.Namespace, project_root: Path) -> int:
    from booley.core.sandbox_layout import DASHBOARD_PORT
    from booley.harness.dashboard.web import serve

    return serve(project_root, args.port or DASHBOARD_PORT)


def _add_targets_subparser(sub) -> None:
    """Add the `booley targets` subparser (Target listing)."""
    # The positional does double duty: a glob (contains * ? [) filters the
    # listing, anything else selects one Target for the resolved detail view.
    targets_p = sub.add_parser(
        "targets", help="List or filter .core Targets; full detail resolution requires the Sandbox"
    )
    targets_p.add_argument(
        "selector",
        nargs="?",
        default=None,
        metavar="NAME|GLOB",
        help="Target to detail (bare name or vlnv#name), or a glob like "
        "'soc*' to filter the listing",
    )
    # --for is the advertised spelling; --for-flow stays as a long-form alias.
    targets_p.add_argument(
        "--for",
        "--for-flow",
        dest="for_flow",
        metavar="FLOW",
        default=None,
        help="Only Targets this Booley Flow could drive (synth, fpga, sim, lint)",
    )
    targets_p.add_argument(
        "--json",
        action="store_true",
        help="Machine-readable output (same data as the listing/detail view)",
    )
    targets_p.add_argument(
        "--files",
        action="store_true",
        help="List all resolved file paths in the single-Target detail view (no truncation)",
    )


def _normalize_project_options(parser, args) -> None:
    from booley.flows.cli_selection import collect_project_selection

    collect_project_selection(parser, args)
    if hasattr(args, "_cli_selection") and (
        _command_project_binding(args.command, args) is ProjectBinding.INDEPENDENT
    ):
        parser.error(f"--project is unsupported for {args.command}")
    _extract_endpoint_selection(parser, args)


def _normalize_args(
    parser: argparse.ArgumentParser, args: argparse.Namespace
) -> argparse.Namespace:
    """Answer a bare `booley` with the help; the host adds a getting-started hint."""
    if args.command is None:
        parser.print_help()
        if not runtime_context.inside_session_runtime():
            getting_started = (
                "Getting started: run `booley bootstrap`, then `booley init` in your RTL "
                "repo, then `booley session up`; open the pairing link it prints and work in "
                "a T3 Code thread. "
                f"See `booley --help` and {docs_url('SETUP.md')}"
            )
            print("\n" + "\n".join(_wrap(getting_started, _help_width())))
        parser.exit(0)

    _normalize_project_options(parser, args)
    _validate_doctor_args(parser, args)

    return args


def _validate_doctor_args(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    """Reject incomplete Doctor automation profiles at the CLI boundary."""
    if (
        args.command == "doctor"
        and getattr(args, "skip_agent_checks", False)
        and not getattr(args, "deep", False)
    ):
        parser.error("--skip-agent-checks requires --deep")


def _global_options_parser() -> argparse.ArgumentParser:
    """Read root options without actions that print help or inspect a Project."""
    parser = argparse.ArgumentParser(add_help=False, exit_on_error=False)
    parser.add_argument("--project", "-C")
    parser.add_argument("--help", "-h", "--version", action="store_true")
    return parser


def _argv_command_index(argv: list[str], globals_parser: argparse.ArgumentParser) -> int | None:
    """Find the command word's index after a valid global prefix, leaving its tail opaque.

    Parse each candidate's prefix so variable-arity options cannot consume the
    command. A required option value must be supplied before that boundary.
    """
    commands = set(COMMAND_LOCATIONS) | set(RETIRED_COMMAND_POINTERS)
    for index, word in enumerate(argv):
        if word not in commands:
            continue
        prefix = argv[:index]
        if prefix and prefix[-1] == "--":
            prefix = prefix[:-1]
        try:
            options, unknown = globals_parser.parse_known_args(prefix)
        except argparse.ArgumentError:
            continue
        if not unknown:
            return None if options.help else index
    return None


def _parse_cli() -> argparse.Namespace:
    """Parse CLI args with subcommands."""
    _force_utf8()
    # No Project is selected yet: the ambient flags decide only what help shows and
    # which command words parse; dispatch validates the selected Project.
    parser = _build_parser(readable_features())
    argv = sys.argv[1:]
    command_index = _argv_command_index(argv, _global_options_parser())
    command = None if command_index is None else argv[command_index]
    if command in RETIRED_COMMAND_POINTERS:
        parser.exit(2, RETIRED_COMMAND_POINTERS[command] + "\n")
    args = parser.parse_args(argv)
    if args.command == "help":
        parser.print_help()
        parser.exit()
    return _normalize_args(parser, args)


def _cheat_lists_sections(args: argparse.Namespace) -> bool:
    """Recognize the Project-independent section index, explicit or default."""
    return getattr(args, "list", False) or (
        not getattr(args, "all", False)
        and not any(getattr(args, slug, False) for slug in cheatsheet.section_slugs())
    )


# Stands for the raw metrics listing while `render` wraps the prose around it.
_METRICS_PLACEHOLDER = "METRICSLISTING"
_METRICS_BLOCK = re.compile(
    r"<!-- BEGIN GENERATED: metrics -->.*?<!-- END GENERATED: metrics -->", re.DOTALL
)


def _cheat_metrics_listing(args: argparse.Namespace, project_root: Path | None) -> str | None:
    """The live metrics listing when ``--metrics`` asks for it, else ``None``.

    Raises ``FuseSocError``, ``OSError`` or ``ValueError`` when it cannot be built.
    """
    if not getattr(args, "metrics", False):
        return None
    from booley.measurement import metrics_listing

    assert project_root is not None, "`cheat --metrics` is bound to a Project"
    return metrics_listing.render_metrics_listing(project_root)


def _cmd_cheat(args: argparse.Namespace, project_root: Path | None) -> int:
    if _cheat_lists_sections(args):
        print("\n".join(cheatsheet.render_index(width_budget())))
        print(
            "\nExample: booley cheat --commands --project-files\n"
            "Use booley cheat --all for the whole cheatsheet."
        )
        return 0

    cs = cheatsheet_path()
    if not cs.exists():
        print("cheatsheet not found", file=sys.stderr)
        return 1
    text = cs.read_text(encoding="utf-8")
    from booley.targets.domain import FuseSocError

    try:
        listing = _cheat_metrics_listing(args, project_root)
    except (FuseSocError, OSError, ValueError) as exc:
        print(f"ERROR: cannot list metrics: {exc}", file=sys.stderr)
        return 2
    if listing is not None:
        text = _METRICS_BLOCK.sub(_METRICS_PLACEHOLDER, text)

    # Narrow to the requested sections; --all keeps the whole sheet.
    text = cheatsheet.select(
        text,
        []
        if getattr(args, "all", False)
        else [slug for slug in cheatsheet.section_slugs() if getattr(args, slug, False)],
    )

    # Drop the HTML-comment markers so they don't reach the terminal.
    text = "\n".join(ln for ln in text.splitlines() if not ln.strip().startswith("<!--"))

    from booley.harness.render_md import render

    rendered = render(text, width=width_budget())
    # The listing is TOML, not prose: it is never wrapped or inline-formatted.
    print(rendered if listing is None else rendered.replace(_METRICS_PLACEHOLDER, listing), end="")
    return 0


def _report_session_health(
    project_root: Path, *, startup_due_reason: str | None = None, started: bool = True
) -> None:
    """Surface the result, or the scheduled check, after Sandbox start."""
    from booley.runtime import health, health_presentation

    due_reason = startup_due_reason or health.due_reason(project_root)
    if due_reason is not None:
        timing = "from before startup " if started else ""
        print(
            f"Automatic Doctor is {'running' if started else 'due'} in the Sandbox ({due_reason}); "
            f"persisted findings {timing}will not be reported as current.",
            file=sys.stderr,
        )
        return
    snapshot = health.consume_changed_snapshot(project_root, channel="session-up")
    if snapshot is not None:
        prefix = "" if snapshot.assessment.clean else "warning: "
        print(f"{prefix}{health_presentation.brief_message(snapshot)}", file=sys.stderr)
        return


def _session_up(args: argparse.Namespace, project_root: Path) -> int:
    """Create or resume the headless Sandbox."""
    from booley.runtime import health
    from booley.runtime import session as sr

    _report_upgrade_before_session(project_root)
    startup_due_reason = health.due_reason(project_root)
    result = sr.ensure(
        project_root,
        rebuild=getattr(args, "rebuild", False),
        ui=not getattr(args, "no_ui", False),
        before_stop=_warn_standalone_jobs,
    )
    name = result.name
    _report_session_health(
        project_root, startup_due_reason=startup_due_reason, started=result.started
    )
    from booley.harness.doctor_deep import observe_deep_status

    print(observe_deep_status(project_root, container=name).render())
    print(f"Sandbox ready: {name}")
    if result.relay is not None:
        _report_relay(result.relay)
        _report_pairing(name, result.relay.port)
        print(
            "  work in a T3 Code thread and its terminal; from a host shell: booley session enter"
        )
    else:
        print("  enter it with: booley session enter")
    return 0


def _print_pairing(link: PairingLink) -> None:
    """Print a pairing link, which holds a one-time token."""
    from booley.runtime.session import PAIRING_TTL

    print(f"  pair a browser (link valid {PAIRING_TTL}): {link.url}")


def _report_pairing(name: str, port: int) -> None:
    """Print a pairing link; the Sandbox is up either way, so a failure only warns."""
    from booley.runtime import session as sr

    try:
        _print_pairing(sr.create_pairing_link(name, port))
    except sr.SessionError as exc:
        print(f"warning: no T3 Code pairing link: {exc}", file=sys.stderr)


def _report_relay(relay: RelayStart) -> None:
    """Print the host address of the T3 Code relay, warning when its port moved."""
    if relay.moved_from is not None:
        print(
            f"warning: 127.0.0.1:{relay.moved_from} is held by another process; the T3 Code "
            f"relay moved to 127.0.0.1:{relay.port}, so paired browsers must pair again.",
            file=sys.stderr,
        )
    print(f"  T3 Code relay: 127.0.0.1:{relay.port}")


def _report_upgrade_before_session(project_root: Path) -> None:
    """Observe host version state and advise before starting a Sandbox."""
    # Imported before the `try` so an import failure is not swallowed as advisory noise.
    from booley.harness import upgrade_review

    try:
        status = upgrade_review.observe(BooleyPaths.from_ambient(project_root).common_dir)
    except Exception:  # noqa: BLE001 — advisory state must never block Session startup
        return
    if status.condition is upgrade_review.ReviewCondition.CURRENT:
        return
    print(f"warning: {upgrade_cli.render_status(status)}", file=sys.stderr)


def _session_refresh(args: argparse.Namespace, project_root: Path) -> int:
    """Reconcile the Sandbox Image and replace its Sandbox."""
    from booley.harness.session_refresh import refresh
    from booley.harness.setup.common import configure_progress_output
    from booley.runtime import health

    configure_progress_output()

    verbose = getattr(args, "verbose", False)
    result = refresh(project_root, verbose=verbose, before_stop=_warn_standalone_jobs)
    _report_session_health(project_root, startup_due_reason=health.due_reason(project_root))
    print(result.message)
    return 0


def _session_enter(args: argparse.Namespace, project_root: Path) -> int:
    from booley.runtime import session as sr

    raw = list(getattr(args, "exec_cmd", []) or [])
    if raw and raw[0] == "--":
        raw = raw[1:]
    try:
        return sr.enter(
            project_root,
            raw or None,
            tty=sys.stdin.isatty() and sys.stdout.isatty(),
            cwd=getattr(args, "_session_cwd", None),
        )
    except KeyboardInterrupt:
        print("interrupted; session enter cancelled", file=sys.stderr)
        raise _CancelledRun from None


def _warn_standalone_jobs(sandbox: Sandbox | None) -> None:
    """Tell the user which Standalone Jobs die with the Sandbox about to be stopped."""
    from booley.harness.sandbox_stop_warning import standalone_job_warnings

    for line in standalone_job_warnings(sandbox):
        print(line, file=sys.stderr)


def _session_down(_args: argparse.Namespace, project_root: Path) -> int:
    from booley.runtime import session as sr

    result = sr.down(project_root, before_stop=_warn_standalone_jobs)
    if result:
        details = []
        if result.headless:
            details.append(f"removed {sr.session_container_name(project_root)}")
        if result.t3_relay:
            details.append("stopped the T3 Code relay")
        print("; ".join(details) or "removed Sandbox resources")
    else:
        print("no Sandbox container for this Project")
    return 0


def _session_status(_args: argparse.Namespace, project_root: Path) -> int:
    from booley.runtime import session as sr

    print(sr.status(project_root))
    ui = sr.ui_status(project_root)
    if ui is not None:
        print(ui)
    return 0


def _session_pair(_args: argparse.Namespace, project_root: Path) -> int:
    from booley.runtime import session as sr

    _print_pairing(sr.pairing_link(project_root))
    return 0


def _session_validate(_args: argparse.Namespace, project_root: Path) -> int:
    from booley.runtime import session as sr

    print(sr.validate(project_root))
    return 0


def _cmd_session(args: argparse.Namespace, project_root: Path) -> int:
    """Drive the Sandbox lifecycle (``booley session``)."""
    from booley.runtime import session as sr
    from booley.runtime.images import DockerCapacityError

    handlers: dict[str, Callable[[argparse.Namespace, Path], int]] = {
        "up": _session_up,
        "enter": _session_enter,
        "pair": _session_pair,
        "down": _session_down,
        "status": _session_status,
        "validate": _session_validate,
        "refresh": _session_refresh,
    }
    sub = getattr(args, "session_command", None) or "up"
    handler = handlers.get(sub)
    if handler is None:
        print(f"ERROR: unknown session subcommand {sub!r}", file=sys.stderr)
        return 2
    try:
        return handler(args, project_root)
    except DockerCapacityError as exc:
        print(f"ERROR: image-capacity: {exc}", file=sys.stderr)
        return 2
    except sr.SessionError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    except FileNotFoundError:
        print("ERROR: docker not found on PATH.", file=sys.stderr)
        return 2
    except LifecycleLockError:
        raise
    except RuntimeError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2


def _shell_sandbox_limit_error(project_root: Path) -> str | None:
    """Validate raw ``[sandbox]`` memory/swap limits before shell defaults apply."""
    from booley.audit import resource_policy
    from booley.core.config_paths import resolve_toml

    problems = resource_policy.sandbox_limit_problems_in_file(
        resolve_toml(project_root / BOOLEY_DIR_NAME)
    )
    return "; ".join(msg for msg, _fix in problems) if problems else None


def _set_shell_memory_swap(docker_cfg: DockerSandboxConfig, swap: str) -> str | None:
    """Set the shell container's ``--memory-swap``; return an error message when it cannot."""
    from booley.audit import resource_policy
    from booley.runtime.images import DockerImageError, probe_docker_host_memory

    try:
        host = probe_docker_host_memory(docker_cfg.image)
    except DockerImageError as exc:
        return str(exc)
    docker_cfg.memory_swap = resource_policy.memory_swap_limit(
        docker_cfg.memory_limit, swap, host.swap_bytes
    )
    return None


def _verify_shell_docker(
    docker_cfg: DockerSandboxConfig, swap: str, project_root: Path
) -> str | None:
    """Validate ``[sandbox]`` limits, verify Docker, and compute ``--memory-swap``."""
    return (
        _shell_sandbox_limit_error(project_root)
        or docker_cfg.verify()
        or _set_shell_memory_swap(docker_cfg, swap)
    )


def _cmd_shell(args: argparse.Namespace, project_root: Path) -> int:
    """Open an interactive shell (or run a one-off command) in a fresh sandbox.

    A **host** command by design: it spawns a throwaway `booley-sandbox`
    container with the worktree bind-mounted at `/work` and the same security /
    resource flags as the MCP-tool-call path, so a host-side agent (or a person) can
    poke at the toolchain during setup without starting a full Sandbox. It cannot run
    inside the sandbox — the container has no Docker access.
    """
    if runtime_context.inside_session_runtime():
        print(
            "ERROR: `booley shell` cannot run inside the Booley container.\n\n"
            "  The sandbox has no Docker access by design, so it "
            "cannot spawn\n  another container. You are already inside a sandbox "
            "— just use this shell.\n"
            "  Run `booley shell` from a HOST terminal to get a fresh sandbox.",
            file=sys.stderr,
        )
        return 2

    from booley.config.agent import get_agent_settings, load_agent_settings
    from booley.harness.sandbox import DockerRunner, DockerSandboxConfig

    # Load the project's booley.toml ([sandbox].image, memory, ...) — without
    # this the lazy default config silently spawns the base image even when
    # the project configured a custom one. Early setup (no booley.toml yet)
    # still gets a shell on the defaults.
    try:
        load_agent_settings(project_root)
    except (OSError, ValueError, RuntimeError) as exc:
        # RuntimeError covers BackendConfigError (invalid [agent] or [models] /
        # sandbox mode) — mirror doctor, which warns-and-defaults rather than
        # tracebacking a `booley shell` on a fixable toml typo.
        print(
            f"warning: could not load project config ({exc}); using sandbox defaults",
            file=sys.stderr,
        )

    try:
        cfg = get_agent_settings()
    except RuntimeError as exc:  # BackendConfigError, e.g. BOOLEY_AGENT_APP=auto on the host
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    docker_cfg = DockerSandboxConfig(
        image=cfg.sandbox.image,
        needs_network=bool(getattr(args, "net", False)),
        # Generous ceiling: this is a human/agent poking at real EDA tools,
        # not a metered MCP tool call. A project that declared its own
        # [sandbox].memory (e.g. a 415K-LOC core whose sv2v pass brushes 4g)
        # gets that limit here too — the shell must not be tighter than the
        # Sandbox the same Flows and Specialists normally run in.
        memory_limit=cfg.sandbox.memory or "4g",
    )
    err = _verify_shell_docker(docker_cfg, cfg.sandbox.swap, project_root)
    if err:
        print(f"ERROR: {err}", file=sys.stderr)
        return 2

    # Strip an optional leading `--` separator: `booley shell -- cmd` and
    # `booley shell cmd` both mean "run cmd".
    raw = list(getattr(args, "shell_cmd", []) or [])
    if raw and raw[0] == "--":
        raw = raw[1:]

    is_interactive = not raw
    payload = raw if raw else ["/bin/bash", "-l"]
    # Only allocate a TTY when both ends are real terminals; `-t` on a pipe
    # (e.g. an agent capturing output) fails with "the input device is not a TTY".
    tty = is_interactive and sys.stdin.isatty() and sys.stdout.isatty()

    runner = DockerRunner(docker_cfg, project_root)
    argv = runner.ephemeral_argv(payload, tty=tty)
    try:
        return subprocess.run(argv, check=False).returncode
    except FileNotFoundError:
        print("ERROR: docker not found on PATH.", file=sys.stderr)
        return 2
    finally:
        runner.cleanup_ephemeral()


def _discover_project_mcp_tools(project_root: Path) -> list[McpToolInfo]:
    """All MCP endpoints visible to the diagnostic CLI commands.

    Discovery is deliberately unfiltered so the diagnostic commands work while
    a project is being configured.
    """
    from booley.mcp.registry import discover_mcp_tools

    return discover_mcp_tools(
        project_mcp_tools_dir=booley_dir_parts.MCP_TOOLS.under(
            Path(os.path.normpath(project_root.absolute())) / BOOLEY_DIR_NAME
        )
    )


def _load_mcp_tool_class(info: McpToolInfo) -> type | None:
    """Import the module behind a discovered endpoint.

    Built-in paths include their canonical package. Project-defined endpoints
    are absolute files below ``.booley/config/mcp_tools``.
    """
    import importlib
    import importlib.util

    from booley.flows.base import BooleyFlow, BuiltinFlow
    from booley.mcp.base import McpTool

    path = Path(info.path)
    if path.is_absolute():
        spec = importlib.util.spec_from_file_location(f"booley_custom_tools.{path.stem}", path)
        if spec is None or spec.loader is None:
            return None
        module = importlib.util.module_from_spec(spec)
        sys.modules[module.__name__] = module
        spec.loader.exec_module(module)
    else:
        package = path.parent.as_posix().replace("/", ".")
        module = importlib.import_module(f"booley.{package}.{path.stem}")

    for obj in vars(module).values():
        if (
            isinstance(obj, type)
            and issubclass(obj, (McpTool, BooleyFlow, BuiltinFlow))
            and obj is not McpTool
            and getattr(obj, "name", "") == info.name
        ):
            return obj
    return None


def _flow_listing(flows: list[McpToolInfo]) -> str:
    """Render available Flows for the CLI."""
    from booley.mcp.registry import flow_blurb
    from booley.presentation import colors

    if not flows:
        return "  (none discovered)"
    rows = [
        [colors.accent(flow.name), flow_blurb(flow.description)]
        for flow in sorted(flows, key=lambda item: item.name)
    ]
    return "\n".join(render_table(["Name", "Description"], rows, width=width_budget()))


def _retired_specialist_hint(raw_name: object) -> str | None:
    """Return the replacement Flow hint for a statically retired Specialist name."""
    from booley.targets.flow_names import RETIRED_SPECIALIST_TO_FLOW

    if isinstance(raw_name, str) and (flow := RETIRED_SPECIALIST_TO_FLOW.get(raw_name)):
        return f"Use booley flow {flow}."
    return None


def _host_retired_specialist_error(command: str, args: argparse.Namespace) -> str | None:
    """Refuse statically retired Specialist names on the host before the Sandbox venue gate."""
    if command != "specialist" or runtime_context.inside_session_runtime():
        return None
    raw_name = getattr(args, "endpoint_name", None)
    if hint := _retired_specialist_hint(raw_name):
        return f"ERROR: {raw_name!r} is not a specialist for booley specialist. {hint}"
    return None


def _select_endpoint(args, endpoints: list[McpToolInfo], kind: str) -> McpToolInfo | int:
    """List or select a registered endpoint, with wrong-command guidance."""
    from booley.presentation import colors

    choices = [item for item in endpoints if item.kind == kind]
    heading = "Flows" if kind == "flow" else "Specialists"
    raw_name = getattr(args, "endpoint_name", None)
    if raw_name is None:
        print(f"{section_header(f'Available {heading}')}\n{_flow_listing(choices)}")
        return 0
    info = next((item for item in choices if item.name == raw_name), None)
    if info is not None:
        return info
    if _endpoint_help_candidate(args):
        _enforce_runtime_location(args.command)
    other = next((item for item in endpoints if item.name == raw_name), None)
    suggestion = f" Use booley {other.kind} {other.name}." if other is not None else ""
    if other is None and (hint := _retired_specialist_hint(raw_name)):
        suggestion = f" {hint}"
    # Colour follows stdout, so the stderr listing is printed plain.
    listing = colors.strip_ansi(f"Available {heading}\n{_flow_listing(choices)}")
    print(
        f"ERROR: {raw_name!r} is not a {kind} for booley {kind}.{suggestion}\n\n{listing}",
        file=sys.stderr,
    )
    return 2


def _endpoint_help_candidate(args: argparse.Namespace) -> bool:
    """Recognize help-looking syntax; the real parser decides its meaning."""
    if args.command not in {"flow", "specialist"} or not args.endpoint_name:
        return False
    return any(
        word.startswith("--h")
        or (word.startswith("-") and not word.startswith("--") and "h" in word[1:])
        for word in args.endpoint_args
    )


class _CancelledRun(KeyboardInterrupt):
    """A Ctrl-C the command already reported."""


def _quiet_keyboard_interrupt(
    previous: Callable[[type[BaseException], BaseException, TracebackType | None], object],
) -> Callable[[type[BaseException], BaseException, TracebackType | None], None]:
    """Return an excepthook that drops ``KeyboardInterrupt`` and delegates everything else."""

    def hook(exc_type: type[BaseException], exc: BaseException, tb: TracebackType | None) -> None:
        if not issubclass(exc_type, KeyboardInterrupt):
            previous(exc_type, exc, tb)

    return hook


def _endpoint_argv(args: argparse.Namespace) -> list[str]:
    argv = list(getattr(args, "endpoint_args", []) or [])
    return argv[1:] if argv and argv[0] == "--" else argv


def _dispatch_endpoint(args, info: McpToolInfo, project_root: Path) -> int:
    """Dispatch a Flow or Specialist through its execution adapter.

    A shell run is a Standalone Job: it gets a Job record and a ``job.log`` copy of its output.
    """
    from booley.harness.standalone_job import StandaloneJob, checkout_report_root

    try:
        endpoint_cls = _load_mcp_tool_class(info)
    except Exception as exc:  # noqa: BLE001 — report failures at the Project plugin boundary
        print(
            f"ERROR: could not load endpoint {info.name!r} from {info.path}: {exc}",
            file=sys.stderr,
        )
        return 2
    if endpoint_cls is None:
        print(f"ERROR: could not load endpoint {info.name!r} from {info.path}.", file=sys.stderr)
        return 2
    argv = _endpoint_argv(args)
    # Prepared before the endpoint exists: it reads BOOLEY_RUN_ID as its invocation identity.
    job = StandaloneJob.prepare(
        project_root,
        info.name,
        ["booley", args.command, info.name, *argv],
        report_root=checkout_report_root(project_root),
    )
    try:
        endpoint = endpoint_cls()
        if _endpoint_help_candidate(args):
            from booley.harness.endpoint_help import supports_shared_cli, try_render_help

            if supports_shared_cli(endpoint):
                selected = getattr(args, "_cli_endpoint_project", None)
                try_render_help(endpoint, argv, selected)
            elif not runtime_context.inside_session_runtime():
                print(
                    "ERROR: host help requires the shared CLI; inspect this custom command inside the Sandbox.",
                    file=sys.stderr,
                )
                return 2
            # A custom endpoint prints its own help: not a run.
            elif job is not None:
                job.discard()
                job = None
            _enforce_runtime_location(args.command)
            runtime_context.ensure_proxy_env()
        if job is None:
            return _invoke_endpoint(endpoint, argv, args, project_root)
        try:
            return job.run(lambda: _invoke_endpoint(endpoint, argv, args, project_root))
        except KeyboardInterrupt:
            # The Job runner records a started run as cancelled with exit 130 (when it can).
            print("interrupted; run cancelled", file=sys.stderr)
            raise _CancelledRun from None
    finally:
        if job is not None:
            job.discard()


def _cmd_flow(args: argparse.Namespace, project_root: Path) -> int:
    """Run a deterministic Flow through its existing entry point."""
    info = _select_endpoint(args, _discover_project_mcp_tools(project_root), "flow")
    return info if isinstance(info, int) else _dispatch_endpoint(args, info, project_root)


def _cmd_specialist(args: argparse.Namespace, project_root: Path) -> int:
    """Run a visible Specialist through its existing entry point."""
    from booley.mcp.endpoint_config import get_endpoint_config
    from booley.mcp.registry import discover_mcp_tools

    config, flows = get_endpoint_config(project_root)
    try:
        project_tools = BooleyPaths.for_checkout(project_root).path(booley_dir_parts.MCP_TOOLS)
    except FileNotFoundError:
        project_tools = None
    endpoints = discover_mcp_tools(
        project_mcp_tools_dir=project_tools, specialist_config=config, flow_config=flows
    )
    info = _select_endpoint(args, endpoints, "specialist")
    return info if isinstance(info, int) else _dispatch_endpoint(args, info, project_root)


def _target_detail_payload(
    project_root: Path, selector: str, *, as_json: bool, show_files: bool = False
) -> TargetDetailPayload:
    """Resolve Target detail in-Sandbox, or return actionable host metadata."""
    from booley.flows.synth.recipe import synth_target_tools
    from booley.targets import target_surface

    inside_runtime = runtime_context.inside_session_runtime()
    payload = target_surface.detail_payload(
        project_root, selector, resolve=inside_runtime, synth_tools=synth_target_tools
    )
    if inside_runtime:
        return payload
    if any("FuseSoC rejects this .core" in warning for warning in payload["warnings"]):
        payload["resolved_error"] = payload["warnings"][0]
        return payload
    command = ["booley", "session", "enter", "--", "booley", "targets", selector]
    if show_files:
        command.append("--files")
    if as_json:
        command.append("--json")
    payload["resolved_error"] = "detailed Target resolution requires the Sandbox"
    payload["resolution_command"] = shlex.join(command)
    return payload


def _cmd_targets_detail(
    project_root: Path, selector: str, *, for_flow: str | None, as_json: bool, show_files: bool
) -> int:
    import json as _json

    from booley.harness import targets_view
    from booley.targets.domain import FuseSocError

    if for_flow:
        print(
            "ERROR: --for filters the listing; it cannot combine with a single-Target detail view.",
            file=sys.stderr,
        )
        return 2
    try:
        payload = _target_detail_payload(
            project_root, selector, as_json=as_json, show_files=show_files
        )
    except FuseSocError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    print(
        _json.dumps(payload, indent=2)
        if as_json
        else targets_view.render_detail(payload, show_files=show_files)
    )
    return 0


def _cmd_targets(args: argparse.Namespace, project_root: Path) -> int:
    """List the project's ``.core`` Targets, or detail one: `booley targets`.

    Pure ``.core``-YAML enumeration works on either side of the Sandbox
    boundary. Single-Target resolution runs only inside the Sandbox;
    host detail degrades to the cheap half with an entry command.
    """
    import json as _json

    from booley.flows.synth.recipe import synth_target_tools
    from booley.harness import targets_view
    from booley.targets import target_surface
    from booley.targets.domain import FuseSocError

    selector: str | None = getattr(args, "selector", None)
    for_flow: str | None = getattr(args, "for_flow", None)
    as_json: bool = getattr(args, "json", False)
    show_files: bool = getattr(args, "files", False)

    if selector and not target_surface.is_glob(selector):
        return _cmd_targets_detail(
            project_root, selector, for_flow=for_flow, as_json=as_json, show_files=show_files
        )

    if show_files:
        print("ERROR: --files requires a single-Target detail view.", file=sys.stderr)
        return 2

    try:
        surface = target_surface.collect_surface(project_root)
        nothing_authored = not surface.groups and not surface.warnings
        surface = target_surface.filter_surface(surface, for_flow=for_flow, glob=selector)
    except FuseSocError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    except ValueError as exc:  # --for names a non-Target-aware endpoint
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    payload = target_surface.surface_payload(surface, project_root, synth_tools=synth_target_tools)
    if as_json:
        print(_json.dumps(payload, indent=2))
    elif nothing_authored:
        print("no .core Targets authored yet")
    else:
        print(targets_view.render_listing(payload))
    return 0


def _measure_commit(args: argparse.Namespace, project_root: Path) -> int:
    """`booley measure [<sha>]`: measure one commit as a Standalone Job."""
    from booley.harness.measure_command import MeasureRequest, run_measure

    shown = [args.revision] if args.revision != "HEAD" else []
    if args.base is not None:
        shown += ["--base", args.base]
    if args.target is not None:
        shown += ["--target", args.target]
    shown += ["--all"] * args.all + ["--again"] * args.again + ["--json"] * args.json
    request = MeasureRequest(
        revision=args.revision,
        base=args.base,
        all_tables=args.all,
        again=args.again,
        as_json=args.json,
        argv=tuple(shown),
        target=args.target,
    )
    try:
        return run_measure(project_root, request)
    except KeyboardInterrupt:
        # The Job runner recorded the run as cancelled with exit 130.
        print("interrupted; measurement cancelled", file=sys.stderr)
        raise _CancelledRun from None


def _cmd_review(args: argparse.Namespace, project_root: Path) -> int:
    """`booley review`: run the Declared Reviews of a commit and store the Review Run."""
    from booley.harness.review_command import run_review
    from booley.harness.review_support import ReviewRequest

    request = ReviewRequest(
        args.revision,
        args.base,
        args.target,
        args.json,
        args.verify,
        args.status,
        tuple((finding_id, reason) for finding_id, reason in args.waive),
    )
    try:
        return run_review(project_root, request)
    except KeyboardInterrupt:  # Ctrl-C, or SIGTERM and SIGHUP turned into one
        print("interrupted; review cancelled", file=sys.stderr)
        raise _CancelledRun from None


def _cmd_measure(args: argparse.Namespace, project_root: Path) -> int:
    """`booley measure`: measure a commit, or with `--validate` read metrics.toml; run no Flow."""
    from booley.measurement.metrics_file import MetricsFileError, load_metrics_rules, table_header

    if not args.validate:
        return _measure_commit(args, project_root)
    if (
        args.revision != "HEAD"
        or args.base is not None
        or args.all
        or args.again
        or args.json
        or args.target is not None
    ):
        print(
            "ERROR: --validate checks the working tree's metrics.toml and takes no other option",
            file=sys.stderr,
        )
        return 2
    try:
        rules = load_metrics_rules(project_root)
    except MetricsFileError as exc:
        for error in exc.errors:
            print(error.render(), file=sys.stderr)
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    if not rules.path.exists():
        print(f"no metrics.toml in {rules.path.parent}: declares nothing")
    elif not rules.tables:
        print("metrics.toml is valid and declares no `[<target>.<flow>]` table")
    else:
        count = len(rules.tables)
        print(f"metrics.toml is valid: {count} table{'s' if count != 1 else ''}")
        for table in rules.tables:
            print(
                f"  {table_header(table.target, table.flow)} {len(table.bounds)} bounds, "
                f"{len(table.tracked)} tracked"
            )
        from booley.measurement.clock_prefixes import unreported_clock_warnings
        from booley.measurement.run_store import MeasurementStore

        store = MeasurementStore(BooleyPaths.for_checkout(project_root).common_dir)
        for warning in unreported_clock_warnings(rules.tables, store):
            print(f"warning: {warning}", file=sys.stderr)
    return 0


def _cmd_doctor(args: argparse.Namespace, project_root: Path) -> int:
    """Dispatch `booley doctor`; Doctor and its audits load only when it runs."""
    from booley.harness.doctor import run_doctor

    return run_doctor(args, project_root)


def _cmd_host(args: argparse.Namespace, project_root: Path) -> int:
    """Dispatch `booley host doctor`; its audits load only when it runs."""
    from booley.harness.host_doctor_cmd import run_host_doctor

    return run_host_doctor(args, project_root)


def _cmd_init(args: argparse.Namespace, project_root: Path) -> int:
    """Dispatch `booley init`; the init module loads only when it runs."""
    from booley.harness.init_cmd import run_init

    return run_init(args, project_root)


def _cmd_auth(args: argparse.Namespace, project_root: Path | None) -> int:
    """Dispatch `booley auth`; the auth module loads only when it runs."""
    from booley.harness.auth_cmd import run_auth

    return run_auth(args, project_root)


def _cmd_setup(_args: argparse.Namespace, project_root: Path) -> int:
    from booley.harness import setup_scan

    return setup_scan.run(project_root)


# Startup rule (enforced by tests/harness/test_cli_startup_imports.py): a module that only a
# handler needs is imported inside that handler, never at the top of this file. Top-level
# imports serve parser build, CLI normalization and dispatch, so `booley --help` and
# `--version` do not pay for commands they never run. Entries that name an imported module's
# function (`resources_cli.run`, ...) are fine: those modules also register their subparser.
_EARLY_COMMANDS: dict[str, Callable] = {
    "cheat": _cmd_cheat,
    "doctor": _cmd_doctor,
    "host": _cmd_host,
    "init": _cmd_init,
    "setup": _cmd_setup,
    "auth": _cmd_auth,
    "shell": _cmd_shell,
    "session": _cmd_session,
    "targets": _cmd_targets,
    "resources": resources_cli.run,
    "coverage": coverage_cli.run,
    "worktree": run_worktree,
    "dashboard": _cmd_dashboard,
    "flow": _cmd_flow,
    "specialist": _cmd_specialist,
    "measure": _cmd_measure,
    "review": _cmd_review,
    "cleanup": cleanup_cli.run,
    "upgrade": upgrade_cli.run,
}

from booley.eda import cli as _eda_cli


def _cmd_eda(args: argparse.Namespace, project_root: Path) -> int:
    from booley.harness import eda_view
    from booley.harness.eda_grants import COORDINATOR

    return _eda_cli.run(args, project_root, grant_mutator=COORDINATOR, record_view=eda_view)


_EARLY_COMMANDS["eda"] = _cmd_eda


def _handle_early_exits(args: argparse.Namespace, project_root: Path | None) -> int | None:
    """Dispatch non-run subcommands; returns exit code or None for 'run'."""
    handler = _EARLY_COMMANDS.get(args.command)
    if handler is not None:
        return handler(args, project_root)
    return None


def _reject_source_project_command(command: str, project_root: Path) -> int | None:
    """Reject Project commands in Booley's own source checkout."""
    if command_project_bindings()[command] in {
        ProjectBinding.INDEPENDENT,
        ProjectBinding.OPTIONAL,
    }:
        return None
    from booley.core.checkout_role import SourceCheckoutProjectError, require_project_checkout

    try:
        require_project_checkout(project_root)
    except SourceCheckoutProjectError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    return None


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------


# Runtime-location table: where each command may run.
# Container-only commands ARE the Booley workflow — they act on the Session
# Runtime. Host-only commands create/serve the container boundary itself.
# `doctor` checks the Project from inside the Sandbox; `host doctor` diagnoses the
# host from the host; `cheat` runs anywhere.
# `shell` needs host Docker too, but keeps its own tailored refusal in
# _cmd_shell ("you are already inside a sandbox — just use this shell").
_CONTAINER_ONLY_COMMANDS = frozenset(
    command
    for command, location in COMMAND_LOCATIONS.items()
    if location is CommandLocation.SESSION_RUNTIME
)
# `session` drives the Sandbox from outside it: it needs host Docker, and the
# sandbox has none. `init` is dual: on the host it is full Project
# setup; in a hand-written Sandbox it runs Project Initialization only, and a
# Booley-issued Sandbox refuses it (see `init_cmd.run_sandbox_init`).
_HOST_ONLY_COMMANDS = frozenset(
    command for command, location in COMMAND_LOCATIONS.items() if location is CommandLocation.HOST
)


def _enforce_runtime_location(command: str) -> None:
    """Refuse a command invoked on the wrong side of the container boundary.

    One chokepoint before runtime setup: Project validation may
    reject explicit Project-bound commands first. The venue refusal names
    the fix and precedes runtime mutation.
    """
    error: str | None = None
    location = COMMAND_LOCATIONS.get(command)
    if location is CommandLocation.SESSION_RUNTIME:
        argv = ["booley", *sys.argv[1:]]
        invocation = subprocess.list2cmdline(argv) if os.name == "nt" else shlex.join(argv)
        error = runtime_context.container_only_error(invocation)
    elif location is CommandLocation.HOST:
        error = runtime_context.host_only_error(f"booley {command}")
    if error is not None:
        print(error, file=sys.stderr)
        sys.exit(2)


def _host_install_authority_error(command: str | None) -> str | None:
    """Reject host lifecycle commands imported from a noncanonical installation."""
    host_install_governed = command in _HOST_ONLY_COMMANDS or (
        command == "init" and not runtime_context.inside_session_runtime()
    )
    # Bootstrap repairs the installation and `host doctor` reports it as a finding.
    if not host_install_governed or command in {"bootstrap", "host"}:
        return None
    from booley.runtime.host_install import host_install_error
    from booley.runtime.paths import skills_dir

    return host_install_error(skills_dir())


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
    if command == "init" or command in _DOCTOR_COMMANDS:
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
    if command in _DOCTOR_COMMANDS and _doctor_reports_layout_failure(project_root):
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
        if command not in _DOCTOR_COMMANDS or not local_symlink:
            raise
        present = True
    except BooleyLayoutError:
        if command in _DOCTOR_COMMANDS:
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

    if getattr(args, "command", None) == "cheat" and _cheat_lists_sections(args):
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
            if command == "init" or command in _DOCTOR_COMMANDS:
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


_PREPARE_REFUSAL = (
    "ERROR: VS Code Dev Containers is not a supported way into the Sandbox; on the host run "
    "`booley session up` and open the link it prints"
)


def _dispatch_main() -> int:
    """Parse CLI, handle early exits, and dispatch the selected command."""
    args = _parse_cli()
    command: str = args.command  # CLI normalization always supplies one

    # A devcontainer.json from an earlier release runs this as its host hook. Refused before any Project selection or
    # gate, so nothing on the host changes and the message is the same in any folder.
    if command == "session" and args.session_command == "prepare":
        print(_PREPARE_REFUSAL, file=sys.stderr)
        return 2

    if deleted_root := _deleted_session_down_root(command, args):
        # A deleted Project has no checkout to discover or guard; skipping discovery
        # here still runs the host-only and host-install gates.
        return _dispatch_selected(args, command, deleted_root)

    binding = _command_project_binding(command, args)
    project_root = _selected_project_root(command, args, binding)
    if binding not in {ProjectBinding.INDEPENDENT, ProjectBinding.OPTIONAL}:
        assert project_root is not None, "a Project-bound command resolves a Project Root"
        source_rejection = _reject_source_project_command(command, project_root)
        if source_rejection is not None:
            return source_rejection

    if command in {"session", "auth"} and not runtime_context.inside_session_runtime():
        project_root = _host_session_selection(command, args, project_root)

    if binding is ProjectBinding.REQUIRED:
        assert project_root is not None, "a REQUIRED command resolves a Project Root"
        _require_command_project(command, project_root)
    if project_root is not None and binding is not ProjectBinding.INDEPENDENT:
        _refuse_gated_command(command, project_root)

    return _dispatch_selected(args, command, project_root)


def _refuse_gated_command(command: str, project_root: Path) -> None:
    """Validate the selected Project's ``[features]`` and refuse a command it keeps off."""
    if command == "init" or command in _DOCTOR_COMMANDS:
        return  # Doctor reports an invalid table as a FAIL; init creates the Project.
    try:
        selected = enabled_features(project_root)
    except FeatureConfigError:
        raise
    except ValueError:
        return  # Unparsable booley.toml: the command's own loader reports it.
    if _gated_off(command, selected):
        _build_parser(selected).parse_args([command])  # argparse's own unknown-command exit


def _dispatch_selected(args: argparse.Namespace, command: str, project_root: Path | None) -> int:
    """Dispatch an already validated selection."""
    if retired_error := _host_retired_specialist_error(command, args):
        print(retired_error, file=sys.stderr)
        return 2
    if _endpoint_help_candidate(args):
        return _dispatch_help_candidate(args, project_root)
    # Read-only `booley auth --status` works inside a Sandbox to report in-Sandbox sign-in;
    # mutating `booley auth` commands remain host-only (`COMMAND_LOCATIONS["auth"]`).
    if not (
        command == "auth"
        and getattr(args, "status", False)
        and runtime_context.inside_session_runtime()
    ):
        _enforce_runtime_location(command)
        if authority_error := _host_install_authority_error(command):
            print(authority_error, file=sys.stderr)
            return 2
    if command == "bootstrap":
        from booley.harness.bootstrap_cli import run_bootstrap

        return run_bootstrap(args)
    if command == "projects":
        from booley.harness import projects_view
        from booley.runtime.session import keeper_operations

        return project_inventory_cli.run(
            args,
            keeper_operations=keeper_operations,
            leftovers_view=projects_view.render_leftovers,
        )

    # Project and runtime-location guards precede runtime mutation and screen clearing.
    # docker-exec entry drops the spec's remoteEnv — self-heal the proxy env
    # here so agents spawned below inherit a working egress path.
    try:
        if runtime_context.ensure_proxy_env():
            logger.debug("proxy env was absent in-container — defaulted to booley-proxy")
    except runtime_context.EgressModeError:
        # Doctor must still run to report the invalid declaration as a FAIL.
        if command not in _DOCTOR_COMMANDS:
            raise

    if _outer_endpoint_selection(args) and command in {"flow", "specialist"}:
        args._cli_endpoint_project = project_root
    early = _handle_early_exits(args, project_root)
    if early is not None:
        return early
    raise AssertionError(f"unhandled command: {command}")


def _dispatch_help_candidate(args: argparse.Namespace, project_root: Path | None) -> int:
    """Run endpoint help without execution-path runtime setup."""
    assert project_root is not None, "endpoint help applies to Project-bound commands"
    if _outer_endpoint_selection(args):
        args._cli_endpoint_project = project_root
    result = _handle_early_exits(args, project_root)
    assert result is not None, "endpoint help command has no handler"
    return result


def main() -> int:
    """Run the CLI with one rendering boundary for lifecycle contention."""
    from booley.core.booley_layout import BooleyLayoutError
    from booley.core.checkout_role import SourceCheckoutProjectError
    from booley.mcp.endpoint_config import EndpointConfigError
    from booley.runtime.project_discovery import ProjectRootDiscoveryError

    try:
        return _dispatch_main()
    except (
        LifecycleLockError,
        BooleyLayoutError,
        ProjectRootDiscoveryError,
        EndpointConfigError,
        ProjectRequiredError,
        RetiredConfigError,
        FeatureConfigError,
        SourceCheckoutProjectError,
        runtime_context.EgressModeError,
    ) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    except _CancelledRun:
        # Die by SIGINT like any interrupted program, so a calling shell loop stops
        # too; only the traceback is dropped. Re-raise the plain class: Python 3.11
        # exits by SIGINT only for exactly KeyboardInterrupt, not a subclass (exit 1).
        sys.excepthook = _quiet_keyboard_interrupt(sys.excepthook)
        raise KeyboardInterrupt from None


if __name__ == "__main__":
    sys.exit(main())
