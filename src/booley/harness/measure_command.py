"""``booley measure [<sha>]``: measure one commit in a clean checkout and store the run (#3953).

The command composes the measurement building blocks: it exports the commit, reads the
checkout's own ``metrics.toml``, runs the Project's post-setup hook there (an input the Project
builds is not in the export), preflights and runs one child Flow per rules table (a
Target's ``sim`` and ``coverage`` tables share one) inside the admission queue
(:mod:`booley.harness.measure_children`), stores the Measurement Run in
the Main Booley Directory, writes the Markdown report and prints the report. A commit that is
already Measured is not measured again: its stored run is shown, unless ``--again`` or
``--target`` is given. The run is a Standalone Job of its own, so the Dashboard shows it like
any shell run.

``--target <name>`` measures only that Target's tables. Such a run is never stored in the
Main Booley Directory, so it never makes the commit Measured: its document, Markdown report
and Flow reports are kept in the ``measure`` Job's own directory, beside its ``job.log``.

A Job that builds the report view of a new, shown or ``--target`` run keeps it as its
``report.json``, which the Dashboard links; a cancelled run publishes none.

Exit status: 0 when every enforced bound is met, 1 when one is unmet, 2 when a Flow errored,
when nothing was in scope or when the measurement failed before or while storing (nothing
is stored for a refusal), and 130 for a cancellation, which is stored as a cancelled run
when at least one child finished. After exit status 1 or 2 the last line on stderr is the
rule to follow next (:mod:`booley.measurement.measuring_rules`, #4133).

Cancellation has three phases. Before any child starts, a signal raises ``KeyboardInterrupt``
at once: every step cleans up after itself and nothing is stored. While the children run,
and after, a signal only sets a flag: the scheduler stops the children within its grace
period and the run is stored as cancelled, never as a Measured one. After the run is stored, its
report is best effort: a failure to build, write or print it is a ``note:`` line on stderr and the
exit stays 130.
"""

from __future__ import annotations

import json
import signal
import sys
import tempfile
import time
import traceback
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from types import FrameType
from typing import Any, NoReturn, TypeVar

from booley.core.booley_dir import BooleyPaths
from booley.core.directories import safe_rmtree
from booley.core.exit_codes import EXIT_CANCELLED
from booley.harness.checkout_flow import CheckoutFlowError, run_post_setup_hook
from booley.harness.measure_children import (
    ChildPlan,
    ChildrenOutcome,
    PreparedChild,
    prepare_children,
    run_children,
)
from booley.harness.standalone_job import StandaloneJob, checkout_report_root, standalone_log_root
from booley.measurement.base import BaseError, resolve_base
from booley.measurement.mcp_job import MEASURE_ENDPOINT, McpCommandJob
from booley.measurement.measuring_rules import exit_rule
from booley.measurement.metrics_file import MetricsFileError, MetricsRules, load_metrics_rules
from booley.measurement.report import agent_summary, terminal_report, write_markdown_report
from booley.measurement.run_document import MeasurementRun, RunStatus
from booley.measurement.run_key import (
    KeyedCommit,
    MeasurementKey,
    RulesNotVersionedError,
    resolve_measurement_key,
)
from booley.measurement.run_store import (
    FlowReport,
    MeasurementStore,
    MeasurementStoreError,
    StoredRun,
)
from booley.measurement.run_view import run_view
from booley.measurement.toolchain import ToolchainFingerprint, collect_toolchain_fingerprint
from booley.measurement.verdicts import measure_exit_code
from booley.runtime.commit_export import CommitExportError, SubmoduleDrift, export_commit
from booley.runtime.pinned_history import FileCommitError, raw_git
from booley.targets.catalog import TargetCatalog
from booley.targets.domain import FuseSocError

NOTHING_IN_SCOPE = "nothing to measure, add a `[target.flow]` table"
_EXIT_REFUSED = 2
_CANCEL_NOTICE = "cancelling: stopping the running Flows (up to 30 s)"
_CANCELLED_NOTHING_STORED = "cancelled before any Flow finished; nothing stored"
_SHORT = 12  # hex digits of a commit shown in a notice
_CANCEL_SIGNALS = ("SIGINT", "SIGTERM", "SIGHUP")


