"""Report-driven Analyst behavior at its agreed deep-module seam."""

from booley.flows.sim.coverage_record import DurableTargetIdentity, decode_coverage_point_id
from booley.specialists.coverage_analysis import CoverageAnalyzer
from tests.flows.sim.coverage_record_test_support import decode_document
from tests.flows.sim.test_coverage_record import _valid_document
from tests.flows.sim.test_coverage_record_store import TARGET, _evaluated_coverage_record


def test_exact_eligible_coverage_record_produces_versioned_advisory_report():
    coverage_record = decode_document(
        _valid_document(), DurableTargetIdentity("acme:demo:counter:1.0#sim_counter")
    )
    calls = []

    def model(prompt):
        calls.append(prompt)
        return {"hypotheses": [], "recommendations": [], "waiver_candidates": []}

    report = CoverageAnalyzer(model).analyze_coverage_record(coverage_record, None, "Explain gaps")
    document = report.to_dict()
    assert document["$schema"] == "booley.coverage-analysis/v3"
    assert document["eligibility"] == "eligible"
    assert document["closure_recommendation"] == "ungated_no_recommendation"
    assert document["observed_evidence"]["evaluation"]["status"] == "not_requested"
    assert document["source_access"] == "report_only"
    assert len(calls) == 1
    assert "Explain gaps" in calls[0]


import json
from fractions import Fraction

import pytest

from booley.flows.sim.coverage_record_store import load_coverage_record, publish_coverage_record
from booley.specialists.coverage_analysis import CoverageAnalysisError


def test_incomplete_usable_coverage_record_keeps_independent_simulation_truth():
    document = _valid_document()
    document["collection"]["status"] = "incomplete"
    document["normalization"]["status"] = "partial"
    document["rollups"] = []
    document["tests"]["runs"][0]["simulation_verdict"] = "fail"
    document["collector"]["capabilities"][0].update(collection="supported", scoring="scored_v1")
    coverage_record = decode_document(
        document, DurableTargetIdentity(document["target"]["identity"])
    )
    report = (
        CoverageAnalyzer(
            lambda prompt: {"hypotheses": [], "recommendations": [], "waiver_candidates": []}
        )
        .analyze_coverage_record(coverage_record, None, "")
        .to_dict()
    )
    assert report["eligibility"] == "eligible_with_limits"
    assert any("incomplete" in item for item in report["limitations"])
    assert report["observed_evidence"]["tests"]["runs"][0]["simulation_verdict"] == "fail"
    assert report["closure_recommendation"] == "ungated_no_recommendation"


def test_collector_error_rejects_before_model_invocation_with_reason():
    document = _valid_document()
    document["collection"]["status"] = "collector_error"
    document["normalization"]["status"] = "partial"
    document["rollups"] = []
    coverage_record = decode_document(
        document, DurableTargetIdentity(document["target"]["identity"])
    )
    calls = []

    with pytest.raises(CoverageAnalysisError, match="collector_error"):
        CoverageAnalyzer(calls.append).analyze_coverage_record(coverage_record, None, "")

    assert calls == []


@pytest.mark.parametrize("change", ["nonterminal", "point_free", "incompatible", "invalid"])
def test_unusable_coverage_record_rejects_before_model_invocation(change):
    document = _valid_document()
    if change == "nonterminal":
        document["collection"]["status"] = "running"
    elif change == "invalid":
        del document["coverage_record_id"]
    else:
        document["points"] = []
        document["rollups"] = []
        if change == "incompatible":
            document["collector"]["native_format"]["compatibility"] = "incompatible"
            document["normalization"]["status"] = "incompatible"
            document["collection"]["status"] = "incompatible"
            document["evaluation"]["status"] = "blocked"
    calls = []
    with pytest.raises(ValueError):
        coverage_record = decode_document(
            document, DurableTargetIdentity(document["target"]["identity"])
        )
        CoverageAnalyzer(calls.append).analyze_coverage_record(coverage_record, None, "")
    assert calls == []


