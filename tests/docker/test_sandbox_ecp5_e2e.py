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
from tests.subprocess_budget import run_bounded_child

from booley.harness import doctor_ecp5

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
_RECORDED = Path(__file__).resolve().parents[1] / "fixtures/nextpnr_structural/recorded.json"


def _build(
    project: Path,
    rtl: str,
    lpf: str,
    *,
    frontend: str = "sv2v",
    waiver: tuple[str, str] = ("", ""),
) -> tuple[dict, str]:
    """Build *rtl* in the image, waiving a ``(module, kind)``; return its report and the Flow's text."""
    file_type = "verilogSource" if frontend == "verilog" else "systemVerilogSource"
    toml = '[flows.fpga]\n\n[features]\nenable = ["fpga-nextpnr"]\n'
    if waiver[0]:
        toml += '\n[[synth_waivers]]\nmodule = "{}"\nkind = "{}"\nreason = "test"\n'.format(
            *waiver
        )
    files = {
        "ecp5.core": _CORE.replace("FILE_TYPE", file_type).replace("FRONTEND", frontend),
        "top.v": rtl,
        "top.lpf": lpf,
        ".booley/config/booley.toml": toml,
    }
    for name, text in files.items():
        (project / name).parent.mkdir(parents=True, exist_ok=True)
        (project / name).write_bytes(text.encode())
    text = _run_flow(project, "fpga")
    report = json.loads((project / "reports" / "fpga_fpga.json").read_text(encoding="utf-8"))
    return report["implementation"], text


def _run_flow(project: Path, target: str, *docker_options: str) -> str:
    """Run this checkout's ``fpga`` Flow on *project* in the image; return its text."""
    docker = shutil.which("docker") or "docker"
    if _IMAGE_VARIABLE not in os.environ and (
        shutil.which(docker) is None
        or run_bounded_child([docker, "image", "inspect", _IMAGE]).returncode != 0
    ):
        pytest.skip(f"docker or the {_IMAGE} image is missing")
    for directory in (project, project / ".booley", project / ".booley" / "config"):
        directory.chmod(0o777)  # the image runs as another user than CI's pytest
    name = next_ci_container_name()
    command = [docker, "run", "--rm", "--network", "none", *(["--name", name] if name else [])]
    command += ["-v", f"{project}:/work", "-v", f"{_SOURCE}:/bsrc:ro", "-e", "PYTHONPATH=/bsrc"]
    command += [*docker_options, _IMAGE, "python3", "-m", "booley.flows.fpga", "--target", target]
    run = run_bounded_child([*command, "--project", "/work", "--report-dir", "/work/reports"])
    return run.stdout + run.stderr


@pytest.mark.slow()
@pytest.mark.parametrize("broken", ["", "yosys", "nextpnr-ecp5"])
def test_deep_doctor_design_gives_its_known_answer(tmp_path: Path, broken: str) -> None:
    doctor_ecp5.create_project(tmp_path)
    hide = ("-v", f"/dev/null:/usr/local/bin/{broken}:ro") if broken else ()

    text = _run_flow(tmp_path, doctor_ecp5.TARGET, *hide)

    reason = doctor_ecp5.failure(tmp_path, tmp_path / "reports")
    assert reason.startswith(f"failed in {broken}: ") if broken else reason == "", text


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
    again, _ = _build(tmp_path, _MULTIPLIER_AND_RAM, _CLK_100, frontend=frontend)

    assert report["status"]["grade"] == "pass", text
    assert (report["metrics"]["bram_count"], report["metrics"]["dsp_count"]) == (1, 1)
    assert again["metrics"] == report["metrics"]
    assert set(report["provenance"]["producer"]["tool_versions"]) == {"yosys", "nextpnr"}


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


@pytest.mark.slow()
@pytest.mark.parametrize("case", json.loads(_RECORDED.read_text(encoding="utf-8")))
def test_recorded_design_still_has_its_findings(tmp_path: Path, case: str) -> None:
    """``tests/flows/fpga/test_flow.py`` judges the files recorded for the same design."""
    recorded = json.loads(_RECORDED.read_text(encoding="utf-8"))[case]
    report, text = _build(tmp_path, recorded["rtl"], _CLK_100, frontend=recorded["frontend"])

    assert report["conditions"]["structural_findings"] == recorded["findings"], text
    assert report["status"]["grade"] == ("fail" if recorded["findings"] else "pass"), text


@pytest.mark.slow()
@pytest.mark.parametrize(
    ("body", "kind"),
    [
        (
            "reg m, s; always @* if (!a) m = ~s; always @* if (a) s = m; assign y = {m, s};",
            "latch",
        ),
        (
            "assign y[0] = a ? y[1] ^ b : y[0] & c; assign y[1] = b ? y[0] | c : ~y[1] & a;",
            "comb_loop",
        ),
    ],
    ids=["latches-in-a-loop", "crossing-loops"],
)
def test_waived_structure_abc9_cannot_break_passes(tmp_path: Path, body: str, kind: str) -> None:
    rtl = f"""\
module held(input a, input b, input c, output [1:0] y); {body} endmodule
module top(input clk, input a, input b, input c, output [1:0] y); held u(a, b, c, y); endmodule
"""
    report, text = _build(tmp_path, rtl, _CLK_100, frontend="verilog", waiver=("held", kind))

    assert report["status"]["grade"] == "pass", text
    assert f"WAIVED -- {kind} in held (u): test" in text


@pytest.mark.slow()
def test_missed_path_through_a_waived_clock_gate_fails(tmp_path: Path) -> None:
    gate = "wire f = clk; wire g; icg u_icg(clk, en, g);"
    rtl = _CROSSING.replace("CLOCKS", gate).replace("EDGE", "posedge") + (
        "module icg(input clk, input en, output g); reg l; always @* if (!clk) l = en;"
        " assign g = clk & l; endmodule\n"
    )
    lpf = 'FREQUENCY PORT "clk" 200 MHZ;\nFREQUENCY NET "g" 200 MHZ;\n'
    report, text = _build(tmp_path, rtl, lpf, waiver=("icg", "latch"))

    assert "WAIVED -- latch in icg (u_icg): test" in text
    assert report["metrics"]["wns_ns"] < 0, text
