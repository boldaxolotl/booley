"""Tests for the shared Unix process-tree walk."""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import sys
import time
from collections.abc import Iterator

import pytest
from tests.time_budget import hang_guard_s

from booley.runtime import process_tree


@pytest.mark.skipif(sys.platform == "win32", reason="Unix-only /proc walk")
@pytest.mark.parametrize(
    ("stat", "ppid"),
    [
        pytest.param("42 (bash) S 7 42 42 0 -1 4194304 100", 7, id="plain-comm"),
        pytest.param("42 (weird) name) S 7 42 42 0 -1 4194304 100", 7, id="paren-in-comm"),
        pytest.param("not a stat line", None, id="garbage"),
        pytest.param("", None, id="empty"),
    ],
)
def test_proc_stat_parent_pid(stat: str, ppid: int | None) -> None:
    # private (_parse_ppid): descendant_pids reads only the live /proc, whose kernel-written stat
    # lines cannot be made malformed or given a planted comm.
    assert process_tree._parse_ppid(stat) == ppid


@contextlib.contextmanager
def _child_with_grandchild(*, own_session: bool) -> Iterator[tuple[int, int]]:
    """Start a child that starts a sleeping grandchild; yields both PIDs and kills them."""
    src = (
        "import subprocess, sys, time\n"
        'child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"],'
        f" start_new_session={own_session})\n"
        "print(child.pid, flush=True)\n"
        "time.sleep(30)\n"
    )
    # Kept on Popen: reads the grandchild pid from stdout while the tree is alive.
    proc = subprocess.Popen([sys.executable, "-c", src], stdout=subprocess.PIPE, text=True)
    grandchild: int | None = None
    try:
        assert proc.stdout is not None
        grandchild = int(proc.stdout.readline().strip())
        time.sleep(0.2)
        yield proc.pid, grandchild
    finally:
        if grandchild is not None:
            with contextlib.suppress(ProcessLookupError):
                os.kill(grandchild, signal.SIGKILL)
        proc.kill()
        proc.wait(timeout=hang_guard_s())
        if proc.stdout is not None:
            proc.stdout.close()


@pytest.mark.skipif(sys.platform == "win32", reason="Unix-only /proc walk")
class TestDescendantPids:
    def test_exclude_skips_a_subtree_with_its_descendants(self):
        with _child_with_grandchild(own_session=False) as (child, grandchild):
            assert {child, grandchild} <= set(process_tree.descendant_pids(os.getpid()))
            skipped = process_tree.descendant_pids(os.getpid(), exclude={child})
            assert child not in skipped
            assert grandchild not in skipped

    def test_finds_a_grandchild_in_its_own_session(self):
        with _child_with_grandchild(own_session=True) as (child, grandchild):
            found = process_tree.descendant_pids(os.getpid())
            assert child in found
            assert grandchild in found
            assert found.index(grandchild) < found.index(child)

    def test_no_descendants_is_empty(self):
        assert process_tree.descendant_pids(999_999) == []


class TestHasAncestor:
    @pytest.mark.parametrize(
        ("tree", "pid", "ancestor"),
        [({20: 10}, 20, 10), ({30: 20, 20: 10}, 30, 10), ({10: 5}, 10, 10)],
    )
    def test_proves_direct_multigeneration_and_self_ancestry(self, tree, pid, ancestor):
        assert process_tree.has_ancestor(pid, ancestor, read_ppid=tree.get)

    @pytest.mark.parametrize(
        ("tree", "pid", "ancestor", "max_hops"),
        [
            pytest.param({30: 20, 20: 10, 10: 1}, 30, 99, 1024, id="not-an-ancestor"),
            pytest.param({}, 0, 10, 1, id="pid-zero"),
            pytest.param({}, 10, 0, 1, id="ancestor-zero"),
            pytest.param({}, 10, 20, 0, id="no-hops"),
            pytest.param({}, 1, 2, 1024, id="from-pid-one"),
            pytest.param({30: 1}, 30, 5, 2, id="reaches-pid-one"),
            pytest.param({30: None}, 30, 5, 2, id="unreadable"),
            pytest.param({30: 20, 20: 30}, 30, 5, 2, id="cycle"),
            pytest.param({30: 20, 20: 10, 10: 5}, 30, 5, 2, id="hop-limit"),
        ],
    )
    def test_refusals_fail_closed(self, tree, pid, ancestor, max_hops):
        assert not process_tree.has_ancestor(pid, ancestor, read_ppid=tree.get, max_hops=max_hops)
