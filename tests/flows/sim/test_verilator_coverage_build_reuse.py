"""Native-coverage build reuse through the unpatched key and read-closure path.

``VerilatorCoverageExecution.build`` runs end to end: the real launcher
patch, real FuseSoC/Edalize preparation (stock flow-API ``Makefile`` plus
``.vc``), the real ``make`` build stage, and the production
``SimulationBuildSession`` reuse key (stock-recipe check, toolchain identity,
environment digest) and read closure (``build_reuse.collect_read_closure`` /
``verify_read_closure``). Nothing in the session is patched. Only the Verilator
toolchain is fake: the one from the Simulation engine reuse tests, whose
image prints the marker word (``OLD``/``NEW``) of the source it was built
from, so launching a stale image is visible.
"""

from __future__ import annotations

import io
import itertools
import json
import os
import re
import shlex
import subprocess
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
import yaml

from booley.core.file_lock import LockContentionError, acquire_file_lock
from booley.flows.base import SubprocessResult
from booley.flows.sim import build_reuse
from booley.flows.sim.build_session import SimulationBuildSlotError, simulation_build_slot
from booley.flows.sim.execution.contract import SimulationOptions
from booley.flows.sim.execution.engine import SimulationExecution
from booley.flows.sim.verilator_coverage import (
    PINNED_VERILATOR,
    VERILATOR_COVERAGE_INSTRUMENTATION,
    CoverageTarget,
    SelectedCoverageRun,
    SimulationBuildRequest,
    SimulationBuildResult,
    SimulationBuildVariant,
    SimulationRunRequest,
)
from booley.flows.sim.verilator_coverage_execution import VerilatorCoverageExecution
from booley.flows.terminal_progress import TerminalProgress
from booley.runtime import resource_history
from booley.targets.catalog import TargetCatalog
from booley.targets.domain import TargetHandle
from tests.canned_process_support import measured_flow
from tests.flows.sim import test_verilator_build_reuse_engine as engine
from tests.flows.sim.test_execution_engine import _project_bytes
from tests.fusesoc_test_support import is_fusesoc_command
from tests.time_budget import hang_guard_s, scaled

_ADAPTER_MODULE = "booley.flows.sim.backends.verilator"
_HIT = "verified Simulation build reuse"
_PLAIN = SimulationBuildVariant(trace=False, coverage=True)
_TRACED = SimulationBuildVariant(trace=True, coverage=True)


