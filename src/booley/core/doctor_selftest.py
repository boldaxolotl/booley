"""The request for Doctor's fail-path self-test, as carried in the environment."""

from __future__ import annotations

from collections.abc import Mapping

INTERNAL_KIND_ENV = "BOOLEY_INTERNAL_SELFTEST_KIND"
BAD_KIND = "bad"


def bad_selftest_requested(environment: Mapping[str, str]) -> bool:
    """Report whether *environment* runs Doctor's deliberately broken self-test."""
    return environment.get(INTERNAL_KIND_ENV) == BAD_KIND
