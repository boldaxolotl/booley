"""The text of a finished Flow result, which carries no structured report.

``keep_last_queue_line`` shortens a queued run's stderr before the output cut, and
``name_files`` ends the cut card with the run's report file and the folders and
logs an agent opens next, so the cut never removes them.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

from booley.core.boundary import as_dict, as_str

# `[admission] <flow>: queued (position N): ...`, or the logged copy a Custom Flow's
# process also writes to stderr (`endpoint_admission._narrate_line`).
_QUEUE_LINE = re.compile(
    r"(?:\[admission\] |\S+ \[booley\.flows\.endpoint_admission\] INFO: )"
    r"[^:\s]+: queued \(position \d+\): "
)


def keep_last_queue_line(stderr: str) -> str:
    """Drop every queue line of *stderr* except the last one."""
    lines = stderr.splitlines(keepends=True)
    queued = [index for index, line in enumerate(lines) if _QUEUE_LINE.match(line)]
    dropped = set(queued[:-1])
    return "".join(line for index, line in enumerate(lines) if index not in dropped)


def restore_queue_line(card: str, stderr: str) -> str:
    """*card* with the queue line of *stderr* again, if the output cut removed it."""
    queued = next((line for line in stderr.splitlines() if _QUEUE_LINE.match(line)), "")
    return f"{card}\n{queued}" if queued not in card else card


def name_files(card: str, report: dict[str, Any], run_file: Path | None) -> str:
    """*card* with a trailing ``files`` section naming what *report* points at.

    *run_file* is the run's numbered ``report.json``, or its ``progress.json``.
    """
    rows: list[str] = []
    if run_file is not None:
        label = "progress" if run_file.name == "progress.json" else "report"
        # A `sim` card names the report once per Target; the section names it once.
        repeated = f"{label}: {run_file}"
        card = "\n".join(line for line in card.split("\n") if line.strip() != repeated)
        rows.append(repeated)
    flow_rows = _FLOW_ROWS.get(as_str(report.get("flow")) or "")
    if flow_rows is not None:
        rows.extend(flow_rows(report, card))
    return "\n".join([card, "--- files ---", *rows]) if rows else card


def _mapping(value: object) -> dict[str, Any]:
    return as_dict(value) or {}


def _path_rows(labelled: list[tuple[str, object]]) -> list[str]:
    return [f"{label}: {path}" for label, path in labelled if isinstance(path, str) and path]


def _implementation_rows(report: dict[str, Any], _card: str) -> list[str]:
    """``synth`` and ``fpga``: each Target's folders, from a report or a checkpoint."""
    detail = _mapping(report.get("detail"))
    envelope = _mapping(detail.get("implementation") or report.get("implementation"))
    rows: list[str] = []
    for target, entry in _mapping(envelope.get("results")).items():
        artifacts = _mapping(_mapping(entry).get("artifacts"))
        live = _mapping(artifacts.get("live_dirs"))
        # The live timing folder is overwritten by the next run; name this run's copy.
        labelled = [(f"{name} folder", path) for name, path in live.items() if name != "timing"]
        labelled.append(("timing folder", artifacts.get("timing")))
        labelled.append(("baseline timing folder", artifacts.get("baseline_timing")))
        rows.extend(f"{target}: {row}" for row in _path_rows(labelled))
    return rows


def _sim_rows(report: dict[str, Any], card: str) -> list[str]:
    detail = _mapping(report.get("detail"))
    rows: list[str] = []
    # A `progress.json` holds the records directly under `detail`.
    for target, record in _mapping(detail.get("records") or detail).items():
        logs = _mapping(_mapping(record).get("run_logs"))
        for item in logs.get("listed") or []:
            run = _mapping(item)
            rows.extend(_path_rows([(f"{target}: log of {run.get('test_run')}", run.get("log"))]))
        if omitted := logs.get("omitted"):
            rows.append(f"{target}: {omitted} more run logs not listed")
    sweep = as_str(_mapping(detail.get("standalone")).get("log"))
    if sweep and sweep not in card:
        rows.append(f"standalone sweep log: {sweep}")
    return rows


def _lint_rows(report: dict[str, Any], card: str) -> list[str]:
    artifacts = _mapping(_mapping(report.get("detail")).get("artifacts"))
    rows = _path_rows(
        [
            (f"{key.removeprefix('log_')}: log", path)
            for key, path in artifacts.items()
            if key.startswith("log_")
        ]
    )
    lint_report = as_str(artifacts.get("report"))
    if report.get("passed") is not True and lint_report and lint_report not in card:
        rows.append(f"lint report: {lint_report}")
    return rows


def _mutation_rows(report: dict[str, Any], _card: str) -> list[str]:
    detail = _mapping(report.get("detail"))
    artifacts = _mapping(detail.get("artifacts"))
    labelled: list[tuple[str, object]] = [
        ("baseline log", artifacts.get("baseline_log")),
        ("baseline build log", artifacts.get("baseline_build_log")),
    ]
    # Without a Mutant tally no sweep ran, and the folder holds an earlier run's logs.
    if "total_scored" in detail:
        labelled.append(("mutant logs folder", _mapping(artifacts.get("dirs")).get("mutant_logs")))
    return _path_rows(labelled)


# A Custom Flow has no entry: only its report file is named.
_FLOW_ROWS: dict[str, Callable[[dict[str, Any], str], list[str]]] = {
    "fpga": _implementation_rows,
    "lint": _lint_rows,
    "mutation": _mutation_rows,
    "sim": _sim_rows,
    "synth": _implementation_rows,
}
