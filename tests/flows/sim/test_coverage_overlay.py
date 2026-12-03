"""Behavioral tests for Simulation-owned FuseSoC coverage overlays."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from booley.flows.sim.coverage_overlay import coverage_overlay_vlnv, write_coverage_overlay
from booley.flows.sim.staged_input_ledger import StagedInputLedger, sweep_cancelled_run_inputs
from booley.fusesoc.constants import TRACE_OVERLAY_MARKER
from booley.fusesoc.fusesoc_registry import FuseSocError, discover_cores, read_core
from booley.runtime.pid import capture_process_identity
from booley.targets.catalog import TargetCatalog
from tests.fusesoc_test_support import CORE_TEXT as _CORE_TEXT
from tests.fusesoc_test_support import write_core as _write_core


class TestCoverageOverlay:
    _INSTRUMENTATION = (
        "--coverage-line",
        "--coverage-toggle",
        "--coverage-expr",
        "--coverage-user",
        "--coverage-per-instance",
    )

    def test_uses_distinct_vlnvs_for_coverage_build_variants(self):
        assert coverage_overlay_vlnv("::design:0", trace=False) == ("::design-booleycoverage:0")
        assert coverage_overlay_vlnv("::design:0", trace=True) == (
            "::design-booleytracecoverage:0"
        )

    @pytest.mark.parametrize("trace", [False, True])
    def test_writes_exact_instrumentation_without_touching_target(
        self, tmp_path: Path, trace: bool
    ):
        core = _CORE_TEXT.replace(
            "      tool: verilator\n",
            "      tool: verilator\n"
            "      verilator_options: [--timing, --coverage, --coverage-line,"
            " --dumpi-tree-json, '9', --no-dumpi-V3Global]\n",
        )
        base = _write_core(tmp_path / "ip", core)
        overlay = write_coverage_overlay(
            TargetCatalog.build(tmp_path).select("sim"),
            instrumentation=self._INSTRUMENTATION,
            trace=trace,
        )
        try:
            options = read_core(overlay.core_file)["targets"]["sim"]["flow_options"][
                "verilator_options"
            ]
            assert options[-5:] == list(self._INSTRUMENTATION)
            assert options.count("--coverage-line") == 1
            assert "--coverage" not in options
            assert ("--trace" in options) is trace
            assert "--timing" in options
            start = options.index("--dumpi-tree-json")
            assert options[start : start + 3] == ["--dumpi-tree-json", "9", "--no-dumpi-V3Global"]
            assert TRACE_OVERLAY_MARKER in overlay.core_file.name
            assert overlay.core_file not in discover_cores(tmp_path)
            assert read_core(base)["targets"]["sim"]["flow_options"]["verilator_options"] == [
                "--timing",
                "--coverage",
                "--coverage-line",
                "--dumpi-tree-json",
                "9",
                "--no-dumpi-V3Global",
            ]
        finally:
            overlay.cleanup()

    def test_rejects_non_verilator_sim_target(self, tmp_path: Path):
        core = _CORE_TEXT.replace("tool: verilator", "tool: icarus").replace(
            "default_tool: verilator", "default_tool: icarus"
        )
        _write_core(tmp_path / "ip", core)
        with pytest.raises(FuseSocError, match="only Verilator"):
            write_coverage_overlay(
                TargetCatalog.build(tmp_path).select("sim"),
                instrumentation=self._INSTRUMENTATION,
                trace=False,
            )

    def test_injects_packaged_bridge_for_declared_custom_main_hooks(self, tmp_path: Path):
        core = _CORE_TEXT.replace(
            "      tool: verilator\n",
            "      tool: verilator\n"
            "      booley:\n"
            "        coverage:\n"
            "          reset_included: false\n"
            "          custom_main_hooks: [start_hook, write_hook]\n",
        )
        _write_core(tmp_path / "ip", core)
        overlay = write_coverage_overlay(
            TargetCatalog.build(tmp_path).select("sim"),
            instrumentation=self._INSTRUMENTATION,
            trace=False,
        )
        try:
            document = read_core(overlay.core_file)
            fileset = document["filesets"]["booley_verilator_coverage_bridge"]
            declared = [next(iter(item)) for item in fileset["files"]]
            assert [Path(path).name for path in declared] == [
                "booley_coverage.h",
                "booley_coverage.cpp",
            ]
            assert "booley_verilator_coverage_bridge" in document["targets"]["sim"]["filesets"]
        finally:
            overlay.cleanup()

    def test_injects_packaged_bridge_for_non_custom_post_reset_window(self, tmp_path: Path):
        core = _CORE_TEXT.replace(
            "      tool: verilator\n",
            "      tool: verilator\n      booley: {coverage: {reset_included: false}}\n",
        )
        _write_core(tmp_path / "ip", core)
        overlay = write_coverage_overlay(
            TargetCatalog.build(tmp_path).select("sim"),
            instrumentation=self._INSTRUMENTATION,
            trace=False,
        )
        try:
            document = read_core(overlay.core_file)
            assert "booley_verilator_coverage_bridge" in document["filesets"]
        finally:
            overlay.cleanup()


def _needs_kill(test):
    test = pytest.mark.skipif(not hasattr(os, "fork"), reason="needs fork")(test)
    return pytest.mark.skipif(
        capture_process_identity(os.getpid()) is None, reason="needs a process identity"
    )(test)


def _records(project: Path) -> list[Path]:
    return list((project / ".booley/.runtime/staged-runtime-inputs").glob("*.json"))


def _overlay_files(project: Path) -> list[Path]:
    return sorted(path for path in project.rglob("*") if ".booleytrace" in path.name)


def _writer(tmp_path: Path):
    """Build a Project and return ``(core directory, write)`` for the coverage overlay."""
    (tmp_path / ".booley").mkdir(exist_ok=True)
    _write_core(tmp_path / "ip")
    handle = TargetCatalog.build(tmp_path).select("sim")
    return tmp_path / "ip", lambda: write_coverage_overlay(
        handle, instrumentation=("--coverage-line",), trace=False
    )


def _die_writing(write, trace: Path) -> None:
    """Run *write* in a forked worker that dies, like a SIGKILL, before it can clean up."""
    from tests.flows.sim.test_simulation_record_crash_matrix import _KILLED, _run_killed

    def worker() -> None:
        write()
        os._exit(_KILLED)

    _run_killed(worker, trace)


@_needs_kill
@pytest.mark.parametrize("modified", [False, True], ids=["unchanged", "modified"])
def test_killed_overlay_write_is_swept_or_named(tmp_path: Path, modified: bool) -> None:
    """A killed run's overlay files go; one the user changed stays and is named."""
    _core_dir, write = _writer(tmp_path)
    _die_writing(write, tmp_path / "trace.txt")
    (overlay,) = _overlay_files(tmp_path)
    assert len(_records(tmp_path)) == 1

    if modified:
        with overlay.open("ab") as stream:
            stream.write(b"# mine\n")
        with pytest.raises(FuseSocError, match="cancelled Booley run left") as caught:
            write()
        assert overlay.name in str(caught.value)
        assert "safe to delete" in str(caught.value)
        assert overlay.read_bytes().endswith(b"# mine\n")
        assert len(_records(tmp_path)) == 1
        assert _overlay_files(tmp_path) == [overlay]
        return
    sweep_cancelled_run_inputs(tmp_path / ".booley")
    assert _overlay_files(tmp_path) == []
    assert _records(tmp_path) == []