@dataclass(frozen=True)
class MeasureRequest:
    """What the user asked ``booley measure`` to do."""

    revision: str  # the user's <sha>; ``HEAD`` by default
    base: str | None  # --base
    all_tables: bool  # --all
    again: bool  # --again
    as_json: bool  # --json
    argv: tuple[str, ...]  # the user's arguments, for the Job record
    target: str | None = None  # --target


@dataclass(frozen=True)
class _JobHooks:
    """What a measurement takes from the Job it runs as: its run id and where it reports."""

    run_id: str
    progress: Callable[[int, int, tuple[str, ...]], None]
    # Keeps the report view as the Job's report, which the Dashboard links.
    report: Callable[[dict[str, Any]], None]
    # Gets the exit status and the summary of a finished measurement; an MCP Job only.
    publish: Callable[[int, str], None] | None = None
    # The agent whose MCP Job this is; its Flow Jobs record it too. An MCP Job only.
    client: str | None = None
    thread: str | None = None


class MeasureRefusedError(Exception):
    """The measurement cannot run or failed before any child started: exit 2, nothing stored."""


class _CancelSignals:
    """Turn SIGINT, SIGTERM and SIGHUP into a cancellation flag, or into an interrupt.

    While :attr:`interruptible` a signal raises ``KeyboardInterrupt`` (nothing to stop yet,
    and a hung step must end on the first signal); afterwards it only sets the flag the
    scheduler polls, so a second signal never loses a stored cancelled run.
    """

    def __init__(self) -> None:
        self.interruptible = True
        self._set = False

    def is_set(self) -> bool:
        return self._set

    def _on_signal(self, _signum: int, _frame: FrameType | None) -> None:
        if self.interruptible:
            raise KeyboardInterrupt
        if not self._set:
            print(_CANCEL_NOTICE, file=sys.stderr, flush=True)
        self._set = True


@contextmanager
def _cancel_signals() -> Iterator[_CancelSignals]:
    """Install the handlers for the run; the previous ones come back on exit."""
    signals = _CancelSignals()
    previous: dict[int, signal.Handlers | int | Callable[[int, FrameType | None], object] | None]
    previous = {}
    for name in _CANCEL_SIGNALS:
        number = getattr(signal, name, None)
        if number is None:
            continue
        try:
            previous[number] = signal.signal(number, signals._on_signal)
        except ValueError:  # not the main thread: the caller cancels another way
            break
    try:
        yield signals
    finally:
        for number, handler in previous.items():
            signal.signal(number, signal.SIG_DFL if handler is None else handler)


def run_measure(project_root: Path, request: MeasureRequest) -> int:
    """Measure the commit *request* names as a ``measure`` Job; return the exit status.

    Under an MCP ``measure`` Job the process is that Job, and writes no record of its own.
    Otherwise the run is a Standalone Job of its own.
    """
    mcp_job = McpCommandJob.find(MEASURE_ENDPOINT)
    if mcp_job is not None:
        hooks = _JobHooks(
            mcp_job.run_id,
            mcp_job.record_progress,
            mcp_job.publish_report,
            mcp_job.publish_result,
            mcp_job.client,
            mcp_job.thread,
        )
        return _guarded(project_root, request, hooks)
    job = StandaloneJob.prepare(
        project_root,
        "measure",
        ["booley", "measure", *request.argv],
        report_root=checkout_report_root(project_root),
        own_run=True,
    )
    if job is None:
        print("ERROR: no Main Booley Directory to store the measurement in", file=sys.stderr)
        return _with_rule(_EXIT_REFUSED)
    hooks = _JobHooks(
        job.run_id,
        lambda finished, total, _running: job.record_progress(finished, total),
        job.publish_report,
    )
    try:
        return job.run(lambda: _guarded(project_root, request, hooks))
    finally:
        job.discard()


