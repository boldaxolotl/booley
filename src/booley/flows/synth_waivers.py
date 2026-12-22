"""Match structural findings against Synth Waivers (ADR 0109) and report the verdict.

Shared by the synth and FPGA Flows. A Synth Waiver covers a finding only when
the kind and the module definition are equal; it covers every instance of that
module. A finding whose module Booley could not trace is never waived.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from booley.config import synth_waivers
from booley.flows.flow_config import flow_section


class StructuralFindingKind(StrEnum):
    """What a Flow found. ``multi_driven`` is a finding, never a waiver kind."""

    LATCH = "latch"
    COMB_LOOP = "comb_loop"
    MULTI_DRIVEN = "multi_driven"


TOP_COMB_LOOP_HINT = (
    "Put an intentional loop in a dedicated wrapper module that holds nothing else, "
    "and name it in [[synth_waivers]]."
)


@dataclass(frozen=True)
class StructuralFinding:
    """A latch, combinational loop or multi-driven net, traced to a module definition."""

    kind: StructuralFindingKind
    module: str | None  # None when the module definition could not be traced
    # The instance path of the module that holds the whole finding, "" for the top module;
    # None when Booley could not trace it.
    instance: str | None = None
    # The latched signal or conflicting net; None for an internal net (two such are two findings).
    signal: str | None = None
    # A comb_loop's sorted (instance path, module definition) cell origins; None marks what
    # Booley could not trace. Other kinds leave it empty.
    instances: tuple[tuple[str | None, str | None], ...] = ()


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
    index = {(waiver.module, waiver.kind.value): waiver for waiver in waivers}
    waived: list[tuple[StructuralFinding, synth_waivers.SynthWaiver]] = []
    unwaived: list[StructuralFinding] = []
    used: set[tuple[str, str]] = set()
    for finding in findings:
        waiver = (
            None if finding.module is None else index.get((finding.module, finding.kind.value))
        )
        if waiver is None:
            unwaived.append(finding)
        else:
            waived.append((finding, waiver))
            used.add((waiver.module, waiver.kind.value))
    unused = tuple(w for w in waivers if (w.module, w.kind.value) not in used)
    return SynthWaiverMatch(tuple(waived), tuple(unwaived), unused)


def report_rows(
    match: SynthWaiverMatch, *, top_comb_loop_note: str | None = None
) -> tuple[tuple[str, str], ...]:
    """``(label, text)`` report rows: each waived finding, each failing one, each unused waiver.

    A failing finding a waiver could accept is followed, once per module and kind,
    by its ready-to-paste entry as indented lines. A combinational loop attributed to
    the top module gets *top_comb_loop_note* when supplied, else, if it spans
    instances, :data:`TOP_COMB_LOOP_HINT`.
    """
    rows = [
        ("WAIVED", f"{describe_finding(finding)}: {waiver.reason}")
        for finding, waiver in match.waived
    ]
    offered: set[str] = set()
    for finding in match.unwaived:
        text = _failing(finding)
        detail = _failing_detail(finding, top_comb_loop_note=top_comb_loop_note)
        if detail is not None and detail not in offered:
            offered.add(detail)
            text += "".join(f"\n    {line}" for line in detail.splitlines())
        rows.append(("CRITICAL", text))
    rows.extend(
        (
            "NOTE",
            f"Synth Waiver {waiver.module} ({waiver.kind.value}) is unused in this Target: "
            "it matched no finding",
        )
        for waiver in match.unused
    )
    return tuple(rows)


def _failing_detail(finding: StructuralFinding, *, top_comb_loop_note: str | None) -> str | None:
    """Indented guidance under a failing finding: a note on the top module or a ready-to-paste waiver."""
    if (
        finding.kind is StructuralFindingKind.COMB_LOOP
        and finding.module is not None
        and finding.instance == ""
    ):
        if top_comb_loop_note is not None:
            return top_comb_loop_note
        if len(finding.instances) > 1:
            return TOP_COMB_LOOP_HINT
    return waiver_entry(finding)


def waiver_entry(finding: StructuralFinding) -> str | None:
    """The ``[[synth_waivers]]`` entry that accepts *finding*; None when no waiver can.

    Its reason is a placeholder the author replaces.
    """
    if finding.module is None or finding.kind is StructuralFindingKind.MULTI_DRIVEN:
        return None
    reason = f"TODO: why {finding.module} holds this {finding.kind.value} on purpose"
    # A JSON string is a TOML basic string.
    fields = {"module": finding.module, "kind": finding.kind.value, "reason": reason}
    return "\n".join(
        ["[[synth_waivers]]"]
        + [f"{key} = {json.dumps(value, ensure_ascii=False)}" for key, value in fields.items()]
    )


def unwaived_summary(unwaived: Sequence[StructuralFinding]) -> str:
    """``2 unwaived structural findings: latch in plat, comb_loop in unattributed``."""
    noun = "finding" if len(unwaived) == 1 else "findings"
    named = ", ".join(describe_finding(finding) for finding in unwaived)
    return f"{len(unwaived)} unwaived structural {noun}: {named}"


def describe_finding(finding: StructuralFinding) -> str:
    """``<kind> in <module>``, plus a loop's instance: ``comb_loop in ro_wrap (u_r0)``."""
    text = f"{finding.kind.value} in {finding.module or 'unattributed'}"
    return text if finding.instance is None else f"{text} ({finding.instance or 'top'})"


def _failing(finding: StructuralFinding) -> str:
    """A failing finding: its place, then the instances of a loop spanning them or its signal."""
    place = describe_finding(finding)
    if (finding.module is None and finding.instances) or len(finding.instances) > 1:
        return f"{place}: " + ", ".join(
            _origin(path, module) for path, module in finding.instances
        )
    return place if finding.signal is None else f"{place}: {finding.signal}"


def _origin(path: str | None, module: str | None) -> str:
    name = "untraced" if path is None else path or "top"
    return name if module is None else f"{name} ({module})"


def project_synth_waivers(work_dir: Path) -> tuple[synth_waivers.SynthWaiver, ...]:
    """The Project's Synth Waivers.

    An invalid ``[[synth_waivers]]`` list raises
    :class:`~booley.config.synth_waivers.SynthWaiverConfigError`.
    """
    from booley.runtime.shared_infra import load_rtl_config

    return synth_waivers.parse_synth_waivers(load_rtl_config(work_dir) or {})


def project_refused_count_keys(flow: str, work_dir: Path) -> tuple[str, ...]:
    """The retired counts the Project's ``[flows.<flow>]`` table sets; each is refused."""
    return synth_waivers.refused_count_keys(flow_section(flow, work_dir))
