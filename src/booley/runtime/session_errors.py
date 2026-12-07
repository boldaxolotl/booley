"""The error the Session runtime and the modules beneath it raise."""

from __future__ import annotations


class SessionError(RuntimeError):
    """A precondition for running the Sandbox is missing."""


class SandboxEntrySkippedError(SessionError):
    """A diagnostic check skips the Sandbox; the Sandbox itself is not at fault."""


class RecoveryPendingError(SandboxEntrySkippedError):
    """Sandbox recovery is pending; only a lifecycle command completes it."""

    def __init__(self) -> None:
        super().__init__("Sandbox recovery is pending on this host")
