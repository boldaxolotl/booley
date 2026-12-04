"""Run one Booley Flow for one Target in an exported checkout (``booley measure``'s runner).

The checkout comes from :func:`booley.runtime.commit_export.export_commit`: a
Git-less directory that is the Project Root of the run. The Flow runs as a child
process whose ``BOOLEY_DIR`` is the caller's Main Booley Directory, so admission
and its settings, the Resource History and the Job record stay there, while
nothing shared is written into the checkout. Every input (configuration, cores,
tests) comes from the checkout's own Booley Directory, which the run refuses to
start without. The child gets the scrubbed
:func:`~booley.measurement.environment.measurement_environment`, a fresh ``HOME``
and ``TMPDIR`` beside the checkout, and its reports go to a directory the caller
names outside the checkout. Once the entry point returns, no Job record names a
path inside the checkout.

Before anything else, :func:`run_post_setup_hook` runs the Project's post-setup hook in
the checkout, in the same environment: the export holds only tracked files, so an input
the Project builds reaches the checkout only that way.

Before the Flow starts, two checks keep live inputs out of the run. A static scan
of the checkout refuses committed symlinks and absolute paths in ``.core`` files,
``fusesoc.conf`` and the Booley configuration that point into a live root (the
Sandbox's ``/work`` mount of the working tree, or the Git checkout around Main or the
caller's working directory in a hand-written Sandbox, the Main Booley Directory and
``$BOOLEY_DIR``). A preflight child then resolves the Target the way the Flow will
(FuseSoC's ``--no-export`` mode, so each file keeps its original place), in the
measurement environment, and refuses a resolved file or core file inside a live
root; generators run there and see the scrubbed environment. The preflight runs
before the Job record and admission, so a refusal leaves no record, like the
resolution of ``booley targets <t>``; it costs one extra FuseSoC setup (generators
included) per run and is bounded by ``max(timeout, 60)`` seconds (the standalone
timeout without one), so the caller's bound caps the call at ``max(t, 60) + t``.
Outside ``ignore_native_cores`` Projects it prepares the Project's shared core view,
which projects stealth cores into the checkout exactly as the Flow's own resolution
does. It resolves the Target's own core, as the Flow does; a Flow's launcher patch
adds only options and Booley's packaged files.

The caller's ``PRJ_LIB_DIR`` is passed on resolved and refused inside a live root,
also before the Job record and admission.

The run's ``PATH`` also starts with a ``git`` that refuses every call (exit 128, one
line naming the command): the checkout has no repository, so a generator or Pre-Sim
Command that calls Git fails with a clear error instead of reading the live tree.
Git commands that need no repository fail too. An absolute ``/usr/bin/git`` is a
deliberate read and out of scope.

The caller owns the scratch location: a checkout under a directory named
``.booley`` (other than Main or ``$BOOLEY_DIR``) is rejected by the child's
discovery and ends as a failed run, not as an up-front refusal.

Limit: the child selects the checkout with the outer ``booley --project``, which
only endpoints on the shared CLI honour (built-in Flows and ``BooleyFlow`` Project
Flows); a Project Flow that overrides ``main`` is refused by the CLI with exit 2.

The child half (:func:`child_main`) runs with the checkout as its working
directory, so the checkout path is never part of the child's exec argv.
"""

from __future__ import annotations

import contextlib
import io
import json
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any

from booley.config.flow_enablement import flow_enabled
from booley.core import sandbox_layout
from booley.core.booley_layout import validate_environment
from booley.core.boundary import as_dict, as_float
from booley.flows.implementation_publication import read_implementation_baseline
from booley.flows.metric_declarations import FlowMetricValues, MetricsUnavailable
from booley.flows.sim.metrics import coverage_run_sim_metric_values
from booley.harness.standalone_job import (
    RUN_ID_ENV,
    STANDALONE_TIMEOUT_S,
    StandaloneJob,
    standalone_jobs_dir,
    standalone_log_path,
)
from booley.measurement.environment import PDK_ROOT_ENV, measurement_environment, write_git_refusal
from booley.measurement.flow_metrics import report_metric_values
from booley.measurement.live_paths import LiveRoot, input_findings, resolved_findings
from booley.runtime import booley_dir, job_records, runtime_context
from booley.runtime.handles import register_job
from booley.runtime.process_group import (
    capture_process_group,
    force_group_termination,
    own_process_group,
    owned_group_kwargs,
    release_process_group,
)
from booley.runtime.project_discovery import discover_project_root, has_git_worktree_marker
from booley.runtime.project_prepare import find_post_setup_hook, prepare_project
from booley.runtime.timefmt import compact_utc_now, utc_now_rfc3339
from booley.targets.flow_names import canonical

if TYPE_CHECKING:
    from booley.fusesoc.fusesoc_registry import ResolvedTarget

