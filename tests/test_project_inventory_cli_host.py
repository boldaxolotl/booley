"""Cases from ``test_project_inventory_cli.py`` that exercise real OS behavior on a Windows host."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from booley.config.sandbox import project_image_name, project_image_name_for_identity
from booley.projects import inventory as project_inventory
from tests import eda_grant_support
from tests.fake_docker_executable import FakeDocker
from tests.test_project_inventory_cli import (
    _A,
    _C,
    _cli,
    _remember,
    _session_files_remain,
    _write_session_files,
    docker,  # noqa: F401  (fixture)
)


def _grant(root: Path) -> None:
    """A real license-only Project Grant, which needs no installation inspection."""
    eda_grant_support.register_license()
    eda_grant_support.add_grant(root, license_profile="registered")


@pytest.mark.parametrize("grant", [False, True])
def test_purge_accepts_a_forgotten_root_unless_a_grant_holds_it(
    tmp_path: Path,
    docker: FakeDocker,  # noqa: F811 -- shared fixture keeps its required name
    capsys: pytest.CaptureFixture[str],
    grant: bool,
) -> None:
    base = tmp_path.resolve()
    deleted = base / "deleted"
    (deleted / ".git").mkdir(parents=True)
    if grant:
        _grant(deleted)
    shutil.rmtree(deleted)
    own = f"{project_image_name_for_identity(str(deleted))}:latest"
    docker.images[own] = _A
    # The old path now points at another Project; purge must not follow it there.
    other = _remember(base / "other-root")  # a remembered Project with its own images
    docker.images[f"{project_image_name(other)}:latest"] = _C
    deleted.symlink_to(other, target_is_directory=True)
    _write_session_files(str(deleted))

    assert _cli("projects", "forget", "--purge", str(deleted), "--json") == (2 if grant else 0)

    if grant:
        assert "revoke" in capsys.readouterr().err
        assert len(docker.images) == 2 and docker.calls == []
    else:
        assert json.loads(capsys.readouterr().out)["purge"]["removed"] == [own]
    assert f"{project_image_name(other)}:latest" in docker.images
    assert str(other) in [entry.project_root for entry in project_inventory.project_inventory()]
    # A refused purge withdraws nothing; an accepted one clears the stamp.
    assert _session_files_remain(str(deleted)) is grant


@pytest.mark.parametrize("change", ["missing", "uninitialized", "replacement-symlink"])
def test_forget_uses_exact_stored_identity(
    tmp_path: Path,
    docker: FakeDocker,  # noqa: F811 -- shared fixture keeps its required name
    capsys: pytest.CaptureFixture[str],
    change: str,
) -> None:
    project = _remember(tmp_path)
    expected = str(project.resolve())
    if change == "uninitialized":
        shutil.rmtree(project / ".booley")
    else:
        shutil.rmtree(project)
        if change == "replacement-symlink":
            target = tmp_path / "replacement"
            target.mkdir()
            project.symlink_to(target, target_is_directory=True)

    assert _cli("projects", "forget", str(project), "--json") == 0

    payload = json.loads(capsys.readouterr().out)
    assert "keeper" not in payload
    assert payload["forgotten"] == expected
    assert project_inventory.project_inventory() == ()
