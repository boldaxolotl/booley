"""The ``bwave-smoke`` Claude header probe judges what Claude sent (#6290)."""

from __future__ import annotations

import importlib
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).parents[2]
sys.path.insert(0, str(_ROOT / ".github/scripts"))
_CHECKOUT = Path("/work/project")
_PWD_PROBLEM = "no longer sets PWD to the thread's working directory"
_THREAD_PROBLEM = "Claude sent no T3 Code thread id"


@pytest.mark.parametrize(
    ("checkouts", "threads", "expected"),
    [
        pytest.param([str(_CHECKOUT.resolve())] * 2, ["t3-1"], [], id="launcher-sets-pwd"),
        pytest.param([], ["t3-1"], [_PWD_PROBLEM], id="no-request"),
        pytest.param(["/work/wrong"], ["t3-1"], [_PWD_PROBLEM], id="inherited-pwd"),
        pytest.param([str(_CHECKOUT.resolve()), None], ["t3-1"], [_PWD_PROBLEM], id="mixed"),
        pytest.param([str(_CHECKOUT.resolve())], [""], [_THREAD_PROBLEM], id="empty-thread"),
        pytest.param([str(_CHECKOUT.resolve())], ["${T3"], [_THREAD_PROBLEM], id="raw-thread"),
    ],
)
def test_header_problems(
    checkouts: list[str | None], threads: list[str | None], expected: list[str]
) -> None:
    probe = importlib.import_module("verify_t3code_claude_headers")
    found = probe.checkout_header_problems(checkouts, _CHECKOUT)
    found += probe.thread_header_problems(threads)
    assert len(found) == len(expected)
    assert all(want in problem for want, problem in zip(expected, found, strict=True))
