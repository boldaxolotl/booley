"""Synth Waiver list: parsed from ``[[synth_waivers]]`` only behind the ``synth-waivers`` flag."""

from __future__ import annotations

import tomllib
from typing import Any

import pytest
from tests.harness.doctor_run_support import write_project

from booley.harness.setup import readiness

ON = frozenset({"synth-waivers"})


def _entry(**overrides: Any) -> dict[str, Any]:
    entry: dict[str, Any] = {"module": "icg_wrap", "kind": "latch", "reason": "clock gate"}
    entry.update(overrides)
    return entry


@pytest.mark.parametrize(
    ("flag", "kind"),
    [("off", "latchy"), ("on", "latchy"), ("on", "latch")],
    ids=["off", "on", "on-valid"],
)
def test_doctor_reads_synth_waivers_only_with_the_flag(
    tmp_path, monkeypatch, feature_flags, flag, kind
):
    from booley.config.synth_waivers import SynthWaiver, SynthWaiverKind, parse_synth_waivers

    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    booley_dir = write_project(tmp_path)
    if flag == "on":
        feature_flags.enable(booley_dir, "synth-waivers")
    toml = booley_dir / "booley.toml"
    waivers = f'\n[[synth_waivers]]\nmodule = "icg"\nkind = "{kind}"\nreason = "why"\n'
    toml.write_bytes((toml.read_bytes().decode("utf-8") + waivers).encode())

    findings = readiness.load_project(tmp_path).report.findings

    unknown = [f for f in findings if f.check_id == "config.unknown-table"]
    failed = [f for f in findings if f.severity == "fail" and "synth_waivers" in f.message]
    data = tomllib.loads(toml.read_text("utf-8"))
    if flag == "off":
        assert parse_synth_waivers(data, frozenset()) == ()
        assert [(f.subject, f.severity) for f in unknown] == [("synth_waivers", "warn")]
        assert failed == []
    elif kind == "latch":
        assert (unknown, failed) == ([], [])
        assert parse_synth_waivers(data, ON) == (SynthWaiver("icg", SynthWaiverKind.LATCH, "why"),)
    else:
        assert unknown == []
        assert len(failed) == 1
        assert "[[synth_waivers]] entry 1" in failed[0].message
        assert "latchy" in failed[0].message


def test_synth_waivers_flag_off_reads_nothing():
    from booley.config.synth_waivers import parse_synth_waivers

    assert parse_synth_waivers({"synth_waivers": "garbage"}, frozenset()) == ()


def test_valid_synth_waivers_load_in_order():
    from booley.config.synth_waivers import SynthWaiver, SynthWaiverKind, parse_synth_waivers

    data = {
        "synth_waivers": [
            _entry(),
            _entry(module="ro", kind="comb_loop", reason="ring oscillator"),
            _entry(kind="comb_loop", reason="same module, other kind"),
        ]
    }

    assert parse_synth_waivers(data, ON) == (
        SynthWaiver("icg_wrap", SynthWaiverKind.LATCH, "clock gate"),
        SynthWaiver("ro", SynthWaiverKind.COMB_LOOP, "ring oscillator"),
        SynthWaiver("icg_wrap", SynthWaiverKind.COMB_LOOP, "same module, other kind"),
    )
    assert parse_synth_waivers({}, ON) == ()


@pytest.mark.parametrize(
    ("entries", "fragment"),
    [
        pytest.param(
            {"module": "m"}, r"\[\[synth_waivers\]\] must be a list, got dict", id="not-a-list"
        ),
        pytest.param(
            ["m"], r"\[\[synth_waivers\]\] entry 1 must be a mapping, got str", id="not-a-table"
        ),
        pytest.param(
            [_entry(), _entry(module="x", scope="s")],
            r"entry 2 \(module 'x', kind 'latch'\).*unknown.*scope",
            id="unknown-field",
        ),
        pytest.param(
            [{"module": "m", "kind": "latch"}],
            r"entry 1 \(module 'm', kind 'latch'\).*missing.*reason",
            id="missing-field",
        ),
        pytest.param(
            [{"kind": "latch", "reason": "r"}],
            r"entry 1: fields are exactly module, kind and reason \(missing 'module'\)",
            id="missing-module",
        ),
        pytest.param(
            [_entry(kind="multi_driven")],
            r"entry 1 \(module 'icg_wrap', kind 'multi_driven'\).*comb_loop.*latch",
            id="unknown-kind",
        ),
        pytest.param(
            [_entry(module="")], r"entry 1.*module must be a non-empty string", id="empty-module"
        ),
        pytest.param(
            [_entry(reason="  ")], r"entry 1.*reason must be a non-empty string", id="blank-reason"
        ),
        pytest.param(
            [_entry(module=1)],
            r"entry 1.*module must be a non-empty string",
            id="non-string-module",
        ),
        pytest.param(
            [_entry(), _entry(reason="again")],
            r"entry 2 repeats entry 1 \(module 'icg_wrap', kind 'latch'\)",
            id="duplicate",
        ),
    ],
)
def test_malformed_synth_waiver_is_an_error_naming_the_entry(entries, fragment):
    from booley.config.synth_waivers import SynthWaiverConfigError, parse_synth_waivers

    with pytest.raises(SynthWaiverConfigError, match=fragment):
        parse_synth_waivers({"synth_waivers": entries}, ON)


_EXPECTED_KEYS = [
    (flow, key)
    for flow in ("synth", "fpga")
    for key in ("expected_latches", "expected_comb_loops")
]


def _declare_expected_key(booley_dir, flow: str, key: str) -> None:
    """Set ``[flows.<flow>].<key> = 1``; the fixture project has no ``[flows.fpga]`` table."""
    toml = booley_dir / "booley.toml"
    text = toml.read_bytes().decode("utf-8")
    if flow == "synth":
        text = text.replace("[flows.synth]\n", f"[flows.synth]\n{key} = 1\n")
    else:
        text += f"\n[flows.fpga]\n{key} = 1\n"
    assert f"{key} = 1" in text
    toml.write_bytes(text.encode())


@pytest.mark.parametrize(("flow", "key"), _EXPECTED_KEYS)
def test_doctor_refuses_expected_keys_with_the_flag(
    tmp_path, monkeypatch, feature_flags, flow, key
):
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    booley_dir = write_project(tmp_path)
    _declare_expected_key(booley_dir, flow, key)
    feature_flags.enable(booley_dir, "synth-waivers")

    findings = readiness.load_project(tmp_path).report.findings

    failed = [f for f in findings if f.severity == "fail" and key in f.message]
    assert len(failed) == 1
    assert f"[flows.{flow}].{key}" in failed[0].message
    assert "[[synth_waivers]]" in failed[0].message


@pytest.mark.parametrize(("flow", "key"), _EXPECTED_KEYS)
def test_doctor_accepts_expected_keys_without_the_flag(tmp_path, monkeypatch, flow, key):
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    booley_dir = write_project(tmp_path)
    _declare_expected_key(booley_dir, flow, key)

    findings = readiness.load_project(tmp_path).report.findings

    assert [f for f in findings if f.severity == "fail" and key in f.message] == []
