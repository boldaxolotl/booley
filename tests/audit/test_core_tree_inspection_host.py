"""Cases from ``test_core_tree_inspection.py`` that exercise real OS behavior on a Windows host."""

from __future__ import annotations

from pathlib import Path

import pytest
from tests.audit.test_core_tree_inspection import (
    _BAD_DEPEND_CORE,
    _NO_HAZARDS,
    _PROVIDER_CORE,
    _rows,
    _tree_report,
    _write_core,
)
from tests.conftest import symlink_or_skip

from booley.audit import core_tree_inspection
from booley.audit.diagnostic_results import DiagnosticDetail, Severity


def _ancestor_links(root: Path, count: int) -> list[str]:
    paths = []
    for index in range(count):
        library = root / f"lib{index:02d}"
        library.mkdir()
        symlink_or_skip(library / "self", "..", target_is_directory=True)
        paths.append(f"lib{index:02d}/self")
    return paths


@pytest.mark.parametrize("count", [1, 3, 5])
def test_recursive_links_group_with_verbose_details(tmp_path, count):
    """One FAIL per resolved ancestor, previewing at most three links; every link is
    a verbose-only detail following that FAIL."""
    paths = _ancestor_links(tmp_path, count)

    report = _tree_report(tmp_path)

    group = next(i for i, f in enumerate(report.findings, 1) if "recursive symlinks" in f.message)
    message = report.findings[group - 1].message
    noun = "link" if count == 1 else "links"
    assert f"{count} {noun}" in message
    assert ", ".join(paths[:3]) in message
    assert ("more" in message) is (count > 3)
    assert report.findings[group - 1].severity is Severity.FAIL
    assert report.findings[group - 1].fix.startswith("add a FUSESOC_IGNORE marker")
    root = tmp_path.resolve()
    assert report.details == tuple(
        DiagnosticDetail(
            group, f"  recursive symlink {path}: directory link resolves to ancestor {root}"
        )
        for path in paths
    )
    assert all(detail.verbose_only for detail in report.details)


def test_symlink_cycles_fail_one_by_one(tmp_path, monkeypatch):
    symlink_or_skip(tmp_path / "cycle-a", "cycle-b")
    symlink_or_skip(tmp_path / "cycle-b", "cycle-a")
    resolve = Path.resolve

    def resolve_like_python_311(self, strict=False):
        # Python 3.11 and 3.12 raise RuntimeError for a symlink loop under strict
        # resolution; 3.13+ raise OSError, which Booley skips as a broken link. The
        # RuntimeError branch is live for users on 3.11, so make every interpreter take it.
        if strict and self.name.startswith("cycle-"):
            raise RuntimeError(f"Symlink loop from {self}")
        return resolve(self, strict=strict)

    monkeypatch.setattr(Path, "resolve", resolve_like_python_311)

    failures = _rows(_tree_report(tmp_path), Severity.FAIL)

    assert sorted(failures) == [
        "FuseSoC recursive symlink cycle-a: symlink chain contains a cycle",
        "FuseSoC recursive symlink cycle-b: symlink chain contains a cycle",
    ]


def test_recursive_group_does_not_hide_selected_provider(tmp_path):
    _write_core(tmp_path, _PROVIDER_CORE)
    _ancestor_links(tmp_path, 5)
    failures = _rows(_tree_report(tmp_path), Severity.FAIL)
    assert sum("remote fetch" in message for message in failures) == 1
    assert sum("5 links" in message for message in failures) == 1


def test_ignored_link_subtree_keeps_the_hazard_pass(tmp_path):
    _ancestor_links(tmp_path, 1)
    (tmp_path / "lib00" / "FUSESOC_IGNORE").write_text("", encoding="utf-8")
    assert _NO_HAZARDS in _rows(_tree_report(tmp_path), Severity.PASS)


def test_real_links_to_different_ancestors_group_by_resolved_target(tmp_path):
    for directory, target in (("a", ".."), ("nested/a", "../.."), ("nested/b", "..")):
        library = tmp_path / directory
        library.mkdir(parents=True)
        link = library / "self"
        # Windows relative symlink targets require native separators.
        symlink_or_skip(link, Path(target), target_is_directory=True)
        assert link.resolve(strict=True) == (library / target).resolve(strict=True)
    failures = _rows(_tree_report(tmp_path), Severity.FAIL)
    assert len(failures) == 2
    assert any(f"2 links resolve to ancestor {tmp_path.resolve()} (" in m for m in failures)
    assert any(
        f"1 link resolves to ancestor {(tmp_path / 'nested').resolve()} (" in m for m in failures
    )


def test_selected_core_behind_a_linked_folder_stays_owned(tmp_path):
    real = tmp_path / ".booley" / "real-cores"
    real.mkdir(parents=True)
    symlink_or_skip(tmp_path / ".booley" / "cores", "real-cores", target_is_directory=True)
    _write_core(real, _BAD_DEPEND_CORE)
    core = tmp_path / ".booley" / "cores" / "design.core"
    rejected = core_tree_inspection.fusesoc_rejected_cores(tmp_path)

    assert core_tree_inspection.owned_core_files(tmp_path, ("sim",)) == {core}
    assert core_tree_inspection.rejected_target_core(tmp_path, "sim", rejected) == core
