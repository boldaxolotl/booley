"""Fixed compiler-cache location that Session Issuance and the Sandbox renderer stamp."""

from __future__ import annotations

from pathlib import PurePosixPath

from booley.core import booley_dir_parts
from booley.core.sandbox_layout import PROJECT_DATA_MOUNT_PATH

COMPILER_CACHE_ROOT_ENV = "BOOLEY_COMPILER_CACHE_ROOT"
# Cache directory below the Booley Directory mount.
COMPILER_CACHE_RELATIVE = (
    booley_dir_parts.COMPILER_CACHE.under(PurePosixPath()).joinpath("ccache").as_posix()
)
# The only root Session Issuance hands to a Sandbox.
ISSUED_COMPILER_CACHE_ROOT = (
    booley_dir_parts.COMPILER_CACHE.under(PurePosixPath(PROJECT_DATA_MOUNT_PATH))
    .joinpath("ccache")
    .as_posix()
)
