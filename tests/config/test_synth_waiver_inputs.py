"""The ``[synth_waivers]`` table and its Feature Flag (ADR 0106).

The module under test is imported inside each test.
"""

from __future__ import annotations

import pytest

_ON = frozenset({"synth-waivers"})


def _table(**keys: object) -> dict[str, object]:
    return {"synth_waivers": keys}


@pytest.mark.parametrize(
    "config", [_table(anchor="rtl_repository", directory="waivers"), _table(anchor="elsewhere")]
)
def test_flag_off_does_not_recognize_the_table(config: dict[str, object]) -> None:
    from booley.config.synth_waiver_inputs import parse_synth_waiver_config

    assert parse_synth_waiver_config(config, frozenset()) is None


def test_flag_on_parses_a_valid_table() -> None:
    from booley.config.synth_waiver_inputs import SynthWaiverConfig, parse_synth_waiver_config

    assert parse_synth_waiver_config({}, _ON) is None
    config = _table(anchor="project_data_repository", directory="synth-waivers")
    assert parse_synth_waiver_config(config, _ON) == SynthWaiverConfig(
        "project_data_repository", "synth-waivers"
    )


@pytest.mark.parametrize(
    ("config", "message"),
    [
        ({"synth_waivers": []}, "requires anchor and directory"),
        (_table(anchor="rtl_repository"), "requires anchor and directory"),
        (
            _table(anchor="rtl_repository", directory="waivers", extra=True),
            "requires anchor and directory",
        ),
        (_table(anchor="elsewhere", directory="waivers"), "anchor is invalid"),
        (_table(anchor="rtl_repository", directory="../waivers"), "safe relative POSIX path"),
        (_table(anchor="rtl_repository", directory="."), "safe relative POSIX path"),
    ],
)
def test_flag_on_rejects_tables_like_coverage_waivers(
    config: dict[str, object], message: str
) -> None:
    from booley.config.synth_waiver_inputs import parse_synth_waiver_config

    with pytest.raises(ValueError, match=f"^synth_waivers .*{message}"):
        parse_synth_waiver_config(config, _ON)
