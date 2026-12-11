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


def test_report_rows_list_waived_failing_and_unused():
    from booley.config.synth_waivers import SynthWaiver, SynthWaiverKind
    from booley.flows.synth_waivers import (
        StructuralFinding,
        StructuralFindingKind,
        match_synth_waivers,
        report_rows,
    )

    latch, loop = StructuralFindingKind.LATCH, StructuralFindingKind.COMB_LOOP
    waivers = [
        SynthWaiver("icg_wrap", SynthWaiverKind.LATCH, "clock gate"),
        SynthWaiver("ro_wrap", SynthWaiverKind.COMB_LOOP, "ring oscillator"),
        SynthWaiver("inv", SynthWaiverKind.COMB_LOOP, "matches no loop of one instance"),
    ]
    findings = [
        StructuralFinding(latch, "icg_wrap", signal="en_l"),
        StructuralFinding(loop, "ro_wrap", "u_r0", instances=(("u_r0", "ro_wrap"),)),
        StructuralFinding(latch, "plat", signal="q"),
        StructuralFinding(latch, "plat", signal="r"),
        StructuralFinding(loop, None, instances=(("u_i0", "inv"), ("u_i1", "inv"))),
        StructuralFinding(loop, None, instances=(("", "dut"), (None, None))),
        StructuralFinding(latch, None),
        StructuralFinding(StructuralFindingKind.MULTI_DRIVEN, "icg_wrap", signal="gclk"),
    ]

    rows = report_rows(match_synth_waivers(waivers, findings))

    assert rows == (
        ("WAIVED", "latch in icg_wrap: clock gate"),
        ("WAIVED", "comb_loop in ro_wrap (u_r0): ring oscillator"),
        (
            "CRITICAL",
            "latch in plat: q\n"
            "    [[synth_waivers]]\n"
            '    module = "plat"\n'
            '    kind = "latch"\n'
            '    reason = "TODO: why plat holds this latch on purpose"',
        ),
        # One entry per module and kind waives every finding of that pair.
        ("CRITICAL", "latch in plat: r"),
        ("CRITICAL", "comb_loop in unattributed: u_i0 (inv), u_i1 (inv)"),
        ("CRITICAL", "comb_loop in unattributed: top (dut), untraced"),
        ("CRITICAL", "latch in unattributed"),
        ("CRITICAL", "multi_driven in icg_wrap: gclk"),
        ("NOTE", "Synth Waiver inv (comb_loop) is unused in this Target: it matched no finding"),
    )


def _finding(kind: str, module: str | None, *origins: tuple[str | None, str | None]):
    from booley.flows.synth_waivers import StructuralFinding, StructuralFindingKind

    instance = origins[0][0] if len(origins) == 1 and module is not None else None
    return StructuralFinding(StructuralFindingKind(kind), module, instance, instances=origins)


@pytest.mark.parametrize(
    ("finding", "waivable"),
    [
        pytest.param(_finding("latch", "icg_wrap"), True, id="latch"),
        pytest.param(_finding("comb_loop", "ro_wrap", ("u_r0", "ro_wrap")), True, id="loop"),
        pytest.param(_finding("latch", 'odd"name\\x'), True, id="quoted-module"),
        pytest.param(_finding("multi_driven", "icg_wrap"), False, id="multi-driven"),
        pytest.param(_finding("latch", None), False, id="unattributed"),
        pytest.param(
            _finding("comb_loop", None, ("u_i0", "inv"), ("u_i1", "inv")),
            False,
            id="two-instances",
        ),
    ],
)
def test_waiver_entry_loads_and_waives_its_finding(finding, waivable: bool) -> None:
    import tomllib

    from booley.config.synth_waivers import SYNTH_WAIVERS_FLAG, parse_synth_waivers
    from booley.flows.synth_waivers import match_synth_waivers, waiver_entry

    entry = waiver_entry(finding)

    if not waivable:
        assert entry is None
        return
    assert entry is not None
    waivers = parse_synth_waivers(tomllib.loads(entry), frozenset({SYNTH_WAIVERS_FLAG}))
    assert match_synth_waivers(waivers, [finding]).waived == ((finding, waivers[0]),)
    assert waivers[0].reason.startswith(f"TODO: why {finding.module} holds this")
