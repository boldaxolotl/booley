"""FuseSoC loads simplesat under Python 3.15's ``re.Scanner`` rule (#7146)."""

from __future__ import annotations

import sys

import pytest

from booley.fusesoc.launcher import LAUNCHER
from tests.subprocess_budget import run_bounded_child

# Python 3.15's re.Scanner raises this for a lexicon phrase with a capturing
# group. The child enforces it on every interpreter, so the test fails on older
# Pythons too when simplesat loads unedited.
_PY315_SCANNER = """
import re

class _Py315Scanner(re.Scanner):
    def __init__(self, lexicon, flags=0):
        if any(re.compile(phrase).groups for phrase, _ in lexicon):
            raise ValueError("Cannot use capturing groups in re.Scanner")
        super().__init__(lexicon, flags)

re.Scanner = _Py315Scanner
"""

_PACKAGE_IMPORT = "import booley.fusesoc.target_inspection"
_LAUNCHER_RUN = f"""
import runpy, sys
sys.argv = [{str(LAUNCHER)!r}, "--version"]
runpy.run_path({str(LAUNCHER)!r}, run_name="__main__")
"""


@pytest.mark.parametrize("entry", [_PACKAGE_IMPORT, _LAUNCHER_RUN], ids=["package", "launcher"])
def test_fusesoc_entry_points_load_simplesat_under_the_py315_scanner_rule(entry: str) -> None:
    # A fresh interpreter: no earlier import of simplesat in the session hides the bug.
    result = run_bounded_child([sys.executable, "-P", "-c", _PY315_SCANNER + entry])

    assert result.returncode == 0, result.stderr
