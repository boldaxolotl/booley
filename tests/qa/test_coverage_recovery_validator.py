"""The shared coverage validator reads a Target's ``simulation.json`` v5 Simulation Record."""

import hashlib
import importlib.util
import json
from collections.abc import Callable
from pathlib import Path

import pytest
from tests.qa.simulation_checkpoint_support import (
    as_v4,
    attempt,
    edit_item,
    result,
    rewrite,
    work_item,
    write_simulation_json,
)

VALIDATORS = Path(__file__).resolve().parents[2] / "qa/shared/coverage/simulation-record"
BUNDLE = "sha256:" + "b" * 64


def _module(name: str):
    spec = importlib.util.spec_from_file_location(f"qa_coverage_{name}", VALIDATORS / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


recovery = _module("validate_recovery")


def _write(path: Path, value: object) -> Path:
    path.write_text(json.dumps(value), encoding="utf-8", newline="\n")
    return path


def _complete_items() -> list[dict[str, object]]:
    return [
        work_item(0, "half", kind="coverage_test_run", item_result=result(bundle_id=BUNDLE)),
        work_item(1, "upper", kind="coverage_test_run", item_result=result(bundle_id=BUNDLE)),
        work_item(2, None, kind="coverage_merge", item_result=result(bundle_id=BUNDLE)),
    ]


def _evidence(
    tmp_path: Path, diagnostic: str, control_exit_code: int = 0
) -> tuple[Path, Path, Path]:
    """Write an archived and restored ``simulation.json`` plus a rejection record."""
    archived = write_simulation_json(tmp_path / "archived", _complete_items(), complete=True)
    restored = tmp_path / "restored.json"
    restored.write_bytes(archived.read_bytes())
    digest = "sha256:" + hashlib.sha256(archived.read_bytes()).hexdigest()
    attempts = ["0001-first"]
    rejection = _write(
        tmp_path / "rejection.json",
        {
            "exit_code": 2,
            "diagnostic": diagnostic,
            "attempts_before": attempts,
            "attempts_after": attempts,
            "attempts_after_restore": attempts,
            "control_exit_code": control_exit_code,
            "eda_processes_started": [],
            "control_eda_processes_started": [],
            "valid_sha256": digest,
            "restored_sha256": digest,
            "corrupt_sha256": "sha256:" + "0" * 64,
        },
    )
    return archived, restored, rejection


def test_accepts_any_refusal_diagnostic(tmp_path: Path) -> None:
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


def test_rejects_a_restored_control_that_failed(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="restored control did not exit 0"):
        recovery.validate_corrupt_terminal(
            *_evidence(tmp_path, "Simulation Result grade is invalid", control_exit_code=2)
        )


def test_corrupt_terminal_rejects_bool_eda_and_incomplete_archive(tmp_path: Path) -> None:
    archived, restored, rejection = _evidence(tmp_path / "bool", "refused")
    doc = json.loads(rejection.read_text(encoding="utf-8"))
    doc["control_exit_code"] = False
    _write(rejection, doc)
    with pytest.raises(ValueError, match="restored control did not exit 0"):
        recovery.validate_corrupt_terminal(archived, restored, rejection)

    doc["control_exit_code"] = 0
    doc["control_eda_processes_started"] = ["verilator"]
    _write(rejection, doc)
    with pytest.raises(ValueError, match="restored control launched EDA"):
        recovery.validate_corrupt_terminal(archived, restored, rejection)

    archived2, restored2, rejection2 = _evidence(tmp_path / "inc", "refused")
    rewrite(archived2, lambda d: d.update(complete=False))
    restored2.write_bytes(archived2.read_bytes())
    with pytest.raises(ValueError, match=r"archived simulation\.json is not complete"):
        recovery.validate_corrupt_terminal(archived2, restored2, rejection2)


def _resume_items(merge_only: bool) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
    half = work_item(0, "half", kind="coverage_test_run", item_result=result(bundle_id=BUNDLE))
    upper_done = work_item(
        1, "upper", kind="coverage_test_run", item_result=result(bundle_id=BUNDLE)
    )
    if merge_only:
        before = [
            half,
            upper_done,
            work_item(2, None, kind="coverage_merge", state="running", active_attempt=attempt()),
        ]
        after = [
            half,
            upper_done,
            work_item(
                2,
                None,
                kind="coverage_merge",
                attempt_count=2,
                item_result=result(2, "second", bundle_id=BUNDLE),
            ),
        ]
        return before, after
    before = [
        half,
        work_item(1, "upper", kind="coverage_test_run", state="running", active_attempt=attempt()),
        work_item(2, None, kind="coverage_merge", state="pending", attempt_count=0),
    ]
    after = [
        half,
        work_item(
            1,
            "upper",
            kind="coverage_test_run",
            attempt_count=2,
            item_result=result(2, "second", bundle_id=BUNDLE),
        ),
        work_item(2, None, kind="coverage_merge", item_result=result(bundle_id=BUNDLE)),
    ]
    return before, after


def _resume_fixture(tmp_path: Path, *, merge_only: bool = False) -> tuple[Path, Path, Path]:
    """Write interrupted + resumed ``simulation.json`` pair and resume evidence."""
    before, after = _resume_items(merge_only)
    active_dir = (
        "0003-0000000000000002/attempts/0001-first"
        if merge_only
        else "0002-0000000000000001/attempts/0001-first"
    )
    dry_out = (
        "manifest: ok\ncompleted: half, upper\ninterrupted: coverage_merge\nmismatches: 0\n"
        if merge_only
        else "manifest: ok\ncompleted: half\ninterrupted: upper@1\nmismatches: 0\n"
    )
    u_after = ["0001-first", "0002-second"] if merge_only else ["0001-first", "0002-second", "m1"]
    interrupted = write_simulation_json(tmp_path / "interrupted", before, complete=False)
    (interrupted.parent / "record/work-items" / active_dir).mkdir(parents=True)
    resumed = write_simulation_json(tmp_path / "resumed", after, complete=True)
    digest = "sha256:" + hashlib.sha256(interrupted.read_bytes()).hexdigest()
    evidence = _write(
        tmp_path / "resume.json",
        {
            "dry_run_exit_code": 0,
            "dry_run_eda_launches": 0,
            "dry_run_sha256": digest,
            "dry_run_output": dry_out,
            "resume_exit_code": 0,
            "builds_on_resume": 0,
            "completed_attempts_before": ["0001-first"],
            "completed_attempts_after": ["0001-first"],
            "unfinished_attempts_before": ["0001-first"],
            "unfinished_attempts_after": u_after,
        },
    )
    return interrupted, resumed, evidence


@pytest.mark.parametrize("merge_only", [False, True], ids=["interrupted-test-run", "merge-only"])
def test_coverage_resume_accepts_interrupted_per_test_run_recovery(
    tmp_path: Path, merge_only: bool
) -> None:
    recovery.validate_coverage_resume(*_resume_fixture(tmp_path, merge_only=merge_only))


def _mut_interrupted(
    mutate: Callable[[dict[str, object]], object],
) -> Callable[[Path, Path, Path], None]:
    return lambda interrupted, _resumed, _ev: rewrite(interrupted, mutate)


def _mut_resumed(
    mutate: Callable[[dict[str, object]], object],
) -> Callable[[Path, Path, Path], None]:
    return lambda _interrupted, resumed, _ev: rewrite(resumed, mutate)


def _mut_ev(mutate: Callable[[dict[str, object]], object]) -> Callable[[Path, Path, Path], None]:
    def apply(_interrupted: Path, _resumed: Path, evidence: Path) -> None:
        doc = json.loads(evidence.read_text(encoding="utf-8"))
        mutate(doc)
        _write(evidence, doc)

    return apply


def _rm_active(interrupted: Path, _resumed: Path, _ev: Path) -> None:
    (interrupted.parent / "record/work-items/0002-0000000000000001/attempts/0001-first").rmdir()


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        pytest.param(
            _mut_interrupted(
                lambda d: edit_item(
                    d["checkpoint"], 0, lambda i: i.update(kind="coverage_aggregate")
                )  # type: ignore[arg-type]
            ),
            "not coverage_test_run",
            id="aggregate-kind-rejected",
        ),
        pytest.param(
            _mut_interrupted(
                lambda d: edit_item(
                    d["checkpoint"], 2, lambda i: i.update(kind="coverage_test_run")
                )  # type: ignore[arg-type]
            ),
            "not coverage_merge",
            id="missing-trailing-merge",
        ),
        pytest.param(
            _mut_resumed(
                lambda d: d["checkpoint"].update(manifest_sha256="sha256:" + "c" * 64)  # type: ignore[union-attr]
            ),
            "frozen manifest changed",
            id="manifest-changed",
        ),
        pytest.param(
            _mut_resumed(
                lambda d: edit_item(d["checkpoint"], 0, lambda i: i.update(attempt_count=2))  # type: ignore[arg-type]
            ),
            "completed work item changed on resume",
            id="completed-rerun",
        ),
        pytest.param(
            _mut_resumed(
                lambda d: edit_item(
                    d["checkpoint"],  # type: ignore[arg-type]
                    1,
                    lambda i: i.update(result=result(2, "second", bundle_id="sha256:" + "d" * 64)),
                )
            ),
            "do not share one bundle_id",
            id="mismatched-bundle-id",
        ),
        pytest.param(
            _mut_resumed(
                lambda d: (
                    d.update(simulation_record_id="other-record"),
                    d["checkpoint"].update(simulation_record_id="other-record"),  # type: ignore[union-attr]
                )
            ),
            "simulation_record_id changed",
            id="record-id-changed",
        ),
        pytest.param(
            _mut_resumed(
                lambda d: edit_item(d["checkpoint"], 1, lambda i: i.update(attempt_count=3))  # type: ignore[arg-type]
            ),
            "did not record one resume attempt",
            id="unfinished-attempt-count",
        ),
        pytest.param(
            _mut_ev(lambda d: d.update(dry_run_exit_code=2)),
            "dry-run did not exit 0",
            id="dry-run-exit",
        ),
        pytest.param(
            _mut_ev(lambda d: d.update(dry_run_exit_code=False)),
            "dry-run did not exit 0",
            id="dry-run-exit-bool",
        ),
        pytest.param(
            _mut_ev(lambda d: d.update(dry_run_eda_launches=1)),
            "dry-run launched EDA",
            id="dry-run-eda",
        ),
        pytest.param(
            _mut_ev(lambda d: d.update(dry_run_sha256="sha256:" + "0" * 64)),
            "dry-run mutated simulation.json",
            id="dry-run-sha256",
        ),
        pytest.param(
            _mut_ev(lambda d: d.update(dry_run_output="manifest: ok\nmismatches: 0\n")),
            "missing unfinished test upper",
            id="dry-run-missing-test",
        ),
        pytest.param(
            _mut_ev(lambda d: d.update(resume_exit_code=2)),
            "coverage resume did not exit 0",
            id="resume-exit",
        ),
        pytest.param(
            _mut_ev(lambda d: d.update(builds_on_resume=1)),
            "rebuilt the simulator bundle",
            id="rebuilt-bundle",
        ),
        pytest.param(
            _mut_ev(lambda d: d.update(completed_attempts_after=["0001-first", "0002-second"])),
            "completed work item attempt inventory changed",
            id="completed-attempts-grew",
        ),
        pytest.param(
            _mut_ev(lambda d: d.update(unfinished_attempts_after=["0001-first"])),
            "unfinished work item attempt inventory count is wrong",
            id="unfinished-attempts-wrong",
        ),
        pytest.param(
            _mut_ev(
                lambda d: d.update(unfinished_attempts_after=["replacement", "0002-second", "m1"])
            ),
            "dropped a prior attempt",
            id="unfinished-attempts-dropped",
        ),
        pytest.param(
            _mut_ev(
                lambda d: d.update(
                    unfinished_attempts_after=["0001-first", "0001-first", "0002-second"]
                )
            ),
            "contains duplicates",
            id="unfinished-attempts-duplicate",
        ),
        pytest.param(_rm_active, "interrupted attempt directory is missing", id="missing-dir"),
    ],
)
def test_coverage_resume_rejects_faults(
    tmp_path: Path, mutate: Callable[[Path, Path, Path], None], message: str
) -> None:
    interrupted, resumed, evidence = _resume_fixture(tmp_path)
    mutate(interrupted, resumed, evidence)

    with pytest.raises(ValueError, match=message):
        recovery.validate_coverage_resume(interrupted, resumed, evidence)


