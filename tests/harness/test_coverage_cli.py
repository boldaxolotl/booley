"""`booley coverage uncovered`: list the uncovered points of one retained Coverage Record."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from booley.flows.sim import coverage_record
from booley.flows.sim.coverage_json import content_digest
from booley.flows.sim.coverage_provenance import coverage_digest
from booley.flows.sim.coverage_record import DurableTargetIdentity, encode_coverage_point_id
from booley.flows.sim.coverage_record_store import publish_coverage_record
from booley.flows.sim.coverage_waiver_entries import parse_waiver_entries, source_lines_sha256
from booley.harness import booley as cli
from booley.runtime.runtime_context import RuntimeLocation
from tests.flows.sim.coverage_record_test_support import decode_document
from tests.flows.sim.test_coverage_record import _valid_document
from tests.sandbox_venue_fake import place

pytestmark = pytest.mark.usefixtures("host_command")

_METRIC_CHOICES = "{line,branch,expression,toggle,cover_property}"
_HINT = "Pass sim/<N>/targets/<target>/coverage.json of a retained coverage run."


@pytest.fixture
def host_command(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run the CLI as a host terminal, where no Sandbox or Project is present."""
    place(monkeypatch, RuntimeLocation.HOST)


def _point(
    source: str,
    line: int,
    metric: str,
    subject: dict[str, object],
    *,
    hits: dict[str, int] | None = None,
    disposition: dict[str, object] | None = None,
    end_line: int | None = None,
) -> dict[str, object]:
    identity = {
        "metric": metric,
        "location": {
            "source": source,
            "start": {"line": line, "column": 3},
            "end": {"line": line if end_line is None else end_line, "column": 28},
        },
        "hierarchy": "TOP.counter",
        "subject": subject,
        "collector": {"record_type": f"v_{metric}", "native_key": f"{line}:{metric}"},
    }
    return {
        "id": encode_coverage_point_id(identity),
        "identity": identity,
        "hits_by_run": hits or {},
        "disposition": disposition or {"kind": "eligible"},
    }


def _waiver(waiver_id: str) -> dict[str, object]:
    return {
        "kind": "waived",
        "reason": "unreachable",
        "waiver_id": waiver_id,
        "waiver_file": "coverage/waivers.toml",
        "waiver_fingerprint": "sha256:" + "8" * 64,
        "provenance": {
            "justification": "Reset prevents this state",
            "approved_by": "reviewer",
            "approved_at": "2026-09-10T08:00:00Z",
            "approval_ref": "review:42",
            "proof": {"kind": "formal", "reference": "proof:counter"},
        },
    }


def _mixed_points() -> list[dict[str, object]]:
    """Out-of-order uncovered points in two sources, plus ones that must not be listed."""
    hit = {"run:reset": 2}
    return [
        _point("rtl/b.sv", 5, "line", {"basic_block": 3}),
        _point("rtl/a.sv", 20, "line", {"basic_block": 1}),
        _point("rtl/a.sv", 7, "line", {"basic_block": 0}),
        _point("rtl/a.sv", 7, "branch", {"outcome": "else"}),
        _point("rtl/a.sv", 30, "toggle", {"bit": "wr_ptr[2]:1->0"}),
        _point("rtl/a.sv", 40, "expression", {"term": "a&b"}),
        _point("rtl/a.sv", 41, "cover_property", {"name": "p_ok"}),
        _point("rtl/b.sv", 1, "branch", {"outcome": "if"}),
        _point("rtl/b.sv", 6, "line", {"basic_block": ""}),
        _point("rtl/a.sv", 2, "line", {"basic_block": 9}, hits=hit),
        _point("rtl/a.sv", 31, "line", {"basic_block": 4}, disposition=_waiver("waiver:a")),
        _point("rtl/b.sv", 9, "branch", {"outcome": "if"}, disposition=_waiver("waiver:b")),
        _point("tb/tb.sv", 4, "line", {"basic_block": 2}, disposition={"kind": "unscored"}),
    ]


