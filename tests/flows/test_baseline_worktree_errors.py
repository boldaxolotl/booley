"""Unit tests for baseline_worktree error paths, fallbacks, and admission root fallback."""

from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest

from booley.config.flow_enablement import FlowConfigError
from booley.evidence.acceptance import PairedProjectBaseline
from booley.flows import baseline_worktree as bw
from booley.flows import endpoint_admission
from booley.flows.endpoint_state import EndpointState
from booley.runtime.project_repositories import RepositoryCheckoutError
from booley.runtime.worktree_snapshot import SnapshotError


def test_main_booley_dir_returns_none_on_resolution_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _fail(_root: Path) -> Path:
        raise ValueError("not a project")

    monkeypatch.setattr(bw, "main_booley_dir_of", _fail)

    assert bw._main_booley_dir(tmp_path) is None


def test_resolve_paired_booley_commit_wraps_repository_checkout_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _fail(_root: Path) -> None:
        raise RepositoryCheckoutError("broken paired checkout")

    monkeypatch.setattr(bw, "paired_project_repository", _fail)

    with pytest.raises(bw.BaselineWorktreeError, match="broken paired checkout"):
        bw._resolve_paired_booley_commit(tmp_path, PairedProjectBaseline.standalone())


def test_cleanup_baseline_export_logs_warning_on_oserror(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def _fail(_path: Path, *, protect_git_root: bool = True) -> None:
        raise OSError("permission denied")

    monkeypatch.setattr(bw, "safe_rmtree", _fail)

    with caplog.at_level(logging.WARNING, logger=bw.logger.name):
        bw._cleanup_baseline_export(tmp_path / "scratch")

    assert "baseline export cleanup failed" in caplog.text
    assert "permission denied" in caplog.text


def test_run_post_setup_wraps_flow_config_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hook = tmp_path / "post-setup.sh"
    hook.write_text("#!/bin/sh\n", encoding="utf-8")

    def _bad_flow(_name: str, _root: Path) -> bool:
        raise FlowConfigError("invalid [flows.sim]")

    monkeypatch.setattr(bw, "find_post_setup_hook", lambda _root: hook)
    monkeypatch.setattr(bw, "flow_enabled", _bad_flow)

    with pytest.raises(bw.BaselineWorktreeError, match=r"invalid \[flows\.sim\]"):
        bw._run_post_setup(tmp_path, "HEAD~1")


def test_prepare_baseline_booley_dir_returns_empty_when_live_booley_dir_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "project"
    checkout = tmp_path / "checkout"
    scratch = tmp_path / "scratch"
    project.mkdir()
    checkout.mkdir()
    scratch.mkdir()

    def _missing(_root: Path) -> Path:
        raise FileNotFoundError("no .booley")

    monkeypatch.setattr(bw, "resolve_checkout_booley_dir", _missing)

    assert bw._prepare_baseline_booley_dir(project, checkout, scratch, None) == []


def test_populate_snapshot_booley_dir_wraps_snapshot_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    scratch = tmp_path / "scratch"
    src.mkdir()
    scratch.mkdir()

    def _fail(_src: Path, _dst: Path) -> list[str]:
        raise SnapshotError("snapshot copy failed")

    monkeypatch.setattr(bw, "copy_snapshot", _fail)

    with pytest.raises(bw.BaselineWorktreeError, match="snapshot copy failed"):
        bw._populate_snapshot_booley_dir(src, dst, scratch)


def test_merge_missing_entries_copies_missing_file_and_symlink_only(tmp_path: Path) -> None:
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.mkdir()
    dst.mkdir()

    (src / "kept.txt").write_text("from-src", encoding="utf-8")
    (dst / "kept.txt").write_text("from-dst", encoding="utf-8")
    (src / "added.txt").write_text("new-file", encoding="utf-8")
    (src / "added-link").symlink_to("added.txt")
    (src / "kept-link").symlink_to("added.txt")
    (dst / "kept-link").symlink_to("kept.txt")

    bw._merge_missing_entries(src, dst)

    assert (dst / "kept.txt").read_text(encoding="utf-8") == "from-dst"
    assert (dst / "added.txt").read_text(encoding="utf-8") == "new-file"
    assert (dst / "added-link").is_symlink()
    assert (dst / "added-link").readlink() == Path("added.txt")
    assert (dst / "kept-link").readlink() == Path("kept.txt")


def test_is_transient_booley_target_handles_root_and_unclassified_paths() -> None:
    assert bw._is_transient_booley_target(Path()) is False
    assert bw._is_transient_booley_target(Path("tmp")) is True
    assert bw._is_transient_booley_target(Path("custom-unclassified")) is False


def test_repoint_external_falls_back_to_absolute_path_on_relpath_value_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "target.v"
    target.write_text("module t; endmodule\n", encoding="utf-8")
    link = tmp_path / "link.v"
    link.symlink_to("old.v")

    def _cross_drive(_path: object, _start: object = None) -> str:
        raise ValueError("path is on mount 'D:', start on mount 'C:'")

    monkeypatch.setattr(bw.os.path, "relpath", _cross_drive)

    bw._repoint(link, target, external=True)

    assert link.readlink() == target.resolve()


def test_admission_root_returns_none_without_booley_dir_or_work_dir(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(endpoint_admission.job_slots.INHERITED_SLOT_ENV, raising=False)

    def _missing() -> Path:
        raise FileNotFoundError("no .booley")

    monkeypatch.setattr(endpoint_admission, "resolve_common_booley_dir", _missing)
    monkeypatch.setattr(endpoint_admission.job_slots, "slots_dir", lambda _project: None)
    endpoint = cast(
        EndpointState, SimpleNamespace(name="synth", _args=SimpleNamespace(work_dir=None))
    )

    assert endpoint_admission._admission_root(endpoint) is None
