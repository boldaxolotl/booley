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


def test_project_reads_its_waivers(tmp_path: Path) -> None:
    from booley.flows.synth_waivers import project_synth_waivers

    (tmp_path / ".booley" / "config").mkdir(parents=True, exist_ok=True)
    waiver = b'[[synth_waivers]]\nmodule = "ro"\nkind = "comb_loop"\nreason = "r"\n'
    (tmp_path / ".booley" / "config" / "booley.toml").write_bytes(waiver)

    assert tuple(w.module for w in project_synth_waivers(tmp_path)) == ("ro",)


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
        StructuralFinding(loop, "dut", "", instances=(("u_i0", "inv"), ("u_i1", "inv"))),
        StructuralFinding(loop, "dut", "", instances=(("u_j0", "inv"), ("u_j1", "inv"))),
        StructuralFinding(
            loop, "ring_ro", "u_ring", instances=(("u_ring.a", "inv"), ("u_ring.b", "nand2"))
        ),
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
        (
            "CRITICAL",
            "comb_loop in dut (top): u_i0 (inv), u_i1 (inv)\n"
            "    Put an intentional loop in a dedicated wrapper module that holds nothing else, "
            "and name it in [[synth_waivers]].",
        ),
        # The hint is offered once, and never stands in for a waiver entry.
        ("CRITICAL", "comb_loop in dut (top): u_j0 (inv), u_j1 (inv)"),
        (
            "CRITICAL",
            "comb_loop in ring_ro (u_ring): u_ring.a (inv), u_ring.b (nand2)\n"
            "    [[synth_waivers]]\n"
            '    module = "ring_ro"\n'
            '    kind = "comb_loop"\n'
            '    reason = "TODO: why ring_ro holds this comb_loop on purpose"',
        ),
        ("CRITICAL", "comb_loop in unattributed: top (dut), untraced"),
        ("CRITICAL", "latch in unattributed"),
        ("CRITICAL", "multi_driven in icg_wrap: gclk"),
        ("NOTE", "Synth Waiver inv (comb_loop) is unused in this Target: it matched no finding"),
    )


def test_report_rows_replaces_top_comb_loop_waiver_with_note() -> None:
    from booley.flows import synth_waivers as sw

    latch, loop = sw.StructuralFindingKind.LATCH, sw.StructuralFindingKind.COMB_LOOP
    findings = [
        sw.StructuralFinding(loop, "top", ""),
        sw.StructuralFinding(loop, "top", ""),
        sw.StructuralFinding(loop, "al", "u_al"),
        sw.StructuralFinding(latch, "top", ""),
        sw.StructuralFinding(loop, None, ""),
    ]
    match = sw.match_synth_waivers([], findings)

    rows = sw.report_rows(match, top_comb_loop_note="Line one.\nLine two.")

    assert [label for label, _ in rows] == ["CRITICAL"] * 5
    assert rows[0][1] == "comb_loop in top (top)\n    Line one.\n    Line two."
    assert rows[1][1] == "comb_loop in top (top)"
    assert '    [[synth_waivers]]\n    module = "al"\n    kind = "comb_loop"' in rows[2][1]
    assert '    [[synth_waivers]]\n    module = "top"\n    kind = "latch"' in rows[3][1]
    assert rows[4][1] == "comb_loop in unattributed (top)"
    assert '    [[synth_waivers]]\n    module = "top"' in sw.report_rows(match)[0][1]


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

    from booley.config.synth_waivers import parse_synth_waivers
    from booley.flows.synth_waivers import match_synth_waivers, waiver_entry

    entry = waiver_entry(finding)

    if not waivable:
        assert entry is None
        return
    assert entry is not None
    waivers = parse_synth_waivers(tomllib.loads(entry))
    assert match_synth_waivers(waivers, [finding]).waived == ((finding, waivers[0]),)
    assert waivers[0].reason.startswith(f"TODO: why {finding.module} holds this")
