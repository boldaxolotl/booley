"""Unit tests for the typed Python side of the B-Wave JSON contract."""

from __future__ import annotations

import json

import pytest

from booley.bwave.contract import decode_list_metadata, decode_trace_info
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
        decode_trace_info(_listing(signal_count=3))
    with pytest.raises(BoundaryError, match="time_unit must be a string or null"):
        decode_trace_info(_listing(time_unit=5))
    with pytest.raises(BoundaryError, match="signals must be a list"):
        decode_trace_info(_listing(signals={}))
    with pytest.raises(BoundaryError, match="name must be a string"):
        decode_trace_info(_listing(signals=[{"name": 1, "width": 1}]))
