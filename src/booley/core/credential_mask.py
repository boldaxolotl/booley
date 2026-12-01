"""Mask inline credentials in text a diagnostic prints."""

from __future__ import annotations

import re

# A quoted run, backslash escaping the next character; an unclosed one runs to the end.
_QUOTED = r"""'(?:[^'\\]|\\.?)*'?|"(?:[^"\\]|\\.?)*"?"""
# The value is one shell word. After a quote placed before the key ('password=...'), it
# first runs to the matching quote, unless the value itself starts with a quote.
_SECRET_RE = re.compile(
    r"""(['"])?\b(password|username)=(?(1)(?!['"])(?:(?!\1)[^\\]|\\.?)*\1?)"""
    rf"""(?:[^\s'"\\]|\\.?|{_QUOTED})*""",
    re.DOTALL,
)
# In one argv word, whitespace belongs to the value, so it runs to the end of the word.
_ARGV_SECRET_RE = re.compile(r"""(['"])?\b(password|username)=.*""", re.DOTALL)
_USERINFO_RE = re.compile(r"(://)[^/\s]*@")


def mask_credentials(text: str, *, argv_word: bool = False) -> str:
    """*text* with each inline ``username=``/``password=`` value and URL userinfo as ``***``.

    Set *argv_word* when *text* is a single command argument rather than a command line.
    Values go first: the userinfo pattern can span a ``password=`` key in a URL query.
    """
    secret = _ARGV_SECRET_RE if argv_word else _SECRET_RE
    return _USERINFO_RE.sub(r"\1***@", secret.sub(r"\1\2=***", text))
