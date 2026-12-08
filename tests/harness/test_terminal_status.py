"""Tests for the shared status-line helpers (``booley.harness.terminal_status``)."""

from __future__ import annotations

import ast
import io
import os
import pathlib
import sys

import pytest

from booley.harness import booley as cli
from booley.harness import terminal_status as ts
from booley.presentation import colors

#: The glyph legend users read in docs/user/DOCTOR.md ("Read the result").
_DOCTOR_GLYPHS = {"pass": "✓", "warn": "!", "fail": "✗", "skip": "·", "note": "·", "waived": "~"}


@pytest.mark.parametrize("status", list(ts.LineStatus), ids=lambda status: status.value)
def test_status_line_has_one_glyph_in_a_fixed_column(status, monkeypatch):
    monkeypatch.setattr(colors, "COLORS_ENABLED", False)

    line = ts.status_line(status, "message text")

    assert line == f"  {line[2]}  message text"
    assert line[2] == _DOCTOR_GLYPHS.get(status.value, line[2])


def test_hint_sits_under_the_message_column(monkeypatch):
    monkeypatch.setattr(colors, "COLORS_ENABLED", False)

    row = ts.status_line(ts.LineStatus.FAIL, "broken")
    hint = ts.hint_line("repair it")

    assert hint == "     → repair it"
    assert hint.index("→") == row.index("broken")


def test_glyph_lines_survive_a_cp1252_stdout_after_utf8_setup(monkeypatch):
    """Windows consoles start as cp1252; the CLI's UTF-8 setup must carry the glyphs."""
    monkeypatch.setenv("PYTHONUTF8", "1")
    raw = io.BytesIO()
    monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(raw, encoding="cp1252"))
    monkeypatch.setattr(sys, "stderr", io.TextIOWrapper(io.BytesIO(), encoding="cp1252"))
    # The CLI sets up UTF-8 before it parses, so an argument it rejects is enough.
    monkeypatch.setattr(sys, "argv", ["booley", "--no-such-option"])

    with pytest.raises(SystemExit):
        cli.main()
    rows = [ts.status_line(status, "row") for status in ts.LineStatus]
    print(*rows, sep="\n")
    sys.stdout.flush()

    assert raw.getvalue().decode("utf-8").splitlines()[-len(rows) :] == rows


@pytest.mark.parametrize(
    ("tty", "columns", "expected_width"), [(True, 80, 80), (True, 140, 100), (False, 60, 100)]
)
def test_check_id_is_dimmed_and_ends_at_the_capped_terminal_width(
    tty, columns, expected_width, monkeypatch
):
    """Off a TTY a row ends at the fixed cap, so captured output never depends on the terminal."""
    # No public entry point sets colour support: it is probed once, at import.
    monkeypatch.setattr(colors, "COLORS_ENABLED", True)
    monkeypatch.setattr(sys, "stdout", io.StringIO())
    monkeypatch.setattr(sys.stdout, "isatty", lambda: tty)
    monkeypatch.setattr(
        "shutil.get_terminal_size", lambda _fallback: os.terminal_size((columns, 24))
    )

    line = ts.status_line(ts.LineStatus.WARN, "trace unavailable", check_id="sim.trace")

    assert line.endswith("  \033[2msim.trace\033[0m")
    assert len(colors.strip_ansi(line)) == expected_width


#: Status markers commands used to draw for themselves before the shared glyphs.
_RETIRED_MARKERS = ("[OK]", "[!!]", "[XX]", "[ii]")


def _string_literals(source: str):
    """Yield every string constant (f-string pieces included) in *source*."""
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            yield node.value


def test_no_command_keeps_its_own_status_markers():
    root = pathlib.Path(colors.__file__).resolve().parents[1]
    offenders = []
    for path in sorted(root.rglob("*.py")):
        for text in _string_literals(path.read_text(encoding="utf-8")):
            own_marker = (
                any(marker in text for marker in _RETIRED_MARKERS)
                or text == "[--]"
                or text.startswith(("[--] ", "=== "))
            )
            if own_marker:
                offenders.append(f"{path.relative_to(root)}: {text[:40]!r}")
    assert offenders == []
