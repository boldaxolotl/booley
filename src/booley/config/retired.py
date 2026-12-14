"""The one refusal for retired ``[jobs]`` keys and ``[stealth]`` in ``booley.toml``.

A retired ``[jobs]`` key or any ``stealth`` entry makes every Project command except
``booley doctor``, ``booley upgrade``, and ``booley session`` (the route to
booley-heal) refuse with a single message that names each problem and its fix; Flow
and Specialist MCP tools refuse too. Only the Main Booley Directory's
``booley.toml`` is read, the file admission reads: a linked worktree's or a
measured commit's copy never is, so exported checkouts stay measurable.
"""

from __future__ import annotations

import re
import tomllib
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from booley.core.booley_dir import BooleyPaths
from booley.core.boundary import as_dict, require_dict
from booley.core.config_paths import resolve_toml
from booley.core.sandbox_detection import sandbox_doctor

TABLE_HEADER = re.compile(r"^\s*\[\[?\s*([^\[\]]*?)\s*\]\]?\s*(?:#.*)?$")
_STRING = re.compile(r"\"(?:\\.|[^\"\\])*\"|'[^']*'")


class RetiredConfigError(ValueError):
    """``booley.toml`` still sets configuration that was retired."""


def normalized_name(raw: str) -> str:
    """A TOML table or key name without quotes or spaces around its dots."""
    return re.sub(r"\s*\.\s*", ".", raw.replace('"', "").replace("'", "")).strip()


def opens_multiline_string(line: str) -> str | None:
    """The delimiter of a multi-line string this line opens and leaves open, if any.

    Quotes and ``#`` comments are read in order, so a delimiter inside a comment or
    inside another string opens nothing.
    """
    value = line.partition("=")[2]
    index = 0
    while index < len(value):
        char = value[index]
        if char == "#":
            return None
        if char in "\"'":
            delimiter = char * 3
            if value.startswith(delimiter, index):
                close = value.find(delimiter, index + 3)
                if close == -1:
                    return delimiter
                index = close + 3
                continue
            match = _STRING.match(value, index)
            index = match.end() if match else len(value)
            continue
        index += 1
    return None


def retired_stealth_message(path: Path) -> tuple[str, str] | None:
    """The refusal and its fix when *path* declares ``stealth`` in any TOML spelling.

    The values do not matter. A file that cannot be read or parsed has nothing to refuse
    here: loading it reports why.
    """
    try:
        data = tomllib.loads(path.read_bytes().decode("utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        return None
    if "stealth" not in data:
        return None
    return (
        "booley.toml declares [stealth], but Stealth Mode was removed",
        f"run {sandbox_doctor()} to list what Stealth Mode left in this Project; move authored "
        "cores from .booley/config/cores to the repository root, copy any custom banned_words "
        "or allowed_authors into your own push-time filter if you still need them, then "
        f"delete the [stealth] table from {path}",
    )


def retired_protected_inputs_message(data: Mapping[str, Any]) -> tuple[str, str] | None:
    """The refusal and its fix when *data* declares ``[project].protected_inputs``."""
    project = as_dict(data.get("project"))
    if project is None or "protected_inputs" not in project:
        return None
    return (
        "booley.toml [project].protected_inputs is retired",
        "delete [project].protected_inputs from booley.toml",
    )


def refuse_protected_inputs(data: Mapping[str, Any]) -> None:
    """Validate ``[project]`` is a table when present and refuse ``protected_inputs``."""
    require_dict(data.get("project", {}), field="[project]")
    refusal = retired_protected_inputs_message(data)
    if refusal is not None:
        raise RetiredConfigError("; ".join(refusal))


def refuse_retired_config(project_root: Path | None) -> None:
    """Raise :class:`RetiredConfigError` when the Main ``booley.toml`` sets retired configuration.

    A Project that cannot be resolved has nothing to refuse.
    """
    from booley.config.jobs import retired_jobs_keys, retired_jobs_keys_message

    try:
        path = resolve_toml(BooleyPaths.from_ambient(project_root).common_dir)
    except (FileNotFoundError, ValueError, RuntimeError):
        return
    messages: list[str] = []
    found = retired_jobs_keys(path)
    if found:
        messages.append(retired_jobs_keys_message(path, found))
    stealth = retired_stealth_message(path)
    if stealth:
        messages.append("; ".join(stealth))
    if messages:
        raise RetiredConfigError("\n".join(messages))
