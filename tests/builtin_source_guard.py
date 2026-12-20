"""Guard: endpoint discovery reads no built-in Booley source."""

from __future__ import annotations

import ast
import sys
from pathlib import Path
from typing import Any

import pytest

import booley


def forbid_builtin_source_parsing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail when a Booley module parses a file of the installed ``booley`` package."""
    package = Path(booley.__file__).resolve().parent
    parse = ast.parse

    def guarded(source: Any, filename: Any = "<unknown>", *args: Any, **kwargs: Any) -> Any:
        # pytest, inspect and pydantic parse Booley source for their own purposes.
        caller = str(sys._getframe(1).f_globals.get("__name__", ""))
        if caller.startswith("booley.") and Path(filename).resolve().is_relative_to(package):
            raise AssertionError(filename)
        return parse(source, filename, *args, **kwargs)

    monkeypatch.setattr(ast, "parse", guarded)
