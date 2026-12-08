"""Public inspection and corrupt-record readers of Simulation Records."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
from collections.abc import Mapping
from pathlib import Path
from typing import cast

import pytest

from booley.flows.sim.record import (
    SimulationRecordWorkItemError,
    authenticate_work_item,
    collect_pre_sim_firings,
)
from booley.flows.sim.record.codec import SimulationRecordIntegrityError, canonical_json_bytes
from booley.flows.sim.record.planning import manifest_digest
from booley.flows.sim.record.store import SimulationRecordStore
from tests.conftest import symlink_or_skip
from tests.flows.sim.simulation_record_test_support import (
    _completed,
    _executor,
    _forge_firing_identity,
    _hook_publication_request,
    _manifest_for,
    _maximum_hook_selection_manifest,
    _observe_pre_sim_reads,
    _publish_request_hook,
    _request,
)


def test_public_simulation_record_inspection_returns_typed_evidence_without_writes(
    tmp_path: Path,
) -> None:
    completed = _completed(tmp_path)
    completed.store.regenerate_summary()
    before = {
        path: (path.read_bytes(), path.stat().st_mtime_ns)
        for path in completed.store.root.rglob("*")
        if path.is_file()
    }

    evidence = authenticate_work_item(completed.store.manifest_path, completed.item_id)

    assert evidence.manifest_path == completed.store.manifest_path
    assert evidence.manifest_sha256 == completed.store.manifest_sha256()
    assert evidence.work_item_id == completed.item_id
    assert evidence.work_item["work_item_id"] == completed.item_id
    assert evidence.result.document["work_item_id"] == completed.item_id
    assert {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in before} == before


def test_public_work_item_authentication_rejects_unknown_and_unfinished_items(
    tmp_path: Path,
) -> None:
    store = SimulationRecordStore(tmp_path / "record")
    store.publish_manifest(_manifest_for(("smoke",)))
    item = cast(tuple[Mapping[str, object], ...], store.load_manifest().document["work_items"])[0]
    work_item_id = cast(str, item["work_item_id"])

    with pytest.raises(SimulationRecordWorkItemError, match="no exact terminal"):
        authenticate_work_item(store.manifest_path, "item:9999:0000000000000000")
    with pytest.raises(SimulationRecordWorkItemError, match="no exact terminal"):
        authenticate_work_item(store.manifest_path, work_item_id)


def test_public_work_item_authentication_reads_a_hard_linked_record(tmp_path: Path) -> None:
    completed = _completed(tmp_path)
    result_path = next(completed.store.root.glob("work-items/*/result.json"))
    os.link(result_path, tmp_path / "alias.json")

    evidence = authenticate_work_item(completed.store.manifest_path, completed.item_id)

    assert evidence.result.document["work_item_id"] == completed.item_id


@pytest.mark.timeout(180)
def test_maximum_selection_uses_large_sidecar_and_bounded_report_preview(tmp_path):
    from booley.flows.sim.execution.contract import PreSimEvidence

    # Private seam: the per-record ``test_names[:8]`` cut and the 16 MiB sidecar have no public
    # entry below a full ``SimulateFlow`` run of 4,000 Tests.
    from booley.flows.sim.pre_sim_presentation import pre_sim_projection
    from booley.flows.sim.record.coordinator import publish_pre_sim_firing

    names = tuple(f"test{index:04d}" + "x" * 504 for index in range(4000))

    manifest, _disclosures = _maximum_hook_selection_manifest(names)
    invocation = tmp_path / "reports/1"
    store = SimulationRecordStore(invocation / "targets/sim/record")
    store.publish_manifest(manifest)
    item = manifest.document["work_items"][0]
    request = _request(store, manifest, item, tmp_path, invocation=1, checkpointed=True)
    _executor(tmp_path / "build", {}).prepare_attempt(request)
    evidence = PreSimEvidence(
        ("true",),
        names,
        "passed",
        0.1,
        returncode=0,
        stdout_tail="s" * 8192,
        stderr_tail="e" * 8192,
    )
    reference = publish_pre_sim_firing(request, evidence)
    assert 1024 * 1024 < reference["bytes"] < 16 * 1024 * 1024
    assert len(canonical_json_bytes(reference)) < 1024
    firings = collect_pre_sim_firings(store.root.parent / "simulation.json")
    assert firings[0].document["test_names"] == names
    detail, _card = pre_sim_projection(
        {f.key: f for f in firings}, frozenset(f.key for f in firings), invocation
    )
    assert len(json.dumps(detail["pre_sim_runs"]).encode()) <= 16 * 1024
    assert detail["pre_sim_runs"][0]["test_count"] == 4000
    assert len(detail["pre_sim_runs"][0]["test_names"]) == 8


@pytest.fixture
def pre_sim_record(tmp_path, monkeypatch):
    """A successful run with one Pre-Sim firing: its invocation directory and outcome."""
    from tests.flows.sim.test_endpoint_record_lifecycle import _successful_pre_sim_record

    return _successful_pre_sim_record(tmp_path, monkeypatch, "immutable")


@pytest.mark.parametrize("error", ["truncated", "schema"])
def test_pre_sim_reader_rejects_corrupt_record(tmp_path, error):
    request = _hook_publication_request(tmp_path)
    _publish_request_hook(request)
    assert len(collect_pre_sim_firings(request.store.root.parent / "simulation.json")) == 1
    path = request.attempt_directory / "pre-sim/0001.json"
    document = json.loads(path.read_bytes())
    if error == "schema":
        document["$schema"] = "unknown"
    path.chmod(0o600)
    path.write_bytes(b"{" if error == "truncated" else canonical_json_bytes(document))
    with pytest.raises(SimulationRecordIntegrityError):
        collect_pre_sim_firings(request.store.root.parent / "simulation.json")


def test_pre_sim_inspection_reads_sidecars_without_reauthenticating_them(
    pre_sim_record, monkeypatch
):
    invocation, outcome = pre_sim_record
    firing = outcome.pre_sim_firings[0]
    report = invocation / "targets/sim/simulation.json"

    def inspect():
        assert collect_pre_sim_firings(report) == outcome.pre_sim_firings

    accesses, _results = _observe_pre_sim_reads(monkeypatch)
    inspect()
    first = accesses[firing.path]
    assert first > 0
    inspect()
    assert accesses[firing.path] == 2 * first
    firing.path.write_bytes(firing.path.read_bytes() + b" ")
    inspect()


def test_pre_sim_reader_trusts_the_fields_booley_wrote(pre_sim_record):
    invocation, outcome = pre_sim_record
    firing = outcome.pre_sim_firings[0]
    document = json.loads(firing.path.read_bytes())
    document["status"] = "invented"
    firing.path.chmod(0o600)
    firing.path.write_bytes(canonical_json_bytes(document))

    (collected,) = collect_pre_sim_firings(invocation / "targets/sim/simulation.json")

    assert collected.document["status"] == "invented"


def _damage_result_binding(report: Path, defect: str) -> None:
    """Break how the checkpoint at *report* binds its one work item's attempt."""
    document = json.loads(report.read_bytes())
    item = document["checkpoint"]["work_items"][0]
    if defect == "result-binding":
        del item["result"]["attempt_id"]
    elif defect == "uncounted-binding":
        item["result"]["attempt_ordinal"] = 2
    else:
        active = dict.fromkeys(
            ("producer_invocation_id", "child_execution_id", "run_directory", "started_at")
        )
        active.update(attempt_ordinal=1, attempt_id="other-owner")
        item.update(state="running", result=None, active_attempt=active)
    report.write_bytes(canonical_json_bytes(document))


