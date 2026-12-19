"""Read the path and query of a waveform view URL in tests."""

from __future__ import annotations

from urllib.parse import parse_qsl, urlsplit


def waveform_query(url: str) -> list[tuple[str, str]]:
    """The ordered query pairs of ``url``, which must address the waveform page."""
    parts = urlsplit(url)
    assert parts.path == "/waveform"
    return parse_qsl(parts.query, keep_blank_values=True)
