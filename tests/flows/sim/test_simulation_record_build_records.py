"""Byte-pin the build records each sharing scope writes.

The digests below were recorded from the serial executor at base commit
574e6e524, before shared and private builds were unified behind one record
builder. They must not change: records are durable record evidence. The bundle and
build-result digests were re-pinned once, for `booley.simulator-bundle/v3` (#4161):
the bundle document dropped `snapshot_inventory_sha256`. The attempt digests are unchanged.
It also checks that no builder decodes the record it just built.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from booley.flows.metric_declarations import Better
from booley.flows.sim.custom_metrics import CustomSimMetric
from booley.flows.sim.execution import record_executor
from booley.flows.sim.execution.contract import PreSimScopeStoppedError
from booley.flows.sim.record import codec, coordinator, coverage_execution, store_records
from booley.flows.sim.record.bundle import verify_bundle_in_place
from booley.flows.sim.record.bundle_store import SimulatorBundleStore
from booley.flows.sim.record.codec import (
    SimulationRecordIntegrityError,
    canonical_json_bytes,
    decode_bundle_build_attempt,
    decode_bundle_build_result,
    decode_simulator_bundle,
    encode_simulation_record_document,
)
from booley.flows.sim.record.coordinator import SimulationRecordPolicy
from booley.flows.sim.record.model import SimulationResult
from booley.flows.sim.record.planning import finalize_manifest
from booley.runtime.supervised_execution import (
    SupervisedExecutionScope,
    supervised_execution_scope,
)
from tests.flows.sim.fault_point_support import inject_faults
from tests.flows.sim.simulation_record_test_support import (
    _executor,
    _failed_shared_outcome,
    _Group,
    _legacy_disclosures,
    _manifest_for,
    _request,
    publish_record,
)

#: ``(sharing, digest of build-attempt.json, evidence/bundle.json, build-result.json)``
_PINNED_RECORDS = {
    "shared": (
        "shared_variant",
        "sha256:08f435e8c2e6054a037bf2069b304643161e1d6a62119a54bd30399d99155380",
        "sha256:5f108d25020edcede86f68c8707b5754adc6b62f743e3b2d17a5408413b57d85",
        "sha256:6c0c0bdf6af126d57fe22787359c361be11d836a3362370616794452f66047e3",
    ),
    "legacy-per-test": (
        "private_work_item",
        "sha256:00a178204ce0f33607a92c7345793a92766f681f75620631b758a490d5a10a02",
        "sha256:3c32575935a9ba30c1c8acf6f54222abbd1a21e3a026ad3860ef835ca4621b77",
        "sha256:7a7e2ee773b072d523576cdce1e3e2103f04f6e28a21b1d60aa548705ce641a9",
    ),
}


def _digest(path: Path) -> str:
    return _sha256_bytes(path.read_bytes())


def _sha256_bytes(raw: bytes) -> str:
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def _execute_route(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, route: str
) -> tuple[SimulatorBundleStore, SimulationResult]:
    """Run one work item through the serial executor on *route* with frozen ids and clock."""
    sequence = iter(range(1, 100))
    # ``version=4`` sets the version and variant bits the codec requires.
    monkeypatch.setattr(uuid, "uuid4", lambda: uuid.UUID(int=next(sequence), version=4))
    # Private seams: the executor's clock and hook runner are frozen so the byte-pinned
    # records (the persisted format) do not vary; neither has a public injection point.
    monkeypatch.setattr(  # boundary: clock
        store_records, "utc_now_rfc3339", lambda: "2026-09-21T10:00:00Z"
    )
    monkeypatch.setattr(record_executor, "time", SimpleNamespace(monotonic=lambda: 0.0))
    monkeypatch.setattr(record_executor, "run_pre_sim_commands", lambda *_args, **_kwargs: None)
    if route == "shared-design-failure":
        failed = _failed_shared_outcome()
        failed = replace(failed, tests=(replace(failed.tests[0], name="alpha"),))
        monkeypatch.setattr(_Group, "finish_build_failure", lambda self: failed, raising=False)
        monkeypatch.setattr(_Group, "compile", lambda self: SimpleNamespace(passed=False))
    disclosures = _legacy_disclosures() if route == "legacy-per-test" else None
    manifest = _manifest_for(("alpha",), access=route if disclosures else "immutable")
    if disclosures:
        document = json.loads(canonical_json_bytes(manifest.document))
        document.pop("fingerprints")
        document["planning_disclosures"] = [disclosures["alpha"]]
        manifest = finalize_manifest(document)
    project = tmp_path / "project"
    project.mkdir()
    build_root = tmp_path / "engine-build"
    build_root.mkdir()
    (build_root / "simv").write_bytes(b"image")
    store = SimulatorBundleStore(tmp_path / "record")
    publish_record(store.root, manifest, tmp_path)
    item = manifest.document["work_items"][0]
    counters = {"compile": 0, "durable_reuse": 0, "launch": 0}

    result = _executor(build_root, counters, disclosures=disclosures).execute(
        _request(store, manifest, item, project, invocation=1)
    )
    return store, result


@pytest.mark.parametrize("route", ["shared", "legacy-per-test"])
def test_build_records_are_byte_identical_to_base(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    from booley.flows.sim.record.bundle_store import SimulatorBundleStore

    store, result = _execute_route(tmp_path, monkeypatch, route)
    bundle_store = SimulatorBundleStore(store.root)

    (build_result,) = store.root.rglob("build-result.json")
    directory = build_result.parent
    sharing, attempt_digest, bundle_digest, result_digest = _PINNED_RECORDS[route]
    expected_digests = (attempt_digest, bundle_digest, result_digest)
    assert result.document["build_result"]["sharing"] == sharing
    assert (
        _digest(directory / "build-attempt.json"),
        _digest(directory / "evidence" / "bundle.json"),
        _digest(build_result),
    ) == expected_digests

    attempt_doc = decode_bundle_build_attempt((directory / "build-attempt.json").read_bytes())
    if route == "shared":
        recovered = bundle_store.recover_shared_build(
            str(attempt_doc.document["build_variant_id"]), 1
        )
        assert recovered is not None and recovered.bundle is not None
        assert recovered.directory == directory
        attempt_val, bundle_val, result_val = recovered.attempt, recovered.bundle, recovered.result
    else:
        work_item_id = str(result.document["work_item_id"])
        assert directory.is_relative_to(bundle_store.work_item_directory(work_item_id))
        attempt_val = attempt_doc
        bundle_val = decode_simulator_bundle((directory / "evidence" / "bundle.json").read_bytes())
        result_val = decode_bundle_build_result(build_result.read_bytes())

    assert (
        verify_bundle_in_place(bundle_val, result_val, directory)
        == bundle_val.document["inventory_sha256"]
    )
    assert (
        _sha256_bytes(encode_simulation_record_document(attempt_val)),
        _sha256_bytes(encode_simulation_record_document(bundle_val)),
        _sha256_bytes(encode_simulation_record_document(result_val)),
    ) == expected_digests


@pytest.mark.parametrize(
    ("route", "build_state"),
    [
        ("shared", "ready"),
        ("legacy-per-test", "ready"),
        ("shared-design-failure", "design_failure"),
    ],
)
def test_record_builders_decode_no_record_they_built(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, route: str, build_state: str
) -> None:
    decoded: list[str] = []
    real_decode = codec._decode

    def spy(raw: bytes, **kwargs: Any) -> Any:
        decoded.append(kwargs["value_type"].__name__)
        return real_decode(raw, **kwargs)

    # Private seam: only ``codec._decode`` sees every record a builder might re-read.
    monkeypatch.setattr(codec, "_decode", spy)

    store, _result = _execute_route(tmp_path, monkeypatch, route)

    # The route reached its build record, so a skipped builder cannot pass unnoticed.
    (build_result,) = store.root.rglob("build-result.json")
    assert json.loads(build_result.read_bytes())["state"] == build_state
    # ``finalize_manifest`` decodes the manifest once as planning's validation boundary.
    assert [name for name in decoded if name != "SimulationRecordManifest"] == []


def test_hdl_and_coverage_executors_share_work_item_shell(tmp_path: Path) -> None:
    assert hasattr(store_records, "RecordWorkExecutor")
    shell = store_records.RecordWorkExecutor
    metric = CustomSimMetric(name="latency", better=Better.LOWER, unit="cycles")
    executors: tuple[Any, Any] = (
        record_executor.SimulationRecordExecutor(
            invoke=lambda *_a, **_k: None, custom_metrics=(metric,)
        ),  # type: ignore[arg-type,return-value]
        coverage_execution.CoverageAggregateExecutor(
            plans={},
            execution_factory=lambda *_a, **_k: None,  # type: ignore[arg-type,return-value]
            custom_metrics=(metric,),
        ),
    )
    for executor in executors:
        cls = type(executor)
        assert issubclass(cls, shell)
        assert cls.prepare_attempt is shell.prepare_attempt
        assert cls.execute is shell.execute
        assert cls.simulation_options is shell.simulation_options

    raw_doc = json.loads(canonical_json_bytes(_manifest_for(("alpha",)).document))
    raw_doc.pop("fingerprints")
    raw_doc["workload"]["trace"] = True
    raw_doc["workload"]["source_recipe"]["pre_sim_commands"] = ["echo pre"]
    manifest = finalize_manifest(raw_doc)
    project = tmp_path / "project"
    project.mkdir()
    store = publish_record(tmp_path / "record", manifest, tmp_path)
    policy = SimulationRecordPolicy(timeout_seconds=12.5, build_timeout_seconds=30.0)
    req = _request(
        store, manifest, manifest.document["work_items"][0], project, invocation=1, policy=policy
    )
    published: list[object] = []
    bad_item = {**req.work_item, "kind": "unknown_kind"}
    bad_req = replace(req, work_item=bad_item, attempt_published=published.append)
    stopped_scope = SupervisedExecutionScope(None, tmp_path, lambda: True)

    for executor in executors:
        opts = executor.simulation_options(req)
        assert (opts.trace, opts.timeout_ms, opts.build_timeout_ms, opts.custom_metrics) == (
            True,
            12_500,
            30_000,
            (metric,),
        )
        with supervised_execution_scope(stopped_scope), pytest.raises(PreSimScopeStoppedError):
            executor.execute(req)
        with pytest.raises(SimulationRecordIntegrityError):
            executor.execute(bad_req)
        assert published == []


def test_forwarding_wrappers_between_executors_and_store_records_are_gone(tmp_path: Path) -> None:
    for owner, name in (
        (store_records, "publish_ready"),
        (store_records, "request_manifest_target"),
        (store_records, "refuse_stopped_pre_sim_scope"),
        (record_executor, "_authenticate_planning_disclosure"),
        (record_executor, "_run_hook"),
        (record_executor.SimulationRecordExecutor, "_compile_failure"),
        (coordinator, "simulation_options_from_policy"),
    ):
        assert not hasattr(owner, name)

    manifest = _manifest_for(("alpha",))
    project = tmp_path / "project"
    project.mkdir()
    store = publish_record(tmp_path / "record", manifest, tmp_path)
    req = _request(store, manifest, manifest.document["work_items"][0], project, invocation=1)
    build_dir, attempt = store_records.publish_private_build_attempt(req)
    seen: list[str] = []
    with inject_faults(seen.append):
        store_records.publish_ready_build_result(req, build_dir, attempt, [], None, 0.1)
    assert seen == ["before:build_result", "after:build_result"]
