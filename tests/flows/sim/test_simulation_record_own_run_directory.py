"""The own run directory links the Project's entries and keeps written paths private (#6423)."""

from __future__ import annotations

import json
import os
import shlex
import sys
from collections.abc import Iterator
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, cast

import pytest

from booley.flows.base import SubprocessResult
from booley.flows.sim.flow import SimulateFlow
from booley.flows.sim.record.checkpoint import recover_simulation_checkpoint
from booley.flows.sim.record.codec import SimulationRecordIntegrityError, canonical_json_bytes
from booley.flows.sim.record.coordinator import (
    NewSimulationRecordRunRequest,
    SimulationRecord,
    SimulationRecordPolicy,
    WorkExecutionRequest,
)
from booley.flows.sim.record.model import SimulationResult
from booley.flows.sim.record.project_writes import _snapshot as project_snapshot
from booley.flows.sim.record.run_directory import claimed_run_directory, expand_run_directory
from booley.flows.sim.record.run_directory_retention import KeptRunDirectories
from booley.flows.sim.record_reports import simulation_record_invocation_lock
from tests.booley_checkouts_support import commit_all, init_repo, isolate_git
from tests.conftest import require_symlinks, running_as_root
from tests.flows.sim.fault_point_support import inject_faults
from tests.flows.sim.simulation_record_boundary import (
    FAIL_PROCESS,
    PASS_PROCESS,
    Launch,
    run_simulation_record_sim,
)
from tests.flows.sim.simulation_record_test_support import (
    _admission,
    _executor,
    _handle,
    announced_attempts,
)
from tests.flows.sim.test_simulation_record_execution_recovery import (
    _project_relative_hook_simulation_record,
)
from tests.project_runtime_git_support import git
from tests.target_test_support import write_sim_preview_project

if TYPE_CHECKING:
    from booley.flows.sim.record.own_run_directory import OwnRunDirectory

IDENTITY = {"simulation_record_id": "r1", "work_item_id": "t1", "attempt_id": "a1"}


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    require_symlinks(tmp_path)
    isolate_git(tmp_path, monkeypatch)
    root = tmp_path / "proj"
    init_repo(root)
    (root / ".booley" / "config").mkdir(parents=True, exist_ok=True)
    files = {
        ".booley/config/booley.toml": b'[project]\nname = "unit"\n',
        ".gitignore": b"*.vcd\nbuild/\n",
        "top.sv": b"top\n",
        "boot.hex": b"boot\n",
        "data/fw.hex": b"fw\n",
        "data/keep.txt": b"keep\n",
        "data/sub/deep.txt": b"deep\n",
    }
    for name, content in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_bytes(content)
    (root / "loop").symlink_to("loop")
    commit_all(root)
    for name in ("notes.log", "dump.vcd", "scratch/s.txt", "build/b.txt"):
        (root / name).parent.mkdir(exist_ok=True)
        (root / name).write_bytes(b"x\n")
    return root


@pytest.fixture
def attempt(project: Path) -> Iterator[Path]:
    run = expand_run_directory(
        ".booley/runs/{attempt}",
        project_root=project,
        simulation_record_id="r1",
        target_key="sim",
        work_item_key="t1",
        attempt_key="a1",
    )
    with claimed_run_directory(run, identity=IDENTITY) as path:
        yield path


def _view(project: Path, attempt: Path, *written: str) -> OwnRunDirectory:
    from booley.flows.sim.record.own_run_directory import OwnRunDirectory

    return OwnRunDirectory(
        attempt, project, project / ".booley", frozenset(PurePosixPath(w) for w in written)
    )


def _target(link: Path) -> str:
    """The link's target without the Windows extended-length prefix."""
    return os.path.normcase(str(link.readlink()).removeprefix("\\\\?\\"))


def _links(directory: Path) -> set[str]:
    return {e.name for e in directory.iterdir() if e.is_symlink()}


def _snapshot(root: Path) -> dict[str, bytes | None]:
    return {
        str(p.relative_to(root)): None if p.is_dir() else p.read_bytes()
        for p in sorted(root.rglob("*"))
        if not p.is_symlink() and not {".git", ".booley"} & set(p.parts)
    }


def test_build_links_each_top_level_entry_git_tracks_or_that_is_a_directory(
    project: Path, attempt: Path
) -> None:
    _view(project, attempt).build()

    expected = {".git", ".gitignore", "boot.hex", "build", "data", "loop", "scratch", "top.sv"}
    assert _links(attempt) == expected
    assert all(_target(attempt / name) == os.path.normcase(project / name) for name in expected)


def test_link_new_entries_adds_late_entries_through_the_same_filter(
    project: Path, attempt: Path
) -> None:
    view = _view(project, attempt, "boot.hex")
    view.build()
    (project / "late.sv").write_bytes(b"late\n")
    (project / "late.log").write_bytes(b"x\n")
    git(project, "add", "late.sv")
    (project / "late").mkdir()

    view.link_new_entries()

    assert {"late.sv", "late"} <= _links(attempt)
    assert not (attempt / "late.log").is_symlink()
    assert not os.path.lexists(attempt / "late.log")
    assert not os.path.lexists(attempt / "boot.hex")


def test_written_paths_are_private_beside_links_to_their_siblings(
    project: Path, attempt: Path
) -> None:
    _view(project, attempt, "data/fw.hex", "boot.hex").build()

    assert (attempt / "data").is_dir() and not (attempt / "data").is_symlink()
    assert _links(attempt / "data") == {"keep.txt", "sub"}
    assert not os.path.lexists(attempt / "data" / "fw.hex")
    assert not os.path.lexists(attempt / "boot.hex")

    (attempt / "data" / "fw.hex").write_bytes(b"new\n")
    (attempt / "boot.hex").write_bytes(b"new\n")
    assert (project / "data" / "fw.hex").read_bytes() == b"fw\n"
    assert (project / "boot.hex").read_bytes() == b"boot\n"


def test_cleanup_removes_the_built_directory_without_following_links(project: Path) -> None:
    before = _snapshot(project)
    run = expand_run_directory(
        ".booley/runs/{attempt}",
        project_root=project,
        simulation_record_id="r1",
        target_key="sim",
        work_item_key="t1",
        attempt_key="a1",
    )
    with claimed_run_directory(run, identity=IDENTITY) as path:
        _view(project, path, "data/fw.hex").build()
        (path / "data" / "fw.hex").write_bytes(b"private\n")
        built = path
    assert not built.exists()
    assert _snapshot(project) == before