def _guarded(project_root: Path, request: MeasureRequest, hooks: _JobHooks) -> int:
    """Run the measurement; a refusal or a failure prints its error and exits 2.

    The text goes to stderr, which the Job copies into its ``job.log``. A
    ``KeyboardInterrupt`` passes through: the Job records it as cancelled.
    """
    code = _EXIT_REFUSED
    try:
        with _cancel_signals() as signals:
            try:
                code = _measure(project_root, request, hooks, signals)
            except KeyboardInterrupt:
                if signals.interruptible and hooks.publish is not None:
                    hooks.publish(EXIT_CANCELLED, _CANCELLED_NOTHING_STORED)
                raise
    except MeasureRefusedError as refusal:
        print(f"ERROR: {refusal}", file=sys.stderr)
    except Exception as failure:  # noqa: BLE001 — the command boundary: infrastructure failures
        print(f"ERROR: measurement failed: {failure}", file=sys.stderr)
        traceback.print_exc()
    return _with_rule(code)


def _with_rule(code: int) -> int:
    """Print the rule *code* calls for as the last line on stderr; return *code*."""
    rule = exit_rule(code)
    if rule is not None:
        print(rule, file=sys.stderr)
    return code


def _resolve_commit(project_root: Path, request: MeasureRequest) -> str:
    """The full sha of the requested revision; ``--base`` is checked now, before any export."""
    revision = request.revision
    try:
        if revision.startswith("-"):
            raise FileCommitError(f"{revision!r} is not a revision")
        raw = raw_git(project_root, "rev-parse", "--verify", f"{revision}^{{commit}}")
    except FileCommitError as exc:
        raise MeasureRefusedError(f"{revision!r} is not a commit of this Project: {exc}") from exc
    commit = raw.decode("utf-8", "replace").strip()
    if request.base is not None:
        try:
            resolve_base(project_root, commit, request.base)
        except (FileCommitError, BaseError) as exc:
            raise MeasureRefusedError(f"--base {request.base!r} cannot be used: {exc}") from exc
    return commit


def _key_of(project_root: Path, commit: str) -> KeyedCommit:
    """The Measurement Key of *commit*; a refusal explains why it has none."""
    try:
        return resolve_measurement_key(project_root, commit)
    except (RulesNotVersionedError, ValueError, FileCommitError) as exc:
        raise MeasureRefusedError(str(exc)) from exc


@dataclass(frozen=True)
class _Preflight:
    """Everything decided before any child starts."""

    rules: MetricsRules  # scoped to the Target when ``--target`` is given
    scope: str | None  # the identity of the ``--target`` Target
    toolchain: ToolchainFingerprint
    targets: list[str]
    prepared: list[tuple[ChildPlan, PreparedChild]]


def _run_hook(checkout: Path, main: Path, run_id: str) -> None:
    """Run the Project's post-setup hook in *checkout*; a failure is a refusal."""
    try:
        run_post_setup_hook(
            checkout, main, slug=run_id, log=standalone_log_root(main) / run_id / "post-setup.log"
        )
    except ValueError as exc:  # includes CheckoutFlowError and FlowConfigError
        raise MeasureRefusedError(str(exc)) from exc


def _load_rules(checkout: Path, main: Path, run_id: str) -> MetricsRules:
    """The checkout's rules; a load error or no table at all is a refusal.

    The hook runs first: it may build a core or a file the rules read.
    """
    _run_hook(checkout, main, run_id)
    try:
        rules = load_metrics_rules(checkout)
    except MetricsFileError as exc:
        for error in exc.errors:
            print(error.render(), file=sys.stderr)
        raise MeasureRefusedError(str(exc)) from exc
    except OSError as exc:
        raise MeasureRefusedError(f"metrics.toml cannot be read: {exc}") from exc
    if not rules.tables:
        raise MeasureRefusedError(NOTHING_IN_SCOPE)
    return rules


