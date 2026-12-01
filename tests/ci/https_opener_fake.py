"""In-memory ``urllib`` opener for CI scripts that GET over HTTPS.

``HttpsOpenerFake`` answers recorded responses keyed by full URL and logs each
request. It never reaches the network: an unknown URL raises ``URLError``.
"""

from __future__ import annotations

import io
import json
import urllib.error
import urllib.request
from collections.abc import Mapping
from http.client import HTTPMessage
from typing import NamedTuple


class Answer(NamedTuple):
    """One response: a JSON value (or raw ``bytes``), status, headers and final URL."""

    body: object = None
    status: int = 200
    headers: Mapping[str, str] = {}
    final_url: str | None = None  # Set to answer as after a followed redirect.


class Request(NamedTuple):
    """What one request carried; ``redirected`` holds the headers a redirect would keep."""

    method: str
    url: str
    headers: dict[str, str]
    redirected: dict[str, str]


class _Response(io.BytesIO):
    def __init__(self, body: bytes, status: int, headers: HTTPMessage, url: str) -> None:
        super().__init__(body)
        self.status = status
        self.headers = headers
        self._url = url

    def geturl(self) -> str:
        return self._url


class HttpsOpenerFake:
    """Opener answering ``answers``; an ``OSError`` there is raised instead."""

    def __init__(self, answers: dict[str, Answer | OSError]) -> None:
        self.answers = answers
        self.requests: list[Request] = []

    def __call__(self, request: urllib.request.Request) -> _Response:
        url = request.full_url
        self.requests.append(
            Request(request.get_method(), url, dict(request.header_items()), dict(request.headers))
        )
        answer = self.answers.get(url)
        if answer is None:
            raise urllib.error.URLError(f"no recorded answer for {url}")
        if isinstance(answer, OSError):
            raise answer
        body = answer.body
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        headers = HTTPMessage()
        for name, value in answer.headers.items():
            headers[name] = value
        final = answer.final_url or url
        if answer.status != 200:
            raise urllib.error.HTTPError(
                final, answer.status, "recorded", headers, io.BytesIO(data)
            )
        return _Response(data, answer.status, headers, final)
