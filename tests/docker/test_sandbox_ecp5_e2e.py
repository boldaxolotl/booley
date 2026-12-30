"""Sandbox e2e for ECP5 builds: this checkout's ``fpga`` Flow with the image's Yosys and nextpnr.

Small designs with known answers. ``BOOLEY_ECP5_E2E_IMAGE`` names the image, which must then
exist; without it the tests use ``booley-sandbox`` and skip when Docker or that image is missing.
"""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import pytest
from tests.docker.isolation.container_names import next_ci_container_name
from tests.git_support import git
from tests.subprocess_budget import run_bounded_child

_IMAGE_VARIABLE = "BOOLEY_ECP5_E2E_IMAGE"
_IMAGE = os.environ.get(_IMAGE_VARIABLE, "booley-sandbox")
_SOURCE = Path(__file__).resolve().parents[2] / "src"
_CORE = """\
CAPI=2:
name: ::ecp5_e2e:0
filesets:
  rtl:
    files:
      - top.v: {file_type: FILE_TYPE}
      - top.lpf: {file_type: LPF}
targets:
  fpga:
    flow: generic
    flow_options: {tool: nextpnr, part: LFE5U-25F-6BG381C, frontend: FRONTEND}
    filesets: [rtl]
    toplevel: top
"""
_CHAIN = """\
module top(input clk, input d, output q);
  reg [19:0] chain;
  always @(posedge clk) chain <= {chain[18:0], d};
  assign q = chain[19];
endmodule
"""
_MULTIPLIER_AND_RAM = """\
module top(input clk, input we, input [9:0] wa, input [9:0] ra, input [17:0] a, input [17:0] b,
           output reg [35:0] p, output reg [17:0] q);
  reg [17:0] ar, br, ram [0:1023];
  always @(posedge clk) begin
    ar <= a; br <= b; p <= ar * br;
    if (we) ram[wa] <= a;
    q <= ram[ra];
  end
endmodule
"""
# A 9 ns path from clock ``f`` to clock ``g``. nextpnr's own verdict passes all three.
_CROSSING = """\
module top(input clk, input en, input en2, input [15:0] a, input [15:0] b, output reg [31:0] q);
  CLOCKS
  reg [15:0] x, y;
  reg [31:0] r;
  always @(posedge f) begin x <= a ^ y; y <= b + x; end
  always @(EDGE g) begin r <= x * y + r; q <= r; end
endmodule
"""
_GATES = "(* keep *) wire f = clk & en; (* keep *) wire g = clk & en2;"
_PLL = (
    "wire f, g; EHXPLLL #(.CLKFB_DIV(1), .CLKOP_DIV(6), .CLKOS_DIV(6), .CLKOS_CPHASE(3))"
    " pll (.CLKI(clk), .CLKFB(f), .CLKOP(f), .CLKOS(g));"
)
# Two PLLs in a row, the first a half turn late.
_PLLS = (
    "wire m, fb, g; wire f = clk;"
    " EHXPLLL #(.CLKFB_DIV(1), .CLKOP_DIV(6), .CLKOS_DIV(6), .CLKOS_CPHASE(3))"
    " first (.CLKI(clk), .CLKFB(fb), .CLKOP(fb), .CLKOS(m));"
    " EHXPLLL #(.CLKFB_DIV(1), .CLKOP_DIV(6)) second (.CLKI(m), .CLKFB(g), .CLKOP(g));"
)
_CLK_100 = 'FREQUENCY PORT "clk" 100 MHZ;\n'
_LATCH = """\
module top(input clk, input d, output reg q);
  always @* if (clk) q = d;
endmodule
"""
_LOOP = """\
module top(input clk, input d, output q);
  wire a;
  assign a = ~(a & d);
  assign q = a & clk;
endmodule
"""
_TWO_DRIVERS = """\
module top(input clk, input d, output q);
  assign q = d;
  assign q = clk;
endmodule
"""


