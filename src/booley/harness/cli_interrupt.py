"""The Ctrl-C signal a CLI command has already reported."""

from __future__ import annotations


class CancelledRun(KeyboardInterrupt):
    """A Ctrl-C the command already reported."""
