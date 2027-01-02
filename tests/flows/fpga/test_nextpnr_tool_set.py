"""What the nextpnr tool set keeps of a build, without running its tools."""

import json
from pathlib import Path

import pytest

from booley.flows.base import SubprocessResult
from booley.flows.fpga.backends.nextpnr import outcome, structural
from booley.flows.fpga.backends.nextpnr.tool_set import NEXTPNR
from booley.flows.fpga.metrics import FpgaMetrics
from booley.flows.fpga.tool_set import FpgaBuild
from booley.flows.source_paths import ProjectSourcePaths

_RECORDED = Path(__file__).resolve().parents[2] / "fixtures/nextpnr_structural/recorded.json"
_PRODUCER = {"version": 1, "run_id": "r", "source_revision": "s", "source_sha256": "h"}
_BUFFER = {"USER_SIGNAL_TO_GLOBAL_BUFFER": "input", "GLOBAL_BUFFER_OUTPUT": "output"}
_ICE40_BELS = ("ICESTORM_LC", "ICESTORM_RAM")
_BELS = ("TRELLIS_COMB", "TRELLIS_FF", "DP16KD", "MULT18X18D")


def _finished_build(work_root: Path) -> FpgaBuild:
    """A build directory as a finished run of a design with one latch leaves it."""
    recorded = json.loads(_RECORDED.read_text(encoding="utf-8"))["clock-gate"]
    report = {"utilization": {bel: {"used": 1} for bel in _BELS}, "fmax": {}, "critical_paths": []}
    netlist = {"modules": {"top": {"attributes": {"top": "1"}, "netnames": {}, "cells": {}}}}
    files = dict.fromkeys((*outcome.OUTPUTS, *structural.OUTPUTS), "")
    files |= {outcome.REPORT: report, outcome.NETLIST: netlist, **recorded["files"]}
    for name, content in files.items():
        text = content if isinstance(content, str) else json.dumps(content)
        (work_root / name).write_bytes(text.encode())
    return FpgaBuild(
        work_dir=work_root,
        work_root=work_root,
        command=("sh", "build.sh"),
        fingerprint="key",
        rtl_frontend=recorded["frontend"],
    )


def test_a_stored_build_returns_its_structural_findings(tmp_path: Path) -> None:
    build = _finished_build(tmp_path)
    NEXTPNR.store(build, min_mtime=None, producer_evidence={**_PRODUCER, "recipe_sha256": "c"})

    stored = NEXTPNR.load_stored(build)

    assert stored is not None
    assert stored.structural_findings == NEXTPNR.read_findings(build, min_mtime=None)
    assert [finding.module for finding in stored.structural_findings or ()] == ["icg"]
    assert (stored.latches, stored.comb_loops, stored.multi_driven) == (1, 0, 0)
    assert stored.cached


def test_a_killed_run_leaves_no_output_of_the_last_build(tmp_path: Path) -> None:
    build = _finished_build(tmp_path)

    def killed(_command: list[str]) -> SubprocessResult:
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        NEXTPNR.run(build, killed)

    assert not list(tmp_path.iterdir())
    assert NEXTPNR.read_findings(build, min_mtime=None) is None


