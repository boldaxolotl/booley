#!/usr/bin/env python3
"""Pick the run whose ``pytest-durations`` artifact balances this run's CI shards.

Reads one response of the Actions "list artifacts" API (newest first) and prints
``run_id=<id>``, or ``run_id=`` when no usable artifact exists. Only a run of
``main`` in this repository counts: a fork pull request can upload an artifact
with the same name from its own branch called ``main``.
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Sequence
from pathlib import Path
from typing import cast


def _object(value: object) -> dict[str, object]:
    return cast("dict[str, object]", value) if isinstance(value, dict) else {}


def newest_main_run(payload: object) -> int | None:
    """Return the run ID of the first unexpired artifact from this repository's ``main``."""
    artifacts = _object(payload).get("artifacts")
    if not isinstance(artifacts, list):
        raise ValueError("the response is not an artifact list")
    for artifact in cast("list[object]", artifacts):
        entry = _object(artifact)
        run = _object(entry.get("workflow_run"))
        run_id, repository = run.get("id"), run.get("repository_id")
        if (
            entry.get("expired") is False
            and run.get("head_branch") == "main"
            and isinstance(repository, int)
            and run.get("head_repository_id") == repository
            and isinstance(run_id, int)
        ):
            return run_id
    return None


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("response", type=Path)
    args = parser.parse_args(argv)
    run_id = newest_main_run(json.loads(args.response.read_text(encoding="utf-8")))
    print(f"run_id={'' if run_id is None else run_id}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
