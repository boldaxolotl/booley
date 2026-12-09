"""Tristate-buffer discovery, the techmap it writes, and the script around it."""

from __future__ import annotations

import gzip
import re
from pathlib import Path

import pytest

from booley.flows.synth.backends.pipeline import SynthSpec, configure_synthesis
from booley.flows.synth.backends.yosys import tristate
from booley.flows.synth.backends.yosys.tristate import TristateBuffer
from booley.flows.synth.mode import SynthMode
from booley.flows.synth.timing import StaTimingConfig
from tests.flows.synth.captured_yosys import load_capture

_NANGATE_NAME = "NangateOpenCellLibrary_typical_ccs.lib"


def _cell(name: str, area: float, function: str, three_state: str, enable: str = "EN") -> str:
    return f"""
  cell ("{name}") {{
    area : {area};
    pin (A) {{ direction : input; }}
    pin ({enable}) {{ direction : input; }}
    pin (Z) {{
      direction : output;
      function : "{function}";
      three_state : "{three_state}";
    }}
  }}"""


def _liberty(*cells: str) -> str:
    gates = """
  cell (INV_X1) {
    area : 1;
    pin (A) { direction : input; }
    pin (ZN) { direction : output; function : "!A"; }
  }
  cell (BUF_X1) {
    area : 2;
    pin (A) { direction : input; }
    pin (Z) { direction : output; function : "A"; }
  }"""
    return "/* toy */ library (test) {" + gates + "".join(cells) + "\n}\n"


# The Nangate TBUF_X1 shape: the output floats when EN is 1, so EN is active low.
_NANGATE_TRISTATE = _liberty(
    _cell("TBUF_X2", 2.66, "A", "EN"),
    _cell("TBUF_X1", 2.128, "A", "EN"),
    _cell("TINV_X1", 1.064, "!A", "EN"),
)


def _write(tmp_path: Path, text: str, name: str = _NANGATE_NAME) -> Path:
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


def _spec(liberty: Path, *, frontend: str = "sv2v", flatten: bool = True, **fields) -> SynthSpec:
    return SynthSpec(
        design_name="dut",
        sources=fields.pop("sources", ()),
        inc_dirs=(),
        defines=(),
        params={},
        liberty=liberty,
        liberty_found=True,
        flatten=flatten,
        abc_recipe=None,
        frontend=frontend,
        timing=StaTimingConfig(mode=SynthMode.LOGICAL),
    )


def _script_lines(tmp_path: Path, spec: SynthSpec) -> list[str]:
    configure_synthesis(spec, tmp_path / "build")
    return (tmp_path / "build" / "synth.ys").read_text(encoding="utf-8").splitlines()


@pytest.mark.parametrize(
    ("liberty_text", "expected"),
    [
        pytest.param(  # smallest area wins; the cheaper inverting TINV never qualifies
            _NANGATE_TRISTATE,
            TristateBuffer("TBUF_X1", "A", "EN", "Z", active_low_enable=True),
            id="nangate-active-low",
        ),
        pytest.param(  # sky130 ebufn: dont_use cells are skipped, whatever their area
            _liberty(
                _cell("ebufn_4", 12.5, "A", "TE_B", "TE_B"),
                _cell("ebufn_2", 10.0, "A", "TE_B", "TE_B"),
                _cell("ebufn_1", 5.0, "A", "TE_B", "TE_B").replace(
                    "area : 5.0;", "area : 5.0; dont_use : true;"
                ),
            ),
            TristateBuffer("ebufn_2", "A", "TE_B", "Z", active_low_enable=True),
            id="sky130-ebufn",
        ),
        pytest.param(  # gf180 bufz: whitespace and parentheses around the negation
            _liberty(_cell("bufz_1", 9.0, "(A)", "(! EN)")),
            TristateBuffer("bufz_1", "A", "EN", "Z", active_low_enable=False),
            id="active-high-parenthesized",
        ),
        pytest.param(
            _liberty(_cell("bufz_2", 9.0, "A", "EN'")),
            TristateBuffer("bufz_2", "A", "EN", "Z", active_low_enable=False),
            id="active-high-postfix-not",
        ),
        pytest.param(_liberty(_cell("TINV_X1", 1.0, "!A", "EN")), None, id="inverting-only"),
        pytest.param(_liberty(_cell("odd", 1.0, "A", "EN & A")), None, id="enable-expression"),
        pytest.param(_liberty(_cell("same", 1.0, "A", "A")), None, id="enable-is-data"),
        pytest.param(_liberty(_cell("nodata", 1.0, "B", "EN")), None, id="function-not-an-input"),
        pytest.param(_liberty(), None, id="no-tristate-cell"),
        pytest.param(
            _liberty(_cell("busy", 1.0, "A", "EN").replace("pin (A)", "pin (B) {} pin (A)")),
            None,
            id="extra-pin",
        ),
        pytest.param(
            _liberty(_cell("late", 1.0, "A", "EN").replace("area : 1.0;", "area : big;")),
            TristateBuffer("late", "A", "EN", "Z", active_low_enable=True),
            id="area-unreadable",
        ),
    ],
)
def test_find_tristate_buffer(tmp_path: Path, liberty_text: str, expected: TristateBuffer | None):
    assert tristate.find_tristate_buffer(_write(tmp_path, liberty_text)) == expected