# The Flow's tools run in sessions of their own: SIGINT lets the Flow reap them
# before this grace period ends and the process group is killed.
STOP_GRACE_S = 30
_START_FAILURE_EXIT_CODE = 2
_FLOW_NAME = re.compile(r"[A-Za-z0-9_-]+")
# The slot claim records this process's argv, so the bootstrap stays one short line.
_BOOTSTRAP = (
    "import sys;sys.path.insert(0,sys.argv.pop(1));"
    "from booley.harness.checkout_flow import child_main;raise SystemExit(child_main())"
)
_PREFLIGHT_BOOTSTRAP = (
    "import sys;sys.path.insert(0,sys.argv.pop(1));"
    "from booley.harness.checkout_flow import preflight_main;raise SystemExit(preflight_main())"
)
# The preflight's own bound when the request has a timeout: a short Flow budget must
# not be eaten by the interpreter start and a FuseSoC setup.
_PREFLIGHT_MIN_S = 60
_PREFLIGHT_LOG_LINES = 20
# Bounds of a failed run's excerpt (see :func:`_failure_excerpt`).
_EXCERPT_LINES = 20
_EXCERPT_TARGET_CHARS = 500
_EXCERPT_TEXT_CHARS = 2000
_LOG_TAIL_BYTES = 16 * 1024
# Where ``import booley`` resolves from: located by argv, so ``PYTHONPATH`` stays out.
_BOOLEY_SOURCE_ROOT = Path(__file__).resolve().parents[2]


class CheckoutFlowError(ValueError):
    """The Flow was refused or could not be started; no Flow ran."""


class CheckoutFlowStatus(StrEnum):
    """How the Flow ended."""

    PASSED = "passed"
    FAILED = "failed"
    TIMED_OUT = "timed_out"
    CANCELLED = "cancelled"


@dataclass(frozen=True)
class CheckoutFlowRequest:
    """One Flow run: *flow* for *target*, Project Root *checkout*, state in *main_booley_dir*."""

    checkout: Path
    main_booley_dir: Path
    report_dir: Path  # outside the checkout; the Flow's reports land under ``flow-reports/``
    flow: str
    target: str
    timeout_s: float | None = None  # wall clock of the run, admission queueing included
    coverage: bool = False  # run the Flow with coverage collection (``sim`` only)
    # The table's integer settings, each passed as ``--<name> <value>`` (``mutation``'s count, seed).
    settings: Mapping[str, int] = field(default_factory=dict[str, int])
    # The agent whose Job (a ``booley_measure``) runs this Flow; ``None`` is Standalone.
    client: str | None = None
    thread: str | None = None


@dataclass(frozen=True)
class CheckoutFlowResult:
    """What the caller needs from the run."""

    run_id: str
    status: CheckoutFlowStatus
    exit_code: int
    reports: tuple[Path, ...]  # this run's ``report.json`` files, oldest first
    metrics: Mapping[str, FlowMetricValues]  # per Target; empty when the Flow declares none
    log: Path  # the Job's ``job.log`` in the Main Booley Directory
    # Target -> why the run produced no values for it.
    unavailable: Mapping[str, str] = field(default_factory=dict[str, str])
    # Per Target, a coverage run's ``sim`` table values from its Test Run verdicts, or why it
    # has none; both empty unless the request had ``coverage``.
    sim_metrics: Mapping[str, FlowMetricValues] = field(
        default_factory=dict[str, FlowMetricValues]
    )
    sim_unavailable: Mapping[str, str] = field(default_factory=dict[str, str])
    # Why the run failed or measured nothing: the Flow's own failure text, bounded; ``None``
    # when the run passed with values for every Target.
    excerpt: str | None = None
    # The last report's ``elapsed_s``: the Flow's whole invocation, its wait for admission
    # included; ``None`` when the run left no readable report.
    elapsed_s: float | None = None
    # Per-Target persisted implementation baseline payload (``synth``/``fpga`` completed runs).
    implementation_baselines: Mapping[str, Mapping[str, Any]] = field(
        default_factory=dict[str, Mapping[str, Any]]
    )


def _refuse_malformed_request(request: CheckoutFlowRequest) -> None:
    """Raise when the Sandbox, timeout, Flow name or Target name is unusable."""
    if not runtime_context.inside_session_runtime():
        raise CheckoutFlowError("a checkout Flow runs only inside the Sandbox")
    if request.timeout_s is not None and not 0 < request.timeout_s < math.inf:
        raise CheckoutFlowError(
            f"timeout must be a positive number of seconds: {request.timeout_s}"
        )
    if not _FLOW_NAME.fullmatch(request.flow):
        raise CheckoutFlowError(f"invalid Flow name: {request.flow!r}")
    if "\0" in request.target:
        raise CheckoutFlowError(f"invalid Target name: {request.target!r}")
    # One Flow for one Target: the Flow child would split a list and auto-select an
    # empty selector, resolving a Target the preflight never saw.
    if not request.target.strip() or "," in request.target:
        raise CheckoutFlowError(f"expected exactly one Target name: {request.target!r}")


