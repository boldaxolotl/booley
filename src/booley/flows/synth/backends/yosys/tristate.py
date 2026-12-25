"""Tristate-buffer support for the Yosys synthesis script.

Yosys has no liberty tristate mapper, so Booley finds the liberty's
tristate-buffer cell itself, by pin function, and writes the techmap that
replaces each generic ``$_TBUF_`` with it. Without such a cell, a tristate that
still drives a port stops the run with a message that names the ports.
"""

from __future__ import annotations

import functools
import gzip
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

TRISTATE_MAP_NAME = "tristate_map.v"

# Before ``synth``: turn z-muxes into ``$tribuf`` cells and merge the drivers of
# one net into one buffer. The clean-up is limited to modules that hold a
# tristate, because slang hides a shared net behind ``$buf`` cells.
TRISTATE_MERGE = ("tribuf", "opt_clean t:$tribuf %m", "tribuf -merge")
# After ``synth``: a buffer that drives no port becomes plain logic.
TRISTATE_RESOLVE = ("tribuf -logic", "techmap")

_COMMENT_RE = re.compile(r"/\*.*?\*/", re.DOTALL)
_TOKEN_RE = re.compile(
    r"(?P<open>(?P<kind>\w+)\s*\(\s*\"?(?P<name>[^\")]*?)\"?\s*\)\s*\{)"
    r"|(?P<close>\})"
    r"|(?P<attr>(?P<key>\w+)\s*:\s*(?P<value>\"[^\"]*\"|[^;{}\n]+?)\s*;)"
)
_IDENT_RE = re.compile(r"[A-Za-z_]\w*")
# One ``module/wire`` line of the port listing; anything else is log noise.
_PORT_LINE_RE = re.compile(r"\S+/\S+")
_FAILURE_ASSERTION = "Assertion failed: selection is not empty: t:$_TBUF_"


@dataclass(frozen=True)
class TristateBuffer:
    """A liberty cell that buffers ``data_pin`` to ``output_pin`` under an enable."""

    cell: str
    data_pin: str
    enable_pin: str
    output_pin: str
    active_low_enable: bool


@dataclass
class _Group:
    kind: str
    name: str
    attrs: dict[str, str] = field(default_factory=dict[str, str])
    pins: list[_Group] = field(default_factory=list["_Group"])


def _read_liberty(liberty: Path) -> str | None:
    try:
        raw = liberty.read_bytes()
        if liberty.name.endswith(".gz"):
            raw = gzip.decompress(raw)
    except (OSError, EOFError):
        return None
    text = _COMMENT_RE.sub("", raw.decode("utf-8", errors="replace"))
    return text.replace("\\\n", " ")


def _parse_cells(text: str) -> list[_Group]:
    """The ``cell`` groups of *text*, each with its ``pin`` groups.

    A token scan over group headers, closing braces and simple attributes. A
    group other than ``cell`` and ``pin`` is tracked only so its braces match.
    """
    cells: list[_Group] = []
    stack: list[_Group] = []
    for match in _TOKEN_RE.finditer(text):
        if match["close"]:
            if stack:
                stack.pop()
        elif match["open"]:
            group = _Group(match["kind"], match["name"].strip())
            if group.kind == "cell":
                cells.append(group)
            elif group.kind == "pin" and stack and stack[-1].kind == "cell":
                stack[-1].pins.append(group)
            stack.append(group)
        elif stack:
            stack[-1].attrs[match["key"]] = match["value"].strip().strip('"').strip()
    return cells


def _canonical(expression: str) -> str:
    """*expression* without whitespace and outer parentheses."""
    text = re.sub(r"\s+", "", expression)
    while text.startswith("(") and text.endswith(")") and _balanced(text[1:-1]):
        text = text[1:-1]
    return text


def _balanced(text: str) -> bool:
    depth = 0
    for char in text:
        depth += (char == "(") - (char == ")")
        if depth < 0:
            return False
    return depth == 0


def _single_pin(expression: str, inputs: set[str]) -> tuple[str, bool] | None:
    """``(pin, inverted)`` when *expression* is one input pin, plain or negated."""
    text = _canonical(expression)
    inverted = False
    if text.startswith("!"):
        inverted, text = True, _canonical(text[1:])
    elif text.endswith("'"):
        inverted, text = True, _canonical(text[:-1])
    if _IDENT_RE.fullmatch(text) and text in inputs:
        return text, inverted
    return None


def _as_buffer(cell: _Group) -> TristateBuffer | None:
    """The tristate buffer *cell* is, or ``None`` when it is anything else."""
    if cell.attrs.get("dont_use", "").lower() == "true":
        return None
    pins = cell.pins
    inputs = {p.name for p in pins if p.attrs.get("direction") == "input"}
    outputs = [p for p in pins if p.attrs.get("direction") == "output"]
    if len(inputs) != 2 or len(outputs) != 1 or len(pins) != 3:
        return None
    output = outputs[0]
    data = _single_pin(output.attrs.get("function", ""), inputs)
    enable = _single_pin(output.attrs.get("three_state", ""), inputs)
    if data is None or enable is None or data[1] or data[0] == enable[0]:
        return None
    # ``three_state`` is the high-impedance condition: a plain pin means the
    # output floats when the pin is 1, so the enable is active low.
    return TristateBuffer(cell.name, data[0], enable[0], output.name, not enable[1])


