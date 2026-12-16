"""Protect Phase 4 bounded-parallel Simulation Record QA assets."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from tests.qa.simulation_checkpoint_support import as_v4, rewrite, work_item, write_simulation_json

from booley.flows.sim.record.checkpoint import recover_simulation_checkpoint
from booley.flows.sim.record.projection import decode_simulation_projection

ROOT = Path(__file__).resolve().parents[2]
TAXI = ROOT / "qa/missions/taxi/fixtures/simulation-record"
# One Taxi QA run, hand-converted to the Target layout Booley 0.6 writes: ``simulation.json``
# beside ``record/``, which keeps each attempt's ``execution-evidence/run.log``.
# ``timeline.json`` is the operator's measurement of that run, its retained output copies
# stored under ``outputs/<attempt id>``.
CAPTURED = ROOT / "tests/qa/fixtures/taxi_simulation_record/parallel"
UART = ROOT / "qa/missions/uart/fixtures/simulation-record"
TESTS = ("slow-first", "slow-fail", "slow-last")
ATTEMPTS = (
    "9759425d-2e5c-4a0f-bbdc-038ab16d9c4f",
    "f2b6c30d-285c-4aaa-90a6-767fe6ced66d",
    "428cb293-ec15-4993-9655-5c1a1d82433b",
)
WORK_ITEMS = (
    "item:0000:52cc0254ee4988ca",
    "item:0001:ce488bfcd9e30971",
    "item:0002:072cc0d8b14b9bcb",
)
LOG = "execution-evidence/run.log"


def _module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _digest(raw: bytes) -> str:
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def _write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, sort_keys=True) + "\n", encoding="utf-8")


def _attempt_directory(simulation: Path, index: int) -> Path:
    (directory,) = simulation.parent.glob(f"record/work-items/*/attempts/*-{ATTEMPTS[index]}")
    return directory


def _result(document: dict[str, Any], index: int) -> dict[str, Any]:
    return document["checkpoint"]["work_item_states"][index]["result"]


@pytest.fixture
def evidence(tmp_path: Path) -> tuple[Path, Path]:
    """Return the timeline and ``simulation.json`` of a private copy of the captured run."""
    copy = tmp_path / "parallel"
    shutil.copytree(CAPTURED, copy)
    return copy / "timeline.json", copy / "simulation.json"


@pytest.fixture(scope="module")
def validator():
    return _module("taxi_parallel_validator", TAXI / "validate_parallel.py")


def test_taxi_attempt_isolation_accepts_captured_run(validator) -> None:
    validator.validate_attempt_isolation(CAPTURED / "timeline.json", CAPTURED / "simulation.json")


def test_taxi_continuation_accepts_captured_run(validator) -> None:
    validator.validate_continue_after_failure(CAPTURED / "simulation.json")


def test_taxi_parallel_fixture_is_a_checkpoint_booley_reads() -> None:
    simulation = CAPTURED / "simulation.json"
    projection = decode_simulation_projection(
        json.loads(simulation.read_bytes()), coverage_expected=False
    )
    assert projection.trust == "authenticated"
    manifest = recover_simulation_checkpoint(simulation).plan.document
    assert [item["work_item_id"] for item in manifest["work_items"]] == list(WORK_ITEMS)


def test_taxi_attempt_isolation_rejects_tampered_evidence(validator, evidence) -> None:
    timeline, simulation = evidence
    retained = timeline.parent / "outputs" / ATTEMPTS[0] / "qa-shared-name.txt"
    original = retained.read_bytes()
    retained.write_text("forged\n", encoding="utf-8")
    with pytest.raises(ValueError, match="output retained digest differs"):
        validator.validate_attempt_isolation(timeline, simulation)
    retained.write_bytes(original)

    log = _attempt_directory(simulation, 1) / LOG
    original = log.read_bytes()
    log.write_bytes(original.replace(b"CPU_SECONDS", b"CPU_SECONDZ"))
    assert log.read_bytes() != original and log.stat().st_size == len(original)
    with pytest.raises(ValueError, match="evidence retained digest differs"):
        validator.validate_attempt_isolation(timeline, simulation)
    log.write_bytes(original)
    validator.validate_attempt_isolation(timeline, simulation)


def _contaminate_log(_timeline: Path, simulation: Path) -> None:
    log = _attempt_directory(simulation, 1) / LOG
    raw = log.read_bytes() + b"CMD: snapshot/Vcampaign_tb +test=slow-last\n"
    log.write_bytes(raw)

    def mutate(document: dict[str, Any]) -> None:
        (reference,) = [
            entry for entry in _result(document, 1)["evidence"] if entry["kind"] == "live_run_log"
        ]
        reference.update(bytes=len(raw), sha256=_digest(raw))

    rewrite(simulation, mutate)


def _swap_work_items(timeline: Path, _simulation: Path) -> None:
    def mutate(document: dict[str, Any]) -> None:
        first, second = document["intervals"][:2]
        first["work_item_id"], second["work_item_id"] = (
            second["work_item_id"],
            first["work_item_id"],
        )

    rewrite(timeline, mutate)


def _drop_result(_timeline: Path, simulation: Path) -> None:
    def mutate(document: dict[str, Any]) -> None:
        document["checkpoint"]["work_item_states"][1].update(
            state="pending", attempt_count=0, result=None
        )

    rewrite(simulation, mutate)


def _misname_attempt_directory(_timeline: Path, simulation: Path) -> None:
    directory = _attempt_directory(simulation, 0)
    directory.rename(directory.with_name("0001-someone-else"))


def _duplicate_attempt(_timeline: Path, simulation: Path) -> None:
    item_directory = _attempt_directory(simulation, 1).parents[1]
    (item_directory / "attempts" / f"0002-{ATTEMPTS[0]}").mkdir()


def _remove_attempt_directories(_timeline: Path, simulation: Path) -> None:
    shutil.rmtree(simulation.parent / "record" / "work-items")


@pytest.mark.parametrize(
    ("mutation", "message"),
    [
        pytest.param(_contaminate_log, "log evidence is contaminated", id="contaminated-log"),
        pytest.param(
            _swap_work_items, "Simulation Result names another attempt", id="swapped-work-items"
        ),
        pytest.param(_drop_result, "has no Simulation Result", id="no-result"),
        pytest.param(
            _misname_attempt_directory,
            "Simulation Attempt identity is missing",
            id="misnamed-attempt",
        ),
        pytest.param(
            _duplicate_attempt, "Simulation Attempt identity repeats", id="repeated-attempt"
        ),
        pytest.param(
            _remove_attempt_directories,
            "Simulation Record has no Simulation Attempts",
            id="no-attempts",
        ),
    ],
)
def test_taxi_attempt_isolation_rejects_broken_simulation_record(
    validator, evidence, mutation: Callable[[Path, Path], None], message: str
) -> None:
    timeline, simulation = evidence
    mutation(timeline, simulation)
    with pytest.raises(ValueError, match=message):
        validator.validate_attempt_isolation(timeline, simulation)


def _start_again(document: dict[str, Any]) -> None:
    item = document["checkpoint"]["work_item_states"][1]
    item.update(state="running", active_attempt={"attempt_id": "again", "attempt_ordinal": 2})


def _share_attempt(document: dict[str, Any]) -> None:
    result = _result(document, 2)
    result["attempt_id"] = ATTEMPTS[1]
    for reference in result["evidence"]:
        reference["owner"] = ATTEMPTS[1]


def _swap_test_run_grades(document: dict[str, Any]) -> None:
    first, second = document["test_runs"][:2]
    first["grade"], second["grade"] = second["grade"], first["grade"]


@pytest.mark.parametrize(
    ("mutation", "message"),
    [
        pytest.param(
            lambda doc: _result(doc, 1)["observations"][0].update(test="slow-last"),
            "result order",
            id="result-order",
        ),
        pytest.param(
            lambda doc: _result(doc, 1).update(grade="pass"), "terminal grades differ", id="grade"
        ),
        pytest.param(
            lambda doc: _result(doc, 1).pop("attempt_id"),
            "do not authenticate",
            id="no-attempt-id",
        ),
        pytest.param(
            lambda doc: _result(doc, 1).update(state="setup_error"),
            "not a completed terminal",
            id="not-completed",
        ),
        pytest.param(
            lambda doc: _result(doc, 1)["evidence"][0].update(owner=ATTEMPTS[0]),
            "evidence owner",
            id="evidence-owner",
        ),
        pytest.param(
            lambda doc: _result(doc, 1)["observations"].append({}),
            "one observation",
            id="two-observations",
        ),
        pytest.param(_share_attempt, "share an attempt", id="shared-attempt"),
        pytest.param(
            lambda doc: [
                doc["checkpoint"][key].reverse() for key in ("work_items", "work_item_states")
            ],
            "checkpoint order differs",
            id="checkpoint-order",
        ),
        pytest.param(
            lambda doc: doc["checkpoint"].pop("fingerprints"),
            "workload fingerprint is missing",
            id="no-workload",
        ),
        pytest.param(lambda doc: doc.update(passed=True), "strict failure", id="passed"),
        pytest.param(_start_again, "unfinished work", id="running-item"),
        pytest.param(lambda doc: doc.update(complete=False), "unfinished work", id="incomplete"),
        pytest.param(_swap_test_run_grades, "Test Run rows differ", id="test-run-rows"),
        pytest.param(
            lambda doc: doc["checkpoint"].update(simulation_record_id="x"),
            "different Simulation",
            id="record-id",
        ),
    ],
)
def test_taxi_continuation_rejects_tampered_simulation_record(
    validator, evidence, mutation: Callable[[dict[str, Any]], object], message: str
) -> None:
    _timeline, simulation = evidence
    rewrite(simulation, mutation)
    with pytest.raises(ValueError, match=message):
        validator.validate_continue_after_failure(simulation)


@pytest.mark.parametrize(
    "check",
    [
        pytest.param(
            lambda timeline, simulation: _module(
                "taxi_parallel_validator_v4", TAXI / "validate_parallel.py"
            ).validate_attempt_isolation(timeline, simulation),
            id="attempt-isolation",
        ),
        pytest.param(
            lambda _timeline, simulation: _module(
                "taxi_parallel_validator_v4", TAXI / "validate_parallel.py"
            ).validate_continue_after_failure(simulation),
            id="continuation",
        ),
        pytest.param(
            lambda _timeline, simulation: _module(
                "taxi_bundle_validator_v4", TAXI / "validate_bundle.py"
            ).validate(simulation, list(TESTS)),
            id="shared-bundle",
        ),
    ],
)
def test_taxi_validators_refuse_a_v4_projection(
    evidence, check: Callable[[Path, Path], object]
) -> None:
    timeline, simulation = evidence
    as_v4(simulation)
    with pytest.raises(ValueError, match="written by an older Booley"):
        check(timeline, simulation)


def _uart_literal_record(tmp_path: Path, kind: str) -> Path:
    simulation = write_simulation_json(
        tmp_path / "targets/sim_campaign_uart", [work_item(0, "alpha")], complete=False
    )

    def add_workload(document: dict[str, Any]) -> None:
        document["checkpoint"]["workload"] = {"run_cwd": {"kind": kind}}

    rewrite(simulation, add_workload)
    return simulation


def test_uart_literal_cwd_validator_proves_scoped_serialization(tmp_path: Path) -> None:
    validator = _module("uart_phase4_validator", UART / "validate_campaign.py")
    simulation = _uart_literal_record(tmp_path, "literal")
    timeline = tmp_path / "timeline.json"
    _write_json(
        timeline,
        {
            "shared_intervals": [
                {"run_directory": "shared", "start_ns": 1, "end_ns": 4},
                {"run_directory": "shared", "start_ns": 4, "end_ns": 8},
            ],
            "unrelated_intervals": [{"run_directory": "isolated", "start_ns": 2, "end_ns": 6}],
        },
    )
    validator.validate_literal_cwd_serialization(simulation, timeline)
    templated = _uart_literal_record(tmp_path / "templated", "templated")
    with pytest.raises(ValueError, match="run_cwd is not literal"):
        validator.validate_literal_cwd_serialization(templated, timeline)
    document = json.loads(timeline.read_text())
    document["shared_intervals"][1]["start_ns"] = 3
    _write_json(timeline, document)
    with pytest.raises(ValueError, match="attempts overlap"):
        validator.validate_literal_cwd_serialization(simulation, timeline)


def test_phase4_fixture_policy_is_explicit() -> None:
    assert (
        'run_cwd = ".booley-qa/campaign/{record}/{test}/{attempt}"'
        in (TAXI / "parallel.toml").read_text()
    )
    assert (
        'run_cwd = "/work/.booley-qa/campaign/literal-shared"'
        in (UART / "literal-cwd.toml").read_text()
    )
    taxi_source = (TAXI / "campaign_main.cpp").read_text()
    assert "milliseconds(2000)" in taxi_source
    assert 'ofstream marker("qa-shared-name.txt"' in taxi_source
    uart_source = (UART / "record_literal_cwd.py").read_text()
    assert "time.sleep(2.0)" in uart_source
    assert "time.monotonic_ns()" in uart_source
