"""The one refusal for retired ``[jobs]`` keys in ``booley.toml``.

A retired ``[jobs]`` key makes every Project command except ``booley doctor``,
``booley upgrade``, and ``booley session`` (the route to booley-heal) refuse
with a single message that names each problem, its line, and the fix; Flow and
Specialist MCP tools refuse too. Only the Main Booley Directory's
``booley.toml`` is read, the file admission reads: a linked worktree's or a
measured commit's copy never is, so exported checkouts stay measurable.
"""

from __future__ import annotations

import re
from pathlib import Path

from booley.core.booley_dir import resolve_common_booley_dir
from booley.core.config_paths import resolve_toml

TABLE_HEADER = re.compile(r"^\s*\[\[?\s*([^\[\]]*?)\s*\]\]?\s*(?:#.*)?$")
_STRING = re.compile(r"\"(?:\\.|[^\"\\])*\"|'[^']*'")


class RetiredConfigError(ValueError):
    """``booley.toml`` still sets a ``[jobs]`` key that was retired."""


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


def refuse_retired_config(project_root: Path | None) -> None:
    """Raise :class:`RetiredConfigError` when the Main ``booley.toml`` sets retired ``[jobs]`` keys.

    A Project that cannot be resolved has nothing to refuse.
    """
    from booley.config.jobs import retired_jobs_keys, retired_jobs_keys_message

    try:
        path = resolve_toml(resolve_common_booley_dir(project_root))
    except (FileNotFoundError, ValueError, RuntimeError):
        return
    found = retired_jobs_keys(path)
    if found:
        raise RetiredConfigError(retired_jobs_keys_message(path, found))
