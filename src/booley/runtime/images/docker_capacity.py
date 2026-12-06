"""CLI entry point for Docker image-build disk-capacity preflight."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

from booley.runtime.images._capacity import (
    CACHED_BUILD_HEADROOM,
    COLD_BUILD_HEADROOM,
    GIB,
    HEAVY_RETAINED_GROWTH,
    SAFETY_RESERVE,
    SKIP_PREFLIGHT_ENV,
    THIN_BUILD_HEADROOM,
    THIN_RETAINED_GROWTH,
    BuildEstimateClass,
    DockerBuildPlan,
    DockerBuildRequest,
    DockerCacheEvidence,
    DockerCapacityError,
    ensure_docker_build_capacity,
    plan_from_file,
    required_sequence_headroom,
)

__all__ = [
    "CACHED_BUILD_HEADROOM",
    "COLD_BUILD_HEADROOM",
    "GIB",
    "HEAVY_RETAINED_GROWTH",
    "SAFETY_RESERVE",
    "SKIP_PREFLIGHT_ENV",
    "THIN_BUILD_HEADROOM",
    "THIN_RETAINED_GROWTH",
    "BuildEstimateClass",
    "DockerBuildPlan",
    "DockerBuildRequest",
    "DockerCacheEvidence",
    "DockerCapacityError",
    "ensure_docker_build_capacity",
    "main",
    "plan_from_file",
    "required_sequence_headroom",
]


def main(argv: Sequence[str] | None = None) -> int:
    """Run the preflight for a shell-script-provided Docker command."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", required=True)
    parser.add_argument("--plan-file", type=Path)
    parser.add_argument("--current-index", type=int, default=0)
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    command = tuple(args.command)
    if command and command[0] == "--":
        command = command[1:]
    if not command:
        parser.error("a Docker build command is required")
    try:
        current = plan = None
        if args.plan_file is not None:
            current, plan = plan_from_file(args.plan_file, args.current_index)
            if current.output_tag != args.image:
                raise DockerCapacityError("current plan output tag does not match --image")
        ensure_docker_build_capacity(
            command, image=args.image, current_request=current, remaining_plan=plan
        )
    except DockerCapacityError as exc:
        print(f"Docker image-build preflight failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
