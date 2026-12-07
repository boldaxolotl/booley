"""Host-coordinated Project forget, leftover inspection, and stamp cleanup."""

from __future__ import annotations

import logging
from collections.abc import Iterable
from pathlib import Path

from booley.core.private_store import ProjectStoreEntry
from booley.projects import inventory
from booley.projects.image_keepers import Leftover, PurgeResult, StampPrune
from booley.runtime.images import sweep_absent_owned_images
from booley.runtime.lifecycle_lock import host_lifecycle_lock
from booley.runtime.session import project_resources
from booley.runtime.session.issuance_invalidation import shared_recovery_blocks_command
from booley.runtime.session.path_absence import path_is_gone
from booley.runtime.session.session_issuance import invalidate_project, stamp_store

logger = logging.getLogger(__name__)


def _require_recovered_host() -> None:
    if shared_recovery_blocks_command(read_only=True):
        raise RuntimeError(
            "interrupted Sandbox host state requires recovery before Project cleanup"
        )


def forget_project(project: Path, *, purge: bool = False) -> tuple[Path, PurgeResult | None]:
    """Validate Grants, withdraw the root's Sandbox issuance, then persist forgetting.

    ``purge`` also accepts an already-forgotten absolute root and then removes
    the root's unused images and state volumes, returning what it removed and kept.
    Forgetting also withdraws the root's Sandbox issuance stamp, so a Session of a
    forgotten Project must be reissued before it runs.
    """
    try:
        with host_lifecycle_lock("projects forget"):
            _require_recovered_host()
            forgotten = inventory.forget_project(
                project,
                before_forget=lambda root: invalidate_project(str(root)),
                allow_forgotten=purge,
            )
            if purge:  # purge collects recorded images itself, after releasing tags
                purged = project_resources.purge(str(forgotten))
                with inventory.locked_protected_roots() as roots:
                    sweep_absent_owned_images(roots())
                return forgotten, purged
            from booley.runtime.images import (
                TAG_RETAINED,
                ImageLifecycleError,
                cleanup_owned_images,
            )

            try:
                retained_images = cleanup_owned_images(forgotten)
            except ImageLifecycleError as exc:
                logger.warning("forget image cleanup deferred: %s", exc)
            else:
                for line in retained_images:
                    # A still-tagged image is already in forget's leftover table.
                    if not line.endswith(TAG_RETAINED):
                        logger.warning("forget image cleanup: %s", line)
    except (RuntimeError, OSError) as exc:
        raise inventory.ProjectInventoryError(str(exc)) from exc
    return forgotten, None


def project_leftovers(project: Path) -> tuple[Leftover, ...]:
    """List what a forgotten root still holds in Docker; never mutates."""
    try:
        return project_resources.leftovers(str(project))
    except (RuntimeError, OSError, ValueError) as exc:
        raise inventory.ProjectInventoryError(
            f"forgot {project}, but could not list its leftover Docker resources: {exc}"
        ) from exc


def orphan_stamp_roots(
    stamps: Iterable[ProjectStoreEntry], known: Iterable[str]
) -> tuple[str, ...]:
    """Sort the roots of stamps whose Project is deleted and absent from the inventory.

    Roots that still exist stay out: ``booley init --seed`` worktrees and Projects
    initialized before the inventory existed hold live stamps without being remembered.
    """
    store = stamp_store()
    remembered = {store.filename(root) for root in known}
    return tuple(
        sorted(
            entry.project_root
            for entry in stamps
            if store.filename(entry.project_root) not in remembered
            and path_is_gone(Path(entry.project_root))
        )
    )


def prune_stamps(roots: tuple[str, ...]) -> StampPrune:
    """List the orphan stamps; remove the stamp of each named candidate.

    Runs no Docker command and leaves the Project Inventory alone. A named root that
    is not a candidate is kept untouched.
    """
    try:
        with host_lifecycle_lock("projects prune-stamps"):
            _require_recovered_host()
            with inventory.locked_protected_roots() as protected:
                store = stamp_store()
                candidates = orphan_stamp_roots(store.scan_each()[0], protected())
                by_name = {store.filename(root): root for root in candidates}
                withdrawn: list[str] = []
                kept: list[str] = []
                for root in dict.fromkeys(roots):
                    candidate = by_name.get(store.filename(root))
                    if candidate is None:
                        kept.append(root)
                        continue
                    invalidate_project(candidate)
                    withdrawn.append(candidate)
                return StampPrune(candidates, tuple(withdrawn), tuple(kept))
    except (RuntimeError, OSError) as exc:
        raise inventory.ProjectInventoryError(str(exc)) from exc