@pytest.mark.parametrize(
    ("kind", "ports", "parameters", "mhz", "slack"),
    [
        ("2F_CORE", "A B", {"DIVF": "11", "DIVQ": "1", "PORTB": "GENCLK_HALF"}, (200, 100), 1.0),
        (
            "2F_CORE",
            "A B",
            {"PATH": "PHASE_AND_DELAY", "PORTB": "SHIFTREG_90deg"},
            (400, 100),
            -1.5,
        ),
        ("2_PAD", "A B", {"DIVF": "11", "DIVQ": "1"}, (100, 200), 1.0),
        ("CORE", "in ", {"PATH": "DELAY", "DIVR": "1", "DIVF": "10"}, (100, 150), -0.667),
        ("CORE", "in ", {"PATH": "001", "DIVF": "111", "DIVQ": "10"}, (100, 200), 1.0),
    ],
    ids=["half-rate", "quarter-turn", "input-passed-on", "ratio-to-the-input", "numeric-path"],
)
def test_ice40_path_between_pll_clocks_has_its_shortest_budget(
    tmp_path: Path, kind: str, ports: str, parameters: dict, mhz: tuple[int, int], slack: float
) -> None:
    """A 4 ns path from clock ``f`` to clock ``g``."""
    build = _finished_build(tmp_path)
    names = {"PATH": "FEEDBACK_PATH", "PORTB": "PLLOUT_SELECT_PORTB"}
    pad = "PACKAGEPIN" if kind.endswith("PAD") else "REFERENCECLK"
    launch, capture = ports.split(" ")
    outputs = {f"PLLOUTGLOBAL{capture}": [3], "LOCK": [4]}
    outputs |= {f"PLLOUTGLOBAL{launch}": [2]} if launch != "in" else {}
    pll = {
        "type": f"SB_PLL40_{kind}",
        "parameters": {names.get(name, name): value for name, value in parameters.items()},
        "port_directions": {pad: "input", **dict.fromkeys(outputs, "output")},
        "connections": {pad: [2 if launch == "in" else 1], **outputs},
    }
    netnames = {name: {"bits": [bit]} for name, bit in (("f", 2), ("g", 3))}
    top = {"attributes": {"top": "1"}, "netnames": netnames, "cells": {"pll": pll}}
    clocks = ("f$SB_IO_IN_$glb_clk", "g")
    report = {
        "utilization": {"ICESTORM_LC": {"used": 0}, "ICESTORM_RAM": {"used": 0}},
        "fmax": {
            net: {"achieved": 1000, "constraint": rate}
            for net, rate in zip(clocks, mhz, strict=True)
        },
        "critical_paths": [
            {"from": f"posedge {clocks[0]}", "to": "posedge g", "path": [{"delay": 4.0}]}
        ],
    }
    log = "".join(
        f"Info:     Derived frequency constraint of {rate:.1f} MHz for net {net}\n"
        for net, rate in zip("fg", mhz, strict=True)
    )
    (tmp_path / outcome.NETLIST).write_text(json.dumps({"modules": {"top": top}}), "utf-8")
    (tmp_path / outcome.REPORT).write_text(json.dumps(report), "utf-8")
    (tmp_path / outcome.NEXTPNR_LOG).write_text(log, "utf-8")

    metrics, _ = NEXTPNR.read_run(build, SubprocessResult(0), ProjectSourcePaths())

    assert metrics.infra_error == ""
    assert metrics.wns_ns == slack


def test_a_clock_named_like_a_global_net_keeps_its_own_row(tmp_path: Path) -> None:
    build = _finished_build(tmp_path)
    # The slow one of each pair comes first.
    clocks = {"clk_$glb_clk": 50, "clk": 200, "f$SB_IO_IN": 40, "f": 300}
    top = {
        "attributes": {"top": "1"},
        "netnames": {net: {"bits": [bit]} for bit, net in enumerate(clocks, 2)},
        "cells": {},
    }
    report = {
        "utilization": {
            key: {"used": 0} for key in ("TRELLIS_COMB", "TRELLIS_FF", "DP16KD", "MULT18X18D")
        },
        "fmax": {
            promoted: {"achieved": mhz, "constraint": 100}
            for promoted, mhz in zip(
                ("$glbnet$clk_$glb_clk", "$glbnet$clk", "f$SB_IO_IN_$glb_clk", "f_$glb_clk"),
                clocks.values(),
                strict=True,
            )
        },
        "critical_paths": [],
    }
    (tmp_path / outcome.NETLIST).write_text(json.dumps({"modules": {"top": top}}), "utf-8")
    (tmp_path / outcome.REPORT).write_text(json.dumps(report), "utf-8")
    (tmp_path / outcome.NEXTPNR_LOG).write_text("", "utf-8")

    metrics, _ = NEXTPNR.read_run(build, SubprocessResult(0), ProjectSourcePaths())

    assert (list(metrics.per_clock), metrics.wns_ns) == (list(clocks), -15)