def _scoped(catalog: TargetCatalog, rules: MetricsRules, target: str) -> tuple[MetricsRules, str]:
    """The rules narrowed to *target*'s tables, and its identity; none left is a refusal."""
    identity = catalog.select(target).identity
    tables = tuple(table for table in rules.tables if table.identity == identity)
    if not tables:
        raise MeasureRefusedError(NOTHING_IN_SCOPE)
    return replace(rules, tables=tables), identity


def _preflight(
    checkout: Path, main: Path, hooks: _JobHooks, rules: MetricsRules, target: str | None
) -> _Preflight:
    """Preflight the tables in *checkout* (the Target's with ``--target``); a refusal starts no child.

    Each child Flow Job belongs to the session of the Job in *hooks*, if any.
    """
    try:
        catalog = TargetCatalog.build(checkout)
        scope = None
        if target is not None:
            rules, scope = _scoped(catalog, rules, target)
        toolchain = collect_toolchain_fingerprint()
        targets = [handle.identity for handle in catalog.list()] if scope is None else [scope]
        prepared = prepare_children(
            rules.tables,
            checkout=checkout,
            main_booley_dir=main,
            # Beside the Job's own log, so no child record names a path the scratch deletes.
            report_dir=standalone_log_root(main) / hooks.run_id / "children",
            timeout_s=None,
            client=hooks.client,
            thread=hooks.thread,
        )
    except (ValueError, FuseSocError) as exc:  # includes CheckoutFlowError
        raise MeasureRefusedError(str(exc)) from exc
    return _Preflight(rules, scope, toolchain, targets, prepared)


def _measure(
    project_root: Path, request: MeasureRequest, hooks: _JobHooks, signals: _CancelSignals
) -> int:
    commit = _resolve_commit(project_root, request)
    keyed = _key_of(project_root, commit)  # a refusal now saves the export
    for notice in _uncommitted_notices(project_root, commit):
        print(notice, file=sys.stderr)
    main = BooleyPaths.for_checkout(project_root).common_dir
    store = MeasurementStore(main)
    if not request.again and request.target is None:
        stored = _measured_run(store, keyed.key)
        if stored is not None:
            return _show(project_root, store, stored, commit, request, hooks)
    return _measure_commit(project_root, request, hooks, signals, commit, main)


def _measured_run(store: MeasurementStore, key: MeasurementKey) -> StoredRun | None:
    """The key's Measured run, or None; an unreadable stored document means not Measured."""
    try:
        return store.measured(key)
    except MeasurementStoreError as exc:  # the store fails closed: the key is not Measured
        print(f"note: {exc}; measuring again", file=sys.stderr)
        return None


def _show(
    project_root: Path,
    store: MeasurementStore,
    stored: StoredRun,
    commit: str,
    request: MeasureRequest,
    hooks: _JobHooks,
) -> int:
    """Print the stored run of an already Measured commit: no checkout, no Flow, no new run."""
    print(
        f"{commit[:_SHORT]} is already Measured by run {stored.run_id}; showing it "
        "(--again measures it again)",
        file=sys.stderr,
    )
    view = _reported(hooks, run_view(project_root, store, stored, commit, base=request.base))
    _publish(hooks, 0, view)  # before the print: a server that is gone cannot lose it
    _print_report(view, request)
    return 0


def _reported(hooks: _JobHooks, view: dict[str, Any]) -> dict[str, Any]:
    """Keep *view* as the Job's report and return it.

    Its run is stored already, so a later failure to write or print it keeps the link.
    """
    hooks.report(view)
    return view


def _publish(hooks: _JobHooks, exit_code: int, view: dict[str, Any]) -> None:
    """Hand an MCP Job the outcome of a measurement that ran to its report."""
    if hooks.publish is not None:
        hooks.publish(exit_code, agent_summary(view))


def _print_report(view: dict[str, Any], request: MeasureRequest) -> None:
    if request.as_json:
        print(json.dumps(view, indent=2))
    else:
        print(terminal_report(view), end="")


def _is_head(project_root: Path, commit: str) -> bool:
    head = raw_git(project_root, "rev-parse", "--verify", "HEAD^{commit}").decode().strip()
    return commit == head


