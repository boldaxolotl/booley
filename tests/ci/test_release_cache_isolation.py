"""Release jobs restore no Actions cache (see .github/ci/README.md#release-jobs-restore-no-cache)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

_ROOT = Path(__file__).parents[2]
# Runs only on a dispatch, and its candidate base is never promoted.
_DISPATCH_ONLY = {"docker-publish.yml:runtime-base:Build and push candidate stable runtime base"}
_CACHE_ACTIONS = ("actions/cache@", "actions/cache/restore@", "Swatinem/rust-cache@")


def _restores_cache(step: dict[str, Any]) -> bool:
    uses, inputs = step.get("uses", ""), step.get("with") or {}
    return (
        uses.startswith(_CACHE_ACTIONS)
        or (uses.startswith("actions/setup-") and bool(inputs.get("cache")))
        or (uses.startswith("docker/build-push-action@") and bool(inputs.get("cache-from")))
        or "--cache-from" in step.get("run", "")
    )


def test_release_jobs_restore_no_cache() -> None:
    found = set()
    for name in ("publish.yml", "docker-publish.yml"):
        document = yaml.safe_load((_ROOT / ".github/workflows" / name).read_text(encoding="utf-8"))
        for job_name, job in document["jobs"].items():
            found |= {
                f"{name}:{job_name}:{s.get('name') or s['uses']}"
                for s in job.get("steps", ())
                if _restores_cache(s)
            }
    assert found == _DISPATCH_ONLY


@pytest.mark.parametrize(
    ("step", "restores"),
    [
        ({"uses": "actions/setup-python@x", "with": {"cache": "pip"}}, True),
        ({"uses": "actions/setup-python@x", "with": {"python-version": "3.13"}}, False),
        ({"uses": "actions/cache/restore@x", "with": {"key": "k"}}, True),
        ({"uses": "docker/build-push-action@x", "with": {"cache-from": "type=gha"}}, True),
        ({"uses": "docker/build-push-action@x", "with": {"push": True}}, False),
        ({"run": "docker buildx build --cache-from type=gha ."}, True),
    ],
)
def test_detector_classifies_cache_restores(step: dict[str, Any], restores: bool) -> None:
    assert _restores_cache(step) is restores
