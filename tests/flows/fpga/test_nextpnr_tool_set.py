"""What the nextpnr tool set keeps of a build, without running its tools."""

import json
from pathlib import Path

import pytest

from booley.flows.base import SubprocessResult
from booley.flows.fpga.backends.nextpnr import outcome, structural
from booley.flows.fpga.backends.nextpnr.tool_set import NEXTPNR
from booley.flows.fpga.tool_set import FpgaBuild

_RECORDED = Path(__file__).resolve().parents[2] / "fixtures/nextpnr_structural/recorded.json"
_PRODUCER = {"version": 1, "run_id": "r", "source_revision": "s", "source_sha256": "h"}
_BELS = ("TRELLIS_COMB", "TRELLIS_FF", "DP16KD", "MULT18X18D")


def _finished_build(work_root: Path) -> FpgaBuild:
    """A build directory as a finished run of a design with one latch leaves it."""
    recorded = json.loads(_RECORDED.read_text(encoding="utf-8"))["clock-gate"]
    report = {"utilization": {bel: {"used": 1} for bel in _BELS}, "fmax": {}, "critical_paths": []}
    netlist = {"modules": {"top": {"attributes": {"top": "1"}, "netnames": {}, "cells": {}}}}
    files = dict.fromkeys((*outcome.OUTPUTS, *structural.OUTPUTS), "")
    files |= {outcome.REPORT: report, outcome.NETLIST: netlist, **recorded["files"]}
    for name, content in files.items():
        text = content if isinstance(content, str) else json.dumps(content)
        (work_root / name).write_bytes(text.encode())
    return FpgaBuild(
        work_dir=work_root,
        work_root=work_root,
        command=("sh", "build.sh"),
        fingerprint="key",
        rtl_frontend=recorded["frontend"],
    )


def test_a_stored_build_returns_its_structural_findings(tmp_path: Path) -> None:
    build = _finished_build(tmp_path)
    NEXTPNR.store(build, min_mtime=None, producer_evidence={**_PRODUCER, "recipe_sha256": "c"})

    stored = NEXTPNR.load_stored(build)

    assert stored is not None
    assert stored.structural_findings == NEXTPNR.read_findings(build, min_mtime=None)
    assert [finding.module for finding in stored.structural_findings or ()] == ["icg"]
    assert (stored.latches, stored.comb_loops, stored.multi_driven) == (1, 0, 0)
    assert stored.cached


def test_a_killed_run_leaves_no_output_of_the_last_build(tmp_path: Path) -> None:
    build = _finished_build(tmp_path)

    def killed(_command: list[str]) -> SubprocessResult:
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        NEXTPNR.run(build, killed)

    assert not list(tmp_path.iterdir())
    assert NEXTPNR.read_findings(build, min_mtime=None) is None
