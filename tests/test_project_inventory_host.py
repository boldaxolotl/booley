"""Cases from ``test_project_inventory.py`` that exercise real OS behavior on a Windows host."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from booley.core import private_store
from booley.projects import inventory as project_inventory
from tests.test_project_inventory import _project


def test_inventory_rejects_a_symlinked_state_file(tmp_path: Path) -> None:
    project_inventory.remember_project(_project(tmp_path / "project"))
    redirected = tmp_path / "redirected.json"
    redirected.write_text(json.dumps({"schema": 1, "projects": []}), encoding="utf-8")
    project_inventory.state_path().unlink()
    project_inventory.state_path().symlink_to(redirected)

    with pytest.raises(project_inventory.ProjectInventoryError, match="must not be a symlink"):
        project_inventory.project_inventory()


def test_inventory_lock_contention_has_a_bounded_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = _project(tmp_path / "project")
    times = iter((0.0, 11.0))  # the deadline check comes before any sleep
    with project_inventory.locked_protected_roots():
        monkeypatch.setattr(private_store, "monotonic", lambda: next(times))

        with pytest.raises(project_inventory.ProjectInventoryError, match="busy"):
            project_inventory.remember_project(project)


def test_inventory_rejects_a_symlinked_config_directory(tmp_path: Path) -> None:
    config = project_inventory.state_path().parent
    config.parent.mkdir(mode=0o700)
    redirected = tmp_path / "redirected"
    redirected.mkdir(mode=0o700)
    config.symlink_to(redirected, target_is_directory=True)

    with pytest.raises(project_inventory.ProjectInventoryError, match="must not be a symlink"):
        project_inventory.remember_project(_project(tmp_path / "project"))

    assert not (redirected / "projects.json").exists()
