"""Cases from ``test_interactive_smoke.py`` that exercise real OS behavior on a Windows host."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from booley.core.booley_dir import BooleyPaths
from tests.conftest import symlink_or_skip
from tests.git_support import repository
from tests.test_interactive_smoke import (
    _clear_ticket_env,  # noqa: F401  autouse fixture
    _sandbox,
    host,  # noqa: F401  (fixture)
    project,  # noqa: F401  (fixture)
)


@pytest.mark.parametrize(
    ("entry", "override", "creates", "owned"),
    [
        (None, None, True, True),
        (None, "<own>", True, True),
        (None, "", True, True),
        (None, None, False, False),
        (None, "relative/project-data", True, False),
        (None, "/external/project-data", True, False),
        ("file", "<own>", True, False),
        ("symlink", "<own>", True, False),
        ("unreadable", "<own>", True, False),
        ("dir", "<own>", True, False),
    ],
)
def test_missing_project_data_is_pending_only_when_full_init_creates_it(
    host,  # noqa: F811 -- shared fixture keeps its required name
    tmp_path,
    monkeypatch,
    entry,
    override,
    creates,
    owned,
):
    project = repository(tmp_path / "project")  # noqa: F811 -- shared fixture keeps its required name
    target = BooleyPaths.for_init(project).checkout_dir
    if override is not None:
        monkeypatch.setenv("BOOLEY_DIR", str(target) if override == "<own>" else override)
    if entry == "file":
        target.write_text("not a directory", encoding="utf-8")
    elif entry == "symlink":
        (tmp_path / "project-data").mkdir()
        symlink_or_skip(target, tmp_path / "project-data", target_is_directory=True)
    elif entry == "dir":
        target.mkdir()
        host.images = {}  # the preview fails: no Sandbox Image to pin
    elif entry == "unreadable":
        real_lstat, real_is_symlink = Path.lstat, Path.is_symlink
        monkeypatch.setattr(
            Path, "lstat", lambda path: _deny(path) if path == target else real_lstat(path)
        )
        # Python before 3.13 lets the denial out of is_symlink; 3.13 and later swallow it.
        monkeypatch.setattr(
            Path, "is_symlink", lambda path: path != target and real_is_symlink(path)
        )

    result = _sandbox(
        project,
        check_only=True,
        nangate_pdk_root=tmp_path / "pdk",
        init_will_create_booley_dir=creates,
    )

    pending = (result.status, result.detail) == ("warn", "Booley Directory would be created first")
    assert pending is owned
    assert entry != "dir" or result.status == "err"


def _deny(_path: Path) -> os.stat_result:
    raise PermissionError("denied")
