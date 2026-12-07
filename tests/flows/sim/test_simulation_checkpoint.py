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
    codec,
    coordinator,
    coverage_execution,
    model,
    planning,
    projection,
    store,
    store_records,
)
from booley.flows.test_runs import build_test_run, discovered_test_run, test_run_document
from booley.harness.dashboard.specialist_form import SimRun, finished_coverage_records
from booley.runtime.job_slots import SlotStore
from tests.flows.sim import fault_point_support, test_coverage_transaction
from tests.flows.sim import simulation_record_test_support as support
from tests.flows.sim import test_simulation_record_manifest_codec as codec_support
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
    bdir = req.attempt_directory / "private-build"
    bdir.mkdir(exist_ok=True)
    _, batt, bres, res = support._NoEdaExecutor().documents(req)
    req.store.publish_build_attempt(bdir, batt)
    req.store.publish_build_result(bdir, bres)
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
    return codec.decode_simulation_result(codec.canonical_json_bytes(doc))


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
        assert init["complete"] is False and cp["$schema"] == "booley.simulation-checkpoint/v1"
        assert cp["checkout_root"] == str(checkout.resolve())
        assert [i["state"] for i in cp["work_items"]] == ["pending", "pending"]
        assert all(i["active_attempt"] is None for i in cp["work_items"])
        rec.run(req)
    finally:
        slots.release(outer)

    assert len(snaps) == 2
    for wid, cid, doc in snaps:
        assert doc["complete"] is False and isinstance(cid, str) and cid
        (entry,) = [i for i in doc["checkpoint"]["work_items"] if i["work_item_id"] == wid]
        assert (
            entry["state"],
            entry["attempt_count"],
            entry["active_attempt"]["child_execution_id"],
        ) == ("running", 1, cid)
    final_items = _read_json(sim_json)["checkpoint"]["work_items"]
    assert [i["state"] for i in final_items] == ["complete", "complete"] and all(
        i["active_attempt"] is None for i in final_items
    )


def _mixed_manifest():
    doc = codec_support._manifest()
    doc.pop("fingerprints")
    wl = cast(dict[str, Any], doc["workload"])
    wl["trace"] = True
    wl["run_cwd"] = {"kind": "own", "configured": "work", "cwd": "sub"}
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
        3: ("completed", _obs("delta", rn, "completed", None, "inconclusive", "dirty", "sva")),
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
        CheckpointWorkItemRecovery,
        decode_simulation_checkpoint,
        recover_simulation_checkpoint,
    )

    rec = recover_simulation_checkpoint(sim_json)
    assert isinstance(rec, CheckpointRecovery)
    assert isinstance(rec.items[0], CheckpointWorkItemRecovery)
    assert decode_simulation_checkpoint(_read_json(sim_json)).completed == rec.completed
    cp = rec.document
    assert cp["$schema"] == SIMULATION_CHECKPOINT_SCHEMA
    assert cp["checkout_root"] == str(checkout.resolve())
    assert cp["target"]["project_identity"] == manifest.document["target"]["project_identity"]
    assert cp["target"]["revision"] == manifest.document["target"]["revision"]
    assert cp["workload"]["run_cwd"] == {"kind": "own", "configured": "work", "cwd": "sub"}
    assert cp["workload"]["trace"] is True
    assert cp["workload"]["source_recipe"]["pre_sim_commands"] == ["echo pre_sim_setup"]
    tr0 = cp["work_items"][0]["test_runs"][0]
    assert (tr0["variant"], tr0["seed"]) == ("fast", 42)
    items = cast(list[dict[str, Any]], cp["work_items"])
    assert [i["result"]["state"] for i in items] == [
        "completed",
        "timeout",
        "crash",
        "completed",
        "completed",
    ]
    assert [i["result"]["grade"] for i in items] == ["pass", "fail", "error", "fail", "fail"]
    obs4 = [(o["test"], o["functional"]) for o in items[4]["result"]["observations"]]
    assert obs4 == [("cocotb_a", "pass"), ("cocotb_b", "fail")]


