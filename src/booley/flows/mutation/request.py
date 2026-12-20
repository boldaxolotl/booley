"""Structured input for the Mutation Flow."""

from dataclasses import dataclass

from booley.flows import flow_inputs
from booley.flows.request import FlowRequest


@dataclass(kw_only=True)
class MutationRequest(FlowRequest):
    """One mutation run.

    A string ``count`` that is neither a positive integer nor ``auto`` (any case,
    normalized to ``"auto"``) is refused. Run validation
    still checks a non-positive ``count`` from any source, ``seed``
    (non-negative) and ``min_detected`` (within ``count``); a bad value there
    yields the run's own report and exit code 2.
    """

    scope: str | None = None
    count: int | str | None = None
    min_detected: int | None = None
    seed: int = 0

    def __post_init__(self) -> None:
        super().__post_init__()
        if isinstance(self.count, str):
            self.count = flow_inputs.mutant_count(self.count)
