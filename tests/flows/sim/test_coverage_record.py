from __future__ import annotations

import copy
import json

import pytest

from booley.flows.sim.coverage_record import (
    NO_DECLARED_INPUTS_FINGERPRINT,
    _decode_run,
    decode_manifest,
    encode_coverage_record,
)
from tests.flows.sim.coverage_record_test_support import decode_document

_POINT_ID = (
    "cp1:eyJjb2xsZWN0b3IiOnsibmF0aXZlX2tleSI6IjEwOmJhc2ljLWJsb2NrLTAiLCJyZWNvcm"
    "RfdHlwZSI6InZfbGluZSJ9LCJoaWVyYXJjaHkiOiJUT1AuY291bnRlciIsImxvY2F0aW9uIjp7"
    "ImVuZCI6eyJjb2x1bW4iOjI4LCJsaW5lIjoxMH0sInNvdXJjZSI6InJ0bC9jb3VudGVyLnN2Ii"
    "wic3RhcnQiOnsiY29sdW1uIjozLCJsaW5lIjoxMH19LCJtZXRyaWMiOiJsaW5lIiwic3ViamVj"
    "dCI6eyJiYXNpY19ibG9jayI6MH19"
)
_TESTBENCH_POINT_ID = (
    "cp1:eyJjb2xsZWN0b3IiOnsibmF0aXZlX2tleSI6IjEwOmJhc2ljLWJsb2NrLTAiLCJyZWNvcm"
    "RfdHlwZSI6InZfbGluZSJ9LCJoaWVyYXJjaHkiOiJUT1AuY291bnRlciIsImxvY2F0aW9uIjp7"
    "ImVuZCI6eyJjb2x1bW4iOjI4LCJsaW5lIjoxMH0sInNvdXJjZSI6InRiL2NvdW50ZXJfdGIuc3"
    "YiLCJzdGFydCI6eyJjb2x1bW4iOjMsImxpbmUiOjEwfX0sIm1ldHJpYyI6ImxpbmUiLCJzdWJq"
    "ZWN0Ijp7ImJhc2ljX2Jsb2NrIjowfX0"
)
_FSM_POINT_ID = (
    "cp1:eyJjb2xsZWN0b3IiOnsibmF0aXZlX2tleSI6IjEwOmZzbS1ydW4td3JhcCIsInJlY29yZF90eX"
    "BlIjoidl9mc20ifSwiaGllcmFyY2h5IjoiVE9QLmNvdW50ZXIiLCJsb2NhdGlvbiI6eyJlbmQiOnsi"
    "Y29sdW1uIjoyOCwibGluZSI6MTB9LCJzb3VyY2UiOiJydGwvY291bnRlci5zdiIsInN0YXJ0Ijp7Im"
    "NvbHVtbiI6MywibGluZSI6MTB9fSwibWV0cmljIjoiZnNtIiwic3ViamVjdCI6eyJtYWNoaW5lIjoi"
    "Y291bnRlcl9zdGF0ZSIsInRyYW5zaXRpb24iOiJSVU5fdG9fV1JBUCJ9fQ"
)
_BRANCH_POINT_ID = (
    "cp1:eyJjb2xsZWN0b3IiOnsibmF0aXZlX2tleSI6IjEyOmJyYW5jaC10cnVlIiwicmVjb3JkX3"
    "R5cGUiOiJ2X2JyYW5jaCJ9LCJoaWVyYXJjaHkiOiJUT1AuY291bnRlciIsImxvY2F0aW9uIjp7"
    "ImVuZCI6eyJjb2x1bW4iOjI4LCJsaW5lIjoxMn0sInNvdXJjZSI6InJ0bC9jb3VudGVyLnN2Ii"
    "wic3RhcnQiOnsiY29sdW1uIjozLCJsaW5lIjoxMn19LCJtZXRyaWMiOiJicmFuY2giLCJzdWJq"
    "ZWN0Ijp7Im91dGNvbWUiOiJ0cnVlIn19"
)


