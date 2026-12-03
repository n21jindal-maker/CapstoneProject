"""
workspace_mcp.py — client for the Google Workspace MCP server (tasks 2.10 and 2.11).

The server (https://github.com/n21jindal-maker/MCP-Server) is a Node service that holds the Google
OAuth token and exposes three MCP tools over SSE (``GET /mcp/sse``, ``POST /mcp/message``):

    google_docs_append   documentId, content          append text at the END of a Doc
    gmail_draft_email    to[], subject, body          create a draft
    gmail_send_email     to[], subject, body          send mail  -- NEVER used by this project

Every tool answers with one JSON text block. Success: ``{"success": true, ...}``. Failure:
``isError`` plus ``{"success": false, "error": {"code", "message"}}`` with a code from the server's
taxonomy (VALIDATION_ERROR, INVALID_RECIPIENT, AUTHENTICATION_REQUIRED, INSUFFICIENT_PERMISSION,
DOCUMENT_NOT_FOUND, GOOGLE_API_ERROR, INTERNAL_ERROR).

Rules this module enforces:

* **Only safe tools.** ``ALLOWED_TOOLS`` lists what the project may call; ``gmail_send_email`` is
  refused here, before any network call ("never send", arch §6.2).
* **One session per call, one call at a time.** The server keeps a single SSE transport, so parallel
  clients would trample each other. A lock serialises calls; each call opens, uses and closes its own
  session, so a dropped connection never poisons the next call.
* **Say whether a call may have been applied.** The server has no read tool, so after an ambiguous
  failure (the connection broke or timed out *after* the request was sent) nobody can tell whether the
  Doc was appended to. ``maybe_applied`` tells the publishers: they never retry an append that may
  have been applied, because that would duplicate the pulse in the Doc.
* **Counts only in logs.** Content and recipients are never logged.

    client = WorkspaceMcpClient()
    result = await client.call_tool("google_docs_append", {"documentId": id, "content": text})
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from typing import Any

from src.core.config import settings
from src.core.logging import get_logger

log = get_logger(__name__)

TOOL_DOCS_APPEND = "google_docs_append"
TOOL_GMAIL_DRAFT = "gmail_draft_email"
TOOL_GMAIL_SEND = "gmail_send_email"

#: What this project may call. Sending mail is deliberately not in the list.
ALLOWED_TOOLS: frozenset[str] = frozenset({TOOL_DOCS_APPEND, TOOL_GMAIL_DRAFT})

#: Server error codes that a second attempt can fix (the rest are our input or its permissions).
RETRYABLE_CODES: frozenset[str] = frozenset({"GOOGLE_API_ERROR", "INTERNAL_ERROR"})


class McpNotConfigured(RuntimeError):
    """``MCP_SERVER_URL`` is empty, or the ``mcp`` package is missing."""


class ToolNotAllowed(RuntimeError):
    """The project is not allowed to call this tool (for example ``gmail_send_email``)."""


class McpTransportError(RuntimeError):
    """The server could not be reached, or the connection failed during a call."""

    def __init__(self, message: str, *, maybe_applied: bool) -> None:
        super().__init__(message)
        #: True when the request may have reached the server (it was sent before the failure).
        self.maybe_applied = maybe_applied


@dataclass(frozen=True)
class ToolResult:
    """One tool call's answer, parsed. ``ok`` False means the server reported an error."""

    tool: str
    ok: bool
    data: dict[str, Any] = field(default_factory=dict)
    error_code: str | None = None
    error_message: str | None = None

    @property
    def retryable(self) -> bool:
        """A server-side error that a second attempt can fix (never an applied append)."""
        return not self.ok and self.error_code in RETRYABLE_CODES


