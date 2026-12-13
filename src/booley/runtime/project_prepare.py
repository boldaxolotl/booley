"""Deterministic Project preparation before a worktree is used."""

from __future__ import annotations

import codecs
import logging
import os
import subprocess
import sys
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from booley.core import booley_dir_parts
from booley.core.booley_dir import BooleyPaths
from booley.runtime import platform_paths
from booley.runtime.platform_paths import bash_bin
from booley.runtime.process_group import (
    own_process_group,
    owned_group_kwargs,
    release_process_group,
)
from booley.runtime.python_artifacts import python_artifact_root, relocate_python_artifacts

logger = logging.getLogger(__name__)

#: Seconds between checks of a logged hook's exit and its newly written output.
_LOG_POLL_S = 0.2


@dataclass(frozen=True)
class PreparationResult:
    """Outcome of a project preparation hook without board or Git mutation."""

    ok: bool
    hook: Path | None = None
    error: str = ""


def _find_hook(booley_dir: Path) -> Path | None:
    for suffix in (".sh", ".py", ""):
        candidate = booley_dir_parts.HOOKS.under(booley_dir) / f"post-setup{suffix}"
        if candidate.is_file():
            return candidate
    return None


def find_post_setup_hook(checkout: Path) -> Path | None:
    """Return the post-setup hook that :func:`prepare_project` would run in *checkout*."""
    return _find_hook(BooleyPaths.for_checkout(checkout).checkout_dir)


def _hook_command(hook: Path) -> list[str]:
    if hook.suffix == ".py":
        return [sys.executable, str(hook)]
    if hook.suffix in {".sh", ""}:
        return [bash_bin(), str(hook)]
    return [str(hook)]


def _hook_environment(
    base: Mapping[str, str],
    checkout: Path,
    booley_dir: Path,
    root: Path,
    slug: str,
    ticket_path: Path | str | None,
    sim_flow_enabled: bool,
) -> dict[str, str]:
    env = {
        **base,
        "BOOLEY_WORKTREE": str(checkout),
        "BOOLEY_DIR": str(booley_dir),
        "BOOLEY_PROJECT_ROOT": str(root),
        "BOOLEY_TICKET_SLUG": slug,
        "BOOLEY_TICKET_FILE": str(ticket_path or ""),
        "BOOLEY_SIM_FLOW_ENABLED": "1" if sim_flow_enabled else "0",
        "BOOLEY_IN_DOCKER": "",
    }
    return relocate_python_artifacts(
        env, python_artifact_root(env, booley_dir_parts.PYTHON_ARTIFACTS.under(booley_dir))
    )


def _wait_tick() -> None:
    time.sleep(_LOG_POLL_S)


def _echo_new_log_bytes(log: Path, offset: int, decoder: codecs.IncrementalDecoder) -> int:
    """Copy log bytes written after *offset* to stderr; return the new offset."""
    with log.open("rb") as handle:
        handle.seek(offset)
        chunk = handle.read()
    if chunk:
        sys.stderr.write(decoder.decode(chunk))
        sys.stderr.flush()
    return offset + len(chunk)


def _run_logged(
    command: list[str], cwd: Path, env: dict[str, str], timeout_s: int, log: Path
) -> int | None:
    """Run *command* with its output in *log*, echoed live to stderr; ``None`` on timeout.

    The hook writes straight into the log file (no pipe), in a process group
    of its own. The parent waits for the hook process itself, never for end of
    output, so a background child that keeps the log open cannot stall a
    finished hook, and is left running. A timeout, or any exception while
    waiting such as Ctrl-C (which reaches Booley, not the hook), stops the hook
    and every process it started through ``kill_process_tree`` (a graceful
    stop, then a forced one after its grace period) before returning or
    re-raising.
    """
    log.parent.mkdir(parents=True, exist_ok=True)
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    offset = 0
    deadline = time.monotonic() + timeout_s
    with log.open("wb") as sink:
        process = subprocess.Popen(
            command,
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=sink,
            stderr=subprocess.STDOUT,
            **owned_group_kwargs(),
        )
        own_process_group(process)
        try:
            while process.poll() is None:
                if time.monotonic() >= deadline:
                    platform_paths.kill_process_tree(process)
                    offset = _echo_new_log_bytes(log, offset, decoder)
                    return None
                offset = _echo_new_log_bytes(log, offset, decoder)
                _wait_tick()
        except BaseException:
            platform_paths.kill_process_tree(process)
            raise
        finally:
            release_process_group(process)  # a background child keeps running
    _echo_new_log_bytes(log, offset, decoder)
    return process.returncode


def _prepare_logged(
    hook: Path, checkout: Path, env: dict[str, str], timeout_s: int, log: Path
) -> PreparationResult:
    """Run *hook* through :func:`_run_logged` and map its outcome like the captured path."""
    try:
        returncode = _run_logged(_hook_command(hook), checkout, env, timeout_s, log)
    except OSError as exc:
        return PreparationResult(False, hook, f"post-setup hook failed (OS error): {exc}")
    if returncode is None:
        return PreparationResult(False, hook, f"post-setup hook timed out ({timeout_s}s)")
    if returncode != 0:
        return PreparationResult(False, hook, f"post-setup hook failed (rc={returncode})")
    logger.info("post-setup hook OK")
    return PreparationResult(True, hook)


def prepare_project(
    project_root: Path | str,
    worktree: Path | str,
    *,
    slug: str,
    ticket_path: Path | str | None = None,
    sim_flow_enabled: bool,
    timeout_s: int = 900,
    log: Path | None = None,
    environment: Mapping[str, str] | None = None,
) -> PreparationResult:
    """Run the authored post-setup hook without staging or committing output.

    Hooks are expected to be idempotent. Generated artifacts may remain ignored
    in the prepared checkout, but this function never changes board state,
    stages files, or creates commits.

    With *log*, the hook's combined output is written there and echoed live to
    stderr instead of being captured for the debug log. *environment* is the
    base the hook's variables are layered on (``os.environ`` when ``None``).
    """
    root = Path(project_root).resolve()
    checkout = Path(worktree).resolve()
    booley_dir = BooleyPaths.for_checkout(checkout).checkout_dir
    hook = _find_hook(booley_dir)
    if hook is None:
        logger.debug("No post-setup hook in %s", booley_dir_parts.HOOKS.under(booley_dir))
        return PreparationResult(ok=True)

    env = _hook_environment(
        os.environ if environment is None else environment,
        checkout,
        booley_dir,
        root,
        slug,
        ticket_path,
        sim_flow_enabled,
    )
    if log is not None:
        return _prepare_logged(hook, checkout, env, timeout_s, log)
    try:
        result = platform_paths.run_captured_bounded(
            _hook_command(hook), cwd=checkout, env=env, timeout=timeout_s, errors="replace"
        )
    except subprocess.TimeoutExpired:
        return PreparationResult(False, hook, f"post-setup hook timed out ({timeout_s}s)")
    except OSError as exc:
        return PreparationResult(False, hook, f"post-setup hook failed (OS error): {exc}")

    if result.stdout.strip():
        logger.debug("Hook stdout: %s", result.stdout.strip()[:500])
    if result.stderr.strip():
        logger.debug("Hook stderr: %s", result.stderr.strip()[:500])
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()[:500]
        return PreparationResult(
            False, hook, f"post-setup hook failed (rc={result.returncode}): {detail}"
        )

    logger.info("post-setup hook OK")
    return PreparationResult(True, hook)