@pytest.mark.parametrize(
    "defect, message",
    [
        ("sidecar-link", "regular file|link"),
        ("ordinal-path", "ordinal disagrees"),
        ("directory-owner", "directory owner disagrees"),
        ("firing-identity", "identity disagrees"),
        ("result-binding", "malformed"),
        ("missing-directory", "counts an attempt with no directory"),
        ("uncounted-binding", "directory owner disagrees"),
        ("active-binding", "directory owner disagrees"),
        ("record-link", "contains a link"),
    ],
)
def test_pre_sim_reader_rejects_bad_binding(tmp_path, pre_sim_record, defect, message):
    invocation, outcome = pre_sim_record
    firing = outcome.pre_sim_firings[0]
    report = invocation / "targets/sim/simulation.json"
    directory = firing.path.parent.parent
    if defect == "sidecar-link":
        firing.path.unlink()
        symlink_or_skip(firing.path, tmp_path / "outside.json")
    elif defect == "ordinal-path":
        firing.path.rename(firing.path.with_name("0002.json"))
    elif defect == "directory-owner":
        (firing.path.parents[3] / "result.json").unlink()
        (directory / "attempt.json").unlink()
        directory.rename(directory.with_name("0001-other-owner"))
    elif defect == "firing-identity":
        _forge_firing_identity(firing)
    elif defect == "missing-directory":
        shutil.rmtree(directory)
    elif defect == "record-link":
        shutil.rmtree(directory / "pre-sim")
        record = report.parent / "record"
        record.rename(tmp_path / "moved-record")
        symlink_or_skip(record, tmp_path / "moved-record", target_is_directory=True)
    else:
        _damage_result_binding(report, defect)
    with pytest.raises(SimulationRecordIntegrityError, match=message):
        collect_pre_sim_firings(report)


