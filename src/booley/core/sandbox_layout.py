"""Container-side paths fixed by Session Issuance.

Leaf module that imports only the stdlib-only Booley Directory table, so
policy code (for example the Simulation Flow's compiler cache) can name
Sandbox locations without importing the devcontainer renderer.
"""

from __future__ import annotations

from pathlib import Path, PurePosixPath

from booley.core.booley_dir_parts import T3_WORKTREES

WORK_DIR = "/work"
# Workspace-relative basename of the Booley Directory; the mask_paths validator refuses
# masking it whole.
BOOLEY_DIR_BASENAME = ".booley"
# The one in-Sandbox spelling of the Booley Directory (ADR 0073): ``.booley`` mounts
# here, and BOOLEY_DIR (containerEnv) points at it so in-container tooling — including
# the Ticket-Mode Runner and its developer agent (ADR 0028) — resolves project config
# from one place.
PROJECT_DATA_MOUNT_PATH = "/work/.booley"
# T3 Code's worktrees live in the Booley Directory; the issued policy locks it here.
T3_WORKTREES_DIR = T3_WORKTREES.under(PurePosixPath(PROJECT_DATA_MOUNT_PATH)).as_posix()

# The web Dashboard's loopback port in the Sandbox. The preview URL of T3 Code's locked
# button (``data/docker/t3code-policy.json``) names it.
DASHBOARD_PORT = 8090

# T3 Code's managed policy; Session Issuance mounts the Sandbox's own copy over it.
T3_POLICY_TARGET = "/etc/t3code/policy.json"
# Where the Project's T3 state volume is mounted: T3 Code's default base directory.
T3_BASE_DIR = "/home/agent/.t3"
# containerEnv key of an issued Sandbox: the Project's own spelling of that directory.
T3_BASE_DIR_ENV = "BOOLEY_T3_BASE_DIR"
# The Sandbox Image's headless Chrome, and the one-line version records the image build
# writes: that browser's, and the one T3 Code's preview panel looks for.
HEADLESS_CHROME_DIR = "/opt/chrome-headless-shell"
CHROME_VERSION_RECORD = f"{HEADLESS_CHROME_DIR}/VERSION"
T3_BROWSER_VERSION_RECORD = "/opt/t3code/preview-browser-version"


def devcontainer_path(folder: Path) -> Path:
    """Return the ``.devcontainer/devcontainer.json`` path under *folder*."""
    return folder / ".devcontainer" / "devcontainer.json"


def t3_project_base_dir(project_id: str) -> str:
    """The base directory T3 Code runs on for *project_id*: a link to ``T3_BASE_DIR``.

    T3 Code names its session cookie after a hash of this spelling and its port, and a
    browser does not scope cookies by port, so each Project needs its own spelling.
    """
    return f"{T3_BASE_DIR}-{project_id}"


def mask_paths_error(value: object) -> str | None:
    """Validation error for a ``[sandbox].mask_paths`` value, or ``None``.

    Only workspace-relative POSIX subpaths are accepted: an absolute path or ``..``
    segment would turn a privacy knob into a container-layout editor. Masking
    ``.booley`` itself is rejected because the session reads its config and worktrees
    through that mount — mask subtrees of it instead.
    """
    if value is None:
        return None
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        return "[sandbox].mask_paths must be a list of strings"
    bad: list[str] = []
    whole_booley_dir: list[str] = []
    for v in value:
        # PurePosixPath normalizes "." and duplicate/trailing slashes ("." -> ()).
        parts = PurePosixPath(v).parts
        if (
            not parts
            or PurePosixPath(v).is_absolute()
            or "\\" in v  # POSIX-only; a Windows path is a mistake
            or ".." in parts
        ):
            bad.append(v)
        elif parts == (BOOLEY_DIR_BASENAME,):
            whole_booley_dir.append(v)
    if bad:
        return (
            "[sandbox].mask_paths entries must be workspace-relative POSIX "
            "paths with no '..' segments: " + ", ".join(repr(v) for v in bad)
        )
    if whole_booley_dir:
        return (
            f"[sandbox].mask_paths must not mask {BOOLEY_DIR_BASENAME!r} "
            "itself — the session reads its config through that mount; mask "
            f"subtrees (e.g. {BOOLEY_DIR_BASENAME}/private) instead"
        )
    return None
