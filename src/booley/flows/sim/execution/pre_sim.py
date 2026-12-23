"""Project-scoped Pre-Sim Commands execution for Simulation work units."""

from __future__ import annotations

import hashlib
import os
import shlex
import shutil
import subprocess
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import IO

from booley.core import booley_dir_parts
from booley.core.booley_dir import BooleyPaths
from booley.core.booley_layout import BooleyLayoutError
from booley.core.checkout_role import SourceCheckoutProjectError
from booley.core.directories import make_directories
from booley.core.file_lock import (
    WAIT_REPORT_GRACE_S,
    LockTimeoutError,
    active_child_lease_fd,
    release_file_lock,
    wait_for_file_lock,
)
from booley.flows.eda_failures import find_missing_executable
from booley.flows.job_resources import (
    JobResourceMonitor,
    MeasuredPopen,
    ResourceLabel,
    record_command,
)
from booley.flows.sim.config import resolve_pre_sim_commands, resolve_pre_sim_concurrency
from booley.flows.sim.live_progress import observe_stage
from booley.flows.test_runs import TestRun
from booley.runtime.commit_export import measurement_git_refusal_marker, write_git_refusal
from booley.runtime.execution_records import RUNTIME_EXECUTION_ENV
from booley.runtime.platform_paths import bash_bin, kill_process_tree, popen_new_group_kwargs
from booley.runtime.process_group import own_process_group, release_process_group
from booley.runtime.python_artifacts import relocate_python_artifacts
from booley.runtime.supervised_execution import current_supervised_execution
from booley.targets.domain import TargetHandle

from .contract import PreSimEvidence, PreSimScopeStoppedError

TAIL_MAX_BYTES = 8192
_KILL_DRAIN_TIMEOUT_S = 5  # how long a killed hook's pipes may stay open
_GIT_REFUSAL_LOG_MAX_BYTES = 4096
_GIT_REFUSAL_LINE_MAX_CHARS = 500
_POLL_S = 0.5  # how long one wait round lasts before a cancelled scope is noticed
_TEST_STRIPES = 64  # Test keys share this many locks, so a large batch cannot exhaust descriptors


def bounded_pre_sim_text(value: str | bytes | None) -> str:
    """Retain a valid UTF-8 tail within the evidence stream budget."""
    raw = value if isinstance(value, bytes) else (value or "").encode("utf-8")
    return raw[-TAIL_MAX_BYTES:].decode("utf-8", errors="ignore")


def run_pre_sim_commands(
    handle: TargetHandle,
    *,
    test_names: tuple[str, ...],
    build_root: Path,
    eda_tool: str,
    timeout_s: int,
    resource_flags: tuple[str, ...],
    simulator_environment: Mapping[str, str] | None = None,
    commands: tuple[str, ...] | None = None,
    run_cwd: Path,
    working_directory: Path | None = None,
    expose_build_root: bool = True,
    test_runs: tuple[TestRun, ...] = (),
) -> PreSimEvidence | None:
    """Run the hook once for a native test or once for a Cocotb batch.

    *test_runs* are the concrete Test Runs the firing prepares; the hook sees
    them through the ``BOOLEY_TEST_RUN_*`` variables. Each firing that spawns is
    measured and appended to the Resource History as the Target's ``sim_pre_run``
    phase under *resource_flags*, the flags that key every sim record of the Job.
    """
    root = handle.project_root
    resolved_commands = tuple(resolve_pre_sim_commands(root)) if commands is None else commands
    if not resolved_commands:
        return None
    from booley.flows.terminal_progress import announce_unit

    observe_stage(handle.selector, "pre_sim", evidence_root=build_root, tests=test_names)
    announce_unit("Pre-Sim Commands: " + ",".join(test_names), target=handle.selector)
    environment = _pre_sim_environment(
        handle,
        test_names=test_names,
        build_root=build_root,
        eda_tool=eda_tool,
        simulator_environment=simulator_environment,
        run_cwd=run_cwd,
        expose_build_root=expose_build_root,
        test_runs=test_runs,
    )
    # The hook's time limit starts after the turn, so waiting does not count against it.
    with pre_sim_turn(handle, test_names) as turn_fds:
        return _invoke_pre_sim(
            resolved_commands,
            test_names,
            working_directory or root,
            environment,
            timeout_s,
            (ResourceLabel(handle.selector, "sim_pre_run"), resource_flags),
            turn_fds,
        )


