"""Shared link, NTFS junction, and Windows reparse-point predicate."""

from __future__ import annotations

import os
import stat
from pathlib import Path
from typing import cast

_FILE_ATTRIBUTE_REPARSE_POINT = int(getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))
# Microsoft winnt.h IsReparseTagNameSurrogate(tag): bit 29 marks symlinks (0xA000000C),
# NTFS directory junctions / mount points (0xA0000003), and other name-surrogate aliases,
# while allowing non-alias reparse points such as OneDrive cloud placeholders (0x9000001A).
_REPARSE_TAG_NAME_SURROGATE = 0x20000000


def _stat_without_following(target: Path | os.DirEntry[str] | os.stat_result) -> os.stat_result:
    if isinstance(target, Path):
        return target.lstat()
    if isinstance(target, os.DirEntry):
        return target.stat(follow_symlinks=False)
    stat_fn = getattr(target, "stat", None)
    if callable(stat_fn):
        return cast(os.stat_result, stat_fn(follow_symlinks=False))
    return target


def _stat_is_link_or_junction(info: os.stat_result, *, any_reparse_point: bool) -> bool:
    if stat.S_ISLNK(int(getattr(info, "st_mode", 0) or 0)):
        return True
    is_reparse = bool(
        int(getattr(info, "st_file_attributes", 0) or 0) & _FILE_ATTRIBUTE_REPARSE_POINT
    )
    tag = int(getattr(info, "st_reparse_tag", 0) or 0)
    if any_reparse_point:
        return is_reparse or bool(tag)
    if tag != 0:
        return bool(tag & _REPARSE_TAG_NAME_SURROGATE)
    return is_reparse


def is_link_or_junction(
    target: Path | os.DirEntry[str] | os.stat_result,
    *,
    fail_closed: bool = True,
    any_reparse_point: bool = False,
) -> bool:
    """Return whether *target* is a symlink, NTFS junction, or name-surrogate reparse point.

    When *any_reparse_point* is ``True``, any Windows reparse point (regardless of tag)
    also returns ``True``, preserving strict all-reparse refusal at security boundaries.
    """
    try:
        info = _stat_without_following(target)
    except FileNotFoundError:
        return False
    except OSError:
        return fail_closed
    return _stat_is_link_or_junction(info, any_reparse_point=any_reparse_point)
