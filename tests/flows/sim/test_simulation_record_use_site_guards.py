"""Guards that replaced decode-time validation of manifest paths and baselines (#2136)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from booley.flows.sim.config import parse_run_cwd_template
from booley.flows.sim.record.codec import (
    SimulationRecordIntegrityError,
    canonical_json_bytes,
    decode_simulator_bundle,
)
from booley.flows.sim.record.coordinator import result_observations
from booley.flows.sim.record.model import SimulationResult
from tests.flows.sim.simulation_record_test_support import (
    _completed,
    _read,
    _recovery_executor,
    _request,
    _write,
    recorded_manifest,
)
from tests.flows.sim.test_simulation_record_codec_golden import _simulation_result


@pytest.mark.parametrize("template", ["../shared", "a/../b", "..\\shared", "a\\..\\b"])
def test_run_cwd_refuses_a_parent_component_with_either_separator(template: str) -> None:
    with pytest.raises(ValueError, match=r"must not contain a '\.\.' component"):
        parse_run_cwd_template(template)


def bundle_document() -> dict[str, Any]:
    """The committed simulator bundle fixture, parsed fresh for the caller to alter."""
    return json.loads(
        (Path(__file__).parents[1] / "fixtures/simulation_record/bundle.json").read_bytes()
    )


def test_a_bundle_artifact_path_outside_its_root_is_refused_before_use(tmp_path: Path) -> None:
    """The decoder no longer checks artifact paths, so the file operation must (#1743)."""
    from booley.flows.sim.record.bundle import verify_pinned_image

    bundle_root = tmp_path / "bundle"
    bundle_root.mkdir()
    escaped = tmp_path / "escape"
    escaped.write_bytes(b"x")
    document = bundle_document()
    artifact = document["artifacts"][0]
    artifact.update(path="../escape", bytes=1, sha256="sha256:" + hashlib.sha256(b"x").hexdigest())
    bundle = decode_simulator_bundle(canonical_json_bytes(document))

    with pytest.raises(SimulationRecordIntegrityError, match="contained"):
        verify_pinned_image(bundle, bundle_root)


def test_pinned_image_check_rejects_simulated_windows_junction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from booley.flows.sim.record.bundle import verify_pinned_image
    from tests.reparse_point_support import mark_reparse_points

    bundle_root = tmp_path / "bundle"
    sub = bundle_root / "sub"
    sub.mkdir(parents=True)
    payload = b"simv-binary"
    (sub / "simv").write_bytes(payload)
    document = bundle_document()
    document["artifacts"] = [
        {
            "bytes": len(payload),
            "kind": "simulator_executable",
            "path": "sub/simv",
            "sha256": "sha256:" + hashlib.sha256(payload).hexdigest(),
        }
    ]
    bundle = decode_simulator_bundle(canonical_json_bytes(document))
    mark_reparse_points(monkeypatch, [sub])

    with pytest.raises(SimulationRecordIntegrityError):
        verify_pinned_image(bundle, bundle_root)


@pytest.mark.parametrize(
    "case",
    [
        "shared_failure",
        "shared_failure_text",
        "shared_failure_detail",
        "ready_bundle",
        "bundle_path",
        "execution_reference",
        "execution_schema",
    ],
)
def test_a_malformed_published_record_is_corrupt_storage(tmp_path: Path, case: str) -> None:
    """Nested data the decoders no longer check fails as the integrity error where it is read."""
    completed = _completed(tmp_path)
    store = completed.store
    build_path = completed.build_dir / "build-result.json"
    build_result = _read(build_path)
    variant = build_result["build_variant_id"]
    if case.startswith("shared_failure"):
        # A second item of the same variant reuses the tampered shared result at launch.
        observation = {
            "shared_failure": None,
            "shared_failure_text": {"class": "design", "code": "c", "message": 42, "detail": {}},
            "shared_failure_detail": {
                "class": "design",
                "code": "c",
                "message": "m",
                "detail": "x",
            },
        }[case]
        build_result.update(state="design_failure", bundle=None, observation=observation)
        _write(build_path, build_result)
        manifest = recorded_manifest(store)
        item = manifest.document["work_items"][0]
        request = _request(store, manifest, item, tmp_path / "project", invocation=1)
        with pytest.raises(SimulationRecordIntegrityError):
            _recovery_executor(tmp_path / "engine-build").execute(request)
    else:
        if case == "ready_bundle":
            build_result["bundle"] = None
        elif case == "execution_reference":
            build_result["evidence"] = []
        elif case == "execution_schema":
            execution = completed.build_dir / "evidence" / "build-execution.json"
            _write(execution, _read(execution) | {"$schema": "booley.other/v1"})
        else:
            build_result["bundle"]["manifest_path"] = "../escape"
        _write(build_path, build_result)
        with pytest.raises(SimulationRecordIntegrityError):
            store.recover_shared_build(variant, 1)


@pytest.mark.parametrize("changed", ["simulator_executable", "runtime_input"])
def test_pinned_image_refuses_a_changed_launch_artifact_or_runtime_input(
    tmp_path: Path, changed: str
) -> None:
    from booley.flows.sim.record.bundle import verify_pinned_image

    files = {"simulator_executable": ("simv", b"image"), "runtime_input": ("in.hex", b"data")}
    document = bundle_document()
    document["artifacts"] = []
    for kind, (name, payload) in files.items():
        (tmp_path / name).write_bytes(payload)
        document["artifacts"].append(
            {
                "bytes": len(payload),
                "kind": kind,
                "path": name,
                "sha256": "sha256:" + hashlib.sha256(payload).hexdigest(),
            }
        )
    bundle = decode_simulator_bundle(canonical_json_bytes(document))
    verify_pinned_image(bundle, tmp_path)  # untouched, it passes

    (tmp_path / files[changed][0]).write_bytes(b"altered")

    with pytest.raises(SimulationRecordIntegrityError, match="pinned build artifact changed"):
        verify_pinned_image(bundle, tmp_path)


def _bundle_with_artifacts(artifacts: list[dict[str, object]]):
    document = bundle_document()
    document["artifacts"] = artifacts
    return decode_simulator_bundle(canonical_json_bytes(document))


@pytest.mark.parametrize("case", ["unknown_kind", "duplicate_path", "no_executable"])
def test_a_bundle_inventory_the_decoder_no_longer_checks_is_refused(case: str) -> None:
    from booley.flows.sim.record.bundle import require_bundle_inventory

    executable = {"bytes": 1, "kind": "simulator_executable", "path": "simv", "sha256": "sha256:b"}
    artifacts = {
        "unknown_kind": [executable | {"kind": "bogus"}],
        "duplicate_path": [executable, executable],
        "no_executable": [executable | {"kind": "runtime_data"}],
    }[case]
    with pytest.raises(SimulationRecordIntegrityError):
        require_bundle_inventory(_bundle_with_artifacts(artifacts))


@pytest.mark.parametrize(
    "alter",
    [
        # The prerequisite baseline path reads the observation's cycle count (#1744).
        lambda document: document["observations"][0].update(cycle_count="7"),
        lambda document: document["observations"][0].update(cycle_count=-1),
        lambda document: document["observations"][0].update(cycle_count=True),
        # An extra member would override the work item identity in the outcome's observations (#1744).
        lambda document: document["observations"][0].update(role="candidate"),
        # A mapping in place of the observation list is refused, not iterated by key (#1744).
        lambda document: document.update(observations={}),
        # Missing required observation member or invalid assertions enum (#1744).
        lambda document: document["observations"][0].pop("execution"),
        lambda document: document["observations"][0].update(assertions="unknown"),
    ],
    ids=[
        "cycle_count_text",
        "cycle_count_negative",
        "cycle_count_bool",
        "identity_member",
        "not_a_list",
        "observation_missing",
        "observation_enum",
    ],
)
def test_result_observations_refuses_a_malformed_observation(alter) -> None:
    document = json.loads(_simulation_result("completed"))
    assert len(result_observations(document)) == 1
    alter(document)
    with pytest.raises(SimulationRecordIntegrityError):
        result_observations(document)
    with pytest.raises(SimulationRecordIntegrityError):
        result_observations({"observations": ["not-a-mapping"]})
    result = SimulationResult(document)
    with pytest.raises(SimulationRecordIntegrityError):
        result_observations(result)


def test_result_observations_accepts_valid_and_refuses_malformed_custom_metrics() -> None:
    valid_doc = json.loads(_simulation_result("completed"))
    valid_doc["observations"][0]["custom_metrics"] = {
        "loop_cycles": {"status": "observed", "value": 42},
        "ipc": {"status": "unnamed", "value": 1.25},
        "miss": {"status": "missing", "value": None},
    }
    valid_result = SimulationResult(valid_doc)
    obs = result_observations(valid_result)
    assert obs[0]["custom_metrics"] == valid_doc["observations"][0]["custom_metrics"]

    malformed_cases: list[object] = [
        [],
        {"": {"status": "missing", "value": None}},
        {"loop_cycles": "not-a-dict"},
        {"loop_cycles": {"status": "observed"}},
        {"loop_cycles": {"status": "bogus", "value": None}},
        {"loop_cycles": {"status": "observed", "value": None}},
        {"loop_cycles": {"status": "observed", "value": True}},
        {"loop_cycles": {"status": "observed", "value": "42"}},
        {"loop_cycles": {"status": "missing", "value": 1}},
    ]
    for bad in malformed_cases:
        doc = json.loads(_simulation_result("completed"))
        doc["observations"][0]["custom_metrics"] = bad
        result = SimulationResult(doc)
        with pytest.raises(SimulationRecordIntegrityError):
            result_observations(result)


def _published_reference_row(directory: Path, owner: object) -> dict[str, object]:
    """The checkpoint's row for a ``coverage.json`` reference file that exists and matches."""
    from booley.flows.sim.coverage_reference import MAX_REFERENCE_BYTES
    from booley.flows.sim.record import build_artifact_reference, encode_artifact_reference

    path = directory / "coverage.json"
    path.write_bytes(b"{}\n")
    return encode_artifact_reference(
        build_artifact_reference(
            path,
            base_name="origin_target",
            base=directory,
            kind="coverage_record_reference",
            owner=str(owner),
            maximum=MAX_REFERENCE_BYTES,
        )
    )


def test_coverage_owner_refuses_malformed_result_evidence(tmp_path: Path) -> None:
    """A result whose evidence lacks a member the owner check reads is a reference error (#1744)."""
    from booley.flows.sim import coverage_reference_owner
    from booley.flows.sim.coverage_reference import CoverageRecordReferenceError
    from booley.flows.sim.record.checkpoint import _build_payload
    from booley.flows.sim.record.projection import SIMULATION_PROJECTION_SCHEMA
    from tests.flows.sim.simulation_record_test_support import _manifest_for

    manifest = _manifest_for(("smoke",))
    cp = _build_payload(manifest, tmp_path)
    cp["work_item_states"][0]["state"] = "complete"
    cp["work_item_states"][0]["attempt_count"] = 1
    cp["work_item_states"][0]["result"] = {"evidence": [{"kind": "coverage_record_manifest"}]}
    cp["coverage_reference"] = _published_reference_row(
        tmp_path, manifest.document["simulation_record_id"]
    )
    wid = cp["work_item_states"][0]["work_item_id"]
    (tmp_path / "simulation.json").write_bytes(
        canonical_json_bytes(
            {"$schema": SIMULATION_PROJECTION_SCHEMA, "complete": True, "checkpoint": cp}
        )
    )
    resolved = SimpleNamespace(
        reference=SimpleNamespace(
            document={
                "simulation_record_id": manifest.document["simulation_record_id"],
                "coverage_record": {},
                "simulation_work_item_id": wid,
            }
        ),
        reference_path=tmp_path / "coverage.json",
    )
    with pytest.raises(CoverageRecordReferenceError, match="evidence is malformed"):
        coverage_reference_owner.authenticate_coverage_record_owner(resolved)  # type: ignore[arg-type]


def test_coverage_owner_refuses_malformed_coverage_reference_and_target(tmp_path: Path) -> None:
    """Malformed checkpoint coverage_reference or target raises CoverageRecordReferenceError, not KeyError."""
    from booley.flows.sim import coverage_reference_owner
    from booley.flows.sim.coverage_reference import CoverageRecordReferenceError
    from booley.flows.sim.record.checkpoint import _build_payload
    from booley.flows.sim.record.model import SimulationRecordManifest
    from booley.flows.sim.record.planning import manifest_digest
    from booley.flows.sim.record.projection import SIMULATION_PROJECTION_SCHEMA
    from tests.flows.sim.simulation_record_test_support import _manifest_for

    manifest = _manifest_for(("smoke",))
    cp = _build_payload(manifest, tmp_path)
    cp["work_item_states"][0]["state"] = "complete"
    cp["work_item_states"][0]["attempt_count"] = 1
    cp["work_item_states"][0]["result"] = {"evidence": []}
    wid = cp["work_item_states"][0]["work_item_id"]
    resolved = SimpleNamespace(
        reference=SimpleNamespace(
            document={
                "simulation_record_id": manifest.document["simulation_record_id"],
                "simulation_manifest_sha256": manifest_digest(manifest),
                "target": {"selector": "sim", "identity": "a:b:c:1#sim"},
                "simulation_attempt_id": "a-1",
                "producer_invocation_id": 1,
                "coverage_record": {
                    "bytes": 1,
                    "sha256": "0" * 64,
                    "path": "a/b/c/d/e/coverage.json",
                },
                "simulation_work_item_id": wid,
            }
        ),
        reference_path=tmp_path / "coverage.json",
    )
    # Malformed checkpoint.coverage_reference ({} and non-string path) -> CoverageRecordReferenceError.
    for bad_ref in (
        {},
        {
            "kind": "coverage_record_reference",
            "owner": manifest.document["simulation_record_id"],
            "path_base": "origin_target",
            "path": 123,
            "bytes": 1,
            "sha256": "0" * 64,
        },
    ):
        bad_cp = dict(cp, coverage_reference=bad_ref)
        (tmp_path / "simulation.json").write_bytes(
            canonical_json_bytes(
                {"$schema": SIMULATION_PROJECTION_SCHEMA, "complete": True, "checkpoint": bad_cp}
            )
        )
        with pytest.raises(CoverageRecordReferenceError):
            coverage_reference_owner.authenticate_coverage_record_owner(resolved)  # type: ignore[arg-type]

    # Malformed checkpoint.target ({}) with matching digest -> CoverageRecordReferenceError.
    bad_target_doc = dict(manifest.document, target={})
    bad_target_manifest = SimulationRecordManifest(bad_target_doc)
    bad_target_cp = _build_payload(bad_target_manifest, tmp_path)
    bad_target_cp["work_item_states"][0]["state"] = "complete"
    bad_target_cp["work_item_states"][0]["attempt_count"] = 1
    bad_target_cp["work_item_states"][0]["result"] = {"evidence": []}
    bad_target_cp["coverage_reference"] = _published_reference_row(
        tmp_path, manifest.document["simulation_record_id"]
    )
    (tmp_path / "simulation.json").write_bytes(
        canonical_json_bytes(
            {
                "$schema": SIMULATION_PROJECTION_SCHEMA,
                "complete": True,
                "checkpoint": bad_target_cp,
            }
        )
    )
    with pytest.raises(CoverageRecordReferenceError):
        coverage_reference_owner.authenticate_coverage_record_owner(resolved)  # type: ignore[arg-type]