def _fingerprint(character: str) -> str:
    return f"sha256:{character * 64}"


def _valid_provenance() -> dict[str, object]:
    return {
        "invocation": {"id": 12, "started_at": "2026-09-01T10:30:00Z"},
        "target": {"identity": "acme:demo:counter:1.0#sim_counter", "selector": "sim_counter"},
        "collector": {
            "kind": "verilator",
            "version": {"tag": "v5.046", "commit": "24b2ac24c721fdad89bba75a492e02c6aa63f32e"},
            "native_format": {"name": "verilator-coverage", "compatibility": "compatible"},
            "capabilities": [{"record_class": "line", "status": "reported"}],
        },
        "build": {
            "recipe_fingerprint": _fingerprint("5"),
            "instrumentation": ["--coverage-line", "--coverage-per-instance"],
            "trace": False,
            "coverage": True,
        },
        "coverage_window": {"mode": "whole_run", "hook_evidence_artifacts": []},
        "fingerprints": {
            "target_definition": _fingerprint("1"),
            "rtl_sources": _fingerprint("2"),
            "testbench_sources": _fingerprint("3"),
            "test_declarations": _fingerprint("4"),
            "instrumented_build": _fingerprint("5"),
        },
        "source_closure": {
            "rtl": [{"path": "rtl/counter.sv", "sha256": _fingerprint("6")}],
            "testbench": [{"path": "tb/counter_tb.sv", "sha256": _fingerprint("7")}],
        },
    }


def _valid_tests() -> dict[str, object]:
    return {
        "declared": ["reset"],
        "selected": ["reset"],
        "runs": [
            {
                "id": "run:reset",
                "test": "reset",
                "test_run": "reset",
                "variant": None,
                "seed": None,
                "fingerprint": NO_DECLARED_INPUTS_FINGERPRINT,
                "simulation_verdict": "pass",
                "collection": "included",
                "raw_artifact": "artifact:raw-reset",
            }
        ],
    }


def _valid_artifacts() -> list[dict[str, object]]:
    return [
        {
            "id": "artifact:raw-reset",
            "kind": "raw_native",
            "owner_run": "run:reset",
            "path": "native/raw/reset.dat",
            "sha256": _fingerprint("a"),
            "bytes": 4120,
            "state": "fresh_queryable",
        },
        {
            "id": "artifact:merged",
            "kind": "merged_native",
            "path": "native/merged/coverage.dat",
            "sha256": _fingerprint("b"),
            "bytes": 4250,
            "state": "fresh_queryable",
        },
    ]


def _valid_points() -> list[dict[str, object]]:
    return [
        {
            "id": _POINT_ID,
            "identity": {
                "metric": "line",
                "location": {
                    "source": "rtl/counter.sv",
                    "start": {"line": 10, "column": 3},
                    "end": {"line": 10, "column": 28},
                },
                "hierarchy": "TOP.counter",
                "subject": {"basic_block": 0},
                "collector": {"record_type": "v_line", "native_key": "10:basic-block-0"},
            },
            "hits_by_run": {"run:reset": 2},
            "disposition": {"kind": "eligible"},
        }
    ]


def _valid_outcomes() -> dict[str, object]:
    return {
        "rollups": [
            {
                "metric": "line",
                "semantics": "One Verilator basic-block point; covered when its count is greater than zero.",
                "total_points": 1,
                "eligible_points": 1,
                "covered_points": 1,
                "waived_points": 0,
                "percent": 100.0,
            }
        ],
        "collection": {
            "status": "complete",
            # A record Booley 0.6 wrote still loads; its members are kept, not required.
            "merge": {"status": "equivalent", "artifact": "artifact:merged"},
            "diagnostics": [],
        },
        "findings": [],
        "evaluation": {
            "status": "not_requested",
            "criterion_fingerprint": None,
            "suite": {"status": "not_evaluated"},
            "thresholds": {},
            "metrics": [],
            "diagnostics": [],
        },
    }


