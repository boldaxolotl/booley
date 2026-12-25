"""A small screen model that replays the bytes a live terminal region emits."""

from __future__ import annotations

import re

_TOKEN = re.compile(r"\x1b\[(\d*)([A-Za-z])|(.)", re.DOTALL)


class TerminalScreen:
    """Rows of a rewrapping terminal such as xterm.js, scrollback included.

    An unsupported control raises, so new output cannot pass unmodelled.
    """

    def __init__(self, width=120, height=24):
        self.width, self.height = width, height
        self.rows, self.wrapped = [""], [False]  # wrapped: continues the row above
        self.y = self.x = 0

    def feed(self, text):
        for count, control, char in _TOKEN.findall(text):
            if control:
                self._control(control, int(count or 1))
            elif char == "\n":
                self._down(wrapped=False)
            elif char == "\r":
                self.x = 0
            else:
                assert char.isprintable(), f"unmodelled control {char!r}"
                if self.x == self.width:
                    self._down(wrapped=True)
                row = self.rows[self.y].ljust(self.x)
                self.rows[self.y] = row[: self.x] + char + row[self.x + 1 :]
                self.x += 1
        return self

    def _down(self, *, wrapped):
        self.y, self.x = self.y + 1, 0
        if self.y == len(self.rows):
            self.rows.append("")
            self.wrapped.append(False)
        self.wrapped[self.y] = wrapped

    def _control(self, control, count):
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

    def resize(self, width, height):
        """Rewrap every line, as xterm.js does; the cursor rests on the empty last line."""
        lines = self.lines()
        self.__init__(width, height)
        self.feed("".join(line + "\n" for line in lines))

    def lines(self):
        """The text on screen, wrapped rows joined, without trailing blanks."""
        lines = []
        for row, wrapped in zip(self.rows, self.wrapped, strict=True):
            if wrapped:
                lines[-1] += row
            else:
                lines.append(row)
        while lines and not lines[-1].strip():
            lines.pop()
        return [line.rstrip() for line in lines]
