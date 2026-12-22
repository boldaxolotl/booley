"""The printed ``booley session`` steps match SANDBOX.md's "Applying Sandbox changes" (#4182)."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from booley.core.host_shell import quote_arg
from booley.runtime.sandbox_apply import APPLY_DOC_URL, UNKNOWN_SANDBOX_STEPS, apply_steps

SANDBOX_MD = Path(__file__).resolve().parents[2] / "docs" / "user" / "SANDBOX.md"


def _printed(steps: str) -> list[str]:
    return re.findall(r"`([^`]+)`", steps)


def _documented(row: str = "Sandbox settings") -> dict[bool, list[str]]:
    """The commands of one "Applying Sandbox changes" row, keyed by whether Booley builds the image."""
    text = SANDBOX_MD.read_text(encoding="utf-8")
    section = text.split("\n## Applying Sandbox changes\n", 1)[1]
    cells = next(
        line.strip("|").split("|") for line in section.splitlines() if line.startswith(f"| {row}")
    )
    return {True: _printed(cells[1]), False: _printed(cells[2])}


@pytest.mark.parametrize(
    "row", ["Sandbox settings", "Booley upgrade"], ids=["settings", "upgrade"]
)
@pytest.mark.parametrize("managed", [True, False], ids=["booley-image", "own-image"])
def test_apply_steps_match_the_documented_workflow(row: str, managed: bool) -> None:
    assert _printed(apply_steps(managed=managed)) == _documented(row)[managed]


def test_project_scoped_steps_keep_the_documented_commands() -> None:
    commands = _printed(apply_steps(managed=False, project="/work/p"))

    assert [c.split(" --project")[0] for c in commands] == _documented()[False]
    assert all(c.endswith(f"--project {quote_arg('/work/p')}") for c in commands)


def test_unknown_sandbox_steps_point_at_the_documented_own_image_section() -> None:
    assert APPLY_DOC_URL in UNKNOWN_SANDBOX_STEPS
    assert "## Applying Sandbox changes" in SANDBOX_MD.read_text(encoding="utf-8")


def test_unknown_sandbox_steps_match_the_documented_commands() -> None:
    documented = _documented()[True]

    assert _printed(UNKNOWN_SANDBOX_STEPS)[-len(documented) :] == documented
