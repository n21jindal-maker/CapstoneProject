"""
A tiny MCP server for tests: the legacy SSE wire protocol of the Workspace server, nothing else.

    GET  /mcp/sse      -> text/event-stream; first event ``endpoint`` names the POST URL
    POST /mcp/message  -> 202; the JSON-RPC answer comes back on the SSE stream as a ``message`` event

It answers ``initialize``, ``tools/list`` and ``tools/call`` (the handler is supplied by the test), so the
real client code runs over a real socket without Node or Google. Runs in a thread on a free port.
"""

from __future__ import annotations

import asyncio
import json
import socket
import threading
import time
from collections.abc import Callable
from typing import Any
from uuid import uuid4

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import Response, StreamingResponse
from starlette.routing import Route

TOOLS = ("gmail_draft_email", "gmail_send_email", "google_docs_append")

#: handler(tool, arguments) -> (is_error, payload dict); may raise to drop the connection
Handler = Callable[[str, dict[str, Any]], tuple[bool, dict[str, Any]]]


class FakeMcpServer:
    def __init__(self, handler: Handler, *, hang_on_call: bool = False) -> None:
        self.handler = handler
        self.hang_on_call = hang_on_call
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._queues: dict[str, asyncio.Queue] = {}
        self._server: uvicorn.Server | None = None
        self._thread: threading.Thread | None = None
        self.port = 0

    # ── ASGI app ───────────────────────────────────────────────────────────────

    async def _sse(self, request: Request) -> StreamingResponse:
        session = uuid4().hex
        queue: asyncio.Queue = asyncio.Queue()
        self._queues[session] = queue

        async def stream():
            yield f"event: endpoint\ndata: /mcp/message?session_id={session}\n\n"
            while True:
                item = await queue.get()
                yield f"event: message\ndata: {json.dumps(item)}\n\n"

        return StreamingResponse(stream(), media_type="text/event-stream")

    async def _message(self, request: Request) -> Response:
        queue = self._queues.get(request.query_params.get("session_id", ""))
        if queue is None:
            return Response("unknown session", status_code=404)
        body = await request.json()
        method, rid = body.get("method"), body.get("id")
        if rid is None:  # a notification
            return Response("Accepted", status_code=202)
        if method == "initialize":
            result: dict[str, Any] = {
                "protocolVersion": body["params"]["protocolVersion"],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "fake-workspace", "version": "1.0.0"},
            }
        elif method == "tools/list":
            result = {"tools": [{"name": n, "inputSchema": {"type": "object"}} for n in TOOLS]}
        elif method == "tools/call":
            name, args = body["params"]["name"], body["params"].get("arguments", {})
            self.calls.append((name, args))
            if self.hang_on_call:
                return Response("Accepted", status_code=202)  # never answered
            is_error, payload = self.handler(name, args)
            result = {
                "content": [{"type": "text", "text": json.dumps(payload)}],
                "isError": is_error,
            }
        else:
            await queue.put(
                {"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "no method"}}
            )
            return Response("Accepted", status_code=202)
        await queue.put({"jsonrpc": "2.0", "id": rid, "result": result})
        return Response("Accepted", status_code=202)

    # ── Lifecycle ──────────────────────────────────────────────────────────────

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/mcp/sse"

    def __enter__(self) -> FakeMcpServer:
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        app = Starlette(
            routes=[
                Route("/mcp/sse", self._sse),
                Route("/mcp/message", self._message, methods=["POST"]),
            ]
        )
        self._server = uvicorn.Server(
            uvicorn.Config(app, host="127.0.0.1", port=self.port, log_level="error")
        )
        self._thread = threading.Thread(target=self._server.run, daemon=True)
        self._thread.start()
        for _ in range(100):
            if self._server.started:
                return self
            time.sleep(0.05)
        raise RuntimeError("fake MCP server did not start")

    def __exit__(self, *exc: object) -> None:
        if self._server:
            self._server.should_exit = True
        if self._thread:
            self._thread.join(timeout=5)