def test_build_fails_when_git_cannot_list_untracked_files(project: Path, attempt: Path) -> None:
    (project / ".git" / "index").write_bytes(b"garbage")

    from booley.flows.sim.record.own_run_directory import OwnRunDirectoryError

    with pytest.raises(OwnRunDirectoryError, match="proj"):
        _view(project, attempt).build()


def test_build_refuses_a_written_path_through_a_link(project: Path, attempt: Path) -> None:
    # On a case-insensitive filesystem a written ``DATA/new/fw.hex`` meets the linked ``data``.
    (attempt / "data").symlink_to(project / "data", target_is_directory=True)
    entries = sorted(p.name for p in (project / "data").iterdir())

    from booley.flows.sim.record.own_run_directory import OwnRunDirectoryError

    with pytest.raises(OwnRunDirectoryError, match="link"):
        _view(project, attempt, "data/new/fw.hex").build()

    assert sorted(p.name for p in (project / "data").iterdir()) == entries


def test_written_path_must_stay_inside_the_project(project: Path, attempt: Path) -> None:
    for bad in ("../x", "/abs", ".", "..\\escape/fw.hex", "C:/x"):
        with pytest.raises(ValueError, match="inside the Project Root"):
            _view(project, attempt, bad)


def test_written_path_hides_its_project_entry_whatever_the_case(
    project: Path, attempt: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("os.path.normcase", str.lower)  # a case-insensitive filesystem
    _view(project, attempt, "BOOT.hex").build()
    assert "boot.hex" not in _links(attempt)


def test_written_paths_hide_matches_and_keep_the_glob_prefix(project: Path) -> None:
    from booley.flows.sim.record.own_run_directory import written_paths

    (project / "waves").mkdir()
    (project / "waves" / "old.fst").write_bytes(b"old")
    paths = written_paths(project, ["in/vec.hex"], ["waves/*.fst", "/abs/x.fst", "../up/*.fst"])
    assert paths == {
        PurePosixPath(name) for name in ("dump.vcd", "in/vec.hex", "waves/*.fst", "waves/old.fst")
    }


def test_a_recursive_trace_pattern_makes_the_existing_directories_private(
    project: Path, attempt: Path
) -> None:
    from booley.flows.sim.record.own_run_directory import written_paths

    (project / "waves" / "sub").mkdir(parents=True)
    (project / "waves" / "sub" / "input.hex").write_bytes(b"in\n")
    paths = written_paths(project, [], ["waves/**/*.fst"])
    assert {PurePosixPath("waves/sub/*.fst"), PurePosixPath("waves/**")} <= paths

    _view(project, attempt, *map(str, paths)).build()

    assert (attempt / "waves" / "sub").is_dir() and not (attempt / "waves" / "sub").is_symlink()
    assert (attempt / "waves" / "sub" / "input.hex").is_symlink()
    (attempt / "waves" / "sub" / "out.fst").write_bytes(b"new\n")
    assert not (project / "waves" / "sub" / "out.fst").exists()


def test_link_new_entries_links_inputs_a_hook_made_beside_a_private_output(
    project: Path, attempt: Path
) -> None:
    view = _view(project, attempt, "gen/out.fst")
    view.build()
    (project / "gen").mkdir()
    (project / "gen" / "input.hex").write_bytes(b"in\n")

    view.link_new_entries()

    assert (attempt / "gen").is_dir() and not (attempt / "gen").is_symlink()
    assert (attempt / "gen" / "input.hex").is_symlink()


def _write_flag_project(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    run_cwd: str | None,
    *,
    require_links: bool = True,
) -> None:
    """Commit the Project the flag test runs: its files live below *run_cwd*, or at the root.

    A *run_cwd* in ``.booley`` puts a Pre-Sim Command to stage ``data/vec.hex`` into it.
    """
    if require_links:
        require_symlinks(tmp_path)
    isolate_git(tmp_path, monkeypatch)
    init_repo(tmp_path)
    nested = run_cwd is not None and run_cwd.startswith(".booley")
    data = write_sim_preview_project(tmp_path, {"sim": ["t0", "t1"]})
    settings = '[flows.sim]\ntrace_files = ["waves/*.fst"]\n'
    settings += f'run_cwd = "{run_cwd}"\n' if run_cwd else ""
    if nested:
        (tmp_path / "hook.py").write_bytes(
            b"import os\nrun = os.environ['BOOLEY_RUN_CWD']\nos.makedirs(run + '/data')\n"
            b"open(run + '/data/vec.hex', 'wb').write(b'tracked\\n')\n"
        )
        settings += (
            f"pre_run_commands = [{json.dumps(shlex.quote(sys.executable) + ' hook.py')}]\n"
        )
    (data / "config" / "booley.toml").write_bytes(settings.encode())
    tracked = {f"{run_cwd or '.'}/{name}": "tracked" for name in ("data/vec.hex", "waves/old.fst")}
    if run_cwd == "tests/work":
        tracked["tests/fw/x.hex"] = "fw"
    if nested:
        tracked = {"readme.txt": "readme"}
    for name, text in tracked.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_bytes(text.encode() + b"\n")
    (tmp_path / ".gitignore").write_bytes(b".booley/\nreports/\n")
    commit_all(tmp_path)
    if nested:
        (tmp_path / run_cwd).mkdir(parents=True)
        (tmp_path / run_cwd / "old.txt").write_bytes(b"old")


def _results(reports: Path) -> list[dict[str, Any]]:
    """Every result committed by a record under *reports*."""
    return [
        dict(item.result)
        for path in reports.rglob("simulation.json")
        for item in recover_simulation_checkpoint(path).items
        if item.result is not None
    ]


def _workload(reports: Path) -> dict[str, Any]:
    (path,) = reports.rglob("simulation.json")
    manifest = recover_simulation_checkpoint(path).plan
    return json.loads(canonical_json_bytes(manifest.document))["workload"]


def _assert_kept_run_directories(
    tmp_path: Path, sim_runs: Path, runs: list[Path], run_cwd: str | None
) -> None:
    """With ``run_cwd`` unset both *runs* stay, named by their results; else none (#6425)."""
    kept_runs = [] if run_cwd else runs
    assert sorted(path.resolve() for path in _attempt_dirs(sim_runs)) == kept_runs
    assert all((path / ".booley-simulation-kept.json").is_file() for path in kept_runs)
    assert run_cwd or (tmp_path / "waves/old.fst").read_bytes() == b"tracked\n"
    results = _results(tmp_path / "reports")
    assert len(results) == 2
    for document in results:
        # the one field that names the kept directory
        assert (document.pop("kept_run_directory", None) is None) is bool(run_cwd)
        assert "sim-runs" not in json.dumps(document)


def _spy_probe_symlinks(monkeypatch: pytest.MonkeyPatch, sim_runs: Path) -> list[Path]:
    probes, real_symlink = [], os.symlink

    def spy(src: str | Path, dst: str | Path, *args: Any, **kwargs: Any) -> None:
        if Path(dst).parent.resolve() == sim_runs.resolve():
            probes.append(Path(dst))
        real_symlink(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "symlink", spy)
    return probes


@pytest.mark.parametrize(
    ("traced", "run_cwd"),
    [
        pytest.param(False, None, id="plain"),
        pytest.param(True, None, id="traced"),
        pytest.param(True, "tests/work", id="literal"),
        pytest.param(False, ".booley/work", id="booley"),
    ],
)
def test_flag_runs_each_attempt_in_its_own_run_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, traced: bool, run_cwd: str | None
) -> None:
    announced = announced_attempts(monkeypatch)
    nested = run_cwd is not None and run_cwd.startswith(".booley")
    base = tmp_path / (run_cwd or ".")
    _write_flag_project(tmp_path, monkeypatch, run_cwd)
    sim_runs = tmp_path / ".booley" / "build/sim-runs"
    probes = _spy_probe_symlinks(monkeypatch, sim_runs)
    seen: list[tuple[Path, bytes]] = []

    def simulate(launch: Launch) -> SubprocessResult:
        run, test = Path(launch.work.run_cwd), launch.tests[0]
        seen.append((run, (run / "data/vec.hex").read_bytes()))
        if run_cwd == "tests/work":
            assert (run / "../fw/x.hex").read_bytes() == b"fw\n"
        if nested:
            assert not any(entry.is_symlink() for entry in run.iterdir())
            assert not (run / "old.txt").exists()
            assert (run / "../../readme.txt").is_symlink()
        (run / "top.out").write_bytes(b"out")
        output = "[SIM_RESULT] PASSED\n"
        if traced:
            for name in (f"{test}.fst", f"{test}-extra.fst"):
                (run / "waves" / name).write_bytes(name.encode())
            output += f"TRACE_OK: {run / 'waves' / f'{test}.fst'}\n"
        return SubprocessResult(returncode=0, stdout=output, duration_s=0.1)

    run = run_simulation_record_sim(
        tmp_path, monkeypatch, {"sim": ["t0", "t1"]}, simulate, target="sim", trace=traced
    )

    assert run.result.exit_code == 0, run.result.outcome.report_text
    assert len(probes) == 1 and not os.path.lexists(probes[0])
    assert (
        "warning:" not in run.result.outcome.report_text
        and "warnings" not in cast(dict[str, Any], run.result.outcome.detail)["records"]["sim"]
    )
    runs = sorted(path for path, _ in seen)
    assert len(runs) == 2 and {raw for _, raw in seen} == {b"tracked\n"}
    assert all(path.is_relative_to(sim_runs.resolve()) for path in runs)
    assert all(
        path.parts[-len(Path(run_cwd).parts) :] == Path(run_cwd).parts for path in runs if run_cwd
    )
    keys = {attempt["run_directory"]["collision_key"] for attempt in announced}
    assert len(keys) == 2
    assert not (base / "top.out").exists()
    assert git(tmp_path, "status", "--porcelain").strip() == ""
    _assert_kept_run_directories(tmp_path, sim_runs, runs, run_cwd)
    assert not nested or [path.name for path in base.iterdir()] == ["old.txt"]
    kept = {path.name.split("-", 1)[1] for path in (tmp_path / "reports").rglob("evidence/*.fst")}
    assert kept == ({"t0.fst", "t0-extra.fst", "t1.fst", "t1-extra.fst"} if traced else set())


