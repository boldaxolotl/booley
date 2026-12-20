"""Reading booley.toml: the one parser and its error.

A leaf module, so both ``config_paths`` and ``booley_layout`` (which
``config_paths`` imports) can use it without an import cycle.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path
from typing import Any


class BooleyTomlError(ValueError):
    """A ``booley.toml`` read or validation failure.

    ``path`` names the file when the reader knows which one it read; ``line`` is
    the parser's line when it reported one.
    """

    def __init__(self, message: str, *, path: Path | None = None, line: int | None = None) -> None:
        super().__init__(message)
        self.path = path
        self.line = line


_LOCATION_SUFFIX = re.compile(r"\(at line (\d+), column \d+\)$")


def toml_error_line(exc: tomllib.TOMLDecodeError) -> int | None:
    lineno: int | None = getattr(exc, "lineno", None)
    if lineno is not None:
        return lineno
    match = _LOCATION_SUFFIX.search(str(exc))
    return int(match.group(1)) if match else None


def read_booley_toml(path: Path) -> dict[str, Any] | None:
    """The parsed booley.toml (or legacy pipeline.toml) at *path*; ``None`` when not a file.

    An unreadable file raises its ``OSError``; a document that is not UTF-8 TOML
    raises ``BooleyTomlError`` carrying *path* and the parser's line.
    """
    if not path.is_file():
        return None
    try:
        with path.open("rb") as stream:
            return tomllib.load(stream)
    except ValueError as exc:  # TOMLDecodeError, UnicodeDecodeError, an oversized integer
        line = toml_error_line(exc) if isinstance(exc, tomllib.TOMLDecodeError) else None
        raise BooleyTomlError(str(exc), path=path, line=line) from exc