def _bind_closure(document: dict) -> None:
    """List every scored source, and the testbench, with digests that match their paths."""
    document["source_closure"] = {
        "rtl": [{"path": f"rtl/{name}.sv", "sha256": "sha256:" + "6" * 64} for name in "ab"],
        "testbench": [{"path": "tb/tb.sv", "sha256": "sha256:" + "7" * 64}],
    }
    for category, key in (("rtl", "rtl_sources"), ("testbench", "testbench_sources")):
        document["fingerprints"][key] = coverage_digest(document["source_closure"][category])
    for metric in ("branch", "toggle", "expression", "cover_property"):
        document["collector"]["capabilities"].append(
            {"record_class": metric, "status": "reported"}
        )


def persist_record(
    root: Path, points: list[dict[str, object]] | None = None, *, status: str = "complete"
) -> Path:
    """Publish a Target-level record under ``root/reports/sim/12`` and return its path."""
    document = _valid_document()
    _bind_closure(document)
    document["points"] = _mixed_points() if points is None else points
    if status != "complete":
        document["collection"]["status"] = status
        document["normalization"]["status"] = "partial"
        document["rollups"] = []
    coverage_record = decode_document(
        document, DurableTargetIdentity(document["target"]["identity"])
    )
    target_dir = root / "reports/sim/12/targets/sim_counter"
    path = publish_coverage_record(target_dir, coverage_record).coverage_record
    (target_dir / "simulation.json").write_text(
        json.dumps(
            {
                "flow": "sim",
                "complete": True,
                "target": "sim_counter",
                "target_identity": document["target"]["identity"],
                "collection": status,
                "evaluation": "not_requested",
                "coverage_record": "coverage.json",
            }
        )
    )
    return path


def _run(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], *argv: str
) -> tuple[int, str, str]:
    return _booley(monkeypatch, capsys, "coverage", "uncovered", *argv)


def _booley(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], *argv: str
) -> tuple[int, str, str]:
    """Run ``booley <argv>``; an argparse exit is returned as its code, not raised."""
    monkeypatch.setattr(sys, "argv", ["booley", *argv])
    try:
        code = cli.main()
    except SystemExit as stop:
        code = int(stop.code or 0)
    captured = capsys.readouterr()
    return code, captured.out, captured.err


_ALL_LINES = [
    "rtl/a.sv:7  branch  else  TOP.counter",
    "rtl/a.sv:7  line  0  TOP.counter",
    "rtl/a.sv:20  line  1  TOP.counter",
    "rtl/a.sv:30  toggle  wr_ptr[2]:1->0  TOP.counter",
    "rtl/a.sv:40  expression  a&b  TOP.counter",
    "rtl/a.sv:41  cover_property  p_ok  TOP.counter",
    "rtl/b.sv:1  branch  if  TOP.counter",
    "rtl/b.sv:5  line  3  TOP.counter",
    "rtl/b.sv:6  line  -  TOP.counter",
]


@pytest.mark.parametrize("inside", [False, True], ids=["host", "sandbox"])
def test_uncovered_prints_one_line_per_point_and_a_summary(
    tmp_path, monkeypatch, capsys, inside: bool
) -> None:
    path = persist_record(tmp_path)
    place(monkeypatch, RuntimeLocation.ISSUED_SANDBOX if inside else RuntimeLocation.HOST)
    monkeypatch.setenv("BOOLEY_EGRESS", "unproxied")  # no proxy restoration into os.environ

    code, out, err = _run(monkeypatch, capsys, str(path))

    assert (code, err) == (0, "")
    assert out.splitlines() == [*_ALL_LINES, "9 uncovered points; 2 waived points not listed"]


_UNCOVERED = _point("rtl/a.sv", 1, "line", {"basic_block": 0})


@pytest.mark.parametrize(
    ("points", "out"),
    [
        pytest.param(
            [
                _UNCOVERED,
                _point(
                    "rtl/a.sv", 2, "line", {"basic_block": 1}, disposition=_waiver("waiver:one")
                ),
            ],
            "rtl/a.sv:1  line  0  TOP.counter\n1 uncovered point; 1 waived point not listed\n",
            id="waived",
        ),
        pytest.param(
            [_UNCOVERED], "rtl/a.sv:1  line  0  TOP.counter\n1 uncovered point\n", id="one"
        ),
        pytest.param(
            [_point("rtl/a.sv", 1, "line", {"basic_block": 0}, hits={"run:reset": 1})],
            "0 uncovered points\n",
            id="covered",
        ),
    ],
)
def test_summary_counts_uncovered_and_waived_points(
    tmp_path, monkeypatch, capsys, points, out
) -> None:
    path = persist_record(tmp_path, points)

    assert _run(monkeypatch, capsys, str(path)) == (0, out, "")


