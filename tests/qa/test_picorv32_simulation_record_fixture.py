"""Protect the owned PicoRV32 Simulation Record QA fixture and validator."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import pytest
import yaml
from tests.qa.simulation_checkpoint_support import (
    MANIFEST_SHA256,
    RECORD_ID,
    as_v4,
    attempt,
    edit_item,
    result,
    rewrite,
    work_item,
    write_simulation_json,
)

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT / "qa/missions/picorv32/fixtures/simulation-record"


def _validator():
    spec = importlib.util.spec_from_file_location(
        "picorv32_campaign_validator", FIXTURE / "validate_campaign.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _simulation(tmp_path: Path, names: list[str], *, complete: bool = True) -> Path:
    """Write ``targets/sim_campaign/simulation.json`` with one finished item per test."""
    items = [work_item(ordinal, name, item_result=result()) for ordinal, name in enumerate(names)]
    return write_simulation_json(tmp_path / "targets/sim_campaign", items, complete=complete)


def test_fixture_declares_owned_three_test_icarus_target() -> None:
    core = yaml.safe_load((FIXTURE / "campaign.core").read_text().split("\n", 1)[1])
    target = core["targets"]["sim_campaign"]
    # Flow-API Icarus recipe: the SystemVerilog TB needs -g2012 to build.
    assert target["flow"] == "sim"
    assert target["flow_options"] == {"tool": "icarus", "iverilog_options": ["-g2012"]}
    assert target["toplevel"] == "campaign_tb"
    assert (
        '[sim_campaign]\ntests = ["quick", "slow", "tail"]' in (FIXTURE / "tests.toml").read_text()
    )
    assert (FIXTURE / "reverse-tests.txt").read_text().splitlines()[-2:] == ["tail", "quick"]


def test_fixture_testbench_runs_under_icarus_with_project_sentinel() -> None:
    testbench = (FIXTURE / "campaign_tb.sv").read_text()
    # Icarus has no $system; `slow` must spin simulation time instead.
    assert "$system(" not in testbench
    # The PicoRV32 Project's configured pass sentinel replaces [SIM_RESULT] PASSED.
    assert '$display("ALL TESTS PASSED.");' in testbench


def test_validator_preserves_requested_work_item_order(tmp_path: Path) -> None:
    simulation = _simulation(tmp_path, ["tail", "quick"])
    result = _validator().validate(simulation, ["tail", "quick"])
    assert result["selection"] == ["tail", "quick"]
    assert result["work_items"] == 2
    assert result["manifest_sha256"] == MANIFEST_SHA256
    # The frozen digest ignores run state, so a copy saved before completion matches.
    rewrite(
        simulation,
        lambda document: document["checkpoint"]["work_item_states"][0].update(result=None),
    )
    assert (
        _validator().validate(simulation, ["tail", "quick"])["frozen_sha256"]
        == (result["frozen_sha256"])
    )


def test_validator_rejects_catalog_reordering(tmp_path: Path) -> None:
    simulation = _simulation(tmp_path, ["quick", "tail"])
    with pytest.raises(ValueError, match="work-item order differs"):
        _validator().validate(simulation, ["tail", "quick"])


def test_validator_rejects_duplicate_expected_selection(tmp_path: Path) -> None:
    simulation = _simulation(tmp_path, ["quick"])
    with pytest.raises(ValueError, match="duplicate expected"):
        _validator().validate(simulation, ["quick", "quick"])


def _resume_pair(tmp_path: Path) -> tuple[Path, Path]:
    """Save ``simulation.json`` before and after resuming an interrupted ``slow``."""
    quick = work_item(0, "quick", item_result=result())
    slow = work_item(1, "slow", state="running", active_attempt=attempt())
    before = write_simulation_json(tmp_path / "before", [quick, slow], complete=False)
    retried = work_item(1, "slow", attempt_count=2, item_result=result(2, "retry"))
    after = write_simulation_json(tmp_path / "after", [quick, retried], complete=True)
    return before, after


def _resume(before: Path, after: Path, **counts: int) -> None:
    _validator().validate_interrupted_resume(
        before,
        after,
        completed_test="quick",
        **{
            "completed_attempts_before": 1,
            "completed_attempts_after": 1,
            "interrupted_attempts_before": 1,
            "interrupted_attempts_after": 2,
            **counts,
        },
    )


def _v4_resume_check(tmp_path: Path) -> None:
    before, after = _resume_pair(tmp_path)
    as_v4(before)
    _resume(before, after)


def _v4_record_check(tmp_path: Path) -> None:
    simulation = _simulation(tmp_path, ["quick"])
    as_v4(simulation)
    _validator().validate_record(simulation)


def _v4_selection_check(tmp_path: Path) -> None:
    simulation = _simulation(tmp_path, ["quick"])
    as_v4(simulation)
    _validator().validate(simulation, ["quick"])


@pytest.mark.parametrize(
    "check",
    [
        pytest.param(_v4_selection_check, id="selection"),
        pytest.param(_v4_record_check, id="record"),
        pytest.param(_v4_resume_check, id="resume"),
    ],
)
def test_checks_reject_a_v4_projection(tmp_path: Path, check: Callable[[Path], None]) -> None:
    with pytest.raises(ValueError, match="written by an older Booley"):
        check(tmp_path)


def test_record_check_accepts_a_complete_record(tmp_path: Path) -> None:
    assert _validator().validate_record(_simulation(tmp_path, ["tail", "quick"])) == {
        "simulation_record_id": RECORD_ID,
        "manifest_sha256": MANIFEST_SHA256,
    }


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        pytest.param(
            lambda document: document.update(simulation_record_id="other"),
            "different Simulation Record",
            id="record-id",
        ),
        pytest.param(
            lambda document: document["checkpoint"]["work_item_states"][1].update(
                state="running", result=None
            ),
            "complete Simulation Record has an unfinished work item",
            id="unfinished-item",
        ),
    ],
)
def test_record_check_rejects_faults(
    tmp_path: Path, mutate: Callable[[dict[str, object]], object], message: str
) -> None:
    simulation = _simulation(tmp_path, ["tail", "quick"])
    rewrite(simulation, mutate)
    with pytest.raises(ValueError, match=message):
        _validator().validate_record(simulation)


def _cli_arguments(subcommand: str, tmp_path: Path) -> list[str]:
    """Return the validator CLI argv that exercises ``subcommand`` on fresh evidence."""
    if subcommand == "record":
        return ["record", str(_simulation(tmp_path, ["quick"]))]
    before = tmp_path / "before.txt"
    after = tmp_path / "after.txt"
    diagnostic = tmp_path / "diagnostic.txt"
    before.write_text("0001\n")
    after.write_text("0001\n0002\n")
    diagnostic.write_text("duplicate test quick\n")
    return [
        "rejection",
        "--exit-code",
        "2",
        "--attempts-before",
        str(before),
        "--attempts-after",
        str(after),
        "--diagnostic",
        str(diagnostic),
    ]


@pytest.mark.parametrize(
    ("subcommand", "expected_exit", "expected_output"),
    [("record", 0, ""), ("rejection", 2, "rejection created an attempt")],
)
def test_validator_cli_exposes_every_check(
    tmp_path: Path, subcommand: str, expected_exit: int, expected_output: str
) -> None:
    result = subprocess.run(
        [
            sys.executable,
            str(FIXTURE / "validate_campaign.py"),
            *_cli_arguments(subcommand, tmp_path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == expected_exit, result.stderr
    if expected_exit == 0:
        assert json.loads(result.stdout)["simulation_record_id"] == RECORD_ID
    else:
        assert expected_output in result.stderr


def test_resume_check_keeps_the_completed_result(tmp_path: Path) -> None:
    _resume(*_resume_pair(tmp_path))


def _after_item(index: int, **fields: object) -> Callable[[Path, Path], None]:
    def mutate(_before: Path, after: Path) -> None:
        rewrite(
            after,
            lambda document: edit_item(
                document["checkpoint"], index, lambda item: item.update(fields)
            ),
        )

    return mutate


def _before_quick(**fields: object) -> Callable[[Path, Path], None]:
    def mutate(before: Path, _after: Path) -> None:
        rewrite(
            before,
            lambda document: edit_item(
                document["checkpoint"], 0, lambda item: item.update(fields)
            ),
        )

    return mutate


def _unchanged(_before: Path, _after: Path) -> None:
    return None


@pytest.mark.parametrize(
    ("mutate", "counts", "message"),
    [
        pytest.param(
            _after_item(0, result=result() | {"grade": "fail"}),
            {},
            "completed result changed during resume",
            id="result-changed",
        ),
        pytest.param(
            _after_item(0, result=result() | {"attempt_ordinal": True}),
            {},
            "completed result changed during resume",
            id="result-type-changed",
        ),
        pytest.param(
            _after_item(0, state="running", active_attempt=attempt(2, "second")),
            {},
            "completed work item was reopened during resume",
            id="completed-reopened",
        ),
        pytest.param(
            _after_item(0, attempt_count=2),
            {},
            "completed work item was reopened during resume",
            id="completed-attempt-count-changed",
        ),
        pytest.param(
            _after_item(1, selection={"kind": "named", "names": ["tail"]}),
            {},
            "resume changed the frozen manifest",
            id="manifest-changed",
        ),
        pytest.param(
            _unchanged,
            {"completed_attempts_after": 2},
            "completed work received another attempt",
            id="completed-retried",
        ),
        pytest.param(
            _unchanged,
            {"interrupted_attempts_after": 1},
            "did not receive exactly one retry",
            id="interrupted-not-retried",
        ),
        pytest.param(
            _before_quick(state="running", result=None),
            {},
            "completed work item had no result before resume",
            id="completed-unfinished",
        ),
    ],
)
def test_resume_check_rejects_faults(
    tmp_path: Path, mutate: Callable[[Path, Path], None], counts: dict[str, int], message: str
) -> None:
    before, after = _resume_pair(tmp_path)
    mutate(before, after)
    with pytest.raises(ValueError, match=message):
        _resume(before, after, **counts)


def test_resume_check_requires_the_completed_test(tmp_path: Path) -> None:
    before, after = _resume_pair(tmp_path)
    with pytest.raises(ValueError, match="no work item selects 'tail'"):
        _validator().validate_interrupted_resume(
            before,
            after,
            completed_test="tail",
            completed_attempts_before=1,
            completed_attempts_after=1,
            interrupted_attempts_before=1,
            interrupted_attempts_after=2,
        )


def test_validator_checks_rejection() -> None:
    validator = _validator()
    validator.validate_rejection(
        exit_code=2,
        attempts_before=["0001"],
        attempts_after=["0001"],
        simulator_started=False,
        diagnostic="duplicate test quick",
    )
    with pytest.raises(ValueError, match="rejection created an attempt"):
        validator.validate_rejection(
            exit_code=2,
            attempts_before=["0001"],
            attempts_after=["0001", "0002"],
            simulator_started=False,
            diagnostic="workload mismatch",
        )


def test_validator_cli_parses_selection_and_resume(tmp_path: Path) -> None:
    validator = _validator()
    simulation = _simulation(tmp_path, ["tail", "quick"])
    selection = [
        "selection",
        str(simulation),
        "--expected-test",
        "tail",
        "--expected-test",
        "quick",
    ]
    assert validator._run(validator._parser().parse_args(selection))["work_items"] == 2
    before, after = _resume_pair(tmp_path)
    resume = [
        "resume",
        "--before",
        str(before),
        "--after",
        str(after),
        "--completed-test",
        "quick",
    ]
    counts = ["1", "1", "1", "2"]
    for name, count in zip(
        (
            "completed-attempts-before",
            "completed-attempts-after",
            "interrupted-attempts-before",
            "interrupted-attempts-after",
        ),
        counts,
        strict=True,
    ):
        resume += [f"--{name}", count]
    assert validator._run(validator._parser().parse_args(resume)) == {
        "check": "resume",
        "valid": True,
    }
