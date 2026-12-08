"""``unfilled_run_cwd`` shows a run directory no attempt has filled yet (issue #6403)."""

from __future__ import annotations

import pytest

from booley.flows.sim.config import unfilled_run_cwd


@pytest.mark.parametrize(
    ("configured", "shown"),
    [
        ("runs/{{attempt}}", "runs/{{attempt}}"),  # escaped braces are literal text
        ("runs/{bogus}", "runs/{bogus}"),  # planning rejects it; the text stays as configured
        ("{test}/{attempt}", "<test>/<attempt>"),
    ],
)
def test_unfilled_run_cwd_marks_placeholders_and_keeps_other_text(
    configured: str, shown: str
) -> None:
    assert unfilled_run_cwd(configured) == shown
