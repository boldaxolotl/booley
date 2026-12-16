"""Doctor fail-path fixture overlays.

Simulation fail-path fixtures sometimes need to replace a file after FuseSoC
has staged a Target. Keep that Doctor-only mechanism out of project Flow
configuration: a project may mirror replacement files beneath
``.booley/config/selftest/<flow>/bad-overlay/``, and the internal Doctor run
copies that tree over the resolved build root.
"""

from __future__ import annotations

import re
import shutil
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Literal

from booley.core import booley_dir_parts

OverlayErrorKind = Literal["unmatched", "config", "runtime"]

_BAD_OVERLAY_DIR = "bad-overlay"
BAD_RUN_CWD_DIR = ".booley-doctor-run-cwd"
_ATTEMPT_TOKEN_RE = re.compile(r"[0-9a-f]{32}")
_OWNED_VIEW_RE = re.compile(rf"{re.escape(BAD_RUN_CWD_DIR)}-(?:[0-9a-f]{{16}}|a-[0-9a-f]{{32}})")
_UNMATCHED_OVERLAY_MARKER = "no staged file in the resolved build tree"
_CONFIG_OVERLAY_MARKERS = (
    "self-test overlay contains ",
    "self-test overlay destination ",
    "Doctor requested a bad simulation fixture",
)
_RUNTIME_OVERLAY_MARKERS = (
    "could not stage Doctor runtime view",
    "could not remove Doctor runtime view",
    "Doctor generation parent is ",
    "self-test overlay crosses a symlinked runtime path",
    "self-test overlay runtime ancestor is not a directory",
    "simulation run_cwd is not a directory",
)


class SelftestOverlayError(RuntimeError):
    """A Doctor self-test overlay is unsafe or cannot be staged."""


def classify_overlay_error_output(output: str) -> OverlayErrorKind | None:
    """Classify subprocess output from a failed Doctor bad-overlay simulation run."""
    if _UNMATCHED_OVERLAY_MARKER in output:
        return "unmatched"
    if any(marker in output for marker in _CONFIG_OVERLAY_MARKERS):
        return "config"
    if any(marker in output for marker in _RUNTIME_OVERLAY_MARKERS):
        return "runtime"
    return None


def _validated_generation_parent(project_root: Path, generation_parent: Path) -> Path:
    """Validate the leased generation parent without following its ancestors."""
    root = project_root.resolve()
    parent = Path(generation_parent)
    try:
        relative = parent.relative_to(root)
    except ValueError as exc:
        raise SelftestOverlayError(
            f"Doctor generation parent is outside the Project: {generation_parent}"
        ) from exc
    if ".." in relative.parts:
        raise SelftestOverlayError(
            f"Doctor generation parent is outside the Project: {generation_parent}"
        )
    current = root
    for part in relative.parts:
        current /= part
        if current.is_symlink():
            raise SelftestOverlayError(f"Doctor generation parent is a symlink: {current}")
    if not parent.resolve().is_relative_to(root):
        raise SelftestOverlayError(
            f"Doctor generation parent is outside the Project: {generation_parent}"
        )
    return parent


def doctor_runtime_view_path(
    project_root: Path, generation_parent: Path, attempt_token: str
) -> Path:
    """Return the attempt-owned runtime view beside a leased generation."""
    if _ATTEMPT_TOKEN_RE.fullmatch(attempt_token) is None:
        raise SelftestOverlayError(f"invalid Doctor attempt token: {attempt_token!r}")
    parent = _validated_generation_parent(project_root, generation_parent)
    return parent / f"{BAD_RUN_CWD_DIR}-a-{attempt_token}"


def bad_overlay_dir(booley_dir: Path, flow_name: str) -> Path:
    """Return the conventional bad-fixture overlay directory for *flow_name*."""
    return booley_dir_parts.SELFTEST.under(booley_dir) / flow_name / _BAD_OVERLAY_DIR


def has_bad_overlay(booley_dir: Path, flow_name: str) -> bool:
    """Return whether *flow_name* has at least one regular overlay file."""
    root = bad_overlay_dir(booley_dir, flow_name)
    return root.is_dir() and any(
        path.is_file() and not path.is_symlink() for path in root.rglob("*")
    )