def parse_tool_result(tool: str, is_error: bool, blocks: list[str]) -> ToolResult:
    """Turn the server's text block into a ``ToolResult`` (tolerates a non-JSON error text)."""
    text = "\n".join(blocks).strip()
    try:
        payload = json.loads(text) if text else {}
    except json.JSONDecodeError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    err = payload.get("error")
    if is_error or payload.get("success") is False or err:
        code, message = None, None
        if isinstance(err, dict):
            code, message = err.get("code"), err.get("message")
        elif isinstance(err, str):
            message = err
        return ToolResult(
            tool,
            ok=False,
            error_code=code or "UNKNOWN_ERROR",
            error_message=message or "the server reported an error",
        )
    return ToolResult(tool, ok=True, data=payload)


class WorkspaceMcpClient:
    def __init__(
        self,
        url: str | None = None,
        *,
        connect_timeout: float | None = None,
        call_timeout: float | None = None,
    ) -> None:
        self._url = url if url is not None else settings.mcp_server_url
        self._connect_timeout = connect_timeout or settings.mcp_connect_timeout_seconds
        self._call_timeout = call_timeout or settings.mcp_call_timeout_seconds
        self._lock = asyncio.Lock()

    @property
    def configured(self) -> bool:
        return bool(self._url)

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> ToolResult:
        """
        Call one allowed tool. Returns a ``ToolResult`` (``ok`` False for a server-reported error).
        Raises ``ToolNotAllowed``, ``McpNotConfigured`` or ``McpTransportError``.
        """
        if name not in ALLOWED_TOOLS:
            raise ToolNotAllowed(f"tool {name!r} is not allowed")
        if not self._url:
            raise McpNotConfigured("MCP_SERVER_URL is not set")
        try:
            from mcp import ClientSession
            from mcp.client.sse import sse_client
        except ImportError as exc:  # pragma: no cover - the package is a declared dependency
            raise McpNotConfigured("the 'mcp' package is not installed") from exc

        async with self._lock:
            sent = False
            try:
                async with asyncio.timeout(self._connect_timeout):
                    ctx = sse_client(self._url, timeout=self._connect_timeout)
                    streams = await ctx.__aenter__()
                try:
                    async with ClientSession(*streams[:2]) as session:
                        async with asyncio.timeout(self._connect_timeout):
                            await session.initialize()
                        sent = True  # from here the request can reach the server
                        async with asyncio.timeout(self._call_timeout):
                            response = await session.call_tool(name, arguments)
                finally:
                    await ctx.__aexit__(None, None, None)
            except TimeoutError as exc:
                log.warning("mcp_timeout", category="mcp", tool=name, sent=sent)
                raise McpTransportError(f"timeout calling {name}", maybe_applied=sent) from exc
            except (McpNotConfigured, ToolNotAllowed):
                raise
            except Exception as exc:  # noqa: BLE001 - any transport or protocol failure
                log.warning(
                    "mcp_transport_error",
                    category="mcp",
                    tool=name,
                    sent=sent,
                    error=type(exc).__name__,
                )
                raise McpTransportError(
                    f"{type(exc).__name__} calling {name}", maybe_applied=sent
                ) from exc

        blocks = [b.text for b in (response.content or []) if getattr(b, "text", None)]
        result = parse_tool_result(name, bool(getattr(response, "is_error", False)), blocks)
        log.info("mcp_call", category="mcp", tool=name, ok=result.ok, error_code=result.error_code)
        return result

    async def list_tool_names(self) -> list[str]:
        """The server's tool names, for a connectivity check (``scripts/check_mcp.py``)."""
        if not self._url:
            raise McpNotConfigured("MCP_SERVER_URL is not set")
        from mcp import ClientSession
        from mcp.client.sse import sse_client

        async with self._lock:
            try:
                async with (
                    asyncio.timeout(self._connect_timeout + self._call_timeout),
                    sse_client(self._url, timeout=self._connect_timeout) as streams,
                    ClientSession(*streams[:2]) as session,
                ):
                    await session.initialize()
                    listed = await session.list_tools()
            except Exception as exc:  # noqa: BLE001
                raise McpTransportError(type(exc).__name__, maybe_applied=False) from exc
        return sorted(t.name for t in listed.tools)
