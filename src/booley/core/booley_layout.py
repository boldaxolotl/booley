"""Read-only layout and refusal boundary for the Booley Directory."""

from __future__ import annotations

import hashlib
import logging
import os
import tomllib
from enum import StrEnum
from pathlib import Path

from booley.core.booley_dir_parts import (
    BOOLEY_TOML,
    DOCTOR_TMP,
    JOB_LOGS,
    MOVED_BOOLEY_DIR_PATHS,
    PIPELINE_TOML,
    BooleyDirClass,
    BooleyDirPart,
    BooleyDirPath,
)
from booley.core.boundary import as_dict
from booley.core.checkout_role import is_booley_source_checkout
from booley.core.user_paths import config_dir

logger = logging.getLogger(__name__)

BOOLEY_DIR_NAME = ".booley"
# Doctor's scratch root inside the Booley Directory; deep checks write Flow reports below it.
DOCTOR_TMP_DIR = DOCTOR_TMP.under(Path())
# Doctor's per-check report folders: ``checks/<key>/<run>/flow-reports``, one per Doctor run.
DOCTOR_CHECKS_DIR = DOCTOR_TMP_DIR / "checks"
# The shared report root Doctor versions before #7247 wrote, at its old location
# (before ``build/``, ADR 0111): Doctor still deletes what they left there.
RETIRED_DOCTOR_REPORTS_DIR = Path("tmp", "doctor", "flow-reports")
# Job logs inside the Booley Directory (``common/job_logs``): one subdirectory per MCP
# session, whose Flow reports live at ``<session>/.runtime/flow-reports``, plus
# ``standalone/`` for Standalone Job logs.
JOB_LOGS_DIR_NAME = JOB_LOGS.under(Path()).as_posix()


class BooleyLayoutError(RuntimeError):
    """Project layout requires explicit initialization or human reconciliation."""


class SymlinkedBooleyDirError(BooleyLayoutError):
    """A Project's ``.booley`` entry is a symlink, which Booley refuses."""

    def __init__(self, entry: Path) -> None:
        target = os.path.realpath(entry)
        self.entry = entry
        self.target = target
        self.detail = (
            f"{entry} is a symlink to {target}; a symlinked {BOOLEY_DIR_NAME} is not supported"
        )
        self.remedy = (
            "on the host, remove the link; move its target to .booley at the Project Root (if "
            "the target is its own Git repository, keep a clone or archive of it and commit "
            "its files without the .git entry in the Project repository); rerun "
            "`booley init`; then recreate a running Sandbox"
        )
        super().__init__(f"{self.detail}; {self.remedy}")


class Layout(StrEnum):
    """The observed local directory arrangement, without following links."""

    ABSENT = "absent"
    CURRENT = "current"


class OldBooleyLayoutError(BooleyLayoutError):
    """A Booley Directory still holds Booley state at an earlier version's paths.

    *remaining* lists those paths in map order; *moved* the top folders the move
    already created for them, empty for an old layout and not for a half-moved one;
    *collisions* the old Common or Config paths whose new path is already present;
    *linked_worktree_rebase* is ``True`` when a linked worktree is on a pre-move
    branch and must rebase onto the migrated ``main`` instead of moving config locally.
    """

    def __init__(
        self,
        booley_dir: Path,
        remaining: tuple[str, ...],
        moved: tuple[str, ...],
        collisions: tuple[str, ...] = (),
        *,
        linked_worktree_rebase: bool = False,
    ) -> None:
        self.booley_dir = booley_dir
        self.remaining = remaining
        self.moved = moved
        self.collisions = collisions
        self.linked_worktree_rebase = linked_worktree_rebase
        if linked_worktree_rebase:
            super().__init__(
                f"{booley_dir} is in a linked worktree on a pre-move branch: Booley Config "
                f"remains at {len(remaining)} path(s) an earlier Booley used "
                f"({', '.join(remaining)}); rebase this branch onto the migrated `main` "
                "instead of moving Booley Config here (moving it locally creates "
                "rename/rename conflicts on merge). Run `booley host doctor` on the host, "
                "or `booley doctor` in the Sandbox, for the steps"
            )
            return
        state = "has a half-moved" if moved else "has the old"
        super().__init__(
            f"{booley_dir} {state} Booley Directory layout: Booley state remains at "
            f"{len(remaining)} path(s) an earlier Booley used ({', '.join(remaining)}); "
            "every command on this Project except Doctor refuses until they are moved or "
            "deleted. Run `booley host doctor` on the host, or `booley doctor` in the Sandbox, "
            "for the steps"
        )


def _present(path: Path) -> bool:
    return path.exists() or path.is_symlink()


