"""Cases from ``test_image_lifecycle.py`` that exercise real OS behavior on a Windows host."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from booley.runtime.images import build_execution, project_image
from booley.runtime.images import image_lifecycle as lifecycle
from tests.conftest import symlink_or_skip
from tests.harness.test_image_lifecycle import (
    _requirements_project,
    docker_builds,  # noqa: F401  (fixture)
    fake_images_have_ordinary_layout,  # noqa: F401  autouse fixture
)


def test_recipe_write_never_follows_a_planted_link(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    docker_builds: SimpleNamespace,  # noqa: F811 -- shared fixture keeps its required name
) -> None:
    root = _requirements_project(tmp_path)
    planned = docker_builds.refresh_plan(root)
    destination = tmp_path / "outside-recipe"
    destination.write_text("user file", encoding="utf-8")
    (root / ".booley" / "docker").mkdir()
    recipe = root / ".booley" / "docker" / "Dockerfile"
    symlink_or_skip(recipe, destination)
    planted_target = recipe.readlink()
    # Model the race: the link appears after the ownership check has passed.
    monkeypatch.setattr(project_image, "is_managed_generated_file", lambda _path: True)

    with pytest.raises(lifecycle.ImageLifecycleError, match="symlink"):
        build_execution.prepare_convergence(planned)

    assert destination.read_text(encoding="utf-8") == "user file"
    assert recipe.readlink() == planted_target