def _pre_sim_read_case(pre_sim_record, monkeypatch, *, interrupted=False):
    invocation, outcome = pre_sim_record
    firing = outcome.pre_sim_firings[0]
    store = SimulationRecordStore(invocation / "targets/sim/record")
    if interrupted:
        (firing.path.parents[3] / "result.json").unlink()
    expected = store.scan()
    return store, firing, expected, *_observe_pre_sim_reads(monkeypatch)


def test_collector_reads_each_sidecar_once(pre_sim_record, monkeypatch):
    store, firing, _expected, accesses, results = _pre_sim_read_case(pre_sim_record, monkeypatch)
    (collected,) = collect_pre_sim_firings(store.root.parent / "simulation.json")
    assert collected.key == firing.key and collected.terminal
    assert accesses == {firing.path: 1}, "each sidecar must have one byte access"
    assert results == {}, "collection reads no result.json"


def test_scan_checks_attempts_against_the_callers_digest(pre_sim_record, monkeypatch):
    store, _firing, expected, *_ = _pre_sim_read_case(pre_sim_record, monkeypatch)
    manifest = store.load_manifest()
    with pytest.raises(SimulationRecordIntegrityError, match="attempt identity disagrees"):
        store.scan(manifest, "0" * 64)
    with pytest.raises(SimulationRecordIntegrityError, match="attempt identity disagrees"):
        store.regenerate_summary(manifest, "0" * 64)
    digest = manifest_digest(manifest)
    assert store.scan(manifest, digest) == expected
    assert store.regenerate_summary(manifest, digest) == store.regenerate_summary()


@pytest.mark.parametrize("interrupted", [False, True], ids=["complete", "interrupted"])
def test_scan_opens_no_pre_sim_sidecar_and_each_result_once(
    pre_sim_record, monkeypatch, interrupted
):
    store, firing, expected, accesses, results = _pre_sim_read_case(
        pre_sim_record, monkeypatch, interrupted=interrupted
    )
    assert store.scan() == expected
    assert accesses == {}, "a scan must not open any Pre-Sim sidecar"
    # An interrupted attempt has no result to read.
    result = firing.path.parents[3] / "result.json"
    assert results == ({} if interrupted else {result: 1}), "each result is read once"


def test_simulation_record_mutation_lock_never_recreates_a_missing_root(tmp_path: Path) -> None:
    store = SimulationRecordStore(tmp_path / "record")

    with (
        pytest.raises(SimulationRecordIntegrityError, match="directory disappeared"),
        store.mutation_lock(),
    ):
        raise AssertionError("unreachable")

    assert not store.root.exists()


@pytest.mark.skipif(os.name == "nt", reason="Windows publishes by rename, never by link")
def test_authenticate_work_item_accepts_a_record_left_linked_by_a_killed_publication(
    tmp_path: Path,
) -> None:
    completed = _completed(tmp_path)
    result = completed.store.work_item_directory(completed.item_id) / "result.json"
    staged = result.with_name(".result.json.x.booley-staged")
    os.link(result, staged)

    evidence = authenticate_work_item(completed.store.manifest_path, completed.item_id)

    assert evidence.work_item_id == completed.item_id
    assert not staged.exists()
    assert result.is_file()