@pytest.mark.parametrize(
    "response",
    [
        {
            "observed_evidence": {},
            "hypotheses": [],
            "recommendations": [],
            "waiver_candidates": [],
        },
        {
            "hypotheses": [{"point_ids": ["invented"], "explanation": "guess"}],
            "recommendations": [],
            "waiver_candidates": [],
        },
        {"hypotheses": [], "recommendations": "write tests", "waiver_candidates": []},
        {"hypotheses": [{}], "recommendations": [], "waiver_candidates": []},
    ],
)
def test_model_cannot_overwrite_observations_or_invent_references(response):
    document = _valid_document()
    coverage_record = decode_document(
        document, DurableTargetIdentity(document["target"]["identity"])
    )
    with pytest.raises(CoverageAnalysisError):
        CoverageAnalyzer(lambda prompt: response).analyze_coverage_record(
            coverage_record, None, ""
        )


def test_invalid_reference_diagnostics_aggregate_paths_and_categories():
    document = _valid_document()
    foreign_id = (
        "cp1:eyJjb2xsZWN0b3IiOnsibmF0aXZlX2tleSI6IjE6Zm9yZWlnbiIsInJlY29yZF90eX"
        "BlIjoidl9saW5lIn0sImhpZXJhcmNoeSI6IlRPUC5mb3JlaWduIiwibG9jYXRpb24iOnsiZW"
        "5kIjp7ImNvbHVtbiI6MiwibGluZSI6MX0sInNvdXJjZSI6InJ0bC9mb3JlaWduLnN2Iiwic3"
        "RhcnQiOnsiY29sdW1uIjoxLCJsaW5lIjoxfX0sIm1ldHJpYyI6ImxpbmUiLCJzdWJqZWN0Ij"
        "p7ImJhc2ljX2Jsb2NrIjowfX0"
    )
    assert decode_coverage_point_id(foreign_id) is not None
    response = {
        "hypotheses": [
            {"point_ids": [foreign_id], "explanation": "foreign"},
            {"point_ids": [foreign_id], "explanation": "duplicate"},
        ],
        "recommendations": [{"point_ids": ["cp1:x"], "action": "malformed"}],
        "waiver_candidates": [],
    }
    coverage_record = decode_document(
        document, DurableTargetIdentity(document["target"]["identity"])
    )

    with pytest.raises(CoverageAnalysisError) as captured:
        CoverageAnalyzer(lambda prompt: response).analyze_coverage_record(
            coverage_record, None, ""
        )

    message = str(captured.value)
    assert "/hypotheses/0/point_ids/0: cp1_not_in_record" in message
    assert "/hypotheses/1/point_ids/0: cp1_not_in_record" in message
    assert "/recommendations/0/point_ids/0: malformed_cp1" in message
    assert foreign_id not in message


_NOT_AN_RTL_POINT = "Candidate must identify an exact RTL Coverage Point"
_NOT_APPROVABLE = "Point is not eligible or reason is not an allowed approval reason"
_NEEDS_EVIDENCE = "Verified sources and supporting evidence are required for human review"


@pytest.mark.parametrize(
    "point,reason,evidence,proof,expected,expected_reason",
    [
        ("known", "excluded", "Unused hardware", "", "investigate", _NEEDS_EVIDENCE),
        ("unknown", "excluded", "Unused hardware", "", "forbidden", _NOT_AN_RTL_POINT),
        ("known", "constant", "", "", "forbidden", _NOT_APPROVABLE),
        ("known", "unreachable", "Hypothesis", "", "investigate", _NEEDS_EVIDENCE),
    ],
)
def test_candidates_are_screened_and_never_approved(
    point, reason, evidence, proof, expected, expected_reason
):
    document = _valid_document()
    point_id = document["points"][0]["id"] if point == "known" else "unknown"
    coverage_record = decode_document(
        document, DurableTargetIdentity(document["target"]["identity"])
    )
    candidate = {
        "point_id": point_id,
        "reason": reason,
        "evidence": evidence,
        "proof_reference": proof,
    }
    response = {"hypotheses": [], "recommendations": [], "waiver_candidates": [candidate]}
    report = (
        CoverageAnalyzer(lambda prompt: response)
        .analyze_coverage_record(coverage_record, None, "")
        .to_dict()
    )
    screened = report["waiver_candidates"][0]
    assert screened["screening"] == expected
    assert screened["screening_reason"] == expected_reason
    assert screened["approval"] == "not_approved"
    assert report["observed_evidence"]["points"][0]["disposition"] == {"kind": "eligible"}


