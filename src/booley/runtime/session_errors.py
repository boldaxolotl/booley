"""The error the Session runtime and the modules beneath it raise."""

from __future__ import annotations


class SessionError(RuntimeError):
    """A precondition for running the Sandbox is missing."""