def _cell(kind: str, output: str, parameters: dict | None = None, **nets: object) -> dict:
    return {
        "type": kind,
        "port_directions": dict.fromkeys(nets, "input") | {output: "output"},
        "connections": {pin: [net] for pin, net in nets.items()},
        "parameters": parameters or {},
    }


def _lut(init: str, *inputs: object, ecp5: bool = False, output: int = 4) -> dict:
    """A LUT that drives net *output*, with the other inputs constant."""
    kind, name, *pins = (
        ("LUT4", "INIT", "A", "B", "C", "D", "Z")
        if ecp5
        else ("SB_LUT4", "LUT_INIT", "I0", "I1", "I2", "I3", "O")
    )
    nets = dict(zip(pins, [*[*inputs, "0", "0", "0", "0"][:4], output], strict=True))
    return _cell(kind, pins[-1], {name: format(int(init, 16), "016b")}, **nets)


def _wide(high: str, low: str) -> dict:
    """A gate on net 4 whose mux picks the constant LUT *high* or *low* by the clock, net 2."""
    return {
        "g": _cell("PFUMX", "Z", ALUT=5, BLUT=6, C0=2, Z=4),
        "high": _lut(high, 9, ecp5=True, output=5),
        "low": _lut(low, 9, ecp5=True, output=6),
    }


@pytest.mark.parametrize(
    ("gate", "slack"),
    [
        (None, -4.002),  # the same buffer as clock ``f``
        (_lut("8888", 2, 9), -4.002),  # clk & en
        (_lut("7777", 2, 9), -14.001),  # ~(clk & en)
        (_lut("6666", 2, 9), -14.001),  # clk ^ en
        (_lut("E2E2", 9, 2, 4), -4.002),  # a latch that clk opens
        (_lut("D1D1", 2, 9, 4), -14.001),  # a latch that passes ~clk
        (_lut("7777", 2, 9, ecp5=True), -14.001),
        (_lut("D1D1", 2, 9, 4, ecp5=True), -14.001),
        (_lut("6666", 2, "0"), -4.002),  # clk ^ a pin tied low
        (_wide("AAAA", "0000"), -4.002),  # clk & en
        (_wide("5555", "FFFF"), -14.001),  # ~(clk & en)
        ({"g": _cell("CCU2C", "S0", A0=2, B0=9, S0=4)}, -14.001),
        # Switched to clk for good, with ~clk on the other input.
        (
            {
                "g": _cell(
                    "DCSC", "DCSOUT", {"DCSMODE": "CLK0"}, CLK0=2, CLK1=5, MODESEL="0", DCSOUT=4
                ),
                "other": _lut("5555", 2, ecp5=True, output=5),
            },
            -4.002,
        ),
        # Four LUTs that share only the clock: 15 inputs.
        (
            {
                "g": _cell("L6MUX21", "Z", D0=20, D1=21, SD=22, Z=4),
                "low": _cell("PFUMX", "Z", BLUT=23, ALUT=24, C0=27, Z=20),
                "high": _cell("PFUMX", "Z", BLUT=25, ALUT=26, C0=28, Z=21),
                **{
                    str(bit): _lut("8000", 2, bit + 10, bit + 20, bit + 30, ecp5=True, output=bit)
                    for bit in (23, 24, 25, 26)
                },
            },
            -14.001,
        ),
        # b & clk, where b is g at half the rate.
        ({"g": _lut("8888", 8, 2), "b": _cell("CLKDIVF", "CDIVX", CLKI=4, CDIVX=8)}, -14.001),
        # Half of clk & ~b, where b is g at twice the rate: a quarter turn later on each pass.
        (
            {
                "g": _cell("CLKDIVF", "CDIVX", CLKI=8, CDIVX=4),
                "a": _lut("2222", 2, 7, ecp5=True, output=8),
                "b": _cell("EHXPLLL", "CLKOP", {"CLKFB_DIV": "10"}, CLKI=4, CLKOP=7),
            },
            -19.0,
        ),
        # More buffers in a row than Python recurses into.
        (
            {str(n): _lut("AAAA", n - 1 if n > 100 else 2, output=n) for n in range(100, 1300)}
            | {"g": _lut("AAAA", 1299)},
            -4.002,
        ),
        # g halves b = ~~clk & c, whose pin c = b changes nothing: a turn late, as f halves clk.
        (
            {
                "f": _cell("CLKDIVF", "CDIVX", CLKI=2, CDIVX=3),
                "n": _lut("5555", 2, output=10),
                "x": _lut("5555", 10, output=11),
                "b": _lut("AAAA", 11, 13, output=12),
                "c": _lut("AAAA", 12, output=13),
                "g": _cell("CLKDIVF", "CDIVX", CLKI=12, CDIVX=4),
            },
            -14.001,
        ),
        # More halvings, each on one of two ways, than histories of them would fit in memory.
        (
            {
                f"{way}{n}": _cell("CLKDIVF", "CDIVX", CLKI=100 + 3 * n if n else 2, CDIVX=net)
                for n in range(40)
                for way, net in (("l", 101 + 3 * n), ("r", 102 + 3 * n))
            }
            | {
                str(n): _lut("EEEE", 101 + 3 * n, 102 + 3 * n, output=103 + 3 * n)
                for n in range(40)
            }
            | {"g": _lut("AAAA", 220)},
            -24.0,
        ),
        # clk & p & q, where p and q are PLL copies of it 1/1016 and 1/1000 of a turn late.
        (
            {"g": _lut("8080", 2, 7, 8, ecp5=True)}
            | {
                str(net): _cell(
                    "EHXPLLL",
                    "CLKOS",
                    {"CLKOP_DIV": div, "CLKOS_DIV": div, "CLKOS_FPHASE": "001"},
                    CLKI=4,
                    CLKOS=net,
                )
                for net, div in ((7, f"{127:b}"), (8, f"{125:b}"))
            },
            -23.98,
        ),
    ],
    ids=[
        "buffer",
        "gate",
        "inverting-gate",
        "either-edge",
        "latch",
        "inverting-latch",
        "ecp5-inverting-gate",
        "ecp5-inverting-latch",
        "tied-pin",
        "ecp5-wide-gate",
        "ecp5-wide-inverting-gate",
        "ecp5-sum-bit",
        "ecp5-clock-switch",
        "ecp5-too-many-inputs",
        "ecp5-loop-with-a-divider",
        "ecp5-loop-that-restores-the-rate",
        "long-chain",
        "ignored-pin",
        "many-dividers",
        "ecp5-loops-with-phase-shifts",
    ],
)
def test_path_to_a_copy_of_its_clock(tmp_path: Path, gate: dict | None, slack: float) -> None:
    assert _path_to_a_copy(tmp_path, gate, "posedge").wns_ns == slack