def _refuse_unsafe(request: CheckoutFlowRequest) -> tuple[Path, Path, Path]:
    """Return the resolved checkout, Main Booley Directory and report directory.

    Raises before anything is created when the request is unsafe.
    """
    _refuse_malformed_request(request)
    checkout = request.checkout.resolve()
    if not checkout.is_dir():
        raise CheckoutFlowError(f"checkout is not a directory: {checkout}")
    # Explicit Project selection walks ancestors for ``.git``: a checkout at or below
    # any Git checkout (the live working tree above all) would capture the child.
    for candidate in (checkout, *checkout.parents):
        if has_git_worktree_marker(candidate):
            raise CheckoutFlowError(f"checkout {checkout} is inside the Git checkout {candidate}")
    main = request.main_booley_dir.resolve()
    state_dirs = [main]
    if os.environ.get("BOOLEY_DIR"):
        state_dirs.append(Path(os.environ["BOOLEY_DIR"]).resolve())
    for state_dir in state_dirs:
        # Identity too: the Sandbox mounts its Booley Directory under two spellings.
        if checkout.is_relative_to(state_dir) or booley_dir.contains(
            checkout, booley_dir=state_dir
        ):
            raise CheckoutFlowError(
                f"checkout {checkout} is inside the Booley Directory {state_dir}"
            )
    # The reverse too: shared state inside the checkout would vanish with it.
    if main.is_relative_to(checkout):
        raise CheckoutFlowError(f"Booley Directory {main} is inside the checkout {checkout}")
    report_dir = request.report_dir.resolve()
    if report_dir.is_relative_to(checkout):
        raise CheckoutFlowError(f"report directory {report_dir} is inside the checkout {checkout}")
    _require_own_booley_dir(checkout, main)
    return checkout, main, report_dir


def _require_own_booley_dir(checkout: Path, main: Path) -> None:
    """Refuse a checkout whose Booley configuration would not come from inside it.

    The child reads every input from the checkout's own Booley Directory. A commit
    without one would silently fall back to Main's (``BOOLEY_DIR``), and a
    ``[project].dir`` in an ancestor ``booley.toml`` would select a directory
    outside the checkout (or inside it, steered from outside). Either would make
    the run measure something other than the commit.
    """
    try:
        validate_environment()
    except (OSError, RuntimeError, ValueError) as exc:  # the runner's own environment
        raise CheckoutFlowError(f"the runner's environment is unusable: {exc}") from exc
    try:
        selected = booley_dir.resolve_authoritative_booley_dir(checkout)
        own = booley_dir.own_booley_dir(checkout)
    except (OSError, RuntimeError, ValueError) as exc:  # includes BooleyLayoutError
        raise CheckoutFlowError(
            f"checkout {checkout} has an unusable Booley configuration: {exc}"
        ) from exc
    if not selected.is_dir():
        # No Booley Directory in the commit: the child would fall back to Main's.
        raise CheckoutFlowError(
            f"checkout {checkout} has no Booley Directory of its own, so it would read "
            f"its Booley configuration from {main}; commit one inside the checkout"
        )
    selected = selected.resolve()
    if selected == checkout:
        raise CheckoutFlowError(
            f"checkout {checkout} selects its own root as its Booley Directory; "
            "use a directory inside the checkout"
        )
    # Only the checkout's own ``booley.toml`` may choose the directory: a selection
    # from an ancestor, even one landing inside the checkout, is steered from outside.
    if not selected.is_relative_to(checkout) or selected != own.resolve():
        raise CheckoutFlowError(
            f"checkout {checkout} would read its Booley configuration from {selected}, "
            "which its own booley.toml does not select inside it; commit a Booley "
            "Directory inside the checkout, remove any [project].dir above it and fix a "
            "[project].dir of its own that names a missing directory"
        )


def _enclosing_checkout(start: Path, outside: Path) -> Path | None:
    """The nearest Git checkout at or above *start* that is not at or below *outside*."""
    return next(
        (
            directory
            for directory in (start, *start.parents)
            if has_git_worktree_marker(directory) and not directory.is_relative_to(outside)
        ),
        None,
    )


def _live_roots(main: Path) -> list[LiveRoot]:
    """The directories that hold uncommitted work, most specific first.

    The Booley-issued Sandbox mounts the live working tree at ``/work`` and the Booley
    Directory at a separate mount, so the tree is not derivable from *main* there; other
    working trees are not mounted. A hand-written Sandbox's ``/work`` is the live tree only
    when it is a Git checkout (the image's empty ``WORKDIR`` is not); the others are the Git
    checkout around *main* or around the caller's working directory, outside the Booley
    Directory itself. The run is
    refused there when no such checkout is found, since nothing could be scanned for. A
    Booley Directory inside an unrelated repository, with the caller outside the live
    tree, makes that repository the only tree found: a limit of the derivation.
    """
    roots = [LiveRoot("Main Booley Directory", main)]
    if os.environ.get("BOOLEY_DIR"):
        roots.append(LiveRoot("BOOLEY_DIR", Path(os.environ["BOOLEY_DIR"]).resolve()))
    work_dir = Path(sandbox_layout.WORK_DIR)
    if runtime_context.runtime_location() is runtime_context.RuntimeLocation.ISSUED_SANDBOX:
        if not work_dir.is_dir():
            raise CheckoutFlowError(f"no live working tree found: {work_dir} is not mounted")
        trees = [work_dir]
    else:
        # Only a ``/work`` with a Git marker is a live tree here: the image's is empty.
        derived = [work_dir] if has_git_worktree_marker(work_dir) else []
        derived.extend(
            owner
            for start in (main, Path.cwd().resolve())
            if (owner := _enclosing_checkout(start, outside=main)) is not None
        )
        if not derived:
            raise CheckoutFlowError(
                f"no live working tree found: no Git checkout contains {main} "
                "or the working directory"
            )
        trees = list(dict.fromkeys(derived))
    return [*roots, *(LiveRoot("live working tree", tree) for tree in trees)]


