"""The ``booley_review`` MCP tool: ``booley review`` as a submit, poll and cancel Job (#5599).

The tool starts ``booley review`` as an MCP Job and returns its ``run_id`` at once;
``booley_poll`` shows reviews finished of the total and the review running, then the CLI's
own report and the exit status; ``booley_cancel`` stops the Job and its post-setup hook. The
tool is gated by the ``reviewed-commits`` Feature Flag (ADR 0095): while it is off the tool is
absent from the catalog.
"""

from __future__ import annotations

import sys
from typing import Any, ClassVar

from pydantic import BaseModel, ConfigDict, Field

from booley.measurement.mcp_job import REVIEW_ENDPOINT

REVIEW_TOOL_NAME = "booley_review"

_DESCRIPTION = (
    "Review a commit as `booley review` does: run the Declared Reviews that cover the files "
    "the commit changed and store the Review Run. Returns a 'run_id' at once, not the result. "
    "Poll it with booley_poll: a running poll shows reviews finished of the total and the "
    "review running; the final result carries the exit status (EXIT_CODE) and the command's "
    "own report, ending with the stored Review Run. Exit 0: no finding is open. Exit 1: a "
    "finding the commit introduced is open (or, with 'verify', its fix commits changed covered "
    "files no review read; with 'status', the commit is not Reviewed). "
    "Exit 2: a Reviewer failed or the options were refused; nothing is stored for a refusal. "
    "'verify' re-checks the open findings of the latest discovery run against the commit, "
    "with 'waive' proposing a justified waiver per finding; 'status' only asks whether the "
    "commit is Reviewed. The command refuses a bad mix of options itself. booley_cancel "
    "stops the review."
)


class Waiver(BaseModel):
    """One proposed waiver of an open finding."""

    model_config = ConfigDict(extra="forbid")

    finding_id: str
    justification: str


class ReviewInput(BaseModel):
    """Inputs of ``booley_review``: the options of ``booley review``."""

    # Pydantic omits an empty ``required`` list; this tool has always exposed it.
    model_config = ConfigDict(extra="forbid", json_schema_extra={"required": []})

    tool_description: ClassVar[str] = _DESCRIPTION

    revision: str | None = Field(
        None,
        description="The commit to review (default: HEAD); uncommitted work is never reviewed.",
    )
    base: str | None = Field(
        None,
        description="Compare with this commit; the run is stored but never makes a Reviewed Commit.",
    )
    target: str | None = Field(
        None, description="Review only this Target's reviews; the run is printed and never stored."
    )
    json_: bool | None = Field(None, alias="json", description="Print the Review Run as JSON.")
    verify: bool | None = Field(
        None, description="Re-check the open findings of the latest discovery run."
    )
    status: bool | None = Field(None, description="Only report whether the commit is Reviewed.")
    waive: list[Waiver] | None = Field(
        None, description="With 'verify': a justified waiver for each open finding it names."
    )
    work_dir: str | None = Field(
        None,
        description="Linked worktree root whose HEAD and Project are reviewed "
        "(same validation as the Booley Flows' work_dir).",
    )


def review_argv(arguments: dict[str, Any]) -> list[str]:
    """The ``booley review`` command line for *arguments*; the CLI refuses a bad mix itself."""
    argv = [sys.executable, "-m", "booley.harness.booley"]
    if arguments.get("work_dir"):
        argv += ["--project", str(arguments["work_dir"])]
    argv.append("review")
    for option in ("base", "target"):
        if arguments.get(option):
            argv.append(f"--{option}={arguments[option]}")
    argv += [f"--{flag}" for flag in ("json", "verify", "status") if arguments.get(flag) is True]
    for waiver in arguments.get("waive") or ():
        argv += ["--waive", str(waiver["finding_id"]), str(waiver["justification"])]
    if arguments.get("revision"):
        argv += ["--", str(arguments["revision"])]  # after "--": never read as an option
    return argv


__all__ = ["REVIEW_ENDPOINT", "REVIEW_TOOL_NAME", "ReviewInput", "review_argv"]
