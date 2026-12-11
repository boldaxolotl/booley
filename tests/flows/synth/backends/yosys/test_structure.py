"""The structure check: latches and multi-driven nets per module definition (#7183).

The captures hold real Yosys 0.71+ output for one RTL (the ``rtl.sv`` section of
the sv2v capture): an ICG wrapper instantiated twice, one definition under two
parameter values and two type parameters, the latches Verilator misses, a latch
and a multi-driven net that ``synth`` removes, two multi-driven nets in one
module, a tristate bus, a short across two instances, and an inverter loop.
"""

from __future__ import annotations

from collections import Counter
from pathlib import Path

import pytest

from booley.flows.synth.backends.pipeline import SynthSpec, configure_synthesis
from booley.flows.synth.mode import SynthMode
from booley.flows.synth.timing import StaTimingConfig
from tests.flows.synth.captured_yosys import load_capture

_LATCHES = [
    ("latch", "icg_wrap", "en_l"),
    ("latch", "plat", "q"),
    ("latch", "tlat", "q"),
    ("latch", "misses", "y"),
    ("latch", "misses", "v"),
    ("latch", "misses", "s"),
    ("latch", "dead", "l"),
]
# read_verilog names sv2v's conflicting internal nets only by cell; slang keeps the net.
_MULTI_DRIVEN = {
    "sv2v": [
        ("multi_driven", "dead", None),
        ("multi_driven", "drv", None),
        ("multi_driven", "drv", None),
        ("multi_driven", "dut", "sh"),
    ],
    "slang": [
        ("multi_driven", "dead", "md"),
        ("multi_driven", "drv", "n"),
        ("multi_driven", "drv", "m"),
        ("multi_driven", "dut", "sh"),
    ],
}


def _spec(frontend: str, build: Path, **overrides) -> SynthSpec:
    fields = {
        "design_name": "dut",
        "sources": (build / "rtl.sv",),
        "inc_dirs": (),
        "defines": (),
        "params": {},
        "liberty": Path("/pdk/lib.lib"),
        "liberty_found": True,
        "flatten": True,
        "abc_recipe": None,
        "frontend": frontend,
        "timing": StaTimingConfig(mode=SynthMode.LOGICAL),
        "structure_check": True,
    }
    fields.update(overrides)
    return SynthSpec(**fields)


def _parse(frontend: str, *, flatten: bool, text: str | None = None):
    from booley.flows.synth.backends.yosys.structure import parse_structure_report

    if text is None:
        text = load_capture(f"structure_{frontend}_yosys_0_71.txt")["structure_dut.txt"]
    return parse_structure_report(text, frontend=frontend, top="dut", flatten=flatten)


def _rows(findings) -> Counter[tuple[str, str | None, str | None]]:
    return Counter((f.kind.value, f.module, f.signal) for f in findings)


@pytest.mark.parametrize("frontend", ["sv2v", "slang"])
def test_structure_script_ignores_flatten(tmp_path, frontend):
    build = tmp_path / "build"
    captured = load_capture(f"structure_{frontend}_yosys_0_71.txt")["structure.ys"]

    scripts = set()
    for flatten in (True, False):
        configure_synthesis(_spec(frontend, build, flatten=flatten), build)
        scripts.add((build / "structure.ys").read_text(encoding="utf-8"))

    assert scripts == {captured}
    assert "flatten" not in captured
    assert captured.count("--keep-hierarchy") == (frontend == "slang")
    # The Target's own hierarchy option wins; read_slang rejects a repeat.
    own = _spec(frontend, build, slang_options=("--best-effort-hierarchy",))
    configure_synthesis(own, build)
    assert "--keep-hierarchy" not in (build / "structure.ys").read_text(encoding="utf-8")
    configure_synthesis(_spec(frontend, build, structure_check=False), build)
    assert not (build / "structure.ys").exists()


@pytest.mark.parametrize(
    ("frontend", "flatten"),
    [
        pytest.param("sv2v", True, id="sv2v-flat"),
        pytest.param("sv2v", False, id="sv2v-hier"),
        pytest.param("slang", True, id="slang-flat"),
        pytest.param("slang", False, id="slang-hier"),
    ],
)
def test_captured_findings_name_each_definition_once(frontend, flatten):
    # slang lowers each incomplete always_comb to a hold loop of muxes and
    # buffers, read_verilog to $dlatch cells: both are one latch per signal.
    # Two instances, parameter values and type parameters never multiply a
    # finding; the inverter loop in `osc` is not a latch. Flattening merges the
    # tristate bus in the main script, so it is a finding only without it.
    findings = _parse(frontend, flatten=flatten)

    assert findings is not None
    bus = [] if flatten else [("multi_driven", "dut", "bus")]
    assert _rows(findings) == Counter(_LATCHES + _MULTI_DRIVEN[frontend] + bus)
    assert {f.instance for f in findings} == {None}