def test_occupied_overlay_path_is_kept_and_named(tmp_path: Path) -> None:
    """A file Booley did not write at an overlay path is never overwritten or deleted."""
    core_dir, write = _writer(tmp_path)
    occupied = core_dir / f"{next(core_dir.glob('*.core')).stem}.booleytrace.coverage.core"
    occupied.write_bytes(b"mine\n")

    with pytest.raises(FuseSocError, match="did not create") as caught:
        write()
    assert str(occupied) in str(caught.value)
    assert occupied.read_bytes() == b"mine\n"
    assert _overlay_files(tmp_path) == [occupied]
    assert _records(tmp_path) == []


def test_live_overlay_survives_a_sweep_and_a_second_writer(tmp_path: Path) -> None:
    core_dir, write = _writer(tmp_path)
    overlay = write()
    before = overlay.core_file.read_bytes()

    sweep_cancelled_run_inputs(tmp_path / ".booley")
    assert overlay.core_file.read_bytes() == before
    with pytest.raises(FuseSocError, match="did not create") as caught:
        write()
    assert str(core_dir) in str(caught.value)
    assert overlay.core_file.read_bytes() == before

    overlay.cleanup()
    assert _overlay_files(tmp_path) == []
    assert _records(tmp_path) == []

    overlay = write()
    replacement = core_dir / "user-file"
    replacement.write_bytes(b"mine\n")
    replacement.replace(overlay.core_file)  # a different inode at the overlay path
    overlay.cleanup()
    assert overlay.core_file.read_bytes() == b"mine\n"
    assert _records(tmp_path) == []


@pytest.mark.skipif(os.name != "posix", reason="needs POSIX directory modes")
def test_cleanup_keeps_the_record_of_a_file_it_could_not_remove(tmp_path: Path) -> None:
    if os.geteuid() == 0:
        pytest.skip("root ignores directory modes")
    core_dir, write = _writer(tmp_path)
    overlay = write()
    core_dir.chmod(0o500)
    try:
        overlay.cleanup()
        assert overlay.core_file.exists()
        assert len(_records(tmp_path)) == 1
    finally:
        core_dir.chmod(0o700)
    overlay.cleanup()
    assert not overlay.core_file.exists()
    assert _records(tmp_path) == []


@pytest.mark.parametrize("fail", [False, True])
def test_replacement_made_while_creating_is_never_deleted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fail: bool
) -> None:
    """A file swapped in at the path after the exclusive create is not Booley's to remove."""
    ledger = StagedInputLedger(tmp_path / ".booley", tmp_path)
    destination = tmp_path / "x.core"
    real_lstat = os.lstat
    swapped = False

    def lstat_after_swap(path: str | os.PathLike[str]) -> os.stat_result:
        # The swap comes just before the identity check, with no handle open (Windows
        # refuses to replace an open file).
        nonlocal swapped
        if not swapped and Path(path) == destination:
            swapped = True
            stranger = tmp_path / "stranger"
            stranger.write_bytes(b"mine\n")
            stranger.replace(destination)
        return real_lstat(path)

    def failing(self: StagedInputLedger, relative: Path, *rest: object) -> None:
        raise OSError("boom")

    monkeypatch.setattr("booley.flows.sim.staged_input_ledger.os.lstat", lstat_after_swap)
    if fail:
        monkeypatch.setattr(StagedInputLedger, "created", failing)
        with pytest.raises(OSError, match="boom"):
            ledger.create_file(Path("x.core"), b"content\n")
    else:
        ledger.create_file(Path("x.core"), b"content\n")
    ledger.remove_created()
    assert (tmp_path / "x.core").read_bytes() == b"mine\n"
