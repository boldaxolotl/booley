#!/usr/bin/env python3
"""Command and option tables of the CLI reference, rendered from the CLI parsers.

``docs/user/CLI-REFERENCE.md`` embeds committed copies between the
``<!-- BEGIN GENERATED: cli-commands -->`` and ``<!-- BEGIN GENERATED: cli-options -->``
marker pairs that a pytest keeps identical to this renderer. Every Feature Flag is off, and
the Flow and Specialist parsers are the built-in ones, without a Project's extensions.

Regenerate the committed blocks with::

    python3 .github/scripts/generate_cli_reference.py docs/user/CLI-REFERENCE.md
"""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Iterator
from pathlib import Path

sys.dont_write_bytecode = True
_SCRIPTS_DIR = Path(__file__).resolve().parent
for _entry in (str(_SCRIPTS_DIR), str(_SCRIPTS_DIR.parents[1] / "src")):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

from flow_specialist_reference import splice_generated

from booley.flows.builtin_cli import build_cli_parser
from booley.flows.cli_help import FlowHelpFormatter
from booley.flows.cli_selection import CliInvocation
from booley.flows.endpoint_cli import human_endpoint_parser
from booley.harness.booley import (
    _build_parser,  # pyright: ignore[reportPrivateUsage]  # the root parser has no public builder
    _load_mcp_tool_class,  # pyright: ignore[reportPrivateUsage]  # dispatch's own class loader
    command_locations,
)
from booley.mcp.registry import discover_mcp_tools

# Explained once in the reference's "Selecting a Project" section.
_PROJECT_OPTIONS = frozenset({"-C", "--project"})
# For working on Booley's own source checkout, which user docs leave out.
_MAINTAINER_OPTIONS = frozenset({"--with-qa-skills", "--without-qa-skills", "--source-checkout"})

_Section = tuple[str, str, argparse.ArgumentParser]


def _cell(text: str) -> str:
    """Make *text* safe in a Markdown table cell or paragraph."""
    parts = " ".join(text.split()).replace("|", "\\|").split("`")
    # Even parts are outside code spans, where `<name>` would be read as an HTML tag.
    parts[::2] = [part.replace("<", "&lt;").replace(">", "&gt;") for part in parts[::2]]
    return "`".join(parts)


def _subcommands(
    parser: argparse.ArgumentParser,
) -> Iterator[tuple[str, str, argparse.ArgumentParser]]:
    """Each listed subcommand of *parser*: name, registered help, and parser."""
    for action in parser._actions:
        if not isinstance(action, argparse._SubParsersAction):
            continue
        helps = {choice.dest: choice.help for choice in action._choices_actions}
        for name, child in action.choices.items():
            if helps.get(name) != argparse.SUPPRESS:
                yield name, helps.get(name) or "", child


def _endpoint_sections(kind: str) -> Iterator[_Section]:
    """One section per built-in Flow or Specialist (*kind*), sorted by name."""
    for info in sorted(discover_mcp_tools(), key=lambda tool: tool.name):
        if info.kind != kind:
            continue
        loaded = _load_mcp_tool_class(info)
        assert loaded is not None, info.name
        endpoint = loaded()
        parser = (
            build_cli_parser(endpoint, CliInvocation())
            if kind == "flow"
            else human_endpoint_parser(endpoint)
        )
        yield f"booley {kind} {info.name}", parser.description or "", parser


def _nested_sections(route: str, parser: argparse.ArgumentParser) -> Iterator[_Section]:
    """Sections below *route*, depth first, in registration order."""
    for name, summary, child in _subcommands(parser):
        yield f"{route} {name}", summary, child
        yield from _nested_sections(f"{route} {name}", child)


def _sections() -> Iterator[_Section]:
    """Every public command line as ``(route, intro, parser)``."""
    root = _build_parser()
    commands = {name: (summary, child) for name, summary, child in _subcommands(root)}
    yield "booley", "", root
    for name in command_locations():
        summary, parser = commands[name]
        # The command table carries the summary; repeat it only so no section is bare.
        yield f"booley {name}", "" if _rows(parser) else summary, parser
        yield from _nested_sections(f"booley {name}", parser)
        if name in ("flow", "specialist"):
            yield from _endpoint_sections(name)


def _invocation(formatter: argparse.HelpFormatter, action: argparse.Action) -> str:
    """argparse's own spelling of *action*, the same on every supported Python."""
    if len(action.option_strings) > 1 and action.nargs != 0:
        # Python 3.12 and older repeat the value after each spelling.
        value = formatter._format_args(action, action.dest.upper())
        return f"{', '.join(action.option_strings)} {value}"
    return formatter._format_action_invocation(action)


def _rows(parser: argparse.ArgumentParser) -> list[str]:
    """One table row per documented option or positional of *parser*."""
    # Python 3.14 colors help text when the environment asks for it.
    parser.color = False
    formatter = parser._get_formatter()
    negatives = formatter.negative_options if isinstance(formatter, FlowHelpFormatter) else set()
    hidden = _PROJECT_OPTIONS | _MAINTAINER_OPTIONS | negatives | {"--help"}
    rows: list[str] = []
    for action in parser._actions:
        if action.help == argparse.SUPPRESS or isinstance(action, argparse._SubParsersAction):
            continue
        if hidden.intersection(action.option_strings):
            continue
        invocation = _invocation(formatter, action).replace("|", "\\|")
        description = formatter._expand_help(action) if action.help else ""
        rows.append(f"| `{invocation}` | {_cell(description)} |")
    return rows


def render_command_table() -> str:
    """The ``cli-commands`` block: each public command and where it runs."""
    helps = {name: summary for name, summary, _ in _subcommands(_build_parser())}
    lines = ["| Command | Where | What it does |", "|---|---|---|"]
    for name, location in command_locations().items():
        link = f"[`booley {name}`](#booley-{name})"
        lines.append(f"| {link} | {location.heading} | {_cell(helps[name])} |")
    return "\n".join(lines)


def render_option_reference() -> str:
    """The ``cli-options`` block: one section per public command line."""
    blocks: list[str] = []
    for route, intro, parser in _sections():
        blocks.append(f"### `{route}`")
        if intro:
            blocks.append(_cell(intro))
        rows = _rows(parser)
        if rows:
            blocks.append("\n".join(["| Option | Description |", "|---|---|", *rows]))
    return "\n\n".join(blocks)


def _main(argv: list[str] | None = None) -> int:
    """Regenerate the committed blocks in the given file."""
    args_parser = argparse.ArgumentParser(description="Render the CLI reference blocks.")
    args_parser.add_argument("path", type=Path, help="CLI reference to rewrite in place.")
    path: Path = args_parser.parse_args(argv).path
    text = path.read_text(encoding="utf-8")
    text = splice_generated(text, render_command_table(), name="cli-commands")
    text = splice_generated(text, render_option_reference(), name="cli-options")
    path.write_text(text, encoding="utf-8", newline="\n")
    print(f"updated {path}")
    return 0


if __name__ == "__main__":
    os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    raise SystemExit(_main())
