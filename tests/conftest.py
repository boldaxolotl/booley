"""Shared fixtures for infrastructure unit tests.

Stand-ins here: the terminal, the host memory, the Sandbox venue check, the native B-Wave
binary, the Sandbox owner inventory, the Feature Flag registry and Project Root
discovery (rows of docs/internals/TEST_FAKES.md).
"""

from __future__ import annotations

import io
import os
import shutil
import sys
import tempfile
from collections.abc import Callable, Generator, Iterator, Mapping
from contextlib import ExitStack
from pathlib import Path, PureWindowsPath
from typing import Any, BinaryIO

import pytest

from tests.memory_budget_support import measure_or_fall_back, pin_budget
from tests.python_command_support import interpreter_first_path, python_path_entry

_SOURCE_ROOT = Path(__file__).resolve().parents[1]
_SCRIPTS_DIR = _SOURCE_ROOT / ".github" / "scripts"

# Ensure src/ and .github/scripts/ are importable (fallback when not installed via pip install -e .)
sys.path.insert(0, str(_SOURCE_ROOT / "src"))
if _SCRIPTS_DIR.is_dir() and str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

pytest_plugins = [
    "tests.timeout_evidence",
    "tests.timeout_headroom",
    "tests.sandbox_only",
    "tests.os_specific",
    "tests.thread_leak_guard",
    "tests.docker_cli_guard_plugin",
]


@pytest.fixture(autouse=True)
def adapter_subprocesses_import_this_checkout(monkeypatch: pytest.MonkeyPatch) -> None:
    """A launched ``python3 -m booley.flows.sim.backends.*`` must run this checkout."""
    monkeypatch.setenv(
        "PYTHONPATH",
        os.pathsep.join(filter(None, (str(_SOURCE_ROOT / "src"), os.environ.get("PYTHONPATH")))),
    )


# Git settings every Git child of the suite runs with, exported as command-scope
# configuration (``GIT_CONFIG_COUNT`` / ``GIT_CONFIG_KEY_n`` / ``GIT_CONFIG_VALUE_n``).
#
# Why: a Git command can detach ``git maintenance`` / ``gc`` that outlives its test
# and keeps ``objects/maintenance.lock`` open in the test's directory (#3120), which
# breaks cleanup (WinError 32 on Windows) and leaks processes.
#
# How: command scope outranks every file scope, so the setting holds whichever
# global/system file a test selects with ``GIT_CONFIG_GLOBAL``/``GIT_CONFIG_NOSYSTEM``.
# ``pytest_configure`` exports it before workers start, and ``isolated_git_excludes``,
# ``reset_git_command_config`` and ``add_git_command_config`` keep it when a test
# rewrites command scope.
#
# Known gaps (not covered by this setting):
# - ``src/booley/runtime/commit_export.py`` replaces command scope with
#   ``GIT_CONFIG_COUNT=0`` / ``GIT_CONFIG_PARAMETERS=""`` for its shadow-repository Git.
# - ``src/booley/runtime/incontainer_git_identity_cleanup.py`` strips every
#   ``GIT_CONFIG_*`` for its ``git config --file`` reads.
# - ``src/booley/runtime/incontainer_git_identity.py`` defines the Sandbox container's
#   own ``GIT_CONFIG_COUNT=2`` identity environment; it governs Git inside a Sandbox,
#   not the host children the suite starts.
# - Git itself drops ``GIT_CONFIG_COUNT``/``GIT_CONFIG_PARAMETERS`` for the receiving
#   process on local-path transports (``local_repo_env``), so ``receive-pack`` /
#   ``upload-pack`` of a push or fetch to a local path runs without these settings.
# - An inherited ``GIT_CONFIG_PARAMETERS`` (what ``git -c`` exports) is read after the
#   numbered entries, so one that sets these keys overrides them.
# - Test helpers build a child environment from scratch instead of inheriting it, for
#   example ``tests/qa/test_uart_evaluator.py`` and
#   ``tests/runtime/test_incontainer_git_identity.py``. ``sandbox_git`` in
#   ``tests/harness/test_doctor_sandbox_git_identity.py`` clears command scope because
#   it needs exact contents.
_SESSION_GIT_COMMAND_CONFIG: tuple[tuple[str, str], ...] = (
    ("maintenance.auto", "false"),
    ("gc.auto", "0"),
)


def _git_command_entries(environ: Mapping[str, str]) -> list[tuple[str, str]]:
    """Return the ``(key, value)`` command-scope pairs Git reads from ``environ``.

    Git reads an empty ``GIT_CONFIG_COUNT`` as 0. A non-numeric count raises
    ``ValueError`` and a count above the entries present raises ``KeyError``, just
    as Git rejects both.
    """
    count = int(environ.get("GIT_CONFIG_COUNT") or "0")
    return [
        (environ[f"GIT_CONFIG_KEY_{index}"], environ[f"GIT_CONFIG_VALUE_{index}"])
        for index in range(count)
    ]


