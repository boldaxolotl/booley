"""JSON object extraction from agent prose output."""

from __future__ import annotations

import json
import logging
import re
from typing import Any

logger = logging.getLogger(__name__)


def _extract_fenced_json(text: str) -> dict[str, Any] | None:
    fence_match = re.search(r"```(?:json)?\s*\n([\s\S]*?)\n```", text)
    if not fence_match:
        return None
    fenced = fence_match.group(1).strip()
    if not fenced.startswith("{"):
        return None
    try:
        obj, _ = json.JSONDecoder().raw_decode(fenced)
    except json.JSONDecodeError:
        return None
    return obj if isinstance(obj, dict) else None


def _extract_bare_json(text: str) -> dict[str, Any] | None:
    decoder = json.JSONDecoder()
    search_from = 0
    while search_from < len(text):
        start = text.find("{", search_from)
        if start == -1:
            break
        try:
            obj, _end_idx = decoder.raw_decode(text, start)
        except json.JSONDecodeError:
            pass
        else:
            if isinstance(obj, dict):
                return obj
        search_from = start + 1
    return None


def extract_json(text: str) -> dict[str, Any] | None:
    """Extract first JSON object from agent output text.

    Tries markdown code fences first, then bare JSON objects.
    """
    extracted = _extract_fenced_json(text)
    if extracted is not None:
        return extracted
    extracted = _extract_bare_json(text)
    if extracted is not None:
        return extracted
    logger.warning("Could not extract JSON from agent output")
    return None


__all__ = ["extract_json"]
