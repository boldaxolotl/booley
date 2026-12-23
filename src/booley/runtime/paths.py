"""Resolve paths to package data, Booley Directory, and runtime dirs.

After packaging, reference docs, Docker configs, skills, and runtime assets
live inside the installed package under data/. This module provides
stable accessors that work in both editable and installed modes.
"""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

from booley.core.resources import package_data_dir


def refs_dir() -> Path:
    """Return path to reference docs (style guides, review guides, etc.)."""
    return package_data_dir() / "refs"


def user_docs_dir() -> Path:
    """Return the directory of packaged user-doc copies (``/booley-docs`` in the Sandbox)."""
    return package_data_dir() / "docs"


def troubleshooting_path() -> Path:
    """Return the packaged troubleshooting guide."""
    return user_docs_dir() / "TROUBLESHOOTING.md"


def changelog_path() -> Path:
    """Return the packaged public changelog, copied in by the build step."""
    return refs_dir() / "CHANGELOG.md"


def faq_path() -> Path:
    """Return the packaged troubleshooting guide (compatibility alias)."""
    return troubleshooting_path()


def docker_data_dir() -> Path:
    """Return path to Docker config files (Dockerfiles, PDK)."""
    return package_data_dir() / "docker"


def skills_dir() -> Path:
    """Return path to skill definitions shipped with the package."""
    return package_data_dir() / "skills"


def bwave_binary() -> Path:
    """Return the legacy package-data path for a native bwave binary.

    Release wheels do not contain this platform-specific executable. The
    sandbox image may inject it at this path for compatibility, while normal
    runtime resolution prefers ``BOOLEY_BWAVE_BIN``.
    """
    name = "bwave.exe" if sys.platform == "win32" else "bwave"
    binary = package_data_dir() / "bin" / name
    if sys.platform != "win32" and binary.exists() and not os.access(binary, os.X_OK):
        binary.chmod(0o755)
    return binary


def _native_bwave_candidates() -> list[Path]:
    """Return native bwave locations, in preference order."""
    exe = "bwave.exe" if sys.platform == "win32" else "bwave"
    candidates: list[Path] = []

    override = os.environ.get("BOOLEY_BWAVE_BIN")
    if override:
        candidates.append(Path(override))

    # Compatibility path for sandbox images that inject the binary into package
    # data after installing the platform-neutral wheel. Deliberately off PATH.
    candidates.append(bwave_binary())

    # Editable/dev checkout: whatever `cargo build` last produced.
    repo_root = Path(__file__).resolve().parents[3]
    bwave_target = repo_root / "crates" / "bwave" / "target"
    candidates += [bwave_target / "release" / exe, bwave_target / "debug" / exe]

    # Sandbox images built before the binary moved into package data installed
    # it here. Kept so a stale image still resolves the binary rather than
    # falling through to a cargo build that its offline network can't do.
    candidates += [Path.home() / ".cargo" / "bin" / exe, Path("/home/agent/.cargo/bin") / exe]
    return candidates


def native_bwave_binary() -> Path | None:
    """Resolve the native (Rust) bwave binary, or None when it isn't installed.

    PATH is the last resort: inside the Sandbox image the ``bwave`` on PATH is the
    native binary, and the wheel installs none on a host.
    """
    for candidate in _native_bwave_candidates():
        if candidate.exists():
            return candidate
    on_path = shutil.which("bwave")
    return Path(on_path) if on_path else None


def cheatsheet_path() -> Path:
    """Return path to the quick-reference cheatsheet."""
    return package_data_dir() / "cheatsheet.md"
