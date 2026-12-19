"""The Mutation Flow exposes Target-declared ``copyto`` runtime inputs (issue #2061).

A testbench that opens a data file reads it from the configured ``run_cwd``.
FuseSoC ``copyto`` only places the file in the build root, so the Mutation
Flow must stage it the way the Simulation Flow does: before each run, removed
afterwards, with a missing declared ``$readmemh`` input read as infrastructure.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import booley
from booley.core import booley_dir_parts
from booley.core.booley_dir import BooleyPaths
from booley.flows.mutation.flow import run_tool
from booley.flows.mutation.memory_claims import CampaignClaims
from booley.flows.sim.backends import cocotb_results as cr
from booley.flows.sim.execution import engine
from booley.fusesoc.target_setup import ResolvedFile
from booley.runtime.endpoint_execution import EXIT_ERROR, EXIT_SUCCESS, EndpointOutcome
from tests.booley_checkouts_support import commit_all, init_repo, isolate_git
from tests.flows.mutation.test_flow import (
    _SCOPE,
    _fake_proc,
    _make_endpoint,
    _patch_resolve_target,
    _prepare_scope_files,
)
from tests.flows.sim.launched_work import launched_work
from tests.project_runtime_git_support import git

pytestmark = pytest.mark.skipif(os.name == "nt", reason="stand-in V<top> is a POSIX shell script")

_PAYLOAD = "deadbeef\n"
_PASSING_BINARY = """#!/bin/sh
if [ "$(cat vectors.hex 2>/dev/null)" = "deadbeef" ]; then
  echo "[SIM_RESULT] PASSED"
  exit 0