@pytest.mark.parametrize("ecp5", [False, True], ids=["ice40", "ecp5"])
@pytest.mark.parametrize("pins", [(2, 8), (8, 2)], ids=["clk-first", "loop-first"])
@pytest.mark.parametrize(("init", "tap"), [("AAAA", 7), ("5555", 8)], ids=["a", "not-b"])
def test_clock_from_a_loop_of_gates_has_both_phases(
    tmp_path: Path, ecp5: bool, pins: tuple[int, int], init: str, tap: int
) -> None:
    """Clock ``g`` is ``a`` or ``~b``, where ``a = clk & b`` and ``b = ~(a & en) | t``."""
    gates = {
        "a": _lut("8888", *pins, ecp5=ecp5, output=7),
        "b": _lut("F7F7", 7, 9, 10, ecp5=ecp5, output=8),
        "g": _lut(init, tap, ecp5=ecp5),
    }
    metrics = _path_to_a_copy(tmp_path, gates, "posedge", "negedge")
    assert metrics.failure_output == "".join(
        f"{edge} f -> posedge g: setup slack -14.001 ns\n" for edge in ("posedge", "negedge")
    )


def _path_to_a_copy(tmp_path: Path, gate: dict | None, *edges: str) -> FpgaMetrics:
    """A 24 ns path from *edges* of a buffered copy of a 50 MHz clock to another copy."""
    build = _finished_build(tmp_path)
    buffers = {
        name: {
            "type": "SB_GB",
            "port_directions": _BUFFER,
            "connections": {"USER_SIGNAL_TO_GLOBAL_BUFFER": [2], "GLOBAL_BUFFER_OUTPUT": [bit]},
        }
        for name, bit in (("f", 3), ("g", 4))
    }
    if gate:
        buffers |= gate if "g" in gate else {"g": gate}
    netnames = {name: {"bits": [bit]} for bit, name in enumerate(("clk", "f", "g"), 2)}
    top = {"attributes": {"top": "1"}, "netnames": netnames, "cells": buffers}
    report = {
        "utilization": {"ICESTORM_LC": {"used": 0}, "ICESTORM_RAM": {"used": 0}},
        "fmax": {},
        "critical_paths": [
            {"from": f"{edge} f", "to": "posedge g", "path": [{"delay": 24.0}]} for edge in edges
        ],
    }
    log = "".join(
        f"Info: constraining clock net '{net}' to 50.00 MHz\n" for net in ("clk", "f", "g")
    )
    (tmp_path / outcome.NETLIST).write_text(json.dumps({"modules": {"top": top}}), "utf-8")
    (tmp_path / outcome.REPORT).write_text(json.dumps(report), "utf-8")
    (tmp_path / outcome.NEXTPNR_LOG).write_text(log, "utf-8")

    return NEXTPNR.read_run(build, SubprocessResult(0), ProjectSourcePaths())[0]


