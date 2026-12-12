"""The shared coverage validators read a Target's ``simulation.json`` v5 Simulation Record."""

import hashlib
import importlib.util
import json
from collections.abc import Callable
from pathlib import Path

import pytest
from tests.qa.simulation_checkpoint_support import (
    as_v4,
    attempt,
    result,
    rewrite,
    work_item,
    write_simulation_json,
)

VALIDATORS = Path(__file__).resolve().parents[2] / "qa/shared/coverage/simulation-record"


def _module(name: str):
    spec = importlib.util.spec_from_file_location(f"qa_coverage_{name}", VALIDATORS / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


recovery = _module("validate_recovery")
aggregate = _module("validate_aggregate")


def _write(path: Path, value: object) -> Path:
    path.write_text(json.dumps(value), encoding="utf-8", newline="\n")
    return path


def _evidence(
    tmp_path: Path, diagnostic: str, control_exit_code: int = 2
) -> tuple[Path, Path, Path]:
    """Write an archived and restored ``simulation.json`` plus a rejection record."""
    terminal = work_item(0, "coverage", kind="coverage_aggregate", item_result=result())
    archived = write_simulation_json(tmp_path / "archived", [terminal], complete=True)
    restored = tmp_path / "restored.json"
    restored.write_bytes(archived.read_bytes())
    digest = "sha256:" + hashlib.sha256(archived.read_bytes()).hexdigest()
    attempts = ["attempt-1"]
    rejection = _write(
        tmp_path / "rejection.json",
        {
            "exit_code": 2,
            "diagnostic": diagnostic,
            "attempts_before": attempts,
            "attempts_after": attempts,
            "attempts_after_restore": attempts,
            "control_exit_code": control_exit_code,
            "control_diagnostic": "start a new run:\n  booley flow sim --target t --coverage",
            "eda_processes_started": [],
            "valid_sha256": digest,
            "restored_sha256": digest,
            "corrupt_sha256": "sha256:" + "0" * 64,
        },
    )
    return archived, restored, rejection


def test_accepts_any_refusal_diagnostic(tmp_path: Path) -> None:
    # Until the 0.6.0 release QA Run confirms Booley's wording, any refusal passes.
    recovery.validate_corrupt_terminal(*_evidence(tmp_path, "start a new run instead"))


def test_rejects_a_blank_refusal_diagnostic(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="corrupt resume diagnostic is missing"):
        recovery.validate_corrupt_terminal(*_evidence(tmp_path, " \n"))


def test_rejects_an_archived_record_without_a_terminal_result(tmp_path: Path) -> None:
    archived, restored, rejection = _evidence(tmp_path, "refused")
    rewrite(
        archived,
        lambda document: document["checkpoint"]["work_item_states"][0].update(result=None),
    )
    restored.write_bytes(archived.read_bytes())

    with pytest.raises(ValueError, match=r"archived simulation\.json has no terminal result"):
        recovery.validate_corrupt_terminal(archived, restored, rejection)


def test_rejects_restored_bytes_that_differ(tmp_path: Path) -> None:
    archived, restored, rejection = _evidence(tmp_path, "refused")
    restored.write_bytes(archived.read_bytes() + b" ")

    with pytest.raises(ValueError, match=r"restored simulation\.json bytes differ"):
        recovery.validate_corrupt_terminal(archived, restored, rejection)


def test_rejects_a_restored_control_that_resumed(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="restored control was not refused"):
        recovery.validate_corrupt_terminal(
            *_evidence(tmp_path, "Simulation Result grade is invalid", control_exit_code=0)
        )


def _interrupted(tmp_path: Path) -> tuple[Path, Path]:
    """Write an interrupted aggregate ``simulation.json``, its attempt directory and refusal."""
    item = work_item(
        0, "coverage", kind="coverage_aggregate", state="running", active_attempt=attempt()
    )
    simulation = write_simulation_json(tmp_path / "targets/sim_toggle", [item], complete=False)
    (simulation.parent / "record/work-items/0001-0000000000000000/attempts/0001-first").mkdir(
        parents=True
    )
    rejection = _write(
        tmp_path / "rejection.json",
        {
            "exit_code": 2,
            "dry_run_exit_code": 2,
            "diagnostic": "start a new run: booley flow sim --target sim_toggle --coverage",
            "attempts_before": ["0001-first"],
            "attempts_after": ["0001-first"],
            "eda_launches": 0,
            "control_exit_code": 0,
        },
    )
    return simulation, rejection


def test_aggregate_accepts_an_interrupted_record(tmp_path: Path) -> None:
    aggregate.validate(*_interrupted(tmp_path))


def _item(**fields: object) -> Callable[[Path, Path], None]:
    def mutate(simulation: Path, _rejection: Path) -> None:
        rewrite(
            simulation,
            lambda document: document["checkpoint"]["work_item_states"][0].update(fields),
        )

    return mutate


def _second_item(simulation: Path, _rejection: Path) -> None:
    checkpoint = json.loads(simulation.read_bytes())["checkpoint"]
    items = [
        plan | state
        for plan, state in zip(
            checkpoint["work_items"], checkpoint["work_item_states"], strict=True
        )
    ]
    write_simulation_json(simulation.parent, [*items, work_item(1, "other")], complete=False)


def _remove_attempt_directory(simulation: Path, _rejection: Path) -> None:
    (simulation.parent / "record/work-items/0001-0000000000000000/attempts/0001-first").rmdir()


def _rejection(mutate: Callable[[dict[str, object]], object]) -> Callable[[Path, Path], None]:
    def apply(_simulation: Path, rejection: Path) -> None:
        document = json.loads(rejection.read_text(encoding="utf-8"))
        mutate(document)
        _write(rejection, document)

    return apply


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        pytest.param(_item(kind="simulation"), "not coverage aggregate", id="not-aggregate"),
        pytest.param(_second_item, "expected one coverage work item", id="two-items"),
        pytest.param(_item(result=result()), "has a terminal result", id="terminal-result"),
        pytest.param(_item(state="pending"), "is not running", id="not-running"),
        pytest.param(_item(attempt_count=0), "has no attempt", id="no-attempt"),
        pytest.param(_item(active_attempt=None), "has no active attempt", id="no-active-attempt"),
        pytest.param(
            _item(active_attempt=attempt(1, "first/..")),
            "attempt identity is invalid",
            id="attempt-id-traversal",
        ),
        pytest.param(
            _remove_attempt_directory,
            "interrupted attempt directory is missing",
            id="missing-attempt-directory",
        ),
        pytest.param(
            _rejection(lambda d: d.update(exit_code=0)), "did not exit 2", id="resume-exit"
        ),
        pytest.param(
            _rejection(lambda d: d.update(dry_run_exit_code=0)),
            "dry-run did not exit 2",
            id="dry-run-exit",
        ),
        pytest.param(
            _rejection(lambda d: d.update(diagnostic="resume failed")),
            "new coverage run",
            id="no-coverage-command",
        ),
        pytest.param(
            _rejection(lambda d: d.update(attempts_after=["0001-first", "0002-second"])),
            "attempt inventory",
            id="inventory-changed",
        ),
        pytest.param(
            _rejection(lambda d: (d.pop("attempts_before"), d.pop("attempts_after"))),
            "omitted the attempt inventory",
            id="omitted-inventory",
        ),
        pytest.param(
            _rejection(lambda d: d.update(eda_launches=1)), "launched EDA", id="eda-launched"
        ),
        pytest.param(
            _rejection(lambda d: d.update(control_exit_code=1)),
            "control did not succeed",
            id="control-failed",
        ),
    ],
)
def test_aggregate_rejects_faults(
    tmp_path: Path, mutate: Callable[[Path, Path], None], message: str
) -> None:
    simulation, rejection = _interrupted(tmp_path)
    mutate(simulation, rejection)

    with pytest.raises(ValueError, match=message):
        aggregate.validate(simulation, rejection)