def _valid_document() -> dict[str, object]:
    return {
        "$schema": "booley.coverage-record-document/v1",
        # A current-schema record whose id has the "campaign:" prefix written before #5143.
        "coverage_record_id": "campaign:sim_counter:2026-09-01T10:30:00Z",
        **_valid_provenance(),
        "tests": _valid_tests(),
        "artifacts": _valid_artifacts(),
        "normalization": {"status": "complete", "unrecognized_records": []},
        "points": _valid_points(),
        **_valid_outcomes(),
    }


def test_known_literal_decodes_to_immutable_coverage_record_and_encodes_canonically() -> None:
    document = _valid_document()

    manifest_record = decode_manifest(copy.deepcopy(document))
    assert manifest_record.points == ()
    assert manifest_record.rollups[0].covered_points == 1
    with pytest.raises(TypeError):
        manifest_record.invocation["started_at"] = "other"  # type: ignore[index]
    with pytest.raises(TypeError):
        manifest_record.collector.version["tool"] = "other"  # type: ignore[index]

    coverage_record = decode_document(copy.deepcopy(document))

    assert coverage_record.coverage_record_id == "campaign:sim_counter:2026-09-01T10:30:00Z"
    assert coverage_record.target.identity == "acme:demo:counter:1.0#sim_counter"
    assert coverage_record.runs[0].simulation_verdict == "pass"
    assert coverage_record.points[0].hits_by_run["run:reset"] == 2
    assert coverage_record.rollups[0].covered_points == 1
    assert encode_coverage_record(coverage_record) == document


def test_evaluated_coverage_record_preserves_exact_metric_evidence() -> None:
    document = _valid_document()
    document["evaluation"] = {
        "status": "pass",
        "criterion_fingerprint": _fingerprint("c"),
        "approved_waiver_set_digest": _fingerprint("d"),
        "suite": {"status": "match", "required": ["reset"], "selected": ["reset"]},
        "thresholds": {"line": 100},
        "metrics": [
            {
                "metric": "line",
                "total_points": 1,
                "eligible_points": 1,
                "covered_points": 1,
                "waived_points": 0,
                "actual_numerator": 100,
                "actual_denominator": 1,
                "actual_percent": 100.0,
                "minimum_percent": 100,
                "verdict": "pass",
            }
        ],
        "diagnostics": [],
    }

    coverage_record = decode_document(document)

    assert encode_coverage_record(coverage_record) == document


def test_unknown_native_record_is_retained_without_blocking_known_evidence() -> None:
    document = _valid_document()
    document["collector"]["capabilities"].append(
        {"record_class": "native:mystery-27", "status": "reported"}
    )
    document["normalization"] = {
        "status": "complete_with_unknown_records",
        "unrecognized_records": [
            {
                "raw_artifact": "artifact:raw-reset",
                "record_ordinal": 27,
                "native_type": "mystery-27",
                "state": "unknown_retained",
            }
        ],
    }
    document["findings"] = [
        {
            "severity": "info",
            "code": "COV_NATIVE_RECORD_UNKNOWN",
            "pointer": "/normalization/unrecognized_records/0",
            "message": "Native record class is retained but not normalized as a point.",
        }
    ]

    coverage_record = decode_document(document)

    assert coverage_record.collector.capabilities[-1].status == "reported"
    assert coverage_record.normalization["unrecognized_records"][0]["record_ordinal"] == 27
    assert encode_coverage_record(coverage_record) == document


def test_incompatible_native_format_round_trips_without_normalized_evidence() -> None:
    document = _valid_document()
    document["collector"]["native_format"]["compatibility"] = "incompatible"
    document["normalization"] = {"status": "incompatible", "unrecognized_records": []}
    document["points"] = []
    document["rollups"] = []
    document["collection"] = {
        "status": "incompatible",
        "diagnostics": ["COV_NATIVE_FORMAT_INCOMPATIBLE"],
    }
    document["evaluation"]["status"] = "blocked"
    document["evaluation"]["diagnostics"] = ["COV_NATIVE_FORMAT_INCOMPATIBLE"]

    coverage_record = decode_document(document)

    assert coverage_record.points == ()
    assert coverage_record.normalization["status"] == "incompatible"
    assert encode_coverage_record(coverage_record) == document


