"""Session test support: run the `booley session` CLI in-process, stand in for the attachment."""

from __future__ import annotations

import sys
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from booley.harness import booley as cli
from booley.runtime.session import runtime_attachment


def attach_commands(
    monkeypatch: pytest.MonkeyPatch,
    *,
    error: Exception | None = None,
    before: Callable[[], None] | None = None,
    result: runtime_attachment.ExecutionResult | None = None,
) -> list[tuple[Path, str, list[str], dict[str, Any]]]:
    """Stand in for the Sandbox attachment; return the `(root, container, command, kwargs)` it saw.

    The real attachment spawns `docker exec` with the in-Sandbox supervisor and is
    covered by `test_runtime_attachment.py` on Linux with real processes.
    """
    attached: list[tuple[Path, str, list[str], dict[str, Any]]] = []

    def run_command(root: Path, container: str, command: list[str], **kwargs: Any) -> object:
        attached.append((root, container, command, kwargs))
        if before is not None:
            before()
        if error is not None:
            raise error
        return result or runtime_attachment.ExecutionResult(0, "terminal", True, "exited")

    monkeypatch.setattr(runtime_attachment, "run_command", run_command)
    return attached


def capture_sandbox_executions(
    monkeypatch: pytest.MonkeyPatch, *, exit_code: int = 0
) -> list[SimpleNamespace]:
    """Stand in for the supervised `docker exec` launch; record each run it was asked for.

    Everything `run_command` does before it runs for real. The launch and supervision are
    covered by `test_runtime_attachment.py` on Linux with real processes.
    """
    runs: list[SimpleNamespace] = []

    def run(driver: Any, _execution_id: str, argv: list[str]) -> object:
        # Private: the real run writes its execution records here, and this stand-in replaces it.
        runs.append(SimpleNamespace(project_data=driver._project_data, argv=argv))
        return runtime_attachment.ExecutionResult(exit_code, "terminal", True, "complete")

    monkeypatch.setattr(
        runtime_attachment.SupervisedExecutionDriver, "run", run
    )  # boundary: supervised docker exec
    return runs


def isolate_session_cli(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Isolate host state under *tmp_path* and skip the host-only and host-install gates."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg-config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg-state"))
    # Private: both gates read the test runner's install location, which no CLI argument sets.
    monkeypatch.setattr(cli, "_enforce_runtime_location", lambda _command: None)
    monkeypatch.setattr(cli, "_host_install_authority_error", lambda _command: None)
    monkeypatch.setattr(cli.runtime_context, "ensure_proxy_env", lambda: False)


def run_cli(monkeypatch: pytest.MonkeyPatch, argv: list[str]) -> int:
    """Run `booley <argv>` in-process and return its exit code."""
    monkeypatch.setattr(sys, "argv", ["booley", *argv])
    return cli.main()
