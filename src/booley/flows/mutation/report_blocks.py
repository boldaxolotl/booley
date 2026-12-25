"""The blocks a Mutation run stores in ``report.json`` for its human views.

The report page, the result card and the Job notice read ``report_blocks`` instead of
decoding the campaign detail. The builder reads the detail ``MutationFlow`` has just built
and trusts it.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from booley.presentation.colors import strip_ansi
from booley.presentation.report_blocks import (
    Block,
    Highlight,
    ReportBlocks,
    Rows,
    Section,
    Text,
    Tone,
)

_NONE = "—"
# Survivors first: the order of the table.
_STATUS_TONE: dict[str, Tone] = {
    "not_detected": "fail",
    "inconclusive": "warn",
    "untested": None,
    "detected": "met",
}
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")


def _plain(text: str) -> str:
    """Tool output without colour codes and control characters, which a result card rejects."""
    return _CONTROL.sub("", strip_ansi(text)).strip()


def _mutant_detail(mutant: Mapping[str, Any]) -> str:
    killer = mutant["first_killing_test"]
    parts = (
        f"Killed by {killer}" if killer else "",
        "timed out" if mutant["timed_out"] else "",
        _plain(mutant["sim_output_snippet"]),
    )
    return " · ".join(part for part in parts if part) or _NONE


def _mutants_section(classified: list[dict[str, Any]]) -> Section:
    statuses = list(_STATUS_TONE)
    ordered = sorted(classified, key=lambda mutant: statuses.index(mutant["status"]))
    rows = tuple(
        (
            mutant["id"],
            mutant["category"],
            f"{mutant['file']}:{mutant['line']}",
            _mutant_detail(mutant),
            mutant["status"],
        )
        for mutant in ordered
    )
    tones: tuple[Tone, ...] = tuple(_STATUS_TONE[mutant["status"]] for mutant in ordered)
    table = Rows(("Mutant", "Category", "Location", "Detail", "Status"), rows, tones)
    blocks: list[Block] = [table]
    return "Mutants", blocks


def mutation_report_blocks(detail: Mapping[str, Any]) -> ReportBlocks | None:
    """The blocks of a run that tested Mutants or recorded why it failed, else ``None``."""
    failed, classified = detail.get("failed", False), detail.get("classified")
    if not failed and not classified:
        return None
    summary: list[Block] = []
    highlights: list[Highlight] = []
    sections: list[Section] = [("Mutation Summary", summary)]
    if classified:
        detected, survived = detail["detected"], detail["not_detected"]
        minimum = detail["min_detected"]
        passed = not failed and detected >= minimum
        tally = f"{detected}/{detail['total_valid']}"
        headline = f"Mutation: {tally} detected (min {minimum})"
        summary += [
            Text(f"Detected: {tally}", "met" if passed else "fail"),
            Text(f"Minimum detected: {minimum}"),
            Text(f"Not detected: {survived}"),
            Text(f"Requested: {detail['total_requested']}"),
        ]
        highlights.append(("Detected", f"{tally} (min {minimum})", "met" if passed else "fail"))
        if survived:
            highlights.append(("Not detected", str(survived), "warn" if passed else None))
        sections.append(_mutants_section(classified))
    else:
        headline = f"Mutation: stopped in phase {detail['phase']}"
    if failed:
        summary.append(Text(f"Failure phase: {detail['phase']}", "fail"))
        if reason := _plain(detail["reason"]):
            summary.append(Text(f"Failure reason: {reason}", "fail"))
            highlights.append(("Failure reason", reason, "fail"))
    return ReportBlocks(headline, tuple(highlights), tuple(sections))
