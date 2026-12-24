"""Current Coverage Record persistence through its public filesystem seam."""

from __future__ import annotations

import json
import os
from dataclasses import replace
from fractions import Fraction
from pathlib import Path

import pytest

from booley.flows.sim import coverage_sqlite
from booley.flows.sim.coverage_json import (
    MANIFEST_JSON,
    content_digest,
    coverage_mapping_document,
    freeze_coverage_mapping,
)
from booley.flows.sim.coverage_point_query_contract import CoverageRecordMetadata
from booley.flows.sim.coverage_policy import (
    CoverageCriterion,
    CoverageThreshold,
    WaiverSet,
    coverage_metrics,
    evaluate_coverage_record,
)
from booley.flows.sim.coverage_record import (
    CoveragePoint,
    CoveragePointIdentity,
    DurableTargetIdentity,
    derive_coverage_rollups,
    encode_coverage_point,
    encode_coverage_point_id,
)
from booley.flows.sim.coverage_record_types import (
    COVERAGE_RECORD_SCHEMA,
    MAX_MANIFEST_BYTES,
    CoverageRecordStoreError,
)
from booley.flows.sim.coverage_sqlite import (
    open_coverage_sqlite_query,
    open_coverage_sqlite_query_bytes,
    publish_coverage_record,
)
from tests.flows.sim.coverage_record_test_support import decode_document
from tests.flows.sim.test_coverage_record import _valid_document

TARGET = DurableTargetIdentity("acme:demo:counter:1.0#sim_counter")


def _coverage_record():
    return decode_document(_valid_document(), TARGET)


def test_nested_coverage_exact_and_over_limit_preserve_authoritative_hook_sidecars(
    tmp_path, monkeypatch
):
    from tests.flows.sim.test_endpoint_record_lifecycle import _successful_pre_sim_record

    _invocation, outcome = _successful_pre_sim_record(tmp_path, monkeypatch, "immutable")
    firing = outcome.pre_sim_firings[0]
    before = firing.path.read_bytes()
    attempt = firing.path.parent.parent
    coverage_record = _coverage_record()
    runs = tuple(
        replace(
            run,
            attributes=freeze_coverage_mapping(
                {
                    **dict(run.attributes),
                    "pre_sim": {
                        "status": "passed",
                        "returncode": 0,
                        "command_count": 2,
                        "elapsed_s": 0.1,
                        "stdout_tail": "s" * 8192,
                        "stderr_tail": "e" * 8192,
                    },
                }
            ),
        )
        for run in coverage_record.runs
    )
    coverage_record = replace(coverage_record, runs=runs)
    measured = publish_coverage_record(attempt / "measured", coverage_record)
    limit = measured.coverage_record.stat().st_size
    exact = publish_coverage_record(attempt / "exact", coverage_record, max_manifest_bytes=limit)
    assert exact.coverage_record.is_file()
    with pytest.raises(CoverageRecordStoreError):
        publish_coverage_record(attempt / "over", coverage_record, max_manifest_bytes=limit - 1)
    assert firing.path.read_bytes() == before
    assert not (attempt / "over/coverage.json").exists()
    assert not (attempt / "over/coverage.sqlite").exists()


def _invalid_coverage_record():
    coverage_record = _coverage_record()
    return replace(
        coverage_record,
        normalization=freeze_coverage_mapping({"status": "partial", "unrecognized_records": []}),
        rollups=(),
        collection=freeze_coverage_mapping({"status": "collector_error", "diagnostics": []}),
    )


def _large_coverage_record(point_count: int, covered: int | None = None):
    """Build *point_count* eligible line points; the first *covered* are hit (default all)."""
    base = _coverage_record()
    covered = point_count if covered is None else covered
    points = []
    for index in range(point_count):
        identity = CoveragePointIdentity(
            metric="line",
            location=freeze_coverage_mapping(
                {
                    "source": "rtl/counter.sv",
                    "start": {"line": index + 1, "column": 1},
                    "end": {"line": index + 1, "column": 2},
                }
            ),
            hierarchy="TOP.counter",
            subject=freeze_coverage_mapping({"basic_block": index}),
            collector=freeze_coverage_mapping(
                {"record_type": "v_line", "native_key": f"line:{index}"}
            ),
        )
        point = CoveragePoint(
            "pending",
            identity,
            {"run:reset": 1} if index < covered else {},
            freeze_coverage_mapping({"kind": "eligible"}),
        )
        encoded_identity = encode_coverage_point(point)["identity"]
        assert isinstance(encoded_identity, dict)
        points.append(replace(point, id=encode_coverage_point_id(encoded_identity)))
    frozen = tuple(sorted(points, key=lambda item: item.id))
    return replace(base, points=frozen, rollups=derive_coverage_rollups(frozen))


