"""``[jobs]`` Seat Cap parsing."""

import pytest


def test_malformed_seat_caps_are_config_errors_naming_the_key() -> None:
    from booley.config.jobs import SeatCapError, parse_seat_caps

    cases = {
        "zero": ({"jobs": {"seats": {"vivado": 0}}}, "[jobs.seats].vivado = 0"),
        "text": ({"jobs": {"seats": {"vivado": "two"}}}, "[jobs.seats].vivado = 'two'"),
        "bool": ({"jobs": {"seats": {"vivado": True}}}, "[jobs.seats].vivado = True"),
        "not-a-table": ({"jobs": {"seats": 2}}, "[jobs].seats"),
        "jobs-not-a-table": ({"jobs": "many"}, "[jobs] must be a table"),
        "unknown-jobs-key": ({"jobs": {"max_light": 2}}, "[jobs] has unknown key(s): max_light"),
        "open-source-tool": ({"jobs": {"seats": {"verilator": 1}}}, "[jobs.seats].verilator"),
        "negative": ({"jobs": {"seats": {"vivado": -1}}}, "[jobs.seats].vivado"),
        "fractional": ({"jobs": {"seats": {"vivado": 2.0}}}, "[jobs.seats].vivado"),
    }
    for name, (data, key) in cases.items():
        with pytest.raises(SeatCapError) as raised:
            parse_seat_caps(data)
        assert key in str(raised.value), name
    # An open-source tool's error lists the tools a Seat Cap applies to.
    with pytest.raises(SeatCapError, match="apply to: vivado"):
        parse_seat_caps({"jobs": {"seats": {"verilator": 1}}})


def test_absent_seat_caps_are_empty_and_required_seats_pair_each_tool_with_its_cap() -> None:
    from booley.config.jobs import SeatCapError, parse_seat_caps, required_seats, seat_cap_fix

    assert parse_seat_caps({}) == {}
    assert parse_seat_caps({"jobs": {}}) == {}
    data = {"jobs": {"seats": {"vivado": 3}}}
    assert required_seats(("vivado",), data) == (("vivado", 3),)
    # A Job that uses no licensed tool never reads [jobs.seats], so a bad seats table refuses nothing.
    assert required_seats((), {"jobs": {"seats": {"vivado": 0}}}) == ()
    # Unknown [jobs] keys and non-table [jobs] are still rejected for open-source Jobs.
    with pytest.raises(SeatCapError, match=r"\[jobs\] has unknown key\(s\): max_heavy"):
        required_seats((), {"jobs": {"max_heavy": 1}})
    with pytest.raises(SeatCapError, match=r"\[jobs\] must be a table"):
        required_seats((), {"jobs": "many"})
    with pytest.raises(SeatCapError) as raised:
        required_seats(("vivado",), {})
    assert seat_cap_fix("vivado") in str(raised.value)
    assert seat_cap_fix("vivado") == "[jobs.seats] vivado = <seats you own>"
