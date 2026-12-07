#!/usr/bin/env python3
"""Build and publish one explicitly stamped contributor development wheel."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.dont_write_bytecode = True
_CHECKOUT = Path(__file__).resolve().parents[2]
_SRC_DIR = str(_CHECKOUT / "src")
if _SRC_DIR not in sys.path:
    sys.path.insert(0, _SRC_DIR)

from booley.runtime.images import (
    development_wheel_build_stamp,
    resolve_build_commit,
    validate_development_wheel_inputs,
)


def _validate_checkout(checkout: Path) -> None:
    for generated in (checkout / "build", checkout / "dist"):
        if generated.is_symlink():
            raise ValueError(f"refusing generated directory symlink: {generated}")
        if generated.exists() and not generated.is_dir():
            raise ValueError(f"generated directory is not a directory: {generated}")
    validate_development_wheel_inputs(checkout)


def _require_checkout_revision(checkout: Path) -> None:
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--show-toplevel", "--absolute-git-dir"],
            cwd=checkout,
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        )
        local_git = subprocess.run(
            ["git", "rev-parse", "--resolve-git-dir", str(checkout / ".git")],
            cwd=checkout,
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError("cannot resolve this checkout source revision/commit") from exc
    root, git_dir = result.stdout.strip().splitlines()
    if (
        Path(root).resolve() != checkout
        or Path(git_dir).resolve() != Path(local_git.stdout.strip()).resolve()
    ):
        raise ValueError("cannot resolve this checkout source revision: Git repository differs")
    if not resolve_build_commit(checkout):
        raise ValueError("cannot resolve this checkout source revision/commit")


def _built_wheel(staging: Path) -> Path:
    candidates = list(staging.glob("booley_rtl-*.whl"))
    if len(candidates) != 1 or candidates[0].is_symlink() or not candidates[0].is_file():
        raise ValueError("build must produce exactly one regular, nonsymlink booley_rtl wheel")
    return candidates[0]


def build_development_wheel(checkout: Path) -> Path:
    """Publish a fresh wheel, preserving old artifacts if its build fails."""
    checkout = checkout.resolve()
    _validate_checkout(checkout)
    _require_checkout_revision(checkout)
    build = checkout / "build"
    if build.exists():
        shutil.rmtree(build)
    dist = checkout / "dist"
    dist.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dist, prefix=".development-wheel-") as temporary:
        with development_wheel_build_stamp(checkout):
            subprocess.run(
                [sys.executable, "-P", "-m", "build", "--wheel", "--outdir", temporary],
                cwd=checkout,
                check=True,
                timeout=1800,
                stdout=sys.stderr,
            )
            wheel = _built_wheel(Path(temporary))
        published = dist / wheel.name
        wheel.replace(published)
    return published.resolve()


def main(checkout: Path) -> int:
    """Print only the successful absolute artifact path on stdout."""
    try:
        wheel = build_development_wheel(checkout)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(
            f"Cannot build development wheel: {error}. Use a complete source checkout "
            "and its editable development environment with the build frontend installed.",
            file=sys.stderr,
        )
        return 1
    print(wheel)
    return 0


if __name__ == "__main__":
    os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    raise SystemExit(main(_CHECKOUT))