def _evaluated_coverage_record(
    covered: int, total: int, minimum: Fraction, *, scored: bool = True
):
    """Evaluate *covered* of *total* line points against a line floor of *minimum* percent.

    Without scored capability attributes the evaluation is ``blocked``.
    """
    coverage_record = _large_coverage_record(total, covered)
    attributes = {"collection": "supported", "scoring": "scored_v1"} if scored else {}
    capabilities = tuple(
        replace(capability, attributes=freeze_coverage_mapping(attributes))
        for capability in coverage_record.collector.capabilities
    )
    coverage_record = replace(
        coverage_record, collector=replace(coverage_record.collector, capabilities=capabilities)
    )
    criterion = CoverageCriterion(TARGET, (CoverageThreshold("line", minimum),), None)
    waivers = WaiverSet(freeze_coverage_mapping({"status": "disabled"}), "sha256:empty")
    return evaluate_coverage_record(coverage_record, criterion, waivers)


def _point(
    *, source: str, metric: str, line: int, hits: int, disposition: str, hierarchy: str
) -> CoveragePoint:
    identity = CoveragePointIdentity(
        metric=metric,
        location=freeze_coverage_mapping(
            {
                "source": source,
                "start": {"line": line, "column": 1},
                "end": {"line": line, "column": 2},
            }
        ),
        hierarchy=hierarchy,
        subject=freeze_coverage_mapping({"outcome": line}),
        collector=freeze_coverage_mapping(
            {"record_type": f"v_{metric}", "native_key": f"{source}:{metric}:{line}"}
        ),
    )
    disp_doc: dict[str, object] = {"kind": disposition}
    if disposition == "waived":
        disp_doc["waiver_file"] = f"{source}.toml"
        disp_doc["waiver_fingerprint"] = f"sha256:{'a' * 64}"
    point = CoveragePoint(
        "pending", identity, {"run:reset": hits} if hits else {}, freeze_coverage_mapping(disp_doc)
    )
    encoded_identity = encode_coverage_point(point)["identity"]
    assert isinstance(encoded_identity, dict)
    return replace(point, id=encode_coverage_point_id(encoded_identity))


def _source_coverage_record():
    base = _coverage_record()
    rows = (
        ("rtl/z.sv", "line", 1, 1, "eligible", "TOP.first"),
        ("rtl/z.sv", "line", 2, 0, "waived", "TOP.second"),
        ("rtl/a.sv", "branch", 3, 0, "eligible", "TOP.third"),
        ("tb/bench.sv", "expression", 4, 1, "unscored", "TOP.tb"),
        ("rtl/a.sv", "toggle", 5, 2, "eligible", "TOP.fourth"),
        ("rtl/a.sv", "cover_property", 6, 1, "eligible", "TOP.fifth"),
    )
    points = tuple(
        _point(
            source=source,
            metric=metric,
            line=line,
            hits=hits,
            disposition=disposition,
            hierarchy=hierarchy,
        )
        for source, metric, line, hits, disposition, hierarchy in rows
    )
    return replace(base, points=points, rollups=derive_coverage_rollups(points))


def test_publish_separates_summary_from_lossless_points(tmp_path: Path) -> None:
    paths = publish_coverage_record(tmp_path, _coverage_record())

    manifest = json.loads(paths.coverage_record.read_text(encoding="utf-8"))
    assert manifest["$schema"] == COVERAGE_RECORD_SCHEMA
    assert manifest["scoring"] == {"status": "valid", "reason": None}
    assert "points" not in manifest
    assert manifest["rollups"][0]["percent"] == 100.0
    assert manifest["evaluation"]["status"] == "not_requested"
    assert manifest["point_store"]["$schema"] == "booley.coverage-sqlite/v1"
    assert manifest["point_store"]["path"] == "coverage.sqlite"
    assert manifest["point_store"]["encoding"] == "sqlite3"
    assert manifest["point_store"]["bytes"] == paths.points.stat().st_size
    assert manifest["point_store"]["sha256"] == content_digest(paths.points.read_bytes())
    assert manifest["point_store"]["point_count"] == 1
    assert paths.points.name == "coverage.sqlite"
    assert [item["source"] for item in manifest["source_rollups"]] == ["rtl/counter.sv"]
    assert [item["metric"] for item in manifest["source_rollups"][0]["rollups"]] == [
        "line",
        "branch",
        "expression",
        "toggle",
    ]
    assert manifest["source_rollups"][0]["rollups"][0]["percent"] == 100.0
    assert paths.points.is_file()

    expected = _coverage_record()
    with open_coverage_sqlite_query(paths.coverage_record) as query:
        assert query.metadata.summary.document["source_rollups"][0]["source"] == "rtl/counter.sv"
        assert query.metadata == CoverageRecordMetadata.from_record(
            expected, len(expected.points), query.metadata.summary
        )
        assert tuple(item.point for item in query.points(limit=100).items) == expected.points
        assert not hasattr(query.metadata, "schema")
        assert paths.metadata == query.metadata


