"""Synth Waiver matcher: a waiver covers a finding of equal kind and module definition."""

from __future__ import annotations


def test_matcher_waives_only_equal_kind_and_module():
    from booley.config.synth_waivers import SynthWaiver, SynthWaiverKind
    from booley.flows.synth_waivers import (
        StructuralFinding,
        StructuralFindingKind,
        match_synth_waivers,
    )

    latch, loop_kind = StructuralFindingKind.LATCH, StructuralFindingKind.COMB_LOOP

    icg = SynthWaiver("icg_wrap", SynthWaiverKind.LATCH, "clock gate")
    ro = SynthWaiver("ro", SynthWaiverKind.COMB_LOOP, "ring oscillator")
    first = StructuralFinding(latch, "icg_wrap", "u_icg0")
    second = StructuralFinding(latch, "icg_wrap", "u_icg1")
    loop = StructuralFinding(loop_kind, "ro")
    other_kind = StructuralFinding(loop_kind, "icg_wrap")
    other_module = StructuralFinding(latch, "ro")
    other_case = StructuralFinding(latch, "Icg_wrap")
    untraced = StructuralFinding(loop_kind, None)
    # No Synth Waiver kind covers a multi-driven net, even in a waived module.
    driven = StructuralFinding(StructuralFindingKind.MULTI_DRIVEN, "icg_wrap", signal="en_l")

    result = match_synth_waivers(
        [icg, ro], [first, other_kind, second, other_module, loop, other_case, untraced, driven]
    )

    assert result.waived == ((first, icg), (second, icg), (loop, ro))
    assert result.unwaived == (other_kind, other_module, other_case, untraced, driven)
    assert result.unused == ()


def test_matcher_reports_every_unmatched_waiver_as_unused():
    from booley.config.synth_waivers import SynthWaiver, SynthWaiverKind
    from booley.flows.synth_waivers import (
        StructuralFinding,
        StructuralFindingKind,
        match_synth_waivers,
    )

    latch = StructuralFindingKind.LATCH

    a = SynthWaiver("a", SynthWaiverKind.LATCH, "r")
    b = SynthWaiver("b", SynthWaiverKind.COMB_LOOP, "r")
    c = SynthWaiver("c", SynthWaiverKind.LATCH, "r")

    result = match_synth_waivers(
        [a, b, c],
        [
            StructuralFinding(latch, "a"),
            StructuralFinding(latch, None),
            StructuralFinding(latch, "b"),
        ],
    )

    assert result.unused == (b, c)
    assert match_synth_waivers([a, b, c], []).unused == (a, b, c)
