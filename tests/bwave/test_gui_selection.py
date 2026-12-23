"""Selection helpers of the Waveform Viewer helper that need no Sandbox."""

import pytest


@pytest.mark.parametrize(
    ("name", "width", "expected"),
    [
        # Plain scalar: nothing to strip.
        ("tb.dut.clk", 1, ("tb.dut.clk", None, None, None)),
        # Vector: the range moves out of the name and into msb/lsb.
        ("tb.dut.state[3:0]", 4, ("tb.dut.state", 3, 0, None)),
        ("tb.dut.cnt[31:0]", 32, ("tb.dut.cnt", 31, 0, None)),
        # Descending/ascending both pass through as written.
        ("tb.dut.v[0:7]", 8, ("tb.dut.v", 0, 7, None)),
        # 1-bit single index: could be a bit-select OR an `mem[0]` identifier —
        # take the bit-select reading, keep the raw name as the fallback.
        ("tb.dut.mem[0]", 1, ("tb.dut.mem", 0, 0, "tb.dut.mem[0]")),
        # Wider than a bit: the bracket can only belong to the identifier.
        ("tb.dut.mem[0]", 8, ("tb.dut.mem[0]", None, None, None)),
        # Width unknown (older `bwave list` JSON): fall back to the ambiguous read.
        ("tb.dut.mem[2]", None, ("tb.dut.mem", 2, 2, "tb.dut.mem[2]")),
        # A bracket that is not a bit range is left alone.
        ("tb.dut.gen[i].q", 1, ("tb.dut.gen[i].q", None, None, None)),
        ("tb.dut.arr[a:b]", 1, ("tb.dut.arr[a:b]", None, None, None)),
    ],
)
def test_split_bit_range(name, width, expected):
    from booley.bwave import gui_selection

    sig = gui_selection._split_bit_range(name, width)

    assert sig.bwave_name == name  # the user-facing name is never rewritten
    assert (sig.instance_path, sig.msb, sig.lsb, sig.fallback) == expected


def test_a_display_suffix_without_a_glob_is_a_usage_error(capsys):
    from booley.bwave import gui_selection
    from booley.bwave.waveform_store import EXIT_USAGE

    with pytest.raises(SystemExit) as raised:
        gui_selection._parse_display_selector("%h", option="--signal")
    assert raised.value.code == EXIT_USAGE
    assert "non-empty signal glob" in capsys.readouterr().err


def test_a_nonpositive_signal_cap_is_a_usage_error(capsys):
    import argparse

    from booley.bwave import gui_selection
    from booley.bwave.waveform_store import EXIT_USAGE

    with pytest.raises(SystemExit) as raised:
        gui_selection.resolve_gui_selection_parts("t.vcd", argparse.Namespace(max_signals=0))
    assert raised.value.code == EXIT_USAGE
    assert "--max-signals must be greater than zero" in capsys.readouterr().err


def test_groups_over_the_cap_are_a_usage_error(monkeypatch, capsys):
    from booley.bwave import gui_selection
    from booley.bwave.waveform_store import EXIT_USAGE

    signals = [
        gui_selection._OpenSignal(f"tb.s{i}", f"tb.s{i}", None, None, None) for i in range(3)
    ]
    monkeypatch.setattr(gui_selection, "_resolve_signal_globs", lambda *_a, **_k: (signals, None))
    with pytest.raises(SystemExit) as raised:
        gui_selection._resolve_signal_groups("t.vcd", ["g=tb.*"], 2)
    assert raised.value.code == EXIT_USAGE
    assert "--group matches 3 unique signals (cap 2)" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("stdout", "expected"),
    [
        ('{"data": {"past_end": true}}', True),
        ('{"data": {"past_end": false}}', False),
        ("not json", False),
        ("[]", False),
    ],
)
def test_reports_past_end_reads_only_the_value_envelope(stdout, expected):
    from booley.bwave import gui_selection

    assert gui_selection._reports_past_end(stdout) is expected
