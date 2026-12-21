"""CLI parsing and process entry points for endpoint adapters."""

from __future__ import annotations

import argparse
import logging
import os
import re
import sys
from pathlib import Path
from typing import Any

from booley.core.boundary import require_str_value
from booley.core.timefmt import UtcLogFormatter
from booley.flows import endpoint_session
from booley.flows.cli_arguments import add_project_args
from booley.flows.endpoint_reporting import runtime_report_root
from booley.flows.prepared_invocation import PreparedExecution
from booley.runtime.endpoint_execution import EndpointOutcome, ExecutionResult, execute_endpoint

logger = logging.getLogger(__name__)

# A leading `C:`-style component. On Windows pathlib parses this as the drive of
# an ABSOLUTE path; on POSIX it is just an ordinary relative directory name.
_DRIVE_COMPONENT_RE = re.compile(r"^[A-Za-z]:$")


def parser_settings(parser: argparse.ArgumentParser) -> dict[str, Any]:
    """Constructor settings an extension parser may customize, except ``add_help``."""
    names = (
        "prog",
        "usage",
        "description",
        "epilog",
        "formatter_class",
        "prefix_chars",
        "fromfile_prefix_chars",
        "argument_default",
        "conflict_handler",
        "allow_abbrev",
        "exit_on_error",
        "color",
        "suggest_on_error",
    )
    return {name: getattr(parser, name) for name in names if hasattr(parser, name)}


def _report_dir_arg(value: str) -> Path:
    """``--report-dir`` argparse type — rejects an MSYS-mangled host path.

    Git Bash / MSYS2 rewrites POSIX-looking argv into Windows paths when it
    spawns a native exe, so

        booley session enter -- python3 -m booley.flows.lint --report-dir /tmp/rep

    reaches the endpoint inside the Linux container as
    ``C:/Users/<you>/AppData/Local/Temp/rep`` — which POSIX pathlib reads as a
    *relative* path whose first component is literally ``C:``. Every
    ``report_dir.mkdir(parents=True)`` downstream then happily created
    ``/work/C:/Users/...`` inside the workspace, i.e. a junk ``C:`` directory in
    the user's repo (the bind mount renders the illegal colon as U+F03A), while
    the "See <path>" summary echoed the Windows path back and looked plausible.

    A relative path whose first component is a drive letter is never something a
    caller means, so refuse it and name the cause. The check keys off pathlib's
    own flavour rather than the host OS: on Windows ``C:/x`` is absolute and
    passes untouched (a real, legitimate host report dir); only the POSIX
    reading — the broken one — is caught.
    """
    path = Path(value)
    if not path.is_absolute() and path.parts and _DRIVE_COMPONENT_RE.match(path.parts[0]):
        raise argparse.ArgumentTypeError(
            f"--report-dir {value!r} is a Windows host path, but this endpoint "
            f"writes inside the container, where {path.parts[0]!r} is just a "
            "directory name — the reports would land in a junk "
            f"'{path.parts[0]}' folder in your workspace.\n"
            "Git Bash/MSYS rewrites '/tmp/...' into a Windows path when it "
            "launches booley. Re-run with MSYS_NO_PATHCONV=1 (or MSYS2_ARG_CONV_EXCL='*'), "
            "double the leading slash ('//tmp/rep'), or pass a path under the "
            "workspace instead."
        )
    return path


def add_common_args(
    parser: argparse.ArgumentParser,
    *,
    target_required: bool,
    accepts_target: bool,
    target_help: str,
    target_metavar: str,
    human: bool = False,
) -> None:
    """Add args shared by all endpoints.

    Ticket context (slug, state-file, report-dir) comes from env vars
    set by the developer.  Endpoints work without them (human mode).
    """
    add_project_args(parser, human=human)
    parser.add_argument(
        "--report-dir",
        type=_report_dir_arg,
        default=None,
        help="Directory to write this run's reports to",
    )
    # Kept optional at argparse so each endpoint's validation can produce
    # specific guidance and discovery can represent no selection.
    if accepts_target:
        parser.add_argument(
            "--target",
            action="append",
            default=None,
            required=target_required,
            metavar=target_metavar,
            help=target_help,
        )


def human_endpoint_parser(endpoint, *, project: Path | None = None) -> argparse.ArgumentParser:
    """Build the parser a person sees: human controls, full command name, CLI wording.

    The extension's argument hook fills a fresh parser, so the cached transport
    parser and MCP schema stay untouched. Plugin-owned spellings win collisions.
    """
    from booley.flows.cli_arguments import (
        HumanParser,
        add_canonical_project_args,
        add_duration_option,
    )
    from booley.flows.cli_help import present_command
    from booley.flows.cli_selection import apply_project_selection

    transport = endpoint._parser
    parser = HumanParser(add_help=transport.add_help, **parser_settings(transport))
    add_common_args(
        parser,
        target_required=endpoint.target_required,
        accepts_target=endpoint.accepts_target,
        target_help=endpoint.target_help,
        target_metavar=endpoint.target_metavar,
        human=True,
    )
    endpoint._add_args(parser)
    occupied = parser._option_string_actions
    if "--project" not in occupied and "-C" not in occupied:
        add_canonical_project_args(parser)
    timeout = transport._option_string_actions.get("--timeout-ms")
    durations = endpoint.endpoint_kind == "specialist"
    if durations and timeout is not None and "--timeout" not in occupied:
        add_duration_option(parser, timeout.help)
    apply_project_selection(parser, project)
    return present_command(parser, endpoint)


