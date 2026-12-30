"""The Yosys RTL frontends as any Booley Flow calls them, with plain values."""

from __future__ import annotations

from pathlib import Path

import pytest

_VERILOG_TAIL = "chparam -set WIDTH 8 top; hierarchy -libdir ./ -check -top top; proc"


@pytest.mark.parametrize(
    ("frontend", "read_step", "header"),
    [
        ("sv2v", f"read_verilog sv2v_converted.v; {_VERILOG_TAIL}", None),
        (
            "slang",
            "read_slang --top top -I ../inc -D SYNTHESIS -D MSG=a b -G WIDTH=8 --single-unit"
            " ../rtl/top.v; hierarchy -check -top top; proc; chformal -remove",
            None,
        ),
        (
            "verilog",
            f"read_verilog -I ../inc booley_defines.vh ../rtl/top.v; {_VERILOG_TAIL}",
            "`define SYNTHESIS\n`define MSG a b\n",
        ),
    ],
    ids=["sv2v", "slang", "verilog"],
)
def test_read_step_from_plain_values(
    tmp_path: Path, frontend: str, read_step: str, header: str | None
) -> None:
    from booley.flows import yosys_frontend

    build_dir = tmp_path / "build"
    build_dir.mkdir()
    defines = ["SYNTHESIS", "MSG=a b"]

    sources, inc_dirs = yosys_frontend.yosys_inputs(
        build_dir,
        frontend=frontend,
        sources=[tmp_path / "rtl" / "top.v"],
        inc_dirs=[tmp_path / "inc"],
        defines=defines,
    )
    commands = yosys_frontend.rtl_frontend_commands(
        sources,
        "top",
        frontend=frontend,
        inc_dirs=inc_dirs,
        defines=defines,
        params={"WIDTH": "8"},
        slang_options=["--single-unit"],
        keep_hierarchy=False,
    )

    assert commands == read_step
    written = build_dir / "booley_defines.vh"
    assert (written.read_text(encoding="utf-8") if written.exists() else None) == header
