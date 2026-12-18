"""Host-owned inventory of remembered Project paths."""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from booley.core.boundary import BoundaryError, as_str, require_dict, require_list
from booley.core.host_shell import quote_arg
from booley.core.path_links import is_link_or_junction
from booley.core.private_store import PrivateStore
from booley.core.user_paths import config_dir
from booley.eda.provisioning import authority

SCHEMA_VERSION = 1
_STATE_FILENAME = "projects.json"
_LOCK_FILENAME = "projects.lock"


class ProjectInventoryError(RuntimeError):
    """Persistence or discovery of a remembered Project path failed."""


class ProjectStatus(StrEnum):
    """Observed availability of one remembered Project path."""

    PRESENT = "present"
    MISSING = "missing"
    UNINITIALIZED = "uninitialized"
    MIGRATION_NEEDED = "migration-needed"


@dataclass(frozen=True, slots=True)
class ProjectGrantSummary:
    """One Project Grant rendered through the inventory interface."""

    kind: str
    installation: str | None
    license_profile: str | None


@dataclass(frozen=True, slots=True)
class ProjectInventoryEntry:
    """One remembered Project path and its joined host administration state."""

    project_root: str
    status: ProjectStatus
    remembered: bool
    grants: tuple[ProjectGrantSummary, ...]
    remedy: str | None = None


def remember_project(project_root: Path) -> Path:
    """Remember one strictly resolved initialized Project Root idempotently."""
    project = _initialized_project(project_root)
    with _locked_roots() as roots:
        roots.add(str(project))
    return project


def discover_projects(search_roots: tuple[Path, ...]) -> tuple[Path, ...]:
    """Discover initialized Projects beneath explicit roots without following symlinks."""
    if not search_roots:
        raise ProjectInventoryError("Project discovery requires at least one search root")
    discovered: set[Path] = set()
    for candidate in search_roots:
        root = _existing_search_root(candidate)
        discovered.update(_discover_under(root))
    with _locked_roots() as roots:
        roots.update(str(project) for project in discovered)
    return tuple(sorted(discovered, key=str))


def forget_project(
    project_root: Path,
    *,
    before_forget: Callable[[Path], None] | None = None,
    allow_forgotten: bool = False,
) -> Path:
    """Forget one exact remembered Project path.

    With ``allow_forgotten``, an absolute root is taken exactly as written,
    whether remembered or not (including a deleted directory), so its leftovers
    can be cleaned; the live-Grant guard still applies.
    """
    with _locked_roots() as roots:
        grants = _authority_grants()
        if allow_forgotten and project_root.is_absolute():
            # Never follow symlinks: the path may now point at another Project.
            known = roots | {grant.project_root for grant in grants}
            identity = _stored_spelling(os.path.normpath(str(project_root)), known)
        else:
            identity = _remembered_identity(project_root, roots)
        live = [grant for grant in grants if grant.project_root == identity]
        if live:
            commands = " and ".join(
                f"`booley eda grant revoke --kind {grant.kind} {quote_arg(identity)}`"
                for grant in live
            )
            raise ProjectInventoryError(
                f"cannot forget {identity}: revoke its live Project Grant first with {commands}"
            )
        if before_forget is not None:
            before_forget(Path(identity))
        roots.discard(identity)
    return Path(identity)


def known_roots() -> frozenset[str]:
    """Return remembered and Grant roots without probing any Project's status."""
    return frozenset(_load_roots() | _grant_roots())


def project_inventory() -> tuple[ProjectInventoryEntry, ...]:
    """Return every remembered Project path in deterministic path order."""
    remembered = _load_roots()
    grants_by_root: dict[str, list[ProjectGrantSummary]] = {}
    for grant in _authority_grants():
        grants_by_root.setdefault(grant.project_root, []).append(
            ProjectGrantSummary(grant.kind, grant.installation, grant.license_profile)
        )
    roots = remembered | set(grants_by_root)
    return tuple(
        _inventory_entry(
            root,
            remembered=root in remembered,
            grants=tuple(sorted(grants_by_root.get(root, ()), key=lambda grant: grant.kind)),
        )
        for root in sorted(roots)
    )


