"""The structure check: latches and multi-driven nets per module definition (#7183),
combinational loops per instance (#7184).

The captures hold real Yosys 0.71+ (b4c586fd3) output for one RTL (the ``rtl.sv``
section of the sv2v capture): an ICG wrapper instantiated twice, one definition
under two parameter values and two type parameters, the latches Verilator
misses, a latch and a multi-driven net that ``synth`` removes, two multi-driven
nets in one module, a tristate bus, a short across two instances, and an
inverter loop. The loops capture has its own RTL, and a ``named`` one for named cells.
The ``verilog`` cases judge the sv2v captures: a plain-Verilog Target whose source is
sv2v's output gives the same report, with sv2v's specialized modules as definitions.
"""

from __future__ import annotations

import re
from collections import Counter
from fnmatch import fnmatchcase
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


#: Whose captured report a frontend's Yosys prints.
_READER = {"sv2v": "sv2v", "verilog": "sv2v", "slang": "slang"}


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
    }
    fields.update(overrides)
    return SynthSpec(**fields)


def _parse(frontend: str, *, flatten: bool, text: str | None = None, **options: bool):
    from booley.flows.synth.backends.yosys.structure import parse_structure_report

    if text is None:
        text = load_capture(f"structure_{_READER[frontend]}_yosys_0_71.txt")["structure_dut.txt"]
    return parse_structure_report(text, frontend=frontend, top="dut", flatten=flatten, **options)


def _rows(findings) -> Counter[tuple[str, str | None, str | None]]:
    return Counter((f.kind.value, f.module, f.signal) for f in findings)


def _loops(findings) -> Counter[tuple[str | None, str | None, tuple]]:
    return Counter((f.module, f.instance, f.instances) for f in findings if f.kind == "comb_loop")


def test_verilog_defines_keep_spaces_in_both_scripts(tmp_path):
    build = tmp_path / "build"

    configure_synthesis(_spec("verilog", build, defines=('MSG="a; b"', "FLAG")), build)

    header = (build / "booley_defines.vh").read_text(encoding="utf-8")
    assert header == '`define MSG "a; b"\n`define FLAG\n'
    for script in ("synth.ys", "structure.ys"):
        lines = (build / script).read_text(encoding="utf-8").splitlines()
        [read] = [line for line in lines if line.startswith("read_verilog")]
        assert read.split()[1] == "booley_defines.vh"


@pytest.mark.parametrize("frontend", ["sv2v", "slang"])
def test_structure_script_ignores_flatten(tmp_path, frontend):
    build = tmp_path / "build"
    captured = load_capture(f"structure_{frontend}_yosys_0_71.txt")["structure.ys"]

    scripts = set()
    for flatten in (True, False):
        configure_synthesis(_spec(frontend, build, flatten=flatten), build)
        scripts.add((build / "structure.ys").read_text(encoding="utf-8"))

    assert scripts == {captured}
    lines = captured.splitlines()
    # proc -noopt (and slang's --no-proc) keep a loop a constant gates.
    assert "proc -noopt" in lines
    assert captured.count("--no-proc") == (frontend == "slang")
    assert captured.count("--keep-hierarchy") == (frontend == "slang")
    # The per-module check runs first; then a flattened copy, whatever the spec says.
    flatten_at = lines.index("flatten")
    assert lines.count("flatten") == 1
    assert lines[flatten_at - 2 : flatten_at] == [
        "setattr -mod -unset keep_hierarchy",
        "setattr -unset keep_hierarchy",
    ]
    assert lines.index("tee -q -a structure_dut.txt check") < flatten_at
    assert lines[-1] == "tee -q -a structure_dut.txt check"
    from booley.flows.synth.backends.yosys.core import structure_traces_instances

    assert structure_traces_instances(_spec(frontend, build))
    # The Target's own options win; read_slang rejects a repeat.
    own = _spec(frontend, build, slang_options=("--best-effort-hierarchy", "-no-proc"))
    configure_synthesis(own, build)
    script = (build / "structure.ys").read_text(encoding="utf-8")
    assert "--keep-hierarchy" not in script
    assert "--no-proc" not in script
    # Only a bare --keep-hierarchy lets slang name each cell's instance.
    for option, traced in (
        ("--keep-hierarchy", True),
        ("-keep-hierarchy", True),
        ("--best-effort-hierarchy", frontend == "sv2v"),
        ("--keep-hierarchy=false", frontend == "sv2v"),
    ):
        assert (
            structure_traces_instances(_spec(frontend, build, slang_options=(option,))) is traced
        )


