from __future__ import annotations

import os
import stat
import sys
from dataclasses import replace
from fractions import Fraction
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from typing import Literal, cast

import pytest

from booley.core import waiver_files as coverage_waiver_files
from booley.flows.sim.coverage_json import content_digest
from booley.flows.sim.coverage_policy import (
    CoverageCriterion,
    evaluate_coverage_record,
    evaluation_json,
    strict_reevaluation,
)
from booley.flows.sim.coverage_record import CoverageFinding, CoverageRecord, DurableTargetIdentity
from booley.flows.sim.coverage_waiver_entries import point_id_lines, source_lines_sha256
from booley.flows.sim.coverage_waivers import (
    CoverageRepositoryRoots,
    CoverageWaiverConfig,
    CoverageWaiverValidationError,
    discover_approved_waiver_inputs,
    load_approved_waiver_set,
)
from tests.conftest import symlink_or_skip
from tests.flows.sim.test_coverage_policy import _TARGET
from tests.flows.sim.test_coverage_policy import _coverage_record as _policy_record
from tests.flows.sim.test_coverage_policy import _criterion as _policy_criterion
from tests.flows.sim.test_coverage_record import _POINT_ID
from tests.flows.sim.test_coverage_record import _TESTBENCH_POINT_ID as _SECOND_SOURCE_POINT_ID

_CONFIG = CoverageWaiverConfig("project_data_repository", "coverage-waivers")
_RTL_BYTES = b"module counter;\n" * 9 + b"  logic a;\nendmodule\n"
_SECOND_RTL_BYTES = b"module counter_tb;\n" * 19 + b"  logic b;\nendmodule\n"


def _load(roots: CoverageRepositoryRoots, known: tuple[DurableTargetIdentity, ...] = (_TARGET,)):
    return load_approved_waiver_set(_CONFIG, roots, known_targets=known)


def _refusal(
    roots: CoverageRepositoryRoots, known: tuple[DurableTargetIdentity, ...] = (_TARGET,)
) -> list[CoverageFinding]:
    with pytest.raises(CoverageWaiverValidationError) as raised:
        _load(roots, known)
    return list(raised.value.findings)


def _roots(tmp_path: Path) -> CoverageRepositoryRoots:
    rtl = tmp_path / "rtl-repository"
    project_data = tmp_path / "project-data-repository"
    rtl.mkdir(parents=True)
    project_data.mkdir(parents=True)
    return CoverageRepositoryRoots(rtl_repository=rtl, project_data_repository=project_data)


def _write_valid_waiver(roots: CoverageRepositoryRoots) -> Path:
    source = roots.rtl_repository / "rtl" / "counter.sv"
    source.parent.mkdir(exist_ok=True)
    source.write_bytes(_RTL_BYTES)
    lines = point_id_lines(_POINT_ID)
    assert lines is not None
    digest = source_lines_sha256(_RTL_BYTES, lines[1], lines[2])
    assert digest is not None
    waiver_file = roots.project_data_repository / "coverage-waivers" / "rtl" / "counter.sv.toml"
    waiver_file.parent.mkdir(parents=True, exist_ok=True)
    waiver_file.write_text(
        f'''schema = "booley.coverage-waivers/v2"

[[waiver]]
target = "{_TARGET}"
point_id = "{_POINT_ID}"
reason = "excluded"
justification = "Reserved behavior is intentionally excluded."
source_lines_sha256 = "{digest}"
''',
        encoding="utf-8",
    )
    return waiver_file


def _write_second_waiver(roots: CoverageRepositoryRoots) -> Path:
    source = roots.rtl_repository / "tb" / "counter_tb.sv"
    source.parent.mkdir(exist_ok=True)
    source.write_bytes(_SECOND_RTL_BYTES)
    lines = point_id_lines(_SECOND_SOURCE_POINT_ID)
    assert lines is not None
    digest = source_lines_sha256(_SECOND_RTL_BYTES, lines[1], lines[2])
    assert digest is not None
    waiver_file = roots.project_data_repository / "coverage-waivers" / "tb" / "counter_tb.sv.toml"
    waiver_file.parent.mkdir(parents=True, exist_ok=True)
    waiver_file.write_text(
        f'''schema = "booley.coverage-waivers/v2"

[[waiver]]
target = "{_TARGET}"
point_id = "{_SECOND_SOURCE_POINT_ID}"
reason = "excluded"
justification = "Reviewed second source."
source_lines_sha256 = "{digest}"
''',
        encoding="utf-8",
    )
    return waiver_file


