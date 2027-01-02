"""Sandbox e2e for ECP5 and iCE40 builds: this checkout's ``fpga`` Flow with the image's Yosys and nextpnr.

Small designs with known answers. ``BOOLEY_ECP5_E2E_IMAGE`` names the image, which must then
exist; without it the tests use ``booley-sandbox`` and skip when Docker or that image is missing.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from tests.docker.isolation.container_names import next_ci_container_name
from tests.git_support import git
from tests.subprocess_budget import run_bounded_child

from booley.harness import doctor_ecp5

_IMAGE_VARIABLE = "BOOLEY_ECP5_E2E_IMAGE"
_IMAGE = os.environ.get(_IMAGE_VARIABLE, "booley-sandbox")
_SOURCE = Path(__file__).resolve().parents[2] / "src"
_ECP5 = "LFE5U-25F-6BG381C"
_CORE = """\
CAPI=2:
name: ::ecp5_e2e:0
filesets:
  rtl:
    files:
      - top.v: {file_type: FILE_TYPE}
      - top.lpf: {file_type: CONSTRAINTS}
targets:
  fpga:
    flow: generic
    flow_options: {tool: nextpnr, part: PART, frontend: FRONTEND}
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
_WIDE_MUX = """\
module top(input clk, input [15:0] d, input [3:0] s, output reg [7:0] q);
  reg [15:0] r;
  always @(posedge clk) begin r <= d ^ {r[14:0], r[15]}; q <= {q[6:0], r[s] ^ (&r[7:0])}; end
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


def _write(
    project: Path,
    rtl: str,
    lpf: str,
    *,
    part: str = _ECP5,
    frontend: str = "sv2v",
    waiver: tuple[str, str] = ("", ""),
) -> None:
    """Write the Project that builds *rtl*, waiving a ``(module, kind)``."""
    file_type = "verilogSource" if frontend == "verilog" else "systemVerilogSource"
    toml = '[flows.fpga]\n\n[features]\nenable = ["fpga-nextpnr"]\n'
    if waiver[0]:
        toml += '\n[[synth_waivers]]\nmodule = "{}"\nkind = "{}"\nreason = "test"\n'.format(
            *waiver
        )
    files = {
        "ecp5.core": _CORE.replace("FILE_TYPE", file_type)
        .replace("FRONTEND", frontend)
        .replace("PART", part)
        .replace("CONSTRAINTS", "LPF" if part.startswith("LFE5") else "PCF"),
        "top.v": rtl,
        "top.lpf": lpf,
        ".booley/config/booley.toml": toml,
    }
    for name, text in files.items():
        (project / name).parent.mkdir(parents=True, exist_ok=True)
        (project / name).write_bytes(text.encode())


def _build(
    project: Path,
    rtl: str,
    lpf: str,
    *args: str,
    part: str = _ECP5,
    frontend: str = "sv2v",
    waiver: tuple[str, str] = ("", ""),
) -> tuple[dict, str]:
    """Build *rtl* in the image, waiving a ``(module, kind)``; return its report and the Flow's text."""
    _write(project, rtl, lpf, part=part, frontend=frontend, waiver=waiver)
    text = _run_flow(project, "fpga", *args)
    report = json.loads((project / "reports" / "fpga_fpga.json").read_text(encoding="utf-8"))
    return report["implementation"], text


def _run_flow(project: Path, target: str, *args: str, docker_options: tuple[str, ...] = ()) -> str:
    """Run this checkout's ``fpga`` Flow on *project* in the image; return its text."""
    command = ["-m", "booley.flows.fpga", "--target", target, "--project", "/work"]
    run = _run_python(
        project, *command, "--report-dir", "/work/reports", *args, docker_options=docker_options
    )
    return run.stdout + run.stderr


def _run_python(
    project: Path, *args: str, docker_options: tuple[str, ...] = ()
) -> subprocess.CompletedProcess[str]:
    """Run the image's Python on this checkout, with *project* at ``/work``."""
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
    command += ["-e", "GIT_CONFIG_COUNT=1", "-e", "GIT_CONFIG_KEY_0=safe.directory"]  # CI's user
    command += ["-e", "GIT_CONFIG_VALUE_0=/work"]
    return run_bounded_child([*command, *docker_options, _IMAGE, "python3", *args])