@pytest.mark.parametrize(
    ("run_cwd", "own", "view"),
    [
        (None, True, None),
        (".", True, None),
        ("tests/work", True, "tests/work"),
        ("tests\\work", True, "tests/work"),
        ("runs/{attempt}", False, None),
        ("/abs/work", False, None),
        ("../escape", False, None),
    ],
)
def test_flag_places_only_a_relative_literal_run_cwd_in_the_attempt_directory(
    tmp_path: Path, run_cwd: str | None, own: bool, view: str | None
) -> None:
    from booley.flows.sim.config import own_run_cwd, run_view_cwd

    (tmp_path / ".booley" / "config").mkdir(parents=True, exist_ok=True)
    toml = f'[flows.sim]\nrun_cwd = "{run_cwd}"\n' if run_cwd else ""
    (tmp_path / ".booley/config/booley.toml").write_bytes(toml.replace("\\", "\\\\").encode())

    assert (own_run_cwd(tmp_path) is not None) is own
    assert run_view_cwd(tmp_path) == view


def test_flag_outside_a_git_project_fails_the_attempt_naming_the_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    require_symlinks(tmp_path)
    isolate_git(tmp_path, monkeypatch)
    run = run_simulation_record_sim(
        tmp_path, monkeypatch, {"sim": ["t0"]}, PASS_PROCESS, target="sim", git=False
    )

    assert run.launched == []
    assert run.result.exit_code != 0
    assert "Git cannot list the untracked files" in run.result.outcome.report_text


_KEPT = ".booley-simulation-kept.json"


def _flagged_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process: object = None,
    tests: tuple[str, ...] = ("t0", "t1"),
    **request: object,
):
    """One run of Target ``sim`` (``t0`` passes, ``t1`` fails unless *process* says otherwise)."""
    isolate_git(tmp_path, monkeypatch)
    if not (tmp_path / ".git").exists():
        init_repo(tmp_path)
        (tmp_path / "tracked.txt").write_bytes(b"tracked\n")
        commit_all(tmp_path)

    def split(launch: Launch) -> SubprocessResult:
        return PASS_PROCESS if launch.tests == ("t0",) else FAIL_PROCESS

    return run_simulation_record_sim(
        tmp_path,
        monkeypatch,
        {"sim": list(tests)},
        process or split,  # type: ignore[arg-type]
        report_dir=tmp_path / ".booley/build/flow-reports",  # inside the Booley Directory: swept
        **({} if "resume_from" in request else {"target": "sim"}),  # type: ignore[arg-type]
        **request,  # type: ignore[arg-type]
    )