def _refuse_live_inputs(checkout: Path, roots: list[LiveRoot]) -> None:
    """Raise when the checkout sits in a live root or one of its inputs reads from one."""
    for root in roots:
        # ``_refuse_unsafe`` walks ``.git`` markers, which an empty mounted one escapes.
        if booley_dir.contains(checkout, booley_dir=root.path) is not None:
            raise CheckoutFlowError(f"checkout {checkout} is inside the {root.label} {root.path}")
    findings = input_findings(checkout, roots)
    if findings:
        raise CheckoutFlowError("checkout run refused:\n" + "\n".join(findings))


def _pdk_root(roots: list[LiveRoot]) -> Path | None:
    """The caller's ``PRJ_LIB_DIR``, absolute and symlink-free; raise when it is in a live root.

    Resolved here because the child's working directory is the checkout: a relative
    value would name another directory there.
    """
    value = os.environ.get(PDK_ROOT_ENV)
    if not value:
        return None
    resolved = Path(value).resolve()
    for root in roots:
        if booley_dir.contains(resolved, booley_dir=root.path) is not None:
            raise CheckoutFlowError(
                f"checkout run refused: {PDK_ROOT_ENV} names {resolved}, "
                f"inside the {root.label} {root.path}"
            )
    return resolved


def _prepare_scratch(checkout: Path) -> Path:
    """Create the run's directory beside the checkout: ``home/``, ``tmp/``, ``runtime/`` and ``bin/git``."""
    scratch = Path(tempfile.mkdtemp(dir=checkout.parent, prefix=f".{checkout.name}.env-"))
    try:
        for name in ("home", "tmp", "runtime", "bin"):
            (scratch / name).mkdir()
        write_git_refusal(scratch / "bin")
    except BaseException:  # includes a Ctrl-C: the directory must not outlive the run
        shutil.rmtree(scratch, ignore_errors=True)
        raise
    return scratch


def _flow_arguments(request: CheckoutFlowRequest) -> list[str]:
    """The Flow's own arguments for *request*: its Target, its settings, coverage when asked."""
    settings = [
        part for name, value in request.settings.items() for part in (f"--{name}", str(value))
    ]
    return ["--target", request.target, *settings, *(["--coverage"] if request.coverage else [])]


def _launch(
    request: CheckoutFlowRequest,
    checkout: Path,
    main: Path,
    report_dir: Path,
    run_id: str,
    log_path: Path,
    environment: dict[str, str],
) -> subprocess.Popen[Any]:
    """Start the Flow child in the checkout with the run's *environment*."""
    command = [
        sys.executable,
        "-c",
        _BOOTSTRAP,
        str(_BOOLEY_SOURCE_ROOT),
        str(main),
        run_id,
        request.flow,
        *_flow_arguments(request),
        "--report-dir",
        str(report_dir / "flow-reports"),
    ]
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("ab") as log:
        process = subprocess.Popen(
            command,
            cwd=checkout,
            env=environment,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            **owned_group_kwargs(),
        )
        own_process_group(process)  # released when the child settles
    return process


def _run_preflight_child(
    command: list[str],
    checkout: Path,
    environment: dict[str, str],
    bound_s: float,
    log_path: Path,
    target: str,
) -> None:
    """Run the preflight child to completion; raise when it cannot start, hangs or fails."""
    try:
        with log_path.open("wb") as log:
            process = subprocess.Popen(
                command,
                cwd=checkout,
                env=environment,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                **owned_group_kwargs(),
            )
            own_process_group(process)
    except OSError as exc:
        raise CheckoutFlowError(
            f"the preflight of Target {target} could not start: {exc}"
        ) from exc
    try:
        process.wait(timeout=bound_s)
    except subprocess.TimeoutExpired as exc:
        _kill(process)
        raise CheckoutFlowError(
            f"checkout run refused: the preflight of Target {target} did not finish within {bound_s:g} s"
        ) from exc
    except BaseException:  # a caller's Ctrl-C: never leave the preflight running
        _kill(process)
        raise
    finally:
        release_process_group(process)
    if process.returncode != 0:
        tail = "\n".join(
            log_path.read_text(encoding="utf-8", errors="replace").splitlines()[
                -_PREFLIGHT_LOG_LINES:
            ]
        )
        raise CheckoutFlowError(
            f"checkout run refused: the preflight could not resolve Target {target}:\n{tail}"
        )