_RO_WRAP = [
    ("ro_wrap", "u_r0", (("u_r0", "ro_wrap"),)),
    ("ro_wrap", "u_bank.g[0].u_r", (("u_bank.g[0].u_r", "ro_wrap"),)),
]
_LOOPS = [
    *_RO_WRAP,
    ("dut", "", (("u_i0", "inv"), ("u_i1", "inv"))),
    ("dut", "", (("u_m", "inv"), ("u_n", "nand2"))),
    ("gated", "u_g", (("u_g", "gated"),)),
    ("vring", "u_v", (("u_v", "vring"),)),
]


@pytest.mark.parametrize(
    ("frontend", "flatten", "options"),
    [
        pytest.param("sv2v", True, {}, id="sv2v-flat"),
        pytest.param("sv2v", False, {}, id="sv2v-hier"),
        pytest.param("verilog", True, {}, id="verilog-flat"),
        pytest.param("verilog", False, {}, id="verilog-hier"),
        pytest.param("slang", True, {}, id="slang-flat"),
        pytest.param("slang", False, {}, id="slang-hier"),
        pytest.param("slang", True, {"traced": False}, id="slang-untraced"),
    ],
)
def test_captured_loops(frontend, flatten, options):
    # One wrapper twice (once in a generate block): one loop per instance. A
    # ring through two instances of one definition, kept by keep_hierarchy, and
    # one through two definitions: the top module. A constant-gated loop
    # stays; a feed-forward chain is none; a 4-bit ring is one loop, not four.
    text = load_capture("structure_loops_yosys_0_71.txt")[f"{_READER[frontend]}/structure_dut.txt"]

    findings = _parse(frontend, flatten=flatten, text=text, **options)

    assert findings is not None
    assert {f.kind.value for f in findings} == {"comb_loop"}
    if not options:
        assert _loops(findings) == Counter(_LOOPS)
    else:
        # Untraced cells name no instance: every loop fails rather than misattributes.
        assert _loops(findings) == Counter({(None, None, ((None, None),)): 6})


@pytest.mark.parametrize(
    ("frontend", "flatten"),
    [
        pytest.param("sv2v", True, id="sv2v-flat"),
        pytest.param("sv2v", False, id="sv2v-hier"),
        pytest.param("verilog", True, id="verilog-flat"),
        pytest.param("verilog", False, id="verilog-hier"),
        pytest.param("slang", True, id="slang-flat"),
        pytest.param("slang", False, id="slang-hier"),
    ],
)
def test_captured_ring_of_instances(frontend, flatten):
    # A wrapper whose ring runs through a nand2 and two inv instances, one in a
    # generate block: the loop belongs to the wrapper. A stage whose definition
    # Yosys cannot name leaves the loop unattributed.
    text = load_capture("structure_loops_yosys_0_71.txt")[
        f"ring/{_READER[frontend]}/structure_dut.txt"
    ]
    stages = (("u_ring.g[0].u_inv", "inv"), ("u_ring.u_inv0", "inv"), ("u_ring.u_nand", "nand2"))

    findings = _parse(frontend, flatten=flatten, text=text)

    assert findings is not None
    assert _loops(findings) == Counter([("ring_ro", "u_ring", stages)])

    unknown = {"sv2v": "$abstract\\nand2", "slang": "nand2$other.x"}[_READER[frontend]]
    renamed = re.sub(
        r'(u_ring\.u_nand\n(?:  .*\n)*?  \(\* module=")[^"]+',
        lambda match: match.group(1) + unknown,
        text,
    )
    assert renamed != text

    findings = _parse(frontend, flatten=flatten, text=renamed)

    assert findings is not None
    assert _loops(findings) == Counter([(None, None, (*stages[:2], ("u_ring.u_nand", None)))])