@contextmanager
def locked_protected_roots() -> Iterator[Callable[[], frozenset[str]]]:
    """Hold inventory stable and expose fresh remembered and Grant identities.

    Callers acquire lifecycle coordination first. Grant reads take no authority
    lock: production Grant mutations are serialized by lifecycle coordination.
    """
    store = _store()
    store.ensure_directory()
    with store.locked(
        _LOCK_FILENAME,
        busy_message="Project Inventory is busy with another operation; retry later",
    ):
        roots = _load_roots()
        yield lambda: frozenset(roots | {grant.project_root for grant in _authority_grants()})


def state_path() -> Path:
    """Return the XDG-aware private Project Inventory path."""
    return config_dir() / _STATE_FILENAME


def _store() -> PrivateStore:
    root = config_dir()
    return PrivateStore(root, root.parent, "Project Inventory", ProjectInventoryError)


def _initialized_project(project_root: Path) -> Path:
    try:
        project = project_root.resolve(strict=True)
    except OSError as exc:
        raise ProjectInventoryError(
            f"Project Root is unavailable: {project_root} ({exc})"
        ) from exc
    from booley.core.booley_layout import require_current_layout

    require_current_layout(project)
    if not project.is_dir() or not _has_booley_dir(project):
        raise ProjectInventoryError(f"not an initialized Booley Project: {project}")
    return project


def _has_booley_dir(project: Path) -> bool:
    """Whether *project* has its own Booley Directory (``.booley``)."""
    from booley.core.booley_layout import BOOLEY_DIR_NAME

    return (project / BOOLEY_DIR_NAME).is_dir()


def _existing_search_root(search_root: Path) -> Path:
    try:
        root = search_root.resolve(strict=True)
    except OSError as exc:
        raise ProjectInventoryError(
            f"discovery root is unavailable: {search_root} ({exc})"
        ) from exc
    if not root.is_dir():
        raise ProjectInventoryError(f"discovery root is not a directory: {root}")
    return root


def _resolved_within(path: Path, search_root: Path) -> Path | None:
    try:
        resolved = path.resolve(strict=True)
    except OSError:
        return None
    if not resolved.is_relative_to(search_root):
        return None
    return resolved


def _discover_under(search_root: Path) -> set[Path]:
    discovered: set[Path] = set()
    seen: set[Path] = set()
    pending = [search_root]
    while pending:
        resolved = _resolved_within(pending.pop(), search_root)
        if resolved is None or resolved in seen:
            continue
        seen.add(resolved)
        if _is_initialized_checkout(resolved):
            discovered.add(resolved)
            continue
        pending.extend(_child_directories(resolved))
    return discovered


def _is_initialized_checkout(path: Path) -> bool:
    from booley.core.booley_layout import BooleyLayoutError, Layout, classify_layout

    if not (path / ".git").exists():
        return False
    try:
        return classify_layout(path) is Layout.CURRENT
    except BooleyLayoutError:
        return False


def _child_directories(path: Path) -> list[Path]:
    children: list[Path] = []
    try:
        with os.scandir(path) as entries:
            for entry in entries:
                if entry.name in {".git", ".booley"}:
                    continue
                if entry.is_dir(follow_symlinks=False) and not is_link_or_junction(entry):
                    children.append(Path(entry.path))
    except OSError as exc:
        raise ProjectInventoryError(f"cannot scan discovery root {path}: {exc}") from exc
    return children


def _inventory_entry(
    root: str, *, remembered: bool, grants: tuple[ProjectGrantSummary, ...]
) -> ProjectInventoryEntry:
    status = _status(Path(root))
    remedy = (
        _migration_remedy(root, remembered=remembered, has_grants=bool(grants))
        if status is ProjectStatus.MIGRATION_NEEDED
        else None
    )
    return ProjectInventoryEntry(root, status, remembered, grants, remedy=remedy)