def _collect_overlay_files(source_root: Path) -> list[tuple[Path, Path]]:
    """Collect ``(source, relative)`` regular files under *source_root*."""
    files: list[tuple[Path, Path]] = []
    for source in sorted(source_root.rglob("*")):
        if source.is_symlink():
            raise SelftestOverlayError(f"self-test overlay contains a symlink: {source}")
        if source.is_dir():
            continue
        if not source.is_file():
            raise SelftestOverlayError(f"self-test overlay contains a non-file: {source}")
        files.append((source, source.relative_to(source_root)))
    return files


def _validated_destination(target_root: Path, resolved_target: Path, relative: Path) -> Path:
    """Verify *target_root / relative* stays inside *resolved_target* without symlinks."""
    destination = target_root / relative
    if not destination.resolve().is_relative_to(resolved_target):
        raise SelftestOverlayError(
            f"self-test overlay destination escapes the build root: {destination}"
        )
    current = resolved_target
    for part in relative.parts:
        current /= part
        if current.is_symlink():
            raise SelftestOverlayError(
                f"self-test overlay destination crosses a symlink: {current}"
            )
    return resolved_target / relative


def _copy_overlay_files(source_root: Path, target_root: Path, *, require_existing: bool) -> int:
    """Validate and copy regular files from *source_root* into *target_root*."""
    if not source_root.is_dir():
        return 0
    entries = _collect_overlay_files(source_root)
    if not entries:
        return 0
    resolved_target = target_root.resolve()
    staged: list[tuple[Path, Path]] = []
    unmatched: list[str] = []
    for source, relative in entries:
        destination = _validated_destination(target_root, resolved_target, relative)
        if require_existing and not destination.is_file():
            unmatched.append(relative.as_posix())
        else:
            staged.append((source, destination))
    if unmatched:
        joined = ", ".join(unmatched)
        subject = "file matches" if len(unmatched) == 1 else "files match"
        raise SelftestOverlayError(
            f"self-test overlay {subject} no staged file in the resolved build tree: "
            f"{joined} (build root: {resolved_target}; match the FuseSoC copyto path, "
            "or src/<sanitized_core>/<path> for non-copyto files)"
        )
    for source, destination in staged:
        shutil.copy(source, destination)
    return len(staged)


def stage_bad_overlay(booley_dir: Path, flow_name: str, build_root: Path) -> int:
    """Copy *flow_name*'s bad-fixture overlay over *build_root*.

    Every overlay file must replace an existing regular staged file in
    *build_root*. The overlay must contain only real directories and regular
    files, and symlinks are rejected on both sides.
    """
    return _copy_overlay_files(
        bad_overlay_dir(booley_dir, flow_name), build_root, require_existing=True
    )


def _remove_shadow(path: Path) -> None:
    """Remove one stale Doctor-owned shadow without following its symlinks."""
    if path.is_symlink() or (path.exists() and not path.is_dir()):
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(path)


def _remove_owned_views(generation_parent: Path) -> None:
    """Remove exact legacy and attempt-owned views in one leased slot."""
    for child in sorted(generation_parent.iterdir(), key=lambda path: path.name):
        if _OWNED_VIEW_RE.fullmatch(child.name):
            _remove_shadow(child)


def _note_cleanup_failure(primary: BaseException, path: Path, error: OSError) -> None:
    """Keep a body or staging error primary while recording cleanup failure."""
    primary.add_note(f"could not remove Doctor runtime view {path}: {error}")


def _cleanup_managed_view(view: Path, primary: BaseException | None) -> None:
    """Remove a managed view, preserving any active staging or body error."""
    try:
        _remove_shadow(view)
    except OSError as cleanup_error:
        if primary is not None:
            _note_cleanup_failure(primary, view, cleanup_error)
            return
        raise SelftestOverlayError(
            f"could not remove Doctor runtime view {view}: {cleanup_error}"
        ) from cleanup_error


