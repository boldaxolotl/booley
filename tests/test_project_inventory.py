"""Host-owned remembered Project path inventory contracts."""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import pytest

from booley.projects import inventory as project_inventory
from tests import eda_grant_support
from tests.conftest import symlink_or_skip
from tests.reparse_point_support import mark_reparse_points


def _project(root: Path, *, booley: bool = True) -> Path:
    (root / ".git").mkdir(parents=True)
    if booley:
        (root / ".booley").mkdir()
    return root


def _grant(root: Path) -> None:
    """A real license-only Project Grant: it needs no installation inspection."""
    eda_grant_support.register_license()
    eda_grant_support.add_grant(root, license_profile="registered")


_REGISTERED = project_inventory.ProjectGrantSummary("vivado", None, "registered")


@pytest.mark.parametrize(
    "case",
    [
        "present",
        "deleted",
        "grant-only",
        "old-layout",
        "old-layout-with-grant",
        "project-dir-layout",
    ],
)
def test_inventory_joins_status_memory_and_grants(tmp_path: Path, case: str) -> None:
    project = _project(tmp_path / "my project", booley=case != "grant-only")
    if case != "grant-only":
        assert project_inventory.remember_project(project) == project.resolve()
    has_grant = case in {"deleted", "grant-only", "old-layout-with-grant"}
    if has_grant:
        _grant(project)
    if case == "deleted":
        shutil.rmtree(project)
    elif case in {"old-layout", "old-layout-with-grant"}:
        (project / ".booley" / "booley.toml").write_bytes(b"[project]\n")
    elif case == "project-dir-layout":
        (project / "booley.toml").write_bytes(b'[project]\ndir = "state"\n')

    entries = project_inventory.project_inventory()
    root = str(project.resolve())
    remedy: str | None = None
    if case in {"old-layout", "project-dir-layout"}:
        remedy = (
            f"run `booley -C '{root}' host doctor` for migration steps, "
            f"or `booley projects forget '{root}'`"
        )
    elif case == "old-layout-with-grant":
        remedy = f"run `booley -C '{root}' host doctor` for migration steps"
    status = {
        "present": project_inventory.ProjectStatus.PRESENT,
        "deleted": project_inventory.ProjectStatus.MISSING,
        "grant-only": project_inventory.ProjectStatus.UNINITIALIZED,
        "old-layout": project_inventory.ProjectStatus.MIGRATION_NEEDED,
        "old-layout-with-grant": project_inventory.ProjectStatus.MIGRATION_NEEDED,
        "project-dir-layout": project_inventory.ProjectStatus.MIGRATION_NEEDED,
    }[case]

    assert entries == (
        project_inventory.ProjectInventoryEntry(
            project_root=root,
            status=status,
            remembered=case != "grant-only",
            grants=(_REGISTERED,) if has_grant else (),
            remedy=remedy,
        ),
    )


def test_discovery_remembers_projects_and_prunes_their_subtrees(tmp_path: Path) -> None:
    search_root = tmp_path / "workplace"
    project = _project(search_root / "project")
    _project(project / "tests" / "fixture")
    second = _project(search_root / "second")

    assert project_inventory.discover_projects((search_root,)) == (
        project.resolve(),
        second.resolve(),
    )

    assert [entry.project_root for entry in project_inventory.project_inventory()] == [
        str(project.resolve()),
        str(second.resolve()),
    ]


def test_discovery_accepts_checkout_beside_booley_project_and_skips_unsupported_layout(
    tmp_path: Path,
) -> None:
    search_root = tmp_path / "workplace"
    clean = _project(search_root / "clean")
    beside = _project(search_root / "beside")
    (beside / ".booley_project").mkdir()
    unsupported = _project(search_root / "unsupported")
    (unsupported / "booley.toml").write_bytes(b'[project]\ndir = "state"\n')

    assert project_inventory.discover_projects((search_root,)) == (
        beside.resolve(),
        clean.resolve(),
    )


def test_discovery_skips_simulated_windows_junctions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    search_root = tmp_path / "workplace"
    inside = _project(search_root / "inside")
    junction_dir = _project(search_root / "junction_dir")
    onedrive_dir = search_root / "onedrive"
    cloud_project = _project(onedrive_dir / "cloud")
    mark_reparse_points(monkeypatch, [junction_dir], reparse_tag=0xA0000003)
    mark_reparse_points(monkeypatch, [onedrive_dir], reparse_tag=0x9000001A)

    assert project_inventory.discover_projects((search_root,)) == (
        inside.resolve(),
        cloud_project.resolve(),
    )