def _migration_remedy(root: str, *, remembered: bool, has_grants: bool) -> str:
    quoted = quote_arg(root)
    doctor = f"run `booley -C {quoted} host doctor` for migration steps"
    if remembered and not has_grants:
        return f"{doctor}, or `booley projects forget {quoted}`"
    return doctor


def _status(project_root: Path) -> ProjectStatus:
    if not project_root.exists():
        return ProjectStatus.MISSING
    from booley.core.booley_layout import BooleyLayoutError, Layout, classify_layout

    try:
        layout = classify_layout(project_root)
    except BooleyLayoutError:
        return ProjectStatus.MIGRATION_NEEDED
    if layout is Layout.CURRENT:
        return ProjectStatus.PRESENT
    return ProjectStatus.UNINITIALIZED


def _remembered_identity(project_root: Path, roots: set[str]) -> str:
    if project_root.is_absolute():
        lexical = os.path.normpath(str(project_root))
        if lexical in roots:
            return lexical
    if project_root.exists():
        canonical = str(project_root.resolve(strict=True))
        if canonical in roots:
            return canonical
    raise ProjectInventoryError(
        f"Project Root is not remembered: {project_root}; copy the exact path "
        "from `booley projects`, or for a deleted folder pass the exact absolute "
        "root to `booley projects forget --purge`"
    )


def _load_roots() -> set[str]:
    store = _store()
    store.validate_existing_directory()
    path = state_path()
    if not path.exists():
        return set()
    try:
        raw = store.read_json(_STATE_FILENAME)
        return _decode_roots(raw)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, BoundaryError) as exc:
        raise ProjectInventoryError(f"Project Inventory is unreadable: {exc}") from exc


def _decode_roots(raw: object) -> set[str]:
    document = require_dict(raw, field="Project Inventory")
    if set(document) != {"schema", "projects"}:
        raise BoundaryError("Project Inventory has an invalid top-level schema")
    if document["schema"] != SCHEMA_VERSION:
        raise BoundaryError("Project Inventory has an unsupported schema")
    values = require_list(document["projects"], field="Project Inventory projects")
    roots: list[str] = []
    for index, value in enumerate(values):
        root = as_str(value)
        if root is None:
            raise BoundaryError(f"Project Inventory projects[{index}] must be a string")
        if not Path(root).is_absolute() or os.path.normpath(root) != root:
            raise BoundaryError(f"Project Inventory projects[{index}] must be an absolute root")
        roots.append(root)
    if len(roots) != len(set(roots)):
        raise BoundaryError("Project Inventory contains a duplicate root")
    return set(roots)


def _grant_roots() -> set[str]:
    return {grant.project_root for grant in _authority_grants()}


def _stored_spelling(identity: str, known: set[str]) -> str:
    """Map a case variant to the stored root where the OS folds case (a no-op on POSIX)."""
    if identity in known:
        return identity
    folded = os.path.normcase(identity)
    return next((root for root in sorted(known) if os.path.normcase(root) == folded), identity)


def _authority_grants() -> tuple[authority.ProjectGrant, ...]:
    try:
        return authority.load_state().grants
    except authority.AuthorityError as exc:
        raise ProjectInventoryError(f"cannot read Project Grants: {exc}") from exc


@contextmanager
def _locked_roots() -> Iterator[set[str]]:
    store = _store()
    store.ensure_directory()
    with store.locked(
        _LOCK_FILENAME,
        busy_message="Project Inventory is busy with another operation; retry later",
    ):
        roots = _load_roots()
        yield roots
        payload = json.dumps(
            {"schema": SCHEMA_VERSION, "projects": sorted(roots)}, indent=2, sort_keys=True
        )
        store.atomic_write_text(_STATE_FILENAME, payload + "\n")
