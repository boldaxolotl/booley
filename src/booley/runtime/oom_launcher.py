"""Exec-only Linux launcher that sets static ``oom_score_adj`` without ``preexec_fn``."""

from __future__ import annotations

import errno
import os
import shlex
import stat
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

EDA_OOM_SCORE_ADJ = 500
_OOM_SCORE_ADJ_PATH = "/proc/self/oom_score_adj"
_SH_PATH = "/bin/sh"
_LAUNCHER_ARGV0 = "booley-oom-launcher"


def _normalize_argv(command: Any) -> list[str] | None:
    if isinstance(command, (bytes, bytearray)):
        return None
    if isinstance(command, (str, os.PathLike)):
        exe = os.fspath(command)
        return [exe] if isinstance(exe, str) and exe else None
    if isinstance(command, Sequence) and command:
        argv: list[str] = []
        for item in command:
            if not isinstance(item, (str, os.PathLike)):
                return None
            part = os.fspath(item)
            if not isinstance(part, str):
                return None
            argv.append(part)
        return argv if argv[0] else None
    return None


def _resolve_path_executable(exe: str, cwd: Path | None) -> str:
    exe_path = Path(exe)
    probe = exe_path if exe_path.is_absolute() or cwd is None else cwd / exe_path
    st = probe.stat()
    if exe.endswith("/") and not stat.S_ISDIR(st.st_mode):
        raise NotADirectoryError(errno.ENOTDIR, os.strerror(errno.ENOTDIR), exe)
    if stat.S_ISDIR(st.st_mode) or not os.access(probe, os.X_OK):
        raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), exe)
    # Prefix leading '-' so bash's `exec` never parses the path as an option.
    return f"./{exe}" if exe.startswith("-") else exe


def _resolve_on_path(exe: str, cwd: Path | None, env: Mapping[str, str] | None) -> str:
    env_mapping = os.environ if env is None else env
    raw_path = env_mapping.get("PATH", os.defpath)
    if not raw_path:
        raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), exe)
    saw_eacces = False
    for entry in raw_path.split(os.pathsep):
        candidate_path = Path(entry or ".") / exe
        probe = (
            candidate_path if candidate_path.is_absolute() or cwd is None else cwd / candidate_path
        )
        try:
            st = probe.stat()
        except PermissionError:
            saw_eacces = True
            continue
        except OSError as exc:
            if exc.errno in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP, errno.ENAMETOOLONG):
                continue
            raise
        if stat.S_ISDIR(st.st_mode) or not os.access(probe, os.X_OK):
            saw_eacces = True
            continue
        if "PATH" not in env_mapping or exe.startswith("-"):
            candidate = str(candidate_path)
            return f"./{candidate}" if candidate.startswith("-") else candidate
        return exe
    if saw_eacces:
        raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), exe)
    raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), exe)


def _resolve_executable(exe: str, *, cwd: Path | None, env: Mapping[str, str] | None) -> str:
    if cwd is not None and not cwd.is_dir():
        return exe
    if "/" in exe:
        return _resolve_path_executable(exe, cwd)
    return _resolve_on_path(exe, cwd, env)


def oom_launch_command(
    command: Any,
    *,
    cwd: str | os.PathLike[str] | None = None,
    env: Mapping[str, str] | None = None,
    shell: bool = False,
    executable: str | os.PathLike[str] | None = None,
) -> Any:
    """Wrap *command* on Linux so the child raises ``oom_score_adj`` before ``exec``."""
    if not sys.platform.startswith("linux"):
        return command
    if shell or executable is not None:
        return command
    cwd_path: Path | None = None
    if cwd is not None:
        if not isinstance(cwd, (str, os.PathLike)):
            return command
        raw_cwd = os.fspath(cwd)
        if not isinstance(raw_cwd, str):
            return command
        cwd_path = Path(raw_cwd)
    argv = _normalize_argv(command)
    if argv is None:
        return command
    argv[0] = _resolve_executable(argv[0], cwd=cwd_path, env=env)
    script = (
        f"2>/dev/null printf {EDA_OOM_SCORE_ADJ} "
        f'>|{shlex.quote(_OOM_SCORE_ADJ_PATH)} || :; exec "$@"'
    )
    return [_SH_PATH, "-c", script, _LAUNCHER_ARGV0, *argv]
