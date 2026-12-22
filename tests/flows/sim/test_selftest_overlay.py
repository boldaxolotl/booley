"""Tests for Doctor's project-owned simulation fixture overlay."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from booley.core import doctor_selftest
from booley.flows.sim import selftest_overlay
from tests.time_budget import hang_guard_s

_SYMLINKS = pytest.mark.skipif(
    sys.platform == "win32", reason="symlinks require elevated privileges on Windows"
)


def _write_overlay(booley_dir: Path, relative: str = "fixture.hex") -> Path:
    """Write the bad simulation fixture ``relative`` under ``booley_dir``'s overlay."""
    path = selftest_overlay.bad_overlay_dir(booley_dir, "sim") / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("bad\n", encoding="utf-8")
    return path


@pytest.mark.skipif(sys.platform == "win32", reason="GNU Make regression requires POSIX")
def test_stage_bad_overlay_invalidates_newer_make_artifact(tmp_path: Path) -> None:
    booley_dir = tmp_path / ".booley"
    overlay = selftest_overlay.bad_overlay_dir(booley_dir, "sim") / "my_ip.sv"
    overlay.parent.mkdir(parents=True)
    overlay.write_text("invalid HDL\n", encoding="utf-8")
    build_root = tmp_path / "build"
    build_root.mkdir()
    staged = build_root / "my_ip.sv"
    staged.write_text("valid HDL\n", encoding="utf-8")
    artifact = build_root / "compiled.ok"
    artifact.write_text("compiled from valid HDL\n", encoding="utf-8")
    os.utime(overlay, (100, 100))
    os.utime(staged, (200, 200))
    os.utime(artifact, (300, 300))

    assert selftest_overlay.has_bad_overlay(booley_dir, "sim")
    assert selftest_overlay.stage_bad_overlay(booley_dir, "sim", build_root) == 1
    assert staged.read_text(encoding="utf-8") == "invalid HDL\n"
    assert staged.stat().st_mtime_ns > artifact.stat().st_mtime_ns
    # Kept on subprocess.run: needs stdin data (makefile on `-f -`), which the bounded helper does not take.
    result = subprocess.run(
        ["make", "-f", "-", "compiled.ok"],
        cwd=build_root,
        input="compiled.ok: my_ip.sv\n\t@echo invalid HDL was rebuilt\n\t@false\n",
        capture_output=True,
        text=True,
        check=False,
        timeout=hang_guard_s(),
    )

    assert result.returncode != 0
    assert "invalid HDL was rebuilt" in result.stdout


def test_stage_bad_overlay_rejects_symlinks(tmp_path: Path) -> None:
    booley_dir = tmp_path / ".booley"
    overlay = selftest_overlay.bad_overlay_dir(booley_dir, "sim")
    overlay.mkdir(parents=True)
    (overlay / "redirect").symlink_to(tmp_path)

    with pytest.raises(selftest_overlay.SelftestOverlayError, match="symlink"):
        selftest_overlay.stage_bad_overlay(booley_dir, "sim", tmp_path / "build")


def test_sim_doctor_overlay_reads_the_checkouts_selftest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The bad fixture comes from the checkout's ``selftest/``, not from ``$BOOLEY_DIR``."""
    from booley.flows.sim import build

    checkout = tmp_path / "checkout"
    _write_overlay(checkout / ".booley", "bad.hex")
    other = tmp_path / "other-booley"
    other.mkdir()
    build_root = tmp_path / "build"
    build_root.mkdir()
    (build_root / "bad.hex").write_text("good\n", encoding="utf-8")
    monkeypatch.setenv("BOOLEY_DIR", str(other))
    monkeypatch.setenv(doctor_selftest.INTERNAL_KIND_ENV, doctor_selftest.BAD_KIND)
    # private: the sim build stages the overlay inside a larger build; no lighter public entry.
    build._stage_doctor_overlay(checkout, build_root)

    assert (build_root / "bad.hex").read_text(encoding="utf-8") == "bad\n"


def test_stage_bad_overlay_never_writes_through_a_hard_link(tmp_path: Path) -> None:
    booley_dir = tmp_path / ".booley"
    _write_overlay(booley_dir, "top.sv")
    project_file = tmp_path / "top.sv"
    project_file.write_bytes(b"good\n")
    build_root = tmp_path / "build"
    build_root.mkdir()
    os.link(project_file, build_root / "top.sv")

    assert selftest_overlay.stage_bad_overlay(booley_dir, "sim", build_root) == 1
    assert (build_root / "top.sv").read_text(encoding="utf-8") == "bad\n"
    assert project_file.read_bytes() == b"good\n"


