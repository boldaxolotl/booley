"""Run a CI script as a child process whose `time.sleep` returns at once.

Usage: `python tests/ci/child_sleep_fake.py <script> <arguments...>`. The script runs as
`python <script> <arguments...>` would, so a retry's backoff in the script never waits for
real. The wrapper patches `time.sleep` rather than the script's own names so it imports
nothing from the script's side.
"""

from __future__ import annotations

import runpy
import sys
import time
from pathlib import Path


def main(argv: list[str]) -> None:
    script = Path(argv[1]).resolve()
    sys.argv = [str(script), *argv[2:]]
    sys.path[0] = str(script.parent)
    time.sleep = lambda _seconds: None
    runpy.run_path(str(script), run_name="__main__")


if __name__ == "__main__":
    main(sys.argv)