def _attempt_dirs(sim_runs: Path) -> list[Path]:
    """The attempt directories under *sim_runs*, not the parents' markers or the ledger."""
    return sorted(path for path in sim_runs.glob("*/*/*") if path.is_dir())


def _run_directories(run: object) -> dict[str, Path]:
    """The run directory each Test's launch of *run* used."""
    return {launch.tests[0]: Path(launch.work.run_cwd) for launch in run.launches}  # type: ignore[attr-defined]


@pytest.mark.parametrize("held", [False, True], ids=["free", "held"])
def test_flag_keeps_run_directories_until_later_runs_retire_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, held: bool
) -> None:
    flow = SimulateFlow()
    first = _flagged_run(tmp_path, monkeypatch, flow=flow)
    one = _run_directories(first)

    assert all(path.is_dir() for path in one.values())
    report = first.result.outcome.report_text
    failed, passed = f"t1@1: {one['t1']}", f"t0@1: {one['t0']}"
    assert "run directories:" in report and report.index(failed) < report.index(passed)

    second = _flagged_run(tmp_path, monkeypatch, flow=flow)
    two = _run_directories(second)
    assert not one["t0"].exists() and one["t1"].is_dir()  # the previous run keeps its failure
    assert two["t0"].is_dir() and two["t1"].is_dir()

    invocation = Path(json.loads((one["t1"] / _KEPT).read_bytes())["invocation"])
    with simulation_record_invocation_lock(invocation) if held else nullcontext():
        _flagged_run(tmp_path, monkeypatch, flow=flow)
    assert one["t1"].is_dir() is held  # an older run's failure goes, unless its record is running
    assert two["t1"].is_dir() and not two["t0"].exists()


class _Crash(BaseException):
    """Stands in for a killed run: nothing in the coordinator catches it."""


@pytest.mark.parametrize("then", ["sweep", "resume"])
def test_flag_crash_before_publication_keeps_only_the_published_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, then: str
) -> None:
    flow, publications = SimulateFlow(), []

    def crash_at_second_publication(point: str) -> None:
        publications.append(point) if point == "before:simulation_result" else None
        if len(publications) == 2 and point == "before:simulation_result":
            raise _Crash

    with inject_faults(crash_at_second_publication), pytest.raises(_Crash):
        _flagged_run(tmp_path, monkeypatch, FAIL_PROCESS, flow=flow)
    sim_runs = tmp_path / ".booley/build/sim-runs"
    (result,) = _results(tmp_path / ".booley/build/flow-reports")
    published = Path(result["kept_run_directory"])
    (crashed,) = (path for path in _attempt_dirs(sim_runs) if path != published)
    assert (crashed / _KEPT).is_file()  # marked, but its result was never published

    (manifest,) = (tmp_path / ".booley/build/flow-reports").rglob("simulation.json")
    request = {"resume_from": manifest} if then == "resume" else {}
    _flagged_run(tmp_path, monkeypatch, FAIL_PROCESS, flow=flow, **request)

    assert published.is_dir() and not crashed.exists()


def test_flag_cancel_after_the_result_is_published_still_removes_the_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def interrupt_after_publication(point: str) -> None:
        if point == "after:simulation_result":
            raise KeyboardInterrupt

    with inject_faults(interrupt_after_publication), pytest.raises(KeyboardInterrupt):
        _flagged_run(tmp_path, monkeypatch, tests=("t0",))

    assert _attempt_dirs(tmp_path / ".booley/build/sim-runs") == []