@pytest.mark.parametrize(
    "candidate",
    [None, {}, {"point_id": 1, "reason": "excluded", "evidence": "", "proof_reference": ""}],
)
def test_malformed_candidate_rejects_the_model_response(candidate):
    document = _valid_document()
    coverage_record = decode_document(
        document, DurableTargetIdentity(document["target"]["identity"])
    )
    response = {"hypotheses": [], "recommendations": [], "waiver_candidates": [candidate]}
    with pytest.raises(CoverageAnalysisError, match=r"candidate|Candidate"):
        CoverageAnalyzer(lambda prompt: response).analyze_coverage_record(
            coverage_record, None, ""
        )


def test_duplicate_exact_point_candidates_are_forbidden():
    document = _valid_document()
    coverage_record = decode_document(
        document, DurableTargetIdentity(document["target"]["identity"])
    )
    candidate = {
        "point_id": document["points"][0]["id"],
        "reason": "excluded",
        "evidence": "Project excludes this hardware",
        "proof_reference": "",
    }
    response = {
        "hypotheses": [],
        "recommendations": [],
        "waiver_candidates": [candidate, candidate],
    }
    report = CoverageAnalyzer(lambda prompt: response).analyze_coverage_record(
        coverage_record, None, ""
    )
    duplicate = report.to_dict()["waiver_candidates"][1]
    assert duplicate["screening"] == "forbidden"
    assert duplicate["screening_reason"] == "Duplicate candidate for the same exact point"
    assert duplicate["approval"] == "not_approved"


def test_forged_source_snapshot_cannot_be_supplied_to_model():
    from booley.specialists.coverage_analysis import CoverageSourceClosure

    document = _valid_document()
    coverage_record = decode_document(
        document, DurableTargetIdentity(document["target"]["identity"])
    )
    snapshot = CoverageSourceClosure(
        coverage_record.target.identity,
        {
            "rtl/counter.sv": {
                "text": "SECRET",
                "category": "rtl",
                "sha256": document["source_closure"]["rtl"][0]["sha256"],
            }
        },
    )
    prompts = []

    def model(prompt):
        prompts.append(json.loads(prompt))
        return {"hypotheses": [], "recommendations": [], "waiver_candidates": []}

    report = (
        CoverageAnalyzer(model).analyze_coverage_record(coverage_record, snapshot, "").to_dict()
    )
    assert report["source_access"] == "report_only"
    assert prompts[0]["source_access"] == "report_only"
    assert "SECRET" not in json.dumps(prompts[0])


