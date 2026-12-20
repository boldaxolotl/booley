"""How `session enter` ends after a forwarded signal, as the host OS reports it."""

from __future__ import annotations

import os
import signal
import subprocess
import sys

from tests.time_budget import hang_guard_s


def test_unhandled_interrupt_ends_the_process_as_the_host_reports_it() -> None:
    script = (
        "import signal, sys\n"
        "from booley.runtime.session import runtime_attachment as ra\n"
        "result = ra.ExecutionResult(130, 'terminal', True, 'cancelled', signal.SIGINT)\n"
        "sys.exit(ra.exit_like_command(result))\n"
    )

    ended = subprocess.run([sys.executable, "-c", script], timeout=hang_guard_s(), check=False)

    # Windows has no death by a signal, so it keeps 128+N.
    assert ended.returncode == (130 if os.name == "nt" else -signal.SIGINT)
