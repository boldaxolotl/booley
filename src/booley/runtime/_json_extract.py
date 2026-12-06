"""JSON object extraction from agent prose output."""

from __future__ import annotations

import json
import logging
import re
from typing import Any

logger = logging.getLogger(__name__)


def extract_json(text: str) -> dict[str, Any] | None:
    """Extract first JSON object from agent output text.

    Tries markdown code fences first, then bare JSON objects.
    """
    # Fenced JSON block: ```json ... ```
    fence_match = re.search(r"```(?:json)?\s*\n([\s\S]*?)\n```", text)
    if fence_match:
        fenced = fence_match.group(1).strip()
        if fenced.startswith("{"):
            try:
                obj, _ = json.JSONDecoder().raw_decode(fenced)
                if isinstance(obj, dict):
                    return obj
            except json.JSONDecodeError:
                pass

    # Bare JSON object
    decoder = json.JSONDecoder()
    search_from = 0
    while search_from < len(text):
        start = text.find("{", search_from)
        if start == -1:
            break
        try:
            obj, _end_idx = decoder.raw_decode(text, start)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass
        search_from = start + 1

    logger.warning("Could not extract JSON from agent output")
    return None


__all__ = ["extract_json"]