@pytest.mark.slow()
@pytest.mark.parametrize("broken", ["", "yosys", "nextpnr-ecp5"])
def test_deep_doctor_design_gives_its_known_answer(tmp_path: Path, broken: str) -> None:
    doctor_ecp5.create_project(tmp_path)
    hide = ("-v", f"/dev/null:/usr/local/bin/{broken}:ro") if broken else ()

    text = _run_flow(tmp_path, doctor_ecp5.TARGET, docker_options=hide)

    # Judged in the image: CI's pytest lacks Booley's dependencies.
    judge = (
        "from pathlib import Path; from booley.harness import doctor_ecp5; "
        "print(doctor_ecp5.failure(Path('/work'), Path('/work/reports')))"
    )
    judged = _run_python(tmp_path, "-c", judge)
    assert judged.returncode == 0, judged.stderr
    reason = judged.stdout.strip()
    assert reason.startswith(f"failed in {broken}: ") if broken else reason == "", text
    if not broken:
        # The check's --no-cache builds over a stored build; the time limit is not in its key.
        report = tmp_path / "reports" / f"fpga_{doctor_ecp5.TARGET}.json"
        for args, cached in ((("--no-cache", "--timeout", "4m"), False), ((), True)):
            text = _run_flow(tmp_path, doctor_ecp5.TARGET, *args)
            implementation = json.loads(report.read_text(encoding="utf-8"))["implementation"]
            assert implementation["cache"]["cached"] is cached, text
            assert implementation["recipe"]["snapshot"]["ppa_profile"]["name"] == "balanced"


@pytest.mark.slow()
@pytest.mark.parametrize(
    ("constrained", "flow_options", "io_buffers"),
    [(True, "sv2v", 3), (False, "sv2v", 3), (True, "sv2v, out_of_context: true", 0)],
    ids=["constrained", "unconstrained-clock", "out-of-context"],
)
def test_flip_flop_chain(
    tmp_path: Path, constrained: bool, flow_options: str, io_buffers: int
) -> None:
    lpf = _CLK_100 if constrained else 'IOBUF PORT "clk" IO_TYPE=LVCMOS33;\n'
    report, text = _build(tmp_path, _CHAIN, lpf, frontend=flow_options)

    assert report["status"]["grade"] == "pass", text
    metrics = report["metrics"]
    assert (metrics["ff_count"], metrics["bram_count"], metrics["dsp_count"]) == (20, 0, 0)
    clock = metrics["per_clock"]["clk"]
    assert clock["fmax_mhz"] > 100
    assert (clock["period_ns"], clock["wns_ns"] is None) == (
        (10.0, False) if constrained else (None, True)
    )
    assert ("clock clk is unconstrained" in text) is not constrained
    # The published log: CI's user cannot enter the image user's private build directory.
    (log,) = tmp_path.glob("reports/fpga/*/artifacts/fpga_fpga/run.log")
    assert re.findall(r"TRELLIS_IO: +(\d+)/", log.read_text(encoding="utf-8")) == [str(io_buffers)]


@pytest.mark.slow()
def test_out_of_context_clock_behind_the_designs_own_buffer(tmp_path: Path) -> None:
    rtl = "module top(input clk, input d, output reg q); wire ck; IB b(.I(clk), .O(ck)); "
    rtl += "always @(posedge ck) q <= d; endmodule\n"
    options = "sv2v, out_of_context: true"

    report, text = _build(tmp_path, rtl, _CLK_100, frontend=options)
    assert report["status"]["grade"] == "error", text
    assert "use FREQUENCY NET" in text

    report, text = _build(tmp_path, rtl, 'FREQUENCY NET "ck" 100 MHZ;\n', frontend=options)
    assert report["status"]["grade"] == "pass", text


_DCSC = "DCSC g (.CLK0(clk), .CLK1(d), .SEL0(1'b1), .SEL1(1'b0), .MODESEL(1'b0), .DCSOUT(ck));"
_EDGE_CLOCK = """\
wire p, b, e;
  EHXPLLL #(.CLKFB_DIV(1), .CLKOP_DIV(6)) pll (.CLKI(clk), .CLKFB(p), .CLKOP(p));
  ECLKBRIDGECS bridge (.CLK0(p), .SEL(1'b0), .ECSOUT(b));
  ECLKSYNCB sync (.ECLKI(b), .STOP(1'b0), .ECLKO(e));
  CLKDIVF #(.DIV("2.0")) div (.CLKI(e), .RST(1'b0), .ALIGNWD(1'b0), .CDIVX(ck));"""


