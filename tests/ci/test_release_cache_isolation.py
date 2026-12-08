"""Release jobs restore no Actions cache (see .github/ci/README.md#release-jobs-restore-no-cache)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

_ROOT = Path(__file__).parents[2]
_RELEASE_WORKFLOWS = ("publish.yml", "docker-publish.yml")
# Runs only on a dispatch, and its candidate base is never promoted.
_DISPATCH_ONLY_RESTORES = frozenset(
    {"docker-publish.yml:runtime-base:Build and push candidate stable runtime base"}
)
_CACHE_ACTIONS = ("actions/cache@", "actions/cache/restore@", "Swatinem/rust-cache@")


def _restores_cache(step: dict[str, Any]) -> bool:
    """Whether the step can restore an Actions cache entry."""
    uses = step.get("uses", "")
    inputs = step.get("with") or {}
    if uses.startswith(_CACHE_ACTIONS):
        return True
    if uses.startswith("actions/setup-") and inputs.get("cache"):
        return True
    if uses.startswith("docker/build-push-action@") and inputs.get("cache-from"):
        return True
    return "--cache-from" in step.get("run", "")


def _steps(job: dict[str, Any]) -> list[dict[str, Any]]:
    """The job's steps, with each local composite action's steps inlined."""
    steps: list[dict[str, Any]] = []
    for step in job.get("steps", ()):
        steps.append(step)
        uses = step.get("uses", "")
        if uses.startswith("./.github/actions/"):
            action = yaml.safe_load((_ROOT / uses / "action.yml").read_text(encoding="utf-8"))
            steps.extend(action["runs"].get("steps", ()))
    return steps


def _cache_restores() -> list[str]:
    """``workflow:job:step`` for every cache-restoring step in a release workflow."""
    found: list[str] = []
    for name in _RELEASE_WORKFLOWS:
        document = yaml.safe_load((_ROOT / ".github/workflows" / name).read_text(encoding="utf-8"))
        for job_name, job in document["jobs"].items():
            for step in _steps(job):
                if _restores_cache(step):
                    label = step.get("name") or step.get("uses")
                    found.append(f"{name}:{job_name}:{label}")
    return found


def test_release_jobs_restore_no_cache() -> None:
    """A job that builds or pushes a release artifact starts from no restored cache."""
    assert set(_cache_restores()) == _DISPATCH_ONLY_RESTORES


@pytest.mark.parametrize(
    "step",
    [
        {"uses": "actions/setup-python@abc", "with": {"python-version": "3.13", "cache": "pip"}},
        {"uses": "Swatinem/rust-cache@abc", "with": {"workspaces": "crates/bwave"}},
        {"uses": "actions/cache@abc", "with": {"path": "x", "key": "k"}},
        {"uses": "actions/cache/restore@abc", "with": {"path": "x", "key": "k"}},
        {"uses": "docker/build-push-action@abc", "with": {"cache-from": "type=gha,scope=s"}},
        {"run": "docker buildx build --cache-from type=gha,scope=s ."},
    ],
)
def test_detector_sees_each_cache_restore(step: dict[str, Any]) -> None:
    assert _restores_cache(step)


@pytest.mark.parametrize(
    "step",
    [
        {"uses": "actions/setup-python@abc", "with": {"python-version": "3.13"}},
        {"uses": "docker/build-push-action@abc", "with": {"push": True}},
        {"uses": "actions/checkout@abc"},
        {"run": "python -m build"},
    ],
)
def test_detector_ignores_steps_without_a_cache(step: dict[str, Any]) -> None:
    assert not _restores_cache(step)
