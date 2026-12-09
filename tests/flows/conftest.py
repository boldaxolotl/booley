"""Fixtures for Booley Flow tests.

Stand-in: the Sandbox venue check.
``real_fusesoc`` runs the installed FuseSoC with private user configuration.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

from booley.flows import endpoint_reporting
from booley.fusesoc import fusesoc_registry

_REAL_RESOLVE_TARGET_HANDLE = fusesoc_registry.resolve_target_handle


@pytest.fixture(autouse=True)
def _set_flow_project_root(pin_project_root):
    """Keep Flow tests independent of a locally initialized project and checkout."""


@pytest.fixture
def session_runtime(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """A session runtime with no ambient state, identity or log variables."""
    from booley.runtime.runtime_context import RuntimeLocation
    from tests.sandbox_venue_fake import place

    monkeypatch.chdir(tmp_path)
    place(monkeypatch, RuntimeLocation.ISSUED_SANDBOX)
    for name in ("BOOLEY_STATE_FILE", "BOOLEY_TICKET_FILE", "BOOLEY_LOGS_DIR", "BOOLEY_DIR"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("BOOLEY_RUNTIME_DIR", str(tmp_path / "runtime"))
    return tmp_path


@pytest.fixture
def report_clock(monkeypatch: pytest.MonkeyPatch) -> Callable[[float], None]:
    """Freeze the endpoint report's clock on a long-running host; return its ``advance``."""
    now = [1_000_000.0]
    # boundary: the endpoint report's clock
    monkeypatch.setattr(endpoint_reporting, "monotonic", lambda: now[0])

    def advance(seconds: float) -> None:
        now[0] += seconds

    return advance


@pytest.fixture
def real_fusesoc(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Route resolution through the installed FuseSoC with private user config."""
    scratch = tmp_path.parent / f"{tmp_path.name}-fusesoc"
    scratch.mkdir()
    config = scratch / "isolated-fusesoc.conf"
    config.write_text("[main]\n", encoding="utf-8")
    command = [sys.executable, "-c", "from fusesoc.main import main; main()"]
    command += ["--config", str(config)]
    env = dict(os.environ)
    env.pop("FUSESOC_CORES", None)
    for kind in ("CONFIG", "CACHE", "DATA"):
        env[f"XDG_{kind}_HOME"] = str(scratch / f"isolated-{kind.lower()}")

    def resolve(handle, **kwargs):
        # An option patch runs through Booley's launcher, which this stand-in cannot replace.
        if kwargs.get("option_patch") is None:
            kwargs["fusesoc_cmd"] = command
        return _REAL_RESOLVE_TARGET_HANDLE(handle, **{**kwargs, "env": env})

    monkeypatch.setattr(fusesoc_registry, "resolve_target_handle", resolve)