def test_dashboard_complete_remains_false_until_final_publication(tmp_path: Path) -> None:
    """AC3: Dashboard ``complete`` stays false through execution until final projection + coverage reference."""
    plan, target = support._coverage_simulation_record_plan(tmp_path)
    inv = tmp_path / "reports/sim/1"
    tdir = record_reports.target_report_directory(inv, "sim_0")
    sim_json = tdir / "simulation.json"
    exec_ = coverage_execution.CoverageAggregateExecutor(
        plans={target.handle.identity: target},
        execution_factory=lambda _p, _o, _c, _a: test_coverage_transaction.NativeExecution(),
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
        root = tmp_path / boundary.replace(":", "_")
        checkout, inv = root / "repo", root / "reports/sim/1"
        manifest = support._manifest_for(("reset", "count"))
        sim_json = _sim_path(inv, manifest)
        rec = coordinator.SimulationRecord(
            _CallbackExecutor(_pass), work_item_request=lambda *_a: None
        )
        req = _req(checkout, inv, manifest)
        rec.publish_new(req)
        assert sim_json.is_file(), "initial simulation.json checkpoint must exist"
        tripped = False

        def crash_once(name: str, expected: str = boundary) -> None:
            nonlocal tripped
            if name == expected and not tripped:
                tripped = True
                raise _InjectedCrash(expected)

        with fault_point_support.inject_faults(crash_once), pytest.raises(_InjectedCrash):
            rec.run(req)
        assert tripped
        from booley.flows.sim.record import recover_simulation_checkpoint

        after = recover_simulation_checkpoint(sim_json)
        assert after.complete is False
        if boundary.startswith("before"):
            assert after.interrupted == () and len(after.pending) == 2
        else:
            assert len(after.interrupted) == 1
        assert rec.run(req).complete is True
        done = recover_simulation_checkpoint(sim_json)
        assert len(done.completed) == 2 and done.interrupted == () and done.pending == ()


def _stress_writer_concurrency(
    sdir: Path, manifest, manifest_bytes: bytes, checkout: Path, srec
) -> None:
    from booley.flows.sim.record import SimulationCheckpointWriter, recover_simulation_checkpoint

    (sdir / "record").mkdir(parents=True)
    mpath = sdir / "record/manifest.json"
    mpath.write_bytes(manifest_bytes)
    writer = SimulationCheckpointWriter.open(
        sdir, manifest, manifest_path=mpath, checkout_root=checkout
    )
    writer.publish_initial()
    results = [(i.work_item_id, i.result) for i in srec.items if i.result is not None]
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
    assert recover_simulation_checkpoint(sdir / "simulation.json").completed == srec.complete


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

    st = store.SimulationRecordStore(tdir / "record")
    srec = st.scan(manifest)
    recovered = recover_simulation_checkpoint(sim_json)
    assert recovered.completed == srec.complete and len(recovered.completed) == len(names)
    assert recovered.interrupted == () and recovered.pending == ()
    assert not list(tdir.glob(".*.tmp"))
    _stress_writer_concurrency(
        tmp_path / "stress", manifest, st.manifest_path.read_bytes(), checkout, srec
    )


def test_recovery_parity_between_simulation_json_and_existing_store(tmp_path: Path) -> None:
    """AC5: ``simulation.json`` checkpoint recovery matches ``SimulationRecordStore.scan`` across states."""
    checkout, inv = tmp_path / "repo", tmp_path / "reports/sim/1"
    manifest = support._manifest_for(("done", "interrupted", "pending"))
    sim_json = _sim_path(inv, manifest)

    def crash_second(r: coordinator.WorkExecutionRequest) -> model.SimulationResult:
        if r.work_item["ordinal"] == 1:
            raise _InjectedCrash("mid-attempt crash")
        return _pass(r)

    with pytest.raises(_InjectedCrash):
        coordinator.SimulationRecord(_CallbackExecutor(crash_second)).run(
            _req(checkout, inv, manifest)
        )
    assert sim_json.is_file(), "simulation.json must exist for recovery parity check"
    from booley.flows.sim.record import recover_simulation_checkpoint

    st = store.SimulationRecordStore(sim_json.parent / "record")
    srec = st.scan(manifest)
    sint, crec = st.interrupted_attempts(srec), recover_simulation_checkpoint(sim_json)
    assert (crec.completed, crec.interrupted, crec.pending) == (
        srec.complete,
        srec.interrupted,
        srec.pending,
    )
    assert set(crec.interrupted_attempts) == set(sint)
    for wid, satt in sint.items():
        for k in ("attempt_id", "attempt_ordinal", "child_execution_id"):
            assert crec.interrupted_attempts[wid][k] == satt[k]
    for ci, si in zip(crec.items, srec.items, strict=True):
        assert (ci.work_item_id, ci.state, ci.attempt_count) == (
            si.work_item_id,
            si.state,
            si.attempt_count,
        )
        if si.result is not None:
            assert ci.result is not None
            assert (ci.result["grade"], ci.result["state"]) == (
                si.result.document["grade"],
                si.result.document["state"],
            )
            assert len(cast(list[object], ci.result["observations"])) == len(
                cast(tuple[object, ...], si.result.document["observations"])
            )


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
    doc["work_items"] = [
        _item(
            i, tgt, vid, "ordinary_hdl", {"kind": "named", "names": list(ns)}, sel_runs(ns), rdir
        )
        for i in range(codec.MAX_WORK_ITEMS)
        for ns in (tuple(f"t{i}_{j}" for j in range(per)),)
    ]
    manifest = planning.finalize_manifest(doc)
    sim_json = _sim_path(inv, manifest)
    coordinator.SimulationRecord().publish_new(_req(checkout, inv, manifest))
    assert sim_json.is_file(), "initial simulation.json checkpoint must be published at ceiling"

    from booley.flows.sim.record import (
        CHECKPOINT_MAX_BYTES,
        CheckpointWorkItemRecovery,
        SimulationCheckpointWriter,
        recover_simulation_checkpoint,
    )

    st = store.SimulationRecordStore(sim_json.parent / "record")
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
        return codec.decode_simulation_result(
            codec.canonical_json_bytes(
                base | {"work_item_id": it["work_item_id"], "observations": obs}
            )
        )

    pre = tuple(
        CheckpointWorkItemRecovery(
            cast(str, i["work_item_id"]), "complete", 1, result=synth(i).document
        )
        for i in items[:-5]
    )
    writer = SimulationCheckpointWriter.open(
        sim_json.parent,
        manifest,
        manifest_path=st.manifest_path,
        checkout_root=checkout,
        recovery_items=pre,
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
    record_reports.write_compatibility_projection(
        sim_json, _read_json(sim_json), acceptance_committed=True
    )
    assert sim_json.stat().st_size <= CHECKPOINT_MAX_BYTES
    assert record_reports.projection_traces(sim_json) == ()
    assert len(codec.canonical_json_bytes(manifest.document)) < codec.MANIFEST_MAX_BYTES
