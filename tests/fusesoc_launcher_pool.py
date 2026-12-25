"""Pre-warmed POSIX fork-server for ``booley/fusesoc/launcher.py`` in tests.

Running ``python -P src/booley/fusesoc/launcher.py ...`` as a fresh interpreter
spends ~500-1,000 ms importing FuseSoC, Edalize, simplesat, pyparsing, and
pydantic before parsing a small ``.core`` file in ~10 ms. This module keeps one
single-threaded helper process per test worker that imports FuseSoC once and
handles each matching launcher invocation in a clean ``os.fork()`` child with
the exact requested ``argv``, ``cwd``, and ``env``, preserving full process
isolation, real FuseSoC execution, timeout bounds, and filesystem side effects.

Keep top-level imports standard-library only: the worker subprocess runs this
file directly under ``python -P``.
"""

from __future__ import annotations

import atexit
import base64
import contextlib
import json
import os
import selectors
import signal
import struct
import subprocess
import sys
import threading
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

_SOURCE_ROOT = Path(__file__).resolve().parents[1]
_LAUNCHER_PATH = (_SOURCE_ROOT / "src" / "booley" / "fusesoc" / "launcher.py").resolve()
_THIS_FILE = Path(__file__).resolve()
_SAFE_STREAMS = (None, subprocess.PIPE, subprocess.DEVNULL)
_DISALLOWED_KWARGS = ("executable", "preexec_fn", "pass_fds", "user", "group", "extra_groups")
_SERVER_LOCK = threading.Lock()
_SERVER: _LauncherServer | None = None
_INSTALLED_REAL_POPEN: type[subprocess.Popen[Any]] | None = None
_INSTALLED_WRAPPER: type[subprocess.Popen[Any]] | None = None
_SERVED_COUNT = 0
_FAKE_IN_PROCESS_PID = 2**31 - 1


def _read_exact_fd(fd: int, size: int, deadline: float | None) -> bytes:
    """Read *size* bytes from *fd*, raising ``TimeoutError`` if *deadline* passes."""
    chunks: list[bytes] = []
    remaining = size
    sel = selectors.DefaultSelector()
    sel.register(fd, selectors.EVENT_READ)
    try:
        while remaining > 0:
            wait_s: float | None = None
            if deadline is not None:
                wait_s = deadline - time.monotonic()
                if wait_s <= 0:
                    raise TimeoutError("FuseSoC launcher worker timed out")
            events = sel.select(timeout=wait_s)
            if not events:
                raise TimeoutError("FuseSoC launcher worker timed out")
            chunk = os.read(fd, remaining)
            if not chunk:
                raise EOFError("unexpected EOF from FuseSoC launcher worker")
            chunks.append(chunk)
            remaining -= len(chunk)
    finally:
        sel.close()
    return b"".join(chunks)


def _write_frame(stream: Any, payload: Mapping[str, Any]) -> None:
    data = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    stream.write(struct.pack("!I", len(data)))
    stream.write(data)
    stream.flush()


def _read_frame_fd(fd: int, deadline: float | None) -> dict[str, Any]:
    header = _read_exact_fd(fd, 4, deadline)
    (length,) = struct.unpack("!I", header)
    return json.loads(_read_exact_fd(fd, length, deadline).decode("utf-8"))


def _read_frame_stream(stream: Any) -> dict[str, Any]:
    header = stream.read(4)
    if not header:
        raise EOFError("FuseSoC launcher worker closed stream")
    while len(header) < 4:
        chunk = stream.read(4 - len(header))
        if not chunk:
            raise EOFError("FuseSoC launcher worker closed stream")
        header += chunk
    (length,) = struct.unpack("!I", header)
    chunks: list[bytes] = []
    remaining = length
    while remaining > 0:
        chunk = stream.read(remaining)
        if not chunk:
            raise EOFError("unexpected EOF from FuseSoC launcher worker")
        chunks.append(chunk)
        remaining -= len(chunk)
    return json.loads(b"".join(chunks).decode("utf-8"))


def _is_standard_pythonpath(value: str | None) -> bool:
    """True when *value* adds no external path that could shadow FuseSoC or simplesat."""
    if not value:
        return True
    allowed = {
        str(_SOURCE_ROOT / "src"),
        str(_SOURCE_ROOT / ".github" / "scripts"),
        *(p for p in (os.environ.get("PYTHONPATH") or "").split(os.pathsep) if p),
    }
    return all(part in allowed for part in value.split(os.pathsep) if part)