def _coverage_record() -> CoverageRecord:
    record = _policy_record()
    covered, uncovered = record.points
    return replace(
        record,
        points=(replace(uncovered, id=_POINT_ID), covered),
        source_closure=MappingProxyType(
            {
                "rtl": (
                    MappingProxyType(
                        {"path": "rtl/counter.sv", "sha256": content_digest(_RTL_BYTES)}
                    ),
                )
            }
        ),
    )


def _criterion() -> CoverageCriterion:
    return _policy_criterion(Fraction(100))


def test_omitted_configuration_returns_explicit_immutable_empty_set(tmp_path: Path) -> None:
    roots = CoverageRepositoryRoots(
        rtl_repository=tmp_path / "missing-rtl",
        project_data_repository=tmp_path / "missing-project-data",
    )

    approved = load_approved_waiver_set(None, roots, known_targets=())

    assert approved.configuration == {"enabled": False}
    assert isinstance(approved.configuration, MappingProxyType)
    assert (
        approved.digest
        == "sha256:ae024874fd9c68b49bff42973ac809b623666de39afb78cb51d6a01e901ca5f3"
    )
    assert approved.entries == ()


def test_invalid_anchor_and_unsafe_directory_are_aggregated_before_access(tmp_path: Path) -> None:
    roots = CoverageRepositoryRoots(
        rtl_repository=tmp_path / "missing-rtl",
        project_data_repository=tmp_path / "missing-project-data",
    )
    config = CoverageWaiverConfig(
        anchor=cast(Literal["rtl_repository", "project_data_repository"], "elsewhere"),
        directory="../coverage-waivers",
    )

    with pytest.raises(CoverageWaiverValidationError) as raised:
        load_approved_waiver_set(config, roots, known_targets=())

    assert [(item.code, item.pointer) for item in raised.value.findings] == [
        ("COV_WAIVER_ANCHOR_INVALID", "/anchor"),
        ("COV_WAIVER_DIRECTORY_UNSAFE", "/directory"),
    ]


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


def test_only_an_absent_configured_directory_loads_as_an_empty_set(tmp_path: Path) -> None:
    roots = _roots(tmp_path)
    directory = roots.project_data_repository / "coverage-waivers"

    absent = _load(roots)
    directory.mkdir()
    empty = _load(roots)
    directory.rmdir()
    directory.write_bytes(b"")
    not_a_directory = _refusal(roots)

    assert (absent.entries, absent.digest) == ((), empty.digest)
    assert [(item.severity, item.code) for item in absent.advisories] == [
        ("info", "COV_WAIVER_DIRECTORY_ABSENT")
    ]
    assert empty.advisories == ()
    assert [item.code for item in not_a_directory] == ["COV_WAIVER_DIRECTORY_INVALID"]


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits")
def test_unreadable_configured_directory_is_rejected(tmp_path: Path) -> None:
    roots = _roots(tmp_path)
    directory = roots.project_data_repository / "coverage-waivers"
    directory.mkdir()
    directory.chmod(0)
    try:
        findings = _refusal(roots)
    finally:
        directory.chmod(0o700)

    assert [item.code for item in findings] == ["COV_WAIVER_DIRECTORY_UNREADABLE"]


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