def test_mutation_lock_discards_killed_publication_leftovers(tmp_path: Path) -> None:
    completed = _completed(tmp_path)
    store = completed.store
    item_directory = store.work_item_directory(completed.item_id)
    leftovers = (
        item_directory / ".result.json.x.booley-staged",
        item_directory / ".result.json.0123456789abcdef.tmp",
        store.root.parent / ".coverage.json.x.booley-staged",
        store.root / ".summary.json.x.tmp",
    )
    unrelated = item_directory / ".x.tmp"
    for path in (*leftovers, unrelated):
        path.write_bytes(b"{")

    with store.mutation_lock():
        pass

    assert [path.exists() for path in leftovers] == [False, False, False, False]
    assert unrelated.exists()
    assert (item_directory / "result.json").is_file()


def test_pre_sim_evidence_round_trips_and_projects_on_host(tmp_path: Path) -> None:
    from booley.flows.sim.execution.contract import PreSimEvidence
    from booley.flows.sim.pre_sim_presentation import pre_sim_projection
    from booley.flows.sim.record.pre_sim_evidence import (
        PreSimFiring,
        PreSimFiringDecoder,
        decode_pre_sim_firing,
        encode_pre_sim_firing,
        pre_sim_reference,
    )

    manifest = _manifest_for(("smoke",))
    work_item = cast(tuple[Mapping[str, object], ...], manifest.document["work_items"])[0]
    decoder = PreSimFiringDecoder(manifest)
    evidence = PreSimEvidence(("echo ok",), ("smoke",), "passed", 0.25, returncode=0)

    raw, key = encode_pre_sim_firing(decoder, work_item, "attempt-1", 3, evidence, ordinal=2)
    document = decode_pre_sim_firing(raw)

    assert document["$schema"] == "booley.pre-sim-evidence/v2"
    assert document["manifest_sha256"] == manifest_digest(manifest)
    assert document["attempt_id"] == "attempt-1"
    assert document["producer_invocation_id"] == 3
    assert document["ordinal"] == 2
    assert key == (
        manifest.document["simulation_record_id"],
        work_item["work_item_id"],
        "attempt-1",
        2,
    )

    record_root = tmp_path / "targets/sim/record"
    manifest_path = record_root / "manifest.json"
    firing_path = record_root / "work-items/item/attempts/0001/pre-sim/0002.json"
    firing_path.parent.mkdir(parents=True)
    manifest_path.write_bytes(canonical_json_bytes(manifest.document))
    firing_path.write_bytes(raw)

    reference = pre_sim_reference(firing_path, raw, "attempt-1")
    assert reference == {
        "kind": "pre_sim_commands",
        "path": "pre-sim/0002.json",
        "bytes": len(raw),
        "sha256": f"sha256:{hashlib.sha256(raw).hexdigest()}",
        "owner": "attempt-1",
    }

    firing = PreSimFiring(tmp_path / "targets/sim", firing_path, document, terminal=True)
    assert firing.key == key
    assert firing.manifest_path == manifest_path
    detail, card = pre_sim_projection({firing.key: firing}, frozenset({firing.key}), tmp_path)
    assert detail["pre_sim_total"] == 1
    assert detail["pre_sim_current"] == 1
    assert len(card) == 1
    (manifest_ref,) = detail["pre_sim_roles"][document["role"]]["manifests"]
    assert manifest_ref["path"] == "targets/sim/record/manifest.json"
    elsewhere = tmp_path / "elsewhere/sim/1"
    external, _ = pre_sim_projection({firing.key: firing}, frozenset(), elsewhere)
    assert external["pre_sim_runs"][0]["reference"]["path"] == (
        "record/work-items/item/attempts/0001/pre-sim/0002.json"
    )

    with pytest.raises(SimulationRecordIntegrityError, match="unsupported \\$schema"):
        decode_pre_sim_firing(canonical_json_bytes({"$schema": "unknown"}))
