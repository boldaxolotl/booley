"""Cases from ``test_core_repository_hygiene.py`` that exercise real OS behavior on a Windows host."""

from __future__ import annotations

from pathlib import Path

import pytest
from tests.conftest import symlink_or_skip
from tests.runtime.test_core_repository_hygiene import (
    _CORE_FILE_ID,
    _git,
    _inspect,
    _warns,
    _write,
    _write_core,
)

pytestmark = pytest.mark.usefixtures("isolated_git_attributes")


def _assert_state_repo_judges(root: Path, state_dir: Path) -> None:
    """The Booley Directory's own repo decides what its ``cores`` track."""
    _git(state_dir, "init", "-q")
    _git(state_dir, "add", "-A")
    assert not _warns(_inspect(root), _CORE_FILE_ID)

    # The vendored-data trap still fires inside the state zone: a fw image the
    # nested repo does NOT track would vanish from a fresh clone.
    _git(state_dir, "rm", "--cached", "-q", "cores/fw/boot.hex")
    warns = _warns(_inspect(root), _CORE_FILE_ID)
    assert len(warns) == 1
    assert "boot.hex" in warns[0].message and "untracked" in warns[0].message


def test_stealth_core_files_judged_against_state_repo(tmp_path):
    """ADR 0036: a stealth core's files are tracked by the Booley Directory's OWN
    repo — asking the host repo about them is guaranteed noise. Reach-through
    symlinks count as tracked for the content behind them (a clone ships the
    link, and the link's target is host-tracked upstream source)."""
    _git(tmp_path, "init", "-q")
    _write(tmp_path / "rtl" / "dut.sv", "module dut; endmodule\n")
    _git(tmp_path, "add", "-A")

    state_cores = tmp_path / ".booley" / "cores"
    _write(state_cores / "fw" / "boot.hex", "00\n")
    symlink_or_skip(state_cores / "rtl", "../../rtl", target_is_directory=True)
    _write_core(
        state_cores,
        """\
CAPI=2:
name: ::demo-booley:0
filesets:
  rtl: {files: [rtl/dut.sv: {file_type: systemVerilogSource}]}
  fw:
    files:
      - fw/boot.hex: {file_type: user, copyto: boot.hex}
targets:
  sim: {flow: sim, filesets: [rtl, fw]}
""",
    )
    _assert_state_repo_judges(tmp_path, tmp_path / ".booley")
