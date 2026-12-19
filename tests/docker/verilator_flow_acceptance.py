"""Compare real ordinary/coverage Flow verdicts in the installed candidate."""

from __future__ import annotations

import argparse
import dataclasses
import json
import subprocess
import sys
import tempfile
import time
from functools import partial
from pathlib import Path

from booley.flows.base import SubprocessResult
from booley.flows.sim.execution import SimulationExecution, SimulationOptions
from booley.flows.sim.verilator_coverage_execution import collect_target_coverage
from booley.targets.catalog import TargetCatalog

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "fixtures" / "verilator_acceptance"))
# The repo root makes ``tests`` importable when this file runs as a plain script.
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from flow_fixture import simulation_options, write_project
from tests.flows.sim.prepared_group import run_prepared_group
from tests.time_budget import hang_guard_s

_EXPECTED = {
    "pass": "pass",
    "fail": "fail",
    "compile": "elab_error",
    "timeout": "timeout",
    "signal": "fail",
}


def invoke(
    command: list[str], *, timeout: int, cwd: Path, log: list[dict[str, float | None]]
) -> SubprocessResult:
    """Allow compilation outside the adapter-enforced simulation timeout.

    Append the command's limit, wall time and return code to *log*; the return
    code is None when the command did not return.
    """
    started = time.monotonic()
    completed = None
    try:
        # Unbounded child: standalone script outside pytest
        completed = subprocess.run(
            command,
            cwd=cwd,
            timeout=min(timeout + 4 * hang_guard_s(), 10 * hang_guard_s()),
            capture_output=True,
            text=True,
            check=False,
        )
    finally:
        log.append(
            {
                "timeout_s": timeout,
                "elapsed_s": round(time.monotonic() - started, 3),
                "returncode": None if completed is None else completed.returncode,
            }
        )
    return SubprocessResult(
        returncode=completed.returncode, stdout=completed.stdout, stderr=completed.stderr
    )


def check_case(root: Path, harness: str, outcome: str) -> dict:
    write_project(root, harness, outcome)
    options = simulation_options(outcome)
    evidence = {"harness": harness, "outcome": outcome, "wall_limit_ms": options.timeout_ms}
    # A hung command raises out of the runs; still write what they recorded.
    try:
        _record_runs(root, options, evidence)
    finally:
        (root / "verdicts.json").write_text(json.dumps(evidence, indent=2) + "\n")
    _assert_verdicts(evidence)
    return evidence


def _record_runs(root: Path, options: SimulationOptions, evidence: dict) -> None:
    handle = TargetCatalog.build(root).select("sim", for_flow="sim")
    ordinary_commands: list[dict[str, float | None]] = []
    coverage_commands: list[dict[str, float | None]] = []
    evidence["ordinary_commands"] = ordinary_commands
    evidence["coverage_commands"] = coverage_commands
    # The launch writes owner-only (0700) evidence directories. The container
    # user differs from the CI runner that uploads this work dir, so remove the
    # attempt before the runner scans it (EACCES in the upload step otherwise).
    with tempfile.TemporaryDirectory(prefix="attempt-", dir=root.parent) as attempt_dir:
        ordinary = run_prepared_group(
            SimulationExecution(
                invoke=partial(invoke, cwd=root, log=ordinary_commands), options=options
            ),
            handle,
            ("check",),
            attempt_root=Path(attempt_dir),
        )
    evidence.update(
        ordinary=[test.verdict for test in ordinary.tests],
        ordinary_termination=[test.termination for test in ordinary.tests],
        diagnostics=list(ordinary.diagnostics),
        infrastructure=str(ordinary.infrastructure_failure),
    )
    coverage = collect_target_coverage(
        handle,
        selected_tests=("check",),
        artifact_root=root / "record",
        invoke=partial(invoke, cwd=root, log=coverage_commands),
        options=options,
    )
    evidence.update(
        coverage=[test.simulation_verdict for test in coverage.runs],
        # A collector stores a termination only for an abort or infrastructure run.
        coverage_termination=[
            run.attributes.get("termination", "completed") for run in coverage.runs
        ],
        collection=coverage.status,
        findings=[dataclasses.asdict(item) for item in coverage.findings],
    )


def _assert_verdicts(evidence: dict) -> None:
    harness, outcome = evidence["harness"], evidence["outcome"]
    expected = (
        "inconclusive" if harness == "cocotb" and outcome == "signal" else _EXPECTED[outcome]
    )
    assert evidence["ordinary"] == [expected], evidence
    assert evidence["coverage"] == evidence["ordinary"], evidence
    if outcome == "pass":
        assert evidence["collection"] == "complete", evidence


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work-dir", type=Path, required=True)
    args = parser.parse_args()
    failures = []
    for harness in ("generated", "custom", "cocotb"):
        for outcome in _EXPECTED:
            try:
                evidence = check_case(
                    args.work_dir.resolve() / f"{harness}-{outcome}", harness, outcome
                )
                print(json.dumps(evidence), flush=True)
            except (AssertionError, subprocess.TimeoutExpired) as exc:
                failures.append(f"{harness}/{outcome}: {exc}")
    assert not failures, "\n".join(failures)
    print("15 real ordinary/coverage verdict pairs passed", flush=True)


if __name__ == "__main__":
    main()
