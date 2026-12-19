"""A Mutant's verdict aggregates every test of its Target's suite (Target campaigns)."""

import subprocess

import pytest

from booley.flows.mutation.flow import MutationFlow, MutationTestRun


def _ran(name: str, returncode: int) -> MutationTestRun:
    process = subprocess.CompletedProcess([], returncode, stdout="", stderr="")
    return MutationTestRun(name, process=process, output="FAIL" if returncode else "PASS")


@pytest.mark.parametrize(
    ("runs", "detected", "killing", "timed_out", "inconclusive"),
    [
        pytest.param(
            [_ran("reset", 0), _ran("corner", 1)], True, "corner", False, "", id="any-fails"
        ),
        pytest.param(
            [_ran("reset", 0), _ran("corner", 0)], False, "", False, "", id="every-passes"
        ),
        pytest.param(
            [MutationTestRun("reset", error="simulator missing"), _ran("corner", 0)],
            False,
            "",
            False,
            "reset: simulator missing",
            id="infrastructure-failure",
        ),
        pytest.param(
            [MutationTestRun("wedged", timed_out=True), _ran("corner", 0)],
            True,
            "wedged",
            True,
            "",
            id="timeout-is-a-kill",
        ),
        pytest.param(
            lambda: [
                MutationTestRun("wedged", timed_out=True),
                MutationTestRun("corner", not_run=True),
            ],
            True,
            "wedged",
            True,
            "",
            id="not-run-after-timeout",
        ),
        pytest.param(
            [MutationTestRun("wedged", timed_out=True), _ran("corner", 1)],
            True,
            "corner",
            False,
            "",
            id="failure-outranks-timeout-among-ran",
        ),
    ],
)
def test_the_mutant_verdict_covers_every_target_test(
    runs, detected, killing, timed_out, inconclusive
) -> None:
    # Private: a whole campaign reaches this only through `test_flow`'s patches of the Mutation
    # Flow's `run_tool` and Target catalog; no catalogued fake answers its simulator launch.
    verdict = MutationFlow._classify_variant_suite(runs() if callable(runs) else runs)

    assert (verdict.detected, verdict.first_killing_test, verdict.timed_out) == (
        detected,
        killing,
        timed_out,
    )
    assert verdict.inconclusive_reason == inconclusive
    assert (verdict.detecting_run.test_name if verdict.detecting_run else "") == killing