def test_flag_result_with_foreign_identity_leaves_no_run_view(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    require_symlinks(tmp_path)
    isolate_git(tmp_path, monkeypatch)
    project, plan, disclosures = _project_relative_hook_simulation_record(
        tmp_path, "shared", "own"
    )
    build_root = tmp_path / "engine-build"
    build_root.mkdir()
    (build_root / "simv").write_bytes(b"image")
    executor = _executor(
        build_root, {"compile": 0, "durable_reuse": 0, "launch": 0}, disclosures=disclosures
    )
    execute = executor.execute
    sim_runs = project / ".booley/build/sim-runs"
    claimed: list[Path] = []

    def forged(request: WorkExecutionRequest) -> SimulationResult:
        result = execute(replace(request, target_handle=_handle(project)))
        claimed.extend(_attempt_dirs(sim_runs))
        return SimulationResult({**result.document, "attempt_id": "foreign"})

    executor.execute = forged  # type: ignore[method-assign]
    kept = KeptRunDirectories()
    request = NewSimulationRecordRunRequest(
        plan,
        project,
        None,
        SimulationRecordPolicy(),
        invocation_directory=tmp_path / "reports/sim/1",
        admission=_admission(),
        kept_directories=kept,
    )

    with pytest.raises(SimulationRecordIntegrityError, match="final published attempt"):
        SimulationRecord(executor).run(request)

    assert len(claimed) == 1  # the Run View existed when the result came back
    assert not claimed[0].exists() and _attempt_dirs(sim_runs) == []
    assert kept == KeptRunDirectories()


def test_flag_marks_a_directory_whose_kept_marker_name_is_a_project_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    isolate_git(tmp_path, monkeypatch)
    init_repo(tmp_path)
    (tmp_path / _KEPT).write_bytes(b"project data\n")
    commit_all(tmp_path)

    run = _flagged_run(tmp_path, monkeypatch, tests=("t0",))

    (directory,) = _run_directories(run).values()
    assert (tmp_path / _KEPT).read_bytes() == b"project data\n"
    assert not (directory / _KEPT).is_symlink() and "invocation" in json.loads(
        (directory / _KEPT).read_bytes()
    )


def test_flag_build_failure_publishes_its_result_and_keeps_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    build = SubprocessResult(returncode=1, stdout="no compiler\n")
    run = _flagged_run(tmp_path, monkeypatch, build=build)

    assert run.result.exit_code != 0 and run.launched == []
    assert _attempt_dirs(tmp_path / ".booley/build/sim-runs") == []
    assert "run directories:" not in run.result.outcome.report_text
    assert _results(tmp_path / ".booley/build/flow-reports")


def test_flag_report_lists_at_most_eight_run_directories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tests = tuple(f"t{n}" for n in range(10))
    run = _flagged_run(tmp_path, monkeypatch, FAIL_PROCESS, tests=tests)

    lines = run.result.outcome.report_text.splitlines()
    listed = lines[lines.index("  run directories:") + 1 :][:9]
    assert all(line.startswith("    t") for line in listed[:8])
    folder = os.path.commonpath([path.parent for path in _run_directories(run).values()])
    assert listed[8] == f"    ... and 2 more in {folder}"


def test_flag_retention_skips_damaged_state_and_foreign_directories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    flow = SimulateFlow()
    one = _run_directories(_flagged_run(tmp_path, monkeypatch, flow=flow))
    sim_runs = tmp_path / ".booley/build/sim-runs"
    (sim_runs / ".booley-latest-runs.json").write_bytes(b"[1]")  # not a ledger
    identity = {"simulation_record_id": "rec", "work_item_id": "w", "attempt_id": "a"}
    kept = {**identity, "target": "sim", "failed": False, "invocation": str(tmp_path / "gone")}
    strays = {  # directory -> its kept marker
        "rec/test/unowned": kept,  # no attempt marker: not Booley's to remove
        "other/test/misnamed": kept,  # the marker names a record this path does not
        "rec/test/damaged": None,
    }
    for name, document in strays.items():
        (sim_runs / name).mkdir(parents=True)
        text = "{" if document is None else json.dumps(document)
        (sim_runs / name / _KEPT).write_text(text, encoding="utf-8", newline="\n")

    _flagged_run(tmp_path, monkeypatch, flow=flow)

    assert not one["t0"].exists() and not one["t1"].exists()  # no ledger: no previous run
    assert all((sim_runs / name).is_dir() for name in strays)


_WARNED = {
    "added": ("data/sub/new.txt", "added", "t1@1"),
    "changed": ("data/vec.hex", "changed", "t1@1"),
    "removed": ("data/keep.txt", "removed", "t0@1, t1@1"),
}


def _stamped(path: Path, content: bytes) -> None:
    """Write *path* with the current time as its mtime, whatever the file clock's grain."""
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(content)
    os.utime(path)


@pytest.mark.parametrize("case", ["added", "changed", "removed", "one-attempt", "templated"])
def test_a_project_file_changed_through_a_link_warns_naming_its_tests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    _write_flag_project(tmp_path, monkeypatch, "runs/{attempt}" if case == "templated" else None)
    outside = tmp_path.parent / f"{tmp_path.name}-outside"
    outside.mkdir()
    _stamped(tmp_path / "data/keep.txt", b"keep\n")
    (tmp_path / "data/outside").symlink_to(outside, target_is_directory=True)
    (tmp_path / "data/loop").symlink_to("loop")
    _stamped(tmp_path / "__pycache__/old.pyc", b"old")
    report = tmp_path / "data/reports" if case == "changed" else None
    tests = ["t0"] if case == "one-attempt" else ["t0", "t1"]
    walked: list[Path] = []
    real_walk = os.walk

    def spy(top: str | Path, *args: Any, **kwargs: Any) -> Any:
        walked.append(Path(top))
        return real_walk(top, *args, **kwargs)

    def simulate(launch: Launch) -> SubprocessResult:
        run, test = Path(launch.work.run_cwd), launch.tests[0]
        if case != "templated":
            for probe in (
                run / ".git/probe",
                tmp_path / ".booley/probe",
                run / "data/outside/x.txt",
            ):
                probe.write_bytes(b"x")
            _stamped(run / "data/__pycache__/m.pyc", b"x")
            _stamped(run / "__pycache__/m.pyc", b"x")
            (run / "data/vec.hex").read_bytes()
        if test == "t1" and case in {"added", "templated"}:
            _stamped((tmp_path if case == "templated" else run) / "data/sub/new.txt", b"new")
        if test == "t1" and case == "changed":
            _stamped(run / "data/vec.hex", b"changed, longer\n")
        if test == "t0" and case == "removed":
            (run / "data/keep.txt").unlink()
        return PASS_PROCESS

    monkeypatch.setattr(os, "walk", spy)
    run = run_simulation_record_sim(
        tmp_path, monkeypatch, {"sim": tests}, simulate, target="sim", report_dir=report
    )

    assert run.result.exit_code == 0, run.result.outcome.report_text
    lines = [
        line.strip() for line in run.result.outcome.report_text.splitlines() if "warning:" in line
    ]
    data_walks = [top for top in walked if top == tmp_path.resolve() / "data"]
    detail = cast(dict[str, Any], run.result.outcome.detail)["records"]["sim"]
    if case in {"one-attempt", "templated"}:
        assert lines == [] and "warnings" not in detail and data_walks == []
        return
    path, kind, named = _WARNED[case]
    expected = (
        f"Project file {path} was {kind} while the attempts ran; "
        f"written during the attempts of: {named}"
    )
    assert lines == [f"warning: {expected}"]
    assert detail["warnings"] == [expected]
    assert len(data_walks) == 2


def test_an_unlistable_directory_leaves_no_snapshot_to_compare(tmp_path: Path) -> None:
    """A directory that cannot be listed must not make its files look removed."""
    sub = tmp_path / "data/sub"
    sub.mkdir(parents=True)
    (sub / "f.txt").write_bytes(b"x")
    assert project_snapshot(tmp_path, frozenset()) == {
        "data/sub/f.txt": _snapshot_entry(sub / "f.txt")
    }
    assert project_snapshot(tmp_path / "absent", frozenset()) is None
    if running_as_root():
        return
    sub.chmod(0)
    try:
        assert project_snapshot(tmp_path, frozenset()) is None
    finally:
        sub.chmod(0o700)


def _snapshot_entry(path: Path) -> tuple[int, int, int]:
    info = path.lstat()
    return info.st_size, info.st_mtime_ns, info.st_ino


def _install_probe_failure(
    monkeypatch: pytest.MonkeyPatch, sim_runs: Path, exc: BaseException, fail_at: str
) -> tuple[list[Path], Any]:
    leftovers: list[Path] = []
    real_symlink, real_unlink = os.symlink, os.unlink

    def fake_symlink(src: str | Path, dst: str | Path, *args: Any, **kwargs: Any) -> None:
        if fail_at == "symlink":
            raise exc
        link = Path(dst)
        if link.parent.resolve() == sim_runs.resolve():
            link.write_bytes(b"")
            leftovers.append(link)
            return
        real_symlink(src, dst, *args, **kwargs)

    def fake_unlink(path: str | Path, *args: Any, **kwargs: Any) -> None:
        if Path(path).parent.resolve() == sim_runs.resolve():
            raise exc
        real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(os, "symlink", fake_symlink)
    if fail_at == "unlink":
        monkeypatch.setattr(os, "unlink", fake_unlink)
    return leftovers, real_unlink


@pytest.mark.parametrize(
    ("run_cwd", "exc", "fail_at"),
    [
        pytest.param(None, PermissionError("symlink denied"), "symlink", id="unset-oserror"),
        pytest.param(
            "tests/work", OSError("operation not supported"), "symlink", id="literal-oserror"
        ),
        pytest.param(
            None, NotImplementedError("symlinks unsupported"), "symlink", id="unset-notimplemented"
        ),
        pytest.param(None, PermissionError("unlink denied"), "unlink", id="unset-unlink-error"),
    ],
)
def test_flag_falls_back_to_shared_run_directory_when_symlinks_fail(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    run_cwd: str | None,
    exc: BaseException,
    fail_at: str,
) -> None:
    announced = announced_attempts(monkeypatch)
    _write_flag_project(tmp_path, monkeypatch, run_cwd, require_links=False)
    sim_runs = tmp_path / ".booley/build/sim-runs"
    leftovers, real_unlink = _install_probe_failure(monkeypatch, sim_runs, exc, fail_at)
    seen: list[Path] = []

    def simulate(launch: Launch) -> SubprocessResult:
        run_dir = Path(launch.work.run_cwd).resolve()
        seen.append(run_dir)
        (run_dir / f"{launch.tests[0]}.out").write_bytes(launch.tests[0].encode())
        return PASS_PROCESS

    try:
        run = run_simulation_record_sim(
            tmp_path, monkeypatch, {"sim": ["t0", "t1"]}, simulate, target="sim"
        )
    finally:
        for path in leftovers:
            if os.path.lexists(path):
                real_unlink(path)

    assert run.result.exit_code == 0, run.result.outcome.report_text
    expected_dir = (tmp_path / (run_cwd or ".")).resolve()
    assert seen == [expected_dir, expected_dir]
    assert (expected_dir / "t0.out").read_bytes() == b"t0" and (
        expected_dir / "t1.out"
    ).read_bytes() == b"t1"
    attempts = [attempt["run_directory"] for attempt in announced]
    assert (
        len(attempts) == 2
        and all(not a["owned"] for a in attempts)
        and len({a["collision_key"] for a in attempts}) == 1
    )
    assert _workload(tmp_path / "reports")["run_cwd"] == {
        "configured": run_cwd or ".",
        "kind": "literal",
        "placeholders": [],
    }
    warnings = cast(dict[str, Any], run.result.outcome.detail)["records"]["sim"]["warnings"]
    assert len(warnings) == 1 and str(exc) in warnings[0]
    assert (f"{run_cwd!r}" if run_cwd else "the Project Root") in warnings[0]
    assert run.result.outcome.report_text.count("warning:") == 1
    assert f"warning: {warnings[0]}" in run.result.outcome.report_text
    if fail_at == "symlink":
        assert not os.path.lexists(sim_runs)


def test_probe_retries_when_concurrent_probe_removes_sim_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_flag_project(tmp_path, monkeypatch, None)
    sim_runs = tmp_path / ".booley/build/sim-runs"
    probes, raced, real_symlink = [], False, os.symlink

    def racing_symlink(src: str | Path, dst: str | Path, *args: Any, **kwargs: Any) -> None:
        nonlocal raced
        link = Path(dst)
        if link.parent.resolve() == sim_runs.resolve():
            probes.append(link)
            if not raced:
                raced = True
                sim_runs.rmdir()
        real_symlink(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "symlink", racing_symlink)
    run = run_simulation_record_sim(
        tmp_path, monkeypatch, {"sim": ["t0"]}, PASS_PROCESS, target="sim"
    )

    assert run.result.exit_code == 0, run.result.outcome.report_text
    assert raced and len(probes) == 2 and not any(os.path.lexists(p) for p in probes)
    assert _workload(tmp_path / "reports")["run_cwd"]["kind"] == "own"
    assert "warning:" not in run.result.outcome.report_text
    assert "warnings" not in cast(dict[str, Any], run.result.outcome.detail)["records"]["sim"]


@pytest.mark.parametrize(
    "run_cwd", [pytest.param("runs/{attempt}", id="templated"), pytest.param("abs", id="absolute")]
)
def test_no_symlink_probe_for_non_view_run_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, run_cwd: str
) -> None:
    isolate_git(tmp_path, monkeypatch)
    init_repo(tmp_path)
    (tmp_path / "tracked.txt").write_bytes(b"x\n")
    commit_all(tmp_path)
    if run_cwd == "abs":
        (tmp_path / "abs-work").mkdir()
        effective = (tmp_path / "abs-work").as_posix()
    else:
        effective = run_cwd
    toml = f'[flows.sim]\nrun_cwd = "{effective}"\n'

    def forbid_symlink(_src: str | Path, dst: str | Path, *_args: Any, **_kwargs: Any) -> None:
        raise AssertionError(f"unexpected symlink call: {dst}")

    monkeypatch.setattr(os, "symlink", forbid_symlink)
    run = run_simulation_record_sim(
        tmp_path,
        monkeypatch,
        {"sim": ["t0"]},
        PASS_PROCESS,
        target="sim",
        files={".booley/config/booley.toml": toml},
    )

    assert run.result.exit_code == 0, run.result.outcome.report_text
    assert "warning:" not in run.result.outcome.report_text
    expected_kind = "templated" if run_cwd == "runs/{attempt}" else "literal"
    assert _workload(tmp_path / "reports")["run_cwd"]["kind"] == expected_kind