def _disable_git_auto_maintenance_for_children() -> None:
    """Append the session settings to the command scope child processes inherit.

    Idempotent: a key whose effective (last) value already is the wanted one is not
    appended again, so xdist workers re-running it on an inherited
    environment add nothing. Inherited entries stay.
    """
    entries = _git_command_entries(os.environ)
    for key, value in _SESSION_GIT_COMMAND_CONFIG:
        effective = [entry_value for name, entry_value in entries if name.lower() == key]
        if effective and effective[-1] == value:
            continue
        os.environ[f"GIT_CONFIG_KEY_{len(entries)}"] = key
        os.environ[f"GIT_CONFIG_VALUE_{len(entries)}"] = value
        entries.append((key, value))
    os.environ["GIT_CONFIG_COUNT"] = str(len(entries))


def add_git_command_config(monkeypatch: pytest.MonkeyPatch, key: str, value: str) -> None:
    """Append ``key=value`` to the command scope, keeping the entries already there.

    The last entry for a key wins, so the test's value takes effect while the
    session's auto-maintenance settings stay in place.
    """
    index = len(_git_command_entries(os.environ))
    monkeypatch.setenv(f"GIT_CONFIG_KEY_{index}", key)
    monkeypatch.setenv(f"GIT_CONFIG_VALUE_{index}", value)
    monkeypatch.setenv("GIT_CONFIG_COUNT", str(index + 1))


