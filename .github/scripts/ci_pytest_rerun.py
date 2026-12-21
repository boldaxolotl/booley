"""Pytest plugin: record pytest-rerunfailures reruns as flake-ledger hits.

The CI pytest steps load it with ``-p ci_pytest_rerun --reruns=1``. A test that
fails and then passes gets a ``flakyFailure``/``flakyError`` child in its JUnit
``testcase``; a test listed in ``tests/flaky_quarantine.py`` that fails again
gets ``quarantinedFailure``/``quarantinedError`` and does not fail the run. See
``.github/ci/README.md#rerun-of-failed-tests``.
"""

from __future__ import annotations

import os
import runpy
from collections import defaultdict
from pathlib import Path
from typing import TYPE_CHECKING
from xml.etree import ElementTree

import pytest
from _pytest.junitxml import bin_xml_escape, xml_key

if TYPE_CHECKING:
    from xdist.workermanage import WorkerController

#: The one list of quarantined tests, relative to the checkout root.
QUARANTINE_REGISTRY = Path("tests/flaky_quarantine.py")

#: The children of a ``testcase`` that record a failure which passed on the rerun.
FLAKY_TAGS = frozenset({"flakyFailure", "flakyError"})
#: Every child the flake ledger counts as a hit.
HIT_TAGS = FLAKY_TAGS | frozenset({"quarantinedFailure", "quarantinedError"})


def load_quarantine(root: Path) -> tuple[object, ...]:
    """The unchecked entries of the quarantine registry in the checkout at *root*."""
    return tuple(runpy.run_path(str(root / QUARANTINE_REGISTRY))["QUARANTINE"])


def quarantine_entry(entry: object) -> tuple[str, int] | None:
    """``(test id, owner issue number)``, or None for an entry without an owner."""
    match entry:
        case (str(test_id), int(issue)) if issue > 0 and not isinstance(issue, bool):
            return test_id, issue
    return None


def _say(text: str) -> None:
    print(text, flush=True)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with Path(summary).open("a", encoding="utf-8", newline="\n") as stream:
            stream.write(text + "\n")


def _warn(test_id: str, issue: int) -> None:
    _say(f"Quarantined test failed again: `{test_id}` (owner issue #{issue})")
    # A workflow command puts the warning on the run page; "%" starts its escapes.
    message = f"{test_id} failed again; owner issue #{issue}".replace("%", "%25")
    print(f"::warning title=Quarantined test::{message}", flush=True)


def _element(report: pytest.TestReport, kind: str) -> ElementTree.Element:
    """The JUnit child *kind* (``flaky`` or ``quarantined``) that records *report*'s failure."""
    crash = getattr(report.longrepr, "reprcrash", None)
    lines = report.longreprtext.splitlines()
    message: str = crash.message if crash is not None else (lines[-1] if lines else "")
    element = ElementTree.Element(kind + ("Failure" if report.when == "call" else "Error"))
    element.set("message", bin_xml_escape(message))  # a NUL in the text would break the XML
    element.text = bin_xml_escape(report.longreprtext)
    return element


class _Rerun:
    """Controller-side state: the kept rerun reports of each test and what they led to."""

    def __init__(self, config: pytest.Config, owners: dict[str, int], coverage: bool) -> None:
        self.config = config
        self.owners = owners
        self.coverage = coverage
        self.reruns: defaultdict[str, list[pytest.TestReport]] = defaultdict(list)
        self.failed: set[str] = set()  # tests whose current attempt failed or is rerun
        self.skipped: set[str] = set()  # tests whose current attempt skipped
        self.held: dict[str, int] = {}
        self.passed: list[str] = []
        self.skipped_again: list[str] = []
        self.dead_workers: list[str] = []

    def _record(self, report: pytest.TestReport, element: ElementTree.Element) -> None:
        # pytest has no public API for extra ``testcase`` children: this is what its own
        # ``record_xml_attribute`` fixture does. It must run before the writer finalizes
        # the ``testcase`` at the teardown report, hence the ``tryfirst`` hook below.
        xml = self.config.stash.get(xml_key, None)
        if xml is not None:
            reporter = xml.node_reporter(report)
            reporter.record_testreport(report)
            reporter.append(element)

    def _hold(
        self, node: str, report: pytest.TestReport, failure: pytest.TestReport, *, count: bool
    ) -> None:
        self.held[node] = self.owners[node]
        self._record(report, _element(failure, "quarantined"))
        xml = self.config.stash.get(xml_key, None)
        if count and xml is not None:
            xml.add_stats("passed")  # pytest's suite total counts only its own outcomes

    @pytest.hookimpl(tryfirst=True)
    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        node = report.nodeid
        if report.when == "setup":
            self.failed.discard(node)
            self.skipped.discard(node)
        if report.outcome == "rerun":
            self.reruns[node].append(report)
            self.failed.add(node)
        elif report.failed and node in self.owners and (node in self.reruns or node in self.held):
            report.outcome = "quarantined"  # no failure for the run or the JUnit writer
            if node not in self.held:  # a failing teardown after a held call adds nothing
                self._hold(node, report, report, count=report.when != "teardown")
        elif report.failed:
            self.failed.add(node)
        elif report.skipped:
            self.skipped.add(node)
        if report.when != "teardown" or node in self.failed or node in self.held:
            return
        kept = self.reruns.pop(node, [])
        if not kept:
            return
        if node not in self.skipped:
            self.passed.append(node)
            for rerun in kept:
                self._record(report, _element(rerun, "flaky"))
        elif node in self.owners:  # a rerun that skips never passed
            self._hold(node, report, kept[-1], count=False)
        else:
            self.skipped_again.append(node)

    @pytest.hookimpl(optionalhook=True)
    def pytest_testnodedown(self, node: WorkerController, error: object) -> None:
        # xdist: a worker that died, even after its last test, lost its coverage data.
        if self.coverage and error is not None:
            self.dead_workers.append(str(node.gateway.id))

    def pytest_report_teststatus(self, report: pytest.TestReport) -> tuple[str, str, str] | None:
        if report.outcome == "quarantined":
            return "quarantined", "Q", "QUARANTINED"
        return None

    @pytest.hookimpl(trylast=True)
    def pytest_sessionfinish(self, session: pytest.Session) -> None:
        for test_id in self.passed:
            _say(f"Passed on rerun: `{test_id}`")
        for test_id in self.skipped_again:
            _say(f"Skipped on rerun: `{test_id}`")
        for test_id, issue in self.held.items():
            _warn(test_id, issue)
        if self.dead_workers:
            _say(
                f"Worker {', '.join(self.dead_workers)} crashed: "
                "its coverage data is lost, so the job fails."
            )
        if (self.skipped_again or self.dead_workers) and session.exitstatus == pytest.ExitCode.OK:
            session.exitstatus = pytest.ExitCode.TESTS_FAILED


def pytest_configure(config: pytest.Config) -> None:
    if hasattr(config, "workerinput"):  # xdist workers forward their reports to the controller
        return
    entries = map(quarantine_entry, load_quarantine(Path.cwd()))
    owners = dict(entry for entry in entries if entry is not None)
    coverage = bool(config.getoption("cov_source", None))
    config.pluginmanager.register(_Rerun(config, owners, coverage), "ci-pytest-rerun")