def run_immutable_pre_sim(
    fire: Callable[..., PreSimEvidence | None],
    *,
    publish: Callable[[PreSimEvidence], object],
    guard: Callable[[], Callable[[], None]],
) -> PreSimEvidence | None:
    """Fire Pre-Sim Commands once under immutable build access.

    *fire* is the caller's :func:`run_pre_sim_commands` call, left to be told
    that the build root is not exposed. *guard* snapshots the state the firing
    must not change and returns the check, which raises when it did. *publish*
    receives a firing that ran, before the check. The check also runs when
    nothing fired, so it refuses protected state that is already bad.
    """
    check = guard()
    evidence = fire(expose_build_root=False)
    if evidence is not None:
        publish(evidence)
    check()
    return evidence


def _pre_sim_environment(
    handle: TargetHandle,
    *,
    test_names: tuple[str, ...],
    build_root: Path,
    eda_tool: str,
    simulator_environment: Mapping[str, str] | None,
    run_cwd: Path,
    expose_build_root: bool,
    test_runs: tuple[TestRun, ...] = (),
) -> dict[str, str]:
    """Build the Project-scoped environment for one hook firing."""
    root = handle.project_root
    resolved_run_cwd = (root / run_cwd).resolve()
    environment = os.environ.copy()
    environment.update(simulator_environment or {})
    environment.update(
        {
            "BOOLEY_TARGET": handle.selector,
            "BOOLEY_TEST_NAMES": " ".join(test_names),
            "BOOLEY_PROJECT_ROOT": str(root),
            "BOOLEY_RUN_CWD": str(resolved_run_cwd),
            "BOOLEY_SIM_EDA_TOOL": eda_tool,
        }
    )
    if expose_build_root:
        environment["BOOLEY_BUILD_ROOT"] = str(build_root)
    else:
        environment.pop("BOOLEY_BUILD_ROOT", None)
    if len(test_names) == 1:
        environment["BOOLEY_TEST_NAME"] = test_names[0]
    for name in TEST_RUN_VARIABLES:
        # An inherited value would describe some other firing.
        environment.pop(name, None)
    environment.update(test_run_environment(test_runs))
    try:
        # The checkout's own directory, not the selected one: a linked worktree
        # inside the Sandbox must not be handed the Main Booley Directory.
        paths = BooleyPaths.for_checkout(root)
        # Creates ``build/`` with its ``.gitignore`` before a Pre-Sim Command
        # writes ``$BOOLEY_DIR/build/pre-sim``.
        cache_root = paths.build_path(booley_dir_parts.PYTHON_ARTIFACTS)
    except (OSError, RuntimeError, ValueError):
        cache_root = build_root / "python-artifacts"
    else:
        environment["BOOLEY_DIR"] = str(paths.checkout_dir)
    scope = f"pre-sim:{handle.selector}:{resolved_run_cwd}:{' '.join(test_names)}"
    return relocate_python_artifacts(environment, cache_root, pytest_scope=scope)


#: Every variable that describes the Test Runs of one hook firing.
TEST_RUN_VARIABLES = (
    "BOOLEY_TEST_RUN_NAMES",
    "BOOLEY_TEST_RUN_NAME",
    "BOOLEY_TEST_VARIANT",
    "BOOLEY_TEST_SEED",
)


def test_run_environment(test_runs: tuple[TestRun, ...]) -> dict[str, str]:
    """The ``BOOLEY_TEST_RUN_*`` variables of a firing for *test_runs*.

    ``BOOLEY_TEST_NAME(S)`` keep bare Test names for existing hooks. These add
    the resolved names: ``BOOLEY_TEST_RUN_NAMES`` (space-joined), and for a
    firing of exactly one Test Run its name, its Test Variant (when the Test
    declares Variants) and its seed (when the Target is seeded).
    """
    if not test_runs:
        return {}
    variables = {"BOOLEY_TEST_RUN_NAMES": " ".join(run.name for run in test_runs)}
    if len(test_runs) == 1:
        run = test_runs[0]
        variables["BOOLEY_TEST_RUN_NAME"] = run.name
        if run.variant is not None:
            variables["BOOLEY_TEST_VARIANT"] = run.variant
        if run.seed is not None:
            variables["BOOLEY_TEST_SEED"] = str(run.seed)
    return variables