def test_discovery_skips_symlinks(tmp_path: Path) -> None:
    search_root = tmp_path / "workplace"
    inside = _project(search_root / "inside")
    outside = _project(tmp_path / "outside")
    symlink_or_skip(search_root / "outside_link", outside, target_is_directory=True)
    symlink_or_skip(search_root / "inside_alias", inside, target_is_directory=True)

    assert project_inventory.discover_projects((search_root,)) == (inside.resolve(),)


@pytest.mark.parametrize("case", ["remember", "descend"])
def test_discovery_enforces_resolved_containment_before_descending_or_remembering(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    search_root = tmp_path / "workplace"
    search_root.mkdir()
    outside = _project(tmp_path / "outside") if case == "remember" else tmp_path / "outside_holder"
    if case == "descend":
        _project(outside / "nested")
        candidate = search_root / "holder"
        _project(candidate / "nested")
    else:
        candidate = _project(search_root / "escaped")

    real_resolve = Path.resolve
    escaped_target = outside.resolve()
    candidate_key = os.path.normcase(str(candidate.absolute()))

    def fake_resolve(self: Path, strict: bool = False) -> Path:
        if os.path.normcase(str(self.absolute())) == candidate_key:
            return escaped_target
        return real_resolve(self, strict=strict)

    monkeypatch.setattr(Path, "resolve", fake_resolve)

    assert project_inventory.discover_projects((search_root,)) == ()


@pytest.mark.parametrize(
    "document",
    [
        [],
        {"schema": 1},
        {"schema": 2, "projects": []},
        {"schema": 1, "projects": "not-a-list"},
        {"schema": 1, "projects": [12]},
        {"schema": 1, "projects": ["relative/project"]},
        {"schema": 1, "projects": ["/project", "/project"]},
    ],
)
def test_inventory_rejects_invalid_boundary_documents(tmp_path: Path, document: object) -> None:
    project_inventory.remember_project(_project(tmp_path / "project"))
    project_inventory.state_path().write_text(json.dumps(document), encoding="utf-8")

    with pytest.raises(project_inventory.ProjectInventoryError, match="unreadable"):
        project_inventory.project_inventory()


def test_purge_uses_the_stored_spelling_of_a_case_folded_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On a case-folding OS a case variant names the stored root, so the Grant guard sees it."""
    project = _project(tmp_path / "Project")
    project_inventory.remember_project(project)
    stored = str(project.resolve())
    variant = Path(stored.swapcase())
    monkeypatch.setattr(os.path, "normcase", str.lower)  # the Windows folding rule
    observed: list[str] = []

    forgotten = project_inventory.forget_project(
        variant, before_forget=lambda root: observed.append(str(root)), allow_forgotten=True
    )

    assert str(forgotten) == stored and observed == [stored]
    assert project_inventory.project_inventory() == ()

    project_inventory.remember_project(project)
    _grant(project)
    with pytest.raises(project_inventory.ProjectInventoryError, match="live Project Grant"):
        project_inventory.forget_project(variant, allow_forgotten=True)
    assert project_inventory.project_inventory()[0].remembered


@pytest.mark.parametrize("folder", ["present", "deleted"])
def test_live_grant_refusal_names_the_revoke_command(tmp_path: Path, folder: str) -> None:
    project = _project(tmp_path / "My Project")
    project_inventory.remember_project(project)
    stored = str(project.resolve())
    _grant(project)
    if folder == "deleted":
        shutil.rmtree(project)

    with pytest.raises(project_inventory.ProjectInventoryError) as caught:
        project_inventory.forget_project(project)

    assert str(caught.value) == (
        f"cannot forget {stored}: revoke its live Project Grant first with "
        f"`booley eda grant revoke --kind vivado '{stored}'`"
    )
    assert project_inventory.project_inventory()[0].remembered


def test_unremembered_root_refusal_names_both_fixes(tmp_path: Path) -> None:
    path = tmp_path / "never"

    with pytest.raises(project_inventory.ProjectInventoryError) as caught:
        project_inventory.forget_project(path)

    assert str(caught.value) == (
        f"Project Root is not remembered: {path}; copy the exact path from `booley projects`, "
        "or for a deleted folder pass the exact absolute root to "
        "`booley projects forget --purge`"
    )
