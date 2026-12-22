"""Versioned ``simulation.json`` checkpoint publication, fault tolerance, recovery parity, and ceiling benchmark."""

from __future__ import annotations

import json
import statistics
import threading
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any, cast

import pytest

from booley.flows.sim import acceptance, record_reports
from booley.flows.sim.record import (
    bundle_store,
    checkpoint,
    codec,
    coordinator,
    coverage_execution,
    model,
    planning,
    projection,
    store_records,
)
from booley.flows.test_runs import build_test_run, discovered_test_run, test_run_document
from booley.harness.dashboard.specialist_form import SimRun, finished_coverage_records
from booley.runtime.job_slots import SlotStore
from tests.flows.sim import fault_point_support, test_coverage_transaction
from tests.flows.sim import simulation_record_test_support as support
from tests.flows.sim import test_simulation_record_manifest_codec as codec_support
from tests.flows.sim.leased_session import UNKEYED_KEY
from tests.flows.sim.simulation_record_test_support import recovery_of
from tests.time_budget import hang_guard_s, scaled


class _InjectedCrash(BaseException):
    """Distinct from RuntimeError so coordinator does not wrap it as publication error."""


def _read_json(path: Path) -> dict[str, Any]:
    return cast(dict[str, Any], json.loads(path.read_text(encoding="utf-8")))


def _req(root: Path, inv: Path, manifest, *, admission=None):
    (root / ".booley").mkdir(parents=True, exist_ok=True)
    adm = support._admission() if admission is None else admission
    return coordinator.NewSimulationRecordRunRequest(
        model.create_simulation_record_plan(manifest),
        root,
        inv.parent.parent,
        coordinator.SimulationRecordPolicy(),
        inv,
        adm,
    )


def _sim_path(inv: Path, manifest) -> Path:
    sel = cast(str, manifest.document["target"]["selector"])
    return record_reports.target_report_directory(inv, sel) / "simulation.json"


def _obs(
    test: str | None,
    run_name: str,
    ex: str = "completed",
    fc: str | None = None,
    fn: str = "pass",
    asrt: str = "clean",
    reason: str = "",
) -> dict[str, object]:
    return {
        "test": test,
        "test_run": run_name,
        "execution": ex,
        "failure_class": fc,
        "functional": fn,
        "assertions": asrt,
        "assertion_count": 1 if asrt == "dirty" else 0,
        "detail": {"reason": reason},
        "cycle_count": 42 if ex == "completed" else None,
    }


def _make_result(req: coordinator.WorkExecutionRequest, observations, *, state: str = "completed"):
    bdir = support._NoEdaExecutor.build_directory(req)
    bdir.mkdir(parents=True, exist_ok=True)
    _, batt, bres, res = support._NoEdaExecutor().documents(req)
    req.bundle_store.publish_build_attempt(bdir, batt)
    req.bundle_store.publish_build_result(bdir, bres)
    m = model
    grades = [
        m.grade_observations(
            m.ExecutionObservation(cast(str, o["execution"])),
            m.FailureClass(cast(str, o["failure_class"])) if o["failure_class"] else None,
            m.FunctionalObservation(cast(str, o["functional"])),
            m.AssertionObservation(cast(str, o["assertions"])),
        ).value
        for o in observations
    ]
    grade = next((g for g in ("error", "fail", "inconclusive") if g in grades), "pass")
    doc = {**res.document, "state": state, "observations": observations, "grade": grade}
    return model.SimulationResult(doc)


def _item(ordinal: int, target, vid: str, kind: str, sel, runs, rdir) -> dict[str, Any]:
    ident = {
        "ordinal": ordinal,
        "kind": kind,
        "role": "candidate",
        "revision": target["revision"],
        "target": target,
        "selection": sel,
        "test_runs": runs,
        "arguments": [],
        "build_variant_id": vid,
        "run_directory": rdir,
    }
    fp = codec_support._sha(ident)
    wid = f"item:{ordinal:04d}:{fp.removeprefix('sha256:')[:16]}"
    return {"work_item_id": wid, **ident, "fingerprint_sha256": fp}


class _CallbackExecutor:
    def __init__(self, make, *, on_execute=None) -> None:
        self._prepared, self._make, self._on_execute = (
            store_records.PreparedAttempts(),
            make,
            on_execute,
        )

    def prepare_attempt(self, request: coordinator.WorkExecutionRequest) -> None:
        self._prepared.prepare(request)

    def execute(self, request: coordinator.WorkExecutionRequest) -> model.SimulationResult:
        self._prepared.take(request)
        if self._on_execute is not None:
            self._on_execute(request)
        return self._make(request)


def _pass(req: coordinator.WorkExecutionRequest) -> model.SimulationResult:
    runs = cast(tuple[Mapping[str, object], ...], req.work_item["test_runs"])
    return _make_result(
        req, [_obs(cast(str | None, r["test"]), cast(str, r["name"])) for r in runs]
    )


def test_initial_plan_and_active_child_ownership_published_before_execution(
    tmp_path: Path,
) -> None:
    """AC1: initial plan published before launch; active child ownership recorded before execution."""
    checkout, inv = tmp_path / "repo", tmp_path / "reports/sim/1"
    manifest = support._manifest_for(("reset", "count"))
    sim_json = _sim_path(inv, manifest)
    snaps: list[tuple[str, str | None, dict[str, Any]]] = []
    slots = SlotStore(tmp_path / "slots")
    outer = support._outer_claim(slots)
    try:
        cb = _CallbackExecutor(
            _pass,
            on_execute=lambda r: snaps.append(
                (
                    cast(str, r.work_item["work_item_id"]),
                    r.child_execution_id,
                    _read_json(sim_json),
                )
            ),
        )
        rec = coordinator.SimulationRecord(cb, work_item_request=lambda *_a: None)
        req = _req(checkout, inv, manifest, admission=support._managed(slots, outer, holders=2))
        rec.publish_new(req)
        assert sim_json.is_file(), "simulation.json must be published before launch"
        init = _read_json(sim_json)
        cp = init["checkpoint"]
        assert init["complete"] is False and cp["$schema"] == "booley.simulation-checkpoint/v2"
        assert cp["checkout_root"] == str(checkout.resolve())
        assert [i["state"] for i in cp["work_item_states"]] == ["pending", "pending"]
        assert all(i["active_attempt"] is None for i in cp["work_item_states"])
        rec.run(req)
    finally:
        slots.release(outer)

    assert len(snaps) == 2
    for wid, cid, doc in snaps:
        assert doc["complete"] is False and isinstance(cid, str) and cid
        (entry,) = [i for i in doc["checkpoint"]["work_item_states"] if i["work_item_id"] == wid]
        assert (
            entry["state"],
            entry["attempt_count"],
            entry["active_attempt"]["child_execution_id"],
        ) == ("running", 1, cid)
    final_items = _read_json(sim_json)["checkpoint"]["work_item_states"]
    assert [i["state"] for i in final_items] == ["complete", "complete"] and all(
        i["active_attempt"] is None for i in final_items
    )


def _mixed_manifest():
    doc = codec_support._manifest()
    doc.pop("fingerprints")
    wl = cast(dict[str, Any], doc["workload"])
    wl["trace"] = True
    wl["run_cwd"] = {"kind": "own", "configured": "work", "cwd": "sub"}
    wl["runtime_inputs"] = [{"path": "stim.hex", "sha256": "sha256:" + "b" * 64}]
    wl["source_recipe"]["sources"] = [{"path": "rtl/dut.sv", "sha256": "sha256:" + "c" * 64}]
    wl["source_recipe"]["pre_sim_commands"] = ["echo pre_sim_setup"]
    tgt = cast(dict[str, Any], doc["target"])
    vid = cast(list[dict[str, Any]], doc["build_variants"])[0]["build_variant_id"]
    rdir = {"configured": "work", "kind": "own", "collision_template": "work"}
    unfiltered, vrun = build_test_run(None), build_test_run("alpha", variant="fast", seed=42)
    sel_runs = codec_support._selection_test_runs
    specs = (
        ("ordinary_hdl", {"kind": "named", "names": ["alpha"]}, [test_run_document(vrun)]),
        ("ordinary_hdl", {"kind": "named", "names": ["beta"]}, sel_runs(("beta",))),
        ("ordinary_hdl", {"kind": "named", "names": ["gamma"]}, sel_runs(("gamma",))),
        ("ordinary_hdl", {"kind": "named", "names": ["delta"]}, sel_runs(("delta",))),
        ("ordinary_hdl", {"kind": "named", "names": ["epsilon"]}, sel_runs(("epsilon",))),
        ("cocotb_batch", {"kind": "unfiltered"}, [test_run_document(unfiltered)]),
    )
    doc["work_items"] = [_item(i, tgt, vid, k, s, r, rdir) for i, (k, s, r) in enumerate(specs)]
    return planning.finalize_manifest(doc), unfiltered


