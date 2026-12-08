"""CLI entry point for Docker image-build disk-capacity preflight."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence

from booley.core.boundary import parse_positive_int_arg
from booley.runtime.images._capacity import (
    GIB,
    HEAVY_BUILD_REQUIRED_GIB,
    RISCV_BUILD_REQUIRED_GIB,
    SKIP_PREFLIGHT_ENV,
    STANDARD_BUILD_REQUIRED_GIB,
    THIN_OVERLAY_REQUIRED_GIB,
    DockerCapacityError,
    ensure_docker_build_capacity,
)

__all__ = [
    "GIB",
    "HEAVY_BUILD_REQUIRED_GIB",
    "RISCV_BUILD_REQUIRED_GIB",
    "SKIP_PREFLIGHT_ENV",
    "STANDARD_BUILD_REQUIRED_GIB",
    "THIN_OVERLAY_REQUIRED_GIB",
    "DockerCapacityError",
    "ensure_docker_build_capacity",
    "main",
]


def main(argv: Sequence[str] | None = None) -> int:
    """Check Docker storage free space against an explicit GiB floor."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--required-gib", type=parse_positive_int_arg, required=True)
    parser.add_argument("--image", default=None)
    args = parser.parse_args(argv)
    try:
        ensure_docker_build_capacity(args.required_gib, image=args.image)
    except DockerCapacityError as exc:
        print(f"Docker image-build preflight failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