def _write(project: Path, rtl: str, lpf: str, *, frontend: str = "sv2v") -> None:
    """Write the Project that builds *rtl*."""
    file_type = "verilogSource" if frontend == "verilog" else "systemVerilogSource"
    files = {
        "ecp5.core": _CORE.replace("FILE_TYPE", file_type).replace("FRONTEND", frontend),
        "top.v": rtl,
        "top.lpf": lpf,
        ".booley/config/booley.toml": '[flows.fpga]\n\n[features]\nenable = ["fpga-nextpnr"]\n',
    }
    for name, text in files.items():
        (project / name).parent.mkdir(parents=True, exist_ok=True)
        (project / name).write_bytes(text.encode())
    for directory in (project, project / ".booley", project / ".booley" / "config"):
        directory.chmod(0o777)  # the image runs as another user than CI's pytest


def _build(
    project: Path, rtl: str, lpf: str, *args: str, frontend: str = "sv2v"
) -> tuple[dict, str]:
    """Build *rtl* in the image; return its JSON report and the Flow's text."""
    docker = shutil.which("docker") or "docker"
    if _IMAGE_VARIABLE not in os.environ and (
        shutil.which(docker) is None
        or run_bounded_child([docker, "image", "inspect", _IMAGE]).returncode != 0
    ):
        pytest.skip(f"docker or the {_IMAGE} image is missing")
    _write(project, rtl, lpf, frontend=frontend)
    name = next_ci_container_name()
    command = [docker, "run", "--rm", "--network", "none", *(["--name", name] if name else [])]
    command += ["-v", f"{project}:/work", "-v", f"{_SOURCE}:/bsrc:ro", "-e", "PYTHONPATH=/bsrc"]
    command += ["-e", "GIT_CONFIG_COUNT=1", "-e", "GIT_CONFIG_KEY_0=safe.directory"]  # CI's user
    command += ["-e", "GIT_CONFIG_VALUE_0=/work"]
    command += [_IMAGE, "python3", "-m", "booley.flows.fpga", "--target", "fpga"]
    command += ["--project", "/work", "--report-dir", "/work/reports", *args]
    run = run_bounded_child(command)
    text = run.stdout + run.stderr
    report = json.loads((project / "reports" / "fpga_fpga.json").read_text(encoding="utf-8"))
    return report["implementation"], text


@pytest.mark.slow()
@pytest.mark.parametrize("constrained", [True, False], ids=["constrained", "unconstrained-clock"])
def test_flip_flop_chain(tmp_path: Path, constrained: bool) -> None:
    lpf = _CLK_100 if constrained else 'IOBUF PORT "clk" IO_TYPE=LVCMOS33;\n'
    report, text = _build(tmp_path, _CHAIN, lpf)

    assert report["status"]["grade"] == "pass", text
    metrics = report["metrics"]
    assert (metrics["ff_count"], metrics["bram_count"], metrics["dsp_count"]) == (20, 0, 0)
    clock = metrics["per_clock"]["clk"]
    assert clock["fmax_mhz"] > 100
    assert (clock["period_ns"], clock["wns_ns"] is None) == (
        (10.0, False) if constrained else (None, True)
    )
    assert ("clock clk is unconstrained" in text) is not constrained


@pytest.mark.slow()
@pytest.mark.parametrize("frontend", ["sv2v", "slang", "verilog"])
def test_multiplier_and_ram_repeat_under_each_frontend(tmp_path: Path, frontend: str) -> None:
    report, text = _build(tmp_path, _MULTIPLIER_AND_RAM, _CLK_100, frontend=frontend)
    again, _ = _build(tmp_path, _MULTIPLIER_AND_RAM, _CLK_100, "--no-cache", frontend=frontend)
    cached, _ = _build(tmp_path, _MULTIPLIER_AND_RAM, _CLK_100, frontend=frontend)

    assert report["status"]["grade"] == "pass", text
    assert (report["metrics"]["bram_count"], report["metrics"]["dsp_count"]) == (1, 1)
    assert again["metrics"] == cached["metrics"] == report["metrics"]
    assert [run["cache"]["cached"] for run in (report, again, cached)] == [False, False, True]
    assert set(report["provenance"]["producer"]["tool_versions"]) == {"yosys", "nextpnr"}