@contextmanager
def managed_runtime_view(
    checkout_root: Path,
    booley_dir: Path,
    flow_name: str,
    run_cwd: Path,
    generation_parent: Path,
    attempt_token: str,
) -> Iterator[Path]:
    """Stage and remove one attempt-scoped Doctor runtime view."""
    project_root = checkout_root.resolve()
    parent = _validated_generation_parent(project_root, generation_parent)
    view = doctor_runtime_view_path(project_root, parent, attempt_token)
    staged = False
    try:
        _remove_owned_views(parent)
        copied = stage_bad_run_overlay(booley_dir, flow_name, run_cwd, view)
        if copied == 0:
            raise SelftestOverlayError(
                f"Doctor requested a bad simulation fixture, but "
                f"{bad_overlay_dir(booley_dir, flow_name)} is empty"
            )
        staged = True
    except SelftestOverlayError:
        raise
    except (OSError, ValueError, shutil.Error) as exc:
        raise SelftestOverlayError(f"could not stage Doctor runtime view: {exc}") from exc
    finally:
        if not staged:
            _cleanup_managed_view(view, sys.exc_info()[1])
    try:
        yield view
    finally:
        _cleanup_managed_view(view, sys.exc_info()[1])


def _mirror_excluded_ancestor(
    source: Path, destination: Path, shadow_root: Path, excluded_dir: Path
) -> bool:
    """Materialize an ancestor of *excluded_dir* without mirroring it."""
    resolved_source = source.resolve()
    if not source.is_dir() or not excluded_dir.is_relative_to(resolved_source):
        return False
    if source.is_symlink():
        raise SelftestOverlayError(f"self-test overlay crosses a symlinked runtime path: {source}")
    _mirror_runtime_dir(source, destination, set(), shadow_root, excluded_dir)
    return True


def _mirror_runtime_dir(
    source_dir: Path,
    shadow_dir: Path,
    overlay_parts: set[tuple[str, ...]],
    shadow_root: Path,
    excluded_dir: Path,
) -> None:
    """Mirror *source_dir* cheaply, excluding project infrastructure."""
    shadow_dir.mkdir(parents=True, exist_ok=True)
    branches: dict[str, set[tuple[str, ...]]] = {}
    for parts in overlay_parts:
        branches.setdefault(parts[0], set()).add(parts[1:])

    if source_dir.is_dir():
        for source in source_dir.iterdir():
            if source == shadow_root:
                continue
            resolved_source = source.resolve()
            if resolved_source == excluded_dir:
                continue
            remainders = branches.get(source.name)
            destination = shadow_dir / source.name
            if remainders is None:
                if _mirror_excluded_ancestor(source, destination, shadow_root, excluded_dir):
                    continue
                destination.symlink_to(source.resolve(), target_is_directory=source.is_dir())
                continue
            if source.is_symlink():
                raise SelftestOverlayError(
                    f"self-test overlay crosses a symlinked runtime path: {source}"
                )
            deeper = {parts for parts in remainders if parts}
            if deeper:
                if not source.is_dir():
                    raise SelftestOverlayError(
                        f"self-test overlay runtime ancestor is not a directory: {source}"
                    )
                _mirror_runtime_dir(source, destination, deeper, shadow_root, excluded_dir)

    for name, remainders in branches.items():
        deeper = {parts for parts in remainders if parts}
        if deeper and not (shadow_dir / name).exists():
            _mirror_runtime_dir(
                source_dir / name, shadow_dir / name, deeper, shadow_root, excluded_dir
            )


def stage_bad_run_overlay(
    booley_dir: Path, flow_name: str, run_cwd: Path, shadow_root: Path
) -> int:
    """Create an isolated runtime view and apply the bad fixture within it.

    Simulators deliberately run from a project-configured directory because
    testbenches often open firmware or vectors relative to their process cwd.
    FuseSoC can also stage those same inputs beneath its build tree.  A Doctor
    overlay therefore needs both views: the ordinary runtime tree remains
    visible through symlinks, while overlay paths are private real files in the
    per-build shadow.  The project-owned inputs are never modified.
    """
    booley_dir = booley_dir.resolve()
    source_root = bad_overlay_dir(booley_dir, flow_name)
    files = [
        path for path in sorted(source_root.rglob("*")) if path.is_file() and not path.is_symlink()
    ]
    if not files:
        return 0
    if not run_cwd.is_dir():
        raise SelftestOverlayError(f"simulation run_cwd is not a directory: {run_cwd}")
    overlay_parts = {path.relative_to(source_root).parts for path in files}
    _remove_shadow(shadow_root)
    _mirror_runtime_dir(run_cwd, shadow_root, overlay_parts, shadow_root, booley_dir)
    return _copy_overlay_files(source_root, shadow_root, require_existing=False)
