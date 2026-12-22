"""Each checkout keeps its own bwave session store (issue #3483).

Registration and resolution run in child processes with an explicit working
directory and a private temporary directory, the way an agent shell and a traced
sim run reach the store. Registration calls ``register_trace`` (what ``bwave
register`` calls after its binary probe). Resolution calls ``_resolve_trace`` (what
every query calls before the binary), and, in the ``native`` cases, runs the native
binary, which resolves the same store itself.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest

import booley
from booley.bwave.sessions import session_store
from booley.core.file_lock import release_file_lock, wait_for_file_lock
from tests.booley_checkouts_support import RUNTIMES, isolate_git, linked_worktree, main_project
from tests.bwave.native_binary import require_native_binary
from tests.subprocess_budget import run_bounded_child
from tests.time_budget import hang_guard_s

_REGISTER = (
    "import sys; from pathlib import Path; from booley.bwave import cli; "
    "cli.register_trace(Path(sys.argv[1]), alias=sys.argv[2])"
)
# Moves the temporary directory after import: only a store resolved per call follows it.
_REGISTER_AFTER_TMPDIR_CHANGE = (
    "import sys, tempfile; from pathlib import Path; from booley.bwave import cli; "
    "tempfile.tempdir = sys.argv[3]; cli.register_trace(Path(sys.argv[1]), alias=sys.argv[2])"
)
_MARKERS = (
    "import argparse, sys; from booley.bwave import cli; "
    "cli.cmd_markers(argparse.Namespace(extra=sys.argv[1:]))"
)
_RESOLVE = "import sys; from booley.bwave import cli; print(cli._resolve_trace(sys.argv[1:]))"
# Both resolvers: the wrapper's `_resolve_trace` and the native binary, which loads the
# fixture's fake waveform and names the trace it chose in its error.
RESOLVERS = ("wrapper", pytest.param("native", marks=pytest.mark.native_bwave))
_REGISTER_MANY = """
import sys
from pathlib import Path
from booley.bwave import sessions

for index in range(20):
    sessions.register_trace(Path(f"/traces/{sys.argv[1]}{index}.fst"), alias=f"{sys.argv[1]}{index}")
"""
# The same, through the native `register FILE` command in argv[3:] (argv[2] is the time bound).
_REGISTER_MANY_NATIVE = """
import subprocess
import sys

for index in range(20):
    subprocess.run(
        [*sys.argv[3:], "--as", f"{sys.argv[1]}{index}"], check=True, timeout=int(sys.argv[2])
    )
