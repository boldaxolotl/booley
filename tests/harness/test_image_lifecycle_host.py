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
    (root / ".booley" / "common" / "docker").mkdir(parents=True)
    recipe = root / ".booley" / "common" / "docker" / "Dockerfile"
    symlink_or_skip(recipe, destination)
    planted_target = recipe.readlink()
    # Model the race: the link appears after context hashing and the ownership check pass.
    checked: list[Path] = []
    monkeypatch.setattr(
        project_image, "is_managed_generated_file", lambda path: checked.append(path) or True
    )
    project_node = next(
        node for node in planned.nodes if node.role is lifecycle.ImageRole.PROJECT_SUBSTRATE
    )
    adapter = build_execution._build_adapter(root, docker_builds.docker, verbose=False)

    with pytest.raises(lifecycle.ImageLifecycleError, match="symlink") as exc_info:
        adapter.build(
            project_node,
            parent_reference=project_node.parent,
            parent_id="sha256:" + "a" * 64,
            contract_labels=(("io.booley.test", "1"),),
        )

    assert recipe in checked
    assert "build inputs rejected" not in str(exc_info.value)
    assert destination.read_text(encoding="utf-8") == "user file"
    assert recipe.readlink() == planted_target
