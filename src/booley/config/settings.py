"""Harness configuration — MCP capability sets and re-exports.

Submodules own their concerns; this facade re-exports for backward compat:
  - agent: AgentSettings, SandboxConfig, and validated config loading
"""

from __future__ import annotations

import logging
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from booley.core.boundary import BoundaryError, is_str_list, require_dict, require_int
from booley.core.config_paths import resolve_booley_toml

logger = logging.getLogger(__name__)

# --- Re-exports: validated agent settings (owned by agent.py) ---
from .agent import (  # noqa: F401 — re-exported as public API of configuration settings
    _DEFAULT_PROVIDER,
    SANDBOX_IMAGE,
    AgentSettings,
    BackendConfigError,
    SandboxConfig,
    get_agent_settings,
    load_agent_settings,
    parse_sandbox_config,
    set_agent_settings,
    worktree_agent_settings,
)

# --- booley.toml loader ---


def _load_booley_toml(project_root: Path) -> dict:
    """Load ``booley.toml`` (or legacy ``pipeline.toml``) and return the full parsed dict."""
    toml_path = resolve_booley_toml(project_root)
    if not toml_path.exists():
        return {}
    try:
        import tomllib  # type: ignore[import-not-found]
    except ImportError:  # pragma: no cover
        logger.warning("tomllib unavailable; ignoring %s", toml_path)
        return {}
    try:
        with toml_path.open("rb") as f:
            data = tomllib.load(f)
    except (OSError, tomllib.TOMLDecodeError) as e:
        logger.warning("Failed to load %s: %s", toml_path, e)
        return {}
    if not isinstance(data, dict):
        return {}
    from booley.config.eda import EdaConfigError, parse_eda_config
    from booley.config.flow_enablement import retired_config_error

    migration = retired_config_error(data)
    if migration:
        raise EdaConfigError(migration)
    parse_eda_config(data.get("eda"))
    from booley.config.protected_inputs import parse_protected_inputs

    parse_protected_inputs(data)
    return data


class SubmoduleConfigError(ValueError):
    """The Project's submodule selection configuration is invalid."""


@dataclass(frozen=True)
class SubmoduleConfig:
    """Configured top-level submodule allowlist; ``None`` selects every gitlink."""

    paths: tuple[str, ...] | None = None


def load_submodule_config(project_root: Path) -> SubmoduleConfig:
    """Load and strictly validate the Project's ``[submodules]`` configuration."""
    raw_section = _load_booley_toml(project_root).get("submodules")
    if raw_section is None:
        return SubmoduleConfig()
    try:
        section = require_dict(raw_section, field="[submodules]")
    except BoundaryError as exc:
        raise SubmoduleConfigError(str(exc)) from exc
    if "paths" not in section:
        return SubmoduleConfig()
    raw_paths = section["paths"]
    if not is_str_list(raw_paths):
        raise SubmoduleConfigError("[submodules].paths must be an array of strings")
    return SubmoduleConfig(paths=tuple(raw_paths))


class RetentionConfigError(ValueError):
    """The Project's ``[retention]`` configuration is invalid."""


_RETENTION_KEYS = frozenset({"flow_reports_days", "build_trees_days", "job_logs_days"})


def _retention_days(section: Mapping[str, Any], key: str, default: int) -> int:
    """The whole number of days *key* holds in ``[retention]``, 0 or more."""
    days = section.get(key, default)
    message = f"[retention].{key} must be a whole number of days, 0 or more; got {days!r}"
    try:
        days = require_int(days, field=f"[retention].{key}")
    except BoundaryError as exc:
        raise RetentionConfigError(message) from exc
    if days < 0:
        raise RetentionConfigError(message)
    return days


@dataclass(frozen=True)
class RetentionConfig:
    """How many days old Flow output, unused build trees and job_logs sessions are kept; ``0`` keeps them forever."""

    flow_reports_days: int = 30
    build_trees_days: int = 14
    job_logs_days: int = 30

    @classmethod
    def parse(cls, data: Mapping[str, Any]) -> RetentionConfig:
        """Strictly validate the ``[retention]`` table of a parsed ``booley.toml``."""
        raw_section = data.get("retention")
        if raw_section is None:
            return cls()
        try:
            section = require_dict(raw_section, field="[retention]")
        except BoundaryError as exc:
            raise RetentionConfigError(str(exc)) from exc
        unknown = sorted(str(key) for key in section if key not in _RETENTION_KEYS)
        if unknown:
            raise RetentionConfigError(f"[retention] has unknown key(s): {', '.join(unknown)}")
        return cls(
            flow_reports_days=_retention_days(section, "flow_reports_days", cls.flow_reports_days),
            build_trees_days=_retention_days(section, "build_trees_days", cls.build_trees_days),
            job_logs_days=_retention_days(section, "job_logs_days", cls.job_logs_days),
        )

    @classmethod
    def load(cls, project_root: Path) -> RetentionConfig:
        """Load and strictly validate the Project's ``[retention]`` configuration.

        A ``booley.toml`` that cannot be read or parsed raises: its age is never guessed.
        """
        toml_path = resolve_booley_toml(project_root)
        if not toml_path.exists():
            return cls()
        try:
            with toml_path.open("rb") as file:
                data = tomllib.load(file)
        except (OSError, tomllib.TOMLDecodeError) as exc:
            raise RetentionConfigError(f"cannot read {toml_path}: {exc}") from exc
        return cls.parse(data)


def _retention_days(section: Mapping[str, Any], key: str, default: int) -> int:
    """The whole number of days (0 or more) *key* of ``[retention]`` holds, or *default*."""
    days = section.get(key, default)
    message = f"[retention].{key} must be a whole number of days, 0 or more; got {days!r}"
    try:
        days = require_int(days, field=f"[retention].{key}")
    except BoundaryError as exc:
        raise RetentionConfigError(message) from exc
    if days < 0:
        raise RetentionConfigError(message)
    return days


# --- Host-owned [sandbox] config compatibility exports ---

from .host_config import DEFAULT_IDLE_TIMEOUT_SECONDS as DEFAULT_INTERACTIVE_IDLE_TIMEOUT_S  # noqa: F401 - compatibility re-export
from .host_config import DEFAULT_MAX_SESSIONS as DEFAULT_INTERACTIVE_MAX_SESSIONS  # noqa: F401 - compatibility re-export
from .host_config import SandboxHostPolicy as InteractiveConfig  # noqa: F401 - compatibility re-export
