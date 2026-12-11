"""Synth Waiver matcher: a waiver covers a finding of equal kind and module definition."""

from __future__ import annotations

from pathlib import Path

import pytest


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
    # No waiver kind names multiple drivers, so a waived module never covers them.
    multi_driven = StructuralFinding(StructuralFindingKind.MULTI_DRIVEN, "icg_wrap", "u_icg0")
    driven = StructuralFinding(StructuralFindingKind.MULTI_DRIVEN, "icg_wrap", signal="en_l")

    result = match_synth_waivers(
        [icg, ro],
        [
            first,
            other_kind,
            second,
            other_module,
            loop,
            other_case,
            untraced,
            multi_driven,
            driven,
        ],
    )

    assert result.waived == ((first, icg), (second, icg), (loop, ro))
    assert result.unwaived == (
        other_kind,
        other_module,
        other_case,
        untraced,
        multi_driven,
        driven,
    )
    assert result.unused == ()


def test_matcher_reports_every_unmatched_waiver_as_unused():
    from booley.config.synth_waivers import SynthWaiver, SynthWaiverKind
    from booley.flows.synth_waivers import (
        StructuralFinding,
        StructuralFindingKind,
        match_synth_waivers,
    )

    latch, loop_kind = SynthWaiverKind.LATCH, SynthWaiverKind.COMB_LOOP

    a = SynthWaiver("a", latch, "r")
    b = SynthWaiver("b", loop_kind, "r")
    c = SynthWaiver("c", latch, "r")
    found = StructuralFindingKind.LATCH

    result = match_synth_waivers(
        [a, b, c],
        [
            StructuralFinding(found, "a"),
            StructuralFinding(found, None),
            StructuralFinding(found, "b"),
        ],
    )

    assert result.unused == (b, c)
    assert match_synth_waivers([a, b, c], []).unused == (a, b, c)


@pytest.mark.parametrize(
    ("features", "expected"),
    [
        pytest.param(b"", None, id="flag-off"),
        pytest.param(b'[features]\nenable = "synth-waivers"\n', None, id="invalid-features"),
        pytest.param(b'[features]\nenable = ["synth-waivers"]\n', ("ro",), id="flag-on"),
    ],
)
def test_project_reads_its_waivers_only_with_the_flag_on(
    tmp_path: Path, features: bytes, expected: tuple[str, ...] | None
) -> None:
    from booley.flows.synth_waivers import project_synth_waivers

    (tmp_path / ".booley").mkdir()
    waiver = b'[[synth_waivers]]\nmodule = "ro"\nkind = "comb_loop"\nreason = "r"\n'
    (tmp_path / ".booley" / "booley.toml").write_bytes(features + waiver)

    waivers = project_synth_waivers(tmp_path)

    assert (None if waivers is None else tuple(w.module for w in waivers)) == expected
