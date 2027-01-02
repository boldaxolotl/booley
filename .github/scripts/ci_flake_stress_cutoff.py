"""Pytest plugin: stop starting flake-stress repetitions at a wall-clock deadline.

The ``flake-stress`` job loads it with ``-p ci_flake_stress_cutoff
--stress-deadline=<epoch seconds>``, so a run whose repeat count was planned from
old or missing durations ends with its reports instead of at the job's time limit.
Tests already running at the deadline finish. ``--repeat-scope=session`` must
accompany it: that order queues the first repetition of every test before any
second one, so the cutoff costs most tests a few repetitions instead of costing
the last tests all of theirs.
"""

from __future__ import annotations

import re
import time
from collections import Counter
from collections.abc import Generator, Sequence

import pytest
from ci_flake_stress import MIN_COUNT
from ci_pytest_rerun import say

now = time.time
#: The ``<repetition>-<count>`` that pytest-repeat appends to a test ID's parameters.
_REPETITION = re.compile(r"[-\[]\d+-\d+\]$")


class _Cutoff:
    """Worker side: start no test after the deadline."""

    def __init__(self, deadline: float) -> None:
        self.deadline = deadline
        self.stopped: bool | None = None

    @pytest.hookimpl(tryfirst=True)
    def pytest_runtest_protocol(self) -> bool | None:
        if self.stopped is None:  # the worker's first test
            self.stopped = now() >= self.deadline
        return True if self.stopped else None  # True claims the test without running it

    @pytest.hookimpl(wrapper=True, trylast=True)
    def pytest_runtest_teardown(self, item: pytest.Item) -> Generator[None]:
        # Decided here, not at the next test: this one is then the worker's last, and the
        # fixtures it shares with later tests end under its timeout and in its report.
        # Left to the worker's exit, their errors would pass and a hang would have no limit.
        # Read after the test's own teardown, which can take long enough to pass it.
        try:
            yield
        finally:
            self.stopped = now() >= self.deadline
            if self.stopped:
                item.session._setupstate.teardown_exact(None)


class _Report:
    """Controller side: report curtailed repetitions and fail a run that proves too little."""

    def __init__(self) -> None:
        self.planned: Counter[str] = Counter()
        self.started: Counter[str] = Counter()

    def pytest_xdist_node_collection_finished(self, ids: Sequence[str]) -> None:
        self.planned = Counter(_REPETITION.sub("", test_id) for test_id in ids)

    def pytest_runtest_logstart(self, nodeid: str) -> None:
        self.started[_REPETITION.sub("", nodeid)] += 1

    @pytest.hookimpl(trylast=True)
    def pytest_sessionfinish(self, session: pytest.Session) -> None:
        short = [
            test
            for test, count in self.planned.items()
            if self.started[test] < min(MIN_COUNT, count)
        ]
        if self.started.total() < self.planned.total():
            least = min(self.planned, key=lambda test: self.started[test])
            message = (
                f"stopped at the time limit after {self.started.total()} of "
                f"{self.planned.total()} test runs; every test ran at least "
                f"{self.started[least]} of {self.planned[least]} times"
            )
            if short:
                message += f", and {len(short)} test(s) fewer than {MIN_COUNT} times: job fails"
            print(f"\n::warning title=flake-stress cutoff::{message}", flush=True)
            say(f"flake-stress {message}")
        if short and session.exitstatus == pytest.ExitCode.OK:
            session.exitstatus = pytest.ExitCode.TESTS_FAILED


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption("--stress-deadline", type=float, required=True, metavar="EPOCH")


def pytest_configure(config: pytest.Config) -> None:
    worker = hasattr(config, "workerinput")
    plugin = _Cutoff(config.option.stress_deadline) if worker else _Report()
    config.pluginmanager.register(plugin, "flake-stress-cutoff")