@pytest.mark.parametrize("frontend", ["sv2v", "slang", "verilog"])
def test_captured_named_cells(frontend):
    # An instance named like a report header keeps its scope; slang names gate
    # primitive cells without $flatten, so each sits in its instance, or the top.
    text = load_capture("structure_loops_yosys_0_71.txt")[
        f"named/{_READER[frontend]}/structure_dut.txt"
    ]

    findings = _parse(frontend, flatten=True, text=text)

    assert findings is not None
    assert _loops(findings) == Counter(
        [("ro_prim", "BOOLEY_LOOPS", (("BOOLEY_LOOPS", "ro_prim"),)), ("dut", "", (("", "dut"),))]
    )


@pytest.mark.parametrize(
    ("frontend", "flatten"),
    [
        pytest.param("sv2v", True, id="sv2v-flat"),
        pytest.param("sv2v", False, id="sv2v-hier"),
        pytest.param("verilog", True, id="verilog-flat"),
        pytest.param("verilog", False, id="verilog-hier"),
        pytest.param("slang", True, id="slang-flat"),
        pytest.param("slang", False, id="slang-hier"),
    ],
)
def test_captured_findings_name_each_definition_once(frontend, flatten):
    # slang lowers each incomplete always_comb to a hold loop of muxes and
    # buffers, read_verilog to $dlatch cells: both are one latch per signal.
    # Two instances, parameter values and type parameters never multiply a
    # finding; the inverter loop in `osc` is a loop, not a latch. Flattening
    # merges the tristate bus in the main script, so it is a finding only
    # without it.
    findings = _parse(frontend, flatten=flatten)

    assert findings is not None
    bus = [] if flatten else [("multi_driven", "dut", "bus")]
    loop = [("comb_loop", "osc", None)]
    latches = _LATCHES
    if frontend == "verilog":  # each sv2v specialization is a definition of its own
        types = [("latch", name, "q") for name in ("tlat_BDC73", "tlat_731D2")]
        latches = [row for row in _LATCHES if row[1] != "tlat"] + types
    multi_driven = _MULTI_DRIVEN[_READER[frontend]]
    assert _rows(findings) == Counter(latches + multi_driven + bus + loop)
    assert {f.instance for f in findings if f.kind != "comb_loop"} == {None}
    assert _loops(findings) == Counter([("osc", "u_o", (("u_o", "osc"),))])


@pytest.mark.parametrize(
    ("module", "frontend", "expected"),
    [
        ("$paramod\\plat\\W=s32'00000000000000000000000000000100", "sv2v", "plat"),
        ("$paramod$1a2b\\plat", "sv2v", "plat"),
        ("tlat_BDC73", "sv2v", "tlat"),
        ("$paramod\\tvlat_901D0\\W=s32'00000000000000000000000000000010", "sv2v", "tvlat"),
        ("icg_wrap", "sv2v", "icg_wrap"),
        ("$abstract\\plat", "sv2v", None),
        ("crc_00010", "verilog", "crc_00010"),
        ("$paramod\\crc_00010\\W=s32'00000000000000000000000000000100", "verilog", "crc_00010"),
        ("plat$dut.u_p4", "slang", "plat"),
        ("leaf$dut.u_a.u_b", "slang", "leaf"),
        ("dut", "slang", "dut"),
        ("other", "slang", None),
        ("$dut.u_x", "slang", None),
    ],
)
def test_definition_name(module, frontend, expected):
    from booley.flows.yosys_frontend import definition_name, module_patterns

    assert definition_name(module, frontend=frontend, top="dut") == expected
    if expected not in (None, "dut"):
        # What Yosys matches: the module's name, and the ``hdlname`` of a ``$paramod`` copy.
        names = {module, f"A:hdlname={module.split(chr(92))[1]}" if "\\" in module else module}
        patterns = module_patterns(expected, frontend=frontend, top="dut")
        assert any(fnmatchcase(name, pattern) for name in names for pattern in patterns)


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


