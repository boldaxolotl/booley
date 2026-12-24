#!/usr/bin/env python3
"""Forward an exact EDA executable, changing only the declared negative boundary."""

import os
import subprocess
import sys
from pathlib import Path


def main() -> None:
    real = Path(os.environ["QA_REAL_EDA"]).resolve(strict=True)
    mode = os.environ["QA_EDA_FAULT"]
    if real == Path(__file__).resolve() or mode != "version":
        raise ValueError("exact original EDA executable and known fault required")
    if sys.argv[1:] == ["--version"]:
        print("Verilator 5.050 QA controlled version rejection")
        return
    result = subprocess.run([str(real), *sys.argv[1:]], check=False, timeout=120)
    raise SystemExit(result.returncode)


if __name__ == "__main__":
    main()