@pytest.mark.parametrize("marker_location", ["checkout", "runtime-env"])
def test_commit_export_builds_run_view_with_git_refused_on_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, marker_location: str
) -> None:
    """Clean commit exports (booley measure / baseline) build Run Views without calling git."""
    from booley.core import booley_dir_parts
    from booley.core.booley_dir import BooleyPaths
    from booley.flows.sim.record.own_run_directory import OwnRunDirectory
    from booley.measurement.environment import write_git_refusal

    require_symlinks(tmp_path)
    checkout = tmp_path / "export"
    (checkout / ".booley").mkdir(parents=True)
    (checkout / "README.md").write_bytes(b"exported\n")
    if marker_location == "checkout":
        marker = BooleyPaths.for_checkout(checkout).build_path(
            booley_dir_parts.COMMIT_EXPORT_MARKER
        )
        marker.touch(exist_ok=True)
    else:
        runtime_dir = tmp_path / "scratch-runtime"
        runtime_dir.mkdir()
        (runtime_dir / "commit-export").touch()
        monkeypatch.setenv("BOOLEY_RUNTIME_DIR", str(runtime_dir))
    refusal_bin = tmp_path / "refusal-bin"
    refusal_bin.mkdir()
    write_git_refusal(refusal_bin)
    monkeypatch.setenv("PATH", f"{refusal_bin}{os.pathsep}{os.environ.get('PATH', '')}")

    view_dir = tmp_path / "run-view"
    view_dir.mkdir()
    OwnRunDirectory(
        directory=view_dir, project_root=checkout, booley_dir=checkout / ".booley"
    ).build()

    assert (view_dir / "README.md").is_symlink()
    assert (view_dir / "README.md").read_bytes() == b"exported\n"