def test_coverage_resume_rejects_a_linked_attempt_directory(tmp_path: Path) -> None:
    interrupted, resumed, evidence = _resume_fixture(tmp_path)
    attempts = interrupted.parent / "record/work-items/0002-0000000000000001/attempts"
    (attempts / "0001-first").rmdir()
    (tmp_path / "elsewhere").mkdir()
    try:
        (attempts / "0001-first").symlink_to(tmp_path / "elsewhere", target_is_directory=True)
    except OSError:
        pytest.skip("this host cannot create directory symlinks")

    with pytest.raises(ValueError, match="interrupted attempt directory is a link"):
        recovery.validate_coverage_resume(interrupted, resumed, evidence)


def _v4_resume(tmp_path: Path) -> None:
    interrupted, resumed, evidence = _resume_fixture(tmp_path)
    as_v4(interrupted)
    recovery.validate_coverage_resume(interrupted, resumed, evidence)


def _v4_recovery(tmp_path: Path) -> None:
    archived, restored, rejection = _evidence(tmp_path, "refused")
    as_v4(archived)
    restored.write_bytes(archived.read_bytes())
    recovery.validate_corrupt_terminal(archived, restored, rejection)


@pytest.mark.parametrize(
    "check",
    [pytest.param(_v4_resume, id="coverage-resume"), pytest.param(_v4_recovery, id="recovery")],
)
def test_validators_reject_a_v4_projection(tmp_path: Path, check: Callable[[Path], None]) -> None:
    with pytest.raises(ValueError, match="written by an older Booley"):
        check(tmp_path)
