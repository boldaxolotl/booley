"""Mask inline credentials in text a diagnostic prints."""

from __future__ import annotations

import re

# A quoted run, backslash escaping the next character; an unclosed one runs to the end.
_QUOTED = r"""'(?:[^'\\]|\\.?)*'?|"(?:[^"\\]|\\.?)*"?"""
# The value is one shell word. After a quote placed before the key ('password=...'), it
# first runs to the matching quote. If the value there starts with a quote too, where it
# ends is ambiguous, so it runs to the end.
_SECRET_RE = re.compile(
    r"""(['"])?\b(password|username)=(?(1)(?:(?=['"]).*|(?:(?!\1)[^\\]|\\.?)*\1?))"""
    rf"""(?:[^\s'"\\]|\\.?|{_QUOTED})*""",
    re.DOTALL,
)
# In a literal string, whitespace may belong to the value, so it runs to the end.
_TO_END_SECRET_RE = re.compile(r"""(['"])?\b(password|username)=.*""", re.DOTALL)
_USERINFO_RE = re.compile(r"(://)[^/\s]*@")


def mask_credentials(text: str, *, to_end: bool = False) -> str:
    """*text* with each inline ``username=``/``password=`` value and URL userinfo as ``***``.

    Set *to_end* when *text* may not be a command line (an argument, an environment
    value): each value then runs to the end of *text*.
    Values go first: the userinfo pattern can span a ``password=`` key in a URL query.
    """
    secret = _TO_END_SECRET_RE if to_end else _SECRET_RE
    return _USERINFO_RE.sub(r"\1***@", secret.sub(r"\1\2=***", text))
