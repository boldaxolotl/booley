"""Run a CI script as a child process whose `time.sleep` returns at once (retry backoff)."""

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