def test_stage_bad_overlay_replaces_matched_non_copyto_path(tmp_path: Path) -> None:
    booley_dir = tmp_path / ".booley"
    _write_overlay(booley_dir, "src/acme_ip_demo_1.0/rtl/top.sv")
    build_root = tmp_path / "build"
    staged = build_root / "src" / "acme_ip_demo_1.0" / "rtl" / "top.sv"
    staged.parent.mkdir(parents=True)
    staged.write_text("good\n", encoding="utf-8")

    assert selftest_overlay.stage_bad_overlay(booley_dir, "sim", build_root) == 1
    assert staged.read_text(encoding="utf-8") == "bad\n"


@pytest.mark.parametrize(
    ("overlay_paths", "expected_unmatched"),
    [
        pytest.param(("top.sv",), "top.sv", id="unmatched"),
        pytest.param(("src/acme_ip_demo_1.0/rtl/top.sv", "typo.sv"), "typo.sv", id="mixed-atomic"),
        pytest.param(("src",), "src", id="directory-collision"),
    ],
)
def test_stage_bad_overlay_rejects_unmatched_paths(
    tmp_path: Path, overlay_paths: tuple[str, ...], expected_unmatched: str
) -> None:
    booley_dir = tmp_path / ".booley"
    for rel in overlay_paths:
        _write_overlay(booley_dir, rel)
    build_root = tmp_path / "build"
    staged = build_root / "src" / "acme_ip_demo_1.0" / "rtl" / "top.sv"
    staged.parent.mkdir(parents=True)
    staged.write_text("good\n", encoding="utf-8")

    with pytest.raises(selftest_overlay.SelftestOverlayError) as exc_info:
        selftest_overlay.stage_bad_overlay(booley_dir, "sim", build_root)

    message = str(exc_info.value)
    assert "matches no staged file in the resolved build tree" in message
    assert expected_unmatched in message
    assert staged.read_text(encoding="utf-8") == "good\n"
    assert not (build_root / "top.sv").exists()
    assert not (build_root / "typo.sv").exists()
    assert not (build_root / "src" / "src").exists()


def test_prepare_simulation_build_rejects_unmatched_and_applies_matched_non_scaffold_overlay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from booley.flows.sim import build
    from booley.targets.catalog import TargetCatalog

    (tmp_path / "rtl").mkdir()
    (tmp_path / "rtl" / "top.sv").write_text("module top; endmodule\n", encoding="utf-8")
    (tmp_path / "demo.core").write_text(
        "CAPI=2:\nname: acme:ip:demo:1.0\nfilesets:\n  rtl:\n"
        "    files: [rtl/top.sv]\n    file_type: systemVerilogSource\n"
        "targets:\n  sim_0:\n    flow: sim\n    default_tool: verilator\n"
        "    flow_options: {tool: verilator}\n    filesets: [rtl]\n    toplevel: top\n",
        encoding="utf-8",
    )
    booley_dir = tmp_path / ".booley"
    unmatched = _write_overlay(booley_dir, "top.sv")
    monkeypatch.setenv(doctor_selftest.INTERNAL_KIND_ENV, doctor_selftest.BAD_KIND)
    handle = TargetCatalog.build(tmp_path).select("sim_0", for_flow="sim")

    with pytest.raises(build.SimulationBuildPreparationError, match=r"top\.sv"):
        build.prepare_simulation_build(handle, build_root=tmp_path / "build-unmatched")

    unmatched.unlink()
    matched = (
        selftest_overlay.bad_overlay_dir(booley_dir, "sim") / "src/acme_ip_demo_1.0/rtl/top.sv"
    )
    matched.parent.mkdir(parents=True, exist_ok=True)
    matched.write_text("module top; /* bad */ endmodule\n", encoding="utf-8")

    prepared = build.prepare_simulation_build(handle, build_root=tmp_path / "build-matched")

    staged = prepared.build_root / "src" / "acme_ip_demo_1.0" / "rtl" / "top.sv"
    assert staged.read_text(encoding="utf-8") == "module top; /* bad */ endmodule\n"


@_SYMLINKS
def test_stage_bad_overlay_rejects_destination_symlink(tmp_path: Path) -> None:
    booley_dir = tmp_path / ".booley"
    _write_overlay(booley_dir, "rtl/top.sv")
    project_rtl = tmp_path / "project" / "rtl"
    project_rtl.mkdir(parents=True)
    project_top = project_rtl / "top.sv"
    project_top.write_text("good\n", encoding="utf-8")
    build_root = tmp_path / "build"
    build_root.mkdir()
    (build_root / "rtl").symlink_to(project_rtl, target_is_directory=True)

    with pytest.raises(selftest_overlay.SelftestOverlayError, match="escapes the build root"):
        selftest_overlay.stage_bad_overlay(booley_dir, "sim", build_root)

    assert project_top.read_text(encoding="utf-8") == "good\n"