def test_find_tristate_buffer_reads_a_gzip_liberty(tmp_path: Path):
    path = tmp_path / "lib.lib.gz"
    path.write_bytes(gzip.compress(_NANGATE_TRISTATE.encode()))
    found = tristate.find_tristate_buffer(path)
    assert found is not None
    assert found.cell == "TBUF_X1"


@pytest.mark.parametrize("name", ["missing.lib", "bad.lib.gz"])
def test_find_tristate_buffer_unreadable_file_is_none(tmp_path: Path, name: str):
    (tmp_path / "bad.lib.gz").write_bytes(b"not gzip")
    assert tristate.find_tristate_buffer(tmp_path / name) is None


def test_active_low_cell_gets_an_enable_inverter(tmp_path: Path):
    liberty = _write(tmp_path, _NANGATE_TRISTATE)

    buffer = tristate.write_tristate_map(liberty, tmp_path)

    assert buffer is not None
    assert (tmp_path / "tristate_map.v").read_text(encoding="utf-8") == (
        "module \\$_TBUF_ (input A, input E, output Y);\n"
        "  wire enable_n;\n"
        "  \\$_NOT_ booley_tristate_enable_inv (.A(E), .Y(enable_n));\n"
        "  TBUF_X1 _TECHMAP_REPLACE_ (.A(A), .EN(enable_n), .Z(Y));\n"
        "endmodule\n"
    )


def test_active_high_cell_is_mapped_directly(tmp_path: Path):
    liberty = _write(tmp_path, _liberty(_cell("bufz_1", 9.0, "A", "!OE", "OE")))

    tristate.write_tristate_map(liberty, tmp_path)

    assert (tmp_path / "tristate_map.v").read_text(encoding="utf-8") == (
        "module \\$_TBUF_ (input A, input E, output Y);\n"
        "  bufz_1 _TECHMAP_REPLACE_ (.A(A), .OE(E), .Z(Y));\n"
        "endmodule\n"
    )


def test_a_stale_map_is_removed_when_the_liberty_has_no_cell(tmp_path: Path):
    (tmp_path / "tristate_map.v").write_text("stale", encoding="utf-8")

    assert tristate.write_tristate_map(_write(tmp_path, _liberty()), tmp_path) is None
    assert not (tmp_path / "tristate_map.v").exists()


@pytest.mark.parametrize(
    ("flatten", "frontend", "before"),
    [
        (True, "sv2v", ["flatten", "tribuf", "opt_clean t:$tribuf %m", "tribuf -merge"]),
        (False, "slang", ["tribuf", "opt_clean t:$tribuf %m", "tribuf -merge"]),
    ],
    ids=["sv2v-flatten", "slang-no-flatten"],
)
def test_resolution_brackets_synth(
    tmp_path: Path, flatten: bool, frontend: str, before: list[str]
):
    spec = _spec(_write(tmp_path, _NANGATE_TRISTATE), flatten=flatten, frontend=frontend)
    lines = _script_lines(tmp_path, spec)

    at = next(i for i, line in enumerate(lines) if line.startswith("synth -top"))

    assert lines[at - len(before) : at] == before
    assert lines[at + 1 : at + 3] == ["tribuf -logic", "techmap"]
    assert lines[at + 3] == "tee -q -o ./premap_check_dut.txt check"
    assert ("-flatten" in lines[at]) is flatten
    assert ("flatten" in lines) is flatten


