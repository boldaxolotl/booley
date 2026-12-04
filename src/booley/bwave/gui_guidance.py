"""Flag-conditional agent guidance for ``bwave gui`` under ``waveform-view``."""

from __future__ import annotations

import argparse
import json
import re
from typing import NamedTuple

PREVIEW_PANEL_GUIDANCE = (
    "`bwave gui` prints a Waveform Viewer URL served by the Sandbox's Dashboard. "
    "Open that URL with T3 Code's `preview_open` when that tool is offered. "
    "Otherwise, give the engineer the link and say it opens only in T3 Code's "
    "preview panel, because the server listens on the Sandbox's loopback and "
    "the host's browser cannot reach it. To change a view, repeat the full selection."
)

GUI_SUMMARY_WAVEFORM_VIEW = "Build a scoped Waveform Viewer URL for T3 Code's preview panel"
GUI_TIME_HELP_WAVEFORM_VIEW = (
    "Time range to bracket; same time tokens as query -t "
    "(cycles, Nc/Nt/Nns..., markers); requires --signals or --group; "
    "either end may be omitted"
)
GUI_CURSOR_HELP_WAVEFORM_VIEW = (
    "Place the cursor at time T (same time tokens; requires --signals or --group); "
    "an error when past the end of the trace"
)

GUI_EPILOG_WAVEFORM_VIEW = f"""
{PREVIEW_PANEL_GUIDANCE}
To read values directly, use `signal`/`find`/`value`/`stats`.

The target resolves like `query`: `@ALIAS` uses a registered session, an
explicit path is used as-is, and no argument means the latest registered trace.
A sim directory is accepted like `register` (finds `.fst`, falls back to `.vcd`).

Selection: omitting `--signals` and `--group` opens a default view of top-level
signals. `--signals` / `--group` select signals by glob (`GLOB[%RADIX][@COLOR]`
with `%b`, `%h`, or `%d` and `@red`, `@blue`, or `@green`). The detected clock is
added automatically unless `--no-clock` is given; combined expansion is capped by
`--max-signals` (and the 256-row ceiling). `--time START:END` and `--cursor T`
take the same tokens as `query -t` and require `--signals` or `--group`.
"""

COMMANDS_GUI_DOC_WAVEFORM_VIEW = f"""\
# gui

{PREVIEW_PANEL_GUIDANCE}

`gui` is a command of the Booley wrapper, not of the native binary. Run
`bwave gui --help` for the full flag list.

## Target resolution

`@ALIAS` uses a registered session, an explicit `.fst` or `.vcd` path is used
as-is, a sim directory resolves like `register`, and omitting the target uses
the latest registered trace.

## Composing views

- Omitting `--signals` and `--group` builds a default view of top-level signals.
- `--signals GLOB[%RADIX][@COLOR]` and `--group NAME=GLOB[%RADIX][@COLOR]`
  compose scoped, grouped views (`%b`, `%h`, `%d`; `@red`, `@blue`, `@green`).
- The trace's clock is included automatically unless `--no-clock` is passed.
- `--time START:END` and `--cursor T` take the same time tokens and session
  markers as `query -t` and require `--signals` or `--group`.
- Combined expansion is capped by `--max-signals` and a 256-row ceiling.

To read values directly, use `signal` / `find` / `value` / `stats` / `wave`.
"""

_TOP_HELP_OLD_SUMMARY = "Check a waveform selection (no viewer for now)"
_SKILL_VIEWER_HEADING = "## Showing the human a waveform"
_SKILL_VIEWER_SECTION = f"""\
{_SKILL_VIEWER_HEADING}

{PREVIEW_PANEL_GUIDANCE}

```bash
bwave gui @dut -g "Control=tb.dut.valid,tb.dut.ready" -g "Data=tb.dut.data%h" -t 100:200
```
"""
_OVERVIEW_GUI_ROW_RE = re.compile(r"^\| `gui` \|.*\|$", re.MULTILINE)
_OVERVIEW_GUI_ROW_WAVEFORM_VIEW = f"| `gui` | {GUI_SUMMARY_WAVEFORM_VIEW}. See `commands/gui`. |"
_MCP_GUI_CLAUSE = "for humans, open a scoped, grouped view and relay omitted-signal warnings."
_MCP_GUI_CLAUSE_WAVEFORM_VIEW = (
    "for humans, compose a scoped, grouped view and relay omitted-signal warnings. "
    f"{PREVIEW_PANEL_GUIDANCE}"
)