def _mixed_result(req: coordinator.WorkExecutionRequest, unfiltered, sel: str):
    idx = cast(int, req.work_item["ordinal"])
    rn = cast(str, cast(tuple[Mapping[str, Any], ...], req.work_item["test_runs"])[0]["name"])
    cases = {
        0: ("completed", _obs("alpha", rn)),
        1: (
            "timeout",
            _obs("beta", rn, "timeout", "design", "not_observed", "not_observed", "to"),
        ),
        2: ("crash", _obs("gamma", rn, "crash", "infrastructure", "not_observed", "not_observed")),
        3: ("completed", _obs("delta", rn, "completed", None, "inconclusive", "clean", "inc")),
        4: (
            "setup_error",
            _obs("epsilon", rn, "setup_error", "infrastructure", "not_observed", "dirty", "setup"),
        ),
    }
    if idx in cases:
        return _make_result(req, [cases[idx][1]], state=cases[idx][0])
    d0 = discovered_test_run("cocotb_a", unfiltered, target=sel)
    d1 = discovered_test_run("cocotb_b", unfiltered, target=sel)
    o1 = _obs("cocotb_b", d1.name, "completed", "design", "fail", "clean", "fail")
    return _make_result(req, [_obs("cocotb_a", d0.name), o1])


def test_whole_work_items_checkpoint_all_terminal_outcomes_and_frozen_identity(
    tmp_path: Path,
) -> None:
    """AC2: HDL runs and whole Cocotb batches checkpoint all terminal outcomes and frozen identity."""
    checkout, inv = tmp_path / "repo", tmp_path / "reports/sim/1"
    (checkout / "sub").mkdir(parents=True)
    manifest, unfiltered = _mixed_manifest()
    sel = cast(str, manifest.document["target"]["selector"])
    sim_json = _sim_path(inv, manifest)
    cb = _CallbackExecutor(lambda r: _mixed_result(r, unfiltered, sel))
    coordinator.SimulationRecord(cb).run(_req(checkout, inv, manifest))
    assert sim_json.is_file(), "simulation.json checkpoint must exist after run"
    from booley.flows.sim.record import (
        SIMULATION_CHECKPOINT_SCHEMA,
        CheckpointRecovery,
        decode_simulation_checkpoint,
        recover_simulation_checkpoint,
    )

    rec: CheckpointRecovery = recover_simulation_checkpoint(sim_json)
    assert decode_simulation_checkpoint(_read_json(sim_json)).completed == rec.completed
    assert rec.plan == manifest
    cp = rec.document
    wl = cast(dict[str, Any], cp["workload"])
    assert cp["$schema"] == SIMULATION_CHECKPOINT_SCHEMA
    assert cp["checkout_root"] == str(checkout.resolve())
    assert cp["target"]["project_identity"] == manifest.document["target"]["project_identity"]
    assert cp["target"]["revision"] == manifest.document["target"]["revision"]
    assert wl["run_cwd"] == {"kind": "own", "configured": "work", "cwd": "sub"}
    assert wl["trace"] is True and wl["eda"] == {"kind": "icarus", "version": "12"}
    assert wl["runtime_inputs"] == [{"path": "stim.hex", "sha256": "sha256:" + "b" * 64}]
    assert wl["source_recipe"]["sources"] == [
        {"path": "rtl/dut.sv", "sha256": "sha256:" + "c" * 64}
    ]
    assert wl["source_recipe"]["pre_sim_commands"] == ["echo pre_sim_setup"]
    assert wl["build_recipe"]["eda_tool"] == "icarus"
    items = cast(list[dict[str, Any]], cp["work_items"])
    assert items[0]["selection"] == {"kind": "named", "names": ["alpha"]}
    assert (items[0]["test_runs"][0]["variant"], items[0]["test_runs"][0]["seed"]) == ("fast", 42)
    states = cast(list[dict[str, Any]], cp["work_item_states"])
    assert [i["result"]["state"] for i in states] == [
        "completed",
        "timeout",
        "crash",
        "completed",
        "setup_error",
        "completed",
    ]
    assert [i["result"]["grade"] for i in states] == [
        "pass",
        "fail",
        "error",
        "inconclusive",
        "error",
        "fail",
    ]
    obs5 = [(o["test"], o["functional"]) for o in states[5]["result"]["observations"]]
    assert obs5 == [("cocotb_a", "pass"), ("cocotb_b", "fail")]


def test_dashboard_complete_remains_false_until_final_publication(tmp_path: Path) -> None:
    """AC3: Dashboard ``complete`` stays false through execution until final projection + coverage reference."""
    plan, target = support._coverage_simulation_record_plan(tmp_path)
    inv = tmp_path / "reports/sim/1"
    tdir = record_reports.target_report_directory(inv, "sim_0")
    sim_json = tdir / "simulation.json"
    exec_ = coverage_execution.CoverageAggregateExecutor(
        plans={target.handle.identity: target},
        execution_factory=lambda _p, _o, _c: test_coverage_transaction.NativeExecution(),
    )
    req = _req(tmp_path, inv, plan.manifest)
    run = SimRun(invocation=inv, ended_at="2026-09-01T10:30:05Z")
    rec = coordinator.SimulationRecord(exec_)

    rec.publish_new(req)
    assert sim_json.is_file(), "simulation.json must be published before launch"
    assert _read_json(sim_json)["complete"] is False
    assert finished_coverage_records(tmp_path, (run,)) == ()

    outcome = rec.run(req)
    mid = _read_json(sim_json)
    assert (tdir / "coverage.json").is_file() and mid["complete"] is False
    assert mid["checkpoint"]["coverage_reference"] is None
    assert finished_coverage_records(tmp_path, (run,)) == ()

    acceptance.publish_simulation_record_projections((outcome,))
    final = _read_json(sim_json)
    assert final["complete"] is True
    assert final["coverage_record"]["kind"] == "coverage_record_reference"
    assert final["checkpoint"]["coverage_reference"] == final["coverage_record"]
    assert projection.decode_simulation_projection(final, coverage_expected=True).document[
        "complete"
    ]
    assert len(finished_coverage_records(tmp_path, (run,))) == 1


def test_checkpoint_fault_injection_before_and_after_atomic_replacement(tmp_path: Path) -> None:
    """AC4: Interruption before or after atomic checkpoint replacement leaves a valid checkpoint and resumes."""
    for boundary in ("before:simulation_checkpoint", "after:simulation_checkpoint"):
        for hit_on in (1, 2):  # 1 = record_active_attempt, 2 = record_result
            root = tmp_path / f"{boundary.replace(':', '_')}_{hit_on}"
            checkout, inv = root / "repo", root / "reports/sim/1"
            manifest = support._manifest_for(("reset", "count"))
            sim_json = _sim_path(inv, manifest)
            rec = coordinator.SimulationRecord(
                _CallbackExecutor(_pass), work_item_request=lambda *_a: None
            )
            req = _req(checkout, inv, manifest)
            rec.publish_new(req)
            assert sim_json.is_file(), "initial simulation.json checkpoint must exist"
            from booley.flows.sim.record import recover_simulation_checkpoint

            seen = 0

            def crash_at(name: str, expected: str = boundary, target: int = hit_on) -> None:
                nonlocal seen
                if name == expected:
                    seen += 1
                    if seen == target:
                        raise _InjectedCrash(expected)

            with fault_point_support.inject_faults(crash_at), pytest.raises(_InjectedCrash):
                rec.run(req)
            after = recover_simulation_checkpoint(sim_json)
            assert after.complete is False
            if hit_on == 1:
                assert (
                    (after.interrupted == () and len(after.pending) == 2)
                    if boundary.startswith("before")
                    else len(after.interrupted) == 1
                )
            else:
                assert (
                    (len(after.completed) == 0 and len(after.interrupted) == 1)
                    if boundary.startswith("before")
                    else len(after.completed) == 1
                )
            assert rec.run(req).complete is True
            done = recover_simulation_checkpoint(sim_json)
            assert len(done.completed) == 2 and done.interrupted == () and done.pending == ()