"""
# A committed simulator-written store, for the native registrar (it reads the store).
_COUNTER_FST = (
    Path(__file__).resolve().parents[2]
    / "crates/bwave/tests/fixtures/native_verilator_counter.fst"
)


def _env(tmp: Path) -> dict[str, str]:
    """A child environment with its own temporary directory, as one Sandbox has."""
    tmp.mkdir(parents=True, exist_ok=True)
    env = {
        **os.environ,
        "TMPDIR": str(tmp),
        "TEMP": str(tmp),
        "TMP": str(tmp),
        "PYTHONPATH": str(Path(booley.__file__).resolve().parents[1]),
        "BOOLEY_CONTAINER": "1",
    }
    env.pop("RTL_PROJECT_ROOT", None)
    return env


def _python(code: str, cwd: Path, env: dict[str, str], *argv: str | Path) -> tuple[int, str, str]:
    """Run *code* in a child of *cwd*; return its exit code, stdout and stderr."""
    import sys

    child = run_bounded_child([sys.executable, "-c", code, *map(str, argv)], cwd=cwd, env=env)
    return child.returncode, child.stdout, child.stderr


def _register(
    cwd: Path, env: dict[str, str], trace: Path, alias: str, registrar: str = "wrapper"
) -> None:
    if registrar == "native":
        argv = [str(require_native_binary()), "register", str(trace), "--as", alias]
        child = run_bounded_child(argv, cwd=cwd, env=env)
        code, err = child.returncode, child.stderr
    else:
        code, _out, err = _python(_REGISTER, cwd, env, trace, alias)
    assert code == 0, err


def _resolve(cwd: Path, env: dict[str, str], *query: str, resolver: str = "wrapper") -> Path:
    """The trace a ``bwave`` query run from *cwd* resolves to."""
    if resolver == "native":
        child = run_bounded_child([str(require_native_binary()), *query], cwd=cwd, env=env)
        assert child.returncode == 1, child.stderr
        match = re.search(r"cannot load waveform store '([^']+)'", child.stderr)
        assert match, child.stderr
        return Path(match.group(1)).resolve()
    code, out, err = _python(_RESOLVE, cwd, env, *query)
    assert code == 0, err
    return Path(out.strip()).resolve()


def _trace(directory: Path, name: str, data: bytes = b"waveform") -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    trace = directory / name
    trace.write_bytes(data)
    return trace.resolve()


def _store(checkout: Path) -> Path:
    return checkout / ".booley" / "build" / "bwave" / "bwave_sessions.json"


def _plain_project(root: Path) -> Path:
    """An initialized Project that is not a Git checkout."""
    (root / ".booley" / "config").mkdir(parents=True, exist_ok=True)
    (root / ".booley" / "config" / "booley.toml").write_text("", encoding="utf-8")
    return root


@pytest.mark.parametrize("runtime", RUNTIMES)
@pytest.mark.parametrize("resolver", RESOLVERS)
def test_each_checkout_resolves_its_own_target_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, runtime: str, resolver: str
) -> None:
    main, worktree = linked_worktree(tmp_path, monkeypatch, layout="snapshot", runtime=runtime)
    # One temporary directory for every child: the shared state of one Sandbox.
    env = _env(tmp_path / "shared-tmp")
    main_trace = _trace(main / "out", "main.fst")
    tree_trace = _trace(worktree / "out", "tree.fst")

    _register(main, env, main_trace, "dut")
    assert _store(main).is_file()
    main_store = _store(main).read_bytes()
    _register(worktree, env, tree_trace, "dut")

    assert _resolve(main, env, "@dut", "list", resolver=resolver) == main_trace
    assert _resolve(main, env, "list", resolver=resolver) == main_trace
    assert _resolve(worktree, env, "@dut", "list", resolver=resolver) == tree_trace
    assert _resolve(worktree, env, "list", resolver=resolver) == tree_trace
    assert _store(main).read_bytes() == main_store


@pytest.mark.parametrize("registrar", RESOLVERS)
def test_in_checkout_trace_resolves_after_the_checkout_moves(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registrar: str
) -> None:
    isolate_git(tmp_path, monkeypatch)
    main = main_project(tmp_path)
    env = _env(tmp_path / "shared-tmp")
    inside = _trace(main / "out", "dut.fst", _COUNTER_FST.read_bytes())
    _register(main, env, inside, "dut", registrar)
    outside = _trace(tmp_path / "elsewhere", "ext.fst", _COUNTER_FST.read_bytes())
    _register(main, env, outside, "ext", registrar)

    assert json.loads(_store(main).read_text(encoding="utf-8"))["dut"]["trace"] == "out/dut.fst"
    assert (main / ".booley" / "build" / ".gitignore").read_text(encoding="utf-8") == "*\n"
    # The Dashboard Waveform Viewer serves a trace the checkout's store names.
    assert session_store(main.resolve()).named_traces() == {inside, outside}
    moved = main.rename(tmp_path / "moved")

    assert _resolve(moved, env, "@dut", "list") == (moved / "out" / "dut.fst").resolve()
    assert _resolve(moved, env, "@ext", "list") == outside


def test_subdirectory_of_a_non_git_project_reads_its_store(tmp_path: Path) -> None:
    project = _plain_project(tmp_path / "project")
    (project / "rtl").mkdir()
    env = _env(tmp_path / "shared-tmp")
    trace = _trace(project / "sim", "dut.fst")

    _register(project, env, trace, "dut")

    # The shell's temporary directory differs from the one the run registered in.
    shell_env = _env(tmp_path / "shell-tmp")
    assert _resolve(project / "rtl", shell_env, "@dut", "list") == trace


def test_subdirectory_of_a_non_git_project_resolves_against_the_root(tmp_path: Path) -> None:
    project = tmp_path / "project"
    (project / ".booley").mkdir(parents=True)
    (project / "rtl").mkdir()
    env = _env(tmp_path / "shared-tmp")
    trace = _trace(project / "sim", "dut.fst")

    _register(project, env, trace, "dut")

    # The run recorded the trace relative to the Project Root, whatever the shell's directory.
    assert (project / ".booley" / "build" / "bwave" / "bwave_sessions.json").is_file()
    assert _resolve(project / "rtl", env, "@dut", "list") == trace


@pytest.mark.parametrize(
    ("git_file", "borrows"),
    [
        (None, True),  # a `.git` directory: a standalone nested repository
        (b"gitdir: ../../.git/modules/ip\n", True),  # a submodule
        (b"gitdir: /repo/.git/worktrees/wt\n", False),  # a linked worktree never borrows
    ],
    ids=["repository", "submodule", "linked-worktree"],
)
def test_nested_git_repository_without_a_booley_directory_reads_the_enclosing_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git_file: bytes | None, borrows: bool
) -> None:
    isolate_git(tmp_path, monkeypatch)
    main = main_project(tmp_path)
    nested = main / "vendor" / "ip"
    if git_file is None:
        (nested / ".git").mkdir(parents=True)
        (nested / ".git" / "HEAD").write_bytes(b"ref: refs/heads/main\n")
    else:
        nested.mkdir(parents=True)
        (nested / ".git").write_bytes(git_file)
    env = _env(tmp_path / "shared-tmp")
    trace = _trace(main / "out", "dut.fst")

    _register(main, env, trace, "dut")

    if borrows:
        assert _resolve(nested, env, "@dut", "list") == trace
        return
    code, _out, err = _python(_RESOLVE, nested, env, "@dut", "list")
    assert code != 0
    assert "No registered alias" in err


@pytest.mark.parametrize("resolver", RESOLVERS)
def test_outside_a_project_uses_the_temporary_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, resolver: str
) -> None:
    monkeypatch.delenv("BOOLEY_DIR", raising=False)
    plain = tmp_path / "plain"
    plain.mkdir()
    trace = _trace(plain, "dut.fst")
    imported_tmp = _env(tmp_path / "imported-tmp")
    later_tmp = tmp_path / "later-tmp"
    later_tmp.mkdir()

    code, _out, err = _python(
        _REGISTER_AFTER_TMPDIR_CHANGE, plain, imported_tmp, trace, "dut", later_tmp
    )

    assert code == 0, err
    assert (later_tmp / "bwave" / "bwave_sessions.json").is_file()
    assert _resolve(plain, _env(later_tmp), "@dut", "list", resolver=resolver) == trace
    assert not (plain / ".booley").exists()


@pytest.mark.parametrize("registrar", RESOLVERS)
def test_concurrent_registrations_keep_every_alias(tmp_path: Path, registrar: str) -> None:
    """Two registrations finishing together must not drop each other's aliases."""
    import subprocess
    import sys

    project = _plain_project(tmp_path / "project")
    env = _env(tmp_path / "shared-tmp")
    second = [sys.executable, "-c", _REGISTER_MANY, "b"]
    if registrar == "native":
        trace = _trace(project, "dut.fst", _COUNTER_FST.read_bytes())
        native = [str(require_native_binary()), "register", str(trace)]
        second = [sys.executable, "-c", _REGISTER_MANY_NATIVE, "b", str(hang_guard_s()), *native]
    children = [
        subprocess.Popen(
            argv,
            cwd=project,
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        for argv in ([sys.executable, "-c", _REGISTER_MANY, "a"], second)
    ]
    for child in children:
        # Kept on communicate: both children must run concurrently to race the store.
        _, stderr = child.communicate(timeout=4 * hang_guard_s())
        assert child.returncode == 0, stderr

    aliases = set(json.loads(_store(project).read_text(encoding="utf-8")))
    assert {f"{prefix}{index}" for prefix in "ab" for index in range(20)} <= aliases


def _holds_open(pid: int, path: Path) -> bool:
    """Whether process *pid* has *path* open (Linux ``/proc``)."""
    target = path.resolve()
    for descriptor in Path(f"/proc/{pid}/fd").iterdir():
        try:
            if descriptor.readlink().resolve() == target:
                return True
        except OSError:
            continue  # the descriptor closed meanwhile
    return False


@pytest.mark.skipif(not Path("/proc/self/fd").is_dir(), reason="reads /proc/<pid>/fd")
@pytest.mark.parametrize("writer", RESOLVERS)
def test_marker_write_waits_for_a_registration(tmp_path: Path, writer: str) -> None:
    """A Marker write loads the sessions only once a registration in progress has published."""
    project = _plain_project(tmp_path / "project")
    env = _env(tmp_path / "shared-tmp")
    _register(project, env, _trace(project, "dut.fst"), "dut")
    store = _store(project)
    lock_path = store.with_name(f"{store.name}.lock")
    command = [str(require_native_binary()), "markers"]
    if writer == "wrapper":
        command = [sys.executable, "-c", _MARKERS]
    command += ["@dut", "set", "start", "10"]

    # This test plays the registration: it holds the lock and has loaded the sessions.
    with lock_path.open("a+") as lock:
        wait_for_file_lock(lock, timeout_s=hang_guard_s())
        try:
            loaded = json.loads(store.read_text(encoding="utf-8"))
            child = subprocess.Popen(
                command,
                cwd=project,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            deadline = time.monotonic() + hang_guard_s()
            # The writer either finishes (it ignored the lock) or reaches the lock file.
            while child.poll() is None and not _holds_open(child.pid, lock_path):
                if time.monotonic() >= deadline:
                    child.kill()
                    child.communicate()
                    pytest.fail("the Marker writer never reached the lock")
                time.sleep(0.02)
            loaded["late"] = loaded["dut"]
            store.write_text(json.dumps(loaded, indent=2) + "\n", encoding="utf-8", newline="\n")
        finally:
            release_file_lock(lock)
    try:
        _, stderr = child.communicate(timeout=hang_guard_s())
    except subprocess.TimeoutExpired:
        child.kill()
        child.communicate()
        raise

    assert child.returncode == 0, stderr
    stored = json.loads(store.read_text(encoding="utf-8"))
    assert "late" in stored
    assert stored["dut"].get("markers") == {"start": 10}