@pytest.mark.slow()
@pytest.mark.parametrize(
    ("buffer", "refused"),
    [
        ("DCCA g (.CLKI(clk), .CE(1'b1), .CLKO(ck));", "DCCA 'g'"),
        (_DCSC, "DCSC 'g'"),
        (_EDGE_CLOCK, ""),
    ],
    ids=["dcca", "dcsc", "edge-clock"],
)
def test_clock_buffer_builds_as_a_whole_chip_and_out_of_context_only_if_it_can(
    tmp_path: Path, buffer: str, refused: str
) -> None:
    rtl = _CHAIN.replace("reg", f"wire ck; {buffer} reg").replace("posedge clk", "posedge ck")

    report, text = _build(tmp_path, rtl, _CLK_100)
    assert report["status"]["grade"] == "pass", text

    report, text = _build(tmp_path, rtl, _CLK_100, frontend="sv2v, out_of_context: true")
    assert report["status"]["grade"] == ("error" if refused else "pass"), text
    assert (f"nextpnr cannot build {refused} with out_of_context: true" in text) is bool(refused)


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
def test_compact_profile_saves_luts_and_repeats(tmp_path: Path) -> None:
    compact = ("--ppa-profile", "compact")
    balanced, text = _build(tmp_path, _WIDE_MUX, _CLK_100)
    small, small_text = _build(tmp_path, _WIDE_MUX, _CLK_100, *compact)
    again, _ = _build(tmp_path, _WIDE_MUX, _CLK_100, *compact, "--no-cache")

    assert balanced["status"]["grade"] == small["status"]["grade"] == "pass", text + small_text
    assert small["cache"]["cached"] is False
    assert small["metrics"]["lut_count"] < balanced["metrics"]["lut_count"]
    assert small["metrics"]["ff_count"] == balanced["metrics"]["ff_count"]
    assert again["metrics"] == small["metrics"]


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
    ("rtl", "compared"),
    [(_LATCH, "pass"), (_LOOP, "pass"), (_TWO_DRIVERS, "error")],
    ids=["latch", "comb-loop", "two-drivers"],
)
def test_failing_structure_fails_again_and_as_a_baseline(
    tmp_path: Path, rtl: str, compared: str
) -> None:
    """Booley measures a latch or loop build, but nextpnr stops at two drivers."""
    first, text = _build(tmp_path, rtl, "")
    again, _ = _build(tmp_path, rtl, "")

    assert first["status"]["grade"] == again["status"]["grade"] == "fail", text
    assert again["cache"]["cached"] is False

    git(tmp_path, "init", "-q")
    git(tmp_path, "add", "top.v", "top.lpf", "ecp5.core", ".booley/config")
    git(tmp_path, "commit", "-qm", "refused structure")
    report, text = _build(tmp_path, _CHAIN, _CLK_100, "--baseline", "HEAD")

    assert report["status"]["grade"] == compared, text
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
    assert "nextpnr times each loop from one pin only" in text


@pytest.mark.slow()
@pytest.mark.parametrize(
    ("part", "constraint"),
    [(_ECP5, _CLK_100), ("iCE40HX8K-CT256", "set_io clk J3\n")],
    ids=["ecp5", "ice40"],
)
def test_waived_build_is_reused_only_under_the_waiver(
    tmp_path: Path, part: str, constraint: str
) -> None:
    waiver = ("top", "latch")
    fresh, text = _build(tmp_path, _LATCH, constraint, part=part, waiver=waiver)
    reused, reused_text = _build(tmp_path, _LATCH, constraint, part=part, waiver=waiver)

    assert fresh["status"]["grade"] == reused["status"]["grade"] == "pass", reused_text
    assert reused["cache"]["cached"] is True
    assert reused["conditions"] == fresh["conditions"]
    assert reused["conditions"]["structural_findings"], text
    assert reused["metrics"] == fresh["metrics"]

    git(tmp_path, "init", "-q")
    git(tmp_path, "add", "top.v", "top.lpf", "ecp5.core", ".booley/config")
    git(tmp_path, "commit", "-qm", "waived latch")
    compared, text = _build(
        tmp_path, _LATCH, constraint, "--baseline", "HEAD", part=part, waiver=waiver
    )

    assert compared["status"]["grade"] == "pass", text
    assert compared["comparison"]["baseline"]["conditions"] == fresh["conditions"]

    removed, text = _build(tmp_path, _LATCH, constraint, part=part)

    assert removed["status"]["grade"] == "fail", text
    assert removed["cache"]["cached"] is False


