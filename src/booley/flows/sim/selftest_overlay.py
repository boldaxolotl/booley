"""Doctor fail-path fixture overlays.

Simulation fail-path fixtures sometimes need to replace a file after FuseSoC
has staged a Target. Keep that Doctor-only mechanism out of project Flow
configuration: a project may mirror replacement files beneath
``.booley/config/selftest/<flow>/bad-overlay/``, and the internal Doctor run
copies that tree over the resolved build root.
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Literal

from booley.core import booley_dir_parts

OverlayErrorKind = Literal["unmatched", "config"]

_BAD_OVERLAY_DIR = "bad-overlay"
_UNMATCHED_OVERLAY_MARKER = "no staged file in the resolved build tree"
_CONFIG_OVERLAY_MARKERS = (
    "self-test overlay contains ",
    "self-test overlay destination ",
    "Doctor requested a bad simulation fixture",
)


class SelftestOverlayError(RuntimeError):
    """A Doctor self-test overlay is unsafe or cannot be staged."""


def classify_overlay_error_output(output: str) -> OverlayErrorKind | None:
    """Classify subprocess output from a failed Doctor bad-overlay simulation run."""
    if _UNMATCHED_OVERLAY_MARKER in output:
        return "unmatched"
    if any(marker in output for marker in _CONFIG_OVERLAY_MARKERS):
        return "config"
    return None


def bad_overlay_dir(booley_dir: Path, flow_name: str) -> Path:
    """Return the conventional bad-fixture overlay directory for *flow_name*."""
    return booley_dir_parts.SELFTEST.under(booley_dir) / flow_name / _BAD_OVERLAY_DIR


def has_bad_overlay(booley_dir: Path, flow_name: str) -> bool:
    """Return whether *flow_name* has at least one regular overlay file."""
    root = bad_overlay_dir(booley_dir, flow_name)
    return root.is_dir() and any(
        path.is_file() and not path.is_symlink() for path in root.rglob("*")
    )


def stage_bad_overlay(booley_dir: Path, flow_name: str, build_root: Path) -> int:
    """Copy *flow_name*'s bad-fixture overlay over *build_root*; return the file count.

    Every overlay file must replace an existing regular staged file inside
    *build_root*, and the overlay may hold only real directories and regular
    files. All files are checked before the first copy. The staged file is
    removed before each copy, so a hard-linked file keeps its content.
    """
    source_root = bad_overlay_dir(booley_dir, flow_name)
    if not source_root.is_dir():
        return 0
    root = build_root.resolve()
    copies: list[tuple[Path, Path]] = []
    unmatched: list[str] = []
    for source in sorted(source_root.rglob("*")):
        if source.is_symlink():
            raise SelftestOverlayError(f"self-test overlay contains a symlink: {source}")
        if source.is_dir():
            continue
        if not source.is_file():
            raise SelftestOverlayError(f"self-test overlay contains a non-file: {source}")
        relative = source.relative_to(source_root)
        destination = (build_root / relative).resolve()
        if not destination.is_relative_to(root):
            raise SelftestOverlayError(
                f"self-test overlay destination escapes the build root: {build_root / relative}"
            )
        if destination.is_file():
            copies.append((source, destination))
        else:
            unmatched.append(relative.as_posix())
    if unmatched:
        joined = ", ".join(unmatched)
        subject = "file matches" if len(unmatched) == 1 else "files match"
        raise SelftestOverlayError(
            f"self-test overlay {subject} no staged file in the resolved build tree: "
            f"{joined} (build root: {root}; match the FuseSoC copyto path, "
            "or src/<sanitized_core>/<path> for non-copyto files)"
        )
    for source, destination in copies:
        destination.unlink()  # a fresh inode: never write through a hard link
        shutil.copy(source, destination)
    return len(copies)