def test_invalid_scoring_summary_and_deep_load_retain_points(tmp_path: Path) -> None:
    paths = publish_coverage_record(tmp_path, _invalid_coverage_record())
    manifest = json.loads(paths.coverage_record.read_text(encoding="utf-8"))

    assert manifest["scoring"] == {"status": "invalid", "reason": "collector_error"}
    assert manifest["rollups"] == []
    assert manifest["source_rollups"] == []
    with open_coverage_sqlite_query(paths.coverage_record) as query:
        assert query.metadata.summary.document["scoring"] == {
            "reason": "collector_error",
            "status": "invalid",
        }
        assert query.metadata.total_points > 0
        assert query.metadata.rollups == ()


def test_manifest_has_canonical_per_source_rollups(tmp_path: Path) -> None:
    paths = publish_coverage_record(tmp_path, _source_coverage_record())
    manifest = json.loads(paths.coverage_record.read_text(encoding="utf-8"))

    assert [item["source"] for item in manifest["source_rollups"]] == [
        "rtl/a.sv",
        "rtl/z.sv",
        "tb/bench.sv",
    ]
    assert all(
        [rollup["metric"] for rollup in source["rollups"]]
        == ["line", "branch", "expression", "toggle"]
        for source in manifest["source_rollups"]
    )
    by_source = {item["source"]: item["rollups"] for item in manifest["source_rollups"]}
    z_line = by_source["rtl/z.sv"][0]
    assert z_line == {
        "metric": "line",
        "semantics": (
            "One Verilator basic-block point; covered when its count is greater than zero."
        ),
        "total_points": 2,
        "eligible_points": 1,
        "covered_points": 1,
        "waived_points": 1,
        "percent": 100.0,
    }
    assert by_source["rtl/a.sv"][1]["percent"] == 0.0
    assert by_source["rtl/a.sv"][3]["percent"] == 100.0
    assert by_source["tb/bench.sv"][2]["total_points"] == 1
    assert by_source["tb/bench.sv"][2]["eligible_points"] == 0
    assert by_source["tb/bench.sv"][2]["percent"] is None
    assert all(
        rollup["metric"] != "cover_property"
        for source in manifest["source_rollups"]
        for rollup in source["rollups"]
    )


def test_publish_rejects_oversized_manifest_and_removes_point_store(tmp_path: Path) -> None:
    with pytest.raises(CoverageRecordStoreError) as error:
        publish_coverage_record(tmp_path, _coverage_record(), max_manifest_bytes=1)

    assert error.value.code == "COV_MANIFEST_LIMIT"
    assert not (tmp_path / "coverage.json").exists()
    assert not (tmp_path / "coverage.sqlite").exists()


def test_publish_decodes_nothing_it_just_encoded(tmp_path: Path, monkeypatch) -> None:
    def refuse_decode(*args, **kwargs):
        raise AssertionError("publication must not decode the manifest it just encoded")

    with monkeypatch.context() as patched:
        patched.setattr(coverage_sqlite, "decode_manifest", refuse_decode)
        paths = publish_coverage_record(tmp_path, _coverage_record())

    expected = _coverage_record()
    with open_coverage_sqlite_query(paths.coverage_record) as query:
        assert query.metadata == CoverageRecordMetadata.from_record(
            expected, len(expected.points), query.metadata.summary
        )
        assert tuple(item.point for item in query.points(limit=100).items) == expected.points


def test_failed_manifest_link_removes_point_store(tmp_path: Path, monkeypatch) -> None:
    real_link = os.link
    linked_names: list[str] = []

    def link_unless_manifest(source, destination, *args, **kwargs):
        linked_names.append(Path(destination).name)
        if Path(destination).name == "coverage.json":
            raise OSError("injected manifest link failure")
        return real_link(source, destination, *args, **kwargs)

    monkeypatch.setattr(os, "link", link_unless_manifest)

    with pytest.raises(OSError, match="injected manifest link failure"):
        publish_coverage_record(tmp_path, _coverage_record())

    assert "coverage.sqlite" in linked_names
    assert not (tmp_path / "coverage.json").exists()
    assert not (tmp_path / "coverage.sqlite").exists()


