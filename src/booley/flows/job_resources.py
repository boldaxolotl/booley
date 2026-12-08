"""Measure one Job command's resources and add them to the resource history.

Every local Flow command is sampled while it runs: process-tree RSS, the size
of the command's own temporary directory (``TMPDIR``), CPU time, wall-clock
time and the container's cgroup memory. TMPDIR counts toward peak memory only
when it is on tmpfs (its pages are charged to the container's memory limit);
the temporary-file peak is always recorded on its own. A child that starts and
exits between two samples is never seen alive, so the sampled peak is raised to
the peak the kernel reports for the reaped command (``MeasuredPopen``), or for a
Specialist window, for the children this process reaped alone in it. Per-phase
records stay sampled. Measurement only observes:
it never changes a Job's verdict, scheduling or exit code, and a value that
could not be measured is recorded as absent (``None``), never as zero. A Flow may
hold its commands' records until it has judged them (``judged_commands``, or
``judged_commands_failing_on_error`` when an exception means it refused them).
"""

from __future__ import annotations

import contextlib
import inspect
import logging
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from booley.core.timefmt import utc_now_rfc3339
from booley.flows.memory_admission import job_thread_count
from booley.runtime import job_slots
from booley.runtime.endpoint_execution import current_job
from booley.runtime.oom_launcher import oom_launch_command
from booley.runtime.pid import is_pid_alive
from booley.runtime.resource_history import DOCTOR_RUN_ENV, append_records

if TYPE_CHECKING:
    import resource

    from booley.fusesoc.fusesoc_registry import ResolvedTarget

logger = logging.getLogger(__name__)

_MIB = 1024 * 1024
_SAMPLE_INTERVAL_S = 0.25
# The OOM killer sends SIGKILL (a shell reports its child's death as 128 + 9).
_SIGKILL = 9
_SIGKILL_STATUSES = (-_SIGKILL, 128 + _SIGKILL)
# Internal: names the file where a Booley-owned launcher inside a command reports
# a descendant's SIGKILL death. Set only while memory admission is on (ADR 0087).
KILL_REPORT_ENV = "BOOLEY_JOB_KILL_REPORT"
_KILL_REPORT_NAME = ".booley-kills"
# What a launcher prints, in the command's own output, for a child a signal
# killed: GNU make (the recipe's ``Killed`` or the shell's ``Error 137``), the
# GCC driver (``g++`` reporting ``cc1plus``), clang and the ``verilator`` driver
# (its front end ``verilator_bin`` killed by signal 9), bash's report of a child
# (``script: line N: <pid> Killed cmd``, also ``bash: line 1: ...`` from ``-c``)
# and dash's bare ``Killed`` line. Another Job cannot write into this output.
# Anything else (a FuseSoC generator, which reports no signal; a wrapper that
# reports nothing; a non-GNU or localized make) is not detected.
_LAUNCHER_KILL_RE = re.compile(
    r"^(?:make(?:\[\d+\])?: \*\*\* (?:\[[^\]\n]*\] )?(?:Killed|Error 137)"
    r"|[^\n]+?: line \d+: +\d+ Killed\b[^\n]*"
    r"|Killed"
    r"|\S+: fatal error: Killed signal terminated program \S+"
    r"|\S+: error: unable to execute command: Killed"
    r"|%Error: Verilator threw signal 9\b[^\n]*?)[ \t\r]*$",
    re.MULTILINE,
)
_CGROUP_MEMORY_EVENTS = Path("/sys/fs/cgroup/memory.events")
_CGROUP_MEMORY_CURRENT = Path("/sys/fs/cgroup/memory.current")
# Bounds one sample's walk of a temporary directory.
_SAMPLE_ENTRY_LIMIT = 100_000

# Attribute each synthesis tool's processes (by ``/proc/<pid>/comm``) to its own
# history phase.
SYNTH_PHASES: Mapping[str, str] = {
    "sv2v": "sv2v",
    "yosys": "yosys",
    "yosys-abc": "yosys",
    "openroad": "openroad",
}


@dataclass(frozen=True)
class ResourceLabel:
    """History key for the commands that follow: Target, phase and Test Run."""

    target: str
    phase: str
    # Test Variant names (``test`` for the default Variant, ``test+variant``
    # otherwise); seeds are never part of the key.
    tests: tuple[str, ...] = ()
    # Process name -> phase, for one command that runs several phases.
    split: Mapping[str, str] | None = None
    # Size of the Target's source files; recorded as data, not part of the key.
    source_bytes: int | None = None
    # Files the labelled command writes that count as its own output when looking
    # for a kill sign (Vivado's run scripts log to their own files).
    kill_logs: tuple[Path, ...] = ()


_label: ContextVar[ResourceLabel | None] = ContextVar("booley_resource_label", default=None)


_judged: ContextVar[JudgedCommands | None] = ContextVar("booley_judged_commands", default=None)


