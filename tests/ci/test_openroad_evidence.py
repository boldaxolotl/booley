"""OpenROAD diagnostics survive early failure without changing its status."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
from tests.subprocess_budget import run_bounded_child

_ROOT = Path(__file__).parents[2]


_FAKE_PYTHON = r"""#!/usr/bin/env bash
work="$2"
# The probe's closing report check takes only the work dir; the fake OpenROAD
# writes no timing reports, so there is nothing to check.
if (( $# == 2 )); then
  exit 0
fi
mkdir -p "$work/abc-control" "$work/collision-preserve" "$work/collision-attribute" "$work/comb-loop" "$work/tristate"
mkdir -p "$work/repair-off/reports" "$work/repair-on/reports"
for path in synth.ys synth-undriven.ys abc-control/synth.ys collision-preserve/synth.ys collision-attribute/synth.ys comb-loop/synth.ys tristate/synth.ys run_openroad-repair-off.tcl run_openroad-repair-on.tcl repair-off/run_openroad.tcl repair-on/run_openroad.tcl; do
  echo generated > "$work/$path"
done
"""
_FAKE_YOSYS = r"""#!/usr/bin/env bash
work="$(dirname "$3")"
case "$work" in
  */abc-control)
    echo 'ABC: Warning: Detected 2 multi-output cells (for example, "FA_X1").' > "$work/log_abc_dut.txt"
    ;;
  */collision-preserve)
    echo 'Found and reported 0 problems.' > "$work/check_collision_preserve.txt"
    printf 'module BUF_X1\nassign Z = A;\n' > "$work/synth_collision_preserve.v"
    ;;
  */collision-attribute)
    echo 'Assertion failed'
    exit 1
    ;;
  */comb-loop)
    printf 'Warning: found logic loop in module dut:\nFound and reported 1 problems.\n' > "$work/premap_check_dut.txt"
    echo 'Found and reported 0 problems.' > "$work/check_dut.txt"
    ;;
  */tristate)
    echo 'Found and reported 0 problems.' > "$work/check_dut.txt"
    echo 'Found and reported 0 problems.' > "$work/premap_check_dut.txt"
    echo 'TBUF_X1 1' > "$work/stat_dut.txt"
    echo 'module dut; endmodule' > "$work/synth_dut.v"
    ;;
  *)
    echo healthy > "$work/log_abc_dut.txt"
    echo 'Found and reported 0 problems.' > "$work/premap_check_dut.txt"
    if [[ "$PROBE_FAILURE" == synthesis ]]; then
      echo 'primary synthesis diagnostic' > "$work/check_dut.txt"
    elif [[ "$3" == *synth-undriven.ys ]]; then
      echo 'Warning: Wire dut.\intentional_undriven is used but has no driver.' > "$work/check_dut.txt"
    else
      echo 'Found and reported 0 problems.' > "$work/check_dut.txt"
    fi
    ;;
esac
"""
_FAKE_OPENROAD = r"""#!/usr/bin/env bash
if [[ "$1" == -gui ]]; then
  if [[ "$PROBE_FAILURE" == gui ]]; then
    echo 'probe failed with diagnostics'
    exit 17
  fi
  echo 'GUI runtime loaded'
  exit 0
fi
echo 'placement diagnostic' > reports/placement.txt
echo 'placed netlist' > openroad_dut.v
if [[ "$PROBE_FAILURE" == placement ]]; then
  echo 'placement failed'
  exit 19
fi
printf 'BOOLEY_STAGE: global_placement\nBOOLEY_STAGE: detailed_placement\nBOOLEY_STAGE: repair_timing\nDesign area 1 um^2\n[INFO RSZ-0026] Removed 1 buffers.\n'
if [[ "$PROBE_FAILURE" == missing-export ]]; then
  rm -f ../check_dut_driven.txt ../check_dut_undriven.txt
fi
"""


def _run_staged_probe(
    tmp_path: Path, failure: str, blocked_export: bool
) -> tuple[subprocess.CompletedProcess[str], Path]:
    pdk = tmp_path / "pdk"
    for filename in (
        "cell/lib/NangateOpenCellLibrary_typical_ccs.lib",
        "nangate45/Nangate45_tech.lef",
        "nangate45/Nangate45_stdcell.lef",
        "nangate45/Nangate45.rc",
    ):
        path = pdk / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    binaries = tmp_path / "bin"
    binaries.mkdir()
    for name, script in (
        ("python", _FAKE_PYTHON),
        ("yosys", _FAKE_YOSYS),
        ("openroad", _FAKE_OPENROAD),
    ):
        command = binaries / name
        command.write_text(script)
        command.chmod(0o755)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    evidence = tmp_path / "evidence"
    if blocked_export:
        evidence.touch()
    result = run_bounded_child(
        [
            "bash",
            str(_ROOT / ".github/scripts/verify_openroad_runtime.sh"),
            str(pdk),
            str(evidence),
        ],
        env={
            **os.environ,
            "PATH": f"{binaries}:{os.environ['PATH']}",
            "TMPDIR": str(scratch),
            "PROBE_FAILURE": failure,
        },
        check=False,
    )
    assert not list(scratch.iterdir())
    return result, evidence


_EVIDENCE = {
    "gui": {"openroad-gui.log": "probe failed with diagnostics\n"},
    "synthesis": {"check_dut.txt": "primary synthesis diagnostic\n"},
    "placement": {
        "repair-off/reports/placement.txt": "placement diagnostic\n",
        "repair-off/openroad_dut.v": "placed netlist\n",
    },
    # A successful probe: these files exist, whatever they hold.
    "none": dict.fromkeys(
        ("check_dut_driven.txt", "check_dut_undriven.txt", "premap_check_dut.txt")
    )
    | dict.fromkeys(
        (
            "comb-loop/premap_check_dut.txt",
            "tristate/yosys.log",
            "tristate/stat_dut.txt",
            "repair-on/reports/placement.txt",
        )
    ),
}
_UNRETAINED = "Could not retain all OpenROAD runtime evidence"


@pytest.mark.skipif(os.name == "nt", reason="POSIX shell runtime probe")
@pytest.mark.parametrize(
    ("failure", "blocked_export", "returncode", "message"),
    [
        ("gui", False, 17, ""),
        ("gui", True, 17, _UNRETAINED),
        ("synthesis", False, 1, ""),
        ("placement", False, 19, ""),
        ("none", False, 0, ""),
        ("none", True, 1, ""),
        ("missing-export", False, 1, _UNRETAINED),
    ],
)
def test_openroad_probe_exit_and_evidence(
    tmp_path: Path, failure: str, blocked_export: bool, returncode: int, message: str
) -> None:
    result, evidence = _run_staged_probe(tmp_path, failure, blocked_export)

    assert result.returncode == returncode, result.stdout + result.stderr
    assert message in result.stderr
    if not blocked_export:
        for name, text in _EVIDENCE.get(failure, {}).items():
            assert (evidence / name).is_file(), name
            assert text is None or (evidence / name).read_text() == text, name
