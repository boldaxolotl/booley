"""`booley coverage convert-waivers`: approval records become per-point entries (ADR 0097)."""

from __future__ import annotations

import json
import os
import tomllib
from pathlib import Path

import pytest

from booley.flows.sim.coverage_waiver_entries import parse_waiver_entries, source_lines_sha256
from booley.flows.sim.coverage_waivers import CoverageRepositoryRoots
from booley.runtime.runtime_context import RuntimeLocation
from tests.conftest import symlink_or_skip
from tests.flows.sim.test_coverage_policy import _TARGET
from tests.flows.sim.test_coverage_record import _BRANCH_POINT_ID, _POINT_ID, _TESTBENCH_POINT_ID
from tests.flows.sim.test_coverage_waiver_entries import (
    _RTL,
    _WAIVER_FILE,
    _dispositions,
    _evaluate,
    _record,
    _sha256,
    _write_rtl,
)
from tests.harness.test_coverage_cli import _booley
from tests.sandbox_venue_fake import place

_CONFIG_TOML = (
    '[coverage.waivers]\nanchor = "project_data_repository"\ndirectory = "coverage-waivers"\n'
)
_RTL_SHA256 = _sha256(b"".join(line + b"\n" for line in _RTL))
_PROOF = '[approval.proof]\nkind = "review"\nreference = "proofs/counter.md"\n'


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> CoverageRepositoryRoots:
    """A Project with a waiver directory, run from a host terminal."""
    place(monkeypatch, RuntimeLocation.HOST)
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git/HEAD").write_bytes(b"ref: refs/heads/main\n")
    (tmp_path / ".booley/coverage-waivers").mkdir(parents=True)
    (tmp_path / ".booley/booley.toml").write_bytes(_CONFIG_TOML.encode())
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    monkeypatch.delenv("RTL_PROJECT_ROOT", raising=False)
    monkeypatch.chdir(tmp_path)
    return CoverageRepositoryRoots(tmp_path, tmp_path / ".booley")


def _approval(waiver_id: str, point_id: str, **fields: str) -> dict[str, str]:
    return {
        "id": waiver_id,
        "target": str(_TARGET),
        "point_id": point_id,
        "reason": "excluded",
        "justification": f"Reviewed {waiver_id}.",
        "approved_by": "owner@example.test",
        "approved_at": "2026-08-31T09:00:00Z",
        "approval_ref": "review:CR-1",
        **fields,
    }


def _write_approvals(
    roots: CoverageRepositoryRoots,
    *approvals: dict[str, str],
    source: str = "rtl/counter.sv",
    source_sha256: str = _RTL_SHA256,
    proof: str = "",
) -> Path:
    text = 'schema = "booley.coverage-waivers/v1"\n'
    text += f'source = "{source}"\nsource_sha256 = "{source_sha256}"\n'
    for record in approvals:
        text += "\n[[approval]]\n"
        text += "".join(f"{key} = {json.dumps(value)}\n" for key, value in record.items())
    path = roots.project_data_repository / "coverage-waivers" / f"{source}.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes((text + proof).encode())
    return path


