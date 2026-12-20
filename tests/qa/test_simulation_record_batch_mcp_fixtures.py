"""The Taxi batch-resume and MCP validators read a Target's ``simulation.json`` v5."""

from __future__ import annotations

import hashlib
import importlib.util
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from tests.qa.simulation_checkpoint_support import (
    RECORD_ID,
    as_v4,
    attempt,
    edit_item,
    result,
    rewrite,
    seal,
    work_item,
    write_simulation_json,
)

from booley.flows.sim.record.checkpoint import decode_simulation_checkpoint
from booley.flows.sim.record.projection import decode_simulation_projection
from booley.mcp.report_encoding import ReportEncoder

ROOT = Path(__file__).resolve().parents[2]
TAXI_VALIDATOR = ROOT / "qa/missions/taxi/fixtures/simulation-record/validate_phase5.py"
# Documents of one Taxi QA run, converted to the files Booley 0.6 writes.
CAPTURED = ROOT / "tests/qa/fixtures/taxi_simulation_record"
OLDER_BOOLEY = "older Booley"


def _module(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _write(path: Path, value: object) -> Path:
    path.write_text(json.dumps(value, sort_keys=True) + "\n", encoding="utf-8", newline="\n")
    return path


def _digest(raw: bytes) -> str:
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def _assert_booley_reads(simulation_path: Path) -> None:
    """Booley 0.6 itself resumes from and reports on the converted ``simulation.json``."""
    document = json.loads(simulation_path.read_bytes())
    decode_simulation_checkpoint(document)
    decode_simulation_projection(document, coverage_expected=False)


@pytest.fixture(scope="module")
def taxi():
    return _module(TAXI_VALIDATOR, "taxi_phase5")


BATCH_TESTS = ["alpha", "beta"]
ATTEMPT_IDS = ("7852faf4-7c93-4f9f-8e21-8bb0952b34f8", "0142c525-7188-45a2-9aee-d60f83c18664")


def _batch_item(**state: Any) -> dict[str, object]:
    item = work_item(0, BATCH_TESTS[0], kind="cocotb_batch", **state)
    item["selection"] = {"kind": "named", "names": list(BATCH_TESTS)}
    return item


def _attempt_directory(resumed: Path, ordinal: int) -> Path:
    item_directory = resumed.parent / "record/work-items/0001-0000000000000000"
    return item_directory / "attempts" / f"{ordinal:04d}-{ATTEMPT_IDS[ordinal - 1]}"


def _taxi_batch_files(tmp_path: Path) -> tuple[Path, Path]:
    """Write a resumed Cocotb-batch ``simulation.json`` and its pre-resume copy."""
    target = tmp_path / "targets/taxi"
    first = attempt(1, ATTEMPT_IDS[0])
    running = _batch_item(state="running", active_attempt=first)
    interrupted = seal(write_simulation_json(target, [running], complete=False))
    copy = interrupted.rename(tmp_path / "interrupted-simulation.json")
    final = result(2, ATTEMPT_IDS[1])
    final.update(state="completed", observations=[{"test": name} for name in BATCH_TESTS])
    resumed = _batch_item(attempt_count=2, item_result=final)
    simulation = seal(write_simulation_json(target, [resumed], complete=True))
    for ordinal in (1, 2):
        _attempt_directory(simulation, ordinal).mkdir(parents=True)
    return simulation, copy


def test_taxi_batch_validator_accepts_interrupted_then_resumed_batch(taxi, tmp_path: Path) -> None:
    taxi.validate_cocotb_batch(*_taxi_batch_files(tmp_path))


def test_taxi_batch_validator_accepts_captured_run(taxi) -> None:
    simulation = CAPTURED / "batch/targets/sim_mac_10g/simulation.json"
    _assert_booley_reads(simulation)
    taxi.validate_cocotb_batch(simulation, CAPTURED / "batch/interrupted-simulation.json")


BatchMutation = Callable[[Path, Path], object]


def _item(mutate: Callable[[dict], object], *, copy: bool = False) -> BatchMutation:
    """Mutate the one work item of the resumed file, or of the interrupted copy."""

    def apply(resumed: Path, interrupted: Path) -> None:
        rewrite(
            interrupted if copy else resumed,
            lambda document: edit_item(document["checkpoint"], 0, mutate),
        )

    return apply


def _final(mutate: Callable[[dict], object]) -> BatchMutation:
    return _item(lambda item: mutate(item["result"]))


def _checkpoint(mutate: Callable[[dict], object]) -> BatchMutation:
    return lambda resumed, _: rewrite(resumed, lambda document: mutate(document["checkpoint"]))


def _foreign_copy(_: Path, interrupted: Path) -> None:
    def mutate(document: dict) -> None:
        document["simulation_record_id"] = "other"
        document["checkpoint"]["simulation_record_id"] = "other"

    rewrite(interrupted, mutate)


def _stale_workload_digest(resumed: Path, interrupted: Path) -> None:
    for path in (resumed, interrupted):
        rewrite(
            path, lambda document: document["checkpoint"].update(created_at="2026-12-02T00:00:00Z")
        )


def _symlinked_work_item(resumed: Path, _: Path) -> None:
    item_directory = _attempt_directory(resumed, 1).parent.parent
    moved = item_directory.rename(resumed.parent / "moved-work-item")
    item_directory.symlink_to(moved, target_is_directory=True)


def _retired_attempt_copy(_: Path, interrupted: Path) -> None:
    """The Operator copies the first attempt's retired ``attempt.json`` by habit."""
    _write(interrupted, {"$schema": "booley.simulation-attempt/v2", "attempt_ordinal": 1})


@pytest.mark.parametrize(
    ("mutation", "message"),
    [
        pytest.param(_foreign_copy, "do not bind", id="foreign-interrupted-copy"),
        pytest.param(
            _checkpoint(lambda value: value.update(manifest_sha256="sha256:" + "b" * 64)),
            "do not bind",
            id="manifest-digest-differs",
        ),
        pytest.param(
            _item(lambda value: value.update(work_item_id="item:0001:0000000000000001")),
            "do not bind",
            id="work-item-differs",
        ),
        pytest.param(
            _checkpoint(lambda value: value.update(created_at="2026-12-02T00:00:00Z")),
            "do not bind",
            id="manifest-edited",
        ),
        pytest.param(
            _stale_workload_digest,
            "digest differs from its frozen workload",
            id="workload-digest-stale",
        ),
        pytest.param(
            _item(lambda value: value.update(state="complete"), copy=True),
            "no interrupted first attempt",
            id="interrupted-not-running",
        ),
        pytest.param(
            _final(lambda value: value.update(state="aborted")),
            "did not complete",
            id="resumed-aborted",
        ),
        pytest.param(
            _item(lambda value: value.update(attempt_count=3)),
            "bind the resumed second attempt",
            id="attempt-count-differs",
        ),
        pytest.param(
            _final(lambda value: value.update(attempt_id=ATTEMPT_IDS[0], attempt_ordinal=1)),
            "bind the resumed second attempt",
            id="result-binds-interrupted-attempt",
        ),
        pytest.param(
            _final(lambda value: value.update(attempt_id=ATTEMPT_IDS[0])),
            "reused an attempt",
            id="reused-attempt",
        ),
        pytest.param(
            lambda resumed, _: _attempt_directory(resumed, 2).rmdir(),
            "one interrupted and one resumed attempt",
            id="resumed-attempt-directory-missing",
        ),
        pytest.param(_symlinked_work_item, "work-item directory", id="symlinked-work-item"),
        pytest.param(
            _final(lambda value: value["observations"].pop()),
            "no per-test observations",
            id="observation-missing",
        ),
        pytest.param(
            _final(lambda value: value["observations"].reverse()),
            "differ from exact",
            id="observations-reordered",
        ),
        pytest.param(lambda resumed, _: as_v4(resumed), OLDER_BOOLEY, id="after-v4-projection"),
        pytest.param(
            lambda _, interrupted: as_v4(interrupted), OLDER_BOOLEY, id="interrupted-v4-projection"
        ),
        pytest.param(_retired_attempt_copy, OLDER_BOOLEY, id="interrupted-attempt-json"),
    ],
)
def test_taxi_batch_validator_rejects_unbound_or_partial_retry(
    taxi, tmp_path: Path, mutation: BatchMutation, message: str
) -> None:
    resumed, interrupted = _taxi_batch_files(tmp_path)
    mutation(resumed, interrupted)
    with pytest.raises(ValueError, match=message):
        taxi.validate_cocotb_batch(resumed, interrupted)


MCP_KINDS = {"simulation": "simulation_projection", "coverage": "coverage_record_reference"}


def _reference(key: str, relative: str, raw: bytes) -> dict[str, object]:
    return {
        "bytes": len(raw),
        "kind": MCP_KINDS[key],
        "owner": RECORD_ID,
        "path": relative,
        "path_base": "report_invocation",
        "sha256": _digest(raw),
    }


def _retain(invocation: Path, key: str, raw: bytes) -> dict[str, object]:
    """Retain one Simulation Record artifact below the invocation and return its typed reference."""
    relative = f"targets/taxi/{key}.json"
    retained = invocation / relative
    retained.parent.mkdir(parents=True, exist_ok=True)
    retained.write_bytes(raw)
    return _reference(key, relative, raw)


_PASSING_AXES = {"execution": "completed", "functional": "pass", "assertions": "clean"}


def _mcp_observations(names: list[str]) -> dict[str, object]:
    preview = [
        {
            "test": name,
            "execution": "completed",
            "failure_class": None,
            "functional": "pass",
            "assertions": "clean",
            "assertion_count": 0,
            "cycle_count": None,
            "detail": {"reason": name},
            "log": None,
            "trace": None,
        }
        for name in names[:32]
    ]
    return {
        "observations": preview,
        "observation_total": len(names),
        "observations_truncated": len(names) > 32,
        "observation_counts": {
            "execution": {"completed": len(names)},
            "functional": {"pass": len(names)},
            "assertions": {"clean": len(names)},
        },
        "termination_counts": {},
        "build_stage": [],
    }


def _mcp_simulation_record(invocation: Path, names: list[str]) -> dict[str, object]:
    items = [work_item(ordinal, name, item_result=result()) for ordinal, name in enumerate(names)]
    simulation = seal(write_simulation_json(invocation / "targets/taxi", items, complete=True))
    return {
        "simulation_record_id": RECORD_ID,
        "manifest_sha256": json.loads(simulation.read_bytes())["checkpoint"]["manifest_sha256"],
        "artifacts": {
            "simulation": _reference(
                "simulation", "targets/taxi/simulation.json", simulation.read_bytes()
            )
        },
        "grade": "pass",
        "complete": True,
        **_mcp_observations(names),
    }


def _mcp_envelope(simulation_record: dict[str, object], structured_key: str) -> dict[str, object]:
    report = {"exit_code": 0, "detail": {"records": {"taxi": simulation_record}}}
    return {
        "meta": None,
        "content": [{"type": "text", "text": "EXIT_CODE: 0\nPASS"}],
        "is_error": False,
        structured_key: {"reports": [report]},
    }


#: Mutates one MCP Simulation Record detail; gets the invocation that retains its artifacts.
McpMutation = Callable[[dict, Path], object]


def _mcp_response(
    tmp_path: Path,
    mutate: McpMutation = lambda simulation_record, invocation: None,
    *,
    names: tuple[str, ...] = ("alpha", "beta"),
    structured_key: str = "structured_content",
) -> tuple[Path, Path]:
    """Write one MCP response and the artifacts it references; return it and its invocation."""
    invocation = tmp_path / "flow-reports/sim/3"
    simulation_record = _mcp_simulation_record(invocation, list(names))
    mutate(simulation_record, invocation)
    return _write(
        tmp_path / "mcp.json", _mcp_envelope(simulation_record, structured_key)
    ), invocation


def _validate_mcp(taxi, response: Path, invocation: Path, **locations: Path) -> None:
    taxi.validate_mcp_response(response, response.stat().st_size, invocation, **locations)


@pytest.mark.parametrize(
    ("mutate", "names", "structured_key"),
    [
        pytest.param(None, ("alpha", "beta"), "structured_content", id="snake-case-key"),
        pytest.param(None, ("alpha", "beta"), "structuredContent", id="camel-case-key"),
        pytest.param(
            None,
            tuple(f"test-{index:02d}" for index in range(40)),
            "structured_content",
            id="truncated-preview-of-full-selection",
        ),
        pytest.param(
            lambda simulation_record, _: simulation_record.update(grade="inconclusive"),
            ("alpha", "beta"),
            "structured_content",
            id="inconclusive-grade",
        ),
    ],
)
def test_taxi_mcp_validator_accepts_authenticated_response(
    taxi, tmp_path: Path, mutate: McpMutation | None, names: tuple[str, ...], structured_key: str
) -> None:
    response, invocation = _mcp_response(
        tmp_path,
        mutate or (lambda simulation_record, invocation: None),
        names=names,
        structured_key=structured_key,
    )
    _validate_mcp(taxi, response, invocation)
    with pytest.raises(ValueError, match="declared bound"):
        taxi.validate_mcp_response(response, response.stat().st_size - 1, invocation)


def test_taxi_mcp_validator_accepts_captured_response(taxi) -> None:
    response = CAPTURED / "mcp/mcp-sim-response.json"
    invocation = CAPTURED / "mcp/flow-reports/sim/1"
    _assert_booley_reads(invocation / "targets/sim_mac_10g/simulation.json")
    structured = json.loads(response.read_bytes())["result"]["structuredContent"]
    for simulation_record in structured["reports"][0]["detail"]["records"].values():
        assert set(simulation_record["artifacts"]) == {"simulation"}
    _validate_mcp(taxi, response, invocation)


def test_taxi_mcp_validator_authenticates_optional_coverage_artifact(taxi, tmp_path: Path) -> None:
    invocation = tmp_path / "flow-reports/sim/3"
    coverage = _retain(invocation, "coverage", b'{"coverage": 1}\n')
    response, _ = _mcp_response(
        tmp_path,
        lambda simulation_record, _: simulation_record["artifacts"].update(coverage=coverage),
    )
    _validate_mcp(taxi, response, invocation)
    (invocation / "targets/taxi/coverage.json").write_bytes(b'{"coverage": 2}\n')
    with pytest.raises(ValueError, match="coverage artifact reference retained digest differs"):
        _validate_mcp(taxi, response, invocation)


def _rebase(base: str, path: str) -> McpMutation:
    def mutate(simulation_record: dict, _: Path) -> None:
        for reference in simulation_record["artifacts"].values():
            reference.update(path_base=base, path=reference["path"].replace("targets/taxi", path))

    return mutate


def test_taxi_mcp_validator_resolves_every_reference_base(taxi, tmp_path: Path) -> None:
    response, invocation = _mcp_response(tmp_path, _rebase("reports_root", "sim/3/targets/taxi"))
    _validate_mcp(taxi, response, invocation)

    response, invocation = _mcp_response(tmp_path, _rebase("external_origin_target", "."))
    origin_target = invocation / "targets/taxi"
    _validate_mcp(taxi, response, invocation, external_origin_target=origin_target)
    with pytest.raises(ValueError, match="base location is not retained"):
        _validate_mcp(taxi, response, invocation)
    with pytest.raises(ValueError, match="file is not retained"):
        _validate_mcp(taxi, response, invocation, external_origin_target=invocation)


def _simulation(mutate: Callable[[dict], object]) -> McpMutation:
    return lambda simulation_record, _: mutate(simulation_record["artifacts"]["simulation"])


def _detail(mutate: Callable[[dict], object]) -> McpMutation:
    return lambda simulation_record, _: mutate(simulation_record)


def _first_observation(mutate: Callable[[dict], object]) -> McpMutation:
    return _detail(lambda simulation_record: mutate(simulation_record["observations"][0]))


def _rename_simulation_record(simulation_record: dict) -> None:
    simulation_record["simulation_record_id"] = "foreign"
    for reference in simulation_record["artifacts"].values():
        reference["owner"] = "foreign"


def _older_manifest_reference(simulation_record: dict) -> None:
    """Booley 0.5 also referenced the record manifest under this key."""
    simulation_record["artifacts"]["manifest"] = dict(simulation_record["artifacts"]["simulation"])


def _stale_checkpoint_digest(simulation_record: dict, invocation: Path) -> None:
    """Edit the retained frozen workload and re-authenticate it, keeping both digests."""
    retained = invocation / "targets/taxi/simulation.json"
    rewrite(
        retained, lambda document: document["checkpoint"].update(created_at="2026-12-02T00:00:00Z")
    )
    reference = _reference("simulation", "targets/taxi/simulation.json", retained.read_bytes())
    simulation_record["artifacts"]["simulation"] = reference


def _v4_simulation_artifact(simulation_record: dict, invocation: Path) -> None:
    """Retain a Booley 0.5 projection whose reference still authenticates."""
    retained = invocation / "targets/taxi/simulation.json"
    as_v4(retained)
    reference = _reference("simulation", "targets/taxi/simulation.json", retained.read_bytes())
    simulation_record["artifacts"]["simulation"] = reference


@pytest.mark.parametrize(
    ("mutation", "message"),
    [
        pytest.param(
            _detail(lambda value: value["artifacts"].pop("simulation")),
            "simulation artifact reference is missing",
            id="simulation-reference-missing",
        ),
        pytest.param(
            _detail(lambda value: value["artifacts"].update(simulation="simulation.json")),
            "not a typed artifact reference",
            id="untyped-reference",
        ),
        pytest.param(
            _simulation(lambda value: value.update(kind="coverage_record_reference")),
            "simulation artifact reference kind differs",
            id="retyped-reference",
        ),
        pytest.param(
            _simulation(lambda value: value.update(owner="other")),
            "simulation artifact reference owner differs",
            id="foreign-owner",
        ),
        pytest.param(
            _simulation(lambda value: value.update(path_base="origin_target")),
            "simulation artifact reference base is invalid",
            id="unknown-base",
        ),
        pytest.param(
            _simulation(lambda value: value.update(path="../simulation.json")),
            "simulation artifact reference path escapes",
            id="escaping-path",
        ),
        pytest.param(
            _simulation(lambda value: value.update(sha256="sha256:0")),
            "simulation artifact reference digest is invalid",
            id="malformed-digest",
        ),
        pytest.param(
            _simulation(lambda value: value.update(bytes=0)),
            "simulation artifact reference size is invalid",
            id="zero-size",
        ),
        pytest.param(
            _simulation(lambda value: value.update(bytes=True)),
            "simulation artifact reference size is invalid",
            id="boolean-size",
        ),
        pytest.param(
            _detail(lambda value: value["artifacts"].update(summary=dict(value["artifacts"]))),
            "artifacts are unexpected",
            id="unexpected-artifact",
        ),
        pytest.param(
            _simulation(lambda value: value.update(path="targets/absent.json")),
            "simulation artifact reference file is not retained",
            id="file-not-retained",
        ),
        pytest.param(
            _simulation(lambda value: value.update(sha256="sha256:" + "0" * 64)),
            "simulation artifact reference retained digest differs",
            id="retained-digest-differs",
        ),
        pytest.param(
            _simulation(lambda value: value.update(bytes=7)),
            "simulation artifact reference retained size differs",
            id="retained-size-differs",
        ),
        pytest.param(
            _detail(lambda value: value.update(_mcp_observations(["alpha"]))),
            "total differs from the checkpoint selection",
            id="selected-test-omitted",
        ),
        pytest.param(
            _detail(lambda value: value["observations"].reverse()),
            "observations differ from the checkpoint selection",
            id="selected-tests-reordered",
        ),
        pytest.param(
            _detail(_rename_simulation_record),
            "names a foreign Simulation Record",
            id="foreign-simulation-record",
        ),
        pytest.param(
            _detail(lambda value: value.update(manifest_sha256="sha256:" + "b" * 64)),
            "digest differs from the retained checkpoint",
            id="manifest-digest-differs",
        ),
        pytest.param(
            _stale_checkpoint_digest,
            "digest differs from its frozen workload",
            id="workload-digest-stale",
        ),
        pytest.param(
            _detail(_older_manifest_reference), OLDER_BOOLEY, id="older-manifest-reference"
        ),
        pytest.param(_v4_simulation_artifact, OLDER_BOOLEY, id="v4-simulation-artifact"),
        pytest.param(
            _first_observation(lambda value: value.pop("cycle_count")),
            "fields differ",
            id="observation-field-missing",
        ),
        pytest.param(
            _first_observation(lambda value: value.update(failure_class="flaky")),
            "failure class is invalid",
            id="failure-class-invalid",
        ),
        pytest.param(
            _first_observation(lambda value: value.update(cycle_count=-1)),
            "cycle count is invalid",
            id="cycle-count-invalid",
        ),
        pytest.param(
            _detail(lambda value: value.update(grade="unknown")),
            "Simulation Record grade is invalid",
            id="grade-invalid",
        ),
        pytest.param(
            _detail(lambda value: value.update(observation_total=3)),
            "preview length",
            id="preview-length-disagrees",
        ),
        pytest.param(
            _detail(lambda value: value.update(observations_truncated=True)),
            "truncation flag",
            id="truncation-flag-disagrees",
        ),
        pytest.param(
            _first_observation(lambda value: value.pop("detail")),
            "fields differ",
            id="observation-detail-missing",
        ),
        pytest.param(
            _first_observation(lambda value: value.update(log="/work/run.log")),
            "log path is invalid",
            id="absolute-log-path",
        ),
        pytest.param(
            _first_observation(lambda value: value.update(trace="../trace.fst")),
            "trace path is invalid",
            id="escaping-trace-path",
        ),
        pytest.param(
            _detail(lambda value: value["observation_counts"]["functional"].update(fail=1)),
            "counts differ from preview",
            id="counts-differ",
        ),
        pytest.param(
            _detail(lambda value: (value.pop("observations"), value.update(grade="fail"))),
            "preview is missing",
            id="non-passing-without-preview",
        ),
    ],
)
def test_taxi_mcp_validator_rejects_unauthenticated_or_inconsistent_response(
    taxi, tmp_path: Path, mutation: McpMutation, message: str
) -> None:
    response, invocation = _mcp_response(tmp_path, mutation)
    with pytest.raises(ValueError, match=message):
        _validate_mcp(taxi, response, invocation)


def _as_sent(simulation_record: dict) -> None:
    """Replace the record with what the MCP transport sends for it."""
    report = {"flow": "sim", "detail": {"records": {"taxi": simulation_record}}}
    sent = ReportEncoder().structured_report(report)
    assert sent is not None
    stub = sent["reports"][0]["detail"]["records"]["taxi"]
    assert "observations" not in stub
    simulation_record.clear()
    simulation_record.update(stub)


def test_taxi_mcp_validator_binds_a_passing_stub(taxi, tmp_path: Path) -> None:
    response, invocation = _mcp_response(tmp_path, _detail(_as_sent))
    _validate_mcp(taxi, response, invocation)

    for counts, message in (
        ({"functional": {"fail": 2}}, "contradict the grade"),
        ({"execution": {"timeout": 2}}, "contradict the grade"),
        ({"assertions": {"dirty": 2}}, "contradict the grade"),
        ({"assertions": {"typo": 2}}, "contradict the grade"),
        ({"functional": {"pass": 1}}, "totals disagree"),
        (
            {key: {name: 3} for key, name in _PASSING_AXES.items()},
            "total differs from the checkpoint selection",
        ),
    ):
        response, invocation = _mcp_response(tmp_path, _detail(_as_sent))
        document = json.loads(response.read_bytes())
        records = document["structured_content"]["reports"][0]["detail"]["records"]
        records["taxi"]["observation_counts"].update(counts)
        with pytest.raises(ValueError, match=message):
            _validate_mcp(taxi, _write(response, document), invocation)


def test_taxi_mcp_validator_rejects_symlinked_artifact(taxi, tmp_path: Path) -> None:
    response, invocation = _mcp_response(tmp_path)
    projection = invocation / "targets/taxi/simulation.json"
    projection.rename(projection.with_name("elsewhere.json"))
    projection.symlink_to("elsewhere.json")
    with pytest.raises(ValueError, match="simulation artifact reference file is not retained"):
        _validate_mcp(taxi, response, invocation)
