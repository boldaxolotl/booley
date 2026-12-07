"""Project Initialization and Host Bootstrap CLI adapters over ``booley.runtime.images``."""

from __future__ import annotations

from pathlib import Path

from booley.harness.setup.common import err, hint, info, warn
from booley.runtime.images import (
    DockerBuildPlan,
    DockerBuildRequest,
    ImageBuildReporter,
    Intent,
    LifecyclePlan,
    LifecycleResult,
    ProjectImageScope,
    plan_project,
    reconcile_host,
    reconcile_project,
)
from booley.runtime.images import host_capacity_requests as _host_capacity_requests
from booley.runtime.project_resources import own_tag_snapshot, record_superseded_images

_HARNESS_REPORTER = ImageBuildReporter(info=info, warning=warn, err=err, hint=hint)


def host_capacity_requests(intent: Intent) -> tuple[DockerBuildRequest, ...]:
    """Return the local Host Bootstrap build sequence the host plan makes, without mutation."""
    return _host_capacity_requests(intent)


def plan(scope: ProjectImageScope, *, intent: Intent = Intent.ENSURE) -> LifecyclePlan:
    """Plan source/release convergence using the installed artifact policy."""
    return plan_project(scope, intent=intent)


def reconcile(
    intent: Intent,
    *,
    verbose: bool = False,
    capacity_plan: DockerBuildPlan | None = None,
    source_checkout: Path | None = None,
) -> LifecycleResult:
    """Plan, prepare, and commit the host chain under the installation's artifact policy."""
    return reconcile_host(
        intent,
        verbose=verbose,
        capacity_plan=capacity_plan,
        reporter=_HARNESS_REPORTER,
        source_checkout=source_checkout,
    )


def reconcile_planned(
    scope: ProjectImageScope, intent: Intent, *, verbose: bool = False
) -> LifecycleResult:
    """Plan, preflight, prepare, and atomically adopt one Project image graph."""
    return reconcile_project(
        scope,
        intent,
        verbose=verbose,
        reporter=_HARNESS_REPORTER,
        snapshot_tags=own_tag_snapshot,
        record_superseded=record_superseded_images,
    )