_PROJECT_CONFIG_MARKERS: tuple[BooleyDirPath, ...] = (
    BOOLEY_TOML,
    PIPELINE_TOML,
    *(
        BooleyDirPath(old, row.booley_class)
        for old, row in MOVED_BOOLEY_DIR_PATHS.items()
        if row in (BOOLEY_TOML, PIPELINE_TOML)
    ),
)


def is_non_project_home_entry(candidate: Path) -> bool:
    """Whether *candidate* is a user-home ``~/.booley`` state directory without Project config."""
    lexical = Path(os.path.normpath(candidate.absolute()))
    return lexical == Path.home() / BOOLEY_DIR_NAME and not any(
        entry.under(candidate).is_file() for entry in _PROJECT_CONFIG_MARKERS
    )


def _present_inside(booley_dir: Path, old: str) -> bool:
    """Whether *old* is present in *booley_dir* without passing through a link.

    A folder linked elsewhere is not the Booley Directory's to report: a step to
    delete through it could reach files Booley does not own.
    """
    *folders, leaf = Path(old).parts
    path = booley_dir
    for folder in folders:
        path /= folder
        if path.is_symlink() or not path.is_dir():
            return False
    return _present(path / leaf)


def _top_folder(old: str) -> str:
    """The folder of the current layout that holds what *old* held."""
    return MOVED_BOOLEY_DIR_PATHS[old].pattern.split("/", 1)[0]


def _owning_checkout(booley_dir: Path) -> Path | None:
    """The checkout whose own ``.booley`` *booley_dir* is, else ``None``."""
    checkout = booley_dir.parent
    return (
        checkout if booley_dir.name == BOOLEY_DIR_NAME and (checkout / ".git").exists() else None
    )


def _linked_worktree_main(booley_dir: Path) -> Path | None:
    """The main checkout root when *booley_dir* is a linked worktree's own ``.booley``."""
    checkout = _owning_checkout(booley_dir)
    if checkout is None:
        return None
    try:
        main = main_checkout_root(checkout)
    except BooleyLayoutError:
        return None
    if main is None or main.resolve() == checkout.resolve():
        return None
    return main


def _common_state_routes_to_main(booley_dir: Path) -> bool:
    """Whether Common Booley State of *booley_dir* resolves in another Main Booley Directory.

    The routing rule resolution uses: *booley_dir* is its checkout's own ``.booley``,
    that checkout's main checkout is another directory, and that main's ``.booley``
    is a real directory. A separate Git directory, a submodule or an unreadable
    pointer keeps Common state in *booley_dir* itself.
    """
    main = _linked_worktree_main(booley_dir)
    if main is None:
        return False
    main_dir = main / BOOLEY_DIR_NAME
    return main_dir.is_dir() and not main_dir.is_symlink()


def old_layout_error(booley_dir: Path) -> OldBooleyLayoutError | None:
    """The refusal for a Booley Directory still holding old Booley state paths, else ``None``.

    Only a real directory with a Project's state is classified: a link keeps its
    own refusal, and a user-home ``~/.booley`` without Project config is not one.
    Old Common paths count only where Common state resolves: a linked worktree's
    own Booley Directory, whose Common state lives in the Main one, is checked for
    old Build and Config paths only.
    """
    if not booley_dir.is_dir() or booley_dir.is_symlink() or is_non_project_home_entry(booley_dir):
        return None
    skip_common = _common_state_routes_to_main(booley_dir)
    remaining = tuple(
        old
        for old, row in MOVED_BOOLEY_DIR_PATHS.items()
        if not (skip_common and row.part is BooleyDirPart.COMMON)
        and _present_inside(booley_dir, old)
    )
    if not remaining:
        return None
    folders = dict.fromkeys(_top_folder(old) for old in remaining)
    moved = tuple(folder for folder in folders if _present(booley_dir / folder))
    collisions = tuple(
        old
        for old in remaining
        if MOVED_BOOLEY_DIR_PATHS[old].booley_class is not BooleyDirClass.SOURCE_TIED
        and _present(MOVED_BOOLEY_DIR_PATHS[old].under(booley_dir))
    )
    has_old_config = any(
        MOVED_BOOLEY_DIR_PATHS[old].booley_class is BooleyDirClass.VERSIONED for old in remaining
    )
    has_new_config = any(
        entry.under(booley_dir).is_file() for entry in (BOOLEY_TOML, PIPELINE_TOML)
    )
    linked_worktree_rebase = (
        _linked_worktree_main(booley_dir) is not None and has_old_config and not has_new_config
    )
    return OldBooleyLayoutError(
        booley_dir, remaining, moved, collisions, linked_worktree_rebase=linked_worktree_rebase
    )


