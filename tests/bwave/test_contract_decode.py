"""Unit tests for the typed Python side of the B-Wave JSON envelope."""

from __future__ import annotations

import json

import pytest

from booley.bwave.native_query import exit_usage
from booley.bwave.waveform_store import EXIT_USAGE, decode_list_metadata, decode_trace_info
from booley.core.boundary import BoundaryError


def test_list_metadata_decoder_validates_and_matches_the_expected_scope() -> None:
    metadata = decode_list_metadata(
        json.dumps(
            {
                "data": {
                    "scope_prefix": "tb.uart",
                    "root_scopes": ["tb"],
                    "signal_count": 42,
                    "total_ticks": 900,
                }
            }
        )
    )

    assert metadata.display_scope == "tb.uart"
    assert metadata.contains_scope("tb") is True
    assert metadata.contains_scope("other") is False


def test_list_metadata_decoder_rejects_boolean_counts() -> None:
    with pytest.raises(BoundaryError, match="signal_count must be an integer"):
        decode_list_metadata(
            json.dumps(
                {
                    "data": {
                        "scope_prefix": "tb",
                        "root_scopes": ["tb"],
                        "signal_count": True,
                        "total_ticks": 4,
                    }
                }
            )
        )


def _listing(**data: object) -> str:
    base = {"scope_prefix": "", "root_scopes": ["tb"], "signal_count": 1, "total_ticks": 4}
    signals = [{"name": "tb.clk", "width": 1, "var_type": "wire"}]
    return json.dumps({"data": {**base, "signals": signals, **data}})


def test_trace_info_decoder_names_signals_in_full_and_refuses_a_cut_listing() -> None:
    info = decode_trace_info(_listing(time_unit=None))
    assert (info.time_unit, info.total_ticks, info.widths) == (None, 4, {"tb.clk": 1})

    with pytest.raises(BoundaryError, match="holds 1 of 3 signals"):
        decode_trace_info(_listing(time_unit=None, signal_count=3))
    with pytest.raises(BoundaryError, match="update the engine"):
        decode_trace_info(_listing())


def test_exit_usage_prints_the_message_and_exits_with_the_usage_code(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as raised:
        exit_usage("ERROR: no signal matches")
    assert raised.value.code == EXIT_USAGE
    assert capsys.readouterr().err == "ERROR: no signal matches\n"