@pytest.mark.parametrize(
    ("kind", "pin", "enable", "noted", "wide"),
    [
        ("SB_DFF", "C", 3, True, False),
        ("SB_DFF", "C", 8, False, False),
        ("TRELLIS_FF", "CLK", 3, True, False),
        ("TRELLIS_FF", "CLK", 8, False, False),
        ("TRELLIS_DPR16X4", "WCK", 3, True, False),
        ("DP16KD", "CLKB", 3, True, False),
        ("MULT18X18D", "CLK0", 3, True, False),
        ("ODDRX1F", "SCLK", 3, True, False),
        ("TRELLIS_FF", "CLK", 3, True, True),
        ("SB_SPRAM256KA", "CLOCK", 3, True, False),
        ("SB_IO", "OUTPUT_CLK", 3, True, False),
        ("SB_MAC16", "C", 3, False, False),  # a data input
    ],
)
def test_latch_that_a_clock_opens_is_noted(
    tmp_path: Path, kind: str, pin: str, enable: int, noted: bool, wide: bool
) -> None:
    """A latch enabled by the clock of a register, net 3, or by another signal, net 8."""
    build = _finished_build(tmp_path)
    ecp5 = not kind.startswith("SB_")
    # A LUT with its output left open. The C of an ECP5 LUT is no clock.
    unread = _lut("8888", 9, 9, 8, ecp5=ecp5)
    del (
        unread["connections"]["Z" if ecp5 else "O"],
        unread["port_directions"]["Z" if ecp5 else "O"],
    )
    cells = {
        "latch": _lut("E2E2", 9, enable, 4, ecp5=ecp5),
        "register": _cell(kind, "Q", {"REG_OUTPUT_CLK": "CLK0"}, **{pin: 3, "D": 4, "Q": 9}),
        "open": unread,
    }
    if wide:  # too wide for one LUT, it feeds itself through a mux
        cells["latch"] = _cell("PFUMX", "Z", ALUT=9, BLUT=5, C0=enable, Z=4)
        cells["hold"] = _lut("AAAA", 4, ecp5=True, output=5)

    assert _latch_noted(build, cells, ecp5) is noted


