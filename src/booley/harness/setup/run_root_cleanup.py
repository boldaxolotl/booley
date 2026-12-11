"""Marker-guarded removal of one Project Setup run root.

``prepare`` stamps ``.booley/build/setup/<run-id>/``; ``apply`` removes only a stamped root,
deleting the marker last so failures stay retryable.
"""

from __future__ import annotations

import os
import shutil
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from booley.core import booley_dir_parts
from booley.core.booley_dir import BOOLEY_DIR_NAME, BooleyPaths, create_build_folder

MARKER = ".booley-setup-run"


class CleanupRefusedError(RuntimeError):
    """The run root cannot be proven ours; nothing was deleted (CLI exit 2)."""


def _report(status: str, root: Path, files: Sequence[dict[str, Any]] = ()) -> dict[str, Any]:
    """The JSON-ready outcome: ``status`` is ``prepared|preview|removed|gone|kept``."""
    total = sum(item["bytes"] for item in files)
    return {
        "status": status,
        "run_id": root.name,
        "run_root": str(root),
        "files": list(files),
        "bytes": total,
        "kept": [],
    }


def _locate(project_root: Path, run_id: str) -> tuple[Path, Path]:
    """Validate the run ID; return ``(booley_dir, run_root)`` or refuse on any symlink."""
    if not run_id or run_id in {".", ".."} or Path(run_id).name != run_id or not run_id.isascii():
        raise CleanupRefusedError("run_id must be one safe ASCII path component")
    root = project_root.resolve()
    try:
        selected = BooleyPaths.for_checkout(root).checkout_dir
        booley_dir = root / BOOLEY_DIR_NAME
    except (OSError, RuntimeError, ValueError) as exc:
        raise CleanupRefusedError(f"cannot resolve the Booley Directory: {exc}") from exc
    if selected.resolve() != booley_dir.resolve() or not booley_dir.is_dir():
        raise CleanupRefusedError("no Booley Directory was found")
    run_root = booley_dir_parts.SETUP_TMP.under(booley_dir) / run_id
    for path in (*reversed(run_root.parents[:3]), run_root):
        if path.is_symlink():
            raise CleanupRefusedError(f"refusing symlinked path: {path}")
    return booley_dir, run_root


def prepare(project_root: Path, run_id: str | None = None) -> dict[str, Any]:
    """Create a fresh, marked run root (``run_id`` defaults to a random token)."""
    run_id = run_id or uuid.uuid4().hex
    booley_dir, run_root = _locate(project_root, run_id)
    create_build_folder(booley_dir)
    run_root.parent.mkdir(parents=True, exist_ok=True)
    try:
        run_root.mkdir()
    except FileExistsError as exc:
        raise CleanupRefusedError(f"run root already exists: {run_root}") from exc
    (run_root / MARKER).write_text("booley setup run root\n", encoding="utf-8")
    return _report("prepared", run_root)


def _inventory(root: Path) -> list[dict[str, Any]]:
    """Every file and symlink under the run root; symlinks are listed, never followed."""
    found = sorted(Path(d) / n for d, subdirs, names in os.walk(root) for n in names + subdirs)
    return [
        {"path": str(p.relative_to(root)), "bytes": p.lstat().st_size}
        for p in found
        if p.is_symlink() or not p.is_dir()
    ]


def preview(project_root: Path, run_id: str) -> dict[str, Any]:
    """List what ``apply`` would remove; read-only, no marker or lock needed."""
    _, run_root = _locate(project_root, run_id)
    if not run_root.exists():
        return _report("gone", run_root)
    return _report("preview", run_root, _inventory(run_root))


def apply(project_root: Path, run_id: str) -> dict[str, Any]:
    """Remove the marked run root; keep it on any filesystem failure."""
    _, run_root = _locate(project_root, run_id)
    if not run_root.exists():
        return _report("gone", run_root)
    if not (run_root / MARKER).is_file():
        raise CleanupRefusedError(f"{run_root} has no {MARKER} marker; remove it by hand")
    report = _report("removed", run_root, _inventory(run_root))
    try:  # children first, marker last: a failed removal stays retryable
        for path in sorted(run_root.iterdir(), key=lambda entry: entry.name == MARKER):
            shutil.rmtree(path) if path.is_dir() and not path.is_symlink() else path.unlink()
        run_root.rmdir()
    except OSError as exc:
        kept = [{"reason": str(exc), "path": str(Path(exc.filename or run_root))}]
        if not (run_root / MARKER).exists():
            try:
                (run_root / MARKER).touch()  # restore marker so retry stays authorized
            except OSError as restore_exc:
                kept.append(
                    {
                        "reason": (
                            f"could not restore {MARKER} ({restore_exc}); "
                            f"remove {run_root} by hand"
                        ),
                        "path": str(run_root / MARKER),
                    }
                )
        return {**report, "status": "kept", "kept": kept}
    return report