@pytest.mark.parametrize(
    "status,recommendation",
    [
        ("pass", "coverage_ready"),
        ("fail", "coverage_not_ready"),
        ("blocked", "coverage_evidence_blocked"),
        ("not_requested", "ungated_no_recommendation"),
    ],
)
def test_closure_recommendations_use_persisted_policy_not_simulation(status, recommendation):
    from dataclasses import replace
    from fractions import Fraction

    from booley.flows.sim.coverage_json import freeze_coverage_mapping
    from booley.flows.sim.coverage_policy import (
        ApprovedWaiverSet,
        CoverageCriterion,
        CoverageThreshold,
        evaluate_coverage_record,
    )
    from booley.flows.sim.coverage_record import derive_coverage_rollups

    document = _valid_document()
    document["tests"]["runs"][0]["simulation_verdict"] = "fail"
    document["collector"]["capabilities"][0].update(collection="supported", scoring="scored_v1")
    target = DurableTargetIdentity(document["target"]["identity"])
    coverage_record = decode_document(document, target)
    if status == "fail":
        points = tuple(
            replace(point, hits_by_run=freeze_coverage_mapping({}))
            for point in coverage_record.points
        )
        coverage_record = replace(
            coverage_record, points=points, rollups=derive_coverage_rollups(points)
        )
    criterion = (
        None
        if status == "not_requested"
        else CoverageCriterion(
            target,
            (CoverageThreshold("branch" if status == "blocked" else "line", Fraction(100)),),
            None,
        )
    )
    coverage_record = evaluate_coverage_record(
        coverage_record, criterion, ApprovedWaiverSet({}, "sha256:" + "a" * 64, ())
    )
    report = (
        CoverageAnalyzer(
            lambda prompt: {"hypotheses": [], "recommendations": [], "waiver_candidates": []}
        )
        .analyze_coverage_record(coverage_record, None, "")
        .to_dict()
    )
    assert report["closure_recommendation"] == recommendation
    assert report["observed_evidence"]["tests"]["runs"][0]["simulation_verdict"] == "fail"


@pytest.mark.parametrize(
    ("kind", "expected_reason"), [("testbench", _NOT_AN_RTL_POINT), ("fsm", _NOT_APPROVABLE)]
)
def test_non_rtl_and_unscored_native_points_cannot_be_waiver_candidates(kind, expected_reason):
    from dataclasses import replace

    from booley.flows.sim.coverage_record import derive_coverage_rollups
    from tests.flows.sim.test_coverage_record import _FSM_POINT_ID, _TESTBENCH_POINT_ID

    document = _valid_document()
    point = document["points"][0]
    if kind == "testbench":
        point["id"] = _TESTBENCH_POINT_ID
        point["identity"]["location"]["source"] = "tb/counter_tb.sv"
    else:
        point["id"] = _FSM_POINT_ID
        point["identity"]["metric"] = "fsm"
        point["identity"]["subject"] = {"machine": "counter_state", "transition": "RUN_to_WRAP"}
        point["identity"]["collector"] = {"record_type": "v_fsm", "native_key": "10:fsm-run-wrap"}
        document["collector"]["capabilities"] = [{"record_class": "fsm", "status": "reported"}]
    point["disposition"] = {"kind": "unscored", "reason": "outside_v1_scoring"}
    # Build the new rollup using the public codec/model seam before analysis.
    from booley.flows.sim.coverage_json import freeze_coverage_mapping
    from booley.flows.sim.coverage_record import CoveragePoint, CoveragePointIdentity

    identity = point["identity"]
    observation = CoveragePoint(
        point["id"],
        CoveragePointIdentity(
            identity["metric"],
            freeze_coverage_mapping(identity["location"]),
            identity["hierarchy"],
            freeze_coverage_mapping(identity["subject"]),
            freeze_coverage_mapping(identity["collector"]),
        ),
        point["hits_by_run"],
        freeze_coverage_mapping(point["disposition"]),
    )
    from booley.flows.sim.coverage_record import encode_coverage_record

    base = decode_document(
        _valid_document(), DurableTargetIdentity(document["target"]["identity"])
    )
    document["rollups"] = encode_coverage_record(
        replace(base, points=(observation,), rollups=derive_coverage_rollups((observation,)))
    )["rollups"]
    coverage_record = decode_document(
        document, DurableTargetIdentity(document["target"]["identity"])
    )
    response = {
        "hypotheses": [],
        "recommendations": [],
        "waiver_candidates": [
            {
                "point_id": point["id"],
                "reason": "excluded",
                "evidence": "Claim",
                "proof_reference": "",
            }
        ],
    }
    report = (
        CoverageAnalyzer(lambda prompt: response)
        .analyze_coverage_record(coverage_record, None, "")
        .to_dict()
    )
    assert report["waiver_candidates"][0]["screening"] == "forbidden"
    assert report["waiver_candidates"][0]["screening_reason"] == expected_reason