class JudgedCommands:
    """Records a Flow holds until it says whether each command succeeded."""

    def __init__(self) -> None:
        self._builders: list[Callable[[], list[dict[str, Any]]]] = []
        self._verdicts: dict[int, bool] = {}
        # Commands that exited zero as an unchanged repeat: written only when judged failed.
        self._unchanged_repeats: set[int] = set()
        # An enclosing block that nested blocks join: it writes and judges for them.
        self.joinable = False

    def __len__(self) -> int:
        """How many commands are held, so a Flow can tell which index each one got."""
        return len(self._builders)

    def judge(self, succeeded: bool, command: int | None = None) -> None:
        """Record the Flow's judgment of every held command, or of the one at *command*.

        An index with no held command is ignored: a command that never started
        holds no record, and judging must not raise in a Flow.
        """
        indexes = range(len(self._builders)) if command is None else [command]
        for index in indexes:
            if 0 <= index < len(self._builders):
                self._verdicts[index] = succeeded

    def records(self) -> list[dict[str, Any]]:
        """Build the records; a judged exit outcome follows the judgment, a stop stays."""
        rows: list[dict[str, Any]] = []
        for index, build in enumerate(self._builders):
            if index in self._unchanged_repeats and self._verdicts.get(index) is not False:
                continue
            for row in build():
                if index in self._verdicts and row["outcome"] in ("exit_zero", "exit_nonzero"):
                    row["outcome"] = "exit_zero" if self._verdicts[index] else "exit_nonzero"
                rows.append(row)
        return rows


@contextlib.contextmanager
def judged_commands(*, joinable: bool = False) -> Iterator[JudgedCommands]:
    """Hold the records of the commands run inside the block; write them when it ends.

    A *joinable* block lets a ``judged_commands`` block nested in it hold and
    judge its commands there, so the outer block has the last word on them.
    """
    outer = _judged.get()
    if outer is not None and outer.joinable:
        yield outer
        return
    held = JudgedCommands()
    held.joinable = joinable
    token = _judged.set(held)
    try:
        yield held
    finally:
        _judged.reset(token)
        if held._builders:
            _append_to_history(held.records)


@contextlib.contextmanager
def unjudged_commands() -> Iterator[None]:
    """Record the commands run inside the block at once, whatever judgment encloses it.

    For a command an enclosing ``judged_commands`` block does not cover, such as
    a setup that runs inside the Target's judged Vivado run.
    """
    token = _judged.set(None)
    try:
        yield
    finally:
        _judged.reset(token)


@contextlib.contextmanager
def judged_commands_failing_on_error(*, joinable: bool = False) -> Iterator[JudgedCommands]:
    """Like :func:`judged_commands`, but a block that raises judges its commands failed.

    For a block where an exception after a command is the Flow refusing that
    command's result.
    """
    with judged_commands(joinable=joinable) as commands:
        try:
            yield commands
        except BaseException:
            commands.judge(False)
            raise


def label_commands(
    target: str, phase: str, *, tests: tuple[str, ...] = (), source_bytes: int | None = None
) -> None:
    """Label the following commands in this context (one lifecycle stage)."""
    _label.set(ResourceLabel(target, phase, tuple(tests), source_bytes=source_bytes))


def resolved_source_bytes(resolved: ResolvedTarget) -> int | None:
    """Total size in bytes of the Target's distinct resolved source files.

    A snapshot taken when the Target is resolved (before any Pre-Sim Command),
    kept as analysis data and never as a key. ``None`` (unknown, never ``0``)
    when the Target has no files or any file cannot be read.
    """
    paths = {entry.absolute(resolved.build_root) for entry in resolved.files}
    if not paths:
        return None
    try:
        return sum(path.stat().st_size for path in paths)
    except OSError:
        return None


def clear_label() -> None:
    """Forget a stage label so it cannot leak into a later invocation."""
    _label.set(None)


@contextlib.contextmanager
def resource_phase(
    target: str,
    phase: str,
    *,
    split: Mapping[str, str] | None = None,
    source_bytes: int | None = None,
    kill_logs: tuple[Path, ...] = (),
) -> Iterator[None]:
    """Label the commands run inside the block."""
    token = _label.set(
        ResourceLabel(target, phase, split=split, source_bytes=source_bytes, kill_logs=kill_logs)
    )
    try:
        yield
    finally:
        _label.reset(token)


def current_label() -> ResourceLabel | None:
    """Return the label set by the enclosing lifecycle stage, if any."""
    return _label.get()


@dataclass(frozen=True)
class MemoryEvents:
    """Cumulative counters from one read of the cgroup's ``memory.events``.

    ``oom_kill`` counts every process of the cgroup an OOM killer took, the
    host's too; ``oom`` counts only the times the cgroup reached its own limit.
    A counter that is absent or unreadable is ``None``.
    """

    oom_kill: int | None
    oom: int | None


def cgroup_memory_events() -> MemoryEvents:
    """Read both OOM counters from a single snapshot of this cgroup's events."""
    try:
        text = _CGROUP_MEMORY_EVENTS.read_text(encoding="utf-8")
    except OSError:
        return MemoryEvents(None, None)
    counters: dict[str, int | None] = {"oom_kill": None, "oom": None}
    for line in text.splitlines():
        key, _, raw = line.partition(" ")
        if key in counters:
            counters[key] = int(raw) if raw.strip().isdigit() else None
    return MemoryEvents(counters["oom_kill"], counters["oom"])