def reset_git_command_config(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the command scope exactly the session's settings, dropping inherited ones.

    For fixtures that isolate the host's inherited policy: inherited entries beyond
    the session's are ignored once ``GIT_CONFIG_COUNT`` is lowered. Leaves
    ``GIT_CONFIG_PARAMETERS`` alone.
    """
    for index, (key, value) in enumerate(_SESSION_GIT_COMMAND_CONFIG):
        monkeypatch.setenv(f"GIT_CONFIG_KEY_{index}", key)
        monkeypatch.setenv(f"GIT_CONFIG_VALUE_{index}", value)
    monkeypatch.setenv("GIT_CONFIG_COUNT", str(len(_SESSION_GIT_COMMAND_CONFIG)))


@pytest.fixture(scope="session")
def _python_shim_entry(tmp_path_factory: pytest.TempPathFactory) -> str:
    """Write the bare ``python``/``python3`` shims once per session (xdist worker).

    Returns the PATH entry on which both names run the test interpreter.
    """
    return python_path_entry(tmp_path_factory.mktemp("python-shim"))


@pytest.fixture(autouse=True)
def subprocesses_run_the_test_interpreter(
    monkeypatch: pytest.MonkeyPatch, _python_shim_entry: str
) -> None:
    """A launched bare ``python3``, ``python`` or ``fusesoc`` must come from the test interpreter.

    Production launches adapters as ``python3 -m booley...``, and tests may run a
    bare ``fusesoc``; both resolve from ``PATH``, which on a developer host finds
    the system interpreter and a user-site FuseSoC. Putting the interpreter shims and
    its scripts directory first makes children independent of the host. Tests that
    set their own ``PATH`` keep precedence. Like the ``PYTHONPATH`` fixture, this
    covers test bodies and function-scoped fixtures, not module or session
    fixtures, import-time ``PATH`` captures, or a test's own ``monkeypatch.undo()``.
    """
    monkeypatch.setenv(
        "PATH", interpreter_first_path(_python_shim_entry, os.environ.get("PATH", os.defpath))
    )


@pytest.fixture
def monkeypatch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    """Undo every patch before ``tmp_path`` is torn down.

    ``tmp_path`` is requested first, so it is finalized last: patches of
    ``os.scandir``, ``os.walk`` or ``os.close`` are gone before the lock walk
    in the ``tmp_path`` override below and before pytest deletes a passing
    test's directory under ``tmp_path_retention_policy = "failed"``.
    """
    return monkeypatch


@pytest.fixture
def isolated_git_attributes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Attribute boundary tests select their own policy instead of the host's."""
    monkeypatch.setenv("GIT_ATTR_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "isolated-git.config"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "isolated-xdg"))


@pytest.fixture
def isolated_git_excludes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, isolated_git_attributes: None
) -> Path:
    """Return an empty excludes file without inherited command-scope Git policy.

    The suite's auto-maintenance settings are the only command-scope entries kept.
    """
    for key in tuple(os.environ):
        if key.startswith("GIT_CONFIG_") and key not in {
            "GIT_CONFIG_GLOBAL",
            "GIT_CONFIG_NOSYSTEM",
        }:
            monkeypatch.delenv(key)
    reset_git_command_config(monkeypatch)
    empty = tmp_path / "empty-excludes"
    empty.write_bytes(b"")
    return empty


def running_as_root() -> bool:
    """Whether the test process is POSIX root, which ignores permission bits.

    Hosts without ``os.geteuid`` have no root user in that sense.
    """
    geteuid = getattr(os, "geteuid", None)
    return geteuid is not None and geteuid() == 0


def symlink_or_skip(link: Path, target: Path | str, **kwargs: object) -> None:
    """``link.symlink_to(target)``, skipping the test if the OS forbids it.

    Real symlink creation needs a privilege a stock Windows host lacks without
    Developer Mode / an elevated shell (``[WinError 1314] A required privilege
    is not held``). These code paths genuinely require symlinks, so skipping is
    honest — and lossless where they run in-container (Linux) in production.
    """
    try:
        link.symlink_to(target, **kwargs)  # type: ignore[arg-type]
    except OSError as exc:  # WinError 1314: needs Developer Mode / admin
        pytest.skip(f"symlink creation unavailable on this host: {exc}")


def require_symlinks(tmp_path: Path) -> None:
    """Skip the test when this host cannot create symlinks.

    For tests that reach a *production* code path which creates (or, like
    ``deploy_skills``, silently swallows a failure to create) symlinks — probe
    up front rather than asserting on the swallowed outcome.
    """
    probe = tmp_path / "__symlink_probe__"
    try:
        probe.symlink_to(tmp_path)
    except OSError as exc:  # WinError 1314: needs Developer Mode / admin
        pytest.skip(f"symlink creation unavailable on this host: {exc}")
    else:
        probe.unlink()


# Generous per-test ceiling: only true hangs (a wedged subprocess or an
# unbounded stall loop) exceed it, so it never flakes a healthy test.
# CI passes --timeout=60 instead, or 120 on Windows where
# BOOLEY_TEST_TIME_SCALE is 2 (see ``tests/time_budget.py`` and
# ``.github/ci/README.md#test-time-budgets``); raise one test's budget with
# ``@pytest.mark.timeout(N)``. On Windows an expired budget kills the whole xdist
# worker with no traceback, so size N by the rule in ``tests/timeout_headroom.py``
# (3x the slowest Windows CI duration, from the ``time`` values in the
# ``junit-windows-*`` and ``full-junit-windows-latest-*`` artifacts). The Windows
# legs warn above 50% of the budget; the budget itself is the hard limit.
_DEFAULT_TEST_TIMEOUT_S = 120
_XDIST_WORKER_TEMP: Path | None = None


def _xdist_worker_temp_base() -> Path:
    """Return the parent directory for worker-specific temporary roots."""
    base = Path(os.environ.get("RUNNER_TEMP") or tempfile.gettempdir())
    if sys.platform != "win32":
        return base

    workspace = Path.cwd()
    if PureWindowsPath(base).drive.casefold() != PureWindowsPath(workspace).drive.casefold():
        # FuseSoC's Edalizer relativizes core files against its workspace and
        # Windows refuses to relativize across volumes. Keep tmp_path fixtures
        # on the checkout's drive when the system temp directory is elsewhere.
        return workspace
    return base


def _isolate_xdist_worker_temp() -> None:
    """Give each xdist worker a subprocess-visible temporary directory.

    Some production paths intentionally persist runtime-local state beneath
    ``tempfile.gettempdir()``. Separate xdist processes must not share those
    files: tests in one worker otherwise delete or replace another worker's
    B-Wave session registry. Updating both ``tempfile.tempdir`` and the
    platform temp environment keeps in-process code and child Python/Rust
    commands on the same worker-specific root.
    """
    global _XDIST_WORKER_TEMP

    worker_id = os.environ.get("PYTEST_XDIST_WORKER")
    run_id = os.environ.get("PYTEST_XDIST_TESTRUNUID")
    if not worker_id or not run_id:
        return

    base = _xdist_worker_temp_base()
    worker_temp = base / f"booley-pytest-{run_id}-{worker_id}"
    worker_temp.mkdir(parents=True, exist_ok=True)
    for variable in ("TMPDIR", "TEMP", "TMP"):
        os.environ[variable] = str(worker_temp)
    tempfile.tempdir = str(worker_temp)
    _XDIST_WORKER_TEMP = worker_temp


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--test-profile",
        choices=("python", "full"),
        default=None,
        help="Source tests: python excludes native B-Wave; full preflights it",
    )


