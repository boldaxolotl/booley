"""Scratch paths and scope hashes of one Mutation Flow run.

A run rebuilds everything: nothing here outlives its run as an input.  The
runtime directory keeps the last run's builds, variants and logs only so that
their paths can be shown to the user.

Layout under ``$BOOLEY_RUNTIME_DIR/mutation/campaign/``::

    campaign/
    ├── baseline-build.log
    ├── baseline.log
    ├── builds/
    │   ├── baseline/
    │   └── mutant_<N>/
    ├── failed-builds/
    ├── mutant_logs/
    └── variants/
"""

from __future__ import annotations

import os
from pathlib import Path

from booley.core.file_hash import file_sha256


def mutation_dir(logs_dir: Path | str | None = None) -> Path:
    """Return the directory that holds every Mutation Flow scratch tree.

    Resolution order: explicit ``logs_dir`` -> ``$BOOLEY_RUNTIME_DIR`` ->
    ``$BOOLEY_LOGS_DIR/.runtime`` -> the checkout's ``build/`` folder ->
    ``./mutation_runtime`` (direct callers in tests only).
    """
    if logs_dir is None:
        runtime_env = os.environ.get("BOOLEY_RUNTIME_DIR")
        logs_env = os.environ.get("BOOLEY_LOGS_DIR")
        if runtime_env:
            logs_dir = runtime_env
        elif logs_env:
            logs_dir = str(Path(logs_env) / ".runtime")
        else:
            try:
                from booley.core.booley_dir import BooleyPaths, create_build_folder

                checkout_dir = BooleyPaths.from_ambient().checkout_dir
            except (FileNotFoundError, ImportError):
                logs_dir = "mutation_runtime"
            else:
                logs_dir = str(create_build_folder(checkout_dir))
    return Path(logs_dir) / "mutation"


def workspace_dir(logs_dir: Path | str | None = None) -> Path:
    """Return the scratch directory of the current campaign."""
    return mutation_dir(logs_dir) / "campaign"


def builds_dir(logs_dir: Path | str | None = None) -> Path:
    """Return the root containing independent baseline and mutant builds."""
    return workspace_dir(logs_dir) / "builds"


def baseline_build_dir(logs_dir: Path | str | None = None) -> Path:
    """Return the pristine source build directory."""
    return builds_dir(logs_dir) / "baseline"


def variant_build_dir(index: int, logs_dir: Path | str | None = None) -> Path:
    """Return the build directory for one isolated source replacement."""
    if index < 1:
        raise ValueError("mutation index must be positive")
    return builds_dir(logs_dir) / f"mutant_{index}"


def variants_dir(logs_dir: Path | str | None = None) -> Path:
    """Return the durable exact-source variant artifact directory."""
    return workspace_dir(logs_dir) / "variants"


def mutant_logs_dir(logs_dir: Path | str | None = None) -> Path:
    """Return the per-mutant simulator-log directory.

    Each mutant has its own compiled image, while this directory keeps the
    simulator transcript independent from build-tool layout.  A surviving
    (not-detected) mutant is the whole point of the run, and it is exactly the
    case with no failure text to read, so each run's full output is persisted
    here as ``mutant_<index>.log``.  A run that publishes a campaign to its report
    directory keeps them there instead.
    """
    return workspace_dir(logs_dir) / "mutant_logs"


def failed_builds_dir(logs_dir: Path | str | None = None) -> Path:
    """Return the fallback directory for failed candidate specs and build logs."""
    return workspace_dir(logs_dir) / "failed-builds"


def baseline_log_path(logs_dir: Path | str | None = None) -> Path:
    """Return the current campaign's pristine-baseline simulator log path.

    A run that publishes a campaign to its report directory keeps the log there instead.
    """
    return workspace_dir(logs_dir) / "baseline.log"


def baseline_build_log_path(logs_dir: Path | str | None = None) -> Path:
    """Return the raw output of a pristine-baseline build that failed."""
    return workspace_dir(logs_dir) / "baseline-build.log"


def compute_scope_hashes(scope_files: list[str], work_dir: Path) -> dict[str, str]:
    """Compute sha256 digests for every scope file.

    Missing files map to the literal string ``"sha256:MISSING"`` so callers
    can distinguish "file went away" from "file is empty" (empty hashes to
    a real digest).
    """
    hashes: dict[str, str] = {}
    for rel in scope_files:
        p = Path(rel) if Path(rel).is_absolute() else work_dir / rel
        hashes[rel] = f"sha256:{file_sha256(p)}" if p.exists() else "sha256:MISSING"
    return hashes
