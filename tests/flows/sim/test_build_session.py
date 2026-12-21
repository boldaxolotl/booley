"""Filesystem lease behavior across Simulation subprocess ownership."""

from __future__ import annotations

import hashlib
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from booley.core.file_lock import LockContentionError, acquire_file_lock
from booley.flows.run_log import RUN_LOG_NAME
from booley.flows.sim import build_session, selftest_overlay
from booley.flows.sim.build_session import (
    SimulationBuildSession,
    SimulationBuildSlotError,
    TargetCompileSurface,
    project_compile_surface,
    resolve_target_compile_surface,
    simulation_build_slot,
    snapshot_build_inputs,
)
from booley.targets.catalog import TargetCatalog
from booley.targets.domain import TargetHandle
from tests.flows.sim.leased_session import UNKEYED_KEY, pinned_generation
from tests.flows.sim.test_build_reuse import _handle
from tests.flows.sim.test_coverage_invocation import project
from tests.time_budget import hang_guard_s, scaled


def test_resolved_compile_surface_is_target_scoped_and_snapshot_is_walk_free(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project(tmp_path)
    header = tmp_path / "rtl" / "counter.svh"
    header.write_text("`define COUNTER_WIDTH 8\n", encoding="utf-8")
    core = tmp_path / "counter.core"
    core.write_text(
        core.read_text(encoding="utf-8")
        .replace(
            "files: [rtl/counter.sv]",
            "files: [rtl/counter.sv, {rtl/counter.svh: {is_include_file: true}}]",
        )
        .replace("  rtl:\n", "  rtl:\n    depend: [acme:demo:dependency:1]\n"),
        encoding="utf-8",
    )
    dependency = tmp_path / "dependency.core"
    dependency.write_text("CAPI=2:\nname: acme:demo:dependency:1\n", encoding="utf-8")
    unselected = tmp_path / "rtl" / "unselected.sv"
    unselected.write_text("module unselected; endmodule\n", encoding="utf-8")
    ticket_source = tmp_path / ".booley/common/worktrees/T-1/rtl/copy.sv"
    ticket_source.parent.mkdir(parents=True)
    ticket_source.write_text("module copy; endmodule\n", encoding="utf-8")
    handle = TargetCatalog.build(tmp_path).select("sim_0", for_flow="sim")

    surface = resolve_target_compile_surface(handle)
    identities = {path.relative_to(tmp_path).as_posix() for path in surface.authored_paths}

    assert {"rtl/counter.sv", "rtl/counter.svh", "counter.core", "dependency.core"} <= identities
    assert "rtl/unselected.sv" not in identities
    assert ".booley/common/worktrees/T-1/rtl/copy.sv" not in identities
    before = project_compile_surface(surface)
    monkeypatch.setattr(os, "walk", lambda *_args, **_kwargs: pytest.fail("snapshot walked"))
    unselected.write_text("module changed; endmodule\n", encoding="utf-8")
    ticket_source.write_text("module changed_copy; endmodule\n", encoding="utf-8")
    assert project_compile_surface(surface) == before
    config = tmp_path / ".booley/config/booley.toml"
    config.parent.mkdir(exist_ok=True)
    config.write_text("[flows.sim]\n", encoding="utf-8")
    assert project_compile_surface(surface) == before


def test_compile_surface_resolution_normalizes_a_stale_target(tmp_path: Path) -> None:
    project(tmp_path)
    catalog = TargetCatalog.build(tmp_path)
    handle = catalog.select("sim_0", for_flow="sim")
    core = tmp_path / "counter.core"
    core.write_text(core.read_text(encoding="utf-8") + "\n# changed\n", encoding="utf-8")

    with pytest.raises(SimulationBuildSlotError, match=r"cannot resolve compile inputs.*Target"):
        resolve_target_compile_surface(handle)


def test_slot_uses_durable_target_identity_not_selector_spelling(tmp_path: Path) -> None:
    (tmp_path / ".booley").mkdir()
    first = cast(
        TargetHandle,
        SimpleNamespace(project_root=tmp_path, identity="vendor:lib:one:1#sim", selector="a-b"),
    )
    alias = cast(
        TargetHandle,
        SimpleNamespace(project_root=tmp_path, identity=first.identity, selector="a_b"),
    )
    second = cast(
        TargetHandle,
        SimpleNamespace(project_root=tmp_path, identity="vendor:lib:two:1#sim", selector="a_b"),
    )
    assert simulation_build_slot(first) == simulation_build_slot(alias)
    assert simulation_build_slot(first) != simulation_build_slot(second)
    assert len(simulation_build_slot(first).name) <= 20


def test_generation_requires_lease(tmp_path: Path) -> None:
    session = SimulationBuildSession(_handle(tmp_path), wait_s=60)
    with pytest.raises(SimulationBuildSlotError, match="not leased"):
        session.new_generation()
    with session:
        first = session.new_generation()
        assert first.is_dir()
        assert first.parent == session.slot / "g"


def test_generated_inputs_reject_symlinks(tmp_path: Path) -> None:
    root = tmp_path / "generation"
    root.mkdir()
    source = root / "source.sv"
    source.write_text("module demo; endmodule", encoding="utf-8")
    prepared = SimpleNamespace(work_root=root)
    (root / "alias.sv").symlink_to(source)
    with pytest.raises(SimulationBuildSlotError, match="symlinked"):
        build_session.snapshot_build_inputs(prepared)


def test_discard_candidate_removes_only_its_generation(tmp_path: Path) -> None:
    session = SimulationBuildSession(_handle(tmp_path), wait_s=60)
    with session:
        discarded = session.new_generation()
        retained = session.new_generation()
        abandoned = discarded.parent / f".booley-doctor-run-cwd-{discarded.name}"
        abandoned.mkdir()

        session.discard_candidate(discarded)
        session.discard_candidate(discarded)

        assert not discarded.exists()
        assert abandoned.is_dir()
        assert retained.is_dir()


@pytest.mark.parametrize(
    ("input_key", "expected_key"),
    [("ab" * 32, "ab" * 32), (None, UNKEYED_KEY)],
    ids=["keyed", "unkeyed"],
)
def test_a_pinned_generation_outlives_its_lease_until_its_holder_is_gone(
    tmp_path: Path, input_key: str | None, expected_key: str
) -> None:
    before = tmp_path / "a"
    before.mkdir()
    handle = _handle(before)
    holder = before / ".booley" / "build" / "flow-reports" / "sim" / "1" / "held"
    holder.mkdir(parents=True)
    generation, identity = pinned_generation(handle, holder, input_key=input_key)
    assert identity == {"generation": generation.name, "build_identity_key": expected_key}
    if os.name != "nt":  # a pinned generation is read-only: folders, files and the manifest
        for sealed in (
            generation,
            generation / "build",
            generation / "build" / ".booley-build-manifest.json",
        ):
            assert not sealed.stat().st_mode & 0o222
    slot_name = simulation_build_slot(handle).relative_to(before.resolve())

    moved = before.rename(tmp_path / "b")  # a moved checkout keeps its pins
    after = _handle(moved)
    slot = moved / slot_name
    with SimulationBuildSession(after, wait_s=60):
        pass
    assert (slot / "g" / generation.name).is_dir()

    shutil.rmtree(moved / holder.relative_to(before))
    with SimulationBuildSession(after, wait_s=60):
        pass
    assert not (slot / "g" / generation.name).exists()
    assert list((slot / "pins").iterdir()) == []


@pytest.mark.skipif(
    sys.platform == "win32", reason="symlinks require elevated privileges on Windows"
)
def test_sealing_a_generation_leaves_the_files_a_link_points_at(tmp_path: Path) -> None:
    outside = tmp_path / "project.sv"
    outside.write_text("module m; endmodule\n", encoding="utf-8")
    generation = tmp_path / "generation"
    generation.mkdir()
    (generation / "built.o").write_bytes(b"obj")
    (generation / "link.sv").symlink_to(outside)
    (generation / "dangling.sv").symlink_to(tmp_path / "gone.sv")

    build_session._seal_generation(generation)  # pyright: ignore[reportPrivateUsage]

    assert not (generation / "built.o").stat().st_mode & 0o222
    assert outside.stat().st_mode & 0o200  # still writable: the link was not followed
    generation.chmod(0o700)


def test_a_holder_outside_a_moved_checkout_keeps_its_generation(tmp_path: Path) -> None:
    before = tmp_path / "a"
    before.mkdir()
    holder = tmp_path / "reports" / "held"
    holder.mkdir(parents=True)
    generation, _identity = pinned_generation(_handle(before), holder)
    slot_name = simulation_build_slot(_handle(before)).relative_to(before.resolve())
    deeper = tmp_path / "x" / "y"  # another depth, so a relative path cannot resolve
    deeper.mkdir(parents=True)
    moved = before.rename(deeper / "b").resolve()
    with SimulationBuildSession(_handle(moved), wait_s=60):
        pass
    assert (moved / slot_name / "g" / generation.name).is_dir()


def test_a_pin_without_a_relative_path_names_the_holder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def other_drive(*_args: object) -> str:
        raise ValueError("path is on another drive")

    monkeypatch.setattr(os.path, "relpath", other_drive)
    handle = _handle(tmp_path)
    holder = tmp_path / "holder"
    holder.mkdir()
    generation, _identity = pinned_generation(handle, holder)
    with SimulationBuildSession(handle, wait_s=60):
        pass
    assert generation.is_dir()


def test_a_stray_file_among_the_pins_does_not_stop_pruning(tmp_path: Path) -> None:
    handle = _handle(tmp_path)
    holder = tmp_path / "holder"
    holder.mkdir()
    kept, _identity = pinned_generation(handle, holder)
    stray = simulation_build_slot(handle) / "pins" / ".DS_Store"
    stray.write_bytes(b"stray")
    with SimulationBuildSession(handle, wait_s=60) as session:
        unpinned = session.new_generation()
    assert kept.is_dir()
    assert not unpinned.exists()
    assert stray.is_file()


def test_restoring_a_pinned_generation_needs_a_lease_and_a_generation_name(tmp_path: Path) -> None:
    session = SimulationBuildSession(_handle(tmp_path), wait_s=60)
    candidate = cast(Any, SimpleNamespace(work_root=tmp_path, build_root=tmp_path))
    with pytest.raises(SimulationBuildSlotError, match="not leased"):
        session.restore_pinned(candidate, {})
    with session, pytest.raises(SimulationBuildSlotError, match="is invalid"):
        session.restore_pinned(candidate, {"generation": "../escape"})


def test_pinning_needs_a_lease_and_a_build_manifest(tmp_path: Path) -> None:
    session = SimulationBuildSession(_handle(tmp_path), wait_s=60)
    prepared = cast(Any, SimpleNamespace(work_root=tmp_path, build_root=tmp_path))
    with pytest.raises(SimulationBuildSlotError, match="not leased"):
        session.pin_generation(prepared, tmp_path)
    with session, pytest.raises(SimulationBuildSlotError, match="cannot pin"):
        session.pin_generation(prepared, tmp_path)
    assert not (session.slot / "pins").exists()


def test_a_damaged_pin_prunes_nothing(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    handle = _handle(tmp_path)
    holder = tmp_path / "holder"
    holder.mkdir()
    generation, _identity = pinned_generation(handle, holder)
    (pin,) = (simulation_build_slot(handle) / "pins" / generation.name).iterdir()
    pin.write_bytes(b"\0")
    with SimulationBuildSession(handle, wait_s=60):
        pass
    assert generation.is_dir()
    assert str(pin) in caplog.text


def _assert_unreadable_pins_prune_nothing(
    handle: TargetHandle, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    holder = tmp_path / "holder"
    holder.mkdir()
    kept, _identity = pinned_generation(handle, holder)
    pins = simulation_build_slot(handle) / "pins"
    caplog.clear()
    try:
        with SimulationBuildSession(handle, wait_s=60) as unreadable:
            unpinned = unreadable.new_generation()
            pins.chmod(0o000)
    finally:
        pins.chmod(0o700)
    assert kept.is_dir()
    assert unpinned.is_dir()
    assert str(pins) in caplog.text


@pytest.mark.skipif(
    sys.platform == "win32" or (hasattr(os, "geteuid") and os.geteuid() == 0),
    reason="needs POSIX permission bits that root ignores",
)
def test_lease_exit_prunes_unpromoted_generations_and_survives_a_failed_delete(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    handle = _handle(tmp_path)
    with SimulationBuildSession(handle, wait_s=60):
        pass  # a lease that never allocated a generation has no g/ to prune
    assert caplog.text == ""
    session = SimulationBuildSession(handle, wait_s=60)
    with session:
        pruned = session.new_generation()
        view = pruned.parent / f".booley-doctor-run-cwd-{pruned.name}"
        view.mkdir()
    assert not pruned.exists()
    assert view.is_dir()
    with session:
        stuck = session.new_generation()
        # A folder the lease cannot remove from: the generation's own parent.
        stuck.parent.chmod(0o500)
    try:
        assert stuck.is_dir()
        assert str(stuck) in caplog.text

        generations = session.slot / "g"
        caplog.clear()
        generations.chmod(0o000)
        try:
            with SimulationBuildSession(handle, wait_s=60):
                pass
        finally:
            generations.chmod(0o700)
        assert str(generations) in caplog.text
    finally:
        stuck.parent.chmod(0o700)

    with SimulationBuildSession(handle, wait_s=60):
        pass
    assert not stuck.exists()
    assert view.is_dir()
    _assert_unreadable_pins_prune_nothing(handle, tmp_path, caplog)


@pytest.mark.skipif(
    sys.platform == "win32", reason="symlinks require elevated privileges on Windows"
)
def test_lease_exit_never_prunes_through_a_linked_generations_directory(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    handle = _handle(tmp_path)
    outside = tmp_path / "elsewhere" / "0123456789abcdef"
    outside.mkdir(parents=True)
    session = SimulationBuildSession(handle, wait_s=60)
    with session:
        (session.slot / "g").symlink_to(outside.parent, target_is_directory=True)
    assert outside.is_dir()
    assert "not pruning" in caplog.text


@pytest.mark.skipif(
    sys.platform == "win32", reason="symlinks require elevated privileges on Windows"
)
def test_root_core_shadow_is_not_a_generated_build_input(tmp_path: Path) -> None:
    session = SimulationBuildSession(_handle(tmp_path), wait_s=60)
    overlay = selftest_overlay.bad_overlay_dir(tmp_path / ".booley", "sim") / "fixture.hex"
    overlay.parent.mkdir(parents=True)
    overlay.write_text("bad\n", encoding="utf-8")
    (tmp_path / "demo.core").write_text("core\n", encoding="utf-8")
    with session:
        generation = session.new_generation()
        build_input = generation / "input.sv"
        build_input.write_text("module demo; endmodule\n", encoding="utf-8")
        shadow = selftest_overlay.doctor_runtime_view_path(tmp_path, generation.parent, "a" * 32)
        selftest_overlay.stage_bad_run_overlay(tmp_path / ".booley", "sim", tmp_path, shadow)

        assert (shadow / "demo.core").is_symlink()
        assert session.capture_inputs(SimpleNamespace(work_root=generation)) == {
            "input.sv": hashlib.sha256(build_input.read_bytes()).hexdigest()
        }


def test_runtime_image_selection_rejects_missing_or_ambiguous_images(tmp_path: Path) -> None:
    session = SimulationBuildSession(_handle(tmp_path), wait_s=60)
    prepared = SimpleNamespace(
        build_root=tmp_path,
        eda_tool="icarus",
        resolved=SimpleNamespace(cocotb_module=""),
        toplevel="top",
    )
    with pytest.raises(SimulationBuildSlotError, match="one Icarus image descriptor"):
        session.retained_artifacts(prepared)
    descriptor = tmp_path / "top.scr"
    descriptor.write_text("top.sv", encoding="utf-8")
    (tmp_path / "top").write_bytes(b"image")
    assert session.retained_artifacts(prepared) == (descriptor, tmp_path / "top")
    (tmp_path / "other.scr").write_text("other.sv", encoding="utf-8")
    with pytest.raises(SimulationBuildSlotError, match="one Icarus image descriptor"):
        session.retained_artifacts(prepared)
    prepared.eda_tool = "verilator"
    with pytest.raises(SimulationBuildSlotError, match="one Verilator image"):
        session.retained_artifacts(prepared)
    binary = tmp_path / "Vtop"
    binary.write_bytes(b"image")
    if os.name != "nt":
        with pytest.raises(SimulationBuildSlotError, match="not executable"):
            session.retained_artifacts(prepared)


def test_compile_surface_tracks_symlinks_and_rejects_broken_inputs(tmp_path: Path) -> None:
    source = tmp_path / "source.sv"
    source.write_text("module source; endmodule", encoding="utf-8")
    link = tmp_path / "alias.sv"
    link.symlink_to(source.name)
    surface = TargetCompileSurface(tmp_path, (link,))
    assert "alias.sv -> source.sv" in project_compile_surface(surface)
    source.unlink()
    with pytest.raises(SimulationBuildSlotError, match="not a file"):
        project_compile_surface(surface)


@pytest.mark.skipif(os.name == "nt", reason="POSIX lease inheritance")
def test_parent_death_does_not_release_live_child_build_lease(tmp_path: Path) -> None:
    (tmp_path / ".booley").mkdir()
    marker = tmp_path / "child-started"
    handle = cast(
        TargetHandle, SimpleNamespace(project_root=tmp_path, identity="acme:lib:demo:1#sim")
    )
    script = (
        "import sys\n"
        "from pathlib import Path\n"
        "from types import SimpleNamespace\n"
        "from booley.flows.base import FlowMechanics\n"
        "from booley.flows.sim.build_session import SimulationBuildSession\n"
        "root, marker = map(Path, sys.argv[1:])\n"
        "class Probe(FlowMechanics):\n"
        "    def _get_cwd(self): return root\n"
        "with SimulationBuildSession(SimpleNamespace(project_root=root, identity='acme:lib:demo:1#sim'), wait_s=60):\n"
        f"    Probe()._execute_local(['sh', '-c', 'touch ' + str(marker) + '; sleep {scaled(2)}'],"
        f" timeout={hang_guard_s()})\n"
    )
    env = os.environ.copy()
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[3] / "src")
    parent = subprocess.Popen(
        [sys.executable, "-c", script, str(tmp_path), str(marker)],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    try:
        deadline = time.monotonic() + hang_guard_s()
        while not marker.exists() and parent.poll() is None and time.monotonic() < deadline:
            time.sleep(0.02)
        assert marker.exists()
        os.kill(parent.pid, signal.SIGKILL)
        parent.wait(timeout=hang_guard_s())
        with (
            (simulation_build_slot(handle) / "lease.lock").open("a+") as lock,
            pytest.raises(LockContentionError),
        ):
            acquire_file_lock(lock)
        with SimulationBuildSession(handle, wait_s=60):
            pass
    finally:
        if parent.poll() is None:
            parent.kill()
            parent.wait(timeout=hang_guard_s())


def test_input_snapshot_ignores_reserved_names(tmp_path: Path) -> None:
    work = tmp_path / "g"
    build = work / "build"
    build.mkdir(parents=True)
    for name in ("top.sv", ".booley-adapter-x.json", ".a-1.json", RUN_LOG_NAME):
        (build / name).write_text(name, encoding="utf-8")
    (work / ".booley-runtime-inputs").mkdir()
    (work / ".booley-runtime-inputs" / "fw.hex").write_text("fw", encoding="utf-8")
    prepared = SimpleNamespace(work_root=work, build_root=build)

    assert set(snapshot_build_inputs(prepared)) == {"build/top.sv"}
