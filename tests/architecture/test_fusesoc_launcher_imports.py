"""The FuseSoC launcher runs where ``booley`` cannot be imported (ADR 0099)."""

from __future__ import annotations

import ast
import sys
from pathlib import Path

_LAUNCHER = Path(__file__).parents[2] / "src/booley/fusesoc/launcher.py"


def test_launcher_imports_only_fusesoc_and_the_standard_library() -> None:
    imports = [
        n
        for n in ast.walk(ast.parse(_LAUNCHER.read_bytes()))
        if isinstance(n, ast.Import | ast.ImportFrom)
    ]
    names = [a.name for n in imports if isinstance(n, ast.Import) for a in n.names]
    names += ["." * n.level + (n.module or "") for n in imports if isinstance(n, ast.ImportFrom)]
    stray = [n for n in names if n.split(".")[0] not in {"fusesoc", *sys.stdlib_module_names}]
    assert stray == [], (
        "the launcher runs where booley cannot be imported (a Measured Commit's environment, "
        "a checkout-run preflight): import only fusesoc and the standard library (ADR 0099)"
    )
