"""Per-Project Docker leftovers, observed through a fake Docker CLI."""

from __future__ import annotations

import contextlib
import hashlib
import json
from pathlib import Path

import pytest
from tests.fake_docker_executable import FakeDocker, install_fake_docker

from booley.config.sandbox import project_image_name_for_identity
from booley.core.project_identity import project_label_id, project_name_id
from booley.core.user_paths import config_dir
from booley.projects.image_keepers import Leftover
from booley.runtime.session import project_resources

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


def _plant_legacy_ownership(identity: str) -> Path:
    eda_dir = config_dir() / "eda"
    legacy_dir = eda_dir / "refresh-image-ownership"
    legacy_dir.mkdir(parents=True, exist_ok=True)
    eda_dir.chmod(0o700)
    legacy_dir.chmod(0o700)
    record = legacy_dir / f"{hashlib.sha256(identity.encode()).hexdigest()}.json"
    record.write_text("{corrupt-pre-0.6.0-ownership", encoding="utf-8", newline="\n")
    return record


@pytest.mark.parametrize("df_fails", [False, True])
def test_leftovers_lists_only_this_projects_resources(
    tmp_path: Path, docker: FakeDocker, df_fails: bool
) -> None:
    root, other = str(tmp_path / "chip"), str(tmp_path / "other")
    family = project_image_name_for_identity(root)
    docker.images = {
        f"{family}:latest": _image("1", "5.1GB"),
        "booley-sandbox:latest": _image("1", "5.1GB"),
        f"{project_image_name_for_identity(other)}-shared:latest": _image("1", "5.1GB"),
        f"{family}-wheel:latest": _image("2", "1.2GB"),
        "mirror/wheel:copy": _image("2", "1.2GB"),
        f"{project_image_name_for_identity(other)}:latest": _image("3", "5GB"),
        "ubuntu:24.04": _image("4", "80MB"),
        _id("5"): _image("5", "4.9GB"),
        _id("6"): _image("6", "4.8GB"),
        f"{family}:<none>": _image("7", "4.7GB"),
    }
    legacy = _plant_legacy_ownership(root)
    used = f"booley-codex-state-{project_name_id(root)}"
    idle = f"booley-claude-state-{project_name_id(root)}-subscription"
    other_volume = f"booley-codex-state-{project_name_id(other)}"
    docker.volumes = {used: {}, idle: {}, other_volume: {}}
    docker.containers = {
        "c" * 64: _container("1", project_label_id(root), used),
        "d" * 64: _container("3", project_label_id(other)),
        "e" * 64: _container("2", project_label_id(other)),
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
        Leftover("image", _id("1"), "in-use", "5.1GB", (f"{family}:latest",)),
        Leftover("image", _id("2"), "shared", "1.2GB", (f"{family}-wheel:latest",)),
        Leftover("volume", idle, "unused"),
        Leftover("volume", used, "in-use", None if df_fails else "300MB"),
        Leftover("container", "c" * 64, "labelled"),
        Leftover("network", "chip-flexnet", "labelled"),
    )
    assert legacy.read_text(encoding="utf-8") == "{corrupt-pre-0.6.0-ownership"
    assert not hasattr(project_resources, "record_superseded_images")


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
        f"{family}-wheel:latest": _image("3", layers=3),
        "mirror/wheel:copy": _image("3", layers=3),
        f"{family}-layout-x:latest": _image("4", layers=13),
        _id("5"): _image("5"),
        f"{family}:<none>": _image("6"),
        f"{project_image_name_for_identity(other)}:latest": _image("7"),
    }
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
    legacy = _plant_legacy_ownership(root)

    result = project_resources.purge(root)

    # Children before parents; the in-use layout image, dangling images, and its volume stay.
    assert result.removed == (
        f"{family}:latest",
        f"{family}-standard-substrate:latest",
        f"{family}-wheel:latest",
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
        _id("5"),
        f"{family}:<none>",
        f"{project_image_name_for_identity(other)}:latest",
    }
    # The mirrored wheel bytes are no longer the Project's once its own tag is gone.
    assert [(item.name, item.reason) for item in project_resources.leftovers(root)] == [
        (_id("4"), "in-use"),
        (f"booley-codex-state-{project_name_id(root)}", "in-use"),
        ("c" * 64, "labelled"),
    ]
    assert legacy.read_text(encoding="utf-8") == "{corrupt-pre-0.6.0-ownership"


def test_purge_keeps_shared_image_bytes_tagged_by_another_project(
    tmp_path: Path, docker: FakeDocker
) -> None:
    root, other = str(tmp_path / "chip"), str(tmp_path / "other")
    family, other_family = (project_image_name_for_identity(r) for r in (root, other))
    docker.images = {
        f"{family}:latest": _image("8"),
        f"{other_family}:latest": _image("8"),
        "booley-sandbox:latest": _image("8"),
        f"{family}-wheel:latest": _image("9"),
        "booley-sandbox:wheel": _image("9"),
        f"{family}-sole:latest": _image("a"),
    }
    docker.containers = {
        "c" * 64: _container("9", project_label_id(root)),
        "d" * 64: _container("8", project_label_id(other)),
        "e" * 64: _container("a", project_label_id(other)),
    }

    result = project_resources.purge(root)

    assert result.removed == (f"{family}:latest",)
    assert result.kept == (f"{_id('8')}: bytes kept (another image or tag still needs them)",)
    assert f"{family}:latest" not in docker.images
    assert {"booley-sandbox:latest", f"{other_family}:latest"} <= set(docker.images)
    assert "d" * 64 in docker.containers
    assert project_resources.leftovers(root) == (
        Leftover("image", _id("9"), "in-use", "1GB", (f"{family}-wheel:latest",)),
        Leftover("image", _id("a"), "in-use", "1GB", (f"{family}-sole:latest",)),
        Leftover("container", "c" * 64, "labelled"),
    )

    docker.containers = {}
    project_resources.purge(root)
    project_resources.purge(other)

    assert set(docker.images) == {"booley-sandbox:latest", "booley-sandbox:wheel"}


def test_purge_failure_names_progress_and_a_rerun_finishes(
    tmp_path: Path, docker: FakeDocker
) -> None:
    root = str(tmp_path / "chip")
    family = project_image_name_for_identity(root)
    _purge_host(docker, root, str(tmp_path / "other"))
    docker.answer("volume", "rm", code=1, stderr="volume daemon error")
    with pytest.raises(
        RuntimeError, match=rf"already removed: .*{family}:latest.*; run the purge again"
    ):
        project_resources.purge(root)
    del docker.replies["volume rm"]
    assert project_resources.purge(root).removed == (
        f"booley-claude-state-{project_name_id(root)}",
        f"booley-t3-state-{project_name_id(root)}",
    )


def test_purge_fails_when_a_managed_tag_removal_is_refused(
    tmp_path: Path, docker: FakeDocker
) -> None:
    root = str(tmp_path / "chip")
    family = project_image_name_for_identity(root)
    _purge_host(docker, root, str(tmp_path / "other"))
    docker.answer("image", "rm", "--no-prune", f"{family}:latest", code=1, stderr="daemon refused")
    with pytest.raises(RuntimeError, match=r"daemon refused.*run the purge again"):
        project_resources.purge(root)