def _container_memory_bytes() -> int | None:
    try:
        return int(_CGROUP_MEMORY_CURRENT.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None


def _children_rusage() -> resource.struct_rusage | None:
    try:
        import resource

        return resource.getrusage(resource.RUSAGE_CHILDREN)
    except (ImportError, OSError):
        return None


def _kernel_peak_bytes(maxrss: int) -> int | None:
    """Convert a ``ru_maxrss`` (KiB on Linux, bytes on macOS); ``None`` when not reported."""
    if maxrss <= 0:
        return None
    return maxrss if sys.platform == "darwin" else maxrss * 1024


def _own_peak_bytes() -> int | None:
    """This process's own peak resident set, or ``None`` when the kernel reports none."""
    try:
        import resource

        return _kernel_peak_bytes(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
    except (ImportError, OSError):
        return None


def _beyond(peak: int | None, spawner_peak: int | None) -> int | None:
    """*peak* when it exceeds the spawning process's own peak, else ``None``.

    A reaped child's ``ru_maxrss`` is at least the resident peak its parent had
    when it exec'd, so a value at or below that carries nothing about the child.
    """
    if peak is None or spawner_peak is None or peak <= spawner_peak:
        return None
    return peak


def _risen_peak_bytes(
    before: resource.struct_rusage | None, after: resource.struct_rusage | None
) -> int | None:
    """The children's peak when a child reaped between the two readings set a new high-water mark."""
    if before is None or after is None or after.ru_maxrss <= before.ru_maxrss:
        return None
    return _beyond(_kernel_peak_bytes(after.ru_maxrss), _own_peak_bytes())


class MeasuredPopen(subprocess.Popen[str]):
    """A ``Popen`` that keeps the kernel's peak memory of the child it reaps.

    ``Popen`` reaps with ``os.waitpid``, which drops the child's resource usage,
    so a descendant that exits between two samples is never measured. Where
    ``os.wait4`` exists this reaps with it and keeps ``ru_maxrss``, the largest
    resident set of the child and of every descendant reaped inside its tree.
    The kernel counts the spawner's own peak at exec in that value, so only a
    peak above it is kept (the child then really grew past it).
    ``_try_wait`` is CPython's single reap hook behind ``wait()`` and
    ``communicate()`` on POSIX (3.11 to 3.14 checked); ``poll()`` is routed
    through ``wait(timeout=0)`` so it reaps there too.
    """

    reaped_peak_bytes: int | None = None
    _spawner_peak_bytes: int | None = None

    def __init__(self, args: Any, *rest: Any, **kwargs: Any) -> None:
        bound = (
            inspect.signature(subprocess.Popen.__init__)
            .bind_partial(self, args, *rest, **kwargs)
            .arguments
            if rest
            else kwargs
        )
        launch_args = oom_launch_command(
            args,
            cwd=bound.get("cwd"),
            env=bound.get("env"),
            shell=bool(bound.get("shell", False)),
            executable=bound.get("executable"),
        )
        super().__init__(launch_args, *rest, **kwargs)
        self.args = args
        if hasattr(os, "wait4"):
            # The child's peak includes its parent's at exec; see ``_beyond``.
            self._spawner_peak_bytes = _own_peak_bytes()

    if hasattr(os, "wait4"):

        def _try_wait(self, wait_flags: int) -> tuple[int, int]:
            try:
                pid, status, usage = os.wait4(self.pid, wait_flags)
            except ChildProcessError:
                return (self.pid, 0)  # reaped by someone else: nothing to report
            if pid == self.pid:
                self.reaped_peak_bytes = _beyond(
                    _kernel_peak_bytes(usage.ru_maxrss), self._spawner_peak_bytes
                )
            return (pid, status)

        def poll(self) -> int | None:
            with contextlib.suppress(subprocess.TimeoutExpired):
                self.wait(timeout=0)
            return self.returncode


@dataclass(frozen=True)
class _Proc:
    comm: str
    rss_bytes: int
    user_ticks: int
    sys_ticks: int
    swap_bytes: int | None = None  # VmSwap; None when the status file has no such line


def _read_swap_bytes(pid: int, *, proc_root: Path = Path("/proc")) -> int | None:
    """Return the process's ``VmSwap`` in bytes, or ``None`` when it cannot be read."""
    try:
        text = (proc_root / str(pid) / "status").read_text(encoding="utf-8")
    except OSError:
        return None
    for line in text.splitlines():
        if line.startswith("VmSwap:"):
            fields = line.split()
            if len(fields) == 3 and fields[1].isdigit() and fields[2].lower() == "kb":
                return int(fields[1]) * 1024
    return None


def _read_proc(pid: int) -> _Proc | None:
    try:
        text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except OSError:
        return None
    head, _, rest = text.rpartition(")")
    fields = rest.split()
    # ``fields[0]`` is stat field 3: utime=14, stime=15, rss (pages)=24.
    try:
        return _Proc(
            head.partition("(")[2],
            int(fields[21]) * os.sysconf("SC_PAGE_SIZE"),
            int(fields[11]),
            int(fields[12]),
            _read_swap_bytes(pid),
        )
    except (IndexError, ValueError):
        return None


def process_tree(root_pid: int, *, include_root: bool = True) -> dict[int, _Proc] | None:
    """Sample *root_pid* and its descendants; ``None`` when ``/proc`` is absent.

    With ``include_root=False`` the root's own process is walked for its
    children but left out of the result.

    The direct child is often ``make`` or ``sh`` while the memory lives in
    tool grandchildren, so the whole tree is summed. Linux exposes the
    descendants through ``task/<tid>/children`` of every thread (a child
    belongs to the thread that forked it) without psutil.
    """
    if not Path("/proc").is_dir():
        return None
    pending = [root_pid]
    found: dict[int, _Proc] = {}
    seen: set[int] = set()
    while pending:
        pid = pending.pop()
        if pid in seen:
            continue
        seen.add(pid)
        with contextlib.suppress(OSError):
            for task in Path(f"/proc/{pid}/task").iterdir():
                # A thread can exit between the listing and the read.
                with contextlib.suppress(OSError, ValueError):
                    children = (task / "children").read_text(encoding="utf-8")
                    pending.extend(int(token) for token in children.split())
        proc = _read_proc(pid)
        if proc is not None and (include_root or pid != root_pid):
            found[pid] = proc
    return found


_MOUNTINFO = Path("/proc/self/mountinfo")


def tmpdir_in_memory(path: Path) -> bool:
    """Whether *path* lives on tmpfs, by its longest enclosing mount point.

    Unreadable mount information (no ``/proc``) is ``False``: nothing is
    measured there anyway.
    """
    target = path.resolve()
    try:
        lines = _MOUNTINFO.read_text(encoding="utf-8").splitlines()
    except OSError:
        return False
    best_length = -1
    in_memory = False
    for line in lines:
        before, _, after = line.partition(" - ")
        fields = before.split()
        if len(fields) < 5 or not after:
            continue
        mount_point = Path(fields[4].replace("\\040", " "))
        # ``>=``: on equal mount points the later (overmounting) line wins.
        if target.is_relative_to(mount_point) and len(mount_point.parts) >= best_length:
            best_length = len(mount_point.parts)
            in_memory = after.split()[0] == "tmpfs"
    return in_memory


def directory_bytes(root: Path) -> int:
    """Allocated size of the files under *root* (tmpfs pages, not apparent size)."""
    total = 0
    pending = [root]
    entries = 0
    while pending and entries < _SAMPLE_ENTRY_LIMIT:
        try:
            with os.scandir(pending.pop()) as listing:
                for entry in listing:
                    entries += 1
                    with contextlib.suppress(OSError):
                        info = entry.stat(follow_symlinks=False)
                        blocks = getattr(info, "st_blocks", None)
                        total += info.st_size if blocks is None else blocks * 512
                        if entry.is_dir(follow_symlinks=False):
                            pending.append(Path(entry.path))
        except OSError:
            continue
    return total


def _peak(current: int | None, value: int | None) -> int | None:
    if value is None:
        return current
    return value if current is None else max(current, value)


@dataclass
class Usage:
    """Peaks observed for one command or for one phase inside it."""

    peak_rss: int | None = None
    peak_tmp: int | None = None
    peak_memory: int | None = None
    peak_swap: int | None = None  # the tree's summed VmSwap; None when none reported it
    peak_with_swap: int | None = None  # per-sample peak_memory's sum plus that sample's swap
    container_peak: int | None = None  # growth of the container's cgroup memory
    first_seen: float | None = None
    last_seen: float | None = None
    ticks: dict[int, tuple[int, int]] = field(default_factory=dict)

    def add(
        self,
        now: float,
        procs: dict[int, _Proc] | None,
        tmp: int | None,
        growth: int | None,
        tmp_in_memory: bool,
    ):
        """Fold one sample in; *procs* is ``None`` when RSS cannot be read."""
        self.peak_tmp = _peak(self.peak_tmp, tmp)
        self.container_peak = _peak(self.container_peak, growth)
        if procs is None:
            return
        rss = sum(proc.rss_bytes for proc in procs.values())
        # An empty tree (the command already exited) still counts its TMPDIR files
        # when they are tmpfs pages.
        resident = rss + ((tmp or 0) if tmp_in_memory else 0)
        self.peak_memory = _peak(self.peak_memory, resident)
        swaps = [proc.swap_bytes for proc in procs.values() if proc.swap_bytes is not None]
        if swaps:
            # Per sample, so a Job pushed into swap after its resident peak is not counted twice.
            self.peak_swap = _peak(self.peak_swap, sum(swaps))
            self.peak_with_swap = _peak(self.peak_with_swap, resident + sum(swaps))
        else:
            self.peak_with_swap = _peak(self.peak_with_swap, resident)
        if procs:
            self.peak_rss = _peak(self.peak_rss, rss)
            self.first_seen = now if self.first_seen is None else self.first_seen
            self.last_seen = now
        for pid, proc in procs.items():
            user, system = self.ticks.get(pid, (0, 0))
            self.ticks[pid] = (max(user, proc.user_ticks), max(system, proc.sys_ticks))

    def fold_kernel_peak(self, peak: int | None) -> None:
        """Raise the memory peaks to the kernel-reported *peak* (a child may have exited unseen)."""
        self.peak_rss = _peak(self.peak_rss, peak)
        self.peak_memory = _peak(self.peak_memory, peak)
        self.peak_with_swap = _peak(self.peak_with_swap, peak)

    def seen_s(self) -> float | None:
        """Time between the first and last sample that saw a process."""
        if self.first_seen is None or self.last_seen is None:
            return None
        return self.last_seen - self.first_seen

    def sampled_cpu_s(self) -> tuple[float, float] | None:
        """CPU seen in samples; misses each process's last interval."""
        if not self.ticks:
            return None
        hertz = os.sysconf("SC_CLK_TCK")
        return (
            sum(user for user, _ in self.ticks.values()) / hertz,
            sum(system for _, system in self.ticks.values()) / hertz,
        )


class _InProcessCommands:
    """Tell whether a command ran with no other command in this process.

    ``RUSAGE_CHILDREN`` is per process, so its delta is this command's CPU
    only when no other command of the same Job ran meanwhile.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._active = 0
        self._starts = 0

    def enter(self) -> int | None:
        with self._lock:
            self._starts += 1
            self._active += 1
            return self._starts if self._active == 1 else None

    def leave(self, ticket: int | None) -> bool:
        with self._lock:
            self._active -= 1
            return ticket is not None and ticket == self._starts


_IN_PROCESS = _InProcessCommands()
_common_booley_dir: ContextVar[Path | None] = ContextVar("booley_common_booley_dir", default=None)


@contextlib.contextmanager
def common_booley_dir_scope(booley_dir: Path | None) -> Iterator[None]:
    """Route slot observations and resource history to *booley_dir* for this scope."""
    token = _common_booley_dir.set(booley_dir)
    try:
        yield
    finally:
        _common_booley_dir.reset(token)


def _other_jobs_hold_slots() -> bool | None:
    """Whether another live Job holds a Memory Reservation; ``None`` when unknown.

    This process's own slots, and the parent's slot that a baseline child
    inherits, are not other Jobs; a dead holder's stale entry is ignored.
    """
    root = job_slots.slots_dir(_common_booley_dir.get())
    if root is None:
        return None
    store = job_slots.SlotStore(root)
    try:
        holders = store.observe(job_slots.CLASS_MEMORY)[0]
    except (OSError, ValueError):
        return None
    own = {os.getpid(), os.getppid()}
    return any(token.pid not in own and is_pid_alive(token.pid) for token in holders)


def _delta(before: int | None, after: int | None) -> int | None:
    if before is None or after is None:
        return None
    return max(0, after - before)


@dataclass(frozen=True)
class JobMeasurement:
    """Everything measured over one command."""

    interval_s: float
    overall: Usage
    phases: dict[str, Usage]
    cpu_s: tuple[float, float] | None
    oom_kill_delta: int | None
    solo: bool | None
    # SIGKILL deaths a Booley-owned launcher inside the command reported.
    descendant_kills: int = 0
    # How often the Sandbox reached its own memory limit while the command ran;
    # ``None`` when unreadable.
    limit_oom_delta: int | None = None

    @property
    def peak_rss_mb(self) -> float | None:
        peak = self.overall.peak_rss
        return peak / _MIB if peak is not None else None


class JobResourceMonitor:
    """Sample one local command, with its private ``TMPDIR``, from start to reap.

    With ``private_tmp=False`` the monitor makes no temporary directory
    (``tmp_dir`` is ``None``) and records no temporary-file peak.
    """

    def __init__(
        self,
        split: Mapping[str, str] | None = None,
        *,
        interval_s: float = _SAMPLE_INTERVAL_S,
        private_tmp: bool = True,
    ):
        self.tmp_dir: Path | None = (
            Path(tempfile.mkdtemp(prefix="booley-job-")) if private_tmp else None
        )
        self._tmp_in_memory = self.tmp_dir is not None and tmpdir_in_memory(self.tmp_dir)
        self._split = split or {}
        self._interval_s = interval_s
        self._overall = Usage()
        self._phases: dict[str, Usage] = {}
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._measurement: JobMeasurement | None = None
        self._pid: int | None = None
        self._include_root = True

    def temp_env(self) -> dict[str, str]:
        """Point the command's temporary files into its private directory."""
        assert self.tmp_dir is not None, "a monitor without a private TMPDIR has no environment"
        env: dict[str, str] = dict.fromkeys(("TMPDIR", "TMP", "TEMP"), str(self.tmp_dir))
        env[KILL_REPORT_ENV] = str(self.tmp_dir / _KILL_REPORT_NAME)
        return env

    def start(self, pid: int, *, descendants_only: bool = False) -> None:
        """Sample *pid* and its tree; with *descendants_only*, not *pid* itself."""
        self._pid = pid
        self._include_root = not descendants_only
        self._ticket = _IN_PROCESS.enter()
        try:
            self._events_before = cgroup_memory_events()
            self._children_before = _children_rusage()
            self._container_start = _container_memory_bytes()
            self._others_before = _other_jobs_hold_slots()
            self._sample()
            self._thread.start()
        except BaseException:
            # A monitor that never ran must not keep later windows from being alone.
            _IN_PROCESS.leave(self._ticket)
            raise

    def finish(self, reaped_peak_bytes: int | None = None) -> JobMeasurement:
        """Stop sampling once the command is reaped; later calls return the same result.

        *reaped_peak_bytes* is the kernel's peak for the command this monitor
        sampled (``MeasuredPopen.reaped_peak_bytes``); without it a window that
        sampled this process's descendants alone uses the rise of the process's
        children's high-water mark.
        """
        if self._pid is None:  # the command never started
            return JobMeasurement(self._interval_s, Usage(), {}, None, None, None)
        if self._measurement is None:
            self._stop.set()
            if self._thread.is_alive():
                self._thread.join(timeout=2)
            self._sample()
            self._measurement = self._measure(reaped_peak_bytes)
        return self._measurement

    def _measure(self, reaped_peak_bytes: int | None) -> JobMeasurement:
        # Read the children's usage before leaving: a command that starts after the
        # read makes this window not alone, and none can start and reap in between.
        events_after, after = cgroup_memory_events(), _children_rusage()
        alone = _IN_PROCESS.leave(self._ticket)
        others = (self._others_before, _other_jobs_hold_slots())
        before = self._children_before
        # Exact children CPU when alone; otherwise the per-process samples.
        cpu = self._overall.sampled_cpu_s()
        if alone and before is not None and after is not None:
            cpu = (after.ru_utime - before.ru_utime, after.ru_stime - before.ru_stime)
        if reaped_peak_bytes is None and alone and not self._include_root:
            reaped_peak_bytes = _risen_peak_bytes(before, after)
        self._overall.fold_kernel_peak(reaped_peak_bytes)
        oom = _delta(self._events_before.oom_kill, events_after.oom_kill)
        limit_oom = _delta(self._events_before.oom, events_after.oom)
        return JobMeasurement(
            interval_s=self._interval_s,
            overall=self._overall,
            phases=dict(self._phases),
            cpu_s=cpu,
            oom_kill_delta=oom,
            solo=None if None in others else alone and not any(others),
            descendant_kills=self._count_descendant_kills(),
            limit_oom_delta=limit_oom,
        )

    def _count_descendant_kills(self) -> int:
        """Count the kill reports a launcher wrote; none when unreadable."""
        if self.tmp_dir is None:
            return 0
        try:
            text = (self.tmp_dir / _KILL_REPORT_NAME).read_text(encoding="utf-8")
        except OSError:
            return 0
        return len(text.splitlines())

    def _sample(self) -> None:
        assert self._pid is not None, "sampling starts in start()"
        now = time.monotonic()
        procs = process_tree(self._pid, include_root=self._include_root)
        tmp = None if self.tmp_dir is None else directory_bytes(self.tmp_dir)
        container = _container_memory_bytes()
        growth = None
        if container is not None and self._container_start is not None:
            growth = max(0, container - self._container_start)
        with self._lock:
            self._overall.add(now, procs, tmp, growth, self._tmp_in_memory)
            for phase in set(self._split.values()):
                members = {
                    pid: proc
                    for pid, proc in (procs or {}).items()
                    if self._split.get(proc.comm) == phase
                }
                if members:
                    self._phases.setdefault(phase, Usage()).add(
                        now, members, tmp, growth, self._tmp_in_memory
                    )

    def _run(self) -> None:
        while not self._stop.wait(self._interval_s):
            self._sample()


def report_descendant_kill() -> None:
    """Tell the command's Job monitor that a process it started died by SIGKILL.

    Called by a Booley-owned launcher (the simulator adapter) for a child nobody
    in Booley killed. Writes nothing outside a measured command, and never
    raises: a report that cannot be written means the kill is not seen, so the
    command is not blamed.
    """
    path = os.environ.get(KILL_REPORT_ENV)
    if not path:
        return
    try:
        with Path(path).open("a", encoding="utf-8") as report:
            report.write("sigkill\n")
    except OSError:
        logger.debug("could not report a descendant kill to %s", path, exc_info=True)


def own_oom_kill(
    measurement: JobMeasurement,
    result: Any,
    *,
    cancelled: bool,
    kill_logs: Sequence[Path] = (),
    since: float = 0.0,
) -> bool:
    """Whether the OOM killer took a process of this command's own tree.

    The container's OOM-kill counter rose while the command ran (an unreadable
    counter blames nothing), the command failed on its own (not Booley's timeout
    or cancellation), and one of its processes died by a SIGKILL Booley did not
    send: the root process, a launcher's report, or the kill line a launcher
    printed, in the command's output or in a file of *kill_logs* written since
    *since*. Another Job's kill moves the counter but leaves none of these.
    """
    if not measurement.oom_kill_delta:
        return False
    if result.returncode == 0 or result.timed_out or cancelled:
        return False
    if result.returncode in _SIGKILL_STATUSES or measurement.descendant_kills > 0:
        return True
    if any(_LAUNCHER_KILL_RE.search(text) for text in (result.stdout, result.stderr)):
        return True
    return any(_log_has_kill_sign(path, since) for path in kill_logs)


def _log_has_kill_sign(path: Path, since: float) -> bool:
    """Whether the command's own log, written since *since*, reports a kill."""
    try:
        if path.stat().st_mtime < since:
            return False
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return _LAUNCHER_KILL_RE.search(text) is not None


def host_oom_kill(measurement: JobMeasurement) -> bool:
    """Whether an own OOM kill came from the host, not the Sandbox's limit.

    The Sandbox never reached its own limit while the command ran. An unreadable
    count proves nothing, so it is not a host kill (it keeps the Sandbox-limit
    handling).
    """
    return measurement.limit_oom_delta == 0


def _mb(value: int | None) -> float | None:
    return round(value / _MIB, 1) if value is not None else None


def _seconds(value: float | None) -> float | None:
    return round(value, 2) if value is not None else None


def history_records(
    flow: str,
    label: ResourceLabel,
    flags: tuple[str, ...],
    measurement: JobMeasurement,
    result: Any,
) -> list[dict[str, Any]]:
    """One record for the command, plus one per phase it was split into."""
    outcome = "exit_zero" if result.returncode == 0 else "exit_nonzero"
    # The OOM counter is container-wide: blame only a command whose own process was killed.
    if result.oom_killed:
        outcome = "host_oom_kill" if result.host_oom_kill else "oom_kill"
    common = {
        "flow": flow,
        "outcome": "timeout" if result.timed_out else outcome,
        "returncode": result.returncode,
        **_run_fields(measurement.interval_s, measurement.oom_kill_delta, measurement.solo),
    }
    rows = [(label.phase, measurement.overall, result.duration_s, measurement.cpu_s)]
    rows += [
        (name, u, u.seen_s(), u.sampled_cpu_s()) for name, u in sorted(measurement.phases.items())
    ]
    tests = ",".join(label.tests)
    # Absent when unknown, never zero.
    size = {} if label.source_bytes is None else {"source_bytes": label.source_bytes}
    # The Job's share of the cores (not each tool's setting; a Project may override
    # it), when it has one; absent otherwise.
    job_threads = job_thread_count()
    threads = {} if job_threads is None else {"threads": job_threads}
    # Which Job ran the command: the history counts and retains Jobs, not records.
    job = {} if (job_id := current_job()) is None else {"job": job_id}
    return [
        {
            **common,
            **size,
            **threads,
            **job,
            "key": {
                "target": label.target,
                "phase": phase,
                "flags": sorted(flags),
                "test_run": tests,
            },
            **_measured_columns(usage, cpu, wall, measurement.solo),
        }
        for phase, usage, wall, cpu in rows
    ]


def _run_fields(
    interval_s: float, oom_kill_delta: int | None, solo: bool | None
) -> dict[str, Any]:
    """The fields every record carries about how it was measured."""
    return {
        "finished_at": utc_now_rfc3339(),
        "oom_kill_delta": oom_kill_delta,
        "solo": solo,
        "sample_interval_s": interval_s,
    }


def _measured_columns(
    usage: Usage, cpu: tuple[float, float] | None, wall: float | None, solo: bool | None
) -> dict[str, Any]:
    """The measured columns of one record; a value never measured is ``None``."""
    return {
        # RSS never seen (the command exited before a sample): memory unknown.
        "peak_memory_mb": _mb(usage.peak_memory) if usage.peak_rss is not None else None,
        "peak_swap_mb": _mb(usage.peak_swap) if usage.peak_rss is not None else None,
        "peak_memory_with_swap_mb": (
            _mb(usage.peak_with_swap) if usage.peak_rss is not None else None
        ),
        "peak_rss_mb": _mb(usage.peak_rss),
        "peak_tmp_mb": _mb(usage.peak_tmp),
        "cpu_user_s": _seconds(cpu[0]) if cpu else None,
        "cpu_sys_s": _seconds(cpu[1]) if cpu else None,
        "wall_s": _seconds(wall),
        "container_peak_delta_mb": _mb(usage.container_peak) if solo else None,
    }


@dataclass(frozen=True)
class AgentCallUsage:
    """One agent CLI call's window: what was measured (``None`` when nothing) and its duration."""

    measurement: JobMeasurement | None
    wall_s: float


@contextlib.contextmanager
def measure_agent_call(calls: list[AgentCallUsage]) -> Iterator[None]:
    """Measure the agent CLI this process starts inside the block; never raise for it.

    Samples the descendants of this process, not the process itself. Appends the
    window to *calls* when the block ends, also when the block raises; a monitor
    that cannot start or finish leaves the window with no measured values.
    """
    monitor = JobResourceMonitor(private_tmp=False)
    started = time.monotonic()
    running = False
    try:
        monitor.start(os.getpid(), descendants_only=True)
        running = True
    except (OSError, RuntimeError):
        logger.warning("Specialist resource measurement could not start", exc_info=True)
    try:
        yield
    finally:
        wall_s = time.monotonic() - started
        measurement = None
        if running:
            try:
                measurement = monitor.finish()
            except (OSError, RuntimeError, ValueError):
                logger.warning("Specialist resource measurement could not finish", exc_info=True)
        calls.append(AgentCallUsage(measurement, wall_s))


def _sum_or_none(values: list[float | None]) -> float | None:
    """The sum, or ``None`` when any value is missing (a partial sum understates)."""
    return None if None in values else sum(v for v in values if v is not None)


def _merged_solo(solos: list[bool | None]) -> bool | None:
    if False in solos:
        return False
    return True if all(solo is True for solo in solos) else None


def specialist_record(
    name: str, calls: list[AgentCallUsage], returncode: int | None
) -> dict[str, Any]:
    """One record for a Specialist run, merging its agent call windows.

    Peaks are the largest over the windows; CPU, wall-clock time and the OOM-kill
    delta are sums, absent when any window lacks the value. *returncode* is
    ``None`` when the run raised.
    """
    measured = [call.measurement for call in calls]
    merged = Usage()
    for measurement in measured:
        if measurement is not None:
            usage = measurement.overall
            merged.peak_rss = _peak(merged.peak_rss, usage.peak_rss)
            merged.peak_memory = _peak(merged.peak_memory, usage.peak_memory)
            merged.peak_swap = _peak(merged.peak_swap, usage.peak_swap)
            merged.peak_with_swap = _peak(merged.peak_with_swap, usage.peak_with_swap)
            merged.peak_tmp = _peak(merged.peak_tmp, usage.peak_tmp)
            merged.container_peak = _peak(merged.container_peak, usage.container_peak)
    cpus = [m.cpu_s if m is not None else None for m in measured]
    cpu = None
    if all(c is not None for c in cpus):
        cpu = (sum(c[0] for c in cpus if c), sum(c[1] for c in cpus if c))
    oom = _sum_or_none([m.oom_kill_delta if m is not None else None for m in measured])
    solo = _merged_solo([m.solo if m is not None else None for m in measured])
    outcome = "error" if returncode is None else "exit_zero" if returncode == 0 else "exit_nonzero"
    return {
        "outcome": outcome,
        "returncode": returncode,
        **_run_fields(
            next((m.interval_s for m in measured if m is not None), _SAMPLE_INTERVAL_S),
            None if oom is None else int(oom),
            solo,
        ),
        "key": {
            "target": "",
            "phase": f"specialist:{name}",
            "flags": [],
            "test_run": "",
            "specialist": name,
        },
        **_measured_columns(merged, cpu, sum(call.wall_s for call in calls), solo),
    }


# Set while a block repeats commands this Job already recorded.
_repeating: ContextVar[bool] = ContextVar("booley_repeating_commands", default=False)


@contextlib.contextmanager
def repeated_commands() -> Iterator[None]:
    """Mark the block as repeating commands this Job already recorded.

    A repeat that exits zero without timing out adds nothing to the history;
    a failed, timed-out or OOM-killed repeat is still recorded, because its
    outcome differs from the first record's.
    """
    token = _repeating.set(True)
    try:
        yield
    finally:
        _repeating.reset(token)


def record_command(
    flow: str,
    label: ResourceLabel,
    flags: tuple[str, ...],
    measurement: JobMeasurement,
    result: Any,
) -> None:
    """Append the command's records to the Project history; never raise.

    Flow runs that Doctor starts (self-tests, smoke and deep checks) write
    nothing: they would pollute the Project's real keys. Inside ``judged_commands``
    the records are held until the block ends.
    """
    unchanged_repeat = _repeating.get() and result.returncode == 0 and not result.timed_out
    held = _judged.get()
    if unchanged_repeat and held is None:
        return

    def build() -> list[dict[str, Any]]:
        return history_records(flow, label, flags, measurement, result)

    if held is None:
        _append_to_history(build)
    else:
        if unchanged_repeat:
            held._unchanged_repeats.add(len(held._builders))
        held._builders.append(build)


def record_specialist(name: str, calls: list[AgentCallUsage], returncode: int | None) -> None:
    """Append one Specialist run's record to the Project history; never raise."""
    _append_to_history(lambda: [specialist_record(name, calls, returncode)])


def _append_to_history(make_records: Callable[[], list[dict[str, Any]]]) -> None:
    """Append what *make_records* builds; Doctor runs, an unresolved Project and write errors skip it."""
    if os.environ.get(DOCTOR_RUN_ENV):
        return
    booley_dir = _common_booley_dir.get()
    if booley_dir is None:
        from booley.core.booley_dir import BooleyPaths

        try:
            booley_dir = BooleyPaths.from_ambient().common_dir
        except (OSError, RuntimeError, ValueError):
            return
    try:
        append_records(booley_dir, make_records())
    except (OSError, ValueError) as exc:
        logger.warning("Job resource history not recorded in %s: %s", booley_dir, exc)