_HX8K, _UP5K = "iCE40HX8K-CT256", "iCE40UP5K-SG48"
_LUTS_WITH_FLIP_FLOPS = """\
module top(input clk, input en, input [7:0] d, output reg [7:0] q, output reg [7:0] n);
  always @(posedge clk) begin q <= q ^ d; if (en) n <= n + d; end
endmodule
"""
_ICE40_RAM = """\
module top(input clk, input we, input [7:0] a, input [15:0] d, output reg [15:0] q);
  reg [15:0] ram [0:255];
  always @(posedge clk) begin if (we) ram[a] <= d; q <= ram[a]; end
endmodule
"""
# Its output is not registered. The words in capitals are what a test sets.
_ICE40_MULTIPLIER = """\
module top(input clk, input a, output reg q);
  wire [31:0] o;
  reg [15:0] r;
  SB_MAC16 #(.NEG_TRIGGER(FALLING), .A_REG(REGISTERED), .TOPOUTPUT_SELECT(2'b11),
             .BOTOUTPUT_SELECT(2'b11))
    mac (.CLK(CLOCK), .CE(1'b1), .A(FEEDBACK), .B(r), .C(16'b0), .D(16'b0), .O(o));
  always @(posedge clk) begin r <= {r[14:0], a}; q <= ^o; end
endmodule
"""


@pytest.mark.slow()
@pytest.mark.parametrize(
    ("part", "rtl", "mhz", "period", "grade", "counts"),
    [
        (_HX8K, _CHAIN, 100, 10.0, "pass", (0, 20, 0, 0)),
        (_HX8K, _LUTS_WITH_FLIP_FLOPS, 100, 10.0, "pass", (16, 16, 0, 0)),
        (_HX8K, _LUTS_WITH_FLIP_FLOPS, 900, 1.111, "fail", (16, 16, 0, 0)),
        (_HX8K, _ICE40_RAM, 100, 10.0, "pass", (None, None, 1, 0)),
    ],
    ids=["chain", "lut-and-flip-flop", "missed-clock", "block-ram"],
)
def test_ice40_known_answer(
    tmp_path: Path,
    part: str,
    rtl: str,
    mhz: int,
    period: float,
    grade: str,
    counts: tuple[int | None, ...],
) -> None:
    report, text = _build(tmp_path, rtl, f"set_frequency clk {mhz}\n", part=part)

    assert report["status"]["grade"] == grade, text
    metrics = report["metrics"]
    names = ("lut_count", "ff_count", "bram_count", "dsp_count")
    for name, count in zip(names, counts, strict=True):
        assert count is None or metrics[name] == count, text
    assert metrics["per_clock"]["clk"]["period_ns"] == period
    assert (metrics["wns_ns"] < 0) is (grade == "fail")
    assert metrics["hold_slack"] == "not reported"


@pytest.mark.slow()
@pytest.mark.parametrize(
    ("values", "grade", "reason"),
    [
        ({}, "pass", ""),
        ({"REGISTERED": "1'b1", "FEEDBACK": "~o[15:0]"}, "pass", ""),
        ({"FEEDBACK": "~o[15:0]"}, "fail", "comb_loop"),
        ({"CLOCK": ""}, "error", "CLK of SB_MAC16 'mac' is unconnected or constant"),
        ({"OPEN": "yes"}, "error", "CLK of SB_MAC16 'kept.mac' is unconnected or constant"),
        ({"FALLING": "1"}, "error", "SB_MAC16 'mac' has NEG_TRIGGER(1)"),
    ],
    ids=[
        "plain",
        "registered-feedback",
        "loop",
        "open-clock",
        "open-clock-of-a-kept-module",
        "falling-edge",
    ],
)
def test_ice40_multiplier(tmp_path: Path, values: dict[str, str], grade: str, reason: str) -> None:
    rtl = _ICE40_MULTIPLIER
    defaults = {"REGISTERED": "1'b0", "FEEDBACK": "r", "CLOCK": "clk", "FALLING": "1'b0"}
    for word, value in (defaults | values).items():
        rtl = rtl.replace(word, value)
    if "OPEN" in values:
        rtl = rtl.replace("module top", "(* keep_hierarchy *) module inner")
        rtl += "module top(input clk, input a, output q); inner kept(.clk(), .a(a), .q(q)); endmodule\n"
    report, text = _build(tmp_path, rtl, "set_frequency clk 24\n", part=_UP5K)

    assert report["status"]["grade"] == grade, text
    assert report["metrics"]["dsp_count"] == 1
    assert "counts a path through one without registers as two paths" in text
    assert reason in text


