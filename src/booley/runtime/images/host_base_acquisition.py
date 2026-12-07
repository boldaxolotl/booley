"""Import-light owner of the installed Host Bootstrap runtime base."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from booley.runtime.images._capacity import DockerBuildPlan, DockerCapacityError, plan_from_file
from booley.runtime.images.docker_build import (
    SANDBOX_IMAGE_BUILD,
    DockerBuildResult,
    run_docker_build,
)
from booley.runtime.images.image_build_contracts import source_image_build_contracts
from booley.runtime.images.image_inspection import inspect_image_metadata
from booley.runtime.images.image_lifecycle import runtime_base_provenance_labels
from booley.runtime.images.image_provenance import LABEL_RUNTIME_BASE_CONTRACT
from booley.runtime.lifecycle_lock import host_lifecycle_lock

REFERENCE = "booley-runtime-base:local"


def _labels(root: Path) -> dict[str, str]:
    return runtime_base_provenance_labels(
        source_image_build_contracts(root), root / "src/booley/data/docker"
    )


class RuntimeBaseBuildError(RuntimeError):
    """A runtime-base ``docker build`` did not produce the image.

    ``result`` is the failed or timed-out build outcome, or ``None`` when the
    Docker CLI could not run (the underlying ``OSError`` is the ``__cause__``).
    """

    def __init__(self, message: str, result: DockerBuildResult | None) -> None:
        super().__init__(message)
        self.result = result


def build_timeout() -> int:
    """Seconds a runtime-base build may run (``BOOLEY_IMAGE_BUILD_TIMEOUT``, default 7200)."""
    return int(os.environ.get("BOOLEY_IMAGE_BUILD_TIMEOUT", "7200"))


def _build(
    root: Path,
    recipe: Path,
    output: str,
    labels: dict[str, str],
    plan: DockerBuildPlan | None,
    *,
    verbose: bool = True,
) -> DockerBuildResult:
    command = [*SANDBOX_IMAGE_BUILD]
    for key, value in labels.items():
        command += ["--label", f"{key}={value}"]
    command += [
        "--build-arg",
        f"BOOLEY_BASE_CONTRACT={labels[LABEL_RUNTIME_BASE_CONTRACT]}",
        "-t",
        output,
        "-f",
        str(recipe),
        str(root),
    ]
    return run_docker_build(
        command,
        image=output,
        verbose=verbose,
        timeout=build_timeout(),
        current_request=plan.current if plan else None,
        remaining_plan=plan,
    )


def acquire(
    root: Path,
    *,
    rebuild: bool = False,
    capacity_plan: DockerBuildPlan | None = None,
    verbose: bool = True,
) -> str:
    """Acquire a contract-compatible base exclusively under host ownership.

    Raise ``RuntimeBaseBuildError`` when a required build fails.
    """
    installed = inspect_image_metadata(REFERENCE)
    expected_labels = _labels(root)
    if (
        installed is not None
        and not rebuild
        and all(installed.labels.get(key) == value for key, value in expected_labels.items())
    ):
        return installed.image_id
    action = "Rebuilding" if installed is not None else "Building"
    print(
        f"{action} {REFERENCE} image — reusing layers when runtime-base "
        "Dockerfile inputs are unchanged."
    )
    try:
        outcome = _build(
            root,
            root / "src/booley/data/docker/Dockerfile.base",
            REFERENCE,
            expected_labels,
            capacity_plan,
            verbose=verbose,
        )
    except DockerCapacityError:
        raise  # a subclass of OSError: keep it distinct from CLI failures below
    except OSError as exc:
        raise RuntimeBaseBuildError(f"docker build failed: {exc}", None) from exc
    if outcome.returncode != 0 or outcome.timed_out:
        raise RuntimeBaseBuildError("runtime-base docker build failed", outcome)
    result = inspect_image_metadata(REFERENCE)
    if result is None or any(
        result.labels.get(key) != value for key, value in expected_labels.items()
    ):
        raise RuntimeError("Bootstrap runtime-base build has incomplete provenance")
    return result.image_id


def main() -> int:
    """Acquire the host base for maintenance scripts without CLI dependencies."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, required=True)
    parser.add_argument("--refresh", action="store_true")
    parser.add_argument("--plan-file", type=Path)
    parser.add_argument("--current-index", type=int, default=0)
    args = parser.parse_args()
    try:
        plan = plan_from_file(args.plan_file, args.current_index)[1] if args.plan_file else None
        with host_lifecycle_lock("host runtime-base maintenance"):
            acquire(args.repo.resolve(), rebuild=args.refresh, capacity_plan=plan)
    except (RuntimeError, OSError, ValueError) as exc:
        print(f"Bootstrap runtime-base acquisition failed: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
