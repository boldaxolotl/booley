"""Match structural findings against Synth Waivers (ADR 0109).

Shared by the synth and FPGA Flows. A Synth Waiver covers a finding only when
the kind and the module definition are equal; it covers every instance of that
module. A finding whose module Booley could not trace is never waived.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from booley.config import synth_waivers


@dataclass(frozen=True)
class StructuralFinding:
    """A latch or combinational loop a Flow found, traced to a module definition."""

    kind: synth_waivers.SynthWaiverKind
    module: str | None  # None when the module definition could not be traced
    instance: str | None = None


@dataclass(frozen=True)
class SynthWaiverMatch:
    """Findings split by whether a Synth Waiver covers them, plus unused waivers."""

    waived: tuple[tuple[StructuralFinding, synth_waivers.SynthWaiver], ...]
    unwaived: tuple[StructuralFinding, ...]
    unused: tuple[synth_waivers.SynthWaiver, ...]


def match_synth_waivers(
    waivers: Sequence[synth_waivers.SynthWaiver], findings: Iterable[StructuralFinding]
) -> SynthWaiverMatch:
    """Pair each finding with the waiver of equal kind and module, in input order."""
    index = {(waiver.module, waiver.kind): waiver for waiver in waivers}
    waived: list[tuple[StructuralFinding, synth_waivers.SynthWaiver]] = []
    unwaived: list[StructuralFinding] = []
    used: set[tuple[str, synth_waivers.SynthWaiverKind]] = set()
    for finding in findings:
        waiver = None if finding.module is None else index.get((finding.module, finding.kind))
        if waiver is None:
            unwaived.append(finding)
        else:
            waived.append((finding, waiver))
            used.add((waiver.module, waiver.kind))
    unused = tuple(w for w in waivers if (w.module, w.kind) not in used)
    return SynthWaiverMatch(tuple(waived), tuple(unwaived), unused)