_SHIFTER = "module top(input clk, d, output q); reg [7:0] s; always @(posedge clk) s <= {s, "
_PAD_OUTPUT = "d}; (* syn_useioff *) reg r; always @(negedge clk) r <= ^s; assign q = r;"
_PAD_INPUT = "r}; (* syn_useioff *) reg r; always @(negedge clk) r <= d; assign q = ^s;"
_SB_IO = "d}; SB_IO #(6'b010101, 0, 1) r(.PACKAGE_PIN(q), .OUTPUT_CLK(clk), .D_OUT_0(^s));"
_PADS = 'FREQUENCY PORT "clk" 40 MHZ;\nLOCATE COMP "q" SITE "P3";\nLOCATE COMP "d" SITE "L16";\n'


@pytest.mark.slow()
@pytest.mark.parametrize(
    ("register", "grade", "half"),
    [
        (_PAD_OUTPUT, "error", None),
        (_PAD_INPUT, "error", None),
        (_PAD_OUTPUT.replace("negedge", "posedge"), "pass", False),
        (_PAD_OUTPUT.replace("(* syn_useioff *)", ""), "pass", True),
        (_SB_IO, "pass", True),
    ],
    ids=["falling-output", "falling-input", "rising", "falling-in-the-fabric", "ice40-falling"],
)
def test_register_at_a_pad(tmp_path: Path, register: str, grade: str, half: bool | None) -> None:
    """A path to the falling edge has *half* of the 25 ns period."""
    part, lpf = (_UP5K, "set_frequency clk 40\n") if register == _SB_IO else (_ECP5, _PADS)
    report, text = _build(tmp_path, f"{_SHIFTER}{register} endmodule\n", lpf, part=part)

    assert report["status"]["grade"] == grade, text
    assert ("the paths of 'r' at the rising edge" in text) is (grade == "error")
    assert half in (None, 0 < report["metrics"]["wns_ns"] < 12.5)


_ONE_FLIP_FLOP = """\
module top(input clk, input en, input d, output reg q);
  CLOCK
  always @(posedge g) q <= d;
endmodule
"""
_DIVIDED = "reg t = 0; always @(posedge clk) t <= ~t; (* keep *) wire g = t;"
_ECP5_PLL = "wire g; EHXPLLL #(.CLKOP_DIV(6)) pll (.CLKI(clk), .CLKFB(g), .CLKOP(g));"
_ICE40_ONE_PLL = """wire g; SB_PLL40_CORE #(.DIVF(7'd31), .DIVQ(3'd3), .FILTER_RANGE(3'd1))
    pll (.REFERENCECLK(clk), .RESETB(1'b1), .BYPASS(1'b0), .PLLOUTGLOBAL(g));"""
_OUT_OF_CONTEXT = "sv2v, out_of_context: true"