@pytest.mark.parametrize(
    ("filters", "lines", "summary"),
    [
        (["--metric", "line"], [1, 2, 7, 8], "4 uncovered points; 1 waived point not listed"),
        (["--source", "rtl/b.sv"], [6, 7, 8], "3 uncovered points; 1 waived point not listed"),
        (["--metric", "branch", "--source", "rtl/a.sv"], [0], "1 uncovered point"),
        (
            ["--metric", "branch", "--source", "rtl/b.sv"],
            [6],
            "1 uncovered point; 1 waived point not listed",
        ),
        (["--source", "rtl/b.s"], [], "0 uncovered points"),
        (["--metric", "line", "--source", "tb/tb.sv"], [], "0 uncovered points"),
        (["--metric", "toggle"], [3], "1 uncovered point"),
        (["--metric", "expression"], [4], "1 uncovered point"),
        (["--metric", "cover_property"], [5], "1 uncovered point"),
    ],
    ids=["line", "source", "both", "waived", "prefix", "unscored", "toggle", "expr", "prop"],
)
def test_filters_combine_and_unmatched_filter_prints_zero_count(
    tmp_path, monkeypatch, capsys, filters, lines, summary
) -> None:
    path = persist_record(tmp_path)

    code, out, _err = _run(monkeypatch, capsys, str(path), *filters)

    assert code == 0
    assert out.splitlines() == [_ALL_LINES[index] for index in lines] + [summary]


@pytest.mark.parametrize("metric", ["Branch", "fsm", "nonsense"])
def test_metric_outside_the_scored_set_is_a_usage_error(
    tmp_path, monkeypatch, capsys, metric: str
) -> None:
    code, out, err = _run(monkeypatch, capsys, str(tmp_path / "coverage.json"), "--metric", metric)

    assert (code, out) == (2, "")
    assert _METRIC_CHOICES in err
    assert "{" + ",".join(coverage_record.SCORED_METRICS) + "}" in err


def _nested_attempt_manifest(path: Path) -> Path:
    """Copy the record to where an attempt writes its own manifest."""
    nested = path.parents[1] / "record/work-items/w1/attempts/a1/coverage-record"
    nested.mkdir(parents=True)
    for item in path.parent.iterdir():
        if item.is_file():
            (nested / item.name).write_bytes(item.read_bytes())
    return nested / "coverage.json"


_DEFECTS = (
    "missing-file",
    "not-json",
    "not-a-coverage-record",
    "wrong-file-name",
    "nested-attempt-manifest",
    "point-store-missing",
    "point-store-corrupt",
)


