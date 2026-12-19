"""Shared set-up for the harness tests of the Agent CLI credential policy.

``pin_venue`` fakes the Sandbox venue check, choosing host or Sandbox, ``pin_issued`` places
the process in an issued Sandbox with its Agent CLI record, ``install_agent_clis`` makes
Doctor see both Agent CLIs, and ``credential_findings`` runs the agent credential section
alone.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from booley.audit.diagnostic_results import DiagnosticFinding
from booley.harness import doctor, doctor_agent_credentials, doctor_shared
from booley.runtime.runtime_context import RuntimeLocation
from tests.sandbox_venue_fake import place


def pin_venue(monkeypatch: pytest.MonkeyPatch, *, inside: bool) -> None:
    """Make the process a Sandbox (``inside``) or the host for the auth policy and Codex."""
    place(monkeypatch, RuntimeLocation.HAND_WRITTEN_SANDBOX if inside else RuntimeLocation.HOST)


def pin_issued(
    monkeypatch: pytest.MonkeyPatch, record: str = "claude=subscription,codex=subscription"
) -> None:
    """Make the process an issued Sandbox carrying *record*, Claude its default app."""
    place(monkeypatch, RuntimeLocation.ISSUED_SANDBOX)
    monkeypatch.setenv("BOOLEY_AGENT_APP", "claude")
    monkeypatch.setenv("BOOLEY_AGENT_CLIS", record)


def install_agent_clis(home: Path) -> None:
    """Create ``~/.claude`` and ``~/.codex`` so Doctor finds both Agent CLIs installed."""
    for name in (".claude", ".codex"):
        (home / name).mkdir(parents=True, exist_ok=True)


def credential_findings(
    root: Path, booley_toml: dict[str, Any], *, host: bool = False
) -> list[DiagnosticFinding]:
    """Run the agent credential checks for a Project and return its findings.

    *host* runs them as `booley host doctor` does; otherwise as Doctor does.
    """
    audit = doctor.ProjectAudit(
        project_root=root, booley_dir=root / ".booley", booley_toml=booley_toml, first_target=""
    )
    reporter = doctor_shared.Reporter.create()
    doctor_agent_credentials.run_agent_credential_checks(audit, reporter, host=host)
    return reporter.findings or []