@pytest.mark.slow()
def test_baseline_builds_the_old_revision(tmp_path: Path) -> None:
    _write(tmp_path, _CHAIN, _CLK_100)
    git(tmp_path, "init", "-q")
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-qm", "20 flip-flops")
    longer = _CHAIN.replace("[19:0]", "[29:0]").replace("[18:0]", "[28:0]")
    longer = longer.replace("chain[19]", "chain[29]")

    report, text = _build(tmp_path, longer, _CLK_100, "--baseline", "HEAD")

    assert report["status"]["grade"] == "pass", text
    assert report["comparison"]["deltas"]["ff_count"] == {
        "current": 30,
        "baseline": 20,
        "delta_pct": 50.0,
        "unavailable_reason": None,
    }


@pytest.mark.slow()
@pytest.mark.parametrize(
    "rtl", [_LATCH, _LOOP, _TWO_DRIVERS], ids=["latch", "comb-loop", "two-drivers"]
)
def test_refused_structure_fails_again_and_as_a_baseline(tmp_path: Path, rtl: str) -> None:
    first, text = _build(tmp_path, rtl, "")
    again, _ = _build(tmp_path, rtl, "")

    assert first["status"]["grade"] == again["status"]["grade"] == "fail", text
    assert again["cache"]["cached"] is False

    git(tmp_path, "init", "-q")
    git(tmp_path, "add", "top.v", "top.lpf", "ecp5.core", ".booley/config")
    git(tmp_path, "commit", "-qm", "refused structure")
    report, text = _build(tmp_path, _CHAIN, _CLK_100, "--baseline", "HEAD")

    assert report["status"]["grade"] == "error", text
    assert report["comparison"]["baseline"]["status"]["grade"] == "fail", text


@pytest.mark.slow()
def test_unreachable_clock_constraint_fails(tmp_path: Path) -> None:
    report, text = _build(tmp_path, _MULTIPLIER_AND_RAM, 'FREQUENCY PORT "clk" 900 MHZ;\n')

    assert report["status"]["grade"] == "fail", text
    assert report["metrics"]["wns_ns"] < 0


@pytest.mark.slow()
@pytest.mark.parametrize(
    ("clocks", "edge", "lpf"),
    [
        (_GATES, "posedge", 'FREQUENCY NET "f" 200 MHZ;\nFREQUENCY NET "g" 200 MHZ;\n'),
        (_PLL, "posedge", _CLK_100),
        (
            "wire f = clk; (* keep *) wire g = clk & en;",
            "negedge",
            _CLK_100 + 'FREQUENCY NET "g" 100 MHZ;\n',
        ),
        (
            "(* keep *) wire f = clk & en; (* keep *) wire g = clk & en2 & (&a[3:0]);",
            "posedge",
            'FREQUENCY NET "f" 200 MHZ;\nFREQUENCY NET "g" 200 MHZ;\n',
        ),
        (_PLLS, "posedge", _CLK_100),
    ],
    ids=["same-gate-delay", "pll-phase", "opposite-edges", "wide-gate", "cascaded-plls"],
)
def test_missed_path_between_related_clocks_fails(
    tmp_path: Path, clocks: str, edge: str, lpf: str
) -> None:
    rtl = _CROSSING.replace("CLOCKS", clocks).replace("EDGE", edge)
    report, text = _build(tmp_path, rtl, lpf)

    assert report["status"]["grade"] == "fail", text
    assert min(clock["wns_ns"] for clock in report["metrics"]["per_clock"].values()) >= 0
    assert report["metrics"]["wns_ns"] < 0
