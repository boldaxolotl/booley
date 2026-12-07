"""Per-Project Docker leftovers, observed through a fake Docker CLI."""

from __future__ import annotations

import contextlib
import json
from pathlib import Path

import pytest
from tests.conftest import symlink_or_skip
from tests.fake_docker_executable import FakeDocker, install_fake_docker

from booley.config.sandbox import project_image_name_for_identity
from booley.core.project_identity import project_label_id, project_name_id
from booley.projects.image_keepers import Leftover
from booley.runtime.images import image_lifecycle
from booley.runtime.session import project_resources
from booley.runtime.session.session_issuance import keeper_image_for_identity

_PROJECT_LABEL = "booley.project-id"


def _id(char: str) -> str:
    return "sha256:" + char * 64


def _image(char: str, size: str = "1GB", layers: int = 1) -> dict[str, object]:
    return {"Id": _id(char), "Size": size, "Layers": ["layer"] * layers}


def _container(image: str, label: str, *volumes: str) -> dict[str, object]:
    return {"Image": _id(image), "Volumes": list(volumes), "Labels": {_PROJECT_LABEL: label}}


@pytest.fixture
def docker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeDocker:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    return install_fake_docker(tmp_path / "docker-bin", monkeypatch, {}, images={})


@pytest.mark.parametrize("df_fails", [False, True])
def test_leftovers_lists_only_this_projects_resources(
    tmp_path: Path, docker: FakeDocker, df_fails: bool
) -> None:
    root, other = str(tmp_path / "chip"), str(tmp_path / "other")
    family = project_image_name_for_identity(root)
    keeper = keeper_image_for_identity(root)
    docker.images = {
        f"{family}:latest": _image("1", "5.1GB"),
        keeper: _image("1", "5.1GB"),
        f"{family}-wheel:latest": _image("2", "1.2GB"),
        "mirror/wheel:copy": _image("2", "1.2GB"),
        f"{project_image_name_for_identity(other)}:latest": _image("3", "5GB"),
        "ubuntu:24.04": _image("4", "80MB"),
        _id("5"): _image("5", "4.9GB"),
        _id("6"): _image("6", "4.8GB"),
        f"{family}:<none>": _image("7", "4.7GB"),
    }
    image_lifecycle.OwnedImages(Path(root)).record({}, (_id("5"),))
    used = f"booley-codex-state-{project_name_id(root)}"
    idle = f"booley-claude-state-{project_name_id(root)}-subscription"
    other_volume = f"booley-codex-state-{project_name_id(other)}"
    docker.volumes = {used: {}, idle: {}, other_volume: {}}
    docker.containers = {
        "c" * 64: _container("1", project_label_id(root), used),
        "d" * 64: _container("3", project_label_id(other)),
    }
    docker.networks = {
        "chip-flexnet": {_PROJECT_LABEL: project_name_id(root)},
        "other-net": {_PROJECT_LABEL: project_label_id(other)},
    }
    sizes = {used: "300MB", idle: "N/A", other_volume: "1MB"}
    rows = [{"Name": name, "Size": size} for name, size in sizes.items()]
    df = json.dumps({"Images": [], "Volumes": rows})
    docker.answer("system", "df", code=int(df_fails), stdout=df)

    found = project_resources.leftovers(root)

    assert found == (
        Leftover(
            "image", _id("1"), "in-use", "5.1GB", tuple(sorted((f"{family}:latest", keeper)))
        ),
        Leftover(
            "image", _id("2"), "shared", "1.2GB", (f"{family}-wheel:latest", "mirror/wheel:copy")
        ),
        Leftover("image", _id("5"), "unused", "4.9GB"),
        Leftover("image", _id("7"), "unrecorded", "4.7GB"),
        Leftover("volume", idle, "unused"),
        Leftover("volume", used, "in-use", None if df_fails else "300MB"),
        Leftover("container", "c" * 64, "labelled"),
        Leftover("network", "chip-flexnet", "labelled"),
    )


