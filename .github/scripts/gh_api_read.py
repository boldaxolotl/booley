"""Read-only `gh api` calls that retry a transient failure (#8068).

The confidential-content guard looks up open pull requests and comments through
`gh api`. One transient API error (a 502, a timeout) used to fail the whole
required status. `read_gh_api` tries a read up to `ATTEMPTS` times and reports each
failed attempt on stderr with the HTTP status or exit code only, never `gh` output.

This module imports only the standard library, so the workflow can run it from
the trusted base revision without installing anything.
"""

from __future__ import annotations

import re
import subprocess
import sys
from collections.abc import Mapping, Sequence
from time import sleep

ATTEMPTS = 3
_BACKOFF_SECONDS = 2
_HTTP_STATUS_RE = re.compile(rb"HTTP (\d{3})")


def _reason(outcome: subprocess.CompletedProcess[bytes] | subprocess.TimeoutExpired) -> str:
    """Name a failed attempt by the last HTTP status in `gh`'s stderr, else its exit code."""
    if isinstance(outcome, subprocess.TimeoutExpired):
        return "timed out"
    statuses: list[bytes] = _HTTP_STATUS_RE.findall(outcome.stderr)
    if statuses:
        return f"HTTP {statuses[-1].decode('ascii')}"
    return f"exit {outcome.returncode}"


def read_gh_api(
    arguments: Sequence[str], what: str, *, env: Mapping[str, str], timeout: float
) -> subprocess.CompletedProcess[bytes]:
    """Run `gh api <arguments>` up to `ATTEMPTS` times and return the first success.

    After the last failed attempt the last result is returned, or its
    `subprocess.TimeoutExpired` is raised, so the caller reports its own error.
    A `gh` that cannot start (`OSError`) is not retried.
    """
    outcome: subprocess.CompletedProcess[bytes] | subprocess.TimeoutExpired
    for attempt in range(1, ATTEMPTS + 1):
        try:
            outcome = subprocess.run(
                ["gh", "api", *arguments],
                capture_output=True,
                check=False,
                env=dict(env),
                timeout=timeout,
            )
        except subprocess.TimeoutExpired as exc:
            outcome = exc
        if isinstance(outcome, subprocess.CompletedProcess) and outcome.returncode == 0:
            return outcome
        line = f"NOTE: GitHub {what} attempt {attempt} of {ATTEMPTS} failed ({_reason(outcome)})"
        if attempt == ATTEMPTS:
            print(line, file=sys.stderr)
            break
        delay = _BACKOFF_SECONDS * 2 ** (attempt - 1)
        print(f"{line}; retrying in {delay} s", file=sys.stderr)
        sleep(delay)
    if isinstance(outcome, subprocess.TimeoutExpired):
        raise outcome
    return outcome
