"""Whether a path is positively absent."""

from __future__ import annotations

from pathlib import Path


def path_is_gone(path: Path) -> bool:
    """Whether *path* is positively absent; an unreadable path is not proof it is gone."""
    try:
        path.stat()
    except (FileNotFoundError, NotADirectoryError):
        return True
    except OSError:
        return False  # EACCES, ESTALE, an unmounted drive: it may still exist
    return False
