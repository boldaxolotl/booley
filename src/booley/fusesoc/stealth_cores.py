"""Stealth core root and configuration helpers."""

from __future__ import annotations

import tomllib
from pathlib import Path
from typing import Any

from booley.core.booley_dir import BOOLEY_DIR_NAME


def stealth_cores_enabled(project_root: Path | str) -> bool:
    """Whether explicit Stealth roots the authored cores' filesets at the Project Root.

    Like every Stealth consumer, this requires ``[stealth] enabled = true``;
    a missing key means off.
    """
    stealth = _stealth_config(project_root)
    return stealth.get("enabled") is True


def native_cores_ignored(project_root: Path | str) -> bool:
    """Whether stealth resolution excludes repository-native ``.core`` files."""
    stealth = _stealth_config(project_root)
    return stealth.get("enabled") is True and stealth.get("ignore_native_cores") is True


def _stealth_config(project_root: Path | str) -> dict[str, Any]:
    config = Path(project_root) / BOOLEY_DIR_NAME / "booley.toml"
    try:
        with config.open("rb") as stream:
            stealth = tomllib.load(stream).get("stealth")
    except (OSError, tomllib.TOMLDecodeError):
        return {}
    return dict(stealth) if isinstance(stealth, dict) else {}


STATE_CORES_SUBDIR = "cores"
"""Stealth authored-cores subdirectory of the Booley Directory (ADR 0036)."""


def stealth_core_root(project_root: Path | str) -> Path:
    """Return the stealth authored-cores root, ``<Booley Directory>/cores`` (ADR 0036).

    The Booley Directory is the checkout's own (``.booley``).
    Purely structural -- no ``BOOLEY_DIR`` or process cache -- so discovery stays a
    deterministic function of the tree it is handed.
    """
    return Path(project_root) / BOOLEY_DIR_NAME / STATE_CORES_SUBDIR


def stealth_core_relative(project_root: Path | str, path: Path) -> str | None:
    """Return *path* below the stealth core root as POSIX text, or ``None``.

    Both the lexical and resolved spellings of ``<root>/.booley/cores`` are
    accepted so an aliased Project Root or a linked ``cores`` directory beneath
    a real ``.booley`` matches callers that hold a resolved path (the Target
    catalog, the core-library plan). *path* itself is never resolved: a
    ``.core`` link inside the root that points elsewhere stays outside it.
    """
    core_root = stealth_core_root(project_root)
    for base in (core_root, core_root.resolve()):
        try:
            return path.relative_to(base).as_posix()
        except ValueError:
            continue
    return None


def lexical_stealth_path(project_root: Path | str, path: Path) -> Path:
    """Re-spell a stealth core path as ``<stealth core root>/<rel>``.

    Paths outside the stealth core root are returned unchanged.
    """
    relative = stealth_core_relative(project_root, path)
    if relative is None:
        return path
    return stealth_core_root(project_root) / relative