@pytest.mark.parametrize(
    ("hits", "expected", "expected_reason"),
    [
        ({}, "ready_for_human_review", "A human must accept or reject this candidate"),
        ({"run:smoke": 3}, "investigate", "Unreachability is contradicted by observed hits"),
    ],
)
def test_unreachable_needs_zero_hits_but_no_model_proof_reference(
    hits, expected, expected_reason
) -> None:
    """Observed hits contradict unreachability."""
    from dataclasses import replace
    from types import MappingProxyType

    # The unreachable-with-hits branch needs a verified on-disk source closure and a re-digested
    # record to reach through analyze_coverage_record; the screen is a pure function of its inputs.
    from booley.specialists.coverage_analysis import _candidate_screen

    document = _valid_document()
    coverage_record = decode_document(
        document, DurableTargetIdentity(document["target"]["identity"])
    )
    point = replace(coverage_record.points[0], hits_by_run=MappingProxyType(hits))
    rtl = {point.identity.source: "sha256:" + "a" * 64}
    item = {"reason": "unreachable", "evidence": "Tied off", "proof_reference": ""}

    # `object()` stands for the verified source closure; only its presence matters here.
    screening, reason = _candidate_screen(item, point, rtl, object())
    assert screening == expected
    assert reason == expected_reason


def test_analysis_input_carries_recomputed_rollups_and_evaluation(tmp_path):
    honest = _evaluated_coverage_record(1, 2, Fraction(50))
    paths = publish_coverage_record(tmp_path, honest)
    honest_manifest = json.loads(paths.coverage_record.read_text(encoding="utf-8"))
    manifest = json.loads(paths.coverage_record.read_text(encoding="utf-8"))
    manifest["rollups"][0].update(covered_points=0, percent=0.0)
    manifest["evaluation"]["status"] = "fail"
    paths.coverage_record.write_text(json.dumps(manifest), encoding="utf-8")

    loaded = load_coverage_record(paths.coverage_record, TARGET)
    report = (
        CoverageAnalyzer(
            lambda prompt: {"hypotheses": [], "recommendations": [], "waiver_candidates": []}
        )
        .analyze_coverage_record(loaded.coverage_record, None, "", summary=loaded.summary)
        .to_dict()
    )

    evidence = report["observed_evidence"]["coverage_record_manifest"]
    assert evidence["rollups"] == honest_manifest["rollups"]
    assert evidence["evaluation"] == honest_manifest["evaluation"]
    assert report["closure_recommendation"] == "coverage_ready"


def test_flag_on_candidates_carry_no_approval_or_proof_reference():
    coverage_record = decode_document(
        _valid_document(), DurableTargetIdentity("acme:demo:counter:1.0#sim_counter")
    )
    candidate = {"point_id": coverage_record.points[0].id, "reason": "excluded", "evidence": "x"}
    unknown = {**candidate, "point_id": "cp1:unknown"}

    def analyze(*candidates):
        response = {"hypotheses": [], "recommendations": [], "waiver_candidates": list(candidates)}
        analyzer = CoverageAnalyzer(lambda prompt: response, waiver_entries=True)
        return analyzer.analyze_coverage_record(coverage_record, None, "").to_dict()

    screened = analyze(candidate, unknown)["waiver_candidates"]

    assert [item["screening"] for item in screened] == ["investigate", "forbidden"]
    assert screened[0]["screening_reason"] == (
        "Verified sources and supporting evidence are required before writing a waiver entry"
    )
    for item in screened:
        assert item["source_lines_sha256"] is None
        assert "approval" not in item and "proof_reference" not in item
    assert analyze({**candidate, "reason": "other"})["waiver_candidates"][0][
        "screening_reason"
    ] == ("Point is not eligible or reason is not an allowed waiver reason")
    with pytest.raises(CoverageAnalysisError, match="Malformed waiver candidate"):
        analyze({**candidate, "proof_reference": ""})