@pytest.mark.parametrize("name", ["coverage.sqlite", "coverage.json"])
def test_publish_never_replaces_an_existing_coverage_record_file(
    tmp_path: Path, name: str
) -> None:
    existing = tmp_path / name
    existing.write_bytes(b"owned")

    with pytest.raises(CoverageRecordStoreError, match="cannot replace"):
        publish_coverage_record(tmp_path, _coverage_record())

    assert existing.read_bytes() == b"owned"
    if name == "coverage.json":
        assert not (tmp_path / "coverage.sqlite").exists()


def test_deep_reader_rejects_linked_point_storage(tmp_path: Path) -> None:
    paths = publish_coverage_record(tmp_path, _coverage_record())
    retained = tmp_path / "retained.sqlite"
    paths.points.rename(retained)
    paths.points.symlink_to(retained.name)

    with pytest.raises(CoverageRecordStoreError) as error:
        open_coverage_sqlite_query(paths.coverage_record)
    assert error.value.code == "COV_PATH_UNSAFE"


def test_manifest_reader_rejects_linked_parent(tmp_path: Path) -> None:
    retained = tmp_path / "retained"
    paths = publish_coverage_record(retained, _coverage_record())
    linked = tmp_path / "linked"
    linked.symlink_to(retained, target_is_directory=True)

    with pytest.raises(CoverageRecordStoreError) as error:
        open_coverage_sqlite_query(linked / paths.coverage_record.name)

    assert error.value.code == "COV_PATH_UNSAFE"


def _open_bytes(path: Path):
    return open_coverage_sqlite_query_bytes(path, path.read_bytes())


@pytest.mark.parametrize("reader", [open_coverage_sqlite_query, _open_bytes])
@pytest.mark.parametrize(
    "schema",
    [
        pytest.param("booley.coverage-record/v2", id="v2"),
        pytest.param("booley.coverage-campaign/v5", id="campaign_v5"),
        pytest.param([], id="list"),
        pytest.param({}, id="dict"),
        pytest.param(5, id="int"),
        pytest.param(None, id="none"),
    ],
)
def test_readers_report_an_unknown_or_non_string_schema_as_unsupported(
    tmp_path: Path, reader, schema: object
) -> None:
    path = tmp_path / "coverage.json"
    document = _valid_document()
    document["$schema"] = schema
    path.write_text(json.dumps(document), encoding="utf-8")

    with pytest.raises(CoverageRecordStoreError) as error:
        reader(path)

    assert error.value.code == "COV_SCHEMA_VERSION_UNSUPPORTED"
    if schema == "booley.coverage-record/v2":
        assert "recollect coverage" in str(error.value)


def test_large_coverage_record_keeps_manifest_and_summary_work_constant(tmp_path: Path) -> None:
    small = publish_coverage_record(tmp_path / "small", _coverage_record())
    large_coverage_record = _large_coverage_record(40_000)
    large = publish_coverage_record(tmp_path / "large", large_coverage_record)
    small_manifest = small.coverage_record.read_bytes()
    large_manifest = large.coverage_record.read_bytes()

    point_store = json.loads(large_manifest)["point_store"]

    assert len(large_manifest) - len(small_manifest) < 128
    assert point_store["point_count"] == 40_000
    assert large.points.stat().st_size == point_store["bytes"]


def _break_manifest(cjson: Path, damage) -> None:
    manifest = json.loads(cjson.read_bytes())
    damage(manifest)
    cjson.write_bytes(json.dumps(manifest).encode())


def _drop_run_identity(manifest: dict) -> None:
    del manifest["tests"]["runs"][0]["test_run"]


def _drop_member(manifest: dict) -> None:
    del manifest["normalization"]


def _wrong_type(manifest: dict) -> None:
    manifest["tests"] = []


def _damage_pages(store: Path) -> None:
    raw = store.read_bytes()
    store.write_bytes(raw[:4096] + bytes(len(raw) - 4096))