def test_dry_run_surfaces_symlink_fallback_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_flag_project(tmp_path, monkeypatch, None, require_links=False)
    _install_probe_failure(
        monkeypatch,
        tmp_path / ".booley/build/sim-runs",
        PermissionError("symlink denied"),
        "symlink",
    )
    run = run_simulation_record_sim(
        tmp_path, monkeypatch, {"sim": ["t0"]}, PASS_PROCESS, target="sim", dry_run=True
    )

    assert run.result.exit_code == 0, run.result.outcome.report_text
    preview = cast(dict[str, Any], run.result.outcome.detail)["record_preview"][0]
    assert len(preview["warnings"]) == 1 and "symlink denied" in preview["warnings"][0]
    assert f"  warning: {preview['warnings'][0]}" in run.result.outcome.report_text


def _copyto_sim_core() -> str:
    return (
        "CAPI=2:\n"
        "name: acme:demo:sim:1.0.0\n"
        "filesets:\n"
        "  rtl:\n"
        "    files:\n"
        "      - src/top.sv\n"
        "    file_type: systemVerilogSource\n"
        "  data:\n"
        "    files:\n"
        "      - src/firmware.hex: {copyto: firmware.hex}\n"
        "    file_type: user\n"
        "targets:\n"
        "  sim:\n"
        "    default_tool: verilator\n"
        "    filesets: [rtl, data]\n"
        "    toplevel: top\n"
    )


def _plant_stale_ledger(booley_dir: Path, run_dir: Path, target_file: Path) -> None:
    """Plant a v2 stale ledger record matching *target_file* inode plus a corrupt JSON file."""
    ledger_dir = booley_dir / "build" / "staged-runtime-inputs"
    ledger_dir.mkdir(parents=True, exist_ok=True)
    st = target_file.lstat()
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
                "path": target_file.name,
                "kind": "file",
                "identity": "0" * 64,
                "created": [st.st_dev, st.st_ino],
            }
        ],
    }
    (ledger_dir / "stale.json").write_bytes(json.dumps(record).encode("utf-8"))
    (ledger_dir / "stale.lock").write_bytes(b"")
    (ledger_dir / "corrupt.json").write_bytes(b"{not valid json")


@pytest.mark.parametrize("run_cwd", [None, "tests/work"], ids=["unset", "relative"])
def test_symlink_fallback_stages_copyto_inputs_without_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, run_cwd: str | None
) -> None:
    """ADR 0101 fallback stages copyto inputs in the shared directory without a ledger."""
    isolate_git(tmp_path, monkeypatch)
    init_repo(tmp_path)
    write_sim_preview_project(tmp_path, {"sim": ["t0"]})
    (tmp_path / "src").mkdir()
    (tmp_path / "src/top.sv").write_bytes(b"module top; endmodule\n")
    (tmp_path / "src/firmware.hex").write_bytes(b"staged\n")
    (tmp_path / "sim.core").write_bytes(_copyto_sim_core().encode("utf-8"))
    if run_cwd is not None:
        (tmp_path / run_cwd).mkdir(parents=True)
        (tmp_path / run_cwd / ".keep").write_bytes(b"")
    (tmp_path / ".gitignore").write_bytes(b".booley/\nreports/\n")
    commit_all(tmp_path)
    _install_probe_failure(
        monkeypatch,
        tmp_path / ".booley/build/sim-runs",
        PermissionError("symlink denied"),
        "symlink",
    )
    observed: list[tuple[Path, bytes, bool, bool, bool]] = []
    ledger_dir = tmp_path / ".booley/.runtime/staged-runtime-inputs"

    def simulate(launch: Launch) -> SubprocessResult:
        run_dir = Path(launch.work.run_cwd).resolve()
        staged = run_dir / "firmware.hex"
        observed.append(
            (
                run_dir,
                staged.read_bytes(),
                staged.is_symlink(),
                ledger_dir.exists(),
                getattr(launch.work, "stream_declared_traces", True),
            )
        )
        return PASS_PROCESS

    booley_toml = f'[flows.sim]\nrun_cwd = "{run_cwd}"\n' if run_cwd else ""
    run = run_simulation_record_sim(
        tmp_path,
        monkeypatch,
        {"sim": ["t0"]},
        simulate,
        target="sim",
        files={"sim.core": _copyto_sim_core(), ".booley/config/booley.toml": booley_toml},
    )

    assert run.result.exit_code == 0, run.result.outcome.report_text
    expected_cwd = (tmp_path / run_cwd if run_cwd else tmp_path).resolve()
    assert observed == [(expected_cwd, b"staged\n", False, False, False)]
    assert not (expected_cwd / "firmware.hex").exists()
    assert not ledger_dir.exists()
    assert git(tmp_path, "status", "--porcelain") == ""


