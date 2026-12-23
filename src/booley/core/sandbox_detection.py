"""Whether this process runs inside a Booley Sandbox: the one shared classification.

Stdlib and ``booley.core`` only, so configuration, Runtime and commands ask the
same question.
"""

from __future__ import annotations

import os
import re
from pathlib import Path, PurePosixPath

from booley.core.sandbox_layout import PROJECT_DATA_MOUNT_PATH

_CONTAINER_MARKER_FILES = (Path("/.dockerenv"), Path("/run/.containerenv"))


def container_marker_file() -> bool:
    """Return whether the container runtime left its marker file in this filesystem."""
    return any(marker.exists() for marker in _CONTAINER_MARKER_FILES)


def inside_session_runtime() -> bool:
    """Return whether this process runs inside a Booley Sandbox.

    ``BOOLEY_CONTAINER=1`` declares a Sandbox. ``BOOLEY_CONTAINER=0`` declares a
    container that is itself a Booley host; only issued-Sandbox mount points
    outrank it. Any other value falls back to the container marker files.
    """
    declared = os.environ.get("BOOLEY_CONTAINER")
    if declared == "1":
        return True
    if declared == "0":
        return issued_mount_points(unreadable=False)
    return container_marker_file()


def sandbox_doctor(options: str = "") -> str:
    """Name `booley doctor` as reached from this side of the Sandbox boundary (ADR 0107)."""
    command = f"booley doctor{options}"
    if inside_session_runtime():
        return f"`{command}`"
    return (
        f"`{command}` in a Booley UI thread's terminal "
        f"(from a host shell: `booley session enter -- {command}`)"
    )


_MOUNTINFO = Path("/proc/self/mountinfo")
#: Mount points only Session Issuance creates; a process cannot unmount them unprivileged.
_ISSUED_MOUNT_TARGETS = (PROJECT_DATA_MOUNT_PATH,)
_OCTAL_ESCAPE = re.compile(r"\\([0-7]{3})")


def _mount_point(field: str) -> PurePosixPath:
    """Decode a mountinfo mount point field.

    The kernel writes space, tab, newline and backslash in it as three-digit octal
    escapes (``\\040``, ``\\011``, ``\\012``, ``\\134``).
    """
    return PurePosixPath(_OCTAL_ESCAPE.sub(lambda match: chr(int(match[1], 8)), field))


def issued_mount_points(*, unreadable: bool) -> bool:
    """Return whether any mount point is, or lies under, an issued-Sandbox target.

    *unreadable* is the verdict for an unreadable mountinfo. Inside a Sandbox it
    is ``True``: the only consequence of a false "issued" verdict is a refusal.
    Under ``BOOLEY_CONTAINER=0`` it is ``False``: no table is no evidence.
    """
    try:
        lines = _MOUNTINFO.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return unreadable
    for line in lines:
        fields = line.split()
        if len(fields) < 5:
            continue
        mount_point = _mount_point(fields[4])
        if any(mount_point.is_relative_to(target) for target in _ISSUED_MOUNT_TARGETS):
            return True
    return False


def mount_filesystem_type(path: Path) -> str | None:
    """Return the filesystem type of the mount that holds *path*.

    The deepest mount point containing the real path wins; at one mount point the
    last line wins, as the later mount covers the earlier. ``None`` when mountinfo
    is unreadable or no mount holds *path*.
    """
    try:
        lines = _MOUNTINFO.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    target = PurePosixPath(os.path.realpath(path))
    best: tuple[int, str] | None = None
    for line in lines:
        # The optional fields end at " - "; the filesystem type comes right after it.
        head, _, tail = line.partition(" - ")
        fields, rest = head.split(), tail.split()
        if len(fields) < 5 or not rest:
            continue
        mount_point = _mount_point(fields[4])
        depth = len(mount_point.parts)
        if target.is_relative_to(mount_point) and (best is None or depth >= best[0]):
            best = (depth, rest[0])
    return None if best is None else best[1]


#: Bind-mount filesystems of VM-backed hosts (Docker Desktop, Podman machine, WSL)
#: that remap ownership and can surface Windows host sharing collisions as bare EACCES.
_REMAPPING_FILESYSTEMS = frozenset(
    {"9p", "drvfs", "fakeowner", "fuse.grpcfuse", "fuse.osxfs", "grpcfuse", "osxfs", "virtiofs"}
)


def remaps_ownership(path: Path) -> bool | None:
    """Return whether the mount holding *path* remaps host ownership.

    ``None`` when the mount table is unreadable or names no mount for *path*.
    """
    filesystem = mount_filesystem_type(path)
    return None if filesystem is None else filesystem in _REMAPPING_FILESYSTEMS
