"""Run the ``booley`` entry point and read its command tree in CLI tests."""

from __future__ import annotations

import argparse
from collections.abc import Iterator
from pathlib import Path

import pytest

from booley.harness import booley as cli
from booley.harness import endpoint_cmd
from booley.mcp.registry import McpToolInfo


def run_booley(monkeypatch: pytest.MonkeyPatch, *argv: str) -> int | str | None:
    """Run ``booley *argv`` through ``main()``; return its exit code, also when argparse exits."""
    monkeypatch.setattr("sys.argv", ["booley", *argv])
    try:
        return cli.main()
    except SystemExit as stopped:
        return stopped.code


def root_parser(features: frozenset[str] = frozenset()) -> argparse.ArgumentParser:
    """The parser of every ``booley`` route with *features* on."""
    # Only the parser knows every route and option: `booley --help` prints one page per
    # route and no public reader lists the routes.
    return cli._build_parser(features)


def actions(parser: argparse.ArgumentParser) -> list[argparse.Action]:
    # argparse exposes a parser's options and subcommands only through `_actions`.
    return parser._actions


def routes(
    parser: argparse.ArgumentParser, route: tuple[str, ...] = ()
) -> Iterator[tuple[tuple[str, ...], argparse.ArgumentParser]]:
    """Every route below *parser*, depth first, with its parser."""
    yield route, parser
    for action in actions(parser):
        if isinstance(action, argparse._SubParsersAction):
            for name, child in action.choices.items():
                yield from routes(child, (*route, name))


def endpoint_class(info: McpToolInfo) -> type:
    """The class of a discovered Flow or Specialist."""
    # Dispatch's loader is the only code that maps a discovered tool to its class.
    loaded = endpoint_cmd.load_mcp_tool_class(info)
    assert loaded is not None, info.name
    return loaded


def record_dispatch(
    monkeypatch: pytest.MonkeyPatch, *commands: str
) -> list[tuple[argparse.Namespace, Path | None]]:
    """Stand in for the handlers of *commands*; return (args, Project Root) per call."""
    calls: list[tuple[argparse.Namespace, Path | None]] = []

    def record(args: argparse.Namespace, root: Path | None) -> int:
        calls.append((args, root))
        return 0

    # Their real handlers start Docker (session, shell; the Docker CLI guard fails a test
    # outside tests/docker that starts it), reach the network (upgrade, auth), run every
    # Doctor check, or write Project setup (init); none reports the checkout it received.
    for command in commands:
        monkeypatch.setitem(cli._EARLY_COMMANDS, command, record)
    # The host-install gate compares this process with the host's recorded canonical wheel
    # installation, which a source checkout under test never is.
    monkeypatch.setattr(  # boundary: host installation record
        cli, "_host_install_authority_error", lambda _command: None
    )
    return calls
