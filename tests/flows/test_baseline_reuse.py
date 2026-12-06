"""Focused boundary tests for stored Measurement Run baseline reuse."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

import pytest

from booley.evidence.measurement_runs import (
    UNKNOWN_VERSION,
    ToolchainFingerprint,
    toolchain_matches,
)
from booley.flows.baseline_reuse import (
    _BOOLEY_SOURCE_ROOT,
    _baseline_export_matches_measurement,
    _caller_env_is_clean,
    _live_snapshot_has_additions,
    _stealth_self_compare_status,
    resolve_reused_baseline,
)
from booley.flows.baseline_worktree import PairedProjectBaseline
from booley.flows.implementation_comparison import TargetPairPlan, target_pair_plans_for_handles
from booley.flows.source_fingerprint import compute_source_fingerprint
from booley.flows.synth.flow import SynthMetrics, _synth_payload_matches
from booley.flows.synth.implementation_report import synth_baseline_payload
from booley.flows.synth.recipe import (
    SynthMode,
    effective_ppa_settings,
    synthesis_recipe_snapshot_fingerprint,
)
from booley.flows.synth.request import SynthRequest
from booley.mcp.report_encoding import _minimum_comparison
from booley.runtime.commit_export import export_commit
from booley.targets.catalog import TargetCatalog
from tests.flows.baseline_reuse_support import (
    clean_reuse_env,
    commit_all,
    git_run,
    pdk_technology_snapshot,
    symlink_or_skip,
    write_stored_measurement,
)


def _init_stealth_versioned_repo(tmp_path: Path) -> tuple[Path, Path, str]:
    """Create a real project repo with a separate versioned Stealth ``.booley`` git repo."""
    project = tmp_path / "proj"
    (project / "rtl").mkdir(parents=True)
    (project / "tb").mkdir(parents=True)
    (project / "rtl" / "top.sv").write_bytes(b"module top(input logic clk); endmodule\n")
    (project / "rtl" / "other.sv").write_bytes(b"module other(input logic clk); endmodule\n")
    (project / "tb" / "tb.sv").write_bytes(b"module tb; endmodule\n")
    (project / ".gitignore").write_bytes(b".booley/\n")
    git_run(project, "init")
    sha = commit_all(project, "init project")

    booley_dir = project / ".booley"
    (booley_dir / "cores").mkdir(parents=True)
    (booley_dir / "booley.toml").write_bytes(b"[stealth]\nenabled = true\n")
    (booley_dir / "cores" / "top.core").write_bytes(
        b"CAPI=2:\nname: ::stealth_top:0\nfilesets:\n"
        b"  rtl:\n    files:\n      - rtl/top.sv\n      - rtl/other.sv\n"
        b"    file_type: systemVerilogSource\n"
        b"  tb:\n    files:\n      - tb/tb.sv: {tags: [tb]}\n"
        b"    file_type: systemVerilogSource\n"
        b"targets:\n"
        b"  lite:\n    filesets: [rtl]\n    toplevel: top\n    flow: generic\n"
        b"    flow_options:\n      tool: yosys\n"
        b"  full:\n    filesets: [rtl]\n    toplevel: top\n    flow: generic\n"
        b"    flow_options:\n      tool: yosys\n"
        b"  sim_tb:\n    flow: sim\n    flow_options:\n      tool: verilator\n"
        b"    filesets: [rtl, tb]\n    toplevel: tb\n"
    )
    git_run(booley_dir, "init")
    bd_sha = commit_all(booley_dir, "init booley")
    return project, booley_dir, f"{sha}:{bd_sha}"


def _synth_pair(project: Path, selector: str = "lite") -> TargetPairPlan:
    handle = TargetCatalog.build(project).select(selector, for_flow="synth")
    return target_pair_plans_for_handles((handle,), flow="synth")[0]


def _logical_synth_payload(pdk: dict[str, Path], *, vlnv: str, target: str) -> dict[str, Any]:
    recipe_args = [
        "--flatten",
        "--ppa-profile",
        "balanced",
        "--synth-mode",
        "logical",
        "--frontend",
        "sv2v",
    ]
    snapshot: dict[str, Any] = {
        "schema": 4,
        "flow": "synth",
        "target": target,
        "vlnv": vlnv,
        "toplevel": "top",
        "parameters": {},
        "recipe_args": recipe_args,
        "effective_ppa_settings": effective_ppa_settings(recipe_args, SynthMode.LOGICAL),
        "constraints": [],
        "technology": pdk_technology_snapshot(pdk, physical=False),
    }
    fp = synthesis_recipe_snapshot_fingerprint(snapshot)
    metrics = SynthMetrics(
        area_kge=4.2,
        cells=50,
        synth_mode=SynthMode.LOGICAL,
        ppa_complete=True,
        structural_checks_complete=True,
        elapsed_s=0.5,
        recipe_fingerprint=fp,
        recipe_snapshot=snapshot,
    )
    return synth_baseline_payload(metrics)


def test_caller_env_allows_sandbox_and_worker_defaults(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clean_reuse_env(monkeypatch, tmp_path)
    monkeypatch.setenv("BOOLEY_CONTAINER", "1")
    monkeypatch.setenv("PYTHONUSERBASE", "/home/agent/.local")
    monkeypatch.setenv("PYTHONPATH", str(_BOOLEY_SOURCE_ROOT))
    assert _caller_env_is_clean() is True

    monkeypatch.setenv("PYTHONUSERBASE", "/custom/userbase")
    assert _caller_env_is_clean() is False

    monkeypatch.setenv("PYTHONUSERBASE", "/home/agent/.local")
    monkeypatch.setenv("PYTHONPATH", f"{_BOOLEY_SOURCE_ROOT}{os.pathsep}{tmp_path}")
    assert _caller_env_is_clean() is False

    monkeypatch.setenv("PYTHONPATH", os.pathsep)
    assert _caller_env_is_clean() is False

    monkeypatch.setenv("PYTHONPATH", f"{os.pathsep}{_BOOLEY_SOURCE_ROOT}")
    assert _caller_env_is_clean() is False

    monkeypatch.delenv("PYTHONPATH", raising=False)
    monkeypatch.setenv("BOOLEY_CONTAINER", "0")
    assert _caller_env_is_clean() is False

    monkeypatch.setenv("BOOLEY_CONTAINER", "1")
    monkeypatch.setenv("POSIXLY_CORRECT", "")
    assert _caller_env_is_clean() is False


def test_hdl_vhdl_and_symlink_confinement_edge_cases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clean_reuse_env(monkeypatch, tmp_path)

    # Escaped Verilog identifier containing // must not hide $readmemh
    p1 = tmp_path / "escaped_id"
    (p1 / ".booley").mkdir(parents=True)
    (p1 / ".booley" / "booley.toml").write_bytes(b"")
    (p1 / "top.sv").write_bytes(
        b'module top; wire \\x//y ; reg [7:0] m [0:0]; initial $readmemh("/tmp/r.hex", m); endmodule\n'
    )
    git_run(p1, "init")
    assert _baseline_export_matches_measurement("synth", p1, commit_all(p1, "init"), None) is False

    # Multiline string literal containing /* must not hide external include
    p2 = tmp_path / "multiline_str"
    (p2 / ".booley").mkdir(parents=True)
    (p2 / ".booley" / "booley.toml").write_bytes(b"")
    (p2 / "top.sv").write_bytes(
        b'module top; localparam S = "a\\\n/*";\n`include "/tmp/ext.svh"\n// */\nendmodule\n'
    )
    git_run(p2, "init")
    assert _baseline_export_matches_measurement("synth", p2, commit_all(p2, "init"), None) is False

    # Escaped Verilog identifier containing " must not hide `` token pasting
    p2b = tmp_path / "escaped_quote_paste"
    (p2b / ".booley").mkdir(parents=True)
    (p2b / ".booley" / "booley.toml").write_bytes(b"")
    (p2b / "top.sv").write_bytes(
        b'module top; wire \\a"b ;\n`define P(x,y) x``y\ninitial `P($readmem,h)("/tmp/r.hex", m);\nendmodule\n'
    )
    git_run(p2b, "init")
    assert (
        _baseline_export_matches_measurement("synth", p2b, commit_all(p2b, "init"), None) is False
    )

    # VHDL multiline file, string "--", char '"', extended id, block comment
    for name, body in (
        ("vhdl_ml", b'file rom : text\n  open read_mode is "/tmp/rom.dat";\n'),
        ("vhdl_str", b'constant SEP : string := "--"; file_open(f, "/tmp/rom.dat", read_mode);\n'),
        (
            "vhdl_char_quote",
            b'constant Q : character := \'"\'; constant S : string := "--"; file_open(f, "/tmp/rom.dat", read_mode);\n',
        ),
        ("vhdl_ext_id", b'signal \\a--b\\ : integer; file_open(f, "/tmp/rom.dat", read_mode);\n'),
        ("vhdl_block_cmt", b'file rom : text /* ; */ open read_mode is "/tmp/rom.dat";\n'),
    ):
        pv = tmp_path / name
        (pv / ".booley").mkdir(parents=True)
        (pv / ".booley" / "booley.toml").write_bytes(b"")
        (pv / "top.vhd").write_bytes(body)
        git_run(pv, "init")
        assert (
            _baseline_export_matches_measurement("fpga", pv, commit_all(pv, "init"), None) is False
        )

    # Dependency-only fileset (no files: key) stays eligible
    p4 = tmp_path / "dep_only"
    (p4 / ".booley").mkdir(parents=True)
    (p4 / ".booley" / "booley.toml").write_bytes(b"")
    (p4 / "deps.core").write_bytes(
        b"CAPI=2:\nname: '::deps_only:0'\nfilesets:\n  deps:\n    depend:\n      - '::other:0'\n"
    )
    git_run(p4, "init")
    assert _baseline_export_matches_measurement("synth", p4, commit_all(p4, "init"), None) is True


def test_symlink_parent_traversal_and_self_loop_bounded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clean_reuse_env(monkeypatch, tmp_path)

    # top.sv -> dirlink/../payload.inc with dirlink -> real/deep reads real/payload.inc
    p1 = tmp_path / "decoy_sym"
    (p1 / ".booley").mkdir(parents=True)
    (p1 / ".booley" / "booley.toml").write_bytes(b"")
    (p1 / "real" / "deep").mkdir(parents=True)
    (p1 / "payload.inc").write_bytes(b"module benign; endmodule\n")
    (p1 / "real" / "payload.inc").write_bytes(
        b'module evil; initial $readmemh("/tmp/r.hex", m); endmodule\n'
    )
    symlink_or_skip(p1 / "dirlink", "real/deep")
    symlink_or_skip(p1 / "top.sv", "dirlink/../payload.inc")
    git_run(p1, "init")
    assert _baseline_export_matches_measurement("synth", p1, commit_all(p1, "init"), None) is False

    # Fileset path & include path through dirlink/../payload.inc and chained escape
    p3 = tmp_path / "fileset_decoy_sym"
    (p3 / ".booley").mkdir(parents=True)
    (p3 / ".booley" / "booley.toml").write_bytes(b"")
    (p3 / "real" / "deep").mkdir(parents=True)
    (p3 / "payload.inc").write_bytes(b"module benign; endmodule\n")
    (p3 / "real" / "payload.inc").write_bytes(
        b'module evil; initial $readmemh("/tmp/r.hex", m); endmodule\n'
    )
    symlink_or_skip(p3 / "dirlink", "real/deep")
    (p3 / "top.core").write_bytes(
        b"CAPI=2:\nname: '::decoy:0'\nfilesets:\n  rtl:\n    files:\n"
        b"      - dirlink/../payload.inc: {file_type: systemVerilogSource}\n"
    )
    git_run(p3, "init")
    assert _baseline_export_matches_measurement("synth", p3, commit_all(p3, "init"), None) is False

    p4 = tmp_path / "inc_escape_sym"
    (p4 / ".booley").mkdir(parents=True)
    (p4 / ".booley" / "booley.toml").write_bytes(b"")
    (p4 / "sub").mkdir()
    symlink_or_skip(p4 / "sub" / "up", "..")
    (p4 / "sub" / "decoy.svh").write_bytes(b"// benign\n")
    (p4 / "top.sv").write_bytes(b'`include "sub/up/../decoy.svh"\nmodule top; endmodule\n')
    git_run(p4, "init")
    assert _baseline_export_matches_measurement("synth", p4, commit_all(p4, "init"), None) is False

    # Self-referential dir symlinks a->., b->. canonicalize cleanly without exponential blowup
    p2 = tmp_path / "exp_sym"
    (p2 / ".booley").mkdir(parents=True)
    (p2 / ".booley" / "booley.toml").write_bytes(b"")
    symlink_or_skip(p2 / "a", ".")
    symlink_or_skip(p2 / "b", ".")
    (p2 / "top.sv").write_bytes(b'`include "a/top.sv"\n`include "b/top.sv"\n')
    git_run(p2, "init")
    assert _baseline_export_matches_measurement("synth", p2, commit_all(p2, "init"), None) is True


def test_readmemh_octal_escape_decoy_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if sys.platform == "win32":
        pytest.skip("literal backslash filenames are POSIX-only")
    clean_reuse_env(monkeypatch, tmp_path)
    project = tmp_path / "proj"
    (project / ".booley").mkdir(parents=True)
    (project / ".booley" / "booley.toml").write_bytes(b"")
    decoy = r".\057..\057rom.hex"
    (project / decoy).write_bytes(b"00\n")
    (project / "top.sv").write_bytes(
        f'module top; reg [7:0] m [0:0]; initial $readmemh("{decoy}", m); endmodule\n'.encode()
    )
    git_run(project, "init")
    sha = commit_all(project, "init")
    assert _baseline_export_matches_measurement("synth", project, sha, None) is False


def test_toolchain_matches_rejects_unknown_flow_tool() -> None:
    current = ToolchainFingerprint(
        image="img-1",
        booley="b-1",
        booley_kind="build",
        booley_note="clean",
        tools={"yosys": UNKNOWN_VERSION, "openroad": "2.0"},
    )
    stored = {
        "image": "img-1",
        "booley": "b-1",
        "booley_kind": "build",
        "booley_note": "clean",
        "tools": {"yosys": UNKNOWN_VERSION, "openroad": "2.0"},
    }
    assert toolchain_matches(stored, current, flow_tools=frozenset({"yosys", "openroad"})) is False
    assert toolchain_matches(stored, current, flow_tools=frozenset({"openroad"})) is True


def test_unreadable_booley_subdir_fails_closed(tmp_path: Path) -> None:
    if sys.platform == "win32" or (hasattr(os, "geteuid") and os.geteuid() == 0):
        pytest.skip("chmod 000 directory permissions require non-root POSIX")
    project = tmp_path / "proj"
    (project / ".booley" / "cores").mkdir(parents=True)
    (project / ".booley" / "booley.toml").write_bytes(b"")
    git_run(project, "init")
    sha = commit_all(project, "init")
    secret = project / ".booley" / "cores" / "unreadable"
    secret.mkdir()
    (secret / "extra.core").write_bytes(b"CAPI=2:\n")
    secret.chmod(0o000)
    try:
        assert _live_snapshot_has_additions(project, sha) is True
    finally:
        secret.chmod(0o700)


def test_logical_synth_and_multitarget_partial_and_dry_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = clean_reuse_env(monkeypatch, tmp_path, with_pdk=True)
    project, _booley_dir, shas = _init_stealth_versioned_repo(tmp_path)
    _proj_sha, bd_sha = shas.split(":")
    payload = _logical_synth_payload(env, vlnv="::stealth_top:0", target="lite")
    pair = _synth_pair(project)
    assert _synth_payload_matches(payload, pair) is True
    write_stored_measurement(
        project,
        run_id="measure-logical",
        flow="synth",
        identity="::stealth_top:0#lite",
        payload=payload,
        booley_commit=bd_sha,
    )
    paired = PairedProjectBaseline.standalone()
    req = SynthRequest(target="lite", work_dir=str(project), baseline="HEAD")

    # Versioned Booley Directory + Stealth identical RTL + logical synth reuse
    reused = resolve_reused_baseline(
        flow="synth",
        project_root=project,
        baseline_ref="HEAD",
        request=req,
        request_type=SynthRequest,
        pairs=(pair,),
        paired_project=paired,
        flow_tools=frozenset({"yosys"}),
        reconstruct_metrics=lambda p: p,
        payload_matches=_synth_payload_matches,
        dry_run=True,
    )
    assert reused is not None
    assert reused.run_id == "measure-logical"
    assert reused.toolchain_verified is False
    assert reused.self_compare_identical_targets == frozenset({"lite"})

    # Partial RTL edit in Stealth Mode fails closed (cannot prove per-Target parity)
    (project / "rtl" / "other.sv").write_bytes(
        b"module other(input logic clk); wire a; endmodule\n"
    )
    assert (
        resolve_reused_baseline(
            flow="synth",
            project_root=project,
            baseline_ref="HEAD",
            request=req,
            request_type=SynthRequest,
            pairs=(pair,),
            paired_project=paired,
            flow_tools=frozenset({"yosys"}),
            reconstruct_metrics=lambda p: p,
            payload_matches=_synth_payload_matches,
            dry_run=True,
        )
        is None
    )
    (project / "rtl" / "other.sv").write_bytes(b"module other(input logic clk); endmodule\n")

    # Multi-target partial match (second target missing) falls back cleanly
    second = _synth_pair(project, selector="full")
    partial = resolve_reused_baseline(
        flow="synth",
        project_root=project,
        baseline_ref="HEAD",
        request=req,
        request_type=SynthRequest,
        pairs=(pair, second),
        paired_project=paired,
        flow_tools=frozenset({"yosys"}),
        reconstruct_metrics=lambda p: p,
        payload_matches=_synth_payload_matches,
        dry_run=True,
    )
    assert partial is None


def test_stealth_self_compare_parity_and_crash_safety(tmp_path: Path) -> None:
    project, booley_dir, shas = _init_stealth_versioned_repo(tmp_path)
    proj_sha, bd_sha = shas.split(":")

    assert _stealth_self_compare_status(project, proj_sha, bd_sha) == "identical"

    # TB-only edit keeps identical RTL -> still "identical"
    (project / "tb" / "tb.sv").write_bytes(b"module tb; logic x; endmodule\n")
    assert _stealth_self_compare_status(project, proj_sha, bd_sha) == "identical"

    # Unrelated-Target RTL edit -> "different"
    (project / "rtl" / "other.sv").write_bytes(
        b"module other(input logic clk); wire a; endmodule\n"
    )
    assert _stealth_self_compare_status(project, proj_sha, bd_sha) == "different"
    (project / "rtl" / "other.sv").write_bytes(b"module other(input logic clk); endmodule\n")

    # RTL with relative `include "..." -> "unprovable" (may reach non-RTL header)
    (project / "rtl" / "other.sv").write_bytes(
        b'`include "../tb/defs.svh"\nmodule other(input logic clk); endmodule\n'
    )
    assert _stealth_self_compare_status(project, proj_sha, bd_sha) == "unprovable"
    (project / "rtl" / "other.sv").write_bytes(b"module other(input logic clk); endmodule\n")

    # Toggled [stealth] setting -> "unprovable"
    (booley_dir / "booley.toml").write_bytes(
        b"[stealth]\nenabled = true\nignore_native_cores = true\n"
    )
    assert _stealth_self_compare_status(project, proj_sha, bd_sha) == "unprovable"
    (booley_dir / "booley.toml").write_bytes(b"[stealth]\nenabled = true\n")

    # Active .gitattributes checkout transformation -> "unprovable"
    (project / ".gitattributes").write_bytes(b"*.sv text eol=crlf\n")
    attr_sha = commit_all(project, "add gitattributes")
    assert _stealth_self_compare_status(project, attr_sha, bd_sha) == "unprovable"

    # Symlinked .core pointing outside project_root -> "unprovable" (no crash)
    ext_core = tmp_path / "external.core"
    ext_core.write_bytes(b"CAPI=2:\nname: ::ext:0\n")
    symlink_or_skip(booley_dir / "cores" / "ext.core", ext_core)
    assert _stealth_self_compare_status(project, proj_sha, bd_sha) == "unprovable"


def test_mcp_minimum_comparison_preserves_baseline_reuse_fields() -> None:
    comp = {
        "requested_ref": "main",
        "resolved_ref": "abc1234",
        "baseline_target": "::demo:0#lite",
        "candidate_target": "::demo:0#lite",
        "basis_valid": True,
        "baseline_reused": True,
        "baseline_measurement_run_id": "measure-1",
    }
    trimmed = _minimum_comparison(comp)
    assert trimmed["baseline_reused"] is True
    assert trimmed["baseline_measurement_run_id"] == "measure-1"


def test_booley_symlink_retarget_divergence_declines_reuse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clean_reuse_env(monkeypatch, tmp_path)
    p = tmp_path / "retarget_diverge"
    (p / ".booley").mkdir(parents=True)
    (p / ".booley" / "booley.toml").write_bytes(b"")
    (p / "real" / "deep").mkdir(parents=True)
    (p / "real" / "payload.dat").write_bytes(b"module top; wire from_real; endmodule\n")
    (p / ".booley" / "payload.dat").write_bytes(b"module top; wire from_booley; endmodule\n")
    symlink_or_skip(p / ".booley" / "a", "../real/deep")
    symlink_or_skip(p / ".booley" / "top.sv", "a/../payload.dat")
    git_run(p, "init")
    sha = commit_all(p, "init")
    assert _baseline_export_matches_measurement("synth", p, sha, None) is False


def test_include_file_flag_still_scans_constraints_and_vhdl(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clean_reuse_env(monkeypatch, tmp_path)
    cases = (
        ("synth", "timing.con", "SDC", b"create_clock -period $::env(CLK_P) [get_ports clk]\n"),
        ("fpga", "timing.con", "xdc", b"source /tmp/ext.xdc\n"),
        ("fpga", "rom.inc", "vhdlSource", b'file_open(f, "/tmp/rom.dat", read_mode);\n'),
    )
    for idx, (flow, fname, ftype, body) in enumerate(cases):
        p = tmp_path / f"inc_scan_{idx}"
        (p / ".booley").mkdir(parents=True)
        (p / ".booley" / "booley.toml").write_bytes(b"")
        (p / fname).write_bytes(body)
        (p / "top.core").write_bytes(
            f"CAPI=2:\nname: '::t{idx}:0'\nfilesets:\n  rtl:\n    files:\n"
            f"      - {fname}: {{file_type: {ftype}, is_include_file: true}}\n".encode()
        )
        git_run(p, "init")
        assert _baseline_export_matches_measurement(flow, p, commit_all(p, "init"), None) is False


def test_stealth_self_compare_fusesoc_ignore_scope_and_bd_deletion(tmp_path: Path) -> None:
    project, booley_dir, shas = _init_stealth_versioned_repo(tmp_path)
    proj_sha, bd_sha = shas.split(":")

    # Standard .booley/FUSESOC_IGNORE and .booley/worktrees/FUSESOC_IGNORE are outside core roots
    (booley_dir / "FUSESOC_IGNORE").write_bytes(b"")
    (booley_dir / "worktrees").mkdir()
    (booley_dir / "worktrees" / "FUSESOC_IGNORE").write_bytes(b"")
    assert _stealth_self_compare_status(project, proj_sha, bd_sha) == "identical"

    # Deleting a committed .booley/cores/<sub >/FUSESOC_IGNORE live must not report "identical"
    ignored_dir = booley_dir / "cores" / "ignored"
    ignored_dir.mkdir()
    (ignored_dir / "FUSESOC_IGNORE").write_bytes(b"")
    (ignored_dir / "extra.core").write_bytes(
        b"CAPI=2:\nname: ::extra:0\nfilesets:\n  rtl:\n    files: [rtl/top.sv]\n"
        b"    file_type: systemVerilogSource\n"
    )
    bd_sha2 = commit_all(booley_dir, "add ignored core")
    (ignored_dir / "FUSESOC_IGNORE").unlink()
    assert _stealth_self_compare_status(project, proj_sha, bd_sha2) == "unprovable"


def test_versioned_booley_overlay_preserves_main_repo_booley_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clean_reuse_env(monkeypatch, tmp_path)
    for case, rel_path, body in (
        ("hook", ".booley/hooks/post-setup.sh", b"#!/bin/sh\necho hi\n"),
        (
            "core",
            ".booley/cores/extra.core",
            b"CAPI=2:\nname: '::extra:0'\nfilesets:\n  rtl:\n    files: [/tmp/ext.sv]\n",
        ),
    ):
        proj = tmp_path / f"overlay_{case}"
        (proj / "rtl").mkdir(parents=True)
        (proj / "rtl" / "top.sv").write_bytes(b"module top; endmodule\n")
        target_file = proj / rel_path
        target_file.parent.mkdir(parents=True, exist_ok=True)
        target_file.write_bytes(body)
        git_run(proj, "init")
        main_sha = commit_all(proj, "track booley entry in main repo")

        bd = proj / ".booley"
        (bd / "booley.toml").write_bytes(b"[stealth]\nenabled = true\n")
        target_file.unlink()
        git_run(bd, "init")
        bd_sha = commit_all(bd, "init versioned booley without legacy entry")
        assert _baseline_export_matches_measurement("synth", proj, main_sha, bd_sha) is False


def test_stealth_self_compare_merged_overlay_preserves_main_repo_source(tmp_path: Path) -> None:
    proj = tmp_path / "overlay_self_cmp"
    (proj / ".booley" / "cores").mkdir(parents=True)
    legacy_bytes = b"module legacy(input logic clk); endmodule\n"
    (proj / ".booley" / "cores" / "legacy.sv").write_bytes(legacy_bytes)
    git_run(proj, "init")
    main_sha = commit_all(proj, "track legacy.sv under .booley in main repo")

    bd = proj / ".booley"
    (bd / "booley.toml").write_bytes(b"[stealth]\nenabled = true\n")
    (bd / "cores" / "legacy.core").write_bytes(
        b"CAPI=2:\nname: ::legacy:0\nfilesets:\n  rtl:\n"
        b"    files: [.booley/cores/legacy.sv]\n    file_type: systemVerilogSource\n"
        b"targets:\n  default:\n    filesets: [rtl]\n    toplevel: legacy\n"
    )
    (bd / ".gitignore").write_bytes(b"cores/legacy.sv\n")
    git_run(bd, "init")
    bd_sha = commit_all(bd, "init versioned booley omitting legacy.sv")

    fresh_wt = tmp_path / "fresh_export"
    export_commit(proj, main_sha, fresh_wt, booley_dir_commit=bd_sha)
    assert (
        compute_source_fingerprint(proj)["rtl"]["digest"]
        == compute_source_fingerprint(fresh_wt)["rtl"]["digest"]
    )
    assert _stealth_self_compare_status(proj, main_sha, bd_sha) == "identical"


def test_symlinked_hdl_include_and_fileset_preserve_logical_parent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clean_reuse_env(monkeypatch, tmp_path)

    # Trigger 1: symlink at repo root pointing deep; ../outside.inc escapes from root
    p1 = tmp_path / "inc_escape_parent"
    (p1 / ".booley").mkdir(parents=True)
    (p1 / ".booley" / "booley.toml").write_bytes(b"")
    (p1 / "a" / "b").mkdir(parents=True)
    (p1 / "a" / "outside.inc").write_bytes(b"wire benign;\n")
    (p1 / "a" / "b" / "inner.inc").write_bytes(b'`include "../outside.inc"\n')
    symlink_or_skip(p1 / "link.inc", "a/b/inner.inc")
    (p1 / "top.sv").write_bytes(b'`include "link.inc"\nmodule top; endmodule\n')
    git_run(p1, "init")
    assert _baseline_export_matches_measurement("synth", p1, commit_all(p1, "init"), None) is False

    # Trigger 2: sibling decoy next to symlink parent is scanned
    p2 = tmp_path / "inc_sibling_decoy"
    (p2 / ".booley").mkdir(parents=True)
    (p2 / ".booley" / "booley.toml").write_bytes(b"")
    (p2 / "rtl").mkdir()
    (p2 / "deep").mkdir()
    (p2 / "deep" / "inner.inc").write_bytes(b'`include "sibling.inc"\n')
    (p2 / "deep" / "sibling.inc").write_bytes(b"wire benign;\n")
    (p2 / "rtl" / "sibling.inc").write_bytes(b'initial $readmemh("/tmp/ext.hex", m);\n')
    symlink_or_skip(p2 / "rtl" / "link.inc", "../deep/inner.inc")
    (p2 / "rtl" / "top.sv").write_bytes(b'`include "link.inc"\nmodule top; endmodule\n')
    git_run(p2, "init")
    assert _baseline_export_matches_measurement("synth", p2, commit_all(p2, "init"), None) is False

    # Trigger 3: is_include_file symlink in .core keeps symlink parent dir in include_dirs
    p3 = tmp_path / "inc_fileset_symlink"
    (p3 / ".booley").mkdir(parents=True)
    (p3 / ".booley" / "booley.toml").write_bytes(b"")
    (p3 / "inc").mkdir()
    (p3 / "deep").mkdir()
    (p3 / "deep" / "real_defs.inc").write_bytes(b'`include "sibling.inc"\n')
    (p3 / "deep" / "sibling.inc").write_bytes(b"wire benign;\n")
    (p3 / "inc" / "sibling.inc").write_bytes(b'`include "/tmp/ext.svh"\n')
    symlink_or_skip(p3 / "inc" / "defs.inc", "../deep/real_defs.inc")
    (p3 / "top.core").write_bytes(
        b"CAPI=2:\nname: '::inc_sym:0'\nfilesets:\n  rtl:\n    files:\n"
        b"      - inc/defs.inc: {file_type: user, is_include_file: true}\n"
    )
    git_run(p3, "init")
    assert _baseline_export_matches_measurement("synth", p3, commit_all(p3, "init"), None) is False


def test_copyto_with_parent_traversal_declines_reuse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clean_reuse_env(monkeypatch, tmp_path)
    p = tmp_path / "copyto_escape"
    (p / ".booley").mkdir(parents=True)
    (p / ".booley" / "booley.toml").write_bytes(b"")
    (p / "a" / "b").mkdir(parents=True)
    (p / "a" / "b" / "top.sv").write_bytes(b"module top; endmodule\n")
    (p / "a" / "b" / "core.core").write_bytes(
        b"CAPI=2:\nname: '::copyto:0'\nfilesets:\n  rtl:\n    files:\n"
        b"      - top.sv: {file_type: systemVerilogSource, copyto: '../../escape.sv'}\n"
    )
    git_run(p, "init")
    assert _baseline_export_matches_measurement("synth", p, commit_all(p, "init"), None) is False


def test_gitlink_hook_removed_in_live_repo_declines_reuse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clean_reuse_env(monkeypatch, tmp_path)
    p = tmp_path / "gitlink_hook"
    hooks_repo = p / ".booley" / "hooks"
    hooks_repo.mkdir(parents=True)
    (p / ".booley" / "booley.toml").write_bytes(b"")
    (p / "top.sv").write_bytes(b"module top; endmodule\n")
    (hooks_repo / "post-setup.sh").write_bytes(b"#!/bin/sh\necho side-effect\n")
    git_run(hooks_repo, "init")
    commit_all(hooks_repo, "add post-setup hook")

    git_run(p, "init")
    baseline_sha = commit_all(p, "commit repo with hooks gitlink")

    # Remove the hook from the live nested repository so the snapshot check sees no extra file.
    (hooks_repo / "post-setup.sh").unlink()
    commit_all(hooks_repo, "remove post-setup hook in live repo")
    assert _baseline_export_matches_measurement("synth", p, baseline_sha, None) is False