def _latch_noted(build: FpgaBuild, cells: dict, ecp5: bool) -> bool:
    """Whether a build of *cells* says that nextpnr skips the edge that opens a latch."""
    top = {"attributes": {"top": "1"}, "netnames": {}, "cells": cells}
    report = {
        "utilization": {bel: {"used": 0} for bel in (_BELS if ecp5 else _ICE40_BELS)},
        "fmax": {},
        "critical_paths": [],
    }
    (build.work_root / outcome.NETLIST).write_text(json.dumps({"modules": {"top": top}}), "utf-8")
    (build.work_root / outcome.REPORT).write_text(json.dumps(report), "utf-8")
    (build.work_root / outcome.NEXTPNR_LOG).write_text("", "utf-8")

    metrics, _ = NEXTPNR.read_run(build, SubprocessResult(0), ProjectSourcePaths())

    return any("opens a latch" in note for note in metrics.timing_notes)


@pytest.mark.parametrize(
    ("enable", "noted"),
    [
        # en, on a LUT that also has the clock on a pin its table ignores.
        ({"gate": _lut("AAAA", 8, 3, output=6)}, False),
        # The clock behind more LUTs in a row than Python recurses into.
        (
            {str(n): _lut("AAAA", n - 1 if n > 100 else 3, output=n) for n in range(100, 1300)}
            | {"gate": _lut("AAAA", 1299, output=6)},
            True,
        ),
    ],
    ids=["ignored-pin", "long-chain"],
)
def test_latch_sees_a_clock_only_through_pins_that_matter(
    tmp_path: Path, enable: dict, noted: bool
) -> None:
    """A latch enabled by net 6, beside a register on the clock, net 3."""
    cells = {
        "latch": _lut("E2E2", 9, 6, 4),
        "register": _cell("SB_DFF", "Q", C=3, D=4, Q=9),
        **enable,
    }
    assert _latch_noted(_finished_build(tmp_path), cells, ecp5=False) is noted


_PLL_OF_CLK = _cell("EHXPLLL", "CLKOP", CLKI=2, CLKOP=3)
_ICE40_PLL_OF_CLK = _cell("SB_PLL40_CORE", "PLLOUTGLOBAL", REFERENCECLK=2, PLLOUTGLOBAL=3, SCLK=8)
_DIVIDER = _cell("TRELLIS_FF", "Q", CLK=2, Q=3)
_CLK_CONSTRAINED = "Info: constraining clock net 'clk' to 50.00 MHz\n"
_G_DERIVED = f"{_CLK_CONSTRAINED}Info:     Derived frequency constraint of 25.0 MHz for net g[1]\n"