def _area(cell: _Group) -> float:
    try:
        return float(cell.attrs.get("area", ""))
    except ValueError:
        return float("inf")


@functools.lru_cache(maxsize=32)
def _cached_tristate_buffer(path_str: str, mtime_ns: int, size: int) -> TristateBuffer | None:
    del mtime_ns, size  # cache invalidation key only
    text = _read_liberty(Path(path_str))
    if text is None:
        return None
    found = [
        (buffer, _area(cell))
        for cell in _parse_cells(text)
        if (buffer := _as_buffer(cell)) is not None
    ]
    if not found:
        return None
    return min(found, key=lambda item: (item[1], item[0].cell))[0]


def find_tristate_buffer(liberty: Path) -> TristateBuffer | None:
    """The smallest non-inverting tristate-buffer cell of *liberty*, if any.

    A qualifying cell has one data input, one enable input and one output whose
    ``function`` is the data pin and whose ``three_state`` is the enable pin or
    its negation. Inverting cells, bus pins and other expressions do not qualify,
    so an unusual liberty gets the missing-cell failure, never a wrong polarity.
    """
    try:
        st = liberty.stat()
    except OSError:
        return None
    return _cached_tristate_buffer(str(liberty), st.st_mtime_ns, st.st_size)


def tristate_map_verilog(buffer: TristateBuffer) -> str:
    """The techmap that replaces ``$_TBUF_`` with *buffer*'s liberty cell."""
    enable = "enable_n" if buffer.active_low_enable else "E"
    lines = ["module \\$_TBUF_ (input A, input E, output Y);"]
    if buffer.active_low_enable:
        lines += [
            "  wire enable_n;",
            "  \\$_NOT_ booley_tristate_enable_inv (.A(E), .Y(enable_n));",
        ]
    lines += [
        f"  {buffer.cell} _TECHMAP_REPLACE_ "
        f"(.{buffer.data_pin}(A), .{buffer.enable_pin}({enable}), .{buffer.output_pin}(Y));",
        "endmodule",
        "",
    ]
    return "\n".join(lines)


def write_tristate_map(liberty: Path, work_dir: Path) -> TristateBuffer | None:
    """Find the liberty's tristate buffer and write its map into *work_dir*.

    A stale map from an earlier run is removed when no cell is found, so the
    script and the file never disagree.
    """
    buffer = find_tristate_buffer(liberty)
    path = work_dir / TRISTATE_MAP_NAME
    if buffer is None:
        path.unlink(missing_ok=True)
        return None
    path.write_text(tristate_map_verilog(buffer), encoding="utf-8", newline="\n")
    return buffer


def tristate_ports_filename(design_name: str) -> str:
    """Artifact listing the ports a missing tristate cell leaves unmapped."""
    return f"tristate_ports_{design_name}.txt"


def tristate_mapping_commands(
    buffer: TristateBuffer | None, design_name: str, work_dir: Path, quote: Callable[[Path], str]
) -> str:
    """The commands after ``dfflibmap``: map the buffers, or guard the ports.

    With no cell the script lists the ports the buffers reach (``%a`` follows
    aliases, which slang uses for ``assign y = bus``) and asserts none remain,
    so Yosys stops before ``stat`` and no unknown-area line is printed.
    """
    if buffer is not None:
        return f"techmap -map {quote(work_dir / TRISTATE_MAP_NAME)}"
    ports = quote(work_dir / tristate_ports_filename(design_name))
    return (
        f"tee -q -o {ports} select -list t:$_TBUF_ %co:+[Y] %a x:* %i; "
        "select -assert-none t:$_TBUF_"
    )


def unmapped_tristate_failure(
    ports_text: str | None, log_text: str | None, liberty: Path
) -> str | None:
    """The missing-cell failure, or ``None`` when no tristate was left unmapped."""
    ports = [
        line.strip().replace("/", ".")
        for line in (ports_text or "").splitlines()
        if _PORT_LINE_RE.fullmatch(line.strip())
    ]
    if not ports and _FAILURE_ASSERTION not in (log_text or ""):
        return None
    named = ", ".join(ports) if ports else "the design's tristate outputs"
    return (
        f"ERROR: no tristate-buffer cell that Booley recognizes in liberty {liberty.name}, "
        f"so the tristate driving {named} cannot be mapped; select a liberty with a "
        "tristate-buffer cell (an output pin with a `three_state` function that buffers "
        "one input), or drive these ports without high impedance"
    )