fi
echo "ERROR: Can't open file vectors.hex"
exit 1
"""
# Reports a $readmemh failure for a file the binary itself removed, then hangs
# like a real simulator spinning on uninitialised memory.
_MISSING_READMEMH_BINARY = """#!/bin/sh
rm -f vectors.hex
echo '$readmemh: Unable to open vectors.hex for reading'
sleep 30
"""
_ADAPTERS = ("verilator", "icarus", "cocotb")


_LAUNCH_MARK = "booley.flows.sim.backends."


def _configure_copyto_project(
    tmp_path: Path,
    monkeypatch: Any,
    run_dir: Path,
    run_cwd: str | None,
    view: bool,
    seed_conflict: bool,
) -> None:
    (tmp_path / ".booley" / "config").mkdir(parents=True, exist_ok=True)
    toml = '[project]\nname = "demo"\n\n[flows.sim]\n'
    if run_cwd == "run" and not view:
        toml += f"run_cwd = {json.dumps(str(run_dir.resolve()))}\n"
    elif run_cwd is not None:
        toml += f'run_cwd = "{run_cwd}"\n'
    if run_cwd is None or view:
        isolate_git(tmp_path, monkeypatch)
        init_repo(tmp_path)
        (tmp_path / (run_cwd or ".")).mkdir(exist_ok=True)
        if seed_conflict:
            (tmp_path / (run_cwd or ".") / "vectors.hex").write_bytes(b"other\n")
        else:
            (tmp_path / ".gitignore").write_bytes(
                b".booley/\nfixture.core\nlogs/\nreports/\nstate.json\n"
            )
        commit_all(tmp_path)
    (tmp_path / ".booley" / "config" / "booley.toml").write_text(toml, encoding="utf-8")
    if run_cwd is not None and "{" not in run_cwd:
        run_dir.mkdir(exist_ok=True)


def _copyto_run(
    tmp_path: Path,
    monkeypatch,
    adapter: str = "verilator",
    binary: str = _PASSING_BINARY,
    *,
    launch: Any = None,
    staged_before: str | None = None,
    staged_inode: list[int] | None = None,
    run_cwd: str | None = "run",
    view: bool = False,
    seed_conflict: bool = True,
) -> tuple[EndpointOutcome, Path]:
    """Run a whole one-Mutant campaign whose Target ``copyto``s ``vectors.hex`` (issue #2061).

    The adapter's run half is real and starts the stand-in ``Vtb`` of *binary* in the
    configured *run_cwd* (an absolute ``run`` directory for literal-directory staging;
    ``None`` leaves it unset for a Run View in a Git Project that tracks a ``vectors.hex``
    of other bytes; *view* does so with relative ``run`` set);
    *launch(cmd, original)* may
    replace a launch of the run half.  Returns the campaign result and the ``run`` directory.
    """
    # The real run half is a child `python -m booley...` started in the checkout.
    monkeypatch.setenv("PYTHONPATH", str(Path(booley.__file__).resolve().parents[1]))
    tool = "icarus" if adapter == "icarus" else "verilator"
    _patch_resolve_target(
        monkeypatch, eda_tool=tool, cocotb_module="tb_test" if adapter == "cocotb" else None
    )
    fake_prepare = engine.prepare_simulation_build

    def _prepare(handle, *, build_root, **kwargs):
        # Like FuseSoC, `copyto` places the file in the build root beside the binary.
        prepared = fake_prepare(handle, build_root=build_root, **kwargs)
        root = Path(build_root)
        (root / "vectors.hex").write_text(_PAYLOAD, encoding="utf-8")
        (root / "Vtb").write_text(binary, encoding="utf-8")
        (root / "Vtb").chmod(0o755)
        resolved = SimpleNamespace(
            **{**vars(prepared.resolved), "files": (ResolvedFile("vectors.hex", "user"),)}
        )
        return replace(prepared, resolved=resolved, make_argv=(sys.executable, "-c", ""))

    monkeypatch.setattr(engine, "prepare_simulation_build", _prepare)
    run_dir = tmp_path / "run"
    _configure_copyto_project(tmp_path, monkeypatch, run_dir, run_cwd, view, seed_conflict)
    if staged_before is not None:
        (run_dir / "vectors.hex").write_text(staged_before, encoding="utf-8")
        if staged_inode is not None:
            staged_inode.append((run_dir / "vectors.hex").stat().st_ino)
    if launch is not None:
        original = run_tool

        def _run(cmd, *args, **kwargs):
            if isinstance(cmd, list) and _LAUNCH_MARK in " ".join(cmd):
                return launch(cmd)
            return original(cmd, *args, **kwargs)

        monkeypatch.setattr("booley.flows.mutation.flow.run_tool", _run)
    _prepare_scope_files(tmp_path, [_SCOPE])
    if (run_cwd is None or view) and not seed_conflict:
        commit_all(tmp_path)
    endpoint = _make_endpoint(
        tmp_path, monkeypatch, target="default", scope=_SCOPE, count=1, min_detected=0, tb_top="tb"
    )
    return endpoint.run_with_claims(CampaignClaims()), run_dir


def test_a_run_stages_the_copyto_input_for_baseline_and_mutant(
    tmp_path: Path, monkeypatch
) -> None:
    """Both the baseline and the Mutant see ``vectors.hex``; nothing is left behind."""
    result, run_dir = _copyto_run(tmp_path, monkeypatch)

    assert result.exit_code == EXIT_SUCCESS, result.report_text
    assert [row["status"] for row in result.detail["classified"]] == ["not_detected"]
    assert list(run_dir.iterdir()) == []


@pytest.mark.parametrize(
    ("run_cwd", "view"),
    [("run", False), ("runs/{attempt}", False), (None, False), ("run", True)],
    ids=["fixed", "templated", "own", "view"],
)
@pytest.mark.parametrize("adapter", _ADAPTERS)
def test_pinned_runs_stage_inputs_for_every_adapter(
    tmp_path: Path, monkeypatch, adapter: str, run_cwd: str | None, view: bool
) -> None:
    seen: list[tuple[tuple[str, ...], str | None]] = []
    launched_in: list[Path] = []
    passing_line = cr.format_results_line(
        cr.results_payload(
            cr.CocotbResults(state=cr.STATE_OK, tests=(cr.CocotbTest("t", "tb", cr.VERDICT_PASS),))
        )
    )

    def _launch(cmd):
        work = launched_work(cmd)
        launched_in.append(Path(work.run_cwd))
        staged = Path(work.run_cwd) / "vectors.hex"
        text = staged.read_text(encoding="utf-8") if staged.is_file() else None
        seen.append((work.runtime_inputs, text))
        return _fake_proc(rc=0, stdout=passing_line if adapter == "cocotb" else "passed")

    result, run_dir = _copyto_run(
        tmp_path, monkeypatch, adapter, launch=_launch, run_cwd=run_cwd, view=view
    )

    assert result.exit_code == EXIT_SUCCESS, result.report_text
    assert seen == [(("vectors.hex",), _PAYLOAD)] * 2  # the baseline and the Mutant
    assert [p for p in tmp_path.rglob("*") if "{" in p.name or "}" in p.name] == []
    if run_cwd == "run" and not view:
        assert launched_in == [run_dir] * 2
        assert list(run_dir.iterdir()) == []
        return
    # A templated run_cwd: each launch ran in its own filled directory, removed afterwards.
    assert len(set(launched_in)) == 2
    if run_cwd is None or view:  # the own directory leaves the tracked file as it was (#6424)
        assert all(tmp_path.joinpath(".booley/build/sim-runs") in p.parents for p in launched_in)
        assert all(p.name == run_cwd for p in launched_in if view)
        assert not any(tmp_path.joinpath(".booley/build/sim-runs").rglob("*"))
        assert (tmp_path / (run_cwd or ".") / "vectors.hex").read_bytes() == b"other\n"
        return
    assert all(p.parent == tmp_path / "runs" for p in launched_in)
    assert list((tmp_path / "runs").iterdir()) == []


def test_unusable_templated_run_directory_is_an_infrastructure_failure(
    tmp_path: Path, monkeypatch
) -> None:
    """A claim that fails (``runs`` is a link) ends the baseline without launching anything."""
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "foreign.txt").write_text("keep\n", encoding="utf-8")
    (tmp_path / "runs").symlink_to(elsewhere, target_is_directory=True)
    launches: list[object] = []

    result, _ = _copyto_run(
        tmp_path,
        monkeypatch,
        launch=lambda cmd: launches.append(cmd) or _fake_proc(),
        run_cwd="runs/{attempt}",
    )

    assert result.exit_code == EXIT_ERROR
    assert "RESULT: ERROR (baseline:" in result.report_text
    assert "contains a link" in result.report_text
    assert launches == []
    assert [p.name for p in elsewhere.iterdir()] == ["foreign.txt"]
    locks = BooleyPaths.for_checkout(tmp_path).path(booley_dir_parts.SIMULATION_RUN_LOCKS)
    assert list(locks.glob("*.lock")) == []


@pytest.mark.skipif(not hasattr(socket, "AF_UNIX"), reason="needs AF_UNIX for a socket entry")
def test_unremovable_templated_run_directory_keeps_the_launch_an_infrastructure_failure(
    tmp_path: Path, monkeypatch
) -> None:
    """A launch that leaves a socket in its run directory cannot be cleaned: not a Target verdict."""

    def _launch(cmd):
        run_dir = Path(launched_work(cmd).run_cwd)
        previous = Path.cwd()
        os.chdir(run_dir)
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                sock.bind("sock")
        finally:
            os.chdir(previous)
        return _fake_proc(rc=0, stdout="passed")

    result, _ = _copyto_run(tmp_path, monkeypatch, launch=_launch, run_cwd="runs/{attempt}")

    assert result.exit_code == EXIT_ERROR
    assert "RESULT: ERROR (baseline:" in result.report_text
    assert "unsafe run-directory entry" in result.report_text


def test_staged_input_is_removed_after_timeout(tmp_path: Path, monkeypatch) -> None:
    visible: list[bool] = []
    run_dir = tmp_path / "run"

    def _hang(cmd):
        visible.append((run_dir / "vectors.hex").is_file())
        raise subprocess.TimeoutExpired(cmd, 1)

    result, _ = _copyto_run(tmp_path, monkeypatch, launch=_hang)

    assert result.exit_code == EXIT_ERROR
    assert "RESULT: ERROR (baseline:" in result.report_text
    assert visible == [True]
    assert list(run_dir.iterdir()) == []


def test_declared_unstaged_readmemh_input_is_inconclusive(tmp_path: Path, monkeypatch) -> None:
    result, _ = _copyto_run(tmp_path, monkeypatch, binary=_MISSING_READMEMH_BINARY)

    assert result.exit_code == EXIT_ERROR
    assert "declared runtime input 'vectors.hex' was not staged" in result.report_text


def test_conflicting_destination_is_inconclusive_setup_failure(
    tmp_path: Path, monkeypatch
) -> None:
    launches: list[object] = []
    result, run_dir = _copyto_run(
        tmp_path,
        monkeypatch,
        staged_before="project data\n",
        launch=lambda cmd: launches.append(cmd) or _fake_proc(),
    )

    assert result.exit_code == EXIT_ERROR
    assert (
        "Simulation runtime input setup failed: "
        "run input conflicts with an existing path: vectors.hex"
    ) in result.report_text
    assert (run_dir / "vectors.hex").read_text(encoding="utf-8") == "project data\n"
    assert launches == []


def test_identical_existing_destination_is_left_untouched(tmp_path: Path, monkeypatch) -> None:
    run_dir = tmp_path / "run"
    inode: list[int] = []
    created: list[int] = []

    def _stat_and_pass(_cmd):
        inode.append((run_dir / "vectors.hex").stat().st_ino)
        return _fake_proc(rc=0, stdout="passed")

    # Create the destination before the campaign; the launch sees the same file.
    result, _ = _copyto_run(
        tmp_path, monkeypatch, staged_before=_PAYLOAD, staged_inode=created, launch=_stat_and_pass
    )

    staged = run_dir / "vectors.hex"
    assert result.exit_code == EXIT_SUCCESS, result.report_text
    assert staged.is_file() and not staged.is_symlink()
    assert staged.read_text(encoding="utf-8") == _PAYLOAD
    assert set(inode) == {created[0]} == {staged.stat().st_ino}


def test_symlink_fallback_stages_copyto_without_symlinks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mutation Flow stages copyto inputs as regular copies when symlinks are unavailable."""

    def forbid_symlink(*_args: object, **_kwargs: object) -> None:
        raise PermissionError("symlink denied")

    monkeypatch.setattr(os, "symlink", forbid_symlink)
    result, _ = _copyto_run(tmp_path, monkeypatch, run_cwd=None, seed_conflict=False)

    assert result.exit_code == EXIT_SUCCESS, result.report_text
    assert [row["status"] for row in result.detail["classified"]] == ["not_detected"]
    assert not (tmp_path / "vectors.hex").exists()
    assert not (tmp_path / ".booley/.runtime/staged-runtime-inputs").exists()
    assert git(tmp_path, "status", "--porcelain") == ""


def test_stale_ledger_file_from_older_version_does_not_break_mutation_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stale v2 ledger and corrupt files under .runtime/staged-runtime-inputs are ignored."""
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    existing = run_dir / "vectors.hex"
    existing.write_text(_PAYLOAD, encoding="utf-8", newline="\n")
    st = existing.lstat()
    ledger_dir = tmp_path / ".booley/.runtime/staged-runtime-inputs"
    ledger_dir.mkdir(parents=True)
    record = {
        "kind": "booley-staged-runtime-inputs",
        "version": 2,
        "owner": {
            "pid": 4_194_305,
            "identity_scope": "old-sandbox",
            "start_token": 1,
            "identity_kind": "linux-procfs-start",
        },
        "run_directory": str(run_dir.resolve()),
        "entries": [
            {
                "path": "vectors.hex",
                "kind": "file",
                "identity": "0" * 64,
                "created": [st.st_dev, st.st_ino],
            }
        ],
    }
    (ledger_dir / "stale.json").write_bytes(json.dumps(record).encode("utf-8"))
    (ledger_dir / "stale.lock").write_bytes(b"")
    (ledger_dir / "corrupt.json").write_bytes(b"{not valid json")

    result, _ = _copyto_run(tmp_path, monkeypatch)

    assert result.exit_code == EXIT_SUCCESS, result.report_text
    assert existing.read_text(encoding="utf-8") == _PAYLOAD