@pytest.mark.slow()
@pytest.mark.parametrize(
    ("part", "clock", "frontend"),
    [
        (_ECP5, _DIVIDED, "sv2v"),
        (_ECP5, "(* keep *) wire g = clk & en;", _OUT_OF_CONTEXT),
        (_ECP5, _ECP5_PLL, "sv2v"),
        (_ECP5, "wire g; IB buffer (.I(clk), .O(g));", "sv2v"),
        (_HX8K, _DIVIDED, "sv2v"),
        (_HX8K, _ICE40_ONE_PLL, "sv2v"),
        (_UP5K, "(* keep *) wire g = ~clk;", "sv2v"),
        (_UP5K, "(* keep *) wire g = clk & en;", "sv2v"),
        (_UP5K, _DIVIDED, "sv2v"),
    ],
    ids=[
        "ecp5-divided",
        "ecp5-gated-out-of-context",
        "ecp5-pll",
        "ecp5-pad",
        "ice40-divided",
        "ice40-pll",
        "ice40-multiplier-inverted",
        "ice40-multiplier-gated",
        "ice40-multiplier-divided",
    ],
)
def test_derived_clock_is_named_only_without_a_constraint(
    tmp_path: Path, part: str, clock: str, frontend: str
) -> None:
    """A PLL and a pad pass on the constraint of ``clk``; any other clock needs its own."""
    rtl = _ONE_FLIP_FLOP.replace("CLOCK", clock)
    if part == _UP5K:
        rtl = _ICE40_MULTIPLIER.replace("(CLOCK)", "(g)").replace("FALLING", "0")
        rtl = rtl.replace("REGISTERED", "1").replace("FEEDBACK", "r")
        rtl = rtl.replace("input a,", "input a, input en,").replace(
            "wire [31:0]", f"{clock} wire [31:0]"
        )
    line = 'FREQUENCY NET "{}" 24 MHZ;\n' if part == _ECP5 else "set_frequency {} 24\n"
    passed_on = "pll" in clock or "IB" in clock
    clk, both = line.format("clk"), line.format("clk") + line.format("g")

    for constraints, named in (
        ("" if passed_on else clk, ["g"]),
        (clk if passed_on else both, []),
    ):
        report, text = _build(tmp_path, rtl, constraints, part=part, frontend=frontend)

        assert report["status"]["grade"] == "pass", text
        assert re.findall(r"clock (\S+) is unconstrained", text) == named


_ICE40_CROSSING = """\
module top(input clk, input en, input en2, input a, output reg s);
  CLOCKS
  reg [11:0] x, y;
  reg [23:0] r, q;
  always @(posedge f) begin x <= {x[10:0], a}; y <= {y[10:0], x[11]}; end
  always @(posedge g) begin r <= x * y; q <= r ^ {q[22:0], q[23]}; s <= q[23]; end
endmodule
"""
_ICE40_GATES = """\
(* keep *) wire f0 = clk & en; (* keep *) wire g = clk & en2; wire f;
  SB_GB buffer (.USER_SIGNAL_TO_GLOBAL_BUFFER(f0), .GLOBAL_BUFFER_OUTPUT(f));"""
_ICE40_PLL = """\
wire f, g;
  SB_PLL40_2F_CORE #(.FEEDBACK_PATH("PHASE_AND_DELAY"), .DIVF(7'd0), .DIVQ(3'd3),
    .FILTER_RANGE(3'd1), .PLLOUT_SELECT_PORTA("SHIFTREG_0deg"),
    .PLLOUT_SELECT_PORTB("SHIFTREG_90deg"))
    pll (.REFERENCECLK(clk), .RESETB(1'b1), .BYPASS(1'b0),
         .PLLOUTGLOBALA(f), .PLLOUTGLOBALB(g));"""
# The whole crossing in a module, where it and its instance ask Yosys to keep it apart.
_ICE40_KEPT_PLL = """\
(* keep_hierarchy *)
CROSSING
module top(input clk, input en, input en2, input a, output s);
  (* keep_hierarchy *) crossing kept(.clk(clk), .en(en), .en2(en2), .a(a), .s(s));
endmodule
""".replace("CROSSING", _ICE40_CROSSING.replace("module top", "module crossing"))


@pytest.mark.slow()
@pytest.mark.parametrize(
    ("design", "clocks", "pcf"),
    [
        (_ICE40_CROSSING, _ICE40_GATES, "set_frequency f0 150\nset_frequency g 150\n"),
        (_ICE40_CROSSING, _ICE40_PLL, "set_frequency clk 50\n"),
        (_ICE40_KEPT_PLL, _ICE40_PLL, "set_frequency clk 50\n"),
    ],
    ids=["gated-clocks", "pll-phase", "kept-module"],
)
def test_ice40_missed_path_between_related_clocks_fails(
    tmp_path: Path, design: str, clocks: str, pcf: str
) -> None:
    report, text = _build(tmp_path, design.replace("CLOCKS", clocks), pcf, part=_HX8K)

    assert report["status"]["grade"] == "fail", text
    assert report["metrics"]["ff_count"] >= 24, text
    assert min(clock["wns_ns"] for clock in report["metrics"]["per_clock"].values()) >= 0
    assert report["metrics"]["wns_ns"] < 0


