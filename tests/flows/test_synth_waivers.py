"""Synth Waiver files and the finding matcher (ADR 0106).

The modules under test are imported inside each test.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from tests.conftest import symlink_or_skip
from tests.harness.init_agent_support import credential_reads

if TYPE_CHECKING:
    from booley.flows.synth_waivers import SynthWaivers

_DIGEST = "sha256:" + "a" * 64
_OTHER = "sha256:" + "b" * 64
_HEADER = 'schema = "booley.synth-waivers/v1"\n'
_TARGET = "acme:ip:top:1.0#synth"


def _entry(**changes: str) -> str:
    """One RTL-file ``[[waiver]]`` table; each value is TOML, an empty one drops the key."""
    fields = {
        "kind": '"latch"',
        "module": '"cell"',
        "signals": '["q"]',
        "reason": '"clock gate"',
        "justification": '"glitch-free by construction"',
        "source_lines_sha256": f'"{_DIGEST}"',
        **changes,
    }
    return "[[waiver]]\n" + "".join(f"{key} = {value}\n" for key, value in fields.items() if value)


def _net_entry(net: str = "fb", kind: str = "comb_loop") -> str:
    return (
        f'[[waiver]]\nkind = "{kind}"\nnet = "{net}"\n'
        'reason = "ring oscillator"\njustification = "entropy source"\n'
    )


def _target_file(*entries: str) -> str:
    return _HEADER + f'target = "{_TARGET}"\n' + "".join(entries)


def _write(root: Path, name: str, text: str) -> Path:
    path = root / "waivers" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode())
    return path


def _load(root: Path) -> SynthWaivers:
    from booley.config.synth_waiver_inputs import SynthWaiverConfig
    from booley.flows.synth_waivers import load_synth_waivers

    return load_synth_waivers(
        SynthWaiverConfig("rtl_repository", "waivers"),
        rtl_repository=root,
        project_data_repository=root / "data",
    )


def _load_error(root: Path) -> str:
    from booley.flows.synth_waivers import SynthWaiverError

    with pytest.raises(SynthWaiverError) as caught:
        _load(root)
    return str(caught.value)


def test_flag_off_reads_no_waiver_file(tmp_path: Path) -> None:
    from booley.config.synth_waiver_inputs import parse_synth_waiver_config
    from booley.flows.synth_waivers import SynthWaiverError, load_synth_waivers

    broken = _write(tmp_path, "rtl/a.sv.toml", "not toml")
    data = {"synth_waivers": {"anchor": "rtl_repository", "directory": "waivers"}}

    def load(features: frozenset[str]) -> SynthWaivers:
        return load_synth_waivers(
            parse_synth_waiver_config(data, features),
            rtl_repository=tmp_path,
            project_data_repository=tmp_path,
        )

    with credential_reads(tmp_path / "waivers") as opened:
        assert load(frozenset()).waivers == ()
    assert opened == []
    refused = pytest.raises(SynthWaiverError, match=r"waivers/rtl/a\.sv\.toml")
    with credential_reads(tmp_path / "waivers") as opened, refused:
        load(frozenset({"synth-waivers"}))
    assert [Path(path) for path in opened] == [broken]


def test_missing_directory_holds_no_waivers(tmp_path: Path) -> None:
    assert _load(tmp_path).waivers == ()


def test_rtl_and_target_files_parse(tmp_path: Path) -> None:
    from booley.flows.synth_waivers import ModuleWaiver, TargetLoopWaiver

    _write(
        tmp_path,
        "rtl/cell.sv.toml",
        _HEADER
        + _entry()
        + _entry(kind='"comb_loop"', signals="[]")
        + _entry(kind='"multi_driven"', signals='["b", "a"]', target=f'"{_TARGET}"'),
    )
    _write(tmp_path, "_targets/fpga.toml", _target_file(_net_entry()))
    _write(tmp_path, "empty.sv.toml", _HEADER)
    _write(tmp_path, "notes.md", "not a waiver file")

    latch, loop, driven = (
        ModuleWaiver(
            waiver_file="rtl/cell.sv.toml",
            rtl_file="rtl/cell.sv",
            kind=kind,
            module="cell",
            signals=frozenset(signals),
            target=target,
            reason="clock gate",
            justification="glitch-free by construction",
            source_lines_sha256=_DIGEST,
        )
        for kind, signals, target in (
            ("latch", ["q"], None),
            ("comb_loop", [], None),
            ("multi_driven", ["a", "b"], _TARGET),
        )
    )
    net = TargetLoopWaiver(
        "_targets/fpga.toml", _TARGET, "fb", "ring oscillator", "entropy source"
    )
    assert _load(tmp_path).waivers == (net, latch, loop, driven)


_RTL = "rtl/cell.sv.toml"
_NETS = "_targets/fpga.toml"


@pytest.mark.parametrize(
    ("name", "text", "message"),
    [
        (_RTL, "not toml", "not valid TOML"),
        (_RTL, 'schema = "booley.synth-waivers/v0"\n', "schema must be"),
        (_RTL, _HEADER + "approver = 1\n", "unknown key: approver"),
        (_RTL, _HEADER + f'target = "{_TARGET}"\n', "unknown key: target"),
        (_RTL, _HEADER + "waiver = 1\n", "waiver must be an array of tables"),
        (_RTL, _HEADER + "waiver = [1]\n", "waiver 1: must be a table"),
        (_RTL, _HEADER + _entry(line="4"), "unknown field: line"),
        (_RTL, _HEADER + _entry(module=""), "missing field: module"),
        (_RTL, _HEADER + _entry(reason='""'), "reason must be a non-empty string"),
        (_RTL, _HEADER + _entry(target="3"), "target must be a non-empty string"),
        (_RTL, _HEADER + _entry(kind='"memory"'), "kind must be one of"),
        (_RTL, _HEADER + _entry(signals='"q"'), "signals must be an array"),
        (_RTL, _HEADER + _entry(signals='[""]'), "signals must be an array"),
        (_RTL, _HEADER + _entry(signals="[]"), "only a comb_loop may name no signal"),
        (_RTL, _HEADER + _entry(signals='["q", "q"]'), "signals repeat a name"),
        (_RTL, _HEADER + _entry(source_lines_sha256='"sha256:00"'), "lowercase hex"),
        (_RTL, _HEADER + _entry() + _entry(), "waiver 2: repeats an earlier entry"),
        (_NETS, _HEADER, "target must be a non-empty string"),
        (_NETS, _target_file(_net_entry(kind="latch")), "kind must be comb_loop"),
        (_NETS, _target_file(_net_entry(), _net_entry()), "waiver 2: repeats an earlier entry"),
    ],
)
def test_malformed_file_is_an_error_naming_it(
    tmp_path: Path, name: str, text: str, message: str
) -> None:
    _write(tmp_path, name, text)

    assert f"waivers/{name}: " in (error := _load_error(tmp_path))
    assert message in error


def test_every_problem_is_reported_and_one_target_has_one_file(tmp_path: Path) -> None:
    _write(tmp_path, _RTL, "not toml")
    _write(tmp_path, "_targets/a.toml", _target_file())
    _write(tmp_path, "_targets/b.toml", _target_file())

    error = _load_error(tmp_path)

    assert f"waivers/{_RTL}: not valid TOML" in error
    assert "waivers/_targets/b.toml: " in error
    assert "already declared by waivers/_targets/a.toml" in error


def test_a_signal_less_loop_is_identified_by_its_digest(tmp_path: Path) -> None:
    first = _entry(kind='"comb_loop"', signals="[]")
    second = _entry(kind='"comb_loop"', signals="[]", source_lines_sha256=f'"{_OTHER}"')
    _write(tmp_path, _RTL, _HEADER + first + second)

    assert len(_load(tmp_path).waivers) == 2


@pytest.mark.parametrize("unsafe", ["symlink", "subfolder", "unreadable", "directory"])
def test_unsafe_path_is_an_error_naming_it(tmp_path: Path, unsafe: str) -> None:
    path = _write(tmp_path, _RTL, _HEADER)
    name = f"waivers/{_RTL}"
    if unsafe == "symlink":
        real = path.rename(tmp_path / "elsewhere.toml")
        symlink_or_skip(path, real)
    elif unsafe == "subfolder":
        real = path.parent.rename(tmp_path / "elsewhere")
        symlink_or_skip(path.parent, real, target_is_directory=True)
        name = "waivers/rtl"
    elif unsafe == "unreadable":
        if sys.platform == "win32" or os.geteuid() == 0:
            pytest.skip("chmod(0) does not make a file unreadable here")
        path.chmod(0)
    else:
        path.unlink()
        path.parent.rmdir()
        path.parent.parent.rmdir()
        (tmp_path / "waivers").write_bytes(b"")
        name = "waivers"

    assert f"{name}: " in _load_error(tmp_path)


@pytest.mark.parametrize(
    ("entry", "finding"),
    [
        (_entry(), ("latch", "cell", ["q"], _DIGEST)),
        (
            _entry(kind='"comb_loop"', signals='["b", "a"]'),
            ("comb_loop", "cell", ["a", "b"], _DIGEST),
        ),
        (_entry(kind='"comb_loop"', signals="[]"), ("comb_loop", "cell", [], _DIGEST)),
    ],
)
def test_match_identity(tmp_path: Path, entry: str, finding: tuple) -> None:
    from booley.flows.synth_waivers import ModuleFinding, TargetLoopFinding

    _write(tmp_path, _RTL, _HEADER + entry)
    _write(tmp_path, _NETS, _target_file(_net_entry()))
    kind, module, signals, digest = finding
    same = ModuleFinding(kind, module, frozenset(signals), digest)
    other_module = ModuleFinding(kind, "other", frozenset(signals), digest)
    other_signals = ModuleFinding(kind, module, frozenset([*signals, "z"]), digest)
    net = TargetLoopFinding("fb")
    waivers = _load(tmp_path)

    result = waivers.match(
        [other_module, same, other_signals, net, TargetLoopFinding("other")],
        target=_TARGET,
        rtl_files={"rtl/cell.sv"},
    )

    target_loop, module_entry = waivers.waivers
    assert result.waived == {module_entry: (same,), target_loop: (net,)}
    assert result.unmatched == (other_module, other_signals, TargetLoopFinding("other"))
    assert result.stale == ()


def test_moved_lines_keep_their_waiver(tmp_path: Path) -> None:
    from booley.core.waiver_files import source_lines_sha256
    from booley.flows.synth_waivers import ModuleFinding

    source = b"module cell;\nalways @* if (en) q = d;\nendmodule\n"
    recorded = source_lines_sha256(source, 2, 2)
    moved = source_lines_sha256(b"\n" * 10 + source.replace(b"\n", b"\r\n"), 12, 12)
    assert recorded is not None
    assert moved is not None
    _write(tmp_path, _RTL, _HEADER + _entry(source_lines_sha256=f'"{recorded}"'))
    finding = ModuleFinding("latch", "cell", frozenset({"q"}), moved)

    result = _load(tmp_path).match([finding], target=_TARGET, rtl_files={"rtl/cell.sv"})

    assert result.unmatched == ()


def test_stale_entries_are_named_and_cost_only_themselves(tmp_path: Path) -> None:
    from booley.flows.synth_waivers import ModuleFinding

    _write(
        tmp_path,
        _RTL,
        _HEADER
        + _entry()
        + _entry(signals='["changed"]')
        + _entry(signals='["gone"]')
        + _entry(kind='"comb_loop"', signals="[]"),
    )
    _write(tmp_path, _NETS, _target_file(_net_entry()))
    current = ModuleFinding("latch", "cell", frozenset({"q"}), _DIGEST)
    changed = ModuleFinding("latch", "cell", frozenset({"changed"}), _OTHER)
    moved_loop = ModuleFinding("comb_loop", "cell", frozenset(), _OTHER)

    result = _load(tmp_path).match(
        [current, changed, moved_loop], target=_TARGET, rtl_files={"rtl/cell.sv"}
    )

    assert list(result.waived.values()) == [(current,)]
    assert result.unmatched == (changed, moved_loop)
    nets, changed_latch, gone, loop = (stale.message for stale in result.stale)
    assert nets == f"waivers/{_NETS}: comb_loop on net fb, Target {_TARGET}: finding absent"
    assert changed_latch == (
        f"waivers/{_RTL}: latch in module cell, signals changed: source lines changed"
    )
    assert gone == f"waivers/{_RTL}: latch in module cell, signals gone: finding absent"
    assert (
        loop == f"waivers/{_RTL}: comb_loop in module cell, source lines {_DIGEST}: finding absent"
    )
    assert [stale.waiver.waiver_file for stale in result.stale] == [_NETS, _RTL, _RTL, _RTL]


def test_entries_outside_the_run_are_not_stale(tmp_path: Path) -> None:
    from booley.flows.synth_waivers import ModuleFinding

    _write(tmp_path, "asic/cell.sv.toml", _HEADER + _entry())
    _write(tmp_path, "fpga/cell.sv.toml", _HEADER + _entry())
    _write(tmp_path, "asic/other.sv.toml", _HEADER + _entry(target='"other"'))
    _write(tmp_path, _NETS, _target_file(_net_entry()))
    finding = ModuleFinding("latch", "cell", frozenset({"q"}), _DIGEST)

    result = _load(tmp_path).match(
        [finding], target="sim", rtl_files={"asic/cell.sv", "asic/other.sv"}
    )

    assert [waiver.waiver_file for waiver in result.waived] == ["asic/cell.sv.toml"]
    assert result.unmatched == ()
    assert result.stale == ()
