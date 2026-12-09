"""Cases from ``test_project_resources.py`` that exercise real OS behavior on a Windows host."""

from __future__ import annotations

from pathlib import Path

from tests.conftest import symlink_or_skip
from tests.fake_docker_executable import FakeDocker
from tests.runtime.test_project_resources import (
    _container,
    _id,
    _image,
    docker,  # noqa: F401  (fixture)
)

from booley.runtime.images import image_lifecycle
from booley.runtime.session import project_resources


def test_records_of_a_root_since_replaced_by_a_symlink_stay_readable(
    tmp_path: Path,
    docker: FakeDocker,  # noqa: F811 -- shared fixture keeps its required name
) -> None:
    root = tmp_path / "chip"
    root.mkdir()
    image_lifecycle.OwnedImages(root).record({}, (_id("5"), _id("6")))
    root.rmdir()
    (tmp_path / "elsewhere").mkdir()
    symlink_or_skip(root, tmp_path / "elsewhere", target_is_directory=True)
    docker.images = {_id("5"): _image("5"), _id("6"): _image("6")}
    docker.containers = {"c" * 64: _container("6", "unrelated")}

    listed = project_resources.leftovers(str(root))
    kept = project_resources.purge(str(root)).kept

    assert [(item.name, item.reason) for item in listed] == [
        (_id("5"), "unused"),
        (_id("6"), "in-use"),
    ]
    assert len(kept) == 1
    assert kept[0].startswith(f"{_id('6')}: retained (")
    assert image_lifecycle.OwnedImages(str(root)).ids == [_id("6")]
