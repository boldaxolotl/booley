"""Cases from ``test_coverage_waivers.py`` that exercise real OS behavior on a Windows host."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from booley.flows.sim.coverage_waivers import (
    CoverageWaiverConfig,
    CoverageWaiverValidationError,
    discover_approved_waiver_inputs,
    load_approved_waiver_set,
)
from tests.conftest import symlink_or_skip
from tests.flows.sim.test_coverage_waivers import _CONFIG, _refusal, _roots


@pytest.mark.parametrize("link_scope", ["outside", "in_tree", "intermediate_in_tree"])
def test_configured_directory_symlink_is_rejected_without_following_it(
    tmp_path: Path, link_scope: str
) -> None:
    roots = _roots(tmp_path)
    config = _CONFIG
    if link_scope == "outside":
        target = tmp_path / "outside"
        target.mkdir()
        symlink_or_skip(
            roots.project_data_repository / "coverage-waivers", target, target_is_directory=True
        )
    elif link_scope == "in_tree":
        target = roots.project_data_repository / "real-waivers"
        target.mkdir()
        symlink_or_skip(
            roots.project_data_repository / "coverage-waivers", target, target_is_directory=True
        )
    else:
        target = roots.project_data_repository / "real-nested"
        (target / "waivers").mkdir(parents=True)
        symlink_or_skip(roots.project_data_repository / "nested", target, target_is_directory=True)
        config = CoverageWaiverConfig("project_data_repository", "nested/waivers")

    with pytest.raises(CoverageWaiverValidationError) as raised:
        load_approved_waiver_set(config, roots, known_targets=())

    assert [(item.code, item.pointer) for item in raised.value.findings] == [
        ("COV_WAIVER_DIRECTORY_SYMLINK", "/directory")
    ]


@pytest.mark.parametrize(
    ("link_kind", "expected_code"),
    [("directory", "COV_WAIVER_DIRECTORY_SYMLINK"), ("file", "COV_WAIVER_FILE_SYMLINK")],
)
@pytest.mark.parametrize("target_scope", ["outside", "in_tree"])
def test_nested_symlinks_are_rejected_without_loading_targets(
    tmp_path: Path, link_kind: str, expected_code: str, target_scope: str
) -> None:
    roots = _roots(tmp_path)
    waiver_directory = roots.project_data_repository / "coverage-waivers"
    waiver_directory.mkdir()
    target = (
        tmp_path / "outside"
        if target_scope == "outside"
        else roots.project_data_repository / "in-tree-target"
    )
    if link_kind == "directory":
        target.mkdir()
        symlink_or_skip(waiver_directory / "rtl", target, target_is_directory=True)
    else:
        target.write_text('schema = "booley.coverage-waivers/v2"\n', encoding="utf-8")
        (waiver_directory / "rtl").mkdir()
        symlink_or_skip(waiver_directory / "rtl" / "counter.sv.toml", target)

    findings = _refusal(roots, ())

    assert [item.code for item in findings] == [expected_code]


@pytest.mark.skipif(sys.platform != "win32", reason="NTFS junctions are Windows-only")
def test_windows_junction_is_rejected_without_following(tmp_path: Path) -> None:
    assert sys.platform == "win32"
    import _winapi

    roots = _roots(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    junction = roots.project_data_repository / "coverage-waivers"
    _winapi.CreateJunction(str(outside), str(junction))
    try:
        assert [(item.code, item.pointer) for item in _refusal(roots, ())] == [
            ("COV_WAIVER_DIRECTORY_SYMLINK", "/directory")
        ]
    finally:
        junction.rmdir()


def test_discovery_returns_lexical_missing_and_symlinked_directories(tmp_path: Path) -> None:
    roots = _roots(tmp_path)
    expected = (roots.project_data_repository / "coverage-waivers",)

    assert discover_approved_waiver_inputs(_CONFIG, roots) == expected

    outside = tmp_path / "outside-waivers"
    outside.mkdir()
    symlink_or_skip(expected[0], outside)
    assert discover_approved_waiver_inputs(_CONFIG, roots) == expected