def test_records_of_a_root_since_replaced_by_a_symlink_stay_readable(
    tmp_path: Path, docker: FakeDocker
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


@pytest.mark.parametrize(
    ("docker_cli", "message"), [(True, "daemon down"), (False, "docker image ls: ")]
)
def test_leftovers_fails_loud_when_docker_cannot_list_images(
    tmp_path: Path, docker: FakeDocker, docker_cli: bool, message: str
) -> None:
    docker.answer("image", "ls", code=1, stderr="daemon down")
    cli = contextlib.nullcontext() if docker_cli else docker.absent()
    with cli, pytest.raises(RuntimeError, match=message):
        project_resources.leftovers(str(tmp_path / "chip"))


def _purge_host(docker: FakeDocker, root: str, other: str) -> None:
    family = project_image_name_for_identity(root)
    docker.images = {
        f"{family}-standard-substrate:latest": _image("1", layers=10),
        f"{family}:latest": _image("2", layers=12),
        keeper_image_for_identity(root): _image("2", layers=12),
        f"{family}-wheel:latest": _image("3", layers=3),
        "mirror/wheel:copy": _image("3", layers=3),
        f"{family}-layout-x:latest": _image("4", layers=13),
        _id("5"): _image("5"),
        f"{family}:<none>": _image("6"),
        f"{project_image_name_for_identity(other)}:latest": _image("7"),
    }
    image_lifecycle.OwnedImages(Path(root)).record({}, (_id("5"),))
    used = f"booley-codex-state-{project_name_id(root)}"
    docker.volumes = {
        used: {},
        f"booley-claude-state-{project_name_id(root)}": {},
        f"booley-t3-state-{project_name_id(root)}": {},
        f"booley-codex-state-{project_name_id(other)}": {},
    }
    docker.containers = {"c" * 64: _container("4", project_label_id(root), used)}


def test_purge_removes_only_unused_resources_proven_to_be_the_projects(
    tmp_path: Path, docker: FakeDocker
) -> None:
    root, other = str(tmp_path / "chip"), str(tmp_path / "other")
    family = project_image_name_for_identity(root)
    _purge_host(docker, root, other)

    result = project_resources.purge(root)

    # Children before parents; the in-use layout image and its volume stay.
    assert result.removed == (
        keeper_image_for_identity(root),
        f"{family}:latest",
        f"{family}-standard-substrate:latest",
        f"{family}-wheel:latest",
        _id("5"),
        f"booley-claude-state-{project_name_id(root)}",
        f"booley-t3-state-{project_name_id(root)}",
    )
    removals = [c[-1] for c in docker.calls if c[:2] in (["image", "rm"], ["volume", "rm"])]
    assert removals == list(result.removed)
    # The mirrored wheel bytes survive their Project tag and are named as kept.
    assert result.kept == (f"{_id('3')}: bytes kept (another image or tag still needs them)",)
    assert set(docker.images) == {
        "mirror/wheel:copy",
        f"{family}-layout-x:latest",
        f"{family}:<none>",
        f"{project_image_name_for_identity(other)}:latest",
    }
    # The mirrored wheel bytes are no longer the Project's once its own tag is gone.
    assert [(item.name, item.reason) for item in project_resources.leftovers(root)] == [
        (_id("4"), "in-use"),
        (_id("6"), "unrecorded"),
        (f"booley-codex-state-{project_name_id(root)}", "in-use"),
        ("c" * 64, "labelled"),
    ]


def test_purge_disowns_an_image_another_project_still_tags(
    tmp_path: Path, docker: FakeDocker
) -> None:
    root, other = str(tmp_path / "chip"), str(tmp_path / "other")
    family, other_family = (project_image_name_for_identity(r) for r in (root, other))
    docker.images = {
        f"{family}:latest": _image("8"),
        f"{other_family}:latest": _image("8"),
        f"{family}-wheel:latest": _image("9"),
    }
    docker.containers = {"c" * 64: _container("9", project_label_id(root))}
    image_lifecycle.OwnedImages(root).record({}, (_id("8"), _id("9")))
    image_lifecycle.OwnedImages(other).record({}, (_id("8"),))

    project_resources.purge(root)

    # The shared image is another tag's bytes now; the one a container uses stays recorded.
    assert image_lifecycle.OwnedImages(root).ids == [_id("9")]
    assert _id("8") not in [item.name for item in project_resources.leftovers(root)]
    assert image_lifecycle.OwnedImages(other).ids == [_id("8")]

    docker.containers = {}
    project_resources.purge(root)
    project_resources.purge(other)

    assert dict(docker.images) == {}
    records = tmp_path / "config" / "eda" / "refresh-image-ownership"
    assert not records.exists() or list(records.glob("*.json")) == []


def test_purge_failure_names_progress_and_a_rerun_finishes(
    tmp_path: Path, docker: FakeDocker
) -> None:
    root = str(tmp_path / "chip")
    _purge_host(docker, root, str(tmp_path / "other"))
    docker.answer("volume", "rm", code=1, stderr="volume daemon error")
    with pytest.raises(RuntimeError, match=r"already removed: .*sha256:5+; run the purge again"):
        project_resources.purge(root)
    del docker.replies["volume rm"]
    assert project_resources.purge(root).removed == (
        f"booley-claude-state-{project_name_id(root)}",
        f"booley-t3-state-{project_name_id(root)}",
    )


def test_purge_fails_when_a_recorded_image_removal_is_refused(
    tmp_path: Path, docker: FakeDocker
) -> None:
    root = str(tmp_path / "chip")
    _purge_host(docker, root, str(tmp_path / "other"))
    docker.answer("image", "rm", _id("5"), code=1, stderr="daemon refused")
    with pytest.raises(RuntimeError, match=r"daemon refused.*run the purge again"):
        project_resources.purge(root)
