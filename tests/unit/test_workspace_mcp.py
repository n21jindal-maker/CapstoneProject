"""Workspace MCP client (tasks 2.10, 2.11): allowlist, parsing, and the real SSE protocol over a socket."""

from __future__ import annotations

import json

import pytest

from src.mcp_integrations.workspace_mcp import (
    ALLOWED_TOOLS,
    TOOL_DOCS_APPEND,
    TOOL_GMAIL_DRAFT,
    TOOL_GMAIL_SEND,
    McpNotConfigured,
    McpTransportError,
    ToolNotAllowed,
    WorkspaceMcpClient,
    parse_tool_result,
)
from tests.unit.fake_mcp_server import FakeMcpServer


def ok_handler(tool, args):
    if tool == TOOL_DOCS_APPEND:
        return False, {"success": True, "documentId": args["documentId"], "message": "done"}
    return False, {"success": True, "draftId": "d-1", "messageId": "m-1", "message": "done"}


class TestParsing:
    def test_success(self):
        r = parse_tool_result("t", False, ['{"success": true, "draftId": "d1"}'])
        assert r.ok and r.data["draftId"] == "d1" and not r.retryable

    def test_structured_error(self):
        r = parse_tool_result(
            "t",
            True,
            ['{"success": false, "error": {"code": "GOOGLE_API_ERROR", "message": "boom"}}'],
        )
        assert not r.ok and r.error_code == "GOOGLE_API_ERROR" and r.retryable

    @pytest.mark.parametrize(
        "code", ["AUTHENTICATION_REQUIRED", "INVALID_RECIPIENT", "DOCUMENT_NOT_FOUND"]
    )
    def test_input_and_permission_errors_are_not_retryable(self, code):
        body = json.dumps({"success": False, "error": {"code": code, "message": "m"}})
        assert not parse_tool_result("t", True, [body]).retryable

    def test_non_json_error_text(self):
        r = parse_tool_result("t", True, ["Internal error"])
        assert not r.ok and r.error_code == "UNKNOWN_ERROR"

    def test_error_flag_without_json_body_still_fails(self):
        assert not parse_tool_result("t", True, []).ok


class TestGuards:
    def test_send_is_not_allowed(self):
        assert TOOL_GMAIL_SEND not in ALLOWED_TOOLS
        assert {TOOL_DOCS_APPEND, TOOL_GMAIL_DRAFT} == ALLOWED_TOOLS

    async def test_send_is_refused_before_any_network_call(self):
        with FakeMcpServer(ok_handler) as server:
            client = WorkspaceMcpClient(server.url, connect_timeout=5, call_timeout=5)
            with pytest.raises(ToolNotAllowed):
                await client.call_tool(
                    TOOL_GMAIL_SEND, {"to": ["a@b.co"], "subject": "s", "body": "b"}
                )
            assert server.calls == []

    async def test_unknown_tool_is_refused(self):
        with pytest.raises(ToolNotAllowed):
            await WorkspaceMcpClient("http://x/mcp/sse").call_tool("drive_delete", {})

    async def test_not_configured(self):
        with pytest.raises(McpNotConfigured):
            await WorkspaceMcpClient("").call_tool(TOOL_DOCS_APPEND, {})


class TestOverTheWire:
    async def test_lists_tools(self):
        with FakeMcpServer(ok_handler) as server:
            client = WorkspaceMcpClient(server.url, connect_timeout=5, call_timeout=5)
            assert await client.list_tool_names() == sorted(
                ["gmail_draft_email", "gmail_send_email", "google_docs_append"]
            )

    async def test_successful_calls_in_sequence(self):
        with FakeMcpServer(ok_handler) as server:
            client = WorkspaceMcpClient(server.url, connect_timeout=5, call_timeout=5)
            a = await client.call_tool(TOOL_DOCS_APPEND, {"documentId": "doc1", "content": "hi"})
            b = await client.call_tool(
                TOOL_GMAIL_DRAFT, {"to": ["a@b.co"], "subject": "s", "body": "b"}
            )
            c = await client.call_tool(TOOL_DOCS_APPEND, {"documentId": "doc1", "content": "again"})
        assert a.ok and a.data["documentId"] == "doc1"
        assert b.ok and b.data["draftId"] == "d-1"
        assert c.ok
        assert [name for name, _ in server.calls] == [
            TOOL_DOCS_APPEND,
            TOOL_GMAIL_DRAFT,
            TOOL_DOCS_APPEND,
        ]

    async def test_server_error_is_a_result_not_an_exception(self):
        def handler(tool, args):
            return True, {
                "success": False,
                "error": {"code": "DOCUMENT_NOT_FOUND", "message": "no doc"},
            }

        with FakeMcpServer(handler) as server:
            r = await WorkspaceMcpClient(server.url, connect_timeout=5, call_timeout=5).call_tool(
                TOOL_DOCS_APPEND, {"documentId": "x", "content": "y"}
            )
        assert not r.ok and r.error_code == "DOCUMENT_NOT_FOUND" and not r.retryable

    async def test_unreachable_server_was_not_applied(self):
        client = WorkspaceMcpClient("http://127.0.0.1:1/mcp/sse", connect_timeout=2, call_timeout=2)
        with pytest.raises(McpTransportError) as exc:
            await client.call_tool(TOOL_DOCS_APPEND, {"documentId": "x", "content": "y"})
        assert exc.value.maybe_applied is False

    async def test_timeout_after_send_may_have_been_applied(self):
        with FakeMcpServer(ok_handler, hang_on_call=True) as server:
            client = WorkspaceMcpClient(server.url, connect_timeout=5, call_timeout=1)
            with pytest.raises(McpTransportError) as exc:
                await client.call_tool(TOOL_DOCS_APPEND, {"documentId": "x", "content": "y"})
        assert exc.value.maybe_applied is True and len(server.calls) == 1