def _preflight(
    request: CheckoutFlowRequest,
    checkout: Path,
    roots: list[LiveRoot],
    scratch: Path,
    environment: dict[str, str],
) -> None:
    """Resolve the Target in the measurement environment; raise when it reads a live root."""
    target = request.target.strip()
    result_path, log_path = scratch / "preflight.json", scratch / "preflight.log"
    command = [
        sys.executable,
        "-c",
        _PREFLIGHT_BOOTSTRAP,
        str(_BOOLEY_SOURCE_ROOT),
        target,
        str(scratch / "tmp" / "preflight-build"),
        str(result_path),
    ]
    if request.timeout_s is None:
        bound_s: float = STANDALONE_TIMEOUT_S
    else:
        bound_s = max(request.timeout_s, _PREFLIGHT_MIN_S)
    _run_preflight_child(command, checkout, environment, bound_s, log_path, target)
    document = as_dict(json.loads(result_path.read_bytes())) or {}
    files = document.get("files")
    if isinstance(files, list):
        findings = resolved_findings(
            target,
            [str(entry) for entry in files],
            [str(entry) for entry in document.get("cores") or ()],
            checkout,
            roots,
        )
        if findings:
            raise CheckoutFlowError("checkout run refused:\n" + "\n".join(findings))


def _kill(process: subprocess.Popen[Any]) -> None:
    """End the child's whole process group and reap it."""
    force_group_termination(process, capture_process_group(process))
    process.wait()


def _resolved_paths(resolved: ResolvedTarget) -> dict[str, object]:
    """The paths a resolved Target reads: its files (with include paths) and its core files."""
    import yaml

    edam = as_dict(yaml.safe_load(resolved.edam_path.read_text(encoding="utf-8"))) or {}
    cores = as_dict(edam.get("cores")) or {}
    entries = [as_dict(item) or {} for item in edam.get("files") or ()]
    include_paths = [str(entry["include_path"]) for entry in entries if entry.get("include_path")]
    return {
        "files": [
            os.path.normpath(resolved.build_root / name)
            for name in (*(f.name for f in resolved.files), *include_paths)
        ],
        "cores": [
            os.path.normpath(resolved.build_root / str(entry["core_file"]))
            for entry in (as_dict(item) or {} for item in cores.values())
            if entry.get("core_file")
        ],
    }


def _report_resolution_failure(error: Exception) -> int:
    """Print the preflight's resolution failure; a missing source also names the hook route."""
    from booley.targets.domain import MissingSourceError

    print(error, file=sys.stderr)
    if isinstance(error, MissingSourceError):
        print(_MISSING_SOURCE_HINT, file=sys.stderr)
    return _START_FAILURE_EXIT_CODE


def preflight_main(argv: list[str] | None = None) -> int:
    """The preflight child: resolve the Target in the cwd and write the paths it reads.

    *argv* is ``<target> <build root> <result file>``. The result is JSON: ``files`` is
    null when no FuseSoC Target has that name (a Project Flow takes none), else the
    resolved file paths, and ``cores`` the core files that contributed, both lexical
    and absolute.
    """
    from booley.fusesoc import fusesoc_registry
    from booley.targets.catalog import TargetCatalog
    from booley.targets.domain import UnknownTargetError

    target, build_dir, result_file = sys.argv[1:] if argv is None else argv
    root = discover_project_root(Path.cwd(), explicit_selection=True) or Path.cwd()
    result: dict[str, object] = {"files": None, "cores": []}
    try:
        handle = TargetCatalog.build(root).select(target)
    except UnknownTargetError:
        pass
    except fusesoc_registry.FuseSocError as exc:
        return _report_resolution_failure(exc)
    else:
        try:
            resolved = fusesoc_registry.resolve_target_handle(
                handle, build_root=build_dir, export=False
            )
        except fusesoc_registry.FuseSocError as exc:
            return _report_resolution_failure(exc)
        result = _resolved_paths(resolved)
    Path(result_file).write_text(json.dumps(result), encoding="utf-8")
    return 0


def _stop(process: subprocess.Popen[Any]) -> None:
    """Interrupt the child so the Flow reaps its tools; kill the group if it does not end."""
    process.send_signal(signal.SIGINT)
    try:
        process.wait(timeout=STOP_GRACE_S)
    except subprocess.TimeoutExpired:
        _kill(process)
    except BaseException:  # a second Ctrl-C: never leave the Flow running
        _kill(process)
        raise