def _validate_full_selection(config: pytest.Config) -> None:
    """A full profile must collect the complete source suite."""
    options = config.option
    filtered = any(
        (
            options.markexpr,
            options.keyword,
            options.deselect,
            options.ignore,
            options.ignore_glob,
            options.lf,
            options.stepwise,
            options.stepwise_skip,
            options.stepwise_reset,
        )
    )
    paths = [Path(arg).resolve() for arg in config.args]
    if filtered or paths != [(_SOURCE_ROOT / "tests").resolve()]:
        raise pytest.UsageError(
            "full profile requires the complete tests/ suite without filters; use unprofiled pytest for diagnostics"
        )


def _configure_test_profile(config: pytest.Config) -> None:
    profile = config.getoption("--test-profile")
    if profile == "python":
        expression = config.option.markexpr
        config.option.markexpr = (
            f"({expression}) and not native_bwave" if expression else "not native_bwave"
        )
    if profile == "full" and not hasattr(config, "workerinput") and not config.option.help:
        _validate_full_selection(config)
        from test_profiles import BWAVE_BUILD, native_test_problem

        problem = native_test_problem(_SOURCE_ROOT)
        if problem:
            raise pytest.UsageError(f"{problem}; run {' '.join(BWAVE_BUILD)}")


@pytest.fixture(autouse=True)
def _native_source_test_binary(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    if request.node.get_closest_marker("native_bwave"):
        from test_profiles import native_test_binary

        binary = native_test_binary(_SOURCE_ROOT)
        monkeypatch.setenv("BOOLEY_BWAVE_BIN", str(binary))
        from tests.bwave.native_binary import require_exact_binary

        # Wrapper first, so its first import binds the real resolver (#5931).
        monkeypatch.setattr(
            "booley.bwave.native_query.native_bwave_binary", lambda: require_exact_binary(binary)
        )
        monkeypatch.setattr(
            "booley.runtime.paths.native_bwave_binary",
            lambda: binary if binary.is_file() else None,
        )


@pytest.fixture
def real_store_check() -> None:
    """Opt out of ``_native_store_check``: the test supplies the verdict command."""


@pytest.fixture(autouse=True)
def _native_store_check(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    if (
        request.node.get_closest_marker("native_bwave")
        or "real_store_check" in request.fixturenames
    ):
        return
    from tests.bwave.native_binary import fixture_store_structure

    monkeypatch.setattr(
        "booley.bwave.waveform_store._native_structure",
        fixture_store_structure,  # boundary: native B-Wave verdict command
        raising=False,  # a base without the boundary still collects these tests
    )


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_makereport(
    item: pytest.Item, call: pytest.CallInfo[Any]
) -> Generator[None, pytest.TestReport, pytest.TestReport]:
    report = yield
    if (
        item.config.getoption("--test-profile") == "full"
        and item.get_closest_marker("native_bwave")
        and report.skipped
        and not hasattr(report, "wasxfail")
        and not (os.name != "posix" and "FIFO requires POSIX" in str(report.longrepr))
    ):
        report.outcome = "failed"
        report.longrepr = f"Full profile requires native test execution: {report.longrepr}"
    return report


def pytest_configure(config: pytest.Config) -> None:
    """Bound every test's wall-clock so a hang fails loudly instead of wedging
    the whole suite.

    Requires the ``pytest-timeout`` dev dependency. When that plugin is absent
    this is a deliberate no-op that emits *no* config warning, keeping the suite
    warning-free (principle 12) in bare environments.

    Also exports the session's Git auto-maintenance settings to every child.
    """
    _disable_git_auto_maintenance_for_children()
    _configure_test_profile(config)
    prune_orphan_basetemps(config)
    _begin_coverage_stamp(config)
    # Imported here: pytest_plugins must load it first for assertion rewriting.
    from tests.timeout_headroom import timeout_plugin_loaded

    _isolate_xdist_worker_temp()
    _configure_time_budgets(config, timeout_plugin_loaded(config))


def _configure_time_budgets(config: pytest.Config, timeout_loaded: bool) -> None:
    """Validate the time scale and keep the per-test limit above the hang guard.

    A hung child can outlive its own deadline by the fixed kill-and-drain time,
    so the per-test limit must be at least twice the hang guard (and at least
    60 s, today's CI value, whatever the factor). Runs that execute no test
    (``--help``) are never refused.
    """
    if config.option.help:
        return
    from tests.time_budget import TimeScaleError, hang_guard_s, time_scale

    try:
        time_scale()
        minimum = max(2 * hang_guard_s(), 60)
    except TimeScaleError as exc:
        raise pytest.UsageError(str(exc)) from exc
    if not timeout_loaded:
        return
    from pytest_timeout import get_env_settings

    timeout = get_env_settings(config).timeout
    if timeout is None:
        timeout = config.option.timeout = max(_DEFAULT_TEST_TIMEOUT_S, minimum)
    if 0 < timeout < minimum:
        raise pytest.UsageError(
            f"--timeout={timeout:g} is below twice the hang guard ({hang_guard_s()} s at "
            f"BOOLEY_TEST_TIME_SCALE={time_scale():g}); a hung child would outlive the "
            "per-test limit and kill the worker without naming the test. "
            f"Pass --timeout={minimum} or more."
        )


def prune_orphan_basetemps(config: pytest.Config) -> None:
    """Claim and record this checkout's tools-cache basetemp; prune those of removed checkouts.

    Controller only: xdist workers share the controller's basetemp, and one
    prune per session is enough. See ``.github/scripts/pytest_basetemp.py``.
    """
    if hasattr(config, "workerinput"):
        return
    from pytest_basetemp import BasetempLockError, record_and_prune

    stack = ExitStack()
    try:
        stack.enter_context(record_and_prune(config.option.basetemp, _SOURCE_ROOT))
    except BasetempLockError as exc:
        raise pytest.UsageError(str(exc)) from exc
    config.add_cleanup(stack.close)


# (report, fingerprint) of a controller run that writes Cobertura XML; see
# .github/scripts/changed_line_coverage.py.
_COVERAGE_STAMP = pytest.StashKey[tuple[Path, str]]()
_SESSION_PASSED = pytest.StashKey[bool]()


def _begin_coverage_stamp(config: pytest.Config) -> None:
    """Invalidate a pytest-cov XML report's stamp before this run rewrites it."""
    reports = getattr(config.option, "cov_report", None)  # absent without pytest-cov
    xml = reports.get("xml") if isinstance(reports, dict) else None
    if not xml or hasattr(config, "workerinput"):
        return
    from changed_line_coverage import begin_stamp

    report = Path(xml).resolve()
    config.stash[_COVERAGE_STAMP] = (report, begin_stamp(_SOURCE_ROOT, report))


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    """Remember whether the run passed; pytest-cov writes its XML after this."""
    session.config.stash[_SESSION_PASSED] = exitstatus == pytest.ExitCode.OK


def pytest_unconfigure(config: pytest.Config) -> None:
    """Stamp a green run's coverage report, then remove the worker-only temp root."""
    global _XDIST_WORKER_TEMP

    stamp = config.stash.get(_COVERAGE_STAMP, None)
    if stamp is not None and config.stash.get(_SESSION_PASSED, False):
        from changed_line_coverage import finish_stamp

        finish_stamp(_SOURCE_ROOT, *stamp)

    if _XDIST_WORKER_TEMP is not None:
        shutil.rmtree(_XDIST_WORKER_TEMP)
        _XDIST_WORKER_TEMP = None
        tempfile.tempdir = None


_FLOW_PUBLICATIONS = pytest.StashKey[list[tuple[str, Any]]]()


@pytest.fixture(autouse=True)
def _track_flow_invocations(request: pytest.FixtureRequest) -> Iterator[None]:
    """Record each Flow invocation's publication stack for the teardown lock check below.

    Minimal CI environments (for example the production-image smoke jobs) lack
    Flow dependencies such as PyYAML. No Flow invocation can exist there, so the
    fixture tracks nothing instead of failing every test's setup.
    """
    try:
        from booley.flows.base import BuiltinFlow
    except ModuleNotFoundError:
        yield
        return

    stacks = request.node.stash.setdefault(_FLOW_PUBLICATIONS, [])
    # private: autouse tracking of every Flow publication; no public hook fires per invocation.
    start = getattr(BuiltinFlow, "_start_invocation", None)
    if start is None:  # a Flow without an invocation-start hook has no stack to track
        yield
        return

    def tracking_start(flow: BuiltinFlow, *args: Any, **kwargs: Any) -> None:
        start(flow, *args, **kwargs)
        stacks.append((flow.name, flow.publication_resources))

    with pytest.MonkeyPatch.context() as patch:
        # private: same hook as above, wrapped for this test only.
        patch.setattr(BuiltinFlow, "_start_invocation", tracking_start)
        yield


# Open (path, read handle) pairs for the invocation locks found under tmp_path.
_INVOCATION_LOCKS = pytest.StashKey[list[tuple[Path, BinaryIO]]]()


@pytest.fixture
def tmp_path(tmp_path: Path, request: pytest.FixtureRequest) -> Iterator[Path]:
    """Hold read handles on invocation locks before pytest deletes a passing test's tmp_path.

    ``tmp_path_retention_policy = "failed"`` removes the directory of a passing
    test in pytest's own ``tmp_path`` finalizer, before the teardown guard below
    walks it.  This fixture tears down first, so the guard can still probe locks
    a passing test leaked.  It only sees locks created while the test ran under
    the directory this fixture yields.
    """
    yield tmp_path
    if sys.platform != "win32":
        from tests.file_lock_probe import open_invocation_locks

        request.node.stash[_INVOCATION_LOCKS] = open_invocation_locks(tmp_path)


def _publication_leaks(
    stacks: list[tuple[str, Any]], locks: list[tuple[Path, BinaryIO]]
) -> list[str]:
    """Observe callbacks and locks before emergency cleanup can hide a leak."""
    # ExitStack has no public callback-count API; this is test-only introspection.
    leaks = [
        f"Flow invocation {name!r} ({id(stack):#x}) has publication callbacks"
        for name, stack in stacks
        if stack._exit_callbacks
    ]
    if locks:
        from tests.file_lock_probe import handle_lock_is_held

        leaks.extend(
            f"Simulation invocation lock still held: {path}"
            for path, handle in locks
            if handle_lock_is_held(handle)
        )
    return leaks


@pytest.hookimpl(wrapper=True)
def pytest_runtest_teardown(item: pytest.Item) -> Iterator[None]:
    """Detect leaked publication resources, then close every tracked stack.

    Direct Flow calls must own their publication scope. Probe the held lock
    handles after all fixture finalizers so test patches of Path or fcntl are
    no longer active.
    Emergency cleanup still runs when a finalizer or the leak probe fails.
    """
    try:
        return (yield)
    finally:
        stacks = item.stash.get(_FLOW_PUBLICATIONS, [])
        locks = item.stash.get(_INVOCATION_LOCKS, [])
        try:
            leaks = _publication_leaks(stacks, locks)
        finally:
            with ExitStack() as cleanup:
                for _name, handle in locks:
                    cleanup.callback(handle.close)
                for _name, stack in stacks:
                    cleanup.callback(stack.close)
        if leaks:
            pytest.fail("Publication resources leaked past the test:\n" + "\n".join(leaks))


@pytest.fixture
def pinned_project_root(tmp_path: Path) -> Path | None:
    """The Project Root ``pin_project_root`` answers; override with None for real discovery."""
    return tmp_path


@pytest.fixture
def pin_project_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pinned_project_root: Path | None
) -> None:
    """Run in tmp_path as the Booley Directory with Project Root discovery pinned."""
    from booley.runtime import shared_infra

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("BOOLEY_DIR", str(tmp_path))
    if pinned_project_root is not None:
        # No public input pins the root: a synthetic tmp_path proves no checkout ownership.
        monkeypatch.setattr(
            shared_infra, "resolve_project_root", lambda fallback_dir=None: pinned_project_root
        )
    # Private seam: the project-config cache is a module global with no public reset.
    monkeypatch.setattr(shared_infra, "_TOML_CACHE", None)


@pytest.fixture(autouse=True)
def _isolate_host_config_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Resolve Booley's host config directory inside each test's tmp_path (#3837).

    ``config_dir()`` otherwise falls back to the real ``~/.config/booley``, and
    ``booley init`` would scan and recover the developer's real issuance-
    invalidation journals. Per test, not per session: private-store permission
    tests need a fresh tree. Tests and fixtures that set ``XDG_CONFIG_HOME``
    themselves run later and keep their value; tests of the ``Path.home()``
    fallback delete it.
    """
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg-config"))


@pytest.fixture(autouse=True)
def _fresh_agent_settings() -> Iterator[None]:
    """Start and end each test with no agent settings or Runtime backend installed.

    Both are cached once per process, and a launch-picked default CLI is checked for
    a usable credential before a Specialist's first call. Without this, settings an
    earlier test in the same worker installed (a host-side ``booley doctor`` loads
    them) would decide a later test's Agent CLI.
    """
    from booley.runtime.agents._composition import set_backend_config

    set_backend_config(None)
    yield
    set_backend_config(None)


@pytest.fixture(autouse=True)
def _isolate_host_lifecycle_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep host-global mutation locks local to each test process."""
    from booley.runtime import lifecycle_lock

    monkeypatch.setattr(lifecycle_lock, "config_dir", lambda: tmp_path / "host-config")


@pytest.fixture(autouse=True)
def _isolate_directory_layout_metadata(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Non-Git coordination locks must not create state in the real host config."""
    from booley.core import booley_layout

    monkeypatch.setattr(booley_layout, "config_dir", lambda: tmp_path / "layout-config" / "booley")


@pytest.fixture(autouse=True)
def _isolate_qa_skill_selection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the host's ``~/.agents/booley-qa-skills.json`` out of tests.

    Tests that redirect ``Path.home`` (or ``HOME``/``USERPROFILE``) still resolve
    through it; reads against the real host home land under ``tmp_path``.
    """
    from booley.runtime import qa_skill_selection

    real_home = Path.home()
    real_selection_path = qa_skill_selection.selection_path
    isolated = tmp_path / "qa-skill-selection" / "booley-qa-skills.json"

    def _selection_path() -> Path:
        return isolated if Path.home() == real_home else real_selection_path()

    monkeypatch.setattr(  # boundary: host ~/.agents/booley-qa-skills.json selection file
        qa_skill_selection, "selection_path", _selection_path
    )


@pytest.fixture(autouse=True)
def _isolate_bwave_sessions(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keep the real temporary-directory bwave store out of tests.

    A traced sim run registers into its checkout's store, but a run outside any
    Project (and any ``bwave`` call from the Booley source checkout) falls back
    to ``<tmp>/bwave/bwave_sessions.json``; without this a serial run would
    write the developer's own and leave ``@<target>`` behind for later tests.
    Tests under ``tests/bwave`` exercise that store on purpose (their child
    processes read it) and isolate it themselves.
    """
    if "tests/bwave/" in request.node.nodeid.replace("\\", "/"):
        return
    try:
        from booley.bwave import sessions
    except ModuleNotFoundError:  # minimal CI images lack optional dependencies
        return
    store = sessions.SessionStore(tmp_path / "bwave-sessions" / "bwave_sessions.json", None)
    # private: autouse isolation of the process-wide bwave session store.
    monkeypatch.setattr(sessions, "_temporary_store", lambda: store)


class FeatureFlagHelper:
    """Registers test Feature Flags and enables them in a Project's ``booley.toml``."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._monkeypatch = monkeypatch

    def register(self, *names: str) -> None:
        # Production registers no flag and no public entry point adds one, so a
        # test replaces the registry for its own duration.
        from booley.config import feature_flags

        self._monkeypatch.setattr(
            feature_flags,
            "FEATURE_FLAGS",
            (
                *feature_flags.FEATURE_FLAGS,
                *(feature_flags.FeatureFlag(n, "Test flag", 1) for n in names),
            ),
        )

    def enable(self, booley_dir: Path, *names: str) -> None:
        from booley.core import booley_dir_parts

        self.register(*names)
        listed = ", ".join(f'"{name}"' for name in names)
        toml = booley_dir_parts.BOOLEY_TOML.under(booley_dir)
        toml.parent.mkdir(parents=True, exist_ok=True)
        existing = toml.read_bytes().decode("utf-8") if toml.exists() else ""
        toml.write_bytes(f"{existing}\n[features]\nenable = [{listed}]\n".encode())


@pytest.fixture
def feature_flags(monkeypatch: pytest.MonkeyPatch) -> FeatureFlagHelper:
    """Not autouse: the default suite runs with the empty production registry."""
    return FeatureFlagHelper(monkeypatch)


@pytest.fixture(autouse=True)
def _fresh_target_catalogs(monkeypatch: pytest.MonkeyPatch) -> None:
    """Start every test with an empty process-wide Target catalog cache.

    The cache is keyed by Project Root and authored-input digest. A later test whose
    ``tmp_path`` reuses a deleted earlier path (pytest before 9.2 with the "failed"
    retention policy) and writes the same cores would otherwise get the earlier
    test's catalog, whose FuseSoC library view was prepared once and is never
    reconciled again. Private: no production entry point drops the cache.
    """
    try:
        from booley.targets.catalog import TargetCatalog
    except ModuleNotFoundError:  # minimal CI images lack FuseSoC dependencies
        return
    # private: autouse isolation of the process-wide Target catalog cache.
    monkeypatch.setattr(TargetCatalog, "_cache", {})


@pytest.fixture(autouse=True)
def _fresh_image_t3_policies() -> None:
    issuance = sys.modules.get("booley.runtime.session.session_issuance")
    if issuance is not None:  # private: no production entry point forgets the memo
        getattr(issuance, "_IMAGE_T3_POLICIES", {}).clear()


@pytest.fixture(autouse=True)
def _memory_budget_is_measurable_everywhere(monkeypatch: pytest.MonkeyPatch) -> None:
    """Admission tests must not depend on the host exposing ``/proc/meminfo``."""
    measure_or_fall_back(monkeypatch)


@pytest.fixture
def pin_memory_budget(monkeypatch: pytest.MonkeyPatch) -> Callable[[int], None]:
    """Return ``pin(mib)``: fix the Memory Budget admission tests see, in MiB.

    The budget comes from the budget computation, never from ``booley.toml``:
    no key there sets it, and the host's memory must not matter.
    """
    return lambda mib: pin_budget(monkeypatch, mib)


@pytest.fixture(autouse=True)
def _terminal_as_under_capture(monkeypatch: pytest.MonkeyPatch) -> None:
    """Under ``pytest -s`` stdin and stdout are the terminal: start as under capture."""
    from booley.presentation import colors

    monkeypatch.setattr(sys, "stdin", io.StringIO())
    monkeypatch.setattr(colors, "COLORS_ENABLED", False)


class _TerminalStdin(io.StringIO):
    def isatty(self) -> bool:
        return True


def use_terminal_stdin(monkeypatch: pytest.MonkeyPatch, *answers: str) -> None:
    """Make ``sys.stdin`` a terminal, so ``booley init`` runs interactively.

    It holds *answers* as lines: ``input()`` returns each in turn, then raises EOFError.
    """
    lines = "".join(f"{answer}\n" for answer in answers)
    monkeypatch.setattr(sys, "stdin", _TerminalStdin(lines))


#: Final verdict words as a color terminal shows them (ECMA-48 codes; amber is palette 208).
VERDICTS = {
    "PASS": "\x1b[32mPASS\x1b[0m",
    "FAIL": "\x1b[31mFAIL\x1b[0m",
    "ERROR": "\x1b[31mERROR\x1b[0m",
    "WARN": "\x1b[38;5;208mWARN\x1b[0m",
    "INCONCLUSIVE": "\x1b[38;5;208mINCONCLUSIVE\x1b[0m",
}


class TtyOut(io.StringIO):
    """In-memory output stream that claims to be a terminal (never read from the host)."""

    def isatty(self) -> bool:
        return True


def attach_color_terminal(monkeypatch: pytest.MonkeyPatch) -> TtyOut:
    """Make stdout and stderr one color terminal. Call it in the test: capture resets a fixture's."""
    from booley.presentation import colors

    terminal = TtyOut()
    monkeypatch.setattr(sys, "stdout", terminal)
    monkeypatch.setattr(sys, "stderr", terminal)
    monkeypatch.setattr(colors, "COLORS_ENABLED", True)  # boundary: the host terminal
    return terminal


@pytest.fixture(autouse=True)
def _isolate_agent_session_markers(monkeypatch: pytest.MonkeyPatch) -> None:
    """The suite may run from a Claude or Codex shell; start every test outside one.

    ``agent_session_app`` changes Doctor and CLI behavior when these markers are
    set, so an inherited marker made clean-run Doctor tests fail only locally.
    Tests of that detection set the markers they need explicitly.
    """
    from booley.runtime import runtime_context

    # private: autouse isolation; the marker table is the only list of agent-session variables.
    for markers in dict(runtime_context._AGENT_SESSION_MARKERS).values():
        for marker in markers:
            monkeypatch.delenv(marker, raising=False)


# --- Minimal FST fixtures ---------------------------------------------------
# Structural FST inspection requires a well-formed header block AND at least one
# value-change block: a header-only file is the exact shape a simulator writes
# when it was asked to trace via a CLI convention its main() does not
# implement, and accepting it turned an untraced run into a passing one (the
# 443-byte Ibex false pass). Tests that need a *valid* store must therefore
# carry data, not just a header.
FST_HEADER_BYTES = bytes([0]) + (329).to_bytes(8, "big") + b"\x00" * 321
FST_VCDATA_BYTES = bytes([1]) + (16).to_bytes(8, "big") + b"\x00" * 8
#: Smallest byte string that reads as a real, queryable waveform store.
MINIMAL_FST_BYTES = FST_HEADER_BYTES + FST_VCDATA_BYTES


@pytest.fixture(autouse=True)
def _issued_sandbox_mounts(monkeypatch: pytest.MonkeyPatch) -> None:
    """Inside a Sandbox, a test is a Booley-issued one: its mountinfo holds an issued target.

    The real ``/proc/self/mountinfo`` reads as hand-written on a CI runner and as
    issued in a dev Sandbox; ``hand_written_sandbox`` selects the other location.
    """
    from booley.runtime.runtime_context import RuntimeLocation
    from tests.sandbox_venue_fake import point_mounts

    point_mounts(monkeypatch, RuntimeLocation.ISSUED_SANDBOX)


@pytest.fixture
def hand_written_sandbox(monkeypatch: pytest.MonkeyPatch) -> None:
    """Inside a Sandbox, this test runs in one Booley did not create: no issued mount."""
    from booley.runtime.runtime_context import RuntimeLocation
    from tests.sandbox_venue_fake import point_mounts

    point_mounts(monkeypatch, RuntimeLocation.HAND_WRITTEN_SANDBOX)
