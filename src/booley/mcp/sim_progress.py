"""The progress line of a running ``sim`` Job, from its live progress document."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any

from booley.core.timefmt import parse_timestamp


def progress_line(document: Mapping[str, Any]) -> str | None:
    """What a poll says about the Test Runs of *document*; ``None`` when it counts none."""
    if "test_runs" not in document:
        return None
    try:
        return _line(document, document["test_runs"])
    except (AttributeError, KeyError, TypeError, ValueError):
        return "Progress unavailable: malformed Test Run counts."


def _line(document: Mapping[str, Any], runs: Mapping[str, Any]) -> str:
    many = len(document["targets"]) > 1

    def name(run: Mapping[str, str]) -> str:
        return f"{run['name']} [{run['target']}]" if many else run["name"]

    def timed(run: Mapping[str, str]) -> str:
        return f"{name(run)} ({_elapsed(run['started_at'])})"

    text = f"Progress: {runs['finished']} of {runs['total']} Test Runs finished, {runs['failed']} failed"
    if failed := _named(runs, "failed", name):
        text += f" ({failed})"
    if running := _named(runs, "running", timed):
        return f"{text}; running: {running}."
    # Lanes that wait for the shared build are preparing, so the build is named first.
    for stage in ("building", "preparing"):
        targets = [item["target"] for item in document.get("active", ()) if item["stage"] == stage]
        if targets:
            return f"{text}; {stage} {', '.join(dict.fromkeys(targets))}."
    return f"{text}."


def _named(runs: Mapping[str, Any], state: str, render: Callable[[Mapping[str, str]], str]) -> str:
    """The Test Runs the document names as *state*, then how many more there are."""
    named = [render(run) for run in runs.get(f"{state}_named", ())]
    more = runs.get(state, 0) - len(named)
    return ", ".join(named) + (f" and {more} more" if named and more else "")


def _elapsed(started_at: str) -> str:
    seconds = max(0, int((datetime.now(UTC) - parse_timestamp(started_at)).total_seconds()))
    return f"{seconds} s" if seconds < 60 else f"{seconds // 60} min"