@pytest.mark.parametrize(
    ("module", "frontend", "expected"),
    [
        ("$paramod\\plat\\W=s32'00000000000000000000000000000100", "sv2v", "plat"),
        ("$paramod$1a2b\\plat", "sv2v", "plat"),
        ("tlat_BDC73", "sv2v", "tlat"),
        ("$paramod\\tvlat_901D0\\W=s32'00000000000000000000000000000010", "sv2v", "tvlat"),
        ("icg_wrap", "sv2v", "icg_wrap"),
        ("$abstract\\plat", "sv2v", None),
        ("plat$dut.u_p4", "slang", "plat"),
        ("leaf$dut.u_a.u_b", "slang", "leaf"),
        ("dut", "slang", "dut"),
        ("other", "slang", None),
        ("$dut.u_x", "slang", None),
    ],
)
def test_definition_name(module, frontend, expected):
    from booley.flows.synth.backends.yosys.structure import definition_name

    assert definition_name(module, frontend=frontend, top="dut") == expected


def test_captured_removed_structures_are_recorded():
    # The main script's checks and stat see the design after `synth`: the
    # `dead` latch and its multi-driven net are gone there.
    capture = load_capture("structure_sv2v_yosys_0_71.txt")
    assert "u_d." not in capture["premap_check_dut.txt"]
    assert "=== dead ===" in capture["stat_dut.txt"]
    assert "DLH_X1" not in capture["stat_dut.txt"]
    assert "DLL_X1" not in capture["stat_dut.txt"]

    findings = _parse("sv2v", flatten=True)

    assert findings is not None
    rows = _rows(findings)
    assert rows[("latch", "dead", "l")] == 1
    assert rows[("multi_driven", "dead", None)] == 1
    # A check that did not complete records nothing.
    truncated = capture["structure_dut.txt"].rsplit("Found and reported", 1)[0]
    assert _parse("sv2v", flatten=True, text=truncated) is None


@pytest.mark.parametrize("frontend", ["sv2v", "slang"])
def test_captured_edges(frontend):
    # A latch on each of two block-local variables (slang names neither), a
    # type and a value parameter together, a tristate port shorted to a module
    # input, and a loop through a mux select, which is no latch.
    from booley.flows.synth.backends.yosys.structure import parse_structure_report

    report = load_capture("structure_edges_yosys_0_71.txt")[f"{frontend}/structure_rev.txt"]

    findings = parse_structure_report(report, frontend=frontend, top="rev", flatten=True)

    assert findings is not None
    locals_ = {"sv2v": ["sv2v_autoblock_1.t", "sv2v_autoblock_2.u"], "slang": [None, None]}
    assert _rows(findings) == Counter(
        [("latch", "tvlat", "q"), ("multi_driven", "rev", "mix")]
        + [("latch", "locals", signal) for signal in locals_[frontend]]
    )


# Real Yosys 0.71+ check output: a constant conflict, a 2-bit net driven twice
# (one warning per bit), and a wire with no driver. The test adds the module
# lines and the latch listing.
_EDGE_CHECK = """\
7. Executing CHECK pass (checking for obvious problems).
Checking module dut...
Warning: Drivers conflicting with a constant 1'0 driver:
    module input x[0]
Warning: multiple conflicting drivers for dut.\\b [1]:
    module input b[1]
    module input a[1]
Warning: multiple conflicting drivers for dut.\\b [0]:
    module input b[0]
    module input a[0]
Warning: Wire dut.\\undriven is used but has no driver.
Found and reported 4 problems.
"""


def test_each_net_counts_once_and_unnamed_latches_count():
    # A latch whose output is an internal net has no signal; one whose output
    # drives nothing is listed by its cell only, and each such cell counts.
    listing = (
        "BOOLEY_LATCH_CELLS\n"
        "leaf/$auto$proc_dlatch.cc:649:proc_dlatch$7\n"
        "leaf/$auto$proc_dlatch.cc:649:proc_dlatch$8\n"
        "kid/$auto$proc_dlatch.cc:649:proc_dlatch$9\n"
        "BOOLEY_LATCH_SIGNALS\n"
        "kid/$auto$proc_dlatch.cc:649:proc_dlatch$9_Q\n"
        "BOOLEY_TRISTATE_PORTS\n\n"
    )
    check = _EDGE_CHECK.replace(
        "Checking module dut...",
        "Checking module leaf...\nChecking module kid...\nChecking module dut...",
    )

    findings = _parse("sv2v", flatten=False, text=listing + check)

    assert findings is not None
    assert _rows(findings) == Counter(
        [
            ("latch", "leaf", None),
            ("latch", "leaf", None),
            ("latch", "kid", None),
            ("multi_driven", "dut", None),
            ("multi_driven", "dut", "b"),
        ]
    )