def _stress_writer_concurrency(sdir: Path, manifest, checkout: Path, srec) -> None:
    from booley.flows.sim.record import SimulationCheckpointWriter, recover_simulation_checkpoint

    (sdir / "record").mkdir(parents=True)
    writer = SimulationCheckpointWriter.open(sdir, manifest, checkout_root=checkout)
    writer.publish_initial()
    results = [
        (i.work_item_id, model.SimulationResult(i.result))
        for i in srec.items
        if i.result is not None
    ]
    barrier = threading.Barrier(len(results), timeout=hang_guard_s())
    errors: list[Exception] = []

    def worker(wid: str, res: model.SimulationResult) -> None:
        try:
            barrier.wait()
            writer.record_result(wid, res)
        except (OSError, ValueError, RuntimeError, threading.BrokenBarrierError) as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=pair) for pair in results]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=hang_guard_s())
        assert not t.is_alive()
    assert not errors
    assert recover_simulation_checkpoint(sdir / "simulation.json").completed == srec.completed


def test_concurrent_work_item_completions_preserve_every_checkpoint(tmp_path: Path) -> None:
    """AC4: Concurrent work-item completions serialize through one writer without losing any checkpoint."""
    checkout, inv = tmp_path / "repo", tmp_path / "reports/sim/1"
    names = ("t0", "t1", "t2", "t3")
    manifest = support._manifest_for(names)
    sim_json = _sim_path(inv, manifest)
    tdir = sim_json.parent
    slots = SlotStore(tmp_path / "slots")
    outer = support._outer_claim(slots)
    try:
        rec = coordinator.SimulationRecord(
            _CallbackExecutor(_pass), work_item_request=lambda *_a: None
        )
        outcome = rec.run(
            _req(checkout, inv, manifest, admission=support._managed(slots, outer, holders=4))
        )
    finally:
        slots.release(outer)

    assert outcome.complete is True and sim_json.is_file(), "simulation.json must exist after run"
    from booley.flows.sim.record import recover_simulation_checkpoint

    st = bundle_store.SimulatorBundleStore(tdir / "record")
    srec = recovery_of(st)
    recovered = recover_simulation_checkpoint(sim_json)
    assert recovered.completed == srec.completed and len(recovered.completed) == len(names)
    assert recovered.interrupted == () and recovered.pending == ()
    assert not list(tdir.glob(".*.tmp"))
    _stress_writer_concurrency(tmp_path / "stress", manifest, checkout, srec)


def test_full_rewrite_latency_benchmark_at_workload_ceiling(tmp_path: Path) -> None:
    """AC6: Measure full-rewrite latency at (MAX_WORK_ITEMS=1_000, MAX_OBSERVATIONS=4_000) and near MANIFEST_MAX_BYTES."""
    checkout, inv = tmp_path / "repo", tmp_path / "reports/sim/1"
    doc = codec_support._manifest()
    doc.pop("fingerprints")
    tgt = cast(dict[str, Any], doc["target"])
    vid = cast(list[dict[str, Any]], doc["build_variants"])[0]["build_variant_id"]
    rdir = {
        "configured": "runs/{test}/{attempt}",
        "kind": "templated",
        "collision_template": "runs/test/attempt",
    }
    per = codec.MAX_OBSERVATIONS // codec.MAX_WORK_ITEMS
    sel_runs = codec_support._selection_test_runs
    doc["planning_disclosures"] = [f"d{i:04d}:" + "x" * 1000 for i in range(12_000)]
    doc["work_items"] = [
        _item(
            i, tgt, vid, "ordinary_hdl", {"kind": "named", "names": list(ns)}, sel_runs(ns), rdir
        )
        for i in range(codec.MAX_WORK_ITEMS)
        for ns in (tuple(f"t{i}_{j}" for j in range(per)),)
    ]
    manifest = planning.finalize_manifest(doc)
    manifest_size = len(codec.canonical_json_bytes(manifest.document))
    assert 12 * 1024 * 1024 < manifest_size < codec.MANIFEST_MAX_BYTES
    sim_json = _sim_path(inv, manifest)
    coordinator.SimulationRecord().publish_new(_req(checkout, inv, manifest))
    assert sim_json.is_file(), "initial simulation.json checkpoint must be published at ceiling"

    from booley.flows.sim.record import (
        CHECKPOINT_MAX_BYTES,
        CheckpointWorkItemRecovery,
        SimulationCheckpointWriter,
        recover_simulation_checkpoint,
    )

    items = cast(tuple[Mapping[str, Any], ...], manifest.document["work_items"])
    aid = "11111111-1111-4111-8111-111111111111"
    w_sha = cast(Mapping[str, str], manifest.document["fingerprints"])["workload_sha256"]
    base: dict[str, object] = {
        "$schema": codec.RESULT_SCHEMA,
        "simulation_record_id": manifest.document["simulation_record_id"],
        "manifest_sha256": planning.manifest_digest(manifest),
        "workload_sha256": w_sha,
        "attempt_id": aid,
        "attempt_ordinal": 1,
        "producer_invocation_id": 1,
        "state": "completed",
        "build_result": {
            "path": "a/b.json",
            "bytes": 1,
            "sha256": "sha256:" + "a" * 64,
            "kind": "bundle_build_result",
            "owner": aid,
            "build_attempt_id": aid,
        },
        "bundle_id": None,
        "finished_at": "2026-09-01T10:30:01Z",
        "elapsed_seconds": 0.01,
        "bundle_verification": None,
        "runtime_inputs": [],
        "grade": "pass",
        "diagnostics": [],
        "evidence": [],
    }

    def synth(it: Mapping[str, Any]) -> model.SimulationResult:
        obs = [
            _obs(r["test"], r["name"])
            for r in cast(tuple[Mapping[str, Any], ...], it["test_runs"])
        ]
        return model.SimulationResult(
            base | {"work_item_id": it["work_item_id"], "observations": obs}
        )

    pre = tuple(
        CheckpointWorkItemRecovery(
            cast(str, i["work_item_id"]), "complete", 1, result=synth(i).document
        )
        for i in items[:-5]
    )
    writer = SimulationCheckpointWriter.open(
        sim_json.parent, manifest, checkout_root=checkout, recovery_items=pre
    )
    latencies: list[float] = []
    for it in items[-5:]:
        res, t0 = synth(it), time.perf_counter()
        writer.record_result(cast(str, it["work_item_id"]), res)
        latencies.append((time.perf_counter() - t0) * 1000.0)

    size = sim_json.stat().st_size
    rec = recover_simulation_checkpoint(sim_json)
    obs_total = sum(
        len(cast(list[object], i.result["observations"])) for i in rec.items if i.result
    )
    assert size <= CHECKPOINT_MAX_BYTES and max(latencies) < scaled(5000.0)
    assert len(rec.completed) == codec.MAX_WORK_ITEMS and obs_total == codec.MAX_OBSERVATIONS
    print(
        f"ceiling rewrite ({size / 1024:.1f} KiB): min={min(latencies):.2f}ms med={statistics.median(latencies):.2f}ms max={max(latencies):.2f}ms"
    )
    _verify_ceiling_final_projection(sim_json, per, CHECKPOINT_MAX_BYTES)