def _require_moved_layout(booley_dir: Path) -> None:
    """Refuse a Booley Directory that still holds Build Booley State at old paths."""
    if (error := old_layout_error(booley_dir)) is not None:
        raise error


def _safe_directory(path: Path) -> None:
    if _present(path) and (path.is_symlink() or not path.is_dir()):
        raise BooleyLayoutError(f"unsafe Booley Directory (expected a real directory): {path}")


def project_dir_refusal_message(toml_path: Path) -> str:
    """Return the canonical refusal for a ``booley.toml`` setting ``[project].dir``."""
    return (
        f"[project].dir in {toml_path} is removed; "
        f"move the Booley Directory to {BOOLEY_DIR_NAME} at the Project Root and delete the key"
    )


def reject_project_dir_key(toml_path: Path) -> None:
    """Refuse a ``booley.toml`` that sets the removed ``[project].dir`` key."""
    try:
        if not toml_path.is_file():
            return
        with toml_path.open("rb") as f:
            data = tomllib.load(f)
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        return
    project = as_dict(data.get("project"))
    if project is not None and "dir" in project:
        raise BooleyLayoutError(project_dir_refusal_message(toml_path))


def reject_project_dir_config(root: Path) -> None:
    """Refuse ``[project].dir`` in a Project Root or its Booley Directory."""
    reject_project_dir_key(root / "booley.toml")
    reject_project_dir_key(BOOLEY_TOML.under(root / BOOLEY_DIR_NAME))


def classify_layout(root: Path) -> Layout:
    """Classify a checkout; unsafe and unsupported layouts always refuse.

    Old Build Booley State paths refuse first, before any TOML is read.
    """
    current = root / BOOLEY_DIR_NAME
    _require_moved_layout(current)
    reject_project_dir_config(root)
    if current.is_symlink():
        raise SymlinkedBooleyDirError(current)
    _safe_directory(current)
    if current.is_dir():
        if is_booley_source_checkout(current):
            raise BooleyLayoutError(f"unsupported Booley source checkout at {current}")
        return Layout.CURRENT
    return Layout.ABSENT


def require_current_layout(root: Path) -> None:
    """Refuse unsupported local layouts before ancestor or config fallbacks."""
    classify_layout(root)


def validate_selection(path: Path) -> None:
    """Validate an explicit selection without adopting an unsupported layout.

    Old Build Booley State paths refuse first, before any TOML is read.
    """
    if path.name == BOOLEY_DIR_NAME:
        require_current_layout(path.parent)
    else:
        # Resolved: a selection may be a link to a Project's Booley Directory.
        _require_moved_layout(path.resolve())
    reject_project_dir_key(BOOLEY_TOML.under(path))


def git_common_directory(root: Path) -> Path | None:
    """Read the stable Git administration path, including temporarily broken links."""
    marker = root / ".git"
    if marker.is_file():
        raw = marker.read_text(encoding="utf-8").strip()
        if not raw.startswith("gitdir: "):
            raise BooleyLayoutError(f"invalid Git worktree marker: {marker}")
        admin = Path(raw.removeprefix("gitdir: "))
        marker = admin if admin.is_absolute() else root / admin
        common = marker / "commondir"
        if common.is_file():
            marker = (marker / common.read_text(encoding="utf-8").strip()).resolve()
        return marker.resolve()
    return marker.resolve() if marker.is_dir() else None


def main_checkout_root(checkout: Path) -> Path | None:
    """Return the main checkout of *checkout*'s repository, or ``None`` if unreadable.

    A bare repository, submodule or separate git dir has no ``.git`` directory
    to take the main checkout from. A malformed marker raises ``BooleyLayoutError``.
    """
    try:
        common = git_common_directory(checkout)
    except OSError:
        return None
    if common is not None and not common.is_dir():
        logger.warning("Git pointer %s names a missing repository", checkout / ".git")
        return None
    if common is None or common.name != ".git":
        return None
    return common.parent


def layout_metadata_location(root: Path) -> tuple[Path, Path | None]:
    """Return the coordination directory and its private-store anchor outside Git."""
    common = git_common_directory(root)
    if common is not None:
        return common / "booley", None
    base = config_dir()
    key = hashlib.sha256(str(root.resolve()).encode()).hexdigest()
    # Stable per-root coordination path outside Git (used by worktree locking).
    return base / "directory-migrations" / key, base.parent


def layout_metadata(root: Path) -> Path:
    """Stable Project coordination state outside the Booley Directory and non-Git RTL trees."""
    return layout_metadata_location(root)[0]