def test_stale_ledger_file_from_older_version_does_not_break_sim_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stale v2 ledger and corrupt files under .runtime/staged-runtime-inputs are ignored."""
    isolate_git(tmp_path, monkeypatch)
    init_repo(tmp_path)
    (tmp_path / "src").mkdir()
    (tmp_path / "src/top.sv").write_bytes(b"module top; endmodule\n")
    (tmp_path / "src/firmware.hex").write_bytes(b"staged\n")
    existing = tmp_path / "firmware.hex"
    existing.write_bytes(b"staged\n")
    (tmp_path / ".gitignore").write_bytes(b".booley/\nreports/\n")
    commit_all(tmp_path)
    _plant_stale_ledger(tmp_path / ".booley", tmp_path, existing)
    _install_probe_failure(
        monkeypatch,
        tmp_path / ".booley/build/sim-runs",
        PermissionError("symlink denied"),
        "symlink",
    )

    run = run_simulation_record_sim(
        tmp_path,
        monkeypatch,
        {"sim": ["t0"]},
        PASS_PROCESS,
        target="sim",
        files={"sim.core": _copyto_sim_core()},
    )

    assert run.result.exit_code == 0, run.result.outcome.report_text
    assert existing.read_bytes() == b"staged\n"


@pytest.mark.parametrize(
    "run_cwd", [None, "tests/work", "runs/{attempt}"], ids=["unset", "relative", "placeholder"]
)
def test_owned_run_view_enables_declared_trace_streaming_and_keeps_git_clean(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, run_cwd: str | None
) -> None:
    """Owned Run Views and templated run_cwd enable declared trace streaming with clean git."""
    if run_cwd != "runs/{attempt}":
        require_symlinks(tmp_path)
    isolate_git(tmp_path, monkeypatch)
    init_repo(tmp_path)
    write_sim_preview_project(tmp_path, {"sim": ["t0"]})
    (tmp_path / "src").mkdir()
    (tmp_path / "src/top.sv").write_bytes(b"module top; endmodule\n")
    (tmp_path / "src/firmware.hex").write_bytes(b"staged\n")
    (tmp_path / "sim.core").write_bytes(_copyto_sim_core().encode("utf-8"))
    if run_cwd == "tests/work":
        (tmp_path / run_cwd).mkdir(parents=True)
        (tmp_path / run_cwd / ".keep").write_bytes(b"")
    (tmp_path / ".gitignore").write_bytes(b".booley/\nreports/\n")
    commit_all(tmp_path)
    observed: list[tuple[bool, bytes]] = []

    def simulate(launch: Launch) -> SubprocessResult:
        staged = Path(launch.work.run_cwd) / "firmware.hex"
        observed.append(
            (getattr(launch.work, "stream_declared_traces", False), staged.read_bytes())
        )
        trace_path = Path(launch.work.work_dir) / "trace.fst"
        trace_path.write_bytes(b"fst")
        return SubprocessResult(
            0, f"{PASS_PROCESS.stdout}TRACE_OK: {trace_path}\n", "", False, PASS_PROCESS.duration_s
        )

    booley_toml = f'[flows.sim]\nrun_cwd = "{run_cwd}"\n' if run_cwd else ""
    run = run_simulation_record_sim(
        tmp_path,
        monkeypatch,
        {"sim": ["t0"]},
        simulate,
        target="sim",
        trace=True,
        files={"sim.core": _copyto_sim_core(), ".booley/config/booley.toml": booley_toml},
    )

    assert run.result.exit_code == 0, run.result.outcome.report_text
    assert observed == [(True, b"staged\n")]
    assert git(tmp_path, "status", "--porcelain") == ""


def test_resume_literal_run_cwd_with_copyto_inputs_cleans_or_refuses_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Resuming a pre-change literal-run_cwd record with copyto refuses conflicts and cleans up."""
    isolate_git(tmp_path, monkeypatch)
    init_repo(tmp_path)
    write_sim_preview_project(tmp_path, {"sim": ["t0", "t1"]})
    (tmp_path / "src").mkdir()
    (tmp_path / "src/top.sv").write_bytes(b"module top; endmodule\n")
    (tmp_path / "src/firmware.hex").write_bytes(b"staged\n")
    (tmp_path / "sim.core").write_bytes(_copyto_sim_core().encode("utf-8"))
    (tmp_path / ".gitignore").write_bytes(b".booley/\nreports/\n")
    commit_all(tmp_path)
    _install_probe_failure(
        monkeypatch,
        tmp_path / ".booley/build/sim-runs",
        PermissionError("symlink denied"),
        "symlink",
    )

    def interrupt(launch: Launch) -> SubprocessResult:
        if launch.tests == ("t1",):
            raise KeyboardInterrupt("interrupted at t1")
        return PASS_PROCESS

    with pytest.raises(KeyboardInterrupt):
        run_simulation_record_sim(
            tmp_path,
            monkeypatch,
            {"sim": ["t0", "t1"]},
            interrupt,
            target="sim",
            files={"sim.core": _copyto_sim_core()},
        )
    (manifest,) = (tmp_path / "reports").rglob("simulation.json")
    assert (
        json.loads(manifest.read_bytes())["checkpoint"]["workload"]["run_cwd"]["kind"] == "literal"
    )

    conflict = tmp_path / "firmware.hex"
    conflict.write_bytes(b"user-owned\n")
    failed = run_simulation_record_sim(
        tmp_path,
        monkeypatch,
        {"sim": ["t0", "t1"]},
        PASS_PROCESS,
        files={"sim.core": _copyto_sim_core()},
        resume_from=manifest,
    )
    assert failed.result.exit_code != 0
    assert "conflicts with an existing path" in failed.result.outcome.report_text
    assert conflict.read_bytes() == b"user-owned\n"

    conflict.unlink()
    resumed = run_simulation_record_sim(
        tmp_path,
        monkeypatch,
        {"sim": ["t0", "t1"]},
        PASS_PROCESS,
        files={"sim.core": _copyto_sim_core()},
        resume_from=manifest,
    )
    assert resumed.result.exit_code == 0, resumed.result.outcome.report_text
    assert not conflict.exists()
    assert git(tmp_path, "status", "--porcelain") == ""