# Not a pytest test, although its name starts with ``test_``.
test_run_environment.__test__ = False  # type: ignore[attr-defined]


def _invoke_pre_sim(
    commands: tuple[str, ...],
    test_names: tuple[str, ...],
    root: Path,
    environment: Mapping[str, str],
    timeout_s: int,
    resource: tuple[ResourceLabel, tuple[str, ...]],
    turn_fds: tuple[int, ...] = (),
) -> PreSimEvidence:
    """Execute one prepared hook and normalize its result."""
    started = time.monotonic()
    try:
        lease_fd = active_child_lease_fd()
        # The hook inherits its turn, so a killed Booley process keeps it while the hook runs.
        inherited = turn_fds if lease_fd is None else (lease_fd, *turn_fds)
        child_kwargs = {"pass_fds": inherited} if os.name != "nt" and inherited else {}
        command = [bash_bin(), "-c", _pre_sim_script(commands, None)]
        result = _run_pre_sim_process(
            command,
            cwd=root,
            env=environment,
            timeout=timeout_s,
            resource=resource,
            pre_sim_commands=commands,
            **child_kwargs,
        )
    except subprocess.TimeoutExpired as exc:
        return PreSimEvidence(
            commands,
            test_names,
            "timed_out",
            time.monotonic() - started,
            bounded_pre_sim_text(str(exc)),
            stdout_tail=bounded_pre_sim_text(exc.stdout),
            stderr_tail=bounded_pre_sim_text(exc.stderr),
        )
    except OSError as exc:
        return PreSimEvidence(
            commands,
            test_names,
            "failed",
            time.monotonic() - started,
            bounded_pre_sim_text(str(exc)),
        )
    return _completed_pre_sim_evidence(commands, test_names, result, time.monotonic() - started)


def _completed_pre_sim_evidence(
    commands: tuple[str, ...],
    test_names: tuple[str, ...],
    result: subprocess.CompletedProcess[str],
    elapsed: float,
) -> PreSimEvidence:
    detail = result.stderr.strip() or result.stdout.strip()
    status = (
        "passed"
        if result.returncode == 0
        else "spawn_error"
        if find_missing_executable(detail)
        else "failed"
    )
    return PreSimEvidence(
        commands,
        test_names,
        status,
        elapsed,
        bounded_pre_sim_text(detail),
        result.returncode,
        bounded_pre_sim_text(result.stdout),
        bounded_pre_sim_text(result.stderr),
    )


def _prepare_measurement_git_probe(tmp_dir: Path, env: dict[str, str]) -> Path:
    """Prepend a firing-private measurement ``git`` shim whose log survives env scrubbing."""
    firing_bin = tmp_dir / "git-bin"
    make_directories(firing_bin)
    firing_log = tmp_dir / "git-refusal.log"
    write_git_refusal(firing_bin, log_file=firing_log)
    existing_path = env.get("PATH") or os.defpath
    env["PATH"] = os.pathsep.join([str(firing_bin), existing_path])
    return firing_log


def _pre_sim_script(commands: tuple[str, ...], firing_log: Path | None) -> str:
    """Build the ``bash -c`` script, resetting *firing_log* before each command entry."""
    if firing_log is None:
        return "\n".join(("set -e", *commands))
    reset = f": >| {shlex.quote(str(firing_log))}"
    lines = ["set -e"]
    for command in commands:
        lines.append(reset)
        lines.append(command)
    return "\n".join(lines)


def _record_pre_sim_git_refusal(marker: Path, firing_log: Path) -> None:
    """Append the first refused ``git`` call from *firing_log* to the child runtime *marker*."""
    try:
        with firing_log.open("rb") as handle:
            raw = handle.read(_GIT_REFUSAL_LOG_MAX_BYTES)
    except FileNotFoundError:
        return
    if not raw:
        return
    text = raw.decode("utf-8", errors="replace")
    line = next((entry.strip() for entry in text.splitlines() if entry.strip()), "")
    if not line:
        return
    with marker.open("a", encoding="utf-8") as handle:
        handle.write(f"{line[:_GIT_REFUSAL_LINE_MAX_CHARS]}\n")