# case -> (the damage, the file it names, the code of its refusal)
_UNREADABLE = {
    "not-json": (lambda cj: cj.write_bytes(b"{not json"), "coverage.json", "COV_MANIFEST_FORMAT"),
    "not-an-object": (lambda cj: cj.write_bytes(b"[]"), "coverage.json", "COV_MANIFEST_FORMAT"),
    "missing-member": (
        lambda cj: _break_manifest(cj, _drop_member),
        "coverage.json",
        "COV_MANIFEST_FORMAT",
    ),
    "wrong-type": (
        lambda cj: _break_manifest(cj, _wrong_type),
        "coverage.json",
        "COV_MANIFEST_FORMAT",
    ),
    "run-without-identity": (
        lambda cj: _break_manifest(cj, _drop_run_identity),
        "coverage.json",
        "COV_MANIFEST_FORMAT",
    ),
    "truncated-store": (
        lambda cj: (cj.parent / "coverage.sqlite").write_bytes(
            (cj.parent / "coverage.sqlite").read_bytes()[:-8]
        ),
        "coverage.sqlite",
        "COV_POINT_FORMAT",
    ),
    "not-sqlite": (
        lambda cj: (cj.parent / "coverage.sqlite").write_bytes(
            b"x" * (cj.parent / "coverage.sqlite").stat().st_size
        ),
        "coverage.sqlite",
        "COV_POINT_FORMAT",
    ),
    "damaged-pages": (
        lambda cj: _damage_pages(cj.parent / "coverage.sqlite"),
        "coverage.sqlite",
        "COV_POINT_FORMAT",
    ),
    "missing-store": (
        lambda cj: (cj.parent / "coverage.sqlite").unlink(),
        "coverage.sqlite",
        "COV_PATH_UNSAFE",
    ),
}


@pytest.mark.parametrize("case", list(_UNREADABLE))
def test_an_unreadable_record_names_its_file_and_the_remedy(tmp_path: Path, case: str) -> None:
    """Damage found on open or by a query is one refusal: the file's path, then what to do."""
    damage, name, code = _UNREADABLE[case]
    cjson = publish_coverage_record(tmp_path, _large_coverage_record(400)).coverage_record
    damage(cjson)

    with (
        pytest.raises(CoverageRecordStoreError) as error,
        open_coverage_sqlite_query(cjson) as query,
    ):
        query.points(limit=100)

    assert error.value.code == code
    assert str(tmp_path / name) in str(error.value)
    assert "recollect coverage" in str(error.value)


# Pinned on the SQLite point-store cutover (#6733 / ADR 0103): the sha256 of the manifest
# Booley writes for ``_evaluated_coverage_record(1, 2, Fraction(50))``, with the
# SQLite-build-dependent ``point_store.sha256`` and ``point_store.bytes`` dropped.
_PRE_CHANGE_MANIFEST_SHA256 = (
    "sha256:af60efa00541ab0900ed9a2a3a3ca9356f5e9fbdbe99bd45d3ce31498366d157"
)


def test_a_scored_coverage_record_written_before_the_change_reloads_unchanged(
    tmp_path: Path,
) -> None:
    evaluated = _evaluated_coverage_record(1, 2, Fraction(50))
    assert evaluated.evaluation["status"] == "pass"
    paths = publish_coverage_record(tmp_path, evaluated)
    stored = json.loads(paths.coverage_record.read_text(encoding="utf-8"))
    pinned = json.loads(paths.coverage_record.read_text(encoding="utf-8"))
    for volatile in ("sha256", "bytes"):
        del pinned["point_store"][volatile]
    assert content_digest(MANIFEST_JSON.encode(pinned)) == _PRE_CHANGE_MANIFEST_SHA256

    with open_coverage_sqlite_query(paths.coverage_record) as query:
        summary = coverage_mapping_document(query.metadata.summary.document)
        assert query.metadata == CoverageRecordMetadata.from_record(
            evaluated, len(evaluated.points), query.metadata.summary
        )
        assert tuple(item.point for item in query.points(limit=100).items) == evaluated.points
        assert summary["rollups"] == stored["rollups"]
        assert summary["evaluation"] == stored["evaluation"]
        assert coverage_metrics(query.metadata) == coverage_metrics(evaluated)


@pytest.mark.parametrize(
    ("case", "code"),
    [("oversized", "COV_MANIFEST_LIMIT"), ("huge-integer", "COV_MANIFEST_FORMAT")],
)
def test_manifest_read_ceiling_keeps_its_codes(tmp_path: Path, case: str, code: str) -> None:
    paths = publish_coverage_record(tmp_path, _coverage_record())
    if case == "oversized":
        raw = b" " * (MAX_MANIFEST_BYTES + 1)
    else:
        # Python refuses to convert an integer of more than 4,300 digits.
        raw = b'{"$schema": 1' + b"0" * 5_000 + b"}"
    paths.coverage_record.write_bytes(raw)

    for reader in (open_coverage_sqlite_query, _open_bytes):
        with pytest.raises(CoverageRecordStoreError) as error:
            reader(paths.coverage_record)
        assert error.value.code == code
