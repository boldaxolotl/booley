"""Persistent ``bwave serve`` stdio worker process for low-latency waveform queries."""

from __future__ import annotations

import contextlib
import json
import os
import select
import subprocess
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

_READ_CHUNK_BYTES = 64 * 1024
_STDERR_TAIL_BYTES = 4 * 1024
_CLOSE_WAIT_S = 2.0


class WorkerClosedError(RuntimeError):
    """The persistent worker process exited or closed its pipe."""

    def __init__(self, message: str, *, returncode: int | None = None, stderr: str = "") -> None:
        detail = f"{message} (stderr: {stderr.strip()})" if stderr.strip() else message
        super().__init__(detail)
        self.returncode = returncode
        self.stderr = stderr


@dataclass(frozen=True)
class WorkerReply:
    """Outcome of one framed request on a persistent ``bwave serve`` worker."""

    returncode: int = 0
    stdout: bytes = b""
    error: str = ""
    timed_out: bool = False
    exceeded: bool = False


def _parse_header(
    line: str, max_output_bytes: int | None
) -> tuple[int | None, WorkerReply | None]:
    if line.startswith("OK "):
        length = int(line[3:])
        if max_output_bytes is not None and length > max_output_bytes:
            return None, WorkerReply(exceeded=True)
        return length, None
    if line.startswith("ERR "):
        code_text, _, msg = line[4:].partition(" ")
        return None, WorkerReply(returncode=int(code_text), error=msg)
    raise WorkerClosedError(f"malformed worker header: {line[:120]}")


class ServeWorker:
    """One persistent POSIX ``bwave serve`` subprocess speaking framed JSON-lines."""

    def __init__(self, binary: str) -> None:
        self.binary = binary
        self.process = subprocess.Popen(
            [binary, "serve"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
        )
        self._buf = bytearray()
        self._stderr_tail = bytearray()
        self._stderr_eof = False
        self.last_used = time.monotonic()

    def is_alive(self) -> bool:
        return self.process.poll() is None

    def kill(self) -> None:
        with contextlib.suppress(OSError):
            self.process.kill()

    def _drain_stderr_nowait(self) -> None:
        """Read any currently available stderr bytes into the bounded tail without blocking."""
        if self._stderr_eof or self.process.stderr is None:
            return
        try:
            fd = self.process.stderr.fileno()
        except (OSError, ValueError):
            self._stderr_eof = True
            return
        while True:
            try:
                readable, _, _ = select.select([fd], [], [], 0.0)
            except (OSError, ValueError):
                self._stderr_eof = True
                return
            if not readable:
                return
            try:
                chunk = os.read(fd, _READ_CHUNK_BYTES)
            except OSError:
                self._stderr_eof = True
                return
            if not chunk:
                self._stderr_eof = True
                return
            self._append_stderr(chunk)

    def _append_stderr(self, chunk: bytes) -> None:
        self._stderr_tail.extend(chunk)
        if len(self._stderr_tail) > _STDERR_TAIL_BYTES:
            del self._stderr_tail[:-_STDERR_TAIL_BYTES]

    def _closed_error(self, message: str) -> WorkerClosedError:
        with contextlib.suppress(subprocess.TimeoutExpired):
            self.process.wait(timeout=1.0)
        self._drain_stderr_nowait()
        stderr = self._stderr_tail.decode("utf-8", errors="replace")
        return WorkerClosedError(message, returncode=self.process.poll(), stderr=stderr)

    def close(self) -> None:
        """Close pipes so the worker exits cleanly, escalating to kill if needed."""
        for pipe in (self.process.stdin, self.process.stdout, self.process.stderr):
            if pipe is not None:
                with contextlib.suppress(OSError):
                    pipe.close()
        try:
            self.process.wait(timeout=_CLOSE_WAIT_S)
        except subprocess.TimeoutExpired:
            self.kill()
            with contextlib.suppress(OSError):
                self.process.wait()

    def _fill_until(
        self, stdout_fd: int, stderr_fd: int | None, deadline: float, ready: Callable[[], bool]
    ) -> bool:
        while not ready():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            fds = [stdout_fd]
            if stderr_fd is not None and not self._stderr_eof:
                fds.append(stderr_fd)
            readable, _, _ = select.select(fds, [], [], remaining)
            if not readable:
                return False
            if stderr_fd is not None and stderr_fd in readable:
                chunk = os.read(stderr_fd, _READ_CHUNK_BYTES)
                if not chunk:
                    self._stderr_eof = True
                else:
                    self._append_stderr(chunk)
            if stdout_fd in readable:
                chunk = os.read(stdout_fd, _READ_CHUNK_BYTES)
                if not chunk:
                    raise self._closed_error("worker closed stdout")
                self._buf.extend(chunk)
        return True

    def request(
        self, payload: Mapping[str, Any], *, timeout_s: float, max_output_bytes: int | None = None
    ) -> WorkerReply:
        """Send *payload* as one JSON line and read its framed reply within *timeout_s*."""
        assert self.process.stdin is not None and self.process.stdout is not None
        encoded = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
        try:
            self.process.stdin.write(encoded)
            self.process.stdin.flush()
        except OSError as exc:
            raise self._closed_error(f"worker stdin failed: {exc}") from exc
        stdout_fd = self.process.stdout.fileno()
        stderr_fd = self.process.stderr.fileno() if self.process.stderr is not None else None
        deadline = time.monotonic() + timeout_s
        if not self._fill_until(stdout_fd, stderr_fd, deadline, lambda: b"\n" in self._buf):
            self.kill()
            self.process.wait()
            return WorkerReply(timed_out=True)
        nl = self._buf.index(b"\n")
        line = bytes(self._buf[:nl]).decode("utf-8", errors="replace").rstrip("\r")
        del self._buf[: nl + 1]
        length, immediate = _parse_header(line, max_output_bytes)
        if immediate is not None:
            if immediate.exceeded:
                self.kill()
                self.process.wait()
            else:
                self.last_used = time.monotonic()
            return immediate
        assert length is not None
        needed = length + 1
        if not self._fill_until(stdout_fd, stderr_fd, deadline, lambda: len(self._buf) >= needed):
            self.kill()
            self.process.wait()
            return WorkerReply(timed_out=True)
        payload_bytes = bytes(self._buf[:length])
        trailing = self._buf[length]
        del self._buf[:needed]
        if trailing != ord("\n"):
            raise self._closed_error("missing trailing newline after worker payload")
        self.last_used = time.monotonic()
        return WorkerReply(returncode=0, stdout=payload_bytes)
