"""Per-point coverage waiver entries behind ``coverage-waivers-v2`` (ADR 0097)."""

from __future__ import annotations

import gzip
import hashlib
import os
from collections.abc import Callable, Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from booley.flows.sim.coverage_policy import evaluate_coverage_record
from booley.flows.sim.coverage_record import CoveragePoint, CoverageRecord, DurableTargetIdentity
from booley.flows.sim.coverage_reference import resolve_coverage_record_reference
from booley.flows.sim.coverage_waivers import (
    CoverageRepositoryRoots,
    CoverageWaiverValidationError,
    load_approved_waiver_set,
)
from tests.flows.sim.test_coverage_flow import _coverage, _coverage_project, _SplitMetricsExecution
from tests.flows.sim.test_coverage_policy import _TARGET
from tests.flows.sim.test_coverage_record import _BRANCH_POINT_ID, _POINT_ID, _TESTBENCH_POINT_ID
from tests.flows.sim.test_coverage_waivers import _CONFIG, _coverage_record, _criterion, _roots

_OTHER_TARGET = DurableTargetIdentity("acme:demo:counter:1.0#sim_other")
_FLOW_TARGET = "acme:demo:counter:1#sim_0"
_WAIVER_FILE = "rtl/counter.sv.toml"
# _POINT_ID sits on line 10 and _BRANCH_POINT_ID on line 12; line 13 holds no point.
_RTL = [f"  logic signal_{number};".encode() for number in range(1, 15)]


