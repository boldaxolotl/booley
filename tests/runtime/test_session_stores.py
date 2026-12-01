"""The four per-Project Session stores share one naming, scan, and repair contract."""

from __future__ import annotations

import hashlib
import json
import ntpath
import os
import posixpath
import re
import shlex
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from booley.core import host_shell, private_store
from booley.runtime import issuance_invalidation, session_admission, session_issuance
from booley.runtime.private_store import session_store_repair

if TYPE_CHECKING:
    from booley.core.private_store import ProjectStore

STORES: dict[str, Callable[[], ProjectStore]] = {
    "issuance": session_issuance.stamp_store,
    "admission": session_admission.claim_store,
    "invalidation": issuance_invalidation.journal_store,
}


@pytest.fixture(autouse=True)
def isolated_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))


@pytest.fixture
def project(tmp_path: Path) -> Path:
    path = tmp_path / "Project"
    path.mkdir()
    return path.resolve()


def _scan_through_entry_point(name: str, project: Path) -> Callable[[], object]:
    """Return each store's own read-only scan entry point."""
    entry_points: dict[str, Callable[[], object]] = {
        "issuance": lambda: STORES["issuance"]().scan(),
        "admission": lambda: session_admission.has_pending_claim(project),
        "invalidation": issuance_invalidation.pending_invalidations,
    }
    return entry_points[name]


def _plant(store: ProjectStore, filename: str, document: object) -> Path:
    """Write one private mode-600 file straight into a store directory."""
    store.private.ensure_directory()
    store.private.atomic_write_text(filename, json.dumps(document))
    return store.private.root / filename


def _old_rule_name(project_root: str) -> str:
    """The name earlier releases gave a Project Root: the raw, un-normalised hash."""
    return hashlib.sha256(project_root.encode()).hexdigest() + ".json"


@pytest.mark.parametrize(
    "planted",
    [
        "stray",
        pytest.param(
            "symlink",
            marks=pytest.mark.skipif(
                os.name == "nt", reason="symlink creation needs a privilege on Windows"
            ),
        ),
    ],
)
def test_store_scan_rejects_planted_entry(project: Path, tmp_path: Path, planted: str) -> None:
    outside = tmp_path / "outside.json"
    outside.write_bytes(json.dumps({"project_root": str(project)}).encode())
    for name, factory in STORES.items():
        store = factory()
        if planted == "stray":
            entry = _plant(store, "notes.txt", {"project_root": str(project)})
            match = r"notes\.txt"
        else:
            store.private.ensure_directory()
            entry = store.private.root / store.filename(str(project))
            entry.symlink_to(outside)
            match = "unexpected"

        with pytest.raises(store.private.error_type, match=match) as caught:
            _scan_through_entry_point(name, project)()

        assert str(entry) in str(caught.value)
        entry.unlink()


def test_session_store_repair_command_parses_back_to_the_project_root(tmp_path: Path) -> None:
    root = str(tmp_path / "My Project's root")

    message = session_store_repair(tmp_path / "store.json", root)

    command = re.search(r"`([^`]+)`", message)
    assert command is not None
    if os.name == "nt":  # PowerShell: single-quoted literals, '' for a quote
        words = [
            a.replace("''", "'") or b for a, b in re.findall(r"'((?:[^']|'')*)'|(\S+)", command[1])
        ]
    else:
        words = shlex.split(command[1])
    assert words == ["booley", "init", "--seed", "--project", root]


def test_store_names_project_root_by_platform_case_rule(monkeypatch: pytest.MonkeyPatch) -> None:
    upper, mixed = "C:\\Work\\Project", "c:\\work\\PROJECT"
    # Capture first: on POSIX the patch target is posixpath itself.
    posix_normcase = posixpath.normcase
    monkeypatch.setattr(private_store.os.path, "normcase", ntpath.normcase)
    assert session_issuance.stamp_path_for_identity(upper) == (
        session_issuance.stamp_path_for_identity(mixed)
    )

    monkeypatch.setattr(private_store.os.path, "normcase", posix_normcase)
    assert session_issuance.stamp_path_for_identity(upper) != (
        session_issuance.stamp_path_for_identity(mixed)
    )


def test_old_windows_rule_file_fails_closed_naming_file_and_repair(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(private_store.os.path, "normcase", ntpath.normcase)
    root = str(project)
    reads: list[tuple[str, Callable[[], object]]] = [
        ("issuance", lambda: session_issuance.stamp_store().locate(root)),
        ("invalidation", lambda: issuance_invalidation.has_pending(project)),
        ("invalidation", lambda: issuance_invalidation.journal_store().scan()),
    ]
    for name, read in reads:
        store = STORES[name]()
        old = _plant(store, _old_rule_name(root), {"project_root": root})
        assert old.name != store.filename(root)

        with pytest.raises(store.private.error_type) as caught:
            read()

        message = str(caught.value)
        assert str(old) in message
        assert f"booley init --seed --project {host_shell.quote_arg(root)}" in message
        assert old.exists()


def test_withdrawal_removes_old_windows_rule_stamp(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(private_store.os.path, "normcase", ntpath.normcase)
    root = str(project)
    old = _plant(session_issuance.stamp_store(), _old_rule_name(root), {"project_root": root})

    session_issuance.invalidate_project(root)

    assert not old.exists()
    assert not any(path.exists() for path in session_issuance.stamp_store().paths(root))


def test_read_and_write_round_trip_by_project_root(project: Path) -> None:
    store = issuance_invalidation.journal_store()
    assert store.read(str(project)) is None

    store.write(str(project), json.dumps({"project_root": str(project)}))

    assert store.read(str(project)) == {"project_root": str(project)}
    assert [entry.project_root for entry in store.scan()] == [str(project)]