def parse_args(endpoint, argv: list[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments, filling ticket context from env vars."""
    endpoint._raw_argv = argv if argv is not None else sys.argv[1:]
    from booley.flows.cli_selection import CliInvocation, normalize_endpoint_args

    invocation = CliInvocation.of(endpoint)
    if invocation.transport:
        parser = endpoint._parser
    else:
        parser = human_endpoint_parser(endpoint, project=invocation.project)
        _reject_unsupported_selector(parser, argv)
    endpoint._args = parser.parse_args(argv)
    normalize_endpoint_args(endpoint._args)
    normalize_target_arg(endpoint._args)
    collapse_steer(endpoint._args)
    try:
        apply_environment(endpoint._args, endpoint.endpoint_kind)
    except ReportDirError as exc:
        parser.error(str(exc))
    return endpoint._args


def collapse_steer(args: argparse.Namespace) -> None:
    """Collapse a ``--steer`` list of at most one value to a string."""
    steer = getattr(args, "steer", None)
    if isinstance(steer, list) and len(steer) <= 1:
        args.steer = steer[0] if steer else ""


def _reject_unsupported_selector(parser, argv: list[str] | None) -> None:
    """Explain canonical option collisions without renaming plugin controls."""
    for token in argv if argv is not None else sys.argv[1:]:
        if token == "--":
            break
        option = token.split("=", 1)[0]
        if token.startswith("-C"):
            option = "-C"
        if option in {"-C", "--project"} and option not in parser._option_string_actions:
            parser.error(
                "canonical module Project selection is unavailable for this extension; "
                "use outer booley flow -C PATH NAME selection with the common entrypoint"
            )


def normalize_target_arg(args: argparse.Namespace) -> None:
    """Canonicalize argparse's repeatable Target input to the scalar contract."""
    if not hasattr(args, "target"):
        return
    value = args.target
    if value is None:
        args.target = ""
    elif isinstance(value, list):
        args.target = ",".join(value)
    else:
        args.target = require_str_value(value, field="target", allow_empty=True)


def execute_cli(endpoint, argv: list[str] | None = None) -> ExecutionResult:
    """Adapt CLI arguments and run the transport-independent coordinator."""
    return execute_prepared(endpoint, endpoint._prepare_cli_execution(argv))


def execute_arguments(
    endpoint: Any, args: argparse.Namespace, raw_argv: list[str]
) -> ExecutionResult:
    """Run arguments built outside the parser, as the server's child process does."""
    endpoint._raw_argv = raw_argv
    endpoint._args = args
    endpoint._console_publication_requested = True
    apply_environment(args, endpoint.endpoint_kind)
    return execute_prepared(endpoint, endpoint_session.prepare_execution(endpoint))


def execute_prepared(
    endpoint: Any, prepared: PreparedExecution | EndpointOutcome
) -> ExecutionResult:
    """Run a prepared invocation, or report the outcome that ended preparation."""
    if isinstance(prepared, EndpointOutcome):
        return ExecutionResult(exit_code=prepared.exit_code, outcome=prepared)
    return execute_endpoint(endpoint, prepared)


def main(endpoint, argv: list[str] | None = None) -> int:
    """Run the CLI adapter and return its process exit code."""
    return endpoint.execute_cli(argv).exit_code


def cli(endpoint) -> None:
    """Entry point for ``if __name__ == '__main__'`` usage."""
    configure_cli_logging(endpoint)
    sys.exit(endpoint.main())


def configure_cli_logging(endpoint: Any) -> None:
    """Set up INFO console logging for an endpoint process that does not own its own."""
    if getattr(endpoint, "owns_cli_logging", False) is True:
        # Built-ins own their invocation-scoped presentation. Installing INFO
        # console logging here leaks EDA text around quiet and the live region.
        return
    handler = logging.StreamHandler()
    handler.setFormatter(UtcLogFormatter("%(asctime)s [%(name)s] %(levelname)s: %(message)s"))
    logging.basicConfig(level=logging.INFO, handlers=[handler])


class ReportDirError(ValueError):
    """An explicit report directory this process cannot create or write."""


def require_usable_report_dir(report_dir: str | os.PathLike[str]) -> None:
    """Refuse an explicit report directory the run could not create or write.

    Side-effect free: nothing is created, and the path is not normalized. The
    nearest existing ancestor (at worst ``.`` or the root) must be a writable
    directory; ``os.access`` can disagree with a real write on ACLs or
    some network filesystems, which then fail once at completion.
    """
    given = os.fspath(report_dir)
    found = Path(given)  # relative paths resolve against the cwd, as the writer's do
    while True:
        try:
            os.lstat(found)
        except (FileNotFoundError, NotADirectoryError):
            found = found.parent  # ends at the root or ``.``
            continue
        except OSError as exc:
            reason = f"'{found}' cannot be inspected: {exc.strerror or exc}"
        else:
            if not os.path.isdir(found):  # noqa: PTH112 - a test pins ``Path`` to a pure flavour
                reason = f"'{found}' is not a directory"
            elif os.access(found, os.W_OK | os.X_OK):
                return
            else:
                reason = f"'{found}' is not writable"
        break
    raise ReportDirError(f"argument --report-dir: cannot write reports to '{given}': {reason}")


def apply_environment(args, endpoint_kind: str) -> None:
    """Resolve Session/Ticket context equally for typed and CLI requests."""
    # Ticket context from env vars (set by developer or explicit board validate)
    args.slug = os.environ.get("BOOLEY_SLUG", "")
    # report-dir: CLI flag wins, then env var, then None
    if args.report_dir is None:
        args.report_dir = runtime_report_root(endpoint_kind)
    else:
        require_usable_report_dir(args.report_dir)
