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

    assert (
        path == simulation.parent / "record/work-items/0003-0000000000000002/attempts/0003-retry"
    )
    with pytest.raises(ValueError, match="attempt identity is invalid"):
        artifacts.attempt_directory(simulation, item, attempt(True, "retry"))  # type: ignore[arg-type]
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