def _verify_ceiling_final_projection(sim_json: Path, per: int, limit: int) -> None:
    final_doc = _read_json(sim_json)
    final_doc["tests"] = [
        {
            "name": f"t{i // per}_{i % per}",
            "test_run": f"tr_{i}",
            "variant": None,
            "seed": None,
            "fingerprint": "sha256:" + "a" * 64,
            "passed": True,
            "cycles": 42,
            "sva_errors": 0,
            "timed_out": False,
            "execution": "completed",
            "failure_kind": "",
            "error_tail": "αβγ" if i == 0 else "",
            "log": "a.log",
            "trace": "wave.fst" if i == 0 else None,
        }
        for i in range(codec.MAX_OBSERVATIONS)
    ]
    final_doc["test_runs"] = [
        {
            "name": f"tr_{i}",
            "test": f"t{i // per}_{i % per}",
            "variant": None,
            "seed": None,
            "arguments": [],
            "env": {},
            "fingerprint": "sha256:" + "a" * 64,
            "grade": "pass",
        }
        for i in range(codec.MAX_OBSERVATIONS)
    ]
    record_reports.write_compatibility_projection(sim_json, final_doc, acceptance_committed=True)
    assert sim_json.stat().st_size <= limit
    traces = record_reports.projection_traces(sim_json)
    assert len(traces) == 1 and traces[0].path.name == "wave.fst"


def test_checkpoint_reconciliation_resume_and_retry(tmp_path: Path) -> None:
    """Initial startup and attempt retries remain idempotent."""
    from booley.flows.sim.record import recover_simulation_checkpoint

    # Idempotent run() startup after a before:simulation_checkpoint crash (no work-items/ yet).
    _assert_bootstrap_retry_after_checkpoint_crash(tmp_path)

    # Public run() retry after attempt crash and before:simulation_attempt crash clears stale owner.
    c2, i2 = tmp_path / "retry/repo", tmp_path / "retry/reports/sim/1"
    m2 = support._manifest_for(("only",))
    sim2, req2 = _sim_path(i2, m2), _req(c2, i2, m2)

    def fail_exec(_r: coordinator.WorkExecutionRequest) -> model.SimulationResult:
        raise _InjectedCrash("attempt 1")

    with pytest.raises(_InjectedCrash):
        coordinator.SimulationRecord(_CallbackExecutor(fail_exec)).run(req2)
    assert len(recover_simulation_checkpoint(sim2).interrupted_attempts) == 1

    def fail_before_attempt(name: str) -> None:
        if name == "before:simulation_attempt":
            raise _InjectedCrash(name)

    with fault_point_support.inject_faults(fail_before_attempt), pytest.raises(_InjectedCrash):
        coordinator.SimulationRecord(_CallbackExecutor(_pass)).run(req2)
    assert coordinator.SimulationRecord(_CallbackExecutor(_pass)).run(req2).complete is True
    crec2 = recover_simulation_checkpoint(sim2)
    assert crec2.items[0].attempt_count >= 2 and crec2.interrupted_attempts == {}


def _assert_bootstrap_retry_after_checkpoint_crash(tmp_path: Path) -> None:
    from booley.flows.sim.record import recover_simulation_checkpoint

    c_boot, i_boot = tmp_path / "boot/repo", tmp_path / "boot/reports/sim/1"
    m_boot = support._manifest_for(("boot",))
    sim_boot, req_boot = _sim_path(i_boot, m_boot), _req(c_boot, i_boot, m_boot)

    def fail_cp(name: str) -> None:
        if name == "before:simulation_checkpoint":
            raise _InjectedCrash(name)

    with fault_point_support.inject_faults(fail_cp), pytest.raises(_InjectedCrash):
        coordinator.SimulationRecord(_CallbackExecutor(_pass)).run(req_boot)
    assert not sim_boot.exists()
    assert coordinator.SimulationRecord(_CallbackExecutor(_pass)).run(req_boot).complete is True
    assert len(recover_simulation_checkpoint(sim_boot).completed) == 1


def test_publish_new_retry_and_mutation_lock_temp_cleanup(tmp_path: Path) -> None:
    """publish_new retry repairs a missing checkpoint; mutation_lock cleans target and record staged temps."""
    c3, i3 = tmp_path / "pub/repo", tmp_path / "pub/reports/sim/1"
    m3 = support._manifest_for(("x",))
    sim3, req3 = _sim_path(i3, m3), _req(c3, i3, m3)

    def fail_cp(name: str) -> None:
        if name == "before:simulation_checkpoint":
            raise _InjectedCrash(name)

    with fault_point_support.inject_faults(fail_cp), pytest.raises(_InjectedCrash):
        coordinator.SimulationRecord().publish_new(req3)
    assert not sim3.exists()
    coordinator.SimulationRecord().publish_new(req3)
    assert sim3.is_file()
    stale_sim = sim3.parent / ".simulation.json.0123456789abcdef.tmp"
    stale_sum = sim3.parent / "record" / ".summary.json.stale.tmp"
    stale_sim.write_text("x", encoding="utf-8")
    stale_sum.write_text("x", encoding="utf-8")
    with bundle_store.SimulatorBundleStore(sim3.parent / "record").mutation_lock():
        pass
    assert not stale_sim.exists() and not stale_sum.exists()


