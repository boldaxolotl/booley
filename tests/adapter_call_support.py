"""Run an endpoint as Booley's own adapter does, where --work-dir and --timeout-ms apply."""

from typing import TypeVar

from booley.flows.cli_selection import CliInvocation

_Endpoint = TypeVar("_Endpoint")


def adapter_call(endpoint: _Endpoint) -> _Endpoint:
    """Mark one endpoint's CLI call as an adapter call and return it."""
    endpoint._cli_invocation = CliInvocation(transport=True)  # type: ignore[attr-defined]
    return endpoint