def _convert(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> tuple[int, str, str]:
    return _booley(monkeypatch, capsys, "coverage", "convert-waivers")


def _dropped(waiver_id: str, point_id: str, why: str) -> list[str]:
    return [
        f"dropped {_WAIVER_FILE} approval {waiver_id}: {why}",
        f'  point_id = "{point_id}"',
        f'  target = "{_TARGET}"',
        '  reason = "excluded"',
        f'  justification = "Reviewed {waiver_id}."',
    ]


def test_matching_file_is_rewritten_and_every_entry_applies(project, monkeypatch, capsys) -> None:
    raw = _write_rtl(project, _RTL)
    path = _write_approvals(
        project,
        _approval("line", _POINT_ID),
        _approval("branch", _BRANCH_POINT_ID, reason="unreachable"),
        proof=_PROOF,
    )
    proof = project.project_data_repository / "coverage-waivers/proofs/counter.md"
    proof.parent.mkdir()
    proof.write_bytes(b"argument\n")

    code, out, err = _convert(monkeypatch, capsys)

    assert code == 0, err
    assert "proof file no longer used: proofs/counter.md" in out.splitlines()
    assert proof.read_bytes() == b"argument\n"
    document = tomllib.loads(path.read_text(encoding="utf-8"))
    assert set(document) == {"schema", "waiver"}
    keys = {"point_id", "target", "reason", "justification", "source_lines_sha256"}
    assert [set(table) for table in document["waiver"]] == [keys, keys]
    entries, findings = parse_waiver_entries(path.read_bytes(), _WAIVER_FILE)
    assert findings == ()
    for entry in entries:
        digest = source_lines_sha256(raw, entry.start_line, entry.end_line)
        assert entry.source_lines_sha256 == digest
    evaluated = _evaluate(project, _record(raw))
    assert _dispositions(evaluated) == {_POINT_ID: "waived", _BRANCH_POINT_ID: "waived"}


@pytest.mark.parametrize("case", ["changed", "missing", "symlink"])
def test_unmatched_source_digest_carries_nothing(project, monkeypatch, capsys, case: str) -> None:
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


def test_undecodable_or_out_of_range_entries_are_dropped_and_siblings_carried(
    project, monkeypatch, capsys
) -> None:
    raw = _write_rtl(project, _RTL[:11])  # the branch point's line 12 is past the end
    path = _write_approvals(
        project,
        _approval("line", _POINT_ID),
        _approval("branch", _BRANCH_POINT_ID),
        _approval("garbled", "cp1:not-a-point"),
        _approval("elsewhere", _TESTBENCH_POINT_ID),
        source_sha256=_sha256(raw),
    )

    code, out, err = _convert(monkeypatch, capsys)

    assert code == 0, err
    assert out.splitlines()[:16] == [
        *_dropped("branch", _BRANCH_POINT_ID, "point lines are past the end of the RTL file"),
        *_dropped("garbled", "cp1:not-a-point", "point id cannot be decoded"),
        *_dropped("elsewhere", _TESTBENCH_POINT_ID, "point belongs to another RTL file"),
        f"converted {_WAIVER_FILE}: 1 carried, 3 dropped",
    ]
    entries, findings = parse_waiver_entries(path.read_bytes(), _WAIVER_FILE)
    assert (findings, [entry.point_id for entry in entries]) == ((), [_POINT_ID])


def test_every_malformed_file_is_named_and_nothing_is_written(
    project, monkeypatch, capsys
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


@pytest.mark.parametrize(
    ("table", "code", "message"),
    [
        ("", 0, "No [coverage.waivers] table in booley.toml; nothing to convert."),
        ('[coverage.waivers]\nanchor = "x"\ndirectory = "w"\n', 2, "ERROR: coverage.waivers"),
    ],
    ids=["absent", "invalid"],
)
def test_without_a_usable_waiver_table(
    project, monkeypatch, capsys, table: str, code: int, message: str
) -> None:
    config = project.project_data_repository / "booley.toml"
    config.write_bytes(table.encode())

    result, out, err = _convert(monkeypatch, capsys)

    assert result == code, err
    assert (out + err).startswith(message)


@pytest.mark.skipif(
    os.name == "nt" or os.geteuid() == 0, reason="needs POSIX directory permission bits"
)
def test_failed_write_names_the_file_and_exits_2(project, monkeypatch, capsys) -> None:
    first = _write_approvals(project, _approval("x", _POINT_ID), source="a/x.sv")
    second = _write_approvals(project, _approval("line", _POINT_ID))
    before = second.read_bytes()
    second.parent.chmod(0o500)
    try:
        code, out, err = _convert(monkeypatch, capsys)
    finally:
        second.parent.chmod(0o700)

    assert code == 2, err
    assert err.startswith(f"ERROR: cannot write {_WAIVER_FILE}: ")
    assert "deleted a/x.sv.toml: no entry carried" in out.splitlines()
    assert not first.exists()
    assert second.read_bytes() == before


def test_convert_waivers_converts_once(project, monkeypatch, capsys) -> None:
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


@pytest.mark.parametrize("case", ["toml", "incomplete", "mirror", "directory"])
def test_convert_waivers_writes_nothing_on_a_bad_input(
    project, monkeypatch, capsys, case: str
) -> None:
    _write_rtl(project, _RTL)
    first = _write_approvals(project, _approval("line", _POINT_ID))
    before = first.read_bytes()
    waivers = project.project_data_repository / "coverage-waivers"
    named = "rtl/z.sv.toml"
    if case == "toml":
        (waivers / named).write_bytes(b"not = [toml")
    elif case == "incomplete":
        document = _write_approvals(project, _approval("bad", _POINT_ID), source="rtl/z.sv")
        document.write_bytes(
            document.read_bytes().replace(b'justification = "Reviewed bad."\n', b"")
        )
    elif case == "mirror":
        (waivers / named).write_bytes(before)
    else:
        config = project.project_data_repository / "booley.toml"
        config.write_bytes(config.read_bytes().replace(b'"coverage-waivers"', b'"absent"'))
        named = "waiver directory absent (project_data_repository) is missing"

    code, out, err = _convert(monkeypatch, capsys)

    assert named in err, err
    assert (code, out) == (2, "")
    assert first.read_bytes() == before
