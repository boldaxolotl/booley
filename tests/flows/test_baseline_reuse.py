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
    self_compare_warning_text,
)
from booley.flows.baseline_worktree import PairedProjectBaseline
from booley.flows.implementation_comparison import TargetPairPlan, target_pair_plans_for_handles
from booley.flows.synth.flow import SynthMetrics, _synth_payload_matches
from booley.flows.synth.implementation_report import synth_baseline_payload
from booley.flows.synth.recipe import (
    SynthMode,
    _effective_ppa_settings,
    synthesis_recipe_snapshot_fingerprint,
)
from booley.flows.synth.request import SynthRequest
from booley.mcp.report_encoding import _minimum_comparison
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
        "effective_ppa_settings": _effective_ppa_settings(recipe_args, SynthMode.LOGICAL),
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
    project, booley_dir, shas = _init_stealth_versioned_repo(tmp_path)
    proj_sha, bd_sha = shas.split(":")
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
        self_compare_verb="synthesized",
        reconstruct_metrics=lambda p: p,
        payload_matches=_synth_payload_matches,
        dry_run=True,
    )
    assert reused is not None
    assert reused.run_id == "measure-logical"
    assert reused.toolchain_verified is False
    assert reused.self_compare_warning == self_compare_warning_text("synthesized")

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
        self_compare_verb="synthesized",
        reconstruct_metrics=lambda p: p,
        payload_matches=_synth_payload_matches,
        dry_run=True,
    )
    assert partial is None
    assert proj_sha  # keep lint clean on unpacked sha
    assert booley_dir.is_dir()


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
