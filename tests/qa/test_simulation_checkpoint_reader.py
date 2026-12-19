"""The shared QA reader accepts Booley 0.6 ``simulation.json`` and refuses older formats."""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path

import pytest
import qa.shared.campaign_artifacts as artifacts
from tests.flows.sim.simulation_record_test_support import _two_item_manifest, publish_record
from tests.qa.simulation_checkpoint_support import (
    as_v4,
    attempt,
    rewrite,
    work_item,
    write_simulation_json,
)

from booley.flows.sim.record.record_paths import attempt_directory_name, work_item_directory_name


def test_reads_the_checkpoint_booley_writes(tmp_path: Path) -> None:
    target = tmp_path / "targets" / "sim"
    publish_record(target / "record", _two_item_manifest(), tmp_path)  # type: ignore[arg-type]

    projection, checkpoint, raw = artifacts.load_simulation_json(target / "simulation.json")

    assert raw == (target / "simulation.json").read_bytes()
    assert projection["complete"] is False
    frozen = artifacts.frozen_manifest(checkpoint)
    assert "checkout_root" not in frozen
    assert [set(item) & {"state", "result"} for item in frozen["work_items"]] == [set(), set()]  # type: ignore[union-attr]


def test_attempt_directory_follows_the_record_layout(tmp_path: Path) -> None:
    simulation = tmp_path / "targets" / "sim" / "simulation.json"
    item = work_item(2, "quick")

    path = artifacts.attempt_directory(simulation, item, attempt(3, "retry"))

    assert path == (
        simulation.parent
        / "record/work-items"
        / work_item_directory_name(str(item["work_item_id"]))
        / "attempts"
        / attempt_directory_name(3, "retry")
    )


@pytest.mark.parametrize(
    ("ordinal", "attempt_id"),
    [
        pytest.param(True, "retry", id="ordinal-bool"),
        pytest.param(0, "retry", id="ordinal-zero"),
        pytest.param(10_000, "retry", id="ordinal-too-large"),
        pytest.param(1, "", id="empty"),
        pytest.param(1, "first/..", id="slash"),
        pytest.param(1, "first\\..", id="backslash"),
        pytest.param(1, " first", id="padded"),
        pytest.param(1, None, id="not-a-string"),
    ],
)
def test_attempt_directory_refuses_an_invalid_attempt(
    tmp_path: Path, ordinal: object, attempt_id: object
) -> None:
    simulation = tmp_path / "targets" / "sim" / "simulation.json"
    with pytest.raises(ValueError, match="attempt identity is invalid"):
        artifacts.attempt_directory(
            simulation,
            work_item(2, "quick"),
            {"attempt_ordinal": ordinal, "attempt_id": attempt_id},
        )


def test_attempt_directory_refuses_an_invalid_work_item(tmp_path: Path) -> None:
    simulation = tmp_path / "targets" / "sim" / "simulation.json"
    with pytest.raises(ValueError, match="work item identity is invalid"):
        artifacts.attempt_directory(simulation, {"work_item_id": "item:x"}, attempt())


def _older(schema: str) -> Callable[[dict[str, object]], object]:
    return lambda document: document.update({"$schema": schema})


@pytest.mark.parametrize(
    ("mutate", "label"),
    [
        pytest.param(None, "a Booley 0.5 simulation.json", id="v4-projection"),
        pytest.param(
            _older("booley.simulation-record-manifest/v1"),
            "a retired record/manifest.json",
            id="record-manifest",
        ),
        pytest.param(
            _older("booley.simulation-record-summary/v1"),
            "a retired record/summary.json",
            id="record-summary",
        ),
        pytest.param(
            _older("booley.simulation-result/v5"),
            "a retired work-item result.json",
            id="work-item-result",
        ),
        pytest.param(
            _older("booley.simulation-attempt/v2"), "a retired attempt.json", id="attempt"
        ),
    ],
)
def test_refuses_older_formats(
    tmp_path: Path, mutate: Callable[[dict[str, object]], object] | None, label: str
) -> None:
    path = write_simulation_json(tmp_path, [work_item(0, "quick")], complete=True)
    if mutate is None:
        as_v4(path)
    else:
        rewrite(path, mutate)

    with pytest.raises(ValueError, match=re.escape(f"{label} was written by an older Booley")):
        artifacts.load_simulation_json(path)


def _set_checkpoint(**fields: object) -> Callable[[dict[str, object]], object]:
    return lambda document: document["checkpoint"].update(fields)  # type: ignore[union-attr]


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        pytest.param(
            _set_checkpoint(simulation_record_id="other"),
            "names a different Simulation Record than its checkpoint",
            id="record-id",
        ),
        pytest.param(
            lambda document: (
                document.pop("simulation_record_id"),
                document["checkpoint"].pop("simulation_record_id"),
            ),
            "Simulation Record identity is invalid",
            id="record-id-missing",
        ),
        pytest.param(
            lambda document: (
                document.update(simulation_record_id=[]),
                document["checkpoint"].update(simulation_record_id=[]),
            ),
            "Simulation Record identity is invalid",
            id="record-id-not-a-string",
        ),
        pytest.param(
            lambda document: document.update(complete="true"),
            "complete flag is invalid",
            id="complete-not-boolean",
        ),
        pytest.param(
            lambda document: document.pop("complete"),
            "complete flag is invalid",
            id="complete-missing",
        ),
        pytest.param(
            _set_checkpoint(**{"$schema": "booley.simulation-checkpoint/v9"}),
            "checkpoint schema is not supported",
            id="checkpoint-schema",
        ),
        pytest.param(
            lambda document: document.pop("checkpoint"),
            "has no Simulation Record checkpoint",
            id="no-checkpoint",
        ),
        pytest.param(
            _set_checkpoint(manifest_sha256="sha256:bad"),
            "checkpoint manifest digest is invalid",
            id="digest-form",
        ),
        pytest.param(
            _set_checkpoint(work_items=[["not an object"]]),
            "checkpoint work items are invalid",
            id="work-items",
        ),
        pytest.param(
            _set_checkpoint(work_item_states=[]),
            "work item states disagree with the plan",
            id="states-shorter-than-plan",
        ),
        pytest.param(
            lambda document: document.update({"$schema": "booley.simulation-projection/v9"}),
            "not a Booley 0.6 simulation.json",
            id="unknown-schema",
        ),
    ],
)
def test_rejects_a_tampered_checkpoint(
    tmp_path: Path, mutate: Callable[[dict[str, object]], object], message: str
) -> None:
    path = write_simulation_json(tmp_path, [work_item(0, "quick")], complete=True)
    artifacts.load_simulation_json(path)
    rewrite(path, mutate)

    with pytest.raises(ValueError, match=message):
        artifacts.load_simulation_json(path)


def test_rejects_a_document_that_is_not_an_object(tmp_path: Path) -> None:
    path = tmp_path / "simulation.json"
    path.write_bytes(b"[]\n")

    with pytest.raises(ValueError, match="expected a JSON object"):
        artifacts.load_simulation_json(path)