def _run_pre_sim_process(
    command, *, cwd, env, timeout, resource, pre_sim_commands=None, **child_kwargs
):
    from booley.flows.terminal_progress import current_progress

    scope = current_supervised_execution()
    if scope is not None and scope.cancelled():
        raise PreSimScopeStoppedError("execution scope stopped before Pre-Sim Commands")
    # Each firing gets the private TMPDIR of every measured command, so temporary
    # files on a tmpfs count toward its peak.
    monitor = JobResourceMonitor()
    supervised_env = {**env, **monitor.temp_env()}
    if scope is not None and scope.execution_id is not None:
        supervised_env[RUNTIME_EXECUTION_ENV] = str(scope.execution_id)
    marker = measurement_git_refusal_marker(env) if pre_sim_commands is not None else None
    firing_log = (
        _prepare_measurement_git_probe(monitor.tmp_dir, supervised_env)
        if marker is not None and monitor.tmp_dir is not None
        else None
    )
    if pre_sim_commands is not None and firing_log is not None:
        command = [bash_bin(), "-c", _pre_sim_script(pre_sim_commands, firing_log)]
    process = None
    try:
        process = MeasuredPopen(
            command,
            cwd=cwd,
            env=supervised_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            **popen_new_group_kwargs(),
            **child_kwargs,
        )
        own_process_group(process)
        completed = _await_pre_sim(
            process, command, timeout, monitor, (scope, current_progress(), resource)
        )
        if marker is not None and firing_log is not None and completed.returncode != 0:
            _record_pre_sim_git_refusal(marker, firing_log)
        return completed
    finally:
        if process is not None:
            release_process_group(process)
        monitor.finish()  # stops the sampling thread, also when the spawn failed
        if monitor.tmp_dir is not None:
            shutil.rmtree(monitor.tmp_dir, ignore_errors=True)


def _await_pre_sim(process, command, timeout, monitor, owners):
    """Wait for a spawned hook; a firing that finished or timed out is recorded."""
    scope, observer, (label, flags) = owners
    started = time.monotonic()
    if scope is not None:
        scope.processes.register(process)
    if observer is not None:
        # Only a spawned hook counts as started in the progress record.
        observer.begin_command()
    timed_out = False
    settled = False
    stdout = stderr = ""
    try:
        try:
            monitor.start(process.pid)
        except BaseException:
            # A hook that spawned must not outlive a monitor that cannot start.
            _reap_pre_sim(process)
            raise
        try:
            stdout, stderr = _communicate_pre_sim(process, command, timeout, observer)
        except subprocess.TimeoutExpired:
            timed_out = settled = True  # a lower bound, recorded as a timeout
            raise
        settled = True
    finally:
        if scope is not None:
            scope.processes.unregister(process)
        if observer is not None:
            assert process.stdout is not None and process.stderr is not None  # spawned with PIPE
            process.stdout.close()
            process.stderr.close()
        measurement = monitor.finish(process.reaped_peak_bytes)
        if settled:
            from booley.flows.base import SubprocessResult, blame_own_oom_kill

            result = SubprocessResult(
                returncode=process.returncode,
                stdout=stdout or "",
                stderr=stderr or "",
                timed_out=timed_out,
                duration_s=time.monotonic() - started,
            )
            # The kill is the attempt's: a work item's fails only that item (ADR 0087).
            cmd_name = label.name_command("Pre-Sim Command")
            blame_own_oom_kill(
                measurement, result, scope, cmd_name, flow="sim", label=label, flags=flags
            )
            record_command("sim", label, flags, measurement, result)
    return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)


def _communicate_pre_sim(process, command, timeout, observer):
    if observer is not None:
        from booley.flows.observed_process import communicate_observed

        stdout, stderr, timed_out = communicate_observed(process, observer, timeout=timeout)
        if timed_out:
            raise subprocess.TimeoutExpired(command, timeout, stdout, stderr)
        return stdout, stderr
    try:
        return process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        stdout, stderr = _reap_pre_sim(process)
        exc.output = stdout or exc.output
        exc.stderr = stderr or exc.stderr
        raise
    except BaseException:
        _reap_pre_sim(process)
        raise


