"""The turn a Pre-Sim Commands firing takes before a simulation attempt runs."""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import IO

from booley.core import booley_dir_parts
from booley.core.booley_dir import BooleyPaths
from booley.core.booley_layout import BooleyLayoutError
from booley.core.checkout_role import SourceCheckoutProjectError
from booley.core.directories import make_directories
from booley.core.file_lock import LockTimeoutError, release_file_lock, wait_for_file_lock
from booley.flows.sim.config import resolve_pre_sim_concurrency
from booley.runtime.supervised_execution import current_supervised_execution
from booley.targets.domain import TargetHandle

from .contract import PreSimScopeStoppedError

_POLL_S = 0.5  # how long one wait round lasts before a cancelled scope is noticed
_TEST_STRIPES = 64  # Test keys share this many locks, so a large batch cannot exhaust descriptors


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

    A firing that has to wait announces it in the progress output, and a stopped supervised
    scope ends the wait with :class:`PreSimScopeStoppedError`.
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
    waited = False

    def announce_wait() -> None:
        nonlocal waited
        if not waited:
            waited = True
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
            _take(lock, announce_wait)
            stack.callback(release_file_lock, lock)  # runs before the close above
            descriptors.append(lock.fileno())
        if waited:
            announce_unit("Pre-Sim Commands: " + tests, target=handle.selector)
        yield tuple(descriptors)


def _take(lock: IO[str], announce_wait: Callable[[], None]) -> None:
    """Wait for one lock. The loop ends when the holder's firing ends or the scope stops.

    A holder's hook ends within its own time limit and kill drain, and a holder whose hook
    tree has exited has released its OS lock.
    """
    while True:
        try:
            wait_for_file_lock(lock, timeout_s=_POLL_S, on_wait=announce_wait)
        except LockTimeoutError:
            scope = current_supervised_execution()
            stopped = scope is not None and scope.cancelled()
        else:
            return
        if stopped:
            raise PreSimScopeStoppedError("execution scope stopped waiting for its turn")
