"""Shared helpers for stored Measurement Run ``--baseline`` reuse tests."""

from __future__ import annotations

import functools
import json
import os
import shutil
import sys
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from booley.evidence import measurement_runs
from booley.evidence.measurement_runs import (
    ToolchainFingerprint,
    collect_toolchain_fingerprint,
    resolve_measurement_key,
)
from booley.flows.implementation_report import SCHEMA_VERSION
from booley.measurement.metrics_file import Bound, MetricsRules, TableRules
from booley.measurement.run_document import (
    MeasurementRun,
    MetricResult,
    RunStatus,
    TableRun,
    Verdict,
)
from booley.measurement.run_store import MeasurementStore, StoredRun
from tests.flows.test_baseline_worktree import _commit_all, _git, _make_baseline_topology_project


def make_versioned_baseline_project(tmp_path: Path) -> tuple[Path, str, Path]:
    """Create a plain git repo whose baseline commit includes versioned ``.booley/booley.toml``."""
    project, _old_rev, rtl_rel = _make_baseline_topology_project(tmp_path, "plain")
    (project / rtl_rel).write_bytes(b"module top; // historical\nendmodule\n")
    _git(project, "add", "-f", ".booley/config/booley.toml")
    _commit_all(project, "versioned baseline")
    revision = _git(project, "rev-parse", "HEAD")
    (project / rtl_rel).write_bytes(b"module top; // current\nendmodule\n")
    _commit_all(project, "current RTL")
    return project, revision, rtl_rel


def install_stub_tool_versions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, versions: Mapping[str, str]
) -> Path:
    """Make stub executables the only tools the real ``collect_toolchain_fingerprint`` finds.

    ``PATH`` keeps the host's Git and shell. A host EDA tool must stay hidden: under load it can
    answer one probe and time out on the next, which reads as another toolchain (#8602).
    ``probe_tool_version`` is limited too, so install tool fakes in the returned directory.
    """
    bin_dir = tmp_path / "stub-tools"
    bin_dir.mkdir(parents=True, exist_ok=True)
    for name, version in versions.items():
        if sys.platform == "win32":
            script = bin_dir / f"{name}.cmd"
            script.write_text(f"@echo off\necho {version}\n", encoding="utf-8")
        else:
            script = bin_dir / name
            script.write_text(f"#!/bin/sh\nprintf '%s\\n' '{version}'\n", encoding="utf-8")
            script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    lookup = SimpleNamespace(which=functools.partial(shutil.which, path=str(bin_dir)))
    monkeypatch.setattr(measurement_runs, "shutil", lookup)  # boundary: EDA tools on the host
    return bin_dir


def baseline_payload_from_report(report: Mapping[str, Any], *, flow: str) -> dict[str, Any]:
    """Extract a schema-1 ``implementation_baseline`` payload from a fresh baseline report.

    *report* is the ``implementation`` object of a per-Target report file.
    """
    baseline = dict(report["comparison"]["baseline"])
    baseline.pop("artifacts", None)
    return {"schema_version": SCHEMA_VERSION, "flow": flow, **baseline}


_COUNT_CONDITIONS = (
    "has_critical",
    "latches",
    "unexpected_latches",
    "comb_loops",
    "unexpected_comb_loops",
    "multi_driven",
    "process_count",
    "io_bound_critical",
    "warning_summary",
)
#: ``conditions`` entries of payloads that cannot be judged again, by fallback reason.
UNJUDGEABLE: dict[str, dict[str, Any]] = {
    "counts_only": {},
    "judged_counts_only": {"judged_by_an_older_booley": True},
    "no_waivers": {"structural_findings": []},
    "malformed_findings": {"structural_findings": [{"kind": "latch"}], "synth_waivers": []},
    "malformed_waivers": {"structural_findings": [], "synth_waivers": [{"module": "icg"}]},
}


def unjudgeable_payload(payload: dict[str, Any], reason: str) -> dict[str, Any]:
    """*payload* with only its structural counts, plus what *reason* stores instead of a judgement."""
    counts = {k: v for k, v in payload["conditions"].items() if k in _COUNT_CONDITIONS}
    return {**payload, "conditions": {**counts, **UNJUDGEABLE[reason]}}


