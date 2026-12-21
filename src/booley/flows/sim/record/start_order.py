"""Start the Simulation Record work items expected to run longest first.

A long Test Run started late leaves a tail on one lane while the others sit idle, so
a multi-lane Simulation Record takes its items longest processing time first.
"""

from __future__ import annotations

import statistics
from collections.abc import Iterable, Mapping, Sequence
from typing import Any, TypeVar

from booley.flows.job_estimates import JobRequest, phase_occurrences
from booley.runtime.resource_history import HistoryKey, history_key

_Item = TypeVar("_Item")


def longest_first(
    items: Sequence[_Item], requests: Sequence[JobRequest], records: Iterable[Mapping[str, Any]]
) -> list[_Item]:
    """Order *items*, each sized by its request, by descending expected run time.

    An item is expected to take the sum of the median ``wall_s`` of its ``sim_run``
    keys in *records* (Resource History records). One without any takes the median of
    the known items. Ties, and *items* none of which is known, keep the order given.
    """
    medians = _median_wall_s(records)
    estimates = [_expected_wall_s(request, medians) for request in requests]
    known = [estimate for estimate in estimates if estimate is not None]
    if not known:
        return list(items)
    stand_in = statistics.median(known)
    ranked = sorted(
        zip(items, estimates, strict=True),
        key=lambda pair: -(stand_in if pair[1] is None else pair[1]),
    )
    return [item for item, _estimate in ranked]


def _median_wall_s(records: Iterable[Mapping[str, Any]]) -> dict[HistoryKey, float]:
    """Each history key's median measured wall-clock time."""
    samples: dict[HistoryKey, list[float]] = {}
    for record in records:
        wall_s = record.get("wall_s")
        if wall_s is not None:
            samples.setdefault(history_key(dict(record)), []).append(wall_s)
    return {key: statistics.median(values) for key, values in samples.items()}


def _expected_wall_s(request: JobRequest, medians: Mapping[HistoryKey, float]) -> float | None:
    """The summed medians of *request*'s ``sim_run`` entries; ``None`` when none has one."""
    known = [
        medians[key]
        for key in phase_occurrences(request)
        if key.phase == "sim_run" and key in medians
    ]
    return sum(known) if known else None