def _sha256(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _entry(point_id: str, line: bytes, **fields: str) -> dict[str, str]:
    return {
        "point_id": point_id,
        "reason": "excluded",
        "justification": "Reserved behavior is intentionally excluded.",
        "source_lines_sha256": _sha256(line),
        **fields,
    }


def _document(*entries: Mapping[str, str]) -> str:
    text = 'schema = "booley.coverage-waivers/v2"\n'
    for entry in entries:
        text += "\n[[waiver]]\n" + "".join(f'{key} = "{value}"\n' for key, value in entry.items())
    return text


def _line_entry(**fields: str) -> dict[str, str]:
    return _entry(_POINT_ID, _RTL[9], **fields)


def _branch_entry(**fields: str) -> dict[str, str]:
    return _entry(_BRANCH_POINT_ID, _RTL[11], **fields)


def _write_rtl(roots: CoverageRepositoryRoots, lines: list[bytes]) -> bytes:
    source = roots.rtl_repository / "rtl" / "counter.sv"
    source.parent.mkdir(exist_ok=True)
    raw = b"".join(line + b"\n" for line in lines)
    source.write_bytes(raw)
    return raw


def _write_waivers(roots: CoverageRepositoryRoots, *entries: Mapping[str, str]) -> Path:
    path = roots.project_data_repository / "coverage-waivers" / _WAIVER_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(_document(*entries).encode())
    return path


def _load(roots: CoverageRepositoryRoots, *, per_point_entries: bool = True):
    config = replace(_CONFIG, per_point_entries=True) if per_point_entries else _CONFIG
    return load_approved_waiver_set(config, roots, known_targets=(_TARGET, _OTHER_TARGET))


def _record(raw: bytes) -> CoverageRecord:
    """A record holding both fixture points, collected from the RTL bytes *raw*."""
    record = _coverage_record()
    uncovered, covered = record.points
    return replace(
        record,
        points=(uncovered, replace(covered, id=_BRANCH_POINT_ID)),
        source_closure={"rtl": ({"path": "rtl/counter.sv", "sha256": _sha256(raw)},)},
    )


def _evaluate(roots: CoverageRepositoryRoots, record: CoverageRecord) -> CoverageRecord:
    return evaluate_coverage_record(record, None, _load(roots))


def _dispositions(record: CoverageRecord) -> dict[str, str]:
    return {point.id: str(point.disposition["kind"]) for point in record.points}


def _provenance(record: CoverageRecord, point_id: str) -> dict[str, object]:
    point = next(point for point in record.points if point.id == point_id)
    return dict(point.disposition["provenance"])


def _stale_messages(record: CoverageRecord) -> list[str]:
    return [item.message for item in record.findings if item.code == "COV_WAIVER_ENTRY_STALE"]


@pytest.mark.parametrize("scope", ["every-target", "own-target", "other-target"])
def test_entry_scope(tmp_path: Path, scope: str) -> None:
    roots = _roots(tmp_path)
    raw = _write_rtl(roots, _RTL)
    targets = {
        "every-target": {},
        "own-target": {"target": str(_TARGET)},
        "other-target": {"target": str(_OTHER_TARGET)},
    }
    _write_waivers(roots, _line_entry(**targets[scope]))

    evaluated = _evaluate(roots, _record(raw))

    assert _stale_messages(evaluated) == []
    if scope == "other-target":
        assert _dispositions(evaluated)[_POINT_ID] == "eligible"
        return
    assert _dispositions(evaluated) == {_POINT_ID: "waived", _BRANCH_POINT_ID: "eligible"}
    assert _provenance(evaluated, _POINT_ID) == {
        "waiver_file": _WAIVER_FILE,
        "point_id": _POINT_ID,
        "target": None if scope == "every-target" else str(_TARGET),
        "reason": "excluded",
        "justification": "Reserved behavior is intentionally excluded.",
    }
    if scope == "every-target":
        record = _record(raw)
        elsewhere = replace(record, target=replace(record.target, identity=str(_OTHER_TARGET)))
        assert _dispositions(_evaluate(roots, elsewhere))[_POINT_ID] == "waived"
        without_point = replace(record, points=record.points[1:])
        assert _stale_messages(_evaluate(roots, without_point)) == []
        incompatible = replace(record, normalization={"status": "incompatible"})
        assert "waived" not in _dispositions(_evaluate(roots, incompatible)).values()


def test_targeted_entry_is_recorded_over_target_less(tmp_path: Path) -> None:
    roots = _roots(tmp_path)
    raw = _write_rtl(roots, _RTL)
    _write_waivers(roots, _line_entry(), _line_entry(target=str(_TARGET)))

    evaluated = _evaluate(roots, _record(raw))

    assert _provenance(evaluated, _POINT_ID)["target"] == str(_TARGET)


def test_edit_below_the_point_keeps_the_waiver(tmp_path: Path) -> None:
    roots = _roots(tmp_path)
    _write_waivers(roots, _line_entry(), _branch_entry())
    raw = _write_rtl(roots, [*_RTL[:12], b"  logic renamed;", *_RTL[13:]])

    evaluated = _evaluate(roots, _record(raw))

    assert _dispositions(evaluated) == {_POINT_ID: "waived", _BRANCH_POINT_ID: "waived"}
    assert _stale_messages(evaluated) == []


def test_changed_point_line_is_stale_and_costs_only_itself(tmp_path: Path) -> None:
    roots = _roots(tmp_path)
    _write_waivers(roots, _line_entry(), _branch_entry())
    raw = _write_rtl(roots, [*_RTL[:9], b"  logic renamed;", *_RTL[10:]])

    evaluated = evaluate_coverage_record(_record(raw), _criterion(), _load(roots))

    assert _dispositions(evaluated) == {_POINT_ID: "eligible", _BRANCH_POINT_ID: "waived"}
    [message] = _stale_messages(evaluated)
    for expected in (_WAIVER_FILE, _POINT_ID, str(_TARGET), "source lines changed"):
        assert expected in message
    assert [item.severity for item in evaluated.findings] == ["warning"]
    assert evaluated.evaluation["status"] == "fail"
    assert evaluated.evaluation["diagnostics"] == ()


def _with_first_point(
    record: CoverageRecord, change: Callable[[CoveragePoint], CoveragePoint]
) -> CoverageRecord:
    first, second = record.points
    return replace(record, points=(change(first), second))


def _unscored(point: CoveragePoint) -> CoveragePoint:
    return replace(point, disposition={"kind": "unscored"})


@pytest.mark.parametrize(
    ("case", "reason"),
    [
        ("point_gone", "point is not in this Target's Coverage Record"),
        ("ambiguous", "point id matches more than one point"),
        ("other_file", "point belongs to another RTL file"),
        ("unscorable", "point is not scorable"),
        ("not_as_collected", "RTL source is not available as collected"),
        ("source_missing", "RTL source is not available as collected"),
    ],
    ids=["point_gone", "ambiguous", "other_file", "unscorable", "stale_source", "no_source"],
)
def test_stale_entry_reasons(tmp_path: Path, case: str, reason: str) -> None:
    roots = _roots(tmp_path)
    raw = _write_rtl(roots, _RTL)
    record = _record(raw)
    entry = _line_entry()
    if case == "point_gone":
        entry = _line_entry(target=str(_TARGET))
        record = replace(record, points=record.points[1:])
    elif case == "ambiguous":
        record = replace(record, points=(*record.points, record.points[0]))
    elif case == "other_file":
        entry = _entry(_TESTBENCH_POINT_ID, _RTL[9])
        record = _with_first_point(
            record,
            lambda point: replace(
                point,
                id=_TESTBENCH_POINT_ID,
                identity=replace(point.identity, location={"source": "tb/counter_tb.sv"}),
            ),
        )
    elif case == "unscorable":
        record = _with_first_point(record, _unscored)
    elif case == "not_as_collected":
        record = _record(raw + b"// collected from other bytes\n")
    _write_waivers(roots, entry)
    if case == "source_missing":
        (roots.rtl_repository / "rtl" / "counter.sv").unlink()

    evaluated = _evaluate(roots, record)

    [message] = _stale_messages(evaluated)
    assert reason in message
    assert "waived" not in _dispositions(evaluated).values()
    assert evaluated.evaluation["status"] == "not_requested"


def test_unknown_target_entry_is_a_stale_advisory(tmp_path: Path) -> None:
    roots = _roots(tmp_path)
    raw = _write_rtl(roots, _RTL)
    _write_waivers(roots, _line_entry(target="acme:demo:counter:1.0#gone"))

    waivers = _load(roots)

    [advisory] = waivers.advisories
    assert (advisory.severity, advisory.code) == ("warning", "COV_WAIVER_ENTRY_STALE")
    for expected in (_WAIVER_FILE, _POINT_ID, "#gone", "not a known Target"):
        assert expected in advisory.message
    evaluated = evaluate_coverage_record(_record(raw), None, waivers)
    assert _dispositions(evaluated)[_POINT_ID] == "eligible"
    assert evaluated.findings == ()


def test_non_toml_file_changes_nothing(tmp_path: Path) -> None:
    roots = _roots(tmp_path)
    raw = _write_rtl(roots, _RTL)
    waiver_file = _write_waivers(roots, _line_entry())
    before = _load(roots)
    notes = waiver_file.with_name("notes.txt")
    notes.write_bytes(b"not a waiver, not a proof\n")
    locked = waiver_file.with_name("locked.txt")
    locked.write_bytes(b"unreadable\n")
    locked.chmod(0)

    after = _load(roots)

    assert after.digest == before.digest
    assert after.match(_record(raw)) == before.match(_record(raw))
    assert len(after.match(_record(raw)).waivers) == 1


@pytest.mark.skipif(
    os.name == "nt" or os.geteuid() == 0, reason="needs a directory mode that denies reading"
)
def test_unreadable_waiver_subdirectory_blocks(tmp_path: Path) -> None:
    roots = _roots(tmp_path)
    locked = _write_waivers(roots, _line_entry()).parent / "locked"
    locked.mkdir()
    locked.chmod(0)

    try:
        with pytest.raises(CoverageWaiverValidationError) as raised:
            _load(roots)
    finally:
        locked.chmod(0o700)

    [finding] = raised.value.findings
    assert finding.code == "COV_WAIVER_DIRECTORY_UNREADABLE"
    assert finding.message.startswith("rtl/locked: ")


@pytest.mark.parametrize(
    "change", [{"justification": "Another reason."}, {"target": str(_TARGET)}]
)
def test_waiver_set_digest_follows_the_entries(tmp_path: Path, change: dict[str, str]) -> None:
    roots = _roots(tmp_path)
    _write_waivers(roots, _line_entry())
    before = _load(roots).digest
    _write_waivers(roots, _line_entry(**change))

    assert _load(roots).digest != before


def test_source_lines_digest_is_pinned() -> None:
    """The persisted digest format of ADR 0097: lines without terminators, joined by LF."""
    from booley.flows.sim.coverage_waiver_entries import source_lines_sha256

    source = b"module counter;\n  logic a;\n  logic b;\nendmodule\n"
    single = "sha256:1477cc92c977bc45e8bb0536133f7e7c1c8b550ab64dad3ba07715dfbb39b8d1"
    multi = "sha256:8faa12b86ce4539191218b89a814f7b358ad2798ed1329006dd00970bb1b8615"

    assert source_lines_sha256(source, 2, 2) == single
    assert source_lines_sha256(source, 2, 3) == multi
    assert source_lines_sha256(source.replace(b"\n", b"\r\n"), 2, 3) == multi
    assert source_lines_sha256(source, 5, 5) is None


def test_flag_off_refuses_an_entry_file_as_unsupported_schema(tmp_path: Path) -> None:
    roots = _roots(tmp_path)
    _write_rtl(roots, _RTL)
    _write_waivers(roots, _line_entry())

    with pytest.raises(CoverageWaiverValidationError) as raised:
        _load(roots, per_point_entries=False)

    assert "COV_WAIVER_SCHEMA_UNSUPPORTED" in [item.code for item in raised.value.findings]


def _flag_on_project(root: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A coverage Project with the flag on; return the waiver file path."""
    data = _coverage_project(root, monkeypatch)
    # Written directly: the feature_flags fixture would register a test flag of the same
    # name and hide a missing registration.
    (data / "booley.toml").write_bytes(
        b'[features]\nenable = ["coverage-waivers-v2"]\n'
        b'[coverage.waivers]\nanchor = "project_data_repository"\ndirectory = "waivers"\n'
    )
    path = data / "waivers" / _WAIVER_FILE
    path.parent.mkdir(parents=True)
    return path


def _published(reports: Path) -> tuple[Path, CoverageRecord]:
    path = next(reports.rglob("targets/sim_0/coverage.json"))
    return path, resolve_coverage_record_reference(path).loaded.coverage_record


def test_flag_on_entries_waive_and_stale_entries_only_warn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    waiver_file = _flag_on_project(tmp_path, monkeypatch)
    lines = [b"module counter;", b"  logic a;", b"endmodule"]
    (tmp_path / "rtl" / "counter.sv").write_bytes(b"\n".join(lines) + b"\n")

    def run(name: str, **options: Any):
        return _coverage(tmp_path, _SplitMetricsExecution(), report_dir=tmp_path / name, **options)

    run("raw", no_waivers=True)
    points = {point.identity.metric: point.id for point in _published(tmp_path / "raw")[1].points}
    gone = [
        _entry(point_id, lines[0], target=_FLOW_TARGET)
        for point_id in (_POINT_ID, _BRANCH_POINT_ID)
    ]
    stale = _entry(points["branch"], b"other text", target=_FLOW_TARGET)
    unknown = _entry(points["line"], lines[0], target="acme:demo:counter:1#gone")
    waiver_file.write_bytes(
        _document(_entry(points["line"], lines[0]), stale, *gone, unknown).encode()
    )

    result = run("waived")

    assert result.exit_code == 0, result.outcome
    _, record = _published(tmp_path / "waived")
    assert record.evaluation["status"] == "not_requested"
    assert _dispositions(record)[points["line"]] == "waived"
    assert _dispositions(record)[points["branch"]] == "eligible"
    assert _provenance(record, points["line"]) == {
        "waiver_file": _WAIVER_FILE,
        "point_id": points["line"],
        "target": None,
        "reason": "excluded",
        "justification": "Reserved behavior is intentionally excluded.",
    }
    report = result.outcome.report_text
    warnings = [line for line in report.splitlines() if line.startswith("  warning: ")]
    assert len(warnings) == 3
    assert points["branch"] in warnings[0]
    assert "source lines changed" in warnings[0]
    assert all("not in this Target's Coverage Record" in line for line in warnings[1:])
    assert "1 more stale coverage waiver; see coverage.json" in report
    assert any("not a known Target" in item for item in _stale_messages(record))
    # Every published file: the Coverage Record, its point store, and the reports.
    files = [item for item in (tmp_path / "waived").rglob("*") if item.is_file()]
    contents = [
        gzip.decompress(item.read_bytes()) if item.suffix == ".gz" else item.read_bytes()
        for item in files
    ]
    assert {"coverage.json", "coverage-points.jsonl.gz"} <= {item.name for item in files}
    published = b"".join(contents) + report.encode()
    for stamp in ("approved_by", "approved_at", "approval_ref"):
        assert stamp.encode() not in published


_VALID = _document(_line_entry())
_FILE_ERRORS: dict[str, tuple[bytes, str]] = {
    "unreadable": (_VALID.encode(), "COV_WAIVER_FILE_UNREADABLE"),
    "non_utf8": (b"\xff\xfe", "COV_WAIVER_FILE_MALFORMED"),
    "invalid_toml": (b"schema =", "COV_WAIVER_FILE_MALFORMED"),
    "missing_schema": (b"", "COV_WAIVER_SCHEMA_UNSUPPORTED"),
    "unknown_schema": (
        b'schema = "booley.coverage-waivers/v9"\n',
        "COV_WAIVER_SCHEMA_UNSUPPORTED",
    ),
    "unknown_top_field": (
        ('source = "rtl/counter.sv"\n' + _VALID).encode(),
        "COV_WAIVER_FILE_FIELDS_INVALID",
    ),
    "waiver_not_array": (
        b'schema = "booley.coverage-waivers/v2"\nwaiver = 5\n',
        "COV_WAIVER_RECORD_INVALID",
    ),
    "entry_not_table": (
        b'schema = "booley.coverage-waivers/v2"\nwaiver = [5]\n',
        "COV_WAIVER_RECORD_INVALID",
    ),
    "unknown_entry_field": (
        _document(_line_entry(approved_by="someone")).encode(),
        "COV_WAIVER_ENTRY_FIELD_UNKNOWN",
    ),
    "missing_field": (
        _VALID.replace("justification", "# justification").encode(),
        "COV_WAIVER_ENTRY_INCOMPLETE",
    ),
    "empty_field": (
        _document(_line_entry(justification="")).encode(),
        "COV_WAIVER_ENTRY_INCOMPLETE",
    ),
    "malformed_point_id": (
        _document({**_line_entry(), "point_id": "cp1:nope"}).encode(),
        "COV_WAIVER_BINDING_NOT_EXACT",
    ),
    "bad_reason": (_document(_line_entry(reason="tested")).encode(), "COV_WAIVER_REASON_INVALID"),
    "malformed_digest": (
        _document({**_line_entry(), "source_lines_sha256": "sha256:ABC"}).encode(),
        "COV_WAIVER_LINES_DIGEST_INVALID",
    ),
    "duplicate_scope": (
        _document(_line_entry(), _line_entry()).encode(),
        "COV_WAIVER_BINDING_DUPLICATE",
    ),
}


@pytest.mark.parametrize("case", _FILE_ERRORS)
def test_file_level_error_blocks_with_exit_2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    if case == "unreadable" and (os.name == "nt" or os.geteuid() == 0):
        pytest.skip("needs a file mode that denies reading")
    content, code = _FILE_ERRORS[case]
    waiver_file = _flag_on_project(tmp_path, monkeypatch)
    waiver_file.write_bytes(content)
    if case == "unreadable":
        waiver_file.chmod(0)

    result = _coverage(tmp_path)

    assert result.exit_code == 2, result.outcome
    evaluation = _published(tmp_path / "reports")[1].evaluation
    assert evaluation["status"] == "blocked"
    [diagnostic] = [item for item in evaluation["diagnostics"] if item["code"] == code]
    assert diagnostic["pointer"].startswith(f"/files/{_WAIVER_FILE}")
    assert diagnostic["message"].startswith(_WAIVER_FILE)


def test_current_format_file_names_the_converter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    waiver_file = _flag_on_project(tmp_path, monkeypatch)
    waiver_file.write_bytes(b'schema = "booley.coverage-waivers/v1"\n')

    result = _coverage(tmp_path)

    assert result.exit_code == 2, result.outcome
    [diagnostic] = _published(tmp_path / "reports")[1].evaluation["diagnostics"]
    assert diagnostic["code"] == "COV_WAIVER_FORMAT_UNCONVERTED"
    assert "booley coverage convert-waivers" in diagnostic["message"]
    assert f"  {diagnostic['message']}" in result.outcome.report_text.splitlines()