def write_stored_baseline_run(
    project: Path,
    commit: str,
    *,
    flow: str,
    target: str,
    identity: str,
    payload: Mapping[str, Any] | None,
    run_id: str,
    verdict: Verdict = Verdict.MET,
    errored: bool = False,
    toolchain: ToolchainFingerprint | None = None,
    finished_at: datetime | None = None,
) -> StoredRun:
    """Write one real ``COMPLETED`` Measurement Run into *project*'s MeasurementStore."""
    keyed = resolve_measurement_key(project, commit)
    metric_key = "area_kge_max" if flow == "synth" else "lut_count_max"
    metric_name = "area_kge" if flow == "synth" else "lut_count"
    bound = Bound(metric_key, metric_name, "max", 1000.0, None, None, None)
    rules = MetricsRules(
        path=project / ".booley" / "config" / "metrics.toml",
        tables=(TableRules(target, identity, flow, (bound,), ()),),
    )
    effective_verdict = Verdict.ERROR if errored else verdict
    result = MetricResult(
        key=metric_key,
        bound=1000.0,
        value=None if errored else (50.0 if verdict is Verdict.MET else 2000.0),
        verdict=effective_verdict,
        detail="simulated error" if errored else None,
    )
    end = finished_at or datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)
    run = MeasurementRun(
        run_id=run_id,
        keyed=keyed,
        status=RunStatus.COMPLETED,
        started_at=end - timedelta(seconds=5),
        finished_at=end,
        wall_time_s=5.0,
        rules=rules,
        toolchain=toolchain or collect_toolchain_fingerprint(),
        protected_paths=(),
        tables=(
            TableRun(
                identity=identity,
                flow=flow,
                wall_time_s=5.0,
                values=None,
                results=(result,),
                implementation_baseline=None if errored else payload,
            ),
        ),
        targets=(identity,),
    )
    return MeasurementStore(project / ".booley").write(run, ())


def seed_fallback_case(
    project: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    commit: str,
    flow: str,
    target: str,
    identity: str,
    payload: Mapping[str, Any],
    reason: str,
) -> list[str]:
    """Populate the store/env for *reason* and return extra CLI args for the fallback run."""
    if reason == "errored_latest":
        write_stored_baseline_run(
            project,
            commit,
            flow=flow,
            target=target,
            identity=identity,
            payload=payload,
            run_id="mrun-old",
            finished_at=datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC),
        )
        write_stored_baseline_run(
            project,
            commit,
            flow=flow,
            target=target,
            identity=identity,
            payload=None,
            run_id="mrun-new-err",
            errored=True,
            finished_at=datetime(2026, 12, 1, 12, 5, 0, tzinfo=UTC),
        )
    elif reason == "missing_payload":
        write_stored_baseline_run(
            project,
            commit,
            flow=flow,
            target=target,
            identity=identity,
            payload=None,
            run_id="mrun-empty",
        )
    elif reason == "toolchain_mismatch":
        tool = "yosys" if flow == "synth" else "vivado"
        other = ToolchainFingerprint("sha256:other", "sha256:other", "build", None, {tool: "0.0"})
        write_stored_baseline_run(
            project,
            commit,
            flow=flow,
            target=target,
            identity=identity,
            payload=payload,
            run_id="mrun-tc",
            toolchain=other,
        )
    elif reason != "stealth_mode":
        if reason in UNJUDGEABLE:
            payload = unjudgeable_payload(dict(payload), reason)
        elif reason == "unsupported_tool":
            payload = json.loads(json.dumps(payload))
            payload["recipe"]["snapshot"]["flow_options"]["tool"] = "verilator"
        stored = write_stored_baseline_run(
            project,
            commit,
            flow=flow,
            target=target,
            identity=identity,
            payload=payload,
            run_id="mrun-ok",
        )
        if reason == "corrupt_store":
            (stored.path.parent / "corrupt.json").write_text("{not json", encoding="utf-8")
        elif reason == "liberty_mismatch":
            alt_lib = (
                tmp_path / "alt-pdk" / "cell" / "lib" / "NangateOpenCellLibrary_typical_ccs.lib"
            )
            alt_lib.parent.mkdir(parents=True)
            alt_lib.write_text("library(alt) {}\n", encoding="utf-8")
            monkeypatch.setenv("PRJ_LIB_DIR", str(tmp_path / "alt-pdk"))
    if reason == "no_cache":
        return ["--no-cache"]
    if reason == "cli_override":
        return ["--ppa-profile", "compact"]
    return []
