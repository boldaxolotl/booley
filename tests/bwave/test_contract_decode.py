"""Unit tests for the typed Python side of the B-Wave JSON envelope."""

from __future__ import annotations

import json

import pytest

from booley.bwave.waveform_store import decode_list_metadata, decode_trace_info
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


def test_list_metadata_display_scope_falls_back_to_roots_then_a_placeholder() -> None:
    def decode(prefix: str, roots: list[str]):
        return decode_list_metadata(
            json.dumps(
                {
                    "data": {
                        "scope_prefix": prefix,
                        "root_scopes": roots,
                        "signal_count": 1,
                        "total_ticks": 1,
                    }
                }
            )
        )

    assert decode("", ["tb", "u"]).display_scope == "tb, u"
    assert decode("", []).display_scope == "<top-level signals>"
    assert decode("", ["tb"]).contains_scope(" ") is False
    assert decode("tb.uart", []).contains_scope("tb.") is True


@pytest.mark.parametrize(
    ("data", "message"),
    [
        (
            {"root_scopes": [], "signal_count": 1, "total_ticks": 1},
            "scope_prefix must be a string",
        ),
        (
            {"scope_prefix": "", "root_scopes": "tb", "signal_count": 1, "total_ticks": 1},
            "root_scopes must be a string list",
        ),
        (
            {"scope_prefix": "", "root_scopes": [], "signal_count": -1, "total_ticks": 1},
            "signal_count must be non-negative",
        ),
    ],
)
def test_list_metadata_decoder_rejects_malformed_fields(data: dict, message: str) -> None:
    with pytest.raises(BoundaryError, match=message):
        decode_list_metadata(json.dumps({"data": data}))