def _reap_pre_sim(process):
    """Kill the hook's tree and collect its output, giving up on escaped holders."""
    kill_process_tree(process)
    try:
        return process.communicate(timeout=_KILL_DRAIN_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        # A descendant that left the group still holds a pipe: drop its output.
        for pipe in (process.stdout, process.stderr):
            if pipe is not None:
                pipe.close()
        return None, None


def _lock_path(locks_dir: Path, key: str) -> Path:
    name = hashlib.sha256(key.encode("utf-8")).hexdigest() + ".lock"
    return locks_dir / "pre-sim" / name


def _lock_keys(handle: TargetHandle, test_names: tuple[str, ...], mode: str) -> list[str]:
    """The Target key first when firings of a Target take turns, then one key per Test.

    One order for every firing, so firings that share keys cannot deadlock. Test keys are
    held in both modes, so a value edited between two firings never lets one Test overlap.
    A Test always maps to the same stripe, so two Tests that share one only wait for each other.
    """
    stripes = {
        int(hashlib.sha256(name.encode("utf-8")).hexdigest(), 16) % _TEST_STRIPES
        for name in test_names
    }
    tests = [f"{handle.identity}\0{stripe}" for stripe in sorted(stripes)]
    return ([handle.identity] if mode == "per-target" or not tests else []) + tests


@contextmanager
def pre_sim_turn(handle: TargetHandle, test_names: tuple[str, ...]) -> Iterator[tuple[int, ...]]:
    """Hold this firing's turn; yield the lock descriptors a hook must inherit.

    A firing whose wait outlasts ``WAIT_REPORT_GRACE_S`` announces it in the progress output,
    and a stopped supervised scope ends the wait with :class:`PreSimScopeStoppedError`.
    """
    from booley.flows.terminal_progress import announce_unit

    try:
        locks_dir = BooleyPaths.for_checkout(handle.project_root).build_path(
            booley_dir_parts.SIMULATION_RUN_LOCKS
        )
    except (BooleyLayoutError, FileNotFoundError, SourceCheckoutProjectError):
        yield ()
        return
    try:
        mode = resolve_pre_sim_concurrency(handle.project_root)
    except ValueError:
        mode = "per-target"  # edited invalid during the run: the mode that locks most
    tests = ",".join(test_names)
    started = time.monotonic()
    announced = False

    def report_wait() -> None:
        nonlocal announced
        if not announced and time.monotonic() - started >= WAIT_REPORT_GRACE_S:
            announced = True
            announce_unit(
                f"Pre-Sim Commands: {tests} waiting for another firing of {handle.selector}",
                target=handle.selector,
            )

    descriptors: list[int] = []
    with ExitStack() as stack:
        for key in _lock_keys(handle, test_names, mode):
            path = _lock_path(locks_dir, key)
            make_directories(path.parent)
            lock = stack.enter_context(path.open("a+", encoding="utf-8"))
            _take(lock, report_wait)
            stack.callback(release_file_lock, lock)  # runs before the close above
            descriptors.append(lock.fileno())
        if announced:
            announce_unit("Pre-Sim Commands: " + tests, target=handle.selector)
        yield tuple(descriptors)


def _take(lock: IO[str], report_wait: Callable[[], None]) -> None:
    """Wait for one lock, calling ``report_wait`` before each round.

    The loop ends when the holder's firing ends or the scope stops. A holder's hook ends
    within its own time limit and kill drain, and a holder whose hook tree has exited has
    released its OS lock.
    """
    while True:
        report_wait()
        try:
            wait_for_file_lock(lock, timeout_s=_POLL_S)
        except LockTimeoutError:
            scope = current_supervised_execution()
            stopped = scope is not None and scope.cancelled()
        else:
            return
        if stopped:
            raise PreSimScopeStoppedError("execution scope stopped waiting for its turn")


__all__ = ["run_immutable_pre_sim", "run_pre_sim_commands"]
