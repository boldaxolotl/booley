"""Child subprocess entry point for :mod:`booley.harness.checkout_flow`.

Adopts the Standalone Job record written by the parent and runs ``booley flow``
with the checkout as the working directory and explicit ``--project``.
"""

from __future__ import annotations

import io
import os
import sys
from pathlib import Path

from booley.harness.standalone_job import RUN_ID_ENV, StandaloneJob

_START_FAILURE_EXIT_CODE = 2


def _run_flow_cli(flow: str, flow_argv: list[str]) -> int:
    """Run ``booley flow`` with the working directory as the explicitly selected Project Root."""
    from booley.harness import booley as booley_cli

    sys.argv = ["booley", "--project", str(Path.cwd()), "flow", flow, *flow_argv]
    return booley_cli.main()


def child_main(argv: list[str] | None = None) -> int:
    """The child half: adopt the Job record the parent wrote and run the Flow in the cwd.

    *argv* is ``<main booley dir> <run id> <flow> [flow arguments...]``.
    """
    main_dir, run_id, flow, *flow_argv = sys.argv[1:] if argv is None else argv
    job = StandaloneJob.adopt(Path(main_dir), run_id)
    if job is None:
        print(f"ERROR: Checkout Flow record not found: {run_id}", file=sys.stderr)
        return _START_FAILURE_EXIT_CODE
    # Its own run id: the CLI then sees a nested run and writes no second record.
    os.environ[RUN_ID_ENV] = run_id
    # fd 1 is the block-buffered ``job.log``: a live log would stay empty.
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(line_buffering=True)
    return job.run(lambda: _run_flow_cli(flow, flow_argv))
