"""Host Doctor chooses how inspection rebuilds the spec `booley init` would write."""

from __future__ import annotations

import functools
from pathlib import Path

import pytest

from booley.harness import init_cmd
from booley.runtime.runtime_context import RuntimeLocation
from tests.sandbox_venue_fake import place


def test_expected_sandbox_spec_rebuilds_through_init(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On the host the drift check rebuilds through init's own builder."""
    place(monkeypatch, RuntimeLocation.HOST)

    from booley.harness import host_doctor

    rebuild = host_doctor.expected_sandbox_spec(tmp_path)

    assert isinstance(rebuild, functools.partial)
    assert rebuild.func is init_cmd.current_interactive_spec
    assert rebuild.args == (tmp_path,)
