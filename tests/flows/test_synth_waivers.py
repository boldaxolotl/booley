"""Synth Waiver matcher: a waiver covers a finding of equal kind and module definition."""

from __future__ import annotations


def test_matcher_waives_only_equal_kind_and_module():
    from booley.config.synth_waivers import SynthWaiver, SynthWaiverKind
    from booley.flows.synth_waivers import StructuralFinding, match_synth_waivers

    latch, loop_kind = SynthWaiverKind.LATCH, SynthWaiverKind.COMB_LOOP

    icg = SynthWaiver("icg_wrap", latch, "clock gate")
    ro = SynthWaiver("ro", loop_kind, "ring oscillator")
    first = StructuralFinding(latch, "icg_wrap", "u_icg0")
    second = StructuralFinding(latch, "icg_wrap", "u_icg1")
    loop = StructuralFinding(loop_kind, "ro")
    other_kind = StructuralFinding(loop_kind, "icg_wrap")
    other_module = StructuralFinding(latch, "ro")
    other_case = StructuralFinding(latch, "Icg_wrap")
    untraced = StructuralFinding(loop_kind, None)

    result = match_synth_waivers(
        [icg, ro], [first, other_kind, second, other_module, loop, other_case, untraced]
    )

    assert result.waived == ((first, icg), (second, icg), (loop, ro))
    assert result.unwaived == (other_kind, other_module, other_case, untraced)
    assert result.unused == ()


def test_matcher_reports_every_unmatched_waiver_as_unused():
    from booley.config.synth_waivers import SynthWaiver, SynthWaiverKind
    from booley.flows.synth_waivers import StructuralFinding, match_synth_waivers

    latch, loop_kind = SynthWaiverKind.LATCH, SynthWaiverKind.COMB_LOOP

    a = SynthWaiver("a", latch, "r")
    b = SynthWaiver("b", loop_kind, "r")
    c = SynthWaiver("c", latch, "r")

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