_ICE40_HELD = """\
module held(input a, input b, input c, output [3:0] y); {} endmodule
module top(input clk, input a, input b, input c, output [3:0] y); held u(a, b, c, y); endmodule
"""
_ICE40_RING_OF_TWO = """\
module stage(input a, input b, output y); assign y = ~(a & b); endmodule
module held(input a, input b, input c, output [3:0] y);
  stage u_0(y[1], a, y[0]); stage u_1(y[0], b, y[1]); assign y[3:2] = {a, c};
endmodule
module top(input clk, input a, input b, input c, output [3:0] y); held u(a, b, c, y); endmodule
"""


@pytest.mark.slow()
@pytest.mark.parametrize(
    ("rtl", "kind", "luts"),
    [
        (_ICE40_HELD.format("reg q; always @* if (a) q = b; assign y = q;"), "latch", 1),
        (
            _ICE40_HELD.format(
                "reg m, s; always @* if (!a) m = ~s; always @* if (a) s = m; assign y = {m, s};"
            ),
            "latch",
            3,
        ),
        (_ICE40_RING_OF_TWO, "comb_loop", 4),
        (
            _ICE40_HELD.format(
                "assign y[1:0] = {b ? y[0] | c : ~y[1] & a, a ? y[1] ^ b : y[0] & c};"
                " assign y[3:2] = 0;"
            ),
            "comb_loop",
            7,
        ),
        (
            _ICE40_HELD.format("assign y = {y[0], y[1], y[2], y[3]} + {a, b, c, a};"),
            "comb_loop",
            4,
        ),
        (_ICE40_HELD.format("assign y = a; assign y = 4'b0;"), "multi_driven", 0),
    ],
    ids=["latch", "latches-in-a-loop", "two-instances", "crossing", "carry-chain", "two-drivers"],
)
def test_ice40_structure_is_judged_by_its_synth_waiver(
    tmp_path: Path, rtl: str, kind: str, luts: int
) -> None:
    waiver = ("held", "latch" if kind == "latch" else "comb_loop")
    waived, text = _build(tmp_path, rtl, "set_io clk J3\n", part=_HX8K, waiver=waiver)
    refused, refused_text = _build(tmp_path, rtl, "set_io clk J3\n", part=_HX8K)

    waivable = kind != "multi_driven"
    assert waived["status"]["grade"] == ("pass" if waivable else "fail"), text
    assert (f"WAIVED -- {kind} in held (u): test" in text) is waivable
    assert waived["metrics"]["lut_count"] == luts
    assert ("nextpnr times each loop from one pin only" in text) is (luts > 1)
    assert refused["status"]["grade"] == "fail", refused_text
    assert f"CRITICAL -- {kind} in held (u)" in refused_text
    paste = f'[[synth_waivers]]\n    module = "held"\n    kind = "{kind}"'
    assert (paste in refused_text) is waivable


# A product of registers on ``clk`` ends at a register on the gated clock ``g``. nextpnr lists a
# path through a latch in full only when it comes to the register first, which is by name.
_WAIVED_GATE = """\
module icg(input clk, input en, input d, input open, output g, output reg h);
  reg l, m;
  always @* if (!clk) l = en;
  always @* if (open) m = d;
  always @* if (!open) h = m;
  GATE
endmodule
module top(input clk, input en, input [3:0] i, output reg z);
  reg [31:0] s;
  wire g, held, odd = ^(s[15:0] * s[31:16]);
  icg u_icg(.clk(clk), .en(en), .d(odd), .open(s[0]), .g(g), .h(held));
  always @(posedge clk) s <= {s[27:0], i};
  always @(posedge g) z <= DATA;
endmodule
"""
_INVERTING_LATCH = "reg n; always @* if (en) n = ~clk; assign g = n;"


