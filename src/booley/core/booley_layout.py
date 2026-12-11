"""Read-only layout and refusal boundary for the Booley Directory."""

from __future__ import annotations

import hashlib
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
)
from booley.core.boundary import as_dict
from booley.core.checkout_role import is_booley_source_checkout
from booley.core.user_paths import config_dir

BOOLEY_DIR_NAME = ".booley"
# Doctor's scratch root inside the Booley Directory; deep checks write Flow reports below it.
DOCTOR_TMP_DIR = DOCTOR_TMP.under(Path())
# Doctor's per-check report folders: ``checks/<key>/<run>/flow-reports``, one per Doctor run.
DOCTOR_CHECKS_DIR = DOCTOR_TMP_DIR / "checks"
# The shared report root Doctor versions before #7247 wrote, at its old location
# (before ``build/``, ADR 0111): Doctor still deletes what they left there.
RETIRED_DOCTOR_REPORTS_DIR = Path("tmp", "doctor", "flow-reports")
# Job logs inside the Booley Directory: one subdirectory per MCP session, whose Flow
# reports live at ``<session>/.runtime/flow-reports``, plus ``standalone/`` for
# Standalone Job logs.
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


# The top folders the move creates: the first segment of every new row.
_MOVED_TO_FOLDERS = tuple(
    dict.fromkeys(new.pattern.split("/", 1)[0] for new in MOVED_BOOLEY_DIR_PATHS.values())
)


class OldBooleyLayoutError(BooleyLayoutError):
    """A Booley Directory still holds Build Booley State at an earlier version's paths.

    *remaining* lists those paths in map order; *moved* the top folders the move
    already created, empty for an old layout and not for a half-moved one.
    """

    def __init__(
        self, booley_dir: Path, remaining: tuple[str, ...], moved: tuple[str, ...]
    ) -> None:
        self.booley_dir = booley_dir
        self.remaining = remaining
        self.moved = moved
        state = "has a half-moved" if moved else "has the old"
        super().__init__(
            f"{booley_dir} {state} Booley Directory layout: Build Booley State remains at "
            f"{len(remaining)} path(s) an earlier Booley used ({', '.join(remaining)}); "
            "every command on this Project except Doctor refuses until they are deleted. Run "
            "`booley host doctor` on the host, or `booley doctor` in the Sandbox, for the steps"
        )


def _present(path: Path) -> bool:
    return path.exists() or path.is_symlink()


def is_non_project_home_entry(candidate: Path) -> bool:
    """Whether *candidate* is a user-home ``~/.booley`` state directory without Project config."""
    lexical = Path(os.path.normpath(candidate.absolute()))
    return lexical == Path.home() / BOOLEY_DIR_NAME and not any(
        entry.under(candidate).is_file() for entry in (BOOLEY_TOML, PIPELINE_TOML)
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


def old_layout_error(booley_dir: Path) -> OldBooleyLayoutError | None:
    """The refusal for a Booley Directory still holding old Build paths, else ``None``.

    Only a real directory with a Project's state is classified: a link keeps its
    own refusal, and a user-home ``~/.booley`` without Project config is not one.
    """
    if not booley_dir.is_dir() or booley_dir.is_symlink() or is_non_project_home_entry(booley_dir):
        return None
    remaining = tuple(old for old in MOVED_BOOLEY_DIR_PATHS if _present_inside(booley_dir, old))
    if not remaining:
        return None
    moved = tuple(folder for folder in _MOVED_TO_FOLDERS if _present(booley_dir / folder))
    return OldBooleyLayoutError(booley_dir, remaining, moved)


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
