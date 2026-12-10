"""Fixed compiler-cache location that Session Issuance and the Sandbox renderer stamp."""

from __future__ import annotations

from booley.core.sandbox_layout import PROJECT_DATA_MOUNT_PATH

COMPILER_CACHE_ROOT_ENV = "BOOLEY_COMPILER_CACHE_ROOT"
# Cache directory below the Booley Directory mount.
COMPILER_CACHE_RELATIVE = ".runtime/compiler-cache/ccache"
# The only root Session Issuance hands to a Sandbox.
ISSUED_COMPILER_CACHE_ROOT = f"{PROJECT_DATA_MOUNT_PATH}/{COMPILER_CACHE_RELATIVE}"
