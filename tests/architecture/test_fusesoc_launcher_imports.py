"""The FuseSoC launcher runs where ``booley`` cannot be imported (ADR 0099)."""

from __future__ import annotations

import ast
import sys
from pathlib import Path

import pytest

_FUSESOC_PACKAGE = Path(__file__).parents[2] / "src/booley/fusesoc"


# The launcher loads simplesat_compat.py by path, so it has the same constraint (#7146).
@pytest.mark.parametrize("module", ["launcher.py", "simplesat_compat.py"])
def test_launcher_imports_only_fusesoc_and_the_standard_library(module: str) -> None:
    source = (_FUSESOC_PACKAGE / module).read_bytes()
    nodes = list(ast.walk(ast.parse(source)))
    names = [a.name for n in nodes if isinstance(n, ast.Import) for a in n.names]
    names += ["." * n.level + (n.module or "") for n in nodes if isinstance(n, ast.ImportFrom)]
    stray = [n for n in names if n.split(".")[0] not in {"fusesoc", *sys.stdlib_module_names}]
    assert stray == [], "the launcher may import only fusesoc and the standard library (ADR 0099)"
