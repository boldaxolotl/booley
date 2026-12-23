"""Unit tests for the host-reachable helpers of `booley.bwave.native_query`."""

from __future__ import annotations

import pytest

from booley.bwave.native_query import exit_usage
from booley.bwave.waveform_store import EXIT_USAGE


def test_exit_usage_prints_the_message_and_exits_with_the_usage_code(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as raised:
        exit_usage("ERROR: no signal matches")
    assert raised.value.code == EXIT_USAGE
    assert capsys.readouterr().err == "ERROR: no signal matches\n"
