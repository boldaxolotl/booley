"""A small screen model that replays the bytes a live terminal region emits."""

from __future__ import annotations

import re
import unicodedata

_TOKEN = re.compile(r"\x1b\[([\d;]*)([A-Za-z])|(.)", re.DOTALL)
_SECOND_CELL = "\0"  # the cell a wide character covers beside its own


class TerminalScreen:
    """Rows of a rewrapping terminal such as xterm.js, scrollback included.

    An unsupported control raises, so new output cannot pass unmodelled.
    """

    def __init__(self, width: int = 120, height: int = 24) -> None:
        self.width, self.height = width, height
        self.rows, self.wrapped = [""], [False]  # wrapped: continues the row above
        self.y = self.x = 0

    def feed(self, text: str) -> TerminalScreen:
        for count, control, char in _TOKEN.findall(text):
            if control:
                self._control(control, 1 if control == "m" else int(count or 1))
            elif char == "\n":
                self._down(wrapped=False)
            elif char == "\r":
                self.x = 0
            else:
                assert char.isprintable(), f"unmodelled control {char!r}"
                wide = unicodedata.east_asian_width(char) in {"W", "F"}
                cells = char + _SECOND_CELL if wide else char
                if self.x + len(cells) > self.width:
                    self._down(wrapped=True)
                row = self.rows[self.y].ljust(self.x)
                self.rows[self.y] = row[: self.x] + cells + row[self.x + len(cells) :]
                self.x += len(cells)
        return self

    def _down(self, *, wrapped: bool) -> None:
        self.y, self.x = self.y + 1, 0
        if self.y == len(self.rows):
            self.rows.append("")
            self.wrapped.append(False)
        self.wrapped[self.y] = wrapped

    def _control(self, control: str, count: int) -> None:
        column = min(self.x, self.width - 1)  # a full row leaves the cursor on its last cell
        if control == "A":
            self.y = max(self.y - count, len(self.rows) - self.height, 0)
        elif control == "C":
            self.x = min(column + count, self.width - 1)
        elif control in "JK":
            self.rows[self.y] = self.rows[self.y][:column]
            if control == "J":
                del self.rows[self.y + 1 :], self.wrapped[self.y + 1 :]
        else:
            assert control == "m", f"unmodelled control {control!r}"

    def resize(self, width: int, height: int) -> None:
        """Rewrap every line, as xterm.js does; the cursor rests on the empty last line."""
        lines = self.lines()
        self.__init__(width, height)
        self.feed("".join(line + "\n" for line in lines))

    def lines(self) -> list[str]:
        """The text on screen, wrapped rows joined, without trailing blanks."""
        lines: list[str] = []
        for row, wrapped in zip(self.rows, self.wrapped, strict=True):
            if wrapped:
                lines[-1] += row
            else:
                lines.append(row)
        while lines and not lines[-1].strip():
            lines.pop()
        return [line.replace(_SECOND_CELL, "").rstrip() for line in lines]