def test_aggregate_rejects_a_linked_attempt_directory(tmp_path: Path) -> None:
    simulation, rejection = _interrupted(tmp_path)
    attempts = simulation.parent / "record/work-items/0001-0000000000000000/attempts"
    (attempts / "0001-first").rmdir()
    (tmp_path / "elsewhere").mkdir()
    try:
        (attempts / "0001-first").symlink_to(tmp_path / "elsewhere", target_is_directory=True)
    except OSError:
        pytest.skip("this host cannot create directory symlinks")

    with pytest.raises(ValueError, match="interrupted attempt directory is a link"):
        aggregate.validate(simulation, rejection)


def _v4_aggregate(tmp_path: Path) -> None:
    simulation, rejection = _interrupted(tmp_path)
    as_v4(simulation)
    aggregate.validate(simulation, rejection)


def _v4_recovery(tmp_path: Path) -> None:
    archived, restored, rejection = _evidence(tmp_path, "refused")
    as_v4(archived)
    restored.write_bytes(archived.read_bytes())
    recovery.validate_corrupt_terminal(archived, restored, rejection)


@pytest.mark.parametrize(
    "check",
    [pytest.param(_v4_aggregate, id="aggregate"), pytest.param(_v4_recovery, id="recovery")],
)
def test_validators_reject_a_v4_projection(tmp_path: Path, check: Callable[[Path], None]) -> None:
    with pytest.raises(ValueError, match="written by an older Booley"):
        check(tmp_path)
