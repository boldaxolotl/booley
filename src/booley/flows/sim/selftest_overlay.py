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

from booley.core import booley_dir_parts

_BAD_OVERLAY_DIR = "bad-overlay"
BAD_RUN_CWD_DIR = ".booley-doctor-run-cwd"
_ATTEMPT_TOKEN_RE = re.compile(r"[0-9a-f]{32}")
_OWNED_VIEW_RE = re.compile(rf"{re.escape(BAD_RUN_CWD_DIR)}-(?:[0-9a-f]{{16}}|a-[0-9a-f]{{32}})")


class SelftestOverlayError(RuntimeError):
    """A Doctor self-test overlay is unsafe or cannot be staged."""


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


def _ensure_within_build_root(destination: Path, resolved_build_root: Path) -> None:
    """Reject destinations whose resolved path escapes *resolved_build_root*."""
    if not destination.resolve().is_relative_to(resolved_build_root):
        raise SelftestOverlayError(
            f"self-test overlay destination escapes the build root: {destination}"
        )


def stage_bad_overlay(booley_dir: Path, flow_name: str, build_root: Path) -> int:
    """Copy *flow_name*'s bad-fixture overlay over *build_root*.

    The overlay must contain only real directories and regular files. Symlinks
    are rejected on both sides so a project fixture cannot redirect a copy
    outside the resolved build tree.
    """
    source_root = bad_overlay_dir(booley_dir, flow_name)
    if not source_root.is_dir():
        return 0
    resolved_build_root = build_root.resolve()
    copied = 0
    for source in sorted(source_root.rglob("*")):
        if source.is_symlink():
            raise SelftestOverlayError(f"self-test overlay contains a symlink: {source}")
        relative = source.relative_to(source_root)
        destination = build_root / relative
        if source.is_dir():
            _ensure_within_build_root(destination, resolved_build_root)
            destination.mkdir(parents=True, exist_ok=True)
            continue
        if not source.is_file():
            raise SelftestOverlayError(f"self-test overlay contains a non-file: {source}")
        _ensure_within_build_root(destination, resolved_build_root)
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(source, destination)
        copied += 1
    return copied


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
        copied = stage_bad_run_overlay(
            booley_dir, flow_name, run_cwd, view, project_root=project_root
        )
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


def _is_run_view_dir(run_cwd: Path, runs_root: Path) -> bool:
    """Return whether *run_cwd* is a non-symlinked Simulation Record Run View directory."""
    resolved_root = runs_root.resolve()
    try:
        relative = run_cwd.relative_to(resolved_root)
    except ValueError:
        return False
    if not relative.parts or ".." in relative.parts:
        return False
    current = resolved_root
    for part in relative.parts:
        current /= part
        if current.is_symlink():
            return False
    return True


def _run_view_target(source: Path, project_root: Path) -> Path | None:
    """Return the real Project path linked by a Run View entry, or ``None`` if unsafe."""
    raw_target = source.readlink()
    if not raw_target.is_absolute():
        return None
    try:
        relative = raw_target.relative_to(project_root)
    except ValueError:
        return None
    if not relative.parts or ".." in relative.parts:
        return None
    current = project_root
    for part in relative.parts:
        current /= part
        if current.is_symlink():
            return None
    return current


def _resolve_runtime_source(
    source: Path, run_view_project_root: Path | None
) -> tuple[Path, Path | None]:
    """Step through at most one Booley-created Run View symlink into *run_view_project_root*."""
    if not source.is_symlink():
        return source, run_view_project_root
    if run_view_project_root is not None:
        target = _run_view_target(source, run_view_project_root)
        if target is not None:
            return target, None
    raise SelftestOverlayError(f"self-test overlay crosses a symlinked runtime path: {source}")


def _mirror_excluded_ancestor(
    source: Path,
    destination: Path,
    shadow_root: Path,
    excluded_dir: Path,
    run_view_project_root: Path | None = None,
) -> bool:
    """Materialize an ancestor of *excluded_dir* without mirroring it."""
    resolved_source = source.resolve()
    if not source.is_dir() or not excluded_dir.is_relative_to(resolved_source):
        return False
    target, next_run_view_root = _resolve_runtime_source(source, run_view_project_root)
    _mirror_runtime_dir(target, destination, set(), shadow_root, excluded_dir, next_run_view_root)
    return True


def _mirror_runtime_dir(
    source_dir: Path,
    shadow_dir: Path,
    overlay_parts: set[tuple[str, ...]],
    shadow_root: Path,
    excluded_dir: Path,
    run_view_project_root: Path | None = None,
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
                if _mirror_excluded_ancestor(
                    source, destination, shadow_root, excluded_dir, run_view_project_root
                ):
                    continue
                destination.symlink_to(resolved_source, target_is_directory=source.is_dir())
                continue
            target, next_run_view_root = _resolve_runtime_source(source, run_view_project_root)
            deeper = {parts for parts in remainders if parts}
            if deeper:
                if not target.is_dir():
                    raise SelftestOverlayError(
                        f"self-test overlay runtime ancestor is not a directory: {source}"
                    )
                _mirror_runtime_dir(
                    target, destination, deeper, shadow_root, excluded_dir, next_run_view_root
                )

    for name, remainders in branches.items():
        deeper = {parts for parts in remainders if parts}
        if deeper and not (shadow_dir / name).exists():
            _mirror_runtime_dir(
                source_dir / name, shadow_dir / name, deeper, shadow_root, excluded_dir, None
            )


def stage_bad_run_overlay(
    booley_dir: Path,
    flow_name: str,
    run_cwd: Path,
    shadow_root: Path,
    *,
    project_root: Path | None = None,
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
    entries = [path for path in sorted(source_root.rglob("*")) if not path.is_symlink()]
    if not any(path.is_file() for path in entries):
        return 0
    if not run_cwd.is_dir():
        raise SelftestOverlayError(f"simulation run_cwd is not a directory: {run_cwd}")
    overlay_parts = {
        (*path.relative_to(source_root).parts, "")
        if path.is_dir()
        else path.relative_to(source_root).parts
        for path in entries
        if path.is_file() or path.is_dir()
    }
    runs_root = booley_dir_parts.SIMULATION_RUNS.under(booley_dir)
    run_view_project_root = (
        project_root.resolve()
        if project_root is not None and _is_run_view_dir(run_cwd, runs_root)
        else None
    )
    _remove_shadow(shadow_root)
    _mirror_runtime_dir(
        run_cwd, shadow_root, overlay_parts, shadow_root, booley_dir, run_view_project_root
    )
    return stage_bad_overlay(booley_dir, flow_name, shadow_root)