def test_checkpoint_decode_and_projection_guards(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Decode/projection guards, corruption warning logs, Unicode output, and byte-ceiling checks hold."""
    from booley.flows.sim.record import (
        CHECKPOINT_MAX_BYTES,
        decode_simulation_checkpoint,
        read_existing_checkpoint_payload,
    )

    assert (
        read_existing_checkpoint_payload(
            tmp_path / "missing.json", simulation_record_id="a", manifest_sha256="b"
        )
        is None
    )
    legacy = tmp_path / "legacy.json"
    legacy.write_text('{"$schema":"booley.simulation-projection/v4"}\n', encoding="utf-8")
    assert (
        read_existing_checkpoint_payload(legacy, simulation_record_id="a", manifest_sha256="b")
        is None
    )
    corrupt = tmp_path / "corrupt.json"
    corrupt.write_text("{not json", encoding="utf-8")
    with caplog.at_level("WARNING"):
        assert (
            read_existing_checkpoint_payload(
                corrupt, simulation_record_id="a", manifest_sha256="b"
            )
            is None
        )
    assert "unreadable simulation.json checkpoint" in caplog.text

    with pytest.raises(codec.SimulationRecordIntegrityError):
        decode_simulation_checkpoint({"checkpoint": {"$schema": "wrong"}, "complete": False})
    with pytest.raises(codec.SimulationRecordIntegrityError):
        decode_simulation_checkpoint(
            {"checkpoint": {"$schema": projection.SIMULATION_CHECKPOINT_SCHEMA}, "complete": "no"}
        )
    with pytest.raises(codec.SimulationRecordIntegrityError, match="required plan fields"):
        decode_simulation_checkpoint(
            {"checkpoint": {"$schema": projection.SIMULATION_CHECKPOINT_SCHEMA}, "complete": False}
        )
    valid_proj = {
        "$schema": projection.SIMULATION_PROJECTION_SCHEMA,
        "flow": "sim",
        "mode": "simulate",
        "target": "sim",
        "target_identity": "a:b:c:1#sim",
        "passed": True,
        "inconclusive": False,
        "tests": [],
        "test_runs": [],
        "simulation_record_id": "f47ac10b-58cc-4372-a567-0e02b2c3d479",
        "complete": True,
        "checkpoint": {"$schema": "bad"},
    }
    with pytest.raises(
        ValueError, match=r"unsupported Simulation projection checkpoint \$schema 'bad'"
    ):
        projection.decode_simulation_projection(valid_proj, coverage_expected=False)
    uni = tmp_path / "uni.json"
    record_reports.write_simulation_record_json(uni, {"label": "αβγ"})
    assert "αβγ" in uni.read_text(encoding="utf-8")
    with pytest.raises(ValueError, match="exceeds"):
        record_reports.write_simulation_record_json(
            tmp_path / "huge.json", {"blob": "x" * (CHECKPOINT_MAX_BYTES + 1)}
        )


def test_checkpoint_writer_rollback_and_evidence_bounds(tmp_path: Path) -> None:
    """Writer rejects unknown work items, rolls back on write failure, and bounds bulky declared_output evidence."""
    from booley.flows.sim.record import SimulationCheckpointWriter
    from booley.flows.sim.record.checkpoint import _result_doc

    checkout, inv = tmp_path / "w/repo", tmp_path / "w/reports/sim/1"
    manifest = support._manifest_for(("only",))
    sim_json = _sim_path(inv, manifest)
    coordinator.SimulationRecord().publish_new(_req(checkout, inv, manifest))
    writer = SimulationCheckpointWriter.open(sim_json.parent, manifest, checkout_root=checkout)
    with pytest.raises(codec.SimulationRecordIntegrityError, match="unknown work item"):
        writer._update_item("item:9999:missing", 1, {"state": "running"})

    wid = cast(str, manifest.document["work_items"][0]["work_item_id"])

    def fail_write(name: str) -> None:
        if name == "before:simulation_checkpoint":
            raise _InjectedCrash(name)

    with fault_point_support.inject_faults(fail_write), pytest.raises(_InjectedCrash):
        writer._update_item(wid, 1, {"state": "running"})
    assert writer._items[0]["state"] == "pending" and writer._items[0]["attempt_count"] == 0

    core_ev = {
        "base": "attempt",
        "path": "sim.log",
        "bytes": 10,
        "sha256": "sha256:" + "a" * 64,
        "kind": "simulator_log",
        "owner": "11111111-1111-4111-8111-111111111111",
    }
    bulky = [core_ev] + [
        {**core_ev, "path": f"out_{i:04d}.bin", "kind": "declared_output"} for i in range(1_000)
    ]
    bounded = _result_doc(
        {"state": "completed", "grade": "pass", "evidence": bulky, "diagnostics": []}
    )
    assert bounded["evidence"] == [core_ev] and bounded["evidence_omitted"] == 1_000
    _assert_required_evidence_and_diagnostics_retained(writer, wid, core_ev)


def _assert_required_evidence_and_diagnostics_retained(
    writer: object, wid: str, core_ev: dict[str, object]
) -> None:
    from booley.flows.sim.record import checkpoint as cp_mod

    opt_ev = [{**core_ev, "path": f"opt_{i:02d}.log", "kind": "simulator_log"} for i in range(40)]
    decl_ev = [
        {**core_ev, "path": f"out_{i:02d}.bin", "kind": "declared_output"} for i in range(5)
    ]
    req_ev = [
        {**core_ev, "path": "live.log", "kind": "live_run_log"},
        {**core_ev, "path": "wave.fst", "kind": "trace"},
        {**core_ev, "path": "cov/coverage.json", "kind": "coverage_record_manifest"},
    ]
    opt_diag = [
        {"code": "execution", "severity": "warning", "message": "x" * 200} for _ in range(30)
    ]
    req_diag = {"code": "trace_conversion", "severity": "warning", "message": "vcd->fst failed"}
    bounded = cp_mod._result_doc(
        {
            "state": "completed",
            "grade": "pass",
            "evidence": [
                "non-mapping",
                {"kind": ["unhashable"], "path": "bad.log"},
                *opt_ev,
                *decl_ev,
                *req_ev,
            ],
            "diagnostics": ["non-mapping", *opt_diag, req_diag],
        }
    )
    kept_ev = cast(list[object], bounded["evidence"])
    kept_diag = cast(list[object], bounded["diagnostics"])
    assert [e for e in kept_ev if isinstance(e, Mapping) and e in req_ev] == req_ev
    assert all(
        not (isinstance(e, Mapping) and e.get("kind") == "declared_output") for e in kept_ev
    )
    assert len(codec.canonical_json_bytes(kept_ev)) <= cp_mod._MAX_INLINE_EVIDENCE_BYTES
    assert cast(int, bounded["evidence_omitted"]) == len(opt_ev) + len(decl_ev) + 2 + len(
        req_ev
    ) - len(kept_ev)
    assert cast(int, bounded["evidence_omitted"]) > 0
    assert req_diag in kept_diag
    assert len(codec.canonical_json_bytes(kept_diag)) <= cp_mod._MAX_INLINE_DIAGNOSTICS_BYTES
    assert cast(int, bounded["diagnostics_omitted"]) == len(opt_diag) + 2 - len(kept_diag)
    assert cast(int, bounded["diagnostics_omitted"]) > 0

    all_req_ev = [
        {**core_ev, "path": f"live_{i:02d}.log", "kind": "live_run_log"} for i in range(40)
    ]
    all_req_diag = [
        {"code": "trace_conversion", "severity": "warning", "message": f"w{i}:" + "y" * 200}
        for i in range(30)
    ]
    unbounded_req = cp_mod._result_doc(
        {
            "state": "completed",
            "grade": "pass",
            "evidence": all_req_ev,
            "diagnostics": all_req_diag,
        }
    )
    assert unbounded_req["evidence"] == all_req_ev and "evidence_omitted" not in unbounded_req
    assert (
        unbounded_req["diagnostics"] == all_req_diag and "diagnostics_omitted" not in unbounded_req
    )
    mixed_over_cap = cp_mod._result_doc(
        {
            "state": "completed",
            "grade": "pass",
            "evidence": [*opt_ev[:2], *all_req_ev],
            "diagnostics": [*opt_diag[:2], *all_req_diag],
        }
    )
    assert mixed_over_cap["evidence"] == all_req_ev and mixed_over_cap["evidence_omitted"] == 2
    assert (
        mixed_over_cap["diagnostics"] == all_req_diag
        and mixed_over_cap["diagnostics_omitted"] == 2
    )

    huge_ev = [{**core_ev, "path": "x" * cp_mod.CHECKPOINT_MAX_BYTES, "kind": "live_run_log"}]
    huge_res = cp_mod._result_doc(
        {"state": "completed", "grade": "pass", "evidence": huge_ev, "diagnostics": []}
    )
    with pytest.raises(codec.SimulationRecordIntegrityError, match="byte ceiling"):
        writer._update_item(
            wid, 1, {"state": "complete", "active_attempt": None, "result": huge_res}
        )  # type: ignore[attr-defined]
    assert writer._items[0]["state"] == "pending" and writer._items[0]["attempt_count"] == 0  # type: ignore[attr-defined]


def test_publish_new_refuses_a_complete_checkpoint_free_v4_file(tmp_path: Path) -> None:
    """A complete checkpoint-free projection or unsupported v4 file is refused and left untouched."""
    checkout, inv = tmp_path / "w/repo", tmp_path / "w/reports/sim/1"
    manifest = support._manifest_for(("only",))
    sim_json = _sim_path(inv, manifest)
    req = _req(checkout, inv, manifest)

    coordinator.SimulationRecord(support._NoEdaExecutor()).run(req)
    checkpoint_free_v5 = {
        "$schema": "booley.simulation-projection/v5",
        "flow": "sim",
        "mode": "simulate",
        "target": "sim",
        "target_identity": "a:b:c:1#sim",
        "passed": True,
        "inconclusive": False,
        "tests": [{"name": "only", "passed": True}],
        "test_runs": [{"test_run_id": "tr-1", "grade": "pass"}],
        "simulation_record_id": manifest.document["simulation_record_id"],
        "complete": True,
    }
    sim_json.write_bytes((json.dumps(checkpoint_free_v5) + "\n").encode("utf-8"))
    with pytest.raises(codec.SimulationRecordIntegrityError, match="no versioned checkpoint"):
        coordinator.SimulationRecord(support._NoEdaExecutor()).run(req)

    raw = sim_json.read_bytes()
    with pytest.raises(codec.SimulationRecordIntegrityError, match="no versioned checkpoint"):
        coordinator.SimulationRecord().publish_new(req)
    assert sim_json.read_bytes() == raw

    v4_doc = {**checkpoint_free_v5, "$schema": "booley.simulation-projection/v4"}
    sim_json.write_bytes((json.dumps(v4_doc) + "\n").encode("utf-8"))
    with pytest.raises(
        codec.SimulationRecordIntegrityError,
        match=r"unsupported simulation\.json \$schema 'booley\.simulation-projection/v4'",
    ):
        coordinator.SimulationRecord().publish_new(req)

    # An elab_only simulation.json must be rejected by publish_new.
    sim_json.write_bytes(
        json.dumps({"flow": "sim", "mode": "elab_only", "target": "sim", "passed": True}).encode()
    )
    with pytest.raises(codec.SimulationRecordIntegrityError):
        coordinator.SimulationRecord().publish_new(req)


def test_checkpoint_decode_validation_and_warning_paths(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Decoder rejects malformed item/checkpoint fields; reader warns on invalid schema or identity mismatch."""
    from booley.flows.sim.record import checkpoint as cp_mod

    plan = cp_mod._build_payload(support._manifest_for(("reset",)), tmp_path)
    states = cast(list[dict[str, object]], plan["work_item_states"])
    wid = states[0]["work_item_id"]

    def _env(items: list[dict[str, object]] | None = None, **changes: object) -> dict[str, object]:
        checkpoint = json.loads(json.dumps(plan)) | changes
        checkpoint["work_item_states"] = states if items is None else items
        return {"complete": False, "checkpoint": checkpoint}

    bad_items: list[dict[str, object]] = [
        {"work_item_id": wid, "state": "bogus", "attempt_count": 0},
        {"work_item_id": wid, "state": "pending", "attempt_count": -1},
        {"work_item_id": wid, "state": "running", "attempt_count": 1, "active_attempt": "bad"},
        {"work_item_id": wid, "state": "complete", "attempt_count": 1, "result": None},
        {"work_item_id": wid, "state": "complete", "attempt_count": 1, "result": "bad"},
        {**states[0], "work_item_id": "other"},
    ]
    for item in bad_items:
        with pytest.raises(codec.SimulationRecordIntegrityError):
            cp_mod.decode_simulation_checkpoint(_env([item]))
    with pytest.raises(codec.SimulationRecordIntegrityError):
        cp_mod.decode_simulation_checkpoint(_env(coverage_reference="bad"))
    assert cp_mod.decode_simulation_checkpoint(_env()).plan == support._manifest_for(("reset",))

    # Changing any plan area after the fact breaks the plan digest.
    for edit in (
        lambda cp: cp["target"].update(revision="other"),
        lambda cp: cp["work_items"][0].update(test_runs=[]),
        lambda cp: cp["required_suite"].update(names=["other"]),
    ):
        tampered = _env()
        edit(tampered["checkpoint"])
        with pytest.raises(codec.SimulationRecordIntegrityError, match="plan digest disagrees"):
            cp_mod.decode_simulation_checkpoint(tampered)

    # _reconcile_items must reconcile a state=="complete" entry whose result is missing.
    items_mut: list[dict[str, object]] = [
        {
            "work_item_id": "w1",
            "state": "complete",
            "attempt_count": 1,
            "active_attempt": None,
            "result": None,
        }
    ]
    rec_item = cp_mod.CheckpointWorkItemRecovery(
        "w1",
        "complete",
        1,
        None,
        {"state": "completed", "grade": "pass", "evidence": [], "diagnostics": []},
    )
    assert cp_mod._reconcile_items(items_mut, (rec_item,)) is True
    assert isinstance(items_mut[0]["result"], Mapping)

    # read_existing_checkpoint_payload warns on invalid schema and on record/digest mismatch.
    bad_schema = tmp_path / "bad_schema.json"
    bad_schema.write_text(
        json.dumps({"complete": False, "checkpoint": {"$schema": "wrong"}}), encoding="utf-8"
    )
    mismatch = tmp_path / "mismatch.json"
    mismatch.write_text(json.dumps(_env()), encoding="utf-8")
    with caplog.at_level("WARNING"):
        assert (
            cp_mod.read_existing_checkpoint_payload(
                bad_schema, simulation_record_id="r", manifest_sha256="d"
            )
            is None
        )
        assert (
            cp_mod.read_existing_checkpoint_payload(
                mismatch, simulation_record_id="other-id", manifest_sha256="other-digest"
            )
            is None
        )
    assert "Ignoring invalid simulation.json checkpoint" in caplog.text
    assert "Ignoring mismatched simulation.json checkpoint" in caplog.text
    _assert_probe_elab_only_and_invalid_paths(tmp_path, caplog)


def _assert_probe_elab_only_and_invalid_paths(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    from booley.flows.sim.record import checkpoint as cp_mod

    caplog.clear()
    with caplog.at_level("WARNING"):
        assert cp_mod.probe_simulation_checkpoint(tmp_path / "absent.json") is None
        for name, payload in (
            ("complete_v5.json", {"$schema": "booley.simulation-projection/v5", "complete": True}),
            ("elab.json", {"flow": "sim", "mode": "elab_only", "target": "sim", "passed": True}),
            (
                "elab_standalone.json",
                {"flow": "sim", "mode": "elab_only_standalone", "target": "sim", "passed": True},
            ),
        ):
            p = tmp_path / name
            p.write_bytes(json.dumps(payload).encode("utf-8"))
            assert cp_mod.probe_simulation_checkpoint(p) is None
    assert caplog.text == ""

    with pytest.raises(codec.SimulationRecordIntegrityError):
        cp_mod.probe_simulation_checkpoint(tmp_path / "elab.json", allow_elab_only=False)

    for idx, bad in enumerate(
        (
            {"$schema": projection.SIMULATION_PROJECTION_SCHEMA, "complete": False},
            {"flow": "sim", "mode": "simulate"},
            {"flow": "synth", "mode": "elab_only"},
            {"flow": "sim", "mode": "unknown"},
            {"flow": "sim", "mode": []},
            {"flow": "sim", "mode": {}},
            {"flow": "sim", "mode": "elab_only", "checkpoint": None},
            {"$schema": None, "flow": "sim", "mode": "elab_only"},
        )
    ):
        bad_path = tmp_path / f"bad_probe_{idx}.json"
        bad_path.write_bytes(json.dumps(bad).encode("utf-8"))
        with pytest.raises(codec.SimulationRecordIntegrityError):
            cp_mod.probe_simulation_checkpoint(bad_path)

    for version in ("v3", "v4"):
        retired = tmp_path / f"retired_{version}.json"
        schema = f"booley.simulation-projection/{version}"
        retired.write_bytes(json.dumps({"$schema": schema, "complete": True}).encode("utf-8"))
        with pytest.raises(
            codec.SimulationRecordIntegrityError,
            match=rf"unsupported simulation\.json \$schema '{schema}'",
        ):
            cp_mod.probe_simulation_checkpoint(retired)


def test_checkpoint_writer_ceiling_rollback_and_incomplete_acceptance_projection(
    tmp_path: Path,
) -> None:
    """Writer enforces CHECKPOINT_MAX_BYTES with rollback; acceptance keeps complete=False for incomplete outcomes."""
    from dataclasses import replace

    from booley.flows.sim.record import SimulationCheckpointWriter
    from booley.flows.sim.record import checkpoint as cp_mod

    checkout, inv = tmp_path / "w/repo", tmp_path / "w/reports/sim/1"
    manifest = support._manifest_for(("a", "b"))
    sim_json = _sim_path(inv, manifest)
    req = _req(checkout, inv, manifest)
    coordinator.SimulationRecord().publish_new(req)
    writer = SimulationCheckpointWriter.open(sim_json.parent, manifest, checkout_root=checkout)
    wid = cast(str, manifest.document["work_items"][0]["work_item_id"])

    with pytest.raises(codec.SimulationRecordIntegrityError, match="byte ceiling"):
        writer._update_item(
            wid,
            1,
            {"state": "running", "active_attempt": {"pad": "x" * cp_mod.CHECKPOINT_MAX_BYTES}},
        )
    assert writer._items[0]["state"] == "pending" and writer._items[0]["attempt_count"] == 0

    # Incomplete SimulationRecordOutcome publishes complete=False via acceptance.
    outcome = coordinator.SimulationRecord(support._NoEdaExecutor()).run(req)
    incomplete_outcome = replace(outcome, complete=False)
    acceptance.publish_simulation_record_projections((incomplete_outcome,))
    assert _read_json(sim_json)["complete"] is False


def test_resume_from_simulation_json_locks_finalizes_verifies_and_skips_completed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC1: --resume-from reads simulation.json, locks origin, verifies workload, and skips completed."""
    from booley.core.file_lock import LockContentionError
    from booley.flows.sim.flow import SimulateFlow
    from booley.flows.sim.record import resume as resume_mod
    from booley.flows.sim.request import SimRequest
    from tests.booley_checkouts_support import commit_all, init_repo, isolate_git
    from tests.flows.sim.simulation_record_boundary import (
        PASS_PROCESS,
        Launch,
        run_simulation_record_sim,
    )

    isolate_git(tmp_path, monkeypatch)
    init_repo(tmp_path)
    (tmp_path / "tracked.txt").write_bytes(b"x\n")
    commit_all(tmp_path)
    flow, targets = SimulateFlow(), {"sim": ["t0", "t1"]}

    def interrupt(launch: Launch):
        if launch.tests == ("t1",):
            raise KeyboardInterrupt("stop on second test")
        return PASS_PROCESS

    with pytest.raises(KeyboardInterrupt):
        run_simulation_record_sim(tmp_path, monkeypatch, targets, interrupt, flow=flow)

    (sim_json,) = (tmp_path / "reports").rglob("simulation.json")
    assert _read_json(sim_json)["complete"] is False

    # Frozen workload mismatch is refused before running any pending item.
    tests_toml = tmp_path / ".booley/config/tests.toml"
    saved_toml = tests_toml.read_bytes()
    tests_toml.write_bytes(b'[sim]\ntests = ["t0", "t1", "t2"]\n')
    try:
        mismatch = SimulateFlow().execute(
            SimRequest(resume_from=sim_json, work_dir=tmp_path, report_dir=tmp_path / "reports")
        )
    finally:
        tests_toml.write_bytes(saved_toml)
    assert mismatch.exit_code == 2
    assert "test suite" in mismatch.outcome.detail.get("mismatches", [])

    # Holding the origin invocation lock blocks a concurrent resume.
    validated = resume_mod.validate_resume_manifest(sim_json, project_root=tmp_path)
    with (
        coordinator.SimulationRecord().resume_origin_lock(validated),
        pytest.raises(LockContentionError),
        coordinator.SimulationRecord().resume_origin_lock(validated),
    ):
        raise AssertionError("origin lock must be exclusive")

    # Resuming from simulation.json skips completed t0 and runs only pending t1.
    resumed = run_simulation_record_sim(
        tmp_path, monkeypatch, targets, PASS_PROCESS, flow=SimulateFlow(), resume_from=sim_json
    )
    assert resumed.result.exit_code == 0, resumed.result.outcome.report_text
    assert resumed.launched == [("sim", ("t1",))]
    _assert_completed_with_t0_skipped(sim_json)
    # The origin stays: the resumed run's report names its Record and evidence.
    origin = validated.origin_invocation
    assert _run_kept(origin) is True
    # A resume made before the marker existed is found from the Record itself.
    (origin / ".resumed").unlink()
    assert _run_kept(origin) is True


def _assert_completed_with_t0_skipped(sim_json: Path) -> None:
    assert _read_json(sim_json)["complete"] is True
    states = _read_json(sim_json)["checkpoint"]["work_item_states"]
    assert [i["state"] for i in states] == ["complete", "complete"]
    assert states[0]["attempt_count"] == 1
    _assert_first_build_stays_recorded(sim_json.parents[5], sim_json)


def _assert_first_build_stays_recorded(root: Path, sim_json: Path) -> None:
    """Both results name the generation they ran on; the variant keeps the first."""
    checkpoint = _read_json(sim_json)["checkpoint"]
    t0, t1 = (item["result"]["build_generation"] for item in checkpoint["work_item_states"])
    assert t0["build_identity_key"] == t1["build_identity_key"] == UNKEYED_KEY
    assert t0 == t1  # the resume reused the build
    assert len(list(root.glob("**/build-variants/*/attempts/*/build-result.json"))) == 1
    (variant,) = {item["build_variant_id"] for item in checkpoint["work_items"]}
    assert checkpoint["build_generations"] == {variant: t0}
    pattern = f".booley/build/edalize/sim/*/g/{t0['generation']}"
    assert len(list(root.glob(pattern))) == 1


def _run_kept(run: Path) -> bool:
    """Whether the Flow-start cleanup keeps *run*, read through the folder it holds open."""
    from booley.flows.sim.flow import SimulateFlow
    from booley.flows.state_retention import _Directory  # pyright: ignore[reportPrivateUsage]

    with _Directory.open_root(run) as held:
        return SimulateFlow().report_run_kept(held)


def _resume_traced_plain_run(plain_root: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    from dataclasses import replace

    from booley.flows.sim.flow import SimulateFlow
    from tests.booley_checkouts_support import commit_all, init_repo, isolate_git
    from tests.flows.sim.simulation_record_boundary import (
        PASS_PROCESS,
        Launch,
        run_simulation_record_sim,
    )

    plain_root.mkdir()
    isolate_git(plain_root, monkeypatch)
    init_repo(plain_root)
    (plain_root / "tracked.txt").write_bytes(b"x\n")
    commit_all(plain_root)
    targets = {"sim": ["t0", "t1"]}

    def traced_pass(launch: Launch):
        trace_path = Path(launch.work.work_dir) / "trace.fst"
        trace_path.write_bytes(b"fst")
        return replace(PASS_PROCESS, stdout=f"{PASS_PROCESS.stdout}TRACE_OK: {trace_path}\n")

    def traced_interrupt(launch: Launch):
        if launch.tests == ("t1",):
            raise KeyboardInterrupt("stop before t1")
        return traced_pass(launch)

    with pytest.raises(KeyboardInterrupt):
        run_simulation_record_sim(
            plain_root, monkeypatch, targets, traced_interrupt, flow=SimulateFlow(), trace=True
        )
    (sim_json,) = (plain_root / "reports").rglob("simulation.json")
    resumed = run_simulation_record_sim(
        plain_root, monkeypatch, targets, traced_pass, flow=SimulateFlow(), resume_from=sim_json
    )
    assert resumed.result.exit_code == 0, resumed.result.outcome.report_text
    return sim_json


def test_variant_generation_entry_follows_committed_results_only(tmp_path: Path) -> None:
    """A failed write records no generation; a recovered result records its own."""
    from booley.flows.sim.record import SimulationCheckpointWriter
    from booley.flows.sim.record.checkpoint import CheckpointWorkItemRecovery

    manifest = support._manifest_for(("only",))
    item = manifest.document["work_items"][0]
    wid, variant = str(item["work_item_id"]), str(item["build_variant_id"])
    document = {"state": "completed", "grade": "pass", "evidence": [], "diagnostics": []}

    def built(name: str) -> dict[str, object]:
        return {**document, "attempt_ordinal": 1, "build_generation": {"generation": name}}

    def recorded(target: Path) -> object:
        return _read_json(target / "simulation.json")["checkpoint"]["build_generations"]

    def fail_write(name: str) -> None:
        if name == "before:simulation_checkpoint":
            raise _InjectedCrash(name)

    live = tmp_path / "live"
    live.mkdir()
    writer = SimulationCheckpointWriter.open(live, manifest, checkout_root=tmp_path)
    writer.publish_initial()
    with fault_point_support.inject_faults(fail_write), pytest.raises(_InjectedCrash):
        writer.record_result(wid, model.SimulationResult(built("lost")))
    writer.record_result(wid, model.SimulationResult(built("committed")))
    assert recorded(live) == {variant: {"generation": "committed"}}

    resumed = tmp_path / "resumed"
    resumed.mkdir()
    recovery = CheckpointWorkItemRecovery(wid, "complete", 1, None, built("recovered"))
    SimulationCheckpointWriter.open(
        resumed, manifest, checkout_root=tmp_path, recovery_items=(recovery,)
    ).publish_initial()
    assert recorded(resumed) == {variant: {"generation": "recovered"}}


def _strip_build_generations(sim_json: Path) -> None:
    """Make *sim_json* a checkpoint written before build generations were recorded."""
    document = _read_json(sim_json)
    checkpoint = document["checkpoint"]
    checkpoint.pop("build_generations", None)
    for item in checkpoint["work_item_states"]:
        if item["result"] is not None:
            item["result"].pop("build_generation", None)
    sim_json.write_text(json.dumps(document), encoding="utf-8")


def _bundle_copy_paths(target_dir: Path) -> list[Path]:
    """Where an older coverage record kept a copy of each artifact its bundle inventory names."""
    manifests = (target_dir / "record").glob("build-variants/*/attempts/*/evidence/bundle.json")
    return [
        manifest.parent.parent / artifact["path"]
        for manifest in manifests
        for artifact in _read_json(manifest)["artifacts"]
    ]


@pytest.mark.parametrize("pre_change", [False, True], ids=["current", "pre-change"])
def test_dashboard_and_measurement_preserve_fields_after_simulation_json_cutover(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pre_change: bool
) -> None:
    """AC4: Dashboard waveform/specialist views and Measurement metrics preserve fields and fractions."""
    from booley.flows.metric_declarations import MetricsUnavailableError
    from booley.flows.sim.flow import SimulateFlow
    from booley.flows.sim.metrics import sim_table_metrics, simulation_flow_metrics
    from booley.flows.sim.request import SimRequest
    from tests.flows.sim.test_sim_flow_metrics import _coverage_outcome, _MixedCoverageExecution

    sim_json = _resume_traced_plain_run(tmp_path / "plain", monkeypatch)
    if pre_change:
        _strip_build_generations(sim_json)
    assert sorted(t.test for t in record_reports.projection_traces(sim_json)) == ["t0", "t1"]

    cov_root = tmp_path / "cov"
    cov_root.mkdir()
    outcome, _detail = _coverage_outcome(cov_root, monkeypatch, _MixedCoverageExecution(cycles=40))
    cov_inv = cov_root / "reports/sim/1"
    copies = _bundle_copy_paths(cov_inv / "targets/sim_0")
    assert copies
    if pre_change:
        _strip_build_generations(cov_inv / "targets/sim_0/simulation.json")
        for copy in copies:  # the older layout: the image copied beside the bundle manifest
            copy.unlink(missing_ok=True)
            copy.write_bytes(b"copied")
    else:
        assert not any(copy.exists() for copy in copies)
    run = SimRun(invocation=cov_inv, ended_at="2026-09-01T10:30:05Z")
    assert len(finished_coverage_records(cov_root, (run,))) == 1
    assert simulation_flow_metrics(outcome).plain["toggle_coverage"] == 200 / 3
    assert sim_table_metrics(outcome).per_test == {"cycle_count": {"reset@1": 40, "wrap@1": 40}}

    cov_sim = cov_inv / "targets/sim_0/simulation.json"
    doc = _read_json(cov_sim)
    doc["complete"] = False
    cov_sim.write_text(json.dumps(doc), encoding="utf-8")
    with pytest.raises(MetricsUnavailableError, match="Coverage Record could not be read"):
        simulation_flow_metrics(outcome)
    assert finished_coverage_records(cov_root, (run,)) == ()
    assert (
        SimulateFlow()
        .execute(
            SimRequest(resume_from=cov_sim, work_dir=cov_root, report_dir=cov_root / "reports")
        )
        .exit_code
        == 2
    )


def _assert_checkpoint_helper_guards(
    st: bundle_store.SimulatorBundleStore,
    manifest: model.SimulationRecordManifest,
    cov_st: bundle_store.SimulatorBundleStore,
    cov_manifest: model.SimulationRecordManifest,
) -> None:
    from dataclasses import replace as dc_replace

    final = coordinator._recover_final_checkpoint(st, manifest)
    by_id = {
        item["work_item_id"]: item
        for item in cast(tuple[dict[str, object], ...], manifest.document["work_items"])
    }
    consumed, observations = coordinator.collected_result_facts(st, final, by_id)
    assert len(consumed) == 2 and len(observations) == 2

    cov_final = coordinator._recover_final_checkpoint(cov_st, cov_manifest)
    cov_wid, cov_res = coordinator._committed_coverage_result(cov_final, cov_manifest)
    cov_dir = coordinator.coverage_attempt_directory(cov_st, cov_wid, cov_res)
    assert cov_dir.is_dir()

    bad_item = dc_replace(
        final.items[0], result={**cast(dict[str, object], final.items[0].result), "grade": "bogus"}
    )
    with pytest.raises(codec.SimulationRecordIntegrityError, match="grade is invalid"):
        coordinator._checkpoint_grade(dc_replace(final, items=(bad_item, final.items[1])))
    for bad_cov in (
        {**cov_res, "attempt_ordinal": True},
        {**cov_res, "attempt_ordinal": "1"},
        {**cov_res, "attempt_id": ""},
        {**cov_res, "attempt_id": 123},
    ):
        with pytest.raises(codec.SimulationRecordIntegrityError, match="Simulation Attempt"):
            coordinator.coverage_attempt_directory(cov_st, cov_wid, bad_cov)
    rec = coordinator.SimulationRecord()
    nested = cov_dir / "coverage-record/coverage.json"
    for bad_pub in (
        {**cov_res, "producer_invocation_id": True},
        {**cov_res, "producer_invocation_id": "1"},
        {**cov_res, "attempt_id": 99},
    ):
        with pytest.raises(codec.SimulationRecordIntegrityError):
            rec._publish_coverage_reference(cov_st, cov_manifest, cov_wid, bad_pub, nested)


def test_coordinator_final_recovery_coverage_and_facts_read_the_checkpoint(tmp_path: Path) -> None:
    """AC1: Final recovery, coverage lookup, and facts read simulation.json."""
    checkout, inv = tmp_path / "repo", tmp_path / "reports/sim/1"
    manifest = support._manifest_for(("alpha", "beta"))
    sim_json = _sim_path(inv, manifest)
    tdir = sim_json.parent
    st = bundle_store.SimulatorBundleStore(tdir / "record")
    req = _req(checkout, inv, manifest)

    def stop_on_second(r: coordinator.WorkExecutionRequest) -> model.SimulationResult:
        selection = cast(dict[str, Any], r.work_item["selection"])
        if tuple(selection["names"]) == ("beta",):
            raise _InjectedCrash("stop before beta")
        return _pass(r)

    with pytest.raises(_InjectedCrash):
        coordinator.SimulationRecord(_CallbackExecutor(stop_on_second)).run(req)
    outcome = coordinator.SimulationRecord(_CallbackExecutor(_pass)).run(req)
    assert outcome.complete is True and outcome.aggregate_grade == "pass"
    assert outcome.manifest == manifest and outcome.target_root == tdir
    consumed = cast(list[dict[str, Any]], outcome.acceptance_facts.document["consumed_results"])
    assert len(consumed) == 2
    assert all(entry["result"]["path"] == "targets/sim/simulation.json" for entry in consumed)

    cov_root = tmp_path / "cov"
    cov_root.mkdir()
    cov_plan, cov_target = support._coverage_simulation_record_plan(cov_root)
    cov_inv = cov_root / "reports/sim/1"
    cov_exec = coverage_execution.CoverageAggregateExecutor(
        plans={cov_target.handle.identity: cov_target},
        execution_factory=lambda _p, _o, _c: test_coverage_transaction.NativeExecution(),
    )
    cov_req = _req(cov_root, cov_inv, cov_plan.manifest)
    cov_rec = coordinator.SimulationRecord(cov_exec)
    cov_rec.run(cov_req)
    cov_st = bundle_store.SimulatorBundleStore(
        record_reports.target_report_directory(cov_inv, "sim_0") / "record"
    )
    cov_outcome = cov_rec.run(cov_req)
    assert cov_outcome.complete is True and cov_outcome.coverage_reference is not None

    _assert_checkpoint_helper_guards(st, manifest, cov_st, cov_plan.manifest)


def test_checkpoint_result_doc_retains_error_diagnostics_on_overflow() -> None:
    warnings = [
        {"severity": "warning", "code": "execution", "pointer": "", "message": "w" * 400}
        for _ in range(30)
    ]
    error = {"severity": "error", "code": "oom_kill", "pointer": "", "message": "OOM-killed"}
    doc = checkpoint._result_doc({"diagnostics": [*warnings, error], "evidence": []})
    assert error in cast(list[object], doc["diagnostics"])
    assert cast(int, doc["diagnostics_omitted"]) > 0