@pytest.mark.parametrize(
    ("cells", "log", "row", "named"),
    [
        ([_DIVIDER, _cell("TRELLIS_FF", "Q", CLK=3, Q=9)], _CLK_CONSTRAINED, None, ["g[1]"]),
        ([_DIVIDER, _cell("TRELLIS_FF", "Q", CLK=3, Q=9)], "", None, ["clk", "g[1]"]),
        (
            [_PLL_OF_CLK, _cell("DP16KD", "DOA0", CLKA=3, CLKB="0", DOA0=9)],
            "",
            (12, None),
            ["g[1]"],
        ),
        (
            [_lut("8888", 2, 8, output=3), _cell("SB_MAC16", "O", CLK=3, C=9, O=7)],
            "",
            None,
            ["g[1]"],
        ),
        (
            [_ICE40_PLL_OF_CLK, _cell("SB_SPRAM256KA", "DATAOUT", CLOCK=3, DATAOUT=9)],
            "",
            None,
            ["g[1]"],
        ),
        ([_PLL_OF_CLK, _cell("TRELLIS_FF", "Q", CLK=3, Q=9)], _G_DERIVED, (25.0, 40.0), []),
        ([_ICE40_PLL_OF_CLK, _cell("SB_DFF", "Q", C=3, Q=9)], _G_DERIVED, None, []),
        # nextpnr passes the constraint through the design's own buffer without a word.
        (
            [_cell("TRELLIS_IO", "O", B=2, O=3), _cell("TRELLIS_FF", "Q", CLK=3, Q=9)],
            _CLK_CONSTRAINED,
            None,
            [],
        ),
        # A clock mux holds no register, so its inputs are not named, only what it drives.
        *(
            (
                [_cell(mux, out, CLK0=2, CLK1=8, **{out: 3}), _cell("TRELLIS_FF", "Q", CLK=3)],
                "",
                None,
                ["g[1]"],
            )
            for mux, out in (("DCSC", "DCSOUT"), ("ECLKBRIDGECS", "ECSOUT"))
        ),
    ],
    ids=[
        "ecp5-divider",
        "ecp5-divider-of-an-unconstrained-clock",
        "ecp5-pll",
        "ice40-multiplier",
        "ice40-pll",
        "ecp5-constrained-pll",
        "ice40-constrained-pll",
        "ecp5-constrained-pad",
        "ecp5-clock-mux",
        "ecp5-edge-clock-mux",
    ],
)
def test_clock_without_a_constraint_is_named(
    tmp_path: Path, cells: list[dict], log: str, row: tuple | None, named: list[str]
) -> None:
    """Clock ``g[1]`` comes from port ``clk``. Its Fmax *row* has a target and gives a period."""
    build = _finished_build(tmp_path)
    nets = {"a_copy": [2], "clk": [2], "g": [3], "u.g": [3], "z": [7, 3], "other": ["0", 8, 9]}
    top = {
        "attributes": {"top": "1"},
        "ports": {"clk": {"direction": "input"}, "z": {"direction": "output"}},
        "netnames": {name: {"bits": bits, "offset": name == "g"} for name, bits in nets.items()},
        "cells": {str(index): cell for index, cell in enumerate(cells)},
    }
    bels = {bel: {"used": 0} for bel in (*_BELS, *_ICE40_BELS)}
    if not any(cell["type"].startswith("SB_") for cell in cells):
        del bels["ICESTORM_LC"]
    fmax = {"$glbnet$g[1]": {"achieved": 100.0, "constraint": row[0]}} if row else {}
    report = {"utilization": bels, "fmax": fmax, "critical_paths": []}
    (tmp_path / outcome.NETLIST).write_text(json.dumps({"modules": {"top": top}}), "utf-8")
    (tmp_path / outcome.REPORT).write_text(json.dumps(report), "utf-8")
    (tmp_path / outcome.NEXTPNR_LOG).write_text(log, "utf-8")

    metrics, _ = NEXTPNR.read_run(build, SubprocessResult(0), ProjectSourcePaths())

    assert [clock.period_ns for clock in metrics.per_clock.values()] == ([row[1]] if row else [])
    assert metrics.timing_notes == [
        f"clock {name} is unconstrained, so it has no setup slack" for name in named
    ]


@pytest.mark.parametrize(
    ("capture", "start", "gates", "slack"),
    [
        # The listed 3 ns turn round in a latch; 17 ns arrive, before 1 ns of setup.
        ("g", "source", {"latch": _lut("E2E2", 9, 8, 4)}, 2.0),
        ("g", "clk-to-q", {"latch": _lut("E2E2", 9, 8, 4)}, 17.0),
        # Of a ring of two gates, Fmax knows 2 ns and the list 3 ns.
        ("f", "clk-to-q", {"a": _lut("7777", 5, 9), "b": _lut("7777", 4, 9, output=5)}, 17.0),
        (
            "f",
            "clk-to-q",
            {"a": _lut("7777", 5, 9, ecp5=True), "b": _lut("7777", 4, 9, ecp5=True, output=5)},
            17.0,
        ),
    ],
    ids=["listed-path-turns-round", "listed-path-is-whole", "path-missing-from-fmax", "ecp5-ring"],
)
def test_path_across_a_loop(
    tmp_path: Path, capture: str, start: str, gates: dict, slack: float
) -> None:
    """To a register on ``g``, a buffered copy of the 50 MHz clock ``f``, or on ``f`` itself."""
    build = _finished_build(tmp_path)
    copy = {
        "type": "SB_GB",
        "port_directions": _BUFFER,
        "connections": {"USER_SIGNAL_TO_GLOBAL_BUFFER": [2], "GLOBAL_BUFFER_OUTPUT": [3]},
    }
    netnames = {name: {"bits": [bit]} for bit, name in enumerate(("f", "g"), 2)}
    top = {"attributes": {"top": "1"}, "netnames": netnames, "cells": {"copy": copy, **gates}}
    end = {"cell": "q", "port": "I0"}
    path = [{"type": start, "delay": 2.0}, {"type": "setup", "delay": 1.0, "to": end}]
    report = {
        "utilization": {"ICESTORM_LC": {"used": 0}, "ICESTORM_RAM": {"used": 0}},
        "fmax": {"f": {"achieved": 500.0, "constraint": 50}},
        "critical_paths": [{"from": "posedge f", "to": f"posedge {capture}", "path": path}],
        "detailed_net_timings": [{"endpoints": [{**end, "delay": [1.0, 17.0]}]}],
    }
    log = "".join(f"Info: constraining clock net '{net}' to 50.00 MHz\n" for net in "fg")
    (tmp_path / outcome.NETLIST).write_text(json.dumps({"modules": {"top": top}}), "utf-8")
    (tmp_path / outcome.REPORT).write_text(json.dumps(report), "utf-8")
    (tmp_path / outcome.NEXTPNR_LOG).write_text(log, "utf-8")

    metrics, _ = NEXTPNR.read_run(build, SubprocessResult(0), ProjectSourcePaths())

    assert round(metrics.wns_ns or 0.0, 1) == slack
    assert ["times each loop" in note for note in metrics.timing_notes] == [True] * ("a" in gates)


