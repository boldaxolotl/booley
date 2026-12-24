"""Text, table and code blocks shared by the Measurement, Review, Flow and Specialist reports.

A report is a list of sections (a title and blocks). The Measurement and Review Reports
build theirs from stored JSON alone; the Lint, Simulation, ASIC Synthesis and FPGA Flows and
the Reviewer and Coverage Analyst store their own (``ReportBlocks``, the ``report_blocks``
key of ``report.json``) for the Dashboard page, result card and Job notice to read. The
same sections render as Markdown, as terminal text and as HTML, so all hold the same
facts in the same order. In Markdown, specials in user text are backslash-escaped; on a
terminal, a block's tone is a colour.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from booley.core.boundary import (
    BoundaryError,
    is_str_list,
    require_dict,
    require_list,
    require_str_value,
)
from booley.presentation.colors import amber, bold, green, red
from booley.presentation.terminal_table import render_table

Tone = Literal["met", "fail", "warn"] | None


@dataclass(frozen=True)
class Text:
    text: str
    tone: Tone = None


@dataclass(frozen=True)
class Rows:
    headers: tuple[str, ...]
    rows: tuple[tuple[str, ...], ...]
    tones: tuple[Tone, ...]  # per row; colours its last cell on a terminal


@dataclass(frozen=True)
class Code:
    text: str


Block = Text | Rows | Code
Section = tuple[str, list[Block]]  # title, blocks
Highlight = tuple[str, str, Tone]  # label, value, tone

_TONES: dict[str, Tone] = {"met": "met", "warn": "warn", "fail": "fail"}


@dataclass(frozen=True)
class ReportBlocks:
    """What a report stores for its human views: a headline, highlights and sections."""

    headline: str
    highlights: tuple[Highlight, ...]
    sections: tuple[Section, ...]

    def as_json(self) -> dict[str, Any]:
        """The ``report_blocks`` form of ``report.json``."""
        return {
            "headline": self.headline,
            "highlights": [
                {"label": label, "value": value, "tone": tone}
                for label, value, tone in self.highlights
            ],
            "sections": [
                {"title": title, "blocks": [_block_json(block) for block in blocks]}
                for title, blocks in self.sections
            ],
        }


def _block_json(block: Block) -> dict[str, Any]:
    if isinstance(block, Text):
        return {"text": block.text, "tone": block.tone}
    if isinstance(block, Rows):
        return {
            "headers": list(block.headers),
            "rows": [list(row) for row in block.rows],
            "tones": list(block.tones),
        }
    return {"code": block.text}


def _tone(value: object) -> Tone:
    if value is None:
        return None
    if not isinstance(value, str) or value not in _TONES:
        raise BoundaryError(f"tone must be met, warn, fail or null, got {value!r}")
    return _TONES[value]


def _parse_rows(raw: dict[Any, Any]) -> Rows:
    headers = raw["headers"]
    if not is_str_list(headers) or not headers:
        raise BoundaryError("headers must be a non-empty list of strings")
    rows = tuple(require_list(row) for row in require_list(raw["rows"]))
    tones: tuple[Tone, ...] = tuple(_tone(tone) for tone in require_list(raw["tones"]))
    if len(tones) != len(rows) or any(
        not is_str_list(row) or len(row) != len(headers) for row in rows
    ):
        raise BoundaryError("every row must be as wide as the headers, with one tone")
    return Rows(tuple(headers), tuple(tuple(row) for row in rows), tones)


def _parse_block(value: object) -> Block:
    raw = require_dict(value)
    if "code" in raw:
        return Code(require_str_value(raw["code"], allow_empty=True))
    if "headers" in raw:
        return _parse_rows(raw)
    return Text(require_str_value(raw["text"], allow_empty=True), _tone(raw.get("tone")))


def parse_report_blocks(value: object) -> ReportBlocks | None:
    """The stored ``report_blocks`` value, or ``None`` when it is absent or malformed.

    This is the one check of the stored value; whoever holds a ``ReportBlocks`` does
    not check it again.
    """
    try:
        raw = require_dict(value)
        highlights: tuple[Highlight, ...] = tuple(
            (
                require_str_value(item["label"]),
                require_str_value(item["value"]),
                _tone(item["tone"]),
            )
            for item in map(require_dict, require_list(raw["highlights"]))
        )
        sections = tuple(
            (
                require_str_value(item["title"]),
                [_parse_block(block) for block in require_list(item["blocks"])],
            )
            for item in map(require_dict, require_list(raw["sections"]))
        )
        headline = require_str_value(raw["headline"])
    except (BoundaryError, KeyError):
        return None
    return ReportBlocks(headline, highlights, sections) if sections else None


def _fence(text: str) -> str:
    """A backtick fence longer than any backtick run in *text*."""
    longest = max((len(run) for run in re.findall("`+", text)), default=0)
    return "`" * max(3, longest + 1)


_CODE_SPAN = re.compile(r"`[^`\n]*`")
_SPECIAL = re.compile(r"[\\*<>\[\]`]|(?<![A-Za-z0-9])_|_(?![A-Za-z0-9])")


def _md(text: str) -> str:
    """Backslash-escape what Markdown would parse, leaving backtick spans as written."""
    pieces = re.split(f"({_CODE_SPAN.pattern})", text)
    return "".join(
        piece if index % 2 else _SPECIAL.sub(lambda hit: "\\" + hit.group(), piece)
        for index, piece in enumerate(pieces)
    )


def _cell(text: str) -> str:
    return _md(text).replace("|", "\\|").replace("\n", " ")


def markdown_chunks(blocks: Sequence[Block]) -> list[str]:
    """One chunk per table or fence; consecutive text lines form one list."""
    chunks: list[str] = []
    for block in blocks:
        if isinstance(block, Text):
            item = "- " + _md(block.text).replace("\n", " ")
            if chunks and chunks[-1].startswith("- "):
                chunks[-1] += "\n" + item
            else:
                chunks.append(item)
        elif isinstance(block, Rows):
            lines = [block.headers, ("---",) * len(block.headers), *block.rows]
            chunks.append("\n".join("| " + " | ".join(map(_cell, row)) + " |" for row in lines))
        else:
            fence = _fence(block.text)
            chunks.append(f"{fence}\n{block.text}\n{fence}")
    return chunks


def paint(tone: Tone) -> Callable[[str], str]:
    return {"met": green, "fail": red, "warn": amber}.get(tone or "", str)


def terminal_lines(block: Block, width: int | None) -> list[str]:
    if isinstance(block, Text):
        return ["  " + paint(block.tone)(block.text.replace("\n", " "))]
    if isinstance(block, Code):
        return ["    " + line for line in block.text.splitlines()]
    rows = [
        (*row[:-1], paint(tone)(row[-1]))
        for row, tone in zip(block.rows, block.tones, strict=True)
    ]
    return render_table(block.headers, rows, width=width)


def markdown_sections(sections: Sequence[Section]) -> list[str]:
    """``## <title>`` then the chunks, for each section."""
    return [
        part for title, blocks in sections for part in (f"## {title}", *markdown_chunks(blocks))
    ]


def terminal_sections(sections: Sequence[Section], width: int | None) -> list[str]:
    """A blank line, the bold title and the block lines, for each section."""
    lines: list[str] = []
    for title, blocks in sections:
        lines.extend(["", bold(title)])
        lines.extend(line for block in blocks for line in terminal_lines(block, width))
    return lines