def test_encoder_canonicalizes_legacy_invocation_timestamp() -> None:
    document = _valid_document()
    document["invocation"]["started_at"] = "2026-09-01T14:30:00.987654+04:00"

    coverage_record = decode_document(document)

    encoded = encode_coverage_record(coverage_record)
    assert encoded["invocation"]["started_at"] == "2026-09-01T10:30:00Z"


def test_encoder_canonicalizes_nested_json_object_key_order() -> None:
    first = _valid_document()
    second = copy.deepcopy(first)
    source = second["source_closure"]["rtl"][0]
    second["source_closure"]["rtl"][0] = {"sha256": source["sha256"], "path": source["path"]}

    first_coverage_record = decode_document(first)
    second_coverage_record = decode_document(second)

    assert json.dumps(encode_coverage_record(first_coverage_record)) == json.dumps(
        encode_coverage_record(second_coverage_record)
    )


def _name_run(run: dict[str, object], variant: str | None, seed: int | None) -> None:
    """Record *run* as the Test Run of Test ``reset`` with *variant* and *seed*."""
    name = "reset" + (f"+{variant}" if variant else "") + (f"@{seed}" if seed else "")
    run.update(test_run=name, variant=variant, seed=seed)


def _with_second_run(
    document: dict[str, object], variant: str | None = None, seed: int | None = None
) -> dict[str, object]:
    """Add a second included run of Test ``reset`` with *variant* and *seed*."""
    run = copy.deepcopy(document["tests"]["runs"][0])
    run.update(id="run:reset-2", raw_artifact="artifact:raw-reset-2")
    _name_run(run, variant, seed)
    document["tests"]["runs"].append(run)
    artifact = copy.deepcopy(document["artifacts"][0])
    artifact.update(
        id="artifact:raw-reset-2", owner_run="run:reset-2", path="native/raw/reset-2.dat"
    )
    document["artifacts"].insert(1, artifact)
    return document


def test_one_test_may_have_several_distinct_test_runs() -> None:
    document = _valid_document()
    _name_run(document["tests"]["runs"][0], "short", 1)
    _with_second_run(document, "soak", 7)

    coverage_record = decode_document(document)

    assert coverage_record.selected_tests == ("reset",)
    assert [(run.test, run.test_run) for run in coverage_record.runs] == [
        ("reset", "reset+short@1"),
        ("reset", "reset+soak@7"),
    ]
    assert encode_coverage_record(coverage_record) == document


@pytest.mark.parametrize(
    ("variant", "seed", "name"),
    [
        (None, None, "reset"),
        (None, 7, "reset@7"),
        ("soak", None, "reset+soak"),
        ("soak", 2147483647, "reset+soak@2147483647"),
    ],
)
def test_every_test_run_form_of_the_test_is_accepted(variant, seed, name: str) -> None:
    document = _valid_document()
    _name_run(document["tests"]["runs"][0], variant, seed)

    run = decode_document(document).runs[0]

    assert (run.test_run, run.variant, run.seed) == (name, variant, seed)
    assert encode_coverage_record(decode_document(document)) == document


@pytest.mark.parametrize(
    "bad",
    [
        {"test_run": 7},
        {"test_run": ""},
        {"fingerprint": ""},
        {"variant": 5},
        {"variant": ""},
        {"seed": "7"},
        {"seed": True},
    ],
)
def test_decoding_never_coerces_or_defaults_a_recorded_identity(bad: dict[str, object]) -> None:
    # Only the model decoder can show it never coerces or defaults.
    named = {
        "id": "run:1",
        "test": "reset",
        "simulation_verdict": "pass",
        "collection": "included",
        "test_run": "reset+soak@7",
        "variant": "soak",
        "seed": 7,
        "fingerprint": NO_DECLARED_INPUTS_FINGERPRINT,
    }
    with pytest.raises(ValueError):
        _decode_run({**named, **bad})