@pytest.mark.parametrize("frontend", ["sv2v", "slang", "verilog"])
def test_captured_edges(frontend):
    # A latch on each of two block-local variables (slang names neither), a
    # type and a value parameter together, a tristate port shorted to a module
    # input, and a loop through a mux select, which is no latch.
    from booley.flows.synth.backends.yosys.structure import parse_structure_report

    report = load_capture("structure_edges_yosys_0_71.txt")[
        f"{_READER[frontend]}/structure_rev.txt"
    ]

    findings = parse_structure_report(report, frontend=frontend, top="rev", flatten=True)

    assert findings is not None
    locals_ = {"sv2v": ["sv2v_autoblock_1.t", "sv2v_autoblock_2.u"], "slang": [None, None]}
    typed = "tvlat_901D0" if frontend == "verilog" else "tvlat"
    assert _rows(findings) == Counter(
        [("latch", typed, "q"), ("multi_driven", "rev", "mix"), ("comb_loop", "selloop", None)]
        + [("latch", "locals", signal) for signal in locals_[_READER[frontend]]]
    )
    assert _loops(findings) == Counter([("selloop", "u_s", (("u_s", "selloop"),))])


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
    flattened = (
        "BOOLEY_SCOPES\nBOOLEY_LOOPS\n"
        "9. Executing CHECK pass (checking for obvious problems).\n"
        "Checking module dut...\nFound and reported 0 problems.\n"
    )

    findings = _parse("sv2v", flatten=False, text=listing + check + flattened)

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


def test_dotted_instance_names_are_not_nested_instances():
    # Instances escaped as `\u.a` and `\u.b` under the top module share the
    # `u.` prefix of an unrelated instance `u`: flatten marks real nesting with
    # `.\`, so their ring belongs to the top module, not to `u`'s module.
    listing = "BOOLEY_LATCH_CELLS\nBOOLEY_LATCH_SIGNALS\nBOOLEY_TRISTATE_PORTS\n\n"
    check = "9. Executing CHECK pass.\nChecking module dut...\nFound and reported 0 problems.\n"
    scopes = 'BOOLEY_SCOPES\nu\n  (* module="wrapper" *)\nu.a\n  (* module="inv" *)\n'
    scopes += 'u.b\n  (* module="inv" *)\n\nBOOLEY_LOOPS\n'
    loop = (
        "9. Executing CHECK pass.\nChecking module dut...\n"
        "Warning: found logic loop in module dut:\n"
        "    cell $flatten\\u.a.$not$1 ($not) source: x.v:1.1-1.2\n"
        "      A[0] --> Y[0]\n"
        "    cell $flatten\\u.b.$not$2 ($not) source: x.v:2.1-2.2\n"
        "      A[0] --> Y[0]\n"
        "Found and reported 1 problems.\n"
    )

    findings = _parse("sv2v", flatten=True, text=listing + check + scopes + loop)

    assert findings is not None
    assert _loops(findings) == Counter([("dut", "", (("u.a", "inv"), ("u.b", "inv")))])

    nested = loop.replace("\\u.a.", "\\u.\\a.").replace("\\u.b.", "\\u.\\b.")

    findings = _parse("sv2v", flatten=True, text=listing + check + scopes + nested)

    assert findings is not None
    assert _loops(findings) == Counter([("wrapper", "u", (("u.a", "inv"), ("u.b", "inv")))])
