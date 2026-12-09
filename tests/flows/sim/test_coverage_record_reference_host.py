"""Cases from ``test_coverage_record_reference.py`` that exercise real OS behavior on a Windows host."""

from __future__ import annotations

from pathlib import Path

import pytest

from booley.flows.sim import coverage_reference
from booley.flows.sim.coverage_reference import (
    CoverageRecordReference,
    CoverageRecordReferenceError,
    encode_coverage_record_reference,
    publish_coverage_record_reference,
    resolve_coverage_record_reference,
)
from tests.flows.sim.test_coverage_record import _valid_document
from tests.flows.sim.test_coverage_record_reference import (
    _SIMULATION_ATTEMPT_ID,
    _TARGET_IDENTITY,
    _TARGET_SELECTOR,
    _nested_coverage_record,
    _reference,
    _rewrite_reference,
    project_alias,  # noqa: F401  (fixture)
    published,  # noqa: F401  (fixture)
)


def test_resolver_authenticates_real_nested_coverage_record_at_exact_attempt_path(
    tmp_path: Path,
) -> None:
    target = tmp_path / "targets" / _TARGET_SELECTOR
    nested = _nested_coverage_record(target)
    path = target / "coverage.json"
    publish_coverage_record_reference(path, _reference(target, nested))

    resolved = resolve_coverage_record_reference(path)

    assert resolved.coverage_record_path == nested
    assert (
        resolved.loaded.coverage_record.coverage_record_id
        == _valid_document()["coverage_record_id"]
    )
    assert resolved.loaded.coverage_record.target.identity == _TARGET_IDENTITY


def test_resolver_decodes_authenticated_reference_bytes_during_path_swap(
    published,  # noqa: F811 -- shared fixture keeps its required name
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target, _, value = published
    honest = encode_coverage_record_reference(value)
    substitute = _rewrite_reference(value, ("producer_invocation_id",), 20)
    path = target / "coverage.json"
    path.write_bytes(honest)
    original = coverage_reference.decode_coverage_record_reference

    def swap_after_authenticated_read(raw: bytes) -> CoverageRecordReference:
        path.write_bytes(substitute)
        return original(raw)

    monkeypatch.setattr(
        coverage_reference, "decode_coverage_record_reference", swap_after_authenticated_read
    )
    resolved = coverage_reference.resolve_coverage_record_reference(path)

    assert resolved.reference.document["producer_invocation_id"] == 19
    assert path.read_bytes() == substitute


def test_resolver_rejects_linked_reference_and_nested_path_components(published) -> None:  # noqa: F811 -- shared fixture keeps its required name
    target, _, value = published
    real_reference = target / "real-reference.json"
    real_reference.write_bytes(encode_coverage_record_reference(value))
    (target / "coverage.json").symlink_to(real_reference.name)
    with pytest.raises(CoverageRecordReferenceError, match="not a regular file"):
        resolve_coverage_record_reference(target / "coverage.json")

    (target / "coverage.json").unlink()
    actual_work_items = target / "record" / "work-items"
    moved_work_items = target / "record" / "real-work-items"
    actual_work_items.rename(moved_work_items)
    actual_work_items.symlink_to(moved_work_items.name)
    (target / "coverage.json").write_bytes(encode_coverage_record_reference(value))
    with pytest.raises(CoverageRecordReferenceError, match="contains a link"):
        resolve_coverage_record_reference(target / "coverage.json")


def test_resolver_rejects_attempt_identity_as_unrelated_path_substring(tmp_path: Path) -> None:
    target = tmp_path / "targets" / _TARGET_SELECTOR
    honest = _nested_coverage_record(target)
    misleading = (
        target
        / "record"
        / "work-items"
        / "prefix-0123456789abcdef-suffix"
        / "attempts"
        / f"0001-prefix-{_SIMULATION_ATTEMPT_ID}-suffix"
        / "coverage-record"
        / "coverage.json"
    )
    misleading.parent.mkdir(parents=True)
    misleading.write_bytes(honest.read_bytes())
    (misleading.parent / "coverage.sqlite").write_bytes(
        (honest.parent / "coverage.sqlite").read_bytes()
    )
    value = _reference(target, misleading)
    path = target / "coverage.json"
    path.write_bytes(encode_coverage_record_reference(value))

    with pytest.raises(CoverageRecordReferenceError, match="Attempt identity"):
        resolve_coverage_record_reference(path)


def test_image_alias_public_references(project_alias):  # noqa: F811 -- shared fixture keeps its required name
    alias, target = project_alias
    origin = target / "sim/12/targets/sim_counter"
    nested = _nested_coverage_record(origin)
    reference = _reference(origin, nested)
    public = origin / "coverage.json"
    publish_coverage_record_reference(public, reference)
    resolved = resolve_coverage_record_reference(alias / public.relative_to(target))
    assert resolved.reference_path == public
    assert resolved.coverage_record_path == nested
    (target / "linked").symlink_to(target, target_is_directory=True)
    with pytest.raises((ValueError, OSError), match=r"link|regular"):
        resolve_coverage_record_reference(alias / "linked" / public.relative_to(target))
