"""Cases from ``test_coverage_waiver_conversion.py`` that exercise real OS behavior on a Windows host."""

from __future__ import annotations

import pytest

from tests.conftest import symlink_or_skip
from tests.flows.sim.test_coverage_policy import _TARGET
from tests.flows.sim.test_coverage_record import _BRANCH_POINT_ID, _POINT_ID
from tests.flows.sim.test_coverage_waiver_conversion import (
    _approval,
    _convert,
    _dropped,
    _write_approvals,
    project,  # noqa: F401  (fixture)
)
from tests.flows.sim.test_coverage_waiver_entries import _RTL, _WAIVER_FILE, _write_rtl


@pytest.mark.parametrize("case", ["changed", "missing", "symlink"])
def test_unmatched_source_digest_carries_nothing(project, monkeypatch, capsys, case: str) -> None:  # noqa: F811 -- shared fixture keeps its required name
    # The appended line leaves each point's own line digest as approved.
    if case == "changed":
        _write_rtl(project, [*_RTL, b"// edited"])
    elif case == "symlink":
        raw = _write_rtl(project, _RTL)
        source = project.rtl_repository / "rtl/counter.sv"
        source.unlink()
        (project.rtl_repository / "real.sv").write_bytes(raw)
        symlink_or_skip(source, project.rtl_repository / "real.sv")
    why = {
        "changed": "RTL file changed since approval",
        "missing": "RTL file is missing",
        "symlink": "RTL file is symlink",
    }[case]
    path = _write_approvals(
        project, _approval("line", _POINT_ID), _approval("branch", _BRANCH_POINT_ID)
    )

    code, out, err = _convert(monkeypatch, capsys)

    assert code == 0, err
    assert out.splitlines() == [
        *_dropped("line", _POINT_ID, why),
        *_dropped("branch", _BRANCH_POINT_ID, why),
        f"deleted {_WAIVER_FILE}: no entry carried",
        "0 waiver files rewritten and 1 deleted in coverage-waivers: "
        "0 entries carried, 2 dropped.",
    ]
    assert not path.exists()


def test_every_malformed_file_is_named_and_nothing_is_written(
    project,  # noqa: F811 -- shared fixture keeps its required name
    monkeypatch,
    capsys,
) -> None:
    _write_rtl(project, _RTL)
    path = _write_approvals(project, _approval("line", _POINT_ID))
    before = path.read_bytes()
    directory = path.parent.parent
    (directory / "other.toml").write_bytes(b'schema = "booley.coverage-waivers/v3"\n')
    _write_approvals(project, _approval("a", _POINT_ID, extra="x"), source="a.sv")
    _write_approvals(project, _approval("b", _POINT_ID, reason="skipped"), source="b.sv")
    _write_approvals(project, _approval("c", _POINT_ID), _approval("d", _POINT_ID), source="c.sv")
    table = (directory / "a.sv.toml").read_bytes().split(b"\n\n")[0]
    (directory / "d.sv.toml").write_bytes(table.replace(b"a.sv", b"d.sv") + b"\napproval = [1]\n")
    symlink_or_skip(directory / "e.sv.toml", directory / "other.toml")
    (project.project_data_repository / "elsewhere").mkdir()
    symlink_or_skip(
        directory / "nested",
        project.project_data_repository / "elsewhere",
        target_is_directory=True,
    )

    code, out, err = _convert(monkeypatch, capsys)

    assert (code, out) == (2, ""), err
    assert sorted(err.splitlines()) == ["ERROR: e.sv.toml: symlink", "ERROR: nested: symlink"]
    (directory / "e.sv.toml").unlink()
    (directory / "nested").unlink()
    _code, _out, err = _convert(monkeypatch, capsys)
    assert err.splitlines() == [
        "ERROR: a.sv.toml: approval 0 has unknown fields: extra",
        "ERROR: b.sv.toml: approval 0 reason must be excluded or unreachable",
        "ERROR: c.sv.toml: approval 1 repeats the point id and Target of an earlier approval",
        "ERROR: d.sv.toml: approval 0 must be a table",
        "ERROR: other.toml: not a v2 or well-shaped approval-record waiver file",
    ]
    assert path.read_bytes() == before


def test_convert_waivers_converts_once(project, monkeypatch, capsys) -> None:  # noqa: F811 -- shared fixture keeps its required name
    _write_rtl(project, _RTL)
    first = _write_approvals(project, _approval("line", _POINT_ID))
    _write_approvals(
        project,
        _approval("missing", _BRANCH_POINT_ID),
        source="rtl/missing.sv",
        source_sha256="sha256:" + "6" * 64,
    )
    proof = project.project_data_repository / "coverage-waivers/proofs/a.md"
    proof.parent.mkdir()
    proof.write_bytes(b"argument\n")

    code, out, err = _convert(monkeypatch, capsys)

    assert (code, err) == (0, ""), err
    assert out.splitlines() == [
        "converted rtl/counter.sv.toml: 1 carried, 0 dropped",
        "dropped rtl/missing.sv.toml approval missing: RTL file is missing",
        f'  point_id = "{_BRANCH_POINT_ID}"',
        f'  target = "{_TARGET}"',
        '  reason = "excluded"',
        '  justification = "Reviewed missing."',
        "deleted rtl/missing.sv.toml: no entry carried",
        "proof file no longer used: proofs/a.md",
        "1 waiver file rewritten and 1 deleted in coverage-waivers: 1 entry carried, 1 dropped.",
    ]
    converted = first.read_bytes()
    assert _convert(monkeypatch, capsys) == (
        0,
        "No approval-record waiver files to convert in coverage-waivers.\n"
        "proof file no longer used: proofs/a.md\n",
        "",
    )
    assert first.read_bytes() == converted