def test_buffers_are_mapped_after_dfflibmap_and_before_abc(tmp_path: Path):
    lines = _script_lines(tmp_path, _spec(_write(tmp_path, _NANGATE_TRISTATE)))

    at = next(i for i, line in enumerate(lines) if line.startswith("dfflibmap"))

    assert lines[at + 1] == "techmap -map tristate_map.v"
    assert lines[at + 2].startswith("tee -o ./log_abc_dut.txt abc")
    assert (tmp_path / "build" / "tristate_map.v").is_file()


def test_liberty_without_a_buffer_guards_the_ports(tmp_path: Path):
    lines = _script_lines(tmp_path, _spec(_write(tmp_path, _liberty())))

    at = next(i for i, line in enumerate(lines) if line.startswith("dfflibmap"))

    assert lines[at + 1 : at + 3] == [
        "tee -q -o tristate_ports_dut.txt select -list t:$_TBUF_ %co:+[Y] %a x:* %i",
        "select -assert-none t:$_TBUF_",
    ]
    assert not (tmp_path / "build" / "tristate_map.v").exists()


def test_unmapped_tristate_failure_names_ports_and_liberty(tmp_path: Path):
    message = tristate.unmapped_tristate_failure("dut/pad\ndut/y\n", "", tmp_path / "x.lib")

    assert message is not None
    assert "x.lib" in message
    assert "driving dut.pad, dut.y cannot be mapped" in message
    assert re.search(r"multi-driven|unknown", message) is None


def test_unmapped_tristate_failure_falls_back_to_the_assertion(tmp_path: Path):
    log = "ERROR: Assertion failed: selection is not empty: t:$_TBUF_\n"

    message = tristate.unmapped_tristate_failure("", log, tmp_path / "x.lib")

    assert message is not None
    assert "the design's tristate outputs" in message


def test_unmapped_tristate_failure_ignores_log_noise_in_the_listing(tmp_path: Path):
    listing = "Warning: empty selection\ndut/pad\n"

    message = tristate.unmapped_tristate_failure(listing, "", tmp_path / "x.lib")

    assert message is not None
    assert "driving dut.pad cannot be mapped" in message


@pytest.mark.parametrize("ports", [None, "", "\n", "Warning: empty selection\n"])
def test_no_unmapped_tristate_means_no_failure(tmp_path: Path, ports: str | None):
    assert tristate.unmapped_tristate_failure(ports, "all fine\n", tmp_path / "x.lib") is None


_CAPTURES = {
    "sv2v": ("tristate_sv2v_yosys_0_71.txt", "sv2v", True, True),
    "slang": ("tristate_slang_yosys_0_71.txt", "slang", True, True),
    "hier": ("tristate_hier_sv2v_yosys_0_71.txt", "sv2v", False, True),
    "short": ("tristate_short_sv2v_yosys_0_71.txt", "sv2v", True, True),
    "no-cell": ("tristate_no_cell_sv2v_yosys_0_71.txt", "sv2v", True, False),
}


@pytest.mark.parametrize("case", list(_CAPTURES))
def test_tristate_captures_match_the_rendered_script(tmp_path: Path, case: str):
    # Generator/source sync: the captures hold the script real Yosys 0.71 ran
    # and the map it read. They must be regenerated when the script changes.
    name, frontend, flatten, has_cell = _CAPTURES[case]
    capture = load_capture(name)
    liberty = _write(tmp_path, _NANGATE_TRISTATE if has_cell else _liberty())
    source = tmp_path / "rtl" / "dut.sv"
    spec = _spec(liberty, frontend=frontend, flatten=flatten, sources=(source,))
    build = tmp_path / "build"
    configure_synthesis(spec, build)

    rendered = (build / "synth.ys").read_text(encoding="utf-8")
    rendered = rendered.replace(liberty.as_posix(), "<LIBERTY>")
    rendered = re.sub(r"(read_slang --top \S+ ).*", r"\1<SOURCES>", rendered)

    assert rendered == capture["synth.ys"]
    map_path = build / "tristate_map.v"
    assert (map_path.read_text(encoding="utf-8") if has_cell else None) == capture.get(
        "tristate_map.v"
    )
