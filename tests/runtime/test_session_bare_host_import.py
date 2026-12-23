"""The bare-host CI runners import the session package without the project's dependencies."""

from __future__ import annotations

import sys

from tests.subprocess_budget import run_bounded_child


def test_session_package_imports_without_fusesoc_or_yaml() -> None:
    script = (
        "import sys\n"
        "sys.modules['yaml'] = None\n"
        "sys.modules['fusesoc'] = None\n"
        "import booley.runtime.session\n"
    )
    run = run_bounded_child([sys.executable, "-c", script])
    assert run.returncode == 0, run.stderr
