"""Read-only layout and refusal boundary for the Booley Directory."""

from __future__ import annotations

import functools
import hashlib
import logging
import os
import re
import stat
import unicodedata
from collections.abc import Mapping, Sequence
from enum import StrEnum
from pathlib import Path, PurePosixPath
from types import MappingProxyType

from booley.core.booley_dir_parts import (
    BOOLEY_TOML,
    CONFIG_FOLDER,
    DOCTOR_TMP,
    JOB_LOGS,
    MOVED_BOOLEY_DIR_PATHS,
    PIPELINE_TOML,
    BooleyDirClass,
    BooleyDirPart,
    BooleyDirPath,
    is_booley_reserved_path,
)
from booley.core.booley_toml import BooleyTomlError, read_booley_toml
from booley.core.boundary import as_dict, as_str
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
    branch and must rebase onto the migrated ``main`` instead of moving config locally;
    *ambiguous_waiver_dirs* lists ``config``-prefixed ``[coverage.waivers].directory``
    values whose directory exists under ``config/`` but not ``config/config/``.
    """

    def __init__(
        self,
        booley_dir: Path,
        remaining: tuple[str, ...],
        moved: tuple[str, ...],
        collisions: tuple[str, ...] = (),
        *,
        linked_worktree_rebase: bool = False,
        extra_paths: Mapping[str, BooleyDirPath] = MappingProxyType({}),
        ambiguous_waiver_dirs: tuple[str, ...] = (),
    ) -> None:
        self.booley_dir = booley_dir
        self.remaining = remaining
        self.moved = moved
        self.collisions = collisions
        self.linked_worktree_rebase = linked_worktree_rebase
        self._destinations: Mapping[str, BooleyDirPath] = MappingProxyType(
            {**MOVED_BOOLEY_DIR_PATHS, **extra_paths}
        )
        self.ambiguous_waiver_dirs = ambiguous_waiver_dirs
        super().__init__(self._build_message())

    def destination(self, old: str) -> BooleyDirPath:
        """Return the current-layout destination for an old path *old*."""
        return self._destinations[old]

    def _build_message(self) -> str:
        if self.linked_worktree_rebase:
            return (
                f"{self.booley_dir} is in a linked worktree on a pre-move branch: Booley Config "
                f"remains at {len(self.remaining)} path(s) an earlier Booley used "
                f"({', '.join(self.remaining)}); rebase this branch onto the migrated `main` "
                "instead of moving Booley Config here (moving it locally creates "
                "rename/rename conflicts on merge). Run `booley host doctor` on the host, "
                "or `booley doctor` in the Sandbox, for the steps"
            )
        state = "has a half-moved" if self.moved else "has the old"
        clauses: list[str] = []
        if self.remaining:
            clauses.append(
                f"Booley state remains at {len(self.remaining)} path(s) an earlier Booley used "
                f"({', '.join(self.remaining)})"
            )
        if self.ambiguous_waiver_dirs:
            clauses.append(
                "ambiguous [coverage.waivers] directory configuration(s) "
                f"({', '.join(self.ambiguous_waiver_dirs)})"
            )
        return (
            f"{self.booley_dir} {state} Booley Directory layout: {'; '.join(clauses)}; "
            "every command on this Project except Doctor refuses until they are moved or "
            "updated. Run `booley host doctor` on the host, or `booley doctor` in the Sandbox, "
            "for the steps"
        )


def _present(path: Path) -> bool:
    return path.exists() or path.is_symlink()


_LEGACY_PROJECT_CONFIG_MARKERS: tuple[BooleyDirPath, ...] = tuple(
    BooleyDirPath(old, row.booley_class)
    for old, row in MOVED_BOOLEY_DIR_PATHS.items()
    if row in (BOOLEY_TOML, PIPELINE_TOML)
)
_PROJECT_CONFIG_MARKERS: tuple[BooleyDirPath, ...] = (
    BOOLEY_TOML,
    PIPELINE_TOML,
    *_LEGACY_PROJECT_CONFIG_MARKERS,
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


_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")


def _is_safe_relative_posix(value: object) -> bool:
    """Return whether *value* is one normalized relative POSIX path."""
    text = as_str(value)
    if not text or "\\" in text or "\x00" in text:
        return False
    if unicodedata.normalize("NFC", text) != text:
        return False
    path = PurePosixPath(text)
    return (
        not path.is_absolute()
        and _WINDOWS_DRIVE_RE.match(text) is None
        and bool(path.parts)
        and all(part not in {"", ".", ".."} for part in path.parts)
        and path.as_posix() == text
    )


_MOVED_PATH_ENTRIES: tuple[tuple[str, str, tuple[str, ...], BooleyDirPart], ...] = tuple(
    (old, parts[0], parts[1:], row.part)
    for old, row in MOVED_BOOLEY_DIR_PATHS.items()
    for parts in (PurePosixPath(old).parts,)
)


@functools.lru_cache(maxsize=256)
def _cached_waiver_dir_from_toml(
    path_str: str, _mtime_ns: int, _ctime_ns: int, _size: int, _ino: int
) -> str | None:
    try:
        data = read_booley_toml(Path(path_str)) or {}
    except BooleyTomlError:
        return None
    coverage = as_dict(data.get("coverage"))
    waivers = as_dict(coverage.get("waivers")) if coverage is not None else None
    if waivers is None or set(waivers) != {"anchor", "directory"}:
        return None
    if waivers.get("anchor") != "project_data_repository":
        return None
    directory = as_str(waivers.get("directory"))
    return directory if directory is not None and _is_safe_relative_posix(directory) else None


def _configured_project_data_waiver_dirs(
    booley_dir: Path, top_entries: Mapping[str, os.DirEntry[str]] | None = None
) -> tuple[str, ...]:
    groups: list[tuple[Path, ...]] = []
    if top_entries is None:
        if not CONFIG_FOLDER.under(booley_dir).is_symlink():
            groups.append((BOOLEY_TOML.under(booley_dir), PIPELINE_TOML.under(booley_dir)))
        groups.append(tuple(entry.under(booley_dir) for entry in _LEGACY_PROJECT_CONFIG_MARKERS))
    else:
        config_entry = top_entries.get("config")
        if config_entry is not None and not config_entry.is_symlink():
            groups.append((BOOLEY_TOML.under(booley_dir), PIPELINE_TOML.under(booley_dir)))
        legacy = tuple(
            entry.under(booley_dir)
            for entry in _LEGACY_PROJECT_CONFIG_MARKERS
            if entry.pattern in top_entries
        )
        if legacy:
            groups.append(legacy)
    found: list[str] = []
    for candidates in groups:
        chosen = next((path for path in candidates if path.is_file()), None)
        if chosen is None:
            continue
        try:
            st = chosen.stat()
            directory = _cached_waiver_dir_from_toml(
                str(chosen), st.st_mtime_ns, st.st_ctime_ns, st.st_size, st.st_ino
            )
        except OSError:
            continue
        if directory is not None and directory not in found:
            found.append(directory)
    return tuple(found)


def configured_project_data_waiver_dirs(booley_dir: Path) -> tuple[str, ...]:
    """Read configured ``project_data_repository`` waiver directories fail-soft."""
    return _configured_project_data_waiver_dirs(booley_dir)


def _dir_present_inside(booley_dir: Path, relative: str) -> bool:
    """Whether *relative* is a real directory inside *booley_dir* with non-symlink ancestors."""
    try:
        *folders, leaf = PurePosixPath(relative).parts
        path = booley_dir
        for folder in folders:
            path /= folder
            if path.is_symlink() or not path.is_dir():
                return False
        leaf_path = path / leaf
        return not leaf_path.is_symlink() and leaf_path.is_dir()
    except OSError:
        return False


def _covered_by_moved_non_config(directory: str) -> str | None:
    """Return the non-Config ``MOVED_BOOLEY_DIR_PATHS`` key covering *directory*, if any."""
    path = PurePosixPath(directory)
    for old, row in MOVED_BOOLEY_DIR_PATHS.items():
        if row.booley_class is BooleyDirClass.VERSIONED:
            continue
        if path.is_relative_to(PurePosixPath(old.rstrip("/"))):
            return old
    return None


def _collapse_overlapping_dirs(directories: Sequence[str]) -> tuple[str, ...]:
    """Drop child directories covered by an outer parent so moves stay pairwise-disjoint."""
    kept: list[str] = []
    for candidate in sorted(directories, key=lambda d: (len(PurePosixPath(d).parts), d)):
        candidate_path = PurePosixPath(candidate)
        if any(candidate_path.is_relative_to(PurePosixPath(parent)) for parent in kept):
            continue
        kept.append(candidate)
    return tuple(kept)


def _waiver_dir_findings(
    booley_dir: Path, *, top_entries: Mapping[str, os.DirEntry[str]] | None = None
) -> tuple[dict[str, BooleyDirPath], tuple[str, ...]]:
    """Classify configured waiver directories into dynamic moves and ambiguous config prefixes."""
    unmigrated: list[str] = []
    ambiguous: list[str] = []
    for directory in _configured_project_data_waiver_dirs(booley_dir, top_entries):
        if directory == "config" or directory.startswith("config/"):
            if _dir_present_inside(booley_dir, directory) and not _dir_present_inside(
                booley_dir, f"config/{directory}"
            ):
                ambiguous.append(directory)
            continue
        if not _dir_present_inside(booley_dir, directory):
            continue
        moved_non_config = _covered_by_moved_non_config(directory)
        if moved_non_config is not None:
            if directory == moved_non_config.rstrip("/"):
                if not _dir_present_inside(booley_dir, f"config/{directory}"):
                    ambiguous.append(directory)
            else:
                unmigrated.append(directory)
        elif not is_booley_reserved_path(directory):
            unmigrated.append(directory)
    moves = {
        f"{directory}/": BooleyDirPath(f"config/{directory}/", BooleyDirClass.VERSIONED)
        for directory in _collapse_overlapping_dirs(unmigrated)
    }
    return moves, tuple(ambiguous)


def _remaining_moved_paths(
    booley_dir: Path, top_entries: Mapping[str, os.DirEntry[str]] | None
) -> tuple[str, ...]:
    skip_common: bool | None = None
    found: list[str] = []
    for old, first, rest, part in _MOVED_PATH_ENTRIES:
        if top_entries is not None:
            entry = top_entries.get(first)
            if entry is None:
                continue
            if rest and (entry.is_symlink() or not entry.is_dir(follow_symlinks=False)):
                continue
        if part is BooleyDirPart.COMMON:
            if skip_common is None:
                skip_common = _common_state_routes_to_main(booley_dir)
            if skip_common:
                continue
        if (top_entries is not None and not rest) or _present_inside(booley_dir, old):
            found.append(old)
    return tuple(found)


def old_layout_error(booley_dir: Path) -> OldBooleyLayoutError | None:
    """The refusal for a Booley Directory still holding old Booley state paths, else ``None``.

    Only a real directory with a Project's state is classified: a link keeps its
    own refusal, and a user-home ``~/.booley`` without Project config is not one.
    Old Common paths count only where Common state resolves: a linked worktree's
    own Booley Directory, whose Common state lives in the Main one, is checked for
    old Build and Config paths only.
    """
    try:
        st = booley_dir.lstat()
    except OSError:
        return None
    if not stat.S_ISDIR(st.st_mode) or is_non_project_home_entry(booley_dir):
        return None
    try:
        with os.scandir(booley_dir) as it:
            top_entries: Mapping[str, os.DirEntry[str]] | None = {
                entry.name: entry for entry in it
            }
    except OSError:
        top_entries = None
    waiver_moves, ambiguous_waiver_dirs = _waiver_dir_findings(booley_dir, top_entries=top_entries)
    remaining = _remaining_moved_paths(booley_dir, top_entries) + tuple(waiver_moves)
    if not remaining and not ambiguous_waiver_dirs:
        return None
    all_paths: dict[str, BooleyDirPath] = {**MOVED_BOOLEY_DIR_PATHS, **waiver_moves}
    folders = dict.fromkeys(all_paths[old].pattern.split("/", 1)[0] for old in remaining)
    if ambiguous_waiver_dirs:
        folders.setdefault("config", None)
    moved = tuple(folder for folder in folders if _present(booley_dir / folder))
    collisions = tuple(
        old
        for old in remaining
        if all_paths[old].booley_class is not BooleyDirClass.SOURCE_TIED
        and _present(all_paths[old].under(booley_dir))
    )
    has_old_config = bool(ambiguous_waiver_dirs) or any(
        all_paths[old].booley_class is BooleyDirClass.VERSIONED for old in remaining
    )
    has_new_config = any(
        entry.under(booley_dir).is_file() for entry in (BOOLEY_TOML, PIPELINE_TOML)
    )
    linked_worktree_rebase = (
        _linked_worktree_main(booley_dir) is not None and has_old_config and not has_new_config
    )
    return OldBooleyLayoutError(
        booley_dir,
        remaining,
        moved,
        collisions,
        linked_worktree_rebase=linked_worktree_rebase,
        extra_paths=waiver_moves,
        ambiguous_waiver_dirs=ambiguous_waiver_dirs,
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
        data = read_booley_toml(toml_path) or {}
    except (OSError, BooleyTomlError):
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