class _LauncherServer:
    """Single-threaded pre-warmed worker in its own process group."""

    def __init__(self, real_popen: type[subprocess.Popen[Any]]) -> None:
        env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith("COVERAGE_") and k != "COV_CORE_SOURCE"
        }
        # Spawn in its own session/process group via unwrapped Popen so close()
        # can reap the server and any active forked child together.
        self._proc: subprocess.Popen[bytes] = real_popen(
            [sys.executable, "-P", str(_THIS_FILE), str(_LAUNCHER_PATH)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            env=env,
            start_new_session=True,
        )
        self._pythonpath = os.environ.get("PYTHONPATH")
        self._next_id = 0

    @property
    def alive(self) -> bool:
        return self._proc.poll() is None

    def matches_pythonpath(self, env: Mapping[str, str] | None) -> bool:
        if env is None:
            return True
        if any(key in env for key in ("PYTHONHOME", "PYTHONSTARTUP")):
            return False
        return _is_standard_pythonpath(env.get("PYTHONPATH"))

    def run(
        self,
        argv: list[str],
        cwd: str | None,
        env: Mapping[str, str],
        timeout: float | None = None,
    ) -> tuple[int, bytes, bytes]:
        assert self._proc.stdin is not None and self._proc.stdout is not None
        self._next_id += 1
        req_id = self._next_id
        deadline = None if timeout is None else time.monotonic() + timeout
        _write_frame(self._proc.stdin, {"id": req_id, "argv": argv, "cwd": cwd, "env": dict(env)})
        reply = _read_frame_fd(self._proc.stdout.fileno(), deadline)
        if reply.get("id") != req_id:
            raise RuntimeError(
                f"FuseSoC launcher worker reply id mismatch: expected {req_id}, got {reply.get('id')}"
            )
        return (
            int(reply["returncode"]),
            base64.b64decode(reply["stdout"]),
            base64.b64decode(reply["stderr"]),
        )

    def close(self, *, force: bool = False) -> None:
        proc = self._proc
        try:
            if proc.stdin is not None:
                proc.stdin.close()
        except OSError:
            pass
        if force:
            self._kill_group()
        else:
            try:
                proc.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                self._kill_group()
        # Always reap and ensure no descendant in the server's process group survives.
        self._kill_group()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
        try:
            if proc.stdout is not None:
                proc.stdout.close()
        except OSError:
            pass

    def _kill_group(self) -> None:
        if hasattr(os, "killpg"):
            with contextlib.suppress(ProcessLookupError):
                os.killpg(self._proc.pid, signal.SIGKILL)


def _extract_launcher_argv(args: Any, kwargs: Mapping[str, Any]) -> list[str] | None:
    """Return the argv after ``launcher.py`` when *args* invokes our FuseSoC launcher."""
    if kwargs.get("shell") or not isinstance(args, (list, tuple)) or len(args) < 3:
        return None
    words = [os.fsdecode(word) for word in args]
    # Unwrap Booley's Linux oom_score_adj shell trampoline when present.
    if (
        len(words) >= 7
        and words[0] == "/bin/sh"
        and words[1] == "-c"
        and words[3] == "booley-oom-launcher"
        and "oom_score_adj" in words[2]
    ):
        words = words[4:]
    if len(words) < 3 or words[1] != "-P":
        return None
    if Path(words[0]).resolve() != Path(sys.executable).resolve():
        return None
    if Path(words[2]).resolve() != _LAUNCHER_PATH:
        return None
    return words[3:]


def _is_writable_file_stream(stream: Any) -> bool:
    return (
        stream not in _SAFE_STREAMS
        and stream != subprocess.STDOUT
        and hasattr(stream, "fileno")
        and hasattr(stream, "flush")
    )


def _can_serve(kwargs: Mapping[str, Any]) -> bool:
    if any(kwargs.get(name) is not None for name in _DISALLOWED_KWARGS):
        return False
    if kwargs.get("stdin") not in (None, subprocess.DEVNULL):
        return False
    stdout = kwargs.get("stdout")
    stderr = kwargs.get("stderr")
    out_ok = stdout in _SAFE_STREAMS or _is_writable_file_stream(stdout)
    err_ok = stderr in (*_SAFE_STREAMS, subprocess.STDOUT) or _is_writable_file_stream(stderr)
    return out_ok and err_ok


def _write_to_fd(stream: Any, data: bytes) -> None:
    if not data:
        return
    stream.flush()
    fd = stream.fileno()
    view = memoryview(data)
    written = 0
    while written < len(view):
        written += os.write(fd, view[written:])


def _discard_server(*, force: bool = True) -> None:
    global _SERVER
    if _SERVER is not None:
        _SERVER.close(force=force)
        _SERVER = None


def _dispatch(
    argv: list[str], kwargs: Mapping[str, Any], timeout: float | None = None
) -> tuple[int, bytes, bytes] | None:
    """Run *argv* on the pre-warmed worker; return ``None`` only when ineligible."""
    global _SERVER, _SERVED_COUNT
    env_arg = kwargs.get("env")
    cwd_arg = kwargs.get("cwd")
    cwd = os.fsdecode(cwd_arg) if cwd_arg is not None else str(Path.cwd())
    env = dict(os.environ) if env_arg is None else {str(k): str(v) for k, v in env_arg.items()}
    with _SERVER_LOCK:
        if _SERVER is None or not _SERVER.alive:
            _discard_server(force=True)
            if _INSTALLED_REAL_POPEN is None:
                return None
            _SERVER = _LauncherServer(_INSTALLED_REAL_POPEN)
        if not _SERVER.matches_pythonpath(env_arg):
            return None
        try:
            result = _SERVER.run(argv, cwd, env, timeout=timeout)
        except TimeoutError:
            _discard_server(force=True)
            raise
        except (EOFError, OSError, RuntimeError):
            _discard_server(force=True)
            return None
        except BaseException:
            # Any interrupt (e.g. pytest-timeout or KeyboardInterrupt) may leave
            # an unread reply in the pipe; discard the server so later calls stay synced.
            _discard_server(force=True)
            raise
        _SERVED_COUNT += 1
        return result


def _apply_file_outputs(
    kwargs: Mapping[str, Any], out_bytes: bytes, err_bytes: bytes
) -> tuple[dict[str, Any], bytes, bytes]:
    adjusted = dict(kwargs)
    stdout = adjusted.get("stdout")
    stderr = adjusted.get("stderr")
    if stderr == subprocess.STDOUT and _is_writable_file_stream(stdout):
        _write_to_fd(stdout, out_bytes + err_bytes)
        adjusted["stdout"] = subprocess.DEVNULL
        adjusted["stderr"] = subprocess.DEVNULL
        return adjusted, b"", b""
    if _is_writable_file_stream(stdout):
        _write_to_fd(stdout, out_bytes)
        adjusted["stdout"] = subprocess.DEVNULL
        out_bytes = b""
    if _is_writable_file_stream(stderr):
        _write_to_fd(stderr, err_bytes)
        adjusted["stderr"] = subprocess.DEVNULL
        err_bytes = b""
    return adjusted, out_bytes, err_bytes


def served_count() -> int:
    """Return how many FuseSoC launcher invocations this worker served via the pool."""
    return _SERVED_COUNT


def is_installed() -> bool:
    """Return whether the FuseSoC launcher pool bridge is active on ``subprocess.Popen``."""
    return _INSTALLED_WRAPPER is not None


def _matches_env_for_pool(env_arg: Mapping[str, str] | None) -> bool:
    if env_arg is None:
        return True
    if any(key in env_arg for key in ("PYTHONHOME", "PYTHONSTARTUP")):
        return False
    return _is_standard_pythonpath(env_arg.get("PYTHONPATH"))


def _run_fallback_popen(
    args: Any, kwargs: Mapping[str, Any], timeout: float | None
) -> tuple[int, bytes, bytes]:
    assert _INSTALLED_REAL_POPEN is not None
    with _INSTALLED_REAL_POPEN(args, **kwargs) as fallback:
        out, err = fallback.communicate(timeout=timeout)
        out_b = out.encode("utf-8", "replace") if isinstance(out, str) else (out or b"")
        err_b = err.encode("utf-8", "replace") if isinstance(err, str) else (err or b"")
        return fallback.returncode or 0, out_b, err_b


def _complete_pool_request(
    proc: Any, pending: tuple[Any, list[str], dict[str, Any]], timeout: float | None
) -> None:
    args, argv, kwargs = pending
    try:
        served = _dispatch(argv, kwargs, timeout=timeout)
    except TimeoutError as exc:
        proc._init_in_process(args, -signal.SIGKILL, b"", b"", kwargs)
        raise subprocess.TimeoutExpired(args, timeout or 0) from exc
    if served is None:
        code, out_b, err_b = _run_fallback_popen(args, kwargs, timeout)
        proc._init_in_process(args, code, out_b, err_b, kwargs)
        return
    code, out_bytes, err_bytes = served
    adjusted, out_bytes, err_bytes = _apply_file_outputs(kwargs, out_bytes, err_bytes)
    proc._init_in_process(args, code, out_bytes, err_bytes, adjusted)


def _cancel_pool_request(proc: Any, signum: int) -> bool:
    pending = proc._pool_pending
    if pending is None:
        return False
    args, _, kwargs = pending
    proc._pool_pending = None
    proc._init_in_process(args, -signum, b"", b"", kwargs)
    return True


def _make_pool_popen_class(base: type[Any]) -> type[subprocess.Popen[Any]]:
    class _FuseSocPoolPopen(base):  # type: ignore[valid-type, misc]
        _pool_pending: tuple[Any, list[str], dict[str, Any]] | None = None

        def __init__(self, args: Any, *rest: Any, **kwargs: Any) -> None:
            argv = None if rest else _extract_launcher_argv(args, kwargs)
            if (
                argv is not None
                and _can_serve(kwargs)
                and _matches_env_for_pool(kwargs.get("env"))
            ):
                self._in_process = True
                self._child_created = False
                self.args = args
                self.pid = _FAKE_IN_PROCESS_PID
                self.returncode = None
                self.stdin = self.stdout = self.stderr = None
                self._pool_pending = (args, argv, dict(kwargs))
                return
            super().__init__(args, *rest, **kwargs)

        def _ensure_completed(self, timeout: float | None = None) -> None:
            pending = self._pool_pending
            if pending is not None:
                self._pool_pending = None
                _complete_pool_request(self, pending, timeout)

        def poll(self) -> int | None:
            return None if self._pool_pending is not None else super().poll()

        def wait(self, timeout: float | None = None) -> int:
            self._ensure_completed(timeout=timeout)
            return super().wait(timeout=timeout)

        def communicate(
            self,
            input: Any = None,  # noqa: A002 — mirrors subprocess.Popen.communicate
            timeout: float | None = None,
        ) -> tuple[Any, Any]:
            self._ensure_completed(timeout=timeout)
            return super().communicate(input=input, timeout=timeout)

        def terminate(self) -> None:
            if not _cancel_pool_request(self, signal.SIGTERM):
                super().terminate()

        def kill(self) -> None:
            if not _cancel_pool_request(self, signal.SIGKILL):
                super().kill()

    return _FuseSocPoolPopen


def install() -> None:
    """Install the POSIX FuseSoC launcher fork-server bridge on ``subprocess.Popen``."""
    global _INSTALLED_REAL_POPEN, _INSTALLED_WRAPPER
    if os.name != "posix" or not hasattr(os, "fork") or _INSTALLED_WRAPPER is not None:
        return
    # Imported here so running this file as __main__ under `python -P` needs stdlib only.
    from tests.fake_docker_executable import _InProcessPopenMixin

    real = subprocess.Popen
    _INSTALLED_REAL_POPEN = real
    base = (
        real
        if issubclass(real, _InProcessPopenMixin)
        else type("PopenBase", (_InProcessPopenMixin, real), {})
    )
    wrapper = _make_pool_popen_class(base)
    _INSTALLED_WRAPPER = wrapper
    subprocess.Popen = wrapper  # type: ignore[misc]
    atexit.register(shutdown)


def shutdown() -> None:
    """Stop the fork-server and restore ``subprocess.Popen``."""
    global _INSTALLED_REAL_POPEN, _INSTALLED_WRAPPER
    with _SERVER_LOCK:
        _discard_server(force=False)
    if _INSTALLED_WRAPPER is not None and subprocess.Popen is _INSTALLED_WRAPPER:
        assert _INSTALLED_REAL_POPEN is not None
        subprocess.Popen = _INSTALLED_REAL_POPEN  # type: ignore[misc]
    _INSTALLED_WRAPPER = None
    _INSTALLED_REAL_POPEN = None


def _drain_pipes(out_r: int, err_r: int) -> tuple[bytes, bytes]:
    sel = selectors.DefaultSelector()
    sel.register(out_r, selectors.EVENT_READ, "out")
    sel.register(err_r, selectors.EVENT_READ, "err")
    buffers: dict[str, list[bytes]] = {"out": [], "err": []}
    try:
        while sel.get_map():
            for key, _ in sel.select():
                chunk = os.read(key.fileobj, 65536)  # type: ignore[arg-type]
                if not chunk:
                    sel.unregister(key.fileobj)
                else:
                    buffers[key.data].append(chunk)
    finally:
        sel.close()
        os.close(out_r)
        os.close(err_r)
    return b"".join(buffers["out"]), b"".join(buffers["err"])


def _load_launcher_module(launcher_file: Path) -> Any:
    import importlib.util

    # Install simplesat_compat before importing FuseSoC, matching launcher.py.
    compat_path = launcher_file.with_name("simplesat_compat.py")
    compat_spec = importlib.util.spec_from_file_location("_booley_simplesat_compat", compat_path)
    assert compat_spec is not None and compat_spec.loader is not None
    compat_mod = importlib.util.module_from_spec(compat_spec)
    compat_spec.loader.exec_module(compat_mod)
    compat_mod.install()

    spec = importlib.util.spec_from_file_location("_booley_fusesoc_launcher", launcher_file)
    assert spec is not None and spec.loader is not None
    launcher_mod = importlib.util.module_from_spec(spec)
    sys.modules["_booley_fusesoc_launcher"] = launcher_mod
    spec.loader.exec_module(launcher_mod)

    # Pre-import fusesoc.main (which loads edalize backends) before forking.
    import fusesoc.main  # noqa: F401

    return launcher_mod


def _run_forked_child(
    launcher_mod: Any, request: Mapping[str, Any], out_w: int, err_w: int
) -> None:
    devnull = os.open(os.devnull, os.O_RDONLY)
    os.dup2(devnull, 0)
    os.dup2(out_w, 1)
    os.dup2(err_w, 2)
    os.close(devnull)
    os.close(out_w)
    os.close(err_w)
    code = 0
    try:
        cwd = request.get("cwd")
        if cwd:
            os.chdir(cwd)
        os.environ.clear()
        os.environ.update(request["env"])
        launcher_mod.main(request["argv"])
    except SystemExit as exc:
        if exc.code is None:
            code = 0
        elif isinstance(exc.code, int):
            code = exc.code
        else:
            sys.stderr.write(f"{exc.code}\n")
            code = 1
    except Exception:  # noqa: BLE001 — child process must report any failure and exit non-zero
        import traceback

        traceback.print_exc()
        code = 1
    finally:
        try:
            sys.stdout.flush()
            sys.stderr.flush()
        except OSError:
            pass
        os._exit(code)


def _run_worker_main(launcher_file: Path) -> int:
    """Entry point of the single-threaded pre-warmed fork-server process."""
    launcher_mod = _load_launcher_module(launcher_file)
    stdin_buf = sys.stdin.buffer
    stdout_buf = sys.stdout.buffer
    while True:
        try:
            request = _read_frame_stream(stdin_buf)
        except EOFError:
            return 0
        out_r, out_w = os.pipe()
        err_r, err_w = os.pipe()
        pid = os.fork()
        if pid == 0:
            os.close(out_r)
            os.close(err_r)
            _run_forked_child(launcher_mod, request, out_w, err_w)
        os.close(out_w)
        os.close(err_w)
        out_bytes, err_bytes = _drain_pipes(out_r, err_r)
        _, status = os.waitpid(pid, 0)
        returncode = os.waitstatus_to_exitcode(status)
        _write_frame(
            stdout_buf,
            {
                "id": request["id"],
                "returncode": returncode,
                "stdout": base64.b64encode(out_bytes).decode("ascii"),
                "stderr": base64.b64encode(err_bytes).decode("ascii"),
            },
        )


if __name__ == "__main__":
    raise SystemExit(_run_worker_main(Path(sys.argv[1])))
