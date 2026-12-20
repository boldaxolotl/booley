"""CLI adapter for typed built-in requests; no concrete Flow selection."""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar, Protocol

from booley.flows.cli_selection import CliInvocation
from booley.flows.endpoint_cli import (
    ReportDirError,
    add_common_args,
    apply_environment,
    normalize_target_arg,
)
from booley.flows.request import FlowRequest, RequestFieldError
from booley.runtime.endpoint_execution import ExecutionResult

if TYPE_CHECKING:
    from booley.flows.cli_arguments import BuiltinArguments
    from booley.flows.terminal_progress import TerminalProgress


class BuiltinCliFlow(Protocol):
    """Built-in Flow surface consumed by the typed CLI adapter."""

    request_type: ClassVar[type[FlowRequest]]
    argument_adapter: ClassVar[type[BuiltinArguments]]
    name: str
    description: str
    target_required: bool
    accepts_target: bool
    target_help: str
    target_metavar: str
    terminal_progress: TerminalProgress | None
    _cli_invocation: CliInvocation | None
    _raw_argv: list[str] | None
    _console_publication_requested: bool

    @property
    def endpoint_kind(self) -> str: ...

    def _start_invocation(self, request: FlowRequest | None = None) -> None: ...
    def execute_prepared(self) -> ExecutionResult: ...


def build_parser(
    flow: BuiltinCliFlow, *, human: bool = False, project: Path | None = None
) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=flow.name, description=flow.description, allow_abbrev=False
    )
    add_common_args(
        parser,
        target_required=flow.target_required,
        accepts_target=flow.accepts_target,
        target_help=flow.target_help,
        target_metavar=flow.target_metavar,
        human=human,
    )
    flow.argument_adapter.add_common_args(parser, human=human)
    flow.argument_adapter.add_args(parser)
    if human:
        from booley.flows.cli_arguments import add_human_options
        from booley.flows.cli_help import present_command, project_help, shared_help
        from booley.flows.cli_selection import apply_project_selection

        add_human_options(parser)
        apply_project_selection(parser, project)
        groups = shared_help(flow.name, target_required=flow.target_required)
        presented = present_command(parser, flow)
        return project_help(presented, groups + flow.argument_adapter.help_groups)
    return parser


def build_cli_parser(
    flow: BuiltinCliFlow, invocation: CliInvocation | None = None
) -> argparse.ArgumentParser:
    """Layer human presentation onto a fresh parser, outside the MCP schema."""
    from booley.flows.cli_help import add_quiet

    invocation = invocation or CliInvocation.of(flow)
    human = not invocation.transport
    parser = build_parser(flow, human=human, project=invocation.project)
    add_quiet(parser, human=human)
    return parser


def request_from_input(
    request_type: type[FlowRequest], values: Mapping[str, Any], work_dir: str | None
) -> FlowRequest:
    """Build the typed request from the field values of a Flow's validated input model."""
    fields: dict[str, Any] = {**values, "target": values.get("target") or ""}
    if work_dir is not None:
        fields["work_dir"] = Path(work_dir)
    return request_type(**fields)


def _cli_flag(field: str) -> str:
    """Spell a request field as its long CLI flag."""
    return "--" + field.replace("_", "-")


def prepare_request(
    flow: BuiltinCliFlow, argv: list[str] | None, invocation: CliInvocation
) -> tuple[FlowRequest, bool]:
    """Parse *argv* into the typed request and the ``--quiet`` choice; changes no environment.

    ``parser.error`` exits with argparse's usage text on a bad argument; the
    Dashboard's argument check relies on this being the shell's own parse.
    """
    from booley.flows.cli_selection import normalize_endpoint_args

    parser = build_cli_parser(flow, invocation)
    args = parser.parse_args(argv)
    quiet = vars(args).pop("_console_quiet")
    normalize_endpoint_args(args)
    normalize_target_arg(args)
    try:
        request = flow.request_type(**vars(args))
    except RequestFieldError as exc:
        parser.error(exc.describe(_cli_flag))
    except ValueError as exc:
        parser.error(str(exc))
    return request, quiet


def _parse_cli(flow: BuiltinCliFlow, argv: list[str] | None, invocation: CliInvocation):
    request, quiet = prepare_request(flow, argv, invocation)
    try:
        apply_environment(request, flow.endpoint_kind)
    except ReportDirError as exc:
        build_cli_parser(flow, invocation).error(str(exc))
    return request, quiet


def parse_request(flow: BuiltinCliFlow, argv: list[str] | None = None) -> FlowRequest:
    return _parse_cli(flow, argv, CliInvocation.of(flow))[0]


def execute_cli(flow: BuiltinCliFlow, argv: list[str] | None = None) -> ExecutionResult:
    invocation = CliInvocation.of(flow)
    request, quiet = _parse_cli(flow, argv, invocation)
    return _run_request(
        flow,
        request,
        argv if argv is not None else sys.argv[1:],
        plain=quiet or invocation.transport,
    )


def execute_request(
    flow: BuiltinCliFlow, request: FlowRequest, raw_argv: list[str]
) -> ExecutionResult:
    """Run a request built outside the CLI parser, as the server's child process does."""
    apply_environment(request, flow.endpoint_kind)
    return _run_request(flow, request, raw_argv, plain=True)


def _run_request(
    flow: BuiltinCliFlow, request: FlowRequest, raw_argv: list[str], *, plain: bool
) -> ExecutionResult:
    flow._start_invocation(request)
    flow._raw_argv = raw_argv
    flow._console_publication_requested = True
    if plain or os.environ.get("BOOLEY_RUNTIME_DIR") or getattr(request, "dry_run", False):
        return flow.execute_prepared()
    from booley.flows.terminal_progress import TerminalProgress

    observer = TerminalProgress(
        flow.name, request.target or "(selection)", request.work_dir, stream=sys.stderr
    )
    flow.terminal_progress = observer
    try:
        with observer.installed():
            return flow.execute_prepared()
    finally:
        flow.terminal_progress = None