def test_unreadable_record_exits_2_naming_the_file(tmp_path, monkeypatch, capsys) -> None:
    for defect in _DEFECTS:
        root = tmp_path / defect
        root.mkdir()
        path = persist_record(root)
        store = path.parent / json.loads(path.read_text())["point_store"]["path"]
        argument = path
        if defect == "missing-file":
            argument = path.parent / "absent" / "coverage.json"
        elif defect == "not-json":
            path.write_text("not json {", encoding="utf-8")
        elif defect == "not-a-coverage-record":
            path.write_text(json.dumps({"hello": "world"}), encoding="utf-8")
        elif defect == "wrong-file-name":
            argument = path.rename(path.with_name("record.json"))
        elif defect == "nested-attempt-manifest":
            argument = _nested_attempt_manifest(path)
        elif defect == "point-store-missing":
            store.unlink()
        else:  # one flipped byte in the point store
            raw = bytearray(store.read_bytes())
            raw[len(raw) // 2] ^= 0xFF
            store.write_bytes(bytes(raw))

        code, out, err = _run(monkeypatch, capsys, str(argument))

        assert code == 2, defect
        assert out == "", defect
        assert err.startswith(f"ERROR: cannot read Coverage Record {argument}: "), defect
        assert _HINT in err.splitlines()[-1], defect
        assert "Traceback" not in err, defect


def test_relative_path_with_parent_segments_is_read(tmp_path, monkeypatch, capsys) -> None:
    persist_record(tmp_path)
    (tmp_path / "rtl").mkdir()
    monkeypatch.chdir(tmp_path / "rtl")

    code, out, err = _run(
        monkeypatch, capsys, "../reports/sim/12/targets/sim_counter/coverage.json"
    )

    assert (code, err) == (0, "")
    assert out.splitlines()[:2] == _ALL_LINES[:2]


@pytest.mark.parametrize("status", ["collector_error", "incomplete", "incompatible"])
def test_collector_error_record_warns_and_exits_0(
    tmp_path, monkeypatch, capsys, status: str
) -> None:
    path = persist_record(tmp_path, points=[], status=status)

    code, out, err = _run(monkeypatch, capsys, str(path))

    assert code == 0
    assert out == "0 uncovered points\n"
    assert f"WARNING: coverage collection is {status.upper()}" in err
    assert "not a coverage result" in err


def test_incompatible_native_format_warns_even_when_collection_is_complete(
    tmp_path, monkeypatch, capsys
) -> None:
    path = persist_record(tmp_path)
    manifest = json.loads(path.read_text())
    manifest["collector"]["native_format"]["compatibility"] = "incompatible"
    path.write_text(json.dumps(manifest))

    code, out, err = _run(monkeypatch, capsys, str(path))

    assert code == 0
    assert out.splitlines()[:2] == _ALL_LINES[:2]
    assert "WARNING: coverage collection is INCOMPATIBLE" in err


def test_command_needs_no_project_and_refuses_project_selection(
    tmp_path, monkeypatch, capsys
) -> None:
    path = persist_record(tmp_path)
    monkeypatch.chdir(tmp_path)  # no booley.toml anywhere above

    code, _out, err = _run(monkeypatch, capsys, str(path))
    assert (code, err) == (0, "")

    refused, _out, refused_err = _run(monkeypatch, capsys, str(path), "--project", "x")
    assert refused == 2
    assert "--project" in refused_err


def test_missing_subcommand_is_a_usage_error(monkeypatch, capsys) -> None:
    code, _out, err = _booley(monkeypatch, capsys, "coverage")

    assert code == 2
    assert "required" in err


def test_command_is_registered_with_help_text(monkeypatch, capsys) -> None:
    code, out, _err = _run(monkeypatch, capsys, "--help")

    assert code == 0
    for fragment in ("COVERAGE_JSON", _METRIC_CHOICES, "--source", "sim/<N>/targets/<target>"):
        assert fragment in out


_RTL = b"module counter;\n  logic hit_b;\n  always_comb begin\n    x = 1;\n  end\nendmodule\n"
# SHA-256 of line 2, "  logic hit_b;", without its terminator.
_LINE_2_SHA256 = "sha256:380f933b8a5ef0de8bc1907549ea771db0e042ed1d6e457352f85c489fcf7508"
# SHA-256 of lines 3-5 joined with LF, without the last terminator.
_LINES_3_5_SHA256 = "sha256:42a7cdf361baee721be5086fb511d6acaa4f3ef8fc3dfb15baacb9344eb0c9f2"


def _checkout(root: Path) -> None:
    (root / ".git").mkdir(parents=True)
    (root / ".git/HEAD").write_bytes(b"ref: refs/heads/main\n")


def _flag_on_project(root: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A flag-on Project at *root* and a record collected from its ``rtl/a.sv``."""
    _checkout(root)
    (root / ".booley").mkdir()
    # Written directly: the feature_flags fixture would hide a missing registration.
    (root / ".booley/booley.toml").write_bytes(b'[features]\nenable = ["coverage-waivers-v2"]\n')
    (root / "rtl").mkdir()
    (root / "rtl/a.sv").write_bytes(_RTL)
    points = [
        _point("rtl/a.sv", 2, "line", {"basic_block": 0}),
        _point("rtl/a.sv", 3, "line", {"basic_block": 1}, end_line=5),
    ]
    path = persist_record(root, points)
    document = json.loads(path.read_text(encoding="utf-8"))
    document["source_closure"]["rtl"][0]["sha256"] = content_digest(_RTL)
    document["fingerprints"]["rtl_sources"] = coverage_digest(document["source_closure"]["rtl"])
    path.write_text(json.dumps(document), encoding="utf-8")
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    monkeypatch.delenv("RTL_PROJECT_ROOT", raising=False)
    monkeypatch.chdir(root)
    return path


@pytest.mark.parametrize("selection", ["cwd", "booley_dir_env"])
def test_waiver_entries_paste_into_a_waiver_file_the_reader_accepts(
    tmp_path, monkeypatch, capsys, selection: str
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    path = _flag_on_project(project, monkeypatch)
    if selection == "booley_dir_env":  # an unrelated checkout whose rtl/a.sv differs
        _checkout(tmp_path / "other")
        (tmp_path / "other/rtl").mkdir()
        (tmp_path / "other/rtl/a.sv").write_bytes(b"other\n")
        monkeypatch.chdir(tmp_path / "other")
        monkeypatch.setenv("BOOLEY_DIR", str(project / ".booley"))

    code, out, err = _run(monkeypatch, capsys, str(path), "--waiver-entries")

    assert (code, err) == (0, "")
    assert out.splitlines()[0] == "# rtl/a.sv:2  line  0  TOP.counter"
    assert out.splitlines()[-1] == "# 2 uncovered points"
    filled = out.replace("<excluded or unreachable>", "excluded").replace(
        "<why this point need not be covered>", "Reserved."
    )
    document = 'schema = "booley.coverage-waivers/v2"\n' + filled
    entries, findings = parse_waiver_entries(document.encode(), "rtl/a.sv.toml")
    assert findings == ()
    record = json.loads(path.read_text(encoding="utf-8"))
    assert {entry.target for entry in entries} == {record["target"]["identity"]}
    assert [(entry.start_line, entry.end_line) for entry in entries] == [(2, 2), (3, 5)]
    assert [entry.source_lines_sha256 for entry in entries] == [_LINE_2_SHA256, _LINES_3_5_SHA256]
    for entry in entries:
        expected = source_lines_sha256(_RTL, entry.start_line, entry.end_line)
        assert entry.source_lines_sha256 == expected


def test_waiver_entries_mark_a_changed_source_unavailable(tmp_path, monkeypatch, capsys) -> None:
    path = _flag_on_project(tmp_path, monkeypatch)
    (tmp_path / "rtl/a.sv").write_bytes(_RTL + b"// edited\n")

    code, out, err = _run(monkeypatch, capsys, str(path), "--waiver-entries")

    assert (code, err) == (0, "")
    unavailable = "# source_lines_sha256 unavailable: rtl/a.sv changed since collection"
    assert out.splitlines().count(unavailable) == 2
    assert "source_lines_sha256 =" not in out

    (tmp_path / "rtl/a.sv").unlink()
    code, out, _err = _run(monkeypatch, capsys, str(path), "--waiver-entries")
    assert (code, out.splitlines().count(unavailable)) == (0, 2)


def test_waiver_entries_option_needs_the_flag(tmp_path, monkeypatch, capsys) -> None:
    path = persist_record(tmp_path)
    monkeypatch.chdir(tmp_path)

    code, out, err = _run(monkeypatch, capsys, str(path), "--waiver-entries")

    assert (code, out) == (2, "")
    assert "unrecognized arguments: --waiver-entries" in err


def test_waiver_entries_without_a_provable_project_is_an_error(
    tmp_path, monkeypatch, capsys
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    path = _flag_on_project(project, monkeypatch)
    shared = tmp_path / "shared"
    (project / ".booley").rename(shared)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("BOOLEY_DIR", str(shared))

    code, out, err = _run(monkeypatch, capsys, str(path), "--waiver-entries")

    assert (code, out) == (2, "")
    assert err.startswith("ERROR: Cannot determine Project Root from Booley Directory")


def _approvals(source: str, source_sha256: str, point: dict[str, object]) -> bytes:
    """One approval-record waiver file of *source* with one approval of *point*."""
    return (
        'schema = "booley.coverage-waivers/v1"\n'
        f'source = "{source}"\nsource_sha256 = "{source_sha256}"\n\n'
        f'[[approval]]\nid = "old-1"\ntarget = "acme:demo:counter:1#sim_0"\n'
        f'point_id = "{point["id"]}"\nreason = "excluded"\njustification = "Reserved."\n'
        'approved_by = "owner"\napproved_at = "2026-08-31T09:00:00Z"\napproval_ref = "CR-1"\n'
    ).encode()


def _approval_project(root: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A flag-on Project whose waiver directory holds ``rtl/a.sv.toml``; returns it."""
    _flag_on_project(root, monkeypatch)
    with (root / ".booley/booley.toml").open("ab") as config:
        config.write(
            b'[coverage.waivers]\nanchor = "project_data_repository"\n'
            b'directory = "coverage-waivers"\n'
        )
    waivers = root / ".booley/coverage-waivers"
    (waivers / "rtl").mkdir(parents=True)
    point = _point("rtl/a.sv", 2, "line", {"basic_block": 0})
    (waivers / "rtl/a.sv.toml").write_bytes(_approvals("rtl/a.sv", content_digest(_RTL), point))
    return waivers


@pytest.mark.parametrize("flag", ["on", "off"])
def test_convert_waivers_exists_only_with_the_flag(
    tmp_path, monkeypatch, capsys, flag: str
) -> None:
    _flag_on_project(tmp_path, monkeypatch)
    # With the flag on first, so that its absence below cannot pass vacuously.
    assert "convert-waivers" in _booley(monkeypatch, capsys, "coverage", "--help")[1]
    if flag == "on":
        return
    (tmp_path / ".booley/booley.toml").write_bytes(b"")

    assert "convert-waivers" not in _booley(monkeypatch, capsys, "coverage", "--help")[1]
    code, out, err = _booley(monkeypatch, capsys, "coverage", "convert-waivers")
    assert (code, out) == (2, "")
    assert "invalid choice: 'convert-waivers'" in err


def test_convert_waivers_converts_once(tmp_path, monkeypatch, capsys) -> None:
    waivers = _approval_project(tmp_path, monkeypatch)
    point = _point("rtl/b.sv", 5, "line", {"basic_block": 3})
    (waivers / "rtl/b.sv.toml").write_bytes(_approvals("rtl/b.sv", "sha256:" + "6" * 64, point))
    (waivers / "proofs").mkdir()
    (waivers / "proofs/a.md").write_bytes(b"argument\n")

    code, out, err = _booley(monkeypatch, capsys, "coverage", "convert-waivers")

    assert (code, err) == (0, ""), err
    assert out.splitlines() == [
        "converted rtl/a.sv.toml: 1 carried, 0 dropped",
        "dropped rtl/b.sv.toml approval old-1: RTL file is missing",
        f'  point_id = "{point["id"]}"',
        '  target = "acme:demo:counter:1#sim_0"',
        '  reason = "excluded"',
        '  justification = "Reserved."',
        "deleted rtl/b.sv.toml: no entry carried",
        "proof file no longer used: proofs/a.md",
        "1 waiver file rewritten and 1 deleted in coverage-waivers: 1 entry carried, 1 dropped.",
    ]
    converted = (waivers / "rtl/a.sv.toml").read_bytes()
    assert _booley(monkeypatch, capsys, "coverage", "convert-waivers") == (
        0,
        "No approval-record waiver files to convert in coverage-waivers.\n"
        "proof file no longer used: proofs/a.md\n",
        "",
    )
    assert (waivers / "rtl/a.sv.toml").read_bytes() == converted


@pytest.mark.parametrize("case", ["toml", "incomplete", "mirror", "directory"])
def test_convert_waivers_writes_nothing_on_a_bad_input(
    tmp_path, monkeypatch, capsys, case: str
) -> None:
    waivers = _approval_project(tmp_path, monkeypatch)
    before = (waivers / "rtl/a.sv.toml").read_bytes()
    named = "rtl/z.sv.toml"
    if case == "toml":
        (waivers / named).write_bytes(b"not = [toml")
    elif case == "incomplete":
        point = _point("rtl/z.sv", 1, "line", {"basic_block": 0})
        document = _approvals("rtl/z.sv", content_digest(_RTL), point)
        (waivers / named).write_bytes(document.replace(b'justification = "Reserved."\n', b""))
    elif case == "mirror":
        (waivers / named).write_bytes(before)
    else:
        config = tmp_path / ".booley/booley.toml"
        config.write_bytes(config.read_bytes().replace(b'"coverage-waivers"', b'"absent"'))
        named = "waiver directory absent (project_data_repository) is missing"

    code, out, err = _booley(monkeypatch, capsys, "coverage", "convert-waivers")

    assert named in err, err
    assert (code, out) == (2, "")
    assert (waivers / "rtl/a.sv.toml").read_bytes() == before
