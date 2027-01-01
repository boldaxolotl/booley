"""What the nextpnr tool set keeps of a build, without running its tools."""

import json
from pathlib import Path

import pytest

from booley.flows.base import SubprocessResult
from booley.flows.fpga.backends.nextpnr import outcome, structural
from booley.flows.fpga.backends.nextpnr.tool_set import NEXTPNR
from booley.flows.fpga.tool_set import FpgaBuild
from booley.flows.source_paths import ProjectSourcePaths

_RECORDED = Path(__file__).resolve().parents[2] / "fixtures/nextpnr_structural/recorded.json"
_PRODUCER = {"version": 1, "run_id": "r", "source_revision": "s", "source_sha256": "h"}
_BUFFER = {"USER_SIGNAL_TO_GLOBAL_BUFFER": "input", "GLOBAL_BUFFER_OUTPUT": "output"}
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


def _lut(init: str, *inputs: object) -> dict:
    """An ``SB_LUT4`` that drives net 4, with the other inputs constant."""
    pins = [*inputs, "0", "0", "0", "0"][:4]
    return {
        "type": "SB_LUT4",
        "port_directions": {**dict.fromkeys(("I0", "I1", "I2", "I3"), "input"), "O": "output"},
        "connections": {**{f"I{index}": [net] for index, net in enumerate(pins)}, "O": [4]},
        "parameters": {"LUT_INIT": format(int(init, 16), "016b")},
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
    ],
    ids=["buffer", "gate", "inverting-gate", "either-edge", "latch", "inverting-latch"],
)
def test_ice40_path_to_a_copy_of_its_clock(
    tmp_path: Path, gate: dict | None, slack: float
) -> None:
    """A 24 ns path from a buffered copy of a 50 MHz clock to another copy."""
    build = _finished_build(tmp_path)
    buffers = {
        name: {
            "type": "SB_GB",
            "port_directions": _BUFFER,
            "connections": {"USER_SIGNAL_TO_GLOBAL_BUFFER": [2], "GLOBAL_BUFFER_OUTPUT": [bit]},
        }
        for name, bit in (("f", 3), ("g", 4))
    }
    buffers["g"] = gate or buffers["g"]
    netnames = {name: {"bits": [bit]} for bit, name in enumerate(("clk", "f", "g"), 2)}
    top = {"attributes": {"top": "1"}, "netnames": netnames, "cells": buffers}
    report = {
        "utilization": {"ICESTORM_LC": {"used": 0}, "ICESTORM_RAM": {"used": 0}},
        "fmax": {},
        "critical_paths": [{"from": "posedge f", "to": "posedge g", "path": [{"delay": 24.0}]}],
    }
    log = "".join(f"Info: constraining clock net '{net}' to 50.00 MHz\n" for net in ("clk", "g"))
    (tmp_path / outcome.NETLIST).write_text(json.dumps({"modules": {"top": top}}), "utf-8")
    (tmp_path / outcome.REPORT).write_text(json.dumps(report), "utf-8")
    (tmp_path / outcome.NEXTPNR_LOG).write_text(log, "utf-8")

    metrics, _ = NEXTPNR.read_run(build, SubprocessResult(0), ProjectSourcePaths())

    assert metrics.wns_ns == slack


@pytest.mark.parametrize(("enable", "noted"), [(3, True), (8, False)], ids=["clock", "signal"])
def test_ice40_latch_that_a_clock_opens_is_noted(tmp_path: Path, enable: int, noted: bool) -> None:
    """A latch enabled by the clock of a flip-flop, net 3, or by another signal, net 8."""
    build = _finished_build(tmp_path)
    flip_flop = {"type": "SB_DFF", "connections": {"C": [3], "D": [4], "Q": [9]}}
    cells = {"latch": _lut("E2E2", 9, enable, 4), "flip_flop": flip_flop}
    top = {"attributes": {"top": "1"}, "netnames": {}, "cells": cells}
    report = {
        "utilization": {"ICESTORM_LC": {"used": 0}, "ICESTORM_RAM": {"used": 0}},
        "fmax": {},
        "critical_paths": [],
    }
    (tmp_path / outcome.NETLIST).write_text(json.dumps({"modules": {"top": top}}), "utf-8")
    (tmp_path / outcome.REPORT).write_text(json.dumps(report), "utf-8")
    (tmp_path / outcome.NEXTPNR_LOG).write_text("", "utf-8")

    metrics, _ = NEXTPNR.read_run(build, SubprocessResult(0), ProjectSourcePaths())

    assert ["opens a latch" in note for note in metrics.timing_notes] == [True] * noted


@pytest.mark.parametrize(
    ("capture", "start", "gates", "slack"),
    [
        # The listed 3 ns turn round in a latch; 17 ns arrive, before 1 ns of setup.
        ("g", "source", {"latch": _lut("E2E2", 9, 8, 4)}, 2.0),
        ("g", "clk-to-q", {"latch": _lut("E2E2", 9, 8, 4)}, 17.0),
        # Of a ring of two gates, Fmax knows 2 ns and the list 3 ns.
        ("f", "clk-to-q", {"a": _lut("7777", 4, 9)}, 17.0),
    ],
    ids=["listed-path-turns-round", "listed-path-is-whole", "path-missing-from-fmax"],
)
def test_ice40_path_across_a_loop(
    tmp_path: Path, capture: str, start: str, gates: dict, slack: float
) -> None:
    """To a register on ``g``, a buffered copy of the 50 MHz clock ``f``, or on ``f`` itself."""
    build = _finished_build(tmp_path)
    copy = {
        "type": "SB_GB",
        "port_directions": _BUFFER,
        "connections": {"USER_SIGNAL_TO_GLOBAL_BUFFER": [2], "GLOBAL_BUFFER_OUTPUT": [3]},
    }
    if "a" in gates:
        ring = _lut("7777", 4, 9)
        ring["connections"]["O"] = [5]
        gates = {"a": _lut("7777", 5, 9), "b": ring}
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