@pytest.mark.slow()
@pytest.mark.parametrize(
    ("part", "gate", "data", "mhz"),
    [
        (_HX8K, "assign g = clk & l;", "odd", 100),
        (_HX8K, "assign g = ~(clk & l);", "odd", 50),
        (_HX8K, "assign g = clk & l;", "held", 100),
        (_ECP5, "assign g = ~(clk & l);", "odd", 80),
        (_ECP5, _INVERTING_LATCH, "odd", 80),
        (_ECP5, "assign g = clk & l;", "held", 200),
    ],
    ids=[
        "ice40-gate",
        "ice40-inverting-gate",
        "ice40-through-latches",
        "ecp5-inverting-gate",
        "ecp5-inverting-latch",
        "ecp5-through-latches",
    ],
)
def test_missed_path_through_a_waived_module_fails(
    tmp_path: Path, part: str, gate: str, data: str, mhz: int
) -> None:
    rtl = _WAIVED_GATE.replace("GATE", gate).replace("DATA", data)
    constraints = f"set_frequency clk {mhz}\nset_frequency g {mhz}\n"
    if part == _ECP5:
        constraints = f'FREQUENCY PORT "clk" {mhz} MHZ;\nFREQUENCY NET "g" {mhz} MHZ;\n'
    report, text = _build(tmp_path, rtl, constraints, part=part, waiver=("icg", "latch"))

    assert "WAIVED -- latch in icg (u_icg): test" in text
    assert report["metrics"]["wns_ns"] < 0, text
    assert "a path from the clock edge that opens a latch" in text


@pytest.mark.slow()
def test_ice40_reuse_and_baseline(tmp_path: Path) -> None:
    _write(tmp_path, _CHAIN, "set_frequency clk 100\n", part=_HX8K)
    git(tmp_path, "init", "-q")
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-qm", "20 flip-flops")
    longer = _CHAIN.replace("[19:0]", "[29:0]").replace("[18:0]", "[28:0]")
    longer = longer.replace("chain[19]", "chain[29]")
    options = ("--baseline", "HEAD")

    report, text = _build(tmp_path, longer, "set_frequency clk 100\n", *options, part=_HX8K)
    again, _ = _build(tmp_path, longer, "set_frequency clk 100\n", *options, part=_HX8K)
    forced, _ = _build(tmp_path, longer, "set_frequency clk 100\n", "--no-cache", part=_HX8K)

    delta = report["comparison"]["deltas"]["ff_count"]
    assert (delta["current"], delta["baseline"]) == (30, 20), text
    assert [run["cache"]["cached"] for run in (report, again, forced)] == [False, True, False]
    assert again["metrics"] == forced["metrics"] == report["metrics"]


# The order in which Yosys reads, elaborates and maps this design changes its LUTs.
_ICE40_TWO_MACS = """\
module mac #(parameter W = 8) (input clk, input [W-1:0] a, b, output reg [2*W-1:0] p);
  always @(posedge clk) p <= a * b + p;
endmodule
module top #(parameter W = 16) (input clk, input [15:0] a, b, output reg [31:0] q);
  wire [31:0] p, r;
  mac #(W) u(clk, a, b, p);
  mac #(16) v(clk, a ^ b, p[15:0], r);
  always @(posedge clk) q <= p ^ r;
endmodule
"""
_ICE40_NATIVE = """\
cd /work/.booley/build/edalize/fpga; mkdir native; cd native
source=$(echo ../fpga-fusesoc/*/fpga/src/*)
yosys -q -p "CHPARAM synth_ice40 -top top -json netlist.json" $source/top.v
nextpnr-ice40 -q --seed 1 --report report.json --hx8k --package ct256 --json netlist.json \
  --pcf $source/top.lpf --pcf-allow-unconstrained
cmp report.json ../fpga/report.json
"""
_ICE40_PARAMETER = """\
    parameters: [W]
parameters:
  W: {datatype: int, paramtype: vlogparam, default: 12}
"""


@pytest.mark.slow()
@pytest.mark.parametrize(
    ("parameter", "chparam"),
    [("", ""), (_ICE40_PARAMETER, "chparam -set W 12 top;")],
    ids=["defaults", "top-parameter"],
)
def test_ice40_build_equals_the_native_one(tmp_path: Path, parameter: str, chparam: str) -> None:
    _write(tmp_path, _ICE40_TWO_MACS, "set_io clk J3\n", part=_HX8K, frontend="verilog")
    with (tmp_path / "ecp5.core").open("a", encoding="utf-8", newline="\n") as core:
        core.write(parameter)
    text = _run_flow(tmp_path, "fpga")

    native = ["bash", "-ec", _ICE40_NATIVE.replace("CHPARAM", chparam)]
    run = _run_python(tmp_path, "-c", f"import subprocess; subprocess.run({native}, check=True)")

    assert run.returncode == 0, run.stdout + run.stderr + text
