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
from booley.core.egress_modes import EGRESS_MODES
from booley.harness import cheatsheet, coverage_cli, resources_cli, upgrade_cli
from booley.harness.cli_interrupt import CancelledRun
from booley.harness.project_context import (
    DOCTOR_COMMANDS,
    ProjectBinding,
    ProjectRequiredError,
    command_project_binding,
    command_project_bindings,
    resolve_project_context,
)
from booley.harness.setup import cleanup_cli
from booley.harness.terminal_status import MAX_WIDTH, section_header
from booley.harness.worktree_cmd import add_subparser as add_worktree_subparser
from booley.harness.worktree_cmd import run as run_worktree
from booley.presentation.terminal_table import width_budget
from booley.projects import cli as project_inventory_cli
from booley.runtime import runtime_context
from booley.runtime.docs_links import docs_url
from booley.runtime.lifecycle_lock import LifecycleLockError
from booley.runtime.paths import cheatsheet_path

if TYPE_CHECKING:
    from types import TracebackType

    from booley.harness.sandbox import DockerSandboxConfig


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


RETIRED_COMMAND_POINTERS = {
    command: f"`booley {command}` is not available; `booley measure` replaces it: "
    "run `booley measure --help`"
    for command in ("run", "board")
}


# Command word -> the Feature Flag that hides it (ADR 0095).
GATED_COMMANDS: dict[str, str] = {"review": "reviewed-commits", "setup": "setup-command"}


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
    from booley.harness.endpoint_cmd import load_mcp_tool_class
    from booley.harness.endpoint_help import tail_project_selections

    endpoint_cls = load_mcp_tool_class(info)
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
        command_project_binding(args.command, args) is ProjectBinding.INDEPENDENT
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
    if cheatsheet.lists_sections(args):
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


def _shell_sandbox_limit_error(project_root: Path) -> str | None:
    """Validate raw ``[sandbox]`` memory/swap limits before shell defaults apply."""
    from booley.audit import resource_policy
    from booley.core.booley_dir import BOOLEY_DIR_NAME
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


def _host_retired_specialist_error(command: str, args: argparse.Namespace) -> str | None:
    """Refuse statically retired Specialist names on the host before the Sandbox venue gate."""
    if command != "specialist" or runtime_context.inside_session_runtime():
        return None
    raw_name = getattr(args, "endpoint_name", None)
    from booley.harness.endpoint_cmd import retired_specialist_hint

    if hint := retired_specialist_hint(raw_name):
        return f"ERROR: {raw_name!r} is not a specialist for booley specialist. {hint}"
    return None


def _endpoint_help_candidate(args: argparse.Namespace) -> bool:
    """Recognize help-looking syntax; the real parser decides its meaning."""
    if args.command not in {"flow", "specialist"} or not args.endpoint_name:
        return False
    return any(
        word.startswith("--h")
        or (word.startswith("-") and not word.startswith("--") and "h" in word[1:])
        for word in args.endpoint_args
    )


def _quiet_keyboard_interrupt(
    previous: Callable[[type[BaseException], BaseException, TracebackType | None], object],
) -> Callable[[type[BaseException], BaseException, TracebackType | None], None]:
    """Return an excepthook that drops ``KeyboardInterrupt`` and delegates everything else."""

    def hook(exc_type: type[BaseException], exc: BaseException, tb: TracebackType | None) -> None:
        if not issubclass(exc_type, KeyboardInterrupt):
            previous(exc_type, exc, tb)

    return hook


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
        raise CancelledRun from None


def _cmd_session(args: argparse.Namespace, project_root: Path) -> int:
    """Dispatch `booley session`; the Session handlers load only when it runs."""
    from booley.harness.session_cmd import run_session

    return run_session(args, project_root)


def _cmd_targets(args: argparse.Namespace, project_root: Path) -> int:
    """Dispatch `booley targets`; the Targets handlers load only when it runs."""
    from booley.harness.targets_cmd import run_targets

    return run_targets(args, project_root)


def _cmd_measure(args: argparse.Namespace, project_root: Path) -> int:
    """Dispatch `booley measure`; the measure handlers load only when it runs."""
    from booley.harness.measure_cmd import run_measure_cli

    return run_measure_cli(args, project_root)


def _cmd_flow(args: argparse.Namespace, project_root: Path) -> int:
    """Dispatch `booley flow`; the endpoint dispatcher loads only when it runs."""
    from booley.harness.endpoint_cmd import run_flow

    return run_flow(
        args,
        project_root,
        help_requested=_endpoint_help_candidate(args),
        enforce_location=_enforce_runtime_location,
    )


def _cmd_specialist(args: argparse.Namespace, project_root: Path) -> int:
    """Dispatch `booley specialist`; the endpoint dispatcher loads only when it runs."""
    from booley.harness.endpoint_cmd import run_specialist

    return run_specialist(
        args,
        project_root,
        help_requested=_endpoint_help_candidate(args),
        enforce_location=_enforce_runtime_location,
    )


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

    context = resolve_project_context(command, args)
    if context.features_apply:
        assert context.root is not None
        _refuse_gated_command(command, context.root)
    return _dispatch_selected(args, command, context.root)


def _refuse_gated_command(command: str, project_root: Path) -> None:
    """Validate the selected Project's ``[features]`` and refuse a command it keeps off."""
    if command == "init" or command in DOCTOR_COMMANDS:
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
        if command not in DOCTOR_COMMANDS:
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
    except CancelledRun:
        # Die by SIGINT like any interrupted program, so a calling shell loop stops
        # too; only the traceback is dropped. Re-raise the plain class: Python 3.11
        # exits by SIGINT only for exactly KeyboardInterrupt, not a subclass (exit 1).
        sys.excepthook = _quiet_keyboard_interrupt(sys.excepthook)
        raise KeyboardInterrupt from None


if __name__ == "__main__":
    sys.exit(main())
