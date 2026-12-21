"""Which artifact supplies the durations CI shards are balanced with."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parents[2] / ".github/scripts"))


def _artifact(run: int, branch: str = "main", head: int = 1, expired: bool = False) -> dict:
    workflow_run = {
        "id": run,
        "head_branch": branch,
        "repository_id": 1,
        "head_repository_id": head,
    }
    return {"expired": expired, "workflow_run": workflow_run}


@pytest.mark.parametrize(
    ("artifacts", "expected"),
    [
        ([_artifact(17), _artifact(12)], 17),
        ([_artifact(30, head=2), _artifact(17)], 17),
        ([_artifact(30, branch="feature"), _artifact(17)], 17),
        ([_artifact(30, expired=True), _artifact(17)], 17),
        ([_artifact(30, head=2), _artifact(31, expired=True)], None),
        ([None, {"expired": False}, {"expired": False, "workflow_run": {"id": 3}}], None),
        ([], None),
    ],
    ids=["newest", "fork", "branch", "expired", "none-eligible", "incomplete", "empty"],
)
def test_newest_main_run_accepts_only_main_of_this_repository(
    artifacts: list[object], expected: int | None
) -> None:
    from ci_durations import newest_main_run

    assert newest_main_run({"total_count": len(artifacts), "artifacts": artifacts}) == expected


@pytest.mark.parametrize("payload", [[], {}, {"artifacts": "none"}])
def test_a_response_that_is_no_artifact_list_is_rejected(payload: object) -> None:
    from ci_durations import newest_main_run

    with pytest.raises(ValueError, match="artifact list"):
        newest_main_run(payload)


@pytest.mark.parametrize(
    ("artifacts", "line"), [([_artifact(17)], "run_id=17\n"), ([], "run_id=\n")]
)
def test_the_command_prints_the_workflow_output(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], artifacts: list[object], line: str
) -> None:
    from ci_durations import main

    response = tmp_path / "artifacts.json"
    response.write_bytes(json.dumps({"artifacts": artifacts}).encode())

    assert main([str(response)]) == 0
    assert capsys.readouterr().out == line
