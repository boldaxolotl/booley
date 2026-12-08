"""Loopback stand-in for the Anthropic Messages and OpenAI Responses APIs, for the CLI probes.

``FakeModelApi`` answers each Messages request that offers tools with the next tool call of a
script, then with the text ``OK``. A Responses request (``codex``) gets the next item of a second
script. It records every request body, so a probe can read the tools a CLI offered the model and
the results it sent back.

Standard library only: the Sandbox image's Python runs the probes without Booley installed.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable, Sequence
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import TracebackType
from typing import Any, Self


def _sse_event(event: str, data: dict[str, Any]) -> bytes:
    return f"event: {event}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n".encode()


def _response(block: dict[str, Any], delta: dict[str, Any], stop_reason: str) -> bytes:
    message = {
        "id": "msg_probe",
        "type": "message",
        "role": "assistant",
        "model": "claude-sonnet-4-5",
        "content": [],
        "stop_reason": None,
        "stop_sequence": None,
        "usage": {"input_tokens": 1, "output_tokens": 0},
    }
    return b"".join(
        [
            _sse_event("message_start", {"type": "message_start", "message": message}),
            _sse_event(
                "content_block_start",
                {"type": "content_block_start", "index": 0, "content_block": block},
            ),
            _sse_event(
                "content_block_delta", {"type": "content_block_delta", "index": 0, "delta": delta}
            ),
            _sse_event("content_block_stop", {"type": "content_block_stop", "index": 0}),
            _sse_event(
                "message_delta",
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": stop_reason},
                    "usage": {"output_tokens": 1},
                },
            ),
            _sse_event("message_stop", {"type": "message_stop"}),
        ]
    )


def _tool_response(index: int, name: str, arguments: dict[str, Any]) -> bytes:
    block = {"type": "tool_use", "id": f"toolu_probe_{index}", "name": name, "input": {}}
    delta = {"type": "input_json_delta", "partial_json": json.dumps(arguments)}
    return _response(block, delta, "tool_use")


def _final_response() -> bytes:
    block = {"type": "text", "text": ""}
    return _response(block, {"type": "text_delta", "text": "OK"}, "end_turn")


def tool_results(body: dict[str, Any]) -> list[dict[str, Any]]:
    """Return the ``tool_result`` blocks of a model request, in message order."""
    return [
        block
        for message in body.get("messages", [])
        if isinstance(message.get("content"), list)
        for block in message["content"]
        if block.get("type") == "tool_result"
    ]


def call_outputs(body: dict[str, Any]) -> list[dict[str, Any]]:
    """Return the tool call outputs of a Responses request, in input order."""
    return [item for item in body.get("input", []) if item["type"].endswith("_call_output")]


def _responses_reply_item(item: dict[str, Any] | None, index: int) -> bytes:
    if item is None:
        text = {"type": "output_text", "text": "OK"}
        output_item: dict[str, Any] = {
            "type": "message",
            "id": f"msg_probe_{index}",
            "role": "assistant",
            "content": [text],
        }
    elif item.get("type") == "message":
        output_item = {"id": f"msg_probe_{index}", **item}
    else:
        output_item = {"id": f"item_probe_{index}", "call_id": f"call_probe_{index}", **item}
    response = {"id": f"resp_probe_{index}"}
    usage = {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2}
    events = [
        {"type": "response.created", "response": response},
        {"type": "response.output_item.done", "output_index": 0, "item": output_item},
        {"type": "response.completed", "response": {**response, "usage": usage}},
    ]
    return b"".join(_sse_event(event["type"], event) for event in events)


def _responses_reply(items: Sequence[dict[str, Any]], done: int) -> bytes:
    return _responses_reply_item(items[done] if done < len(items) else None, done)


RequestGate = Callable[[str, int, dict[str, Any], threading.Event], None]


class _Server(ThreadingHTTPServer):
    def __init__(
        self,
        calls: Sequence[tuple[str, dict[str, Any]]],
        responses_calls: Sequence[dict[str, Any]],
        responses_responder: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None,
        *,
        request_gate: RequestGate | None = None,
    ) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.lock = threading.Lock()
        self.closing = threading.Event()
        self.calls = calls
        self.responses_calls = responses_calls
        self.responses_responder = responses_responder
        self.request_gate = request_gate
        self.requests: list[dict[str, Any]] = []
        self.responses_requests: list[dict[str, Any]] = []


class _Handler(BaseHTTPRequestHandler):
    server: _Server

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length) or b"{}")
        if self.path.rstrip("/").endswith("count_tokens"):
            self._send(b'{"input_tokens":1}', "application/json")
            return
        is_responses = self.path.rstrip("/").endswith("/responses")
        with self.server.lock:
            gate = self.server.request_gate
            responses_responder = self.server.responses_responder if is_responses else None
            if is_responses:
                index = len(self.server.responses_requests)
                self.server.responses_requests.append(body)
                responses_calls = self.server.responses_calls
                calls: Sequence[tuple[str, dict[str, Any]]] = ()
            else:
                index = len(self.server.requests)
                self.server.requests.append(body)
                calls = self.server.calls
                responses_calls = ()
        if gate is not None:
            gate("responses" if is_responses else "messages", index, body, self.server.closing)
        if self.server.closing.is_set():
            return
        if is_responses:
            if responses_responder is not None:
                reply = _responses_reply_item(responses_responder(body), index)
            else:
                reply = _responses_reply(responses_calls, len(call_outputs(body)))
            self._send(reply, "text/event-stream")
            return
        done = len(tool_results(body))
        if body.get("tools") and done < len(calls):
            name, arguments = calls[done]
            self._send(_tool_response(done, name, arguments), "text/event-stream")
        else:
            self._send(_final_response(), "text/event-stream")

    def log_message(self, _format: str, *_args: object) -> None:
        return

    def _send(self, body: bytes, content_type: str) -> None:
        try:
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except ConnectionError:
            return


class FakeModelApi:
    """Serve the scripts from a thread, as a context.

    ``calls`` (tool name and arguments) are for ``claude``; ``responses_calls`` (Responses
    output items without their IDs) are for ``codex``.
    """

    def __init__(
        self,
        calls: Sequence[tuple[str, dict[str, Any]]],
        responses_calls: Sequence[dict[str, Any]] = (),
        responses_responder: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None,
        *,
        request_gate: RequestGate | None = None,
    ) -> None:
        self._server = _Server(
            calls, responses_calls, responses_responder, request_gate=request_gate
        )
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def set_script(
        self,
        *,
        calls: Sequence[tuple[str, dict[str, Any]]] | None = None,
        responses_calls: Sequence[dict[str, Any]] | None = None,
        request_gate: RequestGate | None = None,
    ) -> None:
        """Replace the active scripts and request gate between probe phases."""
        with self._server.lock:
            if calls is not None:
                self._server.calls = calls
            if responses_calls is not None:
                self._server.responses_calls = responses_calls
            self._server.request_gate = request_gate

    @property
    def requests(self) -> list[dict[str, Any]]:
        return self._server.requests

    @property
    def responses_requests(self) -> list[dict[str, Any]]:
        return self._server.responses_requests

    def codex_config(self, home: Path) -> None:
        """Create the Codex home *home* whose model provider is this API."""
        home.mkdir()
        (home / "config.toml").write_text(
            'model_provider = "probe"\n[model_providers.probe]\nname = "probe"\n'
            f'base_url = "http://127.0.0.1:{self._server.server_port}/v1"\n'
            'wire_api = "responses"\n',
            encoding="utf-8",
        )

    def claude_environment(self) -> dict[str, str]:
        return {
            "ANTHROPIC_API_KEY": "policy-probe-placeholder",
            "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{self._server.server_port}",
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            "DISABLE_TELEMETRY": "1",
        }

    def __enter__(self) -> Self:
        self._thread.start()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self._server.closing.set()
        self._server.shutdown()
        self._server.server_close()
        self._thread.join()