def render_top_help(base_text: str, *, waveform_view: bool) -> str:
    """Return top-level ``bwave --help`` text for the active ``waveform-view`` state."""
    if not waveform_view:
        return base_text
    return base_text.replace(_TOP_HELP_OLD_SUMMARY, GUI_SUMMARY_WAVEFORM_VIEW, 1)


def render_skill(base_text: str, *, waveform_view: bool) -> str:
    """Return ``bwave skill`` markdown for the active ``waveform-view`` state."""
    if not waveform_view:
        return base_text
    idx = base_text.find(_SKILL_VIEWER_HEADING)
    if idx == -1:
        return f"{base_text.rstrip()}\n\n{_SKILL_VIEWER_SECTION}"
    next_heading = base_text.find("\n## ", idx + len(_SKILL_VIEWER_HEADING))
    tail = "" if next_heading == -1 else base_text[next_heading + 1 :]
    return f"{base_text[:idx]}{_SKILL_VIEWER_SECTION}{tail}"


def render_overview_doc(base_text: str, *, waveform_view: bool) -> str:
    """Return ``commands/overview`` markdown for the active ``waveform-view`` state."""
    if not waveform_view:
        return base_text
    return _OVERVIEW_GUI_ROW_RE.sub(_OVERVIEW_GUI_ROW_WAVEFORM_VIEW, base_text, count=1)


def overview_search_needs_doc(base_output: str, query: str) -> bool:
    """Whether ``docs search`` needs ``commands/overview`` fetched to update its hit."""
    return (
        "commands/overview:" in base_output
        or query.lower() in _OVERVIEW_GUI_ROW_WAVEFORM_VIEW.lower()
    )


def _first_matching_line(text: str, needle: str) -> str | None:
    for line in text.splitlines():
        if needle in line.lower():
            return line.strip()
    return None


def render_docs_search(base_output: str, query: str, *, overview_text: str | None = None) -> str:
    """Update ``bwave docs search`` output for ``commands/gui`` and ``commands/overview``."""
    drop = {"commands/gui"}
    if overview_text is not None:
        drop.add("commands/overview")
    no_match_line = f"(no matches for {json.dumps(query)})"
    entries: dict[str, str] = {}
    for raw_line in base_output.splitlines():
        if not raw_line or raw_line == no_match_line or ": " not in raw_line:
            continue
        topic, snippet = raw_line.split(": ", 1)
        if topic not in drop:
            entries[topic] = snippet
    needle = query.lower()
    gui_hit = _first_matching_line(COMMANDS_GUI_DOC_WAVEFORM_VIEW, needle)
    if gui_hit is not None:
        entries["commands/gui"] = gui_hit
    if overview_text is not None:
        overview_hit = _first_matching_line(
            render_overview_doc(overview_text, waveform_view=True), needle
        )
        if overview_hit is not None:
            entries["commands/overview"] = overview_hit
    if not entries:
        return f"{no_match_line}\n"
    return "\n".join(f"{topic}: {entries[topic]}" for topic in sorted(entries)) + "\n"


def bwave_mcp_description(base_description: str, *, waveform_view: bool) -> str:
    """Return the ``bwave`` MCP tool description for the active ``waveform-view`` state."""
    if not waveform_view:
        return base_description
    return base_description.replace(_MCP_GUI_CLAUSE, _MCP_GUI_CLAUSE_WAVEFORM_VIEW, 1)


class GuiParserHelp(NamedTuple):
    """Flag-dependent help strings for the ``bwave gui`` subparser."""

    summary: str
    epilog: str
    time: str
    cursor: str
    append: str


def gui_parser_help(*, waveform_view: bool, flag_off_epilog: str) -> GuiParserHelp:
    """Return ``bwave gui`` parser help strings for the active ``waveform-view`` state."""
    if waveform_view:
        return GuiParserHelp(
            summary=GUI_SUMMARY_WAVEFORM_VIEW,
            epilog=GUI_EPILOG_WAVEFORM_VIEW,
            time=GUI_TIME_HELP_WAVEFORM_VIEW,
            cursor=GUI_CURSOR_HELP_WAVEFORM_VIEW,
            append=argparse.SUPPRESS,
        )
    return GuiParserHelp(
        summary=_TOP_HELP_OLD_SUMMARY,
        epilog=flag_off_epilog,
        time="Time range; same tokens as query -t (cycles, Nc/Nt/Nns..., markers); either end may be omitted",
        cursor="Time T to check (same time tokens); an error when past the end of the trace",
        append="Treat the selection as an addition to an existing one (no clock row is added)",
    )