def _has_tracked_changes(repository: Path) -> bool:
    """Whether *repository* has an uncommitted tracked change."""
    try:
        changes = raw_git(
            repository,
            "status",
            "--porcelain=v1",
            "-z",
            "--untracked-files=no",
            "--ignore-submodules=all",
        )
    except FileCommitError:
        return False  # a note must never refuse a measurement or hide a stored run
    return bool(changes)


def _uncommitted_notices(project_root: Path, commit: str) -> list[str]:
    """What the measurement of *commit* leaves out of the live repository; only for ``HEAD``."""
    if not _is_head(project_root, commit) or not _has_tracked_changes(project_root):
        return []
    return [
        "note: uncommitted changes in the working tree are not measured; "
        f"this measures commit {commit[:_SHORT]}"
    ]


def _print_drift(project_root: Path, commit: str, drift: Sequence[SubmoduleDrift]) -> None:
    if drift and _is_head(project_root, commit):
        text = ", ".join(_drift_text(entry) for entry in drift)
        print(
            f"note: submodule working-tree differences are not measured: {text}", file=sys.stderr
        )


def _drift_text(entry: SubmoduleDrift) -> str:
    where = f"checked out at {entry.head[:_SHORT]}, pinned {entry.pinned[:_SHORT]}"
    if entry.head == entry.pinned:
        where = "uncommitted changes"
    elif entry.dirty:
        where += ", uncommitted changes"
    return f"{entry.path} ({where})"


def _measure_commit(
    project_root: Path,
    request: MeasureRequest,
    hooks: _JobHooks,
    signals: _CancelSignals,
    commit: str,
    main: Path,
) -> int:
    """Export *commit*, run its Flows, store the run and print the report."""
    run_id = hooks.run_id
    started_at = datetime.now(UTC)
    started = time.monotonic()
    scratch = Path(tempfile.mkdtemp(prefix="booley-measure-"))
    try:
        checkout = scratch / "checkout"
        try:
            export = export_commit(project_root, commit, checkout)
        except CommitExportError as exc:
            raise MeasureRefusedError(f"the commit cannot be exported: {exc}") from exc
        _print_drift(project_root, commit, export.drift)
        keyed = _key_of(project_root, commit)
        rules = _load_rules(checkout, main, run_id)
        preflight = _preflight(checkout, main, hooks, rules, request.target)
        rules = preflight.rules
        signals.interruptible = False  # the children run: a signal now cancels, never aborts
        try:
            outcome = run_children(
                preflight.prepared,
                rules.tables,
                main_booley_dir=main,
                all_tables=request.all_tables,
                cancelled=signals.is_set,
                progress=hooks.progress,
            )
        except CheckoutFlowError as exc:  # the first child could not be launched
            raise MeasureRefusedError(str(exc)) from exc
        flow_reports = _flow_reports(outcome)  # read before the status: a late signal counts
        status = RunStatus.CANCELLED if signals.is_set() else outcome.status
        if status is RunStatus.CANCELLED and not any(t.finished for t in outcome.tables):
            _abort_unstored(hooks)
        run = MeasurementRun(
            run_id,
            keyed,
            status,
            started_at,
            datetime.now(UTC),
            time.monotonic() - started,
            rules,
            preflight.toolchain,
            (),
            tuple(table.run for table in outcome.tables),
            tuple(preflight.targets),
        )
        # A ``--target`` run is kept with its Job and never reaches the Project's store.
        kept = main if preflight.scope is None else standalone_log_root(main) / run_id
        stored = MeasurementStore(kept).write(run, flow_reports)
    finally:
        with suppress(OSError):
            safe_rmtree(scratch, protect_git_root=False)
    build_view = _view_builder(project_root, main, stored, commit, request, preflight.scope)
    # A signal while storing leaves a complete run: the exit must agree with what is stored.
    if status is RunStatus.CANCELLED:
        _report_cancelled(stored, build_view, request, hooks)
    view = _reported(hooks, build_view())
    write_markdown_report(view)
    code = measure_exit_code(
        result.verdict for table in outcome.tables for result in table.run.results
    )
    _publish(hooks, code, view)  # before the print: a server that is gone cannot lose it
    _print_report(view, request)
    return code