def test_waiver_loading_uses_path_based_validation_without_descriptor_chains(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    roots = _roots(tmp_path)
    _write_valid_waiver(roots)

    def forbid_os_open(*_args: object, **_kwargs: object) -> int:
        raise AssertionError("descriptor-chain os.open must not be used")

    monkeypatch.setattr(os, "open", forbid_os_open)

    loaded = _load(roots)

    assert [item.point_id for item in loaded.entries] == [_POINT_ID]


@pytest.mark.parametrize(
    "target_kind", ["root", "configured_dir", "nested_dir", "waiver_file", "rtl_file"]
)
def test_reparse_point_components_are_rejected_without_following(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target_kind: str
) -> None:
    roots = _roots(tmp_path)
    waiver_file = _write_valid_waiver(roots)
    targets = {
        "root": roots.project_data_repository,
        "configured_dir": roots.project_data_repository / "coverage-waivers",
        "nested_dir": roots.project_data_repository / "coverage-waivers" / "rtl",
        "waiver_file": waiver_file,
        "rtl_file": roots.rtl_repository / "rtl" / "counter.sv",
    }
    target = targets[target_kind]
    matched_paths = {target, target.resolve()}
    reparse_attr = int(getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))
    real_lstat = Path.lstat

    def fake_lstat(self: Path) -> os.stat_result:
        info = real_lstat(self)
        if self in matched_paths:
            return cast(
                os.stat_result,
                SimpleNamespace(st_mode=info.st_mode, st_file_attributes=reparse_attr),
            )
        return info

    monkeypatch.setattr(Path, "lstat", fake_lstat)

    if target_kind == "rtl_file":
        with (
            coverage_waiver_files.SecureTree(roots.rtl_repository) as tree,
            pytest.raises(coverage_waiver_files.SecurePathError) as raised,
        ):
            tree.read_file("rtl/counter.sv")
        assert (raised.value.relative_path, raised.value.kind, raised.value.entry_kind) == (
            "rtl/counter.sv",
            "symlink",
            "file",
        )
        return

    expected = {
        "root": [("COV_WAIVER_DIRECTORY_SYMLINK", "/directory")],
        "configured_dir": [("COV_WAIVER_DIRECTORY_SYMLINK", "/directory")],
        "nested_dir": [("COV_WAIVER_DIRECTORY_SYMLINK", "/files/rtl")],
        "waiver_file": [("COV_WAIVER_FILE_SYMLINK", "/files/rtl/counter.sv.toml")],
    }[target_kind]
    assert [(item.code, item.pointer) for item in _refusal(roots)] == expected


@pytest.mark.parametrize(
    "relative",
    [
        pytest.param(".", id="dot"),
        pytest.param("../escape", id="parent-dotdot"),
        pytest.param("rtl/../../escape", id="nested-dotdot"),
        pytest.param("/etc/passwd", id="absolute"),
        pytest.param("..\\escape", id="backslash-escape"),
        pytest.param("C:escape", id="windows-drive"),
        pytest.param("rtl/C:escape", id="nested-windows-drive"),
        pytest.param("rtl/D:..", id="nested-drive-dotdot"),
        pytest.param("rtl/\x00bad", id="nul-byte"),
    ],
)
def test_escaping_paths_are_rejected_as_invalid(tmp_path: Path, relative: str) -> None:
    roots = _roots(tmp_path)
    (roots.rtl_repository / "rtl").mkdir()
    with coverage_waiver_files.SecureTree(roots.rtl_repository) as tree:
        with pytest.raises(coverage_waiver_files.SecurePathError) as scan_raised:
            tree.scan_files(relative)
        with pytest.raises(coverage_waiver_files.SecurePathError) as read_raised:
            tree.read_file(relative)

    assert (scan_raised.value.kind, scan_raised.value.entry_kind) == ("invalid", "directory")
    assert (read_raised.value.kind, read_raised.value.entry_kind) == ("invalid", "file")


def test_non_regular_files_and_invalid_roots_are_rejected(tmp_path: Path) -> None:
    roots = _roots(tmp_path)
    file_root = tmp_path / "file-root"
    file_root.write_bytes(b"")
    with (
        pytest.raises(coverage_waiver_files.SecurePathError) as file_root_err,
        coverage_waiver_files.SecureTree(file_root),
    ):
        pass
    assert (file_root_err.value.relative_path, file_root_err.value.kind) == (".", "invalid")

    with (
        pytest.raises(coverage_waiver_files.SecurePathError) as missing_root_err,
        coverage_waiver_files.SecureTree(tmp_path / "missing-root"),
    ):
        pass
    assert (missing_root_err.value.relative_path, missing_root_err.value.kind) == (".", "missing")

    (roots.rtl_repository / "rtl").mkdir()
    with (
        coverage_waiver_files.SecureTree(roots.rtl_repository) as tree,
        pytest.raises(coverage_waiver_files.SecurePathError) as dir_read_err,
    ):
        tree.read_file("rtl")
    assert (dir_read_err.value.relative_path, dir_read_err.value.kind) == ("rtl", "invalid")