class _Invoker:
    """Run commands for real, answer the collector probe, record builds and launches."""

    def __init__(self, project: Path) -> None:
        source_root = Path(__file__).resolve().parents[3] / "src"
        self._cwd = project
        self._python_path = os.pathsep.join(
            part for part in (str(source_root), os.environ.get("PYTHONPATH", "")) if part
        )
        self.builds = 0
        self.launches: list[str] = []
        # Stands in for the compiler's answer to a build stage.
        self.build_stage: Callable[[str], SubprocessResult] | None = None
        self.after_setup: Callable[[], None] | None = None

    def __call__(
        self, command: list[str], *, timeout: int, cwd: Path | None = None
    ) -> SubprocessResult:
        if command == ["verilator", "--version"]:
            return SubprocessResult(
                returncode=0,
                stdout=f"Verilator {PINNED_VERILATOR.tag.removeprefix('v')} 2026-09-05\n",
            )
        if self.build_stage is not None and "BOOLEY_BUILD_STAGE" in command[-1]:
            return self.build_stage(command[-1])
        started = time.monotonic()
        result = subprocess.run(
            command,
            cwd=cwd or self._cwd,
            env={**os.environ, "PYTHONPATH": self._python_path},
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        self.builds += "BOOLEY_BUILD_STAGE" in command[-1]
        if _ADAPTER_MODULE in command[-1]:
            self.launches.append(result.stdout)
        if self.after_setup is not None and is_fusesoc_command(command):
            self.after_setup()
        return SubprocessResult(
            returncode=result.returncode,
            stdout=result.stdout,
            stderr=result.stderr,
            duration_s=time.monotonic() - started,
        )


@pytest.fixture
def coverage_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Install the fake toolchain on PATH and return the Project Root."""
    pytest.importorskip("fusesoc")
    pytest.importorskip("edalize")
    verilator_bin = engine._write_fake_verilator(tmp_path)
    path = os.pathsep.join((str(verilator_bin), str(tmp_path / "toolbin"), os.environ["PATH"]))
    monkeypatch.setenv("PATH", path)
    monkeypatch.setenv("BOOLEY_SANDBOX_IMAGE_ID", "sha256:test-sandbox-image")
    engine._clear_ambient_toolchain_env(monkeypatch)
    # The fake installation is written moments before the first build; the
    # production race guard would (correctly) refuse to trust its files.
    monkeypatch.setattr(build_reuse, "RACE_MARGIN_NS", 0)
    project = engine._write_project(tmp_path)
    (tmp_path / "BOOLEY-SOURCE.txt").write_text(
        f"release={PINNED_VERILATOR.tag}\nsource_revision={PINNED_VERILATOR.commit}\n",
        encoding="utf-8",
    )
    return project


def _handle(project: Path) -> TargetHandle:
    return TargetCatalog.build(project).select("sim", for_flow="sim")


def _execution(
    project: Path,
    invoker: _Invoker,
    *,
    pre_sim_commands: tuple[str, ...] = (),
    build_timeout_ms: int | None = None,
) -> VerilatorCoverageExecution:
    return VerilatorCoverageExecution(
        _handle(project),
        invoke=invoker,
        options=SimulationOptions(
            timeout_ms=hang_guard_s() * 1000, build_timeout_ms=build_timeout_ms
        ),
        provenance_path=project.parent / "BOOLEY-SOURCE.txt",
        pre_sim_commands=pre_sim_commands,
    )


def _target(project: Path) -> CoverageTarget:
    handle = _handle(project)
    return CoverageTarget(handle.identity, handle.selector, "tb", "hdl_testbench", ())


def _build(
    execution: VerilatorCoverageExecution, project: Path, variant: SimulationBuildVariant = _PLAIN
) -> SimulationBuildResult:
    result = execution.build(
        SimulationBuildRequest(_target(project), variant, VERILATOR_COVERAGE_INSTRUMENTATION)
    )
    assert result.success, result.output
    return result


def _run_request(project: Path) -> SimulationRunRequest:
    raw_path = project.parent / "artifacts" / "raw.dat"
    return SimulationRunRequest(
        target=_target(project),
        test=SelectedCoverageRun("smoke"),
        run_id="run:001:smoke",
        raw_path=raw_path,
        hook_evidence_path=None,
        trace=False,
        argv_suffix=(f"+verilator+coverage+file+{raw_path}",),
        environment={"BOOLEY_COVERAGE_RUN_ID": "run:001:smoke"},
    )


def _current_build_root(project: Path, variant: SimulationBuildVariant) -> Path:
    slot = simulation_build_slot(_handle(project), variant.name)
    pointer = json.loads((slot / "current.json").read_text(encoding="utf-8"))
    return slot / "g" / pointer["generation"] / pointer["build_root"]


def _manifest(project: Path, variant: SimulationBuildVariant) -> dict[str, object]:
    path = _current_build_root(project, variant) / ".booley-build-manifest.json"
    return json.loads(path.read_text(encoding="utf-8"))


def test_unchanged_coverage_target_reuses_its_verified_image(coverage_env: Path) -> None:
    invoker = _Invoker(coverage_env)
    execution = _execution(coverage_env, invoker)
    first = _build(execution, coverage_env)
    first_root, first_artifacts = execution.authenticated_image()
    assert _HIT not in first.output
    manifest = _manifest(coverage_env, _PLAIN)
    assert manifest["reusable"] is True, manifest["reason"]
    closure = manifest["read_closure"]
    assert isinstance(closure, dict)
    assert any(key.endswith("rtl/tb.sv") for key in closure)
    assert any(key.endswith("inc/defs.svh") for key in closure)
    assert any(key.endswith("dpi/helper.cpp") for key in closure)

    with execution.retaining_build_lease():
        second = _build(execution, coverage_env)
        run = execution.run(_run_request(coverage_env))

    assert _HIT in second.output
    assert invoker.builds == 1
    root, artifacts = execution.authenticated_image()
    assert root == first_root
    assert artifacts == first_artifacts
    assert len(list(root.parent.parent.iterdir())) == 1  # unused candidate discarded
    assert run.verdict == "pass", run.output
    assert len(invoker.launches) == 1 and "IMAGE=OLD" in invoker.launches[0]


def test_a_pinned_coverage_generation_is_reused_read_only(coverage_env: Path) -> None:
    invoker = _Invoker(coverage_env)
    execution = _execution(coverage_env, invoker)
    holder = coverage_env.parent / "record"
    holder.mkdir()
    _build(execution, coverage_env)
    with execution.retaining_build_lease():
        _build(execution, coverage_env)
        identity = execution.pin_generation(holder)
    slot = simulation_build_slot(_handle(coverage_env), _PLAIN.name)
    generation = slot / "g" / identity["generation"]
    before = engine._tree_state(generation)

    with execution.retaining_build_lease():
        second = _build(execution, coverage_env)

    assert _HIT in second.output
    assert invoker.builds == 1
    # The reuse hit wrote nothing into the pinned generation, which stays read-only.
    assert engine._tree_state(generation) == before
    if os.name != "nt":
        assert not generation.stat().st_mode & 0o222


def _build_plain(project: Path, invoker: _Invoker, *, trace: bool = False) -> bool:
    """Build the Target without coverage; return whether it reused a build."""
    execution = SimulationExecution(invoke=invoker, options=SimulationOptions(trace=trace))
    with execution.ordinary_group(_handle(project), ()) as group:
        build = group.compile()
    assert build.passed, build.output
    return build.reason == _HIT


class _Stages(TerminalProgress):
    """Terminal progress that also records every stage it is told about."""

    def __init__(self, directory: Path) -> None:
        super().__init__("sim", "sim", directory, stream=io.StringIO())
        self.stages: list[str] = []

    def stage_changed(self, stage: str, *, target: str | None = None) -> None:
        self.stages.append(stage)
        super().stage_changed(stage, target=target)

    def of(self, action: Callable[[], object]) -> list[str]:
        """The stages *action* announces."""
        start = len(self.stages)
        action()
        return self.stages[start:]


def test_coverage_variants_each_reuse_their_own_slot(coverage_env: Path) -> None:
    invoker = _Invoker(coverage_env)
    execution = _execution(coverage_env, invoker, pre_sim_commands=("true",))
    progress = _Stages(coverage_env.parent / "progress")
    results: list[SimulationBuildResult] = []
    roots: list[Path] = []
    plain_hits: list[bool] = []

    def cover(variant: SimulationBuildVariant) -> None:
        results.append(_build(execution, coverage_env, variant))
        roots.append(execution.authenticated_image()[0])

    def plain() -> None:
        plain_hits.append(_build_plain(coverage_env, invoker))

    with progress.installed():
        first = [progress.of(lambda v=variant: cover(v)) for variant in (_PLAIN, _TRACED)]
        # A plain build of the Target shares no slot with either coverage build.
        fresh = progress.of(plain)
        assert first == [fresh, fresh]
        assert not [stage for stage in progress.stages if stage.startswith("coverage: ")]
        reused = progress.of(plain)
        assert progress.of(lambda: cover(_PLAIN)) == reused
        with execution.retaining_build_lease():
            assert progress.of(lambda: cover(_TRACED)) == reused
            run_stages = progress.of(
                lambda: results.append(execution.run(_run_request(coverage_env)))
            )

    run = results.pop()
    # As in a plain run, a traced pass whose fake simulator writes no waveform is inconclusive.
    assert run.verdict == "inconclusive", run.output
    assert "Pre-Sim Commands: smoke" in run_stages
    assert not [stage for stage in progress.stages if stage.startswith("coverage: ")]
    assert plain_hits == [False, True]
    assert invoker.builds == 3
    assert progress.stages.count("verified build reuse") == 3
    assert [_HIT in result.output for result in results] == [False, False, True, True]
    assert roots[2] == roots[0] and roots[3] == roots[1]
    handle = _handle(coverage_env)
    plain_slot = simulation_build_slot(handle, _PLAIN.name)
    traced_slot = simulation_build_slot(handle, _TRACED.name)
    assert plain_slot != traced_slot
    assert roots[0].is_relative_to(plain_slot) and roots[1].is_relative_to(traced_slot)
    assert _current_build_root(coverage_env, _PLAIN) == roots[0]
    assert _current_build_root(coverage_env, _TRACED) == roots[1]


def test_coverage_build_records_its_setup_as_sim_prepare(
    coverage_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Coverage planning runs no FuseSoC setup, so the build's setup is no repeat."""
    booley_dir = coverage_env / ".booley"
    monkeypatch.setenv("BOOLEY_DIR", str(booley_dir))
    invoker = _Invoker(coverage_env)
    flow = measured_flow(coverage_env)

    def measured(command: list[str], *, timeout: int, cwd: Path | None = None):
        if command == ["verilator", "--version"]:
            return invoker(command, timeout=timeout)
        return flow._execute_boundary(command, timeout=timeout, cwd=cwd or coverage_env)

    _build(_execution(coverage_env, measured), coverage_env)

    records = resource_history.load_records(booley_dir)
    assert [r["key"]["phase"] for r in records] == ["sim_prepare", "sim_build"]


@contextmanager
def _held_lease(slot: Path) -> Iterator[None]:
    """Hold a build slot as another Job would."""
    slot.mkdir(parents=True, exist_ok=True)
    with (slot / "lease.lock").open("a+", encoding="utf-8") as holder:
        acquire_file_lock(holder)
        yield


def _tokenless(text: str) -> str:
    return re.sub(r"token=[0-9a-f]+", "token=T", text)


def _canned_build_stage(case: str, script: str) -> SubprocessResult:
    if case == "timeout":
        stdout = "z" * 2_000 + "\nlast line before kill\n"
        return SubprocessResult(returncode=-9, stdout=stdout, timed_out=True)
    token = re.search(r"token=([0-9a-f]+)", script)
    assert token is not None
    stdout = f"%Error: rtl/tb.sv:1:8: bad\nBOOLEY_BUILD_STAGE token={token[1]} rc=1\n"
    return SubprocessResult(returncode=1, stdout=stdout)


def _provoke(case: str, invoker: _Invoker, project: Path) -> None:
    """Arrange for the next builds to fail as *case*; a busy slot is held by the test."""
    if case in ("compile-error", "timeout"):
        invoker.build_stage = lambda script: _canned_build_stage(case, script)
    if case == "changed-input":
        edits = itertools.count()
        source = project / "rtl" / "tb.sv"
        invoker.after_setup = lambda: source.write_text(
            f"module tb; // edit {next(edits)}\nendmodule\n", encoding="utf-8"
        )


@pytest.mark.parametrize("case", ["compile-error", "timeout", "busy-slot", "changed-input"])
def test_coverage_build_failure_matches_the_plain_run(coverage_env: Path, case: str) -> None:
    invoker = _Invoker(coverage_env)
    build_timeout_ms = 1000 if case == "busy-slot" else None
    execution = _execution(coverage_env, invoker, build_timeout_ms=build_timeout_ms)
    options = SimulationOptions(build_timeout_ms=build_timeout_ms)
    plain = SimulationExecution(invoke=invoker, options=options)
    handle = _handle(coverage_env)
    plain_slot, coverage_slot = (simulation_build_slot(handle, v) for v in ("", "coverage"))
    _provoke(case, invoker, coverage_env)

    def plain_build():
        with plain.ordinary_group(handle, ()) as group:
            assert not group.compile().passed
            return group.finish_build_failure()

    def coverage_build() -> SimulationBuildResult:
        return execution.build(
            SimulationBuildRequest(
                _target(coverage_env), _PLAIN, VERILATOR_COVERAGE_INSTRUMENTATION
            )
        )

    if case == "busy-slot":
        with _held_lease(plain_slot), pytest.raises(SimulationBuildSlotError) as refused:
            plain_build()
        with _held_lease(coverage_slot):
            started = time.monotonic()
            build = coverage_build()
            # The configured 1 s wait, not a longer fixed one (#4843).
            assert time.monotonic() - started < scaled(30)
    elif case == "changed-input":
        with pytest.raises(SimulationBuildSlotError) as refused:
            plain_build()
        build = coverage_build()
    else:
        outcome = plain_build()
        build = coverage_build()

    assert build.success is False
    if case in ("busy-slot", "changed-input"):
        # The plain run raises this text with no design verdict.
        message = str(refused.value).replace(str(plain_slot), str(coverage_slot))
        assert (build.output, build.infrastructure_error) == (message, True)
        assert ("busy for 1s" if case == "busy-slot" else "changed during setup") in message
        return
    failure = outcome.infrastructure_failure
    assert build.infrastructure_error is (failure is not None) is (case == "timeout")
    if failure is None:
        assert _tokenless(build.output) == _tokenless(outcome.tests[0].error_tail)
        assert build.reason == ""
    else:
        assert (build.output, build.reason) == (failure.detail, failure.message)
        assert build.output.splitlines()[0] == build.reason
        assert len(build.output) < 1_000


def test_killed_compiler_with_a_passing_record_authorizes_no_image(coverage_env: Path) -> None:
    def killed_after_record(script: str) -> SubprocessResult:
        token = re.search(r"token=([0-9a-f]+)", script)
        assert token is not None
        stdout = f"BOOLEY_BUILD_STAGE token={token[1]} rc=0\n"
        return SubprocessResult(returncode=-9, stdout=stdout, timed_out=True)

    invoker = _Invoker(coverage_env)
    invoker.build_stage = killed_after_record

    build = _execution(coverage_env, invoker).build(
        SimulationBuildRequest(_target(coverage_env), _PLAIN, VERILATOR_COVERAGE_INSTRUMENTATION)
    )

    assert (build.success, build.infrastructure_error) == (False, True)
    assert build.output == "successful build has no authenticated image"


def test_pre_sim_change_to_the_core_is_refused(coverage_env: Path) -> None:
    core = coverage_env / "demo.core"
    invoker = _Invoker(coverage_env)
    command = f"echo '# changed' >> {shlex.quote(str(core))}"
    execution = _execution(coverage_env, invoker, pre_sim_commands=(command,))

    with execution.retaining_build_lease():
        _build(execution, coverage_env)
        run = execution.run(_run_request(coverage_env))

    assert (run.verdict, run.infrastructure_error) == ("inconclusive", True), run.output
    assert "Project compile inputs changed during Pre-Sim Commands" in run.output
    assert invoker.launches == []


@pytest.mark.parametrize(
    ("name", "text", "marker"),
    [
        ("rtl/tb.sv", '`include "defs.svh"\nmodule tb; // NEW\nendmodule\n', "IMAGE=NEW"),
        ("inc/defs.svh", "// DEFS v2\n", "DEFS v2"),
        ("dpi/helper.cpp", "// HELPER v2\n", "HELPER v2"),
    ],
    ids=["rtl", "included-header", "dpi-source"],
)
def test_coverage_source_edit_rebuilds_and_never_launches_old_image(
    coverage_env: Path, name: str, text: str, marker: str
) -> None:
    invoker = _Invoker(coverage_env)
    execution = _execution(coverage_env, invoker)
    _build(execution, coverage_env)
    old_root = execution.authenticated_image()[0]
    engine._edit_keeping_mtime(coverage_env / name, text)

    with execution.retaining_build_lease():
        rebuilt = _build(execution, coverage_env)
        new_root, artifacts = execution.authenticated_image()
        run = execution.run(_run_request(coverage_env))

    assert _HIT not in rebuilt.output
    assert invoker.builds == 2
    assert new_root != old_root
    assert marker in artifacts[0].read_text(encoding="utf-8")
    assert run.verdict == "pass", run.output
    assert len(invoker.launches) == 1 and marker in invoker.launches[0]
    assert _current_build_root(coverage_env, _PLAIN) == new_root


@pytest.mark.parametrize("tampered", ["header", "image"])
def test_tampered_retained_read_closure_file_rebuilds(coverage_env: Path, tampered: str) -> None:
    invoker = _Invoker(coverage_env)
    execution = _execution(coverage_env, invoker)
    _build(execution, coverage_env)
    old_root, artifacts = execution.authenticated_image()
    # A generated header lies outside the staged-input snapshot; only the
    # read closure recorded from the dependency files can notice the edit.
    target = old_root / "Vtb.h" if tampered == "header" else artifacts[0]
    target.write_text("// tampered retained file\n", encoding="utf-8")

    rebuilt = _build(execution, coverage_env)

    assert _HIT not in rebuilt.output
    assert invoker.builds == 2
    assert execution.authenticated_image()[0] != old_root


@pytest.mark.parametrize("variant", [_PLAIN, _TRACED], ids=["plain", "traced"])
def test_reused_coverage_image_is_rebuilt_after_a_source_edit(
    coverage_env: Path, variant: SimulationBuildVariant
) -> None:
    """AC2: a coverage build is reused, and a source edit rebuilds it."""
    invoker = _Invoker(coverage_env)
    execution = _execution(coverage_env, invoker)
    _build(execution, coverage_env, variant)
    old_root = execution.authenticated_image()[0]
    assert _HIT in _build(execution, coverage_env, variant).output
    assert invoker.builds == 1
    engine._edit_keeping_mtime(
        coverage_env / "rtl" / "tb.sv", '`include "defs.svh"\nmodule tb; // NEW\nendmodule\n'
    )

    with execution.retaining_build_lease():
        rebuilt = _build(execution, coverage_env, variant)
        new_root, artifacts = execution.authenticated_image()
        run = execution.run(_run_request(coverage_env))

    assert _HIT not in rebuilt.output
    assert invoker.builds == 2
    assert new_root != old_root
    assert "IMAGE=NEW" in artifacts[0].read_text(encoding="utf-8")
    assert run.verdict == ("inconclusive" if variant.trace else "pass"), run.output
    assert len(invoker.launches) == 1 and "IMAGE=NEW" in invoker.launches[0]


def _generation_names(project: Path) -> list[str]:
    slot = simulation_build_slot(_handle(project), _PLAIN.name)
    return sorted(path.name for path in (slot / "g").iterdir())


@pytest.mark.parametrize("reusable", [True, False], ids=["reusable", "never-promoted"])
def test_retained_build_lease_covers_the_image_copy_then_prunes(
    coverage_env: Path, monkeypatch: pytest.MonkeyPatch, reusable: bool
) -> None:
    """The lease outlives ``build`` until the context ends; then only the current build stays."""
    invoker = _Invoker(coverage_env)
    execution = _execution(coverage_env, invoker)
    _build(execution, coverage_env)
    first = _generation_names(coverage_env)
    engine._edit_keeping_mtime(coverage_env / "inc" / "defs.svh", "// DEFS v2\n")
    if not reusable:
        # A make variable in the environment keeps the build out of reuse.
        monkeypatch.setenv("MAKEFLAGS", "-j2")

    slot = simulation_build_slot(_handle(coverage_env), _PLAIN.name)
    with execution.retaining_build_lease():
        _build(execution, coverage_env)
        _root, artifacts = execution.authenticated_image()
        assert all(path.is_file() for path in artifacts)
        with (
            (slot / "lease.lock").open("a+", encoding="utf-8") as lock,
            pytest.raises(LockContentionError),
        ):
            acquire_file_lock(lock)

    names = _generation_names(coverage_env)
    assert invoker.builds == 2
    if reusable:
        assert len(names) == 1 and names != first
        current = _current_build_root(coverage_env, _PLAIN)
        assert current.relative_to(slot / "g").parts[0] == names[0]
        assert _HIT in _build(execution, coverage_env).output
    else:
        # The first build was reusable and kept; the unreusable second one is gone.
        assert names == first


def _resolved_edam(project: Path, variant: SimulationBuildVariant) -> dict:
    """The build description FuseSoC resolved for the *variant* slot's current build."""
    (edam,) = _current_build_root(project, variant).rglob("*.eda.yml")
    return yaml.safe_load(edam.read_bytes())


@pytest.mark.parametrize("trace", [False, True], ids=["coverage", "trace-coverage"])
def test_coverage_build_writes_nothing_into_the_project(coverage_env: Path, trace: bool) -> None:
    before = _project_bytes(coverage_env)
    invoker = _Invoker(coverage_env)
    during_setup: list[dict[str, bytes]] = []
    invoker.after_setup = lambda: during_setup.append(_project_bytes(coverage_env))

    _build(_execution(coverage_env, invoker), coverage_env, _TRACED if trace else _PLAIN)

    assert during_setup == [before]
    assert _project_bytes(coverage_env) == before


@pytest.mark.parametrize(
    "options", ["--timing", "--timing, --trace-fst"], ids=["no-format", "authored-fst"]
)
def test_build_variants_key_apart_over_the_authored_core(coverage_env: Path, options: str) -> None:
    engine._write_core(coverage_env, options=options)
    invoker = _Invoker(coverage_env)
    execution = _execution(coverage_env, invoker)
    keys = []
    for trace, coverage in itertools.product((False, True), repeat=2):
        variant = SimulationBuildVariant(trace=trace, coverage=coverage)
        if coverage:
            _build(execution, coverage_env, variant)
        else:
            _build_plain(coverage_env, invoker, trace=trace)
        keys.append(_manifest(coverage_env, variant)["input_key"])
        assert list(_resolved_edam(coverage_env, variant)["cores"]) == ["acme:lib:demo:1"]

    assert None not in keys
    assert len(set(keys)) == 4
