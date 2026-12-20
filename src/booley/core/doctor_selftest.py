"""Doctor's fail-path self-test request and Booley's packaged known-bad lint fixture."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from booley.core.resources import package_data_dir

INTERNAL_KIND_ENV = "BOOLEY_INTERNAL_SELFTEST_KIND"
BAD_KIND = "bad"
#: The lint bad run: like ``BAD_KIND``, plus Booley's packaged known-bad core.
LINT_FIXTURE_KIND = "bad-lint-fixture"
_LINT_FIXTURE_CORE = "booley:doctor:lint_fail_fixture:0"
#: Packaged fixture Target per lint tool family, qualified so that a Project
#: Target of the same name cannot shadow it.
LINT_FIXTURE_SELECTORS: Mapping[str, str] = {
    family: f"{_LINT_FIXTURE_CORE}#booley_lint_fail_{family}"
    for family in ("verilator", "verible")
}


def bad_selftest_requested(environment: Mapping[str, str]) -> bool:
    """Report whether *environment* runs Doctor's deliberately broken self-test."""
    return environment.get(INTERNAL_KIND_ENV) in (BAD_KIND, LINT_FIXTURE_KIND)


def lint_fixture_requested(environment: Mapping[str, str]) -> bool:
    """Report whether *environment* runs the lint fail-path self-test's bad case."""
    return environment.get(INTERNAL_KIND_ENV) == LINT_FIXTURE_KIND


def lint_fixture_root() -> Path:
    """Return the FuseSoC cores root of the packaged known-bad lint fixture."""
    return package_data_dir() / "doctor_selftest" / "lint"