@pytest.mark.skipif(
    sys.platform == "win32" or (hasattr(os, "geteuid") and os.geteuid() == 0),
    reason="POSIX non-root chmod(0) enforcement",
)
def test_unreadable_rtl_file_is_rejected(tmp_path: Path) -> None:
    roots = _roots(tmp_path)
    locked = roots.rtl_repository / "rtl" / "locked.sv"
    locked.parent.mkdir()
    locked.write_bytes(b"module locked; endmodule\n")
    locked.chmod(0)
    try:
        with (
            coverage_waiver_files.SecureTree(roots.rtl_repository) as tree,
            pytest.raises(coverage_waiver_files.SecurePathError) as locked_err,
        ):
            tree.read_file("rtl/locked.sv")
    finally:
        locked.chmod(0o600)
    assert (locked_err.value.relative_path, locked_err.value.kind) == (
        "rtl/locked.sv",
        "unreadable",
    )


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="FIFOs require POSIX os.mkfifo")
def test_fifo_entries_are_rejected_without_blocking(tmp_path: Path) -> None:
    roots = _roots(tmp_path)
    (roots.rtl_repository / "rtl").mkdir()
    waiver_dir = roots.project_data_repository / "coverage-waivers" / "rtl"
    waiver_dir.mkdir(parents=True)
    os.mkfifo(waiver_dir / "pipe.sv.toml")
    os.mkfifo(roots.rtl_repository / "rtl" / "pipe.sv")
    assert [(item.code, item.pointer) for item in _refusal(roots)] == [
        ("COV_WAIVER_FILE_INVALID", "/files/rtl/pipe.sv.toml")
    ]
    with (
        coverage_waiver_files.SecureTree(roots.rtl_repository) as tree,
        pytest.raises(coverage_waiver_files.SecurePathError) as fifo_err,
    ):
        tree.read_file("rtl/pipe.sv")
    assert (fifo_err.value.relative_path, fifo_err.value.kind) == ("rtl/pipe.sv", "invalid")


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


@pytest.mark.parametrize("already_waived", [False, True])
def test_strict_reevaluation(tmp_path: Path, already_waived: bool) -> None:
    roots = _roots(tmp_path)
    (roots.project_data_repository / "coverage-waivers").mkdir()
    empty = _load(roots)
    _write_valid_waiver(roots)
    approved = _load(roots)
    persisted = evaluate_coverage_record(
        _coverage_record(), _criterion(), approved if already_waived else empty
    )
    assert persisted.evaluation["status"] == ("pass" if already_waived else "fail")
    evaluated = strict_reevaluation(persisted, approved, criterion=_criterion())
    assert evaluated.evaluation["status"] == "pass"
    assert evaluated.evaluation["approved_waiver_set_digest"] == approved.digest
    assert evaluated.evaluation["diagnostics"] == ()
    assert evaluation_json(evaluated)["status"] == "pass"


def test_digest_is_stable_for_creation_order_and_sensitive_to_exact_file_bytes(
    tmp_path: Path,
) -> None:
    first_roots = _roots(tmp_path / "first")
    second_roots = _roots(tmp_path / "second")
    _write_valid_waiver(first_roots)
    _write_second_waiver(first_roots)
    _write_second_waiver(second_roots)
    second_file = _write_valid_waiver(second_roots)

    first = _load(first_roots)
    second = _load(second_roots)
    second_file.write_text(
        f"# reviewed formatting edit\n{second_file.read_text(encoding='utf-8')}", encoding="utf-8"
    )
    formatted = _load(second_roots)

    assert first.digest == second.digest
    assert formatted.digest != second.digest
    assert formatted.entries[0].waiver_fingerprint != second.entries[0].waiver_fingerprint
    assert (
        replace(formatted.entries[0], waiver_fingerprint=second.entries[0].waiver_fingerprint)
        == second.entries[0]
    )


def test_digest_binds_exact_anchor_and_directory_configuration(tmp_path: Path) -> None:
    roots = _roots(tmp_path)
    project_file = _write_valid_waiver(roots)
    raw = project_file.read_bytes()
    rtl_file = roots.rtl_repository / "coverage-waivers" / "rtl" / "counter.sv.toml"
    rtl_file.parent.mkdir(parents=True)
    rtl_file.write_bytes(raw)
    alternate_file = (
        roots.project_data_repository / "alternate-waivers" / "rtl" / "counter.sv.toml"
    )
    alternate_file.parent.mkdir(parents=True)
    alternate_file.write_bytes(raw)

    project = _load(roots)
    known = (_TARGET,)
    rtl = load_approved_waiver_set(
        CoverageWaiverConfig("rtl_repository", "coverage-waivers"), roots, known_targets=known
    )
    alternate = load_approved_waiver_set(
        CoverageWaiverConfig("project_data_repository", "alternate-waivers"),
        roots,
        known_targets=known,
    )

    assert len({project.digest, rtl.digest, alternate.digest}) == 3