@pytest.mark.parametrize(
    ("connections", "trigger", "errors"),
    [
        ({"CLK": [2]}, "0" * 32, (False, False)),
        ({"CLK": [3]}, "0 ", (False, False)),
        ({}, "0", (True, False)),
        ({"CLK": ["x"]}, "0", (True, False)),
        ({"CLK": [4]}, "0", (True, False)),
        ({"CLK": [2]}, f"{1:032b}", (False, True)),
        ({"CLK": ["0"]}, "1 ", (True, True)),
    ],
    ids=["clock", "buffered", "open", "undriven", "buffered-constant", "falling-edge", "both"],
)
def test_ice40_multiplier_nextpnr_cannot_time_is_an_error(
    tmp_path: Path, connections: dict, trigger: str, errors: tuple[bool, bool]
) -> None:
    build = _finished_build(tmp_path)
    cells = {
        name: {
            "type": "SB_GB",
            "port_directions": _BUFFER,
            "connections": {"USER_SIGNAL_TO_GLOBAL_BUFFER": [net], "GLOBAL_BUFFER_OUTPUT": [bit]},
        }
        for name, net, bit in (("live", 2, 3), ("dead", "0", 4))
    }
    cells["u.mac"] = {
        "type": "SB_MAC16",
        "port_directions": dict.fromkeys(connections, "input"),
        "connections": connections,
        "parameters": {"NEG_TRIGGER": trigger},
    }
    top = {"attributes": {"top": "1"}, "netnames": {}, "cells": cells}
    used = {"ICESTORM_LC": 0, "ICESTORM_RAM": 0, "ICESTORM_DSP": 1}
    report = {"utilization": {bel: {"used": count} for bel, count in used.items()}}
    report |= {"fmax": {}, "critical_paths": []}
    (tmp_path / outcome.NETLIST).write_text(json.dumps({"modules": {"top": top}}), "utf-8")
    (tmp_path / outcome.REPORT).write_text(json.dumps(report), "utf-8")
    NEXTPNR.store(build, min_mtime=None, producer_evidence={**_PRODUCER, "recipe_sha256": "c"})

    fresh, _ = NEXTPNR.read_run(build, SubprocessResult(0), ProjectSourcePaths())
    stored = NEXTPNR.load_stored(build)

    assert stored is not None
    assert (stored.returncode, stored.infra_error) == (fresh.returncode, fresh.infra_error)
    advice = ("connect CLK to a clock", "set NEG_TRIGGER(0)")
    assert tuple(text in fresh.infra_error for text in advice) == errors
    assert fresh.infra_error.count("SB_MAC16 'u.mac'") == sum(errors)
    assert fresh.returncode == (2 if any(errors) else 0)