def _wait(process: subprocess.Popen[Any], timeout_s: float | None) -> bool:
    """Wait for the child; return whether the budget expired. A caller's Ctrl-C stops it first."""
    try:
        process.wait(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        _stop(process)
        return True
    except BaseException:
        _stop(process)
        raise
    return False


def _shell_status(returncode: int) -> int:
    """A shell's exit status for a process that died by signal."""
    return returncode if returncode >= 0 else 128 - returncode


def _read_reports(
    report_dir: Path, flow: str, run_id: str
) -> list[tuple[Path, dict[str, object]]]:
    """This run's numbered reports with their documents, oldest first; unreadable ones are skipped."""
    found: list[tuple[int, Path, dict[str, object]]] = []
    for path in (report_dir / "flow-reports" / flow).glob("*/report.json"):
        try:
            document = as_dict(json.loads(path.read_bytes()))
        except (OSError, ValueError):
            continue
        if (
            document is not None
            and document.get("run_id") == run_id
            and path.parent.name.isdigit()
        ):
            found.append((int(path.parent.name), path, document))
    return [(path, document) for _, path, document in sorted(found)]


def _settle_record(
    record: job_records.JobRecord, jobs_root: Path, returncode: int | None, *, timed_out: bool
) -> job_records.JobRecord:
    """Return the final record, failing one the child left running or that timed out."""
    try:
        final = job_records.read_record(record.run_id, jobs_root) or record
    except OSError:  # unreadable record: settle what this process knows
        final = record
    code = final.exit_code
    if code is None:
        code = _START_FAILURE_EXIT_CODE if returncode is None else _shell_status(returncode)
    # A child that finished ``done`` before the stop landed keeps its record.
    if final.status == job_records.STATUS_RUNNING or (
        timed_out and final.status != job_records.STATUS_DONE
    ):
        final.status = job_records.STATUS_FAILED
        final.exit_code = code
        final.ended_at = final.ended_at or utc_now_rfc3339()
        job_records.write_record(final, jobs_root)
    return final


def _flow_status(final: job_records.JobRecord, *, timed_out: bool) -> CheckoutFlowStatus:
    if timed_out and final.status != job_records.STATUS_DONE:
        return CheckoutFlowStatus.TIMED_OUT
    if final.status == job_records.STATUS_CANCELLED:
        return CheckoutFlowStatus.CANCELLED
    # The record decides: a child that exited 0 but left no ``done`` record failed.
    if final.status == job_records.STATUS_DONE:
        return CheckoutFlowStatus.PASSED
    return CheckoutFlowStatus.FAILED


def _implementation_baselines(
    reports: Sequence[tuple[Path, dict[str, Any]]],
    metrics: Mapping[str, FlowMetricValues],
    unavailable: Mapping[str, str],
    flow: str,
    run_id: str,
) -> dict[str, Mapping[str, Any]]:
    if not reports or not metrics or unavailable:
        return {}
    invocation_dir = reports[-1][0].parent
    baselines: dict[str, Mapping[str, Any]] = {}
    for target in metrics:
        baseline = read_implementation_baseline(
            invocation_dir, flow=flow, target=target, run_id=run_id
        )
        if baseline is not None:
            baselines[target] = baseline
    return baselines


def _result_from(
    request: CheckoutFlowRequest,
    run_id: str,
    final: job_records.JobRecord,
    log_path: Path,
    report_dir: Path,
    *,
    timed_out: bool,
) -> CheckoutFlowResult:
    """The caller's view of a settled run: outcome, this run's reports and their typed metrics."""
    reports = _read_reports(report_dir, request.flow, run_id)
    status = _flow_status(final, timed_out=timed_out)
    last = reports[-1][1] if reports else {}
    detail = as_dict(last.get("detail"))
    read = {} if detail is None else report_metric_values(request.flow, detail)
    metrics, unavailable = _split_unavailable(read)
    sim_read = (
        coverage_run_sim_metric_values(detail) if request.coverage and detail is not None else {}
    )
    sim_metrics, sim_unavailable = _split_unavailable(sim_read)
    excerpt = None
    if status is not CheckoutFlowStatus.PASSED or unavailable or not metrics:
        report_text = last.get("report_text")
        excerpt = _failure_excerpt(
            request.timeout_s if status is CheckoutFlowStatus.TIMED_OUT else None,
            unavailable,
            report_text if isinstance(report_text, str) else "",
            log_path,
        )
    return CheckoutFlowResult(
        run_id=run_id,
        status=status,
        exit_code=final.exit_code if final.exit_code is not None else _START_FAILURE_EXIT_CODE,
        reports=tuple(path for path, _ in reports),
        metrics=metrics,
        log=log_path,
        unavailable=unavailable,
        sim_metrics=sim_metrics,
        sim_unavailable=sim_unavailable,
        excerpt=excerpt,
        elapsed_s=as_float(last.get("elapsed_s")),
        implementation_baselines=_implementation_baselines(
            reports, metrics, unavailable, request.flow, run_id
        ),
    )


def _split_unavailable(
    read: Mapping[str, FlowMetricValues | MetricsUnavailable],
) -> tuple[dict[str, FlowMetricValues], dict[str, str]]:
    """Split a report's per-Target entries into typed values and unavailable reasons."""
    metrics: dict[str, FlowMetricValues] = {}
    unavailable: dict[str, str] = {}
    for target, value in read.items():
        if isinstance(value, MetricsUnavailable):
            unavailable[target] = value.reason
        else:
            metrics[target] = value
    return metrics, unavailable


def _failure_excerpt(
    timeout_s: float | None, unavailable: Mapping[str, str], report_text: str, log_path: Path
) -> str:
    """Why a run failed or measured nothing, from the Flow's own words, bounded.

    A timeout line (present when ``timeout_s`` is set, meaning the run timed out)
    comes first, then each unavailable Target's reason (500 characters), then the
    first 20 lines of the report text (2,000 characters), where a Flow puts its cause. A run that left no report text falls back to the last 20 lines of
    ``job.log``, which is where a child that died abruptly prints.
    """
    parts: list[str] = []
    if timeout_s is not None:
        parts.append(f"the run timed out after {timeout_s:g} s")
    parts.extend(
        f"{target}: {reason[:_EXCERPT_TARGET_CHARS]}" for target, reason in unavailable.items()
    )
    text = report_text.strip() or _log_tail(log_path)
    if text:
        parts.append("\n".join(text.splitlines()[:_EXCERPT_LINES])[:_EXCERPT_TEXT_CHARS])
    return "\n".join(parts)


def _log_tail(log_path: Path) -> str:
    """The last lines of ``job.log``, read from its last 16 KiB; empty when unreadable."""
    try:
        with log_path.open("rb") as log:
            log.seek(0, os.SEEK_END)
            log.seek(max(0, log.tell() - _LOG_TAIL_BYTES))
            data = log.read()
    except OSError:
        return ""
    lines = data.decode("utf-8", errors="replace").strip().splitlines()
    return "\n".join(lines[-_EXCERPT_LINES:])


@dataclass
class CheckoutFlowChild:
    """A started Flow child: poll it, stop it, and settle it into a result.

    The scheduler of a measurement drives many of these without blocking on any one.
    """

    process: subprocess.Popen[Any]
    request: CheckoutFlowRequest
    run_id: str
    record: job_records.JobRecord
    jobs_root: Path
    log_path: Path
    report_dir: Path
    scratch: Path
    started_at: float = field(default_factory=time.monotonic)
    timed_out: bool = False
    _result: CheckoutFlowResult | None = field(default=None, init=False)

    @property
    def pid(self) -> int:
        """The child's process id: the owner of its admission claim."""
        return self.process.pid

    def poll(self) -> bool:
        """Return True once the child has ended; stop it first when its budget has expired."""
        if self.process.poll() is not None:
            return True
        timeout_s = self.request.timeout_s
        if timeout_s is not None and time.monotonic() - self.started_at >= timeout_s:
            self.timed_out = True
            _stop(self.process)
            return True
        return False

    def interrupt(self) -> None:
        """Send the child SIGINT without waiting; the Flow reaps its tools on it."""
        if self.process.poll() is None:
            self.process.send_signal(signal.SIGINT)

    def wait(self, timeout_s: float) -> bool:
        """Return whether the child ended within *timeout_s* seconds."""
        try:
            self.process.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            return False
        return True

    def kill(self) -> None:
        """End the child's whole process group and reap it."""
        _kill(self.process)

    def settle(self) -> CheckoutFlowResult:
        """Settle the Job record, build the result and remove the scratch; idempotent."""
        release_process_group(self.process)
        if self._result is None:
            final = _settle_record(
                self.record, self.jobs_root, self.process.returncode, timed_out=self.timed_out
            )
            shutil.rmtree(self.scratch, ignore_errors=True)
            self._result = _result_from(
                self.request,
                self.run_id,
                final,
                self.log_path,
                self.report_dir,
                timed_out=self.timed_out,
            )
        return self._result


@dataclass
class PreparedCheckoutFlow:
    """A run whose refusals are behind it and whose scratch space exists: nothing has started."""

    request: CheckoutFlowRequest
    checkout: Path
    main: Path
    report_dir: Path
    scratch: Path
    environment: dict[str, str]

    def start(self) -> CheckoutFlowChild:
        """Write the Job record and launch the child.

        Raises:
            CheckoutFlowError: the child could not be started; the record is failed and the
                scratch space removed.
        """
        request, main = self.request, self.main
        run_id = job_records.make_run_id(request.flow, compact_utc_now(), 1)
        log_path = standalone_log_path(main, run_id)
        jobs_root = standalone_jobs_dir(main)
        record = job_records.JobRecord(
            run_id=run_id,
            endpoint=request.flow,
            started_at=utc_now_rfc3339(),
            timeout_s=STANDALONE_TIMEOUT_S
            if request.timeout_s is None
            else math.ceil(request.timeout_s),
            argv=["booley", "flow", request.flow, *_flow_arguments(request)],
            report_root=str(self.report_dir),
            client=request.client,
            thread=request.thread,
        )
        try:
            job_records.write_record_strict(record, jobs_root)
            register_job(main, run_id, request.flow)
            process = _launch(
                request, self.checkout, main, self.report_dir, run_id, log_path, self.environment
            )
        except OSError as exc:
            # Best effort: an unwritable log must not stop the record turning failed.
            with contextlib.suppress(OSError), log_path.open("ab") as log:
                log.write(f"Checkout Flow not started: {exc}\n".encode())
            record.status = job_records.STATUS_FAILED
            record.exit_code = _START_FAILURE_EXIT_CODE
            record.ended_at = utc_now_rfc3339()
            job_records.write_record(record, jobs_root)
            self.discard()
            raise CheckoutFlowError(f"Flow {request.flow!r} could not be started: {exc}") from exc
        return CheckoutFlowChild(
            process, request, run_id, record, jobs_root, log_path, self.report_dir, self.scratch
        )

    def discard(self) -> None:
        """Remove the scratch space of a run that never started."""
        shutil.rmtree(self.scratch, ignore_errors=True)


_MISSING_SOURCE_HINT = (
    "hint: the measurement checkout holds only the commit's files; an input the Project "
    "builds reaches it only through the post-setup hook (.booley/hooks/post-setup.*), "
    "which runs there before this check"
)


def _run_environment(main: Path, scratch: Path, pdk_root: Path | None) -> dict[str, str]:
    """The scrubbed environment of every process that runs in the checkout."""
    return measurement_environment(
        os.environ,
        main_booley_dir=main,
        home=scratch / "home",
        tmp=scratch / "tmp",
        runtime=scratch / "runtime",
        git_refusal=scratch / "bin",
        pdk_root=pdk_root,
    )


def run_post_setup_hook(checkout: Path, main: Path, *, slug: str, log: Path) -> None:
    """Run the Project's post-setup hook in *checkout*, in the measurement environment.

    The export holds only tracked files, so an input the Project builds reaches the
    checkout only through this hook. It runs before any Target is read; its output is
    echoed to stderr and written to *log*. Nothing runs without a hook.

    Raises:
        CheckoutFlowError: the hook is a link into a live root, or it failed or timed out.
        FlowConfigError: the checkout's Flow settings are unreadable.
    """
    hook = find_post_setup_hook(checkout)
    if hook is None:
        return
    # The children repeat this scan, but they run after the hook: no live code may execute.
    roots = _live_roots(main)
    _refuse_live_inputs(checkout, roots)
    pdk_root = _pdk_root(roots)
    shown = os.path.relpath(hook, checkout)
    print(f"Running post-setup hook {shown} (log: {log})...", file=sys.stderr)
    scratch = _prepare_scratch(checkout)
    try:
        result = prepare_project(
            checkout,
            checkout,
            slug=slug,
            sim_flow_enabled=flow_enabled("sim", checkout),
            log=log,
            environment=_run_environment(main, scratch, pdk_root),
        )
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    if not result.ok:
        raise CheckoutFlowError(
            f"checkout run refused: the post-setup hook {shown} failed in the measurement "
            f"checkout: {result.error}; log: {log}"
        )


def prepare_checkout_flow(request: CheckoutFlowRequest) -> PreparedCheckoutFlow:
    """Refuse an unsafe request and preflight the Target; start nothing and write no record.

    Raises:
        CheckoutFlowError: the request is refused or an input reads a live root. The
            scratch space is removed first.
    """
    checkout, main, report_dir = _refuse_unsafe(request)
    request = replace(request, flow=canonical(request.flow))  # the CLI reports under this name
    roots = _live_roots(main)
    _refuse_live_inputs(checkout, roots)
    pdk_root = _pdk_root(roots)
    scratch = _prepare_scratch(checkout)
    try:
        environment = _run_environment(main, scratch, pdk_root)
        _preflight(request, checkout, roots, scratch, environment)
    except BaseException:  # includes a Ctrl-C: the directory must not outlive the run
        shutil.rmtree(scratch, ignore_errors=True)
        raise
    return PreparedCheckoutFlow(request, checkout, main, report_dir, scratch, environment)


def run_checkout_flow(request: CheckoutFlowRequest) -> CheckoutFlowResult:
    """Run the Flow in the checkout and return its outcome, reports and typed metrics.

    Raises:
        CheckoutFlowError: the request is refused, an input reads a live root, or the
            child cannot be started. A refusal leaves no Job record.
    """
    prepared = prepare_checkout_flow(request)
    try:
        child = prepared.start()
        try:
            child.timed_out = _wait(child.process, prepared.request.timeout_s)
        finally:
            result = child.settle()
        return result
    finally:
        prepared.discard()


def _run_flow_cli(flow: str, flow_argv: list[str]) -> int:
    """Run ``booley flow`` with the working directory as the explicitly selected Project Root."""
    from booley.harness import booley as booley_cli

    sys.argv = ["booley", "--project", str(Path.cwd()), "flow", flow, *flow_argv]
    return booley_cli.main()


def child_main(argv: list[str] | None = None) -> int:
    """The child half: adopt the Job record the parent wrote and run the Flow in the cwd.

    *argv* is ``<main booley dir> <run id> <flow> [flow arguments...]``.
    """
    main_dir, run_id, flow, *flow_argv = sys.argv[1:] if argv is None else argv
    job = StandaloneJob.adopt(Path(main_dir), run_id)
    if job is None:
        print(f"ERROR: Checkout Flow record not found: {run_id}", file=sys.stderr)
        return _START_FAILURE_EXIT_CODE
    # Its own run id: the CLI then sees a nested run and writes no second record.
    os.environ[RUN_ID_ENV] = run_id
    # fd 1 is the block-buffered ``job.log``: a live log would stay empty.
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(line_buffering=True)
    return job.run(lambda: _run_flow_cli(flow, flow_argv))
