"""Stand-ins for the command runner that Booley's probes and CI scripts accept.

Probes such as ``audit_riscv_toolchain_in_place`` take ``run`` (a
``booley.audit.contracts.CommandRunner``) as an argument, so a test hands one in instead of
patching ``subprocess``.
"""

from __future__ import annotations

import subprocess
from typing import NoReturn


class CannedRunner:
    """Answer every command with one canned result (or exception); record argv and options."""

    def __init__(
        self,
        returncode: int = 0,
        stderr: str = "",
        *,
        stdout: str = "",
        raises: Exception | None = None,
    ) -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr
        self.raises = raises
        self.calls: list[list[str]] = []
        self.options: list[dict[str, object]] = []

    def __call__(self, argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        self.calls.append(argv)
        self.options.append(kwargs)
        if self.raises is not None:
            raise self.raises
        return subprocess.CompletedProcess(argv, self.returncode, self.stdout, self.stderr)


def refusing_runner(*_args: object, **_kwargs: object) -> NoReturn:
    """A runner for probes that must not start a command."""
    raise AssertionError("the probe ran a command it must not run")