_T = TypeVar("_T")


def _view_builder(
    project_root: Path,
    main: Path,
    stored: StoredRun,
    commit: str,
    request: MeasureRequest,
    target: str | None,
) -> Callable[[], dict[str, Any]]:
    """The call that builds the report view of the run just stored."""
    return partial(
        run_view,
        project_root,
        MeasurementStore(main),
        stored,
        commit,
        base=request.base,
        target=target,
    )


def _abort_unstored(hooks: _JobHooks) -> NoReturn:
    """Publish and print the unstored-cancellation outcome, then end as a Ctrl-C."""
    if hooks.publish is not None:
        hooks.publish(EXIT_CANCELLED, _CANCELLED_NOTHING_STORED)
    print(_CANCELLED_NOTHING_STORED, file=sys.stderr)
    raise KeyboardInterrupt


def _report_cancelled(
    stored: StoredRun,
    build_view: Callable[[], dict[str, Any]],
    request: MeasureRequest,
    hooks: _JobHooks,
) -> NoReturn:
    """Report a cancelled run that is already stored, then end as a Ctrl-C.

    No failure to report may change the exit: the run is stored as cancelled.
    """
    run_id = stored.run_id
    view = _best_effort(f"the report of cancelled run {run_id} cannot be built", build_view)
    if view is not None:
        _report_view(run_id, view, request, hooks)
    elif hooks.publish is not None:
        hooks.publish(EXIT_CANCELLED, f"Run {run_id}: cancelled\nJSON: {stored.path}")
    raise KeyboardInterrupt


def _report_view(
    run_id: str, view: dict[str, Any], request: MeasureRequest, hooks: _JobHooks
) -> None:
    """Write the Markdown report of a cancelled run, publish its MCP summary, then print it."""
    _best_effort(
        f"the Markdown report of cancelled run {run_id} cannot be written",
        lambda: write_markdown_report(view),
    )
    _best_effort(
        f"the MCP summary of cancelled run {run_id} cannot be published",
        lambda: _publish(hooks, EXIT_CANCELLED, view),
    )
    _best_effort(
        f"the report of cancelled run {run_id} cannot be printed",
        lambda: _print_report(view, request),
    )


def _best_effort(what: str, step: Callable[[], _T]) -> _T | None:
    """Return ``step()``; on a failure print ``note: <what>: <reason>`` and return ``None``."""
    try:
        return step()
    except Exception as exc:  # noqa: BLE001 - the run is stored: a report failure must not replace exit 130
        reason = " ".join(str(exc).split()) or type(exc).__name__
        # A closed terminal must not turn the note into the failure that replaces exit 130.
        with suppress(OSError):
            print(f"note: {what}: {reason}", file=sys.stderr)
        return None


def _flow_reports(outcome: ChildrenOutcome) -> list[FlowReport]:
    """Each table's report artifacts from its final invocation directory, ``report.json`` first."""
    reports: list[FlowReport] = []
    for table in outcome.tables:
        if not table.reports:
            continue
        directory = table.reports[-1].parent  # the final attempt's invocation directory
        files = sorted(path for path in directory.iterdir() if _is_report_artifact(path))
        files.sort(key=lambda path: path.name != table.reports[-1].name)
        reports.extend(FlowReport(table.run.identity, table.run.flow, path) for path in files)
    return reports


def _is_report_artifact(path: Path) -> bool:
    """Whether *path* is a regular file (never a symlink) that is a Flow report, not bookkeeping.

    A Flow keeps its live progress (``progress.json``) and, as hidden files, the
    temporaries of an interrupted atomic write beside its reports. Any other top-level
    bookkeeping file a Flow adds must be hidden too, or it is stored as a report.
    """
    return (
        path.is_file()
        and not path.is_symlink()
        and path.name != "progress.json"
        and not path.name.startswith(".")
    )
