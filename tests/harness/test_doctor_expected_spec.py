"""Host Doctor chooses how inspection rebuilds the spec `booley init` would write."""

from __future__ import annotations

import functools
from pathlib import Path

from booley.harness import init_cmd


def test_expected_sandbox_spec_rebuilds_through_init(tmp_path: Path) -> None:
    """The drift check rebuilds through init's own builder."""
    from booley.harness import host_doctor

    rebuild = host_doctor.expected_sandbox_spec(tmp_path)

    assert isinstance(rebuild, functools.partial)
    assert rebuild.func is init_cmd.current_interactive_spec
    assert rebuild.args == (tmp_path,)
